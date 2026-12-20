#!/usr/bin/env python3
"""喂料：把 day.txt 里虚构的一天，按真实时钟一条条放进意识流的各个入口。独立进程，不和意识流说话。

    python3 brain/stream/demo/feeder.py <流目录> [--health-port 8798]

走的都是真入口：眼睛和耳朵写成漫游模式的 walk.jsonl，消息进 inbox，身体数据走 HTTP 推送，录音用系统的 say 合成一段真的声音。
启动时已经过去的不补放。重启接着放，不会重放。全是编的人和事，没有任何真人数据。
"""
import argparse
import datetime as dt
import json
import os
import random
import shutil
import subprocess
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))


def load(day0):
    """→ [(时刻, 来源, 内容)]，外加按钟点起伏的心率和步数。"""
    rows = []
    with open(os.path.join(HERE, "day.txt"), encoding="utf-8") as f:
        for line in f:
            if "|" not in line or line.startswith("#"):
                continue
            at, src, text = (x.strip() for x in line.split("|", 2))
            d, hm = (1, at[3:]) if at.startswith("+1") else (0, at)
            h, m = map(int, hm.split(":"))
            rows.append((dt.datetime.combine(day0 + dt.timedelta(days=d), dt.time(h, m)), src, text))
    rnd = random.Random(7)
    special = {(0, "14:20"): 148, (0, "14:30"): 141, (0, "18:20"): 96, (0, "19:50"): 104, (1, "02:40"): 188}   # 跑着追狗、表带松了那一下
    t, end = dt.datetime.combine(day0, dt.time(13, 30)), dt.datetime.combine(day0 + dt.timedelta(days=1), dt.time(14, 30))
    while t < end:
        asleep = t.hour < 6 or (t.hour == 23 and t.minute > 35) or (t.hour == 6 and t.minute < 30)
        base = 54 if asleep else 74
        rows.append((t + dt.timedelta(seconds=40), "心率", str(special.get(((t.date() - day0).days, f"{t:%H:%M}"), base + rnd.randint(-5, 7)))))
        if t.minute == 0 and not asleep:
            rows.append((t + dt.timedelta(seconds=45), "步数", str(rnd.randint(1800, 2600) if t.hour in (15, 18) else rnd.randint(60, 420))))
        t += dt.timedelta(minutes=10)
    return sorted(rows, key=lambda r: r[0])


def append(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")


class Feeder:
    def __init__(self, root, port):
        self.root, self.port = root, port

    def seed(self, day0):
        for dp, _, fn in os.walk(os.path.join(HERE, "seed")):
            for f in fn:
                src = os.path.join(dp, f)
                dst = os.path.join(self.root, os.path.relpath(src, os.path.join(HERE, "seed")))
                if os.path.exists(dst):
                    continue
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                with open(src, encoding="utf-8") as a, open(dst, "w", encoding="utf-8") as b:
                    text = a.read()
                    for i in range(3):
                        text = text.replace("{D%d}" % i, (day0 + dt.timedelta(days=i)).strftime("%Y%m%d"))
                    b.write(text)

    def give(self, at, src, text):
        walk = os.path.join(self.root, "demo_logs", f"{at:%Y-%m-%d}", "walk.jsonl")
        if src == "眼睛":
            append(walk, {"type": "think", "see": text})
        elif src in ("主人", "旁人"):
            append(walk, {"type": "hear", "who": src, "text": text})
        elif src == "消息":
            append(os.path.join(self.root, "inbox", "messages.jsonl"), {"src": "消息", "text": text})
        elif src in ("心率", "步数", "睡眠"):
            name, key = {"心率": ("heart_rate", "Avg"), "步数": ("step_count", "qty"), "睡眠": ("sleep_analysis", "value")}[src]
            self.push(name, {"date": f"{at:%Y-%m-%d %H:%M:%S}", key: text if src == "睡眠" else float(text)})
        elif src == "录音":
            name, _, words = text.partition("|")
            self.record(name.strip(), words.strip())

    def push(self, name, row):
        body = {"data": {"metrics": [{"name": name, "units": {"heart_rate": "次/分"}.get(name, ""), "data": [row]}]}}
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/health", json.dumps(body).encode())
        urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=5).close()

    def record(self, name, words):
        d = os.path.join(self.root, "recordings")
        os.makedirs(d, exist_ok=True)
        tmp, dst = os.path.join(self.root, ".rec.wav"), os.path.join(d, name)
        if shutil.which("say"):                     # 只写文件，不出声
            subprocess.run(["say", "-v", "Tingting", "-o", tmp, "--data-format=LEI16@16000", words], check=True, timeout=120)
            os.replace(tmp, dst + ".wav")
        else:
            with open(dst + ".txt", "w", encoding="utf-8") as f:
                f.write(words)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("root")
    ap.add_argument("--health-port", type=int, default=8798)
    ap.add_argument("--seed-only", action="store_true", help="只把日历和笔记摆好就退出")
    a = ap.parse_args()
    root = os.path.abspath(a.root)
    mark = os.path.join(root, "feeder.json")
    if os.path.exists(mark):                        # 重启：接着放，day0 不变
        with open(mark) as f:
            m = json.load(f)
        day0, done = dt.date.fromisoformat(m["day0"]), dt.datetime.fromisoformat(m["done"])
    else:
        day0, done = dt.date.today(), dt.datetime.now()
    f = Feeder(root, a.health_port)
    f.seed(day0)
    if a.seed_only:
        return
    rows = [r for r in load(day0) if r[0] > done]
    print(f"从 {done:%m-%d %H:%M} 开始，还有 {len(rows)} 条，最后一条 {rows[-1][0]:%m-%d %H:%M}" if rows else "这一天已经放完了", flush=True)
    for at, src, text in rows:
        while (wait := (at - dt.datetime.now()).total_seconds()) > 0:
            time.sleep(min(wait, 5))
        try:
            f.give(at, src, text)
            ok = ""
        except Exception as e:  # noqa: BLE001  一条没送到就记下来，接着放下一条
            ok = f"  没送到：{e}"
        print(f"{dt.datetime.now():%m-%d %H:%M:%S} {src} {text}{ok}", flush=True)
        with open(mark, "w") as fh:
            json.dump({"day0": day0.isoformat(), "done": at.isoformat()}, fh)


if __name__ == "__main__":
    main()
