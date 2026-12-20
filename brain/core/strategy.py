"""策略线：镜片上方 2 行暗字，对话中全程不空。

三个时段（roll 的 note_tag）：
- read（对方说话时）：= 读局「像要问：… / 策略：…」，在 core/ktv.py（渐进转写驱动，约每 1.5 秒最多刷一次）
- next（主人说话时）：「下一步：…（这段答完往哪引）」+「备：他若问 X → 答 Y」。主人一开口刷一次，之后主人还在说就约每
  next_every_s（5 秒）看一次：他新说了 ≥ next_min_new_chars 个字或稿子长了才调模型；出来的意思和镜片上的差不多（相似度 ≥ keep_sim）不刷
- guess（主人说完、等对方时）：「预判：他可能接着问 X」+「备答首句：…」。本轮收住（主人停 1.5 秒）刷一次。
  对方真问到了（他的话和 X 的字对上 ≥ guess_hit_min，且像问句）：备好的「备答首句」直接当答案开头上镜，省一次提词调用
  （Prompter.submit / submit_early 里调 take_guess）
模型：快模型为主、Gemini 补发（同 [prompter]，core/ktv.race）；输入 = 提词同款（指挥单 + 慢脑最新判断 + 档案 + 对话）+ 这一轮的稿子和
主人实际说的；过拦编造；花费记进 [budget] 同一本账（超了不调）。每次一条 decisions.jsonl（type=ktv_strategy）。
"""
import collections
import re
import threading
import time

from . import factguard
from .sentinel import needs_answer
from .util import clip_width, iso_now, log

_HAN_ALNUM = re.compile(r"[㐀-鿿A-Za-z0-9]")
_Q_LEAD = re.compile(r"^(?:他|她|对方)?(?:很)?(?:可能|大概|多半|估计)?(?:会)?(?:接着|还会|再|继续)?(?:问|说|聊|追问)?(?:你)?[：:，, ]*")
_LABEL = re.compile(r"^\s*(预判|备答首句|备答|下一步|备)\s*[：:]\s*")


def bigrams(s):
    cs = _HAN_ALNUM.findall(s or "")
    return {cs[i] + cs[i + 1] for i in range(len(cs) - 1)}


def overlap(q, text):
    """预判的问题 q 有多少落在对方真说的 text 里（q 的相邻两字组被 text 包含的比例）。q 太短（< 3 组）→ 0。"""
    bq = bigrams(q)
    if len(bq) < 3:
        return 0.0
    return len(bq & bigrams(text)) / len(bq)


def note_lines(text):
    """模型输出 → 策略线的行（不折行：一行一个意思，超宽的上镜时再截）。去掉行首的「- 」「1.」，空行不要。"""
    out = []
    for raw in (text or "").replace("\r", "").split("\n"):
        ln = re.sub(r"^\s*(?:[-•*·]|\d+[.、])\s*", "", raw).strip()
        if _HAN_ALNUM.search(ln):
            out.append(ln)
    return out[:2]


_HEADS = {"next": ("下一步", "备"), "guess": ("预判", "备答")}


def well_formed(phase, lines):
    """策略线输出要带本时段的抬头（任一行以「下一步 / 备」或「预判 / 备答」开头）；背板包的提示词也按这个格式写。"""
    heads = _HEADS.get(phase)
    return not heads or any(str(x).startswith(heads) for x in lines or [])


def parse_guess(lines):
    """「预判：他可能接着问合同看哪几条」「备答首句：我主要看三条」→ (问题, 备答首句)。"""
    q = a = ""
    for ln in lines or []:
        m = _LABEL.match(ln)
        if not m:
            continue
        body = ln[m.end():].strip()
        if m.group(1) == "预判":
            q = _Q_LEAD.sub("", body, count=1).strip() or body
        elif m.group(1) in ("备答首句", "备答"):
            a = body
    return q, a


class Strategy:
    def __init__(self, ktv):
        self.ktv = ktv
        self.cfg = ktv.cfg
        self.c = self.cfg.get("strategy") or {}
        self.busy = False
        self.next_round = None          # 最近一次 next 对应的轮
        self.t_next = 0.0
        self.next_units = 0.0           # 上次 next 时主人说到的字数
        self.next_nlines = 0
        self.guess_round = None         # 已经为哪一轮出过预判
        self.guess = None               # {round, t, q, a, lines, hits}
        self.stats = collections.Counter()

    def enabled(self):
        p = self.ktv.prompter
        return bool(self.c.get("enable", True)) and p is not None and (p.ds is not None or p.gemini is not None)

    # ------------------------------------------------------------ 触发（Ktv.tick 每 0.1 秒调一次，锁外）
    def tick(self, s, now):
        if not self.enabled() or self.busy:
            return None
        k = self.ktv
        r = k.round
        if r is None:
            return None
        from .ktv import units
        if r.state == "speaking" and r.t_wearer and self.c.get("next", True):
            said_u = units(r.said)
            if self.next_round != r.id:
                if now - r.t_wearer < float(self.c.get("next_delay_s", 0.3)):
                    return None
                return self._fire(s, r, "next", said_u)
            if now - self.t_next >= float(self.c.get("next_every_s", 5.0)) and \
                    (said_u - self.next_units >= float(self.c.get("next_min_new_chars", 6)) or len(r.lines) != self.next_nlines):
                return self._fire(s, r, "next", said_u)
        elif r.state == "ended" and r.end_reason == "pause" and r.t_wearer and self.guess_round != r.id and \
                self.c.get("guess", True) and not r.hidden:
            if now - (r.t_end or now) > float(self.c.get("guess_max_wait_s", 10.0)):
                self.guess_round = r.id
                return None
            return self._fire(s, r, "guess", units(r.said))
        return None

    def _fire(self, s, r, phase, said_u):
        p = self.ktv.prompter
        if p.budget is not None and not p.budget.usd_ok():
            self.stats["budget"] += 1
            if phase == "guess":
                self.guess_round = r.id
            else:
                self.next_round, self.t_next = r.id, time.time()
            return None
        self.busy = True
        if phase == "next":
            self.next_round, self.t_next, self.next_units, self.next_nlines = r.id, time.time(), said_u, len(r.lines)
        else:
            self.guess_round = r.id
        threading.Thread(target=self._run, args=(s, r, phase), name=f"strategy-{phase}", daemon=True).start()
        return phase

    # ------------------------------------------------------------ 一次调用
    def build_input(self, s, r, phase):
        p = self.ktv.prompter
        base = p.build_input(s, r.row) if r.row.get("text") else ""
        said = r.said or "（还没转写出来）"
        script = "\n".join(r.lines)
        tail = (f"【对方的问题】{r.heard}\n【镜片上的答案稿】（主人照着念的）\n{script}\n"
                f"【主人实际说到】{said}（转写可能有错字）\n")
        if phase == "guess":
            tail += "【现在】主人这段已经答完，停下来等对方开口\n"
        else:
            tail += f"【现在】主人正在说（约念到第 {r.cur + 1} 行）\n"
        return base + tail

    def _run(self, s, r, phase):
        k = self.ktv
        p = k.prompter
        kc = k.k
        rec = {"type": "ktv_strategy", "phase": phase, "round": r.id, "scene": getattr(s, "id", None), "heard": r.heard[:120]}
        t0 = time.time()
        try:
            from .ktv import race, similar_lines
            from .prompter import classify
            name = self.c.get(f"{phase}_prompt") or f"ktv_{phase}.md"
            systems = {"fastllm": p.prompt_text(name), "gemini": p.prompt_text(self.c.get(f"{phase}_prompt_gemini") or name)}
            out = race(p, systems, self.build_input(s, r, phase), max_tokens=int(self.c.get("max_tokens", 96)),
                       temperature=float(p.c.get("temperature", 0.3)), tag=f"策略{phase}")
            txt = out.get("text") or ""
            full = note_lines(txt) if classify(txt) == "prompt" else []
            if full and not well_formed(phase, full):
                rec["bad_format"] = True             # 模型没按格式写（不是「下一步 / 备」「预判 / 备答首句」）：不上镜
                full = []
            if full and p.c.get("fact_guard", True):
                full, notes = factguard.guard_lines(full, k._known(s, r), r.heard)
                if notes:
                    rec["guard"] = notes
            cols = int(kc.get("cols", 20)) - 1
            lines = [clip_width(x, cols) for x in full][:2]
            rec.update(provider=out.get("provider"), model=out.get("model"), cost_usd=out.get("cost"), hedged=out.get("hedged"),
                       errors=out.get("errors"), raw=txt[:160], lines=lines or None,
                       ms=int((time.time() - t0) * 1000),
                       first_ms=int((out["t_first"] - out["t_sent"]) * 1000) if out.get("t_first") and out.get("t_sent") else None)
            if p.hud is not None:
                p.hud.tele(llm_ms=rec.get("first_ms"), model=out.get("model"), usage=out.get("usage"))
            with k.lock:
                cur = k.round
                if not lines:
                    action = "skip"
                elif cur is not r or (phase == "next" and r.state != "speaking") or \
                        (phase == "guess" and (r.state != "ended" or r.hidden)):
                    action = "stale"
                elif k.note and k.note_tag == phase and similar_lines(lines, k.note) >= float(self.c.get("keep_sim", 0.6)):
                    action = "same"
                else:
                    action = "shown"
                    k.set_note_locked(lines, phase, rec, rid=r.id)
                if phase == "guess" and full:
                    q, a = parse_guess(full)
                    if q and a:
                        self.guess = {"round": r.id, "t": time.time(), "q": q, "a": a, "lines": lines, "hits": 0}
                        rec["guess_q"], rec["guess_a"] = q, a
            rec["action"] = action
            if action == "shown":
                k._render(time.time(), force=True)
        except Exception as e:  # noqa: BLE001
            log.exception("策略线（%s）出错：%s", phase, e)
            rec["errors"] = [str(e)[:160]]
            rec["action"] = "error"
        finally:
            self.busy = False
            self.stats[f"{phase}_{rec.get('action')}"] += 1
            rec["at"] = iso_now()
            try:
                k.store.append("decisions.jsonl", rec)
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------ 预判命中
    def take_guess(self, text, now=None, peek=False):
        """对方这句话（截句 / 抢跑转写）是不是被预判问中了。→ {lines, score, q}（命中）或 None。peek = 只看不计数。"""
        g = self.guess
        if not g or not self.c.get("guess_use", True):
            return None
        now = now or time.time()
        if now - g["t"] > float(self.c.get("guess_ttl_s", 90)):
            return None
        sc = overlap(g["q"], text)
        if sc < float(self.c.get("guess_hit_min", 0.5)):
            return None
        if self.c.get("guess_need_question", True) and not needs_answer(text)[0]:
            return None
        from .prompter import wrap_lines
        kc = self.ktv.k
        lines = wrap_lines(g["a"], int(kc.get("cols", 20)), int(kc.get("open_max_lines", 3)))
        if not lines:
            return None
        if peek:
            return {"lines": lines, "score": round(sc, 2), "q": g["q"]}
        g["hits"] += 1
        self.stats["guess_hit"] += 1
        log.info("策略线：预判问中了（%.2f）「%s」→ 备答首句直接上镜：%s", sc, g["q"], " / ".join(lines))
        return {"lines": lines, "score": round(sc, 2), "q": g["q"]}
