package dev.agentglasses.phone

import android.util.Base64
import com.rokid.cxr.Caps
import com.rokid.cxr.link.callbacks.IGlassAppCbk
import com.rokid.cxr.session.CxrSession
import com.rokid.sprite.aiapp.externalapp.example.ExternalAppClient
import org.json.JSONArray
import org.json.JSONObject
import java.util.ArrayDeque
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicLong

/**
 * 手机 ↔ 眼镜小程序（dev.agentglasses.ear）的消息层，只在 CUSTOM_APP 会话里用。
 *
 * 下行（手机→眼镜）：sendCustomCmd(name, Caps["json", JSON])，三种发法（down_api）可切换：
 *   link        = 反射拿到会话里的 ExternalAppClient，调 sendCustomCmd(name, caps) → AIDL IMediaStreamService.sendCustomCmd(name, capsBytes)
 *                 （官方 CXRLSample 用的就是这条；返回 AIDL 的 int 结果码）。默认。
 *   session     = CxrSession.sendCustomCmd(name, caps, ByteArray(0))。1.1.2 会话层不论有没有 bytes 都走
 *                 AIDL sendCustomCmdStream(name, capsBytes, bytes)，且 AIDL 返回码被吞掉（只要非 null 就报 OK）。
 *   link_stream = ExternalAppClient.sendCustomCmd(name, caps, bytes) → sendCustomCmdStream（同上，但拿得到结果码）。
 * 上行（眼镜→手机）：会话的 onCustomCmdResult(key, bytes)。key = 眼镜 sendMessage 的名字，bytes = Caps 序列化
 *   （官方样例 Caps.fromBytes(payload)）。这里对 bytes 做宽松解码：Caps → 找 JSON 字符串和二进制；不是 Caps 就试 UTF-8 JSON；
 *   都不是就记为 raw 并留前 32 字节十六进制。
 */
class EarLink(private val svc: GlassService) {

    companion object {
        const val GLASS_PKG = "dev.agentglasses.ear"
        const val GLASS_ACTIVITY = "dev.agentglasses.ear.MainActivity"
        const val APK_ASSET = "glassear.apk"
        val DOWN_CANDIDATES = listOf("rk_custom_client", "glassear_cmd", "dev.agentglasses.ear")
        val UP_CANDIDATES = listOf("rk_custom_key", "glassear_evt", "dev.agentglasses.ear")
        val DOWN_APIS = listOf("link", "session", "link_stream")
        val SOURCES = listOf(
            "UNPROCESSED", "MIC", "CAMCORDER", "VOICE_RECOGNITION", "VOICE_COMMUNICATION", "DEFAULT", "VOICE_PERFORMANCE",
            "ROKID_RAW", "ROKID_BF", "ROKID_DEFAULT", "ROKID"
        )

        @Volatile private var capsLibTried = false
        fun ensureCapsLib() {
            if (capsLibTried) return
            capsLibTried = true
            // ExternalAppClient 的静态初始化会 loadLibrary("cxr-sock-proto-jni")（Caps 的 native 在里面注册），这里兜底再触发一次
            runCatching { Class.forName("com.rokid.sprite.aiapp.externalapp.example.ExternalAppClient") }
            runCatching { System.loadLibrary("cxr-sock-proto-jni") }
        }

        // ---------------------------------------------------------------- 解码（和眼镜端 Codec 对应）

        private fun ulawToLinear(u0: Int): Int {
            val u = u0.inv() and 0xff
            val sign = u and 0x80
            val exponent = (u shr 4) and 0x07
            val mantissa = u and 0x0f
            var s = ((mantissa shl 3) + 0x84) shl exponent
            s -= 0x84
            return if (sign != 0) -s else s
        }

        private val STEP = intArrayOf(
            7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31, 34, 37, 41, 45, 50, 55, 60, 66, 73, 80, 88, 97,
            107, 118, 130, 143, 157, 173, 190, 209, 230, 253, 279, 307, 337, 371, 408, 449, 494, 544, 598, 658, 724, 796,
            876, 963, 1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066, 2272, 2499, 2749, 3024, 3327, 3660, 4026, 4428, 4871,
            5358, 5894, 6484, 7132, 7845, 8630, 9493, 10442, 11487, 12635, 13899, 15289, 16818, 18500, 20350, 22385, 24623,
            27086, 29794, 32767
        )
        private val INDEX = intArrayOf(-1, -1, -1, -1, 2, 4, 6, 8)

        /** 编码数据 → 16bit 小端 PCM。n = 样本数（JSON 里的 n，adpcm 需要它去掉末尾补的半字节）。 */
        fun decode(codec: String, data: ByteArray, n: Int): ByteArray = when (codec) {
            "ulaw" -> {
                val out = ByteArray(data.size * 2)
                for (i in data.indices) {
                    val s = ulawToLinear(data[i].toInt() and 0xff)
                    out[2 * i] = (s and 0xff).toByte(); out[2 * i + 1] = ((s shr 8) and 0xff).toByte()
                }
                out
            }
            "adpcm" -> {
                if (data.size < 4) ByteArray(0) else {
                    var pred = ((data[1].toInt() shl 8) or (data[0].toInt() and 0xff)).toShort().toInt()
                    var index = (data[2].toInt() and 0xff).coerceIn(0, 88)
                    val total = if (n > 0) minOf(n, (data.size - 4) * 2) else (data.size - 4) * 2
                    val out = ByteArray(total * 2)
                    for (i in 0 until total) {
                        val b = data[4 + i / 2].toInt() and 0xff
                        val code = if (i % 2 == 0) b and 0x0f else (b shr 4) and 0x0f
                        val step = STEP[index]
                        var vpdiff = step shr 3
                        if ((code and 4) != 0) vpdiff += step
                        if ((code and 2) != 0) vpdiff += step shr 1
                        if ((code and 1) != 0) vpdiff += step shr 2
                        pred = if ((code and 8) != 0) pred - vpdiff else pred + vpdiff
                        if (pred > 32767) pred = 32767 else if (pred < -32768) pred = -32768
                        index += INDEX[code and 7]
                        if (index < 0) index = 0 else if (index > 88) index = 88
                        out[2 * i] = (pred and 0xff).toByte(); out[2 * i + 1] = ((pred shr 8) and 0xff).toByte()
                    }
                    out
                }
            }
            else -> data
        }

        private fun hex(b: ByteArray, n: Int = 32) = b.take(n).joinToString("") { "%02x".format(it) }
    }

    @Volatile var downName = DOWN_CANDIDATES[0]
    @Volatile var downApi = "link"
    private val cseq = AtomicLong()

    // ---------------------------------------------------------------- 收到的东西
    val rxTotal = AtomicLong()
    val rxByKey = ConcurrentHashMap<String, AtomicLong>()
    val rxByType = ConcurrentHashMap<String, AtomicLong>()
    val emptyPayload = AtomicLong()
    val rawPayload = AtomicLong()
    @Volatile var lastRawHead: String? = null
    @Volatile var lastRawKey: String? = null
    @Volatile var lastRxAt = 0L
    @Volatile var lastRxKey: String? = null
    @Volatile var hello: JSONObject? = null
    @Volatile var hb: JSONObject? = null
    @Volatile var hbAt = 0L
    @Volatile var probe: JSONObject? = null
    @Volatile var audioState: JSONObject? = null
    @Volatile var lastAck: JSONObject? = null
    @Volatile var lastReply: JSONObject? = null
    @Volatile var lastPerm: JSONObject? = null
    private var hbLoggedAt = 0L
    // 0.5.0：出声 / 播放
    @Volatile var ttsInfo: JSONObject? = null
    @Volatile var lastSayState: JSONObject? = null
    @Volatile var lastPlayState: JSONObject? = null
    @Volatile var lastPlayResult: JSONObject? = null
    @Volatile var lastSayResult: JSONObject? = null
    @Volatile var lastCfg: JSONObject? = null
    /** 0.7.0：眼镜摄像头探针结果（{"t":"cam_probe","stage":"done",...} 整份；stage=start 只记日志）。 */
    @Volatile var camProbe: JSONObject? = null
    /** 0.7.4 连续取帧：眼镜上传的预览帧（拼好的最新一帧 + 统计）、眼镜最近一次 cam_state（整份状态） */
    val cam = CamFrames()
    @Volatile var camState: JSONObject? = null
    @Volatile var camStateAt = 0L

    /** 眼镜 play_prog（已收到几块）：发块的线程在这上面等窗口。 */
    inner class PlayProg {
        private val lock = Object()
        @Volatile var pid = ""
        @Volatile var got = 0
        @Volatile var nobin = 0
        @Volatile var updates = 0
        fun reset(p: String) { synchronized(lock) { pid = p; got = 0; nobin = 0; updates = 0 } }
        fun update(j: JSONObject) {
            synchronized(lock) {
                if (j.optString("pid") != pid) return
                got = maxOf(got, j.optInt("got", 0)); nobin = j.optInt("nobin", nobin); updates++
                (lock as java.lang.Object).notifyAll()
            }
        }
        /** 等到 got >= want 或超时；返回是否等到。 */
        fun awaitGot(want: Int, ms: Long): Boolean {
            val deadline = System.currentTimeMillis() + ms
            synchronized(lock) {
                while (got < want) {
                    val left = deadline - System.currentTimeMillis()
                    if (left <= 0) return false
                    (lock as java.lang.Object).wait(left)
                }
                return true
            }
        }
    }
    val playProg = PlayProg()

    /** 按字符串 key 等一条异步事件（say:<id> / play:<pid> 的结束状态）。先 expect 再发指令，避免事件先到。 */
    private val evWaiters = ConcurrentHashMap<String, Pair<CountDownLatch, Array<JSONObject?>>>()
    fun expect(key: String): Pair<CountDownLatch, Array<JSONObject?>> {
        val p = Pair(CountDownLatch(1), arrayOfNulls<JSONObject>(1))
        evWaiters[key] = p
        return p
    }
    fun awaitEvent(key: String, p: Pair<CountDownLatch, Array<JSONObject?>>, ms: Long): JSONObject? {
        if (ms > 0) p.first.await(ms, TimeUnit.MILLISECONDS)
        evWaiters.remove(key, p)
        return p.second[0]
    }
    private fun completeEv(key: String, j: JSONObject) {
        evWaiters.remove(key)?.let { (latch, box) -> box[0] = j; latch.countDown() }
    }

    /** ping 矩阵：下行名 → 眼镜收到时的 rx_name；上行名 → 手机收到 pong 的次数。 */
    val downSeen = ConcurrentHashMap<String, String>()
    val upSeen = ConcurrentHashMap<String, AtomicLong>()
    val pingSent = ConcurrentHashMap<String, JSONObject>()

    // ---------------------------------------------------------------- 发出去的
    val txOk = AtomicLong()
    val txFail = AtomicLong()
    @Volatile var lastTx: JSONObject? = null

    // ---------------------------------------------------------------- 音频流
    val ring = AudioRing(32000 * 120)
    private val streamLock = Any()
    @Volatile var sid = -1L
    @Volatile var src: String? = null
    @Volatile var codec = "pcm16"
    @Volatile var rate = 16000
    @Volatile var chunks = 0L
    @Volatile var expectedSeq = 0L
    @Volatile var lost = 0L
    @Volatile var dup = 0L
    @Volatile var ooo = 0L
    @Volatile var encBytes = 0L
    @Volatile var pcmBytes = 0L
    @Volatile var firstAt = 0L
    @Volatile var lastAt = 0L
    @Volatile var maxSeq = -1L
    @Volatile var dbMax = -120.0
    @Volatile var noBinary = 0L
    @Volatile var dbInLast = Double.NaN
    @Volatile var gainLast = Double.NaN
    @Volatile var clipTotal = 0L
    private val dbRecent = ArrayDeque<Double>()
    @Volatile var requested: JSONObject? = null

    private val waiters = ConcurrentHashMap<Long, Pair<CountDownLatch, Array<JSONObject?>>>()

    // ================================================================ 上行解码

    fun onCustomCmd(key: String, data: ByteArray?) {
        rxTotal.incrementAndGet()
        rxByKey.getOrPut(key) { AtomicLong() }.incrementAndGet()
        lastRxAt = System.currentTimeMillis()
        lastRxKey = key
        if (data == null || data.isEmpty()) {
            val n = emptyPayload.incrementAndGet()
            if (n <= 5 || n % 50 == 0L) AppState.log("glass", "onCustomCmdResult key=$key 但 payload 为空（第 $n 次）——眼镜→手机的负载被剥掉了")
            return
        }
        var json: JSONObject? = null
        var bin: ByteArray? = null
        ensureCapsLib()
        val caps = try { Caps.fromBytes(data) } catch (_: Throwable) { null }
        if (caps != null) {
            try {
                for (i in 0 until caps.size()) {
                    val v = caps.at(i) ?: continue
                    when (v.type()) {
                        Caps.Value.TYPE_STRING -> {
                            val s = v.string ?: ""
                            if (json == null && s.trimStart().startsWith("{")) json = runCatching { JSONObject(s) }.getOrNull()
                        }
                        Caps.Value.TYPE_BINARY -> {
                            val b = v.binary
                            if (b != null && bin == null) bin = b.data.copyOfRange(b.offset, b.offset + b.length)
                        }
                        else -> {}
                    }
                }
            } catch (_: Throwable) {}
        }
        if (json == null) {
            val s = runCatching { String(data, Charsets.UTF_8) }.getOrNull()
            if (s != null && s.trimStart().startsWith("{")) json = runCatching { JSONObject(s) }.getOrNull()
        }
        val j = json
        if (j == null) {
            val n = rawPayload.incrementAndGet()
            lastRawHead = hex(data)
            lastRawKey = key
            if (n <= 5 || n % 50 == 0L) AppState.log("glass", "onCustomCmdResult key=$key ${data.size} 字节，解不出 JSON（caps=${caps?.size()}）head=${hex(data, 16)}")
            return
        }
        j.optString("b64", "").takeIf { it.isNotEmpty() }?.let { bin = runCatching { Base64.decode(it, Base64.DEFAULT) }.getOrNull() }
        dispatch(key, j, bin, data.size)
    }

    private fun dispatch(key: String, j: JSONObject, bin: ByteArray?, rawSize: Int) {
        val t = j.optString("t", "?")
        rxByType.getOrPut(t) { AtomicLong() }.incrementAndGet()
        j.put("_key", key).put("_at", System.currentTimeMillis())
        if (t == "rec_chunk") { runCatching { svc.recPull.onChunk(j, bin) }; return }   // 0.7.6：录像文件分块，量大，不写日志
        if (t == "cam_frame") {          // 0.7.4：预览帧块，量大，不写事件日志
            if (cam.onChunk(j, bin) && cam.seq <= 3) AppState.log("glass", "连续取帧：收到第 ${cam.seq} 帧 ${cam.latest?.jpeg?.size} 字节 " +
                "${cam.latest?.meta?.optInt("w")}x${cam.latest?.meta?.optInt("h")} why=${cam.latest?.meta?.optString("why")}")
            return
        }
        when (t) {
            "audio" -> onAudio(j, bin)
            "cam_hires" -> {
                cam.onHiresFail(j.optLong("hid", -1L), j.optString("err"))
                AppState.log("glass", "高清帧 #${j.optLong("hid")} 没取到：${j.optString("err")}")
            }
            "cam_state" -> {
                camState = j; camStateAt = System.currentTimeMillis()
                AppState.log("glass", "连续取帧 ${j.optString("state")} ${j.optString("reason")}".trim() +
                    (if (j.optString("state") == "waiting_retry") "（${j.opt("next_retry_ms")}ms 后重试，连续失败 ${j.optInt("fails_in_row")} 次）" else "") +
                    " 已传 ${j.optLong("sent")} 帧")
            }
            "hb" -> {
                hb = j; hbAt = System.currentTimeMillis()
                j.optJSONObject("cam")?.let { c -> runCatching { svc.camStaleCheck(c) } }
                val now = System.currentTimeMillis()
                if (now - hbLoggedAt > 30_000) {
                    hbLoggedAt = now
                    val a = j.optJSONObject("audio")
                    AppState.log("glass", "心跳 #${j.optLong("n")} via $key fg=${j.optBoolean("fg")} 麦权限=${j.optBoolean("perm_record")} " +
                        "眼镜收=${j.optJSONObject("link")?.optLong("rx")} 录音=${a?.optBoolean("running")}")
                }
            }
            "hello" -> {
                hello = j
                AppState.log("glass", "眼镜小程序 hello(${j.optString("why")}) via $key v${j.optString("app_ver")} SDK_INT=${j.optInt("sdk_int")} " +
                    "${j.optString("model")} 麦权限=${j.optBoolean("perm_record")}")
            }
            "probe" -> {
                probe = j
                AppState.log("glass", "收音源探测结果 via $key（${rawSize} 字节）：" + probeSummary(j))
            }
            "audio_state" -> {
                audioState = j
                complete(j)
                AppState.log("glass", "录音状态 ${j.optString("state")} 源=${j.optString("source")} ${j.optString("err")}" +
                    (if (j.has("sent")) " 已发 ${j.optLong("sent")} 失败 ${j.optLong("send_fail")} 本地丢 ${j.optLong("dropped_local")}" else ""))
            }
            "ack" -> {
                lastAck = j
                complete(j)
                AppState.log("glass", "回执 ${j.optString("cmd")} ok=${j.optBoolean("ok")} 眼镜收在 ${j.optString("rx_name")} 回在 $key ${j.optString("err")}")
            }
            "reply" -> {
                lastReply = j
                AppState.log("glass", "reply.end 回到手机了：key=$key rx_name=${j.optString("rx_name")} cmd=${j.optString("cmd")}")
            }
            "pong" -> {
                upSeen.getOrPut(key) { AtomicLong() }.incrementAndGet()
                val via = j.optString("via")
                if (via.isNotEmpty()) downSeen[via] = j.optString("rx_name")
                AppState.log("glass", "pong：下行 $via → 眼镜收在 ${j.optString("rx_name")}；上行到在 $key")
            }
            "key" -> AppState.log("glass_key", keyLine(j))
            "perm" -> {
                lastPerm = j
                AppState.log("glass", "眼镜麦克风授权结果 granted=${j.optBoolean("granted")}")
            }
            "life" -> AppState.log("glass", "眼镜小程序 ${j.optString("ev")}")
            "tts_info" -> {
                ttsInfo = j
                val a = j.optJSONObject("audio")
                AppState.log("glass", "眼镜 TTS（${j.optString("why")}）：${j.optString("init")} 默认引擎=${j.opt("engine_default")} 中文=${j.optString("zh_set")} " +
                    "引擎列表=${j.optJSONArray("engines")} 系统里的 TTS 服务=${j.optJSONArray("engines_pm")} 媒体路由=${a?.optJSONArray("route_media")} " +
                    "音量=${a?.optInt("vol_music")}/${a?.optInt("vol_music_max")}")
            }
            "say_state" -> {
                lastSayState = j
                val st = j.optString("state")
                AppState.log("glass", "眼镜朗读 ${j.optString("id")} $st ${j.optString("err")}" +
                    (if (st == "start") " 路由=${j.optJSONArray("route")} 正在播=${j.optJSONArray("playing")}" else "") +
                    (if (j.has("ms")) " 用时 ${j.optLong("ms")}ms" else ""))
                if (st != "start") completeEv("say:" + j.optString("id"), j)
            }
            "cam_probe" -> {
                if (j.optString("stage") == "done") camProbe = j
                AppState.log("glass", "摄像头探针 ${j.optString("stage")}：" + if (j.optString("stage") == "done")
                    "${j.optString("verdict")} ${j.optString("err")}".trim() + " 帧=${j.opt("frames")} fps=${j.opt("fps")} 首帧=${j.opt("first_frame_ms")}ms " +
                        "电流 ${j.opt("cur_base_ma")}→${j.opt("cur_during_ma")}mA 被抢=${j.opt("lost_camera")} 强制快门声=${j.opt("must_play_shutter_sound")}"
                else "相机 ${j.optString("camera")} 共 ${j.optInt("camera_count")} 个，取帧 ${j.optInt("secs")} 秒")
            }
            "play_prog" -> playProg.update(j)
            "play_state" -> {
                lastPlayState = j
                val st = j.optString("state")
                AppState.log("glass", "眼镜播放 ${j.optString("pid")} $st ${j.optString("err")}" +
                    (if (st == "start") " 设备=${j.opt("device")} 正在播=${j.optJSONArray("playing")}" else "") +
                    (if (j.has("ms")) " 用时 ${j.optLong("ms")}ms" else "") + (if (j.has("underruns")) " underrun=${j.optInt("underruns")}" else "") +
                    (if (st == "start" && j.optBoolean("behind")) " 排队 等了 ${j.optLong("waited_ms")}ms 段间 ${j.optLong("gap_ms")}ms" else "") +
                    (if (j.has("why")) " why=${j.optString("why")}" else ""))
                if (st != "start") completeEv("play:" + j.optString("pid"), j)
            }
            else -> AppState.log("glass", "眼镜消息 t=$t via $key：${j.toString().take(300)}")
        }
    }

    private fun keyLine(j: JSONObject): String = when (j.optString("src")) {
        // 0.5.2：末尾补 flags（0x20 = FLAG_CANCELED：系统把这一下抢去当拍照键）和 down（down_time，同一次按压的 UP 共用）
        "dispatchKeyEvent" -> "dispatchKeyEvent ${j.optString("name")}(${j.optInt("code")}) ${j.optString("action")} " +
            "repeat=${j.optInt("repeat")} scan=${j.optInt("scan")} dev=${j.optString("dev")} t=${j.optLong("event_time")}" +
            (if (j.has("flags")) " flags=${j.optInt("flags")}" else "") + (if (j.has("down_time")) " down=${j.optLong("down_time")}" else "")
        "broadcast" -> "broadcast ${j.optString("full_action")} ordered=${j.optBoolean("ordered")} aborted=${j.optBoolean("aborted")}"
        else -> "${j.optString("src")} ${j.optString("action")} x=${j.opt("x")} y=${j.opt("y")} ptrs=${j.optInt("ptrs")} " +
            "source=0x${j.optString("source_hex")} dev=${j.optString("dev")} t=${j.optLong("event_time")}"
    }

    private fun probeSummary(p: JSONObject): String {
        val sb = StringBuilder()
        sb.append("SDK_INT=").append(p.optInt("sdk_int")).append(" ").append(p.optString("model"))
            .append(" 麦权限=").append(p.optBoolean("perm_record"))
            .append(" UNPROCESSED属性=").append(p.opt("unprocessed_prop"))
        p.optJSONArray("sources")?.let { arr ->
            for (i in 0 until arr.length()) {
                val o = arr.optJSONObject(i) ?: continue
                sb.append(" | ").append(o.optString("source")).append(":").append(o.optString("init"))
                if (o.has("rms_dbfs")) sb.append(" ").append(o.optDouble("rms_dbfs")).append("dB")
                if (o.optBoolean("silenced")) sb.append(" 被静音")
            }
        }
        p.optJSONArray("rokid")?.let { arr ->
            for (i in 0 until arr.length()) {
                val o = arr.optJSONObject(i) ?: continue
                sb.append(" | ").append(o.optString("source")).append(":").append(o.optString("init"))
                    .append(" ").append(o.optLong("bytes_per_sec_est")).append("B/s")
            }
        }
        return sb.toString()
    }

    private fun onAudio(j: JSONObject, bin: ByteArray?) {
        if (bin == null) {
            val n = ++noBinary
            if (n <= 3 || n % 100 == 0L) AppState.log("glass", "音频包 seq=${j.optLong("seq")} 到了但没有二进制（第 $n 次）——试 ear start --uplink b64")
            return
        }
        synchronized(streamLock) {
            val s = j.optLong("sid", -1)
            if (s != sid) {
                // 新的一路流：清缓冲重新统计
                sid = s
                src = j.optString("src"); codec = j.optString("codec", "pcm16"); rate = j.optInt("rate", 16000)
                chunks = 0; expectedSeq = 0; lost = 0; dup = 0; ooo = 0; encBytes = 0; pcmBytes = 0; maxSeq = -1
                firstAt = System.currentTimeMillis(); dbMax = -120.0; dbRecent.clear(); noBinary = 0; clipTotal = 0
                ring.reset()
                ring.streamStartedAt = firstAt
                AppState.log("glass", "眼镜音频首包：sid=$s 源=$src $codec ${rate}Hz 块 ${bin.size} 字节 seq=${j.optLong("seq")}")
            }
            val seq = j.optLong("seq", -1)
            when {
                seq == expectedSeq -> expectedSeq = seq + 1
                seq > expectedSeq -> { lost += seq - expectedSeq; expectedSeq = seq + 1 }
                seq <= maxSeq -> dup++   // 粗略：小于期望值的都算重复/乱序
                else -> ooo++
            }
            if (seq > maxSeq) maxSeq = seq
            chunks++
            encBytes += bin.size
            val pcm = decode(codec, bin, j.optInt("n", 0))
            pcmBytes += pcm.size
            ring.add(pcm)
            lastAt = System.currentTimeMillis()
            val db = j.optDouble("db", -120.0)
            if (db > dbMax) dbMax = db
            dbInLast = j.optDouble("db_in", Double.NaN)
            gainLast = j.optDouble("g", Double.NaN)
            clipTotal += j.optLong("clip", 0)
            dbRecent.addLast(db)
            while (dbRecent.size > 50) dbRecent.removeFirst()
            if (chunks % 100 == 0L) AppState.log("glass", "眼镜音频已收 $chunks 块，丢 $lost，${statsBps()} B/s（编码后）")
        }
    }

    private fun statsBps(): Long {
        val span = lastAt - firstAt
        return if (span > 0) encBytes * 1000 / span else 0
    }

    private fun complete(j: JSONObject) {
        val c = j.optLong("cseq", -1)
        if (c < 0) return
        waiters.remove(c)?.let { (latch, box) -> box[0] = j; latch.countDown() }
    }

    // ================================================================ 下行

    private fun linkClient(s: CxrSession): ExternalAppClient? {
        var c: Class<*>? = s.javaClass
        while (c != null) {
            for (f in c.declaredFields) {
                if (ExternalAppClient::class.java.isAssignableFrom(f.type)) {
                    f.isAccessible = true
                    return f.get(s) as? ExternalAppClient
                }
            }
            c = c.superclass
        }
        return null
    }

    fun linkClientOrNull(): ExternalAppClient? = svc.session?.let { runCatching { linkClient(it) }.getOrNull() }

    /**
     * 发一条指令。返回 {ok, api, name, code...}。cmd 里自动补 cseq。
     * bin：放进 Caps 第 3 个值的二进制（下行音频块 / 探针）；quiet：不写事件日志（音频块用，免得刷屏）。
     */
    fun send(cmd: JSONObject, name: String = downName, api: String = downApi, bin: ByteArray? = null, quiet: Boolean = false): JSONObject {
        val s = svc.session ?: return JSONObject().put("ok", false).put("code", "NO_SESSION").put("message", "没有会话")
        if (!cmd.has("cseq")) cmd.put("cseq", cseq.incrementAndGet())
        val out = JSONObject().put("api", api).put("name", name).put("cseq", cmd.optLong("cseq")).put("cmd", cmd.optString("cmd"))
        try {
            ensureCapsLib()
            val caps = Caps()
            caps.write("json")
            caps.write(cmd.toString())
            if (bin != null) caps.write(bin)
            when (api) {
                "session" -> {
                    val r = s.sendCustomCmd(name, caps, ByteArray(0))
                    out.put("ok", r.isSuccess).put("code", r.code.name).put("message", r.message ?: JSONObject.NULL)
                        .put("note", "1.1.2 会话层走 sendCustomCmdStream，AIDL 结果码被 SDK 吞掉（看 /sdklog grep resultCode）")
                }
                else -> {
                    val c = linkClient(s) ?: return out.put("ok", false).put("code", "NO_LINK_CLIENT")
                        .put("message", "反射拿不到 ExternalAppClient，改用 --api session")
                    val r: Int? = if (api == "link_stream") c.sendCustomCmd(name, caps, ByteArray(0)) else c.sendCustomCmd(name, caps)
                    // r：AIDL IMediaStreamService.sendCustomCmd 的返回值；-1 = SDK 本地拒绝（会话类型不对 / 保留名）；null = RemoteException
                    out.put("ok", r != null && r >= 0).put("code", if (r == null) "REMOTE_EXCEPTION" else "AIDL_RET").put("aidl_ret", r ?: JSONObject.NULL)
                }
            }
        } catch (t: Throwable) {
            out.put("ok", false).put("code", "EXCEPTION").put("message", "${t.javaClass.simpleName}: ${t.message}")
        }
        if (out.optBoolean("ok")) txOk.incrementAndGet() else txFail.incrementAndGet()
        if (!quiet) {
            lastTx = out
            AppState.log("ear", "→眼镜 ${cmd.optString("cmd")} via $name/$api → ${out.optString("code")} ${out.opt("aidl_ret") ?: ""}")
        }
        return out
    }

    /** 发指令并等眼镜回执（ack / audio_state 带同一个 cseq）。 */
    fun sendAndWait(cmd: JSONObject, waitMs: Long, name: String = downName, api: String = downApi, bin: ByteArray? = null): JSONObject {
        val c = cseq.incrementAndGet()
        cmd.put("cseq", c)
        val latch = CountDownLatch(1)
        val box = arrayOfNulls<JSONObject>(1)
        waiters[c] = Pair(latch, box)
        val out = send(cmd, name, api, bin)
        if (!out.optBoolean("ok") || waitMs <= 0) {
            waiters.remove(c)
            return out
        }
        val got = latch.await(waitMs, TimeUnit.MILLISECONDS)
        waiters.remove(c)
        out.put("glass_reply", if (got) box[0] else JSONObject.NULL)
        if (!got) out.put("glass_reply_note", "${waitMs}ms 内眼镜没回执：下行没到，或上行回不来（看 /ear/status 的 rx_by_key 和心跳）")
        return out
    }

    // ================================================================ 状态

    fun resetStream() {
        synchronized(streamLock) {
            sid = -1; chunks = 0; lost = 0; dup = 0; ooo = 0; encBytes = 0; pcmBytes = 0; noBinary = 0
            ring.reset()
        }
    }

    fun streamJson(): JSONObject = synchronized(streamLock) {
        val span = lastAt - firstAt
        val expected = if (maxSeq >= 0) maxSeq + 1 else 0
        val recent = dbRecent.toList()
        JSONObject()
            .put("sid", sid).put("source", src ?: JSONObject.NULL).put("codec", codec).put("rate", rate)
            .put("chunks", chunks).put("lost", lost).put("dup", dup).put("out_of_order", ooo)
            .put("loss_pct", if (expected > 0) Math.round(lost * 1000.0 / expected) / 10.0 else 0.0)
            .put("enc_bytes", encBytes).put("pcm_bytes", pcmBytes)
            .put("enc_bytes_per_sec", if (span > 0) encBytes * 1000 / span else 0)
            .put("pcm_bytes_per_sec", if (span > 0) pcmBytes * 1000 / span else 0)
            .put("expected_pcm_bytes_per_sec", rate * 2)
            .put("span_ms", span).put("first_at", firstAt).put("last_at", lastAt)
            .put("since_last_ms", if (lastAt > 0) System.currentTimeMillis() - lastAt else JSONObject.NULL)
            .put("buffered_seconds", Math.round(ring.statsJson().optLong("buffered_bytes") * 10.0 / (rate * 2).coerceAtLeast(1)) / 10.0)
            .put("db_last", recent.lastOrNull() ?: JSONObject.NULL)
            .put("db_avg_recent", if (recent.isNotEmpty()) Math.round(recent.average() * 10) / 10.0 else JSONObject.NULL)
            .put("db_max", dbMax)
            .put("audio_msgs_without_binary", noBinary)
            .put("db_in_last", if (dbInLast.isNaN()) JSONObject.NULL else dbInLast)
            .put("gain_last", if (gainLast.isNaN()) JSONObject.NULL else gainLast)
            .put("clip_samples", clipTotal)
            .put("end_pos", ring.endPos()).put("oldest_pos", ring.oldestPos()).put("epoch", ring.epoch)
    }

    /** 心跳里的眼镜设备状态（电量 / 充电 / 温度 / 屏幕 / 前台 / 录音），给 /status 和 /ear/status 用；没心跳返回 null。 */
    fun glassDevJson(): JSONObject? {
        val h = hb ?: return null
        val d = h.optJSONObject("dev") ?: JSONObject()
        return JSONObject(d.toString())
            .put("fg", h.optBoolean("fg", d.optBoolean("fg")))
            .put("rec", if (h.has("rec")) h.optBoolean("rec") else h.optJSONObject("audio")?.optBoolean("running") ?: false)
            .put("app_ver", h.optString("app_ver"))
            .put("hb_n", h.optLong("n"))
            .put("hb_age_ms", System.currentTimeMillis() - hbAt)
    }

    fun statusJson(): JSONObject {
        val keys = JSONObject(); for ((k, v) in rxByKey) keys.put(k, v.get())
        val types = JSONObject(); for ((k, v) in rxByType) types.put(k, v.get())
        val down = JSONObject(); for ((k, v) in downSeen) down.put(k, v)
        val up = JSONObject(); for ((k, v) in upSeen) up.put(k, v.get())
        val h = hb
        val glass = JSONObject()
        h?.let {
            glass.put("app_ver", it.optString("app_ver")).put("sdk_int", it.optInt("sdk_int")).put("model", it.optString("model"))
                .put("perm_record", it.optBoolean("perm_record")).put("fg", it.optBoolean("fg"))
                .put("hb_n", it.optLong("n")).put("hb_age_ms", System.currentTimeMillis() - hbAt)
                .put("link", it.optJSONObject("link") ?: JSONObject.NULL)
                .put("audio", it.optJSONObject("audio") ?: JSONObject.NULL)
                .put("dev", glassDevJson() ?: JSONObject.NULL)
                .put("tts", it.optJSONObject("tts") ?: JSONObject.NULL)
                .put("play", it.optJSONObject("play") ?: JSONObject.NULL)
        }
        val p = probe
        val bundled = svc.bundledGlassApkJson()
        val outdated = h != null && bundled.has("version_code") && h.optInt("app_code", -1) in 0 until bundled.optInt("version_code")
        return JSONObject()
            .put("mode", svc.mode)
            .put("down", JSONObject().put("name", downName).put("api", downApi).put("tx_ok", txOk.get()).put("tx_fail", txFail.get())
                .put("last", lastTx ?: JSONObject.NULL))
            .put("up", JSONObject().put("rx_total", rxTotal.get()).put("rx_by_key", keys).put("rx_by_type", types)
                .put("empty_payload", emptyPayload.get()).put("raw_payload", rawPayload.get())
                .put("last_raw_key", lastRawKey ?: JSONObject.NULL).put("last_raw_head", lastRawHead ?: JSONObject.NULL)
                .put("last_rx_key", lastRxKey ?: JSONObject.NULL)
                .put("last_rx_age_ms", if (lastRxAt > 0) System.currentTimeMillis() - lastRxAt else JSONObject.NULL))
            .put("ping_matrix", JSONObject().put("down_name_to_glass_rx", down).put("up_name_pongs", up))
            .put("glass", glass)
            .put("glass_app_outdated", outdated)
            .put("bundled_apk", bundled)
            .put("probe", if (p != null) JSONObject()
                .put("sdk_int", p.optInt("sdk_int")).put("release", p.optString("release")).put("model", p.optString("model"))
                .put("perm_record", p.optBoolean("perm_record")).put("unprocessed_prop", p.opt("unprocessed_prop"))
                .put("effects", p.opt("effects")).put("mics", p.opt("mics")).put("active_recordings", p.opt("active_recordings"))
                .put("sources", p.opt("sources") ?: JSONArray()).put("rokid", p.opt("rokid") ?: JSONArray())
                .put("why", p.optString("why")) else JSONObject.NULL)
            .put("hello", hello ?: JSONObject.NULL)
            .put("audio_state", audioState ?: JSONObject.NULL)
            .put("requested", requested ?: JSONObject.NULL)
            .put("stream", streamJson())
            .put("last_ack", lastAck ?: JSONObject.NULL)
            .put("last_reply", lastReply ?: JSONObject.NULL)
            .put("perm_result", lastPerm ?: JSONObject.NULL)
            .put("tts_info", ttsInfo ?: JSONObject.NULL)
            .put("last_say", lastSayResult ?: JSONObject.NULL)
            .put("last_say_state", lastSayState ?: JSONObject.NULL)
            .put("last_play", lastPlayResult ?: JSONObject.NULL)
            .put("last_play_state", lastPlayState ?: JSONObject.NULL)
            .put("last_cfg", lastCfg ?: JSONObject.NULL)
            .put("cam_probe", camProbe ?: JSONObject.NULL)
            .put("cam", camJson())
            .put("disp", hello?.optJSONObject("disp") ?: JSONObject.NULL)
    }

    /**
     * 0.7.4 眼镜连续取帧的状态：glass = 眼镜最近一次 cam_state 整份（没有就用心跳里的精简版 hb.cam），frames = 手机这头拼帧统计。
     * glass_state 取两者里更新的那份的 state。
     */
    fun camJson(): JSONObject {
        val st = camState
        val hbCam = hb?.optJSONObject("cam")
        val useHb = hbCam != null && (st == null || hbAt > camStateAt + 1000)
        val g = if (useHb) hbCam else st
        return JSONObject()
            .put("glass_state", g?.optString("state") ?: JSONObject.NULL)
            .put("glass_reason", g?.optString("reason") ?: JSONObject.NULL)
            .put("glass", st ?: JSONObject.NULL)
            .put("glass_state_age_ms", if (camStateAt > 0) System.currentTimeMillis() - camStateAt else JSONObject.NULL)
            .put("hb", hbCam ?: JSONObject.NULL)
            .put("frames", cam.statsJson())
    }

    /** 最近 seconds 秒的 16bit PCM（按当前流的采样率），给 /ear/last 包 WAV。 */
    fun lastPcm(seconds: Double, rateOverride: Int?): Pair<ByteArray, Int> {
        val r = rateOverride ?: rate
        var n = (seconds * r * 2).toInt()
        n -= n % 2
        var pcm = ring.last(n)
        if (pcm.size % 2 != 0) pcm = pcm.copyOfRange(1, pcm.size)
        return Pair(pcm, r)
    }

    // ================================================================ 装 / 卸眼镜 APK（会话 connect 只在「没装」时上传；更新要手动）

    class AppOpResult {
        val latch = CountDownLatch(1)
        @Volatile var ok: Boolean? = null
        @Volatile var what = ""
    }

    /** 我们的回调：等待的那个结果记下来；眼镜 App 前后台 / 停止事件照转给会话原来的回调，会话照样能感知小程序退出。 */
    private fun appCbk(r: AppOpResult, op: String, prev: IGlassAppCbk?) = object : IGlassAppCbk {
        override fun onInstallAppResult(success: Boolean) { done("onInstallAppResult", success) }
        override fun onUnInstallAppResult(success: Boolean) { done("onUnInstallAppResult", success) }
        override fun onOpenAppResult(success: Boolean) {
            if (op == "start") done("onOpenAppResult", success) else AppState.log("install", "[$op] onOpenAppResult=$success")
            runCatching { prev?.onOpenAppResult(success) }
        }
        override fun onStopAppResult(success: Boolean) { AppState.log("install", "[$op] onStopAppResult=$success"); runCatching { prev?.onStopAppResult(success) } }
        override fun onGlassAppResume(resume: Boolean) { AppState.log("install", "[$op] onGlassAppResume=$resume"); runCatching { prev?.onGlassAppResume(resume) } }
        override fun onQueryAppResult(installed: Boolean) { done("onQueryAppResult", installed) }
        private fun done(what: String, v: Boolean) {
            AppState.log("install", "[$op] $what=$v")
            r.what = what; r.ok = v; r.latch.countDown()
        }
    }

    /** ExternalAppClient 里当前的眼镜 App 回调（字段 q，按类型找）。 */
    private fun currentAppCbk(c: ExternalAppClient): IGlassAppCbk? = runCatching {
        for (f in c.javaClass.declaredFields) if (f.type == IGlassAppCbk::class.java) { f.isAccessible = true; return@runCatching f.get(c) as? IGlassAppCbk }
        null
    }.getOrNull()

    /**
     * op = install | uninstall | query | start（0.5.2：再 openApp 一次，apkPath 位置传 Activity 全类名）。
     * SDK 的 appUploadAndInstall / appUninstall / appIsInstalled 都会 setCXRGlassAppCbk(传入的回调)，顶掉会话自己的回调；
     * 这里先存下原回调，期间转发前后台事件，做完再装回去。
     */
    fun appOp(op: String, apkPath: String, waitMs: Long): JSONObject {
        val c = linkClientOrNull() ?: return JSONObject().put("ok", false).put("code", "NO_LINK_CLIENT")
            .put("message", "没有 CUSTOM_APP 会话（先 /mode?type=app）或反射拿不到 ExternalAppClient")
        val r = AppOpResult()
        val prev = currentAppCbk(c)
        val cb = appCbk(r, op, prev)
        val t0 = System.currentTimeMillis()
        try {
            when (op) {
                "install" -> { AppState.log("install", "上传安装 $apkPath（${java.io.File(apkPath).length()} 字节）…"); c.appUploadAndInstall(apkPath, cb) }
                "uninstall" -> { AppState.log("install", "卸载眼镜上的 $GLASS_PKG …"); c.appUninstall(cb) }
                "start" -> { AppState.log("install", "openApp $apkPath …"); c.appStart(apkPath, cb) }
                else -> c.appIsInstalled(cb)
            }
        } catch (t: Throwable) {
            if (prev != null) runCatching { c.setCXRGlassAppCbk(prev) }
            return JSONObject().put("ok", false).put("code", "EXCEPTION").put("message", "${t.javaClass.simpleName}: ${t.message}")
        }
        val got = r.latch.await(waitMs, TimeUnit.MILLISECONDS)
        if (prev != null) runCatching { c.setCXRGlassAppCbk(prev) }
        val ms = System.currentTimeMillis() - t0
        return JSONObject().put("ok", got && r.ok == true).put("op", op).put("callback", r.what).put("result", r.ok ?: JSONObject.NULL)
            .put("elapsed_ms", ms).put("timed_out", !got).put("restored_session_cbk", prev != null)
    }
}
