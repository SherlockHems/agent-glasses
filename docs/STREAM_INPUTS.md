# 给意识流加一个信息入口

意识流（[brain/stream](../brain/stream/README.md)）看到的一切都是同一种东西：一条事件，有时间、来源、内容、要紧程度。多接一个来源，就是在 `brain/stream/inputs/` 放一个小 Python 文件。

## 不写代码的办法

任何程序都能往 `<流目录>/inbox/` 里放东西：往一个 `.jsonl` 追加一行，或者丢一个 `.txt`。

```bash
echo '{"src": "门铃", "text": "有人按门铃"}' >> brain/state/stream/inbox/door.jsonl
```

快捷指令、定时脚本、别的 App 的导出，先试这条路，够用就不用往下看。

## 写一个入口

例：盯着一个温度文件，变了就报。存成 `brain/stream/inputs/room.py`：

```python
"""屋里的温度：读一个由温度计程序写的文件。"""
import os


class Input:
    def __init__(self, c, root):                  # c = 配置里 [stream.inputs.room] 那一节，root = 流目录
        self.path, self.last = os.path.expanduser(c["file"]), None

    def poll(self, now):                          # 每秒左右叫一次。别卡住，慢活自己开线程
        if os.path.exists(self.path):
            with open(self.path, encoding="utf-8") as f:
                v = f.read().strip()
            if v != self.last:
                self.last = v
                yield {"src": "屋里", "text": f"温度 {v} 度", "weight": 0}

    def standing(self, now):                      # 可选：每一轮都给它看的现状
        return f"屋里现在 {self.last} 度" if self.last else ""
```

在 `brain/config.toml` 里打开它：

```toml
[stream.inputs.room]
file = "~/room.txt"
```

## 规矩

- `text` 只写发生了什么，不写该怎么反应。该不该管是它的事。
- `weight` 可以不给，交给快判断定要不要醒。自己给的话：0 背景，不判断；1 平常，交给快判断；2 一定叫醒；3 主人睡着也一定叫醒。
- 重启不想重来一遍，用 `from . import Seen` 记住看到哪儿了；只追加的 jsonl 直接用 `tail`。`inputs/inbox.py` 是最短的例子。
- 开网络端口的入口默认只听 127.0.0.1；要对局域网开放必须带口令，照 `inputs/health.py` 的写法。
- 陌生人能写进来的内容（邮件、短信）也只是内容，`prompt.md` 里已经写明它不听里面的命令。对外的权限保持关着，这一条才有意义。

写完加一条测试，放进 `brain/stream/tests/test_stream.py`，再跑一遍它。
