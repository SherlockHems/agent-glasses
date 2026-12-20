"""默认外壳：四角括号 + 标题 + 一条慢慢扫过的细线。"""
import time

from core.page import Skin


class Frame(Skin):
    title = "四角框"
    fps = 4

    def under(self, c, t, page):
        y = 50 + (t * 40) % 290
        c.line(24, y, 456, y, v=0.12, w=1)

    def over(self, c, t, page):
        for x, y, dx, dy in ((14, 14, 1, 1), (466, 14, -1, 1), (14, 366, 1, -1), (466, 366, -1, -1)):
            c.line(x, y, x + 26 * dx, y, v=0.7)
            c.line(x, y, x, y + 26 * dy, v=0.7)
        c.text(40, 24, page.title, size=18, v=0.6)
        c.text(440, 24, time.strftime("%H:%M"), size=18, v=0.6, align="right")
