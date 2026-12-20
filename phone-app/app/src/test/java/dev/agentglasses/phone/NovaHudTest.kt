package dev.agentglasses.phone

import dev.agentglasses.proto.Hud
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/** nova 皮肤的 page / data 在手机和眼镜共用的 Hud.merge 里不丢、不改，重连后整份重发还是同一页。 */
class NovaHudTest {
    private fun merge(old: Hud.State, json: String) = Hud.merge(old, JSONObject(json).opt("hud"))

    @Test fun passesThroughUntouched() {
        val m = merge(Hud.EMPTY, """{"hud":{"skin":"nova","page":"nav","data":{"turn":"left","dist":280.5,"vp":[247,191],"talk":[{"t0":1,"link":[[0,1,2,3]]}]}}}""")
        assertTrue(m.state.isNova); assertEquals("nav", m.state.page); assertTrue(m.changed.containsAll(listOf("skin", "page", "data")))
        val d = m.state.data!!
        assertEquals("left", d.getString("turn")); assertEquals(280.5, d.getDouble("dist"), 1e-9); assertEquals(191, d.getJSONArray("vp").getInt(1))
        assertEquals(3, d.getJSONArray("talk").getJSONObject(0).getJSONArray("link").getJSONArray(0).getInt(3))
    }

    @Test fun samePageMergesNewPageStartsOver() {
        val a = merge(Hud.EMPTY, """{"hud":{"skin":"nova","page":"nav","data":{"turn":"left","dist":280}}}""").state
        val b = merge(a, """{"hud":{"data":{"dist":275,"turn":null}}}""").state
        assertEquals(275, b.data!!.getInt("dist")); assertFalse(b.data!!.has("turn")); assertEquals("旧的一份不动", 280, a.data!!.getInt("dist"))
        val c = merge(b, """{"hud":{"skin":"nova","page":"nav","data":{"road":"中山路"}}}""").state
        assertEquals("同名不清", 275, c.data!!.getInt("dist"))
        val d = merge(c, """{"hud":{"page":"recipe","data":{"cur":2}}}""").state
        assertFalse(d.data!!.has("dist")); assertEquals(2, d.data!!.getInt("cur"))
        assertTrue("别的字段变了不影响页", merge(d, """{"hud":{"bat":50}}""").let { it.state.data === d.data && it.changed == setOf("bat") })
        assertNull(merge(d, """{"hud":{"page":null}}""").state.data); assertEquals(Hud.EMPTY, merge(d, """{"hud":null}""").state)
    }

    @Test fun resendRestoresSamePage() {
        val a = merge(Hud.EMPTY, """{"hud":{"skin":"nova","page":"nav","data":{"dist":120,"vp":[1,2]}}}""").state
        val wire = JSONObject(JSONObject().put("cmd", "hud").put("hud", Hud.toJson(a)).toString())
        val b = Hud.merge(merge(Hud.EMPTY, """{"hud":{"skin":"os","page":"boot","data":{"x":1}}}""").state, wire.opt("hud")).state
        assertEquals("nova", b.skin); assertEquals("nav", b.page); assertEquals(a.data.toString(), b.data.toString())
    }

    @Test fun otherSkinsUnchanged() {
        val m = merge(Hud.EMPTY, """{"hud":{"skin":"os","mode":"漫游"}}""")
        assertFalse(m.state.isNova); assertNull(m.state.page); assertNull(m.state.data); assertEquals(setOf("skin", "mode"), m.changed)
    }
}
