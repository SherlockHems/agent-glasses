"""镜腿按键识别：从 /events 的 glass_key 事件里认出短按 / 长按。

事件文本（手机 EarLink.keyLine）：
  dispatchKeyEvent KEYCODE_FOCUS(80) DOWN repeat=0 scan=.. dev=soc:touch-key t=<eventTime 毫秒>
长按时 DOWN repeat=1..n 连发，最后 UP。时长用眼镜自己的 t（eventTime）算，不受轮询延迟影响；
没有 t 时退回手机收到事件的 ts。

规则：DOWN(repeat=0) → UP 小于 short_max_ms = 短按；按住到 long_min_ms 立即算长按（不等抬手）；
中间那段（800～1000ms）含糊，不触发。

撞车：眼镜系统有时把镜腿这一下抢去当它自己的拍照键，
这时眼镜先给我们一个带 FLAG_CANCELED（flags & 0x20）的 UP，接着系统发 ACTION_SPRITE_BUTTON_* 广播，最后才是同一个
down_time 的第二个真 UP。GlassPhone 0.5.2 起事件行末尾带 `flags=N down=<down_time>`：
- 取消 UP 不算按键（不结束这次按压），等第二个真 UP 再判短按 / 长按
- 取消 UP 和 ACTION_SPRITE_BUTTON_CLICK 广播记进 KeySignals，拍照（core/camera.py）据此判断撞车

真机遇到过：取消 UP（按下 586ms）之后只来了 SPRITE_BUTTON_DOWN / UP / CLICK 广播，**再也没有真 UP**，
大脑一直等，主人这一下就没回应。别的几次撞车，真 UP 在取消 UP 之后 298～373ms（眼镜时钟）到，有一次 2359ms（在 CLICK 之后）。
所以取消 UP 之后挂起的按压要能自己结算——以下任一先到就按「取消 UP 的时刻 = 抬手」算（时长 = 取消 UP 的 t − DOWN 的 t），照常判短按 / 长按：
  - 看到 SPRITE_BUTTON_CLICK 广播（系统那边这一下已经完了；实测在取消 UP 后约 450～490ms）
  - 后来的任何事件的手机时间戳已经比取消 UP 晚 cancel_wait_ms（600ms）还没等到真 UP
  - 大脑这边收到取消 UP 已过 cancel_wait_ms + cancel_slack_ms（1.6 秒；手机一直没新事件、或走 Tailscale 中继慢时的兜底，靠 tick()）
  - 下一次按压的 DOWN 来了（先把上一次结算掉，再开始新的一次）
真 UP 先到就照旧用真 UP 的时刻。结算之后才到的真 UP 认不上（down 已清），忽略。
"""
import collections
import re
import threading
import time

KEY_RE = re.compile(r"dispatchKeyEvent\s+(\S+?)\((\d+)\)\s+(DOWN|UP|MULTIPLE)\s+repeat=(\d+)(?:.*?\bt=(\d+))?")
FLAGS_RE = re.compile(r"\bflags=(\d+)")
DOWNT_RE = re.compile(r"\bdown=(\d+)")
SPRITE_CLICK = "ACTION_SPRITE_BUTTON_CLICK"
SPRITE_DOUBLE = "ACTION_SPRITE_BUTTON_DOUBLE_CLICK"
FLAG_CANCELED = 0x20

SHORT, LONG = "short", "long"
CANCELED, SPRITE = "canceled", "sprite_click"
SYS_DOUBLE = "sys_double"


def parse_key(msg):
    m = KEY_RE.search(msg or "")
    if not m:
        return None
    f = FLAGS_RE.search(msg)
    d = DOWNT_RE.search(msg)
    return {"name": m.group(1), "code": int(m.group(2)), "action": m.group(3), "repeat": int(m.group(4)),
            "t": int(m.group(5)) if m.group(5) else None,
            "flags": int(f.group(1)) if f else None, "down_time": int(d.group(1)) if d else None}


class KeySignals:
    """撞车信号（取消 UP、系统 SPRITE_BUTTON_CLICK 广播）按大脑收到的时刻（monotonic）记下来，拍照时查一个时间窗。"""

    def __init__(self, keep_s=60, clock=time.monotonic):
        self.keep_s = keep_s
        self.clock = clock
        self._q = collections.deque()
        self._lock = threading.Lock()

    def add(self, kind, info=None, at=None):
        t = self.clock() if at is None else at
        with self._lock:
            self._q.append((t, kind, dict(info or {})))
            while self._q and t - self._q[0][0] > self.keep_s:
                self._q.popleft()

    def between(self, t_from, t_to):
        with self._lock:
            return [(t, k, i) for t, k, i in self._q if t_from <= t <= t_to]


class KeyDetector:
    def __init__(self, keycodes=(80,), short_max_ms=800, long_min_ms=1000, stale_press_s=10, signals=None,
                 cancel_wait_ms=600, cancel_slack_ms=1000, clock=time.monotonic):
        self.keycodes = set(int(k) for k in keycodes)
        self.short_max_ms = short_max_ms
        self.long_min_ms = long_min_ms
        self.stale_press_s = stale_press_s
        self.signals = signals
        self.cancel_wait_ms = cancel_wait_ms
        self.cancel_slack_ms = cancel_slack_ms
        self.clock = clock
        self.down = None      # {"t":, "ts":, "wall":, "long_fired":, "down_time":, "cancel": {t, ts, wall, seq, click}}

    def pending_cancel(self):
        """有一次按压收到了取消 UP、还在等真 UP（主循环据此缩短长轮询，好让 tick() 及时结算）。"""
        return bool(self.down and self.down.get("cancel"))

    def _classify(self, held, base):
        if held >= self.long_min_ms:
            return LONG, dict(base, held_ms=held)
        if held < self.short_max_ms:
            return SHORT, dict(base, held_ms=held)
        return "ambiguous", dict(base, held_ms=held)

    def _settle_cancel(self, by):
        """把挂着取消 UP 的按压按取消 UP 的时刻结算掉 → (SHORT|LONG|ambiguous, 详情) 或 None（已经按长按触发过）。"""
        d = self.down
        c = d["cancel"]
        self.down = None
        if d["long_fired"]:
            return None
        held = c["t"] - d["t"]
        return self._classify(held, {"via": "canceled_up", "settled_by": by, "seq": c["seq"],
                                     "waited_ms": int((self.clock() - c["wall"]) * 1000),
                                     "t_down": d["t"], "t_up": c["t"]})

    def _ts_timeout(self, ev):
        d = self.down
        if not d or not d.get("cancel"):
            return None
        c = d["cancel"]
        try:
            if c.get("ts") and ev.get("ts") and int(ev["ts"]) - int(c["ts"]) >= self.cancel_wait_ms:
                return self._settle_cancel("timeout")
        except (TypeError, ValueError):
            pass
        return None

    def tick(self):
        """主循环每轮调：取消 UP 之后等真 UP 等过头（大脑时钟）就结算。返回同 feed()，没事 = None。"""
        d = self.down
        if not d or not d.get("cancel"):
            return None
        c = d["cancel"]
        if c.get("click"):
            return self._settle_cancel("sprite_click")
        if (self.clock() - c["wall"]) * 1000 >= self.cancel_wait_ms + self.cancel_slack_ms:
            return self._settle_cancel("timeout_local")
        return None

    def _t(self, k, ev):
        return k["t"] if k["t"] is not None else int(ev.get("ts") or time.time() * 1000)

    def feed(self, ev):
        """喂一条 /events 事件，识别出手势就返回 (SHORT|LONG, 详情)，否则 None。"""
        msg = ev.get("msg") or ""
        if ev.get("type") == "glass_key" and msg.startswith("broadcast ") and SPRITE_DOUBLE in msg:
            # 真机遇到过：主人快速轻点两下，我们只收到第一下（按 421 ms 被系统取消），第二下整个归了系统，
            # 系统发 SPRITE_BUTTON_DOWN/UP/DOWN/UP/DOUBLE_CLICK（自己拍了张照），模式没切。系统认出的双击就是主人的双击：
            # 挂着的那次按压是这次双击的一部分，丢掉（不再结算成单击），交给调用方当双击处理（core/modes.py 去重）。
            info = {"seq": ev.get("seq"), "msg": msg[:120]}
            d = self.down
            if d is not None:
                info["dropped_press"] = {"seq": d.get("seq"), "canceled": bool(d.get("cancel"))}
                self.down = None
            if self.signals is not None:
                self.signals.add(SPRITE, info)          # 系统这时也在拍它自己的照片：对拍照来说同样是撞车信号
            return SYS_DOUBLE, info
        if ev.get("type") != "glass_key" or (parse_key(msg) is None and SPRITE_CLICK not in msg):
            # 不是镜腿键的事件（别的广播、音频统计、心跳…）：只用它的手机时间戳推进「取消 UP 之后等了多久」
            return self._ts_timeout(ev)
        if msg.startswith("broadcast ") and SPRITE_CLICK in msg:
            info = {"seq": ev.get("seq"), "msg": msg[:120]}
            if self.signals is not None:
                self.signals.add(SPRITE, info)
            if self.pending_cancel():
                self.down["cancel"]["click"] = True      # 系统那边这一下完了；紧接着的 tick() 按取消 UP 结算
            return SPRITE, info
        k = parse_key(msg)
        if not k or k["code"] not in self.keycodes:
            return None
        if k["action"] == "UP" and k["flags"] is not None and k["flags"] & FLAG_CANCELED:
            # 系统把这一下抢走了：先不算抬手，等同一个 down_time 的真 UP；等不到由 tick() / 下一次 DOWN 结算
            d = self.down
            t = self._t(k, ev)
            info = {"seq": ev.get("seq"), "flags": k["flags"], "down_time": k["down_time"],
                    "held_ms": (t - d["t"]) if d else None}
            if d is not None and not d.get("cancel") and (
                    d.get("down_time") is None or k["down_time"] is None or k["down_time"] == d["down_time"]):
                d["cancel"] = {"t": t, "ts": ev.get("ts"), "wall": self.clock(), "seq": ev.get("seq"), "click": False}
            if self.signals is not None:
                self.signals.add(CANCELED, info)
            return CANCELED, info
        t = self._t(k, ev)
        settled = None
        d = self.down
        if d and d.get("cancel"):
            c = d["cancel"]
            same_press_up = (k["action"] == "UP" and (d.get("down_time") is None or k["down_time"] is None
                                                     or k["down_time"] == d["down_time"]))
            if k["action"] == "DOWN" and k["repeat"] == 0:
                settled = self._settle_cancel("next_down")          # 下一次按压来了：先结算上一次，别丢
            elif k["action"] == "UP" and not same_press_up:
                return self._settle_cancel("other_up")              # 别的按压的 UP（中间丢了 DOWN）：先结算挂着的这次
            elif not same_press_up:
                hit = self._ts_timeout(ev)
                if hit is not None or self.down is None:
                    return hit
        if self.down and self.clock() - self.down["wall"] > self.stale_press_s:
            self.down = None          # 丢了 UP 的陈旧按压
        if k["action"] == "DOWN":
            if k["repeat"] == 0:
                self.down = {"t": t, "wall": self.clock(), "long_fired": False, "seq": ev.get("seq"),
                             "down_time": k["down_time"]}
                return settled
            if self.down is None:
                return None           # 没看到起始 DOWN（比如刚启动），不猜
            held = t - self.down["t"]
            if not self.down["long_fired"] and held >= self.long_min_ms:
                self.down["long_fired"] = True
                return LONG, {"held_ms": held, "via": "repeat", "seq": ev.get("seq")}
            return None
        if k["action"] == "UP":
            d = self.down
            if d is None:
                return None
            if d.get("down_time") is not None and k["down_time"] is not None and k["down_time"] != d["down_time"]:
                self.down = None      # 不是这次按压的 UP（中间丢了事件），不猜
                return None
            self.down = None
            held = t - d["t"]
            if d["long_fired"]:
                return None
            if held >= self.long_min_ms:
                return LONG, {"held_ms": held, "via": "up", "seq": ev.get("seq")}
            if held < self.short_max_ms:
                return SHORT, {"held_ms": held, "seq": ev.get("seq"), "t_down": d["t"], "t_up": t}
            return "ambiguous", {"held_ms": held, "seq": ev.get("seq")}
        return None


SINGLE, DOUBLE = "single", "double"


class ClickCombiner:
    """短按 → 单击 / 双击（常驻三态用：双击 = 唤醒 / 关上，单击 = 快反）。

    - 两次短按的间隔 = 第二下按下（t_down）− 第一下抬起（t_up），用眼镜自己的 eventTime 算（不受轮询延迟影响）；
      没有眼镜时间就用大脑收到两下的时刻差减去第二下按住的时长估。间隔 ≤ double_ms（450）= 双击
    - 单击要等双击窗口过了才触发：大脑收到第一下之后等 double_ms + slack_ms（150，留给 /events 轮询 0.15 秒的抖动），
      这期间第二下已经按下去还没抬（KeyDetector.down 有、且按下在窗口内）就接着等它，最多 hold_max_s。
      所以单击比以前慢 double_ms + slack_ms ≈ 0.6 秒（再加主循环一轮 ≤ 0.15 秒）。double_ms = 0 → 不认双击、短按立刻算单击
    - 系统把这一下抢去拍照（取消 UP）时 KeyDetector 照旧结算成短按（via=canceled_up），这里一视同仁；撞车信号由调用方记日志
    clock = 大脑单调时钟（秒），单测换假时钟。"""

    def __init__(self, double_ms=450, slack_ms=150, hold_max_s=2.5, clock=time.monotonic):
        self.double_ms = max(0, int(double_ms or 0))
        self.slack_ms = max(0, int(slack_ms or 0))
        self.hold_max_s = float(hold_max_s)
        self.clock = clock
        self.first = None                  # 挂着等第二下的第一下：dict(info, rx=收到的时刻)

    def single_delay_ms(self):
        """单击因为等双击窗口多等的毫秒数（不含主循环轮询粒度）。"""
        return self.double_ms + self.slack_ms if self.double_ms else 0

    def pending(self):
        return self.first is not None

    def pending_info(self):
        return dict(self.first) if self.first else None

    def _gap_ms(self, a, b):
        if a.get("t_up") is not None and b.get("t_down") is not None:
            g = int(b["t_down"]) - int(a["t_up"])
            if g >= -50:                   # 眼镜时钟同一个；明显倒挂（中间丢了事件）就不信它
                return max(0, g), "glass"
        g = (b["rx"] - a["rx"]) * 1000 - int(b.get("held_ms") or 0)
        return max(0, int(g)), "rx"

    def feed(self, info):
        """喂一次短按（KeyDetector 的 SHORT 详情）→ [(SINGLE|DOUBLE, 详情), ...]（可能为空：先挂着等第二下）。"""
        now = self.clock()
        cur = dict(info or {}, rx=now)
        if not self.double_ms:
            return [(SINGLE, dict(cur, delay_ms=0))]
        out = []
        a = self.first
        if a is not None:
            gap, how = self._gap_ms(a, cur)
            if gap <= self.double_ms:
                self.first = None
                return [(DOUBLE, {"gap_ms": gap, "gap_by": how, "held_ms": a.get("held_ms"), "held2_ms": cur.get("held_ms"),
                                  "seq": a.get("seq"), "seq2": cur.get("seq"), "via": a.get("via"), "via2": cur.get("via")})]
            out.append((SINGLE, dict(a, delay_ms=int((now - a["rx"]) * 1000), next_gap_ms=gap)))
        self.first = cur
        return out

    def tick(self, down=None):
        """主循环每轮调。down = KeyDetector.down（第二下按着还没抬）。双击窗口过了 → [(SINGLE, 详情)]，否则 []。"""
        a = self.first
        if a is None:
            return []
        now = self.clock()
        waited = now - a["rx"]
        if waited * 1000 < self.double_ms + self.slack_ms:
            return []
        if down and waited < self.hold_max_s:
            in_window = (down.get("t") is not None and a.get("t_up") is not None
                         and int(down["t"]) - int(a["t_up"]) <= self.double_ms)
            if in_window or (down.get("t") is None or a.get("t_up") is None):
                return []                  # 第二下已经按下去了：等它抬起来再判
        self.first = None
        return [(SINGLE, dict(a, delay_ms=int(waited * 1000)))]


SWIPE = "swipe"
FWD, BACK = "fwd", "back"


class SwipeDetector:
    """镜腿触控板滑动（真机：触控板是单独的设备 dev=ROKID,PSOC-TP-R，和拍照键 soc:touch-key 无关，系统不抢、不拍照）。

    一次滑动的事件行（眼镜时钟 t 在 ~100 ms 内）：NOTIFICATION(83) DOWN/UP → 同方向 DPAD 两对 → 垂直方向 DPAD 一对，例如
      往后滑（往耳朵）：83, LEFT(21), LEFT(21), UP(19)        往前滑（往眼睛）：83, RIGHT(22), RIGHT(22), DOWN(20)
    方向对应（21/19 后滑、22/20 前滑）在真机上核对过。
    规则：一次手势只报一次 —— 第一个 DPAD DOWN 就报（快），离上一个 DPAD 不到 gap_ms 的算同一次手势，不再报。"""

    def __init__(self, fwd_codes=(22, 20), back_codes=(21, 19), gap_ms=400):
        self.fwd = set(int(x) for x in fwd_codes)
        self.back = set(int(x) for x in back_codes)
        self.gap_ms = int(gap_ms)
        self.last_t = None

    def feed(self, ev):
        """→ (SWIPE, {"dir": FWD|BACK, "code", "seq"}) 或 None。"""
        if ev.get("type") != "glass_key":
            return None
        k = parse_key(ev.get("msg") or "")
        if not k or k["action"] != "DOWN" or k["code"] not in (self.fwd | self.back):
            return None
        t = k["t"] if k["t"] is not None else int(ev.get("ts") or 0)
        same = self.last_t is not None and 0 <= t - self.last_t < self.gap_ms
        self.last_t = t
        if same:
            return None
        return SWIPE, {"dir": FWD if k["code"] in self.fwd else BACK, "code": k["code"], "name": k["name"], "seq": ev.get("seq")}
