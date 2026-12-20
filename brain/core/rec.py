"""第一视角录像：调手机 /ear/rec/* + 大脑里的自动开录 / 停录。

- RecClient：/ear/rec/start | stop | status | list | file | delete | wifi（家里 Wi-Fi 直拉开关）的薄客户端，走大脑共享的 Phone（数据线 / Tailscale 口令都由 Phone 管）。
  手机 App 太老（没有 /ear/rec，404 NOT_FOUND）→ Unsupported；BUSY / CAM / IDLE 这类业务错误码原样在回包 code 里。
- RecAuto：挂在模式总管（core/modes.py）上。进 [rec] auto 里的模式（walk = 漫游；eq = 场景 + 情商包；scene = 场景 + 其他包）
  自动开录，离开自动停（换到另一个 auto 模式 = 停旧的、开一条新的，tag 不同）；进待命一律停。口令「开始录像 / 停止录像」手动开停，
  手动开的不随模式切换停（进待命除外）。所有手机调用都在一个后台线程里排队执行，出错只记一行日志，绝不影响切模式和说话。
- /mode JSON 里的 rec 字段 = snapshot()（不打网络，本地记的状态 + 后台约每 status_poll_s 秒对一次手机）。
"""
import queue
import threading
import time

from .phone import PhoneError, Unsupported
from .util import log

ROUTE = "/ear/rec"
VOICE_START = ("开始录像", "开始录制", "开录")
VOICE_STOP = ("停止录像", "停止录制", "结束录像", "停录")


def rec_cfg(cfg):
    return (cfg or {}).get("rec") or {}


class RecClient:
    """手机录像路由。phone = core.phone.Phone（或同样有 request / _guarded / caps 的对象）。"""

    def __init__(self, phone, timeout=10.0):
        self.phone = phone
        self.timeout = float(timeout)

    def supported(self):
        """True / False / None（还不知道）。"""
        caps = getattr(self.phone, "caps", None) or {}
        return caps.get(ROUTE)

    def _call(self, method, path, params=None, timeout=None):
        r = self.phone._guarded(ROUTE, method, path, params=params, timeout=timeout or self.timeout)
        if "json" not in (r.ctype or ""):
            raise PhoneError(f"{method} {path} HTTP {r.status} 回的不是 JSON")
        o = r.json()
        if not isinstance(o, dict):
            raise PhoneError(f"{method} {path} HTTP {r.status} 回包不是对象")
        o.setdefault("http_status", r.status)
        if r.status >= 500 and "ok" not in o:
            o["ok"] = False
        return o

    def start(self, w=1280, h=720, fps=30, kbps=6000, hud=1, hud_fps=15, seg_s=60, max_min=40, tag="", timeout=None, extra=None):
        """extra：手机认的其他参数原样带上（GlassPhone 0.7.6 还认 hud_kbps / play_latency_ms / wake）。"""
        p = {"w": int(w), "h": int(h), "fps": int(fps), "kbps": int(kbps), "hud": 1 if hud else 0, "hud_fps": int(hud_fps),
             "seg_s": int(seg_s), "max_min": int(max_min), "tag": tag or ""}
        for k, v in (extra or {}).items():
            p.setdefault(k, (1 if v else 0) if isinstance(v, bool) else v)
        return self._call("POST", ROUTE + "/start", p, timeout=timeout or max(self.timeout, 15))

    def stop(self, timeout=None):
        return self._call("POST", ROUTE + "/stop", timeout=timeout or max(self.timeout, 15))

    def status(self, timeout=None):
        return self._call("GET", ROUTE + "/status", timeout=timeout)

    def list(self, timeout=None):
        return self._call("GET", ROUTE + "/list", timeout=timeout)

    def delete(self, take_id, timeout=None):
        return self._call("POST", ROUTE + "/delete", {"id": take_id}, timeout=timeout)

    def wifi(self, on, wait_ms=None, timeout=None):
        """POST /ear/rec/wifi：开关眼镜 Wi-Fi，拉录像文件时用。
        on=True：眼镜开 Wi-Fi 连已存的家里 Wi-Fi，回 {ok, lan_ip, lan_url, lan_ssid, up_ms, wifi_was_on}（失败 ok:false + code WIFI / NO_LAN）；
        on=False：关回去（HTTP 闲置 10 分钟眼镜也会自己关）。参数放请求体 JSON。
        不走 _guarded：没有这条路由的老 App 回 404，不能因此把整个 /ear/rec 记成「不支持」→ 回 {ok:False, code:"NO_ROUTE"}。"""
        body = {"on": bool(on)}
        if on and wait_ms:
            body["wait_ms"] = int(wait_ms)
        path = ROUTE + "/wifi"
        r = self.phone.request("POST", path, body=body, timeout=timeout or max(self.timeout, 15))
        if r.route_missing:
            return {"ok": False, "code": "NO_ROUTE", "http_status": r.status}
        if "json" not in (r.ctype or ""):
            raise PhoneError(f"POST {path} HTTP {r.status} 回的不是 JSON")
        o = r.json()
        if not isinstance(o, dict):
            raise PhoneError(f"POST {path} HTTP {r.status} 回包不是对象")
        o.setdefault("http_status", r.status)
        if r.status >= 400 and "ok" not in o:
            o["ok"] = False
        return o


def mode_key(mode, pack):
    """模式总管的 (mode, pack) → 录像用的键：walk / eq / scene / None（待命）。"""
    if mode == "walk":
        return "walk"
    if mode == "scene":
        return "eq" if pack == "eq" else "scene"
    return None


class RecAuto:
    """自动开停 + 口令。phone_fn() → 当前 Phone（None = 没有手机，什么都不做）。threaded=False：调用线程里同步执行（单测）。"""

    def __init__(self, cfg, phone_fn, store=None, threaded=True, mono=time.monotonic, notice=None):
        self.cfg = cfg
        self.c = rec_cfg(cfg)
        self.phone_fn = phone_fn
        self.store = store
        self.threaded = threaded
        self.mono = mono
        self.notice = notice                 # fn(text)：手动开停时镜片提示一行（模式总管给）
        self.state = {"recording": False, "id": None, "owner": None, "key": None, "started_t": None, "started_wall_ms": None,
                      "last": None, "last_error": None, "phone_dur_s": None, "phone_bytes": None, "polled_t": None}
        self.supported = None
        self._unsup_t = None
        self._lock = threading.Lock()
        self._q = queue.Queue()
        self._th = None
        self._stop = threading.Event()
        self.stats = {"start": 0, "stop": 0, "adopt": 0, "fail": 0, "voice": 0}
        self._want = None                    # 最近一次 _sync 的目标模式键（CAM 重试时核对还在不在这个模式）
        self._resumes = 0                    # 这一次进模式以来「手机端自己停了 → 续录」的次数（_sync 清零）

    # ------------------------------------------------------------ 配置
    @property
    def enabled(self):
        return bool(self.c.get("enabled", True))

    def auto_keys(self):
        a = self.c.get("auto")
        if isinstance(a, str):
            a = [a]
        return [str(x).lower() for x in (a or [])]

    def _client(self):
        ph = self.phone_fn() if self.phone_fn else None
        if ph is None:
            return None
        return RecClient(ph, float(self.c.get("timeout_s", 10)))

    # ------------------------------------------------------------ 后台执行
    def _submit(self, fn, *a):
        if not self.threaded:
            self._run(fn, *a)
            return
        with self._lock:
            if self._th is None or not self._th.is_alive():
                self._th = threading.Thread(target=self._loop, name="rec", daemon=True)
                self._th.start()
        self._q.put((fn, a))

    def _loop(self):
        poll = float(self.c.get("status_poll_s", 20) or 0)
        while not self._stop.is_set():
            try:
                fn, a = self._q.get(timeout=poll if poll > 0 else 1.0)
            except queue.Empty:
                if poll > 0 and self.state["recording"]:
                    self._run(self._poll)
                continue
            try:
                self._run(fn, *a)
            finally:
                self._q.task_done()

    def _run(self, fn, *a):
        try:
            fn(*a)
        except Unsupported:
            self._mark_unsupported()
        except Exception as e:  # noqa: BLE001
            self.stats["fail"] += 1
            self.state["last_error"] = str(e)[:200]
            log.warning("录像：%s 出错：%s", getattr(fn, "__name__", fn), e)

    def _mark_unsupported(self):
        if self.supported is not False:
            log.info("录像：手机 App 没有 /ear/rec（GlassPhone < 0.7.6），自动录像不做（装新 App 后约 %d 秒内自动再试）",
                     int(self.c.get("unsupported_retry_s", 600)))
        self.supported = False
        self._unsup_t = self.mono()

    def _usable(self):
        """手机在、没被判过「不支持」（判过的到 unsupported_retry_s 再试一次）。"""
        if not self.enabled:
            return None
        cl = self._client()
        if cl is None:
            return None
        if self.supported is False or cl.supported() is False:
            retry = float(self.c.get("unsupported_retry_s", 600) or 0)
            if retry > 0 and self._unsup_t is not None and self.mono() - self._unsup_t >= retry:
                caps = getattr(cl.phone, "caps", None)
                if isinstance(caps, dict):
                    caps.pop(ROUTE, None)
                self.supported, self._unsup_t = None, None
            else:
                if self.supported is not False:
                    self._mark_unsupported()
                return None
        return cl

    # ------------------------------------------------------------ 动作（后台线程里跑）
    def _start(self, owner, key, why, attempt=0):
        cl = self._usable()
        if cl is None:
            return
        st = self.state
        if st["recording"]:
            if owner == "manual" and st["owner"] != "manual":
                st["owner"] = "manual"           # 自动录着时主人说「开始录像」= 接管成手动（切模式不再停）
                log.info("录像：已经在录 %s，改成手动（切模式不停）", st["id"])
            return
        tag = (key or owner or "") if self.c.get("tag_by_mode", True) else ""
        p = {k: self.c.get(k, d) for k, d in (("w", 1280), ("h", 720), ("fps", 30), ("kbps", 6000), ("hud", True),
                                                ("hud_fps", 15), ("seg_s", 60), ("max_min", 40))}
        extra = self.c.get("start_extra") if isinstance(self.c.get("start_extra"), dict) else {}
        o = cl.start(tag=tag, extra=extra, **p)
        self.supported = True
        if o.get("ok"):
            self._set_rec(o.get("id"), owner, key, o.get("started_wall_ms"))
            self.stats["start"] += 1
            log.info("录像：开录 %s（%s，%s×%s@%s %skbps，HUD %s%s）", o.get("id"), why, o.get("w") or p["w"], o.get("h") or p["h"],
                     o.get("fps") or p["fps"], p["kbps"], "开" if o.get("hud", p["hud"]) else "关",
                     f"，落盘 {o.get('out_w')}×{o.get('out_h')} 转 {o.get('rotation_applied')}" if o.get("out_w") else "")
            self._log("start", why=why, owner=owner, key=key, id=o.get("id"), resp=o)
            self._say(f"● 录像开始 {o.get('id') or ''}".strip(), owner)
        elif o.get("code") == "BUSY":
            self._set_rec(o.get("id"), owner, key, None)
            self.stats["adopt"] += 1
            log.info("录像：手机说已经在录 %s（%s），接着用这一条", o.get("id"), why)
            self._log("adopt", why=why, owner=owner, key=key, id=o.get("id"))
        else:
            self.stats["fail"] += 1
            self.state["last_error"] = f"{o.get('code')} {o.get('err') or o.get('message') or ''}".strip()
            log.warning("录像：开录失败（%s）：%s", why, self.state["last_error"])
            self._log("start_fail", why=why, owner=owner, key=key, resp=o)
            # 连滑几下进漫游时眼镜相机还在 starting，5 秒没帧就放弃的话整段都录不上 → CAM 失败的自动开录隔几秒再试
            if o.get("code") == "CAM" and owner == "auto" and attempt < int(self.c.get("cam_retry", 2) or 0):
                self._schedule_retry(key, why, attempt + 1)

    def _schedule_retry(self, key, why, attempt):
        wait = float(self.c.get("cam_retry_s", 3) or 0)
        log.info("录像：相机还没好，%.0f 秒后第 %d 次重试（%s）", wait, attempt, why)
        if not self.threaded:
            self._retry(key, why, attempt)
            return
        t = threading.Timer(wait, self._submit, args=(self._retry, key, why, attempt))
        t.daemon = True
        t.start()

    def _retry(self, key, why, attempt):
        if self._want != key or self.state["recording"]:
            log.info("录像：取消第 %d 次重试（已换模式或已在录）", attempt)
            return
        self._start("auto", key, f"{why}，第 {attempt} 次重试", attempt)

    def _stop_rec(self, why, manual=False):
        cl = self._usable()
        if cl is None:
            return
        st = self.state
        o = cl.stop()
        self.supported = True
        old = st["id"]
        if o.get("ok") or o.get("code") == "IDLE":
            self.stats["stop"] += 1
            if o.get("ok"):
                log.info("录像：停录 %s（%s）：%.0f 秒，%.1f MB，%d 个文件%s", o.get("id") or old, why, float(o.get("dur_s") or 0),
                         float(o.get("bytes") or 0) / 1e6, len(o.get("files") or []),
                         f"，手机说 {o.get('stop_reason')}" if o.get("stop_reason") else "")
            else:
                log.info("录像：停录（%s）：手机说没在录（%s 可能已自己停了）", why, old)
            st["last"] = {"id": o.get("id") or old, "dur_s": o.get("dur_s"), "bytes": o.get("bytes"),
                          "stop_reason": o.get("stop_reason") or ("idle" if not o.get("ok") else why)}
            self._log("stop", why=why, id=o.get("id") or old, resp=o)
            if old or o.get("ok"):
                self._say("■ 录像停止", "manual" if manual else st["owner"])
            self._clear_rec()
        else:
            self.stats["fail"] += 1
            st["last_error"] = f"{o.get('code')} {o.get('err') or o.get('message') or ''}".strip()
            log.warning("录像：停录失败（%s）：%s", why, st["last_error"])
            self._log("stop_fail", why=why, resp=o)

    def _poll(self):
        cl = self._usable()
        if cl is None:
            return
        o = cl.status(timeout=5)
        st = self.state
        st["polled_t"] = self.mono()
        if not o.get("ok", True):
            return
        if o.get("recording"):
            st["phone_dur_s"], st["phone_bytes"] = o.get("dur_s"), o.get("bytes")
            if not st["recording"]:
                self._set_rec(o.get("id"), "adopted", None, None)
            # 进待命时停录超时失败（眼镜链路断）→ 手机还在录，补停
            if self._want == "standby" and st["owner"] in ("auto", "adopted") and self.c.get("stop_on_standby", True):
                self._stop_rec("待命里还在录（上次停录没成），补停")
        elif st["recording"]:
            owner, key = st["owner"], st["key"]
            log.info("录像：手机上 %s 已经停了（自动停：屏灭 / 没电 / 空间 / 录满？眼镜端重启？）", st["id"])
            st["last"] = {"id": st["id"], "stop_reason": "phone"}
            self._log("phone_stopped", id=st["id"], resp=o)
            self._clear_rec()
            # GlassEar 被重新拉起后手机端录像会停，大脑只清状态不续录的话后面整段都录不上。
            # 还在自动录的模式里 → 续一条新的；续录次数有上限（空间满这类会反复停的别死循环）
            want = self._want
            if (owner in ("auto", "adopted") and want and want != "standby" and want in self.auto_keys()
                    and self._resumes < int(self.c.get("resume_max", 3) or 0)):
                self._resumes += 1
                self._start("auto", want, f"手机端录像自己停了，续录第 {self._resumes} 次（{want}）")

    def _set_rec(self, take_id, owner, key, wall_ms):
        self.state.update(recording=True, id=take_id, owner=owner, key=key, started_t=self.mono(), started_wall_ms=wall_ms,
                          last_error=None, phone_dur_s=None, phone_bytes=None)

    def _clear_rec(self):
        self.state.update(recording=False, id=None, owner=None, key=None, started_t=None, started_wall_ms=None,
                          phone_dur_s=None, phone_bytes=None)

    def _say(self, text, owner):
        if owner == "manual" and self.notice is not None and self.c.get("notice", True):
            try:
                self.notice(text)
            except Exception:  # noqa: BLE001
                pass

    def _log(self, action, **kw):
        if self.store is None:
            return
        try:
            self.store.append("rec.jsonl", dict(type="rec", action=action, **kw))
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------ 对外
    def on_mode(self, old_mode, new_mode, pack, why=""):
        """模式总管切换完成后调（同一模式只换包也调）。只排队，立刻返回；开不开 / 停不停在后台线程里按那时的状态定。"""
        if not self.enabled:
            return
        self._submit(self._sync, new_mode, mode_key(new_mode, pack), why)

    def _sync(self, new_mode, key, why):
        st = self.state
        self._want = "standby" if new_mode == "standby" else key
        self._resumes = 0
        if new_mode == "standby":
            if st["recording"] and self.c.get("stop_on_standby", True):
                self._stop_rec(f"进待命（{why}）")
            return
        if st["recording"]:
            # 本地记着「在录」不一定是真的（上次停录超时、手机端自己停了）→ 先问一次手机再定开不开；
            # 问不通就按本地记的走，不耽误下面的开停
            try:
                self._poll()
            except Exception as e:  # noqa: BLE001
                log.info("录像：进模式前核对手机录像状态失败（%s），按本地记的走", e)
        if st["recording"] and st["owner"] in ("auto", "adopted") and st["key"] != key:
            if st["owner"] == "adopted" and key in self.auto_keys():
                st.update(owner="auto", key=key)          # 大脑重启前开的那条：正好在自动录的模式里，接着用
            else:
                self._stop_rec(f"离开{st['key'] or '上个模式'}（{why}）")
        if key in self.auto_keys() and not st["recording"]:
            self._start("auto", key, f"进{key}（{why}）")

    def voice(self, text, word_fuzzy=0.8):
        """主人声道一句话里有「开始录像 / 停止录像」→ 排队执行、返回 True（这句话就别再交给当前模式了）。"""
        if not self.enabled or not self.c.get("voice", True):
            return False
        from .modes import find_spans, negated, norm_text   # noqa: PLC0415  （modes 导入本模块，这里懒导入）
        t = norm_text(text)
        if not t or len(t) > int(self.c.get("voice_max_chars", 16)):
            return False                           # 长句里顺嘴提到「录像」不算口令
        hit = None
        for act, words in (("start", self.c.get("voice_start") or VOICE_START), ("stop", self.c.get("voice_stop") or VOICE_STOP)):
            for w in words:
                for a, _b, _how, _sim in find_spans(t, w, word_fuzzy):
                    if not negated(t, a):
                        hit = act
                        break
                if hit:
                    break
            if hit:
                break
        if hit is None:
            return False
        self.stats["voice"] += 1
        log.info("录像：口令「%s」→ %s", (text or "")[:30], "开始" if hit == "start" else "停止")
        self._log("voice", text=(text or "")[:60], act=hit)
        if hit == "start":
            self._submit(self._start, "manual", None, "口令开始录像")
        else:
            self._submit(self._stop_rec, "口令停止录像", True)
        return True

    def start_manual(self, why="手动"):
        self._submit(self._start, "manual", None, why)

    def stop_manual(self, why="手动"):
        self._submit(self._stop_rec, why, True)

    def snapshot(self):
        st = self.state
        dur = None
        if st["recording"] and st["started_t"] is not None:
            dur = round(self.mono() - st["started_t"], 1)
        return {"enabled": self.enabled, "supported": self.supported, "auto": self.auto_keys(), "recording": st["recording"],
                "id": st["id"], "owner": st["owner"], "key": st["key"], "dur_s": dur, "phone_dur_s": st["phone_dur_s"],
                "phone_bytes": st["phone_bytes"], "last": st["last"], "last_error": st["last_error"], "stats": dict(self.stats)}

    def wait_idle(self, timeout=10.0):
        """测试 / 退出用：等队列里的动作做完。"""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if self._q.unfinished_tasks == 0:
                return True
            time.sleep(0.05)
        return False

    def close(self, stop_recording=False):
        if stop_recording and self.state["recording"]:
            self._run(self._stop_rec, "大脑退出")
        self._stop.set()


def for_ops(cfg, ops, store=None, threaded=True, notice=None):
    """模式总管用：从 ops（真机 BrainOps.b.phone；ops 可自带 rec_phone()）取手机。拿不到手机的 ops（单测的假 ops）→ 什么都不做。"""
    fn = getattr(ops, "rec_phone", None)
    if not callable(fn):
        def fn():
            return getattr(getattr(ops, "b", None), "phone", None)
    return RecAuto(cfg, fn, store=store, threaded=threaded, notice=notice)
