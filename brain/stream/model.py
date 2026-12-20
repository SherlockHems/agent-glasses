"""想事情用的模型。两种：本机 codex 命令行，或任何 OpenAI 兼容接口。都只有一个方法：

    ask(system_file, prompt, schema, web=False) -> (dict, info)      出错抛 ModelError

模型只出主意，不动手：它回一段 JSON，真正写文件、查资料、说话的是 hands.py，那里有边界。
codex 在这里被关成只会想，怎么关的见 core/codexbox.py；只读沙箱加一个空目录，再兜一层。
"""
import json
import os
import re
import signal
import subprocess
import threading
import time
import urllib.error
import urllib.request

from core.codexbox import OFF, Box, BoxError, flags  # noqa: F401  OFF 给测试用
from core.util import load_key, log as console, ssl_context

LIMIT = ("usage limit", "usage_limit", "rate limit", "rate_limit", "too many requests", "insufficient_quota", "429", "try again at")


NO_MODEL = re.compile(r"model[^.]{0,60}(is not supported|not found|does not exist|not available|no access)|model_not_found|access to (the )?model", re.I)


class ModelError(Exception):
    def __init__(self, msg, limit=False):
        super().__init__(msg)
        self.limit = limit


def is_limit(text):
    return any(k in (text or "").lower() for k in LIMIT)


class Codex:
    def __init__(self, c, root):
        self.c, self.cwd = c, os.path.join(root, ".codex_cwd")
        os.makedirs(self.cwd, exist_ok=True)
        try:
            self.box = Box(c["codex"], os.path.join(root, ".codex_home"))
        except BoxError as e:
            raise ModelError(f"{e}，或者换 provider = http") from e
        self.off, self.name = self.box.off, c["name"]      # 没写名字 = 用你账号自己的默认模型

    def command(self, system_file, schema_file, out_file, prompt, web=False):
        return [self.c["codex"], "exec", "--ephemeral", "-C", self.cwd, "--sandbox", "read-only", *(["-m", self.name] if self.name else []),
                "-c", f'model_reasoning_effort="{self.c["effort"]}"', "-c", f'model_instructions_file="{system_file}"',
                *flags(self.off, web), "--json", "--output-schema", schema_file, "-o", out_file, "--", prompt]

    def ask(self, system_file, prompt, schema, web=False):
        name = self.name
        try:
            return self._ask(system_file, prompt, schema, web)
        except ModelError as e:
            if not name or not NO_MODEL.search(str(e)):
                raise
        self.name = ""                          # 这个账号用不了指定的模型：换成账号默认的，这次重启之前都用它
        console.warning("你的 codex 账号用不了 %s，改用账号默认的模型", name)
        o, info = self._ask(system_file, prompt, schema, web)
        return o, {**info, "model_fell_back": name}

    def _ask(self, system_file, prompt, schema, web):
        tag = os.path.join(self.cwd, f"{os.getpid()}_{threading.get_ident()}_{time.time_ns()}")
        sf, of, ef = tag + ".schema.json", tag + ".out.json", tag + ".err"
        t0, late = time.monotonic(), threading.Event()
        info, said, text, done = {"usd": 0}, "", "", False

        def kill():
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass

        def too_late():
            late.set()
            kill()
        try:
            with open(sf, "w", encoding="utf-8") as f:
                json.dump(schema, f, ensure_ascii=False)
            with open(ef, "wb") as err:
                p = subprocess.Popen(self.command(system_file, sf, of, prompt, web), stdin=subprocess.DEVNULL,
                                     stdout=subprocess.PIPE, stderr=err, start_new_session=True, env=self.box.env())
            timer = threading.Timer(self.c["timeout_s"], too_late)
            timer.start()
            try:
                for line in p.stdout:
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        continue
                    kind, item = ev.get("type"), ev.get("item") or {}
                    if kind == "item.completed" and item.get("type") == "agent_message":
                        text = item.get("text") or ""
                    elif kind == "turn.completed":          # 话说完了。它自己收尾还要两秒，不等
                        u = ev.get("usage") or {}
                        info.update(tok_in=u.get("input_tokens"), tok_cached=u.get("cached_input_tokens"), tok_out=u.get("output_tokens"))
                        done = bool(text)
                        if done:
                            break
                    elif kind in ("error", "turn.failed"):
                        said += json.dumps(ev, ensure_ascii=False)
                info["ms"] = int((time.monotonic() - t0) * 1000)
            finally:
                timer.cancel()
                kill()                                      # --ephemeral，没有要存的东西
                p.wait()
                p.stdout.close()
            if done:
                return parse(text), info
            if late.is_set():
                raise ModelError(f"codex 超过 {self.c['timeout_s']} 秒没回")
            if os.path.exists(of) and os.path.getsize(of):
                with open(of, encoding="utf-8") as f:
                    return parse(f.read()), info
            with open(ef, encoding="utf-8", errors="replace") as f:
                why = (said or f.read())[-400:]
            raise ModelError(f"codex 没给出结果（退出码 {p.returncode}）：{why}", is_limit(why))
        except OSError as e:
            raise ModelError(f"起不了 codex：{e}") from e
        finally:
            for x in (sf, of, ef):
                if os.path.exists(x):
                    os.unlink(x)


class Http:
    """OpenAI 兼容接口。不会联网搜索，查资料会记成没做成。"""

    def __init__(self, c, root):
        self.c = c

    def ask(self, system_file, prompt, schema, web=False):
        if web:
            raise ModelError("这个接口不会联网搜索")
        with open(system_file, encoding="utf-8") as f:
            system = f.read() + "\n\n只输出一个 JSON 对象，符合这个 schema：\n" + json.dumps(schema, ensure_ascii=False)
        body = {"model": self.c["name"], "response_format": {"type": "json_object"},
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}], **self.c["extra_body"]}
        req = urllib.request.Request(self.c["base_url"].rstrip("/") + "/chat/completions", json.dumps(body).encode(),
                                     {"Content-Type": "application/json", "Authorization": "Bearer " + load_key(self.c["key_name"])})
        t0 = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=self.c["timeout_s"], context=ssl_context()) as r:
                o = json.loads(r.read())
        except urllib.error.HTTPError as e:
            msg = e.read()[:300].decode("utf-8", "replace")
            raise ModelError(f"HTTP {e.code} {msg}", e.code == 429 or is_limit(msg)) from e
        except (OSError, ValueError) as e:
            raise ModelError(f"接口不通：{e}") from e
        u = o.get("usage") or {}
        tin, tout = u.get("prompt_tokens") or 0, u.get("completion_tokens") or 0
        return parse(o["choices"][0]["message"]["content"]), {
            "ms": int((time.monotonic() - t0) * 1000), "tok_in": tin, "tok_out": tout,
            "usd": round((tin * self.c["usd_in_per_m"] + tout * self.c["usd_out_per_m"]) / 1e6, 6)}


def parse(text):
    a, b = (text or "").find("{"), (text or "").rfind("}")
    try:
        o = json.loads(text[a:b + 1])
    except ValueError as e:
        raise ModelError(f"模型回的不是 JSON：{(text or '')[:120]}") from e
    return o


def make(c, root):
    if c["provider"] == "http" and not c["name"]:
        raise ModelError("provider = http 要在 [stream.model] 里写 name，接口没有默认模型")
    return {"codex": Codex, "http": Http}[c["provider"]](c, root)
