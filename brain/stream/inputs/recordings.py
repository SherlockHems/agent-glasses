"""录音：盯着 <流目录>/recordings/，新录音自动转成文字入流。转写用大脑现成的本机 whisper，声音不出这台电脑。

同名的 .txt 已经在旁边（录音 App 自己转好的），就直接用，不再转。wav 直接读，其他格式要装 ffmpeg。
"""
import os
import queue
import subprocess
import threading

from core.util import log as console

from . import Seen

AUDIO = (".wav", ".m4a", ".mp3", ".aac", ".flac", ".ogg", ".opus")


class Input:
    def __init__(self, c, root):
        self.dir, self.seen = os.path.expanduser(c.get("dir") or os.path.join(root, "recordings")), Seen(root, "recordings")
        self.brain, self.size, self.busy, self.q = c.get("brain"), {}, set(), queue.Queue()
        os.makedirs(self.dir, exist_ok=True)

    def poll(self, now):
        for f in sorted(os.listdir(self.dir)):
            p, (stem, ext) = os.path.join(self.dir, f), os.path.splitext(f)
            if ext.lower() not in AUDIO + (".txt",) or self.seen.get(stem) or stem in self.busy:
                continue
            size = os.path.getsize(p)
            if self.size.get(f) != size or now - os.path.getmtime(p) < 2:       # 还在写
                self.size[f] = size
                continue
            self.busy.add(stem)
            if ext == ".txt":
                with open(p, encoding="utf-8", errors="replace") as fh:
                    self.q.put((stem, fh.read()))
            else:
                threading.Thread(target=self._hear, args=(p, stem), daemon=True).start()
        while not self.q.empty():
            stem, text = self.q.get()
            yield {"src": "录音", "text": f"{stem}：{text.strip()[:6000] or '（没听出内容）'}"}
            self.seen.put(stem, 1)
            self.busy.discard(stem)

    def _hear(self, path, stem):
        try:
            from core.asr import ASR
            pcm = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-f", "s16le", "-ac", "1", "-ar", "16000", "-"],
                                 stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=600).stdout
            a = ASR(self.brain)
            a.engine = "cli"
            self.q.put((stem, "".join(s["text"] for s in a.transcribe_pcm(pcm)["segments"])))
        except Exception as e:  # noqa: BLE001
            console.warning("录音 %s 转不了：%s", os.path.basename(path), e)
            self.q.put((stem, f"（转写失败：{str(e)[:80]}）"))
