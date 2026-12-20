#!/usr/bin/env python3
"""场景拍照走眼镜自己的摄像头（core/camera.py 眼镜帧后端，[scene] photo_source = "glass_hires"）。

  python3 brain/tests/test_scene_frames.py -v
单测用假手机；端到端起 tests/mock_phone.py --cam（自己挑空闲端口，测完按 pid 关），用真的 core.phone.Phone 走 HTTP，
模式切换用真的 core.modes.ModeManager。不联网、不花钱、不碰真手机。
覆盖：没变不拍高清、旧帧拒用、高清超时退小图、灭屏退回、漫游 → 场景 → 漫游相机持有者交接、开着取帧时绝不调 /photo。
"""
import copy
import io
import json
import os
import random
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
BRAIN = os.path.dirname(HERE)
sys.path.insert(0, BRAIN)
sys.path.insert(0, HERE)

from core import modes as M  # noqa: E402
from core import walk as W  # noqa: E402
from core.camera import Camera, CameraSkip, frame_age_s, glass_kind  # noqa: E402
from core.config import DEFAULTS  # noqa: E402
from core.phone import CamError, Phone, PhoneError  # noqa: E402
from core.pipeline import _frame_fresh  # noqa: E402
from core.scene import SceneMode, Session  # noqa: E402
import test_modes as tm  # noqa: E402

BLUR = open(os.path.join(HERE, "fixtures", "blur.jpg"), "rb").read()


def jpeg_of(seed, size=(480, 640), q=60):
    """一幅随机色块图（不同 seed 的 dHash 差得远，同 seed 字节完全一样）。"""
    from PIL import Image, ImageDraw
    rnd = random.Random(seed)
    w, h = size
    im = Image.new("RGB", size, tuple(rnd.randint(0, 255) for _ in range(3)))
    d = ImageDraw.Draw(im)
    for _ in range(14):
        x0, y0 = rnd.randint(0, w), rnd.randint(0, h)
        d.rectangle([x0, y0, x0 + rnd.randint(w // 10, w // 2), y0 + rnd.randint(h // 10, h // 2)],
                    fill=tuple(rnd.randint(0, 255) for _ in range(3)))
    bio = io.BytesIO()
    im.save(bio, "JPEG", quality=q)
    return bio.getvalue()


def wait_until(fn, timeout=5.0, step=0.02):
    t0 = time.time()
    while time.time() - t0 < timeout:
        v = fn()
        if v:
            return v
        time.sleep(step)
    return fn()


def scfg(**scene):
    c = copy.deepcopy(DEFAULTS)
    c["scene"].update({"photo_source": "glass_hires", "head_still_s": 0, "l0_enabled": False, "summary_enabled": False,
                       "glass_wait_ms": 200, "glass_start_wait_s": 1.0, "speak_notices": False, "wear_pause": False})
    c["scene"].update(scene)
    return c


class Store:
    def __init__(self):
        self.rows, self.saved = [], []
        self.dir = tempfile.mkdtemp(prefix="scene-frames-")

    def append(self, name, obj):
        self.rows.append((name, json.loads(json.dumps(obj, default=str))))     # 和真 Store 一样要能落 JSON

    def of(self, typ):
        return [o for n, o in self.rows if o.get("type") == typ]

    def save_bytes(self, sub, name, data):
        self.saved.append(name)
        return f"{sub}/{name}"

    def day_dir(self):
        return self.dir


class Display:
    def __init__(self):
        self.notices = []

    def notice(self, text):
        self.notices.append(text)
        return {"ok": True}


class FakeCamPhone:
    """假手机 GlassPhone 0.7.4 + 眼镜 GlassEar 0.5.3（照真 App 的回包写法）：持有者表、眼镜相机状态、手机存着的最新一帧
    （按手机时钟回 server_time / rx_at，旧帧照样回）、高清（延时 / 失败码 / CAM_NOT_RUNNING「cam_<state>（…）」）、/photo 记次数。"""

    def __init__(self, state="running"):
        self.caps = {"ear_cam": True, "ear_hires": True, "/ear/cam": True}
        self.routes_known, self.glass_ver, self.base = True, "0.5.3", "fake://phone"
        self.holders = {}
        self.state, self.reason = state, ""
        self.glass_unsupported = False
        self.latest, self.seq = None, 0
        self.hires_delay, self.hires_code, self.hires_queue, self.hires_n = 0.0, None, [], 0
        self.cam_calls, self.hires_calls, self.photo_calls = [], [], []
        self.cv = threading.Condition()

    def push(self, img, age_s=0.05, why="keep", diff=0.01):
        data = img if isinstance(img, bytes) else jpeg_of(img)
        with self.cv:
            self.seq += 1
            self.latest = {"seq": self.seq, "data": data, "rx": time.time() - age_s, "why": why, "diff": diff}
            self.cv.notify_all()
        return self.seq

    def _hdr(self):
        hs = sorted(self.holders)
        return {"epoch": 7, "cam_state": self.state if hs else "off", "cam_wanted": bool(hs), "holders": hs,
                "server_time": int(time.time() * 1000)}

    def cam(self, on=None, owner="walk", kick=False, wait_ms=2500, **params):
        with self.cv:
            self.cam_calls.append({"on": on, "owner": owner, "params": params, "t": time.time()})
            if self.glass_unsupported:
                return {"ok": False, "code": "GLASS_UNSUPPORTED", "message": "眼镜端 GlassEar 版本太老（假）", "cam": {}}
            if on:
                self.holders[owner] = params
            elif on is False:
                self.holders.clear() if owner == "*" else self.holders.pop(owner, None)
            return {"ok": True, "owner": owner,
                    "cam": {"glass_state": self.state if self.holders else "off", "glass_reason": self.reason}}

    def frame(self, after=None, wait_ms=0, owner=None, epoch=None):
        deadline = time.time() + min(wait_ms / 1000.0, 0.2)
        with self.cv:
            while True:
                fr = self.latest
                if fr is not None and (after is None or fr["seq"] > after):
                    return dict(self._hdr(), data=fr["data"], seq=fr["seq"], rx_at=int(fr["rx"] * 1000), why=fr["why"],
                                diff=fr["diff"], w=480, h=640, q=60, xfer_ms=50)
                left = deadline - time.time()
                if left <= 0:
                    return dict(self._hdr(), data=None)
                self.cv.wait(left)

    def frame_hires(self, w=1920, h=1080, q=80, wait_ms=12000, owner=None):
        with self.cv:
            self.hires_calls.append({"w": w, "h": h, "q": q, "owner": owner, "state": self.state, "t": time.time()})
            if not self.holders:
                raise CamError("CAM_OFF", "相机没开：先 POST /ear/cam?on=1&owner=…")
            if self.state not in ("running", "starting"):
                raise CamError("CAM_NOT_RUNNING", f"cam_{self.state}（{self.reason}）")
            delay, code = self.hires_delay, self.hires_code
            self.hires_n += 1
            data = self.hires_queue.pop(0) if self.hires_queue else jpeg_of(1000 + self.hires_n, (min(w, h), max(w, h)), q)
        if delay:
            time.sleep(min(delay, wait_ms / 1000.0))
            if delay > wait_ms / 1000.0:
                raise CamError("TIMEOUT", "高清帧没传回来（假）")
        if code:
            raise CamError(code, "高清没拍成（假）")
        now = int(time.time() * 1000)
        return {"data": data, "w": min(w, h), "h": max(w, h), "q": q, "server_time": now, "rx_at": now, "hires_ms": 300,
                "hires_id": self.hires_n, "rotated_by": "glass", "xfer_ms": 200}

    def photo(self, w=1920, h=1080, q=80, timeout_ms=15000):
        with self.cv:
            self.photo_calls.append({"state": self.state, "holders": sorted(self.holders)})
        return jpeg_of(999, (1080, 1920), 80), "500"

    def request(self, method, path, params=None, body=None, ctype=None, timeout=None):
        class R:
            status, ctype, headers, body = 200, "application/json", {}, b"{}"

            def json(self_):
                return {}
        return R()


class Rig:
    def __init__(self, ph=None, **scene):
        self.ph = ph or FakeCamPhone()
        self.cfg = scfg(**scene)
        self.cam = Camera(self.ph, self.cfg)
        self.g = None

    def begin(self):
        self.g = self.cam.glass_begin("scene")
        assert self.g is not None
        assert wait_until(lambda: "scene" in self.ph.holders and self.g.registered), "没登记上"
        return self.g

    def scene(self):
        st = Store()
        sc = SceneMode(self.cfg, self.ph, st, Display(), None, None, camera=self.cam)
        s = Session("通用", "t", self.cfg)
        sc.sess = s
        return sc, s, st

    def frames_seen(self, n):
        return wait_until(lambda: self.g.latest() is not None and self.g.latest()["n"] >= n, timeout=3)


# ============================================================ 单测（假手机）
class TestGlassBackend(unittest.TestCase):
    def tearDown(self):
        for r in getattr(self, "rigs", []):
            r.cam.glass_end("测试收尾")

    def rig(self, ph=None, **scene):
        r = Rig(ph, **scene)
        self.rigs = getattr(self, "rigs", []) + [r]
        return r

    def test_kind_and_age_helpers(self):
        self.assertEqual([glass_kind(x) for x in ("press", "voice_command", "command", "interval", "floor", "voice_new",
                                                  "head_turn", "first", "sentinel", "interval_retake")],
                         ["press", "press", "press", "timer", "timer", "timer", "event", "event", "event", "retake"])
        self.assertAlmostEqual(frame_age_s({"server_time": 10_000, "rx_at": 9_000}), 1.0)
        self.assertIsNone(frame_age_s({"server_time": None, "rx_at": 9_000}))       # 缺手机时钟 = 不认
        self.assertIsNone(frame_age_s({"server_time": 9_000, "rx_at": 10_000}))
        self.assertFalse(_frame_fresh({"data": b"x", "server_time": 1_000_000, "rx_at": 1_000_000 - 828_000}))   # 眼镜灭屏时手机还存着的旧帧
        self.assertTrue(_frame_fresh({"data": b"x", "server_time": 10_000, "rx_at": 9_000}))

    def test_begin_registers_scene_owner_fixed_hires_size(self):
        r = self.rig()
        r.begin()
        p = r.ph.holders["scene"]
        self.assertTrue(p["hi_ready"])
        self.assertEqual((p["hi_w"], p["hi_h"], p["hi_q"], p["w"], p["h"], p["q"], p["fps"]), (1280, 720, 70, 640, 480, 60, 1))
        r.ph.push(1)
        r.frames_seen(1)
        s1 = r.cam.take("first", check_sharp=True)
        self.assertEqual((s1["src"], s1["w"], s1["h"], s1["q"]), ("glass_hires", 720, 1280, 70))
        self.assertIsNotNone(s1["sharp"])
        self.assertEqual(s1["blur_min"], 15.0)
        s2 = r.cam.take("press")
        self.assertEqual((s2["src"], s2["q"]), ("glass_hires", 85))
        self.assertEqual({(c["w"], c["h"]) for c in r.ph.hires_calls}, {(1280, 720)}, "整场同一高清尺寸（换尺寸眼镜要重开会话）")
        self.assertEqual({c["owner"] for c in r.ph.hires_calls}, {"scene"})
        snap = r.cam.glass_end("测试")
        self.assertGreaterEqual(snap["frames"], 1)
        self.assertEqual(r.ph.holders, {}, "场景结束释放 owner=scene")
        self.assertEqual(r.ph.photo_calls, [])

    def test_unchanged_skips_hires(self):
        r = self.rig()
        r.begin()
        sc, s, st = r.scene()
        r.ph.push(1)
        r.frames_seen(1)
        first = sc._capture(s, "first")
        self.assertEqual(first["src"], "glass_hires")
        self.assertEqual(len(r.ph.hires_calls), 1)
        r.ph.push(1)                                   # 眼镜 5 秒保活帧：同一画面
        r.frames_seen(2)
        self.assertIsNone(sc._capture(s, "interval"))
        rec = st.of("photo")[-1]
        self.assertTrue(rec["unchanged"])
        self.assertEqual(rec["same_dist"], 0)
        self.assertIn("画面没变", rec["decision"])
        self.assertEqual(len(r.ph.hires_calls), 1, "画面没变不拍高清")
        self.assertEqual(s.stats["photo_same"], 1)
        self.assertTrue(any(n.endswith("-same.jpg") for n in st.saved), "没变的小图只存档")
        self.assertIs(r.cam.last, first, "没变的小图不进 last（不会被送模型）")
        self.assertGreater(s.last_capture_t, first["t"] - 0.01, "定时器照常往后排")
        # 同一画面但眼镜报变化大（比如屏幕上换了字，dHash 看不出）→ 照拍
        r.ph.push(1, why="change", diff=0.5)
        r.frames_seen(3)
        self.assertEqual(sc._capture(s, "interval")["src"], "glass_hires")
        self.assertEqual(len(r.ph.hires_calls), 2)
        # 换了画面 → 拍高清
        r.ph.push(2, why="change", diff=0.7)
        r.frames_seen(4)
        self.assertEqual(sc._capture(s, "floor")["src"], "glass_hires")
        self.assertEqual(len(r.ph.hires_calls), 3)
        # 转头 / 首张 / 补拍不做「没变」判断
        r.ph.push(2)
        r.frames_seen(5)
        self.assertEqual(sc._capture(s, "head_turn")["src"], "glass_hires")
        self.assertEqual(len(r.ph.hires_calls), 4)
        self.assertEqual(r.ph.photo_calls, [])

    def test_unchanged_has_max_skip(self):
        r = self.rig(glass_same_max_skip_s=0.4)
        r.begin()
        r.ph.push(1)
        r.frames_seen(1)
        r.cam.take("first", check_sharp=True)
        r.ph.push(1)
        r.frames_seen(2)
        self.assertTrue(r.cam.take("interval").get("unchanged"))
        time.sleep(0.45)
        self.assertEqual(r.cam.take("interval")["src"], "glass_hires", "连着省到 glass_same_max_skip_s 就照拍一张")

    def test_stale_frames_rejected(self):
        ph = FakeCamPhone()
        ph.push(1, age_s=828)                          # 真机：眼镜灭屏时手机还存着 828 秒前那帧
        r = self.rig(ph)
        g = r.begin()
        r.frames_seen(1)
        self.assertGreater(time.time() - g.latest()["t"], 800)
        self.assertIsNone(g.fresh(10))
        shot = r.cam.take("sentinel", max_age_s=10)
        self.assertEqual(shot["src"], "glass_hires", "哨兵：旧帧不复用，另拍高清")
        self.assertIsNone(g.ref, "手上只有旧帧：没有「没变不拍」的参照")
        r.cam.last = None
        ph.hires_code = "HIRES_FAILED"
        with self.assertRaises(PhoneError) as ce:
            r.cam.take("interval")
        self.assertIn("没有 2 秒内的小图", str(ce.exception))
        with self.assertRaises(PhoneError):
            r.cam.take("press")
        self.assertIsNone(r.cam.last, "旧帧绝不当照片")
        self.assertEqual(ph.photo_calls, [])

    def test_press_hires_timeout_uses_preview_default_4s(self):
        r = self.rig()
        r.begin()
        r.ph.push(1, age_s=0.3)
        r.frames_seen(1)
        r.ph.hires_delay = 5.5                         # 蓝牙堵：高清 5.5 秒才传回来
        t0 = time.time()
        shot = r.cam.take("press")
        dt = time.time() - t0
        self.assertEqual(shot["src"], "glass_preview")
        self.assertIn("4 秒没回", shot["fallback"])
        self.assertTrue(3.8 <= dt < 4.8, dt)
        self.assertTrue(wait_until(lambda: (r.cam.last or {}).get("src") == "glass_hires", timeout=4),
                        "晚到的高清记进最近一张（定时轮 / 哨兵还能用）")
        self.assertEqual(r.cam.last["reason"], "press_late")
        self.assertEqual(r.ph.photo_calls, [])

    def test_press_old_preview_waits_for_hires(self):
        r = self.rig(glass_press_hires_s=1.0)
        r.begin()
        r.ph.push(1, age_s=5.0)                        # 按下时手上的小图 5 秒前的（> 2 秒）：不拿它顶
        r.frames_seen(1)
        r.ph.hires_delay = 1.6
        t0 = time.time()
        shot = r.cam.take("press")
        self.assertEqual(shot["src"], "glass_hires")
        self.assertGreater(time.time() - t0, 1.5)
        # 等高清时来了新小图 → 用新小图
        r.ph.hires_delay = 3.0
        threading.Timer(1.3, lambda: r.ph.push(2, age_s=0.05)).start()
        t0 = time.time()
        shot = r.cam.take("voice_command")
        self.assertEqual(shot["src"], "glass_preview")
        self.assertTrue(1.2 < time.time() - t0 < 2.2)
        self.assertEqual(r.ph.photo_calls, [])

    def test_screen_off_press_falls_back_timer_skips(self):
        ph = FakeCamPhone(state="paused_bg")
        ph.reason = "界面不在前台（灭屏 / 转后台）"
        ph.push(1, age_s=828)
        r = self.rig(ph)
        g = r.begin()
        self.assertTrue(wait_until(lambda: g.cam_state == "paused_bg"))
        sc, s, st = r.scene()
        self.assertIsNone(sc._capture(s, "interval"))
        rec = st.of("photo")[-1]
        self.assertIn("paused_bg", rec["skipped"])
        self.assertEqual((s.stats["photo_skip_cam"], s.stats["photo_fail"]), (1, 0), "跳过不算拍照失败")
        self.assertEqual((ph.photo_calls, ph.hires_calls), ([], []))
        shot = r.cam.take("press")                     # 主人按镜腿：退回系统拍照（眼镜相机这时是关的）
        self.assertEqual((shot["src"], shot["glass_fallback"]), ("phone_photo", "paused_bg"))
        self.assertEqual([c["state"] for c in ph.photo_calls], ["paused_bg"])
        g.cam_state = "running"                        # 状态过时：以为在跑，高清回 CAM_NOT_RUNNING cam_paused_bg → 一样退回
        shot = r.cam.take("voice_command")
        self.assertEqual(shot["src"], "phone_photo")
        self.assertEqual(len(ph.photo_calls), 2)
        # 亮屏回来：照常走眼镜，不再调 /photo
        ph.state = "running"
        self.assertTrue(wait_until(lambda: g.cam_state == "running"))
        ph.push(3)
        r.frames_seen(2)
        self.assertEqual(r.cam.take("press")["src"], "glass_hires")
        self.assertEqual(len(ph.photo_calls), 2)
        self.assertTrue(all(c["state"] == "paused_bg" for c in ph.photo_calls), "只在眼镜相机开不了时调过 /photo")

    def test_screen_off_policy_none_and_all(self):
        r = self.rig(FakeCamPhone(state="paused_bg"), glass_bg_photo="none")
        r.begin()
        self.assertTrue(wait_until(lambda: r.g.cam_state == "paused_bg"))
        with self.assertRaises(CameraSkip):
            r.cam.take("press")
        self.assertEqual(r.ph.photo_calls, [])
        r2 = self.rig(FakeCamPhone(state="no_perm"), glass_bg_photo="all")
        r2.begin()
        self.assertTrue(wait_until(lambda: r2.g.cam_state == "no_perm"))
        self.assertEqual(r2.cam.take("interval")["src"], "phone_photo")
        self.assertEqual(len(r2.ph.photo_calls), 1)

    def test_never_photo_while_frames_on(self):
        r = self.rig()
        g = r.begin()
        sc, s, st = r.scene()
        r.ph.push(1)
        r.frames_seen(1)
        r.ph.hires_queue = [BLUR]                      # 第一张高清糊了 → 补拍改成再要一张高清
        shot = sc._capture(s, "head_turn")
        rec = st.of("photo")[-1]
        self.assertTrue(rec["retake"])
        self.assertEqual(rec["blurry_first"]["src"], "glass_hires")
        self.assertFalse(rec["blurry"])
        self.assertEqual((shot["src"], len(r.ph.hires_calls)), ("glass_hires", 2))
        # 眼镜相机被抢（waiting_retry）：高清拍不成、手上小图 5 秒前的（> 2 秒不顶）→ 这张失败，绝不改走 /photo
        r.ph.push(1, age_s=5.0)
        r.frames_seen(2)
        r.ph.state = "waiting_retry"
        time.sleep(0.3)
        self.assertIsNone(sc._capture(s, "interval"))
        self.assertEqual(s.stats["photo_fail"], 1)
        r.ph.state = "running"
        for code in ("TIMEOUT", "HIRES_FAILED", "NO_REPLY"):
            r.ph.hires_code = code
            with self.assertRaises(PhoneError):
                r.cam.take("head_turn")
        r.ph.hires_code = None
        # 手机丢了我们的登记（租期过了 / App 重启）：高清回 CAM_OFF → 当场补登记再拍
        with r.ph.cv:
            r.ph.holders.clear()
        shot = r.cam.take("head_turn")
        self.assertEqual(shot["src"], "glass_hires")
        self.assertTrue(wait_until(lambda: "scene" in r.ph.holders))
        self.assertEqual(r.ph.photo_calls, [], "取帧开着时一次 /photo 都没调")
        self.assertTrue(g.registered)

    def test_sentinel_reuses_recent_preview(self):
        r = self.rig()
        r.begin()
        r.ph.push(1, age_s=0.5)
        r.frames_seen(1)
        shot = r.cam.take("sentinel", max_age_s=10)
        self.assertEqual((shot["src"], shot["reused"]), ("glass_preview", "preview"))
        self.assertEqual(r.ph.hires_calls, [], "哨兵：10 秒内的小图直接用")
        self.assertIsNone(r.cam.last)

    def test_default_and_unsupported_fall_back_to_photo(self):
        ph = FakeCamPhone()
        cam = Camera(ph, copy.deepcopy(DEFAULTS))           # 代码默认 photo_source = phone_photo：老行为
        self.assertIsNone(cam.glass_begin("scene"))
        self.assertNotIn("src", cam.take("interval"))
        self.assertEqual((len(ph.photo_calls), ph.cam_calls), (1, []))
        ph2 = FakeCamPhone()
        ph2.caps = {"ear_cam": False}
        cam2 = Camera(ph2, scfg())
        self.assertIsNone(cam2.glass_begin("scene"))
        self.assertIn("/ear/cam", cam2.glass_note)
        cam2.take("interval")
        self.assertEqual(len(ph2.photo_calls), 1)
        ph3 = FakeCamPhone()
        ph3.glass_unsupported = True                        # 眼镜 GlassEar 太老：手机撤了登记 → 这场退回系统拍照
        cam3 = Camera(ph3, scfg())
        g = cam3.glass_begin("scene")
        self.assertTrue(wait_until(lambda: g.unsupported))
        self.assertNotIn("src", cam3.take("interval"))
        self.assertEqual(len(ph3.photo_calls), 1)
        cam3.glass_end("t")
        ph4 = FakeCamPhone()
        ph4.glass_ver = "0.5.2"
        self.assertIsNone(Camera(ph4, scfg()).glass_begin("scene"))

    def test_wear_pause_releases_and_resumes(self):
        r = self.rig()
        g = r.begin()
        sc, s, st = r.scene()
        sc.pause_wear(s, 61)
        self.assertTrue(wait_until(lambda: "scene" not in r.ph.holders), "摘下暂停：放掉眼镜相机")
        shot = r.cam.take("press")                     # 暂停中主人还按了：相机没人用，退回系统拍照
        self.assertEqual(shot["src"], "phone_photo")
        sc.resume_wear(s, 10)
        self.assertTrue(wait_until(lambda: "scene" in r.ph.holders and g.registered), "戴回重新登记")

    def test_scene_start_stop_wires_glass(self):
        r = self.rig(photo_first_delay_s=0.2)
        r.ph.push(1)
        st = Store()
        sc = SceneMode(r.cfg, r.ph, st, Display(), None, None, camera=r.cam)
        sc.start("测试")
        self.assertTrue(wait_until(lambda: "scene" in r.ph.holders))
        self.assertTrue(wait_until(lambda: st.of("photo"), timeout=4))
        self.assertEqual(st.of("photo")[0]["src"], "glass_hires")
        on = [o for o in st.of("scene") if o.get("action") == "on"][0]
        self.assertEqual(on["photo_src"], "glass_hires")
        sc.stop("测试")
        self.assertEqual(r.ph.holders, {}, "场景关：owner=scene 已释放（stop 返回前）")
        off = [o for o in st.of("scene") if o.get("action") == "off"][0]
        self.assertGreaterEqual(off["glass"]["registers"], 1)
        self.assertIsNone(r.cam.glass)
        self.assertEqual(r.ph.photo_calls, [])


# ============================================================ 端到端（mock_phone --cam + 真 Phone + 真 ModeManager）
class GlassOps(tm.FakeOps):
    """模式总管的 ops：场景 = 真 SceneMode（眼镜帧后端），漫游 = 真 walk.GlassFrameSource（owner=walk），
    cam_off = 真 BrainOps.cam_off（同一份代码，self.b.phone 换成这台假手机）。"""

    def __init__(self, phone, scene):
        super().__init__()
        self.phone, self.scene, self.walk_src = phone, scene, None
        self._brain_ops = types.SimpleNamespace(b=types.SimpleNamespace(phone=phone))

    def start_scene(self, kind):
        super().start_scene(kind)
        self.scene.start("模式总管", kind=kind)

    def stop_scene(self, why):
        self.scene.stop(why)
        return super().stop_scene(why)

    def start_walk(self, on_text):
        super().start_walk(on_text)
        self.walk_src = W.GlassFrameSource(self.phone, {"glass_wait_ms": 300}, camera=None)
        self.walk_src.start()

    def stop_walk(self, why):
        src, self.walk_src = self.walk_src, None
        if src is not None:
            src.stop()
        return super().stop_walk(why)

    def cam_off(self, owner, why):
        self.calls.append(("cam_off", owner))
        M.BrainOps.cam_off(self._brain_ops, owner, why)


class TestSceneFramesMock(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        def free_port():
            so = socket.socket()
            so.bind(("127.0.0.1", 0))
            port = so.getsockname()[1]
            so.close()
            assert port not in (8765, 8781, 8783, 8799)
            return port
        cls.port = free_port()
        cls.proc = subprocess.Popen([sys.executable, os.path.join(HERE, "mock_phone.py"), "--port", str(cls.port), "--cam",
                                     "--cam-gen-s", "0.3"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{cls.port}/status", timeout=1).read()
                break
            except Exception:  # noqa: BLE001
                time.sleep(0.1)
        else:
            raise RuntimeError("mock_phone 没起来")

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        try:
            cls.proc.wait(5)
        except Exception:  # noqa: BLE001
            cls.proc.kill()

    def _post(self, path, **q):
        url = f"http://127.0.0.1:{self.port}{path}" + ("?" + urllib.parse.urlencode(q) if q else "")
        req = urllib.request.Request(url, data=b"" if q else None, method="POST" if q else "GET")
        return json.loads(urllib.request.urlopen(req, timeout=5).read())

    def mock(self, **q):
        return self._post("/_mock/cam", **q)

    def holders(self):
        return [h["owner"] for h in self.mock()["cam"]["holders"]]

    def setUp(self):
        self.mock(restart=1, bg=0, hires_delay_s=0, hires_fail="", starting_s=0, preempt_s=0.5, gen_s=0.3)
        self._post("/_mock/photo", mode="same")
        self.phone = Phone(f"http://127.0.0.1:{self.port}")
        self.phone.probe_caps()
        self.assertTrue(self.phone.caps.get("ear_cam") and self.phone.caps.get("ear_hires"), "mock 的 routes 照真 App 写，能力认得出")
        m = self.mock()
        self.p0, self.r0, self.h0 = m["photo_while_cam"], m["photo_while_running"], len(m["hires_log"])

    def test_e2e_modes_walk_scene_walk_handoff(self):
        cfg = scfg(photo_first_delay_s=0.3)
        cam = Camera(self.phone, cfg)
        st = Store()
        sc = SceneMode(cfg, self.phone, st, Display(), None, None, camera=cam)
        ops = GlassOps(self.phone, sc)
        m, _, mono, _ = tm.make(ops=ops)
        self.mock(starting_s=0.4)                      # 眼镜从关到开相机先 starting 0.4 秒
        m.start()
        self.assertEqual(self.holders(), [])
        m.request(M.WALK, "测试", wait=True)
        self.assertTrue(wait_until(lambda: self.holders() == ["walk"], timeout=4), self.holders())
        mono.t += 10
        m.request(M.SCENE, "测试", wait=True)          # 漫游 → 场景：walk 先放（漫游自己 + 模式总管兜底），scene 登记
        self.assertNotIn("walk", self.holders())
        self.assertTrue(wait_until(lambda: self.holders() == ["scene"], timeout=4), self.holders())
        self.assertTrue(wait_until(lambda: st.of("photo"), timeout=6), "场景第一张")
        rec = st.of("photo")[0]
        self.assertEqual((rec.get("src"), rec.get("ok")), ("glass_hires", True), rec)
        self.assertEqual((rec["w"], rec["h"]), (720, 1280))
        mono.t += 10
        m.request(M.WALK, "测试", wait=True)           # 场景 → 漫游：scene 在 stop 里同步放掉
        self.assertNotIn("scene", self.holders())
        self.assertTrue(wait_until(lambda: self.holders() == ["walk"], timeout=4), self.holders())
        mono.t += 10
        m.request(M.STANDBY, "测试", wait=True)        # 进待命：模式总管释放全部
        self.assertTrue(wait_until(lambda: self.holders() == [], timeout=4), self.holders())
        mm = self.mock()
        self.assertEqual(mm["cam"]["glass_state"], "off")
        self.assertEqual(mm["photo_while_cam"] - self.p0, 0, "整个过程一次 /photo 都没调")
        scene_hi = [x for x in mm["hires_log"][self.h0:] if x["owner"] == "scene"]
        self.assertTrue(scene_hi)
        self.assertEqual({(x["w"], x["h"]) for x in scene_hi}, {(1280, 720)})
        self.assertIn(("cam_off", "walk"), ops.calls)
        self.assertEqual(ops.overlap, 0)

    def test_e2e_scene_paths(self):
        cfg = scfg()
        cam = Camera(self.phone, cfg)
        g = cam.glass_begin("scene")
        self.addCleanup(cam.glass_end, "测试收尾")
        self.assertTrue(wait_until(lambda: self.holders() == ["scene"], timeout=4))
        self.assertTrue(wait_until(lambda: g.fresh(1.0) is not None, timeout=4), "小图在来")
        sc = SceneMode(cfg, self.phone, Store(), Display(), None, None, camera=cam)
        s = Session("通用", "t", cfg)
        sc.sess = s
        st = sc.store
        # 1. 首张：高清 720×1280（同一相机会话，hi_ready 常备）
        shot = sc._capture(s, "first")
        self.assertEqual((shot["src"], shot["w"], shot["h"]), ("glass_hires", 720, 1280))
        n_hi = len(self.mock()["hires_log"])
        # 2. 画面没变（mock 每 0.3 秒一帧同一底图）→ 不拍高清
        n = g.latest()["n"]
        self.assertTrue(wait_until(lambda: g.latest()["n"] > n, timeout=2))
        self.assertIsNone(sc._capture(s, "interval"))
        self.assertTrue(st.of("photo")[-1]["unchanged"])
        self.assertEqual(len(self.mock()["hires_log"]), n_hi)
        # 3. 画面在变 → 拍高清
        self._post("/_mock/photo", mode="different")
        n = g.latest()["n"]
        self.assertTrue(wait_until(lambda: g.latest()["n"] > n + 1, timeout=2))
        self.assertEqual(sc._capture(s, "interval")["src"], "glass_hires")
        self.assertEqual(len(self.mock()["hires_log"]), n_hi + 1)
        self._post("/_mock/photo", mode="same")
        # 4. 蓝牙堵（高清 6 秒才传完）：快反单击 4 秒后先用小图；晚到的高清记进 last
        self.mock(hires_delay_s=6)
        t0 = time.time()
        shot = cam.take("press")
        self.assertEqual(shot["src"], "glass_preview")
        self.assertTrue(3.8 <= time.time() - t0 < 5.0, time.time() - t0)
        self.mock(hires_delay_s=0)
        self.assertTrue(wait_until(lambda: (cam.last or {}).get("reason") == "press_late", timeout=4))
        # 5. 灭屏：定时拍跳过；按镜腿退回系统拍照（眼镜相机这时关着，不算「开着取帧调 /photo」）
        self.mock(bg=1)
        self.assertTrue(wait_until(lambda: g.cam_state == "paused_bg", timeout=3))
        with self.assertRaises(CameraSkip):
            cam.take("interval")
        shot = cam.take("press")
        self.assertEqual((shot["src"], shot["glass_fallback"]), ("phone_photo", "paused_bg"))
        # 手机这时回的是旧帧：一律按手机时钟算龄，旧帧不用
        self.mock(age_latest_s=828)
        fr = self.phone.frame(owner="scene")
        self.assertGreater(frame_age_s(fr), 800)
        self.assertFalse(_frame_fresh(fr))
        mm = self.mock()
        self.assertEqual(mm["photo_while_cam"] - self.p0, 1)
        self.assertEqual(mm["photo_while_running"] - self.r0, 0, "眼镜相机在跑时一次 /photo 都没调")
        # 6. 亮屏回来（系统拍照占相机 0.5 秒后放）：照常走眼镜高清
        self.mock(bg=0)
        self.assertTrue(wait_until(lambda: g.cam_state == "running" and g.fresh(1.0) is not None, timeout=5))
        self.assertEqual(cam.take("head_turn")["src"], "glass_hires")
        cam.glass_end("测试")
        self.assertTrue(wait_until(lambda: self.holders() == [], timeout=3))
        mm = self.mock()
        self.assertEqual(mm["photo_while_running"] - self.r0, 0)
        self.assertEqual({(x["w"], x["h"]) for x in mm["hires_log"][self.h0:] if x["owner"] == "scene"}, {(1280, 720)})


if __name__ == "__main__":
    unittest.main()
