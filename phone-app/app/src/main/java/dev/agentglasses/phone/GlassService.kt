package dev.agentglasses.phone

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.PowerManager
import android.os.Process
import android.os.SystemClock
import com.rokid.cxr.session.AiInterceptMode
import com.rokid.cxr.session.CloseReason
import com.rokid.cxr.session.CxrSession
import com.rokid.cxr.session.CxrSessionManager
import com.rokid.cxr.session.GlassesInfo
import com.rokid.cxr.session.IAudioCallback
import com.rokid.cxr.session.ICustomCmdSessionCallback
import com.rokid.cxr.session.IGlassesEventListener
import com.rokid.cxr.session.IImageCallback
import com.rokid.cxr.session.ISessionLifecycleCbk
import com.rokid.cxr.session.PausedReason
import com.rokid.cxr.session.SessionConfig
import com.rokid.cxr.session.SessionErrorCode
import com.rokid.cxr.session.SessionResult
import com.rokid.cxr.session.SessionState
import com.rokid.cxr.session.SessionTimeouts
import com.rokid.cxr.session.SessionType
import com.rokid.cxr.session.TerminatingReason
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.util.concurrent.CountDownLatch
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit
import java.util.concurrent.TimeoutException

/**
 * 前台服务：持有一个会话（mode=view → CUSTOM_VIEW；mode=app → CUSTOM_APP，拉起眼镜端小程序 dev.agentglasses.ear）
 * + 本机 HTTP（127.0.0.1:8765）。
 * 所有 SDK 调用都包 try/catch，异常写进事件；蓝牙断开时 SDK 自动 Paused，接口如实返回状态。
 */
class GlassService : Service() {

    companion object {
        const val ACTION_START = "dev.agentglasses.phone.START"
        const val ACTION_STOP = "dev.agentglasses.phone.STOP"
        const val ACTION_RECONNECT = "dev.agentglasses.phone.RECONNECT"
        const val EXTRA_TOKEN = "token"
        const val PREFS = "glassphone"
        const val PREF_TOKEN = "token"
        private const val NOTIF_ID = 1
        private const val CHANNEL_ID = "glassphone"
        val TEXT_MODES = listOf("patch", "patch1", "full", "reopen")
        /** 0.6.0 /text roll：眼镜回执里提到顶层的字段（大脑看 roll_seq 确认显示到哪一帧）。 */
        /** 0.7.0 /hud：眼镜回执里提到顶层的字段。 */
        val HUD_REPLY_KEYS = listOf("hud_ok", "skin", "changed", "boot", "reset", "ui")
        val ROLL_REPLY_KEYS = listOf("roll_seq", "fast_px", "content_w", "roll_px", "roll_cols_fit", "roll_dropped",
            "roll_dropped_total", "roll_lines_shown", "roll_edit", "note_px", "note_lines")

        /** 自动重连退避：第 1..5 次分别等 2/5/10/30/60 秒，之后每 60 秒一次。 */
        val AUTO_BACKOFF_MS = longArrayOf(2_000, 5_000, 10_000, 30_000, 60_000)
        /**
         * 眼镜没戴时等戴上；会话断着收不到佩戴事件（实测），只能定时兜底探测。
         * 默认 10 秒（原 60 秒太慢）；运行时可用 POST /autoreconnect?probe_ms=N 调。
         */
        const val AUTO_WEAR_PROBE_MS = 10_000L
        /** 自动重建时等 onConnectResult 的时间。 */
        const val AUTO_CONNECT_WAIT_MS = 25_000L
        /** 0.5.3 冷启动一步里等装包回调最多多久（实测 8.8 秒，1.25MB 走蓝牙） */
        const val INSTALL_WAIT_MS = 60_000L
        /** 会话模式：view = CUSTOM_VIEW（原有全部功能）；app = CUSTOM_APP（眼镜端小程序 GlassEar）。 */
        val MODES = listOf("view", "app")
        /** CUSTOM_APP 的连接超时：首次要经 Hi Rokid 把 APK 传进眼镜再安装，30 秒默认值不够。 */
        const val APP_CONNECT_TIMEOUT_MS = 120_000L

        @Volatile var instance: GlassService? = null
            private set
    }

    private val main = Handler(Looper.getMainLooper())
    private val worker = Executors.newSingleThreadExecutor { r -> Thread(r, "glass-worker").apply { isDaemon = true } }

    // ---------------------------------------------------------------- 0.7.1 手机定位（GET /location）
    val location by lazy { PhoneLocation(this) }
    /** 前台服务现在带没带 location 类型（带了才能在灭屏 / 后台时用「使用期间」的定位权限）。 */
    @Volatile var fgsLocation = false
        private set

    private fun startFgs(withLocation: Boolean, from: String): Boolean {
        val type = ServiceInfo.FOREGROUND_SERVICE_TYPE_CONNECTED_DEVICE or
            (if (withLocation) ServiceInfo.FOREGROUND_SERVICE_TYPE_LOCATION else 0)
        return try {
            startForeground(NOTIF_ID, buildNotif(if (from == "onCreate") "启动中…" else "会话 ${AppState.sessionState} | HTTP ${AppState.httpInfo}"), type)
            fgsLocation = withLocation
            if (withLocation) AppState.log("loc", "前台服务带上 location 类型（$from）")
            true
        } catch (t: Throwable) {
            AppState.logErr("loc", "前台服务加 location 类型失败（$from；安卓 14 要求 App 在前台时加：打开一次 GlassPhone 即可）", t)
            false
        }
    }

    /** 有定位权限、前台服务还没带 location 类型 → 补上（App 回前台、授权回调、/location 请求时调；失败不要紧，前台时还能定位）。 */
    fun refreshFgsLocation(from: String): Boolean {
        if (fgsLocation) return true
        if (!location.hasAny()) return false
        // 后台补（/location 请求）多半会被安卓 14 拒：失败后 10 分钟内不再从后台试，免得每次定位都刷一行错
        if (from == "http" && SystemClock.elapsedRealtime() - fgsFailAt < 600_000L && fgsFailAt > 0) return false
        val ok = startFgs(true, from)
        if (!ok) fgsFailAt = SystemClock.elapsedRealtime()
        return ok
    }
    @Volatile private var fgsFailAt = 0L
    private lateinit var mgr: CxrSessionManager
    private var http: GlassHttp? = null
    private var wakeLock: PowerManager.WakeLock? = null
    @Volatile private var logcatProc: java.lang.Process? = null

    private val sessionLock = Any()
    @Volatile var session: CxrSession? = null
        private set
    @Volatile var generation = 0
        private set
    @Volatile private var connectLatch: CountDownLatch? = null
    @Volatile var aiMode: AiInterceptMode = AiInterceptMode.ALLOW_WITH_PAUSE
        private set

    /** 会话模式 view | app（/mode 切换，自动重连按当前模式重建）。 */
    @Volatile var mode = "view"
        private set
    @Volatile var appPkg = EarLink.GLASS_PKG
        private set
    @Volatile var appActivity = EarLink.GLASS_ACTIVITY
        private set
    /** 是否带 APK 路径（带了：没装就经 Hi Rokid 上传安装；不带：只启动已装的）。 */
    @Volatile var appWithApk = true
        private set
    lateinit var ear: EarLink
        private set
    lateinit var earPlay: EarPlay
        private set
    /** app 模式下最后一次发到眼镜的文字指令（两区合并后的完整状态），自动重连后重发。 */
    @Volatile private var lastAppText: JSONObject? = null
    /** 0.7.0：按字段合并后的 hud 整份状态（proto Hud.merge，和眼镜同一份逻辑）；眼镜小程序重拉后整份重发。 */
    @Volatile private var lastHud: dev.agentglasses.proto.Hud.State = dev.agentglasses.proto.Hud.EMPTY
    /** 两区当前内容（app 模式发给小程序；view 模式拼成一页）。 */
    @Volatile private var appFast = ""
    @Volatile private var appSlow = ""
    @Volatile private var viewFast = ""
    @Volatile private var viewSlow = ""
    /** 用户想开着眼镜端录音（/ear/start 记下指令，/ear/stop 清掉），自动重连后重发。 */
    @Volatile var earWanted: JSONObject? = null
        private set
    /**
     * 0.7.4 连续取帧的持有者（引用计数）：POST /ear/cam?on=1&owner=walk 登记、on=0&owner=walk 释放，全部释放才关眼镜相机。
     * 每个持有者带自己的参数、租期（lease_s，默认 60 秒；0 = 不过期）和最近一次碰（/ear/cam 或 /ear/frame?owner=）的时刻：
     * 超租期没碰就当它挂了，自动释放 —— 大脑挂了眼镜也不会一直开着相机耗电。眼镜小程序重拉 / 自动重连后按合并参数重发。
     */
    class CamHolder(val owner: String, val params: JSONObject, @Volatile var touchAt: Long, val leaseMs: Long, val since: Long)
    private val camHolders = LinkedHashMap<String, CamHolder>()
    private val camLock = Any()
    private val hidSeq = java.util.concurrent.atomic.AtomicLong(System.currentTimeMillis() % 1_000_000L * 1000L)
    @Volatile private var camStaleSentAt = 0L
    private val svcStartedAt = System.currentTimeMillis()
    /** 眼镜没戴时兜底探测间隔（运行时可调）。 */
    @Volatile var autoWearProbeMs = AUTO_WEAR_PROBE_MS
        private set
    @Volatile private var glassApkCopied = false

    /** 当前会话的初始界面（reconnect 时沿用）。 */
    @Volatile var currentViewData: String = ViewJson.fullPage("GlassPhone 已连接")

    val audio = AudioRing()
    /** 0.7.6 第一视角录像：/ear/rec/… 的手机这头（转眼镜 + 拉文件三条路） */
    val recPull by lazy { RecPull(this) }
    @Volatile var audioStreaming = false
    lateinit var speaker: Speaker
        private set

    private val photoMutex = Any()
    @Volatile private var pendingPhoto: PhotoWait? = null
    @Volatile var lastPhoto: ByteArray? = null
    @Volatile var lastPhotoAt = 0L
    @Volatile var lastPhotoLatencyMs = -1L
    @Volatile var glassesInfo: GlassesInfo? = null
    @Volatile var lastView: JSONObject? = null

    // ---- 自动重连状态：autoXxx 只在主线程改（回调线程一律 post 到 main），真正的关旧建新在 worker 上串行跑
    @Volatile var autoEnabled = true
        private set
    /** 本轮已尝试次数（成功后清零）。 */
    @Volatile var autoAttempts = 0
        private set
    @Volatile var autoLastReason: String? = null
        private set
    @Volatile var autoLastResult: String? = null
        private set
    @Volatile var autoWaitingForWear = false
        private set
    /** 一轮自动重连进行中（有排好的下一次尝试，或在等戴上）。 */
    @Volatile var autoActive = false
        private set
    @Volatile private var autoInFlight = false
    @Volatile private var autoNextAt = 0L
    /** 最近一次佩戴状态；null = 还没收到过。 */
    @Volatile var wearing: Boolean? = null
        private set
    /** 我方主动 close 的会话代号：它的 onSessionClosed 不触发自动重连。 */
    @Volatile private var intentionalCloseGen = -1
    @Volatile private var stopping = false
    /** 用户想开着音频流（audioStart 成功置 true、audioStop / 手动重建置 false；SDK 回调不改它）。 */
    @Volatile var audioWanted = false
        private set

    /** 最后一次成功发送的界面（JSON + 写法），自动重连后重放一次。 */
    private class SentView(val json: String, val label: String)
    @Volatile private var lastSentView: SentView? = null

    private val autoRunnable = Runnable { autoAttemptNow() }

    private class PhotoWait {
        val latch = CountDownLatch(1)
        @Volatile var bytes: ByteArray? = null
        @Volatile var errCode: String? = null
        @Volatile var errRaw: Int = 0
        @Volatile var errMsg: String? = null
    }

    class PhotoOutcome(val bytes: ByteArray?, val json: JSONObject)

    // ---------------------------------------------------------------- Service 生命周期

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        instance = this
        createChannel()
        // 0.7.1：有定位权限就顺带 location 类型（灭屏 / App 在后台也能定位，不用申请后台定位权限）；带不上退回只有 connectedDevice
        if (!(location.hasAny() && startFgs(true, "onCreate"))) {
            try {
                startForeground(NOTIF_ID, buildNotif("启动中…"), ServiceInfo.FOREGROUND_SERVICE_TYPE_CONNECTED_DEVICE)
            } catch (t: Throwable) {
                AppState.logErr("service", "startForeground(connectedDevice) 失败，改用无类型", t)
                try { startForeground(NOTIF_ID, buildNotif("启动中…")) } catch (t2: Throwable) {
                    AppState.logErr("service", "startForeground 仍失败", t2)
                }
            }
        }
        AppState.serviceRunning = true
        AppState.log("service", "onCreate pid=${Process.myPid()}")
        mgr = CxrSessionManager.getInstance(applicationContext)
        try {
            val pm = getSystemService(Context.POWER_SERVICE) as PowerManager
            wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "GlassPhone:svc").apply { acquire() }
        } catch (t: Throwable) {
            AppState.logErr("service", "wakelock 失败", t)
        }
        speaker = Speaker(this)
        speaker.init()
        ear = EarLink(this)
        earPlay = EarPlay(this, ear)
        worker.execute { prepareGlassApk() }
        startLogcatReader()
        startHttp()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_STOP -> {
                AppState.log("service", "收到停止指令")
                stopSelf()
                return START_NOT_STICKY
            }
            ACTION_RECONNECT -> worker.execute { reconnect(null, "app-button", null) }
            else -> {
                val tok = intent?.getStringExtra(EXTRA_TOKEN)
                if (!tok.isNullOrEmpty()) {
                    AppState.token = tok
                    getSharedPreferences(PREFS, MODE_PRIVATE).edit().putString(PREF_TOKEN, tok).apply()
                }
                if (AppState.token == null) {
                    AppState.token = getSharedPreferences(PREFS, MODE_PRIVATE).getString(PREF_TOKEN, null)
                }
                val s = session
                if (s == null || safeState(s) == SessionState.Idle || !tok.isNullOrEmpty()) {
                    worker.execute { reconnect(null, "service-start", null) }
                } else {
                    AppState.log("service", "会话已在 ${safeState(s)}，不重建")
                }
            }
        }
        return START_STICKY
    }

    override fun onDestroy() {
        AppState.log("service", "onDestroy")
        stopping = true
        intentionalCloseGen = generation
        main.removeCallbacks(autoRunnable)
        autoActive = false
        autoWaitingForWear = false
        try { http?.stop() } catch (_: Throwable) {}
        http = null
        AppState.httpInfo = "已停止"
        try { session?.let { s -> s.close() } } catch (t: Throwable) { AppState.logErr("session", "onDestroy close 异常", t) }
        session = null
        AppState.sessionState = "无会话"
        try { speaker.shutdown() } catch (_: Throwable) {}
        try { logcatProc?.destroy() } catch (_: Throwable) {}
        try { wakeLock?.let { if (it.isHeld) it.release() } } catch (_: Throwable) {}
        worker.shutdownNow()
        AppState.serviceRunning = false
        instance = null
        super.onDestroy()
    }

    // ---------------------------------------------------------------- 会话管理

    private fun safeState(s: CxrSession?): SessionState? = try { s?.getState() } catch (_: Throwable) { null }

    private fun <T> onMain(timeoutMs: Long = 8000, block: () -> T): T {
        if (Looper.myLooper() == Looper.getMainLooper()) return block()
        val latch = CountDownLatch(1)
        var result: Result<T>? = null
        main.post {
            result = runCatching(block)
            latch.countDown()
        }
        if (!latch.await(timeoutMs, TimeUnit.MILLISECONDS)) throw TimeoutException("主线程 ${timeoutMs}ms 未执行完")
        return result!!.getOrThrow()
    }

    /**
     * 关掉旧会话（等它回到 Idle，最多 8 秒）→ 按当前 mode 新建会话（view：CUSTOM_VIEW + currentViewData；
     * app：CUSTOM_APP + 眼镜小程序包名/Activity/APK）→ connect(token)。
     * waitConnectMs>0 时同步等 onConnectResult。
     */
    fun reconnect(viewData: String?, why: String, ai: AiInterceptMode?, waitConnectMs: Long = 0, auto: Boolean = false): JSONObject {
        if (!auto) {
            // 手动 / 服务启动的重建：取消排着的自动重连（它的 close 也不会触发自动重连），音频照旧不自动重开
            main.post { cancelAuto("手动重建($why)") }
            audioWanted = false
            earWanted = null
            if (viewData != null) lastSentView = null   // 新的初始界面就是最新内容，不再重放旧的
        }
        synchronized(sessionLock) {
            val tok = AppState.token
            if (tok.isNullOrEmpty()) {
                AppState.log("session", "reconnect($why) 放弃：没有 token")
                return err("NO_TOKEN", "没有授权 token：先在手机 App 里点『授权并启动服务』")
            }
            if (viewData != null) currentViewData = viewData
            if (ai != null) aiMode = ai
            closeSessionLocked(why)
            return createAndConnectLocked(tok, why, waitConnectMs)
        }
    }

    private fun closeSessionLocked(why: String) {
        val old = session ?: try { mgr.getSession() } catch (_: Throwable) { null }
        session = null
        if (old == null) return
        intentionalCloseGen = generation   // 旧会话就是当前代号；它的 onSessionClosed 不算意外断开
        if (audioStreaming) {
            try { old.stopAudioStream() } catch (_: Throwable) {}
            audioStreaming = false
        }
        AppState.log("session", "close() 旧会话 ($why)，当前 ${safeState(old)}")
        try {
            onMain { old.close() }
        } catch (t: Throwable) {
            AppState.logErr("session", "close() 异常", t)
        }
        val deadline = SystemClock.elapsedRealtime() + 8000
        while (SystemClock.elapsedRealtime() < deadline) {
            val st = safeState(old)
            if (st == null || st == SessionState.Idle) break
            Thread.sleep(200)
        }
        AppState.log("session", "旧会话关闭后状态 ${safeState(old)}")
    }

    private fun createAndConnectLocked(tok: String, why: String, waitConnectMs: Long): JSONObject {
        val gen = ++generation
        val latch = CountDownLatch(1)
        connectLatch = latch
        AppState.connectResult = "等待中 (#$gen)"
        AppState.lastPausedReason = null
        AppState.lastCloseReason = null
        return try {
            val appMode = mode == "app"
            val apkPath = if (appMode && appWithApk) prepareGlassApk()?.absolutePath else null
            if (appMode) {
                ear.resetStream()
                AppState.log("install", "CUSTOM_APP #$gen pkg=$appPkg activity=$appActivity apk=${apkPath ?: "(不带，只启动已装的)"}" +
                    "${apkPath?.let { "（${File(it).length()} 字节）" } ?: ""}；眼镜上没装就会经 Hi Rokid 上传安装，装没装看 /events 的 install 行")
            }
            val s = onMain {
                val cfg = if (appMode) SessionConfig(
                    sessionType = SessionType.CUSTOM_APP,
                    glassesPackageName = appPkg,
                    aiInterceptMode = aiMode,
                    timeouts = SessionTimeouts(APP_CONNECT_TIMEOUT_MS, 10_000L, 5_000L),
                    glassesActivityName = appActivity,
                    glassesApkPath = apkPath,
                ) else SessionConfig(
                    sessionType = SessionType.CUSTOM_VIEW,
                    aiInterceptMode = aiMode,
                    viewData = currentViewData,
                )
                val s = mgr.create(cfg)
                s.addLifecycleCallback(LifecycleCb(gen))
                s.addImageCallback(imageCb)
                s.addAudioCallback(audioCb)
                s.addGlassesEventListener(eventCb)
                s.addCustomCmdCallback(customCmdCb)
                AppState.log("session", "create #$gen ($why) ${cfg.sessionType} ok, state=${s.getState()}, ai=$aiMode" +
                    (if (appMode) "" else ", viewData ${currentViewData.length} 字节") + "，connect(token)…")
                s.connect(tok)
                s
            }
            session = s
            AppState.sessionState = "${safeState(s)}"
            updateNotif()
            if (waitConnectMs > 0) latch.await(waitConnectMs, TimeUnit.MILLISECONDS)
            JSONObject()
                .put("ok", true)
                .put("generation", gen)
                .put("state", "${safeState(s)}")
                .put("connect_result", AppState.connectResult)
                .put("ai_mode", aiMode.name)
                .put("mode", mode)
                .put("view_data", if (appMode) JSONObject.NULL else currentViewData)
        } catch (t: Throwable) {
            AppState.logErr("session", "create/connect #$gen 失败", t)
            AppState.sessionState = "创建失败"
            updateNotif()
            err("CREATE_FAILED", "${t.javaClass.simpleName}: ${t.message}")
        }
    }

    private inner class LifecycleCb(private val gen: Int) : ISessionLifecycleCbk {
        private fun cur() = gen == generation
        private fun setState(st: String) {
            if (cur()) {
                AppState.sessionState = st
                updateNotif()
            }
        }

        override fun onSessionStarted() {
            AppState.log("lifecycle", "#$gen onSessionStarted")
            setState("Started")
        }

        override fun onSessionPaused(reason: PausedReason) {
            AppState.log("lifecycle", "#$gen onSessionPaused reason=$reason")
            if (cur()) AppState.lastPausedReason = reason.name
            setState("Paused($reason)")
        }

        override fun onSessionResumed() {
            AppState.log("lifecycle", "#$gen onSessionResumed")
            setState("Started")
        }

        override fun onSessionTerminating(reason: TerminatingReason, gracePeriodMs: Long) {
            AppState.log("lifecycle", "#$gen onSessionTerminating reason=$reason grace=${gracePeriodMs}ms")
            setState("Terminating($reason)")
        }

        override fun onSessionClosed(reason: CloseReason) {
            AppState.log("lifecycle", "#$gen onSessionClosed reason=$reason")
            val current = cur()
            if (current) {
                AppState.lastCloseReason = reason.name
                audioStreaming = false
            }
            setState("Closed($reason)")
            // 只有当前会话、且不是我方主动 close 的，才触发自动重连
            if (current && gen != intentionalCloseGen && !stopping) {
                main.post { autoTrigger("onSessionClosed($reason) #$gen") }
            }
        }

        override fun onConnectResult(success: Boolean, errorCode: SessionErrorCode?) {
            val code = errorCode
            val txt = if (success) "成功" else "失败 ${code?.name}(${code?.code}) ${code?.message}"
            AppState.log("lifecycle", "#$gen onConnectResult $txt")
            if (cur()) {
                AppState.connectResult = txt
                connectLatch?.countDown()
                updateNotif()
            }
        }
    }

    private val imageCb = object : IImageCallback {
        override fun onImageReceived(data: ByteArray) {
            val w = pendingPhoto
            AppState.log("image", "onImageReceived ${data.size} 字节${if (w == null) "（没有等待中的 /photo 请求，存为 last）" else ""}")
            lastPhoto = data
            lastPhotoAt = System.currentTimeMillis()
            if (w != null) {
                w.bytes = data
                w.latch.countDown()
            }
        }

        override fun onImageError(errorCode: SessionErrorCode, v1ErrorCode: Int, v1ErrorMessage: String?) {
            val rawCode = v1ErrorCode
            val message = v1ErrorMessage
            AppState.log("image", "onImageError ${errorCode.name}(${errorCode.code}) raw=$rawCode msg=$message")
            pendingPhoto?.let {
                it.errCode = errorCode.name
                it.errRaw = rawCode
                it.errMsg = message
                it.latch.countDown()
            }
        }
    }

    private val audioCb = object : IAudioCallback {
        override fun onAudioReceived(data: ByteArray) {
            audio.add(data)
            val n = audio.packets
            if (n == 1L) {
                AppState.log("audio", "首包 ${data.size} 字节")
            } else if (n % 250 == 0L) {
                AppState.log("audio", "已收 $n 包 / ${audio.totalBytes} 字节")
            }
        }

        override fun onAudioError(errorCode: Int, errorMessage: String?) {
            val code = errorCode
            val message = errorMessage
            AppState.log("audio", "onAudioError code=$code msg=$message")
        }

        override fun onAudioStreamStateChanged(isStreaming: Boolean) {
            val started = isStreaming
            AppState.log("audio", "onAudioStreamStateChanged started=$started")
            audioStreaming = started
        }
    }

    private val eventCb = object : IGlassesEventListener {
        override fun onGlassesAppResumed() = AppState.log("glasses", "onGlassesAppResumed")
        override fun onGlassesAppPaused() = AppState.log("glasses", "onGlassesAppPaused")
        override fun onWearingStatusChanged(wearing: Boolean) {
            AppState.log("glasses", "onWearingStatusChanged wearing=$wearing")
            this@GlassService.wearing = wearing
            main.post { autoOnWearing(wearing) }
        }
        override fun onDeviceInfoChanged(info: GlassesInfo) {
            glassesInfo = info
            AppState.log("glasses", "onDeviceInfoChanged 电量=${info.batteryPercent}% 充电=${info.isCharging} 亮屏=${info.screenOn} 屏幕=${info.displayWidth}x${info.displayHeight} os=${info.osVersion}")
        }
        override fun onScreenOff() = AppState.log("glasses", "onScreenOff")
        override fun onScreenOn() = AppState.log("glasses", "onScreenOn")
        override fun onLauncherResumed() = AppState.log("glasses", "onLauncherResumed")
        override fun onAiWake() = AppState.log("glasses", "onAiWake ★")
        override fun onAiInterruptChanged(interruptWake: Boolean) = AppState.log("glasses", "onAiInterruptChanged interruptWake=$interruptWake")
    }

    private val customCmdCb = object : ICustomCmdSessionCallback {
        override fun onCustomCmdResult(channelKey: String, data: ByteArray?) {
            // 眼镜小程序 sendMessage(name, caps) 上来的消息：key = name，data = caps 序列化。解码、统计、写事件都在 EarLink
            try { ear.onCustomCmd(channelKey, data) } catch (t: Throwable) {
                AppState.logErr("customcmd", "onCustomCmdResult key=$channelKey bytes=${data?.size} 处理异常", t)
            }
        }
    }

    // ---------------------------------------------------------------- 能力封装（给 HTTP 用）

    private fun err(code: String, msg: String): JSONObject =
        JSONObject().put("ok", false).put("code", code).put("message", msg)
            .put("session_state", AppState.sessionState)

    private fun noSession(): JSONObject =
        err("NO_SESSION", "当前没有会话（state=${AppState.sessionState}）：先授权启动，或 POST /reconnect")

    fun resultJson(r: SessionResult<*>): JSONObject {
        val c = r.code
        return JSONObject()
            .put("ok", r.isSuccess)
            .put("code", c.name)
            .put("code_int", c.code)
            .put("code_message", c.message)
            .put("message", r.message ?: JSONObject.NULL)
            .put("session_state", "${safeState(session)}")
    }

    /** customViewUpdate 原样透传；之后等 waitMs 收集 SDK 日志里的 onCustomViewUpdated / onCustomViewError 作为回执。 */
    fun viewUpdate(json: String, label: String, waitMs: Long): JSONObject {
        if (mode == "app") return err("MODE_MISMATCH", "当前是 app 模式（CUSTOM_APP），/view 只在 view 模式可用；发字用 /text，切回用 /mode?type=view")
        val s = session ?: return noSession()
        val seq0 = AppState.sdkLog.lastSeq()
        val out = try {
            val r = s.customViewUpdate(json)
            AppState.log("view", "customViewUpdate[$label] ${json.length} 字节 -> ${r.isSuccess} ${r.code} ${r.message ?: ""}")
            resultJson(r)
        } catch (t: Throwable) {
            AppState.logErr("view", "customViewUpdate[$label] 异常", t)
            err("EXCEPTION", "${t.javaClass.simpleName}: ${t.message}")
        }
        out.put("mode", label).put("sent", json)
        if (out.optBoolean("ok") && !label.startsWith("auto")) lastSentView = SentView(json, label)
        out.put("sdk_feedback", collectFeedback(seq0, waitMs, "onCustomView"))
        lastView = out
        return out
    }

    /**
     * 发一段文字到镜片（HTTP /text 和手机自测按钮共用）。
     * mode: patch / patch1 / full / reopen；不在 TEXT_MODES 里的由调用方先拦。
     * waitMs = 前三种写法等眼镜回执的时间；reopenWaitMs = reopen 等 onConnectResult 的时间。
     */
    fun sendText(text: String, size: String?, color: String?, mode: String, waitMs: Long, reopenWaitMs: Long,
                 fast: String? = null, slow: String? = null): JSONObject {
        val twoZone = fast != null || slow != null
        if (this.mode == "app") {
            // app 模式：发给眼镜小程序显示（mode 参数忽略）。fast/slow 只改给了的那区；只有 text = 老写法（写上区、清下区）
            if (session == null) return noSession()
            val cmd = JSONObject().put("cmd", "text")
            if (twoZone) {
                fast?.let { cmd.put("fast", it); appFast = it }
                slow?.let { cmd.put("slow", it); appSlow = it }
                // 0.6.0：roll 显示中只来 slow，眼镜上区 roll 不动 → 断线恢复照样重发 roll（不拿旧 fast 盖掉提词）
                val rollShown = fast == null && lastAppText?.has("roll") == true
                if (!rollShown) lastAppText = JSONObject().put("cmd", "text").put("fast", appFast).put("slow", appSlow)
            } else {
                cmd.put("text", text)
                size?.let { cmd.put("size", it) }
                color?.let { cmd.put("color", it) }
                appFast = text; appSlow = ""
                lastAppText = JSONObject(cmd.toString())
            }
            return ear.sendAndWait(cmd, waitMs.coerceAtLeast(1500)).put("mode", "app").put("text", text)
                .put("fast", appFast).put("slow", appSlow)
        }
        if (twoZone) {
            // view 模式没有两区：记住两区内容，拼成一页（上 fast、下 slow）
            fast?.let { viewFast = it }
            slow?.let { viewSlow = it }
            val joined = listOf(viewFast, viewSlow).filter { it.isNotEmpty() }.joinToString("\n")
            return sendViewText(joined, size, color, mode, waitMs, reopenWaitMs).put("fast", viewFast).put("slow", viewSlow)
        }
        viewFast = text; viewSlow = ""
        return sendViewText(text, size, color, mode, waitMs, reopenWaitMs)
    }

    /**
     * 0.6.0 跟读滚动提词（KTV 式）：roll 原样转给眼镜 {"cmd":"text","roll":{…}}；roll = null / JSONObject.NULL = 清屏。
     * 回包把眼镜回执里的 roll_seq / fast_px / content_w 等提到顶层。waitMs <= 0 = 只发不等回执。
     * view 模式（没有 GlassEar）退回：cur 起的窗口行拼成一页文字发过去（不分明暗，读局行前加「◇」）。
     */
    fun sendRoll(roll: Any?, waitMs: Long): JSONObject {
        val rollObj = roll as? JSONObject
        if (this.mode == "app") {
            if (session == null) return noSession()
            val cmd = JSONObject().put("cmd", "text").put("roll", rollObj ?: JSONObject.NULL)
            appFast = ""; appSlow = ""
            lastAppText = JSONObject(cmd.toString())   // 断线恢复时重发这一帧（眼镜新进程 seq 从头收）
            val out = if (waitMs <= 0) ear.send(cmd) else ear.sendAndWait(cmd, waitMs.coerceIn(200, 10000))
            out.put("mode", "app").put("zone", "roll")
            val gr = out.optJSONObject("glass_reply")
            if (gr != null) for (k in ROLL_REPLY_KEYS) if (gr.has(k)) out.put(k, gr.get(k))
            return out
        }
        val f = dev.agentglasses.proto.Roll.parse(rollObj)
        val v = dev.agentglasses.proto.Roll.window(f)
        val text = (f.note.map { "◇$it" } + v.lines + listOfNotNull(f.deep?.let { "◆$it" })).joinToString("\n")
        val size = f.sizeSp?.let { "${it.toInt()}sp" }
        viewFast = text; viewSlow = ""
        return sendViewText(text, size, f.color, "patch", waitMs.coerceAtLeast(0), 10000).put("zone", "roll(view)")
    }

    /**
     * 0.7.0 hud：{"hud":{…}} 原样转眼镜 {"cmd":"hud","hud":{…}}（null = 全清回 plain），
     * 眼镜按字段合并；手机这边用同一份 proto Hud.merge 记一份整状态，眼镜小程序重拉后整份重发。
     * 回包把眼镜回执的 hud_ok / skin 提到顶层。waitMs <= 0 = 只发不等回执（hud_ok 就没有）。
     * view 模式（没有 GlassEar）不支持：MODE_MISMATCH、hud_ok=false。
     */
    fun sendHud(hud: Any?, waitMs: Long): JSONObject {
        if (this.mode != "app") return err("MODE_MISMATCH", "hud 只在 app 模式（眼镜小程序 GlassEar ≥ 0.5.0）可用").put("hud_ok", false)
        if (session == null) return noSession().put("hud_ok", false)
        val obj = hud as? JSONObject
        val m = dev.agentglasses.proto.Hud.merge(lastHud, obj)
        lastHud = m.state
        val cmd = JSONObject().put("cmd", "hud").put("hud", obj ?: JSONObject.NULL)
        val out = if (waitMs <= 0) ear.send(cmd) else ear.sendAndWait(cmd, waitMs.coerceIn(200, 10000))
        out.put("mode", "app").put("zone", "hud")
        val gr = out.optJSONObject("glass_reply")
        if (gr != null) for (k in HUD_REPLY_KEYS) if (gr.has(k)) out.put(k, gr.get(k))
        if (gr == null && waitMs > 0) out.put("hud_ok", false)
        out.put("phone_skin", lastHud.skin)
        return out
    }

    /** 眼镜小程序重拉后：hud 不是空状态就整份重发（不含 boot）。 */
    private fun resendHud(parts: MutableList<String>) {
        val h = lastHud
        if (h == dev.agentglasses.proto.Hud.EMPTY) return
        val r = ear.send(JSONObject().put("cmd", "hud").put("hud", dev.agentglasses.proto.Hud.toJson(h)))
        parts += "hud 重发 ${if (r.optBoolean("ok")) "ok" else "失败 ${r.optString("code")}"}"
    }

    /** 0.8.0 自定义页：一张 PNG 切块发给眼镜，等眼镜贴好回执。链路慢时调用方自然被这里的等待压住帧率。 */
    fun sendPage(p: Map<String, List<String>>, png: ByteArray): JSONObject {
        fun s(k: String) = p[k]?.firstOrNull()?.trim()
        fun n(k: String) = s(k)?.toIntOrNull() ?: 0
        if (this.mode != "app") return err("MODE_MISMATCH", "自定义页只在 app 模式（眼镜小程序 GlassEar ≥ 0.6.0）可用").put("page_ok", false)
        if (session == null) return noSession().put("page_ok", false)
        val wait = (s("wait_ms")?.toLongOrNull() ?: 2500L).coerceIn(200, 10000)
        val t0 = android.os.SystemClock.elapsedRealtime()
        val out = if (s("off") == "1") ear.sendAndWait(JSONObject().put("cmd", "page").put("off", true), wait) else {
            val m = dev.agentglasses.proto.Page.Meta(s("seq")?.toLongOrNull() ?: 0L, n("x"), n("y"), n("w"), n("h"), s("key") == "1")
            m.bad()?.let { return err("BAD_REQUEST", it).put("page_ok", false) }
            if (png.isEmpty() || png.size > dev.agentglasses.proto.Page.MAX_PNG) return err("BAD_REQUEST", "body 要是 1～262144 字节的 PNG").put("page_ok", false)
            val parts = dev.agentglasses.proto.Page.split(png)
            synchronized(pageLock) {
                for (i in 0 until parts.size - 1) {
                    val r = ear.send(dev.agentglasses.proto.Page.cmd(m, i, parts.size), bin = parts[i], quiet = true)
                    if (!r.optBoolean("ok")) return r.put("page_ok", false)
                }
                ear.sendAndWait(dev.agentglasses.proto.Page.cmd(m, parts.size - 1, parts.size), wait, bin = parts.last())
            }
        }
        val gr = out.optJSONObject("glass_reply")
        out.put("page_ok", gr?.optBoolean("page_ok") ?: false).put("ms", android.os.SystemClock.elapsedRealtime() - t0)
        gr?.optString("err")?.takeIf { it.isNotEmpty() }?.let { out.put("err", it) }
        if (gr == null && out.optBoolean("ok")) out.put("err", "眼镜没回执（眼镜端小程序要 0.6.0 以上）")
        return out
    }

    private val pageLock = Any()

    fun hudJson(): JSONObject = dev.agentglasses.proto.Hud.toJson(lastHud)

    /** view 模式（CUSTOM_VIEW）发一页文字，四种写法。 */
    private fun sendViewText(text: String, size: String?, color: String?, mode: String, waitMs: Long, reopenWaitMs: Long): JSONObject {
        val page = ViewJson.fullPage(text, size, color)
        val res = when (mode) {
            "full" -> viewUpdate(page, "full", waitMs)
            "patch" -> viewUpdate(ViewJson.patchArray(text, size, color), "patch", waitMs)
            "patch1" -> viewUpdate(ViewJson.patchSingle(text, size, color), "patch1", waitMs)
            "reopen" -> reconnect(page, "text-reopen", null, reopenWaitMs).put("mode", "reopen")
            else -> return err("BAD_MODE", "mode 只能是 ${TEXT_MODES.joinToString(" / ")}")
        }
        // 下次 reconnect 时初始界面也显示这段文字
        if (mode != "reopen") currentViewData = page
        else if (res.optBoolean("ok")) lastSentView = SentView(page, "reopen")   // 已是初始界面，自动重连时不用再重放
        return res.put("text", text)
    }

    /** 音频缓冲里最近 seconds 秒的 PCM（按 rate/channels/16bit 对齐帧）。HTTP /audio/last 和手机自测共用。 */
    fun audioLastPcm(seconds: Double, rate: Int, channels: Int): ByteArray {
        val frame = 2 * channels
        var n = (seconds * rate * frame).toInt()
        n -= n % frame
        var pcm = audio.last(n)
        if (pcm.size % frame != 0) pcm = pcm.copyOfRange(pcm.size % frame, pcm.size)
        return pcm
    }

    /** 等最多 waitMs，收集 SDK 日志里包含 key 的新行（一旦出现 Updated/Error 就提前返回）。 */
    private fun collectFeedback(seq0: Long, waitMs: Long, key: String): org.json.JSONArray {
        val arr = org.json.JSONArray()
        if (waitMs <= 0) return arr
        val deadline = SystemClock.elapsedRealtime() + waitMs
        var done = false
        while (!done && SystemClock.elapsedRealtime() < deadline) {
            Thread.sleep(100)
            for (e in AppState.sdkLog.since(seq0)) {
                if (e.msg.contains(key) && arr.length() < 20) {
                    var dup = false
                    for (i in 0 until arr.length()) if (arr.getString(i) == e.msg) dup = true
                    if (!dup) arr.put(e.msg)
                    if (e.msg.contains("Updated") || e.msg.contains("Error") || e.msg.contains("Closed")) done = true
                }
            }
        }
        return arr
    }

    fun takePhotoSync(w: Int, h: Int, q: Int, timeoutMs: Long): PhotoOutcome {
        synchronized(photoMutex) {
            val s = session ?: return PhotoOutcome(null, noSession())
            val wait = PhotoWait()
            pendingPhoto = wait
            val t0 = SystemClock.elapsedRealtime()
            try {
                val r = try {
                    s.takePhoto(w, h, q)
                } catch (t: Throwable) {
                    AppState.logErr("image", "takePhoto 异常", t)
                    return PhotoOutcome(null, err("EXCEPTION", "${t.javaClass.simpleName}: ${t.message}"))
                }
                AppState.log("image", "takePhoto(${w}x$h q=$q) -> ${r.isSuccess} ${r.code} ${r.message ?: ""}")
                if (!r.isSuccess) return PhotoOutcome(null, resultJson(r).put("stage", "takePhoto"))
                val got = wait.latch.await(timeoutMs, TimeUnit.MILLISECONDS)
                val ms = SystemClock.elapsedRealtime() - t0
                val bytes = wait.bytes
                if (bytes != null) {
                    lastPhotoLatencyMs = ms
                    return PhotoOutcome(
                        bytes,
                        JSONObject().put("ok", true).put("bytes", bytes.size).put("latency_ms", ms)
                    )
                }
                return if (!got) {
                    AppState.log("image", "等待 onImageReceived 超时 ${timeoutMs}ms")
                    PhotoOutcome(null, err("TIMEOUT", "${timeoutMs}ms 内没收到 onImageReceived（晚到的照片会存为 /photo/last）").put("latency_ms", ms))
                } else {
                    PhotoOutcome(
                        null,
                        err(wait.errCode ?: "IMAGE_ERROR", wait.errMsg ?: "onImageError").put("raw_code", wait.errRaw).put("latency_ms", ms)
                    )
                }
            } finally {
                pendingPhoto = null
            }
        }
    }

    /**
     * POST /photo/cancel（0.5.2）：大脑判定「撞车」（主人那一下被眼镜系统抢去拍了它自己的照片，CXR 这张会被眼镜默默丢掉）时，
     * 让正在等 onImageReceived 的 /photo 立刻返回 CANCELED，不用干等到超时；之后大脑等系统那张拍完再补拍。
     */
    fun cancelPhoto(why: String): JSONObject {
        val w = pendingPhoto ?: return JSONObject().put("ok", false).put("code", "NO_PENDING").put("message", "没有等待中的 /photo")
        w.errCode = "CANCELED"
        w.errMsg = "取消等待（$why）"
        w.latch.countDown()
        AppState.log("image", "取消等待中的拍照（$why）")
        return JSONObject().put("ok", true).put("code", "CANCELED")
    }

    fun audioStart(): JSONObject {
        val s = session ?: return noSession()
        return try {
            audio.reset()
            audio.streamStartedAt = System.currentTimeMillis()
            val r = s.startAudioStream()
            AppState.log("audio", "startAudioStream -> ${r.isSuccess} ${r.code} ${r.message ?: ""}")
            if (r.isSuccess) {
                audioStreaming = true
                audioWanted = true
            }
            resultJson(r)
        } catch (t: Throwable) {
            AppState.logErr("audio", "startAudioStream 异常", t)
            err("EXCEPTION", "${t.javaClass.simpleName}: ${t.message}")
        }
    }

    fun audioStop(): JSONObject {
        audioWanted = false
        val s = session ?: return noSession()
        return try {
            val r = s.stopAudioStream()
            AppState.log("audio", "stopAudioStream -> ${r.isSuccess} ${r.code} ${r.message ?: ""}")
            audioStreaming = false
            resultJson(r).put("audio", audio.statsJson())
        } catch (t: Throwable) {
            AppState.logErr("audio", "stopAudioStream 异常", t)
            err("EXCEPTION", "${t.javaClass.simpleName}: ${t.message}")
        }
    }

    fun setBrightness(v: Int): JSONObject = simpleCall("setGlassBrightness($v)") { it.setGlassBrightness(v) }
    fun setVolume(v: Int): JSONObject = simpleCall("setGlassVolume($v)") { it.setGlassVolume(v) }

    private fun simpleCall(name: String, f: (CxrSession) -> SessionResult<*>): JSONObject {
        val s = session ?: return noSession()
        return try {
            val r = f(s)
            AppState.log("call", "$name -> ${r.isSuccess} ${r.code} ${r.message ?: ""}")
            resultJson(r)
        } catch (t: Throwable) {
            AppState.logErr("call", "$name 异常", t)
            err("EXCEPTION", "${t.javaClass.simpleName}: ${t.message}")
        }
    }

    fun glassesInfoJson(): JSONObject {
        val s = session
        var info: GlassesInfo? = glassesInfo
        var src = if (info != null) "onDeviceInfoChanged" else "none"
        var query: JSONObject? = null
        if (s != null) {
            try {
                val r = s.queryGlassesInfo()
                query = resultJson(r)
                if (r.isSuccess && r.data != null) {
                    info = r.data
                    src = "queryGlassesInfo"
                }
            } catch (t: Throwable) {
                query = err("EXCEPTION", "${t.javaClass.simpleName}: ${t.message}")
            }
        }
        val o = JSONObject().put("source", src)
        if (query != null) o.put("query", query)
        info?.let {
            o.put("os_version", it.osVersion)
                .put("battery_percent", it.batteryPercent)
                .put("charging", it.isCharging)
                .put("free_memory_mb", it.freeMemoryMb)
                .put("display_width", it.displayWidth)
                .put("display_height", it.displayHeight)
                .put("screen_on", it.screenOn)
        }
        return o
    }

    /** SDK 进程内存里的眼镜权限（只有 requestAuthorization 会填；只用旧 token 启动时全是 false）。 */
    private fun glassPermsJson(): JSONObject {
        val o = JSONObject()
        try {
            val h = com.rokid.sprite.aiapp.externalapp.auth.AuthorizationHelper
            for (p in com.rokid.sprite.aiapp.externalapp.auth.GlassPermission.values()) {
                o.put(p.name, h.hasGlassPermission(p))
            }
        } catch (t: Throwable) {
            o.put("error", "${t.javaClass.simpleName}: ${t.message}")
        }
        return o
    }

    fun statusJson(): JSONObject {
        val s = session
        val bt: Any = try { mgr.isGlassesBtConnected() } catch (t: Throwable) { "异常: ${t.message}" }
        val sess = JSONObject()
            .put("exists", s != null)
            .put("type", if (mode == "app") "CUSTOM_APP" else "CUSTOM_VIEW")
            .put("mode", mode)
            .put("state", if (s != null) "${safeState(s)}" else JSONObject.NULL)
            .put("state_text", AppState.sessionState)
            .put("generation", generation)
            .put("connect_result", AppState.connectResult)
            .put("last_paused_reason", AppState.lastPausedReason ?: JSONObject.NULL)
            .put("last_close_reason", AppState.lastCloseReason ?: JSONObject.NULL)
            .put("ai_mode", aiMode.name)
        return JSONObject()
            .put("app", "GlassPhone ${BuildConfig.VERSION_NAME}")
            .put("sdk", "client-l ${com.rokid.cxr.link.BuildConfig.VERSION_NAME} (build ${com.rokid.cxr.link.BuildConfig.BUILD_TIME})")
            .put("compat", AppState.compat)
            .put("hi_rokid_version", AppState.hiRokidVersion ?: JSONObject.NULL)
            .put("auth", AppState.auth)
            .put("auth_ok", AppState.authOk)
            .put("has_token", !AppState.token.isNullOrEmpty())
            .put("glass_perms", glassPermsJson())
            .put("glasses_bt_connected", bt)
            .put("session", sess)
            .put("glasses", glassesInfoJson())
            .put("http", AppState.httpInfo)
            .put(
                "audio", audio.statsJson()
                    .put("streaming", audioStreaming)
                    .put("stream_started_at", audio.streamStartedAt)
            )
            .put(
                "photo", JSONObject()
                    .put("last_bytes", lastPhoto?.size ?: 0)
                    .put("last_at", lastPhotoAt)
                    .put("last_latency_ms", lastPhotoLatencyMs)
            )
            .put("events", JSONObject().put("count", AppState.events.size()).put("last_seq", AppState.events.lastSeq()))
            .put("sdklog", JSONObject().put("count", AppState.sdkLog.size()).put("last_seq", AppState.sdkLog.lastSeq()))
            .put("last_view", lastView ?: JSONObject.NULL)
            .put("auto_reconnect", autoReconnectJson())
            .put("app_mode", appModeJson())
            .put("glass_dev", if (mode == "app") (ear.glassDevJson() ?: JSONObject.NULL) else JSONObject.NULL)
            .put("remote", RemoteAccess.summaryJson(this).put("opus", http?.opusStatsJson() ?: JSONObject.NULL))
            .put("ear_relaunch", lastRelaunch ?: JSONObject.NULL)
            .put("keep_open", keepOpenJson())
            .put("glass_tts", if (mode == "app") (ear.hb?.optJSONObject("tts") ?: JSONObject.NULL) else JSONObject.NULL)
            .put("ear_gain", if (mode == "app") (ear.hb?.optJSONObject("audio")?.optJSONObject("gain_cfg") ?: JSONObject.NULL) else JSONObject.NULL)
            .put("tts", speaker.statusJson())
            .put("location", try { location.statusJson(fgsLocation) } catch (t: Throwable) { JSONObject().put("error", "${t.javaClass.simpleName}: ${t.message}") })
            .put("audio_output", Speaker.audioOutputJson(this))
            .put("server_time", System.currentTimeMillis())
    }

    /**
     * GET /status?lite=1：精简版状态（不缩进、不带眼镜信息查询和各种统计），出门走 Tailscale 时大脑每几秒问一次也不费流量。
     * glass_dev 去掉了调试用的 head_dbg（head 转头字段保留，场景模式要用）。
     */
    fun statusLiteJson(): JSONObject {
        val s = session
        val gd = if (mode == "app") ear.glassDevJson() else null
        gd?.remove("head_dbg")
        val rl = lastRelaunch
        return JSONObject()
            .put("app", "GlassPhone ${BuildConfig.VERSION_NAME}")
            .put("lite", true)
            .put("session", JSONObject().put("mode", mode).put("state", if (s != null) "${safeState(s)}" else JSONObject.NULL)
                .put("generation", generation))
            .put("auto_reconnect", JSONObject().put("active", autoActive).put("in_flight", autoInFlight).put("wearing", wearing ?: JSONObject.NULL))
            .put("glass_dev", gd ?: JSONObject.NULL)
            .put("ear", JSONObject().put("end_pos", ear.ring.endPos()).put("wanted", earWanted?.optString("source") ?: JSONObject.NULL))
            .put("cam", JSONObject().put("wanted", camWanted).put("holders", JSONArray(camHolderNames()))
                .put("glass_state", ear.camJson().opt("glass_state")).put("seq", ear.cam.seq))
            .put("audio_streaming", audioStreaming)
            .put("ear_relaunch", if (rl == null) JSONObject.NULL else JSONObject().put("at", rl.optLong("at")).put("ok", rl.optBoolean("ok"))
                .put("how", rl.optString("how_used")).put("in_flight", relaunchInFlight))
            .put("remote", JSONObject().put("listening", RemoteAccess.Stats.listening).put("remote_ok", RemoteAccess.Stats.okCount)
                .put("remote_rejected", RemoteAccess.Stats.rejectCount))
            .put("events_last_seq", AppState.events.lastSeq())
            .put("server_time", System.currentTimeMillis())
    }

    /** GET /remote（只许回环）：口令 + Tailscale 地址 + 端口。Mac 大脑插数据线时取一次缓存起来，出门用。 */
    fun remoteJson(): JSONObject = JSONObject().put("ok", true)
        .put("token", RemoteAccess.token(this))
        .put("ts_ips", org.json.JSONArray(RemoteAccess.tailscaleIps()))
        .put("port", HTTP_PORT)
        .put("listening", RemoteAccess.Stats.listening)
        .put("bind", RemoteAccess.Stats.bind)
        .put("header", "X-Glass-Token")
        .put("app", "GlassPhone ${BuildConfig.VERSION_NAME}")
        .put("features", org.json.JSONArray(listOf("status_lite", "events_wait", "ear_relaunch", "ear_relaunch_install", "opus", "text_roll",
            "roll_deep", "hud", "page", "cam_probe", "location", "ear_cam", "ear_play_queue")))

    // ---------------------------------------------------------------- 0.5.2 眼镜端小程序掉线重拉

    @Volatile private var relaunchInFlight = false
    @Volatile var lastRelaunch: JSONObject? = null
        private set

    private fun waitFreshHb(after: Long, waitMs: Long): Boolean {
        val deadline = System.currentTimeMillis() + waitMs
        while (System.currentTimeMillis() < deadline) {
            if (ear.hbAt > after) return true
            Thread.sleep(200)
        }
        return ear.hbAt > after
    }

    /**
     * POST /ear/relaunch：眼镜端 GlassEar 灭屏后台约 1 小时会无声停掉（实测：心跳、收音全停，CXR-L 连接本身还在）。
     * how=start：经 Hi Rokid 再 openApp 一次（ExternalAppClient.appStart，不断会话，主人声道不受影响），等拉起后的新心跳；
     * how=session：关旧会话、按 app 模式重建（同 /mode?type=app，但保留录音意图），恢复主人声道 / 眼镜录音 / 镜片文字；
     * how=auto（默认）：先 start，waitMs 内没等到新心跳再 session，还没有再 install（0.5.3）。
     * how=install（0.5.3「冷启动」）：经 Hi Rokid 把内置的 GlassEar 重新上传安装一遍（同版也装）→ 重建会话 → 等新心跳。
     *   依据（实测）：openApp、重建会话都拉不起来的时候（眼镜端 exit 后进程没死、界面被拉回来却发不出消息），
     *   /ear/install 的 appUploadAndInstall 让眼镜系统 installPackageLI 先把 dev.agentglasses.ear 整个进程停掉
     *   （GlassEar 退出记录 PACKAGE_UPDATED「stop dev.agentglasses.ear due to installPackageLI」，回调却报 onInstallAppResult=false），
     *   紧接着重建会话 openApp 就是冷启动：hello why=onCreate、心跳 #1 重新数、录音恢复。装包期间眼镜那头约 9 秒。
     * 成功 = 收到了拉起之后的新心跳。start 成功后重发眼镜录音指令和最后的镜片文字（session / install 路径由 autoRestore 重发）。
     * 返回 tried = 实际试过的步骤（大脑据此判断手机已经做过冷启动，不再自己调 /ear/install）。
     */
    fun earRelaunch(how: String, waitMs: Long, why: String): JSONObject {
        if (mode != "app") return err("MODE_MISMATCH", "眼镜小程序只在 app 模式可用：先 POST /mode?type=app")
        synchronized(this) {
            if (relaunchInFlight) return err("BUSY", "上一次重拉还没结束")
            relaunchInFlight = true
        }
        val t0 = System.currentTimeMillis()
        val hb0 = ear.hbAt
        val steps = org.json.JSONArray()
        val tried = org.json.JSONArray()
        var ok = false
        var used = ""
        try {
            AppState.log("relaunch", "重拉眼镜小程序（$why，how=$how，上次心跳 ${if (hb0 > 0) "${(t0 - hb0) / 1000} 秒前" else "从没收到"}）")
            if (how == "start" || how == "auto") {
                tried.put("start")
                val t1 = System.currentTimeMillis()
                val open = if (session == null) err("NO_SESSION", "没有会话") else ear.appOp("start", appActivity, 8_000)
                val got = open.optString("code") != "NO_SESSION" && waitFreshHb(t1, waitMs)
                steps.put(JSONObject().put("step", "start").put("open", open).put("fresh_hb", got)
                    .put("ms", System.currentTimeMillis() - t1))
                AppState.log("relaunch", "openApp → ${open.opt("result")}，${if (got) "收到新心跳" else "${waitMs / 1000} 秒内没有新心跳"}")
                if (got) {
                    ok = true; used = "start"
                    steps.put(JSONObject().put("step", "restore").put("detail", restoreEarAfterRelaunch()))
                }
            }
            if (!ok && (how == "session" || how == "auto")) {
                if (autoActive || autoInFlight) {
                    steps.put(JSONObject().put("step", "session").put("skipped", "自动重连正在进行，交给它"))
                } else {
                    tried.put("session")
                    val t1 = System.currentTimeMillis()
                    val r = reconnect(null, "ear-relaunch", null, AUTO_CONNECT_WAIT_MS, auto = true)
                    val connected = r.optBoolean("ok") && r.optString("connect_result").startsWith("成功")
                    val restore = if (connected) autoRestore() else ""
                    val got = connected && waitFreshHb(t1, waitMs)
                    steps.put(JSONObject().put("step", "session").put("reconnect", r).put("restore", restore).put("fresh_hb", got)
                        .put("ms", System.currentTimeMillis() - t1))
                    AppState.log("relaunch", "重建会话 → ${r.optString("connect_result")}，${if (got) "收到新心跳" else "没有新心跳"}；$restore")
                    if (got) { ok = true; used = "session" }
                }
            }
            if (!ok && (how == "install" || how == "auto")) {
                when {
                    autoActive || autoInFlight ->
                        steps.put(JSONObject().put("step", "install").put("skipped", "自动重连正在进行，交给它"))
                    session == null -> steps.put(JSONObject().put("step", "install").put("skipped", "没有会话"))
                    else -> {
                        val apk = prepareGlassApk()?.absolutePath
                        if (apk == null) {
                            steps.put(JSONObject().put("step", "install").put("skipped", "手机里没有内置的眼镜 APK"))
                        } else {
                            tried.put("install")
                            val t1 = System.currentTimeMillis()
                            AppState.log("relaunch", "冷启动：重新上传安装内置 GlassEar（${bundledGlassApkJson().optString("version_name")}），让眼镜系统停掉旧进程")
                            val ins = ear.appOp("install", apk, INSTALL_WAIT_MS)
                            val r = reconnect(null, "ear-relaunch-install", null, AUTO_CONNECT_WAIT_MS, auto = true)
                            val connected = r.optBoolean("ok") && r.optString("connect_result").startsWith("成功")
                            val restore = if (connected) autoRestore() else ""
                            val got = connected && waitFreshHb(t1, waitMs)
                            steps.put(JSONObject().put("step", "install").put("install", ins).put("reconnect", r).put("restore", restore)
                                .put("fresh_hb", got).put("ms", System.currentTimeMillis() - t1))
                            AppState.log("relaunch", "冷启动 → 装包 ${ins.optString("callback")}=${ins.opt("result")}（${ins.optLong("elapsed_ms")}ms），" +
                                "重建会话 ${r.optString("connect_result")}，${if (got) "收到新心跳" else "没有新心跳"}；$restore")
                            if (got) { ok = true; used = "install" }
                        }
                    }
                }
            }
        } catch (t: Throwable) {
            AppState.logErr("relaunch", "重拉异常", t)
            steps.put(JSONObject().put("step", "exception").put("message", "${t.javaClass.simpleName}: ${t.message}"))
        } finally {
            relaunchInFlight = false
        }
        val out = JSONObject().put("ok", ok).put("code", if (ok) "RELAUNCHED" else "NO_HEARTBEAT")
            .put("how", how).put("how_used", used).put("tried", tried).put("why", why).put("at", t0)
            .put("elapsed_ms", System.currentTimeMillis() - t0)
            .put("hb_age_before_ms", if (hb0 > 0) t0 - hb0 else JSONObject.NULL)
            .put("hb_age_ms", if (ear.hbAt > 0) System.currentTimeMillis() - ear.hbAt else JSONObject.NULL)
            .put("steps", steps)
        if (!ok) out.put("message", "拉起后没等到眼镜端新心跳（眼镜没戴 / 没连上 / 小程序起不来）")
        lastRelaunch = JSONObject(out.toString()).apply { remove("steps") }
        AppState.log("relaunch", "重拉结果：${if (ok) "成功（$used）" else "失败"}，用时 ${out.optLong("elapsed_ms")}ms")
        return out
    }

    // ---------------------------------------------------------------- 预防性重开 GlassEar（0.5.2）
    // 实测 GlassEar 会被眼镜系统进程 FORCE STOP，推断是 Rokid「约 60 分钟无人操作就退出第三方应用」的计时器。
    // 每 keepOpenMin 分钟经 CXR 发一次 openApp（GlassEar 已在前台时应是空操作），
    // 看能不能重置那个计时器——没法当场验证，所以做成开关（POST /ear/keepopen?min=45，0 = 关；存 SharedPreferences，默认 45 分钟）。
    // 开完 4 秒内眼镜录音没在涨、而本来要录 → 补发录音指令和镜片文字。被强停之后的兜底在大脑（hb_age > 30 秒 → /ear/relaunch）。
    @Volatile var keepOpenMin = 45
    /** 0.5.3：上次结果放账本里（存副本，修 0.5.2 now=1 循环引用 OOM，见 KeepOpenBook） */
    private val keepOpenBook = KeepOpenBook()
    val lastKeepOpen: JSONObject? get() = keepOpenBook.lastCopy()
    private val keepOpenRunnable = object : Runnable {
        override fun run() {
            if (keepOpenMin > 0) Thread({ keepOpenTick("timer") }, "keep-open").apply { isDaemon = true }.start()
            main.removeCallbacks(this)
            main.postDelayed(this, (if (keepOpenMin > 0) keepOpenMin else 45) * 60_000L)
        }
    }

    fun setKeepOpen(min: Int): JSONObject {
        keepOpenMin = min.coerceIn(0, 240)
        getSharedPreferences(PREFS, MODE_PRIVATE).edit().putInt("keep_open_min", keepOpenMin).apply()
        main.removeCallbacks(keepOpenRunnable)
        main.postDelayed(keepOpenRunnable, (if (keepOpenMin > 0) keepOpenMin else 45) * 60_000L)
        AppState.log("keepalive", if (keepOpenMin > 0) "预防性重开 GlassEar：每 $keepOpenMin 分钟一次" else "预防性重开 GlassEar：关")
        return keepOpenJson()
    }

    fun keepOpenJson(): JSONObject = keepOpenBook.json(keepOpenMin > 0, keepOpenMin)

    /** POST /ear/keepopen?now=1：立刻发一次，回「本次结果 + 开关状态」（不再把自己塞进自己） */
    fun keepOpenNow(why: String): JSONObject = keepOpenBook.nowResponse(keepOpenTick(why), keepOpenMin > 0, keepOpenMin)

    private fun startKeepOpen() {
        keepOpenMin = getSharedPreferences(PREFS, MODE_PRIVATE).getInt("keep_open_min", 45).coerceIn(0, 240)
        main.removeCallbacks(keepOpenRunnable)
        main.postDelayed(keepOpenRunnable, (if (keepOpenMin > 0) keepOpenMin else 45) * 60_000L)
    }

    /** 发一次 openApp。只在 app 模式、会话 Started、没在自动重连 / 重拉时发。 */
    fun keepOpenTick(why: String): JSONObject {
        val t0 = System.currentTimeMillis()
        val s = session
        val skip = when {
            mode != "app" -> "不在 app 模式"
            s == null || "${safeState(s)}" != "Started" -> "会话没起来"
            autoActive || autoInFlight -> "手机正在自动重连"
            relaunchInFlight -> "正在重拉"
            else -> null
        }
        val out = JSONObject().put("at", t0).put("why", why)
        if (skip != null) {
            out.put("ok", false).put("skipped", skip)
        } else {
            val before = ear.ring.endPos()
            val open = ear.appOp("start", appActivity, 8_000)
            try { Thread.sleep(4_000) } catch (_: InterruptedException) {}
            val flowing = ear.ring.endPos() > before
            val fix = if (earWanted != null && !flowing) restoreEarAfterRelaunch() else ""
            out.put("ok", open.optBoolean("ok")).put("open", open).put("audio_flowing", flowing).put("restore", fix)
                .put("elapsed_ms", System.currentTimeMillis() - t0)
            AppState.log("keepalive", "预防性重开 GlassEar（$why）→ ${if (open.optBoolean("ok")) "openApp 成功" else "openApp ${open.optString("code")}"}，" +
                "录音${if (flowing) "照常" else if (earWanted == null) "本来没开" else "没在涨，已补发：$fix"}")
        }
        keepOpenBook.record(out)
        return out
    }

    /** openApp 拉起成功后：重发眼镜录音指令（之前 /ear/start 过的话）和最后的镜片文字。 */
    private fun restoreEarAfterRelaunch(): String {
        val parts = mutableListOf<String>()
        earWanted?.let { c ->
            val r = ear.send(JSONObject(c.toString()).apply { remove("cseq") })
            parts += "眼镜录音重开(${c.optString("source")}) ${if (r.optBoolean("ok")) "已发" else "失败 ${r.optString("code")}"}"
        } ?: run { parts += "之前没开眼镜录音" }
        resendCam(parts)
        lastAppText?.let { t ->
            val r = ear.send(JSONObject(t.toString()).apply { remove("cseq") })
            parts += "文字重发 ${if (r.optBoolean("ok")) "ok" else "失败 ${r.optString("code")}"}"
        }
        resendHud(parts)
        return parts.joinToString("，")
    }

    // ---------------------------------------------------------------- app 模式（CUSTOM_APP + 眼镜小程序 GlassEar）

    /** 把打包进手机 APK 的眼镜 APK（assets/glassear.apk）拷到 filesDir，给 glassesApkPath 用。每个进程拷一次。 */
    fun prepareGlassApk(): File? {
        val f = File(filesDir, EarLink.APK_ASSET)
        synchronized(this) {
            if (glassApkCopied && f.exists()) return f
            try {
                assets.open(EarLink.APK_ASSET).use { inp -> f.outputStream().use { inp.copyTo(it) } }
                glassApkCopied = true
                val info = bundledGlassApkJson()
                AppState.log("install", "眼镜 APK 已就绪 ${f.absolutePath} ${f.length()} 字节 v${info.optString("version_name")}(${info.optInt("version_code")})")
            } catch (t: Throwable) {
                AppState.logErr("install", "拷贝 assets/${EarLink.APK_ASSET} 失败（手机 APK 里没打进眼镜 APK？）", t)
                return if (f.exists()) f else null
            }
        }
        return f
    }

    fun bundledGlassApkJson(): JSONObject {
        val f = File(filesDir, EarLink.APK_ASSET)
        val o = JSONObject().put("path", f.absolutePath).put("exists", f.exists())
        if (!f.exists()) return o
        o.put("bytes", f.length())
        try {
            @Suppress("DEPRECATION")
            val pi = packageManager.getPackageArchiveInfo(f.absolutePath, 0)
            if (pi != null) o.put("package", pi.packageName).put("version_name", pi.versionName).put("version_code", pi.longVersionCode)
        } catch (_: Throwable) {}
        return o
    }

    fun appModeJson(): JSONObject = JSONObject()
        .put("mode", mode)
        .put("pkg", appPkg)
        .put("activity", appActivity)
        .put("with_apk", appWithApk)
        .put("bundled_apk", bundledGlassApkJson())
        .put("ear_down", "${ear.downName}/${ear.downApi}")
        .put("ear_rx_total", ear.rxTotal.get())
        .put("ear_hb_age_ms", if (ear.hbAt > 0) System.currentTimeMillis() - ear.hbAt else JSONObject.NULL)

    /** POST /mode?type=app|view：切模式并按新模式重建会话（waitMs 内等 onConnectResult）。 */
    fun setMode(type: String, activity: String?, pkg: String?, withApk: Boolean?, waitMs: Long): JSONObject {
        if (type !in MODES) return err("BAD_MODE", "type 只能是 ${MODES.joinToString(" / ")}")
        if (!activity.isNullOrBlank()) appActivity = activity
        if (!pkg.isNullOrBlank()) appPkg = pkg
        if (withApk != null) appWithApk = withApk
        val old = mode
        mode = type
        lastAppText = null
        appFast = ""; appSlow = ""
        AppState.log("session", "切换模式 $old → $type" + if (type == "app") "（pkg=$appPkg activity=$appActivity）" else "")
        return reconnect(null, "mode-$type", null, waitMs).put("mode", mode).put("previous_mode", old).put("app", appModeJson())
    }

    private fun needApp(): JSONObject? = when {
        mode != "app" -> err("MODE_MISMATCH", "眼镜小程序只在 app 模式可用：先 POST /mode?type=app")
        session == null -> noSession()
        else -> null
    }

    /** /ear/start：让眼镜小程序按 source 录音回传。params 原样并入指令（chunk_ms / codec / rate / rk_*）。 */
    fun earStart(source: String, params: JSONObject, waitMs: Long): JSONObject {
        needApp()?.let { return it }
        val cmd = JSONObject(params.toString()).put("cmd", "audio_start").put("source", source.uppercase())
        earWanted = JSONObject(cmd.toString())
        ear.requested = JSONObject(cmd.toString()).put("at", System.currentTimeMillis())
        val r = ear.sendAndWait(cmd, waitMs)
        AppState.log("ear", "ear start ${source.uppercase()} → 发送 ${r.optString("code")}，眼镜回 ${r.optJSONObject("glass_reply")?.optString("state") ?: "（没回）"}")
        return r
    }

    fun earStop(waitMs: Long): JSONObject {
        earWanted = null
        needApp()?.let { return it }
        return ear.sendAndWait(JSONObject().put("cmd", "audio_stop"), waitMs).put("stream", ear.streamJson())
    }

    // ---------------------------------------------------------------- 0.7.4 眼镜连续取帧（GlassEar ≥ 0.5.3）

    val camWanted: Boolean get() = synchronized(camLock) { camHolders.isNotEmpty() }

    /** 碰一下持有者（续租）：owner 为空 = 全部碰。 */
    fun camTouch(owner: String?) {
        val now = System.currentTimeMillis()
        synchronized(camLock) { if (owner.isNullOrBlank()) camHolders.values.forEach { it.touchAt = now } else camHolders[owner]?.touchAt = now }
    }

    fun camHolderNames(): List<String> = synchronized(camLock) { camHolders.keys.toList() }

    object CamMerge {
        /** 多个持有者参数冲突时：这些取大（要求高的说了算）…… */
        val MAX_KEYS = setOf("fps", "w", "h", "q", "kbps", "hi_w", "hi_h", "hi_q", "ae_fps", "max_kb", "hi_keep_s")
        /** ……这些取小（更勤快的说了算）；hi_ready 任一为真就真；其余按最近登记的那个持有者 */
        val MIN_KEYS = setOf("thr", "keep_s", "check_ms", "still_ms", "still_wait_ms", "play_defer_ms")
        val SKIP_KEYS = setOf("cmd", "on", "owner", "kick", "lease_s", "cseq", "hires", "hid", "all")

        fun merge(hs: Collection<JSONObject>): JSONObject {
            val out = JSONObject()
            for (p in hs) {     // 按登记顺序，后登记的覆盖「其余」类
                val it = p.keys()
                while (it.hasNext()) {
                    val k = it.next()
                    if (k in SKIP_KEYS) continue
                    val v = p.opt(k)
                    val cur = out.opt(k)
                    out.put(k, when {
                        cur == null -> v
                        k == "hi_ready" -> ("$cur" == "true" || "$v" == "true")
                        k in MAX_KEYS && v is Number && cur is Number -> if (v.toDouble() > cur.toDouble()) v else cur
                        k in MIN_KEYS && v is Number && cur is Number -> if (v.toDouble() < cur.toDouble()) v else cur
                        else -> v
                    })
                }
            }
            return out
        }
    }

    /** 发给眼镜的整条 cam 指令：on = 有没有持有者；参数 = 合并后的；holders = 名单。 */
    private fun camEffectiveCmd(): JSONObject = synchronized(camLock) {
        CamMerge.merge(camHolders.values.map { it.params }).put("cmd", "cam").put("on", camHolders.isNotEmpty()).put("full", true)
            .put("holders", JSONArray(camHolders.keys.toList()))
    }

    /**
     * POST /ear/cam：p 里 owner（walk / scene …，不给 = default）、on（1 登记 / 0 释放；owner=* 或 all=1 时全部释放；不给 = 只改参数或 kick）、
     * kick、lease_s 和眼镜参数（fps / w / h / q / thr / keep_s / kbps / rot / hi_ready / hi_w / hi_h / hi_q …）。
     * 眼镜回「未知指令」= GlassEar 太老 → code=GLASS_UNSUPPORTED（并撤销这次登记）。
     */
    fun earCam(p: JSONObject, waitMs: Long): JSONObject {
        val owner = p.optString("owner", "").ifBlank { "default" }
        val all = owner == "*" || p.optBoolean("all", false)
        val on = if (p.has("on")) p.optBoolean("on") else null
        val now = System.currentTimeMillis()
        val params = JSONObject(p.toString()).apply { for (k in CamMerge.SKIP_KEYS) remove(k) }
        var registered = false
        synchronized(camLock) {
            when (on) {
                true -> {
                    val old = camHolders[owner]
                    val lease = if (p.has("lease_s")) (p.optDouble("lease_s", 60.0).coerceIn(0.0, 3600.0) * 1000).toLong() else old?.leaseMs ?: 60_000L
                    registered = old == null
                    camHolders[owner] = CamHolder(owner, params, now, lease, old?.since ?: now)
                }
                false -> if (all) camHolders.clear() else camHolders.remove(owner)
                null -> camHolders[owner]?.let { h ->
                    val it = params.keys(); while (it.hasNext()) { val k = it.next(); h.params.put(k, params.opt(k)) }
                    h.touchAt = now
                }
            }
        }
        if (on == true) scheduleCamLease()
        // 只是续租 / kick 而持有者和参数都没变：照样发（眼镜那头幂等），保证眼镜状态和手机一致
        needApp()?.let { return it.put("cam", camStatusJson()) }
        val cmd = camEffectiveCmd()
        if (p.optBoolean("kick", false)) cmd.put("kick", true)
        val r = ear.sendAndWait(cmd, waitMs)
        val gr = r.optJSONObject("glass_reply")
        gr?.optJSONObject("cam")?.let { c -> ear.camState = JSONObject(c.toString()).put("t", "cam_state"); ear.camStateAt = System.currentTimeMillis() }
        val unsupported = gr != null && !gr.optBoolean("ok") && gr.optString("err").startsWith("未知指令")
        r.put("ok", r.optBoolean("ok") && gr != null && gr.optBoolean("ok"))
        when {
            unsupported -> {
                r.put("code", "GLASS_UNSUPPORTED").put("message", "眼镜端 GlassEar 版本太老，没有连续取帧（要 ≥ 0.5.3）：${gr!!.optString("err")}")
                if (on == true && registered) synchronized(camLock) { camHolders.remove(owner) }
            }
            gr == null && r.optString("code") == "AIDL_RET" -> r.put("code", "NO_REPLY").put("message", r.optString("glass_reply_note"))
        }
        r.put("owner", owner).put("cam", camStatusJson())
        AppState.log("ear", "cam ${when (on) { true -> "登记"; false -> if (all) "全部释放" else "释放"; null -> if (p.optBoolean("kick")) "kick" else "改参数" }}($owner) → " +
            "持有者 ${camHolderNames()} ${r.optString("code")} 眼镜 ${gr?.optJSONObject("cam")?.optString("state") ?: "（没回）"} ${gr?.optString("err") ?: ""}".trim())
        return r
    }

    /**
     * GET /ear/frame?hires=1：让眼镜从同一个相机会话里拍一张高清 JPEG，等它传回来。p：w / h / q（传感器方向的宽高，默认 1920×1080 / 80）、owner。
     * 返回 Pair(结果 JSON, 帧)；帧为 null 时 JSON 里是错误（code：CAM_OFF / CAM_NOT_RUNNING / GLASS_UNSUPPORTED / HIRES_FAILED / TIMEOUT）。
     */
    fun earHires(p: JSONObject, waitMs: Long): Pair<JSONObject, CamFrames.Frame?> {
        camTouch(p.optString("owner", "").ifBlank { null })
        needApp()?.let { return Pair(it.put("cam", camStatusJson()), null) }
        if (!camWanted) return Pair(err("CAM_OFF", "相机没开：先 POST /ear/cam?on=1&owner=…（高清帧从开着的相机会话里拍）").put("cam", camStatusJson()), null)
        val hid = hidSeq.incrementAndGet()
        val hi = JSONObject()
        if (p.has("w")) hi.put("w", p.optInt("w")); if (p.has("h")) hi.put("h", p.optInt("h")); if (p.has("q")) hi.put("q", p.optInt("q"))
        val t0 = System.currentTimeMillis()
        val r = ear.sendAndWait(JSONObject().put("cmd", "cam").put("hires", hi).put("hid", hid), 3000)
        val gr = r.optJSONObject("glass_reply")
        if (gr == null) return Pair(r.put("ok", false).put("code", r.optString("code").ifBlank { "NO_REPLY" }).put("hid", hid), null)
        if (!gr.optBoolean("ok")) {
            val e = gr.optString("err")
            val code = when {
                e.startsWith("未知指令") -> "GLASS_UNSUPPORTED"
                e.startsWith("cam_off") -> "CAM_OFF"
                e.startsWith("hires_busy") -> "HIRES_BUSY"
                else -> "CAM_NOT_RUNNING"
            }
            return Pair(err(code, e).put("hid", hid).put("cam", camStatusJson()), null)
        }
        val left = (waitMs - (System.currentTimeMillis() - t0)).coerceAtLeast(500)
        return when (val res = ear.cam.awaitHires(hid, left)) {
            is CamFrames.HiresResult.Ok -> Pair(JSONObject().put("ok", true).put("hid", hid).put("ms", System.currentTimeMillis() - t0), res.f)
            is CamFrames.HiresResult.Fail -> Pair(err("HIRES_FAILED", res.err).put("hid", hid).put("cam", camStatusJson()), null)
            else -> Pair(err("TIMEOUT", "高清帧 ${System.currentTimeMillis() - t0}ms 没传回来（眼镜可能还在传，大图在蓝牙上要几秒）").put("hid", hid)
                .put("cam", camStatusJson()), null)
        }
    }

    /** GET /ear/cam 和 /ear/cam 回包里的 cam：眼镜状态 + 手机拼帧统计 + 持有者（各自租期、多久没碰）+ 合并后的参数。 */
    fun camStatusJson(): JSONObject {
        val now = System.currentTimeMillis()
        val hs = JSONArray()
        synchronized(camLock) {
            for (h in camHolders.values) hs.put(JSONObject().put("owner", h.owner).put("lease_s", h.leaseMs / 1000.0)
                .put("touch_age_ms", now - h.touchAt).put("held_ms", now - h.since).put("params", JSONObject(h.params.toString())))
        }
        return ear.camJson()
            .put("wanted", hs.length() > 0)
            .put("holders", hs)
            .put("effective_cmd", if (hs.length() > 0) camEffectiveCmd() else JSONObject.NULL)
            .put("glass_ver", ear.hb?.optString("app_ver") ?: JSONObject.NULL)
    }

    private val camLeaseRunnable = object : Runnable {
        override fun run() {
            val now = System.currentTimeMillis()
            val dropped = mutableListOf<String>()
            val left: Boolean
            synchronized(camLock) {
                val it = camHolders.values.iterator()
                while (it.hasNext()) {
                    val h = it.next()
                    if (h.leaseMs > 0 && now - h.touchAt > h.leaseMs) { dropped += "${h.owner}(${(now - h.touchAt) / 1000}s)"; it.remove() }
                }
                left = camHolders.isNotEmpty()
            }
            if (dropped.isNotEmpty()) {
                AppState.log("ear", "连续取帧：持有者 $dropped 超租期没来，自动释放；剩 ${camHolderNames()}")
                val cmd = camEffectiveCmd().put("why", "lease")
                Thread({ runCatching { ear.send(cmd) } }, "cam-lease").apply { isDaemon = true }.start()
            }
            if (left) main.postDelayed(this, 5000)
        }
    }

    private fun scheduleCamLease() {
        main.removeCallbacks(camLeaseRunnable)
        main.postDelayed(camLeaseRunnable, 5000)
    }

    /** 眼镜小程序重拉 / 自动重连后：有持有者就按合并参数重发 cam on。 */
    private fun resendCam(parts: MutableList<String>) {
        if (!camWanted) return
        camTouch(null)      // 重连期间大脑取不到帧，不算它挂了
        val r = ear.send(camEffectiveCmd())
        parts += "眼镜取帧重开(${camHolderNames().joinToString("+")}) ${if (r.optBoolean("ok")) "已发" else "失败 ${r.optString("code")}"}"
    }

    /**
     * 心跳对账（眼镜 hb.cam.want 和手机持有者不一致时纠正，30 秒内最多一次）：
     *  - 眼镜想开着、手机没有持有者（典型：手机 App 重启过，名单丢了）→ 发 cam off，免得眼镜一直开着相机。
     *    大脑还要的话它下次轮询会重新登记。服务刚起 20 秒内不判（等大脑重登记）。
     *  - 手机有持有者、眼镜没开（眼镜 Core 重建过 / 断链 30 秒自己关了）→ 按合并参数重发 cam on。
     */
    fun camStaleCheck(hbCam: JSONObject) {
        val glassWant = hbCam.optBoolean("want", false)
        val phoneWant = camWanted
        if (glassWant == phoneWant) return
        val now = System.currentTimeMillis()
        if (now - camStaleSentAt < 30_000) return
        if (glassWant && now - svcStartedAt < 20_000) return
        camStaleSentAt = now
        val cmd = if (phoneWant) camEffectiveCmd().put("why", "resync") else
            JSONObject().put("cmd", "cam").put("on", false).put("full", true).put("why", "stale")
        AppState.log("ear", if (phoneWant) "连续取帧：手机有持有者 ${camHolderNames()} 但眼镜相机没开（眼镜重建过 / 断链自关？），重发 cam on"
            else "连续取帧：眼镜相机开着但手机没有持有者（手机 App 重启过？），发 cam off")
        Thread({ runCatching { ear.send(cmd) } }, "cam-resync").apply { isDaemon = true }.start()
    }

    /** 原样发一条 JSON 指令（{"cmd":...}），name/api 可临时指定。 */
    fun earCmd(cmd: JSONObject, name: String?, api: String?, waitMs: Long): JSONObject {
        needApp()?.let { return it }
        return ear.sendAndWait(cmd, waitMs, name ?: ear.downName, api ?: ear.downApi)
    }

    /**
     * /ear/say：眼镜本机 TTS 朗读。body 原样并入指令（text / rate / pitch / usage / volume / queue / gain）。
     * waitDoneMs > 0：再等眼镜 say_state done/error（朗读完）。
     */
    fun earSay(body: JSONObject, waitMs: Long, waitDoneMs: Long): JSONObject {
        needApp()?.let { return it }
        val id = body.optString("id", "").ifBlank { "s" + System.currentTimeMillis() % 100_000_000 }
        val cmd = JSONObject(body.toString()).put("cmd", "say").put("id", id)
        val key = "say:$id"
        val w = ear.expect(key)
        val r = ear.sendAndWait(cmd, waitMs)
        val gr = r.optJSONObject("glass_reply")
        r.put("id", id)
        if (gr != null && gr.optBoolean("ok") && waitDoneMs > 0) {
            val d = ear.awaitEvent(key, w, waitDoneMs)
            r.put("say_state", d ?: JSONObject.NULL)
            if (d == null) r.put("say_note", "${waitDoneMs}ms 内没等到朗读结束（看 /ear/status 的 last_say_state）")
        } else ear.awaitEvent(key, w, 0)
        r.put("ok", r.optBoolean("ok") && gr != null && gr.optBoolean("ok"))
        if (gr == null) r.put("code", r.optString("code").ifBlank { "NO_REPLY" }).put("message", r.optString("glass_reply_note"))
        else if (!gr.optBoolean("ok")) r.put("code", "SAY_FAILED").put("message", gr.optString("err"))
        ear.lastSayResult = JSONObject(r.toString())
        AppState.log("ear", "say $id → ${if (r.optBoolean("ok")) "ok" else r.optString("code") + " " + r.optString("message")}")
        return r
    }

    fun earPlayAudio(body: ByteArray, contentType: String?, opts: EarPlay.Opts): JSONObject {
        needApp()?.let { return it }
        return earPlay.play(body, contentType, opts)
    }

    /** /ear/cfg：原样发 cfg（gain / agc / agc_target / agc_max / hud / fast_cols / slow_cols / slow_color …）。 */
    fun earCfg(cfg: JSONObject, waitMs: Long): JSONObject {
        needApp()?.let { return it }
        val r = ear.sendAndWait(JSONObject(cfg.toString()).put("cmd", "cfg"), waitMs)
        r.optJSONObject("glass_reply")?.let { ear.lastCfg = it }
        return r
    }

    /** 不在 app 模式也能说清楚为什么：/ear/hush 停朗读 + 停播放。 */
    fun earHush(waitMs: Long): JSONObject {
        needApp()?.let { return it }
        return ear.sendAndWait(JSONObject().put("cmd", "hush"), waitMs)
    }

    /** /ear/tts：engine 为空只查；给了 engine（或 reinit）就让眼镜按它重新初始化 TTS。 */
    fun earTts(engine: String?, reinit: Boolean, waitMs: Long): JSONObject {
        needApp()?.let { return it }
        val cmd = JSONObject().put("cmd", "tts")
        if (!engine.isNullOrBlank()) cmd.put("engine", engine)
        if (reinit) cmd.put("reinit", true)
        val r = ear.sendAndWait(cmd, waitMs)
        r.optJSONObject("glass_reply")?.let { if (it.optString("t") == "ack" && it.has("init")) ear.ttsInfo = it }
        return r.put("last_tts_info", ear.ttsInfo ?: JSONObject.NULL)
    }

    /** 下行候选名 × 发法逐个发 ping，眼镜在每个上行候选名上各回 pong；结果异步进 /ear/status 的 ping_matrix。 */
    fun earPing(names: List<String>?, apis: List<String>?): JSONObject {
        needApp()?.let { return it }
        val out = org.json.JSONArray()
        var pseq = System.currentTimeMillis() % 100000
        for (api in apis ?: listOf(ear.downApi)) for (n in names ?: EarLink.DOWN_CANDIDATES) {
            val via = "$n/$api"
            val r = ear.send(JSONObject().put("cmd", "ping").put("via", via).put("pseq", pseq++), n, api)
            ear.pingSent[via] = r
            out.put(r.put("via", via))
            Thread.sleep(150)
        }
        return JSONObject().put("ok", true).put("sent", out)
            .put("note", "2~3 秒后看 GET /ear/status 的 ping_matrix：down_name_to_glass_rx 有值 = 那个下行名眼镜收到了；up_name_pongs 有值 = 那个上行名手机收到了")
    }

    /** /ear/channel：改下行名 / 发法；给了 up / uplink 就顺带让眼镜改上行名 / 二进制放法。 */
    fun earChannel(down: String?, api: String?, up: String?, uplink: String?, waitMs: Long): JSONObject {
        if (!down.isNullOrBlank()) ear.downName = down
        if (!api.isNullOrBlank()) {
            if (api !in EarLink.DOWN_APIS) return err("BAD_API", "api 只能是 ${EarLink.DOWN_APIS.joinToString(" / ")}")
            ear.downApi = api
        }
        val out = JSONObject().put("ok", true).put("down", ear.downName).put("api", ear.downApi)
        if (!up.isNullOrBlank() || !uplink.isNullOrBlank()) {
            needApp()?.let { return it.put("down", ear.downName).put("api", ear.downApi) }
            val cfg = JSONObject().put("cmd", "cfg")
            if (!up.isNullOrBlank()) cfg.put("up", up)
            if (!uplink.isNullOrBlank()) cfg.put("uplink", uplink)
            out.put("glass_cfg", ear.sendAndWait(cfg, waitMs))
        }
        AppState.log("ear", "通道设置：下行 ${ear.downName}/${ear.downApi}" + (up?.let { " 上行 $it" } ?: "") + (uplink?.let { " uplink=$it" } ?: ""))
        return out
    }

    /**
     * /ear/install | /ear/uninstall | /ear/installed：会话 connect 时只在「眼镜上没装」才上传，所以眼镜端 APK 更新要走这里强制重装。
     * 做法：反射拿会话里的 ExternalAppClient 调 appUploadAndInstall / appUninstall / appIsInstalled（EarLink.appOp 负责把会话回调装回去）。
     * install 做完重建一次会话，把新版拉起来；uninstall 不重建（注意：自动重连开着的话，小程序没了→会话关→重连时会按 app 模式重新装回去）。
     */
    fun earAppOp(op: String, waitMs: Long): JSONObject {
        if (mode != "app") return err("MODE_MISMATCH", "先 POST /mode?type=app")
        if (session == null) return noSession()
        val path = if (op == "install") (prepareGlassApk()?.absolutePath ?: return err("NO_APK", "手机里没有眼镜 APK")) else ""
        val r = ear.appOp(op, path, waitMs)
        AppState.log("install", "$op → ${r.optString("callback")}=${r.opt("result")} 用时 ${r.optLong("elapsed_ms")}ms${if (r.optBoolean("timed_out")) "（超时）" else ""}")
        if (op == "install") r.put("reconnect", reconnect(null, "after-install", null, 30_000))
        if (op == "uninstall") r.put("note", "已卸载。自动重连开着的话会话一断就会按 app 模式把它重新装回去；要卸干净先 mode view 或 autoreconnect off")
        return r.put("bundled_apk", bundledGlassApkJson())
    }

    // ---------------------------------------------------------------- 自动重连
    //
    // 状态机（autoXxx 全在主线程改；真正关旧建新交给单线程 worker，再加 sessionLock，和 HTTP /reconnect 互斥）：
    //   当前会话非我方主动 onSessionClosed → autoTrigger：开一轮（attempts=0）→ scheduleNext
    //   scheduleNext：wearing=false → 等戴上（waiting_for_wear，兜底每 60 秒探一次）；否则按 2/5/10/30/60 秒退避排下一次
    //   戴上眼镜（wearing=true）且这一轮还在等 → 0.5 秒后立刻试
    //   autoAttemptNow → worker：会话已 Started 就直接算成功；否则 reconnect(auto=true) 关旧建新、等 onConnectResult
    //     成功 → 恢复音频流 / 重放最后一次界面，这一轮结束、attempts 清零；失败 → scheduleNext
    //   手动重建 / 停服 / 关开关 → cancelAuto

    fun autoReconnectJson(): JSONObject {
        val next = autoNextAt
        return JSONObject()
            .put("enabled", autoEnabled)
            .put("attempts", autoAttempts)
            .put("last_reason", autoLastReason ?: JSONObject.NULL)
            .put("last_result", autoLastResult ?: JSONObject.NULL)
            .put("waiting_for_wear", autoWaitingForWear)
            .put("active", autoActive)
            .put("in_flight", autoInFlight)
            .put("wearing", wearing ?: JSONObject.NULL)
            .put("next_attempt_in_ms", if (autoActive && next > 0) maxOf(0L, next - SystemClock.elapsedRealtime()) else JSONObject.NULL)
            .put("audio_wanted", audioWanted)
            .put("replay_view", lastSentView?.label ?: JSONObject.NULL)
            .put("probe_ms", autoWearProbeMs)
            .put("mode", mode)
            .put("ear_wanted", earWanted?.optString("source") ?: JSONObject.NULL)
    }

    /** 一行中文摘要，给手机状态区用。 */
    fun autoReconnectLine(): String {
        if (!autoEnabled) return "关"
        val sb = StringBuilder("开")
        when {
            autoInFlight -> sb.append(" | 正在重建（第 ").append(autoAttempts).append(" 次）")
            autoWaitingForWear -> sb.append(" | 等戴上眼镜（已试 ").append(autoAttempts).append(" 次）")
            autoActive -> {
                val sec = maxOf(0L, autoNextAt - SystemClock.elapsedRealtime()) / 1000
                sb.append(" | ").append(sec).append(" 秒后第 ").append(autoAttempts + 1).append(" 次")
            }
        }
        autoLastResult?.let { sb.append(" | 上次：").append(it) }
        return sb.toString()
    }

    /** HTTP /autoreconnect?on=0|1&probe_ms=N（两个都可选）。 */
    fun setAutoReconnect(on: Boolean?, probeMs: Long? = null): JSONObject {
        onMain {
            if (probeMs != null && probeMs != autoWearProbeMs) {
                AppState.log("reconnect", "没戴眼镜时的兜底探测间隔 ${autoWearProbeMs / 1000.0} 秒 → ${probeMs / 1000.0} 秒")
                autoWearProbeMs = probeMs
                // 正在等戴上：按新间隔重排
                if (autoActive && autoWaitingForWear && !autoInFlight) scheduleNextAttempt()
            }
            if (on == null) return@onMain
            if (autoEnabled != on) {
                autoEnabled = on
                AppState.log("reconnect", "自动重连开关 → ${if (on) "开" else "关"}")
            }
            if (!on) {
                cancelAuto("开关关闭")
            } else if (!autoActive && !autoInFlight && !stopping && !AppState.token.isNullOrEmpty()) {
                // 打开时会话已经断着（Idle），直接开一轮
                val s = session
                if (s != null && safeState(s) == SessionState.Idle) autoTrigger("开关打开时会话已断（${AppState.lastCloseReason}）")
            }
        }
        return autoReconnectJson().put("ok", true)
    }

    private fun cancelAuto(why: String) {
        main.removeCallbacks(autoRunnable)
        autoNextAt = 0
        if (autoActive || autoWaitingForWear) {
            AppState.log("reconnect", "取消自动重连：$why（本轮已试 $autoAttempts 次）")
        }
        autoActive = false
        autoWaitingForWear = false
    }

    private fun autoTrigger(reason: String) {
        if (stopping) return
        if (!autoEnabled) {
            autoLastReason = reason
            AppState.log("reconnect", "会话断开（$reason），自动重连已关，不重建")
            return
        }
        if (autoActive || autoInFlight) {
            // 多半是本轮某次尝试 connect 失败后 SDK 回的 CONNECT_FAILED，由本轮自己排下一次
            AppState.log("reconnect", "会话断开（$reason），自动重连本轮已在进行，不另起")
            return
        }
        autoLastReason = reason
        autoActive = true
        autoAttempts = 0
        AppState.log("reconnect", "会话断开（$reason），开始自动重连")
        scheduleNextAttempt()
    }

    private fun scheduleNextAttempt() {
        main.removeCallbacks(autoRunnable)
        if (!autoActive || !autoEnabled || stopping) return
        val delay: Long
        if (wearing == false) {
            autoWaitingForWear = true
            delay = autoWearProbeMs
            AppState.log("reconnect", "眼镜没戴，等戴上再重建（兜底 ${delay / 1000} 秒后探一次）")
        } else {
            autoWaitingForWear = false
            delay = AUTO_BACKOFF_MS[minOf(autoAttempts, AUTO_BACKOFF_MS.size - 1)]
            AppState.log("reconnect", "第 ${autoAttempts + 1} 次自动重连排在 ${delay / 1000} 秒后（原因 $autoLastReason）")
        }
        autoNextAt = SystemClock.elapsedRealtime() + delay
        main.postDelayed(autoRunnable, delay)
    }

    private fun autoOnWearing(w: Boolean) {
        if (!w || !autoActive || autoInFlight || !autoEnabled || stopping) return
        main.removeCallbacks(autoRunnable)
        autoWaitingForWear = false
        AppState.log("reconnect", "戴上眼镜，0.5 秒后立刻自动重连")
        autoNextAt = SystemClock.elapsedRealtime() + 500
        main.postDelayed(autoRunnable, 500)
    }

    private fun autoAttemptNow() {
        if (!autoActive || autoInFlight || !autoEnabled || stopping) return
        val probe = autoWaitingForWear
        if (wearing == false && !probe) {
            // 退避期间眼镜被摘下：转为等戴上，不计次
            scheduleNextAttempt()
            return
        }
        autoInFlight = true
        autoNextAt = 0
        val n = ++autoAttempts
        val reason = autoLastReason ?: "?"
        try {
            worker.execute {
                val r = try { runAutoAttempt(n, probe) } catch (t: Throwable) {
                    AppState.logErr("reconnect", "自动重连第 $n 次异常", t)
                    Pair(false, "异常 ${t.javaClass.simpleName}: ${t.message}")
                }
                main.post { finishAutoAttempt(n, reason, r.first, r.second) }
            }
        } catch (t: Throwable) {
            autoInFlight = false
            AppState.logErr("reconnect", "自动重连第 $n 次没能排进 worker", t)
        }
    }

    /** worker 线程：关旧建新（复用 reconnect），成功后恢复音频和界面。返回 (成功?, 说明)。 */
    private fun runAutoAttempt(n: Int, probe: Boolean): Pair<Boolean, String> {
        if (!autoActive || !autoEnabled || stopping) return Pair(false, "已取消")
        val cur = session
        if (cur != null && safeState(cur) == SessionState.Started) {
            return Pair(true, "会话已在 Started，无需重建；" + autoRestore())
        }
        val tag = if (probe) "auto-reconnect#$n(探测)" else "auto-reconnect#$n"
        val r = reconnect(null, tag, null, AUTO_CONNECT_WAIT_MS, auto = true)
        if (!r.optBoolean("ok")) return Pair(false, "${r.optString("code")} ${r.optString("message")}".trim())
        val cr = r.optString("connect_result")
        if (!cr.startsWith("成功")) return Pair(false, "connect $cr（#${r.optInt("generation")}）")
        return Pair(true, "#${r.optInt("generation")} 连接成功；" + autoRestore())
    }

    /** worker 线程：等会话 Started，再按关闭前的状态重开音频流、重放最后一次界面。 */
    private fun autoRestore(): String {
        val s = session ?: return "会话没了"
        val deadline = SystemClock.elapsedRealtime() + 5000
        while (safeState(s) != SessionState.Started && SystemClock.elapsedRealtime() < deadline) Thread.sleep(200)
        val parts = mutableListOf<String>()
        if (safeState(s) != SessionState.Started) parts += "5 秒内没到 Started（${safeState(s)}）"
        if (audioWanted && !audioStreaming) {
            val a = audioStart()
            parts += "音频流重开 ${if (a.optBoolean("ok")) "ok" else "失败 ${a.optString("code")}"}"
        }
        if (mode == "app") {
            // 小程序刚被拉起，等它订阅好再发
            Thread.sleep(1500)
            lastAppText?.let { t ->
                val r = ear.send(JSONObject(t.toString()))
                parts += "文字重发 ${if (r.optBoolean("ok")) "ok" else "失败 ${r.optString("code")}"}"
            } ?: run { parts += "无文字要重发" }
            resendHud(parts)
            earWanted?.let { c ->
                val r = ear.send(JSONObject(c.toString()).apply { remove("cseq") })
                parts += "眼镜录音重开(${c.optString("source")}) ${if (r.optBoolean("ok")) "已发" else "失败 ${r.optString("code")}"}"
            }
            resendCam(parts)
            return parts.joinToString("，")
        }
        val lv = lastSentView
        when {
            lv == null -> parts += "无界面要重放"
            lv.label == "reopen" -> parts += "界面=初始界面（上次是 reopen）"
            else -> {
                val v = viewUpdate(lv.json, "auto-replay:${lv.label}", 0)
                parts += "界面重放[${lv.label}] ${if (v.optBoolean("ok")) "ok" else "失败 ${v.optString("code")}"}"
            }
        }
        return parts.joinToString("，")
    }

    private fun finishAutoAttempt(n: Int, reason: String, ok: Boolean, detail: String) {
        autoInFlight = false
        if (ok) {
            autoLastResult = "成功（第 $n 次）$detail"
            AppState.log("reconnect", "自动重连 原因=$reason 第 $n 次 → 成功：$detail")
            autoActive = false
            autoWaitingForWear = false
            autoAttempts = 0
            autoNextAt = 0
            // 恢复期间又被关掉的话，那次 onSessionClosed 被「本轮进行中」吞了，这里补一轮
            val s = session
            if (s != null && safeState(s) == SessionState.Idle) {
                autoTrigger("重建后又断（${AppState.lastCloseReason}）")
            }
        } else {
            autoLastResult = "失败（第 $n 次）$detail"
            AppState.log("reconnect", "自动重连 原因=$reason 第 $n 次 → 失败：$detail")
            if (autoActive) scheduleNextAttempt()
        }
        updateNotif()
    }

    // ---------------------------------------------------------------- HTTP / 日志 / 通知

    /**
     * 0.5.2：先对外监听（所有网卡，出门经 Tailscale 用；非回环请求要 Tailscale 网段 + 口令，见 RemoteAccess），
     * 失败再退回老行为只监听 127.0.0.1。
     */
    private fun startHttp() {
        RemoteAccess.token(this)    // 首次启动就生成口令，界面上能看到
        startKeepOpen()
        var lastErr: Throwable? = null
        for (host in listOf<String?>(null, "127.0.0.1")) {
            try {
                val h = GlassHttp(this, host)
                h.start(fi.iki.elonen.NanoHTTPD.SOCKET_READ_TIMEOUT, true)
                http = h
                val all = host == null
                RemoteAccess.Stats.listening = all
                RemoteAccess.Stats.bind = if (all) "0.0.0.0:$HTTP_PORT" else "127.0.0.1:$HTTP_PORT"
                AppState.httpInfo = if (all) "0.0.0.0:$HTTP_PORT 监听中（数据线免口令；Tailscale 要口令）" else "127.0.0.1:$HTTP_PORT 监听中（只数据线）"
                AppState.log("http", "HTTP 服务启动 ${RemoteAccess.Stats.bind}" +
                    if (all) "；Tailscale 地址 ${RemoteAccess.tailscaleIps().ifEmpty { listOf("（没有，Tailscale 没开？）") }}" else "")
                return
            } catch (t: Throwable) {
                lastErr = t
                AppState.logErr("http", "HTTP 服务启动失败（${host ?: "所有网卡"}）", t)
            }
        }
        AppState.httpInfo = "启动失败: ${lastErr?.message}"
    }

    private val logLineRe = Regex("""^\S+\s+\S+\s+([VDIWEF])/([^(]+?)\s*\(""")
    private val sdkTagRe = Regex("(?i)cxr|rokid|authorization|externalapp|mediastream|session")
    /** CUSTOM_APP 安装 / 启动链 SDK 只打日志不回调（CxrSessionV1_1 / CXRLink），抓进 /events（type=install）。 */
    private val installRe = Regex("(?i)install chain|onQueryAppResult|onInstallAppResult|onOpenAppResult|onGlassAppResume|onStopAppResult|" +
        "onUnInstallAppResult|APK|app_start|openapp|uploadAndInstall|安装|glassesActivityName|CUSTOM_APP|resultCode|发送自定义命令失败|Invalid custom cmd")

    /** 读本进程 logcat，把 SDK 自己打的日志（onCustomViewUpdated/Error 等只打日志不回调的）收进 sdkLog。 */
    private fun startLogcatReader() {
        Thread({
            try {
                val p = ProcessBuilder("logcat", "-v", "time", "--pid=${Process.myPid()}")
                    .redirectErrorStream(true).start()
                logcatProc = p
                p.inputStream.bufferedReader().useLines { lines ->
                    lines.forEach { line ->
                        val m = logLineRe.find(line) ?: return@forEach
                        val level = m.groupValues[1]
                        val tag = m.groupValues[2].trim()
                        if (tag == TAG || !sdkTagRe.containsMatchIn(tag)) return@forEach
                        AppState.sdkLog.add(tag, line)
                        if (installRe.containsMatchIn(line)) AppState.events.add("install", line)
                        else if (line.contains("onCustomView") || level == "E") AppState.events.add("sdk", line)
                    }
                }
            } catch (t: Throwable) {
                AppState.logErr("sdklog", "logcat 读取失败", t)
            }
        }, "logcat-reader").apply { isDaemon = true }.start()
    }

    private fun createChannel() {
        val nm = getSystemService(NotificationManager::class.java)
        nm.createNotificationChannel(NotificationChannel(CHANNEL_ID, "GlassPhone 服务", NotificationManager.IMPORTANCE_LOW))
    }

    private fun buildNotif(text: String): Notification {
        val pi = PendingIntent.getActivity(
            this, 0, Intent(this, MainActivity::class.java), PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT
        )
        return Notification.Builder(this, CHANNEL_ID)
            .setSmallIcon(android.R.drawable.stat_sys_data_bluetooth)
            .setContentTitle("GlassPhone 运行中")
            .setContentText(text)
            .setOngoing(true)
            .setContentIntent(pi)
            .build()
    }

    private fun updateNotif() {
        try {
            val nm = getSystemService(NotificationManager::class.java)
            nm.notify(NOTIF_ID, buildNotif("会话 ${AppState.sessionState} | HTTP ${AppState.httpInfo}"))
        } catch (_: Throwable) {}
    }
}
