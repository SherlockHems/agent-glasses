#!/usr/bin/env python3
"""漫游陪伴（--walk）mock 端到端：起假手机 + 起 run.py --walk，看 → 想 → 说 → 显示全链路。

  python3 brain/tests/test_walk_e2e.py            # A：假 Gemini（mock 同端口），不花钱
  python3 brain/tests/test_walk_e2e.py --real     # R：真 Gemini（代理走环境变量 HTTPS_PROXY），几次调用，约 1 美分
  python3 brain/tests/test_walk_e2e.py --loc      # L：手机定位（mock 假坐标，不手填 place）+ 真 Gemini 联网查地名，约 $0.1～0.3
  python3 brain/tests/test_walk_e2e.py --bench    # B：回话提速前后对比：真 Gemini + 真快模型，各问 N 遍，报各段中位数，约 3 美分
  python3 brain/tests/test_walk_e2e.py --bench --mock   # B 的假模型版（mock 的假 Gemini / 假快模型，首字延迟按 mock 设定），不花钱
  可加 --port 8781 --asr-port 8782 换测试端口（默认 8771 / 8772）；--bench-n 5 每种问法问几遍
助手改名 Nova（问话都以「Nova，」开头）；镜片皮肤 os、mode「WALK · Nova」、status 推 LISTEN / THINK / VOICE / TEXT / IDLE / PAUSE；
  不看画面的回话走快模型（A 里指到 mock 的假快模型）；高德一律关（amap = false：本机配了 AMAP_API_KEY 也不让测试去调真高德）

- 假手机：mock_phone.py 在 8771（--cue 全程静音底、--echo 外放混进全场声道、--hud 模拟 GlassPhone 0.7.0、拍照 2.5 秒）；
  人声用 /_mock/speak 现场合成叠进去：me = 主人（主人声道 -25 dBFS + 全场 -38），other = 旁人（只在全场 -44）
- whisper：真跑，run.py --walk 自己在 8772 起 whisper-server、退出时关（不碰常驻大脑的 8796，也不碰别的测试端口）
- 朗读：[voice] engine = "mac"（不调豆包，不花钱）
- 结束只按 pid 关自己起的进程组（mock、brain 及其拉起的 whisper-server），从不按端口杀
A：开场主动搭话 → 主人问话（必须回，测说完 → 出声延迟）→ 主人打断（/ear/hush）→ 旁人和主人交替说话 → 旁听（TEXT，只打字不出声）
   → 安静后回语音 → 换照片（画面变化 → 送图）→ 摘下眼镜暂停 / 戴回继续 → 退出小结
R：同一套，但调真 Gemini：开场看图 → 主人问话 → 换两次照片 → 打印真输出和各段延迟
"""
import argparse
import datetime as _dt
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
BRAIN = os.path.dirname(HERE)
PORT = 8771
ASR_PORT = 8772
MOCK = f"http://127.0.0.1:{PORT}"
PROXY = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or ""     # 调真 Gemini 时用；空 = 直连
OPEN = urllib.request.build_opener(urllib.request.ProxyHandler({}))
RESULTS = []
PHOTOS = [os.path.join(HERE, "fixtures", f) for f in ("street.jpg", "sharp.jpg")]


def http(method, path, timeout=10):
    req = urllib.request.Request(MOCK + path, method=method, data=b"" if method == "POST" else None)
    with OPEN.open(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def check(cond, msg):
    RESULTS.append(bool(cond))
    print(("  ✓ " if cond else "  ✗ ") + msg, flush=True)
    return bool(cond)


def wait_for(pred, timeout, step=0.3):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            v = pred()
        except Exception:  # noqa: BLE001
            v = None
        if v:
            return v
        time.sleep(step)
    return None


def speak(who, text, **kw):
    q = urllib.parse.urlencode(dict(who=who, text=text, **kw))
    o = http("POST", f"/_mock/speak?{q}", timeout=30)
    print(f"    [{'主人' if who == 'me' else '旁人'}] {text}（{o['seconds']} 秒）", flush=True)
    return o


class Rig:
    def __init__(self, real=False, walk_extra="", mock_extra=()):
        self.real = real
        self.tmp = tempfile.mkdtemp(prefix="brain-walk-")
        self.logs = os.path.join(self.tmp, "logs")
        self.day = os.path.join(self.logs, _dt.date.today().isoformat())
        self.mock_log = open(os.path.join(self.tmp, "mock.log"), "w")
        self.mock = subprocess.Popen([sys.executable, os.path.join(HERE, "mock_phone.py"), "--port", str(PORT), "--cue", "--echo",
                                      "--hud", "--glass-ver", "0.5.2", "--wear", "on", "--photo-delay", "2.5", "--fake-gemini",
                                      *mock_extra],
                                     stdout=self.mock_log, stderr=subprocess.STDOUT, start_new_session=True)
        if not wait_for(lambda: http("GET", "/status", 2).get("app") == "mock_phone", 15, 0.25):
            raise SystemExit(f"mock 起不来（端口 {PORT} 被占？）")
        self.cfg = os.path.join(self.tmp, "config.toml")
        wk = {"photo_interval_s": "3", "min_gap_s": "12", "idle_chat_s": "600", "text_exit_quiet_s": "8", "wear_off_s": "4",
              "wear_on_s": "2", "amap": "false"}
        for ln in walk_extra.splitlines():
            if "=" in ln:
                k, v = ln.split("=", 1)
                wk[k.strip()] = v.strip()
        walk = "\n".join(f"{k} = {v}" for k, v in wk.items())
        gem = f'[gemini]\nproxy = "{PROXY}"' if real else f'[gemini]\nendpoint = "{MOCK}/v1beta"\nproxy = ""'
        if not real:                       # 不看画面的回话走快模型：假模型时指到 mock 的假快模型
            gem += (f'\n[fastllm]\nbase_url = "{MOCK}"\nproxy = ""\nmodel = "fast-model"\n'
                    'extra_body = {thinking = {type = "disabled"}}\nextra_body_think = {thinking = {type = "enabled"}}')
        with open(self.cfg, "w", encoding="utf-8") as f:
            f.write(f'''
[phone]
url = "{MOCK}"
[asr]
server_port = {ASR_PORT}
aux_server_port = 0
{gem}
[voice]
engine = "mac"
[store]
logs_dir = "{self.logs}"
save_audio = false
[budget]
max_usd_per_hour = 1.0
[walk]
{walk}
''')
        env = dict(os.environ)
        if not real:
            env["GEMINI_API_KEY"] = "fake-key-for-mock"
            env["FASTLLM_API_KEY"] = "fake-key-for-mock"
        self.brain_log = os.path.join(self.tmp, "brain.out")
        self.brain = subprocess.Popen([sys.executable, os.path.join(BRAIN, "run.py"), "--config", self.cfg, "--walk"],
                                      stdout=open(self.brain_log, "w"), stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                      env=env, start_new_session=True)
        print(f"  mock pid {self.mock.pid}，brain pid {self.brain.pid}，日志 {self.tmp}", flush=True)
        if not wait_for(lambda: "READY（漫游）" in open(self.brain_log, encoding="utf-8").read(), 90):
            print(open(self.brain_log, encoding="utf-8").read()[-3000:])
            self.close()
            raise SystemExit("brain 没就绪")

    def rows(self, typ=None, **match):
        p = os.path.join(self.day, "walk.jsonl")
        if not os.path.exists(p):
            return []
        with open(p, encoding="utf-8") as f:
            out = [json.loads(x) for x in f if x.strip()]
        return [r for r in out if (typ is None or r.get("type") == typ) and all(r.get(k) == v for k, v in match.items())]

    def display(self):
        return http("GET", "/_mock/display")

    def quiet(self, secs=7.0):
        """等助手念完、再安静 secs 秒（after_talk_gap_s = 6）。"""
        def done():
            ends = [e["t"] + e["seconds"] for e in self.display().get("echo", [])]
            return time.time() > max(ends, default=0) + 0.3
        wait_for(done, 30)
        time.sleep(secs)

    def close(self):
        for p in (self.brain, self.mock):
            if p and p.poll() is None:
                try:
                    os.killpg(p.pid, signal.SIGTERM)
                    p.wait(25)
                except subprocess.TimeoutExpired:
                    os.killpg(p.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        self.mock_log.close()


def fmt_tl(say):
    tl = say.get("timeline_ms") or {}
    return "，".join(f"{k} {v}" for k, v in sorted(tl.items(), key=lambda kv: kv[1]))


def reply_after(r, t0, timeout=20, kind="reply"):
    return wait_for(lambda: [x for x in r.rows("say") if x.get("kind") == kind and x["t"] > t0], timeout)


def d0_frames(r, t0):
    return [f for f in r.display()["hud_frames"] if f["t"] > t0 and "status" in (f.get("hud") or {})]


def compact(xs):
    out = []
    for x in xs:
        if not out or out[-1] != x:
            out.append(x)
    return " → ".join(str(x) for x in out)


def phase_a():
    print("\n========== A 假 Gemini ==========", flush=True)
    r = Rig(real=False)
    try:
        # ---- 开场：第一张照片 → 主动搭一句
        s = wait_for(lambda: r.rows("say", kind="proactive"), 25)
        check(s, "开场第一张照片 → 主动搭话念出来了" + (f"：「{s[0]['text']}」" if s else ""))
        d = r.display()
        hud = d["hud"]
        check(hud.get("skin") == "os" and hud.get("mode") == "WALK" and hud.get("name") == "Nova" and hud.get("bat") == 80
              and any((f.get("hud") or {}).get("status") == "VOICE" for f in d["hud_frames"]),
              f"hud（眼镜 0.5.2）：os / WALK / Nova / 电量 80 / 念的时候 VOICE（{ {k: hud.get(k) for k in ('skin', 'mode', 'name', 'bat', 'status')} }）")
        check(any(((f.get("hud") or {}).get("sense") or {}).get("eye") for f in d["hud_frames"]), "看第一张照片时 sense.eye 亮过")
        check(not any("tele" in (f.get("hud") or {}) for f in d["hud_frames"]), "os 皮肤不推 tele")
        check(any((f.get("hud") or {}).get("caption") for f in d["hud_frames"]), "念的时候字幕 caption 上了镜")
        check(any((f.get("hud") or {}).get("boot") for f in d["hud_frames"]), "启动推了 boot")
        th = r.rows("think", kind="proactive")
        check(th and th[0]["with_image"], "主动搭话附了照片")

        # ---- 主人问话：必须回，量说完 → 出声
        r.quiet()
        t0 = time.time()
        speak("me", "Nova，前面那个路口往哪边走")
        s = reply_after(r, t0)
        if check(s, "主人问话 → 回了" + (f"：「{s[0]['text']}」" if s else "")):
            print(f"    时间线（距主人说完，毫秒）：{fmt_tl(s[0])}", flush=True)
            th = [x for x in r.rows("think", kind="reply") if x["id"] == s[0]["id"]]
            check(th and th[0]["with_image"] and th[0]["frame_age_ms"] is not None and th[0].get("provider") == "gemini",
                  f"问眼前的：附图走多模态，直接用手上最近一张（{th[0]['frame_age_ms'] if th else '?'} ms 前拍的），不等新照片")
            hr = [x for x in r.rows("hear") if x["t"] > t0 and x.get("who") == "主人"]
            check(hr and "路口" in hr[0]["text"], f"主人声道转写：{hr[0]['text'] if hr else '无'}")
            sts = compact([(f.get("hud") or {}).get("status") for f in d0_frames(r, t0 - 3)]).split(" → ")
            ok = "LISTEN" in sts and "DEEP" in sts and "VOICE" in sts and sts.index("LISTEN") < sts.index("DEEP") < sts.index("VOICE")
            check(ok and "IDLE" not in sts[sts.index("LISTEN"):sts.index("VOICE")] if ok else False,
                  f"问眼前的：hud status LISTEN → (THINK) → DEEP → VOICE，中间不掉回 IDLE（{' → '.join(sts)}）")
            ears = [((f.get("hud") or {}).get("sense") or {}).get("ear") for f in r.display()["hud_frames"]
                    if f["t"] > t0 - 3 and "sense" in (f.get("hud") or {})]
            check(True in ears and ears[-1] is False, f"主人说话时 sense.ear 亮、说完灭（{compact(ears)}）")

        # ---- 不看画面的问话 → 快模型纯文字
        r.quiet()
        t0 = time.time()
        speak("me", "Nova，我今天有点累")
        s = reply_after(r, t0)
        if check(s, "不看画面的问话 → 回了" + (f"：「{s[0]['text']}」" if s else "")):
            th = [x for x in r.rows("think", kind="reply") if x["id"] == s[0]["id"]]
            check(th and th[0].get("provider") == "fastllm" and not th[0]["with_image"],
                  f"走快模型、不附图（{ {k: th[0].get(k) for k in ('provider', 'model', 'with_image', 'first_ms')} if th else '无' }）")
            sts = compact([(f.get("hud") or {}).get("status") for f in d0_frames(r, t0)]).split(" → ")
            check("THINK" in sts and "VOICE" in sts and "DEEP" not in sts[:sts.index("VOICE")] if "VOICE" in sts else False,
                  f"不看画面的：hud status 走快脑 THINK，不进 DEEP（{' → '.join(sts)}）")
            print(f"    时间线（距主人说完，毫秒）：{fmt_tl(s[0])}", flush=True)

        # ---- 打断：助手正在念 → 主人开口 → /ear/hush
        r.quiet()
        t0 = time.time()
        n_play = len(r.display()["plays"])
        speak("me", "你帮我看看这边有什么好玩的地方")
        wait_for(lambda: len(r.display()["plays"]) > n_play, 20, 0.1)
        time.sleep(0.5)
        speak("me", "等一下")
        h = wait_for(lambda: [x for x in r.rows("hush") if x["t"] > t0], 8)
        check(h and h[0]["why"] == "主人开口", f"主人开口 → 停嘴（{h[0] if h else '没停'}）")
        check(wait_for(lambda: [x for x in r.display().get("hushes", []) if x["t"] > t0], 5), "手机收到 /ear/hush")

        # ---- 旁听：旁人和主人交替说话 → TEXT，只打字
        r.quiet(8)
        t0 = time.time()
        n_play = len(r.display()["plays"])
        speak("other", "你好，请问附近有没有好喝的咖啡店")
        speak("me", "有的，前面左转就有一家", after="other", offset_s=0.5)
        speak("other", "那家咖啡贵不贵，要排队吗", after="me", offset_s=0.5)
        speak("me", "还行吧，我经常去那家", after="other", offset_s=0.5)
        m = wait_for(lambda: [x for x in r.rows("mode") if x["t"] > t0 and x["mode"] == "TEXT"], 25)
        check(m, "旁人和主人交替说话 → 切到旁听（TEXT）" + (f"：{m[0]['why']}" if m else ""))
        typed = wait_for(lambda: [x for x in r.rows("think", kind="type") if x["t"] > t0 and x.get("lines")], 20)
        check(typed, "旁人说完一句 → 模型给了打字内容" + (f"：{typed[0]['lines']}" if typed else ""))
        check(wait_for(lambda: [f for f in r.display()["hud_frames"] if f["t"] > t0 and (f.get("hud") or {}).get("status") == "TEXT"], 5),
              "hud status 显示 TEXT")
        check(wait_for(lambda: [f for f in r.display()["hud_frames"]
                                if f["t"] > t0 and isinstance((f.get("hud") or {}).get("caption"), list)], 5),
              "打的字上了镜（caption）")
        back = wait_for(lambda: [x for x in r.rows("mode") if x["t"] > t0 and x["mode"] == "VOICE"], 40)
        check(back, "安静一阵 → 回到语音（VOICE）" + (f"：{back[0]['why']}" if back else ""))
        t_back = back[0]["t"] if back else time.time()
        plays = [p for p in r.display()["plays"][n_play:] if p["t"] < t_back]
        says = [x for x in r.rows("say") if t0 < x["t"] < t_back]
        check(not says, f"旁听期间（含交替前主人回旁人那句）助手没出声（say {len(says)} 次，/ear/play {len(plays)} 次）")
        asides = [x for x in r.rows("hear") if x["t"] > t0 and x.get("verdict") == "aside"]
        check(asides, f"主人回旁人的话判成 aside（{[x['text'] for x in asides]}）")

        # ---- 换画面：画面变化 → 送图
        t0 = time.time()
        http("POST", "/_mock/photo?" + urllib.parse.urlencode({"file": PHOTOS[0]}))
        ph = wait_for(lambda: [x for x in r.rows("photo") if x["t"] > t0 and x.get("used")], 20)
        check(ph and (ph[0]["diff"] or 0) >= 0.2, f"换了画面 → 判新画面（diff {ph[0]['diff'] if ph else '?'}）")
        th = wait_for(lambda: [x for x in r.rows("think") if x["t"] > t0 and x["with_image"]], 20)
        check(th, f"新画面送了模型（{th[0]['kind'] if th else '无'}）")
        time.sleep(4)
        same = [x for x in r.rows("photo") if x["t"] > (ph[0]["t"] if ph else t0) + 0.1]
        check(same and not any(x.get("used") for x in same), f"同一画面后续照片不再送（{len(same)} 张，diff {[x['diff'] for x in same]}）")

        # ---- 摘下 / 戴回
        r.quiet(1)
        t0 = time.time()
        http("POST", "/_mock/wear?on=0")
        p = wait_for(lambda: [x for x in r.rows("walk") if x["t"] > t0 and x.get("action") == "pause"], 15)
        check(p, "摘下眼镜 → 暂停")
        time.sleep(3.5)
        n1 = r.display()["photo"]["n"]
        time.sleep(6)
        n2 = r.display()["photo"]["n"]
        check(n2 - n1 <= 0, f"暂停期间不拍照（{n1} → {n2}）")
        check(r.display()["hud"].get("status") == "PAUSE", "hud status 显示 PAUSE")
        t1 = time.time()
        http("POST", "/_mock/wear?on=1")
        q = wait_for(lambda: [x for x in r.rows("walk") if x["t"] > t1 and x.get("action") == "resume"], 15)
        check(q, "戴回 → 继续")
        check(wait_for(lambda: r.display()["photo"]["n"] > n2, 12), "继续后又开始拍照")
    finally:
        r.close()
    stop = r.rows("walk", action="stop")
    check(stop, "退出时写了小结" + (f"：p50 {stop[0].get('p50_ms')}，统计 {stop[0].get('stats')}" if stop else ""))
    log = open(r.brain_log, encoding="utf-8").read()
    check("Traceback" not in log, f"brain 日志里没有异常堆栈（{r.brain_log}）")
    return r


def phase_r():
    print("\n========== R 真 Gemini ==========", flush=True)
    r = Rig(real=True, walk_extra='place = "杭州市西湖区北山街附近"\nidle_chat_s = 25')
    try:
        s = wait_for(lambda: r.rows("think"), 30)
        check(s, "开场看了第一张照片")
        r.quiet(3)
        t0 = time.time()
        speak("me", "Nova，你看我现在在哪儿")
        s = reply_after(r, t0, 25)
        if check(s, "主人问话 → 回了" + (f"：「{s[0]['text']}」" if s else "")):
            print(f"    时间线（距主人说完，毫秒）：{fmt_tl(s[0])}", flush=True)
        nb = wait_for(lambda: r.rows("nearby"), 40)
        check(nb, "按 place 联网查了附近可去的地方" + (f"：{[x['name'] for x in nb[0]['items']]}" if nb else ""))
        for f in PHOTOS[:2]:
            r.quiet(1)
            t0 = time.time()
            http("POST", "/_mock/photo?" + urllib.parse.urlencode({"file": f}))
            th = wait_for(lambda: [x for x in r.rows("think") if x["t"] > t0 and x["with_image"]], 30)
            check(th, f"换画面 {os.path.basename(f)} → 送了模型（{th[0]['kind'] if th else '无'}）")
            time.sleep(12)
        t0 = time.time()
        idle = wait_for(lambda: [x for x in r.rows("think", kind="idle") if x["t"] > t0], 45)
        check(idle, "画面不变、安静一阵 → 她主动起话头（idle）")
        r.quiet(3)
        t0 = time.time()
        speak("me", "Nova，那是什么树")
        s = reply_after(r, t0, 25)
        if check(s, "主人问「那是什么」→ 回了" + (f"：「{s[0]['text']}」" if s else "")):
            print(f"    时间线（距主人说完，毫秒）：{fmt_tl(s[0])}", flush=True)
        r.quiet(8)
        t0 = time.time()
        speak("other", "你好，请问这附近有没有安静一点的咖啡店")
        speak("me", "有的，前面就有一家", after="other", offset_s=0.5)
        speak("other", "那家咖啡店周末人多吗", after="me", offset_s=0.5)
        typed = wait_for(lambda: [x for x in r.rows("think", kind="type") if x["t"] > t0 and x.get("lines")], 30)
        check(typed, "旁听 → 打字建议" + (f"：{typed[0]['lines']}" if typed else ""))
    finally:
        r.close()
    print("\n  真模型输出样本：", flush=True)
    usd = 0.0
    for x in r.rows("think"):
        usd += x.get("usd") or 0
        print(f"    [{x['kind']}] 首字 {x['first_ms']} ms / 总 {x['ms']} ms / in {x['tok_in']} out {x['tok_out']} / 图 {x['with_image']}"
              f"（{x.get('frame_age_ms')} ms 前）{' / 主人：' + x['utt'] if x.get('utt') else ''}\n      {x['raw']!r}", flush=True)
    for x in r.rows("nearby"):
        usd += x.get("usd") or 0
        print(f"    [nearby] {x.get('ms')} ms grounded={x.get('grounded')} queries={x.get('queries')} → {x.get('items')}", flush=True)
    for x in r.rows("say"):
        print(f"    说 [{x['kind']}] {x['text']}  e2e={x.get('e2e_ms')}", flush=True)
    for x in r.rows("skip"):
        print(f"    不念 [{x.get('kind')}] {x.get('why')} {x.get('text') or ''}", flush=True)
    print(f"  估算花费 ${usd:.4f}", flush=True)
    stop = r.rows("walk", action="stop")
    check(stop, "退出小结" + (f"：p50 {stop[0].get('p50_ms')}" if stop else ""))
    log = open(r.brain_log, encoding="utf-8").read()
    check("Traceback" not in log, f"brain 日志里没有异常堆栈（{r.brain_log}）")
    return r


def gcj_to_wgs(glat, glon):
    """国内地图坐标 → 手机 GPS 坐标（反推一次，误差约 1 米），给假定位用。"""
    sys.path.insert(0, BRAIN)
    from core.walk import wgs_to_gcj
    lat, lon = glat, glon
    for _ in range(3):
        a, b = wgs_to_gcj(lat, lon)
        lat, lon = lat - (a - glat), lon - (b - glon)
    return lat, lon


def mentions(text, names):
    """回话里提到了哪些检索到的名字（名字太长时用去掉括号后的主体、前 4 个字也算）。"""
    hit = []
    for n in names:
        core = n.split("（")[0].split("(")[0].strip()
        if core and (core in text or (len(core) >= 4 and core[:4] in text)):
            hit.append(n)
    return hit


def phase_l():
    print("\n========== L 手机定位（假坐标，不手填 place）+ 真 Gemini ==========", flush=True)
    lat, lon = gcj_to_wgs(39.91640, 116.39720)          # 北京故宫一带（国内地图坐标）→ 手机 GPS 坐标
    r = Rig(real=True, walk_extra="idle_chat_s = 600\nmin_gap_s = 60\nloc_interval_s = 8\nloc_min_gap_s = 5",
            mock_extra=["--loc", f"{lat:.6f},{lon:.6f}"])
    try:
        pl = wait_for(lambda: [x for x in r.rows("place") if x.get("text")], 90, 0.5)
        if check(pl, "按坐标联网查出了地名" + (f"：{pl[0]['text']}（{pl[0]['how']}）" if pl else "")):
            ps = r.rows("place_search")
            if ps:
                print(f"    搜索：{ps[0].get('ms')} ms grounded={ps[0].get('grounded')} 次数={ps[0].get('tries')} "
                      f"queries={ps[0].get('queries')}\n    附近：{[x['name'] for x in ps[0].get('items') or []]}", flush=True)
            check("北京" in pl[0]["text"] and any(k in pl[0]["text"] for k in ("东城", "西城", "景山", "故宫", "长安街", "王府井")),
                  f"地名对得上假坐标（北京故宫一带）：{pl[0]['text']}")
        names = [x["name"] for x in ((r.rows("place_search") or [{}])[0].get("items") or [])]
        lr = r.rows("loc")
        check(lr and lr[0].get("ok") and lr[0]["why"] == "first", f"第一次问手机定位：{lr[0] if lr else '无'}")
        check(all(len(str(x.get("lat")).split(".")[-1]) <= 3 for x in lr if x.get("lat") is not None), "日志里坐标只留 3 位小数")
        r.quiet(3)
        t0 = time.time()
        speak("me", "Nova，我们现在大概在哪儿？附近有什么好玩的地方吗")
        s = reply_after(r, t0, 30)
        if check(s, "主人问在哪 → 回了" + (f"：「{''.join(x['text'] for x in s)}」" if s else "")):
            said = "".join(x["text"] for x in r.rows("say") if x["t"] > t0 and x.get("id") == s[0]["id"])
            hit = mentions(said, names)
            road = pl[0]["text"].replace("附近", "")[-4:] if pl else "?"
            check(hit or road[-3:] in said or "故宫" in said, f"回话用上了检索到的地名（{hit or road}）：「{said}」")

        # ---- 走到另一处：手机这次带地址（模拟 Geocoder 查到了）→ 用地址，附近按地名查
        lat2, lon2 = gcj_to_wgs(39.94070, 116.38520)    # 地安门外大街一带
        t1 = time.time()
        http("POST", "/_mock/location?" + urllib.parse.urlencode({"lat": f"{lat2:.6f}", "lon": f"{lon2:.6f}",
                                                                 "addr": "北京市西城区地安门外大街"}))
        p2 = wait_for(lambda: [x for x in r.rows("place") if x["t"] > t1 - 1 and x.get("how") == "addr"], 30, 0.5)
        check(p2 and p2[0]["text"] == "北京市西城区地安门外大街附近" and p2[0]["why"].startswith("走出"),
              f"走出几公里 → 重新定地名，用手机给的地址：{p2[0] if p2 else '无'}")
        nb = wait_for(lambda: [x for x in r.rows("nearby") if x.get("place") == "北京市西城区地安门外大街附近"], 60, 0.5)
        names2 = [x["name"] for x in (nb[0].get("items") or [])] if nb else []
        check(names2, f"按新地名联网查了附近：{names2}")
        r.quiet(3)
        t0 = time.time()
        speak("me", "Nova，这边有什么值得去看看的")
        s = reply_after(r, t0, 30)
        if check(s, "主人问附近 → 回了"):
            said = "".join(x["text"] for x in r.rows("say") if x["t"] > t0 and x.get("id") == s[0]["id"])
            hit = mentions(said, names2)
            check(hit or "南京" in said, f"回话用上了新位置检索到的地名（{hit}）：「{said}」")
            th = [x for x in r.rows("think") if x["id"] == s[0]["id"]]
            if th:
                ctx = th[0]["context"]
                print("    context 位置段：" + ctx[ctx.find("【位置】"):ctx.find("【", ctx.find("【附近") + 3)].replace("\n", " / "), flush=True)
    finally:
        r.close()
    usd = 0.0
    for x in r.rows("think"):
        usd += x.get("usd") or 0
    for x in r.rows("place_search") + r.rows("nearby"):
        usd += x.get("usd") or 0
        print(f"    [{x['type']}] {x.get('ms')} ms grounded={x.get('grounded')} tries={x.get('tries')} usd={x.get('usd')} → "
              f"{x.get('text') or x.get('place')}：{[i['name'] for i in x.get('items') or []]}", flush=True)
    for x in r.rows("say"):
        print(f"    说 [{x['kind']}] {x['text']}  e2e={x.get('e2e_ms')}", flush=True)
    for x in r.rows("skip"):
        print(f"    不念 [{x.get('kind')}] {x.get('why')} {x.get('text') or ''}", flush=True)
    print(f"  估算花费 ${usd:.4f}", flush=True)
    check(usd <= 0.5, f"花费 ≤ $0.5（{usd:.3f}）")
    log = open(r.brain_log, encoding="utf-8").read()
    check("Traceback" not in log, f"brain 日志里没有异常堆栈（{r.brain_log}）")
    return r


# 回话提速前后对比：不看画面的问话 + 问眼前的问话，各问 N 遍
BENCH_TEXT = ["Nova，你喜欢下雪天吗", "Nova，我今天有点累", "Nova，你觉得我该早点睡吗", "Nova，晚饭吃点什么好",
              "Nova，跟我说件开心的事", "Nova，你会不会无聊", "Nova，周末去哪儿玩好"]
BENCH_SEE = ["Nova，前面那是什么", "Nova，你看这个牌子写的啥", "Nova，眼前这些东西贵不贵", "Nova，这家店卖什么的",
             "Nova，左边那个是什么东西", "Nova，你看这上面写着什么", "Nova，这是什么价目表"]


def med(xs):
    xs = sorted(x for x in xs if x is not None)
    if not xs:
        return None
    m = len(xs) // 2
    return xs[m] if len(xs) % 2 else (xs[m - 1] + xs[m]) // 2


def phase_b(n=5, mock=False):
    print(f"\n========== B 回话提速前后对比（{'假模型' if mock else '真 Gemini + 真快模型'}，每种 {n} 遍）==========", flush=True)
    print("  " + subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip(), flush=True)
    rows, usd = [], 0.0
    for tag, extra in (("before", 'reply_text_model = ""\nreply_image_fresh_s = 0'), ("after", "")):
        print(f"\n  ---- {tag}：{extra.replace(chr(10), '，') or '默认（快模型回不看画面的、30 秒内看过画面不附图）'}", flush=True)
        r = Rig(real=not mock, walk_extra='place = "杭州市西湖区北山街附近"\nidle_chat_s = 600\nmin_gap_s = 600\n' + extra)
        try:
            wait_for(lambda: r.rows("say", kind="proactive") or r.rows("skip"), 40)
            for i in range(n):
                for kind, q in (("text", BENCH_TEXT[i % len(BENCH_TEXT)]), ("see", BENCH_SEE[i % len(BENCH_SEE)])):
                    r.quiet(2)
                    t0 = time.time()
                    speak("me", q)
                    s = reply_after(r, t0, 30)
                    if not s:
                        print(f"    ✗ 没回：{q}", flush=True)
                        continue
                    th = [x for x in r.rows("think") if x["id"] == s[0]["id"]]
                    th = th[0] if th else {}
                    tl = s[0].get("timeline_ms") or {}
                    row = {"tag": tag, "kind": kind, "q": q, "provider": th.get("provider"), "img": th.get("with_image"),
                           "llm_first": th.get("first_ms"), "think": tl.get("think"), "first_chunk": tl.get("first_chunk"),
                           "first_sound": tl.get("first_sound"), "text": s[0]["text"]}
                    rows.append(row)
                    print(f"    [{kind}] {row['provider']} 图 {row['img']}：开始想 {row['think']} / 模型首字 {row['llm_first']} / "
                          f"第一块 {row['first_chunk']} / 出声 {row['first_sound']} ms ←「{q}」→「{row['text'][:30]}」", flush=True)
        finally:
            r.close()
        for x in r.rows("think"):
            usd += x.get("usd") or 0
        log = open(r.brain_log, encoding="utf-8").read()
        check("Traceback" not in log, f"{tag}：brain 日志里没有异常堆栈（{r.brain_log}）")
    print("\n  中位数（毫秒，距主人说完；模型首字 = 发请求到第一个字）：", flush=True)
    print("    路径                     n  开始想  模型首字  第一块  出声", flush=True)
    for tag in ("before", "after"):
        for kind in ("text", "see"):
            xs = [x for x in rows if x["tag"] == tag and x["kind"] == kind]
            if not xs:
                continue
            prov = "/".join(sorted({f"{x['provider']}{'+图' if x['img'] else ''}" for x in xs}))
            print(f"    {tag:6} {kind:4} {prov:16} {len(xs):2}  {med([x['think'] for x in xs])!s:>6}  {med([x['llm_first'] for x in xs])!s:>7}"
                  f"  {med([x['first_chunk'] for x in xs])!s:>6}  {med([x['first_sound'] for x in xs])!s:>5}", flush=True)
    print(f"  估算花费 ${usd:.4f}", flush=True)
    after_text = [x for x in rows if x["tag"] == "after" and x["kind"] == "text"]
    check(after_text and all(x["provider"] == "fastllm" for x in after_text), "after：不看画面的问话都走了快模型")
    check(len(rows) >= 4 * n - 1, f"问了 {len(rows)} / {4 * n} 次都回了")
    out = os.path.join(tempfile.gettempdir(), f"walk_bench_{'mock' if mock else 'real'}_{int(time.time())}.jsonl")
    with open(out, "w", encoding="utf-8") as f:
        for x in rows:
            f.write(json.dumps(x, ensure_ascii=False) + "\n")
    print(f"  明细：{out}", flush=True)


def main():
    global PORT, ASR_PORT, MOCK
    ap = argparse.ArgumentParser()
    ap.add_argument("--real", action="store_true", help="调真 Gemini（花一点钱）")
    ap.add_argument("--loc", action="store_true", help="L：手机定位（假坐标）+ 真 Gemini 联网查地名")
    ap.add_argument("--bench", action="store_true", help="B：回话提速前后对比（默认真模型，约 3 美分）")
    ap.add_argument("--mock", action="store_true", help="B 用假模型")
    ap.add_argument("--bench-n", type=int, default=5)
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--asr-port", type=int, default=ASR_PORT)
    a = ap.parse_args()
    PORT, ASR_PORT = a.port, a.asr_port
    MOCK = f"http://127.0.0.1:{PORT}"
    if a.bench:
        phase_b(a.bench_n, a.mock)
    else:
        (phase_l if a.loc else phase_r if a.real else phase_a)()
    ok = sum(RESULTS)
    print(f"\n结果：{ok}/{len(RESULTS)} 通过", flush=True)
    sys.exit(0 if ok == len(RESULTS) else 1)


if __name__ == "__main__":
    main()
