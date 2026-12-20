"""跟读滚动提词（KTV 式）+ 读局。

一轮（Round）= 对方一个问题的一次回答：
- 开头：提词模型（core/prompter.py）出的 1～2 行。对方说话期间按渐进转写预先写好、对方一停 0.3 秒就上镜；主人开口前，
  按完整转写出来的新开头和现在的差别大（相似度 < refresh_keep_sim）才整段换掉
- 跟读：主人一开口（主人声道 = 骨传导门控，本人说话 -22～-28 dBFS，≥ owner.speech_rms_dbfs 的 100ms 帧累计 start_voiced_s）
  → 已有的行全部冻结，之后只往后追加（Round.append 是唯一能改稿子的口子，显示前再核一遍前缀，违规计数应为 0）。
  位置 = 主人人声秒数 × 语速（默认 4.2 字/秒，按本场转写自校）+ 每约 1 秒把主人这段主人声道转一次（第二台 whisper）、
  按拼音模糊对齐修正。说完的行滚走（只往前滚，不回滚）
- 续写：剩下没念的不到 cont_when_left_lines 行 → 让快模型续 1～2 行（输入 = 对话 + 对方的问题 + 已给的稿 + 主人实际说的），
  顺着主人实际说到的地方接；模型输出【完】= 这段答完；一轮最多 max_round_lines 行；续写也过拦编造；快模型慢 / 报错补发 Gemini
- 收住：主人说过话后停 end_pause_s（1.5 秒）、对方又开口（全场声道有人声而主人声道没有，累计 other_voice_s）→ 本轮停止续写，
  镜片上的字留着，等下一轮的开头整屏换掉
读局（live_read）：对方说话期间按渐进转写（新增 ≥ read_min_new_chars 字、间隔 ≥ read_every_s）调模型，暗字 ≤ 2 行
  「像要问：… / 策略：…」；意思没变不刷；答案出来后只留 1 行，主人一开口清掉；不进冻结规则，但过拦编造。
显示（KtvOut）：roll 新写法（手机 routes 的 /text 带 roll 且眼镜 ≥ 0.4.0）或老写法 {"text": 当前行起最多 rows 行, "size": "21sp"}
  （读局行前加「◇」同屏）。文字变了才推；roll 只改 cur / done 的帧最多每秒 roll_max_hz 次、用 wait_ms=0（不等眼镜回执）。
打点：每轮一条 decisions.jsonl type=ktv（说完→第一行上镜、主人开口时刻、续写请求→首字→上镜、断流次数 / 时长、冻结违规、
  对齐修正），每次读局一条 type=ktv_read；tools/latency_report.py 出 KTV 一节。
策略线与慢脑：
- 续写不再自己喊停：收住只认主人停 end_pause_s / 对方开口 / 满 max_round_lines 行；【完】只在「再说就是重复」时允许（提示词）；
  「回头细说」「我留着」这类搪塞的分句上镜前去掉（strip_stall），缺主人本人情况时提示词要求给方法 / 原则 / 判断标准
- 策略线（core/strategy.py）：note 带时段 note_tag = read（对方说）/ next（主人说）/ guess（等对方）；主人说话时也不空
- 慢脑一行 deep（core/deep.py → set_deep）：roll 的 deep 字段，眼镜不认（手机 routes 的 /text 没写 deep 或眼镜 < 0.5.0）
  就退进 note 最后一行「◆…」，老写法在最后加一行「◆…」；KTV 进行中也不挡
- 镜像旁路（core/mirror.py）：每次推镜片，把「完整新写法」的 roll（带 note / note_tag / deep）原样抄一份给桌面镜像页
"""
import bisect
import collections
import difflib
import itertools
import re
import threading
import time

from . import audio as au
from . import factguard, pinyin
from .sentinel import t2s
from .util import iso_now, log

BPS = 32000
FRAME = 3200                      # 100ms PCM16 单声道
_HAN = re.compile(r"[㐀-鿿]")
_END_RE = re.compile(r"[【\[（(]\s*(?:完|答完|结束)\s*[】\]）)]")
_LEAD = "，,、。；;：: "
_ids = itertools.count(1)


def unit(ch):
    """一个字算几个「念的字」：汉字 / X 占位 1，ASCII 字母数字 0.5，标点空格 0（语速 4.2 字/秒按这个口径）。"""
    if _HAN.match(ch) or ch in "XＸ":
        return 1.0
    if ch.isalnum():
        return 0.5
    return 0.0


def units(s):
    return sum(unit(c) for c in s or "")


def locate(lines, pos, lag=0.0):
    """已念的字数 pos → (cur 行号, done 这行已念的字符数)。念完一行再多 lag 个字才算到下一行（免得估快了提前滚走）。"""
    if not lines:
        return 0, 0
    cum = 0.0
    for i, ln in enumerate(lines):
        u = units(ln)
        if i < len(lines) - 1 and pos >= cum + u + lag:
            cum += u
            continue
        rem, acc, done = pos - cum, 0.0, 0
        for j, ch in enumerate(ln):
            w = unit(ch)
            if w and acc + w > rem + 1e-6:
                break
            acc += w
            done = j + 1
        return i, done
    return len(lines) - 1, len(lines[-1])


def ver_ge(v, need):
    def t(x):
        return tuple(int(p) for p in re.findall(r"\d+", str(x or ""))[:3]) or (0,)
    return v is not None and t(v) >= t(need)


def similar_lines(a, b):
    sa, sb = "".join(a or []), "".join(b or [])
    sa, sb = re.sub(r"\W", "", sa), re.sub(r"\W", "", sb)
    if not sa and not sb:
        return 1.0
    return difflib.SequenceMatcher(None, sa, sb).ratio()


def strip_end(text):
    """→ (去掉【完】后的文字, 是否标了答完)。"""
    t = text or ""
    done = bool(_END_RE.search(t))
    t = _END_RE.sub("", t)
    bare = re.sub(r"\W", "", t)
    if bare in ("完", "答完", "答完了", "结束", "跳过"):
        return "", True
    return t, done


_STALL_RE = re.compile(r"回头(?:再|跟你|和你)?(?:细说|细聊|再说|说|聊|告诉你)|(?:以后|改天|下次)(?:再)?(?:细说|细聊|再说|聊)|"
                       r"我(?:先)?留着|(?:这块|这个|这部分)?先(?:不展开|卖个关子)|具体(?:的)?(?:我)?(?:回头|以后)")


def strip_stall(line):
    """搪塞的分句（「具体我回头细说」「X类这块我留着」）去掉，留下有内容的分句；整行都是搪塞 → 空串。"""
    if not line or not _STALL_RE.search(line):
        return line
    parts = re.split(r"([，,；;。！!？?])", line)
    keep, i = [], 0
    while i < len(parts):
        seg, sep = parts[i], parts[i + 1] if i + 1 < len(parts) else ""
        if seg.strip() and not _STALL_RE.search(seg):
            keep.append(seg + sep)
        i += 2
    out = "".join(keep).rstrip("，,；;、 ")
    return out if re.sub(r"\W", "", out) else ""


def stall_free(lines):
    return [y for y in (strip_stall(x) for x in lines or []) if y]


def parse_read_meta(text):
    """读局输出里的附带行（eq 包：「疑点：37｜在试探｜别急着解释」）→ (去掉这行后的文字, 疑点分 or None, 标签列表)。没有就原样。"""
    score, tags, keep = None, [], []
    for ln in (text or "").split("\n"):
        m = re.match(r"^\s*[\[【(（]?\s*(?:疑点|疑点分|说谎概率|谎言)\s*[\]】)）]?\s*[：:]?\s*(\d{1,3})\s*%?(.*)$", ln)
        if m:
            score = max(0, min(100, int(m.group(1))))
            tags += [t.strip() for t in re.split(r"[｜|/／、，,\s]+", m.group(2)) if t.strip()]
            continue
        m2 = re.match(r"^\s*(?:标签|tags?)\s*[：:]\s*(.+)$", ln, re.I)
        if m2:
            tags += [t.strip() for t in re.split(r"[｜|/／、，,\s]+", m2.group(1)) if t.strip()]
            continue
        keep.append(ln)
    return "\n".join(keep), score, tags[:3]


def align_pos(script_lines, said, est, tail_n=10, win=30, min_sim=0.55):
    """主人实际说的（转写）→ 他在稿子里说到哪（单位同 units）。只拿转写最后 tail_n 个汉字，在估计位置前后 win 个字里按拼音找最像的一段。
    → (位置或 None, 相似度)。"""
    han, upos, acc = [], [], 0.0
    for ln in script_lines:
        for ch in ln:
            acc += unit(ch)
            if _HAN.match(ch):
                han.append(ch)
                upos.append(acc)
    tail = "".join(_HAN.findall(t2s(said or "")))[-tail_n:]
    if len(tail) < 4 or not han:
        return None, 0.0
    c = bisect.bisect_left(upos, est)
    lo, hi = max(0, c - win), min(len(han), c + win)
    seg = "".join(han[lo:hi])
    if pinyin.available():
        sim, _a, b = pinyin.find(tail, seg)
    else:
        m = difflib.SequenceMatcher(None, tail, seg).find_longest_match(0, len(tail), 0, len(seg))
        sim, b = (m.size / len(tail)), m.b + m.size
    if sim < min_sim or b <= 0:
        return None, round(sim, 2)
    return upos[lo + b - 1], round(sim, 2)


# ---------------------------------------------------------------- 模型：快模型主 + Gemini 补发（同提词）
def race(prompter, systems, ctx, on_text=None, should_stop=None, max_tokens=96, temperature=0.3, tag="ktv"):
    """systems = {"fastllm": 提示词, "gemini": 提示词}。快模型发出 hedge_after_s 还没首字、或报错 → 补发 Gemini，谁先出字用谁，
    另一路停掉。→ {text, provider, model, t_sent, t_first, cost, errors, hedged}；两路都没出来 text = None。"""
    pc = prompter.c
    use_ds = prompter.provider() == "fastllm"
    hedge_s = float(pc.get("hedge_after_s", 1.0) or 0)
    cv = threading.Condition()
    st = {"owner": None}
    lanes = []

    def lane_cost(lane):
        u = (lane["out"] or {}).get("usage") or {}
        if not u:
            return 0.0
        if lane["provider"] == "fastllm":
            return prompter.ds.cost(u) if prompter.ds is not None else 0.0
        return prompter.price_fn(u) if prompter.price_fn else 0.0

    def run(lane):
        def on_t(piece, full):
            lane["full"] = full
            if lane["t_first"] is None and full.strip():
                lane["t_first"] = time.time()
            with cv:
                if st["owner"] is None and full.strip():
                    st["owner"] = lane
                    cv.notify_all()
                own = st["owner"] is lane
            if own and on_text is not None:
                on_text(piece, full)

        def stop(full):
            o = st["owner"]
            if o is not None and o is not lane:
                return True
            return bool(should_stop is not None and should_stop(full))

        lane["t_sent"] = time.time()
        for m in lane["models"]:
            try:
                lane["out"] = lane["client"].stream_text(m, lane["system"], ctx, temperature=temperature, max_tokens=max_tokens,
                                                         thinking_level=prompter.f.get("thinking_level"),
                                                         timeout=float(pc.get("timeout_s", 8)), on_text=on_t, should_stop=stop)
                lane["model"] = m
                break
            except Exception as e:  # noqa: BLE001
                lane["errors"].append(f"{type(e).__name__}: {e}"[:160])
                log.warning("%s 模型 %s 失败：%s", tag, m, e)
                if st["owner"] is lane:
                    break
        lane["cost"] = lane_cost(lane)
        if prompter.budget is not None and lane["cost"]:
            prompter.budget.add_usd(lane["cost"], tag)
        with cv:
            lane["done"] = True
            cv.notify_all()

    def start(provider, client, models, role):
        lane = {"provider": provider, "client": client, "models": models, "system": systems.get(provider) or "", "role": role,
                "out": None, "full": "", "t_first": None, "t_sent": None, "errors": [], "cost": 0.0, "done": False,
                "model": None}
        lanes.append(lane)
        threading.Thread(target=run, args=(lane,), name=f"{tag}-{provider}", daemon=True).start()
        return lane

    if use_ds:
        primary = start("fastllm", prompter.ds, [pc.get("fast_model") or "fast-model"], "primary")
    elif prompter.gemini is not None:
        primary = start("gemini", prompter.gemini, prompter.models(), "primary")
    else:
        return {"text": None, "errors": ["没有可用的模型"], "cost": 0.0}
    t0, hedged = time.time(), None
    with cv:
        while True:
            o = st["owner"]
            if o is not None and o["done"]:
                break
            if all(x["done"] for x in lanes):
                if use_ds and primary["out"] is None and prompter.gemini is not None and len(lanes) == 1:
                    hedged = "error"
                    start("gemini", prompter.gemini, prompter.models(), "fallback")
                    continue
                break
            if use_ds and hedged is None and hedge_s > 0 and primary["t_first"] is None and not primary["done"] and \
                    prompter.gemini is not None and time.time() - t0 >= hedge_s:
                hedged = "slow"
                start("gemini", prompter.gemini, prompter.models(), "hedge")
                continue
            cv.wait(0.02)
    o = st["owner"] or next((x for x in lanes if x["out"] is not None), None)
    text = None
    if o is not None:
        text = (o["out"] or {}).get("text") if o["out"] is not None else o["full"]
        if text is None:
            text = o["full"]
    return {"text": text, "provider": o["provider"] if o else None, "model": o["model"] if o else None,
            "t_sent": primary["t_sent"], "t_first": o["t_first"] if o else None,
            "cost": round(sum(x["cost"] for x in lanes), 7), "errors": [e for x in lanes for e in x["errors"]] or None,
            "hedged": hedged}


# ---------------------------------------------------------------- 一轮
class Round:
    def __init__(self, gen, lines, row=None, timing=None, src="cut", now=None):
        now = now or time.time()
        self.id = f"k{time.strftime('%H%M%S')}-{next(_ids)}"
        self.gen, self.src = gen, src
        self.lines = list(lines)
        self.final = False
        self.row = row or {}
        self.heard = (self.row.get("text") or "")[:200]
        self.timing = dict(timing or {})
        self.t_speech_end = self.timing.get("t_speech_end")
        self.t_created = now
        self.state = "pre"               # pre（主人还没开口，可整段换）/ speaking（冻结，只追加）/ ended
        self.frozen = None               # 主人开口后：已冻结的行（随追加一起长）
        self.violations = 0
        self.refreshed = self.refresh_kept = 0
        self.t_first_shown = None
        self.shown_t = {}                # 行号 → 第一次在镜片窗口里出现的时刻
        self.t_wearer = None               # 主人开口（第一帧人声）
        self.owner_pos0 = None           # 主人开口处在主人声道里的位置（对齐转写从这里起）
        self.voiced = 0.0                # 主人开口以来的人声秒数（帧 + 补齐的短停顿）
        self.vcheck = []                 # [(墙钟, 累计人声秒数)]：对齐时查「转写那段末尾时说了多少」
        self.last_voiced_t = None
        self.pos = 0.0
        self.pos_base = self.voiced_base = 0.0
        self.cur = 0
        self.done = -1
        self.said = ""                   # 主人实际说的（第二台 whisper 转写）
        self.said_full = True
        self.aligns = []                 # 对齐修正 [{t, delta, sim, pos}]
        self.conts = []                  # 续写记录
        self.cont_busy = False
        self.cont_empty = 0
        self.done_mark = False
        self.align_busy = False
        self.t_align = 0.0
        self.starve_n, self.starve_s, self._starve_t0 = 0, 0.0, None
        self.overrun_s, self._over_t0 = 0.0, None
        self.end_reason = None
        self.t_end = None
        self.hidden = False              # 收住后对方又说了新的、读局上来了：旧答案不再显示
        self.guard = []

    def total(self):
        return sum(units(x) for x in self.lines)

    def set_lines(self, lines):
        """开口前整段替换；开口后一律拒（计违规）。"""
        if self.state != "pre":
            self.violations += 1
            log.error("KTV %s：主人开口后有人想整段改稿（拒了）", self.id)
            return False
        self.lines = list(lines)
        return True

    def freeze(self):
        self.frozen = list(self.lines)

    def append(self, new):
        """唯一能在主人开口后改稿子的口子：只往后加整行。"""
        new = [x for x in new if x]
        if not new:
            return 0
        self.lines.extend(new)
        if self.frozen is not None:
            self.frozen.extend(new)
        return len(new)

    def frozen_ok(self, lines=None):
        lines = self.lines if lines is None else lines
        return self.frozen is None or lines[:len(self.frozen)] == self.frozen

    def voiced_at(self, t):
        i = bisect.bisect_right(self.vcheck, (t, float("inf")))
        return self.vcheck[i - 1][1] if i else 0.0

    def record(self):
        lat = None
        if self.t_speech_end and self.t_first_shown:
            lat = int((self.t_first_shown - self.t_speech_end) * 1000)
        return {"type": "ktv", "id": self.id, "src": self.src, "heard": self.heard, "utt": self.row.get("utt"),
                "speaker": self.row.get("speaker"), "lines": list(self.lines), "n_lines": len(self.lines),
                "end_reason": self.end_reason, "speech_end_to_first_ms": lat,
                "wearer_start_ms": int((self.t_wearer - self.t_first_shown) * 1000) if self.t_wearer and self.t_first_shown else None,
                "wearer_voiced_s": round(self.voiced, 1) if self.t_wearer else None, "pos": round(self.pos, 1),
                "total": round(self.total(), 1), "refreshed": self.refreshed or None, "refresh_kept": self.refresh_kept or None,
                "conts": self.conts or None, "done_mark": self.done_mark or None,
                "starve_n": self.starve_n, "starve_s": round(self.starve_s, 1), "overrun_s": round(self.overrun_s, 1) or None,
                "freeze_violations": self.violations, "aligns": self.aligns or None,
                "align_n": len(self.aligns), "said": self.said[:200] or None, "guard": self.guard or None,
                "t": {k: round(v, 3) for k, v in (("t_speech_end", self.t_speech_end), ("t_first_shown", self.t_first_shown),
                                                   ("t_wearer", self.t_wearer), ("t_end", self.t_end), ("t_created", self.t_created))
                      if v}}


# ---------------------------------------------------------------- 显示
class KtvOut:
    """KTV 的镜片推送：同一时刻最多一个在途 /text，新的覆盖旧的（不排队）。roll / 老写法按手机和眼镜版本选。"""

    def __init__(self, display, phone, k):
        self.display, self.phone, self.k = display, phone, k
        self.cv = threading.Condition()
        self.pending = None
        self.busy = False
        self.seq = 0
        self.content_w = None
        self.cols_fit = None
        self.sends = self.errors = 0
        self.on_sent = None
        self.last_mode = None
        self._ver_asked = 0.0
        self.mirror = None             # core.mirror.Mirror：桌面镜像页旁路（[mirror] url 有值才发）

    def mode(self):
        r = str(self.k.get("roll", "auto")).lower()
        if r in ("on", "true", "1"):
            return "roll"
        if r in ("off", "false", "0"):
            return "text"
        caps = getattr(self.phone, "caps", None) or {}
        if not caps.get("text_roll"):
            return "text"
        v = getattr(self.phone, "glass_ver", None)
        if v is None and time.time() - self._ver_asked > 30:
            self._ver_asked = time.time()
            threading.Thread(target=self._ask_ver, name="ktv-ver", daemon=True).start()
        return "roll" if ver_ge(v, self.k.get("roll_min_glass_ver", "0.4.0")) else "text"

    def deep_ok(self):
        """眼镜认 roll 的 deep 字段：手机 routes 的 /text 那行写了 deep，且眼镜 ≥ [hud] min_glass_ver（0.5.0）。"""
        if str(self.k.get("deep_field", "auto")).lower() in ("on", "true", "1"):
            return True
        caps = getattr(self.phone, "caps", None) or {}
        need = (self.k.get("deep_min_glass_ver") or "0.5.0")
        return bool(caps.get("text_deep")) and ver_ge(getattr(self.phone, "glass_ver", None), need)

    def _ask_ver(self):
        try:
            st = self.phone.status_lite(timeout=3)
            gd = st.get("glass_dev") if isinstance(st, dict) else None
            if isinstance(gd, dict) and gd.get("app_ver"):
                self.phone.glass_ver = gd["app_ver"]
        except Exception:  # noqa: BLE001
            pass

    def size_sp(self):
        fixed = int(self.k.get("size_sp", 0) or 0)
        if fixed:
            return fixed
        cols = max(1, int(self.k.get("cols", 20)))
        if not self.content_w:
            return int(self.k.get("size_default_sp", 21))
        sp = int(self.content_w // (cols + float(self.k.get("size_pad_cols", 1))))
        return max(int(self.k.get("size_min_sp", 12)), sp)

    def submit(self, payload, text, meta, wait_ms=None, mirror=None):
        with self.cv:
            self.pending = (payload, text, meta, wait_ms, mirror)
            if not self.busy:
                self.busy = True
                threading.Thread(target=self._drain, name="ktv-push", daemon=True).start()

    def _drain(self):
        while True:
            with self.cv:
                item, self.pending = self.pending, None
                if item is None:
                    self.busy = False
                    self.cv.notify_all()
                    return
            payload, text, meta, wait_ms, mirror = item
            if ("roll" in payload and payload["roll"] is not None) or (mirror and mirror.get("roll") is not None):
                self.seq += 1
                if "roll" in payload and payload["roll"] is not None:
                    payload = dict(payload, roll=dict(payload["roll"], seq=self.seq))
            if mirror is not None and self.mirror is not None and self.mirror.on():
                self.mirror.post("/text", {"roll": dict(mirror["roll"], seq=self.seq) if mirror.get("roll") else None})
            t0 = time.time()
            r = self.display.show_raw(payload, text, owner="ktv", wait_ms=wait_ms)
            t1 = time.time()
            ok = not (isinstance(r, dict) and r.get("ok") is False and r.get("error"))
            self.sends += 1
            if not ok:
                self.errors += 1
            if isinstance(r, dict):
                gr = r.get("glass_reply") if isinstance(r.get("glass_reply"), dict) else {}
                cw = r.get("content_w") or gr.get("content_w")
                if cw:
                    try:
                        self.content_w = float(cw)
                    except (TypeError, ValueError):
                        pass
                self.cols_fit = r.get("roll_cols_fit") or gr.get("roll_cols_fit") or self.cols_fit
            if self.on_sent is not None and ok:
                try:
                    self.on_sent(meta, t0, t1, r)
                except Exception as e:  # noqa: BLE001
                    log.warning("KTV 上镜回调出错：%s", e)
            with self.cv:
                self.cv.notify_all()

    def idle(self, timeout=2.0):
        end = time.time() + timeout
        with self.cv:
            while self.busy or self.pending is not None:
                left = end - time.time()
                if left <= 0:
                    return False
                self.cv.wait(left)
        return True


# ---------------------------------------------------------------- 控制器
class Ktv:
    def __init__(self, cfg, display, store, prompter, phone=None, budget=None):
        self.cfg = cfg
        self.k = cfg.get("ktv") or {}
        self.display, self.store, self.prompter, self.budget = display, store, prompter, budget
        self.phone = phone or getattr(display, "phone", None)
        self.out = KtvOut(display, self.phone, self.k)
        self.out.on_sent = self._on_sent
        self.lock = threading.RLock()
        self.round = None
        self.rounds = collections.OrderedDict()      # id → Round（最近几轮，上镜回调用）
        self.queued = None                            # 主人正在念时来的新开头：本轮收住后再上
        self.rate = float(self.k.get("rate_cps", 4.2))
        self.rate_n = 0
        self.note, self.note_t, self.note_utt, self.note_src = [], 0.0, None, None
        self.read = {"utt": None, "units": 0.0, "t_call": 0.0, "busy": False, "n": 0, "shown": 0, "refresh": 0,
                     "first_shown": False}
        self.other_at = 0.0
        self.sess = None
        self.scene = None
        self.tap = None
        self.asr = None
        self.opos = None
        self.ohist = collections.deque(maxlen=40)
        self.last_ov_t = None
        self.last_key = None
        self.last_push_t = 0.0
        self.stats = collections.Counter()
        self.hud_off_done = False
        self.note_tag = None                         # 策略线时段：read / next / guess（roll 的 note_tag）
        self.note_round = None                       # next / guess 那份属于哪一轮
        self.deep, self.deep_t, self.deep_src = "", 0.0, None   # 慢脑一行（core/deep.py）
        self.pack = None                             # core.pack.PackManager：读局附带的疑点分 → 仪表
        self.deep_thinker = None                     # core.deep.DeepThinker（[deep] trigger = both 时主人答完也想一次）
        from .strategy import Strategy
        self.strategy = Strategy(self)

    # ------------------------------------------------------------ 开关
    def enabled(self):
        return bool(self.k.get("enable", True))

    def busy(self):
        """有一轮正在念（或开头挂着等主人开口）：哨兵的自动快反、慢思考下区别来打断。"""
        r = self.round
        return r is not None and r.state in ("pre", "speaking") and bool(r.lines)

    def wearer_speaking(self):
        """主人正在跟读（冻结后、还没收住）：这时全场声道里的是主人自己，渐进转写不用转（省 GPU 给截句和对齐）。"""
        r = self.round
        return r is not None and r.state == "speaking"

    def start_session(self, s, scene, tap, asr):
        self.sess, self.scene, self.tap, self.asr = s, scene, tap, asr
        self.opos = None
        self.ohist.clear()
        self.last_key = None
        if self.k.get("hide_hud", True):
            self.hide_hud()
        th = threading.Thread(target=self._loop, args=(s,), name="ktv", daemon=True)
        s.threads.append(th)
        th.start()

    def stop_session(self, s, reason="场景已关"):
        with self.lock:
            r = self.round
            if r is not None and r.state != "ended":
                self._end(r, "scene_off")
            self.round = None
            self.queued = None
            self.note = []
            self.note_tag = None
            self.deep, self.deep_t = "", 0.0
        if self.sess is s:
            self.sess = None

    def hide_hud(self):
        """场景开 / 恢复时关掉镜片顶部 HUD（约占 100px）。幂等；手机没有 /ear/cfg 或失败只记日志。"""
        if self.phone is None or not hasattr(self.phone, "ear_cfg"):
            return

        def go():
            try:
                r = self.phone.ear_cfg({"hud": False})
                self.hud_off_done = True
                log.info("KTV：已让眼镜关顶部 HUD（%s）", (r or {}).get("code") or "ok")
            except Exception as e:  # noqa: BLE001
                log.info("KTV：关 HUD 没成（%s），不影响提词", e)
        threading.Thread(target=go, name="ktv-hud", daemon=True).start()

    # ------------------------------------------------------------ 提词来的开头
    def offer(self, s, g, lines, final, row=None, timing=None, src="cut"):
        """prompter 出了（或流式出了一部分）开头。→ {action, round}。action：new / update / refresh / keep / wait_final / queued / stale。"""
        lines = [x for x in (lines or []) if x]
        if self.k.get("strip_stall", True):
            lines = stall_free(lines)
        if not lines:
            return {"action": "empty"}
        now = time.time()
        timing = dict(timing or {})
        with self.lock:
            r = self.round
            t_end = timing.get("t_speech_end")
            if r is not None and r.gen == g:
                action = "update"
                if r.state == "pre":
                    if lines != r.lines:
                        r.set_lines(lines)
                elif r.state == "speaking":
                    if len(lines) > len(r.lines) and lines[:len(r.lines)] == r.lines:
                        r.append(lines[len(r.lines):])        # 主人开口时开头还没流完：后面的整行照加，前面一字不动
                    else:
                        action = "frozen"
                r.final = r.final or final
                if t_end and not r.t_speech_end:
                    r.t_speech_end = t_end
            elif r is not None and g < r.gen:
                action = "stale"
            elif r is not None and r.state == "speaking":
                self.queued = (g, lines, row, timing, src, now)
                action = "queued"
            elif r is not None and r.state == "pre" and r.t_first_shown is not None and \
                    not (t_end and r.t_speech_end and t_end > r.t_speech_end + 0.5):
                # 同一句话、开口前出了新开头（按完整转写写的）：差别大才换
                if not final:
                    action = "wait_final"
                elif similar_lines(lines, r.lines) >= float(self.k.get("refresh_keep_sim", 0.6)):
                    r.refresh_kept += 1
                    r.gen = max(r.gen, g)
                    action = "keep"
                else:
                    r.set_lines(lines)
                    r.gen, r.src, r.final = g, src, True
                    r.refreshed += 1
                    if row:
                        r.row, r.heard = row, (row.get("text") or "")[:200]
                    action = "refresh"
            else:
                if r is not None and r.state != "ended":
                    self._end(r, "replaced")
                r = Round(g, lines, row, timing, src, now)
                r.final = final
                self.round = r
                self.rounds[r.id] = r
                while len(self.rounds) > 8:
                    self.rounds.popitem(last=False)
                self.stats["rounds"] += 1
                action = "new"
            info = {"action": action, "round": r.id if r is not None else None}
        if action in ("new", "update", "refresh"):
            self._render(time.time(), force=True)
        return info

    def wait_shown(self, rid, timeout=3.0):
        """这一轮第一次上镜的时刻（等推完）。"""
        end = time.time() + timeout
        while time.time() < end:
            r = self.rounds.get(rid)
            if r is None:
                return None
            if r.t_first_shown is not None:
                return r.t_first_shown
            time.sleep(0.02)
        return None

    # ------------------------------------------------------------ 场景来的信号
    def on_other_voice(self, t):
        """全场声道有人声、主人声道没有，累计够 other_voice_s：对方又开口了。"""
        self.other_at = max(self.other_at, t)

    def on_other_utt(self, row):
        """L0 截下的一句「对方」（兜底信号）：开头之后才开始说的，算对方又开口。"""
        r = self.round
        if r is not None and r.state == "speaking" and row.get("t") and row["t"] > (r.t_wearer or r.t_created) + 0.3:
            self.other_at = max(self.other_at, row.get("end") or row["t"])

    # ------------------------------------------------------------ 主循环
    def _loop(self, s):
        tick = float(self.k.get("tick_s", 0.1))
        while not s.stop.wait(tick):
            try:
                self.tick(s, time.time())
            except Exception as e:  # noqa: BLE001
                log.exception("KTV 循环出错：%s", e)
                self.stats["errors"] += 1

    def tick(self, s, now):
        if getattr(s, "paused_wear", False):
            with self.lock:
                r = self.round
                if r is not None and r.state != "ended":
                    self._end(r, "paused")
            self.opos = None
            return
        self._poll_owner(now)
        with self.lock:
            r = self.round
            if r is not None and r.state != "ended":
                self._advance(r, now)
                self._check_end(r, now)
            if self.round is not None and self.round.state == "ended" and self.queued is not None:
                g, lines, row, timing, src, t_q = self.queued
                self.queued = None
                if time.time() - t_q <= float(self.k.get("queued_max_age_s", 6.0)):
                    nr = Round(g, lines, row, timing, src, now)
                    nr.final = True
                    self.round = nr
                    self.rounds[nr.id] = nr
                    self.stats["rounds"] += 1
            max_age = float(self.k.get("note_max_age_s", 15)) if (self.note_tag or "read") == "read" else \
                float(self.k.get("strategy_max_age_s", 45))
            if self.note and now - self.note_t > max_age and (self.round is None or self.round.state != "pre"):
                self.note = []
            if self.deep and now - self.deep_t > float((self.cfg.get("deep") or {}).get("show_s", 60)):
                self.deep = ""
        r = self.round
        if r is not None and r.state == "speaking":
            self._maybe_cont(s, r, now)
            self._maybe_align(s, r, now)
        try:
            self.strategy.tick(s, now)
        except Exception as e:  # noqa: BLE001
            log.warning("策略线触发出错：%s", e)
        self._render(now)

    def _oring(self):
        tap = self.tap
        if tap is None or not hasattr(tap, "rings") or "audio" not in tap.rings:
            return None
        if hasattr(tap, "fresh") and not tap.fresh("audio"):
            return None
        return tap.rings["audio"]

    def _poll_owner(self, now):
        ring = self._oring()
        if ring is None:
            return
        tot = ring.total
        if self.opos is None or tot < self.opos or tot - self.opos > 3 * BPS:
            self.opos = tot - tot % 2
            return
        n = (tot - self.opos) // FRAME
        if n <= 0:
            return
        pcm = ring.slice_total(self.opos, self.opos + n * FRAME)
        if len(pcm) < n * FRAME:
            self.opos = tot - tot % 2
            return
        thr = float(self.k.get("owner_thr_dbfs") or self.cfg["owner"]["speech_rms_dbfs"])
        for i in range(n):
            fpos = self.opos + i * FRAME
            lv = au.rms_dbfs(pcm[i * FRAME:(i + 1) * FRAME])
            self._owner_frame(ring.wall_at(fpos + FRAME), lv >= thr, fpos)
        self.opos += n * FRAME

    def _owner_frame(self, t, voiced, fpos=None):
        """主人声道一帧（100ms）：主人开口检测、人声秒数（短停顿补齐，和「人声段」口径一致）。"""
        bridge = float(self.k.get("gap_bridge_s", 0.3))
        self.ohist.append((t, voiced, fpos))
        with self.lock:
            r = self.round
            if r is None or r.state == "ended":
                if voiced:
                    self.last_ov_t = t
                return
            if r.state == "pre" and voiced and r.t_first_shown is not None:
                win = float(self.k.get("start_window_s", 0.6))
                rec = [x for x in self.ohist if x[1] and x[0] > t - win and x[0] > r.t_first_shown]
                if len(rec) * 0.1 >= float(self.k.get("start_voiced_s", 0.3)) - 1e-6:
                    self._start_speaking(r, rec[0][0] - 0.1, rec[0][2])
                    self.last_ov_t = None
                    for x in rec:
                        self._count_voiced(r, x[0], bridge)
                    return
            if r.state == "speaking" and voiced:
                self._count_voiced(r, t, bridge)
        if voiced:
            self.last_ov_t = t

    def _count_voiced(self, r, t, bridge):
        add = 0.1
        if r.last_voiced_t is not None:
            gap = t - r.last_voiced_t - 0.1
            if 0 < gap <= bridge + 1e-6:
                add += gap
        r.voiced += add
        r.last_voiced_t = t
        r.vcheck.append((t, r.voiced))

    def _start_speaking(self, r, t0, fpos):
        r.state = "speaking"
        r.t_wearer = t0
        r.freeze()
        r.pos = r.pos_base = r.voiced_base = 0.0
        r.cur, r.done = 0, 0
        if fpos is not None:
            r.owner_pos0 = max(0, fpos - int(0.3 * BPS) // 2 * 2)
        self.note = []                 # 读局：主人一开口清掉
        self.stats["wearer_started"] += 1
        log.info("KTV %s：主人开口了（开头 %d 行冻结）", r.id, len(r.lines))

    def _advance(self, r, now):
        if r.state != "speaking":
            return
        r.pos = r.pos_base + (r.voiced - r.voiced_base) * self.rate
        cur, done = locate(r.lines, r.pos, float(self.k.get("scroll_lag_chars", 1.0)))
        if cur > r.cur:
            r.cur, r.done = cur, done
        elif cur == r.cur:
            r.done = done
        else:
            r.done = 0                      # 估过头了、对齐拉回来：不回滚，只把这行的暗字收回
        talking = r.last_voiced_t is not None and now - r.last_voiced_t <= float(self.k.get("talking_window_s", 0.35))
        left = r.total() - r.pos
        dry = talking and left <= 0.5
        more = not r.done_mark and len(r.lines) < int(self.k.get("max_round_lines", 8))
        if dry and more:
            if r._starve_t0 is None:
                r._starve_t0 = now
                r.starve_n += 1
                self.stats["starve"] += 1
        elif r._starve_t0 is not None:
            r.starve_s += now - r._starve_t0
            r._starve_t0 = None
        if dry and not more:
            if r._over_t0 is None:
                r._over_t0 = now
        elif r._over_t0 is not None:
            r.overrun_s += now - r._over_t0
            r._over_t0 = None

    def _check_end(self, r, now):
        if r.state == "speaking":
            if self.other_at and self.other_at > (r.t_wearer or 0) + 0.3:
                return self._end(r, "other")
            if r.last_voiced_t is not None and now - r.last_voiced_t > float(self.k.get("end_pause_s", 1.5)) and \
                    (self._oring() is None or self._owner_fresh(now)):
                return self._end(r, "pause")
        elif r.state == "pre" and now - r.t_created > float(self.k.get("pre_max_s", 30)):
            return self._end(r, "no_answer")

    def _owner_fresh(self, now):
        return bool(self.ohist) and now - self.ohist[-1][0] < 1.0

    def _end(self, r, reason):
        if r.state == "ended":
            return
        now = time.time()
        if r._starve_t0 is not None:
            r.starve_s += now - r._starve_t0
            r._starve_t0 = None
        if r._over_t0 is not None:
            r.overrun_s += now - r._over_t0
            r._over_t0 = None
        r.state, r.end_reason, r.t_end = "ended", reason, now
        self.stats["end_" + reason] += 1
        rec = r.record()
        rec["rate_cps"] = round(self.rate, 2)
        rec["mode"] = self.out.last_mode
        rec["scene"] = getattr(self.sess, "id", None)
        rec["at"] = iso_now()
        try:
            self.store.append("decisions.jsonl", rec)
        except Exception as e:  # noqa: BLE001
            log.warning("记 KTV 失败：%s", e)
        log.info("KTV %s 收住（%s）：%d 行，主人人声 %.1f 秒，续写 %d 次，断流 %d 次 %.1f 秒，冻结违规 %d，说完→第一行 %s ms",
                 r.id, reason, len(r.lines), r.voiced, len(r.conts), r.starve_n, r.starve_s, r.violations,
                 rec.get("speech_end_to_first_ms"))
        dt = self.deep_thinker
        if reason == "pause" and dt is not None and self.sess is not None and \
                str((self.cfg.get("deep") or {}).get("trigger", "other")) == "both" and dt.enabled():
            dt.submit(self.sess, None, why="wearer_done")

    # ------------------------------------------------------------ 续写
    def _maybe_cont(self, s, r, now):
        k = self.k
        if r.cont_busy or r.done_mark or r.state != "speaking":
            return
        if len(r.lines) >= int(k.get("max_round_lines", 8)):
            return
        if r.cont_empty >= int(k.get("cont_max_empty", 3)) or now < getattr(r, "cont_retry_at", 0):
            return
        cols = int(k.get("cols", 20))
        if r.total() - r.pos >= float(k.get("cont_when_left_lines", 1.5)) * cols:
            return
        if self.budget is not None and not self.budget.usd_ok():
            return
        if self.prompter is None or (self.prompter.ds is None and self.prompter.gemini is None):
            return
        r.cont_busy = True
        threading.Thread(target=self._cont, args=(s, r), name="ktv-cont", daemon=True).start()

    def cont_input(self, s, r):
        p = self.prompter
        base = p.build_input(s, r.row) if r.row.get("text") else ""
        said = r.said if r.said else "（还没转写出来）"
        if r.said and not r.said_full:
            said = "……" + said
        script = "\n".join(r.lines)
        cap = int(self.k.get("max_round_lines", 8))
        return (base + f"【对方的问题】{r.heard}\n"
                f"【镜片上已给的稿】（主人照着念的，已经显示、不能改）\n{script}\n"
                f"【主人实际说到】{said}（转写可能有错字；主人没照念的，以他实际说的为准）\n"
                f"【他大约念到】第 {r.cur + 1} 行\n"
                f"【这一轮】已给 {len(r.lines)} 行，最多 {cap} 行；主人还在说，接着往下推\n")

    def _cont(self, s, r):
        k = self.k
        rec = {"t_req": round(time.time(), 3), "n0": len(r.lines)}
        cols = int(k.get("cols", 20))
        cap = int(k.get("max_round_lines", 8))
        per = int(k.get("cont_lines", 2))
        added = []
        try:
            p = self.prompter
            ctx = self.cont_input(s, r)
            name = k.get("cont_prompt") or "ktv_cont.md"
            systems = {"fastllm": p.prompt_text(name), "gemini": p.prompt_text(k.get("cont_prompt_gemini") or name)}
            known = self._known(s, r)
            st = {"done": 0, "n": 0}
            from .prompter import norm, wrap_lines

            def take(raw):
                if r.done_mark:
                    return
                txt, end = strip_end(raw)
                lines = wrap_lines(txt, cols, per + 1) if txt.strip() else []
                if lines and k.get("strip_stall", True):
                    lines = stall_free(lines)
                if lines and p.c.get("fact_guard", True):
                    lines, notes = factguard.guard_lines(lines, known, r.heard)
                    if notes:
                        r.guard += notes
                lines = [x.lstrip(_LEAD) for x in lines if x.lstrip(_LEAD)]
                # 别把刚给过的那行再给一遍（快模型常先重复稿子最后一行；去掉标点后相似度 > 0.9 也算重复）
                # 实测 eq 包的续写常把稿里更早的行（或其中一个分句）再写一遍：比对整轮的稿，
                # 去掉标点后整行出现在已给的稿里（≥ 5 个字）、和稿里某行相似度 > cont_dup_sim（默认 0.9；eq 包 0.75）也算重复；
                # 行首重复的分句（≥ 4 个字）去掉留后半（后半不到 5 个字整行不要）
                done_txt = norm("".join(r.lines))
                dup_sim = float(k.get("cont_dup_sim", 0.9))

                def dedup(x):
                    parts = re.split(r"(?<=[，,；;])", x)
                    cut = False
                    while len(parts) > 1 and len(norm(parts[0])) >= 4 and norm(parts[0]) in done_txt:
                        parts, cut = parts[1:], True
                    x = "".join(parts).strip()
                    if not norm(x) or (len(norm(x)) >= 5 and norm(x) in done_txt) or (cut and len(norm(x)) < 5):
                        return ""                  # 去掉重复分句后只剩「就躺着」「我照办」这种半截：整行不要
                    return "" if any(similar_lines([x], [y]) > dup_sim for y in r.lines) else x
                lines = [y for y in (dedup(x) for x in lines) if y]
                with self.lock:
                    if r.state == "ended":
                        return
                    room = cap - len(r.lines)
                    if lines and room > 0 and st["n"] < per + 1:
                        lines = lines[:min(room, per + 1 - st["n"])]
                        if r.state == "pre":
                            r.lines.extend(lines)
                        else:
                            r.append(lines)
                        st["n"] += len(lines)
                        added.extend(lines)
                        if "t_append" not in rec:
                            rec["t_append"] = round(time.time(), 3)
                    if end:
                        r.done_mark = True
                if lines:
                    self._render(time.time(), force=True)

            def on_text(piece, full):
                while True:
                    i = full.find("\n", st["done"])
                    if i < 0:
                        break
                    take(full[st["done"]:i])
                    st["done"] = i + 1

            def should_stop(full):
                return r.state == "ended" or r.done_mark or len(r.lines) >= cap

            out = race(p, systems, ctx, on_text=on_text, should_stop=should_stop,
                       max_tokens=int(k.get("cont_max_tokens", 96)), temperature=float(p.c.get("temperature", 0.3)),
                       tag="ktv续写")
            if out.get("text") is not None:
                take(out["text"][st["done"]:])
            rec.update(provider=out.get("provider"), model=out.get("model"), hedged=out.get("hedged"), cost_usd=out.get("cost"),
                       errors=out.get("errors"), raw=(out.get("text") or "")[:160])
            if out.get("t_first"):
                rec["t_first"] = round(out["t_first"], 3)
                rec["first_ms"] = int((out["t_first"] - out["t_sent"]) * 1000)
        except Exception as e:  # noqa: BLE001
            log.exception("KTV 续写出错：%s", e)
            rec["errors"] = [str(e)[:160]]
        finally:
            rec["added"] = added
            rec["done_mark"] = r.done_mark or None
            if added:
                r.cont_empty = 0
            else:
                r.cont_empty += 1
                r.cont_retry_at = time.time() + 1.0
            r.conts.append(rec)
            r.cont_busy = False
            self.stats["conts"] += 1

    def _known(self, s, r):
        """拦编造的「已知」：对话 / 指挥单 / 档案（同提词）+ 这一轮已给的稿 + 主人自己说出来的。"""
        extra = "\n".join(r.lines) + "\n" + (r.said or "") + "\n" + r.heard
        try:
            kn = self.prompter._known(s, r.row) if r.row.get("text") else None
            return factguard.Known((kn.text if kn is not None else "") + "\n" + extra)
        except Exception:  # noqa: BLE001
            return factguard.Known(extra)

    # ------------------------------------------------------------ 对齐（第二台 whisper 转主人说的）
    def _maybe_align(self, s, r, now):
        k = self.k
        if not k.get("align", True) or r.align_busy or r.owner_pos0 is None:
            return
        if now - r.t_align < float(k.get("align_every_s", 1.0)):
            return
        if r.last_voiced_t is None or now - r.last_voiced_t > 1.0 or r.voiced < float(k.get("align_min_voiced_s", 1.0)):
            return
        ring = self._oring()
        asr = (getattr(self.scene, "asr_owner", None) or self.asr) if self.scene is not None else self.asr
        if ring is None or asr is None:
            return
        r.align_busy, r.t_align = True, now
        threading.Thread(target=self._align, args=(r, ring, asr), name="ktv-align", daemon=True).start()

    def _align(self, r, ring, asr):
        k = self.k
        try:
            end = ring.total - ring.total % 2
            max_b = int(float(k.get("align_max_s", 9.0)) * BPS) // 2 * 2
            a = max(r.owner_pos0, end - max_b)
            pcm = ring.slice_total(a, end)
            if len(pcm) < BPS // 2:
                return
            t_cov = ring.wall_at(end)
            ac_cfg = self.cfg.get("asr") or {}
            ac = int(ac_cfg.get("l0_audio_ctx", 0) or 0) or None
            prompt = ac_cfg.get("l0_prompt") or None
            tr = asr.transcribe_pcm(pcm, audio_ctx=ac, prompt=prompt, priority=float(k.get("align_priority", 2)))
            pre = (prompt or "").split("。")[0]
            said = "".join(x["text"] for x in tr.get("segments") or [] if x.get("text") and not (pre and pre in x["text"]))
            self.stats["align_asr"] += 1
            with self.lock:
                if r.state == "ended":
                    r.said = r.said or said
                    return
                r.said, r.said_full = said, a == r.owner_pos0
                vs_cov = r.voiced_at(t_cov)
                u = units(said)
                if r.said_full and vs_cov >= 2.0 and u >= 6 and k.get("rate_adapt", True):
                    obs = min(float(k.get("rate_max", 7.0)), max(float(k.get("rate_min", 2.5)), u / vs_cov))
                    a_ = float(k.get("rate_alpha", 0.3))
                    self.rate = self.rate * (1 - a_) + obs * a_
                    self.rate_n += 1
                est_cov = r.pos_base + (vs_cov - r.voiced_base) * self.rate
                pos_cov, sim = align_pos(r.lines, said, est_cov, int(k.get("align_tail_chars", 10)),
                                         int(k.get("align_window_chars", 30)), float(k.get("align_min_sim", 0.55)))
                if pos_cov is None:
                    return
                new = pos_cov + max(0.0, r.voiced - vs_cov) * self.rate
                old = r.pos_base + (r.voiced - r.voiced_base) * self.rate
                delta = new - old
                if abs(delta) >= float(k.get("align_min_delta", 1.0)):
                    r.pos_base, r.voiced_base = new, r.voiced
                    r.aligns.append({"t": round(time.time(), 2), "delta": round(delta, 1), "sim": sim, "pos": round(new, 1),
                                     "asr_ms": tr.get("asr_ms")})
                    self.stats["align_fix"] += 1
        except Exception as e:  # noqa: BLE001
            log.warning("KTV 对齐转写出错：%s", e)
        finally:
            r.align_busy = False

    # ------------------------------------------------------------ 读局
    def on_partial(self, s, row, info):
        """渐进转写出了对方这半句（还在说）：新增够多就调读局模型。info：start_pos、t_start、t_cov（转写覆盖到的说话时刻）。"""
        k = self.k
        if not k.get("live_read", True) or self.prompter is None:
            return
        text = row.get("text") or ""
        now = time.time()
        st = self.read
        with self.lock:
            r = self.round
            if r is not None and r.state == "speaking":
                return
            if st["utt"] != info.get("start_pos"):
                st.update(utt=info.get("start_pos"), units=0.0, t_utt=info.get("t_start"), first_shown=False)
            if st["busy"]:
                return
            if units(text) - st["units"] < float(k.get("read_min_new_chars", 8)):
                return
            if now - st["t_call"] < float(k.get("read_every_s", 1.5)):
                return
            if self.budget is not None and not self.budget.usd_ok():
                self.stats["read_budget"] += 1
                return
            st.update(busy=True, t_call=now, units=units(text))
            st["n"] += 1
        threading.Thread(target=self._read, args=(s, row, dict(info)), name="ktv-read", daemon=True).start()

    def read_input(self, s, row):
        p = self.prompter
        base = p.build_input(s, row)
        base = base.replace("【刚说完】", "【对方正在说（还没说完，转写可能有错字）】")
        return base

    def _read(self, s, row, info):
        k = self.k
        rec = {"type": "ktv_read", "scene": getattr(s, "id", None), "heard": (row.get("text") or "")[:200],
               "utt_start": info.get("start_pos"), "t": {}}
        t_call = time.time()
        try:
            p = self.prompter
            name = k.get("read_prompt") or "ktv_read.md"
            systems = {"fastllm": p.prompt_text(name), "gemini": p.prompt_text(k.get("read_prompt_gemini") or name)}
            out = race(p, systems, self.read_input(s, row), max_tokens=int(k.get("read_max_tokens", 64)),
                       temperature=float(p.c.get("temperature", 0.3)), tag="读局")
            from .prompter import classify, wrap_lines
            txt = out.get("text") or ""
            txt, score, tags = parse_read_meta(txt)
            if score is not None or tags:
                rec["suspect"], rec["tags"] = score, tags or None
            if self.pack is not None:
                try:
                    g = self.pack.on_read(score, tags, row.get("text") or "")
                    if g:
                        rec["hud"] = g
                except Exception as e:  # noqa: BLE001
                    log.warning("仪表更新出错：%s", e)
            if p.hud is not None:
                p.hud.tele(asr_ms=info.get("asr_ms"), llm_ms=int((out["t_first"] - out["t_sent"]) * 1000)
                           if out.get("t_first") and out.get("t_sent") else None, model=out.get("model"), usage=out.get("usage"))
            cols = int(k.get("cols", 20)) - 1
            lines = []
            if classify(txt) == "prompt":
                raw = [x for x in txt.replace("\r", "").split("\n") if x.strip()]
                # 模型给了两行（心思 / 策略）时逐行截宽。整段折行的话，第一行超宽会把第二行「策略」并进去截掉，
                # 答案出来后只留 note[-1:] 时镜片上是半句心思 + 半句策略。只有一行才折成两行。
                lines = [y for x in raw[:2] for y in wrap_lines(x, cols, 1)][:2] if len(raw) >= 2 else wrap_lines(txt, cols, 2)
            if lines and p.c.get("fact_guard", True):
                lines, notes = factguard.guard_lines(lines, p._known(s, row), row.get("text") or "")
                if notes:
                    rec["guard"] = notes
            rec.update(provider=out.get("provider"), cost_usd=out.get("cost"), hedged=out.get("hedged"), errors=out.get("errors"),
                       raw=txt[:120], lines=lines or None)
            rec["t"] = {kk: round(v, 3) for kk, v in (("t_utt_start", info.get("t_start")), ("t_cov", info.get("t_cov")),
                                                       ("t_call", t_call), ("t_first", out.get("t_first"))) if v}
            now = time.time()
            with self.lock:
                r = self.round
                st = self.read
                if not lines:
                    action = "skip"
                elif (r is not None and r.state == "speaking") or st["utt"] != info.get("start_pos"):
                    action = "stale"
                elif self.note and self.note_tag in (None, "read") and \
                        similar_lines(lines, self.note) >= float(self.k.get("read_keep_sim", 0.6)):
                    action = "same"
                else:
                    action = "refresh" if self.note and self.note_tag in (None, "read") and \
                        self.note_utt == info.get("start_pos") else "shown"
                    self.note, self.note_t, self.note_utt, self.note_tag = lines, now, info.get("start_pos"), "read"
                    if r is not None and r.state == "ended":
                        r.hidden = True
                    if action == "refresh":
                        st["refresh"] += 1
                    st["shown"] += 1
                    rec["first_of_utt"] = not st["first_shown"] or None
                    st["first_shown"] = True
                    self.note_src = rec
            rec["action"] = action
            if action in ("shown", "refresh"):
                self._render(now, force=True)
                self.out.idle(1.5)
                ts = rec["t"].get("t_shown")
                if ts:
                    if info.get("t_start"):
                        rec["lag_from_start_ms"] = int((ts - info["t_start"]) * 1000)
                    if info.get("t_cov"):
                        rec["lag_from_cov_ms"] = int((ts - info["t_cov"]) * 1000)
        except Exception as e:  # noqa: BLE001
            log.exception("读局出错：%s", e)
            rec["errors"] = [str(e)[:160]]
            rec["action"] = "error"
        finally:
            self.read["busy"] = False
            self.stats["read_" + str(rec.get("action"))] += 1
            rec["at"] = iso_now()
            try:
                self.store.append("decisions.jsonl", rec)
            except Exception:  # noqa: BLE001
                pass

    def set_note_locked(self, lines, tag, src=None, rid=None):
        """策略线（core/strategy.py）换一份 note（调用方已持 self.lock）。rid = 这份 next / guess 属于哪一轮。"""
        self.note, self.note_t, self.note_tag, self.note_utt = list(lines), time.time(), tag, None
        self.note_src, self.note_round = src, rid

    def set_deep(self, text, src=None):
        """慢脑一行（core/deep.py）。→ shown / same。KTV 进行中也上（只换 deep，不动答案和策略线）。"""
        text = (text or "").strip()
        with self.lock:
            if text == self.deep:
                self.deep_t = time.time()
                return "same"
            self.deep, self.deep_t, self.deep_src = text, time.time(), src
        self.stats["deep_shown"] += 1
        self._render(time.time(), force=True)
        return "shown"

    def _note_view(self, r, now):
        """策略线这一刻显示哪几行（按时段）：
        - read（对方说）：答案出来后只留策略那行；主人开口清掉；本轮收住后对方又说了新的才显示
        - next（主人说）：只在这一轮主人说话期间显示
        - guess（等对方）：本轮收住之后显示，对方一开口（read 上来）就换掉"""
        if not self.note:
            return []
        tag = self.note_tag or "read"
        if r is not None and r.lines and not r.hidden:
            if r.state == "speaking":
                return self.note[:2] if tag == "next" and self.note_round == r.id else []
            if r.state == "pre":
                return self.note[-1:] if tag == "read" else []     # 答案出来了：读局只留策略那行
            if r.state == "ended":
                if tag == "guess":
                    return self.note[:2] if self.note_round == r.id else []
                if tag == "next" or self.note_t <= (r.t_end or 0):
                    return []
        elif tag != "read" and (r is None or r.hidden):
            return self.note[:2] if tag == "guess" else []
        return self.note[:2]

    # ------------------------------------------------------------ 上镜
    def _render(self, now, force=False):
        if self.prompter is not None and self.prompter._held():
            with self.lock:
                r = self.round
                if r is not None and r.state != "ended" and r.lines:
                    self._end(r, "user_fast")
            return
        k = self.k
        rows = int(k.get("rows", 4))
        with self.lock:
            r = self.round
            lines = list(r.lines) if r is not None and not r.hidden else []
            if r is not None and not r.frozen_ok():
                r.violations += 1
                log.error("KTV %s：冻结的行被改了（不推）", r.id)
                return
            note = self._note_view(r, now)
            tag = (self.note_tag or "read") if note else None
            deep = self.deep if self.k.get("deep_show", True) else ""
            speaking = r is not None and r.state != "pre" and r.t_wearer is not None
            cur = min(r.cur, max(0, len(lines) - 1)) if (r is not None and lines) else 0
            done = r.done if speaking and lines else -1
            mode = self.out.mode()
            size = self.out.size_sp()
            dmark = k.get("deep_mark", "◆")
            full = {"lines": lines, "cur": cur, "done": done, "max_lines": rows, "size_sp": size,
                    "dim_color": k.get("dim_color", "#008000"), "color": k.get("color", "#00FF00")}
            if note:
                full.update(note=note, note_color=k.get("note_color", "#007000"), note_tag=tag)
                if k.get("note_size_sp"):
                    full["note_size_sp"] = int(k["note_size_sp"])
            if deep:
                full["deep"] = deep
            mirror = {"roll": full if (lines or note or deep) else None}       # 镜像页拿完整新写法
            if mode == "roll":
                key = ("roll", tuple(lines), tuple(note), tag, deep)
                pos_key = (cur, done)
                roll = dict(full)
                if deep and not self.out.deep_ok():          # 眼镜不认 deep：退进 note 最后一行「◆…」
                    roll.pop("deep", None)
                    roll["note"] = list(note[:1]) + [dmark + deep]
                    roll.setdefault("note_color", k.get("note_color", "#007000"))
                payload = {"roll": roll if (lines or note or deep) else None}
                text = "\n".join(list(roll.get("note") or []) + lines[cur:cur + rows] + ([dmark + deep] if roll.get("deep") else []))
            else:
                win = lines[cur:cur + rows]
                nm = k.get("note_mark", "◇")
                text = "\n".join([nm + x for x in note] + win + ([dmark + deep] if deep else []))
                key, pos_key = ("text", text), None
                payload = {"text": text, "size": f"{size}sp"}
                if k.get("text_color"):
                    payload["color"] = k["text_color"]
            vis = (cur, min(len(lines), cur + rows))
            last = self.last_key
            changed = last is None or last[0] != key
            moved = last is not None and not changed and pos_key != last[1]
            if not changed and not moved:
                return
            if moved and not force and now - self.last_push_t < 1.0 / max(0.1, float(k.get("roll_max_hz", 2))):
                return
            if not lines and not note and not deep and last is None:
                return
            self.last_key = (key, pos_key)
            self.last_push_t = now
            self.out.last_mode = mode
            meta = {"round": r.id if r is not None else None, "vis": vis, "note": bool(note), "n_lines": len(lines)}
        wait = 0 if (mode == "roll" and moved and k.get("roll_pos_nowait", True)) else None
        self.out.submit(payload, text, meta, wait_ms=wait, mirror=mirror)

    def _on_sent(self, meta, t0, t1, reply):
        with self.lock:
            r = self.rounds.get(meta.get("round"))
            if r is not None and meta.get("n_lines"):
                a, b = meta["vis"]
                for i in range(a, b):
                    r.shown_t.setdefault(i, t0)
                if r.t_first_shown is None and b > a:
                    r.t_first_shown = t0
                for c in r.conts:
                    if "t_shown" not in c and c.get("added"):
                        idx = c["n0"]
                        if idx in r.shown_t:
                            c["t_shown"] = round(r.shown_t[idx], 3)
                            c["req_to_shown_ms"] = int((r.shown_t[idx] - c["t_req"]) * 1000)
            ns = self.note_src
            if meta.get("note") and ns is not None and isinstance(ns.get("t"), dict) and "t_shown" not in ns["t"]:
                ns["t"]["t_shown"] = round(t0, 3)
