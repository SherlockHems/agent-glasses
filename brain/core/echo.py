"""回声屏蔽：眼镜扬声器在放声音时，眼镜 MIC 会把它录进全场声道，L0 曾把眼镜自己的朗读转写成「对方：没收到新画面」。

办法：每次 /ear/play（或 /ear/say）都在这里登记一个「正在放」的时间窗：
  从开始推送那一刻起，到「预计播完 + tail_s（默认 1 秒）」为止。预计播完 = 推送时刻 + 预估传输时间 + PCM 时长；
  手机回了 /ear/play（PLAYING = 眼镜已经开始放）就按「回包时刻 + PCM 时长 + tail_s」再校一次，取晚的那个。
  推送失败（眼镜没放）就撤掉这个窗。
L0 断句时，落在任何一个窗里的全场声道帧一律当静音（不转写、不算断句）；主人声道不受影响。
"""
import threading
import time

BPS = 32000          # 16k 单声道 16bit


def wav_seconds(wav):
    """WAV（或裸 PCM16 16k）字节 → 秒数。按推送的 PCM 长度算播放时长。"""
    if not wav:
        return 0.0
    if wav[:4] == b"RIFF":
        try:
            import io
            import wave
            with wave.open(io.BytesIO(wav), "rb") as w:
                return w.getnframes() / float(w.getframerate() or 16000)
        except Exception:  # noqa: BLE001
            return max(0.0, (len(wav) - 44) / BPS)
    return len(wav) / BPS


class EchoGuard:
    def __init__(self, tail_s=1.0, kbps=1000, clock=time.time, keep_s=120):
        self.tail_s = float(tail_s)
        self.bytes_per_s = max(1.0, kbps * 1000 / 8)   # 下行实测约 1 Mbps
        self.clock = clock
        self.keep_s = keep_s
        self._w = {}                # token → [start, end, info]
        self._n = 0
        self._lock = threading.Lock()
        self.stats = {"windows": 0, "canceled": 0}

    def begin(self, dur_s, nbytes=0, what=""):
        """开始推送：登记一个窗，返回 token。"""
        now = self.clock()
        end = now + nbytes / self.bytes_per_s + float(dur_s) + self.tail_s
        with self._lock:
            self._n += 1
            tok = self._n
            self._w[tok] = [now, end, {"what": what, "dur_s": round(float(dur_s), 2)}]
            self.stats["windows"] += 1
            self._prune(now)
        return tok

    def started(self, tok, dur_s):
        """手机回包说眼镜已经开始放：按回包时刻重算结束点（取晚的）。"""
        now = self.clock()
        with self._lock:
            w = self._w.get(tok)
            if w:
                w[1] = max(w[1], now + float(dur_s) + self.tail_s)

    def cancel(self, tok):
        """推送失败、眼镜没放：撤掉这个窗。"""
        with self._lock:
            if self._w.pop(tok, None) is not None:
                self.stats["canceled"] += 1

    def muted(self, t0, t1=None):
        """[t0, t1] 跟任何一个「正在放」的窗有重叠 → True。"""
        t1 = t0 if t1 is None else t1
        with self._lock:
            return any(s <= t1 and t0 <= e for s, e, _ in self._w.values())

    def windows(self):
        with self._lock:
            return [(s, e, dict(i)) for s, e, i in self._w.values()]

    def _prune(self, now):
        for k in [k for k, (s, e, _) in self._w.items() if e < now - self.keep_s]:
            self._w.pop(k, None)
