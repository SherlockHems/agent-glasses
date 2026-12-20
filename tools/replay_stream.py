#!/usr/bin/env python3
"""在浏览器里回放一段录下来的意识流。不要钥匙、不要模型、不要眼镜，只用 Python 标准库。

    python3 tools/replay_stream.py [stream.jsonl] [--port 8799] [--max-gap 2.5]

放的是真跑出来的原始日志，默认 docs/sample_stream.jsonl（人物和材料是编的，念头是模型当时真写的）。
内容和时刻一个字没改，只把没事发生的空档压短，所以页面上的钟和倒计时走得飞快。要看它现想，用 brain/run.py --stream。
"""
import argparse
import bisect
import json
import os
import sys
import time
from http.server import ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "hud_mirror"))

import server  # noqa: E402


class Tape:
    """real[i] = 第 i 行在回放开始后几秒出现；两行之间的钟按比例快走。"""

    def __init__(self, path, max_gap):
        with open(path, "rb") as f:
            self.lines = [x for x in f if x.strip()]
        self.t = [json.loads(x)["t"] for x in self.lines]
        self.real = [0.0]
        for a, b in zip(self.t, self.t[1:]):
            self.real.append(self.real[-1] + min(max_gap, max(0.0, b - a)))
        self.t0 = None

    def at(self):
        """→ (现在放到第几行, 那一刻的钟)。第一次有人打开页面才开始走。"""
        self.t0 = self.t0 or time.monotonic()
        s = time.monotonic() - self.t0
        i = bisect.bisect_right(self.real, s)
        if i >= len(self.t):
            return len(self.t), self.t[-1]
        span = self.real[i] - self.real[i - 1]
        return i, self.t[i - 1] + (self.t[i] - self.t[i - 1]) * (s - self.real[i - 1]) / span


class Handler(server.Handler):
    tape = None

    def _stream(self):
        n, now = self.tape.at()
        data = b"".join(self.tape.lines[:n])
        after = self.path.partition("after=")[2]
        after = min(int(after), len(data)) if after.isdigit() else 0
        return self._bytes("application/x-ndjson; charset=utf-8", data[after:], {"X-Next": str(len(data)), "X-Now": "%.3f" % now})


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("file", nargs="?", default=os.path.join(ROOT, "docs", "sample_stream.jsonl"))
    ap.add_argument("--port", type=int, default=8799)
    ap.add_argument("--max-gap", type=float, default=2.5, help="两行之间最多等几秒")
    a = ap.parse_args()
    Handler.tape = Tape(a.file, a.max_gap)
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    srv.daemon_threads = True
    print(f"浏览器打开 http://127.0.0.1:{a.port}/stream.html ，约 {Handler.tape.real[-1]:.0f} 秒放完。重来一遍要重新运行本命令，Ctrl-C 退出", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
