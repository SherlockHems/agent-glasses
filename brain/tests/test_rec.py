#!/usr/bin/env python3
"""第一视角录像：core/rec.py 客户端 + 自动开停 + 口令、tools/rec/pull.py 拉取 / 核对 / 续传、
tools/rec/render.py 合成（用 ffmpeg 现造的合成录像）。

  cd brain && python3 -m unittest tests.test_rec -v

起 tests/mock_phone.py --rec（自己挑空闲端口，测完按 pid 关），不碰真手机 / 常驻大脑。
"""
import atexit
import io
import json
import math
import os
import random
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
import wave
from contextlib import redirect_stderr, redirect_stdout

HERE = os.path.dirname(os.path.abspath(__file__))
BRAIN = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, BRAIN)
sys.path.insert(0, os.path.join(BRAIN, "tools", "rec"))

from core import modes as M  # noqa: E402
from core import rec as R  # noqa: E402
from core.config import load_config  # noqa: E402
from core.phone import Phone, PhoneError, Unsupported  # noqa: E402

import pull as P  # noqa: E402
import render as RD  # noqa: E402

FFMPEG = RD.FFMPEG
OPEN = urllib.request.build_opener(urllib.request.ProxyHandler({}))
TOKEN = "rec" + "T" * 29          # 测试用的假口令


def setUpModule():
    """这组测试（连同它起的子进程）的临时文件全放进一个目录，跑完整个删掉；中途 Ctrl-C 也删。"""
    global _TMP
    _TMP = (tempfile.tempdir, os.environ.get("TMPDIR"), tempfile.mkdtemp(prefix="brain-test-rec-"))
    tempfile.tempdir = os.environ["TMPDIR"] = _TMP[2]
    atexit.register(shutil.rmtree, _TMP[2], ignore_errors=True)


def tearDownModule():
    tempfile.tempdir, env, d = _TMP
    os.environ.pop("TMPDIR", None)
    if env is not None:
        os.environ["TMPDIR"] = env
    shutil.rmtree(d, ignore_errors=True)


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class Mock:
    """起一个 mock_phone.py；rec=False = 老 App（没有 /ear/rec）。"""

    def __init__(self, rec=True, rec_dir=None, remote=False):
        self.port = free_port()
        self.rport = free_port() if remote else None
        self.dir = rec_dir or tempfile.mkdtemp(prefix="rec_mock_")
        cmd = [sys.executable, os.path.join(HERE, "mock_phone.py"), "--port", str(self.port)]
        if rec:
            cmd += ["--rec", "--rec-dir", self.dir]
        if remote:
            cmd += ["--remote-port", str(self.rport), "--token", TOKEN]
        self.proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.url = f"http://127.0.0.1:{self.port}"
        for _ in range(100):
            try:
                with OPEN.open(self.url + "/status", timeout=1):
                    break
            except OSError:
                time.sleep(0.1)

    def get(self, path):
        with OPEN.open(self.url + path, timeout=5) as r:
            return json.loads(r.read())

    def post(self, path):
        req = urllib.request.Request(self.url + path, data=b"", method="POST")
        with OPEN.open(req, timeout=5) as r:
            return json.loads(r.read())

    def close(self):
        self.proc.terminate()
        try:
            self.proc.wait(5)
        except subprocess.TimeoutExpired:
            self.proc.kill()


# ============================================================ 合成录像（ffmpeg + numpy 现造）
def _write_wav(path, x, rate):
    x = [max(-32767, min(32767, int(v * 32767))) for v in x]
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"".join(int(v).to_bytes(2, "little", signed=True) for v in x))


def _bursts(rate, dur, at, seed=1):
    """在 at 列表的时刻放 1 秒「像说话」的调制噪声（互相关好对）→ list。"""
    rnd = random.Random(seed)
    x = [0.0] * int(dur * rate)
    for t0 in at:
        a = int(t0 * rate)
        for i in range(int(0.9 * rate)):
            if a + i < len(x):
                env = 0.5 * (1 - math.cos(2 * math.pi * i / (0.9 * rate)))
                x[a + i] += 0.4 * env * (rnd.random() * 2 - 1) * (0.6 + 0.4 * math.sin(2 * math.pi * 4 * i / rate))
    return x


def make_take(d, dur=20.0, segs=2, cam_photo=None, hud_png=None, echo_delay=0.35, latency_ms=80, mic_start=True,
              t0_wall=None, seg_names=None):
    """造一条和眼镜端录出来一样的录像目录：cam_00N.mp4（720×1280 竖图 30fps，每段 dur/segs 秒）、hud_000.mp4（480×380 15fps）、
    mic.wav（16k：环境 440Hz 小声 + 「对方说话」+ play 的回声晚 echo_delay 秒）、play.wav（24k：Nova 说话）、meta.json。"""
    os.makedirs(d, exist_ok=True)
    seg = dur / segs
    t0_ns = 5_000_000_000_000
    files = []
    pats = ["testsrc2", "smptehdbars", "rgbtestsrc", "testsrc"]
    for i in range(segs):
        name = f"cam_{i:03d}.mp4"
        if cam_photo:
            src = ["-loop", "1", "-framerate", "30", "-t", str(seg), "-i", cam_photo]
            vf = (f"scale=900:1600,crop=720:1280:x='90+60*sin(2*PI*(t+{i * seg})/8)':y='160+80*cos(2*PI*(t+{i * seg})/11)',"
                  "format=yuv420p")
        else:
            src = ["-f", "lavfi", "-i", f"{pats[i % len(pats)]}=s=720x1280:r=30:d={seg}"]
            vf = "format=yuv420p"
        subprocess.run([FFMPEG, "-v", "error", "-y", *src, "-vf", vf, "-t", str(seg), "-r", "30", "-c:v", "libx264",
                        "-preset", "ultrafast", "-g", "30", os.path.join(d, name)], check=True)
        files.append({"name": name, "kind": "cam", "seg": i, "start_ns": t0_ns + int(i * seg * 1e9),
                      "end_ns": t0_ns + int((i + 1) * seg * 1e9), "frames": int(seg * 30), "w": 720, "h": 1280, "fps": 30,
                      "rotation_applied": True})
    if hud_png:
        src = ["-loop", "1", "-framerate", "15", "-t", str(dur), "-i", hud_png]
        vf = ("scale=480:380,format=rgb24,drawbox=x='20+mod(t*40,380)':y=345:w=60:h=6:color=0x22ff66@1:t=fill,"
              "format=yuv420p")
    else:
        src = ["-f", "lavfi", "-i", f"color=c=black:s=480x380:r=15:d={dur}"]
        vf = ("drawbox=x=30:y=30:w=420:h=60:color=0x00ff66@1:t=3,"
              "drawbox=x='mod(t*80,400)':y=200:w=80:h=40:color=0x00ff66@1:t=fill,format=yuv420p")
    subprocess.run([FFMPEG, "-v", "error", "-y", *src, "-vf", vf, "-t", str(dur), "-r", "15", "-c:v", "libx264",
                    "-preset", "ultrafast", os.path.join(d, "hud_000.mp4")], check=True)
    files.append({"name": "hud_000.mp4", "kind": "hud", "seg": 0, "start_ns": t0_ns, "end_ns": t0_ns + int(dur * 1e9),
                  "frames": int(dur * 15), "w": 480, "h": 380, "fps": 15, "rotation_applied": False})
    play_at = [t for t in (2.0, 7.5, 13.0, 17.0) if t < dur - 1.5]
    play = _bursts(24000, dur, play_at, seed=7)
    _write_wav(os.path.join(d, "play.wav"), play, 24000)
    other = _bursts(16000, dur, [t for t in (4.5, 10.0, 15.0) if t < dur - 1.5], seed=3)
    mic = [0.02 * math.sin(2 * math.pi * 440 * i / 16000) + o for i, o in enumerate(other)]
    # play 的回声：24k → 16k（取 3 个里的 2 个点的简单降采样够用），晚 latency + echo_delay 秒（meta 只知道 latency）
    lag = int((latency_ms / 1000.0 + echo_delay) * 16000)
    for i in range(len(mic)):
        j = i - lag
        if 0 <= j and int(j * 1.5) < len(play):
            mic[i] += 0.35 * play[int(j * 1.5)]
    _write_wav(os.path.join(d, "mic.wav"), mic, 16000)
    t0_wall = t0_wall or time.time()
    meta = {"id": os.path.basename(d), "app_ver": "synthetic", "t0_wall_ms": int(t0_wall * 1000), "t0_elapsed_ns": t0_ns,
            "files": files, "mic": {"rate": 16000, "start_ns": t0_ns, "samples": len(mic), "gaps": []},
            "play": {"rate": 24000, "start_ns": t0_ns, "samples": len(play), "latency_ms_est": latency_ms},
            "stop_reason": "user", "errors": []}
    if not mic_start:
        meta["mic"].pop("start_ns")
    with open(os.path.join(d, "meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=1)
    return d


def loudness(path):
    p = subprocess.run([FFMPEG, "-hide_banner", "-nostats", "-i", path, "-af", "ebur128", "-f", "null", "-"],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    txt = p.stderr.decode("utf-8", "replace")
    k = txt.rfind("Integrated loudness:")
    seg = txt[k:k + 200]
    for tok in seg.split():
        try:
            return float(tok)
        except ValueError:
            continue
    return None


# ============================================================ 口令（纯本地）
class FakePhone:
    """只记调用的假手机（_guarded 照 core.phone.Phone 的签名）。mode: ok / old（404）/ broken（连不上）。"""

    class _R:
        def __init__(self, obj, status=200):
            self.status, self.ctype, self.body = status, "application/json", json.dumps(obj).encode()

        def json(self):
            return json.loads(self.body)

    def __init__(self, mode="ok"):
        self.mode, self.calls, self.caps = mode, [], {}
        self.rec = None
        self.n = 0
        self.cam_fail = 0          # 前几次 /start 回 CAM（相机还在 starting）

    def _guarded(self, route, method, path, params=None, timeout=None):
        self.calls.append((method, path, dict(params or {})))
        if self.mode == "broken":
            raise PhoneError("连不上（测试）")
        if self.mode == "old":
            self.caps[route] = False
            raise Unsupported(route)
        self.caps[route] = True
        if path.endswith("/start"):
            if self.cam_fail > 0:
                self.cam_fail -= 1
                return self._R({"ok": False, "code": "CAM", "err": "5 秒没拿到相机帧：cam starting cam on"})
            if self.rec:
                return self._R({"ok": False, "code": "BUSY", "id": self.rec})
            self.n += 1
            self.rec = f"20260131_1200{self.n:02d}" + (f"_{params.get('tag')}" if params.get("tag") else "")
            return self._R({"ok": True, "id": self.rec, "w": 1280, "h": 720, "fps": 30, "hud": True, "started_wall_ms": 1})
        if path.endswith("/stop"):
            if not self.rec:
                return self._R({"ok": False, "code": "IDLE"})
            rid, self.rec = self.rec, None
            return self._R({"ok": True, "id": rid, "dur_s": 3.0, "bytes": 100, "files": [], "stop_reason": "user"})
        if path.endswith("/status"):
            return self._R({"ok": True, "recording": bool(self.rec), "id": self.rec})
        return self._R({"ok": True, "takes": []})

    def starts(self):
        return [c[2].get("tag") for c in self.calls if c[1].endswith("/start")]

    def stops(self):
        return sum(1 for c in self.calls if c[1].endswith("/stop"))


def cfg_rec(**over):
    cfg = load_config()
    cfg["walk"]["name"], cfg["walk"]["name_alias"] = "Nova", ["诺娃"]
    cfg["rec"].update(over)
    return cfg


class TestVoice(unittest.TestCase):
    def setUp(self):
        self.ph = FakePhone()
        self.r = R.RecAuto(cfg_rec(), lambda: self.ph, threaded=False)

    def test_hits(self):
        for t in ("开始录像", "开始录像。", "Nova，开始录像", "诺娃开始录制"):
            self.ph.rec = None
            self.r._clear_rec()
            self.assertTrue(self.r.voice(t), t)
        self.assertEqual(len(self.ph.starts()), 4)
        self.assertTrue(self.r.voice("停止录像"))
        self.assertEqual(self.ph.stops(), 1)

    def test_misses(self):
        for t in ("不要开始录像", "别停止录像", "", "录像", "我们昨天说好了今天下午要开始录像然后再去吃饭"):
            self.assertFalse(self.r.voice(t), t)
        self.assertEqual(self.ph.calls, [])

    def test_disabled(self):
        r = R.RecAuto(cfg_rec(voice=False), lambda: self.ph, threaded=False)
        self.assertFalse(r.voice("开始录像"))
        r = R.RecAuto(cfg_rec(enabled=False), lambda: self.ph, threaded=False)
        self.assertFalse(r.voice("开始录像"))


# ============================================================ 自动开停（模式总管 + 假手机）
def make_mgr(phone, threaded=False, **over):
    from tests.test_modes import Clock, FakeOps   # noqa: PLC0415

    class Ops(FakeOps):
        def rec_phone(self):
            return phone
    cfg = cfg_rec(**over)
    ops = Ops()
    m = M.ModeManager(cfg, ops, path=os.path.join(tempfile.mkdtemp(prefix="modes-rec-"), "modes.json"), mono=Clock(),
                      threaded=threaded)
    m.c["notice_hold_s"] = 0
    return m, ops


class TestAuto(unittest.TestCase):
    def test_walk_eq_plain_standby(self):
        ph = FakePhone()
        m, ops = make_mgr(ph)
        m.start()
        self.assertEqual(ph.calls, [], "开机待命：不碰录像（本地记的没在录）")
        m.request(M.WALK, "测试", wait=True)
        self.assertEqual(ph.starts(), ["walk"])
        self.assertTrue(m.status()["rec"]["recording"])
        self.assertEqual(m.status()["rec"]["key"], "walk")
        m.mono.t += 10
        m.request(M.SCENE, "测试", pack="eq", wait=True)
        self.assertEqual(ph.stops(), 1, "离开漫游先停")
        self.assertEqual(ph.starts(), ["walk", "eq"], "进情商开一条新的")
        m.mono.t += 10
        m.request(M.SCENE, "测试", pack="plain", wait=True)
        self.assertEqual(ph.stops(), 2, "情商 → 正常（同模式换包）也停")
        self.assertEqual(ph.starts(), ["walk", "eq"], "正常模式不在 auto 里")
        self.assertFalse(m.status()["rec"]["recording"])
        m.mono.t += 10
        m.request(M.STANDBY, "测试", wait=True)
        self.assertEqual(ph.stops(), 2, "没在录：进待命不再打手机")

    def test_manual_survives_switch_until_standby(self):
        ph = FakePhone()
        m, ops = make_mgr(ph)
        m.start()
        m.request(M.SCENE, "测试", wait=True)
        self.assertEqual(ph.starts(), [])
        self.assertTrue(m.on_owner_text("开始录像", src="owner"), "录像口令被吃掉（不交给当前模式）")
        self.assertEqual(ph.starts(), ["manual"])
        self.assertIn("● 录像开始", " ".join(ops.notices))
        m.mono.t += 10
        m.request(M.WALK, "测试", wait=True)
        self.assertEqual(ph.stops(), 0, "手动开的不随切模式停")
        self.assertEqual(ph.starts(), ["manual"], "已经在录（手动）：进漫游不另开")
        m.mono.t += 10
        m.request(M.STANDBY, "测试", wait=True)
        self.assertEqual(ph.stops(), 1, "进待命一律停")

    def test_voice_stop_then_auto_again(self):
        ph = FakePhone()
        m, ops = make_mgr(ph)
        m.start()
        m.request(M.WALK, "测试", wait=True)
        self.assertTrue(m.on_owner_text("Nova，停止录像"))
        self.assertEqual(ph.stops(), 1)
        self.assertEqual(m.mode, M.WALK, "录像口令不切模式")
        self.assertIn("■ 录像停止", " ".join(ops.notices))

    def test_adopt_busy(self):
        ph = FakePhone()
        ph.rec = "20260131_110000_walk"            # 大脑重启前开的那条还在录
        m, ops = make_mgr(ph)
        m.start()
        m.request(M.WALK, "测试", wait=True)
        st = m.status()["rec"]
        self.assertTrue(st["recording"])
        self.assertEqual(st["id"], "20260131_110000_walk")
        self.assertEqual(st["stats"]["adopt"], 1)

    def test_old_app_and_broken_never_break_switching(self):
        for mode in ("old", "broken"):
            ph = FakePhone(mode)
            m, ops = make_mgr(ph)
            m.start()
            for tgt, pk in ((M.WALK, None), (M.SCENE, "eq"), (M.WALK, None), (M.STANDBY, None)):
                m.mono.t += 10
                res = m.request(tgt, "测试", pack=pk, wait=True)
                self.assertTrue(res["ok"], (mode, tgt, res))
                self.assertEqual(m.mode, tgt)
            n = len(ph.calls)
            if mode == "old":
                self.assertEqual(n, 1, "老 App：试一次就记住不支持")
                self.assertFalse(m.status()["rec"]["supported"])
            self.assertTrue(m.on_owner_text("开始录像") in (True, False))

    def test_threaded_background(self):
        """真线程：切换立刻返回，录像在后台线程里排队执行。"""
        ph = FakePhone()
        slow = ph._guarded

        def lag(*a, **k):
            time.sleep(0.3)
            return slow(*a, **k)
        ph._guarded = lag
        m, ops = make_mgr(ph, threaded=True)
        m.start()
        t0 = time.monotonic()
        m.request(M.WALK, "测试", wait=True)
        self.assertLess(time.monotonic() - t0, 0.3 + 2.0)
        self.assertTrue(m.rec.wait_idle(5))
        self.assertEqual(ph.starts(), ["walk"])
        m.shutdown()

    def test_no_phone_ops(self):
        from tests.test_modes import make   # noqa: PLC0415
        m, ops, mono, _ = make()
        m.start()
        m.request(M.WALK, "测试", wait=True)
        self.assertIsNotNone(m.status()["rec"])
        self.assertFalse(m.status()["rec"]["recording"])


# ============================================================ 真 HTTP：mock_phone.py --rec
class TestCamRetry(unittest.TestCase):
    """进漫游时相机还在 starting → CAM 失败，自动开录要隔几秒重试，换了模式就不再试。"""

    def _auto(self, ph):
        return R.RecAuto(cfg_rec(), lambda: ph, threaded=False)

    def test_retry_then_ok(self):
        ph = FakePhone()
        ph.cam_fail = 1
        r = self._auto(ph)
        r._sync("walk", "walk", "测试")
        self.assertEqual(ph.starts(), ["walk", "walk"], "CAM 一次 → 重试一次就录上")
        self.assertTrue(r.state["recording"])
        self.assertEqual(r.stats["fail"], 1)

    def test_retry_gives_up(self):
        ph = FakePhone()
        ph.cam_fail = 9
        r = self._auto(ph)
        r._sync("walk", "walk", "测试")
        self.assertEqual(len(ph.starts()), 3, "默认 1 次 + 重试 2 次后放弃")
        self.assertFalse(r.state["recording"])

    def test_no_retry_after_mode_change(self):
        ph = FakePhone()
        r = self._auto(ph)
        r._sync("standby", "standby", "测试")
        r._retry("walk", "进walk", 1)
        self.assertEqual(ph.starts(), [], "已经不在漫游：重试作废")

    def test_manual_not_retried(self):
        ph = FakePhone()
        ph.cam_fail = 1
        r = self._auto(ph)
        r._start("manual", None, "口令开始录像")
        self.assertEqual(len(ph.starts()), 1, "口令开录失败不自动重试（主人再说一遍）")


class TestResume(unittest.TestCase):
    """手机端录像自己停了（GlassEar 重拉 / 停录超时）→ 还在自动录的模式就续录；待命里还在录就补停。"""

    def _auto(self, ph, **over):
        return R.RecAuto(cfg_rec(**over), lambda: ph, threaded=False)

    def test_phone_stopped_resumes(self):
        ph = FakePhone()
        r = self._auto(ph)
        r._sync("walk", "walk", "测试")
        ph.rec = None                                  # 眼镜端重启，手机上那条停了
        r._poll()
        self.assertEqual(ph.starts(), ["walk", "walk"], "轮询发现停了 → 续一条")
        self.assertTrue(r.state["recording"])
        self.assertEqual(r.state["owner"], "auto")

    def test_resume_cap(self):
        ph = FakePhone()
        r = self._auto(ph, resume_max=2)
        r._sync("walk", "walk", "测试")
        for _ in range(4):
            ph.rec = None
            r._poll()
        self.assertEqual(len(ph.starts()), 3, "1 次开录 + 续录上限 2 次")
        self.assertFalse(r.state["recording"])
        r._sync("walk", "walk", "重新进漫游")
        self.assertEqual(len(ph.starts()), 4, "重新进模式：上限清零，照常开录")

    def test_no_resume_in_standby_or_manual(self):
        ph = FakePhone()
        r = self._auto(ph)
        r._start("manual", None, "口令开始录像")
        ph.rec = None
        r._poll()
        self.assertEqual(len(ph.starts()), 1, "手动录的停了不自动续（_want 不在自动模式）")

    def test_stale_state_on_reenter(self):
        """进待命停录失败 → 本地还记着在录；再进漫游时手机其实早停了 → 要当场开新的，不能等轮询。"""
        ph = FakePhone()
        r = self._auto(ph)
        r._sync("walk", "walk", "测试")
        ph.mode = "broken"
        r._run(r._sync, "standby", "standby", "双击关上")   # 停录连不上
        self.assertTrue(r.state["recording"], "停录失败：本地还记着在录")
        ph.mode, ph.rec = "ok", None                        # 手机那条其实已经停了
        r._sync("walk", "walk", "往前滑唤醒")
        self.assertEqual(ph.starts(), ["walk", "walk"], "再进漫游当场续上")
        self.assertTrue(r.state["recording"])

    def test_standby_stop_retried(self):
        ph = FakePhone()
        r = self._auto(ph)
        r._sync("walk", "walk", "测试")
        ph.mode = "broken"
        r._run(r._sync, "standby", "standby", "双击关上")
        ph.mode = "ok"                                      # 链路回来，手机还在录
        r._poll()
        self.assertEqual(ph.stops(), 2, "第一次没成（连不上也记一次调用），轮询补停成功")
        self.assertFalse(r.state["recording"])
        self.assertIsNone(ph.rec)


class TestClientHTTP(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mock = Mock(rec=True, remote=True)
        cls.old = Mock(rec=False)

    @classmethod
    def tearDownClass(cls):
        cls.mock.close()
        cls.old.close()

    def test_routes(self):
        c = R.RecClient(Phone(self.mock.url))
        o = c.start(tag="eq")
        self.assertTrue(o["ok"], o)
        self.assertTrue(o["id"].endswith("_eq"))
        self.assertEqual(c.start()["code"], "BUSY")
        st = c.status()
        self.assertTrue(st["recording"])
        self.assertEqual(st["id"], o["id"])
        time.sleep(0.6)
        s = c.stop()
        self.assertTrue(s["ok"])
        self.assertIn("mic.wav", [f["name"] for f in s["files"]])
        self.assertEqual(c.stop()["code"], "IDLE")
        takes = {t["id"]: t for t in c.list()["takes"]}
        self.assertTrue(takes[o["id"]]["complete"])
        self.assertTrue(c.delete(o["id"])["ok"])
        self.assertNotIn(o["id"], [t["id"] for t in c.list()["takes"]])
        self.assertTrue(c.supported())

    def test_cam_error(self):
        c = R.RecClient(Phone(self.mock.url))
        self.mock.post("/_mock/rec?fail=CAM")
        try:
            o = c.start()
            self.assertEqual(o["code"], "CAM")
        finally:
            self.mock.post("/_mock/rec?fail=")

    def test_remote_token(self):
        ph = Phone(self.mock.url)
        ph.set_link(f"http://127.0.0.1:{self.mock.rport}", "remote", token=TOKEN)
        c = R.RecClient(ph)
        self.assertTrue(c.status()["ok"])
        ph.set_link(f"http://127.0.0.1:{self.mock.rport}", "remote", token="wrong" * 6)
        with self.assertRaises(PhoneError):
            c.status()

    def test_old_app(self):
        ph = Phone(self.old.url)
        c = R.RecClient(ph)
        with self.assertRaises(Unsupported):
            c.status()
        self.assertFalse(c.supported())

    def test_wifi_client(self):
        """/ear/rec/wifi 走请求体 JSON；老 App 没这条路由 → NO_ROUTE，且不把整个 /ear/rec 记成不支持。"""
        c = R.RecClient(Phone(self.mock.url))
        self.mock.post("/_mock/rec?lan=ok")
        try:
            o = c.wifi(True, wait_ms=5000)
            self.assertTrue(o["ok"], o)
            self.assertTrue(o["lan_url"].startswith("http://127.0.0.1:") and "tok=" in o["lan_url"], o)
            self.assertEqual(c.status()["lan_url"], o["lan_url"])
            self.assertTrue(c.wifi(False)["ok"])
            self.assertIsNone(c.status()["lan_url"])
            calls = self.mock.get("/_mock/rec")["wifi_calls"]
            self.assertEqual(calls[-2:], [{"on": True, "wait_ms": 5000}, {"on": False}])
            self.mock.post("/_mock/rec?lan=none")
            o = c.wifi(True)
            self.assertEqual((o["ok"], o["code"]), (False, "NO_LAN"))
            c.wifi(False)
        finally:
            self.mock.post("/_mock/rec?lan=none")
        o = R.RecClient(Phone(self.old.url)).wifi(True)
        self.assertEqual(o["code"], "NO_ROUTE")
        old_ph = Phone(self.old.url)
        R.RecClient(old_ph).wifi(False)
        self.assertNotEqual(old_ph.caps.get("/ear/rec"), False)

    def test_auto_against_mock(self):
        ph = Phone(self.mock.url)
        m, ops = make_mgr(ph)
        m.start()
        m.request(M.WALK, "测试", wait=True)
        rid = m.status()["rec"]["id"]
        self.assertTrue(rid and rid.endswith("_walk"))
        time.sleep(0.3)
        m.mono.t += 10
        m.request(M.STANDBY, "测试", wait=True)
        self.assertFalse(m.status()["rec"]["recording"])
        self.assertEqual(m.status()["rec"]["last"]["id"], rid)
        self.assertFalse(R.RecClient(ph).status()["recording"])


class TestPull(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mock = Mock(rec=True)
        cls.ph = Phone(cls.mock.url)
        cls.c = R.RecClient(cls.ph)

    @classmethod
    def tearDownClass(cls):
        cls.mock.close()

    def setUp(self):
        self.out = tempfile.mkdtemp(prefix="rec_pull_")
        self.mock.post("/_mock/rec?range=1&cut_after=0&cut_n=0&reset=1&lan=none&lan_cut_after=0&lan_cut_n=0&lan_down_after=-1")

    def _take(self, secs=1.2):
        o = self.c.start(tag="walk")
        time.sleep(secs)
        return self.c.stop()

    def _pull(self, *args):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = P.main(["--url", self.mock.url, "--out", self.out, *args])
        return rc, buf.getvalue()

    def _check(self, s, compare=True):
        d = os.path.join(self.out, s["id"])
        for f in s["files"]:
            self.assertEqual(os.path.getsize(os.path.join(d, f["name"])), f["bytes"], f["name"])
            if not compare:
                continue
            with open(os.path.join(self.mock.dir, s["id"], f["name"]), "rb") as a, \
                    open(os.path.join(d, f["name"]), "rb") as b:
                self.assertEqual(a.read(), b.read(), f["name"])
        self.assertFalse([n for n in os.listdir(d) if n.endswith(".part")])
        with open(os.path.join(d, "pull.json"), encoding="utf-8") as f:
            return json.load(f)

    def test_list_and_pull_and_skip(self):
        s = self._take()
        rc, out = self._pull()
        self.assertEqual(rc, 0)
        self.assertIn(s["id"], out)
        rc, out = self._pull(s["id"])
        self.assertEqual(rc, 0, out)
        pj = self._check(s)
        self.assertTrue(pj["ok"])
        self.assertIn("MB/s", out)
        rc, out = self._pull(s["id"])
        self.assertIn("已有，跳过", out)
        rc, out = self._pull()
        self.assertIn("已拉完", out)

    def test_resume_with_range(self):
        s = self._take(1.5)
        self.mock.post("/_mock/rec?cut_after=30000&cut_n=3")
        rc, out = self._pull(s["id"])
        self.assertEqual(rc, 0, out)
        pj = self._check(s)
        self.assertGreaterEqual(sum(f["resumed"] for f in pj["files"]), 1, out)
        gets = self.mock.get("/_mock/rec")["gets"]
        self.assertTrue(any(g["start"] > 0 and g["code"] == 206 for g in gets), gets)

    def test_restart_without_range(self):
        s = self._take(1.5)
        self.mock.post("/_mock/rec?range=0&cut_after=30000&cut_n=1")
        rc, out = self._pull(s["id"])
        self.assertEqual(rc, 0, out)
        pj = self._check(s)
        self.assertGreaterEqual(sum(f["restarted"] for f in pj["files"]), 1, out)

    def test_existing_part_resumes(self):
        s = self._take(1.5)
        d = os.path.join(self.out, s["id"])
        os.makedirs(d)
        big = max(s["files"], key=lambda f: f["bytes"])
        with open(os.path.join(self.mock.dir, s["id"], big["name"]), "rb") as f:
            head = f.read(big["bytes"] // 2)
        with open(os.path.join(d, big["name"] + ".part"), "wb") as f:
            f.write(head)
        rc, out = self._pull(s["id"])
        self.assertEqual(rc, 0, out)
        self._check(s)
        gets = [g for g in self.mock.get("/_mock/rec")["gets"] if g["name"] == big["name"]]
        self.assertEqual(gets[0]["start"], len(head))

    def test_delete_after_verify(self):
        s = self._take()
        rc, out = self._pull("--latest", "--delete")
        self.assertEqual(rc, 0, out)
        self._check(s, compare=False)
        self.assertNotIn(s["id"], [t["id"] for t in self.c.list()["takes"]])
        with open(os.path.join(self.out, s["id"], "pull.json"), encoding="utf-8") as f:
            self.assertTrue(json.load(f)["deleted"])

    def test_no_delete_when_incomplete(self):
        s = self._take()
        os.remove(os.path.join(self.mock.dir, s["id"], "play.wav"))     # 眼镜列表还报着，下载 404
        orig = P.RecClient.list

        def fake_list(cl, timeout=None):
            o = orig(cl, timeout)
            for t in o["takes"]:
                if t["id"] == s["id"]:
                    t["files"].append({"name": "play.wav", "bytes": 1234})
            return o
        P.RecClient.list = fake_list
        try:
            rc, out = self._pull(s["id"], "--delete")
        finally:
            P.RecClient.list = orig
        self.assertEqual(rc, 1)
        self.assertIn("不删", out)
        self.assertIn(s["id"], [t["id"] for t in self.c.list()["takes"]])

    # ---------------------------------------------------------------- 家里 Wi-Fi 直拉
    def _mockst(self):
        return self.mock.get("/_mock/rec")

    def _phone_gets(self):
        return self._mockst()["gets"]

    def test_lan_success(self):
        """眼镜连得上家里 Wi-Fi：全走直拉，手机 /ear/rec/file 一次没打，拉完把 Wi-Fi 关回去。"""
        s = self._take(1.5)
        self.mock.post("/_mock/rec?lan=ok")
        rc, out = self._pull(s["id"])
        self.assertEqual(rc, 0, out)
        pj = self._check(s)
        self.assertEqual(set(pj["mac_via"]), {"lan"}, pj["mac_via"])
        self.assertEqual(pj["mac_via"]["lan"]["bytes"], s["bytes"])
        self.assertGreater(pj["mac_via"]["lan"]["mbps"], 0)
        self.assertTrue(all(f["path"] == ["lan"] for f in pj["files"]), pj["files"])
        self.assertNotIn("tok=", json.dumps(pj))           # 眼镜 HTTP 的口令不落盘
        self.assertEqual(self._phone_gets(), [])
        st = self._mockst()
        self.assertEqual(len([g for g in st["lan_gets"] if g["name"]]), len(s["files"]))
        self.assertEqual(st["wifi_calls"], [{"on": True, "wait_ms": 15000}, {"on": False}])
        self.assertFalse(st["wifi_on"])
        self.assertIn("直拉通了", out)
        self.assertIn("家里 Wi-Fi 直拉", out)
        self.assertIn("眼镜 Wi-Fi 已关回去", out)
        # 再拉一次：本机都有了 → 不开 Wi-Fi
        rc, out = self._pull(s["id"])
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(self._mockst()["wifi_calls"]), 2)

    def test_lan_unavailable_falls_back(self):
        """连不上家里 Wi-Fi（NO_LAN）/ 回了 lan_url 但 Mac 够不着 → 全走手机，照样核对通过，Wi-Fi 照样关。"""
        for mode in ("none", "dead"):
            with self.subTest(mode=mode):
                self.mock.post("/_mock/rec?reset=1")
                s = self._take(1.0)
                self.mock.post(f"/_mock/rec?lan={mode}")
                rc, out = self._pull(s["id"])
                self.assertEqual(rc, 0, out)
                pj = self._check(s)
                self.assertEqual(set(pj["mac_via"]), {"phone"}, pj["mac_via"])
                self.assertIn("直拉不通", out)
                self.assertEqual(len(self._phone_gets()), len(s["files"]))
                st = self._mockst()
                self.assertEqual(st["wifi_calls"][-1], {"on": False})
                self.assertFalse(st["wifi_on"])
                self.assertFalse(pj["lan"]["ok"])

    def test_lan_mid_file_falls_back_with_range(self):
        """直拉中途断（同一文件断两次）→ 这个文件从断点按 Range 走手机接着拉，字节逐个对上。"""
        s = self._take(1.5)
        self.mock.post("/_mock/rec?lan=ok&lan_cut_after=30000&lan_cut_n=99")
        rc, out = self._pull(s["id"])
        self.assertEqual(rc, 0, out)
        pj = self._check(s)
        big = [f for f in s["files"] if f["bytes"] > 60000]
        self.assertTrue(big)
        mixed = [f for f in pj["files"] if f["path"] == ["lan", "phone"]]
        self.assertTrue(mixed, pj["files"])
        first = mixed[0]["name"]
        lan = [g for g in self._mockst()["lan_gets"] if g["name"] == first]
        self.assertEqual([g["start"] for g in lan], [0, 30000])           # 直拉第二次按 Range 接着
        ph = [g for g in self._phone_gets() if g["name"] == first]
        self.assertEqual((ph[0]["start"], ph[0]["code"]), (60000, 206))  # 手机从直拉断的地方接着
        self.assertEqual(mixed[0]["by"]["lan"], 60000)
        self.assertIn("lan", pj["mac_via"])
        self.assertIn("phone", pj["mac_via"])
        self.assertIn("改走手机续传", out)
        self.assertEqual(self._mockst()["wifi_calls"][-1], {"on": False})

    def test_lan_drops_between_files(self):
        """直拉拉了两个文件后眼镜 Wi-Fi 掉线 → 后面的文件逐个退回手机，全部核对通过。"""
        s = self._take(1.5)
        self.mock.post("/_mock/rec?lan=ok&lan_down_after=2")
        rc, out = self._pull(s["id"])
        self.assertEqual(rc, 0, out)
        pj = self._check(s)
        paths = {f["name"]: f["path"] for f in pj["files"]}
        self.assertEqual(sum(p == ["lan"] for p in paths.values()), 2, paths)
        self.assertTrue(all("phone" in p for n, p in paths.items() if p != ["lan"]), paths)
        self.assertTrue(pj["lan"]["fails"] >= 1 or not pj["lan"]["ok"], pj["lan"])
        self.assertEqual(self._mockst()["wifi_calls"][-1], {"on": False})

    def test_via_phone_and_lan_only(self):
        s = self._take(1.0)
        self.mock.post("/_mock/rec?lan=ok")
        rc, out = self._pull(s["id"], "--via", "phone")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self._mockst()["wifi_calls"], [])                # 只走手机：不碰眼镜 Wi-Fi
        self.assertEqual(set(self._check(s)["mac_via"]), {"phone"})
        shutil.rmtree(os.path.join(self.out, s["id"]))
        self.mock.post("/_mock/rec?lan=none&reset=1")
        buf = io.StringIO()
        with redirect_stdout(buf), redirect_stderr(buf):
            rc = P.main(["--url", self.mock.url, "--out", self.out, s["id"], "--via", "lan"])
        self.assertEqual(rc, 2, buf.getvalue())
        self.assertEqual(self._phone_gets(), [])
        self.assertEqual(self._mockst()["wifi_calls"][-1], {"on": False})
        # 老写法 --via link = 走手机，眼镜 → 手机指定 link
        rc, out = self._pull(s["id"], "--via", "link")
        self.assertEqual(rc, 0, out)
        self.assertTrue(all(g["code"] in (200, 206) for g in self._phone_gets()))
        self.assertIn("link", self._check(s)["pull_via"])

    def test_wifi_off_even_on_crash(self):
        """拉的时候抛异常（含 Ctrl-C）也要把眼镜 Wi-Fi 关回去。"""
        s = self._take(1.0)
        self.mock.post("/_mock/rec?lan=ok")
        orig = P.pull_take

        def boom(*a, **k):
            raise KeyboardInterrupt
        P.pull_take = boom
        try:
            with self.assertRaises(KeyboardInterrupt):
                self._pull(s["id"])
        finally:
            P.pull_take = orig
        st = self._mockst()
        self.assertEqual(st["wifi_calls"], [{"on": True, "wait_ms": 15000}, {"on": False}])
        self.assertFalse(st["wifi_on"])

    def test_recording_take_refused(self):
        o = self.c.start(tag="eq")
        try:
            rc, out = self._pull(o["id"])
            self.assertIn("还在录", out)
        finally:
            self.c.stop()


# ============================================================ 合成
@unittest.skipUnless(os.path.exists(FFMPEG) or shutil.which("ffmpeg"), "没有 ffmpeg")
class TestRender(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = tempfile.mkdtemp(prefix="rec_render_")
        cls.take = make_take(os.path.join(cls.root, "20260131_150000_walk"))

    def _render(self, d, *args):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rep = RD.render(d, RD.parse([d, "--preset", "ultrafast", "--crf", "30", *args]))
        return rep, buf.getvalue()

    def test_full_both(self):
        rep, out = self._render(self.take)
        outs = {o["kind"]: o for o in rep["outputs"]}
        self.assertEqual((outs["v"]["w"], outs["v"]["h"]), (1080, 1920))
        self.assertEqual((outs["h"]["w"], outs["h"]["h"]), (1920, 1080))
        for o in outs.values():
            self.assertAlmostEqual(o["dur"], 20.0, delta=0.25, msg=o)
            self.assertTrue(o["audio"], o)
        lu = loudness(outs["v"]["path"])
        self.assertIsNotNone(lu)
        self.assertAlmostEqual(lu, -16.0, delta=1.5)
        self.assertEqual(rep["gaps"], [])
        echo = rep["align"]["play_echo"]
        self.assertTrue(echo["found"], echo)
        self.assertAlmostEqual(echo["delta_s"], 0.35, delta=0.03, msg=echo)
        self.assertEqual(rep["aud"]["play"]["pos_src"], "回声互相关")
        # 抽一帧看 HUD 真叠上了：HUD 区域绿色明显多于红色
        png = os.path.join(self.root, "f.png")
        subprocess.run([FFMPEG, "-v", "error", "-y", "-ss", "5", "-i", outs["v"]["path"], "-frames:v", "1", png], check=True)
        from PIL import Image   # noqa: PLC0415
        im = Image.open(png).convert("RGB")
        hv = rep["hud_v"]
        box = im.crop((hv["x"], hv["y"], hv["x"] + hv["w"], hv["y"] + hv["h"]))
        self.assertEqual(im.size, (1080, 1920))
        from PIL import ImageStat   # noqa: PLC0415
        r, g, b = ImageStat.Stat(box).mean
        self.assertGreater(g, r)

    def test_missing_segment_and_trim(self):
        d = make_take(os.path.join(self.root, "20260131_160000_eq"), dur=12, segs=3)
        os.remove(os.path.join(d, "cam_001.mp4"))
        rep, out = self._render(d, "--only", "v", "--preview")
        o = rep["outputs"][0]
        self.assertEqual((o["w"], o["h"]), (540, 960))
        self.assertAlmostEqual(o["dur"], 12.0, delta=0.25)
        self.assertEqual([(g["track"], g["at"], g["dur"]) for g in rep["gaps"]], [("cam", 4.0, 4.0)])
        self.assertTrue(any("cam_001.mp4" in w for w in rep["warnings"]))
        rep, out = self._render(d, "--only", "h", "--preview", "--from", "2", "--to", "9")
        o = rep["outputs"][0]
        self.assertEqual((o["w"], o["h"]), (960, 540))
        self.assertAlmostEqual(o["dur"], 7.0, delta=0.25)
        self.assertTrue(o["audio"])
        self.assertTrue(o["path"].endswith("_h_2-9_preview.mp4"), o["path"])

    def test_camera_starts_late(self):
        """真机：相机比 t0（开始录音）晚 1.5 秒出第一帧 → 成片默认从第一帧开始；--from 0 保留开头（黑卡）。"""
        d = make_take(os.path.join(self.root, "20260131_163000_walk"), dur=8, segs=2)
        mp = os.path.join(d, "meta.json")
        with open(mp, encoding="utf-8") as f:
            m = json.load(f)
        for x in m["files"]:
            if x["kind"] == "cam":
                x["start_ns"] += 1_500_000_000
                x["end_ns"] += 1_500_000_000
        with open(mp, "w", encoding="utf-8") as f:
            json.dump(m, f)
        rep, out = self._render(d, "--only", "v", "--preview", "--align", "meta")
        self.assertAlmostEqual(rep["from"], 1.5, delta=0.01)
        self.assertAlmostEqual(rep["outputs"][0]["dur"], 8.0, delta=0.25)
        rep, out = self._render(d, "--only", "v", "--preview", "--align", "meta", "--from", "0")
        self.assertAlmostEqual(rep["outputs"][0]["dur"], 9.5, delta=0.25)
        self.assertEqual([(g["track"], g["at"]) for g in rep["gaps"]][:1], [("cam", 0.0)])

    def test_no_meta_sequential(self):
        d = make_take(os.path.join(self.root, "20260131_170000_walk"), dur=8, segs=2)
        os.remove(os.path.join(d, "meta.json"))
        rep, out = self._render(d, "--only", "v", "--preview", "--align", "meta")
        self.assertAlmostEqual(rep["outputs"][0]["dur"], 8.0, delta=0.25)
        self.assertFalse(rep["meta_ok"])
        self.assertTrue(any("meta.json" in w for w in rep["warnings"]))

    def test_archive_xcorr_when_meta_broken(self):
        t0 = time.mktime(time.strptime("20260131_180000", "%Y%m%d_%H%M%S"))
        d = make_take(os.path.join(self.root, "20260131_180000_eq"), dur=20, segs=1, mic_start=False, t0_wall=t0)
        logs = tempfile.mkdtemp(prefix="rec_logs_")
        ad = os.path.join(logs, "2026-01-31", "audio")
        os.makedirs(ad)
        # 大脑在开录 16 秒后单击快反，存了最近 10 秒（= mic.wav 的 6～16 秒）
        subprocess.run([FFMPEG, "-v", "error", "-y", "-ss", "6", "-t", "10", "-i", os.path.join(d, "mic.wav"),
                        os.path.join(ad, "q18001642.wav")], check=True)
        rep, out = self._render(d, "--only", "v", "--preview", "--logs", logs)
        ma = rep["align"]["mic_archive"]
        self.assertTrue(ma["found"], ma)
        self.assertLess(abs(ma["skew_s"]), 0.1, ma)
        self.assertEqual(rep["aud"]["mic"]["pos_src"], "大脑存档互相关")
        rep, out = self._render(d, "--only", "v", "--preview", "--logs", tempfile.mkdtemp())
        self.assertFalse(rep["align"]["mic_archive"]["found"])
        self.assertTrue(any("大脑存档" in w for w in rep["warnings"]))


if __name__ == "__main__":
    unittest.main()
