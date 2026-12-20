#!/usr/bin/env python3
"""接线测试（不花钱）：对着 mock 手机跑「有内容的快反 + 朗读 + 慢思考更正」整条线，新接口 / 降级各一遍。
快模型和 codex 用替身（固定输出），whisper 真跑。

  python3 brain/tests/test_mock_plumbing.py
"""
import os
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request
import json

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

from core import audio as au  # noqa: E402
from core.asr import ASR  # noqa: E402
from core.config import load_config  # noqa: E402
from core.display import Display  # noqa: E402
from core.phone import Phone, Unsupported  # noqa: E402
from core.pipeline import QuickReaction  # noqa: E402
from core.scene import SceneMode  # noqa: E402
from core.slow import SlowThinker  # noqa: E402
from core.store import Store  # noqa: E402
from core.tap import AudioTap  # noqa: E402

PORT = 8791
URL = f"http://127.0.0.1:{PORT}"
OPEN = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def mock_display():
    with OPEN.open(URL + "/_mock/display", timeout=5) as r:
        return json.loads(r.read())


class FakeGemini:
    def generate_json(self, model, system, text, **kw):
        # 验转写进了上下文：默认音频每轮都有摊主那句，60 秒窗口一定听得到；whisper 偶尔出繁体，先繁转简
        from core.sentinel import t2s
        body = t2s(text.split("【最近 60 秒现场转写】", 1)[-1])
        assert "【最近 60 秒现场转写】" in text and any(w in body for w in ("小肠", "冷冻", "冷凍", "斤一包")), \
            "上下文里应有转写：" + text
        return {"obj": {"why": "替身", "show": ["和牛小肠47.5元一斤", "冷冻，两斤一包，这一行超过十六个字要被截断"], "say": "小肠最贵"},
                "raw": "{}", "usage": {"promptTokenCount": 1000, "candidatesTokenCount": 40}, "model": "fake", "ms": 1}


class FakeSlow(SlowThinker):
    def run_codex(self, prompt, photo_path=None):
        assert "快反刚才的输出" in prompt
        return {"directive": "替身指挥单", "correction": "更正：是牛百叶最便宜", "notes": ""}, {"ms": 5, "timeout": False, "rc": 0, "cmd": "fake"}


def wait_mock(proc):
    for _ in range(40):
        if proc.poll() is not None:
            raise SystemExit(f"mock 起不来（端口 {PORT} 被占？）")
        try:
            with OPEN.open(URL + "/status", timeout=2) as r:
                if json.loads(r.read()).get("app") == "mock_phone":
                    return
        except Exception:
            pass
        time.sleep(0.25)
    raise SystemExit("mock 没响应")


def check(cond, msg):
    print(("  ✓ " if cond else "  ✗ ") + msg)
    return bool(cond)


def run(legacy):
    print(f"\n== {'降级（新接口 404）' if legacy else '新接口全开'} ==")
    mock = subprocess.Popen([sys.executable, os.path.join(HERE, "mock_phone.py"), "--port", str(PORT), "--photo-delay", "0.2"]
                            + (["--legacy"] if legacy else []), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            start_new_session=True)
    ok = True
    tmp = tempfile.mkdtemp(prefix="brain-plumb-")
    try:
        wait_mock(mock)
        cfg = load_config()
        cfg["asr"]["engine"] = "cli"     # 不起常驻 server，免得和正在跑的 brain 抢端口
        phone = Phone(URL)
        caps = phone.probe_caps()
        ok &= check(all(caps.get(k) is (not legacy) for k in ("/ear/since", "/audio/since", "/ear/say", "/ear/play", "text_zones")),
                    f"能力探测 {caps}")
        if legacy:
            for fn in (lambda: phone.since("ear", 0), lambda: phone.say("x"), lambda: phone.play(b"RIFF")):
                try:
                    fn()
                    ok &= check(False, "新接口应抛 Unsupported")
                except Unsupported:
                    pass
            ok &= check(True, "since / say / play 都抛 Unsupported")
        else:
            d, nxt, _ = phone.since("ear", 0)
            ok &= check(len(d) > 100 * 32000 and nxt > 0, f"/ear/since 首拉 {len(d) / 32000:.0f} 秒，X-Next-Pos={nxt}")
            time.sleep(0.5)
            d2, nxt2, _ = phone.since("ear", nxt)
            ok &= check(0 < len(d2) < 2 * 32000 and nxt2 > nxt, f"/ear/since 增量 {len(d2)} 字节")
            ok &= check(phone.play(au.pcm_to_wav(au.silence(0.1))).get("ok"), "/ear/play 通")
        store = Store(tmp, save_audio=False)
        disp = Display(phone, cfg)
        tap = None
        if not legacy:
            tap = AudioTap(phone, cfg)
            tap.start()
            time.sleep(1.5)
        slow = FakeSlow(cfg, store, disp, on_directive=lambda dd: None)
        q = QuickReaction(cfg, phone, store, disp, ASR(cfg), FakeGemini(), tap, None, lambda: "待命")
        rec = q.run({"kind": "test"})
        ok &= check(rec and rec["fast_output"]["show"][1].endswith("…"), f"镜片行截断：{rec['fast_output']['show']}")
        src = rec.get("audio_source")
        ok &= check(src == ("/ear/last" if legacy else "tap(/ear/since)"), f"取音来源 {src}")
        ok &= check(any(s.get("speaker") == "我" for s in rec["transcript"]) and any(s.get("speaker") == "对方" for s in rec["transcript"]),
                    "转写里同时有「我」和「对方」")
        m = mock_display()
        ok &= check(m["fast"].startswith("和牛小肠"), f"镜片快反区：{m['fast']!r}")
        if legacy:
            ok &= check(rec["say_result"].get("skipped"), f"降级不出声：{rec['say_result']}")
            ok &= check(m["says"] == [], "mock 没收到朗读")
        else:
            ok &= check([s["text"] for s in m["says"]] == ["小肠最贵"], f"眼镜朗读：{m['says']}")
        slow._handle({"id": rec["id"], "context": rec["fast_input"]["context"], "fast": rec["fast_output"], "photo_abs": None})
        m = mock_display()
        want = "更正：是牛百叶最便宜"
        ok &= check((m["slow"] == want) if not legacy else m["fast"].endswith("\n" + want), f"更正上镜：{m['shown']!r}")
        ok &= check(store.latest_directive(30)["directive"] == "替身指挥单", "指挥单落盘可读回")
        if tap:
            tap.stop()
    finally:
        os.killpg(mock.pid, signal.SIGTERM)
        mock.wait(5)
    return ok


def run_l0(legacy):
    """冒烟：场景模式 L0 持续转写跑两块（5 秒一块），看 transcript.jsonl 有没有字。"""
    print(f"\n== 场景模式 L0 冒烟（{'降级 /ear/last' if legacy else '龙头 /ear/since'}）==")
    mock = subprocess.Popen([sys.executable, os.path.join(HERE, "mock_phone.py"), "--port", str(PORT), "--start-at", "60"]
                            + (["--legacy"] if legacy else []), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            start_new_session=True)
    tmp = tempfile.mkdtemp(prefix="brain-l0-")
    try:
        wait_mock(mock)
        cfg = load_config()
        cfg["asr"]["engine"] = "cli"
        cfg["scene"].update(l0_enabled=True, chunk_s=5)
        phone = Phone(URL)
        phone.probe_caps()
        tap = None if legacy else AudioTap(phone, cfg)
        if tap:
            tap.start()
            time.sleep(1.5)
        store = Store(tmp, save_audio=False)
        sc = SceneMode(cfg, phone, store, Display(phone, cfg), ASR(cfg), tap)
        sc.start("test")
        time.sleep(17)
        sc.stop("test")
        if tap:
            tap.stop()
        p = os.path.join(store.day_dir(), "transcript.jsonl")
        rows = [json.loads(x) for x in open(p, encoding="utf-8")] if os.path.exists(p) else []
        for r in rows[:6]:
            print(f"    [{r['speaker']}] {r['text']}  ({r['src']})")
        return check(len(rows) >= 2, f"transcript.jsonl 写了 {len(rows)} 句")
    finally:
        os.killpg(mock.pid, signal.SIGTERM)
        mock.wait(5)


if __name__ == "__main__":
    res = [run(False), run(True), run_l0(False), run_l0(True)]
    print("\n全部通过" if all(res) else "\n有失败")
    sys.exit(0 if all(res) else 1)
