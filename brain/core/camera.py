"""拍照：所有 /photo 都从这里走（场景定时拍、快反拍、哨兵临时要一张），外加感知哈希去重和拍照策略夹值。

- 串行：同一时刻只发一个 /photo（手机 / 眼镜相机并发拍照行为没验证过）。别人正在拍时再来要，就等那一张、一起用
- 统计：拍了几张、成功几张、超时几次、出错几次（超时沿用 fast.photo_timeout_ms）
- 去重：dHash（64 位差分哈希）。装了 imagehash 就用它，没有就用 Pillow（+ numpy）自己算；Pillow 都没有就不去重
  「跟上一张送模型的照片足够像」= 汉明距离 ≤ scene.dedup_max_dist → 只存档、不送模型
- 撞车：主人那一下被眼镜系统抢去拍它自己的照片时，CXR 这张会被眼镜默默丢掉。
  发出 /photo 前 collision_pre_s（3）秒到发出后 collision_window_s（2）秒内，/events 里出现取消 UP 或 SPRITE_BUTTON_CLICK 广播
  = 撞车：CXR 这张照样等着（偶尔 CXR 赢，2～3 秒就回来了）；等到系统那张拍完（/sdklog 出现
  「onCurrentScenesNotify: isNullOrEmpty」，没有就从信号起固定等 collision_wait_s=6 秒）还没回来，就 POST /photo/cancel
  （0.5.2；老 App 没有就等它超时）再补拍一次。decisions.jsonl 记 type=photo_collided
- 眼镜帧后端：[scene] photo_source = "glass_hires" 时，场景开着期间
  （SceneMode.start → glass_begin，stop → glass_end）take() 不再走系统拍照 /photo，改从眼镜自己开的相机取：
  POST /ear/cam?on=1&owner=scene&hi_ready=1 登记 → 后台长轮询 /ear/frame 保最新小图（480×640）→ 要照片时 GET /ear/frame?hires=1
  拍一张高清（整场同一个尺寸 glass_hi_w×glass_hi_h，换尺寸眼镜要重开相机会话）。没有快门声、不弹缩略图、不占系统相机 30 秒。
  · 定时拍（interval / floor / voice_new）：手上小图和上次拍高清时的小图比，没变就不拍高清（只存档小图，shot.unchanged）
  · 快反单击 / 口头指令：高清 glass_press_hires_s（4）秒没回，用按下前后 ≤ glass_preview_max_age_s（2）秒的小图
  · 哨兵：10 秒内的高清或小图直接用
  · 帧龄一律按手机时钟算（X-Server-Time − X-Frame-Rx-At）：眼镜灭屏时手机照样回十几分钟前的旧帧，旧帧绝不当照片
  · 眼镜相机开不了（灭屏 paused_bg / 没权限 no_perm）：按 glass_bg_photo 退回系统拍照（默认只有主人主动要的才退）
  · 取帧开着（running / starting / waiting_retry）时绝不调 /photo；手机 / 眼镜版本不够 → 这场退回系统拍照
"""
import collections
import io
import re
import threading
import time

from .phone import CamError, PhoneError, Unsupported
from .util import log

try:
    from PIL import Image
except Exception:  # noqa: BLE001  Pillow 是可选依赖
    Image = None
try:
    import numpy as _np
except Exception:  # noqa: BLE001
    _np = None
try:
    import imagehash as _imagehash
except Exception:  # noqa: BLE001
    _imagehash = None

HASH_BITS = 64


def hash_backend():
    if _imagehash is not None and Image is not None:
        return "imagehash"
    if Image is not None:
        return "pillow+numpy" if _np is not None else "pillow"
    return None


def dhash(data, size=8):
    """JPEG 字节 → 64 位 dHash 整数；解不了图返回 None。"""
    if Image is None or not data:
        return None
    try:
        im = Image.open(io.BytesIO(data))
        try:
            im.draft("L", (size * 16, size * 16))     # JPEG 解码时直接缩小，1920×1080 也只要几毫秒
        except Exception:  # noqa: BLE001
            pass
        if _imagehash is not None:
            return int(str(_imagehash.dhash(im, hash_size=size)), 16)
        im = im.convert("L").resize((size + 1, size), Image.BILINEAR)
        if _np is not None:
            a = _np.asarray(im, dtype=_np.int16)
            bits = (a[:, 1:] > a[:, :-1]).flatten()
        else:
            px = list(im.getdata())
            bits = [px[r * (size + 1) + c + 1] > px[r * (size + 1) + c] for r in range(size) for c in range(size)]
        v = 0
        for b in bits:
            v = (v << 1) | int(bool(b))
        return v
    except Exception as e:  # noqa: BLE001
        log.debug("dHash 失败：%s", e)
        return None


def sharpness(data, long_side=960):
    """清晰度（拍糊补拍用）：灰度缩到长边 long_side 像素后，拉普拉斯方差 ÷ 灰度方差 × 1000（按对比度归一，
    暗、低对比的清楚照片不会被当成糊的）。越大越清楚；算不了（没 Pillow / numpy、解不了图）返回 None。约 10～15 毫秒。
     拿 41 张真机照片标定：运动模糊的 9 张全 ≤ 12.0，
    正常的 27 张全 ≥ 18.7，大白墙 / 白屏这类没纹理的 2～14.5（判成糊也无妨：本来就没信息）。阈值取 15。"""
    if Image is None or _np is None or not data:
        return None
    try:
        im = Image.open(io.BytesIO(data))
        try:
            im.draft("L", (long_side, long_side))
        except Exception:  # noqa: BLE001
            pass
        im = im.convert("L")
        w, h = im.size
        k = long_side / max(w, h)
        if k < 1:
            im = im.resize((max(1, round(w * k)), max(1, round(h * k))), Image.BOX)
        a = _np.asarray(im, dtype=_np.float32)
        if a.shape[0] < 3 or a.shape[1] < 3:
            return None
        lap = -4 * a[1:-1, 1:-1] + a[:-2, 1:-1] + a[2:, 1:-1] + a[1:-1, :-2] + a[1:-1, 2:]
        return round(float(lap.var() / (a.var() + 1.0) * 1000.0), 1)
    except Exception as e:  # noqa: BLE001
        log.debug("清晰度算不了：%s", e)
        return None


def hamming(a, b):
    if a is None or b is None:
        return None
    return (a ^ b).bit_count()


# ---------------------------------------------------------------- 眼镜帧后端（场景）
GLASS_MIN_VER = "0.5.3"
GLASS_BAD = ("paused_bg", "no_perm")          # 眼镜相机开不了：界面不在前台（灭屏 / 转后台）、没相机权限
PRESS_REASONS = ("press", "voice_command", "command")      # 主人主动要的：高清等 4 秒，没回就用小图；灭屏时可退回系统拍照
SAME_REASONS = ("interval", "floor", "voice_new")          # 定时类：画面没变就不拍高清


class CameraSkip(PhoneError):
    """眼镜相机这会儿开不了（灭屏 / 没权限），这张按 glass_bg_photo 不退回系统拍照：跳过（不算拍照失败）。"""


class _GlassBad(Exception):
    """内部：高清拍不了且原因是眼镜相机开不了（state）或版本不够（unsupported）。"""

    def __init__(self, state, msg=""):
        super().__init__(msg or state)
        self.state = state


def _ver_ge(v, need):
    def t(x):
        return tuple(int(p) for p in re.findall(r"\d+", str(x or ""))[:3]) or (0,)
    return v is not None and t(v) >= t(need)


def frame_age_s(fr):
    """/ear/frame 回的帧在手机上放了多久（秒）：同一个手机时钟比，X-Server-Time − X-Frame-Rx-At（不比两台机器的时钟）。
    真机：眼镜灭屏时相机开不了，手机照样回上一次存的帧（见过 800 多秒前的）。缺字段 / 负数 → None（不认，当旧帧）。"""
    try:
        st, rx = int(fr.get("server_time") or 0), int(fr.get("rx_at") or 0)
    except (TypeError, ValueError, AttributeError):
        return None
    if st <= 0 or rx <= 0 or st < rx:
        return None
    return (st - rx) / 1000.0


def glass_kind(reason):
    """拍照理由 → press（主人主动要）/ retake（拍糊补拍）/ timer（定时类，可判「没变不拍」）/ event（其余：首张、转头、哨兵…）。"""
    r = str(reason or "")
    if r.endswith("_retake"):
        return "retake"
    if r in PRESS_REASONS:
        return "press"
    if r in SAME_REASONS:
        return "timer"
    return "event"


class GlassFrames:
    """场景模式用的眼镜取帧（持有者 owner=scene）：登记 → 后台长轮询 GET /ear/frame 保最近几帧小图 → 释放。
    - 手机按持有者引用计数：释放只放自己，漫游（walk）/ 待命单击（quick）各管各的；手机丢了登记（App 重启 / 租期过了）
      → 下次轮询发现 X-Cam-Holders 里没有自己就重新登记；长轮询带 owner 顺带续租
    - 手机没有 /ear/cam、眼镜回 GLASS_UNSUPPORTED → unsupported（Camera 这场退回系统拍照）
    - 帧时间按手机时钟算龄：t = 现在 − (X-Server-Time − X-Frame-Rx-At) − 传输耗时；缺字段的帧 t = 0（当成很旧，不用）"""
    BACKOFF = (2, 5, 10, 30)

    def __init__(self, phone, params, owner="scene", wait_ms=3000, keep=16, clock=time.time):
        self.phone, self.params, self.owner = phone, dict(params), owner
        self.wait_ms = int(wait_ms)
        self.clock = clock
        self.frames = collections.deque(maxlen=keep)
        self.lock = threading.Lock()
        self.reg_lock = threading.Lock()
        self.stop_ev = threading.Event()
        self.wake = threading.Event()
        self.reg_ev = threading.Event()        # 登记上了（第一张高清要等它）
        self.paused = False
        self.unsupported = None                # 版本不够的原因
        self.cam_state, self.cam_reason = "", ""
        self.state = "init"
        self.after, self.epoch = None, None
        self.fails = 0
        self.n = 0                             # 本地帧计数（每收一帧 +1）
        self.ref = None                        # 上次拍高清时手上的小图 {n, hash, t}：「没变不拍高清」的参照
        self.hires_t = 0.0                     # 上次拍成高清的时刻
        self.stats = collections.Counter()
        self._reg = False
        self._warn_at = {}
        self._th = None

    # ---- 对外
    def start(self):
        self._th = threading.Thread(target=self._run, name="scene-glass", daemon=True)
        self._th.start()

    def stop(self, why="stop", wait_s=2.0):
        """停轮询并释放 owner（另起线程发，最多等 wait_s 秒；没发出去手机租期到了自动放）。"""
        self.stop_ev.set()
        self.wake.set()
        done = threading.Event()

        def go():
            try:
                self._release(why)
            finally:
                done.set()
        threading.Thread(target=go, name="scene-glass-off", daemon=True).start()
        done.wait(wait_s)
        self.state = "stopped"

    def pause(self, on):
        """摘下眼镜暂停：释放 owner（省电），戴回重新登记。"""
        self.paused = bool(on)
        self.wake.set()

    @property
    def registered(self):
        return self._reg

    def latest(self):
        with self.lock:
            return self.frames[-1] if self.frames else None

    def fresh(self, max_age_s, now=None):
        """最新一帧，且帧龄 ≤ max_age_s；否则 None（旧帧拒用）。"""
        f = self.latest()
        now = self.clock() if now is None else now
        return f if f is not None and now - f["t"] <= max_age_s else None

    def since(self, t0):
        """t0 之后（含）拍到的最新一帧，没有 → None。"""
        f = self.latest()
        return f if f is not None and f["t"] >= t0 else None

    def max_diff_after(self, n):
        """本地序号 n 之后收到的帧里，眼镜报的最大变化量（X-Frame-Diff，相对眼镜上一张传出的帧）；没有 → None。"""
        with self.lock:
            ds = [f.get("diff") for f in self.frames if f["n"] > n and isinstance(f.get("diff"), (int, float)) and f["diff"] >= 0]
        return max(ds) if ds else None

    def note_hires(self, now=None, max_age_s=8.0):
        """拍成一张高清：记下这时手上的小图当「没变不拍」的参照（手上没有够新的小图 → 没参照，下次定时照拍）。"""
        now = self.clock() if now is None else now
        self.hires_t = now
        f = self.fresh(max_age_s, now)
        if f is not None:
            Camera.ensure_hash(f)
        self.ref = {"n": f["n"], "hash": f.get("hash"), "t": f["t"]} if f is not None and f.get("hash") is not None else None

    def register_now(self):
        """高清回 CAM_OFF（手机名单里没有我们）：不等轮询线程，当场补登记（连不上不退避等待，调用方自己有时限）。"""
        if not self.stop_ev.is_set() and not self.paused:
            self._register(backoff=False)

    def mark_unsupported(self, why):
        if not self.unsupported:
            self.unsupported = why
            self.state = "unsupported"
            log.warning("场景拍照：%s → 这次场景退回系统拍照（有快门声）", why)
        self.wake.set()

    def snapshot(self):
        f = self.latest()
        return dict(self.stats, owner=self.owner, state=self.state, cam_state=self.cam_state, cam_reason=self.cam_reason[:80],
                    registered=self._reg, paused=self.paused, unsupported=self.unsupported,
                    latest_age_s=round(self.clock() - f["t"], 1) if f is not None else None,
                    has_ref=self.ref is not None)

    # ---- 内部
    def _warn(self, key, msg, *a, every=30.0):
        now = self.clock()
        if now - self._warn_at.get(key, -1e9) >= every:
            self._warn_at[key] = now
            log.warning(msg, *a)

    def _backoff(self, why):
        self.fails += 1
        d = self.BACKOFF[min(self.fails, len(self.BACKOFF)) - 1]
        self.state = "waiting_retry"
        self._warn("retry", "场景取帧：%s（%s 秒后重试，连续 %d 次）", why, d, self.fails)
        self.stop_ev.wait(d)

    def _register(self, backoff=True):
        with self.reg_lock:
            try:
                o = self.phone.cam(on=True, owner=self.owner, wait_ms=2500, **self.params)
            except Unsupported:
                self.mark_unsupported("手机 GlassPhone 没有 /ear/cam（要 ≥ 0.7.4）")
                return
            except PhoneError as e:
                if backoff:
                    self._backoff(f"开眼镜相机连不上手机：{e}")
                return
            if o.get("code") == "GLASS_UNSUPPORTED":
                self.mark_unsupported(o.get("message") or f"眼镜 GlassEar 太老（要 ≥ {GLASS_MIN_VER}）")
                return
            cam = o.get("cam") or {}
            with self.lock:
                self._reg = True
                self.fails = 0
                self.cam_state = cam.get("glass_state") or self.cam_state
                self.cam_reason = cam.get("glass_reason") or ""
            self.reg_ev.set()
            self.stats["registers"] += 1
            self.state = "on" if o.get("ok") else "waiting"
            log.info("场景取帧：眼镜相机已登记（%s，眼镜 %s%s）", self.owner, self.cam_state or "?",
                     "" if o.get("ok") else f"，{o.get('code')} {o.get('message') or ''}".rstrip())
        if self.stop_ev.is_set() or self.paused:
            self._release("stop-race")

    def _release(self, why):
        with self.lock:
            self._reg = False
        self.reg_ev.clear()
        try:
            self.phone.cam(on=False, owner=self.owner, wait_ms=1500)
            self.stats["releases"] += 1
            log.info("场景取帧：释放眼镜相机（%s，%s）", self.owner, why)
        except PhoneError as e:
            log.warning("场景取帧：释放 %s 没发出去（%s）：%s（手机租期 %s 秒后自动释放）", self.owner, why, e,
                        self.params.get("lease_s"))

    def _poll(self):
        try:
            fr = self.phone.frame(after=self.after, wait_ms=self.wait_ms, owner=self.owner, epoch=self.epoch)
        except Unsupported:
            self.mark_unsupported("手机 GlassPhone 没有 /ear/frame（要 ≥ 0.7.4）")
            return
        except PhoneError as e:
            if self.stop_ev.is_set():
                return                       # 已经在收：最后一次长轮询被打断不算错
            self.stats["errors"] += 1
            self._warn("poll", "场景取帧：取帧失败：%s", e)
            self.stop_ev.wait(2.0)
            return
        now = self.clock()
        with self.lock:
            if fr.get("cam_state"):
                self.cam_state = fr["cam_state"]
            if fr.get("epoch") and fr["epoch"] != self.epoch:
                if self.epoch is not None:
                    log.info("场景取帧：手机 App 重启过（epoch 变了），帧序号从头认")
                    self.after = None
                self.epoch = fr["epoch"]
            lost = not fr.get("cam_wanted") or self.owner not in (fr.get("holders") or [])
            if lost and self._reg and not self.stop_ev.is_set():
                self.stats["reregister"] += 1
                self._warn("rereg", "场景取帧：手机名单里没有 %s（手机重启 / 租期过了？），重新登记", self.owner)
                self._reg = False
                self.reg_ev.clear()
        data = fr.get("data")
        if data is None:
            self.stats["empty"] += 1
            return
        age = frame_age_s(fr)
        t = now - age - (fr.get("xfer_ms") or 0) / 1000.0 if age is not None else 0.0
        with self.lock:
            self.n += 1
            self.frames.append({"data": data, "t": t, "n": self.n, "phone_seq": fr.get("seq"), "why": fr.get("why"),
                                "diff": fr.get("diff"), "w": fr.get("w"), "h": fr.get("h"), "q": fr.get("q"),
                                "xfer_ms": fr.get("xfer_ms"), "age_at_rx_s": age})
        if fr.get("seq") is not None:
            self.after = fr["seq"]
        self.stats["frames"] += 1
        self.stats["bytes"] += len(data)

    def _run(self):
        try:
            while not self.stop_ev.is_set() and not self.unsupported:
                if self.paused:
                    if self._reg:
                        self._release("摘下暂停")
                    self.state = "paused"
                    self.wake.wait(1.0)
                    self.wake.clear()
                    continue
                if not self._reg:
                    self._register()
                    continue
                self._poll()
        except Exception:  # noqa: BLE001
            log.exception("场景取帧循环出错")
        finally:
            if self._reg and not self.stop_ev.is_set():
                self._release("循环结束")


def clamp_policy(p, lo=5, hi=120, default_s=30):
    """慢思考给的拍照策略 → 合法值。mode 只认 interval / silent；interval_s 夹在 [lo, hi]。"""
    p = p if isinstance(p, dict) else {}
    mode = str(p.get("mode") or "interval").strip().lower()
    if mode not in ("interval", "silent"):
        mode = "interval"
    try:
        iv = float(p.get("interval_s"))
        if iv != iv:          # NaN
            raise ValueError
    except (TypeError, ValueError):
        iv = float(default_s)
    iv = max(float(lo), min(float(hi), iv))
    return {"mode": mode, "interval_s": iv, "watch": str(p.get("watch") or "")[:200],
            "reason": str(p.get("reason") or "")[:200]}


class Camera:
    def __init__(self, phone, cfg, signals=None, store=None):
        self.phone = phone
        self.cfg = cfg
        self.f = cfg["fast"]
        self.sc = cfg.get("scene", {})
        self.signals = signals         # core.keys.KeySignals：取消 UP / SPRITE_BUTTON_CLICK（撞车信号）；None = 不判撞车
        self.store = store             # 记 decisions.jsonl（撞车）
        self.max_dist = int(cfg.get("scene", {}).get("dedup_max_dist", 8))
        self.blur_min = float(cfg.get("scene", {}).get("blur_min_sharp", 15))   # 清晰度低于它 = 拍糊了（场景拍照补拍、不送模型）
        self.last_blurry = None        # 最近一张判糊的照片（只存档；不进 last，所以不会被定时轮 / 哨兵快反拿去送模型）
        self._cv = threading.Condition()
        self._inflight = None          # {"done": Event, "shot": .., "error": .., "t0": ..}
        self.last = None               # 最近一张成功的照片 shot
        self.last_sent = None          # 最近一张真正送进模型（Gemini / codex）的照片 shot
        self.stats = {"requests": 0, "ok": 0, "timeouts": 0, "errors": 0, "joined": 0, "reused": 0, "sent": 0,
                      "collided": 0, "collided_retake_ok": 0, "blurry": 0}
        self._seq = 0
        self.glass = None              # GlassFrames：场景开着且 [scene] photo_source = glass_hires 时（glass_begin / glass_end）
        self.glass_note = None         # 这场没走眼镜帧的原因（配置 / 版本不够）

    # ------------------------------------------------------------ 眼镜帧后端（场景）
    def _sc(self, k, default):
        v = self.sc.get(k)
        return default if v is None else v

    def glass_wanted(self):
        return str(self.sc.get("photo_source") or "phone_photo").strip().lower() in ("glass_hires", "glass")

    def glass_unsupported_why(self):
        """手机 / 眼镜确定不支持 → 原因；够 / 还不知道 → None（不知道就先试，轮询线程试出来再退回）。"""
        if not hasattr(self.phone, "frame_hires") or not hasattr(self.phone, "cam"):
            return "手机对象没有取帧接口"
        caps = getattr(self.phone, "caps", None) or {}
        if caps.get("ear_cam") is False or caps.get("/ear/cam") is False:
            return "手机 GlassPhone 没有 /ear/cam（要 ≥ 0.7.4）"
        if caps.get("ear_hires") is False:
            return "手机 GlassPhone 没有高清帧 hires=1（要 ≥ 0.7.4）"
        gv = getattr(self.phone, "glass_ver", None)
        if gv and not _ver_ge(gv, GLASS_MIN_VER):
            return f"眼镜 GlassEar {gv} 没有连续取帧（要 ≥ {GLASS_MIN_VER}）"
        return None

    def glass_params(self):
        """登记 owner=scene 的参数。小图同漫游（640×480 q60，1 帧/秒，不变 5 秒保活一帧）；hi_ready 常备高清那路，
        尺寸 glass_hi_w×glass_hi_h（传感器方向）整场不变——眼镜端换尺寸要关了相机重开会话（CamStream.requestHires）。
        rot 没单独配就跟 [walk] glass_rot（画面倒了两边一起改）。"""
        wk = self.cfg.get("walk") or {}
        return {"fps": self._sc("glass_fps", 1), "w": self._sc("glass_w", 640), "h": self._sc("glass_h", 480),
                "q": self._sc("glass_q", 60), "thr": self._sc("glass_thr", 0.15), "keep_s": self._sc("glass_keep_s", 5),
                "kbps": self._sc("glass_kbps", 200), "rot": self.sc.get("glass_rot") or wk.get("glass_rot") or "auto",
                "lease_s": self._sc("glass_lease_s", 60), "hi_ready": True, "hi_w": int(self._sc("glass_hi_w", 1280)),
                "hi_h": int(self._sc("glass_hi_h", 720)), "hi_q": int(self._sc("glass_hi_q", 70))}

    def glass_begin(self, owner="scene"):
        """场景开始：photo_source = glass_hires 就登记眼镜相机（后台线程，不卡开场景），之后 take() 走眼镜帧。
        → GlassFrames（走眼镜帧）或 None（配置是 phone_photo / 版本不够：照旧系统拍照）。"""
        self.glass_end("重新开始")
        if not self.glass_wanted():
            self.glass_note = "photo_source=phone_photo"
            return None
        why = self.glass_unsupported_why()
        if why:
            self.glass_note = why
            log.warning("场景拍照：%s → 这次场景还走系统拍照（有快门声）", why)
            return None
        g = GlassFrames(self.phone, self.glass_params(), owner=owner, wait_ms=int(self._sc("glass_wait_ms", 3000)))
        with self._cv:
            self.glass = g
        self.glass_note = None
        g.start()
        log.info("场景拍照走眼镜自己的相机（%s，高清 %sx%s q%s）", owner, g.params["hi_w"], g.params["hi_h"], g.params["hi_q"])
        return g

    def glass_end(self, why=""):
        """场景结束：停轮询、释放 owner（最多等 2 秒）。→ 这场的取帧统计（没开过 → None）。"""
        with self._cv:
            g, self.glass = self.glass, None
        if g is None:
            return None
        g.stop(why, wait_s=float(self._sc("glass_release_wait_s", 2.0)))
        snap = g.snapshot()
        log.info("场景拍照：眼镜相机收了（%s）：%s", why, snap)
        return snap

    def glass_pause(self, on):
        g = self.glass
        if g is not None:
            g.pause(on)

    def _glass_live(self):
        g = self.glass
        return g if g is not None and not g.unsupported else None

    def glass_snapshot(self):
        g = self.glass
        return g.snapshot() if g is not None else None

    # ------------------------------------------------------------ 拍
    def take(self, reason, max_age_s=0.0, timeout_ms=None, check_sharp=False):
        """→ shot dict：data、t（拍完的 time.time()）、hash、phone_ms、ms、reason、seq、reused（None / recent / inflight / preview）。
        失败抛 PhoneError（眼镜相机开不了、按配置跳过 → CameraSkip）。max_age_s > 0：最近一张够新就直接用。
        check_sharp=True（场景拍照）：算清晰度 sharp，低于门槛记 blurry=True，这张不进 last（不会被拿去送模型）。
        眼镜帧后端开着时另带 src（glass_hires / glass_preview / phone_photo）；定时类画面没变 → unchanged=True（小图，只存档）。"""
        g = self._glass_live()
        with self._cv:
            now = time.time()
            if max_age_s and self.last and now - self.last["t"] <= max_age_s:
                self.stats["reused"] += 1
                return dict(self.last, reused="recent")
        if g is not None and max_age_s and reason == "sentinel":
            pv = g.fresh(max_age_s)              # 哨兵：10 秒内的小图也直接用，不另拍高清
            if pv is not None:
                with self._cv:
                    self.stats["reused"] += 1
                    self.stats["glass_reused_preview"] = self.stats.get("glass_reused_preview", 0) + 1
                return self._frame_shot(g, pv, reason, self._seq, time.perf_counter(), False, "glass_preview",
                                        update_last=False, reused="preview")
        with self._cv:
            fl = self._inflight
            mine = fl is None
            if mine:
                fl = {"done": threading.Event(), "shot": None, "error": None, "t0": now, "reason": reason}
                self._inflight = fl
            else:
                self.stats["joined"] += 1
        if not mine:
            tmo = 2 * (timeout_ms or self.f["photo_timeout_ms"]) / 1000 + float(self.f.get("collision_wait_s", 6)) + 12
            fl["done"].wait(tmo)
            if fl["shot"] is not None:
                return dict(fl["shot"], reused="inflight", joined_reason=reason)
            raise PhoneError(f"等别人那张照片失败：{fl['error'] or '超时'}")
        try:
            shot = self._capture(reason, timeout_ms, check_sharp, g)
            fl["shot"] = shot
            return shot
        except Exception as e:
            fl["error"] = str(e)
            raise
        finally:
            with self._cv:
                self._inflight = None
            fl["done"].set()

    def _capture(self, reason, timeout_ms=None, check_sharp=False, g=None):
        if g is not None and not g.unsupported:
            return self._capture_glass(g, reason, timeout_ms, check_sharp)
        return self._capture_phone(reason, timeout_ms, check_sharp)

    def _next_seq(self):
        with self._cv:
            self.stats["requests"] += 1
            self._seq += 1
            return self._seq

    def _bump(self, key, n=1):
        with self._cv:
            self.stats[key] = self.stats.get(key, 0) + n

    # ------------------------------------------------------------ 眼镜帧拍照（场景）
    def _capture_glass(self, g, reason, timeout_ms=None, check_sharp=False):
        """眼镜帧后端拍一张。取帧开着时这里绝不调 /photo；只有眼镜相机开不了（灭屏 / 没权限）且 glass_bg_photo 允许、
        或版本不够（手机撤了登记）时才走 _capture_phone。"""
        kind = glass_kind(reason)
        seq = self._next_seq()
        t0, t_req = time.perf_counter(), time.time()
        if g.paused or g.cam_state in GLASS_BAD:
            return self._glass_bad(g, reason, kind, seq, timeout_ms, check_sharp, "paused" if g.paused else g.cam_state)
        if kind == "timer":
            same = self._glass_same(g, t_req)
            if same is not None:
                shot = self._frame_shot(g, same["frame"], reason, seq, t0, False, "glass_preview", update_last=False,
                                        unchanged=True, same_dist=same["dist"], same_max_diff=same["max_diff"],
                                        since_hires_s=round(same["since_hires_s"], 1))
                self._bump("glass_same")
                log.info("场景拍照（%s）：画面没变（小图和上次拍高清时相差 %s/64，眼镜报变化最大 %s，%.0f 秒前拍过高清），不拍高清",
                         reason, same["dist"], same["max_diff"], same["since_hires_s"])
                return shot
        q = int(self._sc("glass_hi_q_press", 85) if kind == "press" else self._sc("glass_hi_q", 70))
        age = float(self._sc("glass_preview_max_age_s", 2.0))
        extra = {}
        try:
            if kind == "press":
                fr, src, extra = self._hires_press(g, reason, t_req, q)
            else:
                fr, src = self._hires(g, q, time.time() + float(self._sc("glass_start_wait_s", 3.0))), "glass_hires"
        except _GlassBad as e:
            if e.state == "unsupported":
                self._bump("glass_unsupported_fallback")
                return self._capture_phone(reason, timeout_ms, check_sharp, seq=seq,
                                           extra={"src": "phone_photo", "glass_fallback": "unsupported"})
            return self._glass_bad(g, reason, kind, seq, timeout_ms, check_sharp, e.state)
        except PhoneError as e:
            pv = g.since(t_req - age)
            self._bump("glass_hires_fail")
            if pv is None:
                msg = str(e)
                with self._cv:
                    self.stats["timeouts" if ("TIMEOUT" in msg.upper() or "超时" in msg) else "errors"] += 1
                raise PhoneError(f"眼镜高清没拍成（{msg[:160]}），也没有 {age:.0f} 秒内的小图") from None
            fr, src, extra = pv, "glass_preview", {"fallback": f"高清没拍成：{str(e)[:120]}"}
        shot = self._frame_shot(g, fr, reason, seq, t0, check_sharp, src, **extra)
        if src == "glass_hires":
            g.note_hires(max_age_s=float(self._sc("glass_same_max_age_s", 8.0)))
        return shot

    def _frame_shot(self, g, fr, reason, seq, t0, check_sharp, src, update_last=True, **extra):
        """眼镜帧（小图或高清）→ shot。update_last=False：不进 last（没变的小图 / 哨兵复用的小图只用一次）。"""
        data = fr["data"]
        hi = src == "glass_hires"
        ms = int((time.perf_counter() - t0) * 1000)
        h = fr.get("hash")
        if h is None and reason != "press":
            h = dhash(data)
        bm = float(self._sc("glass_blur_min_sharp", 15) if hi else self._sc("glass_preview_blur_min_sharp", 13.5))
        shot = {"data": data, "t": fr["t"] if fr.get("t") else time.time(), "hash": h, "phone_ms": fr.get("hires_ms") if hi else None,
                "ms": ms, "reason": reason, "seq": seq, "reused": None, "bytes": len(data), "collided": None, "src": src,
                "w": fr.get("w"), "h": fr.get("h"), "q": fr.get("q"), "glass_state": g.cam_state, "blur_min": bm}
        if hi:
            shot.update(hires_id=fr.get("hires_id"), rotated_by=fr.get("rotated_by"), xfer_ms=fr.get("xfer_ms"))
        shot.update(extra)
        if check_sharp:
            sh = sharpness(data)
            shot["sharp"] = sh
            shot["blurry"] = sh is not None and sh < bm
        if update_last:
            with self._cv:
                self.stats["ok"] += 1
                self.stats[src] = self.stats.get(src, 0) + 1
                if shot.get("blurry"):
                    self.stats["blurry"] += 1
                    self.last_blurry = shot
                else:
                    self.last = shot
            log.info("场景取图（%s）：%s %sx%s q%s %d KB，清晰度 %s（门槛 %s）%d ms%s", reason, src, shot["w"], shot["h"], shot["q"],
                     len(data) // 1024, shot.get("sharp"), bm, ms, f"，{extra['fallback']}" if extra.get("fallback") else "")
        return shot

    def _glass_same(self, g, now):
        """定时类拍照前判「画面没变」：手上最新小图（≤ glass_same_max_age_s 秒、相机 running）和上次拍高清时的小图比，
        dHash 相差 ≤ glass_same_max_dist 且这期间眼镜报的变化量都 < glass_same_diff，且离上次高清 < glass_same_max_skip_s
        → {frame, dist, max_diff, since_hires_s}；变了 / 判断不了（没参照、小图太旧、相机不在跑）→ None（照拍高清）。"""
        ref = g.ref
        if ref is None or g.cam_state != "running":
            return None
        since = now - g.hires_t
        if since >= float(self._sc("glass_same_max_skip_s", 60)):
            return None
        pv = g.fresh(float(self._sc("glass_same_max_age_s", 8.0)), now)
        if pv is None:
            return None
        d = 0 if pv["n"] == ref["n"] else hamming(self.ensure_hash(pv), ref["hash"])
        if d is None or d > int(self._sc("glass_same_max_dist", self.max_dist)):
            return None
        mx = g.max_diff_after(ref["n"])
        if mx is not None and mx >= float(self._sc("glass_same_diff", 0.2)):
            return None
        return {"frame": pv, "dist": d, "max_diff": mx, "since_hires_s": since}

    def _hires_once(self, g, q):
        fr = self.phone.frame_hires(w=int(g.params["hi_w"]), h=int(g.params["hi_h"]), q=q,
                                    wait_ms=int(self._sc("glass_hires_wait_ms", 8000)), owner=g.owner)
        if not fr.get("data"):
            raise PhoneError("高清回包没有图")
        age = frame_age_s(fr)
        fr["t"] = time.time() - (age if age is not None and age < 30 else 0.0)
        return fr

    def _hires(self, g, q, until):
        """拍一张高清（尺寸 = 登记时的 hi_w×hi_h）。还没登记上 / 相机在开 / 上一张高清没出完 / 手机名单丢了 → 等一下再要，最多到 until。
        眼镜灭屏 / 没权限 → _GlassBad(state)；版本不够 → _GlassBad("unsupported")；其余失败抛 PhoneError。"""
        while True:
            if g.stop_ev.is_set():
                raise PhoneError("场景取帧已停（场景关了），这张不拍")
            if not g.reg_ev.is_set():
                g.reg_ev.wait(max(0.0, min(until - time.time(), 3.0)))
            self._bump("glass_hires_req")
            try:
                return self._hires_once(g, q)
            except Unsupported:
                g.mark_unsupported("手机 GlassPhone 没有 /ear/frame 高清（要 ≥ 0.7.4）")
                raise _GlassBad("unsupported") from None
            except CamError as e:
                code, msg = e.code, str(e)
                if code == "GLASS_UNSUPPORTED":
                    g.mark_unsupported(msg)
                    raise _GlassBad("unsupported") from None
                m = re.search(r"cam_([a-z_]+)", msg)
                st = m.group(1) if m else ""
                if code == "CAM_NOT_RUNNING" and st in GLASS_BAD:
                    g.cam_state = st
                    raise _GlassBad(st, msg) from None
                retry = code in ("CAM_OFF", "HIRES_BUSY") or (code == "CAM_NOT_RUNNING" and st in ("", "off", "starting"))
                if not retry or time.time() + 0.4 >= until:
                    raise
                if code == "CAM_OFF":
                    g.register_now()            # 手机名单里没有我们（租期过了 / App 重启 / 还没登记上）：当场补登记
                time.sleep(0.4)

    def _hires_press(self, g, reason, t_req, q):
        """快反单击 / 口头指令：高清最多等 glass_press_hires_s（4）秒；没回来就用按下前后 ≤ glass_preview_max_age_s（2）秒拍到的小图；
        那时也没有这样的小图就接着等，高清和新小图谁先到用谁。晚到的高清仍记进 last（定时轮 / 哨兵还能用）。→ (帧, 来源, 附注)"""
        press_s = float(self._sc("glass_press_hires_s", 4.0))
        age = float(self._sc("glass_preview_max_age_s", 2.0))
        box = {}
        done = threading.Event()

        def work():
            try:
                box["fr"] = self._hires(g, q, time.time() + float(self._sc("glass_start_wait_s", 3.0)))
            except BaseException as e:  # noqa: BLE001
                box["e"] = e
            finally:
                done.set()
            if box.get("abandoned") and "fr" in box:
                try:
                    self._frame_shot(g, box["fr"], reason + "_late", self._next_seq(), time.perf_counter(), True, "glass_hires")
                    g.note_hires(max_age_s=float(self._sc("glass_same_max_age_s", 8.0)))
                    log.info("快反（%s）晚到的高清 %d KB 记进最近一张（这次快反已用小图）", reason, len(box["fr"]["data"]) // 1024)
                except Exception as e2:  # noqa: BLE001
                    log.debug("晚到的高清没记上：%s", e2)
        threading.Thread(target=work, name="press-hires", daemon=True).start()
        if not done.wait(press_s):
            while not done.is_set():
                pv = g.since(t_req - age)
                if pv is not None:
                    box["abandoned"] = True
                    self._bump("glass_press_preview")
                    log.info("快反（%s）：高清 %.0f 秒没回，先用 %.1f 秒前的小图", reason, press_s, time.time() - pv["t"])
                    return pv, "glass_preview", {"fallback": f"高清 {press_s:.0f} 秒没回"}
                done.wait(0.1)
        if "fr" in box:
            return box["fr"], "glass_hires", {}
        e = box.get("e")
        if isinstance(e, _GlassBad):
            raise e
        pv = g.since(t_req - age)
        if pv is not None:
            self._bump("glass_press_preview")
            return pv, "glass_preview", {"fallback": f"高清没拍成：{str(e)[:120]}"}
        raise e if isinstance(e, Exception) else PhoneError("高清没拍成")

    def _glass_bad(self, g, reason, kind, seq, timeout_ms, check_sharp, state):
        """眼镜相机开不了（灭屏 paused_bg / 没权限 no_perm / 摘下暂停）：此刻眼镜没在用相机，系统拍照撞不到它。
        glass_bg_photo = press（默认，主人主动要的才退回系统拍照）/ all / none。不退 → CameraSkip。"""
        pol = str(self._sc("glass_bg_photo", "press")).strip().lower()
        if pol == "all" or (pol == "press" and kind == "press"):
            self._bump("glass_bg_photo")
            log.info("场景拍照（%s）：眼镜相机 %s，这张退回系统拍照", reason, state)
            return self._capture_phone(reason, timeout_ms, check_sharp, seq=seq,
                                       extra={"src": "phone_photo", "glass_fallback": state})
        self._bump("glass_skip")
        raise CameraSkip(f"眼镜相机 {state}（{g.cam_reason[:60] or '界面不在前台 / 没权限 / 摘下'}），这张不拍"
                         f"（glass_bg_photo={pol}）")

    # ------------------------------------------------------------ 系统拍照
    def _capture_phone(self, reason, timeout_ms=None, check_sharp=False, seq=None, extra=None):
        tmo = int(timeout_ms or self.f["photo_timeout_ms"])
        if seq is None:
            seq = self._next_seq()
        t0 = time.perf_counter()
        collided = None
        try:
            data, phone_ms, collided = self._photo_collision_aware(tmo, reason, seq)
        except PhoneError as e:
            msg = str(e)
            with self._cv:
                if "TIMEOUT" in msg.upper() or "timed out" in msg or "超时" in msg:
                    self.stats["timeouts"] += 1
                else:
                    self.stats["errors"] += 1
            raise
        ms = int((time.perf_counter() - t0) * 1000)
        h = None if reason == "press" else dhash(data)     # 按镜腿那张不在关键路径上算哈希（用到时再算）
        shot = {"data": data, "t": time.time(), "hash": h, "phone_ms": int(phone_ms) if phone_ms else None, "ms": ms,
                "reason": reason, "seq": seq, "reused": None, "bytes": len(data), "collided": collided}
        if extra:
            shot.update(extra)
        if check_sharp:
            sh = sharpness(data)
            shot["sharp"] = sh
            shot["blurry"] = sh is not None and sh < self.blur_min
        with self._cv:
            self.stats["ok"] += 1
            if shot.get("blurry"):
                self.stats["blurry"] += 1
                self.last_blurry = shot
            else:
                self.last = shot
        return shot

    # ------------------------------------------------------------ 撞车
    def _photo_once(self, tmo):
        return self.phone.photo(self.f["photo_w"], self.f["photo_h"], self.f["photo_q"], tmo)

    def _sdklog_seq(self):
        try:
            r = self.phone.request("GET", "/sdklog", {"since": 1 << 60}, timeout=3)
            return int(r.json().get("last_seq") or 0)
        except (PhoneError, ValueError, TypeError):
            return None

    def _system_done(self, sig_t, sdk_seq, now):
        """系统那张拍完了吗：/sdklog 出现「onCurrentScenesNotify: isNullOrEmpty」→ 是；拿不到就从信号起固定等 collision_wait_s 秒。"""
        if now - sig_t >= float(self.f.get("collision_wait_s", 6.0)):
            return "fixed"
        if sdk_seq is None or now - getattr(self, "_sdk_polled", 0) < 0.5:
            return None
        self._sdk_polled = now
        try:
            r = self.phone.request("GET", "/sdklog", {"since": sdk_seq, "grep": "onCurrentScenesNotify"}, timeout=3)
            if any("isNullOrEmpty" in (ln.get("msg") or "") for ln in r.json().get("lines") or []):
                return "sdklog"
        except (PhoneError, ValueError, TypeError, AttributeError):
            pass
        return None

    def _record_collision(self, info):
        with self._cv:
            self.stats["collided"] += 1
            if info.get("retake") == "ok":
                self.stats["collided_retake_ok"] += 1
        if self.store is not None:
            try:
                self.store.append("decisions.jsonl", dict(info, type="photo_collided", collided=True))
            except Exception as e:  # noqa: BLE001
                log.warning("记撞车失败：%s", e)

    def _photo_collision_aware(self, tmo, reason, seq):
        """→ (data, phone_ms, 撞车说明或 None)。没接撞车信号（signals=None）就是老行为。"""
        if self.signals is None or not self.f.get("collision_detect", True):
            data, pm = self._photo_once(tmo)
            return data, pm, None
        clock = self.signals.clock
        pre, win = float(self.f.get("collision_pre_s", 3.0)), float(self.f.get("collision_window_s", 2.0))
        start = clock()
        box = {}

        def work():
            try:
                box["r"] = self._photo_once(tmo)
            except Exception as e:  # noqa: BLE001
                box["e"] = e

        th = threading.Thread(target=work, name="photo", daemon=True)
        th.start()
        sig, sdk_seq, done_how, cancel = None, None, None, None
        while True:
            th.join(0.1)
            now = clock()
            if sig is None:
                hits = self.signals.between(start - pre, min(now, start + win))
                if hits:
                    sig = hits[0]
                    sdk_seq = self._sdklog_seq()
                    log.warning("拍照撞车：%s（发出 /photo %+.1f 秒）——眼镜系统在拍它自己的照片，CXR 这张可能回不来",
                                "取消 UP" if sig[1] == "canceled" else "系统 SPRITE_BUTTON_CLICK 广播", sig[0] - start)
            if not th.is_alive():
                break
            if sig is not None and done_how is None:
                done_how = self._system_done(sig[0], sdk_seq, now)
                if done_how:
                    try:
                        r = self.phone.request("POST", "/photo/cancel", {"why": "撞车，系统那张已拍完"}, timeout=5)
                        cancel = "ok" if r.status == 200 and r.json().get("ok") else f"HTTP {r.status} {r.json().get('code')}"
                    except PhoneError as e:
                        cancel = f"失败 {e}"
                    if cancel != "ok":
                        log.info("取消等待没成（%s），等这张超时再补拍", cancel)
        if sig is None:
            hits = self.signals.between(start - pre, start + win)    # 照片很快就失败了：再看一眼窗口
            sig = hits[0] if hits else None
        if "r" in box:
            data, pm = box["r"]
            if sig is not None:
                info = {"reason": reason, "photo_seq": seq, "signal": sig[1], "signal_at_s": round(sig[0] - start, 2),
                        "first": "ok", "retake": None, "ms": int((clock() - start) * 1000)}
                log.info("撞车信号出现但 CXR 这张照样回来了（%d ms），不补拍", info["ms"])
                self._record_collision(info)
                return data, pm, info
            return data, pm, None
        err = box.get("e")
        if sig is None:
            raise err
        first = "canceled" if "CANCELED" in str(err) else ("timeout" if "TIMEOUT" in str(err).upper() else "error")
        while done_how is None:
            done_how = self._system_done(sig[0], sdk_seq, clock())
            if done_how is None:
                time.sleep(0.25)
        info = {"reason": reason, "photo_seq": seq, "signal": sig[1], "signal_at_s": round(sig[0] - start, 2),
                "first": first, "first_err": str(err)[:160], "system_done": done_how, "cancel": cancel,
                "retake_at_s": round(clock() - start, 2)}
        log.info("撞车：第一张 %s，系统那张已拍完（%s），%.1f 秒时补拍", first, done_how, info["retake_at_s"])
        try:
            data, pm = self._photo_once(tmo)
        except PhoneError as e:
            info.update(retake="fail", retake_err=str(e)[:160], ms=int((clock() - start) * 1000))
            self._record_collision(info)
            raise PhoneError(f"拍照撞车后补拍也失败：{e}")
        info.update(retake="ok", ms=int((clock() - start) * 1000))
        log.info("撞车补拍成功，从发出第一张到拿到照片 %d ms", info["ms"])
        self._record_collision(info)
        return data, pm, info

    # ------------------------------------------------------------ 去重
    @staticmethod
    def ensure_hash(shot):
        if shot and shot.get("hash") is None and shot.get("data"):
            shot["hash"] = dhash(shot["data"])
        return shot.get("hash") if shot else None

    def dist_to_sent(self, shot):
        if not shot or self.last_sent is None:
            return None
        return hamming(self.ensure_hash(shot), self.last_sent.get("hash"))

    def is_dup(self, shot):
        """跟上一张送模型的照片足够像 → True（不该再送模型）。"""
        d = self.dist_to_sent(shot)
        return d is not None and d <= self.max_dist

    def mark_sent(self, shot):
        if shot and shot.get("data"):
            self.ensure_hash(shot)
            with self._cv:
                self.last_sent = {k: shot.get(k) for k in ("t", "hash", "seq", "reason")}
                self.stats["sent"] += 1

    def snapshot(self):
        with self._cv:
            out = dict(self.stats, hash_backend=hash_backend(), dedup_max_dist=self.max_dist, blur_min_sharp=self.blur_min)
        g = self.glass
        if g is not None:
            out["glass"] = g.snapshot()
        return out
