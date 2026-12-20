package dev.agentglasses.phone

import org.json.JSONArray
import org.json.JSONObject

/**
 * 眼镜界面 JSON 拼装。
 * 格式来源：CXR-M 社区博客 + pyrokid_cxr_clientm（type/props/children；更新是 {id, action:"update", props}）。
 * CXR-L 1.1.2 的 customViewUpdate 只是把字符串原样经 AIDL 交给 Hi Rokid，格式由 Hi Rokid/眼镜端决定，SDK 里查不到，
 * 所以这里同时准备几种写法，Mac 端用 mode= 现场试。
 */
object ViewJson {
    const val TEXT_ID = "tv_msg"
    const val DEFAULT_SIZE = "16sp"
    const val DEFAULT_COLOR = "#FF00FF00"

    fun textProps(text: String, size: String?, color: String?, withLayout: Boolean): JSONObject {
        val p = JSONObject()
        p.put("id", TEXT_ID)
        if (withLayout) {
            p.put("layout_width", "wrap_content")
            p.put("layout_height", "wrap_content")
        }
        p.put("text", text)
        p.put("textSize", normSize(size))
        p.put("textColor", color ?: DEFAULT_COLOR)
        if (withLayout) p.put("gravity", "center")
        return p
    }

    /** 整页布局：黑底 LinearLayout 居中一个 TextView（id=tv_msg）。初始界面和 mode=full / reopen 都用它。 */
    fun fullPage(text: String, size: String? = null, color: String? = null): String {
        val root = JSONObject()
        root.put("type", "LinearLayout")
        root.put(
            "props", JSONObject()
                .put("layout_width", "match_parent")
                .put("layout_height", "match_parent")
                .put("orientation", "vertical")
                .put("gravity", "center")
                .put("backgroundColor", "#FF000000")
        )
        val tv = JSONObject()
            .put("type", "TextView")
            .put("props", textProps(text, size, color, withLayout = true))
        root.put("children", JSONArray().put(tv))
        return root.toString()
    }

    /** mode=patch：数组包一条按 id 更新（CXR-M 文档的写法）。 */
    fun patchArray(text: String, size: String?, color: String?): String =
        JSONArray().put(patchObj(text, size, color)).toString()

    /** mode=patch1：单个对象，不包数组。 */
    fun patchSingle(text: String, size: String?, color: String?): String =
        patchObj(text, size, color).toString()

    private fun patchObj(text: String, size: String?, color: String?): JSONObject {
        val props = JSONObject().put("text", text)
        if (size != null) props.put("textSize", normSize(size))
        if (color != null) props.put("textColor", color)
        return JSONObject()
            .put("action", "update")
            .put("id", TEXT_ID)
            .put("props", props)
    }

    /** "20" -> "20sp"；已经带单位就原样。 */
    private fun normSize(size: String?): String {
        if (size.isNullOrBlank()) return DEFAULT_SIZE
        val s = size.trim()
        return if (s.all { it.isDigit() || it == '.' }) "${s}sp" else s
    }
}
