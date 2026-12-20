package dev.agentglasses.proto

/**
 * 0.5.4 眼镜端排队播放的纯逻辑（没有 Android 依赖；手机工程的单元测试直接测这份，同 AudioProto / CamProto）。
 *
 * 背景：大脑边合成语音边推，一句话切成几段、每段一次 /ear/play。0.5.3 的 play_begin 第一件事是
 * 「停掉正在放的」，所以每段都被下一段掐掉，只剩每句最后一段放全，听起来说两个字就停顿。
 * 0.5.4：play_begin 带 queue=true 时不停，收齐的段按到达顺序接着放；PCM 同采样率 / 声道 / 用途就在同一个 AudioTrack 上连续写，
 * 段与段之间没有「关掉播放器再开一个」的空隙。
 *
 * 本类只管「一个 AudioTrack 上接连写了几段，播放头走到哪 = 哪段开始了、哪段放完了」：
 *  - add(pid, frames)：这段接在已计划的内容后面，起点 = 目前计划的总帧数
 *  - poll(head, written)：播放头（已放出的帧数）和已写入的帧数 → 按段的顺序吐出 start / done 事件（同一段先 start 后 done，
 *    前一段的 done 一定在后一段的 start 前面）。start 的条件：播放头到了这段起点，且这段至少写进去了一点（没数据不算开始）
 *  - remainFrames(head)：还没放完的帧数（已计划的 − 播放头），算「前面还要放多久」
 * 多线程：播放线程写、别的线程（回执 / 心跳）读 remain / unfinished，方法都加了锁。
 */
class PlayTimeline {
    class Mark(val pid: String, val frames: Long, val startFrame: Long) {
        val endFrame: Long get() = startFrame + frames
        var started = false
        var done = false
    }

    class Event(val kind: String, val mark: Mark) {
        val pid: String get() = mark.pid
        override fun toString() = "$kind:$pid"
    }

    private val marks = ArrayList<Mark>()

    /** 已计划（加进来）的总帧数。 */
    @get:Synchronized
    var planned = 0L
        private set

    @Synchronized
    fun add(pid: String, frames: Long): Mark {
        val m = Mark(pid, frames.coerceAtLeast(0), planned)
        planned += m.frames
        marks += m
        return m
    }

    @Synchronized
    fun poll(head: Long, written: Long): List<Event> {
        val out = ArrayList<Event>()
        for (m in marks) {
            if (!m.started && head >= m.startFrame && (written > m.startFrame || (m.frames == 0L && written >= m.startFrame))) {
                m.started = true
                out += Event("start", m)
            }
            if (m.started && !m.done && head >= m.endFrame) {
                m.done = true
                out += Event("done", m)
            }
            if (!m.started) break          // 后面的段起点更晚，这一段没开始它们也不会开始
        }
        marks.removeAll { it.done }
        return out
    }

    /** 还没放完的段数（含还没开始的）。 */
    @Synchronized
    fun unfinished(): Int = marks.size

    @Synchronized
    fun unfinishedPids(): List<String> = marks.map { it.pid }

    @Synchronized
    fun remainFrames(head: Long): Long = (planned - head).coerceAtLeast(0)

    /** 停 / 出错时：把没放完的段全拿走（调用方逐段报 stopped / error）。 */
    @Synchronized
    fun drainUnfinished(): List<Mark> {
        val l = ArrayList(marks)
        marks.clear()
        return l
    }
}
