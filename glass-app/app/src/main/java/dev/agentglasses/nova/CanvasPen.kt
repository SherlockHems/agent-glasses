package dev.agentglasses.nova

import android.content.res.AssetManager
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Matrix
import android.graphics.Paint
import android.graphics.Path
import android.graphics.Typeface
import kotlin.math.abs

/**
 * 画笔的真机实现：android.graphics.Canvas。只用 drawLines / drawPath / drawArc / drawCircle / drawRect / drawText / clipRect / concat，
 * 没有滤镜、阴影、渐变；画笔、路径、矩阵都只建一份反复用。只出绿光：颜色 = rgba(0, 255, 0, 亮度)。
 */
class CanvasPen(assets: AssetManager) : Pen {
    var canvas: Canvas = Canvas()

    private val line = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.STROKE; strokeCap = Paint.Cap.BUTT; strokeJoin = Paint.Join.MITER; strokeMiter = 3f }
    private val solid = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.FILL }
    private val path = Path()
    private val matrix = Matrix()
    private val cells = FloatArray(9).also { it[8] = 1f }

    // 下标 = Font.ordinal：0 常规，1 细，2 中
    private val latin: Array<Paint>
    private val cjk: Array<Paint>

    init {
        fun face(name: String) = runCatching { Typeface.createFromAsset(assets, name) }.getOrDefault(Typeface.DEFAULT)
        fun paint(f: Typeface) = Paint(Paint.ANTI_ALIAS_FLAG or Paint.SUBPIXEL_TEXT_FLAG or Paint.LINEAR_TEXT_FLAG).apply { typeface = f; hinting = Paint.HINTING_OFF }
        val jura = paint(face("Jura-Medium.ttf"))
        latin = arrayOf(jura, paint(face("Jura-Light.ttf")), jura)
        cjk = arrayOf(paint(face("NovaCJK-Regular.otf")), paint(face("NovaCJK-Light.otf")), paint(face("NovaCJK-Medium.otf")))
    }

    /** Jura 里没有的字（中文、全角标点、箭头）用 NovaCJK，再没有就落回系统字体。 */
    private fun face(s: String, i: Int, size: Float, f: Font): Paint {
        val c = s[i].code
        val p = (if (c >= 0x2E80 || c in 0x2190..0x2193) cjk else latin)[f.ordinal]
        if (p.textSize != size) p.textSize = size
        return p
    }

    override fun lines(xy: FloatArray, n: Int, ink: Int, w: Float) {
        line.color = INK[ink]; line.strokeWidth = w
        canvas.drawLines(xy, 0, n, line)
    }

    private fun trace(p: Poly, close: Boolean) {
        path.rewind()
        path.moveTo(p.x(0), p.y(0))
        for (i in 1 until p.n) path.lineTo(p.x(i), p.y(i))
        if (close) path.close()
    }

    override fun stroke(p: Poly, ink: Int, w: Float, close: Boolean) {
        line.color = INK[ink]; line.strokeWidth = w
        if (p.n == 2) { canvas.drawLine(p.x(0), p.y(0), p.x(1), p.y(1), line); return }
        trace(p, close)
        canvas.drawPath(path, line)
    }

    override fun fill(p: Poly, ink: Int) {
        solid.color = INK[ink]
        trace(p, true)
        canvas.drawPath(path, solid)
    }

    override fun arc(cx: Float, cy: Float, r: Float, start: Float, sweep: Float, ink: Int, w: Float) {
        line.color = INK[ink]; line.strokeWidth = w
        if (abs(sweep) >= 359.99f) canvas.drawCircle(cx, cy, r, line)
        else canvas.drawArc(cx - r, cy - r, cx + r, cy + r, start - 90, sweep, false, line)
    }

    override fun dot(cx: Float, cy: Float, r: Float, ink: Int) { solid.color = INK[ink]; canvas.drawCircle(cx, cy, r, solid) }

    override fun box(x: Float, y: Float, w: Float, h: Float, ink: Int) { solid.color = if (ink < 0) Color.BLACK else INK[ink]; canvas.drawRect(x, y, x + w, y + h, solid) }

    override fun glyph(s: String, i: Int, j: Int, x: Float, y: Float, size: Float, f: Font, ink: Int) {
        val p = face(s, i, size, f)
        p.color = INK[ink]
        canvas.drawText(s, i, j, x, y, p)
    }

    // measureText 会把宽度进位成整数，这里要小数
    override fun width(s: String, i: Int, j: Int, size: Float, f: Font): Float = face(s, i, size, f).getRunAdvance(s, i, j, i, j, false, j)

    override fun clip(x: Float, y: Float, w: Float, h: Float) { canvas.save(); canvas.clipRect(x, y, x + w, y + h) }

    override fun push(a: Float, b: Float, c: Float, d: Float, e: Float, f: Float) {
        cells[0] = a; cells[1] = c; cells[2] = e; cells[3] = b; cells[4] = d; cells[5] = f
        matrix.setValues(cells)
        canvas.save(); canvas.concat(matrix)
    }

    override fun pop() = canvas.restore()

    private companion object {
        val INK = IntArray(65) { Color.argb(Math.round(it / 64f * 255), 0, 255, 0) }
    }
}
