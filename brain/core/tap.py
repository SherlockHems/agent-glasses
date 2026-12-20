"""后台音频龙头：用 /ear/since（全场）和 /audio/since（主人）把增量 PCM 拉到本机环形缓冲。

好处：短按时最近 60 秒已经在本机，不用再传 1.9MB 的 WAV（出门走 Tailscale 时这能省好几秒）。
新接口 404 → 这一路停掉，调用方退回 /ear/last、/audio/last。场景模式的持续转写也从这里取块。
"""
import collections
import threading
import time

from .phone import PhoneError, Unsupported
from .util import log

BPS = 32000  # 16k 单声道 16bit


class Ring:
    def __init__(self, keep_s):
        self.cap = int(keep_s * BPS)
        self.buf = bytearray()
        self.total = 0           # 累计收到的字节（单调增，给场景模式按位置切块用）
        self.last_rx = 0.0
        self.started = 0.0
        self.pos = 0
        self.supported = None    # None 未知 / True / False
        self.lock = threading.Lock()
        self.anchors = collections.deque(maxlen=4000)   # (累计位置, 这个位置对应的墙钟)：L0 断句换算「最后一个人声帧是几点」

    def append(self, data, end_wall=None):
        """end_wall = 这段最后一个字节对应的墙钟（手机 X-End-At 换算）；没有就按收到的时刻算。"""
        with self.lock:
            if not self.started:
                self.started = time.monotonic()
            self.buf += data
            self.total += len(data)
            if len(self.buf) > self.cap:
                del self.buf[: len(self.buf) - self.cap]
            self.last_rx = time.monotonic()
            self.anchors.append((self.total, end_wall if end_wall is not None else time.time()))

    def wall_at(self, pos):
        """累计位置 → 墙钟：找位置 ≥ pos 的最近锚点往回推（16k 单声道 = 每秒 32000 字节）；pos 比所有锚点都新就按最后一个外推。"""
        with self.lock:
            if not self.anchors:
                return time.time() - (self.total - pos) / BPS
            chosen = self.anchors[-1]
            for tot, wall in reversed(self.anchors):
                if tot < pos:
                    break
                chosen = (tot, wall)
            return chosen[1] - (chosen[0] - pos) / BPS

    def slice_total(self, a, b):
        """累计位置 [a, b) 的字节（已被覆盖的部分丢掉）。"""
        with self.lock:
            start_total = self.total - len(self.buf)
            i, j = max(0, a - start_total), max(0, min(len(self.buf), b - start_total))
            return bytes(self.buf[i:j]) if j > i else b""

    def last(self, seconds):
        n = int(seconds * BPS)
        n -= n % 2
        with self.lock:
            return bytes(self.buf[-n:]) if n > 0 else b""

    def since_total(self, total_pos):
        """从累计位置 total_pos 到现在的字节，以及新的累计位置（缓冲已覆盖的部分丢失）。"""
        with self.lock:
            start_total = self.total - len(self.buf)
            i = max(0, total_pos - start_total)
            return bytes(self.buf[i:]), self.total

    def buffered_s(self):
        with self.lock:
            return len(self.buf) / BPS


class AudioTap(threading.Thread):
    def __init__(self, phone, cfg):
        super().__init__(name="tap", daemon=True)
        self.phone = phone
        self.c = cfg["tap"]
        self.rings = {"ear": Ring(self.c["keep_s"]), "audio": Ring(self.c["keep_s"])}
        self._stop = threading.Event()
        self._err_at = {}
        self._kick_at = {}
        self._t0 = time.monotonic()
        self.sync = None          # (全场累计位置, 主人累计位置)：同一轮拉完两路时的末尾，L0 按它对齐两路（结尾对齐）
        self.boosted = False      # 场景开着（且没暂停）：数据线下按 interval_s 快拉，否则按 idle_interval_s
        self.suspended = False    # 摘下久了大脑主动关了麦克风 → 不按「没数据」自动重开

    def boost(self, on):
        """场景模式开 / 恢复时快拉（断句延迟受拉取间隔影响），关 / 暂停时放慢。"""
        self.boosted = bool(on)

    def suspend(self, on):
        """on = 麦克风是大脑故意关的，别自动重开；off = 恢复，清掉重开冷却，下一轮 _kick 立刻把两路重开。"""
        self.suspended = bool(on)
        if not on:
            self._kick_at.clear()

    def interval(self):
        if getattr(self.phone, "remote", False):
            return float(self.c.get("remote_interval_s", self.c["interval_s"]))
        if self.boosted:
            return float(self.c["interval_s"])
        return float(self.c.get("idle_interval_s", self.c["interval_s"]))

    def stop(self):
        self._stop.set()

    def fresh(self, which):
        r = self.rings[which]
        return bool(r.supported) and r.last_rx > 0 and time.monotonic() - r.last_rx <= self.c["fresh_s"]

    def get_last(self, which, seconds):
        """够新且够长才给；否则 None（调用方走 /…/last）。"""
        r = self.rings[which]
        if not self.fresh(which):
            return None
        if r.buffered_s() < seconds * 0.9 and time.monotonic() - r.started < seconds:
            return None
        return r.last(seconds)

    def _pull(self, which):
        r = self.rings[which]
        if r.supported is False:
            return
        try:
            data, nxt, _rate = self.phone.since(which, r.pos)
        except Unsupported:
            r.supported = False
            log.info("龙头：手机没有 /%s/since，这一路改用 /%s/last", which, which)
            return
        except PhoneError as e:
            now = time.monotonic()
            if now - self._err_at.get(which, 0) > 60:
                log.warning("龙头 /%s/since 出错：%s", which, e)
                self._err_at[which] = now
            return
        r.supported = True
        if nxt < r.pos:                       # 手机 App 重启，位置归零
            log.info("龙头 /%s/since 位置回退 %d → %d（手机重启？）", which, r.pos, nxt)
        r.pos = nxt
        if data:
            meta = (getattr(self.phone, "since_meta", None) or {}).get(which) or {}
            age = meta.get("end_age_s")
            r.append(data, end_wall=(meta.get("rx_wall") or time.time()) - age if age is not None and 0 <= age < 30 else None)

    def _kick(self, which):
        """这一路 kick_after_s 秒没数据 → 让手机重开（启动时、手机 App 重启后、眼镜会话重建后都靠它自愈）。"""
        r = self.rings[which]
        if r.supported is False or self.suspended:
            return
        now = time.monotonic()
        if now - max(r.last_rx, self._t0) < self.c.get("kick_after_s", 8.0):
            return
        if now - self._kick_at.get(which, -1e9) < self.c.get("kick_every_s", 30.0):
            return
        self._kick_at[which] = now
        name = "全场声道（眼镜 MIC）" if which == "ear" else "主人声道（CXR-L）"
        try:
            ok, msg = self.phone.start_stream(which, self.c.get("ear_source", "MIC"))
            log.info("龙头：%s %.0f 秒没数据，已让手机重开：%s %s", name, now - max(r.last_rx, self._t0),
                     "成功" if ok else "失败", msg)
        except PhoneError as e:
            log.warning("龙头：重开%s失败：%s", name, e)

    def run(self):
        while not self._stop.is_set():
            t0 = time.monotonic()
            for which in ("ear", "audio"):
                self._pull(which)
                self._kick(which)
            self.sync = (self.rings["ear"].total, self.rings["audio"].total)
            if all(r.supported is False for r in self.rings.values()):
                log.info("龙头：两路新接口都没有，龙头退出（触发时直接取 /ear/last）")
                return
            self._stop.wait(max(0.05, self.interval() - (time.monotonic() - t0)))
