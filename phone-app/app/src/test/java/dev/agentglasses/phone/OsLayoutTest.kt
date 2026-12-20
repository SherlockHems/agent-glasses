package dev.agentglasses.phone

import dev.agentglasses.proto.Hud
import dev.agentglasses.proto.HudLayout.Box
import dev.agentglasses.proto.OsLayout
import dev.agentglasses.proto.OsLayout.Prim
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * `os` 皮肤 v3（GlassEar 0.5.2）的纯逻辑：版式数值、各元素不相交（各字段缺省组合全排）、
 * status → orb 八种形态、开机时间轴、第二行 / 雷达 / see / tele。字幕流、计时、感知、时钟电量在 Hud052Test。
 * 眼镜端 GlassEar 和手机端用同一份 glass-app/proto/java/.../OsLayout.kt。跑法：cd phone-app && ./gradlew :app:testDebugUnitTest
 */
class OsLayoutTest {

    /** 假字宽：汉字 = 字号，ASCII = 0.6 字号（够用来测排布逻辑）。 */
    private fun meas(f: Float): (String) -> Float = { s ->
        var w = 0f
        var i = 0
        while (i < s.length) { val cp = s.codePointAt(i); w += if (cp < 128) f * 0.6f else f; i += Character.charCount(cp) }
        w
    }

    // ------------------------------------------------------------------ §7.6 roll 几何

    @Test fun geoMatchesDesignExamples() {
        val g4 = OsLayout.geo(null, 4, false)
        assertEquals(20f, g4.f, 0f); assertEquals(29f, g4.p, 0f); assertEquals(132f, g4.a0, 0f); assertEquals(248f, g4.bottom, 0f)
        assertEquals(84f, g4.noteTop, 0f); assertEquals(256f, g4.d0, 0f)
        val g6 = OsLayout.geo(24f, 6, false)
        assertEquals(28f, g6.p, 0f); assertEquals(106f, g6.a0, 0f); assertEquals(274f, g6.bottom, 0f)
        val g8 = OsLayout.geo(null, 8, false)
        assertEquals(17f, g8.f, 0f); assertEquals(21f, g8.p, 0f); assertEquals(106f, g8.a0, 0f); assertEquals(274f, g8.bottom, 0f)
        assertEquals(161f, OsLayout.geo(null, 2, false).a0, 0f)
        // 字幕可见：note 顶 70，deep 顶 252
        val gc = OsLayout.geo(null, 4, true)
        assertEquals(70f, gc.noteTop, 0f); assertEquals(252f, gc.d0, 0f)
        // deep 截掉规则：D0 + 24(k+1) ≤ 334
        assertEquals(252f, OsLayout.deepRowTop(252f, 0)!!, 0f); assertEquals(276f, OsLayout.deepRowTop(252f, 1)!!, 0f)
        assertEquals(282f, OsLayout.deepRowTop(282f, 0)!!, 0f); assertEquals(306f, OsLayout.deepRowTop(282f, 1)!!, 0f)
        assertNull(OsLayout.deepRowTop(290f, 1))
        // note 字号缺省 14，钳 12..16
        assertEquals(14f, OsLayout.noteF(null), 0f); assertEquals(12f, OsLayout.noteF(9f), 0f); assertEquals(16f, OsLayout.noteF(30f), 0f)
        // 滚动过渡：round(p×(1 − out(k/3)))
        assertEquals(29f, OsLayout.transOffset(29f, 0), 0f)
        assertEquals(Math.round(29f * (1f - OsLayout.out(1f / 3f))).toFloat(), OsLayout.transOffset(29f, 100), 0f)
        assertEquals(0f, OsLayout.transOffset(29f, 300), 0f)
        assertEquals(18f, OsLayout.cursorH(20f), 0f)
    }

    @Test fun orbAnchor() {
        val g4 = OsLayout.geo(null, 4, false)
        // 有 roll / 老写法且字幕没在显示 → cur 行 (A0, p)，中心 132 + round(14.5) = 147
        assertEquals(147f, OsLayout.anchorCy(OsLayout.anchor(true, false, false, g4)), 0f)
        assertEquals(147f, OsLayout.anchorCy(OsLayout.anchor(false, true, false, g4)), 0f)
        // 否则 → 正在说的那一行 (190, 36)，中心 208
        assertEquals(208f, OsLayout.anchorCy(OsLayout.anchor(false, false, false, g4)), 0f)
        assertEquals(208f, OsLayout.anchorCy(OsLayout.anchor(true, false, true, OsLayout.geo(null, 4, true))), 0f)
        // 移动 400 ms io
        assertEquals(100f, OsLayout.orbY(100f, 200f, 0), 0f)
        assertEquals(150f, OsLayout.orbY(100f, 200f, 200), 0.01f)
        assertEquals(200f, OsLayout.orbY(100f, 200f, 400), 0f)
    }

    // ------------------------------------------------------------------ 不相交（各字段缺省组合全排）

    @Test fun elementsNeverOverlapAllCombos() {
        var combos = 0
        val b = listOf(false, true)
        val screen = Box(0f, 0f, OsLayout.W, OsLayout.H)
        for (top in b) for (radar in b) for (tags in b) for (gauge in b) for (roll in b) for (note in b)
            for (n in listOf(0, 1, 2, 4, 6, 8)) for (size in listOf<Float?>(null, 16f)) for (caption in b) for (deep in 0..2)
                for (secs in b) for (stall in 0..2) for (eye in b) for (ear in b) for (see in b) for (tele in b) {
                    if (n > 0 && !roll) continue
                    val m = OsLayout.boxes(top, top, top, radar, tags, gauge, roll, note, n, size, caption, deep, secs, stall, eye, ear, see, tele)
                    val ks = m.keys.toList()
                    for (i in ks.indices) for (j in i + 1 until ks.size) {
                        val x = m.getValue(ks[i]); val y = m.getValue(ks[j])
                        assertFalse("${ks[i]} $x 和 ${ks[j]} $y 相交（roll=$roll note=$note n=$n size=$size caption=$caption deep=$deep stall=$stall）",
                            x.intersects(y))
                    }
                    for ((k, bx) in m) assertTrue("$k $bx 出屏", screen.contains(bx))
                    combos++
                }
        assertTrue(combos > 100_000)
        // 字幕只在没有答案线时出现；字幕可见时 deep 两行落在 252..300（不进字幕区 118..244）
        assertFalse("cap2" in OsLayout.boxes(true, true, true, false, false, false, true, false, 4, null, true, 0, false, 0, false, false, false, false))
        val cap = OsLayout.boxes(true, true, true, false, false, false, true, false, 0, null, true, 2, false, 1, false, false, false, false)
        assertEquals(252f, cap.getValue("deep0").t, 0f); assertEquals(300f, cap.getValue("deep1").b, 0f)
        assertEquals(244f, cap.getValue("stall").b, 0f)
        // 各区范围：左上 ≤ 272、雷达 278..354、右上从 308 起（最宽）、耳朵 12..28 / 眼睛 34..50、see 58..298、tele 306..466
        val all = OsLayout.boxes(true, true, true, true, true, true, false, false, 0, null, true, 0, true, 0, true, true, true, true)
        assertEquals(272f, all.getValue("status").r, 0f)
        assertEquals(Box(278f, 8f, 354f, 26f), all.getValue("radar"))
        assertTrue(all.getValue("clock").l >= 300f)
        assertEquals(Box(12f, 354f, 28f, 370f), all.getValue("ear")); assertEquals(Box(34f, 354f, 50f, 370f), all.getValue("eye"))
        assertEquals(298f, all.getValue("see").r, 0f); assertEquals(306f, all.getValue("tele").l, 0f)
        assertEquals(Box(28f, 219f, 52f, 230f), all.getValue("secs"))
    }

    // ------------------------------------------------------------------ §7.3 orb 八种形态

    @Test fun orbStaysInSlotForEveryStatusAndFrame() {
        for (s in Hud.Status.values()) for (y in listOf(147f, 208f)) for (t in 0L until 2800L step 50) for (still in listOf(false, true)) {
            for (p in OsLayout.orb(s, OsLayout.ORB_X, y, t, still)) {
                val bx = OsLayout.primBox(p)
                assertTrue("$s t=$t $bx 出槽", Box(30f, y - 10f, 50f, y + 10f).contains(bx))
            }
        }
    }

    @Test fun statusToOrbShape() {
        val cx = 40f; val cy = 208f
        // IDLE：G30 小点，不重画
        assertEquals(listOf(Prim.Circle(cx, cy, 2f, true, 0f, OsLayout.G30)), OsLayout.orb(Hud.Status.IDLE, cx, cy, 0, false))
        assertEquals(0L, OsLayout.orbIntervalMs(Hud.Status.IDLE))
        // LISTEN：呼吸圈 + 中心点（t=600 → sin = 1：r=6、G70）
        val l0 = OsLayout.orb(Hud.Status.LISTEN, cx, cy, 600, false)
        assertEquals(6f, (l0[0] as Prim.Circle).r, 0.001f); assertEquals(OsLayout.G70, l0[0].g)
        assertEquals(5f, (OsLayout.orb(Hud.Status.LISTEN, cx, cy, 600, true)[0] as Prim.Circle).r, 0f)
        assertEquals(OsLayout.orb(Hud.Status.LISTEN, cx, cy, 0, false), OsLayout.orb(Hud.statusOf("live"), cx, cy, 0, false))
        assertEquals(200L, OsLayout.orbIntervalMs(Hud.Status.LISTEN))
        // THINK（快脑）：底圈 r=6 + 一段 100° 弧，0.9 s 一圈
        val th = OsLayout.orb(Hud.Status.THINK, cx, cy, 225, false)
        assertEquals(2, th.size)
        assertEquals(0f, (th[1] as Prim.Arc).start, 0.01f)   // −90 + 360×225/900
        assertEquals(100f, (th[1] as Prim.Arc).sweep, 0f); assertEquals(6f, (th[1] as Prim.Arc).r, 0f)
        assertEquals(-90f, (OsLayout.orb(Hud.Status.THINK, cx, cy, 225, true)[1] as Prim.Arc).start, 0f)
        // DEEP（慢脑）：底圈 r=7 + 两段 60° 弧（对称）+ 中心点，2.8 s 一圈
        val dp = OsLayout.orb(Hud.Status.DEEP, cx, cy, 700, false)
        val arcs = dp.filterIsInstance<Prim.Arc>()
        assertEquals(2, arcs.size); assertEquals(0f, arcs[0].start, 0.01f); assertEquals(180f, arcs[1].start, 0.01f)
        assertEquals(60f, arcs[0].sweep, 0f); assertEquals(7f, arcs[0].r, 0f)
        assertTrue(dp.any { it is Prim.Circle && it.fill && it.r == 1.6f })
        assertFalse(th.any { it is Prim.Circle && it.fill })
        assertEquals(100L, OsLayout.orbIntervalMs(Hud.Status.DEEP))
        // VOICE：核 + 涟漪；静止 = 核 + r=7 G30
        val vo = OsLayout.orb(Hud.Status.VOICE, cx, cy, 500, false)
        assertEquals(3f, (vo[0] as Prim.Circle).r, 0f)
        assertEquals(Prim.Circle(cx, cy, 7f, false, 1f, OsLayout.G30), OsLayout.orb(Hud.Status.VOICE, cx, cy, 500, true)[1])
        // TEXT：三点依次亮
        assertEquals(listOf(OsLayout.G30, OsLayout.G85, OsLayout.G30), OsLayout.orb(Hud.Status.TEXT, cx, cy, 300, false).map { it.g })
        assertEquals(listOf(OsLayout.G45, OsLayout.G70, OsLayout.G45), OsLayout.orb(Hud.Status.TEXT, cx, cy, 300, true).map { it.g })
        // PAUSE：两根竖条，不重画
        assertEquals(2, OsLayout.orb(Hud.Status.PAUSE, cx, cy, 0, false).count { it is Prim.Rect })
        assertEquals(0L, OsLayout.orbIntervalMs(Hud.Status.PAUSE))
        // STALL：三段 80° 弧（−70 / 50 / 170）+ 感叹号；静止 G70；动画 G45..G85
        val stl = OsLayout.orb(Hud.Status.STALL, cx, cy, 0, false)
        assertEquals(listOf(-70f, 50f, 170f), stl.filterIsInstance<Prim.Arc>().map { it.start })
        assertTrue(stl.any { it is Prim.Line }); assertTrue(stl.any { it is Prim.Circle && it.fill })
        assertTrue(OsLayout.orb(Hud.Status.STALL, cx, cy, 0, true).all { it.g == OsLayout.G70 })
        assertEquals(Math.round((OsLayout.G45 + OsLayout.G85) / 2f), stl[0].g)
        assertEquals(OsLayout.G85, OsLayout.orb(Hud.Status.STALL, cx, cy, 300, false)[0].g)
        assertEquals(200L, OsLayout.orbIntervalMs(Hud.Status.STALL))
        // 交叉淡化
        assertEquals(Pair(1f, 0f), OsLayout.orbBlend(0)); assertEquals(Pair(0f, 1f), OsLayout.orbBlend(300))
        assertEquals(Pair(0f, 0f), OsLayout.orbBlend(-50))   // 开机中：切换时刻排在开机结束，先都不画
        // 秒数颜色
        assertEquals(OsLayout.G70, OsLayout.secsGreen(Hud.Status.STALL)); assertEquals(OsLayout.G45, OsLayout.secsGreen(Hud.Status.DEEP))
    }

    // ------------------------------------------------------------------ §7.10 开机

    @Test fun bootTimeline() {
        val a = 147f
        assertEquals(0f, OsLayout.boot(0, a).lineHalf, 0f)   // 0 ms：线刚开始展开
        assertEquals(60f, OsLayout.boot(350, a).lineHalf, 0.01f)
        assertEquals(0f, OsLayout.boot(650, a).lineHalf, 0.01f)
        assertEquals(6f, OsLayout.boot(650, a).circleR, 0.01f)
        assertEquals(0f, OsLayout.boot(550, a).nameA, 0f); assertEquals(1f, OsLayout.boot(850, a).nameA, 0.001f)
        // 850 起圆飞向 (40, 锚点 y) 并淡掉，顶行淡入
        val b1 = OsLayout.boot(850, a)
        assertEquals(240f, b1.cx, 0f); assertEquals(190f, b1.cy, 0f); assertEquals(1f, b1.circleA, 0f); assertEquals(0f, b1.topA, 0f)
        val b2 = OsLayout.boot(1050, a)
        assertEquals(140f, b2.cx, 0.01f); assertEquals(168.5f, b2.cy, 0.01f); assertEquals(0.5f, b2.circleA, 0.001f); assertEquals(0.5f, b2.topA, 0.001f)
        assertEquals(0f, OsLayout.boot(1150, a).nameA, 0f)
        assertEquals(0f, OsLayout.boot(1250, a).circleA, 0f); assertEquals(1f, OsLayout.boot(1250, a).topA, 0f)
        assertEquals(1250L, OsLayout.BOOT_MS)
    }

    // ------------------------------------------------------------------ 第二行 / 雷达 / see / tele

    @Test fun row2RadarSeeTele() {
        // 标签：x 从 14 起，间隔 14、小点在前一标签右端 + 7；L0 + Σ宽 + 14(n−1) > 右界就从后往前丢
        val t = OsLayout.tags(listOf("口是心非", "接住", "趁热约"), 466f, meas(10f))
        assertEquals(listOf(14f, 14f + 40 + 14, 14f + 40 + 14 + 20 + 14), t.items.map { it.x })
        assertEquals(listOf(14f + 40 + 7, 14f + 40 + 14 + 20 + 7), t.dots)
        assertEquals(listOf("口是心非", "接住"), OsLayout.tags(listOf("口是心非", "接住", "趁热约"), 100f, meas(10f)).items.map { it.text })
        assertTrue(OsLayout.tags(listOf("很长很长很长很长"), 50f, meas(10f)).items.isEmpty())
        assertEquals(OsLayout.G100, OsLayout.tagGreen(0)); assertEquals(OsLayout.G45, OsLayout.tagGreen(800))
        // 仪表细条：40 px，≥ 70 高亮
        assertEquals(15f, OsLayout.gaugeFillW(37f), 0f); assertEquals(0f, OsLayout.gaugeFillW(0.4f), 0f); assertEquals(40f, OsLayout.gaugeFillW(120f), 0f)
        assertFalse(OsLayout.gaugeHot(69)); assertTrue(OsLayout.gaugeHot(70))
        // 雷达：x = 316 + x×30，半径 1.2..2.8，说话 G85 / 近 G55 / 远 G45
        val near = OsLayout.radarDot(-1f, 0f, false)
        assertEquals(286f, near.x, 0f); assertEquals(2.8f, near.r, 0.0001f); assertEquals(OsLayout.G55, near.g)
        val far = OsLayout.radarDot(2f, 1f, false)
        assertEquals(346f, far.x, 0f); assertEquals(1.2f, far.r, 0.0001f); assertEquals(OsLayout.G45, far.g)
        assertEquals(OsLayout.G85, OsLayout.radarDot(0f, 0.9f, true).g)
        assertEquals(OsLayout.G30, OsLayout.radarRipple(2f, 123, true).g); assertEquals(5f, OsLayout.radarRipple(2f, 123, true).r, 0f)
        // see：0..400 升到 G45，6400..7200 降到 G20 常驻
        assertEquals(0f, OsLayout.seeGreen(0), 0f); assertEquals(OsLayout.G45.toFloat(), OsLayout.seeGreen(400), 0f)
        assertEquals(OsLayout.G45.toFloat(), OsLayout.seeGreen(6399), 0f); assertEquals(OsLayout.G20.toFloat(), OsLayout.seeGreen(60_000), 0f)
        // tele 一行
        assertEquals("A412 L388 T1532 FASTL", OsLayout.teleLine(listOf("model" to "fastllm", "tok" to "1532", "asr_ms" to "412", "llm_ms" to "388")))
        assertEquals("T15k", OsLayout.teleLine(listOf("tok" to "15321")))
        assertEquals("", OsLayout.teleLine(emptyList()))
        // 颜色：只有绿，alpha = 系数
        assertEquals(0xFF00FF00.toInt(), OsLayout.argb(255)); assertEquals(0x8000B400.toInt(), OsLayout.argb(180, 0.5f))
    }

    @Test fun fitSpacedScalesThenEllipsizes() {
        val m = meas(21f)
        val (s1, c1) = OsLayout.fitSpaced("你好", 100f, 1f, m)
        assertEquals(1f, s1, 0f); assertEquals(listOf("你", "好"), c1)
        assertEquals(43f, OsLayout.spacedWidth(listOf(21f, 21f), 1f), 0f)
        // 字幕 18 个汉字宽 = 18×21 + 17 = 395 ≤ 404：不压缩
        val s18 = "一二三四五六七八九十一二三四五六七八"
        val (s2, c2) = OsLayout.fitSpaced(s18, 404f, 1f, m)
        assertEquals(1f, s2, 0f); assertEquals(18, c2.size)
        // 36 字：截断加「…」，压缩后不超宽
        val (s3, c3) = OsLayout.fitSpaced(s18 + s18, 404f, 1f, m)
        assertEquals(0.85f, s3, 0f); assertEquals("…", c3.last())
        assertTrue(OsLayout.spacedWidth(c3.map(m), 1f) * 0.85f <= 404f)
        assertEquals(listOf("a", "😀", "b"), OsLayout.chars("a😀b"))
    }
}
