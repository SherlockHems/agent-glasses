"""L1 哨兵：规则粗筛 + 便宜快模型复核，决定要不要让快反主动介入。

规则（只看场景转写 transcript 的行）：
- 对方提问：说话人是「对方」（没有主人声道时「?」也算）的句子像问句（带问号、句末吗/呢/么/嘛、或含「是不是 / 能不能 / 你觉得…」）
- 对方连续说太久：「对方」一段话中间停顿都 ≤ monologue_gap_s，累计 ≥ monologue_s（默认 30 秒）；同一段只报一次，
  之后每多说 monologue_repeat_s 再报一次
- 主人指令词：说话人是「我」（或主人声道自己的转写）里出现 command_words 的词 → 主人在对眼镜说话，直接介入（不过模型）；
  说话人分不清（「?」）时，交给快模型判断，免得外放里的一句「提醒我」也触发
命中后用快模型（纯文字小提示词）判「介入 / 不介入 + 原因」。冷却、额度、会议隐私由 scene.py 管。
"""
import os
import re

from .gemini import GeminiError
from .util import BRAIN_DIR, log

PUNCT = " 。，,.!！~～…、\"'“”：:；;"

# whisper（language=zh）有时整句出繁体（例：「最近項目進展怎麼樣」），指令词 / 问句匹配前先把常见繁体字转成简体。
# 只用于匹配，不改转写原文。覆盖指令词表、场景切换词、问句提示词里用到的字和常用高频字。
_T2S = str.maketrans(
    "幫記開會議進換結場關閉沒對覺麼麽樣為時個裡裏兒辦幾號點誰嗎這們甚問題請說話讓應該還過來發現樣經濟錢萬億價買賣"
    "嗎呢麼們員單據稱給從後頭專業務實際學習產聽講寫讀電視錄機紀念禮貌難認識變謝見現環節狀態達標準備時間題"
    "腸貴錶項週連調壓測環備協議會談約與參數據價格當處理設計劃負責類總結論",
    "帮记开会议进换结场关闭没对觉么么样为时个里里儿办几号点谁吗这们什问题请说话让应该还过来发现样经济钱万亿价买卖"
    "吗呢么们员单据称给从后头专业务实际学习产听讲写读电视录机纪念礼貌难认识变谢见现环节状态达标准备时间题"
    "肠贵表项周连调压测环备协议会谈约与参数据价格当处理设计划负责类总结论")


def t2s(text):
    return (text or "").translate(_T2S)

QUESTION_HINTS = ["是不是", "有没有", "能不能", "可不可以", "要不要", "对不对", "行不行", "好不好", "会不会", "算不算",
                  "你觉得", "你看呢", "您看", "怎么样", "怎么看", "如何", "多少", "为什么", "为啥", "什么时候", "哪个", "哪里",
                  "哪儿", "怎么办", "咋办", "几个", "几号", "几点", "谁"]
QUESTION_ENDS = ("吗", "呢", "么", "嘛")

SENTINEL_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "intervene": {"type": "BOOLEAN", "description": "此刻要不要让快反主动往镜片推一条"},
        "reason": {"type": "STRING", "description": "一句话原因（不上镜）"},
        "focus": {"type": "STRING", "description": "介入时快反该往哪个方向说；不介入给空字符串"},
    },
    "required": ["intervene", "reason", "focus"],
    "propertyOrdering": ["intervene", "reason", "focus"],
}


def bare(text):
    return (text or "").strip().strip(PUNCT)


def is_question(text, hints=None):
    t = t2s(text).strip()
    if not t:
        return False
    if "？" in t or "?" in t:
        return True
    b = t.rstrip(PUNCT)
    if b.endswith(QUESTION_ENDS) and len(b) >= 2:
        return True
    return any(h in b for h in (hints or QUESTION_HINTS))


# ------------------------------------------------------------ 提词分流：这句是不是在问主人 / 请主人回应
# 问句规则。在三组没参与调规则的句子上判对 25/30、29/32、56/60，比 is_question 准（20/30、25/32、38/60）。
# 提词按它选系统提示词：是 → prompts/prompter_q.md（没有一般性跳过）；不是 → prompts/prompter_s.md（允许跳过）
_NA_SECOND = ("你", "您", "咱")
_NA_WH = ("什么", "啥", "多少", "哪", "谁", "怎么", "怎样", "为什么", "为啥", "咋", "如何", "几", "多久", "多长", "多大", "多远",
          "多高", "贵姓")
_NA_STRONG = ("你觉得", "您觉得", "你认为", "你看呢", "你怎么看", "您看", "你看是", "你说呢", "你呢", "您呢", "请问", "你的意见",
              "你的看法", "能否", "是否", "可否")
_NA_REQUEST = ("说说", "讲讲", "聊聊", "谈谈", "介绍一下", "介绍介绍", "讲一下", "说一下", "聊一下", "谈一下", "分享一下", "评价一下",
               "解释一下", "表个态", "拍个板", "给个答复", "给个意见", "给个准话")
_NA_NOT_Q = ("什么的", "没什么", "不怎么", "多少有点", "多多少少", "怎么说呢", "谁知道", "几乎")
_NA_NOT_Q2 = ("怎么又",)                     # 「怎么又下雨了」是抱怨
_NA_INDEF = ("什么都", "什么也", "谁都", "谁也", "哪都", "哪儿都", "怎么都", "多少都", "多少也", "几个都")
_NA_EMBED = ("不知道", "不清楚", "不确定", "忘了", "记不清", "想不起", "不记得")
_NA_SELF_TALK = ("来着", "怎么回事", "哪儿去了", "哪去了", "放哪", "我看看", "我想想", "我算算", "我找找", "我查查", "我算一下",
                 "我查一下", "我找一下", "我得想想", "我再想想", "我得算算", "……", "...")
_NA_TAG_END = ("是吧", "对吧", "好吧", "行吧", "是不是", "对不对", "好不好", "行不行", "可以吗")
_NA_ANOTA = re.compile(r"([一-鿿])[不没]\1")                         # 是不是、有没有、来不来
_NA_OFFER = re.compile(r"我(来|帮你|帮您|给你|给您|替你|替您)")        # 「我帮您查询一下」是对方自己要做事
_NA_REPORTED = re.compile(r"(问|说)(我|我们|他|她|他们|她们)")         # 「客户问我们能不能开专票」是转述
_NA_SELF_ANSWER = re.compile(r"(什么|为什么|为啥|怎么|多少|哪|谁)[^，,]*[，,]\s*(其实|因为|原因|就是)")   # 自问自答
_NA_SPLIT = re.compile(r"[。！!；;…]+")
_NA_PUNCT = " 。，,.!！~～…、\"'“”：:；;"


def needs_answer(text):
    """对方这句是不是在问主人 / 请主人回答或做事 → (bool, 命中原因)。只看最后一句（按 。！；… 切，不按逗号切）。"""
    t = t2s(text or "").strip()
    if not t:
        return False, ""
    if "？" in t or "?" in t:
        return True, "问号"
    sents = [x for x in _NA_SPLIT.split(t) if x.strip(_NA_PUNCT)]
    b = (sents[-1] if sents else t).strip(_NA_PUNCT)
    raw_end = t.rstrip(" 。！!；;")
    selftalk = any(m in t for m in _NA_SELF_TALK)
    if _NA_SELF_ANSWER.search(b):
        return False, ""
    b2 = b
    for p in _NA_NOT_Q + _NA_INDEF + _NA_NOT_Q2:
        b2 = b2.replace(p, "")
    second = any(x in b for x in _NA_SECOND)
    if b.endswith(("吗", "么")) and len(b) >= 2:
        return True, "句末吗"
    if b.endswith(_NA_TAG_END):
        return True, "句末" + next(x for x in _NA_TAG_END if b.endswith(x))
    for p in _NA_STRONG:
        if p in b:
            return True, p
    reported = bool(_NA_REPORTED.search(b2))
    m = _NA_ANOTA.search(b2)
    if m and not selftalk and not reported:
        return True, m.group(0)
    if re.search(r"[，,]\s*还是", b2) or (second and "还是" in b2):
        return True, "还是"
    if re.search(r"要不(咱|我们|你)", b2):
        return True, "要不咱们"
    if second and b.endswith(("吧", "呢", "嘛")):
        return True, "你…吧/呢"
    if not _NA_OFFER.search(b2) and (second or re.search(r"(帮我|给我|发我|替我)", b2)) and \
            ("一下" in b2 or "看看" in b2 or any(v in b2 for v in _NA_REQUEST)):
        return True, "请求"
    if second and any(v in b2 for v in _NA_REQUEST):
        return True, "请求"
    if selftalk or reported or raw_end.endswith(("……", "...")):
        return False, ""
    emb = any(e in b2 for e in _NA_EMBED)
    for w in _NA_WH:
        if w in b2 and not emb:
            return True, w
    return False, ""


def find_command(text, words):
    t = re.sub(r"\s+", "", t2s(text))
    for w in words:
        if w and w in t:
            return w
    return None


def monologue_run(rows, speakers=("对方",), gap_s=4.0):
    """最后一段「对方」连续说话 → (起点 t, 时长秒)；最后一句不是对方就 (None, 0)。"""
    run_start, run_end = None, None
    for r in reversed(rows):
        if r.get("speaker") not in speakers:
            break
        end = r.get("end") or r["t"]
        if run_start is not None and run_start - end > gap_s:
            break
        if run_end is None:
            run_end = end
        run_start = r["t"]
    if run_start is None:
        return None, 0.0
    return run_start, max(0.0, run_end - run_start)


class SentinelRules:
    def __init__(self, cfg):
        c = cfg.get("sentinel") or {}
        self.command_words = list(c.get("command_words") or [])
        self.question_hints = list(c.get("question_words") or QUESTION_HINTS)
        self.monologue_s = float(c.get("monologue_s", 30))
        self.monologue_gap_s = float(c.get("monologue_gap_s", 4))
        self.monologue_repeat_s = float(c.get("monologue_repeat_s", 60))
        self.min_question_chars = int(c.get("min_question_chars", 3))
        self._mono = {}          # 段起点 t → 上次报时的时长

    def screen(self, rows, new_rows, owner_utts=(), owner_known=True):
        """rows = 最近一段转写（含 new_rows），new_rows = 上次判断之后新来的行，owner_utts = 主人声道自己转出来的话。
        → 命中列表 [{rule, text, t, ...}]。"""
        hits = []
        others = ("对方",) if owner_known else ("对方", "?")
        seen_cmd = set()
        for r in new_rows:
            sp, txt = r.get("speaker"), r.get("text", "")
            cmd = find_command(txt, self.command_words)
            if cmd and sp in ("我", "?"):
                rule = "command" if sp == "我" else "command?"
                hits.append({"rule": rule, "word": cmd, "text": txt, "t": r["t"], "speaker": sp})
                seen_cmd.add(cmd)
                continue
            if sp in others and len(bare(txt)) >= self.min_question_chars and is_question(txt, self.question_hints):
                hits.append({"rule": "question", "text": txt, "t": r["t"], "speaker": sp})
        for u in owner_utts:
            cmd = find_command(u.get("text", ""), self.command_words)
            if cmd and cmd not in seen_cmd:
                hits.append({"rule": "command", "word": cmd, "text": u["text"], "t": u["t"], "speaker": "我",
                             "src": "owner_asr"})
                seen_cmd.add(cmd)
        start, dur = monologue_run(rows, others, self.monologue_gap_s)
        if start is not None and dur >= self.monologue_s:
            last = self._mono.get(start)
            if last is None or dur - last >= self.monologue_repeat_s:
                self._mono[start] = dur
                hits.append({"rule": "monologue", "t": start, "dur_s": round(dur, 1),
                             "text": " ".join(r["text"] for r in rows if r["t"] >= start)[-200:]})
        if len(self._mono) > 50:
            for k in sorted(self._mono)[:-10]:
                self._mono.pop(k, None)
        return hits


def fmt_rows(rows, now, limit_chars=4000):
    lines = [f"[{r['t'] - now:+.0f}s {r.get('speaker', '?')}] {r['text']}" for r in rows]
    out = "\n".join(lines)
    return out[-limit_chars:] if len(out) > limit_chars else out


def fmt_hit(h):
    if h["rule"] == "question":
        return f"对方提问：「{h['text'][:60]}」"
    if h["rule"] == "monologue":
        return f"对方已连续说了 {h['dur_s']:.0f} 秒"
    if h["rule"] in ("command", "command?"):
        who = "主人" if h["rule"] == "command" else "分不清是谁"
        return f"{who}说了指令词「{h['word']}」：「{h['text'][:60]}」"
    return str(h)


class SentinelJudge:
    """便宜快模型复核：纯文字、小提示词、minimal 思考。"""

    def __init__(self, cfg, gemini):
        self.c = cfg.get("sentinel") or {}
        self.f = cfg["fast"]
        self.gemini = gemini
        with open(os.path.join(BRAIN_DIR, "prompts", "sentinel.md"), encoding="utf-8") as fh:
            self.system = fh.read()

    def models(self):
        m = self.c.get("model") or self.f["model"]
        return [m] + [x for x in self.f.get("fallback_models") or [] if x != m]

    def build_input(self, rows, hits, now, kind, directive, recent_fast):
        d = (directive or {}).get("directive") or "（暂无）"
        watch = ((directive or {}).get("photo_policy") or {}).get("watch")
        rec = "\n".join(f"{r['at']} 镜片：{' / '.join(r['show']) or '（空）'}" for r in recent_fast) or "（无）"
        return (f"【场景】{kind}\n"
                f"【规则命中】\n" + "\n".join("- " + fmt_hit(h) for h in hits) + "\n"
                f"【指挥单】{d}" + (f"\n（慢思考让盯：{watch}）" if watch else "") + "\n"
                f"【最近现场转写】（秒数 = 距现在多久之前；我 = 主人本人，对方 = 其他人或外放，? = 分不清）\n"
                f"{fmt_rows(rows, now) or '（没有）'}\n"
                f"【最近几次快反】\n{rec}\n")

    def judge(self, text):
        """→ dict：intervene、reason、focus、usage、model、ms、raw；模型全挂抛 GeminiError。"""
        errs = []
        for m in self.models():
            try:
                out = self.gemini.generate_json(m, self.system, text, image=None, schema=SENTINEL_SCHEMA,
                                                temperature=float(self.c.get("temperature", 0.2)),
                                                max_tokens=int(self.c.get("max_output_tokens", 512)),
                                                thinking_level=self.f.get("thinking_level"),
                                                timeout=float(self.c.get("timeout_s", 12)))
                obj = out["obj"] if isinstance(out.get("obj"), dict) else {}
                return {"intervene": bool(obj.get("intervene")), "reason": str(obj.get("reason") or "")[:200],
                        "focus": str(obj.get("focus") or "")[:200], "usage": out.get("usage") or {},
                        "model": out.get("model"), "ms": out.get("ms"), "raw": (out.get("raw") or "")[:500]}
            except GeminiError as e:
                errs.append(str(e))
                log.warning("哨兵模型 %s 失败：%s", m, e)
        raise GeminiError("; ".join(errs))
