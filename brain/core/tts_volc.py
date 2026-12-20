"""豆包语音合成（火山引擎）：文字 → 16k 单声道 16bit PCM / WAV，支持边合成边吐 PCM 块。可选：没配音色或钥匙时
core/speech.py 自动退回 Mac say。

两条路（官方文档 https://www.volcengine.com/docs/6561/1598757 「HTTP 单向流式-V3」）：
  · http：POST https://openspeech.bytedance.com/api/v3/tts/unidirectional，头 X-Api-Key + X-Api-Resource-Id（seed-tts-2.0 = 2.0 官方音色），
    回包是一串 JSON（每个 data = base64 音频分片；code 20000000 = 结束）。便宜（约 3 元/万字），但要在控制台开通「语音合成 2.0」，
    没开通时回 403 code 45000030「requested resource not granted」。
  · realtime：wss://openspeech.bytedance.com/api/v3/duplex/realtime/dialogue（端到端实时语音），session.create 指定音色 →
    speech_text_buffer.commit 照稿念 → response.output_audio.delta 收 PCM（只收 tts_type=chat_tts_text 那一轮）。
    约 0.45 元/分钟音频，贵 5 倍左右；要装 websockets。会话可以留热（keep_warm_s）：连一次约 0.9 秒，留热后每句只剩
    「commit → 首包」约 0.5 秒。
  route = "auto"：先试 http，一旦回「资源没开通」就记住、本进程以后直接走 realtime。

资源 ID 按音色选（resource_for）：[voice] resource_id 有值 → 配置的 voice_id 用它；否则 S_ / icl_ 开头的复刻音色 → seed-icl-2.0，
其它（官方音色）→ volc_resource（seed-tts-2.0）。两条路都认复刻音色。
合成失败由 speech.py 退回 fallback_voice_id → Mac say。
钥匙由 util.load_key 读（VOLC_SPEECH_API_KEY），不打印、不落盘、不进日志。`proxy` 只对 http 路生效，空 = 直连。
"""
import base64
import http.client
import io
import json
import threading
import time
import urllib.parse
import uuid
import wave

from .util import load_key, log, ssl_context

HTTP_URL = "https://openspeech.bytedance.com/api/v3/tts/unidirectional"
RT_URL = "wss://openspeech.bytedance.com/api/v3/duplex/realtime/dialogue"
RT_MODEL = "1.2.6.1"   # scan-ok: 版本号
RATE = 16000
CODE_OK_END = 20000000
CODE_NOT_GRANTED = 45000030
ICL_RESOURCE = "seed-icl-2.0"
ICL_PREFIXES = ("S_", "icl_")       # 声音复刻音色 ID 的前缀（官方文档 mix_speaker 一节：S_ / icl_ 开头 = 复刻音色）


def is_clone_voice(voice):
    return bool(voice) and str(voice).startswith(ICL_PREFIXES)


class VolcError(Exception):
    """合成失败。code = 火山的错误码（有的话），not_granted = 这条路的服务没开通。"""

    def __init__(self, msg, code=None, status=None, logid=None):
        super().__init__(msg)
        self.code = code
        self.status = status
        self.logid = logid

    @property
    def not_granted(self):
        return self.code == CODE_NOT_GRANTED or "not granted" in str(self)


def pcm_to_wav(pcm, rate=RATE):
    bio = io.BytesIO()
    with wave.open(bio, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return bio.getvalue()


def iter_json_objects(chunks):
    """HTTP 路的回包：一串 JSON 对象（可能按行分，也可能挤在一起、被 chunk 边界切开）→ 逐个 dict。"""
    dec = json.JSONDecoder()
    buf = ""
    pend = b""
    for ch in chunks:
        if not ch:
            continue
        pend += ch
        try:
            buf += pend.decode("utf-8")
            pend = b""
        except UnicodeDecodeError:          # 多字节字被切开：等下一块
            continue
        while True:
            s = buf.lstrip()
            if not s:
                buf = ""
                break
            try:
                obj, end = dec.raw_decode(s)
            except json.JSONDecodeError:
                buf = s
                break
            yield obj
            buf = s[end:]
    if buf.strip():
        raise VolcError(f"回包尾部不是完整 JSON：{buf.strip()[:120]}")


def audio_from_objects(objs):
    """逐个回包对象 → PCM 块（生成器）。非 0 / 非结束码抛 VolcError。"""
    for o in objs:
        hdr = o.get("header") if isinstance(o.get("header"), dict) else None
        code = (hdr or o).get("code")
        msg = (hdr or o).get("message")
        if o.get("data"):
            yield base64.b64decode(o["data"])
        if code not in (None, 0, CODE_OK_END, 3000):
            raise VolcError(f"火山回错 {code} {msg}", code=code)
        if code == CODE_OK_END:
            return


class VolcTTS:
    """豆包语音合成客户端。线程安全（同一时间只合成一句，后来的排队）。

    vcfg = [voice] 配置节：voice_id / speed / volc_route / volc_resource / proxy / keep_warm_s / key_name / key_file。
    """

    def __init__(self, vcfg, key=None):
        self.v = vcfg or {}
        self.voice = self.v.get("voice_id") or ""
        self.speed = int(self.v.get("speed", 0) or 0)                 # -50..100，0 = 正常
        self.route = (self.v.get("volc_route") or "auto").lower()     # auto | http | realtime
        self.resource = self.v.get("volc_resource") or "seed-tts-2.0"     # 官方音色用的资源 ID
        self.resource_id = self.v.get("resource_id") or ""                 # 配置音色专用的资源 ID；空 = 按音色自动选
        self.proxy = self.v.get("proxy") or ""
        self.keep_warm_s = float(self.v.get("keep_warm_s", 60) or 0)
        self.http_url = self.v.get("http_url") or HTTP_URL
        self.rt_url = self.v.get("rt_url") or RT_URL
        self._key = key
        self._lock = threading.Lock()
        self._http_ok = None if self.route == "auto" else (self.route == "http")
        self._rt = None              # _RTSession（留热的实时会话）
        self._hc = None              # http 路留热的 HTTPS 连接（keep-alive；实测建连 TLS 300～740ms，复用后首包省掉这段）
        self._hc_used = 0.0
        self.last = {}               # 最近一句：route / first_ms / total_ms / bytes / logid
        self.stats = {"http": 0, "realtime": 0, "errors": 0}

    # ------------------------------------------------------------ key
    def key(self):
        if not self._key:
            self._key = load_key(self.v.get("key_name") or "VOLC_SPEECH_API_KEY",
                                 self.v.get("key_file"))
        return self._key

    # ------------------------------------------------------------ 对外
    def stream_pcm(self, text, timeout_s=4.0, voice=None, speed=None):
        """边合成边吐 16k PCM 块（生成器）。timeout_s = 等首包 / 两包之间的最长时间。失败抛 VolcError。"""
        text = (text or "").strip()
        if not text:
            raise VolcError("空文本")
        voice = voice or self.voice
        speed = self.speed if speed is None else int(speed)
        with self._lock:
            t0 = time.monotonic()
            self.last = {"route": None, "first_ms": None, "total_ms": None, "bytes": 0, "chars": len(text)}
            route = self._pick_route(voice)
            n = 0
            try:
                if route == "http":
                    try:
                        gen = self._http_stream(text, voice, speed, timeout_s)
                        for b in gen:
                            n = self._note(b, n, t0, "http")
                            yield b
                        self._http_ok = True
                    except VolcError as e:
                        if e.not_granted and self.route == "auto" and n == 0:
                            self._http_ok = False
                            log.warning("豆包语音 http 路没开通（%s），本进程以后走实时接口照稿念", e)
                            route = "realtime"
                        else:
                            raise
                if route == "realtime":
                    for b in self._rt_stream(text, voice, speed, timeout_s):
                        n = self._note(b, n, t0, "realtime")
                        yield b
                if n == 0:
                    raise VolcError("合成完了但一个字节音频都没有")
                self.stats[route] += 1
            except VolcError:
                self.stats["errors"] += 1
                raise
            except Exception as e:  # noqa: BLE001  （网络层异常统一成 VolcError，不带 key）
                self.stats["errors"] += 1
                raise VolcError(f"{type(e).__name__}: {e}") from None
            finally:
                self.last["total_ms"] = int((time.monotonic() - t0) * 1000)
                self.last["voice"] = voice

    def synth_pcm(self, text, timeout_s=4.0, voice=None, speed=None):
        return b"".join(self.stream_pcm(text, timeout_s, voice, speed))

    def synth_wav(self, text, timeout_s=4.0, voice=None, speed=None):
        return pcm_to_wav(self.synth_pcm(text, timeout_s, voice, speed))

    def warm(self):
        """预热：realtime 路提前把会话连好（留热期内第一句省约 0.9 秒）。失败只记 warning。"""
        try:
            if self.route == "auto" and self._http_ok is None:
                self.synth_pcm("嗯", timeout_s=6.0)        # 顺带探 http 路开没开（没开会自动记住、改走 realtime）
                return True
            if self._pick_route(self.voice) != "realtime":
                with self._lock:                            # http 路：先把 HTTPS 连接建好留着
                    c, _ = self._hc_get(6.0)
                    if c.sock is None:
                        c.connect()
                        self._hc_used = time.monotonic()
                return True
            with self._lock:
                self._rt_get(self.voice, self.speed, 6.0)
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("豆包语音预热失败：%s", e)
            return False

    def close(self):
        with self._lock:
            self._hc_drop()
            if self._rt is not None:
                self._rt.close()
                self._rt = None

    def resource_for(self, voice):
        """这个音色该发哪个 X-Api-Resource-Id：配置音色 + resource_id 有值 → resource_id；复刻音色 → seed-icl-2.0；官方 → volc_resource。"""
        if self.resource_id and voice == self.voice:
            return self.resource_id
        return ICL_RESOURCE if is_clone_voice(voice) else self.resource

    # ------------------------------------------------------------ 内部
    def _pick_route(self, voice=None):
        if self.route in ("http", "realtime"):
            return self.route
        return "realtime" if self._http_ok is False else "http"

    def _note(self, b, n, t0, route):
        if n == 0:
            self.last["first_ms"] = int((time.monotonic() - t0) * 1000)
            self.last["route"] = route
        self.last["bytes"] += len(b)
        return n + len(b)

    def _http_conn(self, timeout):
        u = urllib.parse.urlsplit(self.http_url)
        host, port = u.hostname, u.port or (443 if u.scheme == "https" else 80)
        if u.scheme == "https":
            if self.proxy:
                p = urllib.parse.urlsplit(self.proxy)
                c = http.client.HTTPSConnection(p.hostname, p.port or 80, context=ssl_context(), timeout=timeout)
                c.set_tunnel(host, port)
            else:
                c = http.client.HTTPSConnection(host, port, context=ssl_context(), timeout=timeout)
        else:
            c = http.client.HTTPConnection(host, port, timeout=timeout)
        return c, (u.path or "/")

    def _hc_get(self, timeout):
        """留热的 HTTPS 连接（keep-alive）：闲置超过 keep_warm_s 就重建；keep_warm_s = 0 每句新连。"""
        if self._hc is not None and (self.keep_warm_s <= 0 or time.monotonic() - self._hc_used > self.keep_warm_s):
            self._hc_drop()
        if self._hc is None:
            self._hc = self._http_conn(timeout)
        c, path = self._hc
        c.timeout = timeout
        if c.sock is not None:
            c.sock.settimeout(timeout)
        return c, path

    def _hc_drop(self):
        if self._hc is not None:
            try:
                self._hc[0].close()
            except Exception:  # noqa: BLE001
                pass
            self._hc = None

    def _http_stream(self, text, voice, speed, timeout_s):
        body = {"user": {"uid": "agent-glasses"},
                "req_params": {"text": text, "speaker": voice,
                               "audio_params": {"format": "pcm", "sample_rate": RATE, "speech_rate": speed}}}
        for attempt in (1, 2):
            reused = self._hc is not None and self._hc[0].sock is not None
            c, path = self._hc_get(timeout_s)
            try:
                c.request("POST", path, body=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                          headers={"X-Api-Key": self.key(), "X-Api-Resource-Id": self.resource_for(voice),
                                   "X-Api-Request-Id": str(uuid.uuid4()), "Content-Type": "application/json"})
                r = c.getresponse()
            except (http.client.HTTPException, ConnectionError, OSError):
                self._hc_drop()
                if reused and attempt == 1:          # 留热的连接被服务端关了：新连重发一次（还没出声，安全）
                    continue
                raise
            break
        clean = False
        try:
            logid = r.getheader("X-Tt-Logid")
            self.last["logid"] = logid
            self.last["resource"] = self.resource_for(voice)
            if r.status >= 400:
                raw = r.read()[:600]
                code, msg = None, raw.decode("utf-8", "replace")
                try:
                    o = json.loads(raw)
                    h = o.get("header") or o
                    code, msg = h.get("code"), h.get("message")
                except Exception:  # noqa: BLE001
                    pass
                raise VolcError(f"HTTP {r.status} {code} {msg}", code=code, status=r.status, logid=logid)

            def chunks():
                while True:
                    b = r.read1(65536)
                    if not b:
                        return
                    yield b
            yield from audio_from_objects(iter_json_objects(chunks()))
            r.read()                                  # 收完 chunked 结尾，连接才能复用
            clean = not r.will_close
            self._hc_used = time.monotonic()
        finally:
            if not clean:                             # 出错 / 被打断（GeneratorExit）/ 服务端要关：这条连接不再用
                self._hc_drop()

    # ---- realtime
    def _rt_get(self, voice, speed, timeout_s):
        s = self._rt
        if s is not None and (not s.alive() or s.voice != voice or s.speed != speed
                              or (self.keep_warm_s and time.monotonic() - s.last_used > self.keep_warm_s)):
            s.close()
            s = self._rt = None
        if s is None:
            s = _RTSession(self.rt_url, self.key(), voice, speed, max(timeout_s, 5.0), self.keep_warm_s)
            self._rt = s
        return s

    def _rt_stream(self, text, voice, speed, timeout_s):
        for attempt in (1, 2):
            s = self._rt_get(voice, speed, timeout_s)
            got = 0
            try:
                for b in s.speak(text, timeout_s):
                    got += len(b)
                    yield b
            except GeneratorExit:                # 调用方中途不要了（被打断）：会话里还有没收完的音频，关掉，下句重连
                s.close()
                self._rt = None
                raise
            except VolcError:
                s.close()
                self._rt = None
                if got or attempt == 2:
                    raise
                continue                     # 留热的会话被服务端关了：重连一次
            finally:
                if self.keep_warm_s <= 0 and self._rt is not None:
                    self._rt.close()
                    self._rt = None
            if got == 0 and attempt == 1:
                log.warning("豆包实时接口这句没出声（照稿被吞），重念一次")
                continue
            return


class _RTSession:
    """一条实时会话（websockets 同步客户端）。会话期间一直往上送静音帧（接口要求持续有上行音频）。"""

    def __init__(self, url, key, voice, speed, open_timeout, keep_warm_s):
        from websockets.sync.client import connect      # 可选依赖：只有实时接口这条路用（pip install websockets）
        self.voice, self.speed = voice, speed
        self.keep_warm_s = keep_warm_s
        self.last_used = time.monotonic()
        t0 = time.monotonic()
        try:
            self.ws = connect(url, additional_headers={"X-Api-Key": key, "X-Api-Connect-Id": str(uuid.uuid4())},
                              open_timeout=open_timeout, max_size=None, proxy=None,
                              ssl=ssl_context() if url.startswith("wss") else None)
        except Exception as e:  # noqa: BLE001
            raise VolcError(f"实时接口连不上：{type(e).__name__}: {e}") from None
        self._closed = False
        self._send({"type": "session.create", "session": {
            "model": RT_MODEL, "instructions": "你是朗读员，只照稿朗读，不说别的。",
            "audio": {"input": {"format": {"type": "pcm", "rate": 16000}},
                      "output": {"format": {"type": "pcm_s16le", "rate": RATE}, "voice": voice, "speed": speed}}},
            "extension": {"asr": {}, "tts": {}, "dialog": {"extra": {"strict_audit": True}}}})
        while True:
            ev = self._recv(open_timeout)
            t = ev.get("type")
            if t == "session.created":
                break
            if t == "error":
                self.close()
                raise VolcError(f"实时会话建立失败：{json.dumps(ev, ensure_ascii=False)[:300]}",
                                code=(ev.get("error") or {}).get("code") if isinstance(ev.get("error"), dict) else None)
        self.connect_ms = int((time.monotonic() - t0) * 1000)
        self._feeder = threading.Thread(target=self._feed, name="volc-silence", daemon=True)
        self._feeder.start()

    def alive(self):
        return not self._closed

    def _send(self, o):
        self.ws.send(json.dumps(o, ensure_ascii=False))

    def _recv(self, timeout):
        try:
            return json.loads(self.ws.recv(timeout=timeout))
        except TimeoutError:
            raise VolcError(f"实时接口 {timeout:.1f} 秒没回音") from None
        except Exception as e:  # noqa: BLE001
            self._closed = True
            raise VolcError(f"实时接口断了：{type(e).__name__}: {e}") from None

    def _feed(self):
        sil = base64.b64encode(b"\x00" * 640).decode()     # 20ms 静音
        while not self._closed:
            if self.keep_warm_s and time.monotonic() - self.last_used > self.keep_warm_s + 5:
                self.close()                               # 留热到期：自己关，省钱
                return
            try:
                self._send({"type": "input_audio_buffer.append", "audio": sil})
            except Exception:  # noqa: BLE001
                self._closed = True
                return
            time.sleep(0.02)

    def speak(self, text, timeout_s):
        """照稿念一句：逐块吐 PCM。"""
        if self._closed:
            raise VolcError("实时会话已关")
        self.last_used = time.monotonic()
        try:
            self._send({"type": "speech_text_buffer.commit", "text": text})
        except Exception as e:  # noqa: BLE001
            self._closed = True
            raise VolcError(f"实时接口发不出去：{type(e).__name__}: {e}") from None
        script = False
        got = 0
        deadline = time.monotonic() + max(15.0, timeout_s + 0.5 * len(text))    # 整句总上限（按字数放宽）
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise VolcError("实时接口整句超时")
            ev = self._recv(min(timeout_s, left))
            t = ev.get("type")
            if t == "response.output_audio.started":
                script = ev.get("tts_type") == "chat_tts_text"
            elif t == "response.output_audio.delta" and script:
                b = base64.b64decode(ev.get("delta") or "")
                if b:
                    got += len(b)
                    self.last_used = time.monotonic()
                    yield b
            elif t == "error":
                raise VolcError(f"实时接口回错：{json.dumps(ev, ensure_ascii=False)[:300]}")
            elif t == "response.done" and (got or not script):
                self.last_used = time.monotonic()
                return

    def close(self):
        if getattr(self, "_shut", False):
            return
        self._shut = True
        self._closed = True
        try:
            self._send({"type": "session.close"})
        except Exception:  # noqa: BLE001
            pass
        try:
            self.ws.close()
        except Exception:  # noqa: BLE001
            pass
