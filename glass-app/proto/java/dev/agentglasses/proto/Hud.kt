package dev.agentglasses.proto

import org.json.JSONArray
import org.json.JSONObject

/**
 * 0.5.0 hud 状态模型（GlassEar 0.5.0 / GlassPhone 0.7.0）。纯 Kotlin，可在 JVM 上单测。
 * 0.5.2（GlassEar 0.5.2 / GlassPhone 0.7.3）：加 sense（eye / ear，按字段合并）、stall、name、bat；
 * status 加 DEEP / STALL；caption 收到 6 行（os 显示最后 3 行，plain / term 画最后 2 行）。
 *
 * 线上协议：大脑 POST /hud {"hud": {...}} → 手机原样转眼镜 {"cmd":"hud","hud":{...}}。
 *  - 按字段合并：给了的字段覆盖；值为 null 的字段清掉；没给的保持
 *  - {"hud": null}（或 hud 不是对象）= 全部清掉并回到 plain 皮肤
 *  - boot = true 只是「播一次开机动画」的触发，不进状态（眼镜播完自己清掉）
 *  - 不认识的字段忽略；skin 不认识的值按 plain（0.5.1 起；0.5.0 是忽略保持原皮肤），回包如实报当前 skin
 * 眼镜（显示）和手机（断线重连后整份重发）都用这里的 merge，两边状态一致。
 */
object Hud {
    const val SKIN_PLAIN = "plain"
    const val SKIN_TERM = "term"
    /** 0.5.1：极简「高端系统风」皮肤（默认给漫游陪伴用），版式见 OsLayout。 */
    const val SKIN_OS = "os"
    /** 0.6.0：整页皮肤 NOVA（page = 页名，data = 这一页的数据），画法在眼镜端 dev.agentglasses.nova，说明见 docs/SKIN.md。 */
    const val SKIN_NOVA = "nova"
    val SKINS = listOf(SKIN_PLAIN, SKIN_TERM, SKIN_OS, SKIN_NOVA)

    /**
     * 0.5.1：status 字段规范成几种状态（os 皮肤的存在感标记靠它，term 仍原样显示 status 文字）。
     * 取值约定（§7.2）：LISTEN / THINK / VOICE / TEXT / IDLE / PAUSE，去首尾空格、大小写不敏感；
     * `LIVE` 视同 LISTEN（兼容 term 时代的取值）；缺省 / 不认识的按 IDLE。
     * 0.5.2：加 DEEP（慢脑在想：看图 / 联网查 / 深思考；THINK 是快脑）、STALL（卡住：超时 / 出错重试中）。
     */
    enum class Status { LISTEN, THINK, DEEP, VOICE, TEXT, IDLE, PAUSE, STALL }

    fun statusOf(s: String?): Status {
        val v = s?.trim()?.uppercase() ?: return Status.IDLE
        if (v == "LIVE") return Status.LISTEN
        return Status.values().firstOrNull { it.name == v } ?: Status.IDLE
    }

    const val MAX_TAGS = 3
    /** 0.5.2：caption 最多收 6 行（os 皮肤是「当前这段话到目前为止的全部行」，只显示最后 3 行）；plain / term 只画最后 2 行。 */
    const val MAX_CAPTION = 6
    const val PLAIN_CAPTION = 2
    const val MAX_RADAR = 8
    const val MAX_TELE = 8
    /** 单个字符串字段的上限（码点数）：比契约的显示宽度宽松，真正截断在眼镜按像素做（超宽打「…」）。 */
    const val MAX_STR = 48

    /** 契约里认识的字段（不在这里的忽略）。 */
    val FIELDS = listOf("skin", "mode", "status", "gauge", "tags", "caption", "see", "radar", "tele", "boot",
        "sense", "stall", "name", "bat", "stall_hint_s", "page", "data")

    /** stall 原因的上限（码点数）：契约 ≤ 8 个汉字宽，这里放宽一点，真正截断按像素。 */
    const val MAX_STALL = 16

    class Gauge(val label: String, val pct: Int, val demo: Boolean) {
        override fun equals(other: Any?) = other is Gauge && other.label == label && other.pct == pct && other.demo == demo
        override fun hashCode() = label.hashCode() * 31 + pct * 7 + (if (demo) 1 else 0)
    }

    /** 雷达点：x -1～1（左到右），d 0～1（近到远），spk 是否在说话。 */
    class Dot(val x: Float, val d: Float, val spk: Boolean) {
        override fun equals(other: Any?) = other is Dot && other.x == x && other.d == d && other.spk == spk
        override fun hashCode() = x.hashCode() * 31 + d.hashCode() * 7 + (if (spk) 1 else 0)
    }

    /** 一份完整 hud 状态（不可变）。null / 空 = 不显示该元素。 */
    data class State(
        val skin: String = SKIN_PLAIN,
        val mode: String? = null,
        val status: String? = null,
        val gauge: Gauge? = null,
        val tags: List<String> = emptyList(),
        val caption: List<String> = emptyList(),
        val see: String? = null,
        val radar: List<Dot> = emptyList(),
        /** 遥测：按收到的顺序的键值（值已转成短字符串）。 */
        val tele: List<Pair<String, String>> = emptyList(),
        /** 0.5.2 sense.eye：大脑刚拿到新画面在看（眼镜端 true 超过 8 秒没更新自动熄灭，见 OsLayout.eyeLit）。 */
        val eye: Boolean = false,
        /** 0.5.2 sense.ear：正在收到人声。 */
        val ear: Boolean = false,
        /** 0.5.2 卡住的短原因（STALL 时显示，如「网络慢」）。 */
        val stall: String? = null,
        /** 0.5.2 助手名（如 Nova），os 左上角用。 */
        val name: String? = null,
        /** 0.5.2 眼镜电量（大脑转发给镜像页用；眼镜端显示用自己读到的电量，不用它）。 */
        val bat: Int? = null,
        /** 0.5.2 THINK / DEEP / STALL 超过几秒在 orb 旁显示秒数（契约 stall_hint_s，缺省 4；钳 1..60）。 */
        val stallHintS: Int? = null,
        /** 0.6.0 nova：开着哪一页。 */
        val page: String? = null,
        /** 0.6.0 nova：这一页的数据，内容原样透传不解析。换页从头来；同一页按字段合并，null = 清掉这个字段。 */
        val data: JSONObject? = null,
    ) {
        val isNova: Boolean get() = skin == SKIN_NOVA
        val isTerm: Boolean get() = skin == SKIN_TERM
        val isOs: Boolean get() = skin == SKIN_OS
        /** status 规范后的状态（不认识 / 没给 = IDLE）。 */
        val statusKind: Status get() = statusOf(status)
    }

    val EMPTY = State()

    /**
     * 一次合并的结果：新状态、哪些字段变了、是否要播开机动画、是否整份清空、
     * 这次带没带非空 tele（§1.11：每收到一次 tele 数据轨就进新条目，哪怕和上次一样）。
     */
    class Merge(val state: State, val changed: Set<String>, val boot: Boolean, val reset: Boolean, val teleRx: Boolean = false,
                /** 0.5.2：这次带了 sense.eye = true（哪怕和上次一样也算「更新」，眼镜据此重置 8 秒自动熄灭计时）。 */
                val eyeRx: Boolean = false)

    /** caption 取最后 n 行（plain / term 只画最后 2 行；行数 ≤ n 时原样）。 */
    fun captionTail(c: List<String>, n: Int): List<String> = if (c.size <= n) c else c.subList(c.size - n, c.size)

    private fun bool(o: Any?): Boolean = when (o) {
        is Boolean -> o
        is Number -> o.toDouble() != 0.0
        is String -> o.trim().lowercase().let { it == "true" || it == "1" || it == "on" }
        else -> false
    }

    private fun clip(s: String): String {
        val t = s.trim()
        val n = t.codePointCount(0, t.length)
        return if (n <= MAX_STR) t else t.substring(0, t.offsetByCodePoints(0, MAX_STR))
    }

    private fun strOrNull(j: JSONObject, k: String): String? {
        val v = j.opt(k)
        if (v == null || v == JSONObject.NULL) return null
        return clip(v.toString()).takeIf { it.isNotEmpty() }
    }

    /** 数组（标准）或单个字符串（按 \n 拆）→ 去空行、截到 max 条。 */
    private fun strList(j: JSONObject, k: String, max: Int): List<String> {
        val v = j.opt(k)
        val out = ArrayList<String>()
        when (v) {
            is JSONArray -> for (i in 0 until v.length()) if (!v.isNull(i)) out += clip(v.optString(i, ""))
            null, JSONObject.NULL -> {}
            else -> v.toString().split('\n').forEach { out += clip(it) }
        }
        return out.filter { it.isNotEmpty() }.take(max)
    }

    private fun num(o: Any?): Double? = when (o) {
        is Number -> o.toDouble()
        is String -> o.trim().removeSuffix("%").toDoubleOrNull()
        else -> null
    }

    fun parseGauge(o: Any?): Gauge? {
        val g = o as? JSONObject ?: return null
        val pct = num(g.opt("pct"))?.let { Math.round(it).toInt().coerceIn(0, 100) } ?: return null
        val label = if (g.has("label") && !g.isNull("label")) clip(g.optString("label", "")) else ""
        return Gauge(label, pct, g.optBoolean("demo", false))
    }

    fun parseRadar(o: Any?): List<Dot> {
        val a = o as? JSONArray ?: return emptyList()
        val out = ArrayList<Dot>()
        for (i in 0 until a.length()) {
            val p = a.optJSONObject(i) ?: continue
            val x = num(p.opt("x"))?.toFloat() ?: continue
            val d = num(p.opt("d"))?.toFloat() ?: 0.5f
            if (x.isNaN() || d.isNaN()) continue
            out += Dot(x.coerceIn(-1f, 1f), d.coerceIn(0f, 1f), p.optBoolean("spk", false))
            if (out.size >= MAX_RADAR) break
        }
        return out
    }

    /** 遥测值 → 短字符串：整数原样，小数留 1 位，字符串截短。 */
    fun teleValue(v: Any?): String = when (v) {
        null, JSONObject.NULL -> ""
        is Int, is Long -> v.toString()
        is Number -> { val d = v.toDouble(); if (d == Math.floor(d) && Math.abs(d) < 1e12) d.toLong().toString() else String.format(java.util.Locale.US, "%.1f", d) }
        else -> clip(v.toString()).take(16)
    }

    fun parseTele(o: Any?): List<Pair<String, String>> {
        val t = o as? JSONObject ?: return emptyList()
        val out = ArrayList<Pair<String, String>>()
        val it = t.keys()
        while (it.hasNext() && out.size < MAX_TELE) {
            val k = it.next()
            val v = teleValue(t.opt(k))
            if (v.isNotEmpty()) out += Pair(k.take(12), v)
        }
        return out
    }

    /**
     * 合并一次 hud 更新。patch = JSONObject（按字段合并）/ null 或 JSONObject.NULL 或别的（全清回 plain）。
     */
    fun merge(old: State, patch: Any?): Merge {
        val p = patch as? JSONObject
            ?: return Merge(EMPTY, if (old == EMPTY) emptySet() else FIELDS.toSet() - "boot", boot = false, reset = true)
        var s = old
        val changed = LinkedHashSet<String>()
        fun has(k: String) = p.has(k)
        fun isNull(k: String) = p.isNull(k)
        if (has("skin")) {
            // null / 不认识的值 → plain（0.5.1）
            val v = if (isNull("skin")) SKIN_PLAIN else skinOrPlain(p.optString("skin", ""))
            if (v != s.skin) { s = s.copy(skin = v) }
        }
        if (has("mode")) s = s.copy(mode = strOrNull(p, "mode"))
        if (has("status")) s = s.copy(status = strOrNull(p, "status"))
        if (has("gauge")) s = s.copy(gauge = if (isNull("gauge")) null else parseGauge(p.opt("gauge")))
        if (has("tags")) s = s.copy(tags = strList(p, "tags", MAX_TAGS))
        if (has("caption")) s = s.copy(caption = strList(p, "caption", MAX_CAPTION))
        if (has("see")) s = s.copy(see = strOrNull(p, "see"))
        if (has("radar")) s = s.copy(radar = parseRadar(p.opt("radar")))
        if (has("tele")) s = s.copy(tele = parseTele(p.opt("tele")))
        // 0.5.2 sense：再按字段合并一层（{"sense":{"eye":true}} 只改 eye；子字段 null = false；"sense": null = 两个都灭）
        var eyeRx = false
        if (has("sense")) {
            val o = p.opt("sense")
            if (o is JSONObject) {
                if (o.has("eye")) { val e = bool(o.opt("eye")); s = s.copy(eye = e); eyeRx = e }
                if (o.has("ear")) s = s.copy(ear = bool(o.opt("ear")))
            } else s = s.copy(eye = false, ear = false)
        }
        if (has("stall")) s = s.copy(stall = strOrNull(p, "stall")?.let { t ->
            val n = t.codePointCount(0, t.length); if (n <= MAX_STALL) t else t.substring(0, t.offsetByCodePoints(0, MAX_STALL)) })
        if (has("name")) s = s.copy(name = strOrNull(p, "name"))
        if (has("bat")) s = s.copy(bat = if (isNull("bat")) null else num(p.opt("bat"))?.let { Math.round(it).toInt().coerceIn(0, 100) })
        if (has("stall_hint_s")) s = s.copy(stallHintS = if (isNull("stall_hint_s")) null else num(p.opt("stall_hint_s"))?.let { Math.round(it).toInt().coerceIn(1, 60) })
        if (has("page")) strOrNull(p, "page").let { if (it != s.page) s = s.copy(page = it, data = null) }
        if (has("data")) s = s.copy(data = mergeData(s.data, p.opt("data") as? JSONObject))
        if (s.page != old.page) changed += "page"
        if (s.data !== old.data) changed += "data"
        if (s.skin != old.skin) changed += "skin"
        if (s.mode != old.mode) changed += "mode"
        if (s.status != old.status) changed += "status"
        if (s.gauge != old.gauge) changed += "gauge"
        if (s.tags != old.tags) changed += "tags"
        if (s.caption != old.caption) changed += "caption"
        if (s.see != old.see) changed += "see"
        if (s.radar != old.radar) changed += "radar"
        if (s.tele != old.tele) changed += "tele"
        if (s.eye != old.eye || s.ear != old.ear) changed += "sense"
        if (s.stall != old.stall) changed += "stall"
        if (s.name != old.name) changed += "name"
        if (s.bat != old.bat) changed += "bat"
        if (s.stallHintS != old.stallHintS) changed += "stall_hint_s"
        val boot = p.optBoolean("boot", false)
        return Merge(s, changed, boot, reset = false, teleRx = s.tele.isNotEmpty() && p.has("tele") && !p.isNull("tele"), eyeRx = eyeRx)
    }

    /** nova 的 data 合并一层：给了的覆盖，null 清掉。返回新的一份，旧的不动；patch 不是对象 = 全清。 */
    private fun mergeData(old: JSONObject?, patch: JSONObject?): JSONObject? {
        if (patch == null) return null
        val j = JSONObject()
        old?.keys()?.forEach { k -> j.put(k, old.get(k)) }
        patch.keys().forEach { k -> if (patch.isNull(k)) j.remove(k) else j.put(k, patch.get(k)) }
        return j
    }

    /** 整份状态 → JSON（手机断线重连后整份重发；也放进回执 / 状态页）。没值的字段写 null，合并到任何旧状态都得到同一份。 */
    fun toJson(s: State): JSONObject {
        val j = JSONObject()
        j.put("skin", s.skin)
        j.put("mode", s.mode ?: JSONObject.NULL)
        j.put("status", s.status ?: JSONObject.NULL)
        j.put("gauge", s.gauge?.let { JSONObject().put("label", it.label).put("pct", it.pct).put("demo", it.demo) } ?: JSONObject.NULL)
        j.put("tags", JSONArray(s.tags))
        j.put("caption", JSONArray(s.caption))
        j.put("see", s.see ?: JSONObject.NULL)
        val r = JSONArray()
        for (d in s.radar) r.put(JSONObject().put("x", d.x.toDouble()).put("d", d.d.toDouble()).put("spk", d.spk))
        j.put("radar", r)
        val t = JSONObject()
        for ((k, v) in s.tele) t.put(k, v)
        j.put("tele", if (s.tele.isEmpty()) JSONObject.NULL else t)
        // 0.5.2
        j.put("sense", JSONObject().put("eye", s.eye).put("ear", s.ear))
        j.put("stall", s.stall ?: JSONObject.NULL)
        j.put("name", s.name ?: JSONObject.NULL)
        j.put("bat", s.bat ?: JSONObject.NULL)
        j.put("stall_hint_s", s.stallHintS ?: JSONObject.NULL)
        j.put("page", s.page ?: JSONObject.NULL)
        j.put("data", s.data ?: JSONObject.NULL)
        return j
    }

    /** 皮肤名规范化：不认识 → null。 */
    fun skinOf(v: String?): String? = v?.trim()?.lowercase()?.takeIf { it in SKINS }

    /** 皮肤名规范化：不认识 / 没给 → plain（0.5.1：hud.skin、/ear/cfg skin、存盘值都按这个）。 */
    fun skinOrPlain(v: String?): String = skinOf(v) ?: SKIN_PLAIN
}
