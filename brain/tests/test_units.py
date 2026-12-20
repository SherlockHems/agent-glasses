#!/usr/bin/env python3
"""不联网的单元测试：按键识别、幻听过滤、说话人标注、镜片两区 / 老接口拼接、宽度截断；
场景模式：哨兵规则、照片去重、拍照策略夹值、每小时花费上限、L0 切块 / 能量门 / 说话人、场景口令、场景决策（冷却 / 额度 / 会议隐私）。
实时化：按停顿断句、回声屏蔽、镜片最新覆盖推送、提词（判定 / 折行 / 流式上镜 / 防重复 / 让位快反）、
摘下眼镜暂停 / 恢复、头稳再拍、清晰度判定与拍糊补拍。
  python3 brain/tests/test_units.py
"""
import copy
import io
import os
import random
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from core import audio as au, slow  # noqa: E402
from core.asr import filter_segments, label_speakers  # noqa: E402
from core.config import DEFAULTS  # noqa: E402
from core.display import Display  # noqa: E402
from core.keys import LONG, SHORT, KeyDetector  # noqa: E402
from core.util import clip_width, disp_width  # noqa: E402


def ev(seq, act, rep, t, code=80):
    return {"seq": seq, "type": "glass_key",
            "msg": f"dispatchKeyEvent KEYCODE_FOCUS({code}) {act} repeat={rep} scan=0 dev=soc:touch-key t={t}"}


class Keys(unittest.TestCase):
    def test_short(self):
        k = KeyDetector()
        self.assertIsNone(k.feed(ev(1, "DOWN", 0, 1000)))
        self.assertEqual(k.feed(ev(2, "UP", 0, 1250))[0], SHORT)

    def test_long_fires_on_repeat_once(self):
        k = KeyDetector()
        k.feed(ev(1, "DOWN", 0, 1000))
        self.assertIsNone(k.feed(ev(2, "DOWN", 1, 1500)))
        hits = [k.feed(ev(3 + i, "DOWN", 2 + i, 1600 + i * 100)) for i in range(8)]
        hits = [h for h in hits if h]
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0][0], LONG)
        self.assertIsNone(k.feed(ev(20, "UP", 0, 2500)))   # 抬手不再触发

    def test_long_on_up_without_repeats(self):
        k = KeyDetector()
        k.feed(ev(1, "DOWN", 0, 1000))
        self.assertEqual(k.feed(ev(2, "UP", 0, 2200))[0], LONG)

    def test_ambiguous_and_other_keys(self):
        k = KeyDetector()
        k.feed(ev(1, "DOWN", 0, 1000))
        self.assertEqual(k.feed(ev(2, "UP", 0, 1900))[0], "ambiguous")
        self.assertIsNone(k.feed(ev(3, "DOWN", 0, 3000, code=66)))
        self.assertIsNone(k.feed(ev(4, "UP", 0, 3100, code=66)))
        self.assertIsNone(k.feed({"seq": 5, "type": "glass", "msg": "x"}))

    def test_up_without_down(self):
        self.assertIsNone(KeyDetector().feed(ev(1, "UP", 0, 1000)))


class Filter(unittest.TestCase):
    def test_hallucination(self):
        c = DEFAULTS["asr"]
        segs = [{"start": 0, "end": 1, "text": "字幕志愿者 李宗盛"}, {"start": 1, "end": 2, "text": "牛小肠是最贵的"},
                {"start": 2, "end": 3, "text": "谢谢大家"}, {"start": 3, "end": 4, "text": "谢谢大家今天来开会我们先看第一个议题"},
                {"start": 4, "end": 5, "text": "请不吝点赞 订阅 转发 打赏支持明镜与点点栏目"},
                {"start": 5, "end": 6, "text": "好"}, {"start": 6, "end": 7, "text": "好"}, {"start": 7, "end": 8, "text": "好"}]
        kept, dropped = filter_segments(segs, c["hallucination_hard"], c["hallucination_soft"])
        self.assertEqual([s["text"] for s in kept], ["牛小肠是最贵的", "谢谢大家今天来开会我们先看第一个议题", "好", "好"])
        self.assertEqual(len(dropped), 4)


class Speakers(unittest.TestCase):
    def test_label(self):
        loud = au.pack_i16([8000, -8000] * 8000)       # 1 秒，约 -12 dBFS
        quiet = au.pack_i16([30, -30] * 8000)          # 1 秒，约 -61 dBFS
        owner = quiet + loud + quiet
        segs = [{"start": 0.1, "end": 0.9, "text": "a"}, {"start": 1.1, "end": 1.9, "text": "b"}, {"start": 2.1, "end": 2.9, "text": "c"}]
        label_speakers(segs, owner)
        self.assertEqual([s["speaker"] for s in segs], ["对方", "我", "对方"])
        # 主人声道比全场短 1 秒（结尾对齐）
        segs2 = [{"start": 1.1, "end": 1.9, "text": "b"}]
        label_speakers(segs2, loud + quiet, offset_s=1.0)
        self.assertEqual(segs2[0]["speaker"], "我")

    def test_slice(self):
        pcm = au.pack_i16(list(range(1000)))
        self.assertEqual(len(au.slice_seconds(pcm, 0.01, 0.02, rate=10000)), 200)
        self.assertEqual(au.slice_seconds(pcm, 0.05, 0.0501, rate=10000), au.pack_i16([500]))

    def test_normalize(self):
        pcm = au.pack_i16([0, 1000, -2000, 500] * 4000)
        out, gain, pk = au.normalize_peak(pcm, -3.0, 60)
        self.assertAlmostEqual(au.peak_dbfs(out), -3.0, delta=0.2)
        self.assertGreater(gain, 10)


class FakePhone:
    def __init__(self, zones):
        self.caps = {"text_zones": zones}
        self.sent = []

    def text(self, payload, wait_ms=1500):
        self.sent.append(payload)
        return {"ok": True}


class Displays(unittest.TestCase):
    def cfg(self):
        return {"display": dict(DEFAULTS["display"])}

    def test_zones(self):
        p = FakePhone(True)
        d = Display(p, self.cfg())
        d.show_fast("牛小肠最贵\n47.5元一斤", owner="q1")
        d.show_slow("更正：是冷冻的", owner="q1")
        d.show_slow("更正：旧的", owner="q0")       # 已被覆盖，不显示
        self.assertEqual(p.sent, [{"fast": "牛小肠最贵\n47.5元一斤", "slow": ""}, {"slow": "更正：是冷冻的"}])

    def test_legacy(self):
        p = FakePhone(False)
        d = Display(p, self.cfg())
        d.show_fast("A", owner="q1")
        d.show_slow("更正：B", owner="q1")
        self.assertEqual(p.sent, [{"text": "A"}, {"text": "A\n更正：B"}])


class SpeakFallback(unittest.TestCase):
    """眼镜没 TTS 引擎（真机）→ 改走 Mac 合成 + /ear/play，且只试一次眼镜。"""

    class Phone:
        def __init__(self, glass_ok):
            self.glass_ok, self.says, self.plays = glass_ok, [], []

        def say(self, text):
            self.says.append(text)
            if self.glass_ok:
                return {"ok": True, "code": "OK"}
            return {"ok": False, "code": "SAY_FAILED", "message": "TTS 不可用：ERROR(-1)"}

        def play(self, data, ctype="audio/wav", params=None):
            self.plays.append((len(data), ctype, data[:4]))
            return {"ok": True, "code": "PLAYING"}

    def qr(self, phone, tts="auto"):
        from core.pipeline import QuickReaction
        q = QuickReaction.__new__(QuickReaction)
        q.f = dict(DEFAULTS["fast"], tts=tts)
        q.cfg = {"voice": dict(DEFAULTS["voice"], engine="mac", prompt_mute=None)}   # 单测不联网：走 Mac say
        q.phone = phone
        return q

    def test_fallback_to_mac(self):
        p = self.Phone(False)
        q = self.qr(p)
        r1 = q._speak("小肠最贵")
        r2 = q._speak("再说一句")
        self.assertTrue(r1["ok"] and r1["via"] == "mac_tts")
        self.assertTrue(r2["ok"] and r2["via"] == "mac_tts")
        self.assertEqual(p.says, ["小肠最贵"])                 # 眼镜只试一次
        self.assertEqual(len(p.plays), 2)
        self.assertEqual(p.plays[0][2], b"RIFF")

    def test_glass_ok(self):
        p = self.Phone(True)
        r = self.qr(p)._speak("你好")
        self.assertEqual(r["via"], "glass_tts")
        self.assertEqual(p.plays, [])

    def test_force_mac(self):
        p = self.Phone(True)
        r = self.qr(p, "mac")._speak("你好")
        self.assertEqual(r["via"], "mac_tts")
        self.assertEqual(p.says, [])


class VoiceTests(unittest.TestCase):
    """豆包语音回包解析、auto 路切换、音量换算、统一朗读入口（不联网，豆包用假响应）。"""

    class Phone:
        def __init__(self, play_reply=None, cfg_reply=None):
            self.plays, self.cfgs = [], []
            self.play_reply = play_reply or {"ok": True, "code": "PLAYING"}
            self.cfg_reply = cfg_reply

        def play(self, data, ctype="audio/wav", params=None):
            self.plays.append({"n": len(data), "head": data[:4], "params": params, "data": data})
            return dict(self.play_reply)

        def ear_cfg(self, obj):
            self.cfgs.append(obj)
            if self.cfg_reply is None:
                raise RuntimeError("老 App 没有 /ear/cfg")
            return self.cfg_reply

        def request(self, method, path, **kw):
            raise RuntimeError("单测不连手机")

    class FakeVolc:
        def __init__(self, chunks=None, fail=None):
            self.chunks, self.fail, self.last, self.calls = chunks or [], fail, {}, 0

        def stream_pcm(self, text, timeout_s=4.0, voice=None, speed=None):
            self.calls += 1
            if self.fail:
                raise self.fail
            self.last = {"route": "realtime", "first_ms": 5}
            for c in self.chunks:
                yield c

        def synth_pcm(self, text, timeout_s=4.0, voice=None, speed=None):
            return b"".join(self.stream_pcm(text, timeout_s))

    def setUp(self):
        from core import speech
        self.sp = speech
        self._orig = speech.volc_client
        speech._PA.clear()

    def tearDown(self):
        self.sp.volc_client = self._orig
        self.sp._PA.clear()

    def vcfg(self, **kw):
        base = dict(DEFAULTS["voice"], voice_id="S_demo", resource_id="seed-icl-2.0",
                    fallback_voice_id="zh_female_meilinvyou_uranus_bigtts")
        return dict(base, **kw)

    def test_parse_split_json(self):
        import base64
        import json as _j
        from core.tts_volc import VolcError, audio_from_objects, iter_json_objects
        a, b = b"\x01\x00" * 100, b"\x02\x00" * 50
        raw = (_j.dumps({"code": 0, "message": "", "data": base64.b64encode(a).decode()}) + "\n"
               + _j.dumps({"code": 0, "data": base64.b64encode(b).decode(), "sentence": {"text": "你好"}})
               + _j.dumps({"code": 20000000, "message": "ok", "data": None})).encode("utf-8")
        chunks = [raw[i:i + 7] for i in range(0, len(raw), 7)]            # 切碎（含把「你好」的多字节切开）
        self.assertEqual(b"".join(audio_from_objects(iter_json_objects(chunks))), a + b)
        bad = [_j.dumps({"code": 45000000, "message": "speaker permission denied", "data": None}).encode()]
        with self.assertRaises(VolcError):
            list(audio_from_objects(iter_json_objects(bad)))

    def test_http_route_fake_server(self):
        """HTTP 路走真的 http.client：本地假服务器按 chunked 回 JSON 串。"""
        import base64
        import http.server
        import json as _j
        import threading
        from core.tts_volc import VolcTTS
        pcm = bytes(range(256)) * 8
        seen = {}

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                body = _j.loads(self.rfile.read(int(self.headers["Content-Length"])))
                seen.update(key=self.headers.get("X-Api-Key"), res=self.headers.get("X-Api-Resource-Id"), body=body)
                self.send_response(200)
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                for part in (pcm[:1000], pcm[1000:]):
                    line = (_j.dumps({"code": 0, "data": base64.b64encode(part).decode()}) + "\n").encode()
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(line), line))
                end = _j.dumps({"code": 20000000, "message": "ok", "data": None}).encode()
                self.wfile.write(b"%x\r\n%s\r\n0\r\n\r\n" % (len(end), end))

            def log_message(self, *a):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            t = VolcTTS({"voice_id": "zh_female_x_uranus_bigtts", "volc_route": "http",
                         "http_url": f"http://127.0.0.1:{srv.server_port}/api/v3/tts/unidirectional"}, key="FAKE")
            self.assertEqual(t.synth_pcm("你好"), pcm)
            self.assertEqual(t.last["route"], "http")
            self.assertEqual((seen["key"], seen["res"]), ("FAKE", "seed-tts-2.0"))
            ap = seen["body"]["req_params"]["audio_params"]
            self.assertEqual((ap["format"], ap["sample_rate"]), ("pcm", 16000))
            self.assertEqual(seen["body"]["req_params"]["speaker"], "zh_female_x_uranus_bigtts")
        finally:
            t.close()                  # http 路连接留热（keep-alive），单线程假服务器要等客户端关了才能 shutdown
            srv.shutdown()
            srv.server_close()

    def test_auto_route_falls_to_realtime_once(self):
        from core.tts_volc import VolcError, VolcTTS
        t = VolcTTS({"volc_route": "auto"}, key="FAKE")
        calls = []

        def http_403(*a):
            calls.append("http")
            raise VolcError("HTTP 403 45000030 requested resource not granted", code=45000030, status=403)
            yield b""  # noqa

        def rt(*a):
            calls.append("rt")
            yield b"\x00\x01" * 10

        t._http_stream, t._rt_stream = http_403, rt
        self.assertEqual(len(t.synth_pcm("一")), 20)
        self.assertEqual(len(t.synth_pcm("二")), 20)
        self.assertEqual(calls, ["http", "rt", "rt"])          # http 只试一次，记住没开通
        self.assertEqual(t.last["route"], "realtime")
        # 其它错误（非「没开通」）不切路，直接抛
        t2 = VolcTTS({"volc_route": "auto"}, key="FAKE")

        def http_500(*a):
            raise VolcError("HTTP 500 55000000 server error", code=55000000, status=500)
            yield b""  # noqa
        t2._http_stream = http_500
        with self.assertRaises(VolcError):
            t2.synth_pcm("三")

    def test_volume_plan_music_alarm(self):
        sp = self.sp
        p = self.Phone()
        v = self.vcfg(volume_pct=30)
        pl = sp.volume_plan(p, v)
        self.assertEqual((pl["stream"], pl["max"], pl["level"]), ("music", 15, 5))
        self.assertAlmostEqual(pl["gain"], 0.9, places=2)
        # prompt_mute 开了：眼镜回执 media_as=alarm → 改按 alarm 7 档算
        p2 = self.Phone(cfg_reply={"ok": True, "glass_reply": {"prompt": {"on": True, "last": {"media_as": "alarm"}}}})
        sp.ensure_prompt_mute(p2, v)
        self.assertEqual(p2.cfgs, [{"prompt_mute": True}])
        sp.ensure_prompt_mute(p2, v)                           # 只发一次
        self.assertEqual(len(p2.cfgs), 1)
        pl2 = sp.volume_plan(p2, v)
        self.assertEqual((pl2["stream"], pl2["max"], pl2["level"]), ("alarm", 7, 3))
        self.assertAlmostEqual(pl2["gain"], 0.7, places=2)
        # /ear/play 回包里眼镜报的实际流和档位最权威
        sp._learn(p, {"ok": True, "end": {"volume": {"stream": "alarm", "max": 8, "before": 4, "now": 3}}})
        self.assertEqual(sp.volume_plan(p, v)["stream"], "alarm")
        self.assertEqual(sp.volume_plan(p, v)["max"], 8)
        self.assertEqual(sp.volume_plan(p, self.vcfg(volume_pct=100))["level"], 8)
        self.assertEqual(sp.volume_plan(p, self.vcfg(volume_pct=0))["level"], 0)

    def test_scale_and_quiet_cut(self):
        import array
        sp = self.sp
        a = array.array("h", [1000, -1000, 30000, -30000])
        out = array.array("h")
        out.frombytes(sp.scale_pcm(a.tobytes(), 0.5))
        self.assertEqual(list(out), [500, -500, 15000, -15000])
        out.frombytes(sp.scale_pcm(a.tobytes(), 2.0))
        self.assertEqual(list(out)[4:], [2000, -2000, 32767, -32768])  # 削顶保护
        loud = array.array("h", [8000, -8000] * 800).tobytes()          # 0.1 秒响
        quiet = bytes(640)                                                # 20ms 静音
        pcm = loud + quiet + loud
        cut = sp.quiet_cut(pcm, len(pcm), len(pcm))
        self.assertTrue(len(loud) <= cut <= len(loud) + len(quiet), cut)

    def test_say_volc_ok_volume_and_echo(self):
        from core.echo import EchoGuard
        sp = self.sp
        fake = self.FakeVolc(chunks=[b"\x10\x00" * 8000, b"\x10\x00" * 8000])     # 1 秒
        sp.volc_client = lambda v: fake
        p = self.Phone()
        eg = EchoGuard(tail_s=1.0)
        r = sp.say(p, "你好", self.vcfg(prompt_mute=None), echo=eg)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["engine"], "volc")
        self.assertEqual(p.plays[0]["head"], b"RIFF")
        self.assertEqual(p.plays[0]["params"], {"volume": 5})
        self.assertEqual(eg.stats["windows"], 1)
        pcm, rate = sp.wav_to_pcm(p.plays[0]["data"])
        self.assertEqual((rate, len(pcm)), (16000, 32000))
        self.assertEqual(pcm[:2], (int(16 * 0.9)).to_bytes(2, "little"))          # PCM 按 gain 0.9 衰减

    def test_say_volc_fail_falls_back_to_mac(self):
        from core.tts_volc import VolcError
        sp = self.sp
        fake = self.FakeVolc(fail=VolcError("实时接口 4.0 秒没回音"))
        sp.volc_client = lambda v: fake
        p = self.Phone()
        with self.assertLogs("brain", "WARNING") as cm:
            r = sp.say(p, "你好", self.vcfg(prompt_mute=None))
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["engine"], "mac")
        self.assertIn("没回音", r["fallback"])
        self.assertTrue(any("退回 Mac" in m for m in cm.output))
        self.assertEqual(p.plays[0]["head"], b"RIFF")

    def test_play_fail_logs_full_reply(self):
        """念「场景继续」时：/ear/play 回 ok=false 时把手机回包完整记进日志，返回值带 code。"""
        from core.echo import EchoGuard
        sp = self.sp
        sp.volc_client = lambda v: self.FakeVolc(chunks=[b"\x00\x00" * 1600])
        p = self.Phone(play_reply={"ok": False, "code": "NO_BEGIN_ACK", "message": "眼镜没回 play_begin", "sent": 0})
        eg = EchoGuard()
        with self.assertLogs("brain", "WARNING") as cm:
            r = sp.say(p, "场景继续", self.vcfg(prompt_mute=None), echo=eg)
        self.assertFalse(r["ok"])
        self.assertIn("NO_BEGIN_ACK", r["err"])
        self.assertTrue(any("NO_BEGIN_ACK" in m and "眼镜没回 play_begin" in m and '"sent": 0' in m for m in cm.output), cm.output)
        self.assertEqual(eg.stats["canceled"], 1)                     # 没放出来：回声窗口撤掉
        # pipeline._speak 透出 code / error，scene._announce 记得到原因
        from core.pipeline import QuickReaction
        q = QuickReaction.__new__(QuickReaction)
        q.f, q.phone, q.cfg = dict(DEFAULTS["fast"], tts="mac"), p, {"voice": self.vcfg(prompt_mute=None)}
        with self.assertLogs("brain", "WARNING"):
            o = q._speak("场景继续")
        self.assertEqual(o["code"], "NO_BEGIN_ACK")
        self.assertIn("NO_BEGIN_ACK", o["error"])

    def test_say_stream_segments(self):
        sp = self.sp
        chunk = b"\x20\x00" * 8000                                     # 每块 0.5 秒
        sp.volc_client = lambda v: self.FakeVolc(chunks=[chunk] * 7)  # 共 3.5 秒
        p = self.Phone()
        r = sp.say_stream(p, "一段比较长的话", self.vcfg(prompt_mute=None, stream_first_s=1.0, stream_seg_s=3.0))
        self.assertTrue(r["ok"], r)
        self.assertGreaterEqual(r["segments"], 2)
        total = sum(len(sp.wav_to_pcm(x["data"])[0]) for x in p.plays)
        self.assertEqual(total, len(chunk) * 7)                       # 一个字节不丢
        first = len(sp.wav_to_pcm(p.plays[0]["data"])[0]) / 32000
        self.assertTrue(0.75 <= first <= 1.15, first)                 # 首段约 1 秒
        self.assertIsNotNone(r["first_play_ms"])
        # 首包前就失败 → 整句退回 Mac
        from core.tts_volc import VolcError
        sp.volc_client = lambda v: self.FakeVolc(fail=VolcError("连不上"))
        p2 = self.Phone()
        with self.assertLogs("brain", "WARNING"):
            r2 = sp.say_stream(p2, "你好", self.vcfg(prompt_mute=None))
        self.assertTrue(r2["ok"] and r2["engine"] == "mac", r2)

    def test_say_stream_should_stop(self):
        sp = self.sp
        sp.volc_client = lambda v: self.FakeVolc(chunks=[b"\x00\x00" * 8000] * 10)
        p = self.Phone()
        n = {"k": 0}

        def stop():
            n["k"] += 1
            return n["k"] > 3
        r = sp.say_stream(p, "被打断", self.vcfg(prompt_mute=None), should_stop=stop)
        self.assertTrue(r.get("stopped"))
        self.assertLessEqual(sum(len(x["data"]) for x in p.plays), 32000 * 2 + 200)

    # ---- 复刻声线、resource_id、分模式配置、退路、http 连接留热
    def test_voice_cfg_merge(self):
        sp = self.sp
        self.assertFalse(str(DEFAULTS["voice"]["voice_id"]).startswith("S_"), "默认配置不带任何人的复刻声线")
        cfg = {"voice": dict(DEFAULTS["voice"], voice_id="S_demo", resource_id="seed-icl-2.0",
                             walk={"voice_id": "S_other", "speed": 10, "volume_pct": 40}), "walk": {"x": 1}}
        w = sp.voice_cfg(cfg, "walk")
        self.assertEqual((w["voice_id"], w["speed"], w["volume_pct"], w["mode"]), ("S_other", 10, 40, "walk"))
        self.assertEqual(w["resource_id"], "seed-icl-2.0")              # 没覆盖的键沿用 [voice]
        self.assertNotIn("walk", w)                                      # 子小节本身不带出来
        base = sp.voice_cfg(cfg)
        self.assertEqual(base["voice_id"], "S_demo")
        self.assertNotIn("walk", base)
        self.assertEqual(sp.voice_cfg(cfg, "ktv"), base)                 # 没有该小节 = [voice] 本身
        self.assertEqual(sp.voice_cfg(cfg["voice"], "walk")["voice_id"], "S_other")   # 也能直接传 [voice] 节
        self.assertEqual(cfg["voice"]["walk"]["speed"], 10)              # 不改原配置

    def _volc_server(self, seen):
        import base64
        import http.server
        import json as _j
        import threading
        pcm = b"\x01\x00" * 500

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                body = _j.loads(self.rfile.read(int(self.headers["Content-Length"])))
                seen.append({"res": self.headers.get("X-Api-Resource-Id"), "speaker": body["req_params"]["speaker"],
                             "port": self.client_address[1]})
                self.send_response(200)
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                line = (_j.dumps({"code": 0, "data": base64.b64encode(pcm).decode()}) + "\n").encode()
                end = _j.dumps({"code": 20000000, "message": "ok", "data": None}).encode()
                self.wfile.write(b"%x\r\n%s\r\n%x\r\n%s\r\n0\r\n\r\n" % (len(line), line, len(end), end))

            def log_message(self, *a):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv, pcm, f"http://127.0.0.1:{srv.server_port}/api/v3/tts/unidirectional"

    def test_resource_id_passthrough_and_keepalive(self):
        import http.client
        from core.tts_volc import VolcTTS
        seen = []
        srv, pcm, url = self._volc_server(seen)
        cl = []
        try:
            def mk(**kw):
                t = VolcTTS(dict({"volc_route": "http", "http_url": url}, **kw), key="FAKE")
                cl.append(t)
                return t
            t = mk(voice_id="S_demo", resource_id="seed-icl-2.0")
            self.assertEqual(t.synth_pcm("一"), pcm)
            self.assertEqual(t.synth_pcm("二"), pcm)
            self.assertEqual([(s["res"], s["speaker"]) for s in seen], [("seed-icl-2.0", "S_demo")] * 2)
            self.assertEqual(seen[0]["port"], seen[1]["port"])          # 第二句复用同一条连接（keep-alive）
            self.assertEqual(t.last["resource"], "seed-icl-2.0")
            # 临时换成官方音色（不是配置的那个）：不能带复刻的资源 ID
            t.synth_pcm("三", voice="zh_female_meilinvyou_uranus_bigtts")
            self.assertEqual((seen[-1]["res"], seen[-1]["speaker"]), ("seed-tts-2.0", "zh_female_meilinvyou_uranus_bigtts"))
            # resource_id 空 = 按音色自动选
            mk(voice_id="S_abc", resource_id="").synth_pcm("四")
            self.assertEqual(seen[-1]["res"], "seed-icl-2.0")
            mk(voice_id="zh_female_vv_uranus_bigtts").synth_pcm("五")
            self.assertEqual(seen[-1]["res"], "seed-tts-2.0")
            mk(voice_id="S_abc", resource_id="seed-icl-1.0").synth_pcm("六")   # 显式给的照发
            self.assertEqual(seen[-1]["res"], "seed-icl-1.0")
            # 留热的连接被服务端关了：新连重发一次，照样出声

            class _Sock:
                def settimeout(self, x):
                    pass

            class Stale:
                sock, timeout = _Sock(), None

                def request(self, *a, **k):
                    raise http.client.RemoteDisconnected("服务端关了")

                def close(self):
                    pass
            t._hc_drop()
            t._hc, t._hc_used = (Stale(), "/api/v3/tts/unidirectional"), __import__("time").monotonic()
            n = len(seen)
            self.assertEqual(t.synth_pcm("七"), pcm)
            self.assertEqual(len(seen), n + 1)
        finally:
            for t in cl:
                t.close()
            srv.shutdown()
            srv.server_close()

    def test_clone_fail_falls_back_official_then_mac(self):
        from core.tts_volc import VolcError
        sp = self.sp
        ok = self.FakeVolc(chunks=[b"\x10\x00" * 16000])
        bad = self.FakeVolc(fail=VolcError("HTTP 403 45000000 speaker permission denied", code=45000000))
        used = []

        def client(v):
            used.append((v["voice_id"], v.get("resource_id")))
            return bad if v["voice_id"].startswith("S_") else ok
        sp.volc_client = client
        v = self.vcfg(prompt_mute=None)
        # 复刻声线失败 → 官方音色（资源 ID 清空、按音色自动选）
        with self.assertLogs("brain", "WARNING") as cm:
            r = sp.say(self.Phone(), "你好", v)
        self.assertTrue(r["ok"], r)
        self.assertEqual((r["engine"], r["voice"]), ("volc", "zh_female_meilinvyou_uranus_bigtts"))
        self.assertIn("45000000", r["fallback"])
        self.assertEqual(used, [("S_demo", "seed-icl-2.0"), ("zh_female_meilinvyou_uranus_bigtts", "")])
        self.assertTrue(any("退回 官方音色" in m for m in cm.output), cm.output)
        # 两个都失败 → Mac say，两级都记 warning
        sp.volc_client = lambda v: bad
        with self.assertLogs("brain", "WARNING") as cm:
            r = sp.say(self.Phone(), "你好", v)
        self.assertTrue(r["ok"] and r["engine"] == "mac", r)
        self.assertEqual(len([m for m in cm.output if "豆包语音合成失败" in m]), 2)
        # 没配 fallback_voice_id：直接退 Mac（老行为）
        with self.assertLogs("brain", "WARNING"):
            r = sp.say(self.Phone(), "你好", self.vcfg(prompt_mute=None, fallback_voice_id=""))
        self.assertEqual(r["engine"], "mac")
        # 流式：复刻声线首包前失败 → 官方音色照样流式
        sp.volc_client = client
        p = self.Phone()
        with self.assertLogs("brain", "WARNING"):
            r = sp.say_stream(p, "一段话", v)
        self.assertTrue(r["ok"], r)
        self.assertEqual((r["engine"], r["voice"]), ("volc", "zh_female_meilinvyou_uranus_bigtts"))
        self.assertIn("S_demo", r["fallback"])
        self.assertGreaterEqual(r["segments"], 1)


class SlowBoxTests(unittest.TestCase):
    """慢思考起的 codex 关得住：不带你的全局说明、连接器、命令行；关不住就不跑。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        real = os.path.join(self.tmp.name, "real")
        os.makedirs(real)
        for name, text in (("auth.json", "{}"), ("AGENTS.md", "全局说明"), ("config.toml", 'model = "m1"\nmodel_reasoning_effort = "high"\n[mcp_servers.x]\ncommand = "y"\n')):
            with open(os.path.join(real, name), "w", encoding="utf-8") as f:
                f.write(text)
        for p in (mock.patch.dict(os.environ, {"CODEX_HOME": real}), mock.patch.object(slow, "BRAIN_DIR", self.tmp.name)):
            p.start()
            self.addCleanup(p.stop)

    def run_with(self, features):
        exe = os.path.join(self.tmp.name, "codex")
        with open(exe, "w") as f:
            f.write(f"""#!/bin/sh
if [ "$1" = features ]; then printf '{features}'; exit; fi
ls "$CODEX_HOME" > "{self.tmp.name}/home"
while [ "$1" != -o ]; do shift; done
echo '{{"ok": 1}}' > "$2"
""")
        os.chmod(exe, 0o755)
        cfg = copy.deepcopy(DEFAULTS)
        cfg["slow"]["codex"] = exe
        t = slow.SlowThinker.__new__(slow.SlowThinker)
        t.c, t.proxy, t.budget, t.box, t.procs, t.proc = cfg["slow"], None, None, None, set(), None
        return t.run_codex("你好")

    def test_boxed(self):
        obj, info = self.run_with("shell_tool stable true\\napps stable true\\nmemories stable true\\n")
        self.assertEqual(obj, {"ok": 1})
        with open(os.path.join(self.tmp.name, "home")) as f:
            self.assertEqual(f.read().split(), ["auth.json"])                  # 那个 CODEX_HOME 里只有登录文件
        for x in ("--ignore-user-config", "--disable shell_tool", "--disable apps", "--disable memories", "project_doc_max_bytes=0",
                  'web_search="disabled"', "--sandbox read-only", "-m m1", 'model_reasoning_effort="high"'):
            self.assertIn(x, info["cmd"])
        self.assertNotIn("--disable plugins", info["cmd"])                     # 这个版本没有的开关不传

    def test_refuses_when_it_cannot_be_boxed(self):
        obj, info = self.run_with("")
        self.assertIsNone(obj)
        self.assertIn("列不出功能开关", info["error"])
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "home")))


class Width(unittest.TestCase):
    def test_clip(self):
        self.assertEqual(disp_width("ab中"), 2.0)
        s = clip_width("一二三四五六七八九十一二三四五六七八", 16)
        self.assertTrue(s.endswith("…"))
        self.assertLessEqual(disp_width(s), 16)
        self.assertEqual(clip_width("47.5元一斤", 16), "47.5元一斤")


# ====================================================================== 场景模式

from core.asr import l0_filter  # noqa: E402
from core.budget import Budget  # noqa: E402
from core.camera import Camera, clamp_policy, dhash, hamming  # noqa: E402
from core.scene import SceneMode, Session, parse_scene_command, split_tail  # noqa: E402
from core.sentinel import SentinelRules, is_question, monologue_run  # noqa: E402


def mcfg(**over):
    c = copy.deepcopy(DEFAULTS)
    for k, v in over.items():
        c[k].update(v)
    return c


def row(t, sp, text, dur=2.0):
    return {"t": float(t), "end": float(t) + dur, "speaker": sp, "text": text}


class SentinelRuleTests(unittest.TestCase):
    def test_is_question(self):
        for t in ["你觉得这个估值合理吗", "这个多少钱？", "压测环境什么时候能准备好", "最近項目進展怎麼樣", "能不能便宜点"]:
            self.assertTrue(is_question(t), t)
        for t in ["我跟你说一下我们这边的情况", "好的", "今年签了十二个客户", ""]:
            self.assertFalse(is_question(t), t)

    def test_screen_question_and_speaker(self):
        r = SentinelRules(mcfg())
        new = [row(0, "对方", "你觉得这个估值合理吗"), row(3, "我", "你觉得呢？"), row(6, "?", "这个怎么样")]
        hits = r.screen(new, new, owner_known=True)
        self.assertEqual([(h["rule"], h["speaker"]) for h in hits], [("question", "对方")])
        hits = SentinelRules(mcfg()).screen(new, new, owner_known=False)       # 没有主人声道：「?」也算对方
        self.assertEqual([(h["rule"], h["speaker"]) for h in hits], [("question", "对方"), ("question", "?")])

    def test_screen_commands(self):
        r = SentinelRules(mcfg())
        new = [row(0, "我", "帮我看看这个数字"), row(3, "对方", "我帮我看看"), row(6, "?", "提醒我明天交")]
        hits = r.screen(new, new, owner_known=True)
        self.assertEqual([(h["rule"], h["word"]) for h in hits], [("command", "帮我看看"), ("command?", "提醒我")])
        hits = SentinelRules(mcfg()).screen([], [], owner_utts=[{"t": 1.0, "text": "幫我記一下"}])
        self.assertEqual([(h["rule"], h.get("src")) for h in hits], [("command", "owner_asr")])

    def test_monologue(self):
        r = SentinelRules(mcfg())
        rows = [row(t, "对方", f"第{t}句", 2.5) for t in range(0, 30, 3)]      # 0～29.5 秒，停顿 0.5 秒
        self.assertEqual(monologue_run(rows)[0], 0.0)
        hits = [h for h in r.screen(rows, rows[-1:]) if h["rule"] == "monologue"]
        self.assertEqual(len(hits), 0)                                        # 29.5 秒 < 30
        rows.append(row(30, "对方", "继续说", 3.0))
        hits = [h for h in r.screen(rows, rows[-1:]) if h["rule"] == "monologue"]
        self.assertEqual(len(hits), 1)
        self.assertGreaterEqual(hits[0]["dur_s"], 30)
        rows.append(row(33.5, "对方", "还在说", 2.0))
        self.assertFalse([h for h in r.screen(rows, rows[-1:]) if h["rule"] == "monologue"])   # 同一段不重复报
        rows += [row(t, "对方", "又说", 2.5) for t in range(36, 96, 3)]
        self.assertTrue([h for h in r.screen(rows, rows[-1:]) if h["rule"] == "monologue"])    # 多说了 60 秒再报
        rows.append(row(97, "我", "嗯"))
        self.assertEqual(monologue_run(rows), (None, 0.0))                    # 主人接话 → 段落结束
        gap = [row(0, "对方", "a", 10), row(20, "对方", "b", 15)]            # 中间停了 10 秒 → 不连续
        self.assertEqual(monologue_run(gap)[0], 20)


def _jpeg(im, q=80):
    b = io.BytesIO()
    im.save(b, "JPEG", quality=q)
    return b.getvalue()


def _scene_img(seed):
    from PIL import Image, ImageDraw
    rnd = random.Random(seed)
    im = Image.new("RGB", (480, 640), tuple(rnd.randint(0, 255) for _ in range(3)))
    d = ImageDraw.Draw(im)
    for _ in range(12):
        x0, y0 = rnd.randint(0, 480), rnd.randint(0, 640)
        d.rectangle([x0, y0, x0 + rnd.randint(40, 250), y0 + rnd.randint(40, 300)],
                    fill=tuple(rnd.randint(0, 255) for _ in range(3)))
    return im


class PhotoPhone:
    def __init__(self, images):
        self.images = list(images)
        self.n = 0

    def photo(self, w, h, q, timeout_ms):
        from core.phone import PhoneError
        self.n += 1
        x = self.images.pop(0)
        if x == "TIMEOUT":
            raise PhoneError("拍照失败 HTTP 200 code=TIMEOUT 8000ms 内没收到 onImageReceived")
        return x, "500"


class DedupTests(unittest.TestCase):
    def test_dhash_similar_vs_different(self):
        from PIL import ImageEnhance
        a = _scene_img(1)
        h0 = dhash(_jpeg(a))
        self.assertIsNotNone(h0)
        sim = ImageEnhance.Brightness(a).enhance(1.03)
        self.assertLessEqual(hamming(h0, dhash(_jpeg(sim, 70))), 8)
        self.assertGreater(hamming(h0, dhash(_jpeg(_scene_img(2)))), 16)
        self.assertIsNone(dhash(b"not a jpeg"))

    def test_camera_dup_and_stats(self):
        from core.phone import PhoneError
        from PIL import ImageEnhance
        a = _scene_img(5)
        imgs = [_jpeg(a), _jpeg(ImageEnhance.Brightness(a).enhance(0.97)), "TIMEOUT", _jpeg(_scene_img(6))]
        cam = Camera(PhotoPhone(imgs), mcfg())
        s1 = cam.take("first")
        self.assertFalse(cam.is_dup(s1))                 # 还没送过模型：不算重复
        cam.mark_sent(s1)
        s2 = cam.take("interval")
        self.assertTrue(cam.is_dup(s2))
        with self.assertRaises(PhoneError):
            cam.take("interval")
        s4 = cam.take("head_turn")
        self.assertFalse(cam.is_dup(s4))
        r = cam.take("sentinel", max_age_s=10)          # 10 秒内的现成一张直接用，不再拍
        self.assertEqual((r["reused"], r["seq"]), ("recent", s4["seq"]))
        st = cam.snapshot()
        self.assertEqual((st["requests"], st["ok"], st["timeouts"], st["reused"], st["sent"]), (4, 3, 1, 1, 1))


class PolicyTests(unittest.TestCase):
    def test_clamp(self):
        self.assertEqual(clamp_policy({"mode": "interval", "interval_s": 2})["interval_s"], 5)
        self.assertEqual(clamp_policy({"mode": "interval", "interval_s": 500})["interval_s"], 120)
        self.assertEqual(clamp_policy({"mode": "interval", "interval_s": 45})["interval_s"], 45)
        self.assertEqual(clamp_policy({"mode": "interval", "interval_s": "abc"})["interval_s"], 30)
        self.assertEqual(clamp_policy({"mode": "SILENT", "interval_s": 3})["mode"], "silent")
        self.assertEqual(clamp_policy({"mode": "burst", "interval_s": 10})["mode"], "interval")
        self.assertEqual(clamp_policy(None), {"mode": "interval", "interval_s": 30.0, "watch": "", "reason": ""})
        self.assertEqual(clamp_policy({"interval_s": 1}, lo=10, hi=60)["interval_s"], 10)


class BudgetTests(unittest.TestCase):
    def test_rolling_hour(self):
        now = [1000.0]
        b = Budget(mcfg(budget={"max_usd_per_hour": 1.0, "max_slow_calls_per_hour": 2}), clock=lambda: now[0])
        b.add_usd(0.6, "fast")
        self.assertTrue(b.gemini_ok())
        now[0] += 600
        b.add_usd(0.5, "sentinel")
        self.assertFalse(b.gemini_ok())
        now[0] += 3001                     # 第一笔滚出 60 分钟窗口
        self.assertTrue(b.gemini_ok())
        self.assertAlmostEqual(b.usd_hour(), 0.5)
        b.add_codex()
        b.add_codex()
        self.assertFalse(b.codex_ok())
        now[0] += 3601
        self.assertTrue(b.codex_ok())

    def test_unlimited(self):
        b = Budget(mcfg(budget={"max_usd_per_hour": 0, "max_slow_calls_per_hour": 0}))
        for _ in range(100):
            b.add_usd(5)
            b.add_codex()
        self.assertTrue(b.gemini_ok() and b.codex_ok())


class L0Tests(unittest.TestCase):
    def test_split_tail(self):
        segs = [{"start": 0.5, "end": 4.0}, {"start": 4.5, "end": 9.6}]
        emit, carry = split_tail(segs, 10.0)
        self.assertEqual((len(emit), carry), (1, 4.5))            # 最后一句贴着块尾 → 留给下一块
        emit, carry = split_tail([{"start": 0.5, "end": 4.0}, {"start": 4.5, "end": 8.0}], 10.0)
        self.assertEqual((len(emit), carry), (2, None))           # 离块尾 2 秒 → 照发
        emit, carry = split_tail([{"start": 0.0, "end": 9.9}], 10.0)
        self.assertEqual((len(emit), carry), (1, None))           # 整块就一句 → 照发，防止越滚越长
        emit, carry = split_tail([{"start": 2.0, "end": 9.9}], 10.0)
        self.assertEqual((len(emit), carry), (1, None))           # 要留的超过 carry_max_s
        self.assertEqual(split_tail([], 10.0), ([], None))

    def test_voice_gate(self):
        rnd = random.Random(0)
        noise = au.pack_i16([rnd.randint(-6, 6) for _ in range(16000 * 10)])          # 约 -78 dBFS 底噪
        g = au.VoiceGate()
        self.assertFalse(g.check(noise)[0])
        self.assertFalse(g.check(au.silence(10))[0])
        speech = au.pack_i16([int(300 * ((i // 8) % 2 * 2 - 1)) for i in range(16000 * 2)])   # 2 秒约 -41 dBFS
        voiced, info = g.check(noise[: 16000 * 2 * 8] + speech)
        self.assertTrue(voiced, info)
        self.assertAlmostEqual(info["voiced_s"], 2.0, delta=0.2)
        # 一直有人说话（没有停顿）的块：10% 分位也是人声；底噪取最近几块 10% 分位的最小值（前面安静过的块），
        # 照样判有声（修过的坑：曾把整块人声当底噪）。 底噪封顶 -45（-60 太低：屋里底噪 -50 时门槛会卡在底噪以下）
        talk = au.pack_i16([int(rnd.choice([90, 160, 260]) * ((i // 8) % 2 * 2 - 1)) for i in range(16000 * 5)])
        g2 = au.VoiceGate(floor_cap_dbfs=-45)
        g2.check(noise)
        self.assertTrue(g2.check(talk)[0])
        self.assertFalse(au.VoiceGate(floor_cap_dbfs=-45).check(talk)[0])      # 代价：开场第一块就满是人声时认不出（切块模式才用）
        # 代价（有意取舍）：很吵的稳态噪声也会送去转写，交给 whisper-server 自带的 silero VAD 和幻听过滤
        loud_noise = au.pack_i16([rnd.randint(-900, 900) for _ in range(16000 * 10)])
        self.assertTrue(au.VoiceGate().check(loud_noise)[0])

    def test_l0_filter(self):
        c = DEFAULTS["scene"]
        segs = [{"text": "(音乐)"}, {"text": "Thank you."}, {"text": "谢谢观看，下期再见"},
                {"text": "我我我我我我我我我我我我"}, {"text": "好的，那就这么定了"}, {"text": "对对对对"}]
        kept, dropped = l0_filter(segs, c["l0_drop_contains"], c["l0_drop_exact"])
        self.assertEqual([s["text"] for s in kept], ["好的，那就这么定了", "对对对对"])
        self.assertEqual(len(dropped), 4)

    def test_speakers_on_l0_chunk(self):
        """L0 一块 = 上一块留下的半句 + 新音频；主人声道同样长、结尾对齐 → 半句里主人说的照样标「我」。"""
        loud = au.pack_i16([8000, -8000] * 8000)       # 1 秒
        quiet = au.pack_i16([20, -20] * 8000)
        owner = quiet * 2 + loud * 2 + quiet * 2        # 6 秒：2～4 秒主人在说
        segs = [{"start": 0.2, "end": 1.8, "text": "对方的话"}, {"start": 2.1, "end": 3.9, "text": "主人的话"},
                {"start": 4.2, "end": 5.8, "text": "又是对方"}]
        label_speakers(segs, owner, 16000, -42.0, 0.0)
        self.assertEqual([s["speaker"] for s in segs], ["对方", "我", "对方"])
        segs2 = [{"start": 3.1, "end": 4.9, "text": "主人的话"}]   # 全场比主人声道长 1 秒（结尾对齐）
        label_speakers(segs2, owner, 16000, -42.0, 1.0)
        self.assertEqual(segs2[0]["speaker"], "我")


class FakeASR:
    def __init__(self, outputs):
        self.outputs = list(outputs)

    def transcribe_pcm(self, pcm, rate=16000):
        segs = self.outputs.pop(0)
        return {"segments": [{"start": a, "end": b, "text": t} for a, b, t in segs], "dropped": []}


class L0StepTests(unittest.TestCase):
    """L0 一步：块尾有人声才留尾；下一遍 whisper 把留下的那句吞了，就照发上一遍听到的。"""
    loud = au.pack_i16([3000, -3000] * 8000)          # 1 秒人声（约 -21 dBFS）
    quiet = au.silence(1)

    def run_steps(self, chunks, outputs):
        cfg = mcfg()
        st_ = MemStore()
        sc = SceneMode(cfg, None, st_, NoticeDisplay(), FakeASR(outputs), None)
        s = Session("通用", "test", cfg)
        chunks = list(chunks)
        sc._next_chunk = lambda st: (chunks.pop(0), "tap")
        sc._owner_for = lambda win, src: None
        state, gate = {"carry": b""}, au.VoiceGate()
        for _ in range(len(chunks)):
            sc._l0_step(s, state, gate)
        return [r["text"] for r in s.rows], state

    def test_restore_swallowed_carry(self):
        rows, st = self.run_steps([self.loud * 6, self.loud * 2 + self.quiet * 4],
                                  [[(0.5, 2.0, "第一句"), (4.6, 5.9, "开始会议模式")], [(1.8, 3.5, "后面的话")]])
        self.assertEqual(rows, ["第一句", "开始会议模式", "后面的话"])
        self.assertEqual(st["carry"], b"")

    def test_merged_carry_not_duplicated(self):
        rows, _ = self.run_steps([self.loud * 6, self.loud * 2 + self.quiet * 4],
                                 [[(0.5, 2.0, "第一句"), (4.6, 5.9, "开始会")], [(0.1, 3.5, "开始会议模式后面的话")]])
        self.assertEqual(rows, ["第一句", "开始会议模式后面的话"])

    def test_no_carry_when_tail_quiet(self):
        rows, st = self.run_steps([self.loud * 5 + self.quiet], [[(0.5, 2.0, "第一句"), (3.0, 5.6, "说完了")]])
        self.assertEqual(rows, ["第一句", "说完了"])
        self.assertEqual(st["carry"], b"")


class SceneCommandTests(unittest.TestCase):
    def test_parse(self):
        c = DEFAULTS["scene"]
        f = lambda t: parse_scene_command(t, c["kind_words"], c["end_words"], c["end_exact"])  # noqa: E731
        self.assertEqual(f("开始会议模式。"), ("kind", "会议"))
        self.assertEqual(f("好，開始聊天模式"), ("kind", "聊天"))
        self.assertEqual(f("结束场景"), ("end", None))
        self.assertEqual(f("结束。"), ("end", None))
        self.assertIsNone(f("这个会议什么时候结束"))       # 「结束」只认整句
        self.assertIsNone(f("我们开始吧"))
        self.assertEqual(f("结束传"), ("end", None))          # whisper 把「结束场景」听歪了也认
        self.assertEqual(f("结束差景。"), ("end", None))
        self.assertIsNone(f("结束了吗？"))                    # 问句不算
        self.assertIsNone(f("结束以后我们再聊这个"))          # 长句不算
        self.assertIsNone(parse_scene_command("结束", c["kind_words"], c["end_words"], ()))   # 分不清是谁：单说「结束」不认

    def test_scene_commands_by_clause(self):
        """whisper 把两句并成一段（「周三之前可以,结束传景。」）：按标点拆开逐句认。"""
        cfg = mcfg()
        st, disp = MemStore(), NoticeDisplay()
        sc = SceneMode(cfg, None, st, disp, None, None)
        s = Session("会议", "test", cfg)
        s.owner_known = True
        sc.sess, sc.active = s, True
        stopped = []
        sc.stop = lambda why, **kw: stopped.append(why)
        sc._scene_commands(s, [row(time.time(), "我", "周三之前可以,结束传景。")], [])
        time.sleep(0.2)
        self.assertEqual(len(stopped), 1)
        self.assertEqual(st.of("scene_command")[0]["command"], "end")
        sc._scene_commands(s, [], [{"t": time.time(), "text": "好，开始聊天模式"}])
        self.assertEqual((s.kind, disp.notices[-1]), ("聊天", "聊天模式"))


# ---------------------------------------------------------------- 场景决策（不联网：替身代替模型 / 手机 / 存档）
class MemStore:
    def __init__(self):
        self.rows = []
        self.root = "/nonexistent"

    def append(self, name, obj):
        self.rows.append((name, dict(obj)))

    def of(self, typ):
        return [o for n, o in self.rows if o.get("type") == typ]


class NoticeDisplay:
    def __init__(self):
        self.notices = []

    def notice(self, text):
        self.notices.append(text)
        return {"ok": True}


class FakeJudge:
    def __init__(self, intervene=True):
        self.intervene, self.calls = intervene, 0

    def build_input(self, *a):
        return "x"

    def judge(self, text):
        self.calls += 1
        return {"intervene": self.intervene, "reason": "替身理由", "focus": "替身方向",
                "usage": {"promptTokenCount": 600, "candidatesTokenCount": 30}, "model": "fake", "ms": 1, "raw": "{}"}


class FakeQuick:
    def __init__(self):
        import threading
        self.busy = threading.Lock()
        self.directive = None
        self.recent = []


class FakeSlowQ:
    def __init__(self, busy=False):
        self.busy, self._pending, self.jobs = busy, None, []

    def submit(self, job):
        self.jobs.append(job)


class SceneDecisionTests(unittest.TestCase):
    def make(self, budget_cfg=None, kind="通用", judge=True, slow_busy=False):
        cfg = mcfg(budget=budget_cfg or {"max_usd_per_hour": 1.0, "max_slow_calls_per_hour": 40})
        self.now = [10000.0]
        self.trigs = []
        st, disp = MemStore(), NoticeDisplay()
        sc = SceneMode(cfg, None, st, disp, None, None, on_intervene=self.trigs.append,
                       budget=Budget(cfg, clock=lambda: self.now[0]), slow=FakeSlowQ(slow_busy), quick=FakeQuick(),
                       price_fn=lambda u: 0.0005)
        sc.judge = FakeJudge() if judge else None
        s = Session(kind, "test", cfg)
        sc.sess, sc.active = s, True
        s.owner_known = True
        return sc, s, st, disp, SentinelRules(cfg)

    def feed(self, s, *rows):
        s.rows.extend(rows)

    def test_question_judged_and_cooldown(self):
        sc, s, st, disp, rules = self.make()
        t = time.time()
        self.feed(s, row(t - 5, "对方", "这个价格你能接受吗"))
        d = sc._sentinel_eval(s, rules, "event")
        self.assertEqual((d["decision"], d["via"]), ("intervene", "llm"))
        self.assertEqual(self.trigs[-1]["kind"], "sentinel")
        self.assertEqual(self.trigs[-1]["focus"], "替身方向")
        self.feed(s, row(t - 1, "对方", "那你们什么时候能交付"))
        d = sc._sentinel_eval(s, rules, "event")
        self.assertEqual(d["via"], "cooldown")                         # 45 秒内不再插话
        self.assertEqual(sc.judge.calls, 1)                            # 冷却中不花钱问模型
        self.assertEqual(len(st.of("sentinel")), 2)

    def test_event_without_hits_not_logged_but_tick_is(self):
        sc, s, st, disp, rules = self.make()
        self.feed(s, row(time.time() - 3, "对方", "我跟你说一下情况"))
        self.assertIsNone(sc._sentinel_eval(s, rules, "event"))
        d = sc._sentinel_eval(s, rules, "tick")
        self.assertEqual((d["decision"], d["reason"]), ("silent", "规则无命中"))
        self.assertEqual(len(st.of("sentinel")), 1)

    def test_budget_pause_notice_once_and_press_still_works(self):
        sc, s, st, disp, rules = self.make(budget_cfg={"max_usd_per_hour": 0.001, "max_slow_calls_per_hour": 40})
        sc.budget.add_usd(0.002, "fast")
        t = time.time()
        for i in range(3):
            self.feed(s, row(t - 10 + i, "对方", f"第{i}个问题是什么"))
            d = sc._sentinel_eval(s, rules, "event")
            self.assertEqual(d["via"], "budget")
        self.assertEqual(disp.notices, ["花费到上限，提词和哨兵暂停"])   # 镜片只提示一次
        self.assertEqual(sc.judge.calls, 0)
        self.assertEqual(len(st.of("budget")), 1)
        self.feed(s, row(t, "我", "帮我看看这个"))                     # 主人口头指令照常响应
        d = sc._sentinel_eval(s, rules, "event")
        self.assertEqual((d["decision"], self.trigs[-1]["kind"]), ("intervene", "voice_command"))
        self.now[0] += 3601
        sc._budget_resume(s)
        self.assertEqual(st.of("budget")[-1]["action"], "resumed")

    def test_meeting_rule_only(self):
        sc, s, st, disp, rules = self.make(kind="会议")
        sc.c["meeting_external"] = False              # 默认 true；这里测关掉时的老行为
        self.feed(s, row(time.time() - 3, "对方", "这个方案你同意吗"))
        d = sc._sentinel_eval(s, rules, "event")
        self.assertEqual((d["decision"], d["via"]), ("silent", "rule"))
        self.assertIn("会议", d["reason"])
        self.assertEqual(sc.judge.calls, 0)
        self.assertEqual(self.trigs, [])

    def test_slow_tick_skip_and_submit(self):
        sc, s, st, disp, rules = self.make(slow_busy=True)
        self.feed(s, row(time.time() - 3, "对方", "随便说点什么"))
        d = sc._slow_tick(s)
        self.assertEqual((d["action"], d["reason"][:6]), ("skipped", "上一轮慢思考"))
        self.assertEqual(sc.slow.jobs, [])                             # 不排队
        sc.slow.busy = False
        d = sc._slow_tick(s)
        self.assertEqual(d["action"], "submitted")
        self.assertEqual(sc.slow.jobs[0]["type"], "tick")
        self.assertIn("场景模式（通用）", sc.slow.jobs[0]["context"])
        d = sc._slow_tick(s)
        self.assertIn("没有新转写", d["reason"])                       # 没新内容就不白叫 codex
        sc.budget.max_codex = 1
        sc.budget.add_codex()
        self.feed(s, row(time.time() - 1, "对方", "又说了一句"))
        d = sc._slow_tick(s)
        self.assertIn("次数到上限", d["reason"])
        self.assertEqual(disp.notices, ["慢思考到上限，定时轮停"])

    def test_policy_applied_clamped(self):
        sc, s, st, disp, rules = self.make()
        sc.on_directive({"id": "s1", "directive": "x", "photo_policy": {"mode": "interval", "interval_s": 1, "watch": "白板"}})
        self.assertEqual((s.policy["interval_s"], s.policy["watch"]), (5.0, "白板"))
        sc.on_directive({"id": "s2", "directive": "x", "photo_policy": {"mode": "silent", "interval_s": 60}})
        self.assertEqual(s.policy["mode"], "silent")
        self.assertEqual(len(st.of("photo_policy")), 2)


# ---------------------------------------------------------------- 实时化
def _noise(sec, amp, seed=1):
    rnd = random.Random(seed)
    return au.pack_i16([int(rnd.uniform(-amp, amp)) for _ in range(int(sec * 16000))])


class SegmenterTests(unittest.TestCase):
    """L0 按停顿断句：停顿 0.6 秒截句、单句最长 8 秒强切、人声太短丢掉、回声屏蔽的帧当静音。"""
    def feed_all(self, pcm, seg=None, step_s=0.3, **kw):
        seg = seg or au.Segmenter()
        out, step = [], int(step_s * 32000)
        for i in range(0, len(pcm), step):
            out += seg.feed(pcm[i:i + step], i, **kw)
        return out, seg

    def test_pause_cut(self):
        quiet = lambda s, k: _noise(s, 4, k)        # noqa: E731  约 -80 dBFS
        pcm = quiet(2.5, 1) + _noise(1.5, 3000, 2) + quiet(1.0, 3) + _noise(0.8, 3000, 4) + quiet(1.2, 5)
        utts, seg = self.feed_all(pcm, wall_of=lambda pos: 1000.0 + pos / 32000.0)
        self.assertEqual([u["reason"] for u in utts], ["pause", "pause"])
        self.assertAlmostEqual(utts[0]["voiced_s"], 1.5, delta=0.15)
        self.assertAlmostEqual(utts[0]["t_speech_end"], 1004.0, delta=0.15)       # 第一句人声在 4.0 秒结束
        self.assertAlmostEqual(utts[0]["dur_s"], 1.5 + 0.3 + 0.2, delta=0.15)      # 前后各多带一点
        self.assertLess(utts[0]["t_cut"] - 0, time.time() + 1)
        self.assertEqual(seg.stats["utts"], 2)

    def test_max_cut_and_short_drop(self):
        pcm = _noise(2.0, 4, 1) + _noise(10.0, 3000, 2) + _noise(1.0, 4, 3) + _noise(0.2, 3000, 4) + _noise(1.5, 4, 5)
        utts, seg = self.feed_all(pcm)
        self.assertEqual(utts[0]["reason"], "max")
        self.assertLessEqual(utts[0]["dur_s"], 8.4)
        self.assertEqual(len(utts), 2)                           # 10 秒长句切两句；0.2 秒的「咔」丢掉
        self.assertEqual(seg.stats["dropped_short"], 1)
        self.assertGreaterEqual(seg.stats["cut_max"], 1)

    def test_echo_muted_frames(self):
        pcm = _noise(2.0, 4, 1) + _noise(1.5, 3000, 2) + _noise(1.5, 4, 3)
        wall = lambda pos: 500.0 + pos / 32000.0                  # noqa: E731
        utts, seg = self.feed_all(pcm, wall_of=wall, muted=lambda a, b: 501.9 <= b and a <= 503.6)
        self.assertEqual(utts, [])                               # 眼镜自己在放：整段当静音
        self.assertGreaterEqual(seg.stats["muted_frames"], 15)

    def test_flush_and_gap(self):
        seg = au.Segmenter()
        seg.feed(_noise(2.0, 4, 1), 0)
        seg.feed(_noise(1.0, 3000, 2), 64000)
        out = seg.feed(_noise(0.5, 4, 3), 999999 * 2)            # 位置接不上：半句照截
        self.assertEqual([u["reason"] for u in out], ["gap"])
        seg.feed(_noise(1.0, 3000, 2), 999999 * 2 + 16000)
        self.assertEqual([u["reason"] for u in seg.flush()], ["flush"])


class EchoGuardTests(unittest.TestCase):
    def test_window(self):
        from core.echo import EchoGuard, wav_seconds
        now = [100.0]
        g = EchoGuard(tail_s=1.0, kbps=1000, clock=lambda: now[0])
        tok = g.begin(2.0, 125000, "play")                       # 推 1 秒 + 放 2 秒 + 尾巴 1 秒
        self.assertTrue(g.muted(100.5))
        self.assertTrue(g.muted(103.9))
        self.assertFalse(g.muted(104.1))
        now[0] = 102.5
        g.started(tok, 2.0)                                      # 回包晚了：按回包时刻重算，取晚的
        self.assertTrue(g.muted(105.4))
        tok2 = g.begin(1.0)
        g.cancel(tok2)
        self.assertEqual(g.stats, {"windows": 2, "canceled": 1})
        self.assertFalse(g.muted(99.0, 99.9))
        self.assertAlmostEqual(wav_seconds(au.pcm_to_wav(au.silence(1.5))), 1.5, places=2)

    def test_speak_registers_window(self):
        from core.echo import EchoGuard
        from core.pipeline import QuickReaction
        p = SpeakFallback.Phone(False)
        q = QuickReaction.__new__(QuickReaction)
        q.f = dict(DEFAULTS["fast"], tts="mac")
        q.phone = p
        q.echo = EchoGuard(tail_s=1.0)
        t0 = time.time()
        r = q._speak("你好你好")
        self.assertEqual(r["via"], "mac_tts")
        (s0, e0, info), = q.echo.windows()
        self.assertEqual(info["what"], "play")
        self.assertAlmostEqual(e0 - time.time(), r["tts_s"] + 1.0, delta=0.6)
        self.assertLessEqual(s0, time.time())
        self.assertGreaterEqual(s0, t0 - 0.01)


class LensPushTests(unittest.TestCase):
    """边出字边推：同一时刻最多一个在途显示请求，新的覆盖旧的，不排队。"""
    class SlowDisplay:
        def __init__(self, delay=0.15):
            import threading
            self.delay, self.sent, self.cur, self.max_cur = delay, [], 0, 0
            self.lock = threading.Lock()

        def show_fast(self, text, owner=None, clear_slow=True):
            with self.lock:
                self.cur += 1
                self.max_cur = max(self.max_cur, self.cur)
            time.sleep(self.delay)
            with self.lock:
                self.cur -= 1
                self.sent.append((text, clear_slow))
            return {"ok": True}

    def test_latest_wins_single_inflight(self):
        from core.display import LatestPusher
        d = self.SlowDisplay()
        lp = LatestPusher(d, clear_slow=True)
        for i in range(6):
            lp.push(f"第{i}版", "p1")
            time.sleep(0.02)
        lp.push("最终版", "p1", final=True)
        inf = lp.wait_final("p1", timeout=3)
        self.assertEqual(d.sent[-1], ("最终版", True))
        self.assertLessEqual(len(d.sent), 3)                     # 中间版本被覆盖掉，不排队
        self.assertEqual(d.max_cur, 1)
        self.assertIn("final_done", inf)
        self.assertLessEqual(inf["first_sent"], inf["final_done"])


class PrompterTests(unittest.TestCase):
    class StreamGemini:
        def __init__(self, pieces, first_s=0.05):
            self.pieces, self.first_s, self.calls = pieces, first_s, []

        def stream_text(self, model, system, text, on_text=None, should_stop=None, **kw):
            self.calls.append(text)
            t_sent = time.time()
            time.sleep(self.first_s)
            full, t_first, stopped = "", None, False
            for p in self.pieces:
                full += p
                t_first = t_first or time.time()
                on_text(p, full)
                if should_stop(full):
                    stopped = True
                    break
                time.sleep(0.01)
            return {"text": full, "usage": {"promptTokenCount": 500, "candidatesTokenCount": 20}, "model": model,
                    "ms": 80, "first_ms": 50, "t_first": t_first, "t_sent": t_sent, "stopped": stopped}

    class Disp:
        def __init__(self):
            self.sent = []

        def show_fast(self, text, owner=None, clear_slow=True):
            self.sent.append(text)
            return {"ok": True}

    def make(self, pieces):
        import threading
        from core.prompter import Prompter
        st, d = MemStore(), self.Disp()
        pr = Prompter(mcfg(), self.StreamGemini(pieces), d, st, price_fn=lambda u: 0.0004)
        q = FakeQuick()
        q.last_user_shown_t = 0.0
        pr.attach(quick=q)
        s = Session("通用", "t", mcfg())
        s.lock = threading.Lock()
        now = time.time()
        s.rows = [row(now - 6, "对方", "硬件八万一套，服务费每年两成"), row(now - 2, "对方", "这个价格你们能接受吗")]
        return pr, s, st, d

    def run_one(self, pr, s, text="这个价格你们能接受吗", timing=None):
        r = dict(s.rows[-1], text=text, utt="u1")
        pr._one(1, s, r, dict(timing or {"t_speech_end": time.time() - 1.0, "t_cut": time.time() - 0.4,
                                          "t_asr_done": time.time() - 0.1}))
        return st_of(pr, "prompt")[-1]

    def test_classify_and_wrap(self):
        from core.prompter import classify, wrap_lines
        self.assertEqual(classify("跳过"), "skip")
        self.assertEqual(classify("跳"), "wait")
        self.assertEqual(classify("「跳过」。"), "skip")
        self.assertEqual(classify("服务费偏高"), "prompt")
        # 真模型偶尔把「提词：」当内容吐出来，镜片第一行就是「提词：」
        self.assertEqual(wrap_lines("提词：\n可推荐身边常聚的吃货朋友\n或问对方要不要一起去"),
                         ["可推荐身边常聚的吃货朋友", "或问对方要不要一起去"])
        self.assertEqual(wrap_lines("问身边是否有这类人\n答：有/有几个朋友挺合适的"), ["问身边是否有这类人", "有/有几个朋友挺合适的"])
        self.assertEqual(wrap_lines("【提词】: 先问清\n\n：\n估值口径"), ["先问清", "估值口径"])
        self.assertEqual(wrap_lines("建议约朋友，打边炉适合聚餐"), ["建议约朋友，打边炉适合聚餐"])   # 不带冒号是内容
        self.assertEqual(classify("提词：跳过"), "skip")
        for part in ("提", "提词", "提词：", "答", "答：", "建议"):
            self.assertEqual(classify(part), "wait", part)
        self.assertEqual(classify("答：有"), "prompt")
        self.assertEqual(classify("建议约"), "prompt")
        self.assertEqual(wrap_lines("服务费每年一万六算高了\n先别答应，问问能不能打折"),
                         ["服务费每年一万六算高了", "先别答应，问问能不能打折"])
        lines = wrap_lines("一二三四五六七八九十一二三四五六七八九十")
        self.assertEqual(len(lines), 2)
        self.assertTrue(all(disp_width(x) <= 32 for x in lines))

    def test_stale_utterance_not_prompted(self):
        """重启时积压的旧音频转出来，17 秒前的话照样上了镜。说完超过 max_age_s（6 秒）不再提词。"""
        pr, s, st, d = self.make(["先问清"])
        r = dict(s.rows[-1], utt="u9")
        self.assertIsNone(pr.submit(s, r, {"t_speech_end": time.time() - 17.0}) and None)
        rec = st_of(pr, "prompt")[-1]
        self.assertEqual(rec["result"], "skip_stale")
        self.assertEqual(pr.gemini.calls if hasattr(pr, "gemini") else [], [])
        self.assertEqual(d.sent, [])

    def test_stream_prompt_pushed_with_timing(self):
        pr, s, st, d = self.make(["服务费每年", "1.6万，算高了", "\n先别答应，问能否打折"])
        rec = self.run_one(pr, s)
        self.assertEqual(rec["result"], "prompt")
        self.assertEqual(rec["lines"], ["服务费每年1.6万，算高了", "先别答应，问能否打折"])
        self.assertEqual(d.sent[-1], "服务费每年1.6万，算高了\n先别答应，问能否打折")
        self.assertNotIn("服务费每年", d.sent[:1])                # 第一次上镜不只亮几个字
        for k in ("t_speech_end", "t_cut", "t_asr_done", "t_llm_sent", "t_llm_first_token", "t_first_display_sent",
                  "t_display_done"):
            self.assertIn(k, rec["t"])
        self.assertIn("speech_end→first_display", rec["lat_ms"])
        self.assertIn("【刚说完】", pr.gemini.calls[0])
        self.assertIn("硬件八万", pr.gemini.calls[0])
        rec2 = self.run_one(pr, s, text="这个价格你们能接受吗？真的吗")   # 同样的提词不再上镜
        self.assertEqual(rec2["result"], "dup")

    def test_skip_stops_early(self):
        pr, s, st, d = self.make(["跳过", "（后面的不该读）"])
        rec = self.run_one(pr, s, text="好的好的谢谢")
        self.assertEqual((rec["result"], rec["stopped"]), ("skip", True))
        self.assertEqual(d.sent, [])

    def test_held_after_user_fast(self):
        pr, s, st, d = self.make(["先问清估值口径", "\n再谈条款"])
        pr.quick.last_user_shown_t = time.time()                 # 主人刚按镜腿、快反刚上镜
        rec = self.run_one(pr, s)
        self.assertEqual(rec["result"], "held")
        self.assertEqual(d.sent, [])

    def test_submit_filters(self):
        pr, s, st, d = self.make(["x"])
        self.assertEqual(pr.submit(s, row(time.time(), "对方", "嗯嗯"))["result"], "skip_short")
        pr.inflight = 99                                         # 在途满了：只留最新一句待办，旧的作废
        pr.submit(s, dict(row(time.time(), "对方", "第一句比较长的话"), utt="a"))
        pr.submit(s, dict(row(time.time(), "对方", "第二句比较长的话"), utt="b"))
        self.assertEqual(pr.pending[2]["utt"], "b")
        self.assertEqual(st_of(pr, "prompt")[-1]["result"], "superseded")


def st_of(pr, typ):
    return pr.store.of(typ)


class WearPauseTests(unittest.TestCase):
    def make(self):
        cfg = mcfg()
        st, disp = MemStore(), NoticeDisplay()
        sc = SceneMode(cfg, None, st, disp, None, None, quick=None)
        s = Session("通用", "t", cfg)
        sc.sess, sc.active = s, True
        return sc, s, st, disp

    def w(self, v):
        return {"auto_reconnect": {"active": False, "wearing": v}}

    def test_pause_and_resume(self):
        sc, s, st, disp = self.make()
        sc.prompter = object()
        t = 1000.0
        sc._wear_check(s, self.w(True), now=t)
        sc._wear_check(s, self.w(False), now=t + 1)
        sc._wear_check(s, self.w(False), now=t + 40)
        self.assertFalse(s.paused_wear)
        sc._wear_check(s, self.w(True), now=t + 45)              # 中途戴回去过：重新计时
        sc._wear_check(s, self.w(False), now=t + 46)
        sc._wear_check(s, self.w(False), now=t + 100)
        self.assertFalse(s.paused_wear)
        sc._wear_check(s, self.w(False), now=t + 106.5)
        self.assertTrue(s.paused_wear)
        self.assertEqual(disp.notices, ["已摘下，场景暂停"])
        self.assertFalse(sc.prompter_on(s))                      # 暂停时不提词
        self.assertIsNone(sc._sentinel_eval(s, SentinelRules(sc.cfg), "tick"))   # 哨兵也不判
        sc._wear_check(s, self.w(True), now=t + 200)
        sc._wear_check(s, self.w(False), now=t + 205)            # 手持晃一下：报 true 5 秒又 false，不恢复
        sc._wear_check(s, self.w(True), now=t + 210)
        sc._wear_check(s, self.w(True), now=t + 219)
        self.assertTrue(s.paused_wear)
        sc._wear_check(s, self.w(True), now=t + 220.5)
        self.assertFalse(s.paused_wear)
        self.assertTrue(s.l0_reset)
        self.assertEqual(disp.notices[-1], "已戴上，场景继续")
        acts = [d["action"] for d in st.of("scene")]
        self.assertEqual(acts, ["pause", "resume"])

    def test_mic_off_after_long_unworn(self):
        """摘下满 wear_mic_off_s 关两路麦克风、龙头不自动重开；一报戴着立刻重开（不等 10 秒恢复）。"""
        class Ph:
            def __init__(self):
                self.stops = []

            def stop_stream(self, which):
                self.stops.append(which)
                return True, "HTTP 200"

        class Tp:
            def __init__(self):
                self.calls = []

            def suspend(self, on):
                self.calls.append(on)

            def boost(self, on):
                pass

        cfg = mcfg()
        st, disp, ph, tp = MemStore(), NoticeDisplay(), Ph(), Tp()
        sc = SceneMode(cfg, ph, st, disp, None, tp, quick=None)
        s = Session("通用", "t", cfg)
        sc.sess, sc.active = s, True
        t = 1000.0
        sc._wear_check(s, self.w(False), now=t)
        sc._wear_check(s, self.w(False), now=t + 61)
        self.assertTrue(s.paused_wear)
        self.assertFalse(s.mic_off)
        sc._wear_check(s, self.w(False), now=t + 179)
        self.assertFalse(s.mic_off)
        sc._wear_check(s, self.w(False), now=t + 181)
        self.assertTrue(s.mic_off)
        self.assertEqual(ph.stops, ["ear", "audio"])
        self.assertEqual(tp.calls, [True])
        sc._wear_check(s, self.w(False), now=t + 300)              # 不重复关
        self.assertEqual(ph.stops, ["ear", "audio"])
        sc._wear_check(s, self.w(True), now=t + 301)               # 一报戴着就重开（场景还在暂停，等 10 秒）
        self.assertFalse(s.mic_off)
        self.assertEqual(tp.calls, [True, False])
        self.assertTrue(s.paused_wear)
        acts = [d["action"] for d in st.of("scene")]
        self.assertEqual(acts, ["pause", "mic_off", "mic_on"])
        cfg["scene"]["wear_mic_off_s"] = 0                         # 0 = 不关
        sc2 = SceneMode(cfg, Ph(), MemStore(), NoticeDisplay(), None, Tp(), quick=None)
        s2 = Session("通用", "t", cfg)
        sc2.sess, sc2.active = s2, True
        sc2._wear_check(s2, self.w(False), now=t)
        sc2._wear_check(s2, self.w(False), now=t + 5000)
        self.assertTrue(s2.paused_wear)
        self.assertFalse(s2.mic_off)

    def test_tap_suspend_blocks_kick(self):
        from core.tap import AudioTap

        class Ph:
            def __init__(self):
                self.starts = []

            def start_stream(self, which, source="MIC"):
                self.starts.append(which)
                return True, "ok"
        cfg = mcfg()
        ph = Ph()
        tp = AudioTap(ph, cfg)
        tp._t0 -= 100                                              # 假装启动 100 秒了、一直没数据
        tp.rings["ear"].supported = True
        tp.suspend(True)
        tp._kick("ear")
        self.assertEqual(ph.starts, [])
        tp.suspend(False)
        tp._kick("ear")
        self.assertEqual(ph.starts, ["ear"])

    def test_missing_signal_never_pauses(self):
        sc, s, st, disp = self.make()
        for i in range(5):
            sc._wear_check(s, {"auto_reconnect": {"active": False}}, now=1000.0 + i * 100)
            sc._wear_check(s, self.w(None), now=1050.0 + i * 100)
        self.assertFalse(s.paused_wear)
        self.assertEqual([d["action"] for d in st.of("scene")], ["wear_unknown"])   # 只记一次


def _fx(name):
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", name), "rb") as f:
        return f.read()


class SharpnessTests(unittest.TestCase):
    """清晰度判定，阈值 15（眼镜实拍标定：运动模糊约 3、正常约 28）；夹具是合成图。"""
    fx = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")

    def test_blur_vs_sharp(self):
        from core.camera import sharpness
        blur = sharpness(_fx("blur.jpg"))
        sharp = sharpness(_fx("sharp.jpg"))
        self.assertLess(blur, 15)
        self.assertGreater(sharp, 15)
        self.assertIsNone(sharpness(b"not a jpeg"))

    def test_camera_blurry_not_last(self):
        blur = _fx("blur.jpg")
        sharp = _fx("sharp.jpg")
        cam = Camera(PhotoPhone([blur, sharp]), mcfg())
        s1 = cam.take("interval", check_sharp=True)
        self.assertTrue(s1["blurry"])
        self.assertIsNone(cam.last)                              # 糊的不进 last：不会被拿去送模型
        s2 = cam.take("interval_retake", check_sharp=True)
        self.assertFalse(s2["blurry"])
        self.assertIs(cam.last, s2)
        self.assertEqual(cam.snapshot()["blurry"], 1)


class ScenePhotoTests(unittest.TestCase):
    """头稳再拍 + 拍糊补拍（场景拍照路径）。"""
    class Phone:
        def __init__(self, images, still_seq):
            self.images, self.still = list(images), list(still_seq)
            self.status_calls = 0

        def photo(self, w, h, q, timeout_ms):
            return self.images.pop(0), "300"

        def request(self, method, path, params=None, timeout=None, **kw):
            self.status_calls += 1
            sm = self.still.pop(0) if len(self.still) > 1 else self.still[0]

            class R:
                def json(_):
                    return {"glass_dev": {"hb_age_ms": 100, "head": {"seq": 1, "still_ms": sm, "imu": "ok"}}}
            return R()

    class Store(MemStore):
        def __init__(self):
            super().__init__()
            import tempfile
            self.dir = tempfile.mkdtemp(prefix="brain-unit-")
            self.saved = []

        def save_bytes(self, sub, name, data):
            self.saved.append(name)
            return f"{sub}/{name}"

        def day_dir(self):
            return self.dir

    def make(self, images, still_seq, **scene):
        cfg = mcfg(scene=dict({"head_still_max_wait_s": 2.0}, **scene))
        ph = self.Phone(images, still_seq)
        st = self.Store()
        cam = Camera(ph, cfg)
        sc = SceneMode(cfg, ph, st, NoticeDisplay(), None, None, camera=cam)
        s = Session("通用", "t", cfg)
        sc.sess = s
        return sc, s, st, cam, ph

    def test_wait_still_then_retake_blurry(self):
        blur = _fx("blur.jpg")
        sharp = _fx("sharp.jpg")
        sc, s, st, cam, ph = self.make([blur, sharp], [0, 0, 600])
        t0 = time.time()
        shot = sc._capture(s, "head_turn")
        rec = st.of("photo")[-1]
        self.assertGreaterEqual(rec["head_wait"]["polls"] if "polls" in rec["head_wait"] else 3, 3)
        self.assertTrue(rec["head_wait"]["ok"])                   # 等到头稳（第 3 次看到 still 600ms）
        self.assertLess(time.time() - t0, 3)
        self.assertTrue(rec["retake"])                            # 第一张糊了 → 补拍
        self.assertLess(rec["blurry_first"]["sharp"], 15)
        self.assertFalse(rec["blurry"])
        self.assertIs(cam.last, shot)
        self.assertTrue(any(n.endswith("-blur.jpg") for n in st.saved))   # 糊的只存档

    def test_wait_gives_up_and_both_blurry(self):
        blur = _fx("blur.jpg")
        sc, s, st, cam, ph = self.make([blur, blur], [0], head_still_max_wait_s=0.6)
        t0 = time.time()
        shot = sc._capture(s, "interval")
        rec = st.of("photo")[-1]
        self.assertIsNone(shot)
        self.assertFalse(rec["head_wait"]["ok"])                  # 等不到头稳：照拍
        self.assertTrue(rec["blurry"] and rec["retake"])
        self.assertIn("不送模型", rec["decision"])
        self.assertIsNone(cam.last)
        self.assertLess(time.time() - t0, 2.5)


class OwnerDuringEchoTests(unittest.TestCase):
    """眼镜放声音期间全场声道屏蔽了，主人声道照常：放完后把这段主人声道另转认口令。"""
    def test_owner_buffer_flushed_after_echo(self):
        cfg = mcfg()
        sc = SceneMode(cfg, None, MemStore(), NoticeDisplay(), None, None)
        s = Session("通用", "t", cfg)
        st = {}
        muted = lambda a, b: a < 102.0                                     # noqa: E731  102 秒前眼镜在放
        loud, quiet = au.pack_i16([3000, -3000] * 4800), au.silence(0.6)  # 0.6 秒主人说话 / 0.6 秒静音
        sc._owner_during_echo(s, st, muted, 100.0, 100.6, loud)
        sc._owner_during_echo(s, st, muted, 100.6, 101.2, loud)
        self.assertTrue(s.owner_q.empty())                               # 还在放：先攒着
        sc._owner_during_echo(s, st, muted, 102.0, 102.6, quiet)
        pcm, t0 = s.owner_q.get_nowait()
        self.assertEqual((len(pcm), t0), (2 * len(loud), 100.0))
        sc._owner_during_echo(s, st, muted, 100.0, 100.6, quiet)         # 屏蔽期间主人没说话：不转
        sc._owner_during_echo(s, st, muted, 102.0, 102.6, quiet)
        self.assertTrue(s.owner_q.empty())


class StreamL0Tests(unittest.TestCase):
    """断句后的一句：转写 → 标说话人 → transcript → 「对方」的交给提词（带延迟时刻）。"""
    class ASR:
        def __init__(self, segs):
            self.segs, self.kw = segs, []

        def transcribe_pcm(self, pcm, rate=16000, **kw):
            self.kw.append(kw)
            return {"segments": [{"start": a, "end": b, "text": t} for a, b, t in self.segs], "dropped": [], "asr_ms": 600}

    class Prompter:
        def __init__(self):
            self.got = []

        def submit(self, s, row, timing=None):
            self.got.append((row, timing))

    def test_utterance_to_prompter(self):
        cfg = mcfg()
        st = MemStore()
        asr = self.ASR([(0.3, 1.6, "这个估值"), (1.6, 2.4, "你觉得合理吗")])
        sc = SceneMode(cfg, None, st, NoticeDisplay(), asr, None, prompter=self.Prompter())
        s = Session("通用", "t", cfg)
        sc.sess = s
        now = time.time()
        u = {"pcm": au.silence(2.6), "start_pos": 0, "end_pos": 83200, "dur_s": 2.6, "voiced_s": 2.0, "reason": "pause",
             "t_start": now - 3.2, "t_speech_end": now - 0.8, "t_cut": now - 0.1, "muted_s": 0.0}
        rows = sc._l0_utterance(s, u)
        self.assertEqual([r["text"] for r in rows], ["这个估值你觉得合理吗"])   # 同一人的相邻段并成一行
        self.assertEqual(rows[0]["speaker"], "?")
        self.assertEqual(asr.kw[0].get("audio_ctx"), 512)
        (prow, timing), = sc.prompter.got
        self.assertIs(prow, rows[0])
        self.assertEqual(timing["cut_reason"], "pause")
        self.assertAlmostEqual(timing["t_speech_end"], now - 0.8)
        self.assertEqual(len(st.rows), 1)

    def test_ghost_tail_segment_dropped(self):
        """强切的一句，whisper 返回正常段 + 0.13 秒同文字尾巴段 → 只出一行，说话人不是「?」。"""
        cfg = mcfg()
        st = MemStore()
        txt = "其中一家给的估值是2个亿,另一家还在做禁调。"
        asr = self.ASR([(0.0, 6.2, txt), (6.2, 6.33, txt)])
        sc = SceneMode(cfg, None, st, NoticeDisplay(), asr, None, prompter=self.Prompter())
        s = Session("通用", "t", cfg)
        sc.sess = s
        now = time.time()
        quiet = au.pack_i16([20, -20] * int(16000 * 6.5 / 2))          # 6.5 秒主人声道没声音 = 对方在说
        u = {"pcm": au.silence(6.5), "owner_pcm": quiet, "start_pos": 0, "end_pos": 208000, "dur_s": 6.5,
             "voiced_s": 5.7, "reason": "max", "t_start": now - 7.0, "t_speech_end": now - 0.7, "t_cut": now - 0.1,
             "muted_s": 0.0}
        rows = sc._l0_utterance(s, u)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["text"], txt)
        self.assertEqual(rows[0]["speaker"], "对方")
        self.assertAlmostEqual(rows[0]["end"] - rows[0]["t"], 6.2, places=2)
        self.assertEqual(len(st.rows), 1)
        self.assertEqual(s.stats["l0_ghost"], 1)
        self.assertEqual(len(sc.prompter.got), 1)

    def test_l0_dedup_rules(self):
        from core.asr import l0_dedup
        segs = [{"start": 0.0, "end": 3.0, "text": "今年签了十二个客户"}, {"start": 3.0, "end": 4.5, "text": "签了十二个客户。"},
                {"start": 4.5, "end": 5.5, "text": "好的"}, {"start": 5.5, "end": 9.0, "text": "回款周期变长了"},
                {"start": 6.25, "end": 6.4, "text": "嗯"}, {"start": 6.4, "end": 6.5, "text": "一家还在做"},
                {"start": 7.0, "end": 7.1, "text": "出界"}]
        kept, dropped = l0_dedup(segs, 6.5)
        self.assertEqual([(k["text"], k["start"], k["end"]) for k in kept],
                         [("今年签了十二个客户", 0.0, 3.0), ("好的", 4.5, 5.5), ("回款周期变长了", 5.5, 6.5),   # 越界的夹紧
                          ("嗯", 6.25, 6.4)])                                           # 一个字的短尾巴照留
        self.assertEqual([d["drop"] for d in dropped], ["重复", "尾巴", "出界"])
        # 前面是半句、后面一段包含它：留后面那段，起点提前
        kept, dropped = l0_dedup([{"start": 0.5, "end": 1.5, "text": "其中一家"},
                                  {"start": 1.5, "end": 4.0, "text": "其中一家给的估值是两个亿"}], 5.0)
        self.assertEqual([(k["text"], k["start"]) for k in kept], [("其中一家给的估值是两个亿", 0.5)])
        # 包含关系只认 ≥ 4 个字的：「好」「好的」两段照留
        kept, _ = l0_dedup([{"start": 0.3, "end": 0.8, "text": "好"}, {"start": 1.0, "end": 1.5, "text": "好的"}], 3.0)
        self.assertEqual(len(kept), 2)

    def test_short_segment_speaker_with_owner(self):
        """主人声道在手时，0.1 秒的极短段 / 落到主人声道末尾外的段也要算出「我 / 对方」，不能标「?」。"""
        loud = au.pack_i16([8000, -8000] * 8000)       # 1 秒
        quiet = au.pack_i16([20, -20] * 8000)
        owner = quiet + loud                            # 2 秒：后 1 秒主人在说
        segs = [{"start": 0.4, "end": 0.45, "text": "a"}, {"start": 1.9, "end": 2.3, "text": "b"},
                {"start": 2.5, "end": 2.6, "text": "c"}]
        label_speakers(segs, owner, 16000, -42.0, 0.0)
        self.assertEqual([x["speaker"] for x in segs], ["对方", "我", "我"])
        tiny = [{"start": 0.0, "end": 0.1, "text": "d"}]
        label_speakers(tiny, au.pack_i16([20, -20] * 800), 16000, -42.0, 0.0)    # 主人声道只有 0.1 秒：兜底对方
        self.assertEqual(tiny[0]["speaker"], "对方")


# ---------------------------------------------------------------- Silero 断句、口令防误触、Gemini 断连重试


def _fixture(name):
    import fx
    return fx.room_noise() if name == "noise" else fx.speech(name)


def _feed(seg, pcm, step_s=0.3):
    out, step = [], int(step_s * 32000)
    for i in range(0, len(pcm), step):
        out += seg.feed(pcm[i:i + step], i)
    return out + seg.flush()


class SileroSegmenterTests(unittest.TestCase):
    """合成夹具（屋里底噪 -52 dBFS，见 fx.py）：Silero 能按停顿截句、纯底噪不出句子；旧能量门的两个坑留作对照。"""

    @classmethod
    def setUpClass(cls):
        from core import vad
        ok, why = vad.available()
        if not ok:
            raise unittest.SkipTest(f"Silero 用不了：{why}")
        cls.vad = vad

    def seg(self, **kw):
        return au.Segmenter(vad=self.vad.SileroVAD(), **kw)

    def test_speech_pause_cut(self):
        """一句合成人声垫在 -52 dBFS 底噪上：Silero 截出来的最后一句按停顿收，不会拖到 8 秒强切。"""
        utts = _feed(self.seg(), _fixture("assistant"))
        self.assertEqual(utts[-1]["reason"], "pause", utts)
        self.assertGreaterEqual(sum(u["voiced_s"] for u in utts), 4.5)
        self.assertEqual(utts[0]["engine"], "silero")
        self.assertIsNotNone(utts[0]["floor_dbfs"])
        self.assertGreater(utts[0]["vad_mean"], 0.6)

    def test_room_noise_no_utterance(self):
        """屋里没人说话（底噪 -52 dBFS）：Silero 不出句子；旧能量门截出一句底噪送 whisper（会幻听）。"""
        pcm = _fixture("noise")
        self.assertEqual(_feed(self.seg(), pcm), [])
        self.assertTrue(_feed(au.Segmenter(floor_cap_dbfs=-60), pcm))

    def test_minus50_floor_pause_cut(self):
        """底噪 -50 dBFS：底噪循环垫底 + 两句合成人声（中间停 1.5 秒）→ 两句都按停顿截，截句点离说完 ≤ 1 秒。"""
        import array
        noise = au._arr(_fixture("noise"))
        speech = au._arr(_fixture("assistant"))
        g = 10 ** ((-50 - -52.0) / 20)
        bed = array.array("h", (max(-32768, min(32767, int(x * g))) for x in noise))
        sp = speech[int(1.0 * 16000):int(7.6 * 16000)]
        pcm = bed[:3 * 16000] + sp + bed[:int(1.5 * 16000)] + sp + bed
        utts = []
        seg = self.seg()
        step = int(0.3 * 32000)
        b = pcm.tobytes()
        for i in range(0, len(b), step):
            for u in seg.feed(b[i:i + step], i):
                u["cut_at"] = (i + step) / 32000
                utts.append(u)
        self.assertEqual([u["reason"] for u in utts], ["pause", "pause"], [(u["reason"], u["dur_s"]) for u in utts])
        for u in utts:
            self.assertLessEqual(u["cut_at"] - u["speech_end_pos"] / 32000, 1.0)

    def test_cpu_per_frame(self):
        """空闲机器上每 100ms 帧约 0.2 ms；机器被别的活占满（load 30+）时也要远低于 100ms 的实时预算。取 3 次最快的。"""
        pcm = _fixture("assistant")
        _feed(self.seg(), pcm[:32000])
        best = 1e9
        for _ in range(3):
            seg = self.seg()
            t = time.perf_counter()
            _feed(seg, pcm)
            best = min(best, (time.perf_counter() - t) / (len(pcm) / 3200) * 1000)
        self.assertLess(best, 10.0, f"每 100ms 帧 {best:.2f} ms")

    def test_prime_and_voicegate(self):
        seg = self.seg()
        seg.prime(_fixture("noise"))
        thr, floor = seg.threshold()
        self.assertAlmostEqual(floor, -52.5, delta=2.0)
        g = au.VoiceGate(vad=self.vad.SileroVAD())
        self.assertFalse(g.check(_fixture("noise"))[0])
        ok, info = g.check(_fixture("assistant"))
        self.assertTrue(ok, info)
        self.assertEqual(info["engine"], "silero")

    def test_make_vad_fallback(self):
        from core.vad import make_vad
        self.assertEqual(make_vad({"vad_engine": "energy"}), (None, "energy"))
        self.assertEqual(make_vad({"vad_engine": "silero", "vad_model": "/nonexistent/x.onnx"})[1], "silero")  # 退到自带那份
        v, eng = make_vad({"vad_engine": "silero"})
        self.assertEqual(eng, "silero")
        self.assertIsNotNone(v)


class PinyinTests(unittest.TestCase):
    def test_similarity(self):
        from core import pinyin as P
        self.assertTrue(P.available())
        self.assertGreaterEqual(P.similar("结束场景", "结束差景"), 0.85)
        self.assertGreaterEqual(P.similar("开始会议模式", "开始会映螺式"), 0.8)
        self.assertGreaterEqual(P.similar("开始会议模式", "開始會議為是"), 0.8)       # 繁体也认
        self.assertLess(P.similar("结束场景", "你还有什么其他想问呢"), 0.3)
        self.assertLess(P.similar("开始聊天模式", "开始会议模式"), 0.75)          # 两个口令之间分得开

    def test_match_scene_command_fuzzy(self):
        from core.scene import match_scene_command
        c = DEFAULTS["scene"]
        f = lambda t, fz=0.75: match_scene_command(t, c["kind_words"], c["end_words"], c["end_exact"], 5, fz)  # noqa: E731
        self.assertEqual(f("开始会映螺式")["kind"], "会议")
        self.assertEqual(f("开始会映螺式")["how"], "fuzzy")
        self.assertIsNone(f("开始会映螺式", 0.0))                                   # 不开模糊就不认（L0 行只认字面）
        self.assertEqual(f("结束差景")["how"], "exact" if "结束差景" in c["end_words"] else "prefix")
        self.assertIsNone(f("你还有什么吉他想问呢"))
        self.assertIsNone(f("我觉得开始开会以后再说这个模式"))                      # 长句不做模糊
        self.assertIsNone(f("开始会议了吗？"))                                       # 问句不认

    def test_command_in(self):
        from core.scene import command_in
        c = DEFAULTS["scene"]
        self.assertTrue(command_in("结束差景。", "end", None, c["kind_words"], c["end_words"])[0])
        self.assertTrue(command_in("周三之前可以,结束传景。", "end", None, c["kind_words"], c["end_words"])[0])
        self.assertFalse(command_in("你还有什么吉他想问呢? 人均大概多少?", "end", None, c["kind_words"], c["end_words"])[0])
        self.assertTrue(command_in("开始会议为是", "kind", "会议", c["kind_words"], c["end_words"])[0])
        self.assertFalse(command_in("开始聊天模式", "kind", "会议", c["kind_words"], c["end_words"])[0])
        self.assertTrue(command_in("帮我看一看这个", "word", None, None, None, ["帮我看看"])[0])


class OwnerCmdVerifyTests(unittest.TestCase):
    """主人声道另转出来的口令要核实才执行（whisper 会把引导文字照抄成「结束场景。」把场景关了）。"""

    class ASR:
        """第一次调用 = 带口令引导的主人声道另转；之后 = 不带口令引导的重转。"""
        def __init__(self, first, again=()):
            self.first, self.again, self.calls = first, list(again), []

        def transcribe_pcm(self, pcm, rate=16000, **kw):
            self.calls.append(kw)
            segs = self.first if len(self.calls) == 1 else self.again
            return {"segments": [{"start": a, "end": b, "text": t} for a, b, t in segs], "dropped": []}

    def rig(self, asr, kind="通用"):
        cfg = mcfg()
        st = MemStore()
        sc = SceneMode(cfg, None, st, NoticeDisplay(), asr, None)
        s = Session(kind, "t", cfg)
        s.owner_known = True
        sc.sess, sc.active = s, True
        stopped = []
        sc.stop = lambda why, **kw: stopped.append(why)
        return sc, s, st, stopped

    def test_incident_replay_rejected(self):
        """主人声道（合成人声，主人说「今天测试眼睛。现在是晚上七点半。」），引导文字被照抄成「结束场景。」：
        有人声、字数时长也说得过去，但全场声道和不带口令引导的重转都没有这个口令 → 不关场景、不进 owner_utts、记一条拒绝。"""
        owner = _fixture("owner")
        # ① 照抄的「结束场景。」时间戳盖住整段 4 秒人声：4 个字配 4 秒人声，字数和时长对不上，第二关就拒
        asr = self.ASR([(0.5, 4.6, "结束场景。")], [(0.5, 4.6, "今天测试眼睛。现在是晚上七点半。")])
        sc, s, st, stopped = self.rig(asr)
        utts = sc._owner_asr(s, owner, time.time(), {"uid": "x-1", "l0_text": "今天测试眼睛,现在是晚上七点半。"})
        self.assertEqual(utts, [])
        self.assertIn("对不上", st.of("scene_command_rejected")[0]["reason"])
        # ② 时间戳只盖住 1 秒人声（字数时长说得过去）：全场声道和不带口令引导的重转都没有这个口令 → 拒
        asr = self.ASR([(0.5, 1.6, "结束场景。")], [(0.5, 4.6, "今天测试眼睛。现在是晚上七点半。")])
        sc, s, st, stopped = self.rig(asr)
        with self.assertLogs("brain", level="INFO") as lg:
            utts = sc._owner_asr(s, owner, time.time(), {"uid": "x-1", "l0_text": "今天测试眼睛,现在是晚上七点半。"})
        time.sleep(0.1)
        self.assertEqual(utts, [])
        self.assertEqual(stopped, [])
        self.assertEqual(s.owner_utts, [])
        rej = st.of("scene_command_rejected")
        self.assertEqual(len(rej), 1)
        self.assertIn("没有佐证", rej[0]["reason"])
        self.assertTrue(any("不执行" in m for m in lg.output))
        self.assertEqual(asr.calls[1].get("prompt"), DEFAULTS["asr"]["l0_prompt"])      # 重转不带口令词
        self.assertEqual(s.stats["owner_cmd_rejected"], 1)

    def test_real_end_corroborated_by_l0(self):
        loud = au.pack_i16([6000, -6000] * int(16000 * 1.2 / 2))
        owner = au.silence(0.3) + loud + au.silence(0.3)
        asr = self.ASR([(0.3, 1.5, "结束场景。")])
        sc, s, st, stopped = self.rig(asr)
        sc._owner_asr(s, owner, time.time(), {"uid": "x-2", "l0_text": "结束差景。"})
        time.sleep(0.2)
        self.assertEqual(len(stopped), 1)
        self.assertEqual(len(asr.calls), 1)                         # L0 已经佐证，不用重转
        self.assertEqual(st.of("scene_command")[0]["src"], "owner_asr")

    def test_fuzzy_kind_corroborated_by_retranscribe(self):
        """眼镜放声音期间攒的主人声道（没有 L0 转写）：「开始会映螺式」→ 重转「开始会议为是」佐证 → 切会议。"""
        loud = au.pack_i16([6000, -6000] * int(16000 * 1.6 / 2))
        owner = au.silence(0.2) + loud + au.silence(0.2)
        asr = self.ASR([(0.2, 1.8, "开始会映螺式。")], [(0.2, 1.8, "开始会议为是。")])
        sc, s, st, stopped = self.rig(asr)
        sc.set_kind = lambda kind, why="": setattr(s, "kind", kind)
        sc._owner_asr(s, owner, time.time())
        self.assertEqual(s.kind, "会议")
        self.assertEqual(st.of("scene_command")[0]["how"], "fuzzy")

    def test_doubled_command_counts_once(self):
        """whisper 把口令吐两遍「开始会议模式。开始会议模式。」：字数按一遍算（12 字 / 0.6 秒会超 15 字每秒被误拒）。"""
        loud = au.pack_i16([6000, -6000] * int(16000 * 0.6 / 2))
        owner = au.silence(0.5) + loud + au.silence(0.5)
        asr = self.ASR([(0.6, 1.0, "开始会议模式。开始会议模式。")])
        sc, s, st, stopped = self.rig(asr)
        sc.set_kind = lambda kind, why="": setattr(s, "kind", kind)
        sc._owner_asr(s, owner, time.time(), {"uid": "x-6", "l0_text": "开始会映螺式。"})
        self.assertEqual(s.kind, "会议", st.of("scene_command_rejected"))

    def test_silent_owner_rejected(self):
        """主人声道那段几乎没声（凭空吐的）：能量这一关就拒，连重转都不做。"""
        owner = au.pack_i16([30, -30] * 16000 * 3)
        asr = self.ASR([(0.2, 2.0, "结束场景。")], [(0.2, 2.0, "结束场景。")])
        sc, s, st, stopped = self.rig(asr)
        sc._owner_asr(s, owner, time.time(), {"uid": "x-3", "l0_text": "结束场景。"})
        time.sleep(0.1)
        self.assertEqual(stopped, [])
        self.assertIn("几乎没人声", st.of("scene_command_rejected")[0]["reason"])
        self.assertEqual(len(asr.calls), 1)

    def test_sentinel_word_needs_corroboration(self):
        """「帮我看看。」也是引导文字里的词：没佐证就不进 owner_utts，哨兵看不到；有佐证照常。"""
        owner = _fixture("owner")
        asr = self.ASR([(0.5, 4.6, "帮我看看。")], [(0.5, 4.6, "今天测试眼睛。")])
        sc, s, st, stopped = self.rig(asr)
        self.assertEqual(sc._owner_asr(s, owner, time.time(), {"uid": "x-4", "l0_text": "今天测试眼睛"}), [])
        hits = SentinelRules(mcfg()).screen([], [], owner_utts=s.owner_utts)
        self.assertEqual(hits, [])
        asr2 = self.ASR([(0.5, 2.0, "帮我看看这个。")])
        sc2, s2, _, _ = self.rig(asr2)
        utts = sc2._owner_asr(s2, owner, time.time(), {"uid": "x-5", "l0_text": "帮我看看这个"})
        self.assertEqual(len(utts), 1)
        self.assertEqual(SentinelRules(mcfg()).screen([], [], owner_utts=s2.owner_utts)[0]["rule"], "command")

    def test_l0_utterance_passes_l0_text(self):
        """断句后一句里主人声道有人声 → 交给另转线程时带上同一句全场声道的 L0 文字（佐证用）；transcript 行带断句参数。"""
        cfg = mcfg()
        st = MemStore()
        asr = StreamL0Tests.ASR([(0.2, 1.5, "开始会映螺式。")])
        sc = SceneMode(cfg, None, st, NoticeDisplay(), asr, None)
        s = Session("通用", "t", cfg)
        sc.sess = s
        loud = au.pack_i16([8000, -8000] * int(16000 * 1.4 / 2))
        now = time.time()
        u = {"pcm": au.silence(1.8), "owner_pcm": au.silence(0.2) + loud + au.silence(0.2), "start_pos": 0,
             "end_pos": 57600, "dur_s": 1.8, "voiced_s": 1.3, "reason": "pause", "t_start": now - 2.5,
             "t_speech_end": now - 0.7, "t_cut": now - 0.1, "muted_s": 0.0, "engine": "silero", "thr_dbfs": -44.1,
             "floor_dbfs": -52.1, "vad_mean": 0.91, "vad_pause": 0.05}
        rows = sc._l0_utterance(s, u)
        self.assertEqual(rows[0]["speaker"], "我")
        for k, v in (("vad", "silero"), ("thr_dbfs", -44.1), ("floor_dbfs", -52.1), ("voiced_s", 1.3), ("dur_s", 1.8),
                     ("vad_mean", 0.91)):
            self.assertEqual(rows[0].get(k), v)
        pcm, t0, info = s.owner_q.get_nowait()
        self.assertEqual(info["l0_text"], "开始会映螺式。")
        self.assertEqual(st.of("scene_command"), [])                 # L0 行只认字面口令：近音的走主人声道核实那条路


class GeminiRetryTests(unittest.TestCase):
    """提词流式的长连接：连接被掐断先换新连接重试同一模型一次；池子里对面已关的空闲连接用之前就扔掉。"""

    @classmethod
    def setUpClass(cls):
        import http.server
        import threading
        os.environ.setdefault("GEMINI_API_KEY", "fake-key-for-unit-test")
        state = cls.state = {"n": 0, "drop": 0, "conns": set()}

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            timeout = 0.4                     # 空闲 0.4 秒就关掉连接（模拟对面 / 代理关了空闲长连接）

            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(n)
                state["n"] += 1
                state["conns"].add(id(self.connection))
                if state["drop"] > 0:
                    state["drop"] -= 1
                    self.close_connection = True       # 一个字不回就关：客户端看到 RemoteDisconnected
                    return
                body = b'data: {"candidates":[{"content":{"parts":[{"text":"\xe8\xb7\xb3\xe8\xbf\x87"}]},"finishReason":"STOP"}]}\n\n'
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        cls.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def gem(self):
        from core.gemini import Gemini
        cfg = mcfg(gemini={"endpoint": f"http://127.0.0.1:{self.port}/v1beta", "proxy": "", "retry_backoff_s": 0.05})
        g = Gemini(cfg)
        self.addCleanup(g._drop_pool)
        return g

    def test_drop_then_retry_ok(self):
        g = self.gem()
        self.state.update(n=0, drop=1)
        out = g.stream_text("m", "", "x", timeout=3)
        self.assertEqual(out["text"], "跳过")
        self.assertEqual(out["attempts"], 2)
        self.assertTrue(out["retried"])
        self.assertEqual((g.stats["conn_drop"], g.stats["retry_ok"]), (1, 1))

    def test_drop_twice_raises(self):
        from core.gemini import GeminiError
        g = self.gem()
        self.state.update(n=0, drop=5)
        with self.assertRaises(GeminiError) as cm:
            g.stream_text("m", "", "x", timeout=3)
        self.assertIn("重试后仍失败", str(cm.exception))
        self.assertEqual(self.state["n"], 2)                      # 只重试一次，剩下的交给 fallback 模型
        self.state["drop"] = 0

    def test_stale_pooled_conn_skipped(self):
        g = self.gem()
        self.state.update(n=0, drop=0)
        self.assertTrue(g.warm())
        self.assertEqual(len(g._pool), 1)
        time.sleep(0.8)                                           # 服务器 0.4 秒后关了这条空闲连接
        out = g.stream_text("m", "", "x", timeout=3)
        self.assertEqual(out["text"], "跳过")
        self.assertFalse(out["reused"])
        self.assertIsNone(out["retried"])                         # 用之前就发现是死的，没浪费一次请求
        self.assertEqual(g.stats["pool_stale"], 1)
        out2 = g.stream_text("m", "", "x", timeout=3)            # 刚还回去的连接还活着：复用
        self.assertTrue(out2["reused"])

    def test_is_conn_drop(self):
        import http.client
        import ssl
        from core.gemini import is_conn_drop
        self.assertTrue(is_conn_drop(http.client.RemoteDisconnected("Remote end closed connection without response")))
        self.assertTrue(is_conn_drop(ssl.SSLEOFError(8, "[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred")))
        self.assertTrue(is_conn_drop(ConnectionResetError(54, "reset")))
        self.assertFalse(is_conn_drop(TimeoutError("timed out")))


class ASRQueueTests(unittest.TestCase):
    """whisper 排队（真机：说完到出字 2.3～5.5 秒）：L0 插队到主人声道 / 按镜腿前面；第二台挂了交给主那台。"""

    def test_priolock_order(self):
        import threading
        from core.asr import PrioLock
        lk, order = PrioLock(), []
        lk.acquire(1)                                   # 一段长活正在转
        ths = []
        for name, prio in (("owner", 2), ("quick", 1), ("l0", 0), ("owner2", 2), ("l0b", 0)):
            def run(n=name, p=prio):
                lk.acquire(p)
                order.append(n)
                time.sleep(0.01)
                lk.release()
            th = threading.Thread(target=run)
            th.start()
            ths.append(th)
            time.sleep(0.03)
        self.assertEqual(lk.waiting(), 5)
        lk.release()
        for th in ths:
            th.join(2)
        self.assertEqual(order, ["l0", "l0b", "quick", "owner", "owner2"])

    def test_aux_falls_back_to_main(self):
        from core.asr import ASR
        cfg = mcfg(asr={"server_port": 1, "silence_peak_dbfs": -200})
        main, aux = ASR(cfg), ASR(cfg, port=2, name="aux")
        calls = []
        main.transcribe_pcm = lambda pcm, rate=16000, **kw: calls.append(kw) or {"segments": [{"text": "主那台"}]}
        aux.fallback = main
        aux.start_async = lambda: calls.append("restart")
        loud = au.pack_i16([3000, -3000] * 8000)
        out = aux.transcribe_pcm(loud, audio_ctx=768, prompt="p", priority=2)     # 第二台没起来（端口 2 上没人）
        self.assertEqual(out["via"], "fallback")
        self.assertEqual(out["segments"][0]["text"], "主那台")
        self.assertIn({"audio_ctx": 768, "prompt": "p", "priority": 2, "no_fallback": False}, calls)
        self.assertIn("restart", calls)

    def test_owner_ctx_auto(self):
        """主人声道窗 1024（≈20 秒）装得下就用，装不下（眼镜放声音期间攒的长段）用默认窗；走第二台、排在 L0 后面。"""
        seen = []

        class A:
            def transcribe_pcm(self, pcm, rate=16000, **kw):
                seen.append((round(au.seconds(pcm)), kw.get("audio_ctx"), kw.get("priority")))
                return {"segments": [], "dropped": []}
        cfg = mcfg()
        sc = SceneMode(cfg, None, MemStore(), NoticeDisplay(), None, None)
        sc.attach(asr_owner=A())
        s = Session("通用", "t", cfg)
        sc._owner_asr(s, au.silence(8.0), time.time())
        sc._owner_asr(s, au.silence(25.0), time.time())
        self.assertEqual(seen, [(8, 1024, 2), (25, None, 2)])


# ============================================================ 提速 + 拦编造

class NeedsAnswerTests(unittest.TestCase):
    """问句规则 core.sentinel.needs_answer。"""

    def test_examples(self):
        from core.sentinel import needs_answer
        self.assertTrue(needs_answer("他家主打港式打边炉,你点的哪锅?")[0])
        self.assertTrue(needs_answer("凑一桌还不浪费一锅新汤底。你身边有这类朋友不?")[0])
        self.assertTrue(needs_answer("把报价单发我一下")[0])
        self.assertFalse(needs_answer("那挺好，今天天气也不错哈。")[0])
        self.assertFalse(needs_answer("这表在哪个文件夹来着")[0])
        self.assertFalse(needs_answer("我帮您查询一下")[0])


class FactGuardTests(unittest.TestCase):
    """拦编造：模型真会编的几类例子（人均 150 / 人均两百 / 花胶鸡锅 / 老王李总）换成 X；算账得出的数、X 放行。"""

    def g(self, lines, known, heard=""):
        from core.factguard import Known, guard_lines
        return guard_lines(lines, Known(known), heard)

    def test_k_examples(self):
        heard = "人均大概多少?河边那家位置好找吗?"
        out, notes = self.g(["人均两百左右，就在河边足球场附近", "位置好找，地铁出来走几分钟就到"], heard, heard)
        self.assertEqual(out, ["人均X左右，就在河边足球场附近", "位置好找，地铁出来走几分钟就到"])
        self.assertEqual(notes[0]["kind"], "money")
        out, _ = self.g(["人均150，环境不错"], "人均大概多少", "人均大概多少")
        self.assertEqual(out, ["人均X，环境不错"])
        dialog = "今年我们一共签了十二个客户，其中八个是续约的。客单价比去年涨了百分之十五左右。预算方面大概还需要再融一千五百万。"
        out, _ = self.g(["人均150找李总买单"], dialog)               # 数字多的对话：150 = 15 × 10 凑得出，但这行没有算账字眼
        self.assertEqual(out, ["人均X找X买单"])
        self.assertEqual(self.g(["续约率三分之二", "新客只有4个"], dialog)[0], ["续约率三分之二", "新客只有4个"])
        heard = "他家主打港式打边炉,你点的哪锅?"
        out, notes = self.g(["推荐招牌花胶鸡锅或牛腩锅", "问问对方喜不喜欢港式口味"], heard, heard)
        self.assertNotIn("花胶鸡", "".join(out))
        self.assertEqual(out[1], "问问对方喜不喜欢港式口味")
        heard = "那你打算先喊哪个爱吃鲜的朋友去?"
        out, notes = self.g(["建议喊老王或李总", "他们上次也说想吃正宗打边炉"], heard, heard)
        self.assertNotIn("李总", "".join(out))
        self.assertNotIn("老王", "".join(out))
        self.assertEqual({n["token"] for n in notes if n["kind"] == "name"}, {"老王", "李总"})

    def test_allowed(self):
        ctx = "硬件八万一套，服务费每年两成\n这个价格你们能接受吗"
        for lines in (["服务费每年1.6万，占两成", "首年总投入超九万"], ["首年总共九万六，略高于预算", "先问服务费能否打折"],
                      ["服务费每年一万六", "先问清含哪些服务"]):
            self.assertEqual(self.g(lines, ctx, "这个价格你们能接受吗")[0], lines)
        ctx = "续约率比去年掉了四个点，主要是老客户搬走，明年新店开起来能拉回来两个点。"
        lines = ["续约率掉4个点，新店只补回2个点", "明年仍比去年低2个点"]
        self.assertEqual(self.g(lines, ctx)[0], lines)
        self.assertEqual(self.g(["每月多交88块2"], "房租从3200涨到4258.4")[0], ["每月多交88块2"])
        self.assertEqual(self.g(["我在这行做了X年", "上次去是X月份"], "你做这行多久了")[0], ["我在这行做了X年", "上次去是X月份"])
        self.assertEqual(self.g(["我点的是X锅", "具体哪锅我回头细说"], "你点的哪锅?", "你点的哪锅?")[0],
                         ["我点的是X锅", "具体哪锅我回头细说"])
        self.assertEqual(self.g(["一起去吃个饭吧", "十分合适，下次一起"], "下次约吗")[0], ["一起去吃个饭吧", "十分合适，下次一起"])
        self.assertEqual(self.g(["王总那边我去说"], "王总觉得价格高")[0], ["王总那边我去说"])
        self.assertEqual(self.g(["周三之前可以"], "周三之前能准备好吗")[0], ["周三之前可以"])

    def test_time_and_drop_line(self):
        out, notes = self.g(["周三之前给您答复", "明天下午三点碰一下"], "压测环境什么时候能准备好?")
        self.assertEqual(out, ["X之前给您答复", "X下午X点碰一下"])
        self.assertEqual([n["kind"] for n in notes], ["time", "time", "time"])
        out, _ = self.g(["人均两百"], "人均多少")            # 整行只剩「人均」：不要这行 → 换成提示
        self.assertEqual(out, ["报个大概价位"])
        out, _ = self.g(["人均两百", "位置在河边"], "人均多少")
        self.assertEqual(out, ["位置在河边"])

    def test_cn2num(self):
        from core.factguard import cn2num
        for s, v in (("一万六", 16000), ("三千五", 3500), ("两百五", 250), ("十二万", 120000), ("一千零五", 1005), ("十五", 15),
                     ("三点五", 3.5), ("一亿二千万", 1.2e8)):
            self.assertEqual(cn2num(s), v, s)

    def test_cheng_with_tail(self):
        """「一成五」= 15% 是一个数，不能拆成「一成」+「五」（会上镜成「一成X」）。"""
        from core.factguard import Known, guard_lines
        ctx = "对方：服务费一成五，行不行？"
        self.assertEqual(guard_lines(["一成五可以接受"], Known(ctx), heard=ctx)[0], ["一成五可以接受"])
        ctx = "对方：报价八万一套，每年服务费两成。你们能接受吗？"
        out, _ = guard_lines(["服务费能谈到一成五吗"], Known(ctx), heard=ctx)
        self.assertEqual(out, ["服务费能谈到X吗"])


class _FakeLLMServer:
    """本机假 OpenAI 兼容流式口（快模型客户端单测用）。"""

    def __init__(self):
        import http.server
        import json
        import threading
        st = self.state = {"bodies": [], "status": 200, "pieces": ["先问清", "服务费含哪些"], "first_s": 0.0, "auth": []}

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                st["bodies"].append(json.loads(self.rfile.read(n)))
                st["auth"].append(self.headers.get("Authorization"))
                if st["status"] != 200:
                    raw = b'{"error":{"message":"boom"}}'
                    self.send_response(st["status"])
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                time.sleep(st["first_s"])

                def w(b):
                    self.wfile.write(f"{len(b):x}\r\n".encode() + b + b"\r\n")
                    self.wfile.flush()
                for pc in st["pieces"]:
                    w(b"data: " + json.dumps({"choices": [{"delta": {"content": pc}}]}, ensure_ascii=False).encode() + b"\n\n")
                w(b'data: {"choices":[],"usage":{"prompt_tokens":700,"prompt_cache_hit_tokens":400,"completion_tokens":10}}\n\n')
                w(b"data: [DONE]\n\n")
                self.wfile.write(b"0\r\n\r\n")

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()


class FastLLMClientTests(unittest.TestCase):
    def setUp(self):
        self.fs = _FakeLLMServer()
        self.addCleanup(self.fs.close)

    def ds(self):
        from core.fastllm import FastLLM
        cfg = mcfg(fastllm={"base_url": f"http://127.0.0.1:{self.fs.port}", "model": "fast-model", "extra_body": {"thinking": {"type": "disabled"}},
                            "extra_body_think": {"thinking": {"type": "enabled"}}})
        return FastLLM(cfg, key="sk-unit-test")

    def test_stream_body_and_reuse(self):
        d = self.ds()
        got = []
        out = d.stream_text("fast-model", "系统", "输入", on_text=lambda p, f: got.append(f))
        self.assertEqual(out["text"], "先问清服务费含哪些")
        self.assertEqual(got, ["先问清", "先问清服务费含哪些"])
        b = self.fs.state["bodies"][0]
        self.assertEqual(b["thinking"], {"type": "disabled"})
        self.assertTrue(b["stream"] and b["stream_options"]["include_usage"])
        self.assertEqual([m["role"] for m in b["messages"]], ["system", "user"])
        self.assertEqual(self.fs.state["auth"][0], "Bearer sk-unit-test")
        self.assertEqual(out["usage"]["prompt_cache_hit_tokens"], 400)
        self.assertIsNotNone(out["first_ms"])
        out2 = d.stream_text("fast-model", "系统", "输入")
        self.assertTrue(out2["reused"])                          # 长连接复用

    def test_should_stop_and_error(self):
        from core.fastllm import FastLLMError
        from core.gemini import GeminiError
        d = self.ds()
        self.fs.state["pieces"] = ["跳过", "后面不该读"]
        out = d.stream_text("fast-model", "s", "t", should_stop=lambda f: f.startswith("跳过"))
        self.assertEqual((out["text"], out["stopped"]), ("跳过", True))
        self.fs.state["status"] = 500
        with self.assertRaises(FastLLMError) as cm:
            d.stream_text("fast-model", "s", "t")
        self.assertIsInstance(cm.exception, GeminiError)       # Prompter 照旧 except GeminiError 换 Gemini

    def test_cost(self):
        from core.fastllm import fast_cost
        cfg = mcfg(fastllm={"price_miss_per_m": 0.30, "price_hit_per_m": 0.006, "price_out_per_m": 1.20})
        want = (300 * 0.30 + 400 * 0.006 + 10 * 1.20) / 1e6
        u = {"prompt_tokens": 700, "prompt_cache_hit_tokens": 400, "completion_tokens": 10}
        self.assertAlmostEqual(fast_cost(u, cfg), want, places=7)
        u = {"prompt_tokens": 700, "prompt_tokens_details": {"cached_tokens": 400}, "completion_tokens": 10}     # 另一种缓存字段
        self.assertAlmostEqual(fast_cost(u, cfg), want, places=7)
        self.assertEqual(fast_cost(u, mcfg()), 0)               # 单价没填 = 不计花费


class RacePrompterTests(unittest.TestCase):
    """提词按问句 / 非问句分流、快模型主发 + Gemini 补发 / 兜底 / 双发、拦编造、抢跑确认 / 作废。"""

    class LLM:
        def __init__(self, pieces, first_s=0.02, fail=False, name="x"):
            self.pieces, self.first_s, self.fail, self.name, self.calls = pieces, first_s, fail, name, []

        def stream_text(self, model, system, text, on_text=None, should_stop=None, **kw):
            from core.gemini import GeminiError
            self.calls.append((model, system))
            t_sent = time.time()
            if self.fail:
                raise GeminiError(f"{self.name} 故意报错")
            end = time.time() + self.first_s
            while time.time() < end:
                if should_stop and should_stop(""):
                    return {"text": "", "usage": {}, "model": model, "ms": 1, "first_ms": None, "t_first": None,
                            "t_sent": t_sent, "stopped": True}
                time.sleep(0.01)
            full, t_first, stopped = "", None, False
            for p in self.pieces:
                full += p
                t_first = t_first or time.time()
                on_text(p, full)
                if should_stop(full):
                    stopped = True
                    break
                time.sleep(0.01)
            return {"text": full, "usage": {"promptTokenCount": 500, "candidatesTokenCount": 20, "prompt_tokens": 700,
                                            "completion_tokens": 10}, "model": model, "ms": 50,
                    "first_ms": int(self.first_s * 1000), "t_first": t_first, "t_sent": t_sent, "stopped": stopped}

        def cost(self, usage):
            return 0.0001

        def warm(self):
            pass

    def make(self, ds, gem, **pc):
        import threading
        from core.prompter import Prompter
        st, d = MemStore(), PrompterTests.Disp()
        conf = dict({"provider": "fastllm", "hedge_after_s": 0.15}, **pc)
        pr = Prompter(mcfg(prompter=conf), gem, d, st, price_fn=lambda u: 0.0004, fastllm=ds)
        q = FakeQuick()
        q.last_user_shown_t = 0.0
        pr.attach(quick=q)
        s = Session("通用", "t", mcfg())
        s.lock = threading.Lock()
        now = time.time()
        s.rows = [row(now - 6, "对方", "硬件八万一套，服务费每年两成"), row(now - 2, "对方", "这个价格你们能接受吗")]
        return pr, s, st, d

    def one(self, pr, s, text, early=None):
        r = dict(s.rows[-1], text=text, utt="u1")
        tm = {"t_speech_end": time.time() - 1.0, "t_cut": time.time() - 0.4, "t_asr_done": time.time() - 0.1}
        pr._one(pr.gen + 1, s, r, tm, early=early)
        return st_of(pr, "prompt")[-1]

    def test_route_and_ds_primary(self):
        ds, gem = self.LLM(["先问清服务费", "\n含哪些服务"]), self.LLM(["不该用到"])
        pr, s, st, d = self.make(ds, gem)
        rec = self.one(pr, s, "这个价格你们能接受吗")
        self.assertEqual((rec["result"], rec["provider"], rec["route"]), ("prompt", "fastllm", "q"))
        self.assertIn("像是在问主人", ds.calls[0][1])               # 问句版提示词
        self.assertEqual(gem.calls, [])
        self.assertEqual(d.sent[-1], "先问清服务费\n含哪些服务")
        rec = self.one(pr, s, "我们这边最多只能给到九五折，再低就亏了")
        self.assertEqual(rec["route"], "s")
        self.assertIn("不是在问主人", ds.calls[-1][1])              # 非问句版

    def test_hedge_when_ds_slow(self):
        ds, gem = self.LLM(["慢的那路"], first_s=0.6), self.LLM(["先问清服务费含哪些"], first_s=0.05)
        pr, s, st, d = self.make(ds, gem)
        rec = self.one(pr, s, "这个价格你们能接受吗")
        self.assertEqual((rec["provider"], rec["hedged"]), ("gemini", "slow"))
        self.assertEqual(d.sent[-1], "先问清服务费含哪些")
        self.assertEqual(gem.calls[0][1], pr.prompt_text("prompter.md"))    # Gemini 仍用原提示词
        self.assertEqual(len(rec["lanes"]), 2)

    def test_fallback_on_ds_error(self):
        ds, gem = self.LLM([], fail=True), self.LLM(["先问清服务费含哪些"])
        pr, s, st, d = self.make(ds, gem)
        rec = self.one(pr, s, "这个价格你们能接受吗")
        self.assertEqual((rec["result"], rec["provider"], rec["hedged"]), ("prompt", "gemini", "error"))
        self.assertTrue(rec["errors"])

    def test_ds_skip_no_hedge(self):
        ds, gem = self.LLM(["跳过"]), self.LLM(["不该用到"])
        pr, s, st, d = self.make(ds, gem)
        rec = self.one(pr, s, "那挺好，今天天气也不错哈")
        self.assertEqual((rec["result"], rec["provider"]), ("skip", "fastllm"))
        self.assertEqual(gem.calls, [])
        self.assertEqual(d.sent, [])

    def test_dual_backup_uses_gemini_when_ds_skips(self):
        ds, gem = self.LLM(["跳过"]), self.LLM(["留意九五折底线"], first_s=0.1)
        pr, s, st, d = self.make(ds, gem, gemini_backup="nonq")
        rec = self.one(pr, s, "我们这边最多只能给到九五折")
        self.assertEqual((rec["result"], rec["provider"]), ("prompt", "gemini"))
        self.assertEqual(d.sent[-1], "留意九五折底线")
        pr2, s2, st2, d2 = self.make(self.LLM(["跳过"]), self.LLM(["不该用到"]), gemini_backup="nonq")
        rec = self.one(pr2, s2, "这个价格你们能接受吗")                # 问句不双发
        self.assertEqual(pr2.gemini.calls, [])

    def test_gemini_provider_unchanged(self):
        gem = self.LLM(["先问清服务费含哪些"])
        pr, s, st, d = self.make(None, gem)                          # 没有快模型 → 只用 Gemini
        rec = self.one(pr, s, "这个价格你们能接受吗")
        self.assertEqual((rec["result"], rec["provider"]), ("prompt", "gemini"))

    def test_fact_guard_on_lens(self):
        ds = self.LLM(["人均150", "左右\n找李总", "买单"])
        pr, s, st, d = self.make(ds, self.LLM(["x"]))
        rec = self.one(pr, s, "人均大概多少？")
        self.assertEqual(rec["lines"], ["人均X左右", "找X买单"])
        self.assertTrue(all("150" not in x and "李总" not in x for x in d.sent), d.sent)
        self.assertEqual({g["token"] for g in rec["guard"] if g["kind"] != "drop_line"}, {"150", "李总"})
        self.assertIn("150", rec["raw"])

    def test_early_confirm_shows_after_confirm(self):
        import threading
        from core.prompter import EarlyHandle
        ds = self.LLM(["先问清服务费", "\n含哪些服务"])
        pr, s, st, d = self.make(ds, self.LLM(["x"]))
        h = EarlyHandle("这个价格你们能接受吗")
        r = dict(s.rows[-1], text="这个价格你们能接受吗", utt="u1")
        th = threading.Thread(target=pr._one, args=(5, s, r, {"t_speech_end": time.time() - 0.5}), kwargs={"early": h})
        th.start()
        time.sleep(0.3)
        self.assertEqual(d.sent, [])                                 # 截句确认前不上镜
        t_conf = time.time()
        pr.confirm_early(h, dict(r, utt="u9"), {"t_cut": t_conf})
        th.join(3)
        rec = st_of(pr, "prompt")[-1]
        self.assertEqual((rec["result"], rec["first_display_via"], rec["utt"]), ("prompt", "early", "u9"))
        self.assertEqual(d.sent[-1], "先问清服务费\n含哪些服务")
        self.assertGreaterEqual(rec["t"]["t_first_display_sent"], round(t_conf, 3) - 0.002)

    def test_early_cancel(self):
        from core.prompter import EarlyHandle
        pr, s, st, d = self.make(self.LLM(["先问清服务费含哪些"], first_s=0.2), self.LLM(["x"]))
        h = EarlyHandle("这个价格你们能接受吗")
        pr.cancel_early(h, "对方接着说了")
        rec = self.one(pr, s, "这个价格你们能接受吗", early=h)
        self.assertEqual(rec["result"], "early_cancel")
        self.assertEqual(d.sent, [])
        self.assertIsNone(pr.last_utt)                               # 作废的不算判过，截句后照常交


class EarlyScenePathTests(unittest.TestCase):
    """scene：停顿 0.3 秒抢跑整句转写 → 截句复用（不转第二遍）→ 像问句的抢跑提词在截句时确认；对方接着说 → 作废。"""

    class ASR:
        def __init__(self, text):
            self.text, self.n = text, 0

        def transcribe_pcm(self, pcm, rate=16000, **kw):
            self.n += 1
            return {"segments": [{"start": 0.3, "end": au.seconds(pcm) - 0.3, "text": self.text}], "dropped": [], "asr_ms": 600}

    class Pr:
        def __init__(self):
            from core.prompter import EarlyHandle
            self.EH, self.early, self.sub, self.conf, self.canc = EarlyHandle, [], [], [], []

        def submit_early(self, s, row, timing=None):
            from core.prompter import norm
            h = self.EH(norm(row["text"]))
            self.early.append((row, timing, h))
            return h

        def confirm_early(self, h, row, timing=None):
            self.conf.append((h, row, timing))
            h.confirmed.set()
            return True

        def cancel_early(self, h, reason=""):
            self.canc.append((h, reason))
            h.cancelled.set()
            return True

        def submit(self, s, row, timing=None):
            self.sub.append((row, timing))

        def warm(self):
            pass

    class Seg:
        def __init__(self, p):
            self.p, self.in_speech = p, True

        def pending(self):
            return self.p

        def pending_pcm(self):
            return au.silence(2.3)

    class Ring:
        def wall_at(self, pos):
            return 1000.0 + pos / 32000.0

    def make(self, text):
        cfg = mcfg()
        sc = SceneMode(cfg, None, MemStore(), NoticeDisplay(), self.ASR(text), None, prompter=self.Pr())
        sc.prompter_on = lambda s=None: True
        s = Session("通用", "t", cfg)
        sc.sess = s
        return sc, s

    def test_early_reuse_and_confirm(self):
        sc, s = self.make("这个价格你们能接受吗")
        p = {"start_pos": 0, "speech_end_pos": 64000, "end_pos": 73600, "voiced_s": 1.8, "silence_s": 0.3, "dur_s": 2.3}
        sc._early_step(s, self.Seg(p), self.Ring(), None)
        item = s.asr_q.get_nowait()
        self.assertEqual(item["kind"], "early")
        sc._early_step(s, self.Seg(dict(p, silence_s=0.4, end_pos=76800)), self.Ring(), None)   # 同一半句不重复抢跑
        self.assertTrue(s.asr_q.empty())
        sc._l0_early(s, item)
        self.assertEqual(sc.asr.n, 1)
        (erow, etim, h), = sc.prompter.early
        self.assertEqual(erow["text"], "这个价格你们能接受吗")
        self.assertIn("t_early", etim)
        u = {"pcm": au.silence(2.2), "start_pos": 0, "end_pos": 70400, "speech_end_pos": 64000, "dur_s": 2.2, "voiced_s": 1.8,
             "reason": "pause", "t_start": 1000.0, "t_speech_end": 1002.0, "t_cut": time.time(), "muted_s": 0.0}
        rows = sc._l0_utterance(s, u)
        self.assertEqual(sc.asr.n, 1)                                # 截句复用抢跑的转写，没转第二遍
        self.assertTrue(rows[0].get("asr_reused"))
        self.assertEqual(len(sc.prompter.conf), 1)
        self.assertEqual(sc.prompter.sub, [])
        self.assertEqual((s.stats["early_fired"], s.stats["early_reused"]), (1, 1))

    def test_resume_cancels_and_retranscribes(self):
        sc, s = self.make("这个价格你们能接受吗")
        p = {"start_pos": 0, "speech_end_pos": 64000, "end_pos": 73600, "voiced_s": 1.8, "silence_s": 0.3, "dur_s": 2.3}
        sc._early_step(s, self.Seg(p), self.Ring(), None)
        item = s.asr_q.get_nowait()
        sc._l0_early(s, item)
        h = sc.prompter.early[0][2]
        sc._early_step(s, self.Seg(dict(p, speech_end_pos=96000, silence_s=0.0, end_pos=96000)), self.Ring(), None)  # 又开口了
        self.assertTrue(h.cancelled.is_set())
        self.assertEqual(s.stats["early_cancelled"], 1)
        sc.asr.text = "这个价格你们能接受吗，还是要再谈谈"
        u = {"pcm": au.silence(3.2), "start_pos": 0, "end_pos": 102400, "speech_end_pos": 96000, "dur_s": 3.2, "voiced_s": 2.6,
             "reason": "pause", "t_start": 1000.0, "t_speech_end": 1003.0, "t_cut": time.time(), "muted_s": 0.0}
        sc._l0_utterance(s, u)
        self.assertEqual(sc.asr.n, 2)                                # 对不上：照常转写
        self.assertEqual(len(sc.prompter.sub), 1)
        self.assertEqual(sc.prompter.conf, [])

    def test_cancelled_before_asr_skips_whisper(self):
        sc, s = self.make("这个价格你们能接受吗")
        p = {"start_pos": 0, "speech_end_pos": 64000, "end_pos": 73600, "voiced_s": 1.8, "silence_s": 0.3, "dur_s": 2.3}
        sc._early_step(s, self.Seg(p), self.Ring(), None)
        item = s.asr_q.get_nowait()
        sc._early_step(s, self.Seg(dict(p, speech_end_pos=80000, silence_s=0.0)), self.Ring(), None)
        sc._l0_early(s, item)
        self.assertEqual(sc.asr.n, 0)
        self.assertEqual(s.stats["early_asr_skipped"], 1)

    def test_segmenter_pending_matches_cut(self):
        seg = au.Segmenter(pause_s=0.6, pre_roll_s=0.3, post_roll_s=0.2)
        tone = au.pack_i16([int(8000 * ((i // 20) % 2 * 2 - 1)) for i in range(16000 * 2)])
        pcm = au.silence(1.0) + tone + au.silence(0.4)
        seg.feed(pcm, 0)
        p = seg.pending()
        self.assertIsNotNone(p)
        self.assertGreaterEqual(p["silence_s"], 0.3)
        utts = seg.feed(au.silence(0.4), len(pcm))
        self.assertEqual(len(utts), 1)
        self.assertEqual((utts[0]["start_pos"], utts[0]["speech_end_pos"]), (p["start_pos"], p["speech_end_pos"]))


# ---------------------------------------------------------------- 跟读滚动提词（KTV）+ 读局
class KtvHelperTests(unittest.TestCase):
    def test_units_and_locate(self):
        from core.ktv import locate, units
        self.assertEqual(units("你好，AB"), 3.0)
        lines = ["我们一般两周交付", "急单可以压到十天"]          # 8 + 8
        self.assertEqual(locate(lines, 0), (0, 0))
        self.assertEqual(locate(lines, 3.2), (0, 3))
        self.assertEqual(locate(lines, 8.5, lag=1.0), (0, 8))    # 念完这行、还没多出 1 个字：不滚
        self.assertEqual(locate(lines, 9.2, lag=1.0), (1, 1))
        self.assertEqual(locate(lines, 99, lag=1.0), (1, 8))

    def test_strip_end_and_similar(self):
        from core.ktv import similar_lines, strip_end
        self.assertEqual(strip_end("以上就是我的想法【完】"), ("以上就是我的想法", True))
        self.assertEqual(strip_end("【完】"), ("", True))
        self.assertEqual(strip_end("还有一点"), ("还有一点", False))
        self.assertGreater(similar_lines(["我们两周能交付"], ["我们两周就能交付"]), 0.8)
        self.assertLess(similar_lines(["我们两周能交付"], ["价格可以再谈"]), 0.3)

    def test_align_pos_follows_paraphrase(self):
        from core.ktv import align_pos
        script = ["先看钱多久不用", "再定能扛多少亏", "然后再挑产品"]
        pos, sim = align_pos(script, "可以先看钱多久不用,然后再定能扛亏", est=10)
        self.assertIsNotNone(pos)
        self.assertTrue(11 <= pos <= 14, (pos, sim))           # 落在第二行「能扛…亏」附近
        pos2, _ = align_pos(script, "今天天气真不错我们去吃饭吧", est=10)
        self.assertIsNone(pos2)                                 # 改说别的：不修

    def test_round_freeze(self):
        from core.ktv import Round
        r = Round(1, ["开头第一行", "开头第二行"])
        self.assertTrue(r.set_lines(["换个开头"]))               # 开口前可整段换
        r.state = "speaking"
        r.freeze()
        self.assertFalse(r.set_lines(["再换一次"]))
        self.assertEqual(r.violations, 1)
        self.assertEqual(r.append(["续一行", ""]), 1)
        self.assertEqual(r.lines, ["换个开头", "续一行"])
        self.assertTrue(r.frozen_ok())
        r.lines[0] = "被偷偷改了"
        self.assertFalse(r.frozen_ok())

    def test_ver_ge(self):
        from core.ktv import ver_ge
        self.assertTrue(ver_ge("0.4.0", "0.4.0"))
        self.assertTrue(ver_ge("0.10.1", "0.4.0"))
        self.assertFalse(ver_ge("0.3.2", "0.4.0"))
        self.assertFalse(ver_ge(None, "0.4.0"))

    def test_display_slow_skipped_while_ktv(self):
        d = Display(FakePhone(zones=True), DEFAULTS)
        d.show_raw({"text": "a", "size": "21sp"}, "a", owner="ktv")
        self.assertEqual(d.show_slow("慢思考补充", owner=None).get("skipped"), "ktv")
        d.show_fast("快反", owner="q1")
        self.assertTrue(d.show_slow("补充", owner="q1") is not None)

    def test_probe_caps_roll(self):
        from core.phone import Phone, Resp
        import json as _json
        ph = Phone("http://x")
        body = _json.dumps({"routes": ['POST /text  body={"text"} 或 {"fast","slow"} 或 {"roll":{seq,lines,cur,done}}',
                                       "GET  /ear/since?pos=N"]}).encode()
        ph.request = lambda *a, **k: Resp(404, "application/json", {}, body)
        self.assertTrue(ph.probe_caps().get("text_roll"))
        ph2 = Phone("http://x")
        body2 = _json.dumps({"routes": ['POST /text  body={"text"} 或 {"fast","slow"}']}).encode()
        ph2.request = lambda *a, **k: Resp(404, "application/json", {}, body2)
        self.assertFalse(ph2.probe_caps().get("text_roll"))


class KtvFlowTests(unittest.TestCase):
    """KTV 控制器：开头上镜 → 主人开口（主人声道帧）冻结 → 按语速滚 → 续写只往后加 → 停 1.5 秒收住；roll / 老写法；读局。"""

    class DS:
        def __init__(self, conts=None, read=None, first_s=0.02):
            self.conts = list(conts or [])
            self.read = read or "像要问：交付周期\n策略：先报范围再留余地"
            self.first_s, self.calls = first_s, []

        def stream_text(self, model, system, text, on_text=None, should_stop=None, **kw):
            kind = "cont" if "「续写」" in system[:40] else ("read" if "「读局」" in system[:40] else "open")
            self.calls.append((kind, text))
            out = (self.conts.pop(0) if self.conts else "【完】") if kind == "cont" else (self.read if kind == "read" else "替身开头")
            t_sent = time.time()
            time.sleep(self.first_s)
            full, t_first = "", None
            for i in range(0, len(out), 5):
                full += out[i:i + 5]
                t_first = t_first or time.time()
                if on_text:
                    on_text(out[i:i + 5], full)
                if should_stop and should_stop(full):
                    break
            return {"text": full, "usage": {"prompt_tokens": 700, "completion_tokens": 12}, "model": model, "t_first": t_first,
                    "t_sent": t_sent}

        def cost(self, u):
            return 0.0002

        def warm(self):
            pass

    class Ring:
        def __init__(self):
            self.buf = bytearray()
            self.t0 = time.time()

        @property
        def total(self):
            return len(self.buf)

        def slice_total(self, a, b):
            return bytes(self.buf[max(0, a):max(0, b)])

        def wall_at(self, pos):
            return self.t0 + pos / 32000.0

        def add(self, secs, voiced):
            tone = au.pack_i16([int(3000 * ((i // 20) % 2 * 2 - 1)) for i in range(1600)])   # 约 -21 dBFS
            for _ in range(int(round(secs * 10))):
                self.buf += tone if voiced else au.silence(0.1)

    class Tap:
        def __init__(self, ring):
            self.rings = {"audio": ring}

        def fresh(self, which):
            return True

    class Disp:
        def __init__(self, phone):
            self.phone, self.sent = phone, []

        def show_raw(self, payload, text="", owner=None, wait_ms=None):
            self.sent.append((payload, wait_ms))
            return {"ok": True, "glass_reply": {"content_w": 448}}

    class Ph:
        def __init__(self, roll=False):
            self.caps = {"text_roll": roll}
            self.glass_ver = "0.4.0" if roll else "0.3.2"

    def make(self, roll=False, conts=None, ktv=None):
        import threading
        from core.ktv import Ktv
        from core.prompter import Prompter
        cfg = mcfg(ktv=dict(ktv or {}))
        st = MemStore()
        ph = self.Ph(roll)
        d = self.Disp(ph)
        ds = self.DS(conts)
        pr = Prompter(cfg, None, d, st, price_fn=lambda u: 0.0, fastllm=ds)
        q = FakeQuick()
        q.last_user_shown_t = 0.0
        pr.attach(quick=q)
        k = Ktv(cfg, d, st, pr, phone=ph)
        pr.attach(ktv=k)
        s = Session("通用", "t", cfg)
        s.lock = threading.Lock()
        now = time.time()
        s.rows = [row(now - 3, "对方", "你们交付周期一般多久")]
        ring = self.Ring()
        k.sess, k.tap = s, self.Tap(ring)
        return k, s, ring, d, st, ds, pr

    def step(self, k, s, ring, secs, voiced):
        """主人声道放 secs 秒（有声 / 静音），每 0.1 秒 tick 一次（时钟用声音的墙钟）。"""
        for _ in range(int(round(secs * 10))):
            ring.add(0.1, voiced)
            k.tick(s, ring.wall_at(ring.total))
            k.out.idle(1.0)

    def wait_cont(self, k):
        t0 = time.time()
        while time.time() - t0 < 3 and k.round is not None and k.round.cont_busy:
            time.sleep(0.01)
        k.out.idle(1.0)

    def test_legacy_flow_freeze_scroll_cont_end(self):
        k, s, ring, d, st, ds, pr = self.make(conts=["第二步看合同\n第三步签字", "最后约个时间【完】"])
        ring.add(1.0, False)
        k.tick(s, ring.wall_at(ring.total))
        info = k.offer(s, 1, ["我们一般两周交付", "急单可以压到十天"], True, row=s.rows[-1],
                       timing={"t_speech_end": time.time() - 0.4})
        self.assertEqual(info["action"], "new")
        k.out.idle(1.0)
        first = d.sent[-1][0]
        self.assertEqual(first, {"text": "我们一般两周交付\n急单可以压到十天", "size": "21sp"})
        self.assertIsNotNone(k.round.t_first_shown)
        self.step(k, s, ring, 0.5, False)
        self.step(k, s, ring, 0.6, True)                 # 主人开口
        r = k.round
        self.assertEqual(r.state, "speaking")
        self.assertEqual(r.frozen[:2], ["我们一般两周交付", "急单可以压到十天"])
        self.assertEqual(k.offer(s, 2, ["换成别的开头"], True)["action"], "queued")    # 主人念着：新开头排队，不打乱
        self.wait_cont(k)
        self.assertGreater(len(r.lines), 2)               # 剩下不到 1.5 行 → 续写追加
        self.assertEqual(r.lines[:2], ["我们一般两周交付", "急单可以压到十天"])
        for _ in range(4):
            self.step(k, s, ring, 1.0, True)
            self.wait_cont(k)
        self.assertGreaterEqual(r.cur, 1)                 # 念完第一行，滚走了
        texts = [p["text"].split("\n") for p, _w in d.sent if "text" in p]
        self.assertFalse(any(t[0] == "我们一般两周交付" for t in texts[-1:]))
        self.assertTrue(r.done_mark)
        script = r.lines
        for t in texts:                                   # 每一帧都是同一份稿子的一个窗口（只追加、不改）
            j = script.index(t[0])
            self.assertEqual(script[j:j + len(t)], t)
        self.step(k, s, ring, 1.8, False)                 # 停 1.5 秒 → 收住
        self.assertEqual(r.state, "ended")
        self.assertEqual(r.end_reason, "pause")
        rec = st.of("ktv")[-1]
        self.assertEqual(rec["freeze_violations"], 0)
        self.assertTrue(rec["conts"] and rec["conts"][0].get("first_ms") is not None)
        self.assertTrue(all("第二步" not in t for t in rec["lines"][:2]))
        self.assertGreaterEqual(rec["speech_end_to_first_ms"], 300)
        self.assertIsNotNone(k.round)
        k.tick(s, ring.wall_at(ring.total))               # 排队的新开头在收住后上
        self.assertEqual(k.round.lines, ["换成别的开头"])

    def test_roll_payload_seq_done_and_nowait(self):
        k, s, ring, d, st, ds, pr = self.make(roll=True, conts=["接着补一句理由"])
        ring.add(0.5, False)
        k.tick(s, ring.wall_at(ring.total))
        k.offer(s, 1, ["我们一般两周交付", "急单可以压到十天"], True, row=s.rows[-1], timing={"t_speech_end": time.time()})
        k.out.idle(1.0)
        self.step(k, s, ring, 2.0, True)
        self.wait_cont(k)
        self.step(k, s, ring, 1.5, True)
        rolls = [(p["roll"], w) for p, w in d.sent if "roll" in p and p["roll"]]
        self.assertTrue(rolls)
        seqs = [x["seq"] for x, _ in rolls]
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual(rolls[0][0]["done"], -1)          # 主人开口前
        self.assertEqual(rolls[0][0]["max_lines"], 4)
        self.assertEqual(rolls[0][0]["size_sp"], 21)
        dones = [x["done"] for x, _ in rolls if x["cur"] == 0 and x["done"] >= 0]
        self.assertEqual(dones, sorted(dones))
        self.assertTrue(any(w == 0 for _x, w in rolls))     # 只改 done 的帧不等眼镜回执
        base = rolls[-1][0]["lines"]
        for x, _ in rolls:
            self.assertEqual(base[:len(x["lines"])], x["lines"])

    def test_refresh_before_speaking(self):
        k, s, ring, d, st, ds, pr = self.make()
        ring.add(0.5, False)
        t_end = time.time()
        k.offer(s, 1, ["我们一般两周交付"], True, row=s.rows[-1], timing={"t_speech_end": t_end})
        k.out.idle(1.0)
        self.assertEqual(k.offer(s, 2, ["我们一般两周就能交付"], True, timing={"t_speech_end": t_end})["action"], "keep")
        self.assertEqual(k.offer(s, 3, ["价格还能再谈谈"], False, timing={"t_speech_end": t_end})["action"], "wait_final")
        self.assertEqual(k.offer(s, 3, ["价格还能再谈谈"], True, timing={"t_speech_end": t_end})["action"], "refresh")
        k.out.idle(1.0)
        self.assertEqual(d.sent[-1][0]["text"], "价格还能再谈谈")
        self.assertEqual(k.offer(s, 2, ["旧的"], True)["action"], "stale")
        self.assertEqual(k.offer(s, 4, ["对方又问了新的"], True, timing={"t_speech_end": t_end + 3})["action"], "new")

    def test_other_voice_ends_round(self):
        k, s, ring, d, st, ds, pr = self.make(conts=["补一句"])
        ring.add(0.5, False)
        k.offer(s, 1, ["我们一般两周交付"], True, row=s.rows[-1], timing={"t_speech_end": time.time()})
        k.out.idle(1.0)
        self.step(k, s, ring, 1.0, True)
        self.wait_cont(k)
        k.on_other_voice(ring.wall_at(ring.total))
        self.step(k, s, ring, 0.1, False)
        self.assertEqual(k.round.end_reason, "other")

    def test_tamper_blocked_and_user_fast(self):
        k, s, ring, d, st, ds, pr = self.make(conts=["补一句"])
        ring.add(0.5, False)
        k.offer(s, 1, ["我们一般两周交付"], True, row=s.rows[-1], timing={"t_speech_end": time.time()})
        k.out.idle(1.0)
        self.step(k, s, ring, 0.6, True)
        self.wait_cont(k)
        n = len(d.sent)
        k.round.lines[0] = "偷改"
        k._render(time.time(), force=True)
        k.out.idle(1.0)
        self.assertEqual(len(d.sent), n)                    # 冻结的行被改：不推
        self.assertGreaterEqual(k.round.violations, 1)
        k.round.lines[0] = k.round.frozen[0]
        pr.quick.last_user_shown_t = time.time()            # 主人按镜腿的快反刚上镜
        k._render(time.time(), force=True)
        self.assertEqual(k.round.end_reason, "user_fast")

    def test_live_read_note(self):
        k, s, ring, d, st, ds, pr = self.make()
        rw = row(time.time() - 1, "对方", "我们最近在考虑换供应商，你们那边")
        k.on_partial(s, rw, {"start_pos": 100, "t_start": time.time() - 2, "t_cov": time.time() - 0.2})
        t0 = time.time()
        while time.time() - t0 < 3 and not st.of("ktv_read"):
            time.sleep(0.02)
        k.out.idle(1.0)
        rec = st.of("ktv_read")[-1]
        self.assertEqual(rec["action"], "shown")
        self.assertEqual(d.sent[-1][0]["text"], "◇像要问：交付周期\n◇策略：先报范围再留余地")
        self.assertIsNotNone(rec.get("lag_from_start_ms"))
        k.on_partial(s, dict(rw, text=rw["text"] + "交"), {"start_pos": 100})      # 新增不到 8 个字：不调
        self.assertEqual(sum(1 for x in ds.calls if x[0] == "read"), 1)
        k.offer(s, 1, ["我们一般两周交付"], True, row=s.rows[-1], timing={"t_speech_end": time.time()})
        k.out.idle(1.0)
        self.assertEqual(d.sent[-1][0]["text"], "◇策略：先报范围再留余地\n我们一般两周交付")   # 答案出来：读局留 1 行
        ring.add(0.5, False)
        self.step(k, s, ring, 0.6, True)
        self.assertEqual(d.sent[-1][0]["text"], "我们一般两周交付")            # 主人开口：读局清掉

    def test_prompter_offers_to_ktv(self):
        """提词开着 KTV：开头不走快反区，交给 Ktv（按 cols 折行），记录里带 ktv 动作。"""
        k, s, ring, d, st, ds, pr = self.make()
        k.tick(s, time.time())
        rec = pr._one(1, s, s.rows[-1], {"t_speech_end": time.time() - 0.3})
        self.assertEqual(rec["result"], "prompt")
        self.assertEqual(rec["ktv"]["action"], "new")
        self.assertEqual(k.round.lines, ["替身开头"])
        self.assertTrue(any(p.get("text") == "替身开头" for p, _w in d.sent))


class KtvScenePathTests(unittest.TestCase):
    """scene（KTV）：对方还在说 → 渐进转写（低优先级）→ 像问句就预写开头（pre）、给读局；对方停 0.3 秒 → 预写的开头确认上镜，
    抢跑直接复用渐进转写（不转第二遍）、同一句不再调模型；截句复用、不再提交。"""

    class Pr(EarlyScenePathTests.Pr):
        def submit_early(self, s, row, timing=None, pre=False):
            from core.prompter import norm
            h = self.EH(norm(row["text"]), pre=pre)
            self.early.append((row, timing, h))
            return h

        def confirm_early(self, h, row, timing=None):
            done = h.confirmed.is_set()
            self.conf.append((h, row, timing))
            h.confirmed.set()
            return True if not done else True

    class K:
        def __init__(self):
            self.partials, self.others, self.voice = [], [], []

        def enabled(self):
            return True

        def on_partial(self, s, row, info):
            self.partials.append((row, info))

        def on_other_utt(self, row):
            self.others.append(row)

        def on_other_voice(self, t):
            self.voice.append(t)

    class Seg(EarlyScenePathTests.Seg):
        flog = ()

    def make(self, text):
        cfg = mcfg()
        asr = EarlyScenePathTests.ASR(text)
        sc = SceneMode(cfg, None, MemStore(), NoticeDisplay(), asr, None, prompter=self.Pr())
        sc.ktv = self.K()
        sc.prompter_on = lambda s=None: True
        s = Session("通用", "t", cfg)
        sc.sess = s
        return sc, s

    def test_partial_pre_confirm_and_reuse(self):
        sc, s = self.make("这个价格你们能接受吗")
        p = {"start_pos": 0, "speech_end_pos": 64000, "end_pos": 64000, "voiced_s": 1.8, "silence_s": 0.0, "dur_s": 2.0}
        R = EarlyScenePathTests.Ring()
        sc._partial_step(s, self.Seg(p), R, None)
        item = s.partial_q.get_nowait()
        sc._partial_step(s, self.Seg(p), R, None)               # 在转：不重复
        self.assertTrue(s.partial_q.empty())
        sc._partial_one(s, item)
        self.assertEqual(sc.asr.n, 1)
        self.assertEqual(len(sc.ktv.partials), 1)                # 给了读局
        (prow, ptim, h), = sc.prompter.early
        self.assertTrue(h.pre)                                   # 像问句：预写开头（等停顿才上镜）
        self.assertEqual(sc.prompter.conf, [])
        p2 = dict(p, silence_s=0.3, end_pos=73600)
        sc._early_step(s, self.Seg(p2), R, None)                 # 对方停 0.3 秒
        self.assertEqual(len(sc.prompter.conf), 1)               # 预写的开头确认上镜
        self.assertIn("t_speech_end", sc.prompter.conf[0][2])
        eitem = s.asr_q.get_nowait()
        hh = sc._l0_early(s, eitem)
        self.assertEqual(sc.asr.n, 1)                            # 抢跑复用渐进转写，不转第二遍
        self.assertIs(hh, h)                                     # 同一句：不再调模型
        self.assertEqual(len(sc.prompter.early), 1)
        self.assertEqual(s.stats["early_from_partial"], 1)
        u = {"pcm": au.silence(2.2), "start_pos": 0, "end_pos": 70400, "speech_end_pos": 64000, "dur_s": 2.2, "voiced_s": 1.8,
             "reason": "pause", "t_start": 1000.0, "t_speech_end": 1002.0, "t_cut": time.time(), "muted_s": 0.0}
        sc._l0_utterance(s, u)
        self.assertEqual(sc.asr.n, 1)
        self.assertEqual(sc.prompter.sub, [])                    # 截句：确认，不再提交
        self.assertIsNone(s.partial)

    def test_partial_not_due_and_new_utterance_cancels_pre(self):
        sc, s = self.make("你们交付周期一般多久")
        R = EarlyScenePathTests.Ring()
        p = {"start_pos": 0, "speech_end_pos": 32000, "end_pos": 32000, "voiced_s": 0.5, "silence_s": 0.0, "dur_s": 1.0}
        sc._partial_step(s, self.Seg(p), R, None)
        self.assertTrue(s.partial_q.empty())                     # 人声不到 0.8 秒：不转
        p = dict(p, voiced_s=1.0)
        sc._partial_step(s, self.Seg(p), R, None)
        sc._partial_one(s, s.partial_q.get_nowait())
        (_r, _t, h), = sc.prompter.early
        sc._partial_step(s, self.Seg(dict(p, start_pos=96000, speech_end_pos=140000, end_pos=140000)), R, None)
        self.assertTrue(h.cancelled.is_set())                    # 对方开始新的一句：没上镜的预写作废

    def test_other_voice_step(self):
        sc, s = self.make("x")

        class OR:
            total = 10 ** 7

            def slice_total(self, a, b):
                return au.silence(0.1)

        class T:
            rings = {"audio": OR()}

        sc.tap = T()
        seg = self.Seg({})
        seg.flog = [(i * 3200, True) for i in range(8)]
        sc._other_voice_step(s, seg, EarlyScenePathTests.Ring(), (10 ** 6, 10 ** 6))
        self.assertEqual(len(sc.ktv.voice), 1)                   # 全场有人声、主人声道没声 0.6 秒 → 对方开口


if __name__ == "__main__":
    unittest.main(verbosity=1)
