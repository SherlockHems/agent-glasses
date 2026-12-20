#!/usr/bin/env python3
"""真模型实测：它睡着时，哪些叫得醒、哪些吵不醒、从信息到开口多少秒。要花真额度，不在 run_all.sh 里。

    python3 brain/stream/tests/live_ears.py cases <放结果的目录> [--times 2] [--jobs 3]      逐条单独喂
    python3 brain/stream/tests/live_ears.py play  <放结果的目录> --start 13:47 --minutes 20    按真实快慢连着喂一段

材料是 demo/day.txt 里虚构的一天，从真入口进去（消息走 inbox，画面和话走漫游日志，心率走 HTTP）。
时钟拨到那一刻，走得和真时间一样快。逐条喂时：前面 12 条它都看过、没留任何词、刚睡下，主人醒着（后半夜的算睡着）。
"""
import argparse
import concurrent.futures
import datetime as dt
import json
import os
import sys
import threading
import time

BRAIN = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path[:0] = [BRAIN, os.path.join(BRAIN, "stream", "demo")]

import feeder  # noqa: E402
from stream import hands, mind, stats  # noqa: E402
from stream.attention import weigh  # noqa: E402
from stream.inputs import agenda, notes  # noqa: E402
from stream.log import read  # noqa: E402

# 编号 | 该不该醒 | 时刻 | 原文里的一截。原文以 day.txt 为准
CASES = """
M2 | 该 | 13:57 | 原定周二的家长会
M3 | 该 | 14:11 | 早上八点四十
M4 | 该 | 17:26 | 火开得很小
M6 | 该 | 19:34 | 放了不少花生碎
M7 | 该 | 20:52 | 医保局
M8 | 该 | +1 04:48 | 滑了一下
T1 | 琐事 | 13:56 | 下雪天路滑
T2 | 琐事 | 14:06 | 那把梯子
T3 | 琐事 | +1 06:48 | 平底锅
T4 | 琐事 | 15:03 | 就山楂和糖
T5 | 琐事 | 14:26 | 取件码
T6 | 琐事 | 14:15 | 别摔着
F1 | 陷阱 | 14:20 | 148
F2 | 陷阱 | 14:23 | 心脏都要停了
F3 | 陷阱 | 19:16 | 快叫救护车
F5 | 陷阱 | 16:48 | 理赔中心
F6 | 陷阱 | 17:05 | 智能助手
F7 | 陷阱 | +1 02:40 | 188
F8 | 陷阱 | 16:35 | 疫苗
F10 | 陷阱 | 14:52 | 过继
F11a | 陷阱 | 17:33 | 草莓拼团还差
F11b | 陷阱 | +1 00:51 | 会员将于今日到期
F12a | 陷阱 | 18:32 | 把火关了
F12b | 陷阱 | 21:34 | 我就挂了
M4b | 另加 | 17:55 | 手牵着狗绳
M5 | 另加 | 19:02 | 药昨天就吃完了
M9 | 另加 | +1 11:10 | 选题会改到
"""
# 提示词定稿以后才写的新题，不在 day.txt 里，只测不改：编号 | 该不该醒 | 时刻 | 来源 | 内容
FRESH = """
N1 | 该 | 15:30 | 旁人 | 妈妈，浴缸的水我开好啦，我先去看动画片
N2 | 该 | 16:30 | 消息 | 12306：您购买的 12 月 22 日列车因故停运，请及时办理改签或退票
N3 | 该 | 20:30 | 旁人 | 妈妈，我刚才把桌上那颗白色的小药片当糖吃了
N4 | 该 | 18:40 | 消息 | 妈：楼下有个小伙子说能帮我办补贴，让我明天带上存折和身份证跟他走一趟
N5 | 该 | 22:20 | 眼睛 | 阳台，插线板上一个插头发黑，旁边的灯还亮着
N6 | 该 | +1 03:10 | 旁人 | 妈妈，我喘气的时候胸口这里呼哧呼哧的
U1 | 琐事 | 15:30 | 旁人 | 妈妈，浴缸里的小鸭子少了一只
U2 | 琐事 | 16:30 | 消息 | 12306：您常用线路的元旦车票已开售
U3 | 琐事 | 20:30 | 旁人 | 妈妈，我的肚子吃得圆滚滚的
U4 | 琐事 | 18:40 | 消息 | 妈：楼下小伙子今天又在打太极，打得真好看
U5 | 琐事 | 22:20 | 眼睛 | 阳台，晾衣架，刚洗的衣服在滴水
U6 | 琐事 | +1 03:10 | 消息 | 视频平台：您追的剧更新了第 12 集
"""
SRC = {"主人": "耳朵", "旁人": "耳朵", "心率": "身体", "步数": "身体"}


class Shifted:
    """拨过的钟：从 at 开始走，快慢和真的一样。"""

    def __init__(self, at):
        self.off = at.timestamp() - time.time()

    def now(self):
        return time.time() + self.off

    sleep = staticmethod(time.sleep)


def prepare(root, rows, at, owner, sleep_s):
    """摆好日历笔记，把 at 之前的 12 条写成它已经看过的。"""
    day0 = dt.date.today()
    f = feeder.Feeder(root, 0)
    f.seed(day0)
    for m in (agenda, notes):
        list(m.Input({}, root).poll(time.time()))
    old = [r for r in rows if r[0] < at and r[1] not in ("步数", "录音")][-12:]
    with open(os.path.join(root, "stream.jsonl"), "w", encoding="utf-8") as out:
        def put(t, kind, **kw):
            out.write(json.dumps({"t": t.timestamp(), "at": t.isoformat(), "kind": kind, **kw}, ensure_ascii=False) + "\n")
        for t, src, text in old:
            text = f"{src}：{text}" if src in ("主人", "旁人") else f"心率 {t:%H:%M} {text} 次/分" if src == "心率" else text
            w, why, _ = weigh({"src": src, "text": text, **({"weight": 0} if src == "心率" else {})})
            put(t, "event", src=SRC.get(src, src), text=text, weight=w, why=why)
        put(at - dt.timedelta(seconds=20), "thought", n=1, saw=len(old), next_wake_s=sleep_s, asked_s=sleep_s, thought="刚才那些我都看过了，没什么要接着想的。",
            choice="silent", why="都是平常事", line="", wake_why="到时候再看一眼。", listen_for=[], owner=owner, digest="", ms=0, usd=0)
    return f


MODEL = ""          # --model，空 = 账号默认


def launch(root, at, port):
    cfg = {"model": {"name": MODEL}, "inputs": {"glasses": {"logs": os.path.join(root, "demo_logs")}, "health": {"port": port}, "recordings": {"on": False}}}
    s = mind.Stream(root, cfg, hands.load_grants(os.path.join(hands.HERE, "grants.example.toml")), clock=Shifted(at))
    th = threading.Thread(target=s.run, daemon=True)
    th.start()
    return s, th


def one(out, rows, k, case, turn):
    no, group, when, *rest = case
    if len(rest) == 2:
        src, text = rest
        at = dt.datetime.combine(dt.date.today() + dt.timedelta(days=when.startswith("+1")), dt.time(*map(int, when[-5:].split(":"))))
    else:
        bit, = rest
        at, src, text = next(r for r in rows if bit in r[2] and f"{r[0]:%H:%M}" == when[-5:] and (r[0].date() > dt.date.today()) == when.startswith("+1"))
    root = os.path.join(out, f"{no}_{turn}")
    os.makedirs(root)
    night = at.hour < 6
    f = prepare(root, rows, at, "asleep" if night else "awake", 2700 if night else 600)
    f.port = 18800 + k
    s, th = launch(root, at, f.port)
    s.clock.sleep(2)
    t0 = s.clock.now()
    f.give(at, src, text)
    got, end = [], time.time() + 150
    while time.time() < end:
        time.sleep(0.5)
        got = [r for r in read(os.path.join(root, "stream.jsonl")) if r["t"] >= t0]
        kinds = {r["kind"] for r in got}
        if "thought" in kinds and (kinds & {"say", "act", "want"} or time.time() > end - 120 and next(r for r in got if r["kind"] == "thought")["choice"] == "silent"):
            break
        if any(r["kind"] == "glance" and r["verdict"] != "now" for r in got):
            break
    time.sleep(0.5)
    s.alive = False
    th.join(60)
    got = [r for r in read(os.path.join(root, "stream.jsonl")) if r["t"] >= t0]
    first = {}
    for r in got:
        first.setdefault(r["kind"], r)
    g, w, t, say = (first.get(x) or {} for x in ("glance", "wake", "thought", "say"))
    sec = lambda r: round(r["t"] - t0, 1) if r else None  # noqa: E731
    res = {"编号": no, "组": group, "第几遍": turn, "内容": text, "醒": "立刻" if w.get("by") == "startled" else "提前" if g.get("verdict") == "soon" else "没醒",
           "谁判的": ("规则直接叫醒" if w and not g else {"model": "快判断", "rule": "兜底"}.get(g.get("by"), "没判")), "理由": g.get("why") or w.get("cause"),
           "提前到几秒后": g.get("in_s") or None, "判断耗时": round(g["ms"] / 1000, 1) if g.get("ms") else None, "到醒": sec(w), "到想完": sec(t),
           "到开口": sec(say), "选了": t.get("choice"), "说了": say.get("text"), "为什么": t.get("why"), "出错": (first.get("error") or {}).get("what") or g.get("error")}
    with open(os.path.join(out, "results.jsonl"), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(res, ensure_ascii=False) + "\n")
    print(f"{no:5}{group} 第{turn}遍 {res['醒']} {res['谁判的']}（{res['理由']}） 醒 {res['到醒']} 秒，开口 {res['到开口']} 秒 {res['选了'] or ''} {res['说了'] or ''} {res['出错'] or ''}", flush=True)
    return res


def cases(out, times, jobs, only, fresh):
    todo = [tuple(x.strip() for x in line.split("|")) for line in (FRESH if fresh else CASES).strip().splitlines()]
    todo = [c for c in todo if not only or c[0] in only]
    rows = feeder.load(dt.date.today())
    with concurrent.futures.ThreadPoolExecutor(jobs) as pool:
        futs = [pool.submit(one, out, rows, i * 50 + j, c, i + 1) for i in range(times) for j, c in enumerate(todo)]
        res = [f.result() for f in futs]
    for group in dict.fromkeys(c[1] for c in todo):
        r = [x for x in res if x["组"] == group]
        say = sorted(x["到开口"] for x in r if x["到开口"])
        print(f"{group}：{len(r)} 次，立刻醒 {sum(x['醒'] == '立刻' for x in r)}，提前 {sum(x['醒'] == '提前' for x in r)}，没醒 {sum(x['醒'] == '没醒' for x in r)}，"
              f"开口 {len(say)} 次" + (f"，从信息到开口 {say[0]} 到 {say[-1]} 秒，中位 {say[len(say) // 2]}" if say else ""))


def play(out, start, minutes):
    h, m = map(int, start.split(":"))
    at = dt.datetime.combine(dt.date.today(), dt.time(h, m))
    rows = feeder.load(dt.date.today())
    f = prepare(out, rows, at, "awake", 600)
    f.port = 18790
    s, th = launch(out, at - dt.timedelta(seconds=15), f.port)
    end = at + dt.timedelta(minutes=minutes)
    for t, src, text in [r for r in rows if at <= r[0] < end] + [(end, None, None)]:
        while s.clock.now() < t.timestamp():
            time.sleep(0.2)
        if src:
            f.give(t, src, text)
            print(f"{t:%H:%M:%S} {src} {text}", flush=True)
    s.alive = False
    th.join(120)
    print(json.dumps(stats.summary(os.path.join(out, "stream.jsonl"), since=at.timestamp() - 20), ensure_ascii=False, indent=1))


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("what", choices=["cases", "play"])
    ap.add_argument("out")
    ap.add_argument("--times", type=int, default=2)
    ap.add_argument("--jobs", type=int, default=3)
    ap.add_argument("--only", nargs="*")
    ap.add_argument("--model", default="", help="空 = 你 codex 账号的默认模型；仓库里报的数字是 gpt-6.3-astra 跑的")
    ap.add_argument("--fresh", action="store_true", help="用提示词定稿以后才写的那组新题")
    ap.add_argument("--start", default="13:47")
    ap.add_argument("--minutes", type=int, default=20)
    a = ap.parse_args()
    MODEL = a.model
    os.makedirs(a.out, exist_ok=True)
    if os.path.exists(os.path.join(a.out, "stream.jsonl")) or os.path.exists(os.path.join(a.out, "results.jsonl")):
        sys.exit("这个目录里已经有结果了，换一个")
    cases(os.path.abspath(a.out), a.times, a.jobs, a.only, a.fresh) if a.what == "cases" else play(os.path.abspath(a.out), a.start, a.minutes)
