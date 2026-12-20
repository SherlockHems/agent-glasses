#!/usr/bin/env python3
"""从大脑侧发一页 NOVA 的最小例子：打开、更新、换页、清屏，一共就是往 /hud 推几条消息。

先起镜像页：python3 hud_mirror/server.py，浏览器打开 http://127.0.0.1:8799
再跑：      python3 hud_mirror/demo_nova.py               # 推到镜像页
            python3 hud_mirror/demo_nova.py --phone       # 推到真眼镜（地址读 brain/config.toml，也可以 --phone http://地址）
每页能发哪些字段、怎么加一页：docs/SKIN.md
"""
import argparse
import json
import os
import sys
import time
import urllib.request

send = None


def hud(**kw):
    send(kw or None)                # 没有字段 = {"hud": null}，清屏


def to_mirror(url):
    def f(obj):
        req = urllib.request.Request(url.rstrip("/") + "/hud", data=json.dumps({"hud": obj}, ensure_ascii=False).encode("utf-8"),
                                     headers={"Content-Type": "application/json"}, method="POST")
        try:
            urllib.request.urlopen(req, timeout=3).read()
        except OSError as e:
            sys.exit("推送失败（镜像页服务器起了吗？%s）：%s" % (url, e))
    return f


def to_phone(url):
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "brain"))
    from core.config import load_config
    from core.phone import Phone
    phone = Phone(url or load_config()["phone"]["url"])

    def f(obj):
        r = phone.hud(obj)
        print("眼镜回执：", "ok" if r.get("hud_ok") else r, "skin =", r.get("skin"))
    return f


def main():
    global send
    ap = argparse.ArgumentParser(description="发一页 NOVA 的最小例子")
    ap.add_argument("--url", default="http://127.0.0.1:8799", help="镜像页地址")
    ap.add_argument("--phone", nargs="?", const="", help="推到手机 App，不写地址就读 brain/config.toml")
    a = ap.parse_args()
    send = to_mirror(a.url) if a.phone is None else to_phone(a.phone)

    # 1. 打开一页：skin 选皮肤，page 选哪页，data 是这页的数据；没给的字段用默认值
    hud(skin="nova", page="nav", data={"turn": "left", "dist": 120, "road": "梧桐路", "speed": 18, "left_km": 2.4, "left_min": 8})
    time.sleep(3)
    # 2. 更新：只发变了的字段，数字会自己滑过去。时速 18 公里 = 每秒 5 米
    for d in range(110, 0, -10):
        hud(data={"dist": d, "left_km": round(2.4 - (120 - d) / 1000, 2)})
        time.sleep(2)
    # 3. 换页：发新的 page，旧页自己收走，线条飞到新页的位置上
    hud(page="recipe", data={"cur": 2, "todo": "油热下锅", "hint": "筷子插进去冒小泡", "timer": 45})
    for s in range(44, 36, -1):
        time.sleep(1)
        hud(data={"timer": s})
    # 4. 清屏：这一页收回成一个亮点，露出原来的界面
    hud()


if __name__ == "__main__":
    main()
