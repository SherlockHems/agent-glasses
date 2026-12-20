#!/usr/bin/env python3
"""把眼镜上的第一视角录像拉到 Mac（走 GlassPhone 的 /ear/rec/* 接口）。

  python3 brain/tools/rec/pull.py                       # 列出眼镜上的录像（标出本机已拉过的）
  python3 brain/tools/rec/pull.py --latest              # 拉最新一条（已拉完的文件跳过，拉一半的续传）
  python3 brain/tools/rec/pull.py 20260131_150102_walk  # 拉指定的（可写多个；--all = 全部拉）
  python3 brain/tools/rec/pull.py --latest --delete     # 拉完逐个核对字节数，全对了再删眼镜上的这条
  python3 brain/tools/rec/pull.py --url http://127.0.0.1:18871   # 指定手机地址（默认按 [phone] 自动选：数据线优先，不通走 Tailscale）
  python3 brain/tools/rec/pull.py --latest --via phone  # 只走手机（默认 --via auto：先让眼镜连家里 Wi-Fi、Mac 直拉，约 14 MB/s）

拉的路：--via auto（默认）= 手机 POST /ear/rec/wifi {"on":true} → 眼镜连上家里 Wi-Fi 回 lan_url →
Mac 不走系统代理、直接 GET <lan_url>&id=&name=；开不了 / Mac 够不着 / 中途断了 → 这个文件从断点按 Range 走手机 /ear/rec/file。
拉完（含出错、Ctrl-C）一律发 {"on":false} 把眼镜 Wi-Fi 关回去。--via lan = 只直拉；--via phone = 只走手机。

落盘：./recordings/<id>/（--out 改）。每个文件先写 <名>.part，字节数和眼镜报的一致才改名；
续传：手机支持 Range 就从 .part 的长度接着拉，不支持就整个重拉。拉完写 pull.json（来源、字节数、核对结果、耗时）。
"""
import argparse
import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
BRAIN = os.path.abspath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, BRAIN)

from core.config import load_config  # noqa: E402
from core.phone import Phone, PhoneError, Unsupported  # noqa: E402
from core.rec import RecClient  # noqa: E402

DEFAULT_OUT = os.path.join(os.path.dirname(BRAIN), "recordings")
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
CHUNK = 256 * 1024


def connect(cfg, url=None, token=None, quiet=False):
    """→ Phone（已选好路）。url 给了就用它（token 不给且不是回环 → 用缓存口令）；否则按 [phone] 用 LinkManager 选一次。"""
    ph = Phone(cfg["phone"]["url"], cfg["phone"]["http_timeout_s"])
    if url:
        local = urllib.parse.urlparse(url).hostname in ("127.0.0.1", "localhost", "::1")
        if not token and not local:
            from core.link import STATE_PATH, load_cache   # noqa: PLC0415
            token = cfg["phone"].get("remote_token") or load_cache(cfg["phone"].get("state_file") or STATE_PATH).get("token")
        ph.set_link(url, "remote" if token else "usb", token=token)
        return ph
    from core.link import LinkManager   # noqa: PLC0415
    lm = LinkManager(ph, cfg, state_path=cfg["phone"].get("state_file") or None)
    kind = lm.check_once()
    if not quiet:
        print(f"手机：{'数据线' if kind == 'usb' else 'Tailscale' if kind == 'remote' else '？'} {ph.base}")
    return ph


def mb(n):
    return f"{(n or 0) / 1e6:.1f}"


def local_state(out, take):
    """本机这条拉了多少：→ (完整的文件数, 总文件数)。"""
    d = os.path.join(out, take["id"])
    done = 0
    for f in take.get("files") or []:
        p = os.path.join(d, f["name"])
        if os.path.isfile(p) and os.path.getsize(p) == f.get("bytes"):
            done += 1
    return done, len(take.get("files") or [])


def print_list(takes, out, status=None):
    if not takes:
        print("眼镜上没有录像。")
        return
    cur = (status or {}).get("id") if (status or {}).get("recording") else None
    print(f"{'id':<28}{'时长':>8}{'大小MB':>9}{'文件':>5}  状态")
    for t in takes:
        done, n = local_state(out, t)
        st = "录制中" if (t["id"] == cur or t.get("complete") is False) else "完整"
        loc = "已拉完" if n and done == n else (f"已拉 {done}/{n}" if done else "")
        dur = t.get("dur_s")
        why = f"（{t['stop_reason']}）" if t.get("stop_reason") and st == "完整" else ""
        print(f"{t['id']:<28}{(f'{dur:.0f}s' if isinstance(dur, (int, float)) else '?'):>8}{mb(t.get('bytes')):>9}"
              f"{len(t.get('files') or []):>5}  {st}{why}{'，' + loc if loc else ''}")


class Progress:
    def __init__(self, name, total, start):
        self.name, self.total, self.start = name, total, start
        self.t0 = self.last = time.monotonic()
        self.got = 0
        self.tty = sys.stdout.isatty()

    def update(self, n, force=False):
        self.got += n
        now = time.monotonic()
        if not force and now - self.last < 1.0:
            return
        self.last = now
        spd = self.got / max(now - self.t0, 1e-3) / 1e6
        line = f"  {self.name:<16}{mb(self.start + self.got):>8}/{mb(self.total)} MB  {spd:5.2f} MB/s"
        print(("\r" + line) if self.tty else line, end="" if self.tty else "\n", flush=True)

    def done(self, note=""):
        self.update(0, force=True)
        if self.tty:
            print(f"  {note}")
        elif note:
            print(f"  {self.name}：{note}")


LAN_TRIES_PER_FILE = 2      # 一个文件在局域网上最多试 2 次（第二次按 Range 接着拉），再不行这个文件剩下的从断点走手机
LAN_DEAD_AFTER = 3          # 局域网连续失败这么多次 → 这次不再试局域网，全走手机
LAN_TIMEOUT = 10            # 局域网连接 / 读超时（秒）：同一个路由器下，10 秒没动静就是断了


def _mask(url):
    """lan_url 带眼镜 HTTP 的口令（tok=）：打印 / 写盘只留 host:port。"""
    return urllib.parse.urlparse(url or "").netloc or "?"


class LanPath:
    """家里 Wi-Fi 直拉：
    手机 POST /ear/rec/wifi {"on":true} → 眼镜连上已存的家里 Wi-Fi、回 lan_url（约 3 秒）；
    Mac 直接 GET <lan_url>&id=&name=（支持 Range；必须绕开系统代理，_OPENER 不带代理）。实测 14 MB/s，走手机约 0.16 MB/s。
    拉完 {"on":false} 关回去（眼镜 HTTP 闲置 10 分钟也会自己关）。"""

    def __init__(self, cl, wait_s=15.0, opener=None):
        self.cl, self.wait_s = cl, float(wait_s)
        self.opener = opener or _OPENER
        self.url = self.ip = self.ssid = None
        self.turned_on = False
        self.dead = False
        self.fails = 0
        self.why = ""
        self.up_s = None

    @property
    def ok(self):
        return bool(self.url) and not self.dead

    def up(self):
        """开眼镜 Wi-Fi、等 lan_url（≤ wait_s 秒）、/ping 确认 Mac 够得着。→ True / False（why 写原因）。"""
        t0 = time.monotonic()
        self.turned_on = True
        try:
            o = self.cl.wifi(True, wait_ms=int(self.wait_s * 1000), timeout=self.wait_s + 15)
        except PhoneError as e:
            o = {"ok": False, "code": "PHONE", "err": str(e)}
        url = o.get("lan_url")
        # 回了 ok 但 lan_url 还空（眼镜 HTTP 刚起）/ 老 App 没这条路由（眼镜也许本来就连着家里 Wi-Fi）→ 看 status 直到超时
        while not url and (o.get("ok") or o.get("code") == "NO_ROUTE"):
            try:
                st = self.cl.status(timeout=5)
            except PhoneError:
                st = {}
            if st.get("lan_url"):
                url = st["lan_url"]
                o = {**o, "lan_ip": st.get("lan_ip"), "lan_ssid": st.get("lan_ssid")}
                break
            if time.monotonic() - t0 >= self.wait_s:
                break
            time.sleep(1.0)
        self.up_s = round(time.monotonic() - t0, 1)
        if not url:
            self.why = f"{o.get('code') or '没回 lan_url'} {o.get('err') or ''}".strip()
            self.dead = True
            return False
        self.url, self.ip, self.ssid = url, o.get("lan_ip"), o.get("lan_ssid")
        try:                                     # Mac 不在同一个网 / 被代理劫走，都在这里露馅
            u = urllib.parse.urlparse(url)
            with self.opener.open(urllib.parse.urlunparse(u._replace(path="/ping")), timeout=3) as r:
                r.read(256)
        except (urllib.error.URLError, http.client.HTTPException, ConnectionError, TimeoutError, OSError) as e:
            self.why = f"Mac 连不上眼镜 {_mask(url)}：{getattr(e, 'reason', e)}"
            self.dead = True
            return False
        return True

    def file_url(self, take_id, name):
        return self.url + ("&" if "?" in self.url else "?") + urllib.parse.urlencode({"id": take_id, "name": name})

    def bad(self, why, fatal=False):
        self.fails += 1
        self.why = why
        if fatal or self.fails >= LAN_DEAD_AFTER:
            self.dead = True

    def good(self):
        self.fails = 0

    def down(self):
        """{"on":false}；没开过就不发。→ 手机回包 / None。"""
        if not self.turned_on:
            return None
        self.turned_on = False
        try:
            return self.cl.wifi(False, timeout=15)
        except PhoneError as e:
            return {"ok": False, "err": str(e)}

    def info(self):
        return {"ip": self.ip, "host": _mask(self.url) if self.url else None, "ssid": self.ssid, "up_s": self.up_s,
                "ok": self.ok, "fails": self.fails, "why": self.why}


_NETERR = (urllib.error.URLError, http.client.HTTPException, ConnectionError, TimeoutError, OSError)
_LABEL = {"lan": "家里 Wi-Fi 直拉", "phone": "经手机"}


def fetch_file(ph, take_id, name, size, dest_dir, retries=3, timeout=120, via=None, lan=None, lan_only=False):
    """拉一个文件到 dest_dir/name（先 .part，字节数核对上才改名）。
    lan（LanPath）通着就先走局域网直拉；直拉出错 / 中途断了（同一文件试 LAN_TRIES_PER_FILE 次）→ 这个文件剩下的部分
    从 .part 的长度按 Range 接着走手机 /ear/rec/file（lan_only = 不退）。
    → dict(name, bytes, ok, resumed, restarted, note, s, path=[走过的路], by={路: 字节}, secs={路: 秒})。"""
    final = os.path.join(dest_dir, name)
    part = final + ".part"
    rec = {"name": name, "bytes": size, "ok": False, "resumed": 0, "restarted": 0, "skipped": False, "s": 0.0,
           "path": [], "by": {}, "secs": {}}
    if os.path.isfile(final) and os.path.getsize(final) == size:
        rec.update(ok=True, skipped=True, note="已有，字节数一致")
        return rec
    if os.path.isfile(final):                    # 大小不对的旧文件：挪成 .part 走续传 / 重拉
        os.replace(final, part)
    t0 = time.monotonic()
    q = {"id": take_id, "name": name}
    if via:
        q["via"] = via                           # GlassPhone 0.7.6：眼镜 → 手机 auto（默认）| lan | p2p | ap | link
    phone_url = ph.base + "/ear/rec/file?" + urllib.parse.urlencode(q)
    lan_n = phone_n = 0

    def next_step():
        if lan is not None and lan.ok and lan_n < LAN_TRIES_PER_FILE:
            return "局域网再试"
        if lan_only:
            return "放弃（--via lan 不走手机）"
        return ("改走手机续传" if src == "lan" else "续传") if phone_n <= retries else "放弃"

    while True:
        have = os.path.getsize(part) if os.path.isfile(part) else 0
        if have > size:
            os.remove(part)
            have = 0
        if have == size and size > 0:
            break
        if lan is not None and lan.ok and lan_n < LAN_TRIES_PER_FILE:
            src = "lan"
            lan_n += 1
        elif lan_only or phone_n > retries:
            break
        else:
            src = "phone"
            phone_n += 1
        if src == "lan":
            url, headers, tmo = lan.file_url(take_id, name), {}, LAN_TIMEOUT
        else:
            url, headers, tmo = phone_url, ({"X-Glass-Token": ph.token} if ph.token else {}), timeout
        if have:
            headers["Range"] = f"bytes={have}-"
        if src not in rec["path"]:
            rec["path"].append(src)
        req = urllib.request.Request(url, headers=headers, method="GET")
        prog = None
        n_read = 0
        ts = time.monotonic()
        try:
            with _OPENER.open(req, timeout=tmo) as r:
                if src == "phone" and r.headers.get("X-Pull-Via"):
                    rec["via"] = r.headers.get("X-Pull-Via")      # 眼镜 → 手机这一段走的哪条：lan / p2p / ap / link
                if r.status == 206 and have:
                    mode = "ab"
                    rec["resumed"] += 1
                else:
                    if have:
                        rec["restarted"] += 1     # 不认 Range：整个重拉
                    mode, have = "wb", 0
                prog = Progress(name + (" [直拉]" if src == "lan" else ""), size, have)
                with open(part, mode) as f:
                    while True:
                        b = r.read(CHUNK)
                        if not b:
                            break
                        f.write(b)
                        n_read += len(b)
                        prog.update(len(b))
            got = os.path.getsize(part)
            if got == size:
                prog.done("")
                if src == "lan":
                    lan.good()
                break
            if got > size:
                os.remove(part)
            if src == "lan":
                lan.bad(f"{name} 断在 {got}/{size}")
            prog.done(f"断在 {got}/{size} 字节，{next_step()}" if got < size else f"字节数不对：{got} > {size}，重拉")
        except urllib.error.HTTPError as e:
            body = e.read()[:200]
            if e.code == 416 and have:           # 续传位置越界：从头来
                os.remove(part)
                continue
            rec["note"] = f"{'直拉 ' if src == 'lan' else ''}HTTP {e.code} {body.decode('utf-8', 'replace')}"
            if src == "lan":
                if e.code == 404:
                    lan_n = LAN_TRIES_PER_FILE   # 眼镜说没这文件：问一下手机（手机也 404 就照常收手）
                else:
                    lan.bad(rec["note"], fatal=e.code == 403)    # 403 = 口令不对（眼镜 App 重启过）：这次不再直拉
            elif e.code == 404:
                break
        except _NETERR as e:
            rec["note"] = f"{'直拉 ' if src == 'lan' else ''}{type(e).__name__}: {getattr(e, 'reason', e)}"
            if src == "lan":
                lan.bad(rec["note"])
            if prog is not None:
                prog.done(f"断了（{type(e).__name__}），{next_step()}")
            elif src == "lan":
                print(f"  {name:<16}直拉连不上（{type(e).__name__}），{next_step()}")
            if src == "phone":
                time.sleep(min(2.0, 0.3 * phone_n))
        finally:
            rec["by"][src] = rec["by"].get(src, 0) + n_read
            rec["secs"][src] = round(rec["secs"].get(src, 0.0) + time.monotonic() - ts, 3)
    got = os.path.getsize(part) if os.path.isfile(part) else 0
    rec["s"] = round(time.monotonic() - t0, 2)
    if got == size and os.path.isfile(part):
        os.replace(part, final)
        rec.update(ok=True, note="、".join(x for x in (
            "局域网断了，后半段走手机" if rec["path"] == ["lan", "phone"] else "",
            f"续传 {rec['resumed']} 次" if rec["resumed"] else "",
            f"整个重拉 {rec['restarted']} 次（不认 Range）" if rec["restarted"] else "") if x))
    elif size == 0 and not os.path.exists(final):
        open(final, "wb").close()
        rec["ok"] = True
    return rec


def _speed(by, secs):
    return {k: {"bytes": by[k], "s": round(secs.get(k, 0.0), 2), "mbps": round(by[k] / max(secs.get(k, 0.0), 1e-3) / 1e6, 2)}
            for k in by if by[k] or secs.get(k)}


def pull_take(ph, take, out, delete=False, force=False, via=None, keep_p2p=False, lan=None, lan_only=False):
    """拉一条。lan = LanPath（通着就先直拉）。→ 汇总 dict（ok = 全部文件字节数核对通过）。"""
    tid = take["id"]
    if take.get("complete") is False and not force:
        print(f"{tid} 还在录（complete=false），先停录再拉；硬要拉加 --force")
        return {"id": tid, "ok": False, "why": "still recording"}
    d = os.path.join(out, tid)
    os.makedirs(d, exist_ok=True)
    files = list(take.get("files") or [])
    if not any(f["name"] == "meta.json" for f in files):
        print("  （眼镜列表里没有 meta.json，照样拉其他文件；合成时会退回按段顺序 + 时长估算）")
    total = sum(int(f.get("bytes") or 0) for f in files)
    print(f"拉 {tid}：{len(files)} 个文件，{mb(total)} MB → {d}")
    t0 = time.monotonic()
    res = []
    order = sorted(files, key=lambda f: (f["name"] != "meta.json", f["name"]))   # meta 先拉
    for f in order:
        res.append(fetch_file(ph, tid, f["name"], int(f.get("bytes") or 0), d, via=via, lan=lan, lan_only=lan_only))
        r = res[-1]
        if r.get("skipped"):
            print(f"  {f['name']:<16}已有，跳过")
        elif not r["ok"]:
            print(f"  {f['name']:<16}没拉成：{r.get('note')}")
    dt = time.monotonic() - t0
    pulled = sum(r["bytes"] for r in res if r["ok"] and not r.get("skipped"))
    ok = all(r["ok"] for r in res) and bool(res)
    by, secs = {}, {}
    for r in res:
        for k, v in (r.get("by") or {}).items():
            by[k] = by.get(k, 0) + v
            secs[k] = secs.get(k, 0.0) + (r.get("secs") or {}).get(k, 0.0)
    paths = _speed(by, secs)
    summ = {"id": tid, "ok": ok, "files": res, "bytes": total, "pulled_bytes": pulled, "s": round(dt, 2),
            "mbps": round(pulled / max(dt, 1e-3) / 1e6, 2), "via": ph.kind, "base": ph.base,
            "mac_via": paths, "lan": lan.info() if lan is not None else None,
            "pulled_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "deleted": False}
    vias = sorted({r["via"] for r in res if r.get("via")})
    summ["pull_via"] = vias
    if "p2p" in vias and not keep_p2p:
        try:                                     # 拉完立刻拆 Wi-Fi P2P（手机 60 秒后也会自己拆），省眼镜的电
            RecClient(ph).phone._guarded("/ear/rec", "POST", "/ear/rec/p2p_down", timeout=10)
        except (PhoneError, Unsupported):
            pass
    if paths:
        print("Mac ← 眼镜：" + "；".join(f"{_LABEL.get(k, k)} {mb(v['bytes'])} MB，{v['s']:.1f} 秒，{v['mbps']:.2f} MB/s"
                                       for k, v in sorted(paths.items(), key=lambda kv: kv[0] != "lan")))
    if vias:
        print(f"眼镜 → 手机走的：{'、'.join(vias)}")
    print(f"{'全部核对通过' if ok else '有文件没拉成'}：{sum(r['ok'] for r in res)}/{len(res)} 个，本次拉了 {mb(pulled)} MB，"
          f"{dt:.1f} 秒，平均 {summ['mbps']:.2f} MB/s")
    if ok and delete:
        try:
            o = RecClient(ph).delete(tid)
            summ["deleted"] = bool(o.get("ok"))
            print(f"已删眼镜上的 {tid}" if o.get("ok") else f"删眼镜上的 {tid} 失败：{o.get('code')} {o.get('err') or ''}")
        except PhoneError as e:
            print(f"删眼镜上的 {tid} 失败：{e}")
    elif delete:
        print("没全部核对通过，不删眼镜上的文件")
    with open(os.path.join(d, "pull.json"), "w", encoding="utf-8") as fh:
        json.dump(summ, fh, ensure_ascii=False, indent=1)
    return summ


def main(argv=None):
    ap = argparse.ArgumentParser(description="列出 / 拉取眼镜上的第一视角录像")
    ap.add_argument("ids", nargs="*", help="要拉的录像 id；不给 = 只列出")
    ap.add_argument("--latest", action="store_true", help="拉最新一条（完整的）")
    ap.add_argument("--all", action="store_true", help="拉全部（完整的）")
    ap.add_argument("--delete", action="store_true", help="拉完、逐个核对字节数全对后删眼镜上的这条")
    ap.add_argument("--force", action="store_true", help="还在录的也拉（只拉到已落盘的部分）")
    ap.add_argument("--out", default=DEFAULT_OUT, help=f"本机目录（默认 {DEFAULT_OUT}）")
    ap.add_argument("--url", help="手机地址，如 http://127.0.0.1:8765；默认按 [phone] 自动选")
    ap.add_argument("--token", help="走 Tailscale 的口令（默认用大脑缓存的）")
    ap.add_argument("--config", help="配置文件路径（默认 brain/config.toml，没有就用 brain/config.example.toml）")
    ap.add_argument("--via", default="auto", choices=("auto", "lan", "phone", "p2p", "ap", "link"),
                    help="Mac 从哪条路拉：auto（默认）= 先让眼镜连家里 Wi-Fi、Mac 直拉（约 14 MB/s），不通 / 中途断了从断点走手机；"
                         "lan = 只直拉；phone = 只走手机 /ear/rec/file（约 0.16 MB/s）。老写法 p2p / ap / link = phone + --phone-via 那条")
    ap.add_argument("--phone-via", choices=("auto", "lan", "p2p", "ap", "link"),
                    help="走手机时眼镜 → 手机走哪条（默认手机自己选：上次成功的 → lan → p2p → ap → link）")
    ap.add_argument("--lan-wait", type=float, default=15.0, help="开眼镜 Wi-Fi 后最多等 lan_url 这么多秒（默认 15）")
    ap.add_argument("--keep-p2p", action="store_true", help="拉完不拆 Wi-Fi P2P（默认走了 P2P 就拆，省电）")
    ap.add_argument("--json", action="store_true", help="列表 / 结果按 JSON 打印")
    a = ap.parse_args(argv)
    if a.via in ("p2p", "ap", "link"):           # R2 时代的 --via（眼镜 → 手机那段）
        a.phone_via, a.via = a.phone_via or a.via, "phone"
    cfg = load_config(a.config)
    out = os.path.expanduser(a.out)
    ph = connect(cfg, a.url, a.token, quiet=a.json)
    cl = RecClient(ph, timeout=15)
    try:
        lst = cl.list()
        try:
            st = cl.status(timeout=5)
        except PhoneError:
            st = {}
    except Unsupported:
        print("手机 App 没有 /ear/rec（要 GlassPhone ≥ 0.7.6），拉不了", file=sys.stderr)
        return 2
    except PhoneError as e:
        print(f"连不上手机：{e}", file=sys.stderr)
        return 2
    takes = sorted(lst.get("takes") or [], key=lambda t: t.get("id") or "")
    if st.get("recording"):
        for t in takes:
            if t["id"] == st.get("id"):
                t["complete"] = False
    want = []
    if a.all:
        want = [t for t in takes if t.get("complete") is not False]
    elif a.latest:
        done = [t for t in takes if t.get("complete") is not False]
        want = done[-1:]
    elif a.ids:
        by = {t["id"]: t for t in takes}
        for i in a.ids:
            if i in by:
                want.append(by[i])
            else:
                print(f"眼镜上没有 {i}", file=sys.stderr)
    if not want:
        if a.json:
            print(json.dumps({"takes": takes, "status": st}, ensure_ascii=False, indent=1))
        else:
            if st.get("recording"):
                print(f"正在录：{st.get('id')}（{st.get('dur_s')} 秒）")
            print_list(takes, out, st)
        return 0 if (not a.ids or a.latest or a.all) else 1
    todo = [t for t in want if t.get("complete") is not False or a.force]
    need = any(local_state(out, t)[0] < local_state(out, t)[1] for t in todo)
    lan = None
    try:
        if a.via in ("auto", "lan") and need:
            lan = LanPath(cl, wait_s=a.lan_wait)
            print(f"开眼镜 Wi-Fi，等它连上家里 Wi-Fi（最多 {a.lan_wait:.0f} 秒）……", flush=True)
            if lan.up():
                print(f"直拉通了：眼镜 {lan.ip or _mask(lan.url)}（{lan.ssid or 'Wi-Fi'}），用了 {lan.up_s} 秒")
            elif a.via == "lan":
                print(f"直拉不通：{lan.why}（{lan.up_s} 秒）；--via lan 不走手机，不拉了", file=sys.stderr)
                return 2
            else:
                print(f"直拉不通：{lan.why}（{lan.up_s} 秒），全走手机")
        results = [pull_take(ph, t, out, delete=a.delete, force=a.force, via=a.phone_via, keep_p2p=a.keep_p2p,
                             lan=lan, lan_only=a.via == "lan") for t in want]
    finally:
        if lan is not None and lan.turned_on:
            o = lan.down() or {}
            print("眼镜 Wi-Fi 已关回去" if o.get("ok") else
                  f"关眼镜 Wi-Fi 没成：{o.get('code') or ''} {o.get('err') or ''}（眼镜闲置 10 分钟会自己关）".replace("  ", " "))
    if a.json:
        print(json.dumps(results, ensure_ascii=False, indent=1))
    return 0 if all(r.get("ok") for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
