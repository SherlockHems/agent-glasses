#!/usr/bin/env python3
"""HUD 镜像页服务器：把眼镜镜片上的画面在 Mac 浏览器里画出来（录屏 / 验收用）。

纯标准库。接口与手机 GlassPhone 的显示接口同形（大脑可以直接把它当「手机」推）：
  POST /text     {"roll": {...}} 或老写法 {"text": "...", "size": "24sp"} / {"fast": "...", "slow": "..."}
  POST /hud      {"hud": {...}}  按字段合并；{"hud": null} = 全清回 plain
  POST /ear/cfg  {"skin": "plain" | "term" | "os"}
  GET  /         镜像页（?scale=1|2|3 &video=1 &pixel=1 &glow=1 &gallery=1 &fixture=名）
  GET  /events   SSE 实时推送
  GET  /state    当前快照（轮询退路）
  GET  /skins.js  static/skins/*.js 拼在一起（外挂皮肤）
  GET  /page.html?page=名[&skin=名]   自定义页面预览（pages/ 目录，画法见 docs/CUSTOM_HUD.md，要 Pillow）
  GET  /page/list、/page/frame.png?name=&skin=；POST /page/tap?name=&skin=（当作镜腿短按）
  GET  /stream.html   看连续意识流（brain/stream）在走；GET /stream/log?after=字节 从它的 stream.jsonl 接着读（只读）

用法：python3 hud_mirror/server.py [--host 127.0.0.1] [--port 8799] [--stream 流目录]
"""
import argparse
import glob
import json
import mimetypes
import os
import queue
import sys
import threading
import time
import urllib.parse
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
ROUTES = [
    "POST /text  text fast slow roll deep",
    "POST /hud  hud",
    "POST /ear/cfg  skin",
    "GET /events  sse",
    "GET /state",
    "GET /",
]


class Store:
    def __init__(self):
        self.lock = threading.Lock()
        self.roll = None        # 当前 roll（dict）
        self.legacy = None      # 老写法 {"text","fast","slow","size","color"}
        self.hud = {}           # 合并后的 hud 状态（不含 boot）
        self.roll_seq = -1
        self.roll_at = 0.0      # 上次收 roll 的时刻（seq 乱序保护的时间窗，同眼镜 Roll.accept）
        self.ver = 0
        self.raw = deque(maxlen=60)
        self.clients = []       # 每个 SSE 客户端一个 Queue

    def snapshot(self):
        return {"roll": self.roll, "legacy": self.legacy, "hud": self.hud, "ver": self.ver}

    def _publish(self, kind, path, body, extra=None):
        """调用方持锁。"""
        self.ver += 1
        raw = {"t": time.time(), "path": path, "body": body}
        self.raw.append(raw)
        ev = {"kind": kind, "raw": raw, "state": self.snapshot()}
        if extra:
            ev.update(extra)
        data = json.dumps(ev, ensure_ascii=False)
        for q in list(self.clients):
            try:
                q.put_nowait(data)
            except queue.Full:
                pass
        return ev

    def post_text(self, body):
        with self.lock:
            if "roll" in body:
                r = body["roll"]
                if r is None or not isinstance(r, dict):
                    self.roll = None
                    self.roll_seq = -1          # 清屏后允许大脑重新从小 seq 开始
                else:
                    seq = r.get("seq")
                    # 同眼镜 Roll.accept（glass-app/proto Roll.kt）：比已显示的小、且离上次收 roll 不到 5 秒才丢；
                    # 原来小 seq 一律丢，大脑重启（seq 从 1 重数）后镜像页一直挂着旧进程的最后一帧
                    if isinstance(seq, (int, float)) and seq < self.roll_seq and time.time() - self.roll_at < 5.0:
                        return {"ok": True, "dropped": True, "roll_seq": self.roll_seq}
                    self.roll_at = time.time()
                    if isinstance(seq, (int, float)):
                        self.roll_seq = int(seq)
                    empty = not r.get("lines") and not r.get("note") and not r.get("deep")
                    self.roll = None if empty else r
                self.legacy = None
            else:
                lg = {k: body[k] for k in ("text", "fast", "slow", "size", "color") if k in body}
                has = any(isinstance(lg.get(k), str) and lg.get(k) for k in ("text", "fast", "slow"))
                self.legacy = lg if has else None
                self.roll = None
            self._publish("text", "/text", body)
            return {"ok": True, "roll_seq": self.roll_seq, "zone": "roll" if "roll" in body else "text"}

    def post_hud(self, body):
        with self.lock:
            h = body.get("hud", None) if isinstance(body, dict) else None
            boot = False
            if h is None:
                self.hud = {}
            elif isinstance(h, dict):
                for k, v in h.items():
                    if k == "boot":
                        boot = bool(v)
                        continue
                    if k == "page" and v != self.hud.get("page"):
                        self.hud.pop("data", None)          # nova：换页，数据从头来
                    if v is None:
                        self.hud.pop(k, None)
                    elif k == "data" and isinstance(v, dict):
                        # nova：同一页的 data 按字段合并，null = 清掉（同 proto Hud.mergeData）
                        cur = {**(self.hud.get("data") or {}), **v}
                        self.hud["data"] = {a: b for a, b in cur.items() if b is not None}
                    elif k == "sense" and isinstance(v, dict):
                        # 契约 0.5.2：sense 按子字段合并（eye / ear 各管各的），子字段 null = 清掉
                        cur = dict(self.hud.get("sense") or {})
                        for sk, sv in v.items():
                            if sv is None:
                                cur.pop(sk, None)
                            else:
                                cur[sk] = sv
                        self.hud["sense"] = cur
                    else:
                        self.hud[k] = v
            self._publish("hud", "/hud", body, {"boot": boot})
            return {"ok": True, "hud_ok": True, "skin": self.hud.get("skin", "plain")}

    def post_cfg(self, body):
        with self.lock:
            skin = body.get("skin") if isinstance(body, dict) else None
            if skin in ("plain", "term", "os", "nova"):
                self.hud["skin"] = skin
            self._publish("cfg", "/ear/cfg", body)
            return {"ok": True, "skin": self.hud.get("skin", "plain")}



class Pages:
    """自定义页面预览：每个（页面, 皮肤）一个 Runner，pages/ 里有 .py 改了就全部重新加载。"""

    def __init__(self):
        self.lock, self.run, self.stamp = threading.Lock(), {}, None

    def mod(self):
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "brain")) \
            if "core.page" not in sys.modules else None
        from core import page
        return page

    def get(self, name, skin):
        P = self.mod()
        files = glob.glob(os.path.join(P.PAGES_DIR, "**", "*.py"), recursive=True)
        stamp = tuple(sorted((f, os.path.getmtime(f)) for f in files))
        with self.lock:
            if stamp != self.stamp:
                self.run, self.stamp = {}, stamp
            k = (name, skin)
            if k not in self.run:
                self.run[k] = (P.Runner(name, skin or None, PAGE_DATA), time.monotonic())
            return self.run[k]


STORE = Store()
PAGES = Pages()
PAGE_DATA = None
STREAM = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "brain", "state", "stream")


class Handler(BaseHTTPRequestHandler):
    server_version = "HudMirror/0.5"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        if os.environ.get("HUD_MIRROR_LOG"):
            sys.stderr.write("[hud_mirror] " + (fmt % args) + "\n")

    def _json(self, code, obj):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n > 0 else b""
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8"))

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path == "/page/tap":
            return self._page(path)
        try:
            body = self._body()
        except Exception as e:  # noqa: BLE001
            return self._json(400, {"ok": False, "error": "bad json: %s" % e})
        if not isinstance(body, dict):
            return self._json(400, {"ok": False, "error": "body must be a JSON object"})
        if path == "/text":
            return self._json(200, STORE.post_text(body))
        if path == "/hud":
            return self._json(200, STORE.post_hud(body))
        if path == "/ear/cfg":
            return self._json(200, STORE.post_cfg(body))
        return self._json(404, {"ok": False, "error": "not found", "routes": ROUTES})

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/events":
            return self._sse()
        if path.startswith("/page/"):
            return self._page(path)
        if path == "/stream/log":
            return self._stream()
        if path == "/skins.js":
            js = [open(f, encoding="utf-8").read() for f in sorted(glob.glob(os.path.join(STATIC, "skins", "*.js")))]
            return self._bytes("text/javascript; charset=utf-8", "\n;\n".join(js).encode("utf-8"))
        if path == "/state":
            with STORE.lock:
                snap = STORE.snapshot()
                snap["raw"] = list(STORE.raw)
            return self._json(200, snap)
        if path == "/":
            path = "/index.html"
        fp = os.path.normpath(os.path.join(STATIC, path.lstrip("/")))
        if not fp.startswith(STATIC + os.sep) or not os.path.isfile(fp):
            return self._json(404, {"ok": False, "error": "not found", "routes": ROUTES})
        with open(fp, "rb") as f:
            data = f.read()
        ctype = mimetypes.guess_type(fp)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype.endswith("javascript"):
            ctype += "; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _bytes(self, ctype, data, extra=None):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _stream(self, cap=2_000_000):
        """从第 after 字节起的整行；X-Next = 下次从哪里接着读。"""
        q = dict(urllib.parse.parse_qsl(self.path.partition("?")[2]))
        p = os.path.join(STREAM, "stream.jsonl")
        after = int(q.get("after") or 0) if (q.get("after") or "0").isdigit() else 0
        data = b""
        if os.path.exists(p):
            after = 0 if after > os.path.getsize(p) else after
            with open(p, "rb") as f:
                f.seek(after)
                data = f.read(cap)
            data = data[:data.rfind(b"\n") + 1]
        return self._bytes("application/x-ndjson; charset=utf-8", data, {"X-Next": str(after + len(data)), "X-Now": "%.3f" % time.time()})

    def _page(self, path):
        q = dict(urllib.parse.parse_qsl(self.path.partition("?")[2]))
        try:
            if path == "/page/list":
                P = PAGES.mod()
                return self._json(200, {"pages": P.list_pages(), "skins": P.list_skins()})
            r, t0 = PAGES.get(q.get("name") or "", q.get("skin") or "")
            if path == "/page/tap":
                if int(self.headers.get("Content-Length") or 0):
                    self._body()
                r.tap()
                return self._json(200, {"ok": True})
            if path == "/page/frame.png":
                import io
                P, b = PAGES.mod(), io.BytesIO()
                im = r.render(time.monotonic() - t0)
                P.green(im).save(b, "PNG")
                return self._bytes("image/png", b.getvalue(), {"X-Fps": "%g" % r.fps, "X-Bytes": str(len(P.png4(im)))})
        except Exception as e:  # noqa: BLE001  页面代码写错了：把出错的那行告诉写的人
            import traceback
            tb = traceback.extract_tb(e.__traceback__)[-1]
            return self._json(500, {"ok": False, "error": "%s: %s（%s 第 %s 行）" % (type(e).__name__, e, os.path.basename(tb.filename), tb.lineno)})
        return self._json(404, {"ok": False, "error": "not found"})

    def _sse(self):
        q = queue.Queue(maxsize=500)
        with STORE.lock:
            first = json.dumps({"kind": "snapshot", "state": STORE.snapshot(), "raws": list(STORE.raw)},
                               ensure_ascii=False)
            STORE.clients.append(q)
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            self.wfile.write(("data: %s\n\n" % first).encode("utf-8"))
            self.wfile.flush()
            while True:
                try:
                    data = q.get(timeout=15)
                    self.wfile.write(("data: %s\n\n" % data).encode("utf-8"))
                except queue.Empty:
                    self.wfile.write(b": ka\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            with STORE.lock:
                if q in STORE.clients:
                    STORE.clients.remove(q)
            self.close_connection = True


def main():
    global PAGE_DATA, STREAM
    ap = argparse.ArgumentParser(description="HUD 镜像页服务器")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8799)
    ap.add_argument("--data", help="给自定义页面的 JSON 文件")
    ap.add_argument("--stream", default=STREAM, help="连续意识流的目录，给 /stream.html 看（默认 brain/state/stream）")
    a = ap.parse_args()
    STREAM = os.path.abspath(a.stream)
    PAGE_DATA = a.data
    if a.port in (8765, 8790, 8795, 8796):
        sys.exit("端口 %d 是大脑 / 转写在用的，换一个（默认 8799）" % a.port)
    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    srv.daemon_threads = True
    print("HUD mirror: http://%s:%d/   (pid %d)" % (a.host, a.port, os.getpid()), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
