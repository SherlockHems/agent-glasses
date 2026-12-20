package dev.agentglasses.ear

import android.graphics.SurfaceTexture
import android.media.MediaCodec
import android.media.MediaCodecInfo
import android.media.MediaCodecList
import android.media.MediaFormat
import android.media.MediaMuxer
import android.opengl.EGL14
import android.opengl.EGLConfig
import android.opengl.EGLContext
import android.opengl.EGLDisplay
import android.opengl.EGLExt
import android.opengl.EGLSurface
import android.opengl.GLES11Ext
import android.opengl.GLES20
import android.opengl.Matrix
import android.os.Bundle
import android.os.Handler
import android.os.HandlerThread
import android.os.SystemClock
import android.util.Log
import android.view.Surface
import java.io.File
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.nio.FloatBuffer
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

/**
 * 第一视角录像：视频编码两件套。
 *  - [SegEncoder]：H.264 硬编（Surface 输入）+ 每段一个 MediaMuxer；到段长后要一个关键帧，在关键帧处换文件。
 *    App 被杀 / 没电时只有正在写的那段没收尾（没有 moov 播不了），前面的段都是完整 mp4。
 *  - [CamGl]：相机帧 → SurfaceTexture（OES 纹理）→ GL 转正 → 编码器输入 Surface。转正在像素上做（落盘就是竖图），
 *    时间戳用相机的（换算到 elapsedRealtimeNanos）写进 eglPresentationTimeANDROID。
 */
class SegInfo(val kind: String, val seg: Int, val file: File) {
    @Volatile var startNs = -1L
    @Volatile var endNs = -1L
    @Volatile var frames = 0
    @Volatile var bytes = 0L
    @Volatile var closed = false
}

class SegEncoder(
    val kind: String, val w: Int, val h: Int, val fps: Int, val kbps: Int,
    private val segNs: Long, private val dir: File, private val orientHint: Int,
    /** 编码输出时间戳（微秒，输入 Surface 的时基）→ elapsedRealtimeNanos */
    private val toElapsedNs: (Long) -> Long,
    private val onSeg: (SegInfo, Boolean) -> Unit,
    private val onErr: (String) -> Unit,
) {
    private val ht = HandlerThread("rec-enc-$kind").apply { start() }
    private val hd = Handler(ht.looper)
    private var codec: MediaCodec? = null
    lateinit var inputSurface: Surface; private set
    private var fmt: MediaFormat? = null
    private var muxer: MediaMuxer? = null
    private var track = -1
    private var cur: SegInfo? = null
    private var segIdx = 0
    private var segFirstPtsUs = -1L
    private var syncAsked = false
    private val eos = CountDownLatch(1)
    @Volatile var frames = 0L; private set
    @Volatile var bytes = 0L; private set
    @Volatile var codecName = ""; private set
    @Volatile var segNow = -1; private set
    @Volatile private var stopped = false

    companion object {
        /** 有没有能编这个尺寸的 H.264 编码器（按宽高对齐 / 支持范围查）。 */
        fun supports(w: Int, h: Int): Boolean = runCatching {
            MediaCodecList(MediaCodecList.REGULAR_CODECS).codecInfos.any { ci ->
                ci.isEncoder && ci.supportedTypes.any { it.equals("video/avc", true) } &&
                    ci.getCapabilitiesForType("video/avc").videoCapabilities?.isSizeSupported(w, h) == true
            }
        }.getOrDefault(false)

        fun encoderJson(): org.json.JSONObject {
            val o = org.json.JSONObject()
            runCatching {
                for (ci in MediaCodecList(MediaCodecList.REGULAR_CODECS).codecInfos) {
                    if (!ci.isEncoder || ci.supportedTypes.none { it.equals("video/avc", true) }) continue
                    val vc = ci.getCapabilitiesForType("video/avc").videoCapabilities ?: continue
                    o.put(ci.name, org.json.JSONObject().put("w", vc.supportedWidths.toString()).put("h", vc.supportedHeights.toString())
                        .put("wa", vc.widthAlignment).put("ha", vc.heightAlignment).put("hw", if (android.os.Build.VERSION.SDK_INT >= 29) ci.isHardwareAccelerated else null)
                        .put("720x1280", vc.isSizeSupported(720, 1280)).put("480x380", vc.isSizeSupported(480, 380)))
                }
            }
            return o
        }
    }

    fun start() {
        val mf = MediaFormat.createVideoFormat(MediaFormat.MIMETYPE_VIDEO_AVC, w, h).apply {
            setInteger(MediaFormat.KEY_COLOR_FORMAT, MediaCodecInfo.CodecCapabilities.COLOR_FormatSurface)
            setInteger(MediaFormat.KEY_BIT_RATE, kbps * 1000)
            setInteger(MediaFormat.KEY_FRAME_RATE, fps)
            setInteger(MediaFormat.KEY_I_FRAME_INTERVAL, 1)
        }
        val name = runCatching { MediaCodecList(MediaCodecList.REGULAR_CODECS).findEncoderForFormat(mf) }.getOrNull()
        val c = if (name != null) MediaCodec.createByCodecName(name) else MediaCodec.createEncoderByType(MediaFormat.MIMETYPE_VIDEO_AVC)
        codecName = c.name
        c.setCallback(cb, hd)
        c.configure(mf, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE)
        inputSurface = c.createInputSurface()
        c.start()
        codec = c
    }

    private val cb = object : MediaCodec.Callback() {
        override fun onInputBufferAvailable(c: MediaCodec, index: Int) {}
        override fun onOutputFormatChanged(c: MediaCodec, format: MediaFormat) { fmt = format }
        override fun onError(c: MediaCodec, e: MediaCodec.CodecException) {
            onErr("$kind 编码器出错 ${e.diagnosticInfo} transient=${e.isTransient}")
        }
        override fun onOutputBufferAvailable(c: MediaCodec, index: Int, info: MediaCodec.BufferInfo) {
            try {
                val buf = c.getOutputBuffer(index)
                val config = info.flags and MediaCodec.BUFFER_FLAG_CODEC_CONFIG != 0
                if (!config && info.size > 0 && buf != null) write(buf, info)
            } catch (t: Throwable) {
                onErr("$kind 写段异常 ${t.javaClass.simpleName}: ${t.message}")
            } finally {
                runCatching { c.releaseOutputBuffer(index, false) }
            }
            if (info.flags and MediaCodec.BUFFER_FLAG_END_OF_STREAM != 0) { closeSeg(); eos.countDown() }
        }
    }

    private fun write(buf: ByteBuffer, info: MediaCodec.BufferInfo) {
        val key = info.flags and MediaCodec.BUFFER_FLAG_KEY_FRAME != 0
        val pts = info.presentationTimeUs
        if (cur != null && pts - segFirstPtsUs >= segNs / 1000) {
            if (key) closeSeg()
            else if (!syncAsked) {
                syncAsked = true
                runCatching { codec?.setParameters(Bundle().apply { putInt(MediaCodec.PARAMETER_KEY_REQUEST_SYNC_FRAME, 0) }) }
            }
        }
        val s = cur ?: openSeg(pts) ?: return
        val m = muxer ?: return
        val bi = MediaCodec.BufferInfo()
        bi.set(info.offset, info.size, pts - segFirstPtsUs, info.flags and MediaCodec.BUFFER_FLAG_END_OF_STREAM.inv())
        buf.position(info.offset); buf.limit(info.offset + info.size)
        m.writeSampleData(track, buf, bi)
        s.frames++; s.bytes += info.size; s.endNs = toElapsedNs(pts)
        frames++; bytes += info.size
    }

    private fun openSeg(pts: Long): SegInfo? {
        val f = fmt ?: run { onErr("$kind 还没拿到输出格式就来了数据"); return null }
        val file = File(dir, String.format("%s_%03d.mp4", kind, segIdx))
        val m = MediaMuxer(file.path, MediaMuxer.OutputFormat.MUXER_OUTPUT_MPEG_4)
        if (orientHint != 0) m.setOrientationHint(orientHint)
        track = m.addTrack(f)
        m.start()
        muxer = m
        val s = SegInfo(kind, segIdx, file).apply { startNs = toElapsedNs(pts) }
        cur = s; segNow = segIdx
        segIdx++
        segFirstPtsUs = pts
        syncAsked = false
        onSeg(s, false)
        return s
    }

    private fun closeSeg() {
        val s = cur ?: return
        cur = null
        try { muxer?.stop() } catch (t: Throwable) { onErr("$kind 第 ${s.seg} 段收尾异常 ${t.javaClass.simpleName}: ${t.message}") }
        runCatching { muxer?.release() }
        muxer = null
        s.bytes = s.file.length()
        s.closed = true
        onSeg(s, true)
    }

    /** 收尾：发 EOS，等编码器把剩下的帧吐完，关当前段。 */
    fun stop(waitMs: Long = 3000) {
        if (stopped) return
        stopped = true
        val c = codec
        if (c != null) {
            hd.post { runCatching { c.signalEndOfInputStream() }.onFailure { eos.countDown() } }
            if (!eos.await(waitMs, TimeUnit.MILLISECONDS)) Log.w(TAG, "rec $kind：${waitMs}ms 没等到 EOS，强制收尾")
            val l = CountDownLatch(1)
            hd.post { try { closeSeg(); runCatching { c.stop() }; runCatching { c.release() } } finally { l.countDown() } }
            l.await(2000, TimeUnit.MILLISECONDS)
        }
        runCatching { inputSurface.release() }
        ht.quitSafely()
    }
}

/** 相机帧 → GL 转正 → 编码器。全部在自己的线程上。 */
class CamGl(
    private val encSurface: Surface, private val outW: Int, private val outH: Int,
    val srcW: Int, val srcH: Int, private val rot: Int, private val maxFps: Int,
    /** 相机时间戳 → elapsedRealtimeNanos */
    private val camTsToElapsed: (Long) -> Long,
) {
    private val ht = HandlerThread("rec-gl").apply { start() }
    private val h = Handler(ht.looper)
    private var dpy: EGLDisplay = EGL14.EGL_NO_DISPLAY
    private var ctx: EGLContext = EGL14.EGL_NO_CONTEXT
    private var surf: EGLSurface = EGL14.EGL_NO_SURFACE
    private var prog = 0
    private var tex = 0
    private var st: SurfaceTexture? = null
    @Volatile var camSurface: Surface? = null; private set
    private val tm = FloatArray(16)
    private val mvpRot = FloatArray(16)
    private val mvpId = FloatArray(16)
    /** SurfaceTexture 变换矩阵自带 90/270 度旋转（= 相机框架已按传感器朝向转好） */
    @Volatile var stRotated: Boolean? = null; private set
    private lateinit var vb: FloatBuffer
    private lateinit var tb: FloatBuffer
    @Volatile var frames = 0L; private set
    @Volatile var dropped = 0L; private set
    @Volatile var firstNs = 0L; private set
    @Volatile var lastNs = 0L; private set
    @Volatile var lastRxElapsed = 0L; private set
    private var lastEncNs = 0L
    @Volatile var err: String? = null; private set
    @Volatile private var dead = false

    /** 建 EGL / 纹理 / SurfaceTexture。返回 null = 成功，否则错误。 */
    fun start(): String? {
        val l = CountDownLatch(1)
        h.post { try { init() } catch (t: Throwable) { err = "GL 初始化 ${t.javaClass.simpleName}: ${t.message}"; Log.e(TAG, "rec gl init", t) } finally { l.countDown() } }
        l.await(3000, TimeUnit.MILLISECONDS)
        return err ?: if (camSurface == null) "GL 初始化超时" else null
    }

    private fun init() {
        dpy = EGL14.eglGetDisplay(EGL14.EGL_DEFAULT_DISPLAY)
        val ver = IntArray(2)
        check(EGL14.eglInitialize(dpy, ver, 0, ver, 1)) { "eglInitialize" }
        val attrs = intArrayOf(EGL14.EGL_RED_SIZE, 8, EGL14.EGL_GREEN_SIZE, 8, EGL14.EGL_BLUE_SIZE, 8,
            EGL14.EGL_RENDERABLE_TYPE, EGL14.EGL_OPENGL_ES2_BIT, 0x3142 /* EGL_RECORDABLE_ANDROID */, 1, EGL14.EGL_NONE)
        val cfgs = arrayOfNulls<EGLConfig>(1); val n = IntArray(1)
        check(EGL14.eglChooseConfig(dpy, attrs, 0, cfgs, 0, 1, n, 0) && n[0] > 0) { "eglChooseConfig" }
        ctx = EGL14.eglCreateContext(dpy, cfgs[0], EGL14.EGL_NO_CONTEXT, intArrayOf(EGL14.EGL_CONTEXT_CLIENT_VERSION, 2, EGL14.EGL_NONE), 0)
        check(ctx != EGL14.EGL_NO_CONTEXT) { "eglCreateContext" }
        surf = EGL14.eglCreateWindowSurface(dpy, cfgs[0], encSurface, intArrayOf(EGL14.EGL_NONE), 0)
        check(surf != EGL14.EGL_NO_SURFACE) { "eglCreateWindowSurface" }
        check(EGL14.eglMakeCurrent(dpy, surf, surf, ctx)) { "eglMakeCurrent" }
        prog = program(
            "uniform mat4 uMVP; uniform mat4 uTex; attribute vec4 aPos; attribute vec4 aTex; varying vec2 vTex;\n" +
                "void main(){ gl_Position = uMVP * aPos; vTex = (uTex * aTex).xy; }",
            "#extension GL_OES_EGL_image_external : require\nprecision mediump float; varying vec2 vTex; uniform samplerExternalOES sTex;\n" +
                "void main(){ gl_FragColor = texture2D(sTex, vTex); }")
        val t = IntArray(1); GLES20.glGenTextures(1, t, 0); tex = t[0]
        GLES20.glBindTexture(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, tex)
        GLES20.glTexParameteri(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, GLES20.GL_TEXTURE_MIN_FILTER, GLES20.GL_LINEAR)
        GLES20.glTexParameteri(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, GLES20.GL_TEXTURE_MAG_FILTER, GLES20.GL_LINEAR)
        GLES20.glTexParameteri(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, GLES20.GL_TEXTURE_WRAP_S, GLES20.GL_CLAMP_TO_EDGE)
        GLES20.glTexParameteri(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, GLES20.GL_TEXTURE_WRAP_T, GLES20.GL_CLAMP_TO_EDGE)
        vb = fb(floatArrayOf(-1f, -1f, 1f, -1f, -1f, 1f, 1f, 1f))
        tb = fb(floatArrayOf(0f, 0f, 1f, 0f, 0f, 1f, 1f, 1f))
        // 顺时针转 rot 度 = 绕 z 轴转 -rot 度（NDC y 朝上）。相机框架给 SurfaceTexture 输出带了按传感器朝向的旋转时
        // （变换矩阵左上 2×2 是 90/270 度那种），那就已经转正了，几何上不再转（实测 Rokid 眼镜属于这种）
        Matrix.setRotateM(mvpRot, 0, -rot.toFloat(), 0f, 0f, 1f)
        Matrix.setIdentityM(mvpId, 0)
        val s = SurfaceTexture(tex)
        s.setDefaultBufferSize(srcW, srcH)
        s.setOnFrameAvailableListener({ onFrame() }, h)
        st = s
        camSurface = Surface(s)
    }

    private fun fb(a: FloatArray): FloatBuffer = ByteBuffer.allocateDirect(a.size * 4).order(ByteOrder.nativeOrder()).asFloatBuffer().apply { put(a); position(0) }

    private fun shader(type: Int, src: String): Int {
        val s = GLES20.glCreateShader(type)
        GLES20.glShaderSource(s, src); GLES20.glCompileShader(s)
        val ok = IntArray(1); GLES20.glGetShaderiv(s, GLES20.GL_COMPILE_STATUS, ok, 0)
        check(ok[0] != 0) { "shader: " + GLES20.glGetShaderInfoLog(s) }
        return s
    }

    private fun program(vs: String, fs: String): Int {
        val p = GLES20.glCreateProgram()
        GLES20.glAttachShader(p, shader(GLES20.GL_VERTEX_SHADER, vs))
        GLES20.glAttachShader(p, shader(GLES20.GL_FRAGMENT_SHADER, fs))
        GLES20.glLinkProgram(p)
        val ok = IntArray(1); GLES20.glGetProgramiv(p, GLES20.GL_LINK_STATUS, ok, 0)
        check(ok[0] != 0) { "link: " + GLES20.glGetProgramInfoLog(p) }
        return p
    }

    /** 每帧 GL 处理耗时（updateTexImage → swap，毫秒）：录像卡帧时看是不是 GL 这头拖慢了相机 */
    @Volatile var procMsSum = 0.0; private set
    @Volatile var procMsMax = 0.0; private set

    private fun onFrame() {
        val s = st ?: return
        if (dead) return
        val p0 = System.nanoTime()
        try {
            s.updateTexImage()
            val raw = s.timestamp
            val ns = if (raw > 0) camTsToElapsed(raw) else SystemClock.elapsedRealtimeNanos()
            lastRxElapsed = SystemClock.elapsedRealtime()
            // 相机比目标帧率快就丢（留 20% 余量）
            if (lastEncNs > 0 && ns - lastEncNs < 800_000_000L / maxFps) { dropped++; return }
            if (lastEncNs > 0 && ns <= lastEncNs) { dropped++; return }
            lastEncNs = ns
            s.getTransformMatrix(tm)
            val stRot = Math.abs(tm[0]) < 0.5f && Math.abs(tm[1]) > 0.5f
            if (stRotated == null) stRotated = stRot
            val mvp = if (stRot) mvpId else mvpRot
            GLES20.glViewport(0, 0, outW, outH)
            GLES20.glClearColor(0f, 0f, 0f, 1f)
            GLES20.glClear(GLES20.GL_COLOR_BUFFER_BIT)
            GLES20.glUseProgram(prog)
            GLES20.glActiveTexture(GLES20.GL_TEXTURE0)
            GLES20.glBindTexture(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, tex)
            GLES20.glUniformMatrix4fv(GLES20.glGetUniformLocation(prog, "uMVP"), 1, false, mvp, 0)
            GLES20.glUniformMatrix4fv(GLES20.glGetUniformLocation(prog, "uTex"), 1, false, tm, 0)
            val ap = GLES20.glGetAttribLocation(prog, "aPos"); val at = GLES20.glGetAttribLocation(prog, "aTex")
            GLES20.glEnableVertexAttribArray(ap); GLES20.glVertexAttribPointer(ap, 2, GLES20.GL_FLOAT, false, 0, vb)
            GLES20.glEnableVertexAttribArray(at); GLES20.glVertexAttribPointer(at, 2, GLES20.GL_FLOAT, false, 0, tb)
            GLES20.glDrawArrays(GLES20.GL_TRIANGLE_STRIP, 0, 4)
            EGLExt.eglPresentationTimeANDROID(dpy, surf, ns)
            EGL14.eglSwapBuffers(dpy, surf)
            if (firstNs == 0L) firstNs = ns
            lastNs = ns
            frames++
            val pm = (System.nanoTime() - p0) / 1e6
            procMsSum += pm; if (pm > procMsMax) procMsMax = pm
        } catch (t: Throwable) {
            if (err == null) err = "GL 画帧 ${t.javaClass.simpleName}: ${t.message}"
            Log.e(TAG, "rec gl frame", t)
        }
    }

    fun stop() {
        dead = true
        val l = CountDownLatch(1)
        h.post {
            try {
                runCatching { st?.setOnFrameAvailableListener(null) }
                runCatching { camSurface?.release() }
                runCatching { st?.release() }
                if (dpy != EGL14.EGL_NO_DISPLAY) {
                    EGL14.eglMakeCurrent(dpy, EGL14.EGL_NO_SURFACE, EGL14.EGL_NO_SURFACE, EGL14.EGL_NO_CONTEXT)
                    if (surf != EGL14.EGL_NO_SURFACE) EGL14.eglDestroySurface(dpy, surf)
                    if (ctx != EGL14.EGL_NO_CONTEXT) EGL14.eglDestroyContext(dpy, ctx)
                    EGL14.eglReleaseThread()   // 不调 eglTerminate：默认 display 和界面渲染（HWUI）共用
                }
            } catch (_: Throwable) {} finally { l.countDown() }
        }
        l.await(2000, TimeUnit.MILLISECONDS)
        ht.quitSafely()
    }
}
