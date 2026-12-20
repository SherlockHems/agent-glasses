"""身体：两条路，数据只留在本机。

1. 手机推过来：POST http://<这台电脑>:8798/health，收 Health Auto Export 这类 App 的 JSON
   （{"data": {"metrics": [{"name": "heart_rate", "units": "count/min", "data": [{"date": "...", "Avg": 72}]}]}}）。
   默认只听 127.0.0.1。要让手机连得上，把 host 改成局域网地址，并且必须设 token，手机请求头带 Authorization: Bearer <token>。
2. 苹果健康导出的 export.xml：放进 <流目录>/health/，读最后 24 小时。
"""
import datetime as dt
import hmac
import json
import os
import queue
import threading
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import Seen

NAMES = {"heart_rate": "心率", "resting_heart_rate": "静息心率", "step_count": "步数", "sleep_analysis": "睡眠",
         "blood_oxygen_saturation": "血氧", "heart_rate_variability": "心率变异", "active_energy": "活动消耗",
         "respiratory_rate": "呼吸频率", "apple_exercise_time": "锻炼分钟",
         "HKQuantityTypeIdentifierHeartRate": "心率", "HKQuantityTypeIdentifierStepCount": "步数",
         "HKQuantityTypeIdentifierRestingHeartRate": "静息心率", "HKQuantityTypeIdentifierOxygenSaturation": "血氧",
         "HKCategoryTypeIdentifierSleepAnalysis": "睡眠"}


def num(v):
    try:
        return round(float(v), 1)
    except (TypeError, ValueError):
        return None


def read_push(body, hi=130, lo=40):
    """一次推送 → 若干条事件。心率越线给 3：是真是假让它醒来自己判断。"""
    for m in (body.get("data") or body).get("metrics") or []:
        name, unit, rows = NAMES.get(m.get("name"), m.get("name")), m.get("units") or "", m.get("data") or []
        if not rows:
            continue
        if m.get("name") == "sleep_analysis":
            for r in rows:
                what = r.get("value") or "，".join(f"{k} {num(v)} 小时" for k, v in r.items() if num(v) is not None)
                yield {"src": "身体", "text": f"睡眠：{what}（{str(r.get('date') or r.get('startDate') or '')[11:16]}）", "weight": 1}
            continue
        vals = [(str(r.get("date") or "")[11:16], num(r.get("Avg", r.get("qty")))) for r in rows]
        vals = [(t, v) for t, v in vals if v is not None]
        if not vals:
            continue
        odd = m.get("name") == "heart_rate" and any(v >= hi or v <= lo for _, v in vals)
        yield {"src": "身体", "text": f"{name} " + "，".join(f"{t} {v:g}" for t, v in vals[-12:]) + f" {unit}".rstrip(),
               "weight": 3 if odd else 0, "why": "心率越线" if odd else ""}


def read_export(path, hours=24):
    """export.xml 往往几百兆，流式读，只留最后 hours 小时的汇总。"""
    rows = {}
    for _, el in ET.iterparse(path):
        if el.tag == "Record" and el.get("type") in NAMES:
            rows.setdefault(NAMES[el.get("type")], []).append((el.get("endDate") or "", el.get("value") or ""))
        el.clear()
    if not rows:
        return ""
    last = max(t for r in rows.values() for t, _ in r)
    cut = (dt.datetime.strptime(last[:19], "%Y-%m-%d %H:%M:%S") - dt.timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
    out = []
    for name, r in rows.items():
        v = [num(x) for t, x in r if t[:19] > cut and num(x) is not None]
        if name == "睡眠":
            out.append(f"睡眠记录 {sum(1 for t, _ in r if t[:19] > cut)} 段")
        elif v:
            out.append(f"步数合计 {sum(v):g}" if name == "步数" else f"{name} {min(v):g} 到 {max(v):g}，平均 {sum(v) / len(v):.0f}")
    return f"健康导出，到 {last[:16]} 为止的 {hours} 小时：" + "；".join(out)


class Input:
    def __init__(self, c, root):
        self.q, self.dir, self.seen = queue.Queue(), os.path.join(root, "health"), Seen(root, "health")
        self.hi, self.lo = c.get("hr_high", 130), c.get("hr_low", 40)
        os.makedirs(self.dir, exist_ok=True)
        host, port, token, q = c.get("host", "127.0.0.1"), c.get("port", 8798), str(c.get("token") or ""), self.q
        self.srv = None
        if not port:
            return
        if host not in ("127.0.0.1", "localhost") and len(token) < 16:
            raise SystemExit("健康数据入口要对局域网开放，先在 [stream.inputs.health] 里设一个 16 位以上的 token")

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n, code = int(self.headers.get("Content-Length") or 0), 200
                if token and not hmac.compare_digest(self.headers.get("Authorization") or "", "Bearer " + token):
                    code = 401
                elif self.path.split("?")[0] != "/health" or not 0 < n <= 5_000_000:
                    code = 400
                else:
                    try:
                        q.put(json.loads(self.rfile.read(n)))
                    except ValueError:
                        code = 400
                self.send_response(code)
                self.send_header("Content-Length", "0")
                self.end_headers()
        self.srv = ThreadingHTTPServer((host, port), H)
        self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, name="health", daemon=True).start()

    def poll(self, now):
        while not self.q.empty():
            yield from read_push(self.q.get(), self.hi, self.lo)
        p = os.path.join(self.dir, "export.xml")
        if os.path.exists(p) and now - os.path.getmtime(p) > 5 and self.seen.get("export") != os.path.getmtime(p):
            text = read_export(p)
            if text:
                yield {"src": "身体", "text": text, "weight": 1}
            self.seen.put("export", os.path.getmtime(p))

    def close(self):
        if self.srv:
            self.srv.shutdown()
            self.srv.server_close()
