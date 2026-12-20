"""眼镜端小程序 GlassEar 掉线自动拉起。

GlassEar 会被眼镜系统进程 FORCE STOP（推断是 Rokid
「约 60 分钟无人操作就退出第三方应用」的计时器）。强停连前台服务一起杀，START_STICKY 拉不回来，只能由手机经 CXR 显式重开。
这里每 check_s（5）秒拉一次 /status?lite=1：app 模式、会话 Started、手机自己没在自动重连，而眼镜心跳
glass_dev.hb_age_ms 超过 stale_s（30）秒（或一直没有 glass_dev）→ 让手机重新拉起 GlassEar：
  - 手机 0.5.2：POST /ear/relaunch（先 CXR openApp(包名, 主界面类名) = 显式启动，强停后也能拉；不行再重建会话；
    成功 = 收到拉起后的新心跳，手机自己重发录音和镜片文字）
  - 老 App（没有 /ear/relaunch）：POST /mode?type=app 重建会话，再等新心跳
心跳回来后再确认录音也回来了（lite 里 ear.end_pos 在涨；老 App 看 glass_dev.rec），两样都回来才算成功。
失败每 retry_s（60）秒重试一次，连续 give_up_after（3）次失败就停手、念一句「眼镜端连不上了」，等心跳自己回来再恢复看护。
拉起成功后用正常朗读念「眼镜端刚才掉线，已经重连」；每次尝试都记 decisions.jsonl（type=glass_relaunch / glass_giveup）。

冷启动兜底：真机遇到过 GlassEar 被「exit」之后进程没死，openApp、重建会话都只把界面拉回来、发不出心跳，
连续两次 NO_HEARTBEAT；最后是 POST /ear/install（同版重装）让眼镜系统把旧进程停掉、重建会话冷启动才好。
  - 手机 0.5.3 起 /ear/relaunch?how=auto 自己会在前两步都失败后做这第三步（返回 tried 里有 install），大脑不重复做
  - 手机还是 0.5.2（版本 < 0.5.3、返回里没有 tried）：上一次 /ear/relaunch 回 NO_HEARTBEAT → 下一次（照样隔 retry_s）改调
    POST /ear/install，等它返回后再等新心跳；之前在录眼镜声音就重发一次 /ear/start（装包后的重建会话会清掉手机记的录音意图），
    成功判定（心跳 + 录音都回来）和念提示照旧。install 这次也失败，下一次又回到 /ear/relaunch（交替），连续 give_up_after 次失败照旧停手
  - 开关 glasswatch.install_fallback（默认开）
"""
import re
import threading
import time

from .phone import PhoneError, Unsupported
from .util import log


class GlassWatch(threading.Thread):
    def __init__(self, phone, cfg, store=None, speak_fn=None, clock=time.monotonic):
        super().__init__(name="glasswatch", daemon=True)
        c = cfg.get("glasswatch", {})
        self.phone = phone
        self.store = store
        self.speak_fn = speak_fn
        self.clock = clock
        self.enabled = bool(c.get("enabled", True))
        self.check_s = float(c.get("check_s", 5))
        self.stale_s = float(c.get("stale_s", 30))
        self.retry_s = float(c.get("retry_s", 60))
        self.give_up_after = int(c.get("give_up_after", 3))
        self.audio_wait_s = float(c.get("audio_wait_s", 12))
        self.wait_ms = int(c.get("wait_ms", 15000))
        self.notice = c.get("notice", "眼镜端刚才掉线，已经重连")
        self.notice_fail = c.get("notice_fail", "眼镜端连不上了")
        self.given_up = False
        self.fallback_mode_app = bool(c.get("fallback_mode_app", True))
        self.install_fallback = bool(c.get("install_fallback", True))
        self.install_wait_ms = int(c.get("install_wait_ms", 60000))
        self.install_fresh_s = float(c.get("install_fresh_s", 25))
        self.ear_source_default = (cfg.get("tap") or {}).get("ear_source", "MIC")
        self.phone_ver = None          # 手机 App 版本 (0, 5, 2)；/status?lite=1 的 app 字段
        self.phone_cold = False        # 手机的 /ear/relaunch 自己会做冷启动（0.5.3+）
        self.ear_wanted = None         # 掉线前手机记着的眼镜录音源（lite.ear.wanted）
        self._last_via = None
        self._last_code = None
        self._install_unsupported = False
        self.last_try = None
        self.fails = 0
        self.missing_since = None
        self.attempts = []
        self._stop = threading.Event()
        self._relaunch_unsupported = False

    def stop(self):
        self._stop.set()

    @staticmethod
    def parse_ver(app):
        m = re.search(r"(\d+)\.(\d+)\.(\d+)", str(app or ""))
        return tuple(int(x) for x in m.groups()) if m else None

    def _note_phone(self, st):
        v = self.parse_ver(st.get("app"))
        if v:
            self.phone_ver = v
            if v >= (0, 5, 3):
                self.phone_cold = True
        ear = st.get("ear")
        if isinstance(ear, dict) and ear.get("wanted"):
            self.ear_wanted = ear.get("wanted")

    def use_install(self):
        """这次该不该改调 /ear/install（手机 0.5.2 兜底）。"""
        return (self.install_fallback and not self.phone_cold and not self._install_unsupported
                and self.fails >= 1 and self._last_via == "/ear/relaunch" and self._last_code == "NO_HEARTBEAT")

    def next_gap(self):
        """距上次尝试至少隔多久：固定 retry_s（60）秒。"""
        return self.retry_s

    def hb_age_ms(self, st, now):
        """→ (心跳多久没更新 ms 或 None, 不判的原因或 None)。"""
        sess = st.get("session") or {}
        if sess.get("mode") != "app":
            return None, "not_app"
        state = str(sess.get("state") or "")
        if state and state != "Started":
            return None, f"session_{state}"
        ar = st.get("auto_reconnect") or {}
        if ar.get("active") or ar.get("in_flight"):
            return None, "auto_reconnect"
        rl = st.get("ear_relaunch") or {}
        if isinstance(rl, dict) and rl.get("in_flight"):
            return None, "relaunch_in_flight"
        gd = st.get("glass_dev")
        if not isinstance(gd, dict):
            if self.missing_since is None:
                self.missing_since = now
            return int((now - self.missing_since) * 1000), None
        self.missing_since = None
        age = gd.get("hb_age_ms")
        try:
            return int(age), None
        except (TypeError, ValueError):
            return None, "no_hb_age"

    def check_once(self):
        """查一次；该拉就拉。返回一个短状态字符串（测试用）。"""
        if not self.enabled:
            return "disabled"
        now = self.clock()
        try:
            st = self.phone.status_lite(timeout=6)
        except PhoneError:
            return "phone_down"
        self._note_phone(st)
        age, why = self.hb_age_ms(st, now)
        if why:
            return why
        if age is None or age <= self.stale_s * 1000:
            if age is not None and (self.fails or self.given_up):
                if self.given_up:
                    log.info("眼镜端心跳自己回来了，恢复掉线看护")
                self.fails = 0          # 心跳自己回来了（主人手动重连 / 重新戴上）
                self.given_up = False
            return "ok"
        if self.given_up:
            return "given_up"
        if self.last_try is not None and now - self.last_try < self.next_gap():
            return "throttled"
        self.last_try = now
        return self.relaunch(age)

    def _wait_fresh(self, t0_wall, timeout_s):
        """老 App 路径：等 hb_age_ms 小于「拉起以来的时间」= 拉起之后来过新心跳。"""
        deadline = time.time() + timeout_s
        while time.time() < deadline and not self._stop.is_set():
            try:
                gd = (self.phone.status_lite(timeout=6) or {}).get("glass_dev") or {}
                age = gd.get("hb_age_ms")
                if age is not None and int(age) < (time.time() - t0_wall) * 1000:
                    return True
            except (PhoneError, TypeError, ValueError):
                pass
            self._stop.wait(1.0)
        return False

    def _audio_back(self):
        """拉起、心跳回来之后：录音也回来了吗？→ (True/False/None=判断不了, 说明)。"""
        deadline = time.time() + self.audio_wait_s
        first = None
        while time.time() < deadline and not self._stop.is_set():
            try:
                st = self.phone.status_lite(timeout=6) or {}
            except PhoneError:
                st = {}
            ear = st.get("ear") if isinstance(st.get("ear"), dict) else None
            if ear is not None and "end_pos" in ear:
                if not ear.get("wanted"):
                    return None, "之前没开眼镜录音，不查"
                pos = int(ear.get("end_pos") or 0)
                if first is None:
                    first = pos
                elif pos > first:
                    return True, f"眼镜录音在涨（+{pos - first} 字节）"
            else:
                rec = (st.get("glass_dev") or {}).get("rec")
                if rec is True:
                    return True, "glass_dev.rec=true"
                if rec is None and st:
                    return None, "手机没报录音状态"
            self._stop.wait(1.0)
        return False, f"{self.audio_wait_s:.0f} 秒内录音没回来"

    def _say(self, text, rec, key):
        if not self.speak_fn:
            return
        try:
            o = self.speak_fn(text) or {}
            rec[key] = bool(o.get("ok"))
            rec[key + "_via"] = o.get("via")
        except Exception as e:  # noqa: BLE001
            rec[key] = False
            rec[key + "_err"] = str(e)[:120]

    def relaunch(self, age_ms):
        t0 = time.time()
        log.warning("眼镜端 GlassEar %.0f 秒没心跳，让手机重新拉起（第 %d 次连续尝试）", age_ms / 1000, self.fails + 1)
        rec = {"type": "glass_relaunch", "hb_age_ms": age_ms, "try": self.fails + 1}
        ok = False
        try:
            if self.use_install():
                try:
                    ok = self._install(t0, rec)
                except Unsupported:
                    for k in ("via", "how_used"):
                        rec.pop(k, None)
                    self._install_unsupported = True
                    log.info("手机 App 没有 /ear/install，冷启动兜底不可用，照旧 /ear/relaunch")
            if rec.get("via") is None and not self._relaunch_unsupported:
                try:
                    r = self.phone.relaunch_ear("auto", self.wait_ms)
                    ok = bool(r.get("ok"))
                    rec.update(via="/ear/relaunch", code=r.get("code"), how_used=r.get("how_used"),
                               phone_ms=r.get("elapsed_ms"), message=r.get("message"))
                    tried = r.get("tried")
                    if isinstance(tried, list):
                        rec["tried"] = tried
                        if "install" in tried:
                            self.phone_cold = True      # 0.5.3：手机自己做过冷启动，大脑不再调 /ear/install
                    if r.get("how_used") == "install":
                        self.phone_cold = True
                except Unsupported:
                    self._relaunch_unsupported = True
                    log.info("手机 App 没有 /ear/relaunch（还是 0.5.1？），改用 /mode?type=app 重建会话")
            if rec.get("via") is None and self._relaunch_unsupported:
                if not self.fallback_mode_app:
                    rec.update(via="none", code="UNSUPPORTED")
                else:
                    r = self.phone.request("POST", "/mode", {"type": "app", "wait_ms": 30000}, timeout=60).json()
                    fresh = r.get("ok") is not False and self._wait_fresh(t0, 20)
                    ok = bool(fresh)
                    rec.update(via="/mode?type=app", code=r.get("code") or ("OK" if r.get("ok") else None),
                               connect=r.get("connect_result"), fresh_hb=fresh)
        except PhoneError as e:
            rec.update(code="PHONE_ERROR", message=str(e)[:200])
        if ok:
            audio, why = self._audio_back()
            rec.update(audio_ok=audio, audio_note=why)
            if audio is False:
                ok = False
                rec.update(code="AUDIO_NOT_BACK", message=f"心跳回来了，但{why}")
        rec["ok"] = ok
        rec["ms"] = int((time.time() - t0) * 1000)
        if self.phone_ver:
            rec["phone_ver"] = ".".join(str(x) for x in self.phone_ver)
        self._last_via, self._last_code = rec.get("via"), rec.get("code")
        result = "relaunched" if ok else "relaunch_failed"
        if ok:
            self.fails = 0
            log.info("眼镜端已重新拉起（%s，%d ms，%s），念一句提示", rec.get("how_used") or rec.get("via"), rec["ms"],
                     rec.get("audio_note"))
            self._say(self.notice, rec, "spoken")
        else:
            self.fails += 1
            if self.fails >= self.give_up_after:
                self.given_up = True
                rec["gave_up"] = True
                result = "gave_up"
                log.error("眼镜端连续 %d 次拉不起来（%s %s），停手；心跳自己回来再恢复看护", self.fails, rec.get("code"),
                          rec.get("message") or "")
                self._say(self.notice_fail, rec, "spoken_fail")
            else:
                log.warning("眼镜端拉起失败（%s %s），%.0f 秒后再试（第 %d/%d 次）", rec.get("code"), rec.get("message") or "",
                            self.next_gap(), self.fails, self.give_up_after)
        self.attempts.append(rec)
        if self.store is not None:
            try:
                self.store.append("decisions.jsonl", rec)
            except Exception as e:  # noqa: BLE001
                log.warning("记 decisions.jsonl 失败：%s", e)
        return result

    def _install(self, t0, rec):
        """手机 0.5.2 的冷启动兜底：POST /ear/install（同版重装 → 眼镜系统停掉旧进程 → 手机重建会话冷启动）→ 等新心跳。"""
        log.warning("上次 /ear/relaunch 没等到心跳（手机 %s 没有冷启动这一步），这次改调 /ear/install 重装冷启动",
                    ".".join(str(x) for x in self.phone_ver) if self.phone_ver else "版本未知")
        wanted = self.ear_wanted
        rec.update(via="/ear/install", how_used="install")
        r = self.phone.install_ear(self.install_wait_ms)
        conn = (r.get("reconnect") or {}) if isinstance(r.get("reconnect"), dict) else {}
        fresh = self._wait_fresh(t0, self.install_fresh_s)
        rec.update(via="/ear/install", how_used="install", code="RELAUNCHED" if fresh else "NO_HEARTBEAT",
                   install_cb=r.get("callback"), install_result=r.get("result"), connect=conn.get("connect_result"),
                   phone_ms=r.get("elapsed_ms"), fresh_hb=fresh)
        if not fresh:
            rec["message"] = "重装后没等到眼镜端新心跳"
            return False
        if wanted:
            # 装包后的重建会话是「手动重建」，手机会清掉记着的录音意图：照原来的音源重开一次
            try:
                ok, msg = self.phone.start_stream("ear", wanted)
                rec["ear_restart"] = f"{wanted} {'ok' if ok else '失败'} {msg}"
            except PhoneError as e:
                rec["ear_restart"] = f"{wanted} 失败 {e}"
        return True

    def run(self):
        if not self.enabled:
            return
        while not self._stop.wait(self.check_s):
            try:
                self.check_once()
            except Exception as e:  # noqa: BLE001
                log.exception("眼镜端掉线检查出错：%s", e)
