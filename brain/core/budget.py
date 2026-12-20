"""每小时模型花费上限（滚动 60 分钟窗口）。

- 按钱记账：Gemini（快反、哨兵、提词，按 QuickReaction.cost() 估算）+ 快模型（core.fastllm.fast_cost，单价没填就是 0）
  合在一本账上，过去 60 分钟累计 ≥ max_usd_per_hour 就算超
- codex：按次数记（订阅额度，不按次付现金），过去 60 分钟 ≥ max_slow_calls_per_hour 就算超
超了只暂停「agent 自己发起的」调用（哨兵、慢思考定时轮）；主人按镜腿照常响应，花费照样记账。
上限 ≤ 0 = 不设上限。
"""
import collections
import threading
import time

HOUR = 3600.0


class Budget:
    def __init__(self, cfg, clock=time.time):
        b = cfg.get("budget") or {}
        self.max_usd = float(b.get("max_usd_per_hour", 1.0) or 0)
        self.max_codex = int(b.get("max_slow_calls_per_hour", 40) or 0)
        self.clock = clock
        self._usd = collections.deque()     # (t, usd, what)
        self._codex = collections.deque()   # (t, what)
        self._lock = threading.Lock()

    def _prune(self, now):
        while self._usd and now - self._usd[0][0] > HOUR:
            self._usd.popleft()
        while self._codex and now - self._codex[0][0] > HOUR:
            self._codex.popleft()

    def add_usd(self, usd, what=""):
        if not usd:
            return
        with self._lock:
            now = self.clock()
            self._usd.append((now, float(usd), what))
            self._prune(now)

    def add_codex(self, what=""):
        with self._lock:
            now = self.clock()
            self._codex.append((now, what))
            self._prune(now)

    def usd_hour(self):
        with self._lock:
            self._prune(self.clock())
            return round(sum(x[1] for x in self._usd), 6)

    def codex_hour(self):
        with self._lock:
            self._prune(self.clock())
            return len(self._codex)

    def usd_ok(self):
        """所有按钱记账的模型（Gemini 快反 / 哨兵 / 提词 + 快模型）合计没到每小时上限。"""
        return self.max_usd <= 0 or self.usd_hour() < self.max_usd

    def gemini_ok(self):            # 旧名字：现在看的是总额（快模型也记在同一本账上）
        return self.usd_ok()

    def codex_ok(self):
        return self.max_codex <= 0 or self.codex_hour() < self.max_codex

    def snapshot(self):
        return {"usd_hour": self.usd_hour(), "max_usd_per_hour": self.max_usd,
                "codex_hour": self.codex_hour(), "max_slow_calls_per_hour": self.max_codex}
