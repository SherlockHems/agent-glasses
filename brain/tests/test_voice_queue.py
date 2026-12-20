#!/usr/bin/env python3
"""「眼镜说话断断续续」的回归测试：说两个字就停顿，后面就不说了。

根因（手机事件环原样证据）：GlassEar ≤ 0.5.3 的 play_begin 第一件事是停掉正在放的；大脑 say_stream 推下一段时上一段还在放，
于是每段都被掐、只剩每句最后一段放全。真机 /events 里的一串（5 段，时刻只留秒）：
  p75906045-95  27520 B（0.86 s）  begin 46.047  → PLAYING 46.575  → 眼镜 start 46.660，46.711 被 -96 的 play_begin 掐（只放了 91 ms）
  p75906585-96  43132 B（1.35 s）  begin 46.587（-95 回包后 12 ms）→ PLAYING 47.060 → 只放了 504 ms
  p75907491-97  34720 B（1.08 s）  begin 47.493
  p75907849-98  10102 B（0.31 s）  begin 47.852
  p75908520-99  28480 B（0.89 s）  begin 48.521
  传输 253～529 ms 一段（319～805 kbps），play_begin 往返约 80～120 ms。

本文件：
- 纯逻辑（不起进程）：学「认不认排队」、选路、退化路径等前一段放完、should_stop 放弃、hush 归零、interrupt 老语义
- 端到端（起 tests/mock_phone.py，自己挑空闲端口，测完按 pid 关；mock 的 /ear/play 照真 GlassEar 语义模拟）：
  重放上面那串——老语义（不带 queue）会掐；新大脑 + 新眼镜（排队）不掐且段间无缝；新大脑 + 老眼镜 / 老手机（退化）不掐；
  两句连着说第二句排在第一句尾巴后面；hush 清掉排队；回声窗口盖住每段真实播放区间
  python3 brain/tests/test_voice_queue.py
"""
import io
import json
import os
import socket
import subprocess
import sys
import time
import unittest
import urllib.parse
import urllib.request
import wave

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

from core import speech  # noqa: E402
from core.config import DEFAULTS  # noqa: E402
from core.echo import EchoGuard  # noqa: E402

SEG_BYTES = [27520, 43132, 34720, 10102, 28480]     # 上面那串的 WAV 字节数（含 44 字节头）


def wav_of_bytes(n):
    """总长 n 字节的 16k 单声道 WAV（44 字节头 + PCM），内容是小幅方波（不是静音，方便 --echo 时看得见）。"""
    pcm_n = (n - 44) // 2 * 2
    pcm = (b"\x00\x08\x00\xf8" * (pcm_n // 4 + 1))[:pcm_n]
    bio = io.BytesIO()
    with wave.open(bio, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(pcm)
    return bio.getvalue()


def vcfg(**kw):
    return dict(DEFAULTS["voice"], prompt_mute=None, **kw)


# ====================================================================== 纯逻辑
class FakeGlassPhone:
    """进程内的假手机 + 假眼镜：按墙钟模拟 GlassEar 播放（queue=1 且 glass_new + phone_new 才排队，否则新段掐掉正在放的），
    回包字段同真机。传输时间 = xfer_s（固定），不 sleep 真时间以外的东西。"""

    def __init__(self, glass_new=True, phone_new=True, xfer_s=0.0):
        self.glass_new, self.phone_new, self.xfer_s = glass_new, phone_new, xfer_s
        self.plays, self.segs, self.requests = [], [], []
        self.caps, self.glass_ver = {}, None

    def _active(self, now):
        return [s for s in self.segs if s["state"] == "on" and s["end"] > now]

    def play(self, data, ctype="audio/wav", params=None):
        params = dict(params or {})
        self.plays.append(params)
        q_eff = bool(params.get("queue")) and self.glass_new and self.phone_new
        now = time.time()
        if not q_eff:
            for s in self._active(now):
                s["state"], s["end"], s["cut"] = "cut", now, True
        if self.xfer_s:
            time.sleep(self.xfer_s)
        now = time.time()
        act = self._active(now)
        ahead = max([s["end"] for s in act], default=now) - now
        dur = speech.wav_seconds(data)
        self.segs.append({"start": now + ahead, "end": now + ahead + dur, "dur": dur, "state": "on", "cut": False,
                          "queue": bool(params.get("queue"))})
        gr = {"ok": True}
        end = {"state": "playing"}
        if self.glass_new:
            gr["queue_ok"] = True
            end.update(queued=bool(act), ahead_ms=int(ahead * 1000), ahead_n=len(act))
        out = {"ok": True, "code": "PLAYING", "begin": {"glass_reply": gr}, "end": end}
        if self.phone_new:
            out.update(queue_ok=self.glass_new, queued=bool(end.get("queued")), ahead_ms=end.get("ahead_ms", 0),
                       ahead_n=end.get("ahead_n", 0))
        return out

    def ear_cfg(self, obj):
        raise RuntimeError("不测 /ear/cfg")

    def request(self, method, path, **kw):
        self.requests.append((method, path))
        if path == "/ear/hush":
            now = time.time()
            for s in self._active(now):
                s["state"], s["end"], s["cut"] = "cut", now, True

            class R:
                status, ctype = 200, "application/json"

                def json(self):
                    return {"ok": True}
            return R()
        raise RuntimeError("单测不连手机")


class QueueLogic(unittest.TestCase):
    def setUp(self):
        speech._PA.clear()

    def tearDown(self):
        speech._PA.clear()

    def test_learn_queue_rules(self):
        p = FakeGlassPhone()
        self.assertFalse(speech.queue_mode(p))                                  # 还不知道 = 按不认处理
        speech._learn_queue(p, {"ok": True})                                    # 回包里什么都没说：不动
        self.assertIsNone(speech._pa(p).queue_ok)
        speech._learn_queue(p, {"ok": True, "queue_ok": True})                  # 手机 0.7.5 + 眼镜 0.5.4
        self.assertTrue(speech.queue_mode(p))
        self.assertFalse(speech.queue_mode(p, {"queue": "off"}))                # 开关：强制退化
        speech._learn_queue(p, {"ok": True, "queue_ok": False})                 # 手机 0.7.5 + 老眼镜
        self.assertFalse(speech.queue_mode(p))
        speech._learn_queue(p, {"ok": True, "queue_ok": True})
        speech._learn_queue(p, {"ok": True, "begin": {"glass_reply": {"ok": True, "queue_ok": True}}})
        self.assertFalse(speech.queue_mode(p))                                  # 老手机 0.7.4：眼镜再新也不转 queue → 不能排
        # 没学到过：routes 写了 queue= 且眼镜 ≥ 0.5.4 才算能
        p2 = FakeGlassPhone()
        p2.caps = {"ear_play_queue": True}
        p2.glass_ver = "0.5.3"
        self.assertFalse(speech.queue_mode(p2))
        p2.glass_ver = "0.5.4"
        self.assertTrue(speech.queue_mode(p2))
        p2.glass_ver = "0.5.10"
        self.assertTrue(speech.queue_mode(p2))

    def test_queue_push_no_wait_and_ahead(self):
        p = FakeGlassPhone()
        speech._learn_queue(p, {"queue_ok": True})
        plan = {"level": 5, "gain": 1.0}
        eg = EchoGuard(tail_s=0.5)
        w1, w2 = wav_of_bytes(44 + 32000), wav_of_bytes(44 + 16000)            # 1.0 s、0.5 s
        t0 = time.monotonic()
        o1, e1, _, d1, i1 = speech._push(p, w1, plan, eg)
        o2, e2, _, d2, i2 = speech._push(p, w2, plan, eg)
        self.assertLess(time.monotonic() - t0, 0.3)                             # 排队：不等
        self.assertEqual(p.plays, [{"volume": 5, "queue": 1}, {"volume": 5, "queue": 1}])
        self.assertEqual((i1["mode"], i2["mode"]), ("queue", "queue"))
        self.assertAlmostEqual(i2["ahead_s"], 1.0, delta=0.1)                   # 第二段排在第一段后面约 1 秒
        self.assertFalse(any(s["cut"] for s in p.segs))
        pu = speech._pa(p).play_until - time.monotonic()
        self.assertAlmostEqual(pu, 1.5, delta=0.15)                             # 预计 1.5 秒后放完
        ends = sorted(e for _, e, _ in eg.windows())
        self.assertGreaterEqual(ends[-1], time.time() + 1.5 + 0.5 - 0.15)       # 第二段的回声窗口盖到它真正放完 + tail

    def test_fallback_waits_for_previous_end(self):
        p = FakeGlassPhone(glass_new=False, phone_new=True)                    # 老眼镜：带不带 queue 都掐
        plan = {"level": None, "gain": 1.0}
        w = wav_of_bytes(44 + 9600)                                             # 0.3 s
        t0 = time.monotonic()
        speech._push(p, w, plan, None)
        self.assertIs(speech._pa(p).queue_ok, False)                            # 第一段回包就学到了：不认
        _, _, _, _, i2 = speech._push(p, w, plan, None)
        self.assertEqual(i2["mode"], "fallback")
        self.assertGreaterEqual(i2["waited_ms"], 300)                           # 等第一段放完（0.3 s + 余量）
        self.assertGreaterEqual(time.monotonic() - t0, 0.3 + speech.FALLBACK_MARGIN_S - 0.01)
        self.assertEqual(p.plays, [{}, {}])                                     # 退化路径不带 queue
        self.assertFalse(any(s["cut"] for s in p.segs), p.segs)                 # 一段都没掐

    def test_fallback_should_stop_skips_push(self):
        p = FakeGlassPhone(glass_new=False)
        plan = {"level": None, "gain": 1.0}
        speech._push(p, wav_of_bytes(44 + 64000), plan, None)                   # 2 秒
        t0 = time.monotonic()
        stop_at = t0 + 0.2
        o, err, _, _, info = speech._push(p, wav_of_bytes(44 + 3200), plan, None, should_stop=lambda: time.monotonic() > stop_at)
        self.assertTrue(info.get("stopped"))
        self.assertIsNone(o)
        self.assertLess(time.monotonic() - t0, 0.6)                              # 主人开口 → 不等满 2 秒
        self.assertEqual(len(p.plays), 1)                                        # 第二段没推

    def test_hush_resets_and_interrupt(self):
        p = FakeGlassPhone(glass_new=False)
        plan = {"level": None, "gain": 1.0}
        speech._push(p, wav_of_bytes(44 + 64000), plan, None)                   # 2 秒
        self.assertGreater(speech._pa(p).play_until, time.monotonic() + 1.5)
        speech.hush(p)
        self.assertEqual(speech._pa(p).play_until, 0.0)
        self.assertIn(("POST", "/ear/hush"), p.requests)
        t0 = time.monotonic()
        speech._push(p, wav_of_bytes(44 + 3200), plan, None)                    # hush 之后不用等
        self.assertLess(time.monotonic() - t0, 0.2)
        # interrupt：老语义，不等也不带 queue（眼镜掐掉正在放的）
        speech._learn_queue(p, {"queue_ok": True})
        speech._push(p, wav_of_bytes(44 + 64000), plan, None)
        _, _, _, _, info = speech._push(p, wav_of_bytes(44 + 3200), plan, None, interrupt=True)
        self.assertEqual(info["mode"], "interrupt")
        self.assertNotIn("queue", p.plays[-1])


# ====================================================================== 端到端（mock_phone）
class FakeVolc:
    """假豆包：按 per_s 秒一块吐 0.1 秒 PCM（模拟比实时快的流式合成）。"""

    def __init__(self, seconds, per_s=0.02):
        self.n, self.per_s, self.last = int(round(seconds * 10)), per_s, {}

    def stream_pcm(self, text, timeout_s=4.0, voice=None, speed=None):
        self.last = {"route": "realtime", "first_ms": 5}
        for _ in range(self.n):
            time.sleep(self.per_s)
            yield b"\x00\x08\x00\xf8" * 800                # 0.1 秒

    def synth_pcm(self, text, timeout_s=4.0, voice=None, speed=None):
        return b"".join(self.stream_pcm(text))


class ReplayMock(unittest.TestCase):
    """起 mock_phone（/ear/play 照真 GlassEar 语义 + 真机量级的传输速度），用真的 core.phone.Phone 走 HTTP。"""

    @classmethod
    def setUpClass(cls):
        so = socket.socket()
        so.bind(("127.0.0.1", 0))
        cls.port = so.getsockname()[1]
        so.close()
        assert cls.port not in (8765, 8781, 8783, 8799)
        cls.proc = subprocess.Popen([sys.executable, os.path.join(HERE, "mock_phone.py"), "--port", str(cls.port)],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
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

    def setUp(self):
        speech._PA.clear()
        self._orig_volc = speech.volc_client

    def tearDown(self):
        speech.volc_client = self._orig_volc
        speech._PA.clear()

    def mock(self, **q):
        url = f"http://127.0.0.1:{self.port}/_mock/play" + ("?" + urllib.parse.urlencode(q) if q else "")
        req = urllib.request.Request(url, data=b"" if q else None, method="POST" if q else "GET")
        return json.loads(urllib.request.urlopen(req, timeout=5).read())

    def setup_glass(self, glass, phone):
        # 真机量级：传输约 600 kbps、play_begin 往返约 100 ms（事件环：319～805 kbps、80～120 ms）
        self.mock(glass=glass, phone=phone, xfer_kbps=600, begin_ms=100, reset=1)
        from core.phone import Phone
        ph = Phone(f"http://127.0.0.1:{self.port}")
        ph.probe_caps()
        return ph

    def wait_quiet(self, extra=0.2):
        v = self.mock()
        ends = [s["end"] for s in v["segs"] if s["state"] in ("queued", "playing")]
        if ends:
            time.sleep(max(0.0, max(ends) - time.time()) + extra)
        return self.mock()

    @staticmethod
    def summary(v):
        segs = sorted(v["segs"], key=lambda s: s["rx_t"])
        played = [round(s["played"], 3) for s in segs]
        gaps = []          # 排在后面的段（收齐时前一段还在放）和前一段之间的空隙
        for a, b in zip(segs, segs[1:]):
            if b["state"] == "done" and a["state"] == "done":
                gaps.append(round(b["start"] - a["end"], 3))
        return {"n": len(segs), "stopped": [s["pid"] for s in segs if s["state"] == "stopped"], "played": played,
                "dur": [s["dur"] for s in segs], "gaps": gaps, "queue": [s["queue_req"] for s in segs]}

    # ---------------------------------------------------------------- 老语义：复现断续
    def test_1_old_semantics_cuts(self):
        """老大脑的推法（每段不带 queue、上一段回包后立刻推下一段）：老眼镜 0.5.3 / 新眼镜 0.5.4 都会掐——只有最后一段放全。"""
        for glass, phone in (("0.5.3", "0.7.4"), ("0.5.4", "0.7.5")):
            ph = self.setup_glass(glass, phone)
            for n in SEG_BYTES:
                o = ph.play(wav_of_bytes(n), "audio/wav", params={"volume": 5})
                self.assertTrue(o.get("ok"), o)
            sm = self.summary(self.wait_quiet())
            print(f"\n  [老语义 眼镜 {glass} 手机 {phone}] 每段时长 {sm['dur']} 实际放了 {sm['played']} 被掐 {sm['stopped']}")
            self.assertEqual(len(sm["stopped"]), 4, sm)                      # 前 4 段全被下一段掐
            for d, p_ in zip(sm["dur"][:4], sm["played"][:4]):
                self.assertLess(p_, d - 0.1)                                  # 每段都没放完
            self.assertLess(sm["played"][0], 0.25)                            # 第一段只放了约 0.1 秒（真机 91 ms）
            self.assertAlmostEqual(sm["played"][-1], sm["dur"][-1], delta=0.01)   # 只有最后一段放全

    # ---------------------------------------------------------------- 新大脑 + 新眼镜：排队
    def test_2_new_queue_no_cut_seamless(self):
        ph = self.setup_glass("0.5.4", "0.7.5")
        self.assertTrue(ph.caps.get("ear_play_queue"))
        ph.glass_ver = "0.5.4"                                                 # 场景 / 漫游每秒拉 /status 时会顺带填上
        eg = EchoGuard(tail_s=0.5)
        plan = {"level": 5, "gain": 1.0}
        infos = []
        for n in SEG_BYTES:                                               # 同 say_stream 的发送线程：一段推完马上推下一段
            o, err, _, _, info = speech._push(ph, wav_of_bytes(n), plan, eg, vcfg())
            self.assertIsNone(err, o)
            infos.append(info)
        v = self.wait_quiet()
        sm = self.summary(v)
        print(f"\n  [新大脑 + 眼镜 0.5.4 排队] 每段时长 {sm['dur']} 实际放了 {sm['played']} 段间空隙 {sm['gaps']} "
              f"前面还要放 {[i['ahead_s'] for i in infos]}")
        self.assertEqual(sm["stopped"], [], sm)
        self.assertEqual(sm["queue"], [True] * 5)                              # 每一段都带了 queue=1
        for d, p_ in zip(sm["dur"], sm["played"]):
            self.assertAlmostEqual(p_, d, delta=0.01)                         # 每段放全
        self.assertTrue(all(abs(g) < 0.03 for g in sm["gaps"]), sm["gaps"])   # 段间无缝（传输比播放快，全排上了）
        # 回声窗口盖住每段真实播放区间（mock 和 EchoGuard 都是墙钟）
        wins = eg.windows()
        for s in v["segs"]:
            self.assertTrue(any(ws <= s["start"] + 0.01 and we >= s["end"] - 0.01 for ws, we, _ in wins),
                            (s["pid"], s["start"], s["end"], [(round(a, 2), round(b, 2)) for a, b, _ in wins]))

    # ---------------------------------------------------------------- 新大脑 + 老眼镜 / 老手机：退化
    def test_3_old_glass_or_phone_fallback_no_cut(self):
        for glass, phone in (("0.5.3", "0.7.5"), ("0.5.4", "0.7.4"), ("0.5.3", "0.7.4")):
            speech._PA.clear()
            ph = self.setup_glass(glass, phone)
            plan = {"level": 5, "gain": 1.0}
            infos = []
            t0 = time.time()
            for n in SEG_BYTES:
                o, err, _, _, info = speech._push(ph, wav_of_bytes(n), plan, None, vcfg())
                self.assertIsNone(err, o)
                infos.append(info)
            sm = self.summary(self.wait_quiet())
            took = time.time() - t0
            print(f"\n  [新大脑 + 眼镜 {glass} 手机 {phone} 退化] 实际放了 {sm['played']} 段间空隙 {sm['gaps']} "
                  f"等了 {[i['waited_ms'] for i in infos]} ms 总耗时 {took:.1f}s（音频 {sum(sm['dur']):.2f}s）")
            self.assertEqual(sm["stopped"], [], sm)                           # 一个字都不掐
            self.assertEqual([i["mode"] for i in infos], ["fallback"] * 5)
            self.assertEqual(sm["queue"], [False] * 5)                         # 不带 queue
            for d, p_ in zip(sm["dur"], sm["played"]):
                self.assertAlmostEqual(p_, d, delta=0.01)
            self.assertTrue(all(0 < g < 1.0 for g in sm["gaps"]), sm["gaps"])  # 有空隙（下一段的 begin + 传输），但每段放全

    # ---------------------------------------------------------------- 两句连着说 + say_stream 整条路
    def test_4_two_sentences_say_stream(self):
        ph = self.setup_glass("0.5.4", "0.7.5")
        eg = EchoGuard(tail_s=0.5)
        speech.volc_client = lambda v: FakeVolc(2.4)                           # 每句 2.4 秒：首段约 1 秒 + 余下 1.4 秒
        v = vcfg(stream_first_s=1.0, stream_seg_s=3.0)
        r1 = speech.say_stream(ph, "第一句", v, echo=eg)
        r2 = speech.say_stream(ph, "第二句", v, echo=eg)                       # 第一句还在放：第二句第一段要排在它尾巴后面
        self.assertTrue(r1["ok"] and r2["ok"], (r1, r2))
        self.assertGreater(r2["first_ahead_s"], 0.3, r2)                       # 第二句第一段推上去时前面还有没放完的
        self.assertAlmostEqual(r1["dur_s"] + r2["dur_s"], 4.8, delta=0.05)
        sm = self.summary(self.wait_quiet())
        print(f"\n  [两句连着说 say_stream] 段数 {sm['n']} 每段时长 {sm['dur']} 实际放了 {sm['played']} 段间空隙 {sm['gaps']} "
              f"第一句 {r1['queue']} 第二句 {r2['queue']}")
        self.assertEqual(sm["stopped"], [], sm)
        self.assertEqual(r2["queue"], "queue")
        self.assertTrue(all(sm["queue"][1:]), sm["queue"])                      # 第一段之后（学到了）全带 queue
        for d, p_ in zip(sm["dur"], sm["played"]):
            self.assertAlmostEqual(p_, d, delta=0.01)
        self.assertAlmostEqual(sum(sm["played"]), 4.8, delta=0.05)              # 一个字不少

    def test_5_hush_clears_queue(self):
        ph = self.setup_glass("0.5.4", "0.7.5")
        ph.glass_ver = "0.5.4"
        plan = {"level": 5, "gain": 1.0}
        for n in (44 + 48000, 44 + 48000, 44 + 48000):                           # 3 段 × 1.5 秒，排成一串
            speech._push(ph, wav_of_bytes(n), plan, None, vcfg())
        time.sleep(0.3)
        t_h = time.time()
        speech.hush(ph)
        v = self.wait_quiet()
        segs = v["segs"]
        print(f"\n  [排队中 hush] 各段状态 {[(s['state'], s['played'], s['cut_by']) for s in segs]}")
        self.assertEqual(speech._pa(ph).play_until, 0.0)
        self.assertTrue(all(s["state"] == "stopped" and s["cut_by"] == "hush" for s in segs[1:]), segs)
        self.assertTrue(all(s["end"] <= t_h + 0.2 for s in segs), segs)        # hush 之后一个字都不出
        # hush 之后马上能说新的（不用等原来的「预计放完」）
        t0 = time.monotonic()
        o, err, _, _, info = speech._push(ph, wav_of_bytes(44 + 16000), plan, None, vcfg())
        self.assertIsNone(err)
        self.assertLess(info["ahead_s"], 0.05)
        self.assertLess(time.monotonic() - t0, 0.8)


if __name__ == "__main__":
    unittest.main(verbosity=2)
