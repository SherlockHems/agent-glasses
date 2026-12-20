#!/usr/bin/env python3
"""一条命令看它活得怎么样，数字全部从原始日志现算：

    python3 brain/stream/stats.py [流目录或 stream.jsonl] [--since 2026-12-20T15:00] [--until …] [--json]
"""
import argparse
import collections
import datetime as dt
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from stream.log import hm, read  # noqa: E402


def pct(v, p):
    v = sorted(v)
    return v[min(len(v) - 1, int(p * len(v)))] if v else None


def span(s):
    s = int(s)
    return f"{s // 3600} 小时 {s % 3600 // 60} 分" if s >= 3600 else f"{s // 60} 分 {s % 60} 秒" if s >= 60 else f"{s} 秒"


def summary(path, since=0, until=float("inf")):
    rows = [r for r in read(path) if since <= r["t"] <= until]
    if not rows:
        return {"流": path, "空的": True}
    of = collections.defaultdict(list)
    for r in rows:
        of[r["kind"]].append(r)
    th, wakes, acts = of["thought"], of["wake"], [a for a in of["act"] if a.get("state") != "start"]
    asked = [t["next_wake_s"] for t in th]
    buckets = collections.OrderedDict((n, sum(1 for x in asked if a <= x < b)) for n, a, b in (
        ("1 分钟内", 0, 60), ("1 到 5 分钟", 60, 300), ("5 到 15 分钟", 300, 900), ("15 到 30 分钟", 900, 1800), ("30 到 45 分钟", 1800, 9e9)))
    # 断过 = 重新启动过，或者醒得比自己定的晚两分钟以上（电脑睡着了、卡住了）
    gaps = [f"{hm(r['t'])} 重新启动，断了 {span(r['gap_s'])}" for r in of["start"] if r.get("resumed") or r.get("gap_s")]
    gaps += [f"{hm(r['t'])} 晚醒了 {span(r['late_s'])}" for r in wakes if r.get("late_s", 0) > 120]
    tokens = [(t.get("tok_in") or 0, t.get("tok_out") or 0) for t in th + of["tidy"] + of["glance"]]
    gl = of["glance"]
    asked_g = [g["ms"] / 1000 for g in gl if g["by"] == "model"]
    return {
        "流": path, "从": rows[0]["at"], "到": rows[-1]["at"], "跑了": span(rows[-1]["t"] - rows[0]["t"]),
        "断过": gaps, "收到几条新东西": len(of["event"]), "来源": dict(collections.Counter(e["src"] for e in of["event"]).most_common()),
        "醒了几次": len(wakes), "其中自己定的时间": sum(w["by"] == "timer" for w in wakes), "其中被惊醒": sum(w["by"] == "startled" for w in wakes),
        "其中耳朵说早点看": sum(w["by"] == "nudged" for w in wakes),
        "耳朵判断了几批": len(gl), "判成": {n: sum(g["verdict"] == v for g in gl) for n, v in (("立刻醒", "now"), ("早点醒", "soon"), ("只记着", "note"))},
        "判断没答上来走兜底": sum(g["by"] == "rule" for g in gl),
        "每次判断_秒": {"中位": round(pct(asked_g, .5), 1), "九成以内": round(pct(asked_g, .9), 1), "最长": round(max(asked_g), 1)} if asked_g else {},
        "被什么惊醒": dict(collections.Counter(f"{w['src']}：{w['cause']}" for w in wakes if w["by"] == "startled").most_common()),
        "想了几轮": len(th), "自定间隔_秒": {"最短": min(asked, default=None), "中位": pct(asked, .5), "最长": max(asked, default=None),
                                    "不同的取值": len(set(asked))}, "自定间隔分布": dict(buckets),
        "沉默": sum(t["choice"] == "silent" for t in th), "上镜片": sum(s["to"] == "lens" for s in of["say"]),
        "耳边出声": sum(s["to"] == "ear" for s in of["say"]),
        "动手": dict(collections.Counter(a["do"] for a in acts if a["ok"])), "动手没成": dict(collections.Counter(a["do"] for a in acts if not a["ok"])),
        "想做但没权限": dict(collections.Counter(w["do"] for w in of["want"])),
        "睡前整理": [f"{hm(r['t'])} {r['tomorrow']}" for r in of["tidy"]],
        "模型出错": len(of["error"]), "放慢过": [f"{hm(r['t'])} 第 {r['level']} 档" for r in of["pace"]],
        "每轮耗时_秒": {"中位": round(pct([t["ms"] for t in th], .5) / 1000, 1), "九成以内": round(pct([t["ms"] for t in th], .9) / 1000, 1),
                   "最长": round(max(t["ms"] for t in th) / 1000, 1)} if th else {},
        "token": {"进": sum(a for a, _ in tokens), "出": sum(b for _, b in tokens)}, "花费_美元": round(sum(t.get("usd") or 0 for t in th + of["tidy"] + gl), 4)}


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("path", nargs="?", default=os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "state", "stream"))
    ap.add_argument("--since")
    ap.add_argument("--until")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    path = os.path.join(a.path, "stream.jsonl") if os.path.isdir(a.path) else a.path
    ts = [dt.datetime.fromisoformat(x).timestamp() if x else d for x, d in ((a.since, 0), (a.until, float("inf")))]
    o = summary(path, *ts)
    if a.json:
        return print(json.dumps(o, ensure_ascii=False, indent=1))
    for k, v in o.items():
        if isinstance(v, dict):
            v = "，".join(f"{x} {y}" for x, y in v.items()) or "无"
        elif isinstance(v, list):
            v = "".join("\n    " + x for x in v) or "没有"
        print(f"{k}：{v}")


if __name__ == "__main__":
    main()
