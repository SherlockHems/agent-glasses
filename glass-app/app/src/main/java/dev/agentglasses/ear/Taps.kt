package dev.agentglasses.ear

import java.util.concurrent.CopyOnWriteArrayList

/**
 * 声音旁路。第一视角录像从这里拿 PCM，不改 Ear / Voice 本体。
 * 回调在采集 / 播放线程里同步调用：必须很快返回（拷一份丢进自己的队列），不许阻塞、不许抛异常（抛了也会被吞掉）。
 * 没人登记时几乎零开销（先判空）。
 */
object Taps {
    /** 麦克风：pcm16 单声道小端，前 len 字节有效；rate 采样率；tMs = 这一块攒满进队列时的 System.currentTimeMillis()（≈ 块尾时刻）。 */
    fun interface Mic { fun onMic(pcm: ByteArray, len: Int, rate: Int, tMs: Long) }

    /** 播放：刚写进 AudioTrack 的 pcm16（ch 声道交错）pcm[off, off+len)；rate 采样率；tMs = 写入时刻。
     *  注意写入早于真正出声，大约差一个 AudioTrack 缓冲（几百毫秒内），要精确出声时刻自己按 AudioTrack 缓冲估。 */
    fun interface Play { fun onPlay(pcm: ByteArray, off: Int, len: Int, rate: Int, ch: Int, tMs: Long) }

    val mic = CopyOnWriteArrayList<Mic>()
    val play = CopyOnWriteArrayList<Play>()

    fun mic(pcm: ByteArray, len: Int, rate: Int, tMs: Long) {
        if (mic.isEmpty()) return
        for (l in mic) try { l.onMic(pcm, len, rate, tMs) } catch (_: Throwable) {}
    }

    fun play(pcm: ByteArray, off: Int, len: Int, rate: Int, ch: Int) {
        if (play.isEmpty()) return
        val t = System.currentTimeMillis()
        for (l in play) try { l.onPlay(pcm, off, len, rate, ch, t) } catch (_: Throwable) {}
    }
}
