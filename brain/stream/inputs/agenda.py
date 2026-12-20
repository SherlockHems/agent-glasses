"""日程：盯着 <流目录>/calendar/ 里的 .ics。改了哪一条就报哪一条；接下来两天的安排每轮都给它看。

不做提醒。什么时候该提醒，由它自己看着安排去定。重复日程（RRULE）只认每天、每周两种。
"""
import datetime as dt
import os
import re

from . import Seen


def when(v, tz):
    """20261221T093000、20261221T013000Z、20261221 → 本地时间"""
    v = v.strip()
    if len(v) == 8:
        return dt.datetime.strptime(v, "%Y%m%d")
    t = dt.datetime.strptime(v[:15], "%Y%m%dT%H%M%S")
    return t.replace(tzinfo=dt.timezone.utc).astimezone(tz).replace(tzinfo=None) if v.endswith("Z") else t


def parse(text, tz=None):
    out, cur = [], None
    for line in re.sub(r"\r?\n[ \t]", "", text).splitlines():
        key, _, val = line.partition(":")
        key = key.split(";")[0].upper()
        val = val.replace("\\n", " ").replace("\\,", ",").replace("\\;", ";").strip()
        if line.startswith("BEGIN:VEVENT"):
            cur = {}
        elif line.startswith("END:VEVENT") and cur is not None:
            if "DTSTART" in cur:
                out.append({"uid": cur.get("UID") or cur["DTSTART"] + cur.get("SUMMARY", ""), "start": when(cur["DTSTART"], tz),
                            "end": when(cur["DTEND"], tz) if "DTEND" in cur else None, "title": cur.get("SUMMARY", ""),
                            "where": cur.get("LOCATION", ""), "note": cur.get("DESCRIPTION", ""),
                            "every": (re.search(r"FREQ=(DAILY|WEEKLY)", cur.get("RRULE", "")) or [0, ""])[1]})
            cur = None
        elif cur is not None:
            cur[key] = val
    return out


def show(e):
    end = f"-{e['end']:%H:%M}" if e["end"] else ""
    return (f"{e['start']:%m-%d} 周{'一二三四五六日'[e['start'].weekday()]} {e['start']:%H:%M}{end} {e['title']}"
            + (f" @{e['where']}" if e["where"] else "") + (f"（{e['note']}）" if e["note"] else ""))


class Input:
    def __init__(self, c, root):
        self.dir, self.seen = os.path.expanduser(c.get("dir") or os.path.join(root, "calendar")), Seen(root, "calendar")
        self.stamp, self.events = None, []
        os.makedirs(self.dir, exist_ok=True)

    def poll(self, now):
        files = [os.path.join(self.dir, f) for f in sorted(os.listdir(self.dir)) if f.endswith(".ics")]
        stamp = [(f, os.path.getmtime(f)) for f in files]
        if stamp == self.stamp:
            return
        events = []
        for f in files:
            with open(f, encoding="utf-8", errors="replace") as fh:
                events += parse(fh.read())
        self.events, self.stamp = events, stamp
        old, new = self.seen.get("all"), {e["uid"]: show(e) for e in events}
        if old is None:
            yield {"src": "日程", "text": f"日历里有 {len(new)} 条安排", "weight": 1}
        else:
            for uid in new.keys() | old.keys():
                if new.get(uid) != old.get(uid):
                    yield {"src": "日程", "text": "新加：" + new[uid] if uid not in old else "删掉：" + old[uid] if uid not in new
                           else f"改动：{old[uid]} 变成 {new[uid]}", "weight": 2, "why": "日程变了"}
        self.seen.put("all", new)

    def standing(self, now):
        a = dt.datetime.fromtimestamp(now)
        z, rows = a + dt.timedelta(hours=48), []
        for e in self.events:
            step = {"DAILY": 1, "WEEKLY": 7}.get(e["every"])
            while step and e["start"] < a - dt.timedelta(hours=2):
                e = {**e, "start": e["start"] + dt.timedelta(days=step), "end": e["end"] and e["end"] + dt.timedelta(days=step)}
            if a - dt.timedelta(hours=2) <= e["start"] <= z or e["start"].date() == a.date():
                rows.append((e["start"], show(e)))
        return "接下来两天的日程：\n" + ("\n".join(r for _, r in sorted(rows)) or "（没有）")
