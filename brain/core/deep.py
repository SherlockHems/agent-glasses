"""对话中的慢脑：开思考的快模型，对方每说完一轮想一次。

- 场景里有对话（KTV 开着）时代替 codex 定时轮：对方每说完一句（L0 截句、说话人 = 对方）交一单；新的一单来了，没跑完的旧单作废
  （快模型思考期间每个分块都问 should_stop，旧单当场断；Gemini 不流思考，旧单跑完结果直接丢）。目标一次 ≤ 10 秒
- codex 留给场景小结和无对话时的定时轮：scene._slow_tick 看 conversation_active()（最近 active_window_s 秒有「对方」）就跳过
- 输出（JSON）：deep（镜片最下面一行，≤ 22 个汉字宽：更正 / 补充 / 关键提醒）、directive（新指挥单）、next_q / next_a（对方下一句
  最可能问什么、备答首句）。结果立刻：
  ① deep → Ktv.set_deep（roll 的 deep 字段；眼镜不认 deep 时退进 note 最后一行「◆…」；KTV 进行中也不挡）
  ② 整份 → Prompter.deep（提词 / 续写 / 读局 / 策略线的输入里多一段【慢脑最新判断】）
  ③ directive → QuickReaction.set_directive（【指挥单】换成它；不改拍照策略）+ directives.jsonl（round=deep）
- deep 行和 next_a 过拦编造（对话 / 指挥单 / 档案里没有的数字、人名换 X）
- 花费记进 [budget] 同一本账（超了不调）；每次一条 decisions.jsonl（type=deep：触发、思考毫秒、首字、总耗时、模型、花费、结果、动作）
- 用哪家模型、思考档位见 [deep]（选型数字写在 config.example.toml 里）
"""
import collections
import json
import re
import threading
import time

from . import factguard
from .util import clip_width, iso_now, log

_JSON_RE = re.compile(r"\{.*\}", re.S)


def parse_result(text):
    """模型输出 → dict（容忍前后多余文字、```json 包裹）。解析不了 → None。"""
    t = (text or "").strip()
    m = _JSON_RE.search(t)
    if not m:
        return None
    try:
        o = json.loads(m.group(0))
    except ValueError:
        return None
    if not isinstance(o, dict):
        return None
    return {k: (str(o.get(k) or "").strip()) for k in ("deep", "kind", "directive", "next_q", "next_a")}


def clean_deep(s):
    """去掉模型自带的前缀（深：/ 更正：/ ◆），没内容的（无 / 空 / 暂无）→ 空串。"""
    s = (s or "").strip().lstrip("◆◇·- ").strip()
    s = re.sub(r"^(?:深|慢脑|补充|补|提醒)\s*[：:]\s*", "", s)
    if re.sub(r"\W", "", s) in ("", "无", "暂无", "没有", "空", "无需", "不需要"):
        return ""
    return s


class DeepThinker:
    def __init__(self, cfg, store, prompter, ktv=None, quick=None, budget=None):
        self.cfg = cfg
        self.c = cfg.get("deep") or {}
        self.store, self.prompter, self.ktv, self.quick, self.budget = store, prompter, ktv, quick, budget
        self.hud = None                 # core.hud.Hud：有 hud 的背板包里跑的时候状态字 THINK / LIVE
        self.pack = None
        self.lock = threading.Lock()
        self.gen = 0
        self.running = 0
        self.last = None                # 最近一次成功结果 {t, deep, directive, next_q, next_a, id}
        self.last_other_t = 0.0
        self.stats = collections.Counter()

    # ------------------------------------------------------------ 开关
    def client(self, provider=None):
        """→ (provider, 客户端)。点名的那家没有（没 key / 没配）就用另一家。"""
        p = self.prompter
        if p is None:
            return None, None
        prov = (provider or str(self.c.get("provider", "gemini"))).lower()
        for x in [prov] + [y for y in ("gemini", "fastllm") if y != prov]:
            if x == "fastllm" and p.ds is not None:
                return "fastllm", p.ds
            if x == "gemini" and p.gemini is not None:
                return "gemini", p.gemini
        return None, None

    def enabled(self):
        if not self.c.get("enable", True) or self.prompter is None:
            return False
        if self.ktv is None or not self.ktv.enabled():
            return False                # 只在 KTV 开着时接管（deep 行靠 KTV 的 roll 上镜；KTV 关着时慢脑照旧用 codex）
        return self.client()[1] is not None

    def conversation_active(self, s, now=None):
        """最近 active_window_s 秒里有「对方」说话 = 对话中（codex 定时轮让位）。"""
        if not self.enabled():
            return False
        now = now or time.time()
        win = float(self.c.get("active_window_s", 90))
        if now - self.last_other_t <= win:
            return True
        with s.lock:
            rows = list(s.rows[-30:])
        return any(r.get("speaker") == "对方" and now - (r.get("end") or r.get("t") or 0) <= win for r in rows)

    # ------------------------------------------------------------ 触发
    def on_rows(self, s, rows, owner_known=True):
        """L0 截下的一句：有「对方」（分不清主人声道时含「?」）就交一单。"""
        if not self.enabled():
            return None
        others = ("对方",) if owner_known else ("对方", "?")
        cand = [r for r in rows if r.get("speaker") in others and len(re.sub(r"\W", "", r.get("text") or "")) >=
                int(self.c.get("min_chars", 4))]
        if not cand:
            return None
        self.last_other_t = time.time()
        return self.submit(s, cand[-1], why="other")

    def submit(self, s, row, why="other"):
        if self.budget is not None and not self.budget.usd_ok():
            self.stats["budget"] += 1
            return None
        with self.lock:
            self.gen += 1
            g = self.gen
        threading.Thread(target=self._run, args=(g, s, row, why), name="deep", daemon=True).start()
        return g

    # ------------------------------------------------------------ 输入
    def build_input(self, s, row, now=None):
        from .pipeline import read_profile   # 避免循环导入
        from .sentinel import fmt_rows
        now = now or time.time()
        ctx_s = float(self.c.get("context_s", 240))
        with s.lock:
            rows = [r for r in s.rows if r.get("end", r["t"]) >= now - ctx_s]
        d = self.quick.directive if self.quick is not None else None
        extra = {"kind": getattr(s, "kind", "通用"), "directive": (d or {}).get("directive") or "（暂无）",
                 "profile": read_profile(int(self.c.get("profile_max_chars", 1500))) or "（空）",
                 "lens": self._lens_state()}
        return compose_input(rows, now, row, extra, int(self.c.get("context_max_chars", 4000)), fmt_rows)

    def _lens_state(self):
        k = self.ktv
        if k is None:
            return ""
        out = []
        r = k.round
        if r is not None and r.lines:
            out.append("答案稿：" + " / ".join(r.lines[:8]) + (f"（主人实际说：{r.said[:80]}）" if r.said else ""))
        if k.note:
            out.append("策略线：" + " / ".join(k.note))
        if k.deep:
            out.append("你上次给的深：" + k.deep)
        return "\n".join(out)

    # ------------------------------------------------------------ 一单
    def _run(self, g, s, row, why):
        t0 = time.time()
        rec = {"type": "deep", "id": f"d{time.strftime('%H%M%S')}-{g}", "scene": getattr(s, "id", None), "why": why,
               "heard": ((row or {}).get("text") or "")[:160], "t_trigger": round(t0, 3)}
        with self.lock:
            self.running += 1
        self._status("THINK")
        try:
            ctx = self.build_input(s, row)
            prov, cli = self.client()
            out = self.call(prov, cli, ctx, cancel=lambda: self.gen != g or s.stop.is_set())
            if out.get("errors") and out.get("text") is None and self.c.get("fallback") and self.gen == g and not s.stop.is_set():
                prov2, cli2 = self.client(self.c.get("fallback"))
                if cli2 is not None and cli2 is not cli:
                    rec["fallback_from"] = prov
                    out2 = self.call(prov2, cli2, ctx, cancel=lambda: self.gen != g or s.stop.is_set())
                    out2["errors"] = (out.get("errors") or []) + (out2.get("errors") or [])
                    out, prov = out2, prov2
            rec.update(provider=prov, model=out.get("model"), ms=int((time.time() - t0) * 1000), first_ms=out.get("first_ms"),
                       think_ms=out.get("first_ms"), reasoning_chars=out.get("reasoning_chars"), cost_usd=out.get("cost"),
                       usage=out.get("usage"), errors=out.get("errors"), raw=(out.get("text") or "")[:600])
            if self.gen != g:
                rec["action"] = "superseded"
                return
            res = parse_result(out.get("text"))
            if res is None:
                rec["action"] = "error" if out.get("errors") else "unparsed"
                return
            known = self.prompter._known(s, row) if row and row.get("text") else factguard.Known(ctx)
            deep = clip_width(clean_deep(res["deep"]), int(self.c.get("max_width", 22)))
            if deep and self.prompter.c.get("fact_guard", True):
                gl, notes = factguard.guard_lines([deep], known, (row or {}).get("text") or "")
                if notes:
                    rec["guard"] = notes
                deep = gl[0] if gl else ""
            next_a = res["next_a"]
            if next_a and self.prompter.c.get("fact_guard", True):
                gl, _n = factguard.guard_lines([next_a], known, (row or {}).get("text") or "")
                next_a = gl[0] if gl else ""
            res.update(deep=deep, next_a=next_a, t=time.time(), id=rec["id"])
            rec["result"] = {k: res[k] for k in ("deep", "kind", "directive", "next_q", "next_a")}
            self.last = res
            if self.prompter is not None:
                self.prompter.deep = res
            if res["directive"] and self.quick is not None and self.c.get("set_directive", True):
                d = {"at": iso_now(), "id": rec["id"], "directive": res["directive"], "round": "deep"}
                self.quick.set_directive(d)
                try:
                    self.store.append("directives.jsonl", d)
                except Exception:  # noqa: BLE001
                    pass
            act = "empty"
            if deep and self.ktv is not None:
                act = self.ktv.set_deep(deep, rec)
            rec["action"] = act
            if self.hud is not None:
                self.hud.tele(llm_ms=rec.get("ms"), model=out.get("model"), usage=out.get("usage"))
            log.info("慢脑（%s，%s %.1f 秒）深：%s ｜ 预判：%s → %s", rec["id"], prov, rec["ms"] / 1000, deep or "（无）",
                     res["next_q"] or "-", res["next_a"] or "-")
        except Exception as e:  # noqa: BLE001
            log.exception("慢脑出错：%s", e)
            rec["errors"] = [str(e)[:160]]
            rec["action"] = "error"
        finally:
            with self.lock:
                self.running -= 1
                idle = self.running == 0
            if idle:
                self._status(None)
            self.stats[str(rec.get("action"))] += 1
            rec["at"] = iso_now()
            try:
                self.store.append("decisions.jsonl", {k: v for k, v in rec.items() if v is not None})
            except Exception:  # noqa: BLE001
                pass

    def call(self, prov, cli, ctx, cancel=None):
        """调一次模型（流式收全文）。→ {text, model, first_ms, reasoning_chars, usage, cost, errors}。"""
        p = self.prompter
        system = p.prompt_text(self.c.get("prompt") or "deep.md")
        max_s = float(self.c.get("max_s", 25))
        t0 = time.time()

        def stop(_full):
            return (cancel is not None and cancel()) or time.time() - t0 > max_s

        res = {"text": None, "errors": None, "cost": 0.0}
        try:
            if prov == "fastllm":
                o = cli.stream_text(self.c.get("fast_model") or getattr(cli, "model", ""), system, ctx, temperature=float(self.c.get("temperature", 0.4)),
                                    max_tokens=int(self.c.get("max_tokens", 3000)), timeout=float(self.c.get("timeout_s", 20)),
                                    should_stop=stop, thinking=bool(self.c.get("fast_thinking", True)))
                cost = cli.cost(o.get("usage") or {})
            else:
                o = cli.stream_text(self.c.get("gemini_model") or "gemini-3-flash-preview", system, ctx,
                                    temperature=float(self.c.get("temperature", 0.4)), max_tokens=int(self.c.get("max_tokens", 3000)),
                                    thinking_level=self.c.get("gemini_thinking", "low"), timeout=float(self.c.get("timeout_s", 20)),
                                    should_stop=stop)
                cost = p.price_fn(o.get("usage") or {}) if p.price_fn else 0.0
            res.update(text=o.get("text"), model=o.get("model"), first_ms=o.get("first_ms"), usage=o.get("usage"),
                       reasoning_chars=o.get("reasoning_chars"), stopped=o.get("stopped"), cost=round(cost or 0.0, 7))
            if o.get("stopped") and stop(""):
                res["text"] = None
                res["errors"] = ["作废（新的一轮来了 / 超时）"]
        except Exception as e:  # noqa: BLE001
            res["errors"] = [f"{type(e).__name__}: {e}"[:200]]
            log.warning("慢脑模型（%s）失败：%s", prov, e)
        if self.budget is not None and res.get("cost"):
            self.budget.add_usd(res["cost"], "deep")
        return res

    def _status(self, st):
        h = self.hud
        if h is None or not getattr(h, "active", False):
            return
        if st is None:
            base = ((self.pack.cur.hud or {}) if self.pack is not None else {}).get("status") or "LIVE"
            st = base
        h.push({"status": st})


def compose_input(rows, now, row, extra, max_chars, fmt_rows):
    """慢脑的输入（纯函数）：rows = 最近的转写行，row = 刚说完的那句「对方」（可 None）。"""
    import datetime as _dt
    hist = fmt_rows([r for r in rows if r is not row], now, max_chars) or "（这之前没人说话）"
    last = f"[{row['t'] - now:+.0f}s {row.get('speaker', '?')}] {row['text']}" if row and row.get("text") else "（主人刚答完，等对方开口）"
    dt = _dt.datetime.fromtimestamp(now)
    return (f"【时间】{dt:%H:%M:%S}\n【场景】{extra.get('kind') or '通用'}\n"
            f"【上一份指挥单】{extra.get('directive') or '（暂无）'}\n"
            f"【主人档案】{extra.get('profile') or '（空）'}\n"
            f"【镜片上现在】{extra.get('lens') or '（空）'}\n"
            f"【对话记录】（秒数 = 距现在多久之前；我 = 主人本人，对方 = 别人或外放，? = 分不清）\n{hist}\n"
            f"【刚说完】{last}\n")
