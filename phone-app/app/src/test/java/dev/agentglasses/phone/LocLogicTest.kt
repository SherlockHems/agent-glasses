package dev.agentglasses.phone

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertSame
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * 0.7.1 GET /location 的纯逻辑：参数钳位、新鲜度、挑读数、回包组装、地址拼字。
 * 跑法：cd phone-app && ./gradlew :app:testDebugUnitTest
 */
class LocLogicTest {

    private fun fix(ageS: Double, acc: Float? = 20f, prov: String = "gps", lat: Double = 30.0, lon: Double = 120.0,
                    speed: Float? = null, bearing: Float? = null) =
        LocLogic.Fix(lat, lon, acc, (ageS * 1000).toLong(), prov, speed, bearing)

    @Test
    fun clampParams() {
        assertEquals(30.0, LocLogic.clampMaxAgeS(null), 0.0)
        assertEquals(30.0, LocLogic.clampMaxAgeS(Double.NaN), 0.0)
        assertEquals(0.0, LocLogic.clampMaxAgeS(-5.0), 0.0)
        assertEquals(3600.0, LocLogic.clampMaxAgeS(99999.0), 0.0)
        assertEquals(4000L, LocLogic.clampTimeoutMs(null))
        assertEquals(500L, LocLogic.clampTimeoutMs(10))
        assertEquals(30_000L, LocLogic.clampTimeoutMs(600_000))
        assertEquals(2500L, LocLogic.clampTimeoutMs(2500))
    }

    @Test
    fun validRejectsJunk() {
        assertTrue(LocLogic.valid(fix(3.0)))
        assertFalse(LocLogic.valid(null))
        assertFalse(LocLogic.valid(fix(3.0, lat = 0.0, lon = 0.0)))          // 没定到位时的 0,0
        assertFalse(LocLogic.valid(fix(3.0, lat = 91.0)))
        assertFalse(LocLogic.valid(fix(3.0, lon = Double.NaN)))
        assertFalse(LocLogic.valid(fix(-60.0)))                             // 年龄离谱的负数
        assertTrue(LocLogic.valid(fix(-1.0)))                               // 时钟抖一点可以
    }

    @Test
    fun freshnessAndPick() {
        val oldGps = fix(120.0, 8f, "gps")
        val netNow = fix(5.0, 40f, "network")
        val gpsNow = fix(20.0, 10f, "gps")
        val noAcc = fix(1.0, null, "passive")
        // 30 秒内够新：挑精度最好的（gps 10 m），120 秒前的 8 m 不够新不算
        assertSame(gpsNow, LocLogic.pickFresh(listOf(oldGps, netNow, gpsNow, noAcc), 30_000))
        // 没报精度的排最后
        assertSame(netNow, LocLogic.pickFresh(listOf(noAcc, netNow), 30_000))
        // 精度一样挑更新的
        val a = fix(10.0, 15f, "gps")
        val b = fix(2.0, 15f, "network")
        assertSame(b, LocLogic.pickFresh(listOf(a, b), 30_000))
        // 都不够新 → null；max_age 0 = 一律现定
        assertNull(LocLogic.pickFresh(listOf(oldGps), 30_000))
        assertNull(LocLogic.pickFresh(listOf(netNow, gpsNow), 0))
        assertNull(LocLogic.pickFresh(listOf(null, fix(1.0, lat = 0.0, lon = 0.0)), 30_000))
        // 超时时带的 stale：最新的那个
        assertSame(netNow, LocLogic.pickNewest(listOf(oldGps, netNow, gpsNow)))
        assertNull(LocLogic.pickNewest(emptyList()))
        assertTrue(LocLogic.isFresh(fix(30.0), 30_000))
        assertFalse(LocLogic.isFresh(fix(30.1), 30_000))
    }

    @Test
    fun okJsonShape() {
        val o = LocLogic.okJson(fix(3.25, 12.345f, "gps", 30.00001234, 120.00005678, speed = 1.234f, bearing = 87.65f), "fresh", 1834,
            "云杉市青石区青石路", JSONObject().put("city", "云杉市").put("road", "青石路"))
        assertTrue(o.getBoolean("ok"))
        assertEquals(30.000012, o.getDouble("lat"), 1e-9)
        assertEquals(120.000057, o.getDouble("lon"), 1e-9)
        assertEquals(12.3, o.getDouble("acc_m"), 1e-9)
        assertEquals(3.3, o.getDouble("age_s"), 1e-9)                       // 3.25 → 一位小数
        assertEquals("gps", o.getString("provider"))
        assertEquals("fresh", o.getString("how"))
        assertEquals(1834L, o.getLong("waited_ms"))
        assertEquals(1.23, o.getDouble("speed_mps"), 1e-9)
        assertEquals(87.7, o.getDouble("bearing"), 1e-9)
        assertEquals("云杉市青石区青石路", o.getString("addr"))
        assertEquals("青石路", o.getJSONObject("addr_parts").getString("road"))
        // 没有的字段不带：精度 / 速度 / 方向 / 地址
        val p = LocLogic.okJson(fix(0.0, null, "network"), "last", 3)
        for (k in listOf("acc_m", "speed_mps", "bearing", "addr", "addr_parts")) assertFalse("不该有 $k", p.has(k))
        assertFalse(LocLogic.okJson(fix(1.0), "last", 0, "", JSONObject()).has("addr"))
    }

    @Test
    fun failJsonShape() {
        val t = LocLogic.failJson(LocLogic.ERR_TIMEOUT, "4000 毫秒内没定到位", fix(400.0, 30f, "network"), 4003)
        assertFalse(t.getBoolean("ok"))
        assertEquals("TIMEOUT", t.getString("err"))
        assertEquals(4003L, t.getLong("waited_ms"))
        val st = t.getJSONObject("stale")
        assertEquals(400.0, st.getDouble("age_s"), 1e-9)
        assertEquals("network", st.getString("provider"))
        assertFalse(st.has("ok"))
        val n = LocLogic.failJson(LocLogic.ERR_NO_PERMISSION, "没有定位权限")
        assertEquals("NO_PERMISSION", n.getString("err"))
        assertFalse(n.has("stale"))
        assertFalse(LocLogic.failJson(LocLogic.ERR_TIMEOUT, "x", fix(1.0, lat = 0.0, lon = 0.0)).has("stale"))   // 0,0 不当 stale
    }

    @Test
    fun addrText() {
        assertEquals("云杉市青石区青石路", LocLogic.addrText("云杉市", "云杉市", "青石区", "青石路"))
        assertEquals("云杉市青石区青石路", LocLogic.addrText("云杉市", "云杉市", "青石区", "青石路40号"))
        assertEquals("云杉市松涛区青石中路", LocLogic.addrText("云杉市", null, "松涛区", "青石中路 100弄"))
        assertEquals("云杉省松涛市湖心区", LocLogic.addrText("云杉省", "松涛市", "湖心区", "  "))
        assertEquals("云杉省松涛市", LocLogic.addrText("云杉省", "松涛市", null, "123"))
        assertNull(LocLogic.addrText(null, "", null, null))
        assertNull(LocLogic.stripNumber("88号"))
        assertEquals("青石东路", LocLogic.stripNumber("青石东路 1-3号"))
    }
}
