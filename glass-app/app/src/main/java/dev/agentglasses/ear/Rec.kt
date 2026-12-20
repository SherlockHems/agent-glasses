package dev.agentglasses.ear

import android.annotation.SuppressLint
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.graphics.Bitmap
import android.graphics.Canvas
import android.graphics.Color
import android.os.BatteryManager
import android.os.Handler
import android.os.HandlerThread
import android.os.Looper
import android.os.PowerManager
import android.os.StatFs
import android.os.SystemClock
import android.util.Log
import android.view.View
import dev.agentglasses.proto.RecProto
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.io.RandomAccessFile
import java.lang.ref.WeakReference
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.concurrent.CountDownLatch
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

/**
 * 0.5.5 第一视角录像。一条录像 = <外部私有目录>/rec/<id>/：
 *  - cam_NNN.mp4：相机画面，H.264，转正（竖图），无音轨，每 seg_s 秒一段
 *  - hud_NNN.mp4：镜片画面（MainActivity 整个内容视图按 hud_fps 画到 480×380 黑底），无音轨，同样分段
 *  - mic.wav：Taps.mic（pcm16 单声道，采集率），从 t0 连续，没声的时段补静音、记进 meta.mic.gaps
 *  - play.wav：Taps.play（换成单声道 24000），按 t0 对齐，一段话首尾相接，新一段按写入时刻 + 出声延迟落位
 *  - meta.json：时钟一律 elapsedRealtimeNanos；录像中每 10 秒和每段收尾时重写（原子），state=recording；收尾后 state=done
 * 自动停：屏灭 / 转后台 / 相机丢了满 30 秒、电量 ≤ 15%、剩余空间 ≤ 500 MB、录满 max_min 分钟。
 * App 被杀：下次启动扫到 state=recording 的录像就收尾（wav 头按文件长度补、没收尾的 mp4 标 ok=false），stop_reason=killed。
 */
class Rec(private val core: Core) {

    companion object {
        val ID_RE = Regex("^[0-9A-Za-z_\\-]{1,64}$")
        val NAME_RE = Regex("^[a-z]{3,4}(_[0-9]{3})?\\.(mp4|wav|json)$")
        const val PLAY_RATE = 24000
        const val FREE_MIN_MB = 500L
        const val BAT_MIN = 15
        const val AWAY_MS = 30_000L
    }

    private val app: Context = core.app
    val root: File by lazy { File(app.getExternalFilesDir(null) ?: app.filesDir, "rec").apply { mkdirs() } }
    private val ctl = Executors.newSingleThreadScheduledExecutor { r -> Thread(r, "rec-ctl").apply { isDaemon = true } }
    private val aud = Executors.newSingleThreadExecutor { r -> Thread(r, "rec-audio").apply { isDaemon = true } }
    private val hudT = HandlerThread("rec-hud").apply { start() }
    private val hudH = Handler(hudT.looper)
    private val main = Handler(Looper.getMainLooper())
    /** MainActivity 的整个内容视图（老界面 + HudView），界面不在时为 null */
    @Volatile var hudSrc: WeakReference<View>? = null
    @Volatile private var take: Take? = null
    @Volatile var lastStop: JSONObject? = null; private set
    val net = RecNet(core, this)

    private class Params(j: JSONObject) {
        val w = j.optInt("w", 1280).coerceIn(320, 3840)
        val h = j.optInt("h", 720).coerceIn(240, 2160)
        val fps = j.optInt("fps", 30).coerceIn(5, 60)
        val kbps = j.optInt("kbps", 6000).coerceIn(300, 40000)
        val hud = j.optInt("hud", 1) != 0 && j.optBoolean("hud", true)
        val hudFps = j.optInt("hud_fps", 15).coerceIn(1, 30)
        val hudKbps = j.optInt("hud_kbps", 1000).coerceIn(100, 8000)
        val segS = j.optInt("seg_s", 60).coerceIn(5, 600)
        val maxMin = j.optInt("max_min", 40).coerceIn(1, 240)
        val tag = j.optString("tag", "").replace(Regex("[^0-9A-Za-z_\\-]"), "").take(24)
        val wake = j.optInt("wake", 0) != 0
        // 真机标定：按 60 ms 估时，眼镜麦克风听到喇叭声比 play.wav 落点晚 305–310 ms（两段放音一致）→ 默认 360，
        // 让 play.wav 和 mic.wav 里录到的喇叭声对齐（混音不出回声）
        val latencyMs = j.optInt("play_latency_ms", 360).coerceIn(0, 2000)
        fun json(): JSONObject = JSONObject().put("w", w).put("h", h).put("fps", fps).put("kbps", kbps).put("hud", hud).put("hud_fps", hudFps)
            .put("hud_kbps", hudKbps).put("seg_s", segS).put("max_min", maxMin).put("tag", tag).put("wake", wake).put("play_latency_ms", latencyMs)
    }

    /** pcm16 单声道 WAV：先写 0 长度的头，追加数据，定期 / 收尾时回填长度（被杀也只丢最后两秒的长度信息）。 */
    private class WavOut(val f: File, val rate: Int) {
        private val raf = RandomAccessFile(f, "rw").apply { setLength(0); write(RecProto.wavHeader(rate, 1, 0)) }
        var samples = 0L; private set
        private val zero = ByteArray(8192)
        fun write(b: ByteArray) { raf.write(b); samples += b.size / 2 }
        fun silence(n0: Long) {
            var n = n0 * 2
            while (n > 0) { val k = minOf(n, zero.size.toLong()).toInt(); raf.write(zero, 0, k); n -= k }
            samples += n0
        }
        fun patch() { val p = raf.filePointer; raf.seek(0); raf.write(RecProto.wavHeader(rate, 1, samples * 2)); raf.seek(p) }
        fun close() { runCatching { patch() }; runCatching { raf.close() } }
    }

    private inner class Take(val id: String, val dir: File, val p: Params) {
        val t0Wall = System.currentTimeMillis()
        val t0Ns = SystemClock.elapsedRealtimeNanos()
        /** nanoTime（CLOCK_MONOTONIC）→ elapsedRealtimeNanos 的差 */
        val monoOff = SystemClock.elapsedRealtimeNanos() - System.nanoTime()
        var plan = JSONObject()
        var camEnc: SegEncoder? = null
        var gl: CamGl? = null
        var hudEnc: SegEncoder? = null
        var outW = 0; var outH = 0; var rotApplied = 0; var rotMeta = 0; var srcW = 0; var srcH = 0
        var hudW = 480; var hudH = 380
        val segs = ArrayList<SegInfo>()
        val errors = JSONArray()
        @Volatile var stopReason = ""
        @Volatile var stopNs = 0L
        @Volatile var sensor: JSONObject? = null
        @Volatile var state = "recording"
        // 声音（都只在 aud 线程上动）
        var mic: WavOut? = null
        var micRate = 0
        var micRs: RecProto.Resampler? = null
        var micRsRate = 0
        var micPl: RecProto.MicPlacer? = null
        @Volatile var micChunks = 0L
        @Volatile var micLastAt = 0L
        val play = WavOut(File(dir, "play.wav"), PLAY_RATE)
        val playPl = RecProto.PlayPlacer(PLAY_RATE, p.latencyMs * 1_000_000L)
        val resamp = RecProto.Resampler(PLAY_RATE)
        @Volatile var playChunks = 0L
        @Volatile var playLastAt = 0L
        // HUD
        val bmps = arrayOf(Bitmap.createBitmap(480, 380, Bitmap.Config.ARGB_8888), Bitmap.createBitmap(480, 380, Bitmap.Config.ARGB_8888))
        var bmpIdx = 0
        val hudBusy = AtomicBoolean(false)
        @Volatile var hudFrames = 0L
        @Volatile var hudSkipped = 0L
        @Volatile var hudNoView = 0L
        @Volatile var hudDrawNsTotal = 0L
        @Volatile var hudDrawNsMax = 0L
        var hudNext = 0L
        @Volatile var hudGen = 0
        var hudSeen = -1L          // 看门狗上次看到的镜片帧数
        var hudRestarts = 0
        // 自动停
        var awaySince = 0L
        var awayWhy = ""
        var lastMetaAt = 0L
        var batStart = -1
        var tempStart = Double.NaN
        val micTap = Taps.Mic { pcm, len, rate, tMs -> val c = pcm.copyOf(len); aud.execute { onMic(this, c, rate, tMs) } }
        val playTap = Taps.Play { pcm, off, len, rate, ch, tMs -> val c = pcm.copyOfRange(off, off + len); aud.execute { onPlay(this, c, rate, ch, tMs) } }
        var wake: PowerManager.WakeLock? = null
        fun err(s: String) { Log.w(TAG, "rec $id：$s"); synchronized(errors) { if (errors.length() < 50) errors.put(Core.wall(System.currentTimeMillis()) + " " + s) } }
        fun durS(): Double = ((if (stopNs > 0) stopNs else SystemClock.elapsedRealtimeNanos()) - t0Ns) / 1e9
    }

    init {
        ctl.execute { runCatching { recoverKilled() }.onFailure { Log.e(TAG, "rec 收尾旧录像异常", it) } }
    }

    // ------------------------------------------------------------------ 指令

    /** 手机 {"cmd":"rec","op":...}。在 rec-ctl 线程上跑（可能要等相机 5 秒），回执由调用方发。 */
    fun command(j: JSONObject): JSONObject = when (val op = j.optString("op", "status")) {
        "start" -> runCtl(9000) { start(Params(j)) }
        "stop" -> runCtl(9000) { stop("phone") ?: JSONObject().put("ok", false).put("code", "IDLE") }
        "status" -> statusJson()
        "list" -> runCtl(5000) { listJson() }
        "delete" -> runCtl(5000) { delete(j.optString("id")) }
        "stat" -> stat(j.optString("id"), j.optString("name"))
        "read", "read_ack", "read_cancel", "srv", "p2p", "join", "leave", "wifi_up", "wifi_down", "net" -> net.command(op, j)
        else -> JSONObject().put("ok", false).put("code", "BAD_OP").put("err", "不认识的 op=$op")
    }

    private fun runCtl(waitMs: Long, block: () -> JSONObject): JSONObject {
        val l = CountDownLatch(1)
        var out: JSONObject? = null
        ctl.execute { try { out = block() } catch (t: Throwable) { out = JSONObject().put("ok", false).put("code", "EXCEPTION").put("err", "${t.javaClass.simpleName}: ${t.message}"); Log.e(TAG, "rec", t) } finally { l.countDown() } }
        if (!l.await(waitMs, TimeUnit.MILLISECONDS)) return JSONObject().put("ok", false).put("code", "TIMEOUT").put("err", "${waitMs}ms 没做完")
        return out ?: JSONObject().put("ok", false).put("code", "EXCEPTION")
    }

    fun isRecording() = take != null
    fun currentId(): String? = take?.id

    fun fileOf(id: String, name: String): File? {
        if (!ID_RE.matches(id) || !NAME_RE.matches(name)) return null
        val f = File(File(root, id), name)
        return if (f.isFile) f else null
    }

    private fun stat(id: String, name: String): JSONObject {
        val f = fileOf(id, name) ?: return JSONObject().put("ok", false).put("code", "NO_FILE")
        val live = take?.id == id
        return JSONObject().put("ok", true).put("bytes", f.length()).put("live", live)
    }

    // ------------------------------------------------------------------ 开录

    private fun freeMb(): Long = runCatching { StatFs(root.path).availableBytes / 1_048_576L }.getOrDefault(-1L)

    private fun batPct(): Int = runCatching {
        val i = app.registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED))!!
        val l = i.getIntExtra(BatteryManager.EXTRA_LEVEL, -1); val s = i.getIntExtra(BatteryManager.EXTRA_SCALE, -1)
        if (l >= 0 && s > 0) l * 100 / s else -1
    }.getOrDefault(-1)

    private fun tempC(): Double = runCatching {
        app.registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED))!!.getIntExtra(BatteryManager.EXTRA_TEMPERATURE, Int.MIN_VALUE).let { if (it == Int.MIN_VALUE) Double.NaN else it / 10.0 }
    }.getOrDefault(Double.NaN)

    private fun charging(): Boolean = runCatching {
        val s = app.registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED))!!.getIntExtra(BatteryManager.EXTRA_STATUS, -1)
        s == BatteryManager.BATTERY_STATUS_CHARGING || s == BatteryManager.BATTERY_STATUS_FULL
    }.getOrDefault(false)

    private fun screenOn(): Boolean = runCatching { (app.getSystemService(Context.POWER_SERVICE) as PowerManager).isInteractive }.getOrDefault(true)

    @SuppressLint("WakelockTimeout")
    @Suppress("DEPRECATION")
    private fun start(p: Params): JSONObject {
        take?.let { return JSONObject().put("ok", false).put("code", "BUSY").put("id", it.id) }
        val cs = core.camStream
        if (!cs.hasPerm()) return JSONObject().put("ok", false).put("code", "CAM").put("err", "没有相机权限")
        val free = freeMb()
        if (free in 0..FREE_MIN_MB) return JSONObject().put("ok", false).put("code", "DISK").put("err", "剩余空间 ${free}MB ≤ ${FREE_MIN_MB}MB")
        val bat = batPct()
        if (bat in 0..BAT_MIN && !charging()) return JSONObject().put("ok", false).put("code", "BATTERY").put("err", "电量 $bat% ≤ $BAT_MIN%")
        val base = SimpleDateFormat("yyyyMMdd_HHmmss", Locale.US).format(Date())
        var id = if (p.tag.isNotEmpty()) "${base}_${p.tag}" else base
        if (File(root, id).exists()) id += "_" + (System.currentTimeMillis() % 1000)
        val dir = File(root, id).apply { mkdirs() }
        val t = Take(id, dir, p)
        // mic.wav 开录就建（固定 16000：眼镜麦克风默认采集率；万一来的是别的采样率就当场重采样），列表里一开始就有它
        t.micRate = 16000; t.mic = WavOut(File(dir, "mic.wav"), 16000); t.micPl = RecProto.MicPlacer(16000)
        t.batStart = bat; t.tempStart = tempC()
        if (p.wake) {
            // 测试用：没人戴时把屏点亮、界面拉到前台（相机只在界面前台时能开）
            runCatching {
                t.wake = (app.getSystemService(Context.POWER_SERVICE) as PowerManager)
                    .newWakeLock(PowerManager.SCREEN_BRIGHT_WAKE_LOCK or PowerManager.ACQUIRE_CAUSES_WAKEUP, "GlassEar:recwake").apply { acquire() }
            }.onFailure { t.err("点亮屏幕失败 ${it.message}") }
            runCatching { app.startActivity(Intent(app, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)) }
            Thread.sleep(800)
        } else {
            runCatching { t.wake = (app.getSystemService(Context.POWER_SERVICE) as PowerManager).newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "GlassEar:rec").apply { acquire() } }
        }
        try {
            // 相机尺寸 / 转正角度 / 时间戳时基
            val plan = cs.recPlan(p.w, p.h)
            t.plan = plan
            if (plan.has("err")) return abort(t, "CAM", plan.optString("err"))
            t.srcW = plan.optInt("w"); t.srcH = plan.optInt("h")
            val rot = plan.optInt("rot")
            val portrait = rot == 90 || rot == 270
            val (pw, ph) = if (portrait) Pair(t.srcH, t.srcW) else Pair(t.srcW, t.srcH)
            if (SegEncoder.supports(pw, ph)) { t.outW = pw; t.outH = ph; t.rotApplied = rot; t.rotMeta = 0 }
            else { t.outW = t.srcW; t.outH = t.srcH; t.rotApplied = 0; t.rotMeta = rot; t.err("编码器不支持 ${pw}x$ph，改横图 + mp4 旋转标记 $rot") }
            val tsReal = plan.optBoolean("ts_realtime", false)
            val camEnc = SegEncoder("cam", t.outW, t.outH, p.fps, p.kbps, p.segS * 1_000_000_000L, dir, t.rotMeta,
                toElapsedNs = { us -> us * 1000 }, onSeg = { s, closed -> onSeg(t, s, closed) }, onErr = { t.err(it) })
            camEnc.start()
            t.camEnc = camEnc
            val gl = CamGl(camEnc.inputSurface, t.outW, t.outH, t.srcW, t.srcH, if (t.rotApplied != 0) t.rotApplied else 0, p.fps,
                camTsToElapsed = { ts -> if (tsReal) ts else ts + t.monoOff })
            gl.start()?.let { return abort(t, "CAM", it) }
            t.gl = gl
            cs.setRec(CamStream.RecOut(gl.camSurface!!, t.srcW, t.srcH, p.fps))
            // 等第一帧（最多 5 秒）
            val until = SystemClock.elapsedRealtime() + 5000
            while (gl.frames == 0L && SystemClock.elapsedRealtime() < until) Thread.sleep(50)
            if (gl.frames == 0L) {
                val st = cs.statusJson()
                return abort(t, "CAM", "5 秒没拿到相机帧：cam ${st.optString("state")} ${st.optString("reason")}" + (gl.err?.let { "；$it" } ?: ""))
            }
            // take 要先挂上再起镜片循环：主线程那个循环第一下就查 take === t，晚挂会让循环当场退出、整条录像没镜片
            // （真机：刚重装完主线程闲，开录就撞上了，hud 0 帧）
            take = t
            if (p.hud) startHud(t)
            Taps.mic.add(t.micTap)
            Taps.play.add(t.playTap)
            writeMeta(t)
            ctl.execute { watch(t) }
            core.note("录像开始 $id ${t.outW}x${t.outH}@${p.fps} ${p.kbps}kbps" + (if (p.hud) " + 镜片" else ""))
            return JSONObject().put("ok", true).put("id", id).put("w", p.w).put("h", p.h).put("fps", p.fps).put("hud", p.hud)
                .put("started_wall_ms", t.t0Wall).put("cam_w", t.srcW).put("cam_h", t.srcH).put("out_w", t.outW).put("out_h", t.outH)
                .put("rotation_applied", t.rotApplied).put("rotation_meta", t.rotMeta).put("codec", camEnc.codecName)
                .put("first_frame_ms", (SystemClock.elapsedRealtimeNanos() - t.t0Ns) / 1_000_000)
        } catch (e: Throwable) {
            Log.e(TAG, "rec start", e)
            return abort(t, "CAM", "${e.javaClass.simpleName}: ${e.message}")
        }
    }

    private fun abort(t: Take, code: String, err: String): JSONObject {
        runCatching { core.camStream.setRec(null) }
        runCatching { t.gl?.stop() }
        runCatching { t.camEnc?.stop(500) }
        runCatching { t.hudEnc?.stop(500) }
        runCatching { t.play.close() }
        runCatching { t.wake?.let { if (it.isHeld) it.release() } }
        runCatching { t.dir.deleteRecursively() }
        if (take === t) take = null
        Log.w(TAG, "rec 开录失败 $code $err")
        return JSONObject().put("ok", false).put("code", code).put("err", err).put("plan", t.plan)
    }

    private fun onSeg(t: Take, s: SegInfo, closed: Boolean) {
        synchronized(t.segs) { if (!closed) t.segs.add(s) }
        if (closed) ctl.execute { runCatching { writeMeta(t) } }
    }

    // ------------------------------------------------------------------ 镜片画面

    private fun startHud(t: Take) {
        val p = t.p
        val (w, h) = if (SegEncoder.supports(480, 380)) Pair(480, 380) else Pair(480, 384)
        t.hudW = w; t.hudH = h
        val enc = SegEncoder("hud", w, h, p.hudFps, p.hudKbps, p.segS * 1_000_000_000L, t.dir, 0,
            toElapsedNs = { us -> us * 1000 + t.monoOff }, onSeg = { s, closed -> onSeg(t, s, closed) }, onErr = { t.err(it) })
        enc.start()
        t.hudEnc = enc
        hudLoop(t)
    }

    /** 主线程按 hud_fps 画镜片的循环。重起时 hudGen 加一，旧循环自己退。 */
    private fun hudLoop(t: Take) {
        val p = t.p
        val gen = ++t.hudGen
        t.hudBusy.set(false)
        t.hudNext = SystemClock.uptimeMillis()
        main.post(object : Runnable {
            override fun run() {
                if (take !== t || t.state != "recording" || gen != t.hudGen) return
                hudFrame(t)
                val period = 1000L / p.hudFps
                t.hudNext += period
                val now = SystemClock.uptimeMillis()
                if (t.hudNext < now - period) t.hudNext = now        // 落后太多就别追
                main.postAtTime(this, t.hudNext)
            }
        })
    }

    /** 主线程：把整个内容视图画到位图（软件画布），再交给 rec-hud 线程贴到编码器 Surface。 */
    private fun hudFrame(t: Take) {
        if (!t.hudBusy.compareAndSet(false, true)) { t.hudSkipped++; return }
        val bm = t.bmps[t.bmpIdx]; t.bmpIdx = t.bmpIdx xor 1
        val t0 = System.nanoTime()
        try {
            bm.eraseColor(Color.BLACK)
            val v = hudSrc?.get()
            if (v != null && v.isAttachedToWindow && v.width > 0 && v.height > 0) {
                val c = Canvas(bm)
                c.scale(bm.width.toFloat() / v.width, bm.height.toFloat() / v.height)
                v.draw(c)
            } else t.hudNoView++
        } catch (e: Throwable) {
            t.hudNoView++
            if (t.hudNoView < 3) t.err("画镜片 ${e.javaClass.simpleName}: ${e.message}")
        }
        val dt = System.nanoTime() - t0
        t.hudDrawNsTotal += dt; if (dt > t.hudDrawNsMax) t.hudDrawNsMax = dt
        val enc = t.hudEnc ?: run { t.hudBusy.set(false); return }
        hudH.post {
            try {
                val s = enc.inputSurface
                val c = s.lockHardwareCanvas()
                try { c.drawColor(Color.BLACK); c.drawBitmap(bm, 0f, 0f, null) } finally { s.unlockCanvasAndPost(c) }
                t.hudFrames++
            } catch (e: Throwable) {
                if (t.hudFrames < 3) t.err("镜片贴帧 ${e.javaClass.simpleName}: ${e.message}")
            } finally { t.hudBusy.set(false) }
        }
    }

    // ------------------------------------------------------------------ 声音（aud 线程）

    private fun onMic(t: Take, pcm: ByteArray, rate: Int, tMs: Long) {
        if (t.state != "recording") return
        try {
            if (t.mic == null) { t.micRate = rate; t.mic = WavOut(File(t.dir, "mic.wav"), rate); t.micPl = RecProto.MicPlacer(rate) }
            val w = t.mic!!; val pl = t.micPl!!
            val data = if (rate == t.micRate) pcm else {
                if (t.micChunks == 0L || t.micRsRate != rate) t.err("麦克风采样率 $rate，重采样成 ${t.micRate} 写进 mic.wav")
                t.micRsRate = rate
                val rs = t.micRs ?: RecProto.Resampler(t.micRate).also { t.micRs = it }
                RecProto.toBytes(rs.process(RecProto.toMono(pcm, 0, pcm.size, 1), rate))
            }
            val n = data.size / 2
            val pad = pl.place((tMs - t.t0Wall) * 1_000_000L, n)
            if (pad > 0) w.silence(pad)
            w.write(data)
            t.micChunks++; t.micLastAt = SystemClock.elapsedRealtime()
        } catch (e: Throwable) { if (t.micChunks < 3) t.err("写 mic.wav ${e.message}") }
    }

    private fun onPlay(t: Take, pcm: ByteArray, rate: Int, ch: Int, tMs: Long) {
        if (t.state != "recording") return
        try {
            val mono = RecProto.toMono(pcm, 0, pcm.size, ch)
            val res = t.resamp.process(mono, rate)
            if (res.isEmpty()) return
            val pad = t.playPl.place((tMs - t.t0Wall) * 1_000_000L, res.size)
            if (pad > 0) t.play.silence(pad)
            t.play.write(RecProto.toBytes(res))
            t.playChunks++; t.playLastAt = SystemClock.elapsedRealtime()
        } catch (e: Throwable) { if (t.playChunks < 3) t.err("写 play.wav ${e.message}") }
    }

    // ------------------------------------------------------------------ 看门狗（ctl 线程，每 2 秒）

    private fun watch(t: Take) {
        if (take !== t) return
        val now = SystemClock.elapsedRealtime()
        val why: String? = when {
            t.durS() >= t.p.maxMin * 60.0 -> "max_min（录满 ${t.p.maxMin} 分钟）"
            batPct().let { it in 0..BAT_MIN } && !charging() -> "battery（电量 ≤ $BAT_MIN%）"
            freeMb().let { it in 0..FREE_MIN_MB } -> "disk（剩余空间 ≤ ${FREE_MIN_MB}MB）"
            else -> null
        }
        if (why != null) { stop(why); return }
        val away = when {
            !screenOn() -> "screen_off"
            !core.resumed -> "background"
            core.camStream.state != "running" -> "cam_${core.camStream.state}"
            else -> ""
        }
        if (away.isEmpty()) t.awaySince = 0L
        else {
            if (t.awaySince == 0L || t.awayWhy != away) { if (t.awaySince == 0L) t.awaySince = now; t.awayWhy = away; t.err("画面中断：$away") }
            if (now - t.awaySince >= AWAY_MS) { stop("$away（屏灭 / 摘下 / 相机丢了满 30 秒）"); return }
        }
        // 镜片看门狗：两轮（4 秒）帧数没动、画面又没中断 → 重起画帧循环（主线程循环意外退了 / 卡住时兜底）
        if (t.p.hud && t.hudEnc != null && away.isEmpty()) {
            if (t.hudSeen == t.hudFrames && t.hudSeen >= 0) {
                t.hudRestarts++
                if (t.hudRestarts <= 5) { t.err("镜片 4 秒没出帧，重起画帧循环（第 ${t.hudRestarts} 次）"); main.post { hudLoop(t) } }
            }
            t.hudSeen = t.hudFrames
        }
        aud.execute { runCatching { t.mic?.patch(); t.play.patch() } }
        if (now - t.lastMetaAt >= 10_000) writeMeta(t)
        ctl.schedule({ runCatching { watch(t) }.onFailure { Log.e(TAG, "rec watch", it) } }, 2000, TimeUnit.MILLISECONDS)
    }

    // ------------------------------------------------------------------ 停录

    /** 停录（ctl 线程）。没在录返回 null。 */
    private fun stop(reason: String): JSONObject? {
        val t = take ?: return null
        t.stopReason = reason
        t.sensor = core.camStream.recSensorJson()
        t.stopNs = SystemClock.elapsedRealtimeNanos()
        Taps.mic.remove(t.micTap)
        Taps.play.remove(t.playTap)
        runCatching { core.camStream.setRec(null) }
        runCatching { t.gl?.stop() }
        runCatching { t.camEnc?.stop() }
        t.state = "stopping"
        runCatching { t.hudEnc?.stop() }
        // 声音补静音到停录时刻、回填 wav 头
        val l = CountDownLatch(1)
        aud.execute {
            try {
                val endRel = t.stopNs - t.t0Ns
                if (t.mic == null) { t.micRate = 16000; t.mic = WavOut(File(t.dir, "mic.wav"), 16000); t.micPl = RecProto.MicPlacer(16000) }
                t.micPl!!.padTo(endRel).let { if (it > 0) t.mic!!.silence(it) }
                t.playPl.padTo(endRel).let { if (it > 0) t.play.silence(it) }
                t.mic?.close(); t.play.close()
            } catch (e: Throwable) { t.err("收尾声音 ${e.message}") } finally { l.countDown() }
        }
        l.await(5000, TimeUnit.MILLISECONDS)
        t.state = "done"
        take = null
        runCatching { t.wake?.let { if (it.isHeld) it.release() } }
        writeMeta(t)
        val files = filesJson(t.dir)
        var bytes = 0L; for (i in 0 until files.length()) bytes += files.getJSONObject(i).optLong("bytes")
        val r = JSONObject().put("ok", true).put("id", t.id).put("dur_s", Math.round(t.durS() * 10) / 10.0).put("bytes", bytes)
            .put("files", files).put("stop_reason", reason).put("errors", t.errors)
            .put("bat_start", t.batStart).put("bat_end", batPct()).put("temp_start", t.tempStart).put("temp_end", tempC())
        lastStop = r
        core.note("录像停了 ${t.id} ${r.optDouble("dur_s")} 秒（$reason）")
        if (reason != "phone") core.report(JSONObject(r.toString()).put("t", "rec_state").put("state", "stopped"))
        return r
    }

    /** 进程退出时尽量收尾（来得及多少算多少）。 */
    fun shutdown() {
        if (take != null) runCtl(6000) { stop("shutdown（GlassEar 退出）") ?: JSONObject() }
        net.shutdown()
    }

    // ------------------------------------------------------------------ meta / 列表

    private fun segJson(t: Take, s: SegInfo): JSONObject {
        val hud = s.kind == "hud"
        val span = s.endNs - s.startNs
        return JSONObject().put("name", s.file.name).put("kind", s.kind).put("seg", s.seg).put("start_ns", s.startNs).put("end_ns", s.endNs)
            .put("frames", s.frames).put("w", if (hud) t.hudW else t.outW).put("h", if (hud) t.hudH else t.outH)
            .put("fps", if (s.frames > 1 && span > 0) Math.round((s.frames - 1) * 1e11 / span) / 100.0 else 0.0)
            .put("fps_target", if (hud) t.p.hudFps else t.p.fps)
            .put("rotation_applied", if (hud) 0 else t.rotApplied).put("rotation_meta", if (hud) 0 else t.rotMeta)
            .put("closed", s.closed).put("ok", s.closed).put("bytes", if (s.closed) s.bytes else s.file.length())
    }

    private fun writeMeta(t: Take) {
        t.lastMetaAt = SystemClock.elapsedRealtime()
        val files = JSONArray()
        synchronized(t.segs) { for (s in t.segs) files.put(segJson(t, s)) }
        val mr = if (t.micRate > 0) t.micRate else 16000
        val gaps = JSONArray()
        t.micPl?.let { pl -> for (g in pl.gaps.toList()) gaps.put(JSONArray().put(t.t0Ns + g[0] * 1_000_000_000L / mr).put(t.t0Ns + g[1] * 1_000_000_000L / mr)) }
        val m = JSONObject().put("id", t.id).put("app_ver", BuildConfig.VERSION_NAME).put("t0_wall_ms", t.t0Wall).put("t0_elapsed_ns", t.t0Ns)
            .put("state", t.state).put("params", t.p.json()).put("cam_plan", t.plan)
            .put("cam_src", "${t.srcW}x${t.srcH}").put("files", files)
            .put("mic", JSONObject().put("rate", mr).put("start_ns", t.t0Ns).put("samples", t.mic?.samples ?: 0).put("gaps", gaps)
                .put("chunks", t.micChunks).put("note", "没开麦的时段是静音空档（gaps）"))
            .put("play", JSONObject().put("rate", PLAY_RATE).put("start_ns", t.t0Ns).put("samples", t.play.samples)
                .put("latency_ms_est", t.p.latencyMs).put("runs", t.playPl.runs).put("chunks", t.playChunks))
            .put("hud", JSONObject().put("on", t.p.hud).put("frames", t.hudFrames).put("skipped", t.hudSkipped).put("no_view", t.hudNoView)
                .put("draw_ms_avg", if (t.hudFrames > 0) Math.round(t.hudDrawNsTotal / 1e4 / maxOf(1L, t.hudFrames + t.hudSkipped)) / 100.0 else 0.0)
                .put("draw_ms_max", Math.round(t.hudDrawNsMax / 1e4) / 100.0))
            .put("cam_gl", camGlJson(t))
            .put("stop_reason", t.stopReason).put("stop_ns", if (t.stopNs > 0) t.stopNs else JSONObject.NULL)
            .put("updated_ns", SystemClock.elapsedRealtimeNanos())
            .put("bat_start", t.batStart).put("temp_start", t.tempStart)
            .put("errors", JSONArray(synchronized(t.errors) { t.errors.toString() }))
        atomicWrite(File(t.dir, "meta.json"), m.toString(1))
    }

    private fun atomicWrite(f: File, s: String) {
        val tmp = File(f.parentFile, f.name + ".tmp")
        tmp.writeText(s)
        if (!tmp.renameTo(f)) { f.delete(); tmp.renameTo(f) }
    }

    private fun filesJson(dir: File): JSONArray {
        val a = JSONArray()
        (dir.listFiles() ?: emptyArray()).filter { it.isFile && NAME_RE.matches(it.name) }.sortedBy { it.name }
            .forEach { a.put(JSONObject().put("name", it.name).put("bytes", it.length())) }
        return a
    }

    private fun listJson(): JSONObject {
        val arr = JSONArray()
        (root.listFiles() ?: emptyArray()).filter { it.isDirectory && ID_RE.matches(it.name) }.sortedBy { it.name }.forEach { d ->
            val meta = runCatching { JSONObject(File(d, "meta.json").readText()) }.getOrNull()
            val files = filesJson(d)
            var bytes = 0L; for (i in 0 until files.length()) bytes += files.getJSONObject(i).optLong("bytes")
            val live = take?.id == d.name
            val dur = when {
                live -> take!!.durS()
                meta == null -> 0.0
                !meta.isNull("stop_ns") && meta.has("stop_ns") -> (meta.optLong("stop_ns") - meta.optLong("t0_elapsed_ns")) / 1e9
                else -> (meta.optLong("updated_ns") - meta.optLong("t0_elapsed_ns")) / 1e9
            }
            var allOk = true
            meta?.optJSONArray("files")?.let { fs -> for (i in 0 until fs.length()) if (!fs.getJSONObject(i).optBoolean("ok", false)) allOk = false }
            arr.put(JSONObject().put("id", d.name).put("dur_s", Math.round(dur * 10) / 10.0).put("bytes", bytes).put("files", files)
                .put("complete", !live && meta?.optString("state") == "done" && allOk).put("state", if (live) "recording" else meta?.optString("state") ?: "no_meta")
                .put("stop_reason", meta?.optString("stop_reason") ?: ""))
        }
        return JSONObject().put("ok", true).put("takes", arr).put("free_mb", freeMb())
    }

    private fun delete(id: String): JSONObject {
        if (!ID_RE.matches(id)) return JSONObject().put("ok", false).put("code", "BAD_ID")
        if (take?.id == id) return JSONObject().put("ok", false).put("code", "BUSY").put("id", id).put("err", "正在录这一条，先停")
        val d = File(root, id)
        if (!d.isDirectory) return JSONObject().put("ok", false).put("code", "NO_TAKE")
        val ok = d.deleteRecursively()
        return JSONObject().put("ok", ok).put("id", id).put("free_mb", freeMb())
    }

    /** 录像那路的诊断：GL 帧数 / 丢帧 / 每帧 GL 耗时、相机框架是否已转正、传感器帧时长与曝光（停录后保留最后读数） */
    private fun camGlJson(t: Take): JSONObject {
        val g = t.gl
        val o = JSONObject().put("frames", g?.frames ?: 0).put("dropped", g?.dropped ?: 0).put("st_rotated", g?.stRotated ?: JSONObject.NULL)
        if (g != null && g.frames > 0) o.put("gl_ms_avg", Math.round(g.procMsSum / g.frames * 100) / 100.0).put("gl_ms_max", Math.round(g.procMsMax * 100) / 100.0)
        if (t.stopNs == 0L) t.sensor = core.camStream.recSensorJson()
        return o.put("sensor", t.sensor ?: JSONObject.NULL)
    }

    fun statusJson(): JSONObject {
        val t = take
        val o = JSONObject().put("ok", true).put("recording", t != null).put("id", t?.id ?: JSONObject.NULL)
            .put("free_mb", freeMb()).put("bat_pct", batPct()).put("temp_c", tempC())
        runCatching { val l = net.lanJson(); o.put("lan_ip", l.opt("lan_ip")).put("lan_url", l.opt("lan_url")).put("lan_ssid", l.opt("lan_ssid") ?: JSONObject.NULL) }
        if (t != null) {
            var bytes = 0L
            synchronized(t.segs) { for (s in t.segs) bytes += if (s.closed) s.bytes else s.file.length() }
            bytes += File(t.dir, "mic.wav").length() + File(t.dir, "play.wav").length()
            val now = SystemClock.elapsedRealtime()
            o.put("dur_s", Math.round(t.durS() * 10) / 10.0).put("bytes", bytes).put("seg", t.camEnc?.segNow ?: -1).put("hud", t.p.hud)
                .put("mic_live", t.micLastAt > 0 && now - t.micLastAt < 3000).put("play_live", t.playLastAt > 0 && now - t.playLastAt < 3000)
                .put("cam_frames", t.gl?.frames ?: 0).put("cam_dropped", t.gl?.dropped ?: 0).put("cam_gl", camGlJson(t))
                .put("cam_last_ms", t.gl?.lastRxElapsed?.let { if (it > 0) now - it else -1 } ?: -1)
                .put("hud_frames", t.hudFrames).put("hud_skipped", t.hudSkipped).put("hud_no_view", t.hudNoView)
                .put("hud_draw_ms_avg", if (t.hudFrames > 0) Math.round(t.hudDrawNsTotal / 1e4 / maxOf(1L, t.hudFrames + t.hudSkipped)) / 100.0 else 0.0)
                .put("hud_draw_ms_max", Math.round(t.hudDrawNsMax / 1e4) / 100.0)
                .put("away", t.awayWhy.takeIf { t.awaySince > 0 } ?: "").put("cam_state", core.camStream.state)
                .put("bat_start", t.batStart).put("temp_start", t.tempStart).put("params", t.p.json())
                .put("errors", JSONArray(synchronized(t.errors) { t.errors.toString() }))
        } else {
            o.put("dur_s", 0).put("bytes", 0).put("seg", -1).put("hud", false).put("mic_live", false).put("errors", JSONArray())
            lastStop?.let { o.put("last_stop", it) }
        }
        return o.put("net", net.summaryJson())
    }

    fun summaryJson(): JSONObject {
        val t = take ?: return JSONObject().put("on", false)
        return JSONObject().put("on", true).put("id", t.id).put("dur_s", Math.round(t.durS())).put("seg", t.camEnc?.segNow ?: -1)
            .put("away", t.awayWhy.takeIf { t.awaySince > 0 } ?: "")
    }

    // ------------------------------------------------------------------ 被杀后的收尾

    private fun recoverKilled() {
        for (d in root.listFiles() ?: emptyArray()) {
            if (!d.isDirectory || d.name == take?.id) continue
            val mf = File(d, "meta.json")
            val meta = runCatching { JSONObject(mf.readText()) }.getOrNull() ?: continue
            if (meta.optString("state") != "recording") continue
            val t0 = meta.optLong("t0_elapsed_ns")
            val files = meta.optJSONArray("files") ?: JSONArray().also { meta.put("files", it) }
            val seen = HashSet<String>()
            var lastNs = meta.optLong("updated_ns", t0)
            for (i in 0 until files.length()) {
                val fo = files.getJSONObject(i)
                seen.add(fo.optString("name"))
                val f = File(d, fo.optString("name"))
                val ok = f.isFile && mp4Ok(f)
                fo.put("ok", ok).put("bytes", f.length())
                if (ok) lastNs = maxOf(lastNs, fo.optLong("end_ns"))
                if (!fo.optBoolean("closed")) fo.put("note", if (ok) "收尾时已写完" else "进程被杀时正在写，没收尾（播不了）")
            }
            // 最后一次写 meta 之后才开的段：meta 里没有，补一条
            for (f in (d.listFiles() ?: emptyArray()).sortedBy { it.name }) {
                val m = Regex("^(cam|hud)_(\\d{3})\\.mp4$").find(f.name) ?: continue
                if (f.name in seen) continue
                files.put(JSONObject().put("name", f.name).put("kind", m.groupValues[1]).put("seg", m.groupValues[2].toInt())
                    .put("bytes", f.length()).put("ok", mp4Ok(f)).put("closed", false).put("note", "最后一次写 meta 之后才开的段"))
            }
            // 两条 wav：补头，并用静音补到最后已知时刻（mic 没开过就建一条全静音的），保证从 t0 起、时长一致
            val endRel = (lastNs - t0).coerceAtLeast(0)
            for (n in listOf("mic.wav", "play.wav")) {
                val f = File(d, n)
                val rate = if (n == "play.wav") PLAY_RATE else meta.optJSONObject("mic")?.optInt("rate", 16000) ?: 16000
                runCatching {
                    RandomAccessFile(f, "rw").use { raf ->
                        if (raf.length() < 44) { raf.setLength(0); raf.write(RecProto.wavHeader(rate, 1, 0)) }
                        var data = (raf.length() - 44) / 2 * 2
                        val want = endRel * rate / 1_000_000_000L * 2
                        if (want > data) { raf.setLength(44 + want); data = want }
                        raf.seek(0); raf.write(RecProto.wavHeader(rate, 1, data))
                        val k = if (n == "play.wav") "play" else "mic"
                        (meta.optJSONObject(k) ?: JSONObject().also { meta.put(k, it) }).put("rate", rate).put("samples", data / 2)
                    }
                }
            }
            meta.put("stop_ns", lastNs)
            meta.put("state", "killed").put("stop_reason", "killed（GlassEar 进程被杀 / 没电；最后一段可能不完整）")
            meta.optJSONArray("errors")?.put(Core.wall(System.currentTimeMillis()) + " 下次启动时收尾")
            atomicWrite(mf, meta.toString(1))
            Log.w(TAG, "rec：收尾被杀的录像 ${d.name}")
        }
    }

    /** mp4 顶层有 moov + mdat 才算能播。 */
    private fun mp4Ok(f: File): Boolean = runCatching {
        RandomAccessFile(f, "r").use { raf ->
            val boxes = ArrayList<Pair<String, Long>>()
            var pos = 0L
            val len = raf.length()
            val hdr = ByteArray(16)
            while (pos + 8 <= len && boxes.size < 64) {
                raf.seek(pos); raf.readFully(hdr, 0, 8)
                var size = ((hdr[0].toLong() and 0xFF) shl 24) or ((hdr[1].toLong() and 0xFF) shl 16) or ((hdr[2].toLong() and 0xFF) shl 8) or (hdr[3].toLong() and 0xFF)
                val type = String(hdr, 4, 4, Charsets.ISO_8859_1)
                if (size == 1L) { raf.readFully(hdr, 8, 8); size = 0; for (k in 8 until 16) size = (size shl 8) or (hdr[k].toLong() and 0xFF) }
                else if (size == 0L) size = len - pos
                if (size < 8) break
                boxes.add(Pair(type, size))
                pos += size
            }
            RecProto.mp4Complete(boxes) && pos <= len
        }
    }.getOrDefault(false)
}
