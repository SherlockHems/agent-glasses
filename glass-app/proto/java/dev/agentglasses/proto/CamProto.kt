package dev.agentglasses.proto

import java.util.zip.CRC32

/**
 * 0.5.3 连续取帧：眼镜 GlassEar 自己开摄像头收预览帧、挑着往手机传 —— 两个 App 共用的纯逻辑（JVM 单测在手机工程）。
 *
 * 为什么不用系统拍照：手机 SDK 拍照（POST /photo）每次镜片下方弹缩略图、有快门声、一张 2.2～5.6 秒，拍完眼镜系统还占着相机约 30 秒。
 * 实测 Camera2 + ImageReader 收预览帧：640x480 YUV 25 帧/秒、首帧约 0.3 秒、不放快门声。
 *
 * 这里放：
 *  - [thumb] / [diff]：变化检测，算法同 brain/core/walk.py thumb()（32×32 灰度格子平均，减均值、除以 (标准差 + 8)，取平均绝对差）。
 *    眼镜端在没转正的 Y 平面上算（像素集合一样，只是顺序不同，平均差不变）
 *  - [toNv21Rotated]：Y / U / V 三个紧凑平面 → 转正后的 NV21（给 YuvImage 压 JPEG）
 *  - [Gate]：每次看一帧时决定「这帧传不传、为什么传」（首帧 / 画面变了 / 保活 / 大脑要一张），带帧率上限、字节预算、转头等稳、朗读让路
 *  - [Backoff]：开相机失败 / 被抢后的重试间隔
 *  - [Assembler]：手机端把切块的 JPEG 拼回整帧（CRC32 校验）
 */
object CamProto {
    const val THUMB = 32

    /**
     * 灰度缩略图：把 w×h 的亮度平面切成 size×size 个格子，每格求平均（同 PIL 的 BOX 缩放），再减均值、除以 (标准差 + 8)。
     * y：亮度平面，第 r 行从 r*rowStride 开始（像素步长 1）。返回 size*size 个 Float。
     */
    fun thumb(y: ByteArray, w: Int, h: Int, rowStride: Int = w, size: Int = THUMB): FloatArray {
        require(w >= size && h >= size) { "图太小：${w}x$h < $size" }
        val out = FloatArray(size * size)
        val xs = IntArray(size + 1) { it * w / size }
        val ys = IntArray(size + 1) { it * h / size }
        val rowSum = LongArray(size)
        for (gy in 0 until size) {
            java.util.Arrays.fill(rowSum, 0L)
            for (r in ys[gy] until ys[gy + 1]) {
                val base = r * rowStride
                for (gx in 0 until size) {
                    var s = 0L
                    for (c in xs[gx] until xs[gx + 1]) s += (y[base + c].toInt() and 0xff)
                    rowSum[gx] += s
                }
            }
            val nRows = ys[gy + 1] - ys[gy]
            for (gx in 0 until size) {
                val n = nRows * (xs[gx + 1] - xs[gx])
                out[gy * size + gx] = if (n > 0) rowSum[gx].toFloat() / n else 0f
            }
        }
        var mean = 0.0
        for (v in out) mean += v
        mean /= out.size
        var varSum = 0.0
        for (v in out) { val d = v - mean; varSum += d * d }
        val std = Math.sqrt(varSum / out.size)
        val k = 1.0 / (std + 8.0)
        for (i in out.indices) out[i] = ((out[i] - mean) * k).toFloat()
        return out
    }

    /** 两张缩略图的平均绝对差（0 = 一样）；任一为 null 或长度不同 → -1。保留 3 位小数，同 walk.frame_diff。 */
    fun diff(a: FloatArray?, b: FloatArray?): Double {
        if (a == null || b == null || a.size != b.size || a.isEmpty()) return -1.0
        var s = 0.0
        for (i in a.indices) s += Math.abs(a[i] - b[i])
        return Math.round(s / a.size * 1000.0) / 1000.0
    }

    /** 转 rot 度（顺时针，0 / 90 / 180 / 270）后的宽高。 */
    fun rotatedSize(w: Int, h: Int, rot: Int): Pair<Int, Int> = if (norm(rot) % 180 == 0) Pair(w, h) else Pair(h, w)

    fun norm(rot: Int): Int = ((rot % 360) + 360) % 360 / 90 * 90

    /**
     * 相机该转多少度才是正的（安卓 Camera2 标准算法，设备自然方向 = 0）：后置 / 外置 = 传感器朝向；前置 = (360 − 朝向) % 360（另需镜像，这里不做）。
     * 眼镜实测 orient = 270 → 转 270 度（640x480 → 480x640 竖图，和手机 SDK 拍照的 1080x1920 一致）。
     */
    fun autoRot(sensorOrientation: Int, front: Boolean): Int = norm(if (front) 360 - sensorOrientation else sensorOrientation)

    /**
     * 三个紧凑平面（y：w*h；u、v：(w/2)*(h/2)）→ 顺时针转 rot 度后的 NV21（Y 平面 + VU 交错）。w、h 必须是偶数。
     * 640x480 约 31 万像素，单线程几毫秒。
     */
    fun toNv21Rotated(y: ByteArray, u: ByteArray, v: ByteArray, w: Int, h: Int, rot: Int): ByteArray {
        require(w % 2 == 0 && h % 2 == 0) { "宽高要是偶数：${w}x$h" }
        val r = norm(rot)
        val (ow, oh) = rotatedSize(w, h, r)
        val out = ByteArray(ow * oh * 3 / 2)
        // Y：遍历输出像素，回到源坐标取值
        var o = 0
        for (oy in 0 until oh) for (ox in 0 until ow) {
            val (sx, sy) = srcOf(ox, oy, w, h, r)
            out[o++] = y[sy * w + sx]
        }
        // 色度：半分辨率网格同样转，输出 VU 交错
        val cw = w / 2; val ch = h / 2
        val (ocw, och) = rotatedSize(cw, ch, r)
        var p = ow * oh
        for (oy in 0 until och) for (ox in 0 until ocw) {
            val (sx, sy) = srcOf(ox, oy, cw, ch, r)
            val i = sy * cw + sx
            out[p++] = v[i]
            out[p++] = u[i]
        }
        return out
    }

    /** 输出坐标 (ox, oy) 在转之前的源图（w×h）里的位置。顺时针转 r 度。 */
    private fun srcOf(ox: Int, oy: Int, w: Int, h: Int, r: Int): Pair<Int, Int> = when (r) {
        90 -> Pair(oy, h - 1 - ox)
        180 -> Pair(w - 1 - ox, h - 1 - oy)
        270 -> Pair(w - 1 - oy, ox)
        else -> Pair(ox, oy)
    }

    fun crc32(b: ByteArray): Long = CRC32().apply { update(b) }.value

    /** total 字节按 chunk 切成几块（至少 1 块）。 */
    fun chunkCount(total: Int, chunk: Int): Int = if (total <= 0) 1 else (total + chunk - 1) / chunk

    // ------------------------------------------------------------------ 上传闸门

    /** 闸门参数（大脑经手机下发，见 GlassEar CamStream.applyCfg）。时间都是毫秒。 */
    data class GateCfg(
        /** 每秒最多传几帧（画面变了也不超过）；默认 1 */
        val fps: Double = 1.0,
        /** 平均差 ≥ 这个才算画面变了（walk 标定：同一画面 0.005～0.13，换画面 0.2～1.4；取中间 0.15 = 静止抖动以外的都传） */
        val thr: Double = 0.15,
        /** 画面一直没变也至少每这么久传一帧（保活 + 让大脑手上的帧不超龄）；默认 5000 */
        val keepMs: Long = 5000,
        /** 字节预算（千比特每秒）：平均上传码率不超过它（令牌桶，桶深 burstMs 的量）；0 = 不限 */
        val kbps: Int = 200,
        val burstMs: Long = 2000,
        /** 画面变了但头还在转：等头稳（转头检测 still_ms ≥ stillMs）再传，最多等 stillWaitMs；0 = 不等 */
        val stillMs: Long = 250,
        val stillWaitMs: Long = 1000,
        /** 手机正往眼镜推朗读音频（下行占着蓝牙）：变化帧 / 保活帧让一让，最多让 playDeferMs */
        val playDeferMs: Long = 3000,
        /** 大脑要一张（kick）两次之间至少隔这么久 */
        val forceGapMs: Long = 300,
    ) {
        val minGapMs: Long get() = if (fps <= 0) Long.MAX_VALUE else Math.round(1000.0 / fps)
    }

    /**
     * 每看一帧调一次 [decide]：返回 null = 这帧不传（原因记进 lastSkip），否则返回传的理由：first / force / change / keep。
     * 真传出去后调 [onSent]（字节数进预算）。纯逻辑、时间由调用方给（单测用假时钟）。
     */
    class Gate(@Volatile var cfg: GateCfg = GateCfg()) {
        var lastSentAt = -1L; private set
        var lastBytes = 25_000; private set
        private var tokens = 0.0
        private var tokensAt = -1L
        private var changeSeenAt = -1L
        private var playDeferSince = -1L
        var lastSkip = ""; private set

        @Synchronized fun reset() { lastSentAt = -1L; tokensAt = -1L; tokens = 0.0; changeSeenAt = -1L; playDeferSince = -1L; lastSkip = "" }

        private fun refill(now: Long) {
            val c = cfg
            if (c.kbps <= 0) return
            val cap = c.kbps * 1000.0 / 8.0 * c.burstMs / 1000.0
            if (tokensAt < 0) { tokens = cap; tokensAt = now; return }
            tokens = minOf(cap, tokens + (now - tokensAt) * c.kbps / 8.0)   // kbps × ms / 8 = 字节
            tokensAt = now
        }

        /**
         * diff：这帧和上一张「传出去的」比的平均差（-1 = 没得比）；force：大脑要一张；stillMs：头稳了多久（-1 = 不知道）；
         * playing：手机正在推朗读音频。
         */
        @Synchronized fun decide(now: Long, diff: Double, force: Boolean, stillMs: Long, playing: Boolean): String? {
            val c = cfg
            refill(now)
            val since = if (lastSentAt < 0) Long.MAX_VALUE else now - lastSentAt
            if (force && since >= c.forceGapMs) return "force"
            if (lastSentAt < 0) return "first"
            val changed = diff >= 0 && diff >= c.thr
            var why: String? = when {
                since >= c.keepMs -> "keep"
                changed && since >= c.minGapMs -> "change"
                else -> null
            }
            if (why == null) {
                lastSkip = if (changed) "gap" else "same"
                if (!changed) changeSeenAt = -1L
                return null
            }
            if (why == "change" && c.stillMs > 0 && stillMs in 0 until c.stillMs) {
                if (changeSeenAt < 0) changeSeenAt = now
                if (now - changeSeenAt < c.stillWaitMs) { lastSkip = "motion"; return null }
            }
            if (playing && c.playDeferMs > 0) {
                if (playDeferSince < 0) playDeferSince = now
                if (now - playDeferSince < c.playDeferMs) { lastSkip = "play"; return null }
            } else playDeferSince = -1L
            if (c.kbps > 0 && tokens < lastBytes) { lastSkip = "budget"; return null }
            if (why == "keep" && changed) why = "change"
            return why
        }

        /**
         * 高清帧（大脑点名要的，不过闸门）也占带宽：只从预算里扣字节，不动保活计时。
         * 欠账最多一个桶深（kbps × burstMs）：一张 300 KB 的高清之后小图最多让约 3～4 秒，不会被饿十几秒。
         */
        @Synchronized fun charge(now: Long, bytes: Int) {
            refill(now)
            val c = cfg
            if (c.kbps > 0) tokens = maxOf(tokens - bytes, -(c.kbps * 1000.0 / 8.0 * c.burstMs / 1000.0))
        }

        @Synchronized fun onSent(now: Long, bytes: Int) {
            refill(now)
            lastSentAt = now
            lastBytes = bytes.coerceAtLeast(1000)
            if (cfg.kbps > 0) tokens -= bytes
            changeSeenAt = -1L
            playDeferSince = -1L
        }
    }

    // ------------------------------------------------------------------ 重试退避

    /** 开相机失败 / 被抢：第 n 次（从 1 起）等多久再试。默认 2、5、10、30、30… 秒。 */
    class Backoff(val stepsMs: LongArray = longArrayOf(2_000, 5_000, 10_000, 30_000)) {
        var fails = 0; private set
        fun next(): Long { fails++; return stepsMs[minOf(fails, stepsMs.size) - 1] }
        fun reset() { fails = 0 }
    }

    // ------------------------------------------------------------------ 手机端拼帧

    /** 一帧拼好了：jpeg + 第 0 块带来的元数据（原样 JSON 字段由调用方处理）。 */
    class Done(val fid: Long, val jpeg: ByteArray)

    /**
     * 眼镜把一帧 JPEG 切成 n 块发（{"t":"cam_frame","fid","i","n","bytes","crc"} + 二进制）。手机按 fid 拼：
     * 来了新 fid 而旧的没拼完 → 旧的丢（计 incomplete）；拼完长度和 CRC32 都对才算一帧。块可以乱序，重复块忽略。
     */
    class Assembler {
        private var fid = -1L
        private var parts: Array<ByteArray?> = emptyArray()
        private var got = 0
        private var total = 0
        private var crc = -1L
        var complete = 0L; private set
        var incomplete = 0L; private set
        var crcBad = 0L; private set
        var dupChunks = 0L; private set
        var badChunks = 0L; private set

        @Synchronized
        fun add(f: Long, i: Int, n: Int, bytes: Int, crc32: Long, bin: ByteArray?): Done? {
            if (bin == null || n <= 0 || i !in 0 until n || n > 4096) { badChunks++; return null }
            if (f != fid) {
                if (fid >= 0 && got in 1 until parts.size) incomplete++
                fid = f; parts = arrayOfNulls(n); got = 0; total = bytes; crc = crc32
            }
            if (n != parts.size) { badChunks++; return null }
            if (parts[i] != null) { dupChunks++; return null }
            parts[i] = bin
            got++
            if (got < n) return null
            val sum = parts.sumOf { it!!.size }
            val out = ByteArray(sum)
            var off = 0
            for (p in parts) { System.arraycopy(p!!, 0, out, off, p.size); off += p.size }
            parts = emptyArray(); got = 0
            val doneFid = fid
            if ((total > 0 && sum != total) || (crc >= 0 && crc32(out) != crc)) { crcBad++; return null }
            complete++
            return Done(doneFid, out)
        }
    }
}
