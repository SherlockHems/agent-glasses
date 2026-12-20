package dev.agentglasses.ear

import android.content.Context
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.ColorMatrix
import android.graphics.ColorMatrixColorFilter
import android.graphics.Paint
import android.graphics.PorterDuff
import android.graphics.PorterDuffXfermode
import android.graphics.Rect
import android.graphics.RectF
import android.os.SystemClock
import android.view.View
import dev.agentglasses.proto.Page
import org.json.JSONObject

/**
 * 自定义页：电脑发来的 480×380 亮度图，贴在最上层，盖住 HUD（黑 = 透明，所以底下要铺黑）。
 * 只管收图、上成单绿、按屏幕大小等比放。画什么全在电脑上的 pages/ 目录里。
 */
class PageView(ctx: Context) : View(ctx) {
    private var bmp: Bitmap? = null
    private val asm = Page.Assembler()
    private val paste = Paint().apply {
        xfermode = PorterDuffXfermode(PorterDuff.Mode.SRC)
        colorFilter = ColorMatrixColorFilter(ColorMatrix(floatArrayOf(
            0f, 0f, 0f, 0f, 0f,
            0f, 1f, 0f, 0f, 0f,
            0f, 0f, 0f, 0f, 0f,
            0f, 0f, 0f, 0f, 255f)))
    }
    private val show = Paint(Paint.FILTER_BITMAP_FLAG)
    private val src = Rect(0, 0, Page.W, Page.H)
    private val dst = RectF()

    init { visibility = GONE }

    /** → 回执；null = 这是中间的分块，不用回。 */
    fun onCmd(j: JSONObject, bin: ByteArray?): JSONObject? {
        if (j.optBoolean("off")) {
            bmp = null
            visibility = GONE
            return JSONObject().put("page_ok", true).put("off", true)
        }
        val m = Page.meta(j)
        val png = asm.add(j, bin)
        if (png == null) return asm.err?.let { fail(it) }
        m.bad()?.let { return fail(it) }
        if (!m.key && bmp == null) return fail("need_key")
        val t0 = SystemClock.elapsedRealtimeNanos()
        val part = BitmapFactory.decodeByteArray(png, 0, png.size) ?: return fail("PNG 解不开")
        if (part.width != m.w || part.height != m.h) return fail("图是 ${part.width}x${part.height}，说好的是 ${m.w}x${m.h}")
        val b = bmp ?: Bitmap.createBitmap(Page.W, Page.H, Bitmap.Config.ARGB_8888).also { bmp = it }
        Canvas(b).drawBitmap(part, m.x.toFloat(), m.y.toFloat(), paste)
        part.recycle()
        visibility = VISIBLE
        invalidate()
        return JSONObject().put("page_ok", true).put("page_seq", m.seq).put("bytes", png.size)
            .put("draw_us", (SystemClock.elapsedRealtimeNanos() - t0) / 1000)
    }

    private fun fail(why: String) = JSONObject().put("page_ok", false).put("err", why)

    override fun onDraw(canvas: Canvas) {
        val b = bmp ?: return
        canvas.drawColor(Color.BLACK)
        val k = minOf(width / Page.W.toFloat(), height / Page.H.toFloat())
        val w = Page.W * k
        val h = Page.H * k
        dst.set((width - w) / 2, (height - h) / 2, (width + w) / 2, (height + h) / 2)
        canvas.drawBitmap(b, src, dst, show)
    }
}
