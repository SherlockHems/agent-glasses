#!/usr/bin/env python3
"""运行中切大脑模式（core/modes.py）：走常驻三态大脑（run.py --resident）的本机控制口（[modes] ctl_port，默认 8783，只绑 127.0.0.1）。

  python3 brain/tools/mode.py                 # 看当前模式（= status）
  python3 brain/tools/mode.py status          # 当前模式、上次唤醒模式、背板包、麦克风、佩戴、最近 10 次切换、线程名
  python3 brain/tools/mode.py scene           # 切到场景（提词）
  python3 brain/tools/mode.py walk            # 切到漫游
  python3 brain/tools/mode.py standby         # 回待命（关麦）
  python3 brain/tools/mode.py wake            # 唤醒到 [modes] wake_mode（同待命时双击镜腿）
  python3 brain/tools/mode.py toggle          # 同双击镜腿：待命 → 唤醒，唤醒 → 待命
  python3 brain/tools/mode.py eq | plain      # 场景 + 换背板包（同口令「情商模式 / 正常模式」）
  python3 brain/tools/mode.py say "Nova，出去走走"   # 当成主人声道一句话过口令（调试口令解析，不经 whisper）
  python3 brain/tools/mode.py --port 18864 walk      # 测试实例用别的控制口

切换要等旧模式停干净、新模式起好才回（一般 1～8 秒）。大脑没起 / 控制口没开（ctl_port = 0）→ 报错退出。
"""
import argparse
import json
import sys
import urllib.error
import urllib.parse
import urllib.request

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
TARGETS = ("standby", "scene", "walk", "wake", "toggle", "eq", "plain")


def call(port, method, path, timeout=70):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=b"" if method == "POST" else None, method=method)
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return json.loads(e.read().decode("utf-8") or "{}")


def main():
    ap = argparse.ArgumentParser(description="运行中切大脑模式（常驻三态）")
    ap.add_argument("what", nargs="?", default="status", help="status | " + " | ".join(TARGETS) + " | say")
    ap.add_argument("text", nargs="?", help="what=say 时：一句主人声道的话")
    ap.add_argument("--port", type=int, default=8783)
    a = ap.parse_args()
    try:
        if a.what == "status":
            o = call(a.port, "GET", "/mode")
        elif a.what == "say":
            o = call(a.port, "POST", "/mode/text?" + urllib.parse.urlencode({"text": a.text or ""}))
        elif a.what in TARGETS:
            o = call(a.port, "POST", "/mode?" + urllib.parse.urlencode({"to": a.what}))
        else:
            ap.error(f"不认识 {a.what!r}")
            return 2
    except (urllib.error.URLError, OSError) as e:
        print(f"连不上大脑模式控制口 127.0.0.1:{a.port}（{e}）：大脑没用 --resident 起，或 [modes] ctl_port = 0", file=sys.stderr)
        return 2
    if a.what == "status":
        if o.get("threads"):
            o["threads"] = f"{len(o['threads'])} 个（{', '.join(sorted(set(o['threads'])))[:300]}）"
        print(f"现在：{o.get('label') or o.get('mode')}（背板包 {o.get('pack')}，麦克风 {'开' if o.get('mics_on') else '关'}，"
              f"双击唤醒到 {o.get('wake_target')}）")
        print(json.dumps(o, ensure_ascii=False, indent=1))
    else:
        # 切换：一行人话 + 原始回包（一行）
        label = {"standby": "待命", "scene": "场景", "walk": "漫游"}
        now = o.get("mode") or o.get("to")
        if a.what == "say":
            print(f"{'当口令收了' if o.get('consumed') else '不算口令（或同模式交给模式自己）'}：现在 {label.get(now, now)}"
                  f"{'（切换中）' if o.get('applying') else ''}")
        elif o.get("ok"):
            print(f"{'没变' if o.get('noop') else '切好了'}：现在 {label.get(now, now)}"
                  f"{' + ' + o['pack'] + ' 包' if o.get('pack') else ''}"
                  f"{'（' + str(o.get('ms')) + ' ms）' if o.get('ms') is not None else ''}")
        else:
            print(f"没切：{o.get('error') or o.get('reason') or o}")
        print(json.dumps(o, ensure_ascii=False))
    return 0 if o.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
