"""手机 GlassPhone App 的 HTTP 客户端（127.0.0.1 必须绕开系统代理）。

新接口（/ear/since、/audio/since、/ear/say、/ear/play、/text 两区）真机上可能还没有：
- 启动时打一个不存在的路径，App 的 404 会带 routes 列表，据此先猜一遍能力；
- 真调用时遇到 404 且 code=NOT_FOUND（路由不存在）就记为不支持，调用方降级。
  注意 /ear/last 等在「还没音频」时也回 404，但 code=NO_AUDIO，不算不支持。

0.5.2 起两条路（core/link.py 负责选）：数据线 http://127.0.0.1:8765（回环，不要口令）/ Tailscale http://100.x:8765
（每个请求带 X-Glass-Token，声音走 Opus 压缩）。set_link() 原子地切 base / 口令 / 压缩，正在飞的请求不受影响。
"""
import io
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import wave

import re

from . import opus
from .util import log

HUD_ROUTE_RE = re.compile(r"(?:^|\s)/hud(?=$|[\s\[?])")

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

NEW_ROUTES = ("/ear/since", "/audio/since", "/ear/say", "/ear/play")


class PhoneError(Exception):
    """连不上或返回异常。"""


class Unsupported(PhoneError):
    """手机 App 没有这个接口（404 NOT_FOUND）。"""


class CamError(PhoneError):
    """0.7.4 眼镜连续取帧接口回了错误码（code：GLASS_UNSUPPORTED / CAM_OFF / CAM_NOT_RUNNING / HIRES_BUSY / HIRES_FAILED / TIMEOUT /
    NO_REPLY / MODE_MISMATCH / NO_SESSION …）。"""

    def __init__(self, code, msg, body=None):
        super().__init__(f"{code}：{msg}")
        self.code = code
        self.body = body or {}


class Resp:
    def __init__(self, status, ctype, headers, body):
        self.status, self.ctype, self.headers, self.body = status, ctype or "", headers, body

    def json(self):
        try:
            return json.loads(self.body.decode("utf-8")) if self.body else {}
        except ValueError:
            return {}

    @property
    def route_missing(self):
        if self.status != 404:
            return False
        if "json" not in self.ctype:
            return True
        return self.json().get("code") in ("NOT_FOUND", None)


def _pcm_wav(pcm, rate=16000):
    bio = io.BytesIO()
    with wave.open(bio, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return bio.getvalue()


class Phone:
    def __init__(self, base, timeout=15):
        self.base = base.rstrip("/")
        self.timeout = timeout
        self.caps = {}          # 路由 → True/False；没有的键 = 还不知道
        self.routes_known = False
        self.glass_ver = None   # 眼镜 GlassEar 版本（/status 的 glass_dev.app_ver；场景每秒拉 /status 时顺带更新）——KTV roll 要 ≥ 0.4.0
        self._lock = threading.Lock()
        # 0.5.2 远程（Tailscale）
        self.kind = "usb"           # usb | remote（core/link.py 切）
        self.token = None           # 走 Tailscale 时每个请求带 X-Glass-Token
        self.compress = None        # "opus" = 声音接口要压缩包（走 Tailscale 且本机有 libopus）
        self.kbps = 24
        self._dec = {}              # 'ear' / 'audio' → 流式 Opus 解码器（块边界无缝）
        self.traffic = {}           # kind → {req, rx, tx}：粗算流量（正文 + 头），给日志和实测用
        self.since_meta = {}        # 'ear' / 'audio' → {rx_wall, end_age_s}：最近一次 /…/since 的末尾有多旧（X-Server-Time − X-End-At）

    def set_link(self, base, kind, token=None, compress=None, kbps=24):
        with self._lock:
            self.base = base.rstrip("/")
            self.kind = kind
            self.token = token if kind == "remote" else None
            self.compress = compress if (kind == "remote" and compress == "opus" and opus.available()) else None
            self.kbps = int(kbps or 24)

    @property
    def remote(self):
        return self.kind == "remote"

    def _count(self, kind, tx, rx):
        with self._lock:
            t = self.traffic.setdefault(kind, {"req": 0, "rx": 0, "tx": 0})
            t["req"] += 1
            t["rx"] += rx
            t["tx"] += tx

    # ------------------------------------------------------------ 底层
    def request(self, method, path, params=None, body=None, ctype=None, timeout=None):
        base, kind, token = self.base, self.kind, self.token
        url = base + path
        if params:
            params = {k: v for k, v in params.items() if v is not None}
            if params:
                url += "?" + urllib.parse.urlencode(params)
        data, headers = None, {}
        if token:
            headers["X-Glass-Token"] = token
        if body is not None:
            if isinstance(body, (dict, list)):
                data = json.dumps(body, ensure_ascii=False).encode("utf-8")
                headers["Content-Type"] = "application/json; charset=utf-8"
            elif isinstance(body, str):
                data = body.encode("utf-8")
                headers["Content-Type"] = ctype or "text/plain; charset=utf-8"
            else:
                data = body
                headers["Content-Type"] = ctype or "application/octet-stream"
        elif method == "POST":
            data = b""
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        tx = len(url) + 120 + sum(len(k) + len(v) + 4 for k, v in headers.items()) + len(data or b"")
        try:
            with _OPENER.open(req, timeout=timeout or self.timeout) as r:
                out = Resp(r.status, r.headers.get("Content-Type", ""), r.headers, r.read())
        except urllib.error.HTTPError as e:
            out = Resp(e.code, e.headers.get("Content-Type", ""), e.headers, e.read())
        except (urllib.error.URLError, ConnectionError, TimeoutError, OSError) as e:
            raise PhoneError(f"{method} {path} 连不上 {base}：{getattr(e, 'reason', e)}")
        self._count(kind, tx, len(out.body) + len(str(out.headers)) + 17)
        if out.status == 403 and kind == "remote" and "json" in out.ctype:
            o = out.json()
            raise PhoneError(f"{method} {path} 被手机拒绝（{o.get('code')} {o.get('message')}）")
        return out

    def _guarded(self, route, method, path, **kw):
        if self.caps.get(route) is False:
            raise Unsupported(route)
        r = self.request(method, path, **kw)
        if r.route_missing:
            with self._lock:
                if self.caps.get(route) is not False:
                    log.warning("手机 App 没有 %s（404），以后走降级路径", route)
                self.caps[route] = False
            raise Unsupported(route)
        if r.status < 400:
            self.caps[route] = True
        return r

    # ------------------------------------------------------------ 能力探测
    def probe_caps(self):
        """打一个不存在的路由，拿 App 404 回的 routes 列表猜能力。失败不要紧，调用时再懒探测。"""
        try:
            r = self.request("GET", "/__brain_probe_caps", timeout=5)
        except PhoneError as e:
            log.warning("能力探测连不上手机：%s", e)
            return dict(self.caps)
        routes = r.json().get("routes") if r.status == 404 else None
        if isinstance(routes, list) and routes:
            text = "\n".join(str(x) for x in routes)
            self.routes_known = True
            for rt in NEW_ROUTES:
                self.caps.setdefault(rt, rt in text)
            # /text 两区：routes 里 /text 那行写了 fast，或者已经有新接口 → 认为支持
            text_line = next((str(x) for x in routes if "/text" in str(x)), "")
            self.caps.setdefault("text_zones", ("fast" in text_line) or any(self.caps.get(rt) for rt in NEW_ROUTES))
            self.caps["text_roll"] = "roll" in text_line          # GlassPhone 0.6.0：/text 认 {"roll":{…}}（KTV 跟读滚动）
            self.caps["text_deep"] = "roll" in text_line and "deep" in text_line   # 0.7.0：roll 认 deep（慢脑一行）
            # 0.7.0：routes 里有 POST /hud。真 App 写的是「POST /hud[?wait_ms=1500]  body=…」，路径后面直接跟 [ 或 ?，
            # 所以不能按「整词等于 /hud」认
            self.caps["hud"] = any(HUD_ROUTE_RE.search(str(x)) for x in routes)
            self.caps["events_wait"] = any("/events" in str(x) and "wait_ms" in str(x) for x in routes)   # 0.5.2：长轮询
            self.caps["ear_relaunch"] = "/ear/relaunch" in text
            self.caps["ear_cam"] = "/ear/cam" in text and "/ear/frame" in text     # 0.7.4：眼镜连续取帧
            self.caps["ear_hires"] = "hires=1" in text                              # 0.7.4：相机开着时按需高清
            # 0.7.5：/ear/play 那行末尾补了「&queue=0|1」——手机认 queue（眼镜认不认看回包 queue_ok / glass_ver ≥ 0.5.4）
            self.caps["ear_play_queue"] = any("/ear/play" in str(x) and "queue=" in str(x) for x in routes)
        return dict(self.caps)

    # ------------------------------------------------------------ 接口
    def status(self):
        r = self.request("GET", "/status", timeout=8)
        return r.json()

    def status_lite(self, timeout=8):
        """0.5.2 精简版 /status?lite=1（老 App 不认参数，回完整版，字段照样有）。"""
        r = self.request("GET", "/status", {"lite": 1}, timeout=timeout)
        if r.status != 200:
            raise PhoneError(f"/status HTTP {r.status}")
        return r.json()

    def events(self, since, limit=None, wait_ms=0):
        """wait_ms>0：长轮询（0.5.2，没有新事件时手机最多等这么久；老 App 忽略参数立刻回）。"""
        r = self.request("GET", "/events", {"since": since, "limit": limit, "wait_ms": wait_ms or None},
                         timeout=8 + (wait_ms or 0) / 1000)
        if r.status != 200:
            raise PhoneError(f"/events HTTP {r.status}")
        return r.json()

    def remote_info(self, timeout=3):
        """GET /remote（只许数据线）：{token, ts_ips, port, listening}。老 App 没有 → Unsupported。"""
        r = self.request("GET", "/remote", timeout=timeout)
        if r.route_missing:
            raise Unsupported("/remote")
        o = r.json()
        if r.status != 200 or not o.get("token"):
            raise PhoneError(f"/remote HTTP {r.status} {o.get('code')} {o.get('message')}")
        return o

    def relaunch_ear(self, how="auto", wait_ms=15000):
        """POST /ear/relaunch：重拉眼镜端小程序 GlassEar（0.5.2）。老 App 没有 → Unsupported。"""
        # 0.5.3 的 auto 多一步冷启动（装包约 9 秒 + 重建会话 + 再等心跳），最坏要两三分钟
        r = self._guarded("/ear/relaunch", "POST", "/ear/relaunch", params={"how": how, "wait_ms": wait_ms},
                          timeout=3 * wait_ms / 1000 + 120)
        o = r.json()
        o.setdefault("http_status", r.status)
        return o

    def install_ear(self, wait_ms=60000):
        """POST /ear/install：把手机内置的 GlassEar 重新上传安装一遍（同版也装），然后手机重建会话。
        实测：回调 onInstallAppResult=false，但眼镜系统已经把旧进程停掉，重建会话就是冷启动。老 App 没有 → Unsupported。"""
        r = self._guarded("/ear/install", "POST", "/ear/install", params={"wait_ms": wait_ms},
                          timeout=wait_ms / 1000 + 90)
        o = r.json()
        o.setdefault("http_status", r.status)
        return o

    def photo(self, w=1920, h=1080, q=80, timeout_ms=15000):
        r = self.request("POST", "/photo", {"w": w, "h": h, "q": q, "timeout_ms": timeout_ms},
                         timeout=timeout_ms / 1000 + 10)
        if not r.ctype.startswith("image/"):
            o = r.json()
            raise PhoneError(f"拍照失败 HTTP {r.status} code={o.get('code')} {o.get('message')}")
        return r.body, r.headers.get("X-Photo-Latency-Ms")

    # ------------------------------------------------------------ 0.7.4 眼镜连续取帧（GlassPhone 0.7.4 + GlassEar 0.5.3）
    @staticmethod
    def _cam_params(d):
        out = {}
        for k, v in d.items():
            if v is None:
                continue
            out[k] = (1 if v else 0) if isinstance(v, bool) else v
        return out

    def cam(self, on=None, owner="walk", kick=False, wait_ms=2500, **params):
        """POST /ear/cam：on=True 登记持有者（owner）并开相机、False 释放（owner="*" 全部释放）、None 只改参数 / kick。
        params：fps / w / h / q / thr / keep_s / kbps / rot / lease_s / hi_ready / hi_w / hi_h / hi_q …（None 的不发）。
        回 JSON（ok / code / cam）。手机 App 太老 → Unsupported；其余错误码原样在 code 里（GLASS_UNSUPPORTED = 眼镜 GlassEar 太老）。"""
        p = self._cam_params(dict(params, owner=owner, wait_ms=wait_ms, on=on, kick=kick or None))
        r = self._guarded("/ear/cam", "POST", "/ear/cam", params=p, timeout=wait_ms / 1000 + 8)
        try:
            o = r.json()
        except Exception:  # noqa: BLE001
            raise PhoneError(f"/ear/cam HTTP {r.status} 回的不是 JSON") from None
        o.setdefault("http_status", r.status)
        return o

    def cam_status(self, timeout=5):
        """GET /ear/cam：眼镜取帧状态 + 持有者 + 手机拼帧统计。"""
        r = self._guarded("/ear/cam", "GET", "/ear/cam", timeout=timeout)
        return r.json()

    @staticmethod
    def _frame_meta(r):
        h = r.headers

        def num(k, f=int):
            v = h.get(k)
            try:
                return f(v) if v not in (None, "") else None
            except (TypeError, ValueError):
                return None
        holders = [x for x in (h.get("X-Cam-Holders") or "").split(",") if x]
        return {"seq": num("X-Frame-Seq"), "epoch": num("X-Frame-Epoch"), "at": num("X-Frame-At"), "rx_at": num("X-Frame-Rx-At"),
                "server_time": num("X-Server-Time"), "why": h.get("X-Frame-Why") or "", "diff": num("X-Frame-Diff", float),
                "w": num("X-Frame-W"), "h": num("X-Frame-H"), "q": num("X-Frame-Q"), "xfer_ms": num("X-Frame-Xfer-Ms"),
                "cam_state": h.get("X-Cam-State") or "", "cam_wanted": h.get("X-Cam-Wanted") == "1", "holders": holders,
                "latest_seq": num("X-Latest-Seq"), "hires_id": num("X-Hires-Id"), "rotated_by": h.get("X-Rotated-By") or "",
                "hires_ms": num("X-Hires-Ms")}

    def frame(self, after=None, wait_ms=0, owner=None, epoch=None):
        """GET /ear/frame 长轮询：比 after 新的最新一帧，没有就最多等 wait_ms。
        回 dict：data（JPEG；204 = 等到点没有新帧 → None）+ 头里的 seq / epoch / at / rx_at / server_time / why / diff / w / h / q /
        xfer_ms / cam_state / cam_wanted / holders。"""
        p = {"after": after, "wait_ms": int(wait_ms) or None, "owner": owner, "epoch": epoch}
        r = self._guarded("/ear/frame", "GET", "/ear/frame", params=p, timeout=(wait_ms or 0) / 1000 + 10)
        meta = self._frame_meta(r)
        if r.status == 204:
            return dict(meta, data=None)
        if r.status == 200 and r.ctype.startswith("image/"):
            return dict(meta, data=r.body)
        o = r.json() if "json" in r.ctype else {}
        raise CamError(o.get("code") or f"HTTP{r.status}", o.get("message") or "", o)

    def frame_hires(self, w=1920, h=1080, q=80, wait_ms=12000, owner=None):
        """GET /ear/frame?hires=1：相机开着时从同一个会话拍一张高清（不放快门声、不弹缩略图）。w / h = 传感器方向，回来是转正的竖图。
        回 dict（data + 头），失败 → CamError（CAM_OFF / CAM_NOT_RUNNING / HIRES_BUSY / HIRES_FAILED / GLASS_UNSUPPORTED / TIMEOUT）。"""
        p = {"hires": 1, "w": w, "h": h, "q": q, "wait_ms": int(wait_ms), "owner": owner}
        r = self._guarded("/ear/frame", "GET", "/ear/frame", params=p, timeout=wait_ms / 1000 + 10)
        if r.status == 200 and r.ctype.startswith("image/"):
            return dict(self._frame_meta(r), data=r.body)
        o = r.json() if "json" in r.ctype else {}
        raise CamError(o.get("code") or f"HTTP{r.status}", o.get("message") or "", o)

    def ear_last_wav(self, seconds):
        return self._last_wav("/ear/last", seconds)

    def owner_last_wav(self, seconds):
        """主人声道（CXR-L 音频流）最近 N 秒，老接口 /audio/last。"""
        return self._last_wav("/audio/last", seconds)

    def since(self, which, pos):
        """which = 'ear'（全场）| 'audio'（主人）。返回 (pcm bytes, next_pos, rate)。
        走 Tailscale 时带 codec=opus：手机只编整帧，这里用每路一个解码器一直解下去（X-Codec-Reset=1 才重建），块边界无缝。"""
        route = f"/{which}/since"
        params = {"pos": pos}
        compress = self.compress
        if compress:
            params.update(codec=compress, kbps=self.kbps)
        r = self._guarded(route, "GET", route, params=params, timeout=15)
        if r.status != 200 or "json" in r.ctype:
            if r.status == 404:      # NO_AUDIO：还没音频，不算错
                return b"", pos, 16000
            o = r.json()
            raise PhoneError(f"{route} HTTP {r.status} {o.get('code')} {o.get('message')}")
        nxt = r.headers.get("X-Next-Pos")
        rate = int(r.headers.get("X-Audio-Rate") or r.headers.get("X-Rate") or 16000)
        try:          # 手机缓冲末尾那一包是多久前到手机的（同一台手机的两个时钟相减，不受 Mac / 手机时钟差影响）
            age = (int(r.headers["X-Server-Time"]) - int(r.headers["X-End-At"])) / 1000.0
        except (KeyError, TypeError, ValueError):
            age = None
        self.since_meta[which] = {"rx_wall": time.time(), "end_age_s": age}
        body = r.body
        if (r.headers.get("X-Codec") or "").lower() == "opus":
            dec = self._dec.get(which)
            if dec is None or r.headers.get("X-Codec-Reset") == "1":
                dec = self._dec[which] = opus.OpusDecoder()
            try:
                body = dec.decode(body)
            except ValueError as e:
                self._dec.pop(which, None)
                raise PhoneError(f"{route} Opus 解码失败：{e}")
        elif body[:4] == b"RIFF":    # 万一回的是 WAV，剥掉 44 字节头
            body = body[44:]
        return body, int(nxt) if nxt is not None else pos + len(body), rate

    def _last_wav(self, route, seconds):
        params = {"seconds": seconds, "format": "wav"}
        if self.compress:
            params.update(codec=self.compress, kbps=self.kbps)
        r = self.request("GET", route, params, timeout=30)
        if r.route_missing:
            raise Unsupported(route)
        if r.status != 200 or "json" in r.ctype:
            o = r.json()
            raise PhoneError(f"{route} HTTP {r.status} {o.get('code')} {o.get('message')}")
        if (r.headers.get("X-Codec") or "").lower() == "opus":
            try:
                return _pcm_wav(opus.OpusDecoder().decode(r.body), int(r.headers.get("X-Audio-Rate") or 16000))
            except ValueError as e:
                raise PhoneError(f"{route} Opus 解码失败：{e}")
        return r.body

    def start_stream(self, which, source="MIC"):
        """打开一路声音：ear = 眼镜 MIC 全场声道（GlassEar），audio = CXR-L 主人声道。返回 (ok, 说明)。"""
        if which == "ear":
            r = self.request("POST", "/ear/start", params={"source": source, "wait_ms": 3000}, timeout=20)
        else:
            r = self.request("POST", "/audio/start", timeout=15)
        o = r.json() if "json" in (r.ctype or "") else {}
        return (r.status < 400 and o.get("ok", True) is not False), f"HTTP {r.status} {o.get('code')} {o.get('message') or ''}".strip()

    def stop_stream(self, which):
        """关一路声音（摘下久了省电用）：ear = /ear/stop（手机同时清掉「想要录音」的记忆，不会自己恢复），audio = /audio/stop。"""
        if which == "ear":
            r = self.request("POST", "/ear/stop", params={"wait_ms": 3000}, timeout=15)
        else:
            r = self.request("POST", "/audio/stop", timeout=15)
        o = r.json() if "json" in (r.ctype or "") else {}
        return (r.status < 400 and o.get("ok", True) is not False), f"HTTP {r.status} {o.get('code')} {o.get('message') or ''}".strip()

    def text(self, payload, wait_ms=1500):
        r = self.request("POST", "/text", {"wait_ms": wait_ms}, body=payload, timeout=20)
        o = r.json()
        if r.status >= 400:
            raise PhoneError(f"/text HTTP {r.status} {o.get('code')} {o.get('message')}")
        return o

    def ear_cfg(self, obj):
        """POST /ear/cfg（眼镜运行时配置，如 {"hud": false} 关顶部调试小字）。老 App 没有 → Unsupported。"""
        r = self._guarded("/ear/cfg", "POST", "/ear/cfg", body=obj, timeout=8)
        o = r.json() if "json" in (r.ctype or "") else {}
        if r.status >= 400:
            raise PhoneError(f"/ear/cfg HTTP {r.status} {o.get('code')} {o.get('message')}")
        return o

    def hud(self, obj):
        """POST /hud {"hud": {…}}（GlassPhone 0.7.0）：按字段合并，null 字段清掉；
        obj=None → {"hud": null} 全清、回 plain 皮肤。回包带 hud_ok / skin。老 App 没有 → Unsupported。"""
        r = self._guarded("/hud", "POST", "/hud", body={"hud": obj}, timeout=8)
        o = r.json() if "json" in (r.ctype or "") else {}
        if r.status >= 400:
            raise PhoneError(f"/hud HTTP {r.status} {o.get('code')} {o.get('message')}")
        return o

    def page(self, png, x, y, w, h, seq=0, key=False, wait_ms=2500):
        """POST /page（GlassPhone 0.8.0）：自定义页的一块 PNG 贴到镜片。回包 page_ok = 眼镜真的贴上了。老 App 没有 → Unsupported。"""
        r = self._guarded("/page", "POST", "/page", params={"seq": seq, "x": x, "y": y, "w": w, "h": h, "key": int(bool(key)), "wait_ms": wait_ms},
                          body=png, ctype="image/png", timeout=8 + wait_ms / 1000)
        return r.json()

    def page_off(self):
        return self._guarded("/page", "POST", "/page", params={"off": 1}, body=b"", ctype="image/png", timeout=8).json()

    def location(self, max_age_s=30, timeout_ms=4000):
        """GET /location（GlassPhone 0.7.1）：手机定位 → dict。
        成功 {ok: True, lat, lon, acc_m?, age_s, provider, how, speed_mps?, bearing?, addr?}（坐标 WGS-84）；
        定位不了也是 HTTP 200：{ok: False, err: NO_PERMISSION / LOCATION_OFF / NO_PROVIDER / TIMEOUT / ERROR, message, stale?}。
        老 App 没有这个接口 → Unsupported；连不上 / 其他 HTTP 错 → PhoneError。"""
        r = self._guarded("/location", "GET", "/location", params={"max_age_s": max_age_s, "timeout_ms": int(timeout_ms)},
                          timeout=timeout_ms / 1000 + 8)
        o = r.json() if "json" in (r.ctype or "") else {}
        if r.status >= 400:
            raise PhoneError(f"/location HTTP {r.status} {o.get('code')} {o.get('message')}")
        return o

    def say(self, text):
        r = self._guarded("/ear/say", "POST", "/ear/say", body={"text": text}, timeout=20)
        o = r.json()
        if r.status >= 400:
            raise PhoneError(f"/ear/say HTTP {r.status} {o.get('code')} {o.get('message')}")
        return o

    def play(self, audio_bytes, ctype="audio/wav", params=None):
        """params：查询参数，如 {"volume": 3}（音量档位，眼镜按当前用途设 music 或 alarm 流，见 core/speech.py）；
        {"queue": 1}（GlassPhone 0.7.5 + GlassEar 0.5.4）= 排在眼镜正在放的后面，回包顶层 queue_ok / queued / ahead_ms。"""
        r = self._guarded("/ear/play", "POST", "/ear/play", params=params, body=audio_bytes, ctype=ctype, timeout=30)
        o = r.json()
        if r.status >= 400:
            raise PhoneError(f"/ear/play HTTP {r.status} {o.get('code')} {o.get('message')}")
        return o


def probe(base, token=None, timeout=1.5):
    """单独探一个地址通不通（不影响共享的 Phone）：GET /status?lite=1。返回 (ok, json 或错误说明)。"""
    headers = {"X-Glass-Token": token} if token else {}
    req = urllib.request.Request(base.rstrip("/") + "/status?lite=1", headers=headers, method="GET")
    t0 = time.monotonic()
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            body = r.read()
            try:
                o = json.loads(body.decode("utf-8")) if body else {}
            except ValueError:
                return False, f"不是 JSON（HTTP {r.status}）"
            o["_ms"] = int((time.monotonic() - t0) * 1000)
            return r.status == 200, o
    except urllib.error.HTTPError as e:
        try:
            o = json.loads(e.read().decode("utf-8"))
        except Exception:  # noqa: BLE001
            o = {}
        return False, f"HTTP {e.code} {o.get('code') or ''} {o.get('message') or ''}".strip()
    except (urllib.error.URLError, ConnectionError, TimeoutError, OSError) as e:
        return False, str(getattr(e, "reason", e))
