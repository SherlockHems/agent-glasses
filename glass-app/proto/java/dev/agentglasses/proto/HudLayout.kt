package dev.agentglasses.proto

/**
 * 0.5.0 自绘界面的布局、文字与动画计算（纯 Kotlin，JVM 单测）。眼镜 HudView 只负责按这里算出的数画。
 * 节号（如 1.4、1.10）和镜像页 hud_mirror/static/hud.js 注释里的 §x.y 对应，改版式时两边对着改。
 *
 * 屏：480×380，density 1（px = sp），只有绿色，黑 = 透明。
 */
object HudLayout {

    /** 浮点矩形（左上 / 右下，px）。 */
    data class Box(val l: Float, val t: Float, val r: Float, val b: Float) {
        val w: Float get() = r - l
        val h: Float get() = b - t
        val isEmpty: Boolean get() = w <= 0f || h <= 0f
        fun intersects(o: Box) = !isEmpty && !o.isEmpty && l < o.r && o.l < r && t < o.b && o.t < b
        fun contains(o: Box) = o.l >= l && o.r <= r && o.t >= t && o.b <= b
    }

    // ------------------------------------------------------------------ 0.1 配色（ARGB）
    const val G100 = 0xFF00FF00.toInt()
    const val G85 = 0xFF00D800.toInt()
    const val G70 = 0xFF00B400.toInt()
    const val G55 = 0xFF008C00.toInt()
    const val G45 = 0xFF007000.toInt()
    const val G30 = 0xFF004C00.toInt()
    const val G20 = 0xFF003200.toInt()
    const val G12 = 0xFF001E00.toInt()
    /** 答案线已说部分缺省（= 0.4.0 rollDimColor）。 */
    const val DIM_DEFAULT = 0xFF008000.toInt()

    // ------------------------------------------------------------------ 0.2 文字
    /** 行框 (top, h)、字号 f → 基线（两边统一公式）。 */
    fun baseline(top: Float, h: Float, f: Float): Float = top + Math.round(h / 2f + f * 0.36f)

    /** 超宽先横向压缩到最多 0.85 倍。 */
    const val MIN_SCALE_X = 0.85f

    /**
     * 一行在 maxW 里怎么放：返回 (横向缩放, 要画的文字)。放得下 → (1, 原文)；压到 0.85 倍放得下 → (缩放, 原文)；
     * 再放不下 → (0.85, 截断加「…」)。measure = 原始宽度（缩放前）。
     */
    fun fitLine(s: String, maxW: Float, measure: (String) -> Float): Pair<Float, String> {
        if (s.isEmpty() || maxW <= 0f) return Pair(1f, if (maxW <= 0f) "" else s)
        val w = measure(s)
        if (w <= maxW) return Pair(1f, s)
        if (w * MIN_SCALE_X <= maxW) return Pair(maxW / w, s)
        return Pair(MIN_SCALE_X, ellipsize(s, maxW / MIN_SCALE_X, measure))
    }

    /** 按像素宽截断加「…」（按码点，emoji 不劈开）。 */
    fun ellipsize(s: String, maxW: Float, measure: (String) -> Float): String {
        if (s.isEmpty()) return s
        if (maxW <= 0f) return ""
        if (measure(s) <= maxW) return s
        val ell = "…"
        val ellW = measure(ell)
        if (ellW > maxW) return ""
        val n = s.codePointCount(0, s.length)
        var lo = 0
        var hi = n
        while (lo < hi) {
            val mid = (lo + hi + 1) / 2
            if (measure(s.substring(0, s.offsetByCodePoints(0, mid))) + ellW <= maxW) lo = mid else hi = mid - 1
        }
        return s.substring(0, s.offsetByCodePoints(0, lo)).trimEnd() + ell
    }

    /** 前 n 个码点（打字机、暗字用）。 */
    fun prefixCp(s: String, n: Int): String {
        if (n <= 0) return ""
        val c = s.codePointCount(0, s.length)
        return if (n >= c) s else s.substring(0, s.offsetByCodePoints(0, n))
    }

    // ------------------------------------------------------------------ 1. term 版面常量（480×380）
    const val W = 480f
    const val H = 380f
    const val X0 = 40f
    const val X1 = 440f
    /** 有仪表时 note 与标签行的右边界。 */
    const val X1N = 340f
    const val CORNER_ARM = 18f
    const val TOP_ROW_T = 6f
    const val TOP_ROW_H = 18f
    const val TOP_L = 14f
    const val TOP_R = 466f
    const val RULE_Y = 28f
    const val RAIL_T = 36f
    const val RAIL_B = 346f
    const val RAIL_L_TEXT_X = 7f
    const val RAIL_L_LINE_X = 34f
    const val RAIL_R_TEXT_X = 473f
    const val RAIL_R_LINE_X = 446f
    const val RAIL_ROW = 14f
    const val RAIL_MAX = 22
    const val NOTE_ROW0 = 34f
    const val NOTE_ROW_H = 21f
    const val NOTE_TEXT_X = 60f
    const val NOTE_MARK_X = 50f
    const val TAGS_T = 80f
    const val TAGS_H = 18f
    const val A0 = 106f
    const val ANSWER_SPAN = 154f
    const val DEEP_MAX_T = 266f
    const val DEEP_H = 22f
    const val DEEP_F = 16f
    const val CAPTION_T = 114f
    const val CAPTION_H = 28f
    const val CAPTION_F = 20f
    const val SEE_T = 322f
    const val SEE_H = 20f
    const val GAUGE_CX = 393f
    const val GAUGE_CY = 74f
    const val GAUGE_R = 26f
    const val RADAR_OX = 393f
    const val RADAR_OY = 344f
    const val RADAR_R = 48f
    const val SCAN_T = 36f
    const val SCAN_B = 346f
    const val SCAN_PERIOD_MS = 6000L

    /** 各区（单测查重叠；眼镜也用它做局部裁剪）。 */
    val GAUGE_BOX = Box(346f, 34f, 440f, 108f)
    val RADAR_BOX = Box(346f, 292f, 440f, 346f)
    val RAIL_L_BOX = Box(6f, RAIL_T, 32f, RAIL_B)
    val RAIL_R_BOX = Box(448f, RAIL_T, 474f, RAIL_B)
    val TOP_BOX = Box(TOP_L, TOP_ROW_T, TOP_R, TOP_ROW_T + TOP_ROW_H)
    fun noteBox(gauge: Boolean) = Box(X0, NOTE_ROW0, if (gauge) X1N else X1, NOTE_ROW0 + 2 * NOTE_ROW_H)
    fun tagsBox(gauge: Boolean) = Box(X0, TAGS_T, if (gauge) X1N else X1, TAGS_T + TAGS_H)
    val SEE_BOX = Box(X0, SEE_T, X1N, SEE_T + SEE_H)

    /** 1.4 答案线字号 f / 行距 p。 */
    class Lines(val f: Float, val p: Float, val top: Float, val x: Float, val right: Float, val maxLines: Int) {
        fun rowTop(i: Int) = top + i * p
        val bottom: Float get() = top + maxLines * p
    }

    fun termLines(sizeSp: Float?, maxLines: Int): Lines {
        val n = maxLines.coerceAtLeast(1)
        var f = Math.floor(minOf(sizeSp ?: 24f, Math.floor((X1 - X0) / 20.0).toFloat()).toDouble()).toFloat()
        val p = minOf(Math.round(f * 1.35f), Math.floor(ANSWER_SPAN.toDouble() / n).toInt()).toFloat()
        if (p < Math.round(f * 1.2f)) f = Math.floor(p / 1.2).toFloat()
        return Lines(f, p, A0, X0, X1, n)
    }

    /** 1.6 deep 行框顶。 */
    fun termDeepTop(l: Lines): Float = minOf(A0 + l.maxLines * l.p + 6f, DEEP_MAX_T)

    /** 1.3 note 字号：note_size_sp 缺省 15，钳到 12..16。 */
    fun termNoteF(noteSizeSp: Float?): Float = (noteSizeSp ?: 15f).coerceIn(12f, 16f)

    // ------------------------------------------------------------------ 2. plain 版面
    const val P_X0 = 16f
    const val P_X1 = 464f
    const val P_TOP = 10f
    const val P_BOTTOM = 376f

    class Plain(
        val af: Float, val ap: Float, val nf: Float, val np: Float,
        val noteTop: Float, val a0: Float, val deepF: Float, val deepTop: Float, val deepH: Float, val maxLines: Int,
    ) {
        fun noteRowTop(j: Int) = noteTop + j * np
        fun rowTop(i: Int) = a0 + i * ap
        /** deep 下沿超过 376 就不画。 */
        val deepFits: Boolean get() = deepTop + deepH <= P_BOTTOM
    }

    /** top = 版面起点（默认 10；调试小字开着时界面往下挪，不和调试字叠）。 */
    fun plain(sizeSp: Float?, noteSizeSp: Float?, maxLines: Int, top: Float = P_TOP): Plain {
        val n = maxLines.coerceAtLeast(1)
        val af = Math.floor(minOf(sizeSp ?: 24f, Math.floor((P_X1 - P_X0) / 20.0).toFloat()).toDouble()).toFloat()
        val ap = Math.round(af * 1.3f).toFloat()
        val nf = noteSizeSp ?: Math.floor(af * 0.75).toFloat()
        val np = Math.round(nf * 1.35f).toFloat()
        val a0 = top + 2 * np + 6f
        val deepF = Math.round(af * 0.8f).toFloat()
        val deepTop = a0 + n * ap + 4f
        val deepH = Math.round(af * 1.1f).toFloat()
        return Plain(af, ap, nf, np, top, a0, deepF, deepTop, deepH, n)
    }

    // ------------------------------------------------------------------ 1.5 仪表
    /** 缓动一步（每 100 ms）：v += (target − v) × 0.35，差 < 0.5 直接到位。返回 (新值, 是否还在动)。 */
    fun gaugeStep(v: Float, target: Float): Pair<Float, Boolean> {
        val d = target - v
        if (Math.abs(d) < 0.5f) return Pair(target, false)
        val nv = v + d * 0.35f
        return if (Math.abs(target - nv) < 0.5f) Pair(target, false) else Pair(nv, true)
    }

    /** 值弧扫角（度）：240 × pct / 100。 */
    fun gaugeSweep(v: Float): Float = 240f * v.coerceIn(0f, 100f) / 100f

    // ------------------------------------------------------------------ 1.7 标签
    class Chip(val text: String, val l: Float, val r: Float)

    /** 从 x=40 横排，框宽 = 字宽 + 12，间距 6；放不下的从后往前丢。 */
    fun chips(tags: List<String>, right: Float, measure: (String) -> Float): List<Chip> {
        var n = tags.size
        while (n > 0) {
            val out = ArrayList<Chip>()
            var x = X0
            var ok = true
            for (i in 0 until n) {
                val w = measure(tags[i]) + 12f
                if (x + w > right) { ok = false; break }
                out += Chip(tags[i], x, x + w)
                x += w + 6f
            }
            if (ok) return out
            n--
        }
        return emptyList()
    }

    // ------------------------------------------------------------------ 1.10 雷达 / 1.12 扫描线
    /** 屏幕角（度，0 = +x，顺时针为正）→ 点坐标。 */
    fun polar(cx: Float, cy: Float, r: Float, deg: Float): Pair<Float, Float> {
        val a = Math.toRadians(deg.toDouble())
        return Pair(cx + (r * Math.cos(a)).toFloat(), cy + (r * Math.sin(a)).toFloat())
    }

    fun radarDot(x: Float, d: Float): Pair<Float, Float> =
        polar(RADAR_OX, RADAR_OY, maxOf(6f, d.coerceIn(0f, 1f) * RADAR_R), 270f + x.coerceIn(-1f, 1f) * 60f)

    fun radarSweepDeg(tMs: Long): Float = 270f + 60f * Math.sin(2 * Math.PI * (tMs % 3000L) / 3000.0).toFloat()

    fun scanY(tMs: Long): Float = SCAN_T + (SCAN_B - SCAN_T) * ((tMs % SCAN_PERIOD_MS).toFloat() / SCAN_PERIOD_MS)

    // ------------------------------------------------------------------ 1.11 数据轨
    /** 一条轨道条目：文字 + 毫秒小条长度（0 = 不画小条）。 */
    class RailItem(val text: String, val barLen: Float)

    private fun numOf(v: String): Double? = v.trim().toDoubleOrNull()

    private fun msBar(v: String): Float = numOf(v)?.let { minOf(24.0, it / 1000.0 * 24.0).toFloat().coerceAtLeast(0f) } ?: 0f

    /**
     * 收到一次 tele → 左右轨各自新增的条目（1.11）。unknownToggle = 上次未知字段进了哪边（交替用），返回新的值。
     */
    class RailAdd(val left: List<RailItem>, val right: List<RailItem>, val toggle: Boolean)

    fun railEntries(tele: List<Pair<String, String>>, toggle0: Boolean): RailAdd {
        val left = ArrayList<RailItem>()
        val right = ArrayList<RailItem>()
        var toggle = toggle0
        for ((k, v) in tele) {
            when (k.lowercase()) {
                "asr_ms" -> left += RailItem("A$v", msBar(v))
                "llm_ms" -> left += RailItem("L$v", msBar(v))
                "tok" -> {
                    val n = numOf(v)
                    right += RailItem(if (n != null && n >= 10000) "T${(n / 1000).toLong()}k" else "T$v", 0f)
                }
                "model" -> right += RailItem(v.take(5).uppercase(), 0f)
                else -> {
                    if (numOf(v) == null) continue
                    val item = RailItem(k.take(1).uppercase() + v, if (k.lowercase().endsWith("_ms")) msBar(v) else 0f)
                    if (!toggle) left += item else right += item
                    toggle = !toggle
                }
            }
        }
        return RailAdd(left, right, toggle)
    }

    /** 按年龄取色（最新 = 0）。 */
    fun railColor(age: Int): Int = when {
        age <= 0 -> G70
        age == 1 -> G55
        age <= 3 -> G45
        age <= 9 -> G30
        else -> G20
    }

    // ------------------------------------------------------------------ 1.13 开机动画
    const val BOOT_MS = 1500L

    fun bootLines(model: String?, mode: String?): List<String> = listOf(
        "LATTICE//HUD 0.5 .......... OK",
        "LINK   glass-phone-brain .. OK",
        "EAR    stream ............. OK",
        "CORE   ${model?.takeIf { it.isNotBlank() } ?: "ready"} OK",
        "MODE   ${mode?.takeIf { it.isNotBlank() } ?: "STANDBY"}",
    )

    /** 开机第 t 毫秒：四角臂长与分隔线擦出的右端（0..300 ms 线性长出）。 */
    fun bootArm(t: Long): Float = CORNER_ARM * (t.coerceIn(0, 300) / 300f)
    fun bootRuleX(t: Long): Float = TOP_L + (TOP_R - TOP_L) * (t.coerceIn(0, 300) / 300f)

    /** 开机第 t 毫秒每行打出了几个字符（300 ms 起每行 180 ms 打完，一行接一行）。 */
    fun bootTyped(lines: List<String>, t: Long): List<Int> = lines.mapIndexed { k, s ->
        val start = 300L + 180L * k
        when {
            t <= start -> 0
            t >= start + 180L -> s.length
            else -> (s.length * (t - start) / 180L).toInt()
        }
    }
}
