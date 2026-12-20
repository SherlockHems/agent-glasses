package dev.agentglasses.phone

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotSame
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * 0.5.3：POST /ear/keepopen?now=1 之后 keepOpenJson() 和 /status 能正常序列化（0.5.2 循环引用 → OutOfMemoryError）。
 * 跑法：cd phone-app && ./gradlew :app:testDebugUnitTest
 */
class KeepOpenBookTest {

    /** 和 GlassService.keepOpenTick 一样形状的本次结果 */
    private fun tickOut(): JSONObject = JSONObject().put("at", 1797385910296L).put("why", "http").put("ok", true)
        .put("open", JSONObject().put("ok", true).put("op", "start").put("callback", "onOpenAppResult").put("result", true))
        .put("audio_flowing", true).put("restore", "").put("elapsed_ms", 4077)

    @Test
    fun nowThenSerializeEverything() {
        val book = KeepOpenBook()
        val out = tickOut()
        book.record(out)                                   // keepOpenTick 里做的
        val resp = book.nowResponse(out, true, 45)         // POST /ear/keepopen?now=1 回的
        val respText = resp.toString()                     // 0.5.2 这里就 OOM 了
        assertTrue(respText.length < 2000)
        assertTrue(respText.contains("\"keep_open\""))
        // 之后 GET /ear/keepopen
        val kj = book.json(true, 45).toString()
        assertTrue(kj.length < 2000)
        assertFalse("last 里不能再嵌 keep_open", kj.contains("keep_open"))
        // 完整 /status：keep_open 是其中一段（statusJson 要 Android 环境，这里按它的拼法拼同样的结构）
        val status = JSONObject().put("app", "GlassPhone 0.5.3").put("keep_open", book.json(true, 45))
            .put("ear_relaunch", JSONObject.NULL)
        val st = status.toString()
        assertTrue(st.length < 2000)
        assertEquals(4077, JSONObject(st).getJSONObject("keep_open").getJSONObject("last").getInt("elapsed_ms"))
    }

    @Test
    fun recordedCopyIsIndependent() {
        val book = KeepOpenBook()
        val out = tickOut()
        book.record(out)
        // 旧写法：往 out 里塞东西（包括 keep_open 自己）不应影响账本
        out.put("keep_open", book.json(true, 45))
        out.put("extra", "x")
        val last = book.json(true, 45).getJSONObject("last")
        assertFalse(last.has("keep_open"))
        assertFalse(last.has("extra"))
        assertNotSame(out, last)
        // 每次 json() 给新对象，调用方往里塞东西也不会改到账本
        book.json(true, 45).getJSONObject("last").put("dirty", 1)
        assertFalse(book.json(true, 45).getJSONObject("last").has("dirty"))
        // 再存一次带 keep_open 的 out，keep_open 会被去掉
        book.record(out)
        assertFalse(book.lastCopy()!!.has("keep_open"))
        assertTrue(book.json(false, 0).toString().length < 2000)
    }

    @Test
    fun emptyBook() {
        val book = KeepOpenBook()
        val j = book.json(false, 0)
        assertEquals(JSONObject.NULL, j.get("last"))
        assertEquals(false, j.getBoolean("enabled"))
        assertEquals(null, book.lastCopy())
    }
}
