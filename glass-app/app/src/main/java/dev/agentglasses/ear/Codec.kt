package dev.agentglasses.ear

/**
 * 上行音频编码（通道限速时用）：
 *  pcm16 = 原样 16bit 小端（16kHz 时 32000 B/s）
 *  ulaw  = G.711 μ-law，每样本 1 字节（16kHz 时 16000 B/s）
 *  adpcm = IMA ADPCM，每样本 4 bit，每块自带 4 字节头 [predictor int16 LE][index u8][0]（16kHz 时约 8000 B/s）
 * 手机端 EarLink 有对应解码。
 */
object Codec {
    val NAMES = listOf("pcm16", "ulaw", "adpcm")

    fun encode(codec: String, pcm: ByteArray, len: Int): ByteArray = when (codec) {
        "ulaw" -> ulaw(pcm, len)
        "adpcm" -> adpcm(pcm, len)
        else -> if (len == pcm.size) pcm else pcm.copyOf(len)
    }

    private fun sample(pcm: ByteArray, i: Int): Int =
        ((pcm[2 * i + 1].toInt() shl 8) or (pcm[2 * i].toInt() and 0xff)).toShort().toInt()

    fun ulaw(pcm: ByteArray, len: Int): ByteArray {
        val n = len / 2
        val out = ByteArray(n)
        for (i in 0 until n) out[i] = linearToUlaw(sample(pcm, i)).toByte()
        return out
    }

    private fun linearToUlaw(s0: Int): Int {
        val bias = 0x84
        val clip = 32635
        var s = s0
        val sign = if (s < 0) 0x80 else 0
        if (s < 0) s = -s
        if (s > clip) s = clip
        s += bias
        var exponent = 7
        var mask = 0x4000
        while (exponent > 0 && (s and mask) == 0) { exponent--; mask = mask shr 1 }
        val mantissa = (s shr (exponent + 3)) and 0x0f
        return (sign or (exponent shl 4) or mantissa).inv() and 0xff
    }

    private val STEP = intArrayOf(
        7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31, 34, 37, 41, 45, 50, 55, 60, 66, 73, 80, 88, 97,
        107, 118, 130, 143, 157, 173, 190, 209, 230, 253, 279, 307, 337, 371, 408, 449, 494, 544, 598, 658, 724, 796,
        876, 963, 1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066, 2272, 2499, 2749, 3024, 3327, 3660, 4026, 4428, 4871,
        5358, 5894, 6484, 7132, 7845, 8630, 9493, 10442, 11487, 12635, 13899, 15289, 16818, 18500, 20350, 22385, 24623,
        27086, 29794, 32767
    )
    private val INDEX = intArrayOf(-1, -1, -1, -1, 2, 4, 6, 8)

    /** 每块独立：头里带首样本作为 predictor，index 从 0 开始（块内自适应，块间不依赖，丢包不连锁）。 */
    fun adpcm(pcm: ByteArray, len: Int): ByteArray {
        val n = len / 2
        if (n == 0) return ByteArray(4)
        var pred = sample(pcm, 0)
        var index = 0
        val out = ByteArray(4 + (n + 1) / 2)
        out[0] = (pred and 0xff).toByte()
        out[1] = ((pred shr 8) and 0xff).toByte()
        out[2] = index.toByte()
        out[3] = 0
        for (i in 0 until n) {
            val s = sample(pcm, i)
            var step = STEP[index]
            var diff = s - pred
            var code = 0
            if (diff < 0) { code = 8; diff = -diff }
            var vpdiff = step shr 3
            if (diff >= step) { code = code or 4; diff -= step; vpdiff += step }
            step = step shr 1
            if (diff >= step) { code = code or 2; diff -= step; vpdiff += step }
            step = step shr 1
            if (diff >= step) { code = code or 1; vpdiff += step }
            pred = if ((code and 8) != 0) pred - vpdiff else pred + vpdiff
            if (pred > 32767) pred = 32767 else if (pred < -32768) pred = -32768
            index += INDEX[code and 7]
            if (index < 0) index = 0 else if (index > 88) index = 88
            val pos = 4 + i / 2
            out[pos] = if (i % 2 == 0) (code and 0x0f).toByte() else (out[pos].toInt() or (code shl 4)).toByte()
        }
        return out
    }

    /** 16bit PCM 的 RMS 与峰值（dBFS），全零返回 -120。 */
    fun levels(pcm: ByteArray, len: Int): Pair<Double, Double> {
        val n = len / 2
        if (n == 0) return Pair(-120.0, -120.0)
        var sum = 0.0
        var peak = 0
        for (i in 0 until n) {
            val s = sample(pcm, i)
            sum += s.toDouble() * s
            val a = if (s < 0) -s else s
            if (a > peak) peak = a
        }
        val rms = Math.sqrt(sum / n)
        val rmsDb = if (rms < 1e-9) -120.0 else 20 * Math.log10(rms / 32768.0)
        val peakDb = if (peak == 0) -120.0 else 20 * Math.log10(peak / 32768.0)
        return Pair(Math.round(rmsDb * 10) / 10.0, Math.round(peakDb * 10) / 10.0)
    }
}
