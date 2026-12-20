"""眼睛和耳朵：不重新写，跟着大脑现成的日志走。

另开一个 run.py --walk 或 --resident 连着眼镜，这里盯它写的 brain/logs/<日期>/：
- walk.jsonl 里 type=think 的 see = 眼前的画面，type=hear = 听到的话（主人 / 旁人），type=say = 助手自己说过的
- transcript.jsonl = 场景模式的逐句转写（我 / 对方）
"""
import os
import time

from . import Seen, tail


class Input:
    def __init__(self, c, root):
        self.logs = os.path.expanduser(c.get("logs") or (c.get("brain") or {}).get("store", {}).get("logs_dir") or "")
        self.seen, self.saw, self.first = Seen(root, "glasses"), "", True

    def poll(self, now):
        day, old = time.strftime("%Y-%m-%d", time.localtime(now)), self.first
        self.first = False
        d = os.path.join(self.logs, day)
        if not self.logs or not os.path.isdir(d):
            return
        for o in tail(os.path.join(d, "walk.jsonl"), self.seen, day + "_walk", from_end=old):
            kind = o.get("type")
            if kind == "think" and o.get("see") and o["see"] != self.saw:
                self.saw = o["see"]
                yield {"src": "眼睛", "text": o["see"]}
            elif kind == "hear" and o.get("text"):
                yield {"src": "耳朵", "text": f"{o.get('who') or '有人'}：{o['text']}"}
            elif kind == "say" and o.get("text"):
                yield {"src": "耳朵", "text": f"漫游助手在主人耳边说：{o['text']}", "weight": 0}
        for o in tail(os.path.join(d, "transcript.jsonl"), self.seen, day + "_transcript", from_end=old):
            if o.get("text"):
                yield {"src": "耳朵", "text": f"{ {'我': '主人', '对方': '旁人'}.get(o.get('speaker'), '有人') }：{o['text']}"}
