#!/usr/bin/env python3
"""自定义页面命令行。怎么写一页看 docs/CUSTOM_HUD.md。

  python3 tools/page.py list                                   # 有哪些页面、皮肤
  python3 tools/page.py shot clock -o out/clock.png            # 画一帧（黑底单绿），看长相
  python3 tools/page.py export clock --seconds 6 -o out/clock  # 透明底 PNG 序列；-o 以 .mov / .webm 结尾 = 透明底视频（要 ffmpeg）
  python3 tools/page.py push clock                             # 推到真眼镜（手机 App 要连着），Ctrl-C 撤下
实时预览：python3 hud_mirror/server.py，浏览器打开 http://127.0.0.1:8799/page.html?page=clock
"""
import argparse
import os
import shutil
import subprocess
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "brain"))
from core import page as P  # noqa: E402


def export(a):
    r = P.Runner(a.page, a.skin, a.data)
    n, fps = max(1, round(a.seconds * a.fps)), a.fps
    video = os.path.splitext(a.out)[1].lower() if a.out.lower().endswith((".mov", ".webm")) else ""
    if not video:
        os.makedirs(a.out, exist_ok=True)
        for i in range(n):
            P.rgba(r.render(a.start + i / fps)).save(os.path.join(a.out, f"{i:05d}.png"))
        print(f"{a.out}/ 写了 {n} 张透明底 PNG（{P.W}×{P.H}，{fps:g} 帧/秒）")
        return
    if not shutil.which("ffmpeg"):
        sys.exit("导出视频要 ffmpeg（macOS：brew install ffmpeg）；或者去掉扩展名导出 PNG 序列")
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    codec = ["-c:v", "prores_ks", "-profile:v", "4444", "-pix_fmt", "yuva444p10le"] if video == ".mov" else \
        ["-c:v", "libvpx-vp9", "-pix_fmt", "yuva420p", "-b:v", "2M"]
    p = subprocess.Popen(["ffmpeg", "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgba", "-s", f"{P.W}x{P.H}",
                          "-r", str(fps), "-i", "-", *codec, a.out], stdin=subprocess.PIPE)
    for i in range(n):
        p.stdin.write(P.rgba(r.render(a.start + i / fps)).tobytes())
    p.stdin.close()
    if p.wait():
        sys.exit("ffmpeg 出错")
    print(f"{a.out} 写好了：{n} 帧透明底视频")


def push(a):
    import threading
    from core.config import load_config
    from core.phone import Phone, Unsupported
    cfg = load_config()
    phone = Phone(a.phone or cfg["phone"]["url"])
    r = P.Runner(a.page, a.skin, a.data)
    ps = P.Pusher(phone, r)

    def keys():
        """镜腿短按 → page.on_tap（常驻大脑在跑时它也会收到同一下，互不影响）。"""
        since, first = 0, True
        while not ps.stop_ev.wait(0.3):
            try:
                o = phone.events(since)
            except Exception:  # noqa: BLE001
                continue
            for e in o.get("events") or []:
                since = max(since, int(e.get("seq") or 0))
                if first:
                    continue                             # 开始推之前按过的不算
                if e.get("type") == "glass_key" and "FOCUS(80) UP" in str(e.get("msg")):
                    r.tap()
            first = False
    if a.keys:
        threading.Thread(target=keys, daemon=True).start()
    print(f"推「{r.page.title or a.page}」到镜片，Ctrl-C 撤下", flush=True)
    try:
        s = ps.run(a.seconds)
    except KeyboardInterrupt:
        s = ps.stats()
    except Unsupported:
        sys.exit("手机 App 不认识 /page：装本仓库编出来的 GlassPhone 0.8.0 以上")
    print(f"上镜 {s['sent']} 块、失败 {s['failed']}、共 {s['kb']} KB，每块中位 {s['ms_p50']} ms、最慢 {s['ms_max']} ms")
    sys.exit(0 if s["sent"] else 1)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="列出页面和皮肤")
    for name, h in (("shot", "画一帧"), ("export", "导出透明底 PNG 序列或视频"), ("push", "推到眼镜")):
        s = sub.add_parser(name, help=h)
        s.add_argument("page")
        s.add_argument("--skin", help="换皮肤；none = 不要外壳")
        s.add_argument("--data", help="给页面的 JSON 文件")
        if name == "shot":
            s.add_argument("--at", type=float, default=3.0, help="画上屏后第几秒的样子")
            s.add_argument("--alpha", action="store_true", help="透明底")
            s.add_argument("-o", "--out", default="out/page.png")
        if name == "export":
            s.add_argument("--seconds", type=float, default=5)
            s.add_argument("--start", type=float, default=0)
            s.add_argument("--fps", type=float, default=30)
            s.add_argument("-o", "--out", default="out/page")
        if name == "push":
            s.add_argument("--phone", help="手机地址，默认读 brain/config.toml")
            s.add_argument("--seconds", type=float)
            s.add_argument("--no-keys", dest="keys", action="store_false", help="不听镜腿按键")
    a = ap.parse_args()
    try:
        if a.cmd == "list":
            print("页面：", "、".join(P.list_pages()), "\n皮肤：", "、".join(P.list_skins()), sep="")
        elif a.cmd == "shot":
            im = P.Runner(a.page, a.skin, a.data).render(a.at)
            os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
            (P.rgba if a.alpha else P.green)(im).save(a.out)
            print(f"{a.out}（{P.W}×{P.H}），发到眼镜约 {len(P.png4(im)) / 1024:.1f} KB")
        else:
            {"export": export, "push": push}[a.cmd](a)
    except RuntimeError as e:
        sys.exit(str(e))


if __name__ == "__main__":
    main()
