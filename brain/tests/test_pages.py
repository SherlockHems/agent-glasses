#!/usr/bin/env python3
"""自定义页面：画、比对、编码、经模拟手机上镜、预览服务、命令行导出。不要真机，不联网。"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
TMP = tempfile.mkdtemp(prefix="ag-pages-")
shutil.copytree(os.path.join(REPO, "pages"), os.path.join(TMP, "pages"), ignore=shutil.ignore_patterns("__pycache__"))
os.environ["AGENT_GLASSES_PAGES"] = os.path.join(TMP, "pages")
sys.path.insert(0, os.path.dirname(HERE))
try:
    from PIL import Image, ImageChops
    from core import page as P
    P.find_font()
except (ImportError, RuntimeError) as e:
    print(f"跳过：{e}")
    sys.exit(0)

from core.phone import Phone  # noqa: E402

OPEN = urllib.request.build_opener(urllib.request.ProxyHandler({}))
PUT = {"hello": "from core.page import Page\n\n\nclass Hello(Page):\n    title = '你好'\n    n = 0\n\n"
                "    def on_tap(self, ctx):\n        self.n += 1\n\n    def draw(self, c, t, ctx):\n"
                "        c.text(240, 150, f'你好 {self.n}', size=60, align='center')\n"}


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


def port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def get(url, data=None):
    try:
        with OPEN.open(urllib.request.Request(url, data=data), timeout=10) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()


def up(args, url):
    p = subprocess.Popen([sys.executable, *args], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(150):
        try:
            get(url)
            return p
        except OSError:
            time.sleep(0.1)
    p.kill()
    raise RuntimeError("起不来：" + args[0])


def same(a, b):
    return ImageChops.difference(a.convert("L"), b.convert("L")).getextrema()[1] <= 1


class Render(unittest.TestCase):
    def test_every_page_every_skin(self):
        for n in P.list_pages():
            for s in [None, "none", *P.list_skins()]:
                im = P.Runner(n, s).render(2.0)
                self.assertEqual((im.size, im.mode), ((480, 380), "L"))
                self.assertGreater(im.getextrema()[1], 200, (n, s))
                self.assertTrue(all(v % 17 == 0 for _, v in im.getcolors()))
                self.assertLess(len(P.png4(im)), 20000)

    def test_png4_roundtrip_and_dirty(self):
        import io
        r = P.Runner("today", "none", now=lambda: 0)
        a, b = r.render(5), r.render(5)
        self.assertIsNone(P.dirty(a, b))
        self.assertEqual(P.dirty(None, a), (0, 0, 480, 380))
        self.assertTrue(same(a, Image.open(io.BytesIO(P.png4(a)))))
        r.tap()
        x, y, w, h = P.dirty(a, r.render(5))
        self.assertLess(h, 60)                                          # 只换了「接下来」那一行
        self.assertEqual(P.rgba(a).getchannel("A").tobytes(), a.tobytes())

    def test_unknown_names(self):
        for a in (("nope", None), ("clock", "nope")):
            with self.assertRaises(RuntimeError):
                P.Runner(*a)


class OnPhone(unittest.TestCase):
    def setUp(self):
        self.url = f"http://127.0.0.1:{port()}"
        self.p = up([os.path.join(HERE, "mock_phone.py"), "--port", self.url.rsplit(":", 1)[1]], self.url + "/status")

    def tearDown(self):
        self.p.terminate()
        self.p.wait()

    def test_push_matches_pixels(self):
        import io
        ps = P.Pusher(Phone(self.url), P.Runner("today", "none", now=lambda: 0))
        last = None
        for i in range(8):
            last = ps.step(i * 0.3, last)
        self.assertEqual(ps.failed, 0)
        code, h, b = get(self.url + "/_mock/page")
        self.assertTrue(same(last, Image.open(io.BytesIO(b))))          # 一块块贴出来的 = 直接画的整屏
        ps.phone.page_off()
        blocks = json.loads(get(self.url + "/_mock/page")[2])["blocks"]
        self.assertTrue(blocks[0]["key"])
        self.assertTrue(any(not x["key"] for x in blocks[1:]), blocks)

    def test_need_key_recovers(self):
        ph = Phone(self.url)
        ps = P.Pusher(ph, P.Runner("clock"))
        cur = ps.step(0, None)
        ph.page_off()                                                   # 眼镜端小程序重启过：底图没了
        ps.r.ctx._now = lambda: time.time() + 4000
        self.assertIsNone(ps.step(1, cur))
        self.assertIsNotNone(ps.step(2, None))

    def test_cli_push(self):
        o = subprocess.run([sys.executable, os.path.join(REPO, "tools", "page.py"), "push", "clock", "--phone", self.url, "--seconds", "2"],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(o.returncode, 0, o.stdout + o.stderr)
        self.assertFalse(json.loads(get(self.url + "/_mock/page")[2])["on"])


class Preview(unittest.TestCase):
    def test_add_one_file_and_see_it(self):
        url = f"http://127.0.0.1:{port()}"
        p = up([os.path.join(REPO, "hud_mirror", "server.py"), "--port", url.rsplit(":", 1)[1]], url + "/state")
        path = os.path.join(P.PAGES_DIR, "hello.py")
        try:
            self.assertEqual(get(url + "/page/frame.png?name=hello")[0], 500)
            with open(path, "w", encoding="utf-8") as f:
                f.write(PUT["hello"])
            self.assertIn("hello", json.loads(get(url + "/page/list")[2])["pages"])
            code, h, a = get(url + "/page/frame.png?name=hello")
            self.assertEqual((code, h["Content-Type"]), (200, "image/png"))
            get(url + "/page/tap?name=hello", b"{}")
            self.assertNotEqual(a, get(url + "/page/frame.png?name=hello")[2])
            with open(path, "w", encoding="utf-8") as f:
                f.write(PUT["hello"].replace("self.n}'", "self.nn}'"))
            os.utime(path, (1, 1))
            code, _, b = get(url + "/page/frame.png?name=hello")
            self.assertEqual(code, 500)
            self.assertIn("hello.py 第", json.loads(b)["error"])
            for u in ("/", "/page.html", "/skins.js", "/hud.js"):
                self.assertEqual(get(url + u)[0], 200, u)
        finally:
            p.terminate()
            p.wait()
            if os.path.exists(path):
                os.remove(path)

    @unittest.skipUnless(shutil.which("node"), "没装 node")
    def test_mirror_scripts_draw(self):
        o = subprocess.run(["node", os.path.join(REPO, "hud_mirror", "check.js")], capture_output=True, text=True, timeout=60)
        self.assertEqual(o.returncode, 0, o.stdout + o.stderr)

    def test_export(self):
        out = os.path.join(TMP, "seq")
        cli = [sys.executable, os.path.join(REPO, "tools", "page.py"), "export", "clock", "--seconds", "0.5", "--fps", "10", "-o"]
        subprocess.run([*cli, out], check=True, capture_output=True)
        fs = sorted(os.listdir(out))
        self.assertEqual(len(fs), 5)
        self.assertEqual(Image.open(os.path.join(out, fs[0])).mode, "RGBA")
        if shutil.which("ffmpeg"):
            subprocess.run([*cli, out + ".mov"], check=True, capture_output=True)
            self.assertGreater(os.path.getsize(out + ".mov"), 1000)


if __name__ == "__main__":
    unittest.main()
