package dev.agentglasses.phone

import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.nio.ByteBuffer
import java.nio.ByteOrder

/**
 * 音频环形缓冲：存最近 capacity 字节原始数据（按 16kHz 单声道 16bit 算，默认 120 秒），
 * 同时统计包数 / 字节数 / 时间，用来现场核实真实采样率（字节/秒 ≈ 32000 才是 16k 单声道 16bit PCM）。
 *
 * 0.5.0 起带「绝对字节位置」给 /ear/since、/audio/since 用：进程内单调递增，reset()（换一路新流）也不归零，
 * 客户端拿上次的 X-Next-Pos 接着要就不会重复、不会漏；位置太旧（已被覆盖）就从最旧处给并标 gap。
 * epoch = 本缓冲创建时间（App 进程重启会变），客户端据此判断位置是否还有效。
 */
class AudioRing(private val capacity: Int = 32000 * 120) {
    private val buf = ByteArray(capacity)
    private var writePos = 0
    private var filled = 0

    var totalBytes = 0L; private set
    var packets = 0L; private set
    var firstPacketAt = 0L; private set
    var lastPacketAt = 0L; private set
    var minPacket = Int.MAX_VALUE; private set
    var maxPacket = 0; private set
    var firstPacketHead: String? = null; private set
    var streamStartedAt = 0L
    /** totalBytes=0 那一刻对应的绝对位置（reset 时把已写的累加进来）。 */
    private var basePos = 0L
    val epoch = System.currentTimeMillis()

    @Synchronized
    fun reset() {
        basePos += totalBytes
        writePos = 0; filled = 0; totalBytes = 0; packets = 0
        firstPacketAt = 0; lastPacketAt = 0; minPacket = Int.MAX_VALUE; maxPacket = 0
        firstPacketHead = null
    }

    @Synchronized
    fun add(data: ByteArray) {
        val now = System.currentTimeMillis()
        if (packets == 0L) {
            firstPacketAt = now
            firstPacketHead = data.take(32).joinToString("") { "%02x".format(it) }
        }
        lastPacketAt = now
        packets++
        totalBytes += data.size
        if (data.size < minPacket) minPacket = data.size
        if (data.size > maxPacket) maxPacket = data.size

        var src = 0
        var remaining = data.size
        if (remaining > capacity) { src = remaining - capacity; remaining = capacity }
        while (remaining > 0) {
            val n = minOf(remaining, capacity - writePos)
            System.arraycopy(data, src, buf, writePos, n)
            writePos = (writePos + n) % capacity
            src += n
            remaining -= n
        }
        filled = minOf(capacity, filled + data.size)
        (this as java.lang.Object).notifyAll()
    }

    /** 绝对位置：下一个写入字节的位置 / 缓冲里最旧字节的位置。 */
    @Synchronized fun endPos(): Long = basePos + totalBytes
    @Synchronized fun oldestPos(): Long = basePos + totalBytes - filled

    class Since(val data: ByteArray, val start: Long, val next: Long, val oldest: Long, val end: Long, val gap: Boolean, val reset: Boolean, val endAt: Long)

    /**
     * 从绝对位置 pos 起最多 max 字节。pos < 0 = 从「现在」起（不给数据，只回 next=end）。
     * pos 比最旧还旧 → 从最旧处给，gap=true；pos 比末尾还大（App 重启过 / 客户端记错）→ 从最旧处给，gap=reset=true。
     * waitMs > 0 且暂时没有新数据：最多等这么久（长轮询）。align = 帧字节数（PCM16 单声道 = 2），起点按它对齐。
     */
    @Synchronized
    fun since(pos: Long, max: Int, waitMs: Long, align: Int = 2): Since {
        if (pos >= 0 && waitMs > 0 && pos == endPos()) {
            val deadline = System.currentTimeMillis() + waitMs
            while (pos == endPos()) {
                val left = deadline - System.currentTimeMillis()
                if (left <= 0) break
                try { (this as java.lang.Object).wait(left) } catch (_: InterruptedException) { break }
            }
        }
        val end = endPos()
        val oldest = end - filled
        if (pos < 0) return Since(ByteArray(0), end, end, oldest, end, false, false, lastPacketAt)
        var p = pos
        var gap = false
        var rst = false
        if (p > end) { p = oldest; gap = true; rst = true }
        else if (p < oldest) { p = oldest; gap = true }
        if (align > 1) {
            val r = ((p % align) + align) % align
            if (r != 0L) p = if (p - r >= oldest) p - r else p + (align - r)
        }
        if (p > end) p = end
        var len = minOf(end - p, max.toLong()).toInt()
        if (align > 1) len -= len % align
        val out = ByteArray(len)
        if (len > 0) {
            val start = ((writePos - (end - p)) % capacity + capacity).toInt() % capacity
            val first = minOf(len, capacity - start)
            System.arraycopy(buf, start, out, 0, first)
            if (len > first) System.arraycopy(buf, 0, out, first, len - first)
        }
        return Since(out, p, p + len, oldest, end, gap, rst, lastPacketAt)
    }

    /** 取最近 n 字节（不足就全给）。 */
    @Synchronized
    fun last(n: Int): ByteArray {
        val len = minOf(n, filled)
        val out = ByteArray(len)
        val start = (writePos - len + capacity) % capacity
        val first = minOf(len, capacity - start)
        System.arraycopy(buf, start, out, 0, first)
        if (len > first) System.arraycopy(buf, 0, out, first, len - first)
        return out
    }

    @Synchronized
    fun statsJson(): JSONObject {
        val spanMs = if (packets > 1) lastPacketAt - firstPacketAt else 0L
        val bps = if (spanMs > 0) totalBytes * 1000.0 / spanMs else 0.0
        return JSONObject()
            .put("packets", packets)
            .put("total_bytes", totalBytes)
            .put("buffered_bytes", filled)
            .put("min_packet", if (packets > 0) minPacket else 0)
            .put("max_packet", maxPacket)
            .put("avg_packet", if (packets > 0) totalBytes / packets else 0)
            .put("first_packet_at", firstPacketAt)
            .put("last_packet_at", lastPacketAt)
            .put("span_ms", spanMs)
            .put("bytes_per_sec", Math.round(bps))
            .put("guess", guess(bps))
            .put("first_packet_head_hex", firstPacketHead ?: JSONObject.NULL)
    }

    private fun guess(bps: Double): String = when {
        bps <= 0 -> "无数据"
        bps in 28000.0..36000.0 -> "≈32000 B/s，符合 16kHz 单声道 16bit PCM"
        bps in 58000.0..70000.0 -> "≈64000 B/s，像 16kHz 双声道 或 32kHz 单声道 16bit"
        bps in 14000.0..18000.0 -> "≈16000 B/s，像 8kHz 单声道 16bit 或 16kHz 8bit"
        bps < 10000 -> "码率很低，可能是压缩格式（Opus 等），WAV 头不适用"
        else -> "未知格式，按 bytes_per_sec 自行推算"
    }

    companion object {
        fun wav(pcm: ByteArray, sampleRate: Int, channels: Int, bits: Int = 16): ByteArray {
            val byteRate = sampleRate * channels * bits / 8
            val blockAlign = channels * bits / 8
            val header = ByteBuffer.allocate(44).order(ByteOrder.LITTLE_ENDIAN)
            header.put("RIFF".toByteArray())
            header.putInt(36 + pcm.size)
            header.put("WAVE".toByteArray())
            header.put("fmt ".toByteArray())
            header.putInt(16)
            header.putShort(1)
            header.putShort(channels.toShort())
            header.putInt(sampleRate)
            header.putInt(byteRate)
            header.putShort(blockAlign.toShort())
            header.putShort(bits.toShort())
            header.put("data".toByteArray())
            header.putInt(pcm.size)
            val out = ByteArrayOutputStream(44 + pcm.size)
            out.write(header.array())
            out.write(pcm)
            return out.toByteArray()
        }
    }
}
