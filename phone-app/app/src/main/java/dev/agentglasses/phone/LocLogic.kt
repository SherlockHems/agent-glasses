package dev.agentglasses.phone

import org.json.JSONObject
import kotlin.math.abs
import kotlin.math.roundToLong

/**
 * 0.7.1 GET /location 的纯逻辑（和安卓 API 解耦，JVM 单测直接测）：参数钳位、新鲜度判断、挑哪个读数、回包组装、地址拼字。
 * 安卓那一半（LocationManager / Geocoder / 权限）在 PhoneLocation.kt。
 *
 * 回包契约（大脑 brain/core/phone.py 的 location() 照这个读）：
 *   成功 {ok:true, lat, lon, acc_m?, age_s, provider, how: last|fresh, waited_ms, speed_mps?, bearing?, addr?, addr_parts?}
 *   失败 {ok:false, err, message, waited_ms, stale?}：err = NO_PERMISSION / LOCATION_OFF / NO_PROVIDER / TIMEOUT / ERROR；
 *        stale = 手上最近一次（不够新的）位置 {lat, lon, acc_m?, age_s, provider}，大脑自己决定用不用
 * 坐标是手机给的原样（WGS-84，国内地图 GCJ-02 会差几百米），不做转换。
 */
object LocLogic {
    const val DEF_MAX_AGE_S = 30.0
    const val DEF_TIMEOUT_MS = 4_000L

    const val ERR_NO_PERMISSION = "NO_PERMISSION"
    const val ERR_LOCATION_OFF = "LOCATION_OFF"
    const val ERR_NO_PROVIDER = "NO_PROVIDER"
    const val ERR_TIMEOUT = "TIMEOUT"
    const val ERR_EXCEPTION = "ERROR"

    /** 一个位置读数。ageMs = 读数距现在多久（按开机时钟算，不受改系统时间影响）。 */
    data class Fix(
        val lat: Double, val lon: Double, val accM: Float?, val ageMs: Long, val provider: String,
        val speedMps: Float? = null, val bearing: Float? = null,
    )

    fun clampMaxAgeS(v: Double?): Double {
        val x = v ?: DEF_MAX_AGE_S
        return if (x.isNaN()) DEF_MAX_AGE_S else x.coerceIn(0.0, 3600.0)
    }

    fun clampTimeoutMs(v: Long?): Long = (v ?: DEF_TIMEOUT_MS).coerceIn(500L, 30_000L)

    /** 坐标像样：在范围内、不是 (0,0)（部分机型没定到位时给 0,0）、年龄不是离谱的负数。 */
    fun valid(f: Fix?): Boolean =
        f != null && !f.lat.isNaN() && !f.lon.isNaN() && abs(f.lat) <= 90.0 && abs(f.lon) <= 180.0 &&
            !(f.lat == 0.0 && f.lon == 0.0) && f.ageMs >= -5_000L

    fun isFresh(f: Fix, maxAgeMs: Long): Boolean = f.ageMs <= maxAgeMs

    /** 够新的里挑精度最好的（没报精度的排最后；精度一样挑更新的）；一个够新的都没有 → null。 */
    fun pickFresh(cands: List<Fix?>, maxAgeMs: Long): Fix? =
        cands.filterNotNull().filter { valid(it) && isFresh(it, maxAgeMs) }
            .minWithOrNull(compareBy<Fix>({ it.accM ?: Float.MAX_VALUE }, { it.ageMs }))

    /** 不管新旧挑最新的（定位超时时作为 stale 一起回）。 */
    fun pickNewest(cands: List<Fix?>): Fix? = cands.filterNotNull().filter { valid(it) }.minByOrNull { it.ageMs }

    private fun r(x: Double, n: Int): Double {
        var p = 1.0
        repeat(n) { p *= 10.0 }
        return (x * p).roundToLong() / p
    }

    private fun fixJson(f: Fix): JSONObject {
        val o = JSONObject()
            .put("lat", r(f.lat, 6))
            .put("lon", r(f.lon, 6))
            .put("age_s", r(f.ageMs.coerceAtLeast(0L) / 1000.0, 1))
            .put("provider", f.provider)
        f.accM?.takeIf { !it.isNaN() }?.let { o.put("acc_m", r(it.toDouble(), 1)) }
        return o
    }

    /** 成功回包。how = last（系统里现成够新的）/ fresh（这次现定的）。速度、方向只在读数里有时才带。 */
    fun okJson(f: Fix, how: String, waitedMs: Long, addr: String? = null, addrParts: JSONObject? = null): JSONObject {
        val o = fixJson(f).put("ok", true).put("how", how).put("waited_ms", waitedMs)
        f.speedMps?.takeIf { !it.isNaN() }?.let { o.put("speed_mps", r(it.toDouble(), 2)) }
        f.bearing?.takeIf { !it.isNaN() }?.let { o.put("bearing", r(it.toDouble(), 1)) }
        if (!addr.isNullOrBlank()) o.put("addr", addr)
        if (addrParts != null && addrParts.length() > 0) o.put("addr_parts", addrParts)
        return o
    }

    fun failJson(err: String, message: String, stale: Fix? = null, waitedMs: Long = 0): JSONObject {
        val o = JSONObject().put("ok", false).put("err", err).put("message", message).put("waited_ms", waitedMs)
        if (stale != null && valid(stale)) o.put("stale", fixJson(stale))
        return o
    }

    /**
     * Geocoder 的几段拼成人能说的地址：省 / 市 / 区 / 路，前一段已经包含的不重复（云杉市 + 云杉市 → 一次），
     * 路名去掉门牌号（「青石路 40 号」→「青石路」；纯数字的段扔掉）。一段都没有 → null。
     */
    fun addrText(admin: String?, city: String?, district: String?, road: String?): String? {
        val out = StringBuilder()
        for (raw in listOf(admin, city, district, stripNumber(road))) {
            val p = raw?.trim().orEmpty()
            if (p.isEmpty() || p.all { it.isDigit() || it == '-' || it == ' ' }) continue
            if (out.contains(p)) continue
            out.append(p)
        }
        return out.toString().ifEmpty { null }
    }

    private val NUM_TAIL = Regex("""[\s\d\-—－号弄#]+$""")

    fun stripNumber(road: String?): String? {
        val s = road?.trim() ?: return null
        val t = s.replace(NUM_TAIL, "").trim()
        return t.ifEmpty { null }
    }
}
