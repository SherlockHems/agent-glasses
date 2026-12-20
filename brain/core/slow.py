"""慢思考：每次快反后，后台用 codex 跑一轮深一点的分析，不阻塞快反。

调用方式：codex exec --sandbox <[slow] sandbox，默认 read-only> … < /dev/null
（它只分析、按 schema 回 JSON；模型和思考档沿用你 codex 里平时用的，要换就在 [slow] extra_args 里加）。
codex 在这里和意识流一样关着（core/codexbox.py）：单独的 CODEX_HOME，看不到你的全局 AGENTS.md，没有连接器、命令行和联网。关不住就不跑。
超时 180 秒放弃。队列只留最新一单：前一轮还在跑时又来两次快反，只补跑最后那次。

场景模式：
- 定时轮（job type=tick）：scene.py 每 slow_interval_s 秒交一单（上一轮没跑完就不交），输入是最近的文字记录 + 最新一张照片；
  输出照旧 directive / correction / addition，外加 photo_policy（拍照策略），随指挥单一起回调给 scene
- 场景小结：summarize() 在调用方自己的线程里跑一次 codex（不进队列，不挡定时轮）
"""
import json
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time

from .codexbox import Box, BoxError, own_model
from .util import BRAIN_DIR, clip_width, iso_now, log

SCHEMA_PATH = os.path.join(BRAIN_DIR, "prompts", "slow_schema.json")
SUMMARY_SCHEMA_PATH = os.path.join(BRAIN_DIR, "prompts", "summary_schema.json")
SUMMARY_PROMPT_PATH = os.path.join(BRAIN_DIR, "prompts", "summary.md")


class SlowThinker(threading.Thread):
    def __init__(self, cfg, store, display, on_directive=None, say_fn=None, budget=None):
        super().__init__(name="slow", daemon=True)
        self.budget = budget          # 每次 codex 调用记一次数（每小时次数上限在 scene 里判）
        self.procs = set()
        self.c = cfg["slow"]
        self.box = None               # 第一次用时才开
        self.dc = cfg["display"]
        self.proxy = cfg["gemini"].get("proxy")
        self.store = store
        self.display = display
        self.on_directive = on_directive
        self.say_fn = say_fn          # 更正要念出来（不看镜片时也能知道）
        self._cv = threading.Condition()
        self._pending = None
        self._stop = False
        self.busy = False
        self.proc = None
        with open(os.path.join(BRAIN_DIR, "prompts", "slow.md"), encoding="utf-8") as f:
            self.system = f.read()

    def submit(self, job):
        with self._cv:
            if self._pending is not None:
                log.info("慢思考：上一单还没轮到，用新的 %s 顶替 %s", job["id"], self._pending["id"])
            self._pending = job
            self._cv.notify()

    def stop(self):
        with self._cv:
            self._stop = True
            self._cv.notify()
        for p in list(self.procs) + [self.proc]:
            if p and p.poll() is None:          # brain 退出时别留孤儿 codex
                try:
                    os.killpg(p.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass

    def run(self):
        while True:
            with self._cv:
                while self._pending is None and not self._stop:
                    self._cv.wait()
                if self._stop:
                    return
                job, self._pending = self._pending, None
            self.busy = True
            try:
                self._handle(job)
            except Exception as e:  # 慢思考挂了不能拖死主流程
                log.exception("慢思考异常：%s", e)
            finally:
                self.busy = False

    # ------------------------------------------------------------
    def build_prompt(self, job):
        if job.get("type") == "tick":
            return self.build_tick_prompt(job)
        return (self.system.rstrip() + "\n\n---\n# 本次输入\n\n" + job["context"].rstrip() +
                "\n\n# 快反刚才的输出\n```json\n" + json.dumps(job["fast"], ensure_ascii=False, indent=1) + "\n```\n"
                "\n只输出符合 schema 的 JSON，不要执行任何命令、不要读写文件。\n")

    def build_tick_prompt(self, job):
        fast = job.get("fast")
        ftxt = ("# 最近一次快反的输出（correction / addition 只针对它）\n```json\n" +
                json.dumps(fast, ensure_ascii=False, indent=1) + "\n```\n") if fast else \
            "# 最近一次快反的输出\n（上一轮之后没有新的快反：correction 和 addition 都给空字符串）\n"
        return (self.system.rstrip() + "\n\n---\n# 本次输入（场景定时轮：不是快反触发，后台定时叫你看一眼）\n\n" +
                job["context"].rstrip() + "\n\n" + ftxt +
                "\n只输出符合 schema 的 JSON，不要执行任何命令、不要读写文件。\n")

    def summarize(self, text):
        """场景小结：在调用方线程里跑一次 codex。→ (obj or None, info)"""
        with open(SUMMARY_PROMPT_PATH, encoding="utf-8") as f:
            system = f.read()
        prompt = (system.rstrip() + "\n\n---\n# 本次输入\n\n" + text.rstrip() +
                  "\n\n只输出符合 schema 的 JSON，不要执行任何命令、不要读写文件。\n")
        return self.run_codex(prompt, None, schema_path=SUMMARY_SCHEMA_PATH, track=False)

    def run_codex(self, prompt, photo_path=None, schema_path=None, track=True):
        """返回 (obj or None, info dict)。"""
        info = {"cmd": None, "rc": None, "timeout": False}
        if self.budget is not None:
            self.budget.add_codex("summary" if schema_path == SUMMARY_SCHEMA_PATH else "slow")
        env = dict(os.environ)
        if self.proxy:
            for k in ("https_proxy", "http_proxy", "all_proxy", "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY"):
                env.setdefault(k, self.proxy)
            env.setdefault("NO_PROXY", "127.0.0.1,localhost")
            env.setdefault("no_proxy", "127.0.0.1,localhost")
        try:
            self.box = self.box or Box(self.c["codex"], os.path.join(BRAIN_DIR, "state", "slow_codex_home"))
        except BoxError as e:
            info.update(error=str(e), ms=0)
            return None, info
        env["CODEX_HOME"] = self.box.home
        work = tempfile.mkdtemp(prefix="brain-slow-")
        outf = os.path.join(work, "last.json")
        cmd = [self.c["codex"], "exec", "--sandbox", self.c.get("sandbox") or "read-only", "-C", work,
               "--output-schema", schema_path or SCHEMA_PATH, "-o", outf, "--color", "never", *self.box.flags(), *own_model()]
        if self.c.get("ephemeral"):
            cmd.append("--ephemeral")
        if photo_path and self.c.get("attach_photo") and os.path.exists(photo_path):
            cmd += ["-i", photo_path]
        cmd += list(self.c.get("extra_args") or [])
        cmd += ["--", prompt]
        info["cmd"] = " ".join(cmd[:-1]) + " <prompt>"
        t0 = time.perf_counter()
        try:
            p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 cwd=work, env=env, start_new_session=True)
        except OSError as e:
            shutil.rmtree(work, ignore_errors=True)
            info.update(error=f"起不了 codex：{e}", ms=0)
            return None, info
        if track:
            self.proc = p
        self.procs.add(p)
        try:
            out, err = p.communicate(timeout=self.c["timeout_s"])
        except subprocess.TimeoutExpired:
            info["timeout"] = True
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(p.pid, sig)
                except ProcessLookupError:
                    break
                try:
                    out, err = p.communicate(timeout=5)
                    break
                except subprocess.TimeoutExpired:
                    continue
            out, err = b"", b""
        self.procs.discard(p)
        info["ms"] = int((time.perf_counter() - t0) * 1000)
        info["rc"] = p.returncode
        obj = None
        try:
            if os.path.exists(outf):
                with open(outf, encoding="utf-8") as f:
                    raw = f.read().strip()
                info["raw"] = raw[:2000]
                s, e = raw.find("{"), raw.rfind("}")
                if s >= 0 and e > s:
                    obj = json.loads(raw[s:e + 1])
        except ValueError as e:
            info["parse_error"] = str(e)
        if obj is None:
            info["stderr_tail"] = (err or b"").decode("utf-8", "replace")[-800:]
            info["stdout_tail"] = (out or b"").decode("utf-8", "replace")[-800:]
        shutil.rmtree(work, ignore_errors=True)
        return obj, info

    def _handle(self, job):
        tick = job.get("type") == "tick"
        log.info("慢思考开始（%s%s）", job["id"], "，场景定时轮" if tick else "")
        obj, info = self.run_codex(self.build_prompt(job), job.get("photo_abs"))
        rec = {"type": "slow", "id": job["id"], "slow_ms": info.get("ms"), "timeout": info["timeout"], "rc": info["rc"],
               "result": obj, "cmd": info["cmd"]}
        if tick:
            rec.update(round="tick", scene=job.get("scene"), with_photo=bool(job.get("photo_abs")),
                       fast_id=job.get("fast_id"))
        if obj is None:
            rec["error"] = info.get("error") or info.get("parse_error") or ("超时放弃" if info["timeout"] else "codex 没给出 JSON")
            rec["stderr_tail"] = info.get("stderr_tail")
            log.warning("慢思考失败（%s，%.1f 秒）：%s", job["id"], (info.get("ms") or 0) / 1000, rec["error"])
            self.store.append("decisions.jsonl", rec)
            return
        directive = (obj.get("directive") or "").strip()
        correction = (obj.get("correction") or "").strip()
        for pre in ("更正：", "更正:", "更正"):
            if correction.startswith(pre):
                correction = correction[len(pre):].strip()
        if directive:
            d = {"at": iso_now(), "id": job["id"], "directive": directive, "notes": obj.get("notes", "")}
            if isinstance(obj.get("photo_policy"), dict):
                d["photo_policy"] = obj["photo_policy"]
            if tick:
                d["round"] = "tick"
            self.store.append("directives.jsonl", d)
            if self.on_directive:
                self.on_directive(d)
        addition = (obj.get("addition") or "").strip()
        for pre in ("补充：", "补充:", "补充"):
            if addition.startswith(pre):
                addition = addition[len(pre):].strip()
        owner = job["id"]
        if tick:
            owner = job.get("fast_id")      # 定时轮只纠 / 补最近那次快反；没有就不上镜
            if not owner:
                correction = addition = ""
        line = None
        if correction:
            line = clip_width("更正：" + correction, self.dc["slow_max_width"])
        elif addition:
            line = clip_width("补：" + addition, self.dc["slow_max_width"])
        if line:
            rec["display"] = self.display.show_slow(line, owner=owner)
            if (rec["display"] or {}).get("skipped") != "superseded":
                rec["shown"] = line
        if correction and self.say_fn and (not tick or rec.get("shown")):
            try:
                rec["say_result"] = self.say_fn("更正，" + correction)
            except Exception as e:  # noqa: BLE001
                rec["say_result"] = {"ok": False, "error": str(e)}
        self.store.append("decisions.jsonl", rec)
        log.info("慢思考完成（%s，%.1f 秒）指挥单=%s 更正=%s 补充=%s", job["id"], info["ms"] / 1000, directive[:60],
                 correction or "无", addition or "无")
