#!/usr/bin/env python3
"""AI 眼镜大脑常驻进程：按镜腿快反 + 场景模式（听写、提词、定时拍照）+ 漫游陪伴。

先配好：钥匙 GEMINI_API_KEY（必填）、[asr] 转写模型路径；其余见 brain/config.example.toml 开头。

  python3 brain/run.py                          # 连真手机（配置里的 phone.url）
  python3 brain/run.py --phone http://127.0.0.1:8790 --logs-dir brain/logs_selftest   # 连 mock
  python3 brain/run.py --once                   # 不等镜腿，立刻跑一次快反（调试用），跑完慢思考就退出
  python3 brain/run.py --phone http://127.0.0.1:8790 --scene   # 一启动就进场景模式（调试用）
  python3 brain/run.py --prefer remote                          # 只走 Tailscale（默认 auto：数据线优先，不通自动走 Tailscale）
  python3 brain/run.py --walk                                   # 漫游陪伴（core/walk.py：看 + 听 + 语音闲聊，和 --scene 互斥）
  python3 brain/run.py --resident                               # 常驻三态（core/modes.py）：待命 / 场景 / 漫游一个进程里切，
                                                                # 双击镜腿唤醒 / 关上，「名字 + 动作词」切模式；运行中 brain/tools/mode.py
  python3 brain/run.py --stream                                 # 连续意识流（stream/mind.py）：没人叫它，自己一直醒着；不要眼镜、不要 Gemini 钥匙也能跑

轮询 /events 认镜腿（KEYCODE_FOCUS）：短按 = 一次快反；按住 ≥ keys.long_min_ms = 切换场景模式（long_min_ms 已设成 600000 = 停用）。
--resident 时改由 core/modes.py 管：单击（等双击窗口过了）= 快反 / 漫游说说眼前，双击 = 唤醒 / 关上，长按不用。
Ctrl-C 退出（会关掉自己拉起的 whisper-server）。
"""
import argparse
import os
import signal
import sys
import threading
import time

if sys.version_info < (3, 11):
    sys.exit(f"要 Python 3.11 以上（现在是 {sys.version.split()[0]}）")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from core.asr import ASR  # noqa: E402
from core.budget import Budget  # noqa: E402
from core.camera import Camera, hash_backend  # noqa: E402
from core.config import load_config  # noqa: E402
from core.fastllm import FastLLM  # noqa: E402
from core.display import Display  # noqa: E402
from core.echo import EchoGuard  # noqa: E402
from core.gemini import Gemini  # noqa: E402
from core.glasswatch import GlassWatch  # noqa: E402
from core.keys import CANCELED, LONG, SHORT, SPRITE, SYS_DOUBLE, KeyDetector, KeySignals, SwipeDetector  # noqa: E402
from core.link import LinkManager  # noqa: E402
from core.phone import Phone, PhoneError  # noqa: E402
from core.pipeline import QuickReaction  # noqa: E402
from core.prompter import Prompter  # noqa: E402
from core.ktv import Ktv  # noqa: E402
from core.deep import DeepThinker  # noqa: E402
from core.hud import Hud  # noqa: E402
from core.mirror import Mirror  # noqa: E402
from core.pack import PackError, PackManager  # noqa: E402
from core.scene import SceneMode  # noqa: E402
from core.slow import SlowThinker  # noqa: E402
from core.store import Store  # noqa: E402
from core.tap import AudioTap  # noqa: E402
from core.util import MissingKey, load_key, log, setup_logging  # noqa: E402


class Brain:
    def __init__(self, cfg, args):
        self.cfg = cfg
        self.args = args
        self.phone = Phone(cfg["phone"]["url"], cfg["phone"]["http_timeout_s"])
        self.store = Store(cfg["store"]["logs_dir"], cfg["store"]["save_audio"])
        self.link = LinkManager(self.phone, cfg, store=self.store, state_path=cfg["phone"].get("state_file") or None)
        self.keysig = KeySignals()
        self.display = Display(self.phone, cfg)
        self.asr = ASR(cfg)
        # 第二台 whisper-server：主人声道另转 + 按镜腿的 60 秒走它，场景 L0（提词）那台就不会被长活挡住
        aux_port = int(cfg["asr"].get("aux_server_port") or 0)
        self.asr_aux = None
        if aux_port and cfg["asr"]["engine"] == "server" and aux_port != self.asr.port:
            self.asr_aux = ASR(cfg, port=aux_port, name="aux")
            self.asr_aux.fallback = self.asr
        self.gemini = Gemini(cfg)
        self.tap = AudioTap(self.phone, cfg) if cfg["tap"]["enabled"] else None
        self.budget = Budget(cfg)
        self.camera = Camera(self.phone, cfg, signals=self.keysig, store=self.store)
        self.slow = None
        self.quick = None
        self.scene = SceneMode(cfg, self.phone, self.store, self.display, self.asr, self.tap,
                               on_intervene=self.trigger_quick, gemini=self.gemini, camera=self.camera,
                               budget=self.budget)
        if cfg["slow"]["enabled"]:
            self.slow = SlowThinker(cfg, self.store, self.display, on_directive=self._on_directive,
                                    say_fn=(lambda t: self.quick._speak(t)) if not args.no_speak else None,
                                    budget=self.budget)
        self.quick = QuickReaction(cfg, self.phone, self.store, self.display, self.asr_aux or self.asr, self.gemini, self.tap,
                                   self.slow,
                                   self.scene.describe, camera=self.camera, budget=self.budget, scene=self.scene)
        self.echo = EchoGuard(tail_s=float(cfg["scene"].get("echo_tail_s", 1.0)))   # 眼镜放声音的时段：全场声道不进 L0
        self.quick.echo = self.echo
        self.fastllm = None
        pc = cfg.get("prompter") or {}
        if pc.get("enabled", True) and str(pc.get("provider") or "").lower() == "fastllm":
            try:
                self.fastllm = FastLLM(cfg)          # 提词默认走快模型，Gemini 补发 / 兜底
            except Exception as e:  # noqa: BLE001
                log.warning("快模型没配好（%s），提词只用 Gemini", e)
        self.prompter = Prompter(cfg, self.gemini, self.display, self.store, budget=self.budget,
                                 price_fn=self.quick.cost, fastllm=self.fastllm) if pc.get("enabled", True) else None
        self.ktv = None
        if self.prompter is not None:
            self.prompter.attach(quick=self.quick, scene=self.scene)
            if (cfg.get("ktv") or {}).get("enable", True):
                self.ktv = Ktv(cfg, self.display, self.store, self.prompter, phone=self.phone, budget=self.budget)
                self.prompter.attach(ktv=self.ktv)        # 跟读滚动提词 + 读局
        self.scene.attach(quick=self.quick, slow=self.slow, prompter=self.prompter, echo=self.echo, asr_owner=self.asr_aux,
                          ktv=self.ktv)
        # hud / 镜像旁路 / 背板包 / 对话中的慢脑
        self.mirror = Mirror.from_cfg(cfg)
        self.hud = Hud(cfg, phone=self.phone, mirror=self.mirror, store=self.store)
        self.pack = PackManager(cfg, hud=self.hud, store=self.store)
        self.deep = None
        if self.prompter is not None:
            self.prompter.pack, self.prompter.hud = self.pack, self.hud
        if self.ktv is not None:
            self.ktv.out.mirror, self.ktv.pack = self.mirror, self.pack
            self.deep = DeepThinker(cfg, self.store, self.prompter, ktv=self.ktv, quick=self.quick, budget=self.budget)
            self.deep.hud, self.deep.pack = self.hud, self.pack
            self.ktv.deep_thinker = self.deep
        self.scene.attach(deep=self.deep, pack=self.pack)
        self.scene.price_fn = self.quick.cost
        self.keys = KeyDetector(cfg["keys"]["keycodes"], cfg["keys"]["short_max_ms"], cfg["keys"]["long_min_ms"],
                                cfg["keys"]["stale_press_s"], signals=self.keysig,
                                cancel_wait_ms=cfg["keys"].get("cancel_wait_ms", 600),
                                cancel_slack_ms=cfg["keys"].get("cancel_slack_ms", 1000))
        self.swipes = SwipeDetector(cfg["keys"].get("swipe_fwd_codes", (22, 20)), cfg["keys"].get("swipe_back_codes", (21, 19)),
                                    cfg["keys"].get("swipe_gap_ms", 400))
        self.watch = GlassWatch(self.phone, cfg, store=self.store,
                                speak_fn=(lambda t: self.quick._speak(t)) if cfg["fast"].get("speak", True) else None)
        self._stop = threading.Event()
        self.modes = None             # --resident：core.modes.ModeManager（镜腿单击 / 双击都交给它）

    def _on_directive(self, d):
        self.quick.set_directive(d)
        self.scene.on_directive(d)

    def trigger_quick(self, trigger):
        self.scene.note_fast(trigger)
        if self.scene.local_only():
            # 会议模式（默认不调外部模型）：按镜腿 / 口头指令给本机回应
            threading.Thread(target=self.scene.local_reply, args=(trigger,), name="quick", daemon=True).start()
            return
        threading.Thread(target=self.quick.run, args=(trigger,), name="quick", daemon=True).start()

    def start(self):
        self.link.check_once()           # 先定走数据线还是 Tailscale
        log.info("手机连接：%s", self.link.summary())
        caps = self.phone.probe_caps()
        log.info("手机 %s 能力：%s（routes 列表%s）", self.phone.base,
                 ", ".join(f"{k}={'有' if v else '无'}" for k, v in caps.items()) or "未知（调用时再探）",
                 "拿到了" if self.phone.routes_known else "没拿到")
        self.asr.start()
        if self.asr_aux is not None:
            self.asr_aux.start_async()   # 加载模型几秒，后台起；起好之前主人声道 / 按镜腿照旧走主那台
        sc = self.cfg["scene"]
        log.info("场景模式：L0 转写%s，哨兵%s，慢思考定时轮每 %s 秒，拍照去重 %s（阈值 %s），每小时上限 $%s / codex %s 次",
                 "开" if sc.get("l0_enabled") else "关", "开" if self.cfg["sentinel"].get("enabled") else "关",
                 sc.get("slow_interval_s"), hash_backend() or "不可用（没装 Pillow）", sc.get("dedup_max_dist"),
                 self.cfg["budget"]["max_usd_per_hour"], self.cfg["budget"]["max_slow_calls_per_hour"])
        if self.prompter is not None:
            pc = self.cfg["prompter"]
            log.info("提词：%s；Gemini（%s）%s；问句 / 非问句分流 %s；抢跑停顿 %s 秒；拦编造 %s",
                     f"快模型（{pc.get('fast_model')}）为主" if self.prompter.provider() == "fastllm" else "只用 Gemini",
                     self.prompter.models()[0],
                     f"在快模型 {pc.get('hedge_after_s')} 秒没首字 / 报错时补发，双发={pc.get('gemini_backup')}"
                     if self.prompter.provider() == "fastllm" else "为主",
                     "开" if pc.get("route_rule", True) else "关", sc.get("early_pause_s"), "开" if pc.get("fact_guard", True) else "关")
        if self.ktv is not None:
            k = self.cfg["ktv"]
            log.info("跟读滚动提词（KTV）：开，一行 %s 字 × %s 行，显示 %s（手机 roll=%s，眼镜 %s）；渐进转写%s，读局%s，"
                     "语速 %s 字/秒，停 %s 秒收住，一轮最多 %s 行", k.get("cols"), k.get("rows"),
                     self.ktv.out.mode(), "有" if self.phone.caps.get("text_roll") else "无", self.phone.glass_ver or "版本未知",
                     "开" if k.get("partial_asr", True) else "关", "开" if k.get("live_read", True) else "关",
                     k.get("rate_cps"), k.get("end_pause_s"), k.get("max_round_lines"))
        elif self.prompter is not None:
            log.info("跟读滚动提词（KTV）：关（[ktv] enable=false，提词两行静态挂着）")
        if self.deep is not None:
            dc = self.cfg.get("deep") or {}
            log.info("对话中的慢脑：%s（%s，对方每说完一句%s想一次；对话中 codex 定时轮让位）；策略线%s；镜像旁路 %s",
                     "开" if self.deep.enabled() else "关", f"{dc.get('provider')} "
                     + (f"{dc.get('fast_model')} 开思考" if dc.get("provider") == "fastllm" else f"{dc.get('gemini_model')} 思考 {dc.get('gemini_thinking')}"),
                     "、主人答完" if dc.get("trigger") == "both" else "",
                     "开" if self.ktv.strategy.enabled() else "关", self.mirror.url or "关")
        pname = str((self.cfg.get("pack") or {}).get("name") or "plain")
        if pname != "plain":                 # plain = 标准版：什么都不切
            try:
                self.pack.switch(pname, why="config")
            except PackError as e:
                log.warning("背板包切不过去（%s），用 plain", e)
        self.pack.serve()
        if self.tap:
            self.tap.start()
        if self.slow:
            self.slow.start()
        self.link.start()
        self.watch.start()

    def shutdown(self):
        self._stop.set()
        self.pack.stop()
        self.link.stop()
        self.watch.stop()
        if self.scene.active:      # 退出时场景还开着：关掉，出本机统计版小结（来不及等 codex）
            self.scene.stop("退出", summary="local", wait=True)
        if self.tap:
            self.tap.stop()
        if self.slow:
            self.slow.stop()
        self.asr.stop()
        if self.asr_aux is not None:
            self.asr_aux.stop()

    def wait_slow_idle(self, timeout):
        t0 = time.time()
        time.sleep(0.5)
        while self.slow and (self.slow.busy or self.slow._pending) and time.time() - t0 < timeout:
            time.sleep(0.5)

    def _on_key(self, hit):
        if not hit:
            return
        if self.modes is not None:
            return self.modes.on_key(hit)      # 常驻三态：单击 / 双击 / 撞车日志都在 core/modes.py
        kind, info = hit
        if kind == CANCELED:
            log.info("镜腿 UP 带 FLAG_CANCELED（flags=%s，眼镜系统把这一下抢去拍照了？），先等同一次按压的真 UP（等不到按这一刻算抬手）",
                     info.get("flags"))
            return
        if kind == SPRITE:
            log.info("眼镜系统处理了镜腿键（SPRITE_BUTTON_CLICK 广播），这时拍照可能撞车")
            return
        if kind == SYS_DOUBLE:
            log.info("眼镜系统认出一次双击（SPRITE_BUTTON_DOUBLE_CLICK 广播），老模式下不做事")
            return
        how = f"，没等到真 UP，按取消 UP 算抬手（{info.get('settled_by')}）" if info.get("via") == "canceled_up" else ""
        if kind == SHORT:
            log.info("镜腿短按（%d ms%s）→ 快反", info["held_ms"], how)
            self.trigger_quick({"kind": "short_press", **info})
        elif kind == LONG:
            log.info("镜腿长按（%d ms%s）→ %s场景模式", info["held_ms"], how, "关" if self.scene.active else "开")
            threading.Thread(target=self.scene.toggle, name="scene", daemon=True).start()
        else:
            log.info("镜腿按了 %d ms%s，介于短按和长按之间，不触发", info["held_ms"], how)

    def loop(self):
        poll = self.cfg["phone"]["poll_interval_s"]
        since = None
        err_at = 0
        probe_at = time.time()
        log.info("开始监听镜腿（短按 = 快反，按住 ≥%.1f 秒 = 场景模式开/关）", self.cfg["keys"]["long_min_ms"] / 1000)
        while not self._stop.is_set():
            try:
                if since is None:
                    o = self.phone.events(0, limit=1)
                    since = int(o.get("last_seq", 0))
                    log.info("事件从序号 %d 之后开始看", since)
                wait_ms, poll = 0, self.cfg["phone"]["poll_interval_s"]
                if self.phone.remote:      # 走 Tailscale：长轮询（0.5.2），老 App 就放慢轮询，省流量
                    if self.phone.caps.get("events_wait") and self.cfg["phone"].get("remote_events_wait_ms"):
                        wait_ms, poll = int(self.cfg["phone"]["remote_events_wait_ms"]), 0.02
                    else:
                        poll = max(poll, float(self.cfg["phone"].get("remote_poll_interval_s", 0.5)))
                if wait_ms and self.keys.pending_cancel():
                    wait_ms = min(wait_ms, 500)     # 有按压挂着取消 UP：别在长轮询里干等，好让 tick() 按时结算
                if wait_ms and self.modes is not None and self.modes.click_pending():
                    wait_ms = min(wait_ms, 100)     # 有一下单击在等双击窗口：别在长轮询里干等（不然单击会晚到 10 秒）
                o = self.phone.events(since, wait_ms=wait_ms)
                last = int(o.get("last_seq", since))
                if last < since:
                    log.info("事件序号回退 %d → %d（手机 App 重启？），重新对齐", since, last)
                    since = last
                    continue
                for ev in o.get("events", []):
                    since = max(since, int(ev.get("seq", since)))
                    self._on_key(self.keys.feed(ev))
                    self._on_key(self.keys.tick())      # 刚看到 SPRITE_BUTTON_CLICK → 挂着取消 UP 的按压立刻结算
                    sw = self.swipes.feed(ev)            # 镜腿触控板滑动（另一个设备，系统不抢、不拍照）
                    if sw and self.modes is not None:
                        self.modes.on_swipe(sw[1])
                self._on_key(self.keys.tick())          # 取消 UP 之后一直没新事件：大脑这边等过头也结算
                if self.modes is not None:
                    self.modes.key_tick(self.keys)      # 双击窗口过了还没第二下 → 单击
                since = max(since, last)
                err_at = 0
                if not self.phone.routes_known and time.time() - probe_at > 30:
                    probe_at = time.time()      # 启动时手机没连上 → 连上后补探一次能力（决定镜片两区 / 龙头）
                    caps = self.phone.probe_caps()
                    if self.phone.routes_known:
                        log.info("补探手机能力：%s", caps)
            except PhoneError as e:
                if time.time() - err_at > 30:
                    log.warning("轮询 /events 失败：%s（继续重试）", e)
                    err_at = time.time()
                self._stop.wait(2)
                continue
            self._stop.wait(poll)


def main():
    ap = argparse.ArgumentParser(
        description="AI 眼镜大脑：连手机 App，听、看、提词、陪逛。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="第一次用：\n"
               "  1. 钥匙：设环境变量 GEMINI_API_KEY，或在 ~/.config/agent-glasses/keys.env 里写一行 GEMINI_API_KEY=你的钥匙\n"
               "  2. 配置：cp brain/config.example.toml brain/config.toml，照文件开头填\n"
               "  3. 访问 Gemini 要代理的话：设环境变量 AGENT_GLASSES_PROXY=http://127.0.0.1:端口")
    ap.add_argument("--config", help="配置文件路径（默认 brain/config.toml，没有就用 brain/config.example.toml）")
    ap.add_argument("--phone", help="覆盖手机地址，如 http://127.0.0.1:8790（mock）")
    ap.add_argument("--logs-dir", help="覆盖存档目录")
    ap.add_argument("--no-slow", action="store_true", help="关慢思考")
    ap.add_argument("--no-speak", action="store_true", help="不朗读，只显示")
    ap.add_argument("--no-tap", action="store_true", help="不开后台音频龙头")
    ap.add_argument("--asr-port", type=int, help="whisper-server 端口（测试用别的端口，别碰常驻大脑的 8796）")
    ap.add_argument("--asr-aux-port", type=int, help="第二台 whisper-server 端口（主人声道 / 按镜腿）；给了 --asr-port 没给这个 = 不起第二台")
    ap.add_argument("--prefer", choices=["auto", "usb", "remote"], help="覆盖 [phone] prefer")
    ap.add_argument("--remote-url", help="覆盖 [phone] remote_url（Tailscale 地址）")
    ap.add_argument("--once", action="store_true", help="立刻跑一次快反，等慢思考结束后退出")
    ap.add_argument("--scene", nargs="?", const="通用", help="一启动就进场景模式（可带种类：通用 / 会议 / 聊天）")
    ap.add_argument("--pack", help="背板包（覆盖 [pack] name，如 eq / plain；运行中切用 brain/tools/pack.py）")
    ap.add_argument("--pack-ctl-port", type=int, help="背板包控制口（覆盖 [pack] ctl_port；测试实例给 0 或别的端口）")
    ap.add_argument("--walk", action="store_true", help="漫游陪伴（core/walk.py，[walk] 配置；和 --scene / --once 互斥）")
    ap.add_argument("--resident", action="store_true",
                    help="常驻三态（core/modes.py）：待命 / 场景 / 漫游一个进程里切；和 --scene / --walk / --once 互斥")
    ap.add_argument("--modes-ctl-port", type=int, help="切模式控制口（覆盖 [modes] ctl_port；测试实例给自己的端口或 0）")
    ap.add_argument("--modes-state", help="模式状态文件（覆盖 [modes] state_file；测试用临时目录）")
    ap.add_argument("--stream", action="store_true", help="连续意识流（stream/README.md）：自己醒、自己定下次什么时候醒、自己决定说不说做不做")
    ap.add_argument("--stream-dir", help="意识流的目录（日志、记忆、工作目录都在里面，默认 brain/state/stream）")
    ap.add_argument("--grants", help="意识流的边界文件（默认 brain/stream/grants.toml，没有就用样例）")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()
    if a.stream and (a.scene or a.once or a.walk or a.resident):
        ap.error("--stream 单独一个进程跑；眼镜那边另开一个 --walk 或 --resident，意识流会跟着它的日志看和听")
    if a.walk and (a.scene or a.once):
        ap.error("--walk 和 --scene / --once 互斥（各跑各的）")
    if a.resident and (a.scene or a.once or a.walk):
        ap.error("--resident 和 --scene / --walk / --once 互斥（常驻三态里用镜腿 / 口令 / brain/tools/mode.py 切）")

    cfg = load_config(a.config)
    if a.phone:
        cfg["phone"]["url"] = a.phone
    if a.logs_dir:
        cfg["store"]["logs_dir"] = os.path.abspath(a.logs_dir)
    if a.no_slow:
        cfg["slow"]["enabled"] = False
    if a.no_speak:
        cfg["fast"]["speak"] = False
    if a.no_tap:
        cfg["tap"]["enabled"] = False
    if a.asr_port:
        cfg["asr"]["server_port"] = a.asr_port
        cfg["asr"]["aux_server_port"] = 0          # 测试实例别复用常驻大脑的第二台
    if a.asr_aux_port is not None:
        cfg["asr"]["aux_server_port"] = a.asr_aux_port
    if a.prefer:
        cfg["phone"]["prefer"] = a.prefer
    if a.remote_url:
        cfg["phone"]["remote_url"] = a.remote_url
    if a.pack:
        cfg.setdefault("pack", {})["name"] = a.pack
    if a.pack_ctl_port is not None:
        cfg.setdefault("pack", {})["ctl_port"] = a.pack_ctl_port
    if a.modes_ctl_port is not None:
        cfg.setdefault("modes", {})["ctl_port"] = a.modes_ctl_port
    if a.modes_state:
        cfg.setdefault("modes", {})["state_file"] = os.path.abspath(a.modes_state)
    if a.stream:                                   # 意识流：自己的循环、自己的存档，不碰下面这一套
        from stream.mind import main as stream_main
        stream_main(cfg, a)
        return
    g = cfg["gemini"]
    try:
        load_key(g["key_name"], g["key_file"])
    except MissingKey as e:
        sys.exit(f"启动不了：{e}\n（Gemini 是必填的，在 https://aistudio.google.com/apikey 申请；其余配置见 brain/config.example.toml）")
    day = time.strftime("%Y-%m-%d")
    setup_logging(os.path.join(cfg["store"]["logs_dir"], day, "brain.log"), a.verbose)
    log.info("配置 %s；存档 %s", cfg["_path"], cfg["store"]["logs_dir"])
    if a.walk:                                     # 漫游陪伴独立跑，不起场景 / 提词 / 慢思考
        from core.walk import run_walk
        run_walk(cfg, a)
        return

    brain = Brain(cfg, a)
    # 开机下发提示音静音 + 预热豆包（http 路先建好留热连接），消掉每个进程第一句的慢启动；后台跑，手机不在也不卡启动
    from core import speech
    threading.Thread(target=lambda: (speech.ensure_prompt_mute(brain.phone, cfg["voice"]), speech.warm(cfg["voice"])),
                     name="voice-warm", daemon=True).start()

    def _sig(*_):
        log.info("收到退出信号")
        brain._stop.set()

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)
    brain.start()
    ctl = pager = None
    if cfg["pages"]["autostart"]:                  # 自定义页面：一启动就盖到镜片上
        from core.page import Pusher, Runner
        pager = Pusher(brain.phone, Runner(cfg["pages"]["autostart"], cfg["pages"]["skin"] or None))
        pager.start()
        log.info("自定义页面「%s」已上镜", cfg["pages"]["autostart"])
    try:
        if a.resident:                             # 常驻三态
            from core.modes import BrainOps, ModeManager, serve_ctl
            ops = BrainOps(brain)
            brain.modes = ModeManager(cfg, ops, store=brain.store)
            ops.on_text = brain.modes.on_owner_text
            ctl = serve_ctl(brain.modes, cfg["modes"].get("ctl_port", 0))
            if brain.tap:
                time.sleep(cfg["tap"]["interval_s"] * 2.5)
            brain.modes.start()
            log.info("READY（常驻三态，现在是%s）", brain.modes.label(brain.modes.mode))
            brain.loop()
        elif a.once:
            if brain.tap:
                time.sleep(cfg["tap"]["interval_s"] * 2.5)   # 让龙头先拉一轮
            rec = brain.quick.run({"kind": "once"})
            if brain.slow and rec and rec.get("fast_output"):
                log.info("等慢思考（最多 %d 秒）…", cfg["slow"]["timeout_s"] + 10)
                brain.wait_slow_idle(cfg["slow"]["timeout_s"] + 10)
        else:
            if a.scene:
                if brain.tap:
                    time.sleep(cfg["tap"]["interval_s"] * 2.5)
                brain.scene.start("启动参数 --scene", kind=a.scene)
            log.info("READY")
            brain.loop()
            # 退出前给在跑的慢思考一点时间写完存档
            if brain.slow and brain.slow.busy:
                log.info("慢思考还在跑，最多再等 5 秒")
                brain.wait_slow_idle(5)
    finally:
        if pager is not None:
            pager.stop_ev.set()
        if brain.modes is not None:
            brain.modes.shutdown()                 # 存好当前模式（重启回到它）、停漫游；场景由下面 brain.shutdown 收
            if ctl is not None:
                ctl.shutdown()
                ctl.server_close()
        brain.shutdown()
        log.info("退出")


if __name__ == "__main__":
    main()
