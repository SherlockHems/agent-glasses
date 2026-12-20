#!/usr/bin/env python3
"""公开前的泄密扫描，可重复跑。只报「哪个文件第几行命中了哪一类」，绝不打印命中的值。

查三样东西：工作区文件、git 全部历史（每个 blob、提交说明、作者）、图片里的 EXIF 定位。
  1. 钥匙库：把 --keys 指的 KEY=VALUE 文件里的每个值逐个拿来比对（默认 ~/.config/ 下每个目录里的 keys.env，没有就跳过）
  2. 私人词表：--private 指的文件，一行一个词（姓名、主机名、序列号、音色 ID、地址……），默认 ~/.config/agent-glasses/private_words.txt。
     词表本身就是隐私，只放在仓库外面
  3. 通用规则：常见钥匙格式、私钥块、公网和 Tailscale IP、*.ts.net、邮箱、手机号、家目录用户名、经纬度

用法：python3 tools/scan_secrets.py [--keys FILE …] [--private FILE] [--no-history]
退出码：0 = 零命中，1 = 有命中
"""
import argparse
import glob
import ipaddress
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKIP_DIRS = {".git", "build", ".gradle", "__pycache__", "node_modules", "dist", "logs", "state", "_gen", ".kotlin"}
RULES = [
    ("钥匙格式", r"\b(?:sk-[A-Za-z0-9_-]{16,}|AIza[0-9A-Za-z_-]{30,}|gh[pousr]_[A-Za-z0-9]{30,}|github_pat_\w{30,}|AKIA[0-9A-Z]{16}|"
                 r"xox[abpr]-[A-Za-z0-9-]{10,}|hf_[A-Za-z0-9]{30,}|tskey-[A-Za-z0-9-]{10,}|ya29\.[\w-]{20,})"),
    ("JWT", r"\beyJ[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{15,}\."),
    ("私钥块", r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    ("写死的口令", r"(?i)\b(?:api_?key|secret|token|passwd|password)\b[\"']?\s*[:=]\s*[\"'][A-Za-z0-9_\-+/]{20,}[\"']"),
    ("Tailscale 域名", r"\b[a-z0-9-]+\.ts\.net\b"),
    ("邮箱", r"\b[A-Za-z0-9._%+-]+@(?!example\.|anthropic\.com)[A-Za-z0-9-]+\.(?:com|net|org|cn|io|me|dev)\b"),
    ("手机号", r"(?<![\d.])1[3-9]\d{9}(?![\d.])"),
    ("家目录用户名", r"/(?:Users|home)/(?!you\b|user\b|<)[A-Za-z][\w.-]+"),
    ("音色复刻 ID", r"\bS_[A-Za-z0-9]{8,}\b"),
    ("经纬度", r"(?<![\d.])(?:1[0-3]\d|[7-9]\d)\.\d{4,}\s*,\s*[1-5]?\d\.\d{4,}"),
]
RULES = [(n, re.compile(r)) for n, r in RULES]
IP = re.compile(r"(?<![\d.\w])(\d{1,3}(?:\.\d{1,3}){3})(?![\d.]*\w)")
# 文档示例里允许出现的地址：回环、任意、广播、RFC 5737 文档段、Tailscale 示例 100.64.0.x、Wi-Fi 直连固定网关
IP_OK = [ipaddress.ip_network(x) for x in ("127.0.0.0/8", "0.0.0.0/32", "255.0.0.0/8", "192.0.2.0/24", "198.51.100.0/24",
                                           "203.0.113.0/24", "100.64.0.0/24", "192.168.49.0/24", "192.168.1.0/24")]


def load_values(path):
    out = []
    if path and os.path.exists(path):
        for line in open(path, encoding="utf-8", errors="replace"):
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            v = v.strip().strip("\"'")
            if len(v) >= 8 and not re.fullmatch(r"https?://(?:127\.0\.0\.1|localhost)[:\d/]*|true|false", v):
                out.append((k.replace("export ", "").strip(), v.encode()))
    return out


def load_words(path):
    if not path or not os.path.exists(path):
        return []
    return [w.strip().encode() for w in open(path, encoding="utf-8") if w.strip() and not w.startswith("#")]


def exif_gps(data):
    if data[:2] != b"\xff\xd8":
        return False
    i = data.find(b"Exif\x00\x00", 0, 65536)
    return i > 0 and (b"\x88\x25" in data[i:i + 4096] or b"\x25\x88" in data[i:i + 4096])


def scan_bytes(where, data, keys, words, hits):
    def line_of(pos):
        return data.count(b"\n", 0, pos) + 1
    for name, v in keys:
        p = data.find(v)
        if p >= 0:
            hits.append((where, line_of(p), f"钥匙库的值（{name}）"))
    low = data.lower()
    for i, w in enumerate(words, 1):
        p = low.find(w.lower())
        if p >= 0:
            hits.append((where, line_of(p), f"私人词表第 {i} 项"))
    if exif_gps(data):
        hits.append((where, 0, "图片带 EXIF 定位"))
    if b"\0" in data[:8000]:
        return
    text = data.decode("utf-8", "replace")
    for n, line in enumerate(text.split("\n"), 1):
        for name, rx in RULES:
            if rx.search(line):
                hits.append((where, n, name))
        for m in () if "scan-ok: 版本号" in line else IP.finditer(line):
            try:
                ip = ipaddress.ip_address(m.group(1))
            except ValueError:
                continue
            if not any(ip in net for net in IP_OK):
                hits.append((where, n, "IP 地址"))


def worktree_files():
    for dp, dn, fn in os.walk(ROOT):
        dn[:] = [d for d in dn if d not in SKIP_DIRS]
        for f in fn:
            yield os.path.join(dp, f)


def git(*a):
    return subprocess.run(["git", "-C", ROOT, *a], capture_output=True, check=True).stdout


def history(keys, words, hits):
    try:
        objs = git("rev-list", "--objects", "--all").decode("utf-8", "replace").splitlines()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return 0
    n = 0
    proc = subprocess.Popen(["git", "-C", ROOT, "cat-file", "--batch"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    for o in objs:
        sha, _, path = o.partition(" ")
        proc.stdin.write(sha.encode() + b"\n")
        proc.stdin.flush()
        head = proc.stdout.readline().split()
        if len(head) < 3:
            continue
        data = proc.stdout.read(int(head[2]))
        proc.stdout.read(1)
        if head[1] == b"tree":
            continue
        n += 1
        scan_bytes(f"git:{sha[:8]} {path or head[1].decode()}", data, keys, words, hits)
    proc.stdin.close()
    proc.wait()
    return n


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--keys", nargs="*", default=glob.glob(os.path.expanduser("~/.config/*/keys.env")))
    ap.add_argument("--private", default=os.path.expanduser("~/.config/agent-glasses/private_words.txt"))
    ap.add_argument("--no-history", action="store_true")
    a = ap.parse_args()
    keys, words, hits, n = [x for p in a.keys for x in load_values(p)], load_words(a.private), [], 0
    for p in worktree_files():
        n += 1
        with open(p, "rb") as f:
            scan_bytes(os.path.relpath(p, ROOT), f.read(), keys, words, hits)
    blobs = 0 if a.no_history else history(keys, words, hits)
    for where, line, what in sorted(set(hits)):
        print(f"命中  {where}:{line}  {what}")
    print(f"扫了 {n} 个文件、{blobs} 个历史对象；钥匙 {len(keys)} 个、私人词 {len(words)} 个；命中 {len(set(hits))} 处")
    sys.exit(1 if hits else 0)


if __name__ == "__main__":
    main()
