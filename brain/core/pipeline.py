"""快反流水线：拍照 ‖ 取最近 60 秒全场音频 → 转写 → 快模型 → 上镜 + 朗读；然后交给慢思考。"""
import collections
import datetime as _dt
import os
import re
import random
import threading
import time

from . import audio as au
from .asr import label_speakers
from .camera import frame_age_s
from .gemini import FAST_SCHEMA, GeminiError
from .phone import PhoneError, Unsupported
from .echo import wav_seconds
from .speech import TTSError, mac_tts_wav
from .util import BRAIN_DIR, Timer, clip_width, iso_now, log

PROFILE_TEMPLATE = """# 主人档案（快反和慢思考每次都会读）

<!-- 这份内容会随每次触发发给快反模型（Gemini）和慢思考（codex）。不想出本机的信息不要写进来。 -->

## 我是谁

## 我在乎什么

## 说话习惯 / 偏好的提示方式

## 正在推进的事

## 常见对象（人名 → 关系、要点）
"""

WEEK = "一二三四五六日"


def read_profile(max_chars):
    p = os.path.join(BRAIN_DIR, "profile.md")
    if not os.path.exists(p):
        with open(p, "w", encoding="utf-8") as f:
            f.write(PROFILE_TEMPLATE)
    with open(p, encoding="utf-8") as f:
        txt = f.read()
    body = re.sub(r"<!--.*?-->", "", txt, flags=re.S)
    if not [ln for ln in body.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]:
        return ""
    return body.strip()[:max_chars]


def fmt_transcript(segments, window_s):
    if not segments:
        return "（没有可用的人声转写）"
    lines = []
    for s in segments:
        rel = s["start"] - window_s
        lines.append(f"[{rel:+.0f}s {s.get('speaker', '?')}] {s['text']}")
    return "\n".join(lines)



def _frame_fresh(fr, max_age_ms=3000.0):
    """/ear/frame 回的帧是不是刚拍的：同一个手机时钟比，server_time − rx_at（手机收到这帧的时刻）≤ max_age_ms。
    真机：眼镜灭屏时相机开不了，手机照样回上一次存的帧（可能是十几分钟前的）。缺字段 = 不认（宁可走老路）。
    帧龄算法和场景眼镜帧后端共用 core.camera.frame_age_s。"""
    if not fr.get("data"):
        return False
    age = frame_age_s(fr)
    return age is not None and age * 1000 <= max_age_ms

class QuickReaction:
    def __init__(self, cfg, phone, store, display, asr, gemini, tap, slow, scene_state, camera=None, budget=None,
                 scene=None):
        self.cfg = cfg
        self.camera = camera          # core.camera.Camera：所有拍照串行 + 去重；None = 直接 phone.photo（老行为）
        self.budget = budget          # core.budget.Budget：记 Gemini 花费
        self.scene = scene            # SceneMode：哨兵 / 口头指令触发时直接用场景文字记录
        self.f = cfg["fast"]
        self.phone, self.store, self.display, self.asr, self.gemini = phone, store, display, asr, gemini
        self.tap, self.slow = tap, slow
        self.scene_state = scene_state            # callable → 当前模式描述
        self.directive = store.latest_directive(cfg["slow"]["directive_ttl_min"])
        self.recent = collections.deque(maxlen=self.f["recent_fast_n"])
        self.busy = threading.Lock()
        self.echo = None              # core.echo.EchoGuard：朗读 / 播放期间全场声道不进 L0（run.py 装配）
        self.last_user_shown_t = 0.0  # 主人主动要的快反（按镜腿 / 口头指令）最近一次上镜的时刻：提词这几秒内不盖掉它
        with open(os.path.join(BRAIN_DIR, "prompts", "fast.md"), encoding="utf-8") as fh:
            self.system = fh.read()

    def set_directive(self, d):
        self.directive = d

    def _speak(self, text):
        """朗读。先让眼镜自己念（[fast] tts = auto / glass）；眼镜没 TTS 引擎（真机就是这样）就走统一入口
        core/speech.say（[voice] engine = 豆包语音 / Mac say，统一音量、回声登记、失败记完整手机回包）。
        眼镜念失败一次就记住，之后直接走 speech.say，省一次来回。tts = "mac" 直接走 speech.say。
        返回值带手机回包的 code / message / state（scene._announce 按这些字段记失败原因）。"""
        mode = self.f.get("tts", "auto")
        glass_err = None
        if mode in ("auto", "glass") and getattr(self, "_glass_tts_ok", None) is not False:
            est = 0.3 + 0.22 * len(text)          # 眼镜自己念：时长按字数估（约每秒 4.5 字；回包时眼镜刚开始念）
            tok = self.echo.begin(est, 0, "say") if getattr(self, "echo", None) is not None else None
            try:
                o = self.phone.say(text)
            except Unsupported:
                self._echo_cancel(tok)
                return {"ok": False, "skipped": "手机没有 /ear/say，只显示不出声"}
            except PhoneError as e:
                o = {"ok": False, "error": str(e)}
            if o.get("ok"):
                self._glass_tts_ok = True
                if tok is not None:
                    self.echo.started(tok, est)
                return dict(o, via="glass_tts")
            self._echo_cancel(tok)
            if mode == "glass":
                return o
            glass_err = o.get("message") or o.get("error") or o.get("code")
            if o.get("code") == "SAY_FAILED":
                self._glass_tts_ok = False
                log.warning("眼镜没有可用 TTS（%s），以后朗读改走 speech.say（豆包 / Mac 合成 + /ear/play）", glass_err)
        from . import speech as _speech
        vcfg = (getattr(self, "cfg", None) or {}).get("voice")
        if not vcfg:      # 没有 [voice] 配置（老调用方 / 单测手搭的对象）：照老行为 Mac 合成、不动音量和提示音
            vcfg = {"engine": "mac", "mac_voice": self.f.get("mac_voice") or None, "mac_rate_wpm": self.f.get("mac_rate_wpm") or 0,
                    "volume_pct": None, "prompt_mute": None}
        r = _speech.say(self.phone, text, vcfg, getattr(self, "echo", None))
        o = r.get("reply") if isinstance(r.get("reply"), dict) else {}
        out = {k: o.get(k) for k in ("code", "message", "state", "pid", "route", "dur_ms", "transfer_ms") if k in o}
        out.update({k: v for k, v in r.items() if k != "reply"})
        out["via"] = f"{r.get('engine') or 'mac'}_tts"
        out["tts_bytes"], out["tts_s"] = r.get("bytes"), r.get("dur_s")
        out["glass_err"] = glass_err
        if not r.get("ok") and r.get("err") and not r.get("skipped"):
            out["error"] = r["err"]
        return out

    def _echo_cancel(self, tok):
        if tok is not None and getattr(self, "echo", None) is not None:
            self.echo.cancel(tok)

    # ------------------------------------------------------------ 取素材
    def _glass_shot(self):
        """场景没开时（待命单击「看一眼」）不走系统拍照，从眼镜自己的相机要一张高清——没有快门声、不弹缩略图。
        先登记持有者 quick 开相机、等一帧小图确认在跑，再 hires=1 拍高清；高清没拍成就用那张小图（640×480）。
        → (jpeg, 毫秒, 来源) 或 None（版本不够 / 场景开着 / 相机开不了 → 调用方退回老的 /photo）。用完一定释放。"""
        f = self.f
        if str(f.get("photo_source", "glass")).lower() != "glass":
            return None
        ph = self.phone
        caps = getattr(ph, "caps", None) or {}
        if not caps.get("ear_hires") or not hasattr(ph, "frame_hires"):
            return None
        if self.scene is not None and getattr(self.scene, "active", False):
            # 场景开着：交给 camera.take("press")——[scene] photo_source = glass_hires 时它走场景已开好的眼镜相机（owner=scene，
            # 高清 4 秒没回用 ≤ 2 秒的小图），phone_photo 时走 /photo。这里另登记 quick 会和场景抢同一个相机会话
            return None
        t0 = time.perf_counter()
        owner = "quick"
        try:
            o = ph.cam(on=True, owner=owner, wait_ms=2500, fps=1, w=640, h=480, q=60, lease_s=20)
            if o.get("code") == "GLASS_UNSUPPORTED":
                return None
            state = ((o.get("cam") or {}).get("glass_state") or "")
            if state in ("paused_bg", "no_perm"):
                # 眼镜界面不在前台（灭屏 / 没戴）或没相机权限：开不了，别等，直接走老路
                log.info("快反取图：眼镜相机 %s，改走系统拍照", state)
                return None
            pre = None
            try:
                # 手机存着上一次的帧（可能是十几分钟前的）：只认这次开相机之后拍的
                fr = ph.frame(wait_ms=int(f.get("glass_first_frame_wait_ms", 2500)), owner=owner)
                if _frame_fresh(fr, float(f.get("glass_frame_max_age_ms", 3000))):
                    pre = fr.get("data")
            except PhoneError as e:
                log.info("快反取图：眼镜相机第一帧没等到（%s）", e)
            end = time.perf_counter() + float(f.get("glass_start_wait_s", 2.5))
            while True:
                try:
                    hi = ph.frame_hires(w=int(f.get("photo_w", 1920)), h=int(f.get("photo_h", 1080)), q=int(f.get("photo_q", 80)),
                                        wait_ms=int(f.get("glass_hires_wait_ms", 8000)), owner=owner)
                    if hi.get("data"):
                        return hi["data"], int((time.perf_counter() - t0) * 1000), "glass_hires"
                    break
                except PhoneError as e:
                    if "starting" in str(e) and time.perf_counter() < end:
                        time.sleep(0.4)       # 相机还在开：等一下再要
                        continue
                    log.info("快反取图：眼镜高清没拍成（%s）%s", e, "，用这次的小图" if pre else "")
                    break
            if pre:
                return pre, int((time.perf_counter() - t0) * 1000), "glass_preview"
            return None
        except Exception as e:  # noqa: BLE001
            log.info("快反取图：眼镜相机用不了（%s），改走系统拍照", e)
            return None
        finally:
            try:
                ph.cam(on=False, owner=owner, wait_ms=1500)
            except Exception as e:  # noqa: BLE001
                log.debug("快反取图：释放眼镜相机没发出去（%s），手机租期到了自动放", e)

    def _photo(self, res, timer):
        try:
            with timer.stage("photo"):
                g = self._glass_shot()
                if g is not None:
                    res["photo"], ms, res["photo_src"] = g
                    res["photo_phone_ms"] = ms
                    log.info("快反取图：%s %d KB，%d ms（没走系统拍照）", g[2], len(g[0]) // 1024, ms)
                    return
                if self.camera is not None:
                    shot = self.camera.take("press")
                    data, phone_ms = shot["data"], shot.get("phone_ms")
                    res["shot"] = shot
                    if shot.get("src"):              # 场景眼镜帧后端：glass_hires / glass_preview / phone_photo（灭屏退回）
                        res["photo_src"] = shot["src"]
                        res["photo_age_s"] = round(time.time() - shot["t"], 1)
                else:
                    data, phone_ms = self.phone.photo(self.f["photo_w"], self.f["photo_h"], self.f["photo_q"],
                                                      self.f["photo_timeout_ms"])
            res["photo"] = data
            res["photo_phone_ms"] = int(phone_ms) if phone_ms else None
        except Exception as e:
            res["photo_error"] = str(e)
            log.warning("拍照失败：%s", e)

    def _scene_material(self, res, timer, trigger):
        """哨兵 / 口头指令触发（场景模式里）：文字用场景 L0 已转好的记录（0 等待）；照片哨兵用 10 秒内的现成一张，
        口头指令要新拍（3 秒内的才复用）。哨兵触发时照片和上次送模型的几乎一样就不附图。"""
        kind = trigger.get("kind")
        secs = self.f["audio_seconds"]
        m = self.scene.material(secs) if self.scene is not None else None
        if m is not None:
            res["asr"] = {"segments": m["segments"], "dropped": [], "engine": "scene-transcript"}
            res["window_s"] = m["window_s"]
            res["audio_source"] = "scene-transcript"
            res["audio_s"] = secs
        if not self.f["send_photo"]:
            return
        if self.camera is None:
            return self._photo(res, timer)
        try:
            with timer.stage("photo"):
                shot = self.camera.take(kind, max_age_s=float(self.cfg["scene"].get("sentinel_photo_max_age_s", 10))
                                        if kind == "sentinel" else 3.0)
        except Exception as e:  # noqa: BLE001
            res["photo_error"] = str(e)
            log.warning("拍照失败：%s", e)
            return
        res["shot"] = shot
        res["photo_phone_ms"] = shot.get("phone_ms")
        res["photo_age_s"] = round(time.time() - shot["t"], 1)
        if shot.get("src"):
            res["photo_src"] = shot["src"]
        if kind == "sentinel" and self.camera.is_dup(shot):
            res["photo_dup"] = True
            res["photo_note"] = (f"没附图：画面和上次送模型的照片几乎一样（相差 {self.camera.dist_to_sent(shot)}/64），"
                                 "别凭空描述画面")
            return
        res["photo"] = shot["data"]

    def _get_audio(self, secs):
        """→ (pcm, rate, source)。优先本机龙头缓冲，其次 /ear/last。"""
        if self.tap is not None:
            pcm = self.tap.get_last("ear", secs)
            if pcm:
                return pcm, 16000, "tap(/ear/since)"
        wav = self.phone.ear_last_wav(secs)
        pcm, rate = au.wav_to_pcm(wav)
        return pcm, rate, "/ear/last"

    def _get_owner(self, secs):
        if self.tap is not None:
            pcm = self.tap.get_last("audio", secs)
            if pcm:
                return pcm, "tap(/audio/since)"
        try:
            pcm, _rate = au.wav_to_pcm(self.phone.owner_last_wav(secs))
            return pcm, "/audio/last"
        except (PhoneError, Unsupported, ValueError) as e:
            return None, f"无（{str(e)[:80]}）"

    def _audio_asr(self, res, timer):
        secs = self.f["audio_seconds"]
        try:
            with timer.stage("audio_fetch"):
                pcm, rate, src = self._get_audio(secs)
                owner, osrc = self._get_owner(secs)
            res.update(pcm=pcm, rate=rate, audio_source=src, owner_source=osrc, audio_s=round(au.seconds(pcm, rate), 1))
            if rate != 16000:
                log.warning("音频采样率 %d，不是 16k，转写可能不准", rate)
            with timer.stage("asr"):
                tr = self.asr.transcribe_pcm(pcm, rate)
            win = au.seconds(pcm, rate)
            offset = win - au.seconds(owner, 16000) if owner else 0.0
            label_speakers(tr["segments"], owner, 16000, self.cfg["owner"]["speech_rms_dbfs"], offset)
            res["asr"] = tr
            res["window_s"] = win
        except Exception as e:
            res["audio_error"] = str(e)
            log.warning("取音频 / 转写失败：%s", e)

    # ------------------------------------------------------------ 上下文
    def build_context(self, res, now=None, trigger=None):
        now = now or _dt.datetime.now()
        mode = self.scene_state()
        d = self.directive
        if d:
            age = (now.astimezone() - _dt.datetime.fromisoformat(d["at"])).total_seconds() / 60
            dtxt = f"（{age:.0f} 分钟前，慢思考给的）\n{d['directive']}"
        else:
            dtxt = "（暂无）"
        prof = read_profile(self.f["profile_max_chars"]) or "（空）"
        segs = (res.get("asr") or {}).get("segments") or []
        trans = fmt_transcript(segs, res.get("window_s") or self.f["audio_seconds"])
        if res.get("audio_error"):
            trans = f"（这次没取到声音：{res['audio_error'][:80]}）"
        elif res.get("audio_skipped"):
            trans = f"（{res['audio_skipped'][:80]}）"
        recent = "\n".join(f"{r['at']} 镜片：{' / '.join(r['show']) or '（空）'}" + (f"；念了：{r['say']}" if r['say'] else "")
                           for r in self.recent) or "（无）"
        if res.get("photo"):
            age = res.get("photo_age_s")
            photo = "附图：眼镜刚拍的第一人称视角照片" if not age or age < 3 else f"附图：眼镜 {age:.0f} 秒前拍的第一人称视角照片"
        else:
            photo = res.get("photo_note") or f"本次没拍到照片（{res.get('photo_error', '')[:60]}）"
        kind = (trigger or {}).get("kind", "short_press")
        if kind == "sentinel":
            trig = "哨兵判断可能要介入（不是主人按的，没价值就保持沉默）"
            if trigger.get("reason"):
                trig += f"\n  哨兵的理由：{trigger['reason']}"
            if trigger.get("focus"):
                trig += f"\n  建议方向：{trigger['focus']}"
        elif kind == "voice_command":
            trig = f"主人口头对眼镜说：「{trigger.get('command', '')}」（等同按镜腿，照他说的办，必须给回应，show 不能为空）"
        else:
            trig = "主人主动按了镜腿（必须给回应，show 不能为空）"
        watch = ((d or {}).get("photo_policy") or {}).get("watch")
        if d and watch:
            dtxt += f"\n（慢思考让盯：{watch}）"
        return (f"【时间】{now:%Y-%m-%d %H:%M}（周{WEEK[now.weekday()]}）\n"
                f"【触发】{trig}\n"
                f"【模式】{mode}\n"
                f"【指挥单】{dtxt}\n"
                f"【主人档案】\n{prof}\n"
                f"【最近 {self.f['audio_seconds']} 秒现场转写】（秒数 = 距按键多久之前；我 = 主人本人，对方 = 其他人或外放，? = 分不清）\n{trans}\n"
                f"【最近几次快反】\n{recent}\n"
                f"【照片】{photo}\n")

    def _call_fast(self, context, image):
        models = [self.f["model"]] + [m for m in self.f["fallback_models"] if m != self.f["model"]]
        errs = []
        for m in models:
            try:
                return self.gemini.generate_json(m, self.system, context, image=image, schema=FAST_SCHEMA,
                                                 temperature=self.f["temperature"], max_tokens=self.f["max_output_tokens"],
                                                 thinking_level=self.f["thinking_level"],
                                                 media_resolution=self.f["media_resolution"], timeout=self.f["timeout_s"]), errs
            except GeminiError as e:
                errs.append(str(e))
                log.warning("快模型 %s 失败：%s", m, e)
        raise GeminiError("; ".join(errs))

    def _clean_show(self, show):
        if isinstance(show, str):
            show = show.splitlines()
        lines = [clip_width(str(x), self.cfg["display"]["max_line_width"]) for x in (show or []) if str(x).strip()]
        return lines[: self.cfg["display"]["max_lines"]]

    def cost(self, usage):
        pin = usage.get("promptTokenCount", 0)
        pout = usage.get("candidatesTokenCount", 0) + usage.get("thoughtsTokenCount", 0)
        return round(pin / 1e6 * self.f["price_in_per_m"] + pout / 1e6 * self.f["price_out_per_m"], 6)

    # ------------------------------------------------------------ 主流程
    def run(self, trigger):
        if not self.busy.acquire(blocking=False):
            log.info("上一次快反还没完，这次短按忽略")
            return None
        try:
            return self._run(trigger)
        finally:
            self.busy.release()

    def _run(self, trigger):
        rid = "q" + time.strftime("%H%M%S") + f"{random.randint(0, 99):02d}"
        if hasattr(self.display, "claim"):
            self.display.claim(rid)      # 这次快反还没回来就切了模式 → 结果作废，不上镜、不念
        timer = Timer()
        log.info("—— 快反 %s 开始（%s）", rid, trigger.get("kind", "short"))
        rec = {"type": "fast", "id": rid, "trigger": trigger, "mode": self.scene_state(), "phone": self.phone.base,
               "caps": dict(self.phone.caps), "errors": []}
        kind = trigger.get("kind")
        ack = self.cfg["display"].get("ack_text") if kind != "sentinel" else None   # 哨兵可能沉默，不先亮「…」
        ack_t = None
        if ack:
            def _ack():
                t0 = time.perf_counter()
                self.display.show_fast(ack, owner=rid)
                timer.put("ack", (time.perf_counter() - t0) * 1000)
            ack_t = threading.Thread(target=_ack, name="ack", daemon=True)
            ack_t.start()
        res = {}
        if kind in ("sentinel", "voice_command") and self.scene is not None and self.scene.active:
            threads = [threading.Thread(target=self._scene_material, args=(res, timer, trigger), name="material",
                                        daemon=True)]
        elif trigger.get("no_audio"):
            # 常驻三态的待命时两路麦克风关着，没有最近 60 秒声音（/ear/last 可能还是关麦前的旧声音）→ 只送照片
            res["audio_skipped"] = trigger.get("no_audio_why") or "这次没有声音（麦克风关着）"
            res["audio_source"] = "无（麦克风关着）"
            threads = [threading.Thread(target=self._photo, args=(res, timer), name="photo", daemon=True)] \
                if self.f["send_photo"] else []
        else:
            threads = [threading.Thread(target=self._audio_asr, args=(res, timer), name="audio", daemon=True)]
            if self.f["send_photo"]:
                threads.append(threading.Thread(target=self._photo, args=(res, timer), name="photo", daemon=True))
        for t in threads:
            t.start()
        for t in threads:
            t.join(self.f["photo_timeout_ms"] / 1000 + 20)
        timer.put("gather", timer.since_start())
        for k in ("photo_error", "audio_error"):
            if res.get(k):
                rec["errors"].append(res[k])

        if res.get("photo"):
            rec["photo"] = self.store.save_bytes("photos", f"{rid}.jpg", res["photo"])
            rec["photo_bytes"] = len(res["photo"])
        if res.get("pcm") and self.store.save_audio:
            rec["audio"] = self.store.save_bytes("audio", f"{rid}.wav", au.pcm_to_wav(res["pcm"], res.get("rate", 16000)))
        asr = res.get("asr") or {}
        rec.update(audio_source=res.get("audio_source"), owner_source=res.get("owner_source"), audio_s=res.get("audio_s"),
                   asr_engine=asr.get("engine"), asr_gain=asr.get("gain"), asr_peak_dbfs=asr.get("peak_dbfs"),
                   transcript=asr.get("segments"), dropped=asr.get("dropped"), photo_phone_ms=res.get("photo_phone_ms"), photo_src=res.get("photo_src") or ("phone_photo" if res.get("photo") else None),
                   asr_detail={k: asr.get(k) for k in ("normalize_ms", "asr_ms", "seconds")})

        context = self.build_context(res, trigger=trigger)
        rec["fast_input"] = {"model": self.f["model"], "context": context, "directive_id": (self.directive or {}).get("id"),
                             "with_photo": bool(res.get("photo"))}
        if res.get("shot"):
            sh = res["shot"]
            rec["photo_shot"] = {"seq": sh.get("seq"), "reused": sh.get("reused"), "age_s": res.get("photo_age_s"),
                                 "dup": bool(res.get("photo_dup")),
                                 "hash": f"{sh['hash']:016x}" if sh.get("hash") is not None else None}
        out, show, say = None, [], ""
        try:
            with timer.stage("fast_llm"):
                out, errs = self._call_fast(context, res.get("photo"))
            rec["errors"] += errs
            obj = out["obj"]
            show = self._clean_show(obj.get("show"))
            say = (obj.get("say") or "").strip()
            rec["fast_output"] = {"show": show, "say": say, "why": obj.get("why", ""), "raw": out["raw"],
                                  "model": out["model"], "usage": out["usage"], "cost_usd": self.cost(out["usage"]),
                                  "finish": out.get("finish")}
            if self.budget is not None:
                self.budget.add_usd(rec["fast_output"]["cost_usd"], kind or "fast")
            if res.get("photo") and self.camera is not None and res.get("shot"):
                self.camera.mark_sent(res["shot"])
        except GeminiError as e:
            rec["errors"].append(f"快模型失败：{e}")
            rec["fast_output"] = None

        if not show and trigger.get("kind") != "sentinel":
            # 主人主动按的不能留白，不然分不清是坏了还是没话说（真机：桌前没人说话，模型给了空）
            show = ["没听到要接的话" if not (res.get("asr") or {}).get("segments") else "暂时没什么要提醒的"]
            rec["show_fallback"] = True
        if not say and show and trigger.get("kind") != "sentinel" and self.f.get("say_on_press", True):
            say = re.sub(r"^(眼前|现场)[：:]\s*", "", show[0])
            rec["say_fallback"] = True
        if ack_t:
            ack_t.join(5)
        if not show and kind == "sentinel":
            rec["silent"] = True          # 哨兵触发、模型选择沉默：镜片不动（不清掉主人正在看的内容）、不念
            say = ""
        else:
            with timer.stage("display"):
                rec["display"] = self.display.show_fast("\n".join(show), owner=rid)
            if kind != "sentinel":
                self.last_user_shown_t = time.time()
        timer.put("press_to_display", timer.since_start())
        if say and hasattr(self.display, "stale") and self.display.stale(rid):
            rec["stale"] = True          # 发起之后切了模式（比如待命单击后马上双击进了伴游）：旧答案不念
            log.info("快反 %s 回来时已经切了模式，答案作废（不上镜、不念）", rid)
            say = ""
        if say and self.f["speak"]:
            with timer.stage("say"):
                rec["say_result"] = self._speak(say)
        timer.put("total", timer.since_start())
        rec["timings_ms"] = dict(timer.ms)
        self.store.append("decisions.jsonl", rec)
        if show:
            self.recent.append({"at": time.strftime("%H:%M"), "show": show, "say": say, "id": rid, "t": time.time(),
                                "kind": kind})
        t = timer.ms
        log.info("—— 快反 %s 完成：镜片=%s 念=%s | 拍照 %s 取音 %s 转写 %s 快模型 %s 上镜 %s → 按键到上镜 %s ms",
                 rid, " / ".join(show) or "（空）", say or "无", t.get("photo"), t.get("audio_fetch"), t.get("asr"),
                 t.get("fast_llm"), t.get("display"), t.get("press_to_display"))
        follow = bool(rec.get("fast_output"))
        if kind == "sentinel":
            # 哨兵触发的不单独补一轮慢思考（省 codex 次数）：上镜了就把场景定时轮提前到几秒后，顺带复核；沉默了就不复核
            follow = False
            if show and self.scene is not None and self.scene.active:
                self.scene.request_tick(rid)
        if self.slow is not None and follow:
            photo_abs = os.path.join(self.store.day_dir(), rec["photo"]) if rec.get("photo") else None
            self.slow.submit({"id": rid, "context": context, "fast": {"show": show, "say": say,
                              "why": rec["fast_output"]["why"]}, "photo_abs": photo_abs, "at": iso_now()})
        return rec
