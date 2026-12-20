"""快模型（fastllm）：通用的 OpenAI 兼容流式客户端（POST <base_url>/chat/completions，标准库），提词、续写、慢脑、漫游回话都能用它。

- 地址、模型名、钥匙由用户在 [fastllm] 里填：base_url（含 /v1 这类路径，不带 /chat/completions）、model、key_name。
  base_url / model / 钥匙缺一样，构造时就抛 FastLLMError，调用方退回只用 Gemini
- extra_body 平时合并进请求体，extra_body_think 只在开思考（对话中的慢脑）时合并。有些接口默认会先思考，
  要在 extra_body 里关掉，首字才快
- 长连接 + warm()：空闲超过 keepalive_idle_s（15 秒）的连接不复用；有人开口时 scene 先把连接建好
- stream_text() 的参数和返回结构对齐 Gemini.stream_text（text、usage、model、ms、first_ms、t_first、t_sent、stopped …），
  Prompter 两家混用；HTTP 错、超时、连接被掐断（重试一次后）都抛 FastLLMError（GeminiError 的子类，Prompter 照样换 Gemini）
- 花费按 [fastllm] 的三个单价（美元 / 百万 token）算，默认 0 = 不计
"""
import http.client
import json
import threading
import time
import urllib.parse

from .gemini import GeminiError, _sock_dead, is_conn_drop
from .util import MissingKey, load_key, log, ssl_context


class FastLLMError(GeminiError):
    pass


def fast_cost(usage, cfg=None):
    """快模型 usage → 美元。认两种缓存字段：prompt_cache_hit_tokens / prompt_cache_miss_tokens，
    或 prompt_tokens_details.cached_tokens；都没有就整段按没命中缓存算。"""
    d = (cfg or {}).get("fastllm") or {}
    u = usage or {}
    hit = int(u.get("prompt_cache_hit_tokens") or (u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
    miss = u.get("prompt_cache_miss_tokens")
    miss = int(miss if miss is not None else max(0, int(u.get("prompt_tokens") or 0) - hit))
    out = int(u.get("completion_tokens") or 0)
    usd = (miss * float(d.get("price_miss_per_m") or 0) + hit * float(d.get("price_hit_per_m") or 0)
           + out * float(d.get("price_out_per_m") or 0)) / 1e6
    return round(usd, 7)


class FastLLM:
    def __init__(self, cfg, key=None):
        d = cfg.get("fastllm") or {}
        self.cfg = cfg
        base = str(d.get("base_url") or d.get("endpoint") or "").strip().rstrip("/")     # endpoint = base_url 的旧名字
        self.endpoint = base.removesuffix("/chat/completions")
        self.proxy = d.get("proxy") or ""
        self.model = d.get("model") or ""
        self.extra_body = dict(d.get("extra_body") or {})
        self.extra_body_think = dict(d.get("extra_body_think") or {})
        if not self.endpoint or not self.model:
            raise FastLLMError(f"[fastllm] 没填 {'model' if self.endpoint else 'base_url'}")
        if not self.endpoint.startswith(("http://", "https://")):
            raise FastLLMError("[fastllm] base_url 要以 http:// 或 https:// 开头")
        self.keepalive_idle_s = float(d.get("keepalive_idle_s", 15))
        try:
            self._key = key or load_key(d.get("key_name") or "FASTLLM_API_KEY",
                                        d.get("key_file") or (cfg.get("gemini") or {}).get("key_file"))
        except MissingKey as e:
            raise FastLLMError(str(e)) from None
        self._pool = []
        self._pool_lock = threading.Lock()
        self._warming = False
        import collections
        self.stats = collections.Counter()

    def cost(self, usage):
        return fast_cost(usage, self.cfg)

    # ------------------------------------------------------------ 长连接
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

    def _give_back(self, c):
        with self._pool_lock:
            if len(self._pool) < 3:
                self._pool.append((c, time.monotonic()))
                return
        c.close()

    def warm(self, timeout=8):
        """预先建好一条长连接（有人开口时 scene 在后台调）；池子里有新鲜的就什么都不做。"""
        now = time.monotonic()
        with self._pool_lock:
            if self._warming or any(now - t <= self.keepalive_idle_s - 3 and not _sock_dead(c) for c, t in self._pool):
                return False
            self._warming = True
        try:
            self._give_back(self._new_conn(timeout))
            self.stats["warm"] += 1
            return True
        except (OSError, http.client.HTTPException) as e:
            log.debug("快模型预连接失败：%s", e)
            return False
        finally:
            with self._pool_lock:
                self._warming = False

    # ------------------------------------------------------------ 流式
    def stream_text(self, model, system, text, temperature=0.3, max_tokens=128, thinking_level=None, timeout=8,
                    on_text=None, should_stop=None, thinking=False):
        """→ dict：text、usage（接口原样）、model、ms、first_ms、t_first、t_sent、finish、stopped、chunks、attempts、reused。
        复用的连接一上来就被掐（对面早关了）→ 马上换新连接；新连接被掐且一个字没收到 → 再换一次；再不行抛 FastLLMError。
        thinking=True 开思考（对话中的慢脑用，请求体合并 extra_body_think）：思考过程走 delta.reasoning_content，不进 text、不回调 on_text，
        只记 reasoning_chars / think_ms（第一段正文出来前想了多久）；should_stop 每个分块都问（思考期间也能作废）。"""
        body = {"model": model or self.model, "stream": True, "stream_options": {"include_usage": True},
                "temperature": temperature, "max_tokens": max_tokens,
                "messages": [{"role": "system", "content": system or ""}, {"role": "user", "content": text}]}
        body.update(self.extra_body_think if thinking else self.extra_body)
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        path = urllib.parse.urlsplit(self.endpoint).path.rstrip("/") + "/chat/completions"
        attempts, fresh, retried = 0, False, []
        while True:
            attempts += 1
            try:
                out = self._stream_once(body["model"], path, raw, timeout, on_text, should_stop, fresh)
                out.update(attempts=attempts, retried=retried or None)
                return out
            except _Dropped as d:
                self.stats["conn_drop"] += 1
                retried.append(f"{d.stage}：{str(d.err)[:120]}")
                if attempts >= 2 and not d.reused:
                    raise FastLLMError(f"{body['model']} 连不上：{d.err}（换新连接重试后仍失败）")
                fresh = True
                log.info("快模型连接被掐断（%s：%s），换新连接重试", d.stage, d.err)

    def _stream_once(self, model, path, raw, timeout, on_text, should_stop, fresh):
        try:
            conn, reused = self._take_conn(timeout, fresh=fresh)
        except (OSError, http.client.HTTPException) as e:
            if is_conn_drop(e):
                raise _Dropped("建连", e, False)
            raise FastLLMError(f"{model} 连不上：{e}")
        t_sent = time.time()
        t0 = time.perf_counter()
        try:
            conn.request("POST", path, body=raw, headers={"Content-Type": "application/json",
                                                          "Authorization": "Bearer " + self._key})
            resp = conn.getresponse()
        except (OSError, http.client.HTTPException) as e:
            conn.close()
            if is_conn_drop(e) or (reused and not isinstance(e, TimeoutError)):
                raise _Dropped("复用的连接发请求" if reused else "发请求", e, reused)
            raise FastLLMError(f"{model} 连不上：{e}")
        if resp.status != 200:
            msg = resp.read().decode("utf-8", "replace")[:300]
            conn.close()
            raise FastLLMError(f"{model} HTTP {resp.status}：{msg}")
        full, usage, finish = "", {}, None
        first_ms, t_first, chunks, stopped, clean = None, None, 0, False, False
        reasoning, first_reason_ms = 0, None
        try:
            while True:
                line = resp.readline()
                if not line:
                    clean = True
                    break
                line = line.strip()
                if line == b"data: [DONE]":
                    resp.read()
                    clean = True
                    break
                if not line.startswith(b"data:"):
                    continue
                try:
                    d = json.loads(line[5:].decode("utf-8"))
                except ValueError:
                    continue
                chunks += 1
                usage = d.get("usage") or usage
                piece = ""
                for ch in d.get("choices") or []:
                    dl = ch.get("delta") or {}
                    piece += dl.get("content") or ""
                    rc = dl.get("reasoning_content") or ""
                    if rc:
                        reasoning += len(rc)
                        if first_reason_ms is None:
                            first_reason_ms = int((time.perf_counter() - t0) * 1000)
                    finish = ch.get("finish_reason") or finish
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
                raise FastLLMError(f"{model} 流式读取中断：{e}")
            log.warning("快模型流式读取中断（已收到 %d 字）：%s", len(full), e)
        if clean and not stopped and not resp.will_close:
            self._give_back(conn)
        else:
            conn.close()
        return {"text": full, "usage": usage, "model": model, "ms": int((time.perf_counter() - t0) * 1000),
                "first_ms": first_ms, "t_first": t_first, "t_sent": t_sent, "finish": finish, "stopped": stopped,
                "chunks": chunks, "reused": reused, "reasoning_chars": reasoning or None, "first_reason_ms": first_reason_ms}


class _Dropped(Exception):
    def __init__(self, stage, err, reused):
        super().__init__(f"{stage}: {err}")
        self.stage, self.err, self.reused = stage, err, reused
