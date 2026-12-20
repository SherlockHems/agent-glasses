package dev.agentglasses.phone

import org.json.JSONObject

/**
 * 0.5.3：预防性重开的「上次结果」账本（从 GlassService 拆出来，好在电脑 JVM 上做单元测试）。
 *
 * 修的 bug：0.5.2 的 POST /ear/keepopen?now=1 回 500 `OutOfMemoryError: Failed to allocate a 301989904 byte allocation`。
 * 原因：keepOpenTick 把本次结果 out 存成 lastKeepOpen（同一个对象），HTTP 层又往 out 里放 keepOpenJson()，
 * 而 keepOpenJson().last 就是 out 自己 → 环；序列化时无限展开直到内存爆。之后 lastKeepOpen 带着环，
 * GET /ear/keepopen 和完整 GET /status（里面放了 keep_open）也都 500，直到下一次定时 tick 把它覆盖。
 * 修法：存进账本的、放进 json() 的都是独立副本，且副本里不带 keep_open；HTTP 回的是「本次结果副本 + keep_open」。
 */
class KeepOpenBook {
    @Volatile private var last: JSONObject? = null

    /** 记下本次结果（存独立副本，去掉 keep_open 字段）。 */
    fun record(out: JSONObject) {
        last = copyWithoutNested(out)
    }

    /** 上次结果的副本（主界面显示用）；没有 = null */
    fun lastCopy(): JSONObject? = last?.let { copyWithoutNested(it) }

    /** GET /ear/keepopen、/status.keep_open 用：每次给新对象，last 也是副本。 */
    fun json(enabled: Boolean, min: Int): JSONObject = JSONObject().put("ok", true).put("enabled", enabled).put("min", min)
        .put("last", last?.let { copyWithoutNested(it) } ?: JSONObject.NULL)

    /** POST /ear/keepopen?now=1 用：本次结果的副本 + 当前开关状态。 */
    fun nowResponse(out: JSONObject, enabled: Boolean, min: Int): JSONObject =
        copyWithoutNested(out).put("keep_open", json(enabled, min))

    private fun copyWithoutNested(o: JSONObject): JSONObject {
        val c = JSONObject()
        val it = o.keys()
        while (it.hasNext()) {
            val k = it.next()
            if (k == "keep_open") continue
            val v = o.opt(k)
            // 嵌套对象（比如 open = appOp 结果）也复制一份，不和原对象共用
            c.put(k, if (v is JSONObject) JSONObject(v.toString()) else v)
        }
        return c
    }
}
