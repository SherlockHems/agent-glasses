package dev.agentglasses.phone

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.security.SecureRandom

/**
 * 0.5.2 远程访问放行规则：网段判断、口令比较、分级放行（回环免口令 / Tailscale 要口令 / 其他一律拒）。
 * 跑法：cd phone-app && ./gradlew :app:testDebugUnitTest
 */
class RemoteAccessTest {
    /** 网段边界、私网地址按段拼，源码里不写死成串的 IP。 */
    private fun ip(vararg part: Int) = part.joinToString(".")

    private val tok = "Abcdefghjkmnpqrstuvwxyz23456789X"

    @Test
    fun tailscaleRange() {
        // 100.64.0.0/10：第二段 64～127
        assertTrue(RemoteAccess.isTailscale("100.64.0.0"))
        assertTrue(RemoteAccess.isTailscale("100.64.0.3"))
        assertTrue(RemoteAccess.isTailscale(ip(100, 127, 255, 255)))
        assertFalse(RemoteAccess.isTailscale(ip(100, 63, 255, 255)))
        assertFalse(RemoteAccess.isTailscale(ip(100, 128, 0, 0)))
        assertFalse(RemoteAccess.isTailscale(ip(101, 64, 0, 1)))
        assertFalse(RemoteAccess.isTailscale("192.168.1.20"))
        assertFalse(RemoteAccess.isTailscale(ip(10, 0, 0, 2)))
        assertFalse(RemoteAccess.isTailscale("127.0.0.1"))
        // IPv4 映射到 IPv6、带斜杠、带网卡后缀
        assertTrue(RemoteAccess.isTailscale("::ffff:100.64.0.2"))
        assertTrue(RemoteAccess.isTailscale("/100.64.0.2"))
        assertTrue(RemoteAccess.isTailscale("0:0:0:0:0:ffff:100.64.0.9"))
        // 乱写的不认
        assertFalse(RemoteAccess.isTailscale("100.74.212"))
        assertFalse(RemoteAccess.isTailscale("100.64.0.256"))
        assertFalse(RemoteAccess.isTailscale("100.74.x.1"))
        assertFalse(RemoteAccess.isTailscale(""))
        assertFalse(RemoteAccess.isTailscale(null))
        assertFalse(RemoteAccess.isTailscale("fd7a:115c:a1e0::1"))   // Tailscale 的 IPv6 段不放（只认 IPv4 网段）
    }

    @Test
    fun loopback() {
        assertTrue(RemoteAccess.isLoopback("127.0.0.1"))
        assertTrue(RemoteAccess.isLoopback("127.8.9.10"))
        assertTrue(RemoteAccess.isLoopback("::1"))
        assertTrue(RemoteAccess.isLoopback("0:0:0:0:0:0:0:1"))
        assertTrue(RemoteAccess.isLoopback("::ffff:127.0.0.1"))
        assertFalse(RemoteAccess.isLoopback("100.64.0.3"))
        assertFalse(RemoteAccess.isLoopback("192.168.1.2"))
        assertFalse(RemoteAccess.isLoopback(null))
        assertNull(RemoteAccess.parseIpv4("::1"))
    }

    @Test
    fun tokenCompare() {
        assertTrue(RemoteAccess.tokenEquals(tok, tok))
        assertTrue(RemoteAccess.tokenEquals(" $tok ", tok))     // 头里多了空白也认
        assertFalse(RemoteAccess.tokenEquals(tok.dropLast(1), tok))
        assertFalse(RemoteAccess.tokenEquals(tok.lowercase(), tok))
        assertFalse(RemoteAccess.tokenEquals("", tok))
        assertFalse(RemoteAccess.tokenEquals(null, tok))
        assertFalse(RemoteAccess.tokenEquals(tok, ""))           // 手机没口令时谁都不放
        assertFalse(RemoteAccess.tokenEquals(tok, null))
    }

    @Test
    fun newTokenLooksRandom() {
        val rnd = SecureRandom()
        val seen = HashSet<String>()
        repeat(200) {
            val t = RemoteAccess.newToken(rnd)
            assertEquals(RemoteAccess.TOKEN_LEN, t.length)
            assertTrue("只用字母数字：$t", t.all { it.isLetterOrDigit() && it.code < 128 })
            assertFalse("不含易混字符：$t", t.any { it in "0O1lI" })
            assertTrue(seen.add(t))
        }
        assertTrue(RemoteAccess.TOKEN_LEN >= 24)
    }

    @Test
    fun verdicts() {
        fun v(ip: String?, local: String?, token: String?, path: String = "/status") = RemoteAccess.check(ip, local, token, tok, path)
        // 回环：不要口令，/remote 也给
        assertTrue(v("127.0.0.1", "127.0.0.1", null).allow)
        assertFalse(v("127.0.0.1", "127.0.0.1", null).remote)
        assertTrue(v("127.0.0.1", null, null, "/remote").allow)
        assertTrue(v("127.0.0.1", null, "wrong").allow)          // 回环带错口令也照旧放（数据线行为不变）
        // Tailscale + 对的口令：放
        val ok = v("100.64.0.8", "100.64.0.3", tok)
        assertTrue(ok.allow); assertTrue(ok.remote); assertEquals("TAILSCALE", ok.code)
        assertTrue(v("100.64.0.8", null, tok).allow)            // 拿不到本地地址时只看对端
        assertTrue(v("::ffff:100.64.0.8", "::ffff:100.64.0.3", tok, "/ear/since").allow)
        // Tailscale 但没口令 / 口令错：拒
        assertEquals("NO_TOKEN", v("100.64.0.8", "100.64.0.3", null).code)
        assertEquals("NO_TOKEN", v("100.64.0.8", "100.64.0.3", "  ").code)
        assertEquals("BAD_TOKEN", v("100.64.0.8", "100.64.0.3", tok + "x").code)
        assertFalse(v("100.64.0.8", "100.64.0.3", "nope").allow)
        // /remote 只许回环：Tailscale 带对口令也不给
        val r = v("100.64.0.8", "100.64.0.3", tok, "/remote")
        assertFalse(r.allow); assertEquals("LOOPBACK_ONLY", r.code)
        // 局域网 Wi-Fi 上的设备：带对口令也拒
        val lan = v("192.168.1.23", "192.168.1.5", tok)
        assertFalse(lan.allow); assertEquals("FORBIDDEN_SOURCE", lan.code)
        assertFalse(v(ip(10, 0, 0, 8), ip(10, 0, 0, 2), tok).allow)
        assertFalse(v("fe80::1", null, tok).allow)
        assertFalse(v(null, null, tok).allow)
        // 来源像 Tailscale（运营商 CGNAT 也用 100.64/10），但连接落在手机的蜂窝 / Wi-Fi 地址上：拒
        val cgnat = v("100.64.0.11", ip(10, 0, 0, 2), tok)
        assertFalse(cgnat.allow); assertEquals("FORBIDDEN_INTERFACE", cgnat.code)
        // 手机还没口令（expected 为空）：远程一律拒
        assertFalse(RemoteAccess.check("100.64.0.8", null, "x", null, "/status").allow)
        assertFalse(RemoteAccess.check("100.64.0.8", null, "", "", "/status").allow)
    }
}
