package dev.agentglasses.nova

import kotlin.math.abs
import kotlin.math.max

/** 第 1 页 · 开机问候。眼镜线框转正 → 镜头穿过镜片 → 镜圈化成陀螺环 → 早上好 → 一圈刻度向外扩成很多圈。对应网页版 pages/1_boot.js。 */
class BootPage : NovaPage("boot", 240f, 178f, ownIntro = true) {
    private val hello = str("hello", "早上好")
    private val name_ = str("name", "我是 Nova")
    private val line1 = str("line1", "从今天起")
    private val line2 = str("line2", "我属于")
    private val line3 = str("line3", "每一个人")
    private val time = str("time", "7:30")
    private val bat = num("bat", 82f)
    private val chain = strs("chain", "眼镜", "手机", "服务器", "电脑")
    private val swap = time("swap", 5.6f)
    private val big = flag("big", false)
    private val batText = IntText { it.toString() }

    override fun bones(b: Bones) { for (i in 0..13) b.line().arc(240f, 168f, if (i % 2 != 0) 150f else 132f, i * 25.7f, i * 25.7f + 21) }

    override fun draw(k: Kit, t: Float) {
        val sw = swap.v; val big = big.v; val two = inv(t, sw, sw + .9f); val q = easeIo(two); val cx = 240f; val cy = lerp(if (big) 190f else 168f, 190f, q)
        // ① 眼镜转正、穿过去
        val g = easeIo(inv(t, .25f, 1.2f)); val z = inv(t, 1.15f, 1.8f)
        if (z < 1 && !big) k.wire(GLASS, 240f, 178f, lerp(lerp(8f, 118f, easeExpo(inv(t, .15f, .9f))), 118f * 7, easeIn(z)), lerp(-64f, 0f, g), lerp(-16f, 0f, g), (1 - z) * inv(t, .15f, .4f), 1.9f, easeIo(inv(t, .2f, 1f)))
        // ② 表盘 + 三只陀螺环。环压在暗处，字的后面完全留空
        val p = k.at(1.25f, 1.1f, Ease.EXPO) * (if (big) 1f else inv(t, 1.25f, 1.3f)); val r = (if (big) 166f else lerp(150f, 158f, q)) * lerp(2.2f, 1f, p)
        k.dial(cx, cy, r, t, a = p, p = if (big) 1f else lerp(.25f, 1f, easeIo(inv(t, sw + .1f, sw + 2.4f))))
        val al = p * (1 - q)
        if (al > 0 && !big) {
            k.ring3(cx, cy, r * .93f, 64 + 5 * sin(t * .7f), t * 13, 24 + t * 3, al * .8f, 1.5f, k.at(1.5f, 1f)) { u, x, y -> hush(x - cx, y - cy) * comet(u - t * .16f) }
            k.ring3(cx, cy, r * .9f, 64 + 5 * cos(t * .6f), -t * 15 + 40, -31 - t * 2, al * .72f, 1.3f, k.at(1.65f, 1f)) { u, x, y -> hush(x - cx, y - cy) * comet(u + t * .13f + .4f) }
            k.ring3(cx, cy, r * .85f, 74f, t * 19 + 90, 88 + t * 4, al * .5f, 1.1f, k.at(1.8f, 1f)) { u, x, y -> hush(x - cx, y - cy) * comet(u - t * .2f + .7f) }
        }
        // ③ 链路自检：通一段亮一段
        val s = k.span(.7f, 4.9f)
        if (!big && s > 0) {
            val y = 354f; val dx = 108f
            for (i in chain.v.indices) {
                val on = inv(t, .9f + i * .42f, 1.2f + i * .42f); val x = 78 + i * dx
                if (i > 0) {
                    k.seg(x - dx + 34, y, x - 34, y, s * .16f)
                    k.seg(x - dx + 34, y, lerp(x - dx + 34, x - 34, inv(t, .55f + i * .42f, .95f + i * .42f)), y, s * A.HI, 1.6f)
                }
                k.text(chain.v[i], x, y, 17f, Al.C, s * lerp(.3f, .86f, on))
                if (on > 0 && on < 1) k.arc(x, y, 14 + 16 * on, 0f, 360f, s * (1 - on), 1.4f)
            }
            k.flush()
        }
        // ④ 主信息
        if (!big) {
            if (q < 1) {
                val pa = k.at(1.95f, .8f, Ease.LIN) * (1 - inv(t, sw - .25f, sw + .35f)); val pb = k.at(2.55f, .8f, Ease.LIN) * (1 - inv(t, sw - .4f, sw + .2f))
                k.text(hello.v, cx, 148f, 70f, Al.C, p = pa, ls = 4f, f = Font.LIGHT); k.text(name_.v, cx, 210f, 34f, Al.C, .92f, ls = 1f, p = pb)
            }
            val e = k.at(.9f, .6f) * (1 - q)
            k.text(time.v, 16f, 22f, 20f, a = A.HI, p = e); k.text(batText.of(rnd(bat.v)), 438f, 22f, 20f, Al.R, A.HI, p = e)
            k.arc(454f, 22f, 8.5f, 0f, 360f, e * A.DIM, 2.4f); k.arc(454f, 22f, 8.5f, 0f, 360 * bat.v / 100, e * A.HI, 2.4f, e)
        } else if (q < .5f) { k.text(hello.v, cx, 160f, 92f, Al.C, ls = 2f); k.text(name_.v, cx, 242f, 50f, Al.C, f = Font.MID) }
        // ⑤ 一圈变很多圈：同一只表盘一层层往外长
        if (two > 0) {
            if (!big) k.burst(cx, cy, inv(t, sw + .05f, sw + 1.2f), 270f, .8f)
            k.text(line1.v, cx, if (big) 108f else 112f, if (big) 38f else 30f, Al.C, .95f, if (big) Font.MID else Font.NUM, 3f, k.at(sw + .35f, .6f, Ease.LIN))
            val f = if (big) Font.NUM else Font.LIGHT; val size = if (big) 70f else 63f
            k.text(line2.v, cx, 174f, size, Al.C, f = f, ls = 3f, p = k.at(sw + .65f, .6f, Ease.LIN))
            k.text(line3.v, cx, if (big) 250f else 242f, size, Al.C, f = f, ls = 3f, p = k.at(sw + 1f, .8f, Ease.LIN))
        }
    }

    /** 离字近的地方压暗到 0。 */
    private fun hush(x: Float, y: Float) = clamp(max(abs(x) / 122, abs(y - 8) / 66) * 7 - 7)
    /** 沿环跑的一段亮尾巴。 */
    private fun comet(u: Float) = .4f + exp(-frac(u) * 5)

    private companion object {
        /** 眼镜线框：两只圆角方镜圈 + 鼻梁 + 两条镜腿。 */
        val GLASS: Array<FloatArray> = arrayOf(rim(-1), rim(1), floatArrayOf(-.13f, -.12f, 0f, -.06f, -.2f, -.03f, .06f, -.2f, -.03f, .13f, -.12f, 0f), leg(-1), leg(1))
        fun rim(s: Int) = FloatArray(41 * 3).also { o ->
            for (i in 0..40) {
                val a = i / 40f * TAU; val c = cos(a); val v = sin(a); val x = s * .62f + sign(c) * pow(abs(c), .62f) * .5f
                o[i * 3] = x; o[i * 3 + 1] = sign(v) * pow(abs(v), .62f) * .42f; o[i * 3 + 2] = x * x * .22f
            }
        }
        fun leg(s: Int) = floatArrayOf(s * 1.12f, -.2f, .28f, s * 1.2f, -.2f, .5f, s * 1.2f, -.17f, 1.5f, s * 1.18f, .12f, 1.95f)
    }
}
