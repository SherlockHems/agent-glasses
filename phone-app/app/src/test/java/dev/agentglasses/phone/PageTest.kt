package dev.agentglasses.phone

import dev.agentglasses.proto.Page
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Test
import org.json.JSONObject

class PageTest {
    private val png = ByteArray(20000) { (it * 31).toByte() }
    private val meta = Page.Meta(7, 0, 0, Page.W, Page.H, true)

    @Test fun splitAndAssemble() {
        val parts = Page.split(png)
        assertEquals(3, parts.size)
        val a = Page.Assembler()
        parts.dropLast(1).forEachIndexed { i, b -> assertNull(a.add(Page.cmd(meta, i, 3), b)); assertNull(a.err) }
        assertArrayEquals(png, a.add(JSONObject(Page.cmd(meta, 2, 3).toString()), parts[2]))
    }

    @Test fun missingChunkAndNewSeq() {
        val parts = Page.split(png)
        val a = Page.Assembler()
        a.add(Page.cmd(meta, 0, 3), parts[0])
        assertNull(a.add(Page.cmd(meta, 2, 3), parts[2]))
        assertNotNull(a.err)
        a.add(Page.cmd(meta, 0, 3), parts[0])                       // 没拼完就来了下一张：上一张作废
        assertArrayEquals(parts[1], a.add(Page.cmd(Page.Meta(8, 10, 10, 4, 4, false), 0, 1), parts[1]))
    }

    @Test fun bounds() {
        assertNull(meta.bad())
        assertNotNull(Page.Meta(1, 470, 0, 20, 10, false).bad())
        assertNotNull(Page.Meta(1, 0, 0, 20, 10, true).bad())
        assertNotNull(Page.Meta(1, 0, 0, 0, 10, false).bad())
    }
}
