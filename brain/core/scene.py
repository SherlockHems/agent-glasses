"""场景模式：长按镜腿开 / 关；开着时 L0～L3 全开，按需拍照。

一个场景 = 一个 Session（自己的停止信号、文字记录、拍照策略、统计），关掉后后台出场景小结。开着时有四个线程：
- L0（_l0_loop）：按停顿断句（l0_mode=vad）：每 l0_poll_s 秒看龙头（/ear/since）有没有新音频，边到边过 audio.Segmenter
  （对方停顿 vad_pause_s 就截一句、单句最长 vad_max_utt_s、人声太短丢掉；眼镜自己在放声音的那段当静音 = 回声屏蔽，core/echo.py）
  → 截下的句子进转写队列，_asr_loop 逐句 whisper（audio_ctx=512 快约 3 倍）→ 幻听过滤 → 主人声道定「我 / 对方」→ transcript.jsonl
  →「对方」的句子立刻交给提词（core/prompter.py，流式快模型 → 镜片，只显示不朗读）。手机没有 /ear/since 时退回旧的切块：
  每 chunk_s 秒切一块 → 能量门 → whisper；句子被块尾切断时，把这半句的音频留到下一块一起转（不重复、不切句）
  主人声道自己有声音时另转一遍，用来认「开始会议模式 / 结束」和指令词
- L1 哨兵（_sentinel_loop）：每 sentinel.interval_s 秒判一次；L0 来了新句子立刻粗筛一次（对方提问、对方连续说太久、主人指令词），
  命中再用快模型复核。每次判断（含不介入）都写 decisions.jsonl（type=sentinel）。介入 = 以 kind=sentinel 触发一次快反。
   提词开着时，「对方提问 / 连续说」交给提词逐句判，哨兵只管主人指令词（照样拍照 + 朗读的快反），其余只记录
- 拍照（_photo_loop）：按慢思考最新的 photo_policy 拍（拿到之前默认 photo_default_s=10 秒一张，夹在 photo_min_s～photo_max_s；
  silent = 只保底 photo_silent_floor_s=60 秒一张）。转头、有人在安静后开口时提前拍（静默时只认转头）。快门前等头稳
  head_still_s（最多 head_still_max_wait_s），拍完算清晰度，糊了补拍一张、糊照片不送模型。每张跟上一张送模型的照片比 dHash，
  足够像就只存档不送模型
- 定时器（_ticker_loop）：约每秒拉一次 /status 看 glass_dev.head.seq（眼镜端转头事件，旧眼镜没有就安静降级）和
  auto_reconnect.wearing（佩戴信号：连续没戴 wear_off_s=60 秒 → 场景暂停，连续戴着 wear_on_s=10 秒 → 恢复并念一句）；
  每 slow_interval_s 秒交慢思考一轮（上一轮没跑完就跳过，不排队；暂停时不跑）；额度恢复检查
会议模式（kind=会议）：默认也调外部模型（scene.meeting_external=true）。设成 false 时：只本机转写，
哨兵只走规则只记录，照片只存档，不跑提词和慢思考定时轮，按镜腿给本机回应，小结只做本机统计。
"""
import collections
import datetime as _dt
import json
import os
import queue
import re
import threading
import time

from . import audio as au
from . import pinyin
from .asr import l0_dedup, l0_filter, label_speakers
from .camera import CameraSkip, clamp_policy
from .gemini import GeminiError
from .phone import PhoneError, Unsupported
from .sentinel import SentinelJudge, SentinelRules, find_command, fmt_hit, fmt_rows, is_question, needs_answer, t2s
from .util import clip_width, iso_now, log
from .vad import make_vad

BPS = 32000
WEEK = "一二三四五六日"
_PUNCT_RE = re.compile(r"[\s。，,.!！?？~～…、\"'“”：:；;]")
_CLAUSE_RE = re.compile(r"[。，,.!！?？；;…]+")


def split_tail(segs, win_s, hold_s=0.8, carry_max_s=6.0):
    """块尾那句可能被切断：最后一句结束点离块尾 < hold_s，就先不发，把它的音频留给下一块。
    → (要发的句子, 留音频的起点秒数或 None)。留的太长（> carry_max_s）或整块就一句，照发不留，防止越滚越长。"""
    if not segs:
        return [], None
    last = segs[-1]
    if last["end"] >= win_s - hold_s and 0.2 < last["start"] and win_s - last["start"] <= carry_max_s:
        return segs[:-1], last["start"]
    return list(segs), None


def match_scene_command(text, kind_words, end_words, end_exact, end_prefix_max=5, fuzzy_min=0.0, fuzzy_extra_chars=3):
    """主人说的话 → None 或 {cmd: kind / end, kind, how, word, sim}。
    - exact：含 kind_words / end_words 里的词（繁体先转简体、去标点）；或整句就是 end_exact 里的（「结束」「结束吧」）
    - prefix：整句很短（≤ end_prefix_max 字）、以「结束」开头、不是问句——whisper 常把「结束场景」听成「结束传 / 结束差景」
    - fuzzy（fuzzy_min > 0 才认）：这句汉字不比口令多 fuzzy_extra_chars 个以上，且拼音相似度 ≥ fuzzy_min
      （core/pinyin.py：「结束差景」0.88、「开始会映螺式」0.83）；几个口令都像时取最像的"""
    t = _PUNCT_RE.sub("", t2s(text))
    if not t:
        return None
    for kind, words in (kind_words or {}).items():
        for w in words:
            if w and w in t:
                return {"cmd": "kind", "kind": kind, "how": "exact", "word": w, "sim": 1.0}
    for w in end_words or ():
        if w and w in t:
            return {"cmd": "end", "kind": None, "how": "exact", "word": w, "sim": 1.0}
    if end_exact is not None and t in set(end_exact):
        return {"cmd": "end", "kind": None, "how": "exact", "word": t, "sim": 1.0}
    if end_prefix_max and end_exact and t.startswith("结束") and len(t) <= end_prefix_max and not is_question(text):
        return {"cmd": "end", "kind": None, "how": "prefix", "word": "结束", "sim": 1.0}
    if fuzzy_min and fuzzy_min > 0 and pinyin.available():
        n = pinyin.han_len(t)
        best = None
        groups = [("kind", k, w) for k, ws in (kind_words or {}).items() for w in ws] + \
                 [("end", None, w) for w in (end_words or ())]
        for cmd, kind, w in groups:
            if not w or n > pinyin.han_len(w) + fuzzy_extra_chars:
                continue
            sim = pinyin.similar(w, t)
            if sim >= fuzzy_min and (best is None or sim > best["sim"]):
                best = {"cmd": cmd, "kind": kind, "how": "fuzzy", "word": w, "sim": round(sim, 2)}
        if best is not None and not is_question(text):
            return best
    return None


def parse_scene_command(text, kind_words, end_words, end_exact, end_prefix_max=5, fuzzy_min=0.0):
    """主人说的话 → ("kind", 种类) | ("end", None) | None（规则见 match_scene_command）。"""
    m = match_scene_command(text, kind_words, end_words, end_exact, end_prefix_max, fuzzy_min)
    return (m["cmd"], m["kind"]) if m else None


def command_in(text, cmd, kind, kind_words, end_words, words=(), min_sim=0.7):
    """另一份转写里有没有「同一个口令」（佐证用，不限句长）：同类口令词（cmd=end 时含「结束」开头的短句规则）字面出现，
    或拼音近似子串相似度 ≥ min_sim。cmd="word" 时看 words（哨兵指令词，如「帮我看看」）。→ (是否, 最高相似度)"""
    t = _PUNCT_RE.sub("", t2s(text or ""))
    if not t:
        return False, 0.0
    if cmd == "word":
        cands = list(words)
    elif cmd == "kind":
        cands = list((kind_words or {}).get(kind) or [])
    else:
        cands = list(end_words or ())
        for piece in [t] + [_PUNCT_RE.sub("", x) for x in _CLAUSE_RE.split(t2s(text or "")) if x.strip()]:
            if piece.startswith("结束") and len(piece) <= 5:
                return True, 1.0
    best = 0.0
    for w in cands:
        if w and w in t:
            return True, 1.0
        if pinyin.available():
            best = max(best, pinyin.similar(w, t))
    return best >= min_sim, round(best, 2)


class Session:
    def __init__(self, kind, why, cfg):
        c = cfg["scene"]
        self.started = time.time()
        self.started_iso = iso_now()
        self.date = _dt.date.today().isoformat()
        self.id = time.strftime("%H%M%S")
        self.kind, self.why = kind, why
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.threads = []
        self.rows = []                  # 本场景全部转写行
        self.owner_utts = []            # 主人声道自己转出来的话 {t, text}
        self.sent_idx = 0               # 哨兵已经看过的行
        self.utt_idx = 0
        self.slow_rows_idx = 0          # 慢思考定时轮已经看过的行
        self.owner_known = False        # 有没有主人声道数据（没有 → 说话人都是「?」）
        self.sentinel_wake = threading.Event()
        self.photo_wake = threading.Event()
        self.photo_events = []
        self.policy = clamp_policy({"mode": "interval", "interval_s": c["photo_default_s"]},
                                   c["photo_min_s"], c["photo_max_s"], c["photo_default_s"])
        self.policy_from = "default"
        self.last_capture_t = 0.0
        self.last_other_t = None
        self.head_seq = None
        self.head_state = "unknown"
        self.cooldown_until = 0.0
        self.cmd_seen = {}
        self.scene_cmd_seen = {}
        self.last_slow_tick = self.started
        self.tick_wanted = None         # 哨兵快反想要的复核（快反 id）：提前到几秒后的定时轮里做，不单独占一次 codex
        self.tick_wanted_at = 0.0
        self.reviewed_fast = set()      # 已经在定时轮里复核过的快反 id
        self.slow_last_photo_t = 0.0
        self.recent_decisions = collections.deque(maxlen=12)
        self.paused = {"gemini": False, "codex": False}
        self.notes_once = set()
        self.cam0 = {}
        self.stats = collections.Counter()
        self.asr_q = queue.Queue()      # L0 截好的句子 → 逐句转写
        self.owner_q = queue.Queue()    # 主人声道 → 另转认口令
        self.utt_n = 0
        self.seg_stats = {}
        self.paused_wear = False        # 摘下眼镜暂停中
        self.pause_t = 0.0
        self.wear_val = None            # 最近一次佩戴信号 True / False / None（拿不到）
        self.wear_since = 0.0           # 这个值从什么时候开始一直没变
        self.mic_off = False            # 摘下久了大脑关了麦克风
        self.l0_reset = False           # 恢复后 L0 从龙头当前末尾重新开始（不补转暂停期间的声音）
        self.vad_engine = None          # L0 断句实际用的人声检测：silero / energy
        self.early = {}                 # 抢跑转写：半句起点 start_pos → {key=最后一帧人声结尾, tr, handle, …}
        self.early_cur = None           # 当前这半句已经抢跑过的那条
        self.early_lock = threading.Lock()
        # 渐进转写——对方还在说时每约 1 秒（或刚一停顿）把这半句整段转一次，预写开头 + 读局
        self.partial = None             # 当前这半句 {start_pos, t_last, busy, cov_end, tr, segs, ev, pre, pre_key, pre_row, paused}
        self.partial_q = queue.Queue()
        self.other_run = 0.0            # 对方又开口检测：全场有人声、主人声道没有的累计秒数
        self.other_gap = 0.0
        self.vchk = -1                  # 已经看过的全场帧位置


class SceneMode:
    def __init__(self, cfg, phone, store, display, asr, tap, on_intervene=None, *, gemini=None, camera=None,
                 budget=None, slow=None, quick=None, price_fn=None, prompter=None, echo=None):
        self.cfg = cfg
        self.c = cfg["scene"]
        self.sc = cfg.get("sentinel") or {}
        self.phone, self.store, self.display, self.asr, self.tap = phone, store, display, asr, tap
        self.asr_owner = None           # 第二台 whisper-server（asr.aux_server_port）：主人声道另转走它，不挡 L0；None = 用 self.asr
        self.on_intervene = on_intervene
        self.camera, self.budget, self.slow, self.quick = camera, budget, slow, quick
        self.price_fn = price_fn
        self.gemini = gemini
        self.prompter = prompter        # core.prompter.Prompter：逐句提词
        self.ktv = None                 # core.ktv.Ktv：跟读滚动提词 + 读局
        self.deep = None                # core.deep.DeepThinker：对话中的慢脑：对方每说完一句想一次，对话中 codex 定时轮让位
        self.pack = None                # core.pack.PackManager：背板包（场景开 / 戴回时把 hud 再推一遍）
        self.echo = echo                # core.echo.EchoGuard：眼镜放声音期间全场声道不进 L0
        self.judge = None
        if gemini is not None and self.sc.get("use_llm", True):
            try:
                self.judge = SentinelJudge(cfg, gemini)
            except OSError as e:
                log.warning("哨兵提示词读不到（%s），哨兵只走规则", e)
        self.active = False
        self.kind = "通用"
        self.started_at = None
        self.sess = None
        self._lock = threading.Lock()

    def attach(self, quick=None, slow=None, prompter=None, echo=None, asr_owner=None, ktv=None, deep=None, pack=None):
        if deep is not None:
            self.deep = deep
        if pack is not None:
            self.pack = pack
        if ktv is not None:
            self.ktv = ktv
        if asr_owner is not None:
            self.asr_owner = asr_owner
        if quick is not None:
            self.quick = quick
        if slow is not None:
            self.slow = slow
        if prompter is not None:
            self.prompter = prompter
        if echo is not None:
            self.echo = echo

    def prompter_on(self, s=None):
        s = s or self.sess
        return (self.prompter is not None and bool((self.cfg.get("prompter") or {}).get("enabled", True))
                and s is not None and not self.local_only(s) and not s.paused_wear and not s.stop.is_set())

    def ktv_on(self, s=None):
        return self.ktv is not None and self.ktv.enabled() and self.prompter_on(s)

    def _kc(self):
        return self.cfg.get("ktv") or {}

    # ------------------------------------------------------------ 状态
    def describe(self):
        s = self.sess
        if not s:
            return "待命（只在按镜腿时响应）"
        extra = "，会议隐私：不调外部模型" if self.local_only(s) else ""
        if s.paused_wear:
            extra += "，眼镜摘下了、场景暂停中"
        return f"场景模式（{s.kind}），已开 {int(time.time() - s.started)} 秒{extra}"

    def local_only(self, s=None):
        s = s or self.sess
        return bool(s) and s.kind == "会议" and not self.c.get("meeting_external", False)

    def _dec(self, s, obj):
        obj = dict(obj)
        if s is not None:
            obj.setdefault("scene", s.id)
        self.store.append("decisions.jsonl", obj)
        return obj

    def toggle(self, why="long_press"):
        if self.active:
            self.stop(why)
        else:
            self.start(why)
        return self.active

    # ------------------------------------------------------------ 开 / 关
    def start(self, why, kind="通用"):
        with self._lock:
            if self.sess is not None:
                return
            s = Session(kind, why, self.cfg)
            s.cam0 = self.camera.snapshot() if self.camera else {}
            self.sess, self.active, self.kind, self.started_at = s, True, kind, s.started
        # [scene] photo_source = glass_hires → 登记眼镜相机（owner=scene，后台线程），这场拍照走眼镜自己的相机
        photo_src = "phone_photo"
        if self.camera is not None and self.c.get("photo_enabled", True) and hasattr(self.camera, "glass_begin"):
            try:
                photo_src = "glass_hires" if self.camera.glass_begin("scene") is not None else "phone_photo"
            except Exception as e:  # noqa: BLE001
                log.warning("场景拍照：眼镜相机登记出错（%s），这场走系统拍照", e)
        if kind == "会议":
            self.display.notice("场景模式开")
            self._meeting_notice(s)                     # 会议只念这一句，免得两句叠在一起
        else:
            self._announce("场景模式开", "场景模式开了")
        self._dec(s, {"type": "scene", "action": "on", "kind": kind, "why": why, "photo_src": photo_src,
                      "photo_note": getattr(self.camera, "glass_note", None) if photo_src != "glass_hires" else None})
        log.info("场景模式开（%s）", kind)
        loops = []
        if self.tap is not None:
            self.tap.boost(True)
        if self.c.get("l0_enabled"):
            loops.append(("L0", self._l0_loop))
            loops.append(("asr", self._asr_loop))
            loops.append(("owner_asr", self._owner_loop))
            if self.ktv is not None and self.ktv.enabled() and self._kc().get("partial_asr", True):
                loops.append(("partial_asr", self._partial_loop))
            if self.sc.get("enabled", True):
                loops.append(("sentinel", self._sentinel_loop))
        if self.camera is not None and self.c.get("photo_enabled", True):
            loops.append(("photo", self._photo_loop))
        loops.append(("ticker", self._ticker_loop))
        for name, fn in loops:
            t = threading.Thread(target=fn, args=(s,), name=name, daemon=True)
            s.threads.append(t)
            t.start()
        if self.ktv is not None and self.ktv.enabled():
            self.ktv.start_session(s, self, self.tap, self.asr)
        if self.pack is not None:
            self.pack.on_scene_start()

    def stop(self, why, summary="auto", wait=False):
        with self._lock:
            s = self.sess
            if s is None:
                return None
            self.sess, self.active = None, False
        s.stop.set()
        s.sentinel_wake.set()
        s.photo_wake.set()
        self._early_clear(s, "场景已关")
        if self.ktv is not None:
            self.ktv.stop_session(s)
        if getattr(s, "mic_off", False):
            self._mic_on(s, "场景关了")              # 场景外麦克风照常开着（按镜腿要最近 60 秒）
        if self.tap is not None:
            self.tap.boost(False)
        cur = threading.current_thread()
        for t in s.threads:
            if t is not cur:
                t.join(3)
        glass = None
        if self.camera is not None and hasattr(self.camera, "glass_end"):
            try:
                glass = self.camera.glass_end(f"场景关：{why}")     # 释放 owner=scene（拍照线程退了之后再放，退不出来的那张也不会改走 /photo）
            except Exception as e:  # noqa: BLE001
                log.warning("场景拍照：释放眼镜相机出错（%s）：%s（手机租期到了会自己放）", why, e)
        self._announce("场景模式关", "场景模式关了")
        dur = int(time.time() - s.started)
        cam = self.camera.snapshot() if self.camera else {}
        cam_delta = {k: cam.get(k, 0) - s.cam0.get(k, 0) for k in ("requests", "ok", "timeouts", "errors", "joined",
                                                                   "reused", "sent")} if cam else {}
        rec = {"type": "scene", "action": "off", "kind": s.kind, "why": why, "duration_s": dur, "rows": len(s.rows),
               "stats": dict(s.stats), "camera": cam_delta, "policy": s.policy, "policy_from": s.policy_from,
               "segmenter": dict(s.seg_stats), "vad": s.vad_engine}
        if glass is not None:
            rec["glass"] = glass
        if self.prompter is not None:
            rec["prompter"] = dict(self.prompter.stats)
        if self.ktv is not None and self.ktv.enabled():
            rec["ktv"] = dict(self.ktv.stats, rate_cps=round(self.ktv.rate, 2))
        if self.budget:
            rec["budget"] = self.budget.snapshot()
        self._dec(s, rec)
        log.info("场景模式关（持续 %d 秒，转写 %d 句，拍照 %s，哨兵判断 %d 次、介入 %d 次）", dur, len(s.rows),
                 cam_delta or "无", s.stats["sentinel_evals"], s.stats["interventions"])
        if not self.c.get("summary_enabled", True):
            return None
        mode = "local" if (summary == "local" or self.local_only(s) or self.slow is None) else "codex"
        th = threading.Thread(target=self._summarize, args=(s, mode), name="summary", daemon=True)
        th.start()
        if wait:
            th.join(self.cfg["slow"]["timeout_s"] + 15 if mode == "codex" else 15)
        return th

    def set_kind(self, kind, why="voice"):
        s = self.sess
        if not s or s.kind == kind:
            return
        old, s.kind, self.kind = s.kind, kind, kind
        self._dec(s, {"type": "scene", "action": "kind", "from": old, "kind": kind, "why": why})
        log.info("场景种类 %s → %s（%s）", old, kind, why)
        if kind == "会议":
            self._meeting_notice(s)
        else:
            self._announce(f"{kind}模式", f"切到{kind}模式")

    def _meeting_notice(self, s):
        if self.local_only(s):
            self._announce("会议模式：只本机转写", "会议模式，只在本机转写")
        else:
            self._announce("会议模式：会用外部模型", "会议模式，会用外部模型")

    def _announce(self, text, say=None):
        """状态提示：镜片显示，并念一句。看不清镜片的时候主要靠听，
        场景误开误关只显示不念，根本不会知道。念放后台线程，不卡开关。scene.speak_notices=false 关掉。"""
        self.display.notice(text)
        if (not say or self.quick is None or not self.c.get("speak_notices", True)
                or not self.cfg["fast"].get("speak", True)):
            return

        def _go():
            for attempt in (1, 2):                 # 戴回时这一句可能念不出来：记全失败原因并重试一次
                try:
                    r = self.quick._speak(say)
                    if r.get("ok"):
                        return
                    why = r.get("error") or r.get("skipped") or f"{r.get('code')} {r.get('message')} state={r.get('state')}"
                    log.warning("状态提示「%s」第 %d 次没念出来：%s（回包 %s）", say, attempt, why,
                                {k: v for k, v in r.items() if k not in ("ok",)} if isinstance(r, dict) else r)
                    if r.get("skipped"):
                        return
                except Exception as e:  # noqa: BLE001
                    log.warning("状态提示「%s」第 %d 次没念出来：%s", say, attempt, e)
                if attempt == 1:
                    time.sleep(2.0)
        threading.Thread(target=_go, name="announce", daemon=True).start()

    def note_fast(self, trigger):
        """任何一次快反（按镜腿、口头、哨兵）之后，哨兵冷却 cooldown_s 秒，别紧跟着又插话。"""
        s = self.sess
        if s:
            s.cooldown_until = max(s.cooldown_until, time.time() + float(self.sc.get("cooldown_s", 45)))

    def request_tick(self, fast_id):
        """哨兵触发的快反上镜了：把下一轮定时轮提前到 followup_delay_s 秒后，顺带复核这次快反（代替单独补一轮慢思考）。"""
        s = self.sess
        if s:
            s.tick_wanted = fast_id
            s.tick_wanted_at = time.time() + float(self.c.get("followup_delay_s", 3))

    def on_directive(self, d):
        if self.sess and isinstance(d, dict) and d.get("photo_policy"):
            self.set_policy(d["photo_policy"], src=f"慢思考 {d.get('id', '')}")

    def set_policy(self, p, src="慢思考"):
        s = self.sess
        if not s:
            return
        pol = clamp_policy(p, self.c["photo_min_s"], self.c["photo_max_s"], self.c["photo_default_s"])
        s.policy, s.policy_from = pol, src
        self._dec(s, {"type": "photo_policy", "raw": p, "applied": pol, "from": src})
        log.info("拍照策略 → %s（%s）盯：%s", "静默不拍" if pol["mode"] == "silent" else f"每 {pol['interval_s']:.0f} 秒",
                 src, pol["watch"] or "无")
        with s.lock:
            s.photo_events.append(("policy", None))
        s.photo_wake.set()

    # ------------------------------------------------------------ L0 感知
    def _next_chunk(self, st):
        """→ (pcm, source)。优先龙头增量，没有就 /ear/last 取上次到现在这段（最多 30 秒）。"""
        tap = self.tap
        now = time.time()
        if tap is not None and tap.fresh("ear"):
            ring = tap.rings["ear"]
            if st.get("src") != "tap" or "pos" not in st:
                st["src"], st["pos"], st["last_fetch"] = "tap", ring.total, now
                return b"", "tap"
            pcm, st["pos"] = ring.since_total(st["pos"])
            st["last_fetch"] = now
            return pcm, "tap"
        secs = min(30.0, max(float(self.c["chunk_s"]), now - st.get("last_fetch", now - self.c["chunk_s"])))
        st["src"], st["last_fetch"] = "/ear/last", now
        st.pop("pos", None)
        try:
            pcm, _ = au.wav_to_pcm(self.phone.ear_last_wav(round(secs, 1)))
        except (PhoneError, Unsupported, ValueError) as e:
            log.warning("L0 取音失败：%s", e)
            return b"", "none"
        return pcm, "/ear/last"

    def _owner_for(self, win, src):
        """跟全场这块结尾对齐的主人声道（同样长）。没有就 None。"""
        tap = self.tap
        if tap is not None and tap.fresh("audio"):
            return tap.rings["audio"].last(win) or None
        if src == "/ear/last":
            try:
                pcm, _ = au.wav_to_pcm(self.phone.owner_last_wav(round(win, 1)))
                return pcm or None
            except (PhoneError, Unsupported, ValueError):
                return None
        return None

    def _l0_loop(self, s):
        """按停顿断句（龙头新鲜时）；龙头没有 / 断了就退回每 chunk_s 秒切一块。摘下眼镜暂停时什么都不转。"""
        st = {"carry": b""}
        gvad, _ = make_vad(self.c)               # 断句器和切块能量门各用各的 Silero 状态
        gate = au.VoiceGate(self.c.get("vad_abs_dbfs", -68), self.c.get("vad_margin_db", 8),
                            self.c.get("vad_min_voiced_s", 0.5), floor_cap_dbfs=self.c.get("vad_floor_cap_dbfs", -45),
                            vad=gvad, vad_on=self.c.get("vad_on", 0.5))
        svad, eng = make_vad(self.c)
        seg = au.Segmenter(self.c.get("vad_abs_dbfs", -68), self.c.get("vad_margin_db", 8),
                           self.c.get("vad_floor_cap_dbfs", -45), pause_s=self.c.get("vad_pause_s", 0.6),
                           max_utt_s=self.c.get("vad_max_utt_s", 8.0), min_voiced_s=self.c.get("vad_utt_min_voiced_s", 0.4),
                           pre_roll_s=self.c.get("vad_pre_roll_s", 0.3), post_roll_s=self.c.get("vad_post_roll_s", 0.2),
                           vad=svad, vad_on=self.c.get("vad_on", 0.5), vad_off=self.c.get("vad_off", 0.35))
        s.vad_engine = eng
        vad = str(self.c.get("l0_mode", "vad")).lower() == "vad"
        poll = float(self.c.get("l0_poll_s", 0.1)) if vad else float(self.c["chunk_s"])
        self._next_chunk(st)                     # 从开场景这一刻起
        last_chunk = time.time()
        mode = None
        while not s.stop.wait(poll):
            try:
                if s.paused_wear or s.l0_reset:
                    if not st.get("paused"):
                        seg.reset()
                        self._early_clear(s, "场景暂停 / 重新开始")
                        st.update(paused=True, carry=b"")
                        st.pop("spos", None)
                        st.pop("held", None)
                    if s.paused_wear:
                        continue
                    s.l0_reset = False
                    st.pop("paused", None)
                    self._next_chunk(st)         # 恢复：从龙头当前末尾重新开始，不补转暂停期间的声音
                    last_chunk = time.time()
                if vad and self.tap is not None and self.tap.fresh("ear"):
                    if mode != "vad":
                        mode = "vad"
                        log.info("L0 按停顿断句（%s，停顿 %.1f 秒截句，单句最长 %.0f 秒）",
                                 "Silero 人声检测" if eng == "silero" else "能量门", float(self.c.get("vad_pause_s", 0.6)),
                                 float(self.c.get("vad_max_utt_s", 8.0)))
                    self._l0_stream_step(s, st, seg)
                elif time.time() - last_chunk >= float(self.c["chunk_s"]):
                    if mode != "chunk":
                        if mode == "vad":
                            for u in seg.flush():
                                s.asr_q.put(u)
                            st.pop("spos", None)
                        mode = "chunk"
                        log.info("L0 每 %s 秒切一块（%s）", self.c["chunk_s"],
                                 "l0_mode=chunk" if not vad else "龙头没有新鲜音频，退回切块")
                    last_chunk = time.time()
                    self._l0_step(s, st, gate)
                s.seg_stats = dict(seg.stats)
            except Exception as e:  # noqa: BLE001  一块出错不能停掉整个 L0
                log.exception("L0 这一块出错：%s", e)
                s.stats["l0_errors"] += 1

    def _l0_stream_step(self, s, st, seg):
        """龙头里新到的全场音频喂给断句器（只读到两路同步点为止，主人声道才对得齐）；截下的句子带上对齐的主人声道进转写队列。"""
        tap = self.tap
        ring = tap.rings["ear"]
        sync = tap.sync if tap.fresh("audio") else None
        end = sync[0] if sync else ring.total
        if "spos" not in st:
            st["spos"] = end
            if not st.get("primed"):              # 开场：龙头里已有的最近一段先估底噪、热 Silero（不出句子）
                st["primed"] = True
                ps = float(self.c.get("vad_prime_s", 10))
                if ps > 0:
                    seg.prime(ring.slice_total(max(0, end - int(ps * BPS) // 2 * 2), end))
            return
        if end <= st["spos"]:
            return
        pcm = ring.slice_total(st["spos"], end)
        start = end - len(pcm)
        st["spos"] = end
        if not pcm:
            return
        muted = self.echo.muted if (self.echo is not None and self.c.get("echo_guard", True)) else None
        if muted is not None and sync:
            self._owner_during_echo(s, st, muted, ring.wall_at(start), ring.wall_at(end),
                                    tap.rings["audio"].slice_total(sync[1] - (sync[0] - start), sync[1] - (sync[0] - end)))
        was = seg.in_speech
        utts = seg.feed(pcm, start, wall_of=ring.wall_at, muted=muted)
        if seg.in_speech and not was and self.prompter is not None and self.prompter_on(s):
            # 有人开口：先把到提词模型（快模型 / Gemini）的长连接备好
            threading.Thread(target=self.prompter.warm, name="warm", daemon=True).start()
        for u in utts:
            if sync:
                oring = tap.rings["audio"]
                u["owner_pcm"] = oring.slice_total(sync[1] - (sync[0] - u["start_pos"]), sync[1] - (sync[0] - u["end_pos"]))
            s.asr_q.put(u)
        if self.ktv is not None and self.ktv.enabled():
            self._other_voice_step(s, seg, ring, sync)
        self._early_step(s, seg, ring, sync)
        if self.ktv is not None and self.ktv.enabled() and self._kc().get("partial_asr", True):
            self._partial_step(s, seg, ring, sync)

    # ------------------------------------------------------------ KTV：对方又开口 / 渐进转写
    def _other_voice_step(self, s, seg, ring, sync):
        """全场声道这帧是人声（Silero）而对齐的主人声道没声 = 对方在说；累计 other_voice_s（中间断 0.5 秒清零）→ 告诉 KTV
        （主人正在念时对方又开口 → 本轮收住）。"""
        if not sync or self.tap is None:
            return
        oring = self.tap.rings["audio"]
        thr = float(self.cfg["owner"]["speech_rms_dbfs"])
        need = float(self._kc().get("other_voice_s", 0.6))
        for fpos, voiced in list(seg.flog):
            if fpos <= s.vchk:
                continue
            s.vchk = fpos
            op = sync[1] - (sync[0] - fpos)
            olv = au.rms_dbfs(oring.slice_total(op, op + 3200)) if op >= 0 else -120.0
            if voiced and olv < thr:
                s.other_run += 0.1
                s.other_gap = 0.0
            else:
                s.other_gap += 0.1
                if s.other_gap >= 0.5:
                    s.other_run = 0.0
            if s.other_run >= need - 1e-6:
                s.other_run = 0.0
                s.stats["ktv_other_voice"] += 1
                self.ktv.on_other_voice(ring.wall_at(fpos + 3200))

    def _partial_step(self, s, seg, ring, sync):
        """对方还在说（没停够 early_pause_s）：每 partial_every_s 秒、或刚停顿 partial_pause_s 且多了 ≥ 0.4 秒新人声，把这半句
        整段转一次（L0 那台、512 窗、优先级 partial_priority 低于截句 / 抢跑）。转出来的给读局、像问句就预写开头。"""
        if not self.ktv_on(s):
            return
        k = self._kc()
        p = seg.pending()
        if p is None or p["silence_s"] >= float(self.c.get("early_pause_s", 0.3) or 0.3):
            return
        if p["voiced_s"] < float(k.get("partial_min_voiced_s", 0.8)):
            return
        if p["dur_s"] > float(k.get("partial_max_s", 6.0)):
            return                                   # 快到 8 秒强切了：不再渐进转写（越长越贵，截句马上就来）
        if getattr(self.ktv, "wearer_speaking", lambda: False)():
            return                                   # 主人在跟读：这半句是他自己，不转（对方插话 0.6 秒内就收住，之后照常）
        now = time.time()
        with s.early_lock:
            ps = s.partial
            if ps is None or ps["start_pos"] != p["start_pos"]:
                self._partial_drop_locked(s, "对方开始了新的一句")
                ps = {"start_pos": p["start_pos"], "t_last": 0.0, "busy": False, "cov_end": None, "n": 0}
                s.partial = ps
            if ps["busy"] or ps["cov_end"] == p["speech_end_pos"]:
                return
            # 间隔至少 partial_every_s，且不短于上一次转写耗时 × partial_gpu_ratio（机器忙、转得慢时自动放慢）
            due = now - ps["t_last"] >= max(float(k.get("partial_every_s", 1.0)), ps.get("last_ms", 0) / 1000.0 * float(k.get("partial_gpu_ratio", 1.0)))
            fresh = ps["cov_end"] is None or p["speech_end_pos"] - ps["cov_end"] >= int(0.4 * BPS)
            at_pause = p["silence_s"] >= float(k.get("partial_pause_s", 0.2)) and fresh
            if not (due or at_pause):
                return
            ps.update(busy=True, t_last=now, ev=threading.Event(), want_end=p["speech_end_pos"])
            ps["n"] += 1
        item = {"pcm": seg.pending_pcm(), "start_pos": p["start_pos"], "speech_end_pos": p["speech_end_pos"],
                "end_pos": p["end_pos"], "t_speech_end": ring.wall_at(p["speech_end_pos"]),
                "t_start": ring.wall_at(p["start_pos"]), "voiced_s": p["voiced_s"], "dur_s": p["dur_s"], "t_partial": now}
        if sync:
            item["owner_range"] = (sync[1] - (sync[0] - p["start_pos"]), sync[1] - (sync[0] - p["end_pos"]))
        s.stats["partial_fired"] += 1
        s.partial_q.put(item)

    def _partial_drop_locked(self, s, reason):
        ps = s.partial
        if ps is None:
            return
        h = ps.get("pre")
        if h is not None and self.prompter is not None and not h.settled():
            self.prompter.cancel_early(h, reason)
            s.stats["pre_cancelled"] += 1
        s.partial = None

    def _partial_loop(self, s):
        while not s.stop.is_set():
            try:
                item = s.partial_q.get(timeout=0.3)
            except queue.Empty:
                continue
            try:
                self._partial_one(s, item)
            except Exception as e:  # noqa: BLE001
                log.exception("渐进转写出错：%s", e)
                with s.early_lock:
                    ps = s.partial
                    if ps is not None and ps["start_pos"] == item["start_pos"]:
                        ps["busy"] = False
                        if ps.get("ev"):
                            ps["ev"].set()

    def _owner_slice(self, item):
        if not item.get("owner_range") or self.tap is None:
            return None, True
        oa, ob = item["owner_range"]
        ring = self.tap.rings["audio"]
        for _ in range(3):
            if ring.total >= ob:
                break
            time.sleep(0.1)
        if ring.total < ob - 3200:
            return None, False
        return ring.slice_total(oa, ob) or None, True

    def _partial_one(self, s, item):
        k = self._kc()
        ac_cfg = self.cfg.get("asr") or {}
        ac = int(ac_cfg.get("l0_audio_ctx", 0) or 0) or None
        tr = self.asr.transcribe_pcm(item["pcm"], audio_ctx=ac, prompt=ac_cfg.get("l0_prompt") or None,
                                     priority=float(k.get("partial_priority", 0.5)),
                                     no_fallback=bool(k.get("partial_no_fallback", True)))
        t_asr = time.time()
        segs, dropped, ghost = self._l0_clean(s, tr, au.seconds(item["pcm"]))
        s.stats["partial_asr"] += 1
        with s.early_lock:
            ps = s.partial
            mine = ps is not None and ps["start_pos"] == item["start_pos"]
            if mine:
                ps.update(busy=False, cov_end=item["speech_end_pos"], tr=tr, t_asr=t_asr, segs=segs, dropped=dropped,
                          ghost=ghost, ac=ac, last_ms=int((t_asr - item["t_partial"]) * 1000))
                ps["ev"].set()
        if not mine or not segs or not self.ktv_on(s):
            return
        owner, ok = self._owner_slice(item)
        if not ok:
            s.stats["partial_owner_lag"] += 1
            return
        segs2 = [dict(x) for x in segs]
        label_speakers(segs2, owner, 16000, self.cfg["owner"]["speech_rms_dbfs"], 0.0)
        rows = self._rows_of(s, segs2, item["t_start"], "partial", "partial", {})
        others = ("对方",) if owner is not None else ("对方", "?")
        cand = [r for r in rows if r["speaker"] in others]
        if not cand:
            return
        row = cand[-1]
        info = {"start_pos": item["start_pos"], "t_start": item["t_start"], "t_cov": item["t_speech_end"],
                "t_partial": item["t_partial"], "asr_ms": tr.get("asr_ms")}
        self.ktv.on_partial(s, row, info)
        if not k.get("pre_prompt", True) or not needs_answer(row["text"])[0]:
            return
        from .prompter import norm as _pnorm
        key = _pnorm(row["text"])
        with s.early_lock:
            ps = s.partial
            if ps is None or ps["start_pos"] != item["start_pos"] or ps.get("pre_key") == key:
                return
            old = ps.get("pre")
        if old is not None and not old.settled():
            self.prompter.cancel_early(old, "渐进转写变了")
            s.stats["pre_cancelled"] += 1
        timing = {"t_speech_end": item["t_speech_end"], "t_asr_done": t_asr, "asr_ms": tr.get("asr_ms"), "audio_ctx": ac,
                  "src": "partial", "asr_queue_ms": tr.get("queue_ms"), "asr_via": tr.get("via")}
        h = self.prompter.submit_early(s, row, timing, pre=True)
        if h is None:
            return
        s.stats["pre_prompt"] += 1
        with s.early_lock:
            ps = s.partial
            if ps is None or ps["start_pos"] != item["start_pos"]:
                self.prompter.cancel_early(h, "这半句已经截掉了")
                return
            ps.update(pre=h, pre_key=key, pre_row=row)
            paused = ps.get("paused")
        if paused:                                  # 对方已经停顿了：预写的开头直接上镜
            self.prompter.confirm_early(h, row, {"t_speech_end": paused})
            s.stats["pre_confirmed"] += 1

    # ------------------------------------------------------------ 抢跑转写 / 抢跑提词
    def _early_step(self, s, seg, ring, sync):
        """对方停顿到 early_pause_s（0.3 秒）还没到截句的 vad_pause_s（0.6 秒）：先把这半句整句转写（同一台 whisper、同样 512 窗），
        截句时没再出现人声就直接复用这份转写（不再转第二遍）；转出来像问句（needs_answer）就先调提词模型（Prompter.submit_early），
        截句确认前不上镜。停顿里对方又开口了 → 作废（还没轮到转写的不转，提词作废）。
        为什么不是「说话中每秒增量转写」：真录音 36 句实测，whisper 一句的耗时几乎只看窗（512 窗 p50 0.71 秒，跟句子长短关系不大），
        按句长缩窗 / 只转尾巴再拼接都会出乱码（和整句转写的相似度只有 0.23 / 0.26）。"""
        ep = float(self.c.get("early_pause_s", 0.3) or 0)
        p = seg.pending()
        with s.early_lock:
            e = s.early_cur
            if e is not None and (p is None or p["start_pos"] != e["start_pos"] or p["speech_end_pos"] != e["key"]):
                if p is not None and p["start_pos"] == e["start_pos"]:
                    self._early_cancel_locked(s, e, "对方接着说了")       # 同一半句里又出现了人声
                s.early_cur = None
            if ep <= 0 or p is None or s.early_cur is not None or not self.prompter_on(s):
                return
            if p["silence_s"] < ep or p["voiced_s"] < float(self.c.get("vad_utt_min_voiced_s", 0.4)):
                return
            if ep >= float(self.c.get("vad_pause_s", 0.6)):
                return
            now = time.time()
            e = {"start_pos": p["start_pos"], "key": p["speech_end_pos"], "t_early": now, "tr": None, "handle": None}
            s.early[p["start_pos"]] = e
            s.early_cur = e
        if self.ktv is not None and self.ktv.enabled():
            t_se = ring.wall_at(p["speech_end_pos"])
            with s.early_lock:
                ps = s.partial
                h = None
                if ps is not None and ps["start_pos"] == p["start_pos"]:
                    ps["paused"] = t_se
                    h = ps.get("pre")
            if h is not None and not h.settled():      # 说话中预写好的开头：对方一停 0.3 秒就上镜
                self.prompter.confirm_early(h, ps.get("pre_row") or {}, {"t_speech_end": t_se, "t_early": now})
                s.stats["pre_confirmed"] += 1
        item = {"kind": "early", "pcm": seg.pending_pcm(), "start_pos": p["start_pos"], "speech_end_pos": p["speech_end_pos"],
                "end_pos": p["end_pos"], "t_early": now, "t_speech_end": ring.wall_at(p["speech_end_pos"]),
                "t_start": ring.wall_at(p["start_pos"]), "voiced_s": p["voiced_s"], "dur_s": p["dur_s"]}
        if sync:       # 主人声道比全场声道晚到一点：转写完再切（标说话人时那段主人声音已经到了），不在这里切
            item["owner_range"] = (sync[1] - (sync[0] - p["start_pos"]), sync[1] - (sync[0] - p["end_pos"]))
        s.stats["early_fired"] += 1
        s.asr_q.put(item)

    def _early_cancel_locked(self, s, e, reason):
        if e.get("cancelled"):
            return
        e["cancelled"], e["cancel_reason"] = True, reason
        s.stats["early_cancelled"] += 1
        if e.get("tr") is not None:
            s.stats["early_asr_wasted"] += 1
        h = e.get("handle")
        if h is not None and self.prompter is not None:
            if self.prompter.cancel_early(h, reason):
                s.stats["early_prompt_cancelled"] += 1

    def _early_clear(self, s, reason):
        with s.early_lock:
            for e in list(s.early.values()):
                self._early_cancel_locked(s, e, reason)
            s.early.clear()
            s.early_cur = None

    def _l0_early(self, s, item):
        """抢跑那半句：整句转写（L0 那台、priority 0）→ 存起来等截句复用；像问句的「对方」话先交提词。"""
        with s.early_lock:
            e = s.early.get(item["start_pos"])
            if e is None or e.get("cancelled") or e["key"] != item["speech_end_pos"]:
                s.stats["early_asr_skipped"] += 1           # 还没轮到转写就作废了：不占 whisper
                return None
            ps = s.partial if (s.partial is not None and s.partial["start_pos"] == item["start_pos"]) else None
        got = None
        if ps is not None and (ps.get("cov_end") == item["speech_end_pos"] or
                               (ps.get("busy") and ps.get("want_end") == item["speech_end_pos"])):
            # KTV 渐进转写刚好已经转到（或正在转）这半句的结尾：直接用它，不再转一遍
            if ps.get("busy") and ps.get("ev") is not None:
                ps["ev"].wait(3.0)
            if ps.get("cov_end") == item["speech_end_pos"] and ps.get("tr") is not None:
                got = (ps["tr"], ps["t_asr"], ps.get("ac"), [dict(x) for x in ps["segs"]], ps["dropped"], ps["ghost"])
                s.stats["early_from_partial"] += 1
        if got is not None:
            tr, t_asr, ac, segs, dropped, ghost = got
        else:
            tr, t_asr, ac = self._l0_transcribe(item["pcm"])
            segs, dropped, ghost = self._l0_clean(s, tr, au.seconds(item["pcm"]))
        with s.early_lock:
            e.update(tr=tr, t_asr=t_asr, segs=segs, dropped=dropped, ghost=ghost, pcm_s=au.seconds(item["pcm"]), ac=ac)
            if e.get("cancelled"):
                s.stats["early_asr_wasted"] += 1
                return None
        if not self.prompter_on(s) or not self.c.get("early_prompt", True) or not segs:
            return None
        owner = None
        if item.get("owner_range") and self.tap is not None:
            oa, ob = item["owner_range"]
            ring = self.tap.rings["audio"]
            for _ in range(3):                  # 主人声道还没到齐：最多再等 0.3 秒，等不到就不抢跑提词（截句时照常判）
                if ring.total >= ob:
                    break
                time.sleep(0.1)
            if ring.total < ob - 3200:
                s.stats["early_owner_lag"] += 1
                return None
            owner = ring.slice_total(oa, ob) or None
        segs2 = [dict(x) for x in segs]
        label_speakers(segs2, owner, 16000, self.cfg["owner"]["speech_rms_dbfs"], 0.0)
        t0 = item.get("t_start") or (item["t_early"] - item["dur_s"])
        rows = self._rows_of(s, segs2, t0, "early", "early", {})
        others = ("对方",) if owner is not None else ("对方", "?")
        cand = [r for r in rows if r["speaker"] in others]
        if not cand:
            return None
        row = cand[-1]
        if ps is not None and ps.get("pre") is not None:
            from .prompter import norm as _pnorm
            if ps.get("pre_key") == _pnorm(row["text"]):          # 预写开头用的就是这句：不再调模型
                with s.early_lock:
                    e["handle"], e["early_row_text"] = ps["pre"], row["text"]
                s.stats["early_same_as_pre"] += 1
                return ps["pre"]
        if self.c.get("early_questions_only", True) and not needs_answer(row["text"])[0]:
            s.stats["early_not_question"] += 1
            return None
        timing = {"t_speech_end": item.get("t_speech_end"), "t_early": item["t_early"], "t_asr_done": t_asr,
                  "asr_ms": tr.get("asr_ms"), "audio_ctx": ac, "src": "vad", "asr_queue_ms": tr.get("queue_ms"),
                  "asr_via": tr.get("via"), "early_fired": True}
        h = self.prompter.submit_early(s, row, timing)
        if h is None:
            return None
        s.stats["early_prompt"] += 1
        with s.early_lock:
            e["handle"], e["early_row_text"] = h, row["text"]
            if e.get("cancelled"):
                self.prompter.cancel_early(h, e.get("cancel_reason") or "对方接着说了")
                s.stats["early_prompt_cancelled"] += 1
        return h

    def _owner_during_echo(self, s, st, muted, w0, w1, opcm):
        """眼镜放声音期间全场声道被屏蔽了，但主人声道照常：把这段主人声道攒起来，放完（或攒满 10 秒）后
        有人声就另转一遍认口令（「结束场景」「帮我看看」不会因为眼镜正在说话而丢）。"""
        buf = st.setdefault("own_echo", {"pcm": bytearray(), "t0": w0})
        on = muted(w0, w1)
        if on:
            if not buf["pcm"]:
                buf["t0"] = w0
            buf["pcm"] += opcm
        if buf["pcm"] and (not on or len(buf["pcm"]) >= 10 * BPS):
            pcm, t0 = bytes(buf["pcm"]), buf["t0"]
            buf["pcm"] = bytearray()
            if self.c.get("owner_asr", True) and \
                    au.voiced_seconds(pcm, self.cfg["owner"]["speech_rms_dbfs"]) >= self.c.get("owner_min_voiced_s", 0.4):
                s.stats["owner_asr_during_echo"] += 1
                s.owner_q.put((pcm, t0))

    def _asr_loop(self, s):
        while not s.stop.is_set():
            try:
                u = s.asr_q.get(timeout=0.3)
            except queue.Empty:
                continue
            try:
                if u.get("kind") == "early":
                    self._l0_early(s, u)
                else:
                    self._l0_utterance(s, u)
            except Exception as e:  # noqa: BLE001
                log.exception("L0 这一句转写出错：%s", e)
                s.stats["l0_errors"] += 1

    def _l0_transcribe(self, pcm):
        ac_cfg = self.cfg.get("asr") or {}
        ac = int(ac_cfg.get("l0_audio_ctx", 0) or 0) or None
        prompt = ac_cfg.get("l0_prompt") or None
        tr = self.asr.transcribe_pcm(pcm, audio_ctx=ac, prompt=prompt, priority=0)    # L0 插队：提词等着它
        return tr, time.time(), ac

    def _l0_clean(self, s, tr, dur_s):
        ac_cfg = self.cfg.get("asr") or {}
        drop = list(self.c.get("l0_drop_contains") or ())
        for p in (ac_cfg.get("l0_prompt"), ac_cfg.get("owner_prompt")):          # whisper 偶尔把引导文字照抄出来
            if p:
                drop.append(p.split("。")[0])
        segs, dropped = l0_filter(tr["segments"], drop, self.c.get("l0_drop_exact") or ())
        segs, ghost = l0_dedup(segs, dur_s)      # whisper 在句尾吐的同文字 0.1 秒尾巴段、出界段
        return segs, dropped, ghost

    def _rows_of(self, s, segs, t0, uid, cut, vinfo):
        rows = []
        for sg in segs:
            sp = sg.get("speaker", "?")
            if rows and rows[-1]["speaker"] == sp:
                r = rows[-1]
                a, b = r["text"], sg["text"]
                r["text"] = a + (" " if a[-1:].isascii() and a[-1:].isalnum() and b[:1].isascii() and b[:1].isalnum() else "") + b
                r["end"] = round(t0 + sg["end"], 2)
                if "owner_ratio" in sg:
                    r["owner_ratio"] = max(r.get("owner_ratio", 0), sg["owner_ratio"])
                    r["owner_dbfs"] = max(r.get("owner_dbfs") or -120, sg.get("owner_dbfs") or -120)
                continue
            r = {"t": round(t0 + sg["start"], 2), "speaker": sp, "text": sg["text"], "src": "vad", "at": iso_now(),
                 "end": round(t0 + sg["end"], 2), "scene": s.id, "utt": uid, "cut": cut, **vinfo}
            if "owner_ratio" in sg:
                r["owner_ratio"], r["owner_dbfs"] = sg["owner_ratio"], sg.get("owner_dbfs")
            rows.append(r)
        return rows

    def _l0_utterance(self, s, u):
        """一句话：whisper → 幻听过滤 → 定说话人（相邻同一人的段并成一行）→ transcript → 「对方」的立刻交提词 → 主人声道另转认口令。
        停顿 0.3 秒时抢跑转写过、之后没再出现人声的，直接复用那份转写（asr_reused），抢跑的提词在这里确认 / 作废。"""
        s.utt_n += 1
        uid = f"{s.id}-{s.utt_n}"
        with s.early_lock:
            e = s.early.pop(u["start_pos"], None)
            if s.early_cur is e:
                s.early_cur = None
            reuse = (e is not None and not e.get("cancelled") and e["key"] == u["speech_end_pos"] and e.get("tr") is not None
                     and self.c.get("early_reuse_asr", True))
            if e is not None and not reuse:
                self._early_cancel_locked(s, e, "截下的句子和抢跑那半句对不上" if not e.get("cancelled") else
                                          e.get("cancel_reason") or "对方接着说了")
            if s.partial is not None and s.partial["start_pos"] == u["start_pos"]:
                pre = s.partial.get("pre")
                if pre is not None and (e is None or e.get("handle") is not pre):
                    self._partial_drop_locked(s, "截句了")
                else:
                    s.partial = None
        if reuse:
            tr, t_asr, ac = e["tr"], e["t_asr"], e.get("ac")
            segs, dropped, ghost = [dict(x) for x in e["segs"]], e["dropped"], e["ghost"]
            s.stats["early_reused"] += 1
        else:
            tr, t_asr, ac = self._l0_transcribe(u["pcm"])
            segs, dropped, ghost = self._l0_clean(s, tr, au.seconds(u["pcm"]))
        s.stats["l0_utts"] += 1
        s.stats["l0_dropped"] += len(dropped) + len(tr.get("dropped") or [])
        if ghost:
            s.stats["l0_ghost"] += len(ghost)
            log.info("L0 句 %s 丢鬼段：%s", uid, " | ".join(f"{g['drop']} {g['start']}-{g['end']} {g.get('text', '')[:12]}"
                                                         for g in ghost))
        owner = u.get("owner_pcm") or None
        s.owner_known = owner is not None
        thr = self.cfg["owner"]["speech_rms_dbfs"]
        label_speakers(segs, owner, 16000, thr, 0.0)
        t0 = u.get("t_start") or (u["t_cut"] - u["dur_s"])
        # 调参看得见：这句是怎么截出来的——人声检测方式、门槛 / 底噪、人声秒数、整句秒数、Silero 概率摘要
        vinfo = {("vad" if k == "engine" else k): u[k] for k in ("engine", "thr_dbfs", "floor_dbfs", "voiced_s", "dur_s",
                                                                  "vad_mean", "vad_pause") if u.get(k) is not None}
        if reuse:
            vinfo["asr_reused"] = True
        rows = self._rows_of(s, segs, t0, uid, u["reason"], vinfo)
        log.debug("L0 句 %s：%.1f 秒（人声 %.1f，%s 截，回声屏蔽 %.1f 秒）转写 %s ms%s → %d 行", uid, u["dur_s"], u["voiced_s"],
                  u["reason"], u.get("muted_s", 0), tr.get("asr_ms"), "（复用抢跑）" if reuse else "", len(rows))
        if not rows:
            s.stats["l0_empty"] += 1
            if e is not None and e.get("handle") is not None and self.prompter is not None:
                self.prompter.cancel_early(e["handle"], "截句后没有转写")
            return []
        with s.lock:
            s.rows.extend(rows)
        for row in rows:
            self.store.append("transcript.jsonl", row)
        s.stats["l0_rows"] += len(rows)
        log.info("L0 +%d 句%s：%s", len(rows), "（复用抢跑转写）" if reuse else "",
                 " | ".join(f"{r['speaker']}：{r['text'][:20]}" for r in rows)[:160])
        timing = {"t_speech_end": u.get("t_speech_end"), "t_cut": u["t_cut"], "t_asr_done": t_asr, "cut_reason": u["reason"],
                  "utt_dur_s": u["dur_s"], "voiced_s": u["voiced_s"], "asr_ms": tr.get("asr_ms"), "audio_ctx": ac, "src": "vad",
                  "asr_queue_ms": tr.get("queue_ms"), "asr_via": tr.get("via"),
                  "vad": u.get("engine"), "thr_dbfs": u.get("thr_dbfs"), "floor_dbfs": u.get("floor_dbfs")}
        if e is not None:
            timing.update(t_early=e.get("t_early"), early_fired=True, asr_reused=bool(reuse))
        self._prompt_rows(s, rows, timing, early=e if reuse else None)
        if self.deep is not None and self.prompter_on(s):
            self.deep.on_rows(s, rows, owner_known=s.owner_known)     # 对方说完一句 → 慢脑想一次（新的作废旧的）
        if self.ktv is not None and self.ktv.enabled():
            for r in rows:
                if r["speaker"] == "对方":
                    self.ktv.on_other_utt(r)
        self._voice_events(s, rows)
        self._scene_commands(s, rows, [])
        if owner and self.c.get("owner_asr", True) and au.voiced_seconds(owner, thr) >= self.c.get("owner_min_voiced_s", 0.4):
            s.owner_q.put((owner, t0, {"uid": uid, "l0_text": " ".join(r["text"] for r in rows)}))   # 主人声道另转（认口令）放单独线程，不挡下一句和提词
        if not s.stop.is_set():
            s.sentinel_wake.set()
        return rows

    def _owner_loop(self, s):
        while not s.stop.is_set():
            try:
                item = s.owner_q.get(timeout=0.3)
            except queue.Empty:
                continue
            try:
                self._owner_asr(s, *item)
            except Exception as e:  # noqa: BLE001
                log.exception("主人声道转写出错：%s", e)

    def _owner_asr(self, s, owner, t0, info=None):
        """主人声道这一句另转一遍（asr.owner_audio_ctx 窗 + asr.owner_prompt；有第二台 whisper-server 就走第二台，否则排在 L0 后面），
        只用来认口令和指令词。
        真机出过的错：引导文字里带着「结束场景。」，whisper 在主人说一句不相干的话时照抄出「结束场景。」
        把场景关了。所以转出来带口令 / 指令词的段必须过 _verify_owner_cmd（主人声道真有人声、字数和时长对得上、
        另一份转写里也有同一个口令）才算数；过不了的整段不进 owner_utts（哨兵也看不到），打一行 INFO 说清为什么拒。
        info = {"uid", "l0_text"}：同一句全场声道的 L0 转写（佐证用）；眼镜放声音期间攒的那段没有。"""
        ac_cfg = self.cfg.get("asr") or {}
        ac = int(ac_cfg.get("owner_audio_ctx", 0) or 0) or None
        if ac and au.seconds(owner) > ac / 50.0 - 0.3:
            ac = None                   # 窗装不下（眼镜放声音期间攒的长段）：用默认 30 秒窗
        prompt = ac_cfg.get("owner_prompt") or None
        asr = self.asr_owner or self.asr
        tro = asr.transcribe_pcm(owner, audio_ctx=ac, prompt=prompt, priority=2)      # 排在 L0 后面
        pre = (prompt or "").split("。")[0]
        s.stats["owner_asr"] += 1
        utts, retrans = [], {}
        for x in tro["segments"]:
            if not x.get("text") or (pre and pre in x["text"]):
                continue
            u = {"t": round(t0 + x["start"], 2), "text": x["text"]}
            hits = self._owner_cmd_hits(x["text"])
            if hits and self.c.get("owner_cmd_verify", True):
                ok, why = self._verify_owner_cmd(s, owner, x, hits, info, retrans)
                if not ok:
                    s.stats["owner_cmd_rejected"] += 1
                    self._dec(s, {"type": "scene_command_rejected", "text": x["text"], "src": "owner_asr",
                                  "hits": [h["label"] for h in hits], **why})
                    log.info("主人声道口令「%s」不执行：%s", x["text"], why["reason"])
                    continue
                u["verified"] = why.get("via")
                s.stats["owner_cmd_verified"] += 1
                log.info("主人声道口令「%s」核实通过（%s）", x["text"], why["reason"])
            utts.append(u)
        log.debug("主人声道转写：%s", " | ".join(x["text"] for x in utts) or "（空）")
        if utts:
            with s.lock:
                s.owner_utts.extend(utts)
            self._scene_commands(s, [], utts, fuzzy=True)
            if not s.stop.is_set():
                s.sentinel_wake.set()
        return utts

    def _cmd_match(self, text, src="owner_asr", fuzzy=False):
        """一段话 → 场景口令（match_scene_command 的结果）或 None：整句看一遍，再按标点拆开逐句看
        （whisper 常把两句并成一段：「周三之前可以，结束场景」）。fuzzy=True 时认拼音近似（主人声道另转、过了核实才用）。"""
        exact = self.c.get("end_exact") if src != "?" else ()      # 分不清是谁说的：只认完整口令，不认单说「结束」
        fz = float(self.c.get("owner_cmd_fuzzy", 0.75)) if fuzzy else 0.0
        for piece in [text] + [x for x in _CLAUSE_RE.split(text) if x.strip()]:
            m = match_scene_command(piece, self.c.get("kind_words"), self.c.get("end_words"), exact,
                                    int(self.c.get("end_prefix_max_chars", 5)), fz)
            if m:
                return m
        return None

    def _owner_cmd_hits(self, text):
        """主人声道这段里的口令：场景口令（含拼音近似）+ 哨兵指令词（帮我看看等，字面）。"""
        hits = []
        m = self._cmd_match(text, fuzzy=True)
        if m:
            hits.append(dict(m, label=f"{m['cmd']}:{m['kind'] or ''}（{m['how']} {m['word']} {m['sim']}）"))
        w = find_command(text, self.sc.get("command_words") or ())
        if w:
            hits.append({"cmd": "word", "kind": w, "how": "exact", "word": w, "sim": 1.0, "label": f"指令词:{w}"})
        return hits

    def _verify_owner_cmd(self, s, owner, seg, hits, info, retrans):
        """主人声道转出来的口令要有佐证才执行 → (ok, 详情 dict，含 reason)。
        ① 人声能量：这段（前后各放 0.15 秒）主人声道高于 owner.speech_rms_dbfs 的帧累计 ≥ owner_cmd_min_voiced_s；
        ② 字数和时长对得上：汉字数 ÷ 人声秒数落在 owner_cmd_cps 区间（凭空吐的口令常常盖在一大段别的话上，或几乎没声）；
        ③ 另一份转写里也有同一个口令（拼音相似度 ≥ owner_cmd_corroborate）：先看同一句全场声道的 L0 转写，没有再把这段
           主人声道用不带口令词的引导文字（asr.l0_prompt、默认窗）重转一遍。三条都过才算。"""
        thr = float(self.cfg["owner"]["speech_rms_dbfs"])
        olen = au.seconds(owner)
        a, b = max(0.0, float(seg["start"]) - 0.15), min(olen, float(seg["end"]) + 0.15)
        if b - a < 0.3:
            a, b = max(0.0, min(a, olen - 0.3)), min(olen, max(b, a + 0.3))
        voiced = au.voiced_seconds(au.slice_seconds(owner, a, b), thr)
        # whisper 带口令引导时常把同一句吐两遍（e2e 实测「开始会议模式。开始会议模式。」）：重复的分句只算一次
        uniq = list(dict.fromkeys(x.strip() for x in _CLAUSE_RE.split(seg["text"] or "") if x.strip()))
        n = max(1, pinyin.han_len("".join(uniq)))
        cps = n / max(voiced, 0.1)
        lo_cps, hi_cps = (self.c.get("owner_cmd_cps") or [1.2, 15.0])[:2]
        d = {"voiced_s": round(voiced, 2), "chars": n, "cps": round(cps, 1), "span": [round(a, 2), round(b, 2)]}
        bad = []
        if voiced < float(self.c.get("owner_cmd_min_voiced_s", 0.3)):
            bad.append(f"主人声道这段几乎没人声（{voiced:.1f} 秒）")
        elif not (float(lo_cps) <= cps <= float(hi_cps)):
            bad.append(f"字数和时长对不上（{n} 字 / 人声 {voiced:.1f} 秒）")
        if bad:
            return False, dict(d, reason="；".join(bad))
        need = float(self.c.get("owner_cmd_corroborate", 0.7))
        kw, ew = self.c.get("kind_words"), self.c.get("end_words")
        words = [h["kind"] for h in hits if h["cmd"] == "word"]

        def corroborated(text):
            best = 0.0
            for h in hits:
                ok, sim = command_in(text, h["cmd"], h["kind"], kw, ew, words if h["cmd"] == "word" else (), need)
                best = max(best, sim)
                if not ok:
                    return False, best
            return True, best

        l0 = (info or {}).get("l0_text")
        if l0:
            ok, sim = corroborated(l0)
            d["l0_text"], d["l0_sim"] = l0[:80], sim
            if ok:
                return True, dict(d, via="L0", reason=f"全场声道同一句也有（{l0[:20]}，相似度 {sim}）")
        if "text" not in retrans:
            ac_cfg = self.cfg.get("asr") or {}
            p2 = ac_cfg.get("l0_prompt") or None
            tr2 = (self.asr_owner or self.asr).transcribe_pcm(owner, prompt=p2, priority=2)
            pre2 = (p2 or "").split("。")[0]
            retrans["text"] = " ".join(x["text"] for x in tr2["segments"] if x.get("text") and not (pre2 and pre2 in x["text"]))
            s.stats["owner_cmd_retranscribe"] += 1
        ok, sim = corroborated(retrans["text"])
        d["retrans_text"], d["retrans_sim"] = retrans["text"][:80], sim
        if ok:
            return True, dict(d, via="重转", reason=f"不带口令引导重转也有（{retrans['text'][:20]}，相似度 {sim}）")
        why = f"全场声道是「{l0[:20]}」" if l0 else "全场声道这段被回声屏蔽了"
        return False, dict(d, reason=f"没有佐证：{why}，不带口令引导重转是「{retrans['text'][:20]}」")

    def _prompt_rows(self, s, rows, timing, early=None):
        """这一句里「对方」（分不清主人声道时含「?」）说的最后一行交给提词。抢跑过提词的：同一句话就确认（不再调模型），
        转写 / 说话人对不上就作废抢跑那次、照常交。"""
        h = (early or {}).get("handle")
        if not self.prompter_on(s):
            if h is not None:
                self.prompter.cancel_early(h, "提词已停")
            return
        others = ("对方",) if s.owner_known else ("对方", "?")
        cand = [r for r in rows if r["speaker"] in others]
        if h is not None:
            from .prompter import norm as _pnorm
            if cand and _pnorm(cand[-1]["text"]) == h.key and self.prompter.confirm_early(h, cand[-1], timing):
                s.stats["early_confirmed"] += 1
                return
            if self.prompter.cancel_early(h, "截句后转写 / 说话人和抢跑那次不一样"):
                s.stats["early_prompt_cancelled"] += 1
        if cand:
            self.prompter.submit(s, cand[-1], timing)

    def _mute_pcm(self, pcm, t_start):
        """切块模式的回声屏蔽：落在「眼镜正在放声音」窗里的 100ms 帧清零。"""
        if self.echo is None or not self.c.get("echo_guard", True) or not pcm:
            return pcm, 0.0
        fb = 3200
        out, muted = bytearray(pcm), 0
        for i in range(0, len(pcm) - len(pcm) % 2, fb):
            t = t_start + i / BPS
            if self.echo.muted(t, t + 0.1):
                j = min(len(pcm), i + fb)
                out[i:j] = bytes(j - i)
                muted += 1
        return bytes(out), muted * 0.1

    def _l0_step(self, s, st, gate):
        t_end = time.time()
        new, src = self._next_chunk(st)
        new, muted_s = self._mute_pcm(new, t_end - au.seconds(new))
        if muted_s:
            s.stats["l0_echo_muted_s"] += muted_s
        carry = st.get("carry") or b""
        if au.seconds(new) < 0.3 and not carry:
            return []
        s.stats["l0_chunks"] += 1
        voiced, ginfo = gate.check(new) if new else (False, {})
        if not voiced and not carry:
            s.stats["l0_silent"] += 1
            log.debug("L0 静音块跳过 %s", ginfo)
            return []
        pcm = carry + new
        win = au.seconds(pcm)
        owner = self._owner_for(win, src)
        s.owner_known = owner is not None
        tr = self.asr.transcribe_pcm(pcm)
        s.stats["l0_transcribed"] += 1
        segs, dropped = l0_filter(tr["segments"], self.c.get("l0_drop_contains") or (), self.c.get("l0_drop_exact") or ())
        s.stats["l0_dropped"] += len(dropped) + len(tr.get("dropped") or [])
        thr = self.cfg["owner"]["speech_rms_dbfs"]
        off = win - au.seconds(owner) if owner else 0.0
        label_speakers(segs, owner, 16000, thr, off)
        # 块尾还有人声（最后 0.4 秒有帧过门槛）= 句子可能被切断 → 最后一句先不发，音频（带 0.2 秒前导）留给下一块
        tail_lv = au.frame_levels(pcm[-int(0.4 * 16000) * 2:]) if voiced else []
        tail_voiced = bool(tail_lv) and max(tail_lv) >= ginfo.get("thr_dbfs", -60.0)
        if tail_voiced:
            emit, carry_from = split_tail(segs, win, self.c.get("tail_hold_s", 0.8), self.c.get("carry_max_s", 6.0))
        else:
            emit, carry_from = segs, None
        t0 = t_end - win

        def mkrow(sg):
            r = {"t": round(t0 + sg["start"], 2), "speaker": sg.get("speaker", "?"), "text": sg["text"], "src": src,
                 "at": iso_now(), "end": round(t0 + sg["end"], 2), "scene": s.id}
            if "owner_ratio" in sg:
                r["owner_ratio"], r["owner_dbfs"] = sg["owner_ratio"], sg.get("owner_dbfs")
            return r

        rows = []
        held = st.pop("held", None)
        if held is not None and not any(sg["start"] < au.seconds(carry) - 0.2 for sg in segs):
            # whisper 常把块开头那句短话吞掉：这一遍没有任何一句落在留下来的那段音频里，就把上一遍听到的那句照发
            rows.append(dict(held, at=iso_now()))
            s.stats["l0_held_restored"] += 1
        rows += [mkrow(sg) for sg in emit]
        if carry_from is not None:
            pre = max(0.0, carry_from - 0.2)
            st["carry"] = pcm[int(pre * 16000) * 2:]
            st["held"] = mkrow(segs[-1])
        else:
            st["carry"] = b""
        log.debug("L0 块 %.1f 秒（留尾 %.1f + 新 %.1f）%s 块尾%s人声 → %d 句，发 %d，留 %.1f 秒到下一块", win,
                  au.seconds(carry), au.seconds(new), ginfo, "有" if tail_voiced else "无", len(segs), len(rows),
                  au.seconds(st["carry"]))
        utts = []
        if owner and self.c.get("owner_asr", True) and au.voiced_seconds(owner, thr) >= self.c.get("owner_min_voiced_s", 0.4):
            tro = self.asr.transcribe_pcm(owner)
            ot0 = t_end - au.seconds(owner)
            utts = [{"t": round(ot0 + x["start"], 2), "text": x["text"]} for x in tro["segments"] if x.get("text")]
            s.stats["owner_asr"] += 1
            log.debug("主人声道转写：%s", " | ".join(u["text"] for u in utts) or "（空）")
        with s.lock:
            s.rows.extend(rows)
            s.owner_utts.extend(utts)
        for row in rows:
            self.store.append("transcript.jsonl", row)
        if rows:
            s.stats["l0_rows"] += len(rows)
            log.info("L0 +%d 句：%s", len(rows), " | ".join(f"{r['speaker']}：{r['text'][:20]}" for r in rows)[:160])
        if rows:
            self._prompt_rows(s, rows, {"t_speech_end": rows[-1].get("end"), "t_cut": t_end, "t_asr_done": time.time(),
                                        "src": "chunk", "asr_ms": tr.get("asr_ms")})
        self._voice_events(s, rows)
        self._scene_commands(s, rows, utts)
        if (rows or utts) and not s.stop.is_set():
            s.sentinel_wake.set()
        return rows

    def _voice_events(self, s, rows):
        """有人在安静 quiet_gap_s 秒后开口 → 提前拍一张（近似「新的人开口」：没有声纹，只看对方声音从无到有）。"""
        gap = float(self.c.get("quiet_gap_s", 20))
        for r in rows:
            if r["speaker"] == "我":
                continue
            if s.last_other_t is None or r["t"] - s.last_other_t >= gap:
                self._photo_event(s, "voice_new", {"text": r["text"][:40]})
            s.last_other_t = r.get("end", r["t"])

    def _scene_commands(self, s, rows, utts, fuzzy=False):
        """rows（L0 里「我」/ 分不清时「?」的行）和 utts（主人声道另转的段）里的场景口令 → 切种类 / 关场景。
        fuzzy=True（只有主人声道另转、已过 _verify_owner_cmd 的段）才认拼音近似；L0 行只认字面口令。"""
        cands = [(u["t"], u["text"], "owner_asr") for u in utts]
        cands += [(r["t"], r["text"], "我") for r in rows if r["speaker"] == "我"]
        if not s.owner_known:
            cands += [(r["t"], r["text"], "?") for r in rows if r["speaker"] == "?"]
        for t, text, src in cands:
            m = self._cmd_match(text, src, fuzzy=fuzzy and src == "owner_asr")
            if not m:
                continue
            cmd = (m["cmd"], m["kind"])
            key = f"{cmd[0]}:{cmd[1]}"
            if time.time() - s.scene_cmd_seen.get(key, -1e9) < 15:
                continue
            s.scene_cmd_seen[key] = time.time()
            self._dec(s, {"type": "scene_command", "command": cmd[0], "kind": cmd[1], "text": text, "src": src,
                          "how": m["how"], "word": m["word"], "sim": m["sim"]})
            if cmd[0] == "kind":
                self.set_kind(cmd[1], why=f"口头「{text[:20]}」")
            else:
                log.info("口头「%s」→ 关场景（%s %s）", text, m["how"], m["word"])
                threading.Thread(target=self.stop, args=(f"口头「{text[:20]}」",), name="scene", daemon=True).start()
                return

    # ------------------------------------------------------------ L1 哨兵
    def _sentinel_loop(self, s):
        rules = SentinelRules(self.cfg)
        interval = float(self.sc.get("interval_s", 25))
        nxt = time.time() + interval
        while not s.stop.is_set():
            woke = s.sentinel_wake.wait(max(0.05, nxt - time.time()))
            if s.stop.is_set():
                break
            try:
                if woke:
                    s.sentinel_wake.clear()
                    self._sentinel_eval(s, rules, "event")
                if time.time() >= nxt:
                    nxt = time.time() + interval
                    self._sentinel_eval(s, rules, "tick")
            except Exception as e:  # noqa: BLE001
                log.exception("哨兵出错：%s", e)

    def _sentinel_eval(self, s, rules, why):
        now = time.time()
        with s.lock:
            new_rows = s.rows[s.sent_idx:]
            s.sent_idx = len(s.rows)
            new_utts = s.owner_utts[s.utt_idx:]
            s.utt_idx = len(s.owner_utts)
            window = [r for r in s.rows if r.get("end", r["t"]) >= now - float(self.sc.get("window_s", 90))]
        hits = rules.screen(window, new_rows, new_utts, owner_known=s.owner_known)
        kept = []
        for h in hits:
            if h["rule"].startswith("command"):
                if now - s.cmd_seen.get(h["word"], -1e9) < 15:
                    continue
                s.cmd_seen[h["word"]] = now
            kept.append(h)
        hits = kept
        if why == "event" and not hits:
            return None
        if s.paused_wear:
            return None                            # 摘下眼镜暂停中：L0 都停了，哨兵也不判
        s.stats["sentinel_evals"] += 1
        dec = {"type": "sentinel", "why": why, "kind": s.kind, "new_rows": len(new_rows), "hits": hits}
        cmds = [h for h in hits if h["rule"] == "command"]
        if cmds:
            h = cmds[-1]
            dec.update(decision="intervene", via="rule", reason=f"主人说了指令词「{h['word']}」")
            self._log_sentinel(s, dec)
            self._intervene(s, {"kind": "voice_command", "command": h["text"], "word": h["word"],
                                "reason": dec["reason"]})
            return dec
        if not hits:
            dec.update(decision="silent", via="rule", reason="规则无命中")
            return self._log_sentinel(s, dec)
        if self.prompter_on(s):
            dec.update(decision="silent", via="prompter", reason="提词开着：对方的话逐句交给提词，哨兵只管主人指令词")
            return self._log_sentinel(s, dec)
        if self.local_only(s):
            dec.update(decision="silent", via="rule", reason="会议模式只走规则：只记录，不调外部模型")
            return self._log_sentinel(s, dec)
        if self.budget is not None and not self.budget.gemini_ok():
            dec.update(decision="silent", via="budget", reason="每小时花费到上限，哨兵暂停")
            self._budget_pause(s, "gemini")
            return self._log_sentinel(s, dec)
        if now < s.cooldown_until:
            dec.update(decision="silent", via="cooldown", reason=f"冷却中（还剩 {s.cooldown_until - now:.0f} 秒）")
            return self._log_sentinel(s, dec)
        if self.quick is not None and self.quick.busy.locked():
            dec.update(decision="silent", via="busy", reason="快反正在跑")
            return self._log_sentinel(s, dec)
        if self.judge is None:
            dec.update(decision="silent", via="rule", reason="没有快模型，只记录规则命中")
            return self._log_sentinel(s, dec)
        directive = self.quick.directive if self.quick is not None else None
        recent = list(self.quick.recent) if self.quick is not None else []
        text = self.judge.build_input(window or new_rows, hits, now, s.kind, directive, recent)
        try:
            j = self.judge.judge(text)
        except GeminiError as e:
            dec.update(decision="silent", via="llm_error", reason="快模型调用失败", error=str(e)[:300])
            return self._log_sentinel(s, dec)
        cost = self.price_fn(j["usage"]) if self.price_fn else 0.0
        if self.budget is not None:
            self.budget.add_usd(cost, "sentinel")
        dec.update(decision="intervene" if j["intervene"] else "silent", via="llm", reason=j["reason"], focus=j["focus"],
                   llm={"model": j["model"], "ms": j["ms"], "usage": j["usage"], "cost_usd": cost, "raw": j["raw"]})
        if j["intervene"] and time.time() < s.cooldown_until:      # 判的这一两秒里主人按了镜腿
            dec.update(decision="silent", via="cooldown", reason="模型说介入，但刚有一次快反，冷却中")
        self._log_sentinel(s, dec)
        if dec["decision"] == "intervene":
            s.cooldown_until = time.time() + float(self.sc.get("cooldown_s", 45))
            self._intervene(s, {"kind": "sentinel", "reason": j["reason"], "focus": j["focus"],
                                "rules": [fmt_hit(h) for h in hits]})
        return dec

    def _log_sentinel(self, s, dec):
        dec = self._dec(s, dec)
        s.recent_decisions.append({"time": time.strftime("%H:%M:%S"), "decision": dec["decision"],
                                   "reason": dec.get("reason", ""), "hits": [fmt_hit(h) for h in dec.get("hits", [])]})
        lvl = log.info if dec["decision"] == "intervene" or dec.get("hits") else log.debug
        lvl("哨兵（%s）：%s —— %s%s", dec["why"], "介入" if dec["decision"] == "intervene" else "不介入", dec.get("reason"),
            f"（命中：{'；'.join(fmt_hit(h) for h in dec['hits'])}）" if dec.get("hits") else "")
        return dec

    def _intervene(self, s, trigger):
        if trigger.get("kind") == "sentinel" and self.ktv is not None and self.ktv.enabled() and self.ktv.busy():
            s.stats["sentinel_held_ktv"] += 1          # 跟读滚动提词进行中：哨兵自己要插的快反不打断（主人按镜腿 / 口头指令照常）
            self._dec(s, {"type": "sentinel_held", "why": "ktv", "reason": trigger.get("reason")})
            return
        s.stats["interventions"] += 1
        if trigger.get("kind") == "voice_command":
            self._photo_event(s, "command", {"text": trigger.get("command", "")[:40]})
        if self.on_intervene:
            self.on_intervene(trigger)

    def _budget_pause(self, s, what):
        if s.paused.get(what):
            return
        s.paused[what] = True
        self._dec(s, {"type": "budget", "action": "paused", "what": what, **(self.budget.snapshot() if self.budget else {})})
        log.warning("额度到上限（%s），%s暂停；按镜腿照常响应", what, "提词和哨兵" if what == "gemini" else "慢思考定时轮")
        if what == "gemini":
            self._announce("花费到上限，提词和哨兵暂停", "花费到上限，提词先停")
        else:
            self._announce("慢思考到上限，定时轮停", "慢思考到上限，定时轮先停")

    def _budget_resume(self, s):
        if not self.budget:
            return
        for what, ok in (("gemini", self.budget.gemini_ok), ("codex", self.budget.codex_ok)):
            if s.paused.get(what) and ok():
                s.paused[what] = False
                self._dec(s, {"type": "budget", "action": "resumed", "what": what, **self.budget.snapshot()})
                log.info("额度恢复（%s）", what)

    # ------------------------------------------------------------ 拍照
    def _photo_event(self, s, reason, info=None):
        if self.camera is None or s.stop.is_set():
            return
        with s.lock:
            s.photo_events.append((reason, info))
        s.photo_wake.set()

    def _photo_loop(self, s):
        first = True
        min_gap = float(self.c.get("photo_min_gap_s", 5))
        floor = float(self.c.get("photo_silent_floor_s", 60))
        while not s.stop.is_set():
            pol = s.policy
            last_t = max(s.last_capture_t, (self.camera.last or {}).get("t", 0.0))
            if s.paused_wear:
                due = None                        # 摘下眼镜：不拍，等恢复时被叫醒
            elif first:
                due = time.time() + float(self.c.get("photo_first_delay_s", 1.0))
            elif pol["mode"] == "silent":
                due = last_t + floor if floor > 0 else None     # 慢思考说静默：只保底一张
            else:
                due = last_t + pol["interval_s"]
            wait = 3600.0 if due is None else max(0.0, due - time.time())
            woke = s.photo_wake.wait(wait)
            if s.stop.is_set():
                break
            reason, info = None, None
            if woke:
                s.photo_wake.clear()
                with s.lock:
                    evs, s.photo_events = s.photo_events, []
                if s.paused_wear:
                    continue
                evs = [e for e in evs if e[0] not in ("policy", "resume")]
                if not evs:
                    continue                      # 策略变了 / 恢复了：重算下一张的时间
                if s.policy["mode"] == "silent":
                    keep = [e for e in evs if e[0] in ("head_turn", "command")]   # 静默时只认转头和主人口令
                    if not keep:
                        s.stats["photo_skip_silent"] += 1
                        log.debug("拍照策略是静默，%s 不拍", evs[-1][0])
                        continue
                    evs = keep
                reason, info = evs[-1]
                if time.time() - max(s.last_capture_t, (self.camera.last or {}).get("t", 0.0)) < min_gap:
                    s.stats["photo_skip_gap"] += 1
                    continue
            else:
                if due is None or time.time() < due - 0.05 or s.paused_wear:
                    continue
                reason = "first" if first else ("floor" if pol["mode"] == "silent" else "interval")
            first = False
            self._capture(s, reason, info)

    def _head_still(self, s):
        """→ (估计头已经静止多少毫秒, 依据)；拿不到（旧眼镜 / 没 IMU / 手机不通）→ (None, 原因)。
        眼镜心跳里的 head.still_ms = 角速度上次 ≥ 8°/s 到心跳那一刻的毫秒数；心跳约 5 秒一次，转头 ≥ 25° 会立即补发一次。
        所以估计 = still_ms + 心跳年龄 hb_age_ms（中间那几秒的小晃动看不到）。没有 still_ms 的旧眼镜
        退回「最近多久没转头」= last_turn_age_ms + hb_age_ms。"""
        try:
            st = self.phone.request("GET", "/status", {"lite": 1}, timeout=1.5).json()
        except (PhoneError, ValueError):
            return None, "status_fail"
        gd = st.get("glass_dev") if isinstance(st, dict) else None
        head = gd.get("head") if isinstance(gd, dict) else None
        if not isinstance(head, dict) or head.get("imu") == "none":
            return None, "no_head"
        hb = gd.get("hb_age_ms")
        hb = int(hb) if isinstance(hb, (int, float)) and hb >= 0 else 0
        sm = head.get("still_ms")
        if isinstance(sm, (int, float)) and sm >= 0:
            return int(sm) + hb, "still_ms"
        ta = head.get("last_turn_age_ms")
        if isinstance(ta, (int, float)) and ta >= 0:
            return int(ta) + hb, "turn_age"
        return None, "no_still"

    def _wait_head_still(self, s, max_wait=None):
        """快门前等头稳 head_still_s 秒，最多等 head_still_max_wait_s 秒（等不到照拍）。→ 记录用的 dict。"""
        need = float(self.c.get("head_still_s", 0.5)) * 1000
        max_wait = float(self.c.get("head_still_max_wait_s", 2.0)) if max_wait is None else max_wait
        if need <= 0 or max_wait <= 0 or s.head_state == "none":
            return None
        t0 = time.time()
        polls = 0
        while True:
            still, via = self._head_still(s)
            polls += 1
            if still is None:
                return {"via": via, "waited_ms": int((time.time() - t0) * 1000)}
            if still >= need:
                return {"via": via, "still_ms": still, "waited_ms": int((time.time() - t0) * 1000), "ok": True}
            left = max_wait - (time.time() - t0)
            if left <= 0 or s.stop.is_set():
                s.stats["photo_head_timeout"] += 1
                return {"via": via, "still_ms": still, "waited_ms": int((time.time() - t0) * 1000), "ok": False,
                        "polls": polls}
            s.stop.wait(min(left, max(0.15, (need - still) / 1000.0), 0.4))

    def _capture(self, s, reason, info=None):
        pol = s.policy
        rec = {"type": "photo", "reason": reason, "info": info,
               "policy": "silent" if pol["mode"] == "silent" else f"{pol['interval_s']:.0f}s"}
        hw = self._wait_head_still(s)
        if hw:
            rec["head_wait"] = hw
        if s.stop.is_set() or s.paused_wear:
            return None
        check = bool(self.c.get("blur_check", True))
        try:
            shot = self.camera.take(reason, check_sharp=check)
        except CameraSkip as e:
            # 眼镜相机开不了（灭屏 / 没权限 / 摘下），按 glass_bg_photo 这张不退回系统拍照：跳过，不算失败
            s.last_capture_t = time.time()
            s.stats["photo_skip_cam"] += 1
            rec.update(ok=False, skipped=str(e)[:200])
            self._dec(s, rec)
            key = "cam_skip:" + str(e)[:24]
            (log.info if key not in s.notes_once else log.debug)("场景拍照（%s）跳过：%s", reason, e)
            s.notes_once.add(key)
            return None
        except PhoneError as e:
            s.last_capture_t = time.time()
            s.stats["photo_fail"] += 1
            rec.update(ok=False, error=str(e)[:200], camera=self.camera.snapshot())
            self._dec(s, rec)
            log.warning("场景拍照失败（%s）：%s", reason, e)
            return None
        if shot.get("src"):
            rec.update({k: shot.get(k) for k in ("src", "w", "h", "q", "glass_state", "fallback", "glass_fallback", "phone_ms")
                        if shot.get(k) is not None})
        if shot.get("unchanged"):
            # 眼镜帧后端：定时拍照前小图和上次拍高清时的一样 → 不拍高清（省蓝牙），这张小图只存档、不进 last、不送模型
            s.last_capture_t = time.time()
            s.stats["photo_same"] += 1
            if self.c.get("glass_save_same", True):
                rec["path"] = self._save_shot(s, shot, "-same")
            rec.update(ok=True, unchanged=True, ms=shot.get("ms"), bytes=shot.get("bytes"), same_dist=shot.get("same_dist"),
                       same_max_diff=shot.get("same_max_diff"), since_hires_s=shot.get("since_hires_s"),
                       decision=f"画面没变（小图和上次拍高清时相差 {shot.get('same_dist')}/64），不拍高清，只存档小图")
            self._dec(s, rec)
            return None
        if shot.get("blurry") and self.c.get("blur_retake", True) and not shot.get("reused"):
            first = shot
            self._save_shot(s, first, "-blur")
            s.stats["photo_blurry"] += 1
            rec["blurry_first"] = {"sharp": first.get("sharp"), "path": first.get("path"), "ms": first.get("ms"),
                                   "src": first.get("src")}
            log.info("场景拍照（%s）糊了（清晰度 %s < %s），补拍一张", reason, first.get("sharp"),
                     first.get("blur_min") or self.camera.blur_min)
            hw2 = self._wait_head_still(s, max_wait=min(1.0, float(self.c.get("head_still_max_wait_s", 2.0))))
            if hw2:
                rec["head_wait_retake"] = hw2
            if s.stop.is_set():
                rec.update(ok=False, retake=False, sharp=first.get("sharp"), blurry=True, decision="拍糊了，场景已关不补拍")
                self._dec(s, rec)
                return None
            try:
                shot = self.camera.take(reason + "_retake", check_sharp=check)
                s.stats["photo_retake"] += 1
                rec["retake"] = True
                if shot.get("src"):
                    rec.update({k: shot.get(k) for k in ("src", "w", "h", "q", "glass_state", "fallback", "glass_fallback")
                                if shot.get(k) is not None})
            except PhoneError as e:
                s.last_capture_t = time.time()
                rec.update(ok=False, retake=True, error=str(e)[:200], sharp=first.get("sharp"), blurry=True,
                           decision="拍糊了，补拍失败；糊照片不送模型")
                self._dec(s, rec)
                return None
        s.last_capture_t = shot["t"]
        s.stats["photos"] += 1
        if shot.get("reused"):
            rec["reused"] = shot["reused"]
        else:
            rec["path"] = self._save_shot(s, shot, "-blur" if shot.get("blurry") else "")
        rec.update(sharp=shot.get("sharp"), blurry=bool(shot.get("blurry")))
        if shot.get("blurry"):
            s.stats["photo_blurry"] += 1
            rec.update(ok=True, ms=shot["ms"], phone_ms=shot.get("phone_ms"), bytes=shot.get("bytes"),
                       decision="拍糊了" + ("，补拍的也糊" if rec.get("retake") else "") + "；只存档、不送模型")
            self._dec(s, rec)
            log.info("场景拍照（%s）%d ms，糊了（清晰度 %s），不送模型", reason, shot["ms"], shot.get("sharp"))
            return None
        dist = self.camera.dist_to_sent(shot)
        dup = self.camera.is_dup(shot)
        self.camera.ensure_hash(shot)
        if dup:
            s.stats["photo_dups"] += 1
        rec.update(ok=True, ms=shot["ms"], phone_ms=shot.get("phone_ms"), bytes=shot.get("bytes"),
                   hash=f"{shot['hash']:016x}" if shot.get("hash") is not None else None, dist_to_sent=dist, dup=dup,
                   decision=("和上次送模型的照片几乎一样，只存档、不送模型" if dup else "画面有变化，留作下一次送模型的候选"))
        self._dec(s, rec)
        log.info("场景拍照（%s）%d ms%s%s", reason, shot["ms"], f"，与上次送模型的照片相差 {dist}/64" if dist is not None else "",
                 f"，清晰度 {shot.get('sharp')}" if shot.get("sharp") is not None else "")
        return shot

    def _save_shot(self, s, shot, suffix=""):
        if shot.get("path"):
            return os.path.relpath(shot["path"], self.store.day_dir())
        rel = self.store.save_bytes("photos", f"s{s.id}-{shot['seq']:04d}{suffix}.jpg", shot["data"])
        shot["path"] = os.path.join(self.store.day_dir(), rel)
        return rel

    # ------------------------------------------------------------ 定时器：转头 + 慢思考定时轮
    def _ticker_loop(self, s):
        head_every = float(self.c.get("head_poll_s", 1.0))
        slow_every = float(self.c.get("slow_interval_s", 90))
        nxt_head = time.time()
        while not s.stop.wait(0.25):
            now = time.time()
            try:
                if (self.c.get("head_enabled", True) or self.c.get("wear_pause", True)) and now >= nxt_head:
                    nxt_head = now + head_every
                    self._poll_head(s)
                if s.paused_wear:
                    continue                       # 摘下眼镜暂停中：不跑慢思考定时轮
                if now - s.last_slow_tick >= slow_every or (s.tick_wanted and now >= s.tick_wanted_at):
                    s.last_slow_tick = now
                    self._slow_tick(s)
                self._budget_resume(s)
            except Exception as e:  # noqa: BLE001
                log.exception("场景定时器出错：%s", e)

    def _poll_head(self, s):
        """GET /status → glass_dev.head.seq 变大 = 一次明显转头。glass_dev 为 null、没有 head、imu=none 都安静降级。
        顺带看 auto_reconnect.wearing（佩戴信号）：摘下 / 戴上自动暂停 / 恢复场景。"""
        try:
            st = self.phone.request("GET", "/status", {"lite": 1}, timeout=2).json()   # 0.5.2 精简版（老 App 忽略参数）
        except (PhoneError, ValueError):
            return
        if self.c.get("wear_pause", True):
            self._wear_check(s, st)
        gd = st.get("glass_dev") if isinstance(st, dict) else None
        if isinstance(gd, dict) and gd.get("app_ver") and getattr(self.phone, "glass_ver", None) != gd["app_ver"]:
            self.phone.glass_ver = gd["app_ver"]           # KTV：眼镜 ≥ 0.4.0 才发 roll
        if not self.c.get("head_enabled", True):
            return
        head = gd.get("head") if isinstance(gd, dict) else None
        if not isinstance(head, dict) or "seq" not in head or head.get("imu") == "none":
            if s.head_state != "none":
                s.head_state = "none"
                log.info("眼镜没有转头数据（glass_dev.head 缺失或 imu=none），转头提前拍照先不用")
            return
        try:
            seq = int(head["seq"])
        except (TypeError, ValueError):
            return
        if s.head_state != "ok":
            s.head_state = "ok"
            log.info("眼镜转头数据可用（head.seq=%d）", seq)
        if s.head_seq is None or seq < s.head_seq:       # 第一次看到 / 眼镜重启计数归零：只记基线
            s.head_seq = seq
            return
        if seq > s.head_seq:
            n = seq - s.head_seq
            s.head_seq = seq
            s.stats["head_turns"] += n
            info = {"seq": seq, "deg": head.get("last_turn_deg"), "age_ms": head.get("last_turn_age_ms"),
                    "turns_60s": head.get("turns_60s")}
            log.info("转头事件 %s", info)
            self._photo_event(s, "head_turn", info)

    # ------------------------------------------------------------ 摘下眼镜自动暂停
    def _wear_check(self, s, st, now=None):
        """auto_reconnect.wearing：True 戴着 / False 没戴 / null 或没有这个字段 = 拿不到（不暂停，只记一次）。
        连续 False ≥ wear_off_s → 暂停；暂停中连续 True ≥ wear_on_s → 恢复。"""
        now = time.time() if now is None else now
        ar = st.get("auto_reconnect") if isinstance(st, dict) else None
        val = ar.get("wearing") if isinstance(ar, dict) else None
        if not isinstance(val, bool):
            val = None
            if "wear_missing" not in s.notes_once:
                s.notes_once.add("wear_missing")
                why = "手机 /status 没有 auto_reconnect" if not isinstance(ar, dict) else "auto_reconnect.wearing 为空"
                log.info("拿不到佩戴信号（%s）：摘下眼镜不会自动暂停场景", why)
                self._dec(s, {"type": "scene", "action": "wear_unknown", "why": why})
        if val != s.wear_val:
            s.wear_val, s.wear_since = val, now
            log.debug("佩戴信号 → %s", val)
        held = now - s.wear_since
        if s.mic_off and val is not False:
            self._mic_on(s, "报戴着" if val else "佩戴信号拿不到")
        if not s.paused_wear and val is False and held >= float(self.c.get("wear_off_s", 60)):
            self.pause_wear(s, held)
        elif s.paused_wear and val is True and held >= float(self.c.get("wear_on_s", 10)):
            self.resume_wear(s, held)
        off_after = float(self.c.get("wear_mic_off_s", 0) or 0)
        if s.paused_wear and not s.mic_off and val is False and off_after > 0 and held >= off_after:
            self._mic_off(s, held)

    def _mic_off(self, s, off_s):
        """摘下满 wear_mic_off_s：关眼镜 MIC 和主人声道，龙头暂停自动重开（省电）。"""
        if self.tap is None or self.phone is None:
            return
        s.mic_off = True
        self.tap.suspend(True)
        res = {}
        for which in ("ear", "audio"):
            try:
                res[which] = self.phone.stop_stream(which)
            except Exception as e:  # noqa: BLE001
                res[which] = (False, str(e))
        self._dec(s, {"type": "scene", "action": "mic_off", "off_s": round(off_s, 1),
                      "result": {k: {"ok": v[0], "msg": v[1]} for k, v in res.items()}})
        log.info("眼镜摘下 %.0f 秒，关麦克风省电：%s", off_s, "；".join(f"{k} {'成功' if v[0] else '失败'} {v[1]}" for k, v in res.items()))

    def _mic_on(self, s, why):
        if not s.mic_off:
            return
        s.mic_off = False
        if self.tap is not None:
            self.tap.suspend(False)                # 龙头下一轮就按「没数据」把两路重开
        self._dec(s, {"type": "scene", "action": "mic_on", "why": why})
        log.info("%s，重开麦克风", why)

    def pause_wear(self, s, off_s=0.0):
        if s.paused_wear:
            return
        s.paused_wear, s.pause_t = True, time.time()
        s.stats["wear_pauses"] += 1
        if self.tap is not None:
            self.tap.boost(False)
        if self.camera is not None and hasattr(self.camera, "glass_pause"):
            self.camera.glass_pause(True)          # 眼镜相机（owner=scene）先放掉省电，戴回重新登记
        s.photo_wake.set()
        text = self.c.get("wear_pause_text", "已摘下，场景暂停")
        self.display.notice(text)                 # 眼镜不在头上，念了也听不见：只显示
        self._dec(s, {"type": "scene", "action": "pause", "why": "wear_off", "off_s": round(off_s, 1)})
        log.info("眼镜摘下 %.0f 秒，场景暂停（停拍照、L0、提词、慢思考定时轮）", off_s)

    def resume_wear(self, s, on_s=0.0):
        if not s.paused_wear:
            return
        paused = time.time() - s.pause_t
        s.paused_wear = False
        s.l0_reset = True                          # L0 从龙头当前末尾接着转，不补转摘下期间的声音
        s.last_slow_tick = time.time()             # 慢思考定时轮从现在重新计时
        if self.tap is not None:
            self.tap.boost(True)
        if self.camera is not None and hasattr(self.camera, "glass_pause"):
            self.camera.glass_pause(False)
        with s.lock:
            s.photo_events.append(("resume", None))
        s.photo_wake.set()
        self._dec(s, {"type": "scene", "action": "resume", "why": "wear_on", "on_s": round(on_s, 1),
                      "paused_s": round(paused, 1)})
        log.info("眼镜戴回 %.0f 秒，场景继续（暂停了 %.0f 秒）", on_s, paused)
        if self.ktv is not None and self.ktv.enabled() and self._kc().get("hide_hud", True):
            self.ktv.hide_hud()
        if self.pack is not None:
            self.pack.on_scene_start()             # 有 hud 的背板包戴回时再推一遍界面
        self._announce(self.c.get("wear_resume_text", "已戴上，场景继续"), self.c.get("wear_resume_say", "场景继续"))

    def _slow_tick(self, s):
        if self.slow is None or not self.cfg["slow"].get("enabled", True):
            return None
        rec = {"type": "slow_tick", "early_for": s.tick_wanted}
        if self.local_only(s):
            s.tick_wanted = None
            if "slow_local" not in s.notes_once:
                s.notes_once.add("slow_local")
                self._dec(s, dict(rec, action="skipped", reason="会议模式不调外部模型，不跑慢思考定时轮"))
            return None
        if self.budget is not None and not self.budget.codex_ok():
            s.tick_wanted = None
            self._budget_pause(s, "codex")
            return self._dec(s, dict(rec, action="skipped", reason="codex 每小时次数到上限"))
        if self.deep is not None and not s.tick_wanted and self.deep.conversation_active(s):
            s.stats["slow_tick_deep"] += 1               # 对话中慢脑走开思考的快模型（core/deep.py），codex 留给无对话时
            return self._dec(s, dict(rec, action="skipped", reason="对话中：慢脑走快模型（deep），codex 定时轮让位"))
        if self.slow.busy or self.slow._pending is not None:
            s.stats["slow_tick_skipped"] += 1
            if s.tick_wanted:
                s.tick_wanted_at = time.time() + 5          # 等着复核哨兵快反的，5 秒后再试
            return self._dec(s, dict(rec, action="skipped", reason="上一轮慢思考还没跑完，这轮跳过不排队"))
        now = time.time()
        with s.lock:
            new_n = len(s.rows) - s.slow_rows_idx
            rows = [r for r in s.rows if r.get("end", r["t"]) >= now - float(self.c.get("slow_context_s", 300))]
        shot = self.camera.last if self.camera else None
        photo_new = bool(shot) and shot["t"] > s.slow_last_photo_t
        if new_n <= 0 and not photo_new and not s.tick_wanted:
            return self._dec(s, dict(rec, action="skipped", reason="上一轮之后没有新转写也没有新照片"))
        photo_abs, photo_line, dist = None, "没有照片", None
        if shot:
            age = now - shot["t"]
            dist = self.camera.dist_to_sent(shot)
            if self.camera.is_dup(shot):
                photo_line = f"没附图：最新一张（{age:.0f} 秒前）和上次送模型的照片几乎一样（相差 {dist}/64）"
            else:
                photo_abs = shot.get("path")
                if not photo_abs or not os.path.exists(photo_abs):
                    rel = self.store.save_bytes("photos", f"s{s.id}-tick{time.strftime('%H%M%S')}.jpg", shot["data"])
                    photo_abs = os.path.join(self.store.day_dir(), rel)
                photo_line = f"附图：眼镜 {age:.0f} 秒前拍的第一人称视角照片"
        fast = None                     # 只复核哨兵触发的快反（按镜腿 / 口头指令的快反当场就补过一轮慢思考了）
        if self.quick is not None:
            for r in reversed(list(self.quick.recent)):
                if r.get("kind") == "sentinel" and r.get("id") not in s.reviewed_fast and \
                        now - (r.get("t") or 0) <= float(self.c.get("slow_interval_s", 90)) + 30:
                    fast = r
                    break
        sid = "s" + time.strftime("%H%M%S")
        job = {"id": sid, "type": "tick", "scene": s.id, "context": self._tick_context(s, rows, now, photo_line),
               "photo_abs": photo_abs, "at": iso_now(),
               "fast": {k: fast.get(k) for k in ("show", "say", "kind", "at")} if fast else None,
               "fast_id": fast.get("id") if fast else None}
        self.slow.submit(job)
        s.tick_wanted = None
        if fast:
            s.reviewed_fast.add(fast.get("id"))
        s.slow_rows_idx = len(s.rows)
        s.stats["slow_ticks"] += 1
        if shot:
            s.slow_last_photo_t = shot["t"]
        if photo_abs:
            self.camera.mark_sent(shot)
        return self._dec(s, dict(rec, action="submitted", id=sid, rows=len(rows), new_rows=new_n,
                                 photo="attached" if photo_abs else ("dup" if shot else "none"), photo_dist=dist,
                                 with_fast=job["fast_id"]))

    def _tick_context(self, s, rows, now, photo_line):
        from .pipeline import read_profile   # 避免循环导入
        dt = _dt.datetime.fromtimestamp(now)
        d = self.quick.directive if self.quick is not None else None
        dtxt = d["directive"] if d else "（暂无）"
        pol = s.policy
        ptxt = "静默（不拍）" if pol["mode"] == "silent" else f"每 {pol['interval_s']:.0f} 秒一张"
        psrc = "默认，还没收到你的拍照策略" if s.policy_from == "default" else "你上一轮定的"
        cam = self.camera.snapshot() if self.camera else {}
        ptxt += (f"（{psrc}；盯：{pol['watch'] or '无'}）。本场景拍了 {s.stats['photos']} 张，"
                 f"和上次送模型的照片重复 {s.stats['photo_dups']} 张，拍照失败 {s.stats['photo_fail']} 次"
                 f"（累计超时 {cam.get('timeouts', 0)} 次）；转头 {s.stats['head_turns']} 次")
        prof = read_profile(self.cfg["fast"]["profile_max_chars"]) or "（空）"
        sd = "\n".join(f"- {x['time']} {'介入' if x['decision'] == 'intervene' else '不介入'}：{x['reason']}"
                       + (f"（{'；'.join(x['hits'])}）" if x["hits"] else "") for x in list(s.recent_decisions)[-8:]) or "（无）"
        recent = "\n".join(f"{r['at']} 镜片：{' / '.join(r['show']) or '（空）'}" + (f"；念了：{r['say']}" if r.get('say') else "")
                           for r in (self.quick.recent if self.quick is not None else [])) or "（无）"
        secs = int(self.c.get("slow_context_s", 300))
        return (f"【时间】{dt:%Y-%m-%d %H:%M}（周{WEEK[dt.weekday()]}）\n"
                f"【模式】{self.describe()}\n"
                f"【上一份指挥单】{dtxt}\n"
                f"【拍照策略】现在：{ptxt}\n"
                f"【主人档案】\n{prof}\n"
                f"【最近 {secs} 秒现场文字记录】（秒数 = 距现在多久之前；我 = 主人本人，对方 = 其他人或外放，? = 分不清）\n"
                f"{fmt_rows(rows, now, 9000) or '（这段时间没人说话）'}\n"
                f"【哨兵最近的判断】\n{sd}\n"
                f"【最近几次快反】\n{recent}\n"
                f"【照片】{photo_line}\n")

    # ------------------------------------------------------------ 给快反的素材 / 会议本机回应
    def material(self, window_s):
        """哨兵 / 口头指令触发的快反直接用场景文字记录（已转写、已标说话人），不再重转 60 秒。"""
        s = self.sess
        if not s:
            return None
        now = time.time()
        base = now - window_s
        with s.lock:
            rows = [r for r in s.rows if r.get("end", r["t"]) >= base]
        segs = [{"start": round(r["t"] - base, 2), "end": round(r.get("end", r["t"]) - base, 2), "text": r["text"],
                 "speaker": r["speaker"]} for r in rows]
        return {"segments": segs, "window_s": window_s}

    def local_reply(self, trigger):
        """会议模式（不调外部模型）下主人按镜腿 / 口头指令：本机给一行回应，并念出来（主人按的必须有回应）。"""
        s = self.sess
        rid = "q" + time.strftime("%H%M%S") + "L"
        t0 = time.perf_counter()
        now = time.time()
        rows = []
        if s:
            with s.lock:
                rows = [r for r in s.rows if r.get("end", r["t"]) >= now - 60]
        others = [r for r in rows if r["speaker"] != "我"]
        q = next((r for r in reversed(others) if is_question(r["text"])), None)
        pick = q or (others[-1] if others else None)
        w = self.cfg["display"]["max_line_width"]
        line2 = clip_width(("对方问：" if q else "刚才：") + pick["text"], w) if pick else "没听到要接的话"
        show = ["会议模式·只本机", line2]
        say = "会议模式，只在本机记录"
        disp = self.display.show_fast("\n".join(show), owner=rid)
        t_disp = int((time.perf_counter() - t0) * 1000)
        say_res = None
        if self.quick is not None and self.cfg["fast"].get("speak", True):
            try:
                say_res = self.quick._speak(say)
            except Exception as e:  # noqa: BLE001
                say_res = {"ok": False, "error": str(e)}
        rec = {"type": "fast", "id": rid, "trigger": trigger, "mode": self.describe(), "local": True, "errors": [],
               "fast_output": {"show": show, "say": say, "why": "会议模式不调外部模型，本机回应", "model": "local",
                               "cost_usd": 0.0},
               "display": disp, "say_result": say_res,
               "timings_ms": {"press_to_display": t_disp, "total": int((time.perf_counter() - t0) * 1000)}}
        self._dec(s, rec)
        if self.quick is not None:
            self.quick.recent.append({"at": time.strftime("%H:%M"), "show": show, "say": say, "id": rid, "t": time.time(),
                                      "kind": trigger.get("kind")})
        log.info("会议模式本机回应：%s", " / ".join(show))
        return rec

    # ------------------------------------------------------------ 场景小结
    def _read_decisions(self, s):
        out = []
        days = sorted({s.date, _dt.date.today().isoformat()})
        for day in days:
            p = os.path.join(self.store.root, day, "decisions.jsonl")
            if not os.path.exists(p):
                continue
            with open(p, encoding="utf-8") as f:
                for ln in f:
                    try:
                        d = json.loads(ln)
                    except ValueError:
                        continue
                    if d.get("scene") == s.id or (d.get("at", "") >= s.started_iso and d.get("type") in ("fast", "slow")):
                        out.append(d)
        return out

    def _summary_input(self, s, rows, decs):
        lines = [f"[{_dt.datetime.fromtimestamp(r['t']):%H:%M:%S} {r['speaker']}] {r['text']}" for r in rows]
        trans = "\n".join(lines)
        cap = int(self.c.get("summary_max_chars", 30000))
        if len(trans) > cap:
            trans = trans[:cap // 5] + "\n……（中间省略）……\n" + trans[-(cap - cap // 5):]
        fasts = [d for d in decs if d.get("type") == "fast"]
        ftxt = "\n".join(f"- {d.get('at', '')[11:19]} {(d.get('trigger') or {}).get('kind', '?')}："
                         f"{' / '.join((d.get('fast_output') or {}).get('show') or []) or '（沉默）'}"
                         for d in fasts) or "（无）"
        sents = [d for d in decs if d.get("type") == "sentinel"]
        stxt = "\n".join(f"- {d.get('at', '')[11:19]} 介入：{d.get('reason')}" for d in sents
                         if d.get("decision") == "intervene") or "（没有介入）"
        dirs = [d for d in decs if d.get("type") == "slow" and (d.get("result") or {}).get("directive")]
        last_dir = dirs[-1]["result"]["directive"] if dirs else "（无）"
        return (f"【场景】{s.kind}，{_dt.datetime.fromtimestamp(s.started):%Y-%m-%d %H:%M}"
                f" 开始，持续 {int(time.time() - s.started) // 60} 分钟\n"
                f"【文字记录】（共 {len(rows)} 句；我 = 主人本人，对方 = 其他人或外放，? = 分不清）\n{trans or '（没有）'}\n"
                f"【快反记录】\n{ftxt}\n"
                f"【哨兵】判断 {len(sents)} 次\n{stxt}\n"
                f"【慢思考最后一份指挥单】\n{last_dir}\n"
                f"【拍照】{dict((k, v) for k, v in s.stats.items() if k.startswith('photo') or k == 'head_turns')}\n")

    def _local_summary(self, s, rows, decs, note):
        n = collections.Counter(r["speaker"] for r in rows)
        qs = [r for r in rows if r["speaker"] != "我" and is_question(r["text"])]
        cmds = [d for d in decs if d.get("type") in ("sentinel", "scene_command") and
                (d.get("via") == "rule" and d.get("decision") == "intervene" or d.get("type") == "scene_command")]
        fasts = [d for d in decs if d.get("type") == "fast"]
        sents = [d for d in decs if d.get("type") == "sentinel"]
        st = _dt.datetime.fromtimestamp(s.started)
        out = [f"# 场景小结（本机统计）：{st:%Y-%m-%d %H:%M} {s.kind}，{int(time.time() - s.started) // 60} 分钟", "",
               f"> {note}", "", "## 概况", "",
               f"- 转写 {len(rows)} 句（我 {n.get('我', 0)}、对方 {n.get('对方', 0)}、分不清 {n.get('?', 0)}）",
               f"- 快反 {len(fasts)} 次；哨兵判断 {len(sents)} 次、介入 {sum(1 for d in sents if d.get('decision') == 'intervene')} 次",
               f"- 拍照 {s.stats['photos']} 张（重复 {s.stats['photo_dups']}、失败 {s.stats['photo_fail']}），转头 {s.stats['head_turns']} 次",
               "", "## 对方提的问题", ""]
        out += [f"- {_dt.datetime.fromtimestamp(r['t']):%H:%M:%S} {r['text']}" for r in qs] or ["（没有）"]
        out += ["", "## 主人的口头指令", ""]
        out += [f"- {d.get('at', '')[11:19]} {(d.get('hits') or [{}])[-1].get('text') or d.get('text', '')}" for d in cmds] or ["（没有）"]
        return "\n".join(out)

    def _summarize(self, s, mode):
        t0 = time.perf_counter()
        with s.lock:
            rows = list(s.rows)
        decs = self._read_decisions(s)
        body, via, err = None, mode, None
        if mode == "codex":
            try:
                obj, info = self.slow.summarize(self._summary_input(s, rows, decs))
            except Exception as e:  # noqa: BLE001
                obj, info = None, {"error": str(e)}
            if obj and (obj.get("summary_md") or "").strip():
                title = (obj.get("title") or "").strip()
                md = obj["summary_md"].strip()
                body = md if md.startswith("# ") else (f"# {title or '场景小结'}\n\n{md}")
            else:
                err = info.get("error") or info.get("parse_error") or ("超时" if info.get("timeout") else "codex 没给出小结")
                via = "local"
                log.warning("场景小结 codex 失败（%s），改出本机统计版", err)
        if body is None:
            note = ("会议模式默认不调外部模型，这份只有本机统计，没有模型提炼" if self.local_only(s) else
                    f"没走模型（{err or '退出时来不及等 codex'}），这份只有本机统计")
            body = self._local_summary(s, rows, decs, note)
        appendix = ["", "---", "", "## 附：文字记录", ""]
        appendix += [f"- {_dt.datetime.fromtimestamp(r['t']):%H:%M:%S} **{r['speaker']}** {r['text']}" for r in rows] or ["（没有）"]
        d = os.path.join(self.store.root, s.date, "scene_summaries")
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, f"{s.id}.md")
        with open(path, "w", encoding="utf-8") as f:
            f.write(body.rstrip() + "\n" + "\n".join(appendix) + "\n")
        ms = int((time.perf_counter() - t0) * 1000)
        self._dec(s, {"type": "scene_summary", "path": os.path.relpath(path, self.store.root), "via": via, "ms": ms,
                      "rows": len(rows), "error": err})
        log.info("场景小结已存 %s（%s，%.1f 秒）", path, via, ms / 1000)
        return path
