"""本机转写：whisper.cpp large-v3-turbo + silero VAD。

引擎（config asr.engine）：
- server（默认）：brain 启动时拉起常驻 whisper-server，模型只加载一次。实测 60 秒音频 2.8 秒
- cli：每次起 whisper-cli，同一段 4.6 秒（多出约 1.8 秒是加载模型和 Metal 初始化）
- faster_whisper：CPU，medium 同一段 10.3 秒，只留作对比
server 起不来或请求失败时，自动退到 cli。

排队：一台 whisper-server 同一时刻只转一段，大脑里同一个 ASR 对象也是一把锁。场景 L0 逐句转写（提词靠它）
优先级最高（priority=0）：排队时插到主人声道另转（2）和按镜腿的 60 秒（1）前面；正在转的那段打断不了。
另可起第二台 whisper-server（asr.aux_server_port，run.py 起停）专转主人声道和按镜腿的 60 秒，L0 那台就不会被长活挡住；
第二台没起来 / 挂了就自动退回主那台（fallback），不退 cli。

送进转写前先把峰值放大到约 -3 dBFS（眼镜 MIC 源电平低，不放大会胡编），转写后按「幻听词」黑名单删段。
"""
import heapq
import json
import re
import os
import subprocess
import tempfile
import threading
import time
import urllib.request
import uuid

from . import audio as au
from .util import log

_LOCAL = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _multipart(fields, files):
    boundary = "----brain" + uuid.uuid4().hex
    out = bytearray()
    for k, v in fields.items():
        out += f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode()
    for k, (fname, data, ctype) in files.items():
        out += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"; filename=\"{fname}\"\r\n"
                f"Content-Type: {ctype}\r\n\r\n").encode()
        out += data + b"\r\n"
    out += f"--{boundary}--\r\n".encode()
    return bytes(out), f"multipart/form-data; boundary={boundary}"


def filter_segments(segs, hard, soft):
    """删幻听段：含 hard 词整段删；soft 词只在这段基本就是那句客套话时删；连续重复超过 2 次的删。"""
    kept, dropped = [], []
    last, rep = None, 0
    for s in segs:
        t = (s.get("text") or "").strip()
        bare = t.strip(" 。，,.!！?？~～…、\"'“”")
        reason = None
        if not bare:
            reason = "空"
        elif any(w in t for w in hard):
            reason = "幻听词"
        else:
            for w in soft:
                if w in bare and len(bare) <= len(w) + 4:
                    reason = "客套幻听"
                    break
        if reason is None and (s.get("no_speech_prob") or 0) > 0.8 and (s.get("avg_logprob") or 0) < -1.0:
            reason = "低置信静音"
        if reason is None:
            rep = rep + 1 if bare == last else 0
            last = bare
            if rep >= 2:
                reason = "重复"
        if reason:
            dropped.append(dict(s, drop=reason))
        else:
            kept.append(dict(s, text=t))
    return kept, dropped


class PrioLock:
    """优先级锁：数字小的先拿到；同优先级先来先得。拿锁时返回等了多少毫秒。"""

    def __init__(self):
        self._cv = threading.Condition()
        self._busy = False
        self._q = []
        self._n = 0

    def acquire(self, prio=1):
        t0 = time.perf_counter()
        with self._cv:
            self._n += 1
            me = (prio, self._n)
            heapq.heappush(self._q, me)
            while self._busy or self._q[0] != me:
                self._cv.wait()
            heapq.heappop(self._q)
            self._busy = True
        return int((time.perf_counter() - t0) * 1000)

    def release(self):
        with self._cv:
            self._busy = False
            self._cv.notify_all()

    def waiting(self):
        with self._cv:
            return len(self._q)


class ASR:
    def __init__(self, cfg, port=None, name="main"):
        self.c = cfg["asr"]
        self.engine = self.c["engine"]
        self.proc = None
        self.port = int(port or self.c["server_port"])
        self.name = name
        self.server_ok = False
        self._fw = None
        self._lock = PrioLock()
        self.fallback = None          # 第二台（aux）没起来 / 挂了：整段交给主那台转（不退 cli）
        self._starting = False

    # ------------------------------------------------------------ 常驻 whisper-server
    def _server_alive(self):
        try:
            with _LOCAL.open(f"http://127.0.0.1:{self.port}/", timeout=2) as r:
                return r.status == 200 and b"hisper" in r.read(4096)
        except Exception:
            return False

    def start(self):
        if self.engine != "server":
            return
        if self._server_alive():
            log.info("whisper-server 已在 127.0.0.1:%d 跑着，直接复用", self.port)
            self.server_ok = True
            return
        c = self.c
        cmd = [c["whisper_server"], "-m", c["model"], "-l", c["language"], "-t", str(c["threads"]),
               "--host", "127.0.0.1", "--port", str(self.port)]
        if c.get("vad_model") and os.path.exists(c["vad_model"]):
            cmd += ["--vad", "-vm", c["vad_model"]]
        if int(c.get("beam_size", 1)) <= 1:
            cmd += ["-bs", "1", "-bo", "1"]
        t0 = time.time()
        logf = open(os.path.join(tempfile.gettempdir(), f"brain-whisper-server-{self.port}.log"), "ab")
        self.proc = subprocess.Popen(cmd, stdout=logf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        for _ in range(120):
            if self.proc.poll() is not None:
                break
            if self._server_alive():
                self.server_ok = True
                log.info("whisper-server%s 起好了（%.1f 秒，端口 %d）", "（第二台：主人声道 / 按镜腿）" if self.name == "aux" else "",
                         time.time() - t0, self.port)
                self._health_check()
                return
            time.sleep(0.25)
        log.warning("whisper-server 没起来，转写退到 whisper-cli（日志 %s）", logf.name)
        self.stop()

    def _health_check(self):
        """拿一句合成人声转一次，确认 server 真能出字；不行就退到 cli。没有 say 的系统跳过这步。"""
        p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "state", "warmup.wav")
        if not os.path.exists(p):
            if not os.path.exists("/usr/bin/say"):
                return
            os.makedirs(os.path.dirname(p), exist_ok=True)
            subprocess.run(["/usr/bin/say", "-v", "Tingting", "-o", p, "--file-format=WAVE", "--data-format=LEI16@16000",
                            "今天天气不错，我们出去走走。"], capture_output=True, timeout=30)
            if not os.path.exists(p):
                return
        t0 = time.time()
        try:
            with open(p, "rb") as f:
                segs = self._via_server(f.read())
            txt = "".join(s["text"] for s in segs).strip()
            log.info("whisper-server 自检 %.1f 秒：%s", time.time() - t0, txt[:40] or "（空）")
            if not txt:
                raise RuntimeError("自检没转出字")
        except Exception as e:
            log.warning("whisper-server 自检失败（%s），转写退到 whisper-cli", e)
            self.server_ok = False

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None

    def _via_server(self, wav, audio_ctx=None, prompt=None, no_fallback=False):
        fields = {"response_format": "verbose_json", "language": self.c["language"]}
        if no_fallback:
            fields["temperature_inc"] = "0"
        if audio_ctx:
            fields["audio_ctx"] = int(audio_ctx)
        if prompt:
            fields["prompt"] = prompt
        body, ctype = _multipart(fields, {"file": ("a.wav", wav, "audio/wav")})
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/inference", data=body, method="POST",
                                     headers={"Content-Type": ctype})
        with _LOCAL.open(req, timeout=self.c["timeout_s"]) as r:
            d = json.loads(r.read().decode("utf-8"))
        if "error" in d and "segments" not in d:
            raise RuntimeError(d["error"])
        return [{"start": round(float(s.get("start", 0)), 2), "end": round(float(s.get("end", 0)), 2),
                 "text": s.get("text", ""), "avg_logprob": s.get("avg_logprob"), "no_speech_prob": s.get("no_speech_prob")}
                for s in d.get("segments") or []]

    def _via_cli(self, wav, audio_ctx=None, prompt=None):
        c = self.c
        with tempfile.TemporaryDirectory(prefix="brain-asr-") as td:
            f = os.path.join(td, "a.wav")
            with open(f, "wb") as fh:
                fh.write(wav)
            cmd = [c["whisper_cli"], "-m", c["model"], "-l", c["language"], "-f", f, "-oj", "-of",
                   os.path.join(td, "out"), "-np", "-t", str(c["threads"])]
            if c.get("vad_model") and os.path.exists(c["vad_model"]):
                cmd += ["--vad", "-vm", c["vad_model"]]
            if int(c.get("beam_size", 1)) <= 1:
                cmd += ["-bs", "1", "-bo", "1"]
            if audio_ctx:
                cmd += ["-ac", str(int(audio_ctx))]
            if prompt:
                cmd += ["--prompt", prompt]
            subprocess.run(cmd, capture_output=True, timeout=c["timeout_s"], check=True)
            with open(os.path.join(td, "out.json"), encoding="utf-8") as fh:
                d = json.load(fh)
        return [{"start": s["offsets"]["from"] / 1000, "end": s["offsets"]["to"] / 1000, "text": s.get("text", "")}
                for s in d.get("transcription") or []]

    def _via_fw(self, wav):
        if self._fw is None:
            from faster_whisper import WhisperModel  # 可选依赖
            self._fw = WhisperModel(self.c["faster_whisper_model"], device="cpu", compute_type="int8")
        with tempfile.NamedTemporaryFile(suffix=".wav") as fh:
            fh.write(wav)
            fh.flush()
            segs, _ = self._fw.transcribe(fh.name, language=self.c["language"], vad_filter=True, beam_size=1)
            return [{"start": s.start, "end": s.end, "text": s.text, "avg_logprob": s.avg_logprob,
                     "no_speech_prob": s.no_speech_prob} for s in segs]

    # ------------------------------------------------------------ 对外
    def start_async(self):
        """第二台在后台线程里起（加载模型几秒），起好之前的活都交给 fallback。"""
        if self._starting:
            return
        self._starting = True

        def run():
            try:
                self.start()
            finally:
                self._starting = False
        threading.Thread(target=run, name=f"asr-{self.name}-start", daemon=True).start()

    def transcribe_pcm(self, pcm, rate=16000, audio_ctx=None, prompt=None, priority=1, no_fallback=False):
        """返回 dict：segments（已过滤）、dropped、engine、gain、peak_dbfs、ms、asr_ms（server 本身）、queue_ms（排队）。
        audio_ctx：whisper 的音频上下文（帧数，1500 = 30 秒）；L0 短句给 512 快约 3 倍（asr.l0_audio_ctx），按镜腿的 60 秒照旧不给。
        prompt：whisper 的引导文字（asr.l0_prompt / owner_prompt），短句靠它认对简体、标点和口令词。
        priority：0 = 场景 L0（提词等着），1 = 默认 / 按镜腿，2 = 主人声道另转；排队时小的先转。
        no_fallback：不做温度回退重解（渐进转写的半句话常被判「没把握」，whisper 会换温度重解最多 5 遍，
        一次 0.6 秒变 4～5 秒、还占着 GPU 让截句排队；半句转错无所谓，下一次会再转）。"""
        c = self.c
        if self.fallback is not None and self.engine == "server":
            if not self.server_ok or not self._server_alive():
                if self.server_ok:
                    log.warning("第二台 whisper-server（端口 %d）不在了，先交给主那台，后台重拉", self.port)
                    self.server_ok = False
                if not self._starting and time.time() - getattr(self, "_restart_at", 0) > 60:
                    self._restart_at = time.time()
                    self.stop()
                    self.start_async()
                out = self.fallback.transcribe_pcm(pcm, rate, audio_ctx=audio_ctx, prompt=prompt, priority=priority,
                                                   no_fallback=no_fallback)
                out["via"] = "fallback"
                return out
        out = {"segments": [], "dropped": [], "engine": None, "gain": 1.0, "seconds": round(au.seconds(pcm, rate), 2)}
        t0 = time.perf_counter()
        norm, gain, pk = au.normalize_peak(pcm, c["target_peak_dbfs"], c["max_gain"])
        out.update(gain=round(gain, 2), peak_dbfs=round(pk, 1), normalize_ms=int((time.perf_counter() - t0) * 1000))
        if pk < c["silence_peak_dbfs"]:
            out["engine"] = "skip-silence"
            return out
        wav = au.pcm_to_wav(norm, rate)
        segs, engine = None, self.engine
        out["queue_ms"] = self._lock.acquire(priority)
        try:
            t1 = time.perf_counter()
            if engine == "server" and self.fallback is not None and not self._server_alive():
                self.server_ok = False
                engine = "fallback"                 # 第二台不在了：交给主那台，下次调用时后台重拉
            elif engine == "server" and not self._server_alive():
                # 复用的 server 可能随别的进程一起退出了（重启大脑时新进程复用了旧进程的 server，旧进程一停 server 就没了）
                # 每 30 秒最多重拉一次，避免 server 真起不来时每次转写都卡在启动上
                if time.time() - getattr(self, "_restart_at", 0) > 30:
                    self._restart_at = time.time()
                    log.warning("whisper-server 不在了，重新拉起")
                    self.server_ok = False
                    self.stop()
                    self.start()
            if engine == "server" and self.server_ok:
                try:
                    segs = self._via_server(wav, audio_ctx, prompt, no_fallback=no_fallback)
                except Exception as e:
                    self.server_ok = self._server_alive()
                    if self.fallback is not None:
                        log.warning("第二台 whisper-server 转写失败，交给主那台：%s", e)
                        engine = "fallback"
                    else:
                        log.warning("whisper-server 转写失败，退到 cli：%s", e)
            if engine == "fallback":
                pass
            elif segs is None and engine == "faster_whisper":
                try:
                    segs = self._via_fw(wav)
                except Exception as e:
                    log.warning("faster_whisper 失败，退到 cli：%s", e)
            if segs is None and engine != "fallback":
                engine = "cli"
                segs = self._via_cli(wav, audio_ctx, prompt)
            out["asr_ms"] = int((time.perf_counter() - t1) * 1000)
        finally:
            self._lock.release()
        if engine == "fallback":
            out = self.fallback.transcribe_pcm(pcm, rate, audio_ctx=audio_ctx, prompt=prompt, priority=priority,
                                               no_fallback=no_fallback)
            out["via"] = "fallback"
            return out
        out["via"] = self.name
        kept, dropped = filter_segments(segs, c["hallucination_hard"], c["hallucination_soft"])
        out.update(segments=kept, dropped=dropped, engine=engine)
        return out


def label_speakers(segments, owner_pcm, rate=16000, threshold_dbfs=-42.0, offset_s=0.0, min_ratio=0.3):
    """主人声道这段时间有能量 → 「我」，否则「对方」。

    按 100ms 一帧算主人声道 RMS，高于阈值的帧占这句的比例 ≥ min_ratio 就算「我」。
    owner_pcm 和全场音频按「结尾对齐」，offset_s = 全场起点到主人声道起点的秒数。
    真机主人声道（CXR-L 骨传导门控）：本人说话 -22～-28 dBFS，别人 -50～-110 dBFS，阈值 -42 两边都有余量。
    """
    if not owner_pcm:
        for s in segments:
            s["speaker"] = "?"
        return segments
    frame = rate // 10
    olen = len(owner_pcm) / (2.0 * rate)
    for s in segments:
        a, b = s["start"] - offset_s, s["end"] - offset_s
        if b - a < 0.2 or b > olen:
            # 极短段（whisper 的 0.1 秒尾巴）或落到主人声道末尾外的段，窗口补够 0.2 秒并夹回主人声道里再算，
            # 不再因为取不到两帧就标「?」（主人声道在手，「?」只留给真没有主人声道的情况）
            b = min(max(b, a + 0.2), olen)
            a = max(0.0, min(a, b - 0.2))
        chunk = au.slice_seconds(owner_pcm, a, b, rate)
        n = len(chunk) // (2 * frame)
        if n < 2:
            s["speaker"] = "对方"            # 主人声道总共不到 0.2 秒、算不出：按「主人声道没声音」的规则兜底成对方
            continue
        levels = [au.rms_dbfs(chunk[i * 2 * frame:(i + 1) * 2 * frame]) for i in range(n)]
        ratio = sum(1 for lv in levels if lv >= threshold_dbfs) / n
        s["owner_ratio"] = round(ratio, 2)
        s["owner_dbfs"] = round(max(levels), 1)
        s["speaker"] = "我" if ratio >= min_ratio else "对方"
    return segments


def _repetitive(text, min_unit=1, max_unit=6, min_reps=6, min_len=10):
    """whisper 复读幻听（「我我我我我我我我我我…」「好的好的好的好的好的好的…」）：某个短片段连续重复 ≥ min_reps 次、
    占了七成以上、整句至少 min_len 字。真人说的「对对对对」「这个这个」不算。"""
    t = re.sub(r"[\s，,。.!！?？、~～…]", "", text or "")
    if len(t) < max(min_len, min_unit * min_reps):
        return False
    for u in range(min_unit, max_unit + 1):
        for i in range(0, min(u, len(t))):
            m = re.search(r"((.{%d})\2{%d,})" % (u, min_reps - 1), t[i:])
            if m and len(m.group(1)) >= 0.7 * len(t):
                return True
    return False


_DEDUP_RE = re.compile(r"[\s。，,.!！?？~～…、\"'“”：:；;()\[\]【】]")


def l0_dedup(segs, dur_s, tail_s=0.3, min_overlap_chars=4):
    """断句后一句话内部的鬼段：whisper 偶尔在正常段后面再吐一个 0.1 秒、文字完全相同的尾巴段。
    - 段时间夹到 [0, dur_s]；整段落在本句音频之外的丢掉（「出界」）；
    - 不到 tail_s 秒、又落在本句音频最后 tail_s 秒里、还有 ≥ 3 个字的段丢掉（「尾巴」：句尾只有 0.2 秒补白，
      0.3 秒说不出 3 个字；一两个字的短尾巴（真的「好」「嗯」）照留，提词本来就不判 4 字以下）；
    - 文字跟本句前面某段相同、或被它包含（≥ min_overlap_chars 字）的丢掉（「重复」）；反过来新段包含了前面那段，
      丢前面那段、新段起点提到前面那段的起点。
    → (kept, dropped)"""
    kept, dropped = [], []
    for s in segs:
        s = dict(s)
        st, en = float(s.get("start") or 0.0), float(s.get("end") or 0.0)
        if dur_s and dur_s > 0:
            if st >= dur_s:
                dropped.append(dict(s, drop="出界"))
                continue
            st, en = max(0.0, st), min(max(en, st), dur_s)
            s["start"], s["end"] = round(st, 2), round(en, 2)
            if en - st < tail_s and st >= dur_s - tail_s and len(_DEDUP_RE.sub("", s.get("text") or "")) >= 3:
                dropped.append(dict(s, drop="尾巴"))
                continue
        key = _DEDUP_RE.sub("", s.get("text") or "").lower()
        done = False
        for i, k in enumerate(kept):
            pk = _DEDUP_RE.sub("", k.get("text") or "").lower()
            if not key or not pk:
                continue
            if key == pk or (len(key) >= min_overlap_chars and key in pk):
                dropped.append(dict(s, drop="重复"))
                done = True
                break
            if len(pk) >= min_overlap_chars and pk in key:
                s["start"] = round(min(st, float(k.get("start") or 0.0)), 2)
                dropped.append(dict(k, drop="重复"))
                kept[i] = s                      # 原位替换，句内顺序不乱
                done = True
                break
        if not done:
            kept.append(s)
    return kept, dropped


def l0_filter(segs, drop_contains=(), drop_exact=()):
    """场景 L0 的额外幻听过滤（在 filter_segments 之后）：10 秒小块里 whisper 更爱编「谢谢观看」「(音乐)」这类句子。
    → (kept, dropped)"""
    exact = {re.sub(r"[\s。，,.!！?？~～…、\"'“”()\[\]【】]", "", w).lower() for w in drop_exact}
    kept, dropped = [], []
    for s in segs:
        t = (s.get("text") or "").strip()
        key = re.sub(r"[\s。，,.!！?？~～…、\"'“”()\[\]【】]", "", t).lower()
        reason = None
        if not key:
            reason = "空"
        elif key in exact:
            reason = "L0 幻听句"
        elif any(w and w in t for w in drop_contains):
            reason = "L0 幻听词"
        elif _repetitive(t):
            reason = "复读"
        if reason:
            dropped.append(dict(s, drop=reason))
        else:
            kept.append(s)
    return kept, dropped
