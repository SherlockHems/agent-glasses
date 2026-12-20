package dev.agentglasses.proto

import org.json.JSONObject

/**
 * 自定义页（0.6.0）：电脑渲染好的位图一块块贴到镜片上。手机、眼镜共用。
 *
 * 手机 → 眼镜：{"cmd":"page","seq":7,"i":0,"n":2,"x":0,"y":0,"w":480,"h":380,"key":true} + 二进制（PNG 的第 i 段）
 *            {"cmd":"page","off":true} = 撤下，露出原来的 HUD
 * 坐标是 480×380 画布上的；key = 整屏，先清空再贴。眼镜没收过整屏时来的局部块回 need_key，电脑端会补一张整屏。
 */
object Page {
    const val W = 480
    const val H = 380
    const val CHUNK = 8192
    const val MAX_PNG = 262144

    class Meta(val seq: Long, val x: Int, val y: Int, val w: Int, val h: Int, val key: Boolean) {
        /** 不合法的原因；null = 没问题。 */
        fun bad(): String? = when {
            w <= 0 || h <= 0 -> "w / h 要大于 0"
            x < 0 || y < 0 || x + w > W || y + h > H -> "超出 ${W}x$H 画布"
            key && (w != W || h != H) -> "key 要是整屏 ${W}x$H"
            else -> null
        }
    }

    fun split(png: ByteArray, chunk: Int = CHUNK): List<ByteArray> =
        (png.indices step chunk).map { png.copyOfRange(it, minOf(it + chunk, png.size)) }

    fun cmd(m: Meta, i: Int, n: Int): JSONObject = JSONObject().put("cmd", "page").put("seq", m.seq).put("i", i).put("n", n)
        .put("x", m.x).put("y", m.y).put("w", m.w).put("h", m.h).put("key", m.key)

    fun meta(j: JSONObject) = Meta(j.optLong("seq"), j.optInt("x"), j.optInt("y"), j.optInt("w"), j.optInt("h"), j.optBoolean("key"))

    /** 拼块：收到最后一段时返回整张 PNG；缺段返回 null 并把原因放进 err。换了 seq 就丢掉上一张没拼完的。 */
    class Assembler {
        private var seq = -1L
        private var parts = arrayOfNulls<ByteArray>(0)
        var err: String? = null; private set

        fun add(j: JSONObject, bin: ByteArray?): ByteArray? {
            err = null
            val s = j.optLong("seq")
            val n = j.optInt("n", 1)
            val i = j.optInt("i", 0)
            if (bin == null || bin.isEmpty()) { err = "没带图片数据"; return null }
            if (n !in 1..(MAX_PNG / 256) || i !in 0 until n) { err = "分块序号不对 $i/$n"; return null }
            if (s != seq || parts.size != n) { seq = s; parts = arrayOfNulls(n) }
            parts[i] = bin
            if (i < n - 1) return null
            val got = parts.filterNotNull()
            parts = arrayOfNulls(0); seq = -1
            if (got.size != n) { err = "缺 ${n - got.size} 块"; return null }
            val out = ByteArray(got.sumOf { it.size })
            var p = 0
            for (b in got) { b.copyInto(out, p); p += b.size }
            return out
        }
    }
}
