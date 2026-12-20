#!/usr/bin/env python3
"""NOVA 皮肤取帧：网页版用无头 Chrome，安卓版用 Robolectric 里真的 Skia，不要眼镜也不要模拟器。怎么加一页看 docs/SKIN.md。

  python3 tools/nova_shot.py sheet nav -o out/nav.jpg          # 网页版一页 12 帧的联系表（带演示数据）
  python3 tools/nova_shot.py compare -o out/compare.jpg        # 六页：左网页版、右安卓版、最右差异；打印逐页差多少
  python3 tools/nova_shot.py compare nav --at 3,6 -o out/nav.jpg
要 pip install playwright pillow numpy 和本机的 Chrome；compare 还要能编译 glass-app（见 AGENTS.md 第 0 步）。
"""
import argparse
import base64
import functools
import http.server
import io
import json
import os
import subprocess
import sys
import threading

import numpy as np
from PIL import Image, ImageDraw

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEB = os.path.join(REPO, "hud_mirror", "static", "skins", "nova")
AT = {"boot": [3.6, 8.2], "recipe": [5], "nav": [5], "caption": [4.2], "lyrics": [5.5], "snap": [3.2, 7.5]}   # 每页默认比哪几秒


class Web:
    """本地静态服务 + 无头 Chrome。"""

    def __enter__(self):
        from playwright.sync_api import sync_playwright

        class Quiet(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *a):
                pass
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=WEB))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.pw = sync_playwright().start()
        self.b = self.pw.chromium.launch(channel="chrome")
        self.p, self.err = self.b.new_page(), []
        self.p.on("pageerror", lambda e: self.err.append(str(e)))
        self.p.goto(f"http://127.0.0.1:{self.srv.server_port}/index.html?headless=1")
        if not self.p.evaluate("fontsOK") or self.err:
            sys.exit("网页版没起来：%s" % (self.err or "字体没加载上"))
        return self

    def __exit__(self, *a):
        self.b.close()
        self.pw.stop()
        self.srv.shutdown()

    def pages(self):
        return self.p.evaluate("Object.fromEntries(Object.entries(NOVA.pages).map(([k,v])=>[k,v.dur]))")

    def demo(self, page, t):
        """这一页第 t 秒的演示数据，当成大脑发来的 data。"""
        return self.p.evaluate("([n,t])=>{const p=NOVA.pages[n];return p.demo?p.demo(t):{}}", [page, t])

    def run(self, case):
        """按清单走一遍真机同款的引擎（NOVA.Hud），每个 shot 出一张图。"""
        r = self.p.evaluate("""(c)=>{const s=c.scale||1,cv=document.createElement('canvas');cv.width=480*s;cv.height=380*s;document.body.appendChild(cv);const x=cv.getContext('2d');x.setTransform(s,0,0,s,0,0);
          const h=new NOVA.Hud(),B=1e6,out=[];let m=0;
          for(const t of c.shots){while(m<c.msgs.length&&c.msgs[m].at<=t){const q=c.msgs[m++];h.apply({state:{hud:{skin:'nova',page:q.page,data:q.data}}},B+q.at)}h.step(B+t);h.render(x,B+t);out.push(cv.toDataURL('image/png').slice(22))}
          cv.remove();return out}""", case)
        if self.err:
            sys.exit("页面代码出错：" + self.err[0])
        return [Image.open(io.BytesIO(base64.b64decode(d))).convert("RGB") for d in r]


def android(cases, out):
    """编译并跑 NovaShotTest，按同一份清单出安卓版的图。"""
    os.makedirs(out, exist_ok=True)
    lst = os.path.join(out, "cases.json")
    with open(lst, "w", encoding="utf-8") as f:
        json.dump(cases, f, ensure_ascii=False)
    r = subprocess.run(["./gradlew", "--max-workers=3", "-q", ":app:testDebugUnitTest", "--tests", "*NovaShotTest.shots", "--rerun",
                        f"-PnovaCases={lst}", f"-PnovaOut={out}"], cwd=os.path.join(REPO, "glass-app"))
    if r.returncode:
        sys.exit("安卓版没画出来，看上面的报错")


def green(im):
    return np.asarray(im.convert("RGB"))[..., 1].astype(int)


def diff(a, b):
    """→（平均差，亮处对不上的比例）。允许错开 1 像素：两边抗锯齿不一样，只看线和字在不在同一个地方。"""
    x, y = green(a), green(b)

    def miss(p, q):
        q = np.pad(q, 1)
        near = np.max([q[1 + dy:q.shape[0] - 1 + dy, 1 + dx:q.shape[1] - 1 + dx] for dy in (-1, 0, 1) for dx in (-1, 0, 1)], axis=0)
        lit = p > 90
        return ((near < p * .45) & lit).sum(), lit.sum()
    m1, n1 = miss(x, y)
    m2, n2 = miss(y, x)
    return abs(x - y).mean(), (m1 + m2) / max(1, n1 + n2)


def compare(a):
    with Web() as w:
        names = [a.page] if a.page else list(w.pages())
        cases = [{"name": n, "scale": a.scale, "msgs": [{"at": 0, "page": n, "data": w.demo(n, t)}], "shots": [round(t * 1000)]}
                 for n in names for t in (a.at or AT.get(n, [4]))]
        for i, c in enumerate(cases):
            c["name"] = f"{i:02d}_{c['name']}"
        left = [w.run(c)[0] for c in cases]
    tmp = os.path.abspath(a.frames or os.path.splitext(a.out)[0] + "_安卓")
    android(cases, tmp)
    W, H, T = 480 * a.scale, 380 * a.scale, 34
    sheet = Image.new("RGB", (W * 3 + 24, (H + T + 8) * len(cases)), (24, 24, 24))
    d, font = ImageDraw.Draw(sheet), _font(20)
    for i, (c, l) in enumerate(zip(cases, left)):
        p = os.path.join(tmp, f"{c['name']}_{c['shots'][0]}.png")
        r = Image.open(p).convert("RGB")
        mean, miss = diff(l, r)
        y = i * (H + T + 8)
        who = f"{c['name'][3:]}  第 {c['shots'][0] / 1000:g} 秒"
        for x, s in ((8, f"{who} · 网页版"), (W + 20, "安卓版（Skia 画的）"), (W * 2 + 32, f"差异：平均 {mean:.2f}/255，对不上 {miss * 100:.2f}%")):
            d.text((x, y + 5), s, font=font, fill=(200, 200, 200))
        g = np.zeros((H, W, 3), np.uint8)
        g[..., 0], g[..., 1] = np.clip(green(l) - green(r), 0, 255), np.clip(green(r) - green(l), 0, 255)     # 红 = 只有网页版有，绿 = 只有安卓版有
        for x, im in ((0, l), (W + 12, r), (W * 2 + 24, Image.fromarray(g))):
            sheet.paste(im, (x, y + T))
        print(f"{who}：平均差 {mean:.2f}/255，对不上 {miss * 100:.2f}%")
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    sheet.save(a.out, quality=92)
    print("写好了", a.out, "；安卓截图在", tmp)


def sheet(a):
    with Web() as w:
        n = w.pages()[a.page]
        ts = a.at or [n * (i + .5) / 12 for i in range(12)]
        im = Image.new("RGB", (4 * 486, ((len(ts) - 1) // 4 + 1) * 386), (40, 40, 40))
        for i, t in enumerate(ts):
            f = w.run({"scale": 2, "msgs": [{"at": 0, "page": a.page, "data": w.demo(a.page, t)}], "shots": [round(t * 1000)]})[0].resize((480, 380), Image.LANCZOS)
            ImageDraw.Draw(f).text((6, 362), f"{t:.2f}s", fill=(200, 200, 0))
            im.paste(f, (i % 4 * 486, i // 4 * 386))
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    im.save(a.out, quality=92)
    print("写好了", a.out)


def _font(size):
    from PIL import ImageFont
    return ImageFont.truetype(os.path.join(WEB, "fonts", "NovaCJK-Regular.otf"), size)


def main():
    ap = argparse.ArgumentParser(description="NOVA 皮肤取帧 / 对比")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, fn in (("sheet", sheet), ("compare", compare)):
        s = sub.add_parser(name)
        s.add_argument("page", nargs=None if name == "sheet" else "?")
        s.add_argument("--at", type=lambda v: [float(x) for x in v.split(",")], help="第几秒，逗号隔开")
        s.add_argument("-o", "--out", default=f"out/nova_{name}.jpg")
        if name == "compare":
            s.add_argument("--scale", type=int, default=1, help="1 = 镜片原始像素")
            s.add_argument("--frames", help="安卓截图放哪")
        s.set_defaults(fn=fn)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
