"""收件箱：<流目录>/inbox/ 是万能入口，什么程序都能往里放。

- 往任意 .jsonl 里追加一行 {"src": "消息", "text": "……"}，就是一件事
- 丢一个 .txt 或 .md 进来，整份算一件事
"""
import os

from . import Seen, tail


class Input:
    def __init__(self, c, root):
        self.dir, self.seen = os.path.expanduser(c.get("dir") or os.path.join(root, "inbox")), Seen(root, "inbox")
        os.makedirs(self.dir, exist_ok=True)

    def poll(self, now):
        for f in sorted(os.listdir(self.dir)):
            p = os.path.join(self.dir, f)
            if f.endswith(".jsonl"):
                for o in tail(p, self.seen, f):
                    if o.get("text"):
                        yield {"src": str(o.get("src") or "消息"), "text": str(o["text"])[:4000]}
            elif f.endswith((".txt", ".md")) and not self.seen.get(f) and now - os.path.getmtime(p) > 1:
                with open(p, encoding="utf-8", errors="replace") as fh:
                    yield {"src": "收件箱", "text": f"{f}：{fh.read()[:4000]}"}
                self.seen.put(f, 1)
