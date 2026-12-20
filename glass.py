#!/usr/bin/env python3
"""Mac 端控制脚本：通过 adb forward 访问手机上 GlassPhone App 的 127.0.0.1:8765。

只用标准库。所有对 127.0.0.1 的请求都绕开系统 http 代理。

常用：
  python3 glass.py setup --install          # 检查设备 + 装手机 APK + adb forward（先在 phone-app/ 里 ./gradlew assembleDebug）
  python3 glass.py setup --apk 路径/xx.apk   # 同上，自己指定 APK；都不给就先找构建产物，再找 dist/ 里版本最大的
  python3 glass.py setup --pair 192.168.1.5:37123 123456 --connect 192.168.1.5:41234
  python3 glass.py status
  python3 glass.py text "你好 Rokid" [--mode patch|patch1|full|reopen]
  python3 glass.py view layout.json
  python3 glass.py photo
  python3 glass.py events --follow
  python3 glass.py audio start | stop | save 5
  python3 glass.py speak "这句话从哪里出声"
  python3 glass.py battery --watch 60 --minutes 30 --audio
  python3 glass.py reconnect [--view layout.json] [--ai block]
  python3 glass.py autoreconnect on|off [--probe-ms 10000]

app 模式（眼镜端小程序 GlassEar，包名 dev.agentglasses.ear，CUSTOM_APP 会话）：
  python3 glass.py mode app                 # 切到 app 模式：没装就经 Hi Rokid 装进眼镜并拉起
  python3 glass.py ear status               # 通道通没通、眼镜 SDK_INT / 麦权限 / 各收音源探测结果、录音流丢包速率
  python3 glass.py ear start --source MIC   # 眼镜端按指定收音源录音回传
  python3 glass.py ear save 20 --play       # 存最近 20 秒眼镜端录音
  python3 glass.py ear stop
  python3 glass.py ear ping                 # 通道矩阵：哪个下行名 / 上行名真通
  python3 glass.py events -f --type glass_key   # 镜腿 / 触控事件
  python3 glass.py mode view                # 切回 CUSTOM_VIEW（不用小程序，只能显示）

出声、增益、两区显示、按位置拉音频：
  python3 glass.py text --fast "快反两行" --slow "更正：慢思考一行"   # 只给一个就只改那一区
  python3 glass.py ear say "你好，我是眼镜"       # 眼镜本机 TTS 朗读（--usage assistant / --volume N / --wait-done）
  python3 glass.py ear play 文件.wav|.mp3|.pcm    # 手机分块下发，眼镜拼好播放（--codec adpcm 压 4 倍 / --chunk 8192 / --wait-done）
  python3 glass.py ear tail 10                   # 用 /ear/since 拉接下来 10 秒全场声道存 wav（--back 5 往前多要 5 秒）
  python3 glass.py audio tail 10                 # 同上，主人声道（/audio/since）
  python3 glass.py ear gain 8 | ear gain --agc on [--agc-target -20]   # 眼镜录音软件增益 / 自动增益
  python3 glass.py ear selftest "测试一句话"      # 朗读 + 同时用眼镜 MIC 录 + 本机 whisper 转写，判眼镜扬声器真出声没
  python3 glass.py ear hud off | ear hush | ear tts

转头检测 / 系统提示音（只读诊断）：
  python3 glass.py ear head [--watch 60]          # 心跳 dev.head：转头 seq / 上次多久前多少度 / 近 60 秒几次 / 静止多久
  python3 glass.py ear sensors                   # 眼镜上全部传感器 + 当前转头调试值
  python3 glass.py ear sysinfo [--json '{"grep":"sound|tts","what":["settings","volumes","packages","receivers","props"]}']
  python3 glass.py ear audio_evts                # 眼镜上最近出现过的播放器（usage / 音量流 / 是否我们自己放的）
  python3 glass.py ear cfg --json '{"head_deg":30,"head_win_ms":1500}'      # 调转头阈值
  python3 glass.py ear cfg --json '{"prompt_mute":false}'                   # 关掉系统提示音静音
"""
import argparse
import datetime as _dt
import glob
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import wave
import array
import math
import shutil

ROOT = os.path.dirname(os.path.abspath(__file__))
ADB = (os.environ.get("ADB") or shutil.which("adb")
       or next((p for p in ("/opt/homebrew/bin/adb", os.path.expanduser("~/Library/Android/sdk/platform-tools/adb"))
                if os.path.exists(p)), "adb"))
PORT = 8765
DEFAULT_URL = os.environ.get("GLASS_URL", f"http://127.0.0.1:{PORT}")
BUILD_APK = os.path.join(ROOT, "phone-app", "app", "build", "outputs", "apk", "debug", "app-debug.apk")
DIST_DIR = os.path.join(ROOT, "dist")     # 可选：自己归档 APK 的目录，文件名带版本号，如 GlassPhone-0.7.8.apk
EAR_SOURCES = ["UNPROCESSED", "MIC", "CAMCORDER", "VOICE_RECOGNITION", "VOICE_COMMUNICATION", "DEFAULT", "VOICE_PERFORMANCE",
               "ROKID_RAW", "ROKID_BF", "ROKID_DEFAULT", "ROKID"]
PHOTO_DIR = os.path.join(ROOT, "photos")
AUDIO_DIR = os.path.join(ROOT, "audio")
PKG = "dev.agentglasses.phone"

# 不走任何代理：就算设了 http_proxy，127.0.0.1 也必须直连
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class ApiError(Exception):
    pass


def _url(base, path, params=None):
    u = base.rstrip("/") + path
    if params:
        params = {k: v for k, v in params.items() if v is not None}
        if params:
            u += "?" + urllib.parse.urlencode(params)
    return u


def http(base, method, path, params=None, body=None, timeout=15, content_type=None):
    """返回 (status, content_type, headers, bytes)。连不上抛 ApiError。"""
    data = None
    headers = {}
    if body is not None and content_type:
        data = body
        headers["Content-Type"] = content_type
    elif body is not None:
        if isinstance(body, (dict, list)):
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            data = body.encode("utf-8")
        else:
            data = body
        headers["Content-Type"] = "application/json; charset=utf-8"
    elif method == "POST":
        data = b""
    req = urllib.request.Request(_url(base, path, params), data=data, method=method, headers=headers)
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            return r.status, r.headers.get("Content-Type", ""), r.headers, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Content-Type", ""), e.headers, e.read()
    except (urllib.error.URLError, ConnectionError, TimeoutError, OSError) as e:
        raise ApiError(
            f"连不上 {base}{path}：{getattr(e, 'reason', e)}\n"
            f"  → 先跑 `python3 glass.py setup`（做 adb forward），并确认手机上 GlassPhone 已授权、服务在跑（通知栏有常驻通知）"
        )


def http_json(base, method, path, params=None, body=None, timeout=15):
    st, ct, _h, raw = http(base, method, path, params, body, timeout)
    try:
        obj = json.loads(raw.decode("utf-8")) if raw else {}
    except ValueError:
        raise ApiError(f"HTTP {st} 返回的不是 JSON（{ct}）：{raw[:200]!r}")
    return st, obj


def pj(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def run(cmd, check=False, timeout=120):
    print("$ " + " ".join(cmd))
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        print(f"找不到命令 {cmd[0]}（adb 路径可用环境变量 ADB 覆盖）")
        return 127, ""
    except subprocess.TimeoutExpired:
        print(f"命令超时 {timeout}s")
        return 124, ""
    out = (p.stdout or "") + (p.stderr or "")
    if out.strip():
        print(out.rstrip())
    if check and p.returncode != 0:
        raise ApiError(f"命令失败（退出码 {p.returncode}）")
    return p.returncode, out


def _ok_mark(o):
    return "成功" if o.get("ok") else "失败"


# ---------------------------------------------------------------- 子命令

def _find_apk(given=None):
    """手机 APK：指定的 → 构建产物 → dist/ 里版本最大的（眼镜端 GlassEar 的包不算）。找不到返回 None。"""
    if given:
        return given if os.path.exists(given) else None
    if os.path.exists(BUILD_APK):
        return BUILD_APK
    found = []
    for p in glob.glob(os.path.join(DIST_DIR, "*.apk")):
        name = os.path.basename(p)
        m = re.search(r"\d+(?:\.\d+)+", name)
        if m and not re.search(r"glass-?ear|ear-", name, re.I):
            found.append((tuple(int(x) for x in m.group().split(".")), p))
    return max(found)[1] if found else None


def cmd_setup(a):
    if not shutil.which(ADB):
        print(f"找不到 adb（{ADB}）：装 Android platform-tools，或用环境变量 ADB 指定路径")
        return 2
    if a.pair:
        hostport, code = a.pair
        rc, out = run([ADB, "pair", hostport, code], timeout=60)
        if rc != 0 or "Successfully" not in out:
            print("配对没成功：检查手机『无线调试 → 使用配对码配对设备』页面上的 IP:端口 和 6 位码（这个端口和连接端口不是同一个），Mac 与手机要在同一 Wi-Fi")
            return 1
    if a.connect:
        rc, out = run([ADB, "connect", a.connect], timeout=30)
        if rc != 0 or ("connected to" not in out and "already connected" not in out):
            print("无线连接没成功：用『无线调试』主页面上的 IP 地址和端口（不是配对端口）；先 --pair 配对过一次")
            return 1

    rc, out = run([ADB, "devices", "-l"])
    devs = []
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[0] != "*":
            devs.append((parts[0], parts[1], " ".join(parts[2:])))
    ready = [d for d in devs if d[1] == "device"]
    for s, st, info in devs:
        if st == "unauthorized":
            print(f"设备 {s} 未授权：手机上弹出『允许 USB 调试吗』要点允许（勾『一律允许』）")
        elif st == "offline":
            print(f"设备 {s} offline：拔插数据线 / 关开 USB 调试 / adb kill-server 后重试")
    serial = a.serial
    if not serial:
        if not ready:
            print("没有可用设备。USB：用 USB-C 对 USB-C 数据线，手机开『开发者选项 → USB 调试』；"
                  "无线：python3 glass.py setup --pair IP:配对端口 配对码 --connect IP:连接端口")
            return 1
        if len(ready) > 1:
            print("连着多台设备，用 --serial 指定：" + ", ".join(d[0] for d in ready))
            return 1
        serial = ready[0][0]
    print(f"使用设备：{serial}")
    base_cmd = [ADB, "-s", serial]

    if a.install is not None or a.apk:
        given = a.apk or a.install
        apk = _find_apk(given)
        if not apk:
            print(f"APK 不存在：{given}" if given else
                  f"没找到手机 APK：先在 phone-app/ 里跑 ./gradlew assembleDebug（产物 {BUILD_APK}），或用 --apk 指定")
            return 1
        rc, out = run(base_cmd + ["install", "-r", apk], timeout=300)
        if rc != 0 or "Success" not in out:
            print("安装失败：有些安卓手机要先在『开发者选项』里打开『USB 安装』（可能要求插 SIM 卡并登录厂商账号），再在手机弹窗里点『继续安装』")
            return 1
    rc, _ = run(base_cmd + ["forward", f"tcp:{PORT}", f"tcp:{PORT}"])
    if rc != 0:
        print("adb forward 失败")
        return 1
    if a.launch:
        run(base_cmd + ["shell", "am", "start", "-n", f"{PKG}/.MainActivity"])
    try:
        st, o = http_json(a.url, "GET", "/status", timeout=5)
        sess = o.get("session") or {}
        print(f"App 已响应：会话 {sess.get('state')}，连接结果 {sess.get('connect_result')}，授权 {o.get('auth')}")
    except ApiError:
        print("端口已转发，但 App 的 HTTP 服务还没起来：在手机上打开 GlassPhone → 点『2. 授权并启动服务』，再跑 status")
    return 0


def cmd_status(a):
    st, o = http_json(a.url, "GET", "/status", timeout=10)
    if a.raw:
        pj(o)
        return 0
    sess = o.get("session") or {}
    g = o.get("glasses") or {}
    au = o.get("audio") or {}
    ph = o.get("photo") or {}
    tts = o.get("tts") or {}
    out = o.get("audio_output") or {}
    print(f"App        {o.get('app')}   SDK {o.get('sdk')}")
    print(f"Hi Rokid   {o.get('compat')}")
    print(f"授权       {o.get('auth')}   有 token={o.get('has_token')}")
    print(f"眼镜蓝牙   {o.get('glasses_bt_connected')}")
    am = o.get("app_mode") or {}
    print(f"模式       {sess.get('mode', 'view')}（{sess.get('type')}）" +
          (f"  眼镜小程序 {am.get('pkg')}/{am.get('activity')}  下行 {am.get('ear_down')}  已收 {am.get('ear_rx_total')} 条"
           f"  心跳 {_age(am.get('ear_hb_age_ms'))}" if sess.get('mode') == 'app' else ""))
    print(f"会话       {sess.get('state')}（{sess.get('state_text')}，第 {sess.get('generation')} 个）连接结果={sess.get('connect_result')}"
          f"  暂停原因={sess.get('last_paused_reason')}  关闭原因={sess.get('last_close_reason')}  AI 模式={sess.get('ai_mode')}")
    if "battery_percent" in g:
        print(f"眼镜信息   电量 {g.get('battery_percent')}%  充电={g.get('charging')}  亮屏={g.get('screen_on')}  "
              f"屏幕 {g.get('display_width')}x{g.get('display_height')}  系统 {g.get('os_version')}（来源 {g.get('source')}）")
    else:
        print(f"眼镜信息   暂无（来源 {g.get('source')}）")
    gd = o.get("glass_dev")
    if gd:
        print("眼镜心跳   " + _fmt_dev(gd) + f"  增益 {_fmt_gain(o.get('ear_gain'))}  TTS {_fmt_tts(o.get('glass_tts'))}")
    print(f"音频流     录音中={au.get('streaming')}  包={au.get('packets')}  字节={au.get('total_bytes')}  "
          f"约 {au.get('bytes_per_sec')} B/s  → {au.get('guess')}")
    print(f"照片       上次 {ph.get('last_bytes')} 字节，耗时 {ph.get('last_latency_ms')} ms")
    print(f"TTS        {tts.get('tts_init')} / {tts.get('lang')} / 引擎 {tts.get('engine')}")
    route = out.get("media_route")
    if route is not None:
        print("媒体输出   " + (", ".join(f"{d.get('type')} {d.get('name')}" for d in route) or "（空）"))
    comm = out.get("communication_device")
    if comm:
        print(f"通话设备   {comm.get('type')} {comm.get('name')}")
    outs = out.get("outputs") or []
    print("全部输出   " + ", ".join(f"{d.get('type')} {d.get('name')}" for d in outs))
    print(f"事件       共 {(o.get('events') or {}).get('count')} 条，最新序号 {(o.get('events') or {}).get('last_seq')}")
    ar = o.get("auto_reconnect")
    if ar is not None:
        print("自动重连   " + _fmt_auto(ar))
    lv = o.get("last_view")
    if lv:
        print(f"上次界面   mode={lv.get('mode')} → {_ok_mark(lv)} {lv.get('code')}  SDK 回执={lv.get('sdk_feedback')}")
    return 0


def _print_view_result(o):
    print(f"customViewUpdate {_ok_mark(o)}：code={o.get('code')} message={o.get('message')} 会话={o.get('session_state')}")
    fb = o.get("sdk_feedback")
    if fb:
        print("SDK 回执（logcat）：")
        for line in fb:
            print("  " + line)
    elif fb is not None:
        print("SDK 回执：等待期内没看到 onCustomViewUpdated/Error 日志")


def cmd_text(a):
    if a.fast is None and a.slow is None and a.text is None:
        print("要给文字：glass.py text \"一段字\"  或  glass.py text --fast \"快反\" --slow \"更正：…\"")
        return 1
    body = {}
    if a.text is not None:
        body["text"] = a.text
    if a.fast is not None:
        body["fast"] = a.fast
    if a.slow is not None:
        body["slow"] = a.slow
    if a.size:
        body["size"] = a.size
    if a.color:
        body["color"] = a.color
    t0 = time.time()
    st, o = http_json(a.url, "POST", "/text", {"mode": a.mode, "wait_ms": a.wait_ms}, body, timeout=60)
    dt = time.time() - t0
    if a.raw:
        pj(o)
    if o.get("mode") == "app":
        gr = o.get("glass_reply")
        print(f"app 模式：发给眼镜小程序 {_ok_mark(o)}（{o.get('name')}/{o.get('api')} → {o.get('code')} {o.get('aidl_ret', '')}）"
              f"  眼镜回执：{'收到 ok=' + str(gr.get('ok')) + '（眼镜收在 ' + str(gr.get('rx_name')) + '）' if gr else '没回 — ' + str(o.get('glass_reply_note') or o.get('message'))}"
              f"（{dt:.2f}s）")
        if gr and gr.get("zone"):
            print(f"  镜片两区：上区「{o.get('fast')}」 下区「{o.get('slow')}」  写法 {gr.get('zone')}  上区字号 {gr.get('fast_px')}px 下区 {gr.get('slow_px')}px"
                  f"（内容宽 {gr.get('content_w')}px）")
        return 0 if o.get("ok") and gr else 1
    if a.mode == "reopen":
        print(f"reopen（关会话→用新界面重建）{_ok_mark(o)}：第 {o.get('generation')} 个会话，状态 {o.get('state')}，"
              f"连接结果 {o.get('connect_result')}  {o.get('message') or ''}")
    else:
        _print_view_result(o)
    if o.get("ok"):
        shown = o.get("text") if o.get("text") is not None else a.text
        print(f"耗时 {dt:.2f}s。看眼镜镜片上有没有出现：{shown!r}" + ("（view 模式没有两区，fast / slow 拼成一页）" if a.fast is not None or a.slow is not None else ""))
        if a.mode != "reopen":
            print("  没出现就换 --mode 再试：patch → patch1 → full → reopen（reopen 最稳但要 1~3 秒重建会话）")
    else:
        print(f"耗时 {dt:.2f}s。没发出去，先看上面的 code（SESSION_PAUSED=蓝牙断/AI 占用，NO_SESSION=先授权或 reconnect）")
    return 0 if o.get("ok") else 1


def cmd_view(a):
    with open(a.file, "r", encoding="utf-8") as f:
        raw = f.read()
    try:
        json.loads(raw)
    except ValueError as e:
        print(f"提醒：{a.file} 不是合法 JSON（{e}），仍按原样发送")
    st, o = http_json(a.url, "POST", "/view", {"wait_ms": a.wait_ms}, raw, timeout=30)
    if a.raw:
        pj(o)
    _print_view_result(o)
    return 0 if o.get("ok") else 1


def cmd_photo(a):
    os.makedirs(PHOTO_DIR, exist_ok=True)
    t0 = time.time()
    if a.last:
        st, ct, h, raw = http(a.url, "GET", "/photo/last", timeout=30)
    else:
        st, ct, h, raw = http(a.url, "POST", "/photo", {"w": a.w, "h": a.h, "q": a.q, "timeout_ms": a.timeout_ms},
                              timeout=a.timeout_ms / 1000 + 15)
    if not ct.startswith("image/"):
        try:
            o = json.loads(raw.decode("utf-8"))
        except ValueError:
            o = {"raw": raw[:300].decode("utf-8", "replace")}
        print(f"拍照失败（HTTP {st}）：code={o.get('code')} message={o.get('message')}  会话={o.get('session_state')}")
        if a.raw:
            pj(o)
        print(f"从发出请求到失败返回 {time.time() - t0:.2f}s")
        return 1
    name = _dt.datetime.now().strftime("%Y%m%d-%H%M%S") + ("-last" if a.last else "") + ".jpg"
    path = os.path.join(PHOTO_DIR, name)
    with open(path, "wb") as f:
        f.write(raw)
    dt = time.time() - t0
    phone_ms = h.get("X-Photo-Latency-Ms")
    verdict = "≤60 秒，过" if dt <= 60 else ">60 秒，不过"
    print(f"已存 {path}（{len(raw)} 字节）")
    print(f"从发出请求到存盘完成：{dt:.2f} 秒（{verdict}）" + (f"；其中手机端 takePhoto→回图 {phone_ms} ms" if phone_ms else ""))
    if a.open:
        subprocess.run(["open", path])
    return 0


def _fmt_event(e):
    return f"#{e.get('seq'):<5} {e.get('time')} [{e.get('type')}] {e.get('msg')}"


def cmd_events(a):
    since = a.since
    if a.follow and since < 0:
        st, o = http_json(a.url, "GET", "/events", {"since": 0, "limit": 1})
        since = max(0, int(o.get("last_seq", 0)) - 10)
    since = max(0, since)
    while True:
        st, o = http_json(a.url, "GET", "/events", {"since": since})
        for e in o.get("events", []):
            if a.type and e.get("type") != a.type:
                continue
            print(_fmt_event(e), flush=True)
        since = max(since, int(o.get("last_seq", since)))
        if not a.follow:
            return 0
        time.sleep(a.interval)


def cmd_sdklog(a):
    since = max(0, a.since)
    while True:
        st, o = http_json(a.url, "GET", "/sdklog", {"since": since, "grep": a.grep or None})
        for e in o.get("lines", []):
            print(e.get("msg"), flush=True)
        since = max(since, int(o.get("last_seq", since)))
        if not a.follow:
            return 0
        time.sleep(a.interval)


def cmd_audio(a):
    if a.action == "tail":
        return _tail(a, "/audio/since", "owner")
    if a.action == "start":
        st, o = http_json(a.url, "POST", "/audio/start")
        print(f"startAudioStream {_ok_mark(o)}：code={o.get('code')} message={o.get('message')} 会话={o.get('session_state')}")
        return 0 if o.get("ok") else 1
    if a.action == "stop":
        st, o = http_json(a.url, "POST", "/audio/stop")
        print(f"stopAudioStream {_ok_mark(o)}：code={o.get('code')} message={o.get('message')}")
        au = o.get("audio")
        if au:
            print(f"本次共 {au.get('packets')} 包 / {au.get('total_bytes')} 字节，约 {au.get('bytes_per_sec')} B/s → {au.get('guess')}")
        return 0 if o.get("ok") else 1
    # save
    secs = float(a.arg) if a.arg else 5.0
    fmt = "raw" if a.raw_pcm else "wav"
    st, ct, h, raw = http(a.url, "GET", "/audio/last",
                          {"seconds": secs, "rate": a.rate, "channels": a.channels, "format": fmt}, timeout=30)
    if st != 200 or "json" in ct:
        try:
            o = json.loads(raw.decode("utf-8"))
        except ValueError:
            o = {}
        print(f"取音频失败（HTTP {st}）：{o.get('code')} {o.get('message')}")
        return 1
    os.makedirs(AUDIO_DIR, exist_ok=True)
    path = a.out or os.path.join(AUDIO_DIR, _dt.datetime.now().strftime("%Y%m%d-%H%M%S") + (".pcm" if a.raw_pcm else ".wav"))
    with open(path, "wb") as f:
        f.write(raw)
    nbytes = int(h.get("X-Audio-Bytes") or 0)
    bps = h.get("X-Audio-Bytes-Per-Sec")
    print(f"已存 {path}（PCM {nbytes} 字节，按 {a.rate}Hz/{a.channels}ch/16bit 算 {nbytes / (a.rate * a.channels * 2):.2f} 秒；"
          f"实测流速约 {bps} B/s）")
    if a.play and not a.raw_pcm:
        subprocess.run(["afplay", path])
    return 0


def cmd_speak(a):
    body = {"text": a.text}
    if a.rate:
        body["rate"] = a.rate
    if a.pitch:
        body["pitch"] = a.pitch
    st, o = http_json(a.url, "POST", "/speak", {"usage": a.usage}, body, timeout=20)
    if a.raw:
        pj(o)
    print(f"朗读 {_ok_mark(o)}：code={o.get('code')} TTS={o.get('tts_init')} 中文={o.get('lang')} 引擎={o.get('engine')}")
    out = o.get("audio_output") or {}
    route = out.get("media_route")
    if route is not None:
        print("媒体输出路由：" + (", ".join(f"{d.get('type')} {d.get('name')}" for d in route) or "（空）"))
    print("全部输出设备：" + ", ".join(f"{d.get('type')} {d.get('name')}" for d in (out.get("outputs") or [])))
    print("→ 听声音是从眼镜扬声器还是手机出来的；路由里有 BLUETOOTH_A2DP / BLE_* 且名字像眼镜，才说明走了眼镜")
    return 0 if o.get("ok") else 1


def _battery(base):
    # 优先用 GlassEar 0.2.0+ 心跳里的 BatteryManager 读数（5 秒一更新）。
    # 手机端 /info 的 queryGlassesInfo 读数会长时间不更新（实测能停 1 小时、差十几个点），只作兜底。
    try:
        st, s = http_json(base, "GET", "/status", timeout=10)
        d = s.get("glass_dev") or {}
        if d.get("bat_pct") is not None and (d.get("hb_age_ms") or 1e9) < 30000:
            o = dict(d, source="glass_hb", charging=d.get("charging"))
            return d.get("bat_pct"), o
    except ApiError:
        pass
    st, o = http_json(base, "GET", "/info", timeout=10)
    return o.get("battery_percent"), o


def _bat_extra(o):
    if o.get("source") != "glass_hb":
        return f"  来源={o.get('source')}（可能是旧值）"
    return (f"  {o.get('volt_mv')}mV {o.get('cur_ma')}mA {o.get('temp_c')}°C"
            f" 屏={'亮' if o.get('screen_on') else '灭'} 前台={'是' if o.get('fg') else '否'}"
            f" 录音={'在跑' if o.get('rec') else '没跑'}")


def cmd_battery(a):
    b0, o = _battery(a.url)
    if b0 is None:
        print(f"拿不到眼镜电量（来源 {o.get('source')}）：{json.dumps(o, ensure_ascii=False)}")
        if not a.watch:
            return 1
    print(f"{_dt.datetime.now():%H:%M:%S}  眼镜电量 {b0}%  充电={o.get('charging')}{_bat_extra(o)}", flush=True)
    if not a.watch:
        return 0
    if a.audio:
        st, r = http_json(a.url, "POST", "/audio/start")
        print(f"开音频流：{_ok_mark(r)} {r.get('code')}")
    t_end = time.time() + a.minutes * 60
    last = b0
    try:
        while time.time() < t_end:
            time.sleep(min(a.watch, max(0.0, t_end - time.time())))
            try:
                b, o = _battery(a.url)
                last = b if b is not None else last
                extra = ""
                if a.audio:
                    st, s = http_json(a.url, "GET", "/status", timeout=10)
                    au = s.get("audio") or {}
                    extra = f"  音频包={au.get('packets')} 流速≈{au.get('bytes_per_sec')}B/s 会话={(s.get('session') or {}).get('state')}"
                print(f"{_dt.datetime.now():%H:%M:%S}  眼镜电量 {b}%{_bat_extra(o)}{extra}", flush=True)
            except ApiError as e:
                print(f"{_dt.datetime.now():%H:%M:%S}  读取失败：{str(e).splitlines()[0]}", flush=True)
    finally:
        if a.audio:
            try:
                st, r = http_json(a.url, "POST", "/audio/stop")
                print(f"关音频流：{_ok_mark(r)} {r.get('code')}")
            except ApiError:
                pass
    if b0 is not None and last is not None:
        print(f"结果：{a.minutes:g} 分钟，眼镜电量 {b0}% → {last}%（掉 {b0 - last} 个点）")
    return 0


def _age(ms):
    if ms is None:
        return "从没收到"
    return f"{ms / 1000:.0f} 秒前"


def _fmt_auto(ar):
    if not ar.get("enabled"):
        head = "关"
    elif ar.get("in_flight"):
        head = f"开，正在重建（第 {ar.get('attempts')} 次）"
    elif ar.get("waiting_for_wear"):
        head = f"开，等戴上眼镜（已试 {ar.get('attempts')} 次）"
    elif ar.get("active"):
        nxt = ar.get("next_attempt_in_ms")
        head = f"开，{(nxt or 0) / 1000:.0f} 秒后第 {(ar.get('attempts') or 0) + 1} 次"
    else:
        head = "开，空闲"
    pm = ar.get("probe_ms")
    return (f"{head}  已试={ar.get('attempts')}  原因={ar.get('last_reason')}  结果={ar.get('last_result')}"
            f"  等戴上={ar.get('waiting_for_wear')}  佩戴={ar.get('wearing')}"
            + (f"  没戴时兜底探测={pm / 1000:g}秒" if pm is not None else ""))


def cmd_autoreconnect(a):
    if a.action is None and a.probe_ms is None:
        st, o = http_json(a.url, "GET", "/autoreconnect", timeout=15)
    else:
        params = {"probe_ms": a.probe_ms}
        if a.action is not None:
            params["on"] = 1 if a.action == "on" else 0
        st, o = http_json(a.url, "POST", "/autoreconnect", params, timeout=15)
    if a.raw:
        pj(o)
    if not o.get("ok"):
        print(f"设置失败 {_ok_mark(o)} {o.get('code')} {o.get('message')}")
        return 1
    print("自动重连   " + _fmt_auto(o))
    return 0


def cmd_reconnect(a):
    body = None
    if a.view:
        with open(a.view, "r", encoding="utf-8") as f:
            body = f.read()
    t0 = time.time()
    st, o = http_json(a.url, "POST", "/reconnect", {"ai": a.ai, "wait_ms": a.wait_ms}, body, timeout=a.wait_ms / 1000 + 30)
    if a.raw:
        pj(o)
    print(f"重建会话 {_ok_mark(o)}：第 {o.get('generation')} 个，状态 {o.get('state')}，连接结果 {o.get('connect_result')}，"
          f"AI 模式 {o.get('ai_mode')}  {o.get('message') or ''}（{time.time() - t0:.1f}s）")
    return 0 if o.get("ok") else 1


# ---------------------------------------------------------------- 眼镜端小程序（app 模式）

def cmd_mode(a):
    if a.type is None:
        st, o = http_json(a.url, "GET", "/mode", timeout=10)
        pj(o)
        return 0
    wait = a.wait_ms if a.wait_ms is not None else (90000 if a.type == "app" else 10000)
    params = {"type": a.type, "wait_ms": wait, "activity": a.activity, "pkg": a.pkg}
    if a.no_apk:
        params["apk"] = 0
    t0 = time.time()
    print(f"切到 {a.type} 模式，等连接结果最多 {wait / 1000:g} 秒" + ("（第一次要经 Hi Rokid 把 APK 传进眼镜安装，可能要 1 分钟）" if a.type == "app" else "") + "…")
    st, o = http_json(a.url, "POST", "/mode", params, timeout=wait / 1000 + 30)
    if a.raw:
        pj(o)
    print(f"模式 {o.get('previous_mode')} → {o.get('mode')}：重建会话 {_ok_mark(o)}，第 {o.get('generation')} 个，状态 {o.get('state')}，"
          f"连接结果 {o.get('connect_result')}  {o.get('message') or ''}（{time.time() - t0:.1f}s）")
    if a.type == "app":
        apk = ((o.get("app") or {}).get("bundled_apk")) or {}
        print(f"手机里带的眼镜 APK：{apk.get('package')} v{apk.get('version_name')}（{apk.get('bytes')} 字节）")
        print("安装 / 启动链看：python3 glass.py events --type install   （onQueryAppResult / onInstallAppResult / onOpenAppResult）")
        print("通道通没通看：  python3 glass.py ear status               （上行 rx_total>0、有眼镜心跳 = 通）")
    return 0 if o.get("ok") else 1


def _src_line(x):
    init = x.get("init")
    parts = [f"{x.get('source', '?'):<20} init={init}"]
    if "rms_dbfs" in x:
        parts.append(f"电平 rms {x.get('rms_dbfs')} dB / 峰 {x.get('peak_dbfs')} dB")
    if x.get("all_zero"):
        parts.append("全是 0（被静音或拿不到数据）")
    if "silenced" in x:
        parts.append(f"silenced={x.get('silenced')}")
    if "device" in x:
        parts.append(f"设备 {x.get('device')}")
    if "bytes_per_sec_est" in x:
        parts.append(f"onStart={x.get('on_start')} {x.get('bytes')} 字节 ≈{x.get('bytes_per_sec_est')} B/s rms(按pcm16) {x.get('rms_dbfs_if_pcm16')} dB")
    if x.get("error"):
        parts.append(f"错误 {x.get('error')}")
    if x.get("state") is not None and init == "fail":
        parts.append(f"state={x.get('state')}")
    return "  ".join(parts)


def _fmt_dev(d):
    if not d:
        return "（没有心跳）"
    bat = d.get("bat_pct")
    parts = [f"电量 {bat if bat is not None else '?'}%", f"充电={'是' if d.get('charging') else '否'}"]
    if d.get("temp_c") is not None:
        parts.append(f"温度 {d.get('temp_c')}°C")
    if d.get("cur_ma") is not None:
        parts.append(f"电流 {d.get('cur_ma')}mA")
    parts.append(f"屏幕={'亮' if d.get('screen_on') else '灭'}")
    parts.append(f"前台={'是' if d.get('fg') else '否'}")
    parts.append(f"录音={'在跑' if d.get('rec') else '没跑'}")
    if d.get("hb_age_ms") is not None:
        parts.append(f"心跳 #{d.get('hb_n')}（{_age(d.get('hb_age_ms'))}）")
    return "  ".join(parts)


def _fmt_gain(g):
    if not g:
        return "?"
    if g.get("agc"):
        return f"AGC 目标 {g.get('agc_target')} dBFS 上限 ×{g.get('agc_max')}"
    return f"×{g.get('gain')}"


def _fmt_tts(t):
    if not t:
        return "?"
    return f"{t.get('init')} 引擎={t.get('engine')} 中文={t.get('zh')}"


def _print_ear_status(o):
    d = o.get("down") or {}
    u = o.get("up") or {}
    g = o.get("glass") or {}
    print(f"模式       {o.get('mode')}" + ("" if o.get("mode") == "app" else "   ← 不是 app 模式，先 python3 glass.py mode app"))
    print(f"下行       {d.get('name')} / {d.get('api')}   发成功 {d.get('tx_ok')} 失败 {d.get('tx_fail')}   上一条 {json.dumps(d.get('last'), ensure_ascii=False)[:160]}")
    ok = (u.get("rx_total") or 0) > 0
    print(f"上行       {'通' if ok else '一条都没收到'}：共 {u.get('rx_total')} 条  按名字 {u.get('rx_by_key')}  按类型 {u.get('rx_by_type')}"
          f"  空负载 {u.get('empty_payload')}  解不开 {u.get('raw_payload')}  最近一条 {_age(u.get('last_rx_age_ms'))}")
    if u.get("raw_payload"):
        print(f"           解不开的样本 key={u.get('last_raw_key')} head={u.get('last_raw_head')}")
    if g:
        lk = g.get("link") or {}
        print(f"眼镜       GlassEar v{g.get('app_ver')}  SDK_INT={g.get('sdk_int')}  {g.get('model')}  麦权限={g.get('perm_record')}  "
              f"前台={g.get('fg')}  心跳 #{g.get('hb_n')}（{_age(g.get('hb_age_ms'))}）")
        print(f"眼镜链路   bridge={lk.get('bridge')} 连接={lk.get('conn')} 订阅={lk.get('subs')}")
        print(f"           眼镜收到 {lk.get('rx')} 条 {lk.get('rx_by_name')}；眼镜发出 成功 {lk.get('sent_ok')} 失败 {lk.get('sent_fail')} "
              f"上次失败码 {lk.get('last_fail_ret')}  单次发送 平均 {lk.get('send_ms_avg')}ms 最长 {lk.get('send_ms_max')}ms  上行名 {lk.get('up')} 放法 {lk.get('uplink')}")
        print(f"眼镜设备   {_fmt_dev(g.get('dev'))}")
        au = g.get("audio") or {}
        print(f"录音增益   {_fmt_gain(au.get('gain_cfg'))}" + (f"  当前 ×{au.get('gain_now')}（用过 {au.get('gain_min')}~{au.get('gain_max_used')}）"
              f"  放大前 {au.get('db_in')} dB → 后 {au.get('db')} dB  削波 {au.get('clip_samples')} 样本（{au.get('clip_pct')}%，{au.get('clip_chunks')} 块）"
              if au.get("running") else "（没在录）"))
        print(f"眼镜 TTS   {_fmt_tts(g.get('tts'))}")
        pl = g.get("play") or {}
        if pl:
            print(f"眼镜播放   {pl.get('state')} pid={pl.get('pid')} 已放 {pl.get('played')} 段  {pl.get('err') or ''}")
    else:
        print("眼镜       还没收到心跳（小程序没起来 / 上行不通）")
    ti = o.get("tts_info")
    if ti:
        a2 = ti.get("audio") or {}
        print(f"TTS 详情   {ti.get('init')}  默认引擎 {ti.get('engine_default')}  中文 {ti.get('zh_set')} / 可用性 {ti.get('zh_avail')}  "
              f"引擎 {[e.get('name') for e in (ti.get('engines') or []) if isinstance(e, dict)]}  系统 TTS 服务 {ti.get('engines_pm')}")
        print(f"           媒体路由 {_devs(a2.get('route_media'))}  助手路由 {_devs(a2.get('route_assistant'))}  "
              f"媒体音量 {a2.get('vol_music')}/{a2.get('vol_music_max')}{'（静音）' if a2.get('music_muted') else ''}")
    ls = o.get("last_say_state")
    if ls:
        print(f"上次朗读   {ls.get('id')} {ls.get('state')} {ls.get('err') or ''}" + (f" 用时 {ls.get('ms')}ms" if ls.get("ms") is not None else ""))
    lp = o.get("last_play")
    if lp:
        print(f"上次播放   {lp.get('pid')} {lp.get('code')} {lp.get('format')}/{lp.get('codec')} {lp.get('chunks')} 块 传输 {lp.get('transfer_ms')}ms "
              f"（{lp.get('kbps')} kbps，enc={lp.get('enc')}）补发 {lp.get('resent')} 丢 {lp.get('lost')} CRC {lp.get('crc_ok')}")
    lps = o.get("last_play_state")
    if lps:
        print(f"           眼镜播放状态 {lps.get('state')} 设备 {_devs([lps.get('device')]) if lps.get('device') else '-'} {lps.get('err') or ''}")
    if o.get("disp"):
        d = o.get("disp")
        print(f"眼镜屏幕   {d.get('w')}x{d.get('h')} density={d.get('density')} dpi={d.get('dpi')}  上区字号 {d.get('fast_px')}px 下区 {d.get('slow_px')}px")
    if o.get("glass_app_outdated"):
        print("  ⚠ 眼镜上的 GlassEar 比手机里带的旧：python3 glass.py ear install")
    p = o.get("probe")
    if p:
        print(f"收音源探测 （{p.get('why')}）SDK_INT={p.get('sdk_int')} Android {p.get('release')}  {p.get('model')}  麦权限={p.get('perm_record')}  "
              f"UNPROCESSED 属性={p.get('unprocessed_prop')}  音效 {p.get('effects')}")
        for x in p.get("sources") or []:
            print("  " + (_src_line(x) if isinstance(x, dict) else str(x)))
        for x in p.get("rokid") or []:
            print("  " + (_src_line(x) if isinstance(x, dict) else str(x)))
        mics = p.get("mics") or []
        if mics:
            print(f"  麦克风 {len(mics)} 个：" + "; ".join((m.get('desc') or '') + f"(type {m.get('type')})" if isinstance(m, dict) else str(m) for m in mics))
        ar = p.get("active_recordings") or []
        if ar:
            print(f"  探测时别的录音：{ar}")
    else:
        print("收音源探测 还没收到（小程序启动后几秒会自动发一次；也可 python3 glass.py ear probe）")
    st = o.get("stream") or {}
    ast = o.get("audio_state") or {}
    if ast:
        print(f"录音状态   {ast.get('state')} 源={ast.get('source')} {ast.get('err') or ''}")
    if st.get("end_pos") is not None:
        print(f"since 位置 最旧 {st.get('oldest_pos')} 末尾 {st.get('end_pos')}（epoch {st.get('epoch')}）  最近一块放大前 {st.get('db_in_last')} dB 增益 ×{st.get('gain_last')}  本路削波 {st.get('clip_samples')} 样本")
    if st.get("chunks"):
        print(f"录音流     sid={st.get('sid')} 源={st.get('source')} {st.get('codec')} {st.get('rate')}Hz  收 {st.get('chunks')} 块  丢 {st.get('lost')}（{st.get('loss_pct')}%）"
              f" 重复 {st.get('dup')}  编码后 {st.get('enc_bytes_per_sec')} B/s  还原 PCM {st.get('pcm_bytes_per_sec')} B/s（应为 {st.get('expected_pcm_bytes_per_sec')}）"
              f"  缓冲 {st.get('buffered_seconds')} 秒  电平 近 {st.get('db_avg_recent')} 最大 {st.get('db_max')} dB  最近一块 {_age(st.get('since_last_ms'))}")
    if st.get("audio_msgs_without_binary"):
        print(f"           {st.get('audio_msgs_without_binary')} 个音频包没带二进制 → 试 python3 glass.py ear channel --uplink b64")
    pm = o.get("ping_matrix") or {}
    if pm.get("down_name_to_glass_rx") or pm.get("up_name_pongs"):
        print(f"ping 矩阵  下行(名/发法)→眼镜收在 {pm.get('down_name_to_glass_rx')}   上行名→pong 数 {pm.get('up_name_pongs')}")
    if o.get("last_reply"):
        print(f"reply.end  回到手机了：{o.get('last_reply')}")



# ---------------------------------------------------------------- 出声 / 增益 / since

def _devs(lst):
    if not lst:
        return "（空）"
    return ", ".join(f"{d.get('type')} {d.get('name') or ''}".strip() if isinstance(d, dict) else str(d) for d in lst)


def _save_wav(path, pcm, rate):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)


def _frames_db(pcm, rate, win_ms=100):
    """每 win_ms 一帧的 RMS dBFS 列表。"""
    a = array.array("h")
    a.frombytes(pcm[: len(pcm) - len(pcm) % 2])
    if sys.byteorder != "little":
        a.byteswap()
    n = max(1, rate * win_ms // 1000)
    out = []
    for i in range(0, len(a) - n + 1, n):
        seg = a[i:i + n]
        ms = sum(x * x for x in seg) / n
        out.append(-120.0 if ms <= 0 else 10 * math.log10(ms / (32768.0 ** 2)))
    return out


def _clip_ratio(pcm):
    a = array.array("h")
    a.frombytes(pcm[: len(pcm) - len(pcm) % 2])
    if not a:
        return 0.0
    return sum(1 for x in a if x >= 32000 or x <= -32000) / len(a)


def _pctl(xs, q):
    if not xs:
        return -120.0
    ys = sorted(xs)
    return ys[min(len(ys) - 1, max(0, int(q * (len(ys) - 1))))]


def _since_once(base, path, pos, wait_ms=0, max_bytes=None):
    params = {"pos": pos, "wait_ms": wait_ms or None, "max": max_bytes}
    st, ct, h, raw = http(base, "GET", path, params, timeout=max(15, wait_ms / 1000 + 10))
    if st != 200:
        try:
            o = json.loads(raw.decode("utf-8"))
        except ValueError:
            o = {}
        raise ApiError(f"GET {path} 失败（HTTP {st}）：{o.get('code')} {o.get('message')}")
    return raw, h


def _since_collect(base, path, pos, seconds, rate_hint=16000):
    """从 pos 起连续拉 seconds 秒（长轮询），返回 (pcm, rate, next_pos, gaps, resets)。"""
    buf = bytearray()
    gaps = resets = 0
    rate = rate_hint
    t_end = time.time() + seconds
    while True:
        left = t_end - time.time()
        raw, h = _since_once(base, path, pos, wait_ms=int(min(1000, max(0, left) * 1000)) if left > 0 else 0)
        rate = int(h.get("X-Rate") or rate)
        if h.get("X-Gap") == "1":
            gaps += 1
        if h.get("X-Reset") == "1":
            resets += 1
        buf += raw
        pos = int(h.get("X-Next-Pos") or pos)
        if left <= 0 and len(raw) < rate * 2 * 25:
            break   # 到点后：这次没拉满（单次上限 30 秒）说明缓冲已拉干净，停
    return bytes(buf), rate, pos, gaps, resets


def _tail(a, path, chan):
    secs = float(a.arg) if a.arg else 10.0
    back = a.back or 0.0
    raw, h = _since_once(a.url, path, -1)
    rate = int(h.get("X-Rate") or 16000)
    end = int(h.get("X-End-Pos") or 0)
    oldest = int(h.get("X-Oldest-Pos") or 0)
    pos = max(oldest, end - int(back * rate) * 2)
    print(f"{'全场声道 /ear/since' if chan == 'ear' else '主人声道 /audio/since'}：缓冲 {oldest}~{end}（{(end - oldest) / (rate * 2):.1f} 秒）"
          f"，从 {pos} 起（往前 {(end - pos) / (rate * 2):.1f} 秒）再拉 {secs:g} 秒…", flush=True)
    pcm, rate, nxt, gaps, resets = _since_collect(a.url, path, pos, secs, rate)
    name = f"{'ear' if chan == 'ear' else 'owner'}-tail-" + _dt.datetime.now().strftime("%Y%m%d-%H%M%S") + ".wav"
    path_out = a.out or os.path.join(AUDIO_DIR, name)
    _save_wav(path_out, pcm, rate)
    fr = _frames_db(pcm, rate)
    print(f"已存 {path_out}：{len(pcm)} 字节 = {len(pcm) / (rate * 2):.2f} 秒 @{rate}Hz；X-Gap 次数 {gaps}、X-Reset 次数 {resets}；下次位置 {nxt}")
    if fr:
        print(f"电平（每 100ms RMS）：中位 {_pctl(fr, 0.5):.1f} dBFS，90% 分位 {_pctl(fr, 0.9):.1f}，最大 {max(fr):.1f}；接近满幅的样本 {_clip_ratio(pcm) * 100:.2f}%")
    else:
        print("没拉到数据：全场声道要先 ear start（眼镜在录）；主人声道要先 audio start")
    if a.play and pcm:
        subprocess.run(["afplay", path_out])
    return 0 if pcm else 1


def _ctype_for(path, rate, channels):
    ext = os.path.splitext(path)[1].lower()
    return {
        ".wav": "audio/wav", ".mp3": "audio/mpeg", ".ogg": "audio/ogg", ".opus": "audio/ogg", ".aac": "audio/aac",
        ".m4a": "audio/mp4",
    }.get(ext, f"audio/L16;rate={rate or 24000};channels={channels or 1}")


def _ear_say(a, text, wait_done=None):
    body = {"text": text}
    if a.speed is not None:
        body["rate"] = a.speed
    if a.pitch is not None:
        body["pitch"] = a.pitch
    if a.usage:
        body["usage"] = a.usage
    if a.volume is not None:
        body["volume"] = a.volume
    if a.queue:
        body["queue"] = True
    wd = wait_done if wait_done is not None else (30000 if a.wait_done else 0)
    t0 = time.time()
    st, o = http_json(a.url, "POST", "/ear/say", {"wait_ms": a.wait_ms, "wait_done_ms": wd or None}, body, timeout=wd / 1000 + a.wait_ms / 1000 + 15)
    return o, time.time() - t0


def _print_say(o, dt):
    gr = o.get("glass_reply") or {}
    tts = gr.get("tts") or {}
    print(f"say {_ok_mark(o)}：{o.get('code') or ''} {o.get('message') or ''}  id={o.get('id')}  眼镜回执 {'有' if gr else '没有'}（{dt:.2f}s）")
    if gr:
        print(f"  TTS {tts.get('init')} 引擎={tts.get('engine')} 中文={tts.get('zh')}  排队={gr.get('queued')}  usage={gr.get('usage')}  "
              f"系统路由 {_devs(gr.get('route'))}  媒体音量 {(gr.get('volume') or {}).get('now')}/{(gr.get('volume') or {}).get('max')}")
        if gr.get("err"):
            print(f"  眼镜说：{gr.get('err')}")
        if gr.get("engines_pm") is not None:
            print(f"  眼镜上装的 TTS 服务：{gr.get('engines_pm')}")
    ss = o.get("say_state")
    if ss:
        print(f"  朗读结束：{ss.get('state')} 用时 {ss.get('ms')}ms {ss.get('err') or ''}")
    if o.get("say_note"):
        print(f"  {o.get('say_note')}")


def _ear_play(a, path, wait_done=None):
    with open(path, "rb") as f:
        data = f.read()
    ctype = _ctype_for(path, a.rate, a.channels)
    params = {"rate": a.rate, "channels": a.channels, "endian": "be" if a.be else None, "codec": a.codec, "chunk": a.chunk,
              "enc": a.enc, "window": a.window, "gap_ms": a.gap_ms, "usage": a.usage, "volume": a.volume,
              "wait": "done" if (wait_done if wait_done is not None else a.wait_done) else None}
    t0 = time.time()
    st, ct, h, raw = http(a.url, "POST", "/ear/play", params, data, timeout=300, content_type=ctype)
    try:
        o = json.loads(raw.decode("utf-8"))
    except ValueError:
        o = {"ok": False, "code": f"HTTP_{st}", "message": raw[:200].decode("utf-8", "replace")}
    return o, time.time() - t0, ctype, len(data)


def _print_play(o, dt, ctype, nbytes):
    print(f"play {_ok_mark(o)}：{o.get('code')} {o.get('message') or ''}  pid={o.get('pid')}（{ctype}，{nbytes} 字节，总耗时 {dt:.2f}s）")
    if o.get("chunks") is not None:
        print(f"  {o.get('format')}/{o.get('codec')} {o.get('rate')}Hz×{o.get('ch')}  负载 {o.get('payload_bytes')} 字节 → {o.get('chunks')} 块（≤{o.get('chunk_bytes')}B）"
              f"  enc={o.get('enc')}（二进制探针 {o.get('bin_probe_ok')}）  时长 {o.get('dur_ms')}ms")
    if o.get("transfer_ms") is not None:
        print(f"  传输 {o.get('transfer_ms')}ms（{o.get('kbps')} kbps）  发 {o.get('sent')} 失败 {o.get('send_fail')} 补发 {o.get('resent')} 卡顿 {o.get('stalls')}"
              f"  眼镜收到 {o.get('glass_got')}  丢 {o.get('lost')} 块  CRC {o.get('crc_ok')}  路由 {_devs(o.get('route'))}")
    if o.get("notes"):
        print(f"  备注：{o.get('notes')}")
    ps = o.get("play_state")
    if ps:
        print(f"  播放结束：{ps.get('state')} 用时 {ps.get('ms')}ms underrun={ps.get('underruns')} {ps.get('err') or ''}")
    if o.get("note"):
        print(f"  {o.get('note')}")


def _find_whisper_model():
    for p in [os.environ.get("WHISPER_MODEL"), os.path.expanduser("~/models/ggml-large-v3-turbo.bin"),
              os.path.expanduser("~/models/ggml-large-v3.bin"), os.path.expanduser("~/models/ggml-medium.bin")]:
        if p and os.path.exists(p):
            return p
    return None


def _whisper(path):
    exe = shutil.which("whisper-cli")
    model = _find_whisper_model()
    if not exe or not model:
        return None, f"没找到 whisper-cli 或模型（whisper-cli={exe} 模型={model}；可设 WHISPER_MODEL）"
    try:
        p = subprocess.run([exe, "-m", model, "-l", "zh", "-nt", "-np", "-f", path], capture_output=True, text=True, timeout=180)
    except subprocess.TimeoutExpired:
        return None, "whisper 超时"
    return (p.stdout or "").strip(), None


def _overlap(said, heard):
    """说的字里有多少比例出现在转写里（按汉字 / 字母数字逐字算，粗判）。"""
    digits = str.maketrans("零〇一二三四五六七八九", "00123456789")
    keep = lambda t: [c for c in t.translate(digits).lower() if c.isalnum()]
    a = keep(said)
    if not a:
        return 0.0
    pool = keep(heard)
    hit = 0
    for c in a:
        if c in pool:
            pool.remove(c)
            hit += 1
    return hit / len(a)


def _selftest(a):
    """眼镜出声自检：边用眼镜 MIC 录（/ear/since），边让眼镜 say（或 play 文件），录完转写，看说的话录进去没有。"""
    st, es = http_json(a.url, "GET", "/ear/status", timeout=10)
    if es.get("mode") != "app":
        print("不是 app 模式：先 python3 glass.py mode app")
        return 1
    stream = es.get("stream") or {}
    started_here = False
    recent = stream.get("since_last_ms")
    if recent is None or recent > 3000:
        src = (a.source or "MIC").upper()
        print(f"眼镜没在录音，先开 {src} …")
        st, r = http_json(a.url, "POST", "/ear/start", {"source": src, "wait_ms": 3000}, timeout=20)
        gr = r.get("glass_reply") or {}
        if gr.get("state") != "started":
            print(f"开录音失败：{gr.get('err') or r.get('glass_reply_note') or r.get('message')}")
            return 1
        started_here = True
        time.sleep(2.0)
    raw, h = _since_once(a.url, "/ear/since", -1)
    rate = int(h.get("X-Rate") or 16000)
    pos0 = int(h.get("X-End-Pos") or 0)
    base_s = 1.5
    print(f"录基线 {base_s} 秒（别说话）…", flush=True)
    time.sleep(base_s)
    t_say = time.time()
    if a.file:
        o, dt, ctype, nbytes = _ear_play(a, a.file, wait_done=True)
        _print_play(o, dt, ctype, nbytes)
        said = a.arg or ""
    else:
        said = a.arg or "眼镜扬声器自检，一二三四五，今天天气不错。"
        o, dt = _ear_say(a, said, wait_done=30000)
        _print_say(o, dt)
    speak_s = time.time() - t_say
    time.sleep(1.0)
    pcm, rate, nxt, gaps, resets = _since_collect(a.url, "/ear/since", pos0, 0.0, rate)
    if started_here and not a.keep:
        http_json(a.url, "POST", "/ear/stop", {"wait_ms": 2000}, timeout=15)
    path = a.out or os.path.join(AUDIO_DIR, "selftest-" + _dt.datetime.now().strftime("%Y%m%d-%H%M%S") + ".wav")
    _save_wav(path, pcm, rate)
    fr = _frames_db(pcm, rate)
    nb = int(base_s * 10)
    base_db = _pctl(fr[:nb], 0.5)
    speech_db = _pctl(fr[nb:], 0.9)
    delta = speech_db - base_db
    print(f"\n录音 {path}：{len(pcm) / (rate * 2):.1f} 秒（朗读/播放耗时 {speak_s:.1f} 秒），X-Gap {gaps} 次")
    print(f"电平：基线中位 {base_db:.1f} dBFS → 出声段 90% 分位 {speech_db:.1f} dBFS，抬高 {delta:+.1f} dB；接近满幅样本 {_clip_ratio(pcm) * 100:.2f}%")
    text, err = (None, "跳过（--no-whisper）") if a.no_whisper else _whisper(path)
    ov = None
    if text is not None:
        ov = _overlap(said, text) if said else None
        print(f"转写：{text or '（空）'}")
        if ov is not None:
            print(f"说的字在转写里出现 {ov * 100:.0f}%")
    else:
        print(f"转写：{err}")
    ok_level = delta >= 10
    ok_text = ov is not None and ov >= 0.5
    if ok_text or (ok_level and ov is None):
        verdict = "眼镜扬声器出声了（录到了）"
    elif ok_level:
        verdict = "录到明显声音但转写对不上：可能出声了但失真 / 太小，听一下 wav"
    else:
        verdict = "没录到：眼镜没出声，或声音太小（看 say 回执的路由 / 音量，试 --usage assistant 或 --volume 拉满）"
    print(f"结论：{verdict}")
    return 0 if (ok_text or ok_level) else 1


def _head_line(gd):
    h = (gd or {}).get("head")
    if not h:
        return "眼镜心跳里没有 dev.head（GlassEar < 0.3.0？）"
    d = (gd or {}).get("head_dbg") or {}
    age = h.get("last_turn_age_ms")
    age_s = "从没转过" if age is None or age < 0 else f"{age / 1000:.1f} 秒前"
    return (f"转头 seq={h.get('seq')}  上次 {age_s} {h.get('last_turn_deg')}°  近 60 秒 {h.get('turns_60s')} 次  "
            f"静止 {h.get('still_ms')} ms  IMU={h.get('imu')}  | {d.get('mode')} {d.get('rate_hz')}Hz "
            f"角速度 {d.get('speed_dps')}°/s（10 秒最大 {d.get('speed_max_10s')}）窗口峰值 {d.get('win_peak_deg')}°"
            f"（60 秒最大 {d.get('win_peak_max_60s')}，历史 {d.get('win_peak_max_all')}）上膛={d.get('armed')} "
            f"CPU {d.get('cpu_ms')}ms/{d.get('samples')} 样本  心跳 #{gd.get('hb_n')} {gd.get('hb_age_ms')}ms 前")


def _ear_head(a):
    """只读：从手机 /status 的 glass_dev 里看转头字段（GlassEar 0.3.0 起）。--watch 秒 = 每秒刷一次。"""
    end = time.time() + (a.watch or 0)
    last_n = None
    while True:
        st, o = http_json(a.url, "GET", "/status", timeout=10)
        gd = o.get("glass_dev") or {}
        if a.raw:
            pj({"head": gd.get("head"), "head_dbg": gd.get("head_dbg"), "hb_n": gd.get("hb_n"), "hb_age_ms": gd.get("hb_age_ms")})
        elif gd.get("hb_n") != last_n or not a.watch:
            print(_dt.datetime.now().strftime("%H:%M:%S ") + _head_line(gd), flush=True)
        last_n = gd.get("hb_n")
        if not a.watch or time.time() >= end:
            return 0
        time.sleep(1)


def cmd_ear(a):
    act = a.action
    if act == "head":
        return _ear_head(a)
    if act in ("sensors", "sysinfo", "audio_evts", "life"):
        body = {"cmd": act}
        if a.json != '{"cmd":"hello"}':
            try:
                body.update(json.loads(a.json))
            except ValueError as e:
                print(f"--json 不是合法 JSON：{e}")
                return 1
        st, o = http_json(a.url, "POST", "/ear/cmd", {"wait_ms": max(a.wait_ms, 8000)}, body, timeout=30)
        gr = o.get("glass_reply")
        if gr is None:
            print(f"眼镜没回执：{o.get('code')} {o.get('message') or o.get('glass_reply_note') or ''}")
            return 1
        if act == "sensors" and not a.raw:
            for x in gr.get("sensors") or []:
                print(f"  {x.get('type'):>3} {x.get('string_type'):<45} {x.get('name')}（{x.get('vendor')}） {x.get('power_ma')}mA "
                      f"最快 {x.get('min_delay_us')}us 唤醒={x.get('wakeup')}")
            print(_head_line({"head": gr.get("head"), "head_dbg": gr.get("head_dbg")}))
            return 0
        pj(gr)
        return 0
    if act == "status":
        st, o = http_json(a.url, "GET", "/ear/status", timeout=10)
        if a.raw:
            pj(o)
        else:
            _print_ear_status(o)
        return 0
    if act == "start":
        src = (a.source or "MIC").upper()
        params = {"source": src, "chunk_ms": a.chunk_ms, "codec": a.codec, "rate": a.rate, "wait_ms": a.wait_ms,
                  "rk_a": a.rk_a, "rk_b": a.rk_b, "rk_denoise": a.rk_denoise,
                  "rk_aec": (1 if a.rk_aec else None), "rk_bf": (1 if a.rk_bf else None)}
        st, o = http_json(a.url, "POST", "/ear/start", params, timeout=a.wait_ms / 1000 + 15)
        if a.raw:
            pj(o)
        gr = o.get("glass_reply")
        print(f"ear start {src}：发送 {_ok_mark(o)}（{o.get('name')}/{o.get('api')} → {o.get('code')} {o.get('aidl_ret', '') if o.get('aidl_ret') is not None else ''}）{o.get('message') or ''}")
        if gr:
            print(f"眼镜回：state={gr.get('state')} {gr.get('err') or ''}  块 {gr.get('chunk_ms')}ms/{gr.get('chunk_bytes')} 字节 {gr.get('codec')} 麦权限={gr.get('perm_record')}")
            if gr.get("state") == "started":
                print("几秒后：python3 glass.py ear status 看丢包/速率；python3 glass.py ear save 20 --play 听")
            return 0 if gr.get("state") == "started" else 1
        print(f"眼镜没回执：{o.get('glass_reply_note') or ''}")
        return 1
    if act == "stop":
        st, o = http_json(a.url, "POST", "/ear/stop", {"wait_ms": a.wait_ms}, timeout=a.wait_ms / 1000 + 15)
        if a.raw:
            pj(o)
        gr = o.get("glass_reply") or {}
        s2 = o.get("stream") or {}
        print(f"ear stop {_ok_mark(o)}：眼镜回 state={gr.get('state')}  眼镜端 已发 {gr.get('sent')} 失败 {gr.get('send_fail')} 本地丢 {gr.get('dropped_local')} "
              f"发送速率 {gr.get('sent_bps')} B/s；手机端 收 {s2.get('chunks')} 块 丢 {s2.get('lost')}（{s2.get('loss_pct')}%）")
        return 0 if o.get("ok") else 1
    if act == "say":
        if not a.arg:
            print("要朗读的文字：glass.py ear say \"你好\"")
            return 1
        o, dt = _ear_say(a, a.arg)
        if a.raw:
            pj(o)
        _print_say(o, dt)
        return 0 if o.get("ok") else 1
    if act == "play":
        if not a.arg or not os.path.exists(a.arg):
            print(f"音频文件不存在：{a.arg}（支持 .wav / .mp3 / .ogg / .m4a / .pcm(裸 16bit 小端，配 --rate)）")
            return 1
        o, dt, ctype, nbytes = _ear_play(a, a.arg)
        if a.raw:
            pj(o)
        _print_play(o, dt, ctype, nbytes)
        return 0 if o.get("ok") else 1
    if act == "tail":
        return _tail(a, "/ear/since", "ear")
    if act == "selftest":
        return _selftest(a)
    if act in ("gain", "hud", "cfg"):
        cfg = {}
        if act == "cfg":
            try:
                cfg = json.loads(a.json if a.json != '{"cmd":"hello"}' else "{}")
            except ValueError as e:
                print(f"--json 不是合法 JSON：{e}")
                return 1
        elif act == "hud":
            if a.arg not in ("on", "off"):
                print("用法：glass.py ear hud on|off")
                return 1
            cfg["hud"] = a.arg == "on"
        else:
            if a.arg:
                cfg["gain"] = float(a.arg)
            if a.agc:
                cfg["agc"] = a.agc == "on"
            if a.agc_target is not None:
                cfg["agc_target"] = a.agc_target
            if a.agc_max is not None:
                cfg["agc_max"] = a.agc_max
            if not cfg:
                st, o = http_json(a.url, "GET", "/ear/status", timeout=10)
                g = (o.get("glass") or {}).get("audio") or {}
                print(f"眼镜录音增益：{_fmt_gain(g.get('gain_cfg'))}（改：ear gain 8 / ear gain --agc on --agc-target -20）")
                return 0
        st, o = http_json(a.url, "POST", "/ear/cfg", {"wait_ms": a.wait_ms}, cfg, timeout=a.wait_ms / 1000 + 15)
        if a.raw:
            pj(o)
        gr = o.get("glass_reply")
        print(f"ear {act} {json.dumps(cfg, ensure_ascii=False)} → 发送 {_ok_mark(o)} {o.get('code') or ''}  眼镜回执 {'有' if gr else '没有 ' + str(o.get('glass_reply_note') or o.get('message') or '')}")
        if gr:
            print(f"  眼镜现在：增益 {_fmt_gain(gr.get('gain_cfg'))}  hud={gr.get('hud')}  上区每行 {gr.get('fast_cols')}~{gr.get('fast_min_cols')} 字  下区 {gr.get('slow_cols')}~{gr.get('slow_min_cols')} 字")
        return 0 if o.get("ok") and gr else 1
    if act == "hush":
        st, o = http_json(a.url, "POST", "/ear/hush", {"wait_ms": a.wait_ms}, timeout=15)
        gr = o.get("glass_reply") or {}
        print(f"ear hush {_ok_mark(o)}：停朗读={gr.get('tts_stopped')} 停播放={gr.get('play_stopped')} {o.get('message') or ''}")
        return 0 if o.get("ok") else 1
    if act == "tts":
        params = {"engine": a.engine, "reinit": 1 if a.reinit else None, "wait_ms": a.wait_ms}
        st, o = http_json(a.url, "POST", "/ear/tts", params, timeout=20)
        if a.raw:
            pj(o)
        gr = o.get("glass_reply") or {}
        info = gr if gr.get("init") else (o.get("last_tts_info") or {})
        print(f"眼镜 TTS：{info.get('init')}  默认引擎 {info.get('engine_default')}  中文 {info.get('zh_set')} / {info.get('zh_avail')}")
        print(f"  引擎列表 {info.get('engines')}  系统里的 TTS 服务 {info.get('engines_pm')}  中文音色 {info.get('voices_zh')}")
        au = info.get("audio") or {}
        print(f"  输出设备 {_devs(au.get('outputs'))}；媒体路由 {_devs(au.get('route_media'))}；助手路由 {_devs(au.get('route_assistant'))}；媒体音量 {au.get('vol_music')}/{au.get('vol_music_max')}")
        if gr.get("note"):
            print(f"  {gr.get('note')}")
        return 0 if o.get("ok") else 1
    if act == "save":
        secs = float(a.arg) if a.arg else 20.0
        st, ct, h, raw = http(a.url, "GET", "/ear/last", {"seconds": secs, "format": "raw" if a.raw_pcm else "wav"}, timeout=30)
        if st != 200 or "json" in ct:
            try:
                o = json.loads(raw.decode("utf-8"))
            except ValueError:
                o = {}
            print(f"取眼镜端录音失败（HTTP {st}）：{o.get('code')} {o.get('message')}")
            return 1
        os.makedirs(AUDIO_DIR, exist_ok=True)
        src = h.get("X-Ear-Source") or "ear"
        path = a.out or os.path.join(AUDIO_DIR, f"ear-{src}-" + _dt.datetime.now().strftime("%Y%m%d-%H%M%S") + (".pcm" if a.raw_pcm else ".wav"))
        with open(path, "wb") as f:
            f.write(raw)
        nbytes = int(h.get("X-Audio-Bytes") or 0)
        rate = int(h.get("X-Audio-Rate") or 16000)
        print(f"已存 {path}（源 {src}，{h.get('X-Ear-Codec')} 解码后 PCM {nbytes} 字节 = {nbytes / (rate * 2):.2f} 秒 @{rate}Hz；"
              f"本路流共 {h.get('X-Ear-Chunks')} 块、丢 {h.get('X-Ear-Lost')} 块）")
        print(f"转写：whisper-cli -m <模型> -l zh -f {path}")
        if a.play and not a.raw_pcm:
            subprocess.run(["afplay", path])
        return 0
    if act in ("probe", "hello"):
        st, o = http_json(a.url, "POST", f"/ear/{act}", timeout=15)
        if a.raw:
            pj(o)
        print(f"ear {act} 发送 {_ok_mark(o)} {o.get('code')} {o.get('message') or ''}  {o.get('note') or ''}")
        return 0 if o.get("ok") else 1
    if act == "ping":
        params = {"names": a.names, "apis": a.apis}
        st, o = http_json(a.url, "POST", "/ear/ping", params, timeout=30)
        for x in o.get("sent") or []:
            print(f"  ping via {x.get('via'):<32} 发送 {x.get('code')} {x.get('aidl_ret', '') if x.get('aidl_ret') is not None else ''} {x.get('message') or ''}")
        if not o.get("ok"):
            print(f"失败 {o.get('code')} {o.get('message')}")
            return 1
        time.sleep(a.wait)
        st, s2 = http_json(a.url, "GET", "/ear/status", timeout=10)
        pm = s2.get("ping_matrix") or {}
        print(f"{a.wait:g} 秒后：下行(名/发法)→眼镜收在 {pm.get('down_name_to_glass_rx')}")
        print(f"          上行名→手机收到 pong 数 {pm.get('up_name_pongs')}")
        if not pm.get("down_name_to_glass_rx"):
            print("一个 pong 都没回：要么下行全不通，要么上行全不通 —— 看 ear status 里有没有眼镜心跳（有心跳=上行通，问题在下行）")
        return 0
    if act == "channel":
        if not any([a.down, a.api, a.up, a.uplink]):
            st, o = http_json(a.url, "GET", "/ear/channel", timeout=10)
            pj(o)
            return 0
        st, o = http_json(a.url, "POST", "/ear/channel", {"down": a.down, "api": a.api, "up": a.up, "uplink": a.uplink}, timeout=20)
        if a.raw:
            pj(o)
        print(f"通道：下行 {o.get('down')}/{o.get('api')} {_ok_mark(o)} {o.get('message') or ''}")
        gc = o.get("glass_cfg")
        if gc:
            gr = gc.get("glass_reply")
            print(f"眼镜改配置：{'已确认 ' + json.dumps({k: gr.get(k) for k in ('up', 'uplink')}, ensure_ascii=False) if gr else '没回执'}")
        return 0 if o.get("ok") else 1
    if act == "cmd":
        try:
            body = json.loads(a.json)
        except ValueError as e:
            print(f"--json 不是合法 JSON：{e}")
            return 1
        st, o = http_json(a.url, "POST", "/ear/cmd", {"name": a.name, "api": a.api, "wait_ms": a.wait_ms}, body, timeout=a.wait_ms / 1000 + 15)
        pj(o)
        return 0 if o.get("ok") else 1
    if act in ("install", "uninstall", "installed"):
        t0 = time.time()
        if act != "installed":
            print(f"{act}：经 Hi Rokid 操作眼镜上的 GlassEar，可能要 1~2 分钟…")
        st, o = http_json(a.url, "POST" if act != "installed" else "GET", f"/ear/{act}", timeout=240)
        if a.raw:
            pj(o)
        print(f"ear {act} {_ok_mark(o)}：回调 {o.get('callback')}={o.get('result')}  用时 {o.get('elapsed_ms')}ms"
              f"{'（超时）' if o.get('timed_out') else ''} {o.get('code') or ''} {o.get('message') or ''}（共 {time.time() - t0:.1f}s）")
        rc = o.get("reconnect")
        if rc:
            print(f"之后重建会话：{_ok_mark(rc)} 第 {rc.get('generation')} 个 连接结果 {rc.get('connect_result')}")
        return 0 if o.get("ok") else 1
    print(f"未知动作 {act}")
    return 1


def main(argv=None):
    p = argparse.ArgumentParser(description="Rokid 眼镜 + 安卓手机：Mac 端控制脚本")
    p.add_argument("--url", default=DEFAULT_URL, help=f"App 地址（默认 {DEFAULT_URL}）")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("setup", help="检查 adb 设备、可选无线配对/连接、可选安装 APK、做端口转发")
    s.add_argument("--install", nargs="?", const="", default=None, metavar="APK",
                   help="把手机 APK 装上。不给路径就依次找 phone-app/app/build/outputs/apk/debug/app-debug.apk、dist/ 里版本最大的")
    s.add_argument("--apk", help="安装这个 APK（等于 --install APK）")
    s.add_argument("--pair", nargs=2, metavar=("IP:配对端口", "配对码"), help="无线调试配对（adb pair）")
    s.add_argument("--connect", metavar="IP:连接端口", help="无线调试连接（adb connect）")
    s.add_argument("--serial", help="多台设备时指定序列号")
    s.add_argument("--launch", action="store_true", help="顺手打开手机上的 GlassPhone")
    s.set_defaults(func=cmd_setup)

    s = sub.add_parser("status", help="看 App / 会话 / 眼镜 / 音频状态")
    s.add_argument("--raw", action="store_true", help="打印完整 JSON")
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("text", help="往镜片发文字（app 模式可分两区 --fast / --slow）")
    s.add_argument("text", nargs="?")
    s.add_argument("--fast", help="上区（快反，大字，最多 2 行）；空串 = 清空")
    s.add_argument("--slow", help="下区（慢思考补充 / 更正，小字 1 行）；空串 = 清空")
    s.add_argument("--mode", default="patch", choices=["patch", "patch1", "full", "reopen"],
                   help="patch=数组按 id 更新（默认）；patch1=单对象；full=整页布局；reopen=关会话用新界面重建")
    s.add_argument("--size", help="字号，如 20 或 20sp")
    s.add_argument("--color", help="颜色，如 #FF00FF00")
    s.add_argument("--wait-ms", type=int, default=1500, help="等 SDK 回执的毫秒数")
    s.add_argument("--raw", action="store_true")
    s.set_defaults(func=cmd_text)

    s = sub.add_parser("view", help="把 JSON 文件原样交给 customViewUpdate")
    s.add_argument("file")
    s.add_argument("--wait-ms", type=int, default=1500)
    s.add_argument("--raw", action="store_true")
    s.set_defaults(func=cmd_view)

    s = sub.add_parser("photo", help="让眼镜拍照并存到 photos/")
    s.add_argument("--w", type=int, default=1920)
    s.add_argument("--h", type=int, default=1080)
    s.add_argument("--q", type=int, default=80)
    s.add_argument("--timeout-ms", type=int, default=15000)
    s.add_argument("--last", action="store_true", help="不拍新照片，取手机上最近收到的一张（超时后晚到的照片在这里）")
    s.add_argument("--open", action="store_true", help="存完用预览打开")
    s.add_argument("--raw", action="store_true")
    s.set_defaults(func=cmd_photo)

    s = sub.add_parser("events", help="看事件（--follow 持续拉）")
    s.add_argument("--since", type=int, default=-1, help="从哪个序号之后开始（默认：全部；--follow 时默认最近 10 条）")
    s.add_argument("--follow", "-f", action="store_true")
    s.add_argument("--interval", type=float, default=1.0)
    s.add_argument("--type", help="只看某类：glasses / lifecycle / image / audio / view / tts / sdk …")
    s.set_defaults(func=cmd_events)

    s = sub.add_parser("sdklog", help="看 SDK 自己打的 logcat（onCustomViewUpdated/Error 等）")
    s.add_argument("--since", type=int, default=0)
    s.add_argument("--grep")
    s.add_argument("--follow", "-f", action="store_true")
    s.add_argument("--interval", type=float, default=1.0)
    s.set_defaults(func=cmd_sdklog)

    s = sub.add_parser("audio", help="音频流（主人声道 CXR-L）：start / stop / save 秒数 / tail 秒数")
    s.add_argument("action", choices=["start", "stop", "save", "tail"])
    s.add_argument("arg", nargs="?", help="save / tail 的秒数")
    s.add_argument("--back", type=float, help="tail：从现在往前多要几秒")
    s.add_argument("--rate", type=int, default=16000, help="WAV 头采样率（默认 16000）")
    s.add_argument("--channels", type=int, default=1)
    s.add_argument("--raw-pcm", action="store_true", help="存原始字节不加 WAV 头")
    s.add_argument("--out", help="输出路径（默认 audio/时间戳.wav）")
    s.add_argument("--play", action="store_true", help="存完用 afplay 播放")
    s.set_defaults(func=cmd_audio)

    s = sub.add_parser("speak", help="手机 TTS 朗读（看声音从眼镜还是手机出来）")
    s.add_argument("text")
    s.add_argument("--usage", default="media", choices=["media", "assistant"])
    s.add_argument("--rate", type=float)
    s.add_argument("--pitch", type=float)
    s.add_argument("--raw", action="store_true")
    s.set_defaults(func=cmd_speak)

    s = sub.add_parser("battery", help="眼镜电量（--watch 秒 定时记录，可配 --audio 做续航测试）")
    s.add_argument("--watch", type=float, default=0, help="每隔多少秒记一次")
    s.add_argument("--minutes", type=float, default=30)
    s.add_argument("--audio", action="store_true", help="期间开着音频流")
    s.set_defaults(func=cmd_battery)

    s = sub.add_parser("reconnect", help="关掉并重建会话")
    s.add_argument("--view", help="新的初始界面 JSON 文件")
    s.add_argument("--ai", choices=["allow", "block"], help="AI 拦截模式（block 已被 SDK 标为弃用）")
    s.add_argument("--wait-ms", type=int, default=10000, help="等 onConnectResult 的毫秒数")
    s.add_argument("--raw", action="store_true")
    s.set_defaults(func=cmd_reconnect)

    s = sub.add_parser("autoreconnect", help="自动重连开关（会话被眼镜关掉后自动重建，默认开）；不带参数只看状态")
    s.add_argument("action", nargs="?", choices=["on", "off"])
    s.add_argument("--probe-ms", type=int, help="没戴眼镜（收不到佩戴事件）时兜底探测重建的间隔毫秒，默认 10000")
    s.add_argument("--raw", action="store_true")
    s.set_defaults(func=cmd_autoreconnect)

    s = sub.add_parser("mode", help="切会话模式：app = 眼镜端小程序 GlassEar（CUSTOM_APP）；view = CUSTOM_VIEW；不带参数只看")
    s.add_argument("type", nargs="?", choices=["app", "view"])
    s.add_argument("--wait-ms", type=int, help="等连接结果的毫秒数（app 默认 90000，view 默认 10000）")
    s.add_argument("--activity", help="眼镜端 Activity 全类名（默认 dev.agentglasses.ear.MainActivity）")
    s.add_argument("--pkg", help="眼镜端包名（默认 dev.agentglasses.ear）")
    s.add_argument("--no-apk", action="store_true", help="不带 APK 路径，只启动眼镜上已装的")
    s.add_argument("--raw", action="store_true")
    s.set_defaults(func=cmd_mode)

    s = sub.add_parser("ear", help="眼镜端小程序：start/stop/status/save/probe/ping/channel/cmd/install/uninstall/installed/hello；"
                                   "say/play/tail/selftest/gain/hud/hush/tts/cfg")
    s.add_argument("action", choices=["start", "stop", "status", "save", "probe", "ping", "channel", "cmd",
                                      "install", "uninstall", "installed", "hello",
                                      "say", "play", "tail", "selftest", "gain", "hud", "hush", "tts", "cfg",
                                      "head", "sensors", "sysinfo", "audio_evts", "life"])
    s.add_argument("arg", nargs="?", help="save/tail：秒数；say/selftest：文字；play：音频文件；gain：倍数；hud：on/off")
    s.add_argument("--source", type=str.upper, choices=EAR_SOURCES, help="start 用：收音源（默认 MIC）")
    s.add_argument("--chunk-ms", type=int, help="start 用：每块毫秒（默认 100）")
    s.add_argument("--codec", choices=["pcm16", "ulaw", "adpcm"], help="start：上行编码；play：下行编码（通道慢时用 ulaw=1/2、adpcm=1/4 码率，只对 PCM）")
    s.add_argument("--rate", type=int, help="start：录音采样率（默认 16000）；play：裸 PCM 采样率（默认 24000）")
    s.add_argument("--rk-a", type=int, help="ROKID_* 源：openAudioRecord 第 1 个参数（默认 1）")
    s.add_argument("--rk-b", type=int, help="ROKID_* 源：openAudioRecord 第 2 个参数（默认 0）")
    s.add_argument("--rk-denoise", type=int, help="ROKID 源：denoiseMode（默认 0）")
    s.add_argument("--rk-aec", action="store_true", help="ROKID 源：开 AEC")
    s.add_argument("--rk-bf", action="store_true", help="ROKID 源：开波束")
    s.add_argument("--names", help="ping 用：逗号分隔的下行名（默认 3 个候选）")
    s.add_argument("--apis", help="ping 用：逗号分隔的发法 link,session,link_stream（默认当前）")
    s.add_argument("--wait", type=float, default=3.0, help="ping 用：发完等几秒再看结果")
    s.add_argument("--down", help="channel 用：下行名")
    s.add_argument("--api", choices=["link", "session", "link_stream"], help="channel / cmd 用：下行发法")
    s.add_argument("--up", help="channel 用：让眼镜改上行名")
    s.add_argument("--uplink", choices=["caps", "data", "b64"], help="channel 用：让眼镜改音频二进制放法")
    s.add_argument("--name", help="cmd 用：临时指定下行名")
    s.add_argument("--json", default='{"cmd":"hello"}', help='cmd 用：要发的 JSON 指令')
    s.add_argument("--wait-ms", type=int, default=3000, help="等眼镜回执的毫秒数")
    s.add_argument("--raw-pcm", action="store_true", help="save 用：存原始 PCM 不加 WAV 头")
    s.add_argument("--out", help="save 用：输出路径（默认 audio/ear-源-时间戳.wav）")
    s.add_argument("--play", action="store_true", help="save / tail 用：存完用 afplay 播放")
    s.add_argument("--raw", action="store_true", help="打印完整 JSON")
    # 出声 / 增益 / 按位置拉音频
    s.add_argument("--speed", type=float, help="say：语速（1.0 正常）")
    s.add_argument("--pitch", type=float, help="say：音调（1.0 正常）")
    s.add_argument("--usage", choices=["media", "assistant", "voice", "notification", "alarm"], help="say / play：音频用途（决定走哪个音量 / 路由，默认 media）")
    s.add_argument("--volume", type=int, help="say / play：先把眼镜媒体音量设到这一档（0..最大，看 ear tts 里的 vol_music_max）")
    s.add_argument("--queue", action="store_true", help="say：排在正在读的后面（默认打断）")
    s.add_argument("--wait-done", action="store_true", help="say / play：等眼镜读完 / 放完再返回")
    s.add_argument("--channels", type=int, help="play：裸 PCM 声道数（默认 1）")
    s.add_argument("--be", action="store_true", help="play：裸 PCM 是大端（默认小端）")
    s.add_argument("--chunk", type=int, help="play：每块负载字节（默认 4096；测下行单条上限可试 8192 / 16384）")
    s.add_argument("--enc", choices=["auto", "bin", "b64"], help="play：块放 Caps 二进制还是 base64（默认 auto：按 play_begin 探针结果选）")
    s.add_argument("--window", type=int, help="play：最多几块没被眼镜确认就停下等（默认 16）")
    s.add_argument("--gap-ms", type=int, help="play：每块之间额外歇几毫秒（默认 0）")
    s.add_argument("--back", type=float, help="tail：从现在往前多要几秒（缓冲里有就给）")
    s.add_argument("--agc", choices=["on", "off"], help="gain：自动增益开关")
    s.add_argument("--agc-target", type=float, help="gain：自动增益目标 dBFS（默认 -20）")
    s.add_argument("--agc-max", type=float, help="gain：自动增益最大倍数（默认 30）")
    s.add_argument("--engine", help="tts：按这个引擎包名重新初始化眼镜 TTS")
    s.add_argument("--reinit", action="store_true", help="tts：用默认引擎重新初始化")
    s.add_argument("--file", help="selftest：不 say，改为 play 这个音频文件")
    s.add_argument("--no-whisper", action="store_true", help="selftest：不转写，只比电平")
    s.add_argument("--keep", action="store_true", help="selftest：自检替你开的录音做完不关")
    # 只读诊断
    s.add_argument("--watch", type=float, help="head：持续看几秒（每来一次新心跳打一行）")
    s.set_defaults(func=cmd_ear)

    a = p.parse_args(argv)
    try:
        return a.func(a) or 0
    except ApiError as e:
        print(str(e))
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
