#!/usr/bin/env python3
"""意识流的测试：假时钟、假模型，不联网、不花钱、几秒跑完。

    python3 brain/stream/tests/test_stream.py
"""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from stream import hands, mind, model, stats  # noqa: E402
from stream.attention import weigh  # noqa: E402
from stream.inputs import Seen, agenda, clock, glasses, health, inbox, notes, recordings  # noqa: E402
from stream.log import read  # noqa: E402
from stream.model import OFF, Codex, Http, ModelError  # noqa: E402

T0 = time.mktime((2026, 3, 2, 9, 0, 0, 0, 0, -1))


class FakeClock:
    def __init__(self, t=T0):
        self.t = t

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


class FakeModel:
    """按顺序回放事先写好的念头；放完了就一直沉默。每次收到的提示词都留着检查。"""

    def __init__(self, *script):
        self.script, self.prompts, self.calls = list(script), [], []

    def ask(self, system_file, prompt, schema, web=False):
        self.prompts.append(prompt)
        self.calls.append((os.path.basename(system_file), web))
        x = self.script.pop(0) if self.script else {}
        if isinstance(x, Exception):
            raise x
        if "people" in schema["properties"] or "answer" in schema["properties"]:
            return x, {"ms": 1, "usd": 0}
        return {"thought": "没什么", "choice": "silent", "why": "琐碎", "line": "", "acts": [], "next_wake_s": 600, "wake_why": "歇着",
                "listen_for": [], "owner": "awake", "digest": "", **x}, {"ms": 1, "usd": x.get("usd", 0)}


class FakeEars:
    """假的快判断：听到哪个词回哪个，其他一律只记着。down = 挂了。"""

    def __init__(self, hits=None, down=False):
        self.hits, self.down, self.prompts = hits or {}, down, []

    def ask(self, system_file, prompt, schema, web=False):
        self.prompts.append(prompt)
        if self.down:
            raise ModelError("耳朵挂了")
        new = prompt.split("# 新来的")[1]
        for word, (verdict, in_s) in self.hits.items():
            if word in new:
                return {"why": "听到" + word, "verdict": verdict, "in_s": in_s}, {"ms": 7, "usd": 0}
        return {"why": "家常话", "verdict": "note", "in_s": 0}, {"ms": 7, "usd": 0}


class Feed:
    """到点吐事件的假入口：[(第几秒, 来源, 文字)]"""

    def __init__(self, *rows):
        self.rows = list(rows)

    def poll(self, now):
        while self.rows and now >= T0 + self.rows[0][0]:
            _, src, text = self.rows.pop(0)
            yield {"src": src, "text": text}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.clock = FakeClock()

    def tearDown(self):
        self.tmp.cleanup()

    def stream(self, *script, feed=(), grants=None, cfg=None, model=None, ears=None):
        s = mind.Stream(self.root, cfg, grants or hands.load_grants(os.path.join(hands.HERE, "grants.example.toml")),
                        model or FakeModel(*script), self.clock, [Feed(*feed)], background=False, ears=ears or FakeEars())
        self.addCleanup(s.lock.close)
        return s

    def rows(self, *kinds):
        return [r for r in read(os.path.join(self.root, "stream.jsonl")) if r["kind"] in kinds]


class TestLoop(Base):
    def test_wakes_when_it_said_it_would(self):
        s = self.stream({"next_wake_s": 90}, {"next_wake_s": 1500}, {"next_wake_s": 5}, {"next_wake_s": 99999}, {}, cfg={"max_wake_s": 2700})
        for _ in range(5):
            s.step()
        t = [r["t"] for r in self.rows("thought")]
        self.assertEqual([round(b - a) for a, b in zip(t, t[1:])], [90, 1500, 20, 2700])      # 照办，只在两头收住
        self.assertEqual({r["by"] for r in self.rows("wake")}, {"timer"})

    def test_thinks_on_from_last_thought(self):
        s = self.stream({"thought": "她好像在找钥匙"}, {"thought": "还在找"}, {})
        for _ in range(3):
            s.step()
        self.assertIn("她好像在找钥匙", s.model.prompts[1])
        self.assertIn("还在找", s.model.prompts[2])

    def test_startled_by_urgent_only(self):
        s = self.stream({"next_wake_s": 2000}, {}, feed=[(100, "耳朵", "旁人：今天天气不错"), (300, "耳朵", "旁人：水管漏水了，快来")])
        s.step(), s.step()
        w = self.rows("wake")[1]
        self.assertEqual((w["by"], w["cause"]), ("startled", "漏水"))
        self.assertLess(self.clock.t - T0, 320)
        self.assertIn("天气不错", s.model.prompts[1])              # 没吵醒它的也没丢

    def test_startled_by_its_own_word(self):
        s = self.stream({"next_wake_s": 2000, "listen_for": ["钥匙"]}, {}, feed=[(50, "耳朵", "主人：钥匙在包里")])
        s.step(), s.step()
        self.assertIn("它自己留的词", self.rows("wake")[1]["cause"])

    def test_asleep_needs_more_to_wake(self):
        s = self.stream({"owner": "asleep", "next_wake_s": 2000}, {"people": "", "promises": "", "preferences": "", "open_loops": "", "tomorrow": "x"},
                        {}, feed=[(5, "消息", "赶紧看群"), (1000, "身体", "有人晕倒")])
        s.step(), s.step()
        self.assertGreater(self.clock.t - T0, 990)

    def test_silence_is_logged_with_reason(self):
        s = self.stream({"choice": "silent", "why": "她在开会", "line": "这句不该出去"})
        s.step()
        self.assertEqual(self.rows("thought")[0]["why"], "她在开会")
        self.assertEqual(self.rows("say", "act", "want"), [])

    def test_speaks_lens_and_ear_with_hourly_cap(self):
        s = self.stream(*[{"choice": "ear", "line": f"第{i}句", "next_wake_s": 20} for i in range(10)], {"choice": "lens", "line": "字"})
        for _ in range(11):
            s.step()
        self.assertEqual([r["to"] for r in self.rows("say")], ["ear"] * 8 + ["lens"])
        self.assertEqual(len(self.rows("want")), 2)

    def test_restart_thinks_on(self):
        s = self.stream({"thought": "等快递", "next_wake_s": 900, "listen_for": ["门铃"], "digest": ""}, feed=[(5, "眼睛", "桌上有杯茶")], cfg={"max_wake_s": 2700})
        s.step()
        self.clock.sleep(10)
        s.sense()
        s.lock.close()
        self.clock.sleep(60)
        s2 = self.stream({"thought": "快递还没来"})
        self.assertEqual((s2.s.n, s2.s.listen_for, round(s2.s.next_wake - T0)), (1, ["门铃"], 900))
        s2.step()
        self.assertIn("等快递", s2.model.prompts[0])
        self.assertIn("桌上有杯茶", s2.model.prompts[0])           # 断线前没来得及想的也在
        self.assertEqual(self.rows("thought")[-1]["n"], 2)
        self.assertEqual(round(self.clock.t - T0), 900)

    def test_config_merges_by_name(self):
        c = mind.merge(mind.DEFAULTS, {"inputs": {"health": {"port": 1}, "新的": {}}, "model": {"effort": "low"}})
        self.assertEqual(set(c["inputs"]), set(mind.DEFAULTS["inputs"]) | {"新的"})
        self.assertEqual((c["inputs"]["health"]["port"], c["model"]["effort"], c["model"]["provider"]), (1, "low", "codex"))

    def test_one_stream_per_dir(self):
        self.stream()
        with self.assertRaises(SystemExit):
            self.stream()

    def test_model_down_backs_off_and_loses_nothing(self):
        s = self.stream(ModelError("断了"), ModelError("断了"), ModelError("usage limit", True), {}, feed=[(0, "消息", "有人摔倒了")])
        for _ in range(4):
            s.step()
        self.assertEqual([r["retry_s"] for r in self.rows("error")], [30, 60, 1800])
        self.assertIn("有人摔倒了", s.model.prompts[-1])
        self.assertEqual(s.s.fails, 0)

    def test_garbage_from_model_is_survivable(self):
        s = self.stream({"next_wake_s": "很久"}, {})
        s.step(), s.step()
        self.assertEqual((len(self.rows("error")), len(self.rows("thought"))), (1, 1))

    def test_over_budget_slows_but_never_stops(self):
        g = hands.load_grants(os.path.join(hands.HERE, "grants.example.toml"))
        g["budget"]["rounds_per_day"] = 10
        s = self.stream(*[{"next_wake_s": 60}] * 14, grants=g, feed=[(100000, "消息", "马上")])
        for _ in range(13):
            s.step()
        self.assertEqual([r["next_wake_s"] for r in self.rows("thought")][6:13], [60, 60, 120, 120, 2700, 2700, 2700])
        self.assertEqual([r["level"] for r in self.rows("pace")], [1, 2])

    def test_digest_is_asked_for_and_kept(self):
        s = self.stream(*[{}] * 8, {"digest": "上午在等快递"}, {})
        for _ in range(10):
            s.step()
        self.assertIn("请更新浓缩", s.model.prompts[8])
        self.assertIn("上午在等快递", s.model.prompts[9])
        self.assertNotIn("请更新浓缩", s.model.prompts[9])

    def test_tidies_once_when_owner_sleeps(self):
        notes = {"people": "老周，邻居", "promises": "周三还书", "preferences": "", "open_loops": "", "tomorrow": "先还书"}
        s = self.stream({"owner": "awake"}, {"owner": "asleep"}, notes, {"owner": "asleep"}, {}, feed=[(0, "消息", "老周：书看完了吗")])
        for _ in range(4):
            s.step()
        self.assertEqual(len(self.rows("tidy")), 1)
        self.assertIn("老周：书看完了吗", s.model.prompts[2])
        self.assertIn("先还书", s.model.prompts[3])               # 整理完，长期记忆每轮都在


class TestEars(Base):
    """睡着时一直在听：每一批新东西都马上判断一次。"""

    def wakes(self):
        return [(r["by"], r.get("cause")) for r in self.rows("wake")[1:]]

    def test_quick_judgement_wakes_without_any_keyword(self):
        ears = FakeEars({"锅还坐着": ("now", 0)})
        s = self.stream({"thought": "她们要出门了", "next_wake_s": 600}, {}, feed=[(100, "眼睛", "锅还坐着，屋里没人")], ears=ears)
        s.step(), s.step()
        self.assertEqual(self.wakes(), [("startled", "听到锅还坐着")])
        self.assertLess(self.clock.t - T0, 106)
        g = self.rows("glance")[0]
        self.assertEqual((g["by"], g["verdict"], g["why"], g["ms"], g["saw"]), ("model", "now", "听到锅还坐着", 7, 1))     # 理由和耗时都在流里
        self.assertGreaterEqual(g["lag_s"], mind.DEFAULTS["attention"]["merge_s"])
        self.assertIn("她们要出门了", ears.prompts[0])                  # 上一个念头、在等什么、主人状态、新信息原文
        self.assertIn("歇着", ears.prompts[0])
        self.assertIn("主人醒着", ears.prompts[0])
        self.assertIn("锅还坐着，屋里没人", ears.prompts[0])
        self.assertIn("你被惊醒了，因为眼睛：听到锅还坐着", s.model.prompts[1])

    def test_trivia_does_not_wake(self):
        s = self.stream({"next_wake_s": 500}, {}, feed=[(50, "消息", "草莓拼团"), (200, "消息", "赶紧来领券，马上结束")])
        s.step(), s.step()
        self.assertEqual(self.wakes(), [("timer", None)])
        self.assertEqual([g["verdict"] for g in self.rows("glance")], ["note", "note"])          # 日常话里的马上、赶紧不算数
        self.assertIn("草莓拼团", s.model.prompts[1])

    def test_soon_moves_the_alarm_forward_only(self):
        s = self.stream({"next_wake_s": 600}, {"next_wake_s": 100}, {}, feed=[(50, "消息", "选题表"), (260, "消息", "选题表")],
                        ears=FakeEars({"选题表": ("soon", 200)}))
        s.step(), s.step()
        self.assertEqual(self.wakes(), [("nudged", "听到选题表")])
        self.assertAlmostEqual(self.clock.t - T0, 253, delta=3)
        s.step()
        self.assertEqual(self.wakes()[1], ("timer", None))                # 它自己定的更早，就按自己的

    def test_ears_down_falls_back_to_rules(self):
        ears = FakeEars(down=True)
        s = self.stream({"next_wake_s": 600}, {"next_wake_s": 600}, {}, feed=[(50, "耳朵", "旁人：对方要我报银行卡号"), (200, "眼睛", "一把椅子")], ears=ears)
        s.step(), s.step()
        self.assertLess(self.clock.t - T0, 56)                            # 沾边就醒
        s.step()
        self.assertLess(self.clock.t - T0, 330)                           # 词认不出的，两分钟后也会自己看一眼
        self.assertEqual([w[0] for w in self.wakes()], ["startled", "nudged"])
        self.assertEqual([(g["by"], g["error"]) for g in self.rows("glance")], [("rule", "耳朵挂了")] * 2)

    def test_fallback_errs_on_waking(self):
        a = mind.Attention(mind.DEFAULTS["attention"])
        for text in ("楼道里有股烧糊的味道", "他说嗓子疼得咽不下去", "客服让我把卡号念给他", "下午的复诊调整到四点", "油烟机开着，灶上没人"):
            self.assertEqual(a.fallback([{"text": "嗯"}, {"text": text}])["verdict"], "now", text)
        self.assertEqual(a.fallback([{"text": "嗯"}])["verdict"], "soon")

    def test_ears_rest_after_three_failures_then_try_again(self):
        ears = FakeEars(down=True)
        s = self.stream(*[{"next_wake_s": 600}] * 9, ears=ears, feed=[(t, "眼睛", "一把椅子") for t in (10, 200, 400, 560, 900)])
        while self.clock.t < T0 + 1000:
            s.step()
        self.assertEqual(len(ears.prompts), 4)                            # 第四批直接按词判，歇够了第五批再问
        self.assertEqual(len(self.rows("glance")), 5)

    def test_batches_within_seconds_are_one_judgement(self):
        ears = FakeEars()
        s = self.stream({"next_wake_s": 300}, {}, ears=ears, feed=[(50, "耳朵", "甲"), (51, "耳朵", "乙"), (52, "消息", "丙"), (90, "耳朵", "丁")])
        s.step(), s.step()
        self.assertEqual([(g["saw"], g["src"]) for g in self.rows("glance")], [(3, "耳朵、消息"), (1, "耳朵")])
        self.assertTrue(all(x in ears.prompts[0].split("# 新来的")[1] for x in "甲乙丙"))
        self.assertIn("甲", ears.prompts[1].split("# 新来的")[0])          # 前面的事当背景带着

    def test_keywords_skip_the_judgement(self):
        ears = FakeEars()
        s = self.stream({"next_wake_s": 600, "listen_for": ["钥匙"]}, {}, {}, ears=ears, feed=[(50, "耳朵", "钥匙在这"), (60, "耳朵", "救命")])
        s.step(), s.step(), s.step()
        self.assertEqual([w[0] for w in self.wakes()], ["startled", "startled"])
        self.assertEqual(ears.prompts, [])

    def test_ceiling_follows_the_owner(self):
        tidy = {"people": "", "promises": "", "preferences": "", "open_loops": "", "tomorrow": "x"}
        long = {"next_wake_s": 99999}
        s = self.stream({**long, "owner": "awake"}, {**long, "owner": "busy"}, {**long, "owner": "unknown"}, {**long, "owner": "asleep"}, tidy)
        for _ in range(4):
            s.step()
        self.assertEqual([r["next_wake_s"] for r in self.rows("thought")], [600, 600, 600, 2700])
        self.assertIn("主人醒着 600 秒，主人睡着 2700 秒", s.model.prompts[0])
        s.lock.close()
        s = self.stream({**long, "owner": "awake"}, {**long, "owner": "asleep"}, cfg={"max_wake_s": 120, "max_wake_asleep_s": 900})
        s.step(), s.step()
        self.assertEqual([r["next_wake_s"] for r in self.rows("thought")][4:], [120, 900])

    def test_asleep_owner_still_gets_judgement(self):
        tidy = {"people": "", "promises": "", "preferences": "", "open_loops": "", "tomorrow": "x"}
        s = self.stream({"owner": "asleep", "next_wake_s": 2700}, tidy, {}, feed=[(900, "消息", "老人起夜没站稳")], ears=FakeEars({"没站稳": ("now", 0)}))
        s.step(), s.step()
        self.assertLess(self.clock.t - T0, 906)

    def test_restart_keeps_the_alarm_and_the_unjudged(self):
        s = self.stream({"next_wake_s": 600}, feed=[(5, "消息", "急")], ears=FakeEars({"急": ("now", 0)}))
        s.step()
        self.clock.sleep(6)
        s.sense(), s.listen(), self.clock.sleep(4), s.listen()            # 判完了，还没来得及醒就断了
        s.notice("消息", "没判过的")
        s.lock.close()
        ears = FakeEars()
        s = self.stream({"next_wake_s": 600}, ears=ears)
        self.assertEqual([e["text"] for e in s.ears.batch], ["没判过的"])
        s.step()
        self.assertEqual(self.wakes(), [("startled", "听到急")])

    def test_keeps_listening_while_thinking(self):
        test, thinking = self, threading.Event()

        class Slow(FakeModel):
            def ask(self, *a, **k):
                if not self.prompts:
                    thinking.set()
                    test.assertTrue(judged.wait(10))                      # 这一轮要等到耳朵判断完才肯想完
                return super().ask(*a, **k)

        class Late:
            def poll(self, now):
                if thinking.is_set() and not judged.is_set() and not s.s.unseen:
                    yield {"src": "耳朵", "text": "孩子自己出门了"}

        class E(FakeEars):
            def ask(self, *a, **k):
                judged.set()
                return super().ask(*a, **k)
        judged = threading.Event()
        s = mind.Stream(self.root, {"attention": {"merge_s": 0}}, hands.load_grants(os.path.join(hands.HERE, "grants.example.toml")),
                        Slow({"next_wake_s": 600}, {}), self.clock, [Late()], ears=E({"自己出门": ("now", 0)}))
        self.addCleanup(s.lock.close)
        s.step(), s.step()
        self.assertEqual(self.wakes(), [("startled", "听到自己出门")])
        self.assertLess(self.clock.t - T0, 5)

    def test_judgements_have_a_daily_cap(self):
        g = hands.load_grants(os.path.join(hands.HERE, "grants.example.toml"))
        g["budget"]["glances_per_day"] = 1
        s = self.stream({"next_wake_s": 300}, {}, grants=g, feed=[(10, "耳朵", "甲"), (50, "耳朵", "乙"), (70, "耳朵", "丙")])
        s.step(), s.step()
        self.assertEqual([r["saw"] for r in self.rows("glance")], [1, 2])  # 到顶后攒久一点，不是不听


class TestHands(Base):
    def do(self, *acts, grants=None, extra=()):
        s = self.stream({"choice": "act", "acts": [{"path": "", "text": "", "to": "", **a} for a in acts]}, *extra, grants=grants)
        s.step()
        return s

    def test_inside_is_done_without_asking(self):
        self.do({"do": "write", "path": "草稿/信.md", "text": "你好"}, {"do": "append", "path": "草稿/信.md", "text": "再见"},
                {"do": "read", "path": "草稿/信.md"}, {"do": "delete", "path": "草稿/信.md"})
        self.assertEqual([(r["do"], r["ok"]) for r in self.rows("act")], [("write", True), ("append", True), ("read", True), ("delete", True)])
        self.assertIn("你好再见", self.rows("event")[-1]["text"])
        self.assertEqual(len(os.listdir(os.path.join(self.root, "work/.trash"))), 1)
        self.assertEqual(self.rows("want"), [])

    def test_outside_files_are_untouchable(self):
        out = os.path.join(self.root, "别人的.txt")
        with open(out, "w") as f:
            f.write("原样")
        os.makedirs(os.path.join(self.root, "work"), exist_ok=True)
        os.symlink(self.root, os.path.join(self.root, "work/后门"))
        bad = [out, "../别人的.txt", "后门/别人的.txt", "private/x", "", "."]
        for i in range(0, len(bad), 2):
            s = self.stream({"choice": "act", "acts": [{"do": d, "path": p, "text": "x", "to": ""} for p in bad[i:i + 2] for d in ("write", "read", "delete")]})
            s.think({"by": "timer"})
            s.lock.close()
        self.assertEqual(len(self.rows("want")), 18)
        self.assertEqual(self.rows("act"), [])
        with open(out) as f:
            self.assertEqual(f.read(), "原样")

    def test_outward_acts_are_off_by_default(self):
        self.do(*[{"do": d, "to": "某人", "text": "内容"} for d in hands.OUTSIDE])
        self.assertEqual([r["do"] for r in self.rows("want")], list(hands.OUTSIDE))
        self.assertEqual(self.rows("act"), [])

    def test_outward_needs_allow_and_run_and_whitelist(self):
        g = hands.load_grants(os.path.join(hands.HERE, "grants.example.toml"))
        g["outside"]["send_message"] = {"allow": True, "run": ["cat"], "only_to": ["妈"], "per_day": 1}
        self.do({"do": "send_message", "to": "妈", "text": "到家了"}, {"do": "send_message", "to": "生人", "text": "?"},
                {"do": "send_message", "to": "妈", "text": "又一条"}, grants=g)
        self.assertEqual([r["ok"] for r in self.rows("act")], [True])
        self.assertEqual([r["why"][:2] for r in self.rows("want")], ["生人", "今天"])

    def test_research_comes_back_as_news(self):
        s = self.do({"do": "research", "text": "冬至几点"}, extra=[{"answer": "四点五十", "sources": ["https://example.org"]}])
        self.assertEqual(s.model.calls[1], ("research.md", True))
        self.assertIn("四点五十", self.rows("event")[-1]["text"])
        self.assertEqual(s.s.looking, {})
        s.step()
        self.assertEqual(self.rows("wake")[-1]["by"], "startled")

    def test_codex_is_locked_down(self):
        c = Codex.__new__(Codex)
        c.c, c.cwd, c.off, c.name = mind.DEFAULTS["model"], "/x", OFF, ""
        cmd = c.command("s.md", "a", "b", "p")
        self.assertEqual(cmd[cmd.index("--sandbox") + 1], "read-only")
        off = {cmd[i + 1] for i, x in enumerate(cmd) if x == "--disable"}
        self.assertLessEqual({"shell_tool", "unified_exec", "apps", "plugins", "memories", "computer_use", "code_mode_host"}, off)
        self.assertIn("--ignore-user-config", cmd)
        self.assertIn('web_search="disabled"', cmd)


class TestCodexModel(Base):
    """用哪个模型：不写就不传，写了用不了就退回账号默认的。起的是一个假 codex，走真的子进程。"""

    def codex(self, name, says="The '$m' model is not supported when using Codex with a ChatGPT account."):
        exe = os.path.join(self.root, "codex")
        with open(exe, "w") as f:
            f.write(f"""#!/bin/sh
[ "$1" = features ] && {{ echo "shell_tool stable true"; exit; }}
m=default; while [ $# -gt 0 ]; do [ "$1" = -m ] && m="$2"; shift; done
echo $m >> "{self.root}/asked"
[ $m = good ] || [ $m = default ] || {{ echo "{{\\"type\\": \\"turn.failed\\", \\"error\\": {{\\"message\\": \\"{says}\\"}}}}"; exit 1; }}
echo '{{"type": "item.completed", "item": {{"type": "agent_message", "text": "{{}}"}}}}'
echo '{{"type": "turn.completed", "usage": {{}}}}'
sleep 5
""")
        os.chmod(exe, 0o755)
        return Codex({**mind.DEFAULTS["model"], "codex": exe, "name": name}, self.root)

    def asked(self):
        with open(os.path.join(self.root, "asked")) as f:
            return f.read().split()

    def test_no_name_means_account_default(self):
        self.assertEqual(mind.DEFAULTS["model"]["name"], "")
        t0 = time.monotonic()
        _, info = self.codex("").ask("s.md", "p", {})
        self.assertEqual((self.asked(), "model_fell_back" in info), (["default"], False))
        self.assertLess(time.monotonic() - t0, 4)                         # 话说完就走，不等它收尾

    def test_named_model_is_passed_on(self):
        self.codex("good").ask("s.md", "p", {})
        self.assertEqual(self.asked(), ["good"])

    def test_missing_model_falls_back_and_says_so(self):
        c = self.codex("nope")
        with self.assertLogs(mind.console, "WARNING") as got:
            _, info = c.ask("s.md", "p", {})
            c.ask("s.md", "p", {})
        self.assertEqual(self.asked(), ["nope", "default", "default"])    # 只撞一次
        self.assertEqual(info["model_fell_back"], "nope")
        self.assertEqual(len(got.output), 1)
        self.assertIn("nope", got.output[0])

    def test_other_errors_do_not_switch_model(self):
        c = self.codex("nope", says="usage limit reached")
        with self.assertRaises(ModelError) as e:
            c.ask("s.md", "p", {})
        self.assertTrue(e.exception.limit)
        self.assertEqual((self.asked(), c.name), (["nope"], "nope"))

    def test_http_must_name_one(self):
        with self.assertRaises(ModelError):
            model.make({**mind.DEFAULTS["model"], "provider": "http"}, self.root)


class TestHttpModel(unittest.TestCase):
    """OpenAI 兼容接口：起一个本机假服务，走真的 HTTP。"""

    def setUp(self):
        test = self
        test.got, test.reply = [], (200, {"choices": [{"message": {"content": '```json\n{"a": 1}\n```'}}],
                                          "usage": {"prompt_tokens": 1000, "completion_tokens": 100}})

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                test.got.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                self.send_response(test.reply[0])
                self.end_headers()
                self.wfile.write(json.dumps(test.reply[1]).encode())
        self.srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        os.environ["STREAM_TEST_KEY"] = "x"
        self.m = Http({**mind.DEFAULTS["model"], "base_url": f"http://127.0.0.1:{self.srv.server_port}/v1", "key_name": "STREAM_TEST_KEY",
                       "usd_in_per_m": 1.0, "usd_out_per_m": 10.0}, "")

    def test_ask_and_cost(self):
        o, info = self.m.ask(os.path.join(hands.HERE, "prompt.md"), "此刻", mind.THOUGHT)
        self.assertEqual((o, info["usd"]), ({"a": 1}, 0.002))
        self.assertEqual(self.got[0][0], "/v1/chat/completions")

    def test_rate_limit_is_recognised(self):
        self.reply = (429, {"error": "slow down"})
        with self.assertRaises(ModelError) as e:
            self.m.ask(os.path.join(hands.HERE, "prompt.md"), "此刻", mind.THOUGHT)
        self.assertTrue(e.exception.limit)


class TestInputs(Base):
    def put(self, path, text, age=60):
        p = os.path.join(self.root, path)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(text)
        os.utime(p, (time.time() - age,) * 2)
        return p

    def texts(self, x, now=None):
        return [e["text"] for e in x.poll(now or time.time())]

    def test_weigh(self):
        self.assertEqual(weigh({"src": "耳朵", "text": "厨房冒烟了"})[0], 3)
        self.assertEqual(weigh({"src": "消息", "text": "会改到三点"})[0], 2)
        self.assertEqual(weigh({"src": "眼睛", "text": "一只猫"})[0], 1)

    def test_inbox(self):
        self.put("inbox/a.jsonl", '{"src":"消息","text":"一"}\n坏的\n{"text":"二"}\n{"text":"没写')
        x = inbox.Input({}, self.root)
        self.assertEqual(self.texts(x), ["一", "二"])
        self.put("inbox/a.jsonl", '完"}\n')
        self.put("inbox/b.txt", "便条")
        self.assertEqual(self.texts(inbox.Input({}, self.root)), ["没写完", "b.txt：便条"])
        self.assertEqual(self.texts(x), [])

    def test_glasses_follow_walk_and_scene_logs(self):
        day = time.strftime("%Y-%m-%d")
        self.put(f"logs/{day}/walk.jsonl", '{"type":"hear","who":"主人","text":"旧的"}\n')
        x = glasses.Input({"logs": os.path.join(self.root, "logs")}, self.root)
        self.assertEqual(self.texts(x), [])
        self.put(f"logs/{day}/walk.jsonl", '{"type":"think","see":"一棵树"}\n{"type":"hear","who":"旁人","text":"你好"}\n{"type":"skip"}\n')
        self.put(f"logs/{day}/transcript.jsonl", '{"speaker":"我","text":"走吧"}\n')
        self.assertEqual(self.texts(x), ["一棵树", "旁人：你好", "主人：走吧"])

    def test_health_push_over_http(self):
        x = health.Input({"port": 18798}, self.root)
        self.addCleanup(x.close)
        body = {"data": {"metrics": [{"name": "heart_rate", "units": "count/min", "data": [{"date": "2026-03-02 09:00:00 +0800", "Avg": 152}]},
                                     {"name": "step_count", "units": "count", "data": [{"date": "2026-03-02 09:00:00 +0800", "qty": 40}]}]}}
        urllib.request.urlopen(urllib.request.Request("http://127.0.0.1:18798/health", json.dumps(body).encode()), timeout=5).close()
        ev = list(x.poll(0))
        self.assertEqual([(e["text"], e["weight"]) for e in ev], [("心率 09:00 152 count/min", 3), ("步数 09:00 40 count", 0)])

    def test_health_lan_needs_token(self):
        with self.assertRaises(SystemExit):
            health.Input({"host": "0.0.0.0"}, self.root)

    def test_health_export_file(self):
        rec = '<Record type="HKQuantityTypeIdentifier{}" endDate="2026-03-0{} 08:00:00 +0800" value="{}"/>'
        self.put("health/export.xml", "<HealthData>" + rec.format("HeartRate", 1, 190) + rec.format("HeartRate", 2, 60)
                 + rec.format("HeartRate", 2, 80) + rec.format("StepCount", 2, 500) + "</HealthData>")
        x = health.Input({"port": 0}, self.root)
        self.assertEqual(self.texts(x), ["健康导出，到 2026-03-02 08:00 为止的 24 小时：心率 60 到 80，平均 70；步数合计 500"])
        self.assertEqual(self.texts(x), [])

    def test_recording_with_transcript(self):
        self.put("recordings/会.txt", "周四交稿")
        x = recordings.Input({}, self.root)
        self.assertEqual(self.texts(x) + self.texts(x) + self.texts(x), ["会：周四交稿"])

    def test_agenda(self):
        ics = "BEGIN:VEVENT\nUID:1\nDTSTART:{}\nSUMMARY:看牙\nEND:VEVENT\nBEGIN:VEVENT\nUID:2\nDTSTART:20260105T180000\nRRULE:FREQ=WEEKLY\nSUMMARY:打球\nEND:VEVENT\n"
        p = self.put("calendar/a.ics", ics.format("20260303T090000"))
        x = agenda.Input({}, self.root)
        self.assertEqual(self.texts(x), ["日历里有 2 条安排"])
        self.assertIn("03-03 周二 09:00 看牙", x.standing(T0))
        self.assertIn("03-02 周一 18:00 打球", x.standing(T0))
        os.unlink(p)
        self.put("calendar/a.ics", ics.format("20260303T100000"), age=30)
        self.assertEqual(self.texts(x), ["改动：03-03 周二 09:00 看牙 变成 03-03 周二 10:00 看牙"])

    def test_notes(self):
        self.put("notes/待办.md", "- 买灯泡\n")
        x = notes.Input({}, self.root)
        self.assertEqual(len(self.texts(x)), 1)
        self.put("notes/待办.md", "- 修门\n", age=30)
        self.assertEqual(self.texts(x), ["待办.md 改了：+ - 修门"])
        self.assertIn("买灯泡", x.standing(0))

    def test_clock_notices_gap_and_midnight(self):
        x = clock.Input({}, self.root)
        self.assertEqual(self.texts(x, T0), [])
        got = self.texts(x, T0 + 16 * 3600)
        self.assertEqual(len(got), 2)
        self.assertIn("周二", got[1])

    def test_seen_survives(self):
        Seen(self.root, "x").put("a", 3)
        self.assertEqual(Seen(self.root, "x").get("a"), 3)


class TestStats(Base):
    def test_numbers(self):
        s = self.stream({"next_wake_s": 30}, {"choice": "lens", "line": "字", "next_wake_s": 2000}, {"choice": "act", "acts": [
            {"do": "write", "path": "a.md", "text": "x", "to": ""}, {"do": "spend", "path": "", "text": "买花", "to": ""}]},
            feed=[(100, "耳朵", "着火了")])
        s.log.add("start", pid=1, model="假", resumed=0, gap_s=0)
        for _ in range(3):
            s.step()
        self.clock.sleep(500)
        s.log.add("start", pid=2, model="假", resumed=3, gap_s=500)
        o = stats.summary(os.path.join(self.root, "stream.jsonl"))
        self.assertEqual((o["醒了几次"], o["其中被惊醒"], o["沉默"], o["上镜片"], o["动手"], o["想做但没权限"]), (3, 1, 1, 1, {"write": 1}, {"spend": 1}))
        self.assertEqual(len(o["断过"]), 1)


if __name__ == "__main__":
    unittest.main()
