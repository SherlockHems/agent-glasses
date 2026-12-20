package dev.agentglasses.ear

import android.annotation.SuppressLint
import android.app.ActivityManager
import android.app.ApplicationExitInfo
import android.app.usage.UsageStatsManager
import android.content.BroadcastReceiver
import android.content.ComponentCallbacks2
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.res.Configuration
import android.graphics.Color
import android.net.Uri
import android.os.BatteryManager
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.os.PowerManager
import android.os.Process
import android.os.SystemClock
import android.provider.Settings
import android.util.Log
import com.rokid.cxr.CXRServiceBridge
import com.rokid.cxr.Caps
import dev.agentglasses.proto.Hud
import org.json.JSONArray
import org.json.JSONObject
import java.text.SimpleDateFormat
import java.util.ArrayDeque
import java.util.Date
import java.util.Locale
import java.util.concurrent.Executors

/**
 * 0.3.1：GlassEar 的「引擎」——链路、录音、播放、转头、系统提示音、心跳、手机指令处理，全部从 MainActivity 搬到这里。
 *
 * 为什么搬：0.2.0 / 0.3.0 所有东西都长在 Activity 里，进程里没有前台服务，灭屏转后台后进程只是「缓存态」，
 *  灭屏后约 58 分钟被系统无声停掉（没有任何 life 事件）。0.3.1 起：
 *  - 引擎是进程级单例，由前台服务 EarService（类型 microphone）托着；Activity 只是界面，挂上 / 摘下不影响录音和心跳
 *  - 录音期间持有部分唤醒锁（PARTIAL_WAKE_LOCK）
 *  - 进程被杀后 START_STICKY 拉起服务时，引擎会在服务里重建（界面不在，但心跳、录音指令、播放都能用）
 *  - 留证据：onTrimMemory / onLowMemory / onTaskRemoved / 服务 onDestroy / 粘性重启都先发 life 事件；
 *    心跳 life 字段（顶层一份，dev.life 一份——手机 App 0.5.1 只把 dev 整个透传到 /status 的 glass_dev）；
 *    启动时把系统记的「上几次进程是怎么死的」（ApplicationExitInfo）发给手机
 *
 * 行为约定：收音源、增益、播放、按键、转头的逻辑一行没改，只是换了宿主。心跳 dev.head 契约不变。
 */
class Core private constructor(val app: Context, createdBy: String) {

    /** 界面（MainActivity）实现，引擎通过它改显示；界面不在时为 null。 */
    interface Ui {
        fun refreshUi()
        fun showText(j: JSONObject): JSONObject
        fun applyHudUi()
        fun applyZoneStyleUi()
        fun dispJson(): JSONObject
        fun requestRecordPerm()
        fun finishUi()
        /** 0.3.1 测试用：keep=false 去掉常亮标志（系统 10 秒灭屏，GlassEar 转后台，用来做灭屏浸泡测试）；默认常亮不变 */
        fun setKeepScreen(keep: Boolean): Boolean
        /** 0.5.0：hud 状态变了（m = 这次合并结果；null = 整份重套，比如 cfg 切皮肤） */
        fun hudUi(m: Hud.Merge?)
        /** 自定义页；null = 中间分块，不用回执。 */
        fun pageUi(j: JSONObject, bin: ByteArray?): JSONObject?
        /** 0.5.0：摄像头探针要相机权限时弹系统授权框（眼镜上不好点，首选 adb pm grant） */
        fun requestCameraPerm()
    }

    companion object {
        @SuppressLint("StaticFieldLeak")   // 持有的是 applicationContext
        @Volatile private var inst: Core? = null

        /** 进程启动时刻（墙钟 / 开机时钟），整个进程只记一次 */
        val procStartWall = System.currentTimeMillis()
        val procStartElapsed = SystemClock.elapsedRealtime()

        fun peek(): Core? = inst

        /**
         * 0.3.2：本进程唯一的消息通道（一个 CXRServiceBridge）。引擎关掉（shutdown）不拆它；同一进程里再建引擎时接着用，
         * 不 new 第二个桥。原因（实测）：手机发 exit 后进程没死，再 openApp 会让新界面 + 新引擎起来（旧界面已 finish），
         * 但新引擎 new 出来的第二个桥发的 core_init / hello / 心跳手机一条都收不到，直到重装 APK 把进程杀掉、冷启动才恢复。
         */
        @Volatile private var procLink: Link? = null
        /** 本进程第几代引擎（1 = 冷启动后的第一个） */
        @Volatile var coreGen = 0
            private set
        /** 真正退出（exit）开始的时刻（开机时钟）；0 = 没在退出。退出流程里界面不要把引擎重建回来 */
        @Volatile var exitAt = 0L
            private set
        private val killed = java.util.concurrent.atomic.AtomicBoolean(false)

        /** 拿引擎；没有就建一个（主线程调用）。createdBy：activity / service / service_sticky */
        fun get(ctx: Context, createdBy: String): Core {
            inst?.let { return it }
            synchronized(this) {
                inst?.let { return it }
                val c = Core(ctx.applicationContext, createdBy)
                inst = c
                c.init()
                return c
            }
        }

        fun trimName(level: Int): String = when (level) {
            ComponentCallbacks2.TRIM_MEMORY_RUNNING_MODERATE -> "RUNNING_MODERATE"
            ComponentCallbacks2.TRIM_MEMORY_RUNNING_LOW -> "RUNNING_LOW"
            ComponentCallbacks2.TRIM_MEMORY_RUNNING_CRITICAL -> "RUNNING_CRITICAL"
            ComponentCallbacks2.TRIM_MEMORY_UI_HIDDEN -> "UI_HIDDEN"
            ComponentCallbacks2.TRIM_MEMORY_BACKGROUND -> "BACKGROUND"
            ComponentCallbacks2.TRIM_MEMORY_MODERATE -> "MODERATE"
            ComponentCallbacks2.TRIM_MEMORY_COMPLETE -> "COMPLETE"
            else -> "L$level"
        }

        private val wallFmt = SimpleDateFormat("MM-dd HH:mm:ss", Locale.US)
        fun wall(ms: Long): String = synchronized(wallFmt) { wallFmt.format(Date(ms)) }
    }

    val createdBy = createdBy
    /** 0.3.2：本进程第几代引擎；linkReused = 接管了上一代的 Link（没 new 第二个桥） */
    var gen = 0; private set
    var linkReused = false; private set
    val main = Handler(Looper.getMainLooper())
    private val bg = Executors.newSingleThreadExecutor { r -> Thread(r, "glassear-bg").apply { isDaemon = true } }
    lateinit var link: Link; private set
    lateinit var ear: Ear; private set
    lateinit var voice: Voice; private set
    lateinit var head: Head; private set
    lateinit var sys: Sys; private set

    @Volatile var ui: Ui? = null; private set
    /** 界面不在时收到的最后一条 text 指令，界面挂上时补显示 */
    @Volatile private var pendingText: JSONObject? = null

    val keyLines = ArrayDeque<String>()
    private val fmt = SimpleDateFormat("HH:mm:ss", Locale.US)
    private val startedAt = SystemClock.elapsedRealtime()

    // 可由手机 cfg 调整（原样从 0.3.0 MainActivity 搬来）
    @Volatile var hbMs = 5000L
    @Volatile var hbAll = true
    /** 转头补发心跳：两次补发至少隔这么久（默认 2 秒）。 */
    @Volatile var hbTurnGapMs = 2000L
    private var lastTurnHbAt = 0L
    private var turnHbPending = false
    @Volatile var moveThrottleMs = 100L
    @Volatile var abortBcast = false
    @Volatile var consumeKeys = false
    /** 调试信息（顶部状态、录音、按键）显示与否。 */
    @Volatile var hud = true
    /** 上区字号：满宽能放 fastCols 个字时的字号为上限，放 fastMinCols 个字时为下限（自动缩字）；下区同理。 */
    @Volatile var fastCols = 12
    @Volatile var fastMinCols = 20
    @Volatile var slowCols = 22
    @Volatile var slowMinCols = 32
    @Volatile var fastColor = 0xFF00FF00.toInt()
    @Volatile var slowColor = 0xFF00A800.toInt()
    /** 0.4.0 roll：已说部分的暗色（roll 没给 dim_color 时用）。亮 #00FF00、下区 #00A800，这里取 #008000（约一半亮度，镜片上仍可读）。 */
    @Volatile var rollDimColor = 0xFF008000.toInt()
    /** 0.4.0 roll：读局行 note 的颜色（没给 note_color 时用），再暗一档 #007000，靠小字号和位置和答案区分。 */
    @Volatile var rollNoteColor = 0xFF007000.toInt()
    /**
     * 0.5.0 hud 状态（{"cmd":"hud"} 按字段合并，见 proto Hud）。皮肤（plain / term / 0.5.1 os）也在里面，存盘（prefs glassear 的 skin），
     * 重启后记得上次的选择；其它字段不存盘（大脑 / 手机断线恢复时会整份重发）。
     */
    @Volatile var hudState: Hud.State = Hud.EMPTY
    /** 0.5.1：os 皮肤画 tele 读数（本地调试开关，cfg os_tele；默认不画，不进 hud 协议，不存盘）。 */
    @Volatile var osTele = false
    private val uiPrefs by lazy { app.getSharedPreferences(Sys.PREFS, Context.MODE_PRIVATE) }
    /** 0.5.0 摄像头探针（只测不上线）。 */
    val cam by lazy { CamProbe(app, { j -> bg.execute { link.send(j) } }, { s -> note(s) }) }
    /** 0.5.3 连续取帧（漫游用，手机 {"cmd":"cam"} 开关；只在界面前台时开相机）。 */
    lateinit var camStream: CamStream; private set
    /** 0.5.5 第一视角录像（手机 {"cmd":"rec","op":...}，见 Rec / RecNet） */
    lateinit var rec: Rec; private set
    private val recCmd = Executors.newSingleThreadExecutor { r -> Thread(r, "glassear-rec-cmd").apply { isDaemon = true } }

    /** 界面在前台（onResume ~ onPause）。心跳 fg 字段。0.5.3：变了告诉连续取帧（后台不许开相机） */
    @Volatile var resumed = false
        set(v) {
            field = v
            if (::camStream.isInitialized) camStream.setForeground(v)
        }
    var hbCount = 0L; private set
    var keyCount = 0L; private set
    @Volatile private var lastProbe: JSONObject? = null
    @Volatile var lastNote = ""; private set
    @Volatile private var closed = false
    /** 0.3.2：引擎已关（shutdown 过）。界面回前台发现引擎关了就重建（MainActivity.ensureCore） */
    val isClosed: Boolean get() = closed

    // ------------------------------------------------------------------ 0.3.1 保活与留证据的状态
    /** 前台服务 onStartCommand 次数（含粘性重启） */
    @Volatile var svcStarts = 0
    /** 粘性重启次数（系统杀进程后按 START_STICKY 重建服务，intent=null） */
    @Volatile var svcSticky = 0
    /** startForeground 结果：ok / 错误信息 / 未调用 */
    @Volatile var fgsState = "未启动"
    @Volatile var fgsSince = 0L
    @Volatile var trimLast = -1
    @Volatile var trimLastAt = 0L
    @Volatile var trimCount = 0
    @Volatile var lowMemCount = 0
    @Volatile var taskRemovedCount = 0
    private var wakeLock: PowerManager.WakeLock? = null
    @Volatile private var wlAcquires = 0
    @Volatile private var wlSince = 0L
    /** 启动时读到的「上几次进程怎么死的」（ApplicationExitInfo 摘要），心跳不带全文，只带最近一条 */
    @Volatile private var lastExit: JSONObject? = null

    private val keyReceiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context?, intent: Intent?) {
            val a = intent?.action ?: return
            val ordered = isOrderedBroadcast
            report(JSONObject().put("t", "key").put("src", "broadcast").put("action", a.substringAfterLast('.'))
                .put("full_action", a).put("ordered", ordered).put("aborted", abortBcast && ordered)
                .put("extras", intent.extras?.keySet()?.joinToString(",") ?: ""))
            if (abortBcast && ordered) abortBroadcast()
        }
    }

    private val memCb = object : ComponentCallbacks2 {
        override fun onTrimMemory(level: Int) {
            // 先发 life 事件，再做别的
            trimLast = level; trimLastAt = System.currentTimeMillis(); trimCount++
            lifeNow("onTrimMemory ${trimName(level)}($level)", JSONObject().put("level", level).put("level_name", trimName(level)))
        }
        override fun onLowMemory() {
            lowMemCount++
            lifeNow("onLowMemory", null)
        }
        override fun onConfigurationChanged(newConfig: Configuration) {}
    }

    // ------------------------------------------------------------------ 建立 / 关闭

    private fun init() {
        coreGen++
        gen = coreGen
        hudState = Hud.EMPTY.copy(skin = Hud.skinOf(runCatching { uiPrefs.getString("skin", null) }.getOrNull()) ?: Hud.SKIN_PLAIN)
        val old = procLink
        if (old != null && old.bridge != null) {
            old.rebind(::onPhoneMessage) { s -> note(s) }
            link = old
            linkReused = true
        } else {
            link = Link(::onPhoneMessage) { s -> note(s) }
            link.init()
            procLink = link
        }
        ear = Ear(app, link, { link.bridge }, { s -> note(s) })
        voice = Voice(app, link) { s -> note(s) }
        try { voice.initTts(null) } catch (t: Throwable) { note("TTS 初始化异常 ${t.message}") }
        head = Head(app) { main.post { turnHb() } }
        try { note("转头检测：" + head.start()) } catch (t: Throwable) { note("转头检测启动异常 ${t.message}") }
        camStream = CamStream(app, { j, b -> link.send(j, b) }, { s -> note(s) },
            stillMs = { runCatching { head.headJson().optLong("still_ms", -1L) }.getOrDefault(-1L) },
            playing = { voice.receiving },
            linkUp = { link.connState != "断开" })
        camStream.setForeground(resumed)
        rec = Rec(this)
        sys = Sys(app, link, { voice.ownSessions() }, { voice.mediaAs = it })
        try { sys.startWatch() } catch (t: Throwable) { note("播放监视启动异常 ${t.message}") }
        try { sys.startCallGuard() } catch (t: Throwable) { note("通话保护启动异常 ${t.message}") }
        try { sys.applyMute("onCreate") } catch (t: Throwable) { note("提示音静音异常 ${t.message}") }
        val f = IntentFilter()
        MainActivity.SPRITE_ACTIONS.forEach { f.addAction(it) }
        f.priority = IntentFilter.SYSTEM_HIGH_PRIORITY - 1
        try { app.registerReceiver(keyReceiver, f) } catch (t: Throwable) { note("注册镜腿广播失败 ${t.message}") }
        runCatching { app.registerComponentCallbacks(memCb) }
        // 进程起来后第一件事：告诉手机这是谁建的引擎、上次进程是怎么死的
        lifeNow("core_init by=$createdBy gen=$gen${if (linkReused) " link=reused" else ""}",
            JSONObject().put("by", createdBy).put("gen", gen).put("link_reused", linkReused))
        bg.execute { reportExitReasons() }
        if (!ear.hasPerm()) {
            note("没有麦克风权限（界面挂上时会请求）")
            runProbe("启动(无权限)")
        } else {
            runProbe("启动")
        }
        main.postDelayed(hbRunnable, 1000)
    }

    /** 真正退出（连按 3 次返回 / 手机 exit）：停服务、停录音、释放一切。和 0.3.0 Activity.onDestroy 做的事一样。 */
    fun shutdown(why: String) {
        if (closed) return
        closed = true
        lifeNow("core_shutdown $why", null)
        main.removeCallbacksAndMessages(null)
        runCatching { app.unregisterReceiver(keyReceiver) }
        runCatching { app.unregisterComponentCallbacks(memCb) }
        runCatching { ear.stop("onDestroy") }
        runCatching { voice.shutdown() }
        runCatching { head.stop() }
        runCatching { rec.shutdown() }
        runCatching { camStream.shutdown() }
        runCatching { sys.stopWatch() }
        runCatching { sys.stopCallGuard() }
        runCatching { sys.restoreMute() }
        releaseWake("shutdown")
        runCatching { link.send(JSONObject().put("t", "life").put("ev", "onDestroy")) }
        bg.shutdown()
        synchronized(Companion) { if (inst === this) inst = null }
        runCatching { app.stopService(Intent(app, EarService::class.java)) }
    }

    // ------------------------------------------------------------------ 界面挂 / 摘

    fun attachUi(u: Ui) {
        ui = u
        pendingText?.let { j -> pendingText = null; runCatching { u.showText(j) } }
        main.post { u.refreshUi() }
    }

    fun detachUi(u: Ui) {
        if (ui === u) ui = null
    }

    fun onPermResult(granted: Boolean, grantResults: IntArray) {
        note("麦克风权限：${if (granted) "已授予" else "被拒绝"}")
        report(JSONObject().put("t", "perm").put("granted", granted).put("perm_record", ear.hasPerm())
            .put("results", JSONArray(grantResults.toList())))
        if (granted) runProbe("授权后")
    }

    fun note(s: String) {
        lastNote = s
        Log.i(TAG, s)
        main.post { ui?.refreshUi() }
    }

    // ------------------------------------------------------------------ 0.3.1 life 事件 / 唤醒锁 / 电池优化

    /**
     * 立刻（在当前线程上同步）发一条 life 事件。ev 是给人看的一句话（手机 App 的 /events 只记 ev），
     * 细节放其他字段。用在「可能马上就死」的回调里：先发再做别的。
     */
    fun lifeNow(ev: String, extra: JSONObject?) {
        Log.w(TAG, "life: $ev")
        if (!::link.isInitialized) return
        val j = extra ?: JSONObject()
        j.put("t", "life").put("ev", ev).put("life", lifeJson())
        runCatching { link.send(j) }
    }

    fun lifeJson(): JSONObject {
        val o = JSONObject()
        o.put("pid", Process.myPid())
        o.put("proc_start", wall(procStartWall))
        o.put("proc_start_ms", procStartWall)
        o.put("proc_up_s", (SystemClock.elapsedRealtime() - procStartElapsed) / 1000)
        o.put("core_by", createdBy)
        o.put("core_gen", gen)
        o.put("link_reused", linkReused)
        o.put("svc_starts", svcStarts)
        o.put("svc_sticky", svcSticky)
        o.put("fgs", fgsState)
        o.put("fgs_up_s", if (fgsSince > 0) (SystemClock.elapsedRealtime() - fgsSince) / 1000 else -1)
        o.put("wake", wakeLock?.isHeld == true)
        o.put("wake_n", wlAcquires)
        o.put("trim", trimLast)
        o.put("trim_name", if (trimLast >= 0) trimName(trimLast) else "")
        o.put("trim_at", if (trimLastAt > 0) wall(trimLastAt) else "")
        o.put("trim_n", trimCount)
        o.put("lowmem_n", lowMemCount)
        o.put("task_removed_n", taskRemovedCount)
        runCatching {
            val pm = app.getSystemService(Context.POWER_SERVICE) as PowerManager
            o.put("batt_opt_ignored", pm.isIgnoringBatteryOptimizations(app.packageName))
            o.put("idle", pm.isDeviceIdleMode)
            if (Build.VERSION.SDK_INT >= 23) o.put("light_idle", runCatching {
                PowerManager::class.java.getMethod("isLightDeviceIdleMode").invoke(pm) as Boolean }.getOrDefault(false))
            o.put("power_save", pm.isPowerSaveMode)
        }
        runCatching {
            val am = app.getSystemService(Context.ACTIVITY_SERVICE) as ActivityManager
            o.put("bg_restricted", am.isBackgroundRestricted)
            val st = ActivityManager.RunningAppProcessInfo()
            ActivityManager.getMyMemoryState(st)
            o.put("importance", st.importance)
            o.put("last_trim", st.lastTrimLevel)
        }
        runCatching {
            val us = app.getSystemService(Context.USAGE_STATS_SERVICE) as UsageStatsManager
            o.put("bucket", us.appStandbyBucket)
        }
        lastExit?.let { o.put("last_exit", it.optString("sum")) }
        return o
    }

    /** 录音在跑就持有部分唤醒锁，不在跑就放掉（心跳里和录音开关时各对一次）。 */
    @SuppressLint("WakelockTimeout")
    fun syncWake(why: String) {
        val want = ::ear.isInitialized && ear.isRunning() && !closed
        try {
            if (want) {
                val wl = wakeLock ?: (app.getSystemService(Context.POWER_SERVICE) as PowerManager)
                    .newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "GlassEar:rec").apply { setReferenceCounted(false) }
                wakeLock = wl
                if (!wl.isHeld) {
                    wl.acquire()
                    wlAcquires++
                    wlSince = SystemClock.elapsedRealtime()
                    Log.i(TAG, "唤醒锁：拿到（$why）")
                }
            } else releaseWake(why)
        } catch (t: Throwable) {
            note("唤醒锁异常 ${t.javaClass.simpleName}: ${t.message}")
        }
    }

    private fun releaseWake(why: String) {
        runCatching {
            wakeLock?.let { if (it.isHeld) { it.release(); Log.i(TAG, "唤醒锁：放掉（$why）") } }
        }
    }

    /** 电池优化白名单状态；request=true 时尝试弹系统授权框（眼镜上要有人点，弹不出就如实回报）。 */
    fun battOpt(request: Boolean): JSONObject {
        val o = JSONObject()
        val pm = app.getSystemService(Context.POWER_SERVICE) as PowerManager
        o.put("ignored", runCatching { pm.isIgnoringBatteryOptimizations(app.packageName) }.getOrDefault(false))
        val req = Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS).setData(Uri.parse("package:${app.packageName}"))
        val list = Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS)
        o.put("request_resolves", runCatching { app.packageManager.resolveActivity(req, 0)?.activityInfo?.let { "${it.packageName}/${it.name}" } }.getOrNull() ?: JSONObject.NULL)
        o.put("settings_resolves", runCatching { app.packageManager.resolveActivity(list, 0)?.activityInfo?.let { "${it.packageName}/${it.name}" } }.getOrNull() ?: JSONObject.NULL)
        if (request && !o.optBoolean("ignored")) {
            o.put("launched", runCatching { app.startActivity(req.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)); "ok" }
                .getOrElse { "${it.javaClass.simpleName}: ${it.message}" })
        }
        return o
    }

    /** 系统记的本 App 最近几次进程退出原因（安卓 11+）。启动时发一次 life 事件给手机。 */
    private fun reportExitReasons() {
        if (Build.VERSION.SDK_INT < 30) return
        try {
            val am = app.getSystemService(Context.ACTIVITY_SERVICE) as ActivityManager
            val list = am.getHistoricalProcessExitReasons(app.packageName, 0, 8)
            val arr = JSONArray()
            for (e in list) arr.put(exitJson(e))
            val sum = list.take(4).joinToString(" | ") { e ->
                "${wall(e.timestamp)} ${reasonName(e.reason)}" + (e.description?.let { " ($it)" } ?: "") + " imp=${e.importance}"
            }
            lastExit = arr.optJSONObject(0)
            lifeNow("exit_reasons: ${if (list.isEmpty()) "系统里没有记录" else sum}", JSONObject().put("exits", arr))
        } catch (t: Throwable) {
            lifeNow("exit_reasons 读取失败 ${t.javaClass.simpleName}: ${t.message}", null)
        }
    }

    private fun exitJson(e: ApplicationExitInfo): JSONObject = JSONObject()
        .put("at", wall(e.timestamp)).put("ts", e.timestamp).put("pid", e.pid)
        .put("reason", e.reason).put("reason_name", reasonName(e.reason)).put("sub", runCatching {
            ApplicationExitInfo::class.java.getMethod("getSubReason").invoke(e) }.getOrNull() ?: JSONObject.NULL)
        .put("status", e.status).put("importance", e.importance).put("desc", e.description ?: "")
        .put("pss_kb", e.pss).put("rss_kb", e.rss).put("proc", e.processName)
        .put("sum", "${wall(e.timestamp)} ${reasonName(e.reason)}" + (e.description?.let { " ($it)" } ?: "") + " imp=${e.importance}")

    private fun reasonName(r: Int): String = when (r) {
        ApplicationExitInfo.REASON_UNKNOWN -> "UNKNOWN"
        ApplicationExitInfo.REASON_EXIT_SELF -> "EXIT_SELF"
        ApplicationExitInfo.REASON_SIGNALED -> "SIGNALED"
        ApplicationExitInfo.REASON_LOW_MEMORY -> "LOW_MEMORY"
        ApplicationExitInfo.REASON_CRASH -> "CRASH"
        ApplicationExitInfo.REASON_CRASH_NATIVE -> "CRASH_NATIVE"
        ApplicationExitInfo.REASON_ANR -> "ANR"
        ApplicationExitInfo.REASON_INITIALIZATION_FAILURE -> "INIT_FAILURE"
        ApplicationExitInfo.REASON_PERMISSION_CHANGE -> "PERMISSION_CHANGE"
        ApplicationExitInfo.REASON_EXCESSIVE_RESOURCE_USAGE -> "EXCESSIVE_RESOURCE_USAGE"
        ApplicationExitInfo.REASON_USER_REQUESTED -> "USER_REQUESTED"
        ApplicationExitInfo.REASON_USER_STOPPED -> "USER_STOPPED"
        ApplicationExitInfo.REASON_DEPENDENCY_DIED -> "DEPENDENCY_DIED"
        ApplicationExitInfo.REASON_OTHER -> "OTHER"
        14 -> "FREEZER"
        15 -> "PACKAGE_STATE_CHANGE"
        16 -> "PACKAGE_UPDATED"
        else -> "R$r"
    }

    // ------------------------------------------------------------------ 心跳 / 探测

    private var lastHeadFix = 0L
    private val hbRunnable = object : Runnable {
        override fun run() {
            if (closed) return
            // 转头传感器没数据：前台时重注册（0.3.0 实测后台注册收不到事件）；0.3.1 有前台服务时也试（前台服务进程的 UID 不算空闲），最多 30 秒一次
            if ((resumed || fgsState == "ok") && ::head.isInitialized && SystemClock.elapsedRealtime() - lastHeadFix > 30_000) {
                runCatching { if (head.ensureAlive()) { lastHeadFix = SystemClock.elapsedRealtime(); note("转头检测：没数据，重新注册 ${head.mode}") } }
            }
            syncWake("hb")
            sendHb("timer")
            ui?.refreshUi()
            main.postDelayed(this, hbMs)
        }
    }

    /** 发一次心跳（主线程调用）。 */
    private fun sendHb(why: String) {
        hbCount++
        val n = hbCount
        bg.execute {
            val mk = { hbJson(n, why) }
            if (hbAll) link.sendAll(mk) else link.send(mk())
        }
    }

    /** 判定转头后补发心跳：距上次补发不到 hbTurnGapMs 就排到那个时刻（合并成一次），不刷屏。 */
    private fun turnHb() {
        if (closed) return
        val now = SystemClock.elapsedRealtime()
        val wait = lastTurnHbAt + hbTurnGapMs - now
        if (wait <= 0) {
            lastTurnHbAt = now
            sendHb("turn")
        } else if (!turnHbPending) {
            turnHbPending = true
            main.postDelayed({
                turnHbPending = false
                lastTurnHbAt = SystemClock.elapsedRealtime()
                sendHb("turn")
            }, wait)
        }
    }

    private fun hbJson(n: Long, why: String = "timer"): JSONObject = JSONObject().put("t", "hb").put("n", n).put("hb_why", why)
        .put("app_ver", BuildConfig.VERSION_NAME).put("app_code", BuildConfig.VERSION_CODE)
        .put("uptime_ms", SystemClock.elapsedRealtime() - startedAt)
        .put("fg", resumed).put("sdk_int", Build.VERSION.SDK_INT).put("model", Build.MODEL)
        .put("perm_record", ear.hasPerm())
        .put("keys", keyCount)
        .put("rec", ear.isRunning())
        .put("dev", devJson(true))
        .put("link", link.statsJson())
        .put("audio", ear.statsJson())
        .put("tts", voice.ttsSummary())
        .put("play", voice.playSummary())
        .put("cam", camStream.summaryJson())
        .put("rec", rec.summaryJson())
        .put("life", lifeJson())

    /** 电量 / 充电 / 温度 / 屏幕 / 前台 / 录音（ACTION_BATTERY_CHANGED 粘性广播 + BatteryManager + PowerManager）。 */
    fun devJson(withLife: Boolean = false): JSONObject {
        val o = JSONObject()
        try {
            val i = app.registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED))
            if (i != null) {
                val level = i.getIntExtra(BatteryManager.EXTRA_LEVEL, -1)
                val scale = i.getIntExtra(BatteryManager.EXTRA_SCALE, -1)
                val status = i.getIntExtra(BatteryManager.EXTRA_STATUS, -1)
                val plugged = i.getIntExtra(BatteryManager.EXTRA_PLUGGED, 0)
                o.put("bat_pct", if (level >= 0 && scale > 0) level * 100 / scale else JSONObject.NULL)
                o.put("charging", status == BatteryManager.BATTERY_STATUS_CHARGING || status == BatteryManager.BATTERY_STATUS_FULL)
                o.put("plugged", when (plugged) { 0 -> "none"; BatteryManager.BATTERY_PLUGGED_AC -> "ac"; BatteryManager.BATTERY_PLUGGED_USB -> "usb"
                    BatteryManager.BATTERY_PLUGGED_WIRELESS -> "wireless"; else -> "p$plugged" })
                o.put("bat_status", status)
                i.getIntExtra(BatteryManager.EXTRA_TEMPERATURE, Int.MIN_VALUE).takeIf { it != Int.MIN_VALUE }?.let { o.put("temp_c", it / 10.0) }
                i.getIntExtra(BatteryManager.EXTRA_VOLTAGE, -1).takeIf { it > 0 }?.let { o.put("volt_mv", it) }
            }
        } catch (t: Throwable) { o.put("bat_err", "${t.javaClass.simpleName}: ${t.message}") }
        runCatching {
            val bm = app.getSystemService(Context.BATTERY_SERVICE) as BatteryManager
            if (!o.has("bat_pct") || o.isNull("bat_pct")) o.put("bat_pct", bm.getIntProperty(BatteryManager.BATTERY_PROPERTY_CAPACITY))
            val cur = bm.getIntProperty(BatteryManager.BATTERY_PROPERTY_CURRENT_NOW)
            if (cur != Int.MIN_VALUE && cur != 0) o.put("cur_ma", Math.round(cur / 100.0) / 10.0)   // 微安 → 毫安（正负号各机型不一）
        }
        runCatching { o.put("screen_on", (app.getSystemService(Context.POWER_SERVICE) as PowerManager).isInteractive) }
        o.put("fg", resumed).put("rec", if (::ear.isInitialized) ear.isRunning() else false)
        if (::head.isInitialized) {
            runCatching { o.put("head", head.headJson()) }
            runCatching { o.put("head_dbg", head.dbgJson()) }
        }
        // 0.3.1：手机 App 0.5.1 把 dev 原样透传到 /status 的 glass_dev，所以 life 在 dev 里也放一份（head 契约不动）
        if (withLife) runCatching { o.put("life", lifeJson()) }
        return o
    }

    fun sendHello(why: String) {
        if (closed) return
        bg.execute {
            link.sendAll {
                JSONObject().put("t", "hello").put("why", why).put("app_ver", BuildConfig.VERSION_NAME)
                    .put("app_code", BuildConfig.VERSION_CODE).put("pkg", app.packageName)
                    .put("activity", MainActivity::class.java.name).put("sdk_int", Build.VERSION.SDK_INT).put("model", Build.MODEL)
                    .put("perm_record", ear.hasPerm()).put("link", link.statsJson())
                    .put("disp", runCatching { ui?.dispJson() }.getOrNull() ?: JSONObject.NULL)
                    .put("dev", devJson()).put("tts", voice.ttsSummary()).put("gain_cfg", ear.gainJson())
                    .put("life", lifeJson())
            }
        }
    }

    private val probing = java.util.concurrent.atomic.AtomicBoolean(false)

    /** 收音源探测要 5~8 秒，单开线程跑，不堵心跳和按键回报。 */
    fun runProbe(why: String) {
        if (!probing.compareAndSet(false, true)) { note("探测已在进行，忽略（$why）"); return }
        Thread({
            try {
                note("探测收音源（$why）…")
                val p = try { ear.probe(ear.hasPerm()) } catch (t: Throwable) {
                    JSONObject().put("t", "probe").put("error", "${t.javaClass.simpleName}: ${t.message}")
                }
                p.put("why", why)
                lastProbe = p
                var r = link.send(p)
                if (r != 0) {
                    // 整包发不出去（可能太大）：只发精简版
                    val slim = JSONObject().put("t", "probe").put("why", "$why(精简,整包 ret=$r)")
                    for (k in listOf("sdk_int", "release", "model", "perm_record", "unprocessed_prop")) slim.put(k, p.opt(k))
                    val arr = JSONArray()
                    p.optJSONArray("sources")?.let { src ->
                        for (i in 0 until src.length()) src.optJSONObject(i)?.let { o ->
                            arr.put(JSONObject().put("source", o.optString("source")).put("init", o.optString("init"))
                                .put("rms_dbfs", o.opt("rms_dbfs")).put("silenced", o.opt("silenced")))
                        }
                    }
                    slim.put("sources", arr)
                    r = link.send(slim)
                }
                val ok = p.optJSONArray("sources")?.let { arr ->
                    (0 until arr.length()).mapNotNull { arr.optJSONObject(it) }.filter { it.optString("init") == "ok" }
                        .joinToString(" ") { "${it.optString("source").take(6)}:${it.optDouble("rms_dbfs").toInt()}" }
                } ?: ""
                note("探测完成 发送=$r 可用：$ok")
            } finally {
                probing.set(false)
            }
        }, "glassear-probe").start()
    }

    // ------------------------------------------------------------------ 手机来的指令

    private fun onPhoneMessage(rxName: String, json: JSONObject?, dump: String, bin: ByteArray?, reply: CXRServiceBridge.Reply?) {
        val cmd = json?.optString("cmd", "") ?: ""
        if (cmd == "play_chunk") {
            // 音频块：直接在收消息的线程里收（不排主线程、不打整包日志）
            try { voice.chunk(json!!, bin) } catch (t: Throwable) { Log.e(TAG, "play_chunk 异常", t) }
            return
        }
        Log.i(TAG, "rx name=$rxName json=${json?.toString()?.take(300)} dump=${dump.take(200)} bin=${bin?.size}")
        val cseq = json?.optLong("cseq", -1) ?: -1
        if (reply != null) {
            // 走 MsgReplyCallback 订阅进来的：立刻 reply.end 一份回执，测 reply 能不能回到手机
            runCatching {
                val c = Caps()
                c.write("json")
                c.write(JSONObject().put("t", "reply").put("rx_name", rxName).put("cmd", cmd).put("cseq", cseq).toString())
                reply.end(c)
            }
        }
        if (json == null) {
            note("收到 $rxName 但不是 JSON：$dump")
            bg.execute { link.send(JSONObject().put("t", "ack").put("ok", false).put("err", "not json").put("rx_name", rxName).put("dump", dump)) }
            return
        }
        main.post { handleCmd(cmd, cseq, rxName, json, bin) }
    }

    private fun ack(cmd: String, cseq: Long, rxName: String, ok: Boolean, extra: JSONObject? = null) {
        val j = extra ?: JSONObject()
        j.put("t", "ack").put("cmd", cmd).put("cseq", cseq).put("rx_name", rxName).put("ok", ok)
        bg.execute { link.send(j) }
    }

    /** 界面不在（只有服务在跑，比如进程被杀后粘性重启）时尝试把界面拉起来；安卓 10+ 后台拉界面可能被系统拦，拦了就算了 */
    private fun tryLaunchUi(why: String): String = runCatching {
        app.startActivity(Intent(app, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
        note("界面不在，尝试拉起（$why）")
        "launched"
    }.getOrElse { "${it.javaClass.simpleName}: ${it.message}" }

    private fun handleCmd(cmd: String, cseq: Long, rxName: String, j: JSONObject, bin: ByteArray?) {
        if (closed) return
        when (cmd) {
            "text" -> {
                val u = ui
                if (u != null) ack(cmd, cseq, rxName, true, u.showText(j))
                else {
                    pendingText = j
                    ack(cmd, cseq, rxName, false, JSONObject().put("err", "界面不在（只有前台服务在跑），已暂存，界面起来后补显示")
                        .put("launch", tryLaunchUi("text")))
                }
            }
            "hud" -> {
                // 0.5.0：按字段合并（proto Hud.merge）；界面不在也合并进状态，界面挂上时整份重套
                val m = Hud.merge(hudState, j.opt("hud"))
                setHud(m.state)
                val u = ui
                runCatching { u?.hudUi(m) }
                ack(cmd, cseq, rxName, true, JSONObject().put("hud_ok", true).put("skin", hudState.skin)
                    .put("changed", JSONArray(m.changed.toList())).put("boot", m.boot).put("reset", m.reset).put("ui", u != null))
            }
            "page" -> {
                // 0.6.0 自定义页：电脑渲染好的位图（proto Page）。界面不在就回 page_ok=false，电脑端过会儿补整屏
                val u = ui
                val r = if (u == null) JSONObject().put("page_ok", false).put("err", "界面不在").put("launch", tryLaunchUi("page"))
                    else try { u.pageUi(j, bin) } catch (t: Throwable) { JSONObject().put("page_ok", false).put("err", "${t.javaClass.simpleName}: ${t.message}") }
                if (r != null) ack(cmd, cseq, rxName, r.optBoolean("page_ok"), r)
            }
            "cam" -> {
                // 0.5.3 连续取帧：开关 / 参数 / kick / 按需高清（见 CamStream）。回执带整份状态
                if (j.has("hires")) {
                    val e = try { camStream.requestHires(j) } catch (t: Throwable) { "${t.javaClass.simpleName}: ${t.message}" }
                    val extra = JSONObject().put("hid", j.optLong("hid")).put("cam", camStream.statusJson())
                    if (e != null) extra.put("err", e)
                    ack(cmd, cseq, rxName, e == null, extra)
                    return
                }
                val r = try { camStream.command(j) } catch (t: Throwable) {
                    JSONObject().put("err", "${t.javaClass.simpleName}: ${t.message}")
                }
                ack(cmd, cseq, rxName, !r.has("err"), JSONObject().put("cam", r))
            }
            "rec" -> {
                // 0.5.5 第一视角录像：start / stop / status / list / delete / stat / read（链路分块）/ srv（眼镜 HTTP）/ p2p / net。
                // read_ack 是分块传的流控包，量大，不回执；其余在单独线程上做（开录要等相机最多 5 秒），回执 rec = 结果
                val op = j.optString("op", "status")
                if (op == "read_ack") { runCatching { rec.command(j) }; return }
                recCmd.execute {
                    val r = try { rec.command(j) } catch (t: Throwable) { JSONObject().put("ok", false).put("code", "EXCEPTION").put("err", "${t.javaClass.simpleName}: ${t.message}") }
                    ack(cmd, cseq, rxName, r.optBoolean("ok"), JSONObject().put("rec", r).put("op", op))
                }
            }
            "cam_probe" -> {
                // 0.5.0 摄像头探针（只测不上线）：结果异步发 {"t":"cam_probe",...}（手机 /events、/ear/status 的 cam_probe）
                if (camStream.want) {
                    ack(cmd, cseq, rxName, false, JSONObject().put("err", "连续取帧开着（相机同一时间只给一个使用者），先 POST /ear/cam?on=0"))
                    return
                }
                val r = cam.start(j, resumed)
                if (j.optBoolean("request_perm", false) && !cam.hasPerm()) runCatching { ui?.requestCameraPerm() }
                ack(cmd, cseq, rxName, r.optBoolean("ok"), r)
            }
            "say" -> {
                val r = try { voice.say(j) } catch (t: Throwable) { JSONObject().put("ok", false).put("err", "${t.javaClass.simpleName}: ${t.message}") }
                ack(cmd, cseq, rxName, r.optBoolean("ok"), r)
            }
            "say_stop" -> ack(cmd, cseq, rxName, true, JSONObject().put("stopped", voice.stopSay()))
            "tts" -> {
                // 不带 engine：只回当前 TTS 信息；带 engine（或 reinit=true）：按指定引擎重新初始化，结果异步发 tts_info
                if (j.has("engine") || j.optBoolean("reinit", false)) {
                    voice.initTts(j.optString("engine", "").ifBlank { null })
                    ack(cmd, cseq, rxName, true, JSONObject().put("note", "重新初始化中，结果看 tts_info"))
                } else ack(cmd, cseq, rxName, true, voice.buildTtsInfo("手机查询"))
            }
            "play_begin" -> {
                val r = try { voice.begin(j, bin) } catch (t: Throwable) { JSONObject().put("ok", false).put("err", "${t.javaClass.simpleName}: ${t.message}") }
                ack(cmd, cseq, rxName, r.optBoolean("ok"), r)
            }
            "play_end" -> {
                val r = try { voice.end(j) } catch (t: Throwable) { JSONObject().put("ok", false).put("state", "error").put("err", "${t.javaClass.simpleName}: ${t.message}") }
                ack(cmd, cseq, rxName, r.optBoolean("ok"), r)
            }
            "play_stop" -> ack(cmd, cseq, rxName, true, JSONObject().put("stopped", voice.stopPlayback("phone")))
            "hush" -> ack(cmd, cseq, rxName, true, voice.stopAll())
            "audio_start" -> {
                bg.execute {
                    val st = try { ear.start(j) } catch (t: Throwable) {
                        JSONObject().put("t", "audio_state").put("state", "error").put("err", "${t.javaClass.simpleName}: ${t.message}")
                    }
                    main.post { syncWake("audio_start") }
                    st.put("cseq", cseq).put("rx_name", rxName)
                    link.send(st)
                    note("audio_start ${j.optString("source")} → ${st.optString("state")} ${st.optString("err")}")
                }
            }
            "audio_stop" -> {
                bg.execute {
                    val st = ear.stop("phone")
                    main.post { syncWake("audio_stop") }
                    st.put("cseq", cseq).put("rx_name", rxName)
                    link.send(st)
                    note("audio_stop")
                }
            }
            "probe" -> {
                ack(cmd, cseq, rxName, true)
                runProbe("手机要求")
            }
            "cfg" -> {
                j.optString("up", "").takeIf { it.isNotBlank() }?.let { link.upName = it }
                j.optString("uplink", "").takeIf { it in listOf("caps", "data", "b64") }?.let { link.uplink = it }
                if (j.has("hb_ms")) hbMs = j.optLong("hb_ms", 5000).coerceIn(500, 60000)
                if (j.has("hb_all")) hbAll = j.optBoolean("hb_all", true)
                if (j.has("move_ms")) moveThrottleMs = j.optLong("move_ms", 100).coerceIn(0, 5000)
                if (j.has("abort_bcast")) abortBcast = j.optBoolean("abort_bcast", false)
                if (j.has("consume_keys")) consumeKeys = j.optBoolean("consume_keys", false)
                ear.applyGainCfg(j)
                if (j.has("hb_turn_gap_ms")) hbTurnGapMs = j.optLong("hb_turn_gap_ms", 2000).coerceIn(500, 60000)
                if (head.applyCfg(j)) note("转头检测重启：" + head.start())
                val muteRes = sys.applyCfg(j)
                if (j.has("hud")) { hud = j.optBoolean("hud", true); ui?.applyHudUi() }
                if (j.has("os_tele")) { osTele = j.optBoolean("os_tele", false); ui?.applyHudUi() }
                // 0.5.0：{"skin":"plain"|"term"} 一键切皮肤（存盘）；0.5.1 加 "os"，不认识的值按 plain（回包 skin 如实报）
                if (j.has("skin")) Hud.skinOrPlain(if (j.isNull("skin")) null else j.optString("skin", "")).let { sk ->
                    if (sk != hudState.skin) { setHud(hudState.copy(skin = sk)); runCatching { ui?.hudUi(null) } }
                }
                var restyle = false
                if (j.has("fast_cols")) { fastCols = j.optInt("fast_cols", fastCols).coerceIn(4, 40); restyle = true }
                if (j.has("fast_min_cols")) { fastMinCols = j.optInt("fast_min_cols", fastMinCols).coerceIn(4, 60); restyle = true }
                if (j.has("slow_cols")) { slowCols = j.optInt("slow_cols", slowCols).coerceIn(8, 60); restyle = true }
                if (j.has("slow_min_cols")) { slowMinCols = j.optInt("slow_min_cols", slowMinCols).coerceIn(8, 80); restyle = true }
                if (j.has("fast_color")) runCatching { fastColor = Color.parseColor(j.optString("fast_color")); restyle = true }
                if (j.has("slow_color")) runCatching { slowColor = Color.parseColor(j.optString("slow_color")); restyle = true }
                if (j.has("roll_dim_color")) runCatching { rollDimColor = Color.parseColor(j.optString("roll_dim_color")); restyle = true }
                if (j.has("roll_note_color")) runCatching { rollNoteColor = Color.parseColor(j.optString("roll_note_color")); restyle = true }
                if (restyle) ui?.applyZoneStyleUi()
                val subs = JSONObject()
                j.optJSONArray("subscribe")?.let { arr -> for (i in 0 until arr.length()) arr.optString(i).takeIf { it.isNotBlank() }?.let { subs.put(it, link.subscribeExtra(it)) } }
                ack(cmd, cseq, rxName, true, cfgJson().put("subscribed", subs).put("mute_result", muteRes ?: JSONObject.NULL))
            }
            "ping" -> {
                val pseq = j.optLong("pseq", -1)
                val via = j.optString("via", "")
                bg.execute {
                    val res = link.sendAll {
                        JSONObject().put("t", "pong").put("pseq", pseq).put("via", via).put("rx_name", rxName).put("cseq", cseq)
                    }
                    note("ping($rxName) → pong $res")
                }
            }
            "perm" -> {
                ack(cmd, cseq, rxName, true, JSONObject().put("perm_record", ear.hasPerm()))
                if (!ear.hasPerm()) runCatching { ui?.requestRecordPerm() }
            }
            "hello" -> sendHello("phone")
            "sensors" -> ack(cmd, cseq, rxName, true, JSONObject().put("sensors", head.sensorsJson()).put("head", head.headJson())
                .put("head_dbg", head.dbgJson()))
            "head" -> ack(cmd, cseq, rxName, true, JSONObject().put("head", head.headJson()).put("head_dbg", head.dbgJson()))
            "sysinfo" -> bg.execute {
                val r = try { sys.sysinfo(j) } catch (t: Throwable) { JSONObject().put("err", "${t.javaClass.simpleName}: ${t.message}") }
                ack(cmd, cseq, rxName, true, r)
            }
            "alias_probe" -> bg.execute { ack(cmd, cseq, rxName, true, try { sys.aliasProbe() } catch (t: Throwable) { JSONObject().put("err", "${t.message}") }) }
            "bcast" -> ack(cmd, cseq, rxName, true, sys.sendBcast(j.optString("action", "com.android.action.ACTION_SPRITE_BUTTON_CLICK"), j.optBoolean("ordered", false)))
            "audio_evts" -> ack(cmd, cseq, rxName, true, JSONObject().put("active", sys.activeJson()).put("evts", sys.evtsJson())
                .put("volumes", sys.volumesJson()).put("mute", sys.muteJson()))
            // 0.3.1：保活状态（只读）；batt_opt：电池优化白名单状态，request=true 才弹系统授权框
            "life" -> bg.execute {
                val r = JSONObject().put("life", lifeJson())
                if (Build.VERSION.SDK_INT >= 30) runCatching {
                    val am = app.getSystemService(Context.ACTIVITY_SERVICE) as ActivityManager
                    val arr = JSONArray()
                    am.getHistoricalProcessExitReasons(app.packageName, 0, j.optInt("n", 16).coerceIn(1, 64)).forEach { arr.put(exitJson(it)) }
                    r.put("exits", arr)
                }
                // 可选 pids：试读 /proc/<pid>/cmdline、status（看是谁强停了我们；普通 App 多半读不到，读不到就如实回报）
                j.optJSONArray("pids")?.let { arr ->
                    val po = JSONObject()
                    for (i in 0 until arr.length()) {
                        val pid = arr.optInt(i)
                        po.put(pid.toString(), JSONObject()
                            .put("cmdline", runCatching { java.io.File("/proc/$pid/cmdline").readText().replace('\u0000', ' ').trim() }.getOrElse { "读不到 ${it.javaClass.simpleName}: ${it.message}" })
                            .put("status", runCatching { java.io.File("/proc/$pid/status").readLines().filter { l -> l.startsWith("Name") || l.startsWith("Uid") || l.startsWith("PPid") }.joinToString("; ") }.getOrElse { "读不到 ${it.javaClass.simpleName}: ${it.message}" }))
                    }
                    r.put("pids", po)
                    r.put("force_stop_holders", runCatching { JSONArray(app.packageManager.getPackagesHoldingPermissions(
                        arrayOf("android.permission.FORCE_STOP_PACKAGES"), 0).map { it.packageName }) }.getOrElse { JSONArray().put("${it.message}") })
                    r.put("proc_visible", runCatching { java.io.File("/proc").list()?.count { it.all(Char::isDigit) } ?: -1 }.getOrDefault(-1))
                }
                ack(cmd, cseq, rxName, true, r)
            }
            "screen" -> {
                val u = ui
                val keep = j.optBoolean("keep", true)
                if (u == null) ack(cmd, cseq, rxName, false, JSONObject().put("err", "界面不在"))
                else ack(cmd, cseq, rxName, u.setKeepScreen(keep), JSONObject().put("keep", keep))
            }
            "batt_opt" -> ack(cmd, cseq, rxName, true, battOpt(j.optBoolean("request", false)))
            "exit" -> {
                ack(cmd, cseq, rxName, true)
                main.postDelayed({ exit("phone exit") }, 300)
            }
            else -> ack(cmd, cseq, rxName, false, JSONObject().put("err", "未知指令 $cmd"))
        }
        ui?.refreshUi()
    }

    /**
     * 退出：界面关掉 + 引擎关掉 + 前台服务停掉（0.3.0 里是 finish() → onDestroy 停一切），
     * 0.3.2 起最后把进程也结束掉：界面 onDestroy 后 150ms（界面不在就 1.5 秒兜底）exitProcess，
     * 保证下次 openApp 一定是冷启动（新进程、新桥），不会出现「界面被拉回来了但发不出消息」。
     */
    fun exit(why: String) {
        val u = ui
        exitAt = SystemClock.elapsedRealtime()
        shutdown(why)
        runCatching { u?.finishUi() }
        // shutdown 里 main.removeCallbacksAndMessages 已经做过，这里再排不会被清掉
        main.postDelayed({ killProcess("兜底 1.5 秒（$why）") }, if (u == null) 300 else 1500)
    }

    /** 界面 onDestroy 时调：正在退出就 150ms 后结束进程（给 life 消息一点时间发出去） */
    fun onUiDestroyed() {
        if (exitAt > 0) main.postDelayed({ killProcess("界面已销毁") }, 150)
    }

    private fun killProcess(why: String) {
        if (!killed.compareAndSet(false, true)) return
        val ms = SystemClock.elapsedRealtime() - exitAt
        lifeNow("exit_process $why，退出后 ${ms}ms 结束进程（下次 openApp 冷启动）", JSONObject().put("after_ms", ms))
        Log.w(TAG, "exitProcess（$why）")
        try { Thread.sleep(80) } catch (_: InterruptedException) {}
        kotlin.system.exitProcess(0)
    }

    fun cfgJson(): JSONObject = JSONObject().put("up", link.upName).put("uplink", link.uplink).put("hb_ms", hbMs)
        .put("hb_all", hbAll).put("move_ms", moveThrottleMs).put("abort_bcast", abortBcast).put("consume_keys", consumeKeys)
        .put("gain_cfg", ear.gainJson()).put("hud", hud).put("fast_cols", fastCols).put("fast_min_cols", fastMinCols)
        .put("slow_cols", slowCols).put("slow_min_cols", slowMinCols)
        .put("fast_color", String.format("#%08X", fastColor)).put("slow_color", String.format("#%08X", slowColor))
        .put("roll_dim_color", String.format("#%08X", rollDimColor)).put("roll_note_color", String.format("#%08X", rollNoteColor))
        .put("disp", runCatching { ui?.dispJson() }.getOrNull() ?: JSONObject.NULL)
        .put("hb_turn_gap_ms", hbTurnGapMs).put("head", head.cfgJson()).put("prompt", sys.muteJson())
        .put("skin", hudState.skin).put("os_tele", osTele)

    /** 换 hud 状态；皮肤变了存盘。 */
    private fun setHud(s: Hud.State) {
        val old = hudState
        hudState = s
        if (s.skin != old.skin) runCatching { uiPrefs.edit().putString("skin", s.skin).apply() }
    }

    // ------------------------------------------------------------------ 输入事件（全部回报）

    fun report(j: JSONObject) {
        if (!::link.isInitialized || closed) return
        if (j.optString("t") == "key") {
            keyCount++
            val line = "${fmt.format(Date())} " + when (j.optString("src")) {
                "broadcast" -> "广播 ${j.optString("action")}"
                "dispatchKeyEvent" -> "键 ${j.optString("name")} ${j.optString("action")}"
                else -> "${j.optString("src")} ${j.optString("action")} ${j.optString("x")},${j.optString("y")}"
            }
            synchronized(keyLines) {
                keyLines.addLast(line)
                while (keyLines.size > 5) keyLines.removeFirst()
            }
            main.post { ui?.refreshUi() }
        }
        bg.execute { link.send(j) }
    }
}
