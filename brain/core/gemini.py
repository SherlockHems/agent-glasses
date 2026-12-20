"""Gemini REST 客户端（标准库）。[gemini] proxy 空 = 直连；钥匙由 util.load_key 读，不打印。"""
import base64
import errno
import http.client
import json
import select
import ssl
import threading
import time
import urllib.parse
import urllib.error
import urllib.request

from .util import load_key, log, ssl_context

FAST_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "why": {"type": "STRING", "description": "内部理由，一两句，不上镜"},
        "show": {"type": "ARRAY", "items": {"type": "STRING"}, "description": "镜片文字，0~2 行，每行≤16 个汉字；没把握就空数组"},
        "say": {"type": "STRING", "description": "要朗读的一句话，可空字符串"},
    },
    "required": ["why", "show", "say"],
    "propertyOrdering": ["why", "show", "say"],
}


class GeminiError(Exception):
    pass


def is_conn_drop(e):
    """连接被对面 / 代理掐断这一类（值得换一条新连接马上重试一次）：连接重置、对面没回就关、SSL EOF、管道断。
    超时不算（再等一遍代价太大），HTTP 错误码也不算。真机见过两个模型 2 毫秒内先后报
    「Remote end closed connection without response」和「SSL: UNEXPECTED_EOF_WHILE_READING」。"""
    if isinstance(e, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, http.client.RemoteDisconnected,
                      http.client.IncompleteRead, ssl.SSLEOFError, ssl.SSLZeroReturnError)):
        return True
    if isinstance(e, ssl.SSLError) and "EOF" in str(e).upper():
        return True
    if isinstance(e, OSError) and getattr(e, "errno", None) in (errno.ECONNRESET, errno.ECONNABORTED, errno.EPIPE):
        return True
    return False


def _sock_dead(c):
    """空闲长连接还能不能用：socket 可读 = 对面已经发了 FIN / close_notify（空闲的 HTTP 连接本不该有数据），算死。"""
    sock = getattr(c, "sock", None)
    if sock is None:
        return True
    try:
        if isinstance(sock, ssl.SSLSocket) and sock.pending():
            return True
        r, _, _ = select.select([sock], [], [], 0)
        return bool(r)
    except (OSError, ValueError):
        return True


def thinking_config(spec):
    """config 里的 thinking：minimal / low / medium / high → thinkingLevel；off → thinkingBudget=0；空 → 模型默认。"""
    spec = (spec or "").strip().lower()
    if not spec or spec == "default":
        return None
    if spec in ("off", "0", "none"):
        return {"thinkingBudget": 0}
    if spec.isdigit():
        return {"thinkingBudget": int(spec)}
    return {"thinkingLevel": spec}


class Gemini:
    def __init__(self, cfg):
        g = cfg["gemini"]
        self.endpoint = g["endpoint"].rstrip("/")
        self._key = load_key(g["key_name"], g["key_file"])
        handlers = [urllib.request.HTTPSHandler(context=ssl_context())]
        handlers.append(urllib.request.ProxyHandler({"https": g["proxy"]} if g.get("proxy") else {}))   # {} = 不读系统代理
        self.opener = urllib.request.build_opener(*handlers)
        self._no_thinking = set()   # 不认 thinkingConfig 的模型
        self._thinking_override = {}
        self._no_mediares = set()
        self.proxy = g.get("proxy") or ""
        self.keepalive_idle_s = float(g.get("keepalive_idle_s", 20))   # 空闲超过这么久的长连接不再用（防对面 / 代理已关）
        self._pool = []             # 流式用的空闲长连接 [(conn, 归还时刻)]
        self._pool_lock = threading.Lock()
        self._warming = False
        self.retry_backoff_s = float(g.get("retry_backoff_s", 0.25))   # 连接被掐断后，隔这么久换新连接重试同一模型一次
        import collections
        self.stats = collections.Counter()

    def _post(self, model, body, timeout):
        req = urllib.request.Request(f"{self.endpoint}/models/{model}:generateContent",
                                     data=json.dumps(body, ensure_ascii=False).encode("utf-8"), method="POST",
                                     headers={"Content-Type": "application/json", "x-goog-api-key": self._key})
        try:
            with self.opener.open(req, timeout=timeout) as r:
                return 200, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            try:
                return e.code, json.loads(raw)
            except ValueError:
                return e.code, {"error": {"message": raw[:500]}}
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise GeminiError(f"{model} 连不上：{getattr(e, 'reason', e)}")

    def generate_json(self, model, system, text, image=None, schema=None, temperature=0.3, max_tokens=600,
                      thinking_level=None, media_resolution=None, timeout=25):
        """返回 dict：obj（解析后的 JSON）、raw、usage、model、ms、attempts。"""
        parts = []
        if image:
            parts.append({"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(image).decode()}})
        parts.append({"text": text})
        gen = {"responseMimeType": "application/json", "temperature": temperature, "maxOutputTokens": max_tokens}
        if schema:
            gen["responseSchema"] = schema
        tc = thinking_config(self._thinking_override.get(model, thinking_level))
        if tc and model not in self._no_thinking:
            gen["thinkingConfig"] = tc
        if media_resolution and image and model not in self._no_mediares:
            gen["mediaResolution"] = media_resolution
        body = {"contents": [{"role": "user", "parts": parts}], "generationConfig": gen}
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        attempts = 0
        t0 = time.perf_counter()
        while True:
            attempts += 1
            st, d = self._post(model, body, timeout)
            if st == 400 and attempts <= 2:
                msg = json.dumps(d.get("error", {}), ensure_ascii=False)
                if "thinking" in msg.lower() and "thinkingConfig" in gen:
                    # 例：3.7/3.8 Flash 不认 MINIMAL → 退到 thinkingBudget=0（实测 3.8 Flash 仍会想约 60 token，3.3 秒）
                    if gen["thinkingConfig"].get("thinkingBudget") != 0:
                        log.info("%s 不认 %s，改用 thinkingBudget=0 重试", model, gen["thinkingConfig"])
                        self._thinking_override[model] = "off"
                        gen["thinkingConfig"] = {"thinkingBudget": 0}
                    else:
                        log.info("%s 不认 thinkingConfig，去掉重试", model)
                        self._no_thinking.add(model)
                        gen.pop("thinkingConfig", None)
                    continue
                if "media" in msg.lower() and "mediaResolution" in gen:
                    log.info("%s 不认 mediaResolution，去掉重试", model)
                    self._no_mediares.add(model)
                    gen.pop("mediaResolution", None)
                    continue
            break
        ms = int((time.perf_counter() - t0) * 1000)
        if st != 200:
            raise GeminiError(f"{model} HTTP {st}：{(d.get('error') or {}).get('message', '')[:300]}")
        cands = d.get("candidates") or []
        if not cands:
            raise GeminiError(f"{model} 没有候选（{json.dumps(d.get('promptFeedback', {}), ensure_ascii=False)[:200]}）")
        raw = "".join(p.get("text", "") for p in (cands[0].get("content") or {}).get("parts", []) if not p.get("thought"))
        try:
            obj = json.loads(raw)
        except ValueError:
            s, e = raw.find("{"), raw.rfind("}")
            if s < 0 or e <= s:
                raise GeminiError(f"{model} 回的不是 JSON：{raw[:200]}")
            obj = json.loads(raw[s:e + 1])
        return {"obj": obj, "raw": raw, "usage": d.get("usageMetadata", {}), "model": d.get("modelVersion") or model,
                "ms": ms, "attempts": attempts, "finish": cands[0].get("finishReason")}

    # ------------------------------------------------------------ 流式（提词用）：长连接
    def _new_conn(self, timeout):
        u = urllib.parse.urlsplit(self.endpoint)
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
        c.connect()
        return c

    def _take_conn(self, timeout, fresh=False):
        """→ (conn, reused)。空闲太久（keepalive_idle_s）或对面已经关了的连接扔掉；fresh=True 一律新建。"""
        now = time.monotonic()
        with self._pool_lock:
            while self._pool and not fresh:
                c, t = self._pool.pop()
                if now - t <= self.keepalive_idle_s and not _sock_dead(c):
                    c.timeout = timeout
                    if c.sock is not None:
                        c.sock.settimeout(timeout)
                    return c, True
                self.stats["pool_stale"] += 1
                try:
                    c.close()
                except Exception:  # noqa: BLE001
                    pass
        return self._new_conn(timeout), False

    def _drop_pool(self):
        """一条连接被掐断了：池子里别的空闲连接大概率也是同一条代理线路上的，一起扔掉。"""
        with self._pool_lock:
            pool, self._pool = self._pool, []
        for c, _ in pool:
            try:
                c.close()
            except Exception:  # noqa: BLE001
                pass

    def _give_back(self, c):
        with self._pool_lock:
            if len(self._pool) < 3:
                self._pool.append((c, time.monotonic()))
                return
        c.close()

    def warm(self, timeout=8):
        """预先建好一条到 Gemini 的长连接（TCP + 代理 CONNECT + TLS 约 0.6 秒，实测），提词那一刻直接用。
        池子里有空闲不到 keepalive_idle_s - 5 秒、而且没被对面关掉的连接就什么都不做；后台线程里调，不阻塞。"""
        now = time.monotonic()
        with self._pool_lock:
            if self._warming or any(now - t <= self.keepalive_idle_s - 5 and not _sock_dead(c) for c, t in self._pool):
                return False
            self._warming = True
        try:
            c = self._new_conn(timeout)
            self._give_back(c)
            self.stats["warm"] += 1
            return True
        except (OSError, http.client.HTTPException) as e:
            log.debug("Gemini 预连接失败：%s", e)
            return False
        finally:
            with self._pool_lock:
                self._warming = False

    def stream_text(self, model, system, text, temperature=0.3, max_tokens=256, thinking_level=None, timeout=15,
                    on_text=None, should_stop=None):
        """流式纯文字（streamGenerateContent?alt=sse），走长连接（省掉每次约 0.6 秒的建连）。每来一段字就回调 on_text(这段, 累计全文)。
        should_stop(累计全文) 返回 True 就不再读（例：模型开口就是「跳过」，或已经有更新的一句上镜了），这条连接随即关掉不复用。
        连接被掐断（is_conn_drop：重置 / 对面没回就关 / SSL EOF）且还没收到一个字：隔 retry_backoff_s 换一条新建的连接
        （不用池子里的）重试同一模型一次，再不行才报错（调用方换 fallback 模型）。
        → dict：text、usage、model、ms（总耗时）、first_ms（首个字到手）、t_first（首字的墙钟 time.time()）、t_sent、
          finish、stopped、chunks、attempts、reused（用的是不是现成的长连接）、retried（掐断后重试过的原因）。
          连不上 / HTTP 错 → GeminiError。"""
        gen = {"temperature": temperature, "maxOutputTokens": max_tokens}
        tc = thinking_config(self._thinking_override.get(model, thinking_level))
        if tc and model not in self._no_thinking:
            gen["thinkingConfig"] = tc
        body = {"contents": [{"role": "user", "parts": [{"text": text}]}], "generationConfig": gen}
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        path = urllib.parse.urlsplit(self.endpoint).path.rstrip("/") + f"/models/{model}:streamGenerateContent?alt=sse"
        attempts, retried, fresh, fresh_retry_used = 0, [], False, False
        while True:
            attempts += 1
            try:
                out = self._stream_once(model, path, body, gen, timeout, on_text, should_stop, fresh)
            except _Retry400:
                if attempts <= 3:
                    continue
                raise GeminiError(f"{model} HTTP 400：thinkingConfig 换了几次都不认")
            except _Dropped as d:
                self._drop_pool()
                self.stats["conn_drop"] += 1
                retried.append(f"{d.stage}：{str(d.err)[:120]}")
                if d.reused:                     # 池子里那条早死了：马上换新连接，不算那一次重试机会
                    fresh = True
                    continue
                if not fresh_retry_used:
                    fresh_retry_used, fresh = True, True
                    log.info("%s 连接被掐断（%s：%s），%.2f 秒后换新连接重试一次", model, d.stage, d.err, self.retry_backoff_s)
                    time.sleep(self.retry_backoff_s)
                    continue
                raise GeminiError(f"{model} 连不上：{d.err}（换新连接重试后仍失败）")
            out.update(attempts=attempts, retried=retried or None)
            if retried:
                self.stats["retry_ok"] += 1
                log.info("%s 换新连接重试成功（之前：%s）", model, "；".join(retried))
            return out

    def _stream_once(self, model, path, body, gen, timeout, on_text, should_stop, fresh):
        try:
            conn, reused = self._take_conn(timeout, fresh=fresh)
        except (OSError, http.client.HTTPException) as e:
            if is_conn_drop(e):
                raise _Dropped("建连", e, False)
            raise GeminiError(f"{model} 连不上：{e}")
        t_sent = time.time()
        t0 = time.perf_counter()
        try:
            conn.request("POST", path, body=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                         headers={"Content-Type": "application/json", "x-goog-api-key": self._key})
            resp = conn.getresponse()
        except (OSError, http.client.HTTPException) as e:
            conn.close()
            if is_conn_drop(e) or (reused and not isinstance(e, TimeoutError)):
                raise _Dropped("复用的连接发请求" if reused else "发请求", e, reused)
            raise GeminiError(f"{model} 连不上：{e}")
        if resp.status != 200:
            raw = resp.read().decode("utf-8", "replace")
            self._give_back(conn)
            try:
                d = json.loads(raw)
            except ValueError:
                d = {"error": {"message": raw[:500]}}
            msg = json.dumps(d.get("error", {}), ensure_ascii=False)
            if resp.status == 400 and "thinking" in msg.lower() and "thinkingConfig" in gen:
                if gen["thinkingConfig"].get("thinkingBudget") != 0:
                    log.info("%s 不认 %s，改用 thinkingBudget=0 重试（流式）", model, gen["thinkingConfig"])
                    self._thinking_override[model] = "off"
                    gen["thinkingConfig"] = {"thinkingBudget": 0}
                else:
                    self._no_thinking.add(model)
                    gen.pop("thinkingConfig", None)
                raise _Retry400()
            raise GeminiError(f"{model} HTTP {resp.status}：{(d.get('error') or {}).get('message', '')[:300]}")
        full, usage, finish, ver = "", {}, None, None
        first_ms, t_first, chunks, stopped, clean = None, None, 0, False, False
        try:
            while True:
                line = resp.readline()
                if not line:
                    clean = True
                    break
                line = line.strip()
                if not line.startswith(b"data:"):
                    continue
                try:
                    d = json.loads(line[5:].decode("utf-8"))
                except ValueError:
                    continue
                chunks += 1
                usage = d.get("usageMetadata") or usage
                ver = d.get("modelVersion") or ver
                cands = d.get("candidates") or []
                piece = ""
                if cands:
                    finish = cands[0].get("finishReason") or finish
                    piece = "".join(p.get("text", "") for p in (cands[0].get("content") or {}).get("parts", [])
                                    if not p.get("thought"))
                if piece:
                    if first_ms is None:
                        first_ms = int((time.perf_counter() - t0) * 1000)
                        t_first = time.time()
                    full += piece
                    if on_text is not None:
                        on_text(piece, full)
                if should_stop is not None and should_stop(full):
                    stopped = True
                    break
        except (OSError, http.client.HTTPException, ValueError) as e:
            if not full:
                conn.close()
                if is_conn_drop(e):
                    raise _Dropped("读回包", e, reused)
                raise GeminiError(f"{model} 流式读取中断：{e}")
            log.warning("%s 流式读取中断（已收到 %d 字）：%s", model, len(full), e)
        if clean and not resp.will_close:
            self._give_back(conn)
        else:
            conn.close()
        return {"text": full, "usage": usage, "model": ver or model, "ms": int((time.perf_counter() - t0) * 1000),
                "first_ms": first_ms, "t_first": t_first, "t_sent": t_sent, "finish": finish, "stopped": stopped,
                "chunks": chunks, "reused": reused}


class _Dropped(Exception):
    def __init__(self, stage, err, reused):
        super().__init__(f"{stage}: {err}")
        self.stage, self.err, self.reused = stage, err, reused


class _Retry400(Exception):
    pass
