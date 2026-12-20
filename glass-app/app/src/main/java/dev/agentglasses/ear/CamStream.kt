package dev.agentglasses.ear

import android.annotation.SuppressLint
import android.content.Context
import android.content.pm.PackageManager
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.ImageFormat
import android.graphics.Matrix
import android.graphics.Rect
import android.graphics.YuvImage
import android.hardware.camera2.CameraAccessException
import android.hardware.camera2.CameraCaptureSession
import android.hardware.camera2.CameraCharacteristics
import android.hardware.camera2.CameraDevice
import android.hardware.camera2.CameraManager
import android.hardware.camera2.CaptureFailure
import android.hardware.camera2.CaptureRequest
import android.hardware.camera2.CaptureResult
import android.hardware.camera2.TotalCaptureResult
import android.media.Image
import android.media.ImageReader
import android.os.Handler
import android.os.HandlerThread
import android.os.SystemClock
import android.util.Log
import android.util.Range
import android.util.Size
import android.graphics.SurfaceTexture
import android.view.Surface
import dev.agentglasses.proto.CamProto
import org.json.JSONArray
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.util.concurrent.CountDownLatch
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

/**
 * 0.5.3 连续取帧：GlassEar 自己开摄像头（Camera2 + ImageReader 收 YUV 预览帧，不调拍照接口 → 没有快门声、
 * 不弹缩略图），挑着把 JPEG 小图经现有上行通道（Link.send：Caps["json", JSON, 二进制]，同录音块的写法）传给手机。
 *
 * 手机指令 {"cmd":"cam", ...}（GlassPhone 0.7.4 的 POST /ear/cam 转来）：
 *   on=true|false 开 / 关；kick=true 下一帧立刻传（大脑「看一眼」）；其余是参数（只给要改的）：
 *   fps 每秒最多传几帧（1）· w / h 相机输出尺寸（640×480，挑支持的里最接近的）· q JPEG 质量（60）· thr 变化门槛（0.15）·
 *   keep_s 保活间隔（5）· kbps 平均上传码率上限（200，0 = 不限）· rot 转正角度 auto|0|90|180|270（auto = 按传感器朝向，眼镜 270）·
 *   check_ms 多久看一帧（250）· still_ms / still_wait_ms 转头时等头稳（250 / 1000）· play_defer_ms 朗读音频下行时让路（3000）·
 *   chunk 每块字节（8192）· chunk_gap_ms 块间隔（8）· max_kb 一帧超过就降质量重压（60）· ae_fps 相机帧率上限（15）· camera 指定相机 id ·
 *   holders 当前持有者名单（手机按 owner 引用计数后下发，只做展示）·
 *   hi_ready=true 会话里常备一路高清 JPEG 输出（场景模式这类会频繁要高清时用；不常备的话第一次要高清要重开一次会话，约多 0.5 秒）·
 *   hi_w / hi_h / hi_q 高清尺寸与质量（1920×1080 / 80，传感器方向的宽高，转正后是 1080×1920 竖图，同手机 SDK 拍照）
 *   hires={...}（或 true）+ hid：按需取一张高清帧（见 [requestHires]）
 *
 * 上行：
 *   {"t":"cam_frame","fid","i","n","bytes","crc"} + 二进制块；第 0 块另带 ts（拍到的墙钟毫秒）、w / h（转正后）、q、why（first|change|keep|force）、
 *   diff、enc_ms、rot、src_w / src_h
 *   {"t":"cam_state", ...状态} 状态或原因变了立刻发；心跳 hb.cam 带精简版
 *   高清帧也走 cam_frame（why=hires，带 hid）；取不到发 {"t":"cam_hires","hid","ok":false,"err"}
 *
 * 高清帧做法：同一个相机会话里第二路 ImageReader（JPEG 格式），大脑要的时候发一次 capture（TEMPLATE_STILL_CAPTURE，只这一张）。
 *   「YUV 预览 + JPEG 最大尺寸」是安卓对所有硬件级别（含 LEGACY）都保证能同时开的组合。Camera2 自己从来不放快门声（快门声是
 *   应用自己调 MediaActionSound 放的），系统弹缩略图是 Rokid 系统相机服务替手机 SDK 拍照时干的，这条路都不经过它。
 *
 * 状态 state：off（没要）/ paused_bg（要了但界面不在前台——安卓后台不许开相机，回前台自动恢复）/ no_perm / starting / running /
 *   waiting_retry（开不了或被系统抢走：系统替手机 SDK 拍照会占相机约 30 秒；按 2、5、10、30 秒退避重试，系统一放相机就提前重试）
 *
 * 0.5.5 录像：[setRec] 给一路录像输出（GL 的 SurfaceTexture），相机会话多带这一路；录像算一个相机使用者（眼镜本地，
 *   不走手机持有者计数）：手机关取帧（on=false）时只要还在录，相机照开、只是不再上传小图；录像时 AE 帧率上限提到录像帧率、请求用 TEMPLATE_RECORD。
 *   取帧、高清照常（高清那一拍也带上录像输出，视频不卡）。
 *
 * 前台服务没加 camera 类型：只在界面前台取帧，用不到；而且安卓 14 上 startForeground 带 camera
 * 类型时若相机权限不在会抛异常，连带麦克风保活一起起不来。
 */
class CamStream(
    private val ctx: Context,
    private val send: (JSONObject, ByteArray?) -> Int,
    private val note: (String) -> Unit,
    /** 头稳了多久（毫秒，-1 = 不知道），转头检测给 */
    private val stillMs: () -> Long,
    /** 手机正在往眼镜推朗读音频 */
    private val playing: () -> Boolean,
    /** 眼镜 ↔ 手机链路连着 */
    private val linkUp: () -> Boolean,
) {
    private val ht = HandlerThread("glassear-cam").apply { start() }
    private val h = Handler(ht.looper)
    private val up = Executors.newSingleThreadExecutor { r -> Thread(r, "glassear-cam-up").apply { isDaemon = true } }
    private val cm by lazy { ctx.getSystemService(Context.CAMERA_SERVICE) as CameraManager }

    // ---- 参数（手机下发）
    @Volatile var reqW = 640; private set
    @Volatile var reqH = 480; private set
    @Volatile var q = 60; private set
    @Volatile var rotCfg = "auto"; private set
    @Volatile var checkMs = 250L; private set
    @Volatile var chunk = 8192; private set
    @Volatile var chunkGapMs = 8L; private set
    @Volatile var maxBytes = 60 * 1024; private set
    @Volatile var aeFps = 15; private set
    @Volatile var camPref = ""; private set
    @Volatile var hiW = 1920; private set
    @Volatile var hiH = 1080; private set
    @Volatile var hiQ = 80; private set
    @Volatile var hiReady = false; private set
    /** 不常备高清时：最后一次要高清后这么久没人再要，就把高清那路撤掉（重开一次会话，省得一直按高分辨率出图耗电） */
    @Volatile var hiKeepMs = 60_000L; private set
    @Volatile var holders: List<String> = emptyList(); private set
    val gate = CamProto.Gate()
    private val backoff = CamProto.Backoff()

    // ---- 状态（只在 cam 线程上改）
    @Volatile var want = false; private set
    @Volatile var fg = false; private set
    @Volatile var state = "off"; private set
    @Volatile var reason = ""; private set
    @Volatile private var stateSince = SystemClock.elapsedRealtime()
    private var gen = 0
    private var dev: CameraDevice? = null
    private var session: CameraCaptureSession? = null
    private var reader: ImageReader? = null
    private var opening = false
    @Volatile var camId: String? = null; private set
    @Volatile private var size: Size? = null
    @Volatile private var orient = -1
    @Volatile private var front = false
    @Volatile private var aeRange: String? = null
    private var lastAttemptAt = 0L
    private var nextRetryAt = 0L
    private var runningSince = 0L
    private var lastImageAt = 0L
    private var lastCheckAt = 0L
    private var linkDownSince = 0L
    private var othersHold = false
    @Volatile private var forcePending = false
    @Volatile private var uploading = false
    private var lastSentThumb: FloatArray? = null
    private var yRaw = ByteArray(0)
    private var cRaw = ByteArray(0)
    // ---- 高清（cam 线程上改）
    private class Hires(val hid: Long, val w: Int, val h: Int, val q: Int, val at: Long)
    private var hiReader: ImageReader? = null
    @Volatile private var hiSize: Size? = null
    @Volatile private var jpegMax: String? = null
    private var pendingHires: Hires? = null
    private var hiInFlight: Hires? = null
    private var lastHiresAt = 0L
    @Volatile private var hiresOk = 0L
    @Volatile private var hiresFail = 0L
    @Volatile private var lastHiresErr = ""
    @Volatile private var lastHiresMs = 0L
    @Volatile private var lastHiresBytes = 0
    @Volatile private var lastHiresRot = ""

    // ---- 统计
    @Volatile var fid = 0L; private set
    @Volatile private var opens = 0
    @Volatile private var openFails = 0
    @Volatile private var preempted = 0
    @Volatile private var sensorFrames = 0L
    @Volatile private var seen = 0L
    @Volatile private var sent = 0L
    @Volatile private var sendFail = 0L
    @Volatile private var bytesSent = 0L
    @Volatile private var lastBytes = 0
    @Volatile private var lastWhy = ""
    @Volatile private var lastDiff = -1.0
    @Volatile private var lastEncMs = 0L
    @Volatile private var lastSendMs = 0L
    @Volatile private var lastFrameWall = 0L
    @Volatile private var lastQ = 0
    private val skips = HashMap<String, Long>()
    private var lastReported = ""
    @Volatile private var closedForever = false

    /** 0.5.5 录像输出：相机会话多带的一路（GL 的 SurfaceTexture）。null = 不录 */
    class RecOut(val surface: Surface, val w: Int, val h: Int, val fps: Int)
    @Volatile var recOut: RecOut? = null; private set

    private val availCb = object : CameraManager.AvailabilityCallback() {
        override fun onCameraUnavailable(id: String) {
            if (id == camId && dev == null && !opening) othersHold = true
        }
        override fun onCameraAvailable(id: String) {
            // 别人（系统拍照）放开相机了：等着重试的话提前试（至少隔 1 秒，防自己关相机触发的回调打转）
            if (id != camId || state != "waiting_retry" || !othersHold) return
            othersHold = false
            if (SystemClock.elapsedRealtime() - lastAttemptAt < 1000) return
            h.removeCallbacks(retryRun)
            h.postDelayed(retryRun, 300)
            Log.i(TAG, "cam：相机 $id 空出来了，300ms 后提前重试")
        }
    }
    private var availRegistered = false

    private val retryRun = Runnable { if (desired() && state == "waiting_retry") openNow("retry") }
    private val openTimeout = Runnable { if (opening) fail("open_timeout（6 秒没打开）") }
    private val hiresTimeout = Runnable { hiInFlight?.let { hiresDone(it, false, "hires_timeout（6 秒没出 JPEG）") } }
    private val watchRun = object : Runnable {
        override fun run() {
            if (closedForever) return
            watch()
            if (want || recOut != null) h.postDelayed(this, 1000)
        }
    }

    fun hasPerm(): Boolean = ctx.checkSelfPermission(android.Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED

    private fun desired() = (want || recOut != null) && fg && hasPerm() && !closedForever

    /** 在 cam 线程上跑 block 并最多等 waitMs（给指令回执拿到新状态）。 */
    private fun onCam(waitMs: Long = 400, block: () -> Unit) {
        if (Thread.currentThread() === ht) { block(); return }
        val l = CountDownLatch(1)
        h.post { try { block() } finally { l.countDown() } }
        runCatching { l.await(waitMs, TimeUnit.MILLISECONDS) }
    }

    // ------------------------------------------------------------------ 对外

    /** 参数默认值。手机发 full=true（整份合并参数）时，没给的键一律回到这里 —— 某个持有者释放后它要的参数不会粘在眼镜上。 */
    private val defaults: JSONObject get() = JSONObject()
        .put("w", 640).put("h", 480).put("q", 60).put("check_ms", 250).put("chunk", 8192).put("chunk_gap_ms", 8).put("max_kb", 60)
        .put("ae_fps", 15).put("rot", "auto").put("camera", "").put("hi_q", 80).put("hi_keep_s", 60).put("hi_w", 1920).put("hi_h", 1080)
        .put("hi_ready", false).put("holders", JSONArray()).put("fps", 1.0).put("thr", 0.15).put("keep_s", 5).put("kbps", 200)
        .put("still_ms", 250).put("still_wait_ms", 1000).put("play_defer_ms", 3000)

    /** 手机 {"cmd":"cam"}：改参数 / 开关 / kick。返回当前状态（回执用）。full=true：没给的参数回默认。 */
    fun command(j0: JSONObject): JSONObject {
        val j = if (j0.optBoolean("full", false)) defaults.also { d -> val it = j0.keys(); while (it.hasNext()) { val k = it.next(); d.put(k, j0.opt(k)) } } else j0
        var reopen = false
        fun i(k: String, lo: Int, hi: Int, cur: Int) = if (j.has(k)) j.optInt(k, cur).coerceIn(lo, hi) else cur
        fun l(k: String, lo: Long, hi: Long, cur: Long) = if (j.has(k)) j.optLong(k, cur).coerceIn(lo, hi) else cur
        val nw = i("w", 160, 1920, reqW); val nh = i("h", 120, 1920, reqH)
        if (nw != reqW || nh != reqH) { reqW = nw; reqH = nh; reopen = true }
        q = i("q", 20, 95, q)
        checkMs = l("check_ms", 100, 2000, checkMs)
        chunk = i("chunk", 1024, 32768, chunk)
        chunkGapMs = l("chunk_gap_ms", 0, 200, chunkGapMs)
        maxBytes = i("max_kb", 10, 300, maxBytes / 1024) * 1024
        i("ae_fps", 0, 60, aeFps).let { if (it != aeFps) { aeFps = it; reopen = true } }
        if (j.has("rot")) j.optString("rot", "auto").lowercase().let { r ->
            rotCfg = if (r == "auto" || r.toIntOrNull() in listOf(0, 90, 180, 270)) r else rotCfg
        }
        if (j.has("camera")) j.optString("camera", "").let { if (it != camPref) { camPref = it; reopen = true } }
        hiQ = i("hi_q", 20, 98, hiQ)
        hiKeepMs = l("hi_keep_s", 5, 3600, hiKeepMs / 1000) * 1000
        val nhw = i("hi_w", 320, 8000, hiW); val nhh = i("hi_h", 240, 8000, hiH)
        if (nhw != hiW || nhh != hiH) { hiW = nhw; hiH = nhh; if (hiReader != null) reopen = true }
        if (j.has("hi_ready")) j.optBoolean("hi_ready", false).let { if (it != hiReady) { hiReady = it; if (it && hiReader == null) reopen = true } }
        j.optJSONArray("holders")?.let { a -> holders = (0 until a.length()).map { a.optString(it) }.filter { it.isNotBlank() } }
        val g = gate.cfg
        gate.cfg = g.copy(
            fps = if (j.has("fps")) j.optDouble("fps", g.fps).coerceIn(0.05, 10.0) else g.fps,
            thr = if (j.has("thr")) j.optDouble("thr", g.thr).coerceIn(0.0, 3.0) else g.thr,
            keepMs = if (j.has("keep_s")) Math.round(j.optDouble("keep_s", g.keepMs / 1000.0).coerceIn(0.5, 120.0) * 1000) else g.keepMs,
            kbps = i("kbps", 0, 5000, g.kbps),
            stillMs = l("still_ms", 0, 5000, g.stillMs),
            stillWaitMs = l("still_wait_ms", 0, 5000, g.stillWaitMs),
            playDeferMs = l("play_defer_ms", 0, 20000, g.playDeferMs),
        )
        if (j.optBoolean("kick", false)) forcePending = true
        val on = if (j.has("on")) j.optBoolean("on", false) else null
        onCam {
            if (on != null && on != want) {
                want = on
                if (on) { backoff.reset(); gate.reset(); lastSentThumb = null; h.removeCallbacks(watchRun); h.post(watchRun); linkDownSince = 0L }
            }
            if (reopen && (dev != null || opening)) { closeCam(); backoff.reset(); sync("参数要重开相机") }
            else sync(if (on == true) "cam on" else if (on == false) "cam off" else "cam cfg")
        }
        return statusJson()
    }

    /**
     * 按需取一张高清帧（手机 GET /ear/frame?hires=1 转来 {"cmd":"cam","hires":{w,h,q},"hid":N}）。相机得开着（running / starting）。
     * 返回 null = 接下了（JPEG 稍后走 cam_frame why=hires，失败发 cam_hires ok=false）；否则返回拒绝原因。
     * 会话里没有这个尺寸的高清那路：先重开一次会话（加上高清输出）再拍，多约 0.5 秒。
     */
    fun requestHires(j: JSONObject): String? {
        val o = j.optJSONObject("hires") ?: JSONObject()
        val w = o.optInt("w", j.optInt("hi_w", hiW)).coerceIn(320, 8000)
        val hh = o.optInt("h", j.optInt("hi_h", hiH)).coerceIn(240, 8000)
        val qq = o.optInt("q", j.optInt("hi_q", hiQ)).coerceIn(20, 98)
        val hid = j.optLong("hid", System.currentTimeMillis())
        var err: String? = null
        onCam {
            err = when {
                !want -> "cam_off（相机没开：先 POST /ear/cam?on=1）"
                state != "running" && state != "starting" -> "cam_${state}（$reason）"
                pendingHires != null || hiInFlight != null -> "hires_busy（上一张高清还没出完）"
                else -> null
            }
            if (err != null) return@onCam
            val req = Hires(hid, w, hh, qq, SystemClock.elapsedRealtime())
            pendingHires = req
            val cur = hiSize
            val fits = hiReader != null && cur != null && nearestJpeg(w, hh)?.let { it.width == cur.width && it.height == cur.height } == true
            if (fits && state == "running") doHires()
            else if (!fits) {
                // 会话里没有合适的高清输出：重开一次会话把它加上（session 建好后 startSession 里接着拍）
                if (w != hiW || hh != hiH) { hiW = w; hiH = hh }
                closeCam()
                openNow("高清帧要重开会话")
            }   // fits 但还在 starting：等 session 建好自动拍
        }
        return err
    }

    /** 界面前台 / 后台（Core.resumed 变了调）。 */
    fun setForeground(v: Boolean) {
        h.post {
            if (fg == v) return@post
            fg = v
            if (v && state == "waiting_retry") { h.removeCallbacks(retryRun) }
            sync(if (v) "回前台" else "转后台")
        }
    }

    /** 进程退出：关相机、停线程。 */
    fun shutdown() {
        onCam(800) {
            want = false
            closeCam()
            setState("off", "shutdown")
            closedForever = true
        }
        runCatching { up.shutdownNow() }
        ht.quitSafely()
    }

    /**
     * 0.5.5 录像：挂上 / 撤掉录像输出。相机开着就重开一次会话（多带 / 去掉这一路），没开就按需打开。
     * 返回当前状态（state / reason）。
     */
    fun setRec(out: RecOut?): JSONObject {
        onCam(1000) {
            if (out === recOut) return@onCam
            recOut = out
            if (out != null) recSensorReset()
            if (out != null) { backoff.reset(); h.removeCallbacks(watchRun); h.post(watchRun) }
            val d = dev
            if (d != null && !opening && session != null && reader != null && desired()) {
                // 相机开着：同一个设备上重建会话（加 / 去录像那一路），不关设备。
                // 真机：关设备后立刻重开、带录像输出时整条请求不出帧（no_frames），重建会话没这个问题
                pickedRange = pickRange(aeRangesAll); aeRange = pickedRange?.let { "${it.lower}-${it.upper}" }
                runCatching { session?.stopRepeating() }
                session = null
                setState("starting", if (out != null) "录像开始：重建会话" else "录像结束：重建会话")
                h.postDelayed(openTimeout, 6000)
                opening = true
                startSession(d, gen)
            } else {
                if (dev != null || opening) { closeCam(); backoff.reset() }
                sync(if (out != null) "录像开始" else "录像结束")
            }
        }
        return statusJson()
    }

    /** 录像用的相机尺寸（SurfaceTexture 输出里最接近 w×h 的，同宽高比优先）、转正角度、时间戳时基。 */
    fun recPlan(w: Int, hh: Int): JSONObject {
        val o = JSONObject()
        try {
            val id = pickCamera() ?: return o.put("err", "没有相机")
            val ch = cm.getCameraCharacteristics(id)
            val or = ch.get(CameraCharacteristics.SENSOR_ORIENTATION) ?: 0
            val fr = ch.get(CameraCharacteristics.LENS_FACING) == CameraCharacteristics.LENS_FACING_FRONT
            val map = ch.get(CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP)
            val sizes = map?.getOutputSizes(SurfaceTexture::class.java)?.toList() ?: emptyList()
            val ar = w.toDouble() / hh
            val pick = (sizes.filter { Math.abs(it.width.toDouble() / it.height - ar) < 0.02 }.ifEmpty { sizes })
                .minByOrNull { Math.abs(it.width.toLong() * it.height - w.toLong() * hh) + Math.abs(it.width - w) }
            val rot = when (val r = rotCfg) { "auto" -> CamProto.autoRot(or, fr); else -> CamProto.norm(r.toIntOrNull() ?: 0) }
            val ranges = ch.get(CameraCharacteristics.CONTROL_AE_AVAILABLE_TARGET_FPS_RANGES)?.map { "${it.lower}-${it.upper}" } ?: emptyList()
            o.put("camera", id).put("orient", or).put("rot", rot)
                .put("w", pick?.width ?: 0).put("h", pick?.height ?: 0)
                .put("ts_realtime", ch.get(CameraCharacteristics.SENSOR_INFO_TIMESTAMP_SOURCE) == CameraCharacteristics.SENSOR_INFO_TIMESTAMP_SOURCE_REALTIME)
                .put("hw_level", ch.get(CameraCharacteristics.INFO_SUPPORTED_HARDWARE_LEVEL) ?: -1)
                .put("fps_ranges", JSONArray(ranges))
                .put("st_sizes", JSONArray(sizes.take(24).map { "${it.width}x${it.height}" }))
            if (pick == null) o.put("err", "相机没有 SurfaceTexture 输出尺寸")
        } catch (t: Throwable) { o.put("err", "${t.javaClass.simpleName}: ${t.message}") }
        return o
    }

    // ------------------------------------------------------------------ 状态机（cam 线程）

    private fun sync(why: String) {
        if (desired()) {
            if (!availRegistered) { runCatching { cm.registerAvailabilityCallback(availCb, h); availRegistered = true } }
            when (state) {
                "running", "starting" -> {}
                "waiting_retry" -> if (SystemClock.elapsedRealtime() >= nextRetryAt || why == "回前台") openNow(why)
                else -> openNow(why)
            }
            return
        }
        if (dev != null || opening || session != null) closeCam()
        pendingHires?.let { pendingHires = null; hiresReport(it, "cam_stopped：$why") }
        h.removeCallbacks(retryRun)
        when {
            !want && recOut == null -> {
                if (availRegistered) { runCatching { cm.unregisterAvailabilityCallback(availCb) }; availRegistered = false }
                setState("off", why)
            }
            !hasPerm() -> setState("no_perm", "没有相机权限：adb shell pm grant dev.agentglasses.ear android.permission.CAMERA")
            !fg -> setState("paused_bg", "界面不在前台（灭屏 / 转后台），安卓后台不许开相机；回前台自动恢复")
        }
    }

    private fun pickCamera(): String? {
        val ids = cm.cameraIdList.toList()
        if (camPref.isNotBlank() && camPref in ids) return camPref
        for (id in ids) {
            val f = cm.getCameraCharacteristics(id).get(CameraCharacteristics.LENS_FACING)
            if (f == CameraCharacteristics.LENS_FACING_BACK || f == CameraCharacteristics.LENS_FACING_EXTERNAL) return id
        }
        return ids.firstOrNull()
    }

    @SuppressLint("MissingPermission")
    private fun openNow(why: String) {
        if (!desired() || dev != null || opening) return
        h.removeCallbacks(retryRun)
        lastAttemptAt = SystemClock.elapsedRealtime()
        val id = try { pickCamera() } catch (t: Throwable) { fail("cameraIdList ${t.javaClass.simpleName}: ${t.message}"); return }
        if (id == null) { fail("没有相机"); return }
        camId = id
        try {
            val ch = cm.getCameraCharacteristics(id)
            orient = ch.get(CameraCharacteristics.SENSOR_ORIENTATION) ?: 0
            front = ch.get(CameraCharacteristics.LENS_FACING) == CameraCharacteristics.LENS_FACING_FRONT
            val sizes = ch.get(CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP)?.getOutputSizes(ImageFormat.YUV_420_888)?.toList() ?: emptyList()
            val s = sizes.filter { it.width % 2 == 0 && it.height % 2 == 0 && it.width >= 64 && it.height >= 64 }
                .minByOrNull { Math.abs(it.width * it.height - reqW * reqH) + Math.abs(it.width - reqW) }
                ?: run { fail("相机 $id 不支持 YUV 输出"); return }
            size = s
            val ranges = ch.get(CameraCharacteristics.CONTROL_AE_AVAILABLE_TARGET_FPS_RANGES)?.toList() ?: emptyList()
            aeRangesAll = ranges
            pickedRange = pickRange(ranges)
            aeRange = pickedRange?.let { "${it.lower}-${it.upper}" }
            val r = ImageReader.newInstance(s.width, s.height, ImageFormat.YUV_420_888, 3)
            r.setOnImageAvailableListener({ rr -> onImage(rr) }, h)
            reader = r
            val jpegs = ch.get(CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP)?.getOutputSizes(ImageFormat.JPEG)?.toList() ?: emptyList()
            jpegSizes = jpegs
            jpegMax = jpegs.maxByOrNull { it.width * it.height }?.let { "${it.width}x${it.height}" }
            hiSize = null
            val wantHi = hiReady || pendingHires != null || (lastHiresAt > 0 && SystemClock.elapsedRealtime() - lastHiresAt < hiKeepMs) ||
                (recOut != null && want && lastHiresAt > 0)
            if (wantHi) nearestJpeg(hiW, hiH)?.let { hs ->
                val hr = ImageReader.newInstance(hs.width, hs.height, ImageFormat.JPEG, 2)
                hr.setOnImageAvailableListener({ rr -> onHiresImage(rr) }, h)
                hiReader = hr
                hiSize = hs
            }
        } catch (t: Throwable) { fail("读相机能力 ${t.javaClass.simpleName}: ${t.message}"); return }
        opening = true
        gen++
        val myGen = gen
        opens++
        setState("starting", why)
        h.postDelayed(openTimeout, 6000)
        try {
            cm.openCamera(id, object : CameraDevice.StateCallback() {
                override fun onOpened(d: CameraDevice) {
                    if (myGen != gen || !desired()) { runCatching { d.close() }; if (myGen == gen) { opening = false; h.removeCallbacks(openTimeout); sync("开好时已不要") }; return }
                    dev = d
                    startSession(d, myGen)
                }
                override fun onDisconnected(d: CameraDevice) {
                    runCatching { d.close() }
                    if (myGen != gen) return
                    preempted++
                    fail("disconnected（被别的使用者抢走 / 系统收回）")
                }
                override fun onError(d: CameraDevice, error: Int) {
                    runCatching { d.close() }
                    if (myGen != gen) return
                    fail(errName(error))
                }
            }, h)
        } catch (e: CameraAccessException) {
            fail("CameraAccessException ${accessName(e.reason)}")
        } catch (e: SecurityException) {
            opening = false; h.removeCallbacks(openTimeout); closeCam()
            setState("no_perm", "SecurityException ${e.message}")
        } catch (t: Throwable) {
            fail("openCamera ${t.javaClass.simpleName}: ${t.message}")
        }
    }

    private var pickedRange: Range<Int>? = null
    private var aeRangesAll: List<Range<Int>> = emptyList()

    /** AE 帧率范围：上限 ≤ 目标（录像时取 max(ae_fps, 录像帧率)）里最高、下限也最高的（30-30 优先于 9-30，帧率稳） */
    private fun pickRange(ranges: List<Range<Int>>): Range<Int>? {
        val fpsCap = recOut?.let { maxOf(aeFps, it.fps) } ?: aeFps
        return if (fpsCap > 0) (ranges.filter { it.upper <= fpsCap }.maxByOrNull { it.upper * 100 + it.lower }
            ?: ranges.minByOrNull { it.upper * 100 - it.lower }) else null
    }
    @Volatile private var jpegSizes: List<Size> = emptyList()

    /** JPEG 输出尺寸里最接近要的（面积差 + 宽差最小；宽高比尽量一致）。 */
    private fun nearestJpeg(w: Int, h: Int): Size? {
        val all = jpegSizes.filter { it.width >= 64 && it.height >= 64 }
        if (all.isEmpty()) return null
        val ar = w.toDouble() / h
        val sameAr = all.filter { Math.abs(it.width.toDouble() / it.height - ar) < 0.02 }
        return (sameAr.ifEmpty { all }).minByOrNull { Math.abs(it.width.toLong() * it.height - w.toLong() * h) + Math.abs(it.width - w) }
    }

    // 录像时每帧的传感器读数（帧时长 / 曝光 / 实际 AE 范围）：录像帧率不到 30 时看是传感器慢还是后面拖
    @Volatile private var recCbN = 0L
    @Volatile private var recDurSum = 0L
    @Volatile private var recDurMax = 0L
    @Volatile private var recExpLast = 0L
    @Volatile private var recAeLast: String? = null
    @Volatile private var recFailed = 0L
    private val recCb = object : CameraCaptureSession.CaptureCallback() {
        override fun onCaptureCompleted(s: CameraCaptureSession, rq: CaptureRequest, r: TotalCaptureResult) {
            val fd = r.get(CaptureResult.SENSOR_FRAME_DURATION) ?: 0L
            recCbN++; recDurSum += fd; if (fd > recDurMax) recDurMax = fd
            recExpLast = r.get(CaptureResult.SENSOR_EXPOSURE_TIME) ?: 0L
            recAeLast = r.get(CaptureResult.CONTROL_AE_TARGET_FPS_RANGE)?.let { "${it.lower}-${it.upper}" }
        }
        override fun onCaptureFailed(s: CameraCaptureSession, rq: CaptureRequest, f: CaptureFailure) { recFailed++ }
    }
    fun recSensorJson(): JSONObject = JSONObject().put("results", recCbN).put("failed", recFailed)
        .put("frame_ms_avg", if (recCbN > 0) Math.round(recDurSum / recCbN / 1e4) / 100.0 else 0.0)
        .put("frame_ms_max", Math.round(recDurMax / 1e4) / 100.0).put("exp_ms_last", Math.round(recExpLast / 1e4) / 100.0)
        .put("ae_range", recAeLast ?: JSONObject.NULL)
    private fun recSensorReset() { recCbN = 0; recDurSum = 0; recDurMax = 0; recExpLast = 0; recAeLast = null; recFailed = 0 }

    private fun startSession(d: CameraDevice, myGen: Int) {
        val r = reader ?: run { fail("reader 没了"); return }
        try {
            val ro = recOut
            val outs = listOfNotNull(r.surface, hiReader?.surface, ro?.surface)
            @Suppress("DEPRECATION")
            d.createCaptureSession(outs, object : CameraCaptureSession.StateCallback() {
                override fun onConfigured(s: CameraCaptureSession) {
                    if (myGen != gen) { runCatching { s.close() }; return }
                    session = s
                    try {
                        val rb = d.createCaptureRequest(if (ro != null) CameraDevice.TEMPLATE_RECORD else CameraDevice.TEMPLATE_PREVIEW).apply {
                            addTarget(r.surface)
                            ro?.let { addTarget(it.surface) }
                            pickedRange?.let { set(CaptureRequest.CONTROL_AE_TARGET_FPS_RANGE, it) }
                        }
                        s.setRepeatingRequest(rb.build(), if (ro != null) recCb else null, h)
                    } catch (t: Throwable) { fail("setRepeatingRequest ${t.javaClass.simpleName}: ${t.message}"); return }
                    opening = false
                    h.removeCallbacks(openTimeout)
                    val now = SystemClock.elapsedRealtime()
                    runningSince = now; lastImageAt = now
                    setState("running", "")
                    note("连续取帧：相机 ${camId} ${size?.width}x${size?.height} 开了（转 ${rot()} 度，AE ${aeRange ?: "默认"}" +
                        (hiSize?.let { "，高清 ${it.width}x${it.height}" } ?: "") + (ro?.let { "，录像 ${it.w}x${it.h}@${it.fps}" } ?: "") + "）")
                    if (pendingHires != null) doHires()
                }
                override fun onConfigureFailed(s: CameraCaptureSession) {
                    if (myGen != gen) return
                    if (hiReader != null && (ro == null || !hiReady)) {
                        // 加了高清那路配不起来：撤掉高清，按纯预览再开（预览优先），这次的高清请求报失败
                        pendingHires?.let { p -> pendingHires = null; hiresReport(p, "hires_configure_failed（这台眼镜不能同时开预览 + ${hiSize?.width}x${hiSize?.height} JPEG）") }
                        hiReady = false; lastHiresAt = 0L
                        closeCam(); openNow("高清配置失败，改纯预览")
                        return
                    }
                    fail("session_configure_failed")
                }
            }, h)
        } catch (t: Throwable) { fail("createCaptureSession ${t.javaClass.simpleName}: ${t.message}") }
    }

    private fun closeCam() {
        gen++
        opening = false
        h.removeCallbacks(openTimeout)
        runCatching { session?.stopRepeating() }
        runCatching { session?.close() }
        runCatching { dev?.close() }
        runCatching { reader?.close() }
        runCatching { hiReader?.close() }
        session = null; dev = null; reader = null; hiReader = null
        runningSince = 0L
        h.removeCallbacks(hiresTimeout)
        hiInFlight?.let { hiInFlight = null; hiresReport(it, "camera_closed（拍高清时相机被关 / 被抢）") }
    }

    private fun fail(why: String) {
        // 被系统抢走（disconnected）/ 开不了（IN_USE）：相机在别人手里，它一放（onCameraAvailable）就提前重试。
        // 系统抢相机时可用状态不变（我们手里时本来就「不可用」），不会来 onCameraUnavailable，所以这里自己记
        if (why.contains("IN_USE") || why.startsWith("disconnected") || why.contains("MAX_CAMERAS")) othersHold = true
        closeCam()
        pendingHires?.let { pendingHires = null; hiresReport(it, "cam_failed：$why") }
        openFails++
        if (!desired()) { sync("失败后已不要：$why"); return }
        val wait = backoff.next()
        nextRetryAt = SystemClock.elapsedRealtime() + wait
        setState("waiting_retry", why)
        h.removeCallbacks(retryRun)
        h.postDelayed(retryRun, wait)
        Log.w(TAG, "cam：$why → ${wait}ms 后重试（第 ${backoff.fails} 次）")
    }

    private fun watch() {
        val now = SystemClock.elapsedRealtime()
        if (!linkUp()) {
            if (linkDownSince == 0L) linkDownSince = now
            if (want && now - linkDownSince >= 30_000) {
                want = false
                if (recOut != null) { note("连续取帧：和手机断开 30 秒，停传小图（录像还在录，相机不关）"); return }
                closeCam()
                reason = "link_down"
                setState("off", "link_down")
                note("连续取帧：和手机断开 30 秒，自动关相机（手机重连后会重发）")
                return
            }
        } else linkDownSince = 0L
        if (state == "running") {
            if (now - lastImageAt > 5000) { fail("no_frames（5 秒没收到预览帧）"); return }
            if (hiReader != null && !hiReady && pendingHires == null && hiInFlight == null && !uploading && recOut == null &&
                now - lastHiresAt > hiKeepMs) {
                closeCam(); openNow("高清 ${hiKeepMs / 1000} 秒没人要，撤掉高清那路")
                return
            }
            if (runningSince > 0 && now - runningSince >= 10_000 && backoff.fails > 0) backoff.reset()
        }
    }

    private fun setState(s: String, why: String) {
        if (s != state) stateSince = SystemClock.elapsedRealtime()
        state = s
        reason = why
        val key = "$s|$why"
        if (key != lastReported) {
            lastReported = key
            val j = statusJson().put("t", "cam_state")
            Log.i(TAG, "cam_state $s $why")
            up.execute { runCatching { send(j, null) } }
        }
    }

    private fun rot(): Int = when (val r = rotCfg) {
        "auto" -> if (orient >= 0) CamProto.autoRot(orient, front) else 0
        else -> CamProto.norm(r.toIntOrNull() ?: 0)
    }

    // ------------------------------------------------------------------ 取帧（cam 线程）

    private fun onImage(r: ImageReader) {
        val img = runCatching { r.acquireLatestImage() }.getOrNull() ?: return
        try {
            val now = SystemClock.elapsedRealtime()
            lastImageAt = now
            sensorFrames++
            if (state != "running") return
            if (!want) return                      // 0.5.5：只有录像在用相机，不传小图
            val force = forcePending
            if (!force && now - lastCheckAt < checkMs) return
            if (uploading) { skip("busy"); return }
            lastCheckAt = now
            seen++
            val w = img.width; val hh = img.height
            val yp = img.planes[0]
            val yb = yp.buffer.apply { rewind() }
            val yn = yb.remaining()
            if (yRaw.size < yn) yRaw = ByteArray(yn)
            yb.get(yRaw, 0, yn)
            val rs = yp.rowStride
            if (rs * (hh - 1) + w > yn) { skip("y_short"); return }
            val th = CamProto.thumb(yRaw, w, hh, rs)
            val d = CamProto.diff(th, lastSentThumb)
            lastDiff = d
            val why = gate.decide(now, d, force, stillMs(), playing())
            if (why == null) { skip(gate.lastSkip); return }
            if (why == "force") forcePending = false
            // 拷成紧凑平面，马上还 Image；压 JPEG + 发在上传线程
            val y = ByteArray(w * hh)
            for (row in 0 until hh) System.arraycopy(yRaw, row * rs, y, row * w, w)
            val cw = w / 2; val ch = hh / 2
            val u = ByteArray(cw * ch); val v = ByteArray(cw * ch)
            plane(img.planes[1], cw, ch, u)
            plane(img.planes[2], cw, ch, v)
            val prevThumb = lastSentThumb
            lastSentThumb = th
            uploading = true
            val ts = System.currentTimeMillis()
            val rotNow = rot()
            val qNow = q
            up.execute { encodeAndSend(y, u, v, w, hh, rotNow, qNow, why, d, ts, now, prevThumb) }
        } catch (t: Throwable) {
            Log.e(TAG, "cam onImage 异常", t)
            skip("err")
        } finally {
            runCatching { img.close() }
        }
    }

    private fun plane(p: Image.Plane, cw: Int, ch: Int, out: ByteArray) {
        val buf = p.buffer.apply { rewind() }
        val n = buf.remaining()
        if (cRaw.size < n) cRaw = ByteArray(n)
        buf.get(cRaw, 0, n)
        val rs = p.rowStride; val ps = p.pixelStride
        var o = 0
        for (row in 0 until ch) {
            val base = row * rs
            for (c in 0 until cw) { val i = base + c * ps; out[o++] = if (i < n) cRaw[i] else 0 }
        }
    }

    private fun skip(k: String) { synchronized(skips) { skips[k] = (skips[k] ?: 0L) + 1 } }

    private fun jpeg(nv21: ByteArray, w: Int, h: Int, q: Int): ByteArray {
        val bos = ByteArrayOutputStream(48 * 1024)
        YuvImage(nv21, ImageFormat.NV21, w, h, null).compressToJpeg(Rect(0, 0, w, h), q, bos)
        return bos.toByteArray()
    }

    /** 上传线程：转正 → JPEG → 切块发。 */
    private fun encodeAndSend(y: ByteArray, u: ByteArray, v: ByteArray, w: Int, hh: Int, rot: Int, q0: Int, why: String,
                              d: Double, ts: Long, decidedAt: Long, prevThumb: FloatArray?) {
        try {
            val t0 = SystemClock.elapsedRealtime()
            val nv21 = CamProto.toNv21Rotated(y, u, v, w, hh, rot)
            val (ow, oh) = CamProto.rotatedSize(w, hh, rot)
            var qq = q0
            var data = jpeg(nv21, ow, oh, qq)
            if (data.size > maxBytes && qq > 30) { qq = maxOf(30, qq - 20); data = jpeg(nv21, ow, oh, qq) }
            val encMs = SystemClock.elapsedRealtime() - t0
            val t1 = SystemClock.elapsedRealtime()
            val ok = sendJpeg(data, JSONObject().put("ts", ts).put("w", ow).put("h", oh).put("q", qq).put("why", why).put("diff", d)
                .put("enc_ms", encMs).put("rot", rot).put("src_w", w).put("src_h", hh).put("seen", seen))
            lastEncMs = encMs
            lastSendMs = SystemClock.elapsedRealtime() - t1
            if (ok) {
                gate.onSent(decidedAt, data.size)
                sent++; bytesSent += data.size; lastBytes = data.size; lastWhy = why; lastFrameWall = ts; lastQ = qq
            } else {
                sendFail++
                h.post { if (lastSentThumb != null) lastSentThumb = prevThumb }
            }
        } catch (t: Throwable) {
            Log.e(TAG, "cam 压缩 / 发送异常", t)
            sendFail++
        } finally {
            uploading = false
        }
    }

    /** 切块发一张 JPEG（上传线程）。meta 放第 0 块。全部发出返回 true。 */
    private fun sendJpeg(data: ByteArray, meta: JSONObject): Boolean {
        val crc = CamProto.crc32(data)
        val n = CamProto.chunkCount(data.size, chunk)
        val f = ++fid
        for (i in 0 until n) {
            val a = i * chunk
            val part = data.copyOfRange(a, minOf(data.size, a + chunk))
            val j = JSONObject().put("t", "cam_frame").put("fid", f).put("i", i).put("n", n).put("bytes", data.size).put("crc", crc)
            if (i == 0) { val it = meta.keys(); while (it.hasNext()) { val k = it.next(); j.put(k, meta.opt(k)) } }
            if (send(j, part) != 0) return false
            if (i < n - 1 && chunkGapMs > 0) Thread.sleep(chunkGapMs)
        }
        return true
    }

    // ------------------------------------------------------------------ 高清（cam 线程）

    private fun doHires() {
        val p = pendingHires ?: return
        val s = session; val d = dev; val hr = hiReader
        if (s == null || d == null || hr == null) return     // 还在开，session 建好后再拍
        pendingHires = null
        hiInFlight = p
        val r = rot()
        try {
            val rb = d.createCaptureRequest(CameraDevice.TEMPLATE_STILL_CAPTURE).apply {
                addTarget(hr.surface)
                reader?.let { addTarget(it.surface) }          // 预览照常出，变化检测不断
                recOut?.let { addTarget(it.surface) }          // 0.5.5：录像这一拍也照常出
                pickedRange?.let { set(CaptureRequest.CONTROL_AE_TARGET_FPS_RANGE, it) }
                set(CaptureRequest.JPEG_QUALITY, p.q.toByte())
                // 90 / 270 让 HAL 转（多数 HAL 真转像素，少数只写 EXIF —— 收到后按宽高判断，没转就在眼镜上转）；180 一律自己转
                set(CaptureRequest.JPEG_ORIENTATION, if (r == 90 || r == 270) r else 0)
            }
            s.capture(rb.build(), object : CameraCaptureSession.CaptureCallback() {
                override fun onCaptureFailed(ss: CameraCaptureSession, rq: CaptureRequest, f: CaptureFailure) {
                    hiInFlight?.takeIf { it.hid == p.hid }?.let { hiresDone(it, false, "capture_failed reason=${f.reason}") }
                }
            }, h)
            h.removeCallbacks(hiresTimeout)
            h.postDelayed(hiresTimeout, 6000)
        } catch (t: Throwable) {
            hiresDone(p, false, "capture ${t.javaClass.simpleName}: ${t.message}")
        }
    }

    private fun onHiresImage(r: ImageReader) {
        val img = runCatching { r.acquireLatestImage() }.getOrNull() ?: return
        val p = hiInFlight
        val data: ByteArray
        try {
            val b = img.planes[0].buffer.apply { rewind() }
            data = ByteArray(b.remaining()); b.get(data)
        } catch (t: Throwable) {
            p?.let { hiresDone(it, false, "read_jpeg ${t.javaClass.simpleName}") }; return
        } finally { runCatching { img.close() } }
        if (p == null) return     // 没人要的（超时后才到）
        h.removeCallbacks(hiresTimeout)
        hiInFlight = null
        lastHiresAt = SystemClock.elapsedRealtime()
        val rotNeed = rot()
        val src = hiSize
        val ts = System.currentTimeMillis()
        uploading = true
        up.execute {
            try {
                val t0 = SystemClock.elapsedRealtime()
                var out = data
                var how = "none"
                if (rotNeed != 0) {
                    val o = BitmapFactory.Options().apply { inJustDecodeBounds = true }
                    BitmapFactory.decodeByteArray(data, 0, data.size, o)
                    val portraitWanted = rotNeed == 90 || rotNeed == 270
                    val isRotated = portraitWanted && src != null && src.width > src.height && o.outHeight > o.outWidth
                    if (isRotated) how = "hal"
                    else {
                        // RGB_565 解码省一半内存（1920×1080 约 4 MB 一份，转一份再翻倍）
                        val bm = BitmapFactory.decodeByteArray(data, 0, data.size, BitmapFactory.Options().apply { inPreferredConfig = Bitmap.Config.RGB_565 })
                            ?: throw IllegalStateException("JPEG 解不开")
                        val m = Matrix().apply { postRotate(rotNeed.toFloat()) }
                        val rb = Bitmap.createBitmap(bm, 0, 0, bm.width, bm.height, m, true)
                        bm.recycle()
                        val bos = ByteArrayOutputStream(data.size + 16 * 1024)
                        rb.compress(Bitmap.CompressFormat.JPEG, p.q, bos)
                        rb.recycle()
                        out = bos.toByteArray(); how = "glass"
                    }
                }
                val ob = BitmapFactory.Options().apply { inJustDecodeBounds = true }
                BitmapFactory.decodeByteArray(out, 0, out.size, ob)
                val encMs = SystemClock.elapsedRealtime() - t0
                val ok = sendJpeg(out, JSONObject().put("ts", ts).put("w", ob.outWidth).put("h", ob.outHeight).put("q", p.q)
                    .put("why", "hires").put("hid", p.hid).put("hires", true).put("rot", rotNeed).put("rotated_by", how)
                    .put("src_w", src?.width ?: 0).put("src_h", src?.height ?: 0).put("enc_ms", encMs)
                    .put("shot_ms", SystemClock.elapsedRealtime() - p.at))
                gate.charge(SystemClock.elapsedRealtime(), out.size)
                if (ok) { bytesSent += out.size; lastHiresBytes = out.size; lastHiresRot = how; lastHiresMs = SystemClock.elapsedRealtime() - p.at }
                h.post { hiresDone(p, ok, if (ok) "" else "send_failed（上行发不出去）", sent = true) }
            } catch (t: Throwable) {
                Log.e(TAG, "cam 高清处理异常", t)
                h.post { hiresDone(p, false, "hires_encode ${t.javaClass.simpleName}: ${t.message}", sent = true) }
            } finally { uploading = false }
        }
    }

    private fun hiresDone(p: Hires, ok: Boolean, err: String, sent: Boolean = false) {
        if (!sent) { h.removeCallbacks(hiresTimeout); if (hiInFlight?.hid == p.hid) hiInFlight = null }
        if (ok) { hiresOk++; return }
        hiresReport(p, err)
    }

    private fun hiresReport(p: Hires, err: String) {
        hiresFail++
        lastHiresErr = err
        Log.w(TAG, "cam 高清 #${p.hid} 失败：$err")
        val j = JSONObject().put("t", "cam_hires").put("hid", p.hid).put("ok", false).put("err", err)
        up.execute { runCatching { send(j, null) } }
    }

    // ------------------------------------------------------------------ 状态

    private fun errName(e: Int) = when (e) {
        CameraDevice.StateCallback.ERROR_CAMERA_IN_USE -> "CAMERA_IN_USE"
        CameraDevice.StateCallback.ERROR_MAX_CAMERAS_IN_USE -> "MAX_CAMERAS_IN_USE"
        CameraDevice.StateCallback.ERROR_CAMERA_DISABLED -> "CAMERA_DISABLED"
        CameraDevice.StateCallback.ERROR_CAMERA_DEVICE -> "CAMERA_DEVICE"
        CameraDevice.StateCallback.ERROR_CAMERA_SERVICE -> "CAMERA_SERVICE"
        else -> "E$e"
    }

    private fun accessName(r: Int) = when (r) {
        CameraAccessException.CAMERA_IN_USE -> "CAMERA_IN_USE"
        CameraAccessException.MAX_CAMERAS_IN_USE -> "MAX_CAMERAS_IN_USE"
        CameraAccessException.CAMERA_DISABLED -> "CAMERA_DISABLED"
        CameraAccessException.CAMERA_DISCONNECTED -> "CAMERA_DISCONNECTED"
        CameraAccessException.CAMERA_ERROR -> "CAMERA_ERROR"
        else -> "R$r"
    }

    /** 整份状态（回执、cam_state、手机 GET /ear/cam）。 */
    fun statusJson(): JSONObject {
        val now = SystemClock.elapsedRealtime()
        val g = gate.cfg
        val sk = JSONObject(); synchronized(skips) { for ((k, v) in skips) sk.put(k, v) }
        val s = size
        return JSONObject()
            .put("state", state).put("reason", reason).put("want", want).put("fg", fg).put("perm", hasPerm())
            .put("rec", recOut?.let { "${it.w}x${it.h}@${it.fps}" } ?: JSONObject.NULL)
            .put("since_ms", now - stateSince)
            .put("next_retry_ms", if (state == "waiting_retry") maxOf(0L, nextRetryAt - now) else JSONObject.NULL)
            .put("fails_in_row", backoff.fails).put("opens", opens).put("open_fails", openFails).put("preempted", preempted)
            .put("camera", camId ?: JSONObject.NULL).put("size", if (s != null) "${s.width}x${s.height}" else JSONObject.NULL)
            .put("orient", orient).put("rot", rot()).put("ae_range", aeRange ?: JSONObject.NULL)
            .put("cfg", JSONObject().put("fps", g.fps).put("w", reqW).put("h", reqH).put("q", q).put("thr", g.thr).put("keep_s", g.keepMs / 1000.0)
                .put("kbps", g.kbps).put("rot", rotCfg).put("check_ms", checkMs).put("still_ms", g.stillMs).put("still_wait_ms", g.stillWaitMs)
                .put("play_defer_ms", g.playDeferMs).put("chunk", chunk).put("chunk_gap_ms", chunkGapMs).put("max_kb", maxBytes / 1024)
                .put("ae_fps", aeFps).put("camera", camPref)
                .put("hi_w", hiW).put("hi_h", hiH).put("hi_q", hiQ).put("hi_ready", hiReady).put("hi_keep_s", hiKeepMs / 1000))
            .put("holders", JSONArray(holders))
            .put("hires", JSONObject().put("size", hiSize?.let { "${it.width}x${it.height}" } ?: JSONObject.NULL)
                .put("jpeg_max", jpegMax ?: JSONObject.NULL).put("ok", hiresOk).put("fail", hiresFail).put("last_err", lastHiresErr)
                .put("last_ms", lastHiresMs).put("last_bytes", lastHiresBytes).put("rotated_by", lastHiresRot)
                .put("busy", pendingHires != null || hiInFlight != null))
            .put("sensor_frames", sensorFrames).put("seen", seen).put("sent", sent).put("send_fail", sendFail).put("bytes_sent", bytesSent)
            .put("skips", sk).put("fid", fid)
            .put("last_bytes", lastBytes).put("last_why", lastWhy).put("last_diff", lastDiff).put("last_q", lastQ)
            .put("enc_ms", lastEncMs).put("send_ms", lastSendMs)
            .put("last_frame_at", if (lastFrameWall > 0) lastFrameWall else JSONObject.NULL)
            .put("last_frame_age_ms", if (lastFrameWall > 0) System.currentTimeMillis() - lastFrameWall else JSONObject.NULL)
    }

    /** 心跳里的精简版。 */
    fun summaryJson(): JSONObject = JSONObject().put("state", state).put("reason", reason.take(80)).put("want", want).put("rec", recOut != null)
        .put("holders", JSONArray(holders))
        .put("sent", sent).put("bytes_sent", bytesSent).put("fails_in_row", backoff.fails)
        .put("last_frame_age_ms", if (lastFrameWall > 0) System.currentTimeMillis() - lastFrameWall else JSONObject.NULL)
}
