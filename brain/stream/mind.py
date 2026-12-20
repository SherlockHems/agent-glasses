"""主循环：等 → 醒 → 想 → 说或做或不说 → 自己定下次几点醒。没有按钮，没有唤醒词，没有确认。

    python3 brain/run.py --stream [--stream-dir 目录]

    wait()    睡着。一边等自己定的时间，一边听着各个入口；来了要紧的就提前醒
    listen()  耳朵。睡着和想事情的时候都开着：新来的每一批马上判断一次，立刻醒、早点醒、还是只记着（见 attention.py）
    think()   带着上一个念头、浓缩、长期记忆和新来的东西想一轮，照它的决定去做
    tidy()    主人睡着时整理一次，把这一天归进长期记忆
全部状态都在 stream.jsonl 里（见 log.py），杀掉重开会接着想。
"""
import fcntl
import importlib
import os
import queue
import signal
import sys
import threading
import time

from core.util import log as console, setup_logging

from . import model as models
from .attention import Attention, Ears, weigh
from .hands import HERE, LOCAL, OUTSIDE, Hands, load_grants
from .log import Log, hm
from .mouth import Journal, Mouth

DEFAULTS = {
    "dir": "state/stream",                  # 流目录，相对 brain/
    "min_wake_s": 20,                       # 它自己定的间隔只在这两头收住
    "max_wake_s": 600, "max_wake_asleep_s": 2700,       # 主人醒着最长睡 10 分钟，主人睡了最长 45 分钟
    "settle_s": 4,                          # 被惊醒后等几秒，让一句话说完
    "digest_every": 8,                      # 每几轮更新一次浓缩
    "tidy_gap_s": 6 * 3600,                 # 两次睡前整理至少隔多久
    "attention": {"wake_at": 2, "pile": 14,
                  "merge_s": 2, "parallel": 2,          # 几秒内来的并成一批判断；同时最多几批在判
                  "blind_s": 120, "rest_s": 300,        # 快判断没答上来又认不出的，几秒后自己看一眼；连挂三次歇多久
                  "model": {"effort": "low", "timeout_s": 15}},     # 没写的照抄下面的 model，可以换成更便宜的
    # name 留空 = codex 账号自己的默认模型。我们自己跑的是 gpt-6.3-astra
    "model": {"provider": "codex", "codex": "codex", "name": "", "effort": "medium", "timeout_s": 240,
              "base_url": "", "key_name": "FASTLLM_API_KEY", "extra_body": {}, "usd_in_per_m": 0.0, "usd_out_per_m": 0.0},
    "inputs": {"clock": {}, "inbox": {}, "glasses": {}, "health": {}, "recordings": {}, "agenda": {}, "notes": {}},
}
STR = {"type": "string"}
ACT = {"type": "object", "additionalProperties": False, "required": ["do", "path", "text", "to"],
       "properties": {"do": {"type": "string", "enum": [*LOCAL, "research", *OUTSIDE]}, "path": STR, "text": STR, "to": STR}}
FIELDS = {"thought": STR, "choice": {"type": "string", "enum": ["silent", "lens", "ear", "act"]}, "why": STR, "line": STR,
          "acts": {"type": "array", "items": ACT}, "next_wake_s": {"type": "integer"}, "wake_why": STR,
          "listen_for": {"type": "array", "items": STR},
          "owner": {"type": "string", "enum": ["awake", "busy", "asleep", "unknown"]}, "digest": STR}
THOUGHT = {"type": "object", "additionalProperties": False, "required": list(FIELDS), "properties": FIELDS}
MEMORY = ("people", "promises", "preferences", "open_loops", "tomorrow")
TIDY = {"type": "object", "additionalProperties": False, "required": list(MEMORY), "properties": {k: STR for k in MEMORY}}
WEEK = "一二三四五六日"


class Clock:
    now = staticmethod(time.time)
    sleep = staticmethod(time.sleep)


def merge(base, over):
    """配置里写了的盖过默认的，一层层合并；没写的照旧。"""
    out = dict(base)
    for k, v in over.items():
        out[k] = merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


class Stream:
    def __init__(self, root, cfg=None, grants=None, model=None, clock=None, inputs=None, phone=None, mirror=None, voice=None,
                 background=True, ears=None):
        self.c, self.root = merge(DEFAULTS, cfg or {}), os.path.abspath(root)
        self.clock = clock or Clock()
        self.memory = os.path.join(self.root, "memory")
        os.makedirs(self.memory, exist_ok=True)
        self.lock = open(os.path.join(self.root, ".lock"), "w")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise SystemExit(f"{self.root} 已经有一条流在跑了") from None
        self.grants = grants or load_grants()
        self.model = model or models.make(self.c["model"], self.root)
        quick = ears or (self.model if model else models.make(merge(self.c["model"], self.c["attention"]["model"]), self.root))
        self.log = Log(os.path.join(self.root, "stream.jsonl"), self.clock)
        self.s = self.log.state
        self.attention = Attention(self.c["attention"])
        self.ears, self.background, self.taking = Ears(self.c["attention"], quick, background), background, 0
        self.hands = Hands(self.root, self.grants, self.log, self.model, self.notice, background)
        self.mouth = Mouth(self.grants, self.log, phone, mirror, voice)
        self.journal = Journal(self.root)
        self.inputs = inputs if inputs is not None else self._open_inputs()
        self.startled, self.alive = None, True
        for e in self.s.unseen:                         # 断线前来了要紧的、还没来得及想的，接上
            self._alarm(e)

    def _open_inputs(self):
        return [importlib.import_module("stream.inputs." + name).Input(c, self.root)
                for name, c in self.c["inputs"].items() if c.get("on", True)]

    # ------------------------------------------------------------ 感觉
    def notice(self, src, text, weight=None, why="", **more):
        """一条新东西进来：打上要紧程度，记进流里。睡着时来了要紧的，定个马上醒。"""
        w, reason, sure = weigh({"src": src, "text": text, "weight": weight, "why": why}, self.s.listen_for)
        ev = self.log.add("event", src=src, text=text, weight=w, why=reason, **({"sure": True} if sure else {}), **more)
        self._alarm(ev)
        return ev

    def _alarm(self, ev):
        if self.startled:                               # 已经要醒了，这条醒来一起看
            return
        cause = self.attention.startles(ev, self.s.unseen[self.taking:], self.s.owner, self.s.level)
        if cause:
            self.startled = (self.clock.now() + self.c["settle_s"], cause, ev["src"])
        elif ev["weight"] and ev["i"] > self.s.glanced:
            self.ears.hear(ev, self.clock.now())

    def sense(self):
        for x in self.inputs:
            try:
                for ev in x.poll(self.clock.now()):
                    self.notice(**ev)
            except Exception as e:  # noqa: BLE001  一个入口坏了不能拖垮整条流
                if str(e) != getattr(x, "last_error", None):
                    x.last_error = str(e)
                    console.warning("入口 %s 出错：%s", type(x).__module__, e)

    def listen(self):
        """到点的一批送去判断，判完的照办。判断记进流里，什么时候醒由 log.State 算，重启也不会忘。"""
        now = self.clock.now()
        cap = self.grants["budget"].get("glances_per_day", 0)
        for batch, o, info in self.ears.tick(now, self.glance_prompt, bool(cap) and self.s.count("glances", now) >= cap):
            by, o = ("model", o) if o else ("rule", self.attention.fallback(batch))
            if self.s.level >= 2 and o["verdict"] == "soon":        # 额度到顶，只有立刻要醒的才提前
                o = {**o, "verdict": "note", "in_s": 0}
            late = batch[-1]["i"] <= self.s.seen + self.taking      # 还没判完，它自己已经看到了
            self.log.add("glance", by=by, verdict=o["verdict"], in_s=o["in_s"], why=o["why"], saw=len(batch), upto=batch[-1]["i"],
                         src="、".join(dict.fromkeys(e["src"] for e in batch)), lag_s=round(self.clock.now() - batch[0]["t"], 1),
                         **({"late": True} if late else {}), **info)

    def glance_prompt(self, batch):
        """给耳朵看的：短。主人什么状态、底细、上一个念头、在等什么、刚才的事、新来的原文。"""
        s, now = self.s, self.clock.now()
        d, first = time.localtime(now), batch[0]["i"]
        last = s.thoughts[-1] if s.thoughts else None
        owner = {"awake": "醒着", "busy": "正忙，或者在跟人说话", "asleep": "睡着了", "unknown": "不清楚在干什么"}[s.owner]
        return "\n".join([
            "# 底细", (self._memory()[:1500] + "\n" + self._standing(now)[:2500]).strip() or "（没有）",
            "# 它上一个念头", f"{hm(last['t'])} {last['thought']}" if last else "（还没有）",
            "# 它在等什么", f"{last['wake_why']} 原定 {hm(s.next_wake)} 自己醒。" if last else "（没有）",
            "# 此刻", f"{time.strftime('%Y-%m-%d', d)} 周{WEEK[d.tm_wday]} {time.strftime('%H:%M', d)}，主人{owner}。",
            "# 刚才的事，它多半已经知道", self._before(first, 12),
            "# 新来的", "\n".join(f"{hm(e['t'], True)} [{e['src']}] {e['text'][:800]}" for e in batch)])

    def ask(self, *a):
        """想一轮。想的时候耳朵不关：模型在另一个线程里想，这边接着收、接着判断。"""
        if not self.background:
            return self.model.ask(*a)
        box = queue.SimpleQueue()

        def go():
            try:
                box.put((self.model.ask(*a), None))
            except Exception as e:  # noqa: BLE001  拿回主线程再抛
                box.put((None, e))
        threading.Thread(target=go, name="think", daemon=True).start()
        while True:
            try:
                got, e = box.get(timeout=0.3)
                break
            except queue.Empty:
                self.sense()
                self.listen()
                self.mouth.tick(self.clock.now())
        if e:
            raise e
        return got

    # ------------------------------------------------------------ 睡
    def wait(self):
        """睡到自己定的时间，或者被惊醒。→ 这次怎么醒的"""
        t0 = self.clock.now()
        while self.alive:
            self.sense()
            self.listen()
            now, due, planned = self.clock.now(), self.s.next_wake, self.s.planned
            self.mouth.tick(now)
            # 模型刚出过错就老实等重试，不因为新消息提前去撞
            if self.startled and now >= self.startled[0] and not self.s.fails:
                _, cause, src = self.startled
                return self.log.add("wake", by="startled", cause=cause, src=src, slept_s=round(now - t0), early_s=round(planned - now))
            if now >= due and due < planned:            # 耳朵叫的
                g = min(self.s.nudges, key=lambda g: g["t"] + g["in_s"])
                return self.log.add("wake", by="startled" if g["verdict"] == "now" else "nudged", cause=g["why"], src=g["src"],
                                    slept_s=round(now - t0), early_s=round(planned - now))
            if now >= due:
                return self.log.add("wake", by="timer", slept_s=round(now - t0), late_s=round(now - due) if due else 0)
            self.clock.sleep(min(0.2 if self.ears.busy() else 1.0, max(0.05, due - now)))
        return None

    # ------------------------------------------------------------ 想
    def prompt(self, wake, news):
        s, now = self.s, self.clock.now()
        d = time.localtime(now)
        out = ["# 长期记忆", self._memory() or "（还没有）", "# 到目前为止的浓缩", s.digest or "（还没有）", "# 你最近的念头，从旧到新"]
        out += [self._recall(x) for x in list(s.thoughts)[-14:]] or ["（这是你第一次醒来）"]
        out += ["# 日程和笔记的现状", self._standing(now)]
        files = [f"{n}（{size} 字节，{hm(m)} 改过）" for n, size, m in self.hands.files()]
        out += ["# 你工作目录里的文件", "、".join(files[-40:]) or "（空）", "# 此刻",
                f"{time.strftime('%Y-%m-%d', d)} 周{WEEK[d.tm_wday]} {time.strftime('%H:%M:%S', d)}。"
                + (f"你上次想完是 {hm(s.last_think, True)}。" if s.last_think else "")
                + {"startled": f"你被惊醒了，因为{wake.get('src')}：{wake.get('cause')}。",
                   "nudged": f"你的耳朵觉得该早点看一眼，因为{wake.get('src')}：{wake.get('cause')}。"}.get(wake["by"], "到了你自己定的时间。"),
                f"这一觉最长能睡：主人醒着 {self.c['max_wake_s']} 秒，主人睡着 {self.c['max_wake_asleep_s']} 秒。"]
        if s.looking:
            out.append("手还在查：" + "、".join(s.looking))
        out += ["# 刚才的事，你已经看过，用来对照前后", self._before(news[0]["i"] if news else s.heard + 1, 20),
                "# 你上次想完之后新来的", self._news(news) or "（什么也没有）"]
        if s.n - s.digest_n >= self.c["digest_every"]:
            out.append("# 请更新浓缩")
        return "\n".join(out)

    def _before(self, i, n):
        """第 i 条之前的 n 条原文。"""
        return "\n".join(f"{hm(e['t'])} [{e['src']}] {e['text'][:120]}" for e in [e for e in self.s.recent if e["i"] < i][-n:]) or "（没有）"

    def _standing(self, now):
        return "\n".join(t for t in (x.standing(now) for x in self.inputs if hasattr(x, "standing")) if t)

    def _memory(self):
        out = []
        for k in MEMORY:
            p = os.path.join(self.memory, k + ".md")
            if os.path.exists(p):
                with open(p, encoding="utf-8") as f:
                    out.append(f"[{k}]\n{f.read().strip()}")
        return "\n".join(out)

    @staticmethod
    def _recall(x):
        did = "；".join({"say": "说了", "act": "做了", "want": "想做但没权限"}[r["kind"]] + " "
                       + " ".join(str(r.get(k)) for k in ("do", "path", "text") if r.get(k))[:120]
                       + ("" if r.get("ok", True) else "，没成功") for r in x["did"])
        return f"{hm(x['t'])} {x['thought']} → {x['choice']}（{x['why']}）{did}"

    @staticmethod
    def _news(events, cap=14000):
        lines = [f"{hm(e['t'], True)} [{e['src']}] {e['text']}" for e in events]
        while sum(map(len, lines)) > cap and len(lines) > 1:            # 太多就先丢最不要紧的、最旧的
            i = min(range(len(lines)), key=lambda i: (events[i]["weight"], i))
            events = events[:i] + events[i + 1:]
            lines.pop(i)
        return "\n".join(lines)

    def think(self, wake):
        self.startled, news = None, list(self.s.unseen)                 # 想的时候新来的，留给下一轮
        self.taking = len(news)
        self.ears.forget(self.s.seen + self.taking)
        try:
            o, info = self.ask(os.path.join(HERE, "prompt.md"), self.prompt(wake, news), THOUGHT)
            asked = int(o["next_wake_s"])
            rec = {k: o[k] for k in ("thought", "choice", "why", "line", "wake_why", "owner", "digest")}
            rec["listen_for"] = [str(w).strip() for w in o["listen_for"] if str(w).strip()][:6]
            acts = list(o["acts"]) if o["choice"] == "act" else []
        except (models.ModelError, KeyError, TypeError, ValueError) as e:
            return self.stumble(e)
        finally:
            self.taking = 0
        longest = self.c["max_wake_asleep_s"]
        nxt = min(max(asked, self.c["min_wake_s"]), longest if rec["owner"] == "asleep" else self.c["max_wake_s"])
        nxt = {0: nxt, 1: min(nxt * 2, longest), 2: longest}[self.pace()]
        t = self.log.add("thought", n=self.s.n + 1, saw=len(news), next_wake_s=nxt, asked_s=asked, **rec, **info)
        if t["choice"] == "act":
            for a in acts[:6]:
                self.note(self.hands.do(a))
        if t["choice"] != "silent" and t["line"]:
            self.note(self.mouth.say("ear" if t["choice"] == "ear" else "lens", t["line"]))
        self.journal.line(t, f"想：{t['thought']}" + (f" 没说，因为{t['why']}" if t["choice"] == "silent" else "")
                          + f" 下次 {hm(t['t'] + nxt, True)} 醒，{t['wake_why']}")
        return t

    def note(self, rec):
        if rec:
            head = {"say": "说" if rec.get("to") == "ear" else "上镜", "act": "动手", "want": "想做但没权限"}[rec["kind"]]
            self.journal.line(rec, f"**{head}**：" + " ".join(str(rec[k]) for k in ("do", "path", "text", "why", "error") if rec.get(k)))

    def stumble(self, e):
        """模型挂了：退避重试。没看的东西都还在，缓过来接着想。额度用尽就多等一会儿。"""
        retry = min(30 * 2 ** self.s.fails, 1800)
        if getattr(e, "limit", False):
            retry = max(retry, 1800)
        console.warning("这一轮没想成，%d 秒后再试：%s", retry, e)
        return self.log.add("error", what=str(e)[:500], limit=bool(getattr(e, "limit", False)), retry_s=retry)

    def pace(self):
        """额度：用到八成放慢一倍，用完按最长间隔醒。第二天自动恢复。永远不停。"""
        b, now = self.grants["budget"], self.clock.now()
        used = max(self.s.count("rounds", now) / b["rounds_per_day"] if b["rounds_per_day"] else 0,
                   self.s.count("usd", now) / b["usd_per_day"] if b["usd_per_day"] else 0)
        level = 2 if used >= 1 else 1 if used >= 0.8 else 0
        if level != self.s.level:
            self.log.add("pace", level=level, used=round(used, 3))
        return level

    # ------------------------------------------------------------ 睡前整理
    def tidy(self):
        s = self.s
        if s.owner != "asleep" or s.fails or not s.today or self.clock.now() - s.last_tidy < self.c["tidy_gap_s"]:
            return None
        day = "\n".join(f"{hm(r['t'])} [{r['src']}] {r['text']}" if r["kind"] == "event" else f"{hm(r['t'])} 我想：{r['thought']}"
                        for r in s.today if r["kind"] == "thought" or r["weight"] > 0)
        saw = len(s.today)
        text = f"# 旧的长期记忆\n{self._memory() or '（还没有）'}\n# 上次整理之后\n{day[-60000:]}"
        try:
            o, info = self.ask(os.path.join(HERE, "tidy.md"), text, TIDY)
            notes = {k: str(o[k]).strip() for k in MEMORY}
        except (models.ModelError, KeyError, TypeError) as e:
            return self.stumble(e)
        old = os.path.join(self.memory, "old", time.strftime("%Y%m%d-%H%M%S", time.localtime(self.clock.now())))
        os.makedirs(old, exist_ok=True)
        for k, v in notes.items():
            p = os.path.join(self.memory, k + ".md")
            if os.path.exists(p):
                os.replace(p, os.path.join(old, k + ".md"))
            with open(p, "w", encoding="utf-8") as f:
                f.write(v + "\n")
        rec = self.log.add("tidy", saw=saw, chars={k: len(v) for k, v in notes.items()}, tomorrow=notes["tomorrow"], **info)
        self.journal.line(rec, f"**睡前整理**：{notes['tomorrow']}")
        return rec

    # ------------------------------------------------------------ 活着
    def step(self):
        wake = self.wait()
        if wake:
            self.think(wake)
            self.tidy()

    def run(self):
        gap = round(self.clock.now() - self.s.last_t) if self.s.last_t else 0
        self.log.add("start", pid=os.getpid(), model=self.c["model"]["name"] or "账号默认", resumed=self.s.n, gap_s=gap)
        for q in list(self.s.looking):                  # 上次没查完就断了的，告诉它一声
            self.log.add("act", do="research", text=q, state="done", ok=False, error="断线")
            self.notice("手", f"上次查到一半断了，没结果：{q}", 1)
        if gap > 600:
            self.notice("时钟", f"我断线了 {gap // 60} 分钟，刚接上", 1)
        while self.alive:
            try:
                self.step()
            except Exception as e:  # noqa: BLE001  任何意外都不该让它死
                console.exception("这一轮出了意外：%s", e)
                self.stumble(e)
        for x in self.inputs:
            getattr(x, "close", lambda: None)()
        self.log.add("stop", pid=os.getpid())


def main(cfg, args):
    """run.py --stream 走到这里。眼镜可有可无：加 --phone，或在配置里写 [stream] glasses = true。"""
    from core.mirror import Mirror
    c = cfg.get("stream") or {}
    root = args.stream_dir or os.path.join(os.path.dirname(HERE), c.get("dir") or DEFAULTS["dir"])
    os.makedirs(root, exist_ok=True)
    setup_logging(os.path.join(root, "console.log"), args.verbose)
    phone = None
    if args.phone or c.get("glasses"):
        from core.phone import Phone
        phone = Phone(cfg["phone"]["url"], cfg["phone"]["http_timeout_s"])
    for name in ("recordings", "glasses"):              # 这两个入口要用到大脑的其他配置
        c.setdefault("inputs", {}).setdefault(name, {}).setdefault("brain", cfg)
    try:
        s = Stream(root, c, load_grants(args.grants), phone=phone, mirror=Mirror.from_cfg(cfg), voice=cfg["voice"])
    except models.ModelError as e:
        sys.exit(f"启动不了：{e}")
    with open(os.path.join(root, "stream.pid"), "w") as f:
        f.write(str(os.getpid()))

    def bye(*_):
        s.alive = False
    signal.signal(signal.SIGINT, bye)
    signal.signal(signal.SIGTERM, bye)
    console.info("醒了。流在 %s，已经想过 %d 轮", root, s.s.n)
    s.run()
