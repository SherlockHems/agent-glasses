#!/usr/bin/env python3
"""运行中切背板包（core/pack.py）：走大脑的本机控制口（[pack] ctl_port，默认 8781，只绑 127.0.0.1）。

  python3 brain/tools/pack.py              # 看当前包、可选的包、当前 hud 状态
  python3 brain/tools/pack.py list         # 同上
  python3 brain/tools/pack.py eq           # 切到情商作弊器（终端皮肤 + 开机动画 + 说谎概率演示仪表）
  python3 brain/tools/pack.py plain        # 切回实战版（hud 全清、回 plain 皮肤，提示词 / 配置原样恢复）
  python3 brain/tools/pack.py hud '{"status":"REC"}'   # 手动推一份 hud（拍摄时改状态字；null 字段清掉）
  python3 brain/tools/pack.py --port 8782 eq           # 测试实例用别的控制口

大脑没起 / 控制口没开（ctl_port = 0）时：改 config.toml 的 [pack] name 再重启，或 run.py --pack eq。
"""
import argparse
import json
import sys
import urllib.error
import urllib.request

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def call(port, method, path, body=None):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else (b"" if method == "POST" else None)
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method,
                                 headers={"Content-Type": "application/json; charset=utf-8"})
    try:
        with _OPENER.open(req, timeout=5) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return json.loads(e.read().decode("utf-8") or "{}")


def main():
    ap = argparse.ArgumentParser(description="运行中切背板包")
    ap.add_argument("name", nargs="?", default="list", help="包名（plain / eq / …）、list，或 hud")
    ap.add_argument("hud", nargs="?", help="name=hud 时：要推的 hud JSON")
    ap.add_argument("--port", type=int, default=8781)
    a = ap.parse_args()
    try:
        if a.name == "list":
            o = call(a.port, "GET", "/pack")
        elif a.name == "hud":
            o = call(a.port, "POST", "/hud", {"hud": json.loads(a.hud) if a.hud else None})
        else:
            o = call(a.port, "POST", "/pack", {"name": a.name})
    except (urllib.error.URLError, OSError) as e:
        print(f"连不上大脑控制口 127.0.0.1:{a.port}（{e}）：大脑没起，或 [pack] ctl_port = 0", file=sys.stderr)
        return 2
    print(json.dumps(o, ensure_ascii=False, indent=1))
    return 0 if o.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
