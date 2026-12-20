"""逐句提词：场景模式里「对方」每说完一句、转写出来，立刻用快模型流式判一次。

- 输入（纯文字、不带照片，要快）：慢思考最新指挥单 + 主人档案要点 + 最近推过的提词 + 最近 context_s 秒对话（最后一句标【刚说完】）。
  稳定的部分放前面、对话放最后，方便 Gemini 隐式缓存前缀
- 输出：模型开口就是「跳过」= 不提示（寒暄、没信息）；否则 ≤2 行、每行 ≤16 字的提词。边出字边推镜片快反区（LatestPusher：
  同一时刻最多一个在途显示请求，新的覆盖旧的；每个分句或每 push_every_s 推一次）。只上镜片、不朗读
- 防刷屏：同一句话（转写文字一样）不重复判；跟最近推过的提词一样的不再上镜；太短的话（< min_chars 字，如「嗯」「对」）不调模型；
  新的一句来了、旧的还没出字就放弃旧的（在途最多 max_inflight 个，再多只留最新一个待办，不排队）；
  主人主动要的快反（按镜腿 / 口头指令）上镜后 hold_after_fast_s 秒内提词不上镜，免得盖掉
- 每句一行 decisions.jsonl（type=prompt）：结果（prompt / skip / dup / held / superseded / error / budget）、文字、
  延迟打点 t_speech_end → t_cut → t_asr_done → t_llm_sent → t_llm_first_token → t_first_display_sent → t_display_done（墙钟秒）
  和各段毫秒数；tools/latency_report.py 读它出 p50 / p90
- 模型可插拔：[prompter] provider = fastllm（默认）/ gemini。快模型先发；发出 hedge_after_s（1 秒）
  还没首字、或报错，就补发 Gemini（prompter.model + fast.fallback_models），谁先判出提词谁上镜，另一路停掉。
  gemini_backup = off / nonq / all：同时双发（nonq = 规则判「不是问句」时才加发）；快模型跳过而 Gemini 给了就上 Gemini 的
- 按问句 / 非问句选提示词：sentinel.needs_answer 判【刚说完】是不是在问主人 → fast_prompt_q / fast_prompt_s（Gemini 用
  gemini_prompt_q / gemini_prompt_s，默认都是 prompter.md）；文件改了下一句就生效，不用重启
- 抢跑：scene 在对方停顿约 0.3 秒时先转写、先交 submit_early()；截句确认（confirm_early）前不上镜（early_show = confirm），
  对方接着说了就作废（cancel_early）；记 result = early_cancel
- 拦编造（core/factguard.py）：上镜前把对话 / 指挥单 / 档案里没出现过的数字、时间、人名换成「X」
- 跟读滚动提词（KTV，core/ktv.py，[ktv] enable）：开着时提词不再直接推快反区，而是交给 Ktv.offer（一轮回答的开头），
  按 [ktv] cols 折行；抢跑（对方停顿 0.3 秒）的提词出字就上镜（不等截句确认）；说话中按渐进转写预写的（pre=True）等对方
  停顿 0.3 秒（scene 调 confirm_early）才上镜。主人开口后冻结、续写、滚动都在 core/ktv.py
- 背板包（core/pack.py）：prompt_text 先看当前包里有没有同名覆盖文件（plain 包没有 = 一字不变）
- 慢脑（core/deep.py）的最新结果 self.deep：输入里多一段【慢脑最新判断】（提词 / 续写 / 读局 / 策略线共用 build_input）
- 预判问中（core/strategy.py take_guess）：对方这句被「预判」问中了 → 备好的「备答首句」直接当 KTV 开头上镜，不调模型
  （decisions.jsonl result = guess_hit）
- 有 hud 的背板包：每次提词把真实遥测（转写毫秒 / 首字毫秒 / 模型 / token）推给 hud.tele
"""
import collections
import os
import re
import threading
import time

from . import factguard
from .display import LatestPusher
from .gemini import GeminiError
from .sentinel import fmt_rows, needs_answer
from .util import BRAIN_DIR, clip_width, disp_width, iso_now, log

_NORM_RE = re.compile(r"[\s。，,.!！?？~～…、\"'“”‘’「」『』《》：:；;()【】\[\]*#-]")
_CLAUSE_END = "，。！？；,.!?;\n"


# 模型有时把标签当内容吐出来（真机镜片上出过「提词： / 可以推荐…」「答：有」）：
# 行首的这类「标签 + 冒号」去掉，去掉后空了的行整行不要
_LABELS = ("替身提词", "提词", "提示", "回答", "参考回答", "答", "建议", "建议回答", "可以说", "你可以说", "可说", "话术", "回复",
           "推荐回答", "主人可以说", "追问", "可反问", "反问", "回绝", "问")       # 快模型吐过「追问：」，Gemini 吐过「问：」「回绝：」
_LABEL_RE = re.compile(r"^\s*[【\[(（]?\s*(?:" + "|".join(sorted(map(re.escape, _LABELS), key=len, reverse=True))
                       + r")\s*[】\])）]?\s*[：:]\s*")


def norm(text):
    return _NORM_RE.sub("", text or "")


def strip_label(line):
    """「提词：xxx」→「xxx」；「答：有」→「有」。不带冒号的不动（「建议约朋友」是内容）。"""
    return _LABEL_RE.sub("", line or "", count=1)


def wrap_lines(text, max_w=16, max_lines=2):
    """模型输出 → 镜片行：按换行分，去掉行首标签（提词： / 答： …），单行超宽就折到下一行，最多 max_lines 行，最后一行超了截断加「…」。
    空行、只剩标点的行不要。"""
    lines = []
    for raw in (text or "").replace("\r", "").split("\n"):
        ln = strip_label(raw.strip().lstrip("-•*·").strip()).strip()
        if not norm(ln):
            continue
        while ln:
            if disp_width(ln) <= max_w:
                lines.append(ln)
                break
            cut, w = 0, 0.0
            for i, ch in enumerate(ln):
                cw = 0.5 if ord(ch) < 0x2E80 else 1.0
                if w + cw > max_w:
                    break
                w += cw
                cut = i + 1
            lines.append(ln[:cut])
            ln = ln[cut:].lstrip("，,、。；;：: ")          # 折到下一行时行首的标点不要（快模型偶尔「…空间更大 / 。现在…」）
    if len(lines) > max_lines:
        rest = "".join(lines[max_lines - 1:])
        lines = lines[:max_lines - 1] + [clip_width(rest, max_w)]
    return lines


def classify(full, skip_word="跳过"):
    """流式累计文字 → skip（开口就是「跳过」）/ wait（还看不出来）/ prompt。"""
    t = norm(full)
    if not t:
        return "wait"
    s = norm(strip_label((full or "").lstrip()))
    if s.startswith(skip_word) or t.startswith(skip_word):
        return "skip"
    if not s or skip_word.startswith(s):
        return "wait"                   # 只出了「提词：」/「跳」：再等等
    if "：" not in full and ":" not in full and any(lb.startswith(t) and lb != t for lb in _LABELS) or t in _LABELS:
        return "wait"                   # 「提」「提词」「答」：可能是标签的开头，等冒号或下一个字
    return "prompt"


class _Lane:
    """一句话里的一路模型调用（快模型主发 / Gemini 补发、双发、兜底）。"""

    def __init__(self, name, provider, client, models, system, role):
        self.name, self.provider, self.client, self.models, self.system, self.role = name, provider, client, models, system, role
        self.dec, self.full, self.out, self.model, self.errors = None, "", None, None, []
        self.cost, self.t_start, self.t_first = 0.0, None, None
        self.first = threading.Event()
        self.done = threading.Event()
        self.thread = None

    def summary(self):
        o = self.out or {}
        return {k: v for k, v in {"provider": self.provider, "role": self.role, "model": self.model or (self.models or [None])[0],
                                  "dec": self.dec, "first_ms": o.get("first_ms"), "ms": o.get("ms"),
                                  "cost_usd": round(self.cost, 7) or None, "errors": self.errors or None,
                                  "running": None if self.done.is_set() else True,
                                  "started_ms": None}.items() if v is not None}


class EarlyHandle:
    """抢跑提词的一次：scene 停顿约 0.3 秒时交的半成品（转写已出），截句确认 / 接着说了作废。"""

    def __init__(self, key, pre=False):
        self.key = key
        self.pre = pre                 # 说话中按渐进转写预写的（KTV），等对方停顿才上镜
        self.confirmed = threading.Event()
        self.cancelled = threading.Event()
        self.reason = None
        self.row = None
        self.timing = None
        self.flush = None              # 确认那一刻把缓存的提词推上镜（_one 里设）
        self.lock = threading.Lock()

    def settled(self):
        return self.confirmed.is_set() or self.cancelled.is_set()


class Prompter:
    def __init__(self, cfg, gemini, display, store, budget=None, price_fn=None, pusher=None, fastllm=None):
        self.cfg = cfg
        self.c = cfg.get("prompter") or {}
        self.f = cfg["fast"]
        self.gemini, self.display, self.store, self.budget = gemini, display, store, budget
        self.ds = fastllm               # core.fastllm.FastLLM；None = 只用 Gemini
        self.price_fn = price_fn
        self.pusher = pusher or LatestPusher(display, clear_slow=True)   # 快反区换成提词了，旧快反的慢区更正跟着清掉
        self.quick = None            # QuickReaction：指挥单、主人主动快反的时刻
        self.scene = None            # SceneMode：额度暂停提示
        self.ktv = None              # core.ktv.Ktv：跟读滚动提词（开着时开头交给它上镜）
        self.pack = None             # core.pack.PackManager：背板包的提示词覆盖（None / plain = 不覆盖）
        self.hud = None              # core.hud.Hud：有 hud 的背板包推遥测
        self.deep = None             # core.deep.DeepThinker 最新一次结果 {t, deep, directive, next_q, next_a}
        self._prompts = {}
        self.system = self.prompt_text(self.c.get("gemini_prompt_s") or "prompter.md")   # Gemini 默认提示词
        self._lock = threading.Lock()
        self.gen = 0                 # 每一句递增
        self.shown_gen = 0           # 已经上过镜的最新一句
        self.inflight = 0
        self.pending = None
        self.last_utt = None         # 上一句判过的转写（规整后）
        self.recent = collections.deque(maxlen=int(self.c.get("recent_n", 4)))   # 最近上镜的提词 {t, text, at}
        self.stats = collections.Counter()

    def attach(self, quick=None, scene=None, ktv=None):
        if ktv is not None:
            self.ktv = ktv
        if quick is not None:
            self.quick = quick
        if scene is not None:
            self.scene = scene

    def models(self):
        """Gemini 这一路的模型链（prompter.model → fast.fallback_models）。"""
        m = self.c.get("model") or self.f["model"]
        return [m] + [x for x in self.f.get("fallback_models") or [] if x != m]

    def ktv_on(self):
        return self.ktv is not None and self.ktv.enabled()

    def provider(self):
        p = str(self.c.get("provider") or "gemini").lower()
        return "fastllm" if p == "fastllm" and self.ds is not None else "gemini"

    def warm(self):
        """有人开口：把要用的那家的长连接先建好（后台线程里调）。"""
        if self.provider() == "fastllm":
            self.ds.warm()
            if str(self.c.get("gemini_backup", "off")) != "off" and self.gemini is not None:
                self.gemini.warm()
        elif self.gemini is not None:
            self.gemini.warm()

    def prompt_text(self, name):
        """prompts/ 下的提示词文件（按修改时间缓存：换文件下一句就生效）。读不到退回 prompter.md。"""
        path = name if os.path.isabs(name) else os.path.join(BRAIN_DIR, "prompts", name)
        if self.pack is not None and not os.path.isabs(name):
            over = self.pack.prompt_path(name)      # 背板包里的同名覆盖（plain 包没有）
            if over:
                path = over
        try:
            mt = os.path.getmtime(path)
            hit = self._prompts.get(path)
            if hit and hit[0] == mt:
                return hit[1]
            with open(path, encoding="utf-8") as fh:
                txt = fh.read().rstrip("\n")
            self._prompts[path] = (mt, txt)
            return txt
        except OSError as e:
            if os.path.basename(path) == "prompter.md":
                raise
            log.warning("提词提示词 %s 读不到（%s），用 prompter.md", name, e)
            return self.prompt_text("prompter.md")

    def route(self, text):
        """→ ("q" | "s", 命中原因)。prompter.route_rule = false 时一律 s（单一提示词）。"""
        if not self.c.get("route_rule", True):
            return "s", ""
        q, why = needs_answer(text)
        return ("q" if q else "s"), why

    def system_for(self, provider, route):
        if provider == "fastllm":
            name = self.c.get("fast_prompt_q" if route == "q" else "fast_prompt_s") or ("prompter_q.md" if route == "q" else "prompter_s.md")
        else:
            name = self.c.get("gemini_prompt_q" if route == "q" else "gemini_prompt_s") or "prompter.md"
        return self.prompt_text(name)

    # ------------------------------------------------------------ 入口
    def submit(self, s, row, timing=None):
        """场景 L0 来了一句「对方」的话（已转写、已写 transcript）。立即返回，后台流式判。"""
        timing = dict(timing or {})
        timing.setdefault("t_submit", time.time())
        text = row.get("text") or ""
        key = norm(text)
        base = {"type": "prompt", "scene": getattr(s, "id", None), "utt": row.get("utt"), "speaker": row.get("speaker"),
                "heard": text[:200]}
        pre = self._pre_check(s, key, base, timing)
        if pre is not None:
            return pre
        gh = self._guess_hit(s, row, timing, base, final=True)
        if gh is not None:
            return gh
        self.last_utt = key
        with self._lock:
            self.gen += 1
            g = self.gen
            if self.inflight >= int(self.c.get("max_inflight", 2)):
                if self.pending is not None:
                    og, os_, orow, otim = self.pending
                    self._record(dict(base, utt=orow.get("utt"), heard=orow.get("text", "")[:200], result="superseded",
                                      reason="还没轮到就来了更新的一句"), otim)
                self.pending = (g, s, row, timing)
                return None
            self.inflight += 1
        threading.Thread(target=self._run, args=(g, s, row, timing), name="prompter", daemon=True).start()
        return None

    def _guess_hit(self, s, row, timing, base, final=True):
        """预判问中：备答首句当 KTV 开头上镜，省一次提词调用。没问中 / 没开 KTV → None。"""
        if not self.ktv_on() or getattr(self.ktv, "strategy", None) is None:
            return None
        if self._held() or self._dead(s):
            return None
        hit = self.ktv.strategy.take_guess(row.get("text") or "")
        if not hit:
            return None
        with self._lock:
            self.gen += 1
            g = self.gen
            self.shown_gen = max(self.shown_gen, g)
        self.last_utt = norm(row.get("text") or "")
        lines = hit["lines"]
        kinfo = self.ktv.offer(s, g, lines, final, row=row, timing=timing, src="guess")
        self.recent.append({"t": time.time(), "at": time.strftime("%H:%M:%S"), "lines": lines})
        self.stats["guess_hit"] += 1
        rec = dict(base, result="guess_hit", lines=lines, guess_q=hit.get("q"), guess_score=hit.get("score"), ktv=kinfo,
                   ktv_src="guess", provider=None)

        def fin():                                   # 等上镜时刻（别挡 L0 线程）再记
            t_sh = self.ktv.wait_shown(kinfo.get("round"), float(self.c.get("display_wait_s", 4))) \
                if kinfo.get("action") in ("new", "update", "refresh") else None
            tm = dict(timing or {}, t_first_display_sent=t_sh, t_display_done=t_sh)
            self._record(rec, tm)
        threading.Thread(target=fin, name="prompter-guess", daemon=True).start()
        return rec

    def _pre_check(self, s, key, base, timing):
        if len(key) < int(self.c.get("min_chars", 4)):
            self.stats["short"] += 1
            return self._record(dict(base, result="skip_short", reason=f"太短（{len(key)} 字），不调模型"), timing)
        if key == self.last_utt:
            self.stats["same_utt"] += 1
            return self._record(dict(base, result="skip_same", reason="跟上一句转写一样"), timing)
        t_end, max_age = timing.get("t_speech_end"), float(self.c.get("max_age_s", 6.0))
        if t_end and max_age > 0 and time.time() - t_end > max_age:      # 启动 / 积压时转出来的旧话不再提词
            self.stats["stale"] += 1
            return self._record(dict(base, result="skip_stale", reason=f"说完已 {time.time() - t_end:.1f} 秒，过时不提"), timing)
        if self.budget is not None and not self.budget.usd_ok():
            self.stats["budget"] += 1
            if self.scene is not None:
                self.scene._budget_pause(s, "gemini")
            return self._record(dict(base, result="budget", reason="每小时花费到上限，提词暂停"), timing)
        return None

    def submit_early(self, s, row, timing=None, pre=False):
        """抢跑：对方停顿约 0.3 秒、半句已转写，先调模型。→ EarlyHandle（不调模型时 None）。
        截句后 scene 调 confirm_early（转写一样）或 cancel_early（对方接着说了 / 转写变了）。"""
        timing = dict(timing or {})
        timing.setdefault("t_submit", time.time())
        key = norm(row.get("text") or "")
        if len(key) < int(self.c.get("min_chars", 4)) or key == self.last_utt:
            return None
        if self.budget is not None and not self.budget.usd_ok():
            return None
        if self.ktv_on() and getattr(self.ktv, "strategy", None) is not None and \
                self.ktv.strategy.take_guess(row.get("text") or "", peek=True):
            if not pre:                       # 对方停顿 0.3 秒：预判问中 → 备答首句直接上镜；说话中（pre）先不动，等他停
                self._guess_hit(s, row, timing, {"type": "prompt", "scene": getattr(s, "id", None), "utt": row.get("utt"),
                                                 "speaker": row.get("speaker"), "heard": (row.get("text") or "")[:200],
                                                 "early": True}, final=False)
            return None
        h = EarlyHandle(key, pre=pre)
        with self._lock:
            self.gen += 1
            g = self.gen
        self.stats["pre" if pre else "early"] += 1
        threading.Thread(target=self._run_early, args=(g, s, row, timing, h), name="prompter-early", daemon=True).start()
        return h

    def confirm_early(self, h, row, timing=None):
        """截句确认：这句就是抢跑那句。缓存着的提词立刻上镜；之后的记录用截句后的转写行和时刻。"""
        with h.lock:
            if h.settled():
                return h.confirmed.is_set()
            h.row, h.timing = row, dict(timing or {})
            h.confirmed.set()
            flush = h.flush
        self.last_utt = h.key
        self.stats["early_confirmed"] += 1
        if flush is not None:
            flush()
        return True

    def cancel_early(self, h, reason="对方接着说了"):
        with h.lock:
            if h.settled():
                return False
            h.reason = reason
            h.cancelled.set()
        self.stats["early_cancelled"] += 1
        return True

    def _run(self, g, s, row, timing):
        try:
            self._one(g, s, row, timing)
        except Exception as e:  # noqa: BLE001
            log.exception("提词出错：%s", e)
        finally:
            nxt = None
            with self._lock:
                self.inflight -= 1
                if self.pending is not None:
                    nxt, self.pending = self.pending, None
                    self.inflight += 1
            if nxt is not None:
                threading.Thread(target=self._run, args=nxt, name="prompter", daemon=True).start()

    def _run_early(self, g, s, row, timing, h):
        try:
            self._one(g, s, row, timing, early=h)
        except Exception as e:  # noqa: BLE001
            log.exception("抢跑提词出错：%s", e)

    # ------------------------------------------------------------ 一句
    def build_input(self, s, row, now=None):
        from .pipeline import read_profile   # 避免循环导入
        now = now or time.time()
        d = self.quick.directive if self.quick is not None else None
        dtxt = (d or {}).get("directive") or "（暂无）"
        watch = ((d or {}).get("photo_policy") or {}).get("watch")
        prof = read_profile(int(self.c.get("profile_max_chars", 1500))) or "（空）"
        rec = "\n".join(f"- {x['at']} {' / '.join(x['lines'])}" for x in self.recent) or "（无）"
        ctx_s = float(self.c.get("context_s", 90))
        with s.lock:
            rows = [r for r in s.rows if r.get("end", r["t"]) >= now - ctx_s and r is not row]
        hist = fmt_rows(rows, now, int(self.c.get("context_max_chars", 2500))) or "（这之前没人说话）"
        last = f"[{row['t'] - now:+.0f}s {row.get('speaker', '?')}] {row['text']}"
        return (f"【场景】{getattr(s, 'kind', '通用')}\n"
                f"【指挥单】{dtxt}" + (f"（盯：{watch}）" if watch else "") + "\n" + self.deep_line(now) +
                f"【主人档案】{prof}\n"
                f"【最近推过的提词】\n{rec}\n"
                f"【对话记录】（秒数 = 距现在多久之前；我 = 主人本人，对方 = 别人或外放，? = 分不清）\n{hist}\n"
                f"【刚说完】{last}\n")

    def deep_line(self, now=None):
        """慢脑（core/deep.py）最新判断 → 输入里的一段；没有 / 过期（deep_ttl_s）→ 空串（输入和以前一字不差）。"""
        d = self.deep
        now = now or time.time()
        if not d or now - float(d.get("t") or 0) > float(self.c.get("deep_ttl_s", 120)):
            return ""
        parts = [x for x in (d.get("deep"), ("对方下一句可能问：" + d["next_q"] + (f"（备答：{d['next_a']}）" if d.get("next_a") else ""))
                             if d.get("next_q") else "") if x]
        if not parts:
            return ""
        return f"【慢脑最新判断】（{now - float(d.get('t') or now):.0f} 秒前）" + "；".join(parts) + "\n"

    def _known(self, s, row, now=None):
        """拦编造的「已知」：最近 context_s 秒对话（含这句）+ 指挥单 + 主人档案全文。"""
        from .pipeline import read_profile
        now = now or time.time()
        ctx_s = float(self.c.get("context_s", 90))
        with s.lock:
            rows = [r for r in s.rows if r.get("end", r["t"]) >= now - ctx_s]
        d = self.quick.directive if self.quick is not None else None
        parts = [r.get("text") or "" for r in rows] + [row.get("text") or "", (d or {}).get("directive") or "",
                                                       str(((d or {}).get("photo_policy") or {}).get("watch") or ""),
                                                       read_profile(100000) or ""]
        return factguard.Known("\n".join(parts))

    def _held(self):
        q = self.quick
        if q is None:
            return None
        if q.busy.locked():
            return "主人要的快反正在跑"
        hold = float(self.c.get("hold_after_fast_s", 8))
        if time.time() - getattr(q, "last_user_shown_t", 0.0) < hold:
            return f"主人要的快反刚上镜（{hold:.0f} 秒内不盖）"
        return None

    def _dead(self, s):
        """场景关了 / 摘下眼镜暂停了 / 会议本机模式：这句不再上镜。"""
        if self.scene is None:
            return None
        if getattr(s, "stop", None) is not None and s.stop.is_set():
            return "场景已关"
        if getattr(s, "paused_wear", False):
            return "眼镜摘下，场景暂停"
        if not self.scene.prompter_on(s):
            return "提词已停（会议本机模式或已关）"
        return None

    def _is_recent_dup(self, lines, partial=False):
        t = norm("".join(lines))
        if not t:
            return False
        for x in self.recent:
            r = norm("".join(x["lines"]))
            if t == r or (partial and r.startswith(t)):
                return True
        return False

    def _lane_cost(self, lane):
        u = (lane.out or {}).get("usage") or {}
        if not u:
            return 0.0
        if lane.provider == "fastllm":
            return self.ds.cost(u) if self.ds is not None else 0.0
        return self.price_fn(u) if self.price_fn else 0.0

    def _one(self, g, s, row, timing, early=None):
        owner = f"p{time.strftime('%H%M%S')}-{g}" + ("e" if early is not None else "")
        ctx = self.build_input(s, row)
        ktv = self.ktv if self.ktv_on() else None
        kc = self.cfg.get("ktv") or {}
        maxw = int(kc.get("cols", 20)) if ktv else int(self.cfg["display"]["max_line_width"])
        maxl = int(kc.get("open_max_lines", 3)) if ktv else int(self.cfg["display"]["max_lines"])
        src = ("pre" if getattr(early, "pre", False) else "early") if early is not None else "cut"
        every = float(self.c.get("push_every_s", 0.3))
        skip_word = self.c.get("skip_word", "跳过")
        guard_on = bool(self.c.get("fact_guard", True))
        known = self._known(s, row) if guard_on else None
        heard = row.get("text") or ""
        route, route_why = self.route(heard)
        prov = self.provider()
        gate = early is not None and (getattr(early, "pre", False) or
                                      (ktv is None and str(self.c.get("early_show", "confirm")) == "confirm"))
        st = {"decision": None, "pushed": None, "last_push": 0.0, "held": None, "abandon": None, "owner_lane": None,
              "buffered": None, "guard": None, "recorded": False}
        race = threading.Condition()
        lanes = []

        def newer_shown():
            return self.shown_gen > g

        def show(txt):
            st["pushed"], st["last_push"] = txt, time.time()
            with self._lock:
                self.shown_gen = max(self.shown_gen, g)
            if ktv is not None:
                tm = dict(timing, **{k: v for k, v in ((early.timing or {}) if early is not None else {}).items()
                                     if v is not None})
                st["ktv"] = ktv.offer(s, g, txt.split("\n"), False, row=(early.row if early is not None and early.row else row),
                                      timing=tm, src=src)
            else:
                self.pusher.push(txt, owner)

        def flush_early():                      # 截句确认那一刻：缓存着的半成品提词立刻上镜
            with race:
                txt = st["buffered"]
                if txt and txt != st["pushed"] and not st["abandon"] and not newer_shown():
                    show(txt)

        if early is not None:
            early.flush = flush_early

        def lines_of(full, final=True):
            if guard_on and not final:
                full = factguard.settled_prefix(full)   # 流到一半的「八」「人均1」「老」先不上镜（等「八万」「150」「老王」出全了再判）
            lines = wrap_lines(full, maxw, maxl)
            if guard_on and lines:
                lines, notes = factguard.guard_lines(lines, known, heard)
                if notes and final:
                    st["guard"] = notes
            return lines

        def mk_on_text(lane):
            def on_text(piece, full):
                lane.full = full
                if lane.t_first is None and norm(full):
                    lane.t_first = time.time()
                    lane.first.set()
                dec = classify(full, skip_word)
                lane.dec = dec
                if dec == "skip":
                    with race:
                        race.notify_all()
                if dec != "prompt" or st["abandon"]:
                    return
                with race:
                    if st["owner_lane"] is None:
                        st["owner_lane"] = lane
                        race.notify_all()
                    elif st["owner_lane"] is not lane:
                        return
                st["decision"] = dec
                if early is not None and early.cancelled.is_set():
                    st["abandon"] = "抢跑作废：" + (early.reason or "对方接着说了")
                    return
                if newer_shown():
                    st["abandon"] = "更新的一句已经上镜"
                    return
                dead = self._dead(s)
                if dead:
                    st["abandon"] = dead
                    return
                held = self._held()
                if held:
                    st["held"] = held
                    return
                lines = lines_of(full, final=False)
                if not lines or self._is_recent_dup(lines, partial=True):
                    return
                now = time.time()
                st.setdefault("t_first", now)
                boundary = any(ch in piece for ch in _CLAUSE_END)
                if st["pushed"] is None and st["buffered"] is None:   # 第一次上镜：凑够一个分句或 first_push_chars 个字，最多等 push_every_s
                    ready = boundary or len(norm(full)) >= int(self.c.get("first_push_chars", 6)) or now - st["t_first"] >= every
                else:
                    ready = boundary or now - st["last_push"] >= every
                if ready:
                    txt = "\n".join(lines)
                    with race:
                        if gate and not early.confirmed.is_set():
                            st["buffered"] = txt            # 抢跑：截句确认前先不上镜
                            st["last_push"] = now
                            return
                        if txt != st["pushed"]:
                            show(txt)
            return on_text

        def mk_should_stop(lane):
            def should_stop(full):
                if lane.dec == "skip" or st["abandon"]:
                    return True
                if early is not None and early.cancelled.is_set():
                    st["abandon"] = "抢跑作废：" + (early.reason or "对方接着说了")
                    return True
                ol = st["owner_lane"]
                if ol is not None and ol is not lane:
                    return True                          # 另一路先给了提词
                if lane.role == "hedge" and ol is None and lanes and lanes[0].dec == "skip":
                    return True                          # 主发说跳过：补发的那路不用了
                if st["pushed"] is None and self.gen > g and newer_shown():
                    st["abandon"] = "更新的一句已经上镜"
                    return True
                return False
            return should_stop

        def run_lane(lane):
            lane.t_start = time.time()
            temp = float(self.c.get("temperature", 0.3))
            mt = int(self.c.get("max_output_tokens", 128))
            for m in lane.models:
                try:
                    lane.out = lane.client.stream_text(m, lane.system, ctx, temperature=temp, max_tokens=mt,
                                                       thinking_level=self.f.get("thinking_level"),
                                                       timeout=float(self.c.get("timeout_s", 8)), on_text=mk_on_text(lane),
                                                       should_stop=mk_should_stop(lane))
                    lane.model = m
                    break
                except GeminiError as e:
                    lane.errors.append(str(e)[:200])
                    log.warning("提词模型 %s 失败：%s", m, e)
                    if st["owner_lane"] is lane or st["abandon"]:
                        break
                except Exception as e:  # noqa: BLE001
                    lane.errors.append(f"{type(e).__name__}: {e}"[:200])
                    log.warning("提词模型 %s 出错：%s", m, e)
                    break
            lane.cost = self._lane_cost(lane)
            if self.budget is not None and lane.cost:
                self.budget.add_usd(lane.cost, "prompter")
            if lane.out is not None and lane.dec is None:
                lane.dec = classify(lane.out.get("text") or "", skip_word)
            lane.done.set()
            with race:
                late = st["recorded"]
                race.notify_all()
            if late:                                     # 这句已经记过了（输掉的那路后结束）：补记一笔花费
                try:
                    self.store.append("decisions.jsonl", dict({"type": "prompt_lane", "id": owner, "late": True,
                                                               "scene": getattr(s, "id", None)}, **lane.summary()))
                except Exception:  # noqa: BLE001
                    pass

        def start(lane):
            lanes.append(lane)
            lane.thread = threading.Thread(target=run_lane, args=(lane,), name=f"prompter-{lane.provider}", daemon=True)
            lane.thread.start()

        def gem_lane(role):
            return _Lane("gemini", "gemini", self.gemini, self.models(), self.system_for("gemini", route), role)

        # ---------------- 发
        backup = str(self.c.get("gemini_backup", "off")).lower()
        if self.c.get("gemini_backup_nonq") and backup == "off":
            backup = "nonq"
        hedge_s = float(self.c.get("hedge_after_s", 1.0) or 0)
        if prov == "fastllm":
            start(_Lane("fastllm", "fastllm", self.ds, [self.c.get("fast_model") or getattr(self.ds, "model", "")],
                        self.system_for("fastllm", route), "primary"))
            if self.gemini is not None and (backup == "all" or (backup == "nonq" and route == "s")):
                start(gem_lane("backup"))
        else:
            start(gem_lane("primary"))
        primary = lanes[0]
        t0 = time.time()
        hedged = None
        with race:
            while True:
                ol = st["owner_lane"]
                if ol is not None and ol.done.is_set():
                    break
                if all(x.done.is_set() for x in lanes):
                    if prov == "fastllm" and primary.out is None and self.gemini is not None and \
                            not any(x.provider == "gemini" for x in lanes) and not st["abandon"]:
                        hedged = "error"                 # 快模型报错：换 Gemini
                        start(gem_lane("fallback"))
                        continue
                    break
                if ol is None and primary.done.is_set() and primary.dec == "skip" and \
                        all(x.done.is_set() or x.role == "hedge" for x in lanes):
                    break                                # 主发说跳过，只剩补发的 → 不等了
                now = time.time()
                if prov == "fastllm" and hedge_s > 0 and hedged is None and not primary.first.is_set() and \
                        not primary.done.is_set() and self.gemini is not None and \
                        not any(x.provider == "gemini" for x in lanes) and now - t0 >= hedge_s and not st["abandon"]:
                    hedged = "slow"                      # 快模型 1 秒没首字：补发 Gemini
                    self.stats["hedged"] += 1
                    start(gem_lane("hedge"))
                    continue
                wait = 0.05
                if prov == "fastllm" and hedged is None and not primary.first.is_set():
                    wait = max(0.005, min(wait, hedge_s - (now - t0)))
                race.wait(wait)

        ol = st["owner_lane"]
        decider = ol or next((x for x in lanes if x.out is not None and x.dec == "skip"), None) or \
            next((x for x in lanes if x.out is not None), None)
        out = (decider.out if decider is not None else None) or ({"text": ol.full} if ol is not None else None)
        errs = [e for x in lanes for e in x.errors]
        # ---------------- 抢跑：等截句确认 / 作废
        if early is not None:
            if not early.settled():
                early.confirmed.wait(float(self.c.get("early_wait_s", 3.0)))
            if not early.confirmed.is_set():
                if not early.cancelled.is_set():
                    self.cancel_early(early, "等截句确认超时")
                st["abandon"] = st["abandon"] or "抢跑作废：" + (early.reason or "对方接着说了")
            else:
                row = early.row or row
                timing = dict(timing, **{k: v for k, v in (early.timing or {}).items() if v is not None})
                if st["buffered"] and st["pushed"] is None and not st["abandon"]:
                    flush_early()
        base = {"type": "prompt", "id": owner, "scene": getattr(s, "id", None), "utt": row.get("utt"),
                "speaker": row.get("speaker"), "heard": (row.get("text") or "")[:200], "route": route,
                "route_why": route_why or None, "provider": (decider.provider if decider else prov),
                "hedged": hedged, "early": True if early is not None else None,
                "lanes": [x.summary() for x in lanes] if len(lanes) > 1 else None}
        timing["t_llm_sent"] = primary.t_start
        first_lane = ol or decider
        if first_lane is not None and first_lane.t_first is not None:
            timing["t_llm_first_token"] = first_lane.t_first
        if out is None:
            self.stats["error"] += 1
            with race:
                st["recorded"] = True
            return self._record(dict(base, result="error", errors=errs, context_chars=len(ctx)), timing)
        cost = sum(x.cost for x in lanes)
        full = out.get("text") or ""
        dec = classify(full, skip_word)
        lines = lines_of(full) if dec == "prompt" else []
        first_ms = int((first_lane.t_first - primary.t_start) * 1000) if first_lane is not None and \
            first_lane.t_first and primary.t_start else None
        rec = dict(base, model=(decider.model if decider else None), usage=out.get("usage"), cost_usd=round(cost, 7),
                   llm_ms=out.get("ms"), first_ms=first_ms, raw=full[:300], stopped=out.get("stopped"),
                   context_chars=len(ctx), errors=errs or None, guard=st["guard"])
        with race:
            st["recorded"] = True
        if early is not None and not early.confirmed.is_set():
            self.stats["early_wasted_calls"] += len(lanes)
            return self._record(dict(rec, result="early_cancel", reason=st["abandon"], lines=lines or None), timing)
        if dec != "prompt" or not lines:
            self.stats["skip"] += 1
            return self._record(dict(rec, result="skip", reason="模型说跳过" if dec == "skip" else "模型没给内容"), timing)
        if st["abandon"]:
            self.stats["superseded"] += 1
            return self._record(dict(rec, result="superseded", reason=st["abandon"], lines=lines), timing)
        if st["held"] and st["pushed"] is None:
            self.stats["held"] += 1
            return self._record(dict(rec, result="held", reason=st["held"], lines=lines), timing)
        if st["pushed"] is None and self._is_recent_dup(lines):
            self.stats["dup"] += 1
            return self._record(dict(rec, result="dup", reason="跟最近推过的提词一样", lines=lines), timing)
        if newer_shown() and st["pushed"] is None:
            self.stats["superseded"] += 1
            return self._record(dict(rec, result="superseded", reason="更新的一句已经上镜", lines=lines), timing)
        dead = self._dead(s)
        if dead:
            self.stats["dropped"] += 1
            return self._record(dict(rec, result="dropped", reason=dead, lines=lines), timing)
        final = "\n".join(lines)
        with self._lock:
            self.shown_gen = max(self.shown_gen, g)
        if ktv is not None:
            kinfo = ktv.offer(s, g, lines, True, row=row, timing=timing, src=src)
            if (st.get("ktv") or {}).get("action") == "new" and kinfo.get("action") == "update":
                kinfo = dict(kinfo, action="new")
            t_sh = ktv.wait_shown(kinfo.get("round"), float(self.c.get("display_wait_s", 4))) \
                if kinfo.get("action") in ("new", "update", "refresh") else None
            inf = {"first_sent": t_sh, "done": t_sh, "sends": None}
        else:
            self.pusher.push(final, owner, final=True)
            inf = self.pusher.wait_final(owner, timeout=float(self.c.get("display_wait_s", 4)))
        timing["t_first_display_sent"] = inf.get("first_sent")
        timing["t_display_done"] = inf.get("final_done") or inf.get("done")
        self.recent.append({"t": time.time(), "at": time.strftime("%H:%M:%S"), "lines": lines})
        self.stats["prompt"] += 1
        if early is not None:
            self.stats["early_shown"] += 1
        self.pusher.forget()
        log.info("提词 %s：%s（对方：%s）%s%s 首字 %s ms，说完到上镜 %s", owner, " / ".join(lines), (row.get("text") or "")[:30],
                 base["provider"], "（抢跑）" if early is not None else "", first_ms,
                 _fmt_s(timing.get("t_speech_end"), timing.get("t_first_display_sent")))
        return self._record(dict(rec, result="prompt", lines=lines, sends=inf.get("sends"),
                                 ktv=kinfo if ktv is not None else None, ktv_src=src if ktv is not None else None,
                                 first_display_via="early" if early is not None else "cut",
                                 superseded_on_lens=inf.get("superseded") or None), timing)

    # ------------------------------------------------------------ 记录
    def _record(self, rec, timing):
        rec = {k: v for k, v in dict(rec).items() if v is not None or k in ("result",)}
        rec.setdefault("at", iso_now())
        t = {k: round(v, 3) for k, v in (timing or {}).items() if isinstance(v, (int, float)) and k.startswith("t_")}
        rec["t"] = t
        rec["lat_ms"] = latency_ms(t)
        for k in ("cut_reason", "utt_dur_s", "voiced_s", "asr_ms", "audio_ctx", "src", "asr_queue_ms", "asr_via", "vad",
                  "thr_dbfs", "floor_dbfs", "asr_reused", "partials", "early_fired"):
            if timing and timing.get(k) is not None:
                rec[k] = timing[k]
        try:
            self.store.append("decisions.jsonl", rec)
        except Exception as e:  # noqa: BLE001
            log.warning("记提词失败：%s", e)
        if self.hud is not None and rec.get("result") == "prompt":
            self.hud.tele(asr_ms=rec.get("asr_ms"), llm_ms=rec.get("first_ms"), model=rec.get("model"), usage=rec.get("usage"))
        lvl = log.info if rec.get("result") in ("prompt", "error") else log.debug
        lvl("提词判断 %s：%s%s", rec.get("result"), rec.get("reason") or " / ".join(rec.get("lines") or []),
            f"（{rec.get('heard', '')[:24]}）")
        return rec


SEGMENTS = [("speech_end→early", "t_speech_end", "t_early"), ("speech_end→cut", "t_speech_end", "t_cut"),
            ("cut→asr", "t_cut", "t_asr_done"), ("speech_end→asr", "t_speech_end", "t_asr_done"),
            ("asr→llm_sent", "t_asr_done", "t_llm_sent"), ("llm_sent→first_token", "t_llm_sent", "t_llm_first_token"),
            ("first_token→display_sent", "t_llm_first_token", "t_first_display_sent"),
            ("display_sent→done", "t_first_display_sent", "t_display_done"),
            ("speech_end→first_display", "t_speech_end", "t_first_display_sent"),
            ("speech_end→display_done", "t_speech_end", "t_display_done")]


def latency_ms(t):
    out = {}
    for name, a, b in SEGMENTS:
        if t.get(a) is not None and t.get(b) is not None:
            out[name] = int(round((t[b] - t[a]) * 1000))
    return out


def _fmt_s(a, b):
    return f"{b - a:.2f} 秒" if a is not None and b is not None else "?"
