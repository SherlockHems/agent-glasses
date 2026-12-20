package dev.agentglasses.phone

import com.rokid.cxr.session.AiInterceptMode
import fi.iki.elonen.NanoHTTPD
import org.json.JSONArray
import org.json.JSONObject
import java.io.ByteArrayInputStream
import java.io.InputStream
import java.net.Socket

/**
 * 端口 8765。Mac 端用 `adb forward tcp:8765 tcp:8765` 走数据线访问（回环，不要口令）。
 * 0.5.2 起 bindHost=null 时对外监听（出门经 Tailscale 访问），非回环请求按 [RemoteAccess.check] 分级放行：
 * 只认 Tailscale 网段 100.64.0.0/10 + 请求头 X-Glass-Token，其余 403。bindHost="127.0.0.1" = 老行为（只监听回环）。
 * 每个请求在 NanoHTTPD 自己的线程里跑，可以阻塞等待（拍照最多 15 秒）。
 */
class GlassHttp(private val svc: GlassService, bindHost: String? = null) : NanoHTTPD(bindHost, HTTP_PORT) {

    companion object {
        /** 当前连接落在手机哪个地址上（ClientHandler 线程里设；serve 在同一线程里读）。 */
        private val localAddr = ThreadLocal<String?>()
        /** 当前请求来自非回环（Tailscale）：记出流量字节数。 */
        private val remoteReq = ThreadLocal<Boolean>()
    }

    /** 包一层 ClientHandler：记下这条连接的本地地址，给放行判断用（确认连接落在 Tailscale 地址上）。 */
    override fun createClientHandler(finalAccept: Socket, inputStream: InputStream): ClientHandler =
        LocalAwareHandler(inputStream, finalAccept)

    private inner class LocalAwareHandler(ins: InputStream, private val sock: Socket) : ClientHandler(ins, sock) {
        override fun run() {
            localAddr.set(runCatching { sock.localAddress?.hostAddress }.getOrNull())
            try { super.run() } finally { localAddr.remove() }
        }
    }

    /** 0.5.2 opus 压缩：每路声音一个持续编码状态（块边界无缝）。 */
    private val opusEar = OpusStream("ear")
    private val opusOwner = OpusStream("owner")
    fun opusStatsJson(): JSONObject = JSONObject().put("ear", opusEar.statsJson()).put("owner", opusOwner.statsJson())

    private val routes = JSONArray(
        listOf(
            "GET  /status[?lite=1]   lite=1：精简版（会话 / 眼镜心跳 glass_dev / remote 摘要），出门轮询用",
            "GET  /remote   只许数据线（回环）：{token, ts_ips, port, listening}，Mac 插线时取口令和 Tailscale 地址",
            "POST /ear/relaunch[?how=auto|start|session|install&wait_ms=15000]   重新拉起眼镜端小程序 GlassEar（心跳停了用；auto = openApp → 重建会话 → 重装冷启动），成功后恢复录音和镜片文字；回 how_used、tried",
            "POST /view            body=原始 JSON，原样传 customViewUpdate  [?wait_ms=1500]",
            "POST /text?mode=patch|patch1|full|reopen  body={\"text\":..,\"size\":..,\"color\":..} 或 {\"fast\":..,\"slow\":..}（app 模式两区；view 模式拼一页） 或 {\"roll\":{seq,lines,cur,done,max_lines,size_sp,dim_color,color,note,note_color,note_size_sp,note_tag,deep}}（0.6.0 KTV 跟读滚动提词 roll；0.7.0 roll deep：三层 note_tag / deep；原样转眼镜，回 roll_seq/fast_px/content_w；roll:null = 清屏；wait_ms=0 不等回执）",
            "POST /page?seq=&x=&y=&w=&h=&key=0|1[&wait_ms=2500]  body=PNG（亮度图，480×380 画布上的一块；key=1 = 整屏）  0.8.0 自定义页，盖在 HUD 上面；?off=1 撤下。回包 page_ok",
            "POST /hud[?wait_ms=1500]  body={\"hud\":{skin,mode,status,gauge,tags,caption,see,radar,tele,boot}}  0.7.0 界面元素（眼镜 GlassEar ≥ 0.5.0），按字段合并：给了覆盖、null 清掉、没给保持；{\"hud\":null} = 全清回 plain；回 hud_ok、skin；GET 看手机记的整份状态",
            "POST /photo?w=1920&h=1080&q=80[&timeout_ms=15000]  -> image/jpeg（0.7.4：眼镜连续取帧开着时照拍但记警告、回头 X-Cam-On: 1 —— 系统拍照会把眼镜相机抢走约 30 秒）",
            "POST /ear/cam?on=1&owner=walk[&fps=1&w=640&h=480&q=60&thr=0.15&keep_s=5&kbps=200&rot=auto&lease_s=60&hi_ready=0&hi_w=1920&hi_h=1080&hi_q=80&wait_ms=2500]   0.7.4 眼镜连续取帧（GlassEar ≥ 0.5.3，只在眼镜界面前台时开相机）：按 owner 引用计数，on=0&owner=walk 释放，owner=* 全部释放，全部释放才关相机；kick=1 下一帧立刻传；不给 on = 只改参数；参数冲突按「要求高的说了算」合并；lease_s 内没碰（/ear/cam 或 /ear/frame?owner=）自动释放；眼镜太老回 code=GLASS_UNSUPPORTED；回 cam（眼镜状态 + 持有者 + 拼帧统计）",
            "GET  /ear/cam   0.7.4 连续取帧状态：glass_state（off / paused_bg / no_perm / starting / running / waiting_retry）、glass_reason、glass（眼镜整份：已传帧数、重试、跳过原因、hires…）、holders、frames（手机拼帧统计）",
            "GET  /ear/frame?after=<seq>&wait_ms=3000[&owner=walk&epoch=…]   0.7.4 最新一帧 JPEG（比 after 新才回，没有就长轮询等，最多 25000；等不到回 204）；头 X-Frame-Seq / X-Frame-Epoch（手机 App 重启会变，变了 after 从头算）/ X-Frame-At（眼镜拍到的毫秒）/ X-Frame-Rx-At / X-Server-Time / X-Frame-Why（first|change|keep|force）/ X-Frame-Diff / X-Frame-W / X-Frame-H / X-Frame-Q / X-Cam-State / X-Cam-Holders",
            "GET  /ear/frame?hires=1[&w=1920&h=1080&q=80&wait_ms=12000&owner=scene]   0.7.4 相机开着时按需拍一张高清（同一相机会话的第二路 JPEG，不放快门声、不弹缩略图；w/h 是传感器方向，转正后是竖图）；回 image/jpeg + X-Hires-Id / X-Frame-W / X-Frame-H / X-Rotated-By / X-Hires-Ms；失败 JSON：CAM_OFF / CAM_NOT_RUNNING / HIRES_BUSY / HIRES_FAILED / GLASS_UNSUPPORTED / TIMEOUT",
            "GET  /location[?max_age_s=30&timeout_ms=4000&geo=1&geo_ms=1500]   0.7.1 手机定位（系统 LocationManager，现成够新的直接回，否则 GPS / 网络谁先到用谁）：{ok,lat,lon,acc_m,age_s,provider,how=last|fresh,waited_ms,speed_mps?,bearing?,addr?,addr_parts?}；失败 ok=false + err（NO_PERMISSION / LOCATION_OFF / NO_PROVIDER / TIMEOUT / ERROR），超时带 stale（手上最近的旧位置）；坐标 WGS-84",
            "GET  /photo/last",
            "POST /photo/cancel[?why=..]   让正在等的 /photo 立刻返回 CANCELED（大脑判定和眼镜系统原生拍照撞车时用）",
            "GET|POST /ear/keepopen[?min=45&now=1]   预防性重开 GlassEar：每 min 分钟发一次 openApp（0 = 关，存手机）；now=1 立刻发一次",
            "POST /audio/start | /audio/stop",
            "GET  /audio/last?seconds=5[&rate=16000&channels=1&format=wav|raw]",
            "GET  /audio/since?pos=N[&max=字节&wait_ms=0&codec=opus&kbps=24]   主人声道（CXR-L 音频流）从绝对字节位置 N 起的 PCM；头 X-Next-Pos/X-Rate/X-Gap；codec=opus 压缩",
            "GET  /events?since=0[&limit=500&wait_ms=0]   wait_ms>0：没有新事件就长轮询等（最多 25000）",
            "GET  /sdklog?since=0[&grep=xxx]",
            "GET  /info",
            "POST /reconnect[?ai=allow|block&wait_ms=10000]  body=可选，新的初始界面 JSON",
            "POST /autoreconnect[?on=0|1][&probe_ms=10000]   自动重连开关（默认开）/ 没戴眼镜时兜底探测间隔；GET 只看状态",
            "POST /mode?type=app|view[&wait_ms=90000&activity=..&pkg=..&apk=0|1]   切会话模式（app=CUSTOM_APP 眼镜小程序）",
            "POST /ear/start?source=MIC[&chunk_ms=100&codec=pcm16|ulaw|adpcm&rate=16000&rk_a=1&rk_b=0&rk_denoise=0&rk_aec=0&rk_bf=0&wait_ms=3000]",
            "POST /ear/stop | /ear/probe | /ear/hello",
            "GET  /ear/status",
            "GET  /ear/last?seconds=20[&format=wav|raw&codec=opus&kbps=24]   眼镜端录音（16bit PCM）；codec=opus 压缩（Opus 包，[2 字节长度][包]…）",
            "GET  /ear/since?pos=N[&max=字节&wait_ms=0&codec=opus&kbps=24]   全场声道（眼镜 MIC，已含增益）从绝对字节位置 N 起的 PCM；pos=-1 从现在起；codec=opus 压缩",
            "POST /ear/say[?wait_ms=4000&wait_done_ms=0]  body={\"text\":..,\"rate\":1.0,\"pitch\":1.0,\"usage\":\"media|assistant\",\"volume\":N}  眼镜 TTS 朗读",
            "POST /ear/play[?rate=24000&channels=1&endian=le|be&codec=pcm16|adpcm|ulaw&chunk=4096&enc=auto|bin|b64&window=16&usage=media&volume=N&wait=end|done]  body=音频（audio/wav | audio/mpeg | audio/L16;rate=24000）   0.7.5 &queue=0|1：1 = 排在眼镜正在放的后面接着放（GlassEar ≥ 0.5.4；回 queue_ok / queued / ahead_ms），0 / 不带 = 老行为（新段掐掉正在放的）",
            "POST /ear/cfg  body={\"gain\":8.0,\"agc\":false,\"agc_target\":-20,\"agc_max\":30,\"hud\":true,\"fast_cols\":12,\"skin\":\"plain|term\",...}（skin = 0.5.0 眼镜皮肤一键切，眼镜记住）",
            "POST /ear/camprobe[?secs=8&w=640&h=480&fmt=yuv|jpeg&camera=ID&fps=N&request_perm=0|1]   0.7.0 眼镜摄像头探针（只测不上线），结果异步：GET /ear/status 的 cam_probe、/events",
            "POST /ear/hush   停朗读 + 停播放；GET|POST /ear/tts[?engine=..]   查 / 重新初始化眼镜 TTS",
            "POST /ear/ping[?names=a,b&apis=link,session]   通道矩阵探测",
            "POST /ear/channel?down=..&api=link|session|link_stream&up=..&uplink=caps|data|b64",
            "POST /ear/cmd[?name=..&api=..&wait_ms=..]  body={\"cmd\":..}  原样发给眼镜小程序",
            "POST /ear/install | /ear/uninstall | /ear/installed   强制重装 / 卸载 / 查询眼镜小程序",
            "POST /brightness?v=0..15 | /volume?v=0..15",
            "POST /ear/rec/start?w=1280&h=720&fps=30&kbps=6000&hud=1&hud_fps=15&seg_s=60&max_min=40&tag=[&hud_kbps=1000&play_latency_ms=60&wake=0]   0.7.6 第一视角录像（GlassEar ≥ 0.5.5，眼镜界面要在前台）：{ok,id,w,h,fps,hud,started_wall_ms,out_w,out_h,rotation_applied}；已在录 code=BUSY；相机打不开 code=CAM；w/h 按传感器方向，落盘转正（竖图）；wake=1 测试用（没人戴时点亮屏幕）",
            "POST /ear/rec/stop   {ok,id,dur_s,bytes,files:[{name,bytes}],stop_reason}；没在录 code=IDLE",
            "GET  /ear/rec/status   {ok,recording,id,dur_s,bytes,seg,free_mb,bat_pct,hud,mic_live,errors,pull_via,pull_kbps,last_pull}",
            "GET  /ear/rec/list   {ok,takes:[{id,dur_s,bytes,files:[{name,bytes}],complete}]}",
            "GET  /ear/rec/file?id=&name=[&via=auto|lan|p2p|ap|link]   文件原样字节流（Content-Length）；支持 Range: bytes=N- / N-M 断点续传（206 + Content-Range）；头 X-Pull-Via（lan / p2p / ap / link）、X-File-Bytes；auto = 上次成功的快路优先，其次眼镜局域网 HTTP → Wi-Fi P2P → 手机本地热点（眼镜连上来）→ 链路分块（慢，约 160 KB/s）",
            "POST /ear/rec/delete?id=   {ok}",
            "POST /ear/rec/p2p_down   立刻拆 Wi-Fi P2P 组 / 关本地热点、眼镜 Wi-Fi 关回原样（平时拉完 60 秒自动拆）",
            "POST /ear/rec/wifi  body {\"on\":true} 打开眼镜 Wi-Fi 连已存的 Wi-Fi，回 lan_url（Mac 同网直接 GET <lan_url>&id=&name=，支持 Range；实测 17 MB/s）；{\"on\":false} 关回去（闲置 10 分钟也会自己关）；{\"ssid\":\"…\",\"pass\":\"…\"} 让眼镜长期连这个 Wi-Fi；{\"off\":true} 断开并删掉",
            "POST /speak[?usage=media|assistant]  body={\"text\":..,\"rate\":1.0,\"pitch\":1.0}  手机 TTS 朗读",
        )
    )

    override fun serve(s: IHTTPSession): Response {
        val uri = s.uri.trimEnd('/').ifEmpty { "/" }
        val m = s.method
        // 0.5.2 分级放行：回环照旧；非回环只认 Tailscale 网段 + 口令
        val ip = s.remoteIpAddress
        val v = RemoteAccess.check(ip, localAddr.get(), s.headers[RemoteAccess.HEADER], RemoteAccess.token(svc), uri)
        if (!v.allow) {
            RemoteAccess.Stats.reject(ip, v.code, uri)
            return newFixedLengthResponse(Response.Status.FORBIDDEN, "application/json; charset=utf-8",
                JSONObject().put("ok", false).put("code", v.code).put("message", v.message).toString())
        }
        remoteReq.set(v.remote)
        if (v.remote) RemoteAccess.Stats.ok(ip)
        return try {
            val raw = if (m == Method.POST || m == Method.PUT) readBodyBytes(s) else ByteArray(0)
            val body = if (uri == "/ear/play" || uri == "/page") "" else String(raw, Charsets.UTF_8)
            when (uri) {
                "/", "/status" -> if (s.parameters["lite"]?.firstOrNull() == "1") compact(svc.statusLiteJson()) else json(svc.statusJson())
                "/remote" -> json(svc.remoteJson())
                "/ear/relaunch" -> {
                    if (m != Method.POST) return bad("用 POST")
                    val how = s.parameters["how"]?.firstOrNull()?.trim()?.lowercase() ?: "auto"
                    if (how !in listOf("auto", "start", "session", "install")) return bad("how 只能是 auto / start / session / install")
                    json(svc.earRelaunch(how, longParam(s, "wait_ms", 15_000).coerceIn(2_000, 60_000), "http"))
                }
                "/view" -> {
                    if (m != Method.POST) return bad("用 POST")
                    if (body.isBlank()) return bad("body 为空：放要传给 customViewUpdate 的 JSON")
                    json(svc.viewUpdate(body, "raw", longParam(s, "wait_ms", 1500)))
                }
                "/text" -> handleText(s, body)
                "/hud" -> {
                    if (m != Method.POST) return json(JSONObject().put("ok", true).put("hud", svc.hudJson()))
                    val obj = try { JSONObject(body.trim().ifEmpty { "{}" }) } catch (e: Exception) { return bad("body 要是 JSON，如 {\"hud\":{\"skin\":\"term\"}}") }
                    if (!obj.has("hud")) return bad("body 里要有 hud 字段（{\"hud\":null} = 全清回 plain）")
                    val wait = s.parameters["wait_ms"]?.firstOrNull()?.toLongOrNull() ?: obj.optLong("wait_ms", 1500)
                    json(svc.sendHud(obj.opt("hud"), wait))
                }
                "/page" -> {
                    if (m != Method.POST) return bad("用 POST：body = PNG，参数 x y w h seq key；或 ?off=1 撤下")
                    json(svc.sendPage(s.parameters, raw))
                }
                "/photo" -> handlePhoto(s)
                "/location" -> {
                    val p = s.parameters
                    val maxAge = LocLogic.clampMaxAgeS(p["max_age_s"]?.firstOrNull()?.trim()?.toDoubleOrNull())
                    val timeout = LocLogic.clampTimeoutMs(p["timeout_ms"]?.firstOrNull()?.trim()?.toDoubleOrNull()?.toLong())
                    val geo = p["geo"]?.firstOrNull()?.trim() != "0"
                    svc.refreshFgsLocation("http")      // 权限是后补的：尽量给前台服务补上 location 类型（失败不要紧）
                    json(svc.location.locate(maxAge, timeout, geo, longParam(s, "geo_ms", 1500).coerceIn(200, 5000)))
                }
                "/ear/keepopen" -> {
                    val q = s.parameters
                    q["min"]?.firstOrNull()?.toIntOrNull()?.let { if (m == Method.POST) svc.setKeepOpen(it) }
                    if (m == Method.POST && q["now"]?.firstOrNull() == "1") json(svc.keepOpenNow("http"))
                    else json(svc.keepOpenJson())
                }
                "/photo/cancel" -> { if (m != Method.POST) return bad("用 POST"); json(svc.cancelPhoto(s.parameters["why"]?.firstOrNull() ?: "http")) }
                "/photo/last" -> {
                    val b = svc.lastPhoto ?: return json(JSONObject().put("ok", false).put("code", "NO_PHOTO").put("message", "还没收到过照片"), Response.Status.NOT_FOUND)
                    bytes(b, "image/jpeg").also { it.addHeader("X-Photo-At", svc.lastPhotoAt.toString()) }
                }
                "/audio/start" -> json(svc.audioStart())
                "/audio/stop" -> json(svc.audioStop())
                "/audio/last" -> handleAudioLast(s)
                "/audio/since" -> sinceResponse(s, svc.audio, 16000, "owner", opusOwner)
                "/events" -> {
                    val since = longParam(s, "since", 0)
                    val limit = longParam(s, "limit", 500).toInt()
                    val list = AppState.events.sinceWait(since, limit, longParam(s, "wait_ms", 0).coerceIn(0, 25_000))
                    json(JSONObject().put("last_seq", AppState.events.lastSeq()).put("events", RingLog.toJson(list)))
                }
                "/sdklog" -> {
                    val since = longParam(s, "since", 0)
                    val grep = s.parameters["grep"]?.firstOrNull()
                    var list = AppState.sdkLog.since(since, 1000)
                    if (!grep.isNullOrEmpty()) list = list.filter { it.msg.contains(grep, ignoreCase = true) }
                    json(JSONObject().put("last_seq", AppState.sdkLog.lastSeq()).put("lines", RingLog.toJson(list)))
                }
                "/info" -> json(svc.glassesInfoJson())
                "/reconnect" -> {
                    if (m != Method.POST) return bad("用 POST")
                    val ai = when (s.parameters["ai"]?.firstOrNull()?.lowercase()) {
                        "block" -> @Suppress("DEPRECATION") AiInterceptMode.BLOCK_AI
                        "allow" -> AiInterceptMode.ALLOW_WITH_PAUSE
                        else -> null
                    }
                    val view = body.trim().ifEmpty { null }
                    json(svc.reconnect(view, "http", ai, longParam(s, "wait_ms", 10000)))
                }
                "/autoreconnect" -> {
                    if (m != Method.POST) return json(svc.autoReconnectJson().put("ok", true))
                    val on = when (s.parameters["on"]?.firstOrNull()?.trim()?.lowercase()) {
                        null, "" -> null
                        "1", "true", "on" -> true
                        "0", "false", "off" -> false
                        else -> return bad("on 只能是 0 或 1")
                    }
                    val probeRaw = s.parameters["probe_ms"]?.firstOrNull()?.trim()
                    val probe = if (probeRaw.isNullOrEmpty()) null else
                        (probeRaw.toDoubleOrNull()?.toLong()?.takeIf { it in 1_000L..3_600_000L } ?: return bad("probe_ms 要在 1000..3600000 之间"))
                    if (on == null && probe == null) return bad("至少给 on=0|1 或 probe_ms=N 之一")
                    json(svc.setAutoReconnect(on, probe))
                }
                "/mode" -> {
                    if (m != Method.POST) return json(svc.appModeJson().put("ok", true))
                    val type = s.parameters["type"]?.firstOrNull()?.trim()?.lowercase() ?: return bad("缺 type=app|view")
                    val apk = when (s.parameters["apk"]?.firstOrNull()?.trim()) { "0" -> false; "1" -> true; else -> null }
                    json(svc.setMode(type, s.parameters["activity"]?.firstOrNull(), s.parameters["pkg"]?.firstOrNull(), apk,
                        longParam(s, "wait_ms", if (type == "app") 90_000 else 10_000)))
                }
                "/ear/start" -> {
                    if (m != Method.POST) return bad("用 POST")
                    val src = s.parameters["source"]?.firstOrNull()?.trim()?.uppercase() ?: "MIC"
                    if (src !in EarLink.SOURCES) return bad("source 只能是 ${EarLink.SOURCES.joinToString(" / ")}")
                    val p = JSONObject()
                    for (k in listOf("chunk_ms", "rate", "rk_a", "rk_b", "rk_denoise", "queue")) s.parameters[k]?.firstOrNull()?.toIntOrNull()?.let { p.put(k, it) }
                    for (k in listOf("rk_aec", "rk_bf")) s.parameters[k]?.firstOrNull()?.let { p.put(k, it == "1" || it == "true") }
                    s.parameters["codec"]?.firstOrNull()?.let { p.put("codec", it.lowercase()) }
                    json(svc.earStart(src, p, longParam(s, "wait_ms", 3000)))
                }
                "/ear/stop" -> json(svc.earStop(longParam(s, "wait_ms", 3000)))
                "/ear/probe" -> json(svc.earCmd(JSONObject().put("cmd", "probe"), null, null, longParam(s, "wait_ms", 2000))
                    .put("note", "探测要 4~6 秒，结果异步到，稍后 GET /ear/status 看 probe"))
                "/ear/camprobe" -> {
                    if (m != Method.POST) return json(JSONObject().put("ok", true).put("cam_probe", svc.ear.camProbe ?: JSONObject.NULL))
                    val c = JSONObject().put("cmd", "cam_probe")
                    for (k in listOf("secs", "w", "h", "fps")) s.parameters[k]?.firstOrNull()?.toIntOrNull()?.let { c.put(k, it) }
                    for (k in listOf("fmt", "camera")) s.parameters[k]?.firstOrNull()?.takeIf { it.isNotBlank() }?.let { c.put(k, it) }
                    if (s.parameters["request_perm"]?.firstOrNull() == "1") c.put("request_perm", true)
                    json(svc.earCmd(c, null, null, longParam(s, "wait_ms", 3000))
                        .put("note", "结果异步到：约 secs+4 秒后 GET /ear/status 看 cam_probe（或 GET /ear/camprobe），/events 有一行摘要"))
                }
                "/ear/hello" -> json(svc.earCmd(JSONObject().put("cmd", "hello"), null, null, 0))
                "/ear/status" -> json(svc.ear.statusJson().put("ok", true))
                "/ear/cam" -> handleEarCam(s, m, body)
                "/ear/rec/start" -> {
                    if (m != Method.POST) return bad("用 POST")
                    val p = JSONObject()
                    for (k in listOf("w", "h", "fps", "kbps", "hud", "hud_fps", "hud_kbps", "seg_s", "max_min", "wake", "play_latency_ms"))
                        s.parameters[k]?.firstOrNull()?.trim()?.toDoubleOrNull()?.let { p.put(k, it.toInt()) }
                    s.parameters["tag"]?.firstOrNull()?.trim()?.let { p.put("tag", it) }
                    json(svc.recPull.start(p))
                }
                "/ear/rec/stop" -> { if (m != Method.POST) return bad("用 POST"); json(svc.recPull.stop()) }
                "/ear/rec/status" -> json(svc.recPull.status())
                "/ear/rec/list" -> json(svc.recPull.list())
                "/ear/rec/delete" -> {
                    if (m != Method.POST) return bad("用 POST")
                    val id = s.parameters["id"]?.firstOrNull()?.trim() ?: return bad("缺 id")
                    json(svc.recPull.delete(id))
                }
                "/ear/rec/p2p_down" -> { if (m != Method.POST) return bad("用 POST"); json(svc.recPull.p2pDown("http")) }
                "/ear/rec/wifi" -> {
                    if (m != Method.POST) return bad("用 POST")
                    // 口令走请求体 JSON，不放网址里（免得进日志）
                    val b = runCatching { JSONObject(body.trim()) }.getOrNull() ?: return bad("请求体要 JSON：{\"on\":true} / {\"on\":false} / {\"ssid\":\"...\",\"pass\":\"...\"} / {\"off\":true}")
                    json(svc.recPull.homeWifi(b))
                }
                "/ear/rec/file" -> handleRecFile(s)
                "/ear/frame" -> handleEarFrame(s)
                "/ear/last" -> handleEarLast(s)
                "/ear/since" -> sinceResponse(s, svc.ear.ring, svc.ear.rate, "ear", opusEar)
                "/ear/say" -> {
                    if (m != Method.POST) return bad("用 POST")
                    val t = body.trim()
                    val obj = if (t.startsWith("{")) {
                        try { JSONObject(t) } catch (e: Exception) { return bad("body 不是合法 JSON: ${e.message}") }
                    } else JSONObject().put("text", t)
                    if (obj.optString("text", "").isBlank()) return bad("text 为空")
                    s.parameters["usage"]?.firstOrNull()?.let { obj.put("usage", it) }
                    s.parameters["volume"]?.firstOrNull()?.toIntOrNull()?.let { obj.put("volume", it) }
                    json(svc.earSay(obj, longParam(s, "wait_ms", 4000), longParam(s, "wait_done_ms", 0)))
                }
                "/ear/play" -> {
                    if (m != Method.POST) return bad("用 POST")
                    if (raw.isEmpty()) return bad("body 为空：把音频字节放进 POST body（Content-Type: audio/wav | audio/mpeg | audio/L16;rate=24000）")
                    val p = s.parameters
                    fun ps(k: String) = p[k]?.firstOrNull()?.trim()?.takeIf { it.isNotEmpty() }
                    val o = EarPlay.Opts(
                        rate = ps("rate")?.toIntOrNull(),
                        ch = ps("channels")?.toIntOrNull(),
                        bigEndian = ps("endian")?.lowercase() == "be",
                        codec = ps("codec")?.lowercase() ?: "pcm16",
                        chunk = ps("chunk")?.toIntOrNull() ?: dev.agentglasses.proto.AudioProto.DEFAULT_CHUNK,
                        enc = ps("enc")?.lowercase()?.takeIf { it in listOf("auto", "bin", "b64") } ?: "auto",
                        window = ps("window")?.toIntOrNull() ?: 16,
                        ackEvery = ps("ack_every")?.toIntOrNull() ?: 4,
                        stallMs = ps("stall_ms")?.toLongOrNull() ?: 3000,
                        gapMs = ps("gap_ms")?.toLongOrNull() ?: 0,
                        retries = ps("retries")?.toIntOrNull() ?: 2,
                        usage = ps("usage")?.lowercase() ?: "media",
                        volume = ps("volume")?.toIntOrNull(),
                        wait = ps("wait")?.lowercase() ?: "end",
                        waitMs = ps("wait_ms")?.toLongOrNull() ?: 0,
                        queue = ps("queue")?.lowercase() in listOf("1", "true", "yes"),
                    )
                    json(svc.earPlayAudio(raw, s.headers["content-type"], o))
                }
                "/ear/cfg" -> {
                    if (m != Method.POST) return json(JSONObject().put("ok", true).put("last_cfg", svc.ear.lastCfg ?: JSONObject.NULL))
                    val obj = try { JSONObject(body.trim().ifEmpty { "{}" }) } catch (e: Exception) { return bad("body 要是 JSON，如 {\"gain\":8}") }
                    json(svc.earCfg(obj, longParam(s, "wait_ms", 3000)))
                }
                "/ear/hush" -> { if (m != Method.POST) return bad("用 POST"); json(svc.earHush(longParam(s, "wait_ms", 3000))) }
                "/ear/tts" -> json(svc.earTts(s.parameters["engine"]?.firstOrNull(), s.parameters["reinit"]?.firstOrNull() == "1",
                    longParam(s, "wait_ms", 3000)))
                "/ear/ping" -> {
                    val names = s.parameters["names"]?.firstOrNull()?.split(',')?.map { it.trim() }?.filter { it.isNotEmpty() }
                    val apis = s.parameters["apis"]?.firstOrNull()?.split(',')?.map { it.trim() }?.filter { it in EarLink.DOWN_APIS }
                    json(svc.earPing(names, apis))
                }
                "/ear/channel" -> {
                    if (m != Method.POST) return json(JSONObject().put("ok", true).put("down", svc.ear.downName).put("api", svc.ear.downApi)
                        .put("down_candidates", JSONArray(EarLink.DOWN_CANDIDATES)).put("up_candidates", JSONArray(EarLink.UP_CANDIDATES)))
                    json(svc.earChannel(s.parameters["down"]?.firstOrNull(), s.parameters["api"]?.firstOrNull(),
                        s.parameters["up"]?.firstOrNull(), s.parameters["uplink"]?.firstOrNull(), longParam(s, "wait_ms", 3000)))
                }
                "/ear/cmd" -> {
                    if (m != Method.POST) return bad("用 POST")
                    val obj = try { JSONObject(body.trim()) } catch (e: Exception) { return bad("body 要是 JSON 指令，如 {\"cmd\":\"probe\"}") }
                    json(svc.earCmd(obj, s.parameters["name"]?.firstOrNull(), s.parameters["api"]?.firstOrNull(), longParam(s, "wait_ms", 3000)))
                }
                "/ear/install" -> { if (m != Method.POST) return bad("用 POST"); json(svc.earAppOp("install", longParam(s, "wait_ms", 180_000))) }
                "/ear/uninstall" -> { if (m != Method.POST) return bad("用 POST"); json(svc.earAppOp("uninstall", longParam(s, "wait_ms", 60_000))) }
                "/ear/installed" -> json(svc.earAppOp("query", longParam(s, "wait_ms", 15_000)))
                "/speak" -> handleSpeak(s, body)
                "/brightness" -> json(svc.setBrightness(longParam(s, "v", 8).toInt()))
                "/volume" -> json(svc.setVolume(longParam(s, "v", 8).toInt()))
                else -> json(
                    JSONObject().put("ok", false).put("code", "NOT_FOUND").put("message", "没有 $m $uri").put("routes", routes),
                    Response.Status.NOT_FOUND
                )
            }
        } catch (t: Throwable) {
            AppState.logErr("http", "$m $uri 处理异常", t)
            json(
                JSONObject().put("ok", false).put("code", "SERVER_EXCEPTION").put("message", "${t.javaClass.simpleName}: ${t.message}"),
                Response.Status.INTERNAL_ERROR
            )
        }
    }

    private fun handleText(s: IHTTPSession, body: String): Response {
        if (s.method != Method.POST) return bad("用 POST")
        val trimmed = body.trim()
        val obj = if (trimmed.startsWith("{")) {
            try { JSONObject(trimmed) } catch (e: Exception) { return bad("body 不是合法 JSON: ${e.message}") }
        } else JSONObject().put("text", trimmed)
        if (obj.has("roll")) {
            // 0.6.0 跟读滚动提词：roll 对象原样转给眼镜（null = 清屏）；wait_ms 可给 0（只发不等眼镜回执，省一个蓝牙来回）
            val wait = s.parameters["wait_ms"]?.firstOrNull()?.toLongOrNull() ?: obj.optLong("wait_ms", 1500)
            return json(svc.sendRoll(obj.opt("roll"), wait))
        }
        val text = obj.optString("text", "")
        val fast = if (obj.has("fast") && !obj.isNull("fast")) obj.optString("fast") else null
        val slow = if (obj.has("slow") && !obj.isNull("slow")) obj.optString("slow") else null
        val size = obj.opt("size")?.toString()?.takeIf { it.isNotBlank() && it != "null" }
        val color = obj.optString("color", "").takeIf { it.isNotBlank() }
        val mode = (s.parameters["mode"]?.firstOrNull() ?: obj.optString("mode", "").ifBlank { "patch" }).lowercase()
        if (mode !in GlassService.TEXT_MODES) return bad("mode 只能是 patch / patch1 / full / reopen")
        // 核心逻辑在 GlassService.sendText，手机自测按钮也走它
        return json(svc.sendText(text, size, color, mode, longParam(s, "wait_ms", 1500), longParam(s, "wait_ms", 10000), fast, slow))
    }

    private fun handleSpeak(s: IHTTPSession, body: String): Response {
        if (s.method != Method.POST) return bad("用 POST")
        val trimmed = body.trim()
        val obj = if (trimmed.startsWith("{")) {
            try { JSONObject(trimmed) } catch (e: Exception) { return bad("body 不是合法 JSON: ${e.message}") }
        } else JSONObject().put("text", trimmed)
        val text = obj.optString("text", "")
        if (text.isBlank()) return bad("text 为空")
        val usage = (s.parameters["usage"]?.firstOrNull() ?: obj.optString("usage", "media")).lowercase()
        val rate = obj.optDouble("rate", Double.NaN).takeIf { !it.isNaN() }?.toFloat()
        val pitch = obj.optDouble("pitch", Double.NaN).takeIf { !it.isNaN() }?.toFloat()
        return json(svc.speaker.speak(text, usage, rate, pitch))
    }

    private fun handlePhoto(s: IHTTPSession): Response {
        val w = longParam(s, "w", 1920).toInt()
        val h = longParam(s, "h", 1080).toInt()
        val q = longParam(s, "q", 80).toInt()
        val timeout = longParam(s, "timeout_ms", 15000)
        val camOn = svc.camWanted
        if (camOn) AppState.log("photo", "警告：眼镜连续取帧开着（持有者 ${svc.camHolderNames()}）还在调 /photo —— 系统拍照会把眼镜相机抢走约 30 秒，取帧会进 waiting_retry")
        val out = svc.takePhotoSync(w, h, q, timeout)
        val b = out.bytes
        return if (b != null) {
            bytes(b, "image/jpeg").also {
                it.addHeader("X-Photo-Latency-Ms", out.json.optLong("latency_ms").toString())
                if (camOn) it.addHeader("X-Cam-On", "1")
            }
        } else {
            json(if (camOn) out.json.put("cam_on", true) else out.json, Response.Status.OK)
        }
    }

    // ---------------------------------------------------------------- 0.7.4 眼镜连续取帧

    private val camBoolKeys = setOf("on", "kick", "all", "hi_ready")
    private val camStrKeys = setOf("owner", "rot", "camera")
    private val camNumKeys = setOf("fps", "w", "h", "q", "thr", "keep_s", "kbps", "check_ms", "still_ms", "still_wait_ms", "play_defer_ms",
        "chunk", "chunk_gap_ms", "max_kb", "ae_fps", "lease_s", "hi_w", "hi_h", "hi_q", "hi_keep_s")

    private fun camParams(s: IHTTPSession, body: String): JSONObject {
        val o = JSONObject()
        val t = body.trim()
        if (t.startsWith("{")) runCatching { JSONObject(t) }.getOrNull()?.let { b -> val it = b.keys(); while (it.hasNext()) { val k = it.next(); o.put(k, b.opt(k)) } }
        for ((k, vs) in s.parameters) {
            val v = vs.firstOrNull()?.trim() ?: continue
            when (k) {
                in camBoolKeys -> o.put(k, v == "1" || v.equals("true", true) || v.equals("yes", true))
                in camStrKeys -> o.put(k, v)
                in camNumKeys -> v.toDoubleOrNull()?.let { d -> if (d == Math.floor(d) && Math.abs(d) < 1e12) o.put(k, d.toLong()) else o.put(k, d) }
            }
        }
        return o
    }

    private fun handleEarCam(s: IHTTPSession, m: Method, body: String): Response {
        if (m != Method.POST) return json(JSONObject().put("ok", true).put("cam", svc.camStatusJson()))
        val p = camParams(s, body)
        val wait = longParam(s, "wait_ms", 2500).coerceIn(0, 15_000)
        return json(svc.earCam(p, wait))
    }

    private fun frameHeaders(r: Response, f: CamFrames.Frame?) {
        val cam = svc.ear.camJson()
        r.addHeader("X-Server-Time", System.currentTimeMillis().toString())
        r.addHeader("X-Frame-Epoch", svc.ear.cam.epoch.toString())
        r.addHeader("X-Cam-State", cam.optString("glass_state", ""))
        r.addHeader("X-Cam-Wanted", if (svc.camWanted) "1" else "0")
        r.addHeader("X-Cam-Holders", svc.camHolderNames().joinToString(","))
        r.addHeader("X-Latest-Seq", svc.ear.cam.seq.toString())
        if (f == null) return
        val mt = f.meta
        r.addHeader("X-Frame-Seq", f.seq.toString())
        r.addHeader("X-Frame-At", f.glassTs.toString())
        r.addHeader("X-Frame-Rx-At", f.rxAt.toString())
        r.addHeader("X-Frame-Why", mt.optString("why", ""))
        r.addHeader("X-Frame-Diff", mt.optDouble("diff", -1.0).toString())
        r.addHeader("X-Frame-W", mt.optInt("w").toString())
        r.addHeader("X-Frame-H", mt.optInt("h").toString())
        r.addHeader("X-Frame-Q", mt.optInt("q").toString())
        r.addHeader("X-Frame-Xfer-Ms", mt.optLong("xfer_ms").toString())
    }

    private fun handleEarFrame(s: IHTTPSession): Response {
        val p = s.parameters
        val owner = p["owner"]?.firstOrNull()?.trim()?.ifBlank { null }
        if (p["hires"]?.firstOrNull() == "1") {
            val hp = camParams(s, "")
            val wait = longParam(s, "wait_ms", 12_000).coerceIn(1_000, 30_000)
            val (j, f) = svc.earHires(hp, wait)
            if (f == null) {
                val st = when (j.optString("code")) {
                    "CAM_OFF", "CAM_NOT_RUNNING", "HIRES_BUSY" -> Response.Status.CONFLICT
                    "TIMEOUT" -> Response.Status.lookup(504) ?: Response.Status.INTERNAL_ERROR
                    else -> Response.Status.lookup(502) ?: Response.Status.INTERNAL_ERROR
                }
                return json(j, st)
            }
            val r = bytes(f.jpeg, "image/jpeg")
            frameHeaders(r, null)
            r.addHeader("X-Hires-Id", f.seq.toString())
            r.addHeader("X-Frame-At", f.glassTs.toString())
            r.addHeader("X-Frame-Rx-At", f.rxAt.toString())
            r.addHeader("X-Frame-Why", "hires")
            r.addHeader("X-Frame-W", f.meta.optInt("w").toString())
            r.addHeader("X-Frame-H", f.meta.optInt("h").toString())
            r.addHeader("X-Frame-Q", f.meta.optInt("q").toString())
            r.addHeader("X-Rotated-By", f.meta.optString("rotated_by", ""))
            r.addHeader("X-Hires-Ms", j.optLong("ms").toString())
            r.addHeader("X-Frame-Xfer-Ms", f.meta.optLong("xfer_ms").toString())
            return r
        }
        svc.camTouch(owner)
        var after = longParam(s, "after", -1)
        val epoch = longParam(s, "epoch", 0)
        if (epoch != 0L && epoch != svc.ear.cam.epoch) after = -1     // 手机 App 重启过，序号从头算
        val wait = longParam(s, "wait_ms", 0).coerceIn(0, 25_000)
        val f = svc.ear.cam.await(after, wait)
        if (f == null) {
            val r = newFixedLengthResponse(Response.Status.NO_CONTENT, "text/plain", "")
            frameHeaders(r, null)
            return r
        }
        val r = bytes(f.jpeg, "image/jpeg")
        frameHeaders(r, f)
        return r
    }

    /** 0.7.6 录像文件：原样字节流 + Content-Length，Range 断点续传（206）。 */
    private fun handleRecFile(s: IHTTPSession): Response {
        val id = s.parameters["id"]?.firstOrNull()?.trim() ?: return bad("缺 id")
        val name = s.parameters["name"]?.firstOrNull()?.trim() ?: return bad("缺 name")
        val via = (s.parameters["via"]?.firstOrNull()?.trim()?.lowercase() ?: "auto").takeIf { it in listOf("auto", "lan", "p2p", "ap", "link") } ?: return bad("via 只能是 auto / lan / p2p / ap / link")
        val range = s.headers["range"]
        val (src, j) = svc.recPull.open(id, name, range, via)
        if (src == null) {
            val st = when (j.optString("code")) { "NO_FILE", "NO_TAKE" -> Response.Status.NOT_FOUND; "GLASS_UNSUPPORTED", "NO_REPLY", "MODE_MISMATCH" -> Response.Status.CONFLICT
                else -> Response.Status.lookup(502) ?: Response.Status.INTERNAL_ERROR }
            return json(j, st)
        }
        val partial = range != null && dev.agentglasses.proto.RecProto.parseRange(range, src.total) != null
        val r = newFixedLengthResponse(if (partial) Response.Status.PARTIAL_CONTENT else Response.Status.OK, "application/octet-stream", src.ins, src.len)
        r.addHeader("Accept-Ranges", "bytes")
        if (partial) r.addHeader("Content-Range", "bytes ${src.start}-${src.end}/${src.total}")
        r.addHeader("X-Pull-Via", src.via)
        r.addHeader("X-File-Bytes", src.total.toString())
        countRemote(src.len.toInt())
        return r
    }

    private fun handleAudioLast(s: IHTTPSession): Response {
        val seconds = (s.parameters["seconds"]?.firstOrNull()?.toDoubleOrNull() ?: 5.0).coerceIn(0.1, 120.0)
        val rate = longParam(s, "rate", 16000).toInt()
        val ch = longParam(s, "channels", 1).toInt().coerceIn(1, 2)
        val format = s.parameters["format"]?.firstOrNull() ?: "wav"
        val pcm = svc.audioLastPcm(seconds, rate, ch)
        val codec = s.parameters["codec"]?.firstOrNull()?.lowercase()
        if (pcm.isNotEmpty() && codec == "opus" && rate == OpusPack.RATE && ch == 1) return opusLast(pcm, s)
        if (pcm.isEmpty()) {
            return json(
                JSONObject().put("ok", false).put("code", "NO_AUDIO").put("message", "缓冲里没有音频：先 POST /audio/start 再等几秒")
                    .put("audio", svc.audio.statsJson()),
                Response.Status.NOT_FOUND
            )
        }
        val r = if (format == "raw") bytes(pcm, "application/octet-stream")
        else bytes(AudioRing.wav(pcm, rate, ch), "audio/wav")
        r.addHeader("X-Audio-Bytes", pcm.size.toString())
        r.addHeader("X-Audio-Bytes-Per-Sec", svc.audio.statsJson().optLong("bytes_per_sec").toString())
        return r
    }

    private fun handleEarLast(s: IHTTPSession): Response {
        val seconds = (s.parameters["seconds"]?.firstOrNull()?.toDoubleOrNull() ?: 10.0).coerceIn(0.1, 120.0)
        val rateOverride = s.parameters["rate"]?.firstOrNull()?.toIntOrNull()
        val format = s.parameters["format"]?.firstOrNull() ?: "wav"
        val (pcm, rate) = svc.ear.lastPcm(seconds, rateOverride)
        val codec = s.parameters["codec"]?.firstOrNull()?.lowercase()
        if (pcm.isNotEmpty() && codec == "opus" && rate == OpusPack.RATE) {
            return opusLast(pcm, s).also { it.addHeader("X-Ear-Source", svc.ear.streamJson().optString("source")) }
        }
        if (pcm.isEmpty()) {
            return json(
                JSONObject().put("ok", false).put("code", "NO_AUDIO").put("message", "还没收到眼镜端音频：先 POST /ear/start?source=MIC 再等几秒")
                    .put("stream", svc.ear.streamJson()),
                Response.Status.NOT_FOUND
            )
        }
        val st = svc.ear.streamJson()
        val r = if (format == "raw") bytes(pcm, "application/octet-stream") else bytes(AudioRing.wav(pcm, rate, 1), "audio/wav")
        r.addHeader("X-Audio-Bytes", pcm.size.toString())
        r.addHeader("X-Audio-Rate", rate.toString())
        r.addHeader("X-Ear-Source", st.optString("source"))
        r.addHeader("X-Ear-Codec", st.optString("codec"))
        r.addHeader("X-Ear-Lost", st.optLong("lost").toString())
        r.addHeader("X-Ear-Chunks", st.optLong("chunks").toString())
        return r
    }

    /**
     * /ear/since、/audio/since：从绝对字节位置 pos 起的 16bit 单声道 PCM（原始字节，不带 WAV 头）。
     * 头：X-Next-Pos（下次拿这个当 pos）、X-Start-Pos（本次实际起点）、X-Oldest-Pos、X-End-Pos、X-Rate、X-Gap（1 = pos 太旧，中间丢了）、
     *     X-Reset（1 = pos 比末尾还大，App 重启过）、X-Epoch（缓冲创建时间，变了说明 App 重启）、X-End-At（最后一包到手机的时间 ms）、X-Server-Time。
     */
    private fun sinceResponse(s: IHTTPSession, ring: AudioRing, rate: Int, chan: String, opus: OpusStream): Response {
        val pos = s.parameters["pos"]?.firstOrNull()?.trim()?.toLongOrNull() ?: -1L
        val max = (s.parameters["max"]?.firstOrNull()?.trim()?.toIntOrNull() ?: (rate * 2 * 30)).coerceIn(2, 8_000_000)
        val waitMs = longParam(s, "wait_ms", 0).coerceIn(0, 15_000)
        val r = ring.since(pos, max, waitMs, 2)
        val codec = s.parameters["codec"]?.firstOrNull()?.lowercase()
        val useOpus = codec == "opus" && rate == OpusPack.RATE
        val resp: Response
        var next = r.next
        if (useOpus) {
            // 只编整帧；不满一帧的尾巴留在缓冲里，X-Next-Pos 指回尾巴的起点，下次接着编（块边界无缝）
            val o = opus.encode(r.start, r.data, ring.epoch, OpusPack.clampKbps(s.parameters["kbps"]?.firstOrNull()?.toIntOrNull()))
            next = o.next
            resp = bytes(o.body, OpusPack.MIME)
            resp.addHeader("X-Codec", "opus")
            resp.addHeader("X-Codec-Reset", if (o.reset) "1" else "0")
            resp.addHeader("X-Frames", o.frames.toString())
            resp.addHeader("X-Frame-Ms", OpusPack.FRAME_MS.toString())
            resp.addHeader("X-Opus-Kbps", o.kbps.toString())
            resp.addHeader("X-Pcm-Bytes", (o.next - o.start).toString())
        } else {
            resp = bytes(r.data, "application/octet-stream")
        }
        resp.addHeader("X-Next-Pos", next.toString())
        resp.addHeader("X-Start-Pos", r.start.toString())
        resp.addHeader("X-Oldest-Pos", r.oldest.toString())
        resp.addHeader("X-End-Pos", r.end.toString())
        resp.addHeader("X-Rate", rate.toString())
        resp.addHeader("X-Channels", "1")
        resp.addHeader("X-Bits", "16")
        resp.addHeader("X-Gap", if (r.gap) "1" else "0")
        resp.addHeader("X-Reset", if (r.reset) "1" else "0")
        resp.addHeader("X-Epoch", ring.epoch.toString())
        resp.addHeader("X-End-At", r.endAt.toString())
        resp.addHeader("X-Server-Time", System.currentTimeMillis().toString())
        resp.addHeader("X-Channel", chan)
        if (chan == "ear") resp.addHeader("X-Ear-Source", svc.ear.src ?: "")
        else resp.addHeader("X-Streaming", if (svc.audioStreaming) "1" else "0")
        return resp
    }

    // ---------------------------------------------------------------- 小工具

    private fun readBodyBytes(s: IHTTPSession): ByteArray {
        val len = s.headers["content-length"]?.trim()?.toIntOrNull() ?: 0
        if (len <= 0) return ByteArray(0)
        require(len <= 32 * 1024 * 1024) { "请求体太大（$len 字节，上限 32MB）" }
        val buf = ByteArray(len)
        var off = 0
        val ins = s.inputStream
        while (off < len) {
            val n = ins.read(buf, off, len - off)
            if (n < 0) break
            off += n
        }
        return if (off == len) buf else buf.copyOf(off)
    }

    private fun longParam(s: IHTTPSession, name: String, def: Long): Long =
        s.parameters[name]?.firstOrNull()?.trim()?.toDoubleOrNull()?.toLong() ?: def

    /** /ear/last、/audio/last 的 codec=opus：一次性编（新编码器），丢掉不满 20ms 的尾巴。 */
    private fun opusLast(pcm: ByteArray, s: IHTTPSession): Response {
        val kbps = OpusPack.clampKbps(s.parameters["kbps"]?.firstOrNull()?.toIntOrNull())
        val (body, frames) = OpusPack.oneShot(pcm, kbps)
        val r = bytes(body, OpusPack.MIME)
        r.addHeader("X-Codec", "opus")
        r.addHeader("X-Codec-Reset", "1")
        r.addHeader("X-Frames", frames.toString())
        r.addHeader("X-Frame-Ms", OpusPack.FRAME_MS.toString())
        r.addHeader("X-Opus-Kbps", kbps.toString())
        r.addHeader("X-Pcm-Bytes", (frames * OpusPack.FRAME_BYTES).toString())
        r.addHeader("X-Audio-Bytes", pcm.size.toString())
        r.addHeader("X-Audio-Rate", OpusPack.RATE.toString())
        return r
    }

    private fun countRemote(n: Int) { if (remoteReq.get() == true) RemoteAccess.Stats.addBytes(n.toLong()) }

    private fun json(o: JSONObject, status: Response.Status = Response.Status.OK): Response {
        val txt = o.toString(2)
        countRemote(txt.length)
        return newFixedLengthResponse(status, "application/json; charset=utf-8", txt)
    }

    /** 不缩进的 JSON（/status?lite=1 用，省流量）。 */
    private fun compact(o: JSONObject): Response {
        val txt = o.toString()
        countRemote(txt.length)
        return newFixedLengthResponse(Response.Status.OK, "application/json; charset=utf-8", txt)
    }

    private fun bad(msg: String): Response =
        json(JSONObject().put("ok", false).put("code", "BAD_REQUEST").put("message", msg), Response.Status.BAD_REQUEST)

    private fun bytes(b: ByteArray, mime: String): Response {
        countRemote(b.size)
        return newFixedLengthResponse(Response.Status.OK, mime, ByteArrayInputStream(b), b.size.toLong())
    }
}
