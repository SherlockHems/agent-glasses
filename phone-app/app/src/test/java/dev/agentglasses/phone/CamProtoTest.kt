package dev.agentglasses.phone

import dev.agentglasses.proto.CamProto
import org.json.JSONObject
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/** 0.7.4 / GlassEar 0.5.3 连续取帧：共用纯逻辑（变化检测、转正、上传闸门、退避、拼帧）+ 手机拼帧 / 长轮询 / 高清 / 持有者参数合并。 */
class CamProtoTest {

    private fun gray(w: Int, h: Int, f: (Int, Int) -> Int) = ByteArray(w * h) { i -> f(i % w, i / w).coerceIn(0, 255).toByte() }

    // ---------------------------------------------------------------- 变化检测

    @Test fun thumbSameImageZeroDiff() {
        val a = gray(640, 480) { x, y -> (x + y) % 256 }
        assertEquals(0.0, CamProto.diff(CamProto.thumb(a, 640, 480), CamProto.thumb(a, 640, 480)), 1e-9)
    }

    @Test fun thumbBrightnessShiftInvariant() {
        // 减均值除标准差：整体亮一点（自动曝光抖一下）不算画面变了
        val a = gray(640, 480) { x, y -> 40 + (x / 20 + y / 15) * 3 }
        val b = gray(640, 480) { x, y -> 60 + (x / 20 + y / 15) * 3 }
        assertTrue(CamProto.diff(CamProto.thumb(a, 640, 480), CamProto.thumb(b, 640, 480)) < 0.01)
    }

    @Test fun thumbSceneChangeLarge() {
        val a = gray(640, 480) { x, _ -> if (x < 320) 30 else 220 }
        val b = gray(640, 480) { _, y -> if (y < 240) 30 else 220 }
        assertTrue(CamProto.diff(CamProto.thumb(a, 640, 480), CamProto.thumb(b, 640, 480)) > 0.5)
    }

    @Test fun thumbRespectsRowStride() {
        val w = 64; val h = 48; val stride = 80
        val packed = gray(w, h) { x, y -> x * 3 + y }
        val padded = ByteArray(stride * h) { 0 }
        for (r in 0 until h) System.arraycopy(packed, r * w, padded, r * stride, w)
        for (r in 0 until h) for (c in w until stride) padded[r * stride + c] = 255.toByte()   // 行尾填充是垃圾
        assertEquals(0.0, CamProto.diff(CamProto.thumb(packed, w, h), CamProto.thumb(padded, w, h, stride)), 1e-9)
    }

    @Test fun thumbMatchesPythonAlgorithm() {
        // 同 brain/core/walk.py thumb()：格子平均 → 减均值 → 除 (std + 8)；均匀图 = 全 0
        val t = CamProto.thumb(gray(64, 64) { _, _ -> 100 }, 64, 64)
        assertEquals(32 * 32, t.size)
        assertTrue(t.all { it == 0f })
        // 两格图：左半 0 右半 200 → 均值 100，std 100 → (±100)/108
        val t2 = CamProto.thumb(gray(64, 64) { x, _ -> if (x < 32) 0 else 200 }, 64, 64)
        assertEquals(-100f / 108f, t2[0], 1e-4f)
        assertEquals(100f / 108f, t2[31], 1e-4f)
    }

    @Test fun diffNullOrMismatch() {
        assertEquals(-1.0, CamProto.diff(null, FloatArray(4)), 0.0)
        assertEquals(-1.0, CamProto.diff(FloatArray(3), FloatArray(4)), 0.0)
    }

    // ---------------------------------------------------------------- 转正

    @Test fun rotateSizes() {
        assertEquals(Pair(480, 640), CamProto.rotatedSize(640, 480, 270))
        assertEquals(Pair(640, 480), CamProto.rotatedSize(640, 480, 180))
        assertEquals(270, CamProto.autoRot(270, false))
        assertEquals(90, CamProto.autoRot(270, true))
        assertEquals(90, CamProto.norm(-270))
    }

    @Test fun rotate270And90Pixels() {
        // 4×2：Y = 0..7（行优先）；色度 2×1：U=[10,11] V=[20,21]
        val y = ByteArray(8) { it.toByte() }
        val u = byteArrayOf(10, 11); val v = byteArrayOf(20, 21)
        // 顺时针 270（= 逆时针 90）：输出 2×4，左上 = 源右上
        val r270 = CamProto.toNv21Rotated(y, u, v, 4, 2, 270)
        assertArrayEquals(byteArrayOf(3, 7, 2, 6, 1, 5, 0, 4), r270.copyOfRange(0, 8))
        assertArrayEquals(byteArrayOf(21, 11, 20, 10), r270.copyOfRange(8, 12))   // 色度 1×2：先源右（V=21,U=11）再源左
        // 顺时针 90：输出左上 = 源左下
        val r90 = CamProto.toNv21Rotated(y, u, v, 4, 2, 90)
        assertArrayEquals(byteArrayOf(4, 0, 5, 1, 6, 2, 7, 3), r90.copyOfRange(0, 8))
        assertArrayEquals(byteArrayOf(20, 10, 21, 11), r90.copyOfRange(8, 12))
        val r0 = CamProto.toNv21Rotated(y, u, v, 4, 2, 0)
        assertArrayEquals(y, r0.copyOfRange(0, 8))
        assertArrayEquals(byteArrayOf(20, 10, 21, 11), r0.copyOfRange(8, 12))
        val r180 = CamProto.toNv21Rotated(y, u, v, 4, 2, 180)
        assertArrayEquals(byteArrayOf(7, 6, 5, 4, 3, 2, 1, 0), r180.copyOfRange(0, 8))
    }

    // ---------------------------------------------------------------- 上传闸门

    private fun gate(kbps: Int = 0, still: Long = 0, play: Long = 0) =
        CamProto.Gate(CamProto.GateCfg(fps = 1.0, thr = 0.15, keepMs = 5000, kbps = kbps, stillMs = still, playDeferMs = play))

    @Test fun gateFirstChangeKeep() {
        val g = gate()
        assertEquals("first", g.decide(0, -1.0, false, -1, false)); g.onSent(0, 20_000)
        assertNull(g.decide(250, 0.05, false, -1, false)); assertEquals("same", g.lastSkip)
        assertNull(g.decide(500, 0.5, false, -1, false)); assertEquals("gap", g.lastSkip)          // 变了但不到 1 秒
        assertEquals("change", g.decide(1000, 0.5, false, -1, false)); g.onSent(1000, 20_000)
        assertNull(g.decide(5750, 0.01, false, -1, false))
        assertEquals("keep", g.decide(6000, 0.01, false, -1, false)); g.onSent(6000, 20_000)       // 保活：5 秒没传
        assertEquals("force", g.decide(6300, 0.0, true, -1, false))                                // 大脑要一张：不管变没变
    }

    @Test fun gateForceMinGap() {
        val g = gate()
        g.decide(0, -1.0, false, -1, false); g.onSent(0, 20_000)
        assertNull(g.decide(100, 0.0, true, -1, false))          // 300ms 内连点不算
        assertEquals("force", g.decide(300, 0.0, true, -1, false))
    }

    @Test fun gateByteBudget() {
        // 200 kbps = 25 KB/s，桶深 2 秒 = 50 KB；40 KB 一帧、每秒都变 → 实际只能约 0.6 帧/秒
        val g = gate(kbps = 200)
        assertEquals("first", g.decide(0, -1.0, false, -1, false)); g.onSent(0, 40_000)          // 首帧不看预算，桶剩 10 KB
        assertNull(g.decide(1000, 0.9, false, -1, false)); assertEquals("budget", g.lastSkip)    // 回到 35 KB < 40 KB
        assertEquals("change", g.decide(2000, 0.9, false, -1, false)); g.onSent(2000, 40_000)    // 回满 50 KB
        assertNull(g.decide(3000, 0.9, false, -1, false))
    }

    @Test fun gateWaitsForStillHead() {
        val g = gate(still = 250)
        g.decide(0, -1.0, false, -1, false); g.onSent(0, 20_000)
        assertNull(g.decide(2000, 0.8, false, 50, false)); assertEquals("motion", g.lastSkip)      // 还在转头
        assertEquals("change", g.decide(2250, 0.8, false, 300, false))                              // 头稳了
        g.onSent(2250, 20_000)
        assertNull(g.decide(4000, 0.8, false, 0, false))
        assertEquals("change", g.decide(5000, 0.8, false, 0, false))                                // 等满 1 秒照传
    }

    @Test fun gateDefersWhilePlaying() {
        val g = gate(play = 3000)
        g.decide(0, -1.0, false, -1, false); g.onSent(0, 20_000)
        assertNull(g.decide(2000, 0.8, false, -1, true)); assertEquals("play", g.lastSkip)
        assertNull(g.decide(4000, 0.8, false, -1, true))
        assertEquals("change", g.decide(5000, 0.8, false, -1, true))                                // 最多让 3 秒
        assertEquals("force", gate(play = 3000).decide(0, -1.0, true, -1, true))                    // 点名要的不让
    }

    @Test fun gateChargeDoesNotResetKeep() {
        val g = gate(kbps = 200)
        g.decide(0, -1.0, false, -1, false); g.onSent(0, 20_000)
        g.charge(1000, 300_000)                                                                      // 一张 300 KB 高清：欠账封顶 -50 KB
        assertEquals(0L, g.lastSentAt)                                                               // 不动保活计时
        assertNull(g.decide(2000, 0.9, false, -1, false)); assertEquals("budget", g.lastSkip)        // 欠着账：变了也先等
        assertEquals("keep", g.decide(5000, 0.0, false, -1, false))                                  // 4 秒后预算回正，保活照传
    }

    @Test fun backoffSteps() {
        val b = CamProto.Backoff()
        assertEquals(listOf(2000L, 5000L, 10000L, 30000L, 30000L), (1..5).map { b.next() })
        b.reset(); assertEquals(2000L, b.next())
    }

    // ---------------------------------------------------------------- 拼帧

    private fun chunks(data: ByteArray, size: Int): List<ByteArray> = (0 until CamProto.chunkCount(data.size, size)).map {
        data.copyOfRange(it * size, minOf(data.size, (it + 1) * size))
    }

    @Test fun assemblerInOrderAndShuffled() {
        val data = ByteArray(20_000) { (it * 7).toByte() }
        val crc = CamProto.crc32(data)
        val a = CamProto.Assembler()
        val cs = chunks(data, 8192)
        assertEquals(3, cs.size)
        assertNull(a.add(1, 2, 3, data.size, crc, cs[2]))
        assertNull(a.add(1, 0, 3, data.size, crc, cs[0]))
        assertNull(a.add(1, 0, 3, data.size, crc, cs[0]))          // 重复块
        val d = a.add(1, 1, 3, data.size, crc, cs[1])
        assertNotNull(d); assertArrayEquals(data, d!!.jpeg)
        assertEquals(1L, a.complete); assertEquals(1L, a.dupChunks)
    }

    @Test fun assemblerDropsIncompleteAndBadCrc() {
        val data = ByteArray(10_000) { it.toByte() }
        val cs = chunks(data, 4096)
        val a = CamProto.Assembler()
        a.add(1, 0, cs.size, data.size, CamProto.crc32(data), cs[0])
        val d2 = (0 until cs.size).map { a.add(2, it, cs.size, data.size, CamProto.crc32(data), cs[it]) }.last()   // 新帧顶掉半截的
        assertNotNull(d2); assertEquals(1L, a.incomplete)
        val bad = (0 until cs.size).map { a.add(3, it, cs.size, data.size, 12345L, cs[it]) }.last()
        assertNull(bad); assertEquals(1L, a.crcBad)
        assertNull(a.add(4, 0, 1, 1, -1, null)); assertEquals(1L, a.badChunks)
    }

    // ---------------------------------------------------------------- 手机 CamFrames

    private fun feed(cf: CamFrames, fid: Long, data: ByteArray, meta: JSONObject = JSONObject()): Boolean {
        val cs = chunks(data, 8192)
        var done = false
        for ((i, c) in cs.withIndex()) {
            val j = JSONObject().put("t", "cam_frame").put("fid", fid).put("i", i).put("n", cs.size).put("bytes", data.size).put("crc", CamProto.crc32(data))
            if (i == 0) { val it = meta.keys(); while (it.hasNext()) { val k = it.next(); j.put(k, meta.opt(k)) } }
            done = cf.onChunk(j, c)
        }
        return done
    }

    @Test fun camFramesLatestAndLongPoll() {
        val cf = CamFrames()
        assertNull(cf.await(-1, 0))
        assertTrue(feed(cf, 7, ByteArray(30_000) { 1 }, JSONObject().put("ts", 111).put("w", 480).put("h", 640).put("why", "first")))
        val f = cf.await(-1, 0)!!
        assertEquals(1L, f.seq); assertEquals(111L, f.glassTs); assertEquals("first", f.meta.optString("why")); assertEquals(480, f.meta.optInt("w"))
        assertNull(cf.await(1, 50))                                   // 没有比 1 新的：等 50ms 回 null
        // 长轮询：另一个线程 150ms 后送一帧，await 应该在它到时就回
        Thread { Thread.sleep(150); feed(cf, 8, ByteArray(5000) { 2 }, JSONObject().put("why", "change")) }.start()
        val t0 = System.currentTimeMillis()
        val f2 = cf.await(1, 3000)
        val waited = System.currentTimeMillis() - t0
        assertNotNull(f2); assertEquals(2L, f2!!.seq)
        assertTrue("等了 $waited ms", waited in 100..1500)
        assertEquals(2L, cf.statsJson().optLong("complete"))
    }

    @Test fun camFramesHiresSeparate() {
        val cf = CamFrames()
        feed(cf, 1, ByteArray(3000) { 1 }, JSONObject().put("why", "first"))
        Thread { Thread.sleep(100); feed(cf, 2, ByteArray(200_000) { 3 }, JSONObject().put("why", "hires").put("hid", 42).put("w", 1080).put("h", 1920)) }.start()
        val r = cf.awaitHires(42, 3000)
        assertTrue(r is CamFrames.HiresResult.Ok)
        val hf = (r as CamFrames.HiresResult.Ok).f
        assertEquals(200_000, hf.jpeg.size); assertEquals(1080, hf.meta.optInt("w"))
        assertEquals(1L, cf.seq)                                       // 高清不顶掉小图
        assertEquals(3000, cf.await(-1, 0)!!.jpeg.size)
        cf.onHiresFail(43, "capture_failed reason=0")
        val r2 = cf.awaitHires(43, 1000)
        assertTrue(r2 is CamFrames.HiresResult.Fail); assertEquals("capture_failed reason=0", (r2 as CamFrames.HiresResult.Fail).err)
        assertTrue(cf.awaitHires(44, 50) is CamFrames.HiresResult.Timeout)
    }

    // ---------------------------------------------------------------- 持有者参数合并

    @Test fun holderMergeRules() {
        val walk = JSONObject().put("fps", 1).put("w", 640).put("h", 480).put("q", 60).put("thr", 0.15).put("keep_s", 5).put("rot", "auto")
        val scene = JSONObject().put("fps", 0.5).put("q", 70).put("thr", 0.2).put("keep_s", 3).put("hi_ready", true).put("rot", "270")
        val m = GlassService.CamMerge.merge(listOf(walk, scene))
        assertEquals(1.0, m.getDouble("fps"), 0.0)        // 取大
        assertEquals(70, m.getInt("q"))
        assertEquals(0.15, m.getDouble("thr"), 0.0)       // 取小
        assertEquals(3, m.getInt("keep_s"))
        assertEquals(true, m.getBoolean("hi_ready"))      // 任一为真
        assertEquals("270", m.getString("rot"))           // 其余：后登记的
        assertEquals(640, m.getInt("w"))
        assertTrue(GlassService.CamMerge.merge(emptyList()).length() == 0)
    }
}
