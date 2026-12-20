package dev.agentglasses.phone

import io.github.jaredmdobson.concentus.OpusApplication
import io.github.jaredmdobson.concentus.OpusDecoder
import io.github.jaredmdobson.concentus.OpusEncoder
import io.github.jaredmdobson.concentus.OpusSignal
import java.io.ByteArrayOutputStream

/**
 * 0.5.2 省流量：/ear/since、/audio/since、/ear/last、/audio/last 加 `codec=opus` 时，把 16k 单声道 PCM16 编成 Opus 再给。
 * 编码器用 Concentus（libopus 的纯 Java 移植，出的是标准 Opus 包，Mac 端用 libopus 解），不走 MediaCodec：
 * 纯 Java 才能在电脑上跑单元测试，而且和 Mac 端逐字节对拍。
 *
 * 包格式（HTTP body）：连续的 [2 字节大端长度][一个 Opus 包]，一包 = 一帧 20ms = 320 样本 = 640 字节 PCM。
 * 块边界无缝：每路声音一个 [OpusStream]，持续用同一个编码器，只编整帧，不满一帧的尾巴留到下一次请求；
 * 所以「分好几次请求编」和「一次编完」出的包逐字节相同，解码端也是一个解码器一直解下去，块边界不会有咔哒、不丢样本。
 * 只有位置接不上（客户端换了起点、重试、缺口、App 重启、换码率）才重建编码器，响应头 X-Codec-Reset: 1 通知客户端重建解码器。
 */
object OpusPack {
    const val RATE = 16000
    const val FRAME_MS = 20
    const val FRAME_SAMPLES = RATE * FRAME_MS / 1000     // 320
    const val FRAME_BYTES = FRAME_SAMPLES * 2            // 640
    const val DEFAULT_KBPS = 24
    const val MIN_KBPS = 8
    const val MAX_KBPS = 64
    /** 0..10；5 在手机上远快于实时（单元测试里量），音质和 10 差别对转写可以忽略。 */
    const val COMPLEXITY = 5
    const val MIME = "audio/x-glass-opus"

    fun clampKbps(k: Int?): Int = (k ?: DEFAULT_KBPS).coerceIn(MIN_KBPS, MAX_KBPS)

    fun newEncoder(kbps: Int): OpusEncoder {
        val e = OpusEncoder(RATE, 1, OpusApplication.OPUS_APPLICATION_VOIP)
        e.bitrate = clampKbps(kbps) * 1000
        e.useVBR = true
        e.useConstrainedVBR = false
        e.complexity = COMPLEXITY
        e.signalType = OpusSignal.OPUS_SIGNAL_VOICE
        e.useDTX = false        // DTX 会出「别发」的空包，解码端要做丢包补偿，不值得
        e.useInbandFEC = false
        return e
    }

    /** 把 pcm[off, off + frames*640) 逐帧编码，按 [长度][包] 追加到 out。返回编出的字节数。 */
    fun encodeFrames(enc: OpusEncoder, pcm: ByteArray, off: Int, frames: Int, out: ByteArrayOutputStream): Int {
        val samples = ShortArray(FRAME_SAMPLES)
        val pkt = ByteArray(1275)
        var total = 0
        for (f in 0 until frames) {
            val base = off + f * FRAME_BYTES
            for (i in 0 until FRAME_SAMPLES) {
                val lo = pcm[base + 2 * i].toInt() and 0xFF
                val hi = pcm[base + 2 * i + 1].toInt()
                samples[i] = ((hi shl 8) or lo).toShort()
            }
            val n = enc.encode(samples, 0, FRAME_SAMPLES, pkt, 0, pkt.size)
            out.write((n ushr 8) and 0xFF)
            out.write(n and 0xFF)
            out.write(pkt, 0, n)
            total += 2 + n
        }
        return total
    }

    /** 一次性编一段（/ear/last、/audio/last 用）：新编码器，丢掉不满一帧的尾巴。 */
    fun oneShot(pcm: ByteArray, kbps: Int): Pair<ByteArray, Int> {
        val frames = pcm.size / FRAME_BYTES
        val out = ByteArrayOutputStream(frames * 80 + 16)
        if (frames > 0) encodeFrames(newEncoder(kbps), pcm, 0, frames, out)
        return Pair(out.toByteArray(), frames)
    }

    /** 拆包：[长度][包]… → 包列表；格式不对抛 IllegalArgumentException。 */
    fun unpack(body: ByteArray): List<ByteArray> {
        val out = ArrayList<ByteArray>()
        var i = 0
        while (i < body.size) {
            require(i + 2 <= body.size) { "包长度字段被截断（位置 $i）" }
            val n = ((body[i].toInt() and 0xFF) shl 8) or (body[i + 1].toInt() and 0xFF)
            i += 2
            require(n in 1..1275 && i + n <= body.size) { "包长度 $n 不对（位置 ${i - 2}）" }
            out += body.copyOfRange(i, i + n)
            i += n
        }
        return out
    }

    /** 解码（单元测试和手机自测用）：一个解码器从头解到尾，返回 PCM16 小端。 */
    fun decodeAll(body: ByteArray, dec: OpusDecoder = OpusDecoder(RATE, 1)): ByteArray {
        val pcm = ShortArray(FRAME_SAMPLES * 6)
        val out = ByteArrayOutputStream()
        for (p in unpack(body)) {
            val n = dec.decode(p, 0, p.size, pcm, 0, pcm.size, false)
            for (i in 0 until n) {
                out.write(pcm[i].toInt() and 0xFF)
                out.write((pcm[i].toInt() shr 8) and 0xFF)
            }
        }
        return out.toByteArray()
    }
}

/**
 * 每路声音一个持续编码状态：编码器 + 下一帧在环形缓冲里的绝对字节位置。
 * 请求起点正好接上 nextPos 就接着用同一个编码器（无缝）；否则重建（reset=true）。
 */
class OpusStream(val name: String) {
    private var enc: OpusEncoder? = null
    private var kbps = 0
    private var epoch = 0L
    var nextPos = -1L; private set
    var resets = 0L; private set
    var frames = 0L; private set
    var bytesOut = 0L; private set
    var encodeNs = 0L; private set

    class Out(val body: ByteArray, val start: Long, val next: Long, val frames: Int, val reset: Boolean, val kbps: Int)

    /**
     * start = 这段 PCM 在环形缓冲里的绝对起点（AudioRing.since 实际给的起点）；ringEpoch 变了 = 手机 App 换了缓冲。
     * 只编整帧，next = start + 整帧字节数；剩下不满一帧的留在缓冲里，下次请求从 next 接着要。
     */
    @Synchronized
    fun encode(start: Long, pcm: ByteArray, ringEpoch: Long, kbps0: Int): Out {
        val k = OpusPack.clampKbps(kbps0)
        val reset = enc == null || start != nextPos || k != kbps || ringEpoch != epoch
        if (reset) {
            enc = OpusPack.newEncoder(k)
            kbps = k
            epoch = ringEpoch
            resets++
        }
        val n = pcm.size / OpusPack.FRAME_BYTES
        val out = ByteArrayOutputStream(n * 80 + 16)
        val t0 = System.nanoTime()
        if (n > 0) OpusPack.encodeFrames(enc!!, pcm, 0, n, out)
        encodeNs += System.nanoTime() - t0
        frames += n
        val body = out.toByteArray()
        bytesOut += body.size
        nextPos = start + n.toLong() * OpusPack.FRAME_BYTES
        return Out(body, start, nextPos, n, reset, k)
    }

    @Synchronized
    fun statsJson(): org.json.JSONObject = org.json.JSONObject()
        .put("kbps", kbps).put("next_pos", nextPos).put("resets", resets).put("frames", frames)
        .put("bytes_out", bytesOut).put("encode_ms", encodeNs / 1_000_000)
        .put("x_realtime", if (encodeNs > 0) Math.round(frames * OpusPack.FRAME_MS * 1e6 / encodeNs * 10) / 10.0 else 0.0)
}
