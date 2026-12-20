"""最小例子：大时钟 + 走秒圈。照着改就是你的第一页。"""
import time

from core.page import Page


class Clock(Page):
    title = "时钟"
    fps = 2

    def draw(self, c, t, ctx):
        now = time.localtime(ctx.now())
        sec = now.tm_sec + ctx.now() % 1
        c.arc(240, 190, 150, 0, 360, v=0.2, w=3)
        c.arc(240, 190, 150, 0, sec * 6, v=1.0, w=5)
        c.text(240, 142, time.strftime("%H:%M", now), size=88, align="center")
        c.text(240, 238, time.strftime("%m月%d日 ", now) + "周" + "一二三四五六日"[now.tm_wday], size=24, v=0.6, align="center")
