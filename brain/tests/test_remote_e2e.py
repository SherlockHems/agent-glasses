#!/usr/bin/env python3
"""远程端到端（mock，不花钱、不碰真手机）：起假手机（数据线口 8793 + 「Tailscale」口 8794，要口令）+ 起 run.py。

  python3 brain/tests/test_remote_e2e.py

走一遍：
1. 分级放行：「Tailscale」口没口令 / 口令错 → 403；/remote 只给数据线口
2. 大脑启动走数据线，取 /remote 把口令缓存到临时目录（0600）
3. 拔数据线 → 自动切 Tailscale（带口令、Opus 压缩、/events 长轮询）→ 量 30 秒空闲流量，折算每小时
4. 走 Tailscale 时短按：快反照常（龙头经 Opus 拉到的声音能转写出来）
5. 拍照撞车：系统抢拍 → 取消 UP + SPRITE 广播 → 等系统拍完 → 取消等待 → 补拍；decisions 记 photo_collided
6. 眼镜端心跳停 → 手机重拉 GlassEar → 念「眼镜端刚才掉线，已经重连」；60 秒内再掉不重复拉
7. 插回数据线 → 自动切回，不压缩；再短按快反照常
whisper：真跑，自己在 8788 起、跑完关掉（不碰常驻大脑的 8796 / 8795；test_scene_e2e 用 8797）。
端口开跑前已被占就直接退出：复用别人的 whisper-server，收尾时会把它一起关掉。
"""
import datetime as _dt
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
BRAIN = os.path.dirname(HERE)
USB_PORT, REMOTE_PORT, ASR_PORT = 8793, 8794, 8788
USB = f"http://127.0.0.1:{USB_PORT}"
REM = f"http://127.0.0.1:{REMOTE_PORT}"
TOKEN = "e2eTok" + "x7Kp9QwZr4Mn2Vb8Hc5Jd3Fg"
OPEN = urllib.request.build_opener(urllib.request.ProxyHandler({}))
RESULTS = []
# 每个请求的 TCP + WireGuard 开销估算：握手 3 + 请求 1 + 确认 2 + 挥手 4 ≈ 10 个小包，每包 IPv4+TCP 52 + WireGuard 32 + 外层 UDP/IPv4 28 = 112 字节；
# 正文按 1300 字节一包，每包再加 112 字节
PKT_OVH, PKTS_PER_REQ, MSS = 112, 10, 1300


def http(base, method, path, token=None, timeout=10):
    req = urllib.request.Request(base + path, data=b"" if method == "POST" else None, method=method,
                                 headers={"X-Glass-Token": token} if token else {})
    try:
        with OPEN.open(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {}


def check(cond, msg):
    RESULTS.append((bool(cond), msg))
    print(("  ✓ " if cond else "  ✗ ") + msg, flush=True)
    return bool(cond)


def wait_for(fn, timeout, step=0.3):
    end = time.time() + timeout
    while time.time() < end:
        try:
            v = fn()
            if v:
                return v
        except Exception:  # noqa: BLE001
            pass
        time.sleep(step)
    return None


def jl(path):
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return [json.loads(x) for x in f if x.strip()]


def kill_own_whisper():
    try:
        out = subprocess.run(["pgrep", "-f", f"whisper-server.*--port {ASR_PORT}"], capture_output=True, text=True).stdout
    except OSError:
        return
    for pid in out.split():
        try:
            os.kill(int(pid), signal.SIGTERM)
            print(f"  （兜底关掉自己起的 whisper-server pid {pid}）")
        except (ProcessLookupError, ValueError):
            pass


def traffic(reset=False):
    st, o = http(REM, "GET", "/_mock/traffic" + ("?reset=1" if reset else ""))
    return o.get("traffic", {})


def per_hour(t, secs):
    """→ (HTTP 字节/小时, 加 TCP+WireGuard 估算后/小时, 请求数/小时)。"""
    http_b = t.get("rx", 0) + t.get("tx", 0)
    pk = 0
    for n, rx, tx in t.get("paths", {}).values():
        pk += n * PKTS_PER_REQ + (rx + tx) // MSS
    k = 3600 / secs
    return http_b * k, (http_b + pk * PKT_OVH) * k, t.get("req", 0) * k


def port_busy(port):
    import socket
    with socket.socket() as so:
        so.settimeout(0.5)
        return so.connect_ex(("127.0.0.1", port)) == 0


def main():
    if port_busy(ASR_PORT):          # 别人（常驻大脑）的 whisper-server：不复用、不关
        print(f"端口 {ASR_PORT} 已被占，不跑（本测试跑完会按端口关 whisper-server）")
        return 2
    tmp = tempfile.mkdtemp(prefix="brain-remote-e2e-")
    logs = os.path.join(tmp, "logs")
    day = os.path.join(logs, _dt.date.today().isoformat())
    state = os.path.join(tmp, "state", "phone_remote.json")
    mock_log = open(os.path.join(tmp, "mock.log"), "w")
    mock = subprocess.Popen([sys.executable, os.path.join(HERE, "mock_phone.py"), "--port", str(USB_PORT),
                             "--remote-port", str(REMOTE_PORT), "--token", TOKEN, "--fake-gemini", "--photo-delay", "0.4"],
                            stdout=mock_log, stderr=subprocess.STDOUT, start_new_session=True)
    brain = None
    try:
        if not wait_for(lambda: http(USB, "GET", "/status")[1].get("app") == "mock_phone", 15):
            raise SystemExit(f"mock 起不来（端口 {USB_PORT}/{REMOTE_PORT} 被占？）")

        print("\n== 1. 分级放行 ==")
        st, o = http(REM, "GET", "/status")
        check(st == 403 and o.get("code") == "NO_TOKEN", f"Tailscale 口不带口令 → {st} {o.get('code')}")
        st, o = http(REM, "GET", "/status", token="wrong")
        check(st == 403 and o.get("code") == "BAD_TOKEN", f"口令错 → {st} {o.get('code')}")
        st, o = http(REM, "GET", "/status?lite=1", token=TOKEN)
        check(st == 200 and o.get("lite"), f"口令对 → {st}，/status?lite=1 精简版")
        st, o = http(REM, "GET", "/remote", token=TOKEN)
        check(st == 403 and o.get("code") == "LOOPBACK_ONLY", f"/remote 走 Tailscale → {st} {o.get('code')}")
        st, o = http(USB, "GET", "/remote")
        check(st == 200 and o.get("token") == TOKEN and o.get("port") == REMOTE_PORT, f"/remote 走数据线 → 口令 + 端口 {o.get('port')}")

        print("\n== 2. 启动走数据线、缓存口令 ==")
        cfg = os.path.join(tmp, "config.toml")
        with open(cfg, "w", encoding="utf-8") as f:
            f.write(f'''
[phone]
url = "{USB}"
link_check_s = 10
state_file = "{state}"
remote_events_wait_ms = 10000
[asr]
server_port = {ASR_PORT}
aux_server_port = 0
[gemini]
endpoint = "{REM}/v1beta"
proxy = ""
[fastllm]
base_url = "{REM}"
model = "fast-model"
extra_body = {{thinking = {{type = "disabled"}}}}
extra_body_think = {{thinking = {{type = "enabled"}}}}
[fast]
photo_timeout_ms = 7000
[slow]
codex = "{os.path.join(HERE, 'fake_codex.py')}"
timeout_s = 30
[glasswatch]
check_s = 5
stale_s = 6
retry_s = 60
[store]
logs_dir = "{logs}"
save_audio = false
''')
        env = dict(os.environ, GEMINI_API_KEY="fake-key-for-mock", FASTLLM_API_KEY="fake-ds-key-for-mock",
                   FAKE_CODEX_LOG=os.path.join(tmp, "codex.jsonl"),
                   FAKE_CODEX_DELAY="0.5", FAKE_CODEX_INTERVAL="600")
        blog = os.path.join(tmp, "brain.out")
        brain = subprocess.Popen([sys.executable, os.path.join(BRAIN, "run.py"), "--config", cfg],
                                 stdout=open(blog, "w"), stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=env,
                                 start_new_session=True)

        def btxt():
            return open(blog, encoding="utf-8").read()
        if not wait_for(lambda: "READY" in btxt(), 90):
            print(btxt()[-3000:])
            raise SystemExit("brain 没就绪")
        check("（未定） → 数据线" in btxt(), "启动走数据线")
        c = json.load(open(state)) if os.path.exists(state) else {}
        check(c.get("token") == TOKEN and c.get("port") == REMOTE_PORT, f"口令已缓存到 {state}")
        check(os.path.exists(state) and stat.S_IMODE(os.stat(state).st_mode) == 0o600, "缓存文件权限 0600")
        check(TOKEN not in btxt(), "大脑日志里没有完整口令")
        time.sleep(3)

        print("\n== 3. 拔数据线 → Tailscale ==")
        http(REM, "POST", "/_mock/usb?up=0")
        t_unplug = time.time()
        ok = wait_for(lambda: "数据线 → Tailscale" in btxt(), 25)
        check(ok, f"切到 Tailscale（{time.time() - t_unplug:.1f} 秒）")
        lk = [d for d in jl(os.path.join(day, "decisions.jsonl")) if d.get("type") == "link"]
        check(lk and lk[-1]["to"] == "remote" and lk[-1]["compress"] == "opus", f"decisions 记切换：{lk[-1] if lk else None}")
        time.sleep(4)
        traffic(reset=True)
        t0 = time.time()
        time.sleep(30)
        tr = traffic()
        secs = time.time() - t0
        r = tr.get("remote", {})
        audio = {p: v for p, v in r.get("paths", {}).items() if p in ("/ear/since", "/audio/since")}
        a_http, a_est, a_req = per_hour({"rx": sum(v[1] for v in audio.values()), "tx": sum(v[2] for v in audio.values()),
                                         "req": sum(v[0] for v in audio.values()), "paths": audio}, secs)
        all_http, all_est, all_req = per_hour(r, secs)
        print(f"    空闲 {secs:.0f} 秒 Tailscale 口：" + "；".join(f"{p} {v[0]} 次 收{v[1]}/发{v[2]} 字节"
                                                         for p, v in sorted(r.get("paths", {}).items())))
        print(f"    两路音频：HTTP {a_http / 1e6:.1f} MB/小时，加 TCP+WireGuard 估算 {a_est / 1e6:.1f} MB/小时（{a_req:.0f} 次/小时）")
        print(f"    全部：HTTP {all_http / 1e6:.1f} MB/小时，加 TCP+WireGuard 估算 {all_est / 1e6:.1f} MB/小时（{all_req:.0f} 次/小时）")
        check(a_est < 40e6, f"两路音频 ≤ 40MB/小时（估 {a_est / 1e6:.1f}）")
        check(all_est < 40e6, f"连同事件 / 心跳检查 / 选路探测一起也 ≤ 40MB/小时（估 {all_est / 1e6:.1f}）")
        ev = r.get("paths", {}).get("/events", [0, 0, 0])
        check(ev[0] <= secs / 10 + 3, f"/events 长轮询：{secs:.0f} 秒 {ev[0]} 次（不是每 0.15 秒一次）")
        check(USB_PORT not in [None] and "/status" not in tr.get("usb", {}).get("paths", {}), "数据线口这段时间没流量（真拔了）")
        json.dump({"secs": secs, "traffic": tr, "audio_mb_h_http": a_http / 1e6, "audio_mb_h_est": a_est / 1e6,
                   "all_mb_h_http": all_http / 1e6, "all_mb_h_est": all_est / 1e6},
                  open(os.path.join(tmp, "traffic.json"), "w"), ensure_ascii=False, indent=1)

        print("\n== 4. 走 Tailscale 短按快反 ==")
        n0 = len([d for d in jl(os.path.join(day, "decisions.jsonl")) if d.get("type") == "fast"])
        http(REM, "POST", "/_mock/press?ms=200")
        rec = wait_for(lambda: [d for d in jl(os.path.join(day, "decisions.jsonl")) if d.get("type") == "fast"][n0:], 60)
        rec = rec[0] if rec else {}
        check(rec.get("phone") == REM, f"快反走的是 Tailscale 口：{rec.get('phone')}")
        check(rec.get("audio_source") == "tap(/ear/since)", f"取音来源 {rec.get('audio_source')}")
        txt = "".join(s.get("text", "") for s in rec.get("transcript") or [])
        check(len(txt) >= 10, f"Opus 拉来的声音转写得出来：{txt[:60]}")
        check(rec.get("photo_bytes"), f"照片 {rec.get('photo_bytes')} 字节")

        print("\n== 5. 拍照撞车 ==")
        http(REM, "POST", "/_mock/photo?collide=1")
        n0 = len([d for d in jl(os.path.join(day, "decisions.jsonl")) if d.get("type") == "fast"])
        t_p = time.time()
        http(REM, "POST", "/_mock/press?ms=200")
        col = wait_for(lambda: [d for d in jl(os.path.join(day, "decisions.jsonl")) if d.get("type") == "photo_collided"], 40)
        col = col[0] if col else {}
        check(col.get("collided") and col.get("retake") == "ok", f"判撞车并补拍成功：{ {k: col.get(k) for k in ('signal', 'first', 'system_done', 'cancel', 'retake', 'ms')} }")
        check(col.get("system_done") == "sdklog" and col.get("cancel") == "ok", "等到 sdklog「isNullOrEmpty」再取消等待、补拍")
        check(col.get("ms", 99999) < 9000, f"撞车那次从发出拍照到拿到照片 {col.get('ms')} ms（不补拍就要等满 15 秒超时）")
        rec = wait_for(lambda: [d for d in jl(os.path.join(day, "decisions.jsonl")) if d.get("type") == "fast"][n0:], 40)
        rec = rec[0] if rec else {}
        check(rec.get("photo_bytes") and not rec.get("errors"), f"这次快反带上了补拍的照片（{time.time() - t_p:.1f} 秒内完成）")
        check("FLAG_CANCELED" in btxt(), "取消 UP 被认出来、没当成短按")

        print("\n== 6. 眼镜端掉线自动拉起 ==")
        says0 = len(http(REM, "GET", "/_mock/display")[1].get("says", []))
        http(REM, "POST", "/_mock/glass?hb=dead")
        n_rl = len([d for d in jl(os.path.join(day, "decisions.jsonl")) if d.get("type") == "glass_relaunch"])
        check(n_rl == 0, f"心跳正常时没乱拉（之前 {n_rl} 条重拉记录）")
        rl = wait_for(lambda: [d for d in jl(os.path.join(day, "decisions.jsonl")) if d.get("type") == "glass_relaunch"][n_rl:], 30)
        rl = rl[0] if rl else {}
        time.sleep(1)
        check(rl.get("ok") and rl.get("via") == "/ear/relaunch" and rl.get("audio_ok") is True,
              f"心跳停了 → 重拉成功、录音也回来了：{ {k: rl.get(k) for k in ('hb_age_ms', 'code', 'how_used', 'audio_note', 'ms', 'spoken')} }")
        says = http(REM, "GET", "/_mock/display")[1].get("says", [])[says0:]
        check(any(s.get("text") == "眼镜端刚才掉线，已经重连" for s in says), f"念了提示：{[s.get('text') for s in says]}")
        http(REM, "POST", "/_mock/glass?hb=dead")
        time.sleep(15)
        n = len([d for d in jl(os.path.join(day, "decisions.jsonl")) if d.get("type") == "glass_relaunch"])
        g = http(REM, "POST", "/_mock/glass")[1]
        check(n == 1 and g.get("relaunches") == 1, f"60 秒内再掉不重复拉（重拉 {g.get('relaunches')} 次，记录 {n} 条）")
        http(REM, "POST", "/_mock/glass?hb=alive")

        print("\n== 7. 插回数据线 → 切回 ==")
        http(REM, "POST", "/_mock/usb?up=1")
        ok = wait_for(lambda: "Tailscale → 数据线" in btxt(), 25)
        check(ok, "切回数据线")
        lk = [d for d in jl(os.path.join(day, "decisions.jsonl")) if d.get("type") == "link"]
        check(lk and lk[-1]["to"] == "usb" and lk[-1]["compress"] is None, "数据线不压缩")
        time.sleep(2.5)
        n0 = len([d for d in jl(os.path.join(day, "decisions.jsonl")) if d.get("type") == "fast"])
        http(USB, "POST", "/_mock/press?ms=200")
        rec = wait_for(lambda: [d for d in jl(os.path.join(day, "decisions.jsonl")) if d.get("type") == "fast"][n0:], 60)
        rec = rec[0] if rec else {}
        txt = "".join(s.get("text", "") for s in rec.get("transcript") or [])
        check(rec.get("phone") == USB and rec.get("audio_source") == "tap(/ear/since)" and txt,
              f"切回后快反照常（{rec.get('phone')}，{rec.get('audio_source')}，{txt[:30]}）")
        err = [ln for ln in btxt().splitlines() if "Traceback" in ln]
        check(not err, "大脑日志没有 Traceback")
    finally:
        if brain is not None and brain.poll() is None:
            brain.send_signal(signal.SIGINT)
            try:
                brain.wait(20)
            except subprocess.TimeoutExpired:
                brain.kill()
        os.killpg(mock.pid, signal.SIGTERM)
        kill_own_whisper()
        print(f"\n  临时目录：{tmp}")
    bad = [m for ok, m in RESULTS if not ok]
    print("\n全部通过" if not bad else f"\n有失败（{len(bad)} 项）")
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
