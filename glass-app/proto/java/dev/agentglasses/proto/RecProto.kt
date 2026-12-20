package dev.agentglasses.proto

/**
 * 第一视角录像：眼镜端录像里能在电脑上单测的纯逻辑——WAV 头、声道 / 采样率换算、
 * 「现场声」「我听到的」两条声轨怎么按时钟摆放、HTTP Range 解析。眼镜 GlassEar 和手机 GlassPhone 共用（手机单测 RecProtoTest）。
 */
object RecProto {

    /** 44 字节 PCM16 WAV 头。dataBytes 超过 4 GB 时按上限写（播放器照样能读，时长按文件算）。 */
    fun wavHeader(rate: Int, ch: Int, dataBytes: Long): ByteArray {
        val d = dataBytes.coerceIn(0L, 0xFFFFFFFFL - 36)
        val b = ByteArray(44)
        fun s(o: Int, v: String) { for (i in v.indices) b[o + i] = v[i].code.toByte() }
        fun i32(o: Int, v: Long) { for (k in 0 until 4) b[o + k] = ((v shr (8 * k)) and 0xFF).toByte() }
        fun i16(o: Int, v: Int) { b[o] = (v and 0xFF).toByte(); b[o + 1] = ((v shr 8) and 0xFF).toByte() }
        s(0, "RIFF"); i32(4, 36 + d); s(8, "WAVE"); s(12, "fmt ")
        i32(16, 16); i16(20, 1); i16(22, ch); i32(24, rate.toLong()); i32(28, rate.toLong() * ch * 2); i16(32, ch * 2); i16(34, 16)
        s(36, "data"); i32(40, d)
        return b
    }

    /** 小端 pcm16（ch 声道交错）→ 单声道 short（各声道取平均）。 */
    fun toMono(pcm: ByteArray, off: Int, len: Int, ch: Int): ShortArray {
        val c = ch.coerceAtLeast(1)
        val frames = len / (2 * c)
        val out = ShortArray(frames)
        var p = off
        for (f in 0 until frames) {
            var acc = 0
            for (k in 0 until c) {
                acc += ((pcm[p].toInt() and 0xFF) or (pcm[p + 1].toInt() shl 8)).toShort().toInt()
                p += 2
            }
            out[f] = (acc / c).toShort()
        }
        return out
    }

    fun toBytes(s: ShortArray, n: Int = s.size): ByteArray {
        val b = ByteArray(n * 2)
        for (i in 0 until n) { val v = s[i].toInt(); b[2 * i] = (v and 0xFF).toByte(); b[2 * i + 1] = ((v shr 8) and 0xFF).toByte() }
        return b
    }

    /** 线性插值重采样（连续流：块与块之间接得上）。输入采样率变了自动重来。 */
    class Resampler(val outRate: Int) {
        private var inRate = 0
        private var pos = 0.0        // 下一个输出点在「当前块」里的位置（输入采样为单位，可为负 = 落在上一块最后一个点和本块第一个点之间）
        private var last: Short = 0
        private var haveLast = false

        fun reset() { inRate = 0; pos = 0.0; haveLast = false }

        fun process(x: ShortArray, rate: Int): ShortArray {
            if (rate == outRate) { reset(); inRate = rate; return x }
            if (rate != inRate) { inRate = rate; pos = 0.0; haveLast = false }
            if (x.isEmpty()) return x
            val step = rate.toDouble() / outRate
            val out = ArrayList<Short>((x.size / step).toInt() + 2)
            if (!haveLast && pos < 0) pos = 0.0
            while (pos < x.size - 1 + 1e-9) {
                val v: Double = if (pos < 0) {
                    val f = pos + 1.0
                    last * (1 - f) + x[0] * f
                } else {
                    val i = pos.toInt()
                    val f = pos - i
                    if (i + 1 < x.size) x[i] * (1 - f) + x[i + 1] * f else x[i].toDouble()
                }
                out.add(Math.round(v).toInt().coerceIn(-32768, 32767).toShort())
                pos += step
            }
            pos -= x.size
            last = x[x.size - 1]; haveLast = true
            return out.toShortArray()
        }
    }

    /**
     * 「现场声」摆放：麦克风块带的是块尾时刻。从 t0 起连续写；块该落的位置比已写的晚超过 gapMs，中间补静音并记一个空档。
     * 早到（时钟抖动）就直接接着写，不回头改。
     */
    class MicPlacer(val rate: Int, val gapMs: Int = 250) {
        var written = 0L; private set
        /** 空档（采样位置）：[起, 止) */
        val gaps = ArrayList<LongArray>()
        var maxEarlyMs = 0L; private set

        /** 块尾时刻 endNs（相对 t0）、块长 n 个采样 → 先要补几个静音采样（≥0）。调用方补完再写 n 个，written 自己加。 */
        fun place(endNs: Long, n: Int): Long {
            val start = endNs * rate / 1_000_000_000L - n
            val d = start - written
            if (d > gapMs.toLong() * rate / 1000) {
                gaps.add(longArrayOf(written, start))
                written = start + n
                return d
            }
            if (d < 0) maxEarlyMs = maxOf(maxEarlyMs, -d * 1000 / rate)
            written += n
            return 0
        }

        /** 收尾：补静音到 ns（相对 t0），返回补了几个采样。 */
        fun padTo(ns: Long): Long {
            val end = ns * rate / 1_000_000_000L
            val d = end - written
            if (d <= 0) return 0
            if (d > gapMs.toLong() * rate / 1000) gaps.add(longArrayOf(written, end))
            written = end
            return d
        }
    }

    /**
     * 「我听到的」摆放：播放块带的是写进 AudioTrack 的时刻。写入是阻塞的、按缓冲往前赶，所以一段话里的块首尾相接；
     * 只有新一段话（写入时刻 + 出声延迟 比已写的晚超过 resyncMs）才按时刻落位，中间补静音。
     */
    class PlayPlacer(val rate: Int, val latencyNs: Long, val resyncMs: Int = 300) {
        var written = 0L; private set
        var runs = 0; private set

        fun place(writeNs: Long, n: Int): Long {
            val start = (writeNs + latencyNs) * rate / 1_000_000_000L
            val d = start - written
            if (d > resyncMs.toLong() * rate / 1000 || written == 0L && d > 0) {
                runs++
                written = start + n
                return d
            }
            written += n
            return 0
        }

        fun padTo(ns: Long): Long {
            val end = ns * rate / 1_000_000_000L
            val d = end - written
            if (d <= 0) return 0
            written = end
            return d
        }
    }

    /** "bytes=N-" / "bytes=N-M" → [起, 止]（含）；不认识或越界返回 null（按整份回）。 */
    fun parseRange(h: String?, size: Long): LongArray? {
        if (h.isNullOrBlank() || size <= 0) return null
        val m = Regex("""^\s*bytes\s*=\s*(\d*)\s*-\s*(\d*)\s*$""").find(h) ?: return null
        val a = m.groupValues[1]; val b = m.groupValues[2]
        return when {
            a.isNotEmpty() -> {
                val s = a.toLong(); if (s >= size) return null
                val e = if (b.isNotEmpty()) minOf(b.toLong(), size - 1) else size - 1
                if (e < s) null else longArrayOf(s, e)
            }
            b.isNotEmpty() -> { val n = minOf(b.toLong(), size); if (n <= 0) null else longArrayOf(size - n, size - 1) }
            else -> null
        }
    }

    /** MP4 顶层有没有 moov（没有 = 没收尾，播不了）。boxes：(类型, 大小) 依次给。 */
    fun mp4Complete(boxes: List<Pair<String, Long>>): Boolean = boxes.any { it.first == "moov" } && boxes.any { it.first == "mdat" }
}
