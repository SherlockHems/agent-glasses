package dev.agentglasses.proto

import java.util.Base64
import java.util.zip.CRC32

/**
 * 下行音频（手机 → 眼镜 play）的纯 JVM 部分，没有任何 Android 依赖：
 *  - 手机端 plan()：认格式（WAV / 裸 PCM16 / mp3 等媒体文件）→ 取出 PCM → 可选编码（adpcm / ulaw）→ 切块 → 整体 CRC32
 *  - 眼镜端 Assembler + rebuild()：按序号收块、查缺、拼回、解码，缺块用静音补
 * 两个 App 都把本目录加进源码（glass-app/proto/java），手机工程的单元测试也直接测这份代码，保证「切了再拼字节一致」。
 *
 * 线上协议（JSON 里的字段名，眼镜和手机两边都按这个写）：
 *   play_begin {pid, format=pcm|media, codec, rate, ch, mime, ext, n, cb, cs, samples, bytes, crc, ...}
 *   play_chunk {pid, i, [b64]} + Caps 第 3 个值放二进制（enc=bin）或 JSON 里放 b64（enc=b64）
 *   play_end   {pid, n, final}
 */
object AudioProto {
    const val DEFAULT_CHUNK = 4096
    const val MIN_CHUNK = 256
    const val MAX_CHUNK = 65536
    val CODECS = listOf("pcm16", "adpcm", "ulaw")

    // ------------------------------------------------------------------ 元数据

    class PlayMeta(
        /** pcm = 眼镜用 AudioTrack 播 16bit PCM；media = 眼镜写文件用 MediaPlayer 播（mp3 / ogg / aac / m4a）。 */
        val format: String,
        /** pcm：pcm16 | adpcm | ulaw（后两种只支持单声道）；media：raw。 */
        val codec: String,
        val rate: Int,
        val ch: Int,
        val mime: String,
        val ext: String,
        /** 块数。 */
        val n: Int,
        /** 每块负载字节上限（media / pcm16 时除最后一块外都等于它）。 */
        val cb: Int,
        /** pcm：每块帧数（最后一块 = samples - cs*(n-1)）。 */
        val cs: Int,
        /** pcm：总帧数（单声道时 = 样本数）。 */
        val samples: Int,
        /** 负载总字节（各块相加）。 */
        val bytes: Long,
        /** 各块负载按序拼起来的 CRC32。 */
        val crc: Long,
    ) {
        fun frameBytes() = 2 * ch
        fun durMs(): Long = if (format == "pcm" && rate > 0) samples * 1000L / rate else -1
        /** 第 i 块的帧数（pcm）。 */
        fun framesOf(i: Int): Int = if (i < n - 1) cs else (samples - cs * (n - 1)).coerceAtLeast(0)
        /** 第 i 块的负载字节数（media / pcm16 可精确算出；adpcm/ulaw 也能算）。 */
        fun payloadOf(i: Int): Int = when {
            format == "media" -> if (i < n - 1) cb else (bytes - cb.toLong() * (n - 1)).toInt().coerceAtLeast(0)
            codec == "adpcm" -> 4 + (framesOf(i) + 1) / 2
            codec == "ulaw" -> framesOf(i)
            else -> framesOf(i) * frameBytes()
        }
    }

    class Plan(
        val meta: PlayMeta,
        val chunks: List<ByteArray>,
        /** format=pcm 时编码前的 PCM16（交错、小端），测试和统计用。 */
        val pcm: ByteArray?,
        /** 输入字节数。 */
        val inBytes: Int,
        val notes: List<String>,
    )

    // ------------------------------------------------------------------ 手机端：认格式 + 切块

    /**
     * @param contentType HTTP 的 Content-Type（可带 ;rate=24000;channels=1）
     * @param rateParam / chParam  裸 PCM 时的采样率 / 声道数（Content-Type 里没写时用；默认 24000 / 1）
     * @param bigEndian 裸 PCM 是不是大端（RFC 2586 的 audio/L16 本来是大端；火山 TTS 的 pcm 是小端，这里默认小端）
     * @param codec pcm16 | adpcm | ulaw（只对 PCM 生效）
     * @param maxPayload 每块负载上限（字节）
     * @throws IllegalArgumentException 格式不认识 / 数据为空 / 参数不对，message 是中文原因
     */
    fun plan(
        body: ByteArray,
        contentType: String?,
        rateParam: Int?,
        chParam: Int?,
        bigEndian: Boolean,
        codec: String,
        maxPayload: Int,
    ): Plan {
        require(body.isNotEmpty()) { "请求体是空的：把音频字节放在 POST body 里" }
        val ct = (contentType ?: "").lowercase()
        val ctParams = HashMap<String, String>()
        ct.split(';').drop(1).forEach { kv ->
            val p = kv.split('=', limit = 2)
            if (p.size == 2) ctParams[p[0].trim()] = p[1].trim().trim('"')
        }
        val mainType = ct.substringBefore(';').trim()
        val sn = sniff(body)
        val chunk = maxPayload.coerceIn(MIN_CHUNK, MAX_CHUNK)
        val notes = ArrayList<String>()
        val cdc = codec.lowercase().ifBlank { "pcm16" }
        require(cdc in CODECS) { "codec 只能是 ${CODECS.joinToString(" / ")}" }

        val isWav = sn == "wav" || mainType.contains("wav")
        val isRawPcm = !isWav && (mainType.contains("l16") || mainType == "audio/pcm" || mainType == "audio/raw" ||
            mainType == "audio/x-raw" || ((mainType.isEmpty() || mainType == "application/octet-stream") && sn == "raw"))
        if (!isWav && !isRawPcm) {
            val kind = when {
                mainType.contains("mpeg") || mainType.contains("mp3") -> "mp3"
                mainType.contains("ogg") || mainType.contains("opus") -> "ogg"
                mainType.contains("aac") -> "aac"
                mainType.contains("mp4") || mainType.contains("m4a") -> "m4a"
                sn != "raw" -> sn
                else -> throw IllegalArgumentException(
                    "不认识的音频格式（Content-Type=$contentType，开头 ${hex(body, 8)}）：支持 audio/wav、audio/mpeg(mp3)、audio/ogg、audio/aac、" +
                        "audio/L16;rate=24000（裸 PCM16 小端）")
            }
            val (mime, ext) = when (kind) {
                "mp3" -> "audio/mpeg" to "mp3"
                "ogg" -> "audio/ogg" to "ogg"
                "aac" -> "audio/aac" to "aac"
                else -> "audio/mp4" to "m4a"
            }
            if (cdc != "pcm16") notes += "codec=$cdc 只对 PCM 生效，$kind 原样传"
            val chunks = split(body, chunk)
            val meta = PlayMeta("media", "raw", 0, 0, mime, ext, chunks.size, chunk, 0, 0, body.size.toLong(), crc32(chunks))
            return Plan(meta, chunks, null, body.size, notes)
        }

        var rate: Int
        var ch: Int
        var pcm: ByteArray
        if (isWav) {
            val w = parseWav(body) ?: throw IllegalArgumentException("Content-Type 说是 WAV，但解析不出 fmt/data 块（开头 ${hex(body, 12)}）")
            require(w.rate in 4000..96000) { "WAV 采样率 ${w.rate} 不支持" }
            require(w.channels in 1..2) { "WAV 声道数 ${w.channels} 不支持（只支持 1 / 2）" }
            rate = w.rate
            ch = w.channels
            pcm = toPcm16(body, w.dataOffset, w.dataLen, w.fmt, w.bits)
            if (w.fmt != 1 || w.bits != 16) notes += "WAV 是 fmt=${w.fmt} ${w.bits}bit，已转成 16bit"
        } else {
            rate = ctParams["rate"]?.toIntOrNull() ?: rateParam ?: 24000
            ch = ctParams["channels"]?.toIntOrNull() ?: chParam ?: 1
            require(rate in 4000..96000) { "采样率 $rate 不支持" }
            require(ch in 1..2) { "声道数 $ch 不支持（只支持 1 / 2）" }
            pcm = body.copyOf(body.size - body.size % (2 * ch))
            if (bigEndian) swap16(pcm)
            if (body.size % (2 * ch) != 0) notes += "裸 PCM 长度不是整帧，丢掉末尾 ${body.size % (2 * ch)} 字节"
        }
        if (cdc != "pcm16" && ch == 2) {
            pcm = downmix(pcm)
            ch = 1
            notes += "$cdc 只支持单声道，已把双声道混成单声道"
        }
        require(pcm.isNotEmpty()) { "音频数据是空的" }
        val frameBytes = 2 * ch
        val frames = pcm.size / frameBytes
        val cs = when (cdc) {
            "adpcm" -> (chunk - 4) * 2
            "ulaw" -> chunk
            else -> chunk / frameBytes
        }.coerceAtLeast(2).let { it - it % 2 }
        val chunks = ArrayList<ByteArray>((frames + cs - 1) / cs)
        var f = 0
        while (f < frames) {
            val nf = minOf(cs, frames - f)
            val raw = pcm.copyOfRange(f * frameBytes, (f + nf) * frameBytes)
            chunks += encode(cdc, raw)
            f += nf
        }
        val bytes = chunks.sumOf { it.size.toLong() }
        val meta = PlayMeta("pcm", cdc, rate, ch, "audio/L16", "pcm", chunks.size, if (cdc == "pcm16") cs * frameBytes else chunk,
            cs, frames, bytes, crc32(chunks))
        return Plan(meta, chunks, pcm, body.size, notes)
    }

    // ------------------------------------------------------------------ 眼镜端：收块 + 拼回

    /** 按序号收块；线程安全（眼镜端在 binder 线程收块、主线程收 play_end）。 */
    class Assembler(val n: Int) {
        private val parts = arrayOfNulls<ByteArray>(n)
        var got = 0; private set
        var dup = 0; private set
        var bad = 0; private set
        var bytes = 0L; private set
        var hi = -1; private set

        /** 收一块；返回 true = 新块。 */
        @Synchronized
        fun put(i: Int, data: ByteArray): Boolean {
            if (i < 0 || i >= n) { bad++; return false }
            if (parts[i] != null) { dup++; return false }
            parts[i] = data
            got++
            bytes += data.size
            if (i > hi) hi = i
            return true
        }

        @Synchronized
        fun missing(limit: Int = Int.MAX_VALUE): List<Int> {
            val out = ArrayList<Int>()
            for (i in 0 until n) if (parts[i] == null) { out += i; if (out.size >= limit) break }
            return out
        }

        @Synchronized
        fun missingCount(): Int = n - got

        @Synchronized
        fun snapshot(): Array<ByteArray?> = parts.copyOf()
    }

    class Rebuilt(
        /** pcm：16bit 交错 PCM；media：文件字节。 */
        val data: ByteArray,
        /** 缺了几块（已用静音 / 0 字节补上）。 */
        val lost: Int,
        /** 收齐时：各块拼起来的 CRC32 是否等于 play_begin 里的 crc；有缺块时为 null（没法比）。 */
        val crcOk: Boolean?,
        /** 某块解出来的长度和预期不符（被截断或补齐）的块数。 */
        val sizeFix: Int,
    )

    fun rebuild(meta: PlayMeta, parts: Array<ByteArray?>): Rebuilt {
        var lost = 0
        var fix = 0
        val present = ArrayList<ByteArray>(parts.size)
        var complete = true
        for (p in parts) if (p == null) complete = false else present += p
        val crcOk = if (complete) crc32(present) == meta.crc else null
        if (meta.format == "media") {
            val out = java.io.ByteArrayOutputStream(meta.bytes.toInt().coerceAtLeast(0))
            for (i in 0 until meta.n) {
                val p = parts.getOrNull(i)
                if (p == null) { lost++; out.write(ByteArray(meta.payloadOf(i))) } else out.write(p)
            }
            return Rebuilt(out.toByteArray(), lost, crcOk, 0)
        }
        val fb = meta.frameBytes()
        val out = ByteArray(meta.samples * fb)
        var off = 0
        for (i in 0 until meta.n) {
            val nf = meta.framesOf(i)
            val want = nf * fb
            val p = parts.getOrNull(i)
            if (p == null) {
                lost++   // 静音（out 本来就是 0）
            } else {
                val dec = decode(meta.codec, p, nf)
                if (dec.size != want) fix++
                System.arraycopy(dec, 0, out, off, minOf(want, dec.size))
            }
            off += want
        }
        return Rebuilt(out, lost, crcOk, fix)
    }

    // ------------------------------------------------------------------ 编解码（块内独立，丢块不连锁）

    fun encode(codec: String, pcm: ByteArray): ByteArray = when (codec) {
        "adpcm" -> adpcmEncode(pcm)
        "ulaw" -> ulawEncode(pcm)
        else -> pcm
    }

    /** n = 帧数（单声道 = 样本数）；adpcm 用它去掉末尾补的半字节。 */
    fun decode(codec: String, data: ByteArray, n: Int): ByteArray = when (codec) {
        "adpcm" -> adpcmDecode(data, n)
        "ulaw" -> ulawDecode(data)
        else -> data
    }

    private fun sample(pcm: ByteArray, i: Int): Int =
        ((pcm[2 * i + 1].toInt() shl 8) or (pcm[2 * i].toInt() and 0xff)).toShort().toInt()

    private val STEP = intArrayOf(
        7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31, 34, 37, 41, 45, 50, 55, 60, 66, 73, 80, 88, 97,
        107, 118, 130, 143, 157, 173, 190, 209, 230, 253, 279, 307, 337, 371, 408, 449, 494, 544, 598, 658, 724, 796,
        876, 963, 1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066, 2272, 2499, 2749, 3024, 3327, 3660, 4026, 4428, 4871,
        5358, 5894, 6484, 7132, 7845, 8630, 9493, 10442, 11487, 12635, 13899, 15289, 16818, 18500, 20350, 22385, 24623,
        27086, 29794, 32767
    )
    private val INDEX = intArrayOf(-1, -1, -1, -1, 2, 4, 6, 8)

    /** IMA ADPCM，每块头 4 字节 [首样本 int16 LE][index u8][0]，和眼镜上行 Codec.adpcm 同格式。 */
    fun adpcmEncode(pcm: ByteArray): ByteArray {
        val n = pcm.size / 2
        if (n == 0) return ByteArray(4)
        var pred = sample(pcm, 0)
        var index = 0
        val out = ByteArray(4 + (n + 1) / 2)
        out[0] = (pred and 0xff).toByte(); out[1] = ((pred shr 8) and 0xff).toByte(); out[2] = 0; out[3] = 0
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

    fun adpcmDecode(data: ByteArray, n: Int): ByteArray {
        if (data.size < 4) return ByteArray(0)
        var pred = ((data[1].toInt() shl 8) or (data[0].toInt() and 0xff)).toShort().toInt()
        var index = (data[2].toInt() and 0xff).coerceIn(0, 88)
        val total = if (n > 0) minOf(n, (data.size - 4) * 2) else (data.size - 4) * 2
        val out = ByteArray(total * 2)
        for (i in 0 until total) {
            val b = data[4 + i / 2].toInt() and 0xff
            val code = if (i % 2 == 0) b and 0x0f else (b shr 4) and 0x0f
            val step = STEP[index]
            var vpdiff = step shr 3
            if ((code and 4) != 0) vpdiff += step
            if ((code and 2) != 0) vpdiff += step shr 1
            if ((code and 1) != 0) vpdiff += step shr 2
            pred = if ((code and 8) != 0) pred - vpdiff else pred + vpdiff
            if (pred > 32767) pred = 32767 else if (pred < -32768) pred = -32768
            index += INDEX[code and 7]
            if (index < 0) index = 0 else if (index > 88) index = 88
            out[2 * i] = (pred and 0xff).toByte(); out[2 * i + 1] = ((pred shr 8) and 0xff).toByte()
        }
        return out
    }

    fun ulawEncode(pcm: ByteArray): ByteArray {
        val n = pcm.size / 2
        val out = ByteArray(n)
        for (i in 0 until n) {
            var s = sample(pcm, i)
            val sign = if (s < 0) 0x80 else 0
            if (s < 0) s = -s
            if (s > 32635) s = 32635
            s += 0x84
            var exponent = 7
            var mask = 0x4000
            while (exponent > 0 && (s and mask) == 0) { exponent--; mask = mask shr 1 }
            val mantissa = (s shr (exponent + 3)) and 0x0f
            out[i] = ((sign or (exponent shl 4) or mantissa).inv() and 0xff).toByte()
        }
        return out
    }

    fun ulawDecode(data: ByteArray): ByteArray {
        val out = ByteArray(data.size * 2)
        for (i in data.indices) {
            val u = (data[i].toInt() and 0xff).inv() and 0xff
            val sign = u and 0x80
            val exponent = (u shr 4) and 0x07
            val mantissa = u and 0x0f
            var s = ((mantissa shl 3) + 0x84) shl exponent
            s -= 0x84
            if (sign != 0) s = -s
            out[2 * i] = (s and 0xff).toByte(); out[2 * i + 1] = ((s shr 8) and 0xff).toByte()
        }
        return out
    }

    // ------------------------------------------------------------------ WAV / 工具

    class Wav(val rate: Int, val channels: Int, val bits: Int, val fmt: Int, val dataOffset: Int, val dataLen: Int)

    /** 解析 RIFF/WAVE：逐块找 fmt 和 data；data 长度按实际字节截断（流式 WAV 头里常写 0 或 0xFFFFFFFF）。 */
    fun parseWav(b: ByteArray): Wav? {
        if (b.size < 12 || !ascii(b, 0, "RIFF") || !ascii(b, 8, "WAVE")) return null
        var p = 12
        var rate = 0; var ch = 0; var bits = 0; var fmt = 0
        while (p + 8 <= b.size) {
            val id = String(b, p, 4, Charsets.US_ASCII)
            val len = le32(b, p + 4)
            val body = p + 8
            if (id == "fmt " && body + 16 <= b.size) {
                fmt = le16(b, body); ch = le16(b, body + 2); rate = le32(b, body + 4).toInt(); bits = le16(b, body + 14)
                if (fmt == 0xFFFE && len >= 26 && body + 26 <= b.size) fmt = le16(b, body + 24)   // EXTENSIBLE：子格式 GUID 前 2 字节
            } else if (id == "data") {
                val avail = b.size - body
                val dl = if (len <= 0 || len > avail) avail else len.toInt()
                return if (fmt == 0) null else Wav(rate, ch, bits, fmt, body, dl)
            }
            if (len < 0 || len > b.size) break
            p = body + len.toInt() + (len.toInt() and 1)
        }
        return null
    }

    /** WAV 数据转 16bit 小端：支持 PCM 8/16/24/32bit 和 float32。 */
    fun toPcm16(b: ByteArray, off: Int, len: Int, fmt: Int, bits: Int): ByteArray {
        if (fmt == 1 && bits == 16) return b.copyOfRange(off, off + len - len % 2)
        val bps = bits / 8
        require(bps in 1..4) { "WAV 位深 $bits 不支持" }
        require(fmt == 1 || (fmt == 3 && bits == 32)) { "WAV 编码 fmt=$fmt/${bits}bit 不支持（只支持 PCM 和 float32）" }
        val n = len / bps
        val out = ByteArray(n * 2)
        for (i in 0 until n) {
            val p = off + i * bps
            val v: Int = when {
                fmt == 3 -> {
                    val bitsF = (b[p].toInt() and 0xff) or ((b[p + 1].toInt() and 0xff) shl 8) or
                        ((b[p + 2].toInt() and 0xff) shl 16) or ((b[p + 3].toInt() and 0xff) shl 24)
                    (java.lang.Float.intBitsToFloat(bitsF) * 32767f).toInt().coerceIn(-32768, 32767)
                }
                bps == 1 -> ((b[p].toInt() and 0xff) - 128) shl 8
                bps == 3 -> ((b[p + 1].toInt() and 0xff) or (b[p + 2].toInt() shl 8))
                bps == 4 -> ((b[p + 2].toInt() and 0xff) or (b[p + 3].toInt() shl 8))
                else -> ((b[p].toInt() and 0xff) or (b[p + 1].toInt() shl 8))
            }
            out[2 * i] = (v and 0xff).toByte(); out[2 * i + 1] = ((v shr 8) and 0xff).toByte()
        }
        return out
    }

    fun sniff(b: ByteArray): String = when {
        b.size >= 12 && ascii(b, 0, "RIFF") && ascii(b, 8, "WAVE") -> "wav"
        b.size >= 3 && ascii(b, 0, "ID3") -> "mp3"
        b.size >= 4 && ascii(b, 0, "OggS") -> "ogg"
        b.size >= 8 && ascii(b, 4, "ftyp") -> "m4a"
        b.size >= 2 && (b[0].toInt() and 0xff) == 0xff && (b[1].toInt() and 0xf6) == 0xf0 -> "aac"   // ADTS（layer=00）
        b.size >= 2 && (b[0].toInt() and 0xff) == 0xff && (b[1].toInt() and 0xe0) == 0xe0 -> "mp3"   // MPEG 帧同步
        else -> "raw"
    }

    fun swap16(b: ByteArray) {
        var i = 0
        while (i + 1 < b.size) { val t = b[i]; b[i] = b[i + 1]; b[i + 1] = t; i += 2 }
    }

    fun downmix(stereo: ByteArray): ByteArray {
        val n = stereo.size / 4
        val out = ByteArray(n * 2)
        for (i in 0 until n) {
            val m = (sample(stereo, 2 * i) + sample(stereo, 2 * i + 1)) / 2
            out[2 * i] = (m and 0xff).toByte(); out[2 * i + 1] = ((m shr 8) and 0xff).toByte()
        }
        return out
    }

    fun split(data: ByteArray, size: Int): List<ByteArray> {
        val out = ArrayList<ByteArray>((data.size + size - 1) / size)
        var off = 0
        while (off < data.size) {
            val end = minOf(data.size, off + size)
            out += data.copyOfRange(off, end)
            off = end
        }
        return out
    }

    fun crc32(chunks: List<ByteArray>): Long {
        val c = CRC32()
        for (x in chunks) c.update(x)
        return c.value
    }

    fun crc32(b: ByteArray): Long = CRC32().apply { update(b) }.value

    fun b64(b: ByteArray): String = Base64.getEncoder().encodeToString(b)
    fun unb64(s: String): ByteArray = Base64.getDecoder().decode(s)

    fun hex(b: ByteArray, n: Int): String = b.take(n).joinToString("") { "%02x".format(it) }

    private fun ascii(b: ByteArray, off: Int, s: String): Boolean {
        if (off + s.length > b.size) return false
        for (i in s.indices) if (b[off + i].toInt() != s[i].code) return false
        return true
    }

    private fun le16(b: ByteArray, p: Int): Int = (b[p].toInt() and 0xff) or ((b[p + 1].toInt() and 0xff) shl 8)
    private fun le32(b: ByteArray, p: Int): Long =
        ((b[p].toLong() and 0xff) or ((b[p + 1].toLong() and 0xff) shl 8) or ((b[p + 2].toLong() and 0xff) shl 16) or
            ((b[p + 3].toLong() and 0xff) shl 24))

    /** 16bit PCM 的 RMS / 峰值 dBFS（全零 -120）。 */
    fun levels(pcm: ByteArray): Pair<Double, Double> {
        val n = pcm.size / 2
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
        return Pair(if (rms < 1e-9) -120.0 else 20 * Math.log10(rms / 32768.0), if (peak == 0) -120.0 else 20 * Math.log10(peak / 32768.0))
    }
}
