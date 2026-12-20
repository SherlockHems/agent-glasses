package dev.agentglasses.phone

import dev.agentglasses.proto.CamProto
import org.json.JSONObject

/**
 * 0.7.4 连续取帧：手机这头收眼镜 GlassEar 0.5.3 上传的预览帧（{"t":"cam_frame",fid,i,n,bytes,crc,…} + 二进制块），
 * 拼回整张 JPEG，只留最新一帧给 GET /ear/frame（支持 after=<帧序号>&wait_ms= 长轮询）。纯 JVM，单测在 CamProtoTest。
 *
 * 帧序号 seq 是手机自己数的（从 1 起单调增，手机 App 重启归零 → 大脑看 X-Frame-Epoch 变了就从头认）；眼镜的 fid 只用来拼块。
 *
 * 高清帧（why=hires，带 hid）单独放，不顶掉「最新一帧」（大脑漫游拿的还是小图），GET /ear/frame?hires=1 按 hid 等它。
 */
class CamFrames(private val clock: () -> Long = { System.currentTimeMillis() }) {

    class Frame(
        val seq: Long,
        val jpeg: ByteArray,
        /** 眼镜拍到这帧的墙钟毫秒（眼镜时钟） */
        val glassTs: Long,
        /** 最后一块到手机的时刻（手机时钟） */
        val rxAt: Long,
        /** 第 0 块带来的元数据：w / h / q / why / diff / enc_ms / rot / fid … */
        val meta: JSONObject,
    )

    val epoch = clock()
    private val asm = CamProto.Assembler()
    private val lock = Object()
    @Volatile var latest: Frame? = null; private set
    @Volatile var seq = 0L; private set
    private var pendingMeta: JSONObject? = null
    private var pendingFid = -1L
    private var firstChunkAt = 0L
    @Volatile var chunks = 0L; private set
    @Volatile var bytes = 0L; private set
    @Volatile var noBinary = 0L; private set
    @Volatile var lastXferMs = 0L; private set
    private val recentRx = ArrayDeque<Long>()
    /** 高清：hid → 帧 / 失败原因（各留最近 4 个） */
    private val hires = LinkedHashMap<Long, Frame>()
    private val hiresErr = LinkedHashMap<Long, String>()
    @Volatile var hiresCount = 0L; private set
    @Volatile var hiresFailCount = 0L; private set

    sealed class HiresResult {
        class Ok(val f: Frame) : HiresResult()
        class Fail(val err: String) : HiresResult()
        object Timeout : HiresResult()
    }

    /** 收一块。拼完一帧返回 true。 */
    fun onChunk(j: JSONObject, bin: ByteArray?): Boolean {
        if (bin == null) { noBinary++; return false }
        val now = clock()
        val fid = j.optLong("fid", -1)
        val i = j.optInt("i", -1)
        synchronized(lock) {
            chunks++; bytes += bin.size
            if (fid != pendingFid) { pendingFid = fid; pendingMeta = null; firstChunkAt = now }
            if (i == 0) pendingMeta = JSONObject(j.toString()).apply { remove("b64"); remove("mseq"); remove("up"); remove("_key"); remove("_at") }
        }
        val done = asm.add(fid, i, j.optInt("n", 0), j.optInt("bytes", 0), j.optLong("crc", -1), bin) ?: return false
        synchronized(lock) {
            val meta = pendingMeta ?: JSONObject()
            lastXferMs = now - firstChunkAt
            meta.put("fid", done.fid).put("xfer_ms", lastXferMs)
            if (meta.optString("why") == "hires") {
                val hid = meta.optLong("hid", -1L)
                hires[hid] = Frame(hid, done.jpeg, meta.optLong("ts", 0L), now, meta)
                while (hires.size > 4) hires.remove(hires.keys.first())
                hiresCount++
                lock.notifyAll()
                return true
            }
            seq++
            latest = Frame(seq, done.jpeg, meta.optLong("ts", 0L), now, meta)
            recentRx.addLast(now)
            while (recentRx.size > 30 || (recentRx.isNotEmpty() && now - recentRx.first() > 60_000)) recentRx.removeFirst()
            lock.notifyAll()
        }
        return true
    }

    /**
     * 比 after 新的最新一帧；没有就等最多 waitMs（新帧一到立刻回）。after < 0 = 有就给。
     * 返回 null = 等到点也没有更新的。
     */
    fun await(after: Long, waitMs: Long): Frame? {
        val deadline = clock() + waitMs.coerceAtLeast(0)
        synchronized(lock) {
            while (true) {
                val f = latest
                if (f != null && (after < 0 || f.seq > after)) return f
                val left = deadline - clock()
                if (left <= 0) return null
                lock.wait(left)
            }
        }
    }

    /** 眼镜报这张高清取不到（{"t":"cam_hires","ok":false}）。 */
    fun onHiresFail(hid: Long, err: String) {
        synchronized(lock) {
            hiresErr[hid] = err
            while (hiresErr.size > 4) hiresErr.remove(hiresErr.keys.first())
            hiresFailCount++
            lock.notifyAll()
        }
    }

    /** 等 hid 这张高清：到了 / 眼镜报失败 / 超时。 */
    fun awaitHires(hid: Long, waitMs: Long): HiresResult {
        val deadline = clock() + waitMs.coerceAtLeast(0)
        synchronized(lock) {
            while (true) {
                hires[hid]?.let { return HiresResult.Ok(it) }
                hiresErr[hid]?.let { return HiresResult.Fail(it) }
                val left = deadline - clock()
                if (left <= 0) return HiresResult.Timeout
                lock.wait(left)
            }
        }
    }

    fun statsJson(): JSONObject {
        val f = latest
        val now = clock()
        val rx = synchronized(lock) { recentRx.toList() }
        val rate = if (rx.size >= 2) Math.round((rx.size - 1) * 10000.0 / (rx.last() - rx.first()).coerceAtLeast(1)) / 10.0 else 0.0
        return JSONObject()
            .put("seq", seq).put("epoch", epoch)
            .put("complete", asm.complete).put("incomplete", asm.incomplete).put("crc_bad", asm.crcBad)
            .put("dup_chunks", asm.dupChunks).put("bad_chunks", asm.badChunks).put("no_binary", noBinary)
            .put("chunks", chunks).put("bytes", bytes).put("last_xfer_ms", lastXferMs)
            .put("frames_per_s_recent", rate)
            .put("hires", hiresCount).put("hires_fail", hiresFailCount)
            .put("last", if (f == null) JSONObject.NULL else JSONObject().put("seq", f.seq).put("bytes", f.jpeg.size)
                .put("rx_age_ms", now - f.rxAt).put("glass_ts", f.glassTs).put("why", f.meta.optString("why"))
                .put("w", f.meta.optInt("w")).put("h", f.meta.optInt("h")).put("diff", f.meta.optDouble("diff", -1.0)))
    }
}
