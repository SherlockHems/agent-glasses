"""朗读：文字 → 语音 → 眼镜扬声器（眼镜没有 TTS 引擎时用）。

眼镜系统里没有 TTS 引擎，/ear/say 回 SAY_FAILED，所以在电脑上合成 16kHz 单声道 16bit WAV，经 /ear/play 推到眼镜扬声器。
Mac 自带的 say 一句话约 0.3～0.8 秒；下行实测约 1 Mbps，3 秒的句子（96KB）约 0.8 秒传完。

统一朗读入口（漫游模式也直接调 say / synth_wav）
  - synth_wav(text, vcfg)：按 [voice] engine 合成（volc = 火山引擎豆包语音，core/tts_volc.py；mac = Mac `say`）。
    volc 没配 voice_id → 直接用 Mac；失败（超时 / 报错 / 没钥匙）→ fallback_voice_id → Mac，每一级记 warning
  - say(phone, text, vcfg, echo=None)：合成 + 按音量播放 + 登记回声窗口
  - say_stream(phone, text, vcfg, echo=None, should_stop=None)：豆包边合成边分段推 /ear/play（首段约 1 秒音频就先推）
  - 音量 [voice] volume_pct（默认 30）：两层——/ear/play 的 volume 档位（眼镜按当前用途设 music 0..15 或 alarm 0..7）
    + PCM 整体衰减（档位太粗时细调）。prompt_mute 打开后我们自己的播放改走闹钟流，档位按 alarm 那组换算
  - ensure_prompt_mute(phone, vcfg)：经 /ear/cfg 开 / 关眼镜系统提示音静音（GlassEar 存盘，重启后仍生效）
  - voice_cfg(cfg, mode)：[voice] 与 [voice.<mode>] 合并（分模式换音色 / 语速 / 音量用；没有该小节就是 [voice] 本身）

段与段怎么接（接不好就会「说两个字就停顿」）
  GlassEar ≤ 0.5.3 收到 play_begin 第一件事是停掉正在放的：上一段还在放就推下一段，前一段会被掐，只剩每句最后一段放全。
  （手机 EarPlay 只把「传输」串行化，不管播放。）
  所以每台手机记一个「我们推上去的声音预计放到几点」（play_until），每段推送二选一：
  - 排队（眼镜 GlassEar ≥ 0.5.4 且手机 GlassPhone ≥ 0.7.5，从 /ear/play 回包顶层 queue_ok 学到并缓存）：每段都带 queue=1，
    眼镜排在正在放的后面接着放——第二句的第一段也排在第一句尾巴后面。回声窗口按眼镜回的 ahead_ms（前面还要放多久）算
  - 退化（老眼镜 / 老手机 / 还不知道）：不带 queue，先等 play_until 过了再推（等的时候 should_stop 一变就不推了），
    宁可段间空零点几秒（下一段的传输时间），绝不掐字
  - say()：默认也排队（不掐前面没放完的）；interrupt=True = 老语义（新段掐掉正在放的 + 清空眼镜排队）
  - 打断：hush()（或 walk 的 /ear/hush 后调 note_hush）→ 眼镜清空排队并停播，这里把 play_until 归零
  - [voice] queue = "auto"（默认）| "off"（一律走退化路径，真机排队出问题时的开关）
"""
import array
import io
import math
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import wave

from .echo import wav_seconds
from .util import log

SAY = "/usr/bin/say"
RATE = 16000
DEFAULT_MAX = {"music": 15, "alarm": 7}      # 真机：music 组 15 档，alarm 7 档
QUEUE_MIN_GLASS = "0.5.4"                     # GlassEar 从这版起认 play_begin 的 queue（排在正在放的后面）
FALLBACK_MARGIN_S = 0.08                      # 退化路径：前一段预计放完后再多等这么一点才推（预计按「手机回包时刻 + 时长」算，本来就偏晚）


class TTSError(Exception):
    pass


def mac_tts_wav(text, voice="Tingting", rate_wpm=None, timeout_s=15):
    """把文字合成成 WAV 字节（16k/16bit/单声道）。失败抛 TTSError。"""
    text = (text or "").strip()
    if not text:
        raise TTSError("空文本")
    if not os.path.exists(SAY):
        raise TTSError("本机没有 /usr/bin/say")
    fd, path = tempfile.mkstemp(suffix=".wav", prefix="brain_tts_")
    os.close(fd)
    try:
        cmd = [SAY, "-o", path, "--file-format=WAVE", "--data-format=LEI16@16000"]
        if voice:
            cmd += ["-v", voice]
        if rate_wpm:
            cmd += ["-r", str(int(rate_wpm))]
        cmd.append(text)
        try:
            p = subprocess.run(cmd, capture_output=True, timeout=timeout_s)
        except subprocess.TimeoutExpired:
            raise TTSError(f"say 超时 {timeout_s}s")
        if p.returncode != 0:
            raise TTSError(f"say 退出码 {p.returncode}：{p.stderr.decode('utf-8', 'replace')[:200]}")
        with open(path, "rb") as f:
            data = f.read()
        if len(data) < 64 or data[:4] != b"RIFF":
            raise TTSError(f"say 产物不是 WAV（{len(data)} 字节）")
        return data
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


# ================================================================ PCM / WAV 小工具

def wav_to_pcm(wav):
    """WAV 字节 → (PCM16 字节, 采样率)。不是 RIFF 就当 16k 裸 PCM。"""
    if wav[:4] != b"RIFF":
        return wav, RATE
    with wave.open(io.BytesIO(wav), "rb") as w:
        return w.readframes(w.getnframes()), w.getframerate()


def pcm_to_wav(pcm, rate=RATE):
    bio = io.BytesIO()
    with wave.open(bio, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return bio.getvalue()


def scale_pcm(pcm, gain):
    """PCM16 小端整体乘 gain（削顶保护）。gain≈1 原样返回。"""
    if not pcm or abs(gain - 1.0) < 1e-3:
        return pcm
    a = array.array("h")
    a.frombytes(pcm[: len(pcm) // 2 * 2])
    if sys.byteorder != "little":
        a.byteswap()
    g = float(gain)
    for i, s in enumerate(a):
        v = int(s * g)
        a[i] = 32767 if v > 32767 else (-32768 if v < -32768 else v)
    if sys.byteorder != "little":
        a.byteswap()
    return a.tobytes()


def scale_wav(wav, gain):
    if abs(gain - 1.0) < 1e-3:
        return wav
    pcm, rate = wav_to_pcm(wav)
    return pcm_to_wav(scale_pcm(pcm, gain), rate)


def quiet_cut(pcm, target, look_back, win=320):
    """在 [target - look_back, target] 里找最安静的 10ms 窗（320 字节），返回切点字节位置（偶数）。切段尽量落在字间停顿上。"""
    target = min(len(pcm), target) // 2 * 2
    lo = max(0, target - look_back) // 2 * 2
    if target - lo < win:
        return target
    best, best_e = target, None
    a = array.array("h")
    a.frombytes(pcm[lo:target])
    n = win // 2
    for i in range(0, len(a) - n + 1, n // 2):
        e = sum(abs(x) for x in a[i:i + n])
        if best_e is None or e <= best_e:
            best_e, best = e, lo + (i + n // 2) * 2
    return best


# ================================================================ 音量 / 提示音静音

class _PhoneAudio:
    """一台手机（Phone 对象）上的播放状态：我们的播放走哪条流、各流最大档位、提示音静音开过没有。"""

    def __init__(self):
        self.media_as = None          # None = 不知道 / music；"alarm" = prompt_mute 开着，我们的播放走闹钟流
        self.known_stream = None      # 最近一次 /ear/play 回包里眼镜实际用的流（最权威）
        self.max = dict(DEFAULT_MAX)
        self.max_probed = False
        self.mute_applied = None      # 上次成功下发的 prompt_mute 值
        self.lock = threading.Lock()
        # 排队播放
        self.queue_ok = None          # 眼镜 + 手机都认 /ear/play?queue=1（None = 还不知道，按不认处理）
        self.play_until = 0.0         # time.monotonic()：我们推上去的声音预计放到几点
        self.push_lock = threading.Lock()   # 同一台手机的推送串行（退化路径要「等前面放完再推」，两个线程同时推会互相掐）
        self.stats = {"queue": 0, "fallback": 0, "interrupt": 0, "waited_ms": 0, "hush": 0}
        self.utter_lock = threading.RLock()  # 一整句（say_stream 合成 + 推完）占着：两句话的段不会交错排进眼镜


_PA = {}
_PA_LOCK = threading.Lock()


def _pa(phone):
    with _PA_LOCK:
        k = id(phone)
        if k not in _PA:
            _PA[k] = _PhoneAudio()
        return _PA[k]


def _find_key(o, key, depth=0):
    """在嵌套 dict / list 里找第一个 key（眼镜回执套了好几层）。"""
    if depth > 6:
        return None
    if isinstance(o, dict):
        if key in o:
            return o[key]
        for v in o.values():
            r = _find_key(v, key, depth + 1)
            if r is not None:
                return r
    elif isinstance(o, list):
        for v in o:
            r = _find_key(v, key, depth + 1)
            if r is not None:
                return r
    return None


def ensure_prompt_mute(phone, vcfg, force=False):
    """按 [voice] prompt_mute 经 /ear/cfg 开 / 关眼镜系统提示音静音。每台手机只发一次（GlassEar 存盘，重启后仍生效）。
    返回眼镜回执（没发 / 老 App 不支持 / 失败 → None，失败记 warning）。prompt_mute = None 表示不碰眼镜上的现值。"""
    want = (vcfg or {}).get("prompt_mute", True)
    if want is None:
        return None
    want = bool(want)
    pa = _pa(phone)
    if pa.mute_applied is want and not force:
        return None
    try:
        o = phone.ear_cfg({"prompt_mute": want})
    except Exception as e:  # noqa: BLE001  （Unsupported / PhoneError：老 App 或眼镜没连）
        log.warning("prompt_mute=%s 没下发成功：%s", want, e)
        return None
    pa.mute_applied = want
    m = _find_key(o, "media_as")
    with pa.lock:
        pa.media_as = "alarm" if (m == "alarm" or (m is None and want)) else None
        pa.known_stream = None
    log.info("提示音静音 prompt_mute=%s 已下发（我们的播放走 %s 流）", want, pa.media_as or "music")
    return o


def _probe_max(phone, pa):
    """music 组最大档位：从 /ear/status 的 tts_info.audio.vol_music_max 读（只读一次；读不到用 15）。"""
    if pa.max_probed:
        return
    pa.max_probed = True
    try:
        r = phone.request("GET", "/ear/status", timeout=4)
        o = r.json() if "json" in (r.ctype or "") else {}
        mx = _find_key(o.get("tts_info") or {}, "vol_music_max")
        if isinstance(mx, int) and mx > 0:
            pa.max["music"] = mx
    except Exception:  # noqa: BLE001
        pass


def volume_plan(phone, vcfg):
    """volume_pct → {stream, max, level, gain}。
    level = 眼镜音量档位（向上取整，保证不比目标小）；gain = PCM 衰减，把向上取整多出来的那点压回去。
    例：music 15 档、30% → 目标 4.5 档 → level 5、gain 0.9；alarm 7 档、30% → 2.1 → level 3、gain 0.7。
    （安卓档位到响度不是严格线性，这是近似；真机听感不对就直接改 volume_pct。）"""
    pct = (vcfg or {}).get("volume_pct", 30)
    if pct is None:                                   # None = 不管音量（不带 volume 参数、不衰减，眼镜现在多大就多大）
        return {"stream": None, "max": None, "level": None, "gain": 1.0, "pct": None}
    pct = max(0.0, min(100.0, float(pct)))
    pa = _pa(phone) if phone is not None else _PhoneAudio()
    if phone is not None:
        _probe_max(phone, pa)
    with pa.lock:
        stream = pa.known_stream or ("alarm" if pa.media_as == "alarm" else "music")
        mx = int(pa.max.get(stream) or DEFAULT_MAX.get(stream, 15))
    if pct <= 0:
        return {"stream": stream, "max": mx, "level": 0, "gain": 0.0, "pct": pct}
    want = pct / 100.0 * mx
    level = max(1, min(mx, math.ceil(want - 1e-9)))
    gain = max(0.25, min(1.0, want / level))
    return {"stream": stream, "max": mx, "level": level, "gain": round(gain, 3), "pct": pct}


def _learn(phone, reply):
    """从 /ear/play 回包里学：眼镜实际用的流和它的最大档位（end.volume = {stream, max, before, now}）。"""
    if phone is None or not isinstance(reply, dict):
        return
    v = _find_key(reply, "volume")
    if isinstance(v, dict) and v.get("stream"):
        pa = _pa(phone)
        with pa.lock:
            pa.known_stream = v["stream"]
            if isinstance(v.get("max"), int) and v["max"] > 0:
                pa.max[v["stream"]] = v["max"]


def _brief(reply, limit=1500):
    """手机回包压成一行进日志（回包里没有 key；只截长度）。"""
    import json
    try:
        s = json.dumps(reply, ensure_ascii=False, default=str)
    except Exception:  # noqa: BLE001
        s = repr(reply)
    return s if len(s) <= limit else s[:limit] + "…"


# ================================================================ 排队播放

def _ver_ge(v, need):
    try:
        return tuple(int(x) for x in str(v).strip().split(".")) >= tuple(int(x) for x in str(need).strip().split("."))
    except (TypeError, ValueError):
        return False


def queue_mode(phone, vcfg=None):
    """这台手机现在推朗读段能不能带 queue=1（眼镜排在正在放的后面接着放）。
    学到过（/ear/play 回包顶层 queue_ok）就用学到的；没学到过：手机 routes 的 /ear/play 那行写了 queue= 且眼镜 ≥ 0.5.4 才算能；
    其余（老眼镜 / 老手机 / 还不知道）一律 False = 退化路径（等上一段预计放完再推）。[voice] queue = "off" 强制 False。"""
    if str((vcfg or {}).get("queue", "auto")).lower() in ("off", "false", "0", "no"):
        return False
    pa = _pa(phone)
    if pa.queue_ok is not None:
        return pa.queue_ok
    caps = getattr(phone, "caps", None) or {}
    return bool(caps.get("ear_play_queue")) and _ver_ge(getattr(phone, "glass_ver", None), QUEUE_MIN_GLASS)


def _learn_queue(phone, reply):
    """从 /ear/play 回包学「眼镜 + 手机认不认 queue」：
    顶层有 queue_ok（GlassPhone ≥ 0.7.5 才放，= 眼镜 play_begin 回执里的 queue_ok，老眼镜 false）→ 就是它；
    没有顶层 queue_ok 但有 begin.glass_reply（老手机 0.7.4：不认 queue 参数，眼镜再新也会被掐）→ False；都没有 → 不动。"""
    if phone is None or not isinstance(reply, dict):
        return
    if "queue_ok" in reply:
        v = bool(reply.get("queue_ok"))
    elif isinstance(reply.get("begin"), dict) and isinstance(reply["begin"].get("glass_reply"), dict):
        v = False
    else:
        return
    pa = _pa(phone)
    if pa.queue_ok is not v:
        log.info("眼镜排队播放：%s", "支持（GlassEar ≥ 0.5.4 + GlassPhone ≥ 0.7.5），朗读段一律排队" if v
                 else "不支持（老眼镜或老手机），每段等上一段预计放完再推（段间会空零点几秒，但不掐字）")
    pa.queue_ok = v


def _reply_ahead_s(reply):
    """排队推的这段前面还要放多久（秒）：眼镜 play_end 回执的 ahead_ms（手机 0.7.5 抄到顶层）。回包没说认 queue → None。"""
    if not isinstance(reply, dict) or not reply.get("queue_ok"):
        return None
    v = reply.get("ahead_ms")
    if v is None and isinstance(reply.get("end"), dict):
        v = reply["end"].get("ahead_ms")
    try:
        return max(0.0, float(v) / 1000.0) if v is not None else None
    except (TypeError, ValueError):
        return None


def note_hush(phone):
    """眼镜被 /ear/hush 停了（GlassEar 0.5.4 连排着的段一起清掉）：「预计放到几点」归零，下一段不用再等。
    walk 自己发 /ear/hush 时也调这个。"""
    if phone is None:
        return
    pa = _pa(phone)
    with pa.lock:
        pa.play_until = 0.0
        pa.stats["hush"] += 1


def _wait_turn(pa, should_stop, cap_s):
    """退化路径：等到前面推上去的预计放完（+ FALLBACK_MARGIN_S）。→ (等了多少毫秒, 是否因 should_stop 放弃)。最多等 cap_s。"""
    t0 = time.monotonic()
    deadline = t0 + max(0.0, cap_s)
    while True:
        if should_stop and should_stop():
            return int((time.monotonic() - t0) * 1000), True
        now = time.monotonic()
        until = pa.play_until + FALLBACK_MARGIN_S if pa.play_until > 0 else 0.0
        if now >= until or now >= deadline:
            if now >= deadline and now < until:
                log.warning("退化路径：前面的声音预计还要 %.1f 秒才放完，已等满 %.0f 秒，照推（可能掐掉一点）", until - now, cap_s)
            return int((now - t0) * 1000), False
        time.sleep(max(0.005, min(0.05, until - now, deadline - now)))


def _push(phone, wav, plan, echo, vcfg=None, should_stop=None, interrupt=False):
    """推一段朗读（say / say_stream 的每一段都走这里），并记「预计放到几点」。
    - 眼镜认排队 → 带 queue=1 立刻推，眼镜排在正在放的后面；回声窗口和 play_until 按眼镜回的 ahead_ms 算
    - 不认 / 不知道 → 不带 queue，先等前面预计放完再推（不掐字）；等的时候 should_stop() 变真就不推了
    - interrupt=True → 老语义：不带 queue、不等，眼镜掐掉正在放的 + 清空排队
    → (reply 或 None, err 或 None, play_ms, dur, info)；info = {mode: queue|fallback|interrupt, queue, ahead_s, waited_ms, stopped?}"""
    v = vcfg or {}
    pa = _pa(phone)
    dur = wav_seconds(wav)
    info = {"mode": "interrupt" if interrupt else "fallback", "queue": False, "ahead_s": 0.0, "waited_ms": 0}
    with pa.push_lock:
        q = (not interrupt) and queue_mode(phone, v)
        if q:
            info["mode"] = "queue"
        elif not interrupt:
            waited, stopped = _wait_turn(pa, should_stop, float(v.get("queue_wait_max_s", 20) or 20))
            info["waited_ms"] = waited
            pa.stats["waited_ms"] += waited
            if stopped:
                info["stopped"] = True
                return None, None, 0, dur, info
        ahead = max(0.0, pa.play_until - time.monotonic()) if q else 0.0
        o, err, play_ms, dur = _play(phone, wav, plan, echo, extra_wait_s=ahead, queue=q)
        t = time.monotonic()
        _learn_queue(phone, o)
        if err is None:
            if q and isinstance(o, dict) and o.get("queue_ok") is False:
                start = t                       # 带了 queue 但眼镜不认（中途换了老眼镜）：它已经掐掉前面的、马上放这段
            elif q:
                g = _reply_ahead_s(o)
                start = t + g if g is not None else max(pa.play_until, t)
            else:
                start = t
            with pa.lock:
                pa.play_until = start + dur
            info.update(queue=q, ahead_s=round(max(0.0, start - t), 3))
            pa.stats[info["mode"]] += 1
    return o, err, play_ms, dur, info


def hush(phone):
    """停掉眼镜正在放的 + 排着的（主人开口打断时用）。失败返回 None。"""
    note_hush(phone)
    try:
        r = phone.request("POST", "/ear/hush", timeout=5)
        return r.json() if "json" in (r.ctype or "") else {"status": r.status}
    except Exception as e:  # noqa: BLE001
        log.warning("/ear/hush 失败：%s", e)
        return None


# ================================================================ 合成

_VOLC = {}
_VOLC_LOCK = threading.Lock()


class VoiceNotSet(TTSError):
    """[voice] 没配火山音色：不算出错，直接用 Mac say。"""



def volc_client(vcfg):
    """按配置缓存一个 VolcTTS（留热会话要跨句复用）。"""
    from .tts_volc import VolcTTS
    v = vcfg or {}
    if not v.get("voice_id"):
        raise VoiceNotSet("[voice] voice_id 没填")
    k = (v.get("voice_id"), v.get("resource_id") or "", int(v.get("speed", 0) or 0), v.get("volc_route", "auto"),
         v.get("volc_resource"), v.get("proxy"), float(v.get("keep_warm_s", 60) or 0), v.get("http_url"), v.get("rt_url"))
    with _VOLC_LOCK:
        c = _VOLC.get(k)
        if c is None:
            c = _VOLC[k] = VolcTTS(v)
        return c


def voice_cfg(cfg, mode=None):
    """[voice] 与 [voice.<mode>] 合并后的配置（扁平 dict，子小节本身不带出来）。
    cfg 可以是整份配置（有 "voice" 键）或 [voice] 节本身；没有该模式小节 → [voice] 本身（去掉子小节）。"""
    cfg = cfg or {}
    base = cfg.get("voice") if isinstance(cfg.get("voice"), dict) else cfg
    out = {k: v for k, v in base.items() if not isinstance(v, dict)}
    sub = base.get(mode) if mode else None
    if isinstance(sub, dict):
        out.update({k: v for k, v in sub.items() if not isinstance(v, dict)})
        out["mode"] = mode
    return out


def _fallback_cfg(vcfg):
    """配置音色失败后的下一级：fallback_voice_id；没配 / 就是它自己 → None（直接退 Mac）。"""
    v = vcfg or {}
    fb = v.get("fallback_voice_id")
    if not fb or fb == v.get("voice_id"):
        return None
    return dict(v, voice_id=fb, resource_id="", fallback_voice_id="")


def warm(vcfg):
    """预热豆包（启动 / 进漫游模式时调一次，后台线程里调更好）：auto 路顺带探 HTTP 开没开，realtime 路先把会话连好。
    留热期（keep_warm_s）内第一句首包从约 1.5～2.8 秒降到约 0.5 秒。engine 不是 volc 或失败返回 False。"""
    v = vcfg or {}
    if (v.get("engine") or "volc") != "volc":
        return False
    try:
        return volc_client(v).warm()
    except VoiceNotSet:
        log.info("[voice] 没配火山音色，朗读用 Mac 自带的声音")
        return False
    except Exception as e:  # noqa: BLE001
        log.warning("豆包预热失败：%s", e)
        return False


def _mac(text, vcfg):
    v = vcfg or {}
    return mac_tts_wav(text, voice=v.get("mac_voice") or "Tingting", rate_wpm=v.get("mac_rate_wpm") or None)


def _synth(text, vcfg):
    """→ (wav, info)。info = {engine, synth_ms, first_ms?, fallback?}。两路都失败抛 TTSError。"""
    v = vcfg or {}
    t0 = time.monotonic()
    info = {"engine": "mac"}
    if (v.get("engine") or "volc") == "volc":
        fails = []
        for vv in (v, _fallback_cfg(v)):            # 配置音色 → 备用音色 → 下面的 Mac
            if vv is None:
                continue
            try:
                c = volc_client(vv)
                pcm = c.synth_pcm(text, timeout_s=float(vv.get("timeout_s", 4) or 4))
                info = {"engine": "volc", "route": c.last.get("route"), "first_ms": c.last.get("first_ms"),
                        "voice": vv.get("voice_id")}
                if fails:
                    info["fallback"] = fails[0]
                info["synth_ms"] = int((time.monotonic() - t0) * 1000)
                return pcm_to_wav(pcm), info
            except VoiceNotSet:
                continue
            except Exception as e:  # noqa: BLE001  （VolcError / 没 key 的 RuntimeError / 没装 websockets 的 ImportError）
                nxt = "官方音色 " + str(v.get("fallback_voice_id")) if vv is v and _fallback_cfg(v) else "Mac say"
                log.warning("豆包语音合成失败（音色 %s），退回 %s：%s", vv.get("voice_id"), nxt, e)
                fails.append(f"{vv.get('voice_id')}: {type(e).__name__}: {e}"[:300])
        info = {"engine": "mac"}
        if fails:
            info["fallback"] = "; ".join(fails)[:600]
    wav = _mac(text, v)
    info["synth_ms"] = int((time.monotonic() - t0) * 1000)
    return wav, info


def synth_wav(text, vcfg):
    """文字 → 16k 单声道 16bit WAV 字节。volc 失败自动退回 Mac。两路都失败抛 TTSError。"""
    return _synth(text, vcfg)[0]


# ================================================================ 播放

def _play(phone, wav, plan, echo, extra_wait_s=0.0, queue=False):
    """推一段 WAV（已按 plan 衰减），登记回声窗口。返回 (reply 或 None, err 或 None, play_ms, dur)。
    queue=True：带 queue=1（眼镜排在正在放的后面）；extra_wait_s = 估计前面还要放多久，眼镜回了 ahead_ms 就按它校回声窗口。"""
    from .phone import PhoneError, Unsupported
    dur = wav_seconds(wav)
    tok = echo.begin(dur + extra_wait_s, len(wav), "play") if echo is not None else None
    t0 = time.monotonic()
    params = {"volume": plan["level"]} if plan.get("level") is not None else {}
    if queue:
        params["queue"] = 1
    params = params or None
    try:
        o = phone.play(wav, "audio/wav", params=params)
    except Unsupported:
        if tok is not None:
            echo.cancel(tok)
        return None, "skipped:手机没有 /ear/play，只显示不出声", int((time.monotonic() - t0) * 1000), dur
    except PhoneError as e:
        if tok is not None:
            echo.cancel(tok)
        return None, f"下发失败：{e}", int((time.monotonic() - t0) * 1000), dur
    play_ms = int((time.monotonic() - t0) * 1000)
    _learn(phone, o)
    if o.get("ok"):
        if tok is not None:
            g = _reply_ahead_s(o) if queue else None
            echo.started(tok, dur + (g if g is not None else extra_wait_s))
        return o, None, play_ms, dur
    if tok is not None:
        echo.cancel(tok)
    # 失败时把手机回包完整记下来，不然日志里看不出原因
    log.warning("/ear/play 失败 code=%s message=%s 回包=%s", o.get("code"), o.get("message"), _brief(o))
    return o, f"/ear/play {o.get('code')} {o.get('message') or ''}".strip(), play_ms, dur


def say(phone, text, vcfg, echo=None, interrupt=False):
    """合成 + 按音量播放 + 登记回声窗口。
    默认排在眼镜正在放的后面（不掐前面没放完的；老眼镜等前面预计放完再推）；
    interrupt=True = 老语义（新段掐掉正在放的 + 清空眼镜排队），要「立刻改口」时用。
    返回 {ok, engine, synth_ms, play_ms, err?, bytes, dur_s, volume, reply, skipped?, fallback?, queue, ahead_s, waited_ms}。不抛异常。"""
    v = vcfg or {}
    text = (text or "").strip()
    res = {"ok": False, "engine": None, "synth_ms": None, "play_ms": None}
    if not text:
        res["err"] = "空文本"
        return res
    ensure_prompt_mute(phone, v)
    try:
        wav, info = _synth(text, v)
    except Exception as e:  # noqa: BLE001
        res["err"] = f"合成失败：{e}"
        log.warning("朗读「%s」合成失败：%s", text[:20], e)
        return res
    res.update(info)
    plan = volume_plan(phone, v)
    wav = scale_wav(wav, plan["gain"])
    with _pa(phone).utter_lock:
        o, err, play_ms, dur, qi = _push(phone, wav, plan, echo, v, interrupt=interrupt)
    res.update({"play_ms": play_ms, "bytes": len(wav), "dur_s": round(dur, 2), "volume": plan, "reply": o,
                "queue": qi["mode"], "ahead_s": qi["ahead_s"], "waited_ms": qi["waited_ms"]})
    if err:
        res["err"] = err
        if err.startswith("skipped:"):
            res["skipped"] = err[8:]
    else:
        res["ok"] = True
    return res


def say_stream(phone, text, vcfg, echo=None, should_stop=None):
    """豆包边合成边推：攒够 stream_first_s（默认 1 秒）音频先推第一段，之后每段 ≥ stream_seg_s 或到结尾再推。
    段与段怎么接（GlassEar ≤ 0.5.3 新段一到就掐掉正在放的，见文件头）：
      - 眼镜认排队（GlassEar ≥ 0.5.4 + GlassPhone ≥ 0.7.5）：每一段都带 queue=1，排在正在放的后面接着放（同格式 PCM 复用一个
        AudioTrack 连续写，段间无缝）；第二句的第一段也排在第一句尾巴后面
      - 不认：每段先等前面预计放完再推（段间空出下一段的传输时间，约 0.3～0.5 秒，但不掐字）
    整句占着这台手机的「句子锁」：两句话的段不会交错排进眼镜（另一句等这句推完再排）。
    engine=mac 或豆包首包前就失败 → 整句退回 say()。should_stop()=True 时停止合成和后续推送（已推的段由调用方 hush）。
    返回 {ok, engine, synth_ms(首包), first_play_ms(调用→第一段推上去), first_ahead_s(第一段前面还要放多久), play_ms(调用→最后一段推完),
    dur_s(推上去的总时长), segments, queue(queue|fallback), waited_ms(退化路径一共等了多久), err?, stopped?}。"""
    lock = _pa(phone).utter_lock
    while not lock.acquire(timeout=0.1):
        if should_stop and should_stop():
            return {"ok": False, "engine": (vcfg or {}).get("engine") or "volc", "segments": 0, "stopped": True,
                    "first_play_ms": None, "play_ms": 0, "synth_ms": None}
    try:
        return _say_stream(phone, text, vcfg, echo, should_stop)
    finally:
        lock.release()


def _say_stream(phone, text, vcfg, echo=None, should_stop=None):
    v = vcfg or {}
    text = (text or "").strip()
    if (v.get("engine") or "volc") != "volc" or not text:
        return say(phone, text, v, echo)
    ensure_prompt_mute(phone, v)
    t0 = time.monotonic()
    plan = volume_plan(phone, v)
    first_b = int(float(v.get("stream_first_s", 1.0)) * RATE) * 2
    seg_b = int(float(v.get("stream_seg_s", 3.0)) * RATE) * 2
    res = {"ok": False, "engine": "volc", "synth_ms": None, "first_play_ms": None, "play_ms": None,
           "segments": 0, "volume": plan, "voice": v.get("voice_id"), "dur_s": 0.0, "queue": None, "waited_ms": 0}
    q = queue.Queue()
    state = {"errs": [], "replies": []}

    def sender():
        while True:
            pcm = q.get()
            if pcm is None:
                return
            if should_stop and should_stop():
                continue
            wav = pcm_to_wav(scale_pcm(pcm, plan["gain"]))
            o, err, _ms, dur, qi = _push(phone, wav, plan, echo, v, should_stop=should_stop)
            res["queue"] = qi["mode"]
            res["waited_ms"] += qi["waited_ms"]
            if qi.get("stopped"):                     # 退化路径等前一段放完时主人开口了：这段不推
                res["stopped"] = True
                continue
            if err:
                state["errs"].append(err)
                continue
            state["replies"].append(o)
            res["segments"] += 1
            res["dur_s"] = round(res["dur_s"] + dur, 2)
            if res["first_play_ms"] is None:
                res["first_play_ms"] = int((time.monotonic() - t0) * 1000)
                res["first_ahead_s"] = qi["ahead_s"]

    th = threading.Thread(target=sender, name="say-stream", daemon=True)
    th.start()
    buf = bytearray()
    pushed = 0
    c = None
    try:
        c = volc_client(v)
        gen = c.stream_pcm(text, timeout_s=float(v.get("timeout_s", 4) or 4))
        try:
            for b in gen:
                if res["synth_ms"] is None:
                    res["synth_ms"] = int((time.monotonic() - t0) * 1000)
                if should_stop and should_stop():
                    res["stopped"] = True
                    break
                buf += b
                need = first_b if pushed == 0 else seg_b
                if len(buf) >= need + 3200:                       # 多攒 0.1 秒，好在 need 附近找停顿
                    cut = quiet_cut(bytes(buf), need + 3200, 3200 + 4800)
                    q.put(bytes(buf[:cut]))
                    del buf[:cut]
                    pushed += 1
        finally:
            gen.close()
        if buf and not res.get("stopped"):
            q.put(bytes(buf))
            pushed += 1
    except Exception as e:  # noqa: BLE001
        if pushed == 0 and not buf:
            q.put(None)
            th.join(timeout=1)
            fb = _fallback_cfg(v)
            if fb is not None:                      # 换备用音色照样流式（它再失败才退 Mac）
                log.warning("豆包流式合成失败（音色 %s，还没出声），整句改用备用音色 %s：%s", v.get("voice_id"), fb["voice_id"], e)
                r = say_stream(phone, text, fb, echo, should_stop)
            else:
                if not isinstance(e, VoiceNotSet):
                    log.warning("豆包流式合成失败（还没出声），整句退回 Mac say()：%s", e)
                r = say(phone, text, dict(v, engine="mac"), echo)
            r["fallback"] = f"{v.get('voice_id')}: {type(e).__name__}: {e}"[:300] + (
                ("; " + r["fallback"]) if r.get("fallback") else "")
            return r
        log.warning("豆包流式合成中途失败（已推 %d 段）：%s", pushed, e)
        if buf:
            q.put(bytes(buf))
        res["err"] = f"合成中途失败：{e}"
    q.put(None)
    th.join(timeout=60)
    res["play_ms"] = int((time.monotonic() - t0) * 1000)
    res["route"] = c.last.get("route") if c is not None else None
    if state["errs"]:
        res["err"] = "; ".join([res.get("err", "")] + state["errs"]).strip("; ")
        if all(e.startswith("skipped:") for e in state["errs"]):
            res["skipped"] = state["errs"][0][8:]
    res["ok"] = res["segments"] > 0 and not state["errs"] and "err" not in res
    if state["replies"]:
        res["reply"] = state["replies"][-1]
    return res
