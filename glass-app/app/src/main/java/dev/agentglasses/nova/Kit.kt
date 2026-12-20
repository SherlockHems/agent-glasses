package dev.agentglasses.nova

import kotlin.math.abs
import kotlin.math.ln
import kotlin.math.max
import kotlin.math.min
import kotlin.math.sqrt

/**
 * NOVA 零件库，和网页版 hud_mirror/static/skins/nova/kit.js 一一对应（函数名、参数顺序、常数都一样）。
 *
 * 角度：0° = 正上方，顺时针为正。亮度 a：0..1。进度 p：0..1，每个零件都能「画到一半」。
 * 热路径不分配对象：点列用 k.pts()（反复用同一份），带画法的参数是 inline，数字转字用 IntText。
 */
class Kit {
    /** 这一页进场后过了几秒；退场进度 0..1（0 = 没在退场）。 */
    var t = 0f; private set
    var out = 0f; private set
    lateinit var pen: Pen; private set

    fun begin(pen: Pen, t: Float, out: Float) { this.pen = pen; this.t = t; this.out = out; used = 0 }

    // ---------- 时间 ----------

    /** 第 d 秒开始、用 dur 秒进场的进度；退场时自动倒着收，晚进的先走。 */
    fun at(d: Float, dur: Float = .5f, e: Ease = Ease.OUT): Float {
        val p = e.of(inv(t, d, d + dur))
        if (out == 0f) return p
        val s = (1 - clamp(d / 2.4f)) * .45f
        return p * (1 - easeIo(inv(out, s, s + .55f)))
    }

    /** 只在 [a, b] 秒之间存在的东西：淡入淡出各 f 秒。 */
    fun span(a: Float, b: Float, f: Float = .35f): Float =
        min(easeOut(inv(t, a, a + f)), 1 - easeIo(inv(t, b - f, b))) * (1 - easeIo(inv(out, 0f, .6f)))

    // ---------- 线段攒批：同粗细、同亮度的放一起，flush 时一次 drawLines ----------

    private class Batch { var key = 0; var xy = FloatArray(512); var n = 0 }
    private val batches = ArrayList<Batch>()
    private var used = 0
    private var last: Batch? = null

    fun seg(x1: Float, y1: Float, x2: Float, y2: Float, a: Float, w: Float = 1f) {
        val q = ink(a)
        if (q == 0) return
        val key = rnd(w * 100) * 100 + q
        var b = last
        if (b == null || used == 0 || b.key != key) {
            b = null
            for (i in 0 until used) if (batches[i].key == key) { b = batches[i]; break }
            if (b == null) {
                if (used == batches.size) batches.add(Batch())
                b = batches[used++]
                b.key = key; b.n = 0
            }
            last = b
        }
        if (b.n + 4 > b.xy.size) b.xy = b.xy.copyOf(b.xy.size * 2)
        val v = b.xy; val n = b.n
        v[n] = x1; v[n + 1] = y1; v[n + 2] = x2; v[n + 3] = y2
        b.n = n + 4
    }

    fun flush() {
        for (i in 0 until used) { val b = batches[i]; pen.lines(b.xy, b.n, b.key % 100, (b.key / 100) / 100f) }
        used = 0; last = null
    }

    // ---------- 折线、多边形 ----------

    private val scratch = Poly(256)
    @PublishedApi internal val cutBuf = Poly(256)

    /** 一份空点列（全页共用一份，上一份画完才能再要）。 */
    fun pts(): Poly = scratch.clear()
    fun pts(x0: Float, y0: Float, x1: Float, y1: Float): Poly = pts().add(x0, y0).add(x1, y1)
    fun pts(x0: Float, y0: Float, x1: Float, y1: Float, x2: Float, y2: Float): Poly = pts(x0, y0, x1, y1).add(x2, y2)
    fun pts(x0: Float, y0: Float, x1: Float, y1: Float, x2: Float, y2: Float, x3: Float, y3: Float): Poly = pts(x0, y0, x1, y1, x2, y2).add(x3, y3)

    /** 折线，p = 画到几成。 */
    fun path(q: Poly, a: Float = A.MID, w: Float = 1f, p: Float = 1f, close: Boolean = false) {
        val k = ink(a)
        if (p <= 0 || q.n < 2 || k == 0) return
        if (p >= 1) { pen.stroke(q, k, w, close); return }
        if (close) q.add(q.x(0), q.y(0))
        pen.stroke(q.cut(p, cutBuf), k, w, false)
        if (close) q.n--
    }

    /** 沿线变亮度的折线：a(沿线 0..1, 第几段)。 */
    inline fun fade(q: Poly, w: Float = 1f, p: Float = 1f, a: (Float, Int) -> Float) {
        if (p <= 0 || q.n < 2) return
        val c = if (p >= 1) q else q.cut(p, cutBuf)
        val n = c.n - 1
        for (i in 0 until n) seg(c.x(i), c.y(i), c.x(i + 1), c.y(i + 1), a((i + .5f) / n, i), w)
        flush()
    }

    fun fill(q: Poly, a: Float) { val k = ink(a); if (k != 0) pen.fill(q, k) }
    fun rect(x: Float, y: Float, w: Float, h: Float, a: Float) { val k = ink(a); if (k != 0) pen.box(x, y, w, h, k) }
    fun dot(x: Float, y: Float, r: Float, a: Float) { val k = ink(a); if (k != 0) pen.dot(x, y, r, k) }
    /** 挖空：画黑 = 这一块变透明。 */
    fun knock(x: Float, y: Float, w: Float, h: Float) = pen.box(x, y, w, h, -1)

    /** 把一段画法绕 (x, y) 转 deg°。 */
    inline fun tilt(x: Float, y: Float, deg: Float, draw: () -> Unit) {
        val c = cos(deg * RAD); val s = sin(deg * RAD)
        pen.push(c, s, -s, c, x - x * c + y * s, y - x * s - y * c)
        draw()
        pen.pop()
    }

    // ---------- 圆弧与刻度 ----------

    fun arc(cx: Float, cy: Float, r: Float, a0: Float, a1: Float, a: Float = A.MID, w: Float = 1f, p: Float = 1f) {
        val k = ink(a)
        if (k != 0 && p > 0 && r > 0) pen.arc(cx, cy, r, a0, (a1 - a0) * p, k, w)
    }

    /** ticks 的画法里改这两个 = 这一根的长度、粗细（每根都先重置成默认值）。 */
    @JvmField var tickLen = 0f
    @JvmField var tickW = 1f
    fun tick(a: Float, len: Float, w: Float): Float { tickLen = len; tickW = w; return a }

    /** 刻度圈。f(度, 序号, 0..1) → 亮度；要改这一根的长短粗细就返回 k.tick(亮度, 长, 粗)。ry 给了就是压扁的圈。 */
    inline fun ticks(cx: Float, cy: Float, r: Float, len: Float, a0: Float, a1: Float, step: Float, w: Float = 1f, ry: Float = r, f: (Float, Int, Float) -> Float) {
        val n = rnd((a1 - a0) / step); val e = ry / r; val le = if (e == 1f) 1f else max(e, .55f)
        val end = if (abs(abs(a1 - a0) - 360) < .01f) n - 1 else n
        for (i in 0..end) {
            val d = a0 + i * step
            tickLen = len; tickW = w
            val v = f(d, i, i / n.toFloat())
            if (!(v > 0)) continue
            val s = sin(d * RAD); val k = -cos(d * RAD)
            seg(cx + r * s, cy + r * e * k, cx + (r + tickLen) * s, cy + (r * e + tickLen * le) * k, v, tickW)
        }
        flush()
    }

    private fun near(d: Float, s: Float, w: Float) = exp(-(((s - d) % 360 + 360) % 360) / w)

    /** 精密表盘：一圈主刻度 + 向外一层层的同心弧，p 从里往外点亮；最外几圈故意大过镜片。 */
    fun dial(cx: Float, cy: Float, r: Float, t: Float, a: Float = 1f, p: Float = 1f, n: Int = 6, sweep: Float = t * 46) {
        var q = ring(a, p, n, 0)
        if (q > 0) {
            ticks(cx, cy, r, 6f, 0f, 360f, 3f) { d, i, _ ->
                val m = i % 10 == 0
                tick(q * (if (m) .85f else .3f + .6f * near(d, sweep, 46f)), if (m) 11f else 6f, if (m) 2f else 1.1f)
            }
            arc(cx, cy, r - 7, sweep - 72, sweep, q, 2.8f)
            arc(cx, cy, r - 7, sweep + 96, sweep + 250, q * A.LOW, 1f)
        }
        if (n > 1) { q = ring(a, p, n, 1); if (q > 0) for (i in 0..1) { val s = i * 180f; arc(cx, cy, r + 18, s - sweep * .6f, s + 52 - sweep * .6f, q * A.HI, 1.8f) } }
        if (n > 2) { q = ring(a, p, n, 2); if (q > 0) ticks(cx, cy, r + 27, 5f, 0f, 360f, 2f) { d, _, _ -> q * (.16f + .6f * near(d, -sweep * .8f, 60f)) } }
        if (n > 3) { q = ring(a, p, n, 3); if (q > 0) { arc(cx, cy, r + 42, 0f, 360f, q * .22f, 1f); for (i in 0..2) { val s = 20f + i * 120; arc(cx, cy, r + 42, s + sweep * .4f, s + 34 + sweep * .4f, q * .8f, 3f) } } }
        if (n > 4) { q = ring(a, p, n, 4); if (q > 0) ticks(cx, cy, r + 56, 9f, 0f, 360f, 5f) { _, i, _ -> if (i % 6 != 0) tick(q * .26f, 6f, 1.1f) else tick(q * .7f, 12f, 2f) } }
        if (n > 5) { q = ring(a, p, n, 5); if (q > 0) {
            arc(cx, cy, r + 78, -sweep * .3f, 120 - sweep * .3f, q * .6f, 1.6f)
            arc(cx, cy, r + 78, 180 - sweep * .3f, 262 - sweep * .3f, q * .4f, 1.2f)
            arc(cx, cy, r + 96, 0f, 360f, q * .16f, 1f)
        } }
    }
    private fun ring(a: Float, p: Float, n: Int, i: Int) = a * easeOut(inv(p * (n + 2), i.toFloat(), i + 2f))

    /** 空间里的圆环：绕 X 轴倾 tilt°，绕 Y 轴转 yaw°，最后在屏幕里转 roll°。近的亮远的暗，f(0..1, x, y) 再乘一层亮度。 */
    inline fun ring3(cx: Float, cy: Float, r: Float, tilt: Float, yaw: Float, roll: Float, a: Float = A.MID, w: Float = 1f, p: Float = 1f, n: Int = 72, f: (Float, Float, Float) -> Float) {
        val ct = cos(tilt * RAD); val st = sin(tilt * RAD); val cw = cos(yaw * RAD); val sw = sin(yaw * RAD); val cr = cos(roll * RAD); val sr = sin(roll * RAD)
        var px = 0f; var py = 0f
        for (i in 0..rnd(n * p)) {
            val d = i / n.toFloat() * TAU
            val x = cos(d) * r; val y = sin(d) * r * ct; val z0 = sin(d) * r * st
            val x1 = x * cw + z0 * sw; val z = -x * sw + z0 * cw
            val k = 620 / (620 + z); val sx = (x1 * cr - y * sr) * k + cx; val sy = (x1 * sr + y * cr) * k + cy
            if (i > 0) { val near = .5f - .5f * z / r; seg(px, py, sx, sy, a * (.22f + .78f * near * near) * f(i / n.toFloat(), sx, sy), w) }
            px = sx; py = sy
        }
        flush()
    }

    // ---------- 锁定真实物体 ----------

    /** 对焦框：四个切角，p 从 0 到 1 时由外向内收紧（用 at(.., Ease.BACK) 喂会冲过头再回弹）。 */
    fun focus(x0: Float, y0: Float, w0: Float, h0: Float, p: Float = 1f, a0: Float = A.HI, lw: Float = 1.6f, len: Float = .26f) {
        if (p <= 0) return
        val g = (1 - p) * 46; val l = min(w0, h0) * len + 4; val c = l * .36f
        val x = x0 - g; val y = y0 - g; val w = w0 + g * 2; val h = h0 + g * 2; val a = a0 * clamp(p * 1.6f)
        for (i in 0..3) {
            val right = i == 1 || i == 2; val bottom = i >= 2
            val cx = if (right) x + w else x; val cy = if (bottom) y + h else y; val sx = if (right) -1 else 1; val sy = if (bottom) -1 else 1
            path(pts(cx + sx * l, cy, cx + sx * c, cy, cx, cy + sy * c, cx, cy + sy * l), a, lw)
        }
        seg(x + w / 2, y, x + w / 2, y + 5, a * .6f); seg(x + w / 2, y + h, x + w / 2, y + h - 5, a * .6f)
        seg(x, y + h / 2, x + 5, y + h / 2, a * .6f); seg(x + w, y + h / 2, x + w - 5, y + h / 2, a * .6f)
        flush()
    }

    /** 标注线：从物体上的点折一下再接一条水平托线，字写在托线上方。 */
    fun callout(x0: Float, y0: Float, x1: Float, y1: Float, len: Float, p: Float = 1f, a: Float = A.HI) {
        if (p <= 0) return
        val k = abs(y1 - y0); val dx = x1 - x0; val kx = x0 + sign(dx) * max(0f, abs(dx) - k * .7f)
        dot(x0, y0, 2.4f, a * clamp(p * 4)); arc(x0, y0, 6f, 0f, 360f, a * .55f, 1f, clamp(p * 3))
        val e = abs(x0 - kx) + hyp(x1 - kx, y1 - y0); val t = e / (e + abs(len))
        val s = 6.5f / max(1f, hyp(if (kx - x0 != 0f) kx - x0 else x1 - x0, if (kx == x0) y1 - y0 else 0f))
        val sx = if (kx == x0) lerp(x0, x1, s) else lerp(x0, kx, s); val sy = if (kx == x0) lerp(y0, y1, s) else y0
        path(pts(sx, sy, kx, y0, x1, y1), a * .75f, 1.2f, clamp(p / t))
        path(pts(x1, y1, x1 + len, y1), a, 1.6f, inv(p, t, 1f))
    }

    // ---------- 文字 ----------

    private var wKey = LongArray(1024)
    private var wVal = FloatArray(1024)
    private var wN = 0

    /** 一个字的宽度，量过的记下来。 */
    private fun cw(s: String, i: Int, j: Int, size: Float, f: Font): Float {
        val key = (s.codePointAt(i).toLong() shl 32) or (rnd(size * 100).toLong() shl 2) or f.ordinal.toLong()
        var h = slot(key)
        if (wKey[h] == key) return wVal[h]
        if (wN * 2 >= wKey.size) {
            val k = wKey; val v = wVal; val big = if (k.size < 16384) k.size * 2 else k.size
            wKey = LongArray(big); wVal = FloatArray(big); wN = 0
            if (big > k.size) for (m in k.indices) if (k[m] != 0L) { val o = slot(k[m]); wKey[o] = k[m]; wVal[o] = v[m]; wN++ }
            h = slot(key)
        }
        val w = pen.width(s, i, j, size, f)
        wKey[h] = key; wVal[h] = w; wN++
        return w
    }
    private fun slot(key: Long): Int {
        var h = ((key * -7046029254386353131L) ushr 40).toInt() and (wKey.size - 1)
        while (wKey[h] != 0L && wKey[h] != key) h = (h + 1) and (wKey.size - 1)
        return h
    }

    /** 一行字的宽度，ls = 字距。 */
    fun w(s: String, size: Float, f: Font = Font.NUM, ls: Float = 0f): Float {
        var v = 0f; var i = 0; var n = 0
        while (i < s.length) { val j = s.offsetByCodePoints(i, 1); v += cw(s, i, j, size, f); i = j; n++ }
        return v + ls * max(0, n - 1)
    }

    /**
     * 一行字，y 是垂直中线。p < 1 时逐字从一条细缝里张开；lit 给每个字单独的亮度。返回右边界。
     */
    fun text(s: String, x: Float, y: Float, size: Float, al: Al = Al.L, a: Float = A.MAX, f: Font = Font.NUM, ls: Float = 0f, p: Float = 1f, lit: FloatArray? = null): Float {
        if (p <= 0 || s.isEmpty()) return 0f
        val w = this.w(s, size, f, ls)
        val x0 = when (al) { Al.C -> x - w / 2; Al.R -> x - w; Al.L -> x }
        val q = p * (s.codePointCount(0, s.length) + 2.5f); val base = y + size * DROP
        var px = x0; var i = 0; var n = 0
        while (i < s.length) {
            val j = s.offsetByCodePoints(i, 1); val cw = cw(s, i, j, size, f); val k = clamp((q - n) / 2.5f)
            if (k > 0 && s[i] != ' ') {
                val ink = ink(a * (if (lit != null && n < lit.size) lit[n] else 1f) * (if (k < 1) .35f + .65f * k else 1f))
                if (ink != 0) {
                    if (k < 1) {
                        val h = size * 1.25f * easeOut(k)
                        pen.clip(px - 2, y - h / 2, cw + 4, h); pen.glyph(s, i, j, px, base, size, f, ink); pen.pop()
                        if (k < .85f) { pen.box(px, y - h / 2 - .6f, cw * .9f, 1.2f, ink); pen.box(px, y + h / 2 - .6f, cw * .9f, 1.2f, ink) }
                    } else pen.glyph(s, i, j, px, base, size, f, ink)
                }
            }
            px += cw + ls; i = j; n++
        }
        return x0 + w
    }

    /** 滚动数字（里程表）：v 是小数也行，进位时高位跟着转。al = R 时 x 是右边界。返回总宽。 */
    fun roll(v0: Float, n: Int, x: Float, y: Float, size: Float, a: Float = A.MAX, f: Font = Font.NUM, p: Float = 1f, al: Al = Al.L, pad: Boolean = false): Float {
        if (p <= 0) return 0f
        var dw = 0f
        for (i in 0..9) dw = max(dw, cw(DIGITS, i, i + 1, size, f))
        val h = size * .98f; val v = max(0f, v0); val spin = (1 - p) * 14; val w0 = dw * n
        var px = if (al == Al.R) x - dw else x + w0 - dw
        val ink = ink(a * clamp(p * 1.5f)); var carry = inv(frac(v), .62f, 1f); var q = v.toLong()
        pen.clip(px - dw * (n - 1) - 2, y - h / 2, w0 + 4, h)
        for (i in 0 until n) {
            val d = (q % 10).toInt(); val show = pad || q > 0 || i == 0
            val r = easeIo(carry) + spin * (1 + i * .4f); val b = flr(r); val fr = r - b
            if (show) digit(d + b, px, dw, y - fr * h, size, f, ink)
            if (fr != 0f && (show || carry > 0)) digit(d + b + 1, px, dw, y + (1 - fr) * h, size, f, ink)
            if (d != 9) carry = 0f
            px -= dw; q /= 10
        }
        pen.pop()
        return w0
    }
    private fun digit(d: Int, x: Float, dw: Float, y: Float, size: Float, f: Font, ink: Int) {
        val g = d % 10
        if (ink != 0) pen.glyph(DIGITS, g, g + 1, x + (dw - cw(DIGITS, g, g + 1, size, f)) / 2, y + size * DROP, size, f, ink)
    }

    // ---------- 声音 ----------

    /** 波形：f(0..1) → -1..1，两端自动收尖。 */
    inline fun wave(x: Float, y: Float, w: Float, h: Float, a: Float = A.HI, lw: Float = 1.4f, p: Float = 1f, n: Int = 120, f: (Float) -> Float) {
        if (p <= 0) return
        val o = pts()
        for (i in 0..n) { val u = i / n.toFloat(); o.add(x + w * lerp(.5f, u, p), y - f(u) * h * sin(Math.PI.toFloat() * u)) }
        path(o, a, lw)
    }

    /** 频谱柱：v 0..1，沿 (x0,y0)→(x1,y1) 站一排，h0→h1 是两头的最大高度；cap = 峰值小帽。 */
    fun bars(v: FloatArray, x0: Float, y0: Float, x1: Float, y1: Float, h0: Float, h1: Float, a: Float = A.HI, lw: Float = 2f, p: Float = 1f, cap: FloatArray? = null) {
        val n = v.size
        for (i in 0 until n) {
            val u = if (n > 1) i / (n - 1f) else 0f; val k = u * u * .55f + u * .45f; val x = lerp(x0, x1, k); val y = lerp(y0, y1, k); val top = lerp(h0, h1, k)
            seg(x, y, x, y - top * v[i] * clamp(p * 2.2f - u * 1.2f), a * lerp(.45f, 1f, k), lerp(lw * .55f, lw, k))
            if (cap != null && i < cap.size) { val z = top * cap[i] * p; seg(x - lw * .5f, y - z - 2.5f, x + lw * .5f, y - z - 2.5f, lerp(.5f, 1f, k), 1.4f) }
        }
        flush()
    }

    // ---------- 贴着地面 / 桌面 ----------

    private val theGround = Ground()
    private val thePlane = Plane()

    /** 地面坐标系：灭点 (vx, vy)，z = 1 时在灭点下方 drop 像素。全页共用一份。 */
    fun ground(vx: Float, vy: Float, drop: Float, shift: Float = 0f): Ground = theGround.set(vx, vy, drop, shift)

    /** 导航光带：path 给出中线左右偏移，half 半宽；箭头朝前流。path 写成页面的成员，不要在 draw 里新建。 */
    fun ribbon(g: Ground, path: Curve, half: Float, z0: Float, z1: Float, flow: Float, p: Float = 1f, a: Float = 1f, gap: Float = 1.16f, edge: Float = A.HI) {
        val zt = z0 * pow(z1 / z0, p); val m = 34
        for (j in 0..1) {
            val s = j * 2 - 1; val o = pts()
            for (i in 0..m) {
                val z = z0 * pow(zt / z0, i / m.toFloat()); val e = z * .01f; val d = (path.x(z + e) - path.x(z - e)) / (2 * e); val l = hyp(d, 60f)
                val zz = z * (1 - s * (d / l) * .06f); o.add(g.x(path.x(z) + s * half * (60 / l), zz), g.y(zz))
            }
            fade(o, 1.5f) { u, _ -> a * edge * min(1f, min(u * 5, (1 - u) * 3)) }
        }
        val fr = frac(flow); val w = half * .74f; val l0 = ln(z0); val l1 = ln(z1)
        for (i in -1 until 60) {                                     // 箭头按等比间隔排，近疏远密，正好等于地面等距
            val z = z0 * pow(gap, i + 1 - fr)
            if (z * gap > zt) break
            if (z < z0 * .98f) continue
            val z2 = z * pow(gap, .42f); val z3 = z * pow(gap, .46f); val c1 = path.x(z); val c2 = path.x(z3)
            val mid = z2 * pow(gap, .3f); val tip = z3 * pow(gap, .62f)
            val o = pts().add(g.x(c1 - w, z), g.y(z)).add(g.x(path.x(z2), mid), g.y(mid)).add(g.x(c1 + w, z), g.y(z)).add(g.x(c1 + w, z2), g.y(z2)).add(g.x(c2, tip), g.y(tip)).add(g.x(c1 - w, z2), g.y(z2))
            val v = a * lerp(1f, .3f, inv(ln(z), l0, l1)) * min(1f, inv(z, z0, z0 * 1.25f) + .2f)
            fill(o, v * .13f); path(o, v, 1.5f, 1f, true)
        }
    }

    /** 平面贴图：四个角（左上 右上 右下 左下，共 8 个数）→ (u, v) 到屏幕。全页共用一份。 */
    fun plane(q: FloatArray): Plane = thePlane.set(q)

    /** 贴面文字：在 (u, v) 处按当地的方向和大小写字，size 以平面高度为 1。 */
    fun planeText(q: Plane, s: String, u: Float, v: Float, size: Float, al: Al = Al.L, a: Float = A.MAX, f: Font = Font.NUM, p: Float = 1f) {
        val e = .01f; val ox = q.x(u, v); val oy = q.y(u, v)
        val ux = q.x(u + e, v) - ox; val uy = q.y(u + e, v) - oy; val vx = q.x(u, v + e) - ox; val vy = q.y(u, v + e) - oy
        val asp = hyp(ux, uy) / hyp(vx, vy) * .92f
        pen.push(ux / asp, uy / asp, vx, vy, ox, oy)                 // e = .01、字号以 100 为单位，两个系数正好约掉
        text(s, 0f, 0f, size * 100, al, a, f, 0f, p)
        pen.pop()
    }

    // ---------- 线框小模型 ----------

    /** 旋转体：prof = 半径, 高, 半径, 高…（-1..1），seg 条经线；转 ry°，俯 rx°；p 从下往上长出来；sweep = 扫描亮环的高度（NaN = 没有）。 */
    fun lathe(prof: FloatArray, cx: Float, cy: Float, sx: Float, sy: Float, ry: Float, rx: Float, p: Float = 1f, a: Float = A.MID, seg: Int = 14, sweep: Float = Float.NaN) {
        val cX = cos(rx * RAD); val sX = sin(rx * RAD); val lim = lerp(-1.05f, 1.05f, p); val n = prof.size / 2
        for (j in 0 until n) {
            val r = prof[j * 2]; val h = prof[j * 2 + 1]
            if (h > lim) continue
            val g = if (sweep.isNaN()) 1f else 1 + 2.4f * bell(h - sweep, .16f)
            for (i in 1..36) rib(r, h, (i - 1) / 36f * TAU, r, h, i / 36f * TAU, cx, cy, sx, sy, cX, sX, a * g)
        }
        for (i in 0 until seg) {
            val d = i / seg.toFloat() * TAU + ry * RAD
            for (j in 1 until n) {
                val h = prof[j * 2 + 1]
                if (h > lim) continue
                val g = if (sweep.isNaN()) 1f else 1 + 2 * bell(h - sweep, .2f)
                rib(prof[j * 2 - 2], prof[j * 2 - 1], d, prof[j * 2], h, d, cx, cy, sx, sy, cX, sX, a * g * .8f)
            }
        }
        flush()
    }
    private fun bell(x: Float, w: Float) = exp(-(x / w) * (x / w))
    private fun rib(r0: Float, h0: Float, d0: Float, r1: Float, h1: Float, d1: Float, cx: Float, cy: Float, sx: Float, sy: Float, cX: Float, sX: Float, a: Float) {
        val z0 = r0 * cos(d0); val z1 = r1 * cos(d1)
        seg(cx + r0 * sin(d0) * sx, cy - (h0 * cX + z0 * sX) * sy, cx + r1 * sin(d1) * sx, cy - (h1 * cX + z1 * sX) * sy, a * clamp((z0 + z1) * cX * .5f + .62f, .12f, 1f))
    }

    private val depth = FloatArray(256)
    /** 任意线框：每条线 = x, y, z, x, y, z…。 */
    fun wire(lines: Array<FloatArray>, cx: Float, cy: Float, s: Float, ry: Float, rx: Float, a: Float = A.MID, w: Float = 1.2f, p: Float = 1f) {
        val cY = cos(ry * RAD); val sY = sin(ry * RAD); val cX = cos(rx * RAD); val sX = sin(rx * RAD)
        for (l in lines) {
            val n = min(l.size / 3, depth.size); val o = pts()
            for (i in 0 until n) {
                val x = l[i * 3]; val y = l[i * 3 + 1]; val z = l[i * 3 + 2]
                val x1 = x * cY + z * sY; val z1 = -x * sY + z * cY; val y1 = y * cX - z1 * sX; val z2 = y * sX + z1 * cX; val k = 5 / (5 + z2)
                o.add(cx + x1 * s * k, cy + y1 * s * k); depth[i] = z2
            }
            fade(o, w, p) { u, _ -> a * clamp(.62f - depth[min(n - 1, flr(u * (n - 1)))] * .32f, .18f, 1f) }
        }
    }

    // ---------- 快门、亮点、冲击环 ----------

    /** 光圈叶片：open 1 = 全开（圆孔 = r），0 = 合上。 */
    fun iris(cx: Float, cy: Float, r: Float, open: Float, a: Float = A.HI, rot: Float = 0f, n: Int = 6) {
        val R = r * 1.02f; val q = r * lerp(.02f, .93f, open) / cos(Math.PI.toFloat() / n)
        arc(cx, cy, R, 0f, 360f, a, 1.6f)
        for (i in 0 until n) {
            val d = i * 360f / n + rot + (1 - open) * 46; val d1 = d + 360f / n
            val bx = q * sin(d * RAD); val by = -q * cos(d * RAD); val dx = q * sin(d1 * RAD) - bx; val dy = -q * cos(d1 * RAD) - by
            val l = hyp(dx, dy).let { if (it == 0f) 1f else it }; val ux = dx / l; val uy = dy / l
            val b = bx * ux + by * uy; val t = -b + sqrt(max(0f, b * b - (bx * bx + by * by) + R * R))
            path(pts(cx + bx, cy + by, cx + bx + ux * t, cy + by + uy * t), a, 1.4f)
        }
    }

    /** 亮点：一切从这里展开，也收回到这里。u 0..1：点亮 → 横竖两条细光拉开 → 一圈涟漪散掉。 */
    fun spark(x: Float, y: Float, u: Float, r: Float = 1f) {
        if (u <= 0 || u >= 1) return
        val f = sin(Math.PI.toFloat() * pow(u, .55f)); val e = easeExpo(u)
        dot(x, y, (1.2f + 3.4f * f) * r, min(1f, f * 1.6f))
        for (i in 0..3) {
            val dx = if (i == 0) 1 else if (i == 1) -1 else 0; val dy = if (i == 2) 1 else if (i == 3) -1 else 0; val l = (if (i < 2) 230 else 46) * e * r
            fade(pts(x + dx * 4, y + dy * 4, x + dx * l, y + dy * l), 1.2f) { z, _ -> pow(1 - z, 1.6f) * f * .95f }
        }
        arc(x, y, 64 * e * r, 0f, 360f, (1 - u) * .8f, 1.1f); arc(x, y, 30 * e * r, 0f, 360f, (1 - u) * .45f, 1f)
    }

    /** 冲击环：从一点炸开（响指、确认）。u 0..1。 */
    fun burst(x: Float, y: Float, u: Float, r: Float = 120f, a: Float = 1f) {
        if (u <= 0 || u >= 1) return
        val e = easeExpo(u); val f = 1 - u
        for (i in 0..2) arc(x, y, r * e * (1 - i * .23f), 0f, 360f, a * f * (1 - i * .3f), 2.2f - i * .6f)
        ticks(x, y, r * e * .55f, r * .3f * f, 0f, 360f, 15f, 1.5f) { _, i, _ -> a * f * (if (i % 2 != 0) .45f else .95f) }
    }

    companion object {
        const val W = 480f
        const val H = 380f
        private const val DIGITS = "0123456789"
        /** 中线到基线：0.04 是零件库自己的下移，0.3157 是浏览器 textBaseline = middle 按 Jura 的升降部算出来的值。 */
        private const val DROP = .04f + .3157f
        fun ink(a: Float) = rnd(clamp(a) * 64)
    }
}

/** 中线左右偏移：路面距离 z → 偏移。 */
fun interface Curve { fun x(z: Float): Float }

/** 地面：左右 X、前后 Z → 屏幕点。 */
class Ground {
    private var vx = 0f; private var vy = 0f; private var drop = 0f; private var shift = 0f
    fun set(vx: Float, vy: Float, drop: Float, shift: Float): Ground { this.vx = vx; this.vy = vy; this.drop = drop; this.shift = shift; return this }
    fun x(X: Float, Z: Float) = vx + (X + shift) / Z
    fun y(Z: Float) = vy + drop / Z
}

/** 四个角定的透视平面。 */
class Plane {
    private var a = 1f; private var b = 0f; private var c = 0f; private var d = 0f; private var e = 1f; private var f = 0f; private var g = 0f; private var h = 0f
    fun set(q: FloatArray): Plane {
        val dx1 = q[2] - q[4]; val dx2 = q[6] - q[4]; val dx3 = q[0] - q[2] + q[4] - q[6]
        val dy1 = q[3] - q[5]; val dy2 = q[7] - q[5]; val dy3 = q[1] - q[3] + q[5] - q[7]
        val det = dx1 * dy2 - dx2 * dy1
        g = (dx3 * dy2 - dx2 * dy3) / det; h = (dx1 * dy3 - dx3 * dy1) / det
        a = q[2] - q[0] + g * q[2]; b = q[6] - q[0] + h * q[6]; c = q[0]
        d = q[3] - q[1] + g * q[3]; e = q[7] - q[1] + h * q[7]; f = q[1]
        return this
    }
    fun x(u: Float, v: Float) = (a * u + b * v + c) / (g * u + h * v + 1)
    fun y(u: Float, v: Float) = (d * u + e * v + f) / (g * u + h * v + 1)
}
