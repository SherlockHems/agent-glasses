"""手机连接自动选择：数据线（adb forward，127.0.0.1:8765）优先，不通就走 Tailscale（手机 100.x 地址 + 口令 + Opus 压缩）。

- 启动时和运行中每 link_check_s（默认 10）秒查一次：数据线短超时能通就走数据线；不通就走缓存的 Tailscale 地址 + 口令
- 走数据线时顺手 GET /remote（只许回环）拿口令和手机当前的 Tailscale 地址，有变化就写 brain/state/phone_remote.json（权限 0600）
- 走 Tailscale 时数据线恢复了，下一次检查就切回；每次切换写日志 + decisions.jsonl（type=link）
- [phone] prefer = auto | usb | remote：usb / remote 只用那一条（remote 要有缓存或手填 remote_url + 口令）
- [phone] remote_url 手填就用它（覆盖缓存里的地址）；口令始终来自缓存（或手填 remote_token，不推荐）
"""
import json
import os
import threading
import time

from . import phone as phone_mod
from .phone import PhoneError, Unsupported
from .util import BRAIN_DIR, iso_now, log

STATE_PATH = os.path.join(BRAIN_DIR, "state", "phone_remote.json")


def load_cache(path=STATE_PATH):
    try:
        with open(path, encoding="utf-8") as f:
            o = json.load(f)
        return o if isinstance(o, dict) else {}
    except (OSError, ValueError):
        return {}


def save_cache(obj, path=STATE_PATH):
    """原子写 + 0600（口令在里面）。目录不存在就建（0700）。"""
    d = os.path.dirname(path)
    os.makedirs(d, mode=0o700, exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def mask(token):
    return f"{token[:3]}…{token[-2:]}（{len(token)} 位）" if token else "无"


class LinkManager(threading.Thread):
    def __init__(self, phone, cfg, store=None, state_path=None, probe_fn=None, clock=time.monotonic):
        super().__init__(name="link", daemon=True)
        p = cfg["phone"]
        self.phone = phone
        self.store = store
        self.usb_url = p["url"].rstrip("/")
        self.prefer = (p.get("prefer") or "auto").lower()
        if self.prefer not in ("auto", "usb", "remote"):
            log.warning("[phone] prefer=%r 不认识，按 auto", self.prefer)
            self.prefer = "auto"
        self.remote_url_cfg = (p.get("remote_url") or "").rstrip("/")
        self.remote_token_cfg = p.get("remote_token") or ""
        self.check_s = float(p.get("link_check_s", 10))
        self.usb_timeout = float(p.get("usb_timeout_s", 1.5))
        self.remote_timeout = float(p.get("remote_timeout_s", 6))
        self.codec = (p.get("remote_codec") or "opus").lower()
        self.kbps = int(p.get("remote_kbps", 24))
        self.state_path = state_path or STATE_PATH
        self.probe = probe_fn or phone_mod.probe
        self.clock = clock
        self.cache = load_cache(self.state_path)
        self.kind = None             # 当前走哪条：usb | remote | None（还没定）
        self.last_ok = {}            # kind → 上次探通的时刻
        self.both_down = False
        self.switches = []           # [(时刻, from, to, 原因)]
        self.listeners = []          # 切换时回调 fn(kind)
        self._remote_unsupported_logged = False
        self._stop = threading.Event()
        self._kick = threading.Event()

    # ------------------------------------------------------------ 地址 / 口令
    def remote_url(self):
        if self.remote_url_cfg:
            return self.remote_url_cfg
        ips = self.cache.get("ts_ips") or []
        if ips:
            return f"http://{ips[0]}:{int(self.cache.get('port') or 8765)}"
        return ""

    def remote_token(self):
        return self.remote_token_cfg or self.cache.get("token") or ""

    def remote_ready(self):
        return bool(self.remote_url() and self.remote_token())

    # ------------------------------------------------------------ 缓存口令（走数据线时）
    def refresh_cache(self):
        """数据线通的时候取 /remote；口令或地址变了才写盘。返回 True = 有更新。"""
        try:
            o = self.phone.remote_info(timeout=max(2.0, self.usb_timeout))
        except Unsupported:
            if not self._remote_unsupported_logged:
                self._remote_unsupported_logged = True
                log.info("手机 App 没有 /remote（还是 0.5.1？），拿不到 Tailscale 口令；出门前要装 0.5.2 并插一次数据线")
            return False
        except PhoneError as e:
            log.debug("取 /remote 失败：%s", e)
            return False
        new = {"token": o.get("token"), "ts_ips": o.get("ts_ips") or [], "port": int(o.get("port") or 8765),
               "listening": bool(o.get("listening")), "app": o.get("app"), "features": o.get("features") or []}
        old = {k: self.cache.get(k) for k in new}
        if new == old:
            return False
        if not new["ts_ips"] and self.cache.get("ts_ips"):
            new["ts_ips"] = self.cache["ts_ips"]          # 手机这会儿 Tailscale 没开：保留上次的地址
            if new == old:
                return False
        new["updated_at"] = iso_now()
        changed = [k for k in ("token", "ts_ips", "port", "listening") if new.get(k) != old.get(k)]
        self.cache = new
        save_cache(new, self.state_path)
        log.info("已缓存手机远程信息（%s 变了）：地址 %s，口令 %s，对外监听=%s → %s", "、".join(changed),
                 new["ts_ips"] or "（手机没开 Tailscale）", mask(new["token"]), new["listening"], self.state_path)
        if not new["listening"]:
            log.warning("手机 HTTP 没有对外监听（只回环），出门时 Tailscale 连不上")
        return True

    # ------------------------------------------------------------ 选路
    def _apply(self, kind, reason):
        if kind == "remote":
            self.phone.set_link(self.remote_url(), "remote", token=self.remote_token(),
                                compress=self.codec if self.codec != "none" else None, kbps=self.kbps)
        else:
            self.phone.set_link(self.usb_url, "usb")
        old = self.kind
        self.kind = kind
        if old == kind:
            return
        self.switches.append((time.time(), old, kind, reason))
        name = {"usb": "数据线", "remote": "Tailscale", None: "（未定）"}
        extra = ""
        if kind == "remote":
            extra = f"，{self.remote_url()}，声音压缩 {self.phone.compress or '不压缩（本机没有 libopus）'}"
            if self.phone.compress:
                extra += f" {self.kbps}kbps"
        log.info("手机连接：%s → %s（%s）%s", name[old], name[kind], reason, extra)
        if self.store is not None:
            try:
                self.store.append("decisions.jsonl", {"type": "link", "from": old, "to": kind, "reason": reason,
                                                      "url": self.phone.base, "compress": self.phone.compress})
            except Exception as e:  # noqa: BLE001
                log.warning("记 decisions.jsonl 失败：%s", e)
        for fn in list(self.listeners):
            try:
                fn(kind)
            except Exception as e:  # noqa: BLE001
                log.warning("连接切换回调出错：%s", e)

    def check_once(self):
        """查一次、必要时切换。返回当前 kind。"""
        now = self.clock()
        if self.prefer == "remote":
            if not self.remote_ready():
                if self.kind != "usb":
                    log.warning("prefer=remote 但没有 Tailscale 地址或口令（%s 没有缓存，也没手填 remote_url），先走数据线",
                                self.state_path)
                    self._apply("usb", "prefer=remote 但缺地址或口令")
                return self.kind
            self._apply("remote", "prefer=remote")
            return self.kind
        usb_ok, usb_info = self.probe(self.usb_url, None, self.usb_timeout)
        if usb_ok:
            self.last_ok["usb"] = now
            self.both_down = False
            self._apply("usb", f"数据线通（{usb_info.get('_ms', '?')}ms）" if self.kind != "usb" else "数据线通")
            self.refresh_cache()
            return self.kind
        if self.prefer == "usb":
            if self.kind != "usb":
                self._apply("usb", "prefer=usb")
            return self.kind
        # 数据线不通 → Tailscale
        if not self.remote_ready():
            if self.kind is None:
                self._apply("usb", "数据线不通，也没有 Tailscale 缓存")
            if not self.both_down:
                self.both_down = True
                log.warning("数据线不通（%s），也没有 Tailscale 地址 / 口令缓存（先插一次数据线让大脑取口令）", usb_info)
            return self.kind
        rem_ok, rem_info = self.probe(self.remote_url(), self.remote_token(), self.remote_timeout)
        if rem_ok:
            self.last_ok["remote"] = now
            self.both_down = False
            if self.kind != "remote":
                self._apply("remote", f"数据线不通（{usb_info}），Tailscale 通（{rem_info.get('_ms', '?')}ms）")
            return self.kind
        if not self.both_down:
            self.both_down = True
            log.warning("手机两条路都不通：数据线 %s；Tailscale %s %s", usb_info, self.remote_url(), rem_info)
        if self.kind != "remote":
            # 数据线已经拔了：先指向 Tailscale，网络一恢复请求就能通；数据线插回来下一次检查切回
            self._apply("remote", f"数据线不通（{usb_info}），Tailscale 暂时也不通（{rem_info}）")
        return self.kind

    def kick(self):
        """请求失败时可以叫一下，提前做一次检查。"""
        self._kick.set()

    def stop(self):
        self._stop.set()
        self._kick.set()

    def run(self):
        while not self._stop.is_set():
            self._kick.wait(self.check_s)
            self._kick.clear()
            if self._stop.is_set():
                break
            try:
                self.check_once()
            except Exception as e:  # noqa: BLE001
                log.exception("连接检查出错：%s", e)

    def summary(self):
        return {"kind": self.kind, "prefer": self.prefer, "usb": self.usb_url, "remote": self.remote_url(),
                "token": mask(self.remote_token()), "compress": self.phone.compress, "switches": len(self.switches)}
