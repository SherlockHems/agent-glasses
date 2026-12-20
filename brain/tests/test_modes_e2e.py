#!/usr/bin/env python3
"""常驻三态（run.py --resident，core/modes.py）mock 端到端：一个大脑进程里待命 / 场景 / 漫游来回切。

  python3 brain/tests/test_modes_e2e.py            # A（双击唤醒 + 口令切换 + 重启恢复）+ L（待命监听开着）+ W（摘下回待命）
  python3 brain/tests/test_modes_e2e.py --only A   # 只跑 A
  可加 --port / --asr-port / --ctl-port 换测试端口（默认 18861 / 18862 / 18864）

- 假手机：mock_phone.py（--cue 静音底、--echo 外放混进全场、--hud、拍照 1 秒、假 Gemini / 假快模型同端口）；人声用 /_mock/speak
  现场合成：me = 主人（主人声道 -25 dBFS + 全场 -38）。镜腿用 /_mock/press（真的按键事件行，走 KeyDetector + 双击合并器）
- whisper：真跑，大脑自己在 --asr-port 起一台（不起第二台），退出时关；[voice] engine = "mac"（不调豆包）；慢思考用 fake_codex
- 只用自己的端口；结束只按 pid 关自己起的进程组（mock、brain 及其拉起的 whisper-server），从不按端口杀
A：开机待命（两路 /ear/stop、/audio/stop）→ 待命单击 = 拍照快反只送照片 → 双击唤醒（没记录 → 场景）→「诺娃，出去走走」→ 漫游
   → 双击 → 待命 → 双击 → 回漫游（上次的）→「诺娃，帮我听着」→ 场景 →「诺娃，换成情商模式」→ 场景 + eq（不重启场景）→「诺娃，关掉吧」→ 待命
   （句子挑的是 mock 的 Eddy 合成声转得出来的说法；口令解析本身由 tests/test_modes.py 覆盖，这里测的是切换管道）
   每次切换查：旧模式的循环线程退干净、新模式的在、whisper-server 子进程数不变；最后切到漫游再重启大脑 → 回到漫游
W：摘下回待命（wear_standby_s 测试缩到 8 秒）：摘下 4 秒戴回 = 不动；摘下满 8 秒 → 待命；戴回不自己醒；双击回原模式
L：[modes] standby_listen = true：开机只关全场声道；待命里说没名字的话 → 丢掉（日志不记原文）；「诺娃，帮我听着」→ 场景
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
OPEN = urllib.request.build_opener(urllib.request.ProxyHandler({}))
RESULTS = []
P = {"port": 18861, "asr": 18862, "ctl": 18864}
SCENE_LOOPS = ("L0", "asr", "owner_asr", "partial_asr", "sentinel", "ticker")
WALK_LOOPS = ("walk-listen", "walk-owner", "walk-other", "walk-brain", "walk-voice", "walk-status", "walk-photo")


def mock_url():
    return f"http://127.0.0.1:{P['port']}"


def http(method, url, timeout=10):
    req = urllib.request.Request(url, method=method, data=b"" if method == "POST" else None)
    with OPEN.open(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def mock(method, path, timeout=10):
    return http(method, mock_url() + path, timeout)


def ctl(method, path, timeout=70):
    return http(method, f"http://127.0.0.1:{P['ctl']}{path}", timeout)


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


def speak(text):
    o = mock("POST", "/_mock/speak?" + urllib.parse.urlencode({"who": "me", "text": text}), timeout=30)
    print(f"    [主人] {text}（{o['seconds']} 秒）", flush=True)
    return o


def press(ms=120):
    return mock("POST", f"/_mock/press?ms={ms}")


def double_press(gap_s=0.25):
    press(110)
    time.sleep(0.11 + gap_s)
    press(110)


class Rig:
    def __init__(self, name, modes_extra="", state=None):
        self.name = name
        self.tmp = tempfile.mkdtemp(prefix=f"brain-modes-{name}-")
        self.logs = os.path.join(self.tmp, "logs")
        self.day = os.path.join(self.logs, _dt.date.today().isoformat())
        self.state = state or os.path.join(self.tmp, "modes.json")
        self.mock_log = open(os.path.join(self.tmp, "mock.log"), "w")
        self.mock = subprocess.Popen([sys.executable, os.path.join(HERE, "mock_phone.py"), "--port", str(P["port"]), "--cue",
                                      "--echo", "--hud", "--wear", "on", "--photo-delay", "1.0", "--fake-gemini"],
                                     stdout=self.mock_log, stderr=subprocess.STDOUT, start_new_session=True)
        if not wait_for(lambda: mock("GET", "/status", 2).get("app") == "mock_phone", 15, 0.25):
            raise SystemExit(f"mock 起不来（端口 {P['port']} 被占？）")
        self.cfg = os.path.join(self.tmp, "config.toml")
        fake_codex = os.path.join(HERE, "fake_codex.py")
        with open(self.cfg, "w", encoding="utf-8") as f:
            f.write(f'''
[phone]
url = "{mock_url()}"
[asr]
server_port = {P["asr"]}
aux_server_port = 0
[gemini]
endpoint = "{mock_url()}/v1beta"
proxy = ""
[fastllm]
base_url = "{mock_url()}"
model = "fast-model"
extra_body = {{thinking = {{type = "disabled"}}}}
extra_body_think = {{thinking = {{type = "enabled"}}}}
[fast]
photo_timeout_ms = 4000
[slow]
codex = "{fake_codex}"
timeout_s = 30
[voice]
engine = "mac"
[store]
logs_dir = "{self.logs}"
save_audio = false
[pack]
ctl_port = 0
[modes]
ctl_port = {P["ctl"]}
state_file = "{self.state}"
notice_hold_s = 0
{modes_extra}
[walk]
name = "Nova"
name_alias = ["诺娃"]
place_source = "config"
place = ""
amap = false
nearby = false
photo_interval_s = 3
idle_chat_s = 600
min_gap_s = 60
''')
        self.env = dict(os.environ, GEMINI_API_KEY="fake-key-for-mock", FASTLLM_API_KEY="fake-ds-key-for-mock",
                        FAKE_CODEX_LOG=os.path.join(self.tmp, "codex_calls.jsonl"), FAKE_CODEX_DELAY="1.0")
        self.brain = None
        self.start_brain()

    def start_brain(self):
        self.brain_log = os.path.join(self.tmp, f"brain-{int(time.time())}.out")
        self.brain = subprocess.Popen([sys.executable, os.path.join(BRAIN, "run.py"), "--config", self.cfg, "--resident"],
                                      stdout=open(self.brain_log, "w"), stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                      env=self.env, start_new_session=True)
        print(f"  mock pid {self.mock.pid}，brain pid {self.brain.pid}，日志 {self.tmp}", flush=True)
        if not wait_for(lambda: "READY（常驻三态" in open(self.brain_log, encoding="utf-8").read(), 120):
            print(open(self.brain_log, encoding="utf-8").read()[-3000:])
            self.close()
            raise SystemExit("brain 没就绪")

    def stop_brain(self):
        p = self.brain
        if p and p.poll() is None:
            try:
                os.killpg(p.pid, signal.SIGTERM)
                p.wait(40)
            except subprocess.TimeoutExpired:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def close(self):
        self.stop_brain()
        p = self.mock
        if p and p.poll() is None:
            try:
                os.killpg(p.pid, signal.SIGTERM)
                p.wait(10)
            except (subprocess.TimeoutExpired, ProcessLookupError):
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        self.mock_log.close()

    def status(self):
        return ctl("GET", "/mode")

    def whisper_children(self):
        out = subprocess.run(["pgrep", "-P", str(self.brain.pid)], capture_output=True, text=True).stdout.split()
        names = []
        for pid in out:
            cmd = subprocess.run(["ps", "-o", "command=", "-p", pid], capture_output=True, text=True).stdout.strip()
            if "whisper" in cmd:
                names.append(pid)
        return names

    def traffic(self, path):
        t = mock("GET", "/_mock/traffic").get("traffic", {}).get("usb", {}).get("paths", {})
        return (t.get(path) or [0])[0]

    def rows(self, name, typ=None):
        p = os.path.join(self.day, name)
        if not os.path.exists(p):
            return []
        with open(p, encoding="utf-8") as f:
            out = [json.loads(x) for x in f if x.strip()]
        return [r for r in out if typ is None or r.get("type") == typ]

    def log_text(self):
        return open(self.brain_log, encoding="utf-8").read()


def wait_mode(r, mode, timeout=40):
    return wait_for(lambda: (lambda s: s if s["mode"] == mode and not s.get("applying") else None)(r.status()), timeout, 0.4)


def loops_check(r, st, mode, wh0):
    th = set(st.get("threads") or [])
    scene_on = sorted(x for x in SCENE_LOOPS if x in th)
    walk_on = sorted(x for x in WALK_LOOPS if x in th)
    if mode == "scene":
        check(len(scene_on) >= 4 and not walk_on, f"场景线程在（{scene_on}），漫游线程没有残留（{walk_on}）")
    elif mode == "walk":
        check(len(walk_on) >= 5 and not scene_on, f"漫游线程在（{walk_on}），场景线程没有残留（{scene_on}）")
    else:
        check(not scene_on and not walk_on, f"待命：场景 / 漫游线程都退干净了（{scene_on + walk_on or '无'}）")
    check(not st.get("residual"), f"切换报告里没有没退干净的线程（{st.get('residual')}）")
    wh = r.whisper_children()
    check(len(wh) == len(wh0), f"whisper-server 子进程数不变（{len(wh0)} → {len(wh)}）")


def voice_switch(r, text, mode, wh0, timeout=45):
    vs0 = r.status()["stats"].get("voice_switch", 0)
    t0 = time.time()
    speak(text)
    st = wait_for(lambda: (lambda s: s if s["mode"] == mode and not s.get("applying")
                           and s["stats"].get("voice_switch", 0) > vs0 else None)(r.status()), timeout, 0.4)
    v = [x for x in r.rows("modes.jsonl", "voice") if x.get("result") == "switch"]
    heard = v[-1]["text"] if v else "?"
    check(st, f"「{text}」→ {mode}（{time.time() - t0:.1f} 秒；转写「{heard}」，来自 {v[-1]['src'] if v else '?'}）")
    if st:
        time.sleep(1.0)
        loops_check(r, r.status(), mode, wh0)
    time.sleep(3.2)        # 口令冷却 3 秒
    return st


def phase_a():
    print("\n========== A 双击唤醒 + 口令切换 + 重启恢复 ==========", flush=True)
    r = Rig("A")
    try:
        st = r.status()
        check(st["mode"] == "standby", f"开机 = 待命（{st['mode']}）")
        check(r.traffic("/ear/stop") >= 1 and r.traffic("/audio/stop") >= 1,
              f"待命关两路麦克风：发了 /ear/stop {r.traffic('/ear/stop')} 次、/audio/stop {r.traffic('/audio/stop')} 次"
              f"（mock 没这两条路由、回 404，声音照流；真 App 有，scene 摘下关麦用的同一对）")
        wh0 = r.whisper_children()
        check(len(wh0) == 1, f"大脑拉起 1 台 whisper-server（{wh0}）")
        loops_check(r, st, "standby", wh0)

        # ---- 待命单击：拍照快反，只送照片
        t0 = time.time()
        press(130)
        fast = wait_for(lambda: [x for x in r.rows("decisions.jsonl", "fast") if x.get("fast_output") is not None
                                 or x.get("errors")], 30)
        rec = fast[-1] if fast else {}
        check(fast and (rec.get("trigger") or {}).get("no_audio") and rec.get("audio_source") == "无（麦克风关着）",
              f"待命单击 → 快反只送照片（audio_source={rec.get('audio_source')}，照片 {rec.get('photo_bytes')} 字节）")
        ctx = ((rec.get("fast_input") or {}).get("context") or "")
        check("麦克风关着" in ctx and not [e for e in rec.get("errors") or [] if "声音" in e or "音频" in e],
              "上下文写明没有声音，不算错误")
        sc = [x for x in r.rows("modes.jsonl", "click") if x.get("kind") == "single"]
        d = (sc[-1].get("info") or {}).get("delay_ms") if sc else None
        check(sc and d is not None and 550 <= d <= 900, f"单击因等双击窗口多等了 {d} ms（设定 450 + 150）")
        print(f"    待命单击到出字：{time.time() - t0:.1f} 秒", flush=True)

        # ---- 双击唤醒：没记录 → 场景
        starts0 = r.traffic("/ear/start")
        double_press()
        st = wait_mode(r, "scene", 30)
        dc = [x for x in r.rows("modes.jsonl", "click") if x.get("kind") == "double"]
        check(st, f"待命双击 → 场景（间隔 {(dc[-1].get('info') or {}).get('gap_ms') if dc else '?'} ms，"
                  f"按 {(dc[-1].get('info') or {}).get('gap_by') if dc else '?'} 时钟）")
        check(r.traffic("/ear/start") > starts0, f"唤醒重开麦克风（/ear/start {starts0} → {r.traffic('/ear/start')}）")
        time.sleep(4)          # 场景先拉几秒（L0 估底噪）
        loops_check(r, r.status(), "scene", wh0)
        hist = mock("GET", "/_mock/display").get("history") or []
        shown = [h.get("shown") or "" for h in hist]
        check(any("【场景】" in s for s in shown), "镜片短提示【场景】")
        check(not any("场景模式开" in s for s in shown), "场景自己的「场景模式开」提示被模式总管的代替了")

        # ---- 叫名字 → 漫游
        voice_switch(r, "诺娃，出去走走", "walk", wh0)
        check(any("【漫游】" in (h.get("shown") or "") for h in mock("GET", "/_mock/display").get("history") or []),
              "镜片短提示【漫游】")

        # ---- 双击 → 待命；再双击 → 回漫游（上次的）
        stops0 = r.traffic("/ear/stop")
        double_press()
        st = wait_mode(r, "standby", 30)
        check(st, "漫游里双击 → 待命")
        check(r.traffic("/ear/stop") > stops0, "回待命关了麦克风")
        if st:
            loops_check(r, st, "standby", wh0)
        time.sleep(1)
        double_press()
        st = wait_mode(r, "walk", 30)
        check(st, f"待命双击 → 回到上次的漫游（wake_target={st and st.get('wake_target')}）")
        if st:
            time.sleep(3)
            loops_check(r, r.status(), "walk", wh0)
        time.sleep(3.2)

        # ---- 漫游里叫名字 → 场景 → 情商模式 → 休息
        voice_switch(r, "诺娃，帮我听着", "scene", wh0)
        time.sleep(2)
        hist_n = len(r.status().get("history") or [])
        voice_switch(r, "诺娃，换成情商模式", "scene", wh0)
        st = r.status()
        h = (st.get("history") or [])[-1] if st.get("history") else {}
        check(st.get("pack") == "eq" and h.get("from") == "scene" and h.get("pack") == "eq",
              f"情商模式 = 场景里只换 eq 包、不重启场景（pack={st.get('pack')}，切换 {h}，历史 {hist_n} 条）")
        voice_switch(r, "诺娃，关掉吧", "standby", wh0)

        # ---- 状态文件 + 重启回到上次的模式
        with open(r.state, encoding="utf-8") as f:
            sf = json.load(f)
        check(sf.get("mode") == "standby" and sf.get("last_awake") == "scene" and sf.get("pack") == "eq",
              f"状态文件：{ {k: sf.get(k) for k in ('mode', 'last_awake', 'pack')} }")
        o = ctl("POST", "/mode?to=walk")
        check(o.get("ok") and o.get("mode") == "walk", f"控制口切到漫游（{o.get('ms')} ms）")
        print("    重启大脑…", flush=True)
        r.stop_brain()
        check(not r.whisper_children() if r.brain.poll() is not None else False, "旧大脑退出（whisper 一起关了）")
        r.start_brain()
        st = wait_mode(r, "walk", 60)
        check(st, "重启后回到上次的模式（漫游）")
        wh0 = r.whisper_children()
        if st:
            time.sleep(3)
            loops_check(r, r.status(), "walk", wh0)
        o = ctl("POST", "/mode?to=standby")
        check(o.get("ok") and o.get("mode") == "standby", "控制口回待命")
        c = r.status()["stats"]
        print(f"    统计：{c}", flush=True)
    finally:
        r.close()


def phase_l():
    print("\n========== L 待命监听（standby_listen = true）==========", flush=True)
    r = Rig("L", modes_extra="standby_listen = true")
    try:
        st = r.status()
        check(st["mode"] == "standby" and st.get("listener") is not None, f"开机待命 + 监听开着（{st.get('listener')}）")
        check(r.traffic("/ear/stop") >= 1 and r.traffic("/audio/stop") == 0,
              f"只关全场声道、主人声道留着（/ear/stop {r.traffic('/ear/stop')}、/audio/stop {r.traffic('/audio/stop')}）")
        time.sleep(1)
        speak("今天天气还不错，我们晚点再说")
        time.sleep(7)
        lst = r.status().get("listener") or {}
        check(lst.get("utts", 0) >= 1 and r.status()["mode"] == "standby",
              f"没叫名字的话：断句转写后丢掉，不切（{lst}）")
        check("天气还不错" not in r.log_text() and not [x for x in r.rows("modes.jsonl", "voice") if "天气" in (x.get("text") or "")],
              "没名字的句子不记原文")
        t0 = time.time()
        speak("诺娃，帮我听着")
        st = wait_mode(r, "scene", 30)
        v = [x for x in r.rows("modes.jsonl", "voice") if x.get("result") == "switch"]
        check(st, f"待命里「诺娃，帮我听着」→ 场景（{time.time() - t0:.1f} 秒，转写「{v[-1]['text'] if v else '?'}」）")
        check(st and st.get("listener") is None, "唤醒后待命监听关了")
        o = ctl("POST", "/mode?to=standby")
        check(o.get("ok") and r.status().get("listener") is not None, "回待命监听重新开")
        lst = r.status().get("listener") or {}
        print(f"    监听统计：{lst}", flush=True)
    finally:
        r.close()


def phase_w():
    print("\n========== W 摘下回待命（wear_standby_s = 8，测试缩短；线上默认 180）==========", flush=True)
    r = Rig("W", modes_extra="wear_standby_s = 8")
    try:
        o = ctl("POST", "/mode?to=walk")
        check(o.get("ok") and o.get("mode") == "walk", "控制口唤醒到漫游")
        time.sleep(3.5)
        mock("POST", "/_mock/wear?on=0")
        time.sleep(4)
        mock("POST", "/_mock/wear?on=1")
        time.sleep(6)
        check(r.status()["mode"] == "walk", "摘下 4 秒又戴回：还在漫游（不回待命，漫游自己暂停 / 恢复）")
        stops0 = r.traffic("/ear/stop")
        t0 = time.time()
        mock("POST", "/_mock/wear?on=0")
        st = wait_mode(r, "standby", 30)
        check(st and 7 <= time.time() - t0 <= 16, f"摘下 {time.time() - t0:.1f} 秒 → 回待命（门槛 8 秒 + 每 2 秒看一次）")
        check(r.traffic("/ear/stop") > stops0, "回待命关了麦克风")
        if st:
            loops_check(r, st, "standby", r.whisper_children())
        mock("POST", "/_mock/wear?on=1")
        time.sleep(6)
        check(r.status()["mode"] == "standby", "戴回不自己醒（要双击）")
        double_press()
        st = wait_mode(r, "walk", 30)
        check(st, "双击 → 回到摘下前的漫游")
        w = [x for x in r.rows("modes.jsonl") if x.get("src") == "wear"]
        check(w, f"modes.jsonl 记了摘下回待命（{len(w)} 条）")
    finally:
        r.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", choices=["A", "L", "W"])
    ap.add_argument("--port", type=int, default=P["port"])
    ap.add_argument("--asr-port", type=int, default=P["asr"])
    ap.add_argument("--ctl-port", type=int, default=P["ctl"])
    a = ap.parse_args()
    P.update(port=a.port, asr=a.asr_port, ctl=a.ctl_port)
    t0 = time.time()
    if a.only in (None, "A"):
        phase_a()
    if a.only in (None, "L"):
        phase_l()
    if a.only in (None, "W"):
        phase_w()
    ok = sum(RESULTS)
    print(f"\n结果：{ok}/{len(RESULTS)} 通过（{time.time() - t0:.0f} 秒）", flush=True)
    return 0 if ok == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
