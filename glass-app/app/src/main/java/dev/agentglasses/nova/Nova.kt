package dev.agentglasses.nova

import kotlin.math.max
import org.json.JSONArray
import org.json.JSONObject

/**
 * 一页。写法和网页版 pages 目录里的 js 对应：字段声明在最前面（名字 = 消息里 data 的键，值 = 默认值），然后 bones 和 draw。
 * 每次打开都新建一个实例，所以成员就是这一页自己的状态。
 *
 * @param seedX 进场的亮点在哪，最好落在真实物体上；ownIntro = 自己画进场，不要骨架从亮点散开那一段
 */
abstract class NovaPage(val name: String, val seedX: Float = 240f, val seedY: Float = 190f, val ownIntro: Boolean = false) {

    // ---------- 字段：大脑发来的 data 按键落到这里；没发 / 发了 null / 发错类型 = 默认值 ----------

    abstract class Field(val key: String) {
        abstract fun set(o: Any?, now: Long)
        open fun step(now: Long) {}
    }

    /** 数字：同一页里再发新值会用 0.7 秒滑过去；slide = false 的（时间点）直接跳。没给时是 def，可以用 NaN 表示「没有」。 */
    class Num internal constructor(key: String, private val def: Float, private val slide: Boolean) : Field(key) {
        var v = def; private set
        private var goal = def; private var from = def; private var at = 0L; private var sent = false
        override fun set(o: Any?, now: Long) {
            val x = (o as? Number)?.toFloat()?.takeIf { !it.isNaN() && !it.isInfinite() }
            if (x == null) { sent = false; goal = def; from = def; v = def; return }
            if (x == goal && sent) return
            step(now)
            from = if (sent && slide) v else x
            goal = x; at = now; sent = true
            step(now)
        }
        override fun step(now: Long) { if (v != goal || from != goal) { val p = inv((now - at).toFloat(), 0f, SLIDE); v = if (p >= 1) goal else lerp(from, goal, easeOut(p)); if (p >= 1) from = goal } }
    }

    /** 其余类型：原样换上，不滑动。 */
    class Val<T> internal constructor(key: String, private val def: T, private val parse: (Any) -> T?) : Field(key) {
        var v: T = def; private set
        override fun set(o: Any?, now: Long) { v = (if (o == null || o == JSONObject.NULL) null else runCatching { parse(o) }.getOrNull()) ?: def }
    }

    private val fields = ArrayList<Field>()
    private fun <F : Field> F.reg(): F { fields.add(this); return this }

    protected fun num(key: String, def: Float) = Num(key, def, true).reg()
    /** 时间点（这一页打开后的第几秒）：改了直接生效，不滑动。 */
    protected fun time(key: String, def: Float) = Num(key, def, false).reg()
    protected fun str(key: String, def: String) = Val(key, def) { it.toString() }.reg()
    protected fun flag(key: String, def: Boolean) = Val(key, def) { it as? Boolean }.reg()
    /** 一组数；数组套数组会摊平。给的个数比默认值少就当没给，画法里可以放心按下标取。 */
    protected fun vec(key: String, vararg def: Float) = Val(key, def) { o -> floats(o).takeIf { it.size >= max(1, def.size) } }.reg()
    protected fun strs(key: String, vararg def: String) = Val(key, arrayOf(*def)) { o -> (o as? JSONArray)?.let { a -> Array(a.length()) { a.optString(it) } } }.reg()
    /** 自己解析的字段：parse 返回 null 或抛异常 = 用默认值。 */
    protected fun <T> custom(key: String, def: T, parse: (Any) -> T?) = Val(key, def, parse).reg()

    internal fun apply(data: JSONObject?, now: Long) { for (f in fields) f.set(data?.opt(f.key), now); onData() }
    internal fun step(now: Long) { for (i in fields.indices) fields[i].step(now) }

    /** 收到新数据后调一次：拼字、量长度这些活放这里，不要放 draw。 */
    protected open fun onData() {}
    /** 换页时飞来飞去的几根骨架线（最多 14 根）。 */
    open fun bones(b: Bones) {}
    /** t = 打开后几秒。每帧从黑屏重画。 */
    abstract fun draw(k: Kit, t: Float)

    companion object {
        const val SLIDE = 700f
        internal fun floats(o: Any?): FloatArray {
            if (o !is JSONArray) return if (o is Number) floatArrayOf(o.toFloat()) else FloatArray(0)
            val out = ArrayList<Float>()
            fun walk(a: JSONArray) { for (i in 0 until a.length()) when (val v = a.opt(i)) { is JSONArray -> walk(v); is Number -> out.add(v.toFloat()); else -> out.add(0f) } }
            walk(o)
            return out.toFloatArray()
        }
    }
}

/** 骨架线收集器：每条线先 line()，再往返回的点列上接点。 */
class Bones {
    private val p = Poly(512)
    private val start = IntArray(MAX)
    private val len = FloatArray(512)
    var n = 0; private set

    fun clear(): Bones { p.clear(); n = 0; return this }
    fun line(): Poly { if (n < MAX) start[n++] = p.n; return p }
    fun line(x0: Float, y0: Float, x1: Float, y1: Float): Poly = line().add(x0, y0).add(x1, y1)

    /** 凑成 COUNT 条、每条 PTS 个等距点，写进 out（不够的从头循环用）。 */
    internal fun norm(out: FloatArray) {
        for (i in 0 until COUNT) {
            val o = i * PTS * 2
            if (n == 0) { java.util.Arrays.fill(out, o, o + PTS * 2, 0f); continue }
            val l = i % n; val a = start[l]; val cnt = kotlin.math.min(len.size, (if (l + 1 < n) start[l + 1] else p.n) - a)
            var total = 0f; len[0] = 0f
            for (j in 1 until cnt) { total += hyp(p.x(a + j) - p.x(a + j - 1), p.y(a + j) - p.y(a + j - 1)); len[j] = total }
            var j = 1
            for (m in 0 until PTS) {
                val goal = total * m / (PTS - 1)
                while (j < cnt - 1 && len[j] < goal) j++
                val f = inv(goal, len[j - 1], len[j])
                out[o + m * 2] = lerp(p.x(a + j - 1), p.x(a + j), f); out[o + m * 2 + 1] = lerp(p.y(a + j - 1), p.y(a + j), f)
            }
        }
    }

    companion object { const val COUNT = 14; const val PTS = 18; private const val MAX = 32 }
}

/**
 * 页面状态机：进场（亮点展开）→ 更新（数字滑过去）→ 换页（旧页收走，骨架线飞到新页）→ 退场（收回一个亮点）。
 * 和网页版 nova.js 的 Hud 同一套规则、同样的时长。时间用毫秒，由外面给，所以能单测、能定点取帧。
 */
class Nova(private val pages: Map<String, () -> NovaPage> = PAGES) {
    private class Live(val page: NovaPage, val t0: Long, /** 从黑屏进来的（不是从别的页换来的）。 */ val solo: Boolean) { var off = 0L }

    private val k = Kit()
    private var cur: Live? = null
    private var prev: Live? = null
    private val bones = Bones()
    private val from = FloatArray(Bones.COUNT * Bones.PTS * 2)
    private val to = FloatArray(Bones.COUNT * Bones.PTS * 2)

    /** 现在开着的页名；null = 没有页，或者正在退场。 */
    val page: String? get() = cur?.page?.name
    /** 还有东西要画。false 之后可以一帧都不排。 */
    val busy: Boolean get() = cur != null || prev != null

    /** 收到一条消息：name 不认识或是 null = 清屏；和现在这页同名 = 更新数据；别的 = 换页。data 是合并好的整份数据。 */
    fun apply(name: String?, data: JSONObject?, now: Long) {
        val make = name?.let { pages[it] }
        val c = cur
        if (c != null && (make == null || c.page.name != name)) { c.off = now; prev = c; cur = null }
        if (make == null) return
        val live = cur ?: run {
            val swap = prev.let { it != null && now - it.off < EXIT }
            Live(make(), now + (if (swap) SWAP_WAIT else 0L), !swap).also { cur = it }
        }
        live.page.apply(data, now)
    }

    /** 推进到 now：收掉退场走完的页。返回还有没有东西要画。 */
    fun step(now: Long): Boolean {
        val p = prev
        if (p != null && now - p.off >= EXIT) prev = null
        return busy
    }

    /** 画一帧。底色由调用方先铺黑。 */
    fun render(pen: Pen, now: Long) {
        step(now)
        val p = prev; val c = cur
        c?.page?.step(now)
        if (p != null) {
            val u = (now - p.off) / EXIT.toFloat(); val t = (now - p.t0) / 1000f
            p.page.step(now)
            if (t >= 0) { k.begin(pen, t, u); p.page.draw(k, t); k.flush() }
            k.begin(pen, 0f, 0f)
            load(p.page, from)
            if (c != null) { load(c.page, to); morph(u) } else {
                seed(p.page, to); morph(clamp(u / .88f))
                val e = inv(u, .58f, 1f)
                if (e > 0 && e < 1) k.dot(p.page.seedX, p.page.seedY, 3.4f * sin(Math.PI.toFloat() * pow(e, .6f)), 1f)
            }
        }
        if (c != null) {
            val t = (now - c.t0) / 1000f
            if (t < 0) return
            k.begin(pen, t, 0f); c.page.draw(k, t); k.flush()
            if (c.solo && t < INTRO) {
                k.spark(c.page.seedX, c.page.seedY, inv(t, 0f, .85f))
                if (!c.page.ownIntro) { seed(c.page, from); load(c.page, to); morph(inv(t, .16f, INTRO)) }
            }
        }
    }

    private fun load(p: NovaPage, out: FloatArray) { bones.clear(); p.bones(bones); bones.norm(out) }
    /** 一个亮点：14 段小弧围成半径 1.5 的圈。 */
    private fun seed(p: NovaPage, out: FloatArray) {
        bones.clear()
        val s = 360f / Bones.COUNT
        for (i in 0 until Bones.COUNT) bones.line().arc(p.seedX, p.seedY, 1.5f, i * s, (i + .6f) * s, 4)
        bones.norm(out)
    }

    /** from 的骨架线一根根飞到 to 的位置上，u 0..1。 */
    private fun morph(u: Float) {
        if (u <= 0 || u >= 1) return
        val n = Bones.COUNT.toFloat(); val a = pow(sin(Math.PI.toFloat() * clamp(u * 1.02f)), .7f) * .62f
        for (i in 0 until Bones.COUNT) {
            val p = easeIo(inv(u, i / n * .28f, .72f + i / n * .28f)); val tw = sin(Math.PI.toFloat() * p) * .5f * (if (i % 2 != 0) 1 else -1)
            val c = cos(tw); val s = sin(tw); val q = k.pts(); val o = i * Bones.PTS * 2
            for (j in 0 until Bones.PTS) {
                val x = lerp(from[o + j * 2], to[o + j * 2], p) - 240; val y = lerp(from[o + j * 2 + 1], to[o + j * 2 + 1], p) - 190
                q.add(240 + x * c - y * s, 190 + x * s + y * c)
            }
            k.path(q, a, 1.3f)
        }
    }

    companion object {
        /** 退场 / 换页用多久；新页等旧页收一会儿再进。毫秒。 */
        const val EXIT = 1000L
        const val SWAP_WAIT = 350L
        private const val INTRO = .95f
        /** 两帧之间隔多久（25 帧/秒），和网页版 frameGap() 一样。 */
        const val FRAME_GAP = 40L

        /** 登记页面：名字 → 怎么新建。加一页就在这里加一行。 */
        val PAGES: Map<String, () -> NovaPage> = mapOf(
            "boot" to { BootPage() },
            "recipe" to { RecipePage() },
            "nav" to { NavPage() },
            "caption" to { CaptionPage() },
            "lyrics" to { LyricsPage() },
            "snap" to { SnapPage() },
        )
    }
}
