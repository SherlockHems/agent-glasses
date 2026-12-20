"""NOVA 外壳：两侧各一段刻度弧，像一只比镜片还大的表盘；右边那段走到哪 = 这一分钟过了几秒。中间全留给页面。"""
import math
import os
import time

from core.page import Skin

FONTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "hud_mirror", "static", "skins", "nova", "fonts")
R, A0, A1 = 230, 58, 122          # 弧的半径、起止角（0 = 正上方，顺时针）


class Nova(Skin):
    title = "NOVA"
    fps = 2
    font = os.path.join(FONTS, "NovaCJK-Light.otf")
    num = os.path.join(FONTS, "Jura-Light.ttf")

    def under(self, c, t, page):
        for side in (0, 180):
            c.arc(240, 190, R, A0 + side, A1 + side, v=0.34, w=1.2)
            for i in range(33):
                a, n = math.radians(A0 + side + i * 2), 9 if i % 8 == 0 else 5
                s, k = math.sin(a), -math.cos(a)
                c.line(240 + (R - 5) * s, 190 + (R - 5) * k, 240 + (R - 5 - n) * s, 190 + (R - 5 - n) * k, v=0.54 if n == 9 else 0.2, w=1)

    def over(self, c, t, page):
        a = A0 + (A1 - A0) * (time.time() % 60) / 60
        c.arc(240, 190, R, A0, a, v=1, w=2.2)
        c.circle(240 + R * math.sin(math.radians(a)), 190 - R * math.cos(math.radians(a)), 3.2, fill=True)
        w = c.text(16, 16, page.title, size=19, v=0.78)
        c.line(16, 44, 16 + max(60, w), 44, v=0.54, w=1.2)
        c.text(464, 16, time.strftime("%H:%M"), size=20, v=0.78, align="right", font=self.num)
