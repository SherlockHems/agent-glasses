package dev.agentglasses.ear

import android.content.Intent
import android.content.IntentFilter
import android.graphics.Canvas
import android.graphics.Paint
import android.graphics.Path
import android.graphics.RectF
import android.graphics.Typeface
import android.os.BatteryManager
import dev.agentglasses.proto.Hud
import dev.agentglasses.proto.HudLayout
import dev.agentglasses.proto.OsLayout
import dev.agentglasses.proto.OsLayout.G100
import dev.agentglasses.proto.OsLayout.G20
import dev.agentglasses.proto.OsLayout.G30
import dev.agentglasses.proto.OsLayout.G45
import dev.agentglasses.proto.OsLayout.G55
import dev.agentglasses.proto.OsLayout.G70
import dev.agentglasses.proto.OsLayout.G85
import dev.agentglasses.proto.OsLayout.argb
import dev.agentglasses.proto.Roll

/**
 * `os` 皮肤（漫游陪伴默认，极简「高端系统风」）的画法与它自己的动画状态。数值、亮度、缓动、时间轴都在 proto 的 OsLayout 里（可单测），这里只管画。
 *
 * 0.5.2 的版式（v3），和镜像页 hud_mirror/static/hud.js 的 renderOs 逐项对齐（§ 号同它的注释）：
 *  - 顶行常驻：左上 模式 · 助手名 · 眼镜电量（本机读数：小电池 + 百分比，< 20% 更亮，≤ 10% 慢闪）；中间雷达地平线；右上 日期 + 时间
 *  - 第二行：标签（左）/ 仪表（右）
 *  - 中间：字幕流式滚动（最新一行在「正在说的那一行」逐字出现，旧行上滚变暗，最多 3 行，说完渐隐）；roll 三层以 y=190 为中线
 *  - orb 在正在说的那一行最前面，八种状态（DEEP 慢脑 / STALL 卡住）；THINK / DEEP / STALL 超 4 秒 orb 下显示秒数；STALL 原因跟在旁边
 *  - 左下：感知图标（耳朵 / 眼睛，不亮不画，eye 8 秒没更新自动熄灭）+ see；右下留空
 * 省电：没有扫描线 / 常驻动画；IDLE 且一切走完后只剩每分钟一帧（时钟）；静默态（20 s 没消息）orb 停在静止姿态，但卡住秒数照走。
 *
 * HudView 持有共用状态（hud / roll / 仪表缓动值 / 标签闪亮 / 开机时刻 / 滚动过渡），本类只多记 os 独有的时间轴。
 */
internal class OsSkin(private val v: HudView) {

    // ------------------------------------------------------------------ os 独有的动画状态（时刻都是 uptimeMillis）

    /** orb 当前形态 / 切换前形态（null = 从无到有）/ 切换时刻（300 ms 交叉淡化）。 */
    private var orbKind = Hud.Status.IDLE
    private var orbPrev: Hud.Status? = Hud.Status.IDLE
    private var orbSwitchAt = -1_000_000L
    /** orb 锚点 y：从 from 用 400 ms 移到 to。 */
    private var orbFrom = OsLayout.SPEAK_TOP + OsLayout.SPEAK_H / 2f
    private var orbTo = orbFrom
    private var orbMoveAt = -1_000_000L
    /** 字幕流（§7.5）；最近一次离开 VOICE 的时刻。 */
    private val cap = OsLayout.CaptionStream()
    private var voiceOffAt = -1_000_000_000L
    /** see 文字变化时刻。 */
    private var seeAt = -1_000_000L
    private var seeKey: String? = null
    /** THINK / DEEP / STALL 计时（眼镜端自己计）。 */
    private val think = OsLayout.ThinkClock()
    /** 感知：最近一次 eye = true 的更新时刻；两个图标当前亮没亮、切换时刻。 */
    private var eyeAt = -1_000_000L
    private var eyeShown = false
    private var eyeChAt = -1_000_000L
    private var earShown = false
    private var earChAt = -1_000_000L
    /** 眼镜电量（本机读数，null = 读不到）与读数所在的分钟。 */
    private var batPct: Int? = null
    private var batMinute = Long.MIN_VALUE

    // ------------------------------------------------------------------ 画笔

    private val pReg = Paint(Paint.ANTI_ALIAS_FLAG).apply { typeface = Typeface.DEFAULT }
    private val pMono = Paint(Paint.ANTI_ALIAS_FLAG).apply { typeface = Typeface.MONOSPACE }
    private val pStroke = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.STROKE; strokeCap = Paint.Cap.ROUND; strokeJoin = Paint.Join.ROUND }
    private val pFill = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.FILL }
    private val path = Path()
    private val oval = RectF()

    // ------------------------------------------------------------------ 状态输入（HudView 调）

    /** hud 换了（m = 合并结果，null = 整份重套：不做过渡，直接到位）。 */
    fun onHud(old: Hud.State, new: Hud.State, m: Hud.Merge?, now: Long) {
        val ok = old.statusKind
        val nk = new.statusKind
        if (m == null) {
            orbKind = nk; orbPrev = nk; orbSwitchAt = -1_000_000L
        } else if (nk != orbKind) {
            orbPrev = orbKind; orbKind = nk; orbSwitchAt = now
        }
        if (ok == Hud.Status.VOICE && nk != Hud.Status.VOICE) voiceOffAt = now
        think.onStatus(nk, now)
        // 字幕流：延续的只给新字排时刻；新的一段从第 0 字重新出现；相同的不重打
        cap.update(new.caption, now)
        // see：文字变化时重走时间轴（整份重套直接到常驻档）
        if (new.see != seeKey) { seeKey = new.see; seeAt = if (m == null) now - OsLayout.SEE_SETTLE_MS else now }
        // 感知：带了 eye = true 就重置 8 秒自动熄灭计时（整份重套不算更新，旧的 eye 不复活）
        if (m != null && m.eyeRx) eyeAt = now
        senseStep(now, initial = m == null)
        retarget(now)
    }

    /** 开机开始：orb 在开机结束那一刻从无到有 300 ms 淡入。 */
    fun onBoot(bootAt: Long) {
        orbPrev = null
        orbSwitchAt = bootAt + OsLayout.BOOT_MS
    }

    /** 两个感知图标亮没亮变了 → 记切换时刻（eye 是 8 秒到期熄的，切换时刻记在到期那一刻；initial = 不做淡入，直接到位）。 */
    private fun senseStep(now: Long, initial: Boolean = false) {
        val h = v.hudState
        val e = OsLayout.eyeLit(h.eye, eyeAt, now)
        if (e != eyeShown) {
            eyeShown = e
            val expire = eyeAt + OsLayout.EYE_TTL_MS
            eyeChAt = when {
                initial -> now - OsLayout.SENSE_OUT_MS
                !e && h.eye && now - expire in 0 until 200 -> expire
                else -> now
            }
        }
        if (h.ear != earShown) { earShown = h.ear; earChAt = if (initial) now - OsLayout.SENSE_OUT_MS else now }
    }

    private fun voiceNow() = v.hudState.statusKind == Hud.Status.VOICE

    /** 字幕在显示（§7.5）：有字幕、不是老写法、没有答案线、还没渐隐完。 */
    private fun capVis(now: Long) = !v.legacy && !v.linesVisible() && cap.showing(now, voiceNow(), voiceOffAt)

    private fun geo(now: Long): OsLayout.Geo {
        val f = v.rollFrame
        return OsLayout.geo(f?.sizeSp, f?.maxLines ?: Roll.DEFAULT_MAX_LINES, capVis(now))
    }

    /** orb 锚点行（行框顶, 高）。 */
    private fun anchor(now: Long, g: OsLayout.Geo) = OsLayout.anchor(v.rollFrame != null && !v.legacy, v.legacy, capVis(now), g)

    /** 锚点变了 → orb 平滑移过去（400 ms）。在 onHud / 节拍 / 画之前都调，幂等。 */
    fun retarget(now: Long) {
        val target = OsLayout.anchorCy(anchor(now, geo(now)))
        if (target == orbTo) return
        orbFrom = OsLayout.orbY(orbFrom, orbTo, now - orbMoveAt)
        orbTo = target
        orbMoveAt = now
    }

    /** 切到 os 时（或界面重建）把时间轴放到「已走完」：不补播旧动画。 */
    fun reset(now: Long) {
        orbSwitchAt = -1_000_000L
        retarget(now)
        orbFrom = orbTo; orbMoveAt = -1_000_000L
        batMinute = Long.MIN_VALUE
    }

    /** 节拍里调（不在 onDraw 里读系统）：跨分钟（或刚亮屏 / 刚切过来）时重读一次电量。 */
    fun onTick(now: Long, wallMs: Long, force: Boolean) {
        val minute = Math.floorDiv(wallMs, 60_000L)
        if (force || minute != batMinute) { batMinute = minute; batPct = readBattery() }
        senseStep(now)
        retarget(now)
    }

    /** 眼镜本机电量（同心跳 dev.bat_pct 的读法：ACTION_BATTERY_CHANGED 粘性广播，读不到再问 BatteryManager）。 */
    private fun readBattery(): Int? = runCatching {
        val ctx = v.context.applicationContext
        val i = ctx.registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED))
        val level = i?.getIntExtra(BatteryManager.EXTRA_LEVEL, -1) ?: -1
        val scale = i?.getIntExtra(BatteryManager.EXTRA_SCALE, -1) ?: -1
        if (level >= 0 && scale > 0) level * 100 / scale
        else (ctx.getSystemService(android.content.Context.BATTERY_SERVICE) as BatteryManager)
            .getIntProperty(BatteryManager.BATTERY_PROPERTY_CAPACITY).takeIf { it in 0..100 }
    }.getOrNull()

    // ------------------------------------------------------------------ 节拍：下一次要重画的延时（ms），null = 不用再画

    fun nextDelay(now: Long, silent: Boolean): Long? {
        var d = Long.MAX_VALUE
        fun want(ms: Long) { if (ms in 0 until d) d = ms }
        val h = v.hudState
        retarget(now)
        senseStep(now)
        if (v.booting(now)) want(100)
        // 常驻的日期 / 时间 / 电量：跨分钟一帧
        want(OsLayout.msToNextMinute(System.currentTimeMillis()))
        // 电量 ≤ 10% 慢闪（静默态停）
        batPct?.let { if (it <= OsLayout.BAT_BLINK && !silent) want(500 - now % 500) }
        // orb：动画（静默态停在静止姿态）、交叉淡化（含开机结束后的淡入）、锚点移动
        if (!silent) OsLayout.orbIntervalMs(orbKind).takeIf { it > 0 }?.let { want(it) }
        val sw = now - orbSwitchAt
        if (sw < 0) want(-sw) else if (sw < 300) want(100)
        if (now - orbMoveAt < 400) want(100)
        // 想了几秒：每秒一帧，静默态也走（卡住时恰恰没有消息）
        OsLayout.secsNextMs(think.elapsed(now))?.let { want(it) }
        // 感知图标：淡入淡出逐帧；eye 亮着时等到 8 秒自动熄灭那一刻
        if (now - eyeChAt < OsLayout.SENSE_OUT_MS || now - earChAt < OsLayout.SENSE_OUT_MS) want(100)
        if (eyeShown) want(eyeAt + OsLayout.EYE_TTL_MS - now)
        // see：升 / 降逐帧，保持期间等到 6400
        val st = now - seeAt
        if (!h.see.isNullOrEmpty()) {
            if (st in 0 until 400 || st in 6400 until OsLayout.SEE_SETTLE_MS) want(100)
            else if (st in 400 until 6400) want(6400 - st)
        }
        // 字幕：出现中 / 上滚中 / 渐隐中逐帧，中间等到渐隐起点
        if (!cap.isEmpty && !v.legacy && !v.linesVisible()) {
            val n = cap.newest(now)
            val fs = cap.fadeStart(now, voiceNow(), voiceOffAt)
            val start = if (n >= 0) cap.charAt(n, 0) else Long.MIN_VALUE / 2
            when {
                now < cap.ready || now - start < OsLayout.CAP_SCROLL_MS -> want(100)
                now < fs -> want(fs - now)
                now < fs + OsLayout.CAP_FADE_MS -> want(100)
            }
        }
        // 标签闪亮、仪表缓动、滚动过渡、雷达说话点、光标（2 秒后消失，不闪烁）
        if (v.tagFlashUntil().any { it > now }) want(100)
        if (v.gaugeAnimating()) want(100)
        if (v.transAt >= 0 && now - v.transAt < 300) want(100)
        if (!silent && h.radar.any { it.spk }) want(100)
        val cur = v.linesChangedAt + 2000 - now
        if (v.linesVisible() && (v.rollFrame?.done ?: -1) < 0 && cur > 0) want(cur)
        return if (d == Long.MAX_VALUE) null else d.coerceAtLeast(100)
    }

    // ------------------------------------------------------------------ 画（同 renderOs 的顺序）

    fun draw(c: Canvas, now: Long, silent: Boolean) {
        retarget(now)
        senseStep(now)
        val g = geo(now)
        val a = anchor(now, g)
        if (v.booting(now)) { drawBoot(c, now - v.bootAt, OsLayout.anchorCy(a), now, silent); return }
        val h = v.hudState
        val f = v.rollFrame
        val st = orbKind
        // §7.1 顶行 + §7.8 第二行
        drawTop(c, now, silent, 1f)
        if (h.radar.isNotEmpty()) drawRadar(c, now, silent)
        var tagR = OsLayout.R1
        if (h.gauge != null) tagR = drawGauge(c) - 12f
        drawTags(c, now, tagR)
        // §7.6 策略线 / 答案线 / deep（老写法由下面的 TextView 画）
        val win = if (f != null && !v.legacy) Roll.window(f) else null
        val linesOn = win != null && win.lines.isNotEmpty()
        val capOn = capVis(now)
        var curEnd: Float? = null
        if (f != null && !v.legacy) {
            drawNote(c, f, g)
            if (linesOn) curEnd = drawLines(c, now, f, win!!, g)
            val deep = f.deep ?: v.termSlow.takeIf { it.isNotEmpty() }
            if (!deep.isNullOrEmpty()) drawDeep(c, deep, g.d0, slow = f.deep == null)
        }
        // §7.5 流式字幕
        val speakText = if (capOn) drawCaption(c, now) else false
        // §7.9 左下：感知图标 + see
        drawSense(c, now)
        drawSee(c, now)
        // §7.10 tele（调试开关，默认关）
        if (v.osTele) drawTele(c)
        // §7.3 圆圈（最上层）+ 想了几秒 + 卡住原因
        val oy = OsLayout.orbY(orbFrom, orbTo, now - orbMoveAt)
        val (aOld, aNew) = OsLayout.orbBlend(now - orbSwitchAt)
        orbPrev?.let { p -> if (aOld > 0f) for (q in OsLayout.orb(p, OsLayout.ORB_X, oy, now, silent, aOld)) drawPrim(c, q) }
        if (aNew > 0f) for (q in OsLayout.orb(st, OsLayout.ORB_X, oy, now, silent, aNew)) drawPrim(c, q)
        OsLayout.secsText(think.elapsed(now), h.stallHintS ?: OsLayout.STALL_HINT_S)?.let { s ->
            pMono.textSize = OsLayout.SECS_F; pMono.color = argb(OsLayout.secsGreen(st))
            v.drawFit(c, s, OsLayout.ORB_X, bl(oy + OsLayout.SECS_DY, OsLayout.SECS_H, OsLayout.SECS_F), OsLayout.SECS_W, pMono, align = 2)
        }
        val why = h.stall?.trim()
        if (st == Hud.Status.STALL && !why.isNullOrEmpty() && !v.legacy) drawStall(c, why, linesOn, curEnd, speakText, a)
    }

    // ---------------------------------------------------------------- 小工具

    private fun bl(top: Float, h: Float, f: Float) = HudLayout.baseline(top, h, f)

    /**
     * 逐字画一行（带字间距 ls）：超宽先整行横压到 0.85，再截断加「…」。align 0 左 / 1 右对齐 x / 2 居中于 x。
     * color(i) = 第 i 个字的颜色（null = 整行用 p 当前颜色；返回 null 的字不画）。返回实际画的宽度。
     */
    private fun spaced(c: Canvas, s: String, x: Float, base: Float, maxW: Float, p: Paint, ls: Float, align: Int = 0,
                       color: ((Int) -> Int?)? = null): Float {
        if (s.isEmpty()) return 0f
        p.textScaleX = 1f
        val (sx, cs) = OsLayout.fitSpaced(s, maxW, ls) { p.measureText(it) }
        if (cs.isEmpty()) return 0f
        val ws = cs.map { p.measureText(it) }
        val total = OsLayout.spacedWidth(ws, ls) * sx
        var cx = when (align) { 1 -> x - total; 2 -> x - total / 2f; else -> x }
        p.textScaleX = sx
        for (i in cs.indices) {
            val col = color?.invoke(i)
            if (color == null || col != null) {
                if (col != null) p.color = col
                c.drawText(cs[i], cx, base, p)
            }
            cx += (ws[i] + ls) * sx
        }
        p.textScaleX = 1f
        return total
    }

    private fun hline(c: Canvas, x1: Float, x2: Float, y: Float, g: Int, a: Float = 1f) {
        pStroke.strokeWidth = 1f; pStroke.color = argb(g, a); pStroke.strokeCap = Paint.Cap.BUTT
        c.drawLine(x1, y, x2, y, pStroke)
        pStroke.strokeCap = Paint.Cap.ROUND
    }

    // ---------------------------------------------------------------- §7.1 顶行：模式 · 名字 · 电量 / 日期 + 时间

    private fun drawTop(c: Canvas, now: Long, quiet: Boolean, a: Float) {
        if (a <= 0.01f) return
        val h = v.hudState
        val top = OsLayout.TOP; val hh = OsLayout.TOP_H
        var x = OsLayout.L0
        var any = false
        val mode = h.mode
        if (!mode.isNullOrEmpty()) {
            pReg.textSize = OsLayout.TOP_F; pReg.color = argb(G45, a)
            x += spaced(c, mode, x, bl(top, hh, OsLayout.TOP_F), OsLayout.MODE_MAX, pReg, 1f); any = true
        }
        val name = h.name
        if (!name.isNullOrEmpty()) {
            if (any) { pFill.color = argb(G30, a); c.drawCircle(x + 6f, OsLayout.TOP_DOT_Y, 1f, pFill); x += 12f }
            pReg.textSize = OsLayout.TOP_F; pReg.color = argb(G55, a)
            x += spaced(c, name, x, bl(top, hh, OsLayout.TOP_F), OsLayout.NAME_MAX, pReg, 1f); any = true
        }
        // 电量：眼镜本机读数（hud.bat 是给桌面镜像页的，眼镜不用）
        batPct?.let { pct ->
            if (any) x += 10f
            x = Math.round(x).toFloat()
            val col = argb(OsLayout.batGreen(pct, now, quiet), a)
            pStroke.strokeWidth = 1f; pStroke.color = col; pStroke.strokeJoin = Paint.Join.MITER
            c.drawRect(x + 0.5f, OsLayout.BAT_BOX_T, x + 0.5f + OsLayout.BAT_BOX_W, OsLayout.BAT_BOX_T + OsLayout.BAT_BOX_H, pStroke)
            pStroke.strokeJoin = Paint.Join.ROUND
            pFill.color = col
            c.drawRect(x + 16f, OsLayout.BAT_IN_T, x + 18f, OsLayout.BAT_IN_T + OsLayout.BAT_IN_H, pFill)
            val fw = OsLayout.batFillW(pct)
            if (fw > 0f) c.drawRect(x + 2f, OsLayout.BAT_IN_T, x + 2f + fw, OsLayout.BAT_IN_T + OsLayout.BAT_IN_H, pFill)
            pReg.textSize = OsLayout.BAT_TEXT_F; pReg.color = col
            v.drawFit(c, OsLayout.batText(pct), x + OsLayout.BAT_TEXT_DX, bl(top, hh, OsLayout.BAT_TEXT_F), OsLayout.BAT_TEXT_MAX, pReg)
        }
        // 右上：日期 + 时间（时间右对齐 466，日期在它左边 8 px）
        val (clock, date) = OsLayout.clockDate(System.currentTimeMillis())
        pReg.textSize = OsLayout.CLOCK_F; pReg.color = argb(G55, a)
        val tw = spaced(c, clock, OsLayout.R1, bl(top, hh, OsLayout.CLOCK_F), OsLayout.CLOCK_MAX, pReg, 1f, align = 1)
        pReg.textSize = OsLayout.DATE_F; pReg.color = argb(G45, a)
        v.drawFit(c, date, OsLayout.R1 - tw - 8f, bl(top, hh, OsLayout.DATE_F), OsLayout.DATE_MAX, pReg, align = 1)
    }

    // ---------------------------------------------------------------- §7.8 雷达（顶行中间的地平线）

    private fun drawRadar(c: Canvas, now: Long, silent: Boolean) {
        val y0 = OsLayout.RADAR_Y0
        c.save()
        c.clipRect(OsLayout.RADAR_L, OsLayout.RADAR_T, OsLayout.RADAR_L + OsLayout.RADAR_W, OsLayout.RADAR_T + OsLayout.RADAR_H)
        hline(c, OsLayout.RADAR_CX - OsLayout.RADAR_HALF, OsLayout.RADAR_CX + OsLayout.RADAR_HALF, y0 + 0.5f, G20)
        pStroke.strokeWidth = 1f; pStroke.color = argb(G30); pStroke.strokeCap = Paint.Cap.BUTT
        c.drawLine(OsLayout.RADAR_CX + 0.5f, y0 - 3f, OsLayout.RADAR_CX + 0.5f, y0, pStroke)
        pStroke.strokeCap = Paint.Cap.ROUND
        for (d in v.hudState.radar.take(Hud.MAX_RADAR)) {
            val hd = OsLayout.radarDot(d.x, d.d, d.spk)
            pFill.color = argb(hd.g)
            c.drawCircle(hd.x, y0, hd.r, pFill)
            if (d.spk) {
                val rp = OsLayout.radarRipple(hd.r, now, silent)
                pStroke.strokeWidth = rp.w; pStroke.color = argb(rp.g, rp.a)
                c.drawCircle(hd.x, y0, rp.r, pStroke)
            }
        }
        c.restore()
    }

    // ---------------------------------------------------------------- §7.8 第二行：仪表（右）/ 标签（左）

    /** 仪表：一行字（DEMO · 标签 · 数字 %）+ 40 px 细条；返回左端 x。 */
    private fun drawGauge(c: Canvas): Float {
        val g = v.hudState.gauge ?: return OsLayout.R1
        val gv = v.gaugeValue()
        val hot = OsLayout.gaugeHot(g.pct)
        val r1 = OsLayout.R1
        hline(c, r1 - OsLayout.GAUGE_BAR_W, r1, OsLayout.GAUGE_LINE_Y, G20)
        val fw = OsLayout.gaugeFillW(gv)
        if (fw > 0f) { pFill.color = argb(if (hot) G85 else G55); c.drawRect(r1 - OsLayout.GAUGE_BAR_W, OsLayout.GAUGE_BAR_T, r1 - OsLayout.GAUGE_BAR_W + fw, OsLayout.GAUGE_BAR_T + 2f, pFill) }
        val top = OsLayout.ROW2; val hh = OsLayout.ROW2_H
        pReg.textSize = 9f; pReg.color = argb(G45)
        var x = r1 - v.drawFit(c, "%", r1, bl(top, hh, 9f), 10f, pReg, align = 1)
        pReg.textSize = 13f; pReg.color = argb(if (hot) G85 else G70)
        x = (x - 1f) - v.drawFit(c, Math.round(gv).toString(), x - 1f, bl(top, hh, 13f), 30f, pReg, align = 1)
        if (g.label.isNotEmpty()) {
            pReg.textSize = 10f; pReg.color = argb(G45)
            x = (x - 5f) - v.drawFit(c, g.label, x - 5f, bl(top, hh, 10f), 70f, pReg, align = 1)
        }
        if (g.demo) {
            pReg.textSize = 7f; pReg.color = argb(G30)
            x = (x - 5f) - v.drawFit(c, "DEMO", x - 5f, bl(top, hh, 7f), 30f, pReg, align = 1)
        }
        return Math.floor(x.toDouble()).toFloat()
    }

    private fun drawTags(c: Canvas, now: Long, right: Float) {
        val tags = v.hudState.tags
        if (tags.isEmpty()) return
        pReg.textSize = OsLayout.TAG_F; pReg.textScaleX = 1f
        val lay = OsLayout.tags(tags, right) { pReg.measureText(it) }
        pFill.color = argb(G30)
        for (dx in lay.dots) c.drawCircle(dx, OsLayout.ROW2 + 8f, 1f, pFill)
        val b = bl(OsLayout.ROW2, OsLayout.ROW2_H, OsLayout.TAG_F)
        for (t in lay.items) {
            val until = v.tagFlashAt(t.text)
            pReg.color = argb(if (until != null) OsLayout.tagGreen(now - (until - 800)) else G45)
            v.drawFit(c, t.text, t.x, b, t.w + 1f, pReg)
        }
    }

    // ---------------------------------------------------------------- §7.6 策略线 note

    private fun drawNote(c: Canvas, f: Roll.Frame, g: OsLayout.Geo) {
        val note = f.note.take(2)
        if (note.isEmpty()) return
        val nf = OsLayout.noteF(f.noteSizeSp)
        note.forEachIndexed { j, s ->
            val top = g.noteTop + j * OsLayout.NOTE_H
            if (j == 0) drawMark(c, f.noteTag, OsLayout.NOTE_MARK_X, top + OsLayout.NOTE_H / 2f)
            pReg.textSize = nf; pReg.color = v.noteColor(f)
            v.drawFit(c, s, OsLayout.X0, bl(top, OsLayout.NOTE_H, nf), OsLayout.X1 - OsLayout.X0, pReg)
        }
        hline(c, OsLayout.X0, OsLayout.X0 + 32f, g.noteTop + 45.5f, G20)
    }

    private fun drawMark(c: Canvas, tag: String?, cx: Float, cy: Float) {
        pStroke.color = argb(G30); pFill.color = argb(G30); pStroke.strokeWidth = 1f
        when (tag?.lowercase()) {
            "next" -> {
                path.reset(); path.moveTo(cx - 2.5f, cy - 3f); path.lineTo(cx + 2.5f, cy); path.lineTo(cx - 2.5f, cy + 3f); path.close()
                c.drawPath(path, pFill)
            }
            "guess" -> { c.drawCircle(cx, cy, 2.5f, pStroke); c.drawCircle(cx, cy, 1f, pFill) }
            else -> c.drawCircle(cx, cy, 2.5f, pStroke)
        }
    }

    // ---------------------------------------------------------------- §7.6 答案线（返回第 0 行末端 x，卡住原因接在后面）

    private fun drawLines(c: Canvas, now: Long, f: Roll.Frame, win: Roll.View, g: OsLayout.Geo): Float? {
        val el = if (v.transAt >= 0) now - v.transAt else 300L
        val off = OsLayout.transOffset(g.p, el)
        c.save()
        c.clipRect(0f, g.a0 - 2f, OsLayout.W, g.bottom)
        if (off > 0f && v.transOld.isNotEmpty()) {
            v.drawRow(c, v.transOld, OsLayout.X0, bl(g.a0 - g.p + off, g.p, g.f), OsLayout.X1 - OsLayout.X0, g.f, f, v.transOld.length)
        }
        var endX = 0f; var lastBase = 0f; var row0End: Float? = null
        win.lines.forEachIndexed { i, s ->
            val base = bl(g.rowTop(i) + off, g.p, g.f)
            val e = v.drawRow(c, s, OsLayout.X0, base, OsLayout.X1 - OsLayout.X0, g.f, f, if (i == 0) win.dimEnd else 0)
            if (i == 0) row0End = if (s.isNotEmpty()) e else OsLayout.X0
            if (s.isNotEmpty()) { endX = e; lastBase = base }
        }
        c.restore()
        // 流式光标：不闪的细竖条（lines 2 秒内有变化且 done == -1）
        if (lastBase > 0f && f.done < 0 && now - v.linesChangedAt < 2000) {
            val x = Math.round(endX + 3f).toFloat()
            if (x + 2f <= OsLayout.X1) {
                pFill.color = argb(G70)
                c.drawRect(x, lastBase + 2f - OsLayout.cursorH(g.f), x + 2f, lastBase + 2f, pFill)
            }
        }
        return row0End
    }

    // ---------------------------------------------------------------- §7.6 deep

    private fun drawDeep(c: Canvas, deep: String, d0: Float, slow: Boolean) {
        hline(c, OsLayout.X0, OsLayout.X0 + 32f, d0 - 4f + 0.5f, G20)
        pReg.textSize = OsLayout.DEEP_F; pReg.color = argb(G55)
        // 老写法 slow 最多 2 行；roll.deep 只有一行；下沿超过 334 的行不画
        val rows = if (slow) deep.split('\n').map { it.trim() }.filter { it.isNotEmpty() }.take(2) else listOf(deep)
        rows.forEachIndexed { k, s ->
            val top = OsLayout.deepRowTop(d0, k) ?: return
            v.drawFit(c, s, OsLayout.X0, bl(top, OsLayout.DEEP_H, OsLayout.DEEP_F), OsLayout.X1 - OsLayout.X0, pReg)
        }
    }

    // ---------------------------------------------------------------- §7.5 流式字幕（最后 3 行，最新一行在「正在说的那一行」）

    /** 每行拟合结果缓存（行文字 → (横向缩放, 单字)），流式追加时旧行不用重量。 */
    private val fitCache = LinkedHashMap<String, Pair<Float, List<String>>>()

    private fun fit(s: String): Pair<Float, List<String>> {
        fitCache[s]?.let { return it }
        pReg.textSize = OsLayout.CAP_F; pReg.textScaleX = 1f
        val r = OsLayout.fitSpaced(s, OsLayout.X1 - OsLayout.X0, OsLayout.CAP_LS) { pReg.measureText(it) }
        if (fitCache.size > 24) fitCache.remove(fitCache.keys.first())
        fitCache[s] = r
        return r
    }

    /** 画字幕；返回「正在说的那一行」有没有字（卡住原因放提示行还是圆圈行）。 */
    private fun drawCaption(c: Canvas, now: Long): Boolean {
        val n = cap.newest(now)
        if (n < 0) return false
        val e = OsLayout.capScrollE(n, cap.charAt(n, 0), now)
        val off = OsLayout.capScrollOff(e)
        val fade = OsLayout.captionFade(now, cap.fadeStart(now, voiceNow(), voiceOffAt))
        if (fade <= 0f) return false
        c.save()
        c.clipRect(0f, OsLayout.CAP_CLIP0, OsLayout.W, OsLayout.CAP_CLIP1)
        var speak = false
        for (j in maxOf(0, n - 3)..n) {
            val slot = 2 - (n - j)
            val rowCap = OsLayout.capRowCap(slot, e)
            if (rowCap != null && rowCap < 1f) continue
            val top = OsLayout.CAP_TOPS[0] + slot * OsLayout.CAP_H + off
            capRow(c, cap.lines[j], top) { i ->
                // 逐字出现：正在出现的字到 G100，落回 G85；旧行不超过本槽亮度（上滚中从下一槽的亮度过渡过来）
                var l = OsLayout.appear(now - cap.charAt(j, i))
                if (rowCap != null) l = minOf(l, rowCap)
                l *= fade
                if (l >= 1f) argb(G100, l / 255f) else null
            }
            if (slot == 2 && cap.lines[j].isNotEmpty()) speak = true
        }
        c.restore()
        return speak
    }

    /** 一行字幕逐字画（color(i) 返回 null 的字还没出现，不画）。 */
    private fun capRow(c: Canvas, s: String, top: Float, color: (Int) -> Int?) {
        val (sx, cs) = fit(s)
        if (cs.isEmpty()) return
        // 截断时末尾的「…」用该行最后一个字的出现时刻（§7.5）
        val cut = cs.size != OsLayout.chars(s).size || cs.last() != OsLayout.chars(s).last()
        val base = bl(top, OsLayout.CAP_H, OsLayout.CAP_F)
        pReg.textSize = OsLayout.CAP_F
        pReg.textScaleX = 1f
        val ws = cs.map { pReg.measureText(it) }
        pReg.textScaleX = sx
        var x = OsLayout.X0
        for (i in cs.indices) {
            val col = color(if (cut && i == cs.lastIndex) Int.MAX_VALUE else i)
            if (col != null) { pReg.color = col; c.drawText(cs[i], x, base, pReg) }
            x += (ws[i] + OsLayout.CAP_LS) * sx
        }
        pReg.textScaleX = 1f
    }

    // ---------------------------------------------------------------- §7.3 卡住原因

    /**
     * 有答案线：接在第 0 行末尾 +12（字号 12，放不下就不画）；正在说的那一行有字：放在它下面的提示行 (228,16)；
     * 圆圈所在行是空的：直接写在圆圈右边（字号 13）。
     */
    private fun drawStall(c: Canvas, why: String, linesOn: Boolean, curEnd: Float?, speakText: Boolean, a: Pair<Float, Float>) {
        when {
            linesOn -> {
                pReg.textSize = 12f; pReg.textScaleX = 1f; pReg.color = argb(G55)
                val w = pReg.measureText(why)
                val x = (curEnd ?: OsLayout.X0) + 12f
                if (x + w <= OsLayout.X1) c.drawText(why, x, bl(a.first, a.second, 12f), pReg)
            }
            speakText -> {
                pReg.textSize = OsLayout.HINT_F; pReg.color = argb(G55)
                v.drawFit(c, why, OsLayout.X0, bl(OsLayout.HINT_TOP, OsLayout.HINT_H, OsLayout.HINT_F), OsLayout.X1 - OsLayout.X0, pReg)
            }
            else -> {
                pReg.textSize = 13f; pReg.color = argb(G55)
                v.drawFit(c, why, OsLayout.X0, bl(a.first, a.second, 13f), OsLayout.X1 - OsLayout.X0, pReg)
            }
        }
    }

    // ---------------------------------------------------------------- §7.9 左下：感知图标（耳朵 / 眼睛，不亮不画）+ see

    private fun drawSense(c: Canvas, now: Long) {
        val ra = OsLayout.senseAlpha(earShown, earChAt, now)
        val ea = OsLayout.senseAlpha(eyeShown, eyeChAt, now)
        if (ra > 0.01f) drawEar(c, OsLayout.EAR_X, OsLayout.SENSE_Y, ra)
        if (ea > 0.01f) drawEye(c, OsLayout.EYE_X, OsLayout.SENSE_Y, ea)
    }

    /** 眼睛：杏仁形（两段二次曲线，控制点 ±8）+ 瞳孔 r=2.2，G70 线宽 1.2。 */
    private fun drawEye(c: Canvas, cx: Float, cy: Float, a: Float) {
        path.reset()
        path.moveTo(cx - 8f, cy)
        path.quadTo(cx, cy - 8f, cx + 8f, cy)
        path.quadTo(cx, cy + 8f, cx - 8f, cy)
        path.close()
        pStroke.strokeWidth = 1.2f; pStroke.color = argb(G70, a)
        c.drawPath(path, pStroke)
        pFill.color = argb(G70, a)
        c.drawCircle(cx, cy, OsLayout.EYE_PUPIL_R, pFill)
    }

    /** 耳朵：外廓（三段三次曲线）+ 内耳（两段），G70 线宽 1.2；路径同 OsLayout.EAR_PATH / EAR_IN_PATH。 */
    private fun drawEar(c: Canvas, cx: Float, cy: Float, a: Float) {
        pStroke.strokeWidth = 1.2f; pStroke.color = argb(G70, a)
        for (cmds in listOf(OsLayout.EAR_PATH, OsLayout.EAR_IN_PATH)) {
            path.reset()
            path.moveTo(cx + cmds[0][0], cy + cmds[0][1])
            for (k in 1 until cmds.size) {
                val q = cmds[k]
                path.cubicTo(cx + q[0], cy + q[1], cx + q[2], cy + q[3], cx + q[4], cy + q[5])
            }
            c.drawPath(path, pStroke)
        }
    }

    private fun drawSee(c: Canvas, now: Long) {
        val see = v.hudState.see ?: return
        val g = OsLayout.seeGreen(now - seeAt)
        if (g < 1f) return
        pReg.textSize = OsLayout.SEE_F; pReg.color = argb(G100, g / 255f)
        v.drawFit(c, see, OsLayout.SEE_X, bl(OsLayout.BOT_TOP, OsLayout.BOT_H, OsLayout.SEE_F), OsLayout.SEE_MAX, pReg)
    }

    // ---------------------------------------------------------------- §7.10 tele（调试开关，默认不画）

    private fun drawTele(c: Canvas) {
        val s = OsLayout.teleLine(v.hudState.tele)
        if (s.isEmpty()) return
        pMono.textSize = 9f; pMono.color = argb(G30)
        v.drawFit(c, s, OsLayout.R1, bl(OsLayout.TELE_T, OsLayout.TELE_H, 9f), OsLayout.TELE_W, pMono, align = 1)
    }

    // ---------------------------------------------------------------- §7.3 orb 图元

    private fun drawPrim(c: Canvas, p: OsLayout.Prim) {
        if (p.a <= 0f) return
        when (p) {
            is OsLayout.Prim.Circle -> if (p.fill) { pFill.color = argb(p.g, p.a); c.drawCircle(p.cx, p.cy, p.r, pFill) }
                else { pStroke.strokeWidth = p.w; pStroke.color = argb(p.g, p.a); c.drawCircle(p.cx, p.cy, p.r, pStroke) }
            is OsLayout.Prim.Arc -> {
                pStroke.strokeWidth = p.w; pStroke.color = argb(p.g, p.a)
                oval.set(p.cx - p.r, p.cy - p.r, p.cx + p.r, p.cy + p.r)
                c.drawArc(oval, p.start, p.sweep, false, pStroke)
            }
            is OsLayout.Prim.Rect -> { pFill.color = argb(p.g, p.a); c.drawRect(p.l, p.t, p.r, p.b, pFill) }
            is OsLayout.Prim.Line -> { pStroke.strokeWidth = p.w; pStroke.color = argb(p.g, p.a); c.drawLine(p.x1, p.y1, p.x2, p.y2, pStroke) }
        }
    }

    // ---------------------------------------------------------------- §7.11 开机（1.25 s：中线展开 → 圆长出 → 名字 → 圆飞到锚点并淡掉，顶行淡入）

    private fun drawBoot(c: Canvas, t: Long, anchorCy: Float, now: Long, quiet: Boolean) {
        val b = OsLayout.boot(t, anchorCy)
        if (b.lineHalf > 0.5f) hline(c, OsLayout.BOOT_CX - b.lineHalf, OsLayout.BOOT_CX + b.lineHalf, OsLayout.BOOT_CY + 0.5f, G45)
        if (b.circleA > 0.01f) {
            pStroke.strokeWidth = 1.5f; pStroke.color = argb(G85, b.circleA)
            c.drawCircle(b.cx, b.cy, b.circleR, pStroke)
        }
        // 名字：优先助手名（Nova），没有再用模式名
        val label = v.hudState.name ?: v.hudState.mode
        if (b.nameA > 0.01f && !label.isNullOrEmpty()) {
            pReg.textSize = 13f; pReg.color = argb(G70, b.nameA)
            spaced(c, label, OsLayout.BOOT_CX, bl(204f, 20f, 13f), 200f, pReg, 3f, align = 2)
        }
        if (b.topA > 0f) drawTop(c, now, quiet, b.topA)
    }
}
