"""镜像旁路（录屏演示用）：发给手机的 roll / hud 负载，原样再尽力 POST 一份到桌面镜像页。

- `[mirror] url`（默认空 = 关）有值时：roll → `<url>/text`（body 同手机：{"roll": {…}}），hud → `<url>/hud`（{"hud": {…}}）
- 非阻塞：调用方只往队列里放；后台一个线程发，队列满了丢最旧的；超时 mirror.timeout_s（默认 0.8 秒），失败只计数、不重试、不影响主链路
- 镜像页拿到的是「大脑想显示的完整新写法」（roll 带 note / note_tag / deep，hud 全字段），不管手机 / 眼镜版本认不认
  （手机老版本时镜片走老写法退路，镜像页照样拿 roll，录屏效果不受眼镜版本限制）
- 不走系统代理（127.0.0.1 / 局域网地址）
"""
import collections
import json
import threading
import urllib.request

from .util import log

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class Mirror:
    def __init__(self, url="", timeout_s=0.8, max_queue=16):
        self.url = (url or "").rstrip("/")
        self.timeout_s = float(timeout_s or 0.8)
        self.q = collections.deque(maxlen=max(2, int(max_queue)))
        self.cv = threading.Condition()
        self.th = None
        self.sent = self.errors = self.dropped = 0
        self._warned = False
        self._reset_done = False       # 本进程第一份 /text 前先发一份 {"roll": null}（见 post）

    @classmethod
    def from_cfg(cls, cfg):
        m = (cfg or {}).get("mirror") or {}
        return cls(m.get("url") or "", m.get("timeout_s", 0.8), m.get("max_queue", 16))

    def on(self):
        return bool(self.url)

    def post(self, path, payload):
        """path = "/text" | "/hud"。立刻返回。"""
        if not self.url:
            return False
        with self.cv:
            if path == "/text" and not self._reset_done:
                # 大脑重启后 roll 的 seq 从 1 重新数，镜像页（hud_mirror）丢掉比已显示小的 seq，
                # 结果一直挂着上一个进程的最后一帧、新的 roll 全被丢。先发一份 {"roll": null}（镜像页清屏并把 seq 归零）。
                self._reset_done = True
                self.q.append(("/text", {"roll": None}))
            if len(self.q) == self.q.maxlen:
                self.dropped += 1
            self.q.append((path, payload))
            if self.th is None or not self.th.is_alive():
                self.th = threading.Thread(target=self._run, name="mirror", daemon=True)
                self.th.start()
            self.cv.notify()
        return True

    def _run(self):
        while True:
            with self.cv:
                if not self.q:
                    self.cv.wait(5.0)
                    if not self.q:
                        return
                path, payload = self.q.popleft()
            try:
                data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                req = urllib.request.Request(self.url + path, data=data, method="POST",
                                             headers={"Content-Type": "application/json; charset=utf-8"})
                with _OPENER.open(req, timeout=self.timeout_s) as r:
                    r.read()
                self.sent += 1
            except Exception as e:  # noqa: BLE001  —— 镜像失败不影响主链路
                self.errors += 1
                if not self._warned:
                    self._warned = True
                    log.info("镜像旁路 %s 发不出去（%s），以后失败不再提示", self.url, e)

    def stats(self):
        return {"url": self.url, "sent": self.sent, "errors": self.errors, "dropped": self.dropped}
