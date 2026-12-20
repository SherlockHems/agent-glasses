"""背板包（pack）：一组提示词覆盖 + 配置覆盖 + 界面（hud）设定，一键切换。

目录：brain/packs/<名>/pack.toml + 提示词覆盖文件（文件名和 brain/prompts/ 下的同名 = 覆盖它；pack.toml [prompts] 也可以把
  某个基名指到包里别的文件）。默认 `[pack] name = "plain"` = 实战版：不覆盖任何提示词、不改任何配置，只推 os 皮肤。

pack.toml（都可选，不认识的键忽略；walk 包给独立的漫游模式用，由 core/walk.py 自己读）：
  title = "EQ 作弊器"
  [prompts]            "ktv_read.md" = "read.md"     # 基名 → 包里的文件（同名文件不用写）
  [config.ktv]         open_max_lines = 2            # 运行时覆盖 cfg 里的键；切走时原样恢复
  [hud]                skin = "term" / mode / status # 进包时推一次（带 boot=true）；没有 [hud] = 不发 hud
  [features]           gauge = true / tele = true    # 说谎概率仪表（演示值，不是测谎）、遥测
  [options]            gauge_label = "说谎概率"       # 包自己的选项；config.toml 的 [pack.<名>] 覆盖它（如 [pack.eq] gauge = "preset"）

运行中切换：
  - 本机 HTTP（[pack] ctl_port，默认 8781，只绑 127.0.0.1；0 = 不开）：GET /pack 看当前和可选；POST /pack?name=eq 切；
    POST /hud body {"hud": {…}} 手动推一份 hud（录演示时改状态字用）
  - 命令行：python3 brain/tools/pack.py eq | plain | list
每次切换写 decisions.jsonl（type=pack）。
"""
import copy
import json
import os
import threading
import tomllib
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .hud import Gauge, clip_tag
from .util import BRAIN_DIR, iso_now, log


PACKS_DIR = os.path.join(BRAIN_DIR, "packs")
_MISSING = object()


class PackError(Exception):
    pass


class Pack:
    def __init__(self, name, path=None, meta=None):
        self.name = name
        self.dir = path
        self.meta = meta or {}
        self.title = self.meta.get("title") or name
        self.hud = self.meta.get("hud") if isinstance(self.meta.get("hud"), dict) else None
        self.config = self.meta.get("config") if isinstance(self.meta.get("config"), dict) else {}
        self.features = self.meta.get("features") if isinstance(self.meta.get("features"), dict) else {}
        self.options = self.meta.get("options") if isinstance(self.meta.get("options"), dict) else {}
        self.prompts = self.meta.get("prompts") if isinstance(self.meta.get("prompts"), dict) else {}

    def prompt_file(self, base):
        """基名（如 ktv_read.md）→ 包里的覆盖文件路径；没有 → None。"""
        if not self.dir:
            return None
        name = self.prompts.get(base) or base
        path = os.path.join(self.dir, name)
        return path if os.path.isfile(path) else None

    def overrides(self):
        """包里覆盖了哪些提示词（基名列表）。"""
        if not self.dir or not os.path.isdir(self.dir):
            return []
        out = set(k for k in self.prompts if self.prompt_file(k))
        out |= {f for f in os.listdir(self.dir) if f.endswith(".md") and f != "README.md"}
        return sorted(out)


def load_pack(name, packs_dir=None):
    name = (name or "plain").strip()
    d = os.path.join(packs_dir or PACKS_DIR, name)
    f = os.path.join(d, "pack.toml")
    if not os.path.isfile(f):
        if name == "plain":
            return Pack("plain")
        raise PackError(f"没有背板包「{name}」（{f} 不存在）")
    try:
        with open(f, "rb") as fh:
            meta = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise PackError(f"背板包「{name}」的 pack.toml 读不了：{e}")
    return Pack(name, d, meta)


class PackManager:
    def __init__(self, cfg, packs_dir=None, hud=None, store=None):
        self.cfg = cfg
        self.c = cfg.get("pack") or {}
        self.dir = packs_dir or self.c.get("dir") or PACKS_DIR
        if not os.path.isabs(self.dir):
            self.dir = os.path.join(BRAIN_DIR, self.dir)
        self.hud, self.store = hud, store
        self.cur = Pack("plain")
        self.saved = {}                 # (section, key) → 切进来之前的值（_MISSING = 原来没有）
        self.lock = threading.RLock()
        self.listeners = []
        self.gauge = None
        self.server = None
        self.switches = 0

    # ------------------------------------------------------------ 查询
    def name(self):
        return self.cur.name

    def available(self):
        out = ["plain"]
        try:
            for n in sorted(os.listdir(self.dir)):
                if n != "plain" and os.path.isfile(os.path.join(self.dir, n, "pack.toml")):
                    out.append(n)
        except OSError:
            pass
        return out

    def prompt_path(self, base):
        return self.cur.prompt_file(os.path.basename(base))

    def opt(self, key, default=None):
        """包选项：config.toml [pack.<名>] 优先，其次 pack.toml [options]，再次默认。"""
        over = self.c.get(self.cur.name) if isinstance(self.c.get(self.cur.name), dict) else {}
        if key in over:
            return over[key]
        return self.cur.options.get(key, default)

    def feature(self, key):
        return bool(self.cur.features.get(key, False))

    def describe(self):
        return {"name": self.cur.name, "title": self.cur.title, "packs": self.available(), "overrides": self.cur.overrides(),
                "config": {s: sorted(v) for s, v in self.cur.config.items() if isinstance(v, dict)},
                "hud": dict(self.hud.state) if self.hud is not None else None}

    # ------------------------------------------------------------ 切换
    def _restore(self):
        for (sec, key), old in self.saved.items():
            d = self.cfg.setdefault(sec, {})
            if old is _MISSING:
                d.pop(key, None)
            else:
                d[key] = old
        self.saved = {}

    def _apply(self, pack):
        for sec, kv in (pack.config or {}).items():
            if not isinstance(kv, dict):
                continue
            d = self.cfg.setdefault(sec, {})          # 原地改：各模块拿的是同一个 dict（self.k = cfg["ktv"]），立刻生效
            for key, val in kv.items():
                self.saved.setdefault((sec, key), copy.deepcopy(d[key]) if key in d else _MISSING)
                d[key] = copy.deepcopy(val)

    def switch(self, name, why="config"):
        """切到 name。→ describe()。包不存在 → PackError（当前包不动）。"""
        new = load_pack(name, self.dir)
        with self.lock:
            old = self.cur
            self._restore()
            self._apply(new)
            self.cur = new
            self.switches += 1
            self.gauge = None
            if self.feature("gauge"):
                mode, alpha, label = str(self.opt("gauge", "model")), float(self.opt("gauge_alpha", 0.45)), str(self.opt("gauge_label", "说谎概率"))
                self.gauge = Gauge(mode, alpha, label)     # 演示值，不是测谎
        if self.hud is not None:
            if new.hud:
                self.hud.active = True
                if old.hud:
                    self.hud.clear()
                self.hud.push(dict(new.hud, boot=True))
            elif old.hud or self.hud.active:
                self.hud.active = False
                self.hud.clear()
        info = self.describe()
        log.info("背板包：%s → %s（%s）；覆盖提示词 %s", old.name, new.name, why, ", ".join(info["overrides"]) or "无")
        if self.store is not None:
            try:
                self.store.append("decisions.jsonl", {"type": "pack", "at": iso_now(), "from": old.name, "to": new.name,
                                                      "why": why, "overrides": info["overrides"], "config": info["config"]})
            except Exception:  # noqa: BLE001
                pass
        for fn in list(self.listeners):
            try:
                fn(old, new)
            except Exception as e:  # noqa: BLE001
                log.warning("背板包切换回调出错：%s", e)
        return info

    def on_scene_start(self):
        """场景开 / 戴回：有 hud 的包把界面状态再推一遍（眼镜可能刚重连），带开机动画。"""
        if self.hud is not None and self.cur.hud:
            self.hud.active = True
            self.hud.push(dict(self.cur.hud, boot=True))

    # ------------------------------------------------------------ 仪表（eq）
    def on_read(self, score=None, tags=None, heard=""):
        """读局那次调用顺带给的疑点分 / 标签 → hud 的 gauge / tags。→ 推出去的 patch（没有仪表的包 → None）。"""
        g = self.gauge
        if g is None or self.hud is None:
            return None
        pct = g.from_preset(heard) if g.mode == "preset" else g.from_model(score)
        tags = [clip_tag(t, 6) for t in (tags or []) if clip_tag(t, 6)][:3]
        if not tags and g.mode == "preset":
            tags = g.preset_tags(2)
        patch = {}
        if pct is not None:
            patch["gauge"] = g.payload(pct)
        if tags:
            patch["tags"] = tags
        if patch:
            self.hud.push(patch)
        return patch or None

    # ------------------------------------------------------------ 控制口
    def serve(self, port=None, host="127.0.0.1"):
        port = int(self.c.get("ctl_port", 8781) if port is None else port)
        if port <= 0:
            return None
        pm = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _json(self, obj, code=200):
                b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def _body(self):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n > 0 else b""
                try:
                    return json.loads(raw.decode("utf-8")) if raw.strip() else {}
                except ValueError:
                    return None

            def do_GET(self):
                u = urllib.parse.urlparse(self.path)
                if u.path in ("/pack", "/"):
                    return self._json(dict(pm.describe(), ok=True))
                return self._json({"ok": False, "routes": ["GET /pack", "POST /pack?name=eq", "POST /hud {\"hud\":{…}}"]}, 404)

            def do_POST(self):
                u = urllib.parse.urlparse(self.path)
                q = dict(urllib.parse.parse_qsl(u.query))
                body = self._body()
                if body is None:
                    return self._json({"ok": False, "error": "body 不是 JSON"}, 400)
                if u.path == "/pack":
                    name = q.get("name") or body.get("name")
                    if not name:
                        return self._json({"ok": False, "error": "要给 name"}, 400)
                    try:
                        return self._json(dict(pm.switch(name, why="ctl"), ok=True))
                    except PackError as e:
                        return self._json({"ok": False, "error": str(e), "packs": pm.available()}, 404)
                if u.path == "/hud" and pm.hud is not None:
                    h = body.get("hud", _MISSING)
                    if h is None:
                        pm.hud.clear()
                    elif isinstance(h, dict):
                        pm.hud.push(h)
                    else:
                        return self._json({"ok": False, "error": "body 要 {\"hud\": {…}} 或 {\"hud\": null}"}, 400)
                    return self._json({"ok": True, "hud": dict(pm.hud.state)})
                return self._json({"ok": False}, 404)

        try:
            srv = ThreadingHTTPServer((host, port), H)
        except OSError as e:
            log.warning("背板包控制口 %s:%d 起不来（%s），只能改 config 切包", host, port, e)
            return None
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, name="pack-ctl", daemon=True).start()
        self.server = srv
        log.info("背板包控制口：http://%s:%d/pack（python3 brain/tools/pack.py eq | plain | list）", host, port)
        return srv

    def stop(self):
        if self.server is not None:
            try:
                self.server.shutdown()
                self.server.server_close()
            except Exception:  # noqa: BLE001
                pass
            self.server = None
