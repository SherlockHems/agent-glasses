package dev.agentglasses.phone

import android.Manifest
import android.annotation.SuppressLint
import android.content.Context
import android.content.pm.PackageManager
import android.location.Address
import android.location.Geocoder
import android.location.Location
import android.location.LocationManager
import android.os.Build
import android.os.CancellationSignal
import android.os.SystemClock
import org.json.JSONArray
import org.json.JSONObject
import java.util.Locale
import java.util.concurrent.CountDownLatch
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicReference

/**
 * 0.7.1 手机定位（GET /location）：只用系统 LocationManager，不引 Google Play 服务（国内机型大多没有）。
 *  1. 没权限 / 定位开关关着 → 立刻回 ok=false + err，不崩
 *  2. 先看系统里现成的最近位置（gps / network / fused / passive），有够新的（≤ max_age_s）挑精度最好的直接回（how=last）
 *  3. 不够新：每个开着的源（gps / network / fused）各要一次 getCurrentLocation，谁先到用谁（how=fresh）；
 *     timeout_ms 内都没到 → ok=false err=TIMEOUT，带上手里最新的旧位置 stale
 *  4. addr：系统 Geocoder 尽力反查（国内机型常没有后端，查不到就不带，不算错）；按坐标约 100 米一格缓存，免得走一步查一次
 * 后台（灭屏 / App 不在前台）能定位靠前台服务带 location 类型（GlassService.refreshFgsLocation），不申请后台定位权限。
 * 方法会阻塞（最多 timeout_ms + geo_ms），在 NanoHTTPD 的请求线程里调。
 */
class PhoneLocation(private val ctx: Context) {

    private val lm: LocationManager? = ctx.getSystemService(Context.LOCATION_SERVICE) as? LocationManager
    private val exec = Executors.newCachedThreadPool { r -> Thread(r, "glass-loc").apply { isDaemon = true } }
    private val geoCache = object : LinkedHashMap<String, Pair<String, JSONObject>>(32, 0.75f, true) {
        override fun removeEldestEntry(eldest: MutableMap.MutableEntry<String, Pair<String, JSONObject>>?) = size > 64
    }
    @Volatile private var last: JSONObject? = null       // 最近一次 /location 的摘要（/status 里看）
    private val queries = AtomicInteger(0)

    fun hasFine(): Boolean = ctx.checkSelfPermission(Manifest.permission.ACCESS_FINE_LOCATION) == PackageManager.PERMISSION_GRANTED
    fun hasCoarse(): Boolean = ctx.checkSelfPermission(Manifest.permission.ACCESS_COARSE_LOCATION) == PackageManager.PERMISSION_GRANTED
    fun hasAny(): Boolean = hasFine() || hasCoarse()
    fun enabled(): Boolean = runCatching { lm?.isLocationEnabled == true }.getOrDefault(false)
    private fun enabledProviders(): List<String> = runCatching { lm?.getProviders(true) ?: emptyList() }.getOrDefault(emptyList())

    /** 主动请求用哪些源：开着的 gps / network / fused；只有粗略权限时不用 gps（系统会拒）。 */
    private fun requestProviders(): List<String> {
        val on = enabledProviders()
        val want = mutableListOf<String>()
        if (hasFine() && LocationManager.GPS_PROVIDER in on) want += LocationManager.GPS_PROVIDER
        if (LocationManager.NETWORK_PROVIDER in on) want += LocationManager.NETWORK_PROVIDER
        if (LocationManager.FUSED_PROVIDER in on) want += LocationManager.FUSED_PROVIDER
        return want
    }

    /** /status 的 location 小节：权限、开关、可用源、前台服务有没有 location 类型、有没有 Geocoder、最近一次结果摘要。 */
    fun statusJson(fgsLocation: Boolean): JSONObject = JSONObject()
        .put("perm_fine", hasFine())
        .put("perm_coarse", hasCoarse())
        .put("enabled", enabled())
        .put("providers", JSONArray(enabledProviders()))
        .put("fgs_location", fgsLocation)
        .put("geocoder", runCatching { Geocoder.isPresent() }.getOrDefault(false))
        .put("queries", queries.get())
        .put("last", last ?: JSONObject.NULL)
        .put("hint", when {
            !hasAny() -> "没有定位权限：adb shell pm grant dev.agentglasses.phone android.permission.ACCESS_FINE_LOCATION（和 ACCESS_COARSE_LOCATION），或打开 App 点允许"
            !enabled() -> "手机定位开关关着（下拉菜单 / 设置 → 位置信息）"
            !fgsLocation -> "权限有了，但前台服务还没带 location 类型：把 GlassPhone 切到前台一次（打开 App）即可，否则灭屏后可能定不到"
            else -> "正常"
        })

    private fun toFix(l: Location): LocLogic.Fix {
        val ageMs = (SystemClock.elapsedRealtimeNanos() - l.elapsedRealtimeNanos) / 1_000_000L
        return LocLogic.Fix(
            lat = l.latitude, lon = l.longitude,
            accM = if (l.hasAccuracy()) l.accuracy else null,
            ageMs = ageMs, provider = l.provider ?: "?",
            speedMps = if (l.hasSpeed()) l.speed else null,
            bearing = if (l.hasBearing()) l.bearing else null,
        )
    }

    @SuppressLint("MissingPermission")
    private fun lastKnown(): List<LocLogic.Fix> {
        val m = lm ?: return emptyList()
        val provs = (enabledProviders() + LocationManager.PASSIVE_PROVIDER).distinct()
            .filter { it != LocationManager.GPS_PROVIDER || hasFine() }
        return provs.mapNotNull { p -> runCatching { m.getLastKnownLocation(p) }.getOrNull()?.let { toFix(it) } }
    }

    @SuppressLint("MissingPermission")
    fun locate(maxAgeS: Double, timeoutMs: Long, geo: Boolean = true, geoMs: Long = 1500): JSONObject {
        queries.incrementAndGet()
        val t0 = SystemClock.elapsedRealtime()
        fun waited() = SystemClock.elapsedRealtime() - t0
        val out = try {
            val m = lm
            when {
                m == null -> LocLogic.failJson(LocLogic.ERR_NO_PROVIDER, "这台手机没有 LocationManager")
                !hasAny() -> LocLogic.failJson(LocLogic.ERR_NO_PERMISSION,
                    "没有定位权限：adb shell pm grant dev.agentglasses.phone android.permission.ACCESS_FINE_LOCATION（和 ACCESS_COARSE_LOCATION），或打开 App 点允许")
                !enabled() -> LocLogic.failJson(LocLogic.ERR_LOCATION_OFF, "手机定位开关关着（下拉菜单 / 设置 → 位置信息）")
                else -> {
                    val lastFixes = lastKnown()
                    val fresh = LocLogic.pickFresh(lastFixes, (maxAgeS * 1000).toLong())
                    if (fresh != null) finish(fresh, "last", t0, geo, geoMs)
                    else {
                        val provs = requestProviders()
                        if (provs.isEmpty()) LocLogic.failJson(LocLogic.ERR_NO_PROVIDER, "没有可用的定位源（GPS / 网络定位都关着）",
                            LocLogic.pickNewest(lastFixes), waited())
                        else {
                            val got = requestOnce(m, provs, timeoutMs)
                            if (got != null) finish(toFix(got), "fresh", t0, geo, geoMs)
                            else LocLogic.failJson(LocLogic.ERR_TIMEOUT,
                                "$timeoutMs 毫秒内没定到位（试了 ${provs.joinToString("/")}；室内 GPS 冷启动常要几十秒）",
                                LocLogic.pickNewest(lastFixes), waited())
                        }
                    }
                }
            }
        } catch (t: Throwable) {
            AppState.logErr("loc", "定位异常", t)
            LocLogic.failJson(LocLogic.ERR_EXCEPTION, "${t.javaClass.simpleName}: ${t.message}", null, waited())
        }
        last = JSONObject().put("at", System.currentTimeMillis()).put("ok", out.optBoolean("ok"))
            .put("err", out.opt("err") ?: JSONObject.NULL).put("how", out.opt("how") ?: JSONObject.NULL)
            .put("provider", out.opt("provider") ?: JSONObject.NULL).put("acc_m", out.opt("acc_m") ?: JSONObject.NULL)
            .put("waited_ms", out.optLong("waited_ms")).put("addr", out.has("addr"))
        return out
    }

    /** 每个源各要一次当前位置，第一个非空的赢；全部回空或超时 → null。 */
    @SuppressLint("MissingPermission")
    private fun requestOnce(m: LocationManager, provs: List<String>, timeoutMs: Long): Location? {
        val latch = CountDownLatch(1)
        val got = AtomicReference<Location?>(null)
        val nulls = AtomicInteger(0)
        val signals = provs.map { CancellationSignal() }
        var started = 0
        provs.forEachIndexed { i, p ->
            try {
                m.getCurrentLocation(p, signals[i], exec) { loc ->
                    if (loc != null) {
                        if (got.compareAndSet(null, loc)) latch.countDown()
                    } else if (nulls.incrementAndGet() >= provs.size) latch.countDown()
                }
                started++
            } catch (t: Throwable) {
                AppState.logErr("loc", "getCurrentLocation($p) 失败", t)
                if (nulls.incrementAndGet() >= provs.size) latch.countDown()
            }
        }
        if (started > 0) latch.await(timeoutMs, TimeUnit.MILLISECONDS)
        signals.forEach { runCatching { it.cancel() } }
        return got.get()
    }

    private fun finish(f: LocLogic.Fix, how: String, t0: Long, geo: Boolean, geoMs: Long): JSONObject {
        val g = if (geo) runCatching { geocode(f.lat, f.lon, geoMs) }.getOrNull() else null
        return LocLogic.okJson(f, how, SystemClock.elapsedRealtime() - t0, g?.first, g?.second)
    }

    /** 系统 Geocoder 反查（尽力）：没有后端 / 超时 / 出错 → null。按坐标三位小数（约 100 米）缓存。 */
    private fun geocode(lat: Double, lon: Double, waitMs: Long): Pair<String, JSONObject>? {
        if (!Geocoder.isPresent()) return null
        val key = String.format(Locale.US, "%.3f,%.3f", lat, lon)
        synchronized(geoCache) { geoCache[key]?.let { return it } }
        val g = Geocoder(ctx, Locale.SIMPLIFIED_CHINESE)
        val ref = AtomicReference<Address?>(null)
        val latch = CountDownLatch(1)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            g.getFromLocation(lat, lon, 1, object : Geocoder.GeocodeListener {
                override fun onGeocode(addresses: MutableList<Address>) {
                    ref.set(addresses.firstOrNull())
                    latch.countDown()
                }

                override fun onError(errorMessage: String?) {
                    latch.countDown()
                }
            })
        } else {
            exec.execute {
                try {
                    @Suppress("DEPRECATION")
                    ref.set(g.getFromLocation(lat, lon, 1)?.firstOrNull())
                } catch (_: Throwable) {
                } finally {
                    latch.countDown()
                }
            }
        }
        latch.await(waitMs, TimeUnit.MILLISECONDS)
        val a = ref.get() ?: return null
        val text = LocLogic.addrText(a.adminArea, a.locality, a.subLocality, a.thoroughfare) ?: return null
        val parts = JSONObject()
        a.countryName?.let { parts.put("country", it) }
        a.adminArea?.let { parts.put("admin", it) }
        a.locality?.let { parts.put("city", it) }
        a.subLocality?.let { parts.put("district", it) }
        LocLogic.stripNumber(a.thoroughfare)?.let { parts.put("road", it) }
        val v = Pair(text, parts)
        synchronized(geoCache) { geoCache[key] = v }
        return v
    }
}
