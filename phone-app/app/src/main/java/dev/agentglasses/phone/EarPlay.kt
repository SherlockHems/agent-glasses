package dev.agentglasses.phone

import dev.agentglasses.proto.AudioProto
import org.json.JSONArray
import org.json.JSONObject

/**
 * POST /ear/play：把一段音频分块下发给眼镜小程序播放。
 *
 * 流程（协议细节见 AudioProto 注释）：
 *  1. AudioProto.plan：认格式（WAV / audio/L16 裸 PCM / mp3 等）→ PCM 可选 adpcm/ulaw 压缩 → 按 chunk 字节切块 → CRC32
 *  2. play_begin（等回执，Caps 里顺带 4 字节二进制探针）：眼镜回 bin_ok = 下行二进制能不能到。enc=auto 时据此选 bin / b64
 *  3. play_chunk × n：滑动窗口（眼镜每收 ack_every 块回一次 play_prog，手机未确认块数 ≥ window 就等，最多等 stall_ms）
 *  4. play_end（等回执）：眼镜回 missing 列表 → 补发 → 再 play_end；最多 retries 轮，最后一轮带 final=true，
 *     眼镜缺块用静音补上照样播。回执里有 crc_ok / lost / route
 *  5. wait=done 时再等眼镜 play_state done/error
 * 同一时间只「传」一段（锁），新请求等前一个传完。传完之后眼镜怎么放：
 *  - queue=false（缺省，老行为）：眼镜收到 play_begin 就停掉正在放的、清空排着的（大脑一句话分几段推时，
 *    每段都被下一段掐掉 →「说两个字就停顿」）
 *  - queue=true（0.7.5，要 GlassEar ≥ 0.5.4）：眼镜排在正在放的后面接着放。回包 queue_ok = 眼镜认不认 queue（老眼镜 false，
 *    这时 queue=1 等于没带——会掐，大脑据此退化成「等上一段放完再推」）；queued / ahead_ms / ahead_n = 这段前面还有几段、还要多久
 */
class EarPlay(private val svc: GlassService, private val ear: EarLink) {
    private val lock = Any()
    @Volatile var binOk: Boolean? = null
        private set
    private var seq = 0

    class Opts(
        val rate: Int? = null,
        val ch: Int? = null,
        val bigEndian: Boolean = false,
        val codec: String = "pcm16",
        val chunk: Int = AudioProto.DEFAULT_CHUNK,
        /** auto | bin | b64 */
        val enc: String = "auto",
        val window: Int = 16,
        val ackEvery: Int = 4,
        val stallMs: Long = 3000,
        val gapMs: Long = 0,
        val retries: Int = 2,
        val usage: String = "media",
        val volume: Int? = null,
        /** end = 眼镜确认开始播就返回；done = 等播完。 */
        val wait: String = "end",
        val waitMs: Long = 0,
        /** 0.7.5：true = 让眼镜排在正在放的后面（play_begin 带 queue=true，GlassEar ≥ 0.5.4 才认）。 */
        val queue: Boolean = false,
    )

    fun play(body: ByteArray, contentType: String?, o: Opts): JSONObject {
        val plan = try {
            AudioProto.plan(body, contentType, o.rate, o.ch, o.bigEndian, o.codec, o.chunk)
        } catch (e: IllegalArgumentException) {
            return JSONObject().put("ok", false).put("code", "BAD_AUDIO").put("message", e.message)
        }
        synchronized(lock) { return playLocked(plan, contentType, o) }
    }

    private fun playLocked(plan: AudioProto.Plan, contentType: String?, o: Opts): JSONObject {
        val m = plan.meta
        val pid = "p" + (System.currentTimeMillis() % 100_000_000) + "-" + (++seq)
        val out = JSONObject().put("pid", pid).put("format", m.format).put("codec", m.codec).put("rate", m.rate).put("ch", m.ch)
            .put("mime", m.mime).put("content_type", contentType ?: JSONObject.NULL).put("in_bytes", plan.inBytes)
            .put("payload_bytes", m.bytes).put("chunks", m.n).put("chunk_bytes", m.cb).put("crc", m.crc)
            .put("dur_ms", m.durMs()).put("notes", JSONArray(plan.notes))
        val t0 = System.currentTimeMillis()
        val begin = JSONObject().put("cmd", "play_begin").put("pid", pid).put("format", m.format).put("codec", m.codec)
            .put("rate", m.rate).put("ch", m.ch).put("mime", m.mime).put("ext", m.ext).put("n", m.n).put("cb", m.cb).put("cs", m.cs)
            .put("samples", m.samples).put("bytes", m.bytes).put("crc", m.crc).put("usage", o.usage).put("ack_every", o.ackEvery)
        o.volume?.let { begin.put("volume", it) }
        if (o.queue) begin.put("queue", true)
        out.put("queue", o.queue)
        val probe = if (o.enc == "b64") null else byteArrayOf(1, 2, 3, 4)
        val br = ear.sendAndWait(begin, 4000, bin = probe)
        val bg = br.optJSONObject("glass_reply")
        out.put("begin", br)
        if (bg == null) return fail(out, "NO_BEGIN_ACK", "眼镜没回 play_begin（下行不通 / 小程序是 0.1.0 旧版没有 play：先 ear install）")
        out.put("queue_ok", bg.optBoolean("queue_ok", false))     // 0.7.5：眼镜 GlassEar ≥ 0.5.4 才回 true
        if (!bg.optBoolean("ok")) return fail(out, "BEGIN_REJECTED", "眼镜拒绝：${bg.optString("err")}")
        if (probe != null) binOk = bg.optBoolean("bin_ok")
        val enc = when (o.enc) { "bin" -> "bin"; "b64" -> "b64"; else -> if (bg.optBoolean("bin_ok")) "bin" else "b64" }
        out.put("enc", enc).put("bin_probe_ok", bg.opt("bin_ok") ?: JSONObject.NULL)
        AppState.log("ear", "play $pid：${m.format}/${m.codec} ${m.rate}Hz×${m.ch} ${m.bytes} 字节 → ${m.n} 块（≤${m.cb}B），下行二进制探针 ${bg.opt("bin_ok")} → 用 $enc")

        // 发块
        ear.playProg.reset(pid)
        val st = Stats()
        sendChunks(pid, plan.chunks, (0 until m.n).toList(), enc, o, st, true)
        val tChunks = System.currentTimeMillis()

        // 收尾 + 补发；最后一轮 final=true（眼镜缺块补静音照样播）
        val doneKey = "play:$pid"
        val doneWait = ear.expect(doneKey)
        var endReply: JSONObject? = null
        var rounds = 0
        val retries = o.retries.coerceIn(0, 10)
        for (round in 0..retries) {
            rounds = round + 1
            val fin = round == retries
            val er = ear.sendAndWait(JSONObject().put("cmd", "play_end").put("pid", pid).put("n", m.n).put("final", fin), 6000)
            val g = er.optJSONObject("glass_reply")
            if (g == null) {
                if (fin) break
                continue
            }
            endReply = g
            if (g.optString("state") == "missing") {
                val miss = g.optJSONArray("missing") ?: JSONArray()
                val idx = (0 until miss.length()).map { miss.optInt(it) }.filter { it in 0 until m.n }
                st.resent += idx.size
                AppState.log("ear", "play $pid 第 ${round + 1} 轮：眼镜缺 ${g.optInt("missing_total", idx.size)} 块，补发 ${idx.size} 块")
                sendChunks(pid, plan.chunks, idx, enc, o, st, false)
                continue
            }
            break
        }
        val tEnd = System.currentTimeMillis()
        val xfer = tEnd - t0
        out.put("sent", st.sent).put("send_fail", st.fail).put("resent", st.resent).put("stalls", st.stalls).put("end_rounds", rounds)
            .put("transfer_ms", xfer).put("chunks_ms", tChunks - t0)
            .put("kbps", if (xfer > 0) Math.round(m.bytes * 8.0 / xfer) else 0)
            .put("prog_updates", ear.playProg.updates).put("glass_got", ear.playProg.got).put("glass_nobin", ear.playProg.nobin)
            .put("end", endReply ?: JSONObject.NULL)
        if (endReply == null) {
            ear.awaitEvent(doneKey, doneWait, 0)
            return fail(out, "NO_END_ACK", "眼镜没回 play_end（${rounds} 轮）")
        }
        val playing = endReply.optString("state") == "playing"
        out.put("ok", playing).put("code", if (playing) "PLAYING" else "PLAY_FAILED")
            .put("lost", endReply.optInt("lost", -1)).put("crc_ok", endReply.opt("crc_ok") ?: JSONObject.NULL)
            .put("route", endReply.opt("route") ?: JSONObject.NULL)
            .put("queued", endReply.optBoolean("queued", false)).put("ahead_ms", endReply.optLong("ahead_ms", 0)).put("ahead_n", endReply.optInt("ahead_n", 0))
        if (!playing) out.put("message", endReply.optString("err"))
        if (playing && o.wait == "done") {
            // 排在后面的段要等前面放完才开始：默认等的时长加上 ahead_ms
            val ms = if (o.waitMs > 0) o.waitMs else (m.durMs().coerceAtLeast(0) + endReply.optLong("ahead_ms", 0).coerceAtLeast(0) + 10_000)
            val d = ear.awaitEvent(doneKey, doneWait, ms)
            out.put("play_state", d ?: JSONObject.NULL)
            if (d == null) out.put("note", "${ms}ms 内没等到 play_state done（看 /ear/status 的 last_play_state）")
            else if (d.optString("state") != "done") out.put("ok", false).put("code", "PLAY_" + d.optString("state").uppercase()).put("message", d.optString("err"))
        } else ear.awaitEvent(doneKey, doneWait, 0)
        ear.lastPlayResult = JSONObject(out.toString()).apply { remove("begin") }
        AppState.log("ear", "play $pid → ${out.optString("code")} 传输 ${xfer}ms（${out.optLong("kbps")} kbps）补发 ${st.resent} 丢 ${out.opt("lost")} CRC ${out.opt("crc_ok")}" +
            (if (o.queue) " 排队 queue_ok=${out.opt("queue_ok")} 前面 ${out.optInt("ahead_n")} 段 ${out.optLong("ahead_ms")}ms" else ""))
        return out
    }

    private class Stats { var sent = 0; var fail = 0; var resent = 0; var stalls = 0 }

    private fun sendChunks(pid: String, chunks: List<ByteArray>, idx: List<Int>, enc: String, o: Opts, st: Stats, windowed: Boolean) {
        val window = o.window.coerceIn(1, 1000)
        var flow = windowed
        for ((k, i) in idx.withIndex()) {
            if (flow && k >= window) {
                // 已发 k 块，眼镜确认数要追到 k - window + 1 才继续
                if (!ear.playProg.awaitGot(k - window + 1, o.stallMs)) {
                    st.stalls++
                    if (st.stalls >= 3) {
                        flow = false   // 一直收不到进度回执（上行忙 / 旧版小程序），不再等，直接发
                        AppState.log("ear", "play $pid：连续 ${st.stalls} 次等不到 play_prog，关掉流控直接发")
                    }
                }
            }
            val j = JSONObject().put("cmd", "play_chunk").put("pid", pid).put("i", i)
            val data = chunks[i]
            if (enc == "b64") j.put("b64", AudioProto.b64(data))
            var r = ear.send(j, bin = if (enc == "bin") data else null, quiet = true)
            if (!r.optBoolean("ok")) {
                Thread.sleep(50)
                r = ear.send(j, bin = if (enc == "bin") data else null, quiet = true)
            }
            if (r.optBoolean("ok")) st.sent++ else st.fail++
            if (o.gapMs > 0) Thread.sleep(o.gapMs)
        }
    }

    private fun fail(out: JSONObject, code: String, msg: String): JSONObject {
        out.put("ok", false).put("code", code).put("message", msg)
        ear.lastPlayResult = JSONObject(out.toString()).apply { remove("begin") }
        AppState.log("ear", "play ${out.optString("pid")} 失败 $code：$msg")
        return out
    }
}
