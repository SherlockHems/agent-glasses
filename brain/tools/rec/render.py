#!/usr/bin/env python3
"""把一条第一视角录像合成成片。

  python3 brain/tools/rec/render.py 20260131_150102_walk             # 出竖版 + 横版成片（recordings/<id>/out/）
  python3 brain/tools/rec/render.py --latest --preview               # 最新一条，快速预览（半分辨率、ultrafast）
  python3 brain/tools/rec/render.py <id> --from 60 --to 150          # 只出第 60～150 秒
  python3 brain/tools/rec/render.py <id> --only v --hud-y 0.12 --hud-w 0.7   # 只出竖版，HUD 往上挪、放大
  python3 brain/tools/rec/render.py /path/to/take_dir                # 直接给目录也行

画面：摄像头做底；镜片画面 HUD（480×380 黑底绿字）按「透过镜片看」叠上去——黑色当透明（screen 混合，或 --hud-mode key 抠黑），
      绿字带一点辉光（--glow），放在视野中上部（--hud-x / --hud-y / --hud-w 可调），四角轻微压暗（--no-vignette 关）。
  竖版 1080×1920（抖音 / 小红书）；横版 1920×1080（B 站：摄像头竖画面居中、两侧是同画面的虚化放大，镜片画面放大摆在右侧 --side）。
声音：现场声 mic.wav（主人 + 对方 + 环境）+ 我听到的 play.wav（Nova / 朗读）混音；play 响时把 mic 压一点（--no-duck 关）；
      两遍 loudnorm 到 -16 LUFS（--lufs）。混好的声音另存 out/audio_mix.wav。
对齐：按 meta.json 的时钟（眼镜 elapsedRealtimeNanos）摆各段；段缺了 / 段间有空：≤ --freeze-max 秒的空当定格上一帧，更长的出黑底卡片
      （写明没录到几秒）；HUD 的空当就是黑（= 透明）。互相关校对：
      - play.wav 的声音会被眼镜麦克风录进 mic.wav（外放回声）→ 用这个量出「主人真正听到」的时刻，可信就替换 meta 的估计延迟；
      - meta 不可信（缺字段 / 数值离谱）时，mic.wav 和大脑存档（brain/logs/<日期>/audio/q*.wav，单击快反存的 60 秒眼镜麦克风）
        做互相关，按 Mac 墙钟把 mic 摆回去；这段时间没有存档就跳过并警告。
输出：out/<id>_v.mp4、out/<id>_h.mp4（预览加 _preview）、out/audio_mix.wav、out/render.json（时间线、空当、对齐结果、警告）。
H.264 High + AAC 192k + faststart。需要 ffmpeg（先找 /opt/homebrew/bin，再找 PATH）。
"""
import argparse
import datetime as _dt
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import wave

HERE = os.path.dirname(os.path.abspath(__file__))
BRAIN = os.path.abspath(os.path.join(HERE, "..", ".."))
ROOT = os.path.join(os.path.dirname(BRAIN), "recordings")
LOGS = os.path.join(BRAIN, "logs")
FFMPEG = shutil.which("ffmpeg", path="/opt/homebrew/bin") or shutil.which("ffmpeg") or "ffmpeg"
FFPROBE = shutil.which("ffprobe", path="/opt/homebrew/bin") or shutil.which("ffprobe") or "ffprobe"
FONT = "/System/Library/Fonts/Hiragino Sans GB.ttc"
SEG_RE = re.compile(r"^(cam|hud)_(\d+)\.mp4$")
EPS = 0.02

try:
    import numpy as np
except ImportError:     # 互相关要 numpy；没有就跳过（照 meta 对齐）
    np = None


# ============================================================ 小工具
def run(cmd, quiet=True, check=True):
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if check and p.returncode != 0:
        tail = p.stderr.decode("utf-8", "replace")[-3000:]
        raise RuntimeError(f"ffmpeg 失败（rc={p.returncode}）：\n{tail}")
    return p


def probe(path):
    """→ {dur, w, h, fps, audio} 或 None（坏文件 / 不是视频）。"""
    try:
        p = subprocess.run([FFPROBE, "-v", "error", "-show_entries",
                            "format=duration:stream=codec_type,width,height,avg_frame_rate,duration", "-of", "json", path],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        o = json.loads(p.stdout or b"{}")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    vs = [s for s in o.get("streams") or [] if s.get("codec_type") == "video"]
    if not vs:
        return None
    v = vs[0]
    try:
        dur = float((o.get("format") or {}).get("duration") or v.get("duration") or 0)
    except (TypeError, ValueError):
        dur = 0.0
    fps = 0.0
    try:
        a, b = (v.get("avg_frame_rate") or "0/1").split("/")
        fps = float(a) / float(b) if float(b) else 0.0
    except (ValueError, ZeroDivisionError):
        pass
    if dur <= 0:
        return None
    return {"dur": dur, "w": int(v.get("width") or 0), "h": int(v.get("height") or 0), "fps": fps,
            "audio": any(s.get("codec_type") == "audio" for s in o.get("streams") or [])}


def wav_info(path):
    try:
        with wave.open(path, "rb") as w:
            return {"rate": w.getframerate(), "ch": w.getnchannels(), "frames": w.getnframes(),
                    "dur": w.getnframes() / float(w.getframerate() or 1)}
    except (OSError, wave.Error, EOFError):
        p = probe_audio(path)
        return p


def probe_audio(path):
    try:
        p = subprocess.run([FFPROBE, "-v", "error", "-show_entries", "format=duration:stream=sample_rate", "-of", "json", path],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        o = json.loads(p.stdout or b"{}")
        dur = float((o.get("format") or {}).get("duration") or 0)
        rate = int(((o.get("streams") or [{}])[0]).get("sample_rate") or 0)
        return {"rate": rate, "ch": 1, "frames": int(dur * rate), "dur": dur} if dur > 0 else None
    except (OSError, ValueError, subprocess.TimeoutExpired, TypeError):
        return None


def even(x):
    return int(round(x / 2.0)) * 2


def ts(sec):
    return f"{sec:.3f}"


# ============================================================ 录像目录 → 时间线
class Seg:
    def __init__(self, kind, idx, name, path):
        self.kind, self.idx, self.name, self.path = kind, idx, name, path
        self.pos = None            # 相对 T0 的秒
        self.dur = None            # 实际时长（ffprobe）
        self.meta_dur = None
        self.present = False
        self.info = None
        self.note = ""

    def end(self):
        return self.pos + self.dur

    def to_json(self):
        return {"kind": self.kind, "seg": self.idx, "name": self.name, "pos": round(self.pos, 3) if self.pos is not None else None,
                "dur": round(self.dur, 3) if self.dur else None, "meta_dur": self.meta_dur, "present": self.present,
                "note": self.note}


def _num(x):
    try:
        return int(x)
    except (TypeError, ValueError):
        return None


def load_take(d, warn):
    """→ dict(id, dir, meta, meta_ok, t0_wall_s, cam=[Seg], hud=[Seg], mic=..., play=..., D)。"""
    tid = os.path.basename(os.path.normpath(d))
    meta = {}
    mp = os.path.join(d, "meta.json")
    if os.path.isfile(mp):
        try:
            with open(mp, encoding="utf-8") as f:
                meta = json.load(f)
        except (OSError, ValueError) as e:
            warn(f"meta.json 读不了（{e}），按段顺序 + 时长估算")
    else:
        warn("没有 meta.json：按段号顺序首尾相接、声音从 0 秒起摆（可能不准）")
    t0_ns = _num(meta.get("t0_elapsed_ns"))
    meta_ok = bool(meta) and t0_ns is not None
    if meta and t0_ns is None:
        warn("meta.json 没有 t0_elapsed_ns：按段顺序估算")
    files = meta.get("files") if isinstance(meta.get("files"), list) else []
    by_name = {}
    for f in files:
        if isinstance(f, dict) and f.get("name"):
            by_name[f["name"]] = f
    present = {n for n in os.listdir(d) if SEG_RE.match(n)}
    names = set(present) | {n for n in by_name if SEG_RE.match(n)}
    tracks = {"cam": [], "hud": []}
    for n in names:
        m = SEG_RE.match(n)
        kind, idx = m.group(1), int(m.group(2))
        s = Seg(kind, idx, n, os.path.join(d, n))
        fm = by_name.get(n) or {}
        if n in present:
            s.info = probe(s.path)
            if s.info is None:
                s.note = "文件坏了 / 读不出视频（按缺段处理）"
                warn(f"{n} 读不出来，按缺段处理")
            else:
                s.present, s.dur = True, s.info["dur"]
        else:
            s.note = "meta 里有、文件没拉到（按缺段处理）"
            warn(f"{n} 不在目录里（没拉到？），按缺段处理")
        a, b = _num(fm.get("start_ns")), _num(fm.get("end_ns"))
        if meta_ok and a is not None:
            pos = (a - t0_ns) / 1e9
            if -5 <= pos <= 6 * 3600:
                s.pos = max(0.0, pos)
                if b is not None and b > a:
                    s.meta_dur = round((b - a) / 1e9, 3)
            else:
                warn(f"{n} 的 start_ns 离谱（离 t0 {pos:.0f} 秒），按顺序估算")
        if s.dur is None and s.meta_dur:
            s.dur = s.meta_dur
        if s.present and s.meta_dur and abs(s.meta_dur - s.dur) > 1.0:
            warn(f"{n}：meta 说 {s.meta_dur:.1f} 秒，文件实际 {s.dur:.1f} 秒（按文件实际长度摆，起点照 meta）")
        tracks[kind].append(s)
    for kind, segs in tracks.items():
        segs.sort(key=lambda s: s.idx)
        cur = 0.0
        for s in segs:               # 没有 meta 位置的：接在上一段后面
            if s.pos is None:
                s.pos = cur
                if s.dur is None:
                    s.dur = float(meta.get("seg_s") or 60) if s.present is False else 0.0
                if meta_ok:
                    s.note = (s.note + "；" if s.note else "") + "meta 没写起点，接在上一段后面"
            cur = max(cur, s.pos + (s.dur or 0))
    # 声音
    aud = {}
    for which, default_rate in (("mic", 16000), ("play", 24000)):
        p = os.path.join(d, f"{which}.wav")
        mi = meta.get(which) if isinstance(meta.get(which), dict) else {}
        if not os.path.isfile(p):
            if which == "mic":
                warn("没有 mic.wav（现场声），成片只有我听到的")
            else:
                warn("没有 play.wav（我听到的），成片只有现场声")
            continue
        info = wav_info(p)
        if info is None:
            warn(f"{which}.wav 读不了，跳过")
            continue
        pos, src = 0.0, "默认 0"
        st = _num(mi.get("start_ns"))
        if meta_ok and st is not None:
            pp = (st - t0_ns) / 1e9
            if -5 <= pp <= 6 * 3600:
                pos, src = pp, "meta"
            else:
                warn(f"{which}.start_ns 离谱（离 t0 {pp:.0f} 秒），先按 0 摆")
                src = "meta 离谱"
        elif meta_ok:
            src = "meta 缺 start_ns"
            warn(f"meta 里 {which} 没有 start_ns，先按 0 摆")
        lat = 0.0
        if which == "play":
            try:
                lat = float(mi.get("latency_ms_est") or 0) / 1000.0
            except (TypeError, ValueError):
                lat = 0.0
            lat = min(max(lat, 0.0), 2.0)
        if mi.get("rate") and info.get("rate") and int(mi["rate"]) != int(info["rate"]):
            warn(f"{which}.wav 采样率 {info['rate']} ≠ meta 的 {mi['rate']}（按文件实际的）")
        if mi.get("samples") and info.get("rate"):
            md = float(mi["samples"]) / float(info["rate"])
            if abs(md - info["dur"]) > 2:
                warn(f"{which}.wav 实际 {info['dur']:.1f} 秒，meta 说 {md:.1f} 秒")
        aud[which] = {"path": p, "pos": pos + lat, "pos_src": src, "latency_s": lat, "dur": info["dur"], "rate": info["rate"],
                      "gaps": mi.get("gaps") or []}
    t0_wall = None
    if _num(meta.get("t0_wall_ms")):
        t0_wall = int(meta["t0_wall_ms"]) / 1000.0
    else:
        m = re.match(r"(\d{8}_\d{6})", tid)
        if m:
            t0_wall = time.mktime(time.strptime(m.group(1), "%Y%m%d_%H%M%S"))
    ends = [s.end() for k in tracks for s in tracks[k] if s.present]
    ends += [a["pos"] + a["dur"] for a in aud.values()]
    D = max(ends) if ends else 0.0
    wide = [s.name for s in tracks["cam"] if s.present and s.info and s.info["w"] > s.info["h"]]
    if wide:
        warn(f"摄像头段是横的（{', '.join(wide[:3])}…），眼镜可能没转正；需要的话加 --rotate 90 / 270")
    for g in (aud.get("mic") or {}).get("gaps") or []:
        try:
            a, b = (int(g[0]) - (t0_ns or 0)) / 1e9, (int(g[1]) - (t0_ns or 0)) / 1e9
            warn(f"现场声空档 {a:.1f}～{b:.1f} 秒（大脑没开麦，眼镜补了静音）")
        except (TypeError, ValueError, IndexError):
            pass
    return {"id": tid, "dir": d, "meta": meta, "meta_ok": meta_ok, "t0_ns": t0_ns, "t0_wall": t0_wall, "cam": tracks["cam"],
            "hud": tracks["hud"], "aud": aud, "D": D, "stop_reason": meta.get("stop_reason"), "errors": meta.get("errors") or []}


def plan(segs, F, T, freeze_max):
    """一条视频轨在 [F, T] 里的拼法 → [piece]；piece = {"type": "seg", seg, inpoint, dur, hold} 或 {"type": "gap", dur}。
    hold = 末尾定格多久（吸收小空当 / 段比 meta 短）。"""
    pieces = []
    cur = F
    for s in sorted([s for s in segs if s.present], key=lambda s: (s.pos, s.idx)):
        a, b = max(s.pos, cur), min(s.end(), T)
        if b - a <= EPS:
            continue
        gap = a - cur
        if gap > EPS:
            if pieces and pieces[-1]["type"] == "seg" and gap <= freeze_max:
                pieces[-1]["hold"] += gap
            else:
                pieces.append({"type": "gap", "dur": gap, "at": cur})
        elif gap > 0 and pieces and pieces[-1]["type"] == "seg":
            pieces[-1]["hold"] += gap
        pieces.append({"type": "seg", "seg": s, "inpoint": a - s.pos, "dur": b - a, "hold": 0.0, "at": a})
        cur = b
    if T - cur > EPS:
        if pieces and pieces[-1]["type"] == "seg" and T - cur <= freeze_max:
            pieces[-1]["hold"] += T - cur
        else:
            pieces.append({"type": "gap", "dur": T - cur, "at": cur})
    return pieces


# ============================================================ 互相关对齐
def load_mono(path, rate=8000, start=0.0, dur=None):
    """→ numpy float32（rate 采样、单声道），用 ffmpeg 解，任何格式都行。"""
    cmd = [FFMPEG, "-v", "error", "-ss", ts(max(0.0, start))]
    if dur is not None:
        cmd += ["-t", ts(dur)]
    cmd += ["-i", path, "-ac", "1", "-ar", str(rate), "-f", "s16le", "-"]
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if p.returncode != 0:
        return np.zeros(0, dtype=np.float32)
    return np.frombuffer(p.stdout, dtype=np.int16).astype(np.float32) / 32768.0


def find_in(sig, ref, rate):
    """ref 在 sig 里的位置 → (起点秒, 归一化相关, 置信度=峰值 / 次峰)。先原波形，弱了再用包络（200 Hz）。"""
    if np is None or len(ref) < rate or len(sig) < len(ref):
        return None

    def ncc(x, y):
        n = len(x) + len(y)
        nfft = 1 << (n - 1).bit_length()
        c = np.fft.irfft(np.fft.rfft(x, nfft) * np.conj(np.fft.rfft(y, nfft)), nfft)[:len(x) - len(y) + 1]
        e = np.concatenate([[0.0], np.cumsum(x.astype(np.float64) ** 2)])
        win = e[len(y):] - e[:-len(y)]
        den = np.sqrt(np.maximum(win, 1e-12) * float(np.sum(y.astype(np.float64) ** 2)) + 1e-12)
        r = c / den
        k = int(np.argmax(r))
        guard = max(1, len(y) // 20)
        r2 = r.copy()
        r2[max(0, k - guard):k + guard] = -1
        second = float(np.max(r2)) if len(r2) > 2 * guard else 0.0
        return k, float(r[k]), float(r[k]) / max(second, 1e-3)

    x = sig - float(np.mean(sig))
    y = ref - float(np.mean(ref))
    k, r, conf = ncc(x, y)
    if r >= 0.25 and conf >= 1.3:
        return k / rate, r, conf, "wave"
    # 包络（压缩音频 / 有滤波时更稳）
    step = rate // 200

    def env(a):
        a = np.abs(a)
        m = len(a) // step
        return a[:m * step].reshape(m, step).mean(axis=1)
    ex, ey = env(x), env(y)
    if len(ey) < 100 or len(ex) < len(ey):
        return None
    ex, ey = ex - ex.mean(), ey - ey.mean()
    k2, r2, conf2 = ncc(ex, ey)
    if r2 >= 0.5 and conf2 >= 1.3:
        return k2 * step / rate, r2, conf2, "envelope"
    return {"weak": True, "r": round(max(r, r2), 3)}


def load_window(path, rate, lo, dur):
    """读 [lo, lo+dur) 秒；lo < 0 或超出文件结尾的部分补零（让搜索范围两头都能算）。"""
    pre = int(round(max(0.0, -lo) * rate))
    x = load_mono(path, rate, max(0.0, lo), max(0.0, dur - pre / rate))
    n = int(round(dur * rate))
    out = np.zeros(n, dtype=np.float32)
    k = min(len(x), n - pre)
    if k > 0:
        out[pre:pre + k] = x[:k]
    return out


def loudest(x, rate, win_s):
    """x 里最响的 win_s 秒 → 起点样本号。"""
    win = int(win_s * rate)
    if len(x) <= win:
        return 0
    hop = max(1, rate // 4)
    e = np.add.reduceat(x.astype(np.float64) ** 2, np.arange(0, len(x), hop))
    wl = max(1, win // hop)
    cs = np.concatenate([[0.0], np.cumsum(e)])
    k = int(np.argmax(cs[wl:] - cs[:-wl]))
    return min(k * hop, len(x) - win)


def align_play(take, search=2.0, rate=8000):
    """play.wav 的回声在 mic.wav 里在哪 → 「真正听到」的偏移。→ dict（measured_pos / delta / r / conf）或 None。"""
    aud = take["aud"]
    if np is None or "mic" not in aud or "play" not in aud:
        return None
    mic, play = aud["mic"], aud["play"]
    p = load_mono(play["path"], rate)
    if len(p) < rate * 2:
        return None
    win_s = min(30.0, max(1.0, len(p) / rate / 2))
    st = loudest(p, rate, win_s)
    ref = p[st:st + int(win_s * rate)]
    if float(np.sqrt(np.mean(ref ** 2))) < 1e-3:
        return {"skipped": "play.wav 几乎全是静音"}
    exp_in_mic = play["pos"] - mic["pos"] + st / rate                # meta（含估计延迟）认为这段在 mic.wav 的第几秒
    lo = exp_in_mic - search
    sig = load_window(mic["path"], rate, lo, win_s + 2 * search)
    hit = find_in(sig, ref, rate)
    if not isinstance(hit, tuple):
        return {"found": False, "r": (hit or {}).get("r"), "expected_in_mic": round(exp_in_mic, 3)}
    at, r, conf, how = hit
    delta = lo + at - exp_in_mic
    return {"found": True, "delta_s": round(delta, 3), "r": round(r, 3), "conf": round(conf, 2), "how": how,
            "measured_pos": round(play["pos"] + delta, 3), "meta_pos": round(play["pos"], 3)}


def brain_archives(take, logs_dir):
    """大脑存档里和这条录像时间重叠的眼镜麦克风音频（单击快反的 60 秒 WAV，文件名 q<时分秒><两位随机>）→ [(path, 估计结束墙钟)]。"""
    if take["t0_wall"] is None or not os.path.isdir(logs_dir):
        return []
    t0 = take["t0_wall"]
    t1 = t0 + take["D"]
    out = []
    days = {_dt.date.fromtimestamp(t0), _dt.date.fromtimestamp(t1)}
    for day in days:
        for p in sorted(glob.glob(os.path.join(logs_dir, day.isoformat(), "audio", "q*.wav"))):
            m = re.match(r"q(\d{2})(\d{2})(\d{2})\d*\.wav$", os.path.basename(p))
            if not m:
                continue
            end = time.mktime(day.timetuple()) + int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
            info = wav_info(p)
            if not info:
                continue
            if end > t0 + 5 and end - info["dur"] < t1 - 5:
                out.append((p, end, info["dur"]))
    return out


def align_mic_archive(take, logs_dir, search=20.0, rate=8000):
    """mic.wav ↔ 大脑存档互相关 → mic 的墙钟偏差。→ dict 或 None（没有存档）。"""
    if np is None or "mic" not in take["aud"]:
        return None
    arcs = brain_archives(take, logs_dir)
    if not arcs:
        return {"found": False, "skipped": "大脑存档里没有这段时间的麦克风音频（只有单击快反才存 60 秒）"}
    mic = take["aud"]["mic"]
    res = []
    for p, end, dur in arcs[:6]:
        ref = load_mono(p, rate)
        if len(ref) < rate * 5:
            continue
        exp = end - dur - (take["t0_wall"] + mic["pos"])          # 这段存档在 mic.wav 的第几秒（按墙钟估）
        lo = exp - search
        sig = load_window(mic["path"], rate, lo, len(ref) / rate + 2 * search)
        hit = find_in(sig, ref, rate)
        if isinstance(hit, tuple):
            at, r, conf, how = hit
            res.append({"archive": os.path.relpath(p, logs_dir), "skew_s": round(lo + at - exp, 3), "r": round(r, 3),
                        "conf": round(conf, 2), "how": how})
    if not res:
        return {"found": False, "skipped": f"{len(arcs)} 段存档都对不上（相关太弱）"}
    res.sort(key=lambda x: -x["r"])
    best = res[0]
    return {"found": True, "skew_s": best["skew_s"], "r": best["r"], "all": res,
            "note": "skew = mic 实际位置 − 按墙钟估的位置（含存档文件名只到秒、取音频的延迟，误差约 ±1～2 秒）"}


# ============================================================ 卡片图（PIL；没有就纯黑）
def card_png(path, w, h, lines, color=(150, 150, 150), size=None):
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return None
    im = Image.new("RGB", (w, h), (0, 0, 0))
    dr = ImageDraw.Draw(im)
    fs = size or max(16, w // 28)
    try:
        font = ImageFont.truetype(FONT, fs)
    except OSError:
        font = ImageFont.load_default()
    y = int(h * 0.74)                   # 放在下部：上中部留给 HUD
    for ln in lines:
        tw = dr.textlength(ln, font=font)
        dr.text(((w - tw) / 2, y), ln, fill=color, font=font)
        y += int(fs * 1.6)
    im.save(path)
    return path


def label_png(path, w, h, text, color=(90, 200, 120)):
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return None
    im = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    dr = ImageDraw.Draw(im)
    try:
        font = ImageFont.truetype(FONT, int(h * 0.62))
    except OSError:
        font = ImageFont.load_default()
    tw = dr.textlength(text, font=font)
    dr.text(((w - tw) / 2, h * 0.12), text, fill=color + (230,), font=font)
    im.save(path)
    return path


# ============================================================ ffmpeg 图
class Graph:
    def __init__(self):
        self.inputs = []      # 每个是参数列表
        self.chains = []

    def add_input(self, args):
        self.inputs.append(args)
        return len(self.inputs) - 1

    def add(self, s):
        self.chains.append(s)


def build_track(g, pieces, kind, W, H, fps, tmp, fmt, gap_note=True):
    """一条轨（cam / hud）→ 标签 [kind]（W×H、fps、fmt），长度 = 各段之和。"""
    labels = []
    for i, pc in enumerate(pieces):
        lab = f"{kind}p{i}"
        if pc["type"] == "seg":
            s = pc["seg"]
            k = g.add_input(["-threads", "2", "-ss", ts(pc["inpoint"]), "-t", ts(pc["dur"] + 0.5), "-i", s.path])
            out = pc["dur"] + pc["hold"]
            fit = (f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H}" if kind == "cam"
                   else f"scale={W}:{H}")
            g.add(f"[{k}:v]setpts=PTS-STARTPTS,fps={fps},{fit},setsar=1,format={fmt},"
                  f"tpad=stop_mode=clone:stop_duration={ts(pc['hold'] + 1.0)},trim=duration={ts(out)},setpts=PTS-STARTPTS[{lab}]")
        else:
            png = None
            if kind == "cam" and gap_note:
                png = card_png(os.path.join(tmp, f"gap{i}.png"), W, H,
                               ["（这段没录到）", f"{pc['dur']:.0f} 秒" if pc["dur"] >= 1 else f"{pc['dur']:.1f} 秒"])
            if png:
                k = g.add_input(["-loop", "1", "-framerate", str(fps), "-t", ts(pc["dur"] + 0.5), "-i", png])
                g.add(f"[{k}:v]fps={fps},scale={W}:{H},setsar=1,format={fmt},trim=duration={ts(pc['dur'])},"
                      f"setpts=PTS-STARTPTS[{lab}]")
            else:
                k = g.add_input(["-f", "lavfi", "-t", ts(pc["dur"] + 0.5), "-i", f"color=c=black:s={W}x{H}:r={fps}"])
                g.add(f"[{k}:v]setsar=1,format={fmt},trim=duration={ts(pc['dur'])},setpts=PTS-STARTPTS[{lab}]")
        labels.append(f"[{lab}]")
    if len(labels) == 1:
        g.add(f"{labels[0]}null[{kind}]")
    else:
        g.add(f"{''.join(labels)}concat=n={len(labels)}:v=1:a=0[{kind}]")
    return f"[{kind}]"


def hud_layer(g, src, name, w, h, glow, glow_sigma, mode, backing=0.0):
    """HUD → (带辉光的 gbrp 层（黑底）, 压暗遮罩 或 None)，宽 w 高 h。
    压暗遮罩 = 字周围一圈柔和的暗影（灰度：255 = 不变，越小越暗），乘到底图上，亮背景（白墙、菜单）上绿字也看得清；
    mode=key 时 HUD 层输出带 alpha 的 rgba（抠黑）。"""
    n_split = 3 if backing > 0 else 2
    outs = f"[{name}a][{name}b]" + (f"[{name}m]" if backing > 0 else "")
    g.add(f"{src}scale={w}:{h}:flags=lanczos,format=gbrp,split={n_split}{outs}")
    g.add(f"[{name}b]gblur=sigma={glow_sigma:.1f}[{name}g]")
    g.add(f"[{name}a][{name}g]blend=all_mode=screen:all_opacity={glow:.2f}[{name}]")
    mask = None
    if backing > 0:
        g.add(f"[{name}m]format=gray,gblur=sigma={max(3.0, w / 55):.1f},"
              f"lut=c0='255-min(255,val*5)*{min(backing, 0.95):.2f}'[{name}mk]")
        mask = f"[{name}mk]"
    if mode == "key":
        g.add(f"[{name}]format=rgba,colorkey=black:0.12:0.25[{name}k]")
        return f"[{name}k]", mask
    return f"[{name}]", mask


def put_hud(g, base, hud, name, W, H, x, y, opacity, mode, mask=None):
    """把 HUD 层贴到底图（gbrp）的 (x, y)：先乘压暗遮罩；screen = 黑当透明的加亮混合（像光打在镜片上）；key = 抠黑后叠加。"""
    if mask:
        g.add(f"{mask}pad={W}:{H}:{x}:{y}:color=white,format=gbrp[{name}mpad]")
        g.add(f"{base}[{name}mpad]blend=all_mode=multiply[{name}dk]")
        base = f"[{name}dk]"
    if mode == "key":
        g.add(f"{base}{hud}overlay=x={x}:y={y}:format=gbrp[{name}]")
    else:
        g.add(f"{hud}pad={W}:{H}:{x}:{y}:color=black[{name}pad]")
        g.add(f"{base}[{name}pad]blend=all_mode=screen:all_opacity={opacity:.2f}[{name}]")
    return f"[{name}]"


def panel_png(path, w, h, radius, fill_alpha=175, edge=(60, 255, 130, 80)):
    """横版侧边 HUD 的底板：圆角半透明黑 + 一圈淡绿边（像一块小屏）。"""
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return None
    im = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    dr = ImageDraw.Draw(im)
    dr.rounded_rectangle((1, 1, w - 2, h - 2), radius=radius, fill=(0, 0, 0, fill_alpha), outline=edge, width=2)
    im.save(path)
    return path


# ============================================================ 声音
def mix_audio(take, F, T, out_wav, a, report, tmp):
    """mic + play → 48k 立体声 WAV（[F, T]），两遍 loudnorm。"""
    W = T - F
    aud = take["aud"]
    ins, chains, labs = [], [], {}
    for which in ("mic", "play"):
        x = aud.get(which)
        if not x:
            continue
        seek = max(0.0, F - x["pos"])
        delay = max(0.0, x["pos"] - F)
        if seek >= x["dur"] or delay >= W:
            continue
        ins += ["-ss", ts(seek), "-i", x["path"]]
        k = len(ins) // 4 - 1
        gain = a.mic_gain if which == "mic" else a.play_gain
        chains.append(f"[{k}:a]aresample=48000,aformat=channel_layouts=mono,adelay={int(round(delay * 1000))}:all=1,"
                      f"volume={gain}dB,apad=whole_dur={ts(W)},atrim=0:{ts(W)},asetpts=PTS-STARTPTS[{which}]")
        labs[which] = f"[{which}]"
    if not labs:
        ins += ["-f", "lavfi", "-t", ts(W), "-i", "anullsrc=r=48000:cl=mono"]
        chains.append("[0:a]anull[mx]")
        report["audio"] = "没有声音文件：静音"
    elif len(labs) == 1:
        chains.append(f"{list(labs.values())[0]}anull[mx]")
    else:
        if a.duck:
            chains.append("[play]asplit[pmix][psc]")
            chains.append(f"[mic][psc]sidechaincompress=threshold={a.duck_threshold}:ratio={a.duck_ratio}:attack=15:release=400[micd]")
            chains.append("[micd][pmix]amix=inputs=2:normalize=0:duration=longest[mx]")
        else:
            chains.append("[mic][play]amix=inputs=2:normalize=0:duration=longest[mx]")
    pre = ";".join(chains)
    ln = f"loudnorm=I={a.lufs}:TP=-1.5:LRA=11"
    p = run([FFMPEG, "-hide_banner", "-nostats", *ins, "-filter_complex", pre + f";[mx]{ln}:print_format=json[o]",
             "-map", "[o]", "-f", "null", "-"])
    txt = p.stderr.decode("utf-8", "replace")
    meas = None
    m = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", txt, re.S)
    if m:
        try:
            meas = json.loads(m.group(0))
        except ValueError:
            meas = None
    if meas and all(k in meas for k in ("input_i", "input_tp", "input_lra", "input_thresh")) and \
            meas["input_i"] not in ("-inf", "inf") and float(meas["input_i"]) > -70:
        ln2 = (f"{ln}:measured_I={meas['input_i']}:measured_TP={meas['input_tp']}:measured_LRA={meas['input_lra']}:"
               f"measured_thresh={meas['input_thresh']}:offset={meas.get('target_offset', 0)}:linear=true")
        report["loudnorm"] = {"pass": 2, "input_i": meas["input_i"], "input_tp": meas["input_tp"]}
    else:
        ln2 = ln
        report["loudnorm"] = {"pass": 1, "note": "第一遍量不出（几乎静音？），按单遍动态归一"}
    run([FFMPEG, "-hide_banner", "-nostats", "-y", *ins, "-filter_complex",
         pre + f";[mx]{ln2},aresample=48000,aformat=channel_layouts=stereo[o]", "-map", "[o]", "-t", ts(W),
         "-c:a", "pcm_s16le", out_wav])
    return out_wav


# ============================================================ 主流程
def render(take_dir, a):
    t_start = time.monotonic()
    warns = []

    def warn(msg):
        warns.append(msg)
        print(f"  ⚠ {msg}")

    take = load_take(take_dir, warn)
    tid = take["id"]
    if take["D"] <= 0:
        raise SystemExit(f"{tid}：没有能用的视频 / 声音")
    if not any(s.present for s in take["cam"]):
        warn("没有能用的摄像头段：画面全是黑底卡片")
    F = max(0.0, a.start or 0.0)
    first_cam = min([s.pos for s in take["cam"] if s.present] or [0.0])
    if a.start is None and 0 < first_cam <= a.lead_max:
        F = first_cam                       # 相机开机比录音晚一两秒：成片从第一帧画面开始，不出开头的黑卡
        print(f"  摄像头比 t0 晚 {first_cam:.2f} 秒出第一帧：成片从这里开始（--from 0 可保留开头）")
    T = min(take["D"], a.end) if a.end else take["D"]
    if T - F < 0.5:
        raise SystemExit(f"时间范围太短：{F}～{T}（全长 {take['D']:.1f} 秒）")
    report = {"id": tid, "dir": take_dir, "duration_s": round(take["D"], 3), "from": F, "to": round(T, 3),
              "meta_ok": take["meta_ok"], "stop_reason": take["stop_reason"], "glass_errors": take["errors"], "align": {}}
    print(f"{tid}：全长 {take['D']:.1f} 秒，出 {F:.1f}～{T:.1f} 秒；摄像头 {sum(s.present for s in take['cam'])} 段，"
          f"HUD {sum(s.present for s in take['hud'])} 段，声音 {'+'.join(take['aud']) or '无'}")

    # ---- 对齐校对
    if a.align != "meta":
        mic_bad = "mic" in take["aud"] and take["aud"]["mic"]["pos_src"] != "meta"
        if mic_bad or a.align == "xcorr":
            r = align_mic_archive(take, a.logs)
            report["align"]["mic_archive"] = r
            if r and r.get("found") and (mic_bad or a.align == "xcorr"):
                take["aud"]["mic"]["pos"] += r["skew_s"]
                take["aud"]["mic"]["pos_src"] = "大脑存档互相关"
                print(f"  对齐：mic 按大脑存档挪 {r['skew_s']:+.2f} 秒（相关 {r['r']}）")
                if "play" in take["aud"] and take["aud"]["play"]["pos_src"] != "meta":
                    take["aud"]["play"]["pos"] += r["skew_s"]
            elif r and not r.get("found"):
                warn(f"mic 和大脑存档互相关：{r.get('skipped') or '对不上'}，跳过")
        r = align_play(take, a.xcorr_search)
        report["align"]["play_echo"] = r
        if r and r.get("found"):
            if r["conf"] >= 1.5 and abs(r["delta_s"]) <= a.xcorr_search - 0.05:
                take["aud"]["play"]["pos"] = r["measured_pos"]
                take["aud"]["play"]["pos_src"] = "回声互相关"
                print(f"  对齐：我听到的声音按回声互相关挪 {r['delta_s'] * 1000:+.0f} ms（相关 {r['r']}，{r['how']}）")
            else:
                print(f"  对齐：回声互相关不够确定（相关 {r['r']}，峰值比 {r['conf']}），照 meta")
        elif r is not None:
            print(f"  对齐：回声互相关没找到（{r.get('skipped') or '相关 ' + str(r.get('r'))}），照 meta")
        if np is None:
            warn("没有 numpy，跳过互相关校对（照 meta）")

    if a.av_offset:
        for x in take["aud"].values():
            x["pos"] += a.av_offset
        print(f"  手动：声音整体挪 {a.av_offset:+.3f} 秒（--av-offset）")
        report["av_offset"] = a.av_offset

    fps = a.fps or int(round(max([s.info["fps"] for s in take["cam"] if s.present and s.info] or [30]))) or 30
    fps = min(max(fps, 10), 60)
    cam0 = next((s.info for s in take["cam"] if s.present), None)
    cw, ch = (cam0["w"], cam0["h"]) if cam0 else (720, 1280)
    if a.rotate in (90, 270):
        cw, ch = ch, cw
    out_dir = os.path.join(take_dir, "out")
    os.makedirs(out_dir, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix=f"render_{tid}_")
    sfx = "_preview" if a.preview else ""
    rng = f"_{int(F)}-{int(T)}" if (a.start or a.end) else ""
    try:
        wav = mix_audio(take, F, T, os.path.join(out_dir, f"audio_mix{rng}{sfx}.wav"), a, report, tmp)
        cam_pieces = plan(take["cam"], F, T, a.freeze_max)
        hud_pieces = plan(take["hud"], F, T, a.freeze_max) if any(s.present for s in take["hud"]) and not a.no_hud else []
        gaps = [{"track": k, "at": round(p["at"], 2), "dur": round(p["dur"], 2)}
                for k, ps in (("cam", cam_pieces), ("hud", hud_pieces)) for p in ps if p["type"] == "gap"]
        holds = [{"track": k, "at": round(p["at"] + p["dur"], 2), "hold": round(p["hold"], 2)}
                 for k, ps in (("cam", cam_pieces), ("hud", hud_pieces)) for p in ps if p["type"] == "seg" and p["hold"] > 0.05]
        for gp in gaps:
            if gp["track"] == "cam":
                warn(f"摄像头 {gp['at']:.1f} 秒起 {gp['dur']:.1f} 秒没画面（出黑底卡片）")
        for hd in holds:
            if hd["track"] == "cam" and hd["hold"] > 0.2:
                print(f"  摄像头 {hd['at']:.1f} 秒处定格 {hd['hold']:.2f} 秒（段间小空当）")
        report["gaps"], report["holds"] = gaps, holds

        g = Graph()
        rot = {90: "transpose=1,", 270: "transpose=2,"}.get(a.rotate, "")
        cam = build_track(g, cam_pieces, "cam", cw, ch, fps, tmp, "yuv420p")
        if rot:
            g.add(f"{cam}{rot.rstrip(',')}[camr]")
            cam = "[camr]"
        hud = build_track(g, hud_pieces, "hud", 480, 380, fps, tmp, "yuv444p", gap_note=False) if hud_pieces else None
        aidx = g.add_input(["-i", wav])
        scale = 0.5 if a.preview else 1.0
        outs = []
        want = {"v": a.only in ("both", "v"), "h": a.only in ("both", "h")}
        nv = sum(want.values())
        if nv == 2:
            g.add(f"{cam}split[camv][camh]")
            cams = {"v": "[camv]", "h": "[camh]"}
            if hud:
                g.add(f"{hud}split=3[hudv][hudh1][hudh2]")
        else:
            cams = {"v": cam, "h": cam}
        huds = {"v": None, "h1": None, "h2": None}
        if hud:
            if nv == 2:
                huds = {"v": "[hudv]", "h1": "[hudh1]", "h2": "[hudh2]"}
            elif want["v"]:
                huds["v"] = hud
            else:
                g.add(f"{hud}split[hudh1][hudh2]")
                huds.update(h1="[hudh1]", h2="[hudh2]")
        vig = f",vignette=angle={a.vignette:.3f}" if a.vignette > 0 else ""
        if want["v"]:
            VW, VH = even(1080 * scale), even(1920 * scale)
            g.add(f"{cams['v']}scale={VW}:{VH}:force_original_aspect_ratio=increase,crop={VW}:{VH}{vig},format=gbrp[vbase]")
            base = "[vbase]"
            if huds["v"]:
                hw = even(VW * a.hud_w)
                hh = even(hw * 380 / 480)
                x = int(VW * a.hud_x - hw / 2)
                y = int(VH * a.hud_y)
                layer, mk = hud_layer(g, huds["v"], "vh", hw, hh, a.glow, max(2.0, hw / 60), a.hud_mode, a.backing)
                base = put_hud(g, base, layer, "vcomp", VW, VH, x, y, a.hud_opacity, a.hud_mode, mk)
                report["hud_v"] = {"x": x, "y": y, "w": hw, "h": hh}
            g.add(f"{base}format=yuv420p[vout]")
            outs.append(("v", "[vout]", os.path.join(out_dir, f"{tid}_v{rng}{sfx}.mp4"), VW, VH))
        if want["h"]:
            HW, HH = even(1920 * scale), even(1080 * scale)
            g.add(f"{cams['h']}split[hbgsrc][hcsrc]")
            g.add(f"[hbgsrc]scale={HW}:{HH}:force_original_aspect_ratio=increase,crop={HW}:{HH},"
                  f"boxblur={max(4, int(22 * scale))}:2,eq=brightness=-0.20:saturation=0.65,format=gbrp[hbg]")
            cwid = even(HH * cw / ch) if ch else even(HH * 9 / 16)
            g.add(f"[hcsrc]scale={cwid}:{HH}{vig},format=gbrp[hc]")
            center = "[hc]"
            if huds["h1"] and a.land_lens:
                hw = even(cwid * a.hud_w)
                hh = even(hw * 380 / 480)
                layer, mk = hud_layer(g, huds["h1"], "hl", hw, hh, a.glow, max(2.0, hw / 60), a.hud_mode, a.backing)
                center = put_hud(g, center, layer, "hcl", cwid, HH, int(cwid * a.hud_x - hw / 2), int(HH * a.hud_y),
                                 a.hud_opacity, a.hud_mode, mk)
            elif huds["h1"]:
                g.add(f"{huds['h1']}nullsink")
            cx = (HW - cwid) // 2
            g.add(f"[hbg]{center}overlay=x={cx}:y=0:format=gbrp[hb1]")
            base = "[hb1]"
            if huds["h2"]:
                side_w = HW - (cx + cwid)
                sw = even(min(side_w * 0.84, HH * 0.6 * 480 / 380) * a.side_scale)
                sh = even(sw * 380 / 480)
                sx = (cx + cwid + (side_w - sw) // 2) if a.side == "right" else (cx - sw) // 2
                sy = (HH - sh) // 2
                pad = even(max(8, sw * 0.04))
                pp = panel_png(os.path.join(tmp, "panel.png"), sw + 2 * pad, sh + 2 * pad, radius=int(pad * 1.5))
                if pp:
                    k = g.add_input(["-loop", "1", "-framerate", str(fps), "-t", ts(T - F + 0.5), "-i", pp])
                    g.add(f"[{k}:v]format=rgba[panel]")
                    g.add(f"{base}[panel]overlay=x={sx - pad}:y={sy - pad}:format=gbrp:shortest=1[hpanel]")
                    base = "[hpanel]"
                layer, _mk = hud_layer(g, huds["h2"], "hs", sw, sh, a.glow, max(2.0, sw / 60), a.hud_mode)
                base = put_hud(g, base, layer, "hside", HW, HH, sx, sy, 1.0, a.hud_mode)
                report["hud_h_side"] = {"x": sx, "y": sy, "w": sw, "h": sh}
                if a.labels:
                    lh = even(max(20, HH * 0.04))
                    lp = label_png(os.path.join(tmp, "label.png"), sw, lh, a.label_text)
                    if lp:
                        k = g.add_input(["-loop", "1", "-framerate", str(fps), "-t", ts(T - F + 0.5), "-i", lp])
                        g.add(f"[{k}:v]format=rgba[lab]")
                        g.add(f"{base}[lab]overlay=x={sx}:y={max(0, sy - pad - lh - int(HH * 0.015))}:format=gbrp:shortest=1[hlab]")
                        base = "[hlab]"
            g.add(f"{base}format=yuv420p[hout]")
            outs.append(("h", "[hout]", os.path.join(out_dir, f"{tid}_h{rng}{sfx}.mp4"), HW, HH))
        if not outs:
            raise SystemExit("--only 没选出任何版本")
        cmd = [FFMPEG, "-hide_banner", "-nostats", "-y"]
        for inp in g.inputs:
            cmd += inp
        fg = ";".join(g.chains)
        with open(os.path.join(tmp, "graph.txt"), "w") as fh:
            fh.write(fg)
        cmd += ["-filter_complex_script" if len(fg) > 20000 else "-filter_complex",
                os.path.join(tmp, "graph.txt") if len(fg) > 20000 else fg]
        preset = a.preset or ("ultrafast" if a.preview else "medium")
        crf = str(a.crf or (28 if a.preview else 18))
        for kind, lab, path, w, h in outs:
            cmd += ["-map", lab, "-map", f"{aidx}:a", "-c:v", "libx264", "-profile:v", "high", "-preset", preset, "-crf", crf,
                    "-pix_fmt", "yuv420p", "-r", str(fps), "-g", str(fps * 2), "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
                    "-ac", "2", "-movflags", "+faststart", "-t", ts(T - F), path]
        print(f"  合成中：{len(g.inputs)} 路输入 → {', '.join(os.path.basename(o[2]) for o in outs)}（{preset}, crf {crf}）…")
        t1 = time.monotonic()
        run(cmd)
        report["outputs"] = []
        for kind, lab, path, w, h in outs:
            info = probe(path) or {}
            report["outputs"].append({"kind": kind, "path": path, "w": info.get("w"), "h": info.get("h"),
                                      "dur": round(info.get("dur") or 0, 3), "audio": info.get("audio"),
                                      "mb": round(os.path.getsize(path) / 1e6, 1)})
            print(f"  → {path}  {info.get('w')}×{info.get('h')}  {info.get('dur', 0):.1f} 秒  {os.path.getsize(path) / 1e6:.1f} MB")
        report["encode_s"] = round(time.monotonic() - t1, 1)
        if a.shots:
            report["shots"] = []
            for kind, lab, path, w, h in outs:
                for j in range(a.shots):
                    t = (T - F) * (j + 0.5) / a.shots
                    sp = os.path.join(out_dir, f"shot_{kind}{rng}_{j:02d}{sfx}.png")
                    run([FFMPEG, "-v", "error", "-y", "-ss", ts(t), "-i", path, "-frames:v", "1", sp])
                    report["shots"].append(sp)
        if a.keep_tmp:
            report["tmp"] = tmp
    finally:
        if not a.keep_tmp:
            shutil.rmtree(tmp, ignore_errors=True)
    report["aud"] = {k: {kk: v[kk] for kk in ("pos", "pos_src", "latency_s", "dur", "rate")} for k, v in take["aud"].items()}
    report["timeline"] = [s.to_json() for k in ("cam", "hud") for s in take[k]]
    report["warnings"] = warns
    report["total_s"] = round(time.monotonic() - t_start, 1)
    with open(os.path.join(out_dir, f"render{rng}{sfx}.json"), "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=1, default=str)
    print(f"完成（{report['total_s']:.0f} 秒）。{len(warns)} 条提醒，详见 out/render{rng}{sfx}.json")
    return report


def resolve(arg, root, latest):
    if latest:
        ds = sorted(d for d in glob.glob(os.path.join(root, "*")) if os.path.isdir(d) and re.match(r"\d{8}_\d{6}", os.path.basename(d)))
        if not ds:
            raise SystemExit(f"{root} 下没有录像")
        return ds[-1]
    if not arg:
        raise SystemExit("给录像 id 或目录，或 --latest")
    if os.path.isdir(arg):
        return os.path.abspath(arg)
    d = os.path.join(root, arg)
    if os.path.isdir(d):
        return d
    raise SystemExit(f"找不到录像 {arg}（在 {root} 下）")


def parse(argv=None):
    ap = argparse.ArgumentParser(description="第一视角录像合成成片（竖版 + 横版）")
    ap.add_argument("take", nargs="?", help="录像 id（recordings/<id>）或目录")
    ap.add_argument("--latest", action="store_true", help="最新一条")
    ap.add_argument("--root", default=ROOT, help=f"录像根目录（默认 {ROOT}）")
    ap.add_argument("--preview", action="store_true", help="快速预览：半分辨率、ultrafast、crf 28")
    ap.add_argument("--from", dest="start", type=float, default=None, help="从第几秒开始（默认：摄像头第一帧）")
    ap.add_argument("--to", dest="end", type=float, default=0.0, help="到第几秒（0 = 到结尾）")
    ap.add_argument("--only", choices=("both", "v", "h"), default="both", help="v = 只出竖版，h = 只出横版")
    ap.add_argument("--hud-mode", choices=("screen", "key"), default="screen", help="screen = 加亮混合（像光打在镜片上）；key = 抠黑叠加")
    ap.add_argument("--hud-x", type=float, default=0.5, help="HUD 中心的横向位置（画面宽的比例）")
    ap.add_argument("--hud-y", type=float, default=0.16, help="HUD 上沿的纵向位置（画面高的比例）")
    ap.add_argument("--hud-w", type=float, default=0.78, help="HUD 宽占画面宽的比例")
    ap.add_argument("--hud-opacity", type=float, default=0.95, help="HUD 混合强度 0～1")
    ap.add_argument("--backing", type=float, default=0.7,
                    help="字周围的柔和暗影强度 0～1（亮背景上也看得清；0 = 纯加亮混合，最像真镜片但白墙前看不清）")
    ap.add_argument("--glow", type=float, default=0.55, help="绿字辉光强度 0～1（0 = 不要）")
    ap.add_argument("--vignette", type=float, default=0.45, help="四角压暗角度（弧度，0 = 不要）")
    ap.add_argument("--no-vignette", dest="vignette", action="store_const", const=0.0)
    ap.add_argument("--no-hud", action="store_true", help="不叠 HUD")
    ap.add_argument("--side", choices=("right", "left"), default="right", help="横版放大 HUD 放哪边")
    ap.add_argument("--side-scale", type=float, default=1.0, help="横版侧边 HUD 大小倍数")
    ap.add_argument("--no-land-lens", dest="land_lens", action="store_false", help="横版中间的摄像头画面不叠镜片 HUD（只放侧边）")
    ap.add_argument("--no-labels", dest="labels", action="store_false", help="横版侧边 HUD 上方不写字")
    ap.add_argument("--label-text", default="眼镜镜片上看到的")
    ap.add_argument("--rotate", type=int, default=0, choices=(0, 90, 270), help="摄像头段没转正时手动转")
    ap.add_argument("--lead-max", type=float, default=5.0, help="摄像头第一帧比 t0 晚 ≤ 这么多秒时，成片从第一帧开始")
    ap.add_argument("--freeze-max", type=float, default=2.0, help="段间空当 ≤ 这么多秒定格上一帧，更长出黑底卡片")
    ap.add_argument("--fps", type=int, default=0, help="成片帧率（默认跟摄像头）")
    ap.add_argument("--lufs", type=float, default=-16.0)
    ap.add_argument("--mic-gain", type=float, default=0.0, help="现场声增益 dB（混音前）")
    ap.add_argument("--play-gain", type=float, default=0.0, help="我听到的增益 dB（混音前）")
    ap.add_argument("--no-duck", dest="duck", action="store_false", help="Nova 说话时不压现场声")
    ap.add_argument("--duck-threshold", type=float, default=0.03)
    ap.add_argument("--duck-ratio", type=float, default=4.0)
    ap.add_argument("--align", choices=("auto", "meta", "xcorr"), default="auto",
                    help="auto = 照 meta + 回声互相关校对（meta 坏了再用大脑存档）；meta = 只照 meta；xcorr = 都用互相关")
    ap.add_argument("--av-offset", type=float, default=0.0,
                    help="声音整体相对画面挪多少秒（正 = 声音往后）；拍手对时发现嘴型不齐时手调")
    ap.add_argument("--xcorr-search", type=float, default=2.0, help="回声互相关搜索范围 ±秒")
    ap.add_argument("--logs", default=LOGS, help="大脑存档目录（brain/logs）")
    ap.add_argument("--preset", default="", help="x264 preset（默认 medium；预览 ultrafast）")
    ap.add_argument("--crf", type=int, default=0, help="x264 crf（默认 18；预览 28）")
    ap.add_argument("--shots", type=int, default=0, help="每个成片均匀截几张 PNG 到 out/（检查用）")
    ap.add_argument("--keep-tmp", action="store_true")
    return ap.parse_args(argv)


def main(argv=None):
    a = parse(argv)
    d = resolve(a.take, os.path.expanduser(a.root), a.latest)
    render(d, a)
    return 0


if __name__ == "__main__":
    sys.exit(main())
