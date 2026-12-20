package dev.agentglasses.ear

import android.content.Context
import android.content.Intent
import android.media.AudioAttributes
import android.media.AudioDeviceInfo
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioTrack
import android.media.MediaPlayer
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.speech.tts.TextToSpeech
import android.speech.tts.UtteranceProgressListener
import android.util.Log
import dev.agentglasses.proto.AudioProto
import dev.agentglasses.proto.PlayTimeline
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.util.Locale
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.locks.ReentrantLock
import kotlin.concurrent.withLock

/**
 * 眼镜出声，两条路：
 *  1) say：眼镜本机 TextToSpeech 朗读（启动时上报引擎列表 / 默认引擎 / 中文可用性；没有引擎如实上报，不崩）
 *  2) play：手机分块下发音频（play_begin → play_chunk×N → play_end），眼镜拼好后
 *     PCM 用 AudioTrack 播，mp3 等媒体文件写到 cache 用 MediaPlayer 播；上报开始 / 结束 / 丢块 / 实际输出设备。
 *     0.5.4：play_begin 带 queue=true 时排在正在放的后面接着放（同格式 PCM 复用一个 AudioTrack 连续写），不再掐掉前一段。
 * 所有上报走 Link.send：tts_info / say_state / play_prog / play_state。
 */
class Voice(
    private val ctx: Context,
    private val link: Link,
    private val onUi: (String) -> Unit,
) {
    private val main = Handler(Looper.getMainLooper())
    private val am = ctx.getSystemService(Context.AUDIO_SERVICE) as AudioManager
    /** 0.3.0：非空时把 usage=media 的朗读 / 播放改走这个用途（"alarm"）。提示音静音要静掉 music 那一组流时由 Sys 设成 alarm。 */
    @Volatile var mediaAs: String? = null

    // ================================================================ TTS

    @Volatile private var tts: TextToSpeech? = null
    @Volatile var ttsInit: String = "未初始化"; private set
    @Volatile var ttsEngine: String? = null; private set
    @Volatile var ttsZh: String = "-"; private set
    @Volatile var ttsInfo: JSONObject? = null; private set
    @Volatile private var ttsGen = 0
    private val sayStarted = ConcurrentHashMap<String, Long>()
    private val sayUsage = ConcurrentHashMap<String, String>()
    private val pendingSay = ArrayList<JSONObject>()
    @Volatile var lastSay: JSONObject? = null; private set
    @Volatile var sayCount = 0L; private set

    /** 在主线程调。engine 为空 = 系统默认引擎。 */
    fun initTts(engine: String?) {
        val gen = ++ttsGen
        runCatching { tts?.stop() }
        runCatching { tts?.shutdown() }
        tts = null
        ttsInit = "初始化中"
        ttsEngine = null
        ttsZh = "-"
        try {
            // 没装引擎时构造函数里就同步回调 ERROR：回调统一 post 到主线程，等 tts 字段赋值后再处理
            val cb = TextToSpeech.OnInitListener { st -> main.post { onTtsInit(gen, st) } }
            tts = if (engine.isNullOrBlank()) TextToSpeech(ctx.applicationContext, cb) else TextToSpeech(ctx.applicationContext, cb, engine)
        } catch (t: Throwable) {
            ttsInit = "EXCEPTION ${t.javaClass.simpleName}: ${t.message}"
            Log.e(TAG, "TTS 构造异常", t)
            sendTtsInfo("构造异常")
            return
        }
        main.postDelayed({
            if (gen == ttsGen && ttsInit == "初始化中") {
                ttsInit = "TIMEOUT(10 秒没回 onInit)"
                sendTtsInfo("超时")
                failPending("TTS 初始化超时")
            }
        }, 10_000)
    }

    private fun onTtsInit(gen: Int, status: Int) {
        if (gen != ttsGen) return
        val t = tts
        if (status == TextToSpeech.SUCCESS && t != null) {
            ttsInit = "SUCCESS"
            ttsEngine = runCatching { t.defaultEngine }.getOrNull()
            val set = runCatching { t.setLanguage(Locale.SIMPLIFIED_CHINESE) }.getOrDefault(-99)
            ttsZh = langName(set)
            runCatching { t.setOnUtteranceProgressListener(progress) }
        } else {
            ttsInit = "ERROR($status)"
        }
        sendTtsInfo("onInit")
        val pend = synchronized(pendingSay) { val l = ArrayList(pendingSay); pendingSay.clear(); l }
        for (j in pend) {
            val r = say(j)
            if (!r.optBoolean("ok")) sendSayState(j.optString("id"), "error", JSONObject().put("err", r.optString("err")))
        }
    }

    private fun failPending(why: String) {
        val pend = synchronized(pendingSay) { val l = ArrayList(pendingSay); pendingSay.clear(); l }
        for (j in pend) sendSayState(j.optString("id"), "error", JSONObject().put("err", why))
    }

    private fun langName(r: Int): String = when (r) {
        TextToSpeech.LANG_AVAILABLE -> "LANG_AVAILABLE"
        TextToSpeech.LANG_COUNTRY_AVAILABLE -> "LANG_COUNTRY_AVAILABLE"
        TextToSpeech.LANG_COUNTRY_VAR_AVAILABLE -> "LANG_COUNTRY_VAR_AVAILABLE"
        TextToSpeech.LANG_MISSING_DATA -> "LANG_MISSING_DATA(中文语音包没装)"
        TextToSpeech.LANG_NOT_SUPPORTED -> "LANG_NOT_SUPPORTED(引擎不支持中文)"
        -99 -> "异常"
        else -> "code=$r"
    }

    /** 用 PackageManager 直接查装了哪些 TTS 服务（TTS 初始化失败时也能看到）。 */
    private fun enginesFromPm(): JSONArray = runCatching {
        val arr = JSONArray()
        @Suppress("DEPRECATION")
        val list = ctx.packageManager.queryIntentServices(Intent(TextToSpeech.Engine.INTENT_ACTION_TTS_SERVICE), 0)
        for (ri in list) arr.put(ri.serviceInfo?.packageName ?: "?")
        arr
    }.getOrElse { JSONArray().put("err: ${it.javaClass.simpleName}") }

    fun ttsSummary(): JSONObject = JSONObject().put("init", ttsInit).put("engine", ttsEngine ?: JSONObject.NULL).put("zh", ttsZh)
        .put("speaking", runCatching { tts?.isSpeaking ?: false }.getOrDefault(false)).put("said", sayCount)

    fun buildTtsInfo(why: String): JSONObject {
        val t = tts
        val o = JSONObject().put("t", "tts_info").put("why", why).put("init", ttsInit)
            .put("engine_default", ttsEngine ?: JSONObject.NULL).put("zh_set", ttsZh)
            .put("engines_pm", enginesFromPm())
        if (t != null && ttsInit == "SUCCESS") {
            o.put("engines", runCatching {
                val arr = JSONArray()
                for (e in t.engines) arr.put(JSONObject().put("name", e.name).put("label", e.label))
                arr
            }.getOrElse { JSONArray().put("err: ${it.javaClass.simpleName}") })
            o.put("zh_avail", langName(runCatching { t.isLanguageAvailable(Locale.SIMPLIFIED_CHINESE) }.getOrDefault(-99)))
            o.put("en_avail", langName(runCatching { t.isLanguageAvailable(Locale.US) }.getOrDefault(-99)))
            runCatching {
                val vs = t.voices
                o.put("voices_total", vs?.size ?: 0)
                o.put("voices_zh", JSONArray((vs ?: emptySet()).filter { it.locale.language == "zh" }.take(10).map { "${it.name}${if (it.isNetworkConnectionRequired) "(要联网)" else ""}" }))
            }
        } else {
            o.put("engines", JSONArray())
        }
        o.put("audio", audioJson())
        return o
    }

    fun sendTtsInfo(why: String) {
        val o = buildTtsInfo(why)
        ttsInfo = o
        onUi("TTS ${o.optString("init")} 引擎=${o.opt("engine_default")} 中文=${o.optString("zh_set")}")
        Thread({ link.send(JSONObject(o.toString())) }, "tts-info").start()
    }

    private val progress = object : UtteranceProgressListener() {
        override fun onStart(id: String) {
            sendSayState(id, "start", JSONObject().put("route", routeJson(usageOf(sayUsage[id] ?: "media")))
                .put("playing", activePlaybacks()))
        }

        override fun onDone(id: String) {
            val t0 = sayStarted.remove(id)
            sayUsage.remove(id)
            sendSayState(id, "done", JSONObject().put("ms", if (t0 != null) SystemClock.elapsedRealtime() - t0 else -1))
        }

        @Deprecated("Deprecated in Java")
        override fun onError(id: String) = onError(id, -1)

        override fun onError(id: String, errorCode: Int) {
            sayStarted.remove(id)
            sayUsage.remove(id)
            sendSayState(id, "error", JSONObject().put("code", errorCode).put("err", "TTS onError code=$errorCode"))
        }

        override fun onStop(id: String, interrupted: Boolean) {
            sayStarted.remove(id)
            sayUsage.remove(id)
            sendSayState(id, "stopped", JSONObject().put("interrupted", interrupted))
        }
    }

    private fun sendSayState(id: String, state: String, extra: JSONObject) {
        val j = extra.put("t", "say_state").put("id", id).put("state", state)
        lastSay?.let { if (it.optString("id") == id) it.put("state", state) }
        onUi("朗读 $state ${extra.optString("err")}")
        Thread({ link.send(j) }, "say-state").start()
    }

    /**
     * say {text, id?, rate?, pitch?, usage=media|assistant, volume?, queue?}。返回给手机的回执字段（ok / err / id / route ...）。
     * TTS 还在初始化：先排队，初始化完再读。
     */
    fun say(j: JSONObject): JSONObject {
        val text = j.optString("text", "")
        val id = j.optString("id", "").ifBlank { "s" + System.currentTimeMillis() }
        j.put("id", id)
        val out = JSONObject().put("id", id).put("tts", ttsSummary())
        if (text.isBlank()) return out.put("ok", false).put("err", "text 为空")
        if (ttsInit == "初始化中") {
            synchronized(pendingSay) { pendingSay += j }
            return out.put("ok", true).put("queued", "pending_init").put("note", "TTS 还在初始化，初始化完自动朗读")
        }
        val t = tts
        if (t == null || ttsInit != "SUCCESS") {
            return out.put("ok", false).put("err", "TTS 不可用：$ttsInit（眼镜上没有可用 TTS 引擎时改用 play：手机端合成后下发音频）")
                .put("engines_pm", enginesFromPm())
        }
        val usageName = j.optString("usage", "media").lowercase()
        val usage = usageOf(usageName)
        val vol = applyVolume(j, usage)
        return try {
            t.setAudioAttributes(AudioAttributes.Builder().setUsage(usage).setContentType(AudioAttributes.CONTENT_TYPE_SPEECH).build())
            t.setSpeechRate(j.optDouble("rate", 1.0).toFloat().coerceIn(0.1f, 4f))
            t.setPitch(j.optDouble("pitch", 1.0).toFloat().coerceIn(0.1f, 4f))
            val params = Bundle()
            if (j.has("gain")) params.putFloat(TextToSpeech.Engine.KEY_PARAM_VOLUME, j.optDouble("gain", 1.0).toFloat().coerceIn(0f, 1f))
            sayStarted[id] = SystemClock.elapsedRealtime()
            sayUsage[id] = usageName
            val r = t.speak(text, if (j.optBoolean("queue", false)) TextToSpeech.QUEUE_ADD else TextToSpeech.QUEUE_FLUSH, params, id)
            val ok = r == TextToSpeech.SUCCESS
            if (ok) sayCount++
            lastSay = JSONObject().put("id", id).put("text", text.take(80)).put("usage", usageName).put("queued", ok).put("at", System.currentTimeMillis())
            onUi("朗读 ${if (ok) "已排队" else "失败 $r"}：${text.take(20)}")
            out.put("ok", ok).put("queued", ok).put("speak_ret", r).put("usage", usageName).put("route", routeJson(usage)).put("volume", vol)
                .apply { if (!ok) put("err", "speak() 返回 $r") }
        } catch (t2: Throwable) {
            sayStarted.remove(id)
            out.put("ok", false).put("err", "speak 异常 ${t2.javaClass.simpleName}: ${t2.message}")
        }
    }

    fun stopSay(): Boolean = runCatching { tts?.stop() == TextToSpeech.SUCCESS }.getOrDefault(false)

    // ================================================================ 音量 / 路由

    private fun usageOf(name: String): Int = when (name) {
        "media", "" -> if (mediaAs == "alarm") AudioAttributes.USAGE_ALARM else AudioAttributes.USAGE_MEDIA
        "assistant" -> AudioAttributes.USAGE_ASSISTANT
        "speech", "voice" -> AudioAttributes.USAGE_VOICE_COMMUNICATION
        "notification" -> AudioAttributes.USAGE_NOTIFICATION
        "alarm" -> AudioAttributes.USAGE_ALARM
        else -> AudioAttributes.USAGE_MEDIA
    }

    /** 给了 volume（0..最大档位）就设媒体音量；返回设置前后的音量。 */
    private fun applyVolume(j: JSONObject, usage: Int = AudioAttributes.USAGE_MEDIA): JSONObject {
        val st = if (usage == AudioAttributes.USAGE_ALARM) AudioManager.STREAM_ALARM else AudioManager.STREAM_MUSIC
        val max = runCatching { am.getStreamMaxVolume(st) }.getOrDefault(-1)
        val before = runCatching { am.getStreamVolume(st) }.getOrDefault(-1)
        val o = JSONObject().put("stream", if (st == AudioManager.STREAM_ALARM) "alarm" else "music").put("max", max).put("before", before)
        if (j.has("volume")) {
            val want = j.optInt("volume", before).coerceIn(0, maxOf(max, 0))
            runCatching { am.setStreamVolume(st, want, 0) }.onFailure { o.put("set_err", "${it.javaClass.simpleName}: ${it.message}") }
        }
        o.put("now", runCatching { am.getStreamVolume(st) }.getOrDefault(-1))
        o.put("muted", runCatching { am.isStreamMute(st) }.getOrDefault(false))
        return o
    }

    private fun devJson(d: AudioDeviceInfo): JSONObject = JSONObject().put("type", devType(d.type)).put("name", d.productName?.toString() ?: "").put("id", d.id)

    private fun devType(t: Int): String = when (t) {
        AudioDeviceInfo.TYPE_BUILTIN_SPEAKER -> "BUILTIN_SPEAKER"
        AudioDeviceInfo.TYPE_BUILTIN_EARPIECE -> "BUILTIN_EARPIECE"
        AudioDeviceInfo.TYPE_BUILTIN_SPEAKER_SAFE -> "BUILTIN_SPEAKER_SAFE"
        AudioDeviceInfo.TYPE_BLUETOOTH_A2DP -> "BLUETOOTH_A2DP"
        AudioDeviceInfo.TYPE_BLUETOOTH_SCO -> "BLUETOOTH_SCO"
        AudioDeviceInfo.TYPE_BLE_HEADSET -> "BLE_HEADSET"
        AudioDeviceInfo.TYPE_BLE_SPEAKER -> "BLE_SPEAKER"
        AudioDeviceInfo.TYPE_WIRED_HEADPHONES -> "WIRED_HEADPHONES"
        AudioDeviceInfo.TYPE_WIRED_HEADSET -> "WIRED_HEADSET"
        AudioDeviceInfo.TYPE_USB_DEVICE -> "USB_DEVICE"
        AudioDeviceInfo.TYPE_TELEPHONY -> "TELEPHONY"
        AudioDeviceInfo.TYPE_REMOTE_SUBMIX -> "REMOTE_SUBMIX"
        else -> "TYPE_$t"
    }

    /** 系统给这个 usage 选的输出设备（安卓 13+ 的 getAudioDevicesForAttributes）。 */
    fun routeJson(usage: Int): JSONArray = runCatching {
        val arr = JSONArray()
        if (Build.VERSION.SDK_INT >= 33) {
            val attrs = AudioAttributes.Builder().setUsage(usage).setContentType(AudioAttributes.CONTENT_TYPE_SPEECH).build()
            for (d in am.getAudioDevicesForAttributes(attrs)) arr.put(devJson(d))
        }
        arr
    }.getOrElse { JSONArray().put("err: ${it.javaClass.simpleName}") }

    /** 正在出声的播放器各自的 usage 和实际输出设备（安卓 14+ 才有 getAudioDeviceInfo）。 */
    fun activePlaybacks(): JSONArray = runCatching {
        val arr = JSONArray()
        for (c in am.activePlaybackConfigurations) {
            val o = JSONObject().put("usage", c.audioAttributes.usage)
            if (Build.VERSION.SDK_INT >= 34) c.audioDeviceInfo?.let { o.put("device", devJson(it)) }
            arr.put(o)
        }
        arr
    }.getOrElse { JSONArray().put("err: ${it.javaClass.simpleName}") }

    fun audioJson(): JSONObject {
        val o = JSONObject()
        o.put("outputs", runCatching {
            val arr = JSONArray()
            for (d in am.getDevices(AudioManager.GET_DEVICES_OUTPUTS)) arr.put(devJson(d))
            arr
        }.getOrElse { JSONArray().put("err") })
        o.put("route_media", routeJson(AudioAttributes.USAGE_MEDIA))
        o.put("route_assistant", routeJson(AudioAttributes.USAGE_ASSISTANT))
        o.put("vol_music", runCatching { am.getStreamVolume(AudioManager.STREAM_MUSIC) }.getOrDefault(-1))
        o.put("vol_music_max", runCatching { am.getStreamMaxVolume(AudioManager.STREAM_MUSIC) }.getOrDefault(-1))
        o.put("music_muted", runCatching { am.isStreamMute(AudioManager.STREAM_MUSIC) }.getOrDefault(false))
        o.put("mode", runCatching { am.mode }.getOrDefault(-1))
        return o
    }

    // ================================================================ play：收块 → 拼 → 排队 → 播
    //
    // 0.5.4 排队播放。以前的毛病：说两个字就停顿。大脑把一句话切成几段、每段一次 /ear/play，
    // 0.5.3 的 play_begin 第一件事是停掉正在放的，于是每段都被下一段掐掉（只剩每句最后一段放全）。
    // 现在：play_begin 带 queue=true → 不停，收齐的段按到达顺序排队；播放线程一段接一段放，PCM 同采样率 / 声道 / 用途就在
    // 同一个 AudioTrack 上连续 write（段间没有「关掉播放器再开一个」的空隙）。queue 缺省 / false = 老行为（停掉正在放的 + 清空排队）。
    // play_stop / hush / stopAll 清空排队并停播。每段照旧按 pid 报 play_state（start / done / stopped / error）。

    private class Incoming(val pid: String, val meta: AudioProto.PlayMeta, val j: JSONObject, val ackEvery: Int, val queue: Boolean) {
        val asm = AudioProto.Assembler(meta.n)
        val t0 = SystemClock.elapsedRealtime()
        @Volatile var nobin = 0
        @Volatile var lastAckGot = 0
    }

    /** 收齐、拼好、等着放（或正在放）的一段。gen = 收齐那一刻的 playGen（停过之后旧段一律作废）；behind = 收齐时前面还有没放完的。 */
    private class Seg(
        val pid: String, val meta: AudioProto.PlayMeta, val data: ByteArray, val usage: Int, val usageName: String,
        val gen: Int, val queued: Boolean, val behind: Boolean, val rxAt: Long,
    ) {
        val pcm: Boolean get() = meta.format != "media"
        val frames: Long get() = if (pcm) (data.size / meta.frameBytes()).toLong() else 0L
        val durMs: Long get() = if (pcm && meta.rate > 0) frames * 1000L / meta.rate else meta.durMs()
        /** 同一个 AudioTrack 能接着写的条件：采样率 / 声道 / 用途都一样。 */
        val key: String get() = "${meta.rate}/${meta.ch}/$usage"
    }

    /** 播放线程手上的 AudioTrack（同格式的段在它上面接着写）。字段只有播放线程改；回执 / 心跳线程只读。 */
    private class Sess(val tr: AudioTrack, val key: String, val gen: Int, val rate: Int, val fb: Int) {
        val tl = PlayTimeline()
        @Volatile var wBytes = 0L
        val written: Long get() = wBytes / fb
        @Volatile var lastHead = -1L
        var headMovedAt = SystemClock.elapsedRealtime()
        val segs = HashMap<String, Seg>()
        val startAt = HashMap<String, Long>()
        val underAt = HashMap<String, Int>()
        fun head(): Long = runCatching { tr.playbackHeadPosition.toLong() and 0xFFFFFFFFL }.getOrDefault(lastHead.coerceAtLeast(0))
        fun under(): Int = runCatching { tr.underrunCount }.getOrDefault(-1)
    }

    @Volatile private var cur: Incoming? = null
    @Volatile private var stray = 0L
    @Volatile private var playGen = 0
    @Volatile private var mp: MediaPlayer? = null
    @Volatile var playState: JSONObject = JSONObject().put("state", "idle"); private set
    @Volatile var playCount = 0L; private set

    private val qLock = ReentrantLock()
    private val qCond = qLock.newCondition()
    private val pending = ArrayDeque<Seg>()          // 收齐了、还没轮到的段（qLock）
    private var worker: Thread? = null                // 播放线程（qLock）；空闲 LINGER_MS 没新段就关掉 AudioTrack 退出
    @Volatile private var sess: Sess? = null          // 只有播放线程改
    @Volatile private var mediaSeg: Seg? = null
    @Volatile private var mediaT0 = 0L
    @Volatile private var lastDoneAt = 0L
    // 统计（/ear/status、心跳的 play.queue）：排在后面的段有几段、其中无缝接上的几段、最大段间空隙、最长排队
    @Volatile private var nBehind = 0L
    @Volatile private var nSeamless = 0L
    @Volatile private var maxGapMs = 0L
    @Volatile private var maxAheadMs = 0L

    /** 0.5.3：手机正在往眼镜推一段朗读音频（play_begin 到 play_end 之间）。连续取帧这时让一让蓝牙。 */
    val receiving: Boolean get() = cur != null

    fun playSummary(): JSONObject {
        val ah = ahead()
        return JSONObject(playState.toString()).put("receiving", cur?.let {
            JSONObject().put("pid", it.pid).put("got", it.asm.got).put("n", it.meta.n)
        } ?: JSONObject.NULL).put("stray", stray).put("played", playCount)
            .put("queue", JSONObject().put("ahead_n", ah.first).put("ahead_ms", ah.second).put("track", sess != null)
                .put("behind", nBehind).put("seamless", nSeamless).put("max_gap_ms", maxGapMs).put("max_ahead_ms", maxAheadMs))
    }

    private fun metaFrom(j: JSONObject): AudioProto.PlayMeta = AudioProto.PlayMeta(
        format = j.optString("format", "pcm"), codec = j.optString("codec", "pcm16"),
        rate = j.optInt("rate", 24000), ch = j.optInt("ch", 1), mime = j.optString("mime", ""), ext = j.optString("ext", "bin"),
        n = j.optInt("n", 0), cb = j.optInt("cb", 0), cs = j.optInt("cs", 0), samples = j.optInt("samples", 0),
        bytes = j.optLong("bytes", 0), crc = j.optLong("crc", -1),
    )

    /** 前面还排着几段、还要放多久（毫秒）= AudioTrack 上没放完的 + 排队等着的 + MediaPlayer 正在放的。 */
    private fun ahead(): Pair<Int, Long> {
        var n = 0
        var ms = 0L
        sess?.let { s ->
            n += s.tl.unfinished()
            if (s.rate > 0) ms += s.tl.remainFrames(s.head()) * 1000L / s.rate
        }
        mediaSeg?.let { m ->
            n++
            if (m.durMs > 0) ms += (m.durMs - (SystemClock.elapsedRealtime() - mediaT0)).coerceAtLeast(0)
        }
        qLock.withLock {
            n += pending.size
            for (p in pending) ms += p.durMs.coerceAtLeast(0)
        }
        return Pair(n, ms)
    }

    /**
     * play_begin：准备收新的一段。bin = Caps 里带的 4 字节探针（测下行二进制能不能到）。
     * queue=true（0.5.4）→ 不停正在放的，收齐后排在后面接着放；queue 缺省 / false → 老行为：停掉正在放的、清空排着的。
     * 回执带 queue_ok=true（这版认 queue），以及 ahead_n / ahead_ms（这一刻前面还有几段、还要放多久）。
     */
    fun begin(j: JSONObject, bin: ByteArray?): JSONObject {
        val queue = j.optBoolean("queue", false)
        if (!queue) stopPlayback("new play_begin")
        val pid = j.optString("pid", "")
        val meta = metaFrom(j)
        val binOk = bin != null && bin.size == 4 && bin[0].toInt() == 1 && bin[3].toInt() == 4
        val out = JSONObject().put("pid", pid).put("bin_ok", binOk).put("bin_len", bin?.size ?: -1).put("queue_ok", true).put("queue", queue)
        if (pid.isBlank() || meta.n <= 0 || meta.n > 200_000) return out.put("ok", false).put("err", "play_begin 参数不对：pid=$pid n=${meta.n}")
        if (meta.format == "pcm" && (meta.rate !in 4000..96000 || meta.ch !in 1..2 || meta.codec !in AudioProto.CODECS)) {
            return out.put("ok", false).put("err", "PCM 参数不支持：rate=${meta.rate} ch=${meta.ch} codec=${meta.codec}")
        }
        cur = Incoming(pid, meta, j, j.optInt("ack_every", 4).coerceIn(1, 1000), queue)
        val ah = ahead()
        if (ah.first == 0) playState = JSONObject().put("state", "receiving").put("pid", pid).put("n", meta.n).put("format", meta.format).put("codec", meta.codec)
        onUi("收音频 $pid：${meta.n} 块 ${meta.bytes} 字节 ${meta.format}/${meta.codec}" + if (queue) " 排队（前面 ${ah.first} 段 ${ah.second}ms）" else "")
        return out.put("ok", true).put("ahead_n", ah.first).put("ahead_ms", ah.second).put("audio", audioJson())
    }

    /** play_chunk：在 binder 线程直接调（不排主线程），每 ack_every 块回一次 play_prog。 */
    fun chunk(j: JSONObject, bin: ByteArray?) {
        val c = cur
        if (c == null || j.optString("pid") != c.pid) { stray++; return }
        val data = bin ?: j.optString("b64", "").takeIf { it.isNotEmpty() }?.let { runCatching { AudioProto.unb64(it) }.getOrNull() }
        if (data == null) {
            c.nobin++
            if (c.nobin <= 3) sendProg(c)
            return
        }
        c.asm.put(j.optInt("i", -1), data)
        val got = c.asm.got
        if (got - c.lastAckGot >= c.ackEvery || got == c.meta.n) {
            c.lastAckGot = got
            sendProg(c)
        }
    }

    private fun sendProg(c: Incoming) {
        link.send(JSONObject().put("t", "play_prog").put("pid", c.pid).put("got", c.asm.got).put("n", c.meta.n)
            .put("hi", c.asm.hi).put("dup", c.asm.dup).put("nobin", c.nobin).put("bytes", c.asm.bytes))
    }

    /**
     * play_end {pid, final}：还有缺块且不是 final → 回 missing 列表让手机补发；
     * 齐了（或 final）→ 拼回、校验 CRC、交给播放线程（前面没东西就马上放，有就排在后面），回 playing（缺块用静音补，lost = 缺了几块）。
     * 0.5.4 回执多 queued（前面还有没放完的）、ahead_n / ahead_ms（前面几段、还要多久才轮到这段）。
     */
    fun end(j: JSONObject): JSONObject {
        val c = cur
        val pid = j.optString("pid")
        val out = JSONObject().put("pid", pid)
        if (c == null || c.pid != pid) return out.put("ok", false).put("state", "error").put("err", "没有在收 pid=$pid（当前 ${c?.pid}）")
        val miss = c.asm.missing(600)
        out.put("got", c.asm.got).put("n", c.meta.n).put("dup", c.asm.dup).put("nobin", c.nobin)
        if (miss.isNotEmpty() && !j.optBoolean("final", false)) {
            return out.put("ok", true).put("state", "missing").put("missing", JSONArray(miss)).put("missing_total", c.asm.missingCount())
        }
        cur = null
        val transferMs = SystemClock.elapsedRealtime() - c.t0
        val rb = try { AudioProto.rebuild(c.meta, c.asm.snapshot()) } catch (t: Throwable) {
            return out.put("ok", false).put("state", "error").put("err", "拼回失败 ${t.javaClass.simpleName}: ${t.message}")
        }
        val usageName = c.j.optString("usage", "media").lowercase()
        val usage = usageOf(usageName)
        val vol = applyVolume(c.j, usage)
        out.put("lost", rb.lost).put("crc_ok", rb.crcOk ?: JSONObject.NULL).put("size_fix", rb.sizeFix)
            .put("bytes", rb.data.size).put("transfer_ms", transferMs).put("dur_ms", c.meta.durMs())
            .put("usage", usageName).put("route", routeJson(usage)).put("volume", vol)
        if (c.meta.format != "media") {
            val chMask = if (c.meta.ch == 2) AudioFormat.CHANNEL_OUT_STEREO else AudioFormat.CHANNEL_OUT_MONO
            val minBuf = AudioTrack.getMinBufferSize(c.meta.rate, chMask, AudioFormat.ENCODING_PCM_16BIT)
            if (minBuf <= 0) {
                val err = "AudioTrack.getMinBufferSize=$minBuf（采样率 ${c.meta.rate} 不支持？）"
                playState = JSONObject().put("state", "error").put("pid", pid).put("err", err)
                return out.put("ok", false).put("state", "error").put("err", err)
            }
        }
        val ah = ahead()
        val behind = ah.first > 0
        if (behind) {
            nBehind++
            if (ah.second > maxAheadMs) maxAheadMs = ah.second
        }
        enqueue(Seg(pid, c.meta, rb.data, usage, usageName, playGen, c.queue, behind, SystemClock.elapsedRealtime()))
        playCount++
        onUi("播放 $pid：${rb.data.size} 字节 丢 ${rb.lost} 块 CRC ${rb.crcOk}" + if (behind) " 排在 ${ah.first} 段后（${ah.second}ms）" else "")
        return out.put("ok", true).put("state", "playing").put("queued", behind).put("ahead_n", ah.first).put("ahead_ms", ah.second)
    }

    private fun attrs(usage: Int) = AudioAttributes.Builder().setUsage(usage).setContentType(AudioAttributes.CONTENT_TYPE_SPEECH).build()

    private fun sendPlayState(pid: String, state: String, extra: JSONObject) {
        val j = extra.put("t", "play_state").put("pid", pid).put("state", state)
        playState = JSONObject(j.toString())
        Thread({ link.send(j) }, "play-state").start()
    }

    // ---------------------------------------------------------------- 播放线程

    private fun enqueue(s: Seg) {
        qLock.withLock {
            pending.addLast(s)
            if (worker == null) worker = Thread({ playLoop() }, "play-q").also { it.isDaemon = true; it.start() }
            qCond.signalAll()
        }
    }

    private fun waitQ(ms: Long) {
        qLock.withLock { if (pending.isEmpty()) runCatching { qCond.await(ms, TimeUnit.MILLISECONDS) } }
    }

    /**
     * 一段接一段放：PCM 同格式就在同一个 AudioTrack 上接着写；播放头追上一段末尾 = 这段 done，追上下一段开头（且已写进数据）= 下一段 start。
     * 停播（playGen 变了）→ 正在放的和已写进 AudioTrack 的段报 stopped，AudioTrack 作废。空闲 LINGER_MS 没新段 → 关掉 AudioTrack、线程退出。
     */
    private fun playLoop() {
        var idleSince = 0L
        try {
            while (true) {
                sess?.let { s -> if (s.gen != playGen) abortSess("stopped", "停播") else watch(s) }
                val s = qLock.withLock { pending.removeFirstOrNull() }
                if (s != null) {
                    idleSince = 0L
                    playOne(s)
                    continue
                }
                val ss = sess
                if (ss != null && ss.tl.unfinished() > 0) {
                    stallCheck(ss)
                    waitQ(15)
                    continue
                }
                val now = SystemClock.elapsedRealtime()
                if (idleSince == 0L) idleSince = now
                if (now - idleSince >= LINGER_MS) {
                    val exit = qLock.withLock {
                        if (pending.isEmpty()) { closeSess(); worker = null; true } else false
                    }
                    if (exit) return
                }
                waitQ(50)
            }
        } catch (t: Throwable) {
            Log.e(TAG, "播放线程异常", t)
            runCatching { abortSess("error", "播放线程异常 ${t.javaClass.simpleName}: ${t.message}") }
            qLock.withLock {
                worker = null
                if (pending.isNotEmpty()) worker = Thread({ playLoop() }, "play-q").also { it.isDaemon = true; it.start() }
            }
        }
    }

    private fun playOne(s: Seg) {
        if (s.gen != playGen) {             // 收齐之后停过播（stopPlayback 已从队列里清掉并报过；这里兜底）
            sendPlayState(s.pid, "stopped", JSONObject().put("ms", 0).put("queued", true).put("why", "stale"))
            return
        }
        if (!s.pcm) {                       // 媒体文件：等 AudioTrack 上的放完，再用 MediaPlayer 放
            drainSess()
            closeSess()
            playMedia(s)
            return
        }
        var ss = sess
        if (ss != null && ss.gen != playGen) { abortSess("stopped", "停播"); ss = null }
        if (ss != null && ss.key != s.key) {  // 换采样率 / 声道 / 用途：等前面放完再换播放器
            drainSess()
            closeSess()
            ss = null
        }
        if (ss == null) ss = openSess(s) ?: return
        writeSeg(ss, s)
    }

    private fun openSess(s: Seg): Sess? {
        val meta = s.meta
        val chMask = if (meta.ch == 2) AudioFormat.CHANNEL_OUT_STEREO else AudioFormat.CHANNEL_OUT_MONO
        val minBuf = AudioTrack.getMinBufferSize(meta.rate, chMask, AudioFormat.ENCODING_PCM_16BIT)
        var err: String? = if (minBuf <= 0) "AudioTrack.getMinBufferSize=$minBuf（采样率 ${meta.rate} 不支持？）" else null
        var tr: AudioTrack? = null
        if (err == null) {
            try {
                tr = AudioTrack.Builder()
                    .setAudioAttributes(attrs(s.usage))
                    .setAudioFormat(AudioFormat.Builder().setSampleRate(meta.rate).setChannelMask(chMask).setEncoding(AudioFormat.ENCODING_PCM_16BIT).build())
                    .setBufferSizeInBytes(maxOf(minBuf * 2, meta.rate * 2 * meta.ch / 4))
                    .setTransferMode(AudioTrack.MODE_STREAM)
                    .build()
                if (tr.state != AudioTrack.STATE_INITIALIZED) {
                    err = "AudioTrack 初始化失败 state=${tr.state}"
                    runCatching { tr.release() }
                    tr = null
                } else {
                    tr.play()
                }
            } catch (t: Throwable) {
                err = "AudioTrack 构造异常 ${t.javaClass.simpleName}: ${t.message}"
                runCatching { tr?.release() }
                tr = null
            }
        }
        if (tr == null) {
            sendPlayState(s.pid, "error", JSONObject().put("err", err ?: "AudioTrack 没建起来"))
            return null
        }
        val ss = Sess(tr, s.key, s.gen, meta.rate, 2 * meta.ch)
        sess = ss
        return ss
    }

    private fun writeSeg(ss: Sess, s: Seg) {
        ss.segs[s.pid] = s
        ss.tl.add(s.pid, s.frames)
        var off = 0
        var err: String? = null
        while (off < s.data.size && ss.gen == playGen) {
            val w = try { ss.tr.write(s.data, off, minOf(WRITE_BYTES, s.data.size - off)) } catch (t: Throwable) {
                err = "AudioTrack.write 异常 ${t.javaClass.simpleName}: ${t.message}"
                break
            }
            if (w < 0) { err = "AudioTrack.write=$w"; break }
            if (w > 0) Taps.play(s.data, off, w, ss.rate, ss.fb / 2)   // 声音旁路（录像录「我听到的」）
            off += w
            ss.wBytes += w
            watch(ss)
            if (w == 0) Thread.sleep(5)
        }
        when {
            err != null -> abortSess("error", err)
            ss.gen != playGen -> abortSess("stopped", "停播")
        }
    }

    /** 看播放头：到了哪段的开头报 start（带段间空隙 gap_ms、排队等了多久 waited_ms），过了哪段的末尾报 done。 */
    private fun watch(ss: Sess) {
        val head = ss.head()
        val now = SystemClock.elapsedRealtime()
        if (head != ss.lastHead) { ss.lastHead = head; ss.headMovedAt = now }
        for (ev in ss.tl.poll(head, ss.written)) {
            val s = ss.segs[ev.pid] ?: continue
            if (ev.kind == "start") {
                val gap = if (lastDoneAt > 0) now - lastDoneAt else -1L
                ss.startAt[ev.pid] = now
                ss.underAt[ev.pid] = ss.under()
                if (s.behind) {
                    if (gap in 0..SEAMLESS_MS) nSeamless++
                    if (gap > maxGapMs) maxGapMs = gap
                }
                sendPlayState(ev.pid, "start", JSONObject().put("device", runCatching { ss.tr.routedDevice }.getOrNull()?.let { devJson(it) } ?: JSONObject.NULL)
                    .put("playing", activePlaybacks()).put("frames", s.frames).put("rate", s.meta.rate)
                    .put("queued", s.queued).put("behind", s.behind).put("waited_ms", now - s.rxAt).put("gap_ms", gap)
                    .put("reused_track", ev.mark.startFrame > 0))
            } else {
                lastDoneAt = now
                val t0 = ss.startAt.remove(ev.pid) ?: now
                val u0 = ss.underAt.remove(ev.pid) ?: -1
                val u = ss.under()
                ss.segs.remove(ev.pid)
                sendPlayState(ev.pid, "done", JSONObject().put("ms", now - t0).put("frames", s.frames).put("head", head - ev.mark.startFrame)
                    .put("underruns", if (u >= 0 && u0 >= 0) u - u0 else u))
            }
        }
    }

    /** 还有数据没放出去、播放头却 STALL_MS 不动：当放完处理（同 0.5.3 的「时长 + 3 秒」兜底），关掉这个 AudioTrack。 */
    private fun stallCheck(ss: Sess) {
        if (ss.lastHead in 0 until ss.written && SystemClock.elapsedRealtime() - ss.headMovedAt > STALL_MS) {
            Log.w(TAG, "播放头 ${STALL_MS}ms 不动（head=${ss.lastHead} written=${ss.written}），当放完处理")
            abortSess("done", "播放头不动")
        }
    }

    /** 等当前 AudioTrack 上的段放完（换格式 / 换 MediaPlayer 前用）。停播 → 作废；播放头卡住 → 当放完。 */
    private fun drainSess() {
        while (true) {
            val ss = sess ?: return
            if (ss.gen != playGen) { abortSess("stopped", "停播"); return }
            watch(ss)
            if (ss.tl.unfinished() == 0) return
            stallCheck(ss)
            Thread.sleep(15)
        }
    }

    /** 作废当前 AudioTrack：没放完的段逐个报 state（stopped / error / done+stalled），然后释放。 */
    private fun abortSess(state: String, why: String) {
        val ss = sess ?: return
        sess = null
        runCatching { ss.tr.pause(); ss.tr.flush() }
        runCatching { ss.tr.stop() }
        runCatching { ss.tr.release() }
        val now = SystemClock.elapsedRealtime()
        for (m in ss.tl.drainUnfinished()) {
            val t0 = ss.startAt[m.pid]
            val ex = JSONObject().put("ms", if (t0 != null) now - t0 else 0).put("frames", m.frames)
                .put("head", (ss.lastHead - m.startFrame).coerceIn(0, m.frames)).put("started", m.started).put("why", why)
            if (state == "error") ex.put("err", why)
            if (state == "done") { ex.put("stalled", true); lastDoneAt = now }
            sendPlayState(m.pid, state, ex)
        }
    }

    /** 正常关掉 AudioTrack（空闲 / 换格式前已放完）。万一还有没放完的，按 stopped 报。 */
    private fun closeSess() {
        val ss = sess ?: return
        if (ss.tl.unfinished() > 0) { abortSess("stopped", "关播放器"); return }
        sess = null
        runCatching { ss.tr.stop() }
        runCatching { ss.tr.release() }
    }

    private fun playMedia(s: Seg) {
        val latch = CountDownLatch(1)
        mediaSeg = s
        mediaT0 = SystemClock.elapsedRealtime()
        val err = startMedia(s.gen, s.pid, s.meta, s.data, s.usage) { latch.countDown() }
        if (err != null) {
            mediaSeg = null
            sendPlayState(s.pid, "error", JSONObject().put("err", err))
            return
        }
        val cap = mediaT0 + (if (s.durMs > 0) s.durMs else 600_000L) + 15_000L
        while (!latch.await(50, TimeUnit.MILLISECONDS)) {
            if (s.gen != playGen) {
                sendPlayState(s.pid, "stopped", JSONObject().put("ms", SystemClock.elapsedRealtime() - mediaT0))
                break
            }
            if (SystemClock.elapsedRealtime() > cap) { Log.w(TAG, "MediaPlayer ${s.pid} 超时没放完，接着放下一段"); break }
        }
        mediaSeg = null
        lastDoneAt = SystemClock.elapsedRealtime()
    }

    private fun startMedia(gen: Int, pid: String, meta: AudioProto.PlayMeta, data: ByteArray, usage: Int, onEnd: () -> Unit): String? {
        val f = File(ctx.cacheDir, "play.${meta.ext.ifBlank { "bin" }}")
        try { f.writeBytes(data) } catch (t: Throwable) { return "写缓存文件失败 ${t.message}" }
        main.post {
            if (gen != playGen) return@post
            val p = MediaPlayer()
            mp = p
            val t0 = SystemClock.elapsedRealtime()
            try {
                p.setAudioAttributes(attrs(usage))
                p.setDataSource(f.absolutePath)
                p.setOnPreparedListener {
                    if (gen != playGen) { runCatching { it.release() }; return@setOnPreparedListener }
                    it.start()
                    main.postDelayed({
                        sendPlayState(pid, "start", JSONObject().put("device", runCatching { p.routedDevice }.getOrNull()?.let { d -> devJson(d) } ?: JSONObject.NULL)
                            .put("playing", activePlaybacks()).put("duration_ms", runCatching { p.duration }.getOrDefault(-1)))
                    }, 150)
                }
                p.setOnCompletionListener {
                    sendPlayState(pid, "done", JSONObject().put("ms", SystemClock.elapsedRealtime() - t0))
                    runCatching { it.release() }
                    if (mp === p) mp = null
                    onEnd()
                }
                p.setOnErrorListener { mpx, what, extra ->
                    sendPlayState(pid, "error", JSONObject().put("err", "MediaPlayer onError what=$what extra=$extra").put("ms", SystemClock.elapsedRealtime() - t0))
                    runCatching { mpx.release() }
                    if (mp === p) mp = null
                    onEnd()
                    true
                }
                p.prepareAsync()
            } catch (t: Throwable) {
                sendPlayState(pid, "error", JSONObject().put("err", "MediaPlayer 异常 ${t.javaClass.simpleName}: ${t.message}"))
                runCatching { p.release() }
                if (mp === p) mp = null
                onEnd()
            }
        }
        return null
    }

    /**
     * 停掉正在放的 + 清空排着的（play_stop / hush / 不带 queue 的 play_begin）。
     * 排着的段在这里逐个报 stopped；正在放的（已写进 AudioTrack 的）由播放线程看到 playGen 变了报 stopped。
     */
    fun stopPlayback(why: String): Boolean {
        val dropped = qLock.withLock {
            playGen++
            val l = ArrayList(pending)
            pending.clear()
            qCond.signalAll()
            l
        }
        val ss = sess
        val playing = (ss != null && ss.tl.unfinished() > 0) || mp != null || mediaSeg != null
        runCatching { ss?.tr?.pause(); ss?.tr?.flush() }
        val p = mp
        mp = null
        if (p != null) main.post { runCatching { p.stop() }; runCatching { p.release() } }
        for (d in dropped) sendPlayState(d.pid, "stopped", JSONObject().put("ms", 0).put("queued", true).put("why", why))
        val had = playing || dropped.isNotEmpty()
        if (had) Log.i(TAG, "stopPlayback($why) 正在放=$playing 清掉排队 ${dropped.size} 段")
        return had
    }

    /** 我们自己正在用的音频会话号（Sys 的播放监视用来区分「我们放的」和「系统放的」）。 */
    fun ownSessions(): Set<Int> {
        val s = HashSet<Int>()
        runCatching { sess?.tr?.audioSessionId?.let { s.add(it) } }
        runCatching { mp?.audioSessionId?.let { s.add(it) } }
        return s
    }

    fun stopAll(): JSONObject {
        val said = stopSay()
        val played = stopPlayback("hush")
        cur = null
        return JSONObject().put("tts_stopped", said).put("play_stopped", played)
    }

    fun shutdown() {
        stopAll()
        runCatching { tts?.shutdown() }
        tts = null
    }

    private companion object {
        /** 播放线程空闲多久（没有新段）就关掉 AudioTrack 退出。一句话的几段之间、相邻两句之间一般在这之内，接着用同一个 AudioTrack。 */
        const val LINGER_MS = 1500L
        /** 还有数据没放出去、播放头却这么久不动 → 当放完（同 0.5.3「时长 + 3 秒」兜底）。 */
        const val STALL_MS = 3000L
        /** 每次 AudioTrack.write 的字节数（16k 单声道 = 128ms）：写满缓冲后每次 write 返回时顺带看一眼播放头。 */
        const val WRITE_BYTES = 4096
        /** 排在后面的段和前一段的空隙 ≤ 这么多毫秒算「无缝接上」（统计用）。 */
        const val SEAMLESS_MS = 30L
    }
}
