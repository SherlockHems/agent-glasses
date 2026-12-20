#!/usr/bin/env python3
"""假手机（给 brain 自测用）：按新接口契约模拟 GlassPhone App 的 HTTP 口。只用标准库。

  python3 brain/tests/mock_phone.py --port 8790                 # 新接口全有
  python3 brain/tests/mock_phone.py --port 8790 --legacy        # 新接口全 404（模拟手机 App 还没升级）

模拟的东西：
- GET  /events?since=N[&limit=]      镜腿事件 glass_key（文本格式同真 App）
- POST /photo?w=&h=&q=               回本地一张 JPEG，默认延迟 3.5 秒（真机实测）
- GET  /ear/last?seconds=N           全场声道最近 N 秒 WAV（音频文件按实时循环「播放」，启动时已预灌满整个文件）
- GET  /ear/since?pos=N              全场增量 PCM16，响应头 X-Next-Pos            （--legacy 时 404）
- GET  /audio/since?pos=N            主人声道增量 PCM16                           （--legacy 时 404）
- GET  /audio/last?seconds=N         主人声道最近 N 秒 WAV（老接口，一直有）
- POST /text                         新：{"fast","slow"} 两区；老（--legacy）：只认 {"text"}，收到 fast/slow 显示空白
- POST /ear/say {"text"}             记下来                                       （--legacy 时 404）
- POST /ear/play[?queue=1&wait=done]  照真 GlassEar 0.5.4 播放语义模拟：不带 queue → 新段一到掐掉正在放的 + 清空排队；
                                     带 queue → 排在后面接着放；墙钟时间线 GET /_mock/play 看（--legacy 时 404）
- POST /_mock/play?glass=0.5.3|0.5.4&phone=0.7.4|0.7.5&xfer_kbps=600&begin_ms=100&reset=1   调模拟的眼镜 / 手机版本（老眼镜不认 queue、
                                     老手机不转 queue 照掐；回包字段同真机 queue_ok / queued / ahead_ms）、传输速度、play_begin 往返；GET 看每段时间线
- GET  /status                      含 glass_dev（--head ok 时带 GlassEar 0.3.0 的 head 转头字段；missing = 旧眼镜没有 head；null = glass_dev 为 null）
调试口：
- POST /_mock/press?ms=300[&code=80] 模拟一次镜腿按压（实时发 DOWN repeat=0、长按的 repeat、UP）
- GET  /_mock/display                镜片现在显示什么 + 历史 + 念过的话 + 拍照统计（含最大并发）+ 假 Gemini 调用记录
- POST /_mock/cue                    --cue 模式：从现在起把音频文件播一遍（之前、之后都是静音）
- POST /_mock/head?turn=1&deg=40     眼镜报一次明显转头（head.seq +1）；?mode=ok|missing|null|imu_none 切换 /status 的形态
- POST /_mock/photo?mode=same|similar|different[&fail=N]   照片形态：同一张 / 轻微变化（去重该判相似）/ 每张都不一样；
                                     fail=N：接下来 N 次 /photo 回 TIMEOUT（同真 App：HTTP 200 + JSON code=TIMEOUT）
- POST /_mock/gemini?intervene=0|1   假 Gemini 的哨兵判断给不给介入（--fake-gemini 时有效）
0.5.2 远程（--remote-port N --token T）：同一个假手机再开一个「Tailscale」端口——那个口每个请求要带 X-Glass-Token（错 / 缺 → 403），
  /remote 只许「数据线」口给（回 token、ts_ips=[127.0.0.1]、port=远程口）；/ear/since、/audio/since、/ear/last、/audio/last 认 codec=opus
  （libopus 编，规则同手机：每路一个持续编码器，只编整帧，位置接不上才重建 + X-Codec-Reset: 1）；/events 认 wait_ms 长轮询；
  /status?lite=1；POST /ear/relaunch；POST /photo/cancel；GET /sdklog?since=&grep=
  调试口（两个口都能用、不要口令）：
- POST /_mock/usb?up=0|1             「拔 / 插数据线」：关掉 / 重开数据线那个口
- POST /_mock/glass?hb=dead|alive[&relaunch_ok=0|1&relaunch_ms=800]   眼镜端心跳停 / 恢复；/ear/relaunch 能不能拉起
      [&install_ok=0|1]   POST /ear/install（同版重装 → 冷启动）能不能拉起（眼镜端 exit 后 openApp / 重建会话都拉不起、只有重装行的情形）
      [&app_ver=0.5.3]    /status?lite=1 的 app 版本；0.5.3 起 /ear/relaunch 的 auto 多一步 install（回 tried），能不能拉起看 install_ok
- POST /ear/start?source=MIC          记下录音意图（lite.ear.wanted）；/ear/install 会把它清掉（同真手机：装包后重建会话是手动重建）
- POST /_mock/photo?collide=1        下一次 /photo 撞车：0.3 秒后出现取消 UP（flags=40）+ SPRITE_BUTTON_CLICK 广播，这张一直不回
                                     （等到超时或 /photo/cancel），4.8 秒后 /sdklog 出现「onCurrentScenesNotify: isNullOrEmpty 0」
- GET  /_mock/traffic[?reset=1]      两个口各自收发字节数（请求行 + 头 + 正文；响应状态行 + 头 + 正文），按路径分
- POST /_mock/wear?on=1|0|null|missing  佩戴信号（/status 的 auto_reconnect.wearing；missing = 没有这个字段）
- POST /_mock/head?shake=S          接下来 S 秒头在晃：心跳 head.still_ms = 0（晃动时每 0.25 秒补一次心跳，同真眼镜转头立即补发），
                                    这期间到的 /photo 回一张模糊照片
- POST /_mock/photo?blur=N          接下来 N 张照片是模糊的（拍糊补拍）
- POST /_mock/photo?file=PATH       换一张底图（漫游测试「走到了新地方」）
- GET  /location?max_age_s=&timeout_ms=   （GlassPhone 0.7.1）手机定位：--loc LAT,LON 或 /_mock/location 打开后才有（否则 404，同老 App）
- POST /_mock/location?lat=&lon=[&acc=20&addr=..&provider=gps&age_s=3&speed=&err=TIMEOUT|NO_PERMISSION|LOCATION_OFF&stale_age_s=&delay_ms=&off=1]
                                    设假坐标 / 假地址（addr= 空串 = 不带地址）/ 让下一次起一直回错（err= 空串恢复）/ off=1 关掉接口；GET 看调用记录
- --cam：模拟 GlassPhone 0.7.4 + GlassEar 0.5.3 的眼镜连续取帧：POST /ear/cam?on=1&owner=walk（持有者引用计数、租期）/
  GET /ear/cam / GET /ear/frame?after=&wait_ms=&owner=&epoch=（长轮询，480×640 JPEG + X-Frame-* 头；204 = 没有新的）/
  GET /ear/frame?hires=1（1080×1920 高清）。开着取帧时有人调 /photo → 记 photo_while_cam，并模拟系统抢相机：
  眼镜进 waiting_retry（CAMERA_IN_USE）preempt_s 秒（默认 5），这期间不出帧。不带 --cam：这几个接口 404（同老 App）
- POST /_mock/cam?fail=CAMERA_IN_USE&secs=5 | unsupported=1|0 | gen_s=0.2 | preempt_s=5 | restart=1（手机 App 重启：名单清空、
  epoch 变、seq 归零）| lease_s=N（覆盖所有持有者租期）；GET /_mock/cam 看状态、指令记录、photo_while_cam
  加：bg=1|0（眼镜灭屏 / 界面不在前台：paused_bg，不出新帧，手机照样回存着的旧帧，hires 回
  CAM_NOT_RUNNING「cam_paused_bg（…）」，同真 App）| starting_s=N（登记后 / 亮屏后先 starting N 秒）| hires_delay_s=N（高清在蓝牙上传 N 秒；
  超过请求的 wait_ms 回 504 TIMEOUT，传完前再要回 HIRES_BUSY）| hires_fail=TIMEOUT|HIRES_FAILED|""（高清一直失败 / 清掉）|
  age_latest_s=N（把手上最新一帧改成 N 秒前收到的）。高清按请求的 w×h（传感器方向）回转正的竖图、q 照给；hires_log 记每次高清请求；
  /photo 时眼镜相机正在跑（running / starting）另记 photo_while_running
- POST /ear/hush                    停朗读 + 停播放 + 清空眼镜排队（同真机 GlassPhone / GlassEar 0.5.4；--echo 时没放完的外放一起掐掉，记进 /_mock/display 的 hushes）
- 假 Gemini 漫游（系统提示词首行带「漫游」）：按【这次】回「看见 + 说 / 字 / 不说」；/_mock/gemini?walk_skip=1 主动搭话一律不说
- 假快模型漫游（POST /chat/completions，系统提示词首行带「漫游」）：同上但不写「看见」，首字延迟同 /_mock/fastllm?first_ms=
- POST /_mock/gemini?first_ms=300   假 Gemini 流式（提词）首字延迟
- POST /_mock/fastllm?first_ms=250&fab=1&fail=1   假快模型流式提词：首字延迟 / 问句提词里故意编一个数字和人名（测拦编造）/
                                    接下来 N 次回 HTTP 500（测换 Gemini）
--echo：/ear/play 推来的 WAV 混进全场声道（模拟眼镜外放被自己的麦克风录进去），测回声屏蔽
--ear-noise PATH --ear-noise-dbfs -50：全场声道一直叠一段循环的屋里底噪（实测 -54～-48 dBFS），测高底噪下按停顿断句
--say-fail：/ear/say 回 SAY_FAILED（同真机：眼镜没 TTS 引擎），大脑改走 Mac 合成 + /ear/play
/ear/since 带 X-End-At（最后一包到手机的时刻 ms）和 X-Server-Time（同 0.5.x 真机）

--hud：模拟 GlassPhone 0.7.0 + GlassEar 0.5.0（含 --roll）：routes 里 /text 那行写「roll deep」、多一行 POST /hud；
  glass_dev.app_ver = 0.5.0；POST /hud {"hud":{…}} 按字段合并（null 字段清掉，{"hud":null} 全清回 plain），回包 hud_ok / skin；
  roll 的 deep 记下来（GET /_mock/display 的 hud / hud_frames / roll）
- 假快模型：系统提示词开头带「慢脑」→ 允许开思考，先流几段 reasoning_content 再回 JSON；带「策略·下一步」→
  「下一步：… / 备：…」；带「策略·预判」→「预判：他可能接着问价格还能不能再优惠 / 备答首句：…」
--roll：模拟 GlassPhone 0.6.0 + GlassEar 0.4.0：routes 里 /text 那行带 roll、/status 的 glass_dev.app_ver = 0.4.0；POST /text 认
  {"roll":{seq,lines,cur,done,max_lines,size_sp,note,…}}：seq 比已显示小就丢（距上一帧 > 5 秒除外），显示窗口 = note + lines[cur:cur+max_lines]，
  回包带 roll_seq（?wait_ms=0 时不带）、content_w=448、roll_px（字号最大 21）、roll_cols_fit；{"roll":null} 清屏
  老写法 {"text","size"} 回包 glass_reply 带 content_w / fast_px（同真 App）
- POST /ear/cfg {"hud":false}   记下来（GET /_mock/display 的 ear_cfg）
- POST /_mock/speak?who=me|other&text=…[&rate=180][&after=me&offset_s=0.2]（after：排在那人上一句后面接着说）   用 Mac say 合成一句（我 = Eddy：主人声道约 -25 dBFS、全场 -38；
                                    对方 = Tingting：只进全场 -44），从现在起叠进两路声道；回 {seconds, cps}
- 假快模型：系统提示词开头带「续写」→ 回续写行（按稿子行数：≥ 6 行回【完】）；带「读局」→ 回「像要问… / 策略…」
--fake-gemini：再开一个假的 Gemini REST 口 POST /v1beta/models/<模型>:generateContent（config gemini.endpoint 指过来、proxy 置空），
  按系统提示词区分哨兵判断 / 快反，回固定 JSON，记下每次调用（种类、带没带图）。不花钱。
--rec（模拟 GlassPhone 0.7.6 + GlassEar 0.5.5 第一视角录像）：
  POST /ear/rec/start?w=&h=&fps=&kbps=&hud=&hud_fps=&seg_s=&max_min=&tag=   → {ok,id,w,h,fps,hud,started_wall_ms} / BUSY / CAM
  POST /ear/rec/stop → {ok,id,dur_s,bytes,files,stop_reason} / IDLE；停的时候往 --rec-dir/<id>/ 写一套假文件（meta.json、mic.wav、
       play.wav 真 WAV；cam_*/hud_*.mp4 是假字节，只够测拉取）
  GET  /ear/rec/status | /ear/rec/list（--rec-dir 里事先放好的录像目录也列出来 = 测试用 ffmpeg 造的合成录像）
  GET  /ear/rec/file?id=&name=   支持 Range: bytes=N-（206）；POST /ear/rec/delete?id=
  调试：POST /_mock/rec?range=0|1&fail=CAM|""&cut_after=N&cut_n=1（接下来 cut_n 次下载只发 N 字节就断）；GET /_mock/rec 看调用记录
  POST /ear/rec/wifi  请求体 JSON（同手机端 RecPull.homeWifi / 眼镜端 RecNet.wifiUp）：{"on":true} → {ok, lan_ip, lan_url, lan_ssid, up_ms,
       wifi_was_on, link} / {ok:false, code:"NO_LAN", err}；{"on":false} → {ok, left}；{"off":true}、{"ssid","pass"} → {ok}。
       lan_url 指向本机另一个口上的假眼镜 HTTP：GET /ping、/f?tok=&id=&name=（Range: bytes=N- / N-M → 206，tok 不对 403 TOKEN，
       没文件 404 NO_FILE）；Wi-Fi 关着时连上就断。/ear/rec/status 在 Wi-Fi 开着时带 lan_ip / lan_url / lan_ssid。
       调试：POST /_mock/rec?lan=ok|none|dead&lan_cut_after=N&lan_cut_n=K&lan_down_after=N（直拉第 N 个文件请求之后掉线；-1 = 不掉）
  不带 --rec：这几个接口 404 NOT_FOUND（同老 App）
主人声道：默认音频自带主人说话的时间段，自己给 --audio 时用 --owner-ranges 指定；这些段放大 5 倍（约 -25 dBFS，同真机），其余压到约 -90 dBFS；
  --owner-audio 给一个单独的主人声道文件（和全场文件等长、同时播）时用它。
"""
import argparse
import collections
import io
import sys
import json
import os
import random
import re
import socket
import threading
import time
import urllib.parse
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_PHOTO = os.path.join(HERE, "fixtures", "scene.jpg")
DEFAULT_AUDIO = ""                 # 空 = 现场合成：底噪 + 几轮合成人声（fx.demo_track）
BPS = 32000
RING_S = 120

LOCK = threading.Lock()
EVENTS, SEQ = [], [0]
DISPLAY = {"fast": "", "slow": "", "shown": "", "history": [], "says": [], "plays": []}
PHOTO = {"mode": "same", "fail_next": 0, "n": 0, "inflight": 0, "max_inflight": 0, "timeouts": 0, "variant": 0}
HEAD = {"mode": "ok", "seq": 0, "last_turn": None, "deg": 0.0, "turns": collections.deque(), "shake_from": None,
        "shake_until": None}
GEMINI = {"calls": [], "intervene": True, "first_ms": 300}
FASTLLM = {"first_ms": 250, "fab": False, "fail": 0}
OVERLAY = []              # [(流位置, ear_pcm, owner_pcm)]：/_mock/speak 叠进去的声音
OV_END = {}               # who → 这人最后一句叠到的流位置（/_mock/speak?after=me 排在它后面接着说）
ROLL = {"on": False, "seq": 0, "t": 0.0, "frames": [], "dropped": 0}
HUD = {"on": False, "state": {}, "frames": []}    # --hud（GlassPhone 0.7.0 / GlassEar 0.5.0）
WALK = {"n": 0, "skip": False}                    # 假 Gemini 的漫游回复计数（/_mock/gemini?walk_skip=1 → 主动搭话一律不说）
EAR_CFG = []
# --cam 眼镜连续取帧（GlassPhone 0.7.4 + GlassEar 0.5.3）
CAM = {"on": False, "ver": "0.5.3", "holders": {}, "state": "off", "reason": "", "seq": 0, "epoch": int(time.time() * 1000),
       "latest": None, "fail": "", "fail_until": 0.0, "gen_s": 1.0, "preempt_s": 5.0, "photo_while_cam": 0, "cmds": [],
       "unsupported": False, "hires": 0, "kick": False, "sent": 0, "lease_override": None, "last_gen": 0.0,
       # 灭屏 / 开相机中 / 高清慢传 / 高清失败 / 高清请求记录 / 相机正在跑时被调 /photo
       "bg": False, "starting_s": 0.0, "start_at": 0.0, "hires_delay_s": 0.0, "hires_fail": "", "hires_busy_until": 0.0,
       "hires_log": [], "photo_while_running": 0}
CAM_CV = threading.Condition()
# 假定位（GlassPhone 0.7.1 GET /location）；on=False 时 /location 走 404（同老 App）
LOC = {"on": False, "lat": 30.0070, "lon": 120.0034, "acc": 20.0, "addr": "", "provider": "gps", "age_s": 3.0, "speed": None,
       "err": "", "stale_age_s": None, "delay_ms": 0, "calls": []}
# --rec 第一视角录像（GlassPhone 0.7.6 + GlassEar 0.5.5）
REC = {"on": False, "dir": "", "cur": None, "range": True, "fail": "", "cut_after": 0, "cut_n": 0, "calls": [], "gets": [],
       # /ear/rec/wifi + 假眼镜 HTTP（家里 Wi-Fi 直拉）。lan = ok（连得上）| none（连不上家里 Wi-Fi，NO_LAN）|
       # dead（回了 lan_url 但 Mac 够不着）；lan_cut_after/lan_cut_n 同 cut_*；lan_down_after = 直拉第 N 个文件请求之后眼镜 Wi-Fi 掉线
       "lan": "none", "wifi_on": False, "wifi_calls": [], "lan_gets": [], "lan_cut_after": 0, "lan_cut_n": 0,
       "lan_down_after": -1, "lan_files": 0, "lan_srv": None, "lan_port": None, "lan_dead_port": None,
       "lan_tok": "%024x" % random.getrandbits(96)}
VARY = {"on": False}     # /_mock/fastllm?vary=1：提词第二行带上问句开头几个字（每句不一样，延迟测量时不被「跟最近推过的一样」挡掉）


def _vary_line(last):
    t = re.sub(r"[^\u4e00-\u9fff]", "", last.split("\n")[0])
    return "接住：" + t[:6]    # 假快模型（OpenAI 兼容 /chat/completions，--fake-gemini 时一起开）
WEAR = {"mode": "on"}     # on / off / null / missing
ECHO = []                 # [(流位置, pcm)]：--echo 时 /ear/play 推来的声音混进全场声道
# /ear/play 照真 GlassEar 的播放语义（墙钟时间线，每段 start / end / state）。glass < 0.5.4 不认 queue、phone < 0.7.5 不转 queue
PLAYQ = {"glass": "0.5.4", "phone": "0.7.5", "xfer_kbps": 0.0, "begin_ms": 0.0, "segs": [], "n": 0}
PLAY_LOCK = threading.Lock()   # 同真手机 EarPlay：同一时间只「传」一段（拿着它 sleep，不能用 LOCK）
S = {}
EV_CV = threading.Condition(LOCK)
GLASS = {"dead_at": None, "relaunch_ok": True, "relaunch_ms": 800, "relaunches": 0, "hb_t0": time.monotonic(),
         "audio_back": True, "ear_frozen": None, "install_ok": True, "installs": 0, "app_ver": "0.5.2",
         "ear_wanted": "MIC", "ear_starts": 0}
SDKLOG, SDKSEQ = [], [0]
TRAFFIC = {}
OPUS = {}                 # 'ear' / 'owner' → {"enc", "next", "kbps"}
PHOTO_LOCK = threading.Lock()
PHOTO_WAIT = {"ev": None}
SERVERS = {}

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
try:
    from core import opus as _opus     # libopus 编码（假手机的 codec=opus）
except Exception:  # noqa: BLE001
    _opus = None


def sdk_log(msg):
    with LOCK:
        SDKSEQ[0] += 1
        SDKLOG.append({"seq": SDKSEQ[0], "ts": int(time.time() * 1000), "type": "CXRLink", "msg": msg})
        del SDKLOG[:-1000]


def count(kind, path, rx, tx):
    with LOCK:
        t = TRAFFIC.setdefault(kind, {"req": 0, "rx": 0, "tx": 0, "paths": {}})
        t["req"] += 1
        t["rx"] += rx
        t["tx"] += tx
        p = t["paths"].setdefault(path, [0, 0, 0])
        p[0] += 1
        p[1] += rx
        p[2] += tx


def opus_encode(chan, start, pcm, kbps):
    """同手机 OpusStream：接得上就接着编，否则重建；只编整帧。→ (body, next, frames, reset)。"""
    with LOCK:
        st = OPUS.get(chan)
        reset = st is None or st["next"] != start or st["kbps"] != kbps
        if reset:
            st = OPUS[chan] = {"enc": _opus.OpusEncoder(kbps), "next": start, "kbps": kbps}
        body, n = st["enc"].encode_frames(pcm)
        st["next"] = start + n * _opus.FRAME_BYTES
        return body, st["next"], n, reset


def log_event(typ, msg):
    with LOCK:
        SEQ[0] += 1
        ts = int(time.time() * 1000)
        EVENTS.append({"seq": SEQ[0], "ts": ts, "time": time.strftime("%H:%M:%S", time.localtime(ts / 1000)) + f".{ts % 1000:03d}",
                       "type": typ, "msg": msg})
        del EVENTS[:-500]
        EV_CV.notify_all()
    print(f"[mock] [{typ}] {msg}", flush=True)


def load_pcm(path):
    with wave.open(path, "rb") as w:
        assert w.getsampwidth() == 2 and w.getframerate() == 16000 and w.getnchannels() == 1, "要 16k 单声道 16bit WAV"
        return w.readframes(w.getnframes())


def make_owner(pcm, ranges):
    import array
    a = array.array("h")
    a.frombytes(pcm)
    # 仿真机主人声道：本人说话约 -25 dBFS（这里把 MIC 里的本人段放大 5 倍），其余压到约 -90 dBFS
    out = array.array("h", (int(x * 0.003) for x in a))
    for lo, hi in ranges:
        i, j = int(lo * 16000), min(len(a), int(hi * 16000))
        out[i:j] = array.array("h", (max(-32768, min(32767, x * 5)) for x in a[i:j]))
    return out.tobytes()


def wav_bytes(pcm):
    bio = io.BytesIO()
    with wave.open(bio, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(pcm)
    return bio.getvalue()


def stream_pos():
    """当前流位置（累计字节）。启动时已预灌整个文件。"""
    if S["freeze"]:
        p = S["prefill"]
    else:
        p = S["prefill"] + int((time.monotonic() - S["t0"]) * BPS)
    return p - p % 2


def mix_echo(out, a, b):
    """--echo：把 /ear/play 推来的声音叠进全场声道 [a, b)。"""
    import array
    with LOCK:
        items = list(ECHO)
    if not items:
        return out
    buf = array.array("h", bytes(out))
    for start, pcm in items:
        lo, hi = max(a, start), min(b, start + len(pcm))
        if lo >= hi:
            continue
        src = array.array("h", pcm[lo - start:hi - start])
        o = (lo - a) // 2
        for i, v in enumerate(src):
            buf[o + i] = max(-32768, min(32767, buf[o + i] + v))
    return buf.tobytes()


def _pq_ver_ge(v, need):
    try:
        return tuple(int(x) for x in str(v).split(".")) >= tuple(int(x) for x in str(need).split("."))
    except ValueError:
        return False


def _pq_settle_locked(now):
    """（持 LOCK）按墙钟把排着 / 正在放的段推进到 now：开始了 → playing，放完 → done。"""
    for sg in PLAYQ["segs"]:
        if sg["state"] in ("queued", "playing"):
            if sg["end"] <= now:
                sg["state"], sg["played"] = "done", sg["dur"]
            elif sg["start"] <= now:
                sg["state"] = "playing"


def _pq_cut_locked(now, why):
    """（持 LOCK）真 GlassEar 的 stopPlayback：正在放的停（只放了 now - start 秒）、排着的清掉；--echo 的外放声跟着掐。→ 掐了几段。"""
    _pq_settle_locked(now)
    n = 0
    for sg in PLAYQ["segs"]:
        if sg["state"] in ("queued", "playing"):
            sg["played"] = round(max(0.0, now - sg["start"]), 3) if sg["state"] == "playing" else 0.0
            sg["state"], sg["end"], sg["cut_by"] = "stopped", now, why
            n += 1
    if n:
        now_pos = stream_pos()
        for i, (st, pcm) in enumerate(list(ECHO)):
            if st + len(pcm) > now_pos:
                ECHO[i] = (st, pcm[:max(0, now_pos - st) // 2 * 2])
    return n


def _pq_ahead_locked(now):
    """（持 LOCK）前面还有几段没放完、还要放多久（秒）。"""
    act = [sg for sg in PLAYQ["segs"] if sg["state"] in ("queued", "playing")]
    return len(act), max(0.0, max([sg["end"] for sg in act], default=now) - now)


def _pq_route():
    if _pq_ver_ge(PLAYQ["phone"], "0.7.5"):        # 照真 App GlassHttp.kt：原行末尾补「0.7.5 &queue=0|1…」
        return ("POST /ear/play[?rate=24000&channels=1&endian=le|be&codec=pcm16|adpcm|ulaw&chunk=4096&enc=auto|bin|b64&window=16&usage=media"
                "&volume=N&wait=end|done]  body=音频（audio/wav | audio/mpeg | audio/L16;rate=24000）   0.7.5 &queue=0|1：1 = 排在眼镜正在放的"
                "后面接着放（GlassEar ≥ 0.5.4；回 queue_ok / queued / ahead_ms），0 / 不带 = 老行为（新段掐掉正在放的）")
    return "POST /ear/play"


def ear_play(q, body, ctype):
    """POST /ear/play：照真 GlassPhone 0.7.5（EarPlay）+ GlassEar 0.5.4（Voice）的语义；PLAYQ 调成老版本就是老语义。
    play_begin（不带 queue / 眼镜不认 / 手机不转 → 掐掉正在放的 + 清空排队）→ 传块（xfer_kbps > 0 按字节数等）→ play_end：
    前面没东西马上放，有就排在最后一段后面。回包字段同真机（顶层 queue / queue_ok / queued / ahead_ms / ahead_n 只有 0.7.5 有；
    begin.glass_reply.queue_ok、end.ahead_ms 只有 0.5.4 有）。wait=done：等这段放完（或被掐）再回，带 play_state。"""
    t_rx = time.time()
    dur, pcm = len(body) / BPS, None
    if body[:4] == b"RIFF":
        try:
            with wave.open(io.BytesIO(body)) as w:
                pcm = w.readframes(w.getnframes())
                rate = w.getframerate()
            dur = len(pcm) / 2 / float(rate or 16000)
            if rate != 16000:       # 粗暴重采样（只为让外放声出现在全场声道里）
                import array
                a = array.array("h", pcm)
                k = rate / 16000.0
                pcm = array.array("h", (a[int(i * k)] for i in range(int(len(a) / k)))).tobytes()
        except Exception as e:  # noqa: BLE001
            print(f"[mock] /ear/play 解不了 WAV：{e}", flush=True)
            pcm = None
    glass_new, phone_new = _pq_ver_ge(PLAYQ["glass"], "0.5.4"), _pq_ver_ge(PLAYQ["phone"], "0.7.5")
    q_req = str(q.get("queue", "")).lower() in ("1", "true", "yes")
    q_eff = q_req and phone_new and glass_new          # 老手机不转 queue；老眼镜不认 queue —— 都照掐
    with PLAY_LOCK:
        if PLAYQ["begin_ms"] > 0:
            time.sleep(PLAYQ["begin_ms"] / 1000.0)
        with LOCK:
            PLAYQ["n"] += 1
            pid = f"m{PLAYQ['n']}"
            t_b = time.time()
            cut = 0 if q_eff else _pq_cut_locked(t_b, f"{pid} play_begin")
            bn, bs = _pq_ahead_locked(t_b)
        gr_begin = {"ok": True, "pid": pid, "bin_ok": True}
        if glass_new:
            gr_begin.update(queue_ok=True, queue=q_eff, ahead_n=bn, ahead_ms=int(bs * 1000))
        xfer = len(body) * 8 / (PLAYQ["xfer_kbps"] * 1000.0) if PLAYQ["xfer_kbps"] > 0 else 0.0
        if xfer:
            time.sleep(xfer)
        with LOCK:
            t_e = time.time()
            _pq_settle_locked(t_e)
            n_ahead, ahead_s = _pq_ahead_locked(t_e)
            start = t_e + ahead_s
            sg = {"pid": pid, "dur": round(dur, 3), "bytes": len(body), "rx_t": t_rx, "begin_t": t_b, "end_rx_t": t_e,
                  "start": start, "end": start + dur, "state": "queued" if ahead_s > 0 else "playing", "queue_req": q_req,
                  "queue_eff": q_eff, "cut_on_begin": cut, "cut_by": None, "played": 0.0}
            PLAYQ["segs"].append(sg)
            DISPLAY["plays"].append({"at": time.strftime("%H:%M:%S"), "t": t_rx, "bytes": len(body), "type": ctype,
                                     "pid": pid, "queue": q_req, "start": start, "dur": round(dur, 3)})
            if S.get("echo") and pcm is not None:
                st = stream_pos() + int((start - t_e + 0.15) * BPS) // 2 * 2       # 眼镜开始放要一点时间；排着的从前面放完算
                ECHO.append((st, pcm))
                DISPLAY.setdefault("echo", []).append({"t": start, "start": st, "seconds": len(pcm) / BPS, "pid": pid, "rx_t": t_rx})
    end = {"ok": True, "state": "playing", "pid": pid, "lost": 0, "crc_ok": True, "dur_ms": int(dur * 1000)}
    if glass_new:
        end.update(queued=n_ahead > 0, ahead_n=n_ahead, ahead_ms=int(ahead_s * 1000))
    out = {"ok": True, "code": "PLAYING", "pid": pid, "bytes": len(body), "dur_ms": int(dur * 1000), "transfer_ms": int(xfer * 1000),
           "begin": {"ok": True, "glass_reply": gr_begin}, "end": end}
    if phone_new:
        out.update(queue=q_req, queue_ok=glass_new, queued=bool(end.get("queued", False)), ahead_ms=int(end.get("ahead_ms", 0)),
                   ahead_n=int(end.get("ahead_n", 0)))
    if str(q.get("wait", "")).lower() == "done":
        cap = time.time() + ahead_s + dur + 10
        while time.time() < cap:
            with LOCK:
                _pq_settle_locked(time.time())
                st_ = sg["state"]
            if st_ in ("done", "stopped"):
                break
            time.sleep(0.02)
        out["play_state"] = {"t": "play_state", "pid": pid, "state": sg["state"], "ms": int(sg["played"] * 1000)}
        if sg["state"] != "done":
            out.update(ok=False, code="PLAY_" + sg["state"].upper())
    print(f"[mock] /ear/play {pid} {dur:.2f}s queue={q_req}{'(生效)' if q_eff else ''} 前面 {n_ahead} 段 {ahead_s:.2f}s"
          f"{f' 掐掉 {cut} 段' if cut else ''}", flush=True)
    return out


def mock_play_view():
    """GET /_mock/play：模拟的版本 / 传输参数 + 每段时间线（时刻是墙钟秒）。"""
    with LOCK:
        _pq_settle_locked(time.time())
        segs = [dict(sg) for sg in PLAYQ["segs"]]
        return {"ok": True, "glass": PLAYQ["glass"], "phone": PLAYQ["phone"], "xfer_kbps": PLAYQ["xfer_kbps"],
                "begin_ms": PLAYQ["begin_ms"], "now": time.time(), "segs": segs[-300:],
                "stopped": [sg["pid"] for sg in segs if sg["state"] == "stopped"]}


def mix_noise(out, a, b):
    """--ear-noise：全场声道一直叠着一段循环的屋里底噪（按流位置取，前后接得上），测高底噪下的断句。"""
    nz = S["ear_noise"]
    n = len(nz)
    if not n or b <= a:
        return out
    i, parts, need = a % n, [], b - a
    while need > 0:
        take = min(need, n - i)
        parts.append(nz[i:i + take])
        need -= take
        i = 0
    try:
        import numpy as np
        x = np.frombuffer(out, "<i2").astype(np.int32) + np.frombuffer(b"".join(parts), "<i2").astype(np.int32)
        return np.clip(x, -32768, 32767).astype("<i2").tobytes()
    except ImportError:
        import array
        x, y = array.array("h", bytes(out)), array.array("h", b"".join(parts))
        return array.array("h", (max(-32768, min(32767, p + q)) for p, q in zip(x, y))).tobytes()


def mix_overlay(out, a, b, which):
    """/_mock/speak：把合成的话叠进 [a, b)。which = 1 全场 / 2 主人声道。"""
    import array
    with LOCK:
        items = list(OVERLAY)
    if not items:
        return out
    buf = None
    for it in items:
        start, pcm = it[0], it[which]
        if not pcm:
            continue
        lo, hi = max(a, start), min(b, start + len(pcm))
        if lo >= hi:
            continue
        if buf is None:
            buf = array.array("h", bytes(out))
        src = array.array("h", pcm[lo - start:hi - start])
        o = (lo - a) // 2
        for i, v in enumerate(src):
            buf[o + i] = max(-32768, min(32767, buf[o + i] + v))
    return buf.tobytes() if buf is not None else out


def stream_bytes(src, a, b):
    """流位置 [a, b) 的内容：默认音频文件循环播放；--cue 模式下只在 /_mock/cue 之后播一遍，其余是静音。
    --ear-noise 时全场声道再叠一层循环底噪；--echo 时叠上 /ear/play 推来的外放；/_mock/speak 的话叠进两路。"""
    out = _stream_bytes(src, a, b)
    if OVERLAY:
        out = mix_overlay(out, a, b, 1 if src is S.get("ear") else 2)
    if S.get("ear_noise") and src is S.get("ear"):
        out = mix_noise(out, a, b)
    if S.get("echo") and src is S.get("ear"):
        return mix_echo(out, a, b)
    return out


def _stream_bytes(src, a, b):
    if S.get("cue_mode"):
        out = bytearray(max(0, b - a))
        cue = S.get("cue_pos")
        if cue is not None:
            lo, hi = max(a, cue), min(b, cue + len(src))
            if lo < hi:
                out[lo - a:hi - a] = src[lo - cue:hi - cue]
        return bytes(out)
    n = len(src)
    out = bytearray()
    while a < b:
        i = a % n
        take = min(b - a, n - i)
        out += src[i:i + take]
        a += take
    return bytes(out)


def _photo_bytes():
    """按 PHOTO["mode"] 出一张 JPEG：same = 原图；similar = 原图轻微变亮暗 / 平移 1 像素 / 重压缩（dHash 应判相似）；
    different = 每张都是另一幅随机合成画面。没装 Pillow 就一律原图。"""
    with open(S["photo"], "rb") as f:
        base = f.read()
    mode = PHOTO["mode"]
    if mode == "same":
        return base
    try:
        from PIL import Image, ImageDraw, ImageEnhance
    except Exception:  # noqa: BLE001
        return base
    with LOCK:
        PHOTO["variant"] += 1
        k = PHOTO["variant"]
    rnd = random.Random(k)
    if mode == "similar":
        im = Image.open(io.BytesIO(base)).convert("RGB")
        im = ImageEnhance.Brightness(im).enhance(rnd.uniform(0.98, 1.02))
        im = im.transform(im.size, Image.AFFINE, (1, 0, rnd.randint(-1, 1), 0, 1, 0))   # 合成图大片纯色，平移稍大 dHash 就抖
    else:
        w, h = 1080, 1920
        im = Image.new("RGB", (w, h), tuple(rnd.randint(0, 255) for _ in range(3)))
        d = ImageDraw.Draw(im)
        for _ in range(14):
            x0, y0 = rnd.randint(0, w), rnd.randint(0, h)
            x1, y1 = x0 + rnd.randint(80, 600), y0 + rnd.randint(80, 900)
            col = tuple(rnd.randint(0, 255) for _ in range(3))
            (d.rectangle if rnd.random() < 0.5 else d.ellipse)([x0, y0, x1, y1], fill=col)
    bio = io.BytesIO()
    im.save(bio, "JPEG", quality=80)
    return bio.getvalue()


def _cam_jpeg(size, q):
    """--cam：一帧 = 底图（随 /_mock/photo?mode= 变）缩到 size。"""
    data = _photo_bytes()
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(data)).convert("RGB")
        im = im.resize(size)
        bio = io.BytesIO()
        im.save(bio, "JPEG", quality=q)
        return bio.getvalue()
    except Exception:  # noqa: BLE001
        return data


def _cam_state_locked():
    now = time.time()
    if not CAM["holders"]:
        CAM["state"], CAM["reason"] = "off", ""
    elif CAM["bg"]:          # 同真眼镜 CamStream：界面不在前台 → paused_bg（相机关着，回前台自动恢复）
        CAM["state"], CAM["reason"] = "paused_bg", "界面不在前台（灭屏 / 转后台），安卓后台不许开相机；回前台自动恢复"
    elif CAM["fail"] and now < CAM["fail_until"]:
        CAM["state"], CAM["reason"] = "waiting_retry", CAM["fail"]
    elif CAM["starting_s"] > 0 and now < CAM["start_at"] + CAM["starting_s"]:
        CAM["state"], CAM["reason"] = "starting", "开相机"
    else:
        CAM["fail"] = ""
        CAM["state"], CAM["reason"] = "running", ""


def cam_loop():
    """--cam 的「眼镜」：有持有者且没被抢时每 gen_s 秒出一帧（kick 立刻出）；超租期的持有者自动释放。"""
    first = True
    while True:
        with CAM_CV:
            now = time.time()
            for k in [k for k, v in CAM["holders"].items()
                      if (CAM["lease_override"] or v["lease_s"]) > 0 and now - v["touch"] > (CAM["lease_override"] or v["lease_s"])]:
                CAM["holders"].pop(k, None)
                log_event("mock", f"取帧持有者 {k} 超租期，自动释放")
            prev = CAM["state"]
            _cam_state_locked()
            if CAM["state"] != "running":
                first = True
            due = CAM["state"] == "running" and (CAM["kick"] or first or now - CAM["last_gen"] >= CAM["gen_s"])
            kick = CAM["kick"]
            if prev != CAM["state"]:
                CAM_CV.notify_all()
        if due:
            data = _cam_jpeg((480, 640), 60)
            with CAM_CV:
                CAM["seq"] += 1
                CAM["sent"] += 1
                CAM["last_gen"] = time.time()
                moving = PHOTO["mode"] == "different"     # 每帧都换画面 → 眼镜按变化传（why=change，diff 大）
                CAM["latest"] = {"seq": CAM["seq"], "data": data, "ts": int(time.time() * 1000), "rx": int(time.time() * 1000),
                                 "why": "force" if kick else ("first" if first else ("change" if moving else "keep")),
                                 "diff": -1.0 if first else (0.8 if moving else 0.01)}
                CAM["kick"] = False
                first = False
                CAM_CV.notify_all()
        time.sleep(0.05)


def _motion_end(t):
    """t 时刻之前（含）头最后一次在动的时刻；从没动过 → None。"""
    ends = [x for x in (HEAD["last_turn"],) if x is not None and x <= t]
    if HEAD["shake_from"] is not None and HEAD["shake_from"] <= t:
        ends.append(min(t, HEAD["shake_until"]))
    return max(ends) if ends else None


def _hb_at(now):
    """最近一次眼镜心跳的时刻：平时每 3 秒一次；转头立即补一次；晃动期间每 0.25 秒补一次。"""
    hb = GLASS["hb_t0"] + ((now - GLASS["hb_t0"]) // 3) * 3
    if HEAD["last_turn"] is not None and HEAD["last_turn"] <= now:
        hb = max(hb, HEAD["last_turn"])
    if HEAD["shake_from"] is not None and HEAD["shake_from"] <= now:
        tick = HEAD["shake_from"] + ((min(now, HEAD["shake_until"]) - HEAD["shake_from"]) // 0.25) * 0.25
        hb = max(hb, tick)
    return hb


def shaking(now=None):
    now = time.monotonic() if now is None else now
    return HEAD["shake_until"] is not None and HEAD["shake_from"] <= now < HEAD["shake_until"]


def status_obj():
    o = {"ok": True, "app": "mock_phone", "legacy": S["legacy"], "session": {"mode": "app", "state": "Started"},
         "events": {"last_seq": SEQ[0]}, "auto_reconnect": {"active": False, "in_flight": False}}
    wm = WEAR["mode"]
    if wm != "missing":
        o["auto_reconnect"]["wearing"] = {"on": True, "off": False}.get(wm)
    mode = HEAD["mode"]
    if mode == "null":
        o["glass_dev"] = None
        return o
    dead = GLASS["dead_at"]
    now = time.monotonic()
    with LOCK:
        hb_at = _hb_at(now)
    hb_age = int((now - dead) * 1000) + 1500 if dead else int((now - hb_at) * 1000)
    gd = {"bat_pct": 80, "charging": False, "temp_c": 31.5, "screen_on": True, "rec": True, "hb_n": 12, "hb_age_ms": hb_age,
          "app_ver": "0.2.0" if mode == "missing" else (HUD.get("ver", "0.5.0") if HUD["on"] else ("0.4.0" if ROLL["on"] else "0.3.2"))}
    if mode in ("ok", "imu_none"):
        now = time.monotonic()
        with LOCK:
            while HEAD["turns"] and now - HEAD["turns"][0] > 60:
                HEAD["turns"].popleft()
            last = HEAD["last_turn"]
            me = _motion_end(hb_at)          # 心跳那一刻的值（同真眼镜：still_ms 是心跳时刻的快照）
            gd["head"] = {"seq": HEAD["seq"], "last_turn_age_ms": int((hb_at - last) * 1000) if last else 0,
                          "last_turn_deg": HEAD["deg"], "turns_60s": len(HEAD["turns"]),
                          "still_ms": int((hb_at - me) * 1000) if me is not None else int((hb_at - S["t0"]) * 1000),
                          "imu": "none" if mode == "imu_none" else "ok"}
            if mode == "imu_none":
                gd["head"]["still_ms"] = -1
    if CAM["on"]:
        gd["app_ver"] = CAM["ver"]
    o["glass_dev"] = gd
    return o


def fake_gemini(model, body):
    """假 Gemini：系统提示词里有「哨兵」= 哨兵判断；否则是快反（再按【触发】区分哨兵 / 口头 / 按镜腿）。"""
    system = "".join(p.get("text", "") for p in ((body.get("systemInstruction") or {}).get("parts") or []))
    parts = ((body.get("contents") or [{}])[0].get("parts")) or []
    text = "".join(p.get("text", "") for p in parts)
    with_image = any("inline_data" in p or "inlineData" in p for p in parts)
    if "「提词」" in system[:60]:
        kind = "prompter"
        obj = None
    elif "「哨兵」" in system[:60]:
        kind = "sentinel_judge"
        obj = ({"intervene": True, "reason": "替身哨兵：对方在等主人回应", "focus": "给一句能直接说出口的接法"}
               if GEMINI["intervene"] else {"intervene": False, "reason": "替身哨兵：不值得插话", "focus": ""})
    elif "哨兵判断可能要介入" in text:
        kind = "fast_sentinel"
        obj = {"why": "替身", "show": ["替身哨兵提示"], "say": ""}
    elif "主人口头对眼镜说" in text:
        kind = "fast_voice"
        obj = {"why": "替身", "show": ["替身口头回应"], "say": "替身口头回应"}
    else:
        kind = "fast_press"
        obj = {"why": "替身", "show": ["替身快反"], "say": "替身快反"}
    with LOCK:
        GEMINI["calls"].append({"at": time.strftime("%H:%M:%S"), "t": time.time(), "kind": kind, "model": model,
                                "with_image": with_image, "chars": len(text)})
    print(f"[mock] 假 Gemini（{kind}，{'带图' if with_image else '纯文字'}）", flush=True)
    return {"candidates": [{"content": {"parts": [{"text": json.dumps(obj, ensure_ascii=False)}]}, "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 1200 if with_image else 600, "candidatesTokenCount": 40},
            "modelVersion": f"mock-{model}"}


def fake_ds_lines(body):
    """假快模型的提词：同假 Gemini 的规则（问句 → 两行，否则「跳过」），不带「提词：」标签；fab=1 时第二行编数字和人名。"""
    msgs = body.get("messages") or []
    system = msgs[0].get("content", "") if msgs else ""
    text = msgs[-1].get("content", "") if msgs else ""
    if "「续写」" in system[:40]:
        script = text.split("【镜片上已给的稿】")[-1].split("【主人实际说到】")[0]
        n = len([x for x in script.split("\n")[1:] if x.strip()])
        FASTLLM["cont_n"] = FASTLLM.get("cont_n", 0) + 1
        k = FASTLLM["cont_n"]
        if n >= 6:
            return ["【完】"], text, "cont"
        return [f"第{k}段先讲交付的节奏", f"再补一句理由第{k}条"], text, "cont"
    if "「慢脑」" in system[:40]:
        obj = {"deep": "他接着会问价格：先报范围再留余地", "kind": "提醒", "directive": "对方在谈交付和价格\n先报范围再留余地",
               "next_q": "价格还能不能再优惠", "next_a": "价格可以谈，先看量"}
        return [json.dumps(obj, ensure_ascii=False)], text, "deep"
    if "「策略·下一步」" in system[:40]:
        return ["下一步：主动讲交付节奏", "备：他若问价格 → 先报范围"], text, "next"
    if "「策略·预判」" in system[:40]:
        return ["预判：他可能接着问价格还能不能再优惠", "备答首句：价格可以谈，先看量"], text, "guess"
    if "「读局」" in system[:40]:
        return ["像要问：交付和价格", "策略：先报范围再留余地"], text, "read"
    last = text.split("【刚说完】")[-1]
    route = "q" if "像是在问主人" in system[:80] else ("s" if "不是在问主人" in system[:80] else "prod")
    if any(w in last for w in ("吗", "？", "?", "怎么", "什么", "多少", "合理", "多久", "哪", "谁", "几", "能不能")):
        second = "人均150找李总买单" if FASTLLM["fab"] else (_vary_line(last) if VARY["on"] else "估值按什么口径算")
        return ["替身先问清", second], text, route
    return ["跳过"], text, route


def fake_walk_lines(body):
    """假 Gemini 的漫游（系统提示词首行带「漫游」）：按【这次】回「看见 + 说 / 字 / 不说」，照着 brain/packs/walk/walk.md 的格式。
    主人问话 → 复述他问的；主动搭话 → 带一个递增编号（防重复不误伤）；旁听 → 两行字；只看 → 不说。"""
    parts = ((body.get("contents") or [{}])[0].get("parts")) or []
    text = "".join(p.get("text", "") for p in parts)
    img = any("inline_data" in p for p in parts)
    this = text.split("【这次】", 1)[-1].split("\n", 1)[0]
    with LOCK:
        WALK["n"] += 1
        n = WALK["n"]
    see = f"看见：{'测试画面·第' + str(n) + '张' if img else '最近的画面'}"
    if "只看一眼" in this:
        return [see, "不说：只看"], text
    if "旁听" in this:
        heard = text.split("【旁人刚说】", 1)[-1].split("\n", 1)[0][:8] if "【旁人刚说】" in text else ""
        return [see, f"字：她说{heard}", "字：可以问问细节"], text
    if "主人刚对你说话" in this:
        said = text.split("【主人刚说】", 1)[-1].split("\n", 1)[0][:12] if "【主人刚说】" in text else ""
        return [see, f"说：听到了。你说的是{said}，我想想，前面那条路挺好走的。"], text
    if "按了一下镜腿" in this:
        return [see, "说：眼前这块挺清楚的。像是个安静的地方。"], text
    if WALK.get("skip"):
        return [see, "不说：没什么新东西"], text
    return [see, f"说：第{n}次看到新东西。这边挺有意思的，你看左边。"], text


def fake_prompter_lines(body):
    """假 Gemini 的提词：【刚说完】那句是问句 → 两行提词（第一行故意带个「提词：」标签行，真模型偶尔会这样，大脑要去掉）；
    否则「跳过」。"""
    parts = ((body.get("contents") or [{}])[0].get("parts")) or []
    text = "".join(p.get("text", "") for p in parts)
    last = text.split("【刚说完】")[-1]
    if any(w in last for w in ("吗", "？", "?", "怎么", "什么", "多少", "合理", "多久", "哪", "谁", "几", "能不能")):
        return ["提词：", "替身先问清", (_vary_line(last) if VARY["on"] else "估值按什么口径算") + GEMINI.get("tag", "")], text
    return ["跳过"], text


def blurry_jpeg():
    from PIL import Image, ImageFilter
    with open(S["photo"], "rb") as f:
        im = Image.open(io.BytesIO(f.read())).convert("RGB")
    bio = io.BytesIO()
    im.filter(ImageFilter.GaussianBlur(8)).save(bio, "JPEG", quality=80)
    return bio.getvalue()


def collide_signals():
    """撞车：眼镜系统把这一下抢去拍照——取消 UP（flags=40）+ SPRITE 广播，4.8 秒后系统那张拍完。"""
    time.sleep(0.3)
    t = int(time.monotonic() * 1000)
    log_event("glass_key", f"dispatchKeyEvent KEYCODE_FOCUS(80) UP repeat=0 scan=528 dev=soc:touch-key t={t} flags=40 down={t - 300}")
    log_event("glass_key", "broadcast com.android.action.ACTION_SPRITE_BUTTON_CLICK ordered=true aborted=false")
    sdk_log("cxrl-- ignore onCurrentScenesNotify:takePictureRunning")
    time.sleep(4.5)
    sdk_log("cxrl-- onCurrentScenesNotify: isNullOrEmpty 0")


def press(ms, code):
    name = {80: "KEYCODE_FOCUS", 66: "KEYCODE_ENTER"}.get(code, f"KEYCODE_{code}")
    t0 = int(time.monotonic() * 1000)

    def line(act, rep, t):
        tail = f" flags=8 down={t0}" if S.get("v052") else ""      # 0.5.2 起事件行带 flags / down_time
        return f"dispatchKeyEvent {name}({code}) {act} repeat={rep} scan=0 dev=soc:touch-key t={t}{tail}"

    log_event("glass_key", line("DOWN", 0, t0))
    rep, t = 0, 500
    while t < ms:
        time.sleep(max(0, (t0 + t) / 1000 - time.monotonic()))
        rep += 1
        log_event("glass_key", line("DOWN", rep, t0 + t))
        t += 100
    time.sleep(max(0, (t0 + ms) / 1000 - time.monotonic()))
    log_event("glass_key", line("UP", 0, t0 + ms))


# ---------------------------------------------------------------- --rec 的假录像
def rec_cur_view():
    cur = REC["cur"]
    if cur is None:
        return None
    dur = time.time() - cur["t0"]
    return {"id": cur["id"], "dur_s": round(dur, 1), "bytes": int(dur * cur["kbps"] * 125), "seg": int(dur // cur["seg_s"]),
            "hud": cur["hud"]}


def rec_start(q):
    t = time.time()
    tag = re.sub(r"[^0-9A-Za-z_-]", "", q.get("tag") or "")
    while True:
        tid = time.strftime("%Y%m%d_%H%M%S", time.localtime(t)) + (f"_{tag}" if tag else "")
        if not os.path.exists(os.path.join(REC["dir"], tid)):
            break
        t += 1
    w, h = int(q.get("w", 1280)), int(q.get("h", 720))
    REC["cur"] = {"id": tid, "t0": time.time(), "mono0": time.monotonic(), "w": w, "h": h, "fps": int(q.get("fps", 30)),
                  "kbps": int(q.get("kbps", 6000)), "hud": q.get("hud", "1") == "1", "hud_fps": int(q.get("hud_fps", 15)),
                  "seg_s": max(1, int(q.get("seg_s", 60))), "q": dict(q)}
    os.makedirs(os.path.join(REC["dir"], tid), exist_ok=True)
    c = REC["cur"]
    return {"ok": True, "id": tid, "w": w, "h": h, "fps": c["fps"], "hud": c["hud"], "started_wall_ms": int(c["t0"] * 1000)}


def _rec_wav(path, secs, rate, hz):
    import math
    n = int(secs * rate)
    amp = 3000
    fr = bytearray()
    for i in range(n):
        v = int(amp * math.sin(2 * math.pi * hz * i / rate)) if (i // rate) % 2 == 0 else 0
        fr += int(v).to_bytes(2, "little", signed=True)
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(fr))


def rec_stop(reason):
    """停录：往 <dir>/<id>/ 写一套假文件（cam/hud 段是假字节，wav 是真的），回 /ear/rec/stop 的包。"""
    c, REC["cur"] = REC["cur"], None
    dur = max(0.5, time.time() - c["t0"])
    d = os.path.join(REC["dir"], c["id"])
    os.makedirs(d, exist_ok=True)
    t0_ns = int(c["mono0"] * 1e9)
    files = []
    nseg = max(1, int(-(-dur // c["seg_s"])))
    rnd = random.Random(c["id"])
    for kind, kbps in (("cam", 400), ("hud", 60)):
        if kind == "hud" and not c["hud"]:
            continue
        for i in range(nseg):
            a = i * c["seg_s"]
            b = min(dur, a + c["seg_s"])
            name = f"{kind}_{i:03d}.mp4"
            with open(os.path.join(d, name), "wb") as f:
                f.write(rnd.randbytes(max(64, int((b - a) * kbps * 125))))
            files.append({"name": name, "kind": kind, "seg": i, "start_ns": t0_ns + int(a * 1e9), "end_ns": t0_ns + int(b * 1e9),
                          "frames": int((b - a) * (c["fps"] if kind == "cam" else c["hud_fps"])),
                          "w": c["h"] if kind == "cam" else 480, "h": c["w"] if kind == "cam" else 380,
                          "fps": c["fps"] if kind == "cam" else c["hud_fps"], "rotation_applied": kind == "cam"})
    _rec_wav(os.path.join(d, "mic.wav"), dur, 16000, 440)
    _rec_wav(os.path.join(d, "play.wav"), dur, 24000, 660)
    meta = {"id": c["id"], "app_ver": "mock 0.5.5", "t0_wall_ms": int(c["t0"] * 1000), "t0_elapsed_ns": t0_ns, "files": files,
            "mic": {"rate": 16000, "start_ns": t0_ns, "samples": int(dur * 16000), "gaps": []},
            "play": {"rate": 24000, "start_ns": t0_ns, "samples": int(dur * 24000), "latency_ms_est": 80},
            "stop_reason": reason, "errors": []}
    with open(os.path.join(d, "meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=1)
    out = [{"name": n, "bytes": os.path.getsize(os.path.join(d, n))} for n in sorted(os.listdir(d))]
    return {"ok": True, "id": c["id"], "dur_s": round(dur, 1), "bytes": sum(x["bytes"] for x in out), "files": out,
            "stop_reason": reason}


def rec_file_path(tid, name):
    tid = tid or ""
    if not tid or "/" in tid or "\\" in tid or tid.startswith("."):
        return None
    if name is None:
        return os.path.join(REC["dir"], tid)
    if not name or "/" in name or "\\" in name or name.startswith("."):
        return None
    return os.path.join(REC["dir"], tid, name)


def rec_takes():
    out = []
    root = REC["dir"]
    cur = REC["cur"]["id"] if REC["cur"] else None
    for tid in sorted(os.listdir(root)) if root and os.path.isdir(root) else []:
        d = os.path.join(root, tid)
        if not os.path.isdir(d) or tid.startswith("."):
            continue
        files = [{"name": n, "bytes": os.path.getsize(os.path.join(d, n))} for n in sorted(os.listdir(d))
                 if os.path.isfile(os.path.join(d, n))]
        dur = None
        try:
            with open(os.path.join(d, "meta.json"), encoding="utf-8") as f:
                m = json.load(f)
            ends = [x.get("end_ns") or 0 for x in m.get("files") or []]
            if ends:
                dur = round((max(ends) - m.get("t0_elapsed_ns", 0)) / 1e9, 1)
        except (OSError, ValueError):
            pass
        if tid == cur:
            dur = rec_cur_view()["dur_s"]
        out.append({"id": tid, "dur_s": dur, "bytes": sum(x["bytes"] for x in files), "files": files, "complete": tid != cur})
    return out


def lan_view():
    """/ear/rec/wifi、/ear/rec/status 里的 lan_* 字段（Wi-Fi 开着且连上了才有值）。"""
    if not REC["wifi_on"] or REC["lan"] not in ("ok", "dead"):
        return {"lan_ip": None, "lan_url": None, "lan_ssid": None}
    port = REC["lan_port"] if REC["lan"] == "ok" else REC["lan_dead_port"]
    return {"lan_ip": "127.0.0.1", "lan_url": f"http://127.0.0.1:{port}/f?tok={REC['lan_tok']}", "lan_ssid": "mock-home"}


def lan_up():
    """起假眼镜 HTTP（只起一次，之后靠 wifi_on 开关）；dead 模式另占一个没人听的口。"""
    if REC["lan_srv"] is None:
        srv = ThreadingHTTPServer(("127.0.0.1", 0), LanH)
        srv.daemon_threads = True
        REC["lan_srv"], REC["lan_port"] = srv, srv.server_address[1]
        threading.Thread(target=srv.serve_forever, name="mock-lan", daemon=True).start()
    if REC["lan_dead_port"] is None:
        sk = socket.socket()
        sk.bind(("127.0.0.1", 0))
        REC["lan_dead_port"] = sk.getsockname()[1]
        sk.close()


PAGE = {"im": None, "n": 0, "blocks": []}     # 自定义页：镜片上现在的亮度图


class LanH(BaseHTTPRequestHandler):
    """假眼镜录像 HTTP（GlassEar RecNet 8849 口）：/ping、/f?tok=&id=&name=，Range → 206，Connection: close。"""
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        if S.get("verbose"):
            super().log_message(fmt, *args)

    def _drop(self):
        self.close_connection = True
        try:
            self.connection.shutdown(2)
        except OSError:
            pass

    def _reply(self, code, obj):
        b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(b)
        self.close_connection = True

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = {k: v[-1] for k, v in urllib.parse.parse_qs(u.query, keep_blank_values=True).items()}
        if not REC["wifi_on"] or REC["lan"] != "ok":
            return self._drop()                    # 眼镜 Wi-Fi 关了 / 掉了：连上就断
        if q.get("tok") != REC["lan_tok"]:
            return self._reply(403, {"ok": False, "code": "TOKEN"})
        if u.path == "/ping":
            return self._reply(200, {"ok": True, "app_ver": "mock 0.5.5"})
        if u.path != "/f":
            return self._reply(404, {"ok": False, "code": "NO_PATH"})
        fp = rec_file_path(q.get("id"), q.get("name"))
        if fp is None or not os.path.isfile(fp):
            return self._reply(404, {"ok": False, "code": "NO_FILE"})
        with open(fp, "rb") as f:
            data = f.read()
        size = len(data)
        a, e, ranged = 0, size - 1, False
        m = re.match(r"bytes=(\d+)-(\d*)$", (self.headers.get("Range") or "").strip())
        if m:
            a = int(m.group(1))
            e = min(size - 1, int(m.group(2))) if m.group(2) else size - 1
            ranged = True
            if a >= size and size > 0:
                return self._reply(416, {"ok": False, "code": "RANGE"})
        body = data[a:e + 1] if size else b""
        with LOCK:
            REC["lan_files"] += 1
            down = 0 <= REC["lan_down_after"] < REC["lan_files"]
            cut = REC["lan_cut_after"] if REC["lan_cut_n"] > 0 and REC["lan_cut_after"] < len(body) and not down else 0
            if cut:
                REC["lan_cut_n"] -= 1
            REC["lan_gets"].append({"id": q.get("id"), "name": q.get("name"), "start": a, "code": 206 if ranged else 200,
                                    "dropped": down, "cut": cut})
        if down:
            REC["wifi_on"] = False                 # 眼镜 Wi-Fi 掉了：之后的请求也连不上
            return self._drop()
        self.send_response(206 if ranged else 200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Connection", "close")
        if ranged:
            self.send_header("Content-Range", f"bytes {a}-{e}/{size}")
        self.send_header("X-File-Bytes", str(size))
        self.end_headers()
        self.wfile.write(body[:cut] if cut else body)
        self.wfile.flush()
        if cut:
            self._drop()
        self.close_connection = True


class _CountW:
    """包住 wfile 记发出的字节数（状态行 + 头 + 正文）。"""

    def __init__(self, w):
        self.w, self.n = w, 0

    def write(self, b):
        self.n += len(b)
        return self.w.write(b)

    def flush(self):
        return self.w.flush()

    def __getattr__(self, k):
        return getattr(self.w, k)


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        super().setup()
        self.wfile = _CountW(self.wfile)

    def log_message(self, fmt, *args):
        if S.get("verbose"):
            super().log_message(fmt, *args)

    def _send(self, code, ctype, data, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _stream_gemini(self, model, body):
        """假 Gemini 流式（SSE）：首字等 GEMINI["first_ms"]，之后每 80ms 一段；HTTP/1.0 发完就关连接。"""
        t_rx = time.time()
        sysd = "".join(p.get("text", "") for p in ((body.get("systemInstruction") or {}).get("parts") or []))
        if "漫游" in sysd.split("\n", 1)[0]:
            return self._stream_walk(model, body, t_rx)
        if "「慢脑」" in sysd[:40]:          # 对话中的慢脑（[deep] provider = gemini）回 JSON
            utext = "".join(p.get("text", "") for c in body.get("contents") or [] for p in c.get("parts") or [])
            lines, text, _r = fake_ds_lines({"messages": [{"role": "system", "content": sysd}, {"role": "user", "content": utext}]})
        else:
            lines, text = fake_prompter_lines(body)
        full = "\n".join(lines)
        c2 = max(6, len(lines[0]) + 1)          # 三段互不重叠：前 6 字 / 第一行剩下的 / 其余
        pieces = [full] if lines == ["跳过"] else [full[:6], full[6:c2], full[c2:]]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        time.sleep(GEMINI["first_ms"] / 1000.0)
        t_first = time.time()
        for i, pc in enumerate(pieces):
            if not pc:
                continue
            d = {"candidates": [{"content": {"parts": [{"text": pc}], "role": "model"}}], "modelVersion": f"mock-{model}"}
            if i == len(pieces) - 1:
                d["candidates"][0]["finishReason"] = "STOP"
                d["usageMetadata"] = {"promptTokenCount": 520, "candidatesTokenCount": 20}
            try:
                self.wfile.write(b"data: " + json.dumps(d, ensure_ascii=False).encode("utf-8") + b"\r\n\r\n")
                self.wfile.flush()
            except OSError:
                break
            time.sleep(0.08)
        with LOCK:
            GEMINI["calls"].append({"at": time.strftime("%H:%M:%S"), "t": t_rx, "t_first": t_first, "kind": "prompter",
                                    "model": model, "with_image": False, "chars": len(text), "out": full})
        print(f"[mock] 假 Gemini 流式提词 → {full!r}", flush=True)

    def _stream_walk(self, model, body, t_rx):
        """假 Gemini 漫游：同提词那样 SSE 分段流出，「说：」那行拆成几段（测边出边念）。"""
        lines, text = fake_walk_lines(body)
        full = "\n".join(lines)
        cut = [0, len(lines[0]) + 1, len(lines[0]) + 8, len(lines[0]) + 18, len(full)]
        pieces = [full[a:b] for a, b in zip(cut, cut[1:]) if full[a:b]]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        time.sleep(GEMINI["first_ms"] / 1000.0)
        t_first = time.time()
        for i, pc in enumerate(pieces):
            d = {"candidates": [{"content": {"parts": [{"text": pc}], "role": "model"}}], "modelVersion": f"mock-{model}"}
            if i == len(pieces) - 1:
                d["candidates"][0]["finishReason"] = "STOP"
                d["usageMetadata"] = {"promptTokenCount": 900, "candidatesTokenCount": 30}
            try:
                self.wfile.write(b"data: " + json.dumps(d, ensure_ascii=False).encode("utf-8") + b"\r\n\r\n")
                self.wfile.flush()
            except OSError:
                break
            time.sleep(0.08)
        parts = ((body.get("contents") or [{}])[0].get("parts")) or []
        with LOCK:
            GEMINI["calls"].append({"at": time.strftime("%H:%M:%S"), "t": t_rx, "t_first": t_first, "kind": "walk",
                                    "model": model, "with_image": any("inline_data" in p for p in parts),
                                    "chars": len(text), "out": full})
        print(f"[mock] 假 Gemini 漫游 → {full!r}", flush=True)

    def _location(self, q):
        """GET /location：按 LOC 回假坐标（同 GlassPhone 0.7.1 契约：成功 ok=true；失败 ok=false + err，TIMEOUT 时带 stale）。"""
        with LOCK:
            L = dict(LOC)
            LOC["calls"].append({"t": time.time(), "max_age_s": q.get("max_age_s"), "timeout_ms": q.get("timeout_ms")})
        if L["delay_ms"]:
            time.sleep(min(float(L["delay_ms"]), float(q.get("timeout_ms") or 4000)) / 1000)
        fix = {"lat": round(L["lat"], 6), "lon": round(L["lon"], 6), "age_s": L["age_s"], "provider": L["provider"]}
        if L["acc"] is not None:
            fix["acc_m"] = L["acc"]
        if L["err"]:
            o = {"ok": False, "err": L["err"], "message": f"mock：{L['err']}", "waited_ms": int(float(q.get("timeout_ms") or 4000))
                 if L["err"] == "TIMEOUT" else 0}
            if L["err"] == "TIMEOUT" and L["stale_age_s"] is not None:
                o["stale"] = dict(fix, age_s=L["stale_age_s"])
            return o
        o = dict(fix, ok=True, how="last" if (L["age_s"] or 0) <= float(q.get("max_age_s") or 30) else "fresh", waited_ms=5)
        if L["speed"] is not None:
            o["speed_mps"] = L["speed"]
        if L["addr"]:
            o["addr"] = L["addr"]
        return o

    def _roll(self, roll, q):
        """GlassPhone 0.6.0 / GlassEar 0.4.0 的 roll（按契约模拟）。"""
        now = time.time()
        with LOCK:
            if roll is None or not (roll.get("lines") or roll.get("note")):
                shown, seq = "", (roll or {}).get("seq", ROLL["seq"])
            else:
                seq = int(roll.get("seq", 0))
                if seq < ROLL["seq"] and now - ROLL["t"] <= 5:
                    ROLL["dropped"] += 1
                    return self._json({"ok": True, "code": "OK", "roll_seq": ROLL["seq"], "roll_dropped": True, "content_w": 448})
                lines, cur, n = roll.get("lines") or [], int(roll.get("cur", 0)), int(roll.get("max_lines", 4))
                note = (roll.get("note") or [])[:2]
                shown = "\n".join(list(note) + lines[cur:cur + n])
            ROLL["seq"], ROLL["t"] = seq, now
            ROLL["frames"].append({"t": now, "roll": roll, "wait_ms": q.get("wait_ms")})
            DISPLAY["roll"] = roll
            DISPLAY["fast"], DISPLAY["slow"], DISPLAY["shown"] = shown, "", shown
            DISPLAY["history"].append({"at": time.strftime("%H:%M:%S"), "t": now, "payload": {"roll": roll}, "shown": shown})
        print(f"[mock] 镜片 roll ← {json.dumps(roll, ensure_ascii=False)[:200]}", flush=True)
        size = int((roll or {}).get("size_sp") or 21)
        out = {"ok": True, "code": "OK", "content_w": 448, "fast_px": 30, "roll_px": min(size, 21), "roll_cols_fit": 21}
        if str(q.get("wait_ms")) != "0":
            out["roll_seq"] = ROLL["seq"]
        return self._json(out)

    def _speak(self, q):
        """/_mock/speak：Mac say 合成一句，从现在起叠进声道（我：主人声道 + 全场；对方：只全场）。"""
        import array
        import subprocess
        import tempfile
        who, text = q.get("who", "me"), q.get("text", "")
        voice = "Eddy (中文（中国大陆）)" if who == "me" else "Tingting"
        fd, path = tempfile.mkstemp(suffix=".wav")
        os.close(fd)
        try:
            cmd = ["/usr/bin/say", "-v", voice, "-o", path, "--file-format=WAVE", "--data-format=LEI16@16000"]
            if q.get("rate"):
                cmd += ["-r", str(q["rate"])]
            subprocess.run(cmd + [text], check=True, capture_output=True, timeout=30)
            pcm = load_pcm(path)
        finally:
            os.remove(path)
        a = array.array("h")
        a.frombytes(pcm)

        def scaled(db):
            import math
            rms = math.sqrt(sum(x * x for x in a[::4]) / max(1, len(a[::4]))) or 1.0
            g = 32768 * 10 ** (db / 20) / rms
            return array.array("h", (max(-32768, min(32767, int(x * g))) for x in a)).tobytes()
        ear = scaled(-38.0 if who == "me" else -44.0)
        own = scaled(-25.0) if who == "me" else b""
        start = stream_pos() + int(0.05 * BPS) // 2 * 2
        if q.get("after") in OV_END:          # 排在某人上一句后面（offset_s 可负 = 抢话重叠）：合成耗时不再变成停顿
            start = max(start, OV_END[q["after"]] + int(float(q.get("offset_s", 0.2)) * BPS) // 2 * 2)
        with LOCK:
            OVERLAY.append((start, ear, own))
            OV_END[who] = start + len(pcm)
        secs = len(pcm) / BPS
        han = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
        print(f"[mock] 合成{('我' if who == 'me' else '对方')}说「{text}」{secs:.1f} 秒（{han / max(secs, 0.1):.1f} 字/秒）", flush=True)
        return self._json({"ok": True, "seconds": round(secs, 2), "cps": round(han / max(secs, 0.1), 2), "start_pos": start,
                           "starts_in_s": round((start - stream_pos()) / BPS, 2)})

    def _stream_fastllm(self, body):
        """假快模型流式（OpenAI 兼容 SSE）：首字等 FASTLLM["first_ms"]，之后每 40ms 一段，最后 usage + [DONE]。"""
        t_rx = time.time()
        if FASTLLM["fail"] > 0:
            FASTLLM["fail"] -= 1
            return self._json({"error": {"message": "假快模型故意报错"}}, code=500)
        msgs = body.get("messages") or []
        if msgs and "漫游" in (msgs[0].get("content") or "").split("\n", 1)[0]:
            return self._stream_fastllm_walk(body, t_rx)
        lines, text, route = fake_ds_lines(body)
        thinking = (body.get("thinking") or {}).get("type")
        assert thinking == "disabled" or (route == "deep" and thinking == "enabled"), "快模型请求没关思考"
        full = "\n".join(lines)
        pieces = [full] if lines == ["跳过"] else [full[:4], full[4:9], full[9:]]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        time.sleep(FASTLLM["first_ms"] / 1000.0)
        t_first = time.time()
        try:
            if thinking == "enabled":            # 慢脑：先流几段思考
                for rc in ("先看对方在问什么", "，再想下一步"):
                    d = {"choices": [{"index": 0, "delta": {"reasoning_content": rc}, "finish_reason": None}], "model": "fast-model"}
                    self.wfile.write(b"data: " + json.dumps(d, ensure_ascii=False).encode("utf-8") + b"\n\n")
                    self.wfile.flush()
                    time.sleep(0.05)
                pieces = [full]
            for pc in pieces:
                if pc:
                    d = {"choices": [{"index": 0, "delta": {"content": pc}, "finish_reason": None}], "model": "fast-model"}
                    self.wfile.write(b"data: " + json.dumps(d, ensure_ascii=False).encode("utf-8") + b"\n\n")
                    self.wfile.flush()
                    time.sleep(0.04)
            u = {"choices": [], "usage": {"prompt_tokens": 700, "prompt_cache_hit_tokens": 384, "prompt_cache_miss_tokens": 316,
                                          "completion_tokens": 12}}
            self.wfile.write(b"data: " + json.dumps(u).encode("utf-8") + b"\n\ndata: [DONE]\n\n")
            self.wfile.flush()
        except OSError:
            pass
        with LOCK:
            GEMINI["calls"].append({"at": time.strftime("%H:%M:%S"), "t": t_rx, "t_first": t_first, "kind": "prompter",
                                    "provider": "fastllm", "route": route, "model": body.get("model"), "with_image": False,
                                    "chars": len(text), "out": full})
        print(f"[mock] 假快模型流式提词（{route}）→ {full!r}", flush=True)

    def _stream_fastllm_walk(self, body, t_rx):
        """假快模型漫游回话（不看画面的回话走快模型）：同 fake_walk_lines，但不写「看见」那行（没附图），OpenAI 格式流出。"""
        msgs = body.get("messages") or []
        user = msgs[-1].get("content", "") if msgs else ""
        lines, text = fake_walk_lines({"contents": [{"parts": [{"text": user}]}]})
        lines = [x for x in lines if not x.startswith("看见")] or lines
        full = "\n".join(lines)
        pieces = [full[i:i + 6] for i in range(0, len(full), 6)]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        time.sleep(FASTLLM["first_ms"] / 1000.0)
        t_first = time.time()
        try:
            for pc in pieces:
                d = {"choices": [{"index": 0, "delta": {"content": pc}, "finish_reason": None}], "model": "fast-model"}
                self.wfile.write(b"data: " + json.dumps(d, ensure_ascii=False).encode("utf-8") + b"\n\n")
                self.wfile.flush()
                time.sleep(0.04)
            u = {"choices": [], "usage": {"prompt_tokens": 1500, "prompt_cache_hit_tokens": 1024, "prompt_cache_miss_tokens": 476,
                                          "completion_tokens": 25}}
            self.wfile.write(b"data: " + json.dumps(u).encode("utf-8") + b"\n\ndata: [DONE]\n\n")
            self.wfile.flush()
        except OSError:
            pass
        with LOCK:
            GEMINI["calls"].append({"at": time.strftime("%H:%M:%S"), "t": t_rx, "t_first": t_first, "kind": "walk",
                                    "provider": "fastllm", "model": body.get("model"), "with_image": False,
                                    "chars": len(text), "out": full})
        print(f"[mock] 假快模型漫游 → {full!r}", flush=True)

    def _json(self, obj, code=200):
        self._send(code, "application/json; charset=utf-8", json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n > 0 else b""

    def do_GET(self):
        self._counted("GET")

    def do_POST(self):
        self._counted("POST")

    def _counted(self, method):
        kind = getattr(self.server, "kind", "usb")
        w0 = self.wfile.n
        rx0 = len(self.requestline) + 2 + len(str(self.headers)) + int(self.headers.get("Content-Length") or 0)
        try:
            self._route(method)
        finally:
            path = urllib.parse.urlparse(self.path).path
            if not path.startswith("/_mock"):
                count(kind, path, rx0, self.wfile.n - w0)

    def _not_found(self):
        routes = ["GET  /status", "GET  /events?since=N", "POST /photo?w=&h=&q=", "GET  /ear/last?seconds=N",
                  "GET  /audio/last?seconds=N"]
        if S["legacy"]:
            routes.append("POST /text  body={\"text\":..}")
        else:
            routes += ["POST /text  body={\"text\":..} 或 {\"fast\":..,\"slow\":..}" +
                       (" 或 {\"roll\":{seq,lines,cur,done,max_lines,size_sp,note}}" if ROLL["on"] else "") +
                       (" roll deep note_tag" if HUD["on"] else ""), "GET  /ear/since?pos=N",
                       "GET  /audio/since?pos=N", "POST /ear/say {\"text\"}", _pq_route()]
            if S.get("v052"):
                routes += ["GET  /events?since=0[&limit=500&wait_ms=0]", "GET  /remote", "POST /ear/relaunch", "POST /photo/cancel"]
            routes.append("POST /page?seq=&x=&y=&w=&h=&key=  body=PNG")
            if HUD["on"]:
                routes.append("POST /hud[?wait_ms=1500]  body={\"hud\":{skin,mode,status,gauge,tags,caption,see,radar,tele,boot}}")   # 照真 App GlassHttp.kt 原样写（「body=」前有两个空格，大脑要认得出 /hud）
            if LOC["on"]:
                routes.append("GET  /location[?max_age_s=30&timeout_ms=4000]   0.7.1 手机定位")
            if CAM["on"]:
                # 照真 App GlassHttp.kt 原文（GET 真手机 404 routes 核对过；大脑按「/ear/cam」「/ear/frame」「hires=1」认能力）
                routes += ["POST /ear/cam?on=1&owner=walk[&fps=1&w=640&h=480&q=60&thr=0.15&keep_s=5&kbps=200&rot=auto&lease_s=60&hi_ready=0&hi_w=1920&hi_h=1080&hi_q=80&wait_ms=2500]   0.7.4 眼镜连续取帧（GlassEar ≥ 0.5.3，只在眼镜界面前台时开相机）：按 owner 引用计数，on=0&owner=walk 释放，owner=* 全部释放，全部释放才关相机；kick=1 下一帧立刻传；不给 on = 只改参数；参数冲突按「要求高的说了算」合并；lease_s 内没碰（/ear/cam 或 /ear/frame?owner=）自动释放；眼镜太老回 code=GLASS_UNSUPPORTED；回 cam（眼镜状态 + 持有者 + 拼帧统计）",
                           "GET  /ear/cam   0.7.4 连续取帧状态：glass_state（off / paused_bg / no_perm / starting / running / waiting_retry）、glass_reason、glass（眼镜整份：已传帧数、重试、跳过原因、hires…）、holders、frames（手机拼帧统计）",
                           "GET  /ear/frame?after=<seq>&wait_ms=3000[&owner=walk&epoch=…]   0.7.4 最新一帧 JPEG（比 after 新才回，没有就长轮询等，最多 25000；等不到回 204）；头 X-Frame-Seq / X-Frame-Epoch（手机 App 重启会变，变了 after 从头算）/ X-Frame-At（眼镜拍到的毫秒）/ X-Frame-Rx-At / X-Server-Time / X-Frame-Why（first|change|keep|force）/ X-Frame-Diff / X-Frame-W / X-Frame-H / X-Frame-Q / X-Cam-State / X-Cam-Holders",
                           "GET  /ear/frame?hires=1[&w=1920&h=1080&q=80&wait_ms=12000&owner=scene]   0.7.4 相机开着时按需拍一张高清（同一相机会话的第二路 JPEG，不放快门声、不弹缩略图；w/h 是传感器方向，转正后是竖图）；回 image/jpeg + X-Hires-Id / X-Frame-W / X-Frame-H / X-Rotated-By / X-Hires-Ms；失败 JSON：CAM_OFF / CAM_NOT_RUNNING / HIRES_BUSY / HIRES_FAILED / GLASS_UNSUPPORTED / TIMEOUT"]
            if REC["on"]:
                routes += ["POST /ear/rec/start?w=1280&h=720&fps=30&kbps=6000&hud=1&hud_fps=15&seg_s=60&max_min=40&tag=   0.7.6 第一视角录像",
                           "POST /ear/rec/stop", "GET  /ear/rec/status", "GET  /ear/rec/list",
                           "GET  /ear/rec/file?id=&name=[&via=auto|lan|p2p|link]   " +
                           ("支持 Range: bytes=N-" if REC["range"] else "不支持 Range") + "；头 X-Pull-Via、X-File-Bytes",
                           "POST /ear/rec/delete?id=", "POST /ear/rec/p2p_down",
                           "POST /ear/rec/wifi  body {\"on\":true} 打开眼镜 Wi-Fi 连已存的家里 Wi-Fi，回 lan_url（Mac 同网直接 GET <lan_url>&id=&name=，支持 Range）；{\"on\":false} 关回去"]
        self._json({"ok": False, "code": "NOT_FOUND", "message": f"没有 {self.command} {self.path}", "routes": routes}, 404)

    # ---------------------------------------------------------------- --cam
    def _cam_status(self):
        now = time.time()
        hs = [{"owner": k, "lease_s": v["lease_s"], "touch_age_ms": int((now - v["touch"]) * 1000), "params": v["params"]}
              for k, v in CAM["holders"].items()]
        return {"glass_state": CAM["state"], "glass_reason": CAM["reason"], "wanted": bool(CAM["holders"]), "holders": hs,
                "glass": {"state": CAM["state"], "reason": CAM["reason"], "sent": CAM["sent"], "want": bool(CAM["holders"]),
                          "holders": list(CAM["holders"])},
                "frames": {"seq": CAM["seq"], "epoch": CAM["epoch"], "hires": CAM["hires"]}, "glass_ver": CAM["ver"]}

    def _frame_headers(self, fr):
        h = {"X-Server-Time": str(int(time.time() * 1000)), "X-Frame-Epoch": str(CAM["epoch"]), "X-Cam-State": CAM["state"],
             "X-Cam-Wanted": "1" if CAM["holders"] else "0", "X-Cam-Holders": ",".join(CAM["holders"]),
             "X-Latest-Seq": str(CAM["seq"])}
        if fr is not None:
            h.update({"X-Frame-Seq": str(fr["seq"]), "X-Frame-At": str(fr["ts"]), "X-Frame-Rx-At": str(fr["rx"]),
                      "X-Frame-Why": fr["why"], "X-Frame-Diff": str(fr["diff"]), "X-Frame-W": "480", "X-Frame-H": "640",
                      "X-Frame-Q": "60", "X-Frame-Xfer-Ms": "350"})
        return h

    def _send_h(self, code, ctype, body, headers):
        return self._send(code, ctype, body, headers)

    def _cam_route(self, path, method, q):
        if path == "/ear/cam":
            if method != "POST":
                with CAM_CV:
                    return self._json({"ok": True, "cam": self._cam_status()})
            owner = q.get("owner") or "default"
            on = q.get("on")
            with CAM_CV:
                CAM["cmds"].append({"t": time.time(), "owner": owner, "on": on, "kick": q.get("kick"),
                                    "params": {k: v for k, v in q.items() if k not in ("owner", "on", "kick", "wait_ms")}})
                if CAM["unsupported"]:
                    return self._json({"ok": False, "code": "GLASS_UNSUPPORTED", "message": "眼镜端 GlassEar 版本太老（mock）",
                                       "cam": self._cam_status()})
                if on in ("1", "true"):
                    lease = float(q.get("lease_s", 60))
                    if not CAM["holders"]:
                        CAM["start_at"] = time.time()      # 相机从关到开，先 starting（starting_s 秒）
                    old = CAM["holders"].get(owner)
                    CAM["holders"][owner] = {"params": {k: v for k, v in q.items() if k not in ("owner", "on", "kick", "wait_ms")},
                                             "touch": time.time(), "lease_s": lease if old is None or "lease_s" in q else old["lease_s"]}
                elif on in ("0", "false"):
                    if owner == "*" or q.get("all") in ("1", "true"):
                        CAM["holders"].clear()
                    else:
                        CAM["holders"].pop(owner, None)
                elif owner in CAM["holders"]:
                    CAM["holders"][owner]["touch"] = time.time()
                if q.get("kick") in ("1", "true"):
                    CAM["kick"] = True
                _cam_state_locked()
                CAM_CV.notify_all()
                return self._json({"ok": True, "owner": owner, "cam": self._cam_status()})
        if path == "/ear/frame":
            owner = q.get("owner")
            if q.get("hires") == "1":
                # 照真 App（GlassService.earHires + CamStream.requestHires）——先续租；没持有者 CAM_OFF；
                # 眼镜不在 running / starting 回 CAM_NOT_RUNNING「cam_<state>（reason）」；上一张没出完 HIRES_BUSY；starting 时接下、开好再拍；
                # w / h 是传感器方向，回来转正成竖图；q 照给
                t0 = time.time()
                wait = min(30.0, max(1.0, float(q.get("wait_ms", 12000)) / 1000))
                w_, h_ = int(float(q.get("w", 1920))), int(float(q.get("h", 1080)))
                qq = int(float(q.get("q", 80)))
                with CAM_CV:
                    for k, v in CAM["holders"].items():
                        if not owner or k == owner:
                            v["touch"] = t0
                    _cam_state_locked()
                    CAM["hires_log"].append({"t": t0, "owner": owner, "w": w_, "h": h_, "q": qq, "state": CAM["state"]})
                    if CAM["unsupported"]:
                        return self._json({"ok": False, "code": "GLASS_UNSUPPORTED", "message": "未知指令 cam（mock 老眼镜）"}, 502)
                    if not CAM["holders"]:
                        return self._json({"ok": False, "code": "CAM_OFF",
                                           "message": "相机没开：先 POST /ear/cam?on=1&owner=…（高清帧从开着的相机会话里拍）",
                                           "cam": self._cam_status()}, 409)
                    if CAM["state"] not in ("running", "starting"):
                        return self._json({"ok": False, "code": "CAM_NOT_RUNNING", "message": f"cam_{CAM['state']}（{CAM['reason']}）",
                                           "cam": self._cam_status()}, 409)
                    if t0 < CAM["hires_busy_until"]:
                        return self._json({"ok": False, "code": "HIRES_BUSY", "message": "hires_busy（上一张高清还没出完）",
                                           "cam": self._cam_status()}, 409)
                    CAM["hires"] += 1
                    hid = CAM["hires"]
                    delay, fail = CAM["hires_delay_s"], CAM["hires_fail"]
                    CAM["hires_busy_until"] = t0 + delay
                while True:                                   # starting：等开好再拍（真眼镜 session 建好后接着拍）
                    with CAM_CV:
                        _cam_state_locked()
                        st = CAM["state"]
                    if st != "starting" or time.time() - t0 >= wait:
                        break
                    time.sleep(0.05)
                if st not in ("running", "starting"):
                    with CAM_CV:
                        CAM["hires_busy_until"] = 0.0
                    return self._json({"ok": False, "code": "HIRES_FAILED", "message": f"cam_stopped：{st}"}, 502)
                left = wait - (time.time() - t0)
                if fail or delay > left:
                    time.sleep(max(0.0, min(delay, left)) if not fail else 0.05)
                    if fail == "HIRES_FAILED":
                        with CAM_CV:
                            CAM["hires_busy_until"] = 0.0
                        return self._json({"ok": False, "code": "HIRES_FAILED", "message": "capture_failed（mock）", "hid": hid}, 502)
                    return self._json({"ok": False, "code": "TIMEOUT", "hid": hid,
                                       "message": f"高清帧 {int((time.time() - t0) * 1000)}ms 没传回来（眼镜可能还在传，大图在蓝牙上要几秒）"}, 504)
                time.sleep(delay)
                size = (h_, w_) if w_ >= h_ else (w_, h_)     # 转正后竖图
                data = _cam_jpeg(size, qq)
                now_ms = int(time.time() * 1000)
                with CAM_CV:
                    CAM["hires_busy_until"] = 0.0
                    h = self._frame_headers(None)
                h.update({"X-Hires-Id": str(hid), "X-Frame-Why": "hires", "X-Frame-W": str(size[0]), "X-Frame-H": str(size[1]),
                          "X-Frame-Q": str(qq), "X-Rotated-By": "glass", "X-Frame-At": str(now_ms - 300), "X-Frame-Rx-At": str(now_ms),
                          "X-Hires-Ms": str(int((time.time() - t0) * 1000)), "X-Frame-Xfer-Ms": str(int(delay * 1000))})
                return self._send_h(200, "image/jpeg", data, h)
            wait = min(25.0, float(q.get("wait_ms", 0)) / 1000)
            after = int(float(q.get("after"))) if q.get("after") not in (None, "") else -1
            ep = q.get("epoch")
            deadline = time.time() + wait
            with CAM_CV:
                if ep and int(float(ep)) != CAM["epoch"]:
                    after = -1
                now = time.time()
                if owner:
                    if owner in CAM["holders"]:
                        CAM["holders"][owner]["touch"] = now
                else:
                    for v in CAM["holders"].values():
                        v["touch"] = now
                while True:
                    fr = CAM["latest"]
                    if fr is not None and (after < 0 or fr["seq"] > after):
                        h = self._frame_headers(fr)
                        return self._send_h(200, "image/jpeg", fr["data"], h)
                    left = deadline - time.time()
                    if left <= 0:
                        return self._send_h(204, "text/plain", b"", self._frame_headers(None))
                    CAM_CV.wait(min(left, 0.5))
        if path == "/_mock/cam":
            with CAM_CV:
                if method == "POST":
                    if q.get("fail"):
                        CAM["fail"] = q["fail"]
                        CAM["fail_until"] = time.time() + float(q.get("secs", 5))
                    for k in ("gen_s", "preempt_s"):
                        if k in q:
                            CAM[k] = float(q[k])
                    if "unsupported" in q:
                        CAM["unsupported"] = q["unsupported"] in ("1", "true")
                    if "lease_s" in q:
                        CAM["lease_override"] = float(q["lease_s"])
                    # 
                    if "bg" in q:
                        bg = q["bg"] in ("1", "true")
                        if CAM["bg"] and not bg:
                            CAM["start_at"] = time.time()     # 亮屏回前台：眼镜重新开相机
                        CAM["bg"] = bg
                    for k in ("starting_s", "hires_delay_s"):
                        if k in q:
                            CAM[k] = float(q[k])
                    if "hires_fail" in q:
                        CAM["hires_fail"] = q["hires_fail"]
                    if "age_latest_s" in q and CAM["latest"] is not None:
                        back = int(float(q["age_latest_s"]) * 1000)
                        CAM["latest"] = dict(CAM["latest"], rx=int(time.time() * 1000) - back, ts=int(time.time() * 1000) - back)
                    if q.get("restart") == "1":
                        CAM["holders"].clear()
                        CAM["epoch"] = int(time.time() * 1000) + 1
                        CAM["seq"] = 0
                        CAM["latest"] = None
                    _cam_state_locked()
                    CAM_CV.notify_all()
                return self._json({"ok": True, "cam": self._cam_status(), "cmds": CAM["cmds"][-100:],
                                   "photo_while_cam": CAM["photo_while_cam"], "photo_while_running": CAM["photo_while_running"],
                                   "hires_log": CAM["hires_log"][-100:], "fail": CAM["fail"],
                                   "fail_left_s": max(0.0, CAM["fail_until"] - time.time())})
        return None

    # ---------------------------------------------------------------- --rec
    def _rec_route(self, path, method, q):
        q = {k: v[-1] for k, v in urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query, keep_blank_values=True).items()}
        with LOCK:
            REC["calls"].append({"t": round(time.time(), 3), "method": method, "path": path, "q": q,
                                 "token": bool(self.headers.get("X-Glass-Token")), "range": self.headers.get("Range")})
        if path == "/_mock/rec":
            if method == "POST":
                if "range" in q:
                    REC["range"] = q["range"] == "1"
                if "fail" in q:
                    REC["fail"] = q["fail"]
                if "cut_after" in q:
                    REC["cut_after"] = int(q["cut_after"])
                    REC["cut_n"] = int(q.get("cut_n", 1))
                if "lan" in q:
                    REC["lan"] = q["lan"]
                for k in ("lan_cut_after", "lan_cut_n", "lan_down_after"):
                    if k in q:
                        REC[k] = int(q[k])
                if q.get("reset") == "1":
                    REC["calls"].clear()
                    REC["gets"].clear()
                    REC["wifi_calls"].clear()
                    REC["lan_gets"].clear()
                    REC.update(wifi_on=False, lan_files=0)
            return self._json({"ok": True, **{k: REC[k] for k in ("range", "fail", "cut_after", "cut_n", "calls", "gets", "lan",
                                                                   "wifi_on", "wifi_calls", "lan_gets", "lan_cut_after",
                                                                   "lan_cut_n", "lan_down_after")},
                               "cur": rec_cur_view()})
        if path == "/ear/rec/start" and method == "POST":
            if REC["cur"] is not None:
                return self._json({"ok": False, "code": "BUSY", "id": REC["cur"]["id"]})
            if REC["fail"] == "CAM":
                return self._json({"ok": False, "code": "CAM", "err": "相机打不开（模拟）"})
            return self._json(rec_start(q))
        if path == "/ear/rec/stop" and method == "POST":
            if REC["cur"] is None:
                return self._json({"ok": False, "code": "IDLE"})
            return self._json(rec_stop("user"))
        if path == "/ear/rec/status":
            cur = rec_cur_view()
            return self._json({"ok": True, "recording": cur is not None, "id": cur and cur["id"], "dur_s": cur and cur["dur_s"],
                               "bytes": cur and cur["bytes"], "seg": cur and cur["seg"], "free_mb": 20480, "bat_pct": 80,
                               "hud": bool(cur and cur["hud"]), "mic_live": True, "errors": [], "pull_via": "bt", "pull_kbps": 0,
                               **lan_view()})
        if path == "/ear/rec/wifi":
            if method != "POST":
                return self._json({"ok": False, "code": "BAD_REQ", "message": "用 POST"}, 400)
            try:
                b = json.loads((getattr(self, "_req_body", b"") or b"").decode("utf-8").strip() or "null")
            except ValueError:
                b = None
            if not isinstance(b, dict):
                return self._json({"ok": False, "code": "BAD_REQ", "message": "请求体要 JSON：{\"on\":true} / {\"on\":false} / "
                                   "{\"ssid\":\"...\",\"pass\":\"...\"} / {\"off\":true}"}, 400)
            with LOCK:
                REC["wifi_calls"].append({k: ("***" if k == "pass" else v) for k, v in b.items()})
            if "on" in b:
                if not b["on"]:
                    REC["wifi_on"] = False
                    return self._json({"ok": True, "left": True})
                REC["wifi_on"] = True
                if REC["lan"] == "none":
                    return self._json({"ok": False, "code": "NO_LAN", "wifi_was_on": False,
                                       "err": "眼镜 Wi-Fi 开了，没连上已存的网络（模拟）"})
                lan_up()
                return self._json({"ok": True, **lan_view(), "up_ms": 2900, "wifi_was_on": False,
                                   "link": {"freq": 5805, "rssi": -48, "tx_mbps": 351}})
            if b.get("off"):
                REC["wifi_on"] = False
                return self._json({"ok": True, "left": True})
            if not str(b.get("ssid") or "").strip():
                return self._json({"ok": False, "code": "BAD_REQ", "err": "缺 ssid"})
            return self._json({"ok": True, "ssid": b["ssid"]})
        if path == "/ear/rec/list":
            return self._json({"ok": True, "takes": rec_takes()})
        if path == "/ear/rec/file":
            fp = rec_file_path(q.get("id"), q.get("name"))
            if fp is None or not os.path.isfile(fp):
                return self._json({"ok": False, "code": "NO_FILE", "message": f"没有 {q.get('id')}/{q.get('name')}"}, 404)
            with open(fp, "rb") as f:
                data = f.read()
            start = 0
            rng = self.headers.get("Range") or ""
            m = re.match(r"bytes=(\d+)-$", rng.strip())
            code, extra = 200, {"Accept-Ranges": "bytes" if REC["range"] else "none", "X-Pull-Via": q.get("via") or "link",
                                "X-File-Bytes": str(len(data))}
            if m and REC["range"]:
                start = int(m.group(1))
                if start >= len(data) and len(data) > 0:
                    return self._send(416, "application/json", b'{"ok":false,"code":"RANGE"}',
                                      {"Content-Range": f"bytes */{len(data)}"})
                code = 206
                extra["Content-Range"] = f"bytes {start}-{len(data) - 1}/{len(data)}"
            body = data[start:]
            with LOCK:
                REC["gets"].append({"id": q.get("id"), "name": q.get("name"), "start": start, "code": code})
                cut = REC["cut_after"] if REC["cut_n"] > 0 and REC["cut_after"] < len(body) else 0
                if cut:
                    REC["cut_n"] -= 1
            if cut:                                   # 只发一部分就断（Content-Length 还是全长）→ 客户端读到 IncompleteRead
                self.send_response(code)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(body)))
                for k, v in extra.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body[:cut])
                self.wfile.flush()
                self.close_connection = True
                try:
                    self.connection.shutdown(2)
                except OSError:
                    pass
                return None
            return self._send(code, "application/octet-stream", body, extra)
        if path == "/ear/rec/p2p_down" and method == "POST":
            return self._json({"ok": True})
        if path == "/ear/rec/delete" and method == "POST":
            tid = q.get("id") or ""
            if REC["cur"] is not None and REC["cur"]["id"] == tid:
                return self._json({"ok": False, "code": "BUSY", "id": tid})
            d = rec_file_path(tid, None)
            if d is None or not os.path.isdir(d):
                return self._json({"ok": False, "code": "NO_TAKE"})
            import shutil
            shutil.rmtree(d, ignore_errors=True)
            return self._json({"ok": True})
        return self._not_found()

    def _route(self, method):
        u = urllib.parse.urlparse(self.path)
        q = {k: v[-1] for k, v in urllib.parse.parse_qs(u.query).items()}
        path = u.path.rstrip("/") or "/"
        body = self._body() if method == "POST" else b""
        legacy = S["legacy"]
        new_only = ("/ear/since", "/audio/since", "/ear/say", "/ear/play")
        if legacy and path in new_only:
            return self._not_found()
        v052 = S.get("v052")
        if not v052 and path in ("/remote", "/ear/relaunch", "/photo/cancel"):
            return self._not_found()
        # 0.5.2 分级放行：「Tailscale」口要口令，/remote 只给「数据线」口
        if getattr(self.server, "kind", "usb") == "remote" and not path.startswith(("/_mock", "/v1beta", "/chat/completions")):
            if path == "/remote":
                return self._json({"ok": False, "code": "LOOPBACK_ONLY", "message": "/remote 只许数据线（回环）访问"}, 403)
            tok = self.headers.get("X-Glass-Token")
            if not tok:
                return self._json({"ok": False, "code": "NO_TOKEN", "message": "缺请求头 X-Glass-Token"}, 403)
            if tok != S.get("token"):
                return self._json({"ok": False, "code": "BAD_TOKEN", "message": "X-Glass-Token 不对"}, 403)
        codec = q.get("codec") if v052 else None
        kbps = int(float(q.get("kbps", 24)))
        if path.startswith("/ear/rec/") or path == "/_mock/rec":
            if not REC["on"] and path != "/_mock/rec":
                return self._not_found()
            self._req_body = body
            return self._rec_route(path, method, q)
        if path in ("/ear/cam", "/ear/frame", "/_mock/cam"):
            if not CAM["on"] and path != "/_mock/cam":
                return self._not_found()
            return self._cam_route(path, method, q)

        if path in ("/", "/status"):
            o = status_obj()
            if q.get("lite") == "1" and v052:
                o = {"app": f"mock_phone {GLASS['app_ver']}", "lite": True, "session": o["session"], "auto_reconnect": o["auto_reconnect"],
                     "glass_dev": o.get("glass_dev"), "events_last_seq": SEQ[0],
                     "ear": {"end_pos": GLASS["ear_frozen"] if GLASS["ear_frozen"] is not None else stream_pos(),
                             "wanted": GLASS["ear_wanted"]},
                     "ear_relaunch": {"in_flight": False, "relaunches": GLASS["relaunches"]}}
            return self._json(o)
        if path == "/remote":
            return self._json({"ok": True, "token": S.get("token"), "ts_ips": ["127.0.0.1"] if S.get("remote_port") else [],
                               "port": S.get("remote_port") or 0, "listening": bool(S.get("remote_port")),
                               "app": "mock_phone 0.5.2", "features": ["status_lite", "events_wait", "ear_relaunch", "opus"]})
        if path == "/ear/relaunch" and method == "POST":
            t0 = time.monotonic()
            v053 = tuple(int(x) for x in GLASS["app_ver"].split(".")) >= (0, 5, 3)
            with LOCK:
                GLASS["relaunches"] += 1
                ok = GLASS["relaunch_ok"]
                used = "start" if ok else ""
                tried = ["start"] if ok else ["start", "session"]
                if not ok and v053:            # 0.5.3：前两步不行再重装冷启动
                    tried.append("install")
                    GLASS["installs"] += 1
                    ok = GLASS["install_ok"]
                    used = "install" if ok else ""
            time.sleep(GLASS["relaunch_ms"] / 1000)
            if ok:
                with LOCK:
                    GLASS["dead_at"] = None
                    GLASS["hb_t0"] = time.monotonic()
                    GLASS["ear_frozen"] = None if GLASS["audio_back"] else stream_pos()
                log_event("relaunch", f"重拉眼镜小程序 → 成功（mock，{used}）")
            o = {"ok": ok, "code": "RELAUNCHED" if ok else "NO_HEARTBEAT", "how": q.get("how", "auto"),
                 "how_used": used, "elapsed_ms": int((time.monotonic() - t0) * 1000),
                 **({} if ok else {"message": "拉起后没等到眼镜端新心跳（mock）"})}
            if v053:
                o["tried"] = tried
            return self._json(o)
        if path == "/ear/install" and method == "POST":
            t0 = time.monotonic()
            with LOCK:
                GLASS["installs"] += 1
                ok = GLASS["install_ok"]
                GLASS["ear_wanted"] = None     # 同真手机：装包后 reconnect(auto=false) 清掉 earWanted
            time.sleep(GLASS["relaunch_ms"] / 1000)
            if ok:
                with LOCK:
                    GLASS["dead_at"] = None
                    GLASS["hb_t0"] = time.monotonic()
                    GLASS["ear_frozen"] = None if GLASS["audio_back"] else stream_pos()
                log_event("install", "重装眼镜小程序 → 冷启动（mock）")
            # 同真机：装包回调 false（同版重装），重建会话成功
            return self._json({"ok": False, "op": "install", "callback": "onInstallAppResult", "result": False,
                               "elapsed_ms": int((time.monotonic() - t0) * 1000), "timed_out": False,
                               "reconnect": {"ok": True, "connect_result": "成功"}})
        if path == "/ear/start" and method == "POST":
            with LOCK:
                GLASS["ear_wanted"] = q.get("source", "MIC").upper()
                GLASS["ear_starts"] += 1
            return self._json({"ok": True, "code": "AIDL_RET", "glass_reply": {"state": "started"}})
        if path == "/sdklog":
            since = int(float(q.get("since", 0)))
            g = q.get("grep")
            with LOCK:
                lines = [x for x in SDKLOG if x["seq"] > since and (not g or g.lower() in x["msg"].lower())]
                last = SDKSEQ[0]
            return self._json({"last_seq": last, "lines": lines})
        if path == "/photo/cancel" and method == "POST":
            ev = PHOTO_WAIT["ev"]
            if ev is None:
                return self._json({"ok": False, "code": "NO_PENDING"})
            ev.set()
            return self._json({"ok": True, "code": "CANCELED"})
        m = re.match(r"^/v1beta/models/([^/:]+):generateContent$", path)
        if m and method == "POST" and S.get("fake_gemini"):
            return self._json(fake_gemini(m.group(1), json.loads(body.decode("utf-8") or "{}")))
        m = re.match(r"^/v1beta/models/([^/:]+):streamGenerateContent$", path)
        if m and method == "POST" and S.get("fake_gemini"):
            return self._stream_gemini(m.group(1), json.loads(body.decode("utf-8") or "{}"))
        if path == "/chat/completions" and method == "POST" and S.get("fake_gemini"):
            return self._stream_fastllm(json.loads(body.decode("utf-8") or "{}"))
        if path == "/events":
            since = int(float(q.get("since", 0)))
            limit = int(float(q.get("limit", 500)))
            wait = min(25.0, float(q.get("wait_ms", 0)) / 1000) if v052 else 0
            with EV_CV:
                if wait > 0 and SEQ[0] == since:
                    EV_CV.wait_for(lambda: SEQ[0] != since, timeout=wait)
                evs = [e for e in EVENTS if e["seq"] > since][-limit:]
                last = SEQ[0]
            return self._json({"last_seq": last, "events": evs})
        if path == "/photo" and method == "POST":
            if CAM["on"]:
                with CAM_CV:
                    if CAM["holders"]:          # 开着取帧还调 /photo：记一笔，并模拟系统把眼镜相机抢走
                        CAM["photo_while_cam"] += 1
                        _cam_state_locked()
                        if CAM["state"] in ("running", "starting"):
                            CAM["photo_while_running"] += 1       # 眼镜相机正开着（不是灭屏 / 没权限）还调 /photo
                        CAM["fail"] = "CAMERA_IN_USE（系统替手机 SDK 拍照占着相机）"
                        CAM["fail_until"] = time.time() + CAM["preempt_s"]
                        _cam_state_locked()
            with LOCK:
                PHOTO["n"] += 1
                PHOTO["inflight"] += 1
                PHOTO["max_inflight"] = max(PHOTO["max_inflight"], PHOTO["inflight"])
                fail = PHOTO["fail_next"] > 0
                if fail:
                    PHOTO["fail_next"] -= 1
                    PHOTO["timeouts"] += 1
                collide = PHOTO.get("collide_next", 0) > 0
                if collide:
                    PHOTO["collide_next"] -= 1
                    PHOTO["collisions"] = PHOTO.get("collisions", 0) + 1
            try:
                with PHOTO_LOCK:          # 同真 App：/photo 串行（并发计数在锁外，照样能抓到大脑并发拍照）
                    tmo = float(q.get("timeout_ms", 8000)) / 1000
                    if collide:
                        ev = threading.Event()
                        PHOTO_WAIT["ev"] = ev
                        threading.Thread(target=collide_signals, daemon=True).start()
                        t0 = time.monotonic()
                        canceled = ev.wait(tmo)
                        PHOTO_WAIT["ev"] = None
                        with LOCK:
                            PHOTO["canceled" if canceled else "timeouts"] = PHOTO.get("canceled" if canceled else "timeouts", 0) + 1
                        return self._json({"ok": False, "code": "CANCELED" if canceled else "TIMEOUT",
                                           "message": "取消等待（mock 撞车）" if canceled else f"{int(tmo * 1000)}ms 内没收到 onImageReceived（mock 撞车）",
                                           "latency_ms": int((time.monotonic() - t0) * 1000)})
                    if fail:
                        time.sleep(min(tmo, 1.0))
                        return self._json({"ok": False, "code": "TIMEOUT",
                                           "message": f"{int(tmo * 1000)}ms 内没收到 onImageReceived（mock）"})
                    t_req = time.monotonic()
                    time.sleep(S["photo_delay"])
                    with LOCK:
                        blur = shaking(t_req) or PHOTO.get("blur_next", 0) > 0
                        if PHOTO.get("blur_next", 0) > 0 and not shaking(t_req):
                            PHOTO["blur_next"] -= 1
                        if blur:
                            PHOTO["blurry"] = PHOTO.get("blurry", 0) + 1
                    data = blurry_jpeg() if blur else _photo_bytes()
                    return self._send(200, "image/jpeg", data, {"X-Photo-Latency-Ms": str(int(S["photo_delay"] * 1000))})
            finally:
                with LOCK:
                    PHOTO["inflight"] -= 1
        if path in ("/ear/last", "/audio/last"):
            src = S["ear"] if path == "/ear/last" else S["owner"]
            secs = min(120.0, float(q.get("seconds", 10)))
            p = stream_pos()
            a = max(p - int(secs * BPS), p - RING_S * BPS, 0)
            a -= a % 2
            pcm = stream_bytes(src, a, p)
            if codec == "opus" and _opus is not None:
                body, n = _opus.OpusEncoder(kbps).encode_frames(pcm)
                return self._send(200, "audio/x-glass-opus", body, {"X-Codec": "opus", "X-Codec-Reset": "1", "X-Frames": str(n),
                                                                    "X-Audio-Bytes": str(len(pcm)), "X-Audio-Rate": "16000"})
            data = pcm if q.get("format") == "raw" else wav_bytes(pcm)
            return self._send(200, "application/octet-stream" if q.get("format") == "raw" else "audio/wav", data,
                              {"X-Audio-Bytes": str(len(pcm)), "X-Audio-Rate": "16000"})
        if path in ("/ear/since", "/audio/since"):
            src = S["ear"] if path == "/ear/since" else S["owner"]
            p = stream_pos()
            pos = int(float(q.get("pos", 0)))
            a = max(pos, p - RING_S * BPS, 0)
            a -= a % 2
            pcm = stream_bytes(src, a, p) if a < p else b""
            if codec == "opus" and _opus is not None:
                body, nxt, n, reset = opus_encode(path, a, pcm, kbps)
                return self._send(200, "audio/x-glass-opus", body, {"X-Next-Pos": str(nxt), "X-Start-Pos": str(a), "X-Rate": "16000",
                                                                    "X-Codec": "opus", "X-Codec-Reset": "1" if reset else "0",
                                                                    "X-Frames": str(n), "X-Opus-Kbps": str(kbps)})
            now_ms = int(time.time() * 1000)
            return self._send(200, "application/octet-stream", pcm, {"X-Next-Pos": str(p), "X-Audio-Rate": "16000",
                                                                    "X-End-At": str(now_ms - 40), "X-Server-Time": str(now_ms)})
        if path == "/text" and method == "POST":
            raw = body.decode("utf-8").strip()
            try:
                obj = json.loads(raw) if raw.startswith("{") else {"text": raw}
            except ValueError:
                return self._json({"ok": False, "code": "BAD_REQUEST", "message": "body 不是合法 JSON"}, 400)
            if "roll" in obj and ROLL["on"] and not legacy:
                return self._roll(obj.get("roll"), q)
            with LOCK:
                DISPLAY.pop("roll", None)
                if legacy:
                    DISPLAY["fast"], DISPLAY["slow"] = obj.get("text", ""), ""   # 真老 App：没有 text 就显示空白
                elif "fast" in obj or "slow" in obj:
                    if "fast" in obj:
                        DISPLAY["fast"] = obj["fast"]
                    if "slow" in obj:
                        DISPLAY["slow"] = obj["slow"]
                else:
                    DISPLAY["fast"], DISPLAY["slow"] = obj.get("text", ""), ""
                DISPLAY["shown"] = "\n".join(x for x in (DISPLAY["fast"], DISPLAY["slow"]) if x)
                DISPLAY["history"].append({"at": time.strftime("%H:%M:%S"), "t": time.time(), "payload": obj,
                                           "shown": DISPLAY["shown"]})
            print(f"[mock] 镜片 ← {json.dumps(obj, ensure_ascii=False)}", flush=True)
            return self._json({"ok": True, "mode": "app", "code": "OK",
                               "glass_reply": {"ok": True, "content_w": 448, "fast_px": int(str(obj.get("size", "30")).rstrip("sp") or 30)
                                               if "text" in obj and "size" in obj else 30,
                                               "zone": "text" if "text" in obj else "fast/slow"}})
        if path == "/page" and method == "POST" and not legacy:
            q1 = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(self.path).query))
            with LOCK:
                PAGE["n"] += 1
                if q1.get("off") == "1":
                    PAGE["im"] = None
                    return self._json({"ok": True, "page_ok": True, "off": True})
                import io
                from PIL import Image
                part = Image.open(io.BytesIO(body)).convert("L")
                x, y, w, h = (int(q1[k]) for k in "xywh")
                if part.size != (w, h) or x + w > 480 or y + h > 380:
                    return self._json({"ok": True, "page_ok": False, "err": "尺寸不对"})
                if q1.get("key") != "1" and PAGE["im"] is None:
                    return self._json({"ok": True, "page_ok": False, "err": "need_key"})
                im = PAGE["im"] or Image.new("L", (480, 380), 0)
                im.paste(part, (x, y))
                PAGE["im"] = im
                PAGE["blocks"].append({"w": w, "h": h, "bytes": len(body), "key": q1.get("key") == "1"})
            return self._json({"ok": True, "page_ok": True, "page_seq": int(q1.get("seq", 0))})
        if path == "/_mock/page":
            import io
            with LOCK:
                b = io.BytesIO()
                if PAGE["im"] is None:
                    return self._json({"on": False, "n": PAGE["n"], "blocks": PAGE["blocks"]})
                PAGE["im"].save(b, "PNG")
            return self._send(200, "image/png", b.getvalue(), {})
        if path == "/hud" and method == "POST" and HUD["on"] and not legacy:
            obj = json.loads(body.decode("utf-8") or "{}")
            h = obj.get("hud")
            with LOCK:
                if h is None:
                    HUD["state"] = {}
                else:
                    for kk, vv in h.items():
                        if vv is None:
                            HUD["state"].pop(kk, None)
                        else:
                            HUD["state"][kk] = vv
                HUD["frames"].append({"t": time.time(), "hud": h})
                skin = HUD["state"].get("skin", "plain")
            print(f"[mock] hud ← {json.dumps(h, ensure_ascii=False)[:200]}", flush=True)
            return self._json({"ok": True, "code": "OK", "hud_ok": True, "skin": skin})
        if path == "/ear/cfg" and method == "POST":
            obj = json.loads(body.decode("utf-8") or "{}")
            with LOCK:
                EAR_CFG.append({"t": time.time(), "cfg": obj})
            return self._json({"ok": True, "code": "OK", "glass_reply": dict(obj, ok=True)})
        if path == "/_mock/speak" and method == "POST":
            return self._speak(q)
        if path == "/ear/say" and method == "POST":
            obj = json.loads(body.decode("utf-8") or "{}")
            with LOCK:
                DISPLAY["says"].append({"at": time.strftime("%H:%M:%S"), "text": obj.get("text", "")})
            print(f"[mock] 眼镜朗读 ← {obj.get('text')}", flush=True)
            if S.get("say_fail"):
                return self._json({"ok": False, "code": "SAY_FAILED", "message": "TTS 不可用：ERROR(-1)（mock --say-fail）"})
            return self._json({"ok": True, "code": "OK"})
        if path == "/ear/hush" and method == "POST":         # 停朗读 + 停播放（真机 GlassPhone 有；--echo 的外放声也掐掉）
            with LOCK:
                now_pos = stream_pos()
                cut = 0
                for i, (st, pcm) in enumerate(list(ECHO)):
                    if st + len(pcm) > now_pos:
                        keep = max(0, now_pos - st) // 2 * 2
                        ECHO[i] = (st, pcm[:keep])
                        cut += 1
                segs = _pq_cut_locked(time.time(), "hush")           # 同 GlassEar 0.5.4 stopAll——正在放的停、排着的清掉
                DISPLAY.setdefault("hushes", []).append({"at": time.strftime("%H:%M:%S"), "t": time.time(), "cut": cut, "segs": segs})
            print(f"[mock] /ear/hush（掐掉 {cut} 段外放、{segs} 段播放 / 排队）", flush=True)
            return self._json({"ok": True, "code": "OK", "tts_stopped": False, "play_stopped": cut > 0 or segs > 0, "segs_stopped": segs})
        if path == "/_mock/play":                            # 调 / 看 /ear/play 的播放模拟
            if method == "POST":
                with LOCK:
                    for k in ("glass", "phone"):
                        if q.get(k):
                            PLAYQ[k] = q[k]
                    for k in ("xfer_kbps", "begin_ms"):
                        if q.get(k) not in (None, ""):
                            PLAYQ[k] = float(q[k])
                    if q.get("reset") in ("1", "true"):
                        _pq_cut_locked(time.time(), "reset")
                        PLAYQ["segs"] = []
            return self._json(mock_play_view())
        if path == "/ear/play" and method == "POST":
            return self._json(ear_play(q, body, self.headers.get("Content-Type")))
        if path == "/_mock/press" and method == "POST":
            ms = int(float(q.get("ms", 300)))
            code = int(q.get("code", 80))
            threading.Thread(target=press, args=(ms, code), daemon=True).start()
            return self._json({"ok": True, "ms": ms, "code": code})
        if path == "/location" and method == "GET" and LOC["on"] and not legacy:
            return self._json(self._location(q))
        if path == "/_mock/location":
            if method == "POST":
                q = {k: v[-1] for k, v in urllib.parse.parse_qs(u.query, keep_blank_values=True).items()}   # err= 空串 = 恢复
                with LOCK:
                    if q.get("off") is not None:
                        LOC["on"] = q.get("off") in ("0", "false")
                    else:
                        LOC["on"] = True
                    for k in ("lat", "lon", "acc", "age_s", "speed", "stale_age_s", "delay_ms"):
                        if k in q:
                            LOC[k] = float(q[k]) if q[k] not in ("", "none", "null") else None
                    for k in ("addr", "provider", "err"):
                        if k in q:
                            LOC[k] = q[k]
            with LOCK:
                return self._json(dict(LOC, ok=True, calls=list(LOC["calls"])[-50:]))
        if path == "/_mock/display":
            with LOCK:
                return self._json(dict(DISPLAY, photo=dict(PHOTO), gemini=list(GEMINI["calls"]), ear_cfg=list(EAR_CFG),
                                       roll_frames=list(ROLL["frames"]), roll_dropped=ROLL["dropped"],
                                       hud=dict(HUD["state"]), hud_frames=list(HUD["frames"]),
                                       head={k: HEAD[k] for k in ("mode", "seq", "deg")}, cue_pos=S.get("cue_pos")))
        if path == "/_mock/cue" and method == "POST":
            p = stream_pos()
            S["cue_pos"] = p
            return self._json({"ok": True, "cue_pos": p, "seconds": len(S["ear"]) / BPS})
        if path == "/_mock/head" and method == "POST":
            with LOCK:
                if q.get("mode"):
                    HEAD["mode"] = q["mode"]
                if q.get("shake"):
                    HEAD["shake_from"] = time.monotonic()
                    HEAD["shake_until"] = HEAD["shake_from"] + float(q["shake"])
                for _ in range(int(float(q.get("turn", 0)))):
                    HEAD["seq"] += 1
                    HEAD["last_turn"] = time.monotonic()
                    HEAD["deg"] = float(q.get("deg", 35.0))
                    HEAD["turns"].append(HEAD["last_turn"])
                out = {k: HEAD[k] for k in ("mode", "seq", "deg")}
            return self._json(dict(out, ok=True))
        if path == "/_mock/usb" and method == "POST":
            up = q.get("up", "1") not in ("0", "false")
            threading.Thread(target=set_usb, args=(up,), daemon=True).start()
            return self._json({"ok": True, "usb": up})
        if path == "/_mock/glass" and method == "POST":
            with LOCK:
                if q.get("hb") == "dead":
                    GLASS["dead_at"] = time.monotonic()
                elif q.get("hb") == "alive":
                    GLASS["dead_at"] = None
                if q.get("audio_back") is not None:
                    GLASS["audio_back"] = q["audio_back"] not in ("0", "false")
                    if GLASS["audio_back"]:
                        GLASS["ear_frozen"] = None
                if q.get("relaunch_ok") is not None:
                    GLASS["relaunch_ok"] = q["relaunch_ok"] not in ("0", "false")
                if q.get("relaunch_ms"):
                    GLASS["relaunch_ms"] = float(q["relaunch_ms"])
                if q.get("install_ok") is not None:
                    GLASS["install_ok"] = q["install_ok"] not in ("0", "false")
                if q.get("app_ver"):
                    GLASS["app_ver"] = q["app_ver"]
                return self._json({"ok": True, "dead": GLASS["dead_at"] is not None, "relaunches": GLASS["relaunches"],
                                   "relaunch_ok": GLASS["relaunch_ok"], "installs": GLASS["installs"],
                                   "install_ok": GLASS["install_ok"], "app_ver": GLASS["app_ver"],
                                   "ear_wanted": GLASS["ear_wanted"], "ear_starts": GLASS["ear_starts"]})
        if path == "/_mock/traffic":
            with LOCK:
                out = json.loads(json.dumps(TRAFFIC))
                if q.get("reset") == "1":
                    TRAFFIC.clear()
            return self._json({"ok": True, "traffic": out, "t": time.time()})
        if path == "/_mock/photo" and method == "POST":
            with LOCK:
                if q.get("collide"):
                    PHOTO["collide_next"] = int(float(q["collide"]))
                if q.get("mode"):
                    PHOTO["mode"] = q["mode"]
                if q.get("fail"):
                    PHOTO["fail_next"] = int(float(q["fail"]))
                if q.get("blur"):
                    PHOTO["blur_next"] = int(float(q["blur"]))
                if q.get("file"):                                  # 换一张底图（漫游测试「走到了新地方」）
                    if not os.path.exists(q["file"]):
                        return self._json({"ok": False, "error": f"没有这个文件：{q['file']}"}, 400)
                    S["photo"] = q["file"]
                return self._json(dict(PHOTO, ok=True, photo=S.get("photo")))
        if path == "/_mock/gemini" and method == "POST":
            if q.get("intervene") is not None:
                GEMINI["intervene"] = q.get("intervene", "1") not in ("0", "false")
            if q.get("first_ms"):
                GEMINI["first_ms"] = float(q["first_ms"])
            if q.get("tag") is not None:
                GEMINI["tag"] = q["tag"]
            if q.get("walk_skip") is not None:
                WALK["skip"] = q.get("walk_skip") not in ("0", "false")
            return self._json({"ok": True, "intervene": GEMINI["intervene"], "first_ms": GEMINI["first_ms"], "walk": dict(WALK)})
        if path == "/_mock/fastllm" and method == "POST":
            if q.get("first_ms"):
                FASTLLM["first_ms"] = float(q["first_ms"])
            if q.get("fab") is not None:
                FASTLLM["fab"] = q.get("fab") not in ("0", "false")
            if q.get("fail") is not None:
                FASTLLM["fail"] = int(float(q["fail"]))
            if q.get("vary") is not None:
                VARY["on"] = q.get("vary") not in ("0", "false")
            return self._json(dict(FASTLLM, ok=True))
        if path == "/_mock/wear" and method == "POST":
            on = q.get("on", "1")
            WEAR["mode"] = {"1": "on", "true": "on", "0": "off", "false": "off"}.get(on, on)
            return self._json({"ok": True, "wear": WEAR["mode"]})
        return self._not_found()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8790)
    ap.add_argument("--legacy", action="store_true", help="新接口一律 404，/text 只认 text")
    ap.add_argument("--photo", default=DEFAULT_PHOTO)
    ap.add_argument("--audio", default=DEFAULT_AUDIO)
    ap.add_argument("--photo-delay", type=float, default=3.5)
    ap.add_argument("--owner-ranges", default="", help="--audio 里主人本人说话的秒数段，如 68.4-84.7，逗号分隔（默认音频自带）")
    ap.add_argument("--freeze", action="store_true", help="音频时钟不走（每次取到的都是文件结尾）")
    ap.add_argument("--start-at", type=float, default=0.0, help="启动时「正在播」文件的第几秒（默认 0 = 刚播完整个文件一遍）")
    ap.add_argument("--owner-audio", help="单独的主人声道 WAV（16k 单声道，和 --audio 等长、同时播）；不给就按 --owner-ranges 合成")
    ap.add_argument("--cue", action="store_true", help="开始全是静音，POST /_mock/cue 之后把音频播一遍，再回到静音")
    ap.add_argument("--head", default="ok", choices=["ok", "missing", "null", "imu_none"],
                    help="/status 里 glass_dev.head 的形态（ok = GlassEar 0.3.0）")
    ap.add_argument("--photo-mode", default="same", choices=["same", "similar", "different"])
    ap.add_argument("--fake-gemini", action="store_true", help="同端口开一个假的 Gemini REST 口（不花钱）")
    ap.add_argument("--remote-port", type=int, help="0.5.2：再开一个「Tailscale」口（要口令、可压缩）")
    ap.add_argument("--token", default="mockTokenABCDEFGHJKLMNPQRSTUVWX23", help="「Tailscale」口的口令")
    ap.add_argument("--v052", action="store_true", help="带 0.5.2 新接口（/remote、/ear/relaunch、长轮询、lite、opus）；给了 --remote-port 自动开")
    ap.add_argument("--echo", action="store_true", help="/ear/play 推来的 WAV 混进全场声道（测回声屏蔽）")
    ap.add_argument("--say-fail", action="store_true", help="/ear/say 回 SAY_FAILED（眼镜没 TTS，大脑改走 Mac 合成 + /ear/play）")
    ap.add_argument("--wear", default="on", choices=["on", "off", "null", "missing"], help="佩戴信号初始值")
    ap.add_argument("--ear-noise", help="全场声道一直叠一段循环底噪（WAV，16k 单声道）；测试用 fx.py 合成的 room_noise")
    ap.add_argument("--ear-noise-dbfs", type=float, default=-50.0, help="底噪缩放到 100ms 帧电平的 10%% 分位 = 这么多 dBFS")
    ap.add_argument("--roll", action="store_true", help="模拟 GlassPhone 0.6.0 + GlassEar 0.4.0（/text 认 roll）")
    ap.add_argument("--hud", action="store_true", help="模拟 GlassPhone 0.7.0 + GlassEar 0.5.0（含 --roll；/hud、roll 的 deep）")
    ap.add_argument("--glass-ver", default="", help="--hud 时 glass_dev.app_ver 报这个（如 0.5.2 = 新版 os 皮肤）")
    ap.add_argument("--loc", help="打开假定位 GET /location：LAT,LON（WGS-84），如 30.0070,120.0034")
    ap.add_argument("--loc-addr", default="", help="假定位带的地址（模拟手机 Geocoder 查到了）；不给 = 不带 addr")
    ap.add_argument("--cam", action="store_true", help="模拟 GlassPhone 0.7.4 + GlassEar 0.5.3 眼镜连续取帧（/ear/cam、/ear/frame）")
    ap.add_argument("--cam-gen-s", type=float, default=1.0, help="--cam：眼镜每这么久出一帧")
    ap.add_argument("--rec", action="store_true", help="模拟 GlassPhone 0.7.6 + GlassEar 0.5.5 第一视角录像（/ear/rec/*）")
    ap.add_argument("--rec-dir", default="", help="--rec：录像目录（每条一个子目录；事先放好的也会列出来）；空 = 临时目录")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()
    if a.audio:
        ear, ranges = load_pcm(a.audio), []
    else:
        import fx
        ear, ranges = fx.demo_track()
    if a.owner_audio:
        owner = load_pcm(a.owner_audio)
        owner = (owner + b"\x00" * len(ear))[:len(ear)]
    else:
        ranges = [tuple(float(x) for x in r.split("-")) for r in a.owner_ranges.split(",") if r.strip()] or ranges
        owner = make_owner(ear, ranges)
    S.update(legacy=a.legacy, photo=a.photo, photo_delay=a.photo_delay, ear=ear, owner=owner,
             prefill=len(ear) + int(a.start_at * BPS) // 2 * 2, t0=time.monotonic(), freeze=a.freeze, verbose=a.verbose,
             cue_mode=a.cue, cue_pos=None, fake_gemini=a.fake_gemini)
    HEAD["mode"] = a.head
    ROLL["on"] = a.roll or a.hud
    HUD["on"] = a.hud
    HUD["ver"] = a.glass_ver or "0.5.0"
    WEAR["mode"] = a.wear
    S.update(echo=a.echo, say_fail=a.say_fail)
    if a.ear_noise:
        import array
        import math
        nz = array.array("h", load_pcm(a.ear_noise))
        lv = sorted(20 * math.log10(max(1e-9, math.sqrt(sum(x * x for x in nz[i:i + 1600]) / 1600) / 32768))
                    for i in range(0, len(nz) - 1600 + 1, 1600))
        g = 10 ** ((a.ear_noise_dbfs - lv[len(lv) // 10]) / 20)
        S["ear_noise"] = array.array("h", (max(-32768, min(32767, int(x * g))) for x in nz)).tobytes()
        print(f"[mock] 全场声道叠底噪 {os.path.basename(a.ear_noise)}（10% 分位 {lv[len(lv) // 10]:.1f} → "
              f"{a.ear_noise_dbfs:.0f} dBFS，循环 {len(nz) / 16000:.0f} 秒）", flush=True)
    PHOTO["mode"] = a.photo_mode
    if a.loc:
        la, lo = (float(x) for x in a.loc.split(","))
        LOC.update(on=True, lat=la, lon=lo, addr=a.loc_addr)
    S.update(v052=a.v052 or bool(a.remote_port), token=a.token, remote_port=a.remote_port, port=a.port)
    if a.cam:
        CAM.update(on=True, gen_s=a.cam_gen_s)
        if a.glass_ver:
            CAM["ver"] = a.glass_ver
        threading.Thread(target=cam_loop, name="mock-cam", daemon=True).start()
    if a.rec:
        import tempfile
        REC.update(on=True, dir=a.rec_dir or tempfile.mkdtemp(prefix="mock_rec_"))
        os.makedirs(REC["dir"], exist_ok=True)
        print(f"[mock] 第一视角录像（/ear/rec/*）目录 {REC['dir']}", flush=True)
    if a.remote_port:
        rs = ThreadingHTTPServer(("127.0.0.1", a.remote_port), H)
        rs.daemon_threads = True
        rs.kind = "remote"
        SERVERS["remote"] = rs
        threading.Thread(target=rs.serve_forever, daemon=True).start()
        print(f"[mock] 「Tailscale」口 http://127.0.0.1:{a.remote_port}（要 X-Glass-Token）", flush=True)
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), H)
    srv.daemon_threads = True
    srv.kind = "usb"
    SERVERS["usb"] = srv
    print(f"[mock] 假手机 http://127.0.0.1:{a.port}  {'老接口（新接口 404）' if a.legacy else '新接口全开'}  "
          f"音频 {os.path.basename(a.audio)} {len(ear) / BPS:.0f}s  照片 {os.path.basename(a.photo)}", flush=True)
    if a.remote_port:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        while True:
            time.sleep(3600)
    srv.serve_forever()


def set_usb(up):
    """「拔 / 插数据线」：关掉 / 重开数据线那个口（端口号不变）。"""
    with LOCK:
        cur = SERVERS.get("usb")
    if not up and cur is not None:
        cur.shutdown()
        cur.server_close()
        SERVERS["usb"] = None
        log_event("mock", "数据线拔了（数据线口关闭）")
    elif up and cur is None:
        for _ in range(50):
            try:
                srv = ThreadingHTTPServer(("127.0.0.1", S["port"]), H)
                break
            except OSError:
                time.sleep(0.1)
        srv.daemon_threads = True
        srv.kind = "usb"
        SERVERS["usb"] = srv
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        log_event("mock", "数据线插回来了（数据线口重开）")


if __name__ == "__main__":
    main()
