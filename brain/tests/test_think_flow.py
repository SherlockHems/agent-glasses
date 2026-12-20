#!/usr/bin/env python3
"""提词思考流的单测（不联网、不花钱；mock 手机用自己挑的空闲端口）：
- 续写不喊停：搪塞分句去掉、提示词去掉「说完整就打【完】」、主人一直在说就续到满 8 行
- 策略线：主人说话时 next、收住后 guess、预判问中时备答首句直接当开头（不调提词模型）、roll 带 note_tag
- 对话中的慢脑：开思考调用、新单作废旧单、deep 进 roll（不认 deep 时退进 note「◆」、老写法加一行）、【慢脑最新判断】进输入、
  对话中 codex 定时轮让位
- 显示契约：Phone.hud / 能力探测（mock_phone --hud）、Hud 按字段合并 / boot / 不支持时补发、镜像旁路
- 背板包：plain 一字不变（提示词 / 配置 / 不发 hud）、eq 覆盖与恢复、本机控制口 + 命令行切包、说谎概率仪表（model / preset）
  python3 brain/tests/test_think_flow.py
"""
import copy
import json
import os
import socket
import subprocess
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
BRAIN = os.path.join(HERE, "..")
sys.path.insert(0, BRAIN)
sys.path.insert(0, HERE)

import test_units as tu  # noqa: E402
from core import pack as packmod  # noqa: E402
from core.deep import DeepThinker, clean_deep, parse_result  # noqa: E402
from core.hud import Gauge, Hud, clip_tag, short_model, usage_tokens  # noqa: E402
from core.ktv import Ktv, parse_read_meta, stall_free, strip_stall  # noqa: E402
from core.mirror import Mirror  # noqa: E402
from core.pack import PackError, PackManager  # noqa: E402
from core.prompter import Prompter  # noqa: E402
from core.scene import Session  # noqa: E402
from core.strategy import overlap, parse_guess, well_formed  # noqa: E402
from core.util import BRAIN_DIR  # noqa: E402

PROMPTS = os.path.join(BRAIN_DIR, "prompts")


def free_port():
    with socket.socket() as so:
        so.bind(("127.0.0.1", 0))
        return so.getsockname()[1]


class Quick(tu.FakeQuick):
    def __init__(self):
        super().__init__()
        self.last_user_shown_t = 0.0
        self.directives = []

    def set_directive(self, d):
        self.directive = d
        self.directives.append(d)


class DS:
    """假快模型：按系统提示词开头的角色回话；记下每次调用（种类、带没带思考）。"""

    def __init__(self, conts=None, first_s=0.02, deep_s=0.05):
        self.conts = list(conts or [])
        self.first_s, self.deep_s = first_s, deep_s
        self.calls = []
        self.lock = threading.Lock()

    @staticmethod
    def kind_of(system):
        h = system[:40]
        for mark, k in (("「续写」", "cont"), ("「读局」", "read"), ("「策略·下一步」", "next"), ("「策略·预判」", "guess"),
                        ("「慢脑」", "deep")):
            if mark in h:
                return k
        return "open"

    def reply(self, kind, text):
        if kind == "cont":
            return self.conts.pop(0) if self.conts else "再补一个理由\n再举一个例子"
        if kind == "read":
            return "像要问：交付周期\n策略：先报范围再留余地"
        if kind == "next":
            return "下一步：主动讲怎么查房东产权\n备：他若问合同看哪几条 → 押金退还、租期长短、维修责任"
        if kind == "guess":
            return "预判：他可能接着问合同看哪几条\n备答首句：我主要盯三条，押金、租期和维修"
        if kind == "deep":
            return json.dumps({"deep": "他接着会问合同条款：看押金、租期、维修", "kind": "提醒",
                               "directive": "在练租房问答\n对方从地段问到合同", "next_q": "翻合同重点看哪几条",
                               "next_a": "我主要看押金和维修"}, ensure_ascii=False)
        return "替身开头"

    def stream_text(self, model, system, text, on_text=None, should_stop=None, thinking=False, **kw):
        kind = self.kind_of(system)
        with self.lock:
            self.calls.append({"kind": kind, "thinking": thinking, "text": text})
        out = self.reply(kind, text)
        t_sent = time.time()
        time.sleep(self.deep_s if kind == "deep" else self.first_s)
        if kind == "deep" and should_stop is not None and should_stop(""):
            return {"text": "", "usage": {}, "model": model, "t_first": None, "t_sent": t_sent, "stopped": True}
        full, t_first = "", None
        for i in range(0, len(out), 6):
            full += out[i:i + 6]
            t_first = t_first or time.time()
            if on_text:
                on_text(out[i:i + 6], full)
            if should_stop and should_stop(full):
                break
        return {"text": full, "usage": {"prompt_tokens": 700, "completion_tokens": 20}, "model": model, "t_first": t_first,
                "t_sent": t_sent, "first_ms": 20, "reasoning_chars": 30 if thinking else None}

    def cost(self, u):
        return 0.0002

    def warm(self):
        pass

    def kinds(self):
        with self.lock:
            return [c["kind"] for c in self.calls]


class Ph:
    def __init__(self, roll=True, ver="0.5.0", deep=True, hud=True):
        self.caps = {"text_roll": roll, "text_deep": deep, "hud": hud}
        self.glass_ver = ver
        self.huds = []
        self.state = {}

    def hud(self, obj):
        self.huds.append(copy.deepcopy(obj))
        if obj is None:
            self.state = {}
        else:
            for k, v in obj.items():
                if v is None:
                    self.state.pop(k, None)
                else:
                    self.state[k] = v
        return {"ok": True, "hud_ok": True}


class Rig:
    """KTV + 策略线 + 慢脑（全替身）。"""

    def __init__(self, roll=True, ver="0.5.0", deep_caps=True, conts=None, ktv=None, cfg_over=None):
        cfg = tu.mcfg(ktv=dict(ktv or {}))
        for sec, kv in (cfg_over or {}).items():
            cfg.setdefault(sec, {}).update(kv)
        self.cfg = cfg
        self.st = tu.MemStore()
        self.ph = Ph(roll, ver, deep_caps)
        self.d = tu.KtvFlowTests.Disp(self.ph)
        self.ds = DS(conts)
        self.pr = Prompter(cfg, None, self.d, self.st, price_fn=lambda u: 0.0, fastllm=self.ds)
        self.q = Quick()
        self.pr.attach(quick=self.q)
        self.k = Ktv(cfg, self.d, self.st, self.pr, phone=self.ph)
        self.pr.attach(ktv=self.k)
        self.s = Session("通用", "t", cfg)
        self.s.lock = threading.Lock()
        now = time.time()
        self.s.rows = [tu.row(now - 3, "对方", "那你翻合同时，会重点盯哪几条条款？")]
        self.ring = tu.KtvFlowTests.Ring()
        self.k.sess, self.k.tap = self.s, tu.KtvFlowTests.Tap(self.ring)
        self.deep = DeepThinker(cfg, self.st, self.pr, ktv=self.k, quick=self.q)
        self.k.deep_thinker = self.deep

    def step(self, secs, voiced):
        for _ in range(int(round(secs * 10))):
            self.ring.add(0.1, voiced)
            self.k.tick(self.s, self.ring.wall_at(self.ring.total))
            self.k.out.idle(1.0)

    def settle(self, t=0.4):
        end = time.time() + t
        while time.time() < end:
            if not self.k.strategy.busy and not (self.k.round and self.k.round.cont_busy):
                break
            time.sleep(0.01)
        time.sleep(0.05)
        self.k.out.idle(1.0)

    def rolls(self):
        return [p["roll"] for p, _w in self.d.sent if isinstance(p, dict) and p.get("roll")]


# ---------------------------------------------------------------- 续写不喊停
class SpecOneTests(unittest.TestCase):
    def test_strip_stall(self):
        self.assertEqual(strip_stall("遇到过，具体我回头细说"), "遇到过")
        self.assertEqual(strip_stall("理由我回头细说"), "")
        self.assertEqual(strip_stall("X类这块我留着，回头细说"), "")
        self.assertEqual(strip_stall("我会重点看资金投向和风险揭示"), "我会重点看资金投向和风险揭示")
        self.assertEqual(stall_free(["我选X类，先调它的比例", "理由我回头细说"]), ["我选X类，先调它的比例"])

    def test_prompts_no_self_stop(self):
        cont = open(os.path.join(PROMPTS, "ktv_cont.md"), encoding="utf-8").read()
        self.assertNotIn("说完整了", cont)
        self.assertIn("重复", cont)
        self.assertIn("理由 → 例子", cont)
        for f in ("prompter_q.md", "prompter.md"):
            t = open(os.path.join(PROMPTS, f), encoding="utf-8").read()
            self.assertNotIn("这个我回头细说", t)
            self.assertNotIn("「我回头细说」", t)

    def test_cont_runs_to_cap_while_wearer_talks(self):
        """模型从不打【完】：主人一直在说，续写一直往下推到满 8 行；收住原因只认停顿。"""
        r = Rig(roll=True, conts=[f"第{i}个理由说清楚\n第{i}个例子讲具体" for i in range(1, 9)])
        r.ring.add(1.0, False)
        r.k.tick(r.s, r.ring.wall_at(r.ring.total))
        r.k.offer(r.s, 1, ["我主要盯三条", "押金、租期和维修"], True, row=r.s.rows[-1], timing={"t_speech_end": time.time() - 0.4})
        r.k.out.idle(1.0)
        for _ in range(60):
            r.step(0.5, True)
            r.settle(0.3)
            if len(r.k.round.lines) >= 8:
                break
        self.assertEqual(len(r.k.round.lines), 8, r.k.round.lines)
        self.assertFalse(r.k.round.done_mark)
        r.step(2.0, False)
        rec = r.st.of("ktv")[-1]
        self.assertEqual(rec["end_reason"], "pause")
        self.assertEqual(rec["freeze_violations"], 0)
        cont_inputs = [c["text"] for c in r.ds.calls if c["kind"] == "cont"]
        self.assertTrue(cont_inputs and "【这一轮】已给" in cont_inputs[0])

    def test_offer_strips_stall(self):
        r = Rig()
        r.k.offer(r.s, 1, ["遇到过，具体我回头细说", "没遇到过，我一般买前就核对"], True, row=r.s.rows[-1])
        self.assertEqual(r.k.round.lines, ["遇到过", "没遇到过，我一般买前就核对"])


# ---------------------------------------------------------------- 策略线
class StrategyTests(unittest.TestCase):
    def test_overlap_and_parse(self):
        q, a = parse_guess(["预判：他可能接着问合同看哪几条", "备答首句：我主要盯三条，押金、租期和维修"])
        self.assertEqual(q, "合同看哪几条")
        self.assertEqual(a, "我主要盯三条，押金、租期和维修")
        self.assertGreaterEqual(overlap(q, "那你翻合同时,会重点盯哪几条条款。"), 0.5)
        self.assertLess(overlap(q, "你遇到过房东卖房提前赶人搬走的情况吗?"), 0.2)
        q2, _ = parse_guess(["预判：她可能接着说周末想去看海", "备答首句：海边我熟"])
        self.assertEqual(q2, "周末想去看海")
        self.assertTrue(well_formed("next", ["下一步：讲交付", "备：他若问价 → 报范围"]))
        self.assertFalse(well_formed("next", ["替身开头"]))          # 没按格式写：不上镜
        self.assertFalse(well_formed("guess", ["下一步：讲交付"]))
        self.assertTrue(well_formed("read", ["随便什么"]))

    def test_next_then_guess_then_hit(self):
        r = Rig(roll=True)
        r.ring.add(1.0, False)
        r.k.tick(r.s, r.ring.wall_at(r.ring.total))
        r.k.offer(r.s, 1, ["我会先看地段", "租金放第二位"], True, row=r.s.rows[-1], timing={"t_speech_end": time.time() - 0.4})
        r.k.out.idle(1.0)
        r.step(1.5, True)                    # 主人开口 → 策略线 next
        r.settle(0.5)
        r.step(0.3, True)
        self.assertEqual(r.k.note_tag, "next")
        frames = [x for x in r.rolls() if x.get("note")]
        self.assertTrue(any(x.get("note_tag") == "next" and x["note"][0].startswith("下一步") for x in frames), frames[-3:])
        r.step(2.0, False)                   # 停 1.5 秒以上 → 收住 → guess
        r.settle(0.5)
        r.step(0.2, False)
        self.assertEqual(r.k.round.state, "ended")
        self.assertEqual(r.k.note_tag, "guess")
        self.assertTrue(any(x.get("note_tag") == "guess" for x in r.rolls()))
        recs = r.st.of("ktv_strategy")
        self.assertEqual({x["phase"] for x in recs if x["action"] == "shown"}, {"next", "guess"})
        end = time.time() + 3                # [deep] trigger = both：主人答完（停 1.5 秒收住）慢脑也想一次
        while time.time() < end and not [x for x in r.st.of("deep") if x["why"] == "wearer_done"]:
            time.sleep(0.02)
        self.assertTrue([x for x in r.st.of("deep") if x["why"] == "wearer_done"], r.st.of("deep"))
        # 对方真问中了：备答首句直接上镜，不调提词模型
        n_open = r.ds.kinds().count("open")
        r.pr.gen = max(r.pr.gen, r.k.round.gen)          # 上面的开头是测试手工 offer 的（真流程里 gen 都出自 Prompter）
        now = time.time()
        q_row = dict(tu.row(now - 2, "对方", "合同看细节确实能避开麻烦。那你翻合同时，会重点盯哪几条条款？"), utt="u9")
        r.s.rows.append(q_row)
        rec = r.pr.submit(r.s, q_row, {"t_speech_end": now - 0.3})
        self.assertEqual((rec or {}).get("result"), "guess_hit", rec)
        self.assertEqual(r.ds.kinds().count("open"), n_open, "问中了不该再调提词模型")
        self.assertEqual(r.k.round.src, "guess")
        self.assertEqual(r.k.round.lines[0], "我主要盯三条，押金、租期和维修")
        # 同一句截句再来：跟上一句一样 → 不重复
        rec2 = r.pr.submit(r.s, q_row, {"t_speech_end": now - 0.3})
        self.assertEqual(rec2["result"], "skip_same")

    def test_guess_miss_calls_model(self):
        r = Rig(roll=True)
        r.k.strategy.guess = {"round": "x", "t": time.time(), "q": "合同看哪几条", "a": "我主要盯三条", "lines": [], "hits": 0}
        now = time.time()
        q_row = dict(tu.row(now - 2, "对方", "你遇到过房东卖房提前赶人搬走的情况吗？"), utt="u1")
        r.s.rows.append(q_row)
        rec = r.pr.submit(r.s, q_row, {"t_speech_end": now - 0.3})
        self.assertIsNone(rec)              # 交给模型（后台线程）
        time.sleep(0.4)
        self.assertIn("open", r.ds.kinds())

    def test_note_view_by_phase(self):
        r = Rig(roll=True)
        k = r.k
        k.offer(r.s, 1, ["答案一"], True, row=r.s.rows[-1])
        rr = k.round
        with k.lock:
            k.set_note_locked(["像要问：A", "策略：B"], "read")
        k.note_t = time.time()
        self.assertEqual(k._note_view(rr, time.time()), ["策略：B"])          # 答案出来：读局只留策略
        rr.state, rr.t_wearer = "speaking", time.time()
        self.assertEqual(k._note_view(rr, time.time()), [])                 # 主人开口：读局清掉
        with k.lock:
            k.set_note_locked(["下一步：C", "备：D"], "next", rid=rr.id)
        self.assertEqual(k._note_view(rr, time.time()), ["下一步：C", "备：D"])
        rr.state, rr.t_end = "ended", time.time()
        self.assertEqual(k._note_view(rr, time.time()), [])                 # 收住：next 不再显示
        time.sleep(0.01)
        with k.lock:
            k.set_note_locked(["预判：E", "备答首句：F"], "guess", rid=rr.id)
        self.assertEqual(k._note_view(rr, time.time()), ["预判：E", "备答首句：F"])


# ---------------------------------------------------------------- 对话中的慢脑
class DeepTests(unittest.TestCase):
    def test_parse(self):
        o = parse_result('```json\n{"deep":"深：他会问合同","kind":"提醒","directive":"x","next_q":"q","next_a":"a"}\n```')
        self.assertEqual(clean_deep(o["deep"]), "他会问合同")
        self.assertIsNone(parse_result("不是 JSON"))
        self.assertEqual(clean_deep("无"), "")

    def test_deep_round_trip(self):
        r = Rig(roll=True)
        g = r.deep.on_rows(r.s, [r.s.rows[-1]])
        self.assertTrue(g)
        end = time.time() + 3
        while time.time() < end and not r.st.of("deep"):
            time.sleep(0.02)
        rec = r.st.of("deep")[-1]
        self.assertEqual(rec["action"], "shown", rec)
        self.assertTrue(any(c["kind"] == "deep" and c["thinking"] for c in r.ds.calls), "慢脑要开思考")
        self.assertEqual(r.k.deep, "他接着会问合同条款：看押金、租期、维修")
        r.k.out.idle(1.0)
        self.assertEqual(r.rolls()[-1].get("deep"), r.k.deep)              # 眼镜 0.5.0 + routes 有 deep → roll 的 deep 字段
        self.assertEqual(r.q.directive["round"], "deep")
        inp = r.pr.build_input(r.s, r.s.rows[-1])
        self.assertIn("【慢脑最新判断】", inp)
        self.assertIn("翻合同重点看哪几条", inp)
        self.assertTrue(r.deep.conversation_active(r.s))

    def test_superseded(self):
        r = Rig(roll=True)
        r.ds.deep_s = 0.4
        r.deep.on_rows(r.s, [r.s.rows[-1]])
        time.sleep(0.05)
        r.deep.on_rows(r.s, [dict(r.s.rows[-1], text="那价格方面还能不能再优惠一点？")])
        end = time.time() + 4
        while time.time() < end and len(r.st.of("deep")) < 2:
            time.sleep(0.02)
        acts = sorted(x["action"] for x in r.st.of("deep"))
        self.assertEqual(acts, ["shown", "superseded"], acts)

    def test_deep_fallbacks(self):
        r = Rig(roll=True, ver="0.4.0")           # 眼镜 0.4.0：不认 deep → 退进 note 最后一行
        r.k.offer(r.s, 1, ["答案一"], True, row=r.s.rows[-1])
        r.k.out.idle(1.0)
        r.k.set_deep("押金收据不等于交接清单")
        r.k.out.idle(1.0)
        last = r.rolls()[-1]
        self.assertNotIn("deep", last)
        self.assertEqual(last["note"][-1], "◆押金收据不等于交接清单")
        r2 = Rig(roll=False, ver="0.3.2", deep_caps=False)   # 老写法：最后加一行
        r2.k.offer(r2.s, 1, ["答案一"], True, row=r2.s.rows[-1])
        r2.k.out.idle(1.0)
        r2.k.set_deep("押金收据不等于交接清单")
        r2.k.out.idle(1.0)
        p = r2.d.sent[-1][0]
        self.assertEqual(p["text"].split("\n")[-1], "◆押金收据不等于交接清单")

    def test_not_enabled_without_ktv(self):
        r = Rig(ktv={"enable": False})
        self.assertFalse(r.deep.enabled())
        self.assertIsNone(r.deep.on_rows(r.s, [r.s.rows[-1]]))

    def test_codex_tick_yields_in_conversation(self):
        from core.scene import SceneMode
        r = Rig(roll=True)
        sm = SceneMode(r.cfg, r.ph, r.st, tu.NoticeDisplay(), None, None)
        slow = tu.FakeSlowQ()
        sm.attach(slow=slow, deep=r.deep)
        r.deep.last_other_t = time.time()
        out = sm._slow_tick(r.s)
        self.assertEqual(out["action"], "skipped")
        self.assertIn("deep", out["reason"])
        self.assertEqual(slow.jobs, [])
        r.deep.last_other_t = 0.0
        r.s.rows = []                              # 没对话：codex 照旧（这里没有新东西 → 跳过的原因不是 deep）
        out2 = sm._slow_tick(r.s)
        self.assertNotIn("deep", out2.get("reason") or "")


# ---------------------------------------------------------------- hud / 镜像 / 仪表
class Sink:
    """本机收镜像旁路的小 HTTP 口。"""

    def __init__(self):
        self.got = []
        sink = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                sink.got.append((self.path, json.loads(self.rfile.read(n).decode("utf-8"))))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

        self.port = free_port()
        self.srv = ThreadingHTTPServer(("127.0.0.1", self.port), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class HudTests(unittest.TestCase):
    def test_merge_boot_clear(self):
        ph = Ph()
        h = Hud(tu.mcfg(), phone=ph)
        h.push({"skin": "term", "mode": "EQ 作弊器", "boot": True})
        h.push({"gauge": {"label": "说谎概率", "pct": 30, "demo": True}})
        h.push({"mode": None})
        h.idle(2)
        self.assertEqual(h.state.get("skin"), "term")
        self.assertNotIn("mode", h.state)
        self.assertNotIn("boot", h.state, "boot 发出去一次就去掉")
        self.assertTrue(any(x and x.get("boot") for x in ph.huds))
        self.assertEqual({k: v for k, v in ph.state.items() if k != "boot"}, h.state, "手机那边合并后的状态 = 大脑记的")
        h.push({"gauge": None})
        h.idle(2)
        self.assertEqual(ph.huds[-1], {"gauge": None}, "已同步后 null 字段原样发出去")
        self.assertNotIn("gauge", ph.state)
        h.clear()
        h.idle(2)
        self.assertIsNone(ph.huds[-1])

    def test_unsupported_then_resync(self):
        ph = Ph(ver="0.4.0")
        h = Hud(tu.mcfg(), phone=ph)
        h.push({"skin": "term", "mode": "EQ 作弊器"})
        h.idle(2)
        self.assertEqual(ph.huds, [])
        ph.glass_ver = "0.5.0"
        h.push({"status": "LIVE"})
        h.idle(2)
        self.assertEqual(ph.huds[-1], {"skin": "term", "mode": "EQ 作弊器", "status": "LIVE"})

    def test_mirror(self):
        sink = Sink()
        try:
            m = Mirror(f"http://127.0.0.1:{sink.port}")
            h = Hud(tu.mcfg(), phone=Ph(ver="0.3.2"), mirror=m)     # 眼镜不认 hud：镜像页照样拿
            h.push({"skin": "term"})
            r = Rig(roll=False, ver="0.3.2", deep_caps=False)       # 手机老写法：镜像页拿 roll 完整新写法
            r.k.out.mirror = m
            r.k.offer(r.s, 1, ["答案一"], True, row=r.s.rows[-1])
            r.k.out.idle(1.0)
            r.k.set_deep("押金收据不等于交接清单")
            r.k.out.idle(1.0)
            end = time.time() + 3
            while time.time() < end and len(sink.got) < 3:
                time.sleep(0.02)
            paths = [p for p, _b in sink.got]
            self.assertIn("/hud", paths)
            self.assertEqual(next(b for p, b in sink.got if p == "/text"), {"roll": None}, "第一份 /text 先让镜像页 seq 归零")
            rolls = [b["roll"] for p, b in sink.got if p == "/text" and b.get("roll")]
            self.assertTrue(rolls and rolls[-1]["deep"] == "押金收据不等于交接清单" and rolls[-1]["lines"] == ["答案一"], rolls)
            self.assertTrue(all("seq" in x for x in rolls))
        finally:
            sink.close()
        dead = Mirror(f"http://127.0.0.1:{free_port()}", timeout_s=0.3)        # 没人收：不抛、不挡
        t0 = time.time()
        self.assertTrue(dead.post("/text", {"roll": None}))
        self.assertLess(time.time() - t0, 0.05)
        time.sleep(0.6)
        self.assertEqual(dead.errors, 2)          # 第一份 /text 前先发一份 {"roll": null}（镜像页 seq 归零），两份都失败
        self.assertFalse(Mirror("").post("/text", {}))

    def test_gauge(self):
        g = Gauge("model", alpha=0.5)
        self.assertEqual(g.from_model(80), 80)
        self.assertEqual(g.from_model(20), 50)
        self.assertIsNone(g.from_model(None))
        p = Gauge("preset")
        vals = [p.from_preset("嗯嗯好的") for _ in range(6)]
        self.assertTrue(all(3 <= v <= 96 for v in vals))
        spike = p.from_preset("说实话我真的没生气")
        self.assertGreater(spike, max(vals[-2:]) + 10, (vals, spike))
        self.assertEqual(p.payload(spike)["demo"], True)
        self.assertEqual(clip_tag("别急着解释一下下"), "别急着解释一")
        self.assertEqual(short_model("gemini-3-flash-preview"), "gm-3-flash")
        self.assertEqual(usage_tokens({"prompt_tokens": 10, "completion_tokens": 5}), 15)
        self.assertEqual(parse_read_meta("她的心思：在试探\n策略：先接住\n疑点：37｜在试探｜别急着解释"),
                         ("她的心思：在试探\n策略：先接住", 37, ["在试探", "别急着解释"]))
        self.assertEqual(parse_read_meta("像要问：A\n策略：B"), ("像要问：A\n策略：B", None, []))


# ---------------------------------------------------------------- 背板包
class PackTests(unittest.TestCase):
    def test_plain_changes_nothing(self):
        r = Rig(roll=True)
        cfg0 = copy.deepcopy(r.cfg)
        base = {f: r.pr.prompt_text(f) for f in os.listdir(PROMPTS) if f.endswith(".md")}
        ph = Ph()
        h = Hud(r.cfg, phone=ph)
        pm = PackManager(r.cfg, hud=h, store=r.st)
        r.pr.pack, r.pr.hud = pm, h
        self.assertEqual(pm.name(), "plain")
        self.assertEqual(pm.cur.overrides(), [])
        for f, txt in base.items():
            self.assertEqual(r.pr.prompt_text(f), txt, f)
            self.assertEqual(txt, open(os.path.join(PROMPTS, f), encoding="utf-8").read().rstrip("\n"), f)
        pm.switch("plain")
        self.assertEqual(r.cfg, cfg0)
        h.idle(1)
        self.assertEqual([(h.get("skin"), h.get("mode")) for h in ph.huds], [("os", "场景")], "plain 只推一次 os 皮肤（需求：都换 os）")
        self.assertTrue(h.tele(llm_ms=300, model="fast-model", force=True), "plain 现在有 hud：遥测照推（os 皮肤默认不画）")
        self.assertIsNone(pm.on_read(50, ["在试探"]))
        self.assertEqual(r.pr.build_input(r.s, r.s.rows[-1]).count("【慢脑最新判断】"), 0)

    def test_eq_switch_and_restore(self):
        r = Rig(roll=True)
        cfg0 = copy.deepcopy(r.cfg)
        ph = Ph()
        h = Hud(r.cfg, phone=ph)
        pm = PackManager(r.cfg, hud=h, store=r.st)
        r.pr.pack, r.pr.hud = pm, h
        r.k.pack = pm
        info = pm.switch("eq")
        self.assertEqual(info["name"], "eq")
        for f in ("prompter_q.md", "prompter_s.md", "ktv_cont.md", "ktv_read.md", "ktv_next.md", "ktv_guess.md", "deep.md"):
            self.assertIn(f, info["overrides"])
            self.assertIn("情商作弊器", r.pr.prompt_text(f))
        self.assertEqual(r.cfg["ktv"]["open_max_lines"], 2)
        h.idle(2)
        first = ph.huds[0]
        self.assertEqual((first["skin"], first["mode"], first["boot"]), ("os", "EQ 作弊器", True))   # eq 用 os 皮肤
        patch = pm.on_read(70, ["在试探", "别急着解释一下"], "说实话我没生气")
        self.assertEqual(patch["gauge"], {"label": "说谎概率", "pct": 70, "demo": True})
        self.assertEqual(patch["tags"], ["在试探", "别急着解释一"])
        self.assertTrue(h.tele(asr_ms=400, llm_ms=380, model="fast-model", usage={"prompt_tokens": 900}, force=True))
        h.idle(2)
        self.assertEqual(h.state["tele"]["model"], "fast-model")
        pm.switch("plain")
        h.idle(2)
        self.assertIsNone(ph.huds[-2], "切回 plain：先全清 eq 的 hud")
        self.assertEqual((ph.huds[-1].get("skin"), ph.huds[-1].get("mode"), ph.huds[-1].get("gauge")), ("os", "场景", None), "再推 plain 的 os 皮肤，不带仪表")
        self.assertEqual(r.cfg, cfg0, "切回 plain：配置原样恢复")
        self.assertNotIn("情商作弊器", r.pr.prompt_text("ktv_read.md"))
        with self.assertRaises(PackError):
            pm.switch("没有这个包")
        self.assertEqual(pm.name(), "plain")

    def test_eq_preset_gauge(self):
        cfg = tu.mcfg()
        cfg["pack"]["eq"] = {"gauge": "preset"}
        h = Hud(cfg, phone=Ph())
        pm = PackManager(cfg, hud=h)
        pm.switch("eq")
        p = pm.on_read(None, [], "嗯")
        self.assertTrue(p["gauge"]["demo"] and 0 <= p["gauge"]["pct"] <= 100)
        self.assertEqual(len(p["tags"]), 2)

    def test_ctl_server_and_cli(self):
        cfg = tu.mcfg()
        h = Hud(cfg, phone=Ph())
        pm = PackManager(cfg, hud=h)
        port = free_port()
        self.assertIsNotNone(pm.serve(port))
        try:
            tool = os.path.join(BRAIN, "tools", "pack.py")
            o = subprocess.run([sys.executable, tool, "--port", str(port), "eq"], capture_output=True, text=True, timeout=20)
            self.assertEqual(o.returncode, 0, o.stderr)
            self.assertEqual(json.loads(o.stdout)["name"], "eq")
            self.assertEqual(pm.name(), "eq")
            o = subprocess.run([sys.executable, tool, "--port", str(port), "hud", '{"status":"REC"}'], capture_output=True, text=True,
                               timeout=20)
            self.assertEqual(json.loads(o.stdout)["hud"]["status"], "REC")
            o = subprocess.run([sys.executable, tool, "--port", str(port), "nope"], capture_output=True, text=True, timeout=20)
            self.assertEqual(o.returncode, 1)
            o = subprocess.run([sys.executable, tool, "--port", str(port), "list"], capture_output=True, text=True, timeout=20)
            self.assertIn("eq", json.loads(o.stdout)["packs"])
            o = subprocess.run([sys.executable, tool, "--port", str(port), "plain"], capture_output=True, text=True, timeout=20)
            self.assertEqual(pm.name(), "plain")
        finally:
            pm.stop()

    def test_walk_style_pack_tolerated(self):
        """pack.toml 里有不认识的键（如 walk 包）：能列出、能加载，不炸。"""
        import tempfile
        d = tempfile.mkdtemp()
        os.makedirs(os.path.join(d, "walk"))
        with open(os.path.join(d, "walk", "pack.toml"), "w", encoding="utf-8") as f:
            f.write('title = "漫游"\n[walk]\nphoto_every_s = 4\n[hud]\nskin = "term"\n')
        pm = PackManager(tu.mcfg(), packs_dir=d)
        self.assertEqual(pm.available(), ["plain", "walk"])
        self.assertEqual(packmod.load_pack("walk", d).hud, {"skin": "term"})


# ---------------------------------------------------------------- 手机：/hud + 能力探测（mock_phone --hud，真 HTTP）
class PhoneHudTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.port = free_port()
        cls.proc = subprocess.Popen([sys.executable, os.path.join(HERE, "mock_phone.py"), "--port", str(cls.port), "--hud",
                                     "--fake-gemini"],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        import urllib.request
        end = time.time() + 20
        while time.time() < end:
            try:
                urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                    f"http://127.0.0.1:{cls.port}/status?lite=1", timeout=1).read()
                return
            except OSError:
                time.sleep(0.2)
        raise RuntimeError("mock_phone --hud 起不来")

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()                 # 只关自己起的这个进程（按 pid）
        cls.proc.wait(10)

    def test_probe_and_hud(self):
        from core.phone import Phone
        ph = Phone(f"http://127.0.0.1:{self.port}")
        caps = ph.probe_caps()
        self.assertTrue(caps.get("hud") and caps.get("text_deep") and caps.get("text_roll"), caps)
        self.assertEqual(ph.status_lite()["glass_dev"]["app_ver"], "0.5.0")
        o = ph.hud({"skin": "term", "mode": "EQ 作弊器"})
        self.assertTrue(o.get("hud_ok"))
        ph.hud({"mode": None, "status": "LIVE"})
        import urllib.request
        disp = json.loads(urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
            f"http://127.0.0.1:{self.port}/_mock/display", timeout=3).read())
        self.assertEqual(disp["hud"], {"skin": "term", "status": "LIVE"})
        self.assertEqual(ph.hud(None).get("skin"), "plain")

    def test_fastllm_thinking_against_mock(self):
        from core.fastllm import FastLLM
        cfg = tu.mcfg(fastllm={"base_url": f"http://127.0.0.1:{self.port}", "model": "fast-model", "extra_body": {"thinking": {"type": "disabled"}},
                               "extra_body_think": {"thinking": {"type": "enabled"}}})
        ds = FastLLM(cfg, key="test-key-not-real")
        sys_p = open(os.path.join(PROMPTS, "deep.md"), encoding="utf-8").read()
        o = ds.stream_text("fast-model", sys_p, "【刚说完】价格还能便宜吗", max_tokens=500, thinking=True)
        self.assertTrue(parse_result(o["text"])["deep"])
        self.assertGreater(o["reasoning_chars"], 0)
        self.assertNotIn("先看对方", o["text"], "思考内容不进正文")


# ---------------------------------------------------------------- eq 包：真模型联调发现的两处
class EqFixTests(unittest.TestCase):
    def test_read_long_first_line_keeps_strategy(self):
        """读局两行、第一行超宽：逐行截宽，「策略」那行不被并进第一行截掉；答案出来后留下的是整行策略。"""
        r = Rig(roll=True)
        r.ds.reply = lambda kind, text: ("她的心思：突然转话题说组长，可能是想吐槽，也可能在试探你听不听\n"
                                         "策略：先替她骂组长\n疑点：20｜在吐槽") if kind == "read" else DS.reply(r.ds, kind, text)
        rw = tu.row(time.time() - 1, "对方", "我跟你说我们组长今天说我做的PPT")
        r.k._read(r.s, rw, {"start_pos": 7, "t_start": time.time() - 2})
        rec = r.st.of("ktv_read")[-1]
        self.assertEqual(len(rec["lines"]), 2, rec)
        self.assertTrue(rec["lines"][0].startswith("她的心思：") and rec["lines"][0].endswith("…"), rec["lines"])
        self.assertEqual(rec["lines"][1], "策略：先替她骂组长")

    def test_cont_drops_earlier_lines(self):
        """续写把稿里更早的行 / 分句再写一遍：去掉（不是只比最后 3 行）。"""
        r = Rig(roll=True, ktv={"cont_dup_sim": 0.75}, conts=["猜对了有奖励\n因为我今天确实有点惨\n你今天过得怎么样",
                                  "不过你今天忙到几点\n不过说真，猜对了我请你吃夜宵\n忙到连饭都没顾上吃，你呢\n猜错了也得请，那你想吃啥"])
        r.k.offer(r.s, 1, ["你猜，猜对了有奖励", "猜对了，我请你吃夜宵", "不过先说好，猜错了也得请", "因为我今天确实有点惨",
                           "忙到连饭都没顾上吃"], True, row=r.s.rows[-1])
        rr = r.k.round
        rr.state = "speaking"
        rr.freeze()
        r.k._cont(r.s, rr)
        self.assertEqual(rr.lines[5:], ["你今天过得怎么样"], rr.lines)
        r.k._cont(r.s, rr)                  # 相似（> cont_dup_sim，eq 包 0.75）整行去掉；行首重复的分句去掉留后半
        self.assertEqual(rr.lines[6:], ["不过你今天忙到几点", "那你想吃啥"], rr.lines)   # 「你呢」只剩半截：不要

    def test_factguard_baceng_idiom(self):
        """「八成是没审美」=「多半」，不是编的比例；「收入八成是广告」照旧查。"""
        from core import factguard
        k = factguard.Known("我们组长今天说我做的PPT像用脚做的")
        self.assertEqual(factguard.guard_lines(["组长八成是没审美"], k)[0], ["组长八成是没审美"])
        self.assertEqual(factguard.guard_lines(["收入八成是广告"], k)[0], ["收入X是广告"])


if __name__ == "__main__":
    unittest.main(verbosity=1)
