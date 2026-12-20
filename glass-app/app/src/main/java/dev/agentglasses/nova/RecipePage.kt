package dev.agentglasses.nova

import kotlin.math.abs

/** 第 2 页 · 菜谱。步骤条贴在台面上；锅沿一圈就是倒计时；食材套上线框扫一遍。对应网页版 pages/2_recipe.js。 */
class RecipePage : NovaPage("recipe", 126f, 101f) {
    private val steps = strs("steps", "打蛋", "切葱", "热油", "下锅", "出锅")
    private val cur = time("cur", 1f)
    private val todo = str("todo", "葱切葱花")
    private val hint = str("hint", "3 毫米一段")
    private val dish = str("dish", "番茄炒蛋")
    private val timer = num("timer", 24f)
    private val total = num("total", 60f)
    private val timerName = str("timerName", "热锅")
    private val next = str("next", "番茄")
    // 现场锚点（镜片坐标）：锅沿椭圆（中心、横竖半径、斜几度）、食材、台面四角、刀口。由识别结果给
    private val pan = vec("pan", 37.5f, 116.5f, 93.5f, 31f, -5.3f)
    private val item = vec("item", 165.5f, 214.5f, 29.5f, 26.5f)
    private val counter = vec("counter", 216f, 173f, 474f, 233f, 474f, 266f, 216f, 196f)
    private val knife = vec("knife", 200f, 287f, 276f, 292f)

    override fun bones(b: Bones) {
        val p = pan.v; val c = counter.v; val m = item.v
        for (i in 0..2) b.line().arc(p[0], p[1], p[2], i * 120f, i * 120f + 120, 20, p[3])
        b.line().arc(m[0], m[1], m[2], 0f, 180f, 18, m[3]); b.line().arc(m[0], m[1], m[2], 180f, 360f, 18, m[3])
        b.line(c[0], c[1], c[2], c[3]); b.line(c[6], c[7], c[4], c[5]); b.line(c[0], c[1], c[6], c[7]); b.line(c[2], c[3], c[4], c[5])
        b.line(262f, 92f, 470f, 92f); b.line(128f, 100f, 150f, 72f).add(234f, 72f); b.line(188f, 194f, 214f, 156f)
    }

    override fun draw(k: Kit, t: Float) {
        // ① 锅沿倒计时：一圈 60 格，走掉的暗下去
        val px = pan.v[0]; val py = pan.v[1]; val pr = pan.v[2]; val pq = pan.v[3]; val pa = pan.v[4]
        val p1 = k.at(.4f, .9f); val left = timer.v / total.v
        k.tilt(px, py, pa) {
            k.ticks(px, py, pr + 5, 9f, 0f, 360f, 6f, 1f, (pr + 5) * pq / pr) { a, i, _ ->
                val on = a / 360 <= left; val hot = abs(a / 360 - left) < .012f; val v = inv(p1 * 1.5f, i / 60f * .5f, i / 60f * .5f + .5f)
                if (hot) k.tick(v, 17f, 3f) else if (on) k.tick(v * .86f, 10f, 2f) else k.tick(v * .22f, 6f, 1f)
            }
            k.path(k.pts().arc(px, py, pr, 0f, 360f, 60, pq), A.LOW * p1, 1.1f, p1)
            for (i in 0..1) { val u = frac(t * .32f + i * .5f); k.path(k.pts().arc(px, py - 34 * u, pr * (1 - u * .12f), -80f, 80f, 24, pq), sin(Math.PI.toFloat() * u) * .3f * p1) }
        }
        k.callout(px + pr * cos(pa * RAD) * .965f + 2, py + pr * sin(pa * RAD) - pq * .22f, 150f, 72f, 86f, k.at(.9f, .7f, Ease.IO))
        k.roll(timer.v, 2, 149f, 44f, 56f, f = Font.LIGHT, p = k.at(1.1f, .7f), pad = true); k.text("秒", 217f, 57f, 18f, a = A.HI, p = k.at(1.4f, .3f))
        k.text(timerName.v, 153f, 88f, 19f, a = A.HI, p = k.at(1.3f, .4f, Ease.LIN))
        // ② 主信息：这一步做什么
        val r = 472f
        k.text(todo.v, r, 74f, 47f, Al.R, f = Font.LIGHT, ls = 1f, p = k.at(.8f, .8f, Ease.LIN)); k.fade(k.pts(r, 104f, r - 190, 104f), 1.6f, k.at(.7f, .6f)) { u, _ -> lerp(.9f, .1f, u) }
        k.text(hint.v, r, 124f, 24f, Al.R, .9f, p = k.at(1.3f, .6f, Ease.LIN)); k.text(dish.v, r, 30f, 19f, Al.R, A.HI, p = k.at(.6f, .5f, Ease.LIN))
        // ③ 台面步骤条：贴着台面躺下去的几格
        val q = k.plane(counter.v); val n = steps.v.size; val now = rnd(cur.v)
        for (i in 0 until n) {
            val g = k.at(1.2f + i * .13f, .5f, Ease.BACK)
            if (g <= 0) continue
            val u0 = (i + .04f) / n; val u1 = (i + .96f) / n; val up = (1 - g) * -.9f; val on = i == now; val done = i < now
            val box = k.pts(q.x(u0, up), q.y(u0, up), q.x(u1, up), q.y(u1, up), q.x(u1, 1 + up), q.y(u1, 1 + up), q.x(u0, 1 + up), q.y(u0, 1 + up))
            if (on) k.fill(box, g * (.1f + .04f * sin(t * 4)))
            k.path(box, g * (if (on) 1f else if (done) .5f else .34f), if (on) 1.6f else 1f, 1f, true)
            if (done) k.path(k.pts(q.x(u0, 1 + up), q.y(u0, 1 + up), q.x(u1, 1 + up), q.y(u1, 1 + up)), g * .9f, 1.8f)
            if (on) k.path(k.pts(q.x(u0, 1.2f), q.y(u0, 1.2f), q.x(u1, 1.2f), q.y(u1, 1.2f)), g, 2.2f, inv(t, 1.9f, 2.5f))
            k.planeText(q, steps.v[i], (u0 + u1) / 2, .5f + up, .62f, Al.C, g * (if (on) 1f else if (done) .55f else .7f))
        }
        // ④ 食材：线框从下往上长，扫描环上下走
        val ix = item.v[0]; val iy = item.v[1]; val rx = item.v[2]; val ry = item.v[3]; val p4 = k.at(1.7f, 1f, Ease.IO)
        if (p4 > 0) {
            k.lathe(TOMATO, ix, iy, rx, ry, t * 22, 24f, p4, .62f, 12, sin(t * 1.5f) * 1.05f)
            k.callout(ix + rx * .72f, iy - ry * .78f, 208f, 148f, 52f, k.at(2.4f, .6f, Ease.IO), A.MID); k.text(next.v, 211f, 134f, 20f, a = A.HI, p = k.at(2.8f, .4f, Ease.LIN))
        }
        // ⑤ 刀口标尺：每 3 毫米一道，亮的那道就是下一刀
        val p5 = k.at(2.2f, .7f)
        if (p5 > 0) {
            val ax = knife.v[0]; val ay = knife.v[1]; val dx = knife.v[2] - ax; val dy = knife.v[3] - ay; val l = hyp(dx, dy); val nx = -dy / l; val ny = dx / l; val m = 13; val hotAt = m - flr(t * 2.2f) % (m + 1)
            k.path(k.pts(ax - nx * 16, ay - ny * 16, ax + dx - nx * 16, ay + dy - ny * 16), A.MID, 1f, p5)
            for (i in 0..m) {
                val u = i / m.toFloat(); val x = ax + dx * u; val y = ay + dy * u; val hot = i == hotAt; val v = clamp(p5 * 2 - u); val e = if (hot) 17 else -7
                k.seg(x - nx * 16, y - ny * 16, x + nx * e, y + ny * e, v * (if (hot) 1f else .55f), if (hot) 2.4f else 1.2f)
            }
            k.flush()
        }
    }
}

/** 番茄的侧影：半径, 高, 半径, 高…（旋转体线框用）。 */
internal val TOMATO = floatArrayOf(.02f, -1f, .42f, -.93f, .74f, -.7f, .95f, -.35f, 1f, 0f, .94f, .36f, .74f, .68f, .45f, .86f, .2f, .84f, .05f, .74f)
