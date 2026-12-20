package dev.agentglasses.ear

import android.content.Context
import android.content.pm.PackageManager
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioRecord
import android.media.MediaRecorder
import android.media.audiofx.AcousticEchoCanceler
import android.media.audiofx.AutomaticGainControl
import android.media.audiofx.NoiseSuppressor
import android.os.Build
import android.os.SystemClock
import android.util.Log
import com.rokid.cxr.CXRServiceBridge
import org.json.JSONArray
import org.json.JSONObject
import java.util.concurrent.ArrayBlockingQueue
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicLong

/**
 * 眼镜端收音：
 *  1) probe()：安卓 AudioRecord 各收音源逐个初始化 + 录 0.4 秒测电平；再试 Rokid 自己的 openAudioRecord（可关降噪 / 波束 / AEC）。
 *  2) start(cfg)：按指定源录音，按 chunk_ms 切块、编码，经 Link 回传手机（带序号 seq，手机统计丢包和速率）。
 *
 * 收音源名字：
 *  安卓：UNPROCESSED MIC CAMCORDER VOICE_RECOGNITION VOICE_COMMUNICATION DEFAULT VOICE_PERFORMANCE
 *  Rokid（CXRServiceBridge.openAudioRecord，AudioRecordParam(denoiseMode, rokidDtlnAEC, rokidBF)）：
 *    ROKID_RAW = 降噪 0 / AEC 关 / 波束 关；ROKID_BF = 只开波束；ROKID_DEFAULT = SDK 默认参数（null）；
 *    ROKID 可配 rk_denoise / rk_aec / rk_bf / rk_a / rk_b（前两个 int 参数的含义 SDK 没写，字节码里和 startAudioStream 的
 *    (codec?, ?) 同位，默认 rk_a=1 rk_b=0，现场可调）。
 *
 * 软件增益（0.2.0）：实测 MIC 源佩戴者说话约 -37 dBFS、半米外放约 -50 dBFS，不放大 whisper 会胡编。
 *  - 固定增益 gain（默认 8.0 ≈ +18 dB）；或 agc=true：跟随每块 RMS 的峰值包络（快升慢降），把它拉到 agc_target（默认 -20 dBFS），
 *    增益范围 1..agc_max（默认 30），增益往下立即收、往上每块最多 +1 dB（不抽风）
 *  - 削波保护：放大后超过 0.73 满幅的样本走软限幅（tanh 压到满幅以内，不硬切）；本来会超出满幅的样本计入削波计数
 *  - 回传给手机的 PCM 和上报的电平 db 都是放大后的；db_in 是放大前的
 */
class Ear(
    private val ctx: Context,
    private val link: Link,
    private val bridgeProvider: () -> CXRServiceBridge?,
    private val onUi: (String) -> Unit,
) {
    companion object {
        val ANDROID_SOURCES: LinkedHashMap<String, Int> = linkedMapOf(
            "UNPROCESSED" to MediaRecorder.AudioSource.UNPROCESSED,
            "MIC" to MediaRecorder.AudioSource.MIC,
            "CAMCORDER" to MediaRecorder.AudioSource.CAMCORDER,
            "VOICE_RECOGNITION" to MediaRecorder.AudioSource.VOICE_RECOGNITION,
            "VOICE_COMMUNICATION" to MediaRecorder.AudioSource.VOICE_COMMUNICATION,
            "DEFAULT" to MediaRecorder.AudioSource.DEFAULT,
            "VOICE_PERFORMANCE" to 10, // API 29
        )
        val ROKID_SOURCES = listOf("ROKID_RAW", "ROKID_BF", "ROKID_DEFAULT", "ROKID")
    }

    private val lock = Any()
    @Volatile private var job: Job? = null

    // ------------------------------------------------------------------ 软件增益（cfg / audio_start 可改，跨录音保留）
    @Volatile var gain = 8.0
    @Volatile var agc = false
    @Volatile var agcTarget = -20.0
    @Volatile var agcMax = 30.0

    /** 从 cfg / audio_start 里取 gain / agc / agc_target / agc_max；返回有没有改。 */
    fun applyGainCfg(cfg: JSONObject): Boolean {
        var changed = false
        if (cfg.has("gain")) { gain = cfg.optDouble("gain", gain).let { if (it.isNaN()) gain else it }.coerceIn(0.1, 100.0); changed = true }
        if (cfg.has("agc")) { agc = cfg.optBoolean("agc", agc); changed = true }
        if (cfg.has("agc_target")) { agcTarget = cfg.optDouble("agc_target", agcTarget).let { if (it.isNaN()) agcTarget else it }.coerceIn(-40.0, -6.0); changed = true }
        if (cfg.has("agc_max")) { agcMax = cfg.optDouble("agc_max", agcMax).let { if (it.isNaN()) agcMax else it }.coerceIn(1.0, 100.0); changed = true }
        return changed
    }

    fun gainJson(): JSONObject = JSONObject().put("gain", gain).put("agc", agc).put("agc_target", agcTarget).put("agc_max", agcMax)
    private val sid = AtomicLong(0)

    fun hasPerm(): Boolean =
        ctx.checkSelfPermission(android.Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED

    // ------------------------------------------------------------------ 探测

    /** 环境信息 + 各收音源试初始化。阻塞 3~5 秒，在后台线程调。录音进行中时跳过录音源试探。 */
    fun probe(includeRokid: Boolean = true): JSONObject {
        val o = JSONObject().put("t", "probe")
        o.put("sdk_int", Build.VERSION.SDK_INT)
            .put("release", Build.VERSION.RELEASE)
            .put("model", Build.MODEL)
            .put("manufacturer", Build.MANUFACTURER)
            .put("device", Build.DEVICE)
            .put("product", Build.PRODUCT)
            .put("display", Build.DISPLAY)
            .put("abis", JSONArray(Build.SUPPORTED_ABIS.toList()))
            .put("perm_record", hasPerm())
        val am = ctx.getSystemService(Context.AUDIO_SERVICE) as AudioManager
        o.put("unprocessed_prop", am.getProperty(AudioManager.PROPERTY_SUPPORT_AUDIO_SOURCE_UNPROCESSED) ?: JSONObject.NULL)
        o.put("native_rate", am.getProperty(AudioManager.PROPERTY_OUTPUT_SAMPLE_RATE) ?: JSONObject.NULL)
        o.put("effects", JSONObject()
            .put("aec", runCatching { AcousticEchoCanceler.isAvailable() }.getOrDefault(false))
            .put("ns", runCatching { NoiseSuppressor.isAvailable() }.getOrDefault(false))
            .put("agc", runCatching { AutomaticGainControl.isAvailable() }.getOrDefault(false)))
        o.put("mics", runCatching {
            val arr = JSONArray()
            for (m in am.microphones) {
                arr.put(JSONObject()
                    .put("desc", m.description).put("id", m.id).put("type", m.type)
                    .put("addr", m.address).put("location", m.location)
                    .put("dir", m.directionality)
                    .put("pos", m.position?.let { "${it.x},${it.y},${it.z}" } ?: JSONObject.NULL))
            }
            arr
        }.getOrElse { JSONArray().put("err: ${it.javaClass.simpleName}: ${it.message}") })
        o.put("active_recordings", activeRecordings(am))
        if (job != null) {
            o.put("sources", JSONArray().put("skipped: 正在录音，先 audio_stop 再 probe"))
            return o
        }
        val arr = JSONArray()
        for ((name, src) in ANDROID_SOURCES) {
            if (src == 10 && Build.VERSION.SDK_INT < 29) {
                arr.put(JSONObject().put("source", name).put("init", "skip(API<29)"))
                continue
            }
            arr.put(probeOne(name, src, 16000, am))
            onUi("探测 $name 完成")
        }
        o.put("sources", arr)
        if (includeRokid) {
            val rk = JSONArray()
            rk.put(probeRokid("ROKID_RAW", RokidParam(1, 0, 0, false, false)))
            rk.put(probeRokid("ROKID_DEFAULT", null))
            o.put("rokid", rk)
        }
        return o
    }

    private fun activeRecordings(am: AudioManager): JSONArray = runCatching {
        val arr = JSONArray()
        for (c in am.activeRecordingConfigurations) {
            val j = JSONObject()
                .put("source", c.clientAudioSource)
                .put("session", c.clientAudioSessionId)
                .put("rate", c.format.sampleRate)
                .put("device", c.audioDevice?.let { "${it.productName} type=${it.type}" } ?: JSONObject.NULL)
            if (Build.VERSION.SDK_INT >= 29) j.put("silenced", c.isClientSilenced)
            arr.put(j)
        }
        arr
    }.getOrElse { JSONArray().put("err: ${it.javaClass.simpleName}: ${it.message}") }

    private fun probeOne(name: String, src: Int, rate: Int, am: AudioManager): JSONObject {
        val o = JSONObject().put("source", name).put("id", src)
        val minBuf = AudioRecord.getMinBufferSize(rate, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT)
        o.put("min_buf", minBuf)
        var rec: AudioRecord? = null
        try {
            rec = AudioRecord(src, rate, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT, maxOf(minBuf, rate * 2 / 2))
            val st = rec.state
            if (st != AudioRecord.STATE_INITIALIZED) {
                o.put("init", "fail").put("state", st)
                return o
            }
            o.put("init", "ok")
            rec.startRecording()
            o.put("recording_state", rec.recordingState)
            val buf = ByteArray(rate / 10 * 2)
            val acc = java.io.ByteArrayOutputStream()
            var err = 0
            val t0 = SystemClock.elapsedRealtime()
            while (SystemClock.elapsedRealtime() - t0 < 450) {
                val n = rec.read(buf, 0, buf.size)
                if (n < 0) { err = n; break }
                if (n == 0) { Thread.sleep(5); continue }
                acc.write(buf, 0, n)
            }
            val pcm = acc.toByteArray()
            // 去掉开头 50ms（启动瞬态）
            val skip = minOf(pcm.size, rate * 2 / 20)
            val body = pcm.copyOfRange(skip, pcm.size)
            val (rms, peak) = Codec.levels(body, body.size)
            o.put("read_bytes", pcm.size).put("read_err", err).put("rms_dbfs", rms).put("peak_dbfs", peak)
                .put("all_zero", peak <= -120.0)
            if (Build.VERSION.SDK_INT >= 29) {
                runCatching { rec.activeRecordingConfiguration?.let { o.put("silenced", it.isClientSilenced) } }
            }
            runCatching { rec.routedDevice?.let { o.put("device", "${it.productName} type=${it.type} id=${it.id}") } }
            o.put("others_recording", activeRecordings(am).length())
            rec.stop()
        } catch (t: Throwable) {
            o.put("init", "exception").put("error", "${t.javaClass.simpleName}: ${t.message}")
        } finally {
            runCatching { rec?.release() }
        }
        return o
    }

    class RokidParam(val a: Int, val b: Int, val denoise: Int, val aec: Boolean, val bf: Boolean)

    private fun rokidParamFor(name: String, cfg: JSONObject?): RokidParam? {
        val a = cfg?.optInt("rk_a", 1) ?: 1
        val b = cfg?.optInt("rk_b", 0) ?: 0
        return when (name) {
            "ROKID_RAW" -> RokidParam(a, b, 0, false, false)
            "ROKID_BF" -> RokidParam(a, b, 0, false, true)
            "ROKID_DEFAULT" -> null
            else -> RokidParam(a, b, cfg?.optInt("rk_denoise", 0) ?: 0, cfg?.optBoolean("rk_aec", false) ?: false, cfg?.optBoolean("rk_bf", false) ?: false)
        }
    }

    private fun bridgeParam(p: RokidParam?): CXRServiceBridge.AudioRecordParam? =
        p?.let { CXRServiceBridge.AudioRecordParam(it.denoise, it.aec, it.bf) }

    /** Rokid 自己的录音接口试 0.8 秒：看 onStart(a,b) 回什么、数据有多少字节/秒、电平多少。 */
    private fun probeRokid(name: String, p: RokidParam?): JSONObject {
        val o = JSONObject().put("source", name)
        if (p != null) o.put("rk_a", p.a).put("rk_b", p.b).put("denoise", p.denoise).put("aec", p.aec).put("bf", p.bf)
        val b = bridgeProvider() ?: return o.put("init", "no bridge")
        val started = CountDownLatch(1)
        val acc = java.io.ByteArrayOutputStream()
        var startArgs = ""
        var stopped = false
        var cbCount = 0
        val cb = object : CXRServiceBridge.AudioRecordCallback {
            override fun onStart(x: Int, y: Int) { startArgs = "$x,$y"; started.countDown() }
            override fun onData(data: ByteArray?, len: Int) {
                if (data != null) synchronized(acc) { acc.write(data, 0, minOf(len, data.size)); cbCount++ }
            }
            override fun onStop() { stopped = true }
        }
        try {
            b.openAudioRecord(p?.a ?: 1, p?.b ?: 0, bridgeParam(p), cb)
            val t0 = SystemClock.elapsedRealtime()
            val gotStart = started.await(1500, TimeUnit.MILLISECONDS)
            o.put("on_start", if (gotStart) startArgs else "1.5 秒内没回 onStart")
            Thread.sleep(800)
            val ms = SystemClock.elapsedRealtime() - t0
            b.closeAudioRecord(cb)
            val bytes = synchronized(acc) { acc.toByteArray() }
            val (rms, peak) = Codec.levels(bytes, bytes.size - bytes.size % 2)
            o.put("init", if (bytes.isNotEmpty()) "ok" else if (gotStart) "started_no_data" else "no_response")
                .put("bytes", bytes.size).put("callbacks", cbCount).put("window_ms", ms)
                .put("bytes_per_sec_est", if (ms > 0) bytes.size * 1000L / ms else 0)
                .put("rms_dbfs_if_pcm16", rms).put("peak_dbfs_if_pcm16", peak).put("on_stop", stopped)
        } catch (t: Throwable) {
            o.put("init", "exception").put("error", "${t.javaClass.simpleName}: ${t.message}")
            runCatching { b.closeAudioRecord(cb) }
        }
        return o
    }

    // ------------------------------------------------------------------ 录音回传

    fun isRunning() = job != null

    /** cfg: source, chunk_ms(100), codec(pcm16|ulaw|adpcm), rate(16000), queue(50), rk_* 。返回 audio_state JSON。 */
    fun start(cfg: JSONObject): JSONObject {
        synchronized(lock) {
            job?.let { stopLocked("restart") }
            applyGainCfg(cfg)
            val src = cfg.optString("source", "MIC").uppercase()
            val rate = cfg.optInt("rate", 16000).coerceIn(8000, 48000)
            val chunkMs = cfg.optInt("chunk_ms", 100).coerceIn(10, 2000)
            val codec = cfg.optString("codec", "pcm16").lowercase().let { if (it in Codec.NAMES) it else "pcm16" }
            val qcap = cfg.optInt("queue", 50).coerceIn(2, 1000)
            val isRokid = src.startsWith("ROKID")
            if (!isRokid && !ANDROID_SOURCES.containsKey(src)) {
                return JSONObject().put("t", "audio_state").put("state", "error").put("err", "未知收音源 $src")
                    .put("known", JSONArray(ANDROID_SOURCES.keys.toList() + ROKID_SOURCES))
            }
            val j = Job(sid.incrementAndGet(), src, rate, chunkMs, codec, qcap, isRokid, cfg)
            val err = j.begin()
            val st = JSONObject().put("t", "audio_state").put("sid", j.sid).put("source", src).put("rate", rate)
                .put("chunk_ms", chunkMs).put("chunk_bytes", j.chunkBytes).put("codec", codec).put("uplink", link.uplink)
                .put("up", link.upName).put("perm_record", hasPerm()).put("gain_cfg", gainJson())
            if (err != null) {
                st.put("state", "error").put("err", err)
                return st
            }
            job = j
            st.put("state", "started")
            return st
        }
    }

    fun stop(why: String): JSONObject {
        synchronized(lock) { return stopLocked(why) }
    }

    private fun stopLocked(why: String): JSONObject {
        val j = job ?: return JSONObject().put("t", "audio_state").put("state", "idle").put("why", why)
        job = null
        j.end()
        return j.stats().put("t", "audio_state").put("state", "stopped").put("why", why)
    }

    fun statsJson(): JSONObject = job?.stats()?.put("running", true) ?: JSONObject().put("running", false).put("gain_cfg", gainJson())

    /** 一次录音任务：采集线程（或 Rokid 回调）→ 队列 → 发送线程。 */
    private inner class Job(
        val sid: Long, val src: String, val rate: Int, val chunkMs: Int, val codec: String, qcap: Int,
        val isRokid: Boolean, val cfg: JSONObject,
    ) {
        val chunkBytes = rate * 2 * chunkMs / 1000
        private val q = ArrayBlockingQueue<Chunk>(qcap)
        @Volatile private var running = true
        private var rec: AudioRecord? = null
        private var capThread: Thread? = null
        private var sendThread: Thread? = null
        private var rkCb: CXRServiceBridge.AudioRecordCallback? = null
        private var seq = 0L
        private val pend = ByteArray(chunkBytes)
        private var pendLen = 0

        // 统计
        val startedAt = System.currentTimeMillis()
        val captured = AtomicLong()
        val capturedBytes = AtomicLong()
        val dropped = AtomicLong()
        val sent = AtomicLong()
        val sendFail = AtomicLong()
        val sentBytes = AtomicLong()
        @Volatile var lastRet = 0
        @Volatile var readErr = 0
        @Volatile var lastDb = -120.0
        @Volatile var maxDb = -120.0
        @Volatile var rkStart = ""
        @Volatile var firstSendAt = 0L
        @Volatile var lastSendAt = 0L
        // 增益
        private var env = 0.0          // AGC：RMS 峰值包络（线性满幅 32768）
        private var g = 1.0            // 当前实际增益
        @Volatile var gNow = 1.0
        @Volatile var lastDbIn = -120.0
        val clipSamples = AtomicLong()
        val clipChunks = AtomicLong()
        val totalSamples = AtomicLong()
        @Volatile var gMin = Double.MAX_VALUE
        @Volatile var gMax = 0.0

        /** 原地放大一块 16bit PCM（发送线程里调，单线程）。返回本块削波样本数。 */
        fun amplify(pcm: ByteArray): Int {
            val n = pcm.size / 2
            if (n == 0) return 0
            var sum = 0.0
            for (i in 0 until n) {
                val s = ((pcm[2 * i + 1].toInt() shl 8) or (pcm[2 * i].toInt() and 0xff)).toShort().toInt()
                sum += s.toDouble() * s
            }
            val rms = Math.sqrt(sum / n)
            lastDbIn = if (rms < 1e-9) -120.0 else Math.round(20 * Math.log10(rms / 32768.0) * 10) / 10.0
            if (agc) {
                // 包络：快升（新块更响就立刻跟上），慢降（每 100ms ×0.93 ≈ 每秒 -6 dB）
                val rel = Math.pow(0.93, chunkMs / 100.0)
                env = maxOf(rms, env * rel)
                val target = 32768.0 * Math.pow(10.0, agcTarget / 20.0)
                val want = (target / maxOf(env, 1.0)).coerceIn(1.0, agcMax)
                val up = Math.pow(10.0, 1.0 / 20.0 * (chunkMs / 100.0))   // 往上每 100ms 最多 +1 dB
                g = if (want < g) want else minOf(want, g * up)
            } else {
                g = gain
            }
            gNow = g
            if (g < gMin) gMin = g
            if (g > gMax) gMax = g
            if (g == 1.0) { totalSamples.addAndGet(n.toLong()); return 0 }
            val knee = 24000.0             // ≈ -2.7 dBFS 以上开始软限幅
            val room = 32767.0 - knee
            var clip = 0
            for (i in 0 until n) {
                val s = ((pcm[2 * i + 1].toInt() shl 8) or (pcm[2 * i].toInt() and 0xff)).toShort().toInt()
                var y = s * g
                val a = Math.abs(y)
                if (a > 32767.0) clip++
                if (a > knee) {
                    val lim = knee + room * Math.tanh((a - knee) / room)
                    y = if (y < 0) -lim else lim
                }
                val v = Math.round(y).toInt().coerceIn(-32768, 32767)
                pcm[2 * i] = (v and 0xff).toByte(); pcm[2 * i + 1] = ((v shr 8) and 0xff).toByte()
            }
            totalSamples.addAndGet(n.toLong())
            if (clip > 0) { clipSamples.addAndGet(clip.toLong()); clipChunks.incrementAndGet() }
            return clip
        }

        inner class Chunk(val seq: Long, val pcm: ByteArray, val ts: Long)

        fun begin(): String? {
            if (isRokid) {
                val b = bridgeProvider() ?: return "没有 CXRServiceBridge"
                val p = rokidParamFor(src, cfg)
                val cb = object : CXRServiceBridge.AudioRecordCallback {
                    override fun onStart(x: Int, y: Int) { rkStart = "$x,$y"; onUi("Rokid 录音 onStart($x,$y)") }
                    override fun onData(data: ByteArray?, len: Int) { if (data != null) feed(data, minOf(len, data.size)) }
                    override fun onStop() { onUi("Rokid 录音 onStop") }
                }
                rkCb = cb
                try {
                    b.openAudioRecord(p?.a ?: 1, p?.b ?: 0, bridgeParam(p), cb)
                } catch (t: Throwable) {
                    return "openAudioRecord 异常 ${t.javaClass.simpleName}: ${t.message}"
                }
            } else {
                if (!hasPerm()) return "没有 RECORD_AUDIO 权限"
                val id = ANDROID_SOURCES[src]!!
                val minBuf = AudioRecord.getMinBufferSize(rate, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT)
                val r = try {
                    AudioRecord(id, rate, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT, maxOf(minBuf, chunkBytes * 4))
                } catch (t: Throwable) {
                    return "AudioRecord 构造异常 ${t.javaClass.simpleName}: ${t.message}"
                }
                if (r.state != AudioRecord.STATE_INITIALIZED) {
                    r.release()
                    return "AudioRecord 初始化失败 state=${r.state}（源 $src / ${rate}Hz）"
                }
                try { r.startRecording() } catch (t: Throwable) {
                    r.release(); return "startRecording 异常 ${t.javaClass.simpleName}: ${t.message}"
                }
                rec = r
                capThread = Thread({
                    android.os.Process.setThreadPriority(android.os.Process.THREAD_PRIORITY_URGENT_AUDIO)
                    val buf = ByteArray(chunkBytes)
                    while (running) {
                        var off = 0
                        while (running && off < chunkBytes) {
                            val n = try { r.read(buf, off, chunkBytes - off) } catch (t: Throwable) { -999 }
                            if (n < 0) { readErr = n; running = false; break }
                            off += n
                        }
                        if (off == chunkBytes) enqueue(buf.copyOf())
                    }
                }, "ear-cap").apply { start() }
            }
            sendThread = Thread({ sendLoop() }, "ear-send").apply { start() }
            return null
        }

        /** Rokid 回调来的数据长度不定，攒成固定块。 */
        private fun feed(data: ByteArray, len: Int) {
            var off = 0
            synchronized(pend) {
                while (off < len) {
                    val n = minOf(len - off, chunkBytes - pendLen)
                    System.arraycopy(data, off, pend, pendLen, n)
                    pendLen += n; off += n
                    if (pendLen == chunkBytes) { enqueue(pend.copyOf()); pendLen = 0 }
                }
            }
        }

        private fun enqueue(pcm: ByteArray) {
            if (!running) return
            val c = Chunk(seq++, pcm, System.currentTimeMillis())
            Taps.mic(pcm, pcm.size, rate, c.ts)   // 声音旁路（录像）
            captured.incrementAndGet()
            capturedBytes.addAndGet(pcm.size.toLong())
            while (!q.offer(c)) {
                q.poll()?.let { dropped.incrementAndGet() }
            }
        }

        private fun sendLoop() {
            while (running || q.isNotEmpty()) {
                val c = try { q.poll(200, TimeUnit.MILLISECONDS) } catch (_: InterruptedException) { null } ?: continue
                val clip = try { amplify(c.pcm) } catch (t: Throwable) { Log.e(TAG, "amplify 异常", t); 0 }
                val (rms, peak) = Codec.levels(c.pcm, c.pcm.size)
                lastDb = rms
                if (rms > maxDb) maxDb = rms
                val enc = Codec.encode(codec, c.pcm, c.pcm.size)
                val j = JSONObject().put("t", "audio").put("sid", sid).put("seq", c.seq).put("ts", c.ts)
                    .put("src", src).put("codec", codec).put("rate", rate).put("n", c.pcm.size / 2)
                    .put("db", rms).put("pk", peak).put("q", q.size).put("db_in", lastDbIn)
                    .put("g", Math.round(gNow * 100) / 100.0).put("clip", clip)
                val r = link.send(j, enc)
                lastRet = r
                val now = System.currentTimeMillis()
                if (firstSendAt == 0L) firstSendAt = now
                lastSendAt = now
                if (r == 0) { sent.incrementAndGet(); sentBytes.addAndGet(enc.size.toLong()) } else sendFail.incrementAndGet()
            }
        }

        fun end() {
            running = false
            rkCb?.let { cb -> runCatching { bridgeProvider()?.closeAudioRecord(cb) } }
            rec?.let { r -> runCatching { r.stop() }; runCatching { r.release() } }
            capThread?.let { runCatching { it.join(500) } }
            sendThread?.let { runCatching { it.join(1500) } }
        }

        fun stats(): JSONObject {
            val span = (if (lastSendAt > 0) lastSendAt else System.currentTimeMillis()) - (if (firstSendAt > 0) firstSendAt else startedAt)
            val elapsed = System.currentTimeMillis() - startedAt
            return JSONObject().put("sid", sid).put("source", src).put("rate", rate).put("codec", codec)
                .put("chunk_ms", chunkMs).put("chunk_bytes", chunkBytes)
                .put("elapsed_ms", elapsed)
                .put("captured", captured.get())
                .put("captured_bps", if (elapsed > 0) capturedBytes.get() * 1000 / elapsed else 0)
                .put("sent", sent.get()).put("send_fail", sendFail.get()).put("last_ret", lastRet)
                .put("dropped_local", dropped.get()).put("queue", q.size)
                .put("sent_bytes", sentBytes.get())
                .put("sent_bps", if (span > 0) sentBytes.get() * 1000 / span else 0)
                .put("read_err", readErr).put("db", lastDb).put("db_max", maxDb)
                .put("rk_start", rkStart)
                .put("db_in", lastDbIn)
                .put("gain_now", Math.round(gNow * 100) / 100.0)
                .put("gain_min", if (gMin == Double.MAX_VALUE) JSONObject.NULL else Math.round(gMin * 100) / 100.0)
                .put("gain_max_used", Math.round(gMax * 100) / 100.0)
                .put("clip_samples", clipSamples.get()).put("clip_chunks", clipChunks.get())
                .put("clip_pct", if (totalSamples.get() > 0) Math.round(clipSamples.get() * 100000.0 / totalSamples.get()) / 1000.0 else 0.0)
                .put("gain_cfg", gainJson())
        }
    }

    init {
        Log.i(TAG, "Ear ready, perm=${hasPerm()}")
    }
}
