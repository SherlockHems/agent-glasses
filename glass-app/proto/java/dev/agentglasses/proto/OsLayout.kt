package dev.agentglasses.proto

import dev.agentglasses.proto.HudLayout.Box

/**
 * 0.5.1 `os` 皮肤（漫游陪伴默认皮肤，极简「高端系统风」）的版式、亮度与动画时间轴（纯 Kotlin，JVM 单测）。
 * 节号（§7.x）和镜像页 hud_mirror/static/hud.js 的注释一一对应，改版式时两边对着改。眼镜 HudView 只按这里算出的数画。
 *
 * 0.5.2 的版式（v3，数值和 hud_mirror/static/hud.js「os 皮肤 v3」一节逐项对齐）：
 *  - 顶行：左上 = 模式 · 助手名 · 眼镜电量；中间 = 雷达地平线；右上 = 日期 + 时间（常驻、淡，分钟变化才重画）
 *  - 第二行：标签（左）/ 仪表（右，一行字 + 40 px 细条）
 *  - 中间：字幕流式滚动（最后 3 行，最新一行在「正在说的那一行」190..226，旧行上滚变暗）；roll 三层以 y=190 为中线
 *  - orb 在正在说的那一行最前面（x=40）；八种状态（加 DEEP 慢脑想、STALL 卡住）；THINK / DEEP / STALL 超 4 秒 orb 下显示秒数
 *  - 左下：感知图标（耳朵 x=20、眼睛 x=42，不亮不画，eye 8 秒没更新自动熄灭）+ see；右下留空（tele 调试读数除外）
 *  - 原来「平时隐藏、变化时浮现」的角标作废
 *
 * 亮度一律用「绿值」整数（0..255，颜色 = #00XX00）；渐入 / 渐隐 = 绿值 × 系数 a，安卓用 Paint 的 alpha 实现（黑底上等价）。
 */
object OsLayout {

    // ------------------------------------------------------------------ 7.0 亮度（绿值）与缓动
    const val G100 = 255
    const val G85 = 216
    const val G70 = 180
    const val G55 = 140
    const val G45 = 112
    const val G30 = 76
    const val G20 = 50
    const val G12 = 30

    /** 绿值 g、系数 a → ARGB（alpha = a，黑底上等价于绿值 × a）。 */
    fun argb(g: Int, a: Float = 1f): Int {
        val al = Math.round(a.coerceIn(0f, 1f) * 255f)
        return (al shl 24) or (g.coerceIn(0, 255) shl 8)
    }

    private fun clamp01(x: Float) = if (x.isNaN()) 0f else x.coerceIn(0f, 1f)

    /** 三次缓出（出现：快起慢停）。 */
    fun out(x: Float): Float { val k = 1f - clamp01(x); return 1f - k * k * k }

    /** 正弦缓入缓出（淡出、移动、交叉淡化）。 */
    fun io(x: Float): Float = (0.5 - 0.5 * Math.cos(Math.PI * clamp01(x))).toFloat()

    fun lerp(a: Float, b: Float, k: Float): Float = a + (b - a) * k

    /** 带字间距的一行总宽：Σ字宽 + ls×(字数−1)（7.0）。widths = 逐字宽。 */
    fun spacedWidth(widths: List<Float>, ls: Float): Float =
        if (widths.isEmpty()) 0f else widths.sum() + ls * (widths.size - 1)

    /** 按码点切成单字（逐字画用；emoji 不劈开）。 */
    fun chars(s: String): List<String> {
        val out = ArrayList<String>()
        var i = 0
        while (i < s.length) {
            val n = Character.charCount(s.codePointAt(i))
            out += s.substring(i, i + n)
            i += n
        }
        return out
    }

    /**
     * 带字间距的一行在 maxW 里怎么放（7.0 / 7.8）：返回 (横向缩放, 要画的单字列表)。
     * 放得下 → (1, 原文)；整行（字宽 + 字间距一起）压到 0.85 倍放得下 → (缩放, 原文)；再放不下 → (0.85, 截断加「…」)，「…」算一个字。
     * measure = 单字原始宽度。
     */
    fun fitSpaced(s: String, maxW: Float, ls: Float, measure: (String) -> Float): Pair<Float, List<String>> {
        val cs = chars(s)
        if (cs.isEmpty() || maxW <= 0f) return Pair(1f, emptyList())
        val ws = cs.map(measure)
        val w = spacedWidth(ws, ls)
        if (w <= maxW) return Pair(1f, cs)
        if (w * HudLayout.MIN_SCALE_X <= maxW) return Pair(maxW / w, cs)
        val lim = maxW / HudLayout.MIN_SCALE_X
        val ell = "…"
        val ellW = measure(ell)
        var n = cs.size - 1
        while (n > 0) {
            // 末尾空白不留在「…」前
            var k = n
            while (k > 0 && cs[k - 1].isBlank()) k--
            if (spacedWidth(ws.subList(0, k) + ellW, ls) <= lim) return Pair(HudLayout.MIN_SCALE_X, cs.subList(0, k) + ell)
            n--
        }
        return Pair(HudLayout.MIN_SCALE_X, if (ellW <= lim) listOf(ell) else emptyList())
    }

    // ------------------------------------------------------------------ §7.1 版面常量（480×380，v3）
    const val W = 480f
    const val H = 380f
    /** 文字列 x 60..464（宽 404）。 */
    const val X0 = 60f
    const val X1 = 464f
    /** 圆圈（orb）槽中心 x = 40（槽 30..50）。 */
    const val ORB_X = 40f
    const val ORB_SLOT_L = 30f
    const val ORB_SLOT_R = 50f
    /** 顶行 y 8..26：左上从 x=14 起（最右 272），右上右对齐到 x=466。 */
    const val TOP = 8f
    const val TOP_H = 18f
    const val L0 = 14f
    const val LMAX = 272f
    const val R1 = 466f
    const val MODE_MAX = 100f
    const val NAME_MAX = 52f
    const val TOP_F = 12f
    /** 顶行圆点分隔：圆心 y = TOP + 9。 */
    const val TOP_DOT_Y = TOP + 9f
    const val CLOCK_F = 13f
    const val CLOCK_MAX = 60f
    const val DATE_F = 11f
    const val DATE_MAX = 90f
    /** 电量：外框 (x+0.5, 13.5) 15×7、正极头 (x+16, 15) 2×4、芯 (x+2, 15) 最宽 12 高 4、百分比 x+22 字号 10 最宽 24。 */
    const val BAT_BOX_T = 13.5f
    const val BAT_BOX_W = 15f
    const val BAT_BOX_H = 7f
    const val BAT_IN_T = 15f
    const val BAT_IN_H = 4f
    const val BAT_IN_MAX = 12f
    const val BAT_TEXT_DX = 22f
    const val BAT_TEXT_F = 10f
    const val BAT_TEXT_MAX = 24f
    const val BAT_LOW = 20
    const val BAT_BLINK = 10
    /** 雷达（顶行中间偏右）：裁剪框 (278,8) 76×18，地平线 y=17，中心 x=316，半宽 30。 */
    const val RADAR_L = 278f
    const val RADAR_T = 8f
    const val RADAR_W = 76f
    const val RADAR_H = 18f
    const val RADAR_CX = 316f
    const val RADAR_Y0 = 17f
    const val RADAR_HALF = 30f
    /** 第二行 y 28..44：标签（左，字号 10，间隔 14）/ 仪表（右）。 */
    const val ROW2 = 28f
    const val ROW2_H = 16f
    const val TAG_F = 10f
    const val TAG_GAP = 14f
    /** 字幕：3 个行槽 (118 / 154 / 190, 高 36)，字号 21，字间距 1；裁剪 114..228。 */
    val CAP_TOPS = floatArrayOf(118f, 154f, 190f)
    const val CAP_H = 36f
    const val CAP_F = 21f
    const val CAP_LS = 1f
    const val CAP_CLIP0 = 114f
    const val CAP_CLIP1 = 228f
    /** 「正在说的那一行」= 第 3 槽 190..226，中心 208；其下提示行 228..244。 */
    const val SPEAK_TOP = 190f
    const val SPEAK_H = 36f
    const val HINT_TOP = 228f
    const val HINT_H = 16f
    const val HINT_F = 12f
    /** roll 几何：以 y=190 为中线，预算 168，答案线顶最小 106；note 行高 21（有字幕时 note 顶 70）；deep 行高 24（有字幕时顶 252），下沿 ≤ 334。 */
    const val MID = 190f
    const val BUDGET = 168f
    const val A0_MIN = 106f
    const val NOTE_H = 21f
    const val NOTE_CAP = 70f
    const val NOTE_MARK_X = 50f
    const val DEEP_H = 24f
    const val DEEP_F = 15f
    const val DEEP_CAP = 252f
    const val DEEP_BOT = 334f
    /** 底行 y 352..372：耳朵 (20,362)、眼睛 (42,362)、see 从 x=58 起（字号 11，最宽 240）。 */
    const val BOT_TOP = 352f
    const val BOT_H = 20f
    const val EAR_X = 20f
    const val EYE_X = 42f
    const val SENSE_Y = 362f
    const val SEE_X = 58f
    const val SEE_F = 11f
    const val SEE_MAX = 240f
    /** tele（调试开关）：右对齐 x=466，行框 (356, 16)，最宽 160。 */
    const val TELE_T = 356f
    const val TELE_H = 16f
    const val TELE_W = 160f
    /** orb 下秒数：行框顶 = orb 中心 + 11，高 11，字号 9 等宽，以 x=40 居中，最宽 24。 */
    const val SECS_DY = 11f
    const val SECS_H = 11f
    const val SECS_F = 9f
    const val SECS_W = 24f
    /** 老写法（text / fast）在 os 下由老界面 TextView 画，收进 (60,106)–(464,334)（§7.12）。 */
    const val LEGACY_TOP = 106f
    const val LEGACY_BOTTOM = 334f

    // ------------------------------------------------------------------ §7.6 roll 几何

    /** f 字号、p 行距、A0 答案线顶、noteTop 策略线顶、D0 deep 顶（capVis = 没有答案线、字幕在显示）。 */
    class Geo(val ml: Int, val f: Float, val p: Float, val a0: Float, val noteTop: Float, val d0: Float) {
        val bottom get() = a0 + ml * p
        fun rowTop(i: Int) = a0 + i * p
    }

    /**
     * f = min(size_sp 缺省 24, floor(404/20) = 20)；p = min(round(f×1.45), floor(168/max_lines))；p < round(f×1.2) 时 f = floor(p/1.2)；
     * A0 = max(106, 190 − round(max_lines·p/2))；noteTop = 字幕在显示 ? 70 : A0 − 48；D0 = 字幕在显示 ? 252 : A0 + max_lines·p + 8。
     */
    fun geo(sizeSp: Float?, maxLines: Int, capVis: Boolean): Geo {
        val ml = maxLines.coerceAtLeast(1)
        var f = minOf(sizeSp ?: 24f, Math.floor((X1 - X0) / 20.0).toFloat())
        val p = minOf(Math.round(f * 1.45f), Math.floor(BUDGET.toDouble() / ml).toInt()).toFloat()
        if (p < Math.round(f * 1.2f)) f = Math.floor(p / 1.2).toFloat()
        val a0 = maxOf(A0_MIN, MID - Math.round(ml * p / 2f))
        return Geo(ml, f, p, a0, if (capVis) NOTE_CAP else a0 - 48f, if (capVis) DEEP_CAP else a0 + ml * p + 8f)
    }

    /** 第 k 行 deep 的行框顶；下沿超过 334 的不画（null）。 */
    fun deepRowTop(d0: Float, k: Int): Float? = (d0 + k * DEEP_H).takeIf { it + DEEP_H <= DEEP_BOT }

    /** 滚动过渡偏移（cur +1）：round(p × (1 − out(k/3)))，k = 已过帧数 0..3（按 100 ms 一帧）。 */
    fun transOffset(p: Float, elapsedMs: Long): Float {
        if (elapsedMs < 0) return 0f
        val k = (elapsedMs / 100).coerceAtMost(3).toInt()
        return if (k >= 3) 0f else Math.round(p * (1f - out(k / 3f))).toFloat()
    }

    /** 光标：竖细条宽 2、高 round(f×0.9)，左边 = round(文字末端 + 3)，底 = 基线 + 2，G70，不闪。 */
    fun cursorH(f: Float) = Math.round(f * 0.9f).toFloat()

    /** note 字号：缺省 14，钳到 12..16。 */
    fun noteF(noteSizeSp: Float?): Float = (noteSizeSp ?: 14f).coerceIn(12f, 16f)

    /**
     * orb 锚点行（行框顶, 高）（§7.3）：有 roll（或老写法）且字幕没在显示 → 答案线 cur 行 (A0, p)（cur 行没字也锚这里）；
     * 否则 = 正在说的那一行 (190, 36)。中心 y = 顶 + round(高/2)。
     */
    fun anchor(roll: Boolean, legacy: Boolean, capVis: Boolean, g: Geo): Pair<Float, Float> =
        if ((roll || legacy) && !capVis) Pair(g.a0, g.p) else Pair(SPEAK_TOP, SPEAK_H)
    fun anchorCy(a: Pair<Float, Float>) = a.first + Math.round(a.second / 2f)

    // ------------------------------------------------------------------ §7.3 orb

    /** 锚点移动：400 ms io 从 from 到 to。 */
    fun orbY(from: Float, to: Float, elapsedMs: Long): Float =
        if (elapsedMs >= 400 || elapsedMs < 0) to else lerp(from, to, io(elapsedMs / 400f))

    /** 各状态动画重画间隔（ms），0 = 不重画（IDLE / PAUSE 静止）。 */
    fun orbIntervalMs(s: Hud.Status): Long = when (s) {
        Hud.Status.LISTEN -> 200L
        Hud.Status.THINK -> 100L
        Hud.Status.DEEP -> 100L
        Hud.Status.VOICE -> 100L
        Hud.Status.TEXT -> 300L
        Hud.Status.STALL -> 200L
        Hud.Status.IDLE, Hud.Status.PAUSE -> 0L
    }

    /** 一个绘制图元（orb / 雷达涟漪用）：圆（实心 / 空心）、弧（起点角、扫角，屏幕角度）、矩形、线段。g = 绿值，a = 系数。 */
    sealed class Prim {
        abstract val g: Int
        abstract val a: Float
        data class Circle(val cx: Float, val cy: Float, val r: Float, val fill: Boolean, val w: Float, override val g: Int, override val a: Float = 1f) : Prim()
        data class Arc(val cx: Float, val cy: Float, val r: Float, val start: Float, val sweep: Float, val w: Float, override val g: Int, override val a: Float = 1f) : Prim()
        data class Rect(val l: Float, val t: Float, val r: Float, val b: Float, override val g: Int, override val a: Float = 1f) : Prim()
        data class Line(val x1: Float, val y1: Float, val x2: Float, val y2: Float, val w: Float, override val g: Int, override val a: Float = 1f) : Prim()
    }

    /**
     * status → 形态（§7.3 八种）。t = 动画时刻（ms），still = 静止姿态（静默态），a = 整体系数（交叉淡化 / 开机后淡入）。
     * THINK（快脑）= 单弧快转 0.9 s 一圈、中间空；DEEP（慢脑）= 双弧慢转 2.8 s 一圈 + 中心点；STALL = 断开的圆（3 段 80°）+ 小感叹号，慢慢明暗。
     */
    fun orb(s: Hud.Status, cx: Float, cy: Float, t: Long, still: Boolean, a: Float = 1f): List<Prim> = when (s) {
        Hud.Status.IDLE -> listOf(Prim.Circle(cx, cy, 2f, true, 0f, G30, a))
        Hud.Status.LISTEN -> {
            val sv = if (still) 0f else Math.sin(2 * Math.PI * t / 2400.0).toFloat()
            val g = Math.round(lerp(G45.toFloat(), G70.toFloat(), (sv + 1f) / 2f))
            listOf(Prim.Circle(cx, cy, 5f + sv, false, 1.2f, g, a), Prim.Circle(cx, cy, 1.5f, true, 0f, G55, a))
        }
        Hud.Status.THINK -> {
            val start = if (still) -90f else -90f + 360f * (t % 900L) / 900f
            listOf(Prim.Circle(cx, cy, 6f, false, 1f, G20, a), Prim.Arc(cx, cy, 6f, start, 100f, 1.6f, G70, a))
        }
        Hud.Status.DEEP -> {
            val start = if (still) -90f else -90f + 360f * (t % 2800L) / 2800f
            listOf(Prim.Circle(cx, cy, 7f, false, 1f, G20, a),
                Prim.Arc(cx, cy, 7f, start, 60f, 1.6f, G70, a),
                Prim.Arc(cx, cy, 7f, start + 180f, 60f, 1.6f, G70, a),
                Prim.Circle(cx, cy, 1.6f, true, 0f, G55, a))
        }
        Hud.Status.VOICE -> {
            if (still) listOf(Prim.Circle(cx, cy, 3f, true, 0f, G85, a), Prim.Circle(cx, cy, 7f, false, 1f, G30, a))
            else {
                val ph = (t % 1000L) / 1000f
                listOf(Prim.Circle(cx, cy, 3f, true, 0f, G85, a),
                    Prim.Circle(cx, cy, 4f + 6f * out(ph), false, 1f, Math.round(G55 * (1f - ph)), a))
            }
        }
        Hud.Status.TEXT -> {
            val k = ((t / 300) % 3).toInt()
            (0..2).map { i ->
                val g = if (still) (if (i == 1) G70 else G45) else (if (i == k) G85 else G30)
                Prim.Circle(cx - 5f + 5f * i, cy, 1.4f, true, 0f, g, a)
            }
        }
        Hud.Status.PAUSE -> listOf(
            Prim.Rect(cx - 3.5f, cy - 4f, cx - 1.5f, cy + 4f, G45, a),
            Prim.Rect(cx + 1.5f, cy - 4f, cx + 3.5f, cy + 4f, G45, a),
        )
        Hud.Status.STALL -> {
            val g = if (still) G70 else Math.round(lerp(G45.toFloat(), G85.toFloat(), (0.5 + 0.5 * Math.sin(2 * Math.PI * t / 1200.0)).toFloat()))
            (0..2).map { i -> Prim.Arc(cx, cy, 6.5f, -70f + 120f * i, 80f, 1.4f, g, a) as Prim } +
                Prim.Line(cx, cy - 3f, cx, cy + 0.5f, 1.4f, g, a) +
                Prim.Circle(cx, cy + 2.7f, 0.9f, true, 0f, g, a)
        }
    }

    /** 状态切换 300 ms 交叉淡化：返回 (旧形态系数, 新形态系数)；≥300 ms → (0, 1)。 */
    fun orbBlend(elapsedMs: Long): Pair<Float, Float> {
        if (elapsedMs >= 300) return Pair(0f, 1f)
        if (elapsedMs < 0) return Pair(0f, 0f)   // 开机期间（切换时刻排在开机结束）：都不画
        val k = io(elapsedMs / 300f)
        return Pair(1f - k, k)
    }

    /** 图元几何外接框（按半径，不含线宽的半像素）。 */
    fun primBox(p: Prim): Box = when (p) {
        is Prim.Circle -> Box(p.cx - p.r, p.cy - p.r, p.cx + p.r, p.cy + p.r)
        is Prim.Arc -> Box(p.cx - p.r, p.cy - p.r, p.cx + p.r, p.cy + p.r)
        is Prim.Rect -> Box(p.l, p.t, p.r, p.b)
        is Prim.Line -> Box(minOf(p.x1, p.x2), minOf(p.y1, p.y2), maxOf(p.x1, p.x2), maxOf(p.y1, p.y2))
    }

    // ------------------------------------------------------------------ §7.3 想了几秒 / 卡住

    /**
     * 卡住计时：从「开始干活还没出声」起算（进入 THINK / DEEP / STALL 中任一个，且之前不在这三个里），
     * 三者之间互相切换不重置（快脑转慢脑、再卡住，看的是「这一问已经等了多久」）；离开这三个就清零。
     */
    class ThinkClock {
        var since = -1L; private set
        fun onStatus(s: Hud.Status, now: Long) {
            if (busy(s)) { if (since < 0) since = now } else since = -1L
        }
        /** 到 now 的毫秒数（不在干活 = -1）。 */
        fun elapsed(now: Long): Long = if (since < 0) -1L else now - since
        companion object {
            fun busy(s: Hud.Status) = s == Hud.Status.THINK || s == Hud.Status.DEEP || s == Hud.Status.STALL
        }
    }

    /** 契约 stall_hint_s 缺省 4 秒。 */
    const val STALL_HINT_S = 4

    /** orb 下的秒数文字：整秒数 ≥ hintS 才有（"5s"，> 99 写 "99+"）；否则 null。 */
    fun secsText(elapsedMs: Long, hintS: Int = STALL_HINT_S): String? {
        if (elapsedMs < 0) return null
        val sec = elapsedMs / 1000
        if (sec < hintS) return null
        return if (sec > 99) "99+" else "${sec}s"
    }

    /** 秒数下一次变化还要多久（ms）：对齐到下一个整秒（> 99 秒后不再变）。 */
    fun secsNextMs(elapsedMs: Long): Long? = when {
        elapsedMs < 0 -> null
        elapsedMs / 1000 > 99 -> null
        else -> 1000L - (elapsedMs % 1000L)
    }

    /** 秒数颜色：STALL G70，THINK / DEEP G45。 */
    fun secsGreen(s: Hud.Status) = if (s == Hud.Status.STALL) G70 else G45

    // ------------------------------------------------------------------ §7.5 流式字幕

    const val CAP_STEP_MS = 55L
    const val CAP_RISE_MS = 240L
    const val CAP_SETTLE_MS = 400L
    const val CAP_FADE_MS = 900L
    const val CAP_SCROLL_MS = 300L

    /** 单字亮度（绿值）：出现曲线 0..240 out 到 G100，240..640 io 落回 G85；u < 0 → 0（不画）。 */
    fun appear(u: Long): Float = when {
        u < 0 -> 0f
        u < CAP_RISE_MS -> G100 * out(u / CAP_RISE_MS.toFloat())
        u < CAP_RISE_MS + CAP_SETTLE_MS -> lerp(G100.toFloat(), G85.toFloat(), io((u - CAP_RISE_MS) / CAP_SETTLE_MS.toFloat()))
        else -> G85.toFloat()
    }

    /** 保持时长 hold = clamp(1800 + 110×N, 3500, 7000)。 */
    fun captionHold(n: Int): Long = (1800L + 110L * n).coerceIn(3500L, 7000L)

    /** 渐隐系数：t < F → 1；F..F+900 → 1 − io；之后 0。 */
    fun captionFade(t: Long, fadeStart: Long): Float = when {
        t < fadeStart -> 1f
        t < fadeStart + CAP_FADE_MS -> 1f - io((t - fadeStart) / CAP_FADE_MS.toFloat())
        else -> 0f
    }

    /** 行槽亮度（槽 −1 / 0 / 1 / 2）：0 / G30 / G55 / G85。 */
    fun slotGreen(slot: Int): Float = when {
        slot >= 2 -> G85.toFloat()
        slot == 1 -> G55.toFloat()
        slot == 0 -> G30.toFloat()
        else -> 0f
    }

    /** 上滚进度 e：最新一行第一个字开始出现起 300 ms out；第 0 行（没东西可滚）= 1。 */
    fun capScrollE(newestIndex: Int, newestStart: Long, now: Long): Float =
        if (newestIndex <= 0) 1f else out((now - newestStart) / CAP_SCROLL_MS.toFloat())

    /** 上滚偏移 = round(36 × (1 − e))。 */
    fun capScrollOff(e: Float): Float = Math.round(CAP_H * (1f - e)).toFloat()

    /** 槽 slot（< 2）在上滚进度 e 时的行亮度上限：从下一槽的亮度 lerp 到本槽；槽 2 = null（只按出现曲线）。 */
    fun capRowCap(slot: Int, e: Float): Float? = if (slot >= 2) null else lerp(slotGreen(slot + 1), slotGreen(slot), e)

    /**
     * 字幕流（§7.5）：大脑每出一句就推一次「当前这段话到目前为止的全部行」（最多 6 行）。
     * 新数组是旧数组（去掉开头 k 行后）的延长 → 已出现的字保留时刻，只给新字排时刻（每字 55 ms，接在上一个字后面，最早 = 现在）；
     * 否则 = 新的一段：从第 0 字重新出现。可见的是「已开始出现的最新一行」及其上面最多 2 行（最新一行在槽 2 = 正在说的那一行）。
     */
    class CaptionStream {
        var lines: List<String> = emptyList(); private set
        /** 每行每个码点的出现时刻。 */
        private var times: List<LongArray> = emptyList()
        /** 这段话开始的时刻（新段 = 字幕到达）。 */
        var para = -1_000_000_000L; private set
        /** 所有字里最晚的出现时刻。 */
        var last = -1_000_000_000L; private set

        val isEmpty get() = lines.isEmpty()

        /** 第 j 行第 i 个字（码点下标，超出按最后一个字）的出现时刻；空行 = 很早。 */
        fun charAt(j: Int, i: Int): Long {
            val t = times.getOrNull(j) ?: return -1_000_000_000L
            if (t.isEmpty()) return -1_000_000_000L
            return t[i.coerceIn(0, t.size - 1)]
        }

        /** 最新「已开始出现」的行号（没有 = −1）。 */
        fun newest(now: Long): Int {
            var n = -1
            for (j in lines.indices) if (times[j].isNotEmpty() && times[j][0] <= now) n = j
            return n
        }

        /** 出现完毕时刻 R = 最晚的字 + 640。 */
        val ready get() = last + CAP_RISE_MS + CAP_SETTLE_MS

        /** 可见行（最新已开始的一行及其上 2 行）总字数，至少 1。 */
        fun visibleChars(now: Long): Int {
            val n = newest(now)
            if (n < 0) return 1
            return maxOf(1, (maxOf(0, n - 2)..n).sumOf { j -> lines[j].let { t -> t.codePointCount(0, t.length) } })
        }

        /**
         * 渐隐起点 F = min(Voff + hold, R + 15000)：VOICE 中 Voff = ∞；
         * 这段开始之后离开过 VOICE → Voff = max(R, 离开时刻)；否则 Voff = R。
         */
        fun fadeStart(now: Long, voiceNow: Boolean, voiceOffAt: Long): Long {
            val r = ready
            val hold = captionHold(visibleChars(now))
            val cap = r + 15_000L
            if (voiceNow) return cap
            val voff = if (voiceOffAt > para) maxOf(r, voiceOffAt) else r
            return minOf(voff + hold, cap)
        }

        /** 字幕在显示：有行、已有一行开始出现、还没渐隐完。 */
        fun showing(now: Long, voiceNow: Boolean, voiceOffAt: Long): Boolean =
            lines.isNotEmpty() && newest(now) >= 0 && now < fadeStart(now, voiceNow, voiceOffAt) + CAP_FADE_MS

        /** 新推来的行（已去空行、≤ 6 行）。返回 true = 有变化。 */
        fun update(new: List<String>, now: Long): Boolean {
            if (new == lines) return false
            val old = lines
            val shift = if (old.isNotEmpty() && new.isNotEmpty()) match(old, new) else -1
            val nt = ArrayList<LongArray>()
            var lt = -1_000_000_000L
            if (shift >= 0) {
                for ((j, ln) in new.withIndex()) {
                    val ot = times.getOrNull(j + shift)
                    val n = ln.codePointCount(0, ln.length)
                    nt += LongArray(n) { i ->
                        if (ot != null && i < ot.size && j + shift < old.size) { lt = maxOf(lt, ot[i]); ot[i] }
                        else { val ti = maxOf(now, lt + CAP_STEP_MS); lt = ti; ti }
                    }
                }
            } else {
                para = now
                var ti = now
                for (ln in new) {
                    val n = ln.codePointCount(0, ln.length)
                    nt += LongArray(n) { val v = ti; lt = v; ti += CAP_STEP_MS; v }
                }
            }
            lines = new
            times = nt
            last = lt
            return true
        }

        /** new 是不是 old（去掉开头 k 行后）的延长：返回 k；不是 = −1。 */
        private fun match(old: List<String>, new: List<String>): Int {
            for (k in old.indices) {
                val o = old.subList(k, old.size)
                if (o.size > new.size) continue
                var ok = true
                for (j in o.indices) {
                    ok = if (j < o.size - 1) o[j] == new[j] else new[j].startsWith(o[j])
                    if (!ok) break
                }
                if (ok) return k
            }
            return -1
        }
    }

    // ------------------------------------------------------------------ §7.9 感知图标

    const val EYE_TTL_MS = 8000L
    const val SENSE_IN_MS = 150L
    const val SENSE_OUT_MS = 250L

    /** 眼睛亮不亮：eye = true 且最近一次「带 eye = true 的更新」在 8 秒内。 */
    fun eyeLit(eye: Boolean, eyeAt: Long, now: Long): Boolean = eye && now - eyeAt < EYE_TTL_MS

    /** 感知图标系数：亮起 150 ms io、熄灭 250 ms io；on = 现在亮不亮，changedAt = 最近一次切换时刻。 */
    fun senseAlpha(on: Boolean, changedAt: Long, now: Long): Float {
        val t = (now - changedAt).toFloat()
        return if (on) io(t / SENSE_IN_MS) else 1f - io(t / SENSE_OUT_MS)
    }

    /** 眼睛：杏仁形 M(−8,0) Q(0,−8, 8,0) Q(0,8, −8,0) Z + 瞳孔 r=2.2；耳朵：外廓三段三次曲线 + 内耳两段（坐标相对图标中心，同 hud.js 的 ICON）。 */
    const val EYE_PUPIL_R = 2.2f
    val EAR_PATH = arrayOf(
        floatArrayOf(-4.5f, -2.5f),
        floatArrayOf(-4.5f, -8f, 4.5f, -8.5f, 4.5f, -1.5f),
        floatArrayOf(4.5f, 2f, 1f, 2.5f, 1f, 5f),
        floatArrayOf(1f, 7.5f, -2.5f, 8.5f, -4f, 6f),
    )
    val EAR_IN_PATH = arrayOf(
        floatArrayOf(-1.5f, -2f),
        floatArrayOf(-1.5f, -4.5f, 2f, -4.5f, 2f, -2f),
        floatArrayOf(2f, -0.5f, 0.5f, 0f, 0.5f, 1.5f),
    )

    // ------------------------------------------------------------------ §7.1 顶行：模式 · 名字 · 电量 / 日期 + 时间

    /** 电量颜色：< 20% G85；≤ 10% 且不在静默态时 500 ms 在 G100 / G30 之间换（at = 动画时刻）；否则 G45。 */
    fun batGreen(pct: Int, t: Long, quiet: Boolean): Int = when {
        pct <= BAT_BLINK && !quiet -> if ((t / 500) % 2 == 0L) G100 else G30
        pct < BAT_LOW -> G85
        else -> G45
    }
    fun batText(pct: Int) = "${pct.coerceIn(0, 100)}%"
    /** 电池芯宽 = round(12 × pct / 100)。 */
    fun batFillW(pct: Int) = Math.round(BAT_IN_MAX * pct.coerceIn(0, 100) / 100f).toFloat()

    private val WEEK = arrayOf("周日", "周一", "周二", "周三", "周四", "周五", "周六")
    fun clockText(hour: Int, minute: Int) = String.format(java.util.Locale.US, "%02d:%02d", hour, minute)
    fun dateText(month1: Int, day: Int, dayOfWeek: Int) = "$month1/$day ${WEEK[(dayOfWeek - 1).coerceIn(0, 6)]}"
    /** 毫秒时间戳 → (时间 "HH:mm", 日期 "1/7 周三")，眼镜本地时钟。 */
    fun clockDate(millis: Long, tz: java.util.TimeZone = java.util.TimeZone.getDefault()): Pair<String, String> {
        val c = java.util.Calendar.getInstance(tz)
        c.timeInMillis = millis
        return Pair(clockText(c.get(java.util.Calendar.HOUR_OF_DAY), c.get(java.util.Calendar.MINUTE)),
            dateText(c.get(java.util.Calendar.MONTH) + 1, c.get(java.util.Calendar.DAY_OF_MONTH), c.get(java.util.Calendar.DAY_OF_WEEK)))
    }
    /** 到下一个整分钟还要多少毫秒（+5 ms 保证跨过去）。 */
    fun msToNextMinute(millis: Long) = 60_000L - Math.floorMod(millis, 60_000L) + 5L

    // ------------------------------------------------------------------ §7.8 第二行：标签 / 仪表

    class Tag(val text: String, val x: Float, val w: Float)
    /** 标签排布结果：文字位置 + 标签之间小点圆心 x（圆心 y = 36）。 */
    class Tags(val items: List<Tag>, val dots: List<Float>, val right: Float)

    /** x 从 14 起横排，间隔 14（正中小点 x−7）；L0 + Σ宽 + 14×(n−1) > right 时从后往前整个丢。 */
    fun tags(tags: List<String>, right: Float, measure: (String) -> Float): Tags {
        val ws = tags.take(3).map(measure)
        var n = ws.size
        while (n > 0 && L0 + ws.subList(0, n).sum() + TAG_GAP * (n - 1) > right) n--
        val items = ArrayList<Tag>(); val dots = ArrayList<Float>()
        var x = L0
        for (i in 0 until n) {
            if (i > 0) dots += x - 7f
            items += Tag(tags[i], x, ws[i])
            x += ws[i] + TAG_GAP
        }
        return Tags(items, dots, if (n > 0) x - TAG_GAP else L0)
    }

    /** 新标签亮度：800 ms 内从 G100 io 降回 G45。 */
    fun tagGreen(elapsedMs: Long): Int =
        if (elapsedMs >= 800 || elapsedMs < 0) G45 else Math.round(lerp(G100.toFloat(), G45.toFloat(), io(elapsedMs / 800f)))

    /** 仪表细条：x R1−40..R1，y 45..47；填充宽 round(40×v/100)（v > 0.5 才画）；pct ≥ 70 = 高亮（条 G85、数字 G85，否则 G55 / G70）。 */
    const val GAUGE_BAR_W = 40f
    const val GAUGE_LINE_Y = 45.5f
    const val GAUGE_BAR_T = 45f
    fun gaugeFillW(v: Float) = if (v > 0.5f) Math.round(GAUGE_BAR_W * v.coerceIn(0f, 100f) / 100f).toFloat() else 0f
    fun gaugeHot(pct: Int) = pct >= 70

    // ------------------------------------------------------------------ §7.8 雷达（顶行中间的地平线）

    class HDot(val x: Float, val r: Float, val g: Int)

    /** 点：x = 240 + x×34，y = 17；半径 = 1.2 + 1.6×(1 − d)；说话 G85，d < 0.5 G55，否则 G45。 */
    fun radarDot(x: Float, d: Float, spk: Boolean): HDot {
        val dd = d.coerceIn(0f, 1f)
        return HDot(RADAR_CX + x.coerceIn(-1f, 1f) * RADAR_HALF, 1.2f + 1.6f * (1f - dd), if (spk) G85 else if (dd < 0.5f) G55 else G45)
    }

    /** 说话点涟漪：r = 半径 + 1 + 4×out(ph)，亮度 G55×(1−ph)；静默态 = r + 3，G30。 */
    fun radarRipple(r: Float, t: Long, still: Boolean): Prim.Circle {
        if (still) return Prim.Circle(0f, RADAR_Y0, r + 3f, false, 1f, G30)
        val ph = (t % 1000L) / 1000f
        return Prim.Circle(0f, RADAR_Y0, r + 1f + 4f * out(ph), false, 1f, Math.round(G55 * (1f - ph)))
    }

    // ------------------------------------------------------------------ §7.9 see

    const val SEE_SETTLE_MS = 7200L

    /** see 亮度（绿值）：0..400 io 升到 G45；保持到 6400；6400..7200 降到 G20 并常驻。 */
    fun seeGreen(tau: Long): Float = when {
        tau < 0 -> 0f
        tau < 400 -> G45 * io(tau / 400f)
        tau < 6400 -> G45.toFloat()
        tau < SEE_SETTLE_MS -> lerp(G45.toFloat(), G20.toFloat(), io((tau - 6400) / 800f))
        else -> G20.toFloat()
    }

    // ------------------------------------------------------------------ §7.10 tele（默认不显示）

    /** `A<asr_ms> L<llm_ms> T<tok> <MODEL 前 5 字大写>`，缺的跳过，空格分隔，tok ≥ 10000 写 T15k。 */
    fun teleLine(tele: List<Pair<String, String>>): String {
        fun v(k: String) = tele.firstOrNull { it.first.lowercase() == k }?.second
        val out = ArrayList<String>()
        v("asr_ms")?.let { out += "A$it" }
        v("llm_ms")?.let { out += "L$it" }
        v("tok")?.let { s -> val n = s.trim().toDoubleOrNull(); out += if (n != null && n >= 10000) "T${(n / 1000).toLong()}k" else "T$s" }
        v("model")?.let { out += it.take(5).uppercase() }
        return out.joinToString(" ")
    }

    // ------------------------------------------------------------------ §7.11 开机（1.25 s）

    const val BOOT_MS = 1250L
    const val BOOT_CX = 240f
    const val BOOT_CY = 190f

    /** 开机第 t 毫秒：横线半宽（0 = 不画）、圆半径 / 系数 / 圆心（850 ms 起飞向 orb 锚点）、名字系数、顶行系数。 */
    class Boot(val lineHalf: Float, val circleR: Float, val circleA: Float, val cx: Float, val cy: Float, val nameA: Float, val topA: Float)

    fun boot(t: Long, anchorCy: Float): Boot {
        val half = when {
            t < 0 -> 0f
            t < 350 -> 60f * out(t / 350f)
            t < 650 -> 60f * (1f - io((t - 350) / 300f))
            else -> 0f
        }
        val r = if (t < 350) 0f else 6f * out((t - 350) / 300f)
        val k = if (t < 850) 0f else io((t - 850) / 400f)
        val circleA = if (t >= BOOT_MS || r <= 0.3f) 0f else 1f - k
        val nameA = if (t < 550 || t >= BOOT_MS) 0f else minOf(io((t - 550) / 300f), if (t < 850) 1f else 1f - io((t - 850) / 300f))
        val topA = if (t < 850) 0f else io((t - 850) / 400f)
        return Boot(half, r, circleA, lerp(BOOT_CX, ORB_X, k), lerp(BOOT_CY, anchorCy, k), nameA, topA)
    }

    // ------------------------------------------------------------------ 单测用：各元素占位框（同镜像页 box() 的登记）

    /**
     * 一组字段在场时各元素占位框（单测查两两不相交、不出屏）。文字类按「最宽可能」登记（镜像页按实际宽）。
     * answerLines = 0 = 没有可见答案线；roll = 有 roll 帧（决定 orb 锚点）；caption = 字幕在显示（仅无答案线时）；
     * gaugeLeft = 仪表左端（按最宽：数字 3 位 + % + 标签 70 + DEMO）；stall = 卡住原因要画在哪（0 不画 / 1 提示行 / 2 圆圈行）。
     */
    fun boxes(status: Boolean, bat: Boolean, clock: Boolean, radar: Boolean, tags: Boolean, gauge: Boolean,
              roll: Boolean, note: Boolean, answerLines: Int, sizeSp: Float?, caption: Boolean, deepRows: Int,
              secs: Boolean, stall: Int, eye: Boolean, ear: Boolean, see: Boolean, tele: Boolean): Map<String, Box> {
        val m = LinkedHashMap<String, Box>()
        val linesOn = answerLines > 0
        val capVis = caption && !linesOn
        val g = geo(sizeSp, maxOf(1, answerLines), capVis)
        if (status || bat) m["status"] = Box(L0, TOP, LMAX, TOP + TOP_H)
        // 右上实际宽：时间 5 字 13 号 ls1 ≤ 44、日期「12/30 周三」11 号 ≤ 60（§7.1 实测左端 ≈ 366）
        if (clock) m["clock"] = Box(R1 - 44f - 8f - 60f, TOP, R1, TOP + TOP_H)
        if (radar) m["radar"] = Box(RADAR_L, RADAR_T, RADAR_L + RADAR_W, RADAR_T + RADAR_H)
        val gl = R1 - 10f - 1f - 30f - 5f - 70f - 5f - 30f   // % 宽 ≤ 10、数字 ≤ 30、标签 ≤ 70、DEMO ≤ 30（= 315）
        if (gauge) m["gauge"] = Box(gl, ROW2, R1, ROW2 + 20f)
        if (tags) m["tags"] = Box(L0, ROW2, if (gauge) gl - 12f else R1, ROW2 + ROW2_H)
        if (roll && note) m["note"] = Box(46f, g.noteTop, X1, g.noteTop + 2 * NOTE_H)
        if (roll && note) m["note_rule"] = Box(X0, g.noteTop + 45f, X0 + 32f, g.noteTop + 46f)
        if (linesOn) m["answer"] = Box(X0, g.a0, X1, g.bottom)
        if (roll && deepRows > 0) {
            m["deep_rule"] = Box(X0, g.d0 - 4f, X0 + 32f, g.d0 - 3f)
            for (k in 0 until deepRows) deepRowTop(g.d0, k)?.let { m["deep$k"] = Box(X0, it, X1, it + DEEP_H) }
        }
        if (capVis) for (s in 0 until 3) m["cap$s"] = Box(X0, CAP_TOPS[s], X1, CAP_TOPS[s] + CAP_H)
        val a = anchor(roll, false, capVis, g)
        val cy = anchorCy(a)
        m["orb"] = Box(ORB_X - 10f, cy - 10f, ORB_X + 10f, cy + 10f)
        if (secs) m["secs"] = Box(ORB_X - SECS_W / 2f, cy + SECS_DY, ORB_X + SECS_W / 2f, cy + SECS_DY + SECS_H)
        when (stall) {
            1 -> if (capVis) m["stall"] = Box(X0, HINT_TOP, X1, HINT_TOP + HINT_H)   // 提示行只在字幕在显示时用
            2 -> if (!linesOn && !capVis) m["stall"] = Box(X0, a.first, X1, a.first + a.second)
        }
        if (ear) m["ear"] = Box(EAR_X - 8f, BOT_TOP + 2f, EAR_X + 8f, BOT_TOP + 18f)
        if (eye) m["eye"] = Box(EYE_X - 8f, BOT_TOP + 2f, EYE_X + 8f, BOT_TOP + 18f)
        if (see) m["see"] = Box(SEE_X, BOT_TOP, SEE_X + SEE_MAX, BOT_TOP + BOT_H)
        if (tele) m["tele"] = Box(R1 - TELE_W, TELE_T, R1, TELE_T + TELE_H)
        return m
    }
}
