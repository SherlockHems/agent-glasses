package dev.agentglasses.nova

/** 第 6 页 · 响指触发。听到响指（冲击环）→ 对焦框收紧锁住 → 快门一合一开 → 照片缩到角上 → 标注线拉出识别结果。对应网页版 pages/6_snap.js。 */
class SnapPage : NovaPage("snap", 273f, 101f) {
    // 时间点（这一页打开后的秒数）：打响 / 锁定 / 快门 / 出结果。没发生就发一个很大的数，发生了再发真的时刻
    private val snap = time("snap", 1.5f)
    private val lock = time("lock", 2.15f)
    private val shot = time("shot", 2.95f)
    private val found = time("found", 4f)
    private val snapAt = vec("snapAt", 273f, 101f)
    private val hand = vec("hand", 292f, 130f, 176f, 168f)
    private val label = vec("label", 186f, 56f)
    private val ear = vec("ear", 300f, 318f, 168f)
    private val target = vec("target", 165.5f, 214.5f, 82f, 74f)
    private val wait = str("wait", "等一个响指")
    private val got = str("got", "响指")
    private val name_ = str("name", "番茄")
    private val does = str("does", "做番茄炒蛋")
    private val go = str("go", "打开菜谱")
    /** 识别到的东西的侧影：[[半径, 高]…]，旋转成线框。 */
    private val model = custom("model", TOMATO) { o -> floats(o).takeIf { it.size >= 4 && it.size % 2 == 0 } }

    override fun bones(b: Bones) {
        val x = hand.v[0]; val y = hand.v[1]; val w = hand.v[2] / 2; val h = hand.v[3] / 2
        for (i in 0..3) { val sx = if (i == 0 || i == 3) 1 else -1; val sy = if (i < 2) 1 else -1; val a = x - sx * w; val c = y - sy * h; b.line(a + sx * 26, c, a, c).add(a, c + sy * 26) }
        for (i in 0..5) b.line().arc(x, y, 112f, i * 60f, i * 60f + 44)
    }

    override fun draw(k: Kit, t: Float) {
        val snap = snap.v; val lock = lock.v; val shot = shot.v; val found = found.v
        val tx = target.v[0]; val ty = target.v[1]; val tw = target.v[2]; val th = target.v[3]; val sx = snapAt.v[0]; val sy = snapAt.v[1]
        val cutAt = shot + .26f; val after = inv(t, snap, snap + .25f)
        // ① 待命：底部一条安静的声波，手边一圈慢转的虚线
        val w0 = k.at(.4f, .6f) * (1 - inv(t, lock, lock + .4f))
        if (w0 > 0) {
            val ex = ear.v[0]; val ey = ear.v[1]; val ew = ear.v[2]; val hit = if (t > snap) exp(-(t - snap) * 6) else 0f
            k.wave(ex, ey, ew, 30f, w0, 1.8f, w0) { u -> val z = (u - .5f) / .16f; (noise(u * 34 + t * 8, 2f) - .5f) * (.16f + 3.4f * hit * exp(-z * z)) }
            k.text(wait.v, ex + ew / 2, ey + 34, 24f, Al.C, .92f * w0 * (1 - after), p = k.at(.6f, .6f, Ease.LIN))
            val run = flr(t * 9); k.ticks(sx, sy, 50f, 7f, 0f, 360f, 12f, 1.6f) { _, i, _ -> w0 * (1 - after) * (if ((i + run) % 30 < 6) 1f else .3f) }
            k.arc(sx, sy, 43f, t * 60, t * 60 + 80, w0 * (1 - after) * A.MID, 1.2f)
        }
        // ② 打响：冲击环
        k.burst(sx, sy, inv(t, snap, snap + .75f), 210f)
        val gp = k.span(snap + .05f, lock + .75f, .2f)
        if (gp > 0) {
            k.callout(sx - 9, sy - 8, label.v[0], label.v[1], -118f, easeOut(inv(t, snap + .05f, snap + .4f)), gp)
            k.text(got.v, label.v[0] - 2, label.v[1] - 27, 48f, Al.R, gp, Font.LIGHT, p = inv(t, snap + .1f, snap + .4f))
        }
        // ③ 对焦：两只反着转的刻度环边转边收，锁定那一下停住
        val l = inv(t, snap + .2f, lock + .25f); val lk = easeOut(l); val keep = if (t < found) 1f else 1 - .55f * inv(t, found, found + .5f); val o = if (k.out > 0) 1 - easeIo(inv(k.out, .2f, .8f)) else 1f
        if (l > 0) {
            val re = easeBack(inv(t, cutAt, cutAt + .7f)); val px = lerp(hand.v[0], tx, re); val py = lerp(hand.v[1], ty, re)
            val r = lerp(230f, lerp(112f, 62f, re), lk); val al = clamp(l * 3) * o * keep; val rot = (1 - lk) * 190; val cx = lerp(240f, px, lk); val cy = lerp(190f, py, lk)
            k.ticks(cx, cy, r, 7f, rot, 360 + rot, 6f, 1.4f) { _, i, _ -> al * (if (i % 15 == 0) 1f else if (i % 5 == 0) .6f else .28f) }
            k.arc(cx, cy, r - 6, -rot, -rot + 64, al * .9f, 2.4f); k.arc(cx, cy, r - 6, 180 - rot, 244 - rot, al * .9f, 2.4f)
            val e = easeBack(inv(t, snap + .35f, lock + .1f)); val w = lerp(440f, lerp(hand.v[2], tw, re), e); val h = lerp(340f, lerp(hand.v[3], th, re), e)
            val blink = if (t > lock + .1f && t < shot && flr((t - lock) * 9) % 2 != 0) .45f else 1f
            k.focus(lerp(240f, px, e) - w / 2, lerp(190f, py, e) - h / 2, w, h, 1f, clamp(l * 2.5f) * o * blink, 2.6f)
        }
        // ④ 快门：六片叶子合上再打开，全画面的框缩成一张小照片
        val s = inv(t, shot, shot + .62f)
        if (s > 0 && s < 1) {
            k.iris(240f, 190f, 168f, if (s < .42f) 1 - easeIn(s / .42f) else easeOut((s - .42f) / .58f), 1 - .5f * inv(s, .7f, 1f), s * 24)
            if (s > .36f && s < .5f) k.path(k.pts(8f, 8f, 472f, 8f, 472f, 372f, 8f, 372f), 1f, 2.6f, 1f, true)
        }
        val f = easeIo(inv(t, shot + .5f, shot + 1.1f))
        if (f > 0) {
            val a = o * lerp(1f, .8f, f); val x0 = lerp(8f, 376f, f); val y0 = lerp(8f, 14f, f); val w = lerp(464f, 90f, f); val h = lerp(364f, 68f, f); val z = lerp(1f, .58f, f)
            k.path(k.pts(x0, y0, x0 + w, y0, x0 + w, y0 + h, x0, y0 + h), a, lerp(2.4f, 1.4f, f), 1f, true)
            k.lathe(model.v, lerp(tx, x0 + w * .4f, f), lerp(ty, y0 + h * .55f, f), 30 * z, 27 * z, 20f, 24f, 1f, .6f * a, 10)
            k.path(k.pts(x0 + 5, y0 + h - 8, x0 + w * .3f, y0 + h * .72f, x0 + w * .62f, y0 + h * .8f, x0 + w - 5, y0 + h * .66f), a * .3f * f)
        }
        // ⑤ 识别：线框贴着实物长出来，标注线拉到右边，名字最大
        val p5 = inv(t, found - .5f, found + .3f) * o
        if (p5 > 0) k.lathe(model.v, tx, ty, 29.5f, 26.5f, t * 26, 24f, easeIo(p5), .8f, 12, sin((t - found) * 1.7f) * 1.05f)
        k.callout(tx + tw / 2 + 4, ty - 20, 276f, 170f, 190f, inv(t, found, found + .55f) * o)
        k.text(name_.v, 278f, 131f, 64f, f = Font.LIGHT, ls = 4f, p = inv(t, found + .3f, found + .9f) * o); k.text(does.v, 279f, 197f, 29f, a = .95f, p = inv(t, found + .8f, found + 1.4f) * o)
        // ⑥ 开始干活：进度条走满
        val g = inv(t, found + 1.7f, found + 2.2f) * o
        if (g > 0) {
            val x = 279f; val y = 222f; val w = 184f; val h = 42f
            k.path(k.pts(x + 9, y, x + w, y, x + w, y + h - 9, x + w - 9, y + h).add(x, y + h).add(x, y + 9), g, 1.6f, g, true)
            k.rect(x + 4, y + h - 6, (w - 14) * inv(t, found + 2.4f, found + 4.6f), 2f, g); k.text(go.v, x + 14, y + h / 2 - 3, 24f, p = g)
            for (i in 0..2) { val u = x + w - 46 + i * 11; k.path(k.pts(u, y + 11, u + 7, y + 18, u, y + 25), g * (if (flr(t * 6) % 3 == i) 1f else .35f), 2.2f) }
        }
    }
}
