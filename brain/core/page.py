"""自定义页面：一个 Python 文件 = 镜片上的一页。画法、预览、导出、上镜全走这里，同一份像素。

    pages/<名字>.py        class Xxx(Page): def draw(self, c, t, ctx): …
    pages/skins/<名字>.py  class Xxx(Skin): 背景、边框、字体这些「外壳」，页面内容不用改

镜片 480×380、单绿、黑 = 透明，所以画布只有亮度一个通道（0 = 透明，1 = 最亮）。
电脑这边用 Pillow 画好位图，切出变化的那块压成 4 位灰度 PNG，经手机发到眼镜，眼镜只管贴图上色。
"""
import importlib.util
import io
import math
import os
import sys
import threading
import time

from .util import log

W, H = 480, 380
SS = 2                       # 先画 2 倍大再缩，线和字的边缘才顺
REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PAGES_DIR = os.environ.get("AGENT_GLASSES_PAGES") or os.path.join(REPO, "pages")
FONTS = ["/System/Library/Fonts/Hiragino Sans GB.ttc", "/System/Library/Fonts/STHeiti Medium.ttc",
         "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
         "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc", "C:/Windows/Fonts/msyh.ttc"]


def _pil():
    try:
        from PIL import Image, ImageChops, ImageDraw, ImageFont
    except ImportError:
        raise RuntimeError("自定义页面要用 Pillow：python3 -m pip install pillow") from None
    return Image, ImageChops, ImageDraw, ImageFont


def find_font(path=None):
    for p in [path, os.environ.get("AGENT_GLASSES_FONT"), *FONTS]:
        if p and os.path.exists(p):
            return p
    raise RuntimeError("找不到中文字体：把环境变量 AGENT_GLASSES_FONT 指到一个 .ttf / .ttc / .otf")


class Canvas:
    """480×380 画布，坐标单位 = 镜片像素，左上角 (0, 0)。v = 亮度 0～1。"""
    W, H = W, H
    _fonts = {}

    def __init__(self, font=None):
        Image, _, ImageDraw, _ = _pil()
        self.im = Image.new("L", (W * SS, H * SS), 0)
        self.d = ImageDraw.Draw(self.im)
        self.font_path = font

    @staticmethod
    def _v(v):
        return max(0, min(255, round(float(v) * 255)))

    def _font(self, size, font=None):
        path = find_font(font or self.font_path)
        key = (path, round(size * SS))
        if key not in self._fonts:
            self._fonts[key] = _pil()[3].truetype(path, key[1])
        return self._fonts[key]

    @staticmethod
    def _pts(pts):
        return [(x * SS, y * SS) for x, y in pts]

    def text_width(self, s, size=24, font=None):
        return self._font(size, font).getlength(str(s)) / SS

    def text(self, x, y, s, size=24, v=1.0, align="left", max_w=None, font=None):
        """写一行字，(x, y) = 字的顶边；align = left / center / right。给了 max_w 就自动缩字号直到放得下。返回实际宽度。"""
        s = str(s)
        while max_w and size > 10 and self.text_width(s, size, font) > max_w:
            size -= 1
        self.d.text((x * SS, y * SS), s, fill=self._v(v), font=self._font(size, font),
                    anchor={"left": "lt", "center": "mt", "right": "rt"}[align])
        return self.text_width(s, size, font)

    def wrap(self, x, y, s, size=22, v=1.0, max_w=400, lines=4, gap=1.4):
        """按宽度折行，最多 lines 行，放不下的末尾加省略号。返回下一行的 y。"""
        out, cur = [], ""
        for ch in str(s):
            if ch == "\n" or self.text_width(cur + ch, size) > max_w:
                out.append(cur)
                cur = "" if ch == "\n" else ch
            else:
                cur += ch
        out.append(cur)
        if len(out) > lines:
            out = out[:lines]
            out[-1] = out[-1][:-1] + "…"
        for ln in out:
            self.text(x, y, ln, size, v)
            y += size * gap
        return y

    def line(self, x0, y0, x1, y1, v=1.0, w=2):
        self.d.line(self._pts([(x0, y0), (x1, y1)]), fill=self._v(v), width=max(1, round(w * SS)))

    def poly(self, pts, v=1.0, w=2, fill=False, close=False):
        p = self._pts(pts)
        if fill:
            self.d.polygon(p, fill=self._v(v))
        elif len(p) > 1:
            self.d.line(p + (p[:1] if close else []), fill=self._v(v), width=max(1, round(w * SS)), joint="curve")

    def rect(self, x, y, w, h, v=1.0, fill=False, r=0, lw=2):
        box = [x * SS, y * SS, (x + w) * SS - 1, (y + h) * SS - 1]
        self.d.rounded_rectangle(box, radius=r * SS, fill=self._v(v) if fill else None,
                                 outline=None if fill else self._v(v), width=max(1, round(lw * SS)))

    def circle(self, cx, cy, r, v=1.0, fill=False, w=2):
        self.d.ellipse([(cx - r) * SS, (cy - r) * SS, (cx + r) * SS, (cy + r) * SS],
                       fill=self._v(v) if fill else None, outline=None if fill else self._v(v), width=max(1, round(w * SS)))

    def arc(self, cx, cy, r, a0, a1, v=1.0, w=4):
        """角度制，0 = 正上方，顺时针。"""
        if a1 > a0:
            self.d.arc([(cx - r) * SS, (cy - r) * SS, (cx + r) * SS, (cy + r) * SS], a0 - 90, a1 - 90,
                       fill=self._v(v), width=max(1, round(w * SS)))

    def bar(self, x, y, w, h, p, v=1.0, back=0.2):
        self.rect(x, y, w, h, back, fill=True, r=h / 2)
        pw = w * max(0.0, min(1.0, p))
        if pw >= h:
            self.rect(x, y, pw, h, v, fill=True, r=h / 2)

    def spark(self, x, y, w, h, values, v=1.0, lw=2):
        """小折线图，自动按最大最小值撑满。"""
        vs = [float(a) for a in values]
        if len(vs) > 1:
            lo, span = min(vs), (max(vs) - min(vs)) or 1
            self.poly([(x + w * i / (len(vs) - 1), y + h - h * (a - lo) / span) for i, a in enumerate(vs)], v, lw)

    def image(self, path, x, y, w, h, v=1.0):
        """贴图（取亮度，暗的地方 = 透明）。"""
        Image = _pil()[0]
        im = Image.open(path).convert("L").resize((int(w * SS), int(h * SS)))
        self.im.paste(im.point(lambda a: int(a * v)), (int(x * SS), int(y * SS)))

    def frame(self):
        """→ 480×380 的 L 图，亮度压到 16 档（和发给眼镜的一致）。"""
        return self.im.resize((W, H), _pil()[0].Resampling.BOX).point(lambda a: (a >> 4) * 17)


class Skin:
    """外壳：底图画在页面内容下面，罩层画在上面。font = 这套皮肤的字体文件路径（None = 自动找）。"""
    title, font, fps = "无", None, 0     # fps > 0：外壳自己有动画，页面帧率至少提到这么多

    def under(self, c, t, page):
        pass

    def over(self, c, t, page):
        pass


class Page:
    """继承它，写 draw() 就是一页。"""
    title = ""
    fps = 2                  # 想要的帧率。真机实际帧率受手机到眼镜的链路限制，见 docs/CUSTOM_HUD.md
    skin = ""                # 默认皮肤名（pages/skins/ 里的文件名），空 = 不要外壳

    def setup(self, ctx):
        """上屏前调一次。"""

    def draw(self, c, t, ctx):
        """c = Canvas，t = 上屏后过了几秒，ctx = Ctx（now、data）。每帧都从黑屏重画。"""
        raise NotImplementedError

    def on_tap(self, ctx):
        """镜腿短按一下（预览页里是按空格）。"""


class Ctx:
    """给页面的外部信息：now() 当前时间戳；data = --data 指的 JSON 文件内容，文件一改自动重读。"""

    def __init__(self, data_path=None, now=None):
        self.data_path, self._now, self._mtime, self._data = data_path, now, None, {}

    def now(self):
        return self._now() if self._now else time.time()

    @property
    def data(self):
        p = self.data_path
        if p:
            try:
                m = os.path.getmtime(p)
                if m != self._mtime:
                    import json
                    with open(p, encoding="utf-8") as f:
                        self._data = json.load(f)
                    self._mtime = m
            except (OSError, ValueError) as e:
                log.warning("页面数据 %s 读不了：%s", p, e)
        return self._data


def _load_class(path, base):
    spec = importlib.util.spec_from_file_location("ag_" + os.path.basename(path)[:-3], path)
    mod = importlib.util.module_from_spec(spec)
    for d in (os.path.dirname(path), os.path.join(REPO, "brain")):
        if d not in sys.path:
            sys.path.insert(0, d)
    spec.loader.exec_module(mod)
    for o in vars(mod).values():
        if isinstance(o, type) and issubclass(o, base) and o is not base and o.__module__ == mod.__name__:
            return o
    raise RuntimeError(f"{path} 里没有 {base.__name__} 的子类")


def _names(d):
    return sorted(f[:-3] for f in os.listdir(d) if f.endswith(".py") and f[0] not in "_.") if os.path.isdir(d) else []


def list_pages():
    return _names(PAGES_DIR)


def list_skins():
    return _names(os.path.join(PAGES_DIR, "skins"))


def _pick(name, names, d, base, what):
    if name not in names:
        raise RuntimeError(f"没有叫 {name} 的{what}，现有：{'、'.join(names) or '无'}（放在 {d}）")
    return _load_class(os.path.join(d, name + ".py"), base)()


class Runner:
    """一页 + 一套皮肤 + 时钟 → 一帧帧 480×380 亮度图。"""

    def __init__(self, name, skin=None, data_path=None, now=None):
        self.name = name
        self.page = _pick(name, list_pages(), PAGES_DIR, Page, "页面")
        sk = self.page.skin if skin is None else skin
        self.skin = _pick(sk, list_skins(), os.path.join(PAGES_DIR, "skins"), Skin, "皮肤") if sk and sk != "none" else Skin()
        self.ctx = Ctx(data_path, now)
        self.fps = max(0.1, float(self.page.fps), float(self.skin.fps))
        self.lock = threading.Lock()
        self.page.setup(self.ctx)

    def render(self, t):
        with self.lock:
            c = Canvas(self.skin.font)
            self.skin.under(c, t, self.page)
            self.page.draw(c, t, self.ctx)
            self.skin.over(c, t, self.page)
            return c.frame()

    def tap(self):
        with self.lock:
            self.page.on_tap(self.ctx)


# ---------------------------------------------------------------- 编码
def png4(im):
    """亮度图 → 4 位灰度调色板 PNG（发给眼镜的格式，大多 1～6 KB）。"""
    Image = _pil()[0]
    p = Image.frombytes("P", im.size, im.point(lambda a: a >> 4).tobytes())
    p.putpalette([x * 17 for x in range(16) for _ in range(3)])
    b = io.BytesIO()
    p.save(b, "PNG", bits=4, optimize=True)
    return b.getvalue()


def rgba(im, color=(0, 255, 0)):
    """亮度图 → 透明底 PNG 用的 RGBA：颜色固定，亮度当透明度。"""
    Image = _pil()[0]
    out = Image.new("RGBA", im.size, (*color, 0))
    out.putalpha(im)
    return out


def green(im):
    """亮度图 → 黑底单绿 RGB（预览看的样子）。"""
    Image = _pil()[0]
    z = Image.new("L", im.size, 0)
    return Image.merge("RGB", (z, im, z))


def dirty(prev, cur):
    """两帧之间变了的外接框 (x, y, w, h)；没变 = None；没有上一帧 = 整屏。"""
    if prev is None:
        return 0, 0, W, H
    b = _pil()[1].difference(prev, cur).getbbox()
    return None if b is None else (b[0], b[1], b[2] - b[0], b[3] - b[1])


# ---------------------------------------------------------------- 上镜
class Pusher:
    """把一页推到眼镜：只发变化的那块，等眼镜回执再发下一块（链路慢就自动降帧率）。phone = core.phone.Phone。"""
    KEY_EVERY_S = 20.0       # 隔这么久补一次整屏，万一眼镜端丢过一块也能自己好

    def __init__(self, phone, runner, wait_ms=2500):
        self.phone, self.r, self.wait_ms = phone, runner, wait_ms
        self.stop_ev = threading.Event()
        self.seq, self.sent, self.failed, self.bytes, self.ms = 0, 0, 0, 0, []

    def step(self, t, prev, force=False):
        """画一帧、该发就发。返回眼镜上现在的那一帧（发失败 = None，下次补整屏）。"""
        cur = self.r.render(t)
        box = dirty(None if force else prev, cur)
        if box is None:
            return cur
        x, y, w, h = box
        data = png4(cur.crop((x, y, x + w, y + h)))
        self.seq += 1
        t0 = time.monotonic()
        try:
            o = self.phone.page(data, x, y, w, h, seq=self.seq, key=(w, h) == (W, H), wait_ms=self.wait_ms)
            ok = bool(o.get("page_ok"))
            why = o.get("err") or o.get("message") or o.get("code")
        except Exception as e:  # noqa: BLE001
            ok, why = False, e
            if type(e).__name__ == "Unsupported":
                raise
        if not ok:
            self.failed += 1
            if self.failed in (1, 5) or self.failed % 50 == 0:
                log.warning("页面第 %d 块没上镜：%s", self.seq, why)
            return None
        self.sent += 1
        self.bytes += len(data)
        self.ms = (self.ms + [int((time.monotonic() - t0) * 1000)])[-200:]
        return cur

    def run(self, seconds=None):
        t0, prev, last_key = time.monotonic(), None, 0.0
        try:
            while not self.stop_ev.is_set():
                t = time.monotonic() - t0
                if seconds and t > seconds:
                    break
                force = prev is None or t - last_key > self.KEY_EVERY_S
                prev = self.step(t, prev, force)
                if force and prev is not None:
                    last_key = t
                gap = 1 / self.r.fps if prev is not None else 1.0
                self.stop_ev.wait(max(0.0, gap - (time.monotonic() - t0 - t)))
        finally:
            try:
                self.phone.page_off()
            except Exception as e:  # noqa: BLE001
                log.warning("页面没能从镜片上撤下：%s", e)
        return self.stats()

    def stats(self):
        s = sorted(self.ms)
        return {"sent": self.sent, "failed": self.failed, "kb": round(self.bytes / 1024, 1),
                "ms_p50": s[len(s) // 2] if s else None, "ms_max": s[-1] if s else None}

    def start(self):
        th = threading.Thread(target=self.run, name="page", daemon=True)
        th.start()
        return th


def ease(x):
    """0～1 的缓入缓出，做动画用。"""
    x = max(0.0, min(1.0, x))
    return 0.5 - 0.5 * math.cos(math.pi * x)
