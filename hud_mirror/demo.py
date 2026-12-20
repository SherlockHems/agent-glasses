#!/usr/bin/env python3
"""镜像页演示：不接大脑，按时间轴往 HUD 镜像页推一段「情商作弊器」一轮完整对话 + 一段 walk 漫游。

先起服务器：python3 hud_mirror/server.py
再跑演示：  python3 hud_mirror/demo.py [--url http://127.0.0.1:8799] [--speed 1.0] [--part all|eq|walk] [--loop]
文案全部原创；说谎概率是演示值（DEMO）。
"""
import argparse
import json
import random
import sys
import time
import urllib.error
import urllib.request

URL = "http://127.0.0.1:8799"
SPEED = 1.0
SEQ = 0
TOK = 1200


def post(path, body):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(URL + path, data=data, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=3) as r:
            return json.loads(r.read().decode("utf-8"))
    except (urllib.error.URLError, OSError) as e:
        sys.exit("推送失败（镜像页服务器起了吗？%s）：%s" % (URL, e))


def wait(sec):
    time.sleep(max(0.0, sec / SPEED))


def hud(**kw):
    return post("/hud", {"hud": kw})


def roll(lines, cur=0, done=-1, note=None, tag="read", deep=None, max_lines=4):
    global SEQ
    SEQ += 1
    r = {"seq": SEQ, "lines": list(lines), "cur": cur, "done": done, "max_lines": max_lines, "size_sp": 24,
         "note": list(note or []), "note_tag": tag}
    if deep:
        r["deep"] = deep
    return post("/text", {"roll": r})


def tele(model="fast", llm=True):
    global TOK
    TOK += random.randint(180, 420)
    t = {"asr_ms": random.randint(320, 480), "model": model, "tok": TOK}
    if llm:
        t["llm_ms"] = random.randint(300, 900) if model.startswith("ds") else random.randint(900, 1500)
    hud(tele=t)


def stream_lines(lines, note, tag="read", step=0.32):
    """答案线逐行冒出（对方说完、模型流式出字）。"""
    for i in range(1, len(lines) + 1):
        roll(lines[:i], note=note, tag=tag)
        wait(step)


def read_along(lines, note, deep=None, cps=5.5, events=None):
    """模拟主人跟读：done 逐字前进，读完一行 cur+1。events = {(行号, 字数): 回调}。"""
    events = dict(events or {})
    dp = None
    for cur, ln in enumerate(lines):
        n = len(ln)
        for done in range(0, n + 1):
            key = (cur, done)
            if key in events:
                out = events.pop(key)()
                if isinstance(out, str):
                    dp = out
            roll(lines, cur=cur, done=done, note=note, tag="next", deep=dp or deep)
            wait(1.0 / cps)
    return dp or deep


# ---------------------------------------------------------------- 情商作弊器
def part_eq():
    post("/text", {"roll": None})
    post("/hud", {"hud": None})
    wait(0.6)
    hud(skin="term", mode="EQ 作弊器", status="BOOT", boot=True, tele={"model": "fast"})
    wait(1.8)
    hud(status="LIVE", gauge={"label": "说谎概率", "pct": 8, "demo": True}, tags=["气氛 · 轻松"])
    tele()
    wait(1.2)

    # ---- 第 1 轮：她问「你平时周末都干嘛呀？不会又宅在家打游戏吧」
    roll([], note=["像要问：周末怎么过", "策略：先听完，别抢话"], tag="read")
    wait(1.4)
    roll([], note=["像要问：你是不是个无聊的人", "策略：别自证，先自嘲再反问"], tag="read")
    hud(gauge={"label": "说谎概率", "pct": 18, "demo": True}, tags=["在试探", "别急着解释"])
    tele()
    wait(1.6)
    hud(status="THINK")
    wait(0.4)
    a1 = ["被你说中一半，确实宅，", "但我宅得很有计划——", "周六研究怎么做顿好吃的，", "周日研究约谁来吃。", "你呢，做饭派还是吃饭派？"]
    stream_lines(a1, note=["策略：别自证，先自嘲再反问"])
    hud(status="LIVE")
    tele()
    wait(0.8)
    nxt = ["下一步：把话题引到「一起吃饭」", "备：她说不会做饭 → 那正好，我负责"]

    def deep1():
        hud(gauge={"label": "说谎概率", "pct": 12, "demo": True}, tags=["她笑了", "可以推进"])
        tele()
        return "她笑了两次：防备在下降，可以推进"

    d = read_along(a1, nxt, events={(2, 4): deep1})
    wait(0.6)
    roll([], note=["预判：她会说「我才不信你会做饭」", "备答首句：不信？那你得亲自来验货"], tag="guess", deep=d)
    wait(2.6)

    # ---- 第 2 轮：她说「哈哈我才不信你会做饭呢，你是不是在吹牛」
    roll([], note=["像要问：你是不是在吹牛", "策略：预判命中，直接上备答"], tag="read", deep=d)
    hud(gauge={"label": "说谎概率", "pct": 64, "demo": True}, tags=["口是心非", "接住，别较真"])
    tele()
    wait(1.8)
    a2 = ["不信？那你得亲自来验货，", "番茄牛腩，炖两个小时那种，", "这周六有空吗，", "来尝尝，难吃算我的。"]
    stream_lines(a2, note=["策略：预判命中，直接上备答"], step=0.18)
    tele()
    wait(0.6)
    nxt2 = ["下一步：定时间，别留找借口的空", "备：她说忙 → 那下周六，我等你"]

    def deep2():
        hud(gauge={"label": "说谎概率", "pct": 73, "demo": True}, tags=["嘴硬心软", "趁热约"])
        tele()
        return "她嘴上说不信，语气在笑：其实想来"

    d2 = read_along(a2, nxt2, deep="预判命中：直接给邀约，别再铺垫", events={(2, 2): deep2})
    wait(0.8)
    hud(gauge={"label": "说谎概率", "pct": 35, "demo": True}, tags=["有兴趣", "等她开价"])
    roll([], note=["预判：她会答应，但要讨价还价", "备：「那你带饮料，我负责主菜」"], tag="guess", deep=d2)
    tele()
    wait(3.5)


# ---------------------------------------------------------------- walk 漫游（os 皮肤 v3 · Nova）
def part_walk():
    """漫游陪伴（os 皮肤 v3，research/hud_design.md 第 7 章）：
    左上 模式 · Nova · 电量，右上 日期时间；字幕从屏幕中间流式往上滚；状态圆圈在说话那一行最前面；
    左下 眼睛 = 在看、耳朵 = 在听。
    剧情：Nova 看见面包店（眼睛亮）→ 慢脑想（DEEP，过 4 秒出秒数）→ 多句流式说 → 主人说话（耳朵亮、LISTEN）
    → 快脑想（THINK）→ 回话 → 再问一句时短暂卡住（STALL · 网络慢）→ 恢复回话 → 低电量提醒 → 暂停。"""
    post("/text", {"roll": None})
    hud(skin="os", mode="漫游", name="Nova", bat=82, status="IDLE", boot=True, sense={"eye": False, "ear": False},
        gauge=None, tags=None, caption=None, see=None, radar=None, stall=None, tele={"model": "gem-flash"})
    wait(2.0)
    pts = [[-0.6, 0.5], [0.3, 0.8], [0.7, 0.9]]

    def radar(spk=None):
        out = []
        for i, p in enumerate(pts):
            p[0] = max(-1.0, min(1.0, p[0] + random.uniform(-0.06, 0.06)))
            p[1] = max(0.1, min(1.0, p[1] + random.uniform(-0.05, 0.03)))
            d = {"x": round(p[0], 2), "d": round(p[1], 2)}
            if spk == i:
                d["spk"] = True
            out.append(d)
        return out

    def stroll(sec, spk=None):
        for _ in range(int(sec)):
            hud(radar=radar(spk))
            wait(1.0)

    def speak(lines, cps=4.5, after=2.5):
        """Nova 出声说一段：每说完一句推一次「到目前为止的全部行」（契约 0.5.2，最多 6 行），眼镜只显示最后 3 行。"""
        hud(status="VOICE", stall=None)
        for i in range(1, len(lines) + 1):
            hud(caption=lines[:i])
            wait(max(0.9, len(lines[i - 1]) / cps))
        hud(status="IDLE")
        wait(after)

    def wearer_says(sec):
        """主人说话：耳朵亮、圆圈在听。"""
        hud(status="LISTEN", sense={"ear": True}, radar=radar())
        wait(sec)
        hud(sense={"ear": False})

    # ① Nova 看见东西：眼睛亮，慢脑看图（DEEP），想过 4 秒圆圈旁出秒数
    hud(status="LISTEN", radar=radar())
    stroll(2)
    hud(sense={"eye": True}, see="面包店 · 排队 4 人", status="DEEP")
    tele("gem-pro")
    wait(2.5)
    hud(sense={"eye": False})
    stroll(3)
    # ② 多句流式说
    speak(["哎，左边那家面包店，", "门口排了四个人，", "香味都飘到这边了。", "我赌一个可颂，", "刚出炉的那种，", "不好吃算我的。"])
    # ③ 主人说话 → 快脑想 → 回话
    wearer_says(2.5)
    hud(status="THINK")
    tele("gem-flash")
    wait(1.2)
    speak(["行，那我帮你盯着队伍，", "前面那位大叔买得有点多，", "你最好祈祷他别全包圆。"])
    # ④ 再问一句：快脑想着想着卡住（STALL · 网络慢），几秒后恢复
    wearer_says(2.0)
    hud(status="THINK")
    wait(3.0)
    hud(status="STALL", stall="网络慢，重试中")
    wait(3.5)
    hud(status="THINK", stall=None)
    tele("gem-flash")
    wait(0.8)
    speak(["抱歉，刚才网卡了一下。", "结论是：排。", "人生苦短，可颂要趁热。"])
    # ⑤ 低电量提醒 → 暂停
    hud(bat=19)
    wait(1.0)
    speak(["顺便提醒，我只剩 19% 电了，", "回家路上别让我加班。"], after=1.5)
    hud(status="PAUSE", radar=[])
    wait(4)
    hud(status="IDLE", caption=None, see=None)
    wait(1)


def main():
    global URL, SPEED
    ap = argparse.ArgumentParser(description="HUD 镜像页演示")
    ap.add_argument("--url", default=URL)
    ap.add_argument("--speed", type=float, default=1.0, help="时间轴倍速，2 = 两倍快")
    ap.add_argument("--part", choices=["all", "eq", "walk"], default="all")
    ap.add_argument("--loop", action="store_true")
    a = ap.parse_args()
    URL, SPEED = a.url.rstrip("/"), max(0.1, a.speed)
    random.seed(7)
    while True:
        if a.part in ("all", "eq"):
            part_eq()
        if a.part in ("all", "walk"):
            part_walk()
        if not a.loop:
            break
    print("演示结束（共推 roll seq %d 条）" % SEQ)


if __name__ == "__main__":
    main()
