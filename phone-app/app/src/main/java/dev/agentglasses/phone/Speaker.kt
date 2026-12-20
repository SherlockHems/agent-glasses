package dev.agentglasses.phone

import android.content.Context
import android.media.AudioAttributes
import android.media.AudioDeviceInfo
import android.media.AudioManager
import android.os.Build
import android.os.Bundle
import android.os.SystemClock
import android.speech.tts.TextToSpeech
import android.speech.tts.UtteranceProgressListener
import org.json.JSONArray
import org.json.JSONObject
import java.util.Locale
import java.util.concurrent.ConcurrentHashMap

/**
 * 手机系统 TTS 朗读（中文）。眼镜作为蓝牙音频设备连着手机时，媒体声音应从眼镜出来——没验证，
 * 所以把当前音频输出设备一起报出来，现场对照。
 */
class Speaker(private val ctx: Context) {
    @Volatile private var tts: TextToSpeech? = null
    @Volatile var initStatus: String = "初始化中"
        private set
    @Volatile var langResult: String = "-"
        private set
    @Volatile var engine: String? = null
        private set
    private val started = ConcurrentHashMap<String, Long>()
    @Volatile var lastUtterance: JSONObject? = null
        private set

    fun init() {
        try {
            tts = TextToSpeech(ctx.applicationContext) { status ->
                if (status == TextToSpeech.SUCCESS) {
                    initStatus = "SUCCESS"
                    val t = tts ?: return@TextToSpeech
                    engine = t.defaultEngine
                    val r = t.setLanguage(Locale.SIMPLIFIED_CHINESE)
                    langResult = when (r) {
                        TextToSpeech.LANG_AVAILABLE -> "LANG_AVAILABLE"
                        TextToSpeech.LANG_COUNTRY_AVAILABLE -> "LANG_COUNTRY_AVAILABLE"
                        TextToSpeech.LANG_COUNTRY_VAR_AVAILABLE -> "LANG_COUNTRY_VAR_AVAILABLE"
                        TextToSpeech.LANG_MISSING_DATA -> "LANG_MISSING_DATA（中文语音包没装）"
                        TextToSpeech.LANG_NOT_SUPPORTED -> "LANG_NOT_SUPPORTED（引擎不支持中文）"
                        else -> "code=$r"
                    }
                    t.setOnUtteranceProgressListener(progress)
                    AppState.log("tts", "TTS 就绪 engine=$engine 中文=$langResult")
                } else {
                    initStatus = "ERROR($status)"
                    AppState.log("tts", "TTS 初始化失败 status=$status")
                }
            }
        } catch (t: Throwable) {
            initStatus = "EXCEPTION: ${t.message}"
            AppState.logErr("tts", "TTS 构造异常", t)
        }
    }

    private val progress = object : UtteranceProgressListener() {
        override fun onStart(utteranceId: String) {
            AppState.log("tts", "开始朗读 $utteranceId 输出设备=${routeSummary()}")
        }

        override fun onDone(utteranceId: String) {
            val t0 = started.remove(utteranceId)
            val ms = if (t0 != null) SystemClock.elapsedRealtime() - t0 else -1
            AppState.log("tts", "朗读完成 $utteranceId 用时 ${ms}ms")
            lastUtterance?.let { if (it.optString("id") == utteranceId) it.put("done_ms", ms) }
        }

        @Deprecated("Deprecated in Java")
        override fun onError(utteranceId: String) {
            started.remove(utteranceId)
            AppState.log("tts", "朗读出错 $utteranceId")
        }

        override fun onError(utteranceId: String, errorCode: Int) {
            started.remove(utteranceId)
            AppState.log("tts", "朗读出错 $utteranceId code=$errorCode")
        }
    }

    /** usage: media（默认，走媒体通道，蓝牙 A2DP 时应到眼镜）/ assistant。 */
    fun speak(text: String, usage: String, rate: Float?, pitch: Float?): JSONObject {
        val t = tts
        val out = JSONObject()
            .put("tts_init", initStatus)
            .put("lang", langResult)
            .put("engine", engine ?: JSONObject.NULL)
        if (t == null || initStatus != "SUCCESS") {
            return out.put("ok", false).put("code", "TTS_NOT_READY").put("message", "TTS 未就绪：$initStatus")
                .put("audio_output", audioOutputJson(ctx))
        }
        val u = if (usage == "assistant") AudioAttributes.USAGE_ASSISTANT else AudioAttributes.USAGE_MEDIA
        try {
            t.setAudioAttributes(
                AudioAttributes.Builder().setUsage(u).setContentType(AudioAttributes.CONTENT_TYPE_SPEECH).build()
            )
            if (rate != null) t.setSpeechRate(rate)
            if (pitch != null) t.setPitch(pitch)
        } catch (e: Throwable) {
            AppState.logErr("tts", "设置音频属性失败", e)
        }
        val id = "u" + System.currentTimeMillis()
        started[id] = SystemClock.elapsedRealtime()
        val r = try {
            t.speak(text, TextToSpeech.QUEUE_FLUSH, Bundle(), id)
        } catch (e: Throwable) {
            AppState.logErr("tts", "speak 异常", e)
            return out.put("ok", false).put("code", "EXCEPTION").put("message", "${e.javaClass.simpleName}: ${e.message}")
        }
        AppState.log("tts", "speak($usage) ${text.length} 字 -> ${if (r == TextToSpeech.SUCCESS) "已排队" else "失败 $r"}")
        val ok = r == TextToSpeech.SUCCESS
        lastUtterance = JSONObject().put("id", id).put("text", text).put("usage", usage).put("queued", ok)
        return out.put("ok", ok).put("code", if (ok) "QUEUED" else "SPEAK_FAILED($r)")
            .put("utterance_id", id).put("usage", usage).put("text", text)
            .put("audio_output", audioOutputJson(ctx))
    }

    fun statusJson(): JSONObject = JSONObject()
        .put("tts_init", initStatus)
        .put("lang", langResult)
        .put("engine", engine ?: JSONObject.NULL)
        .put("speaking", try { tts?.isSpeaking ?: false } catch (_: Throwable) { false })
        .put("last_utterance", lastUtterance ?: JSONObject.NULL)

    fun shutdown() {
        try { tts?.shutdown() } catch (_: Throwable) {}
        tts = null
    }

    private fun routeSummary(): String = try {
        val o = audioOutputJson(ctx)
        val media = o.optJSONArray("media_route")
        if (media != null && media.length() > 0) media.toString() else o.optJSONObject("communication_device")?.toString() ?: "?"
    } catch (_: Throwable) { "?" }

    companion object {
        fun typeName(t: Int): String = when (t) {
            AudioDeviceInfo.TYPE_BUILTIN_EARPIECE -> "BUILTIN_EARPIECE(听筒)"
            AudioDeviceInfo.TYPE_BUILTIN_SPEAKER -> "BUILTIN_SPEAKER(手机外放)"
            AudioDeviceInfo.TYPE_BUILTIN_SPEAKER_SAFE -> "BUILTIN_SPEAKER_SAFE"
            AudioDeviceInfo.TYPE_WIRED_HEADSET -> "WIRED_HEADSET"
            AudioDeviceInfo.TYPE_WIRED_HEADPHONES -> "WIRED_HEADPHONES"
            AudioDeviceInfo.TYPE_BLUETOOTH_SCO -> "BLUETOOTH_SCO(蓝牙通话)"
            AudioDeviceInfo.TYPE_BLUETOOTH_A2DP -> "BLUETOOTH_A2DP(蓝牙媒体)"
            AudioDeviceInfo.TYPE_BLE_HEADSET -> "BLE_HEADSET(LE Audio)"
            AudioDeviceInfo.TYPE_BLE_SPEAKER -> "BLE_SPEAKER(LE Audio)"
            AudioDeviceInfo.TYPE_BLE_BROADCAST -> "BLE_BROADCAST"
            AudioDeviceInfo.TYPE_HEARING_AID -> "HEARING_AID"
            AudioDeviceInfo.TYPE_USB_DEVICE -> "USB_DEVICE"
            AudioDeviceInfo.TYPE_USB_HEADSET -> "USB_HEADSET"
            AudioDeviceInfo.TYPE_USB_ACCESSORY -> "USB_ACCESSORY"
            AudioDeviceInfo.TYPE_HDMI -> "HDMI"
            AudioDeviceInfo.TYPE_TELEPHONY -> "TELEPHONY"
            AudioDeviceInfo.TYPE_REMOTE_SUBMIX -> "REMOTE_SUBMIX"
            else -> "TYPE_$t"
        }

        private fun devJson(d: AudioDeviceInfo): JSONObject = JSONObject()
            .put("type", typeName(d.type))
            .put("name", d.productName?.toString() ?: "")
            .put("id", d.id)

        /** 当前音频输出设备：全部输出设备 + 通话设备 +（安卓 13+）媒体流实际路由。 */
        fun audioOutputJson(ctx: Context): JSONObject {
            val o = JSONObject()
            try {
                val am = ctx.getSystemService(Context.AUDIO_SERVICE) as AudioManager
                val all = JSONArray()
                for (d in am.getDevices(AudioManager.GET_DEVICES_OUTPUTS)) all.put(devJson(d))
                o.put("outputs", all)
                o.put("communication_device", am.communicationDevice?.let { devJson(it) } ?: JSONObject.NULL)
                if (Build.VERSION.SDK_INT >= 33) {
                    val attrs = AudioAttributes.Builder().setUsage(AudioAttributes.USAGE_MEDIA)
                        .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH).build()
                    val route = JSONArray()
                    for (d in am.getAudioDevicesForAttributes(attrs)) route.put(devJson(d))
                    o.put("media_route", route)
                }
                o.put("music_active", am.isMusicActive)
                o.put("mode", am.mode)
            } catch (t: Throwable) {
                o.put("error", "${t.javaClass.simpleName}: ${t.message}")
            }
            return o
        }
    }
}
