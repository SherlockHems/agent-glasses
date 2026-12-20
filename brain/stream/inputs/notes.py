"""待办和笔记：盯着 <流目录>/notes/ 里的 .md。多了哪几行、少了哪几行就报哪几行；文件开头一段每轮都给它看。

它只读这里，不改你的笔记。它自己写的东西在 work/ 里。
"""
import difflib
import os

from . import Seen


class Input:
    def __init__(self, c, root):
        self.dir, self.seen = os.path.expanduser(c.get("dir") or os.path.join(root, "notes")), Seen(root, "notes")
        self.show, self.stamp, self.text = c.get("show_chars", 1500), {}, {}
        os.makedirs(self.dir, exist_ok=True)

    def poll(self, now):
        for dp, _, fn in os.walk(self.dir):
            for f in sorted(x for x in fn if x.endswith(".md")):
                p = os.path.join(dp, f)
                name, m = os.path.relpath(p, self.dir), os.path.getmtime(p)
                if self.stamp.get(name) == m:
                    continue
                with open(p, encoding="utf-8", errors="replace") as fh:
                    new = fh.read()
                old = self.seen.get(name)
                self.stamp[name], self.text[name] = m, new
                if old is None:
                    yield {"src": "笔记", "text": f"有一份 {name}，{len(new)} 字", "weight": 1}
                elif old != new:
                    diff = [x for x in difflib.ndiff(old.splitlines(), new.splitlines()) if x[:2] in ("+ ", "- ") and x[2:].strip()]
                    if diff:
                        yield {"src": "笔记", "text": f"{name} 改了：" + " / ".join(diff)[:1500]}
                self.seen.put(name, new)

    def standing(self, now):
        return "\n".join(f"笔记 {n}：\n{t[:self.show]}{'……' if len(t) > self.show else ''}" for n, t in sorted(self.text.items()))
