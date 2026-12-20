package dev.agentglasses.phone

import android.Manifest
import android.app.Activity
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.BitmapFactory
import android.graphics.Color
import android.graphics.Typeface
import android.media.AudioAttributes
import android.media.AudioDeviceInfo
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioTrack
import android.os.Bundle
import android.os.Environment
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.text.SpannableStringBuilder
import android.text.Spanned
import android.text.style.BackgroundColorSpan
import android.text.style.StyleSpan
import android.view.View
import android.view.ViewGroup
import android.widget.ArrayAdapter
import android.widget.Button
import android.widget.EditText
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.Spinner
import android.widget.TextView
import android.widget.Toast
import com.rokid.cxr.session.CxrSessionManager
import com.rokid.cxr.session.GlassPermission
import com.rokid.cxr.session.RokidAppStatus
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.concurrent.Executors

/**
 * 测试面板：兼容性检查 → 授权 → 启动前台服务；下面是「手机自测」区（不接 Mac 也能测）。
 * 自测按钮直接调 GlassService 的公开方法（和 HTTP 共用同一份逻辑），在后台线程跑，结果贴回屏幕。
 */
class MainActivity : Activity() {

    private val handler = Handler(Looper.getMainLooper())
    private val bg = Executors.newSingleThreadExecutor { r -> Thread(r, "selftest").apply { isDaemon = true } }
    private lateinit var mgr: CxrSessionManager

    private lateinit var verdict1View: TextView
    private lateinit var verdict2View: TextView
    private lateinit var wakeSummaryView: TextView
    private lateinit var statusView: TextView
    private lateinit var eventsView: TextView
    private lateinit var textInput: EditText
    private lateinit var modeSpinner: Spinner
    private lateinit var textResult: TextView
    private lateinit var photoResult: TextView
    private lateinit var photoView: ImageView
    private lateinit var audioResult: TextView
    private lateinit var speakResult: TextView
    private lateinit var batteryResult: TextView

    private var autoText = ""
    private var lastTextMode: String? = null
    private var lastEventSeq = -1L
    @Volatile private var player: AudioTrack? = null

    private val modeLabels = listOf(
        "patch（数组按 id 更新，默认）",
        "patch1（单个对象）",
        "full（整页布局）",
        "reopen（重建会话，最稳最慢）",
    )

    private val refresher = object : Runnable {
        override fun run() {
            render()
            handler.postDelayed(this, 1000)
        }
    }

    private fun dp(v: Int): Int = (v * resources.displayMetrics.density).toInt()

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        mgr = CxrSessionManager.getInstance(applicationContext)

        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(12), dp(12), dp(12), dp(24))
        }
        val matchWrap = { LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT) }
        fun add(v: View) = root.addView(v, matchWrap())
        fun btn(label: String, onClick: () -> Unit) = Button(this).apply {
            text = label
            isAllCaps = false
            textSize = 17f
            setOnClickListener { onClick() }
        }
        fun header(t: String) = TextView(this).apply {
            text = t
            textSize = 19f
            setTypeface(typeface, Typeface.BOLD)
            setTextColor(Color.WHITE)
            setBackgroundColor(0xFF37474F.toInt())
            setPadding(dp(8), dp(6), dp(8), dp(6))
        }
        fun resultView() = TextView(this).apply {
            textSize = 15f
            setTextIsSelectable(true)
            setPadding(dp(4), dp(4), dp(4), dp(10))
        }
        fun spacer() = View(this).also { root.addView(it, LinearLayout.LayoutParams(1, dp(14))) }

        // ---------------- 顶部大字结论区
        verdict1View = TextView(this).apply { textSize = 22f; setTypeface(typeface, Typeface.BOLD) }
        verdict2View = TextView(this).apply { textSize = 22f; setTypeface(typeface, Typeface.BOLD) }
        add(verdict1View)
        add(verdict2View)
        wakeSummaryView = TextView(this).apply { textSize = 15f; setPadding(0, dp(4), 0, dp(4)) }
        add(wakeSummaryView)

        // ---------------- 原来的准备按钮
        spacer()
        add(header("准备：授权并连上眼镜"))
        add(btn("1. 检查 Hi Rokid 兼容性") { checkCompat() })
        add(btn("2. 授权并启动服务") { authorize() })
        // 真机：SDK 把「授权了哪些权限」只存在进程内存（AuthorizationHelper.b/c），只有 requestAuthorization 会填。
        // 光拿保存的 token 启动，CAMERA / MICROPHONE / DEVICE_MANAGE 本地检查全失败（拍照 false、queryGlassesInfo 回旧电量）。
        // requestAuthorization 是同步查 Hi Rokid 内容提供者、没有弹窗，所以这里先重新授权一次，失败再退回旧 token。
        add(btn("用上次的授权启动服务") { reauthThenStart() })
        add(btn("重连会话") {
            startService(Intent(this, GlassService::class.java).setAction(GlassService.ACTION_RECONNECT))
        })
        add(btn("停止服务") {
            startService(Intent(this, GlassService::class.java).setAction(GlassService.ACTION_STOP))
        })
        // 0.5.2 远程访问：口令泄露时换一个。换了之后 Mac 要插一次数据线才能拿到新口令，所以要确认
        add(btn("换远程口令") {
            android.app.AlertDialog.Builder(this)
                .setTitle("换远程口令？")
                .setMessage("旧口令立即失效。出门在外换的话，Mac 要等下次插数据线才能拿到新口令，这期间远程连不上。")
                .setPositiveButton("换") { _, _ -> RemoteAccess.rotate(this); render() }
                .setNegativeButton("不换", null)
                .show()
        })
        statusView = TextView(this).apply {
            typeface = Typeface.MONOSPACE
            textSize = 13f
            setTextIsSelectable(true)
        }
        add(statusView)

        // ---------------- 手机自测
        spacer()
        add(header("手机自测 ① 发文字到镜片"))
        autoText = defaultText()
        textInput = EditText(this).apply { setText(autoText); textSize = 18f }
        add(textInput)
        modeSpinner = Spinner(this).apply {
            adapter = object : ArrayAdapter<String>(this@MainActivity, android.R.layout.simple_spinner_item, modeLabels) {
                override fun getView(position: Int, convertView: View?, parent: ViewGroup): View =
                    super.getView(position, convertView, parent).also { (it as? TextView)?.textSize = 18f }

                override fun getDropDownView(position: Int, convertView: View?, parent: ViewGroup): View =
                    super.getDropDownView(position, convertView, parent).also {
                        (it as? TextView)?.apply { textSize = 18f; setPadding(dp(12), dp(12), dp(12), dp(12)) }
                    }
            }.also { it.setDropDownViewResource(android.R.layout.simple_spinner_dropdown_item) }
            setSelection(0)
        }
        add(modeSpinner)
        add(btn("发文字到镜片") { doSendText() })
        textResult = resultView()
        add(textResult)
        val judgeRow = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL }
        val half = { LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f) }
        judgeRow.addView(btn("看到了") { judgeText(true) }.apply { setTextColor(0xFF2E7D32.toInt()) }, half())
        judgeRow.addView(btn("没看到") { judgeText(false) }.apply { setTextColor(0xFFC62828.toInt()) }, half())
        add(judgeRow)

        spacer()
        add(header("手机自测 ② 拍照（1920x1080，q80）"))
        add(btn("拍照") { doPhoto() })
        photoResult = resultView()
        add(photoResult)
        photoView = ImageView(this).apply {
            adjustViewBounds = true
            scaleType = ImageView.ScaleType.FIT_CENTER
        }
        add(photoView)

        spacer()
        add(header("手机自测 ③ 录 5 秒音频并回放"))
        add(btn("录 5 秒音频并回放（录的时候对着眼镜说话）") { doAudio() })
        audioResult = resultView()
        add(audioResult)

        spacer()
        add(header("手机自测 ④ 朗读测试"))
        add(btn("朗读测试") { doSpeak() })
        speakResult = resultView()
        add(speakResult)

        spacer()
        add(header("手机自测 ⑤ 眼镜电量"))
        add(btn("查眼镜电量") { doBattery() })
        batteryResult = resultView()
        add(batteryResult)

        // ---------------- 事件区（最近 30 条，框内可上下滑）
        spacer()
        add(header("事件区（最近 30 条，最新在上，每秒刷新）"))
        add(TextView(this).apply {
            textSize = 14f
            text = "喊唤醒词 / 按镜腿 / 按戒指 / 打响指后看这里有没有新行。黄底 = onAiWake，橙底 = 会话 Paused（带原因）。"
        })
        eventsView = TextView(this).apply {
            typeface = Typeface.MONOSPACE
            textSize = 13f
            setTextIsSelectable(true)
            setPadding(dp(4), dp(4), dp(4), dp(4))
        }
        val evScroll = ScrollView(this).apply {
            setBackgroundColor(0xFFF5F5F5.toInt())
            addView(eventsView)
            // 嵌在外层 ScrollView 里：手指在框内时让框自己滚
            setOnTouchListener { v, _ -> v.parent.requestDisallowInterceptTouchEvent(true); false }
        }
        root.addView(evScroll, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, dp(440)))

        setContentView(ScrollView(this).apply { addView(root) })

        // 0.7.1：定位（漫游陪伴要知道在哪）和通知一起问，一个弹框序列；已给过的不再问
        val want = listOf(Manifest.permission.POST_NOTIFICATIONS, Manifest.permission.ACCESS_FINE_LOCATION, Manifest.permission.ACCESS_COARSE_LOCATION)
            .filter { checkSelfPermission(it) != PackageManager.PERMISSION_GRANTED }
        if (want.isNotEmpty()) requestPermissions(want.toTypedArray(), 1)
        if (AppState.token == null) {
            AppState.token = getSharedPreferences(GlassService.PREFS, MODE_PRIVATE).getString(GlassService.PREF_TOKEN, null)
            if (AppState.token != null && !AppState.authOk) AppState.auth = "有上次保存的 token（未重新授权）"
        }
        checkCompat()
    }

    override fun onResume() {
        super.onResume()
        handler.post(refresher)
        // 0.7.1：App 在前台时给前台服务补上 location 类型（安卓 14 只许前台时加；pm grant 之后打开一次 App 就生效）
        try { GlassService.instance?.refreshFgsLocation("resume") } catch (t: Throwable) { AppState.logErr("loc", "补 location 类型失败", t) }
    }

    override fun onRequestPermissionsResult(requestCode: Int, permissions: Array<out String>, grantResults: IntArray) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        val loc = permissions.indices.filter { permissions[it].contains("LOCATION") }
            .joinToString(" ") { "${permissions[it].substringAfterLast('.')}=${if (grantResults.getOrNull(it) == PackageManager.PERMISSION_GRANTED) "允许" else "拒绝"}" }
        if (loc.isNotEmpty()) AppState.log("loc", "定位授权：$loc")
        try { GlassService.instance?.refreshFgsLocation("perm") } catch (t: Throwable) { AppState.logErr("loc", "补 location 类型失败", t) }
    }

    override fun onPause() {
        super.onPause()
        handler.removeCallbacks(refresher)
    }

    override fun onDestroy() {
        releasePlayer()
        bg.shutdown()
        super.onDestroy()
    }

    // ================================================================ 原有：兼容性 / 授权 / 启动服务

    private fun checkCompat() {
        try {
            val st = mgr.checkRokidAppCompatibility(this)
            AppState.compat = when (st) {
                is RokidAppStatus.Compatible -> {
                    AppState.hiRokidVersion = st.version
                    "兼容 OK（Hi Rokid ${st.version}）"
                }
                is RokidAppStatus.VersionTooLow -> {
                    AppState.hiRokidVersion = st.installedVersion
                    "Hi Rokid 版本太低：已装 ${st.installedVersion}，最低 ${st.minimumVersion}，下载 ${st.downloadUrl}"
                }
                is RokidAppStatus.NotInstalled -> "没装 Hi Rokid（最低 ${st.minimumVersion}），下载 ${st.downloadUrl}"
            }
            AppState.log("app", "兼容性: ${AppState.compat}")
        } catch (t: Throwable) {
            AppState.compat = "检查异常: ${t.message}"
            AppState.logErr("app", "checkRokidAppCompatibility 异常", t)
        }
        render()
    }

    private fun authorize() {
        AppState.auth = "授权中…"
        var called = false
        try {
            mgr.requestAuthorization(
                this,
                listOf(GlassPermission.CAMERA, GlassPermission.MICROPHONE, GlassPermission.MEDIA, GlassPermission.DEVICE_MANAGE)
            ) { r ->
                called = true
                handleAuth(r.isSuccess, r.token, "${r.errorCode}", r.message)
            }
        } catch (t: Throwable) {
            called = true
            AppState.auth = "授权异常: ${t.message}"
            AppState.logErr("auth", "requestAuthorization 异常", t)
        }
        handler.postDelayed({
            if (!called && AppState.auth == "授权中…") {
                AppState.auth = "授权无回调：Hi Rokid 没返回结果（没装 / 没登录 / 眼镜没绑定这台手机）"
                AppState.log("auth", AppState.auth)
            }
        }, 3000)
        render()
    }

    @Suppress("SENSELESS_COMPARISON", "UNNECESSARY_SAFE_CALL")
    private fun handleAuth(ok: Boolean, token: String?, code: String, msg: String?) {
        if (ok && !token.isNullOrEmpty()) {
            AppState.authOk = true
            AppState.auth = "授权成功（token ${token.length} 位）"
            AppState.log("auth", AppState.auth)
            startGlassService(token)
        } else {
            AppState.authOk = false
            AppState.auth = "授权失败: code=$code msg=$msg"
            AppState.log("auth", AppState.auth)
        }
        render()
    }

    @Deprecated("Deprecated in Java")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        super.onActivityResult(requestCode, resultCode, data)
        // 1.1.2 的授权是同步查内容提供者、当场回调，正常走不到这里；万一 Hi Rokid 弹了界面再回来，按 SDK 的解析走一遍
        try {
            val r = mgr.parseAuthorizationResult(resultCode, data ?: Intent())
            AppState.log("auth", "onActivityResult req=$requestCode res=$resultCode -> ${r.isSuccess} ${r.errorCode} ${r.message}")
            if (r.isSuccess) handleAuth(true, r.token, "${r.errorCode}", r.message)
        } catch (t: Throwable) {
            AppState.logErr("auth", "parseAuthorizationResult 异常", t)
        }
    }

    private fun reauthThenStart() {
        AppState.auth = "重新授权中…"
        var called = false
        try {
            mgr.requestAuthorization(
                this,
                listOf(GlassPermission.CAMERA, GlassPermission.MICROPHONE, GlassPermission.MEDIA, GlassPermission.DEVICE_MANAGE)
            ) { r ->
                if (called) return@requestAuthorization
                called = true
                if (r.isSuccess && !r.token.isNullOrEmpty()) {
                    handleAuth(true, r.token, "${r.errorCode}", r.message)
                } else {
                    AppState.log("auth", "重新授权失败 code=${r.errorCode} msg=${r.message}，退回上次的 token（拍照 / 麦克风 / 电量会缺权限）")
                    startGlassService(null)
                }
            }
        } catch (t: Throwable) {
            called = true
            AppState.logErr("auth", "重新授权异常，退回上次的 token", t)
            startGlassService(null)
        }
        handler.postDelayed({
            if (!called) {
                called = true
                AppState.log("auth", "重新授权 3 秒没回调，退回上次的 token（拍照 / 麦克风 / 电量会缺权限）")
                startGlassService(null)
            }
        }, 3000)
        render()
    }

    private fun startGlassService(token: String?) {
        if (token == null && AppState.token == null) {
            AppState.auth = "没有保存的 token，先点『授权并启动服务』"
            render()
            return
        }
        try {
            val i = Intent(this, GlassService::class.java).setAction(GlassService.ACTION_START)
            if (token != null) i.putExtra(GlassService.EXTRA_TOKEN, token)
            startForegroundService(i)
            AppState.log("app", "已请求启动前台服务")
        } catch (t: Throwable) {
            AppState.logErr("app", "启动服务失败", t)
        }
    }

    // ================================================================ 手机自测

    private fun nowStr(pattern: String = "HH:mm:ss"): String = SimpleDateFormat(pattern, Locale.US).format(Date())

    private fun defaultText() = "测试 你好 ${nowStr()}"

    private fun svcOrWarn(tv: TextView): GlassService? {
        val s = GlassService.instance
        if (s == null) tv.text = "服务没在运行：先点上面「2. 授权并启动服务」（或「用上次的授权启动服务」），等「会话: Started」「连接结果: 成功」再测。"
        return s
    }

    private fun exJson(t: Throwable): JSONObject =
        JSONObject().put("ok", false).put("code", "EXCEPTION").put("message", "${t.javaClass.simpleName}: ${t.message}")

    /** 后台跑 block，出异常也贴回 tv。 */
    private fun runBg(tv: TextView, block: () -> Unit) {
        try {
            bg.execute {
                try {
                    block()
                } catch (t: Throwable) {
                    AppState.logErr("selftest", "自测异常", t)
                    runOnUiThread { tv.text = "出异常：${t.javaClass.simpleName}: ${t.message}" }
                }
            }
        } catch (t: Throwable) {
            tv.text = "后台线程不可用：${t.message}"
        }
    }

    // ---------------- ① 发文字

    private fun doSendText() {
        val svc = svcOrWarn(textResult) ?: return
        val text = textInput.text.toString().ifBlank { defaultText() }
        val mode = GlassService.TEXT_MODES[modeSpinner.selectedItemPosition.coerceIn(0, GlassService.TEXT_MODES.size - 1)]
        val wasAuto = textInput.text.toString() == autoText
        textResult.text = "发送中（写法 $mode）…" + if (mode == "reopen") "（要重建会话，最多等 10 秒）" else ""
        val t0 = SystemClock.elapsedRealtime()
        runBg(textResult) {
            val r = try { svc.sendText(text, null, null, mode, 1500, 10000) } catch (t: Throwable) { exJson(t) }
            val ms = SystemClock.elapsedRealtime() - t0
            AppState.log("selftest", "发文字[$mode] \"$text\" -> ok=${r.optBoolean("ok")} ${r.optString("code")} 用时 ${ms}ms")
            runOnUiThread {
                lastTextMode = mode
                textResult.text = formatTextResult(r, mode, text, ms)
                // 默认串用过一次就换新时间，下次发能和上次区分
                if (wasAuto) {
                    autoText = defaultText()
                    textInput.setText(autoText)
                }
            }
        }
    }

    private fun formatTextResult(r: JSONObject, mode: String, text: String, ms: Long): String {
        val sb = StringBuilder()
        sb.append("写法 ").append(mode).append("，用时 ").append(ms).append("ms，发的字：").append(text).append('\n')
        val ok = r.optBoolean("ok")
        if (mode == "reopen" && ok) {
            sb.append("SessionResult：重建会话 ok，第 ").append(r.optInt("generation")).append(" 个会话，状态 ").append(r.optString("state"))
                .append("\n连接结果：").append(r.optString("connect_result")).append('\n')
        } else {
            sb.append("SessionResult：ok=").append(ok).append("  code=").append(r.optString("code"))
            if (r.has("code_int")) sb.append("(").append(r.optInt("code_int")).append(")")
            r.optString("code_message").takeIf { it.isNotBlank() }?.let { sb.append(" ").append(it) }
            val msg = r.opt("message")
            if (msg != null && msg != JSONObject.NULL && msg.toString().isNotBlank()) sb.append("\n  message：").append(msg)
            sb.append("\n会话状态：").append(r.optString("session_state")).append('\n')
        }
        if (mode != "reopen") {
            val fb = r.optJSONArray("sdk_feedback")
            if (fb == null || fb.length() == 0) {
                sb.append("眼镜回执 sdk_feedback：无（1.5 秒内 SDK 日志里没出现 onCustomView… 行，不代表一定没显示，以镜片为准）\n")
            } else {
                sb.append("眼镜回执 sdk_feedback（Updated=认了，Error=格式不对）：\n")
                for (i in 0 until fb.length()) sb.append("  · ").append(shortLog(fb.optString(i))).append('\n')
            }
        }
        sb.append("\n→ 看镜片有没有出现「").append(text).append("」；没有就换下一种写法（patch → patch1 → full → reopen）。")
        sb.append("\n→ 看完点下面「看到了」或「没看到」。")
        return sb.toString()
    }

    /** logcat 行去掉前面的日期时间和级别，只留 tag 后面的内容。 */
    private fun shortLog(line: String): String {
        val i = line.indexOf("): ")
        return (if (i in 0..80) line.substring(i + 3) else line).take(220)
    }

    private val failedModes = LinkedHashSet<String>()

    private fun judgeText(seen: Boolean) {
        val mode = lastTextMode
        if (mode == null) {
            Toast.makeText(this, "先点「发文字到镜片」", Toast.LENGTH_SHORT).show()
            return
        }
        if (seen) {
            AppState.verdictText = "过（写法 $mode${if (mode == "reopen") "，每次刷新要重建会话" else ""}）"
            AppState.log("selftest", "必测① 文字上镜：看到了（$mode）")
        } else {
            failedModes.add(mode)
            AppState.log("selftest", "必测① 文字上镜：没看到（$mode）")
            if (!AppState.verdictText.startsWith("过")) {
                AppState.verdictText = if (failedModes.size >= GlassService.TEXT_MODES.size) "不过（4 种写法都没出）"
                else "不过（已试 ${failedModes.joinToString("、")}）"
            }
            val next = GlassService.TEXT_MODES.firstOrNull { it !in failedModes }
            if (next != null) {
                modeSpinner.setSelection(GlassService.TEXT_MODES.indexOf(next))
                textResult.append("\n\n已切到下一种写法：$next，再点「发文字到镜片」。")
            } else {
                textResult.append("\n\n4 种写法都试过了，都没出现 = 必测① 不过。")
            }
        }
        render()
    }

    // ---------------- ② 拍照

    private fun doPhoto() {
        val svc = svcOrWarn(photoResult) ?: return
        photoResult.text = "拍照中…（最多等 15 秒）"
        val t0 = SystemClock.elapsedRealtime()
        runBg(photoResult) {
            val out = try { svc.takePhotoSync(1920, 1080, 80, 15000) } catch (t: Throwable) { GlassService.PhotoOutcome(null, exJson(t)) }
            val ms = SystemClock.elapsedRealtime() - t0
            val b = out.bytes
            if (b != null) {
                val sec = String.format(Locale.US, "%.1f", ms / 1000.0)
                AppState.verdictPhoto = "过（$sec 秒）"
                val saved = try {
                    val dir = getExternalFilesDir(Environment.DIRECTORY_PICTURES) ?: filesDir
                    val f = File(dir, "glass_${nowStr("yyyyMMdd_HHmmss")}.jpg")
                    f.writeBytes(b)
                    f.absolutePath
                } catch (t: Throwable) {
                    "保存失败：${t.message}"
                }
                val opts = BitmapFactory.Options().apply { inJustDecodeBounds = true }
                val bmp = try {
                    BitmapFactory.decodeByteArray(b, 0, b.size, opts)
                    var sample = 1
                    while (opts.outWidth / sample > 1600) sample *= 2
                    BitmapFactory.decodeByteArray(b, 0, b.size, BitmapFactory.Options().apply { inSampleSize = sample })
                } catch (t: Throwable) {
                    null
                }
                AppState.log("selftest", "拍照收到 ${b.size} 字节，从点击到收到 ${ms}ms，存 $saved")
                runOnUiThread {
                    photoView.setImageBitmap(bmp)
                    photoResult.text = buildString {
                        append("收到照片：${b.size} 字节\n从点击到收到：${ms}ms（SDK 内 ${out.json.optLong("latency_ms")}ms）\n")
                        if (bmp != null) append("图片尺寸：${opts.outWidth}x${opts.outHeight}，显示在下面\n")
                        else append("图片解码失败（收到的字节可能不是 JPEG）\n")
                        append("保存路径：$saved\n")
                        append("→ 看下面的照片是不是眼前的画面。")
                    }
                }
            } else {
                val j = out.json
                val code = j.optString("code")
                if (!AppState.verdictPhoto.startsWith("过")) AppState.verdictPhoto = "不过（最近一次 $code）"
                AppState.log("selftest", "拍照失败 $code ${j.optString("message")} 用时 ${ms}ms")
                runOnUiThread {
                    photoResult.text = buildString {
                        append("拍照失败：错误码 $code")
                        if (j.has("code_int")) append("(${j.optInt("code_int")})")
                        if (j.has("raw_code")) append("  原始码 ${j.optInt("raw_code")}")
                        if (j.has("stage")) append("  阶段 ${j.optString("stage")}")
                        append("\n说明：${j.opt("message")}\n用时 ${ms}ms，会话状态 ${j.optString("session_state", AppState.sessionState)}\n")
                        if (code == "TIMEOUT") append("→ 超时：照片可能晚到，等几秒看事件区有没有 onImageReceived；或再点一次拍照。\n")
                        append("→ 相机被占用（AI 在用 / 正在录像）时会失败，关掉再试。")
                    }
                }
            }
        }
    }

    // ---------------- ③ 录 5 秒音频并回放

    private fun doAudio() {
        val svc = svcOrWarn(audioResult) ?: return
        audioResult.text = "开音频流…"
        runBg(audioResult) {
            val st = svc.audioStart()
            if (!st.optBoolean("ok")) {
                runOnUiThread { audioResult.text = "开音频流失败：${st.optString("code")} ${st.opt("message")}\n会话状态 ${st.optString("session_state")}" }
                return@runBg
            }
            val t0 = SystemClock.elapsedRealtime()
            for (left in 5 downTo 1) {
                val got = svc.audio.totalBytes
                runOnUiThread { audioResult.text = "录音中，还剩 $left 秒……对着眼镜说话。已收 $got 字节" }
                Thread.sleep(1000)
            }
            val sp = svc.audioStop()
            val windowMs = SystemClock.elapsedRealtime() - t0
            val stats = svc.audio.statsJson()
            val total = stats.optLong("total_bytes")
            val packets = stats.optLong("packets")
            val bps = stats.optLong("bytes_per_sec")
            val winBps = if (windowMs > 0) total * 1000 / windowMs else 0
            val pcm = svc.audioLastPcm(120.0, 16000, 1) // 开流时缓冲清过零，这里就是这 5 秒
            AppState.log("selftest", "录音 5 秒：$total 字节 / $packets 包，B/s=$bps（窗口算 $winBps）")
            val head = buildString {
                append("收到 $total 字节 / $packets 包\n")
                append("实际 B/s = $bps（首包到末包算）；按录音窗口 ${windowMs}ms 算 = $winBps\n")
                append("判读：${stats.optString("guess")}\n")
                if (!sp.optBoolean("ok")) append("停流返回：${sp.optString("code")} ${sp.opt("message")}\n")
            }
            if (pcm.isEmpty()) {
                runOnUiThread { audioResult.text = head + "\n没收到任何音频：看事件区有没有 onAudioError；会话状态 ${AppState.sessionState}" }
                return@runBg
            }
            val play = playPcm(pcm)
            runOnUiThread {
                audioResult.text = head + "\n回放：$play\n→ ≈32000 B/s 且回放听得清你的话 = 格式对（16kHz 单声道 16bit）。变快/变慢/全是噪音 = 格式不对，回家用 Mac 那条路换采样率再试。"
            }
        }
    }

    /** 在后台线程调用：把 PCM 按 16k 单声道 16bit 用 AudioTrack 从手机外放播。返回说明文字。 */
    private fun playPcm(pcm0: ByteArray): String {
        releasePlayer()
        val pcm = if (pcm0.size % 2 != 0) pcm0.copyOf(pcm0.size - 1) else pcm0
        val track = AudioTrack.Builder()
            .setAudioAttributes(
                AudioAttributes.Builder().setUsage(AudioAttributes.USAGE_MEDIA)
                    .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH).build()
            )
            .setAudioFormat(
                AudioFormat.Builder().setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                    .setSampleRate(16000).setChannelMask(AudioFormat.CHANNEL_OUT_MONO).build()
            )
            .setTransferMode(AudioTrack.MODE_STATIC)
            .setBufferSizeInBytes(pcm.size)
            .build()
        // 眼镜作为蓝牙音频连着时媒体声会跑到眼镜里，这里强制手机外放
        val am = getSystemService(Context.AUDIO_SERVICE) as AudioManager
        val spk = am.getDevices(AudioManager.GET_DEVICES_OUTPUTS).firstOrNull { it.type == AudioDeviceInfo.TYPE_BUILTIN_SPEAKER }
        val prefOk = spk != null && track.setPreferredDevice(spk)
        val written = track.write(pcm, 0, pcm.size)
        if (written < 0) {
            track.release()
            return "AudioTrack.write 失败 $written"
        }
        track.play()
        player = track
        val durMs = pcm.size * 1000L / 32000
        Thread.sleep(300)
        val routed = track.routedDevice?.let { "${Speaker.typeName(it.type)} ${it.productName}" } ?: "未知"
        handler.postDelayed({ if (player === track) releasePlayer() }, durMs + 1500)
        return "正在从手机播放 ${String.format(Locale.US, "%.1f", durMs / 1000.0)} 秒（按 16kHz 单声道 16bit）；" +
            "指定手机外放=${if (prefOk) "成功" else "没成功"}，实际输出设备：$routed"
    }

    private fun releasePlayer() {
        val p = player ?: return
        player = null
        try { p.stop() } catch (_: Throwable) {}
        try { p.release() } catch (_: Throwable) {}
    }

    // ---------------- ④ 朗读

    private fun doSpeak() {
        val svc = svcOrWarn(speakResult) ?: return
        val text = "这是眼镜测试，你听到的声音从哪里出来"
        speakResult.text = "朗读中…"
        runBg(speakResult) {
            val r = svc.speaker.speak(text, "media", null, null)
            val head = "朗读「$text」：${if (r.optBoolean("ok")) "已开始" else "失败"} ${r.optString("code")} ${if (r.optBoolean("ok")) "" else r.opt("message") ?: ""}\n" +
                "TTS：${r.optString("tts_init")} / 中文 ${r.optString("lang")} / 引擎 ${r.opt("engine")}\n"
            runOnUiThread { speakResult.text = head + outputSummary(r.optJSONObject("audio_output")) }
            // 正在说话时再看一次路由（说话中的路由才准）
            Thread.sleep(1200)
            val now = Speaker.audioOutputJson(this)
            runOnUiThread {
                speakResult.text = head + "（朗读进行中再查一次）\n" + outputSummary(now) +
                    "\n→ 听声音是从眼镜扬声器还是手机出来；媒体输出里有 BLUETOOTH_A2DP / BLE_* 且名字像眼镜，才说明系统把声音送去了眼镜。"
            }
        }
    }

    private fun outputSummary(o: JSONObject?): String {
        if (o == null) return "当前媒体输出设备：查不到\n"
        val sb = StringBuilder()
        val route = o.optJSONArray("media_route")
        sb.append("当前媒体输出设备：").append(devList(route).ifBlank { "（系统没给）" }).append('\n')
        sb.append("全部输出设备：").append(devList(o.optJSONArray("outputs"))).append('\n')
        o.optString("error").takeIf { it.isNotBlank() }?.let { sb.append("查询出错：").append(it).append('\n') }
        return sb.toString()
    }

    private fun devList(a: JSONArray?): String {
        if (a == null) return ""
        val parts = ArrayList<String>()
        for (i in 0 until a.length()) {
            val d = a.optJSONObject(i) ?: continue
            val name = d.optString("name")
            parts.add(d.optString("type") + if (name.isNotBlank()) "「$name」" else "")
        }
        return parts.distinct().joinToString("，")
    }

    // ---------------- ⑤ 电量

    private fun doBattery() {
        val svc = svcOrWarn(batteryResult) ?: return
        batteryResult.text = "查询中…"
        runBg(batteryResult) {
            val r = svc.glassesInfoJson()
            val at = nowStr()
            val text = buildString {
                if (r.has("battery_percent")) {
                    append("眼镜电量：${r.optInt("battery_percent")}%  ${if (r.optBoolean("charging")) "充电中" else "未充电"}\n")
                    append("查询时间：$at（来源 ${r.optString("source")}）\n")
                    append("屏幕 ${r.optInt("display_width")}x${r.optInt("display_height")}  亮屏=${r.optBoolean("screen_on")}  系统 ${r.optString("os_version")}\n")
                } else {
                    append("没拿到电量（查询时间 $at）。\n")
                }
                r.optJSONObject("query")?.let { q ->
                    if (!q.optBoolean("ok")) append("queryGlassesInfo 返回：${q.optString("code")} ${q.opt("message")}，会话 ${q.optString("session_state")}\n")
                }
            }
            AppState.log("selftest", "查电量：${r.opt("battery_percent") ?: "无"}")
            runOnUiThread { batteryResult.text = text }
        }
    }

    // ================================================================ 刷新

    private fun verdictColor(v: String): Int = when {
        v.startsWith("过") -> 0xFF2E7D32.toInt()
        v.startsWith("不过") -> 0xFFC62828.toInt()
        else -> 0xFF757575.toInt()
    }

    private fun render() {
        val v1 = AppState.verdictText
        val v2 = AppState.verdictPhoto
        verdict1View.text = "必测① 文字上镜：$v1"
        verdict1View.setTextColor(verdictColor(v1))
        verdict2View.text = "必测② 拍照回传：$v2"
        verdict2View.setTextColor(verdictColor(v2))
        renderWakeSummary()

        val sb = StringBuilder()
        sb.append("兼容性: ").append(AppState.compat).append('\n')
        sb.append("授权:   ").append(AppState.auth).append('\n')
        sb.append("服务:   ").append(if (AppState.serviceRunning) "运行中" else "未运行").append('\n')
        val svc = GlassService.instance
        sb.append("会话:   ").append(AppState.sessionState)
        if (svc != null) sb.append("  (#").append(svc.generation).append(')')
        sb.append('\n')
        if (svc != null) {
            sb.append("模式:   ").append(if (svc.mode == "app") "app（眼镜小程序 GlassEar）" else "view（CUSTOM_VIEW）")
            if (svc.mode == "app") {
                val e = svc.ear
                sb.append("  收 ").append(e.rxTotal.get())
                if (e.hbAt > 0) sb.append(" 心跳 ").append((System.currentTimeMillis() - e.hbAt) / 1000).append("秒前")
                if (e.chunks > 0) sb.append(" 录音块 ").append(e.chunks).append(" 丢 ").append(e.lost)
            }
            sb.append('\n')
        }
        sb.append("连接结果: ").append(AppState.connectResult).append('\n')
        AppState.lastPausedReason?.let { sb.append("最近暂停原因: ").append(it).append('\n') }
        AppState.lastCloseReason?.let { sb.append("最近关闭原因: ").append(it).append('\n') }
        if (svc != null) sb.append("自动重连: ").append(svc.autoReconnectLine()).append('\n')
        sb.append("HTTP:   ").append(AppState.httpInfo).append('\n')
        sb.append("        Mac: adb forward tcp:$HTTP_PORT tcp:$HTTP_PORT\n")
        val rs = RemoteAccess.Stats
        val ts = RemoteAccess.tailscaleIps()
        sb.append("远程:   ").append(if (rs.listening) "对外监听（Tailscale 网段 + 口令）" else "只数据线（对外监听没起来）").append('\n')
        sb.append("        Tailscale ").append(if (ts.isEmpty()) "没有 100.64/10 地址（Tailscale 没开？）" else ts.joinToString(" ") { "$it:$HTTP_PORT" }).append('\n')
        sb.append("        口令 ").append(RemoteAccess.token(this)).append('\n')
        sb.append("        远程请求 ").append(rs.okCount).append(" 次，拒绝 ").append(rs.rejectCount).append(" 次")
        rs.lastOkIp?.let { sb.append("，上次 ").append(it).append(' ').append((System.currentTimeMillis() - rs.lastOkAt) / 1000).append("秒前") }
        sb.append('\n')
        svc?.lastRelaunch?.let { r ->
            sb.append("眼镜重拉: ").append(if (r.optBoolean("ok")) "成功（${r.optString("how_used")}）" else "失败")
                .append(' ').append((System.currentTimeMillis() - r.optLong("at")) / 1000).append("秒前\n")
        }
        svc?.let { sv ->
            sb.append("预防重开: ").append(if (sv.keepOpenMin > 0) "每 ${sv.keepOpenMin} 分钟" else "关")
            sv.lastKeepOpen?.let { k ->
                sb.append("，上次 ").append((System.currentTimeMillis() - k.optLong("at")) / 60_000).append(" 分钟前 ")
                    .append(if (k.has("skipped")) "跳过（${k.optString("skipped")}）" else if (k.optBoolean("ok")) "ok" else "失败")
            }
            sb.append('\n')
        }
        if (svc != null) {
            val a = svc.audio
            sb.append("音频:   ").append(if (svc.audioStreaming) "录音中" else "未录").append("  包=").append(a.packets)
                .append(" 字节=").append(a.totalBytes).append('\n')
            sb.append("照片:   ").append(svc.lastPhoto?.size ?: 0).append(" 字节  上次耗时 ").append(svc.lastPhotoLatencyMs).append("ms\n")
            svc.glassesInfo?.let { sb.append("眼镜:   电量 ").append(it.batteryPercent).append("% 充电=").append(it.isCharging).append('\n') }
            sb.append("TTS:    ").append(svc.speaker.initStatus).append(" / ").append(svc.speaker.langResult).append('\n')
        }
        statusView.text = sb.toString()
        renderEvents()
    }

    private val reasonRe = Regex("reason=(\\S+)")

    /** 顶部一行：onAiWake / 会话 Paused 计数和最近一次，15 秒内有新的就高亮。 */
    private fun renderWakeSummary() {
        val all = AppState.events.since(0)
        val wakes = all.filter { it.type == "glasses" && it.msg.contains("onAiWake") }
        val pauses = all.filter { it.type == "lifecycle" && it.msg.contains("onSessionPaused") }
        val sb = StringBuilder()
        sb.append("唤醒 onAiWake：").append(wakes.size).append(" 次")
        wakes.lastOrNull()?.let { sb.append("（最近 ").append(RingLog.timeStr(it.ts).take(8)).append("）") }
        sb.append("\n会话暂停 Paused：").append(pauses.size).append(" 次")
        pauses.lastOrNull()?.let {
            sb.append("（最近 ").append(RingLog.timeStr(it.ts).take(8))
            reasonRe.find(it.msg)?.let { m -> sb.append(" 原因 ").append(m.groupValues[1]) }
            sb.append("）")
        }
        wakeSummaryView.text = sb.toString()
        val newest = maxOf(wakes.lastOrNull()?.ts ?: 0L, pauses.lastOrNull()?.ts ?: 0L)
        wakeSummaryView.setBackgroundColor(if (System.currentTimeMillis() - newest < 15000) 0xFFFFEB3B.toInt() else Color.TRANSPARENT)
    }

    private fun highlightOf(msg: String): Int? = when {
        msg.contains("onAiWake") -> 0xFFFFEB3B.toInt()          // 黄
        msg.contains("onSessionPaused") -> 0xFFFFB74D.toInt()   // 橙
        msg.contains("onAiInterruptChanged") -> 0xFFFFF59D.toInt()
        msg.contains("onSessionResumed") -> 0xFFC8E6C9.toInt()  // 浅绿
        msg.contains("onSessionClosed") || msg.contains("onSessionTerminating") -> 0xFFFFCDD2.toInt()
        else -> null
    }

    private fun renderEvents() {
        val seq = AppState.events.lastSeq()
        if (seq == lastEventSeq) return
        lastEventSeq = seq
        val sb = SpannableStringBuilder()
        for (e in AppState.events.last(30).asReversed()) {
            val start = sb.length
            sb.append(RingLog.timeStr(e.ts)).append(" [").append(e.type).append("] ").append(e.msg.take(200))
            val end = sb.length
            sb.append('\n')
            highlightOf(e.msg)?.let { c ->
                sb.setSpan(BackgroundColorSpan(c), start, end, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
                sb.setSpan(StyleSpan(Typeface.BOLD), start, end, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
            }
        }
        eventsView.text = sb
    }
}
