"""存档：logs/YYYY-MM-DD/ 下 decisions.jsonl、directives.jsonl、transcript.jsonl、photos/、audio/。"""
import datetime as _dt
import json
import os
import threading

from .util import iso_now


class Store:
    def __init__(self, logs_dir, save_audio=True):
        self.root = logs_dir
        self.save_audio = save_audio
        self._lock = threading.Lock()

    def day_dir(self, sub=None):
        d = os.path.join(self.root, _dt.date.today().isoformat())
        if sub:
            d = os.path.join(d, sub)
        os.makedirs(d, exist_ok=True)
        return d

    def append(self, name, obj):
        obj = dict(obj)
        obj.setdefault("at", iso_now())
        line = json.dumps(obj, ensure_ascii=False, default=str)
        with self._lock:
            with open(os.path.join(self.day_dir(), name), "a", encoding="utf-8") as f:
                f.write(line + "\n")

    def save_bytes(self, sub, fname, data):
        p = os.path.join(self.day_dir(sub), fname)
        with open(p, "wb") as f:
            f.write(data)
        return os.path.relpath(p, self.day_dir())

    def latest_directive(self, ttl_min):
        """读最近一条指挥单（今天和昨天的 directives.jsonl），过期的不要。"""
        cutoff = _dt.datetime.now().astimezone() - _dt.timedelta(minutes=ttl_min)
        for delta in (0, 1):
            day = (_dt.date.today() - _dt.timedelta(days=delta)).isoformat()
            p = os.path.join(self.root, day, "directives.jsonl")
            if not os.path.exists(p):
                continue
            with open(p, encoding="utf-8") as f:
                lines = [ln for ln in f.read().splitlines() if ln.strip()]
            for ln in reversed(lines):
                try:
                    d = json.loads(ln)
                    at = _dt.datetime.fromisoformat(d["at"])
                except Exception:
                    continue
                if at >= cutoff and d.get("directive"):
                    return d
                return None
        return None
