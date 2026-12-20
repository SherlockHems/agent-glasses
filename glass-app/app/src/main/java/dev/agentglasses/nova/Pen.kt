package dev.agentglasses.nova

/**
 * NOVA 皮肤用到的全部绘图指令。零件库（Kit）和六页只认这个接口，不碰 android.graphics，所以能在电脑上单测。
 * 真机实现是 CanvasPen。坐标 480×380；ink = 亮度档 0..64（0 = 不画，64 = 全亮），单绿，黑 = 透明。
 */
interface Pen {
    /** 一批同粗细、同亮度的线段：xy 每 4 个数一段，n = 用到的 float 个数。 */
    fun lines(xy: FloatArray, n: Int, ink: Int, w: Float)
    fun stroke(p: Poly, ink: Int, w: Float, close: Boolean)
    fun fill(p: Poly, ink: Int)
    /** 圆弧描边：0° = 正上方，顺时针为正；|sweep| ≥ 360 = 整圈。 */
    fun arc(cx: Float, cy: Float, r: Float, start: Float, sweep: Float, ink: Int, w: Float)
    fun dot(cx: Float, cy: Float, r: Float, ink: Int)
    /** 实心矩形；ink < 0 = 画黑（挖空）。 */
    fun box(x: Float, y: Float, w: Float, h: Float, ink: Int)
    /** 画 s 的 [i, j) 这一个字，x 是左边，y 是基线。 */
    fun glyph(s: String, i: Int, j: Int, x: Float, y: Float, size: Float, f: Font, ink: Int)
    fun width(s: String, i: Int, j: Int, size: Float, f: Font): Float
    /** 裁剪到矩形，pop() 还原。 */
    fun clip(x: Float, y: Float, w: Float, h: Float)
    /** 叠一层仿射：x' = a·x + c·y + e，y' = b·x + d·y + f；pop() 还原。 */
    fun push(a: Float, b: Float, c: Float, d: Float, e: Float, f: Float)
    fun pop()
}

/** 数字英文用 Jura，中文用 NovaCJK。NUM = 常规，LIGHT = 细（主信息用），MID = 数字常规 + 中文中黑。 */
enum class Font { NUM, LIGHT, MID }

enum class Al { L, C, R }

/** 可反复用的点列。画法里不要新建，用 k.pts()。 */
class Poly(cap: Int = 64) {
    @JvmField var xy = FloatArray(cap * 2)
    @JvmField var n = 0

    fun clear(): Poly { n = 0; return this }

    fun add(x: Float, y: Float): Poly {
        if (n * 2 + 2 > xy.size) xy = xy.copyOf(xy.size * 2)
        xy[n * 2] = x; xy[n * 2 + 1] = y; n++
        return this
    }

    fun x(i: Int) = xy[i * 2]
    fun y(i: Int) = xy[i * 2 + 1]

    /** 接一段圆弧（ry 不同就是压扁的椭圆），分 seg 段。 */
    fun arc(cx: Float, cy: Float, r: Float, a0: Float, a1: Float, seg: Int = 28, ry: Float = r): Poly {
        for (i in 0..seg) { val d = lerp(a0, a1, i / seg.toFloat()) * RAD; add(cx + r * sin(d), cy - ry * cos(d)) }
        return this
    }

    /** 接一段三次贝塞尔。 */
    fun bez(ax: Float, ay: Float, bx: Float, by: Float, cx: Float, cy: Float, dx: Float, dy: Float, seg: Int = 20): Poly {
        for (i in 0..seg) {
            val t = i / seg.toFloat(); val u = 1 - t
            val a = u * u * u; val b = 3 * u * u * t; val c = 3 * u * t * t; val d = t * t * t
            add(a * ax + b * bx + c * cx + d * dx, a * ay + b * by + c * cy + d * dy)
        }
        return this
    }

    /** 按长度截到 p（0..1），结果写进 out。 */
    fun cut(p: Float, out: Poly): Poly {
        out.clear()
        if (n == 0 || p <= 0) return out
        if (p >= 1) { for (i in 0 until n) out.add(x(i), y(i)); return out }
        var total = 0f
        for (i in 1 until n) total += hyp(x(i) - x(i - 1), y(i) - y(i - 1))
        val goal = total * p
        var s = 0f
        out.add(x(0), y(0))
        for (i in 1 until n) {
            val d = hyp(x(i) - x(i - 1), y(i) - y(i - 1))
            if (s + d <= goal) { out.add(x(i), y(i)); s += d; continue }
            val f = (goal - s) / d
            out.add(lerp(x(i - 1), x(i), f), lerp(y(i - 1), y(i), f))
            break
        }
        return out
    }
}
