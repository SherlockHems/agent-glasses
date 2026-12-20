"""眼镜 hud 层：皮肤、模式名、状态字、仪表、短标签、遥测……

- 按字段合并：push({...}) 给了的字段覆盖，值为 None 的字段清掉（发出去是 null），没给的保持；clear() = {"hud": null}（回 plain 皮肤）
- 发给手机：POST /hud {"hud": {…}}（Phone.hud）；只有手机 routes 里有 /hud 且眼镜 glass_dev.app_ver ≥ [hud] min_glass_ver（0.5.0）
  才发（[hud] send = auto | on | off）；不支持时状态照样记着，等支持了（版本拿到了）把整份状态补发一次
- 同时原样尽力抄一份给镜像旁路（core/mirror.py，`<url>/hud`），不管眼镜认不认
- 同一时刻最多一个在途请求；在途时来的新字段并进待发那份（不排队、不丢字段）；boot 发出去一次就从状态里去掉（眼镜播完自己清）
- tele（遥测）最多每 tele_every_s 秒推一次（真实数据：asr_ms / llm_ms / model / tok）
- Gauge：「说谎概率」仪表（eq 包）。演示值，不是测谎。model = 读局那次调用顺带给的疑点分做平滑；preset = 预设曲线（随轮次缓慢起伏，
  对方说到关键句时跳高），专供录演示视频；demo 永远 true，界面一直标 DEMO
"""
import math
import threading
import time

from .util import disp_width, log

_CLEAR = object()


def _ver_ge(v, need):
    import re
    def t(x):
        return tuple(int(p) for p in re.findall(r"\d+", str(x or ""))[:3]) or (0,)
    return v is not None and t(v) >= t(need)


def clip_tag(s, max_w=6):
    """标签 ≤ max_w 个汉字宽（ASCII 算半个），超了直接截（标签不加省略号）。"""
    out, w = "", 0.0
    for ch in (s or "").strip():
        cw = 0.5 if ord(ch) < 0x2E80 else 1.0
        if w + cw > max_w:
            break
        out += ch
        w += cw
    return out


class Hud:
    def __init__(self, cfg, phone=None, mirror=None, store=None):
        self.cfg = cfg
        self.c = cfg.get("hud") or {}
        self.phone, self.mirror, self.store = phone, mirror, store
        self.state = {}
        self.ops = []                  # 待发：[_CLEAR | dict]，相邻的 dict 并成一份
        self.cv = threading.Condition()
        self.busy = False
        self.synced = False            # 手机这边是不是已经有了完整状态（支持晚到时补发整份）
        self.sends = self.errors = self.mirror_sends = 0
        self.last_tele_t = 0.0
        self.tok_total = 0
        self._ver_asked = 0.0
        self.active = False            # 当前背板包有 [hud] 节才为 True

    # ------------------------------------------------------------ 能力
    def supported(self):
        mode = str(self.c.get("send", "auto")).lower()
        if mode in ("off", "false", "0") or self.phone is None:
            return False
        if mode in ("on", "true", "1"):
            return True
        caps = getattr(self.phone, "caps", None) or {}
        if not caps.get("hud"):
            return False
        v = getattr(self.phone, "glass_ver", None)
        if v is None and time.time() - self._ver_asked > 30 and hasattr(self.phone, "status_lite"):
            self._ver_asked = time.time()
            threading.Thread(target=self._ask_ver, name="hud-ver", daemon=True).start()
        return _ver_ge(v, self.c.get("min_glass_ver", "0.5.0"))

    def _ask_ver(self):
        try:
            st = self.phone.status_lite(timeout=3)
            gd = st.get("glass_dev") if isinstance(st, dict) else None
            if isinstance(gd, dict) and gd.get("app_ver"):
                self.phone.glass_ver = gd["app_ver"]
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------ 状态
    def push(self, patch):
        """按字段合并。→ 合并后的状态副本。"""
        if not patch:
            return dict(self.state)
        with self.cv:
            for k, v in patch.items():
                if v is None:
                    self.state.pop(k, None)
                else:
                    self.state[k] = v
            if self.ops and isinstance(self.ops[-1], dict):
                self.ops[-1].update(patch)
            else:
                self.ops.append(dict(patch))
            self._kick()
            return dict(self.state)

    def clear(self):
        with self.cv:
            self.state = {}
            self.ops = [_CLEAR]
            self._kick()

    def _kick(self):
        if not self.busy:
            self.busy = True
            threading.Thread(target=self._drain, name="hud-push", daemon=True).start()

    def _drain(self):
        while True:
            with self.cv:
                if not self.ops:
                    self.busy = False
                    self.cv.notify_all()
                    return
                op = self.ops.pop(0)
                full = dict(self.state)
            body = None if op is _CLEAR else dict(op)
            if self.mirror is not None and self.mirror.on():
                self.mirror.post("/hud", {"hud": body})
                self.mirror_sends += 1
            if not self.supported():
                self.synced = False
                continue
            if body is not None and not self.synced:
                body = dict(full, **body)            # 刚支持上（或刚连上）：整份补发
                body = {k: v for k, v in body.items() if v is not None}
            try:
                self.phone.hud(body)
                self.sends += 1
                self.synced = True
            except Exception as e:  # noqa: BLE001
                self.errors += 1
                self.synced = False
                if self.errors <= 3 or self.errors % 50 == 0:
                    log.info("hud 推送失败（第 %d 次）：%s", self.errors, e)
            if body and body.get("boot"):
                with self.cv:
                    if self.state.get("boot"):
                        self.state.pop("boot", None)

    def idle(self, timeout=2.0):
        end = time.time() + timeout
        with self.cv:
            while self.busy or self.ops:
                left = end - time.time()
                if left <= 0:
                    return False
                self.cv.wait(left)
        return True

    # ------------------------------------------------------------ 遥测
    def tele(self, asr_ms=None, llm_ms=None, model=None, usage=None, force=False):
        """真实遥测：一次模型调用的转写毫秒 / 模型首字毫秒 / 模型名 / token。最多每 tele_every_s 秒推一次。"""
        if not self.active:
            return False
        tok = usage_tokens(usage)
        self.tok_total += tok or 0
        now = time.time()
        if not force and now - self.last_tele_t < float(self.c.get("tele_every_s", 1.0)):
            return False
        self.last_tele_t = now
        t = {k: v for k, v in (("asr_ms", asr_ms), ("llm_ms", llm_ms), ("model", short_model(model)), ("tok", tok),
                               ("tok_total", self.tok_total)) if v is not None}
        if not t:
            return False
        self.push({"tele": t})
        return True


def usage_tokens(u):
    """快模型（prompt_tokens / completion_tokens）或 Gemini（promptTokenCount / candidatesTokenCount / thoughtsTokenCount）→ 总 token。"""
    u = u or {}
    if not isinstance(u, dict):
        return None
    if "total_tokens" in u:
        return int(u.get("total_tokens") or 0)
    if "totalTokenCount" in u:
        return int(u.get("totalTokenCount") or 0)
    n = sum(int(u.get(k) or 0) for k in ("prompt_tokens", "completion_tokens", "promptTokenCount", "candidatesTokenCount",
                                         "thoughtsTokenCount"))
    return n or None


def short_model(m):
    """模型名在镜片侧栏里显示得下：gemini-3-flash-preview → gm-3-flash，其余截到 16 字符。"""
    if not m:
        return None
    m = str(m)
    m = m.replace("gemini-", "gm-").replace("-preview", "")
    return m[:16]


# ---------------------------------------------------------------- 说谎概率（演示值，不是测谎）
PRESET_TAGS = ["在试探", "别急着解释", "话里有话", "想被接住", "情绪在线", "等你表态", "半开玩笑", "在铺垫"]
PRESET_KEYS = ("其实", "真的", "说实话", "老实说", "相信我", "绝对", "从来", "一直", "肯定", "发誓", "才没有", "没有啦", "当然",
               "骗你", "认真的", "不信", "随便", "都行", "无所谓", "没事")


class Gauge:
    """「说谎概率」仪表（演示值，不是测谎）：model = 模型疑点分平滑（EMA）；preset = 预设曲线（录演示视频用）。pct 0～100 整数。"""

    def __init__(self, mode="model", alpha=0.45, label="说谎概率", seed=3):
        self.mode = mode if mode in ("model", "preset") else "model"
        self.alpha = float(alpha)
        self.label = label
        self.value = None
        self.i = int(seed)
        self.spike = 0.0
        self.tag_i = 0

    def from_model(self, score):
        """模型疑点分（0～100）→ 平滑后的 pct；分数缺失 → None（仪表不动）。"""
        if score is None:
            return None
        s = max(0.0, min(100.0, float(score)))
        self.value = s if self.value is None else self.value * (1 - self.alpha) + s * self.alpha
        return int(round(self.value))

    def from_preset(self, heard=""):
        """预设曲线：每次（对方一句 / 一次读局）往前走一步，基线 15～45 缓慢起伏；对方话里有关键句（「其实」「说实话」「相信我」…）
        或每隔几步的「戏剧点」跳到 65～90，之后几步慢慢回落。"""
        self.i += 1
        i = self.i
        base = 30 + 11 * math.sin(i * 0.45) + 5 * math.sin(i * 1.3 + 1.0)
        key = any(k in (heard or "") for k in PRESET_KEYS)
        if key or i % 9 == 6:
            self.spike = 42 + 14 * abs(math.sin(i * 2.1))
        target = base + self.spike
        self.spike *= 0.55
        a = 0.85 if key or target > (self.value or 0) + 20 else 0.5
        self.value = target if self.value is None else self.value * (1 - a) + target * a
        self.value = max(3.0, min(96.0, self.value))
        return int(round(self.value))

    def preset_tags(self, n=2):
        out = []
        for _ in range(n):
            out.append(PRESET_TAGS[self.tag_i % len(PRESET_TAGS)])
            self.tag_i += 1
        return out

    def payload(self, pct):
        return {"label": self.label, "pct": int(pct), "demo": True}


def width_ok(s, max_w):
    return disp_width(s or "") <= max_w
