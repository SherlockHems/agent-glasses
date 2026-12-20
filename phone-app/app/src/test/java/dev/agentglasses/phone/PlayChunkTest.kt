package dev.agentglasses.phone

import dev.agentglasses.proto.AudioProto
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File
import java.nio.ByteBuffer
import java.nio.ByteOrder
import kotlin.random.Random

/**
 * 回放测试：一段音频走 /ear/play 的切块逻辑（AudioProto.plan，手机端 EarPlay 用的就是它）切块，
 * 模拟下行（乱序 / 重复 / 丢块后补发 / base64 包装），再用眼镜端同一份 Assembler + rebuild 拼回，逐字节比对。
 * 跑法：cd phone-app && ./gradlew :app:testDebugUnitTest
 */
class PlayChunkTest {

    private val rnd = Random(20261215)

    /** 合成一段「像说话」的 16bit 单声道 PCM：几个谐波 + 音节包络 + 少量噪声。 */
    private fun speechLike(rate: Int, seconds: Double): ByteArray {
        val n = (rate * seconds).toInt()
        val bb = ByteBuffer.allocate(n * 2).order(ByteOrder.LITTLE_ENDIAN)
        for (i in 0 until n) {
            val t = i.toDouble() / rate
            val f0 = 140 + 30 * Math.sin(2 * Math.PI * 0.7 * t)
            val env = Math.max(0.0, Math.sin(2 * Math.PI * 3.0 * t)).let { it * it }
            var v = 0.0
            for (h in 1..6) v += Math.sin(2 * Math.PI * f0 * h * t) / h
            v = v * env * 9000 + (rnd.nextDouble() - 0.5) * 200
            bb.putShort(v.toInt().coerceIn(-32768, 32767).toShort())
        }
        return bb.array()
    }

    private fun wav(pcm: ByteArray, rate: Int, ch: Int, bits: Int = 16, extraChunk: Boolean = false): ByteArray {
        val extra = if (extraChunk) "LIST".toByteArray() + intLe(4) + "INFO".toByteArray() else ByteArray(0)
        val h = ByteBuffer.allocate(44).order(ByteOrder.LITTLE_ENDIAN)
        h.put("RIFF".toByteArray()); h.putInt(36 + extra.size + pcm.size); h.put("WAVE".toByteArray())
        h.put("fmt ".toByteArray()); h.putInt(16); h.putShort(1); h.putShort(ch.toShort()); h.putInt(rate)
        h.putInt(rate * ch * bits / 8); h.putShort((ch * bits / 8).toShort()); h.putShort(bits.toShort())
        val head = h.array().copyOfRange(0, 36)
        val data = "data".toByteArray() + intLe(pcm.size)
        return head + extra + data + pcm
    }

    private fun intLe(v: Int) = ByteBuffer.allocate(4).order(ByteOrder.LITTLE_ENDIAN).putInt(v).array()

    /** 模拟下行：乱序、10% 重复；drop 比例的块第一轮丢掉，眼镜 play_end 回 missing 后补发。返回眼镜端拼回的结果。 */
    private fun transport(plan: AudioProto.Plan, drop: Double, b64: Boolean, retries: Int = 2): Pair<AudioProto.Rebuilt, Int> {
        val asm = AudioProto.Assembler(plan.meta.n)
        val order = plan.chunks.indices.shuffled(rnd)
        for (i in order) {
            if (rnd.nextDouble() < drop) continue
            val payload = if (b64) AudioProto.unb64(AudioProto.b64(plan.chunks[i])) else plan.chunks[i].copyOf()
            asm.put(i, payload)
            if (rnd.nextDouble() < 0.1) asm.put(i, payload)   // 重复到达
        }
        var resent = 0
        repeat(retries) {
            val miss = asm.missing()
            for (i in miss) { asm.put(i, plan.chunks[i].copyOf()); resent++ }
        }
        return Pair(AudioProto.rebuild(plan.meta, asm.snapshot()), resent)
    }

    private fun check(name: String, plan: AudioProto.Plan, expect: ByteArray, drop: Double = 0.0, b64: Boolean = false) {
        val (rb, resent) = transport(plan, drop, b64)
        val m = plan.meta
        println("[$name] ${m.format}/${m.codec} ${m.rate}Hz×${m.ch} 输入 ${plan.inBytes}B → ${m.n} 块（≤${m.cb}B）负载 ${m.bytes}B CRC=${m.crc}" +
            " 补发 $resent → 拼回 ${rb.data.size}B lost=${rb.lost} crc_ok=${rb.crcOk} notes=${plan.notes}")
        assertEquals("$name 丢块", 0, rb.lost)
        assertEquals("$name CRC", true, rb.crcOk)
        assertEquals("$name 长度", expect.size, rb.data.size)
        assertArrayEquals("$name 字节一致", expect, rb.data)
        for (c in plan.chunks) assertTrue("$name 块大小 ${c.size} 超过 ${m.cb}", c.size <= maxOf(m.cb, 4096 + 4))
    }

    @Test fun wavFromDisk_pcm16_byteExact() {
        // 想用真机录音测，把 16bit WAV 放到仓库根目录 audio/ear_MIC.wav；没有就用合成的
        val f = listOf(File("../../audio/ear_MIC.wav"), File("../../audio/ear_MIC2.wav")).firstOrNull { it.exists() }
        val body = f?.readBytes() ?: wav(speechLike(16000, 5.0), 16000, 1)
        val w = AudioProto.parseWav(body)!!
        val pcm = body.copyOfRange(w.dataOffset, w.dataOffset + w.dataLen)
        val plan = AudioProto.plan(body, "audio/wav", null, null, false, "pcm16", 4096)
        check("wav ${f?.name ?: "合成"}", plan, pcm)
        check("wav ${f?.name ?: "合成"} 丢 15% 再补发", plan, pcm, drop = 0.15)
        check("wav ${f?.name ?: "合成"} base64", plan, pcm, b64 = true)
    }

    @Test fun wav24k_withListChunk() {
        val pcm = speechLike(24000, 3.3)
        val body = wav(pcm, 24000, 1, extraChunk = true)
        val plan = AudioProto.plan(body, "audio/x-wav", null, null, false, "pcm16", 4096)
        assertEquals(24000, plan.meta.rate)
        check("wav 24k 带 LIST 块", plan, pcm, drop = 0.3)
    }

    @Test fun rawL16_littleEndian_and_bigEndian() {
        val pcm = speechLike(24000, 2.0)
        val le = AudioProto.plan(pcm, "audio/L16;rate=24000;channels=1", null, null, false, "pcm16", 4096)
        assertEquals(24000, le.meta.rate)
        check("L16 小端", le, pcm)
        val be = pcm.copyOf().also { AudioProto.swap16(it) }
        val bePlan = AudioProto.plan(be, "audio/L16;rate=24000", null, null, true, "pcm16", 4096)
        check("L16 大端（endian=be）", bePlan, pcm)
        val oct = AudioProto.plan(pcm, "application/octet-stream", 22050, 1, false, "pcm16", 1000)
        assertEquals(22050, oct.meta.rate)
        check("octet-stream + rate 参数，块 1000B", oct, pcm)
    }

    @Test fun mp3_media_byteExact() {
        val body = "ID3".toByteArray() + ByteArray(37_123).also { rnd.nextBytes(it) }
        val plan = AudioProto.plan(body, "audio/mpeg", null, null, false, "pcm16", 4096)
        assertEquals("media", plan.meta.format)
        assertEquals("mp3", plan.meta.ext)
        check("mp3", plan, body, drop = 0.2)
        val sniffed = AudioProto.plan(body, null, null, null, false, "pcm16", 2048)
        assertEquals("mp3", sniffed.meta.ext)
        check("mp3 不给 Content-Type（按文件头认）", sniffed, body)
    }

    @Test fun finalWithMissing_fillsSilence() {
        val pcm = speechLike(24000, 1.0)
        val plan = AudioProto.plan(pcm, "audio/L16;rate=24000", null, null, false, "pcm16", 4096)
        val asm = AudioProto.Assembler(plan.meta.n)
        for (i in plan.chunks.indices) if (i != 2 && i != 5) asm.put(i, plan.chunks[i])
        assertEquals(listOf(2, 5), asm.missing())
        val rb = AudioProto.rebuild(plan.meta, asm.snapshot())
        assertEquals(2, rb.lost)
        assertNull(rb.crcOk)
        assertEquals(pcm.size, rb.data.size)
        val cb = plan.meta.cb
        assertTrue((cb * 2 until cb * 3).all { rb.data[it].toInt() == 0 })
        assertArrayEquals(pcm.copyOfRange(0, cb * 2), rb.data.copyOfRange(0, cb * 2))
        println("[缺块 final] 缺 2、5 两块 → lost=${rb.lost}，长度不变 ${rb.data.size}B，缺处补静音")
    }

    private fun snrDb(ref: ByteArray, got: ByteArray): Double {
        val a = ByteBuffer.wrap(ref).order(ByteOrder.LITTLE_ENDIAN).asShortBuffer()
        val b = ByteBuffer.wrap(got).order(ByteOrder.LITTLE_ENDIAN).asShortBuffer()
        var sig = 0.0; var err = 0.0
        for (i in 0 until minOf(a.limit(), b.limit())) { val x = a[i].toDouble(); val d = x - b[i]; sig += x * x; err += d * d }
        return 10 * Math.log10(sig / maxOf(err, 1e-9))
    }

    @Test fun adpcm_and_ulaw_lossyButClose() {
        val pcm = speechLike(24000, 3.0)
        for (codec in listOf("adpcm", "ulaw")) {
            val plan = AudioProto.plan(pcm, "audio/L16;rate=24000", null, null, false, codec, 4096)
            val (rb, _) = transport(plan, 0.1, false)
            val snr = snrDb(pcm, rb.data)
            println("[$codec] ${plan.meta.n} 块 负载 ${plan.meta.bytes}B（原 ${pcm.size}B，压到 ${plan.meta.bytes * 100 / pcm.size}%）lost=${rb.lost} crc_ok=${rb.crcOk} SNR=${"%.1f".format(snr)}dB")
            assertEquals(0, rb.lost)
            assertEquals(true, rb.crcOk)
            assertEquals(pcm.size, rb.data.size)
            assertTrue("$codec SNR $snr 太低", snr > 15)
            for (c in plan.chunks) assertTrue(c.size <= 4096)
        }
    }

    @Test fun stereo24bitWav_convertsTo16() {
        val n = 4410
        val bb = ByteBuffer.allocate(n * 2 * 3).order(ByteOrder.LITTLE_ENDIAN)
        val expect = ByteBuffer.allocate(n * 2 * 2).order(ByteOrder.LITTLE_ENDIAN)
        for (i in 0 until n * 2) {
            val v16 = (Math.sin(i * 0.01) * 20000).toInt()
            val v24 = v16 shl 8
            bb.put((v24 and 0xff).toByte()); bb.put(((v24 shr 8) and 0xff).toByte()); bb.put(((v24 shr 16) and 0xff).toByte())
            expect.putShort(v16.toShort())
        }
        val body = wav(bb.array(), 44100, 2, bits = 24)
        val plan = AudioProto.plan(body, "audio/wav", null, null, false, "pcm16", 4096)
        assertEquals(2, plan.meta.ch)
        check("wav 44.1k 双声道 24bit", plan, expect.array())
    }

    @Test fun downlinkMessageSize_under8KB() {
        // 默认块 4096B：bin 时 JSON 只有几十字节；b64 时 JSON 约 5.6KB，都在 8KB 内
        val pcm = speechLike(24000, 1.0)
        val plan = AudioProto.plan(pcm, "audio/L16;rate=24000", null, null, false, "pcm16", AudioProto.DEFAULT_CHUNK)
        val json = "{\"cmd\":\"play_chunk\",\"pid\":\"p12345678-99\",\"i\":9999,\"b64\":\"${AudioProto.b64(plan.chunks[0])}\",\"cseq\":123456}"
        println("[消息大小] bin 负载 ${plan.chunks[0].size}B；b64 整条 JSON ${json.length}B")
        assertTrue(json.length < 8192)
    }
}
