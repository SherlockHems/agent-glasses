"""测试用声音：现场合成，仓库里不放任何真人录音。

- room_noise()：低通白噪，约 -52 dBFS（一间安静屋子的底噪）
- speech(kind)：macOS 自带的 say 合成人声，缓存在 fixtures/_gen/；没有 say 的系统上抛 unittest.SkipTest
"""
import array
import math
import os
import random
import sys
import unittest
import wave

HERE = os.path.dirname(os.path.abspath(__file__))
GEN = os.path.join(HERE, "fixtures", "_gen")
RATE = 16000
SPEECH = {"assistant": "好的，我帮你查了一下，明天上午多云，下午可能有小雨，出门记得带一把伞。",
          "owner": "今天测试眼镜，现在是晚上七点半。",
          "stall": "和牛小肠四十七块五一斤，是冷冻的，两斤一包。"}


def _scale(a, db):
    rms = math.sqrt(sum(x * x for x in a) / max(1, len(a))) or 1e-9
    g = 32768 * 10 ** (db / 20) / rms
    return array.array("h", (max(-32768, min(32767, int(x * g))) for x in a))


def room_noise(seconds=6.0, dbfs=-52.0, seed=7):
    rnd, y, out = random.Random(seed), 0.0, []
    for _ in range(int(seconds * RATE)):
        y += 0.25 * (rnd.uniform(-1, 1) - y)
        out.append(y)
    return _scale(out, dbfs).tobytes()


def speech(kind="assistant", dbfs=-30.0):
    """前后各垫 1 秒底噪、整段叠底噪的一句人声 → PCM16 / 16k / 单声道 bytes。"""
    if sys.platform != "darwin":
        raise unittest.SkipTest("合成测试人声要用 macOS 的 say")
    path = os.path.join(GEN, f"speech_{kind}.wav")
    if not os.path.exists(path):
        from make_dialog import say_pcm
        voice = say_pcm(SPEECH[kind], "Tingting")
        a = _scale(voice, dbfs)
        bed = array.array("h", room_noise(len(a) / RATE + 2.5))
        for i, x in enumerate(a):
            bed[RATE + i] = max(-32768, min(32767, bed[RATE + i] + x))
        os.makedirs(GEN, exist_ok=True)
        with wave.open(path, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(RATE)
            w.writeframes(bed.tobytes())
    with wave.open(path, "rb") as w:
        return w.readframes(w.getnframes())


def demo_track(rounds=4):
    """mock_phone.py 的默认全场声道 → (pcm, 主人说话的秒数段)。摊主、助手、主人各说一句为一轮（约 28 秒），重复几轮，
    任取 60 秒都听得到「对方」和「我」。没有 say 的系统上只剩底噪。"""
    quiet = room_noise(1.5)            # 停顿别太长：整段 60 秒一次转写时，长静音会让 whisper 的时间戳漂掉
    pcm, ranges = bytearray(quiet), []
    try:
        parts = {k: speech(k) for k in ("stall", "assistant", "owner")}
    except unittest.SkipTest:
        return bytes(quiet * 80), []
    for _ in range(rounds):
        for k in ("stall", "assistant", "owner"):
            t0 = len(pcm) / (2 * RATE)
            pcm += parts[k]
            if k == "owner":
                ranges.append((t0 + 0.8, len(pcm) / (2 * RATE) - 0.8))
            pcm += quiet
    return bytes(pcm), ranges


def wav_file(name, pcm):
    """把 PCM 存成 fixtures/_gen/<name>.wav，给要文件路径的 mock 用。"""
    os.makedirs(GEN, exist_ok=True)
    path = os.path.join(GEN, name + ".wav")
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm)
    return path
