package dev.agentglasses.ear

import android.annotation.SuppressLint
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.PackageManager
import android.graphics.ImageFormat
import android.hardware.camera2.CameraAccessException
import android.hardware.camera2.CameraCaptureSession
import android.hardware.camera2.CameraCharacteristics
import android.hardware.camera2.CameraDevice
import android.hardware.camera2.CameraManager
import android.hardware.camera2.CaptureRequest
import android.media.ImageReader
import android.os.BatteryManager
import android.os.Build
import android.os.Handler
import android.os.HandlerThread
import android.os.SystemClock
import android.util.Range
import org.json.JSONArray
import org.json.JSONObject
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

/**
 * 0.5.0 摄像头探针（只测不上线，默认不跑）：GlassEar 自己能不能开摄像头（Camera2、低分辨率连续帧）。
 *
 * 触发：手机 POST /ear/cmd body {"cmd":"cam_probe","secs":8,"w":640,"h":480}（GlassPhone 0.7.0 另有 POST /ear/camprobe?secs=8）。
 * 参数：secs 连续取帧秒数（1～60，默认 8）、w / h 目标尺寸（默认 640×480，挑支持的里最接近的）、fmt yuv|jpeg（默认 yuv）、
 *       camera 指定 id（默认第一个后置 / 外置，没有就第一个）、fps 目标帧率范围上限（默认不设）、request_perm=true 没权限时弹授权框。
 * 结果：异步发 {"t":"cam_probe","stage":"start"|"done", ...}（手机 /events 一行摘要，/ear/status 的 cam_probe 是整份）。
 *
 * 量什么：
 *  - 相机列表与能力（朝向、硬件级别、YUV / JPEG 支持的尺寸、AE 帧率范围）
 *  - 打开到第一帧多久、每秒几帧（整体 + 帧间隔 p50 / 最大）、收到多少帧
 *  - 打开前后相机「可用 / 被占用」回调（AvailabilityCallback：别的进程——比如系统替手机 SDK 拍照——占着相机时 = 不可用）
 *  - 期间被断开 / 出错（onDisconnected / onError：被优先级更高的使用者抢走 = 和手机 SDK 拍照冲突的直接证据）
 *  - 电流：开相机前 1 秒基线和取帧期间的 BatteryManager.CURRENT_NOW 平均（微安 → 毫安；正负号各机型不一，看差值）
 *  - 拍照声：本探针只用 ImageReader 收预览帧，不调拍照接口，安卓不会为预览帧放快门声；另报 MediaActionSound.mustPlayShutterSound()
 *    （安卓 13+，= 系统是否强制快门声）和期间系统新出现的播放器（Sys 播放监视的 audio_evt，看有没有别的进程放声音）
 */
class CamProbe(
    private val ctx: Context,
    private val send: (JSONObject) -> Unit,
    private val note: (String) -> Unit,
) {
    private val running = AtomicBoolean(false)
    @Volatile var last: JSONObject? = null; private set

    fun hasPerm(): Boolean = ctx.checkSelfPermission(android.Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED

    /** 开一次探针（另起线程）。返回立即回执：ok=false 表示没开起来（已在跑 / 没权限）。 */
    fun start(j: JSONObject, foreground: Boolean): JSONObject {
        val perm = hasPerm()
        val base = JSONObject().put("perm_camera", perm).put("fg", foreground)
        if (!perm) return base.put("ok", false).put("err", "没有相机权限：adb shell pm grant dev.agentglasses.ear android.permission.CAMERA（或带 request_perm=true 在眼镜上点授权）")
        if (!running.compareAndSet(false, true)) return base.put("ok", false).put("err", "探针已在跑")
        val secs = j.optInt("secs", 8).coerceIn(1, 60)
        Thread({
            try {
                val r = runCatching { probe(j, secs, foreground) }.getOrElse { t ->
                    JSONObject().put("err", "${t.javaClass.simpleName}: ${t.message}")
                }
                r.put("t", "cam_probe").put("stage", "done")
                last = r
                send(r)
                note("摄像头探针完成：${r.optString("verdict")}")
            } finally {
                running.set(false)
            }
        }, "glassear-camprobe").start()
        return base.put("ok", true).put("secs", secs).put("note", "结果约 ${secs + 4} 秒后异步到（t=cam_probe）")
    }

    private fun curUa(bm: BatteryManager?): Int? = bm?.getIntProperty(BatteryManager.BATTERY_PROPERTY_CURRENT_NOW)
        ?.takeIf { it != Int.MIN_VALUE && it != 0 }

    private fun avgMa(xs: List<Int>): Double? = if (xs.isEmpty()) null else Math.round(xs.average() / 100.0) / 10.0

    @SuppressLint("MissingPermission")
    private fun probe(j: JSONObject, secs: Int, foreground: Boolean): JSONObject {
        val out = JSONObject().put("secs", secs).put("fg", foreground).put("sdk_int", Build.VERSION.SDK_INT).put("model", Build.MODEL)
        val cm = ctx.getSystemService(Context.CAMERA_SERVICE) as CameraManager
        val bm = ctx.getSystemService(Context.BATTERY_SERVICE) as? BatteryManager
        val ht = HandlerThread("camprobe").apply { start() }
        val h = Handler(ht.looper)
        val t0 = SystemClock.elapsedRealtime()
        fun ms() = SystemClock.elapsedRealtime() - t0
        val avail = JSONArray()
        val availCb = object : CameraManager.AvailabilityCallback() {
            override fun onCameraAvailable(id: String) { synchronized(avail) { avail.put(JSONObject().put("ms", ms()).put("id", id).put("ev", "available")) } }
            override fun onCameraUnavailable(id: String) { synchronized(avail) { avail.put(JSONObject().put("ms", ms()).put("id", id).put("ev", "unavailable")) } }
        }
        try {
            // 系统是否强制快门声（安卓 13+）
            if (Build.VERSION.SDK_INT >= 33) runCatching { out.put("must_play_shutter_sound", android.media.MediaActionSound.mustPlayShutterSound()) }
            // ---- 相机列表与能力
            val ids = cm.cameraIdList.toList()
            val cams = JSONArray()
            var pick: String? = j.optString("camera", "").takeIf { it.isNotBlank() && it in ids }
            for (id in ids) {
                val ch = cm.getCameraCharacteristics(id)
                val facing = when (ch.get(CameraCharacteristics.LENS_FACING)) {
                    CameraCharacteristics.LENS_FACING_BACK -> "back"; CameraCharacteristics.LENS_FACING_FRONT -> "front"
                    CameraCharacteristics.LENS_FACING_EXTERNAL -> "external"; else -> "?"
                }
                val level = when (ch.get(CameraCharacteristics.INFO_SUPPORTED_HARDWARE_LEVEL)) {
                    CameraCharacteristics.INFO_SUPPORTED_HARDWARE_LEVEL_LEGACY -> "legacy"; CameraCharacteristics.INFO_SUPPORTED_HARDWARE_LEVEL_LIMITED -> "limited"
                    CameraCharacteristics.INFO_SUPPORTED_HARDWARE_LEVEL_FULL -> "full"; CameraCharacteristics.INFO_SUPPORTED_HARDWARE_LEVEL_3 -> "level3"
                    CameraCharacteristics.INFO_SUPPORTED_HARDWARE_LEVEL_EXTERNAL -> "external"; else -> "?"
                }
                val map = ch.get(CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP)
                val yuv = map?.getOutputSizes(ImageFormat.YUV_420_888)?.sortedBy { it.width * it.height }?.map { "${it.width}x${it.height}" } ?: emptyList()
                val jpg = map?.getOutputSizes(ImageFormat.JPEG)?.sortedBy { it.width * it.height }?.map { "${it.width}x${it.height}" } ?: emptyList()
                val fpsR = ch.get(CameraCharacteristics.CONTROL_AE_AVAILABLE_TARGET_FPS_RANGES)?.map { "${it.lower}-${it.upper}" } ?: emptyList()
                cams.put(JSONObject().put("id", id).put("facing", facing).put("level", level)
                    .put("orient", ch.get(CameraCharacteristics.SENSOR_ORIENTATION) ?: -1)
                    .put("yuv", JSONArray(yuv.take(4) + (if (yuv.size > 4) listOf("…${yuv.last()}") else emptyList())))
                    .put("jpeg_max", jpg.lastOrNull() ?: "").put("fps_ranges", JSONArray(fpsR.take(8))))
                if (pick == null && (facing == "back" || facing == "external")) pick = id
            }
            if (pick == null) pick = ids.firstOrNull()
            out.put("cameras", cams).put("camera_count", ids.size)
            if (pick == null) return out.put("verdict", "没有相机（cameraIdList 为空）")
            out.put("camera", pick)
            send(JSONObject().put("t", "cam_probe").put("stage", "start").put("camera", pick).put("secs", secs).put("camera_count", ids.size))
            cm.registerAvailabilityCallback(availCb, h)

            // ---- 电流基线（开相机前 1 秒，5 次）
            val base = ArrayList<Int>()
            repeat(5) { curUa(bm)?.let { base += it }; SystemClock.sleep(200) }

            // ---- 尺寸
            val ch = cm.getCameraCharacteristics(pick)
            val fmtJpeg = j.optString("fmt", "yuv").lowercase() == "jpeg"
            val fmt = if (fmtJpeg) ImageFormat.JPEG else ImageFormat.YUV_420_888
            val wantW = j.optInt("w", 640); val wantH = j.optInt("h", 480)
            val sizes = ch.get(CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP)?.getOutputSizes(fmt)?.toList() ?: emptyList()
            val size = sizes.minByOrNull { Math.abs(it.width * it.height - wantW * wantH) + Math.abs(it.width - wantW) }
                ?: return out.put("verdict", "相机 $pick 不支持 ${if (fmtJpeg) "JPEG" else "YUV"} 输出")
            out.put("size", "${size.width}x${size.height}").put("fmt", if (fmtJpeg) "jpeg" else "yuv")

            // ---- 打开相机
            val frames = ArrayList<Long>()
            val events = JSONArray()
            fun ev(s: String) = synchronized(events) { events.put(JSONObject().put("ms", ms()).put("ev", s)) }
            val reader = ImageReader.newInstance(size.width, size.height, fmt, 3)
            reader.setOnImageAvailableListener({ r ->
                val img = runCatching { r.acquireLatestImage() }.getOrNull()
                if (img != null) { synchronized(frames) { frames += SystemClock.elapsedRealtime() }; img.close() }
            }, h)
            val opened = CountDownLatch(1)
            var dev: CameraDevice? = null
            var openErr: String? = null
            val tOpen = SystemClock.elapsedRealtime()
            try {
                cm.openCamera(pick, object : CameraDevice.StateCallback() {
                    override fun onOpened(d: CameraDevice) { dev = d; ev("opened"); opened.countDown() }
                    override fun onDisconnected(d: CameraDevice) { ev("disconnected（被别的使用者抢走 / 系统收回）"); if (dev == null) openErr = "disconnected"; opened.countDown(); runCatching { d.close() } }
                    override fun onError(d: CameraDevice, error: Int) {
                        val name = when (error) {
                            ERROR_CAMERA_IN_USE -> "CAMERA_IN_USE"; ERROR_MAX_CAMERAS_IN_USE -> "MAX_CAMERAS_IN_USE"
                            ERROR_CAMERA_DISABLED -> "CAMERA_DISABLED（策略禁用 / 后台不许开）"; ERROR_CAMERA_DEVICE -> "CAMERA_DEVICE"
                            ERROR_CAMERA_SERVICE -> "CAMERA_SERVICE"; else -> "E$error"
                        }
                        ev("error $name"); if (dev == null) openErr = name; opened.countDown(); runCatching { d.close() }
                    }
                }, h)
            } catch (e: CameraAccessException) {
                openErr = "CameraAccessException reason=${e.reason} ${e.message}"
            } catch (e: SecurityException) {
                openErr = "SecurityException ${e.message}"
            }
            if (openErr == null && !opened.await(6, TimeUnit.SECONDS)) openErr = "6 秒内没打开"
            val d = dev
            if (d == null) {
                reader.close()
                return out.put("open_ok", false).put("open_err", openErr ?: "?").put("events", events).put("avail", avail)
                    .put("cur_base_ma", avgMa(base) ?: JSONObject.NULL)
                    .put("verdict", "打不开相机：${openErr ?: "?"}" + if (!foreground) "（GlassEar 不在前台：安卓 9+ 后台应用不许开相机）" else "")
            }
            out.put("open_ok", true).put("open_ms", SystemClock.elapsedRealtime() - tOpen)

            // ---- 建会话、连续取帧
            val cfgDone = CountDownLatch(1)
            var session: CameraCaptureSession? = null
            var sessErr: String? = null
            try {
                @Suppress("DEPRECATION")
                d.createCaptureSession(listOf(reader.surface), object : CameraCaptureSession.StateCallback() {
                    override fun onConfigured(s: CameraCaptureSession) { session = s; ev("session_configured"); cfgDone.countDown() }
                    override fun onConfigureFailed(s: CameraCaptureSession) { sessErr = "configure_failed"; ev("session_configure_failed"); cfgDone.countDown() }
                }, h)
            } catch (t: Throwable) { sessErr = "${t.javaClass.simpleName}: ${t.message}" }
            if (sessErr == null && !cfgDone.await(5, TimeUnit.SECONDS)) sessErr = "5 秒内会话没建好"
            val sess = session
            val during = ArrayList<Int>()
            var tStream = 0L
            if (sess != null) {
                val rb = d.createCaptureRequest(CameraDevice.TEMPLATE_PREVIEW).apply { addTarget(reader.surface) }
                val fpsMax = j.optInt("fps", 0)
                if (fpsMax > 0) {
                    ch.get(CameraCharacteristics.CONTROL_AE_AVAILABLE_TARGET_FPS_RANGES)
                        ?.filter { it.upper <= fpsMax }?.maxByOrNull { it.upper * 100 + it.lower }
                        ?.let { r: Range<Int> -> rb.set(CaptureRequest.CONTROL_AE_TARGET_FPS_RANGE, r); out.put("fps_range_set", "${r.lower}-${r.upper}") }
                }
                tStream = SystemClock.elapsedRealtime()
                runCatching { sess.setRepeatingRequest(rb.build(), null, h) }.onFailure { sessErr = "setRepeatingRequest ${it.message}" }
                val end = tStream + secs * 1000L
                while (SystemClock.elapsedRealtime() < end) {
                    curUa(bm)?.let { during += it }
                    SystemClock.sleep(500)
                }
                runCatching { sess.stopRepeating() }
                runCatching { sess.close() }
            }
            runCatching { d.close() }
            SystemClock.sleep(300)
            reader.close()
            runCatching { cm.unregisterAvailabilityCallback(availCb) }

            // ---- 统计
            val fs = synchronized(frames) { frames.toList() }
            out.put("session_err", sessErr ?: JSONObject.NULL)
            out.put("frames", fs.size)
            if (fs.isNotEmpty() && tStream > 0) {
                out.put("first_frame_ms", fs.first() - tStream)
                val span = (fs.last() - fs.first()).coerceAtLeast(1)
                out.put("fps", if (fs.size >= 2) Math.round((fs.size - 1) * 10000.0 / span) / 10.0 else 0.0)
                val gaps = fs.zipWithNext { a, b -> b - a }.sorted()
                if (gaps.isNotEmpty()) out.put("gap_p50_ms", gaps[gaps.size / 2]).put("gap_max_ms", gaps.last())
            }
            val b = avgMa(base); val du = avgMa(during)
            out.put("cur_base_ma", b ?: JSONObject.NULL).put("cur_during_ma", du ?: JSONObject.NULL)
                .put("cur_delta_ma", if (b != null && du != null) Math.round((du - b) * 10) / 10.0 else JSONObject.NULL)
                .put("cur_samples", during.size)
            runCatching {
                val i = ctx.registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED))
                i?.getIntExtra(BatteryManager.EXTRA_VOLTAGE, -1)?.takeIf { it > 0 }?.let { out.put("volt_mv", it) }
                i?.getIntExtra(BatteryManager.EXTRA_TEMPERATURE, Int.MIN_VALUE)?.takeIf { it != Int.MIN_VALUE }?.let { out.put("temp_c", it / 10.0) }
            }
            out.put("events", events).put("avail", avail)
            val lost = (0 until events.length()).any { events.optJSONObject(it)?.optString("ev")?.let { e -> e.startsWith("disconnected") || e.startsWith("error") } == true }
            out.put("lost_camera", lost)
            out.put("verdict", when {
                sess == null -> "相机能开，但会话没建起来：$sessErr"
                fs.isEmpty() -> "会话建好了但 ${secs} 秒内一帧没收到"
                else -> "能开：${out.optString("size")} ${out.opt("fps")} 帧/秒，首帧 ${out.opt("first_frame_ms")}ms，" +
                    "电流 ${out.opt("cur_base_ma")}→${out.opt("cur_during_ma")}mA" + if (lost) "，期间相机被抢走 / 出错（看 events）" else ""
            })
            return out
        } finally {
            runCatching { cm.unregisterAvailabilityCallback(availCb) }
            ht.quitSafely()
        }
    }
}
