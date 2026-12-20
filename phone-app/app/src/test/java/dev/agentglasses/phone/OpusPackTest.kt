package dev.agentglasses.phone

import io.github.jaredmdobson.concentus.OpusDecoder
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.ByteArrayOutputStream
import java.io.File
import java.nio.ByteBuffer
import java.nio.ByteOrder
import kotlin.random.Random

/**
 * 0.5.2 省流量：Opus 压缩的编解码往返、分块编码块边界无缝（分好几次请求编 = 一次编完，逐字节相同）、位置接不上时重建、速度。
 * 跑法：cd phone-app && ./gradlew :app:testDebugUnitTest
 * 给 Mac 端转写实测导出包：./gradlew :app:testDebugUnitTest --tests '*OpusPackTest*' -PopusExport=<目录>
 *   （目录里放 inputs.txt：每行一个 16k 单声道 WAV 绝对路径；可选 kbps.txt：逗号分隔码率，默认 16,24,32）
 */
class OpusPackTest {

    private val rnd = Random(20261216)

    private fun speechLike(seconds: Double, seed: Int = 1): ByteArray {
        val r = Random(seed)
        val n = (OpusPack.RATE * seconds).toInt()
        val bb = ByteBuffer.allocate(n * 2).order(ByteOrder.LITTLE_ENDIAN)
        for (i in 0 until n) {
            val t = i.toDouble() / OpusPack.RATE
            val f0 = 140 + 30 * Math.sin(2 * Math.PI * 0.7 * t)
            val env = Math.max(0.0, Math.sin(2 * Math.PI * 3.0 * t)).let { it * it }
            var v = 0.0
            for (h in 1..6) v += Math.sin(2 * Math.PI * f0 * h * t) / h
            v = v * env * 6000 + r.nextDouble(-300.0, 300.0)
            bb.putShort(v.toInt().coerceIn(-32768, 32767).toShort())
        }
        return bb.array()
    }

    private fun readWav(f: File): ByteArray {
        val b = f.readBytes()
        // 找 data 块
        var i = 12
        while (i + 8 <= b.size) {
            val id = String(b, i, 4, Charsets.US_ASCII)
            val len = ByteBuffer.wrap(b, i + 4, 4).order(ByteOrder.LITTLE_ENDIAN).int
            if (id == "data") return b.copyOfRange(i + 8, minOf(b.size, i + 8 + len))
            i += 8 + len + (len and 1)
        }
        error("没有 data 块：$f")
    }

    private fun shorts(pcm: ByteArray): ShortArray {
        val s = ShortArray(pcm.size / 2)
        ByteBuffer.wrap(pcm).order(ByteOrder.LITTLE_ENDIAN).asShortBuffer().get(s)
        return s
    }

    /** 最佳对齐（解码有固定的编码延迟）下的相关系数。 */
    private fun bestCorr(a: ShortArray, b: ShortArray, maxLag: Int = 480): Pair<Double, Int> {
        var best = -1.0; var bestLag = 0
        val n = minOf(a.size, b.size) - maxLag
        for (lag in 0..maxLag) {
            var sab = 0.0; var saa = 0.0; var sbb = 0.0
            for (i in 0 until n) {
                val x = a[i].toDouble(); val y = b[i + lag].toDouble()
                sab += x * y; saa += x * x; sbb += y * y
            }
            val c = sab / Math.sqrt(saa * sbb + 1e-9)
            if (c > best) { best = c; bestLag = lag }
        }
        return Pair(best, bestLag)
    }

    private fun fixture(): ByteArray {
        val f = File("../../brain/tests/fixtures/_gen/dialog_b_ear.wav")
        return if (f.exists()) readWav(f) else speechLike(20.0)
    }

    @Test
    fun roundTripKeepsLengthAndWaveform() {
        val pcm = speechLike(6.0)
        val (body, frames) = OpusPack.oneShot(pcm, 24)
        assertEquals(pcm.size / OpusPack.FRAME_BYTES, frames)
        assertEquals(frames, OpusPack.unpack(body).size)
        val dec = OpusPack.decodeAll(body)
        assertEquals("每包解出 20ms，长度不丢样本", frames * OpusPack.FRAME_BYTES, dec.size)
        val (c, lag) = bestCorr(shorts(pcm), shorts(dec))
        println("合成语音 24kbps：相关 %.3f，编码延迟 %d 样本，压缩比 %.1f 倍".format(c, lag, pcm.size.toDouble() / body.size))
        assertTrue("波形相关太低：$c", c > 0.8)
        assertTrue("码率超预期：${body.size} 字节 / 6 秒", body.size < 6 * 24_000 / 8 * 1.3)
    }

    @Test
    fun chunkedStreamEqualsOneShot() {
        // 环形缓冲按 100ms 一包进数据，客户端每次拿任意长度（不按 20ms 对齐），接着上次的 X-Next-Pos 要
        val pcm = fixture().let { it.copyOf(minOf(it.size, 32000 * 20)) }
        val ring = AudioRing()
        val st = OpusStream("ear")
        val got = ByteArrayOutputStream()
        var pos = 0L
        var fed = 0
        var resets = 0
        while (fed < pcm.size || pos < ring.endPos() - OpusPack.FRAME_BYTES) {
            val add = minOf(pcm.size - fed, 3200 * rnd.nextInt(1, 15) + 2 * rnd.nextInt(0, 7))
            if (add > 0) { ring.add(pcm.copyOfRange(fed, fed + add)); fed += add }
            val r = ring.since(pos, rnd.nextInt(2, 40_000) * 2, 0, 2)
            val o = st.encode(r.start, r.data, ring.epoch, 24)
            if (o.reset) resets++
            assertEquals(0, ((o.next - o.start) % OpusPack.FRAME_BYTES).toInt())
            assertTrue(o.next <= r.next)
            got.write(o.body)
            pos = o.next
            if (add == 0 && o.frames == 0) break
        }
        assertEquals("只在第一次建编码器", 1, resets)
        val frames = (pos / OpusPack.FRAME_BYTES).toInt()
        val (oneShot, n) = OpusPack.oneShot(pcm.copyOf(frames * OpusPack.FRAME_BYTES), 24)
        assertEquals(frames, n)
        assertArrayEquals("分块编码必须和一次编完逐字节相同（块边界无缝）", oneShot, got.toByteArray())
    }

    @Test
    fun resetWhenPositionBreaks() {
        val ring = AudioRing()
        ring.add(speechLike(3.0))
        val st = OpusStream("owner")
        val a = st.encode(0, ring.since(0, 32000, 0, 2).data, ring.epoch, 24)
        assertTrue(a.reset)
        val b = st.encode(a.next, ring.since(a.next, 32000, 0, 2).data, ring.epoch, 24)
        assertFalse("接着上次的位置要：不重建", b.reset)
        val c = st.encode(a.next, ring.since(a.next, 32000, 0, 2).data, ring.epoch, 24)
        assertTrue("重复要同一位置（客户端重试）：重建", c.reset)
        val d = st.encode(c.next, ring.since(c.next, 3200, 0, 2).data, ring.epoch, 32)
        assertTrue("换码率：重建", d.reset)
        val e = st.encode(d.next, ring.since(d.next, 3200, 0, 2).data, ring.epoch + 1, 32)
        assertTrue("缓冲换了（App 重启）：重建", e.reset)
        // 不满一帧：不编，位置不动
        val f = st.encode(e.next, ByteArray(300), ring.epoch + 1, 32)
        assertEquals(0, f.frames); assertEquals(e.next, f.next); assertEquals(0, f.body.size)
    }

    @Test
    fun unpackRejectsGarbage() {
        val (body, _) = OpusPack.oneShot(speechLike(0.2), 24)
        assertEquals(10, OpusPack.unpack(body).size)
        for (cut in listOf(1, body.size - 1)) {
            try { OpusPack.unpack(body.copyOf(cut)); error("截断的没报错") } catch (_: IllegalArgumentException) {}
        }
        try { OpusPack.unpack(byteArrayOf(0, 0)); error("长度 0 没报错") } catch (_: IllegalArgumentException) {}
        assertEquals(0, OpusPack.unpack(ByteArray(0)).size)
    }

    @Test
    fun encodeIsFastEnough() {
        val pcm = speechLike(30.0, seed = 7)
        val st = OpusStream("ear")
        st.encode(0, pcm.copyOf(64000), 1L, 24)    // 预热
        val t0 = System.nanoTime()
        st.encode(64000, pcm.copyOfRange(64000, pcm.size), 1L, 24)
        val ms = (System.nanoTime() - t0) / 1e6
        val x = 28_000.0 / ms
        println("编码 28 秒音频用 %.0f ms = %.0f 倍实时（电脑 JVM；手机按慢 5～10 倍算也远快于实时）".format(ms, x))
        assertTrue("编码太慢：$x 倍实时", x > 5)
    }

    /** 给 Mac 端转写实测导出：手机同款编码路径（AudioRing + OpusStream，按大脑拉音频的节奏每 ~1 秒要一次）编出的包。 */
    @Test
    fun exportForMacBench() {
        val dir = System.getProperty("glass.opus.export").orEmpty()
        if (dir.isBlank()) return
        val out = File(dir)
        val inputs = File(out, "inputs.txt").readLines().map { it.trim() }.filter { it.isNotEmpty() }
        val kbpsList = File(out, "kbps.txt").takeIf { it.exists() }?.readText()?.split(',')?.mapNotNull { it.trim().toIntOrNull() }
            ?: listOf(16, 24, 32)
        for (path in inputs) for (kbps in kbpsList) {
            val pcm = readWav(File(path))
            val ring = AudioRing(capacity = pcm.size + 64000)
            val st = OpusStream("ear")
            val body = ByteArrayOutputStream()
            var pos = 0L; var fed = 0; var reqs = 0
            val r0 = Random(kbps * 7919 + path.length)
            while (true) {
                // 眼镜 100ms 一包；大脑约 1 秒要一次（这里 0.8～1.2 秒随机，长度不按帧对齐）
                val add = minOf(pcm.size - fed, 3200 * r0.nextInt(8, 13))
                if (add > 0) { ring.add(pcm.copyOfRange(fed, fed + add)); fed += add }
                val r = ring.since(pos, 32000 * 30, 0, 2)
                val o = st.encode(r.start, r.data, ring.epoch, kbps)
                body.write(o.body); pos = o.next; reqs++
                if (add == 0) break
            }
            val name = File(path).nameWithoutExtension + "_${kbps}k"
            File(out, "$name.opk").writeBytes(body.toByteArray())
            File(out, "$name.json").writeText(
                "{\"src\":\"$path\",\"kbps\":$kbps,\"pcm_bytes\":${pcm.size},\"opus_bytes\":${body.size()},\"frames\":${st.frames}," +
                    "\"requests\":$reqs,\"resets\":${st.resets},\"encode_ms\":${st.encodeNs / 1_000_000}}")
            println("导出 $name：${pcm.size} → ${body.size()} 字节，$reqs 次请求，重建 ${st.resets} 次")
        }
    }
}
