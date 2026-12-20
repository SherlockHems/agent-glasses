#!/usr/bin/env python3
"""三处修复的单测（不联网、不碰手机）：

1. 手机 routes 里真 App 写的「POST /hud[?wait_ms=1500]  body=…」要认成有 /hud（认不出，伴游界面就从来发不到眼镜）
2. 镜片换代：切模式之后，上一个模式发起的快反结果不上镜（待命单击的识图在唤醒伴游后才回来，会一直挂在镜片上）；待命久了清屏
3. 系统抢走的双击：我们只收到第一下（被取消），系统发 SPRITE_BUTTON_DOUBLE_CLICK → 照样当双击；和自己合并的双击去重

  python3 brain/tests/test_lens_keys.py -v
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

from core import modes as M  # noqa: E402
from core.display import Display  # noqa: E402
from core.keys import SHORT, SYS_DOUBLE, KeyDetector  # noqa: E402
from core.phone import HUD_ROUTE_RE  # noqa: E402
from test_modes import FakeOps, make  # noqa: E402


# ---------------------------------------------------------------- 1. /hud 能力
class TestHudRoute(unittest.TestCase):
    def test_real_app_route_line(self):
        real = ('POST /hud[?wait_ms=1500]  body={"hud":{skin,mode,status,gauge,tags,caption,see,radar,tele,boot}}  '
                '0.7.0 界面元素（眼镜 GlassEar ≥ 0.5.0）')
        self.assertTrue(HUD_ROUTE_RE.search(real))
        self.assertTrue(HUD_ROUTE_RE.search('POST /hud  body={"hud":{…}}'))
        self.assertTrue(HUD_ROUTE_RE.search("POST /hud?wait_ms=0"))
        for no in ("POST /hudx", "POST /ear/hud", "GET /ear/cam", "POST /pack?name=eq"):
            self.assertFalse(HUD_ROUTE_RE.search(no), no)


# ---------------------------------------------------------------- 2. 镜片换代
class FakePhone:
    def __init__(self):
        self.caps = {"text_zones": True}
        self.sent = []

    def text(self, payload, **kw):
        self.sent.append(dict(payload))
        return {"ok": True}


def make_display():
    ph = FakePhone()
    return Display(ph, {"display": {"text_zones": "auto"}}), ph


class TestDisplayGen(unittest.TestCase):
    def test_stale_quick_dropped_after_reset(self):
        d, ph = make_display()
        d.claim("q0948")
        d.reset("待命 → 漫游")
        r = d.show_fast("测试：快速轻点两次下镜腿", owner="q0948")
        self.assertEqual(r.get("skipped"), "stale")
        self.assertEqual(d.fast, "")
        self.assertEqual(ph.sent, [])                 # 本来就空：reset 不发；旧结果也没发
        self.assertTrue(d.stale("q0948"))

    def test_fresh_owner_and_notice_still_show(self):
        d, ph = make_display()
        d.reset("x")
        d.claim("q1")
        self.assertTrue(d.show_fast("新的", owner="q1").get("ok"))
        self.assertTrue(d.notice("【漫游】Nova陪你走走").get("ok"))      # owner=None 的提示不受影响
        self.assertTrue(d.show_fast("别人", owner="never_claimed").get("ok"))

    def test_reset_clears_when_has_text(self):
        d, ph = make_display()
        d.show_fast("旧答案", owner=None)
        d.show_slow("补：…", owner=None)
        ph.sent.clear()
        d.reset("切模式")
        self.assertEqual(ph.sent, [{"fast": "", "slow": ""}])
        self.assertEqual((d.fast, d.slow), ("", ""))

    def test_slow_for_stale_owner_dropped(self):
        d, ph = make_display()
        d.claim("q2")
        d.show_fast("答案", owner="q2")
        d.reset("切模式")
        ph.sent.clear()
        self.assertEqual(d.show_slow("补：…", owner="q2").get("skipped") in ("stale", "superseded"), True)
        self.assertEqual(ph.sent, [])


class LensOps(FakeOps):
    def __init__(self):
        super().__init__()
        self.resets = []
        self.age = None

    def reset_display(self, why=""):
        self.resets.append(why)

    def lens_text_age(self):
        return self.age


class TestModesLens(unittest.TestCase):
    def test_switch_resets_lens_before_notice(self):
        ops = LensOps()
        m, ops, mono, _ = make(ops=ops)
        m.request("walk", "测试")
        self.assertEqual(m.mode, M.WALK)
        self.assertTrue(ops.resets, "切模式要先清屏换代")

    def test_standby_clears_old_text(self):
        ops = LensOps()
        m, ops, mono, _ = make(ops=ops)
        self.assertEqual(m.mode, M.STANDBY)
        ops.age = 5.0
        m.watch_tick()
        self.assertEqual(ops.resets, [])
        ops.age = 25.0
        m.watch_tick()
        self.assertEqual(len(ops.resets), 1)
        ops.age = None                                 # 已经空了：不再清
        m.watch_tick()
        self.assertEqual(len(ops.resets), 1)


# ---------------------------------------------------------------- 3. 系统抢走的双击
def key(seq, act, t, rep=0, flags=8, down=None, ts=None):
    return {"type": "glass_key", "seq": seq, "ts": ts if ts is not None else t,
            "msg": f"dispatchKeyEvent KEYCODE_FOCUS({80}) {act} repeat={rep} scan=528 dev=soc:touch-key t={t} "
                   f"flags={flags} down={down or t}"}


def bc(seq, name, ts):
    return {"type": "glass_key", "seq": seq, "ts": ts,
            "msg": f"broadcast com.android.action.ACTION_SPRITE_BUTTON_{name} ordered=true aborted=false"}


class TestSysDouble(unittest.TestCase):
    def setUp(self):
        self.m, self.ops, self.mono, _ = make()
        self.m.last_awake = M.WALK
        self.det = KeyDetector([80], 800, 600000, 10, clock=self.mono)

    def feed(self, e, dt=0.0):
        self.mono.t += dt
        self.m.on_key(self.det.feed(e))
        self.m.on_key(self.det.tick())
        self.m.key_tick(self.det)

    def settle(self, secs=3.0):
        for _ in range(int(secs / 0.1)):
            self.feed({"type": "audio", "seq": 0, "ts": 0, "msg": ""}, 0.1)

    def test_real_0949_sequence_wakes(self):
        """真机事件序列：我们只收到第一下（421 ms 被取消），第二下归系统，系统发 DOUBLE_CLICK。"""
        T = 86656930
        seq = [(key(1, "DOWN", T, ts=1000), 0.0),
               (key(2, "DOWN", T + 401, rep=1, flags=136, down=T, ts=1397), 0.4),
               (key(3, "UP", T + 421, flags=168, down=T, ts=1429), 0.03),
               (bc(4, "DOWN", 1473), 0.04), (bc(5, "UP", 1503), 0.03), (bc(6, "DOWN", 1607), 0.1), (bc(7, "UP", 1689), 0.08),
               (bc(8, "DOUBLE_CLICK", 2026), 0.34)]
        for e, dt in seq:
            self.feed(e, dt)
        self.settle()
        self.assertEqual(self.m.mode, M.WALK)
        self.assertNotIn(("quick", True), self.ops.calls)
        self.assertNotIn(("quick", False), self.ops.calls)
        self.assertEqual(self.m.stats["single"], 0)

    def test_sys_double_after_first_settled_drops_pending_single(self):
        """取消 UP 先按超时结算成短按（挂在合并器里等第二下），系统 DOUBLE_CLICK 后到：扔掉那一下，只切模式。"""
        T = 5000
        self.feed(key(1, "DOWN", T, ts=1000))
        self.feed(key(2, "UP", T + 300, flags=8 | 0x20, down=T, ts=1300), 0.3)
        self.feed({"type": "audio", "seq": 3, "ts": 1950, "msg": ""}, 0.65)      # 手机时间过了 600 ms → 结算成短按
        self.assertTrue(self.m.click_pending())
        self.feed(bc(4, "DOUBLE_CLICK", 2000), 0.05)
        self.settle()
        self.assertEqual(self.m.mode, M.WALK)
        self.assertEqual(self.m.stats["single"], 0)

    def test_own_double_then_sys_broadcast_is_one_switch(self):
        T = 5000
        for e, dt in ((key(1, "DOWN", T, ts=1000), 0), (key(2, "UP", T + 120, down=T, ts=1120), 0.12),
                      (key(3, "DOWN", T + 300, ts=1300), 0.18), (key(4, "UP", T + 420, down=T + 300, ts=1420), 0.12)):
            self.feed(e, dt)
        self.assertEqual(self.m.mode, M.WALK)
        self.feed(bc(5, "DOUBLE_CLICK", 1700), 0.3)
        self.settle()
        self.assertEqual(self.m.mode, M.WALK, "同一下双击被认两次会唤醒又关上")
        self.assertEqual(self.m.stats["double"], 1)
        self.assertEqual(self.m.stats["double_dup"], 1)

    def test_trailing_short_after_sys_double_not_single(self):
        self.feed(bc(1, "DOUBLE_CLICK", 1000))
        self.assertEqual(self.m.mode, M.WALK)
        T = 7000
        self.feed(key(2, "DOWN", T, ts=1100), 0.1)
        self.feed(key(3, "UP", T + 100, down=T, ts=1200), 0.1)
        self.settle()
        self.assertEqual(self.m.stats["single"], 0)
        self.assertEqual(self.m.stats["key_after_double"], 1)

    def test_second_double_later_closes(self):
        self.feed(bc(1, "DOUBLE_CLICK", 1000))
        self.assertEqual(self.m.mode, M.WALK)
        self.settle(3.0)
        self.feed(bc(2, "DOUBLE_CLICK", 9000))
        self.assertEqual(self.m.mode, M.STANDBY)

    def test_detector_returns_sys_double(self):
        det = KeyDetector([80], 800, 600000, 10, clock=self.mono)
        det.feed(key(1, "DOWN", 100))
        hit = det.feed(bc(2, "DOUBLE_CLICK", 500))
        self.assertEqual(hit[0], SYS_DOUBLE)
        self.assertIsNone(det.down)
        self.assertIsNone(det.feed(key(3, "UP", 300, down=100)))   # 被丢掉那次按压的真 UP 晚到：认不上，忽略
        self.assertNotEqual((det.feed(key(4, "DOWN", 900)) or ("x",))[0], SHORT)


# ---------------------------------------------------------------- 4. 待命单击取图走眼镜相机（不放快门声）
from core import pipeline as P  # noqa: E402
from core.phone import CamError  # noqa: E402

_GS = next(c for c in vars(P).values() if isinstance(c, type) and hasattr(c, "_glass_shot"))


class CamPhone:
    def __init__(self, state="running", fresh=True, hires_err=None):
        self.caps = {"ear_hires": True, "ear_cam": True}
        self.state, self.fresh, self.hires_err = state, fresh, list(hires_err or [])
        self.calls = []

    def cam(self, on=None, owner="walk", **kw):
        self.calls.append(("cam", on, owner))
        return {"ok": True, "cam": {"glass_state": self.state}}

    def frame(self, wait_ms=0, owner=None, **kw):
        self.calls.append(("frame",))
        return {"data": b"small", "server_time": 10_000, "rx_at": 9_500 if self.fresh else 1_000}

    def frame_hires(self, **kw):
        self.calls.append(("hires",))
        if self.hires_err:
            e = self.hires_err.pop(0)
            if e:
                raise CamError(*e)
        return {"data": b"BIG"}


class Q:
    def __init__(self, phone, scene_active=False):
        from core.config import load_config
        self.f = dict(load_config()["fast"], glass_start_wait_s=1.0)
        self.phone = phone
        self.scene = type("S", (), {"active": scene_active})()


class TestGlassShot(unittest.TestCase):
    def shot(self, ph, **kw):
        return _GS._glass_shot(Q(ph, **kw))

    def test_hires_ok(self):
        ph = CamPhone()
        g = self.shot(ph)
        self.assertEqual((g[0], g[2]), (b"BIG", "glass_hires"))
        self.assertEqual(ph.calls[-1], ("cam", False, "quick"))          # 用完释放

    def test_paused_bg_falls_back_fast(self):
        ph = CamPhone(state="paused_bg")
        self.assertIsNone(self.shot(ph))
        self.assertNotIn(("hires",), ph.calls)
        self.assertEqual(ph.calls[-1], ("cam", False, "quick"))

    def test_hires_fail_uses_fresh_preview(self):
        ph = CamPhone(hires_err=[("HIRES_FAILED", "x")])
        g = self.shot(ph)
        self.assertEqual((g[0], g[2]), (b"small", "glass_preview"))

    def test_stale_preview_never_used(self):
        """真机：灭屏时手机回的是 828 秒前存的帧，绝不能送模型。"""
        ph = CamPhone(fresh=False, hires_err=[("HIRES_FAILED", "x")])
        self.assertIsNone(self.shot(ph))

    def test_starting_retries(self):
        ph = CamPhone(state="starting", hires_err=[("CAM_NOT_RUNNING", "cam_starting"), None])
        g = self.shot(ph)
        self.assertEqual(g[2], "glass_hires")
        self.assertEqual(ph.calls.count(("hires",)), 2)

    def test_scene_active_keeps_old_path(self):
        ph = CamPhone()
        self.assertIsNone(self.shot(ph, scene_active=True))
        self.assertEqual(ph.calls, [])

    def test_config_off(self):
        ph = CamPhone()
        q = Q(ph)
        q.f["photo_source"] = "phone"
        self.assertIsNone(_GS._glass_shot(q))
        self.assertEqual(ph.calls, [])


# ---------------------------------------------------------------- 5. 触控板滑动（真机事件原样）
from core.keys import BACK, FWD, SwipeDetector  # noqa: E402


def tp(seq, code, name, act, t):
    return {"type": "glass_key", "seq": seq, "ts": t,
            "msg": f"dispatchKeyEvent KEYCODE_{name}({code}) {act} repeat=0 scan=0 dev=ROKID,PSOC-TP-R t={t} flags=8 down={t}"}


def swipe_back(t0, seq=0):      # 按键序列：83, LEFT, LEFT, UP
    return [tp(seq + 1, 83, "NOTIFICATION", "DOWN", t0), tp(seq + 2, 83, "NOTIFICATION", "UP", t0 + 22),
            tp(seq + 3, 21, "DPAD_LEFT", "DOWN", t0 + 404), tp(seq + 4, 21, "DPAD_LEFT", "UP", t0 + 426),
            tp(seq + 5, 21, "DPAD_LEFT", "DOWN", t0 + 460), tp(seq + 6, 21, "DPAD_LEFT", "UP", t0 + 483),
            tp(seq + 7, 19, "DPAD_UP", "DOWN", t0 + 497), tp(seq + 8, 19, "DPAD_UP", "UP", t0 + 522)]


def swipe_fwd(t0, seq=0):       # 按键序列：83, RIGHT, RIGHT, DOWN
    return [tp(seq + 1, 83, "NOTIFICATION", "DOWN", t0), tp(seq + 2, 83, "NOTIFICATION", "UP", t0 + 25),
            tp(seq + 3, 22, "DPAD_RIGHT", "DOWN", t0 + 100), tp(seq + 4, 22, "DPAD_RIGHT", "UP", t0 + 124),
            tp(seq + 5, 22, "DPAD_RIGHT", "DOWN", t0 + 124), tp(seq + 6, 22, "DPAD_RIGHT", "UP", t0 + 148),
            tp(seq + 7, 20, "DPAD_DOWN", "DOWN", t0 + 154), tp(seq + 8, 20, "DPAD_DOWN", "UP", t0 + 179)]


class TestSwipe(unittest.TestCase):
    def test_one_report_per_gesture(self):
        sd = SwipeDetector()
        out = [h for e in swipe_back(88218270) + swipe_fwd(88221964) for h in [sd.feed(e)] if h]
        self.assertEqual([h[1]["dir"] for h in out], [BACK, FWD])

    def test_focus_key_ignored(self):
        sd = SwipeDetector()
        self.assertIsNone(sd.feed(key(1, "DOWN", 100)))

    def run_swipes(self, m, mono, gestures):
        sd = SwipeDetector()
        for g in gestures:
            mono.t += 3.0
            for e in g:
                h = sd.feed(e)
                if h:
                    m.on_swipe(h[1])

    def test_mode_mapping(self):
        m, ops, mono, _ = make()
        m.last_awake = M.WALK
        self.run_swipes(m, mono, [swipe_back(1000)])
        self.assertEqual(m.mode, M.STANDBY)                          # 待命往后滑：只提示
        self.assertTrue(any("往前滑唤醒" in n for n in ops.notices))
        self.run_swipes(m, mono, [swipe_fwd(5000)])
        self.assertEqual(m.mode, M.WALK)                             # 往前滑唤醒 → 上次的伴游
        self.run_swipes(m, mono, [swipe_fwd(9000)])
        self.assertEqual((m.mode, ops.pack_name()), (M.SCENE, "eq"))     # 醒着往前滑：伴游 → 情商（接进轮换）
        self.run_swipes(m, mono, [swipe_fwd(13000)])
        self.assertEqual((m.mode, ops.pack_name()), (M.SCENE, "plain"))  # 情商 → 场景（朴素包）
        self.run_swipes(m, mono, [swipe_fwd(17000)])
        self.assertEqual(m.mode, M.WALK)                                 # 场景 → 伴游
        self.run_swipes(m, mono, [swipe_back(21000)])
        self.assertEqual(m.mode, M.STANDBY)                          # 醒着往后滑：关上
        self.assertEqual(ops.overlap, 0)

    def test_cycle_config(self):
        m, ops, mono, _ = make(swipe_cycle=["walk", "eq"])           # 只在 伴游 ↔ 情商 间换
        m.last_awake = M.WALK
        self.run_swipes(m, mono, [swipe_fwd(1000), swipe_fwd(5000)])
        self.assertEqual((m.mode, ops.pack_name()), (M.SCENE, "eq"))
        self.run_swipes(m, mono, [swipe_fwd(9000)])
        self.assertEqual(m.mode, M.WALK)

    def test_debounce(self):
        m, ops, mono, _ = make()
        m.last_awake = M.WALK
        sd = SwipeDetector()
        for e in swipe_fwd(1000) + swipe_fwd(1700):                  # 两次滑动隔 0.7 秒（大脑时钟没走）
            h = sd.feed(e)
            if h:
                m.on_swipe(h[1])
        self.assertEqual(m.mode, M.WALK)                             # 只唤醒一次，没被第二下换成场景
        self.assertEqual(m.stats["swipe_debounced"], 1)


if __name__ == "__main__":
    unittest.main()
