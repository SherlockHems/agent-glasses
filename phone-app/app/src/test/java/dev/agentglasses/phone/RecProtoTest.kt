package dev.agentglasses.phone

import dev.agentglasses.proto.RecProto
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class RecProtoTest {
    @Test fun wavHeaderFields() {
        val h = RecProto.wavHeader(16000, 1, 32000)
        assertEquals(44, h.size)
        assertEquals("RIFF", String(h, 0, 4)); assertEquals("WAVE", String(h, 8, 4)); assertEquals("data", String(h, 36, 4))
        fun i32(o: Int) = (h[o].toLong() and 0xFF) or ((h[o + 1].toLong() and 0xFF) shl 8) or ((h[o + 2].toLong() and 0xFF) shl 16) or ((h[o + 3].toLong() and 0xFF) shl 24)
        assertEquals(36L + 32000, i32(4)); assertEquals(16000L, i32(24)); assertEquals(32000L, i32(28)); assertEquals(32000L, i32(40))
    }

    @Test fun monoAverages() {
        val st = RecProto.toBytes(shortArrayOf(100, 300, -100, -300))
        assertArrayEquals(shortArrayOf(200, -200), RecProto.toMono(st, 0, st.size, 2))
    }

    @Test fun resampleLengthAndContinuity() {
        val r = RecProto.Resampler(24000)
        var total = 0
        repeat(10) { total += r.process(ShortArray(1600) { 1000 }, 16000).size }   // 1 秒 16k → 约 24000
        assertTrue("total=$total", total in 23990..24010)
        val same = ShortArray(5) { it.toShort() }
        assertArrayEquals(same, r.process(same, 24000))
    }

    @Test fun micGapPadded() {
        val p = RecProto.MicPlacer(16000)
        assertEquals(0L, p.place(100_000_000L, 1600))         // 0~100ms
        assertEquals(0L, p.place(200_000_000L, 1600))
        // 断了 1 秒：下一块尾在 1.3 秒 → 块头 1.2 秒 → 补 1.0 秒
        assertEquals(16000L, p.place(1_300_000_000L, 1600))
        assertEquals(1, p.gaps.size)
        assertEquals(3200L, p.gaps[0][0]); assertEquals(19200L, p.gaps[0][1])
        assertEquals(20800L, p.written)
        // 抖动早到 20ms：不补
        assertEquals(0L, p.place(1_380_000_000L, 1600))
        assertEquals(22400L - 22400 + 22400L, p.written)
        assertEquals(16000L * 2 - 22400, p.padTo(2_000_000_000L))
    }

    @Test fun playRunsContiguous() {
        val p = RecProto.PlayPlacer(24000, 60_000_000L)
        // 第一段在 1 秒写入：落在 1.06 秒
        assertEquals(25440L, p.place(1_000_000_000L, 4800))
        // 同一段后续块写入时刻抖动、比实际出声早：接着写
        assertEquals(0L, p.place(1_010_000_000L, 4800))
        assertEquals(0L, p.place(1_020_000_000L, 4800))
        assertEquals(25440L + 3 * 4800, p.written)
        // 隔 5 秒的新一段：重新落位
        assertEquals((6_060_000_000L * 24000 / 1_000_000_000L) - (25440L + 3 * 4800), p.place(6_000_000_000L, 4800))
        assertEquals(2, p.runs)
    }

    @Test fun ranges() {
        assertArrayEquals(longArrayOf(100, 999), RecProto.parseRange("bytes=100-", 1000))
        assertArrayEquals(longArrayOf(0, 9), RecProto.parseRange("bytes=0-9", 1000))
        assertArrayEquals(longArrayOf(900, 999), RecProto.parseRange("bytes=-100", 1000))
        assertNull(RecProto.parseRange("bytes=1000-", 1000))
        assertNull(RecProto.parseRange("items=1-2", 1000))
        assertNull(RecProto.parseRange(null, 1000))
    }
}
