package dev.agentglasses.proto

import org.json.JSONArray
import org.json.JSONObject

/**
 * 跟读滚动提词（KTV 式，GlassEar 0.4.0 / GlassPhone 0.6.0）的纯 Kotlin 部分，没有 Android 界面依赖：
 *  - parse：大脑发来的 roll 对象 → Frame（null / 没有 lines / lines 为空 = 清屏）
 *  - window：从 cur 行起取 max_lines 行，算出 cur 行已说部分（前 done 个字）在拼好的文字里的结束位置
 *  - fitPx：字号（给了 size_sp 就用它，否则最多 30px），再按「最宽那行放得下」「max_lines 行放得下」往下压
 *  - plan：上一屏和这一屏的行怎么变（不变 / 只追加 / 上面滚走几行再追加 / 整屏换），界面按它就地改，不整屏重画
 *  - accept：seq 乱序保护
 * 两个 App 都编进这份代码（glass-app/proto/java），手机工程的单元测试直接测它。
 *
 * 线上协议：
 *   {"cmd":"text","roll":{"seq":17,"lines":[..],"cur":1,"done":6,"max_lines":4,"size_sp":24,"dim_color":"#2E7D32","color":"#00FF00"}}
 *   {"cmd":"text","roll":null} = 清屏
 *   可选 note：字符串数组最多 2 行，显示在 lines 上方，note_color / note_size_sp；只有 note、lines 为空也合法（读局）
 *   0.5.0 可选 note_tag（read / next / guess）、deep（慢脑一行，画在最下面，前面「◆」）
 */
object Roll {
    const val DEFAULT_MAX_LINES = 4
    /** 没给 size_sp 时的上限 = 原来上区 fast / text 的 30px。 */
    const val CAP_PX = 30f
    const val MIN_PX = 10f
    /** 行高 ≈ 字号 × 1.45（中文回退字体 Noto Sans CJK 的 ascent+descent，targetSdk 28 开着 fallbackLineSpacing）。 */
    const val LINE_FACTOR = 1.45f
    /** 量出来的宽度留 2% 余量，免得刚好压线时折行。 */
    const val WIDTH_SAFETY = 0.98f
    /** 乱序保护只在这段时间内有效：超过这么久没收到 roll，任何 seq 都收（大脑重启后 seq 从头数也不会被永远丢掉）。 */
    const val STALE_WINDOW_MS = 5000L
    const val MAX_NOTE_LINES = 2
    /** 没给 note_size_sp 时 note 字号 = lines 字号 × 0.75。 */
    const val NOTE_RATIO = 0.75f
    const val NOTE_MIN_PX = 12f

    class Frame(
        val seq: Long,                 // -1 = 没给
        val lines: List<String>,
        val cur: Int,
        val done: Int,                 // -1 = 主人还没开口（全亮）
        val maxLines: Int,
        val sizeSp: Float?,
        val dimColor: String?,
        val color: String?,
        /** 读局行（最多 2 行，空 = 不显示）。 */
        val note: List<String> = emptyList(),
        val noteColor: String? = null,
        val noteSizeSp: Float? = null,
        /** 0.5.0：策略线时段 read / next / guess（null = 没给，按 read）。 */
        val noteTag: String? = null,
        /** 0.5.0：慢脑一行（null = 不显示），显示在最下面，前面由眼镜画「◆」。 */
        val deep: String? = null,
    ) {
        /** lines、note、deep 都空 = 清屏。 */
        val isClear: Boolean get() = lines.isEmpty() && note.isEmpty() && deep == null
    }

    val CLEAR = Frame(-1, emptyList(), 0, -1, DEFAULT_MAX_LINES, null, null, null)

    /** o = JSONObject / null / JSONObject.NULL / 别的（当清屏）。 */
    fun parse(o: Any?): Frame {
        val j = o as? JSONObject ?: return CLEAR
        val arr: JSONArray? = j.optJSONArray("lines")
        val lines = ArrayList<String>()
        if (arr != null) for (i in 0 until arr.length()) lines += (if (arr.isNull(i)) "" else arr.optString(i, ""))
        val seq = if (j.has("seq") && !j.isNull("seq")) j.optLong("seq", -1) else -1
        val cur = j.optInt("cur", 0)
        val done = if (j.has("done") && !j.isNull("done")) j.optInt("done", -1) else -1
        val maxLines = j.optInt("max_lines", DEFAULT_MAX_LINES).coerceIn(1, 12)
        fun num(k: String) = if (j.has(k) && !j.isNull(k)) {
            j.opt(k)?.toString()?.removeSuffix("sp")?.trim()?.toFloatOrNull()?.takeIf { it > 0f }
        } else null
        fun str(k: String) = if (j.has(k) && !j.isNull(k)) j.optString(k, "").trim().takeIf { it.isNotEmpty() } else null
        // note：数组（标准）；给成一个字符串也认（按 \n 拆）。去掉空行，最多 2 行
        val note = ArrayList<String>()
        val na = j.optJSONArray("note")
        if (na != null) { for (i in 0 until na.length()) if (!na.isNull(i)) note += na.optString(i, "") }
        else str("note")?.let { note += it.split('\n') }
        val noteClean = note.map { it.trim() }.filter { it.isNotEmpty() }.take(MAX_NOTE_LINES)
        return Frame(seq, lines, cur, done, maxLines, num("size_sp"), str("dim_color"), str("color"),
            noteClean, str("note_color"), num("note_size_sp"), str("note_tag")?.lowercase(), str("deep")?.replace('\n', ' '))
    }

    class View(
        /** 要显示的行（cur 起最多 max_lines 行）。 */
        val lines: List<String>,
        /** 实际用的 cur（夹在 0..lines.size-1）。 */
        val cur: Int,
        /** cur 行已说部分在拼好的文字（lines 用 \n 连起来）里的结束位置（UTF-16 下标）；0 = 没有暗的。 */
        val dimEnd: Int,
    ) {
        val text: String get() = lines.joinToString("\n")
    }

    /** done 个字（按 Unicode 码点数，emoji 之类不会被劈开）→ 这一行里的 UTF-16 结束下标；done<0 → 0，超长 → 整行。 */
    fun dimChars(line: String, done: Int): Int {
        if (done <= 0) return 0
        val cps = line.codePointCount(0, line.length)
        if (done >= cps) return line.length
        return line.offsetByCodePoints(0, done)
    }

    fun window(f: Frame): View {
        if (f.lines.isEmpty()) return View(emptyList(), 0, 0)
        val n = f.lines.size
        // cur 超出末尾：停在最后一行并当它已说完（大脑说「全说完了」时不至于黑屏）
        val over = f.cur >= n
        val cur = f.cur.coerceIn(0, n - 1)
        val shown = f.lines.subList(cur, minOf(n, cur + f.maxLines)).toList()
        val dimEnd = if (over) shown[0].length else dimChars(shown[0], f.done)
        return View(shown, cur, dimEnd)
    }

    /**
     * 字号（px）。widestAtRef = 这一轮所有行里最宽那行在 refPx 字号下量出来的宽度（Paint.measureText）。
     * 用整轮所有行（含已滚走、还没显示的）而不只是当前窗口：一轮里行只追加，字号只会变小不会忽大忽小。
     * sizePx = 大脑给的 size_sp 换算后的 px（density=1 时就等于 size_sp）；null = 没给，上限 CAP_PX。
     * availH <= 0 = 还没量到高度，不按高度压。
     */
    fun fitPx(sizePx: Float?, widestAtRef: Float, refPx: Float, contentW: Int, availH: Int, maxLines: Int): Int {
        var px = sizePx ?: CAP_PX
        if (contentW > 0 && widestAtRef > 0f && refPx > 0f) {
            val fitW = refPx * contentW * WIDTH_SAFETY / widestAtRef
            if (fitW < px) px = fitW
        }
        if (availH > 0 && maxLines > 0) {
            val fitH = availH / (maxLines * LINE_FACTOR)
            if (fitH < px) px = fitH
        }
        return maxOf(MIN_PX, px).toInt()
    }

    enum class Kind { SAME, APPEND, SHIFT, REPLACE }

    /**
     * 上一屏 old → 这一屏 new 的就地改法（文字用 \n 连接）：
     *  SAME    = 行完全一样（只改明暗）
     *  APPEND  = old 是 new 的前缀，在末尾追加 appendText
     *  SHIFT   = 上面滚走 dropLines 行（删掉开头 dropChars 个字符），剩下的是 new 的前缀，再追加 appendText
     *  REPLACE = 对不上（换了一轮 / 开口前刷新了某行），整段换
     */
    class Plan(val kind: Kind, val dropLines: Int, val dropChars: Int, val appendText: String)

    fun plan(old: List<String>, new: List<String>): Plan {
        if (old == new) return Plan(Kind.SAME, 0, 0, "")
        if (old.isEmpty() || new.isEmpty()) return Plan(Kind.REPLACE, 0, 0, "")
        for (k in 0 until old.size) {
            val rest = old.size - k
            if (rest > new.size) continue
            var ok = true
            for (i in 0 until rest) if (old[k + i] != new[i]) { ok = false; break }
            if (!ok) continue
            val sb = StringBuilder()
            for (i in rest until new.size) sb.append('\n').append(new[i])
            if (k == 0) return Plan(Kind.APPEND, 0, 0, sb.toString())
            var drop = 0
            for (i in 0 until k) drop += old[i].length + 1
            return Plan(Kind.SHIFT, k, drop, sb.toString())
        }
        return Plan(Kind.REPLACE, 0, 0, "")
    }

    /**
     * note 字号（px）：给了 noteSizePx 就用它，否则 linesPx × 0.75；再按最宽那条 note 放得下往下压，最小 12px。
     * widestAtRef 同 fitPx（refPx 字号下量的宽度）。
     */
    fun notePx(noteSizePx: Float?, linesPx: Int, widestAtRef: Float, refPx: Float, contentW: Int): Int {
        var px = noteSizePx ?: (linesPx * NOTE_RATIO)
        if (contentW > 0 && widestAtRef > 0f && refPx > 0f) {
            val fitW = refPx * contentW * WIDTH_SAFETY / widestAtRef
            if (fitW < px) px = fitW
        }
        return maxOf(NOTE_MIN_PX, px).toInt()
    }

    /** 按 plan 改 old 文字得到的结果（单测用来核对和 View.text 一致；界面上对 Editable 做同样的 delete / append）。 */
    fun applyPlan(oldText: String, p: Plan, newText: String): String = when (p.kind) {
        Kind.SAME -> oldText
        Kind.APPEND -> oldText + p.appendText
        Kind.SHIFT -> oldText.substring(p.dropChars) + p.appendText
        Kind.REPLACE -> newText
    }

    /** seq 乱序保护：没给 seq（<0）一律收；比已显示的小、而且离上次收 roll 不到 STALE_WINDOW_MS → 丢。相等的照收（重发 / 断线恢复）。 */
    fun accept(seq: Long, lastSeq: Long, msSinceLast: Long): Boolean {
        if (seq < 0 || lastSeq < 0) return true
        if (seq >= lastSeq) return true
        return msSinceLast >= STALE_WINDOW_MS
    }
}
