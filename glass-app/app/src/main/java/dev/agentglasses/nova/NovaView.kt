package dev.agentglasses.nova

import android.content.Context
import android.graphics.Canvas
import android.graphics.Color
import android.os.SystemClock
import android.util.Log
import android.view.View
import dev.agentglasses.proto.Hud
import kotlin.math.max
import kotlin.math.min

/**
 * NOVA 皮肤在眼镜上的那一层：盖在 HudView 上面，hud.skin = nova 且开着页时才露出来。
 *
 * 大脑发 {"hud": {"skin": "nova", "page": "nav", "data": {…}}}；同一页再发只带变了的字段；page = null 或换成别的皮肤 = 这一页自己收走，
 * 露出下面的老界面。画面按 480×380 画，按屏幕等比放。
 *
 * 省电：有页时每 40 ms 一帧（网页版同样），没有页 / 屏灭 / 界面不可见时一帧都不排。
 */
class NovaView(ctx: Context) : View(ctx) {
    private val nova = Nova()
    private var pen: CanvasPen? = null          // 第一次用到这套皮肤才读字体（约 5 MB）
    private var active = false
    private var data: Any? = null
    var frames = 0L; private set

    private val tick = object : Runnable {
        private var due = 0L
        override fun run() {
            if (!active || windowVisibility != VISIBLE) return
            val now = SystemClock.uptimeMillis()
            if (!nova.step(now)) { visibility = GONE; return }
            invalidate()
            due = max(due + Nova.FRAME_GAP, now + 1).let { if (it - now > Nova.FRAME_GAP) now + Nova.FRAME_GAP else it }
            handler?.postAtTime(this, due)
        }
    }

    init { visibility = GONE }

    /** 合并好的整份 hud 状态。 */
    fun setHud(s: Hud.State) {
        val want = if (s.isNova) s.page else null
        if (want == null && !nova.busy) return
        if (want != null && want == nova.page && s.data === data) return      // 这条消息改的是别的字段
        if (pen == null) pen = CanvasPen(context.assets)
        data = s.data
        nova.apply(want, s.data, SystemClock.uptimeMillis())
        wake()
    }

    /** 屏亮且界面可见 = true。 */
    fun setActive(on: Boolean) {
        if (active == on) return
        active = on
        if (on) wake() else removeCallbacks(tick)
    }

    private fun wake() {
        if (nova.busy) visibility = VISIBLE
        removeCallbacks(tick)
        if (nova.busy && active) post(tick)
    }

    override fun onWindowVisibilityChanged(v: Int) {
        super.onWindowVisibilityChanged(v)
        if (v == VISIBLE) wake() else removeCallbacks(tick)
    }

    override fun onDetachedFromWindow() { removeCallbacks(tick); super.onDetachedFromWindow() }

    override fun onDraw(canvas: Canvas) {
        val p = pen ?: return
        val now = SystemClock.uptimeMillis()
        canvas.drawColor(Color.BLACK)
        val s = min(width / Kit.W, height / Kit.H)
        val n = canvas.save()
        canvas.translate((width - Kit.W * s) / 2, (height - Kit.H * s) / 2); canvas.scale(s, s); canvas.clipRect(0f, 0f, Kit.W, Kit.H)
        p.canvas = canvas
        try { nova.render(p, now) } catch (t: Throwable) {
            // 页面代码写错了：收掉这一页，别把录音和链路一起带崩
            Log.e("nova", "page ${nova.page} crashed, closed", t)
            nova.apply(null, null, now - Nova.EXIT)
        } finally { canvas.restoreToCount(n) }
        frames++
    }
}
