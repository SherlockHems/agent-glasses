package dev.agentglasses.ear

import android.app.Activity
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.graphics.Color
import android.os.BatteryManager
import android.os.PowerManager
import android.text.TextUtils
import android.view.View
import android.graphics.Typeface
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.util.Log
import android.util.TypedValue
import android.view.Gravity
import android.view.InputDevice
import android.view.KeyEvent
import android.view.MotionEvent
import android.view.WindowManager
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.TextView
import com.rokid.cxr.CXRServiceBridge
import com.rokid.cxr.Caps
import dev.agentglasses.proto.Hud
import dev.agentglasses.proto.HudLayout
import dev.agentglasses.proto.OsLayout
import dev.agentglasses.proto.Roll
import org.json.JSONArray
import org.json.JSONObject
import java.text.SimpleDateFormat
import java.util.ArrayDeque
import java.util.Date
import java.util.Locale
import java.util.concurrent.Executors

/**
 * 眼镜端小程序（GlassEar）：全屏黑底（光波导上黑色 = 透明），绿字。
 *  - 显示（0.2.0 两区）：{"cmd":"text","fast":..,"slow":..} 上区大字绿（快反，最多 2 行，自动缩字）、下区小字暗绿（慢思考补充 / 更正，1 行）；
 *    只给一个字段就只改那一区；老的 {"text":..} 照旧（写上区、清下区，最多 6 行）
 *  - 出声（0.2.0）：say = 眼镜本机 TTS；play_begin / play_chunk / play_end = 手机分块下发音频，拼好用 AudioTrack / MediaPlayer 播
 *  - 按键 / 触摸：dispatchKeyEvent / dispatchTouchEvent / onTouchEvent / onGenericMotionEvent + Rokid 镜腿广播，全部实时回报手机
 *  - 麦克风：启动时探测各收音源，手机发 audio_start(source) 就录音回传
 *  - 心跳：每 5 秒一次（在所有上行候选名上各发一份，手机看哪个名字到得了）
 *  - 转头（0.3.0）：Head 读 IMU，判定明显转头后放进心跳 dev.head，并立刻补发一次心跳（两次补发至少隔 hbTurnGapMs）
 *  - 系统提示音（0.3.0）：Sys 监视所有播放器、按配置静音系统提示音所在的流（不碰 music），sysinfo 只读诊断
 *  - 0.3.1：上面这些「引擎」都搬进了 Core，由前台服务 EarService 托着（灭屏后台不再被系统当缓存进程清掉）；
 *    这个 Activity 只剩界面：显示两区文字、HUD、把按键 / 触摸交给 Core 回报手机
 *  - 0.4.0 跟读滚动提词（KTV 式）：{"cmd":"text","roll":{seq,lines,cur,done,max_lines,size_sp,dim_color,color}}
 *    上区从 cur 行起显示 max_lines 行，cur 行已说的前 done 个字变暗
 *  - 0.5.0 自绘界面：roll（含 note / note_tag / deep）和 hud（{"cmd":"hud"}）由全屏透明的 HudView（Canvas）画，
 *    两种皮肤 plain / term（终端皮肤，版式见 HudLayout）；老写法 text / fast / slow 照旧由下面的 TextView 画（行为不变）。
 *    term 皮肤时老界面的 LinearLayout 收进文字列（x 40..440, y 106..288），调试小字收起
 */
class MainActivity : Activity(), Core.Ui {

    companion object {
        const val PERM_REQ = 7
        /** term 皮肤下老写法 TextView 区域的下沿（deep 行最低下沿 288，以下是 see / 雷达）。 */
        const val TERM_LEGACY_BOTTOM = 288f
        /** os 皮肤：老界面收进文字列 (60,106)-(464,334)（§7.12；不压顶行 / 第二行 / 底行 / orb 槽）。 */
        const val OS_LEGACY_BOTTOM = 334f
        /** Rokid 镜腿 / 触控板广播（来自官方 CXRLSample 的 KeyReceiver）。 */
        val SPRITE_ACTIONS = listOf(
            "com.android.action.ACTION_SPRITE_BUTTON_CLICK",
            "com.android.action.ACTION_SPRITE_BUTTON_DOWN",
            "com.android.action.ACTION_SPRITE_BUTTON_UP",
            "com.android.action.ACTION_SPRITE_BUTTON_DOUBLE_CLICK",
            "com.android.action.ACTION_SPRITE_BUTTON_LONG_PRESS",
            "com.android.action.ACTION_AI_START",
            "com.android.action.ACTION_TWO_FINGER_SINGLE_TAP",
            "com.android.action.ACTION_TWO_FINGER_DOUBLE_TAP",
            "com.android.action.ACTION_TWO_FINGER_SWIPE_FORWARD",
            "com.android.action.ACTION_TWO_FINGER_SWIPE_BACK",
            "com.android.action.ACTION_SETTINGS_KEY",
        )
    }

    private val main = Handler(Looper.getMainLooper())
    private lateinit var core: Core

    private lateinit var frame: FrameLayout    // 0.5.0：最外层，下面老界面 root，上面盖 HudView
    private lateinit var root: LinearLayout
    private lateinit var hudView: HudView
    private lateinit var novaView: dev.agentglasses.nova.NovaView
    private lateinit var pageView: PageView
    private lateinit var tvStatus: TextView
    private lateinit var tvText: TextView      // 上区：快反
    private lateinit var tvSlow: TextView      // 下区：慢思考
    private lateinit var divider: View
    private lateinit var tvAudio: TextView
    private lateinit var tvKeys: TextView

    // 显示配置存在 Core 里（界面重建 / 服务重启都保留），这里只是代理
    private var hud: Boolean get() = core.hud; set(v) { core.hud = v }
    private val fastCols get() = core.fastCols
    private val fastMinCols get() = core.fastMinCols
    private val slowCols get() = core.slowCols
    private val slowMinCols get() = core.slowMinCols
    private var fastColor: Int get() = core.fastColor; set(v) { core.fastColor = v }
    private val slowColor get() = core.slowColor
    private val moveThrottleMs get() = core.moveThrottleMs
    private val consumeKeys get() = core.consumeKeys

    /** 上区当前是老 text 写法（固定字号 / 多行）还是 fast 写法（自动缩字，2 行）。 */
    private var fastCompat = true
    private var compatSizeSp: Float? = 30f
    private var contentW = 0

    // ---- 0.4.0 跟读滚动（roll）状态；0.5.0 起由 HudView 画 ----
    /** 正在 roll 写法（上区 TextView 清空，HudView 画三层文字）。fast / text 来了退出。 */
    private var rollMode = false
    private var rollSeq = -1L
    private var rollAt = 0L
    private var rollFrame: Roll.Frame? = null
    private var rollLastKind = ""
    private var rollDropped = 0L
    /** 屏幕是否亮着（灭屏停 HudView 动画）。 */
    private var screenOn = true
    private var started = false
    private val screenRx = object : BroadcastReceiver() {
        override fun onReceive(c: Context?, i: Intent?) {
            screenOn = i?.action != Intent.ACTION_SCREEN_OFF
            syncActive()
        }
    }

    private var lastMoveSent = HashMap<String, Long>()
    private val backTimes = ArrayDeque<Long>()

    // ------------------------------------------------------------------ 生命周期

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON or WindowManager.LayoutParams.FLAG_FULLSCREEN)
        core = Core.get(this, "activity")
        buildUi()
        runCatching {
            registerReceiver(screenRx, IntentFilter().apply { addAction(Intent.ACTION_SCREEN_ON); addAction(Intent.ACTION_SCREEN_OFF) })
        }
        screenOn = runCatching { (getSystemService(Context.POWER_SERVICE) as PowerManager).isInteractive }.getOrDefault(true)
        core.attachUi(this)
        // 界面在前台时起前台服务（麦克风类型），之后灭屏 / 转后台录音和心跳由服务托着
        EarService.start(this, "activity_onCreate")
        core.sendHello("onCreate")
        if (!core.ear.hasPerm()) {
            note("请求麦克风权限…")
            requestRecordPerm()
        }
        refresh()
    }

    override fun onNewIntent(intent: Intent?) {
        super.onNewIntent(intent)
        if (!ensureCore("onNewIntent")) core.sendHello("onNewIntent")
    }

    /**
     * 0.3.2 兜底：界面被调回前台（onNewIntent / onResume）时发现自己手里的引擎已经关了（或已不是进程里那个），
     * 就重建引擎（接管进程里原来的 Link，不 new 第二个桥）、重启前台服务、补发 hello，心跳跟着引擎起来。
     * 正在真正退出（exit 后 5 秒内，进程马上结束）时不重建。返回 true = 重建了。
     */
    private fun ensureCore(why: String): Boolean {
        val cur = Core.peek()
        if (!core.isClosed && cur === core) return false
        val ex = Core.exitAt
        if (ex > 0 && SystemClock.elapsedRealtime() - ex < 5000) return false
        val old = core
        old.detachUi(this)
        core = Core.get(this, "activity_revive")
        core.attachUi(this)
        if (::frame.isInitialized) core.rec.hudSrc = java.lang.ref.WeakReference(frame)
        core.resumed = old.resumed
        EarService.start(this, "activity_revive_$why")
        core.lifeNow("activity_revive why=$why 旧引擎 gen=${old.gen} closed=${old.isClosed} → 新引擎 gen=${core.gen}", null)
        core.sendHello("revive_$why")
        if (!core.ear.hasPerm()) requestRecordPerm()
        applyHudState(null)
        applyHud()
        applyZoneStyle()
        refresh()
        return true
    }

    override fun onResume() {
        super.onResume()
        ensureCore("onResume")
        core.resumed = true
        core.report(JSONObject().put("t", "life").put("ev", "onResume"))
        runCatching { if (core.head.ensureAlive()) note("转头检测：回前台重新注册 ${core.head.mode}") }
    }

    override fun onPause() {
        core.resumed = false
        core.report(JSONObject().put("t", "life").put("ev", "onPause"))
        super.onPause()
    }

    override fun onStart() {
        super.onStart()
        started = true
        syncActive()
    }

    override fun onStop() {
        started = false
        syncActive()
        core.report(JSONObject().put("t", "life").put("ev", "onStop"))
        super.onStop()
    }

    /** HudView 动画只在「界面可见 + 屏亮」时跑（灭屏 / 摘下 / 转后台都停）。 */
    private fun syncActive() {
        if (::hudView.isInitialized) hudView.setActive(started && screenOn)
        if (::novaView.isInitialized) novaView.setActive(started && screenOn)
    }

    override fun onDestroy() {
        // 0.3.1：界面没了不等于退出——引擎和前台服务继续跑（真正退出走 Core.exit：连按 3 次返回 / 手机 exit）
        core.lifeNow("activity_onDestroy finishing=$isFinishing", null)
        core.detachUi(this)
        if (::frame.isInitialized && core.rec.hudSrc?.get() === frame) core.rec.hudSrc = null
        main.removeCallbacksAndMessages(null)
        runCatching { unregisterReceiver(screenRx) }
        if (::hudView.isInitialized) hudView.setActive(false)
        if (::novaView.isInitialized) novaView.setActive(false)
        core.onUiDestroyed()     // 0.3.2：正在真正退出就结束进程
        super.onDestroy()
    }

    override fun onRequestPermissionsResult(requestCode: Int, permissions: Array<out String>, grantResults: IntArray) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        val granted = grantResults.isNotEmpty() && grantResults[0] == android.content.pm.PackageManager.PERMISSION_GRANTED
        if (requestCode == PERM_REQ + 1) { note("相机权限：${if (granted) "已授予" else "被拒绝"}"); return }
        core.onPermResult(granted, grantResults)
    }

    // ------------------------------------------------------------------ Core.Ui

    override fun refreshUi() { if (Looper.myLooper() == Looper.getMainLooper()) refresh() else main.post { refresh() } }
    override fun applyHudUi() = applyHud()
    override fun applyZoneStyleUi() {
        applyHudColors()
        applyZoneStyle()
    }
    override fun hudUi(m: Hud.Merge?) = applyHudState(m)
    override fun pageUi(j: org.json.JSONObject, bin: ByteArray?) = pageView.onCmd(j, bin)
    override fun requestRecordPerm() {
        try { requestPermissions(arrayOf(android.Manifest.permission.RECORD_AUDIO), PERM_REQ) } catch (t: Throwable) {
            note("requestPermissions 异常 ${t.message}")
        }
    }
    override fun requestCameraPerm() {
        try { requestPermissions(arrayOf(android.Manifest.permission.CAMERA), PERM_REQ + 1) } catch (t: Throwable) {
            note("请求相机权限异常 ${t.message}")
        }
    }
    // 0.3.2：连任务一起移除（退出后进程会被结束，任务栈里不留空任务）
    override fun finishUi() { main.postDelayed({ runCatching { finishAndRemoveTask() }.onFailure { finish() } }, 50) }
    override fun setKeepScreen(keep: Boolean): Boolean = runCatching {
        if (keep) window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        else window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        note(if (keep) "屏幕常亮：开" else "屏幕常亮：关（测试用，系统超时会灭屏）")
        true
    }.getOrDefault(false)

    // ------------------------------------------------------------------ 界面

    private fun tv(sp: Float, color: Int): TextView = TextView(this).apply {
        setTextColor(color)
        setTextSize(TypedValue.COMPLEX_UNIT_SP, sp)
        typeface = Typeface.DEFAULT_BOLD
    }

    private fun buildUi() {
        root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(16, 8, 16, 8)
        }
        tvStatus = tv(11f, 0xFF008800.toInt()).apply { maxLines = 2; ellipsize = TextUtils.TruncateAt.END }
        tvText = tv(30f, fastColor).apply {
            gravity = Gravity.CENTER
            text = "GlassEar ${BuildConfig.VERSION_NAME}\n等手机指令…"
            ellipsize = TextUtils.TruncateAt.END
            maxLines = 6
            includeFontPadding = false
        }
        divider = View(this).apply { setBackgroundColor(0xFF003800.toInt()) }
        tvSlow = tv(18f, slowColor).apply {
            gravity = Gravity.CENTER
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
            includeFontPadding = false
            setPadding(0, 4, 0, 4)
        }
        tvAudio = tv(11f, 0xFF00A000.toInt()).apply { maxLines = 1; ellipsize = TextUtils.TruncateAt.END }
        tvKeys = tv(11f, 0xFF008800.toInt()).apply { maxLines = 3 }
        root.addView(tvStatus, LinearLayout.LayoutParams(-1, -2))
        root.addView(tvText, LinearLayout.LayoutParams(-1, 0, 1f))
        root.addView(divider, LinearLayout.LayoutParams(-1, 2))
        root.addView(tvSlow, LinearLayout.LayoutParams(-1, -2))
        root.addView(tvAudio, LinearLayout.LayoutParams(-1, -2))
        root.addView(tvKeys, LinearLayout.LayoutParams(-1, -2))
        // 0.5.0：最外层 FrameLayout（黑底 = 透明），老界面在下，自绘 HudView 全屏盖在上面（透明背景）
        hudView = HudView(this)
        novaView = dev.agentglasses.nova.NovaView(this)
        pageView = PageView(this)
        frame = FrameLayout(this).apply {
            setBackgroundColor(Color.BLACK)
            isFocusable = true
            isFocusableInTouchMode = true
            addView(root, FrameLayout.LayoutParams(-1, -1))
            addView(hudView, FrameLayout.LayoutParams(-1, -1))
            addView(novaView, FrameLayout.LayoutParams(-1, -1))   // nova 皮肤：有页时盖住 HUD
            addView(pageView, FrameLayout.LayoutParams(-1, -1))
        }
        setContentView(frame)
        frame.requestFocus()
        // 0.5.5 录像：镜片画面 = 整个内容视图（老界面 + HudView），录像按 hud_fps 画它（只用公开的 View.draw）
        core.rec.hudSrc = java.lang.ref.WeakReference(frame)
        // 屏宽拿到后再定字号（眼镜屏 640x480，但 density 不知道，按像素算每行能放几个字）
        root.addOnLayoutChangeListener { v, l, _, r, _, _, _, _, _ ->
            val w = (r - l) - v.paddingLeft - v.paddingRight
            if (w > 0 && w != contentW) { contentW = w; v.post { applyZoneStyle() } }
        }
        // plain 皮肤的 roll 版面起点：调试小字开着时挪到它下面（不和调试字叠）
        tvStatus.addOnLayoutChangeListener { _, _, _, _, _, _, _, _, _ -> syncPlainTop() }
        applyHudColors()
        applyHudState(null)
        applyHud()
    }

    private fun syncPlainTop() {
        if (!::hudView.isInitialized) return
        hudView.plainTop = if (tvStatus.visibility == View.VISIBLE && tvStatus.height > 0) maxOf(HudLayout.P_TOP, tvStatus.bottom + 4f)
            else HudLayout.P_TOP
    }

    /** HudView 的缺省颜色跟 Core 的 cfg 走（fast_color / roll_dim_color / roll_note_color）。 */
    private fun applyHudColors() {
        if (!::hudView.isInitialized) return
        hudView.defColor = fastColor
        hudView.defDim = core.rollDimColor
        hudView.defNote = core.rollNoteColor
        hudView.invalidate()
    }

    /**
     * 0.5.0 hud：把 Core 里合并好的状态交给 HudView；皮肤变了就重排老界面（term 时老界面收进文字列、调试小字收起）。
     * m = 这次合并结果（null = 整份重套，界面重建 / 引擎重建时）。
     */
    private fun applyHudState(m: Hud.Merge?) {
        if (!::hudView.isInitialized) return
        val st = core.hudState
        val oldSkin = hudView.skin
        hudView.setHud(st, m)
        novaView.setHud(st)
        // 字幕要露出来：老写法文字还占着上区时，按「老写法与 roll 互斥」清掉老写法、进 roll（空帧）
        if (st.caption.isNotEmpty() && !rollMode) { enterRoll(); hudView.setRoll(null) }
        if (m == null || oldSkin != hudView.skin || m.reset) applySkinLayout()
    }

    /**
     * 皮肤对老界面的影响：term → LinearLayout 收进文字列 (40,106)-(440,288)、调试小字收起；
     * os → 收进 (60,106)-(464,334)、调试小字收起；plain → 原样。
     */
    private fun applySkinLayout() {
        if (hudView.skin == Hud.SKIN_TERM) {
            // 下沿收到 288（= deep 行最低下沿）：老写法的下区 slow 不压 see（y 322..342）和雷达（y 292..346）
            root.setPadding(HudLayout.X0.toInt(), HudLayout.A0.toInt(), (HudLayout.W - HudLayout.X1).toInt(), (HudLayout.H - TERM_LEGACY_BOTTOM).toInt())
        } else if (hudView.skin == Hud.SKIN_OS) {
            root.setPadding(OsLayout.X0.toInt(), OsLayout.LEGACY_TOP.toInt(), (HudLayout.W - OsLayout.X1).toInt(), (HudLayout.H - OS_LEGACY_BOTTOM).toInt())
        } else root.setPadding(16, 8, 16, 8)
        applyHud()
        if (rollMode) syncRollSlow()
    }

    /** 按 contentW 设两区字号：fast 写法用自动缩字（上限 = 一行 fastCols 字，下限 = 一行 fastMinCols 字）。 */
    private fun applyZoneStyle() {
        val w = contentW
        if (w <= 0) return
        tvSlow.setTextColor(slowColor)
        if (rollMode) {
            // roll 写法由 HudView 画；这里只管下区（roll 期间来的 slow）
            applySlowAutoSize(w)
            hudView.invalidate()
            return
        }
        tvText.setTextColor(fastColor)
        if (fastCompat) {
            tvText.setAutoSizeTextTypeWithDefaults(TextView.AUTO_SIZE_TEXT_TYPE_NONE)
            tvText.maxLines = 6
            tvText.setTextSize(TypedValue.COMPLEX_UNIT_SP, compatSizeSp ?: 30f)
        } else {
            tvText.maxLines = 2
            val maxPx = maxOf(8, w / fastCols.coerceIn(4, 40))
            val minPx = maxOf(6, minOf(maxPx - 1, w / fastMinCols.coerceIn(fastCols, 60)))
            runCatching { tvText.setAutoSizeTextTypeUniformWithConfiguration(minPx, maxPx, 1, TypedValue.COMPLEX_UNIT_PX) }
        }
        applySlowAutoSize(w)
    }

    private fun applySlowAutoSize(w: Int) {
        val sMax = maxOf(8, w / slowCols.coerceIn(8, 60))
        val sMin = maxOf(6, minOf(sMax - 1, w / slowMinCols.coerceIn(slowCols, 80)))
        // 下区是 wrap_content 高度，自动缩字要固定高度：给它一行最大字号的高度
        tvSlow.layoutParams = (tvSlow.layoutParams as LinearLayout.LayoutParams).apply { height = (sMax * 1.35).toInt() + 8 }
        runCatching { tvSlow.setAutoSizeTextTypeUniformWithConfiguration(sMin, sMax, 1, TypedValue.COMPLEX_UNIT_PX) }
    }

    private fun applyHud() {
        // 0.5.0：term 皮肤（展示用）一律收起调试小字；plain 照 cfg hud。0.5.1：os 同 term（角标区 y 10..28 会和调试字打架）
        val show = hud && !(::hudView.isInitialized && hudView.skin != Hud.SKIN_PLAIN)
        if (::hudView.isInitialized) hudView.osTele = core.osTele
        val v = if (show) View.VISIBLE else View.GONE
        tvStatus.visibility = v
        tvAudio.visibility = v
        tvKeys.visibility = v
        if (::hudView.isInitialized) tvStatus.post { syncPlainTop() }
    }

    override fun dispJson(): JSONObject {
        val dm = resources.displayMetrics
        return JSONObject().put("w", dm.widthPixels).put("h", dm.heightPixels).put("density", dm.density.toDouble())
            .put("dpi", dm.densityDpi).put("scaled_density", dm.scaledDensity.toDouble()).put("content_w", if (rollMode) hudView.rollContentW else contentW)
            .put("fast_px", if (rollMode) hudView.lastLinesPx else Math.round(tvText.textSize)).put("slow_px", Math.round(tvSlow.textSize))
            .put("roll_mode", rollMode).put("roll_seq", rollSeq).put("skin", hudView.skin).put("hud_frames", hudView.frames)
    }

    private fun note(s: String) = core.note(s)

    private fun refresh() {
        if (!::tvStatus.isInitialized) return
        val ls = core.link
        val ear = core.ear
        val sb = StringBuilder()
        sb.append("GlassEar ").append(BuildConfig.VERSION_NAME).append(" | 链路 ").append(ls.connState)
            .append(" | 收 ").append(ls.rxCount.get())
        if (ls.lastRxName.isNotEmpty()) sb.append("(").append(ls.lastRxName).append(")")
        sb.append(" | 发 ").append(ls.sentOk.get()).append("/失败 ").append(ls.sentFail.get())
        sb.append(" | 心跳 #").append(core.hbCount)
        sb.append(" | 麦权限 ").append(if (ear.hasPerm()) "有" else "无")
        sb.append(" | 服务 ").append(if (core.fgsState == "ok") "前台" else core.fgsState.take(12))
        if (ls.initError != null) sb.append("\nbridge 失败：").append(ls.initError)
        if (core.lastNote.isNotEmpty()) sb.append("\n").append(core.lastNote)
        tvStatus.text = sb.toString()
        val st = ear.statsJson()
        val g = ear.gainJson()
        val gTxt = if (g.optBoolean("agc")) "AGC→${g.optDouble("agc_target").toInt()}dB" else "×${g.optDouble("gain")}"
        tvAudio.text = if (st.optBoolean("running")) {
            "录音 ${st.optString("source")} ${st.optInt("rate") / 1000}k ${st.optString("codec")} 已发 ${st.optLong("sent")} 块 " +
                "${st.optLong("sent_bps") / 1000}KB/s 丢 ${st.optLong("dropped_local")} 原 ${st.optDouble("db_in")}→${st.optDouble("db")}dB " +
                "增益 $gTxt(${st.optDouble("gain_now")}) 削波 ${st.optDouble("clip_pct")}%"
        } else "录音：未开  增益 $gTxt"
        tvKeys.text = synchronized(core.keyLines) { core.keyLines.joinToString("\n") }
    }

    /**
     * 两区显示：有 fast / slow 字段 → 只改给了的那区（空串 = 清空该区）；只有 text（老写法）→ 写上区（固定字号、最多 6 行）并清下区。
     * size / color 只作用于老写法的上区。
     */
    override fun showText(j: JSONObject): JSONObject {
        if (j.has("roll")) return showRoll(j.opt("roll"))
        val hasFast = j.has("fast")
        val hasSlow = j.has("slow")
        if (rollMode) {
            if (!hasFast && hasSlow) {
                // roll 期间只来 slow：上区 roll 原样不动（和 0.3.2 只改下区一致），下区按内容显示 / 收起
                val s = j.optString("slow", "")
                tvSlow.text = s
                syncRollSlow()
                return rollAck().put("zone", "slow(roll)").put("slow_len", tvSlow.text.length)
            }
            exitRoll()   // fast / text：退回 0.3.2 的两区写法
        }
        if (hasFast || hasSlow) {
            if (hasFast) {
                if (fastCompat) { fastCompat = false; applyZoneStyle() }
                tvText.text = j.optString("fast", "")
            }
            if (hasSlow) tvSlow.text = j.optString("slow", "")
        } else {
            fastCompat = true
            compatSizeSp = if (j.has("size")) runCatching { j.optString("size").removeSuffix("sp").trim().toFloat() }.getOrNull() ?: 30f else 30f
            if (j.has("color")) runCatching { fastColor = Color.parseColor(j.optString("color")); applyHudColors() }
            applyZoneStyle()
            tvText.text = j.optString("text", "")
            tvSlow.text = ""
        }
        return JSONObject().put("len", tvText.text.length).put("fast_len", tvText.text.length).put("slow_len", tvSlow.text.length)
            .put("zone", if (hasFast || hasSlow) "fast/slow" else "text").put("fast_px", Math.round(tvText.textSize))
            .put("slow_px", Math.round(tvSlow.textSize)).put("content_w", contentW)
    }

    // ------------------------------------------------------------------ 0.4.0 跟读滚动（roll），0.5.0 起由 HudView 画

    private fun setSlowVisible(v: Boolean) {
        val vis = if (v) View.VISIBLE else View.GONE
        if (tvSlow.visibility != vis) tvSlow.visibility = vis
        if (divider.visibility != vis) divider.visibility = vis
    }

    /**
     * roll 期间来的老 slow：plain 照 0.4.0 由下区 TextView 显示；term 皮肤下区会压到 see / 雷达，改由 HudView 画进 deep 行
     * （roll 没给 deep 时；slow 进 deep 区）。
     */
    private fun syncRollSlow() {
        val s = tvSlow.text?.toString() ?: ""
        if (hudView.skin != Hud.SKIN_PLAIN) {
            // term / os：下区 TextView 收起，slow 由 HudView 画进 deep 行
            setSlowVisible(false)
            hudView.termSlow = s
        } else {
            hudView.termSlow = ""
            setSlowVisible(s.isNotEmpty())
        }
    }

    private fun enterRoll() {
        rollMode = true
        // 上区 TextView 清空（HudView 画）；下区（慢思考那行）收起、清空；roll 期间大脑再发 slow 会重新露出来
        tvText.text = ""
        tvSlow.text = ""
        syncRollSlow()
        hudView.legacy = false
    }

    private fun exitRoll() {
        rollMode = false
        rollFrame = null
        rollSeq = -1
        hudView.setRoll(null)
        hudView.termSlow = ""
        hudView.legacy = true
        setSlowVisible(true)
        applyZoneStyle()
    }

    private fun rollAck(): JSONObject {
        val shown = hudView.lastLinesShown
        val px = hudView.lastLinesPx
        val cw = hudView.rollContentW
        return JSONObject().put("zone", "roll").put("roll_seq", rollSeq)
            .put("fast_px", px).put("slow_px", Math.round(tvSlow.textSize)).put("content_w", cw)
            .put("len", rollFrame?.lines?.sumOf { it.length } ?: 0).put("fast_len", 0).put("slow_len", tvSlow.text.length)
            .put("roll_px", px).put("roll_cols_fit", if (px > 0) cw / px else 0)
            .put("note_px", hudView.lastNotePx).put("note_lines", hudView.lastNoteLines)
            .put("roll_lines_shown", shown).put("roll_edit", rollLastKind).put("roll_dropped_total", rollDropped)
            .put("skin", hudView.skin)
    }

    private fun showRoll(o: Any?): JSONObject {
        val f = Roll.parse(o)
        val now = SystemClock.elapsedRealtime()
        if (!Roll.accept(f.seq, rollSeq, now - rollAt)) {
            rollDropped++
            return rollAck().put("roll_dropped", true).put("roll_seq_got", f.seq)
        }
        if (f.seq >= 0) rollSeq = f.seq
        rollAt = now
        if (!rollMode) enterRoll()
        if (f.isClear) {
            rollFrame = null
            rollLastKind = "CLEAR"
            tvSlow.text = ""
            syncRollSlow()
            hudView.setRoll(null)
            return rollAck().put("roll_dropped", false)
        }
        // 和上一帧比是什么改法（只用于回执诊断；Canvas 一帧整画，不会先清空再画）
        val old = rollFrame
        rollLastKind = if (old == null) "REPLACE" else Roll.plan(Roll.window(old).lines, Roll.window(f).lines).kind.name
        rollFrame = f
        hudView.setRoll(f)
        // 指标（字号等）在下一次 onDraw 才算：这里先按版式公式给回执用的数
        hudView.prime(f)
        return rollAck().put("roll_dropped", false).put("roll_cur", f.cur).put("roll_done", f.done)
    }

    // ------------------------------------------------------------------ 输入事件（全部交给 Core 回报）

    private fun report(j: JSONObject) = core.report(j)

    private fun motionJson(src: String, e: MotionEvent): JSONObject? {
        val act = MotionEvent.actionToString(e.actionMasked)
        if (e.actionMasked == MotionEvent.ACTION_MOVE || e.actionMasked == MotionEvent.ACTION_HOVER_MOVE) {
            val now = SystemClock.uptimeMillis()
            val last = lastMoveSent[src] ?: 0L
            if (now - last < moveThrottleMs) return null
            lastMoveSent[src] = now
        }
        val j = JSONObject().put("t", "key").put("src", src).put("action", act)
            .put("x", Math.round(e.x * 10) / 10.0).put("y", Math.round(e.y * 10) / 10.0)
            .put("ptrs", e.pointerCount).put("source", e.source).put("source_hex", Integer.toHexString(e.source))
            .put("dev", e.device?.name ?: "").put("down_time", e.downTime).put("event_time", e.eventTime)
            .put("button_state", e.buttonState)
        if (e.isFromSource(InputDevice.SOURCE_CLASS_POINTER) || e.actionMasked == MotionEvent.ACTION_SCROLL) {
            j.put("vscroll", e.getAxisValue(MotionEvent.AXIS_VSCROLL)).put("hscroll", e.getAxisValue(MotionEvent.AXIS_HSCROLL))
        }
        return j
    }

    override fun dispatchKeyEvent(event: KeyEvent): Boolean {
        val j = JSONObject().put("t", "key").put("src", "dispatchKeyEvent")
            .put("code", event.keyCode).put("name", KeyEvent.keyCodeToString(event.keyCode))
            .put("action", when (event.action) { KeyEvent.ACTION_DOWN -> "DOWN"; KeyEvent.ACTION_UP -> "UP"; else -> "MULTIPLE" })
            .put("repeat", event.repeatCount).put("scan", event.scanCode).put("flags", event.flags)
            .put("long_press", event.isLongPress).put("source", event.source).put("dev", event.device?.name ?: "")
            .put("down_time", event.downTime).put("event_time", event.eventTime)
        report(j)
        if (event.keyCode == KeyEvent.KEYCODE_BACK) {
            // BACK（触控板双击）默认吃掉，免得一碰就退出；1.5 秒内连按 3 次才真退出
            if (event.action == KeyEvent.ACTION_UP) {
                val now = SystemClock.uptimeMillis()
                backTimes.addLast(now)
                while (backTimes.isNotEmpty() && now - backTimes.first > 1500) backTimes.removeFirst()
                if (backTimes.size >= 3) {
                    note("连按 3 次返回，退出")
                    main.postDelayed({ core.exit("连按 3 次返回") }, 200)
                } else note("返回键已拦截（1.5 秒内连按 3 次退出）")
            }
            return true
        }
        if (consumeKeys) return true
        return super.dispatchKeyEvent(event)
    }

    override fun dispatchTouchEvent(ev: MotionEvent): Boolean {
        motionJson("dispatchTouchEvent", ev)?.let { report(it) }
        return super.dispatchTouchEvent(ev)
    }

    override fun onTouchEvent(event: MotionEvent): Boolean {
        motionJson("onTouchEvent", event)?.let { report(it) }
        return true
    }

    override fun onGenericMotionEvent(event: MotionEvent): Boolean {
        motionJson("onGenericMotionEvent", event)?.let { report(it) }
        return true
    }

    override fun dispatchGenericMotionEvent(ev: MotionEvent): Boolean {
        motionJson("dispatchGenericMotionEvent", ev)?.let { report(it) }
        return super.dispatchGenericMotionEvent(ev)
    }
}
