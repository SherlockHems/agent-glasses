"""嘴：镜片上一行字，或者耳边一句话。接着眼镜就真的送过去，没接就只记账，浏览器里照样看得到。

镜片走手机的 /text（同现成的提词），同时抄一份给 hud_mirror；耳边走 core/speech.py 的朗读。
"""
import os
import threading

from core.util import clip_width, log as console

from .log import hm


class Mouth:
    def __init__(self, grants, log, phone=None, mirror=None, voice=None, hold_s=20):
        self.g, self.log, self.phone, self.mirror, self.voice, self.hold_s = grants["say"], log, phone, mirror, voice, hold_s
        self.clear_at = None

    def say(self, to, text):
        text = " ".join((text or "").split())
        if not text:
            return None
        now = self.log.clock.now()
        if not self.g[to]:
            return self.log.add("want", do="say_" + to, text=text, why="这个出口关着")
        if to == "ear" and sum(1 for t in self.log.state.ear_t if now - t < 3600) >= self.g["ear_per_hour"]:
            return self.log.add("want", do="say_ear", text=text, why="这一小时出声的次数用完了")
        if to == "lens":
            self._lens(clip_width(text, 36))
            self.clear_at = now + self.hold_s
        rec = self.log.add("say", to=to, text=text, glasses=bool(self.phone))
        if to == "ear" and self.phone:
            from core import speech
            threading.Thread(target=speech.say, args=(self.phone, text, self.voice), daemon=True).start()
        return rec

    def tick(self, now):
        if self.clear_at and now >= self.clear_at:
            self.clear_at = None
            self._lens("")

    def _lens(self, text):
        if self.mirror and self.mirror.on():
            self.mirror.post("/text", {"text": text, "size": "24sp"})
        if self.phone:
            threading.Thread(target=self._send, args=(text,), daemon=True).start()

    def _send(self, text):
        try:
            self.phone.text({"text": text, "size": "24sp"})
        except Exception as e:  # noqa: BLE001  镜片送不到不该影响它接着想
            console.info("镜片没送到：%s", e)


class Journal:
    """每天一份流水账，给人看的。"""

    def __init__(self, root):
        self.dir = os.path.join(root, "journal")
        os.makedirs(self.dir, exist_ok=True)

    def line(self, rec, text):
        with open(os.path.join(self.dir, rec["at"][:10] + ".md"), "a", encoding="utf-8") as f:
            f.write(f"- {hm(rec['t'])} {text}\n")
