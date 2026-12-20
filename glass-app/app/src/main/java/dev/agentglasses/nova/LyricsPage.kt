package dev.agentglasses.nova

import org.json.JSONArray

/** 第 5 页 · 歌词加频谱。频谱沿着窗外的护栏站成一排；当前一句逐字亮过去。对应网页版 pages/5_lyrics.js。 */
class LyricsPage : NovaPage("lyrics", 350f, 190f) {
    private class Line(val t0: Float, val s: String, val len: Float) { val lit = FloatArray(s.codePointCount(0, s.length)) }

    private val song = str("song", "夜车")
    private val pos = num("pos", 84f)
    private val len = num("len", 212f)
    /** [[第几秒唱, 歌词, 唱多久]…]；第一句当作「上一句」，不画。 */
    private val lines = custom("lines", LINES) { o -> val a = o as JSONArray; Array(a.length()) { i -> a.getJSONArray(i).let { l -> Line(l.getDouble(0).toFloat(), l.getString(1), l.optDouble(2, 3.0).toFloat()) } } }
    /** 频谱 0..1：第一个是远处（高音），最后一个是近处（低音）。peak = 峰值小帽，hist = 前几帧的频谱。 */
    private val spec = vec("spec")
    private val peak = vec("peak")
    private val hist = custom("hist", emptyArray<FloatArray>()) { o -> val a = o as JSONArray; Array(a.length()) { floats(a.opt(it)) } }
    private val rail = vec("rail", 104f, 221f, 476f, 262f)
    private val tall = vec("tall", 26f, 88f)
    private val info = vec("info", 452f, 40f)
    private val at = vec("at", 286f, 110f)
    private val beat = time("beat", 0f)
    private val clock = IntText { v -> mm(v / 10000) + " / " + mm(v % 10000) }

    override fun bones(b: Bones) {
        val r = rail.v; val c = info.v; val m = at.v
        for (i in 0..8) { val u = (i + .5f) / 9; val x = lerp(r[0], r[2], u); val y = lerp(r[1], r[3], u); b.line(x, y, x, y - 16 - 50 * u) }
        b.line(r[0], r[1], r[2], r[3]); for (i in 0..2) b.line().arc(c[0], c[1], 22f, i * 120f, i * 120f + 120); b.line(m[0] - 180, m[1] + 27, m[0] + 180, m[1] + 27)
    }

    override fun draw(k: Kit, t: Float) {
        val ax = rail.v[0]; val ay = rail.v[1]; val bx = rail.v[2]; val by = rail.v[3]; val p = k.at(.4f, 1.2f); val s = if (spec.v.size > 1) spec.v else FLAT
        // ① 频谱天际线 + 前几帧的山脊线往近处推
        for (j in hist.v.size downTo 1) {
            val h = hist.v[j - 1]; val dx = -j * 7; val dy = j * 6.5f; val o = k.pts()
            for (i in h.indices) { val u = i / (h.size - 1f); val e = u * u * .55f + u * .45f; o.add(lerp(ax, bx, e) + dx * lerp(.3f, 1f, e), lerp(ay, by, e) + dy * lerp(.25f, 1f, e) - h[i] * lerp(8f, 30f, e) * p) }
            k.path(o, .46f * p * (1 - j / 6.5f), 1.1f)
        }
        k.fade(k.pts(ax, ay, bx, by), 1.4f, p) { u, _ -> p * lerp(.25f, .8f, u) }
        k.bars(s, ax, ay, bx, by, tall.v[0], tall.v[1], .95f, 2.4f, p, peak.v)
        for (i in s.indices) { val u = i / (s.size - 1f); val e = u * u * .55f + u * .45f; val x = lerp(ax, bx, e); val y = lerp(ay, by, e) + 3; k.seg(x, y, x, y + s[i] * lerp(6f, 18f, e) * p, .2f, lerp(1f, 2.6f, e)) }
        k.flush()
        // ② 唱片环：圆环 = 整首歌，亮的一段 = 唱到哪；鼓点一下它就撑一下
        val q = k.at(.6f, .8f); val cx = info.v[0]; val cy = info.v[1]; val bt = beat.v; val r = 22 + 2.2f * bt
        k.arc(cx, cy, r, 0f, 360f, A.DIM * q, 1.2f); k.arc(cx, cy, r, 0f, 360 * pos.v / len.v, q, 3.2f, q)
        k.ticks(cx, cy, 12f, 5f, 0f, 360f, 30f) { _, i, _ -> q * (.25f + (if (i % 3 == 0) .6f * bt else 0f)) }; k.dot(cx, cy, 3 + 2 * bt, q)
        k.text(song.v, cx - 36, cy - 11, 25f, Al.R, .95f, ls = 2f, p = k.at(.8f, .5f, Ease.LIN)); k.text(clock.of(flr(pos.v) * 10000 + flr(len.v)), cx - 36, cy + 14, 17f, Al.R, A.HI, p = k.at(1f, .5f, Ease.LIN))
        // ③ 歌词：当前句最大最亮，逐字亮过去；下一句在下面等着
        val all = lines.v; var cur = 0; val kin = k.at(.9f, .6f)
        for (i in all.indices) if (t >= all[i].t0 - .25f) cur = i
        for (i in 1 until all.size) {
            if (i > cur + 1) break
            val l = all[i]; val on = into(t, l); val off = if (i + 1 < all.size) into(t, all[i + 1]) else 0f
            if (off >= 1) continue
            val wait = i == cur + 1 || on < 1; val y = lerp(at.v[1] + 46, at.v[1], on) - 40 * off
            val al = (if (wait) lerp(.5f, 1f, on) * pow(into(t, all[i - 1]), 4f) else 1f) * clamp(1 - off * 2.4f) * kin
            if (al <= .01f) continue
            val n = l.lit.size; val sc = lerp(23f, 41f, on) / 41; val mx = at.v[0]; val my = at.v[1] + 27
            if (on > .01f) for (j in 0 until n) l.lit[j] = lerp(1f, lerp(.42f, 1f, inv(t, l.t0 + j / n.toFloat() * l.len, l.t0 + (j + .8f) / n * l.len)), on)
            k.pen.push(sc, 0f, 0f, sc, mx, y); k.text(l.s, 0f, 0f, 41f, Al.C, al, Font.LIGHT, 2f, lit = if (on > .01f) l.lit else null); k.pen.pop()
            if (on >= 1 && off == 0f) {
                val w = k.w(l.s, 41f, Font.LIGHT, 2f); val u = inv(t, l.t0, l.t0 + l.len)
                k.path(k.pts(mx - w / 2, my, mx + w / 2, my), A.DIM * kin, 1.2f); k.path(k.pts(mx - w / 2, my, mx + w / 2, my), kin, 1.6f, u)
                if (u > 0 && u < 1) k.dot(mx - w / 2 + w * u, my, 2.8f, kin)
            }
        }
    }

    /** 这一句走到正位的进度。 */
    private fun into(t: Float, l: Line) = easeIo(inv(t, l.t0 - .25f, l.t0 + .3f))

    private companion object {
        val FLAT = FloatArray(72) { .1f }
        val LINES = arrayOf(Line(-2.4f, "晚风替我关上了门", 3f), Line(1f, "灯火一格一格往后退", 3f), Line(4.6f, "你的声音还留在耳边", 3f), Line(8.2f, "这一站不急着下车", 2.8f))
        fun mm(s: Int) = "${s / 60}:${(s % 60).toString().padStart(2, '0')}"
    }
}
