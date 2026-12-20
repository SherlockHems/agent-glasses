"""小工具：日志、计时、SSL、读钥匙、文本宽度。只用标准库。"""
import datetime as _dt
import logging
import os
import ssl
import threading
import time

BRAIN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

KEY_FILE = "~/.config/agent-glasses/keys.env"      # 默认钥匙文件；[gemini] key_file 可改

log = logging.getLogger("brain")


def setup_logging(log_file=None, verbose=False):
    fmt = logging.Formatter("%(asctime)s.%(msecs)03d %(levelname).1s [%(threadName)s] %(message)s", "%H:%M:%S")
    root = logging.getLogger("brain")
    root.handlers.clear()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    root.addHandler(sh)
    if log_file:
        os.makedirs(os.path.dirname(log_file), exist_ok=True)
        fh = logging.FileHandler(log_file, encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)
    root.propagate = False
    return root


def now_ms():
    return int(time.time() * 1000)


def iso_now():
    return _dt.datetime.now().astimezone().isoformat(timespec="milliseconds")


class Timer:
    """记录一次触发里各段耗时（毫秒）。线程安全。"""

    def __init__(self):
        self.t0 = time.perf_counter()
        self.ms = {}
        self._lock = threading.Lock()

    def since_start(self):
        return int((time.perf_counter() - self.t0) * 1000)

    def stage(self, name):
        timer = self

        class _Stage:
            def __enter__(self_inner):
                self_inner.t = time.perf_counter()
                return self_inner

            def __exit__(self_inner, *exc):
                with timer._lock:
                    timer.ms[name] = int((time.perf_counter() - self_inner.t) * 1000)
                return False

        return _Stage()

    def put(self, name, ms):
        with self._lock:
            self.ms[name] = int(ms)


_SSL_CTX = None


def ssl_context():
    """python.org 的 Python 不带系统根证书：依次试 certifi、/etc/ssl/cert.pem、默认。"""
    global _SSL_CTX
    if _SSL_CTX is not None:
        return _SSL_CTX
    cafile = None
    try:
        import certifi  # noqa: F401  (有就用，没有不强求)
        cafile = certifi.where()
    except Exception:
        if os.path.exists("/etc/ssl/cert.pem"):
            cafile = "/etc/ssl/cert.pem"
    _SSL_CTX = ssl.create_default_context(cafile=cafile) if cafile else ssl.create_default_context()
    return _SSL_CTX


class MissingKey(RuntimeError):
    """没配这把钥匙。消息里写清楚设哪个环境变量、或者写进哪个文件。"""


def load_key(name, key_file=None):
    """取一把钥匙：先看环境变量 name，再看钥匙文件（每行 NAME=值，默认 KEY_FILE）。值不打印、不进日志。"""
    v = (os.environ.get(name) or "").strip()
    if v:
        return v
    path = key_file or KEY_FILE
    full = os.path.expanduser(path)
    if os.path.exists(full):
        with open(full, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, val = line.split("=", 1)
                k = k.strip()
                if k.startswith("export "):
                    k = k[7:].strip()
                val = val.strip().strip('"').strip("'")
                if k == name and val:
                    return val
    raise MissingKey(f"没有找到 {name}：设环境变量 {name}，或在 {path} 里写一行 {name}=你的钥匙")


def disp_width(s):
    """镜片宽度：汉字等宽字符算 1，ASCII 算 0.5。"""
    w = 0.0
    for ch in s:
        w += 0.5 if ord(ch) < 0x2E80 else 1.0
    return w


def clip_width(s, max_w):
    """按镜片宽度截断，超了末尾放「…」。"""
    s = (s or "").strip()
    if disp_width(s) <= max_w:
        return s
    out, w = "", 0.0
    for ch in s:
        cw = 0.5 if ord(ch) < 0x2E80 else 1.0
        if w + cw > max_w - 1:
            break
        out += ch
        w += cw
    return out + "…"
