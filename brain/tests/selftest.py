#!/usr/bin/env python3
"""端到端自测：起 mock 手机（8790）+ 起 brain/run.py 指向它，模拟镜腿，真调 whisper / Gemini / codex。

  python3 brain/tests/selftest.py               # A 新接口全开（含一次真 codex）+ B 新接口 404 降级
  python3 brain/tests/selftest.py --only A|B
  python3 brain/tests/selftest.py --no-slow     # 不调 codex（省时间）

存档写在 brain/logs/_selftest/，不混进正式存档。花费：Gemini 每次约 0.1 美分；codex 走订阅额度。
"""
import argparse
import datetime as _dt
import json
import os
import signal
import subprocess
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
BRAIN = os.path.dirname(HERE)
PORT = 8790
MOCK = f"http://127.0.0.1:{PORT}"
LOGS = os.path.join(BRAIN, "logs", "_selftest")
OPEN = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http(method, path, timeout=10):
    req = urllib.request.Request(MOCK + path, method=method, data=b"" if method == "POST" else None)
    with OPEN.open(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def decisions():
    p = os.path.join(LOGS, _dt.date.today().isoformat(), "decisions.jsonl")
    if not os.path.exists(p):
        return []
    with open(p, encoding="utf-8") as f:
        return [json.loads(x) for x in f if x.strip()]


def wait_for(pred, timeout, step=0.3):
    t0 = time.time()
    while time.time() - t0 < timeout:
        v = pred()
        if v:
            return v
        time.sleep(step)
    return None


def start(cmd, logname):
    f = open(os.path.join(LOGS, logname), "w")
    return subprocess.Popen(cmd, stdout=f, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True), f.name


def stop(p):
    if p and p.poll() is None:
        os.killpg(p.pid, signal.SIGTERM)
        try:
            p.wait(15)
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL)


def show_fast(rec):
    t = rec.get("timings_ms", {})
    fo = rec.get("fast_output") or {}
    print(f"  触发 {rec['id']}  音频来源 {rec.get('audio_source')}（{rec.get('audio_s')} 秒） 主人声道 {rec.get('owner_source')}"
          f"  转写引擎 {rec.get('asr_engine')} 增益 {rec.get('asr_gain')}x")
    print(f"  耗时 ms：拍照 {t.get('photo')}  取音 {t.get('audio_fetch')}  转写 {t.get('asr')}  （并行，汇合 {t.get('gather')}）"
          f"  快模型 {t.get('fast_llm')}  上镜 {t.get('display')}  朗读 {t.get('say', '-')}  → 开始到上镜 {t.get('press_to_display')}  总 {t.get('total')}")
    print(f"  转写 {len(rec.get('transcript') or [])} 段（删幻听 {len(rec.get('dropped') or [])} 段）：")
    for s in (rec.get("transcript") or [])[:30]:
        print(f"    [{s['start']:5.1f}s {s.get('speaker')}] {s['text']}")
    print(f"  快模型 {fo.get('model')}  token {json.dumps(fo.get('usage', {}))}  ≈${fo.get('cost_usd')}")
    print(f"  镜片：{fo.get('show')}  念：{fo.get('say')!r}")
    print(f"  理由：{fo.get('why')}")
    if rec.get("say_result"):
        print(f"  朗读结果：{rec['say_result']}")
    if rec.get("errors"):
        print(f"  错误：{rec['errors']}")


def phase(name, legacy, slow):
    print(f"\n========== {name}：{'新接口 404（降级）' if legacy else '新接口全开'}，慢思考 {'开' if slow else '关'} ==========")
    mock_cmd = [sys.executable, os.path.join(HERE, "mock_phone.py"), "--port", str(PORT)] + (["--legacy"] if legacy else [])
    mock, mock_log = start(mock_cmd, f"mock_{name}.log")
    brain = None
    ok = True
    try:
        if not wait_for(lambda: mock.poll() is None and _alive(), 10):
            print(f"  mock 没起来（端口 {PORT} 被占？看 {mock_log}）")
            return False
        # whisper-server 用 8797，不复用常驻大脑的 8796（自己起的自己关）
        brain_cmd = [sys.executable, os.path.join(BRAIN, "run.py"), "--phone", MOCK, "--logs-dir", LOGS, "--asr-port", "8797"]
        if not slow:
            brain_cmd.append("--no-slow")
        brain, brain_log = start(brain_cmd, f"brain_{name}.log")
        if not wait_for(lambda: "READY" in open(brain_log, encoding="utf-8").read(), 60):
            print(f"  brain 没就绪，看 {brain_log}")
            return False
        with open(brain_log, encoding="utf-8") as f:
            for ln in f:
                if "能力" in ln:
                    print("  " + ln.strip())
        time.sleep(2.5)   # 龙头先拉一轮

        # 1) 长按两次：场景模式开 / 关
        for want in ("场景模式开", "场景模式关"):
            http("POST", "/_mock/press?ms=1500")
            got = wait_for(lambda: http("GET", "/_mock/display")["fast"] == want and want, 6)
            print(f"  长按 1.5 秒 → 镜片「{http('GET', '/_mock/display')['fast']}」 {'✓' if got else '✗ 期望 ' + want}")
            ok &= bool(got)
            time.sleep(0.5)

        # 2) 一次介于短长之间（900ms）不该触发
        n0 = len([d for d in decisions() if d.get("type") == "fast"])
        http("POST", "/_mock/press?ms=900")
        time.sleep(1.5)
        n1 = len([d for d in decisions() if d.get("type") == "fast"])
        print(f"  按 900ms → {'不触发 ✓' if n1 == n0 else '误触发 ✗'}")
        ok &= n1 == n0

        # 3) 短按 → 快反
        seen = {d["id"] for d in decisions() if d.get("type") == "fast"}
        t_press = time.time()
        http("POST", "/_mock/press?ms=250")
        rec = wait_for(lambda: next((d for d in decisions() if d.get("type") == "fast" and d["id"] not in seen), None), 60)
        if not rec:
            print("  短按后 60 秒没有快反记录 ✗")
            return False
        print(f"  短按 → 快反记录落盘，墙钟 {time.time() - t_press:.1f} 秒（含镜腿 250ms + 轮询）")
        show_fast(rec)
        disp = http("GET", "/_mock/display")
        last = disp["history"][-1]["payload"] if disp["history"] else None
        print(f"  mock 镜片现在：{disp['shown']!r}  最后一次 /text 请求体：{json.dumps(last, ensure_ascii=False)}")
        print(f"  mock 念过：{[s['text'] for s in disp['says']]}")
        if legacy:
            good = rec.get("audio_source") == "/ear/last" and last is not None and "text" in last and "fast" not in last
            print(f"  降级检查：取音走 /ear/last、上镜用 {{text}} → {'✓' if good else '✗'}")
            ok &= good
        else:
            good = (rec.get("audio_source") or "").startswith("tap") and last is not None and "fast" in last
            print(f"  新接口检查：取音走龙头 /ear/since、上镜用 {{fast,slow}} → {'✓' if good else '✗'}")
            ok &= good
        ok &= bool(rec.get("fast_output"))

        # 4) 慢思考
        if slow:
            print("  等慢思考（codex，最多 190 秒）…")
            t0 = time.time()
            srec = wait_for(lambda: next((d for d in decisions() if d.get("type") == "slow" and d["id"] == rec["id"]), None), 195, 1)
            if not srec:
                print("  慢思考 195 秒内没结果 ✗")
                ok = False
            else:
                r = srec.get("result") or {}
                print(f"  慢思考 {srec.get('slow_ms')} ms（等了 {time.time() - t0:.0f} 秒） 超时={srec.get('timeout')} rc={srec.get('rc')}")
                print(f"  指挥单：{r.get('directive')}")
                print(f"  更正：{r.get('correction')!r}  上镜：{srec.get('shown')}  {srec.get('display')}")
                print(f"  备注：{(r.get('notes') or '')[:300]}")
                if srec.get("error"):
                    print(f"  错误：{srec['error']}  {(srec.get('stderr_tail') or '')[-400:]}")
                ok &= bool(srec.get("result"))
                disp = http("GET", "/_mock/display")
                print(f"  mock 镜片现在：{disp['shown']!r}")
        return ok
    finally:
        stop(brain)
        stop(mock)


def _alive():
    try:
        return http("GET", "/status", 2).get("app") == "mock_phone"   # 确认是自己的 mock，不是别人占着端口
    except Exception:
        return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", choices=["A", "B"])
    ap.add_argument("--no-slow", action="store_true")
    ap.add_argument("--slow-legacy", action="store_true", help="降级那轮也跑慢思考")
    a = ap.parse_args()
    os.makedirs(LOGS, exist_ok=True)
    res = {}
    if a.only in (None, "A"):
        res["A 新接口"] = phase("A", legacy=False, slow=not a.no_slow)
    if a.only in (None, "B"):
        res["B 降级"] = phase("B", legacy=True, slow=a.slow_legacy and not a.no_slow)
    print("\n========== 结果 ==========")
    for k, v in res.items():
        print(f"  {k}：{'通过' if v else '失败'}")
    print(f"  存档：{LOGS}")
    sys.exit(0 if all(res.values()) else 1)


if __name__ == "__main__":
    main()
