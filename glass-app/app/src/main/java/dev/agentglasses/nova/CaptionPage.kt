package dev.agentglasses.nova

import kotlin.math.min
import org.json.JSONArray
import org.json.JSONObject

/** 第 4 页 · 实时字幕加翻译。声波绕着说话的人推出来 → 原文逐词亮起 → 一根根线把词送到译文的位置上。对应网页版 pages/4_caption.js。 */
class CaptionPage : NovaPage("caption", 240f, 40f) {
    /** 一句：t0 开始说，en 原文，at 每个词的开始时刻，len 说多久，zh 译文，zt 译文开始出现，link = [原文第几个词起, 到第几个, 译文第几个字起, 到第几个]。时间都是这一页打开后的秒数，at / len 从 t0 算。 */
    private class Say(val t0: Float, val words: Array<String>, val at: FloatArray, val len: Float, val zh: String, val zt: Float, val link: Array<IntArray>) {
        val x0 = FloatArray(words.size); val x1 = FloatArray(words.size)
        val chars = Array(zh.codePointCount(0, zh.length)) { zh.substring(zh.offsetByCodePoints(0, it), zh.offsetByCodePoints(0, it + 1)) }
        /** 每个字的出现时刻：连到哪几个字，哪几个字先亮。 */
        val start = FloatArray(chars.size) { i -> val j = link.indexOfFirst { i >= it[2] && i <= it[3] }; zt + .3f + (if (j < 0) 0f else j * .22f + (i - link[j][2]) * .07f) }
    }

    private val talk = custom("talk", TALK) { o -> val a = o as JSONArray; Array(a.length()) { parse(a.getJSONObject(it)) } }
    private val from = str("from", "EN")
    private val to = str("to", "中")
    private val mouth = vec("mouth", 241f, 0f)
    private val level = num("level", .3f)
    /** 最近 1.5 秒的音量 0..1，新的在前。 */
    private val hist = vec("hist")
    private val tip = Poly(32)
    private var lang = ""

    override fun onData() { lang = from.v + " → " + to.v }

    override fun bones(b: Bones) {
        for (i in 0..3) b.line().arc(240f, 2f, 40f + i * 26, 128f, 232f, 18)
        b.line(148f, 120f, 28f, 248f); b.line(332f, 120f, 452f, 248f); b.line(28f, 248f, 28f, 360f); b.line(452f, 248f, 452f, 360f)
        b.line().bez(150f, 280f, 150f, 300f, 330f, 296f, 330f, 316f); b.line().bez(330f, 280f, 330f, 300f, 170f, 296f, 170f, 316f)
    }

    override fun draw(k: Kit, t: Float) {
        val mx = mouth.v[0]; val my = mouth.v[1]; val h = hist.v
        // ① 声波：从说话的人嘴边一圈圈推出来，越往外是越早的声音
        val p0 = k.at(.4f, .9f); val m = 7
        for (i in 0 until m) {
            val u = (frac(t * 1.1f) + i) / m; val r = 34 + 112 * u; val v = if (h.isNotEmpty()) h[min(h.size - 1, rnd(u * (h.size - 1)))] else level.v
            val sp = 60 - u * 8; val o = k.pts(); val id = flr(t * 1.1f - i + m * 9) * 13
            for (j in 0..56) {
                val q = j / 56f * 2 - 1; val w = r + (noise(q * 15 + 40 + id, 2f) - .5f) * 30 * v * cos(q * Math.PI.toFloat() / 2); val d = (180 + q * sp) * RAD
                o.add(mx + w * sin(d), my - w * cos(d))
            }
            val a = p0 * min(1f, u * 5) * pow(1 - u, .8f) * (.16f + .95f * v)
            k.fade(o, lerp(2.6f, 1.1f, u)) { z, _ -> a * sin(Math.PI.toFloat() * clamp(z * .9f + .05f)) }
        }
        // ② 投影光锥：两条细线从说话的人落到字幕两端
        val cone = k.at(.7f, .8f, Ease.IO)
        for (j in 0..1) {
            val s = j * 2 - 1
            k.fade(k.pts(mx + s * 92, my + 118, mx + s * 212, 248f, mx + s * 212, 360f), 1.2f, cone) { z, _ -> cone * lerp(.06f, .6f, z) }
            k.path(k.pts(mx + s * 212, 360f, mx + s * 190, 360f), A.MID * cone, 1.2f)
        }
        k.text(lang, 418f, 228f, 18f, Al.R, A.HI, p = k.at(.8f, .5f, Ease.LIN))
        val all = talk.v
        for (n in all.indices) say(k, t, all[n], if (n + 1 < all.size) all[n + 1].t0 - .55f else 1e9f)
    }

    private fun say(k: Kit, t: Float, s: Say, end: Float) {
        val go = inv(t, end, end + .5f); val u = t - s.t0
        if (u < 0 || go >= 1) return
        val gone = 1 - easeIo(go); val kz = if (k.out > 0) 1 - easeIo(inv(k.out, 0f, .6f)) else 1f
        // ③ 原文逐词亮
        val ez = 22f; val sp = 8f; var tot = sp * (s.words.size - 1)
        for (w in s.words) tot += k.w(w, ez)
        var x = 240 - tot / 2
        for (i in s.words.indices) {
            val w = k.w(s.words[i], ez); val a = inv(u, s.at[i], s.at[i] + .16f); val now = u < (if (i + 1 < s.at.size) s.at[i + 1] else s.len)
            s.x0[i] = x; s.x1[i] = x + w
            if (a > 0) {
                k.text(s.words[i], x, 266 - go * 16, ez, a = gone * kz * lerp(.4f, if (now) 1f else .72f, a), p = clamp(a * 1.2f))
                if (now) k.rect(x, 281f, w * a, 2f, gone * kz)
            }
            x += w + sp
        }
        // ④ 连线
        val zs = 42f; val zw = k.w(s.zh, zs, Font.LIGHT, 2f); val zx = 240 - zw / 2; val cw = zw / s.chars.size
        for (i in s.link.indices) {
            val l = s.link[i]; val at = s.zt + i * .22f; val q = inv(t, at - .2f, at + .45f)
            if (q <= 0) continue
            val a0 = s.x0[l[0]]; val a1 = s.x1[l[1]]; val xa = (a0 + a1) / 2; val xb = zx + (l[2] + l[3] + 1) / 2f * cw; val al = gone * kz * (1 - inv(t, at + 1.5f, at + 2.5f) * .62f)
            k.path(k.pts().bez(xa, 283f, xa, 303f, xb, 291f, xb, 310f), al * .95f, 1.8f, easeIo(q)); k.path(k.pts(a0, 283f, a1, 283f), al * .8f, 1.6f, q)
            if (q > .8f) k.path(k.pts(zx + l[2] * cw + 2, 311f, zx + (l[3] + 1) * cw - 3, 311f), al, 1.8f, inv(q, .8f, 1f))
            if (q < 1) { k.pts().bez(xa, 283f, xa, 303f, xb, 291f, xb, 310f).cut(easeIo(q), tip); if (tip.n > 0) k.dot(tip.x(tip.n - 1), tip.y(tip.n - 1), 3f, gone) }
        }
        // ⑤ 译文
        for (i in s.chars.indices) k.text(s.chars[i], zx + i * cw, 336 - go * 14, zs, f = Font.LIGHT, p = inv(t, s.start[i], s.start[i] + .35f) * gone * kz)
    }

    private companion object {
        val TALK = arrayOf(
            Say(.9f, words("We can ship the first batch by Friday"), floatArrayOf(0f, .2f, .38f, .7f, .85f, 1.15f, 1.6f, 1.8f), 2.4f, "第一批货周五前能发", 2.7f, arrayOf(intArrayOf(2, 2, 7, 8), intArrayOf(4, 5, 0, 3), intArrayOf(6, 7, 4, 6))),
            Say(5.5f, words("But I need your answer today"), floatArrayOf(0f, .22f, .36f, .7f, .9f, 1.35f), 1.9f, "但今天就要你答复", 6.9f, arrayOf(intArrayOf(2, 2, 3, 4), intArrayOf(4, 4, 6, 7), intArrayOf(5, 5, 1, 2))),
        )
        fun words(s: String) = s.split(' ').toTypedArray()

        fun parse(o: JSONObject): Say {
            val w = words(o.getString("en")); val len = o.optDouble("len", w.size * .3).toFloat(); val zh = o.optString("zh"); val n = zh.codePointCount(0, zh.length)
            val at = floats(o.opt("at")); val t0 = o.getDouble("t0").toFloat()
            val link = o.optJSONArray("link") ?: JSONArray()
            return Say(t0, w, FloatArray(w.size) { if (it < at.size) at[it] else len * it / w.size }, len, zh, o.optDouble("zt", (t0 + len).toDouble()).toFloat(),
                (0 until link.length()).mapNotNull { i -> link.optJSONArray(i)?.let { l -> IntArray(4) { l.optInt(it, -1) } } }
                    .filter { it[0] in w.indices && it[1] in w.indices && it[2] in 0 until n && it[3] in 0 until n }.toTypedArray())
        }
    }
}
