"""PCM16 单声道小工具：WAV 读写、峰值放大、RMS。只用标准库（array）。"""
import array
import io
import math
import struct
import sys
import time as _time
import wave


def wav_to_pcm(data):
    """WAV 字节 → (pcm16 单声道 bytes, rate)。多声道取第一声道。"""
    with wave.open(io.BytesIO(data), "rb") as w:
        ch, sw, rate, n = w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()
        raw = w.readframes(n)
    if sw != 2:
        raise ValueError(f"只支持 16bit WAV，收到 {sw * 8}bit")
    if ch > 1:
        a = array.array("h")
        a.frombytes(raw)
        if sys.byteorder == "big":
            a.byteswap()
        a = a[::ch]
        if sys.byteorder == "big":
            a.byteswap()
        raw = a.tobytes()
    return raw, rate


def pcm_to_wav(pcm, rate=16000):
    bio = io.BytesIO()
    with wave.open(bio, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return bio.getvalue()


def _arr(pcm):
    a = array.array("h")
    a.frombytes(pcm[: len(pcm) - len(pcm) % 2])
    if sys.byteorder == "big":
        a.byteswap()
    return a


def dbfs(x):
    return 20 * math.log10(x / 32768.0) if x > 0 else -120.0


def peak_dbfs(pcm):
    a = _arr(pcm)
    if not a:
        return -120.0
    return dbfs(max(max(a), -min(a)))


def rms_dbfs(pcm):
    a = _arr(pcm)
    if not a:
        return -120.0
    # 抽样算，够准且快
    step = max(1, len(a) // 40000)
    s = a[::step]
    return dbfs(math.sqrt(sum(x * x for x in s) / len(s)))


def normalize_peak(pcm, target_dbfs=-3.0, max_gain=60.0):
    """把峰值放大到 target_dbfs（不超过 max_gain 倍）。返回 (新 pcm, 增益倍数, 原峰值 dBFS)。"""
    a = _arr(pcm)
    if not a:
        return pcm, 1.0, -120.0
    pk = max(max(a), -min(a))
    pk_db = dbfs(pk)
    if pk <= 0:
        return pcm, 1.0, pk_db
    gain = min(max_gain, (32768.0 * 10 ** (target_dbfs / 20)) / pk)
    if 0.95 <= gain <= 1.05:
        return pcm, 1.0, pk_db
    b = array.array("h", [32767 if v > 32767 else (-32768 if v < -32768 else v) for v in (int(x * gain) for x in a)])
    if sys.byteorder == "big":
        b.byteswap()
    return b.tobytes(), gain, pk_db


def slice_seconds(pcm, start_s, end_s, rate=16000):
    i = max(0, int(start_s * rate)) * 2
    j = max(i, int(end_s * rate) * 2)
    return pcm[i:j]


def seconds(pcm, rate=16000):
    return len(pcm) / (2.0 * rate)


def silence(sec, rate=16000):
    return b"\x00\x00" * int(sec * rate)


def pack_i16(vals):
    return struct.pack("<%dh" % len(vals), *vals)


def frame_levels(pcm, rate=16000, frame_ms=100):
    """按 frame_ms 一帧算 RMS（dBFS）列表。帧内隔 4 个样本抽一个，够准且快。"""
    a = _arr(pcm)
    n = max(1, rate * frame_ms // 1000)
    out = []
    for i in range(0, len(a) - n + 1, n):
        seg = a[i:i + n:4]
        out.append(dbfs(math.sqrt(sum(x * x for x in seg) / len(seg))) if seg else -120.0)
    return out


class VoiceGate:
    """切块模式（l0_mode=chunk / 没有龙头时）的能量门：whisper 遇静音会幻听，静音块不送转写。

    门槛 = max(abs_dbfs, min(底噪, floor_cap_dbfs) + margin_db)。底噪 = 最近 keep 块各自 10% 分位帧电平里的最小值
    （慢慢跟着环境走）；底噪估计封顶 floor_cap_dbfs——有人一直在说话时 10% 分位也是人声，不封顶会把人声当底噪。
    高于门槛的帧累计 ≥ min_voiced_s 才算有人声。真机眼镜 MIC：底噪约 -74 dBFS，人声 -60～-44 dBFS；
     屋里底噪 -54～-48，所以封顶放在 -45（见 Segmenter）。
    给了 vad（core.vad.SileroVAD）就改用它数人声帧：概率 ≥ vad_on 的 100ms 帧累计 ≥ min_voiced_s 才算有人声（每块从头算）。
    """

    def __init__(self, abs_dbfs=-68.0, margin_db=8.0, min_voiced_s=0.5, keep=6, frame_ms=100, floor_cap_dbfs=-45.0,
                 vad=None, vad_on=0.5):
        import collections
        self.abs_dbfs, self.margin_db, self.min_voiced_s = float(abs_dbfs), float(margin_db), float(min_voiced_s)
        self.floor_cap = float(floor_cap_dbfs)
        self.frame_ms = frame_ms
        self.floors = collections.deque(maxlen=keep)
        self.vad, self.vad_on = vad, float(vad_on)

    def check(self, pcm, rate=16000):
        lv = frame_levels(pcm, rate, self.frame_ms)
        if not lv:
            return False, {"voiced_s": 0.0}
        p10 = sorted(lv)[len(lv) // 10]
        self.floors.append(p10)
        floor = min(min(self.floors), self.floor_cap)
        thr = max(self.abs_dbfs, floor + self.margin_db)
        info = {"floor_dbfs": round(floor, 1), "thr_dbfs": round(thr, 1), "max_dbfs": round(max(lv), 1)}
        if self.vad is not None:
            self.vad.reset()
            fb = rate * self.frame_ms // 1000 * 2
            probs = [self.vad.prob(pcm[i:i + fb]) for i in range(0, len(pcm) - fb + 1, fb)]
            voiced = sum(1 for p in probs if p >= self.vad_on) * self.frame_ms / 1000
            info.update(engine="silero", vad_max=round(max(probs), 2) if probs else 0.0)
        else:
            voiced = sum(1 for x in lv if x >= thr) * self.frame_ms / 1000
            info["engine"] = "energy"
        info["voiced_s"] = round(voiced, 1)
        return voiced >= self.min_voiced_s, info


def voiced_seconds(pcm, threshold_dbfs, rate=16000, frame_ms=100):
    return sum(1 for x in frame_levels(pcm, rate, frame_ms) if x >= threshold_dbfs) * frame_ms / 1000


class Segmenter:
    """L0 按停顿断句（流式）：音频边到边切 100ms 帧，逐帧判「是不是人声」；有人声就开一句，停顿 ≥ pause_s 截句，
    单句 ≥ max_utt_s 就在最后 cut_search_s 秒里「最不像人声」的那帧后面强切（剩下的接着算下一句），人声累计 < min_voiced_s 的整句丢掉。

    人声判定两种：
    - vad（core.vad.SileroVAD，默认）：Silero 概率。没在说话时 ≥ vad_on 才开一句；句子里 ≥ vad_off 都算人声（迟滞，免得一个字
      轻一点就截断）；低于 vad_off 的帧算停顿。不看绝对电平，底噪高低不影响截句。
    - 能量门（vad=None，回退）：电平 ≥ 门槛。门槛 = max(abs_dbfs, min(底噪, floor_cap_dbfs) + margin_db)，
      底噪 = 最近 floor_keep_s 秒里每 2 秒一块的 10% 分位帧电平的最小值（第一块攒够前用已有帧的 10% 分位）。
      真机屋里底噪 -54～-48 dBFS：封顶 -60 会让门槛卡在 -52、停顿帧也算人声，15 句全是 8 秒强切，所以封顶放在 -45。
    两种都照样估底噪、算门槛，截好的句子里带 thr_dbfs / floor_dbfs，调参看得见。
    feed(pcm, pos, wall_of, muted)：pos = 这段第一个字节在流里的绝对位置（龙头 Ring.total 坐标）；wall_of(pos) → 墙钟；
    muted(t0, t1) 为真的帧（眼镜自己在放声音，回声）一律当静音、样本清零，不进句子也不算底噪。
    → 截好的句子列表，每句 dict：pcm、start_pos、end_pos、speech_end_pos（最后一帧人声的结尾）、voiced_s、dur_s、
      reason（pause / max / flush / gap）、t_speech_end、t_start（墙钟）、t_cut、engine、thr_dbfs、floor_dbfs、max_dbfs、muted_s，
      用 Silero 时另有 vad_mean（人声帧平均概率）、vad_pause（截句那段停顿的平均概率）。"""

    FRAME_MS = 100

    def __init__(self, abs_dbfs=-68.0, margin_db=8.0, floor_cap_dbfs=-45.0, pause_s=0.6, max_utt_s=8.0, min_voiced_s=0.4,
                 pre_roll_s=0.3, post_roll_s=0.2, floor_keep_s=60.0, cut_search_s=1.5, rate=16000,
                 vad=None, vad_on=0.5, vad_off=0.35):
        import collections
        self.rate = rate
        self.fbytes = rate * self.FRAME_MS // 1000 * 2
        self.abs_dbfs, self.margin_db, self.floor_cap = float(abs_dbfs), float(margin_db), float(floor_cap_dbfs)
        self.pause_n = max(1, round(pause_s * 1000 / self.FRAME_MS))
        self.max_n = max(self.pause_n + 1, round(max_utt_s * 1000 / self.FRAME_MS))
        self.min_voiced_s = float(min_voiced_s)
        self.pre_n = max(0, round(pre_roll_s * 1000 / self.FRAME_MS))
        self.post_n = max(0, round(post_roll_s * 1000 / self.FRAME_MS))
        self.search_n = max(2, round(cut_search_s * 1000 / self.FRAME_MS))
        self.floors = collections.deque(maxlen=max(1, int(floor_keep_s / 2)))
        self.vad, self.vad_on, self.vad_off = vad, float(vad_on), float(vad_off)
        self.engine = "silero" if vad is not None else "energy"
        self._block = []
        self.stats = collections.Counter()
        self.flog = collections.deque(maxlen=100)   # 最近的帧 (位置, 是否人声)：KTV 判「对方又开口」用
        self.reset()

    def reset(self):
        """丢掉半句和余字节（暂停 / 跳位时用）；底噪估计保留，Silero 的状态清掉。"""
        import collections
        self.next_pos = None
        self.rest = b""
        self.cur = []             # 当前句子的帧：(pos, level, voiced, bytes, muted, prob)
        self.pre = collections.deque(maxlen=self.pre_n or 1)
        self.in_speech = False
        if self.vad is not None:
            self.vad.reset()

    def prime(self, pcm):
        """开场景时用龙头里已有的最近一段声音先估底噪、热一下 Silero，不出句子（不然头 2 秒门槛只有 abs_dbfs）。"""
        for i in range(0, len(pcm) - self.fbytes + 1, self.fbytes):
            fr = pcm[i:i + self.fbytes]
            self._floor_add(self._level(fr))
            if self.vad is not None:
                self.vad.prob(fr)
        self.stats["primed_frames"] += len(pcm) // self.fbytes

    def _floor_add(self, lv):
        self._block.append(lv)
        if len(self._block) >= 20:
            self.floors.append(sorted(self._block)[len(self._block) // 10])
            self._block = []

    def threshold(self):
        """→ (门槛, 底噪估计或 None)。"""
        if self.floors:
            floor = min(self.floors)
        elif len(self._block) >= 5:
            floor = sorted(self._block)[len(self._block) // 10]
        else:
            floor = None
        thr = max(self.abs_dbfs, min(floor, self.floor_cap) + self.margin_db) if floor is not None else self.abs_dbfs
        return thr, floor

    def _level(self, fr):
        a = _arr(fr)
        seg = a[::4]
        return dbfs(math.sqrt(sum(x * x for x in seg) / len(seg))) if seg else -120.0

    def feed(self, pcm, pos, wall_of=None, muted=None):
        out = []
        if self.next_pos is not None and pos != self.next_pos:      # 龙头缓冲被覆盖 / 手机重启：位置接不上，半句照截
            self.stats["gaps"] += 1
            out += self._finish("gap", wall_of)
            self.rest = b""
            self.pre.clear()
        if not self.rest:
            self.next_pos = pos
            buf, base = pcm, pos
        else:
            buf, base = self.rest + pcm, pos - len(self.rest)
        n = len(buf) // self.fbytes
        for i in range(n):
            fr = buf[i * self.fbytes:(i + 1) * self.fbytes]
            fpos = base + i * self.fbytes
            mute = False
            if muted is not None and wall_of is not None:
                t0 = wall_of(fpos)
                mute = bool(muted(t0, t0 + self.FRAME_MS / 1000))
            out += self._frame(fpos, fr, mute, wall_of)
        self.rest = buf[n * self.fbytes:]
        self.next_pos = pos + len(pcm)
        return out

    def _frame(self, fpos, fr, mute, wall_of):
        if mute:
            self.stats["muted_frames"] += 1
            lv, fr = -120.0, b"\x00" * len(fr)
        else:
            lv = self._level(fr)
            self._floor_add(lv)
        prob = None
        if self.vad is not None:
            prob = self.vad.prob(fr)                 # 回声帧喂的是清零后的样本：Silero 状态照常往前走
            voiced = (not mute) and prob >= (self.vad_off if self.in_speech else self.vad_on)
        else:
            thr, _ = self.threshold()
            voiced = (not mute) and lv >= thr
        item = (fpos, lv, voiced, fr, mute, prob)
        self.flog.append((fpos, voiced))
        if not self.in_speech:
            if voiced:
                self.in_speech = True
                self.cur = list(self.pre) + [item]
                self.pre.clear()
            elif self.pre_n:
                self.pre.append(item)
            return []
        self.cur.append(item)
        last_v = max(i for i, x in enumerate(self.cur) if x[2])
        if len(self.cur) - 1 - last_v >= self.pause_n:
            return self._finish("pause", wall_of)
        if len(self.cur) >= self.max_n:
            return self._force_cut(wall_of)
        return []

    def _force_cut(self, wall_of):
        """单句太长：在最后 search_n 帧里最不像人声（Silero 概率最低；能量门时电平最低）的那帧后面切，后半截接着当下一句的开头。"""
        lo = max(1, len(self.cur) - self.search_n)
        if self.vad is not None:
            k = min(range(lo, len(self.cur)), key=lambda i: (self.cur[i][5], self.cur[i][1]))
        else:
            k = min(range(lo, len(self.cur)), key=lambda i: self.cur[i][1])
        head, tail = self.cur[:k + 1], self.cur[k + 1:]
        self.cur = head
        self.stats["cut_max"] += 1
        out = self._finish("max", wall_of, keep_state=True)
        if any(x[2] for x in tail):
            self.cur, self.in_speech = tail, True
        else:
            self.cur, self.in_speech = [], False
            self.pre.clear()
            self.pre.extend(tail[-self.pre_n:] if self.pre_n else [])
        return out

    def pending(self):
        """还没截下的半句（抢跑转写用）→ None 或 dict：start_pos、speech_end_pos（最后一帧人声的结尾）、
        end_pos（已收到的最后一帧结尾）、voiced_s、silence_s（最后一帧人声之后已经静了多久）、dur_s。
        截句时 _finish 出的句子 start_pos 和这里一样；中间没再出现人声的话 speech_end_pos 也一样（抢跑的转写就能直接复用）。"""
        if not self.in_speech or not self.cur:
            return None
        vs = [i for i, x in enumerate(self.cur) if x[2]]
        if not vs:
            return None
        last_v = vs[-1]
        return {"start_pos": self.cur[0][0], "speech_end_pos": self.cur[last_v][0] + self.fbytes,
                "end_pos": self.cur[-1][0] + self.fbytes, "voiced_s": round(len(vs) * self.FRAME_MS / 1000, 1),
                "silence_s": round((len(self.cur) - 1 - last_v) * self.FRAME_MS / 1000, 1),
                "dur_s": round(len(self.cur) * self.FRAME_MS / 1000, 1)}

    def pending_pcm(self):
        return b"".join(x[3] for x in self.cur)

    def flush(self, wall_of=None):
        """场景暂停 / 关、切到切块模式时：手里的半句照截（够长才发）。"""
        out = self._finish("flush", wall_of)
        self.rest = b""
        return out

    def _finish(self, reason, wall_of, keep_state=False):
        cur = self.cur
        if not keep_state:
            self.cur, self.in_speech = [], False
        if not cur or not any(x[2] for x in cur):
            return []
        last_v = max(i for i, x in enumerate(cur) if x[2])
        first_v = min(i for i, x in enumerate(cur) if x[2])
        frames = cur[:min(len(cur), last_v + 1 + self.post_n)]
        voiced_s = sum(1 for x in frames if x[2]) * self.FRAME_MS / 1000
        if voiced_s < self.min_voiced_s:
            self.stats["dropped_short"] += 1
            return []
        self.stats["utts"] += 1
        self.stats["cut_" + reason] += 0 if reason == "max" else 1      # cut_max 在 _force_cut 里记过了
        thr, floor = self.threshold()
        start_pos = frames[0][0]
        end_pos = frames[-1][0] + self.fbytes
        speech_end_pos = cur[last_v][0] + self.fbytes
        u = {"pcm": b"".join(x[3] for x in frames), "start_pos": start_pos, "end_pos": end_pos,
             "speech_end_pos": speech_end_pos, "speech_start_pos": cur[first_v][0],
             "voiced_s": round(voiced_s, 1), "dur_s": round((end_pos - start_pos) / (2.0 * self.rate), 2), "reason": reason,
             "engine": self.engine, "thr_dbfs": round(thr, 1), "floor_dbfs": round(floor, 1) if floor is not None else None,
             "max_dbfs": round(max(x[1] for x in frames), 1),
             "muted_s": round(sum(1 for x in frames if x[4]) * self.FRAME_MS / 1000, 1), "t_cut": _time.time()}
        if self.vad is not None:
            vp = [x[5] for x in frames if x[2]]
            u["vad_mean"] = round(sum(vp) / len(vp), 2) if vp else 0.0
            tail = [x[5] for x in cur[last_v + 1:]] if reason == "pause" else []
            u["vad_pause"] = round(sum(tail) / len(tail), 2) if tail else None
        if wall_of is not None:
            u["t_speech_end"] = wall_of(speech_end_pos)
            u["t_start"] = wall_of(start_pos)
        return [u]
