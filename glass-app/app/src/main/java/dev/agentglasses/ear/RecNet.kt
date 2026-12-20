package dev.agentglasses.ear

import android.content.Context
import android.net.wifi.WifiManager
import android.net.wifi.p2p.WifiP2pConfig
import android.net.wifi.p2p.WifiP2pManager
import android.os.Build
import android.os.Looper
import android.os.SystemClock
import android.util.Log
import dev.agentglasses.proto.RecProto
import org.json.JSONArray
import org.json.JSONObject
import java.io.BufferedOutputStream
import java.io.File
import java.io.InputStream
import java.io.RandomAccessFile
import java.net.Inet4Address
import java.net.InetSocketAddress
import java.net.NetworkInterface
import java.net.ServerSocket
import java.net.Socket
import java.net.URLDecoder
import java.security.SecureRandom
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.CountDownLatch
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

/**
 * 0.5.5 录像文件拉取。三条路，手机按顺序试：
 *  1. 眼镜开一个小 HTTP（端口 [PORT]，口令 tok），手机直连眼镜的局域网地址（眼镜和手机在同一个 Wi-Fi 时最快）
 *  2. Wi-Fi P2P：眼镜自己建组（WifiP2pManager.createGroup，带网络名 + 口令），手机按网络名 + 口令加入，再走 1 的 HTTP
 *  2b. 手机开「本地热点」（LocalOnlyHotspot，随机网络名 + 口令），眼镜按网络名 + 口令连上去（target 28 的老接口 addNetwork /
 *      enableNetwork，不要定位权限），再走 1 的 HTTP。拉完断开、把眼镜 Wi-Fi 恢复成原来的开关状态（省电）
 *  3. 退路：现有眼镜↔手机链路分块传（{"t":"rec_chunk",xid,off,n,last} + 二进制），手机每收 window/2 回一次 read_ack 做流控
 */
class RecNet(private val core: Core, private val rec: Rec) {

    companion object { const val PORT = 8849 }

    private val app: Context = core.app
    private val rnd = SecureRandom()
    private fun hex(n: Int) = ByteArray(n).also { rnd.nextBytes(it) }.joinToString("") { "%02x".format(it) }

    // ------------------------------------------------------------------ 3. 链路分块
    private class Xfer(val xid: Long, val f: File, val off: Long, val end: Long, val chunk: Int, val window: Long) {
        @Volatile var acked = off
        @Volatile var pos = off
        @Volatile var cancel = false
        @Volatile var sendFails = 0L
        val at = SystemClock.elapsedRealtime()
    }
    private val xfers = ConcurrentHashMap<Long, Xfer>()
    private val up = Executors.newSingleThreadExecutor { r -> Thread(r, "rec-up").apply { isDaemon = true } }
    @Volatile private var lastXfer: JSONObject? = null

    // ------------------------------------------------------------------ 1. HTTP
    @Volatile private var srv: ServerSocket? = null
    @Volatile private var tok = ""
    @Volatile private var srvLastUse = 0L
    @Volatile private var srvBytes = 0L
    @Volatile private var srvReqs = 0L
    @Volatile private var srvLast: JSONObject? = null
    private val pool = Executors.newCachedThreadPool { r -> Thread(r, "rec-http").apply { isDaemon = true } }

    // ------------------------------------------------------------------ 2. P2P
    private var p2p: WifiP2pManager? = null
    private var p2pCh: WifiP2pManager.Channel? = null
    @Volatile private var p2pInfo: JSONObject? = null

    fun command(op: String, j: JSONObject): JSONObject = when (op) {
        "read" -> read(j)
        "read_ack" -> { xfers[j.optLong("xid")]?.let { it.acked = maxOf(it.acked, j.optLong("got")) }; JSONObject().put("ok", true) }
        "read_cancel" -> { xfers.remove(j.optLong("xid"))?.cancel = true; JSONObject().put("ok", true) }
        "srv" -> if (j.optBoolean("on", true)) srvStart() else { srvStop("phone"); JSONObject().put("ok", true) }
        "p2p" -> if (j.optBoolean("on", true)) p2pUp() else p2pDown()
        "join" -> join(j.optString("ssid"), j.optString("pass"), j.optInt("sec", 1), j.optString("prefix"), j.optLong("wait_ms", 20_000), j.optBoolean("keep", false))
        "leave" -> leave(j.optBoolean("force", false))
        "wifi_up" -> wifiUp(j.optLong("wait_ms", 20_000))
        "wifi_down" -> wifiDown(j.optBoolean("force", false))
        else -> netJson()
    }

    fun summaryJson(): JSONObject = JSONObject().put("srv", srv != null).put("srv_port", PORT).put("srv_bytes", srvBytes).put("srv_reqs", srvReqs)
        .put("srv_last", srvLast ?: JSONObject.NULL).put("p2p", p2pInfo ?: JSONObject.NULL).put("joined", joinInfo ?: JSONObject.NULL).put("home", homeInfo ?: JSONObject.NULL).put("xfers", xfers.size).put("last_xfer", lastXfer ?: JSONObject.NULL)

    /** 眼镜在普通 Wi-Fi（路由器）上的地址：wlan 口的 IPv4，排除 P2P 组（192.168.49.x）和拉文件临时连的手机热点。
     *  有就顺手把 HTTP 起来（闲置 10 分钟自己关），回 lan_ip / lan_url（Mac 在同一个局域网里可以直接拉：lan_url + &id=&name=）。 */
    fun lanJson(): JSONObject {
        val o = JSONObject()
        val tmp = joinInfo?.optString("ip")
        var ip: String? = null
        runCatching {
            for (ni in NetworkInterface.getNetworkInterfaces()) {
                if (!ni.isUp || ni.isLoopback || !ni.name.startsWith("wlan")) continue
                for (ad in ni.inetAddresses) if (ad is Inet4Address) {
                    val h = ad.hostAddress ?: continue
                    if (!h.startsWith("192.168.49.") && h != tmp) ip = h
                }
            }
        }
        if (ip == null) return o.put("lan_ip", JSONObject.NULL).put("lan_url", JSONObject.NULL)
        // 服务器没开才开；开着就别碰 srvLastUse（不然状态轮询会让它永远不闲置、Wi-Fi 永远不关）
        if (srv == null) runCatching { srvStart() }
        val t = tok
        return o.put("lan_ip", ip).put("lan_url", if (srv != null && t.isNotEmpty()) "http://$ip:$PORT/f?tok=$t" else JSONObject.NULL)
            .put("lan_ssid", homeInfo?.optString("ssid") ?: prefs.getString("home_ssid", null) ?: JSONObject.NULL)
    }

    /** 打开眼镜 Wi-Fi，等它自己连上已存的网络（常用 Wi-Fi：眼镜在 Hi Rokid 里配过就有），回 lan_ip / lan_url。
     *  实测：眼镜连 5 GHz Wi-Fi（协商 351 Mbps），电脑直接拉约 17 MB/s。
     *  是这里打开的 Wi-Fi：HTTP 闲置 10 分钟或 wifi_down 时关回去。 */
    private fun wifiUp(waitMs: Long): JSONObject {
        val t0 = SystemClock.elapsedRealtime()
        wifiOn(8000)?.let { return JSONObject().put("ok", false).put("code", "WIFI").put("err", it) }
        val until = t0 + waitMs
        var l = lanJson()
        while (l.isNull("lan_ip") && SystemClock.elapsedRealtime() < until) { Thread.sleep(500); l = lanJson() }
        if (l.isNull("lan_ip")) return JSONObject().put("ok", false).put("code", "NO_LAN").put("wifi_was_on", wifiWasOn ?: JSONObject.NULL)
            .put("err", "眼镜 Wi-Fi 开了，${waitMs / 1000} 秒没连上已存的网络（在 Hi Rokid 里给眼镜配好 Wi-Fi，或 POST /ear/rec/wifi 带 ssid / pass）")
        srvLastUse = SystemClock.elapsedRealtime()
        return l.put("ok", true).put("up_ms", SystemClock.elapsedRealtime() - t0).put("wifi_was_on", wifiWasOn ?: JSONObject.NULL).put("link", linkJson())
    }

    /** 关回去：是我们打开的 Wi-Fi 才关；force = 不管原来开没开都关。 */
    @Suppress("DEPRECATION")
    private fun wifiDown(force: Boolean): JSONObject {
        srvStop("wifi_down")
        val o = JSONObject().put("ok", true)
        if (force) { leave(); wifiWasOn = null; runCatching { wm.setWifiEnabled(false) }; return o.put("wifi_off", true) }
        return o.put("left", leave())
    }

    fun netJson(): JSONObject {
        val o = JSONObject().put("ok", true).put("ips", ips())
        runCatching { o.put("wifi_on", (app.applicationContext.getSystemService(Context.WIFI_SERVICE) as WifiManager).isWifiEnabled) }
        o.put("perm_loc", app.checkSelfPermission(android.Manifest.permission.ACCESS_FINE_LOCATION) == android.content.pm.PackageManager.PERMISSION_GRANTED)
        return o.put("srv", summaryJson())
    }

    private fun ips(): JSONArray {
        val a = JSONArray()
        runCatching {
            for (ni in NetworkInterface.getNetworkInterfaces()) {
                if (!ni.isUp || ni.isLoopback) continue
                for (ad in ni.inetAddresses) if (ad is Inet4Address) a.put(JSONObject().put("if", ni.name).put("ip", ad.hostAddress))
            }
        }
        return a
    }

    // ------------------------------------------------------------------ 分块

    private fun read(j: JSONObject): JSONObject {
        val f = rec.fileOf(j.optString("id"), j.optString("name")) ?: return JSONObject().put("ok", false).put("code", "NO_FILE")
        val size = f.length()
        val off = j.optLong("off", 0).coerceIn(0, size)
        val end = minOf(size, off + j.optLong("len", size - off).coerceAtLeast(0))
        val x = Xfer(j.optLong("xid"), f, off, end, j.optInt("chunk", 32768).coerceIn(1024, 256 * 1024),
            j.optLong("window", 1L shl 20).coerceIn(64 * 1024L, 16L shl 20))
        xfers.values.forEach { it.cancel = true }       // 同时只传一个
        xfers.clear()
        xfers[x.xid] = x
        up.execute { runXfer(x) }
        return JSONObject().put("ok", true).put("bytes", size).put("off", off).put("end", end).put("xid", x.xid)
    }

    private fun runXfer(x: Xfer) {
        val t0 = SystemClock.elapsedRealtime()
        var err = ""
        try {
            RandomAccessFile(x.f, "r").use { raf ->
                val buf = ByteArray(x.chunk)
                while (x.pos < x.end && !x.cancel) {
                    val w0 = SystemClock.elapsedRealtime()
                    while (x.pos - x.acked >= x.window && !x.cancel) {
                        if (SystemClock.elapsedRealtime() - w0 > 20_000) { err = "手机 20 秒没回 read_ack"; x.cancel = true; break }
                        Thread.sleep(4)
                    }
                    if (x.cancel) break
                    val n = minOf(x.chunk.toLong(), x.end - x.pos).toInt()
                    raf.seek(x.pos); raf.readFully(buf, 0, n)
                    val part = buf.copyOf(n)
                    var tries = 0
                    while (true) {
                        val r = core.link.send(JSONObject().put("t", "rec_chunk").put("xid", x.xid).put("off", x.pos).put("n", n)
                            .put("last", x.pos + n >= x.end), part)
                        if (r == 0) break
                        x.sendFails++
                        if (++tries > 200 || x.cancel) { err = "上行发不出去 ret=$r"; x.cancel = true; break }
                        Thread.sleep(minOf(200L, 5L * tries))
                    }
                    if (x.cancel) break
                    x.pos += n
                }
            }
        } catch (t: Throwable) { err = "${t.javaClass.simpleName}: ${t.message}" }
        val ms = SystemClock.elapsedRealtime() - t0
        val sent = x.pos - x.off
        lastXfer = JSONObject().put("xid", x.xid).put("file", x.f.name).put("sent", sent).put("ms", ms)
            .put("kbps", if (ms > 0) sent * 8 / ms else 0).put("send_fails", x.sendFails).put("err", err).put("canceled", x.cancel && err.isEmpty())
        if (err.isNotEmpty()) runCatching { core.link.send(JSONObject().put("t", "rec_chunk").put("xid", x.xid).put("err", err).put("off", x.pos).put("n", 0)) }
        xfers.remove(x.xid, x)
    }

    // ------------------------------------------------------------------ HTTP

    @Synchronized
    private fun srvStart(): JSONObject {
        if (srv == null) {
            val ss = ServerSocket()
            ss.reuseAddress = true
            ss.bind(InetSocketAddress(PORT), 8)
            srv = ss
            if (tok.isEmpty()) tok = hex(12)      // 一个进程里口令不变：lan_url 发出去以后服务器闲置重开也还能用
            Thread({ acceptLoop(ss) }, "rec-http-accept").apply { isDaemon = true }.start()
            Thread({ idleWatch(ss) }, "rec-http-idle").apply { isDaemon = true }.start()
            core.note("录像拉取：HTTP 开在 $PORT")
        }
        srvLastUse = SystemClock.elapsedRealtime()
        return JSONObject().put("ok", true).put("port", PORT).put("tok", tok).put("ips", ips())
    }

    @Synchronized
    private fun srvStop(why: String) {
        val ss = srv ?: return
        srv = null
        runCatching { ss.close() }
        Log.i(TAG, "rec http 关（$why）")
    }

    private fun idleWatch(ss: ServerSocket) {
        while (!ss.isClosed) {
            Thread.sleep(30_000)
            if (SystemClock.elapsedRealtime() - srvLastUse > 10 * 60_000L) { srvStop("闲置 10 分钟"); p2pDown(); leave() }
        }
    }

    private fun acceptLoop(ss: ServerSocket) {
        while (!ss.isClosed) {
            val s = try { ss.accept() } catch (_: Throwable) { break }
            pool.execute { runCatching { handle(s) }.onFailure { Log.w(TAG, "rec http ${it.message}") }; runCatching { s.close() } }
        }
    }

    private fun readLine(ins: InputStream): String? {
        val sb = StringBuilder()
        while (true) {
            val c = ins.read()
            if (c < 0) return if (sb.isEmpty()) null else sb.toString()
            if (c == '\n'.code) return sb.toString().trimEnd('\r')
            if (sb.length > 8192) return null
            sb.append(c.toChar())
        }
    }

    private fun handle(s: Socket) {
        s.soTimeout = 20_000
        s.sendBufferSize = 512 * 1024
        val ins = s.getInputStream()
        val line = readLine(ins) ?: return
        val hdr = HashMap<String, String>()
        while (true) { val l = readLine(ins) ?: break; if (l.isEmpty()) break; val i = l.indexOf(':'); if (i > 0) hdr[l.substring(0, i).trim().lowercase()] = l.substring(i + 1).trim() }
        val parts = line.split(' ')
        val target = parts.getOrElse(1) { "/" }
        val path = target.substringBefore('?')
        val q = HashMap<String, String>()
        target.substringAfter('?', "").split('&').filter { it.contains('=') }.forEach { q[URLDecoder.decode(it.substringBefore('='), "UTF-8")] = URLDecoder.decode(it.substringAfter('='), "UTF-8") }
        val out = BufferedOutputStream(s.getOutputStream(), 256 * 1024)
        fun reply(code: Int, msg: String, body: String) {
            val b = body.toByteArray()
            out.write("HTTP/1.1 $code $msg\r\nContent-Type: application/json\r\nContent-Length: ${b.size}\r\nConnection: close\r\n\r\n".toByteArray())
            out.write(b); out.flush()
        }
        srvReqs++
        srvLastUse = SystemClock.elapsedRealtime()
        if (q["tok"] != tok || tok.isEmpty()) { reply(403, "Forbidden", "{\"ok\":false,\"code\":\"TOKEN\"}"); return }
        when (path) {
            "/ping" -> reply(200, "OK", "{\"ok\":true,\"app_ver\":\"${BuildConfig.VERSION_NAME}\"}")
            "/f" -> {
                val f = rec.fileOf(q["id"] ?: "", q["name"] ?: "") ?: run { reply(404, "Not Found", "{\"ok\":false,\"code\":\"NO_FILE\"}"); return }
                val size = f.length()
                val r = RecProto.parseRange(hdr["range"], size)
                val a = r?.get(0) ?: 0L
                val e = r?.get(1) ?: (size - 1)
                val n = if (size == 0L) 0L else e - a + 1
                val sb = StringBuilder()
                sb.append(if (r != null) "HTTP/1.1 206 Partial Content\r\n" else "HTTP/1.1 200 OK\r\n")
                sb.append("Content-Type: application/octet-stream\r\nContent-Length: $n\r\nAccept-Ranges: bytes\r\nConnection: close\r\n")
                if (r != null) sb.append("Content-Range: bytes $a-$e/$size\r\n")
                sb.append("X-File-Bytes: $size\r\n\r\n")
                out.write(sb.toString().toByteArray())
                val t0 = SystemClock.elapsedRealtime()
                var left = n
                wifiFast(true)
                try { RandomAccessFile(f, "r").use { raf ->
                    raf.seek(a)
                    val buf = ByteArray(256 * 1024)
                    while (left > 0) {
                        val k = raf.read(buf, 0, minOf(buf.size.toLong(), left).toInt())
                        if (k <= 0) break
                        out.write(buf, 0, k)
                        left -= k; srvBytes += k
                        srvLastUse = SystemClock.elapsedRealtime()
                    }
                }
                out.flush() } finally { wifiFast(false) }
                val ms = SystemClock.elapsedRealtime() - t0
                srvLast = JSONObject().put("file", f.name).put("bytes", n - left).put("ms", ms).put("kbps", if (ms > 0) (n - left) * 8 / ms else 0)
                    .put("peer", s.inetAddress?.hostAddress ?: "").put("link", linkJson())
            }
            else -> reply(404, "Not Found", "{\"ok\":false,\"code\":\"NO_ROUTE\"}")
        }
    }

    // 传文件时关掉 Wi-Fi 省电模式（低延迟锁 + 高性能锁；传完就放），引用计数
    private var fastN = 0
    private var fastLocks: List<WifiManager.WifiLock> = emptyList()
    @Suppress("DEPRECATION")
    @Synchronized
    private fun wifiFast(on: Boolean) {
        if (on) {
            if (fastN++ == 0) fastLocks = listOfNotNull(
                runCatching { wm.createWifiLock(WifiManager.WIFI_MODE_FULL_HIGH_PERF, "glassear:rec-pull") }.getOrNull(),
                if (Build.VERSION.SDK_INT >= 29) runCatching { wm.createWifiLock(WifiManager.WIFI_MODE_FULL_LOW_LATENCY, "glassear:rec-pull-ll") }.getOrNull() else null,
            ).onEach { l -> runCatching { l.setReferenceCounted(false); l.acquire() } }
        } else if (fastN > 0 && --fastN == 0) { fastLocks.forEach { l -> runCatching { l.release() } }; fastLocks = emptyList() }
    }

    /** 眼镜当前 Wi-Fi 连接的频段 / 协商速率（判断是 2.4G 还是 5G、速率上限在哪） */
    @Suppress("DEPRECATION")
    private fun linkJson(): JSONObject = runCatching {
        val i = wm.connectionInfo
        JSONObject().put("freq_mhz", i.frequency).put("link_mbps", i.linkSpeed).put("rssi", i.rssi)
            .put("tx_mbps", if (Build.VERSION.SDK_INT >= 29) i.txLinkSpeedMbps else -1).put("rx_mbps", if (Build.VERSION.SDK_INT >= 29) i.rxLinkSpeedMbps else -1)
    }.getOrElse { JSONObject().put("err", it.message) }

    // ------------------------------------------------------------------ P2P（眼镜建组）

    private fun p2pUp(): JSONObject {
        if (Build.VERSION.SDK_INT < 29) return JSONObject().put("ok", false).put("code", "P2P").put("err", "系统太老（要安卓 10+）")
        val o = JSONObject()
        try {
            wifiOn(8000)?.let { return JSONObject().put("ok", false).put("code", "P2P").put("err", "Wi-Fi 开不了：$it") }
            val m = p2p ?: (app.getSystemService(Context.WIFI_P2P_SERVICE) as? WifiP2pManager)
                ?: return JSONObject().put("ok", false).put("code", "P2P").put("err", "没有 Wi-Fi P2P")
            p2p = m
            val ch = p2pCh ?: m.initialize(app, Looper.getMainLooper(), null).also { p2pCh = it }
            // 先拆旧组（自己上次建的 / 系统同步留下的都拆掉，拆不掉不要紧）
            val l0 = CountDownLatch(1)
            m.removeGroup(ch, object : WifiP2pManager.ActionListener {
                override fun onSuccess() { l0.countDown() }
                override fun onFailure(r: Int) { l0.countDown() }
            })
            l0.await(3, TimeUnit.SECONDS)
            val name = "DIRECT-ge-" + hex(2)
            val pass = hex(6)
            val cfg = WifiP2pConfig.Builder().setNetworkName(name).setPassphrase(pass).enablePersistentMode(false)
                .setGroupOperatingBand(WifiP2pConfig.GROUP_OWNER_BAND_AUTO).build()
            val l = CountDownLatch(1)
            var fail: Int? = null
            m.createGroup(ch, cfg, object : WifiP2pManager.ActionListener {
                override fun onSuccess() { l.countDown() }
                override fun onFailure(r: Int) { fail = r; l.countDown() }
            })
            if (!l.await(6, TimeUnit.SECONDS)) return o.put("ok", false).put("code", "P2P").put("err", "createGroup 6 秒没回")
            fail?.let { return o.put("ok", false).put("code", "P2P").put("err", "createGroup 失败 reason=$it（0 内部错 / 1 不支持 / 2 忙）") }
            // 等组信息和组主地址
            var iface = ""; var ssid = name; var pw = pass; var freq = 0
            val until = SystemClock.elapsedRealtime() + 8000
            var ip: String? = null
            while (SystemClock.elapsedRealtime() < until && ip == null) {
                val gl = CountDownLatch(1)
                m.requestGroupInfo(ch) { g -> if (g != null) { iface = g.`interface` ?: ""; ssid = g.networkName ?: name; pw = g.passphrase ?: pass; freq = runCatching { g.frequency }.getOrDefault(0) }; gl.countDown() }
                gl.await(2, TimeUnit.SECONDS)
                if (iface.isNotEmpty()) ip = runCatching { NetworkInterface.getByName(iface)?.inetAddresses?.toList()?.firstOrNull { it is Inet4Address }?.hostAddress }.getOrNull()
                if (ip == null) Thread.sleep(300)
            }
            val srvJ = srvStart()
            p2pInfo = JSONObject().put("ssid", ssid).put("iface", iface).put("go_ip", ip ?: "192.168.49.1").put("freq", freq)
            return o.put("ok", true).put("ssid", ssid).put("pass", pw).put("iface", iface).put("go_ip", ip ?: "192.168.49.1").put("ip_seen", ip != null)
                .put("freq", freq).put("port", PORT).put("tok", srvJ.optString("tok"))
        } catch (t: SecurityException) {
            return o.put("ok", false).put("code", "P2P_PERM").put("err", "没权限：${t.message}（安卓 14 + target 28 要定位权限）")
        } catch (t: Throwable) {
            return o.put("ok", false).put("code", "P2P").put("err", "${t.javaClass.simpleName}: ${t.message}")
        }
    }

    private fun p2pDown(): JSONObject {
        val m = p2p; val ch = p2pCh
        p2pInfo = null
        if (m == null || ch == null) return JSONObject().put("ok", true).put("note", "没开过")
        val l = CountDownLatch(1)
        runCatching {
            m.removeGroup(ch, object : WifiP2pManager.ActionListener {
                override fun onSuccess() { l.countDown() }
                override fun onFailure(r: Int) { l.countDown() }
            })
        }
        l.await(3, TimeUnit.SECONDS)
        return JSONObject().put("ok", true).put("wifi_restored_off", restoreWifi())
    }

    /** P2P 拆了、也没连手机热点：Wi-Fi 原来是关的就关回去（省电）。 */
    @Suppress("DEPRECATION")
    private fun restoreWifi(): Boolean {
        if (p2pInfo != null || joinedNetId >= 0 || homeNetId >= 0) return false
        val was = wifiWasOn ?: return false
        wifiWasOn = null
        if (was) return false
        runCatching { wm.setWifiEnabled(false) }
        return true
    }

    // ------------------------------------------------------------------ 2b. 连手机的本地热点

    private val wm by lazy { app.applicationContext.getSystemService(Context.WIFI_SERVICE) as WifiManager }
    @Volatile private var wifiWasOn: Boolean? = null
    @Volatile private var joinedNetId = -1
    @Volatile private var joinInfo: JSONObject? = null
    /** 长期连着的网络（常用 Wi-Fi，/ear/rec/wifi 连的）：拉完不断开、不关 Wi-Fi；临时连手机热点拉完会切回它 */
    private val prefs by lazy { app.applicationContext.getSharedPreferences("rec_net", Context.MODE_PRIVATE) }
    /** 记在 prefs 里：系统会一直存着我们加的这条网络，App 重启后也要认得它（关的时候才删得掉） */
    private var homeNetId: Int
        get() = prefs.getInt("home_id", -1)
        set(v) { prefs.edit().putInt("home_id", v).apply() }
    @Volatile private var homeInfo: JSONObject? = null

    /** 打开 Wi-Fi（target 28 还能用 setWifiEnabled），记下原来开没开，拉完恢复。 */
    @Suppress("DEPRECATION")
    private fun wifiOn(waitMs: Long): String? {
        if (wifiWasOn == null) wifiWasOn = wm.isWifiEnabled
        if (wm.isWifiEnabled) return null
        val r = runCatching { wm.setWifiEnabled(true) }.getOrElse { return "setWifiEnabled 异常 ${it.message}" }
        if (!r) return "setWifiEnabled(true) 被系统拒绝"
        val until = SystemClock.elapsedRealtime() + waitMs
        while (SystemClock.elapsedRealtime() < until) { if (wm.isWifiEnabled) return null; Thread.sleep(200) }
        return "${waitMs}ms Wi-Fi 没开起来"
    }

    /** sec：手机热点的安全类型（SoftApConfiguration：0 开放 / 1 WPA2 / 2 WPA3 过渡 / 3 WPA3）；prefix：手机热点网段前缀（如 "192.168.43."），
     *  只认这个网段的地址，免得眼镜先连上以前存过的 Wi-Fi 被当成连好了。 */
    @Suppress("DEPRECATION")
    private fun join(ssid: String, pass: String, sec: Int, prefix: String, waitMs: Long, keep: Boolean = false): JSONObject {
        val o = JSONObject()
        if (ssid.isBlank()) return o.put("ok", false).put("code", "JOIN").put("err", "缺 ssid")
        val t0 = SystemClock.elapsedRealtime()
        wifiOn(8000)?.let { return o.put("ok", false).put("code", "JOIN").put("err", it) }
        try {
            val c = android.net.wifi.WifiConfiguration()
            c.SSID = "\"" + ssid + "\""
            if (pass.isEmpty() || sec == 0) c.allowedKeyManagement.set(android.net.wifi.WifiConfiguration.KeyMgmt.NONE)
            else {
                c.preSharedKey = "\"" + pass + "\""
                if (sec == 3 && Build.VERSION.SDK_INT >= 30) c.setSecurityParams(android.net.wifi.WifiConfiguration.SECURITY_TYPE_SAE)
                else c.allowedKeyManagement.set(android.net.wifi.WifiConfiguration.KeyMgmt.WPA_PSK)
            }
            // 先把上一条我们加的临时网络撤掉（换网络 / 从热点换到常用 Wi-Fi）
            joinedNetId.takeIf { it >= 0 }?.let { old -> runCatching { wm.disableNetwork(old); wm.removeNetwork(old) } }
            joinedNetId = -1; joinInfo = null
            if (keep) homeNetId.takeIf { it >= 0 }?.let { old -> runCatching { wm.disableNetwork(old); wm.removeNetwork(old) } }
            val id = wm.addNetwork(c)
            if (id < 0) return o.put("ok", false).put("code", "JOIN").put("err", "addNetwork 失败（$id）")
            if (keep) { homeNetId = id; homeInfo = null; wifiWasOn = true }   // 长期连着的：以后也别把 Wi-Fi 关回去
            else joinedNetId = id
            if (!wm.enableNetwork(id, true)) return o.put("ok", false).put("code", "JOIN").put("err", "enableNetwork 失败")
            runCatching { wm.reconnect() }
            // 等 wlan 拿到地址（地址在热点那个网段）
            var ip: String? = null; var ifn = ""
            val until = SystemClock.elapsedRealtime() + waitMs
            while (SystemClock.elapsedRealtime() < until && ip == null) {
                runCatching {
                    for (ni in NetworkInterface.getNetworkInterfaces()) {
                        if (!ni.isUp || ni.isLoopback || !ni.name.startsWith("wlan")) continue
                        ni.inetAddresses.toList().firstOrNull { it is Inet4Address && (prefix.isBlank() || it.hostAddress?.startsWith(prefix) == true) }
                            ?.let { ip = it.hostAddress; ifn = ni.name }
                    }
                }
                if (ip == null) Thread.sleep(300)
            }
            if (ip == null) return o.put("ok", false).put("code", "JOIN").put("err", "${waitMs}ms 没拿到地址").put("ips", ips())
            val srvJ = srvStart()
            val info = JSONObject().put("ssid", ssid).put("ip", ip).put("if", ifn)
            if (keep) { homeInfo = info; prefs.edit().putString("home_ssid", ssid).apply() } else joinInfo = info
            return o.put("ok", true).put("ip", ip).put("if", ifn).put("port", PORT).put("tok", srvJ.optString("tok")).put("link", linkJson())
                .put("join_ms", SystemClock.elapsedRealtime() - t0).put("wifi_was_on", wifiWasOn)
        } catch (t: Throwable) {
            return o.put("ok", false).put("code", "JOIN").put("err", "${t.javaClass.simpleName}: ${t.message}")
        }
    }

    @Suppress("DEPRECATION")
    private fun leave(force: Boolean = false): JSONObject {
        val id = joinedNetId
        joinedNetId = -1; joinInfo = null
        if (id >= 0) runCatching { wm.disableNetwork(id); wm.removeNetwork(id) }
        val home = homeNetId
        if (home >= 0) {
            if (force) { runCatching { wm.disableNetwork(home); wm.removeNetwork(home) }; homeNetId = -1; homeInfo = null; wifiWasOn = false }
            else { runCatching { wm.enableNetwork(home, true); wm.reconnect() }
                return JSONObject().put("ok", true).put("removed", id).put("home_kept", homeInfo?.optString("ssid") ?: "") }
        }
        return JSONObject().put("ok", true).put("removed", id).put("wifi_restored_off", restoreWifi())
    }

    fun shutdown() {
        xfers.values.forEach { it.cancel = true }
        srvStop("shutdown")
        runCatching { p2pDown() }
        runCatching { leave() }
    }
}
