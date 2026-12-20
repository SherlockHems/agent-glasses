package dev.agentglasses.phone

import android.content.Context
import android.net.wifi.WifiManager
import android.net.wifi.p2p.WifiP2pConfig
import android.net.wifi.p2p.WifiP2pManager
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import dev.agentglasses.proto.RecProto
import org.json.JSONArray
import org.json.JSONObject
import java.io.IOException
import java.io.InputStream
import java.net.Inet4Address
import java.net.NetworkInterface
import java.net.URLEncoder
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.CountDownLatch
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicLong

/**
 * 0.7.6 第一视角录像：/ear/rec/… 路由的手机这头。
 * 开录 / 停录 / 状态 / 列表 / 删除 = 转眼镜 {"cmd":"rec","op":...}（GlassEar ≥ 0.5.5）。
 * 拉文件 GET /ear/rec/file 三条路按顺序试（via=auto）：
 *   lan  —— 眼镜开 HTTP（RecNet，端口 8849 + 口令），手机直连眼镜的局域网地址（同一个 Wi-Fi）
 *   p2p  —— 眼镜 Wi-Fi P2P 建组，手机按网络名 + 口令加入，再走眼镜 HTTP；拉完 60 秒没新请求就拆组（省电）
 *   ap   —— 手机开本地热点（LocalOnlyHotspot，随机名 + 口令），眼镜连上来，再走眼镜 HTTP；拉完 60 秒没新请求就关热点、
 *           眼镜断开并把 Wi-Fi 关回原样。眼镜没有定位权限时 P2P 建不了组，这条是实际能用的快路
 *   link —— 现有眼镜↔手机链路分块传（rec_chunk），慢但一定在
 * 实际走了哪条、多快：/ear/rec/status 的 pull_via / pull_kbps。
 */
class RecPull(private val svc: GlassService) {

    @Volatile var pullVia = ""; private set
    @Volatile var pullKbps = 0L; private set
    @Volatile private var lastPull: JSONObject? = null
    @Volatile private var lastTry: JSONArray? = null
    private val xidSeq = AtomicLong(System.currentTimeMillis() % 1_000_000L * 100)
    private val streams = ConcurrentHashMap<Long, LinkStream>()
    @Volatile private var http: JSONObject? = null       // 眼镜 HTTP {port, tok, ips}
    @Volatile private var p2pGlass: JSONObject? = null   // 眼镜建的组
    @Volatile private var p2pJoined = false
    @Volatile private var lastFileAt = 0L
    @Volatile private var inFlight = 0
    @Volatile private var lohs: WifiManager.LocalOnlyHotspotReservation? = null
    @Volatile private var apGlass: JSONObject? = null      // 眼镜连上热点后的 {ip, port, tok}
    @Volatile private var fastOk = ""                      // 上次成功的快路（lan / p2p / ap），先试它
    private var p2pMgr: WifiP2pManager? = null
    private var p2pCh: WifiP2pManager.Channel? = null

    // ------------------------------------------------------------------ 转眼镜

    private fun glass(op: String, extra: JSONObject = JSONObject(), waitMs: Long = 4000): JSONObject {
        val cmd = JSONObject(extra.toString()).put("cmd", "rec").put("op", op)
        val r = svc.earCmd(cmd, null, null, waitMs)
        val gr = r.optJSONObject("glass_reply")
        gr?.optJSONObject("rec")?.let { return it }
        if (gr != null) {
            val e = gr.optString("err")
            return JSONObject().put("ok", false).put("code", if (e.contains("未知指令")) "GLASS_UNSUPPORTED" else "GLASS_ERR")
                .put("err", if (e.contains("未知指令")) "眼镜端 GlassEar 太老（要 ≥ 0.5.5）：POST /ear/install" else e)
        }
        return JSONObject().put("ok", false).put("code", r.optString("code").ifBlank { "NO_REPLY" })
            .put("err", r.optString("message").ifBlank { r.optString("glass_reply_note") })
    }

    fun start(p: JSONObject): JSONObject = glass("start", p, 12_000)
    fun stop(): JSONObject = glass("stop", JSONObject(), 12_000)
    fun list(): JSONObject = glass("list", JSONObject(), 8000)
    fun delete(id: String): JSONObject = glass("delete", JSONObject().put("id", id), 8000)

    /** {"on":true}：打开眼镜 Wi-Fi、等它连上已存的 Wi-Fi，回 lan_url（Mac 同网直拉，实测 17 MB/s）；{"on":false}：关回去。
     *  {"ssid","pass"}：眼镜长期连这个 Wi-Fi（keep）；{"off":true}：断开并删掉。 */
    fun homeWifi(b: JSONObject): JSONObject {
        if (b.has("on")) {
            http = null
            return if (b.optBoolean("on")) glass("wifi_up", JSONObject().put("wait_ms", b.optLong("wait_ms", 20_000)), b.optLong("wait_ms", 20_000) + 15_000)
            else glass("wifi_down", JSONObject().put("force", b.optBoolean("force")), 8000)
        }
        if (b.optBoolean("off")) { http = null; if (fastOk == "lan") fastOk = ""; return glass("leave", JSONObject().put("force", true), 8000) }
        val ssid = b.optString("ssid").trim()
        if (ssid.isEmpty()) return JSONObject().put("ok", false).put("code", "BAD_REQ").put("err", "缺 ssid")
        val r = glass("join", JSONObject().put("ssid", ssid).put("pass", b.optString("pass")).put("sec", b.optInt("sec", 1))
            .put("keep", true).put("wait_ms", 25_000), 40_000)
        r.remove("tok")
        http = null
        if (r.optBoolean("ok")) fastOk = "lan"
        return r
    }

    fun status(): JSONObject = glass("status").put("pull_via", pullVia).put("pull_kbps", pullKbps)
        .put("last_pull", lastPull ?: JSONObject.NULL).put("last_try", lastTry ?: JSONObject.NULL)
        .put("p2p_joined", p2pJoined).put("ap_on", lohs != null).put("ap_glass", apGlass?.let { JSONObject().put("ip", it.optString("ip")).put("ssid", it.optString("ssid")) } ?: JSONObject.NULL)
        .put("fast_path", fastOk).put("phone_ips", localIps())

    // ------------------------------------------------------------------ 拉文件

    /** 打开一个文件流。成功：src 非空；失败：json（code / err）。 */
    class Src(val ins: InputStream, val len: Long, val start: Long, val end: Long, val total: Long, val via: String)

    fun open(id: String, name: String, range: String?, via: String): Pair<Src?, JSONObject> {
        val st = glass("stat", JSONObject().put("id", id).put("name", name))
        if (!st.optBoolean("ok")) return Pair(null, st)
        val total = st.optLong("bytes")
        val r = RecProto.parseRange(range, total)
        val a = r?.get(0) ?: 0L
        val e = r?.get(1) ?: (total - 1)
        val tries = JSONArray()
        lastTry = tries
        if (total == 0L) return Pair(Src(java.io.ByteArrayInputStream(ByteArray(0)), 0, 0, -1, 0, "none"), JSONObject().put("ok", true))
        val order = ArrayList(listOf("lan", "p2p", "ap"))
        if (fastOk in order) { order.remove(fastOk); order.add(0, fastOk) }
        for (w in order) {
            if (via != "auto" && via != w) continue
            tryHttp(id, name, a, e, total, w, tries)?.let { fastOk = w; return Pair(it, JSONObject().put("ok", true).put("tries", tries)) }
        }
        if (via == "auto" || via == "link") {
            val s = LinkStream(id, name, a, e + 1)
            val err = s.begin()
            if (err == null) {
                tries.put(JSONObject().put("via", "link").put("ok", true))
                return Pair(Src(Meter(s, "link", e - a + 1), e - a + 1, a, e, total, "link"), JSONObject().put("ok", true).put("tries", tries))
            }
            tries.put(JSONObject().put("via", "link").put("ok", false).put("err", err))
        }
        return Pair(null, JSONObject().put("ok", false).put("code", "PULL_FAILED").put("err", "三条路都没通").put("tries", tries))
    }

    private fun tryHttp(id: String, name: String, a: Long, e: Long, total: Long, tag: String, tries: JSONArray): Src? {
        val p2p = tag != "lan"
        val info: JSONObject
        val hosts = ArrayList<String>()
        if (tag == "ap") {
            val g = apGlass?.takeIf { lohs != null } ?: run {
                val (r, err) = apUp()
                if (r == null) { tries.put(JSONObject().put("via", tag).put("ok", false).put("err", err)); return null }
                r
            }
            info = g
            hosts.add(g.optString("ip"))
        } else if (p2p) {
            val g = p2pGlass?.takeIf { p2pJoined } ?: run {
                val r = glass("p2p", JSONObject().put("on", true), 20_000)
                if (!r.optBoolean("ok")) {
                    tries.put(JSONObject().put("via", tag).put("ok", false).put("step", "glass_group").put("err", r.optString("err") +
                        if (r.optString("err").contains("reason=0")) "（眼镜没定位权限时系统就回这个：GlassEar 只有 target 28，建 P2P 组要 ACCESS_FINE_LOCATION）" else ""))
                    glass("p2p", JSONObject().put("on", false))     // 让眼镜把为 P2P 打开的 Wi-Fi 关回去
                    return null
                }
                val err = p2pJoin(r.optString("ssid"), r.optString("pass"), 20_000)
                if (err != null) { tries.put(JSONObject().put("via", tag).put("ok", false).put("step", "phone_join").put("err", err).put("ssid", r.optString("ssid"))); glass("p2p", JSONObject().put("on", false)); return null }
                p2pGlass = r; r
            }
            info = g
            hosts.add(g.optString("go_ip", "192.168.49.1"))
        } else {
            val h = http ?: glass("srv", JSONObject().put("on", true)).also { if (it.optBoolean("ok")) http = it }
            if (!h.optBoolean("ok")) { tries.put(JSONObject().put("via", tag).put("ok", false).put("err", h.optString("err"))); return null }
            info = h
            val ips = h.optJSONArray("ips") ?: JSONArray()
            for (i in 0 until ips.length()) {
                val o = ips.getJSONObject(i)
                val ip = o.optString("ip")
                if (ip.isNotBlank() && !ip.startsWith("192.168.49.")) hosts.add(ip)
            }
            if (hosts.isEmpty()) { tries.put(JSONObject().put("via", tag).put("ok", false).put("err", "眼镜没有局域网地址（没连 Wi-Fi）").put("ips", ips)); return null }
        }
        for (host in hosts) {
            val path = "/f?id=${enc(id)}&name=${enc(name)}&tok=${enc(info.optString("tok"))}"
            try {
                // 裸 socket 发 HTTP/1.1：targetSdk 35 默认禁明文 HttpURLConnection，眼镜这台小服务器又只在局域网里，不值得为它全局放开明文
                val sk = java.net.Socket()
                sk.connect(java.net.InetSocketAddress(host, info.optInt("port", 8849)), if (p2p) 5000 else 1500)
                sk.soTimeout = 20_000
                sk.receiveBufferSize = 1 shl 20
                sk.getOutputStream().apply {
                    write("GET $path HTTP/1.1\r\nHost: $host\r\nRange: bytes=$a-$e\r\nConnection: close\r\n\r\n".toByteArray()); flush()
                }
                val ins = java.io.BufferedInputStream(sk.getInputStream(), 256 * 1024)
                val status = readHttpLine(ins) ?: ""
                val code = status.split(' ').getOrNull(1)?.toIntOrNull() ?: 0
                while (true) { val h = readHttpLine(ins) ?: break; if (h.isEmpty()) break }
                if (code == 403) { http = null; p2pGlass = null; apGlass = null }
                if (code != 200 && code != 206) { tries.put(JSONObject().put("via", tag).put("host", host).put("ok", false).put("err", "HTTP $code")); runCatching { sk.close() }; continue }
                tries.put(JSONObject().put("via", tag).put("host", host).put("ok", true))
                val len = e - a + 1
                return Src(Meter(ins, "$tag:$host", len) { runCatching { sk.close() } }, len, a, e, total, tag)
            } catch (t: Throwable) {
                tries.put(JSONObject().put("via", tag).put("host", host).put("ok", false).put("err", "${t.javaClass.simpleName}: ${t.message}"))
            }
        }
        if (!p2p) http = null
        if (tag == "ap") apDown("连不上眼镜 HTTP")
        return null
    }

    private fun enc(s: String) = URLEncoder.encode(s, "UTF-8")

    private fun readHttpLine(ins: InputStream): String? {
        val sb = StringBuilder()
        while (true) {
            val c = ins.read()
            if (c < 0) return if (sb.isEmpty()) null else sb.toString()
            if (c == '\n'.code) return sb.toString().trimEnd('\r')
            sb.append(c.toChar())
            if (sb.length > 8192) return sb.toString()
        }
    }

    /** 计数 + 测速的包装流；读完 / 关掉时记 pull_via / pull_kbps。 */
    private inner class Meter(private val inner: InputStream, private val via: String, private val want: Long, private val onClose: () -> Unit = {}) : InputStream() {
        private val t0 = SystemClock.elapsedRealtime()
        private var n = 0L
        private var done = false
        init { synchronized(this@RecPull) { inFlight++ } }
        override fun read(): Int { val b = ByteArray(1); val k = read(b, 0, 1); return if (k <= 0) -1 else b[0].toInt() and 0xFF }
        override fun read(b: ByteArray, off: Int, len: Int): Int {
            val k = inner.read(b, off, len)
            if (k > 0) n += k
            if (k < 0 || n >= want) finish()
            return k
        }
        private fun finish() {
            if (done) return
            done = true
            val ms = maxOf(1L, SystemClock.elapsedRealtime() - t0)
            pullVia = via; pullKbps = n * 8 / ms
            lastPull = JSONObject().put("via", via).put("bytes", n).put("want", want).put("ms", ms).put("kbps", pullKbps)
                .put("mb_per_s", Math.round(n / 1048.576 / ms * 100) / 100.0)
            AppState.log("rec", "拉文件 $via ${n}/${want} 字节 ${ms}ms ${pullKbps}kbps")
            lastFileAt = SystemClock.elapsedRealtime()
            synchronized(this@RecPull) { if (--inFlight < 0) inFlight = 0 }
            scheduleP2pDown()
        }
        override fun close() { finish(); runCatching { inner.close() }; runCatching { onClose() } }
    }

    // ------------------------------------------------------------------ 链路分块

    fun onChunk(j: JSONObject, bin: ByteArray?) {
        streams[j.optLong("xid")]?.onChunk(j, bin)
    }

    private inner class LinkStream(val id: String, val name: String, val a: Long, val end: Long) : InputStream() {
        private val chunk = 32768
        private val window = 1L shl 20
        @Volatile private var xid = 0L
        @Volatile private var expect = a
        @Volatile private var acked = a
        private val q = LinkedBlockingQueue<Any>()
        private var cur: ByteArray? = null
        private var curOff = 0
        private var pos = a
        private var retries = 0

        /** 发 read 指令；返回 null = 眼镜接了。 */
        fun begin(): String? {
            streams.remove(xid)
            xid = xidSeq.incrementAndGet()
            streams[xid] = this
            expect = pos; acked = pos
            q.clear(); cur = null
            val r = glass("read", JSONObject().put("id", id).put("name", name).put("off", pos).put("len", end - pos).put("xid", xid)
                .put("chunk", chunk).put("window", window), 5000)
            return if (r.optBoolean("ok")) null else r.optString("err").ifBlank { r.optString("code") }
        }

        fun onChunk(j: JSONObject, bin: ByteArray?) {
            if (j.optLong("xid") != xid) return
            if (j.has("err")) { q.put(IOException("眼镜：" + j.optString("err"))); return }
            val off = j.optLong("off"); val n = j.optInt("n")
            if (bin == null || bin.size != n) { q.put(Gap(off)); return }
            if (off != expect) { q.put(Gap(off)); return }
            expect = off + n
            q.put(bin)
            if (expect - acked >= window / 2 || expect >= end) {
                acked = expect
                svc.ear.send(JSONObject().put("cmd", "rec").put("op", "read_ack").put("xid", xid).put("got", expect), quiet = true)
            }
        }

        private inner class Gap(val off: Long)

        override fun read(): Int { val b = ByteArray(1); val k = read(b, 0, 1); return if (k <= 0) -1 else b[0].toInt() and 0xFF }

        override fun read(b: ByteArray, off: Int, len: Int): Int {
            if (pos >= end) return -1
            while (cur == null || curOff >= cur!!.size) {
                val x = q.poll(25, TimeUnit.SECONDS)
                when (x) {
                    is ByteArray -> { cur = x; curOff = 0 }
                    is IOException -> throw x
                    else -> {
                        // 超时或缺块：从当前位置重新要（最多 5 次）
                        if (++retries > 5) throw IOException("链路分块：重试 5 次仍不完整（停在 $pos）")
                        AppState.log("rec", "链路分块 ${if (x == null) "25 秒没数据" else "缺块"}，从 $pos 重新要（第 $retries 次）")
                        begin()?.let { throw IOException("重新要失败：$it") }
                    }
                }
            }
            val c = cur!!
            val k = minOf(len, c.size - curOff)
            System.arraycopy(c, curOff, b, off, k)
            curOff += k; pos += k
            return k
        }

        override fun close() {
            streams.remove(xid)
            if (pos < end) runCatching { svc.ear.send(JSONObject().put("cmd", "rec").put("op", "read_cancel").put("xid", xid), quiet = true) }
        }
    }

    // ------------------------------------------------------------------ P2P（手机加入眼镜建的组）

    private fun p2pJoin(ssid: String, pass: String, waitMs: Long): String? {
        if (ssid.isBlank() || pass.isBlank()) return "眼镜没给网络名 / 口令"
        try {
            val m = p2pMgr ?: (svc.getSystemService(Context.WIFI_P2P_SERVICE) as? WifiP2pManager) ?: return "手机没有 Wi-Fi P2P"
            p2pMgr = m
            val ch = p2pCh ?: m.initialize(svc, Looper.getMainLooper(), null).also { p2pCh = it }
            val cfg = WifiP2pConfig.Builder().setNetworkName(ssid).setPassphrase(pass).build()
            val l = CountDownLatch(1)
            var fail: Int? = null
            m.connect(ch, cfg, object : WifiP2pManager.ActionListener {
                override fun onSuccess() { l.countDown() }
                override fun onFailure(r: Int) { fail = r; l.countDown() }
            })
            if (!l.await(8, TimeUnit.SECONDS)) return "connect 8 秒没回"
            fail?.let { return "connect 失败 reason=$it" }
            val until = SystemClock.elapsedRealtime() + waitMs
            while (SystemClock.elapsedRealtime() < until) {
                val gl = CountDownLatch(1)
                var formed = false
                m.requestConnectionInfo(ch) { info -> formed = info?.groupFormed == true && info.groupOwnerAddress != null; gl.countDown() }
                gl.await(2, TimeUnit.SECONDS)
                if (formed && localIps().toString().contains("192.168.49.")) { p2pJoined = true; AppState.log("rec", "P2P：加入眼镜的组 $ssid"); return null }
                Thread.sleep(500)
            }
            return "${waitMs}ms 没连上组"
        } catch (t: SecurityException) {
            return "没权限：${t.message}（adb shell pm grant dev.agentglasses.phone android.permission.NEARBY_WIFI_DEVICES）"
        } catch (t: Throwable) {
            return "${t.javaClass.simpleName}: ${t.message}"
        }
    }

    private fun scheduleP2pDown() {
        if (!p2pJoined && lohs == null) return
        Thread({
            Thread.sleep(60_000)
            if (inFlight == 0 && SystemClock.elapsedRealtime() - lastFileAt >= 59_000) {
                if (p2pJoined) p2pDown("拉完 60 秒没新请求")
                if (lohs != null) apDown("拉完 60 秒没新请求")
            }
        }, "rec-p2p-idle").apply { isDaemon = true }.start()
    }

    // ------------------------------------------------------------------ 本地热点（眼镜连手机）

    @Suppress("DEPRECATION")
    private fun apUp(): Pair<JSONObject?, String> {
        val t0 = SystemClock.elapsedRealtime()
        try {
            val wm = svc.applicationContext.getSystemService(WifiManager::class.java) ?: return Pair(null, "手机没有 WifiManager")
            val before = localIps().toString()
            val l = CountDownLatch(1)
            var res: WifiManager.LocalOnlyHotspotReservation? = null
            var fail: Int? = null
            wm.startLocalOnlyHotspot(object : WifiManager.LocalOnlyHotspotCallback() {
                override fun onStarted(r: WifiManager.LocalOnlyHotspotReservation) { res = r; l.countDown() }
                override fun onFailed(reason: Int) { fail = reason; l.countDown() }
                override fun onStopped() { lohs = null; apGlass = null }
            }, Handler(Looper.getMainLooper()))
            if (!l.await(12, TimeUnit.SECONDS)) return Pair(null, "热点 12 秒没开起来")
            fail?.let { return Pair(null, "开热点失败 reason=$it（1 没信道 / 2 通用错 / 3 不兼容模式 / 4 被热点共享占着）") }
            val r = res ?: return Pair(null, "热点没回 reservation")
            lohs = r
            val c = r.softApConfiguration
            val ssid = c.ssid ?: ""
            val pass = c.passphrase ?: ""
            val sec = c.securityType
            // 手机热点那张网卡的地址（开热点后新冒出来的那个）→ 网段前缀
            var prefix = ""
            val until = SystemClock.elapsedRealtime() + 4000
            while (prefix.isEmpty() && SystemClock.elapsedRealtime() < until) {
                val now = localIps()
                for (i in 0 until now.length()) {
                    val s = now.getString(i)
                    val ip = s.substringAfter(':')
                    if (!before.contains(s) && !s.startsWith("tun") && !s.startsWith("ccmni") && !s.startsWith("rmnet")) prefix = ip.substringBeforeLast('.') + "."
                }
                if (prefix.isEmpty()) Thread.sleep(200)
            }
            AppState.log("rec", "热点开了：$ssid sec=$sec 网段 $prefix（${SystemClock.elapsedRealtime() - t0}ms）")
            val j = glass("join", JSONObject().put("ssid", ssid).put("pass", pass).put("sec", sec).put("prefix", prefix).put("wait_ms", 25_000), 40_000)
            if (!j.optBoolean("ok")) { apDown("眼镜没连上"); return Pair(null, "眼镜连热点失败：${j.optString("err")}") }
            j.put("ssid", ssid).put("up_ms", SystemClock.elapsedRealtime() - t0)
            apGlass = j
            AppState.log("rec", "眼镜连上热点：${j.optString("ip")}（${j.optLong("up_ms")}ms）")
            return Pair(j, "")
        } catch (t: SecurityException) {
            apDown("没权限")
            return Pair(null, "没权限：${t.message}（adb shell pm grant dev.agentglasses.phone android.permission.NEARBY_WIFI_DEVICES）")
        } catch (t: Throwable) {
            apDown("异常")
            return Pair(null, "${t.javaClass.simpleName}: ${t.message}")
        }
    }

    fun apDown(why: String): JSONObject {
        val r = lohs
        lohs = null; apGlass = null
        if (fastOk == "ap") fastOk = ""
        val g = glass("leave", JSONObject(), 8000)
        runCatching { r?.close() }
        AppState.log("rec", "热点：关（$why）")
        return JSONObject().put("ok", true).put("glass", g).put("had_ap", r != null)
    }

    fun p2pDown(why: String): JSONObject {
        if (lohs != null) apDown(why)
        val m = p2pMgr; val ch = p2pCh
        if (m != null && ch != null) runCatching { m.removeGroup(ch, null) }
        p2pJoined = false
        p2pGlass = null
        AppState.log("rec", "P2P：拆组（$why）")
        return glass("p2p", JSONObject().put("on", false))
    }

    private fun localIps(): JSONArray {
        val a = JSONArray()
        runCatching {
            for (ni in NetworkInterface.getNetworkInterfaces()) {
                if (!ni.isUp || ni.isLoopback) continue
                for (ad in ni.inetAddresses) if (ad is Inet4Address) a.put("${ni.name}:${ad.hostAddress}")
            }
        }
        return a
    }
}
