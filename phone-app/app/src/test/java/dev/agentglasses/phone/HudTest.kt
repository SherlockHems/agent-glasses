package dev.agentglasses.phone

import dev.agentglasses.proto.Hud
import dev.agentglasses.proto.HudLayout
import dev.agentglasses.proto.HudLayout.Box
import dev.agentglasses.proto.Roll
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * 0.5.0 hud 协议 + 自绘界面版式的纯逻辑。
 * 眼镜端 GlassEar 0.5.0 和手机端 GlassPhone 0.7.0 用的是同一份 glass-app/proto/java/.../Hud.kt、HudLayout.kt。
 * 跑法：cd phone-app && ./gradlew :app:testDebugUnitTest
 */
class HudTest {

    private fun merge(old: Hud.State, json: String) = Hud.merge(old, JSONObject(json).opt("hud"))

    private val example = """{"hud": {"skin": "term", "mode": "EQ 作弊器", "status": "LIVE",
        "gauge": {"label": "说谎概率", "pct": 37, "demo": true}, "tags": ["在试探", "别急着解释"],
        "caption": ["你看那家店门口排的队，", "要不要过去看看卖的什么？"], "see": "街角 · 咖啡店 · 3 人",
        "radar": [{"x": -0.4, "d": 0.6, "spk": true}, {"x": 0.3, "d": 0.8}],
        "tele": {"asr_ms": 412, "llm_ms": 388, "model": "fast", "tok": 1532}, "boot": true}}"""

    // ------------------------------------------------------------------ 合并语义

    @Test fun contractExampleParses() {
        val m = merge(Hud.EMPTY, example)
        val s = m.state
        assertEquals("term", s.skin); assertTrue(s.isTerm)
        assertEquals("EQ 作弊器", s.mode); assertEquals("LIVE", s.status)
        assertEquals(37, s.gauge!!.pct); assertEquals("说谎概率", s.gauge!!.label); assertTrue(s.gauge!!.demo)
        assertEquals(listOf("在试探", "别急着解释"), s.tags)
        assertEquals(2, s.caption.size)
        assertEquals("街角 · 咖啡店 · 3 人", s.see)
        assertEquals(2, s.radar.size); assertTrue(s.radar[0].spk); assertFalse(s.radar[1].spk)
        assertEquals(-0.4f, s.radar[0].x, 1e-6f)
        // 顺序：安卓的 org.json 保留收到的顺序，JVM 单测用的 org.json 不保留，这里按集合比
        assertEquals(setOf("asr_ms" to "412", "llm_ms" to "388", "model" to "fast", "tok" to "1532"), s.tele.toSet())
        assertTrue(m.boot); assertTrue(m.teleRx); assertFalse(m.reset)
        assertTrue(m.changed.containsAll(listOf("skin", "mode", "status", "gauge", "tags", "caption", "see", "radar", "tele")))
    }

    @Test fun mergeKeepsMissingOverridesGivenClearsNull() {
        val s0 = merge(Hud.EMPTY, example).state
        // 只推 tele：别的全保持
        val m1 = merge(s0, """{"hud":{"tele":{"asr_ms":500}}}""")
        assertEquals(s0.copy(tele = listOf("asr_ms" to "500")), m1.state)
        assertEquals(setOf("tele"), m1.changed)
        assertFalse(m1.boot)
        // 覆盖 gauge、null 清 tags 和 see
        val m2 = merge(m1.state, """{"hud":{"gauge":{"label":"x","pct":80},"tags":null,"see":null}}""")
        assertEquals(80, m2.state.gauge!!.pct); assertFalse(m2.state.gauge!!.demo)
        assertTrue(m2.state.tags.isEmpty()); assertNull(m2.state.see)
        assertEquals("EQ 作弊器", m2.state.mode)
        assertEquals(setOf("gauge", "tags", "see"), m2.changed)
        // gauge null = 不显示
        assertNull(merge(m2.state, """{"hud":{"gauge":null}}""").state.gauge)
    }

    @Test fun hudNullResetsToPlain() {
        val s0 = merge(Hud.EMPTY, example).state
        val m = merge(s0, """{"hud":null}""")
        assertEquals(Hud.EMPTY, m.state); assertEquals("plain", m.state.skin); assertTrue(m.reset)
        assertTrue(Hud.merge(s0, null).reset)
        assertTrue(Hud.merge(s0, JSONObject.NULL).reset)
        assertTrue(Hud.merge(s0, "垃圾").reset)
        // 空状态再清一次：没有变化
        assertTrue(Hud.merge(Hud.EMPTY, null).changed.isEmpty())
    }

    @Test fun unknownFieldsIgnoredUnknownSkinIsPlain() {
        val s0 = merge(Hud.EMPTY, """{"hud":{"skin":"term"}}""").state
        // 0.5.1：不认识的 skin 值按 plain（0.5.0 是忽略保持原皮肤）；不认识的字段照旧忽略
        val m = merge(s0, """{"hud":{"skin":"matrix","whatever":1,"mode":"走走"}}""")
        assertEquals("plain", m.state.skin)
        assertEquals("走走", m.state.mode)
        assertEquals(setOf("skin", "mode"), m.changed)
        // 没给 skin：保持
        assertEquals("term", merge(s0, """{"hud":{"mode":"x"}}""").state.skin)
        // skin: null = plain
        assertEquals("plain", merge(s0, """{"hud":{"skin":null}}""").state.skin)
        assertEquals("term", Hud.skinOf(" TERM ")); assertNull(Hud.skinOf("x"))
        assertEquals("os", Hud.skinOf(" OS ")); assertEquals("os", Hud.skinOrPlain("os"))
        assertEquals("plain", Hud.skinOrPlain("matrix")); assertEquals("plain", Hud.skinOrPlain(null)); assertEquals("plain", Hud.skinOrPlain(""))
        // os 能切、能存进 toJson 再合并回来
        val so = merge(s0, """{"hud":{"skin":"os"}}""").state
        assertTrue(so.isOs); assertFalse(so.isTerm)
        assertEquals("os", merge(Hud.EMPTY, JSONObject().put("hud", Hud.toJson(so)).toString()).state.skin)
    }

    @Test fun statusKindMapping() {
        // §7.2：LISTEN / THINK / VOICE / TEXT / IDLE / PAUSE，大小写和空白不敏感，LIVE = LISTEN，不认识 / 没给 = IDLE
        val all = mapOf("LISTEN" to Hud.Status.LISTEN, "think" to Hud.Status.THINK, " Voice " to Hud.Status.VOICE,
            "TEXT" to Hud.Status.TEXT, "IDLE" to Hud.Status.IDLE, "pause" to Hud.Status.PAUSE,
            "LIVE" to Hud.Status.LISTEN, "BOOT" to Hud.Status.IDLE, "TALK" to Hud.Status.IDLE, "" to Hud.Status.IDLE)
        for ((k, v) in all) assertEquals(k, v, Hud.statusOf(k))
        assertEquals(Hud.Status.IDLE, Hud.statusOf(null))
        assertEquals(Hud.Status.VOICE, merge(Hud.EMPTY, """{"hud":{"status":"VOICE"}}""").state.statusKind)
        assertEquals(Hud.Status.IDLE, Hud.EMPTY.statusKind)
        // status 文字照原样存（term 原样显示）
        assertEquals("LIVE", merge(Hud.EMPTY, """{"hud":{"status":"LIVE"}}""").state.status)
    }

    @Test fun clampsAndLimits() {
        val s = merge(Hud.EMPTY, """{"hud":{"gauge":{"pct":140},"tags":["a","","b","c","d"],"caption":"一\n二\n三",
            "radar":[{"x":-3,"d":2},{"x":"0.5"},{"d":0.1},{"x":0,"d":0,"spk":true}],"tele":{"usd":0.25,"n":null}}}""").state
        assertEquals(100, s.gauge!!.pct)
        assertEquals(listOf("a", "b", "c"), s.tags)
        assertEquals(listOf("一", "二", "三"), s.caption)   // 0.5.2：caption 最多收 6 行（plain / term 画最后 2 行）
        assertEquals(3, s.radar.size)   // 没 x 的点丢掉
        assertEquals(-1f, s.radar[0].x, 0f); assertEquals(1f, s.radar[0].d, 0f)
        assertEquals(0.5f, s.radar[1].d, 0f)   // d 缺省 0.5
        assertEquals(listOf("usd" to "0.3"), s.tele)   // 小数留 1 位；null 值丢掉
        assertNull(merge(Hud.EMPTY, """{"hud":{"gauge":{"label":"没有 pct"}}}""").state.gauge)
        assertEquals(0, merge(Hud.EMPTY, """{"hud":{"gauge":{"pct":-5}}}""").state.gauge!!.pct)
        assertEquals(42, merge(Hud.EMPTY, """{"hud":{"gauge":{"pct":"41.6%"}}}""").state.gauge!!.pct)
    }

    @Test fun toJsonRoundTripsThroughMerge() {
        val s0 = merge(Hud.EMPTY, example).state
        val j = JSONObject().put("hud", Hud.toJson(s0)).toString()
        // 整份 toJson 合并到任何旧状态都得到同一份
        assertEquals(s0, merge(Hud.EMPTY, j).state)
        val other = merge(Hud.EMPTY, """{"hud":{"skin":"plain","mode":"别的","gauge":{"pct":1},"radar":[{"x":1}]}}""").state
        assertEquals(s0, merge(other, j).state)
        // 空状态的 toJson 合并回来也是空
        assertEquals(Hud.EMPTY, merge(other, JSONObject().put("hud", Hud.toJson(Hud.EMPTY)).toString()).state)
    }

    // ------------------------------------------------------------------ roll 追加字段

    @Test fun rollNoteTagAndDeep() {
        val f = Roll.parse(JSONObject("""{"seq":18,"lines":["a"],"cur":0,"done":-1,"max_lines":4,
            "note":["下一步：主动讲怎么查成分占比","备：问标签看哪几行"],"note_tag":"NEXT","deep":"标称上限不等于实际占比"}"""))
        assertEquals("next", f.noteTag)
        assertEquals("标称上限不等于实际占比", f.deep)
        assertEquals(2, f.note.size)
        // 缺省 / 空串 = 不显示
        val g = Roll.parse(JSONObject("""{"lines":["a"],"deep":"  "}"""))
        assertNull(g.deep); assertNull(g.noteTag)
        // 只有 deep 也不算清屏
        assertFalse(Roll.parse(JSONObject("""{"lines":[],"deep":"慢脑"}""")).isClear)
        assertTrue(Roll.parse(JSONObject("""{"lines":[],"deep":""}""")).isClear)
    }

    // ------------------------------------------------------------------ 版式

    @Test fun termLinesMatchDesignExamples() {
        val l4 = HudLayout.termLines(null, 4)
        assertEquals(20f, l4.f, 0f); assertEquals(27f, l4.p, 0f)
        assertEquals(106f, l4.top, 0f); assertEquals(214f, l4.bottom, 0f)
        val l6 = HudLayout.termLines(24f, 6)
        assertEquals(20f, l6.f, 0f); assertEquals(25f, l6.p, 0f)
        val l8 = HudLayout.termLines(null, 8)
        assertEquals(15f, l8.f, 0f); assertEquals(19f, l8.p, 0f)
        // size_sp 比 20 小就用它
        assertEquals(16f, HudLayout.termLines(16f, 4).f, 0f)
        // deep：紧跟答案区 + 6，最多到 266
        assertEquals(220f, HudLayout.termDeepTop(l4), 0f)
        assertEquals(262f, HudLayout.termDeepTop(l6), 0f)
        assertEquals(266f, HudLayout.termDeepTop(HudLayout.termLines(null, 7)), 0f)   // 答案区最多 154 高 → deep 最低 266
        assertEquals(15f, HudLayout.termNoteF(null), 0f)
        assertEquals(12f, HudLayout.termNoteF(8f), 0f)
        assertEquals(16f, HudLayout.termNoteF(30f), 0f)
    }

    @Test fun plainLayoutMatchesDesign() {
        val p = HudLayout.plain(null, null, 4)
        assertEquals(22f, p.af, 0f); assertEquals(29f, p.ap, 0f)
        assertEquals(16f, p.nf, 0f); assertEquals(22f, p.np, 0f)
        assertEquals(60f, p.a0, 0f)
        assertEquals(18f, p.deepF, 0f)
        assertEquals(60f + 4 * 29f + 4f, p.deepTop, 0f)
        assertTrue(p.deepFits)
        // 行太多 deep 超出 376 就不画
        assertFalse(HudLayout.plain(null, null, 12).deepFits)
        // 调试小字开着时版面整体下移
        assertEquals(100f + 2 * 22f + 6f, HudLayout.plain(null, null, 4, top = 100f).a0, 0f)
    }

    @Test fun termDecorNeverOverlapsText() {
        // 文字框：note（有仪表时收窄到 340）、标签行、答案线（max_lines 1..8）、deep、caption、see
        for (gauge in listOf(true, false)) {
            val note = HudLayout.noteBox(gauge)
            val tags = HudLayout.tagsBox(gauge)
            val decor = mutableListOf(HudLayout.RAIL_L_BOX, HudLayout.RAIL_R_BOX, HudLayout.TOP_BOX, HudLayout.RADAR_BOX)
            if (gauge) decor += HudLayout.GAUGE_BOX
            for (n in 1..8) {
                val l = HudLayout.termLines(null, n)
                val answer = Box(HudLayout.X0, l.top, HudLayout.X1, l.bottom)
                val dt = HudLayout.termDeepTop(l)
                val deep = Box(HudLayout.X0, dt, HudLayout.X1, dt + HudLayout.DEEP_H)
                val caption = Box(HudLayout.X0, HudLayout.CAPTION_T, HudLayout.X1, HudLayout.CAPTION_T + 2 * HudLayout.CAPTION_H)
                for (t in listOf(note, tags, deep, HudLayout.SEE_BOX, caption)) for (d in decor) {
                    assertFalse("文字框 $t 和装饰 $d 相交（gauge=$gauge）", t.intersects(d))
                }
                // 答案线首行字身从 106 起，仪表内容下沿 104：只查答案线和轨道 / 雷达
                for (d in listOf(HudLayout.RAIL_L_BOX, HudLayout.RAIL_R_BOX, HudLayout.RADAR_BOX)) assertFalse(answer.intersects(d))
                assertTrue("deep 下沿不进雷达（≤ 288）", deep.b <= 288f)
            }
        }
    }

    @Test fun baselineFormula() {
        assertEquals(34f + Math.round(21f / 2f + 15f * 0.36f), HudLayout.baseline(34f, 21f, 15f), 0f)
        assertEquals(106f + 21f, HudLayout.baseline(106f, 27f, 20f), 0f)   // round(13.5 + 7.2) = 21
    }

    // ------------------------------------------------------------------ 文字

    /** 测宽：每个码点 10 px（「…」也 10 px）。 */
    private val m10: (String) -> Float = { s -> s.codePointCount(0, s.length) * 10f }

    @Test fun fitLineScalesThenEllipsizes() {
        assertEquals(Pair(1f, "一二三"), HudLayout.fitLine("一二三", 30f, m10))
        // 宽 100，放 90：压到 0.9 倍
        val (sx, s) = HudLayout.fitLine("一二三四五六七八九十", 90f, m10)
        assertEquals(0.9f, sx, 1e-6f); assertEquals("一二三四五六七八九十", s)
        // 宽 100，放 50：0.85 也放不下 → 截断，截后宽 ≤ 50/0.85
        val (sx2, s2) = HudLayout.fitLine("一二三四五六七八九十", 50f, m10)
        assertEquals(0.85f, sx2, 0f)
        assertTrue(s2.endsWith("…")); assertTrue(m10(s2) <= 50f / 0.85f)
        assertEquals("一二三四…", s2)
    }

    @Test fun ellipsizeKeepsEmojiWhole() {
        val s = "a😀b😀c😀d"
        val r = HudLayout.ellipsize(s, 40f, m10)
        assertEquals("a😀b…", r)
        assertEquals("", HudLayout.ellipsize(s, 5f, m10))
        assertEquals(s, HudLayout.ellipsize(s, 100f, m10))
        assertEquals("a😀", HudLayout.prefixCp(s, 2))
    }

    @Test fun chipsDropFromBack() {
        // 每个标签 3 字 = 30 + 12 = 42 宽，间距 6：40..82, 88..130, 136..178
        val all = HudLayout.chips(listOf("在试探", "别解释", "再推进"), 440f, m10)
        assertEquals(3, all.size); assertEquals(136f, all[2].l, 0f); assertEquals(178f, all[2].r, 0f)
        val two = HudLayout.chips(listOf("在试探", "别解释", "再推进"), 170f, m10)
        assertEquals(listOf("在试探", "别解释"), two.map { it.text })
        assertTrue(HudLayout.chips(listOf("很长很长很长很长很长"), 100f, m10).isEmpty())
    }

    // ------------------------------------------------------------------ 动画与数据轨

    @Test fun gaugeEasesAndStops() {
        var v = 0f
        var steps = 0
        var moving = true
        while (moving && steps < 100) { val r = HudLayout.gaugeStep(v, 37f); v = r.first; moving = r.second; steps++ }
        assertEquals(37f, v, 0f)
        assertTrue("应在约 1 秒内到位，实际 $steps 拍", steps in 5..15)
        assertEquals(Pair(37f, false), HudLayout.gaugeStep(36.7f, 37f))
        assertEquals(0f, HudLayout.gaugeSweep(0f), 0f); assertEquals(240f, HudLayout.gaugeSweep(100f), 0f)
        assertEquals(240f, HudLayout.gaugeSweep(150f), 0f)
    }

    @Test fun railEntriesPerDesign() {
        val tele = listOf("asr_ms" to "412", "llm_ms" to "388", "model" to "fastllm", "tok" to "15320", "usd" to "0.3", "note" to "文字")
        val a = HudLayout.railEntries(tele, false)
        assertEquals(listOf("A412", "L388", "U0.3"), a.left.map { it.text })
        assertEquals(listOf("FASTL", "T15k"), a.right.map { it.text })
        assertEquals(412f / 1000f * 24f, a.left[0].barLen, 1e-4f)
        assertEquals(0f, a.right[0].barLen, 0f)
        assertTrue(a.toggle)
        // 未知数值字段左右交替
        val b = HudLayout.railEntries(listOf("x" to "1", "y" to "2"), a.toggle)
        assertEquals(listOf("Y2"), b.left.map { it.text }); assertEquals(listOf("X1"), b.right.map { it.text })
        assertEquals(24f, HudLayout.railEntries(listOf("asr_ms" to "5000"), false).left[0].barLen, 0f)
        assertEquals(HudLayout.G70, HudLayout.railColor(0)); assertEquals(HudLayout.G20, HudLayout.railColor(15))
    }

    @Test fun bootTimeline() {
        val lines = HudLayout.bootLines("fast", null)
        assertEquals("CORE   fast OK", lines[3]); assertEquals("MODE   STANDBY", lines[4])
        assertEquals("CORE   ready OK", HudLayout.bootLines(null, "EQ")[3])
        assertEquals(listOf(0, 0, 0, 0, 0), HudLayout.bootTyped(lines, 300))
        val mid = HudLayout.bootTyped(lines, 390)
        assertEquals(lines[0].length / 2, mid[0]); assertEquals(0, mid[1])
        assertEquals(lines.map { it.length }, HudLayout.bootTyped(lines, 1200))
        assertEquals(0f, HudLayout.bootArm(0), 0f); assertEquals(18f, HudLayout.bootArm(300), 0f); assertEquals(18f, HudLayout.bootArm(5000), 0f)
        assertEquals(HudLayout.TOP_R, HudLayout.bootRuleX(300), 0f)
    }

    @Test fun radarAndScan() {
        val (x0, y0) = HudLayout.radarDot(0f, 1f)
        assertEquals(393f, x0, 1e-3f); assertEquals(344f - 48f, y0, 1e-3f)
        val (x1, y1) = HudLayout.radarDot(1f, 1f)   // 右 60°
        assertEquals(393f + 48f * Math.sin(Math.toRadians(60.0)).toFloat(), x1, 1e-3f)
        assertEquals(344f - 24f, y1, 1e-3f)
        assertEquals(344f - 6f, HudLayout.radarDot(0f, 0f).second, 1e-3f)   // 最近也离原点 6
        assertEquals(36f, HudLayout.scanY(0), 0f); assertEquals(36f, HudLayout.scanY(6000), 0f)
        assertEquals(36f + 310f / 2f, HudLayout.scanY(3000), 1e-3f)
        assertEquals(270f, HudLayout.radarSweepDeg(0), 1e-3f); assertEquals(330f, HudLayout.radarSweepDeg(750), 1e-3f)
    }
}
