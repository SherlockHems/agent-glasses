package dev.agentglasses.ear

import android.content.Context
import android.graphics.Canvas
import android.graphics.DashPathEffect
import android.graphics.Paint
import android.graphics.Path
import android.graphics.RectF
import android.graphics.Typeface
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.view.View
import dev.agentglasses.proto.Hud
import dev.agentglasses.proto.HudLayout
import dev.agentglasses.proto.HudLayout.G100
import dev.agentglasses.proto.HudLayout.G12
import dev.agentglasses.proto.HudLayout.G20
import dev.agentglasses.proto.HudLayout.G30
import dev.agentglasses.proto.HudLayout.G45
import dev.agentglasses.proto.HudLayout.G55
import dev.agentglasses.proto.HudLayout.G70
import dev.agentglasses.proto.HudLayout.G85
import dev.agentglasses.proto.OsLayout
import dev.agentglasses.proto.Roll
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * 0.5.0 自绘界面（Canvas）：roll 三层文字（note / lines / deep）+ hud 各元素 + 皮肤（plain / term；0.5.1 加 os）。
 * 版式、配色、动画和镜像页 hud_mirror/static/hud.js 对齐（注释里的节号同它的 §x.y）；
 * 数值都在 proto 的 HudLayout（plain / term）、OsLayout（os）里（可单测）。os 的画法和它独有的时间轴在 OsSkin。
 * 0.5.2：os 改版（角落常驻时间电量、字幕流式滚动最后 3 行、八态 orb + 卡住秒数、左下感知图标），见 OsSkin；
 * caption 最多收 6 行，plain / term 只画最后 2 行（≤ 2 行时表现不变）。
 *
 * 这个 View 全屏盖在老界面（LinearLayout + TextView）上面，背景透明：
 *  - 老写法 text / fast / slow 照旧由下面的 TextView 画（真机表现不变）；这时本 View 不画 roll / caption（legacy = true）
 *  - roll 写法由本 View 画；下面的 TextView 清空
 *  - term 皮肤的装饰（四角、顶栏、数据轨、仪表、雷达、扫描线、开机动画）只由本 View 画，各占固定区域，不压文字
 *
 * 省电：只在「脏」时重画，节拍 100 ms（≤ 10 帧/秒）；没有动画源就不排下一拍；
 * 20 秒没收到消息进静默态（扫描线 / 雷达扫线 / LIVE 圆点停住，term 只每秒刷一次时钟；os 的 orb / 雷达涟漪改画静止姿态后不再重画）；
 * os 没有常驻动画：按 OsSkin.nextDelay 只在有时间轴没走完时排拍，IDLE 且一切走完后零重画；
 * 屏灭 / 界面不可见（active = false）时一拍都不排。
 * 整屏重画是在一帧里完成的（没有先清空再画的中间态），所以只改 done / cur 时不会闪。
 */
class HudView(ctx: Context) : View(ctx) {

    // ------------------------------------------------------------------ 外部给的状态

    var skin: String = Hud.SKIN_PLAIN; private set
    private var hud: Hud.State = Hud.EMPTY
    private var roll: Roll.Frame? = null
    /** 0.5.1 os 皮肤的画法与独有时间轴。 */
    private val os = OsSkin(this)
    /** os 皮肤下画 tele 读数（本地调试开关 cfg os_tele，不进 hud 协议；默认不画）。 */
    var osTele = false
        set(v) { if (field != v) { field = v; invalidate() } }
    /** 老写法文字正在下面的 TextView 上显示：本 View 不画 roll / caption。 */
    var legacy = true
        set(v) {
            if (field == v) return
            field = v
            // os：orb 锚点跟着答案区有没有字移动（要排节拍）；plain / term 照 0.5.0 只重画
            if (isOs) { os.retarget(SystemClock.uptimeMillis()); touch() } else invalidate()
        }
    /** plain 皮肤版面起点 y（调试小字开着时往下挪）。 */
    var plainTop = HudLayout.P_TOP
        set(v) { if (field != v) { field = v; invalidate() } }
    /** roll 期间来的老 slow（term / os 皮肤画进 deep 行，没有 deep 时；plain 照旧由下面 TextView 画）。 */
    var termSlow: String = ""
        set(v) { if (field != v) { field = v; invalidate() } }
    /** 缺省颜色（Core 的 cfg 可改）：答案亮色 / 已说暗色 / 策略线色。 */
    var defColor = G100
    var defDim = HudLayout.DIM_DEFAULT
    var defNote = G45

    // ------------------------------------------------------------------ 动画状态

    private val main = Handler(Looper.getMainLooper())
    private var active = false
    private var tickPosted = false
    private var lastMsgAt = SystemClock.uptimeMillis()
    /** 静默态冻结的动画时刻（进静默那一刻的 t）。 */
    private var frozenT = -1L
    internal var bootAt = -1L; private set
    private var gaugeV = 0f
    private var gaugeMoving = false
    private var gaugeShown = false
    private val tagFlash = HashMap<String, Long>()
    private var captionTyped = 0
    private var captionKey = ""
    private var linesKey: List<String> = emptyList()
    internal var linesChangedAt = -1_000_000L; private set
    internal var transAt = -1L; private set
    internal var transOld = ""; private set
    private var transP = 0f
    private val railL = ArrayList<HudLayout.RailItem>()
    private val railR = ArrayList<HudLayout.RailItem>()
    private var railLAddAt = -1L
    private var railLAdd = 0
    private var railRAddAt = -1L
    private var railRAdd = 0
    private var railToggle = false
    /** os：下一拍强制重读电量（亮屏 / 刚切到 os）。 */
    private var osForceBat = true

    // 最近一次画的 roll 指标（回执用）
    var lastLinesPx = 0; private set
    var lastNotePx = 0; private set
    var lastNoteLines = 0; private set
    var lastLinesShown = 0; private set
    val rollContentW: Int get() = when (skin) {
        Hud.SKIN_TERM -> (HudLayout.X1 - HudLayout.X0).toInt()
        Hud.SKIN_OS -> (OsLayout.X1 - OsLayout.X0).toInt()
        else -> (HudLayout.P_X1 - HudLayout.P_X0).toInt()
    }
    var frames = 0L; private set

    // ------------------------------------------------------------------ 画笔

    private val pBold = Paint(Paint.ANTI_ALIAS_FLAG).apply { typeface = Typeface.DEFAULT_BOLD }
    private val pReg = Paint(Paint.ANTI_ALIAS_FLAG).apply { typeface = Typeface.DEFAULT }
    private val pMono = Paint(Paint.ANTI_ALIAS_FLAG).apply { typeface = Typeface.MONOSPACE }
    private val pMonoB = Paint(Paint.ANTI_ALIAS_FLAG).apply { typeface = Typeface.create(Typeface.MONOSPACE, Typeface.BOLD) }
    private val pStroke = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.STROKE }
    private val pFill = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.FILL }
    private val dash = DashPathEffect(floatArrayOf(4f, 4f), 0f)
    private val path = Path()
    private val oval = RectF()
    private val clockFmt = SimpleDateFormat("HH:mm:ss", Locale.US)

    init {
        setWillNotDraw(false)
        setBackgroundColor(0)   // 透明：下面老界面的黑底照样是「透明」
    }

    // ------------------------------------------------------------------ 外部接口

    /** 换皮肤（plain / term / os；不认识 = plain）。 */
    fun setSkin(s: String) {
        val v = Hud.skinOrPlain(s)
        if (v == skin) return
        skin = v
        bootAt = -1   // 换皮肤不补播开机（各皮肤开机画面不同）
        transAt = -1
        if (v == Hud.SKIN_OS) { os.reset(SystemClock.uptimeMillis()); osForceBat = true }
        touch()
    }

    /** hud 状态整份换（m = 这次合并结果，null = 整份重套，比如界面重建）。 */
    fun setHud(state: Hud.State, m: Hud.Merge?) {
        val now = SystemClock.uptimeMillis()
        val old = hud
        hud = state
        setSkin(state.skin)
        os.onHud(old, state, m, now)
        // 仪表：初次出现从 0 起
        val g = state.gauge
        if (g == null) { gaugeShown = false; gaugeMoving = false }
        else {
            if (!gaugeShown) { gaugeV = 0f; gaugeShown = true }
            gaugeMoving = gaugeV != g.pct.toFloat()
        }
        // 新标签闪亮 800 ms
        for (t in state.tags) if (t !in old.tags) tagFlash[t] = now + 800
        tagFlash.keys.retainAll(state.tags.toSet())
        // 字幕打字机：内容变了从头打
        val ck = state.caption.joinToString("\n")
        if (ck != captionKey) { captionKey = ck; captionTyped = 0 }
        // 数据轨：每收到一次 tele 进新条目
        if (m != null && m.teleRx) addRail(state.tele, now)
        if (m == null && state.tele.isEmpty()) { railL.clear(); railR.clear() }
        if (m != null && m.reset) { railL.clear(); railR.clear(); bootAt = -1 }
        if (m != null && m.boot && (skin == Hud.SKIN_TERM || skin == Hud.SKIN_OS)) {
            bootAt = now
            if (skin == Hud.SKIN_OS) os.onBoot(now)
        }
        touch()
    }

    /** roll 帧（null = 没有 roll）。 */
    fun setRoll(f: Roll.Frame?) {
        val now = SystemClock.uptimeMillis()
        val old = roll
        roll = f
        val lines = f?.lines ?: emptyList()
        if (lines != linesKey) {
            linesChangedAt = now
            // 滚动过渡：同一轮（新的是旧的追加）且 cur 正好 +1
            val ol = old?.lines ?: emptyList()
            val sameRound = ol.isNotEmpty() && lines.size >= ol.size && lines.subList(0, ol.size) == ol
            maybeTrans(old, f, sameRound, now)
            linesKey = lines
        } else maybeTrans(old, f, true, now)
        os.retarget(now)
        touch()
    }

    private fun maybeTrans(old: Roll.Frame?, f: Roll.Frame?, sameRound: Boolean, now: Long) {
        if (!(term || isOs) || old == null || f == null || !sameRound) return
        val oc = old.cur.coerceAtLeast(0)
        if (f.cur == oc + 1 && oc < old.lines.size) {
            transAt = now
            transOld = old.lines[oc]
            transP = if (isOs) OsLayout.geo(f.sizeSp, f.maxLines, false).p else HudLayout.termLines(f.sizeSp, f.maxLines).p
        } else if (f.cur != old.cur) transAt = -1
    }

    /** 收到 roll 时先按版式公式算好回执要的数（字号、note 行数、显示行数），不等 onDraw。 */
    fun prime(f: Roll.Frame) {
        val shown = Roll.window(f).lines.size
        lastLinesShown = if (legacy) 0 else shown
        lastNoteLines = f.note.size
        if (term) {
            lastLinesPx = HudLayout.termLines(f.sizeSp, f.maxLines).f.toInt()
            lastNotePx = if (f.note.isEmpty()) 0 else HudLayout.termNoteF(f.noteSizeSp).toInt()
        } else if (isOs) {
            lastLinesPx = OsLayout.geo(f.sizeSp, f.maxLines, false).f.toInt()
            lastNotePx = if (f.note.isEmpty()) 0 else OsLayout.noteF(f.noteSizeSp).toInt()
        } else {
            val L = HudLayout.plain(f.sizeSp, f.noteSizeSp, f.maxLines, plainTop)
            lastLinesPx = L.af.toInt()
            lastNotePx = if (f.note.isEmpty()) 0 else L.nf.toInt()
        }
    }

    /** 屏亮且界面可见 = true。false 时停掉所有动画节拍。 */
    fun setActive(on: Boolean) {
        if (active == on) return
        active = on
        if (on) osForceBat = true   // 亮屏 / 回前台：os 角落的电量重读一次
        if (on) touch() else { main.removeCallbacks(tick); tickPosted = false }
    }

    /** 收到消息：退出静默态、重画、排节拍。 */
    private fun touch() {
        lastMsgAt = SystemClock.uptimeMillis()
        frozenT = -1
        invalidate()
        schedule(0)
    }

    private fun schedule(delay: Long) {
        if (!active) return
        if (tickPosted) main.removeCallbacks(tick)
        tickPosted = true
        main.postDelayed(tick, delay)
    }

    override fun onDetachedFromWindow() {
        main.removeCallbacks(tick)
        tickPosted = false
        super.onDetachedFromWindow()
    }

    override fun onWindowVisibilityChanged(visibility: Int) {
        super.onWindowVisibilityChanged(visibility)
        if (visibility != VISIBLE) { main.removeCallbacks(tick); tickPosted = false } else if (active) schedule(0)
    }

    // ------------------------------------------------------------------ 节拍器

    private val term get() = skin == Hud.SKIN_TERM
    private val isOs get() = skin == Hud.SKIN_OS
    private fun silent(now: Long) = now - lastMsgAt > 20_000L
    internal fun booting(now: Long) = bootAt >= 0 && when {
        term -> now - bootAt < HudLayout.BOOT_MS
        isOs -> now - bootAt < OsLayout.BOOT_MS
        else -> false
    }
    private fun hasLines() = !legacy && (roll?.lines?.isNotEmpty() == true)
    private fun cursorOn(now: Long) = hasLines() && (roll?.done ?: -1) < 0 && now - linesChangedAt < 2000

    private val tick = object : Runnable {
        override fun run() {
            tickPosted = false
            if (!active || windowVisibility != VISIBLE) return
            val now = SystemClock.uptimeMillis()
            var fast = false
            // 逐帧推进的动画：仪表缓动、字幕打字机
            val g = hud.gauge
            if ((term || isOs) && g != null && gaugeMoving) {
                val (v, moving) = HudLayout.gaugeStep(gaugeV, g.pct.toFloat())
                gaugeV = v; gaugeMoving = moving; fast = true
            } else if (g != null && !term && !isOs) { gaugeV = g.pct.toFloat(); gaugeMoving = false }
            if (isOs) {
                // os：没有常驻动画，按各时间轴算下一拍（≥ 100 ms）；常驻的时间 / 电量每分钟一拍（跨分钟重读电量）
                os.onTick(now, System.currentTimeMillis(), osForceBat)
                osForceBat = false
                invalidate()
                os.nextDelay(now, silent(now))?.let { schedule(it) }
                return
            }
            val capTotal = Hud.captionTail(hud.caption, Hud.PLAIN_CAPTION).sumOf { it.codePointCount(0, it.length) }
            if (term && !hasLines() && !legacy && captionTyped < capTotal) { captionTyped = minOf(capTotal, captionTyped + 3); fast = true }
            else if (!term) captionTyped = capTotal
            if (booting(now)) fast = true
            if (tagFlash.values.any { it > now }) fast = true
            if (term && transAt >= 0 && now - transAt < 300) fast = true
            if (term && (railLAddAt >= 0 && now - railLAddAt < 500 || railRAddAt >= 0 && now - railRAddAt < 500)) fast = true
            if (cursorOn(now)) fast = true
            val sil = silent(now)
            if (term && !sil) {
                // 装饰动画（扫描线常在；雷达扫线、LIVE 圆点、高危数字闪）
                fast = true
            }
            if (sil && frozenT < 0) frozenT = now
            invalidate()
            when {
                fast -> schedule(100)
                term -> schedule(1000 - (System.currentTimeMillis() % 1000) + 5)   // 静默态：每秒刷时钟
                else -> {}   // plain 没有动画源：不排
            }
        }
    }

    private fun addRail(tele: List<Pair<String, String>>, now: Long) {
        val add = HudLayout.railEntries(tele, railToggle)
        railToggle = add.toggle
        if (add.left.isNotEmpty()) {
            railL.addAll(add.left); while (railL.size > HudLayout.RAIL_MAX) railL.removeAt(0)
            railLAddAt = now; railLAdd = add.left.size
        }
        if (add.right.isNotEmpty()) {
            railR.addAll(add.right); while (railR.size > HudLayout.RAIL_MAX) railR.removeAt(0)
            railRAddAt = now; railRAdd = add.right.size
        }
    }

    // ------------------------------------------------------------------ 画

    override fun onDraw(canvas: Canvas) {
        frames++
        val now = SystemClock.uptimeMillis()
        val t = if (frozenT >= 0) frozenT else now
        when {
            term -> drawTerm(canvas, now, t)
            isOs -> drawOs(canvas, now)
            else -> drawPlain(canvas, now)
        }
    }

    // ---------------------------------------------------------------- os（画法在 OsSkin）

    private fun drawOs(c: Canvas, now: Long) {
        val f = roll
        if (f != null) {
            lastLinesPx = OsLayout.geo(f.sizeSp, f.maxLines, false).f.toInt()
            lastLinesShown = if (legacy) 0 else Roll.window(f).lines.size
            lastNoteLines = f.note.size
            lastNotePx = if (f.note.isEmpty()) 0 else OsLayout.noteF(f.noteSizeSp).toInt()
        } else { lastLinesShown = 0; lastNoteLines = 0; lastNotePx = 0 }
        os.draw(c, now, silent(now))
    }

    // OsSkin 读的共用状态 / 画字工具
    internal val rollFrame: Roll.Frame? get() = roll
    internal val hudState: Hud.State get() = hud
    internal fun linesVisible() = hasLines()
    internal fun tagFlashUntil(): Collection<Long> = tagFlash.values
    internal fun tagFlashAt(t: String): Long? = tagFlash[t]
    internal fun gaugeAnimating() = hud.gauge != null && gaugeMoving
    internal fun gaugeValue() = gaugeV
    internal fun noteColor(f: Roll.Frame?) = parseColor(f?.noteColor, defNote)
    internal fun drawFit(c: Canvas, s: String, x: Float, base: Float, maxW: Float, p: Paint, align: Int = 0) = text(c, s, x, base, maxW, p, align)
    internal fun drawRow(c: Canvas, s: String, x: Float, base: Float, maxW: Float, f: Float, frame: Roll.Frame, dimEnd: Int) =
        drawAnswerRow(c, s, x, base, maxW, f, parseColor(frame.color, defColor), parseColor(frame.dimColor, defDim), dimEnd)

    /** 一行文字：超宽先横向压到 0.85，再截断加「…」。align：0 左对齐 x，1 右对齐 x，2 居中于 x。返回实际画的宽度。 */
    private fun text(c: Canvas, s: String, x: Float, base: Float, maxW: Float, p: Paint, align: Int = 0): Float {
        if (s.isEmpty()) return 0f
        p.textScaleX = 1f
        val (sx, str) = HudLayout.fitLine(s, maxW) { p.measureText(it) }
        if (str.isEmpty()) return 0f
        p.textScaleX = sx
        val w = p.measureText(str)
        val left = when (align) { 1 -> x - w; 2 -> x - w / 2f; else -> x }
        c.drawText(str, left, base, p)
        p.textScaleX = 1f
        return w
    }

    private fun bl(top: Float, h: Float, f: Float) = HudLayout.baseline(top, h, f)

    private fun parseColor(s: String?, def: Int): Int = if (s == null) def else runCatching { android.graphics.Color.parseColor(s) }.getOrDefault(def)

    /**
     * 答案线：窗口第 0 行前 dimEnd 个 UTF-16 字符用暗色。返回 (最后一行末端 x, 基线) 给光标用。
     */
    private fun drawAnswerRow(c: Canvas, s: String, x: Float, base: Float, maxW: Float, f: Float, color: Int, dim: Int, dimEnd: Int): Float {
        pBold.textSize = f
        pBold.textScaleX = 1f
        val (sx, str) = HudLayout.fitLine(s, maxW) { pBold.measureText(it) }
        pBold.textScaleX = sx
        val de = minOf(dimEnd, str.length).coerceAtLeast(0)
        var w = 0f
        if (de > 0) {
            pBold.color = dim
            c.drawText(str, 0, de, x, base, pBold)
            w = pBold.measureText(str, 0, de)
        }
        if (de < str.length) {
            pBold.color = color
            c.drawText(str, de, str.length, x + w, base, pBold)
            w += pBold.measureText(str, de, str.length)
        }
        pBold.textScaleX = 1f
        return x + w
    }

    private fun drawCursor(c: Canvas, now: Long, endX: Float, base: Float, f: Float, right: Float) {
        if (!cursorOn(now) || (now / 250) % 2 != 0L) return
        val cw = Math.round(f * 0.45f).toFloat()
        val ch = Math.round(f * 0.9f).toFloat()
        val l = endX + 2f
        if (l + cw > right) return
        pFill.color = G100
        c.drawRect(l, base + 2f - ch, l + cw, base + 2f, pFill)
    }

    // ---------------------------------------------------------------- plain

    private fun drawPlain(c: Canvas, now: Long) {
        val f = roll
        val maxLines = f?.maxLines ?: Roll.DEFAULT_MAX_LINES
        val L = HudLayout.plain(f?.sizeSp, f?.noteSizeSp, maxLines, plainTop)
        val maxW = HudLayout.P_X1 - HudLayout.P_X0
        val x = HudLayout.P_X0
        lastLinesPx = L.af.toInt()
        if (legacy) return
        // note（不画标记）
        val note = f?.note ?: emptyList()
        lastNotePx = if (note.isEmpty()) 0 else L.nf.toInt()
        lastNoteLines = note.size
        if (note.isNotEmpty()) {
            pReg.textSize = L.nf
            pReg.color = parseColor(f?.noteColor, defNote)
            note.forEachIndexed { j, s -> text(c, s, x, bl(L.noteRowTop(j), L.np, L.nf), maxW, pReg) }
        }
        // 答案线
        val v = if (f != null) Roll.window(f) else null
        lastLinesShown = v?.lines?.size ?: 0
        if (v != null && v.lines.isNotEmpty()) {
            val color = parseColor(f!!.color, defColor)
            val dim = parseColor(f.dimColor, defDim)
            var endX = 0f; var lastBase = 0f
            v.lines.forEachIndexed { i, s ->
                val base = bl(L.rowTop(i), L.ap, L.af)
                val e = drawAnswerRow(c, s, x, base, maxW, L.af, color, dim, if (i == 0) v.dimEnd else 0)
                if (s.isNotEmpty()) { endX = e; lastBase = base }
            }
            if (lastBase > 0f) drawCursor(c, now, endX, lastBase, L.af, HudLayout.P_X1)
        } else if (hud.caption.isNotEmpty()) {
            // 字幕：答案线位置，字号 af，G85，不打字机
            pBold.textSize = L.af
            pBold.color = G85
            // 0.5.2：caption 最多收 6 行，plain 只画最后 2 行（≤ 2 行时和 0.5.1 一样）
            Hud.captionTail(hud.caption, Hud.PLAIN_CAPTION).forEachIndexed { i, s -> text(c, s, x, bl(L.rowTop(i), L.ap, L.af), maxW, pBold) }
        }
        // deep：字形「◆ 」+ 文字，G70；超出 376 不画
        val deep = f?.deep
        if (!deep.isNullOrEmpty() && L.deepFits) {
            pReg.textSize = L.deepF
            pReg.color = G70
            text(c, "◆ $deep", x, bl(L.deepTop, L.deepH, L.deepF), maxW, pReg)
        }
    }

    // ---------------------------------------------------------------- term

    private fun drawTerm(c: Canvas, now: Long, t: Long) {
        val boot = booting(now)
        val bt = if (boot) now - bootAt else HudLayout.BOOT_MS
        // 1.12 扫描线（最底层）
        pStroke.strokeWidth = 1f; pStroke.color = G12
        val sy = HudLayout.scanY(t)
        c.drawLine(HudLayout.X0, sy, HudLayout.X1, sy, pStroke)
        drawFrame(c, bt)
        drawTopBar(c, now, t)
        drawRails(c, now)
        if (!boot) {
            drawGauge(c, now, t)
            drawRadar(c, t)
        }
        val f = roll
        val hasGauge = hud.gauge != null
        if (!boot && !legacy) {
            drawTermNote(c, f, hasGauge)
            drawTags(c, now, hasGauge)
            val L = HudLayout.termLines(f?.sizeSp, f?.maxLines ?: Roll.DEFAULT_MAX_LINES)
            lastLinesPx = L.f.toInt()
            val v = if (f != null) Roll.window(f) else null
            lastLinesShown = v?.lines?.size ?: 0
            val deepTop = HudLayout.termDeepTop(L)
            if (v != null && v.lines.isNotEmpty()) drawTermLines(c, now, f!!, v, L, deepTop)
            else if (hud.caption.isNotEmpty()) drawCaption(c)
            val deep = f?.deep ?: termSlow.takeIf { it.isNotEmpty() && f != null }
            if (!deep.isNullOrEmpty()) drawDeep(c, deep, deepTop, marker = f?.deep != null)
            drawSee(c)
        } else if (!boot && legacy) {
            drawTags(c, now, hasGauge)
            drawSee(c)
        }
        if (boot) drawBootText(c, bt)
    }

    private fun drawFrame(c: Canvas, bt: Long) {
        val arm = HudLayout.bootArm(bt)
        pStroke.strokeWidth = 2f; pStroke.color = G30
        if (arm > 0f) {
            val a = arm
            c.drawLine(2f, 2f, 2f + a, 2f, pStroke); c.drawLine(2f, 2f, 2f, 2f + a, pStroke)
            c.drawLine(478f, 2f, 478f - a, 2f, pStroke); c.drawLine(478f, 2f, 478f, 2f + a, pStroke)
            c.drawLine(2f, 378f, 2f + a, 378f, pStroke); c.drawLine(2f, 378f, 2f, 378f - a, pStroke)
            c.drawLine(478f, 378f, 478f - a, 378f, pStroke); c.drawLine(478f, 378f, 478f, 378f - a, pStroke)
        }
        // 顶栏分隔线 + 每 32 px 一个向下 3 px 的刻度（开机时从左往右擦出）
        val rx = HudLayout.bootRuleX(bt)
        pStroke.strokeWidth = 1f; pStroke.color = G20
        val y = HudLayout.RULE_Y + 0.5f
        c.drawLine(HudLayout.TOP_L, y, rx, y, pStroke)
        var x = HudLayout.TOP_L
        while (x <= rx) { c.drawLine(x + 0.5f, y, x + 0.5f, y + 3f, pStroke); x += 32f }
        // 轨道竖线
        c.drawLine(HudLayout.RAIL_L_LINE_X + 0.5f, HudLayout.RAIL_T, HudLayout.RAIL_L_LINE_X + 0.5f, HudLayout.RAIL_B, pStroke)
        c.drawLine(HudLayout.RAIL_R_LINE_X + 0.5f, HudLayout.RAIL_T, HudLayout.RAIL_R_LINE_X + 0.5f, HudLayout.RAIL_B, pStroke)
    }

    private fun drawTopBar(c: Canvas, now: Long, t: Long) {
        val top = HudLayout.TOP_ROW_T
        val h = HudLayout.TOP_ROW_H
        var modeRight = 0f
        val mode = hud.mode
        if (!mode.isNullOrEmpty()) {
            pFill.color = G85
            c.drawRect(14f, 9f, 18f, 21f, pFill)
            pBold.textSize = 14f; pBold.color = G85
            val w = text(c, mode, 24f, bl(top, h, 14f), 150f, pBold)
            modeRight = 24f + w
        }
        // 品牌字（逐字画，字间距 2）
        if (modeRight <= 196f) {
            val brand = "·LATTICE·"
            pMono.textSize = 9f; pMono.color = G30
            val cw = brand.map { pMono.measureText(it.toString()) }
            val total = cw.sum() + 2f * (brand.length - 1)
            var x = 240f - total / 2f
            val b = bl(top, h, 9f)
            brand.forEachIndexed { i, ch -> c.drawText(ch.toString(), x, b, pMono); x += cw[i] + 2f }
        }
        // 时钟
        pMono.textSize = 12f; pMono.color = G55
        val clock = clockFmt.format(Date())
        val clockW = pMono.measureText(clock)
        c.drawText(clock, HudLayout.TOP_R - clockW, bl(top, h, 12f), pMono)
        // 状态 + 圆点
        val st = hud.status
        if (!st.isNullOrEmpty()) {
            pMonoB.textSize = 12f; pMonoB.color = G70
            val right = HudLayout.TOP_R - clockW - 10f
            val w = text(c, st, right, bl(top, h, 12f), 120f, pMonoB, align = 1)
            val dx = right - w - 8f
            val up = st.uppercase()
            when {
                up == "LIVE" -> if ((t / 500) % 2 == 0L) { pFill.color = G100; c.drawCircle(dx, 15f, 3f, pFill) }
                up == "THINK" -> { pStroke.strokeWidth = 1f; pStroke.color = G55; c.drawCircle(dx, 15f, 3f, pStroke) }
                else -> { pFill.color = G55; c.drawCircle(dx, 15f, 3f, pFill) }
            }
        }
    }

    private fun drawRails(c: Canvas, now: Long) {
        c.save()
        c.clipRect(0f, HudLayout.RAIL_T, HudLayout.W, HudLayout.RAIL_B)
        drawRail(c, railL, railLAddAt, railLAdd, now, left = true)
        drawRail(c, railR, railRAddAt, railRAdd, now, left = false)
        c.restore()
    }

    private fun drawRail(c: Canvas, items: List<HudLayout.RailItem>, addAt: Long, added: Int, now: Long, left: Boolean) {
        if (items.isEmpty()) return
        val el = if (addAt >= 0) now - addAt else 500L
        val off = if (el < 500) HudLayout.RAIL_ROW * added * (1f - (el / 100) / 5f) else 0f
        pMono.textSize = 9f
        pFill.color = G30
        val n = items.size
        for (i in 0 until n) {
            val age = n - 1 - i
            val top = HudLayout.RAIL_B - (age + 1) * HudLayout.RAIL_ROW + off
            if (top + HudLayout.RAIL_ROW <= HudLayout.RAIL_T) continue
            val it = items[i]
            val col = HudLayout.railColor(age)
            pMono.color = col
            // 轨道文字区宽 27（x 7..34 / 446..473）：5 个等宽 9 px 字刚好；再长先压 0.85 再截断
            if (left) text(c, it.text, HudLayout.RAIL_L_TEXT_X, top + 9f, 27f, pMono)
            else text(c, it.text, HudLayout.RAIL_R_TEXT_X, top + 9f, 27f, pMono, align = 1)
            if (it.barLen > 0f) {
                pFill.color = col
                if (left) c.drawRect(HudLayout.RAIL_L_TEXT_X, top + 11f, HudLayout.RAIL_L_TEXT_X + it.barLen, top + 13f, pFill)
                else c.drawRect(HudLayout.RAIL_R_TEXT_X - it.barLen, top + 11f, HudLayout.RAIL_R_TEXT_X, top + 13f, pFill)
            }
        }
    }

    private fun drawGauge(c: Canvas, now: Long, t: Long) {
        val g = hud.gauge ?: return
        val cx = HudLayout.GAUGE_CX; val cy = HudLayout.GAUGE_CY; val r = HudLayout.GAUGE_R
        oval.set(cx - r, cy - r, cx + r, cy + r)
        pStroke.strokeWidth = 3f; pStroke.strokeCap = Paint.Cap.BUTT
        pStroke.color = G20
        c.drawArc(oval, 150f, 240f, false, pStroke)
        val sweep = HudLayout.gaugeSweep(gaugeV)
        if (sweep > 0f) { pStroke.color = G70; c.drawArc(oval, 150f, sweep, false, pStroke) }
        pStroke.strokeWidth = 1f; pStroke.color = G30
        for (i in 0..10) {
            val deg = 150f + 24f * i
            val (x1, y1) = HudLayout.polar(cx, cy, r + 3f, deg)
            val (x2, y2) = HudLayout.polar(cx, cy, r + 6f, deg)
            c.drawLine(x1, y1, x2, y2, pStroke)
        }
        // 数字（不含 %）以 x=393 居中，基线 81；pct ≥ 70 时 2 Hz 在 G100 / G55 间交替
        val num = Math.round(gaugeV).toString()
        pMonoB.textSize = 20f
        pMonoB.color = if (g.pct >= 70 && (t / 250) % 2 == 1L) G55 else G100
        val nw = pMonoB.measureText(num)
        c.drawText(num, cx - nw / 2f, 81f, pMonoB)
        pMono.textSize = 9f; pMono.color = G55
        c.drawText("%", cx + nw / 2f, 81f, pMono)
        if (g.label.isNotEmpty()) {
            pReg.textSize = 11f; pReg.color = G55
            text(c, g.label, cx, 102f, 90f, pReg, align = 2)
        }
        if (g.demo) {
            pStroke.strokeWidth = 1f; pStroke.color = G30
            c.drawRect(414.5f, 34.5f, 439.5f, 42.5f, pStroke)
            pMono.textSize = 8f; pMono.color = G55
            val w = pMono.measureText("DEMO")
            c.drawText("DEMO", 427f - w / 2f, 41f, pMono)
        }
    }

    private fun drawRadar(c: Canvas, t: Long) {
        val dots = hud.radar
        if (dots.isEmpty()) return
        val ox = HudLayout.RADAR_OX; val oy = HudLayout.RADAR_OY
        pStroke.strokeWidth = 1f; pStroke.color = G20
        for (rr in listOf(16f, 32f, 48f)) {
            oval.set(ox - rr, oy - rr, ox + rr, oy + rr)
            c.drawArc(oval, 210f, 120f, false, pStroke)
        }
        HudLayout.polar(ox, oy, HudLayout.RADAR_R, 210f).let { (x, y) -> c.drawLine(ox, oy, x, y, pStroke) }
        HudLayout.polar(ox, oy, HudLayout.RADAR_R, 330f).let { (x, y) -> c.drawLine(ox, oy, x, y, pStroke) }
        // 原点小三角（尖朝上）
        pFill.color = G55
        path.reset(); path.moveTo(ox, oy - 5f); path.lineTo(ox + 3f, oy); path.lineTo(ox - 3f, oy); path.close()
        c.drawPath(path, pFill)
        // 扫线
        pStroke.color = G30
        HudLayout.polar(ox, oy, HudLayout.RADAR_R, HudLayout.radarSweepDeg(t)).let { (x, y) -> c.drawLine(ox, oy, x, y, pStroke) }
        val phase = (t % 500L) / 500f
        for (d in dots) {
            val (x, y) = HudLayout.radarDot(d.x, d.d)
            if (d.spk) {
                pFill.color = G100; c.drawCircle(x, y, 3f, pFill)
                pStroke.color = G45; pStroke.strokeWidth = 1f
                c.drawCircle(x, y, 4f + 3f * phase, pStroke)
            } else { pFill.color = G70; c.drawCircle(x, y, 3f, pFill) }
        }
    }

    private fun drawTermNote(c: Canvas, f: Roll.Frame?, hasGauge: Boolean) {
        val note = f?.note ?: emptyList()
        lastNoteLines = note.size
        if (note.isEmpty()) { lastNotePx = 0; return }
        val nf = HudLayout.termNoteF(f?.noteSizeSp)
        lastNotePx = nf.toInt()
        pFill.color = G30
        c.drawRect(40f, 36f, 42f, 74f, pFill)
        val right = if (hasGauge) HudLayout.X1N else HudLayout.X1
        pReg.textSize = nf
        pReg.color = parseColor(f?.noteColor, defNote)
        note.take(2).forEachIndexed { j, s ->
            val top = HudLayout.NOTE_ROW0 + j * HudLayout.NOTE_ROW_H
            drawMark(c, f?.noteTag, HudLayout.NOTE_MARK_X, top + HudLayout.NOTE_ROW_H / 2f)
            text(c, s, HudLayout.NOTE_TEXT_X, bl(top, HudLayout.NOTE_ROW_H, nf), right - HudLayout.NOTE_TEXT_X, pReg)
        }
    }

    /** 时段标记（矢量）：read 空心菱形 / next 实心右三角 / guess 空心圆 + 圆心点。 */
    private fun drawMark(c: Canvas, tag: String?, cx: Float, cy: Float) {
        pStroke.color = G55; pFill.color = G55; pStroke.strokeWidth = 1.5f
        path.reset()
        when (tag?.lowercase()) {
            "next" -> { path.moveTo(cx - 3.5f, cy - 4f); path.lineTo(cx + 3.5f, cy); path.lineTo(cx - 3.5f, cy + 4f); path.close(); c.drawPath(path, pFill) }
            "guess" -> { c.drawCircle(cx, cy, 4f, pStroke); c.drawCircle(cx, cy, 1.5f, pFill) }
            else -> { path.moveTo(cx, cy - 4f); path.lineTo(cx + 4f, cy); path.lineTo(cx, cy + 4f); path.lineTo(cx - 4f, cy); path.close(); c.drawPath(path, pStroke) }
        }
    }

    private fun drawTags(c: Canvas, now: Long, hasGauge: Boolean) {
        if (hud.tags.isEmpty()) return
        val right = if (hasGauge) HudLayout.X1N else HudLayout.X1
        pReg.textSize = 11f
        val chips = HudLayout.chips(hud.tags, right) { pReg.measureText(it) }
        val b = bl(81f, 16f, 11f)
        pStroke.strokeWidth = 1f
        for (ch in chips) {
            val hot = (tagFlash[ch.text] ?: 0L) > now
            pStroke.color = if (hot) G100 else G30
            c.drawRect(ch.l + 0.5f, 81.5f, ch.r - 0.5f, 96.5f, pStroke)
            pReg.color = if (hot) G100 else G55
            c.drawText(ch.text, ch.l + 6f, b, pReg)
        }
    }

    private fun drawTermLines(c: Canvas, now: Long, f: Roll.Frame, v: Roll.View, L: HudLayout.Lines, deepTop: Float) {
        val color = parseColor(f.color, defColor)
        val dim = parseColor(f.dimColor, defDim)
        val el = if (transAt >= 0) now - transAt else 300L
        val off = if (el < 300 && transP > 0f) transP * (3 - el / 100) / 3f else 0f
        c.save()
        c.clipRect(HudLayout.X0 - 2f, HudLayout.A0 - 2f, HudLayout.X1 + 2f, deepTop - 2f)
        if (off > 0f && transOld.isNotEmpty()) {
            val top = HudLayout.A0 - L.p + off
            drawAnswerRow(c, transOld, L.x, bl(top, L.p, L.f), L.right - L.x, L.f, color, dim, transOld.length)
        }
        var endX = 0f; var lastBase = 0f
        v.lines.forEachIndexed { i, s ->
            val base = bl(L.rowTop(i) + off, L.p, L.f)
            val e = drawAnswerRow(c, s, L.x, base, L.right - L.x, L.f, color, dim, if (i == 0) v.dimEnd else 0)
            if (s.isNotEmpty()) { endX = e; lastBase = base }
        }
        if (lastBase > 0f && off == 0f) drawCursor(c, now, endX, lastBase, L.f, L.right)
        c.restore()
    }

    private fun drawDeep(c: Canvas, deep: String, top: Float, marker: Boolean) {
        pStroke.strokeWidth = 1f; pStroke.color = G20; pStroke.pathEffect = dash
        c.drawLine(HudLayout.X0, top - 2f + 0.5f, HudLayout.X1, top - 2f + 0.5f, pStroke)
        pStroke.pathEffect = null
        val cy = top + HudLayout.DEEP_H / 2f
        if (marker) {
            pFill.color = G70
            path.reset(); path.moveTo(45f, cy - 4.5f); path.lineTo(49.5f, cy); path.lineTo(45f, cy + 4.5f); path.lineTo(40.5f, cy); path.close()
            c.drawPath(path, pFill)
        }
        pReg.textSize = HudLayout.DEEP_F; pReg.color = G70
        val x = if (marker) 56f else HudLayout.X0
        text(c, deep, x, bl(top, HudLayout.DEEP_H, HudLayout.DEEP_F), HudLayout.X1 - x, pReg)
    }

    private fun drawCaption(c: Canvas) {
        pBold.textSize = HudLayout.CAPTION_F; pBold.color = G85
        var left = captionTyped
        // 0.5.2：term 只画最后 2 行（≤ 2 行时和 0.5.1 一样）
        Hud.captionTail(hud.caption, Hud.PLAIN_CAPTION).forEachIndexed { i, s ->
            if (left <= 0) return
            val shown = HudLayout.prefixCp(s, left)
            left -= s.codePointCount(0, s.length)
            val top = HudLayout.CAPTION_T + i * HudLayout.CAPTION_H
            text(c, shown, HudLayout.X0, bl(top, HudLayout.CAPTION_H, HudLayout.CAPTION_F), HudLayout.X1 - HudLayout.X0, pBold)
        }
    }

    private fun drawSee(c: Canvas) {
        val see = hud.see ?: return
        val cx = 46f; val cy = 332f
        pStroke.strokeWidth = 1.2f; pStroke.color = G55
        oval.set(cx - 6f, cy - 3.5f, cx + 6f, cy + 3.5f)
        c.drawOval(oval, pStroke)
        pFill.color = G55; c.drawCircle(cx, cy, 2f, pFill)
        pReg.textSize = 12f; pReg.color = G45
        val b12 = bl(HudLayout.SEE_T, HudLayout.SEE_H, 12f)
        c.drawText("看见", 56f, b12, pReg)
        val lx = 56f + pReg.measureText("看见") + 6f
        pStroke.strokeWidth = 1f; pStroke.color = G30
        c.drawLine(lx + 0.5f, 326f, lx + 0.5f, 338f, pStroke)
        pReg.textSize = 13f; pReg.color = G70
        text(c, see, lx + 6f, bl(HudLayout.SEE_T, HudLayout.SEE_H, 13f), HudLayout.X1N - lx - 6f, pReg)
    }

    private fun drawBootText(c: Canvas, bt: Long) {
        val lines = HudLayout.bootLines(hud.tele.firstOrNull { it.first == "model" }?.second, hud.mode)
        val typed = HudLayout.bootTyped(lines, bt)
        pMono.textSize = 12f
        val col = when {
            bt < 1200 -> G70
            bt < 1350 -> G100
            else -> G55
        }
        pMono.color = col
        lines.forEachIndexed { k, s ->
            val n = typed[k]
            if (n > 0) c.drawText(s, 0, n, 40f, bl(120f + 16f * k, 16f, 12f), pMono)
        }
        if (bt >= 1200) {
            pMono.color = if (bt < 1350) G100 else G55
            c.drawText("> READY", 40f, bl(200f, 16f, 12f), pMono)
        }
    }
}
