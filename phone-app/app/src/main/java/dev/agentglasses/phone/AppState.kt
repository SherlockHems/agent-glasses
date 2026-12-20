package dev.agentglasses.phone

import android.util.Log
import org.json.JSONArray
import org.json.JSONObject
import java.text.SimpleDateFormat
import java.util.ArrayDeque
import java.util.Date
import java.util.Locale

const val TAG = "GlassPhone"
const val HTTP_PORT = 8765

/** 带序号的环形缓冲：事件日志、SDK 日志都用它。线程安全。 */
class RingLog(private val capacity: Int) {
    data class Entry(val seq: Long, val ts: Long, val type: String, val msg: String)

    private val buf = ArrayDeque<Entry>(capacity)
    private var nextSeq = 1L

    @Synchronized
    fun add(type: String, msg: String): Entry {
        val e = Entry(nextSeq++, System.currentTimeMillis(), type, msg)
        if (buf.size >= capacity) buf.pollFirst()
        buf.addLast(e)
        (this as java.lang.Object).notifyAll()
        return e
    }

    /** 0.5.2 长轮询：seq 之后暂时没有新条目就最多等 waitMs（有新的立刻返回），出门走 Tailscale 时不用每 0.15 秒问一次。 */
    @Synchronized
    fun sinceWait(seq: Long, limit: Int, waitMs: Long): List<Entry> {
        if (waitMs > 0 && nextSeq - 1 == seq) {
            val deadline = System.currentTimeMillis() + waitMs
            while (nextSeq - 1 == seq) {
                val left = deadline - System.currentTimeMillis()
                if (left <= 0) break
                try { (this as java.lang.Object).wait(left) } catch (_: InterruptedException) { break }
            }
        }
        return since(seq, limit)
    }

    @Synchronized
    fun since(seq: Long, limit: Int = capacity): List<Entry> {
        val out = buf.filter { it.seq > seq }
        return if (out.size > limit) out.takeLast(limit) else out
    }

    @Synchronized
    fun last(n: Int): List<Entry> = buf.toList().takeLast(n)

    @Synchronized
    fun lastSeq(): Long = nextSeq - 1

    @Synchronized
    fun size(): Int = buf.size

    companion object {
        private val fmt = ThreadLocal.withInitial { SimpleDateFormat("HH:mm:ss.SSS", Locale.US) }
        fun timeStr(ts: Long): String = fmt.get()!!.format(Date(ts))

        fun toJson(list: List<Entry>): JSONArray {
            val arr = JSONArray()
            for (e in list) {
                arr.put(
                    JSONObject()
                        .put("seq", e.seq)
                        .put("ts", e.ts)
                        .put("time", timeStr(e.ts))
                        .put("type", e.type)
                        .put("msg", e.msg)
                )
            }
            return arr
        }
    }
}

/** 进程内共享状态：Activity 显示、Service 写入、HTTP 读出。 */
object AppState {
    val events = RingLog(500)
    val sdkLog = RingLog(1000)

    @Volatile var compat: String = "未检查"
    @Volatile var hiRokidVersion: String? = null
    @Volatile var auth: String = "未授权"
    @Volatile var authOk: Boolean = false
    @Volatile var token: String? = null
    @Volatile var serviceRunning: Boolean = false
    @Volatile var httpInfo: String = "未启动"
    @Volatile var sessionState: String = "无会话"
    @Volatile var connectResult: String = "-"
    @Volatile var lastPausedReason: String? = null
    @Volatile var lastCloseReason: String? = null

    // 手机自测的结论（进程内保留，Activity 旋转/重建不丢）
    @Volatile var verdictText: String = "未测"
    @Volatile var verdictPhoto: String = "未测"

    fun log(type: String, msg: String) {
        events.add(type, msg)
        Log.i(TAG, "[$type] $msg")
    }

    fun logErr(type: String, msg: String, t: Throwable? = null) {
        val full = if (t != null) "$msg :: ${t.javaClass.simpleName}: ${t.message}" else msg
        events.add(type, full)
        Log.e(TAG, "[$type] $full", t)
    }
}
