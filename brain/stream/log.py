"""一条流 = 一个只追加的文件 stream.jsonl。

看到的、想到的、说的、做的、没做成的，每样一行，按时间排。程序没有别的状态：
State 由这些行一行行算出来，活着的时候怎么算，重启后读旧文件也怎么算，所以重启等于接着想。
"""
import collections
import datetime as dt
import json
import os
import threading


def day(t):
    return dt.datetime.fromtimestamp(t).strftime("%Y-%m-%d")


def hm(t, sec=False):
    return dt.datetime.fromtimestamp(t).strftime("%H:%M:%S" if sec else "%H:%M")


class Log:
    def __init__(self, path, clock):
        self.path, self.clock, self.lock, self.state = path, clock, threading.RLock(), State()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        for rec in read(path):
            self.state.apply(rec)

    def add(self, kind, **kw):
        t = self.clock.now()
        rec = {"t": round(t, 3), "at": dt.datetime.fromtimestamp(t).isoformat(timespec="seconds"), "kind": kind, **kw}
        with self.lock:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            self.state.apply(rec)
        return rec


def read(path):
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    yield json.loads(line)
                except ValueError:          # 断电时写了一半的最后一行
                    continue


class State:
    """此刻的它：最近的念头、滚动浓缩、还没看的新东西、下次几点醒。"""

    def __init__(self):
        self.thoughts = collections.deque(maxlen=40)
        self.n = 0                      # 这辈子想过多少轮
        self.unseen = []                # 上一轮之后新来的
        self.heard = self.seen = 0      # 一共收到几条、想过几条。第几条 = 事件的编号 i，重读日志时自己数出来
        self.glanced = 0                # 耳朵判断到第几条了
        self.nudges = []                # 耳朵说该早点醒、还没兑现的
        self.recent = collections.deque(maxlen=30)      # 最近的见闻原文，看过了也留着，好对照前后
        self.today = []                 # 上次整理之后的全部见闻和念头，睡前整理用
        self.digest, self.digest_n = "", 0
        self.planned = 0.0              # 它自己定的（或出错后重试的）时间
        self.next_wake, self.listen_for, self.owner = 0.0, [], "unknown"      # next_wake = 自己定的和耳朵提的，取早的
        self.last_t = self.last_think = self.last_tidy = 0.0
        self.fails = 0
        self.looking = {}               # 正在查、还没回来的资料
        self.spent = {}                 # 日期 → 当天想了几轮、花了多少、说了几句、动了几次手
        self.level = 0                  # 节奏：0 正常，1 放慢，2 到顶
        self.ear_t = collections.deque(maxlen=50)

    def count(self, key, t):
        return self.spent.get(day(t), {}).get(key, 0)

    def _add(self, key, t, v=1):
        d = self.spent.setdefault(day(t), {})
        d[key] = d.get(key, 0) + v

    def plan(self):
        """下次几点醒。出过错就老实等重试，不因为新消息提前去撞。"""
        self.nudges = [g for g in self.nudges if g["upto"] > self.seen]
        self.next_wake = min([self.planned] + [g["t"] + g["in_s"] for g in self.nudges if not self.fails])

    def apply(self, r):
        k, t = r["kind"], r["t"]
        self.last_t = t
        if k == "event":
            self.heard += 1
            r["i"] = self.heard
            self.unseen.append(r)
            self.today.append(r)
            self.recent.append(r)
        elif k == "glance":
            self.glanced = max(self.glanced, r["upto"])
            if r["verdict"] != "note":
                self.nudges.append(r)
                self.plan()
            self._add("glances", t)
            self._add("usd", t, r.get("usd") or 0)
        elif k == "thought":
            self.n, self.last_think, self.fails = r["n"], t, 0
            self.unseen = self.unseen[r["saw"]:]
            self.seen += r["saw"]
            self.thoughts.append({**r, "did": []})
            self.today.append(r)
            self.planned = t + r["next_wake_s"]
            self.plan()
            self.listen_for, self.owner = r["listen_for"], r["owner"]
            if r.get("digest"):
                self.digest, self.digest_n = r["digest"], r["n"]
            self._add("rounds", t)
            self._add("usd", t, r.get("usd") or 0)
        elif k in ("say", "act", "want"):
            if self.thoughts:
                self.thoughts[-1]["did"].append(r)
            self._add(k + "_" + (r["to"] if k == "say" else r["do"]), t)
            if k == "say" and r["to"] == "ear":
                self.ear_t.append(t)
            if r.get("do") == "research":
                if r.get("state") == "start":
                    self.looking[r["text"]] = t
                else:
                    self.looking.pop(r["text"], None)
        elif k == "tidy":
            self.last_tidy, self.today = t, self.today[r.get("saw", len(self.today)):]      # 整理时新来的，留给下一次
            self._add("rounds", t)
            self._add("usd", t, r.get("usd") or 0)
        elif k == "error":
            self.fails += 1
            self.planned = t + r["retry_s"]
            self.plan()
        elif k == "pace":
            self.level = r["level"]
