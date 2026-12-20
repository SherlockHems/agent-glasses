package dev.agentglasses.nova

/** 只记账不画的画笔：数指令条数，记住这一帧写了哪些字、线画到哪。width 按字号的固定比例给，不碰安卓。 */
class FakePen : Pen {
    var ops = 0; var segs = 0; var depth = 0; var maxInk = 0; var bad = 0
    val seen = StringBuilder()
    /** 关掉后一点不分配，量分配时用。 */
    var log = true

    fun reset() { ops = 0; segs = 0; maxInk = 0; bad = 0; seen.setLength(0) }
    private fun op(ink: Int, a: Float, b: Float) { ops++; if (ink > maxInk) maxInk = ink; if (ink > 64 || ink == 0 || a.isNaN() || b.isNaN()) bad++ }

    override fun lines(xy: FloatArray, n: Int, ink: Int, w: Float) { op(ink, xy[0], w); segs += n / 4; for (i in 0 until n) if (xy[i].isNaN()) bad++ }
    override fun stroke(p: Poly, ink: Int, w: Float, close: Boolean) { op(ink, p.x(0), w); for (i in 0 until p.n * 2) if (p.xy[i].isNaN()) bad++ }
    override fun fill(p: Poly, ink: Int) = op(ink, p.x(0), p.y(0))
    override fun arc(cx: Float, cy: Float, r: Float, start: Float, sweep: Float, ink: Int, w: Float) = op(ink, cx + r, start + sweep)
    override fun dot(cx: Float, cy: Float, r: Float, ink: Int) = op(ink, cx, cy + r)
    override fun box(x: Float, y: Float, w: Float, h: Float, ink: Int) = op(if (ink < 0) 1 else ink, x + w, y + h)
    override fun glyph(s: String, i: Int, j: Int, x: Float, y: Float, size: Float, f: Font, ink: Int) { op(ink, x, y); if (log) seen.append(s, i, j) }
    override fun width(s: String, i: Int, j: Int, size: Float, f: Font) = size * (if (s[i].code < 0x2E80) .6f else 1f)
    override fun clip(x: Float, y: Float, w: Float, h: Float) { depth++ }
    override fun push(a: Float, b: Float, c: Float, d: Float, e: Float, f: Float) { depth++ }
    override fun pop() { depth-- }
}
