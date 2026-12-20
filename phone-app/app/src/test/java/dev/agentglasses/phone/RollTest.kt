package dev.agentglasses.phone

import dev.agentglasses.proto.Roll
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * 跟读滚动提词（roll）纯逻辑：解析、窗口截取、暗字区间、字号、就地改法、seq 乱序保护。
 * 眼镜端 GlassEar 0.4.0 和手机端 GlassPhone 0.6.0 用的是同一份 glass-app/proto/java/.../Roll.kt。
 * 跑法：cd phone-app && ./gradlew :app:testDebugUnitTest
 */
class RollTest {

    private fun frame(json: String) = Roll.parse(JSONObject(json))

    @Test fun parseContractExample() {
        val f = frame("""{"seq":17,"lines":["行0","行1","行2","行3","行4"],"cur":1,"done":6,"max_lines":4,"size_sp":24,"dim_color":"#2E7D32","color":"#00FF00"}""")
        assertEquals(17L, f.seq)
        assertEquals(5, f.lines.size)
        assertEquals(1, f.cur); assertEquals(6, f.done); assertEquals(4, f.maxLines)
        assertEquals(24f, f.sizeSp!!, 0f)
        assertEquals("#2E7D32", f.dimColor); assertEquals("#00FF00", f.color)
        assertFalse(f.isClear)
        assertTrue(f.note.isEmpty())
    }

    @Test fun parseDefaultsAndClear() {
        assertTrue(Roll.parse(null).isClear)
        assertTrue(Roll.parse(JSONObject.NULL).isClear)
        assertTrue(frame("""{"seq":3,"lines":[]}""").isClear)
        val f = frame("""{"lines":["a"]}""")
        assertEquals(-1L, f.seq); assertEquals(-1, f.done); assertEquals(Roll.DEFAULT_MAX_LINES, f.maxLines)
        assertEquals(null, f.sizeSp); assertEquals(null, f.dimColor)
        assertEquals(22f, frame("""{"lines":["a"],"size_sp":"22sp"}""").sizeSp!!, 0f)
    }

    @Test fun parseNote() {
        val f = frame("""{"seq":1,"lines":[],"note":["对方像是在问回撤","先讲期限再讲亏损"," ","第三行丢掉"],"note_color":"#006000","note_size_sp":18}""")
        assertFalse("只有 note 也不是清屏", f.isClear)
        assertEquals(listOf("对方像是在问回撤", "先讲期限再讲亏损"), f.note)
        assertEquals("#006000", f.noteColor); assertEquals(18f, f.noteSizeSp!!, 0f)
        assertEquals(listOf("一行", "二行"), frame("""{"lines":["x"],"note":"一行\n二行"}""").note)
        assertTrue(frame("""{"lines":[],"note":[]}""").isClear)
        assertTrue(Roll.window(f).lines.isEmpty())
    }

    @Test fun windowFromCur() {
        val f = frame("""{"lines":["零一二三","四五六","七八九","十","十一","十二"],"cur":1,"done":2,"max_lines":4}""")
        val v = Roll.window(f)
        assertEquals(listOf("四五六", "七八九", "十", "十一"), v.lines)
        assertEquals(2, v.dimEnd)
        assertEquals("四五六\n七八九\n十\n十一", v.text)
        // 末尾不够 max_lines
        assertEquals(listOf("十一", "十二"), Roll.window(frame("""{"lines":["a","b","c","d","十一","十二"],"cur":4,"done":-1}""")).lines)
    }

    @Test fun dimRange() {
        val lines = """["先看钱多久不用","然后再定能扛亏"]"""
        assertEquals(0, Roll.window(frame("""{"lines":$lines,"cur":0,"done":-1}""")).dimEnd)   // 还没开口：全亮
        assertEquals(0, Roll.window(frame("""{"lines":$lines,"cur":0,"done":0}""")).dimEnd)
        assertEquals(3, Roll.window(frame("""{"lines":$lines,"cur":0,"done":3}""")).dimEnd)
        assertEquals(7, Roll.window(frame("""{"lines":$lines,"cur":0,"done":99}""")).dimEnd)    // 超长 = 整行暗
        // cur 越界：停在最后一行、整行暗
        val over = Roll.window(frame("""{"lines":$lines,"cur":5,"done":0}"""))
        assertEquals(listOf("然后再定能扛亏"), over.lines); assertEquals(7, over.dimEnd)
        // 按码点数：emoji（2 个 UTF-16）不会被劈开
        assertEquals(3, Roll.dimChars("😀ab", 2))
        assertEquals(0, Roll.dimChars("abc", -1))
    }

    @Test fun fitPx() {
        // 镜片 480 宽 - 左右边距 32 = 448；20 个中文字在 100px 下量出约 2000 宽
        val w20 = 2000f
        assertEquals(21, Roll.fitPx(24f, w20, 100f, 448, 0, 4))          // 大脑给 24，但 20 字放不下 → 压到 21（448×0.98/20）
        assertEquals(18, Roll.fitPx(18f, w20, 100f, 448, 0, 4))          // 给的够小就用给的
        assertEquals(30, Roll.fitPx(null, 1000f, 100f, 448, 0, 4))       // 没给：最多 30
        assertEquals(21, Roll.fitPx(null, w20, 100f, 448, 0, 4))
        assertEquals(20, Roll.fitPx(null, 1000f, 100f, 448, 240, 8))     // 8 行高度放不下：240/(8×1.45)=20.7
        assertEquals(10, Roll.fitPx(null, 100000f, 100f, 448, 0, 4))     // 最小 10
        assertEquals(30, Roll.fitPx(null, 0f, 100f, 0, 0, 4))            // 还没量到宽度
        // note：默认 lines 字号 × 0.75；放不下宽度往下压；最小 12
        assertEquals(15, Roll.notePx(null, 21, 1000f, 100f, 448))
        assertEquals(18, Roll.notePx(18f, 21, 1000f, 100f, 448))
        assertEquals(14, Roll.notePx(null, 21, 3000f, 100f, 448))
        assertEquals(12, Roll.notePx(null, 21, 10000f, 100f, 448))
    }

    @Test fun planKinds() {
        val a = listOf("L0", "L1", "L2")
        assertEquals(Roll.Kind.SAME, Roll.plan(a, a).kind)
        // 追加
        val ap = Roll.plan(listOf("L0", "L1"), a)
        assertEquals(Roll.Kind.APPEND, ap.kind); assertEquals("\nL2", ap.appendText)
        // 滚走一行（cur 前进）+ 追加
        val sh = Roll.plan(listOf("L0", "L1", "L2", "L3"), listOf("L1", "L2", "L3", "L4"))
        assertEquals(Roll.Kind.SHIFT, sh.kind); assertEquals(1, sh.dropLines); assertEquals(3, sh.dropChars); assertEquals("\nL4", sh.appendText)
        // 滚走一行、没有新行（到尾巴了）
        val sh2 = Roll.plan(listOf("L2", "L3"), listOf("L3"))
        assertEquals(Roll.Kind.SHIFT, sh2.kind); assertEquals("", sh2.appendText)
        // 开口前刷新了第一行 → 整段换
        assertEquals(Roll.Kind.REPLACE, Roll.plan(listOf("先看钱", "L1"), listOf("先看钱多久不用", "L1")).kind)
        assertEquals(Roll.Kind.REPLACE, Roll.plan(emptyList(), a).kind)
        assertEquals(Roll.Kind.REPLACE, Roll.plan(a, emptyList()).kind)
    }

    /** 模拟一整轮：每帧按 plan 就地改出来的文字必须和整段重写的一样（界面上对 Editable 做的就是这几步）。 */
    @Test fun planReplayMatchesFullRedraw() {
        val all = listOf("可以先看钱多久不用", "然后再定能扛多少亏", "短期要用的钱", "别放进波动大的东西", "长期不用的", "才谈仓位")
        val frames = ArrayList<String>()
        var seq = 0
        // 大脑逐行追加（开口前），然后主人一边说 cur / done 往前走
        for (n in 1..all.size) frames += """{"seq":${seq++},"lines":${org.json.JSONArray(all.take(n))},"cur":0,"done":-1}"""
        for (cur in all.indices) for (d in listOf(0, 3, 6, 9)) frames += """{"seq":${seq++},"lines":${org.json.JSONArray(all)},"cur":$cur,"done":$d}"""
        var shown: List<String>? = null
        var text = ""
        val kinds = HashMap<Roll.Kind, Int>()
        for (fj in frames) {
            val v = Roll.window(frame(fj))
            val p = if (shown == null) Roll.Plan(Roll.Kind.REPLACE, 0, 0, "") else Roll.plan(shown, v.lines)
            text = Roll.applyPlan(text, p, v.text)
            assertEquals(v.text, text)
            assertTrue(v.dimEnd <= text.length)
            kinds[p.kind] = (kinds[p.kind] ?: 0) + 1
            shown = v.lines
        }
        // 全程只有第一帧整段重写；其余都是追加 / 滚行 / 只改明暗
        assertEquals(1, kinds[Roll.Kind.REPLACE])
        assertTrue((kinds[Roll.Kind.SAME] ?: 0) > 10)
        assertTrue((kinds[Roll.Kind.SHIFT] ?: 0) >= 4)
    }

    @Test fun seqGuard() {
        assertTrue(Roll.accept(5, -1, 0))        // 第一帧
        assertTrue(Roll.accept(6, 5, 10))
        assertTrue(Roll.accept(5, 5, 10))        // 同号重发照收
        assertFalse(Roll.accept(4, 5, 10))       // 乱序：丢
        assertTrue(Roll.accept(1, 500, 6000))    // 5 秒没 roll（大脑重启 seq 从头数）：收
        assertTrue(Roll.accept(-1, 5, 10))       // 没给 seq：收
    }
}
