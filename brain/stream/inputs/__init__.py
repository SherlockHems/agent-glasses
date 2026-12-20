"""信息入口。加一个新入口 = 在这个目录放一个小文件：

    class Input:
        def __init__(self, c, root): ...      # c = 配置里 [stream.inputs.文件名] 那一节，root = 流目录
        def poll(self, now): ...              # 每秒左右被叫一次，有新东西就 yield {"src": 来源, "text": 一句话}
        def standing(self, now): ...          # 可选：每轮都要看一眼的现状，例如接下来的日程
        def close(self): ...                  # 可选

再在配置里写一节 [stream.inputs.文件名]。yield 里还可以带 weight 和 why：0 = 背景，不判断；2 以上 = 一定叫醒（主人睡着时要 3）。不带就交给耳朵判断，见 attention.py。
poll 不要卡住，慢活自己开线程。Seen 帮你记住看到哪儿了，重启不会重来一遍。
"""
import json
import os


class Seen:
    """<流目录>/.seen/ 下的小本子：看到哪儿了、上次长什么样。"""

    def __init__(self, root, name):
        self.dir = os.path.join(root, ".seen", name)
        os.makedirs(self.dir, exist_ok=True)

    def _p(self, key):
        return os.path.join(self.dir, key.replace(os.sep, "_"))

    def get(self, key, default=None):
        try:
            with open(self._p(key), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return default

    def put(self, key, value):
        with open(self._p(key) + ".new", "w", encoding="utf-8") as f:
            json.dump(value, f, ensure_ascii=False)
        os.replace(self._p(key) + ".new", self._p(key))


def tail(path, seen, key, from_end=False):
    """一个只追加的 jsonl 文件：逐行给出新内容，只认写完整的行。from_end = 第一次见到它时从末尾开始，不翻旧账。"""
    if not os.path.exists(path):
        return
    size, pos = os.path.getsize(path), seen.get(key)
    if pos is None:
        pos = size if from_end else 0
        seen.put(key, pos)
    if size < pos:                              # 文件被换掉了，从头看
        pos = 0
    if size == pos:
        return
    with open(path, "rb") as f:
        f.seek(pos)
        for line in f:
            if not line.endswith(b"\n"):
                break
            pos += len(line)
            try:
                o = json.loads(line)
            except ValueError:
                o = None
            if isinstance(o, dict):
                yield o
            seen.put(key, pos)
