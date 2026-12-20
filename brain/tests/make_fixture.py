#!/usr/bin/env python3
"""生成测试照片 fixtures/{scene,sharp,blur}.jpg（全是画出来的合成图）。
需要 Pillow，只在生成时用一次；生成好的 JPG 已经放在 fixtures/ 里。"""
import os

from PIL import Image, ImageDraw, ImageFilter, ImageFont

HERE = os.path.dirname(os.path.abspath(__file__))
FONT = "/System/Library/Fonts/STHeiti Medium.ttc"


def main():
    W, H = 1080, 1920   # 眼镜实拍是 1080×1920 竖图
    im = Image.new("RGB", (W, H), (196, 176, 150))
    d = ImageDraw.Draw(im)
    # 摊位台面
    d.rectangle([0, 1250, W, H], fill=(150, 150, 155))
    for i, (x, col) in enumerate([(80, (200, 120, 110)), (380, (230, 210, 170)), (680, (190, 90, 80))]):
        d.ellipse([x, 1350 + i * 30, x + 300, 1600 + i * 30], fill=col)
    # 价目牌
    d.rectangle([110, 260, 970, 1150], fill=(250, 250, 245), outline=(60, 60, 60), width=8)
    big = ImageFont.truetype(FONT, 88)
    mid = ImageFont.truetype(FONT, 70)
    small = ImageFont.truetype(FONT, 50)
    d.text((300, 300), "今日牛杂", font=big, fill=(180, 30, 30))
    rows = [("和牛小肠", "47.5 元/斤"), ("牛百叶", "32 元/斤"), ("牛筋", "38 元/斤"), ("牛肚", "29 元/斤")]
    for i, (a, b) in enumerate(rows):
        y = 470 + i * 150
        d.text((160, y), a, font=mid, fill=(30, 30, 30))
        d.text((640, y + 10), b, font=small, fill=(30, 30, 30))
    d.text((160, 1060), "小肠为冷冻品 两斤一包", font=small, fill=(90, 90, 90))
    os.makedirs(os.path.join(HERE, "fixtures"), exist_ok=True)
    out = os.path.join(HERE, "fixtures", "scene.jpg")
    im.save(out, "JPEG", quality=80)
    print(out, os.path.getsize(out), "字节")
    # 清晰度判定用的一对：同一张图，一张正常、一张模拟转头时的运动模糊
    tex = im.copy()
    dt = ImageDraw.Draw(tex)
    for y in range(0, H, 24):
        dt.line([0, y, W, y + 40], fill=(90, 80, 70), width=3)
    tex.save(os.path.join(HERE, "fixtures", "sharp.jpg"), "JPEG", quality=70)
    tex.filter(ImageFilter.BoxBlur(22)).save(os.path.join(HERE, "fixtures", "blur.jpg"), "JPEG", quality=70)
    # 和价目牌完全不同的一张：夜里的街口（给「画面变了没有」的判定用）
    st = Image.new("RGB", (W, H), (18, 22, 40))
    ds = ImageDraw.Draw(st)
    ds.polygon([(0, H), (W, H), (640, 1000), (440, 1000)], fill=(70, 72, 80))
    for x0, y0, x1, c in ((0, 300, 420, (60, 52, 90)), (660, 120, W, (40, 70, 100))):
        ds.rectangle([x0, y0, x1, 1250], fill=c)
        for wy in range(y0 + 60, 1150, 130):
            for wx in range(x0 + 40, x1 - 60, 110):
                ds.rectangle([wx, wy, wx + 60, wy + 70], fill=(250, 220, 120) if (wx + wy) % 3 else (30, 30, 50))
    ds.ellipse([470, 180, 610, 320], fill=(240, 240, 220))
    st.save(os.path.join(HERE, "fixtures", "street.jpg"), "JPEG", quality=70)


if __name__ == "__main__":
    main()
