package dev.agentglasses.phone

import dev.agentglasses.proto.PlayTimeline
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * GlassEar 0.5.4 排队播放的时间线（glass-app/proto/java/.../PlayTimeline.kt）：一个 AudioTrack 上接连写几段，
 * 按播放头判断每段 start / done。
 */
class PlayTimelineTest {
    private fun ev(l: List<PlayTimeline.Event>) = l.map { it.toString() }

    @Test
    fun seamlessBackToBack() {
        // 同一句话切成的三段（16k 单声道帧数：0.86 s / 1.35 s / 1.08 s），收齐就写，播放头一路走
        val t = PlayTimeline()
        t.add("p95", 13_738)
        var written = 13_738L
        assertEquals(listOf("start:p95"), ev(t.poll(0, written)))
        t.add("p96", 21_544); written += 21_544
        t.add("p97", 17_338); written += 17_338
        assertEquals(emptyList<String>(), ev(t.poll(13_737, written)))
        // 播放头刚好走过第一段末尾：同一次 poll 里先 done 前一段、再 start 下一段（无缝）
        assertEquals(listOf("done:p95", "start:p96"), ev(t.poll(13_738, written)))
        assertEquals(listOf("done:p96", "start:p97"), ev(t.poll(40_000, written)))
        assertEquals(1, t.unfinished())
        assertEquals(listOf("done:p97"), ev(t.poll(written, written)))
        assertEquals(0, t.unfinished())
    }

    @Test
    fun noStartBeforeDataWritten() {
        // 第二段已经登记、但还一个字节没写进去（播放头已经到它起点 = 饿着）：不能报 start
        val t = PlayTimeline()
        t.add("a", 1000)
        assertEquals(listOf("start:a"), ev(t.poll(0, 1000)))
        assertEquals(listOf("done:a"), ev(t.poll(1000, 1000)))
        t.add("b", 500)
        assertEquals(emptyList<String>(), ev(t.poll(1000, 1000)))
        assertEquals(listOf("start:b"), ev(t.poll(1000, 1100)))
        assertEquals(listOf("done:b"), ev(t.poll(1500, 1500)))
    }

    @Test
    fun jumpOverSeveralSegments() {
        // 播放头一下跳过好几段（看得不勤）：按顺序全报，start 一定在 done 前、前一段 done 一定在后一段 start 前
        val t = PlayTimeline()
        for (i in 1..4) t.add("s$i", 100)
        assertEquals(listOf("start:s1", "done:s1", "start:s2", "done:s2", "start:s3"), ev(t.poll(250, 400)))
        assertEquals(listOf("done:s3", "start:s4", "done:s4"), ev(t.poll(400, 400)))
    }

    @Test
    fun remainAndDrain() {
        val t = PlayTimeline()
        t.add("a", 16_000)
        t.add("b", 32_000)
        assertEquals(48_000L, t.planned)
        assertEquals(48_000L, t.remainFrames(0))
        t.poll(0, 48_000)
        assertEquals(40_000L, t.remainFrames(8_000))     // 还要 2.5 秒（16k）
        assertEquals(0L, t.remainFrames(60_000))
        // 停播：没放完的两段都拿走（调用方逐段报 stopped），之后时间线是空的
        val left = t.drainUnfinished()
        assertEquals(listOf("a", "b"), left.map { it.pid })
        assertTrue(left[0].started)
        assertTrue(!left[1].started)
        assertEquals(0, t.unfinished())
    }

    @Test
    fun zeroLengthSegment() {
        val t = PlayTimeline()
        t.add("a", 100)
        t.add("empty", 0)
        t.add("c", 100)
        assertEquals(listOf("start:a", "done:a", "start:empty", "done:empty", "start:c"), ev(t.poll(100, 200)))
    }
}
