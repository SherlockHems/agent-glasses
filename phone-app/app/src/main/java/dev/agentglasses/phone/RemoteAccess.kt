package dev.agentglasses.phone

import android.content.Context
import org.json.JSONArray
import org.json.JSONObject
import java.net.Inet4Address
import java.net.NetworkInterface
import java.security.MessageDigest
import java.security.SecureRandom

/**
 * 0.5.2 远程访问（出门时 Mac 经 Tailscale 访问手机）的放行规则。纯 Kotlin 判断部分（网段 / 口令 / 放行）单元测试直接测。
 *
 * 分级放行：
 *   - 来源是回环地址（Mac 经 adb forward 走数据线、或手机本机）→ 照旧不要口令，所有接口都能用（含只许回环的 /remote）
 *   - 来源不是回环 → 只接受 Tailscale 网段 100.64.0.0/10，且连接要落在手机自己的 Tailscale 地址上（tun0），
 *     且请求头 X-Glass-Token 必须和口令一致；/remote（会把口令原样给出去）一律不给。否则 403
 *   - 局域网 Wi-Fi 上的其他设备（192.168.x / 10.x 等）、运营商网络来的连接一律 403
 * 100.64.0.0/10 同时也是运营商 CGNAT 用的网段，所以光看来源地址不够，口令是必需的（32 位随机字母数字 ≈ 180 位熵）。
 */
object RemoteAccess {
    /** NanoHTTPD 把请求头名统一转成小写。 */
    const val HEADER = "x-glass-token"
    const val PREF_TOKEN = "remote_token"
    const val TOKEN_LEN = 32
    /** 只许回环访问的接口（会给出口令）。 */
    val LOOPBACK_ONLY = setOf("/remote")
    /** 去掉了容易看混的 0/O、1/l/I。 */
    private const val ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789"

    // ---------------------------------------------------------------- 地址判断

    /** "a.b.c.d" / "::ffff:a.b.c.d" / "/a.b.c.d" / 带 %网卡 后缀 → 4 个字节（0..255）；不是 IPv4 返回 null。 */
    fun parseIpv4(ip0: String?): IntArray? {
        if (ip0.isNullOrBlank()) return null
        var ip = ip0.trim().removePrefix("/")
        val pct = ip.indexOf('%')
        if (pct >= 0) ip = ip.substring(0, pct)
        val low = ip.lowercase()
        if (low.startsWith("::ffff:")) ip = ip.substring(7)
        else if (low.startsWith("0:0:0:0:0:ffff:")) ip = ip.substring(15)
        val parts = ip.split('.')
        if (parts.size != 4) return null
        val out = IntArray(4)
        for (i in 0 until 4) {
            val p = parts[i]
            if (p.isEmpty() || p.length > 3 || !p.all { it in '0'..'9' }) return null
            val v = p.toInt()
            if (v > 255) return null
            out[i] = v
        }
        return out
    }

    fun isLoopback(ip0: String?): Boolean {
        if (ip0.isNullOrBlank()) return false
        val ip = ip0.trim().removePrefix("/").substringBefore('%').lowercase()
        if (ip == "::1" || ip == "0:0:0:0:0:0:0:1" || ip == "localhost") return true
        val v4 = parseIpv4(ip) ?: return false
        return v4[0] == 127
    }

    /** Tailscale 网段 100.64.0.0/10：第一段 100，第二段 64～127。 */
    fun isTailscale(ip: String?): Boolean {
        val v4 = parseIpv4(ip) ?: return false
        return v4[0] == 100 && v4[1] in 64..127
    }

    // ---------------------------------------------------------------- 口令

    /** 常量时间比较，空口令一律不认。 */
    fun tokenEquals(given: String?, expected: String?): Boolean {
        if (given.isNullOrEmpty() || expected.isNullOrEmpty()) return false
        return MessageDigest.isEqual(given.trim().toByteArray(Charsets.UTF_8), expected.toByteArray(Charsets.UTF_8))
    }

    fun newToken(rnd: SecureRandom = SecureRandom(), len: Int = TOKEN_LEN): String {
        val sb = StringBuilder(len)
        repeat(len) { sb.append(ALPHABET[rnd.nextInt(ALPHABET.length)]) }
        return sb.toString()
    }

    // ---------------------------------------------------------------- 放行判断

    class Verdict(val allow: Boolean, val remote: Boolean, val code: String, val message: String)

    /**
     * remoteIp：对端地址（NanoHTTPD 对回环连接给 "127.0.0.1"）；localIp：连接落在手机哪个地址上（拿不到给 null，只看对端）；
     * token：请求头 X-Glass-Token；expected：手机里存的口令；path：去掉尾部 / 的路径。
     */
    fun check(remoteIp: String?, localIp: String?, token: String?, expected: String?, path: String): Verdict {
        if (isLoopback(remoteIp)) return Verdict(true, false, "LOOPBACK", "回环（数据线 / 本机）")
        if (!isTailscale(remoteIp)) {
            return Verdict(false, true, "FORBIDDEN_SOURCE", "只接受回环和 Tailscale 网段（100.64.0.0/10）的连接，来源 $remoteIp 不在其中")
        }
        if (localIp != null && !isTailscale(localIp) && !isLoopback(localIp)) {
            return Verdict(false, true, "FORBIDDEN_INTERFACE", "连接没落在手机的 Tailscale 地址上（落在 $localIp）")
        }
        if (path in LOOPBACK_ONLY) return Verdict(false, true, "LOOPBACK_ONLY", "$path 只许数据线（回环）访问")
        if (token.isNullOrBlank()) return Verdict(false, true, "NO_TOKEN", "缺请求头 X-Glass-Token")
        if (!tokenEquals(token, expected)) return Verdict(false, true, "BAD_TOKEN", "X-Glass-Token 不对")
        return Verdict(true, true, "TAILSCALE", "Tailscale + 口令")
    }

    // ---------------------------------------------------------------- 安卓侧：存口令、列 Tailscale 地址

    /** 口令：首次调用随机生成并存进 SharedPreferences（glassphone / remote_token），之后一直用它，换口令走 rotate。 */
    @Synchronized
    fun token(ctx: Context): String {
        val sp = ctx.getSharedPreferences(GlassService.PREFS, Context.MODE_PRIVATE)
        val t = sp.getString(PREF_TOKEN, null)
        if (!t.isNullOrEmpty() && t.length >= 24) return t
        val n = newToken()
        sp.edit().putString(PREF_TOKEN, n).apply()
        AppState.log("remote", "首次生成远程口令（${n.length} 位）")
        return n
    }

    @Synchronized
    fun rotate(ctx: Context): String {
        val n = newToken()
        ctx.getSharedPreferences(GlassService.PREFS, Context.MODE_PRIVATE).edit().putString(PREF_TOKEN, n).apply()
        AppState.log("remote", "远程口令已更换（旧口令立即失效；Mac 下次插数据线时自动取新口令）")
        return n
    }

    /** 手机当前所有 100.64/10 地址（Tailscale 一般在 tun0 上）。 */
    fun tailscaleIps(): List<String> = try {
        val out = mutableListOf<String>()
        val ifs = NetworkInterface.getNetworkInterfaces()
        while (ifs != null && ifs.hasMoreElements()) {
            val ni = ifs.nextElement()
            if (!ni.isUp) continue
            val addrs = ni.inetAddresses
            while (addrs.hasMoreElements()) {
                val a = addrs.nextElement()
                if (a is Inet4Address) {
                    val h = a.hostAddress ?: continue
                    if (isTailscale(h)) out += h
                }
            }
        }
        out.distinct()
    } catch (t: Throwable) {
        AppState.logErr("remote", "列网卡地址失败", t)
        emptyList()
    }

    /** 远程访问运行时统计（HTTP 线程写，/status 读）。 */
    object Stats {
        @Volatile var listening: Boolean = false
        @Volatile var bind: String = "-"
        @Volatile var okCount = 0L
        @Volatile var rejectCount = 0L
        @Volatile var lastOkIp: String? = null
        @Volatile var lastOkAt = 0L
        @Volatile var lastRejectIp: String? = null
        @Volatile var lastRejectCode: String? = null
        @Volatile var lastRejectAt = 0L
        @Volatile var bytesOut = 0L
        private val rejectLoggedAt = HashMap<String, Long>()

        @Synchronized fun ok(ip: String?) { okCount++; lastOkIp = ip; lastOkAt = System.currentTimeMillis() }

        /** 被拒：计数；同一来源 + 原因每分钟最多记一条事件，免得刷屏。 */
        @Synchronized fun reject(ip: String?, code: String, path: String) {
            rejectCount++; lastRejectIp = ip; lastRejectCode = code
            val now = System.currentTimeMillis()
            lastRejectAt = now
            val k = "$ip|$code"
            if (now - (rejectLoggedAt[k] ?: 0L) > 60_000) {
                rejectLoggedAt[k] = now
                AppState.log("remote", "拒绝 $ip 访问 $path：$code")
            }
        }

        @Synchronized fun addBytes(n: Long) { bytesOut += n }
    }

    /** /status 里的 remote 摘要（不含口令）。 */
    fun summaryJson(ctx: Context?): JSONObject {
        val s = Stats
        val o = JSONObject()
            .put("listening", s.listening)
            .put("bind", s.bind)
            .put("port", HTTP_PORT)
            .put("ts_ips", JSONArray(tailscaleIps()))
            .put("token_set", ctx != null)
            .put("remote_ok", s.okCount)
            .put("remote_rejected", s.rejectCount)
            .put("remote_bytes_out", s.bytesOut)
            .put("last_ok_ip", s.lastOkIp ?: JSONObject.NULL)
            .put("last_ok_age_ms", if (s.lastOkAt > 0) System.currentTimeMillis() - s.lastOkAt else JSONObject.NULL)
            .put("last_reject_ip", s.lastRejectIp ?: JSONObject.NULL)
            .put("last_reject_code", s.lastRejectCode ?: JSONObject.NULL)
        return o
    }
}
