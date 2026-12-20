#!/usr/bin/env python3
"""远程相关的单元测试（不联网、不碰真手机）：
- 选路 LinkManager：数据线优先、拔线切 Tailscale（带口令 + Opus）、插回切回、prefer=usb/remote、口令缓存 0600、手填地址覆盖缓存
- 眼镜端掉线拉起 GlassWatch：30 秒判掉线、60 秒节流、失败退避、只在 app 模式且手机没在自己重连时动手、老 App 退回 /mode、成功念提示
- 镜腿 FLAG_CANCELED：取消 UP 不算按键，等同一个 down_time 的真 UP；SPRITE_BUTTON_CLICK 广播记撞车信号
- 拍照撞车 Camera：撞车 → 等系统拍完 → 取消等待 → 补拍；CXR 赢了不补拍；没撞车照旧报错
- Opus 打包 / 解码（本机 libopus）
- 手机 0.5.2 重拉回 NO_HEARTBEAT → 大脑改调 /ear/install 冷启动（假手机对象 + mock_phone.py 8789 口真 HTTP 两种）；
  镜腿取消 UP 之后没有真 UP 的按压按取消 UP 结算（fixtures/keys_cancel_up.json 真机序列）
  python3 brain/tests/test_remote.py
"""
import copy
import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from core import opus  # noqa: E402
from core.camera import Camera  # noqa: E402
from core.config import DEFAULTS  # noqa: E402
from core.glasswatch import GlassWatch  # noqa: E402
from core.keys import CANCELED, LONG, SHORT, SPRITE, KeyDetector, KeySignals, parse_key  # noqa: E402
from core.link import LinkManager, load_cache, mask, save_cache  # noqa: E402
from core.phone import Phone, PhoneError, Unsupported  # noqa: E402


class FakeStore:
    def __init__(self):
        self.rows = []

    def append(self, name, obj):
        self.rows.append((name, obj))

    def of(self, typ):
        return [o for n, o in self.rows if o.get("type") == typ]


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def cfg_with(**phone):
    c = copy.deepcopy(DEFAULTS)
    c["phone"].update(phone)
    return c


# ---------------------------------------------------------------- 选路
class FakeNet:
    """假的探测：usb / remote 通不通由测试控制；记下每次探测带没带口令。"""

    def __init__(self):
        self.usb = True
        self.remote = True
        self.calls = []

    def probe(self, base, token, timeout):
        self.calls.append((base, token, timeout))
        if "127.0.0.1:8765" in base:
            return (True, {"_ms": 3}) if self.usb else (False, "[Errno 61] Connection refused")
        if token != "T" * 32:
            return False, "HTTP 403 BAD_TOKEN"
        return (True, {"_ms": 80}) if self.remote else (False, "timed out")


class LinkTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.state = os.path.join(self.tmp, "state", "phone_remote.json")
        self.net = FakeNet()
        self.store = FakeStore()
        self.phone = Phone("http://127.0.0.1:8765", 5)
        self.remote_calls = 0

        def remote_info(timeout=3):
            self.remote_calls += 1
            return {"ok": True, "token": "T" * 32, "ts_ips": ["100.64.0.8"], "port": 8765, "listening": True,
                    "app": "GlassPhone 0.5.2", "features": ["opus"]}
        self.phone.remote_info = remote_info

    def mk(self, **phone):
        return LinkManager(self.phone, cfg_with(**phone), store=self.store, state_path=self.state, probe_fn=self.net.probe)

    def test_auto_usb_then_remote_then_back(self):
        lm = self.mk()
        self.assertEqual(lm.check_once(), "usb")
        self.assertEqual(self.phone.base, "http://127.0.0.1:8765")
        self.assertIsNone(self.phone.token)
        # 插线时缓存了口令，文件 0600、目录 0700
        c = load_cache(self.state)
        self.assertEqual(c["token"], "T" * 32)
        self.assertEqual(c["ts_ips"], ["100.64.0.8"])
        self.assertEqual(stat.S_IMODE(os.stat(self.state).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(self.state)).st_mode), 0o700)
        # 拔线 → Tailscale，带口令、Opus（本机有 libopus 时）
        self.net.usb = False
        self.assertEqual(lm.check_once(), "remote")
        self.assertEqual(self.phone.base, "http://100.64.0.8:8765")
        self.assertEqual(self.phone.token, "T" * 32)
        self.assertEqual(self.phone.compress, "opus" if opus.available() else None)
        self.assertEqual(self.phone.kbps, DEFAULTS["phone"]["remote_kbps"])
        self.assertTrue(self.phone.remote)
        self.assertTrue(any(t == "T" * 32 for _, t, _ in self.net.calls), "探 Tailscale 要带口令")
        # 插回 → 切回数据线，不压缩、不带口令
        self.net.usb = True
        self.assertEqual(lm.check_once(), "usb")
        self.assertIsNone(self.phone.token)
        self.assertIsNone(self.phone.compress)
        links = self.store.of("link")
        self.assertEqual([(x["from"], x["to"]) for x in links], [(None, "usb"), ("usb", "remote"), ("remote", "usb")])
        self.assertEqual(len(lm.switches), 3)

    def test_cache_written_only_on_change(self):
        lm = self.mk()
        lm.check_once()
        m1 = os.stat(self.state).st_mtime_ns
        time.sleep(0.01)
        lm.check_once()
        self.assertEqual(os.stat(self.state).st_mtime_ns, m1, "口令没变不该重写")
        self.assertEqual(self.remote_calls, 2)

    def test_keep_old_ips_when_phone_tailscale_off(self):
        lm = self.mk()
        lm.check_once()
        self.phone.remote_info = lambda timeout=3: {"ok": True, "token": "T" * 32, "ts_ips": [], "port": 8765,
                                                    "listening": True}
        lm.check_once()
        self.assertEqual(load_cache(self.state)["ts_ips"], ["100.64.0.8"])

    def test_token_rotation_updates_cache(self):
        lm = self.mk()
        lm.check_once()
        self.phone.remote_info = lambda timeout=3: {"ok": True, "token": "N" * 32, "ts_ips": ["100.64.0.8"],
                                                    "port": 8765, "listening": True}
        lm.check_once()
        self.assertEqual(load_cache(self.state)["token"], "N" * 32)

    def test_no_cache_usb_down_stays_usb(self):
        self.net.usb = False
        lm = self.mk()
        self.assertEqual(lm.check_once(), "usb")
        self.assertTrue(lm.both_down)
        self.assertFalse(any(t for _, t, _ in self.net.calls))

    def test_both_down_points_to_remote(self):
        save_cache({"token": "T" * 32, "ts_ips": ["100.64.0.8"], "port": 8765, "listening": True}, self.state)
        self.net.usb = False
        self.net.remote = False
        lm = self.mk()
        self.assertEqual(lm.check_once(), "remote")
        self.assertTrue(lm.both_down)
        self.net.usb = True
        self.assertEqual(lm.check_once(), "usb")
        self.assertFalse(lm.both_down)

    def test_prefer_usb_never_remote(self):
        save_cache({"token": "T" * 32, "ts_ips": ["100.64.0.8"], "port": 8765, "listening": True}, self.state)
        self.net.usb = False
        lm = self.mk(prefer="usb")
        self.assertEqual(lm.check_once(), "usb")
        self.assertFalse(any("100.74" in b for b, _, _ in self.net.calls))

    def test_prefer_remote_skips_usb(self):
        save_cache({"token": "T" * 32, "ts_ips": ["100.64.0.8"], "port": 8765, "listening": True}, self.state)
        lm = self.mk(prefer="remote")
        self.assertEqual(lm.check_once(), "remote")
        self.assertEqual(self.net.calls, [])
        self.assertEqual(self.phone.token, "T" * 32)

    def test_prefer_remote_without_cache_falls_back(self):
        lm = self.mk(prefer="remote")
        self.assertEqual(lm.check_once(), "usb")

    def test_manual_remote_url_overrides_cache(self):
        save_cache({"token": "T" * 32, "ts_ips": ["100.64.0.8"], "port": 8765, "listening": True}, self.state)
        self.net.usb = False
        lm = self.mk(remote_url="http://100.64.0.9:8765/")
        lm.check_once()
        self.assertEqual(self.phone.base, "http://100.64.0.9:8765")

    def test_codec_none(self):
        save_cache({"token": "T" * 32, "ts_ips": ["100.64.0.8"], "port": 8765, "listening": True}, self.state)
        self.net.usb = False
        lm = self.mk(remote_codec="none")
        lm.check_once()
        self.assertIsNone(self.phone.compress)

    def test_old_app_without_remote(self):
        def unsup(timeout=3):
            raise Unsupported("/remote")
        self.phone.remote_info = unsup
        lm = self.mk()
        self.assertEqual(lm.check_once(), "usb")
        self.assertEqual(load_cache(self.state), {})

    def test_mask(self):
        m = mask("ABCDEFGHJKLMNPQRSTUVWXYZ23456789")
        self.assertNotIn("DEFGHJKLMNPQRSTUVWXYZ234567", m, "日志里只露头尾")
        self.assertEqual(mask(""), "无")

    def test_remote_403_raises(self):
        """走 Tailscale 时手机回 403 JSON → PhoneError（不会当成正常响应）。"""
        import http.server
        import socketserver

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                b = json.dumps({"ok": False, "code": "BAD_TOKEN", "message": "x"}).encode()
                self.send_response(403)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def log_message(self, *a):
                pass
        srv = socketserver.TCPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            p = Phone("http://127.0.0.1:8765", 5)
            p.set_link(f"http://127.0.0.1:{srv.server_address[1]}", "remote", token="bad", compress="opus")
            with self.assertRaises(PhoneError) as cm:
                p.request("GET", "/status")
            self.assertIn("BAD_TOKEN", str(cm.exception))
        finally:
            srv.shutdown()
            srv.server_close()


# ---------------------------------------------------------------- 掉线拉起
class FakeGlassPhone:
    def __init__(self):
        self.hb_age = 2000
        self.mode = "app"
        self.state = "Started"
        self.auto = False
        self.relaunch_ok = True
        self.relaunches = 0
        self.unsupported = False
        self.mode_calls = 0
        self.no_glass_dev = False
        self.audio_back = True
        self.ear_pos = 1000
        self.ear_field = True
        self.app = "GlassPhone 0.5.2"
        self.tried = None              # 0.5.3 的 /ear/relaunch 回 tried
        self.install_ok = True
        self.installs = 0
        self.install_unsupported = False
        self.wanted = "MIC"
        self.ear_starts = []
        self.calls = []

    def status_lite(self, timeout=8):
        gd = None if self.no_glass_dev else {"hb_age_ms": self.hb_age, "app_ver": "0.3.0", "rec": self.audio_back}
        if self.audio_back and self.wanted:
            self.ear_pos += 3200
        o = {"app": self.app, "session": {"mode": self.mode, "state": self.state}, "auto_reconnect": {"active": self.auto},
             "glass_dev": gd}
        if self.ear_field:
            o["ear"] = {"end_pos": self.ear_pos, "wanted": self.wanted}
        return o

    def relaunch_ear(self, how="auto", wait_ms=15000):
        if self.unsupported:
            raise Unsupported("/ear/relaunch")
        self.relaunches += 1
        self.calls.append("relaunch")
        if self.relaunch_ok:
            self.hb_age = 100
            return {"ok": True, "code": "RELAUNCHED", "how_used": "start", "elapsed_ms": 900}
        o = {"ok": False, "code": "NO_HEARTBEAT", "message": "没等到新心跳"}
        if self.tried is not None:
            o["tried"] = self.tried
        return o

    def install_ear(self, wait_ms=60000):
        if self.install_unsupported:
            raise Unsupported("/ear/install")
        self.installs += 1
        self.calls.append("install")
        self.wanted = None             # 同真手机：装包后的重建会话（手动重建）清掉录音意图
        if self.install_ok:
            self.hb_age = 100
        # 同真机：装包回调 false，但重建会话成功
        return {"ok": False, "op": "install", "callback": "onInstallAppResult", "result": False, "elapsed_ms": 8780,
                "reconnect": {"ok": True, "connect_result": "成功"}}

    def start_stream(self, which, source="MIC"):
        self.ear_starts.append((which, source))
        self.wanted = source
        return True, "HTTP 200"

    def request(self, method, path, params=None, timeout=None):
        assert path == "/mode" and params["type"] == "app"
        self.mode_calls += 1
        self.hb_age = 0

        class R:
            status = 200

            @staticmethod
            def json():
                return {"ok": True, "code": "OK"}
        return R()


class GlassWatchTests(unittest.TestCase):
    def mk(self, phone, **kw):
        c = copy.deepcopy(DEFAULTS)
        c["glasswatch"].update(dict({"audio_wait_s": 2.5}, **kw))
        self.clock = Clock()
        self.store = FakeStore()
        self.spoken = []
        return GlassWatch(phone, c, store=self.store, speak_fn=lambda t: self.spoken.append(t) or {"ok": True, "via": "glass"},
                          clock=self.clock)

    def test_fresh_heartbeat_does_nothing(self):
        p = FakeGlassPhone()
        w = self.mk(p)
        self.assertEqual(w.check_once(), "ok")
        p.hb_age = 29999
        self.assertEqual(w.check_once(), "ok")
        self.assertEqual(p.relaunches, 0)

    def test_stale_relaunch_speaks_and_records(self):
        p = FakeGlassPhone()
        w = self.mk(p)
        p.hb_age = 31000
        self.assertEqual(w.check_once(), "relaunched")
        self.assertEqual(p.relaunches, 1)
        self.assertEqual(self.spoken, ["眼镜端刚才掉线，已经重连"])
        recs = self.store.of("glass_relaunch")
        self.assertEqual(len(recs), 1)
        self.assertTrue(recs[0]["ok"])
        self.assertEqual(recs[0]["hb_age_ms"], 31000)
        self.assertTrue(recs[0]["spoken"])
        self.assertEqual(recs[0]["via"], "/ear/relaunch")

    def test_throttle_60s_and_give_up_after_3(self):
        p = FakeGlassPhone()
        p.app = "GlassPhone 0.5.3"                # 0.5.3：手机自己做冷启动，大脑三次都只调 /ear/relaunch
        p.relaunch_ok = False
        w = self.mk(p)
        p.hb_age = 60000
        self.assertEqual(w.check_once(), "relaunch_failed")
        self.assertEqual(self.spoken, [])
        self.clock.t += 30
        self.assertEqual(w.check_once(), "throttled")
        self.clock.t += 31                       # 隔 60 秒再试
        self.assertEqual(w.check_once(), "relaunch_failed")
        self.clock.t += 59
        self.assertEqual(w.check_once(), "throttled", "固定 60 秒，不退避也不提前")
        self.clock.t += 2
        self.assertEqual(w.check_once(), "gave_up")
        self.assertEqual(self.spoken, ["眼镜端连不上了"])
        self.clock.t += 600
        self.assertEqual(w.check_once(), "given_up", "停手后不再拉")
        self.assertEqual(p.relaunches, 3)
        recs = self.store.of("glass_relaunch")
        self.assertEqual(len(recs), 3)
        self.assertTrue(recs[-1]["gave_up"])
        # 心跳自己回来 → 恢复看护
        p.hb_age = 1000
        self.assertEqual(w.check_once(), "ok")
        self.assertFalse(w.given_up)
        p.hb_age = 40000
        p.relaunch_ok = True
        self.assertEqual(w.check_once(), "relaunched")
        self.assertEqual(p.installs, 0)

    # ---- 手机 0.5.2 时 relaunch 回 NO_HEARTBEAT → 下一次改调 /ear/install
    def test_052_no_heartbeat_then_install(self):
        p = FakeGlassPhone()
        p.relaunch_ok = False
        w = self.mk(p)
        w._wait_fresh = lambda t0, timeout_s: p.hb_age < 1000
        p.hb_age = 34000
        self.assertEqual(w.check_once(), "relaunch_failed")
        self.assertEqual(p.calls, ["relaunch"])
        self.clock.t += 59
        self.assertEqual(w.check_once(), "throttled", "兜底也照样隔 60 秒")
        self.clock.t += 2
        self.assertEqual(w.check_once(), "relaunched")
        self.assertEqual(p.calls, ["relaunch", "install"])
        self.assertEqual(p.ear_starts, [("ear", "MIC")], "装包清掉了录音意图 → 照原音源重开")
        r = self.store.of("glass_relaunch")[-1]
        self.assertEqual((r["via"], r["how_used"], r["code"], r["ok"], r["audio_ok"]), ("/ear/install", "install", "RELAUNCHED", True, True))
        self.assertEqual((r["install_cb"], r["install_result"], r["connect"]), ("onInstallAppResult", False, "成功"))
        self.assertEqual(r["phone_ver"], "0.5.2")
        self.assertTrue(r["spoken"])
        self.assertEqual(self.spoken, ["眼镜端刚才掉线，已经重连"])
        self.assertEqual(w.fails, 0)

    def test_052_install_also_fails_alternates_then_gives_up(self):
        p = FakeGlassPhone()
        p.relaunch_ok = False
        p.install_ok = False
        w = self.mk(p)
        w._wait_fresh = lambda t0, timeout_s: p.hb_age < 1000
        p.hb_age = 60000
        for _ in range(3):
            w.check_once()
            self.clock.t += 61
        self.assertEqual(p.calls, ["relaunch", "install", "relaunch"])
        self.assertTrue(w.given_up)
        self.assertEqual(self.spoken, ["眼镜端连不上了"])
        r = self.store.of("glass_relaunch")[1]
        self.assertEqual((r["via"], r["code"], r["ok"]), ("/ear/install", "NO_HEARTBEAT", False))

    def test_053_phone_does_cold_start_no_brain_install(self):
        # 版本号认不出来，但 /ear/relaunch 的返回里 tried 有 install → 手机已经做过冷启动
        p = FakeGlassPhone()
        p.app = "GlassPhone"
        p.tried = ["start", "session", "install"]
        p.relaunch_ok = False
        w = self.mk(p)
        p.hb_age = 60000
        w.check_once()
        self.clock.t += 61
        w.check_once()
        self.assertEqual(p.calls, ["relaunch", "relaunch"])
        self.assertEqual(self.store.of("glass_relaunch")[0]["tried"], ["start", "session", "install"])

    def test_install_fallback_switch_off(self):
        p = FakeGlassPhone()
        p.relaunch_ok = False
        w = self.mk(p, install_fallback=False)
        p.hb_age = 60000
        w.check_once()
        self.clock.t += 61
        w.check_once()
        self.assertEqual(p.calls, ["relaunch", "relaunch"])

    def test_install_unsupported_falls_back_to_relaunch(self):
        p = FakeGlassPhone()
        p.relaunch_ok = False
        p.install_unsupported = True
        w = self.mk(p)
        p.hb_age = 60000
        w.check_once()
        self.clock.t += 61
        w.check_once()
        self.assertEqual(p.calls, ["relaunch", "relaunch"])
        self.assertEqual(self.store.of("glass_relaunch")[1]["via"], "/ear/relaunch")

    def test_audio_not_back_is_not_install_trigger(self):
        # 只有 NO_HEARTBEAT 才改调 install；录音没回来（AUDIO_NOT_BACK）下一次照旧 relaunch
        p = FakeGlassPhone()
        p.audio_back = False
        w = self.mk(p)
        p.hb_age = 40000
        w.check_once()
        self.clock.t += 61
        p.hb_age = 40000
        w.check_once()
        self.assertEqual(p.calls, ["relaunch", "relaunch"])

    def test_audio_must_come_back(self):
        p = FakeGlassPhone()
        p.audio_back = False
        w = self.mk(p)
        p.hb_age = 40000
        self.assertEqual(w.check_once(), "relaunch_failed")
        r = self.store.of("glass_relaunch")[0]
        self.assertEqual((r["ok"], r["code"], r["audio_ok"]), (False, "AUDIO_NOT_BACK", False))
        self.assertEqual(self.spoken, [], "录音没回来不念「已经重连」")
        self.assertEqual(w.fails, 1)

    def test_audio_check_old_app_uses_rec_flag(self):
        p = FakeGlassPhone()
        p.ear_field = False
        w = self.mk(p)
        p.hb_age = 40000
        self.assertEqual(w.check_once(), "relaunched")
        self.assertEqual(self.store.of("glass_relaunch")[0]["audio_note"], "glass_dev.rec=true")

    def test_success_resets_backoff(self):
        p = FakeGlassPhone()
        p.relaunch_ok = False
        w = self.mk(p)
        p.hb_age = 60000
        w.check_once()
        self.clock.t += 60
        p.relaunch_ok = True
        self.assertEqual(w.check_once(), "relaunched")
        self.assertEqual(w.fails, 0)
        p.hb_age = 60000                        # 刚拉起又掉：60 秒内不重试
        self.clock.t += 10
        self.assertEqual(w.check_once(), "throttled")

    def test_skip_when_not_app_or_reconnecting(self):
        p = FakeGlassPhone()
        w = self.mk(p)
        p.hb_age = 99000
        p.mode = "cxr"
        self.assertEqual(w.check_once(), "not_app")
        p.mode = "app"
        p.auto = True
        self.assertEqual(w.check_once(), "auto_reconnect")
        p.auto = False
        p.state = "Connecting"
        self.assertEqual(w.check_once(), "session_Connecting")
        self.assertEqual(p.relaunches, 0)

    def test_missing_glass_dev_counts_from_first_seen(self):
        p = FakeGlassPhone()
        p.no_glass_dev = True
        w = self.mk(p)
        self.assertEqual(w.check_once(), "ok")
        self.clock.t += 31
        self.assertEqual(w.check_once(), "relaunched")

    def test_old_app_falls_back_to_mode_app(self):
        p = FakeGlassPhone()
        p.unsupported = True
        w = self.mk(p)
        p.hb_age = 40000
        w._wait_fresh = lambda t0, timeout_s: True
        self.assertEqual(w.check_once(), "relaunched")
        self.assertEqual(p.mode_calls, 1)
        self.assertEqual(self.store.of("glass_relaunch")[0]["via"], "/mode?type=app")

    def test_disabled(self):
        p = FakeGlassPhone()
        w = self.mk(p, enabled=False)
        p.hb_age = 99000
        self.assertEqual(w.check_once(), "disabled")


class GlassWatchMockPhoneTests(unittest.TestCase):
    """mock 用例：真的 Phone（HTTP）+ 假手机 mock_phone.py（端口 8789，不碰常驻大脑 / 真手机）。
    复现眼镜端 exit 后 /ear/relaunch 两步都拉不起（NO_HEARTBEAT），只有 /ear/install 重装冷启动能拉起。"""
    PORT = 8789

    @classmethod
    def setUpClass(cls):
        import subprocess
        cls.proc = subprocess.Popen([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "mock_phone.py"),
                                     "--port", str(cls.PORT), "--v052"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    start_new_session=True)
        cls.phone = Phone(f"http://127.0.0.1:{cls.PORT}")
        for _ in range(100):
            try:
                cls.phone.status_lite(timeout=1)
                return
            except PhoneError:
                time.sleep(0.1)
        raise RuntimeError("mock_phone 起不来（端口 8789 被占？）")

    @classmethod
    def tearDownClass(cls):
        import signal
        os.killpg(cls.proc.pid, signal.SIGTERM)
        cls.proc.wait(5)

    def mock(self, **q):
        r = self.phone.request("POST", "/_mock/glass", {k: v for k, v in q.items()})
        return r.json()

    def mk(self):
        c = copy.deepcopy(DEFAULTS)
        c["glasswatch"].update({"audio_wait_s": 3, "install_fresh_s": 5})
        self.clock = Clock()
        self.store = FakeStore()
        self.spoken = []
        return GlassWatch(self.phone, c, store=self.store, speak_fn=lambda t: self.spoken.append(t) or {"ok": True}, clock=self.clock)

    def test_052_relaunch_fails_install_revives(self):
        self.mock(hb="alive", relaunch_ok=0, install_ok=1, app_ver="0.5.2", relaunch_ms=300)
        w = self.mk()
        self.assertEqual(w.check_once(), "ok")
        g0 = self.mock(hb="dead")
        time.sleep(0.1)
        self.clock.t += 40
        # 心跳停了：mock 的 hb_age 从停的那一刻 +1.5 秒起算，这里直接把 stale 门槛压低
        w.stale_s = 1
        self.assertEqual(w.check_once(), "relaunch_failed")
        self.clock.t += 61
        self.assertEqual(w.check_once(), "relaunched")
        g = self.mock()
        self.assertEqual(g["relaunches"] - g0["relaunches"], 1)
        self.assertEqual(g["installs"] - g0["installs"], 1)
        self.assertEqual(g["ear_wanted"], "MIC", "装包清掉的录音意图被大脑重开了")
        self.assertGreaterEqual(g["ear_starts"], 1)
        recs = self.store.of("glass_relaunch")
        self.assertEqual([(r["via"], r["code"], r["ok"]) for r in recs],
                         [("/ear/relaunch", "NO_HEARTBEAT", False), ("/ear/install", "RELAUNCHED", True)])
        self.assertTrue(recs[1]["audio_ok"])
        self.assertEqual(self.spoken, ["眼镜端刚才掉线，已经重连"])

    def test_053_phone_does_install_itself(self):
        self.mock(hb="alive", relaunch_ok=0, install_ok=1, app_ver="0.5.3", relaunch_ms=300)
        w = self.mk()
        w.stale_s = 1
        g0 = self.mock(hb="dead")
        time.sleep(1.7)
        self.assertEqual(w.check_once(), "relaunched")
        g = self.mock()
        self.assertEqual((g["relaunches"] - g0["relaunches"], g["installs"] - g0["installs"]), (1, 1), "install 是手机自己做的")
        r = self.store.of("glass_relaunch")[0]
        self.assertEqual((r["via"], r["how_used"], r["tried"], r["phone_ver"]), ("/ear/relaunch", "install", ["start", "session", "install"], "0.5.3"))
        self.assertTrue(w.phone_cold)
        self.mock(app_ver="0.5.2", relaunch_ok=1)


# ---------------------------------------------------------------- 镜腿 FLAG_CANCELED
def kev(seq, act, t, flags=None, down=None, rep=0):
    m = f"dispatchKeyEvent KEYCODE_FOCUS(80) {act} repeat={rep} scan=528 dev=soc:touch-key t={t}"
    if flags is not None:
        m += f" flags={flags}"
    if down is not None:
        m += f" down={down}"
    return {"seq": seq, "type": "glass_key", "msg": m}


class CanceledKeyTests(unittest.TestCase):
    def test_parse_flags(self):
        k = parse_key(kev(1, "UP", 500, flags=40, down=100)["msg"])
        self.assertEqual((k["flags"], k["down_time"]), (40, 100))
        k = parse_key(kev(1, "UP", 500)["msg"])
        self.assertEqual((k["flags"], k["down_time"]), (None, None))

    def test_canceled_up_waits_for_real_up_short(self):
        sig = KeySignals()
        d = KeyDetector(signals=sig)
        self.assertIsNone(d.feed(kev(1, "DOWN", 1000, flags=8, down=1000)))
        kind, info = d.feed(kev(2, "UP", 1150, flags=40, down=1000))
        self.assertEqual(kind, CANCELED)
        self.assertEqual(info["held_ms"], 150)
        self.assertIsNotNone(d.down, "取消 UP 不结束这次按压")
        kind, info = d.feed(kev(3, "UP", 1300, flags=8, down=1000))
        self.assertEqual(kind, SHORT)
        self.assertEqual(info["held_ms"], 300)
        self.assertEqual([k for _, k, _ in sig.between(0, time.monotonic() + 1)], [CANCELED])

    def test_canceled_up_then_long(self):
        d = KeyDetector()
        d.feed(kev(1, "DOWN", 1000, flags=8, down=1000))
        self.assertEqual(d.feed(kev(2, "UP", 1100, flags=40, down=1000))[0], CANCELED)
        kind, _ = d.feed(kev(3, "UP", 2200, flags=8, down=1000))
        self.assertEqual(kind, LONG)

    def test_real_up_of_other_press_ignored(self):
        d = KeyDetector()
        d.feed(kev(1, "DOWN", 1000, down=1000))
        self.assertIsNone(d.feed(kev(2, "UP", 1200, flags=8, down=999)))
        self.assertIsNone(d.down)

    def test_old_format_still_works(self):
        d = KeyDetector()
        d.feed(kev(1, "DOWN", 1000))
        self.assertEqual(d.feed(kev(2, "UP", 1200))[0], SHORT)

    def test_sprite_broadcast_signal(self):
        sig = KeySignals()
        d = KeyDetector(signals=sig)
        kind, info = d.feed({"seq": 9, "type": "glass_key",
                             "msg": "broadcast com.android.action.ACTION_SPRITE_BUTTON_CLICK ordered=true aborted=false"})
        self.assertEqual(kind, SPRITE)
        self.assertEqual(len(sig.between(0, time.monotonic() + 1)), 1)
        self.assertIsNone(d.feed({"seq": 10, "type": "glass_key",
                                  "msg": "broadcast com.android.action.ACTION_SPRITE_BUTTON_DOWN ordered=true aborted=false"}))

    def test_signals_window_and_expiry(self):
        c = Clock(100.0)
        sig = KeySignals(keep_s=60, clock=c)
        sig.add(CANCELED)
        c.t = 103.0
        sig.add(SPRITE)
        self.assertEqual([k for _, k, _ in sig.between(99, 101)], [CANCELED])
        self.assertEqual(len(sig.between(99, 104)), 2)
        c.t = 200.0
        sig.add(SPRITE)
        self.assertEqual(len(sig.between(0, 300)), 1, "60 秒前的信号丢掉")


class CanceledNoRealUpTests(unittest.TestCase):
    """取消 UP 之后再也没有真 UP，老按压挂死、主人按了没回应。用真机事件序列（fixtures/keys_cancel_up.json）。"""

    REAL = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "keys_cancel_up.json")))["events"]

    def mk(self, clock=None):
        # 和 config 默认一致：短按 < 1.5 秒、长按 ≥ 2 秒、取消 UP 后等 600ms（手机时钟）/ 1.6 秒（大脑时钟）
        self.clock = clock or Clock(5000.0)
        self.sig = KeySignals(clock=self.clock)
        return KeyDetector((80,), 1500, 2000, 10, signals=self.sig, cancel_wait_ms=600, cancel_slack_ms=1000, clock=self.clock)

    def evs(self, a, b):
        return [e for e in self.REAL if a <= e["seq"] <= b]

    def run_seq(self, d, evs, tick_each=True):
        out = []
        for e in evs:
            for h in (d.feed(e), d.tick() if tick_each else None):
                if h and h[0] in (SHORT, LONG, "ambiguous"):
                    out.append((e["seq"], h[0], h[1]))
        return out

    def test_canceled_up_settles_on_sprite_click(self):
        d = self.mk()
        got = self.run_seq(d, self.evs(888, 897))
        self.assertEqual(len(got), 1, got)
        seq, kind, info = got[0]
        self.assertEqual((seq, kind), (897, SHORT), "看到 SPRITE_BUTTON_CLICK 就按取消 UP 结算 → 短按")
        self.assertEqual(info["held_ms"], 882820 - 882234)       # 586：取消 UP 的 t − DOWN 的 t
        self.assertEqual((info["via"], info["settled_by"]), ("canceled_up", "sprite_click"))
        self.assertIsNone(d.down)

    def test_canceled_up_without_click_settles_by_phone_ts(self):
        d = self.mk()
        got = self.run_seq(d, [e for e in self.evs(888, 896)])   # 没有 CLICK：最后一条是 SPRITE_BUTTON_UP（取消 UP 后 153ms）
        self.assertEqual(got, [])
        self.assertTrue(d.pending_cancel())
        # 手机来一条普通事件，时间戳已比取消 UP 晚 ≥600ms
        ts_cancel = next(e["ts"] for e in self.REAL if e["seq"] == 893)
        self.assertIsNone(d.feed({"seq": 898, "ts": ts_cancel + 599, "type": "audio", "msg": "已收 250 包"}), "599ms 还在等")
        h = d.feed({"seq": 899, "ts": ts_cancel + 600, "type": "audio", "msg": "已收 250 包"})
        self.assertEqual((h[0], h[1]["held_ms"], h[1]["settled_by"]), (SHORT, 586, "timeout"))

    def test_canceled_up_no_more_events_local_timeout(self):
        d = self.mk()
        self.run_seq(d, self.evs(888, 893))                        # 到取消 UP 为止，之后手机一条事件都没有
        self.assertTrue(d.pending_cancel())
        self.clock.t += 1.5
        self.assertIsNone(d.tick(), "1.5 秒还在等")
        self.clock.t += 0.2
        h = d.tick()
        self.assertEqual((h[0], h[1]["held_ms"], h[1]["settled_by"]), (SHORT, 586, "timeout_local"))
        self.assertIsNone(d.tick())

    def test_next_down_settles_pending_then_new_press_works(self):
        d = self.mk()
        self.run_seq(d, self.evs(888, 893), tick_each=False)
        # 下一次按压的 DOWN 来了（假设中间什么都没收到）：先结算上一次
        nxt = [e for e in self.REAL if e["seq"] >= 1167]            # seq 1167 起那次：DOWN → 取消 UP → 真 UP（298ms 后）→ CLICK
        h = d.feed(nxt[0])
        self.assertEqual((h[0], h[1]["held_ms"], h[1]["settled_by"]), (SHORT, 586, "next_down"))
        got = self.run_seq(d, nxt[1:])
        self.assertEqual([(s, k, i["held_ms"]) for s, k, i in got], [(1181, SHORT, 923174 - 922025)],
                         "新的一次照常等到真 UP、用真 UP 的时刻（1149ms）")

    def test_real_up_after_cancel_still_preferred(self):
        # seq 971 起那次：取消 UP（按下 1921ms）→ 373ms 后真 UP（2294ms）→ 长按，照旧
        d = self.mk()
        got = self.run_seq(d, self.evs(971, 1007))
        self.assertEqual([(s, k, i["held_ms"], i.get("via")) for s, k, i in got], [(1006, LONG, 2294, "up")])

    def test_whole_real_session(self):
        """整段序列：1578 含糊 / 短 586（只有取消 UP 的那次，补出来的）/ 长 2023 / 长 2294 / 长 2020 / 短 1149。"""
        d = self.mk()
        got = self.run_seq(d, self.REAL)
        brief = [(k, i["held_ms"]) for _, k, i in got]
        self.assertEqual(brief, [("ambiguous", 1578), (SHORT, 586), (LONG, 2023), (LONG, 2294), (LONG, 2020), (SHORT, 1149)], got)
        self.assertIsNone(d.down)

    def test_long_already_fired_then_cancel_no_double(self):
        d = self.mk()
        got = self.run_seq(d, self.evs(905, 970))                  # seq 905 起那次：repeat 到 2023ms 已判长按，之后取消 UP + CLICK + 2.4 秒后的真 UP
        self.assertEqual([(k, i["held_ms"]) for _, k, i in got], [(LONG, 2023)], "长按只触发一次")


# ---------------------------------------------------------------- 拍照撞车
class FakeCamPhone:
    """first_mode：'collide' = 第一张不回（等取消或超时），并在 0.2 秒后放撞车信号；'cxr_wins' = 放信号但 0.5 秒后照片照样回来；
    'timeout' = 没信号、超时。sdklog：信号后 sys_done_s 秒出现 isNullOrEmpty；None = sdklog 一直没有。"""

    def __init__(self, signals, first_mode="collide", sys_done_s=0.8, cancel_supported=True):
        self.signals = signals
        self.first_mode = first_mode
        self.sys_done_s = sys_done_s
        self.cancel_supported = cancel_supported
        self.calls = 0
        self.cancel_ev = threading.Event()
        self.sig_at = None
        self.cancels = 0
        self.lock = threading.Lock()

    def photo(self, w, h, q, timeout_ms):
        with self.lock:
            self.calls += 1
            n = self.calls
        if n == 1 and self.first_mode in ("collide", "cxr_wins"):
            def fire():
                time.sleep(0.2)
                self.sig_at = time.monotonic()
                self.signals.add(CANCELED, {"flags": 40})
                self.signals.add(SPRITE, {})
            threading.Thread(target=fire, daemon=True).start()
            if self.first_mode == "cxr_wins":
                time.sleep(0.5)
                return b"\xff\xd8first", "500"
            if self.cancel_ev.wait(timeout_ms / 1000):
                raise PhoneError("拍照失败 HTTP 200 code=CANCELED 取消等待")
            raise PhoneError("拍照失败 HTTP 200 code=TIMEOUT 没收到 onImageReceived")
        if n == 1 and self.first_mode == "timeout":
            time.sleep(timeout_ms / 1000)
            raise PhoneError("拍照失败 HTTP 200 code=TIMEOUT")
        time.sleep(0.1)
        return b"\xff\xd8retake", "100"

    def request(self, method, path, params=None, timeout=None):
        me = self

        class R:
            status = 200

            def __init__(self, o):
                self.o = o

            def json(self):
                return self.o
        if path == "/sdklog":
            if self.sys_done_s is None:
                return R({"last_seq": 5, "lines": []})
            done = self.sig_at is not None and time.monotonic() - self.sig_at >= self.sys_done_s
            if params.get("since", 0) >= 1 << 59:
                return R({"last_seq": 5, "lines": []})
            lines = [{"seq": 6, "msg": "cxrl-- onCurrentScenesNotify: isNullOrEmpty 0"}] if done else []
            return R({"last_seq": 6 if done else 5, "lines": lines})
        if path == "/photo/cancel":
            if not self.cancel_supported:
                r = R({"ok": False, "code": "NOT_FOUND"})
                r.status = 404
                return r
            me.cancels += 1
            me.cancel_ev.set()
            return R({"ok": True, "code": "CANCELED"})
        raise AssertionError(path)


class CollisionTests(unittest.TestCase):
    def mk(self, mode, **kw):
        c = copy.deepcopy(DEFAULTS)
        c["fast"].update(photo_timeout_ms=3000, collision_wait_s=2.0)
        self.sig = KeySignals()
        self.store = FakeStore()
        self.phone = FakeCamPhone(self.sig, mode, **kw)
        return Camera(self.phone, c, signals=self.sig, store=self.store)

    def test_collision_waits_system_then_retakes(self):
        cam = self.mk("collide")
        t0 = time.monotonic()
        shot = cam.take("press")
        dt = time.monotonic() - t0
        self.assertEqual(shot["data"], b"\xff\xd8retake")
        self.assertEqual(self.phone.calls, 2)
        self.assertEqual(self.phone.cancels, 1)
        self.assertLess(dt, 2.5, "系统拍完（0.8 秒）就该取消、补拍，不用等满 3 秒超时")
        rec = self.store.of("photo_collided")
        self.assertEqual(len(rec), 1)
        r = rec[0]
        self.assertTrue(r["collided"])
        self.assertEqual((r["first"], r["system_done"], r["cancel"], r["retake"]), ("canceled", "sdklog", "ok", "ok"))
        self.assertEqual(r["signal"], CANCELED)
        self.assertEqual(cam.stats["collided"], 1)
        self.assertEqual(cam.stats["collided_retake_ok"], 1)
        self.assertEqual(shot["collided"]["retake"], "ok")

    def test_no_sdklog_fixed_wait(self):
        cam = self.mk("collide", sys_done_s=None)
        t0 = time.monotonic()
        shot = cam.take("press")
        self.assertEqual(shot["data"], b"\xff\xd8retake")
        r = self.store.of("photo_collided")[0]
        self.assertEqual(r["system_done"], "fixed")
        self.assertGreaterEqual(time.monotonic() - t0, 2.0)

    def test_old_app_no_cancel_waits_timeout(self):
        cam = self.mk("collide", cancel_supported=False)
        t0 = time.monotonic()
        shot = cam.take("press")
        self.assertEqual(shot["data"], b"\xff\xd8retake")
        r = self.store.of("photo_collided")[0]
        self.assertEqual(r["first"], "timeout")
        self.assertIn("404", r["cancel"])
        self.assertGreaterEqual(time.monotonic() - t0, 3.0)

    def test_cxr_wins_no_retake(self):
        cam = self.mk("cxr_wins")
        shot = cam.take("press")
        self.assertEqual(shot["data"], b"\xff\xd8first")
        self.assertEqual(self.phone.calls, 1)
        r = self.store.of("photo_collided")[0]
        self.assertEqual((r["first"], r["retake"]), ("ok", None))

    def test_signal_before_photo_counts(self):
        cam = self.mk("timeout")
        self.sig.add(SPRITE, {})                 # 1 秒前就有 SPRITE 广播（取消 UP 早于真 UP）
        self.phone.sig_at = time.monotonic()
        self.phone.first_mode = "timeout"
        shot = cam.take("press")
        self.assertEqual(shot["data"], b"\xff\xd8retake")
        self.assertEqual(self.store.of("photo_collided")[0]["signal"], SPRITE)

    def test_plain_timeout_still_raises(self):
        cam = self.mk("timeout")
        with self.assertRaises(PhoneError):
            cam.take("press")
        self.assertEqual(self.phone.calls, 1)
        self.assertEqual(self.store.of("photo_collided"), [])
        self.assertEqual(cam.stats["timeouts"], 1)

    def test_no_signals_is_old_behaviour(self):
        c = copy.deepcopy(DEFAULTS)
        sig = KeySignals()
        ph = FakeCamPhone(sig, "ok")
        cam = Camera(ph, c)
        self.assertEqual(cam.take("press")["data"], b"\xff\xd8retake")

    def test_timeout_default_7000(self):
        self.assertEqual(DEFAULTS["fast"]["photo_timeout_ms"], 7000)


# ---------------------------------------------------------------- Opus
@unittest.skipUnless(opus.available(), "本机没有 libopus")
class OpusTests(unittest.TestCase):
    def test_pack_unpack(self):
        pk = [b"\x01" * 10, b"\x02" * 300, b"\x03"]
        self.assertEqual(opus.unpack(opus.pack(pk)), pk)
        with self.assertRaises(ValueError):
            opus.unpack(b"\x00\x05ab")

    def test_encode_decode_continuity(self):
        import math
        import struct
        pcm = b"".join(struct.pack("<h", int(8000 * math.sin(2 * math.pi * 300 * i / 16000))) for i in range(16000))
        enc = opus.OpusEncoder(32)
        dec = opus.OpusDecoder()
        out = b""
        pos = 0
        sizes = iter([5000, 7000, 9000, 11000] * 3)
        while len(pcm) - pos >= opus.FRAME_BYTES:     # 不整帧的块：剩下的下次接着编（同手机 X-Next-Pos）
            body, n = enc.encode_frames(pcm[pos:pos + next(sizes)])
            pos += n * opus.FRAME_BYTES
            out += dec.decode(body)
        self.assertEqual(len(out), pos)
        self.assertEqual(pos, 32000)
        self.assertEqual(opus.pack([]), b"")


if __name__ == "__main__":
    unittest.main(verbosity=1)
