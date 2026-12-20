"""口令拼音模糊匹配：whisper 常把短口令听成同音 / 近音错字（「结束场景」→「结束差景」、「开始会议模式」→
「开始会映螺式」），按字面认不出来。这里把字转成不带声调的拼音，按音节比相似度。

- 字 → 拼音：brain/assets/pinyin_gbk.txt（tools/make_pinyin_table.py 用 macOS 自带转换生成，GBK 全部汉字含繁体，不装 pypinyin）
- 音节拆成声母 + 韵母，按常见口音 / 近音合并：zh=z、ch=c、sh=s、n=l；ang=an、eng=en、ing=in、uo=o
- 两个音节的距离：拼音一样 0；合并后一样 0.2；声母或韵母有一样一样 0.5；都不一样 1
- 口令在一句话里找最像的一段（允许多字 / 少字，各算 1）：相似度 = 1 - 距离 / 口令音节数
  例：结束差景 0.88、开始会映螺式 0.83、开始会议为是 0.83、结束差点 0.62、你还有什么其他想问呢 vs 结束场景 0.25
"""
import os
import re

from .util import BRAIN_DIR

TABLE = os.path.join(BRAIN_DIR, "assets", "pinyin_gbk.txt")
_PY = None
_INITIALS = ("zh", "ch", "sh", "b", "p", "m", "f", "d", "t", "n", "l", "g", "k", "h", "j", "q", "x", "r", "z", "c", "s",
             "y", "w")
_INIT_FUZZ = {"zh": "z", "ch": "c", "sh": "s", "n": "l"}
_FINAL_FUZZ = {"ang": "an", "eng": "en", "ing": "in", "uo": "o", "iang": "ian", "uang": "uan"}
_HAN = re.compile(r"[㐀-鿿]")


def _table():
    global _PY
    if _PY is None:
        d = {}
        try:
            with open(TABLE, encoding="utf-8") as f:
                for ln in f:
                    if ln.startswith("#") or " " not in ln:
                        continue
                    py, chars = ln.rstrip("\n").split(" ", 1)
                    for ch in chars:
                        d.setdefault(ch, py)
        except OSError:
            pass
        _PY = d
    return _PY


def available():
    return bool(_table())


def syllables(text):
    """→ 汉字的拼音列表（非汉字跳过；表里没有的汉字原样当一个「音节」）。"""
    t = _table()
    return [t.get(ch, ch) for ch in text or "" if _HAN.match(ch)]


def _split(py):
    for ini in _INITIALS:
        if py.startswith(ini) and len(py) > len(ini):
            return ini, py[len(ini):]
    return "", py


def _norm(py):
    i, f = _split(py)
    return _INIT_FUZZ.get(i, i), _FINAL_FUZZ.get(f, f)


def syl_dist(a, b):
    if a == b:
        return 0.0
    (ia, fa), (ib, fb) = _norm(a), _norm(b)
    if ia == ib and fa == fb:
        return 0.2
    if ia == ib or fa == fb:
        return 0.5
    return 1.0


def find(phrase, text):
    """口令 phrase 在 text 里最像的一段 → (相似度 0～1, 起点字序号, 终点字序号)，按汉字音节算（标点、字母不算）。"""
    p, t = syllables(phrase), syllables(text)
    k = len(p)
    if not k or not t:
        return 0.0, 0, 0
    # 近似子串匹配：起点免费（D[0][j] = 0），记下每格对应的起点
    prev = [(0.0, j) for j in range(len(t) + 1)]
    for i in range(1, k + 1):
        cur = [(float(i), 0)]
        for j in range(1, len(t) + 1):
            sub = (prev[j - 1][0] + syl_dist(p[i - 1], t[j - 1]), prev[j - 1][1])
            dele = (prev[j][0] + 1.0, prev[j][1])
            ins = (cur[j - 1][0] + 1.0, cur[j - 1][1])
            cur.append(min(sub, dele, ins, key=lambda x: x[0]))
        prev = cur
    best_j = min(range(len(t) + 1), key=lambda j: prev[j][0])
    d, start = prev[best_j]
    return max(0.0, 1.0 - d / k), start, best_j


def similar(phrase, text):
    return find(phrase, text)[0]


def han_len(text):
    return len(_HAN.findall(text or ""))
