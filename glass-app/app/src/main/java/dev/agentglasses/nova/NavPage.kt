package dev.agentglasses.nova

/** 第 3 页 · 骑行导航。贴着路面的光带，到路口拐弯；左上一眼读到「还有几米、往哪拐」；车把中间浮一只虚拟码表。对应网页版 pages/3_nav.js。 */
class NavPage : NovaPage("nav", 247f, 191f) {
    private val turn = str("turn", "left")
    private val dist = num("dist", 280f)
    private val road = str("road", "梧桐路")
    private val speed = num("speed", 18f)
    private val heading = num("heading", 10f)
    private val leftKm = num("left_km", 2.4f)
    private val leftMin = num("left_min", 8f)
    private val done = num("done", .38f)
    private val vp = vec("vp", 247f, 191f)
    private val drop = num("drop", 105f)
    private val lane = num("lane", -6f)
    private val half = num("half", 92f)
    private val bike = vec("bike", 242f, 338f)

    private val straight = Curve { 0f }
    private val speedText = IntText { it.toString() }
    private val minText = IntText { it.toString() }
    private val kmText = IntText { "还有 ${it / 10}.${it % 10} 公里" }
    private var way = 1
    private var roadText = ""

    override fun onData() {
        way = when (turn.v) { "left" -> 0; "right" -> 2; else -> 1 }
        roadText = (if (way == 0) "左转 " else if (way == 2) "右转 " else "直行 ") + road.v
    }

    override fun bones(b: Bones) {
        b.line(242f, 278f, 247f, 194f); b.line(168f, 278f, 240f, 196f); b.line(316f, 278f, 254f, 196f)
        b.line().arc(242f, 334f, 44f, -130f, 0f); b.line().arc(242f, 334f, 44f, 0f, 130f); b.line().arc(242f, 334f, 36f, -130f, 0f); b.line().arc(242f, 334f, 36f, 0f, 130f)
        for (j in 0..1) { val s = (if (j == 0) SHAFT else HEAD)[0]; val l = b.line(); for (i in 0..2) l.add(s[i * 2] + 14, s[i * 2 + 1] + 22) }
        b.line(16f, 104f, 180f, 104f); b.line().arc(150f, 190f, 312f, 75f, 89f); b.line().arc(150f, 190f, 312f, 89f, 103f); b.line(120f, 214f, 225f, 214f); b.line(214f, 103f, 236f, 172f)
    }

    override fun draw(k: Kit, t: Float) {
        val hf = half.v; val zt = 3.7f - .6f * inv(280 - dist.v, 0f, 60f); val sg = if (way == 0) -1 else 1; val g = k.ground(vp.v[0], vp.v[1], drop.v, lane.v)
        // ① 路面光带：直行段 + 拐弯段
        k.ribbon(g, straight, hf, 1.2f, zt, t * 1.35f, k.at(.35f, 1.1f, Ease.IO), gap = 1.27f)
        val pc = k.at(1.3f, .7f); val zc = zt + 1.2f
        if (pc > 0 && way != 1) {
            for (j in 0..1) {
                val s = j * 2 - 1; val o = k.pts()
                for (i in 0..15) {
                    val u = kotlin.math.min(i, 14) / 14f * 1.57f; val z = (if (i < 15) zt + 1.2f * sin(u) else zc) - s * .75f * sin(u)
                    o.add(g.x((if (i < 15) sg * hf * 1.7f * (1 - cos(u)) else sg * 900f) + sg * s * hf * cos(u), z), g.y(z))
                }
                k.fade(o, 1.4f, pc) { u, _ -> A.HI * (1 - u) + .05f }
            }
            for (i in 0..3) {
                val u = frac(i / 4f + t * .42f); val x = sg * (hf * 1.9f + 560 * u); val a = pow(sin(Math.PI.toFloat() * u), .7f) * .85f * pc; val e = sg * 58f; val z0 = zc - .62f; val z1 = zc + .85f
                val o = k.pts().add(g.x(x, z0), g.y(z0)).add(g.x(x + e, zc), g.y(zc)).add(g.x(x, z1), g.y(z1)).add(g.x(x + e * 1.1f, z1), g.y(z1)).add(g.x(x + e * 2.1f, zc), g.y(zc)).add(g.x(x + e * 1.1f, z0), g.y(z0))
                k.fill(o, a * .15f); k.path(o, a, 1.4f, 1f, true)
            }
        }
        // ② 路口锚点：地上一圈圈涟漪 + 立柱 + 标注线连到主信息
        val m = k.at(1.1f, .6f, Ease.BACK); val px = g.x(0f, zc); val py = g.y(zc)
        if (m > 0) {
            for (i in 0..1) { val u = frac(t * .6f + i * .5f); val r = (hf + 300 * u) / zc; k.path(k.pts().arc(px, py, r, 0f, 360f, 30, r * .2f), (1 - u) * .7f * m, 1.3f) }
            val top = py - 45 * m
            k.fade(k.pts(px, py, px, top), 2f) { u, _ -> .25f + .7f * u }; k.path(k.pts(px, top - 13, px + 8, top - 4, px, top + 5, px - 8, top - 4), m, 1.6f, 1f, true); k.dot(px, top - 4, 2.2f, m)
        }
        k.fade(k.pts(px - 11, py - 48, 214f, 103f, 16f, 103f), 1.2f, k.at(1.5f, .6f, Ease.IO)) { u, _ -> lerp(.85f, .4f, u) }
        // ③ 主信息：箭头 + 距离 + 路名
        val pa = k.at(.5f, .6f)
        k.arc(36f, 56f, 27f, 0f, 360f, pa, 1.6f, pa); k.arc(36f, 56f, 22.5f, t * 40, t * 40 + 70, A.LOW * pa)
        k.path(icon(k, SHAFT[way]), 1f, 3.6f, pa); k.path(icon(k, HEAD[way]), 1f, 3.6f, inv(pa, .6f, 1f))
        val w = k.roll(dist.v, 3, 70f, 54f, 80f, f = Font.LIGHT, p = k.at(.6f, .9f)); k.text("米", 76 + w, 75f, 26f, p = k.at(1f, .4f))
        k.text(roadText, 14f, 125f, 27f, a = .95f, ls = 1f, p = k.at(1.2f, .7f, Ease.LIN))
        // ④ 虚拟码表：浮在车把中间，旁边写当前朝向
        val pk = k.at(.7f, .9f); val cx = bike.v[0]; val cy = bike.v[1]
        k.path(k.pts(cx - 48, cy - 4, cx - 62, cy - 4), A.HI * pk, 1.6f); k.text(DIR[((rnd(heading.v / 45) % 8) + 8) % 8], cx - 68, cy - 4, 18f, Al.R, A.HI, p = k.at(1.2f, .5f, Ease.LIN))
        val sp = speed.v / 30; k.ticks(cx, cy - 4, 37f, 6f, -135f, 135f, 9f) { _, _, u -> if (pk > 0 && u <= sp * pk) k.tick(1f, 7f, 2.2f) else k.tick(.28f * pk, 5f, 1.2f) }
        k.arc(cx, cy - 4, 31f, -135f, 135f, A.DIM * pk)
        k.text(speedText.of(rnd(speed.v)), cx, cy - 5, 38f, Al.C, f = Font.LIGHT, p = pk); k.text("公里/时", cx, cy + 25, 13f, Al.C, A.HI, p = pk)
        // ⑤ 右缘：全程进度弧，亮点 = 现在骑到哪
        val pe = k.at(.9f, .9f); val r = 312f; val c0 = 103f; val c1 = 75f; val at = lerp(c0, c1, done.v)
        k.arc(150f, 190f, r, c0, c1, A.LOW, 1.2f, pe); k.arc(150f, 190f, r, c0, at, 1f, 2.2f, pe); k.ticks(150f, 190f, r - 7, 5f, c1, c0, 2.8f) { _, i, _ -> pe * (if (i % 5 != 0) .2f else .55f) }
        val ex = 150 + r * sin(at * RAD); val ey = 190 - r * cos(at * RAD); k.dot(ex, ey, 3.2f, pe); k.arc(ex, ey, 8 + 3 * sin(t * 4), 0f, 360f, pe * .5f)
        k.text(minText.of(rnd(leftMin.v)), 416f, 35f, 46f, Al.R, .92f, Font.LIGHT, p = k.at(1.1f, .5f)); k.text("分钟", 422f, 43f, 19f, a = A.HI, p = k.at(1.2f, .5f))
        k.text(kmText.of(rnd(leftKm.v * 10)), 462f, 72f, 19f, Al.R, A.HI, p = k.at(1.3f, .5f))
    }

    private fun icon(k: Kit, s: FloatArray): Poly { val o = k.pts(); for (i in 0 until s.size / 2) o.add(36 + (s[i * 2] - 20) * .86f, 56 + (s[i * 2 + 1] - 22) * .86f); return o }

    private companion object {
        // 下标：0 左转，1 直行，2 右转
        val SHAFT = arrayOf(floatArrayOf(34f, 46f, 34f, 16f, 6f, 16f), floatArrayOf(20f, 46f, 20f, 4f), floatArrayOf(6f, 46f, 6f, 16f, 34f, 16f))
        val HEAD = arrayOf(floatArrayOf(17f, 4f, 5f, 16f, 17f, 28f), floatArrayOf(8f, 16f, 20f, 4f, 32f, 16f), floatArrayOf(23f, 4f, 35f, 16f, 23f, 28f))
        val DIR = arrayOf("朝北", "朝东北", "朝东", "朝东南", "朝南", "朝西南", "朝西", "朝西北")
    }
}
