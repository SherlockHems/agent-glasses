"""镜片显示：两区（上 = 快反，下 = 慢思考的补充/更正）。

新 App：POST /text {"fast": ..., "slow": ...}。老 App 只认 {"text"}（收到 fast/slow 会显示空白），
所以老 App 上把两区拼成一段：快反在上，慢思考一行在下。
"""
import threading
import time

from .phone import PhoneError
from .util import log


class Display:
    def __init__(self, phone, cfg):
        self.phone = phone
        self.c = cfg["display"]
        self.fast = ""
        self.slow = ""
        self.fast_owner = None      # 当前快反区内容属于哪次触发（慢思考更正只改自己那次）
        self._lock = threading.Lock()
        # 切模式作废旧结果。真机遇到过：待命单击的识图 3 秒后才回来，那时已双击进了伴游，
        # 旧答案写上镜片后再没人清，一直挂着。claim(owner) 记下发起时的代数，reset() 换代并清屏，
        # 旧代的 owner 之后再来的 show_fast / show_slow 一律丢掉（stale）。没 claim 过的 owner 不受影响。
        self.gen = 0
        self._owner_gen = {}
        self.last_show_t = 0.0      # 最后一次往镜片写非空文字的时刻（time.monotonic），待命清屏用

    def claim(self, owner):
        with self._lock:
            self._owner_gen[owner] = self.gen
            if len(self._owner_gen) > 200:
                for k in list(self._owner_gen)[:100]:
                    self._owner_gen.pop(k, None)

    def stale(self, owner):
        g = self._owner_gen.get(owner) if owner is not None else None
        return g is not None and g != self.gen

    def reset(self, why=""):
        """换代 + 清掉两区（模式切换 / 待命清屏）。→ 手机回包或 None（本来就空、没发）。"""
        with self._lock:
            self.gen += 1
            had = bool(self.fast or self.slow)
            self.fast, self.slow, self.fast_owner = "", "", None
            if not had:
                return None
            try:
                r = self._send(fast="", slow="")
                log.info("镜片清屏（%s）", why or "换代")
                return r
            except PhoneError as e:
                log.warning("镜片清屏失败：%s", e)
                return {"ok": False, "error": str(e)}

    def zones(self):
        mode = self.c["text_zones"]
        if mode == "on":
            return True
        if mode == "off":
            return False
        return bool(self.phone.caps.get("text_zones"))

    def _send(self, fast=None, slow=None):
        if self.zones():
            payload = {}
            if fast is not None:
                payload["fast"] = fast
            if slow is not None:
                payload["slow"] = slow
        else:
            lines = [x for x in (self.fast, self.slow) if x]
            payload = {"text": "\n".join(lines)}
        return self.phone.text(payload)

    def show_fast(self, text, owner=None, clear_slow=True):
        with self._lock:
            if self.stale(owner):
                log.info("镜片：%s 是切模式之前发起的，结果不上镜（%s）", owner, (text or "")[:30].replace("\n", " / "))
                return {"ok": False, "skipped": "stale"}
            if text:
                self.last_show_t = time.monotonic()
            self.fast = text
            self.fast_owner = owner
            if clear_slow:
                self.slow = ""
            try:
                return self._send(fast=text, slow="" if clear_slow else None)
            except PhoneError as e:
                log.warning("上镜失败：%s", e)
                return {"ok": False, "error": str(e)}

    def show_slow(self, text, owner=None):
        """owner 不是当前快反区的主人就不显示（已经被新的快反覆盖了）。
        跟读滚动提词（KTV，owner = "ktv"）占着镜片时慢思考下区一律不上（别打断主人念稿）。"""
        with self._lock:
            if self.fast_owner == "ktv" and owner != "ktv":
                return {"ok": False, "skipped": "ktv"}
            if owner is not None and owner != self.fast_owner:
                return {"ok": False, "skipped": "superseded"}
            if self.stale(owner):
                return {"ok": False, "skipped": "stale"}
            self.slow = text
            try:
                return self._send(slow=text)
            except PhoneError as e:
                log.warning("上镜（慢区）失败：%s", e)
                return {"ok": False, "error": str(e)}

    def show_raw(self, payload, text="", owner=None, wait_ms=None):
        """原样发一个 /text body（KTV 的老写法 {"text","size"} / roll）。fast 记成镜片上的文字、清掉慢区。
        wait_ms=0：只发不等眼镜回执（GlassPhone 0.6.0 起；只改 roll 的 done / cur 时用）。"""
        with self._lock:
            self.fast, self.fast_owner, self.slow = text, owner, ""
            try:
                return self.phone.text(payload) if wait_ms is None else self.phone.text(payload, wait_ms=wait_ms)
            except PhoneError as e:
                log.warning("上镜（KTV）失败：%s", e)
                return {"ok": False, "error": str(e)}

    def notice(self, text):
        """状态提示（场景模式开/关等），占快反区，清掉慢区。"""
        return self.show_fast(text, owner=None, clear_slow=True)


class LatestPusher:
    """镜片快反区的「最新覆盖」推送器（提词用）：同一时刻最多一个在途的 /text；在途时来的新内容只留最新一份，
    在途那个回来再推最新的，中间的版本直接丢掉（不排队）。和上一次推过的一样就不推。
    每个 owner（一次提词）记下：first_sent（第一次开始推的墙钟）、done（最后一次推完）、final_done（最终版推完）、sends。"""

    def __init__(self, display, clear_slow=False, clock=None):
        import time as _t
        self.display = display
        self.clear_slow = clear_slow
        self.clock = clock or _t.time
        self.cv = threading.Condition()
        self.pending = None           # (text, owner, final)
        self.busy = False
        self.last_text = None
        self.info = {}                # owner → dict
        self.errors = 0

    def push(self, text, owner, final=False):
        with self.cv:
            self.pending = (text, owner, final)
            if not self.busy:
                self.busy = True
                threading.Thread(target=self._drain, name="lens-push", daemon=True).start()

    def _drain(self):
        while True:
            with self.cv:
                item, self.pending = self.pending, None
                if item is None:
                    self.busy = False
                    self.cv.notify_all()
                    return
            text, owner, final = item
            inf = self.info.setdefault(owner, {"sends": 0})
            if text == self.last_text:
                inf["skipped_same"] = inf.get("skipped_same", 0) + 1
                if final:
                    inf.setdefault("final_done", self.clock())
                with self.cv:
                    self.cv.notify_all()
                continue
            t0 = self.clock()
            inf.setdefault("first_sent", t0)
            r = self.display.show_fast(text, owner=owner, clear_slow=self.clear_slow)
            t1 = self.clock()
            ok = not (isinstance(r, dict) and r.get("ok") is False)
            if ok:
                self.last_text = text
            else:
                self.errors += 1
            inf["sends"] += 1
            inf["done"] = t1
            inf["last_ms"] = int((t1 - t0) * 1000)
            inf["text"] = text
            if final:
                inf["final_done"] = t1
            with self.cv:
                self.cv.notify_all()

    def wait_final(self, owner, timeout=3.0):
        """等这个 owner 的最终版推完（或被别人的新内容覆盖掉）。→ info dict 副本。"""
        import time as _t
        end = _t.monotonic() + timeout
        with self.cv:
            while True:
                inf = self.info.get(owner) or {}
                superseded = self.pending is not None and self.pending[1] != owner
                if "final_done" in inf or superseded or (not self.busy and self.pending is None):
                    return dict(inf, superseded=superseded)
                left = end - _t.monotonic()
                if left <= 0:
                    return dict(inf, timeout=True)
                self.cv.wait(left)

    def forget(self, keep=50):
        if len(self.info) > keep:
            for k in list(self.info)[:-keep]:
                self.info.pop(k, None)
