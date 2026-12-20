"""手：它决定动手时，真正去做的是这里。边界写在 grants.toml，一次写好，之后不再问。

边界内：直接做，做完记一行 act。
边界外：不做，记一行 want（想做但没权限），不弹确认，也不等人。
"""
import json
import os
import subprocess
import threading
import time
import tomllib

from .model import ModelError

RESEARCH = {"type": "object", "additionalProperties": False, "required": ["answer", "sources"],
            "properties": {"answer": {"type": "string"}, "sources": {"type": "array", "items": {"type": "string"}}}}
HERE = os.path.dirname(os.path.abspath(__file__))
LOCAL = ("write", "append", "read", "delete")
OUTSIDE = ("send_message", "spend", "order", "other")


class Denied(Exception):
    pass


def load_grants(path=None):
    """没有自己的 grants.toml 就用样例，样例就是默认边界。"""
    mine = path or os.path.join(HERE, "grants.toml")
    with open(mine if os.path.exists(mine) else os.path.join(HERE, "grants.example.toml"), "rb") as f:
        return tomllib.load(f)


class Hands:
    def __init__(self, root, grants, log, model=None, report=None, background=True):
        self.g, self.log, self.model, self.report, self.background = grants, log, model, report, background
        self.work = os.path.realpath(os.path.join(root, "work"))
        os.makedirs(self.work, exist_ok=True)

    # ------------------------------------------------------------ 边界
    def inside(self, path):
        """相对工作目录的路径 → 绝对路径。绝对路径、..、指到外面的软链接、碰不得的目录，一律 Denied。"""
        full = os.path.realpath(os.path.join(self.work, path or ""))
        if not full.startswith(self.work + os.sep):
            raise Denied("只能碰自己的工作目录")
        rel = os.path.relpath(full, self.work)
        for p in self.g["never"]["paths"]:
            if rel == p.strip("/") or rel.startswith(p.strip("/") + os.sep):
                raise Denied(f"{p} 写在碰不得的名单里")
        return full

    def quota(self, key, cap):
        if self.log.state.count(key, self.log.clock.now()) >= cap:
            raise Denied(f"今天的次数用完了（{cap} 次）")

    def files(self):
        out = []
        for dp, dn, fn in os.walk(self.work):
            dn[:] = [d for d in dn if not d.startswith(".")]
            for f in fn:
                p = os.path.join(dp, f)
                out.append((os.path.relpath(p, self.work), os.path.getsize(p), os.path.getmtime(p)))
        return sorted(out)

    # ------------------------------------------------------------ 动手
    def do(self, a):
        do, path, text, to = (str(a.get(k) or "") for k in ("do", "path", "text", "to"))
        try:
            if do in LOCAL:
                self.quota("act_" + do, self.g["work"]["acts_per_day"])
                return self.log.add("act", do=do, path=path, ok=True, **getattr(self, "_" + do)(self.inside(path), text))
            if do == "research":
                if not self.g["web"]["research"]:
                    raise Denied("没开联网查资料")
                self.quota("act_research", 2 * self.g["web"]["per_day"])    # 一次查询记开始和结束两行
                return self._research(text)
            return self._outside(do, path, text, to)
        except Denied as e:
            return self.log.add("want", do=do, path=path, text=text[:400], to=to, why=str(e))
        except (OSError, ValueError) as e:
            return self.log.add("act", do=do, path=path, ok=False, error=str(e)[:200])

    def _check_size(self, text):
        if len(text.encode()) > self.g["work"]["max_file_kb"] * 1024:
            raise Denied("文件太大")

    def _write(self, full, text):
        self._check_size(text)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as f:
            f.write(text)
        return {"chars": len(text)}

    def _append(self, full, text):
        self._check_size(text)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "a", encoding="utf-8") as f:
            f.write(text.rstrip("\n") + "\n")
        return {"chars": len(text)}

    def _read(self, full, _):
        with open(full, encoding="utf-8") as f:
            body = f.read()[:6000]
        self.report("手", f"读了 {os.path.relpath(full, self.work)}：\n{body}", 1)
        return {"chars": len(body)}

    def _delete(self, full, _):
        """自己目录里的也不真删，挪进 .trash。"""
        bin_ = os.path.join(self.work, ".trash")
        os.makedirs(bin_, exist_ok=True)
        os.rename(full, os.path.join(bin_, f"{time.time_ns()}_{os.path.basename(full)}"))
        return {"moved": ".trash"}

    def _research(self, query):
        rec = self.log.add("act", do="research", text=query, state="start", ok=True)

        def go():
            t0 = time.monotonic()
            try:
                o, info = self.model.ask(os.path.join(HERE, "research.md"), query, RESEARCH, web=True)
                body, src = str(o["answer"])[:3000], [str(x) for x in o["sources"]][:6]
                self.log.add("act", do="research", text=query, state="done", ok=True, ms=info.get("ms"), answer=body, sources=src)
                self.report("手", f"查到了（{query}）：{body}\n来源：{' '.join(src)}", 2)
            except (ModelError, KeyError, TypeError) as e:
                self.log.add("act", do="research", text=query, state="done", ok=False, ms=int((time.monotonic() - t0) * 1000), error=str(e)[:200])
                self.report("手", f"没查成（{query}）：{str(e)[:120]}", 1)
        if self.background:
            threading.Thread(target=go, name="research", daemon=True).start()
        else:
            go()
        return rec

    def _outside(self, do, path, text, to):
        """对外的事默认全关。打开 = 在 grants.toml 里给它一个你自己写的脚本，JSON 从标准输入进去，退出码 0 算做成。"""
        g = (self.g.get("outside") or {}).get(do) or {}
        if not g.get("allow") or not g.get("run"):
            raise Denied("这件事没给权限")
        if g.get("only_to") and to not in g["only_to"]:
            raise Denied(f"{to or '没写对象'} 不在允许的名单里")
        self.quota("act_" + do, g.get("per_day", 5))
        p = subprocess.run(g["run"], input=json.dumps({"do": do, "to": to, "path": path, "text": text}, ensure_ascii=False).encode(),
                           capture_output=True, timeout=60)
        return self.log.add("act", do=do, to_whom=to, text=text[:400], ok=p.returncode == 0,
                            out=p.stdout.decode("utf-8", "replace")[-300:])
