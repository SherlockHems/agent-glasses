"""数据页例子：今日一览。数据来自 --data 指的 JSON（缺省用下面的示例），文件一改镜片就跟着变；镜腿短按翻到下一件事。"""
from core.page import Page, ease

DEMO = {"title": "今日一览", "next": ["10:30 项目周会", "12:00 和朋友吃面", "18:30 取修好的自行车"],
        "bars": [{"name": "步数", "now": 6200, "goal": 8000}, {"name": "喝水", "now": 3, "goal": 8}],
        "trend": [62, 64, 61, 66, 70, 68, 73, 71, 76], "trend_name": "心率"}


class Today(Page):
    title = "今日一览"
    fps = 4
    skin = "frame"

    def setup(self, ctx):
        self.i = 0

    def on_tap(self, ctx):
        self.i += 1

    def draw(self, c, t, ctx):
        d = {**DEMO, **(ctx.data or {})}
        k = ease(t / 1.2)                                  # 开场 1.2 秒长出来
        todo = d["next"] or ["没有安排"]
        c.text(40, 62, "接下来", size=18, v=0.5)
        c.text(40, 88, todo[self.i % len(todo)], size=34, max_w=400)
        for n, b in enumerate(d["bars"][:2]):
            y = 160 + n * 52
            c.text(40, y, b["name"], size=20, v=0.7)
            c.text(440, y, f"{b['now']} / {b['goal']}", size=20, v=0.7, align="right")
            c.bar(40, y + 26, 400, 8, k * b["now"] / max(1, b["goal"]))
        c.text(40, 276, d["trend_name"], size=18, v=0.5)
        c.text(40, 298, d["trend"][-1], size=34)
        n = max(2, round(k * len(d["trend"])))
        c.spark(130, 280, 310, 46, d["trend"][:n], v=0.9)
