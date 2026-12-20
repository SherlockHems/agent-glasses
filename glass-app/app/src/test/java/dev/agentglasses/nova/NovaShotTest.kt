package dev.agentglasses.nova

import android.app.Activity
import android.graphics.Bitmap
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Picture
import android.view.View
import dev.agentglasses.proto.Hud
import java.io.File
import java.time.Duration
import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode

/**
 * 用真的 Skia 在电脑上画安卓版（Robolectric 原生图形，不要模拟器）。
 * 出图对比网页版：python3 tools/nova_shot.py compare。也可以自己带 -PnovaCases=<清单.json> -PnovaOut=<目录>：
 *   [{"name":"nav","scale":1,"msgs":[{"at":0,"page":"nav","data":{…}}],"shots":[3000]}]  → <目录>/nav_3000.png，时间是毫秒
 */
@RunWith(RobolectricTestRunner::class)
@GraphicsMode(GraphicsMode.Mode.NATIVE)
@Config(sdk = [28])
class NovaShotTest {
    private val app get() = RuntimeEnvironment.getApplication()

    private fun shoot(c: JSONObject, out: File?): Int {
        val pen = CanvasPen(app.assets); val n = Nova(); val s = c.optInt("scale", 1); val bmp = Bitmap.createBitmap(480 * s, 380 * s, Bitmap.Config.ARGB_8888)
        val msgs = c.getJSONArray("msgs"); val shots = c.getJSONArray("shots"); var m = 0; var lit = 0
        for (i in 0 until shots.length()) {
            val t = shots.getLong(i)
            while (m < msgs.length() && msgs.getJSONObject(m).getLong("at") <= t) { val q = msgs.getJSONObject(m++); n.apply(if (q.isNull("page")) null else q.getString("page"), q.optJSONObject("data"), BASE + q.getLong("at")) }
            val cv = Canvas(bmp); cv.drawColor(Color.BLACK); cv.scale(s.toFloat(), s.toFloat()); pen.canvas = cv
            n.render(pen, BASE + t)
            val px = IntArray(bmp.width * bmp.height); bmp.getPixels(px, 0, bmp.width, 0, 0, bmp.width, bmp.height)
            for (p in px) { assertEquals("只许有绿光", 0, p and 0x00FF00FF); if (p and 0xFF00 > 0x4000) lit++ }
            if (out != null) File(out, "${c.getString("name")}_$t.png").outputStream().use { bmp.compress(Bitmap.CompressFormat.PNG, 100, it) }
        }
        return lit
    }

    @Test fun shots() {
        val list = System.getProperty("novaCases").orEmpty(); val dir = System.getProperty("novaOut").orEmpty()
        val out = if (dir.isEmpty()) null else File(dir).apply { mkdirs() }
        if (list.isNotEmpty()) { val a = JSONArray(File(list).readText()); for (i in 0 until a.length()) shoot(a.getJSONObject(i), out); return }
        for (p in Nova.PAGES.keys) assertTrue("$p 画出来了", shoot(JSONObject("""{"name":"$p","msgs":[{"at":0,"page":"$p"}],"shots":[4500]}"""), out) > 1500)
    }

    /** 大脑的一条消息 → Hud.merge → NovaView：开页就露出来，清掉后 1 秒自己收起、不再排帧。 */
    @Test fun viewOpensAndGoesIdle() {
        val act = Robolectric.buildActivity(Activity::class.java).setup().visible().get(); val v = NovaView(act); act.setContentView(v); v.setActive(true)
        val looper = shadowOf(android.os.Looper.getMainLooper()); looper.idle()
        fun send(old: Hud.State, s: String) = Hud.merge(old, JSONObject(s).opt("hud")).state.also { v.setHud(it) }
        assertEquals(View.GONE, v.visibility)
        var st = send(Hud.EMPTY, """{"hud":{"skin":"os","mode":"漫游"}}"""); assertEquals("别的皮肤不碰它", View.GONE, v.visibility)
        st = send(st, """{"hud":{"skin":"nova","page":"nav","data":{"dist":120}}}"""); assertEquals(View.VISIBLE, v.visibility)
        looper.idleFor(Duration.ofSeconds(3)); assertEquals(View.VISIBLE, v.visibility)
        val bmp = Bitmap.createBitmap(480, 640, Bitmap.Config.ARGB_8888); v.layout(0, 0, 480, 640); v.draw(Canvas(bmp))
        assertTrue("有画面", (0 until 480).any { x -> (130 until 510).any { y -> bmp.getPixel(x, y) and 0xFF00 > 0x8000 } })
        send(st, """{"hud":null}"""); assertEquals("先退场", View.VISIBLE, v.visibility)
        looper.idleFor(Duration.ofMillis(1200)); assertEquals("退完收起", View.GONE, v.visibility)
        assertTrue("没有排着的下一帧", looper.isIdle)
    }

    /** 每帧耗时：-PnovaOut 给了才量（免得平时拖慢单测）。record = 只录指令（接近硬件加速时界面线程的活），raster = 连 Skia 软件光栅化。 */
    @Test fun bench() {
        val dir = System.getProperty("novaOut").orEmpty(); if (dir.isEmpty() || System.getProperty("novaCases").orEmpty().isNotEmpty()) return
        val pen = CanvasPen(app.assets); val bmp = Bitmap.createBitmap(480, 380, Bitmap.Config.ARGB_8888); val spec = JSONArray((0 until 72).map { it % 10 / 10.0 }); val sb = StringBuilder()
        for (page in Nova.PAGES.keys) for (mode in listOf("record", "raster")) {
            val ns = LongArray(FRAMES)
            for (round in 0..2) {
                val n = Nova(); n.apply(page, JSONObject().put("spec", spec).put("peak", spec).put("hist", if (page == "lyrics") JSONArray(List(5) { spec }) else spec), BASE)
                for (i in 0 until FRAMES) {
                    val now = BASE + i * 40L; val pic = Picture()
                    val c = if (mode == "record") pic.beginRecording(480, 380) else Canvas(bmp)
                    val t0 = System.nanoTime(); c.drawColor(Color.BLACK); pen.canvas = c; n.render(pen, now); ns[i] = System.nanoTime() - t0
                    if (mode == "record") pic.endRecording()
                }
            }
            ns.sort(); sb.append("$page $mode 中位 ${ns[FRAMES / 2] / 1000} us，p95 ${ns[FRAMES * 95 / 100] / 1000} us，最慢 ${ns[FRAMES - 1] / 1000} us\n")
        }
        print(sb); File(dir).mkdirs(); File(dir, "bench.txt").writeText(sb.toString())
    }

    private companion object { const val BASE = 1_000_000L; const val FRAMES = 260 }
}
