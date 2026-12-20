#!/usr/bin/env python3
"""生成场景模式 mock 端到端用的两路对话音频（Mac 自带 say 离线合成，不联网）。

  python3 brain/tests/make_dialog.py            # 生成到 brain/tests/fixtures/_gen/（已有就跳过）
  python3 brain/tests/make_dialog.py --force

每段对话出三个文件：<名>_ear.wav（全场声道：两个人的声音都有，电平压到眼镜 MIC 那么低，加 -74 dBFS 底噪）、
<名>_owner.wav（主人声道：只有「我」的句子，约 -25 dBFS，其余 -95 dBFS 底噪，仿 CXR-L 骨传导门控）、<名>.json（时间轴）。
「对方」用 Tingting，「我」用 Eddy（都是 zh_CN 声音）。内容是虚构的通用商务对话，不是任何真实场景。
"""
import argparse
import array
import json
import math
import os
import random
import subprocess
import sys
import tempfile
import wave

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "fixtures", "_gen")
RATE = 16000
VOICE = {"对方": "Tingting", "我": "Eddy (中文（中国大陆）)"}

DIALOGS = {
    # A：通用场景——对方提问、对方连续说 30 多秒、主人说指令词
    "dialog_a": [
        (None, "", 1.5),
        ("对方", "你好，好久不见，最近项目进展怎么样？", 0.6),
        ("我", "还行，我们刚把第一版做完。", 0.8),
        ("对方", "我跟你说一下我们这边的情况。", 0.35),
        ("对方", "今年我们一共签了十二个客户，其中八个是续约的。", 0.35),
        ("对方", "客单价比去年涨了百分之十五左右。", 0.35),
        ("对方", "不过回款周期变长了，平均要九十天。", 0.35),
        ("对方", "明年我们打算把团队从二十人扩到三十五人。", 0.35),
        ("对方", "主要是销售和交付各加一半。", 0.35),
        ("对方", "预算方面大概还需要再融一千五百万。", 0.35),
        ("对方", "我们已经在跟两家机构接触了。", 0.35),
        ("对方", "其中一家给的估值是两个亿，另一家还在做尽调。", 0.35),
        ("对方", "如果顺利的话，三月份之前就能把钱落地。", 0.6),
        ("对方", "你觉得这个估值合理吗？", 1.2),
        ("我", "帮我看看这个估值对不对。", 2.5),
        ("我", "我回头再仔细看看。", 4.0),
    ],
    # K（KTV 跟读）：对方一句长问题（说话中渐进转写 → 读局 + 预写开头），之后全是静音——主人的跟读和对方的
    # 下一句由测试用 /_mock/speak 实时叠进去
    "dialog_k": [
        (None, "", 1.5),
        ("对方", "我们在考虑换供应商，想问一下你们这边交付周期一般多久？", 1.0),
    ],
    # L（延迟矩阵）：12 个对方问句，每句后停 2.5 秒
    "dialog_lat": [(None, "", 1.5)] + [("对方", q, 2.5) for q in (
        "你们这个方案大概多少钱？", "交付周期一般要多久呢？", "售后是怎么安排的？", "你觉得我们先做哪一块比较好？",
        "这个价格还能再谈吗？", "你们团队现在有多少人？", "上线以后谁来负责运维？", "合同一般签几年？",
        "数据安全这块你们怎么保证？", "如果出了问题多久能响应？", "你们之前做过类似的项目吗？", "下周三之前能给个报价吗？")],
    # B：主人口头切会议模式，对方提问，最后主人口头结束场景
    "dialog_b": [
        (None, "", 1.0),
        ("我", "开始会议模式。", 1.5),
        ("对方", "那我们先过一下上周的进度，接口联调已经完成了，下周开始压测。", 0.6),
        ("对方", "压测环境什么时候能准备好？", 0.8),
        ("我", "周三之前可以。", 3.0),
        ("我", "结束场景。", 4.0),
    ],
}


def say_pcm(text, voice):
    fd, path = tempfile.mkstemp(suffix=".wav")
    os.close(fd)
    try:
        subprocess.run(["/usr/bin/say", "-v", voice, "-o", path, "--file-format=WAVE", "--data-format=LEI16@16000", text],
                       check=True, capture_output=True, timeout=30)
        with wave.open(path, "rb") as w:
            assert w.getframerate() == RATE and w.getnchannels() == 1 and w.getsampwidth() == 2
            a = array.array("h")
            a.frombytes(w.readframes(w.getnframes()))
            return a
    finally:
        os.remove(path)


def rms_db(a):
    if not a:
        return -120.0
    return 20 * math.log10(max(1e-9, math.sqrt(sum(x * x for x in a) / len(a)) / 32768))


def scale_to(a, target_db):
    g = 10 ** ((target_db - rms_db(a)) / 20)
    return [max(-32768, min(32767, int(x * g))) for x in a]


def noise(n, db, rnd):
    amp = 32768 * 10 ** (db / 20) * math.sqrt(3)       # 均匀分布 RMS = amp/√3
    return [int(rnd.uniform(-amp, amp)) for _ in range(n)]


def write(path, samples):
    a = array.array("h", samples)
    if sys.byteorder == "big":
        a.byteswap()
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(a.tobytes())


def build(name, script, force=False):
    os.makedirs(OUT, exist_ok=True)
    paths = {k: os.path.join(OUT, f"{name}{k}") for k in ("_ear.wav", "_owner.wav", ".json")}
    if not force and all(os.path.exists(p) for p in paths.values()):
        return paths
    rnd = random.Random(name)
    ear, owner, timeline = [], [], []
    for who, text, gap in script:
        if who:
            pcm = say_pcm(text, VOICE[who])
            t0 = len(ear) / RATE
            # 眼镜 MIC 电平：主人本人离麦近约 -38 dBFS，对方约 -44 dBFS（真机人声 -60～-44）
            e = scale_to(pcm, -38.0 if who == "我" else -44.0)
            o = scale_to(pcm, -25.0) if who == "我" else [0] * len(pcm)
            ear += e
            owner += o
            timeline.append({"who": who, "text": text, "start": round(t0, 2), "end": round(len(ear) / RATE, 2)})
        n = int(gap * RATE)
        ear += [0] * n
        owner += [0] * n
    ear = [max(-32768, min(32767, x + y)) for x, y in zip(ear, noise(len(ear), -74.0, rnd))]
    owner = [max(-32768, min(32767, x + y)) for x, y in zip(owner, noise(len(owner), -95.0, rnd))]
    write(paths["_ear.wav"], ear)
    write(paths["_owner.wav"], owner)
    with open(paths[".json"], "w", encoding="utf-8") as f:
        json.dump({"seconds": round(len(ear) / RATE, 2), "lines": timeline}, f, ensure_ascii=False, indent=1)
    print(f"{name}: {len(ear) / RATE:.1f} 秒，{len(timeline)} 句 → {OUT}")
    return paths


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()
    for name, script in DIALOGS.items():
        build(name, script, a.force)


if __name__ == "__main__":
    main()
