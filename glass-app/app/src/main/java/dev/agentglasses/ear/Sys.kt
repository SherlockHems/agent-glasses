package dev.agentglasses.ear

import android.app.NotificationManager
import android.content.Context
import android.content.Intent
import android.content.pm.ApplicationInfo
import android.content.pm.PackageManager
import android.media.AudioManager
import android.media.AudioPlaybackConfiguration
import android.media.AudioRecordingConfiguration
import android.net.Uri
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.util.Log
import org.json.JSONArray
import org.json.JSONObject

/**
 * 系统侧只读诊断 + 「系统提示音静音」（0.3.0）。
 *
 * 背景：手机经 CXR-L 让眼镜拍照 / 镜腿被系统当成拍照键时，眼镜系统自己会念「拍照模式开启」「拍照异常」，容易被误以为是大脑在说话。
 * 眼镜通常没接 adb（只有手机在 adb 上），dumpsys / settings 命令跑不了，所以在 GlassEar 里用应用能调的 API 做同样的事：
 *  - sysinfo：Settings.System / Secure / Global 全表（按关键字筛）、各音频流音量 / 静音、铃声模式、勿扰、相关包与它们收哪些镜腿广播、getprop
 *  - 播放监视：AudioManager.registerAudioPlaybackCallback —— 每出现一个新的播放器（不管哪个进程的）就记下它的 usage / 内容类型 /
 *    音量流 / 输出设备，并发 audio_evt 给手机（手机 /events 里能看到）。拍照时念的那句走哪条流，看这里
 *  - 静音：prompt_mute=true 时对 prompt_streams 里的音频流做 ADJUST_MUTE（GlassEar 退出时 ADJUST_UNMUTE 还原）。
 *    眼镜上 system / ring / notification 和 music 是同一组别名，所以默认静的是 music 组，同时把我们自己的 media 播放（/ear/play、say）
 *    改走 alarm 用途（独立一组，照样从眼镜扬声器出）。prompt_streams 里没有 music 时：静音某条流导致 music 跟着静（别名），立刻撤销
 */
class Sys(
    private val ctx: Context,
    private val link: Link,
    /** GlassEar 自己正在用的音频会话号（区分「我们的播放」和「系统的播放」）。 */
    private val ownSessions: () -> Set<Int>,
    /** 要静 music 那一组时，把我们自己的 media 播放改走 alarm（null = 不改）。 */
    private val setMediaAs: (String?) -> Unit,
) {
    companion object {
        val STREAMS: LinkedHashMap<String, Int> = linkedMapOf(
            "voice_call" to AudioManager.STREAM_VOICE_CALL, "system" to AudioManager.STREAM_SYSTEM, "ring" to AudioManager.STREAM_RING,
            "music" to AudioManager.STREAM_MUSIC, "alarm" to AudioManager.STREAM_ALARM, "notification" to AudioManager.STREAM_NOTIFICATION,
            "bt_sco" to 6, "system_enforced" to 7, "dtmf" to AudioManager.STREAM_DTMF, "tts" to 9,
            "accessibility" to AudioManager.STREAM_ACCESSIBILITY, "assistant" to 11,
        )
        fun streamName(s: Int): String = STREAMS.entries.firstOrNull { it.value == s }?.key ?: "s$s"
        const val PREFS = "glassear"
        /**
         * 默认要静音的流。真机实测：system / ring / notification / voice_call 和 music 是同一组别名（静任何一个 music 跟着静），
         * alarm / accessibility / dtmf 各自独立。所以静系统提示音只能静 music 这一组，同时把我们的 /ear/play、say 改走 alarm。
         */
        val DEFAULT_MUTE_STREAMS = listOf("music")
        /** 默认关：提示音具体走哪条流还没抓到（只有用户真按键触发系统原生拍照时才会念），静掉整组会连带 Rokid 助手语音等。 */
        const val DEFAULT_MUTE_ON = false
        val DEFAULT_GREP = Regex("(?i)sound|voice|tts|tip|prompt|camera|photo|pic|shutter|speak|notif|rokid|volume|vol_|audio|mute|tone|beep|sprite|ai_|wake|key|button")
    }

    private val am = ctx.getSystemService(Context.AUDIO_SERVICE) as AudioManager
    private val main = Handler(Looper.getMainLooper())
    private val prefs = ctx.getSharedPreferences(PREFS, Context.MODE_PRIVATE)

    // ------------------------------------------------------------------ 播放 / 录音监视

    private val evts = ArrayDeque<JSONObject>()
    private val known = HashMap<String, String>()      // piid → 上次状态
    @Volatile private var watching = false
    private var pbCb: AudioManager.AudioPlaybackCallback? = null
    private var recCb: AudioManager.AudioRecordingCallback? = null

    private fun piidOf(c: AudioPlaybackConfiguration): String =
        Regex("piid:(-?\\d+)").find(c.toString())?.groupValues?.get(1) ?: c.hashCode().toString()

    private fun field(s: String, k: String): String? = Regex("$k:([^ ]+)").find(s)?.groupValues?.get(1)

    fun pbJson(c: AudioPlaybackConfiguration): JSONObject {
        val a = c.audioAttributes
        val s = c.toString()
        val o = JSONObject().put("piid", piidOf(c)).put("usage", a.usage).put("usage_name", usageName(a.usage))
            .put("content", a.contentType).put("flags", a.flags).put("stream", streamName(a.volumeControlStream))
            .put("state", field(s, "state") ?: "?").put("type", field(s, "type") ?: "?")
        val sid = field(s, "sessionId")?.toIntOrNull()
        if (sid != null) o.put("session", sid).put("ours", sid in ownSessions())
        if (Build.VERSION.SDK_INT >= 34) runCatching { c.audioDeviceInfo?.let { o.put("device", "${it.type}/${it.productName}") } }
        o.put("raw", s.take(400))
        return o
    }

    private fun usageName(u: Int): String = when (u) {
        1 -> "MEDIA"; 2 -> "VOICE_COMMUNICATION"; 3 -> "VOICE_COMMUNICATION_SIGNALLING"; 4 -> "ALARM"; 5 -> "NOTIFICATION"
        6 -> "NOTIFICATION_RINGTONE"; 10 -> "NOTIFICATION_EVENT"; 11 -> "ASSISTANCE_ACCESSIBILITY"; 12 -> "ASSISTANCE_NAVIGATION_GUIDANCE"
        13 -> "ASSISTANCE_SONIFICATION"; 14 -> "GAME"; 16 -> "ASSISTANT"; 0 -> "UNKNOWN"; else -> "u$u"
    }

    private fun record(j: JSONObject) {
        j.put("at", System.currentTimeMillis()).put("up_ms", SystemClock.elapsedRealtime())
        synchronized(evts) { evts.addLast(j); while (evts.size > 60) evts.removeFirst() }
        Thread({ link.send(JSONObject(j.toString()).put("t", "audio_evt")) }, "audio-evt").start()
    }

    fun startWatch() {
        if (watching) return
        watching = true
        val pc = object : AudioManager.AudioPlaybackCallback() {
            override fun onPlaybackConfigChanged(configs: MutableList<AudioPlaybackConfiguration>?) {
                val now = HashMap<String, AudioPlaybackConfiguration>()
                configs?.forEach { now[piidOf(it)] = it }
                for ((id, c) in now) {
                    val st = field(c.toString(), "state") ?: "?"
                    val old = known[id]
                    if (old != st) {
                        known[id] = st
                        record(pbJson(c).put("ev", if (old == null) "new" else "state").put("prev", old ?: JSONObject.NULL))
                    }
                }
                val gone = known.keys.filter { it !in now.keys }
                for (id in gone) { known.remove(id); record(JSONObject().put("ev", "gone").put("piid", id)) }
            }
        }
        val rc = object : AudioManager.AudioRecordingCallback() {
            override fun onRecordingConfigChanged(configs: MutableList<AudioRecordingConfiguration>?) {
                val arr = JSONArray()
                configs?.forEach { arr.put(JSONObject().put("source", it.clientAudioSource).put("session", it.clientAudioSessionId)
                    .put("silenced", if (Build.VERSION.SDK_INT >= 29) it.isClientSilenced else JSONObject.NULL)) }
                record(JSONObject().put("ev", "rec").put("recs", arr))
            }
        }
        runCatching { am.registerAudioPlaybackCallback(pc, main) }.onFailure { Log.w(TAG, "registerAudioPlaybackCallback", it) }
        runCatching { am.registerAudioRecordingCallback(rc, main) }.onFailure { Log.w(TAG, "registerAudioRecordingCallback", it) }
        pbCb = pc; recCb = rc
        // 先把已有的记一遍（不发 audio_evt，只记 known）
        runCatching { am.activePlaybackConfigurations.forEach { known[piidOf(it)] = field(it.toString(), "state") ?: "?" } }
    }

    fun stopWatch() {
        pbCb?.let { runCatching { am.unregisterAudioPlaybackCallback(it) } }
        recCb?.let { runCatching { am.unregisterAudioRecordingCallback(it) } }
        pbCb = null; recCb = null; watching = false
    }

    fun evtsJson(): JSONArray = synchronized(evts) { JSONArray().apply { evts.forEach { put(it) } } }

    fun activeJson(): JSONArray = runCatching {
        JSONArray().apply { am.activePlaybackConfigurations.forEach { put(pbJson(it)) } }
    }.getOrElse { JSONArray().put("err ${it.javaClass.simpleName}") }

    // ------------------------------------------------------------------ 系统提示音静音

    @Volatile var muteOn = prefs.getBoolean("prompt_mute", DEFAULT_MUTE_ON)
        private set
    @Volatile var muteStreams: List<String> = prefs.getString("prompt_streams", null)?.split(',')?.map { it.trim() }?.filter { it.isNotEmpty() }
        ?: DEFAULT_MUTE_STREAMS
        private set
    private var alarmOrig = -1
    /** 静音前各流的音量档位（取消静音后安卓不一定还原到原档位：实测 music 组 8/15 → 13/15，所以自己记、自己还原）。 */
    private val volBefore = HashMap<String, Int>()
    /** 我们静音过的流（退出时只还原这些）。 */
    private val mutedByUs = LinkedHashSet<String>()
    @Volatile private var muteReport: JSONObject = JSONObject()

    /** 通话 / 响铃中（AudioManager 模式不是 NORMAL）：静音整组会把通话声也静掉，这段时间暂停静音，模式回到 NORMAL 再恢复。 */
    @Volatile private var inCall = false
    private var modeListener: AudioManager.OnModeChangedListener? = null

    fun startCallGuard() {
        if (Build.VERSION.SDK_INT < 31 || modeListener != null) return
        val l = AudioManager.OnModeChangedListener { mode ->
            val call = mode != AudioManager.MODE_NORMAL
            if (call != inCall) {
                inCall = call
                val r = applyMute(if (call) "call_start(mode=$mode)" else "call_end")
                record(JSONObject().put("ev", "mode").put("mode", mode).put("mute", r))
            }
        }
        runCatching { am.addOnModeChangedListener(ctx.mainExecutor, l); modeListener = l }
        inCall = runCatching { am.mode != AudioManager.MODE_NORMAL }.getOrDefault(false)
    }

    fun stopCallGuard() {
        modeListener?.let { runCatching { am.removeOnModeChangedListener(it) } }
        modeListener = null
    }

    /** 按当前 muteOn / muteStreams 生效。返回每条流的结果。 */
    @Synchronized
    fun applyMute(why: String): JSONObject {
        val on = muteOn && !inCall
        val out = JSONObject().put("why", why).put("on", muteOn).put("in_call", inCall).put("streams", JSONArray(muteStreams))
        val res = JSONObject()
        // 要静 music 组：先把我们自己的播放改走 alarm（alarm 是独立的一组，实测）
        val musicGroup = on && "music" in muteStreams
        setMediaAs(if (musicGroup) "alarm" else null)
        // alarm 默认 4/7 比 music 8/15 小约 7 dB（自检 +1.8 dB vs +9.5 dB）；改走 alarm 时抬到 6/7（自检 +8.0 dB），关掉时还原
        // 注意：这台眼镜上 alarm 和 music 共用音量档位（设 alarm 6/7，music 跟着变 13/15；静音却是分开的），所以先记 music 原档位
        if (musicGroup && alarmOrig < 0) {
            if ("music" !in mutedByUs) volBefore["music"] = runCatching { am.getStreamVolume(AudioManager.STREAM_MUSIC) }.getOrDefault(-1)
            alarmOrig = runCatching { am.getStreamVolume(AudioManager.STREAM_ALARM) }.getOrDefault(-1)
            val mx = runCatching { am.getStreamMaxVolume(AudioManager.STREAM_ALARM) }.getOrDefault(7)
            if (alarmOrig in 0 until mx - 1) runCatching { am.setStreamVolume(AudioManager.STREAM_ALARM, mx - 1, 0) }
        } else if (!musicGroup && alarmOrig >= 0) {
            runCatching { am.setStreamVolume(AudioManager.STREAM_ALARM, alarmOrig, 0) }
            alarmOrig = -1
        }
        out.put("media_as", if (musicGroup) "alarm" else JSONObject.NULL)
        val want = if (on) muteStreams.filter { STREAMS.containsKey(it) }.toSet() else emptySet()
        // 先还原不再需要静音的
        for (n in mutedByUs.toList()) if (n !in want) { res.put(n, unmuteOne(n)); mutedByUs.remove(n) }
        val musicBefore = runCatching { am.isStreamMute(AudioManager.STREAM_MUSIC) }.getOrDefault(false)
        for (n in want) {
            val s = STREAMS[n]!!
            val r = JSONObject()
            try {
                if (n !in mutedByUs) {
                    if (!volBefore.containsKey(n)) volBefore[n] = am.getStreamVolume(s)
                    if (!volBefore.containsKey("music")) volBefore["music"] = am.getStreamVolume(AudioManager.STREAM_MUSIC)
                }
                am.adjustStreamVolume(s, AudioManager.ADJUST_MUTE, 0)
                val musicAfter = runCatching { am.isStreamMute(AudioManager.STREAM_MUSIC) }.getOrDefault(false)
                if (musicAfter && !musicBefore && !musicGroup) {
                    // 这条流是 music 的别名：撤销，免得 /ear/play 没声
                    am.adjustStreamVolume(s, AudioManager.ADJUST_UNMUTE, 0)
                    runCatching { am.adjustStreamVolume(AudioManager.STREAM_MUSIC, AudioManager.ADJUST_UNMUTE, 0) }
                    r.put("ok", false).put("err", "这条流和 music 是别名，静音会连带 /ear/play，已撤销")
                } else {
                    mutedByUs.add(n)
                    r.put("ok", true)
                }
            } catch (t: Throwable) {
                r.put("ok", false).put("err", "${t.javaClass.simpleName}: ${t.message}")
            }
            r.put("muted", runCatching { am.isStreamMute(s) }.getOrDefault(false))
                .put("vol", runCatching { am.getStreamVolume(s) }.getOrDefault(-1))
            res.put(n, r)
        }
        out.put("result", res).put("music_muted", runCatching { am.isStreamMute(AudioManager.STREAM_MUSIC) }.getOrDefault(false))
            .put("muted_by_us", JSONArray(mutedByUs.toList()))
        muteReport = out
        Log.i(TAG, "applyMute: $out")
        return out
    }

    private fun unmuteOne(n: String): JSONObject {
        val s = STREAMS[n] ?: return JSONObject().put("ok", false).put("err", "未知流")
        return try {
            am.adjustStreamVolume(s, AudioManager.ADJUST_UNMUTE, 0)
            val o = JSONObject().put("ok", true).put("unmuted", true)
            // 还原静音前的档位（本流 + music）
            for (k in listOf(n, "music")) {
                val v = volBefore.remove(k)?.takeIf { it >= 0 } ?: continue
                val st = STREAMS[k] ?: continue
                runCatching { if (am.getStreamVolume(st) != v) am.setStreamVolume(st, v, 0) }
                o.put("vol_$k", runCatching { am.getStreamVolume(st) }.getOrDefault(-1)).put("vol_${k}_want", v)
            }
            o.put("muted", am.isStreamMute(s))
        } catch (t: Throwable) { JSONObject().put("ok", false).put("err", "${t.javaClass.simpleName}: ${t.message}") }
    }

    /** GlassEar 退出时：还原我们静音过的流。 */
    @Synchronized
    fun restoreMute(): JSONObject {
        val res = JSONObject()
        // 先还原 alarm（会连带改 music 档位），再取消静音并把 music 设回原档位
        if (alarmOrig >= 0) { runCatching { am.setStreamVolume(AudioManager.STREAM_ALARM, alarmOrig, 0) }; alarmOrig = -1 }
        for (n in mutedByUs.toList()) res.put(n, unmuteOne(n))
        mutedByUs.clear()
        return res
    }

    /** cfg：prompt_mute(bool) / prompt_streams(数组或逗号串)。改了就存盘并立即生效。 */
    fun applyCfg(j: JSONObject): JSONObject? {
        var changed = false
        if (j.optBoolean("prompt_reset", false)) {
            // 回到代码默认值（清掉存盘）
            prefs.edit().remove("prompt_mute").remove("prompt_streams").apply()
            muteOn = DEFAULT_MUTE_ON
            muteStreams = DEFAULT_MUTE_STREAMS
            return applyMute("reset")
        }
        if (j.has("prompt_mute")) { muteOn = j.optBoolean("prompt_mute", DEFAULT_MUTE_ON); changed = true }
        if (j.has("prompt_streams")) {
            val v = j.opt("prompt_streams")
            val list = when (v) {
                is JSONArray -> (0 until v.length()).map { v.optString(it).trim().lowercase() }
                else -> v.toString().split(',').map { it.trim().lowercase() }
            }.filter { it.isNotEmpty() }
            muteStreams = list
            changed = true
        }
        if (!changed) return null
        prefs.edit().putBoolean("prompt_mute", muteOn).putString("prompt_streams", muteStreams.joinToString(",")).apply()
        return applyMute("cfg")
    }

    fun muteJson(): JSONObject = JSONObject().put("on", muteOn).put("streams", JSONArray(muteStreams))
        .put("muted_by_us", synchronized(this) { JSONArray(mutedByUs.toList()) }).put("last", muteReport)

    /**
     * 流别名探测（诊断用，做完立刻还原）：逐条静音 → 看哪些流跟着变静音 → 取消静音。
     * 安卓按设备类型把 system / ring / notification 等「别名」到别的流上，别名到 music 的流没法单独静音。
     */
    @Synchronized
    fun aliasProbe(): JSONObject {
        val out = JSONObject()
        val cands = listOf("system", "ring", "notification", "alarm", "accessibility", "dtmf", "voice_call")
        val ringer0 = runCatching { am.ringerMode }.getOrDefault(-1)
        fun mutedSet(): List<String> = STREAMS.entries.filter { runCatching { am.isStreamMute(it.value) }.getOrDefault(false) }.map { it.key }
        val base = mutedSet()
        out.put("base_muted", JSONArray(base)).put("ringer_before", ringer0)
        for (n in cands) {
            val st = STREAMS[n]!!
            val r = JSONObject()
            if (n in base) { r.put("skip", "本来就是静音"); out.put(n, r); continue }
            try {
                am.adjustStreamVolume(st, AudioManager.ADJUST_MUTE, 0)
                r.put("with", JSONArray(mutedSet().filter { it !in base }))
            } catch (t: Throwable) { r.put("err", "${t.javaClass.simpleName}: ${t.message}") }
            runCatching { am.adjustStreamVolume(st, AudioManager.ADJUST_UNMUTE, 0) }.onFailure { r.put("unmute_err", it.message) }
            out.put(n, r)
        }
        val ringer1 = runCatching { am.ringerMode }.getOrDefault(-1)
        if (ringer1 != ringer0 && ringer0 >= 0) runCatching { am.ringerMode = ringer0 }.onFailure { out.put("ringer_restore_err", it.message) }
        out.put("ringer_after", runCatching { am.ringerMode }.getOrDefault(-1)).put("after_muted", JSONArray(mutedSet()))
        out.put("volumes", volumesJson())
        return out
    }

    /** 诊断：从 GlassEar 发一条广播（看系统是不是靠这条广播触发原生拍照 / 念提示）。 */
    fun sendBcast(action: String, ordered: Boolean): JSONObject = try {
        val i = Intent(action)
        if (ordered) ctx.sendOrderedBroadcast(i, null) else ctx.sendBroadcast(i)
        JSONObject().put("ok", true).put("action", action).put("ordered", ordered)
    } catch (t: Throwable) {
        JSONObject().put("ok", false).put("action", action).put("err", "${t.javaClass.simpleName}: ${t.message}")
    }

    // ------------------------------------------------------------------ sysinfo（只读）

    fun volumesJson(): JSONObject {
        val o = JSONObject()
        for ((n, s) in STREAMS) {
            o.put(n, runCatching {
                JSONObject().put("vol", am.getStreamVolume(s)).put("max", am.getStreamMaxVolume(s))
                    .put("min", if (Build.VERSION.SDK_INT >= 28) am.getStreamMinVolume(s) else JSONObject.NULL)
                    .put("muted", am.isStreamMute(s))
            }.getOrElse { JSONObject().put("err", "${it.javaClass.simpleName}") })
        }
        o.put("ringer_mode", runCatching { am.ringerMode }.getOrDefault(-1))
        o.put("mode", runCatching { am.mode }.getOrDefault(-1))
        o.put("dnd_filter", runCatching { (ctx.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager).currentInterruptionFilter }.getOrDefault(-1))
        o.put("sound_effects_enabled", runCatching { android.provider.Settings.System.getInt(ctx.contentResolver, "sound_effects_enabled") }.getOrDefault(-1))
        return o
    }

    private fun settingsTable(uri: String, grep: Regex?): JSONObject {
        val o = JSONObject()
        var n = 0
        try {
            ctx.contentResolver.query(Uri.parse(uri), arrayOf("name", "value"), null, null, null)?.use { c ->
                while (c.moveToNext()) {
                    n++
                    val k = c.getString(0) ?: continue
                    val v = c.getString(1)
                    if (grep == null || grep.containsMatchIn(k) || (v != null && v.length < 200 && grep.containsMatchIn(v))) o.put(k, v ?: JSONObject.NULL)
                }
            } ?: o.put("_err", "query 返回 null")
        } catch (t: Throwable) { o.put("_err", "${t.javaClass.simpleName}: ${t.message}") }
        o.put("_rows", n)
        return o
    }

    private fun getprop(grep: Regex?): JSONObject {
        val o = JSONObject()
        try {
            val p = Runtime.getRuntime().exec(arrayOf("getprop"))
            val txt = p.inputStream.bufferedReader().readText()
            p.waitFor()
            var n = 0
            for (line in txt.lines()) {
                val m = Regex("^\\[(.+?)]: \\[(.*)]$").find(line) ?: continue
                n++
                val k = m.groupValues[1]
                if (grep == null || grep.containsMatchIn(k)) o.put(k, m.groupValues[2])
            }
            o.put("_rows", n)
        } catch (t: Throwable) { o.put("_err", "${t.javaClass.simpleName}: ${t.message}") }
        return o
    }

    private fun packages(grep: Regex): JSONArray {
        val arr = JSONArray()
        val pm = ctx.packageManager
        try {
            @Suppress("DEPRECATION")
            val list = pm.getInstalledPackages(0)
            for (p in list) {
                val label = runCatching { p.applicationInfo?.loadLabel(pm)?.toString() }.getOrNull() ?: ""
                if (!grep.containsMatchIn(p.packageName) && !grep.containsMatchIn(label)) continue
                val sys = ((p.applicationInfo?.flags ?: 0) and ApplicationInfo.FLAG_SYSTEM) != 0
                arr.put(JSONObject().put("pkg", p.packageName).put("label", label).put("ver", p.versionName ?: "").put("sys", sys))
            }
        } catch (t: Throwable) { arr.put("err ${t.javaClass.simpleName}: ${t.message}") }
        return arr
    }

    /** 谁在收镜腿广播（manifest 注册的），以及优先级 —— 判断 abort_bcast 能不能拦住系统拍照。 */
    private fun receivers(): JSONObject {
        val o = JSONObject()
        val pm = ctx.packageManager
        for (a in MainActivity.SPRITE_ACTIONS) {
            val arr = JSONArray()
            runCatching {
                @Suppress("DEPRECATION")
                for (r in pm.queryBroadcastReceivers(Intent(a), PackageManager.GET_RESOLVED_FILTER)) {
                    arr.put(JSONObject().put("pkg", r.activityInfo?.packageName).put("cls", r.activityInfo?.name).put("priority", r.priority)
                        .put("filter_priority", r.filter?.priority ?: JSONObject.NULL))
                }
            }.onFailure { arr.put("err ${it.message}") }
            o.put(a.substringAfterLast('.'), arr)
        }
        return o
    }

    /** sysinfo {grep?, what?: [settings, volumes, packages, receivers, props, audio]}。 */
    fun sysinfo(j: JSONObject): JSONObject {
        val grep = j.optString("grep", "").takeIf { it.isNotBlank() }?.let { runCatching { Regex("(?i)$it") }.getOrNull() } ?: DEFAULT_GREP
        val all = j.optBoolean("all", false)
        val whatArr = j.optJSONArray("what")
        val what = if (whatArr != null) (0 until whatArr.length()).map { whatArr.optString(it) }.toSet()
            else setOf("settings", "volumes", "receivers", "audio", "mute")
        val o = JSONObject()
        if ("settings" in what) {
            val g = if (all) null else grep
            o.put("settings_system", settingsTable("content://settings/system", g))
            o.put("settings_secure", settingsTable("content://settings/secure", g))
            o.put("settings_global", settingsTable("content://settings/global", g))
        }
        if ("volumes" in what) o.put("volumes", volumesJson())
        if ("packages" in what) o.put("packages", packages(j.optString("pkg_grep", "").takeIf { it.isNotBlank() }?.let { Regex("(?i)$it") }
            ?: Regex("(?i)rokid|camera|sprite|tts|voice|sound|speech|ai|media|launcher|system")))
        if ("receivers" in what) o.put("receivers", receivers())
        if ("props" in what) o.put("props", getprop(if (all) null else (j.optString("prop_grep", "").takeIf { it.isNotBlank() }
            ?.let { Regex("(?i)$it") } ?: Regex("(?i)rokid|camera|audio|sound|tts|voice|prompt|build\\.(version|display|fingerprint)|sprite"))))
        if ("audio" in what) o.put("active", activeJson()).put("evts", evtsJson())
        if ("mute" in what) o.put("mute", muteJson())
        return o
    }
}
