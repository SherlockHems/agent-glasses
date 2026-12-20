#!/usr/bin/env python3
"""常驻三态（core/modes.py + core/keys.ClickCombiner）单测：口令解析（30 句文字版）、状态机（各种切换顺序、幂等、
并发切、摘下回待命、重启恢复）、双击判定（假时钟）。

  python3 brain/tests/test_modes.py -v
不联网、不花钱、不碰手机（状态机用假的 ops）。
"""
import os
import random
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
BRAIN = os.path.dirname(HERE)
sys.path.insert(0, BRAIN)

from core import modes as M  # noqa: E402
from core.config import load_config  # noqa: E402
from core.keys import DOUBLE, SHORT, SINGLE, ClickCombiner, KeyDetector  # noqa: E402

NAMES = ["Nova", "诺娃"]
WORDS = M.DEFAULT_WORDS

# 口令测试句（文字版，不经 whisper）
REAL = [   # 真口令 10 句 → (句子, 期望动作)
    ("诺娃，出去走走吧", "walk"),
    ("诺娃我们出发", "walk"),
    ("诺娃陪我走走", "walk"),
    ("诺娃，带我去逛逛", "walk"),
    ("诺娃，开工了", "scene"),
    ("诺娃帮我听着点", "scene"),
    ("诺娃，休息吧", "standby"),
    ("好了诺娃，先这样", "standby"),
    ("诺娃，情商模式", "eq"),
    ("诺娃切回正常模式", "plain"),
]
NAME_NOISE = [   # 含名字但不是口令 10 句 → 不能切
    "诺娃，你觉得这家店怎么样",
    "诺娃今天天气不错",
    "我昨天跟诺娃聊了很久，她说周末可以去爬山然后出发",
    "诺娃，你别休息",
    "诺娃你叫什么名字",
    "诺娃，前面那个红色的牌子写的什么",
    "诺娃你还记得刚才那个咖啡店吗",
    "诺娃，不要关掉",
    "诺娃，你好呀",
    "诺娃，我有点饿了，附近有吃的吗",
]
UNRELATED = [   # 完全无关 10 句 → 不能切
    "我们出去走走吧",
    "今天先这样，下班了",
    "帮我听着点电话",
    "这个项目什么时候开工",
    "你要不要休息一下",
    "我们开个会讨论一下预算",
    "这个提词器挺好用的",
    "出发之前记得带伞",
    "情商模式是什么意思",
    "把灯关掉吧",
]


class TestParse(unittest.TestCase):
    def test_real_commands_hit(self):
        miss = []
        for text, want in REAL:
            hit = M.parse_wake(text, NAMES, WORDS)
            if not hit or hit["action"] != want:
                miss.append((text, want, hit))
        self.assertEqual(miss, [], miss)

    def test_name_noise_no_trigger(self):
        bad = [(t, M.parse_wake(t, NAMES, WORDS)) for t in NAME_NOISE if M.parse_wake(t, NAMES, WORDS)]
        self.assertEqual(bad, [], bad)

    def test_unrelated_no_trigger(self):
        bad = [(t, M.parse_wake(t, NAMES, WORDS)) for t in UNRELATED if M.parse_wake(t, NAMES, WORDS)]
        self.assertEqual(bad, [], bad)

    def test_asr_variants(self):
        # whisper 常见写法：诺瓦 / 罗娃（n=l）/ Nova / NOVA，以及繁体、标点
        for text in ("诺瓦，出去走走", "罗娃出发", "Nova，出发", "NOVA 開工", "nova, 帮我听着"):
            self.assertIsNotNone(M.parse_wake(text, NAMES, WORDS), text)
        self.assertIsNone(M.parse_wake("哪瓦出发", NAMES, WORDS))     # na wa：韵母不同（0.75 < 0.8）

    def test_gap_limit(self):
        self.assertIsNotNone(M.parse_wake("诺娃那个我们出发", NAMES, WORDS))           # 隔 4 字
        self.assertIsNone(M.parse_wake("诺娃那个今天下午我们出发", NAMES, WORDS))     # 隔 8 字
        self.assertIsNotNone(M.parse_wake("诺娃那个今天下午我们出发", NAMES, WORDS, max_gap=8))
        hit = M.parse_wake("出发吧诺娃", NAMES, WORDS)                               # 动作词在前也算
        self.assertEqual((hit["action"], hit["order"]), ("walk", "word_first"))

    def test_negation(self):
        self.assertIsNone(M.parse_wake("诺娃先别休息", NAMES, WORDS))
        self.assertIsNone(M.parse_wake("诺娃不出发了", NAMES, WORDS))
        hit = M.parse_wake("诺娃别休息了我们出发", NAMES, WORDS)
        self.assertEqual(hit["action"], "walk")

    def test_question(self):
        self.assertIsNone(M.parse_wake("诺娃你会提词吗", NAMES, WORDS))
        self.assertIsNone(M.parse_wake("诺娃开工了吗", NAMES, WORDS))
        self.assertEqual(M.match_wake("诺娃开工了吗", NAMES, WORDS)[1], "「开工」后面是问句")
        self.assertEqual(M.parse_wake("诺娃回去走走", NAMES, WORDS)["action"], "walk")   # whisper 常把「出去」写成「回去」

    def test_closest_pair_wins(self):
        hit = M.parse_wake("诺娃出发，到了再开工", NAMES, WORDS)
        self.assertEqual(hit["action"], "walk")

    def test_targets(self):
        self.assertEqual(M.parse_wake("诺娃情商模式", NAMES, WORDS)["target"], M.SCENE)
        self.assertEqual(M.parse_wake("诺娃情商模式", NAMES, WORDS)["pack"], "eq")
        self.assertEqual(M.parse_wake("诺娃关上吧", NAMES, WORDS)["target"], M.STANDBY)

    def test_reason(self):
        self.assertEqual(M.match_wake("今天出发", NAMES, WORDS)[1], "没叫名字")
        self.assertEqual(M.match_wake("诺娃你好", NAMES, WORDS)[1], "有名字没有动作词")

    def test_names_from_cfg(self):
        cfg = load_config()
        cfg["walk"]["name"], cfg["walk"]["name_alias"] = "Nova", ["诺娃", "Nova"]
        self.assertEqual(M.assistant_names(cfg), ["Nova", "诺娃"])


# ============================================================ 状态机
class FakeOps:
    def __init__(self, delay=0.0):
        self.calls = []
        self.running = None
        self.pack = "plain"
        self.mic = None
        self.wear = True
        self.delay = delay
        self.overlap = 0
        self.fail_walk = False
        self.lock = threading.Lock()
        self.notices = []
        self.said = []
        self.walk_on_text = None

    def _start(self, what):
        with self.lock:
            if self.running is not None:
                self.overlap += 1
            self.running = what
            self.calls.append(("start", what))
        if self.delay:
            time.sleep(self.delay)

    def _stop(self, what):
        with self.lock:
            if self.running != what:
                self.overlap += 1
            self.running = None
            self.calls.append(("stop", what))
        if self.delay:
            time.sleep(self.delay)
        return []

    def start_scene(self, kind):
        self._start("scene")

    def stop_scene(self, why):
        return self._stop("scene")

    def scene_active(self):
        return self.running == "scene"

    def start_walk(self, on_text):
        if self.fail_walk:
            raise RuntimeError("walk 起不来（测试）")
        self.walk_on_text = on_text
        self._start("walk")

    def stop_walk(self, why):
        return self._stop("walk")

    def walk_press(self):
        self.calls.append(("press",))

    def quick(self, trig, no_audio=False):
        self.calls.append(("quick", no_audio))

    def mics(self, on, keep_owner=False):
        self.mic = on
        self.calls.append(("mics", on))

    def make_listener(self, fn):
        return None

    def pack_name(self):
        return self.pack

    def set_pack(self, n):
        self.pack = n
        self.calls.append(("pack", n))

    def notice(self, t):
        self.notices.append(t)

    def clear_notice(self, t):
        pass

    def say(self, t):
        self.said.append(t)
        return {"ok": True, "dur_s": 0.0}

    def wearing(self):
        return self.wear

    def mic_leak(self, keep_owner=False):
        return False

    def restore_tap(self):
        pass

    def starts(self):
        return [c[1] for c in self.calls if c[0] == "start"]


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def make(threaded=False, ops=None, state=None, **over):
    cfg = load_config()
    cfg["walk"]["name"], cfg["walk"]["name_alias"] = "Nova", ["诺娃"]
    cfg["modes"].update(over)
    ops = ops or FakeOps()
    path = state or os.path.join(tempfile.mkdtemp(prefix="modes-"), "modes.json")
    mono = Clock()
    m = M.ModeManager(cfg, ops, path=path, mono=mono, threaded=threaded)
    m.c["notice_hold_s"] = 0
    return m, ops, mono, path


class CamOps(FakeOps):
    """带 cam_off（眼镜连续取帧的相机释放）的假 ops。"""

    def cam_off(self, owner, why):
        self.calls.append(("cam_off", owner))


class TestCamOff(unittest.TestCase):
    def offs(self, ops):
        return [c[1] for c in ops.calls if c[0] == "cam_off"]

    def test_leave_walk_and_standby_close_camera(self):
        m, ops, mono, _ = make(ops=CamOps())
        m.start()
        self.assertEqual(self.offs(ops), ["*"], "开机进待命：所有持有者释放（待命不许开着相机）")
        m.request(M.WALK, "测试", wait=True)
        mono.t += 10
        m.request(M.SCENE, "测试", wait=True)
        self.assertEqual(self.offs(ops), ["*", "walk"], "离开漫游：释放 walk（不动场景的）")
        self.assertLess(ops.calls.index(("stop", "walk")), ops.calls.index(("cam_off", "walk")), "先停漫游再兜底释放")
        mono.t += 10
        m.request(M.WALK, "测试", wait=True)
        mono.t += 10
        m.request(M.STANDBY, "测试", wait=True)
        self.assertEqual(self.offs(ops)[-2:], ["walk", "*"], "漫游 → 待命：先放 walk，进待命再全放")
        mono.t += 10
        m.request(M.WALK, "测试", wait=True)
        m.shutdown()
        self.assertEqual(self.offs(ops)[-1], "walk", "退出时在漫游：释放")

    def test_ops_without_cam_off_still_switch(self):
        m, ops, mono, _ = make()
        m.start()
        m.request(M.WALK, "测试", wait=True)
        mono.t += 10
        m.request(M.STANDBY, "测试", wait=True)
        self.assertEqual(m.mode, M.STANDBY)

    def test_brainops_cam_off_only_when_supported(self):
        import types

        class P:
            def __init__(self, caps):
                self.caps, self.calls = caps, []

            def cam(self, **kw):
                self.calls.append(kw)
                return {"ok": True, "cam": {"holders": []}}
        for caps, want in (({}, 0), ({"ear_cam": False}, 0), ({"ear_cam": True}, 1), ({"/ear/cam": True}, 1)):
            p = P(caps)
            M.BrainOps.cam_off(types.SimpleNamespace(b=types.SimpleNamespace(phone=p)), "*", "测试")
            self.assertEqual(len(p.calls), want, caps)
            if want:
                self.assertEqual(p.calls[0], {"on": False, "owner": "*", "wait_ms": 1500})


class TestStateMachine(unittest.TestCase):
    def test_boot_standby_mics_off(self):
        m, ops, _, _ = make()
        m.start()
        self.assertEqual(m.mode, M.STANDBY)
        self.assertEqual(ops.mic, False)
        self.assertEqual(ops.starts(), [])

    def test_double_wakes_to_last_then_closes(self):
        m, ops, mono, _ = make()
        m.start()
        m._click(DOUBLE, {})
        self.assertEqual(m.mode, M.SCENE)                 # 没记录 → 场景
        self.assertTrue(ops.mic)
        m._click(DOUBLE, {})
        self.assertEqual(m.mode, M.STANDBY)
        self.assertFalse(ops.mic)
        m.request(M.WALK, "测试")                          # 待命直接切漫游（控制口）
        mono.t += 10
        m._click(DOUBLE, {})
        self.assertEqual(m.mode, M.STANDBY)
        m._click(DOUBLE, {})
        self.assertEqual(m.mode, M.WALK)                  # 上次用的是漫游
        self.assertEqual(ops.overlap, 0)

    def test_wake_mode_fixed(self):
        m, ops, _, _ = make(wake_mode="walk")
        m.start()
        m._click(DOUBLE, {})
        self.assertEqual(m.mode, M.WALK)

    def test_idempotent(self):
        m, ops, _, _ = make()
        m.start()
        r1 = m.request(M.SCENE, "a", wait=True)
        r2 = m.request(M.SCENE, "b", wait=True)
        self.assertTrue(r2.get("noop"))
        self.assertEqual(ops.starts(), ["scene"])
        r3 = m.request(M.STANDBY, "c", wait=True)
        r4 = m.request(M.STANDBY, "d", wait=True)
        self.assertFalse(r3.get("noop"))
        self.assertTrue(r4.get("noop"))
        self.assertTrue(r1["ok"])

    def test_voice_switches(self):
        m, ops, mono, _ = make()
        m.start()
        m.request(M.SCENE, "唤醒")
        mono.t += 10
        self.assertTrue(m.on_owner_text("诺娃，出去走走吧"))
        self.assertEqual(m.mode, M.WALK)
        mono.t += 10
        self.assertTrue(m.on_owner_text("Nova 开工"))
        self.assertEqual(m.mode, M.SCENE)
        mono.t += 10
        self.assertTrue(m.on_owner_text("诺娃，情商模式"))
        self.assertEqual((m.mode, ops.pack), (M.SCENE, "eq"))
        self.assertEqual(ops.starts().count("scene"), 2)    # 同在场景只换包，不重启场景
        mono.t += 10
        self.assertTrue(m.on_owner_text("诺娃正常模式"))
        self.assertEqual(ops.pack, "plain")
        mono.t += 10
        self.assertTrue(m.on_owner_text("诺娃下班"))
        self.assertEqual(m.mode, M.STANDBY)
        self.assertFalse(ops.mic)

    def test_voice_same_mode_not_consumed(self):
        m, ops, mono, _ = make()
        m.start()
        m.request(M.WALK, "x")
        mono.t += 10
        self.assertFalse(m.on_owner_text("诺娃我们出发"))     # 已在漫游：这句交给漫游照常接话
        self.assertFalse(m.on_owner_text("诺娃你好"))
        self.assertEqual(m.stats["voice_same"], 1)

    def test_voice_cooldown(self):
        m, ops, mono, _ = make()
        m.start()
        m.request(M.SCENE, "x")
        mono.t += 1.0
        self.assertTrue(m.on_owner_text("诺娃出发"))           # 吞掉但不切（3 秒冷却）
        self.assertEqual(m.mode, M.SCENE)
        mono.t += 2.5
        self.assertTrue(m.on_owner_text("诺娃出发"))
        self.assertEqual(m.mode, M.WALK)

    def test_single_click_by_mode(self):
        m, ops, mono, _ = make()
        m.start()
        m._click(SINGLE, {"held_ms": 200})
        m.request(M.SCENE, "x")
        m._click(SINGLE, {"held_ms": 200})
        m.request(M.WALK, "x")
        m._click(SINGLE, {"held_ms": 200})
        q = [c for c in ops.calls if c[0] in ("quick", "press")]
        self.assertEqual(q, [("quick", True), ("quick", False), ("press",)])

    def test_wear_off_to_standby(self):
        m, ops, mono, _ = make()
        m.start()
        m.request(M.WALK, "x")
        ops.wear = False
        mono.t += 1
        m.watch_tick()
        mono.t += 100
        m.watch_tick()
        self.assertEqual(m.mode, M.WALK)                     # 100 秒：照漫游自己的暂停，不回待命
        mono.t += 81
        m.watch_tick()
        self.assertEqual(m.mode, M.STANDBY)                  # 181 秒 ≥ 180 → 待命
        self.assertEqual(m.last_awake, M.WALK)
        ops.wear = True
        mono.t += 30
        m.watch_tick()
        self.assertEqual(m.mode, M.STANDBY)                  # 戴回不自己醒，要双击
        m._click(DOUBLE, {})
        self.assertEqual(m.mode, M.WALK)

    def test_wear_unknown_never_standby(self):
        m, ops, mono, _ = make()
        m.start()
        m.request(M.SCENE, "x")
        ops.wear = None
        for _ in range(20):
            mono.t += 60
            m.watch_tick()
        self.assertEqual(m.mode, M.SCENE)

    def test_wear_short_off_keeps_mode(self):
        m, ops, mono, _ = make()
        m.start()
        m.request(M.SCENE, "x")
        ops.wear = False
        mono.t += 1
        m.watch_tick()
        mono.t += 170
        m.watch_tick()
        ops.wear = True
        mono.t += 3
        m.watch_tick()
        mono.t += 400
        m.watch_tick()
        self.assertEqual(m.mode, M.SCENE)

    def test_scene_closed_itself(self):
        m, ops, mono, _ = make()
        m.start()
        m.request(M.SCENE, "x")
        ops.running = None                                   # 场景自己的「结束场景」把场景关了
        m.watch_tick()
        self.assertEqual(m.mode, M.STANDBY)
        self.assertFalse(ops.mic)

    def test_persist_and_restore(self):
        m, ops, mono, path = make()
        m.start()
        m.request(M.WALK, "x")
        m.shutdown()
        m2, ops2, _, _ = make(state=path)
        m2.start()
        self.assertEqual(m2.mode, M.WALK)
        self.assertEqual(ops2.starts(), ["walk"])
        m3, ops3, _, _ = make(state=path, restore="standby")
        m3.start()
        self.assertEqual(m3.mode, M.STANDBY)
        self.assertEqual(m3.last_awake, M.WALK)              # 双击还是回漫游

    def test_restore_pack(self):
        m, ops, mono, path = make()
        m.start()
        m.request(M.SCENE, "x", pack="eq")
        m.shutdown()
        m2, ops2, _, _ = make(state=path)
        m2.start()
        self.assertEqual((m2.mode, ops2.pack), (M.SCENE, "eq"))

    def test_start_failure_falls_back(self):
        ops = FakeOps()
        ops.fail_walk = True
        m, ops, mono, _ = make(ops=ops)
        m.start()
        r = m.request(M.WALK, "x", wait=True)
        self.assertFalse(r["ok"])
        self.assertEqual(m.mode, M.STANDBY)
        self.assertFalse(ops.mic)

    def test_confirm_feedback(self):
        m, ops, mono, _ = make()
        m.start()
        m.request(M.WALK, "x")
        self.assertTrue(any("漫游" in n and "Nova" in n for n in ops.notices), ops.notices)
        self.assertIn("走，出发", ops.said)
        m2, ops2, _, _ = make(confirm_say=False)
        m2.start()
        m2.request(M.SCENE, "x")
        self.assertEqual(ops2.said, [])

    def test_concurrent_requests(self):
        ops = FakeOps(delay=0.01)
        m, ops, mono, _ = make(threaded=True, ops=ops)
        m.start()
        rnd = random.Random(7)
        res = []

        def worker(i):
            for _ in range(15):
                t = rnd.choice([M.STANDBY, M.SCENE, M.WALK, "toggle", "wake"])
                res.append(m.request(t, f"并发 {i}", wait=rnd.random() < 0.5, timeout=20))
                time.sleep(rnd.random() * 0.01)
        ths = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in ths:
            t.start()
        for t in ths:
            t.join(60)
        last = m.request(M.WALK, "最后", wait=True, timeout=20)
        self.assertTrue(last["ok"])
        self.assertEqual(m.mode, M.WALK)
        self.assertEqual(ops.running, "walk")
        self.assertEqual(ops.overlap, 0)                     # 从没同时开着两个模式、也没停错
        self.assertGreater(m.stats["superseded"], 0)          # 连切时旧请求被合并掉
        m.shutdown()

    def test_double_double_toggles_through_pending(self):
        ops = FakeOps(delay=0.2)
        m, ops, mono, _ = make(threaded=True, ops=ops)
        m.start()
        m._click(DOUBLE, {})                                  # 唤醒中…
        time.sleep(0.05)
        self.assertEqual(m.effective_mode(), M.SCENE)
        m._click(DOUBLE, {})                                  # 又双击 = 关上（按正在切去的目标算）
        r = m.request(M.STANDBY, "等", wait=True, timeout=10)
        self.assertEqual(m.mode, M.STANDBY)
        self.assertTrue(r["ok"])
        m.shutdown()


# ============================================================ 双击判定
class TestClicks(unittest.TestCase):
    def setUp(self):
        self.clk = Clock(0.0)
        self.cc = ClickCombiner(450, 150, clock=self.clk)

    def test_single_after_window(self):
        self.assertEqual(self.cc.feed({"held_ms": 120, "t_down": 1000, "t_up": 1120}), [])
        self.clk.t = 0.5
        self.assertEqual(self.cc.tick(), [])
        self.clk.t = 0.61
        out = self.cc.tick()
        self.assertEqual(out[0][0], SINGLE)
        self.assertEqual(out[0][1]["delay_ms"], 610)
        self.assertEqual(self.cc.single_delay_ms(), 600)

    def test_double_by_glass_clock(self):
        self.cc.feed({"held_ms": 120, "t_down": 1000, "t_up": 1120})
        self.clk.t = 0.7                                     # 大脑收到第二下晚了（轮询抖动），按眼镜时钟算间隔 300ms
        out = self.cc.feed({"held_ms": 100, "t_down": 1420, "t_up": 1520})
        self.assertEqual(out[0][0], DOUBLE)
        self.assertEqual((out[0][1]["gap_ms"], out[0][1]["gap_by"]), (300, "glass"))

    def test_slow_second_is_two_singles(self):
        self.cc.feed({"held_ms": 120, "t_down": 1000, "t_up": 1120})
        self.clk.t = 0.55
        out = self.cc.feed({"held_ms": 100, "t_down": 1620, "t_up": 1720})   # 间隔 500 > 450
        self.assertEqual([k for k, _ in out], [SINGLE])
        self.clk.t = 1.2
        self.assertEqual([k for k, _ in self.cc.tick()], [SINGLE])

    def test_wait_for_second_in_progress(self):
        self.cc.feed({"held_ms": 120, "t_down": 1000, "t_up": 1120})
        self.clk.t = 0.65
        self.assertEqual(self.cc.tick({"t": 1500}), [])       # 第二下 380ms 后按下、还没抬：等
        self.clk.t = 0.9
        out = self.cc.feed({"held_ms": 400, "t_down": 1500, "t_up": 1900})
        self.assertEqual(out[0][0], DOUBLE)

    def test_late_press_does_not_hold(self):
        self.cc.feed({"held_ms": 120, "t_down": 1000, "t_up": 1120})
        self.clk.t = 0.65
        self.assertEqual([k for k, _ in self.cc.tick({"t": 1700})], [SINGLE])   # 第二下 580ms 后才按 = 另一次

    def test_rx_fallback(self):
        self.cc.feed({"held_ms": 120})
        self.clk.t = 0.5
        out = self.cc.feed({"held_ms": 150})                  # 没有眼镜时间：500 - 150 = 350 ms
        self.assertEqual((out[0][0], out[0][1]["gap_by"]), (DOUBLE, "rx"))

    def test_disabled(self):
        cc = ClickCombiner(0, 150, clock=self.clk)
        self.assertEqual(cc.feed({"held_ms": 100})[0][0], SINGLE)
        self.assertEqual(cc.single_delay_ms(), 0)

    def test_with_key_detector(self):
        """镜腿事件行 → KeyDetector → ClickCombiner：两下间隔 250ms = 双击；第二下被系统抢（取消 UP + SPRITE_CLICK）照样算。"""
        det = KeyDetector([80], 1500, 600000, 10, clock=self.clk)

        def ev(seq, act, t, flags=8, down=None, ts=None):
            return {"type": "glass_key", "seq": seq, "ts": ts or t,
                    "msg": f"dispatchKeyEvent KEYCODE_FOCUS(80) {act} repeat=0 scan=0 dev=soc:touch-key t={t} "
                           f"flags={flags} down={down or t}"}
        out = []
        for e in (ev(1, "DOWN", 5000), ev(2, "UP", 5100, down=5000), ev(3, "DOWN", 5350),
                  ev(4, "UP", 5420, flags=8 | 0x20, down=5350),
                  {"type": "glass_key", "seq": 5, "ts": 5900, "msg": "broadcast com.android.action.ACTION_SPRITE_BUTTON_CLICK"}):
            for hit in (det.feed(e), det.tick()):
                if hit and hit[0] == SHORT:
                    out += self.cc.feed(hit[1])
        self.assertEqual([k for k, _ in out], [DOUBLE])
        self.assertEqual(out[0][1]["via2"], "canceled_up")


if __name__ == "__main__":
    unittest.main()
