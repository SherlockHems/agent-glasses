package dev.agentglasses.ear

import android.util.Base64
import android.util.Log
import com.rokid.cxr.CXRServiceBridge
import com.rokid.cxr.Caps
import org.json.JSONObject
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.atomic.AtomicLong

const val TAG = "GlassEar"

/**
 * 眼镜 ↔ 手机消息通道（CXR-S：CXRServiceBridge，经眼镜常驻服务 cxr-service 走蓝牙到手机 Hi Rokid）。
 *
 * 通道对应关系（依据官方 CXRLSample 和真机实测）：
 *  - 手机 sendCustomCmd(name, caps) → 眼镜 subscribe(name) 收到 onReceive(name, caps, bytes=null)：名字原样对上
 *    （官方 CXRLSample：手机发 "rk_custom_client"，眼镜 subscribe("rk_custom_client")）。
 *  - 眼镜 sendMessage(name, caps) → 手机 onCustomCmdResult(name, caps.serialize())（官方样例手机端 Caps.fromBytes(payload)）。
 * 名字对不上时的兜底：下行订阅一串候选名；上行心跳在所有候选名上各发一份，手机看哪个名字到了。
 *
 * 消息格式：Caps = ["json", JSON 字符串, (可选) 二进制]。二进制（音频）默认放在 Caps 第 3 个值里（uplink=caps）；
 * 另有 uplink=data（走 sendMessage 的 byte[] 参数）和 uplink=b64（base64 塞进 JSON），手机端三种都能解。
 */
object Proto {
    /** 下行（手机→眼镜）主名：官方样例同名。 */
    const val DOWN_PRIMARY = "rk_custom_client"
    /** 下行备选名：这个用「可回复」订阅（MsgReplyCallback），顺带测 reply 能不能回到手机。 */
    const val DOWN_REPLY = "glassear_cmd"
    /** 其余猜测名，普通订阅；收到任何一条都会回报 rx_name。 */
    val DOWN_GUESS = listOf("dev.agentglasses.ear", "glassear", "Custom_Cmd", "custom_cmd", "CustomCmd", "Custom_App", "custom_app", "cxrl_custom")

    /** 上行（眼镜→手机）主名：官方样例同名。 */
    const val UP_PRIMARY = "rk_custom_key"
    /** 上行候选名：心跳在这几个名字上各发一份。 */
    val UP_ALL = listOf("rk_custom_key", "glassear_evt", "dev.agentglasses.ear")
}

class Link(
    onMessage: (rxName: String, json: JSONObject?, dump: String, bin: ByteArray?, reply: CXRServiceBridge.Reply?) -> Unit,
    onStatus: (String) -> Unit,
) {
    /**
     * 收到手机消息（在 binder / native 线程上回调）。reply 只有 DOWN_REPLY 那个订阅才非空。
     * 0.3.2：可改绑（rebind）——一个进程只建一个 CXRServiceBridge（Link 由 Core.procLink 持有），
     * 引擎关掉又在同一进程里重建时，新引擎接管这个 Link，不再 new 第二个桥（实测第二个桥发出去的消息手机一条都收不到）。
     */
    @Volatile private var onMessage = onMessage
    @Volatile private var onStatus = onStatus
    /** 这个 Link 被几代引擎用过（1 = 只有建它的那代） */
    @Volatile var owners = 1
        private set

    fun rebind(
        onMessage: (rxName: String, json: JSONObject?, dump: String, bin: ByteArray?, reply: CXRServiceBridge.Reply?) -> Unit,
        onStatus: (String) -> Unit,
    ) {
        this.onMessage = onMessage
        this.onStatus = onStatus
        owners++
    }

    @Volatile var bridge: CXRServiceBridge? = null
        private set
    @Volatile var initError: String? = null
        private set
    val subResults = LinkedHashMap<String, Int>()

    /** 上行用哪个名字发事件 / 音频（手机可用 cfg 改）。 */
    @Volatile var upName = Proto.UP_PRIMARY
    /** caps | data | b64 */
    @Volatile var uplink = "caps"

    // 连接状态（StatusListener）
    @Volatile var connState = "未知"
    @Volatile var peer = ""
    @Volatile var artcHealth = -1f
    @Volatile var noise = Float.NaN

    // 统计
    val mseq = AtomicLong()
    val sentOk = AtomicLong()
    val sentFail = AtomicLong()
    val sentBytes = AtomicLong()
    @Volatile var lastRet = 0
    @Volatile var lastFailRet = 0
    @Volatile var sendNsTotal = 0L
    @Volatile var sendNsMax = 0L
    val rxCount = AtomicLong()
    val rxByName = ConcurrentHashMap<String, AtomicLong>()
    @Volatile var lastRxName = ""
    @Volatile var lastRxAt = 0L
    private val sendLock = Any()

    fun init() {
        try {
            val b = CXRServiceBridge()
            b.setStatusListener(object : CXRServiceBridge.StatusListener {
                override fun onConnected(name: String?, mac: String?, type: Int) {
                    connState = "已连"; peer = "${name ?: ""} type=$type"
                    onStatus("bridge onConnected $name $mac type=$type")
                }
                override fun onDisconnected() {
                    connState = "断开"
                    onStatus("bridge onDisconnected")
                }
                override fun onConnecting(name: String?, mac: String?, type: Int) {
                    connState = "连接中"
                    onStatus("bridge onConnecting $name type=$type")
                }
                override fun onARTCStatus(health: Float, reset: Boolean) { artcHealth = health }
                override fun onRokidAccountChanged(account: String?) { onStatus("bridge onRokidAccountChanged") }
                override fun onAudioNoise(level: Float) { noise = level }
            })
            val plain = object : CXRServiceBridge.MsgCallback {
                override fun onReceive(name: String?, args: Caps?, value: ByteArray?) = handle(name, args, value, null)
            }
            val withReply = object : CXRServiceBridge.MsgReplyCallback {
                override fun onReceive(name: String?, args: Caps?, value: ByteArray?, reply: CXRServiceBridge.Reply?) =
                    handle(name, args, value, reply)
            }
            synchronized(subResults) {
                subResults[Proto.DOWN_PRIMARY] = b.subscribe(Proto.DOWN_PRIMARY, plain)
                subResults[Proto.DOWN_REPLY] = b.subscribe(Proto.DOWN_REPLY, withReply)
                for (n in Proto.DOWN_GUESS) subResults[n] = b.subscribe(n, plain)
            }
            bridge = b
            Log.i(TAG, "bridge ok, subs=$subResults")
        } catch (t: Throwable) {
            initError = "${t.javaClass.simpleName}: ${t.message}"
            Log.e(TAG, "bridge init failed", t)
        }
    }

    /** 运行时追加订阅（手机 cfg 里给了新名字）。 */
    fun subscribeExtra(name: String): Int {
        val b = bridge ?: return -100
        synchronized(subResults) {
            subResults[name]?.let { if (it == 0) return -2 }
            val r = try {
                b.subscribe(name, object : CXRServiceBridge.MsgCallback {
                    override fun onReceive(name: String?, args: Caps?, value: ByteArray?) = handle(name, args, value, null)
                })
            } catch (t: Throwable) { -99 }
            subResults[name] = r
            return r
        }
    }

    private fun handle(name: String?, args: Caps?, value: ByteArray?, reply: CXRServiceBridge.Reply?) {
        val n = name ?: "?"
        rxCount.incrementAndGet()
        rxByName.getOrPut(n) { AtomicLong() }.incrementAndGet()
        lastRxName = n
        lastRxAt = System.currentTimeMillis()
        var json: JSONObject? = null
        var bin: ByteArray? = null
        val dump = StringBuilder()
        try {
            if (args != null) {
                dump.append("caps[").append(args.size()).append("]")
                for (i in 0 until args.size()) {
                    val v = args.at(i) ?: continue
                    when (v.type()) {
                        Caps.Value.TYPE_STRING -> {
                            val s = v.string ?: ""
                            dump.append(" s:").append(s.take(60))
                            if (json == null && s.trimStart().startsWith("{")) json = runCatching { JSONObject(s) }.getOrNull()
                        }
                        Caps.Value.TYPE_BINARY -> {
                            val b = v.binary
                            if (b != null) {
                                dump.append(" bin:").append(b.length)
                                if (bin == null) bin = b.data.copyOfRange(b.offset, b.offset + b.length)
                            }
                        }
                        Caps.Value.TYPE_INT32, Caps.Value.TYPE_UINT32 -> dump.append(" i:").append(v.int)
                        Caps.Value.TYPE_INT64, Caps.Value.TYPE_UINT64 -> dump.append(" l:").append(v.long)
                        else -> dump.append(" t:").append(v.type().code)
                    }
                }
            } else dump.append("caps=null")
            if (value != null) {
                dump.append(" bytes:").append(value.size)
                if (json == null) {
                    val s = runCatching { String(value, Charsets.UTF_8) }.getOrNull()
                    if (s != null && s.trimStart().startsWith("{")) json = runCatching { JSONObject(s) }.getOrNull()
                }
                if (json == null) {
                    // 也可能整段 bytes 就是一个 Caps
                    val c = runCatching { Caps.fromBytes(value) }.getOrNull()
                    if (c != null) for (i in 0 until c.size()) {
                        val v = c.at(i) ?: continue
                        if (v.type() == Caps.Value.TYPE_STRING) {
                            val s = v.string ?: ""
                            if (s.trimStart().startsWith("{")) { json = runCatching { JSONObject(s) }.getOrNull(); if (json != null) break }
                        }
                    }
                }
                if (bin == null && json == null) bin = value
            }
        } catch (t: Throwable) {
            dump.append(" decodeErr=").append(t.javaClass.simpleName)
        }
        onMessage(n, json, dump.toString(), bin, reply)
    }

    /** 发一条消息到手机。返回 sendMessage 的返回值（0=成功；-1 参数错；-3 内部错；-4 忙；-99 异常；-100 没 bridge）。 */
    fun send(json: JSONObject, bin: ByteArray? = null, name: String = upName): Int {
        val b = bridge ?: return -100
        json.put("mseq", mseq.incrementAndGet())
        json.put("up", name)
        val mode = uplink
        val t0 = System.nanoTime()
        val r = try {
            synchronized(sendLock) {
                val caps = Caps()
                caps.write("json")
                when {
                    bin == null -> { caps.write(json.toString()); b.sendMessage(name, caps) }
                    mode == "b64" -> {
                        json.put("b64", Base64.encodeToString(bin, Base64.NO_WRAP))
                        caps.write(json.toString()); b.sendMessage(name, caps)
                    }
                    mode == "data" -> { caps.write(json.toString()); b.sendMessage(name, caps, bin, 0, bin.size) }
                    else -> { caps.write(json.toString()); caps.write(bin); b.sendMessage(name, caps) }
                }
            }
        } catch (t: Throwable) {
            Log.e(TAG, "sendMessage($name) threw", t)
            -99
        }
        val dt = System.nanoTime() - t0
        sendNsTotal += dt
        if (dt > sendNsMax) sendNsMax = dt
        lastRet = r
        if (r == 0) {
            sentOk.incrementAndGet()
            sentBytes.addAndGet((bin?.size ?: 0).toLong())
        } else {
            sentFail.incrementAndGet()
            lastFailRet = r
        }
        return r
    }

    /** 在所有上行候选名上各发一份（心跳 / pong 用），返回 {name: ret}。 */
    fun sendAll(make: () -> JSONObject): JSONObject {
        val out = JSONObject()
        val names = LinkedHashSet(Proto.UP_ALL).apply { add(upName) }
        for (n in names) out.put(n, send(make(), null, n))
        return out
    }

    fun statsJson(): JSONObject {
        val ok = sentOk.get()
        val fail = sentFail.get()
        val total = ok + fail
        val rx = JSONObject()
        for ((k, v) in rxByName) rx.put(k, v.get())
        val subs = JSONObject()
        synchronized(subResults) { for ((k, v) in subResults) subs.put(k, v) }
        return JSONObject()
            .put("bridge", if (bridge != null) "ok" else "fail: $initError")
            .put("owners", owners)
            .put("conn", connState)
            .put("peer", peer)
            .put("artc_health", artcHealth.toDouble())
            .put("noise", if (noise.isNaN()) JSONObject.NULL else noise.toDouble())
            .put("up", upName)
            .put("uplink", uplink)
            .put("subs", subs)
            .put("sent_ok", ok)
            .put("sent_fail", fail)
            .put("sent_bin_bytes", sentBytes.get())
            .put("last_ret", lastRet)
            .put("last_fail_ret", lastFailRet)
            .put("send_ms_avg", if (total > 0) Math.round(sendNsTotal / 1e4 / total) / 100.0 else 0.0)
            .put("send_ms_max", Math.round(sendNsMax / 1e4) / 100.0)
            .put("rx", rxCount.get())
            .put("rx_by_name", rx)
            .put("last_rx_name", lastRxName)
            .put("last_rx_at", lastRxAt)
    }
}
