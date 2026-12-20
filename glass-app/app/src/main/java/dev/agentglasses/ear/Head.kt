package dev.agentglasses.ear

import android.content.Context
import android.hardware.Sensor
import android.hardware.SensorEvent
import android.hardware.SensorEventListener
import android.hardware.SensorManager
import android.os.Handler
import android.os.HandlerThread
import android.os.SystemClock
import android.util.Log
import org.json.JSONArray
import org.json.JSONObject
import kotlin.math.abs
import kotlin.math.acos
import kotlin.math.atan2
import kotlin.math.sqrt

/**
 * 转头检测（0.3.0）：低采样率读 IMU，判「明显转头」，结果放进心跳 dev.head。
 *
 * 传感器：默认优先「游戏旋转向量」（GAME_ROTATION_VECTOR，陀螺仪 + 加速度计融合，不用磁力计，世界坐标 z 轴朝上），
 * 没有就退回陀螺仪积分。采样 40ms 一次（≈25 Hz），回调跑在单独的 HandlerThread 上，不占主线程。
 *
 * 判定（不依赖眼镜里传感器怎么装）：
 *  - 游戏旋转向量：取「窗口内任一时刻的姿态 → 现在的姿态」的相对旋转，拆成两部分：
 *    绕世界竖直轴的转角（= 偏航，左右转头）、竖直轴本身被掰歪的角度（= 俯仰，含少量侧歪），两者任一 ≥ 阈值算转头。
 *  - 陀螺仪：没有重力参考，拆不出偏航 / 俯仰，用相对旋转的总角度。
 *  - 窗口默认 1.5 秒、阈值 25°。触发后进入「转头中」，直到角速度低于 stillDps 持续 rearmMs（默认 600ms），
 *    或触发后满 maxEpisodeMs（默认 3 秒，一直在动）才重新上膛，并清空窗口 —— 一次转头只算一次（去抖）。
 *  - 转头中 last_turn_deg 会随转动继续变大（取这次转头的峰值），seq 只在触发那一刻 +1。
 *
 * 上报字段（契约，Mac 大脑按这个消费，不要改名）：
 *   {"seq", "last_turn_age_ms", "last_turn_deg", "turns_60s", "still_ms", "imu"}
 *   从没转过头：last_turn_age_ms = -1、last_turn_deg = 0.0；没有可用 IMU：imu = "none"，still_ms = -1。
 * 调试字段另放 dev.head_dbg（采样率、角速度噪声、窗口峰值、线程 CPU 时间等），不进契约。
 */
class Head(
    private val ctx: Context,
    /** 刚判定一次转头（在传感器线程上回调，调用方自己切线程）。 */
    private val onTurn: () -> Unit,
) : SensorEventListener {

    // ---- 可由手机 cfg 调整
    @Volatile var enabled = true
    @Volatile var thDeg = 25.0
    @Volatile var winMs = 1500L
    @Volatile var stillDps = 8.0
    @Volatile var rearmMs = 600L
    @Volatile var maxEpisodeMs = 3000L
    @Volatile var periodUs = 40_000
    /** auto（先游戏旋转向量，没有再陀螺仪）| grv | gyro */
    @Volatile var sensorPref = "auto"

    private val WIN_STEP_MS = 100L
    private val sm = ctx.getSystemService(Context.SENSOR_SERVICE) as SensorManager?
    private var thread: HandlerThread? = null
    @Volatile private var sensor: Sensor? = null
    /** grv | gyro | none */
    @Volatile var mode = "none"
        private set
    @Volatile private var startErr: String? = null
    /** 最近一次收到传感器事件 / 最近一次注册的时刻（elapsedRealtime）。实测：App 在后台（灭屏、onPause）时重新注册，
     *  registerListener 返回 true 但一个事件都不来；前台注册的那份进后台后照常送。所以要能看出「注册了但没数据」并回前台重注册。 */
    @Volatile private var lastSampleAt = 0L
    @Volatile private var startedAt = 0L
    @Volatile var restarts = 0
        private set

    private val lock = Any()

    // ---- 以下状态都在 lock 里改
    private class Sample(val t: Long, val q: DoubleArray)
    private val win = ArrayDeque<Sample>()
    private var qNow: DoubleArray? = null          // 当前姿态（陀螺仪模式靠积分得来）
    private var lastEvNs = 0L
    private var seq = 0L
    private var lastTurnAt = -1L                   // elapsedRealtime ms
    private var lastTurnDeg = 0.0
    private var lastTurnAxis = ""
    private val turnTimes = ArrayDeque<Long>()
    private var armed = true
    private var stillSince = -1L                   // 转头中：角速度开始低于阈值的时刻
    private var lastMoveAt = SystemClock.elapsedRealtime()
    private var speedDps = 0.0                     // 平滑后的角速度
    // 噪声 / 诊断
    private var samples = 0L
    private var rateWinStart = 0L
    private var rateWinN = 0
    private var rateHz = 0.0
    private var speedMax10s = 0.0
    private var speedMax10sPrev = 0.0
    private var speedBucketAt = 0L
    private var peakNow = 0.0                      // 当前窗口峰值（上膛时）
    private var peakMax60 = 0.0
    private var peakMax60Prev = 0.0
    private var peakBucketAt = 0L
    private var peakMaxAll = 0.0                   // 上膛状态下窗口峰值的历史最大（静置误报余量看这个）
    private var cpuStartMs = -1L
    private var cpuMs = 0L
    private var cpuWallStart = 0L
    private var accuracy = -1

    // ------------------------------------------------------------------ 启停

    fun start(): String {
        stop()
        if (!enabled) { mode = "none"; startErr = "关闭"; return "关闭" }
        val m = sm ?: run { mode = "none"; startErr = "没有 SensorManager"; return startErr!! }
        val grv = m.getDefaultSensor(Sensor.TYPE_GAME_ROTATION_VECTOR)
        val gyro = m.getDefaultSensor(Sensor.TYPE_GYROSCOPE)
        val pick: Pair<Sensor?, String> = when (sensorPref) {
            "gyro" -> gyro to "gyro"
            "grv" -> grv to "grv"
            else -> if (grv != null) grv to "grv" else gyro to "gyro"
        }
        val s = pick.first ?: run { mode = "none"; startErr = "没有 ${pick.second} 传感器"; return startErr!! }
        val ht = HandlerThread("glassear-head").apply { start() }
        startedAt = SystemClock.elapsedRealtime()
        lastSampleAt = 0L
        restarts++
        synchronized(lock) { resetLocked() }
        val ok = try { m.registerListener(this, s, periodUs, Handler(ht.looper)) } catch (t: Throwable) {
            startErr = "registerListener 异常 ${t.javaClass.simpleName}: ${t.message}"; false
        }
        if (!ok) {
            ht.quitSafely()
            mode = "none"
            if (startErr == null) startErr = "registerListener 返回 false"
            return startErr!!
        }
        thread = ht
        sensor = s
        mode = pick.second
        startErr = null
        Log.i(TAG, "head: 开始 $mode ${s.name} ${periodUs}us")
        return "ok $mode ${s.name}"
    }

    fun stop() {
        val ht = thread
        if (ht != null || sensor != null) runCatching { sm?.unregisterListener(this) }
        thread = null
        sensor = null
        mode = "none"
        ht?.quitSafely()
    }

    private fun resetLocked() {
        win.clear(); qNow = null; lastEvNs = 0L; armed = true; stillSince = -1L
        speedDps = 0.0; rateWinStart = 0L; rateWinN = 0; cpuStartMs = -1L; cpuMs = 0L
        lastMoveAt = SystemClock.elapsedRealtime()
    }

    // ------------------------------------------------------------------ 传感器回调（glassear-head 线程）

    override fun onAccuracyChanged(s: Sensor?, a: Int) { accuracy = a }

    override fun onSensorChanged(e: SensorEvent) {
        val cpu0 = SystemClock.currentThreadTimeMillis()
        lastSampleAt = SystemClock.elapsedRealtime()
        var fire = false
        synchronized(lock) {
            if (cpuStartMs < 0) { cpuStartMs = cpu0; cpuWallStart = SystemClock.elapsedRealtime() }
            fire = handleLocked(e)
            cpuMs = SystemClock.currentThreadTimeMillis() - cpuStartMs
        }
        if (fire) runCatching { onTurn() }
    }

    /** 返回 true = 这一刻判定了一次转头。 */
    private fun handleLocked(e: SensorEvent): Boolean {
        val nowMs = SystemClock.elapsedRealtime()
        val tMs = e.timestamp / 1_000_000L
        // 实测送达率（每 2 秒算一次）
        if (rateWinStart == 0L) rateWinStart = nowMs
        rateWinN++
        if (nowMs - rateWinStart >= 2000) { rateHz = rateWinN * 1000.0 / (nowMs - rateWinStart); rateWinStart = nowMs; rateWinN = 0 }
        // 抽帧：系统不管要多慢都按 50 Hz 送，游戏旋转向量是绝对姿态，丢帧无损 —— 按 periodUs 抽到约 25 Hz 再算
        if (mode == "grv" && lastEvNs > 0 && e.timestamp - lastEvNs < periodUs * 1000L * 85 / 100) return false
        val dtS = if (lastEvNs > 0) (e.timestamp - lastEvNs) / 1e9 else 0.0
        lastEvNs = e.timestamp
        samples++

        val prev = qNow
        val q: DoubleArray
        var instDps: Double
        if (mode == "gyro") {
            val wx = e.values[0].toDouble(); val wy = e.values[1].toDouble(); val wz = e.values[2].toDouble()
            instDps = Math.toDegrees(sqrt(wx * wx + wy * wy + wz * wz))
            val base = prev ?: doubleArrayOf(1.0, 0.0, 0.0, 0.0)
            if (dtS <= 0.0 || dtS > 0.25) {
                // 第一帧或断档：不积分，窗口重来
                q = base
                win.clear()
            } else {
                q = normalize(mul(base, fromRotVec(wx * dtS, wy * dtS, wz * dtS)))
            }
        } else {
            val qa = DoubleArray(4)
            val f = FloatArray(4)
            SensorManager.getQuaternionFromVector(f, e.values)   // [w, x, y, z]
            for (i in 0..3) qa[i] = f[i].toDouble()
            q = normalize(qa)
            instDps = if (prev != null && dtS > 0.0 && dtS < 0.25) angleDeg(prev, q) / dtS else 0.0
            if (prev == null || dtS <= 0.0 || dtS >= 0.25) win.clear()
        }
        qNow = q
        // 角速度平滑（指数平均，约 3 帧）
        speedDps = if (samples <= 1) instDps else speedDps * 0.6 + instDps * 0.4
        if (speedDps >= stillDps) lastMoveAt = nowMs
        // 10 秒桶：角速度最大值（静止噪声底）
        if (nowMs - speedBucketAt >= 10_000) { speedMax10sPrev = speedMax10s; speedMax10s = 0.0; speedBucketAt = nowMs }
        if (speedDps > speedMax10s) speedMax10s = speedDps

        // 窗口：只每 ~100ms 存一个姿态（判 1.5 秒内 25° 用不着更细），每帧最多比 ~16 次
        if (win.isEmpty() || tMs - win.last().t >= WIN_STEP_MS) win.addLast(Sample(tMs, q))
        while (win.isNotEmpty() && tMs - win.first().t > winMs) win.removeFirst()
        var peakYaw = 0.0
        var peakTilt = 0.0
        for (s in win) {
            if (mode == "grv") {
                val yt = yawTilt(s.q, q)
                if (yt[0] > peakYaw) peakYaw = yt[0]
                if (yt[1] > peakTilt) peakTilt = yt[1]
            } else {
                val a = angleDeg(s.q, q)
                if (a > peakYaw) peakYaw = a
            }
        }
        val peak = maxOf(peakYaw, peakTilt)
        val axis = if (mode != "grv") "total" else if (peakYaw >= peakTilt) "yaw" else "pitch"
        peakNow = peak
        if (nowMs - peakBucketAt >= 60_000) { peakMax60Prev = peakMax60; peakMax60 = 0.0; peakBucketAt = nowMs }

        if (armed) {
            if (peak > peakMax60) peakMax60 = peak
            if (peak > peakMaxAll) peakMaxAll = peak
            if (peak >= thDeg) {
                seq++
                lastTurnAt = nowMs
                lastTurnDeg = peak
                lastTurnAxis = axis
                turnTimes.addLast(nowMs)
                while (turnTimes.size > 200) turnTimes.removeFirst()
                armed = false
                stillSince = -1L
                return true
            }
        } else {
            // 转头中：峰值继续记；静下来 rearmMs 或满 maxEpisodeMs 重新上膛并清窗口
            if (peak > lastTurnDeg) { lastTurnDeg = peak; lastTurnAxis = axis }
            if (speedDps < stillDps) { if (stillSince < 0) stillSince = nowMs } else stillSince = -1L
            val settled = stillSince >= 0 && nowMs - stillSince >= rearmMs
            if (settled || nowMs - lastTurnAt >= maxEpisodeMs) {
                armed = true
                stillSince = -1L
                win.clear()
                win.addLast(Sample(tMs, q))
            }
        }
        return false
    }

    // ------------------------------------------------------------------ 上报

    /** 没数据多久了（毫秒）；刚注册 3 秒内不算。 */
    fun staleMs(): Long {
        val now = SystemClock.elapsedRealtime()
        if (mode == "none") return Long.MAX_VALUE
        return if (lastSampleAt > 0) now - lastSampleAt else maxOf(0L, now - startedAt - 3000)
    }

    /** 开着但没数据（或没起来）就重新注册。onResume 和心跳里调用（只有前台注册才有数据）。返回是否重启了。 */
    fun ensureAlive(): Boolean {
        if (!enabled) return false
        if (mode != "none" && staleMs() < 3000) return false
        start()
        return true
    }

    /** 契约字段（dev.head）。 */
    fun headJson(): JSONObject = synchronized(lock) {
        val now = SystemClock.elapsedRealtime()
        while (turnTimes.isNotEmpty() && now - turnTimes.first() > 60_000) turnTimes.removeFirst()
        val ok = mode != "none" && staleMs() < 3000
        JSONObject()
            .put("seq", seq)
            .put("last_turn_age_ms", if (lastTurnAt < 0) -1L else now - lastTurnAt)
            .put("last_turn_deg", round1(lastTurnDeg))
            .put("turns_60s", turnTimes.size)
            .put("still_ms", if (ok) now - lastMoveAt else -1L)
            .put("imu", if (ok) "ok" else "none")
    }

    /** 调试字段（dev.head_dbg）。 */
    fun dbgJson(): JSONObject = synchronized(lock) {
        JSONObject().put("mode", mode).put("sensor", sensor?.name ?: JSONObject.NULL).put("err", startErr ?: JSONObject.NULL)
            .put("rate_hz", round1(rateHz)).put("samples", samples).put("accuracy", accuracy)
            .put("speed_dps", round2(speedDps)).put("speed_max_10s", round2(maxOf(speedMax10s, speedMax10sPrev)))
            .put("win_peak_deg", round2(peakNow)).put("win_peak_max_60s", round2(maxOf(peakMax60, peakMax60Prev)))
            .put("win_peak_max_all", round2(peakMaxAll))
            .put("armed", armed).put("axis", lastTurnAxis)
            .put("cpu_ms", cpuMs).put("stale_ms", staleMs().let { if (it == Long.MAX_VALUE) -1L else it }).put("restarts", restarts)
            .put("cpu_pct", if (cpuWallStart > 0) round2(cpuMs * 100.0 / maxOf(1L, SystemClock.elapsedRealtime() - cpuWallStart)) else 0.0)
            .put("cfg", cfgJson())
    }

    fun cfgJson(): JSONObject = JSONObject().put("on", enabled).put("deg", thDeg).put("win_ms", winMs).put("still_dps", stillDps)
        .put("rearm_ms", rearmMs).put("max_episode_ms", maxEpisodeMs).put("period_us", periodUs).put("sensor", sensorPref)

    /** 手机 cfg：head(开关) head_deg head_win_ms head_still_dps head_rearm_ms head_max_episode_ms head_period_us head_sensor。返回是否要重启传感器。 */
    fun applyCfg(j: JSONObject): Boolean {
        var restart = false
        if (j.has("head")) { val v = j.optBoolean("head", true); if (v != enabled) { enabled = v; restart = true } }
        if (j.has("head_deg")) thDeg = j.optDouble("head_deg", thDeg).coerceIn(0.01, 180.0)   // 小于 1° 只用于桌上静置时验证触发链路
        if (j.has("head_win_ms")) winMs = j.optLong("head_win_ms", winMs).coerceIn(200, 10_000)
        if (j.has("head_still_dps")) stillDps = j.optDouble("head_still_dps", stillDps).coerceIn(0.5, 200.0)
        if (j.has("head_rearm_ms")) rearmMs = j.optLong("head_rearm_ms", rearmMs).coerceIn(0, 10_000)
        if (j.has("head_max_episode_ms")) maxEpisodeMs = j.optLong("head_max_episode_ms", maxEpisodeMs).coerceIn(500, 60_000)
        if (j.has("head_period_us")) {
            val v = j.optInt("head_period_us", periodUs).coerceIn(5_000, 200_000)
            if (v != periodUs) { periodUs = v; restart = true }
        }
        if (j.has("head_sensor")) {
            val v = j.optString("head_sensor", sensorPref).lowercase().takeIf { it in listOf("auto", "grv", "gyro") } ?: sensorPref
            if (v != sensorPref) { sensorPref = v; restart = true }
        }
        return restart
    }

    /** 眼镜上所有传感器（诊断用）。 */
    fun sensorsJson(): JSONArray {
        val arr = JSONArray()
        val m = sm ?: return arr
        for (s in m.getSensorList(Sensor.TYPE_ALL)) {
            arr.put(JSONObject().put("name", s.name).put("vendor", s.vendor).put("type", s.type).put("string_type", s.stringType)
                .put("ver", s.version).put("power_ma", s.power.toDouble()).put("resolution", s.resolution.toDouble())
                .put("max_range", s.maximumRange.toDouble()).put("min_delay_us", s.minDelay).put("max_delay_us", s.maxDelay)
                .put("wakeup", s.isWakeUpSensor).put("fifo_max", s.fifoMaxEventCount).put("fifo_reserved", s.fifoReservedEventCount)
                .put("reporting_mode", s.reportingMode).put("dynamic", s.isDynamicSensor))
        }
        return arr
    }

    // ------------------------------------------------------------------ 四元数小工具（[w, x, y, z]）

    private fun round1(v: Double) = Math.round(v * 10) / 10.0
    private fun round2(v: Double) = Math.round(v * 100) / 100.0

    private fun mul(a: DoubleArray, b: DoubleArray) = doubleArrayOf(
        a[0] * b[0] - a[1] * b[1] - a[2] * b[2] - a[3] * b[3],
        a[0] * b[1] + a[1] * b[0] + a[2] * b[3] - a[3] * b[2],
        a[0] * b[2] - a[1] * b[3] + a[2] * b[0] + a[3] * b[1],
        a[0] * b[3] + a[1] * b[2] - a[2] * b[1] + a[3] * b[0],
    )

    private fun conj(a: DoubleArray) = doubleArrayOf(a[0], -a[1], -a[2], -a[3])

    private fun normalize(a: DoubleArray): DoubleArray {
        val n = sqrt(a[0] * a[0] + a[1] * a[1] + a[2] * a[2] + a[3] * a[3])
        return if (n < 1e-12) doubleArrayOf(1.0, 0.0, 0.0, 0.0) else doubleArrayOf(a[0] / n, a[1] / n, a[2] / n, a[3] / n)
    }

    /** 旋转向量（弧度 × 轴）→ 四元数。 */
    private fun fromRotVec(x: Double, y: Double, z: Double): DoubleArray {
        val th = sqrt(x * x + y * y + z * z)
        if (th < 1e-12) return doubleArrayOf(1.0, 0.0, 0.0, 0.0)
        val s = Math.sin(th / 2) / th
        return doubleArrayOf(Math.cos(th / 2), x * s, y * s, z * s)
    }

    /** 两个姿态之间的总转角（度）。 */
    private fun angleDeg(a: DoubleArray, b: DoubleArray): Double {
        val d = abs(a[0] * b[0] + a[1] * b[1] + a[2] * b[2] + a[3] * b[3]).coerceAtMost(1.0)
        return Math.toDegrees(2 * acos(d))
    }

    /**
     * 世界坐标下从姿态 a 到 b 的相对旋转 r = b ⊗ a⁻¹，按世界竖直轴 z 做 swing-twist 分解：
     * [0] = 绕竖直轴的转角（偏航），[1] = 竖直轴被掰歪的角度（俯仰 / 侧歪），单位度，都取绝对值。
     */
    private fun yawTilt(a: DoubleArray, b: DoubleArray): DoubleArray {
        val r = mul(b, conj(a))
        val w = r[0]; val z = r[3]
        val tn = sqrt(w * w + z * z)
        if (tn < 1e-9) return doubleArrayOf(0.0, 180.0)
        var yaw = Math.toDegrees(2 * atan2(z, w))
        while (yaw > 180) yaw -= 360
        while (yaw < -180) yaw += 360
        val twist = doubleArrayOf(w / tn, 0.0, 0.0, z / tn)
        val swing = mul(r, conj(twist))
        val tilt = Math.toDegrees(2 * acos(abs(swing[0]).coerceAtMost(1.0)))
        return doubleArrayOf(abs(yaw), tilt)
    }
}
