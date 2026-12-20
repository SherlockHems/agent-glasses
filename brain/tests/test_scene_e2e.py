#!/usr/bin/env python3
"""场景模式mock 端到端：起假手机 + 起 run.py，全程不花钱。

  python3 brain/tests/test_scene_e2e.py            # A 通用场景 + B 会议场景（本机）+ C 实时化
  python3 brain/tests/test_scene_e2e.py --only A

- 假手机：mock_phone.py（8792），两路对话音频（tests/make_dialog.py 用 Mac say 合成：对方 / 我 两个声音，主人声道只有「我」），
  /status 带 glass_dev.head，照片可切「相似 / 不同」，同端口带一个假 Gemini（哨兵判断 + 快反回固定 JSON）
- codex：tests/fake_codex.py（config slow.codex 指过去）
- whisper：真跑，自己在 8797 起 whisper-server、跑完关掉（不碰常驻大脑的 8796）
A 通用：长按开场景 → 放对话 → L0 按停顿断句转写（我 / 对方）→ 对方每句流式提词（假 Gemini 流式，问句出提词、其余跳过）
       → 提词上镜（不念）+ 各段延迟打点 → 哨兵只管指令词（口头指令快反）→ 中途短按镜腿 → 慢思考定时轮（photo_policy
       改拍照间隔）→ 转头提前拍（头稳再拍）→ 照片去重 → 长按关场景 → codex 小结
B 会议（meeting_external=false）：长按开 → 主人说「开始会议模式」→ 镜片提示只本机 → 对方提问只记录、不调外部模型
       → 短按给本机回应 → 主人说「结束场景」→ 关场景 → 本机统计版小结
C 实时化：眼镜没 TTS（--say-fail）、外放会被录进全场声道（--echo）→ 开场景念的「场景模式开了」不进转写（回声屏蔽）
       → 摘下眼镜 → 暂停（不拍、不转写）→ 戴回 → 恢复并念「场景继续」→ 晃头时转头：等头稳再拍 → 拍糊补拍
       → 放对话：主人说「开始会议模式」（默认 meeting_external=true）→ 会议里照样提词 → 主人说「结束场景」
K 跟读滚动 KTV（--only K）：对方一句 7 秒的长问题 → 说话中渐进转写出读局暗字（◇像要问 / 策略）→ 对方一停
       开头上镜（说完→第一行）→ 测试按镜片上的行用 Mac say（Eddy，约 4.2 字/秒）实时叠进主人声道「念」→ 续写追加、说完的行滚走、
       已显示的字一字不改（逐帧核对）→ 主人停 2 秒收住（pause）→ 对方再问一句 → 新一轮 → 主人念一行、对方插话 → 收住（other）。
       K1 老写法（现网 App）、K2 roll（mock 模拟 GlassPhone 0.6.0 + GlassEar 0.4.0）；第二台 whisper 在 8794（对齐用）
D 底噪 -50 dBFS：全场声道一直垫着屋里底噪（--ear-noise）→ 只有底噪时不出句子 → 放对话 B：
       Silero 按停顿截句（没有 8 秒强切）、transcript 带门槛 / 底噪 / 人声秒数、口令经主人声道核实后照常切会议 / 关场景
"""
import argparse
import collections
import datetime as _dt
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request

import fx  # noqa: E402
HERE = os.path.dirname(os.path.abspath(__file__))
BRAIN = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import make_dialog  # noqa: E402

PORT = 8792
ASR_PORT = 8797
AUX_PORT = 8794          # D 里起的第二台 whisper-server（别碰常驻大脑的 8796 / 8795）
MOCK = f"http://127.0.0.1:{PORT}"
OPEN = urllib.request.build_opener(urllib.request.ProxyHandler({}))
RESULTS = []


def http(method, path, timeout=10):
    req = urllib.request.Request(MOCK + path, method=method, data=b"" if method == "POST" else None)
    with OPEN.open(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def check(cond, msg):
    RESULTS.append(bool(cond))
    print(("  ✓ " if cond else "  ✗ ") + msg, flush=True)
    return bool(cond)


def wait_for(pred, timeout, step=0.5):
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


def jl(path):
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return [json.loads(x) for x in f if x.strip()]


def write_config(path, logs, extra="", scene_extra="", asr_extra="", ktv=False, ktv_extra=""):
    fake = os.path.join(HERE, "fake_codex.py")
    with open(path, "w", encoding="utf-8") as f:
        f.write(f'''
[phone]
url = "{MOCK}"
[asr]
server_port = {ASR_PORT}
{asr_extra or "aux_server_port = 0"}
[gemini]
endpoint = "{MOCK}/v1beta"
proxy = ""
[fastllm]
base_url = "{MOCK}"
model = "fast-model"
extra_body = {{thinking = {{type = "disabled"}}}}
extra_body_think = {{thinking = {{type = "enabled"}}}}
[fast]
photo_timeout_ms = 3000
[slow]
codex = "{fake}"
timeout_s = 30
[scene]
chunk_s = 6
slow_interval_s = 20
{scene_extra}
[sentinel]
interval_s = 8
cooldown_s = 15
[store]
logs_dir = "{logs}"
save_audio = false
[ktv]
enable = {"true" if ktv else "false"}
{ktv_extra}
[pack]
ctl_port = 0
{extra}
''')


def kill_own_whisper():
    """只关自己起的 8797（和 D 里第二台 8794）whisper-server（brain 正常退出时会自己关，这里是兜底）。"""
    pids = []
    for port in (ASR_PORT, AUX_PORT):
        try:
            pids += subprocess.run(["pgrep", "-f", f"whisper-server.*--port {port}"], capture_output=True, text=True).stdout.split()
        except OSError:
            return
    for pid in pids:
        try:
            os.kill(int(pid), signal.SIGTERM)
            print(f"  （兜底关掉自己起的 whisper-server pid {pid}）")
        except (ProcessLookupError, ValueError):
            pass


class Rig:
    def __init__(self, name, dialog, head="ok", photo_mode="similar", mock_args=(), scene_extra="", extra="", asr_extra="",
                 ktv=False, ktv_extra=""):
        # ktv=False：A～E 测的是 [ktv] enable=false 的退路（= 一次性提词）；K 段开 KTV
        self.name = name
        self.tmp = tempfile.mkdtemp(prefix=f"brain-scene-{name}-")
        self.logs = os.path.join(self.tmp, "logs")
        self.day = os.path.join(self.logs, _dt.date.today().isoformat())
        self.codex_log = os.path.join(self.tmp, "codex_calls.jsonl")
        paths = make_dialog.build(dialog, make_dialog.DIALOGS[dialog])
        self.mock_log = open(os.path.join(self.tmp, "mock.log"), "w")
        self.mock = subprocess.Popen([sys.executable, os.path.join(HERE, "mock_phone.py"), "--port", str(PORT),
                                      "--audio", paths["_ear.wav"], "--owner-audio", paths["_owner.wav"], "--cue",
                                      "--photo-delay", "0.6", "--head", head, "--photo-mode", photo_mode, "--fake-gemini",
                                      *mock_args],
                                     stdout=self.mock_log, stderr=subprocess.STDOUT, start_new_session=True)
        if not wait_for(lambda: http("GET", "/status", 2).get("app") == "mock_phone", 15, 0.25):
            raise SystemExit(f"mock 起不来（端口 {PORT} 被占？）")
        self.cfg = os.path.join(self.tmp, "config.toml")
        write_config(self.cfg, self.logs, extra=extra, scene_extra=scene_extra, asr_extra=asr_extra, ktv=ktv, ktv_extra=ktv_extra)
        env = dict(os.environ, GEMINI_API_KEY="fake-key-for-mock", FASTLLM_API_KEY="fake-ds-key-for-mock",
                   FAKE_CODEX_LOG=self.codex_log, FAKE_CODEX_DELAY="1.5",
                   FAKE_CODEX_INTERVAL="7")
        self.brain_log = os.path.join(self.tmp, "brain.out")
        self.brain = subprocess.Popen([sys.executable, os.path.join(BRAIN, "run.py"), "--config", self.cfg],
                                      stdout=open(self.brain_log, "w"), stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                      env=env, start_new_session=True)
        if not wait_for(lambda: "READY" in open(self.brain_log, encoding="utf-8").read(), 90):
            print(open(self.brain_log, encoding="utf-8").read()[-3000:])
            raise SystemExit("brain 没就绪")
        time.sleep(3)          # 龙头先拉几轮

    def decisions(self, typ=None):
        d = jl(os.path.join(self.day, "decisions.jsonl"))
        return [x for x in d if typ is None or x.get("type") == typ]

    def last_photo_t(self):
        ps = self.decisions("photo")
        return _dt.datetime.fromisoformat(ps[-1]["at"]).timestamp() if ps else 0.0

    def transcript(self):
        return jl(os.path.join(self.day, "transcript.jsonl"))

    def display(self):
        return http("GET", "/_mock/display")

    def press(self, ms):
        http("POST", f"/_mock/press?ms={ms}")

    def close(self):
        for p in (self.brain, self.mock):
            if p and p.poll() is None:
                os.killpg(p.pid, signal.SIGTERM)
                try:
                    p.wait(20)
                except subprocess.TimeoutExpired:
                    os.killpg(p.pid, signal.SIGKILL)
        kill_own_whisper()
        log = open(self.brain_log, encoding="utf-8").read()
        check("Traceback" not in log, f"brain 日志里没有异常堆栈（{self.brain_log}）")


def phase_a():
    print("\n========== A 通用场景 ==========", flush=True)
    r = Rig("A", "dialog_a")
    try:
        r.press(2300)
        ok = wait_for(lambda: any(h["shown"] == "场景模式开" for h in r.display()["history"]), 10)
        check(ok, "长按 → 镜片「场景模式开」")
        time.sleep(1.5)
        cue = http("POST", "/_mock/cue")
        t_cue = time.time()
        print(f"  放对话（{cue['seconds']:.0f} 秒）", flush=True)
        time.sleep(9)
        wait_for(lambda: time.time() - r.last_photo_t() >= 5.5, 10, 0.2)   # 离上一张够 photo_min_gap_s，转头才会提前拍
        http("POST", "/_mock/head?turn=1&deg=42")          # 转头 → 等头稳 → 提前拍一张
        print("  转头一次", flush=True)
        time.sleep(max(0, t_cue + 27 - time.time()))
        n_fast0 = len(r.decisions("fast"))
        r.press(250)                                        # 场景里短按：照常必须回应
        print("  短按一次", flush=True)
        wait_for(lambda: any((d.get("trigger") or {}).get("kind") == "short_press" for d in r.decisions("fast")), 20)
        http("POST", "/_mock/photo?mode=different")         # 之后画面变了 → 不该判重复
        print("  照片改成「每张都不一样」", flush=True)
        time.sleep(max(0, t_cue + cue["seconds"] + 14 - time.time()))
        r.press(2300)
        ok = wait_for(lambda: any(d.get("action") == "off" for d in r.decisions("scene")), 15)
        check(ok, "长按 → 场景关")
        summ = wait_for(lambda: r.decisions("scene_summary"), 40)

        # ---------------- 检查
        rows = r.transcript()
        print(f"  转写 {len(rows)} 句：")
        for x in rows:
            print(f"    [{x['speaker']}] {x['text']}  (owner_dbfs={x.get('owner_dbfs')} ratio={x.get('owner_ratio')})")
        check(len(rows) >= 8, f"transcript.jsonl 写了 {len(rows)} 句")
        check(all({"t", "speaker", "text", "src", "at"} <= set(x) for x in rows), "每行都有 t / speaker / text / src / at")
        me = [x for x in rows if x["speaker"] == "我"]
        other = [x for x in rows if x["speaker"] == "对方"]
        check(me and other, f"说话人：我 {len(me)} 句，对方 {len(other)} 句")
        check(any("看看" in x["text"] for x in me), "「帮我看看…」标成「我」")
        check(any("估值" in x["text"] for x in other), "「…估值…」有标成「对方」的")
        texts = [x["text"] for x in rows]
        check(len(texts) == len(set(texts)), "没有重复的句子（切块留尾不重复）")

        sents = r.decisions("sentinel")
        print(f"  哨兵判断 {len(sents)} 次：")
        for d in sents:
            print(f"    {d['at'][11:19]} {d['why']:5s} {d['decision']:9s} via={d['via']:8s} {d.get('reason')}  "
                  f"命中={[h['rule'] for h in d.get('hits', [])]}")
        rules = {h["rule"] for d in sents for h in d.get("hits", [])}
        check({"question", "command"} <= rules, f"规则命中种类：{sorted(rules)}")
        check(any(d["decision"] == "intervene" and d["via"] == "rule" for d in sents), "主人指令词直接介入（不过模型）")
        check(any(d["via"] == "prompter" for d in sents), "对方提问 / 连续说交给提词（哨兵只记录 via=prompter）")
        check(not any(d["via"] == "llm" for d in sents), "提词开着时哨兵不再调快模型判断")

        prompts = r.decisions("prompt")
        print(f"  提词判断 {len(prompts)} 次：")
        for d in prompts:
            print(f"    {d['at'][11:19]} {d['result']:10s} {' / '.join(d.get('lines') or []) or d.get('reason', '')}"
                  f"  ← {d.get('heard', '')[:24]}  {d.get('lat_ms')}")
        shown = [d for d in prompts if d["result"] == "prompt"]
        check(shown, f"对方的问句出了提词（{len(shown)} 次）")
        check(any(d["result"] == "skip" for d in prompts), "不值得提示的句子模型说「跳过」，不上镜")
        check(all(d.get("speaker") in ("对方", "?") for d in prompts), "只有「对方」的话进提词")
        disp = r.display()
        lens = [h for h in disp["history"] if "替身先问清" in (h.get("payload") or {}).get("fast", "")]
        check(lens and lens[-1]["payload"]["fast"] == "替身先问清\n估值按什么口径算",
              f"提词两行上了镜片快反区（模型吐的「提词：」标签行去掉了：{lens and lens[-1]['payload']['fast']!r}）")
        check(not any("提词：" in (h.get("payload") or {}).get("fast", "") for h in disp["history"]), "镜片上从没出现「提词：」标签")
        check(lens and all(h["payload"].get("slow") == "" for h in lens), "提词上镜时清掉慢区（旧快反的更正不挂在提词下面）")
        says = [x["text"] for x in disp["says"]]
        check(not any("替身先问清" in x for x in says), "提词只显示、不朗读")
        keys = ("t_speech_end", "t_cut", "t_asr_done", "t_llm_sent", "t_llm_first_token", "t_first_display_sent", "t_display_done")
        check(shown and all(k in shown[0]["t"] for k in keys), "提词记了 7 个时刻（说完 → 截句 → 转写 → 发请求 → 首字 → 上镜 → 推完）")
        lat = sorted(d["lat_ms"]["speech_end→first_display"] for d in shown if "speech_end→first_display" in d.get("lat_ms", {}))
        if lat:
            print(f"  说完 → 提词上镜（mock：真 whisper + 假快模型首字 0.25 秒）：{lat} ms")
        check(lat and lat[len(lat) // 2] <= 3000, f"mock 下说完到上镜 p50 {lat and lat[len(lat) // 2]} ms ≤ 3000")
        rep_out = subprocess.run([sys.executable, os.path.join(BRAIN, "tools", "latency_report.py"), "--logs-dir", r.logs],
                                 capture_output=True, text=True)
        print("  " + rep_out.stdout.replace("\n", "\n  ").rstrip())
        check(rep_out.returncode == 0 and "speech_end→first_display" in rep_out.stdout, "tools/latency_report.py 能出各段 p50 / p90")

        fasts = r.decisions("fast")
        kinds = [(d.get("trigger") or {}).get("kind") for d in fasts]
        print(f"  快反 {len(fasts)} 次：{kinds}")
        fv = [d for d in fasts if (d.get("trigger") or {}).get("kind") == "voice_command"]
        check(fv and fv[0]["fast_output"]["show"] and fv[0].get("say_result", {}).get("ok"), "口头指令 → 快反上镜并念出")
        fp = [d for d in fasts if (d.get("trigger") or {}).get("kind") == "short_press"]
        check(fp and fp[0]["fast_output"]["show"] == ["替身快反"] and fp[0].get("say_result", {}).get("ok"),
              "场景里短按：照常回应并念出")
        check(fp and (fp[0].get("audio_source") or "").startswith("tap"), "短按仍走单次快反路径（龙头取 60 秒重转）")
        check("替身快反" in says and "替身口头回应" in says, f"念过：{says}")
        check("场景模式开了" in says and "场景模式关了" in says, "场景开 / 关都念出来了")

        ticks = r.decisions("slow_tick")
        print(f"  慢思考定时轮 {len(ticks)} 次：{[(t['action'], t.get('reason') or t.get('photo')) for t in ticks]}")
        check(any(t["action"] == "submitted" for t in ticks), "定时轮交给慢思考了")
        slows = [d for d in r.decisions("slow") if d.get("round") == "tick"]
        check(slows and slows[0].get("result", {}).get("photo_policy"), "定时轮回了带 photo_policy 的指挥单")
        pols = r.decisions("photo_policy")
        check(pols and pols[0]["applied"]["interval_s"] == 7, f"拍照策略生效：{[p['applied'] for p in pols][:2]}")
        calls = jl(r.codex_log)
        check(any(c["tick"] and c["image"] for c in calls), "定时轮附了最新照片")

        photos = r.decisions("photo")
        print(f"  拍照 {len(photos)} 次：{[(p['reason'], p.get('dist_to_sent'), p.get('dup')) for p in photos]}")
        reasons = {p["reason"] for p in photos}
        check({"first", "head_turn", "interval"} <= reasons, f"拍照原因：{sorted(reasons)}")
        check(any(p.get("dup") for p in photos), "相似照片判重复（只存档不送模型）")
        check(any(p.get("dup") is False and p.get("dist_to_sent") is not None for p in photos), "画面变了的照片不判重复")
        ivs = [p for p in photos if p["reason"] == "interval" and p.get("policy") == "7s"]
        check(ivs, "按新策略每 7 秒拍")
        check(disp["photo"]["max_inflight"] == 1, f"拍照串行（mock 最大并发 {disp['photo']['max_inflight']}）")
        gem = disp["gemini"]
        gk = [(g["kind"], g["with_image"]) for g in gem]
        print(f"  假 Gemini 调用 {len(gem)} 次：{gk}")
        check(any(k == "prompter" and not img for k, img in gk), "提词是纯文字流式调用（不带照片）")
        hp = [p for p in photos if p["reason"] == "head_turn"]
        check(hp and (hp[0].get("head_wait") or {}).get("ok"), f"转头拍照先等头稳：{hp and hp[0].get('head_wait')}")

        check(summ, "关场景后出了小结")
        if summ:
            p = os.path.join(r.logs, summ[0]["path"])
            body = open(p, encoding="utf-8").read() if os.path.exists(p) else ""
            check(summ[0]["via"] == "codex" and "替身小结" in body and "附：文字记录" in body,
                  f"小结 {summ[0]['path']}（{summ[0]['via']}，{len(body)} 字）")
            check(os.path.basename(os.path.dirname(p)) == "scene_summaries", "小结存在 scene_summaries/<开始时间>.md")
        off = [d for d in r.decisions("scene") if d.get("action") == "off"][0]
        print(f"  场景统计：{off.get('stats')}  拍照：{off.get('camera')}")
    finally:
        r.close()


def phase_b():
    print("\n========== B 会议场景（口头切换 + 隐私护栏）==========", flush=True)
    r = Rig("B", "dialog_b", head="missing", photo_mode="similar", scene_extra="meeting_external = false")
    try:
        r.press(2300)
        check(wait_for(lambda: any(h["shown"] == "场景模式开" for h in r.display()["history"]), 10), "长按 → 场景模式开")
        time.sleep(1.5)
        n_gem0 = len(r.display()["gemini"])
        http("POST", "/_mock/cue")
        t_cue = time.time()
        sw = wait_for(lambda: [d for d in r.decisions("scene") if d.get("action") == "kind"], 25)
        check(sw and sw[0]["kind"] == "会议", "主人说「开始会议模式」→ 切到会议")
        check(wait_for(lambda: any(h["shown"] == "会议模式：只本机转写" for h in r.display()["history"]), 5),
              "镜片提示「会议模式：只本机转写」")
        t_sw = time.time()
        time.sleep(max(0, t_cue + 13 - time.time()))
        r.press(250)
        lf = wait_for(lambda: [d for d in r.decisions("fast") if d.get("local")], 10)
        check(lf and lf[0]["fast_output"]["show"][0] == "会议模式·只本机", f"会议里短按 → 本机回应：{lf and lf[0]['fast_output']['show']}")
        check("会议模式，只在本机记录" in [x["text"] for x in r.display()["says"]], "本机回应也念了")
        check("会议模式，只在本机转写" in [x["text"] for x in r.display()["says"]], "切到会议模式念出来了")
        off = wait_for(lambda: [d for d in r.decisions("scene") if d.get("action") == "off"], 40)
        check(off and "口头" in off[0]["why"], f"主人说「结束场景」→ 场景关（{off and off[0]['why']}）")
        summ = wait_for(lambda: r.decisions("scene_summary"), 15)
        check(summ and summ[0]["via"] == "local", "会议小结只做本机统计（不调 codex）")
        if summ:
            body = open(os.path.join(r.logs, summ[0]["path"]), encoding="utf-8").read()
            check(any(w in body for w in ("进度", "准备", "周三", "环境")), "小结里有会议内容（文字记录）")
        rows = r.transcript()
        for x in rows:
            print(f"    [{x['speaker']}] {x['text']}")
        sents = [d for d in r.decisions("sentinel") if d.get("kind") == "会议"]
        print(f"  会议里哨兵判断：{[(d['decision'], d['via'], d.get('reason')) for d in sents]}")
        check(all(d["via"] == "rule" for d in sents), "会议里哨兵只走规则")
        gem = [g for g in r.display()["gemini"] if g["t"] >= t_sw]
        check(not gem, f"切到会议后没有调 Gemini（{len(gem)} 次）")
        calls = jl(r.codex_log)
        check(not any(c["t"] >= t_sw for c in calls), "切到会议后没有调 codex")
        photos = r.decisions("photo")
        check(photos, f"照片照常拍、只存档（{len(photos)} 张）")
        head = [ln for ln in open(r.brain_log, encoding="utf-8") if "转头" in ln]
        check(any("没有转头数据" in ln for ln in head), "旧眼镜没有 head 字段：安静降级（只记一行）")
        n_gem = len(r.display()["gemini"])
        print(f"  整段 Gemini 调用 {n_gem - n_gem0} 次")
    finally:
        r.close()


def phase_c():
    print("\n========== C 实时化（回声屏蔽 / 摘下暂停 / 头稳再拍 / 拍糊补拍 / 会议也提词）==========", flush=True)
    r = Rig("C", "dialog_b", head="ok", photo_mode="similar", mock_args=("--echo", "--say-fail"),
            scene_extra="wear_off_s = 4\nwear_on_s = 2")
    try:
        r.press(2300)
        check(wait_for(lambda: any(h["shown"] == "场景模式开" for h in r.display()["history"]), 10), "长按 → 场景模式开")
        check(wait_for(lambda: r.display().get("echo"), 15), "「场景模式开了」经 Mac 合成 + /ear/play 外放，混进了全场声道")
        time.sleep(5)                                   # 外放的声音早该被断句器看到了

        http("POST", "/_mock/wear?on=0")
        t_off = time.time()
        pause = wait_for(lambda: [d for d in r.decisions("scene") if d.get("action") == "pause"], 12)
        check(pause, f"摘下眼镜 {time.time() - t_off:.1f} 秒后场景暂停（wear_off_s=4）")
        check(wait_for(lambda: any(h["shown"] == "已摘下，场景暂停" for h in r.display()["history"]), 3), "镜片「已摘下，场景暂停」")
        n_photo, n_rows, n_gem = len(r.decisions("photo")), len(r.transcript()), len(r.display()["gemini"])
        time.sleep(6)
        check(len(r.decisions("photo")) == n_photo, "暂停期间不拍照")
        check(len(r.transcript()) == n_rows and len(r.display()["gemini"]) == n_gem, "暂停期间不转写、不调模型")
        n_play = len(r.display()["plays"])
        http("POST", "/_mock/wear?on=1")
        t_on = time.time()
        res = wait_for(lambda: [d for d in r.decisions("scene") if d.get("action") == "resume"], 10)
        check(res, f"戴回 {time.time() - t_on:.1f} 秒后场景继续（wear_on_s=2）")
        check(wait_for(lambda: any(h["shown"] == "已戴上，场景继续" for h in r.display()["history"]), 3), "镜片「已戴上，场景继续」")
        check(wait_for(lambda: len(r.display()["plays"]) > n_play, 10), "恢复时念了「场景继续」（外放）")

        time.sleep(6)                                    # 离上一张至少隔 photo_min_gap_s
        t_shake = time.time()
        http("POST", "/_mock/head?shake=1.5&turn=1&deg=40")
        print("  晃头 1.5 秒（同时报一次转头）", flush=True)
        hp = wait_for(lambda: [p for p in r.decisions("photo") if p["reason"] == "head_turn"], 12)
        hw = (hp[0].get("head_wait") or {}) if hp else {}
        print(f"  转头那张：head_wait={hw} 清晰度={hp and hp[0].get('sharp')}", flush=True)
        check(hp and hw.get("ok") and hw.get("waited_ms", 0) >= 300, "转头后等头稳了再拍")
        check(hp and not hp[0].get("blurry") and not hp[0].get("retake"), "头稳后拍的这张是清楚的（没补拍）")
        disp = r.display()
        check(disp["photo"].get("blurry", 0) == 0, "晃动期间没有按快门（mock 没出过模糊照片）")

        http("POST", "/_mock/photo?blur=1")
        print("  下一张照片故意给糊的", flush=True)
        rt = wait_for(lambda: [p for p in r.decisions("photo") if p.get("retake")], 25)
        if rt:
            print(f"  补拍：第一张清晰度 {rt[0]['blurry_first']['sharp']} → 补拍 {rt[0].get('sharp')}", flush=True)
        check(rt and rt[0]["blurry_first"]["sharp"] < 15 and not rt[0]["blurry"], "拍糊了 → 立刻补拍一张，补拍的清楚")
        check(rt and rt[0]["blurry_first"].get("path", "").endswith("-blur.jpg"), "糊照片只存档（文件名带 -blur）")

        http("POST", "/_mock/cue")
        t_cue = time.time()
        print("  放对话：开始会议模式 → 对方提问 → 结束场景", flush=True)
        sw = wait_for(lambda: [d for d in r.decisions("scene") if d.get("action") == "kind"], 25)
        check(sw and sw[0]["kind"] == "会议", "主人说「开始会议模式」→ 切到会议")
        check(wait_for(lambda: any(h["shown"] == "会议模式：会用外部模型" for h in r.display()["history"]), 5),
              "默认 meeting_external=true：镜片提示「会议模式：会用外部模型」")
        off = wait_for(lambda: [d for d in r.decisions("scene") if d.get("action") == "off"], 45)
        check(off, "主人说「结束场景」→ 场景关")
        mp = [d for d in r.decisions("prompt") if d.get("result") == "prompt"]
        sents = [d for d in r.decisions("sentinel") if d.get("kind") == "会议"]
        print(f"  会议里提词：{[(d.get('heard', '')[:16], d.get('lines')) for d in mp]}", flush=True)
        check(mp, "会议里对方提问照样出提词")
        check(not any(d["via"] == "rule" and "会议模式只走规则" in (d.get("reason") or "") for d in sents), "会议没被限制成只本机")

        rows = r.transcript()
        for x in rows:
            print(f"    [{x['speaker']}] {x['text']}  ({x.get('cut')})")
        echo_rows = [x for x in rows if any(w in x["text"] for w in ("场景模式", "场景继续", "会用外部模型"))]
        check(not echo_rows, f"眼镜自己外放的提示没被当成对方的话（{[x['text'] for x in echo_rows]}）")
        check(any("环境什么时候" in x["text"] for x in rows), "对方的话照常转写")
        check(not any(t_off < x["t"] < res[0].get("t", t_on) for x in rows if res) if res else False,
              "暂停期间的声音没有转写")
        offrec = off[0] if off else {}
        seg = offrec.get("segmenter") or {}
        print(f"  断句统计：{seg}  场景统计：{offrec.get('stats')}", flush=True)
        check(seg.get("muted_frames", 0) >= 10, f"回声屏蔽确实屏蔽了外放那几段（{seg.get('muted_frames')} 帧 × 0.1 秒）")
        check(len(r.display().get("echo") or []) >= 2, f"mock 收到外放 {len(r.display().get('echo') or [])} 次")
    finally:
        r.close()


def phase_d():
    print("\n========== D 屋里底噪 -50 dBFS（Silero 按停顿断句 + 主人声道口令核实）==========", flush=True)
    noise = fx.wav_file("room_noise", fx.room_noise())      # 合成的屋里底噪（6 秒，循环）
    r = Rig("D", "dialog_b", head="ok", photo_mode="similar", mock_args=("--ear-noise", noise, "--ear-noise-dbfs", "-50"),
            asr_extra=f"aux_server_port = {AUX_PORT}")          # 顺带测第二台 whisper-server（主人声道另转走它）
    try:
        r.press(2300)
        check(wait_for(lambda: any(h["shown"] == "场景模式开" for h in r.display()["history"]), 10), "长按 → 场景模式开")
        time.sleep(6)                                   # 只有底噪：不该截出句子
        n0 = len(r.transcript())
        check(n0 == 0, f"只有 -50 dBFS 底噪的 6 秒没截出句子（{n0} 句）")
        http("POST", "/_mock/cue")
        print("  放对话（底噪 -50 dBFS 一直垫着）：开始会议模式 → 对方说两句 → 周三之前可以 → 结束场景", flush=True)
        sw = wait_for(lambda: [d for d in r.decisions("scene") if d.get("action") == "kind"], 25)
        check(sw and sw[0]["kind"] == "会议", "底噪里主人说「开始会议模式」→ 切到会议")
        off = wait_for(lambda: [d for d in r.decisions("scene") if d.get("action") == "off"], 45)
        check(off and "口头" in off[0]["why"], f"底噪里主人说「结束场景」→ 场景关（{off and off[0]['why']}）")
        blog = open(r.brain_log, encoding="utf-8").read()
        check("第二台" in blog and f"端口 {AUX_PORT}" in blog, f"第二台 whisper-server（{AUX_PORT}）起来了，主人声道另转走它")
        rows = r.transcript()
        for x in rows:
            print(f"    [{x['speaker']}] {x['text']}  cut={x.get('cut')} vad={x.get('vad')} thr={x.get('thr_dbfs')} "
                  f"floor={x.get('floor_dbfs')} voiced={x.get('voiced_s')}/{x.get('dur_s')}")
        utts = {}
        for x in rows:
            utts.setdefault(x.get("utt"), x)
        cuts = [x.get("cut") for x in utts.values()]
        print(f"  截句原因：{cuts}", flush=True)
        # 对方第一句是 7 秒不停顿的长句（逗号处停不到 0.6 秒），被屏蔽窗切开时按停顿截，没被切开时会在 8 秒内的低谷强切一次
        check(cuts and cuts.count("pause") >= 3 and cuts.count("max") <= 1, f"按停顿截句（pause {cuts.count('pause')} 句，"
              f"max {cuts.count('max')} 句）")
        check(all(x.get("vad") == "silero" for x in rows), "transcript 每行记了人声检测方式（silero）")
        fl = [x["floor_dbfs"] for x in rows if x.get("floor_dbfs") is not None]
        check(fl and all(-55 <= f <= -45 for f in fl), f"transcript 记了底噪估计（{sorted(set(fl))}，应在 -50 附近）")
        check(all(x.get("thr_dbfs") is not None and x.get("voiced_s") and x.get("dur_s") for x in rows),
              "transcript 每行带 thr_dbfs / voiced_s / dur_s")
        # 对方第一句中段会落在眼镜念「会议模式，会用外部模型」+ 1 秒尾巴的回声屏蔽窗里（设计如此，全场声道当静音；
        # 窗的位置每次差一两秒），所以只查屏蔽窗外、一定转得到的头尾
        theirs = " ".join(x["text"] for x in rows if x["speaker"] == "对方")
        han = sum(1 for ch in theirs if "\u4e00" <= ch <= "\u9fff")
        check(han >= 12 and ("上周" in theirs or "准备好" in theirs),
              f"底噪里对方的话照常转写（回声屏蔽窗外的部分，{han} 字：{theirs[:40]}）")
        cmds = r.decisions("scene_command")
        print(f"  口令：{[(d['command'], d.get('kind'), d.get('src'), d.get('how'), d['text']) for d in cmds]}", flush=True)
        rej = r.decisions("scene_command_rejected")
        print(f"  被拒的口令：{[(d['text'], d.get('reason')) for d in rej]}", flush=True)
        rep_out = subprocess.run([sys.executable, os.path.join(BRAIN, "tools", "latency_report.py"), "--logs-dir", r.logs],
                                 capture_output=True, text=True)
        print("  " + rep_out.stdout.replace("\n", "\n  ").rstrip())
        check("截句原因：pause" in rep_out.stdout and "人声检测：silero" in rep_out.stdout,
              "latency_report 打印了截句原因分布和人声检测方式")
    finally:
        r.close()


def _lat(ds, via=None):
    return sorted(d["lat_ms"]["speech_end→first_display"] for d in ds if d.get("result") == "prompt"
                  and (via is None or d.get("first_display_via", "cut") == via)
                  and "speech_end→first_display" in (d.get("lat_ms") or {}))


def phase_e():
    """停顿 0.3 秒抢跑转写 + 抢跑提词（截句确认后才上镜）+ 快模型为主（首字 0.25 秒）+ 拦编造 + 慢了补发 Gemini。"""
    print("\n========== E 抢跑 + 快模型首字 0.25 秒 + 拦编造 + 补发 Gemini ==========", flush=True)
    r = Rig("E", "dialog_a")
    try:
        http("POST", "/_mock/fastllm?first_ms=250&fab=0&fail=0")
        http("POST", "/_mock/gemini?first_ms=300")
        r.press(2300)
        check(wait_for(lambda: any(h["shown"] == "场景模式开" for h in r.display()["history"]), 10), "长按 → 场景模式开")
        log = open(r.brain_log, encoding="utf-8").read()
        check("快模型（fast-model）为主" in log, "启动日志：提词快模型为主、Gemini 补发")
        time.sleep(1.5)

        def play(tag):
            cue = http("POST", "/_mock/cue")
            print(f"  放对话（{cue['seconds']:.0f} 秒）：{tag}", flush=True)
            n0 = len(r.decisions("prompt"))
            time.sleep(cue["seconds"] + 5)
            wait_for(lambda: len(r.decisions("prompt")) > n0, 8)
            time.sleep(2)
            return r.decisions("prompt")[n0:]

        # ---- 1. 快模型 0.25 秒 + 抢跑
        p1 = play("快模型首字 0.25 秒")
        for d in p1:
            print(f"    {d['at'][11:19]} {d['result']:12s} via={d.get('first_display_via', '-'):5s} {d.get('provider')}/{d.get('route')} "
                  f"early={d.get('early')} {' / '.join(d.get('lines') or [])[:24]}  ← {d.get('heard', '')[:22]}  "
                  f"{(d.get('lat_ms') or {}).get('speech_end→first_display')}")
        shown1 = [d for d in p1 if d["result"] == "prompt"]
        check(shown1 and all(d.get("provider") == "fastllm" for d in shown1), "提词走快模型（请求里关了思考，mock 验过）")
        check(any(d.get("route") == "q" for d in p1) and any(d.get("route") == "s" for d in p1),
              f"问句 / 非问句分流：{collections.Counter(d.get('route') for d in p1)}")
        ev = [d for d in shown1 if d.get("first_display_via") == "early"]
        check(ev, f"抢跑提词命中：截句确认后直接上镜（{len(ev)} 条）")
        rows = r.transcript()
        check(any(x.get("asr_reused") for x in rows), f"截句复用了抢跑的转写（{sum(1 for x in rows if x.get('asr_reused'))} 句没转第二遍）")
        texts = [x["text"] for x in rows]
        check(len(texts) == len(set(texts)), "抢跑没造成重复转写行")
        l_e, l_c = _lat(p1, "early"), _lat(p1, "cut")
        print(f"  说完 → 上镜（真 whisper + 假快模型首字 0.25 秒）：抢跑来的 {l_e} ms，截句后才调的 {l_c} ms", flush=True)
        check(l_e and l_e[len(l_e) // 2] <= 2500, f"抢跑 + 快模型 0.25 秒：说完到上镜 p50 {l_e and l_e[len(l_e) // 2]} ms ≤ 2500")
        canc = [d for d in p1 if d["result"] == "early_cancel"]
        check(not any((d.get("t") or {}).get("t_first_display_sent") for d in canc), f"作废的抢跑提词（{len(canc)} 条）没上镜")

        # ---- 2. 拦编造：快模型故意编「人均150」「李总」
        http("POST", "/_mock/fastllm?fab=1")
        p2 = play("快模型编数字和人名")
        g2 = [d for d in p2 if d.get("guard")]
        for d in g2[:3]:
            print(f"    拦编造：{d.get('raw')!r} → {d.get('lines')}  {[(x['kind'], x['token']) for x in d['guard']]}")
        check(g2, f"拦编造生效（{len(g2)} 条提词里换掉了编的数字 / 人名）")
        lens = [(h.get("payload") or {}).get("fast", "") for h in r.display()["history"]]
        check(not any("150" in x or "李总" in x for x in lens), "镜片上从没出现编的「150」「李总」")
        check(any("人均X找X买单" in x for x in lens), "镜片上是「人均X找X买单」（主人自己填）")

        # ---- 3. 快模型慢（首字 1.6 秒）→ 1 秒后补发 Gemini（首字 0.3 秒）
        http("POST", "/_mock/fastllm?first_ms=1600&fab=0")
        http("POST", "/_mock/gemini?first_ms=300&tag=%E5%90%97")          # 换个说法，免得被「跟最近推过的一样」挡掉
        p3 = play("快模型首字 1.6 秒 → 补发 Gemini")
        hg = [d for d in p3 if d.get("hedged") == "slow" and d["result"] == "prompt"]
        check(hg and all(d.get("provider") == "gemini" for d in hg), f"快模型 1 秒没首字 → 补发 Gemini 先到、上了镜（{len(hg)} 条）")
        l_h = _lat(hg)
        print(f"  说完 → 上镜（快模型慢、补发 Gemini）：{l_h} ms", flush=True)

        r.press(2300)
        check(wait_for(lambda: any(d.get("action") == "off" for d in r.decisions("scene")), 15), "长按 → 场景关")
        off = [d for d in r.decisions("scene") if d.get("action") == "off"][0]
        st = {k: v for k, v in (off.get("stats") or {}).items() if k.startswith("early")}
        print(f"  抢跑统计：{st}  提词：{off.get('prompter')}")
        check(st.get("early_fired", 0) >= st.get("early_reused", 0) > 0, "场景统计里记了抢跑次数 / 复用次数")
        rep_out = subprocess.run([sys.executable, os.path.join(BRAIN, "tools", "latency_report.py"), "--logs-dir", r.logs],
                                 capture_output=True, text=True)
        print("  " + rep_out.stdout.replace("\n", "\n  ").rstrip())
        check(rep_out.returncode == 0 and "抢跑提词" in rep_out.stdout and "上镜延迟按来源" in rep_out.stdout
              and "拦编造" in rep_out.stdout, "latency_report 报了抢跑命中 / 作废、两类上镜延迟、拦编造")
    finally:
        r.close()


def _speak(who, text, rate=165, after=None, offset_s=0.2):
    import urllib.parse
    q = {"who": who, "text": text, "rate": rate}
    if after:
        q.update(after=after, offset_s=offset_s)
    o = http("POST", "/_mock/speak?" + urllib.parse.urlencode(q), timeout=30)
    o["t_end"] = time.time() + o.get("starts_in_s", 0) + o["seconds"]
    return o


def _answer_lines(h):
    """镜片历史的一帧 → (答案行, 策略线行)。老写法：◇ 开头的是策略线（读局 / 下一步 / 预判）；roll：note / lines[cur:cur+max_lines]。
    ◆ 开头的是慢脑 deep 行（老写法最后一行；roll 不认 deep 时退进 note 最后一行），两边都不算。"""
    p = h.get("payload") or {}
    if "roll" in p:
        r = p["roll"] or {}
        lines = r.get("lines") or []
        cur = int(r.get("cur", 0))
        return lines[cur:cur + int(r.get("max_lines", 4))], [x for x in (r.get("note") or []) if not x.startswith("◆")]
    if "size" in p and "text" in p:
        ls = [x for x in p["text"].split("\n") if x and not x.startswith("◆")]
        return [x for x in ls if not x.startswith("◇")], [x[1:] for x in ls if x.startswith("◇")]
    return None, None


def _read_along(r, script_seen, max_lines=5, max_s=30):
    """主人跟读：每次拿镜片上第一行还没念过的答案行，合成念出来（叠进主人声道），行间停 0.25 秒。
    下一行在上一行还剩约 1.2 秒时就去拿、合成，排在上一行后面接着念（合成耗时不变成停顿）。"""
    said, t0, o = [], time.time(), None
    while len(said) < max_lines and time.time() - t0 < max_s:
        nxt = None
        for _ in range(30):
            h = r.display()["history"]
            for x in reversed(h):
                lines, _n = _answer_lines(x)
                if lines:
                    nxt = next((ln for ln in lines if ln not in said), None)
                    break
            if nxt:
                break
            time.sleep(0.1)
        if not nxt:
            break
        o = _speak("me", nxt, after="me" if said else None, offset_s=0.25)
        said.append(nxt)
        script_seen.append((time.time(), nxt))
        time.sleep(max(0.0, o["t_end"] - time.time() - 1.2))
    if o:
        time.sleep(max(0.0, o["t_end"] - time.time()))
    return said


def phase_k(roll=False):
    tag = "K2 roll" if roll else "K1 老写法"
    print(f"\n========== {tag}：跟读滚动提词（KTV）+ 读局 ==========", flush=True)
    r = Rig("K2" if roll else "K1", "dialog_k", mock_args=["--roll"] if roll else [],
            asr_extra=f"aux_server_port = {AUX_PORT}", ktv=True)
    try:
        http("POST", "/_mock/fastllm?first_ms=250&fab=0&fail=0&vary=1")  # vary：开头第二行随问题变（两轮的稿子不同）
        r.press(2300)
        check(wait_for(lambda: any(h["shown"] == "场景模式开" for h in r.display()["history"]), 10), "长按 → 场景模式开")
        log = open(r.brain_log, encoding="utf-8").read()
        check("跟读滚动提词（KTV）：开" in log and (("手机 roll=有" in log) if roll else ("手机 roll=无" in log)),
              f"启动日志：KTV 开、手机 {'认 roll（眼镜版本拿到 0.4.0 后切 roll）' if roll else '不认 roll → 老写法 text'}")
        check(wait_for(lambda: any((x.get("cfg") or {}).get("hud") is False for x in r.display().get("ear_cfg") or []), 8),
              "场景开时让眼镜关了顶部 HUD（/ear/cfg hud=false）")
        time.sleep(1.5)
        cue = http("POST", "/_mock/cue")
        t_cue = time.time()
        print(f"  放对方的问题（{cue['seconds']:.0f} 秒）", flush=True)
        ans = wait_for(lambda: next((x for x in r.display()["history"] if x["t"] > t_cue and (_answer_lines(x)[0] or [])), None), 20, 0.1)
        check(ans, "对方说完 → 答案开头上镜")
        hist = r.display()["history"]
        notes_before = [x for x in hist if x["t"] > t_cue and (_answer_lines(x)[1] or []) and not (_answer_lines(x)[0] or [])]
        check(notes_before, f"对方说话期间先上了读局暗字（{len(notes_before)} 帧，如 {notes_before[0]['shown'][:30] if notes_before else '-'}）")
        if ans:
            al, an = _answer_lines(ans)
            check(len(an) <= 1, f"答案出来后读局最多留 1 行（{an}）")
        seen = []
        said = _read_along(r, seen, max_lines=5)
        print(f"  主人跟读了 {len(said)} 行：{said}", flush=True)
        time.sleep(3.0)                                    # 停 > 1.5 秒 → 收住
        k1 = wait_for(lambda: [d for d in r.decisions("ktv") if d.get("end_reason")], 6)
        rec = (k1 or [{}])[0]
        print(f"  第 1 轮：{rec.get('end_reason')}，{rec.get('n_lines')} 行 {rec.get('lines')}，说完→第一行 {rec.get('speech_end_to_first_ms')} ms，"
              f"开头来源 {rec.get('src')}，续写 {len(rec.get('conts') or [])} 次，断流 {rec.get('starve_n')} 次 {rec.get('starve_s')} 秒，"
              f"对齐修正 {rec.get('align_n')} 次，语速 {rec.get('rate_cps')}，主人说的：{(rec.get('said') or '')[:40]}", flush=True)
        check(rec.get("end_reason") == "pause", f"主人停 1.5 秒以上 → 本轮收住（{rec.get('end_reason')}）")
        check(len(said) >= 3 and (rec.get("n_lines") or 0) > 2, f"续写往后追加了（{rec.get('n_lines')} 行，跟读 {len(said)} 行）")
        check(rec.get("freeze_violations") == 0, "冻结违规 0（大脑自检）")
        lat = rec.get("speech_end_to_first_ms")
        check(lat is not None and lat <= 3000, f"说完 → 第一行上镜 {lat} ms ≤ 3000（单次；p50 看延迟矩阵。本机常驻大脑和它两台 whisper 同吃 GPU，单次会抖）")
        script = rec.get("lines") or []
        t_wearer = (rec.get("t") or {}).get("t_wearer")
        frames = [x for x in r.display()["history"] if t_wearer and x["t"] >= t_wearer and x["t"] <= (rec.get("t") or {}).get("t_end", 9e9)]
        bad = []
        for x in frames:
            lines, _n = _answer_lines(x)
            if not lines:
                continue
            if lines[0] not in script:
                bad.append(lines)
                continue
            j = script.index(lines[0])
            if script[j:j + len(lines)] != lines:
                bad.append(lines)
        check(frames and not bad, f"主人开口后 {len(frames)} 帧逐帧核对：都是同一份稿子的窗口，已显示的字没改（坏帧 {bad[:2]}）")
        tops = [(_answer_lines(x)[0] or [""])[0] for x in frames if _answer_lines(x)[0]]
        check(len(set(tops)) >= 2, f"念完的行滚走了（窗口首行先后 {list(dict.fromkeys(tops))[:4]}）")
        notes_in = [n for x in frames for n in (_answer_lines(x)[1] or [])]
        check(not [n for n in notes_in if not n.startswith(("下一步", "备"))],
              f"主人开口后读局清掉了（策略线只剩「下一步 / 备」：{list(dict.fromkeys(notes_in))[:2]}）")
        if roll:
            rf = [x for x in r.display().get("roll_frames") or [] if x.get("roll")]
            seqs = [x["roll"]["seq"] for x in rf]
            check(seqs == sorted(seqs) and len(set(seqs)) == len(seqs), f"roll seq 递增（{len(seqs)} 帧）")
            dn = [x["roll"]["done"] for x in rf if x["t"] >= (t_wearer or 0) and x["roll"].get("lines") == script[:len(x["roll"].get("lines"))]]
            check(any(d > 0 for d in dn), f"roll done（暗字）跟着主人往后走（{dn[:12]}）")
            check(any(str(x.get("wait_ms")) == "0" for x in rf), "只改 done / cur 的帧用 wait_ms=0")
            check(any(x["roll"].get("note") for x in rf), "读局走 roll 的 note 字段")
            check(all(x["roll"].get("size_sp") == 21 for x in rf if x["roll"].get("lines")), "字号 21（content_w 448 ÷ 21）")
        else:
            sizes = {(x.get("payload") or {}).get("size") for x in r.display()["history"] if "size" in (x.get("payload") or {})}
            check(sizes == {"21sp"}, f"老写法字号 {sizes}（content_w 448 ÷ 21）")
        # ---- 第 2 轮：对方再问 → 新一轮；主人念一行，对方插话 → 收住（other）
        n_k = len(r.decisions("ktv"))
        t2 = time.time()
        _speak("other", "那价格方面还能不能再优惠一点？")
        ans2 = wait_for(lambda: next((x for x in r.display()["history"] if x["t"] > t2 and (_answer_lines(x)[0] or [])
                                      and any(ln not in script for ln in _answer_lines(x)[0])), None), 15, 0.1)
        check(ans2, "对方又问一句 → 新一轮开头整屏换上")
        if ans2:
            l2 = _answer_lines(ans2)[0]
            time.sleep(0.5)
            o = _speak("me", "".join(l2[:2]))
            _speak("other", "好的好的，那我们回头再细聊吧，我这边先记下来。", after="me", offset_s=-0.8)   # 主人最后 0.8 秒对方就插话
            time.sleep(max(0.0, o["t_end"] - time.time()))
            k2 = wait_for(lambda: [d for d in r.decisions("ktv")[n_k:] if d.get("end_reason") and d.get("wearer_voiced_s")], 10)
            rec2 = (k2 or [{}])[0]
            check(rec2.get("end_reason") == "other", f"主人在念、对方插话 → 本轮收住（{rec2.get('end_reason')}）")
        r.press(2300)
        check(wait_for(lambda: any(d.get("action") == "off" for d in r.decisions("scene")), 15), "长按 → 场景关")
        reads = r.decisions("ktv_read")
        print(f"  读局：{len(reads)} 次 {collections.Counter(d.get('action') for d in reads)}，首次上镜滞后（相对对方开口）"
              f"{[d.get('lag_from_start_ms') for d in reads if d.get('first_of_utt')]} ms", flush=True)
        check(any(d.get("lag_from_start_ms") for d in reads), "读局记了首次上镜滞后")
        rep_out = subprocess.run([sys.executable, os.path.join(BRAIN, "tools", "latency_report.py"), "--logs-dir", r.logs],
                                 capture_output=True, text=True)
        print("  " + rep_out.stdout.replace("\n", "\n  ").rstrip()[:2500])
        check(rep_out.returncode == 0 and "KTV 跟读滚动" in rep_out.stdout and "读局" in rep_out.stdout, "latency_report 出了 KTV 一节")
    finally:
        r.close()


def port_busy(port):
    import socket
    with socket.socket() as so:
        so.settimeout(0.5)
        return so.connect_ex(("127.0.0.1", port)) == 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", choices=["A", "B", "C", "D", "E", "K", "K1", "K2"])
    a = ap.parse_args()
    for port in (ASR_PORT, AUX_PORT):     # 别人（常驻大脑）的 whisper-server：不复用、不关
        if port_busy(port):
            print(f"端口 {port} 已被占，不跑（本测试跑完会按端口关 whisper-server）")
            sys.exit(2)
    t0 = time.time()
    if a.only in (None, "A"):
        phase_a()
    if a.only in (None, "B"):
        phase_b()
    if a.only in (None, "C"):
        phase_c()
    if a.only in (None, "D"):
        phase_d()
    if a.only in (None, "E"):
        phase_e()
    if a.only in (None, "K", "K1"):
        phase_k(roll=False)
    if a.only in (None, "K", "K2"):
        phase_k(roll=True)
    ok = all(RESULTS)
    print(f"\n{'全部通过' if ok else '有失败'}（{sum(RESULTS)}/{len(RESULTS)}，{time.time() - t0:.0f} 秒）")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
