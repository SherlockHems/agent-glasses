"""睡着时的耳朵：一直在听，不等它醒。

每来一批新东西（merge_s 秒内的并成一批），马上由一次便宜的快判断定三选一：
    now 立刻醒    soon 提前到几秒后醒    note 只记进流里
快判断用的是同一套模型接口，提示词在 glance.md。每次判断连同理由、耗时都记进流里，kind = glance。

关键词在这里只干两件事：
- 加速：十万火急的词、它自己留的词、入口自己标了要紧的，不等快判断，直接叫醒
- 兜底：快判断慢了、挂了、答得不像话，按词判；词也认不出的，几分钟后一定让它自己看一眼。宁可多醒一次
只决定醒不醒，不决定说不说。误报没关系，醒来一看是电视里的声音，接着睡就是。
"""
import os
import queue
import re
import threading

from .model import ModelError

DANGER = re.compile(r"着火|起火|冒烟|煤气|燃气|漏水|晕倒|晕过去|摔了|摔倒|流血|过敏|喘不上|呼吸困难|胸口疼|胸闷|救命|救护车|急诊|报警|"
                    r"走丢|不见了|车祸|验证码|转账|汇款")
HURRY = re.compile(r"马上|赶紧|赶快|快点|来不及|迟到|加急|紧急|急事|尽快|截止|改到|改成|取消|推迟|提前|别忘了|说好了|答应")
# 只在快判断指望不上时才用，所以放得很宽：伤人的、丢钱的、误事的，沾边就醒
RISKY = re.compile(r"火|烫|烧|电线|漏|灶|炉|刀|药|疼|痛|晕|摔|滑|跌|血|吐|喘|发烧|医院|医生|坚果|花生|海鲜|走失|孩子呢|门没|"
                   r"银行|卡号|密码|付款|欠|罚|冻结|停用|异常|骗|理赔|中奖|公安|法院|医保|社保|"
                   r"调整|改|延|取消|通知|约|碰头|集合|出发|到期|过期|逾期|今晚|明早|明天|后天|周[一二三四五六日]|[点：:]\s*[一二三四五六七八九十半\d]|几点")
VERDICT = {"type": "object", "additionalProperties": False, "required": ["why", "verdict", "in_s"],
           "properties": {"why": {"type": "string"}, "verdict": {"type": "string", "enum": ["now", "soon", "note"]}, "in_s": {"type": "integer"}}}


def weigh(ev, listen_for=()):
    """→ (要紧程度, 为什么, 是不是不用再判断)。0 背景  1 平常  2 该留神  3 十万火急"""
    text, src = ev["text"], ev["src"]
    if ev.get("weight") is not None:                    # 入口自己知道轻重，例如心率超线
        return ev["weight"], ev.get("why") or src, True
    m = DANGER.search(text)
    if m:
        return 3, m.group(0), True
    for w in listen_for:
        if w and w in text:
            return 2, "它自己留的词：" + w, True
    m = HURRY.search(text)
    if m:
        return 2, m.group(0), False                     # 日常话里太常见，交给快判断
    return 1, "", False


class Attention:
    """规则：哪些直接叫醒，快判断指望不上时怎么办。"""

    def __init__(self, c):
        self.wake_at, self.pile, self.blind_s = c["wake_at"], c["pile"], c["blind_s"]

    def startles(self, ev, unseen, owner, level):
        """这条新东西要不要不等快判断、直接叫醒？→ 原因，或者空。"""
        bar = 3 if owner == "asleep" or level >= 2 else self.wake_at
        if ev["weight"] >= bar and (ev["weight"] >= 3 or ev.get("sure")):
            return ev["why"] or ev["src"]
        if level < 2 and owner != "asleep" and sum(e["weight"] for e in unseen) >= self.pile:
            return f"攒了 {len(unseen)} 条没看"
        return ""

    def fallback(self, batch):
        """快判断没答上来。→ 同样形状的判断"""
        for ev in batch:
            m = DANGER.search(ev["text"]) or HURRY.search(ev["text"]) or RISKY.search(ev["text"])
            if m:
                return {"verdict": "now", "in_s": 0, "why": "耳朵没答上来，按词判：" + m.group(0)}
        return {"verdict": "soon", "in_s": self.blind_s, "why": "耳朵没答上来，过一会儿自己看一眼"}


class Ears:
    """收一条 hear()，到点 tick() 把这一批送去判断，判完的也从 tick() 出来。判断在别的线程里跑，不挡着接着听。"""

    def __init__(self, c, model, background=True):
        self.c, self.model, self.background = c, model, background
        self.lock, self.batch, self.due = threading.Lock(), [], 0.0
        self.running, self.done = 0, queue.SimpleQueue()
        self.fails, self.rest_until = 0, 0.0

    def hear(self, ev, now):
        with self.lock:
            if not self.batch:
                self.due = now + self.c["merge_s"]
            self.batch.append(ev)

    def busy(self):
        return bool(self.batch or self.running)

    def forget(self, upto):
        """它自己马上就要看到的，不用再判断。"""
        with self.lock:
            self.batch = [e for e in self.batch if e["i"] > upto]

    def tick(self, now, prompt, slow=False):
        """→ [(这一批, 判断或 None, 账目)]。slow = 今天判断的次数用完了，攒久一点再判。"""
        with self.lock:
            ready = self.batch and now >= self.due + (self.c["merge_s"] * 9 if slow else 0) and self.running < self.c["parallel"]
            batch, self.batch = (self.batch, []) if ready else ([], self.batch)
        if batch:
            if now < self.rest_until:                   # 连着挂了几次，歇一会儿，这段时间直接按词判
                self.done.put((batch, None, {"error": "快判断在歇着"}))
            else:
                self.running += 1
                text = prompt(batch)
                if self.background:
                    threading.Thread(target=self._judge, args=(batch, text), name="glance", daemon=True).start()
                else:
                    self._judge(batch, text)
        out = []
        while not self.done.empty():
            batch, o, info = self.done.get()
            if info.pop("asked", False):
                self.running -= 1
                self.fails = 0 if o else self.fails + 1
                if self.fails >= 3:
                    self.fails, self.rest_until = 0, now + self.c["rest_s"]
            out.append((batch, o, info))
        return out

    def _judge(self, batch, text):
        try:
            o, info = self.model.ask(os.path.join(os.path.dirname(os.path.abspath(__file__)), "glance.md"), text, VERDICT)
            if o["verdict"] not in ("now", "soon", "note"):
                raise ValueError(f"没这个选项：{o['verdict']}")
            o = {"verdict": o["verdict"], "why": str(o["why"])[:80], "in_s": min(max(int(o["in_s"]), 60), 1800) if o["verdict"] == "soon" else 0}
        except (ModelError, KeyError, TypeError, ValueError) as e:
            o, info = None, {"error": str(e)[:200]}
        except Exception as e:  # noqa: BLE001  耳朵出什么错都要有个交代，否则这一批就没人管了
            o, info = None, {"error": f"{type(e).__name__} {e}"[:200]}
        self.done.put((batch, o, {**info, "asked": True}))
