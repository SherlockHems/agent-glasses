"""漫游陪伴（walk）：主人戴着眼镜出门走一圈，助手（默认「Nova」，
[walk] name 可改）看他看到的、听他说的，像朋友一样陪他聊。

  python3 brain/run.py --walk                                              # 连真手机（自动选数据线 / Tailscale）
  python3 brain/run.py --walk --phone http://127.0.0.1:8771 --asr-port 8772  # 连 mock（测试用自己的端口）

和场景模式（--scene）互斥、各跑各的，不改 scene.py。

对外入口（给 run.py --walk 和模式总管 core/modes.py 用；walk.py 内部怎么改都不动这几个签名）
    s = WalkSession(cfg, phone, *, store=None, asr=None, tap=None, gemini=None, budget=None, camera=None, ds=None, keysig=None,
                    on_wearer_text=None)
    s.start() -> WalkMode   起漫游：取图循环、手机定位、收音 / 转写 / 想 / 说 / 显示线程（已在跑就直接回当前的）
    s.press()               镜腿短按：VOICE 下念一句眼前的，TEXT（旁听）下在镜片上打字建议
    s.stop(timeout=5.0)     停：停嘴（/ear/hush）、停拍照、停定位、等漫游线程退出、放掉龙头加速、清 hud；可以再 start()
    s.running / s.walk      在不在跑 / 当前的 WalkMode（没跑 = None）
  传进来的 phone / store / asr / tap / gemini / budget / camera / ds 归调用方管（stop 不关它们）；没传的 start 时自己建、stop 时自己关
  （asr = whisper-server，tap = 后台龙头拉声音）。run_walk(cfg, args) = 独立进程版：自己建手机连接、掉线看护、镜腿轮询，里面用的也是它。
  on_wearer_text(text, meta) → 真值 = 口令已被调用方处理：主人声道每转写出一句先过它（模式总管认「Nova 关掉」这类），真值就不回这句；
  也可在 start() 之后给 s.walk.on_wearer_text 赋值（core/modes.py 就是这么接的）。

一圈循环
- 看：取图来源（FrameSource）在后台出帧，walk 只认「最新一帧 + 它的时刻」（现在 = 手机 SDK 每 photo_interval_s 秒拍一张；
  以后可换眼镜端低分辨率连续帧）。新帧跟上一张「送过模型」的比 32×32 灰度缩略图（减均值、除标准差）平均差，
  ≥ change_thr 才算画面有新东西。回话从不等新照片：用手上最近一张（≤ frame_max_age_s 秒）
- 听：主人声道（骨传导门控，只有主人）按能量断句 = 主人的话（眼镜放声音时照样听得见，所以能打断）；
  全场声道 Silero 断句 + 回声屏蔽，主人声道这段没声 = 旁人在说
- 想：多模态快模型流式（默认 [fast] 的模型）：一路上看到的要点 + 照片 + 最近对话 + 自己近几句（防重复）
  → 「看见：…」+「说：…」/「字：…」/「不说：…」
- 说：一块一块边出边念（speech.say_stream / speech.say；没有就 Mac say + /ear/play），主人一开口立刻 /ear/hush 停嘴
- 显示：phone.hud；手机客户端没有 hud 就不显示。skin = os（眼镜 App ≥ 0.5.2，低于这个发 term）。os 皮肤
  推这些：status（见下）、sense {eye 模型在看新画面, ear 有人声}、caption（这段话到目前的全部行，≤ 6 行 × 18 字宽，流式追加，
  说完不清）、name、bat（眼镜电量，变了才推）、see；os 不推 tele。term 皮肤照旧：字幕 2 行、念完 caption_hold_s 秒清、推 tele
- hud status：LISTEN 主人在说 → THINK 刚说完（断句 / 转写）或回话走纯文字快模型 → DEEP 回话附图走多模态 / 主动搭话在看图 / 联网查地名
  → STALL 快模型出错超时换路、多模态换备用模型（hud.stall 带原因，新字来了回 THINK / DEEP）→ VOICE 在出声 → IDLE；
  TEXT 旁听、PAUSE 摘下。调度线程每 0.2 秒算一次，变了才推

两种子状态（Pacer 自动切，状态切换记 walk.jsonl type=mode；hud status 见上）
- VOICE 自由对话：主人独处或在对助手说话 → 语音回；画面有新东西 / 主人安静一阵时可以主动搭一句
- TEXT 旁听：主人明显在和别人对话（conv_window_s 内旁人人声 ≥ conv_other_min_s、主人人声 ≥ conv_owner_min_s、
  两人交替 ≥ conv_switch_min 次）→ 助手不出声，旁人说完一句就在镜片上打 1～2 行字（提醒 / 补充 / 接话建议）
  回到 VOICE：旁人 text_exit_other_s 秒没声音（走了）、两边都安静 text_exit_quiet_s 秒、或主人叫了助手名字

节奏（Pacer，纯逻辑，单测用假时钟）
- 主人对助手说话必须回：停顿 early_pause_s（0.3）秒先转写并抢跑调模型，声音扣住等截句（owner_pause_s）确认才放
- 主人一开口（主人声道连续有声 barge_min_s）：正在念的立刻停（/ear/hush），没念出口的主动搭话作废
- 主动搭话：两次至少隔 min_gap_s；任何人说话后 after_talk_gap_s 内不主动；旁人说话后 others_hold_s 内不主动；
  不说重复的（跟最近说过的相似度 ≥ repeat_sim 就不念）
- 摘下眼镜（/status 的 auto_reconnect.wearing 连续 false wear_off_s 秒）→ 暂停：不拍、不想、不说
日志：brain/logs/<日期>/walk.jsonl（看 / 听 / 想 / 说 / 不说及原因、各段耗时），送过模型的照片存 photos/w<开始时间>-<序号>.jpg。
"""
import base64
import collections
import datetime as _dt
import difflib
import io
import itertools
import os
import queue
import re
import threading
import time
import tomllib
import urllib.parse

from . import audio as au
from .amap import AmapLocator, describe_items, haversine_m, wgs_to_gcj  # noqa: F401  （wgs_to_gcj / haversine_m 供外部从这里 import）
from .hud import _ver_ge
from .asr import l0_dedup, l0_filter
from .camera import dhash, hamming, sharpness
from .echo import EchoGuard, wav_seconds
from .gemini import GeminiError, thinking_config
from .phone import CamError, PhoneError, Unsupported
from .util import BRAIN_DIR, clip_width, disp_width, log

try:
    from PIL import Image
except Exception:  # noqa: BLE001  Pillow 可选
    Image = None
try:
    import numpy as _np
except Exception:  # noqa: BLE001
    _np = None

BPS = 32000
FRAME = 3200                 # 100ms 一帧（16k 单声道 16bit）
WEEK = "一二三四五六日"
VOICE, TEXT, PAUSE = "VOICE", "TEXT", "PAUSE"
# 镜片 hud 的 status（os 皮肤靠它画状态圆圈）：LISTEN 主人在说 / THINK 快脑在想
# （断句转写中、纯文字回话那条路）/ DEEP 慢脑在想（看图的多模态、联网查地点）/ VOICE 她在出声 / TEXT 旁听只打字 / IDLE 安静 /
# PAUSE 摘下暂停 / STALL 卡住了（模型出错超时、换路重试中，带 hud.stall 短原因）。Pacer.mode 仍只有 VOICE / TEXT 两种
LISTEN, THINK, DEEP, IDLE, STALL = "LISTEN", "THINK", "DEEP", "IDLE", "STALL"
VOICE_KINDS = ("reply", "press", "proactive", "idle")      # 出声的
TEXT_KINDS = ("type", "type_press")                        # 只打字的
MUST_KINDS = ("reply", "press", "type_press")              # 主人要的，必须回
FREE_KINDS = ("proactive", "idle")                         # 助手自己起的话头（可作废）
INF = float("inf")


# ============================================================ 画面差异（便宜的本地判断）
def thumb(data, size=32):
    """JPEG → size×size 灰度缩略图，减均值、除标准差（曝光变化不算变化）；没 Pillow / numpy 或解不了图 → None。约 3～5 毫秒。"""
    if Image is None or _np is None or not data:
        return None
    try:
        im = Image.open(io.BytesIO(data))
        try:
            im.draft("L", (size * 8, size * 8))      # JPEG 解码时直接缩小
        except Exception:  # noqa: BLE001
            pass
        a = _np.asarray(im.convert("L").resize((size, size), Image.BOX), dtype=_np.float32)
        a = a - a.mean()
        return a / (a.std() + 8.0)
    except Exception as e:  # noqa: BLE001
        log.debug("缩略图算不了：%s", e)
        return None


def frame_sig(data):
    """画面特征：有 numpy 用缩略图，只有 Pillow 用 dHash，都没有 → None。"""
    t = thumb(data)
    return t if t is not None else dhash(data)


def frame_diff(a, b):
    """两帧特征的差异：0 = 一样。拿 150 对真机场景照片标定：同一画面（静止 / 轻微晃）0.005～0.13，
    换了画面或明显转头 0.2～1.4。dHash 回退时按汉明距离 ÷ 40 折算（同一画面 ≤ 8 → ≤ 0.2）。算不了 → None。"""
    if a is None or b is None:
        return None
    if _np is not None and isinstance(a, _np.ndarray) and isinstance(b, _np.ndarray):
        return round(float(_np.abs(a - b).mean()), 3)
    if isinstance(a, int) and isinstance(b, int):
        return round(hamming(a, b) / 40.0, 3)
    return None


# ============================================================ 取图来源（可替换）
class FrameSource:
    """取图来源接口：walk 只调 latest() 拿「最新一帧」，从不等拍照。
    一帧 = dict：data（JPEG 字节）、t（拍到的 time.time()）、seq（单调增）、src（来源名），可选 ms / sharp / blurry / bytes。
    现在的实现 = PhonePhotoSource（手机 SDK 定时拍照）；以后换眼镜端自己开摄像头的低分辨率连续帧（约每秒 1 帧），
    写一个同样接口的类、在 make_frame_source 里登记名字就行，walk 逻辑不用改。"""
    name = "base"

    def start(self):
        pass

    def stop(self):
        pass

    def pause(self, on):
        """摘下眼镜：停止出帧（省电）。"""

    def kick(self):
        """有人想要新画面：来源可以提前出下一帧（可以忽略）。"""

    def latest(self):
        return None

    def snapshot(self):
        return {}


class PhonePhotoSource(FrameSource):
    """现在的来源：手机 SDK 定时拍照（core/camera.Camera → POST /photo，一张 2.2～5.6 秒）。后台线程每 interval_s 秒拍一张，
    latest() 只读手上最新那张。拍照撞车、串行、清晰度都由 Camera 管。"""
    name = "phone_photo"

    def __init__(self, camera, interval_s=4.0, timeout_ms=7000, min_gap_s=1.0, on_frame=None, clock=time.time):
        self.camera = camera
        self.interval_s = float(interval_s)
        self.timeout_ms = int(timeout_ms)
        self.min_gap_s = float(min_gap_s)
        self.on_frame = on_frame
        self.clock = clock
        self._latest = None
        self._seq = 0
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._paused = False
        self._err_at = 0.0
        self.stats = collections.Counter()

    def start(self):
        threading.Thread(target=self._run, name="walk-photo", daemon=True).start()

    def stop(self):
        self._stop.set()
        self._wake.set()

    def pause(self, on):
        self._paused = bool(on)
        self._wake.set()

    def kick(self):
        self.stats["kicks"] += 1
        self._wake.set()

    def latest(self):
        with self._lock:
            return self._latest

    def snapshot(self):
        return dict(self.stats, src=self.name, interval_s=self.interval_s)

    def _run(self):
        while not self._stop.is_set():
            if self._paused:
                self._wake.wait(1.0)
                self._wake.clear()
                continue
            t0 = self.clock()
            try:
                shot = self.camera.take("walk", timeout_ms=self.timeout_ms, check_sharp=True)
            except PhoneError as e:
                self.stats["errors"] += 1
                if t0 - self._err_at > 30:
                    self._err_at = t0
                    log.warning("漫游拍照失败：%s（照样按间隔再拍）", e)
                self._stop.wait(min(self.interval_s, 3.0))
                continue
            with self._lock:
                self._seq += 1
                fr = {"data": shot["data"], "t": shot.get("t") or self.clock(), "seq": self._seq, "src": self.name,
                      "ms": shot.get("ms"), "sharp": shot.get("sharp"), "blurry": shot.get("blurry"),
                      "bytes": len(shot["data"])}
                self._latest = fr
            self.stats["frames"] += 1
            if self.on_frame is not None:
                try:
                    self.on_frame(fr)
                except Exception:  # noqa: BLE001
                    log.exception("on_frame 出错")
            rest = self.interval_s - (self.clock() - t0)
            self._wake.wait(max(self.min_gap_s, rest))
            self._wake.clear()


class GlassFrameSource(FrameSource):
    """眼镜 GlassEar 0.5.3 自己开摄像头（Camera2 预览帧，不放快门声、不弹缩略图），挑着把 480×640 小图
    经手机 GlassPhone 0.7.4 传来：POST /ear/cam?on=1&owner=walk 登记 → GET /ear/frame?after=<seq>&wait_ms= 长轮询拿最新一帧 →
    停 / 暂停时 on=0&owner=walk 释放（手机按持有者引用计数，全部释放才关眼镜相机）。

    - 开着时绝不调 /photo（系统拍照会把眼镜相机抢走约 30 秒）。眼镜被抢 / 开不了时它自己按 2、5、10、30 秒退避重试，
      状态在 X-Cam-State（waiting_retry 等）；这期间 latest() 仍是手上最后一帧，walk 按 frame_max_age_s 判过期 = 没图。
    - 手机或眼镜太老（没有 /ear/cam、或眼镜回 GLASS_UNSUPPORTED、或 glass_ver < 0.5.3）→ 打一次警告，自动改用 phone_photo。
    - glass_photo_fallback = true 时才在「眼镜相机长时间起不来」时改用手机拍照（默认 false：不偷偷换回有快门声的那条路）。
    - 手机丢了我们的登记（手机 App 重启 / 租期过了）→ 下次轮询发现 X-Cam-Holders 里没有自己就重新登记。
    - 每帧带 blur_min（glass_blur_min_sharp，640 级小图的清晰度门槛）。"""
    name = "glass_frames"
    MIN_GLASS = "0.5.3"
    BACKOFF = (2, 5, 10, 30)

    def __init__(self, phone, c=None, camera=None, on_frame=None, clock=time.time, owner="walk"):
        c = c or {}
        self.phone = phone
        self.camera = camera
        self.c = c
        self.on_frame = on_frame
        self.clock = clock
        self.owner = owner
        self.params = {"fps": c.get("glass_fps", 1), "w": c.get("glass_w", 640), "h": c.get("glass_h", 480),
                       "q": c.get("glass_q", 60), "thr": c.get("glass_thr", 0.15), "keep_s": c.get("glass_keep_s", 5),
                       "kbps": c.get("glass_kbps", 200), "rot": c.get("glass_rot", "auto"), "lease_s": c.get("glass_lease_s", 60)}
        self.wait_ms = int(c.get("glass_wait_ms", 3000))
        bm = c.get("glass_blur_min_sharp", 13.5)
        self.blur_min = float(bm) if bm else None
        self.allow_photo = bool(c.get("glass_photo_fallback", False))
        self.photo_after_s = float(c.get("glass_photo_fallback_after_s", 30))
        self._latest = None
        self._seq = 0
        self._after = None
        self._epoch = None
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._paused = False
        self._registered = False
        self._fallback = None
        self._fails = 0
        self._kick_at = 0.0
        self._warn_at = {}
        self._bad_since = None
        self.state = "init"
        self.reason = ""
        self.cam_state = ""
        self.stats = collections.Counter()

    # ---- 对外（FrameSource 接口）
    def start(self):
        threading.Thread(target=self._run, name="walk-glass", daemon=True).start()

    def stop(self):
        self._stop.set()
        self._wake.set()
        fb = self._fallback
        if fb is not None:
            fb.stop()
        if self._registered:
            threading.Thread(target=self._release, args=("stop",), name="walk-glass-off", daemon=True).start()

    def pause(self, on):
        self._paused = bool(on)
        self._wake.set()
        fb = self._fallback
        if fb is not None:
            fb.pause(on)

    def kick(self):
        fb = self._fallback
        if fb is not None:
            fb.kick()
            return
        self.stats["kicks"] += 1
        now = self.clock()
        if not self._registered or self._paused or now - self._kick_at < 1.0:
            return
        self._kick_at = now

        def go():
            try:
                self.phone.cam(owner=self.owner, kick=True, wait_ms=1500)
            except PhoneError as e:
                self._warn("kick", "漫游取帧：kick 没发出去：%s", e)
        threading.Thread(target=go, name="walk-glass-kick", daemon=True).start()

    def latest(self):
        fb = self._fallback
        if fb is not None:
            return fb.latest()
        with self._lock:
            return self._latest

    def snapshot(self):
        out = dict(self.stats, src=self.name, state=self.state, cam_state=self.cam_state, reason=self.reason,
                   registered=self._registered, blur_min=self.blur_min)
        fb = self._fallback
        if fb is not None:
            out["fallback"] = fb.snapshot()
        return out

    # ---- 内部
    def _warn(self, key, msg, *a, every=30.0):
        now = self.clock()
        if now - self._warn_at.get(key, -1e9) >= every:
            self._warn_at[key] = now
            log.warning(msg, *a)

    def _unsupported(self):
        """手机 / 眼镜版本不够 → 原因；够 / 还不知道 → None（不知道就先试，试出来再降级）。"""
        caps = getattr(self.phone, "caps", None)
        if isinstance(caps, dict):
            if "ear_cam" not in caps and not getattr(self.phone, "routes_known", True):
                try:
                    self.phone.probe_caps()
                except Exception:  # noqa: BLE001
                    pass
            if caps.get("ear_cam") is False or caps.get("/ear/cam") is False:
                return "手机 GlassPhone 没有 /ear/cam（要 ≥ 0.7.4）"
        gv = getattr(self.phone, "glass_ver", None)
        if gv and not _ver_ge(gv, self.MIN_GLASS):
            return f"眼镜 GlassEar {gv} 没有连续取帧（要 ≥ {self.MIN_GLASS}）"
        return None

    def _fall_back(self, why):
        if self._fallback is not None:
            return
        self.state, self.reason = "fallback", why
        if self._registered:
            self._release("fallback")
        if self.camera is None:
            log.warning("漫游取图：%s；也没有手机拍照可退（camera=None），这次漫游没有画面", why)
            return
        log.warning("漫游取图：%s → 改用手机拍照（phone_photo，每 %s 秒一张，有快门声）", why, self.c.get("photo_interval_s", 4))
        fb = PhonePhotoSource(self.camera, interval_s=self.c.get("photo_interval_s", 4),
                              timeout_ms=self.c.get("photo_timeout_ms", 7000),
                              on_frame=lambda fr: self.on_frame(fr) if self.on_frame is not None else None, clock=self.clock)
        self._fallback = fb
        if self._paused:
            fb.pause(True)
        if not self._stop.is_set():
            fb.start()

    def _retry_wait(self, why):
        self._fails += 1
        d = self.BACKOFF[min(self._fails, len(self.BACKOFF)) - 1]
        self.state, self.reason = "waiting_retry", why
        self._warn("retry", "漫游取帧：%s（%s 秒后重试，连续 %d 次）", why, d, self._fails)
        self._stop.wait(d)

    def _register(self):
        """登记持有者（开眼镜相机）。手机回了 JSON 就算登记上（手机先记名单再发眼镜；眼镜暂时没回也会在重连 / 心跳对账时补发）。"""
        try:
            o = self.phone.cam(on=True, owner=self.owner, **self.params)
        except Unsupported:
            self._fall_back("手机 GlassPhone 没有 /ear/cam（要 ≥ 0.7.4）")
            return
        except PhoneError as e:
            self._retry_wait(f"开取帧连不上手机：{e}")
            return
        code = o.get("code")
        if code == "GLASS_UNSUPPORTED":
            self._fall_back(o.get("message") or "眼镜 GlassEar 太老（要 ≥ 0.5.3）")
            return
        self._registered = True
        self._fails = 0
        self.stats["registers"] += 1
        cam = o.get("cam") or {}
        self.cam_state = cam.get("glass_state") or ""
        if o.get("ok"):
            self.state, self.reason = "on", ""
            log.info("漫游取帧：眼镜相机已登记（%s，眼镜 %s）", self.owner, self.cam_state or "?")
        else:
            self.state, self.reason = "waiting", f"{code} {o.get('message') or ''}".strip()
            self._warn("reg", "漫游取帧：已登记但眼镜还没开：%s（手机会在眼镜回来后补发）", self.reason)
        if self._stop.is_set() or self._paused:
            self._release("stop-race")

    def _release(self, why):
        self._registered = False
        try:
            self.phone.cam(on=False, owner=self.owner, wait_ms=1500)
            self.stats["releases"] += 1
            log.info("漫游取帧：释放眼镜相机（%s）", why)
        except PhoneError as e:
            log.warning("漫游取帧：释放没发出去（%s）：%s（手机租期 %s 秒后自动释放）", why, e, self.params.get("lease_s"))

    def _poll(self):
        try:
            fr = self.phone.frame(after=self._after, wait_ms=self.wait_ms, owner=self.owner, epoch=self._epoch)
        except Unsupported:
            self._fall_back("手机 GlassPhone 没有 /ear/frame（要 ≥ 0.7.4）")
            return
        except PhoneError as e:
            self.stats["errors"] += 1
            self._warn("poll", "漫游取帧：取帧失败：%s", e)
            self._stop.wait(2.0)
            return
        if fr.get("cam_state"):
            self.cam_state = fr["cam_state"]
        if fr.get("epoch") and fr["epoch"] != self._epoch:
            if self._epoch is not None:
                log.info("漫游取帧：手机 App 重启过（epoch 变了），帧序号从头认")
            self._epoch = fr["epoch"]
        holders = fr.get("holders") or []
        if not fr.get("cam_wanted") or self.owner not in holders:
            self.stats["reregister"] += 1
            self._warn("rereg", "漫游取帧：手机名单里没有 %s（手机重启 / 租期过了？），重新登记", self.owner)
            self._registered = False
        data = fr.get("data")
        now = self.clock()
        if data is None:
            self.stats["empty"] += 1
            self._check_bad(now)
            return
        self._bad_since = None
        st, rx = fr.get("server_time"), fr.get("rx_at")
        age = max(0.0, (st - rx) / 1000.0) if st and rx else 0.0
        t = now - age - (fr.get("xfer_ms") or 0) / 1000.0
        sharp = sharpness(data)
        with self._lock:
            self._seq += 1
            f = {"data": data, "t": t, "seq": self._seq, "src": self.name, "ms": fr.get("xfer_ms"), "sharp": sharp,
                 "blurry": bool(sharp is not None and self.blur_min and sharp < self.blur_min), "blur_min": self.blur_min,
                 "bytes": len(data), "why": fr.get("why"), "glass_diff": fr.get("diff"), "w": fr.get("w"), "h": fr.get("h"),
                 "phone_seq": fr.get("seq")}
            self._latest = f
        if fr.get("seq") is not None:
            self._after = fr["seq"]
        self.state = "on"
        self.stats["frames"] += 1
        self.stats["bytes"] += len(data)
        self.stats[f"why_{fr.get('why') or '?'}"] += 1
        if self.on_frame is not None:
            try:
                self.on_frame(f)
            except Exception:  # noqa: BLE001
                log.exception("on_frame 出错")

    def _check_bad(self, now):
        """眼镜相机一直起不来（被抢 / 没权限 / 不在前台）：记着多久了；显式允许时才改用手机拍照。"""
        if self.cam_state in ("waiting_retry", "no_perm", "paused_bg", "error"):
            if self._bad_since is None:
                self._bad_since = now
            if self.allow_photo and now - self._bad_since >= self.photo_after_s:
                self._fall_back(f"眼镜相机 {now - self._bad_since:.0f} 秒没起来（{self.cam_state}），glass_photo_fallback=true")
        else:
            self._bad_since = None

    def _run(self):
        why = self._unsupported()
        if why:
            self._fall_back(why)
            return
        try:
            while not self._stop.is_set() and self._fallback is None:
                if self._paused:
                    if self._registered:
                        self._release("摘下暂停")
                    self.state = "paused"
                    self._wake.wait(1.0)
                    self._wake.clear()
                    continue
                if not self._registered:
                    self._register()
                    continue
                self._poll()
        except Exception:  # noqa: BLE001
            log.exception("漫游取帧循环出错")
        finally:
            if self._registered and self._fallback is None:
                self._release("循环结束")


def make_frame_source(c, camera=None, on_frame=None, phone=None):
    """按 [walk] frame_source 造取图来源：phone_photo（手机 SDK 定时拍照）/ glass_frames（眼镜自己开摄像头的连续帧，
    要 GlassPhone ≥ 0.7.4 + GlassEar ≥ 0.5.3，不够自动退回 phone_photo）。"""
    name = str(c.get("frame_source") or "phone_photo").lower()
    if name in ("glass_frames", "glass"):
        if phone is not None:
            return GlassFrameSource(phone, c, camera=camera, on_frame=on_frame)
        log.warning("漫游取图：frame_source = glass_frames 但没有手机对象，改用 phone_photo")
        name = "phone_photo"
    if name == "phone_photo":
        return PhonePhotoSource(camera, interval_s=c.get("photo_interval_s", 4), timeout_ms=c.get("photo_timeout_ms", 7000),
                                on_frame=on_frame)
    raise ValueError(f"未知的取图来源 [walk] frame_source = {name!r}（可选 phone_photo / glass_frames）")


# ============================================================ 模型输出解析 / 切块 / 折行
_LEAD = r"^\s*[*#>\-]*\s*"
_SEE = re.compile(_LEAD + r"(?:看见|看到)\s*[:：]\s*(.*)$")
_SAY = re.compile(_LEAD + r"说\s*[:：]\s*(.*)$")
_TYPE = re.compile(_LEAD + r"字\s*[:：]\s*(.*)$")
_NOSAY = re.compile(_LEAD + r"不(?:说|写)\s*(?:[:：]\s*(.*))?$")
# 主人这句像在问眼前的东西 → 回话附图（走多模态模型）。不能用单字「这 / 那 / 什么」判：几乎句句命中
# （「这天太冷了」「我什么都做不好」也附图），所以只认「指示词 + 量词 / 方位」「是什么 / 叫什么」和看得见的东西
_VISUAL = re.compile(r"看|瞧|这是|那是|这个|那个|这些|那些|这[家栋座条只棵块片边里儿位种]|那[家栋座条只棵块片边里儿位种]|眼前|前面|前边|"
                     r"对面|左边|右边|旁边|后面|上面|地上|天上|是什么|叫什么|什么东西|是啥|叫啥|啥东西|哪个|颜色|"
                     r"多少钱|几个|写的|写着|牌子|招牌|树|楼|房子|店|认得|长什么|好看|漂亮")
_END = "。！？!?…～~；;"
_CLAUSE = "，,、：:"
_CLOSE = "”’」』）)\"'"
_WORD = re.compile(r"[一-鿿A-Za-z0-9]")


def han_count(s):
    return len(_WORD.findall(s or ""))


def _norm_name(s):
    """叫名字比对用：英文不分大小写、去掉空格和点（whisper 会写成 Nova / nova / NOVA / No va / No.va）。"""
    return re.sub(r"[\s.·・\-]", "", (s or "").lower())


def name_called(text, names):
    t = _norm_name(text)
    return any(_norm_name(n) and _norm_name(n) in t for n in names)


def strip_names(text, names):
    """去掉句子里的名字（含大小写 / 空格变体），算「除了叫名字还说了什么」用。"""
    out = text or ""
    for n in sorted(names, key=len, reverse=True):
        pat = r"[\s.·・\-]*".join(re.escape(ch) for ch in n if not ch.isspace())
        if pat:
            out = re.sub(pat, "", out, flags=re.I)
    return out


def clean_say(s):
    """去掉 markdown 星号、首尾引号、很短的括号动作（「（笑）」），合并空白。"""
    s = re.sub(r"[*#`]", "", s or "")
    s = re.sub(r"[（(][^()]{1,6}[）)]", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s.strip("「」“”\"' ").strip()


def parse_out(text):
    """模型输出 → {see, say（要念的，可能 None）, lines（要打的字，0～2 行）, skip（不说 / 不写的原因，可能 None）}。"""
    see, say, lines, skip, cur = "", [], [], None, None
    for ln in (text or "").splitlines():
        if not ln.strip():
            continue
        m = _NOSAY.match(ln)
        if m:
            skip, cur = (m.group(1) or "").strip() or "不说", None
            continue
        m = _SEE.match(ln)
        if m:
            see, cur = m.group(1).strip(), None
            continue
        m = _SAY.match(ln)
        if m:
            say.append(m.group(1).strip())
            cur = "say"
            continue
        m = _TYPE.match(ln)
        if m:
            lines.append(m.group(1).strip())
            cur = "type"
            continue
        if cur == "say":
            say.append(ln.strip())
        elif cur == "type":
            lines.append(ln.strip())
    s = "".join(say).strip()
    return {"see": clean_say(see), "say": s or None, "lines": [clean_say(x) for x in lines if clean_say(x)][:2], "skip": skip}


def cut_chunks(s, first, first_min=4):
    """从 s 开头切出已经完整的块（句末标点；first=True 且还没切出过块时，逗号前够 first_min 个字也切，早点出声）。
    → (块列表, 剩下没完的)。"""
    out, start, i = [], 0, 0
    while i < len(s):
        ch = s[i]
        clause = first and not out and ch in _CLAUSE and han_count(s[start:i]) >= first_min
        if ch in _END or clause:
            j = i + 1
            while j < len(s) and (s[j] in _CLOSE or s[j] in _END):
                j += 1
            piece = s[start:j].strip()
            if han_count(piece):
                out.append(piece)
            start = i = j
            continue
        i += 1
    return out, s[start:]


class SayStream:
    """流式拆「说：」那行：模型每来一段字就喂一次全文，吐出新的完整块。"""

    def __init__(self, first_min=4):
        self.first_min = first_min
        self.done = 0
        self.n = 0

    def feed(self, full, final=False):
        say = parse_out(full)["say"] or ""
        rest = say[self.done:]
        chunks, tail = cut_chunks(rest, first=self.n == 0, first_min=self.first_min)
        self.done += len(rest) - len(tail)
        if final and han_count(tail):
            chunks.append(tail.strip())
            self.done = len(say)
        chunks = [c for c in (clean_say(x) for x in chunks) if han_count(c)]
        self.n += len(chunks)
        return chunks


def wrap_lines(text, width=20, max_lines=2):
    """按镜片宽度折行（尽量在标点后断）；超过 max_lines 行保留最后几行（字幕跟着念到的地方走）。"""
    text = re.sub(r"\s+", " ", text or "").strip()
    lines, cur, w, last_p = [], "", 0.0, -1
    for ch in text:
        cw = 0.5 if ord(ch) < 0x2E80 else 1.0
        if w + cw > width and cur:
            if 0 < last_p < len(cur) - 1 and disp_width(cur[last_p + 1:]) <= width / 2:
                lines.append(cur[:last_p + 1])
                cur = cur[last_p + 1:]
            else:
                lines.append(cur)
                cur = ""
            w, last_p = disp_width(cur), -1
        cur += ch
        w += cw
        if ch in _END + _CLAUSE:
            last_p = len(cur) - 1
    if cur.strip():
        lines.append(cur)
    lines = [x.strip() for x in lines if x.strip()]
    return lines[-max_lines:]


def similar(a, b):
    a, b = "".join(_WORD.findall(a or "")), "".join(_WORD.findall(b or ""))
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def ago(sec):
    sec = max(0, int(sec))
    if sec < 60:
        return f"{sec} 秒前"
    if sec < 3600:
        return f"{sec // 60} 分钟前"
    return f"{sec // 3600} 小时 {sec % 3600 // 60} 分钟前"


# ============================================================ 多模态流式
def stream_vision(gemini, model, system, text, image=None, temperature=0.8, max_tokens=200, thinking_level=None,
                  media_resolution=None, timeout=12, on_text=None, should_stop=None):
    """照片 + 文字 → 流式出字（streamGenerateContent?alt=sse）。gemini.stream_text 只收文字，这里复用它的长连接和
    掐断重试（Gemini._stream_once），不改 gemini.py。→ 同 stream_text 的 dict（text、usage、model、ms、first_ms…）。"""
    from .gemini import _Dropped, _Retry400   # noqa: PLC0415  内部类：只为复用重试逻辑
    gen = {"temperature": temperature, "maxOutputTokens": max_tokens}
    tc = thinking_config(gemini._thinking_override.get(model, thinking_level))
    if tc and model not in gemini._no_thinking:
        gen["thinkingConfig"] = tc
    if media_resolution and image and model not in gemini._no_mediares:
        gen["mediaResolution"] = media_resolution
    parts = []
    if image:
        parts.append({"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(image).decode()}})
    parts.append({"text": text})
    body = {"contents": [{"role": "user", "parts": parts}], "generationConfig": gen}
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}
    path = urllib.parse.urlsplit(gemini.endpoint).path.rstrip("/") + f"/models/{model}:streamGenerateContent?alt=sse"
    attempts, retried, fresh, fresh_used = 0, [], False, False
    while True:
        attempts += 1
        try:
            out = gemini._stream_once(model, path, body, gen, timeout, on_text, should_stop, fresh)
        except _Retry400:
            if attempts <= 3:
                continue
            raise GeminiError(f"{model} HTTP 400：thinkingConfig 换了几次都不认")
        except _Dropped as d:
            gemini._drop_pool()
            retried.append(f"{d.stage}：{str(d.err)[:120]}")
            if d.reused:
                fresh = True
                continue
            if not fresh_used:
                fresh_used = fresh = True
                time.sleep(gemini.retry_backoff_s)
                continue
            raise GeminiError(f"{model} 连不上：{d.err}（换新连接重试后仍失败）")
        except GeminiError as e:
            if "mediaResolution" in gen and "media" in str(e).lower() and attempts <= 3:
                gemini._no_mediares.add(model)
                gen.pop("mediaResolution", None)
                continue
            raise
        out.update(attempts=attempts, retried=retried or None)
        return out


# ============================================================ 回声窗（能提前收尾）
class WalkEcho(EchoGuard):
    """同 core/echo.EchoGuard，多两样：主人打断时把还没放完的窗截到「现在 + 一点点」（cut），以及「眼镜还要放到几点」（busy_until）。"""

    def cut(self, end):
        with self._lock:
            for w in self._w.values():
                if w[1] > end:
                    w[1] = max(w[0], end)

    def busy_until(self):
        with self._lock:
            return max([e - self.tail_s for _, e, _ in self._w.values()], default=0.0)


# ============================================================ 节奏状态机（纯逻辑）
class Pacer:
    """什么时候该回、能不能主动开口、VOICE / TEXT 切换。时刻都由调用方给（单测用假时钟），本身不加锁（WalkMode 外面加）。"""

    def __init__(self, c, t0=0.0):
        g = lambda k, d: float(c.get(k, d))      # noqa: E731
        self.min_gap_s, self.after_talk_gap_s = g("min_gap_s", 20), g("after_talk_gap_s", 6)
        self.idle_chat_s, self.wearer_quiet_s = g("idle_chat_s", 75), g("wearer_quiet_s", 2.5)
        self.others_hold_s, self.see_min_interval_s = g("others_hold_s", 8), g("see_min_interval_s", 8)
        self.conv_window_s, self.conv_other_min_s = g("conv_window_s", 30), g("conv_other_min_s", 1.5)
        self.conv_owner_min_s, self.conv_switch_min = g("conv_owner_min_s", 1.0), int(c.get("conv_switch_min", 2))
        self.spurt_gap_s, self.spurt_min_s = g("spurt_gap_s", 0.6), g("spurt_min_s", 0.3)
        self.text_exit_other_s, self.text_exit_quiet_s = g("text_exit_other_s", 20), g("text_exit_quiet_s", 12)
        self.text_min_gap_s, self.min_reply_chars = g("text_min_gap_s", 4), int(c.get("min_reply_chars", 2))
        self.aside_after_other_s = g("aside_after_other_s", 6)
        self.quiet_backoff, self.max_gap_s = g("quiet_backoff", 1.7), g("max_gap_s", 90)
        self.unanswered = 0                # 助手连续主动说了几句主人都没接（降频用）
        self.names = [n for n in [c.get("name") or "Nova"] + list(c.get("name_alias") or []) if n]
        self.t0 = t0
        self.mode = VOICE
        self.mode_since = t0
        self.paused = False
        self.talk_until = 0.0              # 助手的声音预计放到几点
        self.wearer_voice_t = -INF           # 主人声道最后一帧人声
        self.other_voice_t = -INF          # 旁人最后一帧人声
        self.last_wearer_utt_t = -INF
        self.last_other_utt_t = -INF
        self.last_said_t = -INF            # 助手上一次出声结束
        self.last_free_t = -INF            # 上一次「主动搭话」真念出口的时刻
        self.last_try_t = -INF             # 上一次主动 / 闲聊的尝试（模型可能选择不说）
        self.last_observe_t = -INF         # 上一次让模型看画面（不管说没说）
        self.last_type_t = -INF
        self.scene_t = None                # 有新画面待处理
        self.type_pending = None           # 旁听中旁人说完一句、待打字
        self.spurts = collections.deque()  # [who, t0, t1, voiced_s]：两边各自的「一段话」
        self.open = {"wearer": None, "other": None}
        self.evidence_from = -INF          # 叫了名字后旧的对话证据作废
        self.events = []                   # [(新状态, 原因, 时刻)]，WalkMode 取走

    # ---------------------------------------------------------- 输入
    def frame(self, who, t):
        """一帧（100ms）人声：who = wearer | other。"""
        if who == "wearer":
            self.wearer_voice_t = max(self.wearer_voice_t, t)
        else:
            self.other_voice_t = max(self.other_voice_t, t)
        sp = self.open.get(who)
        if sp is not None and t - sp[2] <= self.spurt_gap_s:
            sp[2] = max(sp[2], t)
            sp[3] += 0.1
        else:
            sp = [who, t, t, 0.1]
            self.spurts.append(sp)
            self.open[who] = sp
        while self.spurts and self.spurts[0][2] < t - self.conv_window_s:
            self.spurts.popleft()

    def called(self, text):
        return name_called(text, self.names)

    def classify_wearer(self, text, t_start=None):
        """不改状态地判一下主人这句：reply（回）/ aside（在跟别人说）/ short（太短，像「嗯」）。
        旁听中、或旁人刚说完 aside_after_other_s 秒内主人接话（多半在回那个人，还没攒够旁听证据）且没叫助手名字 → aside。"""
        if self.called(text):
            return "reply"
        if self.mode == TEXT:
            return "aside"
        if t_start is not None and self.other_voice_t >= t_start - self.aside_after_other_s:
            return "aside"
        if han_count(text) < self.min_reply_chars:
            return "short"
        return "reply"

    def wearer_utt(self, t, text, cont=False, t_start=None):
        """主人说完一句（已转写）。cont=True：单句太长被强切的前半截，不回、等后半截。"""
        self.last_wearer_utt_t = max(self.last_wearer_utt_t, t)
        self.unanswered = 0
        if self.called(text) and self.mode == TEXT:
            self._switch(VOICE, "主人叫了名字", t)
        if cont:
            return "cont"
        return self.classify_wearer(text, t_start)

    def other_utt(self, t, text):
        self.last_other_utt_t = max(self.last_other_utt_t, t)
        if self.mode == TEXT and han_count(text) >= 2:
            self.type_pending = t
            return "type"
        return "note"

    def new_scene(self, t):
        if self.scene_t is None:
            self.scene_t = t

    def speaking(self, t):
        return t < self.talk_until

    def wearer_voice(self, t, onset=False):
        """主人开口（onset = 刚凑够 barge_min_s）：助手正在出声 → 'hush'。"""
        self.wearer_voice_t = max(self.wearer_voice_t, t)
        return "hush" if onset and self.speaking(t) else None

    def talked(self, kind, t_start, t_end):
        """助手念出了一块（t_end = 预计放完）。"""
        self.talk_until = max(self.talk_until, t_end)
        self.last_said_t = max(self.last_said_t, t_end)
        if kind in FREE_KINDS:
            self.last_free_t = max(self.last_free_t, t_start)

    def free_spoken(self, t):
        """一次主动搭话念出了第一块：上一次主动之后主人没说过话 → 没接话 +1（降频）。"""
        if self.last_free_t > -INF and self.last_wearer_utt_t < self.last_free_t:
            self.unanswered += 1

    def gap_now(self):
        """现在两次主动搭话至少隔多久：min_gap_s × quiet_backoff^连续没接话次数，封顶 max_gap_s。"""
        return min(self.max_gap_s, self.min_gap_s * self.quiet_backoff ** self.unanswered)

    def hushed(self, t):
        self.talk_until = min(self.talk_until, t)
        self.last_said_t = min(max(self.last_said_t, t - 0.01), t)

    # ---------------------------------------------------------- VOICE / TEXT
    def evidence(self, t):
        sp = [s for s in self.spurts if s[2] >= t - self.conv_window_s and s[1] >= self.evidence_from
              and s[3] >= self.spurt_min_s - 1e-6]
        sp.sort(key=lambda s: s[1])
        other = sum(s[3] for s in sp if s[0] == "other")
        wearer = sum(s[3] for s in sp if s[0] == "wearer")
        switches = sum(1 for a, b in zip(sp, sp[1:]) if a[0] != b[0])
        return {"other_s": round(other, 1), "wearer_s": round(wearer, 1), "switches": switches}

    def update(self, t):
        if self.mode == VOICE:
            ev = self.evidence(t)
            if (ev["other_s"] >= self.conv_other_min_s and ev["wearer_s"] >= self.conv_owner_min_s
                    and ev["switches"] >= self.conv_switch_min):
                self._switch(TEXT, f"主人在跟别人对话（旁人 {ev['other_s']} 秒 / 主人 {ev['wearer_s']} 秒 / 交替 {ev['switches']} 次）", t)
        elif self.mode == TEXT:
            if t - self.other_voice_t >= self.text_exit_other_s:
                self._switch(VOICE, f"旁人 {self.text_exit_other_s:.0f} 秒没声音了", t)
            elif t - max(self.other_voice_t, self.wearer_voice_t) >= self.text_exit_quiet_s:
                self._switch(VOICE, f"两边都安静了 {self.text_exit_quiet_s:.0f} 秒", t)

    def _switch(self, mode, why, t):
        if mode == self.mode:
            return
        self.mode, self.mode_since = mode, t
        self.evidence_from = t                  # 切过之后重新攒证据（叫名字后不会立刻又被旧证据拉回旁听）
        self.type_pending = None
        self.events.append((mode, why, t))

    def pop_events(self):
        ev, self.events = self.events, []
        return ev

    # ---------------------------------------------------------- 决策
    def next_action(self, t, budget_ok=True, busy=False):
        """后台该不该起一次模型调用 → (kind, 原因) 或 None。kind：proactive / idle / observe / type。回话不走这里（来了就回）。"""
        if self.paused or busy:
            return None
        if self.mode == TEXT:
            if self.type_pending is not None and t - self.last_type_t >= self.text_min_gap_s and budget_ok:
                return "type", "旁人说完一句"
            if self.scene_t is not None and t - self.last_observe_t >= self.see_min_interval_s and budget_ok:
                return "observe", "画面变了（旁听中只看）"
            return None
        if self.speaking(t) or not budget_ok:
            return None
        wearer_quiet = t - max(self.wearer_voice_t, self.last_wearer_utt_t) >= self.wearer_quiet_s
        others_quiet = t - self.other_voice_t >= self.others_hold_s
        talk_gap = t - max(self.last_said_t, self.last_wearer_utt_t) >= self.after_talk_gap_s
        free_gap = t - self.last_free_t >= self.gap_now()
        can_talk = wearer_quiet and others_quiet and talk_gap and free_gap
        if self.scene_t is not None:
            if t - self.last_observe_t < self.see_min_interval_s:
                return None                    # 看画面（主动 / 只看）最快每 see_min_interval_s 秒一次：控成本
            if can_talk:
                return "proactive", "画面有新东西"
            return "observe", "画面变了（这会儿不该开口：" + ("主人在说" if not wearer_quiet else "旁边有人说话" if not others_quiet
                                                     else "刚说过话" if not talk_gap else "离上次主动不够久") + "）"
        idle_from = max(self.last_said_t, self.last_wearer_utt_t, self.last_try_t, self.other_voice_t, self.t0)
        if can_talk and t - idle_from >= max(self.idle_chat_s, self.gap_now()):
            return "idle", f"主人安静了 {t - idle_from:.0f} 秒"
        return None

    def started(self, kind, t):
        if kind == "type":
            self.type_pending, self.last_type_t = None, t
            return
        if kind in ("proactive", "idle", "observe"):
            self.scene_t = None
            self.last_observe_t = t
        if kind in FREE_KINDS:
            self.last_try_t = t

    def may_voice(self, kind, t, wearer_talking=False, first=True):
        """念下一块前再查一次 → (True 念 / False 作废 / None 等一下, 原因)。"""
        if self.paused:
            return False, "摘下暂停"
        if self.mode == TEXT:
            return False, "旁听中不出声"
        if kind in FREE_KINDS:
            if not first:
                return True, ""
            if wearer_talking or t - self.wearer_voice_t < 0.8:
                return False, "主人在说话"
            if t - self.other_voice_t < self.others_hold_s:
                return False, "旁边有人在说话"
            return True, ""
        if wearer_talking:
            return None, "等主人说完"
        return True, ""


# ============================================================ 一次「想」
class Turn:
    _ids = itertools.count(1)

    def __init__(self, kind, why, held=False, utt=None, frame=None):
        self.id = f"w{next(Turn._ids)}"
        self.kind, self.why, self.utt, self.frame = kind, why, utt, frame
        self.confirmed = threading.Event()
        if not held:
            self.confirmed.set()
        self.held = held
        self.canceled = False
        self.cancel_reason = None
        self.think_done = False
        self.done = False
        self.spoken = []            # [{text, t0, t1, ...}]
        self.queued = []            # 交给朗读的块（同一次里重复的不念）
        self.route = None           # 这次想走哪条：text = 纯文字快模型（hud THINK）/ deep = 附图多模态（hud DEEP）
        self.stall = None           # 出错换路重试中：短原因（hud STALL），新字来了清掉
        self.t = {}                 # 时间线（time.time()）
        self.out = None
        self.lock = threading.Lock()

    @property
    def voiced(self):
        return bool(self.spoken)

    def confirm(self):
        self.held = False
        self.confirmed.set()

    def cancel(self, reason):
        with self.lock:
            if self.canceled:
                return False
            self.canceled, self.cancel_reason = True, reason
        self.confirmed.set()
        return True


class Early:
    """主人停顿 early_pause_s 时先转写的那半句：截句确认（同一个起点、同一个最后人声帧）就直接用，主人接着说就作废。"""

    def __init__(self, key, pcm, t_start, t_end, t_fire, voiced_s, dur_s):
        self.key, self.pcm = key, pcm
        self.t_start, self.t_end, self.t_fire = t_start, t_end, t_fire
        self.voiced_s, self.dur_s = voiced_s, dur_s
        self.lock = threading.Lock()
        self.text, self.info = None, {}
        self.asr_done = self.confirmed = self.dropped = self.settled = False
        self.turn = None
        self.t_cut = None


# ============================================================ HUD
_MISSING = object()


class WalkHud:
    """镜片 hud：交给 core/hud.Hud（按字段合并、只在手机 routes 有 /hud 且眼镜 ≥ [hud] min_glass_ver 时发、
    同时抄一份给桌面镜像 [mirror] url），这里只去掉没变的字段。手机客户端没有 phone.hud → 什么都不做。"""

    def __init__(self, cfg, phone, store=None, enabled=True):
        self.h = None
        self.sent = {}
        self.stats = collections.Counter()
        if not enabled or phone is None or not callable(getattr(phone, "hud", None)):
            if enabled:
                log.info("手机客户端没有 hud（phone.hud），漫游不推显示，只出声")
            return
        try:
            from .hud import Hud as _Hud     # noqa: PLC0415
            from .mirror import Mirror       # noqa: PLC0415
            self.h = _Hud(cfg, phone=phone, mirror=Mirror.from_cfg(cfg), store=store)
            self.h.active = True
        except Exception as e:  # noqa: BLE001
            log.warning("hud 层起不来（%s），漫游不推显示", e)
            self.h = None

    @property
    def on(self):
        try:
            return self.h is not None and bool(self.h.supported())
        except Exception:  # noqa: BLE001
            return False

    def set(self, **kw):
        if self.h is None:
            return
        patch = {k: v for k, v in kw.items() if k in ("boot", "tele") or self.sent.get(k, _MISSING) != v}
        if not patch:
            return
        self.sent.update(patch)
        self.stats["push"] += 1
        self.h.push(patch)

    def clear(self):
        if self.h is None:
            return
        self.h.clear()
        self.h.idle(2.0)
        self.stats["sends"], self.stats["errors"] = self.h.sends, self.h.errors


# ============================================================ 朗读
def make_say_fn(phone, cfg, echo):
    """→ say(text, should_stop=None) -> dict。走统一朗读入口 core/speech.py：say_stream（豆包边合成边推）/ say
    （[voice] engine = volc / mac，音量、提示音静音、回声窗都在里面）。没有 [voice] 配置时照 pipeline._speak 的老行为
    Mac 合成、不动音量。返回值统一补 via / first_ms（调用 → 第一段开始放）/ dur_s（知道的话）。"""
    from . import speech
    f = cfg.get("fast") or {}
    vc = getattr(speech, "voice_cfg", None)        # [voice] + [voice.walk]（漫游可以单独配音色）合并
    vcfg = vc(cfg, "walk") if callable(vc) else cfg.get("voice")
    vcfg = vcfg or {"engine": "mac", "mac_voice": f.get("mac_voice") or None, "mac_rate_wpm": f.get("mac_rate_wpm") or 0,
                    "prompt_mute": None}
    fns = [(n, getattr(speech, n, None)) for n in ("say_stream", "say")]
    fns = [(n, fn) for n, fn in fns if callable(fn)]
    bad = set()

    def mac(text):
        from .speech import TTSError, mac_tts_wav   # noqa: PLC0415
        t0 = time.perf_counter()
        tok = None
        try:
            wav = mac_tts_wav(text, voice=vcfg.get("mac_voice") or None, rate_wpm=vcfg.get("mac_rate_wpm") or None)
            dur = wav_seconds(wav)
            tok = echo.begin(dur, len(wav), "walk") if echo is not None else None
            o = phone.play(wav, "audio/wav")
            if tok is not None:
                (echo.started(tok, dur) if o.get("ok") else echo.cancel(tok))
            return dict(o, via="mac", first_ms=int((time.perf_counter() - t0) * 1000), dur_s=round(dur, 2))
        except Unsupported:
            if tok is not None:
                echo.cancel(tok)
            return {"ok": False, "skipped": "手机没有 /ear/play"}
        except (TTSError, PhoneError) as e:
            if tok is not None:
                echo.cancel(tok)
            return {"ok": False, "error": f"Mac 合成或下发失败：{e}"}

    def say(text, should_stop=None):
        for name, fn in fns:
            if name in bad:
                continue
            t0 = time.perf_counter()
            try:
                if name == "say_stream":
                    o = fn(phone, text, vcfg, echo=echo, should_stop=should_stop)
                else:
                    o = fn(phone, text, vcfg, echo=echo)
            except TypeError as e:
                log.warning("speech.%s 调用方式对不上（%s），漫游改用别的朗读路", name, e)
                bad.add(name)
                continue
            o = dict(o) if isinstance(o, dict) else {"ok": bool(o)}
            ms = int((time.perf_counter() - t0) * 1000)
            o["via"] = f"{name}/{o.get('engine') or '?'}"
            if o.get("first_play_ms") is not None:
                o["first_ms"] = o["first_play_ms"]
            else:
                o["first_ms"] = ms
            o.setdefault("error", o.get("err"))
            return o
        return mac(text)

    say.paths = [n for n, _ in fns] + ["mac"]
    say.engine = vcfg.get("engine") or "volc"
    say.vcfg = vcfg
    return say


def read_profile(max_chars):
    p = os.path.join(BRAIN_DIR, "profile.md")
    if max_chars <= 0 or not os.path.exists(p):
        return ""
    with open(p, encoding="utf-8") as fh:
        body = re.sub(r"<!--.*?-->", "", fh.read(), flags=re.S)
    if not [ln for ln in body.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]:
        return ""
    return body.strip()[:max_chars]


def load_pack(name):
    """brain/packs/<name>/pack.toml + 提示词文件 → (pack dict, 系统提示词模板)。"""
    d = os.path.join(BRAIN_DIR, "packs", name)
    pk = {}
    p = os.path.join(d, "pack.toml")
    if os.path.exists(p):
        with open(p, "rb") as fh:
            pk = tomllib.load(fh)
    w = pk.get("walk") or {}
    with open(os.path.join(d, w.get("prompt") or pk.get("prompt") or "walk.md"), encoding="utf-8") as fh:
        return pk, fh.read()


KIND_TEXT = {
    "reply": "主人刚对你说话，必须回应：写「说：」。先接住他的话（他问的一句话答完），再接一句你自己的——联想、提议或反问，"
             "把话头往前带，别停在「这是 X」。",
    "press": "主人按了一下镜腿，想听你说话：必须写「说：」。挑眼前你最想聊的那个点说，或者提个小请求 / 小提议。",
    "proactive": "画面有新东西。你是带路的那个：说说你注意到的、请主人往哪边转一点让你看清、由它想到的，或者问问他的感受。"
                 "真没意思、看不清、或跟你说过的差不多，就写「不说：」。",
    "idle": "这会儿画面没什么变化，主人安静地走着。你可以主动起个话头：提议去附近哪儿走走（地名只能用【附近可以去的地方】里有的）、"
            "接前面的话、问他在想什么、或者说说你此刻的感觉。没好话题就写「不说：」，别硬聊。",
    "observe": "这次只看一眼、不能开口：写完「看见：」后写「不说：只看」。",
    "type": "主人正在跟别人说话（旁听），你不能出声，只能在镜片上打字给他看：写「字：」1～2 行（每行 ≤18 个字），"
            "可以是提醒、补充或接话建议；帮不上就写「不写：」。",
    "type_press": "主人正在跟别人说话（旁听）时按了镜腿，想看你的建议：必须写「字：」1～2 行（每行 ≤18 个字），不能出声。",
}


# ============================================================ 位置（可替换）+ 附近可去的地方
class PlaceSource:
    """位置来源接口：latest() → {"text": "某市某区某路附近", "src": 来源名, "t": 时刻, 可选 acc_m / stale / fix_t} 或 None，从不阻塞。
    ConfigPlace = [walk] place 主人手填；PhonePlace = 手机定位（GlassPhone 0.7.1 GET /location）。
    start / stop 给需要后台线程的来源用；active_fn（WalkMode 设）回 False 时（摘下眼镜暂停）不去问手机。"""
    name = "none"
    active_fn = None

    def latest(self):
        return None

    def start(self):
        pass

    def stop(self):
        pass


class ConfigPlace(PlaceSource):
    name = "config"

    def __init__(self, text):
        self.text = (text or "").strip()
        self.t = time.time()

    def latest(self):
        return {"text": self.text, "src": self.name, "t": self.t} if self.text else None


def make_place_source(c, phone=None, cfg=None, store=None, budget=None, nearby=None):
    """[walk] place_source：auto（默认）/ phone = 手填 place 有值用手填，否则用手机定位；config = 只用手填（空 = 不提地名）。
    手填永远优先（主人写了就是他知道得更准）。"""
    name = str(c.get("place_source") or "auto").lower()
    if name not in ("auto", "phone", "config"):
        raise ValueError(f"未知的位置来源 [walk] place_source = {name!r}（auto / phone / config）")
    text = (c.get("place") or "").strip()
    if text or name == "config" or phone is None or cfg is None:
        return ConfigPlace(text)
    amap = AmapLocator.from_cfg(cfg)          # 钥匙库有 AMAP_API_KEY 才有；没有 = None，走老路
    log.info("漫游定位：%s", "手机坐标 → 高德（逆地理到路 + 周边地点）" if amap is not None
             else "钥匙库没有 AMAP_API_KEY，坐标 → 手机地址 / 联网模型（只到区）")
    return PhonePlace(phone, cfg, store=store, budget=budget, nearby=nearby, amap=amap)


# ------------------------------------------------------------ 手机定位
# haversine_m / wgs_to_gcj 定义在 core/amap.py，上面 import 进来，所以 walk.haversine_m / walk.wgs_to_gcj 也能用


def _r3(x):
    """日志里的坐标只留小数点后 3 位（约 100 米）。"""
    return round(float(x), 3) if x is not None else None


_COORD_NUM = re.compile(r"(\d{1,3}\.\d{3})\d+")


def scrub_coords(v):
    """日志用：字符串 / 列表里 4 位以上小数的数一律截到 3 位（搜索词、模型原文里可能带着精确坐标）。"""
    if isinstance(v, str):
        return _COORD_NUM.sub(r"\1", v)
    if isinstance(v, list):
        return [scrub_coords(x) for x in v]
    return v


def place_from_addr(addr):
    """手机 Geocoder 给的地址 → 位置文字：去门牌号，以路 / 街结尾的加「附近」。"""
    s = re.sub(r"\d+(?:-\d+)?\s*[号弄]?$", "", (addr or "").strip()).strip()
    if not s:
        return ""
    return s if s.endswith("附近") or not re.search(r"(?:路|街|道|巷|弄|大道|胡同)$", s) else s + "附近"


class PhonePlace(PlaceSource):
    """手机定位（GlassPhone 0.7.1 GET /location）。后台线程每 loc_tick_s 秒看一眼「该不该问手机」（due）：
      - 第一次立刻问；之后约每 loc_interval_s（60）秒一次；按速度估计已走出 loc_move_m（150）米就提前问（两次至少隔 loc_min_gap_s）
      - 失败（超时 / 连不上）loc_retry_s 后再试；没权限 / 定位关着 loc_noperm_retry_s 后再试；手机 App 没有这个接口 → 不再问
      - 超时但带了不太旧（≤ loc_stale_ok_s）的旧位置 → 先用旧的（标 stale）
    坐标 → 人能说的地名（优先级：[walk] place 手填（不走这个类）> 高德 > 手机 addr > 联网模型只到区）：
      - 有高德（core/amap.AmapLocator）：每次拿到新读数都交给它（它自己按「走出 150 米重查逆地理、400 米重查周边」
        缓存，不会每次都发请求）→ 位置准到路（「云州市临河区青石路附近」），附近列表来自高德周边搜索、带 GCJ 坐标，
        方位距离在 WalkMode 拼提示词时按主人当前位置现算（「西边约 300 米」）。高德失败 / 不可用 → 走下面的老路
      - 手机回了 addr（系统 Geocoder）→ 直接用，附近地点照旧按地名联网查（Nearby）
      - 没有 → 带搜索的模型一次问出「在哪（市 / 区 / 某路附近）+ 周围 1 公里值得走过去看的地方」，按位置缓存（logs/walk_geo.json）
      - 没查到：离上次定地名的点不到 loc_keep_m 先沿用旧地名，远了就不提地名
    日志 walk.jsonl：type=loc（每次问手机：原因、成败、来源、精度、坐标 3 位小数）、type=place（地名变了）、type=place_search（联网查）。"""
    name = "phone"

    def __init__(self, phone, cfg, store=None, budget=None, nearby=None, clock=time.time, resolve_fn=None, geo_path=None, amap=None):
        self.phone, self.cfg, self.store, self.budget, self.nearby, self.clock = phone, cfg, store, budget, nearby, clock
        self.amap = amap                     # core/amap.AmapLocator 或 None（没有 AMAP_API_KEY）
        self.busy = False                    # 正在联网查地名（hud DEEP）
        if amap is not None:
            amap.log_fn = self._log
        self.c = c = cfg.get("walk") or {}
        self.interval_s = float(c.get("loc_interval_s", 60))
        self.move_m = float(c.get("loc_move_m", 150))
        self.min_gap_s = float(c.get("loc_min_gap_s", 15))
        self.retry_s = float(c.get("loc_retry_s", 30))
        self.noperm_retry_s = float(c.get("loc_noperm_retry_s", 120))
        self.max_age_s = float(c.get("loc_max_age_s", 30))
        self.timeout_ms = int(c.get("loc_timeout_ms", 4000))
        self.stale_ok_s = float(c.get("loc_stale_ok_s", 600))
        self.requery_m = float(c.get("loc_requery_m", 400))
        self.keep_m = float(c.get("loc_keep_m", 1000))
        self.tick_s = float(c.get("loc_tick_s", 2))
        self.search_retry_s = float(c.get("nearby_retry_s", 600))
        self.resolve_fn = resolve_fn or (lambda lat, lon, acc: search_coord(cfg, lat, lon, acc, int(c.get("nearby_n", 6))))
        self.lock = threading.Lock()
        self.fix = None            # 最近一次能用的读数 {lat, lon, acc_m, provider, t（读数时刻，本机钟）, speed, addr, stale}
        self.prev = None           # 上一个读数（手机没给速度时用两次读数估速）
        self.place = None          # latest() 回的
        self.anchor = None         # 当前地名是在哪个点上定的 (lat, lon)
        self.last_try = None
        self.last_err = None
        self.dead = None           # 手机没有 /location → 原因（之后不再问）
        self.search_fail = {}      # (lat3, lon3) → 上次没查出地名的时刻
        self.stats = collections.Counter()
        root = cfg["store"]["logs_dir"]
        if not os.path.isabs(root):
            root = os.path.join(BRAIN_DIR, root)
        self.geo_path = geo_path or os.path.join(root, "walk_geo.json")
        self.geo = []              # [{lat, lon（3 位小数）, text, items, t}]：坐标 → 地名 + 附近（联网查的结果）
        try:
            import json
            with open(self.geo_path, encoding="utf-8") as fh:
                self.geo = [x for x in json.load(fh) if isinstance(x, dict) and x.get("text")]
        except (OSError, ValueError, TypeError):
            self.geo = []
        self._stop = threading.Event()
        self._th = None

    # ---------- 对外
    def latest(self):
        with self.lock:
            return dict(self.place) if self.place else None

    def start(self):
        if self._th is None:
            self._th = threading.Thread(target=self._loop, name="walk-loc", daemon=True)
            self._th.start()

    def stop(self):
        self._stop.set()

    def _loop(self):
        while not self._stop.is_set():
            try:
                self.step()
            except Exception as e:  # noqa: BLE001
                log.exception("漫游定位这一轮出错：%s", e)
            self._stop.wait(self.tick_s)

    def _log(self, typ, **kw):
        if self.store is not None:
            try:
                self.store.append("walk.jsonl", {"type": typ, "t": round(self.clock(), 3), **kw})
            except Exception as e:  # noqa: BLE001
                log.debug("walk.jsonl 写不了：%s", e)

    # ---------- 什么时候问手机（纯逻辑，单测用假时钟）
    def speed(self):
        """米 / 秒：手机给了就用；没给用最近两次读数估（间隔 ≥ 5 秒）；不到 0.3 当没动。"""
        f, p = self.fix, self.prev
        if f is None:
            return None
        v = f.get("speed")
        if v is None and p is not None and f["t"] - p["t"] >= 5:
            v = haversine_m(p["lat"], p["lon"], f["lat"], f["lon"]) / (f["t"] - p["t"])
            v = v if v < 50 else None             # 定位跳点，不算
        return v if v is not None and v >= 0.3 else None

    def due(self, now):
        """→ (该不该问手机, 原因)。原因：first / retry / interval / moving。"""
        if self.dead:
            return False, "dead"
        if self.active_fn is not None and not self.active_fn():
            return False, "paused"
        if self.last_try is None:
            return True, "first"
        since = now - self.last_try
        if self.fix is None or self.last_err:
            wait = self.noperm_retry_s if self.last_err in ("NO_PERMISSION", "LOCATION_OFF") else self.retry_s
            if self.fix is not None:
                wait = min(wait, self.interval_s)
            return since >= wait, "retry"
        if since >= self.interval_s:
            return True, "interval"
        v = self.speed()
        if v and since >= self.min_gap_s and v * (now - self.fix["t"]) >= self.move_m:
            return True, "moving"
        return False, "fresh"

    def step(self, now=None):
        now = self.clock() if now is None else now
        ok, why = self.due(now)
        if ok:
            self.poll(why, now)
        return ok, why

    # ---------- 问手机
    def poll(self, why, now):
        self.last_try = now
        fn = getattr(self.phone, "location", None)
        t0 = time.perf_counter()
        try:
            if fn is None:
                raise Unsupported("/location")
            o = fn(max_age_s=self.max_age_s, timeout_ms=self.timeout_ms) or {}
        except Unsupported:
            self.dead = "手机 App 没有 /location（GlassPhone 0.7.1 之前的版本）"
            self._log("loc", why=why, ok=False, err="UNSUPPORTED", message=self.dead)
            log.warning("漫游定位：%s → 不用手机定位（没手填 place 就不提具体地名）", self.dead)
            return
        except PhoneError as e:
            o = {"ok": False, "err": "PHONE", "message": str(e)[:200]}
        ms = int((time.perf_counter() - t0) * 1000)
        self.stats["loc_polls"] += 1
        err = None if o.get("ok") else str(o.get("err") or "ERROR")
        src, stale = None, False
        if not err and isinstance(o.get("lat"), (int, float)) and isinstance(o.get("lon"), (int, float)):
            src = o
        elif not err:
            err = "BAD_REPLY"
        st = o.get("stale") if err else None
        if src is None and isinstance(st, dict) and isinstance(st.get("lat"), (int, float)) \
                and float(st.get("age_s") or 1e9) <= self.stale_ok_s:
            src, stale = st, True
        if err != self.last_err and err:
            log.info("漫游定位：%s（%s）%s", err, o.get("message") or "", "，先用旧位置" if stale else "")
        self.last_err = err
        if src is None:
            self.stats["loc_fail"] += 1
            self._log("loc", why=why, ok=False, err=err, message=str(o.get("message") or "")[:160], ms=ms)
            return
        age = max(0.0, float(src.get("age_s") or 0))
        fix = {"lat": float(src["lat"]), "lon": float(src["lon"]), "acc_m": src.get("acc_m"), "provider": src.get("provider"),
               "t": now - age, "speed": src.get("speed_mps"), "addr": (src.get("addr") or "").strip() or None, "stale": stale}
        if stale and self.fix is not None and fix["t"] <= self.fix["t"]:
            self._log("loc", why=why, ok=False, err=err, stale_age_s=age, note="旧位置不比手上的新，不用", ms=ms)
            return
        moved = haversine_m(self.fix["lat"], self.fix["lon"], fix["lat"], fix["lon"]) if self.fix else None
        with self.lock:
            self.prev, self.fix = self.fix, fix
        self.stats["loc_ok"] += 1
        self._log("loc", why=why, ok=True, err=err, stale=stale or None, how=src.get("how"), provider=fix["provider"],
                  acc_m=fix["acc_m"], age_s=age, lat=_r3(fix["lat"]), lon=_r3(fix["lon"]),
                  moved_m=int(moved) if moved is not None else None, speed=fix["speed"], addr=bool(fix["addr"]), ms=ms)
        self._maybe_resolve(fix, now)

    # ---------- 坐标 → 地名
    def _maybe_resolve(self, fix, now):
        if self.amap is not None and self.amap.usable:
            try:
                got = self.amap.lookup(fix["lat"], fix["lon"], now)
            except Exception as e:  # noqa: BLE001  高德这层出什么错都不能挡住老路
                log.warning("漫游定位：高德这层出错（%s），走老路", e)
                got = None
            if got is not None:
                self._set_amap(got, fix, now)
                return
        d = haversine_m(self.anchor[0], self.anchor[1], fix["lat"], fix["lon"]) if self.anchor else None
        if self.place is not None and d is not None and d < self.requery_m:
            with self.lock:                       # 地名不变，只更新精度 / 新旧（高德给的附近列表照旧，方位距离按新位置算）
                self.place = dict(self.place, acc_m=fix["acc_m"], fix_t=fix["t"], stale=fix["stale"])
                if "glat" in self.place:
                    self.place["glat"], self.place["glon"] = wgs_to_gcj(fix["lat"], fix["lon"])
            return
        self._resolve(fix, now, "first" if self.anchor is None else f"走出 {int(d)} 米" if d is not None else "重查")

    def _set_amap(self, got, fix, now):
        """高德给了位置：地名准到路；附近列表放在 place["items"]（WalkMode 直接用，不再按地名联网查）；glat / glon = 主人当前的
        GCJ-02 坐标（只在内存里，给方位距离现算用，不进日志 / 提示词）。"""
        old = self.place
        with self.lock:
            self.place = {"text": got["text"], "src": self.name, "t": now, "acc_m": fix["acc_m"], "fix_t": fix["t"],
                          "stale": fix["stale"], "how": "amap", "items": got["items"], "glat": got["glat"], "glon": got["glon"],
                          "aoi": got.get("aoi") or ""}
            self.anchor = (fix["lat"], fix["lon"])
        changed = not old or old["text"] != got["text"]
        if changed:
            self.stats["place_changes"] += 1
            log.info("漫游位置（高德）：%s；附近：%s", got["text"], "、".join(x["name"] for x in got["items"]) or "无")
        if changed or got.get("regeo_new") or got.get("around_new"):
            self._log("place", why="first" if not old else "高德重查", how="amap", text=got["text"],
                      prev=old["text"] if old else None, aoi=got.get("aoi") or None, n_items=len(got["items"]),
                      items=[x["name"] for x in got["items"]], lat=_r3(fix["lat"]), lon=_r3(fix["lon"]), acc_m=fix["acc_m"])

    def _geo_hit(self, lat, lon):
        days = float(self.c.get("nearby_cache_days", 7)) * 86400
        best = None
        for x in self.geo:
            if time.time() - float(x.get("t", 0)) > days:
                continue
            dd = haversine_m(x["lat"], x["lon"], lat, lon)
            if dd <= self.requery_m / 2 and (best is None or dd < best[0]):
                best = (dd, x)
        return best[1] if best else None

    def _geo_put(self, lat, lon, text, items):
        import json
        self.geo = [x for x in self.geo if haversine_m(x["lat"], x["lon"], lat, lon) > 50][-199:]
        self.geo.append({"lat": _r3(lat), "lon": _r3(lon), "text": text, "items": items, "t": time.time()})
        try:
            os.makedirs(os.path.dirname(self.geo_path), exist_ok=True)
            with open(self.geo_path, "w", encoding="utf-8") as fh:
                json.dump(self.geo, fh, ensure_ascii=False, indent=1)
        except OSError as e:
            log.debug("地名缓存写不了：%s", e)

    def _resolve(self, fix, now, why):
        lat, lon = fix["lat"], fix["lon"]
        text, items, how = None, None, None
        if fix["addr"]:
            text, how = place_from_addr(fix["addr"]), "addr"
        if not text:
            hit = self._geo_hit(lat, lon)
            if hit:
                text, items, how = hit["text"], list(hit.get("items") or []), "search_cache"
            else:
                key = (_r3(lat), _r3(lon))
                if now - self.search_fail.get(key, -INF) >= self.search_retry_s:
                    text, items = self._search(fix, key, now)
                    how = "search"
        old = self.place
        if text:
            if items is not None and self.nearby is not None and hasattr(self.nearby, "put"):
                self.nearby.put(text, items)
            elif how == "addr" and self.nearby is not None and (not old or old["text"] != text):
                self.nearby.get(text)          # 地名一变就在后台先查附近（不阻塞），主人开口问时列表多半已经在了
            with self.lock:
                self.place = {"text": text, "src": self.name, "t": now, "acc_m": fix["acc_m"], "fix_t": fix["t"],
                              "stale": fix["stale"], "how": how}
                self.anchor = (lat, lon)
            if not old or old["text"] != text:
                self.stats["place_changes"] += 1
                log.info("漫游位置（手机定位，%s）：%s", how, text)
            self._log("place", why=why, how=how, text=text, prev=old["text"] if old else None, lat=_r3(lat), lon=_r3(lon),
                      acc_m=fix["acc_m"], n_items=len(items) if items is not None else None)
            return
        d = haversine_m(self.anchor[0], self.anchor[1], lat, lon) if self.anchor else None
        if old is not None and d is not None and d < self.keep_m:
            with self.lock:
                self.place = dict(old, acc_m=fix["acc_m"], fix_t=fix["t"], stale=fix["stale"])
            self._log("place", why=why, how="keep", text=old["text"], note=f"没查出新地名，离上次定地名的点 {int(d)} 米，先沿用")
            return
        with self.lock:
            self.place, self.anchor = None, None
        self._log("place", why=why, how="none", text=None, prev=old["text"] if old else None, lat=_r3(lat), lon=_r3(lon),
                  note="查不出地名：不提具体地名")

    def _search(self, fix, key, now):
        if self.budget is not None and hasattr(self.budget, "usd_ok") and not self.budget.usd_ok():
            self._log("place_search", ok=False, why="预算超了，不查")
            self.search_fail[key] = now
            return None, None
        self.busy = True                       # hud DEEP：联网查地名中
        try:
            text, items, info = self.resolve_fn(fix["lat"], fix["lon"], fix["acc_m"])
        except Exception as e:  # noqa: BLE001
            text, items, info = None, [], {"error": str(e)[:300]}
            log.warning("按坐标查地名失败：%s（不提具体地名）", e)
        finally:
            self.busy = False
        usd = search_usd(self.c, info)
        if self.budget is not None and usd:
            self.budget.add_usd(usd, "walk_place")
        self.stats["place_search"] += 1
        if text:
            self._geo_put(fix["lat"], fix["lon"], text, items or [])
        else:
            self.search_fail[key] = now
        self._log("place_search", ok=bool(text), text=text, items=items, usd=usd, lat=key[0], lon=key[1], acc_m=fix["acc_m"],
                  **{k: scrub_coords(v) for k, v in info.items() if k != "usage"})
        log.info("按坐标查地名：%s；附近：%s", text or "没查到", "、".join(x["name"] for x in items or []) or "无")
        return text, (items or [])


_NEARBY_PROMPT = """Search the web: {place} 附近 步行可达 公园 老街 景点 有特色的建筑。
用中文列出「{place}」附近（步行 20 分钟内）适合散步时顺路去看看的地方，最多 {n} 个，只列搜索结果里真实存在、名字确定的，拿不准的不列。
每行一个，格式：- 名字｜一句话说它有什么好看的（≤20 字）｜大概多远（不知道就空）"""

_COORD_PROMPT = """Search the web: 经纬度 {glat:.5f},{glon:.5f} 是哪个区 哪条路附近 周边 公园 老街 景点 有特色的建筑。
一个人正在散步，手机 GPS 给的位置：WGS-84 坐标 {lat:.5f},{lon:.5f}（精度约 {acc} 米）；换成国内地图（高德等用的 GCJ-02）约 {glat:.5f},{glon:.5f}。
国内地图上这两种坐标会差几百米，所以位置只描述到「某条路附近」就够了。用中文回答两件事：
1. 这个位置大概在哪：城市 + 区 + 某条路附近。拿不准是哪条路就只写到区或街道（比如「云州市临河区」）；连城市都拿不准就写「不确定」。不要门牌号。
2. 周围 1 公里内适合散步时走过去看看的地方，最多 {n} 个，只列搜索结果里真实存在、名字确定的，拿不准的不列。
严格照下面的格式写，不要别的内容：
位置：<城市 + 区 + 某路附近>
- 名字｜一句话说它有什么好看的（≤20 字）｜大概多远（不知道就空）"""


def search_usd(c, info):
    """一次联网搜索的花费估算：token 按 [fast] 的价 + 每次搜索按 search_usd 从宽估。"""
    u = (info or {}).get("usage") or {}
    return round(u.get("promptTokenCount", 0) / 1e6 * 0.5 + (u.get("candidatesTokenCount", 0) + u.get("thoughtsTokenCount", 0))
                 / 1e6 * 3.0 + float(c.get("search_usd", 0.035)) * int((info or {}).get("tries") or 0), 5)


def _parse_items(raw, n):
    """「- 名字｜好看在哪｜多远」→ [{name, what, dist}]（去掉引用角标，名字太长的扔掉）。"""
    out = []
    for ln in (raw or "").splitlines():
        m = re.match(r"^\s*(?:[-*•]|\d+[.、)])\s*(.+)$", ln)
        if not m or ("｜" not in m.group(1) and "|" not in m.group(1)):
            continue
        f = [re.sub(r"[［\[][\d.,，\s]+[］\]]", "", x).strip() for x in re.split(r"[｜|]", m.group(1))]   # 去掉 ［1.1.9］ 引用角标
        name = clean_say(f[0])
        if not name or disp_width(name) > 20:
            continue
        out.append({"name": name, "what": clip_width(clean_say(f[1] if len(f) > 1 else ""), 24),
                    "dist": clip_width(f[2] if len(f) > 2 else "", 16)})
    return out[:n]


def _parse_where(raw):
    """「位置：云州市临河区青石路附近」→ 位置文字；「不确定」/ 没写 / 带门牌号的去掉门牌号 → 可能为空。"""
    m = re.search(r"^\s*\**位置\**\s*[：:]\s*(.+?)\s*$", raw or "", re.M)
    if not m:
        return ""
    s = re.sub(r"[［\[][\d.,，\s]+[］\]]", "", m.group(1))
    s = re.sub(r"[（(][^）)]*[）)]", "", s)
    s = re.sub(r"\d+(?:-\d+)?\s*号", "", clean_say(s)).strip(" 。，,")
    if not s or "不确定" in s or "无法" in s or "不清楚" in s or disp_width(s) > 40:
        return ""
    return place_from_addr(s)


def district_level(text):
    """「云州市临河区青石路附近」→「云州市临河区」（只留到区 / 县）；找不到区县就原样。"""
    m = re.match(r"^(.*?(?:区|县|旗))", text or "")
    return m.group(1) if m and len(m.group(1)) >= 3 else (text or "")


def search_coord(cfg, lat, lon, acc_m=None, n=6, timeout=30):
    """带 Google 搜索的 Gemini：坐标 → (位置文字, 附近列表, 信息)。只收有搜索依据的回答（没依据 → ("", [], info)）。
    实测：模型看坐标认路会偏 1 公里多（会答成隔壁街区的另一条路），区是对的、附近列表是真地名但中心有偏，
    所以默认位置文字只留到区（[walk] loc_search_level = "road" 才留路名），附近列表不带距离（中心不准，距离是瞎的）。"""
    c = cfg.get("walk") or {}
    glat, glon = wgs_to_gcj(lat, lon)
    acc = int(acc_m) if isinstance(acc_m, (int, float)) else "未知"
    info = _grounded_search(cfg, _COORD_PROMPT.format(lat=lat, lon=lon, glat=glat, glon=glon, acc=acc, n=n), timeout)
    if not info.get("grounded"):
        return "", [], dict(info, why="回答没有搜索依据，不用")
    where = _parse_where(info["raw"])
    if where and str(c.get("loc_search_level", "district")) != "road":
        info["where_raw"] = where
        where = district_level(where)
    items = [dict(x, dist="") for x in _parse_items(info["raw"], n)]
    return where, items, info


def search_nearby(cfg, place, n=6, timeout=30):
    """带 Google 搜索的 Gemini 查一次附近可去的地方 → (列表, 信息)。只收有搜索依据（groundingMetadata）的回答。"""
    info = _grounded_search(cfg, _NEARBY_PROMPT.format(place=place, n=n), timeout)
    if not info.get("grounded"):
        return [], dict(info, why="回答没有搜索依据，不用")
    return _parse_items(info["raw"], n), info


def _grounded_search(cfg, prompt, timeout=30):
    """发一次带 google_search 工具的 Gemini 请求（没带搜索依据就再问，最多 search_tries 次）→ 信息 dict（raw / grounded / usage …）。
    key 走 util.load_key（[walk] search_key_name，默认 GEMINI_SEARCH_API_KEY，没有就退回 [gemini] key_name），永不打印。"""
    import json
    import urllib.error
    import urllib.request

    from .util import load_key, ssl_context
    c, g = cfg.get("walk") or {}, cfg["gemini"]
    try:
        key = load_key(c.get("search_key_name") or "GEMINI_SEARCH_API_KEY", g["key_file"])
    except RuntimeError:
        key = load_key(g["key_name"], g["key_file"])
    model = c.get("search_model") or cfg["fast"]["model"]
    # 实测：thinking 默认档会把输出额度想光、也常不去搜；minimal + 「Search the web:」开头才稳定带搜索依据
    gen = {"temperature": 0.2, "maxOutputTokens": 2048}
    tc = thinking_config(c.get("search_thinking", "minimal"))
    if tc:
        gen["thinkingConfig"] = tc
    body = {"contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "tools": [{"google_search": {}}], "generationConfig": gen}
    proxy = g.get("proxy") or ""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy} if proxy else {}),
                                         urllib.request.HTTPSHandler(context=ssl_context()))
    t0 = time.perf_counter()
    usage, tries = {}, int(c.get("search_tries", 2))
    info = {}
    for attempt in range(1, tries + 2):
        req = urllib.request.Request(f"{g['endpoint'].rstrip('/')}/models/{model}:generateContent",
                                     data=json.dumps(body, ensure_ascii=False).encode("utf-8"), method="POST",
                                     headers={"Content-Type": "application/json", "x-goog-api-key": key})
        try:
            with opener.open(req, timeout=timeout) as r:
                d = json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            msg = e.read().decode("utf-8", "replace")[:300]
            if e.code == 400 and "thinking" in msg.lower() and "thinkingConfig" in gen:
                gen.pop("thinkingConfig", None)
                continue
            raise GeminiError(f"附近搜索 HTTP {e.code}：{msg}")
        for k, v in (d.get("usageMetadata") or {}).items():       # 几次的 token 加总记账
            if isinstance(v, int):
                usage[k] = usage.get(k, 0) + v
        cand = (d.get("candidates") or [{}])[0]
        text = "".join(p.get("text", "") for p in (cand.get("content") or {}).get("parts", []) if not p.get("thought"))
        gm = cand.get("groundingMetadata") or {}
        chunks = gm.get("groundingChunks") or []
        info = {"ms": int((time.perf_counter() - t0) * 1000), "model": d.get("modelVersion") or model, "usage": usage,
                "queries": gm.get("webSearchQueries"), "sources": [((x.get("web") or {}).get("title")) for x in chunks][:8],
                "grounded": bool(chunks), "tries": attempt, "raw": text[:1500]}
        if chunks:                       # 实测：同一问法有时不带搜索依据（模型凭记忆答），再问一次多半就带了
            break
    return info


class Nearby:
    """附近可去的地方：按位置文字缓存（[walk] nearby_cache_days 天），没缓存就后台查一次；查不到 = 空（提示词里就不提具体地名）。"""

    def __init__(self, cfg, store=None, budget=None, fetch_fn=None, cache_path=None):
        self.cfg, self.store, self.budget = cfg, store, budget
        self.c = cfg.get("walk") or {}
        self.fetch_fn = fetch_fn or (lambda place: search_nearby(cfg, place, int(self.c.get("nearby_n", 6))))
        root = cfg["store"]["logs_dir"]
        if not os.path.isabs(root):
            root = os.path.join(BRAIN_DIR, root)
        self.path = cache_path or os.path.join(root, "walk_nearby.json")
        self.lock = threading.Lock()
        self.busy = set()
        self.failed = {}                  # 位置 → 上次没查到的时刻（nearby_retry_s 内不再查）
        self.cache = {}
        try:
            import json
            with open(self.path, encoding="utf-8") as fh:
                self.cache = json.load(fh)
        except (OSError, ValueError):
            self.cache = {}

    def get(self, place):
        """→ 列表（可能为空）。不阻塞：没缓存时起后台线程去查。"""
        if not place or not self.c.get("nearby", True):
            return []
        with self.lock:
            hit = self.cache.get(place)
            if hit and time.time() - hit.get("t", 0) <= float(self.c.get("nearby_cache_days", 7)) * 86400:
                return list(hit.get("items") or [])
            if place in self.busy or time.time() - self.failed.get(place, 0) < float(self.c.get("nearby_retry_s", 600)):
                return []
            self.busy.add(place)
        threading.Thread(target=self._fetch, args=(place,), name="walk-nearby", daemon=True).start()
        return []

    def put(self, place, items):
        """别处已经查到的附近列表（PhonePlace 按坐标一次问出了地名 + 附近）直接放进缓存，免得再按地名查一遍。"""
        if not place:
            return
        with self.lock:
            hit = self.cache.get(place)
            if hit and hit.get("items") and not items:
                return
            self.cache[place] = {"t": time.time(), "items": list(items or [])}
            self.failed.pop(place, None)
            self._save()

    def _save(self):
        import json
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(self.path, "w", encoding="utf-8") as fh:
                json.dump(self.cache, fh, ensure_ascii=False, indent=1)
        except OSError as e:
            log.debug("附近缓存写不了：%s", e)

    def _fetch(self, place):
        try:
            items, info = self.fetch_fn(place)
        except Exception as e:  # noqa: BLE001
            items, info = [], {"error": str(e)[:300]}
            log.warning("查附近可去的地方失败：%s（不提具体地名）", e)
        usd = search_usd(self.c, info)          # 搜索按次数从宽估
        if self.budget is not None and usd:
            self.budget.add_usd(usd, "walk_nearby")
        with self.lock:
            self.busy.discard(place)
            if not items:
                self.failed[place] = time.time()
            if items or info.get("grounded"):
                self.cache[place] = {"t": time.time(), "items": items}
                self._save()
        if self.store is not None:
            self.store.append("walk.jsonl", {"type": "nearby", "place": place, "items": items, "usd": usd,
                                             **{k: v for k, v in info.items() if k != "usage"}})
        log.info("附近可去的地方（%s）：%s", place, "、".join(x["name"] for x in items) or "无")


# ============================================================ 防编：地名 / 引语
_PLACE_SUFFIX = re.compile(r"(?:大街|大道|公园|广场|大厦|商场|博物馆|美术馆|图书馆|教堂|东路|西路|南路|北路|中路|路|街|巷|弄|寺|湖|桥)")
_PLACE_STOP = set("这那哪条走一马小大前后左右上下过回半去来个些边段的了在有是座家片栋间处号条你我他她它们啥什么多长宽旁近远对")
_PLACE_GENERIC = ("地铁", "公交", "火车", "高铁", "汽车", "公路", "街道", "商业", "步行", "人行", "过街", "天桥", "石桥", "木桥",
                  "城市", "社区", "街心", "街边", "路边", "江边", "河边", "湖边", "海边", "林荫", "柏油", "石板", "沿街", "主干", "十字")
_QUOTE = re.compile(r"([一-鿿A-Za-z·]{2,6})(?:曾经|以前|早就|也)?(?:说过|讲过|写过|曾说|有句名言|有句话说|说得好)")
_QUOTE_OK = set("你我他她它们人家谁主人刚才之前以前大家有")


def suspect_text(text, allowed):
    """念出口前查一下：像具体地名（「某某路 / 某某公园」）但在 allowed（位置、附近列表、对话、看见的标签）里找不到的、
    「某某说过」「《某书》里」这类引语出处 → 返回原因；没问题 → None。宁可错杀一句主动搭话，不念编出来的地名和引语。"""
    for m in _PLACE_SUFFIX.finditer(text or ""):
        suf = m.group(0)
        head = text[max(0, m.start() - 4):m.start()]
        core2 = head[-2:]
        if len(core2) < 2 or not re.fullmatch(r"[一-鿿]{2}", core2):
            continue
        if any(ch in _PLACE_STOP for ch in core2) or core2 in _PLACE_GENERIC:
            continue
        cands = [head[-k:] + suf for k in (2, 3, 4) if len(head) >= k]
        if any(x in allowed for x in cands) or core2 in allowed:
            continue
        return f"像是没依据的地名「{cands[-1]}」"
    m = _QUOTE.search(text or "")
    if m and not any(ch in _QUOTE_OK for ch in m.group(1)[-2:]):
        return f"像是编的引语「{m.group(0)}」"
    if re.search(r"《[^》]{1,20}》[里中]?(?:有句话)?(?:说|写|讲)", text or ""):
        return "引了书 / 作品里的原话"
    return None


# ============================================================ 漫游主体
class WalkMode:
    def __init__(self, cfg, phone, store, asr, gemini, tap, frames, budget, clock=time.time, model_fn=None, say_fn=None,
                 hud=None, inline=False, place=None, nearby=None, ds=None, text_fn=None, on_wearer_text=None):
        """tap / asr / gemini / frames / budget 都可以是 None（单测）；model_fn(system, text, image, on_text, should_stop) → dict、
        say_fn(text, should_stop=None) → dict、hud（set / clear / on）可注入；inline=True：想在调用线程里同步跑（单测用）。
        ds = core.fastllm.FastLLM（主人这句不用看画面时回话走它，首字约 0.4 秒）；text_fn(system, text, on_text,
        should_stop) → dict 可注入（单测）。两个都没有、或 [walk] reply_text_model 为空 → 回话全走多模态模型（老行为）。
        on_wearer_text(text, meta) → 真值 = 这句是口令、调用方已处理（给模式总管认「名字 + 动作词」）：主人声道每转写出一句先过它，
        真值就不当成对她说的话（不回、抢跑那次作废）；meta = {src, t_end, t_start, voiced_s, asr_ms, ...}。也可以 start 后再赋值。"""
        self.cfg = cfg
        self.c = c = dict(cfg.get("walk") or {})
        self.phone, self.store, self.asr, self.gemini, self.tap, self.frames, self.budget = \
            phone, store, asr, gemini, tap, frames, budget
        self.clock = clock
        self.name = c.get("name") or "Nova"
        self.pack, tpl = load_pack(c.get("pack") or "walk")
        self.system = tpl.replace("{name}", self.name)
        ph = self.pack.get("hud") or {}
        self.skin_cfg = c.get("skin") or ph.get("skin") or "os"
        self.os_min_ver = str(c.get("os_min_glass_ver") or "0.5.2")     # 眼镜 App 低于这个版本没有新版 os：发 term
        self.tele_cfg = str(c.get("tele", "auto")).lower()
        self.mode_base = ph.get("mode") or "WALK"
        self.on_wearer_text = on_wearer_text
        self._apply_skin(self._skin_eff())
        self.ds = ds
        self.text_model = str(c.get("reply_text_model") or "")
        self.text_fn = text_fn if text_fn is not None else (self._ds_stream if ds is not None and self.text_model else None)
        if not self.text_model:
            self.text_fn = None
        f = cfg["fast"]
        self.models = [c.get("model") or f["model"]]
        self.models += [m for m in (c.get("fallback_models") or f.get("fallback_models") or []) if m not in self.models]
        self.price_in = float(c.get("price_in_per_m") or f.get("price_in_per_m", 0.5))
        self.price_out = float(c.get("price_out_per_m") or f.get("price_out_per_m", 3.0))
        self.speak = bool(c.get("speak", True)) and bool(f.get("speak", True))
        self.owner_thr = float(cfg["owner"]["speech_rms_dbfs"])
        self.blur_min = float(c.get("blur_min_sharp") or cfg.get("scene", {}).get("blur_min_sharp", 15))
        self.t_start = clock()
        self.sid = time.strftime("%H%M%S")
        self.pacer = Pacer(c, self.t_start)
        self.inline = inline
        self.echo = WalkEcho(tail_s=float(cfg.get("scene", {}).get("echo_tail_s", 1.0)), clock=clock)
        self.model_fn = model_fn or self._gemini_stream
        self.say_fn = say_fn or make_say_fn(phone, cfg, self.echo)
        self.hud = hud if hud is not None else WalkHud(cfg, phone, store, enabled=bool(c.get("hud", True)))
        self.profile = read_profile(int(c.get("profile_max_chars", 800) or 0))
        self.nearby = nearby if nearby is not None else Nearby(cfg, store, budget)
        self.place_src = place if place is not None else make_place_source(c, phone, cfg=cfg, store=store, budget=budget,
                                                                           nearby=self.nearby)
        self.lock = threading.RLock()
        self.stop_ev = threading.Event()
        self.wake = threading.Event()
        self.dialog = collections.deque(maxlen=80)            # {t, who: 主人 / 旁人 / 你 / 你（打字）, text}
        self.memory = collections.deque(maxlen=int(c.get("memory_n", 16)))    # {t, see}
        self.said = collections.deque(maxlen=8)               # 最近念出口的块（防重复）
        self.turns = []
        self.bg = None                                        # 后台那一次（proactive / idle / observe / type）
        self.voice_q = queue.Queue()
        self.owner_q = queue.Queue()
        self.other_q = queue.Queue()
        self.speaking_turn = None
        self.early = None
        self.orphan = None                                    # 回话没念出口就被主人接着说作废了：(utt, t)
        self.wearer_talking = False
        self.ob = {"run": 0.0, "gap": 9.0, "voiced": 0.0, "cont": False, "buf": b""}
        self.ot = {"run": 0.0, "gap": 9.0, "pend": []}
        self.opos = self.epos = None
        self.owner_seen_t = 0.0
        self.evchk = -1
        self.audio_reset = False
        self.frame_seq = None
        self.good = None                                      # 最近一张能用的帧（回话附它）
        self.scene_frame = None                               # 待处理的新画面
        self.sent_sig = None
        self.sent_t = -INF
        self.n_sent = 0
        self.typed_until = None
        self.caption_until = None
        self.status = None
        self._saying = False                                  # 正在把一块交给朗读（hud status = VOICE）
        self._wearer_end_t = None                               # 主人上次停口的时刻
        self._pending_final = 0                               # 排着 / 正在转写的主人整句数（收音线程加、转写线程减）
        self._pend_lock = threading.Lock()
        self._eye_n = 0                                       # 正在看图的次数（hud.sense.eye）
        self._ear_voice_t = None                              # 全场声道上次有人声的时刻（hud.sense.ear）
        self._stall_sent = None
        self._bat = None
        self._tls = threading.local()                         # 当前线程正在想的那次（多模态换备用模型时标 STALL）
        self.wear = {"val": None, "since": clock(), "missing_noted": False}
        self.tele = {"model": self.models[0].replace("gemini-", "g")}
        self.tele_sent_t = 0.0
        self.budget_paused = False
        self._voice_warm_t = 0.0
        self.stats = collections.Counter()
        self.lat = collections.defaultdict(list)              # 各段耗时（毫秒），收尾时出 p50
        self._threads = []
        self.oseg = au.Segmenter(self.owner_thr, 8.0, -45.0, pause_s=float(c.get("owner_pause_s", 0.6)),
                                 max_utt_s=float(c.get("owner_max_utt_s", 9.0)),
                                 min_voiced_s=float(c.get("owner_min_voiced_s", 0.4)), pre_roll_s=0.3, post_roll_s=0.2)
        self.eseg = None
        if tap is not None:
            from .vad import make_vad
            sc = cfg.get("scene", {})
            vad, eng = make_vad(sc)
            self.eseg = au.Segmenter(sc.get("vad_abs_dbfs", -68), sc.get("vad_margin_db", 8), sc.get("vad_floor_cap_dbfs", -45),
                                     pause_s=sc.get("vad_pause_s", 0.6), max_utt_s=sc.get("vad_max_utt_s", 8.0),
                                     min_voiced_s=sc.get("vad_utt_min_voiced_s", 0.4), pre_roll_s=0.3, post_roll_s=0.2,
                                     vad=vad, vad_on=sc.get("vad_on", 0.5), vad_off=sc.get("vad_off", 0.35))
            self.ear_engine = eng

    # ---------------------------------------------------------- 生命周期
    def start(self):
        c = self.c
        log.info("漫游开始：助手「%s」，模型 %s（不看画面的回话：%s），取图 %s（每 %s 秒，变化门槛 %s），主动搭话至少隔 %s 秒，朗读 %s，显示 %s",
                 self.name, " → ".join(self.models), self.text_model if self.text_fn is not None else "同上",
                 getattr(self.frames, "name", "?"), c.get("photo_interval_s", 4),
                 c.get("change_thr", 0.2), c.get("min_gap_s", 20),
                 " / ".join(getattr(self.say_fn, "paths", ["自定义"])) if self.speak else "关（只显示）",
                 "hud" if self.hud.on else "无（手机没有 hud）")
        self._log("walk", action="start", name=self.name, models=self.models,
                  text_model=self.text_model if self.text_fn is not None else None, frame_source=getattr(self.frames, "name", None),
                  speak=self.speak, hud=self.hud.on, say_paths=getattr(self.say_fn, "paths", None),
                  cfg={k: v for k, v in c.items() if not isinstance(v, (dict, list))})
        self.status = IDLE
        if self.skin_cfg == "os" and self.phone is not None and getattr(self.phone, "glass_ver", None) is None \
                and hasattr(self.phone, "status_lite"):
            try:                               # 先问一次眼镜版本再推第一屏（≥ 0.5.2 才发 os），免得先 term 再跳 os
                self._status_once(self.phone.status_lite(timeout=2))
            except Exception as e:  # noqa: BLE001
                log.debug("漫游启动问眼镜版本失败：%s", e)
        self._apply_skin(self._skin_eff())
        first = dict(skin=self.skin, mode=self.mode_label, name=self.name, status=IDLE, caption=None, see=None,
                     sense={"eye": False, "ear": False})
        if self.push_tele:
            first["tele"] = dict(self.tele)
        self.hud.set(**first,
                     boot=bool(c.get("boot", True)))
        if self.tap is not None:
            self.tap.boost(True)
        if self.phone is not None:
            threading.Thread(target=self._warm, name="walk-warm", daemon=True).start()
        if self.frames is not None:
            if getattr(self.frames, "on_frame", "x") is None:
                self.frames.on_frame = lambda fr: self.wake.set()
            self.frames.start()
        if self.place_src is not None and hasattr(self.place_src, "start"):
            self.place_src.active_fn = lambda: not self.pacer.paused       # 摘下眼镜暂停时不问手机定位
            self.place_src.start()
            log.info("漫游位置来源：%s", getattr(self.place_src, "name", "?"))
        for name, fn in (("walk-listen", self._listen_loop), ("walk-owner", self._owner_worker),
                         ("walk-other", self._other_worker), ("walk-brain", self._brain_loop),
                         ("walk-voice", self._voice_loop), ("walk-status", self._status_loop)):
            if name == "walk-listen" and self.tap is None:
                continue
            if name == "walk-status" and self.phone is None:
                continue
            th = threading.Thread(target=fn, name=name, daemon=True)
            th.start()
            self._threads.append(th)

    def stop(self, timeout=5.0):
        """停：作废没念完的、停嘴、停拍照、停定位、放掉龙头加速，等自己的线程退出（最多 timeout 秒），写小结、清 hud。
        一个 WalkMode 只 start 一次；要再起漫游由 WalkSession 新建一个。"""
        if self.stop_ev.is_set():
            return
        self.stop_ev.set()
        self.wake.set()
        with self.lock:
            for t in self.turns:
                t.cancel("退出")
        if self.pacer.speaking(self.clock()) or (self.speaking_turn is not None and not self.speaking_turn.done):
            self._hush_http("退出")
        if self.frames is not None:
            self.frames.stop()
        if self.place_src is not None and hasattr(self.place_src, "stop"):
            self.place_src.stop()
        if self.tap is not None:
            try:
                self.tap.boost(False)
            except Exception as e:  # noqa: BLE001
                log.debug("龙头加速关不掉：%s", e)
        end = time.monotonic() + max(0.0, float(timeout))
        for th in self._threads:
            if th is not threading.current_thread():
                th.join(max(0.05, end - time.monotonic()))
        alive = [th.name for th in self._threads if th.is_alive()]
        if alive:
            log.warning("漫游停止：%s 秒内还没退出的线程 %s（daemon，不挡退出）", timeout, alive)
        summary = self.summary()
        self._log("walk", action="stop", **summary)
        log.info("漫游结束：%s", summary)
        self.hud.clear()

    def summary(self):
        p50 = {k: sorted(v)[len(v) // 2] for k, v in self.lat.items() if v}
        return {"minutes": round((self.clock() - self.t_start) / 60, 1), "stats": dict(self.stats), "p50_ms": p50,
                "lat_n": {k: len(v) for k, v in self.lat.items()},
                "usd_hour": self.budget.usd_hour() if self.budget is not None else None,
                "frames": self.frames.snapshot() if self.frames is not None else None,
                "hud": dict(self.hud.stats), "echo": dict(self.echo.stats),
                "place": {"src": getattr(self.place_src, "name", None), **dict(getattr(self.place_src, "stats", {}) or {})},
                "amap": getattr(self.place_src, "amap", None).snapshot() if getattr(self.place_src, "amap", None) is not None else None}

    # ---------------------------------------------------------- 小工具
    def _log(self, typ, **kw):
        kw = {"type": typ, "t": round(self.clock(), 3), "walk": self.sid, **kw}
        try:
            self.store.append("walk.jsonl", kw)
        except Exception as e:  # noqa: BLE001
            log.debug("walk.jsonl 写不了：%s", e)

    def _lat(self, key, ms):
        if ms is not None:
            self.lat[key].append(int(ms))
            self.tele[key] = int(ms)

    def _skin_eff(self):
        """配的是 os，但眼镜版本不知道 / 低于 os_min_glass_ver → term（老眼镜画不了新版 os）。"""
        if self.skin_cfg != "os":
            return self.skin_cfg
        v = getattr(self.phone, "glass_ver", None) if self.phone is not None else None
        return "os" if v and _ver_ge(v, self.os_min_ver) else "term"

    def _apply_skin(self, skin):
        self.skin = skin
        self.push_tele = self.tele_cfg in ("on", "true", "1") or (self.tele_cfg == "auto" and skin != "os")   # os 不显示 tele：不推
        # os：左上角「模式 · 名字 · 电量」由皮肤拼（mode / name / bat 分开发）；term：mode 里带名字
        self.mode_label = self.c.get("mode_label") or (self.mode_base if skin == "os" else f"{self.mode_base} · {self.name}")

    def _skin_tick(self):
        sk = self._skin_eff()
        if sk != self.skin:
            log.info("漫游镜片皮肤 %s → %s（眼镜 App %s）", self.skin, sk, getattr(self.phone, "glass_ver", None))
            self._apply_skin(sk)
            self.hud.set(skin=sk, mode=self.mode_label)

    def _sense_now(self, now):
        """hud.sense：eye = 有附图的那次正在想（模型在看新画面）；ear = 主人在说，或全场声道有人声（她自己出声时不算全场）。"""
        p = self.pacer
        ear = self.wearer_talking or (self._ear_voice_t is not None and 0 <= now - self._ear_voice_t < 0.6
                                    and not (self._saying or p.speaking(now)))
        return {"eye": self._eye_n > 0, "ear": bool(ear)}

    def _hud_tick(self, now):
        """调度线程每轮：status / sense 变了才推（WalkHud 按字段去重）；STALL 带原因。"""
        st, why = self._status_now(now)
        if st != self.status or (st == STALL and why != self._stall_sent):
            self.status = st
            self._stall_sent = why if st == STALL else None
            if st == STALL:
                self.hud.set(status=st, stall=why)
            else:
                self.hud.set(status=st)
        self.hud.set(sense=self._sense_now(now))

    def _pend(self, d):
        with self._pend_lock:
            self._pending_final = max(0, self._pending_final + d)
        self.wake.set()

    def _status_now(self, now):
        """此刻 hud 该显示的 (status, stall 原因)，取值见文件头。优先级：PAUSE > TEXT > LISTEN > VOICE > STALL > 主人要的回话
        （快脑 THINK / 慢脑 DEEP）> 她自己在看图想（主动搭话等，DEEP）> 联网查地点（DEEP）> IDLE。"""
        p = self.pacer
        if p.paused:
            return PAUSE, None
        if p.mode == TEXT:
            return TEXT, None
        if self.wearer_talking:
            return LISTEN, None
        if self._saying or p.speaking(now):
            return VOICE, None
        with self.lock:
            live = [t for t in self.turns if not t.done and not t.canceled and not t.voiced]
        must = [t for t in live if t.kind in MUST_KINDS and t.confirmed.is_set()]
        for t in must:
            if t.stall and not t.think_done:
                return STALL, t.stall
        if must:
            return (DEEP if any(t.route == "deep" and not t.think_done for t in must) else THINK), None
        if self._pending_final > 0 or (self._wearer_end_t is not None and 0 <= now - self._wearer_end_t < 1.5):
            return THINK, None                 # 主人刚说完：断句 / 转写中（还没落成回话）
        if any(t.route == "deep" and "think" in t.t and not t.think_done for t in live):
            return DEEP, None
        if getattr(self.place_src, "busy", False) or getattr(self.nearby, "busy", None):
            return DEEP, None                  # 联网查地名 / 附近
        return IDLE, None

    def _set_status(self, st):
        """摘下 / 戴回等事件当场推（平时由 _hud_tick 按 _status_now 推）。"""
        if st != self.status:
            self.status = st
            self.hud.set(status=st)

    def _cost(self, usage):
        pin = usage.get("promptTokenCount", 0)
        pout = usage.get("candidatesTokenCount", 0) + usage.get("thoughtsTokenCount", 0)
        return round(pin / 1e6 * self.price_in + pout / 1e6 * self.price_out, 6), pin, pout

    def _new_turn(self, kind, why, held=False, utt=None, frame=None):
        t = Turn(kind, why, held=held, utt=utt, frame=frame)
        with self.lock:
            self.turns = [x for x in self.turns if not x.done] + [t]
        return t

    # ---------------------------------------------------------- 听：主循环
    def _listen_loop(self):
        while not self.stop_ev.wait(0.1):
            try:
                if self.pacer.paused:
                    continue
                if self.audio_reset:
                    self.audio_reset = False
                    self.opos = self.epos = None
                    self.oseg.reset()
                    if self.eseg is not None:
                        self.eseg.reset()
                    self.early = None
                ofresh = self.tap.fresh("audio")
                if ofresh:
                    self.owner_seen_t = time.time()
                    self._owner_step()
                if self.tap.fresh("ear"):
                    self._ear_step(ofresh or time.time() - self.owner_seen_t < 10)
            except Exception as e:  # noqa: BLE001
                log.exception("漫游收音这一轮出错：%s", e)
                self.stats["listen_errors"] += 1

    def _owner_step(self):
        ring = self.tap.rings["audio"]
        if self.opos is None:
            self.opos = ring.total
            self.ob["buf"] = b""
            return
        pcm, total = ring.since_total(self.opos)
        start = total - len(pcm)
        self.opos = total
        if not pcm:
            return
        self._owner_frames(pcm, start, ring)
        for u in self.oseg.feed(pcm, start, wall_of=ring.wall_at):
            self._owner_cut(u, ring)
        self._owner_early(ring)

    def _owner_frames(self, pcm, start, ring):
        """逐帧看主人声道电平：主人开口（打断）/ 接着说 / 停嘴。眼镜正在放声音时门槛抬高 barge_echo_margin_db（防自己的声音漏进来）。"""
        buf = self.ob["buf"] + pcm
        base = start - len(self.ob["buf"])
        n = len(buf) // FRAME
        margin = float(self.c.get("barge_echo_margin_db", 6))
        for i in range(n):
            fr = buf[i * FRAME:(i + 1) * FRAME]
            t = ring.wall_at(base + (i + 1) * FRAME)
            lv = au.rms_dbfs(fr)
            playing = self.echo.muted(t - 0.1, t)
            if playing:
                self.stats["owner_frames_in_play"] += 1
                k = "owner_dbfs_in_play_max"
                self.stats[k] = max(self.stats.get(k, -120), int(lv))
            self._wearer_frame(t, lv >= self.owner_thr + (margin if playing else 0.0))
        self.ob["buf"] = buf[n * FRAME:]

    def _wearer_frame(self, t, voiced):
        ob = self.ob
        if voiced:
            ob["run"] += 0.1
            ob["gap"] = 0.0
            with self.lock:
                self.pacer.frame("wearer", t)
            if not self.wearer_talking and ob["run"] >= float(self.c.get("barge_min_s", 0.25)) - 1e-6:
                self.wearer_talking = True
                self.wake.set()                # hud status → LISTEN
                ob["voiced"], ob["cont"] = ob["run"], False
                self._on_wearer_onset(t)
            elif self.wearer_talking:
                ob["voiced"] += 0.1
                if not ob["cont"] and ob["voiced"] >= float(self.c.get("cont_cancel_s", 0.8)) - 1e-6:
                    ob["cont"] = True
                    self._on_wearer_continues(t)
        else:
            ob["gap"] += 0.1
            if ob["gap"] >= 0.2 - 1e-6:
                ob["run"] = 0.0                # 容忍一帧空隙
            if self.wearer_talking and ob["gap"] >= 0.5 - 1e-6:
                self.wearer_talking = False
                self._wearer_end_t = self.clock()  # hud status：刚说完、还在断句 / 转写 → THINK
                self.wake.set()

    def _on_wearer_onset(self, t):
        """主人开口：正在念的立刻停；扣着没放的抢跑回话、没念出口的主动搭话作废；顺手把到模型的长连接备好、让取图来源早点出新帧。"""
        self.stats["wearer_onsets"] += 1
        with self.lock:
            act = self.pacer.wearer_voice(t, onset=True)
            for turn in self.turns:
                if turn.done or turn.canceled:
                    continue
                if not turn.confirmed.is_set() or (turn.kind in FREE_KINDS and not turn.voiced):
                    turn.cancel("主人开口了")
        if act == "hush" or (self.speaking_turn is not None and not self.speaking_turn.done):
            self.hush("主人开口")
        threading.Thread(target=self._warm, name="walk-warm", daemon=True).start()
        if self.frames is not None:
            self.frames.kick()

    def _warm(self):
        """主人开口时：模型长连接备好；豆包语音留热（[voice] keep_warm_s 内首包约 0.5 秒，冷连 1.5～2 秒），最多每 30 秒一次。"""
        for cli in (self.ds if self.text_fn is not None else None, self.gemini):    # 不看画面的回话走快模型：先把它的连接备好
            try:
                if cli is not None:
                    cli.warm()
            except Exception:  # noqa: BLE001
                pass
        vcfg = getattr(self.say_fn, "vcfg", None)
        if vcfg and self.speak and time.time() - self._voice_warm_t > 30:
            self._voice_warm_t = time.time()
            try:
                from . import speech       # noqa: PLC0415
                if callable(getattr(speech, "warm", None)):
                    speech.warm(vcfg)
            except Exception as e:  # noqa: BLE001
                log.debug("语音预热失败：%s", e)

    def _on_wearer_continues(self, t):
        """主人一口气说了 cont_cancel_s 秒以上：之前那句还没念出口的回话作废（等这句说完一起回）。"""
        with self.lock:
            for turn in self.turns:
                if turn.kind in MUST_KINDS and not turn.done and not turn.canceled and not turn.voiced \
                        and turn.t.get("think") is not None:
                    if turn.cancel("主人接着说了"):
                        self.orphan = (turn.utt, t)

    def _owner_early(self, ring):
        p = self.oseg.pending()
        if p is None or p["silence_s"] < float(self.c.get("early_pause_s", 0.3)) - 1e-6:
            return
        if p["voiced_s"] < float(self.c.get("owner_min_voiced_s", 0.4)):
            return
        key = (p["start_pos"], p["speech_end_pos"])
        e = self.early
        if e is not None and e.key == key:
            return
        if e is not None:
            self._early_drop(e, "主人接着说了")
        e = Early(key, self.oseg.pending_pcm(), ring.wall_at(p["start_pos"]), ring.wall_at(p["speech_end_pos"]),
                  self.clock(), p["voiced_s"], p["dur_s"])
        self.early = e
        self.stats["early_fired"] += 1
        self.owner_q.put(("early", e))

    def _early_drop(self, e, why):
        with e.lock:
            e.dropped = True
            turn = e.turn
        if turn is not None and turn.cancel(why):
            self.stats["early_canceled"] += 1

    def _owner_cut(self, u, ring):
        key = (u["start_pos"], u["speech_end_pos"])
        now = self.clock()
        e, self.early = self.early, None
        if e is not None and e.key == key and not e.dropped:
            with e.lock:
                e.confirmed, e.t_cut = True, now
                ready = e.asr_done
            self.stats["early_confirmed"] += 1
            if ready:
                self._early_settle(e)
            return
        if e is not None:
            self._early_drop(e, "截下的句子和抢跑那半句对不上")
        self._pend(+1)
        self.owner_q.put(("final", {"pcm": u["pcm"], "t_start": ring.wall_at(u["start_pos"]),
                                    "t_end": ring.wall_at(u["speech_end_pos"]), "t_cut": now, "voiced_s": u["voiced_s"],
                                    "dur_s": u["dur_s"], "reason": u["reason"]}))

    def _ear_step(self, ofresh):
        ring = self.tap.rings["ear"]
        sync = self.tap.sync if ofresh else None
        end = sync[0] if sync else ring.total
        if self.epos is None:
            self.epos = end
            self.evchk = end
            self.eseg.prime(ring.slice_total(max(0, end - 5 * BPS), end))
            return
        if end <= self.epos:
            return
        pcm = ring.slice_total(self.epos, end)
        start = end - len(pcm)
        self.epos = end
        if not pcm:
            return
        muted = self.echo.muted if self.cfg.get("scene", {}).get("echo_guard", True) else None
        utts = self.eseg.feed(pcm, start, wall_of=ring.wall_at, muted=muted)
        self._other_frames(ring, sync)
        for u in utts:
            self._ear_utt(u, ring, sync)

    def _other_frames(self, ring, sync):
        """逐帧：全场这帧是人声（Silero，回声帧已屏蔽）而主人声道没声 = 旁人在说。
        - 证据：连续够 other_min_s 才算（路上的杂声不算），喂给 Pacer 判旁听
        - 旁人一句：旁人帧串起来（中间空 ≤ other_pause_s），主人一开口或空够 other_pause_s 就截下来转写。
          不用全场声道的断句：两人一来一回停顿常不到 0.6 秒，会被并成一句、再整句判成主人的话"""
        if not sync:
            return
        oring = self.tap.rings["audio"]
        ot, need = self.ot, float(self.c.get("other_min_s", 0.5))
        gap_b = int(float(self.c.get("other_pause_s", 0.6)) * BPS)
        for fpos, voiced in list(self.eseg.flog):
            if fpos <= self.evchk:
                continue
            self.evchk = fpos
            op = sync[1] - (sync[0] - fpos)
            olv = au.rms_dbfs(oring.slice_total(op, op + FRAME)) if op >= 0 else -120.0
            wearer = olv >= self.owner_thr
            other = voiced and not wearer
            if voiced:
                if self._ear_voice_t is None or self.clock() - self._ear_voice_t > 0.5:
                    self.wake.set()            # hud.sense.ear
                self._ear_voice_t = self.clock()
            t = ring.wall_at(fpos + FRAME)
            if other:
                ot["run"] += 0.1
                ot["gap"] = 0.0
                if ot["run"] >= need - 1e-6:
                    with self.lock:
                        for tp in ot["pend"] + [t]:
                            self.pacer.frame("other", tp)
                    ot["pend"] = []
                else:
                    ot["pend"].append(t)
            else:
                ot["gap"] += 0.1
                if ot["gap"] >= 0.5 - 1e-6:
                    ot["run"], ot["pend"] = 0.0, []
            seg = ot.get("seg")
            if other:
                if seg is None:
                    ot["seg"] = seg = {"a": fpos, "b": fpos + FRAME, "v": 0.0}
                seg["b"] = fpos + FRAME
                seg["v"] += 0.1
            elif seg is not None and (wearer or fpos - seg["b"] >= gap_b):
                ot["seg"] = None
                self._other_seg(seg, ring, cut_by="主人开口" if wearer else "停顿")

    def _other_seg(self, seg, ring, cut_by):
        if seg["v"] < float(self.c.get("other_utt_min_s", 0.6)) - 1e-6:
            return
        self.stats["other_utts"] += 1
        if not self.c.get("transcribe_others", True):
            return
        a = max(0, seg["a"] - int(0.3 * BPS) // 2 * 2)
        b = seg["b"] + (0 if cut_by == "主人开口" else int(0.2 * BPS) // 2 * 2)
        pcm = ring.slice_total(a, b)
        if pcm:
            self.other_q.put({"pcm": pcm, "t_start": ring.wall_at(seg["a"]), "t_end": ring.wall_at(seg["b"]),
                              "voiced_s": round(seg["v"], 1), "dur_s": round(au.seconds(pcm), 2), "cut_by": cut_by})

    def _ear_utt(self, u, ring, sync):
        """全场声道截下的一句：有主人声道时只做统计（主人的话走主人声道，旁人的话由 _other_frames 按帧截）；
        没有主人声道时分不清是谁，散步多半一个人 → 按主人说的处理。"""
        if sync is None:
            if not self.stats.get("ear_as_owner"):
                log.warning("漫游：主人声道没有数据，全场声道的话一律当主人说的（分不清旁人）")
            self.stats["ear_as_owner"] += 1
            self._pend(+1)
            self.owner_q.put(("final", {"pcm": u["pcm"], "t_start": ring.wall_at(u["start_pos"]),
                                        "t_end": ring.wall_at(u["speech_end_pos"]), "t_cut": self.clock(),
                                        "voiced_s": u["voiced_s"], "dur_s": u["dur_s"], "reason": u["reason"], "src": "ear"}))
            return
        self.stats["ear_utts"] += 1

    # ---------------------------------------------------------- 听：转写
    def _transcribe(self, pcm, prio):
        if self.asr is None:
            return "", {"asr_ms": None}
        ac_cfg = self.cfg.get("asr") or {}
        sc = self.cfg.get("scene") or {}
        ac = int(ac_cfg.get("l0_audio_ctx", 0) or 0) or None
        prompt = self.c.get("asr_prompt") or ac_cfg.get("l0_prompt") or None
        if prompt and self.name not in prompt:
            # 引导 whisper 认对助手名字（旁听时主人叫名字 = 切回语音）。实测（7 种合成声 × 8 句）：名字放句首
            # 「Nova，以下是普通话的对话。」命中 47/48，放句尾 90/104；不带名字的 56 句两种都没误出 Nova
            prompt = f"{self.name}，{prompt}"
        t0 = time.perf_counter()
        tr = self.asr.transcribe_pcm(pcm, audio_ctx=ac, prompt=prompt, priority=prio)
        ms = int((time.perf_counter() - t0) * 1000)
        drop = list(sc.get("l0_drop_contains") or ())
        if prompt:
            drop.append(prompt.split("。")[0])
        segs, dropped = l0_filter(tr.get("segments") or [], drop, sc.get("l0_drop_exact") or ())
        segs, ghost = l0_dedup(segs, au.seconds(pcm))
        text = "".join((s.get("text") or "").strip() for s in segs).replace("\ufffd", "").strip()
        return text, {"asr_ms": ms, "server_ms": tr.get("asr_ms"), "queue_ms": tr.get("queue_ms"), "engine": tr.get("engine"),
                      "dropped": len(dropped) + len(ghost) + len(tr.get("dropped") or [])}

    def _owner_worker(self):
        while not self.stop_ev.is_set():
            try:
                kind, item = self.owner_q.get(timeout=0.3)
            except queue.Empty:
                continue
            try:
                if kind == "early":
                    self._early_asr(item)
                else:
                    try:
                        self._final_utt(item)
                    finally:
                        self._pend(-1)
            except Exception as e:  # noqa: BLE001
                log.exception("主人这句处理出错：%s", e)

    def _early_asr(self, e):
        if e.dropped:
            return
        text, info = self._transcribe(e.pcm, 0)
        start = None
        settle = False
        with e.lock:
            e.text, e.info, e.asr_done = text, info, True
            if e.dropped:
                self.stats["early_wasted"] += 1
                return
            if e.confirmed:
                settle = True
            elif text:
                with self.lock:
                    verdict = self.pacer.classify_wearer(text, e.t_start)
                    bare = strip_names(text, self.pacer.names)
                if verdict == "reply" and han_count(bare) < self.pacer.min_reply_chars:
                    verdict = "name_only"         # 只叫了一声名字、停顿一下多半还要往下说：不抢跑，等截句
                if verdict == "reply":            # 抢跑：先调模型，声音扣住等截句确认
                    utt = {"text": text, "t_end": e.t_end, "t_start": e.t_start, "asr_ms": info.get("asr_ms"), "early": True}
                    e.turn = start = self._new_turn("reply", "主人说完（抢跑）", held=True, utt=utt)
                    start.t.update(speech_end=e.t_end, early=e.t_fire, asr=self.clock())
        if settle:
            self._early_settle(e)
        if start is not None:
            self._start_think(start)

    def _early_settle(self, e):
        with e.lock:
            if e.settled:
                return
            e.settled = True
            turn = e.turn
        info = dict(e.info, path="early", voiced_s=e.voiced_s, dur_s=e.dur_s,
                    cut_ms=int((e.t_cut - e.t_end) * 1000) if e.t_cut else None)
        verdict = self._register_wearer(e.text or "", e.t_end, info, t_start=e.t_start)
        if turn is not None:
            if verdict == "reply" and not turn.canceled:
                turn.t["cut"] = e.t_cut
                turn.confirm()
                return
            turn.cancel("截句后不用回" if verdict != "reply" else turn.cancel_reason or "作废")
        if verdict == "reply":
            utt = {"text": e.text, "t_end": e.t_end, "t_start": e.t_start, "asr_ms": e.info.get("asr_ms")}
            t = self._new_turn("reply", "主人说完", utt=utt)
            t.t.update(speech_end=e.t_end, cut=e.t_cut, asr=self.clock())
            self._start_think(t)

    def _final_utt(self, u):
        text, info = self._transcribe(u["pcm"], 0)
        info.update(path=u.get("src") or "final", voiced_s=u["voiced_s"], dur_s=u["dur_s"], cut=u["reason"],
                    cut_ms=int((u["t_cut"] - u["t_end"]) * 1000))
        verdict = self._register_wearer(text, u["t_end"], info, cont=u["reason"] == "max", t_start=u["t_start"])
        if verdict == "reply":
            utt = {"text": text, "t_end": u["t_end"], "t_start": u["t_start"], "asr_ms": info.get("asr_ms")}
            t = self._new_turn("reply", "主人说完", utt=utt)
            t.t.update(speech_end=u["t_end"], cut=u["t_cut"], asr=self.clock())
            self._start_think(t)

    def _register_wearer(self, text, t_end, info, cont=False, t_start=None):
        """主人一句话落定：进对话记录、判要不要回（必要时切回 VOICE）、写日志。→ reply / aside / short / cont / empty /
        mode_command（on_wearer_text 认成口令：不进对话、不回，抢跑那次也作废）。"""
        now = self.clock()
        fn = self.on_wearer_text
        if text and fn is not None:
            try:
                meta = dict(info or {}, src="walk_wearer", t_end=t_end, t_start=t_start, cont=cont)
                hit = fn(text, meta)
            except Exception as e:  # noqa: BLE001
                log.warning("漫游 on_wearer_text 出错：%s", e)
                hit = False
            if hit:
                self.stats["wearer_commands"] += 1
                self._log("hear", who="主人", text=text, verdict="mode_command", lag_ms=int((now - t_end) * 1000), **(info or {}))
                return "mode_command"
        if not text:
            self.stats["wearer_empty"] += 1
            self._log("hear", who="主人", text="", verdict="empty", **info)
            verdict = "empty"
        else:
            with self.lock:
                verdict = self.pacer.wearer_utt(t_end, text, cont=cont, t_start=t_start)
                self.dialog.append({"t": t_end, "who": "主人", "text": text})
                evs = self.pacer.pop_events()
            self._mode_events(evs)
            self.stats["wearer_utts"] += 1
            self._lat("asr_ms", info.get("asr_ms"))
            self._log("hear", who="主人", text=text, verdict=verdict, lag_ms=int((now - t_end) * 1000), **info)
            log.info("漫游 听 主人：%s（%s，转写 %s ms）", text[:40], verdict, info.get("asr_ms"))
        orphan, self.orphan = self.orphan, None
        if verdict in ("short", "empty") and orphan is not None and now - orphan[1] <= 10 and orphan[0]:
            # 上一句的回话被「嗯」这类声音挤掉了：还是得回
            t = self._new_turn("reply", "补回被打断的那句", utt=orphan[0])
            t.t.update(speech_end=orphan[0].get("t_end"), asr=now)
            self._start_think(t)
        return verdict

    def _other_worker(self):
        while not self.stop_ev.is_set():
            try:
                u = self.other_q.get(timeout=0.3)
            except queue.Empty:
                continue
            try:
                text, info = self._transcribe(u["pcm"], 1)
                if not text:
                    self._log("hear", who="旁人", text="", verdict="empty", **info)
                    continue
                with self.lock:
                    v = self.pacer.other_utt(u["t_end"], text)
                    self.dialog.append({"t": u["t_end"], "who": "旁人", "text": text})
                self._log("hear", who="旁人", text=text, verdict=v, voiced_s=u["voiced_s"], **info)
                log.info("漫游 听 旁人：%s（%s）", text[:40], v)
                self.wake.set()
            except Exception as e:  # noqa: BLE001
                log.exception("旁人这句转写出错：%s", e)

    # ---------------------------------------------------------- 看 + 调度
    def _brain_loop(self):
        while not self.stop_ev.is_set():
            self.wake.wait(0.2)
            self.wake.clear()
            if self.stop_ev.is_set():
                return
            try:
                now = self.clock()
                self._frame_tick(now)
                with self.lock:
                    self.pacer.update(now)
                    evs = self.pacer.pop_events()
                self._mode_events(evs)
                self._dispatch(now)
                self._hud_tick(self.clock())
                self._caption_tick(now)
                self._tele_tick(now)
            except Exception as e:  # noqa: BLE001
                log.exception("漫游调度出错：%s", e)

    def tick(self, now=None):
        """单测用：不起线程，手动跑一轮看 + 调度。"""
        now = self.clock() if now is None else now
        self._frame_tick(now)
        with self.lock:
            self.pacer.update(now)
            evs = self.pacer.pop_events()
        self._mode_events(evs)
        self._dispatch(now)
        self._hud_tick(now)
        self._caption_tick(now)

    def _frame_tick(self, now):
        fr = self.frames.latest() if self.frames is not None else None
        if fr is None or fr.get("seq") == self.frame_seq:
            return
        self.frame_seq = fr.get("seq")
        t0 = time.perf_counter()
        sig = frame_sig(fr["data"])
        sharp = fr.get("sharp")
        if sharp is None:
            sharp = sharpness(fr["data"])
        blur_min = fr.get("blur_min") or self.blur_min       # 眼镜 480×640 小图有自己的门槛（glass_blur_min_sharp）
        blurry = sharp is not None and sharp < blur_min
        diff = frame_diff(sig, self.sent_sig)
        first = self.sent_sig is None and self.n_sent == 0
        changed = first or (diff is not None and diff >= float(self.c.get("change_thr", 0.2))) or \
            (diff is None and now - self.sent_t >= float(self.c.get("see_min_interval_s", 8)) * 2)
        accept_blur = blurry and now - self.sent_t >= float(self.c.get("blur_accept_after_s", 20))
        fr = dict(fr, sig=sig, sharp=sharp, blurry=blurry, diff=diff)
        if not blurry or accept_blur:
            self.good = fr
        use = changed and (not blurry or accept_blur)
        if use:
            with self.lock:
                self.pacer.new_scene(fr["t"])
            self.scene_frame = fr
        self.stats["frames"] += 1
        self.stats["frames_changed"] += int(bool(use))
        self.stats["frames_blurry"] += int(blurry)
        if diff is not None:
            self.tele["diff"] = diff
        self._log("photo", seq=fr.get("seq"), src=fr.get("src"), age_ms=int((now - fr["t"]) * 1000), shot_ms=fr.get("ms"),
                  diff=diff, changed=bool(changed), blurry=blurry, sharp=sharp, used=bool(use),
                  calc_ms=int((time.perf_counter() - t0) * 1000))
        if str(self.c.get("save_photos", "sent")) == "all":
            self._save_frame(fr)

    def _save_frame(self, fr):
        if fr.get("file"):
            return fr["file"]
        try:
            fr["file"] = self.store.save_bytes("photos", f"w{self.sid}-{fr.get('seq', 0):04d}.jpg", fr["data"])
        except Exception as e:  # noqa: BLE001
            log.debug("存照片失败：%s", e)
        return fr.get("file")

    def _latest_frame(self, now):
        f = self.good
        if f is not None and now - f["t"] <= float(self.c.get("frame_max_age_s", 20)):
            return f
        return None

    def _dispatch(self, now):
        ok = self.budget.usd_ok() if self.budget is not None else True
        if not ok and not self.budget_paused:
            self.budget_paused = True
            log.warning("漫游：模型花费到每小时上限，主动搭话 / 看画面 / 打字先停（主人问话照常回）")
            self._log("budget", action="pause", **(self.budget.snapshot() if self.budget is not None else {}))
        elif ok and self.budget_paused:
            self.budget_paused = False
            self._log("budget", action="resume")
        with self.lock:
            busy = any(not t.done and not t.canceled for t in self.turns)
            act = self.pacer.next_action(now, budget_ok=ok, busy=busy)
            if act is None:
                return
            kind, why = act
            frame = None
            if kind in ("proactive", "observe") or (kind == "type" and self.pacer.scene_t is not None):
                frame = self.scene_frame
                if kind == "type":
                    self.pacer.scene_t = None
                    self.pacer.last_observe_t = now
            elif kind == "idle":
                frame = self._latest_frame(now)
            self.pacer.started(kind, now)
        turn = self._new_turn(kind, why, frame=frame)
        self.bg = turn
        self._start_think(turn)

    def press(self):
        """镜腿短按：VOICE 下念一句眼前的，TEXT 下打字给建议。用手上最近一张画面（不等新照片），同时让取图来源早点出新帧。"""
        now = self.clock()
        with self.lock:
            kind = "type_press" if self.pacer.mode == TEXT else "press"
            for t in self.turns:
                if t.kind in FREE_KINDS and not t.voiced:
                    t.cancel("主人按了镜腿")
        if self.frames is not None:
            self.frames.kick()
        turn = self._new_turn(kind, "镜腿短按", frame=self._latest_frame(now))
        turn.t["press"] = now
        self._start_think(turn)

    # ---------------------------------------------------------- 想
    def _ds_stream(self, system, text, on_text, should_stop):
        """不看画面的回话：快模型流式（关思考、直连、长连接；core/fastllm.py）。首字超过 reply_text_timeout_s 没来 → 抛错，
        _think_inner 退回多模态模型。"""
        c = self.c
        return self.ds.stream_text(self.text_model, system, text, temperature=float(c.get("reply_text_temperature") or c.get("temperature", 0.8)),
                                   max_tokens=int(c.get("max_output_tokens", 200)), timeout=float(c.get("reply_text_timeout_s", 4)),
                                   on_text=on_text, should_stop=should_stop)

    def _gemini_stream(self, system, text, image, on_text, should_stop, kind=None):
        c, errs = self.c, []
        models = self.models
        if kind in MUST_KINDS and c.get("reply_model"):        # 回话可以单独换更快的模型（如 flash-lite）
            models = [c["reply_model"]] + [m for m in self.models if m != c["reply_model"]]
        for m in models:
            try:
                return stream_vision(self.gemini, m, system, text, image=image, temperature=float(c.get("temperature", 0.8)),
                                     max_tokens=int(c.get("max_output_tokens", 200)),
                                     thinking_level=c.get("thinking_level", "minimal"),
                                     media_resolution=c.get("media_resolution") or None, timeout=float(c.get("timeout_s", 12)),
                                     on_text=on_text, should_stop=should_stop)
            except GeminiError as e:
                errs.append(f"{m}：{e}")
                log.warning("漫游模型 %s 失败：%s", m, e)
                t = getattr(self._tls, "turn", None)
                if t is not None:              # hud STALL：换备用模型重试中（新字来了清掉）
                    t.stall = "模型超时" if "超时" in str(e) or "timed out" in str(e).lower() else "换模型重试"
                    self.wake.set()
                if should_stop(""):
                    break
        raise GeminiError("；".join(errs) or "没有可用模型")

    def _start_think(self, turn):
        self.wake.set()                        # hud status → THINK（主人要的回话）
        if self.inline:
            self._think(turn)
            return
        threading.Thread(target=self._think, args=(turn,), name=f"think-{turn.id}", daemon=True).start()

    def _context(self, turn, frame, now):
        c = self.c
        dt = _dt.datetime.fromtimestamp(now)
        mins = int((now - self.t_start) / 60)
        out = [f"【时间】{dt:%Y-%m-%d %H:%M}（周{WEEK[dt.weekday()]}），出门第 {mins} 分钟",
               f"【这次】{KIND_TEXT[turn.kind]}"]
        if self.profile:
            out.append(f"【主人档案】\n{self.profile}")
        with self.lock:
            mem = list(self.memory)
            dl = [d for d in self.dialog if now - d["t"] <= float(c.get("dialog_max_age_s", 600))][-int(c.get("dialog_n", 14)):]
            said = list(self.said)[-6:]
        pl = self.place_src.latest() if self.place_src is not None else None
        if pl:
            if pl.get("src") == "config":
                how = "主人手填"
            else:                               # 手机定位：精度粗 / 位置旧了要让她说得更含糊
                acc = pl.get("acc_m")
                how = ("手机定位 + 高德地图" if pl.get("how") == "amap" else "手机定位") \
                    + (f"，精度约 {int(acc)} 米" if isinstance(acc, (int, float)) else "")
                if pl.get("aoi"):
                    how += f"，在「{pl['aoi']}」范围内"
                if pl.get("stale") or (pl.get("fix_t") and now - pl["fix_t"] > 300):
                    how += f"，是{ago(now - (pl.get('fix_t') or now))}的定位"
            out.append(f"【位置】主人大概在：{pl['text']}（{how}，只是大概）。"
                       "说位置只能说「应该在…附近吧」，最多说到路名、不报门牌号，别说成「我们就在某某这儿」——除非照片里清清楚楚看得到")
            near = self._near_list(pl)
            src = "高德地图查到的，方位距离按主人现在的位置算" if pl.get("items") is not None else "联网查到的"
            out.append(f"【附近可以去的地方】（{src}；提议去哪只能用这里的名字）\n"
                       + ("\n".join(f"- {x['name']}：{x['what']}" + (f"（{x['dist']}）" if x.get("dist") else "") for x in near)
                          or "（还没查到——别提具体地名，可以提议「往人少的方向走走」这种）"))
        else:
            out.append("【位置】不知道（别猜城市、街道和店名）")
        with self.lock:
            un = self.pacer.unanswered
        if un:
            out.append(f"【主人接话】你最近主动说的 {un} 句主人都没接：他可能在想事。这次要么更有分量（一个具体的小请求或提议），"
                       "要么干脆写「不说：」")
        out.append("【一路上看到的】（从早到晚）\n" + ("\n".join(f"- {ago(now - m['t'])}：{m['see']}" for m in mem) or "（刚出门，还没有）"))
        out.append("【最近对话】（主人 = 戴眼镜的人；旁人 = 别人；你 = 你说过的；你（打字）= 你打在镜片上的）\n"
                   + ("\n".join(f"- （{ago(now - d['t'])}）{d['who']}：{d['text']}" for d in dl) or "（还没说过话）"))
        out.append("【你最近说过的话】（别再说一样的意思、别用一样的开头）\n" + ("\n".join(f"- {s}" for s in said) or "（还没说过）"))
        if turn.kind == "reply" and turn.utt:
            lines = [d["text"] for d in dl if d["who"] == "主人" and turn.utt["t_end"] - d["t"] <= 15]
            if turn.utt["text"] not in lines:
                lines.append(turn.utt["text"])
            out.append("【主人刚说】" + "".join(lines[-3:]))
        if turn.kind == "type":
            last = [d for d in dl if d["who"] == "旁人"]
            if last:
                out.append(f"【旁人刚说】{last[-1]['text']}")
        if frame is not None:
            out.append(f"【照片】附了一张 {ago(now - frame['t'])}拍的（主人第一人称视角，眼镜相机，可能歪、倒、糊、被手挡住）")
        else:
            out.append("【照片】这次没附照片（画面跟你上次看到的差不多，或者暂时没有新画面）——别凭空描述眼前；"
                       "眼前有什么只能参考【一路上看到的】。不用写「看见：」那行，直接写「说：」")
        return "\n".join(out)

    def _near_list(self, pl):
        """位置的附近列表：高德来的在 pl["items"]（按主人当前 GCJ 坐标现算方位距离），否则按地名查（Nearby，联网，有缓存）。"""
        if not pl:
            return []
        if pl.get("items") is not None:
            return describe_items(pl["items"], pl.get("glat"), pl.get("glon"))
        return self.nearby.get(pl["text"]) if self.nearby is not None else []

    def _think(self, turn):
        try:
            self._think_inner(turn)
        except Exception as e:  # noqa: BLE001
            log.exception("漫游 想 出错：%s", e)
            turn.cancel(f"出错：{e}")
            self._log("think", id=turn.id, kind=turn.kind, error=str(e)[:300])
        finally:
            turn.think_done = True
            turn.stall = None
            if getattr(turn, "eye", False):
                turn.eye = False
                self._eye_n = max(0, self._eye_n - 1)
            if getattr(self._tls, "turn", None) is turn:
                self._tls.turn = None
            if turn.kind not in VOICE_KINDS or turn.canceled:
                turn.done = True
            self.voice_q.put((turn, None))      # 告诉朗读线程这一次的块都交完了
            self.wake.set()

    def _think_inner(self, turn):
        c = self.c
        now = self.clock()
        if turn.canceled:
            return
        frame = turn.frame
        if frame is None and turn.kind in MUST_KINDS + ("type",):
            frame = self._latest_frame(now) if turn.kind in MUST_KINDS else None
        if frame is not None and turn.kind == "reply" and str(c.get("reply_image", "auto")) == "auto":
            # 附图首字慢约 1 秒（实测 3.6-flash：附图 p50 2.3 秒、不附 1.4 秒）：主人这句不是在问眼前的，而且模型刚看过这个画面
            # （跟上次送的差不多）或 reply_image_fresh_s 秒内看过画面（边走边聊画面一直在变，只认「差不多」的话
            # 几乎每句都附图；要点已经在【一路上看到的】里）→ 不附图（不附图的回话走快模型，再快约 1 秒）
            d = frame_diff(frame.get("sig"), self.sent_sig) if self.sent_sig is not None else None
            seen = d is not None and d < float(c.get("change_thr", 0.2))
            fresh = self.n_sent > 0 and now - self.sent_t <= float(c.get("reply_image_fresh_s", 30))
            if (seen or fresh) and not _VISUAL.search((turn.utt or {}).get("text") or ""):
                frame = None
                self.stats["reply_no_image"] += 1
        image = frame["data"] if frame is not None else None
        turn.route = "text" if image is None and turn.kind == "reply" and self.text_fn is not None else "deep"
        ctx = self._context(turn, frame, now)
        stream = SayStream(int(c.get("first_clause_min_chars", 4)))
        st = {"first": None, "chunks": 0, "full": ""}
        if turn.kind != "observe":
            self._set_status_busy("THINK")

        def on_text(piece, full):
            if st["first"] is None:
                st["first"] = self.clock()
            st["full"] = full
            if turn.stall:                     # 换路后新字来了：不卡了
                turn.stall = None
                self.wake.set()
            if turn.canceled or turn.kind not in VOICE_KINDS:
                return
            for ch in stream.feed(full):
                self._enqueue(turn, ch)

        turn.t["think"] = self.clock()
        self.wake.set()                            # hud：THINK / DEEP
        self._tls.turn = turn
        if image is not None:
            self._eye_n += 1                       # hud.sense.eye：模型在看新画面（_think 收尾时减）
            turn.eye = True
        stop_fn = lambda full: turn.canceled      # noqa: E731
        res, provider, fallback = None, "gemini", None
        if image is None and turn.kind == "reply" and self.text_fn is not None:
            # 不看画面的回话走快模型流式（纯文字，首字约 0.4 秒）；出错且一个块都还没念 → 退回多模态模型
            try:
                res = self.text_fn(self.system, ctx, on_text, stop_fn)
                provider = "fastllm"
                if not (res.get("text") or "").strip() and not turn.canceled:
                    raise RuntimeError("快模型回了空")
            except Exception as e:  # noqa: BLE001
                fallback = f"{type(e).__name__}: {e}"[:200]
                self.stats["text_fallback"] += 1
                if stream.n or turn.canceled:          # 已经念出去几块了：不重来，用手上的
                    res = {"text": st["full"], "usage": {}, "model": self.text_model, "first_ms": None}
                    provider = "fastllm"
                else:
                    log.warning("漫游回话快模型失败（%s），改用 %s", fallback, self.models[0])
                    turn.stall = "快脑超时" if "timeout" in fallback.lower() or "timed out" in fallback.lower() else "快脑出错"
                    turn.route = "deep"
                    self.wake.set()
                    res = None
                    stream = SayStream(int(c.get("first_clause_min_chars", 4)))
                    st.update(first=None, full="")
        if res is None:
            res = self.model_fn(self.system, ctx, image, on_text, stop_fn, kind=turn.kind)
        t_done = self.clock()
        text = res.get("text") or ""
        out = parse_out(text)
        turn.out = out
        if turn.kind in VOICE_KINDS and not turn.canceled:
            for ch in stream.feed(text, final=True):
                self._enqueue(turn, ch)
            if stream.n == 0 and turn.kind in MUST_KINDS and not out["skip"]:
                raw = clean_say("".join(ln for ln in text.splitlines() if not _SEE.match(ln)))
                if han_count(raw):                       # 模型没按格式写：主人问的必须回，整段念
                    for ch in cut_chunks(raw + "。", first=True)[0]:
                        self._enqueue(turn, ch)
        if provider == "fastllm":
            u = res.get("usage") or {}
            usd = self.ds.cost(u) if self.ds is not None and u else 0.0
            pin, pout = int(u.get("prompt_tokens") or 0), int(u.get("completion_tokens") or 0)
        else:
            usd, pin, pout = self._cost(res.get("usage") or {})
        if self.budget is not None:
            self.budget.add_usd(usd, f"walk_{turn.kind}")
        self.stats["think_" + turn.kind] += 1
        self.stats["tok_in"] += pin
        self.stats["tok_out"] += pout
        self.tele["tok"] = self.stats["tok_in"] + self.stats["tok_out"]
        first_ms = res.get("first_ms")
        self._lat("llm_ms", first_ms)
        # 附了图、模型看完了（「看见」那行写完了）就算这张送过：作废的（主人开口 / 说重复了）也一样，免得下一张拿旧底比又判变化。
        # 没附图时模型给的「看见」只是复述记忆，不进记忆也不上镜
        see_done = bool(out["see"]) and "\n" in text.split("看见", 1)[-1]
        if frame is not None and (see_done or not turn.canceled):
            self._mark_sent(frame, out["see"] if see_done or not turn.canceled else "", now)
            if out["see"]:
                self.hud.set(see=clip_width(out["see"], 16))
        shown = None
        if turn.kind in TEXT_KINDS and not turn.canceled:
            shown = self._show_typed(turn, out["lines"])
        if turn.kind not in VOICE_KINDS and turn.kind != "observe":
            self._set_status_busy(None)
        if first_ms is not None:
            self.lat["llm_ms_" + provider].append(int(first_ms))      # 两条路分开记 p50（不进 tele）
        rec = {"id": turn.id, "kind": turn.kind, "why": turn.why, "model": res.get("model"), "provider": provider,
               "fallback": fallback, "with_image": image is not None,
               "frame_seq": frame.get("seq") if frame else None, "frame_age_ms": int((now - frame["t"]) * 1000) if frame else None,
               "first_ms": first_ms, "ms": res.get("ms"), "tok_in": pin, "tok_out": pout, "usd": usd, "raw": text,
               "see": out["see"], "say": out["say"], "lines": out["lines"] or None, "skip": out["skip"],
               "canceled": turn.cancel_reason if turn.canceled else None, "shown": shown, "context": ctx,
               "retried": res.get("retried"), "think_total_ms": int((t_done - turn.t["think"]) * 1000)}
        if turn.utt:
            rec["utt"] = turn.utt.get("text")
            rec["speech_end_to_think_ms"] = int((turn.t["think"] - turn.utt["t_end"]) * 1000) if turn.utt.get("t_end") else None
        self._log("think", **rec)
        if out["skip"] and turn.kind in FREE_KINDS + ("type",):
            self.stats["model_skip"] += 1
            self._log("skip", id=turn.id, kind=turn.kind, why=f"模型选择不说：{out['skip']}")
        log.info("漫游 想 %s（%s，%s）%s ms → 看见「%s」%s", turn.kind, turn.why, provider, first_ms, out["see"],
                 f"说「{out['say']}」" if out["say"] else f"字 {out['lines']}" if out["lines"] else f"不说（{out['skip']}）")

    def _set_status_busy(self, what):
        """tele 里带当前在干嘛（THINK / TALK），status 只放子状态（VOICE / TEXT / PAUSE）。"""
        self.tele["act"] = what or "-"

    def _mark_sent(self, frame, see, now):
        self.sent_sig = frame.get("sig") if frame.get("sig") is not None else frame_sig(frame["data"])
        self.sent_t = now
        self.n_sent += 1
        self.stats["frames_sent"] += 1
        if str(self.c.get("save_photos", "sent")) in ("sent", "all"):
            self._save_frame(frame)
        see = clip_width(see or "", 16)
        if see:
            with self.lock:
                if not self.memory or self.memory[-1]["see"] != see:
                    self.memory.append({"t": frame["t"], "see": see})

    def _show_typed(self, turn, lines):
        width = float(self.c.get("text_max_width", 20))
        if self.c.get("guard_names", True):
            allowed = self._allowed()
            for x in [x for x in lines if suspect_text(x, allowed)]:
                why = suspect_text(x, allowed)
                self.stats["guard_drop"] += 1
                self._log("skip", id=turn.id, kind=turn.kind, why=f"防编：{why}", text=x)
                lines = [y for y in lines if y != x]
        lines = [clip_width(x, width) for x in lines if x][:2]
        if not lines:
            return False
        with self.lock:
            if turn.kind == "type" and self.pacer.mode != TEXT:
                self._log("skip", id=turn.id, kind=turn.kind, why="已回到语音，打的字不上镜")
                return False
            for x in lines:
                self.dialog.append({"t": self.clock(), "who": "你（打字）", "text": x})
        self.typed_until = self.clock() + float(self.c.get("text_hold_s", 15)) if self.skin != "os" else None   # os 自己渐隐
        self.caption_until = None
        self.hud.set(caption=lines)
        self.stats["typed"] += 1
        return self.hud.on

    # ---------------------------------------------------------- 说
    def _allowed(self):
        """地名防编的白名单语料：位置、附近列表、对话、一路上看到的标签、主人档案。"""
        pl = self.place_src.latest() if self.place_src is not None else None
        parts = [pl["text"]] + ([pl["aoi"]] if pl.get("aoi") else []) if pl else []
        if pl:
            parts += [x["name"] + x.get("what", "") for x in self._near_list(pl)]
        with self.lock:
            parts += [d["text"] for d in self.dialog] + [m["see"] for m in self.memory]
        return "\n".join(parts + [self.profile or ""])

    def _enqueue(self, turn, text):
        why = suspect_text(text, self._allowed()) if self.c.get("guard_names", True) else None
        if why:
            self.stats["guard_drop"] += 1
            if turn.kind in FREE_KINDS:
                turn.cancel(f"防编：{why}")
            self._log("skip", id=turn.id, kind=turn.kind, why=f"防编：{why}", text=text)
            log.info("漫游 防编：%s（%s）", why, text)
            return
        if turn.kind in FREE_KINDS:
            with self.lock:
                hit = max(((similar(text, s), s) for s in self.said), default=(0.0, ""))
            if hit[0] >= float(self.c.get("repeat_sim", 0.6)) and han_count(text) >= 4:
                if turn.cancel(f"跟说过的太像（{hit[0]:.2f}：{hit[1]}）"):
                    self.stats["repeat_drop"] += 1
                    self._log("skip", id=turn.id, kind=turn.kind, why=turn.cancel_reason, text=text)
                return
        with turn.lock:
            if text in turn.queued:                 # 模型把同一句「说：」写了两遍（快模型实测出现过）：不念第二遍
                self._log("skip", id=turn.id, kind=turn.kind, why="同一次里重复的一块", text=text)
                return
            turn.queued.append(text)
        if "first_chunk" not in turn.t:
            turn.t["first_chunk"] = self.clock()
        self.voice_q.put((turn, text))

    def _voice_loop(self):
        while not self.stop_ev.is_set():
            try:
                turn, text = self.voice_q.get(timeout=0.2)
            except queue.Empty:
                continue
            self._voice_item(turn, text)

    def drain_voice(self):
        """单测用：把排着的块在调用线程里念完。"""
        while True:
            try:
                turn, text = self.voice_q.get_nowait()
            except queue.Empty:
                return
            self._voice_item(turn, text)

    def _voice_item(self, turn, text):
        try:
            if text is None:
                if turn.think_done:
                    self._turn_finished(turn)
                return
            if turn.canceled or not self._voice_gate(turn):
                return
            self._say_chunk(turn, text)
        except Exception as e:  # noqa: BLE001
            log.exception("漫游朗读出错：%s", e)

    def _voice_gate(self, turn):
        hold = float(self.c.get("reply_hold_s", 3.0))
        if not turn.confirmed.is_set() and not turn.confirmed.wait(hold):
            turn.cancel("等不到截句确认")
        if turn.canceled:
            self._log("skip", id=turn.id, kind=turn.kind, why=turn.cancel_reason)
            return False
        deadline = time.monotonic() + hold          # 真时间（单测的假时钟不走）
        while True:
            with self.lock:
                ok, why = self.pacer.may_voice(turn.kind, self.clock(), wearer_talking=self.wearer_talking, first=not turn.voiced)
            if ok:
                return True
            if ok is False or time.monotonic() > deadline:
                if turn.cancel(why if ok is False else "主人一直在说"):
                    self._log("skip", id=turn.id, kind=turn.kind, why=turn.cancel_reason)
                return False
            if turn.canceled:
                return False
            time.sleep(0.05)

    def _say_chunk(self, turn, text):
        t0 = self.clock()
        self.speaking_turn = turn
        self._set_status_busy("TALK")
        self._saying = True
        self.wake.set()                     # 让调度线程马上把 hud status 切到 VOICE
        try:
            if self.speak:
                res = self.say_fn(text, should_stop=lambda: turn.canceled)
            else:
                res = {"ok": True, "skipped": "不出声（--no-speak / walk.speak=false）"}
        finally:
            self._saying = False
        t1 = self.clock()
        if turn.canceled:                   # 念的过程中主人开口了：推上去的这块可能已经在排队，再停一次
            if res.get("ok") and self.speak:
                self._hush_http("打断后补停")
            return
        ok = bool(res.get("ok"))
        if not ok:
            self.stats["say_fail"] += 1
            log.warning("漫游念「%s」失败：%s", text[:20], res.get("error") or res.get("err") or res.get("skipped"))
        dur = self._dur(res, text) if ok else 0.0
        fm = res.get("first_ms")
        # 第一段开始放的时刻：say_stream 回的是全推完的时刻，first_ms = 调用 → 第一段开始放
        t_sound = t0 + fm / 1000.0 if isinstance(fm, (int, float)) and 0 <= fm / 1000.0 <= t1 - t0 + 0.05 else t1
        start_play = max(t_sound, self.pacer.talk_until)
        with self.lock:
            if not turn.spoken and turn.kind in FREE_KINDS:
                self.pacer.free_spoken(t_sound)
            self.pacer.talked(turn.kind, t_sound, max(t1, start_play + dur))
            self.said.append(text)
        item = {"text": text, "t0": t0, "t1": t1, "say_ms": int((t1 - t0) * 1000), "first_ms": int((t_sound - t0) * 1000),
                "dur_s": round(dur, 2), "via": res.get("via"), "ok": ok, "synth_ms": res.get("synth_ms"),
                "play_ms": res.get("play_ms"), "segments": res.get("segments"),
                "err": res.get("error") or res.get("err") or res.get("skipped"), "fallback": res.get("fallback")}
        turn.spoken.append(item)
        if len(turn.spoken) == 1:
            turn.t["first_sound"] = t_sound
            self._lat("tts_ms", item["first_ms"])
            if turn.utt and turn.utt.get("t_end"):
                self._lat("e2e_ms", (t_sound - turn.utt["t_end"]) * 1000)
        self.caption_until = start_play + dur + float(self.c.get("caption_hold_s", 3))
        self.typed_until = None
        if self.skin == "os":                  # os：这段话到目前的全部行（≤ 6 行、每行 ≤ 18 字宽），眼镜只显示后 3 行、自己渐隐
            self.caption_until = None
            self.hud.set(caption=wrap_lines("".join(x["text"] for x in turn.spoken), float(self.c.get("os_caption_width", 18)),
                                            int(self.c.get("os_caption_lines", 6))))
        else:
            width = float(self.c.get("text_max_width", 20))
            self.hud.set(caption=wrap_lines("".join(x["text"] for x in turn.spoken), width, 2))
        self.stats["chunks_said"] += 1

    def _dur(self, res, text):
        for k, scale in (("dur_s", 1.0), ("tts_s", 1.0), ("dur_ms", 0.001)):
            v = res.get(k)
            if isinstance(v, (int, float)) and v > 0:
                return float(v) * scale
        bu = self.echo.busy_until() - self.clock()
        if bu > 0:
            return bu
        return 0.3 + 0.24 * han_count(text)

    def _turn_finished(self, turn):
        if turn.done and not turn.spoken:
            return
        turn.done = True
        if self.speaking_turn is turn:
            self.speaking_turn = None
        self._set_status_busy(None)
        if not turn.spoken:
            if turn.kind in VOICE_KINDS and not turn.canceled and turn.out and not turn.out.get("skip"):
                self._log("skip", id=turn.id, kind=turn.kind, why="模型没给能念的话")
            return
        with self.lock:
            self.dialog.append({"t": turn.spoken[0]["t1"], "who": "你", "text": "".join(x["text"] for x in turn.spoken)})
        tl = {k: int((v - turn.utt["t_end"]) * 1000) for k, v in turn.t.items()
              if turn.utt and turn.utt.get("t_end") and isinstance(v, (int, float))}
        rec = {"id": turn.id, "kind": turn.kind, "chunks": [{k: v for k, v in x.items() if k not in ("t0", "t1")} for x in turn.spoken],
               "text": "".join(x["text"] for x in turn.spoken), "interrupted": turn.cancel_reason if turn.canceled else None}
        if tl:
            rec["timeline_ms"] = tl           # 各时刻距「主人说完（最后一帧人声）」多少毫秒
            rec["e2e_ms"] = tl.get("first_sound")
        self._log("say", **rec)
        self.stats["turns_said_" + turn.kind] += 1
        log.info("漫游 说 %s：「%s」%s", turn.kind, rec["text"][:60],
                 f"（说完到出声 {rec['e2e_ms']} ms）" if rec.get("e2e_ms") is not None else "")

    def hush(self, why):
        """主人开口 / 进旁听 / 摘下：正在念的立刻停。"""
        now = self.clock()
        with self.lock:
            was = self.pacer.speaking(now)
            turn = self.speaking_turn
            if turn is not None and not turn.done:
                turn.cancel(why)
            self.pacer.hushed(now)
        self.echo.cut(now + 0.3)
        self.caption_until = now + 0.5
        self.stats["hush"] += 1
        self._log("hush", why=why, was_speaking=was, turn=turn.id if turn else None)
        log.info("漫游 停嘴（%s）", why)
        if self.speak:
            threading.Thread(target=self._hush_http, args=(why,), name="walk-hush", daemon=True).start()

    def _hush_http(self, why):
        t0 = time.perf_counter()
        try:                                    # 眼镜停播 + 清空排队，speech 记的「预计放到几点」跟着归零
            from . import speech
            speech.note_hush(self.phone)
        except Exception:  # noqa: BLE001
            pass
        try:
            fn = getattr(self.phone, "hush", None)
            if callable(fn):
                o = fn()
            else:
                r = self.phone.request("POST", "/ear/hush", timeout=5)
                if r.route_missing:
                    if not self.stats.get("hush_unsupported"):
                        log.warning("手机没有 /ear/hush，打断时停不了眼镜正在放的声音")
                    self.stats["hush_unsupported"] += 1
                    return
                o = r.json()
            self._lat("hush_ms", (time.perf_counter() - t0) * 1000)
            log.debug("/ear/hush（%s）→ %s", why, o)
        except Exception as e:  # noqa: BLE001
            log.warning("/ear/hush 失败：%s", e)

    def say_notice(self, text):
        """掉线看护等系统提示：直接念（不走节奏）。"""
        if self.speak:
            return self.say_fn(text)
        return {"ok": False, "skipped": "不出声"}

    # ---------------------------------------------------------- 子状态 / 显示
    def _mode_events(self, evs):
        for mode, why, t in evs:
            self.stats["mode_" + mode] += 1
            self._log("mode", mode=mode, why=why, evidence=self.pacer.evidence(t))
            log.info("漫游 切到 %s：%s", "旁听（只打字）" if mode == TEXT else "自由对话（语音）", why)
            if not self.pacer.paused:
                self._hud_tick(self.clock())
            if mode == TEXT:
                with self.lock:
                    for turn in self.turns:
                        if turn.kind in VOICE_KINDS and not turn.done and not turn.voiced:
                            turn.cancel("进入旁听")
                if self.pacer.speaking(self.clock()) or (self.speaking_turn is not None and not self.speaking_turn.done):
                    self.hush("进入旁听")
                self.hud.set(caption=None)
            else:
                self.typed_until = None
                self.hud.set(caption=None)

    def _caption_tick(self, now):
        if self.typed_until is not None and now >= self.typed_until:
            self.typed_until = None
            self.hud.set(caption=None)
        if self.caption_until is not None and now >= self.caption_until:
            self.caption_until = None
            if self.typed_until is None:
                self.hud.set(caption=None)

    def _tele_tick(self, now):
        if not self.push_tele:                 # os 皮肤不显示遥测：不推，省调用
            return
        if now - self.tele_sent_t < float(self.c.get("tele_every_s", 1.0)):
            return
        self.tele_sent_t = now
        self.hud.set(tele=dict(self.tele))

    # ---------------------------------------------------------- 摘下眼镜
    def _status_loop(self):
        while not self.stop_ev.wait(float(self.c.get("status_poll_s", 1.0))):
            try:
                st = self.phone.status_lite(timeout=3)
            except PhoneError:
                continue
            except Exception as e:  # noqa: BLE001
                log.debug("漫游拉 /status 失败：%s", e)
                continue
            self._status_once(st)

    def _status_once(self, st):
        """手机 /status 一轮：眼镜版本（定 os / term）、电量（hud.bat，变了才推）、摘戴。"""
        gd = st.get("glass_dev") if isinstance(st, dict) else None
        if isinstance(gd, dict) and gd.get("app_ver") and getattr(self.phone, "glass_ver", None) != gd["app_ver"]:
            self.phone.glass_ver = gd["app_ver"]
        self._skin_tick()                      # 眼镜版本知道了 / 换了：os ↔ term
        bat = gd.get("bat_pct") if isinstance(gd, dict) else None
        if isinstance(bat, (int, float)) and int(bat) != self._bat:
            self._bat = int(bat)
            self.hud.set(bat=self._bat)        # 给桌面镜像页（眼镜端用自己读到的）
        if self.c.get("wear_pause", True):
            self.wear_check(st, self.clock())

    def wear_check(self, st, now):
        ar = st.get("auto_reconnect") if isinstance(st, dict) else None
        val = ar.get("wearing") if isinstance(ar, dict) else None
        if not isinstance(val, bool):
            val = None
            if not self.wear["missing_noted"]:
                self.wear["missing_noted"] = True
                log.info("拿不到佩戴信号（auto_reconnect.wearing）：摘下眼镜不会自动暂停漫游")
                self._log("wear", action="unknown")
        if val != self.wear["val"]:
            self.wear["val"], self.wear["since"] = val, now
        held = now - self.wear["since"]
        if not self.pacer.paused and val is False and held >= float(self.c.get("wear_off_s", 20)):
            self.pause("摘下眼镜", held)
        elif self.pacer.paused and val is True and held >= float(self.c.get("wear_on_s", 8)):
            self.resume("戴回眼镜", held)

    def pause(self, why, held=0.0):
        with self.lock:
            if self.pacer.paused:
                return
            self.pacer.paused = True
            for t in self.turns:
                t.cancel(why)
        if self.pacer.speaking(self.clock()):
            self.hush(why)
        if self.frames is not None:
            self.frames.pause(True)
        if self.tap is not None:
            self.tap.boost(False)
        self._set_status(PAUSE)
        self.hud.set(caption=None)
        self.stats["pauses"] += 1
        self._log("walk", action="pause", why=why, held_s=round(held, 1))
        log.info("漫游暂停：%s（%.0f 秒）", why, held)

    def resume(self, why, held=0.0):
        with self.lock:
            if not self.pacer.paused:
                return
            self.pacer.paused = False
            self.pacer.new_scene(self.clock())
        self.audio_reset = True
        if self.frames is not None:
            self.frames.pause(False)
        if self.tap is not None:
            self.tap.boost(True)
        self._hud_tick(self.clock())
        self._log("walk", action="resume", why=why, held_s=round(held, 1))
        log.info("漫游继续：%s", why)

    # ---------------------------------------------------------- 镜腿
    def key_loop(self, stop, keysig=None):
        """轮询 /events 认镜腿：短按 = press()。同 run.py 的主循环（走 Tailscale 时长轮询），长按在漫游里不用。"""
        from .keys import SHORT, KeyDetector   # noqa: PLC0415
        kc = self.cfg["keys"]
        det = KeyDetector(kc["keycodes"], kc["short_max_ms"], kc["long_min_ms"], kc["stale_press_s"], signals=keysig,
                          cancel_wait_ms=kc.get("cancel_wait_ms", 600), cancel_slack_ms=kc.get("cancel_slack_ms", 1000))
        pc = self.cfg["phone"]
        since, err_at = None, 0.0

        def on_key(hit):
            if hit and hit[0] == SHORT:
                log.info("镜腿短按（%s ms）→ 漫游：说说眼前", hit[1].get("held_ms"))
                self.press()

        while not stop.is_set() and not self.stop_ev.is_set():
            try:
                if since is None:
                    since = int(self.phone.events(0, limit=1).get("last_seq", 0))
                wait_ms, poll = 0, pc["poll_interval_s"]
                if self.phone.remote:
                    if self.phone.caps.get("events_wait") and pc.get("remote_events_wait_ms"):
                        wait_ms, poll = int(pc["remote_events_wait_ms"]), 0.02
                    else:
                        poll = max(poll, float(pc.get("remote_poll_interval_s", 0.5)))
                if wait_ms and det.pending_cancel():
                    wait_ms = min(wait_ms, 500)
                o = self.phone.events(since, wait_ms=wait_ms)
                last = int(o.get("last_seq", since))
                if last < since:
                    since = last
                    continue
                for ev in o.get("events", []):
                    since = max(since, int(ev.get("seq", since)))
                    on_key(det.feed(ev))
                    on_key(det.tick())
                on_key(det.tick())
                since = max(since, last)
            except PhoneError as e:
                if time.time() - err_at > 30:
                    log.warning("漫游轮询 /events 失败：%s（继续重试）", e)
                    err_at = time.time()
                stop.wait(2)
                continue
            stop.wait(poll)


# ============================================================ 对外生命周期（run.py --walk / 模式总管 core/modes.py）
class WalkSession:
    """漫游的对外入口（给模式总管用）：能 start、能 stop、stop 后能再 start。

        s = WalkSession(cfg, phone, store=…, asr=…, tap=…, gemini=…, budget=…, camera=…, ds=…, keysig=…, on_wearer_text=…)
        s.start()      → WalkMode（已在跑就回当前的）
        s.press()      镜腿短按
        s.stop(5.0)    停嘴、停拍照、停定位、等线程退出、放掉龙头加速；自己建的 asr / tap 也关掉
        s.running / s.walk

    传进来的 phone / store / asr / tap / gemini / budget / camera / ds 归调用方（常驻进程）管，stop 不关它们；没传的 start 时自己建：
      asr = core.asr.ASR（whisper-server，起一次约几秒）、tap = core.tap.AudioTap（后台龙头拉声音）、gemini、budget、camera、
      ds = core.fastllm.FastLLM（[walk] reply_text_model 非空才建；没 key 就不用，回话全走 Gemini）、store。
    ds 传 False = 明确不要快模型这条路。每次 start 都新建 WalkMode / 取图来源 / 位置来源（它们的线程 stop 后不复用）。"""

    def __init__(self, cfg, phone, *, store=None, asr=None, tap=None, gemini=None, budget=None, camera=None, ds=None, keysig=None,
                 on_wearer_text=None):
        self.cfg, self.phone, self.keysig = cfg, phone, keysig
        self.on_wearer_text = on_wearer_text
        self.given = {"store": store, "asr": asr, "tap": tap, "gemini": gemini, "budget": budget, "camera": camera, "ds": ds}
        self.own = {}                  # start 时自己建的（stop 时收掉需要收的）
        self.walk = None
        self.lock = threading.RLock()

    @property
    def running(self):
        return self.walk is not None and not self.walk.stop_ev.is_set()

    def _get(self, name):
        v = self.given.get(name)
        return v if v is not None else self.own.get(name)

    def _build(self):
        """把没传进来的零件建好（已建过的接着用：store / gemini / budget / camera / ds 没有要关的东西）。"""
        cfg, c, phone = self.cfg, self.cfg.get("walk") or {}, self.phone
        if self._get("store") is None:
            from .store import Store
            self.own["store"] = Store(cfg["store"]["logs_dir"], cfg["store"]["save_audio"])
        if self._get("gemini") is None:
            from .gemini import Gemini
            self.own["gemini"] = Gemini(cfg)
        if self._get("budget") is None:
            from .budget import Budget
            self.own["budget"] = Budget(cfg)
        if self._get("camera") is None and phone is not None:
            from .camera import Camera
            self.own["camera"] = Camera(phone, cfg, signals=self.keysig, store=self._get("store"))
        if self.given.get("ds") is None and "ds" not in self.own and c.get("reply_text_model"):
            try:
                from .fastllm import FastLLM
                self.own["ds"] = FastLLM(cfg)
            except Exception as e:  # noqa: BLE001  （没 FASTLLM_API_KEY 等）
                log.warning("漫游：快模型起不来（%s），不看画面的回话也走 %s", e, cfg["fast"]["model"])
                self.own["ds"] = None
        if self._get("asr") is None:
            from .asr import ASR
            self.own["asr"] = ASR(cfg)
            self.own["asr"].start()
        if self._get("tap") is None and phone is not None:
            from .tap import AudioTap
            if not cfg["tap"]["enabled"]:
                log.warning("漫游靠后台龙头听主人说话：[tap] enabled=false / --no-tap 在漫游里不生效，照开")
            self.own["tap"] = AudioTap(phone, cfg)
            self.own["tap"].start()
            time.sleep(float(cfg["tap"]["interval_s"]) * 2.5)        # 让龙头先拉一轮

    def start(self):
        with self.lock:
            if self.running:
                return self.walk
            self._build()
            ds = self._get("ds")
            frames = make_frame_source(self.cfg.get("walk") or {}, camera=self._get("camera"), phone=self.phone)
            self.walk = WalkMode(self.cfg, self.phone, self._get("store"), self._get("asr"), self._get("gemini"), self._get("tap"),
                                 frames, self._get("budget"), ds=ds if ds else None, on_wearer_text=self.on_wearer_text)
            self.walk.start()
            return self.walk

    def press(self):
        w = self.walk
        if w is not None and not w.stop_ev.is_set():
            w.press()

    def stop(self, timeout=5.0):
        with self.lock:
            w, self.walk = self.walk, None
            if w is not None:
                w.stop(timeout=timeout)
            for name in ("tap", "asr"):                  # 自己起的龙头 / whisper-server 收掉（传进来的不碰）
                x = self.own.pop(name, None)
                if x is not None:
                    try:
                        x.stop()
                    except Exception as e:  # noqa: BLE001
                        log.warning("漫游停止：%s 关不掉：%s", name, e)


# ============================================================ run.py --walk 入口
def run_walk(cfg, args):
    """独立进程版：装配手机 / 选路 / 掉线看护 / 镜腿轮询，用 WalkSession 起漫游，跑到 Ctrl-C。只起漫游要的东西（不起场景 / 提词 / 慢思考）。"""
    import signal

    from .glasswatch import GlassWatch
    from .keys import KeySignals
    from .link import LinkManager
    from .phone import Phone
    from .store import Store

    c = cfg.get("walk") or {}
    phone = Phone(cfg["phone"]["url"], cfg["phone"]["http_timeout_s"])
    store = Store(cfg["store"]["logs_dir"], cfg["store"]["save_audio"])
    link = LinkManager(phone, cfg, store=store, state_path=cfg["phone"].get("state_file") or None)
    keysig = KeySignals()
    sess = WalkSession(cfg, phone, store=store, keysig=keysig)
    speak = bool(c.get("speak", True)) and bool(cfg["fast"].get("speak", True))

    def notice(text):
        w = sess.walk
        return w.say_notice(text) if w is not None else {"ok": False, "skipped": "漫游没在跑"}

    watch = GlassWatch(phone, cfg, store=store, speak_fn=notice if speak else None)
    stop = threading.Event()

    def _sig(*_):
        log.info("收到退出信号")
        stop.set()

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)
    link.check_once()
    log.info("手机连接：%s", link.summary())
    caps = phone.probe_caps()
    log.info("手机 %s 能力：%s", phone.base, ", ".join(f"{k}={'有' if v else '无'}" for k, v in caps.items()) or "未知")
    try:
        link.start()
        watch.start()
        walk = sess.start()
        log.info("READY（漫游）")
        walk.key_loop(stop, keysig)
    finally:
        sess.stop()
        watch.stop()
        link.stop()
        log.info("退出")
