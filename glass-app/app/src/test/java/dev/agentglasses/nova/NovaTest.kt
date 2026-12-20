package dev.agentglasses.nova

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/** 页面状态机：进场、更新、换页、退场。不碰安卓，时间自己给。跑法：cd glass-app && ./gradlew :app:testDebugUnitTest */
class NovaTest {
    private val pen = FakePen()
    private fun Nova.frame(now: Long): FakePen { pen.reset(); render(pen, now); return pen }
    private fun j(s: String) = JSONObject(s)
    /** 距离显示成几米：滚动数字从个位往高位画，记下来是倒的。 */
    private fun FakePen.meters(n: Int) = seen.contains(n.toString().reversed() + "米")

    @Test fun idleDrawsNothing() {
        val n = Nova()
        assertFalse(n.busy); assertFalse(n.step(0)); assertEquals(0, n.frame(0).ops)
        n.apply("没有这一页", null, 0); assertFalse(n.busy); assertNull(n.page)
        n.apply(null, null, 0); assertFalse(n.busy)
    }

    @Test fun enterSettleExit() {
        val n = Nova(); n.apply("nav", null, 1000)
        assertEquals("nav", n.page)
        assertTrue("第 0.2 秒已经有亮点和骨架", n.frame(1200).ops > 3); assertFalse(pen.seen.contains("米"))
        n.frame(4000); assertTrue(pen.seen.toString(), pen.meters(280) && pen.seen.contains("左转梧桐路"))
        n.apply(null, null, 5000)
        assertNull(n.page); assertTrue("退场还要画 1 秒", n.busy); val early = n.frame(5100).segs; assertTrue(n.frame(5700).segs < early)
        assertTrue(n.step(5999)); assertFalse("走完就停", n.step(6000)); assertEquals(0, n.frame(6001).ops)
    }

    @Test fun updateSlidesNumbers() {
        val n = Nova(); n.apply("nav", j("""{"dist":200,"turn":"right"}"""), 0)
        n.frame(3000); assertTrue(pen.seen.toString(), pen.meters(200) && pen.seen.contains("右转"))
        n.apply("nav", j("""{"dist":100,"turn":"right"}"""), 3000)
        assertTrue("没从头进场", n.frame(3010).segs > 100)
        n.frame(3200); assertFalse(pen.seen.toString(), pen.meters(200))            // 半路：在滑
        assertFalse(pen.meters(100))
        n.frame(3700); assertTrue("0.7 秒滑到", pen.meters(100))
        n.apply("nav", j("""{"turn":"right"}"""), 4000); n.frame(4100); assertTrue("字段没了回默认值", pen.meters(280))
    }

    @Test fun timePointsJump() {
        val n = Nova(); n.apply("snap", j("""{"snap":99,"lock":99,"shot":99,"found":99}"""), 0)
        n.frame(8000); assertTrue(pen.seen.toString(), pen.seen.contains("等一个响指")); assertFalse(pen.seen.contains("番茄"))
        n.apply("snap", j("""{"snap":8,"lock":8.6,"shot":9.2,"found":10}"""), 8000)
        n.frame(8450); assertTrue("时间点不滑动，立刻生效", pen.seen.contains("响指"))
        n.frame(11000); assertTrue(pen.seen.toString(), pen.seen.contains("番茄"))
    }

    @Test fun swapWaitsAndMorphs() {
        val n = Nova(); n.apply("recipe", null, 0); n.frame(3000)
        n.apply("nav", null, 4000); assertEquals("nav", n.page)
        n.frame(4200); assertTrue("旧页还在收", pen.seen.contains("葱")); assertFalse(pen.seen.contains("梧桐路"))
        n.frame(5350 + 1500); assertTrue(pen.seen.contains("梧桐路")); assertFalse(pen.seen.contains("葱"))
        n.apply("nav", null, 7000); assertEquals("同名不重开", "nav", n.page); n.frame(7001); assertTrue(pen.seen.contains("梧桐路"))
    }

    @Test fun reopenAfterExitStartsFresh() {
        val n = Nova(); n.apply("nav", j("""{"dist":50}"""), 0); n.frame(3000); n.apply(null, null, 3000); n.step(9000)
        n.apply("nav", null, 9000); n.frame(12000); assertTrue("上一次的数据不带过来", pen.meters(280))
    }

    @Test fun badDataFallsBack() {
        val n = Nova()
        n.apply("recipe", j("""{"steps":"不是数组","pan":[1,2],"timer":"abc","counter":null,"cur":99,"knife":[[200,287],[276,292]]}"""), 0)
        assertEquals(0, n.frame(4000).bad); assertTrue(pen.seen.contains("打蛋"))
        n.apply("caption", j("""{"talk":[{"t0":0,"en":"hi there","zh":"你好","link":[[0,9,0,1],[0,0,0,1]]},{"bad":1}]}"""), 5000)
        assertEquals("有一句写坏了就整个用默认的", 0, n.frame(9000).bad); assertTrue(pen.seen.toString(), pen.seen.contains("ship"))
        n.apply("caption", j("""{"talk":[{"t0":0,"en":"hi there","zh":"你好","link":[[0,9,0,1],[0,0,0,1]]}]}"""), 9000)
        assertEquals(0, n.frame(13000).bad); assertTrue(pen.seen.toString(), pen.seen.contains("你好"))
        n.apply("lyrics", j("""{"spec":[0.5],"lines":[[0,"一"]],"hist":[[0.1,0.2]],"len":0}"""), 14000); n.frame(19000)
        n.apply("lyrics", j("""{"steps":[]}"""), 19000); assertEquals(0, n.frame(24000).bad)
    }

    /** 六页从进场、换页到退场逐帧跑：不出 NaN，save / restore 成对，指令数有上限，稳定后每帧不分配对象。 */
    @Test fun everyPageEveryFrame() {
        val n = Nova(); var now = 0L; pen.log = false
        val spec = (0 until 72).joinToString(",", "[", "]") { (it % 10 / 10f).toString() }
        val data = mapOf("lyrics" to """{"spec":$spec,"peak":$spec,"hist":[$spec,$spec,$spec,$spec,$spec]}""", "caption" to """{"hist":$spec}""")
        for (round in 0..2) for (name in Nova.PAGES.keys) {
            n.apply(name, data[name]?.let(::j), now)
            var max = 0; val before = allocated()
            for (i in 0 until 275) { now += 40; pen.reset(); n.render(pen, now); if (pen.ops > max) max = pen.ops; assertEquals(name, 0, pen.bad); assertEquals(name, 0, pen.depth) }
            val per = (allocated() - before) / 275
            assertTrue("$name 每帧指令最多 $max", max in 40..700)
            if (round == 2) { println("NOVA $name ops_max=$max alloc_per_frame=${per}B"); assertTrue("$name 每帧分配 $per 字节", per < 64) }
        }
        n.apply(null, null, now); assertNotEquals(0, n.frame(now + 500).ops); assertFalse(n.step(now + 1000))
    }

    // android.jar 里没有 java.lang.management，用反射
    private val bean = Class.forName("java.lang.management.ManagementFactory").getMethod("getThreadMXBean").invoke(null)
    private val meter = Class.forName("com.sun.management.ThreadMXBean").getMethod("getThreadAllocatedBytes", Long::class.javaPrimitiveType)
    private fun allocated() = meter.invoke(bean, Thread.currentThread().id) as Long
}
