"""模式总管：一个常驻进程里管大脑的三种状态，同一时间只开一种。

  python3 brain/run.py --resident                    # 常驻三态（连真手机）
  python3 brain/tools/mode.py status|scene|walk|standby|wake|eq|plain   # 运行中切（本机控制口 [modes] ctl_port，默认 8783）

三种状态
- standby 待命：两路麦克风都关（/ear/stop + /audio/stop），只留镜腿按键事件和心跳。单击镜腿照样拍照快反，但没有最近 60 秒声音
  （只送照片）。[modes] standby_listen = true 时改为只开主人声道、断句 + 本机转写听口令（默认关）
- scene 场景：现有 core/scene.py（L0 转写 + 提词 + 哨兵 + 拍照 + 慢思考）
- walk 漫游：现有 core/walk.py（看 + 听 + 语音陪逛）
两种模式各有一套本机 whisper 转写，同时开会抢显卡，所以切换时先把当前模式完整停干净（线程退出、拍照停、正在念的停）再起下一个；
两台 whisper-server 进程（主 8796 / 第二台 8795）是共用的常驻件，不随模式起停（模型加载要好几秒），空闲时不占显卡。

怎么切（双击 = 唤醒 / 关上）
- 待命 → 双击镜腿 → 唤醒到 wake_mode（last = 上次用的唤醒模式，没记录 → scene），先重开两路麦克风
- 唤醒（scene / walk）→ 双击镜腿 → 待命
- 唤醒状态下「名字 + 动作词」口令（只认主人声道 = 骨传导门控的本人声音；名字取 [walk] name / name_alias）：
    出去走走 / 出发 / 陪我走走 / 逛逛 → walk；开工 / 帮我听着 / 提词 → scene；
    休息 / 下班 / 先这样 / 关上 / 关掉 → standby；情商模式 → scene + eq 包；正常模式 → scene + plain 包
  名字和动作词要在同一句里、中间隔 ≤ max_gap_chars（6）个字；动作词前面紧挨「不 / 别 / 不要 / 没…」不算；
  一次切换（含口令触发的请求）后 voice_cooldown_s（3）秒内不再认第二次口令；光叫名字、或说的口令就是当前模式（且不换包）不切，
  这句话照常交给当前模式（漫游里她照常接话）
- 摘下眼镜：不到 wear_standby_s（默认 = [scene] wear_mic_off_s = 180 秒）照各模式现有行为暂停、戴回恢复原模式；
  超过 → 回待命（记住摘下前的模式，戴回后双击唤醒回到它）。拿不到佩戴信号时不会因此回待命
- 不会因为「一阵没人说话」之类的原因自己回待命。场景自己的「结束场景」口令关了场景 = 主人明确说关 → 记成回待命
- 单击镜腿：待命 = 拍照快反（只送照片）；场景 = 快反（照片 + 最近 60 秒声音，同以前）；漫游 = walk.press()（说说眼前）
  单击要等双击窗口（[keys] double_click_ms 450 + double_click_slack_ms 150）过了才触发，见 core/keys.ClickCombiner
- 长按不用（[keys] long_min_ms 早已设成 600000，这里收到也只记日志）

切换规则：所有请求进同一个「最新的算数」槽，一个工作线程逐个执行（切换中又来的请求只留最后一个）；切到当前模式 = 不动（幂等）。
每次切换：镜片短提示（【场景】帮你听着）+ 很短一声语音确认（speech.say，[voice] 音量；[modes] confirm_say = false 关掉），
写 logs/<日期>/modes.jsonl，当前模式存 brain/state/modes.json（进程重启回到上次模式；restore = "standby" 则总是回待命）。
"""
import collections
import json
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import urllib.parse

from . import pinyin
from .keys import CANCELED, LONG, SHORT, SPRITE, SYS_DOUBLE, ClickCombiner, DOUBLE, SINGLE
from .sentinel import t2s
from .util import BRAIN_DIR, iso_now, log

STANDBY, SCENE, WALK = "standby", "scene", "walk"
MODES = (STANDBY, SCENE, WALK)
AWAKE = (SCENE, WALK)
LABEL = {STANDBY: "待命", SCENE: "场景", WALK: "漫游"}
# 口令动作 → (目标模式, 背板包)
ACTIONS = {"walk": (WALK, None), "scene": (SCENE, None), "standby": (STANDBY, None), "eq": (SCENE, "eq"),
           "plain": (SCENE, "plain")}
# 醒着往前滑的轮换（[modes] swipe_cycle 可改顺序 / 删站）：轮换键 → (目标模式, 背板包)
SWIPE_STOPS = {"walk": (WALK, None), "eq": (SCENE, "eq"), "plain": (SCENE, "plain")}
SWIPE_CYCLE = ("walk", "eq", "plain")
SWIPE_LABEL = {"walk": "漫游", "eq": "情商模式", "plain": "场景"}
DEFAULT_WORDS = {
    # 「回去走走」：合成语音实测 3 个声音都把「出去走走」转成「回去走走」，意思也通，收进来
    "walk": ["出去走走", "回去走走", "出发", "陪我走走", "逛逛"],
    "scene": ["开工", "帮我听着", "提词"],
    "standby": ["休息", "下班", "先这样", "关上", "关掉"],
    "eq": ["情商模式"],
    "plain": ["正常模式"],
}
NEGATIONS = ("不要", "不用", "不想", "先别", "别", "不", "没")
QUESTIONS = ("吗", "嘛")
# 各模式常驻的循环线程名（切走后这些必须退干净；e2e 测试按名字查残留）
SCENE_LOOPS = ("L0", "asr", "owner_asr", "partial_asr", "sentinel", "photo", "ticker")
WALK_LOOPS = ("walk-listen", "walk-owner", "walk-other", "walk-brain", "walk-voice", "walk-status", "walk-photo", "walk-loc",
              "walk-glass")
INF = float("inf")

_STRIP_RE = re.compile(r"[\W_]+", re.UNICODE)       # 标点、空白都去掉（汉字、字母、数字留下）
_HAN = re.compile(r"[㐀-鿿]")


def mode_cfg(cfg):
    """[modes] 节（缺的键由 core/config.py 的 DEFAULTS 补齐）。"""
    return (cfg or {}).get("modes") or {}


def assistant_names(cfg):
    """助手名字 + 转写别名：直接读 [walk] name / name_alias（这里不另存一份）。"""
    w = (cfg or {}).get("walk") or {}
    out = []
    for n in [w.get("name")] + list(w.get("name_alias") or []):
        n = str(n or "").strip()
        if n and n not in out:
            out.append(n)
    return out


# ============================================================ 口令解析（纯函数，单测用）
def norm_text(text):
    """繁转简、去标点空白、字母小写。"""
    return _STRIP_RE.sub("", t2s(text or "")).lower()


def find_spans(t, phrase, fuzzy=0.0):
    """phrase 在 t（已 norm_text）里的位置 → [(起, 止, how, 相似度)]：字面全部出现 + 拼音近似（全汉字的词才做：等长滑窗，
    逐音节距离用 core/pinyin.syl_dist（同音 0、近音 0.2），相似度 = 1 - 平均距离 ≥ fuzzy 才算；中间夹字母数字的窗不算）。"""
    p = norm_text(phrase)
    out = []
    if not p or not t:
        return out
    i = t.find(p)
    while i >= 0:
        out.append((i, i + len(p), "exact", 1.0))
        i = t.find(p, i + 1)
    if fuzzy and fuzzy < 1.0 and pinyin.available():
        ps = pinyin.syllables(p)
        if ps and len(ps) == len(p):
            hz = [i for i, ch in enumerate(t) if _HAN.match(ch)]
            syl = pinyin.syllables("".join(t[i] for i in hz))
            k = len(ps)
            seen = {a for a, _, _, _ in out}
            for j in range(len(hz) - k + 1):
                a = hz[j]
                if hz[j + k - 1] - a != k - 1 or a in seen:
                    continue
                d = sum(pinyin.syl_dist(x, y) for x, y in zip(ps, syl[j:j + k]))
                sim = 1.0 - d / k
                if sim >= fuzzy - 1e-9:
                    out.append((a, a + k, "pinyin", round(sim, 2)))
                    seen.add(a)
    return out


def negated(t, pos):
    """动作词前面紧挨着否定词（不 / 别 / 不要 / 先别 / 没…）。"""
    return any(pos >= len(n) and t[pos - len(n):pos] == n for n in NEGATIONS)


def asked(t, end):
    """动作词后面 3 个字里有「吗 / 嘛」= 问句（「诺娃你会提词吗」「诺娃开工了吗」），不当口令。"""
    return any(q in t[end:end + 3] for q in QUESTIONS)


def match_wake(text, names, words, max_gap=6, name_fuzzy=0.8, word_fuzzy=0.8):
    """一句主人声道的话 → (hit 或 None, 原因)。hit = {action, target, pack, word, name, gap, order, how, sim}。
    规则：同一句里有助手名字（含别名、拼音近似）且有动作词，二者不重叠、中间隔 ≤ max_gap 个字（去标点后数），
    动作词前没紧挨否定词。几对都行时取隔得最近的（同距离先「名字在前」）。"""
    t = norm_text(text)
    if not t:
        return None, "空"
    nsp = []
    for n in names or ():
        nsp += [(a, b, how, sim, n) for a, b, how, sim in find_spans(t, n, name_fuzzy)]
    if not nsp:
        return None, "没叫名字"
    best, why = None, "有名字没有动作词"
    for action, ws in (words or {}).items():
        if action not in ACTIONS:
            continue
        for w in ws or ():
            for c, d, how, sim in find_spans(t, w, word_fuzzy):
                if negated(t, c):
                    why = f"动作词「{w}」前面是否定词"
                    continue
                if asked(t, d):
                    why = f"「{w}」后面是问句"
                    continue
                for a, b, nhow, nsim, nm in nsp:
                    if c >= b:
                        gap, order = c - b, 0
                    elif a >= d:
                        gap, order = a - d, 1
                    else:
                        continue
                    if gap > max_gap:
                        why = f"名字和「{w}」隔了 {gap} 个字（> {max_gap}）"
                        continue
                    key = (gap, order, -(sim + nsim), -(d - c))
                    if best is None or key < best[0]:
                        tgt, pack = ACTIONS[action]
                        best = (key, {"action": action, "target": tgt, "pack": pack, "word": w, "heard": t[c:d], "name": nm,
                                      "name_heard": t[a:b], "gap": gap, "order": "name_first" if order == 0 else "word_first",
                                      "how": f"{nhow}+{how}", "sim": round(min(sim, nsim), 2)})
    if best is None:
        return None, why
    return best[1], "ok"


def parse_wake(text, names, words, max_gap=6, name_fuzzy=0.8, word_fuzzy=0.8):
    return match_wake(text, names, words, max_gap, name_fuzzy, word_fuzzy)[0]


# ============================================================ 状态文件
def state_path(cfg):
    p = mode_cfg(cfg).get("state_file") or "state/modes.json"
    return p if os.path.isabs(p) else os.path.join(BRAIN_DIR, p)


def load_state(path):
    try:
        with open(path, encoding="utf-8") as f:
            o = json.load(f)
        return o if isinstance(o, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(path, obj):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except OSError as e:
        log.warning("模式状态写不了（%s）：%s", path, e)


# ============================================================ 状态机
class ModeManager:
    """三态状态机。真正干活的（起停场景 / 漫游、开关麦克风、切包、显示、朗读、读佩戴信号、快反）都在 ops 里
    （真机 = BrainOps，单测 = 假的），这里只管：该切到哪、按什么顺序、幂等 / 加锁 / 合并请求、冷却、持久化、日志。"""

    def __init__(self, cfg, ops, store=None, path=None, clock=time.time, mono=time.monotonic, threaded=True):
        self.cfg = cfg
        self.c = mode_cfg(cfg)
        self.ops = ops
        self.store = store
        self.path = path or state_path(cfg)
        self.clock, self.mono = clock, mono
        self.threaded = threaded                   # False：request() 在调用线程里同步执行（单测）
        self.mode = STANDBY
        self.last_awake = None
        self.applying = None                       # 正在切去的目标
        self.mics_on = None                        # 待命时是不是关了麦（None = 还没动过）
        kc = cfg.get("keys") or {}
        self.clicks = ClickCombiner(kc.get("double_click_ms", 450), kc.get("double_click_slack_ms", 150), clock=mono)
        self.stats = collections.Counter()
        self.history = collections.deque(maxlen=30)
        self.residual = []                         # 上一次切换后没退干净的线程名
        self._cv = threading.Condition()
        self._lock = threading.Lock()              # 切换锁：同一时刻只有一个切换在执行
        self._want = None
        self._seq = 0
        self._done_seq = 0
        self._results = {}
        self._last_switch = -INF                   # 上一次切换完成（单调时钟）
        self._last_voice = -INF                    # 上一次口令发起切换
        self._stop = threading.Event()
        self._threads = []
        self.wear = {"val": None, "since": mono(), "poll_t": -INF, "noted": False}
        self._leak_t = -INF
        self._last_double_t = -INF                 # 上一次认出双击（自己合并的或系统广播的）：两路认的是同一下，只切一次
        self._last_double_src = None               # "own" / "sys"
        self._last_swipe_t = -INF
        self.listener = None
        self.started = False
        self.rec = None                            # 第一视角录像自动开停（core/rec.py）；出任何错都不影响切换
        try:
            from . import rec as _rec              # noqa: PLC0415
            self.rec = _rec.for_ops(cfg, ops, store=store, threaded=threaded, notice=lambda t: self._show(t, hold=True))
        except Exception as e:  # noqa: BLE001
            log.warning("录像自动开停没装上：%s", e)

    # ------------------------------------------------------------ 配置小工具
    def _f(self, key, default):
        try:
            return float(self.c.get(key, default))
        except (TypeError, ValueError):
            return float(default)

    def words(self):
        w = self.c.get("words")
        return w if isinstance(w, dict) and w else DEFAULT_WORDS

    def wear_standby_s(self):
        v = self._f("wear_standby_s", 0)
        if v <= 0:
            v = float((self.cfg.get("scene") or {}).get("wear_mic_off_s", 180) or 180)
        return v

    def wake_target(self):
        wm = str(self.c.get("wake_mode", "last")).lower()
        if wm in AWAKE:
            return wm
        return self.last_awake if self.last_awake in AWAKE else SCENE

    def label(self, mode):
        return LABEL.get(mode, mode)

    def effective_mode(self):
        """算「双击该去哪」时看的模式：有排队 / 正在执行的请求就按它（连击两下双击 = 先唤醒再关上），否则当前模式。"""
        with self._cv:
            if self._want is not None:
                return self._want["target"]
            if self.applying is not None:
                return self.applying
            return self.mode

    # ------------------------------------------------------------ 生命周期
    def start(self):
        """读状态文件定开机模式：restore = last 且上次是 scene / walk → 回到它；否则待命（关麦）。"""
        st = load_state(self.path)
        if st.get("last_awake") in AWAKE:
            self.last_awake = st["last_awake"]
        init = STANDBY
        if str(self.c.get("restore", "last")).lower() == "last" and st.get("mode") in AWAKE:
            init = st["mode"]
        pk = st.get("pack")
        if self.c.get("restore_pack", True) and pk and pk != "plain":
            try:
                if self.ops.pack_name() == "plain":
                    self.ops.set_pack(pk)
                    log.info("模式总管：背板包按上次恢复成 %s", pk)
            except Exception as e:  # noqa: BLE001
                log.warning("模式总管：上次的背板包 %s 恢复不了：%s", pk, e)
        self.started = True
        if self.threaded:
            for name, fn in (("modes", self._worker), ("modes-watch", self._watch_loop)):
                th = threading.Thread(target=fn, name=name, daemon=True)
                th.start()
                self._threads.append(th)
        log.info("模式总管：开机 → %s（状态文件 %s：%s）；双击 %s ms，单击因此慢约 %s ms；待命%s；摘下 %.0f 秒回待命",
                 self.label(init), self.path, st.get("mode") or "无", self.clicks.double_ms, self.clicks.single_delay_ms(),
                 "关麦" + ("，只开主人声道听口令" if self.c.get("standby_listen") else "")
                 if self.c.get("standby_mic_off", True) else "不关麦", self.wear_standby_s())
        if init == STANDBY:
            with self._lock:
                self._enter_standby({"why": "开机", "src": "boot"}, show=True, say=False)
                self._save("开机")
            self._log({"type": "mode", "action": "boot", "to": STANDBY})
            return {"ok": True, "mode": STANDBY}
        return self.request(init, "重启恢复上次的模式", src="boot", wait=True, timeout=60)

    def shutdown(self, stop_scene=False):
        """进程退出：存好当前模式（重启回到它），停漫游 / 待命监听。场景由 Brain.shutdown 收（本机小结）。"""
        self._stop.set()
        with self._cv:
            self._want = None
            self._cv.notify_all()
        with self._lock:
            self._save("退出")
            if self.listener is not None:
                self.listener.stop()
                self.listener = None
            if self.mode == WALK:
                try:
                    self.ops.stop_walk("退出")
                except Exception as e:  # noqa: BLE001
                    log.warning("退出时停漫游出错：%s", e)
                self._cam_off("walk", "退出")
            elif self.mode == SCENE and stop_scene:
                self.ops.stop_scene("退出")
            try:
                self.ops.restore_tap()
            except Exception:  # noqa: BLE001
                pass
        if self.rec is not None:
            try:
                self.rec.close(stop_recording=bool((self.cfg.get("rec") or {}).get("stop_on_exit", False)))
            except Exception:  # noqa: BLE001
                pass
        for th in self._threads:
            th.join(3)

    # ------------------------------------------------------------ 请求
    def request(self, target, why, src="api", pack=None, wait=False, timeout=30.0):
        """切到 target（standby / scene / walk；「wake」= 唤醒目标、「toggle」= 双击语义）。最新的请求算数。
        wait=True：等这条执行完，返回结果 dict（被后来的请求顶掉 → superseded）。"""
        target = str(target or "").lower()
        if target == "wake":
            target = self.wake_target()
        elif target == "toggle":
            target = self.wake_target() if self.effective_mode() == STANDBY else STANDBY
        if target not in MODES:
            return {"ok": False, "error": f"不认识的模式 {target!r}（standby / scene / walk / wake / toggle）"}
        with self._cv:
            self._seq += 1
            seq = self._seq
            if self._want is not None:
                self.stats["superseded"] += 1
                log.info("模式总管：还没执行的「%s」被新请求顶掉", self.label(self._want["target"]))
            self._want = {"target": target, "pack": pack, "why": why, "src": src, "seq": seq, "t": self.clock()}
            self._cv.notify_all()
        if not self.threaded:
            self._drain_once()
        if not wait:
            return {"ok": True, "queued": True, "seq": seq, "target": target}
        end = self.mono() + timeout
        with self._cv:
            while self._done_seq < seq and self.mono() < end:
                self._cv.wait(0.2)
            res = self._results.get(seq)
        if res is None:
            return {"ok": self._done_seq >= seq, "superseded": self._done_seq >= seq, "timeout": self._done_seq < seq,
                    "seq": seq, "mode": self.mode}
        return res

    def _worker(self):
        while not self._stop.is_set():
            with self._cv:
                while self._want is None and not self._stop.is_set():
                    self._cv.wait(0.5)
            if self._stop.is_set():
                return
            self._drain_once()

    def _drain_once(self):
        with self._cv:
            w, self._want = self._want, None
            if w is None:
                return None
            self.applying = w["target"]
        try:
            res = self._apply(w)
        except Exception as e:  # noqa: BLE001
            log.exception("模式切换出错：%s", e)
            res = {"ok": False, "error": str(e), "to": w["target"]}
        with self._cv:
            self.applying = None
            self._done_seq = max(self._done_seq, w["seq"])
            self._results[w["seq"]] = dict(res, seq=w["seq"], mode=self.mode)
            for k in [k for k in self._results if k < w["seq"] - 50]:
                self._results.pop(k, None)
            self._cv.notify_all()
        return res

    # ------------------------------------------------------------ 执行一次切换
    def _apply(self, w):
        target, pack = w["target"], w.get("pack")
        with self._lock:
            cur = self.mode
            t0 = self.mono()
            res = {"ok": True, "from": cur, "to": target, "pack": pack, "why": w["why"], "src": w["src"]}
            cur_pack = self._pack_name()
            if target == cur and (pack is None or pack == cur_pack):
                res["noop"] = True
                self.stats["noop"] += 1
                log.info("模式总管：已经是%s（%s），不动", self.label(cur), w["why"])
                if w["src"] not in ("boot", "scene", "wear"):
                    self._show(f"【{self.label(cur)}】已经在{self.label(cur)}", hold=True)
                self._log(dict(type="mode", action="noop", **{k: res[k] for k in ("from", "to", "pack", "why", "src")}))
                return res
            log.info("模式总管：%s → %s%s（%s，来自 %s）", self.label(cur), self.label(target),
                     f" + {pack} 包" if pack else "", w["why"], w["src"])
            key = pack if (pack and target == SCENE) else target
            self._reset_lens(f"{self.label(cur)} → {self.label(target)}")
            voice = self._confirm(key, say=w["src"] != "boot")
            if target == cur:                       # 同一模式只换包（场景里说「情商模式 / 正常模式」）
                self._set_pack(pack, res)
            else:
                res["residual"] = self._leave(cur, w)
                if target == STANDBY:
                    self._enter_standby(w)
                else:
                    if cur == STANDBY:
                        self._mics(True, w["why"])
                    if pack:
                        self._set_pack(pack, res)
                    if target == WALK and voice is not None:
                        voice.wait_quiet(self._f("walk_voice_wait_s", 2.5))   # 确认那一声念完再开漫游的耳朵（漫游有自己的回声窗）
                    try:
                        self._enter(target)
                    except Exception as e:  # noqa: BLE001
                        log.exception("模式总管：%s起不来（%s），回待命", self.label(target), e)
                        res.update(ok=False, error=f"{self.label(target)}起不来：{e}")
                        self.mode = STANDBY
                        self._enter_standby(dict(w, why="起不来回待命"), show=True, say=False)
                        target = STANDBY
                self.mode = target
                if target in AWAKE:
                    self.last_awake = target
                self.wear.update(val=None, since=self.mono(), noted=False)
            self._last_switch = self.mono()
            res["ms"] = int((self._last_switch - t0) * 1000)
            res["residual"] = res.get("residual") or []
            self.residual = res["residual"]
            self.stats[f"to_{target}"] += 1
            self._save(w["why"])
            self._rec_hook(cur, w)
            self._log(dict(type="mode", action="switch", **{k: res.get(k) for k in ("from", "to", "pack", "why", "src", "ms",
                                                                                     "residual", "ok", "error")}))
            self.history.append({"at": iso_now(), "from": cur, "to": target, "pack": pack, "why": w["why"], "src": w["src"],
                                 "ms": res["ms"], "residual": res["residual"]})
            log.info("模式总管：现在是%s（切换 %d ms%s）", self.label(self.mode), res["ms"],
                     f"，没退干净：{res['residual']}" if res["residual"] else "")
            return res

    def _rec_hook(self, cur, w):
        """切换完成 → 录像按新模式自动开 / 停（只排队，后台线程打手机）。"""
        if self.rec is None:
            return
        try:
            self.rec.on_mode(cur, self.mode, self._pack_name(), w.get("why", ""))
        except Exception as e:  # noqa: BLE001
            log.warning("录像自动开停出错（不影响切换）：%s", e)

    def _leave(self, cur, w):
        if cur == SCENE:
            return list(self.ops.stop_scene(f"模式切换：{w['why']}") or [])
        if cur == WALK:
            left = list(self.ops.stop_walk(f"模式切换：{w['why']}") or [])
            self._cam_off("walk", f"离开漫游：{w['why']}")     # 漫游自己停时已释放；这里兜底（它卡住 / 释放没发出去）
            return left
        if self.listener is not None:
            self.listener.stop()
            self.listener = None
        return []

    def _enter(self, target):
        if target == SCENE:
            self.ops.start_scene(str(self.c.get("scene_kind") or "通用"))
        elif target == WALK:
            self.ops.start_walk(self.on_owner_text)

    def _cam_off(self, owner, why):
        """保证眼镜连续取帧的相机关掉（owner="*" = 所有持有者）。ops 没有 cam_off（老 / 假的）就算了；出错只记日志。"""
        fn = getattr(self.ops, "cam_off", None)
        if fn is None:
            return
        try:
            fn(owner, why)
            self.stats["cam_off"] += 1
        except Exception as e:  # noqa: BLE001
            log.warning("模式总管：关眼镜取帧相机出错（%s）：%s", why, e)

    def _enter_standby(self, w, show=False, say=False):
        self.mode = STANDBY
        self._cam_off("*", f"进待命：{w.get('why', '')}")       # 待命不许开着相机
        listen = bool(self.c.get("standby_listen", False))
        if self.c.get("standby_mic_off", True):
            self._mics(False, w.get("why", ""), keep_owner=listen)
        if listen and self.listener is None:
            try:
                self.listener = self.ops.make_listener(self.on_owner_text)
                if self.listener is not None:
                    self.listener.start()
            except Exception as e:  # noqa: BLE001
                log.warning("待命监听起不来：%s", e)
                self.listener = None
        if show:
            self._show(self._notice_text(STANDBY))

    def _mics(self, on, why, keep_owner=False):
        try:
            self.ops.mics(on, keep_owner=keep_owner)
            self.mics_on = bool(on)
            self._leak_t = self.mono()             # 刚关：龙头里还有关之前几秒的新鲜数据，别当成漏麦
            self._log({"type": "mics", "on": bool(on), "keep_owner": keep_owner, "why": why})
        except Exception as e:  # noqa: BLE001
            log.warning("模式总管：%s麦克风出错：%s", "开" if on else "关", e)

    def _set_pack(self, pack, res):
        if not pack:
            return
        try:
            self.ops.set_pack(pack)
        except Exception as e:  # noqa: BLE001
            log.warning("模式总管：切背板包 %s 失败：%s", pack, e)
            res["pack_error"] = str(e)

    def _pack_name(self):
        try:
            return self.ops.pack_name()
        except Exception:  # noqa: BLE001
            return None

    # ------------------------------------------------------------ 提示
    def _notice_text(self, key):
        show = self.c.get("show") if isinstance(self.c.get("show"), dict) else {}
        name = (assistant_names(self.cfg) or ["助手"])[0]
        line = show.get(key)
        if line is None:
            line = {STANDBY: "双击镜腿唤醒", SCENE: "帮你听着", WALK: "{name}陪你走走", "eq": "情商模式",
                    "plain": "正常模式"}.get(key, "")
        label = self.label(key) if key in MODES else "场景"
        return f"【{label}】{line.replace('{name}', name)}"

    def _reset_lens(self, why):
        """切模式先换代清屏，上一个模式发起、还没回来的快反结果作废（不上镜、不念）。"""
        fn = getattr(self.ops, "reset_display", None)
        if fn is None:
            return
        try:
            fn(why)
        except Exception as e:  # noqa: BLE001
            log.debug("镜片换代清屏失败：%s", e)

    def _show(self, text, hold=True):
        if not self.c.get("confirm_show", True):
            return
        try:
            self.ops.notice(text)
        except Exception as e:  # noqa: BLE001
            log.debug("镜片提示失败：%s", e)
            return
        hold_s = self._f("notice_hold_s", 4.0)
        if hold and hold_s > 0 and self.threaded:
            def _clear():
                time.sleep(hold_s)
                try:
                    self.ops.clear_notice(text)
                except Exception:  # noqa: BLE001
                    pass
            threading.Thread(target=_clear, name="modes-notice", daemon=True).start()

    def _confirm(self, key, say=True):
        """镜片短提示 + 后台念一声。→ _Voice（walk 起之前等它念完）或 None。"""
        self._show(self._notice_text(key))
        if not say or not self.c.get("confirm_say", True):
            return None
        sayd = self.c.get("say") if isinstance(self.c.get("say"), dict) else {}
        text = sayd.get(key) or {STANDBY: "先休息啦", SCENE: "好，帮你听着", WALK: "走，出发", "eq": "情商模式",
                                  "plain": "正常模式"}.get(key)
        if not text:
            return None
        v = _Voice(self.ops, text, self.mono)
        if self.threaded:
            threading.Thread(target=v.run, name="modes-say", daemon=True).start()
        else:
            v.run()
        return v

    # ------------------------------------------------------------ 镜腿
    def on_key(self, hit):
        """KeyDetector.feed / tick 的结果。短按进双击合并器；取消 UP / 系统广播只记日志（真机待测：双击会不会更容易被系统抢）。"""
        if not hit:
            return
        kind, info = hit
        pend = self.clicks.pending_info()
        if kind == SYS_DOUBLE:
            # 眼镜系统自己认出了双击（我们这边往往只收到第一下）：当双击办；挂着等第二下的第一下属于这次双击，扔掉
            self.stats["key_sys_double"] += 1
            if pend:
                self.clicks.first = None
            self._log({"type": "key", "kind": kind, "info": info, "double_pending": bool(pend), "mode": self.mode})
            self._click(DOUBLE, {"via": "sys_double_click", "seq": info.get("seq"), "dropped_first": pend,
                                 "dropped_press": info.get("dropped_press")})
            return
        if kind in (CANCELED, SPRITE):
            self.stats["key_" + kind] += 1
            log.info("模式总管 镜腿事件 %s（%s）%s", kind, {k: info.get(k) for k in ("flags", "held_ms", "seq") if k in info},
                     f"，正在等双击的第二下（第一下 {pend.get('held_ms')} ms）" if pend else "")
            self._log({"type": "key", "kind": kind, "info": info, "double_pending": bool(pend), "mode": self.mode})
            return
        if kind == SHORT:
            self.stats["key_short"] += 1
            self._log({"type": "key", "kind": "short", "info": info, "double_pending": bool(pend), "mode": self.mode})
            if self.mono() - self._last_double_t < self._f("after_double_mute_s", 1.2):
                # 刚认完双击（多半是系统广播先到）才结算出来的那一下，是同一次双击的尾巴，不再当单击
                self.stats["key_after_double"] += 1
                log.info("模式总管 双击之后 %.1f 秒内的短按（%s ms）算双击的尾巴，不触发单击",
                         self.mono() - self._last_double_t, info.get("held_ms"))
                return
            for k, i in self.clicks.feed(info):
                self._click(k, i)
            return
        self.stats["key_" + str(kind)] += 1
        self._log({"type": "key", "kind": kind, "info": info, "mode": self.mode})
        if kind == LONG:
            log.info("模式总管 镜腿长按 %s ms：长按已停用，不做任何事", info.get("held_ms"))
        else:
            log.info("模式总管 镜腿按了 %s ms（介于短按和长按之间），不触发", info.get("held_ms"))

    def on_swipe(self, info):
        """镜腿触控板滑动（core/keys.SwipeDetector）。分工：
        待命：往前滑 = 唤醒（上次的模式）；往后滑 = 只提示「往前滑唤醒」
        醒着：往后滑 = 关上回待命；往前滑 = 按 swipe_cycle 轮换（默认 伴游 → 情商 → 场景 → 伴游）
        情商包在轮换里，不用非得说「情商模式」才能进。
        双击照旧能用（但系统会顺手拍一张）。swipe_debounce_s 内的第二次滑动不理（切换本身要 2～3 秒）。"""
        if not self.c.get("swipe", True):
            return
        d = (info or {}).get("dir")
        now = self.mono()
        self.stats["swipe_" + str(d)] += 1
        if now - self._last_swipe_t < self._f("swipe_debounce_s", 1.5):
            self.stats["swipe_debounced"] += 1
            log.info("模式总管 滑动（%s）离上一次太近，不理", d)
            return
        self._last_swipe_t = now
        eff = self.effective_mode()
        pack = None
        if d == "fwd":
            if eff == STANDBY:
                target, why = self.wake_target(), "往前滑唤醒"
            else:
                target, pack, key = self._swipe_next(eff)
                why = f"往前滑换成{SWIPE_LABEL.get(key, self.label(target))}"
        elif d == "back":
            if eff == STANDBY:
                log.info("模式总管 待命时往后滑：只提示")
                self._log({"type": "swipe", "dir": d, "mode": eff, "action": "hint"})
                self._show(f"【{self.label(STANDBY)}】往前滑唤醒", hold=True)
                return
            target, why = STANDBY, "往后滑关上"
        else:
            return
        log.info("模式总管 滑动 %s（%s）→ %s%s", d, (info or {}).get("name"), self.label(target), f" + {pack} 包" if pack else "")
        self._log({"type": "swipe", "dir": d, "mode": eff, "to": target, "pack": pack, "info": info})
        self.request(target, why, src="swipe", pack=pack)

    def _swipe_next(self, eff):
        """醒着往前滑的下一站 → (目标模式, 背板包, 轮换键)。轮换键：walk / eq / plain（= 场景 + 朴素包）。"""
        cyc = [k for k in (self.c.get("swipe_cycle") or SWIPE_CYCLE) if k in SWIPE_STOPS] or list(SWIPE_CYCLE)
        if eff == WALK:
            cur = "walk"
        else:
            cur = "eq" if self._pack_name() == "eq" else "plain"
        nxt = cyc[(cyc.index(cur) + 1) % len(cyc)] if cur in cyc else cyc[0]
        if nxt == cur:                                   # 轮换里只剩一站：退回老的 伴游 ↔ 场景
            nxt = "plain" if cur == "walk" else "walk"
        target, pack = SWIPE_STOPS[nxt]
        return target, pack, nxt

    def key_tick(self, det=None):
        """主循环每轮调：双击窗口过了还没第二下 → 单击。det = KeyDetector（第二下按着没抬时先不判）。"""
        down = getattr(det, "down", None) if det is not None else None
        for k, i in self.clicks.tick(down):
            self._click(k, i)

    def click_pending(self):
        return self.clicks.pending()

    def _click(self, kind, info):
        if kind == DOUBLE:
            now = self.mono()
            src = "sys" if info.get("via") == "sys_double_click" else "own"
            if src != self._last_double_src and now - self._last_double_t < self._f("double_dedupe_s", 2.0):
                # 同一下双击被两路各认了一次（系统广播 + 自己合并）；同一路连着两次是主人真按了两次，照常切
                self.stats["double_dup"] += 1
                log.info("模式总管 双击（%s）和 %.1f 秒前那次（%s）是同一下，不重复切",
                         src, now - self._last_double_t, self._last_double_src)
                self._log({"type": "click", "kind": "double_dup", "info": info})
                return
            self._last_double_t, self._last_double_src = now, src
            self.stats["double"] += 1
            eff = self.effective_mode()
            target = self.wake_target() if eff == STANDBY else STANDBY
            log.info("模式总管 双击镜腿（间隔 %s ms，按 %s / %s ms）→ %s", info.get("gap_ms"), info.get("held_ms"),
                     info.get("held2_ms"), self.label(target))
            self._log({"type": "click", "kind": "double", "info": info, "from": eff, "to": target})
            self.request(target, "双击镜腿" + ("唤醒" if eff == STANDBY else "关上"), src="double")
            return
        self.stats["single"] += 1
        mode = self.mode
        log.info("模式总管 单击镜腿（按 %s ms，等双击窗口多等了 %s ms）→ %s", info.get("held_ms"), info.get("delay_ms"),
                 {STANDBY: "拍照快反（待命：麦关着，只送照片）", SCENE: "快反", WALK: "漫游：说说眼前"}[mode])
        self._log({"type": "click", "kind": "single", "info": info, "mode": mode})
        trig = {"kind": "short_press", **{k: v for k, v in info.items() if k in ("held_ms", "seq", "via", "delay_ms")}}
        try:
            if mode == WALK:
                self.ops.walk_press()
            elif mode == STANDBY:
                self.ops.quick(trig, no_audio=self.mics_on is False or bool(self.c.get("standby_mic_off", True)))
            else:
                self.ops.quick(trig, no_audio=False)
        except Exception as e:  # noqa: BLE001
            log.exception("单击处理出错：%s", e)

    # ------------------------------------------------------------ 口令
    def on_owner_text(self, text, src="owner", voiced_s=None):
        """主人声道转出来的一句话。是「名字 + 动作词」口令且要切换 → 发起切换、返回 True（调用方就别再当普通话处理）；
        不是口令、或口令就是当前模式 → False（照常处理）。待命监听来的没名字句子不记原文。"""
        try:
            if self.rec is not None and self.rec.voice(text, self._f("word_fuzzy", 0.8)):
                return True                        # 「开始录像 / 停止录像」（不用叫名字）
        except Exception as e:  # noqa: BLE001
            log.warning("录像口令出错：%s", e)
        names = assistant_names(self.cfg)
        hit, why = match_wake(text, names, self.words(), int(self.c.get("max_gap_chars", 6)),
                              self._f("name_fuzzy", 0.8), self._f("word_fuzzy", 0.8))
        if hit is None:
            if why != "没叫名字":
                self.stats["voice_near"] += 1
                log.info("模式总管 主人声道「%s」不算口令：%s", (text or "")[:40], why)
                self._log({"type": "voice", "result": "miss", "why": why, "text": (text or "")[:80], "src": src})
            else:
                self.stats["voice_no_name"] += 1
            return False
        eff = self.effective_mode()
        tgt, pack = hit["target"], hit["pack"]
        rec = {"type": "voice", "text": (text or "")[:80], "src": src, "hit": hit, "mode": eff}
        if tgt == eff and (pack is None or pack == self._pack_name()):
            self.stats["voice_same"] += 1
            log.info("模式总管 口令「%s」→ 已经是%s，不切（这句照常交给当前模式）", text[:40], self.label(eff))
            self._log(dict(rec, result="same"))
            return False
        now = self.mono()
        last = max(self._last_switch, self._last_voice)
        if now - last < self._f("voice_cooldown_s", 3.0):
            self.stats["voice_cooldown"] += 1
            log.info("模式总管 口令「%s」在上次切换后 %.1f 秒内，不认（防连触）", text[:40], now - last)
            self._log(dict(rec, result="cooldown", since_s=round(now - last, 2)))
            return True
        self._last_voice = now
        self.stats["voice_switch"] += 1
        log.info("模式总管 口令「%s」（%s「%s」+「%s」隔 %d 字）→ %s%s", text[:40], src, hit["name_heard"], hit["heard"],
                 hit["gap"], self.label(tgt), f" + {pack} 包" if pack else "")
        self._log(dict(rec, result="switch"))
        self.request(tgt, f"口令「{text[:20]}」", src="voice", pack=pack)
        return True

    # ------------------------------------------------------------ 看护：场景自己关了 / 摘下太久 / 待命漏麦
    def _watch_loop(self):
        while not self._stop.wait(0.5):
            try:
                self.watch_tick()
            except Exception as e:  # noqa: BLE001
                log.exception("模式看护出错：%s", e)

    def watch_tick(self, now=None):
        now = self.mono() if now is None else now
        if self.applying is not None or self._want is not None:
            return None
        mode = self.mode
        if mode == SCENE and not self.ops.scene_active():
            log.info("模式总管：场景被它自己的口令关了（主人明确说关）→ 记成待命")
            return self.request(STANDBY, "场景自己关了（口头结束）", src="scene")
        if mode in AWAKE and now - self.wear["poll_t"] >= self._f("wear_poll_s", 2.0):
            self.wear["poll_t"] = now
            val = self.ops.wearing()
            if val != self.wear["val"]:
                self.wear["val"], self.wear["since"] = val, now
            if val is None and not self.wear["noted"]:
                self.wear["noted"] = True
                log.info("模式总管：拿不到佩戴信号，摘下眼镜不会自动回待命")
            off = now - self.wear["since"]
            lim = self.wear_standby_s()
            if val is False and off >= lim:
                log.info("模式总管：眼镜摘下 %.0f 秒（≥ %.0f）→ 回待命（记住%s，戴回后双击唤醒）", off, lim, self.label(mode))
                return self.request(STANDBY, f"摘下眼镜 {off:.0f} 秒", src="wear")
        if mode == STANDBY:
            hold = self._f("standby_text_hold_s", 20.0)
            age_fn = getattr(self.ops, "lens_text_age", None)
            age = age_fn() if (hold > 0 and age_fn is not None) else None
            if age is not None and age >= hold:
                # 待命单击识图的答案看完就收，不然会一直挂在镜片上
                self.stats["standby_clear"] += 1
                self._reset_lens(f"待命 {age:.0f} 秒没新内容")
        if mode == STANDBY and self.mics_on is False and now - self._leak_t >= self._f("leak_check_s", 30.0):
            self._leak_t = now
            if self.ops.mic_leak(keep_owner=bool(self.c.get("standby_listen"))):
                self.stats["mic_leak"] += 1
                (log.info if self.stats["mic_leak"] <= 3 else log.debug)(
                    "模式总管：待命时麦克风又有声音进来（手机 / 眼镜重连后自己重开了？），再关一次（第 %d 次）", self.stats["mic_leak"])
                with self._lock:
                    if self.mode == STANDBY:
                        self._mics(False, "待命漏麦再关", keep_owner=bool(self.c.get("standby_listen")))
        return None

    # ------------------------------------------------------------ 状态 / 日志
    def status(self):
        names = assistant_names(self.cfg)
        return {"ok": True, "mode": self.mode, "label": self.label(self.mode), "applying": self.applying,
                "last_awake": self.last_awake, "wake_target": self.wake_target(), "pack": self._pack_name(),
                "mics_on": self.mics_on, "standby_listen": bool(self.c.get("standby_listen")),
                "listener": self.listener.snapshot() if self.listener is not None else None,
                "names": names, "wear": {"val": self.wear["val"], "for_s": round(self.mono() - self.wear["since"], 1),
                                         "standby_after_s": self.wear_standby_s()},
                "click": {"double_ms": self.clicks.double_ms, "single_delay_ms": self.clicks.single_delay_ms()},
                "residual": list(self.residual), "stats": dict(self.stats), "history": list(self.history)[-10:],
                "rec": self.rec.snapshot() if self.rec is not None else None,
                "threads": sorted(t.name for t in threading.enumerate())}

    def _save(self, why):
        save_state(self.path, {"mode": self.mode, "last_awake": self.last_awake, "pack": self._pack_name(), "why": why,
                               "at": iso_now()})

    def _log(self, obj):
        if self.store is None:
            return
        try:
            self.store.append("modes.jsonl", obj)
        except Exception as e:  # noqa: BLE001
            log.debug("modes.jsonl 写不了：%s", e)


class _Voice:
    """切换确认那一声：后台合成 + 推给眼镜；wait_quiet() 等它念完（漫游开耳朵之前用）。"""

    def __init__(self, ops, text, mono):
        self.ops, self.text, self.mono = ops, text, mono
        self.done = threading.Event()
        self.end_t = None
        self.res = None

    def run(self):
        t0 = self.mono()
        try:
            self.res = self.ops.say(self.text) or {}
            dur = float(self.res.get("dur_s") or 0) if self.res.get("ok") else 0.0
            self.end_t = self.mono() + dur
            log.info("模式总管 确认「%s」%s（%d ms，%.1f 秒）", self.text, "念了" if self.res.get("ok") else
                     f"没念出来：{self.res.get('err') or self.res.get('error') or self.res.get('skipped')}",
                     int((self.mono() - t0) * 1000), dur)
        except Exception as e:  # noqa: BLE001
            log.warning("模式总管 确认语音失败：%s", e)
        finally:
            self.done.set()

    def wait_quiet(self, cap):
        t0 = self.mono()
        self.done.wait(cap)
        if self.end_t is not None:
            left = min(self.end_t + 0.2 - self.mono(), cap - (self.mono() - t0))
            if left > 0:
                time.sleep(left)


# ============================================================ 真机胶水
class BrainOps:
    """把 ModeManager 接到 run.py 的 Brain 上。scene.py / walk.py 都不改：
    - 场景：scene.start / stop；切换时它自己的「场景模式开了 / 关了」提示由模式总管的提示代替（包一层 _announce，只在切换时静音）；
      场景主人声道另转出来的话先过一遍口令（包一层 _scene_commands，只看 utts = 主人声道另转）
    - 漫游：每次进漫游新建一个 WalkMode（停了就丢），共用 Brain 的手机 / 转写 / 龙头 / 相机 / 预算；主人每句话落定前先过口令
      （包一层 _register_wearer），见 make_walk()。walk.py 的入口签名变了只改 make_walk 这一处"""

    def __init__(self, brain):
        self.b = brain
        self.cfg = brain.cfg
        self.mc = mode_cfg(self.cfg)
        self.walk = None
        self._walk_threads = []
        self._quiet = threading.Event()
        self._tap_saved = None
        self.on_text = None
        sc = brain.scene
        self._orig_announce = sc._announce
        self._orig_scene_cmds = sc._scene_commands
        sc._announce = self._announce
        sc._scene_commands = self._scene_cmds

    # ---- 场景
    def _announce(self, text, say=None):
        if self._quiet.is_set():
            log.debug("场景提示「%s」由模式总管代替", text)
            return None
        return self._orig_announce(text, say)

    def _scene_cmds(self, s, rows, utts, fuzzy=False):
        fn = self.on_text
        if fn is not None:
            # 全场声道 L0 判成「我」的句子也认模式口令。真机遇到过：「Nova出去走走」L0 一字不差，
            # 主人声道（骨传导）另转把名字丢了 → 只看主人声道另转的话口令会落空。「我」= 同一时刻主人声道有能量，仍是本人。
            for r in rows or ():
                if r.get("speaker") != "我":
                    continue
                try:
                    if fn(r.get("text") or "", src="scene_l0_me"):
                        return None
                except Exception as e:  # noqa: BLE001
                    log.warning("场景里认模式口令出错：%s", e)
            for u in utts or ():
                try:
                    if fn(u.get("text") or "", src="scene_owner"):
                        return None
                except Exception as e:  # noqa: BLE001
                    log.warning("场景里认模式口令出错：%s", e)
        return self._orig_scene_cmds(s, rows, utts, fuzzy=fuzzy)

    def scene_active(self):
        return bool(self.b.scene.active)

    def start_scene(self, kind):
        self._quiet.set()
        try:
            self.b.scene.start("模式总管", kind=kind)
        finally:
            self._quiet.clear()

    def stop_scene(self, why):
        s = self.b.scene.sess
        self._quiet.set()
        try:
            self.b.scene.stop(why)
        finally:
            self._quiet.clear()
        ths = list(getattr(s, "threads", []) or []) if s is not None else []
        return _join_left(ths, float(self.mc.get("stop_wait_s", 8.0)))

    # ---- 漫游
    def start_walk(self, on_text):
        before = set(threading.enumerate())
        h = WalkHandle(self.b, on_text)
        self.walk = h
        h.start()
        time.sleep(0.05)
        self._walk_threads = [t for t in threading.enumerate() if t not in before and t.name in WALK_LOOPS]

    def stop_walk(self, why):
        h, self.walk = self.walk, None
        if h is None:
            return []
        wait = float(self.mc.get("stop_wait_s", 8.0))
        try:
            h.stop(timeout=min(5.0, wait))
        finally:
            if self.b.tap is not None:
                self.b.tap.boost(False)           # 老 walk.stop 不收龙头的快拉，这里兜底
        ths = list(set(self._walk_threads) | set(h.threads()))
        self._walk_threads = []
        return _join_left(ths, wait)              # 拍照循环可能正卡在一次拍照里（最多 7 秒），等它退

    def walk_press(self):
        if self.walk is not None:
            self.walk.press()

    # ---- 眼镜连续取帧
    def cam_off(self, owner, why, wait_s=3.0):
        """释放眼镜取帧相机的持有者（"*" = 全部）。手机确定没有 /ear/cam（老 App）或从没用过就不发；最多等 wait_s 秒，不卡模式切换。"""
        phone = self.b.phone
        caps = getattr(phone, "caps", None) or {}
        if phone is None or caps.get("ear_cam") is False or caps.get("/ear/cam") is False:
            return False
        if not (caps.get("ear_cam") or caps.get("/ear/cam")):
            return False
        done = threading.Event()

        def go():
            try:
                o = phone.cam(on=False, owner=owner, wait_ms=1500)
                log.info("模式总管：眼镜取帧释放 %s（%s）→ %s 持有者 %s", owner, why, o.get("code") or "ok",
                         [h.get("owner") for h in ((o.get("cam") or {}).get("holders") or [])])
            except Exception as e:  # noqa: BLE001
                log.warning("模式总管：眼镜取帧释放 %s 没发出去（%s）：%s（手机租期到了会自己关）", owner, why, e)
            finally:
                done.set()
        threading.Thread(target=go, name="cam-off", daemon=True).start()
        done.wait(wait_s)
        return True

    # ---- 快反
    def quick(self, trigger, no_audio=False):
        if no_audio:
            trigger = dict(trigger, no_audio=True, no_audio_why="待命中麦克风关着，没有最近的声音（只看照片）")
        self.b.trigger_quick(trigger)

    # ---- 麦克风
    def mics(self, on, keep_owner=False):
        tap, phone = self.b.tap, self.b.phone
        src = (self.cfg.get("tap") or {}).get("ear_source", "MIC")
        res = {}
        if on:
            self.restore_tap()
            if tap is not None:
                tap.suspend(False)
            for which in ("ear", "audio"):
                try:
                    res[which] = phone.start_stream(which, src)
                except Exception as e:  # noqa: BLE001
                    res[which] = (False, str(e))
        else:
            if tap is not None:
                tap.suspend(True)
                self._slow_tap()
            for which in (("ear",) if keep_owner else ("ear", "audio")):
                try:
                    res[which] = phone.stop_stream(which)
                except Exception as e:  # noqa: BLE001
                    res[which] = (False, str(e))
            if keep_owner:
                try:
                    res["audio"] = phone.start_stream("audio", src)
                except Exception as e:  # noqa: BLE001
                    res["audio"] = (False, str(e))
        log.info("模式总管 %s麦克风：%s", "开" if on else ("关全场（主人声道留着听口令）" if keep_owner else "关两路"),
                 "；".join(f"{k} {'成功' if v[0] else '失败'} {v[1]}" for k, v in res.items()))
        return res

    def _slow_tap(self):
        """待命关了麦：龙头空拉放慢到 standby_tap_interval_s（只改运行中的 [tap] 间隔，唤醒时原样恢复）。"""
        tap = self.b.tap
        iv = float(self.mc.get("standby_tap_interval_s", 3.0) or 0)
        if tap is None or iv <= 0 or self._tap_saved is not None:
            return
        self._tap_saved = {k: tap.c.get(k) for k in ("idle_interval_s", "remote_interval_s")}
        for k in self._tap_saved:
            tap.c[k] = max(iv, float(self._tap_saved[k] or 0))

    def restore_tap(self):
        tap = self.b.tap
        if tap is None or self._tap_saved is None:
            return
        for k, v in self._tap_saved.items():
            if v is None:
                tap.c.pop(k, None)
            else:
                tap.c[k] = v
        self._tap_saved = None

    def mic_leak(self, keep_owner=False):
        tap = self.b.tap
        if tap is None:
            return False
        return tap.fresh("ear") or (not keep_owner and tap.fresh("audio"))

    def make_listener(self, on_text):
        if self.b.tap is None:
            log.warning("待命监听要龙头（[tap] enabled），没有就不听")
            return None
        return StandbyListener(self.cfg, self.b.tap, self.b.asr_aux or self.b.asr, on_text)

    # ---- 包 / 显示 / 朗读 / 佩戴
    def pack_name(self):
        return self.b.pack.name()

    def set_pack(self, name):
        return self.b.pack.switch(name, why="模式总管")

    def notice(self, text):
        return self.b.display.notice(text)

    def reset_display(self, why=""):
        return self.b.display.reset(why)

    def lens_text_age(self):
        """镜片两区有字 → 距最后一次写字的秒数；空 → None。"""
        d = self.b.display
        if not (d.fast or d.slow) or not getattr(d, "last_show_t", 0):
            return None
        return time.monotonic() - d.last_show_t

    def clear_notice(self, text):
        d = self.b.display
        if d.fast == text:
            d.show_fast("", owner=None, clear_slow=False)

    def say(self, text):
        if not self.cfg["fast"].get("speak", True):
            return {"ok": False, "skipped": "不出声（--no-speak）"}
        from . import speech
        return speech.say(self.b.phone, text, speech.voice_cfg(self.cfg, "modes"), echo=self.b.echo)

    def wearing(self):
        try:
            st = self.b.phone.status_lite(timeout=3)
        except Exception:  # noqa: BLE001
            return None
        ar = st.get("auto_reconnect") if isinstance(st, dict) else None
        v = ar.get("wearing") if isinstance(ar, dict) else None
        return v if isinstance(v, bool) else None


def _join_left(threads, wait_s):
    """等这些线程退出（总共最多 wait_s 秒）→ 还活着的线程名。"""
    end = time.monotonic() + wait_s
    for t in threads:
        if t is threading.current_thread():
            continue
        t.join(max(0.0, end - time.monotonic()))
    return sorted(t.name for t in threads if t.is_alive())


class WalkHandle:
    """漫游适配（walk.py 的对外入口只在这一处用）。优先用 walk.py 的正式入口
    WalkSession(cfg, phone, *, store, asr, tap, gemini, budget, camera, ds, keysig) → start() / stop(timeout) / press()；
    没有这个入口就直接建 WalkMode。共用 Brain 的手机 / 转写 / 龙头 / 相机 / 预算（归 Brain 管，停漫游不关它们）。
    「主人一句话落定」先过一遍模式口令：包一层 WalkMode._register_wearer（walk 有正式钩子 on_wearer_text 时用钩子，见 _hook）。"""

    def __init__(self, brain, on_text=None):
        self.b, self.on_text = brain, on_text
        self.sess = None
        self.walk = None
        try:
            from .walk import WalkSession          # noqa: PLC0415
        except ImportError:
            WalkSession = None
        if WalkSession is not None:
            self.sess = WalkSession(brain.cfg, brain.phone, store=brain.store, asr=brain.asr, tap=brain.tap,
                                    gemini=brain.gemini, budget=brain.budget, camera=brain.camera,
                                    ds=getattr(brain, "fastllm", None), keysig=getattr(brain, "keysig", None))

    def start(self):
        if self.sess is not None:
            self.walk = self.sess.start()
            self._hook(self.walk)
        else:
            from .walk import WalkMode, make_frame_source   # noqa: PLC0415
            b = self.b
            frames = make_frame_source(b.cfg.get("walk") or {}, camera=b.camera, phone=b.phone)
            self.walk = WalkMode(b.cfg, b.phone, b.store, b.asr, b.gemini, b.tap, frames, b.budget)
            self._hook(self.walk)
            self.walk.start()
        return self.walk

    def stop(self, timeout=5.0):
        if self.sess is not None:
            return self.sess.stop(timeout=timeout)
        if self.walk is not None:
            try:
                return self.walk.stop(timeout=timeout)
            except TypeError:
                return self.walk.stop()

    def press(self):
        if self.sess is not None:
            return self.sess.press()
        if self.walk is not None:
            return self.walk.press()

    def threads(self):
        return list(getattr(self.walk, "_threads", []) or [])

    def _hook(self, w):
        on_text = self.on_text
        if on_text is None or w is None:
            return
        if hasattr(w, "on_wearer_text"):                    # walk 的正式钩子：主人声道每句先过它，真值 = 口令（walk 不回、记 mode_command）
            w.on_wearer_text = lambda text, meta: on_text(text, src="walk_wearer", voiced_s=(meta or {}).get("voiced_s"))
            return
        if not callable(getattr(w, "_register_wearer", None)):
            log.warning("walk.py 没有 _register_wearer：漫游里认不了「名字 + 动作词」口令（双击照样能关）")
            return
        orig = w._register_wearer

        def hooked(text, t_end, info, cont=False, t_start=None):
            try:
                if text and on_text(text, src="walk_wearer", voiced_s=(info or {}).get("voiced_s")):
                    try:
                        w._log("hear", who="主人", text=text, verdict="mode_command")
                    except Exception:  # noqa: BLE001
                        pass
                    return "mode_command"                 # 不是 reply：漫游不回这句（抢跑那次也作废）
            except Exception as e:  # noqa: BLE001
                log.warning("漫游里认模式口令出错：%s", e)
            return orig(text, t_end, info, cont=cont, t_start=t_start)
        w._register_wearer = hooked


# ============================================================ 待命监听（默认关）
class StandbyListener:
    """待命时只开主人声道：能量断句 → 本机 whisper（第二台、优先级 2）→ 交给 on_text（没名字的句子直接丢，不记原文、
    不调任何模型、不存音频）。防 whisper 凭空出字：人声 < 0.3 秒、字数和人声时长对不上的不算。"""

    def __init__(self, cfg, tap, asr, on_text, clock=time.time):
        from . import audio as au
        self.au = au
        self.cfg, self.tap, self.asr, self.on_text = cfg, tap, asr, on_text
        self.c = mode_cfg(cfg)
        thr = float(cfg["owner"]["speech_rms_dbfs"])
        self.thr = thr
        self.seg = au.Segmenter(thr, 8.0, -45.0, pause_s=0.6, max_utt_s=float(self.c.get("listen_max_utt_s", 6.0)),
                                min_voiced_s=0.4, pre_roll_s=0.3, post_roll_s=0.2)
        self.stop_ev = threading.Event()
        self.th = None
        self.stats = collections.Counter()
        self.gpu_s = 0.0
        self.t0 = clock()
        self.clock = clock

    def start(self):
        self.th = threading.Thread(target=self._loop, name="standby-listen", daemon=True)
        self.th.start()
        log.info("待命监听：开（只听主人声道，没叫名字的句子直接丢）")

    def stop(self):
        self.stop_ev.set()
        if self.th is not None and self.th is not threading.current_thread():
            self.th.join(5)
        log.info("待命监听：关（%s）", self.snapshot())

    def snapshot(self):
        mins = max(1e-6, (self.clock() - self.t0) / 60)
        return dict(self.stats, gpu_s=round(self.gpu_s, 1), minutes=round(mins, 1),
                    gpu_s_per_hour=round(self.gpu_s / mins * 60, 1))

    def _loop(self):
        ring = self.tap.rings["audio"]
        pos = None
        while not self.stop_ev.wait(0.3):
            try:
                if pos is None:
                    pos = ring.total
                    continue
                pcm, total = ring.since_total(pos)
                start = total - len(pcm)
                pos = total
                if not pcm:
                    continue
                for u in self.seg.feed(pcm, start, wall_of=ring.wall_at):
                    self._utt(u)
            except Exception as e:  # noqa: BLE001
                log.exception("待命监听出错：%s", e)

    def _utt(self, u):
        self.stats["utts"] += 1
        ac = self.cfg.get("asr") or {}
        names = assistant_names(self.cfg)
        prompt = (ac.get("l0_prompt") or "") + ("".join(n + "，" for n in names[:1]))   # 只带名字，不带动作词（防照抄出口令）
        t0 = time.perf_counter()
        tr = self.asr.transcribe_pcm(u["pcm"], audio_ctx=int(ac.get("l0_audio_ctx", 512) or 0) or None,
                                     prompt=prompt or None, priority=2)
        self.gpu_s += time.perf_counter() - t0
        pre = (ac.get("l0_prompt") or "").split("。")[0]
        text = "".join(x.get("text") or "" for x in tr.get("segments") or [] if not (pre and pre in (x.get("text") or "")))
        if not text.strip():
            self.stats["empty"] += 1
            return
        n = pinyin.han_len(text)
        cps = n / max(u["voiced_s"], 0.1)
        if n and not (1.2 <= cps <= 15.0):
            self.stats["cps_reject"] += 1
            return
        if self.on_text(text, src="standby_listen", voiced_s=u["voiced_s"]):
            self.stats["commands"] += 1


# ============================================================ 本机控制口
def serve_ctl(mgr, port, host="127.0.0.1"):
    """GET /mode = 状态；POST /mode?to=scene|walk|standby|wake|toggle（或 eq / plain = 场景 + 换包）= 切（等执行完回结果）；
    POST /mode/text?text=…（或 body {"text"}）= 当成主人声道一句话过口令（调试用）；POST /mode/key?kind=single|double = 模拟镜腿。"""
    port = int(port or 0)
    if port <= 0:
        return None

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _json(self, obj, code=200):
            b = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n > 0 else b""
            try:
                return json.loads(raw.decode("utf-8")) if raw.strip() else {}
            except ValueError:
                return {}

        def do_GET(self):
            u = urllib.parse.urlparse(self.path)
            if u.path in ("/mode", "/"):
                return self._json(mgr.status())
            return self._json({"ok": False, "routes": ["GET /mode", "POST /mode?to=…", "POST /mode/text?text=…",
                                                       "POST /mode/key?kind=single|double"]}, 404)

        def do_POST(self):
            u = urllib.parse.urlparse(self.path)
            q = dict(urllib.parse.parse_qsl(u.query))
            body = self._body()
            if u.path == "/mode":
                to = str(q.get("to") or body.get("to") or "").lower()
                pack = q.get("pack") or body.get("pack")
                if to in ("eq", "plain"):
                    to, pack = SCENE, to
                return self._json(mgr.request(to, f"控制口 {to}{' + ' + pack if pack else ''}", src="ctl", pack=pack,
                                              wait=True, timeout=float(q.get("timeout") or 60)))
            if u.path == "/mode/text":
                text = q.get("text") or body.get("text") or ""
                ok = mgr.on_owner_text(text, src="ctl")
                return self._json({"ok": True, "consumed": ok, "mode": mgr.mode, "applying": mgr.applying})
            if u.path == "/mode/key":
                kind = q.get("kind") or body.get("kind")
                if kind not in (SINGLE, DOUBLE):
                    return self._json({"ok": False, "error": "kind = single | double"}, 400)
                mgr._click(kind, {"held_ms": 0, "via": "ctl", "delay_ms": 0})
                return self._json({"ok": True, "mode": mgr.mode})
            return self._json({"ok": False}, 404)

    try:
        srv = ThreadingHTTPServer((host, port), H)
    except OSError as e:
        log.warning("模式控制口 %s:%d 起不来（%s），只能用镜腿 / 口令切", host, port, e)
        return None
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, name="modes-ctl", daemon=True).start()
    log.info("模式控制口：http://%s:%d/mode（python3 brain/tools/mode.py status | scene | walk | standby | wake | eq | plain）",
             host, port)
    return srv
