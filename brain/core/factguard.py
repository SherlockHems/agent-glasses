"""提词拦编造：模型替主人答私事时会编具体值（实测：「人均两百左右」「推荐招牌花胶鸡锅」「建议喊老王或李总」）。
提示词先让模型对不知道的私事写「X」由主人自己填，这里是代码兜底：

- 数字（阿拉伯 / 中文数字、价格、百分比、时间日期、星期、钟点）和人名称谓（王总、李经理、老王、小张）：
  最近对话 + 指挥单 + 主人档案（profile.md）里都没出现过的，就把它换成「X」（主人自己说真值）。
  模型帮主人算账得出的数（对话里两个数加减乘除、或按 12 个月 / 百分比 / 万换算得到，允许按显示精度取整）照常放行
- 对方问「哪 / 什么 + 名词」（你点的哪锅）时，答案里「…锅」前面那段对话里没出现过的具体名字（花胶鸡）也换成「X」
- 「X」本身放行；换完一行只剩不到 3 个字的，整行不要；全部行都不要了就上一条提示（「报个大概价位」「说个时间」…）
只改上镜的字，不改模型原文（decisions.jsonl 的 raw 照记，另记 guard 详情）。
"""
import re

_CN_DIG = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_UNIT = {"十": 10, "百": 100, "千": 1000}
_CN_BIG = {"万": 10000, "亿": 100000000}
_CN_CHARS = "零〇一二两三四五六七八九十百千万亿"

# 数字 token：阿拉伯数字（可带小数、千分位、万 / 千 / 亿 / k / w）或中文数字串（可带「点X」小数），后面可跟 % / 成 / 折
_NUM_RE = re.compile(r"(\d+(?:[.,]\d+)*)\s*([万千亿kKwW]?)\s*(%|％|成|折)?|([" + _CN_CHARS + r"]+(?:点[零〇一二三四五六七八九]+)?)(%|％|成|折)?")
_WEEK_RE = re.compile(r"(?:周|星期|礼拜)([一二三四五六日天末1-7])")
_REL_TIME = ("明天", "后天", "大后天", "明晚", "明早", "下周", "下礼拜", "下星期", "下个月", "下月", "月底", "年底", "月初", "年初")
# 「一起」「一下」「十分」「万一」这类不是数
_NOT_NUM_WORDS = ("十分", "万一", "万万", "千万别", "千万不", "一一", "三思", "一五一十", "七上八下", "乱七八糟", "五花八门", "七嘴八舌",
                  "百分百", "一干二净", "三心二意", "九牛一毛", "十全十美", "万事", "千方百计", "一模一样", "独一无二", "数一数二",
                  # 「八成 / 九成」当「多半」用（不然「组长八成是没审美」会被换成「组长X是没审美」）；
                  # 只收后面紧跟动词 / 否定的说法，「收入八成是广告」这种比例照旧查
                  *(a + b for a in ("八成", "九成") for b in ("会", "要", "又", "也", "得", "没", "不", "还", "想", "就", "在",
                                                         "是没", "是不", "是在", "是想", "是又", "是故意", "是嫉妒")),
                  "十有八九")
_UNIT_AFTER_SMALL = "块元岁号月倍成折%％万千百亿"
_CLASSIFIERS = "套个件台位家次份张条只辆间所门项款批箱瓶杯"
_MONEY = ("元", "块", "钱", "价", "费", "人均", "预算", "成本", "报价", "收入", "工资", "租")
_TIME = ("点", "号", "日", "月", "周", "星期", "礼拜", "天", "年", "前", "后", "时间", "小时", "分钟")
_PCT = ("%", "％", "成", "折", "比例", "率", "个点")
_PCT_SCALE = {"%": 0.01, "％": 0.01, "成": 0.1, "折": 0.1}

SURNAMES = ("王李张刘陈杨黄赵吴周徐孙马朱胡郭何高林罗郑梁谢宋唐许韩冯邓曹彭曾肖田董袁潘蒋蔡余杜叶程苏魏吕丁任沈姚卢姜崔钟谭陆汪"
            "范金石廖贾夏韦方白邹孟熊秦邱尹薛闫段雷侯史陶黎贺顾毛郝龚邵严覃戴莫孔汤")
_TITLES = ("总监", "经理", "主任", "老师", "律师", "医生", "教授", "博士", "部长", "处长", "科长", "局长", "书记", "主人",
           "总(?![结共计体是之额量数部算])", "董(?!事)", "姐", "哥", "叔", "姨")
_NAME_RE = re.compile(r"([老小])([" + SURNAMES + r"])(?![病法历库头子兔牛])|([" + SURNAMES + r"])(" + "|".join(_TITLES) + r")")
_STOP_HEAD = set("的是了点个种款吃喝去选叫要那这和或跟及与就也都还再先把被给在从向对为以只上下里中你我他她它们啊呀吧呢吗嘛哦嗯，,。！？、 ")
_STOP_WORDS = ("招牌", "推荐", "可以", "建议", "那个", "这个", "一个", "一份", "一锅", "具体")
_Q_HEAD_RE = re.compile(r"(?:哪|什么)(?:个|家|种|款|样|位|道|份|款)?([一-鿿]{1,2})")
_FUNC_AFTER_Q = set("让你我他她是的了呢吗啊呀吧都也要会能可时候样么些儿里边去来说做好事情")


def cn2num(s):
    """中文数字 → 数值（含口语尾数「一万六」= 16000、「三千五」= 3500、「两百五」= 250；「三点五」= 3.5）。解析不了 → None。"""
    if not s:
        return None
    if "点" in s:
        a, b = s.split("点", 1)
        ia = cn2num(a) if a else 0
        if ia is None or not b or any(ch not in _CN_DIG for ch in b):
            return None
        return float(f"{int(ia)}.{''.join(str(_CN_DIG[ch]) for ch in b)}")
    total, section, num, has, prev_dig, last_unit = 0, 0, 0, False, False, 1
    for ch in s:
        if ch in _CN_DIG:
            num = num * 10 + _CN_DIG[ch] if prev_dig else _CN_DIG[ch]
            has, prev_dig = True, True
        elif ch in _CN_UNIT:
            section += (num if has else 1) * _CN_UNIT[ch]
            num, has, prev_dig, last_unit = 0, False, False, _CN_UNIT[ch]
        elif ch in _CN_BIG:
            section += num if has else 0
            total += (section or 1) * _CN_BIG[ch]
            section, num, has, prev_dig, last_unit = 0, 0, False, False, _CN_BIG[ch]
        else:
            return None
    if has:
        if last_unit > 1 and len(s) >= 2 and s[-2] in "十百千万亿":
            section += num * last_unit // 10          # 一万六 / 三千五 / 两百五：尾数是下一位
        else:
            section += num
    return float(total + section)


def _num_tokens(text):
    """→ [(start, end, value, kind)]：kind = num / pct。只收「具体的数」，不收一起 / 一下 / 十分。"""
    out = []
    t = text or ""
    masked = t
    for w in _NOT_NUM_WORDS:           # 前面紧挨着数字的不算成语（「八万一套」的「万一」）
        masked = re.sub(r"(?<![零〇一二两三四五六七八九十百千万亿\d])" + re.escape(w), "＿" * len(w), masked)
    for m in re.finditer(r"([零〇一二两三四五六七八九十百千\d.]+)分之([零〇一二两三四五六七八九十百千\d.]+)", masked):   # 三分之二
        dn, nu = cn2num(m.group(1)), cn2num(m.group(2))
        if dn and nu is not None:
            v = round(nu / dn, 6)
            out.append((m.start(), m.end(), v * 100 if m.group(1) in ("百", "一百", "100") else v, "pct", v))
            masked = masked[:m.start()] + "＿" * (m.end() - m.start()) + masked[m.end():]
    for m in re.finditer(r"([一二两三四五六七八九\d])成([一二三四五六七八九半\d])(?![\d十百千万亿])", masked):   # 「一成五」= 15%
        a = _CN_DIG.get(m.group(1), None) if not m.group(1).isdigit() else int(m.group(1))
        b = 5 if m.group(2) == "半" else (_CN_DIG.get(m.group(2)) if not m.group(2).isdigit() else int(m.group(2)))
        v = round(a + b / 10, 6)                     # 和「两成」一样：v = 几成（1.5），base = 小数（0.15）
        out.append((m.start(), m.end(), v, "pct", round(v / 10, 6)))
        masked = masked[:m.start()] + "＿" * (m.end() - m.start()) + masked[m.end():]
    for m in re.finditer(r"(\d+)块(\d)(?![\d万千])", masked):       # 「88块2」= 88.2
        v = float(f"{m.group(1)}.{m.group(2)}")
        out.append((m.start(), m.end(), v, "num", v))
        masked = masked[:m.start()] + "＿" * (m.end() - m.start()) + masked[m.end():]
    for m in _NUM_RE.finditer(masked):
        if m.group(1):
            raw = m.group(1).replace(",", "")
            try:
                v = float(raw)
            except ValueError:
                continue
            mult = {"万": 1e4, "w": 1e4, "W": 1e4, "千": 1e3, "k": 1e3, "K": 1e3, "亿": 1e8}.get(m.group(2) or "", 1)
            suf = m.group(3)
            base = v / 100 if suf == "折" and v >= 10 else v * _PCT_SCALE.get(suf or "", 1)     # 95折 = 0.95
            out.append((m.start(), m.end(), v * mult, "pct" if suf else "num", base))
            continue
        s = m.group(4)
        if s in ("点",) or not s:
            continue
        v = cn2num(s)
        if v is None:
            continue
        nxt = masked[m.end():m.end() + 1]
        if len(s) == 1 and s in "一二两" and not m.group(5) and nxt not in _UNIT_AFTER_SMALL:
            continue                                # 一起 / 一下 / 两个人：太常见，不算具体数
        if len(s) == 1 and s in "万千百亿十":
            continue                                # 单独的「万」「百」多是成语里的
        base = v * _PCT_SCALE.get(m.group(5) or "", 1)
        if (m.group(5) or "") == "折" and v >= 10:
            base = v / 100                          # 九五折 = 0.95（九折 = 0.9）
        if len(s) >= 3 and s[-1] in _CN_DIG and s[-2] in "十百千万亿" and nxt and nxt in _CLASSIFIERS:
            v2 = cn2num(s[:-1])                     # 「八万一套」= 八万 / 一套，不是 81000
            if v2 is not None:
                out.append((m.start(), m.end() - 1, v2, "num", v2))
                continue
        out.append((m.start(), m.end(), v, "pct" if m.group(5) else "num", base))
    return out


def _time_tokens(text):
    out = []
    for m in _WEEK_RE.finditer(text or ""):
        d = m.group(1)
        out.append((m.start(), m.end(), "W" + {"日": "7", "天": "7", "末": "末"}.get(d, str(_CN_DIG.get(d, d)))))
    for w in _REL_TIME:
        for m in re.finditer(re.escape(w), text or ""):
            out.append((m.start(), m.end(), "R" + w))
    return out


def _name_tokens(text):
    out = []
    for m in _NAME_RE.finditer(text or ""):
        if m.group(2):
            out.append((m.start(1), m.end(2), m.group(2), m.group(0)[-2:]))
        else:
            out.append((m.start(3), m.end(4), m.group(3), m.group(3) + m.group(4)))
    return out


class Known:
    """最近对话 + 指挥单 + 档案里出现过的数 / 时间 / 人名。"""

    def __init__(self, text, max_nums=40):
        self.text = text or ""
        vals = []
        for _a, _b, v, kind, base in _num_tokens(self.text):
            vals += [v, base]
        self.vals = list(dict.fromkeys(round(x, 6) for x in vals))[:max_nums]
        self.times = {k for _a, _b, k in _time_tokens(self.text)}
        self.surnames = {s for _a, _b, s, _tok in _name_tokens(self.text)}
        self.derived = None

    _CONSTS = (12, 100, 10, 1000, 10000, 2, 3, 4, 5, 1e8)

    def _derive(self, extra=()):
        """算账得出的数（只在提词那行带算账字眼时才认，见 CALC_CUES）：
        一步 = 两个数加减乘除、比值换百分比、乘除常数（12 个月、百、千、万…）；对话里的数不多（≤ 12 个）时再加一步
        （「八万 + 每年两成」「涨了多少 ÷ 12 个月」这种）。extra = 同一行里别的数（「三年总投入」的 3）。"""
        if not extra and self.derived is not None:
            return self.derived
        vs = list(dict.fromkeys(list(self.vals) + [round(x, 6) for x in extra]))
        d = set(vs)
        for i, a in enumerate(vs):
            for c in self._CONSTS:
                d.update((a * c, a / c))
            for b in vs[i:]:
                d.update((a + b, abs(a - b), a * b))
                if a and b:
                    d.update((a / b, b / a, abs(a - b) / a * 100, abs(a - b) / b * 100, a / b * 100, b / a * 100))
        if len(vs) <= 12:                       # 第二步只和对话里的数再加减乘（不再乘常数，免得什么数都凑得出来）
            d1 = list(d)
            for x in d1:
                for y in vs:
                    d.update((x + y, abs(x - y), x * y))
                d.update((x / 12, x * 12, x / 100, x * 100))     # 再按月 / 年、百分比换算一次（「每月多交 88 块 2」）
        out = {round(x, 6) for x in d if x}
        if not extra:
            self.derived = out
        return out

    @staticmethod
    def _match(y, pool):
        if round(y, 6) in pool or any(abs(x - y) <= 1e-6 * max(1.0, abs(y)) for x in pool if abs(x - y) < 1e-3 * max(1.0, abs(y))):
            return True
        if 0 < y < 10 and y != int(y):                 # 小数按显示位数取整：0.83（八三折）≈ 500 / 600
            dec = len(f"{y:.6f}".rstrip("0").split(".")[1])
            if any(round(x, dec) == round(y, dec) for x in pool if abs(x - y) < 0.05):
                return True
        if y == int(y) and y >= 10:
            p = 10 ** (len(str(int(y))) - len(str(int(y)).rstrip("0")))      # 显示精度：120000 → 10^4
            if p > 1:
                for x in pool:
                    if 0 < x and abs(x - y) / y < 0.2 and (int(x // p) * p == y or round(x / p) * p == y):
                        return True                  # 「超十二万」= 12.8 万按显示精度取整
        return False

    def number_ok(self, v, base, calc=False, extra=()):
        """v 是提词里的数（base = 百分数 / 几成换成小数）。没有算账字眼：只认对话里原样出现过的数（含按显示精度取整）；
        有算账字眼（calc）：再认一两步算出来的数。数字多的对话里两步运算几乎什么三位数都凑得出来
        （「人均 150」= 百分之十五 × 1000），所以不带算账字眼的一律只认原数。"""
        if v in (0, 1) or base in (0, 1):
            return True
        pool = set(self.vals)
        if any(self._match(y, pool) for y in {v, base}):
            return True
        if calc:
            der = self._derive(extra)
            return any(self._match(y, der) for y in {v, base})
        return False


CALC_CUES = ("总", "共", "合计", "累计", "加上", "减去", "扣", "差", "多交", "少交", "多出", "多了", "少了", "比", "每", "平均",
             "年化", "算下来", "折合", "相当于", "翻", "倍", "超", "将近", "余", "剩", "占", "净", "涨", "降", "掉", "补", "省",
             "贵了", "便宜了", "高出", "低于", "高于", "等于", "=", "＝", "÷", "×", "合下来", "只有", "其余", "分之", "率", "折", "打下来", "算上", "含", "乘", "除", "加", "减", "多花", "少花",
             "多付", "少付", "贵", "便宜")


def _kind_of(line, a, b):
    near = line[max(0, a - 2):b + 2]
    if any(w in near for w in _PCT):
        return "pct"
    if any(w in line[max(0, a - 2):b + 2] for w in _MONEY) or line[b:b + 1] in ("元", "块", "万", "千"):
        return "money"                       # 只看数字附近（「服务费能分三期吗」的三不是钱）
    if line[b:b + 2].startswith(("点", "号", "日", "月", "年", "天", "小时", "分钟", "周")) or line[max(0, a - 2):a] in ("周", "星期", "礼拜"):
        return "time"
    return "count"


HINTS = {"money": "报个大概价位", "time": "说个时间", "pct": "说个大概比例", "count": "说个大概数", "name": "说具体是谁",
         "pick": "说具体是哪个"}


def question_head(heard):
    """对方问「哪 / 什么 + 名词」时的名词（你点的哪锅 → 锅；先喊哪个朋友 → 朋友）；不是这类问法 → None。"""
    for m in _Q_HEAD_RE.finditer(heard or ""):
        h = m.group(1)
        if h[0] in _FUNC_AFTER_Q:
            continue
        if len(h) == 2 and h[1] in _FUNC_AFTER_Q:
            h = h[:1]
        return h
    return None


def _pick_spans(line, head, known):
    """答案里「<具体名字>+head」（花胶鸡锅）中对话没出现过的名字段 → [(start, end)]。"""
    spans = []
    for m in re.finditer(re.escape(head), line):
        j = m.start()
        i = j
        while i > 0 and line[i - 1] not in _STOP_HEAD and j - i < 6 and "一" <= line[i - 1] <= "鿿":
            if any(line[max(0, i - len(w)):i] == w for w in _STOP_WORDS):
                break
            i -= 1
        name = line[i:j]
        if len(name) >= 2 and name not in known.text and (name + head) not in known.text and not re.search(r"[X哪啥]|什么", name):
            spans.append((i, j))
    return spans


_TAIL_RE = re.compile(r"[零〇一二两三四五六七八九十百千万亿\d.,，、%％点成折块元号月日年周星期礼拜老小" + SURNAMES + r"]{1,6}$")


def settled_prefix(text):
    """流式半成品：去掉结尾可能还没出全的数字 / 时间 / 称呼（「人均1」「硬件八」「找老」），下一段到了再一起判。"""
    m = _TAIL_RE.search(text or "")
    return text[:m.start()] if m else text


_VAGUE = ("一两", "两三", "二三", "三四", "三五", "四五", "五六", "六七", "七八", "八九")
_TIME_BEFORE = ("上午", "下午", "晚上", "早上", "凌晨", "中午", "傍晚", "今天", "明天", "后天", "今晚", "明早", "周", "星期", "礼拜")
_TIME_AFTER = ("号", "日", "月", "年", "点钟", "点半", "点前", "点之前", "点后", "点以后", "小时", "分钟", "天", "周", "个月", "岁", "年级")


def _free_number(ln, a, b, v, kind):
    """不当事实查的数：序数（第三步）、不涉钱 / 时间的小个数（说三点、分三期）、不涉钱的约数（两三个）。
    拿模型真实输出检查后加的：这些都是说话结构，不是编的事实，不该换成 X。"""
    if kind == "money":
        return False
    tok = ln[a:b]
    if ln[max(0, a - 1):a] == "第":
        return True
    if ln[max(0, a - 1):a] in ("初", "高", "大") and v <= 6:
        return False                                  # 初三、高二：年级是事实
    after, before = ln[b:b + 3], ln[max(0, a - 3):a]
    timeish = any(after.startswith(w) for w in _TIME_AFTER) or any(before.endswith(w) for w in _TIME_BEFORE)
    if tok in _VAGUE and not any(after.startswith(w) for w in ("块", "元", "万", "千", "百")):
        return True                                   # 「再等两三年」「两三个」：约数，不是编的事实
    if kind == "pct" or timeish:
        return False
    return v == int(v) and 2 <= v <= 5


def guard_lines(lines, known, heard=""):
    """→ (新的行, 详情 list)。详情每条 {kind, token, line}。"""
    if isinstance(known, str):
        known = Known(known)
    head = question_head(heard)
    out, notes, hint_kinds = [], [], []
    for ln in lines:
        spans = []
        toks = _num_tokens(ln)
        bare = ln
        for a, b, _sur, _tok in _name_tokens(ln):          # 「李总」的「总」不算算账字眼
            bare = bare[:a] + "＿" * (b - a) + bare[b:]
        calc = any(w in bare for w in CALC_CUES)
        for a, b, v, kind, base in toks:
            k = "pct" if kind == "pct" else _kind_of(ln, a, b)
            if _free_number(ln, a, b, v, k):
                continue
            extra = [t[2] for t in toks if t[0] != a] if calc else ()
            if not known.number_ok(v, base, calc=calc, extra=extra):
                spans.append((a, b, k))
        for a, b, k in _time_tokens(ln):
            if k not in known.times:
                spans.append((a, b, "time"))
        for a, b, sur, tok in _name_tokens(ln):
            if a > 0 and ln[a - 1] == ln[a]:                 # 「谢谢老师」不是「谢老师」
                continue
            if sur not in known.surnames and tok not in known.text:
                spans.append((a, b, "name"))
        if head:
            for a, b in _pick_spans(ln, head, known):
                spans.append((a, b, "pick"))
        if not spans:
            out.append(ln)
            continue
        spans.sort()
        merged = []
        for a, b, k in spans:
            if merged and a < merged[-1][1]:
                merged[-1] = (merged[-1][0], max(b, merged[-1][1]), merged[-1][2])
            else:
                merged.append((a, b, k))
        new, pos = "", 0
        for a, b, k in merged:
            new += ln[pos:a] + "X"
            pos = b
            notes.append({"kind": k, "token": ln[a:b], "line": ln})
            hint_kinds.append(k)
        new += ln[pos:]
        new = re.sub(r"X(?:[、和或及跟与/／]X)+", "X", new)
        content = re.sub(r"[X\s，,。.!！?？、~～…：:；;/／()]", "", new)
        if len(content) >= 3:
            out.append(new)
        else:
            notes.append({"kind": "drop_line", "token": "", "line": ln})
    if lines and not out and hint_kinds:
        k = next((x for x in ("name", "pick", "money", "time", "pct") if x in hint_kinds), "count")
        out = [HINTS[k]]
    return out, notes
