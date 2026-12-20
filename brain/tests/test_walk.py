#!/usr/bin/env python3
"""漫游陪伴（core/walk.py）单测：画面差异、输出解析 / 切块、节奏状态机（假时钟）、WalkMode（假手机 / 假模型 / 假朗读）。

  python3 brain/tests/test_walk.py -v
不联网、不花钱、不碰手机。
"""
import copy
import io
import os
import sys
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
BRAIN = os.path.dirname(HERE)
sys.path.insert(0, BRAIN)

from core import walk as W  # noqa: E402
from core.config import load_config  # noqa: E402

SCENE = os.path.join(HERE, "fixtures", "scene.jpg")
PHOTOS = [os.path.join(HERE, "fixtures", "street.jpg")]


def jpeg(path):
    with open(path, "rb") as f:
        return f.read()


def variant(data, bright=1.0, shift=0):
    from PIL import Image, ImageEnhance
    im = Image.open(io.BytesIO(data)).convert("RGB")
    if bright != 1.0:
        im = ImageEnhance.Brightness(im).enhance(bright)
    if shift:
        im = im.transform(im.size, Image.AFFINE, (1, 0, shift, 0, 1, 0))
    b = io.BytesIO()
    im.save(b, "JPEG", quality=80)
    return b.getvalue()


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t

    def tick(self, s):
        self.t += s
        return self.t


# ================================================================ 画面差异
class TestDiff(unittest.TestCase):
    def test_same_and_small_changes_below_thr(self):
        d = jpeg(SCENE)
        a = W.frame_sig(d)
        self.assertEqual(W.frame_diff(a, W.frame_sig(d)), 0.0)
        for v in (variant(d, bright=1.15), variant(d, bright=0.7), variant(d, shift=2), variant(d, shift=8)):
            diff = W.frame_diff(a, W.frame_sig(v))
            self.assertLess(diff, 0.2, f"亮度 / 平移 1～2 像素不该算画面变化：{diff}")

    def test_different_scenes_above_thr(self):
        files = [SCENE] + PHOTOS
        self.assertGreaterEqual(len(files), 2)
        sigs = [W.frame_sig(jpeg(f)) for f in files]
        for i in range(len(sigs)):
            for j in range(i + 1, len(sigs)):
                self.assertGreater(W.frame_diff(sigs[i], sigs[j]), 0.2, f"{files[i]} vs {files[j]}")

    def test_dhash_fallback(self):
        self.assertEqual(W.frame_diff(0b1010, 0b1010), 0.0)
        self.assertAlmostEqual(W.frame_diff(0, 0xFF), 8 / 40, places=3)
        self.assertIsNone(W.frame_diff(None, 3))


# ================================================================ 解析 / 切块 / 折行
class TestParse(unittest.TestCase):
    def test_parse_say(self):
        o = W.parse_out("看见：街角·咖啡店·排队\n说：这家排好长。你要不要也来一杯？")
        self.assertEqual(o["see"], "街角·咖啡店·排队")
        self.assertEqual(o["say"], "这家排好长。你要不要也来一杯？")
        self.assertIsNone(o["skip"])

    def test_parse_skip_and_type(self):
        o = W.parse_out("看见：走廊\n不说：没什么新东西")
        self.assertIsNone(o["say"])
        self.assertEqual(o["skip"], "没什么新东西")
        o = W.parse_out("**看见：** 餐桌\n字：她问的是周末\n字：可以说周六有空\n字：第三行不要")
        self.assertEqual(o["lines"], ["她问的是周末", "可以说周六有空"])
        self.assertEqual(o["see"], "餐桌")

    def test_saystream_chunks(self):
        ss = W.SayStream(first_min=4)
        out = []
        full = "看见：路口\n说：哎前面那只狗，好像在等人。它一直盯着门口"
        for i in range(1, len(full) + 1):
            out += ss.feed(full[:i])
        out += ss.feed(full, final=True)
        self.assertEqual(out, ["哎前面那只狗，", "好像在等人。", "它一直盯着门口"])

    def test_clean_and_wrap(self):
        self.assertEqual(W.clean_say("「（笑）你看那边！」"), "你看那边！")
        lines = W.wrap_lines("这家咖啡店门口排了好长的队，看起来挺受欢迎的，要不要也去试试看呢？", 20, 2)
        self.assertLessEqual(len(lines), 2)
        for ln in lines:
            self.assertLessEqual(W.disp_width(ln), 20)
        self.assertTrue(lines[-1].endswith("？"))

    def test_similar(self):
        self.assertGreater(W.similar("前面那只狗好可爱", "前面那只狗真可爱"), 0.6)
        self.assertLess(W.similar("前面那只狗好可爱", "天快黑了，早点回去"), 0.3)


# ================================================================ 节奏状态机
def pacer(**over):
    c = dict(load_config()["walk"])
    c.update(over)
    return W.Pacer(c, t0=0.0)


def talk(p, who, t0, secs):
    t = t0
    while t < t0 + secs - 1e-6:
        t = round(t + 0.1, 3)
        p.frame(who, t)
    return t


class TestPacer(unittest.TestCase):
    def test_barge_in_hush_only_while_speaking(self):
        p = pacer()
        self.assertIsNone(p.wearer_voice(10.0, onset=True))
        p.talked("reply", 10.0, 14.0)
        self.assertEqual(p.wearer_voice(11.0, onset=True), "hush")
        p.hushed(11.0)
        self.assertFalse(p.speaking(11.1))

    def test_reply_always(self):
        p = pacer()
        p.talked("proactive", 100.0, 103.0)
        self.assertEqual(p.wearer_utt(103.5, "那是什么店"), "reply")         # 刚说完、min_gap 内照样回
        self.assertEqual(p.wearer_utt(104.0, "嗯"), "short")
        ok, _ = p.may_voice("reply", 104.0)
        self.assertTrue(ok)
        self.assertIsNone(p.may_voice("reply", 104.0, wearer_talking=True)[0])   # 主人又开口：等他说完

    def test_min_gap_for_proactive(self):
        p = pacer()
        p.new_scene(100.0)
        self.assertEqual(p.next_action(100.0)[0], "proactive")
        p.started("proactive", 100.0)
        p.talked("proactive", 101.0, 104.0)
        p.new_scene(110.0)
        act = p.next_action(110.0)
        self.assertEqual(act[0], "observe")          # 画面又变了，但离上次主动不到 20 秒：只看不说
        self.assertIn("离上次主动不够久", act[1])
        p.started("observe", 110.0)
        p.new_scene(115.0)
        self.assertIsNone(p.next_action(115.0))      # 只看也有间隔
        self.assertEqual(p.next_action(121.5)[0], "proactive")

    def test_no_interjection_while_others_talk(self):
        p = pacer()
        end = talk(p, "other", 50.0, 2.0)
        p.new_scene(end)
        self.assertEqual(p.next_action(end + 1)[0], "observe")
        self.assertFalse(p.may_voice("proactive", end + 1)[0])
        self.assertEqual(p.next_action(end + 8.5)[0], "proactive")

    def test_wearer_answering_someone_else_is_aside(self):
        p = pacer()
        end = talk(p, "other", 50.0, 2.0)
        self.assertEqual(p.wearer_utt(end + 3.0, "有的，前面左转", t_start=end + 0.8), "aside")   # 刚回旁人：不插嘴
        self.assertEqual(p.wearer_utt(end + 4.0, "Nova，你看呢", t_start=end + 3.5), "reply")      # 叫名字照回
        self.assertEqual(p.wearer_utt(end + 12.0, "前面怎么走", t_start=end + 10.0), "reply")      # 旁人早不说了

    def test_wearer_talking_blocks_proactive(self):
        p = pacer()
        end = talk(p, "wearer", 50.0, 1.0)
        p.new_scene(end)
        self.assertNotEqual((p.next_action(end + 0.5) or ("",))[0], "proactive")
        self.assertFalse(p.may_voice("proactive", end + 0.3)[0])

    def test_text_mode_entry_type_and_name_exit(self):
        p = pacer()
        t = talk(p, "other", 10.0, 1.0)
        t = talk(p, "wearer", t + 0.8, 1.0)
        p.update(t)
        self.assertEqual(p.mode, W.VOICE)            # 只交替 1 次
        t = talk(p, "other", t + 0.8, 1.0)
        p.update(t)
        self.assertEqual(p.mode, W.TEXT)
        self.assertEqual(p.pop_events()[0][0], W.TEXT)
        self.assertFalse(p.may_voice("reply", t)[0])
        self.assertEqual(p.wearer_utt(t, "我觉得周末可以"), "aside")
        self.assertEqual(p.other_utt(t + 1, "那你周六有空吗"), "type")
        self.assertEqual(p.next_action(t + 1)[0], "type")
        p.started("type", t + 1)
        self.assertIsNone(p.next_action(t + 2))
        self.assertEqual(p.wearer_utt(t + 3, "nova 你帮我想想"), "reply")
        self.assertEqual(p.mode, W.VOICE)
        self.assertIn("叫了名字", p.pop_events()[0][1])
        p.update(t + 3.5)
        self.assertEqual(p.mode, W.VOICE)            # 叫名字后旧的对话证据作废，不会立刻又回旁听

    def test_text_mode_exits(self):
        p = pacer()
        t = 10.0
        for who in ("other", "wearer", "other", "wearer"):
            t = talk(p, who, t + 0.8, 1.0)
        p.update(t)
        self.assertEqual(p.mode, W.TEXT)
        talk(p, "wearer", t + 5, 1.0)                  # 主人还在说，但旁人走了
        p.update(t + 15)
        self.assertEqual(p.mode, W.TEXT)
        p.update(t + 20.1)
        self.assertEqual(p.mode, W.VOICE)
        self.assertIn("没声音", p.pop_events()[-1][1])
        p2 = pacer()
        t = 10.0
        for who in ("other", "wearer", "other"):
            t = talk(p2, who, t + 0.8, 1.0)
        p2.update(t)
        self.assertEqual(p2.mode, W.TEXT)
        p2.update(t + 12.1)
        self.assertEqual(p2.mode, W.VOICE)
        self.assertIn("安静", p2.pop_events()[-1][1])

    def test_short_noise_not_counted(self):
        p = pacer()
        t = 10.0
        for i in range(8):
            p.frame("other" if i % 2 else "wearer", t)      # 一帧一帧的杂声不算一段话
            t += 1.0
        p.update(t)
        self.assertEqual(p.mode, W.VOICE)

    def test_quiet_backoff(self):
        p = pacer()
        p.free_spoken(10.0)
        p.talked("proactive", 10.0, 12.0)
        self.assertEqual(p.gap_now(), 10)
        p.free_spoken(25.0)                           # 上一句主人没接
        p.talked("proactive", 25.0, 27.0)
        p.free_spoken(45.0)
        p.talked("proactive", 45.0, 47.0)
        self.assertEqual(p.unanswered, 2)
        self.assertAlmostEqual(p.gap_now(), 10 * 1.7 ** 2)
        p.new_scene(60.0)
        self.assertEqual(p.next_action(60.0)[0], "observe")   # 离上次 15 秒 < 28.9 秒：只看
        p.wearer_utt(61.0, "嗯是挺好看的")
        self.assertEqual(p.unanswered, 0)
        self.assertEqual(p.gap_now(), 10)
        for i in range(10):
            p.free_spoken(100.0 + i * 100)
            p.talked("proactive", 100.0 + i * 100, 101.0 + i * 100)
        self.assertEqual(p.gap_now(), 90)                     # 封顶

    def test_idle_and_pause(self):
        p = pacer()
        self.assertIsNone(p.next_action(30.0))
        self.assertEqual(p.next_action(41.0)[0], "idle")
        p.paused = True
        self.assertIsNone(p.next_action(200.0))
        self.assertFalse(p.may_voice("reply", 200.0)[0])


# ================================================================ 手机定位
class FakeLocPhone:
    """假手机：location() 按队列回（dict 或异常），队列空了重复最后一个。"""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def location(self, max_age_s=30, timeout_ms=4000):
        self.calls.append((max_age_s, timeout_ms))
        r = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(r, Exception):
            raise r
        return dict(r)


class FakeBudget:
    def __init__(self, ok=True):
        self.ok, self.spent = ok, []

    def usd_ok(self):
        return self.ok

    def add_usd(self, usd, what=""):
        self.spent.append((usd, what))


class FakeNearbyPut:
    def __init__(self):
        self.cache = {}

    def put(self, place, items):
        self.cache[place] = list(items)

    def get(self, place):
        return list(self.cache.get(place, []))


def at(lat, lon, **kw):
    return dict({"ok": True, "lat": lat, "lon": lon, "acc_m": 20.0, "age_s": 3.0, "provider": "gps", "how": "last"}, **kw)


def north(lat, m):
    return lat + m / 111195.0


LAT0, LON0 = 30.00701234, 120.00345678


class LocRig:
    def __init__(self, *replies, resolve=None, budget=None, **walk_over):
        import tempfile
        self.clock = Clock()
        cfg = copy.deepcopy(load_config())
        cfg["walk"].update(walk_over)
        self.cfg, self.store, self.nearby = cfg, FakeStore(), FakeNearbyPut()
        self.phone = FakeLocPhone(*replies)
        self.resolved = []
        self.resolve_out = resolve or ("云州市临溪区青石路附近", [{"name": "青石大楼", "what": "老建筑", "dist": "300 米"}],
                                       {"grounded": True, "tries": 1, "usage": {"promptTokenCount": 100},
                                        "raw": "位置：云州市临溪区青石路附近\n- 青石大楼｜老建筑｜300 米", "queries": ["经纬度 30.00512,120.00789 附近"]})
        self.budget = budget
        self.src = W.PhonePlace(self.phone, cfg, store=self.store, budget=budget, nearby=self.nearby, clock=self.clock,
                                resolve_fn=self.resolve, geo_path=os.path.join(tempfile.mkdtemp(), "geo.json"))

    def resolve(self, lat, lon, acc):
        self.resolved.append((lat, lon))
        out = self.resolve_out(lat, lon) if callable(self.resolve_out) else self.resolve_out
        if isinstance(out, Exception):
            raise out
        return out


class TestPhonePlace(unittest.TestCase):
    def test_source_priority(self):
        cfg = copy.deepcopy(load_config())
        c = dict(cfg["walk"], place="云州市望江区江滩附近", place_source="auto")
        src = W.make_place_source(c, FakeLocPhone(at(LAT0, LON0)), cfg=cfg)
        self.assertIsInstance(src, W.ConfigPlace, "手填有值：以手填为准")
        self.assertEqual(src.latest()["text"], "云州市望江区江滩附近")
        c = dict(cfg["walk"], place="", place_source="auto")
        self.assertIsInstance(W.make_place_source(c, FakeLocPhone(at(LAT0, LON0)), cfg=cfg), W.PhonePlace, "没手填：用手机定位")
        self.assertIsInstance(W.make_place_source(dict(c, place_source="phone"), FakeLocPhone(at(1, 1)), cfg=cfg), W.PhonePlace)
        none = W.make_place_source(dict(c, place_source="config"), FakeLocPhone(at(LAT0, LON0)), cfg=cfg)
        self.assertIsInstance(none, W.ConfigPlace)
        self.assertIsNone(none.latest(), "config + 没手填 = 不提地名（和以前一样）")
        self.assertIsNone(W.make_place_source(c, None, cfg=cfg).latest(), "没手机：也不提")
        with self.assertRaises(ValueError):
            W.make_place_source(dict(c, place_source="gps?"), None)

    def test_refresh_interval_and_moving(self):
        r = LocRig(at(LAT0, LON0, speed_mps=5.0))
        self.assertEqual(r.src.step(), (True, "first"))
        self.assertEqual(len(r.phone.calls), 1)
        self.assertEqual(r.src.latest()["text"], "云州市临溪区青石路附近")
        r.clock.tick(14)
        self.assertEqual(r.src.step()[0], False, "15 秒内不再问")
        r.clock.tick(4)                    # 18 秒：5 m/s × 21 秒 = 105 米 < 150
        self.assertEqual(r.src.step(), (False, "fresh"))
        r.clock.tick(12)                   # 30 秒：5 × 33 = 165 米 ≥ 150 → 提前问
        self.assertEqual(r.src.step(), (True, "moving"))
        self.assertEqual(len(r.phone.calls), 2)
        r2 = LocRig(at(LAT0, LON0))          # 不动（没速度）：只按 60 秒间隔
        r2.src.step()
        r2.clock.tick(59)
        self.assertFalse(r2.src.step()[0])
        r2.clock.tick(1)
        self.assertEqual(r2.src.step(), (True, "interval"))

    def test_speed_derived_from_two_fixes(self):
        r = LocRig(at(LAT0, LON0), at(north(LAT0, 100), LON0))
        r.src.step()
        r.clock.tick(20)
        r.src.poll("interval", r.clock())               # 20 秒走了 100 米 → 约 5 m/s
        self.assertAlmostEqual(r.src.speed(), 5.0, delta=0.2)
        self.assertEqual(len(r.resolved), 1, "只走了 100 米：不重查地名")

    def test_requery_only_after_moving_far_and_geo_cache(self):
        r = LocRig(at(LAT0, LON0), at(north(LAT0, 300), LON0), at(north(LAT0, 600), LON0), at(LAT0 + 0.0003, LON0))
        texts = iter(["云州市临溪区青石路附近", "云州市临溪区松风路附近"])
        r.resolve_out = lambda lat, lon: (next(texts), [{"name": "某园", "what": "", "dist": ""}], {"grounded": True, "tries": 1})
        r.src.step()
        for _ in range(3):
            r.clock.tick(60)
            r.src.step()
        self.assertEqual(len(r.resolved), 2, "300 米不重查，600 米重查；回到原点附近读缓存不再花钱")
        self.assertEqual(r.src.latest()["text"], "云州市临溪区青石路附近")
        self.assertEqual(r.src.latest()["how"], "search_cache")
        self.assertIn("云州市临溪区松风路附近", r.nearby.cache, "按坐标查到的附近列表放进了 Nearby 缓存")
        whys = [x["why"] for x in r.store.of("place")]
        self.assertEqual(whys[0], "first")
        self.assertTrue(whys[1].startswith("走出 ") and 580 <= int(whys[1].split()[1]) <= 620, whys)

    def test_addr_from_phone_skips_search(self):
        r = LocRig(at(LAT0, LON0, addr="云州市临溪区青石路40号"))
        r.src.step()
        pl = r.src.latest()
        self.assertEqual(pl["text"], "云州市临溪区青石路附近", "门牌号去掉、加「附近」")
        self.assertEqual(pl["how"], "addr")
        self.assertEqual(r.resolved, [], "手机给了地址：不按坐标联网查")

    def test_no_permission_and_retry(self):
        r = LocRig({"ok": False, "err": "NO_PERMISSION", "message": "没有定位权限"}, at(LAT0, LON0))
        r.src.step()
        self.assertIsNone(r.src.latest())
        r.clock.tick(60)
        self.assertEqual(r.src.step()[0], False, "没权限：不每分钟都问")
        r.clock.tick(60)
        self.assertEqual(r.src.step(), (True, "retry"))
        self.assertIsNotNone(r.src.latest(), "授权后下一次就有了")
        rows = r.store.of("loc")
        self.assertEqual((rows[0]["ok"], rows[0]["err"]), (False, "NO_PERMISSION"))

    def test_timeout_uses_stale_and_phone_error(self):
        r = LocRig({"ok": False, "err": "TIMEOUT", "stale": {"lat": LAT0, "lon": LON0, "age_s": 180.0, "provider": "network",
                                                             "acc_m": 60.0}},
                   W.PhoneError("连不上"), {"ok": False, "err": "TIMEOUT", "stale": {"lat": LAT0, "lon": LON0, "age_s": 3600.0}})
        r.src.step()
        pl = r.src.latest()
        self.assertTrue(pl and pl["stale"], "超时但有 3 分钟前的旧位置：先用")
        r.clock.tick(30)
        self.assertEqual(r.src.step(), (True, "retry"), "失败后 30 秒再试（不等 60 秒）")
        self.assertEqual(r.store.of("loc")[-1]["err"], "PHONE")
        self.assertIsNotNone(r.src.latest(), "连不上：沿用手上的")
        r2 = LocRig({"ok": False, "err": "TIMEOUT", "stale": {"lat": LAT0, "lon": LON0, "age_s": 3600.0}})
        r2.src.step()
        self.assertIsNone(r2.src.latest(), "一小时前的旧位置不用")

    def test_unsupported_and_paused(self):
        from core.phone import Unsupported
        r = LocRig(Unsupported("/location"))
        r.src.step()
        r.clock.tick(600)
        self.assertEqual(r.src.step(), (False, "dead"), "老 App 没有 /location：不再问")
        self.assertEqual(len(r.phone.calls), 1)
        r2 = LocRig(at(LAT0, LON0))
        r2.src.active_fn = lambda: False
        self.assertEqual(r2.src.step(), (False, "paused"))
        self.assertEqual(r2.phone.calls, [])
        r3 = LocRig(at(LAT0, LON0))
        r3.src.phone = object()                          # 没有 location 方法的手机客户端
        r3.src.step()
        self.assertTrue(r3.src.dead)

    def test_search_fail_keep_or_drop(self):
        r = LocRig(at(LAT0, LON0), at(north(LAT0, 500), LON0), at(north(LAT0, 3000), LON0))
        outs = iter([("云州市临溪区青石路附近", [], {"grounded": True, "tries": 1}), ("", [], {"grounded": False, "tries": 2}),
                     ("", [], {"grounded": False, "tries": 2})])
        r.resolve_out = lambda lat, lon: next(outs)
        r.src.step()
        r.clock.tick(60)
        r.src.step()
        self.assertEqual(r.src.latest()["text"], "云州市临溪区青石路附近", "500 米没查出新地名：先沿用")
        r.clock.tick(60)
        r.src.step()
        self.assertIsNone(r.src.latest(), "走出 3 公里还查不出：不提地名")

    def test_budget_and_log_coords_3dp(self):
        b = FakeBudget()
        r = LocRig(at(LAT0, LON0), budget=b)
        r.src.step()
        self.assertTrue(b.spent and b.spent[0][1] == "walk_place")
        import json as _j
        dump = _j.dumps(r.store.rows, ensure_ascii=False)
        self.assertNotIn("30.0070", dump, "日志里坐标只留 3 位小数")
        self.assertNotIn("30.00512", dump, "搜索词里的精确坐标也截掉")
        self.assertEqual(r.store.of("loc")[0]["lat"], 30.007)
        b2 = FakeBudget(ok=False)
        r2 = LocRig(at(LAT0, LON0), budget=b2)
        r2.src.step()
        self.assertEqual(r2.resolved, [], "预算超了：不联网查")
        self.assertIsNone(r2.src.latest())

    def test_context_with_phone_place(self):
        r = Rig(["看见：路\n不说：没什么"])
        lr = LocRig(at(LAT0, LON0, acc_m=35.0))
        lr.clock.t = r.clock.t
        lr.src.clock = r.clock
        lr.src.step()
        r.w.place_src = lr.src
        r.w.nearby = lr.nearby
        r.frames.put(jpeg(SCENE))
        r.w.tick()
        ctx = r.calls[0]["text"]
        self.assertIn("【位置】主人大概在：云州市临溪区青石路附近（手机定位，精度约 35 米，只是大概）", ctx)
        self.assertIn("- 青石大楼：老建筑（300 米）", ctx)

    def test_helpers(self):
        self.assertEqual(W._parse_where("位置：云州市临溪区青石路附近\n- a｜b｜c"), "云州市临溪区青石路附近")
        self.assertEqual(W._parse_where("位置：云州市临溪区青石路 393 号"), "云州市临溪区青石路附近")
        self.assertEqual(W._parse_where("**位置**：云州市临溪区［1］"), "云州市临溪区")
        self.assertEqual(W._parse_where("位置：不确定"), "")
        self.assertEqual(W._parse_where("没写位置"), "")
        self.assertEqual(W.place_from_addr("云州市望江区长桥东路"), "云州市望江区长桥东路附近")
        self.assertEqual(W.place_from_addr("云州市望江区"), "云州市望江区")
        glat, glon = W.wgs_to_gcj(30.007, 120.003)       # 国内地图坐标东偏约 0.0045°、南偏约 0.0025°
        self.assertAlmostEqual(glon - 120.003, 0.0045, delta=0.0006)
        self.assertAlmostEqual(glat - 30.007, -0.0025, delta=0.0006)
        self.assertEqual(W.wgs_to_gcj(48.85, 2.35), (48.85, 2.35), "国外不转")
        self.assertAlmostEqual(W.haversine_m(LAT0, LON0, north(LAT0, 500), LON0), 500, delta=2)
        self.assertEqual(W.scrub_coords("经纬度 30.00512,120.00789 附近 3.5 元"), "经纬度 30.005,120.007 附近 3.5 元")
        self.assertEqual(W.district_level("云州市临溪区竹影路附近"), "云州市临溪区")
        self.assertEqual(W.district_level("云州市滨海新区灯塔湾附近"), "云州市滨海新区")
        self.assertEqual(W.district_level("杭州市"), "杭州市")
        cfg = copy.deepcopy(load_config())
        raw = "位置：云州市临溪区竹影路附近\n- 枫林公园｜幽静小公园［1］｜约200米\n- 青石大楼｜老建筑｜约500米"
        orig = W._grounded_search
        try:
            W._grounded_search = lambda cfg_, prompt, timeout=30: {"grounded": True, "raw": raw, "tries": 1, "prompt": prompt}
            text, items, info = W.search_coord(cfg, 30.0070, 120.0034, 20, 6)
            self.assertEqual(text, "云州市临溪区", "默认只留到区")
            self.assertEqual([(x["name"], x["dist"]) for x in items], [("枫林公园", ""), ("青石大楼", "")], "按坐标查的不带距离")
            self.assertIn("30.00700,120.00340", info["prompt"])
            self.assertIn("精度约 20 米", info["prompt"])
            cfg["walk"]["loc_search_level"] = "road"
            self.assertEqual(W.search_coord(cfg, 30.0070, 120.0034, 20, 6)[0], "云州市临溪区竹影路附近")
            W._grounded_search = lambda cfg_, prompt, timeout=30: {"grounded": False, "raw": raw, "tries": 2}
            self.assertEqual(W.search_coord(cfg, 30.0070, 120.0034)[:2], ("", []), "没有搜索依据：一个地名都不用")
        finally:
            W._grounded_search = orig
        nb = W.Nearby(copy.deepcopy(load_config()), store=None, fetch_fn=lambda p: ([], {}),
                      cache_path=os.path.join(__import__("tempfile").mkdtemp(), "nb.json"))
        nb.put("某地附近", [{"name": "某园", "what": "", "dist": ""}])
        self.assertEqual(nb.get("某地附近")[0]["name"], "某园", "put 进去的直接命中，不再联网查")


# ================================================================ WalkMode（假的手机 / 模型 / 朗读 / 显示）
class FakeStore:
    def __init__(self):
        self.rows = []

    def append(self, name, obj):
        self.rows.append(dict(obj, _file=name))

    def save_bytes(self, sub, fname, data):
        return f"/fake/{sub}/{fname}"

    def of(self, typ):
        return [r for r in self.rows if r.get("type") == typ]


class FakeResp:
    route_missing = False

    def json(self):
        return {"ok": True}


class FakePhone:
    glass_ver = "0.5.2"            # 眼镜 App 版本（≥ 0.5.2 才发 os 皮肤）

    def __init__(self):
        self.requests = []

    def request(self, method, path, params=None, body=None, ctype=None, timeout=None):
        self.requests.append((method, path))
        return FakeResp()


class FakeHud:
    on = True

    def __init__(self):
        self.state, self.log = {}, []

    def set(self, **kw):
        self.log.append(kw)
        for k, v in kw.items():
            if v is None:
                self.state.pop(k, None)
            else:
                self.state[k] = v

    def clear(self):
        self.state = {}


class FakeFrames:
    name = "fake"
    on_frame = None

    def __init__(self, clock):
        self.clock, self.fr, self.kicks, self.seq = clock, None, 0, 0

    def put(self, data):
        self.seq += 1
        self.fr = {"data": data, "t": self.clock(), "seq": self.seq, "src": "fake"}

    def latest(self):
        return self.fr

    def kick(self):
        self.kicks += 1

    def pause(self, on):
        pass

    def start(self):
        pass

    def stop(self):
        pass

    def snapshot(self):
        return {}


class Rig:
    def __init__(self, replies=None, text_fn=None, **walk_over):
        self.clock = Clock()
        cfg = copy.deepcopy(load_config())
        cfg["walk"].update(walk_over)
        self.cfg = cfg
        self.store, self.phone, self.hud = FakeStore(), FakePhone(), FakeHud()
        self.frames = FakeFrames(self.clock)
        self.replies = list(replies or [])
        self.calls, self.said = [], []
        self.w = W.WalkMode(cfg, self.phone, self.store, None, None, None, self.frames, None, clock=self.clock,
                            model_fn=self.model, say_fn=self.say, hud=self.hud, inline=True, text_fn=text_fn)
        self.w.speak = True

    def model(self, system, text, image, on_text, should_stop, kind=None):
        self.calls.append({"system": system, "text": text, "image": image})
        out = self.replies.pop(0) if self.replies else "看见：路\n不说：没什么"
        full = ""
        for i in range(0, len(out), 5):              # 一段一段流出来
            full += out[i:i + 5]
            on_text(out[i:i + 5], full)
        return {"text": out, "usage": {"promptTokenCount": 800, "candidatesTokenCount": 20}, "model": "fake", "first_ms": 300,
                "ms": 600}

    def say(self, text, should_stop=None):
        self.said.append(text)
        self.clock.tick(0.4)
        return {"ok": True, "via": "fake", "dur_s": 0.25 * len(text), "first_ms": 400}


class TestWalkMode(unittest.TestCase):
    def test_reply_spoken_with_latest_frame_and_caption(self):
        r = Rig(["看见：路口·红绿灯\n说：好呀，前面就是路口了。绿灯还有几秒。"], skin="term")     # term：字幕 2 行、念完清
        r.frames.put(jpeg(SCENE))
        r.w._frame_tick(r.clock())                    # 先收一帧（不调度：本测只看回话）
        r.w.pacer.scene_t = None
        r.clock.tick(3)
        v = r.w._register_wearer("前面怎么走", r.clock() - 0.6, {"asr_ms": 500})
        self.assertEqual(v, "reply")
        turns = [t for t in r.w.turns if t.kind == "reply"]
        self.assertEqual(len(turns), 0)               # _register_wearer 只登记；回话由调用方起
        utt = {"text": "前面怎么走", "t_end": r.clock() - 0.6}
        t = r.w._new_turn("reply", "主人说完", utt=utt)
        r.w._start_think(t)
        r.w.drain_voice()
        self.assertEqual(r.said, ["好呀，前面就是路口了。", "绿灯还有几秒。"])      # 「好呀，」不到 4 个字不单切
        self.assertIsNotNone(r.calls[0]["image"], "回话附了手上最近一张")
        self.assertIn("【主人刚说】前面怎么走", r.calls[0]["text"])
        self.assertIn("「Nova」", r.calls[0]["system"])
        self.assertEqual(r.hud.state["caption"][-1][-1], "。")
        self.assertEqual(r.hud.state.get("see"), "路口·红绿灯")
        say = r.store.of("say")[-1]
        self.assertIsNotNone(say["e2e_ms"])
        self.assertEqual(r.frames.kicks, 0)           # 回话没去要新照片（不等拍照）
        r.clock.tick(30)
        r.w._caption_tick(r.clock())
        self.assertNotIn("caption", r.hud.state)      # 念完 3 秒后字幕清掉

    def test_proactive_repeat_dropped_and_observe_silent(self):
        imgs = [jpeg(SCENE)] + [jpeg(f) for f in PHOTOS[:2]]
        while len(imgs) < 3:
            imgs.append(variant(imgs[0], shift=300 * len(imgs)))
        r = Rig(["看见：花坛\n说：这花开得真好看。", "看见：路灯\n不说：只看", "看见：花坛·长椅\n说：这花开得真好看呀。"])
        r.frames.put(imgs[0])
        r.w.tick()
        r.w.drain_voice()
        self.assertEqual(r.said, ["这花开得真好看。"])
        r.clock.tick(9)                               # 画面变了，但离上次主动不到 10 秒 → 只看、不出声
        r.frames.put(imgs[1])
        r.w.tick()
        r.w.drain_voice()
        self.assertEqual(r.store.of("think")[-1]["kind"], "observe")
        self.assertEqual(len(r.said), 1)
        r.clock.tick(15)                              # 24 秒后又换画面：可以主动，但模型说的跟上次太像 → 不念
        r.frames.put(imgs[2])
        r.w.tick()
        r.w.drain_voice()
        self.assertEqual(r.store.of("think")[-1]["kind"], "proactive")
        self.assertEqual(r.said, ["这花开得真好看。"], "跟刚说过的太像：不念")
        self.assertTrue(any("太像" in (x.get("why") or "") for x in r.store.of("skip")))
        self.assertEqual([m["see"] for m in r.w.memory], ["花坛", "路灯", "花坛·长椅"])

    def test_text_mode_types_without_voice(self):
        r = Rig(["看见：餐桌\n字：她问周六有没有空\n字：可以说下午有空"], skin="term")
        p = r.w.pacer
        t = r.clock()
        for who in ("other", "wearer", "other"):
            t = talk(p, who, t + 0.8, 1.0)
        r.clock.t = t
        r.w.tick()
        self.assertEqual(p.mode, W.TEXT)
        self.assertEqual(r.hud.state["status"], "TEXT")
        self.assertEqual(r.store.of("mode")[-1]["mode"], "TEXT")
        p.other_utt(t, "那你周六有空吗")
        r.w.dialog.append({"t": t, "who": "旁人", "text": "那你周六有空吗"})
        r.clock.tick(0.5)
        r.w.tick()
        r.w.drain_voice()
        self.assertEqual(r.said, [])
        self.assertEqual(r.hud.state["caption"], ["她问周六有没有空", "可以说下午有空"])
        self.assertIn("【旁人刚说】那你周六有空吗", r.calls[-1]["text"])
        r.clock.tick(16)
        r.w._caption_tick(r.clock())
        self.assertNotIn("caption", r.hud.state)

    def test_wearer_onset_while_speaking_hushes(self):
        r = Rig()
        r.w.pacer.talked("reply", r.clock(), r.clock() + 5)
        r.w._on_wearer_onset(r.clock() + 1)
        for th in threading.enumerate():
            if th.name == "walk-hush":
                th.join(2)
        self.assertIn(("POST", "/ear/hush"), r.phone.requests)
        self.assertFalse(r.w.pacer.speaking(r.clock() + 1.1))
        self.assertEqual(r.store.of("hush")[-1]["why"], "主人开口")

    def test_onset_cancels_unspoken_proactive(self):
        r = Rig()
        t = r.w._new_turn("proactive", "画面有新东西")
        r.w._on_wearer_onset(r.clock())
        self.assertTrue(t.canceled)
        self.assertEqual(t.cancel_reason, "主人开口了")

    def test_frame_change_detection(self):
        r = Rig()
        d = jpeg(SCENE)
        r.frames.put(d)
        r.w._frame_tick(r.clock())
        self.assertIsNotNone(r.w.scene_frame)
        r.w._mark_sent(r.w.scene_frame, "测试", r.clock())
        r.w.scene_frame = None
        r.w.pacer.scene_t = None
        r.frames.put(variant(d, bright=1.1))
        r.w._frame_tick(r.clock())
        self.assertIsNone(r.w.pacer.scene_t, "亮一点不算新画面")
        self.assertEqual(r.store.of("photo")[-1]["used"], False)
        if PHOTOS:
            r.frames.put(jpeg(PHOTOS[0]))
            r.w._frame_tick(r.clock())
            self.assertIsNotNone(r.w.pacer.scene_t)
            self.assertTrue(r.store.of("photo")[-1]["used"])

    def test_press_uses_existing_frame_no_wait(self):
        r = Rig(["看见：门口\n说：门口有个快递柜。"])
        r.frames.put(jpeg(SCENE))
        r.w._frame_tick(r.clock())
        r.w.pacer.scene_t = None
        r.w.press()
        r.w.drain_voice()
        self.assertEqual(r.said, ["门口有个快递柜。"])
        self.assertIsNotNone(r.calls[-1]["image"])
        self.assertEqual(r.frames.kicks, 1)           # 顺手让来源早点出新帧，但不等它

    def test_wear_pause_resume(self):
        r = Rig()
        r.w.wear_check({"auto_reconnect": {"wearing": False}}, r.clock())
        r.clock.tick(21)
        r.w.wear_check({"auto_reconnect": {"wearing": False}}, r.clock())
        self.assertTrue(r.w.pacer.paused)
        self.assertEqual(r.hud.state["status"], "PAUSE")
        r.w.wear_check({"auto_reconnect": {"wearing": True}}, r.clock())
        r.clock.tick(9)
        r.w.wear_check({"auto_reconnect": {"wearing": True}}, r.clock())
        self.assertFalse(r.w.pacer.paused)
        self.assertEqual(r.hud.state["status"], "IDLE")             # os 皮肤的状态：安静 = IDLE（她出声时才是 VOICE）


class FakeNearby:
    def __init__(self, items):
        self.items = items

    def get(self, place):
        return list(self.items)


class TestPlaceAndGuard(unittest.TestCase):
    def test_guard(self):
        ok = "云州市临溪区青石路附近\n青石大楼：老建筑"
        self.assertIsNone(W.suspect_text("往左转一点，让我看看那栋房子。", ok))
        self.assertIsNone(W.suspect_text("青石路的梧桐真好看。", ok))
        self.assertIsNone(W.suspect_text("这条路好安静，过马路小心。", ok))
        self.assertIn("地名", W.suspect_text("我们去枫林北路那边走走吧。", ok))
        self.assertIn("引语", W.suspect_text("张爱玲说过，生命是一袭华美的袍。", ok))
        self.assertIsNone(W.suspect_text("你之前说过想去海边。", ok))

    def test_place_in_context_and_guard_drops_made_up_name(self):
        r = Rig(["看见：街角\n说：附近的枫林北路特别好逛，带我去看看？", "看见：老洋房\n说：青石大楼就在附近，带我去看看？我还没去过。"])
        r.w.place_src = W.ConfigPlace("云州市临溪区青石路附近")
        r.w.nearby = FakeNearby([{"name": "青石大楼", "what": "老建筑", "dist": "步行 5 分钟"}])
        r.frames.put(jpeg(SCENE))
        r.w.tick()
        r.w.drain_voice()
        self.assertEqual(r.said, [], "编出来的路名不念")
        self.assertTrue(any("防编" in (x.get("why") or "") for x in r.store.of("skip")))
        self.assertIn("【位置】主人大概在：云州市临溪区青石路附近", r.calls[0]["text"])
        self.assertIn("- 青石大楼：老建筑（步行 5 分钟）", r.calls[0]["text"])
        r.clock.tick(30)
        r.frames.put(jpeg(PHOTOS[0]) if PHOTOS else variant(jpeg(SCENE), shift=300))
        r.w.tick()
        r.w.drain_voice()
        self.assertEqual("".join(r.said), "青石大楼就在附近，带我去看看？我还没去过。")

    def test_reply_image_auto(self):
        r = Rig(["看见：路\n说：累了就慢点走。", "看见：树\n说：像是梧桐。"])
        r.frames.put(jpeg(SCENE))
        r.w._frame_tick(r.clock())
        r.w._mark_sent(r.w.scene_frame, "路", r.clock())      # 模型刚看过这一张
        r.w.pacer.scene_t = None
        for text in ("我今天有点累", "那是什么树"):
            t = r.w._new_turn("reply", "主人说完", utt={"text": text, "t_end": r.clock()})
            r.w._start_think(t)
            r.w.drain_voice()
        self.assertIsNone(r.calls[0]["image"], "闲聊、画面刚看过：不附图（快约 1 秒）")
        self.assertIsNotNone(r.calls[1]["image"], "问眼前的东西：附图")

    def test_typed_guard(self):
        r = Rig(["看见：街口\n字：她问的是周末\n字：说去枫林北路那家"])
        p = r.w.pacer
        t = r.clock()
        for who in ("other", "wearer", "other"):
            t = talk(p, who, t + 0.8, 1.0)
        r.clock.t = t
        r.w.tick()
        p.other_utt(t, "周末一起去喝咖啡吗")
        r.clock.tick(0.5)
        r.w.tick()
        self.assertEqual(r.hud.state["caption"], ["她问的是周末"])

    def test_no_place(self):
        r = Rig(["看见：路\n不说：没什么"])
        r.w.place_src = W.ConfigPlace("")
        r.frames.put(jpeg(SCENE))
        r.w.tick()
        self.assertIn("【位置】不知道", r.calls[0]["text"])

    def test_nearby_cache_and_fetch_once(self):
        import tempfile
        import time as _t
        calls = []

        def fetch(place):
            calls.append(place)
            return [{"name": "白桦公园", "what": "法式园林", "dist": ""}], {"grounded": True, "usage": {}}
        cfg = copy.deepcopy(load_config())
        path = os.path.join(tempfile.mkdtemp(), "nb.json")
        nb = W.Nearby(cfg, store=None, fetch_fn=fetch, cache_path=path)
        self.assertEqual(nb.get("某地"), [])          # 第一次：后台查，不阻塞
        for _ in range(50):
            if nb.get("某地"):
                break
            _t.sleep(0.02)
        self.assertEqual(nb.get("某地")[0]["name"], "白桦公园")
        nb2 = W.Nearby(cfg, store=None, fetch_fn=fetch, cache_path=path)
        self.assertEqual(nb2.get("某地")[0]["name"], "白桦公园")   # 读缓存
        self.assertEqual(calls, ["某地"])


class TestPhotoSource(unittest.TestCase):
    def test_latest_never_blocks(self):
        import time as _t

        class SlowCam:
            def __init__(self):
                self.n = 0

            def take(self, reason, timeout_ms=None, check_sharp=False):
                _t.sleep(0.3)
                self.n += 1
                return {"data": b"x" * self.n, "t": _t.time(), "ms": 300}

        src = W.PhonePhotoSource(SlowCam(), interval_s=0.05, min_gap_s=0.01)
        src.start()
        t0 = _t.perf_counter()
        self.assertIsNone(src.latest())               # 第一张还没拍完：立刻回 None，不等
        self.assertLess(_t.perf_counter() - t0, 0.05)
        _t.sleep(0.8)
        fr = src.latest()
        src.stop()
        self.assertIsNotNone(fr)
        self.assertGreaterEqual(fr["seq"], 2)
        self.assertEqual(fr["src"], "phone_photo")




# ================================================================ 高德 / 快模型回话 / 名字 / os 状态 / 生命周期
from core import amap as A  # noqa: E402

# 照高德官方文档字段构造的假回包（逆地理 extensions=all；直辖市 city 回 []、没有的值回 []）
REGEO_OK = {"status": "1", "info": "OK", "infocode": "10000", "regeocode": {
    "formatted_address": "云州市临溪区松风路街道青石路390号",
    "addressComponent": {"country": "中国", "province": "云州市", "city": [], "citycode": "099", "district": "临溪区",
                         "adcode": "990104", "township": "松风路街道", "towncode": "990104012000",
                         "neighborhood": {"name": [], "type": []}, "building": {"name": [], "type": []},
                         "streetNumber": {"street": "青石路", "number": "390号", "location": "120.007,30.005010",
                                          "direction": "东", "distance": "18.6"},
                         "businessAreas": [{"location": "120.014,30.006", "name": "枫林路", "id": "990104"}]},
    "roads": [{"id": "099F49", "name": "春晓中路", "direction": "北", "distance": "95.2", "location": "120.007,30.006"},
              {"id": "099F50", "name": "青石路", "direction": "东", "distance": "10.1", "location": "120.007,30.0050"}],
    "roadinters": [], "pois": [],
    "aois": [{"id": "B00155", "name": "青石路历史文化街区", "adcode": "990104", "location": "120.007,30.005", "area": "120000",
              "distance": "0", "type": "风景名胜;风景名胜;风景名胜"}]}}

AROUND_OK = {"status": "1", "info": "OK", "infocode": "10000", "count": "7", "pois": [
    {"name": "青石大楼", "id": "B1", "parent": "", "location": "120.005,30.004500", "distance": "290", "type": "风景名胜;风景名胜;风景名胜",
     "typecode": "110200", "pname": "云州市", "cityname": "云州市", "adname": "临溪区", "address": "春晓中路1842号"},
    {"name": "青石大楼(东门)", "id": "B2", "parent": "B1", "location": "120.005,30.0046", "distance": "270", "type": "风景名胜;风景名胜;风景名胜",
     "typecode": "110200"},
    {"name": "云杉公园停车场", "id": "B3", "parent": "", "location": "120.016,30.014", "distance": "1100", "type": "交通设施服务;停车场;停车场",
     "typecode": "150900"},
    {"name": "云杉公园", "id": "B4", "parent": "", "location": "120.016,30.014000", "distance": "1150", "type": "风景名胜;公园广场;公园",
     "typecode": "110101"},
    {"name": "溪桥故居", "id": "B5", "parent": "", "location": "120.002,30.003000", "distance": "560", "type": "风景名胜;风景名胜;纪念馆",
     "typecode": "110204"},
    {"name": "云杉公园(南门)", "id": "B6", "parent": "", "location": "120.016,30.0135", "distance": "1100", "type": "风景名胜;公园广场;公园",
     "typecode": "110101"},
    {"name": "溪桥故居", "id": "B7", "parent": "", "location": "120.002,30.0031", "distance": "570", "type": "风景名胜;风景名胜;纪念馆",
     "typecode": "110204"}]}

GLAT0, GLON0 = 30.005010, 120.007731          # 青石路上（GCJ-02）


def gcj_to_wgs(glat, glon):
    lat, lon = glat, glon
    for _ in range(4):
        a, b = A.wgs_to_gcj(lat, lon)
        lat, lon = lat - (a - glat), lon - (b - glon)
    return lat, lon


class FakeAmap:
    """假的 core.amap.Amap：按调用计数；fail = AmapError 或 None。"""

    def __init__(self):
        self.n = {"regeo": 0, "around": 0}
        self.fail = {"regeo": None, "around": None}

    def regeo(self, glat, glon):
        self.n["regeo"] += 1
        if self.fail["regeo"]:
            raise self.fail["regeo"]
        return dict(A.parse_regeo(REGEO_OK), ms=30)

    def around(self, glat, glon, radius=None, types=None, n=None):
        self.n["around"] += 1
        if self.fail["around"]:
            raise self.fail["around"]
        return A.parse_around(AROUND_OK, 6), 40


class TestAmap(unittest.TestCase):
    def test_wgs_to_gcj_matches_reference(self):
        # 公开参考值（coordTransform 的 README 示例：wgs84togcj02(116.404, 39.915)）
        glat, glon = A.wgs_to_gcj(39.915, 116.404)
        self.assertAlmostEqual(glat, 39.91640428150164, places=9)
        self.assertAlmostEqual(glon, 116.41024449916938, places=9)
        self.assertEqual(A.wgs_to_gcj(48.85, 2.35), (48.85, 2.35), "国外不转")
        d = A.haversine_m(31.2, 120.00, *A.wgs_to_gcj(31.2, 120.00))
        self.assertTrue(400 < d < 700, f"两种坐标差几百米（{d:.0f}）")
        self.assertIs(W.wgs_to_gcj, A.wgs_to_gcj, "walk.wgs_to_gcj 照旧能 import")

    def test_parse_regeo_municipality_road_no_number(self):
        r = A.parse_regeo(REGEO_OK)
        self.assertEqual((r["province"], r["city"], r["district"], r["street"]), ("云州市", "", "临溪区", "青石路"))
        self.assertEqual(r["aoi"], "青石路历史文化街区")
        self.assertEqual(A.regeo_text(r), "云州市临溪区青石路附近", "直辖市 city=[] 用省；不报门牌号")
        self.assertNotIn("390", A.regeo_text(r))
        r2 = A.parse_regeo({"regeocode": {"addressComponent": {"province": "浙江省", "city": "杭州市", "district": "西湖区",
                                                               "township": "北山街道", "streetNumber": []},
                                          "roads": [{"name": "北山街", "distance": "40"}]}})
        self.assertEqual(A.regeo_text(r2), "杭州市西湖区北山街附近", "没有门牌那条街：用最近的路")
        r3 = A.parse_regeo({"regeocode": {"addressComponent": {"province": "浙江省", "city": "杭州市", "district": "西湖区",
                                                               "township": "北山街道", "streetNumber": {"street": [], "number": []}}}})
        self.assertEqual(A.regeo_text(r3), "杭州市西湖区北山街道", "连路都没有：说到街道")

    def test_parse_around_filters_and_dedups(self):
        items = A.parse_around(AROUND_OK, 6)
        self.assertEqual([x["name"] for x in items], ["青石大楼", "云杉公园", "溪桥故居"],
                         "门 / 停车场 / 子 POI / 同名（含括号后缀）都去掉")
        self.assertEqual(items[1]["what"], "公园")
        self.assertAlmostEqual(items[0]["glat"], 30.0045)
        self.assertAlmostEqual(items[0]["glon"], 120.005)

    def test_direction_distance_words(self):
        lat2, lon2 = GLAT0, GLON0 - 300 / (111195.0 * 0.866)     # 正西约 300 米（cos 31.2° ≈ 0.8556）
        self.assertEqual(A.rel_text(GLAT0, GLON0, lat2, lon2), "西边约 300 米")
        self.assertEqual(A.rel_text(GLAT0, GLON0, GLAT0 + 30 / 111195.0, GLON0), "就在旁边")
        self.assertEqual(A.rel_text(GLAT0, GLON0, GLAT0 + 0.011, GLON0 + 0.011), "东北边约 1.6 公里")
        self.assertEqual([A.dir_cn(x) for x in (0, 44, 46, 90, 180, 225, 270, 337, 359)],
                         ["北", "东北", "东北", "东", "南", "西南", "西", "西北", "北"])
        out = A.describe_items(A.parse_around(AROUND_OK, 6), GLAT0, GLON0)
        self.assertTrue(out[0]["dist"].startswith("西") and "米" in out[0]["dist"], out[0])

    def test_client_request_and_errors_never_leak_key(self):
        seen = []

        def http(url, timeout):
            seen.append(url)
            return {"status": "0", "info": "INVALID_USER_KEY", "infocode": "10001"} if "fail" in url else \
                (REGEO_OK if "regeo" in url else AROUND_OK)
        cfg = copy.deepcopy(load_config())
        am = A.Amap(cfg, "SECRET-KEY-123", http_fn=http)
        r = am.regeo(GLAT0, GLON0)
        self.assertEqual(r["street"], "青石路")
        self.assertIn("location=120.007731%2C30.005010", seen[-1], "经度在前、6 位小数")
        self.assertIn("extensions=all", seen[-1])
        self.assertTrue(seen[-1].startswith("https://restapi.amap.com/v3/geocode/regeo?"))
        items, ms = am.around(GLAT0, GLON0)
        self.assertIn("/v5/place/around?", seen[-1])
        self.assertIn("types=110000%7C140100", seen[-1])
        self.assertEqual(len(items), 3)
        am.endpoint = "https://fail.example"
        with self.assertRaises(A.AmapError) as cm:
            am.regeo(GLAT0, GLON0)
        self.assertEqual(cm.exception.infocode, "10001")
        self.assertNotIn("SECRET", str(cm.exception))

        def boom(url, timeout):
            raise OSError(f"连不上 {url}")
        am2 = A.Amap(cfg, "SECRET-KEY-123", http_fn=boom)
        with self.assertRaises(A.AmapError) as cm:
            am2.around(GLAT0, GLON0)
        self.assertNotIn("SECRET-KEY-123", str(cm.exception), "异常消息里带了 URL 也要把 key 抹掉")

    def test_from_cfg_without_key_is_none(self):
        import tempfile
        cfg = copy.deepcopy(load_config())
        kf = os.path.join(tempfile.mkdtemp(), "keys.env")
        with open(kf, "w") as f:
            f.write("OTHER_KEY=x\n")
        cfg["gemini"]["key_file"] = kf
        old = os.environ.pop("AMAP_API_KEY", None)
        try:
            self.assertIsNone(A.Amap.from_cfg(cfg))
            self.assertIsNone(A.AmapLocator.from_cfg(cfg))
            with open(kf, "a") as f:
                f.write("AMAP_API_KEY=abc\n")
            self.assertIsNotNone(A.AmapLocator.from_cfg(cfg))
            cfg["walk"]["amap"] = False
            self.assertIsNone(A.Amap.from_cfg(cfg), "[walk] amap = false 关掉")
        finally:
            if old is not None:
                os.environ["AMAP_API_KEY"] = old

    def test_locator_requery_by_distance_and_cache(self):
        cfg = copy.deepcopy(load_config())
        fa, clock = FakeAmap(), Clock()
        loc = A.AmapLocator(fa, cfg, clock=clock)
        lat, lon = gcj_to_wgs(GLAT0, GLON0)
        o = loc.lookup(lat, lon)
        self.assertEqual(o["text"], "云州市临溪区青石路附近")
        self.assertEqual([x["name"] for x in o["items"]], ["青石大楼", "云杉公园", "溪桥故居"])
        self.assertEqual(o["aoi"], "青石路历史文化街区")
        self.assertEqual(fa.n, {"regeo": 1, "around": 1})
        o = loc.lookup(north(lat, 100), lon)                        # 走 100 米：都不查
        self.assertEqual(fa.n, {"regeo": 1, "around": 1})
        self.assertFalse(o["regeo_new"] or o["around_new"])
        loc.lookup(north(lat, 170), lon)                            # 170 米：重查逆地理，周边不查
        self.assertEqual(fa.n, {"regeo": 2, "around": 1})
        loc.lookup(north(lat, 420), lon)                            # 离第一次周边 420 米：重查周边
        self.assertEqual(fa.n, {"regeo": 3, "around": 2})
        loc.lookup(lat, lon)                                        # 走回原点：两样都命中内存缓存
        self.assertEqual(fa.n, {"regeo": 3, "around": 2})

    def test_locator_failures(self):
        cfg = copy.deepcopy(load_config())
        fa, clock = FakeAmap(), Clock()
        loc = A.AmapLocator(fa, cfg, clock=clock)
        lat, lon = gcj_to_wgs(GLAT0, GLON0)
        fa.fail["regeo"] = A.AmapError("超时")
        self.assertIsNone(loc.lookup(lat, lon), "第一次逆地理就失败 → None（调用方走老路）")
        clock.tick(10)
        self.assertIsNone(loc.lookup(lat, lon))
        self.assertEqual(fa.n["regeo"], 1, "30 秒内不再试")
        fa.fail["regeo"] = None
        clock.tick(25)
        self.assertEqual(loc.lookup(lat, lon)["text"], "云州市临溪区青石路附近")
        fa.fail["around"] = A.AmapError("超时")
        clock.tick(1)
        o = loc.lookup(north(lat, 700), lon)
        self.assertEqual(o["text"], "云州市临溪区青石路附近")
        self.assertEqual([x["name"] for x in o["items"]], ["青石大楼", "云杉公园", "溪桥故居"], "周边失败：沿用旧列表")
        fa.fail["regeo"] = A.AmapError("key 不对", "10001")
        clock.tick(60)
        self.assertIsNone(loc.lookup(north(lat, 1500), lon))
        self.assertTrue(loc.dead and "10001" in loc.dead)
        n = dict(fa.n)
        self.assertIsNone(loc.lookup(lat, lon))
        self.assertEqual(fa.n, n, "key 无效：本次不再调高德")


class TestPhonePlaceAmap(unittest.TestCase):
    def test_amap_first_then_old_path_when_failing(self):
        lat, lon = gcj_to_wgs(GLAT0, GLON0)
        rig = LocRig(at(lat, lon))
        fa = FakeAmap()
        rig.src.amap = A.AmapLocator(fa, rig.cfg, clock=rig.clock)
        rig.src.amap.log_fn = rig.src._log
        rig.src.step()
        pl = rig.src.latest()
        self.assertEqual((pl["text"], pl["how"]), ("云州市临溪区青石路附近", "amap"))
        self.assertEqual([x["name"] for x in pl["items"]], ["青石大楼", "云杉公园", "溪桥故居"])
        self.assertEqual(rig.resolved, [], "有高德就不联网搜（不花搜索钱）")
        self.assertEqual(rig.nearby.cache, {}, "附近列表放在 place 里，不按地名再查")
        self.assertTrue([r for r in rig.store.rows if r.get("type") == "amap" and r.get("what") == "regeo"])
        self.assertTrue(all(len(str(r.get("lat", "0.0")).split(".")[-1]) <= 3 for r in rig.store.rows if r.get("type") == "amap"),
                        "日志坐标只留 3 位小数")
        # 高德挂了（key 失效）：走出 2 公里后走老路（联网模型）
        fa.fail["regeo"] = A.AmapError("key 不对", "10001")
        rig.phone.replies = [at(north(lat, 2000), lon)]
        rig.clock.tick(61)
        rig.src.step()
        self.assertEqual(len(rig.resolved), 1, "高德不可用 → 老路")
        self.assertEqual(rig.src.latest()["how"], "search")

    def test_make_place_source_without_key_no_amap(self):
        import tempfile
        cfg = copy.deepcopy(load_config())
        kf = os.path.join(tempfile.mkdtemp(), "keys.env")
        open(kf, "w").close()
        cfg["gemini"]["key_file"] = kf
        old = os.environ.pop("AMAP_API_KEY", None)
        try:
            src = W.make_place_source(dict(cfg["walk"], place=""), FakeLocPhone(at(LAT0, LON0)), cfg=cfg)
            self.assertIsInstance(src, W.PhonePlace)
            self.assertIsNone(src.amap, "没有 AMAP_API_KEY：不报错，走老路")
        finally:
            if old is not None:
                os.environ["AMAP_API_KEY"] = old


class FakePlace:
    name = "phone"

    def __init__(self, pl):
        self.pl = pl

    def latest(self):
        return dict(self.pl)


class CountNearby:
    def __init__(self):
        self.n = 0

    def get(self, place):
        self.n += 1
        return [{"name": "不该出现", "what": "", "dist": ""}]


class TestW2Walk(unittest.TestCase):
    def amap_place(self):
        return {"text": "云州市临溪区青石路附近", "src": "phone", "how": "amap", "acc_m": 15, "fix_t": None, "t": 0,
                "items": A.parse_around(AROUND_OK, 6), "glat": GLAT0, "glon": GLON0, "aoi": "青石路历史文化街区"}

    def test_context_uses_amap_items_with_direction(self):
        r = Rig(["看见：街\n说：往西南走走，青石大楼就在那边。"])
        r.w.place_src = FakePlace(self.amap_place())
        r.w.nearby = nb = CountNearby()
        r.frames.put(jpeg(SCENE))
        r.w.tick()
        r.w.drain_voice()
        ctx = r.calls[0]["text"]
        self.assertIn("【位置】主人大概在：云州市临溪区青石路附近（手机定位 + 高德地图，精度约 15 米，在「青石路历史文化街区」范围内", ctx)
        self.assertIn("高德地图查到的", ctx)
        self.assertRegex(ctx, r"- 青石大楼：风景名胜（西南?边约 \d+ 米）")
        self.assertNotIn("不该出现", ctx)
        self.assertEqual(nb.n, 0, "高德来的位置不再按地名联网查附近")
        self.assertEqual("".join(r.said), "往西南走走，青石大楼就在那边。", "高德列表里的名字过防编")

    def _text_rig(self, ds_replies, model_replies, **kw):
        calls = []

        def text_fn(system, text, on_text, should_stop):
            calls.append(text)
            out = ds_replies.pop(0)
            if isinstance(out, Exception):
                raise out
            full = ""
            for i in range(0, len(out), 4):
                full += out[i:i + 4]
                on_text(out[i:i + 4], full)
                if callable(kw.get("boom_after")) and len(full) >= 8:
                    kw["boom_after"]()
            return {"text": out, "usage": {"prompt_tokens": 1500, "completion_tokens": 20}, "model": "fast-model",
                    "first_ms": 350, "ms": 600}
        r = Rig(model_replies, text_fn=text_fn, reply_text_model="fast-model")
        r.frames.put(jpeg(SCENE))
        r.w._frame_tick(r.clock())
        r.w._mark_sent(r.w.scene_frame, "路", r.clock())
        r.w.pacer.scene_t = None
        return r, calls

    def ask(self, r, text):
        t = r.w._new_turn("reply", "主人说完", utt={"text": text, "t_end": r.clock()})
        r.w._start_think(t)
        r.w.drain_voice()
        return [x for x in r.store.of("think") if x["id"] == t.id][0]

    def test_text_reply_goes_fastllm_visual_goes_gemini(self):
        r, calls = self._text_rig(["说：不喜欢。太吵了，不过梧桐我认。"], ["看见：树\n说：像是梧桐。"])
        th = self.ask(r, "你喜欢人类的世界吗")
        self.assertEqual((th["provider"], th["with_image"]), ("fastllm", False))
        self.assertEqual(r.said, ["不喜欢。", "太吵了，不过梧桐我认。"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(r.calls, [], "没调多模态模型")
        self.assertIn("不用写「看见：」那行", calls[0])
        th = self.ask(r, "那是什么树")
        self.assertEqual((th["provider"], th["with_image"]), ("gemini", True), "问眼前的：附图走多模态")
        self.assertEqual(len(calls), 1)
        self.assertEqual(r.w.lat["llm_ms_fastllm"], [350])

    def test_fastllm_error_falls_back_to_gemini(self):
        r, calls = self._text_rig([RuntimeError("连不上")], ["说：那就慢慢走。"])
        th = self.ask(r, "我今天有点累")
        self.assertEqual(th["provider"], "gemini")
        self.assertIn("连不上", th["fallback"])
        self.assertIsNone(r.calls[0]["image"], "退回多模态也不附图")
        self.assertEqual(r.said, ["那就慢慢走。"])
        self.assertEqual(r.w.stats["text_fallback"], 1)

    def test_fastllm_error_after_spoken_chunk_keeps_partial(self):
        state = {"n": 0}

        def boom():
            state["n"] += 1
            if state["n"] == 2:
                raise RuntimeError("读一半断了")
        r, calls = self._text_rig(["说：不对吧。你再想想看呢。"], ["说：不该被调用。"], boom_after=boom)
        th = self.ask(r, "我今天有点累")
        self.assertEqual(th["provider"], "fastllm")
        self.assertEqual(r.calls, [], "已经念出去一块：不再换模型重来")
        self.assertEqual(r.said[0], "不对吧。")

    def test_reply_text_model_empty_disables(self):
        r = Rig(["看见：路\n说：慢点走。"], text_fn=lambda *a: {"text": "说：不该被调用"}, reply_text_model="")
        self.assertIsNone(r.w.text_fn)

    def test_reply_image_fresh_window(self):
        for fresh, want_img in ((30, False), (0, True)):
            r = Rig(["看见：路\n说：慢点走。"], reply_image_fresh_s=fresh)
            r.frames.put(jpeg(SCENE))
            r.w._frame_tick(r.clock())
            r.w._mark_sent(r.w.scene_frame, "路", r.clock())
            r.w.pacer.scene_t = None
            r.clock.tick(10)
            r.frames.put(jpeg(PHOTOS[0]) if PHOTOS else variant(jpeg(SCENE), shift=300))   # 画面变了
            r.w._frame_tick(r.clock())
            r.w.pacer.scene_t = None
            t = r.w._new_turn("reply", "主人说完", utt={"text": "我今天有点累", "t_end": r.clock()})
            r.w._start_think(t)
            r.w.drain_voice()
            self.assertEqual(r.calls[-1]["image"] is not None, want_img, f"reply_image_fresh_s={fresh}")

    def test_repeated_say_line_spoken_once(self):
        r = Rig(["看见：路\n说：才发现？走吧。\n说：才发现？走吧。"])
        r.frames.put(jpeg(SCENE))
        r.w._frame_tick(r.clock())
        r.w.pacer.scene_t = None
        t = r.w._new_turn("reply", "主人说完", utt={"text": "你还挺机灵", "t_end": r.clock()})
        r.w._start_think(t)
        r.w.drain_voice()
        self.assertEqual(r.said, ["才发现？", "走吧。"])

    def test_name_matching(self):
        names = ["Nova", "Norva", "诺娃"]
        for t in ("Nova，你看", "nova你看", "NOVA 在吗", "No va，走吧", "嘿 Holanova，", "Norva,前面", "诺娃，前面"):
            self.assertTrue(W.name_called(t, names), t)
        for t in ("诺华的财报", "你看那棵树", "novel"):
            self.assertFalse(W.name_called(t, ["Nova", "诺娃"]), t)
        self.assertEqual(W.strip_names("No va，你好", names), "，你好")
        p = W.Pacer({"name": "Nova", "name_alias": ["诺娃"]})
        p.mode = W.TEXT
        self.assertEqual(p.wearer_utt(10, "nova 你帮我想想"), "reply")
        self.assertEqual(p.mode, W.VOICE)

    def test_hud_os_status_and_no_tele(self):
        r = Rig(["看见：路\n说：好呀，前面就是路口了。"])
        self.assertEqual(r.w.skin, "os")
        self.assertEqual(r.w.mode_label, "WALK", "os：模式名、名字、电量分开发，皮肤自己拼左上角")
        self.assertFalse(r.w.push_tele)
        r.w._tele_tick(r.clock() + 5)
        self.assertFalse(any("tele" in x for x in r.hud.log), "os 皮肤不推 tele")
        S = lambda: r.w._status_now(r.clock())[0]       # noqa: E731
        self.assertEqual(S(), "IDLE")
        r.w.wearer_talking = True
        self.assertEqual(S(), "LISTEN")
        self.assertTrue(r.w._sense_now(r.clock())["ear"], "主人在说 → 耳朵亮")
        r.w.wearer_talking = False
        r.w._wearer_end_t = r.clock()
        self.assertEqual(S(), "THINK", "刚说完、断句转写中")
        r.clock.tick(2)
        self.assertEqual(S(), "IDLE")
        r.w._pend(+1)
        self.assertEqual(S(), "THINK", "整句还在转写")
        r.w._pend(-1)
        self.assertEqual(S(), "IDLE")
        t = r.w._new_turn("reply", "主人说完", utt={"text": "前面怎么走", "t_end": r.clock()})
        self.assertEqual(S(), "THINK", "回话还没决定走哪条：快脑")
        seen = []
        orig_model, orig_say = r.model, r.say

        def model(system, text, image, on_text, should_stop, kind=None):
            seen.append(("model", S(), dict(r.w._sense_now(r.clock()))))
            return orig_model(system, text, image, on_text, should_stop, kind)

        def say(text, should_stop=None):
            seen.append(("say", S()))
            return orig_say(text, should_stop)
        r.w.model_fn, r.w.say_fn = model, say
        r.frames.put(jpeg(SCENE))
        r.w._frame_tick(r.clock())
        r.w.pacer.scene_t = None
        r.w._start_think(t)
        r.w.drain_voice()
        self.assertEqual(seen[0], ("model", "DEEP", {"eye": True, "ear": False}), "附图问眼前的：慢脑 DEEP、眼睛亮")
        self.assertEqual(seen[1], ("say", "VOICE"))
        self.assertFalse(r.w._sense_now(r.clock())["eye"], "看完眼睛灭")
        caps = [x["caption"] for x in r.hud.log if x.get("caption")]
        self.assertEqual(caps[-1], ["好呀，前面就是路口了。"])
        r.clock.tick(30)
        self.assertEqual(S(), "IDLE")
        r.w._caption_tick(r.clock())
        self.assertNotIn(None, [x.get("caption", 1) for x in r.hud.log[-3:]], "os 说完不清字幕（皮肤自己渐隐）")
        r.w.pacer.mode = W.TEXT
        self.assertEqual(S(), "TEXT")
        r.w.pacer.paused = True
        self.assertEqual(S(), "PAUSE")

    def test_skin_needs_glass_052(self):
        r = Rig()
        r.phone.glass_ver = "0.5.0"
        r.w._skin_tick()
        self.assertEqual((r.w.skin, r.w.mode_label, r.hud.state["skin"]), ("term", "WALK · Nova", "term"), "老眼镜画不了新 os")
        self.assertTrue(r.w.push_tele, "term 照旧推 tele")
        r.phone.glass_ver = "0.5.10"
        r.w._skin_tick()
        self.assertEqual((r.w.skin, r.hud.state["skin"], r.hud.state["mode"]), ("os", "os", "WALK"))
        r2 = Rig(skin="term")
        self.assertEqual(r2.w.skin, "term")
        r3 = Rig()
        r3.phone.glass_ver = None
        self.assertEqual(r3.w._skin_eff(), "term", "版本不知道：先发 term")

    def test_text_route_think_and_stall_on_fallback(self):
        seen = []
        r, calls = self._text_rig([RuntimeError("timed out")], ["说：那就慢慢走。"])
        orig = r.model

        def model(system, text, image, on_text, should_stop, kind=None):
            seen.append(r.w._status_now(r.clock()))
            return orig(system, text, image, on_text, should_stop, kind)
        r.w.model_fn = model
        r2, _ = self._text_rig(["说：不喜欢。太吵。"], [])
        st2 = []
        f2 = r2.w.text_fn

        def tf(system, text, on_text, should_stop):
            st2.append(r2.w._status_now(r2.clock())[0])
            return f2(system, text, on_text, should_stop)
        r2.w.text_fn = tf
        self.ask(r2, "你喜欢下雨吗")
        self.assertEqual(st2, ["THINK"], "纯文字快脑：THINK")
        self.ask(r, "我今天有点累")
        self.assertEqual(seen, [("STALL", "快脑超时")], "快脑超时、换多模态重试中：STALL + 原因")
        r.clock.tick(30)
        self.assertEqual(r.w._status_now(r.clock())[0], "IDLE")
        self.assertEqual(r.said, ["那就慢慢走。"])

    def test_on_wearer_text_hook(self):
        got = []
        r = Rig(["看见：路\n说：不该回。"])
        r.w.on_wearer_text = lambda text, meta: got.append((text, meta.get("src"), meta.get("voiced_s"))) or "关" in text
        v = r.w._register_wearer("Nova 关掉", r.clock(), {"voiced_s": 1.2})
        self.assertEqual(v, "mode_command")
        self.assertEqual(got, [("Nova 关掉", "walk_wearer", 1.2)])
        self.assertFalse([d for d in r.w.dialog if d["text"] == "Nova 关掉"], "口令不进对话记录")
        self.assertTrue([x for x in r.store.of("hear") if x.get("verdict") == "mode_command"])
        self.assertEqual(r.w._register_wearer("前面怎么走", r.clock(), {"voiced_s": 1.0}), "reply", "不是口令：照常")

        def boom(text, meta):
            raise RuntimeError("口令处理挂了")
        r.w.on_wearer_text = boom
        self.assertEqual(r.w._register_wearer("前面怎么走", r.clock(), {}), "reply", "钩子出错不影响回话")

    def test_os_caption_accumulates_and_bat(self):
        r = Rig(["看见：路\n说：第一句话说完了。第二句话也说完了。第三句话接着来了，还挺长的一句话。"])
        r.frames.put(jpeg(SCENE))
        r.w._frame_tick(r.clock())
        r.w.pacer.scene_t = None
        t = r.w._new_turn("reply", "主人说完", utt={"text": "前面是什么", "t_end": r.clock()})
        r.w._start_think(t)
        r.w.drain_voice()
        caps = [x["caption"] for x in r.hud.log if x.get("caption")]
        self.assertGreaterEqual(len(caps), 2, "每念一块推一次完整数组")
        self.assertEqual(caps[0], ["第一句话说完了。"])
        self.assertTrue(len(caps[-1]) >= 2 and all(W.disp_width(x) <= 18 for x in caps[-1]), caps[-1])
        self.assertEqual("".join(caps[-1]), "第一句话说完了。第二句话也说完了。第三句话接着来了，还挺长的一句话。")
        r.w.c["wear_pause"] = False
        n = len(r.hud.log)
        r.w._status_once({"glass_dev": {"bat_pct": 77, "app_ver": "0.5.2"}})
        r.w._status_once({"glass_dev": {"bat_pct": 77, "app_ver": "0.5.2"}})
        self.assertEqual([x for x in r.hud.log[n:] if "bat" in x], [{"bat": 77}], "电量变了才推")
        r.w._status_once({"glass_dev": {"bat_pct": 76, "app_ver": "0.4.0"}})
        self.assertEqual((r.hud.state.get("bat"), r.hud.state.get("skin")), (76, "term"), "眼镜降回老版本：改发 term")


class FakeTap:
    def __init__(self):
        self.boosts, self.stopped = [], False

    def boost(self, on):
        self.boosts.append(on)

    def fresh(self, which):
        return False

    def stop(self):
        self.stopped = True


class FakeCam:
    """假拍照：数次数、一律「拍不到」（不出帧 = 不会主动搭话去调模型）。"""

    def __init__(self):
        self.n = 0

    def take(self, reason, timeout_ms=None, check_sharp=False):
        import time as _t
        from core.phone import PhoneError
        self.n += 1
        _t.sleep(0.02)
        raise PhoneError("假：不拍")


class SessBudget(FakeBudget):
    def usd_hour(self):
        return 0.0

    def snapshot(self):
        return {}


class FakeAsr:
    stopped = False

    def stop(self):
        self.stopped = True


class FakeGem:
    """假 Gemini：本测不调模型（开场等要调模型的，在这儿报错、按出错处理）。"""

    def warm(self):
        pass

    @property
    def _thinking_override(self):
        raise RuntimeError("假 Gemini：生命周期测试不调模型")


class TestWalkSession(unittest.TestCase):
    def test_start_stop_restart_releases(self):
        import time as _t
        cfg = copy.deepcopy(load_config())
        cfg["scene"]["vad_engine"] = "energy"
        cfg["walk"].update(place_source="config", place="", photo_interval_s=0.1, hud=False, status_poll_s=0.1)
        tap, asr, store, cam = FakeTap(), FakeAsr(), FakeStore(), FakeCam()
        s = W.WalkSession(cfg, FakePhone(), store=store, asr=asr, tap=tap, gemini=FakeGem(), budget=SessBudget(),
                          camera=cam, ds=False)
        self.assertFalse(s.running)
        w1 = s.start()
        self.assertTrue(s.running)
        self.assertIs(s.start(), w1, "已在跑：回当前的，不重复起")
        _t.sleep(0.4)
        names = {th.name for th in w1._threads}
        self.assertTrue({"walk-listen", "walk-brain", "walk-voice"} <= names)
        self.assertIsNone(w1.text_fn, "ds=False：不走快模型")
        s.stop(timeout=3)
        self.assertFalse(s.running)
        self.assertIsNone(s.walk)
        self.assertFalse(any(th.is_alive() for th in w1._threads), "stop 后漫游线程都退出了")
        self.assertGreater(cam.n, 0)
        n = cam.n
        _t.sleep(0.3)
        self.assertEqual(cam.n, n, "stop 后不再拍照")
        self.assertEqual(tap.boosts, [True, False], "龙头加速开了又关")
        self.assertFalse(tap.stopped or asr.stopped, "传进来的 tap / asr 归调用方，不关")
        self.assertTrue([r for r in store.rows if r.get("type") == "walk" and r.get("action") == "stop"])
        w2 = s.start()
        self.assertIsNot(w2, w1, "再 start：新建一个 WalkMode")
        self.assertTrue(s.running)
        s.press()
        s.stop(timeout=3)
        self.assertFalse(any(th.is_alive() for th in w2._threads))
        s.stop()                                   # 重复 stop 不出错



# ================================================================ 眼镜连续取帧（GlassFrameSource）
def small_jpeg(size=(480, 640), q=60):
    from PIL import Image
    im = Image.open(SCENE).convert("RGB").resize(size)
    bio = io.BytesIO()
    im.save(bio, "JPEG", quality=q)
    return bio.getvalue()


class FakeGlassPhone(FakePhone):
    """假手机 0.7.4：/ear/cam 持有者 + /ear/frame（每次轮询给一帧）；photo 计次数（开着取帧时绝不能调）。"""
    glass_ver = "0.5.3"

    def __init__(self, cam_fail=0, code=None, unsupported=False, glass_ver="0.5.3"):
        super().__init__()
        self.caps, self.routes_known, self.glass_ver = {}, True, glass_ver
        self.cam_fail, self.code, self.unsupported = cam_fail, code, unsupported
        self.calls, self.holders, self.seq, self.photo_calls = [], set(), 0, 0
        self.state = "running"
        self.img = small_jpeg()
        self.lock = threading.Lock()

    def cam(self, on=None, owner="walk", kick=False, wait_ms=2500, **params):
        from core.phone import PhoneError, Unsupported
        with self.lock:
            self.calls.append({"on": on, "owner": owner, "kick": kick, "params": params})
            if self.unsupported:
                raise Unsupported("/ear/cam")
            if on and self.cam_fail > 0:
                self.cam_fail -= 1
                raise PhoneError("假：连不上手机")
            if self.code:
                return {"ok": False, "code": self.code, "message": "假：眼镜太老"}
            if on:
                self.holders.add(owner)
            elif on is False:
                self.holders.clear() if owner == "*" else self.holders.discard(owner)
            return {"ok": True, "cam": {"glass_state": self.state if self.holders else "off"}}

    def frame(self, after=None, wait_ms=0, owner=None, epoch=None):
        import time as _t
        _t.sleep(0.02)
        with self.lock:
            hs = sorted(self.holders)
            base = {"epoch": 7, "cam_state": self.state if hs else "off", "cam_wanted": bool(hs), "holders": hs,
                    "server_time": 10_000, "rx_at": 9_800, "xfer_ms": 300}
            if not hs or self.state != "running":
                return dict(base, data=None)
            self.seq += 1
            return dict(base, data=self.img, seq=self.seq, why="keep", diff=0.01, w=480, h=640)

    def photo(self, *a, **k):
        self.photo_calls += 1
        raise AssertionError("开着连续取帧不许调 /photo")


def wait_until(fn, timeout=5.0, step=0.02):
    import time as _t
    t0 = _t.time()
    while _t.time() - t0 < timeout:
        v = fn()
        if v:
            return v
        _t.sleep(step)
    return fn()


class TestGlassFrames(unittest.TestCase):
    def test_on_frames_off(self):
        ph, cam = FakeGlassPhone(), FakeCam()
        got = []
        src = W.make_frame_source({"frame_source": "glass_frames", "glass_wait_ms": 100}, camera=cam, on_frame=got.append, phone=ph)
        self.assertIsInstance(src, W.GlassFrameSource)
        src.start()
        fr = wait_until(src.latest)
        self.assertIsNotNone(fr)
        self.assertEqual(fr["src"], "glass_frames")
        self.assertEqual(fr["blur_min"], 13.5)
        self.assertIsNotNone(fr["sharp"])
        self.assertAlmostEqual(fr["t"], __import__("time").time() - 0.5, delta=0.3)   # 手机收帧 0.2 秒前 + 传输 0.3 秒
        on = ph.calls[0]
        self.assertEqual((on["on"], on["owner"]), (True, "walk"))
        self.assertEqual({k: on["params"][k] for k in ("fps", "w", "h", "q", "thr", "keep_s", "kbps", "rot", "lease_s")},
                         {"fps": 1, "w": 640, "h": 480, "q": 60, "thr": 0.15, "keep_s": 5, "kbps": 200, "rot": "auto", "lease_s": 60})
        wait_until(lambda: len(got) >= 3)
        self.assertGreaterEqual(len(got), 3)
        self.assertEqual([f["seq"] for f in got[:3]], [1, 2, 3])
        src.stop()
        self.assertTrue(wait_until(lambda: not ph.holders), "stop 后释放持有者（眼镜相机关）")
        self.assertEqual(ph.photo_calls, 0)
        self.assertEqual(cam.n, 0, "开着取帧时没走手机拍照")

    def test_kick_rate_limited(self):
        ph = FakeGlassPhone()
        src = W.GlassFrameSource(ph, {"glass_wait_ms": 100})
        src.start()
        wait_until(src.latest)
        for _ in range(5):
            src.kick()
        wait_until(lambda: any(c["kick"] for c in ph.calls))
        src.stop()
        kicks = [c for c in ph.calls if c["kick"]]
        self.assertEqual(len(kicks), 1, "1 秒内连点只发一次 kick")
        self.assertIsNone(kicks[0]["on"], "kick 不改开关")

    def test_retry_backoff_then_on(self):
        ph = FakeGlassPhone(cam_fail=2)
        src = W.GlassFrameSource(ph, {"glass_wait_ms": 100})
        src.BACKOFF = (0.05, 0.1, 0.2)
        src.start()
        self.assertTrue(wait_until(lambda: src._fails >= 1 or src.latest()))
        fr = wait_until(src.latest, timeout=3)
        src.stop()
        self.assertIsNotNone(fr, "连不上两次后按退避重试开上了")
        self.assertEqual(sum(1 for c in ph.calls if c["on"] is True), 3)
        self.assertEqual(src.stats["registers"], 1)

    def test_preempted_keeps_last_frame_never_photo(self):
        """眼镜相机被抢（waiting_retry）：不出新帧，latest() 还是最后那帧（walk 按 frame_max_age_s 判过期），绝不调 /photo。"""
        ph, cam = FakeGlassPhone(), FakeCam()
        src = W.GlassFrameSource(ph, {"glass_wait_ms": 50}, camera=cam)
        src.start()
        wait_until(lambda: (src.latest() or {}).get("seq", 0) >= 2)
        ph.state = "waiting_retry"
        _ = wait_until(lambda: src.cam_state == "waiting_retry")
        last = src.latest()
        import time as _t
        _t.sleep(0.3)
        self.assertEqual(src.latest()["seq"], last["seq"], "被抢期间没有新帧")
        self.assertEqual(src.cam_state, "waiting_retry")
        ph.state = "running"
        self.assertTrue(wait_until(lambda: src.latest()["seq"] > last["seq"]), "恢复后接着出帧")
        src.stop()
        self.assertEqual((ph.photo_calls, cam.n), (0, 0))
        self.assertIsNone(src._fallback, "没开 glass_photo_fallback：不换回手机拍照")

    def test_preempted_photo_fallback_only_when_allowed(self):
        ph, cam = FakeGlassPhone(), FakeCam()
        ph.state = "waiting_retry"
        src = W.GlassFrameSource(ph, {"glass_wait_ms": 30, "glass_photo_fallback": True, "glass_photo_fallback_after_s": 0.2,
                                      "photo_interval_s": 0.05}, camera=cam)
        with self.assertLogs("brain", level="WARNING") as lg:
            src.start()
            self.assertTrue(wait_until(lambda: src._fallback is not None))
        src.stop()
        self.assertIn("glass_photo_fallback=true", "\n".join(lg.output))
        self.assertFalse(ph.holders, "换手机拍照前先释放眼镜相机")

    def test_fallback_when_phone_too_old(self):
        ph, cam = FakeGlassPhone(unsupported=True), FakeCam()
        src = W.GlassFrameSource(ph, {"glass_wait_ms": 50, "photo_interval_s": 0.05}, camera=cam)
        with self.assertLogs("brain", level="WARNING") as lg:
            src.start()
            self.assertTrue(wait_until(lambda: cam.n >= 2), "退回手机拍照")
        src.stop()
        warn = [x for x in lg.output if "改用手机拍照" in x]
        self.assertEqual(len(warn), 1, "只警告一次")
        self.assertEqual(src.snapshot()["state"], "fallback")

    def test_fallback_when_glass_unsupported_or_old(self):
        for ph in (FakeGlassPhone(code="GLASS_UNSUPPORTED"), FakeGlassPhone(glass_ver="0.5.2")):
            cam = FakeCam()
            src = W.GlassFrameSource(ph, {"glass_wait_ms": 50, "photo_interval_s": 0.05}, camera=cam)
            with self.assertLogs("brain", level="WARNING"):
                src.start()
                self.assertTrue(wait_until(lambda: cam.n >= 1))
            src.stop()
            if ph.glass_ver == "0.5.2":
                self.assertEqual(ph.calls, [], "眼镜版本已知太老：一次都不试")
        self.assertFalse(isinstance(W.make_frame_source({"frame_source": "glass_frames"}, camera=FakeCam()), W.GlassFrameSource),
                         "没有手机对象：直接 phone_photo")

    def test_pause_releases_and_resume_reregisters(self):
        ph = FakeGlassPhone()
        src = W.GlassFrameSource(ph, {"glass_wait_ms": 50})
        src.start()
        wait_until(src.latest)
        src.pause(True)
        self.assertTrue(wait_until(lambda: not ph.holders), "摘下暂停：释放相机")
        src.pause(False)
        self.assertTrue(wait_until(lambda: "walk" in ph.holders), "戴回：重新登记")
        src.stop()
        self.assertTrue(wait_until(lambda: not ph.holders))

    def test_reregister_when_phone_lost_holder(self):
        ph = FakeGlassPhone()
        src = W.GlassFrameSource(ph, {"glass_wait_ms": 50})
        src.start()
        wait_until(src.latest)
        with ph.lock:
            ph.holders.clear()                    # 手机 App 重启 / 租期过了
        self.assertTrue(wait_until(lambda: "walk" in ph.holders), "发现名单里没自己 → 重新登记")
        src.stop()
        self.assertGreaterEqual(src.stats["reregister"], 1)

    def test_frame_tick_uses_frame_blur_min(self):
        r = Rig(skin="term")
        r.frames.put(jpeg(SCENE))
        r.frames.fr.update(sharp=14.0, blur_min=13.5)
        r.w._frame_tick(r.clock())
        self.assertEqual(r.w.stats["frames_blurry"], 0, "14 > 小图门槛 13.5：不算糊")
        r.frames.put(jpeg(SCENE))
        r.frames.fr.update(sharp=14.0)
        r.w._frame_tick(r.clock())
        self.assertEqual(r.w.stats["frames_blurry"], 1, "没带 blur_min：按原图门槛 15 算糊")

    def test_walk_session_glass_frames_start_stop(self):
        import time as _t
        cfg = copy.deepcopy(load_config())
        cfg["scene"]["vad_engine"] = "energy"
        cfg["walk"].update(place_source="config", place="", hud=False, status_poll_s=0.1, frame_source="glass_frames",
                           glass_wait_ms=100)
        ph, cam = FakeGlassPhone(), FakeCam()
        s = W.WalkSession(cfg, ph, store=FakeStore(), asr=FakeAsr(), tap=FakeTap(), gemini=FakeGem(), budget=SessBudget(),
                          camera=cam, ds=False)
        w = s.start()
        self.assertIsInstance(w.frames, W.GlassFrameSource)
        self.assertTrue(wait_until(lambda: "walk" in ph.holders), "进漫游：登记眼镜相机")
        wait_until(w.frames.latest)
        s.press()                                  # 看一眼：用最新帧 + kick，不拍照
        s.stop(timeout=3)
        self.assertTrue(wait_until(lambda: not ph.holders), "离开漫游：释放")
        _t.sleep(0.2)
        self.assertEqual((ph.photo_calls, cam.n), (0, 0), "整个漫游没调 /photo")


class TestGlassFramesMock(unittest.TestCase):
    """端到端：起 tests/mock_phone.py --cam（自己挑空闲端口，按 pid 关），用真的 core.phone.Phone 走 HTTP。"""

    @classmethod
    def setUpClass(cls):
        import socket
        import subprocess
        import time as _t
        import urllib.request

        def free_port():
            so = socket.socket()
            so.bind(("127.0.0.1", 0))
            port = so.getsockname()[1]
            so.close()
            assert port not in (8765, 8781, 8783, 8799)
            return port

        cls.procs = []

        def spawn(port, *extra):
            p = subprocess.Popen([sys.executable, os.path.join(HERE, "mock_phone.py"), "--port", str(port), *extra],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            cls.procs.append(p)
            for _ in range(100):
                try:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/status", timeout=1).read()
                    return
                except Exception:  # noqa: BLE001
                    _t.sleep(0.1)
            raise RuntimeError("mock_phone 没起来")
        cls.port, cls.port2 = free_port(), free_port()
        spawn(cls.port, "--cam", "--cam-gen-s", "0.3")     # GlassPhone 0.7.4 + GlassEar 0.5.3
        spawn(cls.port2)                                     # 老 App：没有 /ear/cam

    @classmethod
    def tearDownClass(cls):
        for p in cls.procs:
            p.terminate()
            try:
                p.wait(5)
            except Exception:  # noqa: BLE001
                p.kill()

    def mock(self, port=None, **q):
        import json
        import urllib.parse
        import urllib.request
        url = f"http://127.0.0.1:{port or self.port}/_mock/cam" + ("?" + urllib.parse.urlencode(q) if q else "")
        req = urllib.request.Request(url, data=b"" if q else None, method="POST" if q else "GET")
        return json.loads(urllib.request.urlopen(req, timeout=5).read())

    def test_e2e_longpoll_kick_preempt_hires_restart(self):
        import time as _t
        from core.phone import CamError, Phone
        ph = Phone(f"http://127.0.0.1:{self.port}")
        ph.probe_caps()
        self.assertTrue(ph.caps.get("ear_cam"))
        cam = FakeCam()
        got = []
        src = W.GlassFrameSource(ph, {"glass_wait_ms": 500}, camera=cam, on_frame=got.append)
        self.addCleanup(src.stop)
        t0 = _t.time()
        src.start()
        fr = wait_until(src.latest, timeout=5)
        first_s = _t.time() - t0
        self.assertIsNotNone(fr)
        self.assertLess(first_s, 2.0)
        self.assertEqual((fr["w"], fr["h"]), (480, 640))
        m = self.mock()
        self.assertEqual([h["owner"] for h in m["cam"]["holders"]], ["walk"])
        # 长轮询：帧一出来就到手（眼镜每 0.3 秒一帧）
        n0 = len(got)
        wait_until(lambda: len(got) >= n0 + 3, timeout=5)
        gaps = [b["t"] - a["t"] for a, b in zip(got[n0:], got[n0 + 1:n0 + 3])]
        self.assertTrue(all(0.1 < g < 1.0 for g in gaps), gaps)
        # kick：眼镜改成 5 秒一帧，点一下应该马上来一帧（why=force）
        self.mock(gen_s=5)
        _t.sleep(0.4)
        n1 = len(got)
        t1 = _t.time()
        src.kick()
        self.assertTrue(wait_until(lambda: len(got) > n1, timeout=3))
        self.assertLess(_t.time() - t1, 1.5)
        self.assertEqual(got[-1]["why"], "force")
        self.mock(gen_s=0.3)
        # 被抢：3 秒不出帧、状态 waiting_retry（长轮询到点回 204 时带回来），手上还是最后一帧；之后自己恢复
        self.mock(fail="CAMERA_IN_USE", secs=3)
        self.assertTrue(wait_until(lambda: src.cam_state == "waiting_retry", timeout=2))
        last = src.latest()["seq"]
        _t.sleep(0.8)
        self.assertEqual(src.latest()["seq"], last)
        self.assertTrue(wait_until(lambda: src.latest()["seq"] > last, timeout=4), "抢完恢复出帧")
        # 高清：同一会话拍一张 1080×1920
        h = ph.frame_hires(owner="scene", wait_ms=5000)
        self.assertEqual((h["w"], h["h"]), (1080, 1920))
        self.assertGreater(len(h["data"]), 30_000)
        # 手机 App 重启：名单丢了、epoch 变了 → 自己重新登记，帧接着来
        self.mock(restart=1)
        s0 = src.latest()["seq"]
        self.assertTrue(wait_until(lambda: [x["owner"] for x in self.mock()["cam"]["holders"]] == ["walk"], timeout=5))
        self.assertTrue(wait_until(lambda: src.latest()["seq"] > s0, timeout=5))
        src.stop()
        self.assertTrue(wait_until(lambda: not self.mock()["cam"]["holders"], timeout=4), "stop → 眼镜相机关")
        m = self.mock()
        self.assertEqual(m["photo_while_cam"], 0, "开着取帧时大脑一次 /photo 都没调")
        self.assertEqual(cam.n, 0)
        with self.assertRaises(CamError) as ce:
            ph.frame_hires(wait_ms=2000)
        self.assertEqual(ce.exception.code, "CAM_OFF")

    def test_e2e_old_phone_falls_back(self):
        from core.phone import Phone
        ph = Phone(f"http://127.0.0.1:{self.port2}")
        ph.probe_caps()
        self.assertFalse(ph.caps.get("ear_cam"))
        cam = FakeCam()
        src = W.GlassFrameSource(ph, {"glass_wait_ms": 500, "photo_interval_s": 0.05}, camera=cam)
        self.addCleanup(src.stop)
        with self.assertLogs("brain", level="WARNING") as lg:
            src.start()
            self.assertTrue(wait_until(lambda: cam.n >= 1, timeout=3))
        src.stop()
        self.assertTrue(any("没有 /ear/cam" in x for x in lg.output))

    def test_e2e_glass_unsupported_falls_back(self):
        from core.phone import Phone
        self.mock(unsupported=1)
        try:
            ph = Phone(f"http://127.0.0.1:{self.port}")
            cam = FakeCam()
            src = W.GlassFrameSource(ph, {"glass_wait_ms": 500, "photo_interval_s": 0.05}, camera=cam)
            self.addCleanup(src.stop)
            with self.assertLogs("brain", level="WARNING"):
                src.start()
                self.assertTrue(wait_until(lambda: cam.n >= 1, timeout=3))
            src.stop()
            self.assertFalse(self.mock()["cam"]["holders"])
        finally:
            self.mock(unsupported=0)


if __name__ == "__main__":
    unittest.main()
