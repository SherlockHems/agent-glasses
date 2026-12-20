package dev.agentglasses.phone

import dev.agentglasses.proto.Hud
import dev.agentglasses.proto.OsLayout
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * 0.5.2 hud 追加字段的纯逻辑：sense / stall / name / bat 合并、status 加 DEEP / STALL、
 * caption 6 行与「最后 3 行 + 上滚」的字幕流、THINK / DEEP 计时、eye 8 秒自动熄灭、日期时间与电量格式。
 * 眼镜 GlassEar 0.5.2 与手机 GlassPhone 0.7.3 共用 glass-app/proto/java/.../Hud.kt、OsLayout.kt。
 * 跑法：cd phone-app && ./gradlew :app:testDebugUnitTest
 */
class Hud052Test {

    private fun merge(old: Hud.State, json: String) = Hud.merge(old, JSONObject(json).opt("hud"))

    // ------------------------------------------------------------------ 合并语义

    @Test fun senseMergesByField() {
        val m1 = merge(Hud.EMPTY, """{"hud":{"sense":{"eye":true,"ear":true}}}""")
        assertTrue(m1.state.eye); assertTrue(m1.state.ear); assertTrue(m1.eyeRx); assertTrue("sense" in m1.changed)
        // 只给 ear：eye 保持
        val m2 = merge(m1.state, """{"hud":{"sense":{"ear":false}}}""")
        assertTrue(m2.state.eye); assertFalse(m2.state.ear); assertFalse(m2.eyeRx)
        // 再推一次一样的 eye = true：状态没变，但算「更新」（重置 8 秒计时）
        val m3 = merge(m2.state, """{"hud":{"sense":{"eye":true}}}""")
        assertTrue(m3.eyeRx); assertFalse("sense" in m3.changed)
        // 子字段 null = false；"sense": null = 两个都灭
        assertFalse(merge(m1.state, """{"hud":{"sense":{"eye":null}}}""").state.eye)
        val m4 = merge(m1.state, """{"hud":{"sense":null}}""")
        assertFalse(m4.state.eye); assertFalse(m4.state.ear)
        // 没给 sense：保持
        assertTrue(merge(m1.state, """{"hud":{"mode":"漫游"}}""").state.ear)
        // 字符串 / 数字也认
        assertTrue(merge(Hud.EMPTY, """{"hud":{"sense":{"eye":"true","ear":1}}}""").state.let { it.eye && it.ear })
    }

    @Test fun stallNameBatMerge() {
        val s = merge(Hud.EMPTY, """{"hud":{"status":"STALL","stall":"网络慢","name":"Nova","bat":"37%"}}""").state
        assertEquals("网络慢", s.stall); assertEquals("Nova", s.name); assertEquals(37, s.bat)
        assertEquals(Hud.Status.STALL, s.statusKind)
        val c = merge(s, """{"hud":{"stall":null,"name":"","bat":null}}""").state
        assertNull(c.stall); assertNull(c.name); assertNull(c.bat)
        assertEquals(100, merge(Hud.EMPTY, """{"hud":{"bat":140}}""").state.bat)
        // stall 原因截短（码点）
        assertEquals(Hud.MAX_STALL, merge(Hud.EMPTY, """{"hud":{"stall":"一二三四五六七八九十一二三四五六七八九十"}}""").state.stall!!.length)
        // 整份清空回 plain 也清掉新字段
        assertEquals(Hud.EMPTY, Hud.merge(s, null).state)
    }

    @Test fun statusDeepStall() {
        assertEquals(Hud.Status.DEEP, Hud.statusOf(" deep "))
        assertEquals(Hud.Status.STALL, Hud.statusOf("Stall"))
        assertEquals(Hud.Status.THINK, Hud.statusOf("THINK"))
        assertEquals(Hud.Status.IDLE, Hud.statusOf("STUCK"))
        // 八种状态都有 orb 形态，THINK 与 DEEP 明显不同（图元数、有无中心核、转速）
        for (st in Hud.Status.values()) assertTrue(OsLayout.orb(st, 40f, 200f, 0, false).isNotEmpty())
        val th = OsLayout.orb(Hud.Status.THINK, 40f, 200f, 400, false)
        val dp = OsLayout.orb(Hud.Status.DEEP, 40f, 200f, 400, false)
        assertTrue(dp.size != th.size)
        assertTrue(dp.any { it is OsLayout.Prim.Circle && it.fill })
        assertFalse(th.any { it is OsLayout.Prim.Circle && it.fill })
        assertTrue(OsLayout.orbIntervalMs(Hud.Status.STALL) > 0)
    }

    @Test fun captionSixAndTail() {
        val s = merge(Hud.EMPTY, """{"hud":{"caption":["1","2","3","4","5","6","7"]}}""").state
        assertEquals(listOf("1", "2", "3", "4", "5", "6"), s.caption)
        assertEquals(listOf("5", "6"), Hud.captionTail(s.caption, Hud.PLAIN_CAPTION))
        assertEquals(listOf("1"), Hud.captionTail(listOf("1"), 2))
    }

    @Test fun toJsonRoundTripWithNewFields() {
        val s0 = merge(Hud.EMPTY, """{"hud":{"skin":"os","status":"DEEP","sense":{"eye":true,"ear":false},"stall":"模型超时",
            "name":"Nova","bat":55,"caption":["a","b","c","d"]}}""").state
        val j = JSONObject().put("hud", Hud.toJson(s0)).toString()
        assertEquals(s0, merge(Hud.EMPTY, j).state)
        assertEquals(s0, merge(merge(Hud.EMPTY, """{"hud":{"sense":{"ear":true},"name":"X","bat":1}}""").state, j).state)
        assertEquals(Hud.EMPTY, merge(s0, JSONObject().put("hud", Hud.toJson(Hud.EMPTY)).toString()).state)
    }

    // ------------------------------------------------------------------ 字幕流（§7.5：最后 3 行 + 上滚）

    @Test fun captionStreamAppendsAndScrolls() {
        val cs = OsLayout.CaptionStream()
        assertTrue(cs.update(listOf("你好"), 1000))
        assertEquals(1000L, cs.para)
        assertEquals(1000L, cs.charAt(0, 0)); assertEquals(1055L, cs.charAt(0, 1))
        assertEquals(-1, cs.newest(999)); assertEquals(0, cs.newest(1000))
        // 同一行变长：旧字时刻不变，新字接在后面（max(到达, 前一字 + 55)）
        cs.update(listOf("你好呀"), 1030)
        assertEquals(1000L, cs.charAt(0, 0)); assertEquals(1110L, cs.charAt(0, 2)); assertEquals(1000L, cs.para)
        // 新一行：第 0 字 = 到达时刻（前一字早出完了）；这一行开始时才算最新行（才开始上滚）
        cs.update(listOf("你好呀", "第二行"), 5000)
        assertEquals(5000L, cs.charAt(1, 0)); assertEquals(0, cs.newest(4999)); assertEquals(1, cs.newest(5000))
        cs.update(listOf("你好呀", "第二行", "第三行"), 6000)
        cs.update(listOf("你好呀", "第二行", "第三行", "第四行"), 7000)
        assertEquals(3, cs.newest(7000))
        assertEquals(7000L + 2 * 55, cs.last); assertEquals(cs.last + 640, cs.ready)
        // 可见 = 最新已开始行及其上 2 行：第二、三、四行 = 9 字
        assertEquals(9, cs.visibleChars(7200))
        // 一次来两行：后一行排在前一行后面（两行之间不停顿）
        cs.update(listOf("你好呀", "第二行", "第三行", "第四行", "五", "六"), 9000)
        assertEquals(9000L, cs.charAt(4, 0)); assertEquals(9055L, cs.charAt(5, 0))
        assertEquals(4, cs.newest(9000)); assertEquals(5, cs.newest(9055))
        // 大脑丢掉开头的行（6 行上限后前挪）：仍算延续，旧字保留时刻
        cs.update(listOf("第二行", "第三行", "第四行", "五", "六", "七"), 9100)
        assertEquals(1000L, cs.para)
        assertEquals(9055L, cs.charAt(4, 0))   // 「六」
        assertEquals(9110L, cs.charAt(5, 0))   // 「七」排在「六」后面
        // 同样内容重推：不变
        assertFalse(cs.update(listOf("第二行", "第三行", "第四行", "五", "六", "七"), 9500))
        // 不是旧数组的延长 = 新的一段：从第 0 字重新出现
        cs.update(listOf("换个话题"), 20_000)
        assertEquals(20_000L, cs.para); assertEquals(20_000L, cs.charAt(0, 0)); assertEquals(20_165L, cs.charAt(0, 3))
        // 新段多行：连续编号
        cs.update(listOf("甲乙", "丙"), 30_000)
        assertEquals(30_110L, cs.charAt(1, 0))
        // 截断时「…」按行最后一个字（下标超出按最后一个字）
        assertEquals(30_055L, cs.charAt(0, Int.MAX_VALUE))
        // 清空
        cs.update(emptyList(), 31_000); assertTrue(cs.isEmpty); assertEquals(-1, cs.newest(31_000))
    }

    @Test fun captionScrollAndRowLevels() {
        // 上滚：最新一行开始起 300 ms，偏移 round(36×(1 − out(k)))；第 0 行不滚
        assertEquals(1f, OsLayout.capScrollE(0, 1000, 1000), 0f)
        assertEquals(36f, OsLayout.capScrollOff(OsLayout.capScrollE(1, 1000, 1000)), 0f)
        assertEquals(0f, OsLayout.capScrollOff(OsLayout.capScrollE(1, 1000, 1300)), 0f)
        assertTrue(OsLayout.capScrollOff(OsLayout.capScrollE(1, 1000, 1100)) < 36f * 2 / 3)   // 快起慢停
        // 槽亮度：槽 2 G85（只按出现曲线，null）/ 槽 1 G55 / 槽 0 G30 / 槽 −1 → 0
        assertNull(OsLayout.capRowCap(2, 0f))
        assertEquals(OsLayout.G85.toFloat(), OsLayout.capRowCap(1, 0f)!!, 0f)   // 刚滚：还是原槽（槽 2）的亮度
        assertEquals(OsLayout.G55.toFloat(), OsLayout.capRowCap(1, 1f)!!, 0f)
        assertEquals(OsLayout.G30.toFloat(), OsLayout.capRowCap(0, 1f)!!, 0f)
        assertEquals(OsLayout.G30.toFloat(), OsLayout.capRowCap(-1, 0f)!!, 0f)
        assertEquals(0f, OsLayout.capRowCap(-1, 1f)!!, 0f)
        // 单字出现曲线
        assertEquals(0f, OsLayout.appear(-1), 0f)
        assertEquals(OsLayout.G100.toFloat(), OsLayout.appear(240), 0.01f)
        assertEquals(OsLayout.G85.toFloat(), OsLayout.appear(640), 0f)
    }

    @Test fun captionFadeTimeline() {
        val cs = OsLayout.CaptionStream()
        cs.update(listOf("一二三四五"), 0)   // 5 字：last = 220，R = 860，hold = 3500
        val r = 860L
        assertEquals(r, cs.ready)
        // 一直没进过 VOICE：F = R + hold
        assertEquals(r + 3500, cs.fadeStart(1000, false, -1_000_000_000L))
        // 还在 VOICE：F = R + 15 s
        assertEquals(r + 15_000, cs.fadeStart(1000, true, -1_000_000_000L))
        // 这段开始后离开 VOICE（2000）：F = max(R, 2000) + hold
        assertEquals(2000L + 3500, cs.fadeStart(3000, false, 2000))
        // 离开 VOICE 在这段开始之前：按 R
        assertEquals(r + 3500, cs.fadeStart(3000, false, -5))
        // 渐隐 900 ms，之后不显示
        assertTrue(cs.showing(r + 3500 + 899, false, -1_000_000_000L))
        assertFalse(cs.showing(r + 3500 + 900, false, -1_000_000_000L))
        assertEquals(0.5f, OsLayout.captionFade(r + 3500 + 450, r + 3500), 0.001f)
    }

    // ------------------------------------------------------------------ 计时与自动熄灭（时间轴）

    @Test fun thinkClockTimeline() {
        val k = OsLayout.ThinkClock()
        k.onStatus(Hud.Status.LISTEN, 0); assertEquals(-1L, k.elapsed(100))
        k.onStatus(Hud.Status.THINK, 1000)
        assertNull(OsLayout.secsText(k.elapsed(4999)))
        assertEquals("4s", OsLayout.secsText(k.elapsed(5000)))
        // stall_hint_s 覆盖
        assertNull(OsLayout.secsText(k.elapsed(5000), 6)); assertEquals("6s", OsLayout.secsText(k.elapsed(7000), 6))
        // 快脑转慢脑、再卡住：不重置
        k.onStatus(Hud.Status.DEEP, 6000); assertEquals(6000L, k.elapsed(7000))
        k.onStatus(Hud.Status.STALL, 8000); assertEquals("11s", OsLayout.secsText(k.elapsed(12_500)))
        k.onStatus(Hud.Status.THINK, 9000); assertEquals(8000L, k.elapsed(9000))
        // 出声了：清零；再进 THINK 重新算
        k.onStatus(Hud.Status.VOICE, 13_000); assertEquals(-1L, k.elapsed(13_500)); assertNull(OsLayout.secsText(k.elapsed(13_500)))
        k.onStatus(Hud.Status.THINK, 20_000); assertEquals(500L, k.elapsed(20_500))
        // > 99 秒写 99+
        assertEquals("99s", OsLayout.secsText(99_999)); assertEquals("99+", OsLayout.secsText(100_000))
        // 下一次变化：对齐整秒；> 99 秒后不再变；不在干活 = null
        assertEquals(1000L, OsLayout.secsNextMs(4000)); assertEquals(300L, OsLayout.secsNextMs(5700))
        assertNull(OsLayout.secsNextMs(100_500)); assertNull(OsLayout.secsNextMs(-1))
    }

    @Test fun eyeAutoOffAndSenseFade() {
        assertTrue(OsLayout.eyeLit(true, 1000, 1000))
        assertTrue(OsLayout.eyeLit(true, 1000, 8999))
        assertFalse(OsLayout.eyeLit(true, 1000, 9000))   // 8 秒没更新自动熄灭
        assertFalse(OsLayout.eyeLit(false, 1000, 1500))
        // 亮起 150 ms、熄灭 250 ms
        assertEquals(0f, OsLayout.senseAlpha(true, 0, 0), 0f)
        assertEquals(0.5f, OsLayout.senseAlpha(true, 0, 75), 0.001f)
        assertEquals(1f, OsLayout.senseAlpha(true, 0, 150), 0f)
        assertEquals(0.5f, OsLayout.senseAlpha(false, 0, 125), 0.001f)
        assertEquals(0f, OsLayout.senseAlpha(false, 0, 250), 0f)
    }

    // ------------------------------------------------------------------ 顶行：日期时间、电量

    @Test fun clockDateBattery() {
        val tz = java.util.TimeZone.getTimeZone("Asia/Shanghai")
        // 2026-01-07 23:05:30 +08:00（周三）
        val t = java.util.GregorianCalendar(tz).apply { clear(); set(2026, 0, 7, 23, 5, 30) }.timeInMillis
        assertEquals(Pair("23:05", "1/7 周三"), OsLayout.clockDate(t, tz))
        assertEquals(30_005L, OsLayout.msToNextMinute(t))
        assertEquals("08:00", OsLayout.clockText(8, 0))
        assertEquals("1/4 周日", OsLayout.dateText(1, 4, 1))
        // 电量：≥ 20 G45；< 20 G85；≤ 10 每 500 ms 在 G100 / G30 间换，静默态停在 G85
        assertEquals(OsLayout.G45, OsLayout.batGreen(20, 0, false))
        assertEquals(OsLayout.G85, OsLayout.batGreen(19, 0, false))
        assertEquals(OsLayout.G100, OsLayout.batGreen(10, 0, false)); assertEquals(OsLayout.G30, OsLayout.batGreen(10, 500, false))
        assertEquals(OsLayout.G85, OsLayout.batGreen(10, 500, true))
        assertEquals("19%", OsLayout.batText(19))
        assertEquals(0f, OsLayout.batFillW(0), 0f); assertEquals(9f, OsLayout.batFillW(76), 0f); assertEquals(12f, OsLayout.batFillW(100), 0f)
    }
}
