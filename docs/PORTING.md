# 换一副眼镜怎么移植

**先说清楚：这套东西只在 Rokid 眼镜 + 安卓手机上跑通过。** 别的眼镜没有试过。下面是按代码边界给出的移植路线，不是验证过的教程。

能移植的前提：眼镜是安卓系统、能开开发者模式、能装你自己编的 APK，而且普通 App 能用到麦克风和屏幕。缺麦克风就没有提词，缺屏幕就只剩朗读，缺相机就不能看图。

## 1. 哪一层要换

```
电脑 brain/  ──HTTP──  手机 phone-app/  ──厂商 SDK──  眼镜 glass-app/
   不用动                换 SDK 调用                    换 SDK 调用、核对硬件
```

| 部分 | 要不要动 | 说明 |
|---|---|---|
| `brain/` 全部 | 不用 | 只认手机的 HTTP 接口，不知道后面是什么眼镜。最多改配置：按键码、照片方向、阈值 |
| `hud_mirror/`、`pages/`、`tools/` | 不用 | 在电脑上画图和预览。画布按 480×380 写，见第 6 节 |
| `glass-app/proto/` | 不用 | 手机和眼镜共用的消息格式与排版，不含厂商代码 |
| 手机端 `GlassService.kt` | 要 | 会话建立、断开、重连、授权、系统拍照、佩戴者声道、读眼镜信息，都在调 Rokid CXR-L |
| 手机端 `EarLink.kt` | 要 | 和眼镜端程序收发消息、装 APK、拉起程序。对外只露 `send`、`sendAndWait` 和收消息回调，换掉里面就行 |
| 手机端 `MainActivity.kt`、`AndroidManifest.xml` | 要 | 授权流程和厂商 App 的包名 |
| 手机端 `GlassHttp.kt` | 基本不用 | 路由都在这里，只引了一个厂商枚举，删掉即可 |
| 手机端其余文件 | 不用 | `EarPlay.kt`、`CamFrames.kt`、`RecPull.kt`、`AudioRing.kt` 都只经过 `EarLink.kt` |
| 眼镜端 `Link.kt` | 要 | 收发消息，调 Rokid CXR-S。对外只露 `send(json, bin, name)` 和收消息回调。`Core.kt`、`MainActivity.kt` 里还有几处厂商 import，跟着改 |
| 眼镜端按键：`MainActivity.kt`、`Taps.kt` | 要核对 | 键码、长按、双击、滑动各家不同。先打日志看真实事件再改 |
| 眼镜端相机：`CamStream.kt` | 要核对 | 标准 Camera2，通常能直接用。要核对分辨率、方向、后台能不能开 |
| 眼镜端收音：`Ear.kt` | 要核对 | 标准 `AudioRecord`。`ROKID_*` 那几个音源和它们用的 bridge 删掉，用 `MIC` |
| 眼镜端朗读与显示：`Voice.kt`、`HudView.kt`、`PageView.kt` | 基本不用 | 标准 `AudioTrack` 和自绘 View。要核对屏幕尺寸和音量通道 |

手机端文件在 `phone-app/app/src/main/java/dev/agentglasses/phone/`，眼镜端在 `glass-app/app/src/main/java/dev/agentglasses/ear/`。

消息本身很简单：一段 JSON，可选再带一段二进制。只要新链路能双向传这两样东西，上层都不用改。蓝牙串口、局域网 TCP、WebSocket 都可以。

## 2. 最小接口表

大脑真正调用的手机接口，来自 `brain/core/phone.py`；可以照着抄的参考实现是 `brain/tests/mock_phone.py`。默认地址 `http://127.0.0.1:8765`。

通用约定：

- 回包是 UTF-8 JSON；出错也回 JSON，带 `code` 和 `message`。
- **路由不存在要回 404，JSON 里 `code` 为 `NOT_FOUND`，并带 `routes` 数组。** 大脑启动时会请求一个不存在的路由，从 `routes` 里猜你支持什么。没实现的接口不要写进去。
- `routes` 每行写成 `POST /ear/play?volume=N&queue=0|1` 这种样子。大脑会在行里找 `queue=`、`wait_ms`、`hires=1`、`fast`、`roll` 这些字，写了就会用。
- 声音一律 16 kHz、单声道、16 位 PCM。

### 必须有

| 请求 | 回包要点 | 谁在用 |
|---|---|---|
| `GET /status?lite=1` | `session: {"mode":"app","state":"Started"}`；`glass_dev` 里有 `app_ver`、`hb_age_ms`（距上次心跳毫秒）、`bat_pct`；`auto_reconnect.wearing`（是否戴着，不知道就给 null）。缺字段只是少功能 | 选路 `link.py`、掉线拉回 `glasswatch.py`、佩戴与版本判断 `scene.py`、`modes.py` |
| `GET /events?since=N&limit=&wait_ms=` | `{"last_seq":N,"events":[{"seq","ts","type","msg"}]}`，`seq` 递增。按键事件见下面 | 主循环 `brain/run.py`，按键识别 `keys.py` |
| `POST /ear/start?source=MIC&wait_ms=3000`、`POST /ear/stop` | `{"ok":true}` | 断流重开 `tap.py`；待命和摘下时关麦 `modes.py`、`scene.py` |
| `GET /ear/last?seconds=60&format=wav` | 最近 N 秒全场声音的 WAV。还没有声音回 404，`code` 写 `NO_AUDIO`，不要写 `NOT_FOUND` | 单击快反 `pipeline.py` |
| `POST /text?wait_ms=1500` | body `{"text":"…"}`，换行就是分行，空串清屏。回 `{"ok":true}` | 镜片显示 `display.py` |

按键事件的 `type` 是 `glass_key`，`msg` 照这个写，按下和抬起各一条：

```
dispatchKeyEvent KEYCODE_FOCUS(80) DOWN repeat=0 scan=0 dev=touch t=123456 flags=8 down=123456
dispatchKeyEvent KEYCODE_FOCUS(80) UP repeat=0 scan=0 dev=touch t=123600 flags=8 down=123456
```

括号里是键码。键码不是 80，就改 `[keys] keycodes`；也可以在手机端直接转成 80，这样 `tools/page.py push` 的翻页键也能用。

做到这一步，单击提问、镜片出字就能用了。

### 没有会自动降级

按建议的先后排。

| 请求 | 回包要点 | 没有会怎样 | 谁在用 |
|---|---|---|---|
| `GET /ear/since?pos=N` | 从字节位置 N 到现在的裸 PCM。响应头 `X-Next-Pos`、`X-Rate`，最好再带 `X-Server-Time`、`X-End-At`（毫秒）。`pos` 传 -1 或对不上时，从你手上能给的位置开始，并写对 `X-Next-Pos` | 每次现拉 60 秒录音，逐句提词会慢很多。**想要实时提词，这条要做** | `tap.py`、`scene.py`、`walk.py` |
| `POST /audio/start`、`/audio/stop`，`GET /audio/since`、`/audio/last` | 格式同上，内容是只有佩戴者的声音 | 分不清谁在说，语音口令不可用，模式切换改用按键 | `tap.py`、`scene.py`、`modes.py` |
| `POST /ear/play?volume=&queue=1` | body 是 WAV。回 `{"ok":true,"dur_ms":…}`；支持排队再回 `queue_ok`、`ahead_ms` | 只显示不出声。不支持排队时，大脑等上一段放完再推 | `speech.py` |
| `POST /ear/hush` | 立刻停播 | 不能中途打断 | `speech.py`、`walk.py` |
| `POST /ear/say` | body `{"text":"…"}`，眼镜自己朗读 | 电脑合成后走 `/ear/play` | `speech.py` |
| `POST /photo?w=&h=&q=&timeout_ms=` | 成功回 `image/jpeg`；失败回 JSON，带 `code` | 和下一条都没有，就只听不看 | `camera.py`、`pipeline.py` |
| `POST /ear/cam?on=1&owner=&w=&h=…`，`GET /ear/frame?after=&wait_ms=&owner=` | 后者回 JPEG，没有新帧回 204；头里带 `X-Server-Time` 和帧的时间 | 退回 `/photo` | `camera.py`、`walk.py` |
| `/text` 的其他写法：`{"fast","slow"}`、`{"roll":{…}}` | 上下两区；跟读滚动。格式见 `glass-app/proto/java/dev/agentglasses/proto/Roll.kt` | 拼成一整段文字；提词不滚动 | `display.py`、`ktv.py` |
| `POST /page?…` | 自定义页，见第 3 节 | 不能自定义画面 | `page.py` |
| `POST /hud` | 状态字、仪表、皮肤。格式见 `Hud.kt` | 只有文字，没有界面装饰 | `hud.py` |
| `POST /ear/relaunch?how=auto&wait_ms=` | 重新拉起眼镜端，回 `ok` | 眼镜端被系统杀掉后要手动打开 | `glasswatch.py` |
| `POST /ear/cfg` | 眼镜端开关，如 `{"hud":false}`、`{"prompt_mute":true}` | 调试小字关不掉，系统提示音静不了 | `scene.py`、`speech.py` |
| `GET /location?max_age_s=&timeout_ms=` | `{"ok":true,"lat","lon","acc_m","age_s"}`，坐标 WGS-84 | 用 `[walk] place` 里手填的位置 | `walk.py` |
| `GET /remote` | `token`、`ts_ips`、`port`、`listening`，只许本机回环访问 | 只能在家用，出不了门 | `link.py` |
| `POST /photo/cancel`、`GET /sdklog` | 只为绕开 Rokid 的按键撞车 | 别的眼镜多半用不上，把 `[fast] collision_detect` 关掉 | `camera.py` |
| `/ear/rec/…` | 第一视角录像 | 不能录像 | `rec.py` |

表里的大脑文件都在 `brain/core/`。

## 3. 自定义页 `POST /page`

画面在电脑上画好，眼镜只负责贴图。所以眼镜端只要会收一张 PNG、贴到指定位置，`pages/` 里的所有页面就都能用。

大脑发给手机：

```
POST /page?seq=7&x=0&y=0&w=480&h=380&key=1&wait_ms=2500      body = PNG
POST /page?off=1                                              撤下
```

- 坐标在 480×380 的画布上。`key=1` 是整屏，先清空再贴；`key=0` 只贴变化的那一块。
- PNG 是灰度图，0 是透明，越亮越显。一张不超过 262144 字节，平时多在几 KB。
- 回包：`{"ok":true,"page_ok":true,"ms":…}`。`page_ok` 要等眼镜真的贴上才给 true。失败在 `err` 写原因。
- 眼镜没收过整屏就来了局部块，`err` 回 `need_key`，大脑会补一张整屏。
- 大脑等到回执才发下一块，链路慢就自动降帧；每 20 秒补一次整屏。

手机发给眼镜（`phone-app` 里的 `GlassService.kt` 的 `sendPage`）：PNG 按 8192 字节切段，每段一条消息：

```
{"cmd":"page","seq":7,"i":0,"n":2,"x":0,"y":0,"w":480,"h":380,"key":true}  + 第 i 段二进制
{"cmd":"page","off":true}
```

切块和拼块的代码在 `glass-app/proto/java/dev/agentglasses/proto/Page.kt`，两端共用，可以直接拿走。贴图在眼镜端 `PageView.kt`。链路单条消息能更大，就不用切。

## 4. 建议的移植顺序

每步过了再做下一步。命令都在仓库根目录跑。

**第 0 步：先不碰眼镜，在电脑上跑通。** 起一个假手机，确认大脑本身没问题，也看清楚每个接口长什么样。先按 `brain/README.md` 装好 whisper.cpp、填好钥匙：

```bash
python3 brain/tests/mock_phone.py --port 8790
python3 brain/run.py --phone http://127.0.0.1:8790 --asr-port 8797 --once
```

**第 1 步：打通收发。** 换掉 `EarLink.kt` 和 `Link.kt` 里的 SDK 调用，实现 `/status`。验收：会话是 `Started`，心跳每 5 秒刷新。

```bash
python3 glass.py setup
python3 glass.py status
```

**第 2 步：出字。** 实现 `/text`。验收：眼睛真的看到字，不是看返回值。

```bash
python3 glass.py text "你好"
```

**第 3 步：按键。** 实现 `/events`。验收：按一下，出来一条按下、一条抬起，键码稳定。

```bash
python3 glass.py events -f
```

**第 4 步：声音。** 实现 `/ear/start`、`/ear/last`，接着做 `/ear/since`。验收：旁边的人在正常距离说话，存下来的录音听得清。声音小就调 `[asr] max_gain`。

```bash
python3 glass.py ear start --source MIC
python3 glass.py ear save 10
python3 glass.py ear tail 10
```

**第 5 步：第一次闭环。** 必须有的接口齐了，跑一次完整的快反：

```bash
python3 brain/run.py --once
```

验收：镜片上出现回答，`brain/logs/` 当天的 `decisions.jsonl` 多一行 `type` 为 `fast` 的记录。

**第 6 步：照片和朗读。** 实现 `/photo` 或 `/ear/cam` 加 `/ear/frame`，再做 `/ear/play`。验收：照片方向是正的；连放两段，第一段不会被掐掉。

```bash
python3 glass.py photo --open
python3 brain/run.py --once
```

**第 7 步：自定义页。** 验收：时钟每秒走，`Ctrl-C` 后页面撤下。

```bash
python3 tools/page.py shot clock -o out/clock.png
python3 tools/page.py push clock
```

**第 8 步：常驻。** 戴着用一小时，故意长按、摘下、灭屏。验收：眼镜端被系统杀掉后，能自己回来。

```bash
python3 brain/run.py --resident
```

## 5. 眼镜能自己上网：可以省掉手机

眼镜能连 Wi-Fi，又允许 App 长期监听端口的话，可以不要手机这一层：**把第 2 节的接口直接做在眼镜端程序里。**

- 起一个 HTTP 服务，监听 8765。手机端的 `GlassHttp.kt` 可以当路由参考。
- 原来经手机转的消息变成进程内调用。`Core.kt` 已经按 `cmd` 分好了：`text`、`hud`、`page`、`audio_start`、`play_begin` 等，路由直接调它们。
- 声音缓冲搬到眼镜上，逻辑照抄手机端 `AudioRing.kt`。
- `/page` 不用切块，收到 PNG 直接贴。
- 电脑这边只改地址。局域网示例：`python3 brain/run.py --phone http://192.168.1.50:8765`。`glass.py` 用 `--url`，`tools/page.py push` 用 `--phone`。

要自己解决的三件事：

1. **安全。** 这个接口能听能看，不要裸露在局域网里。至少校验请求头 `X-Glass-Token`。大脑只在远程这条路上带口令，所以要这样配：`[phone] prefer = "remote"`，再填 `remote_url` 和 `remote_token`。`glass.py` 和 `tools/page.py` 不带口令，调试时走 `adb forward`，让服务端对本机回环免口令。出门用组网工具，不要把端口开到公网。
2. **耗电。** Wi-Fi 常开比蓝牙费电，没有实测数据，要自己量。
3. **地址会变。** 给眼镜分配固定地址，或者用组网工具给的固定地址。

眼镜支持 `adb` 的话，开发期可以先走 `adb forward tcp:8765 tcp:8765`，地址和默认值一样，什么都不用配。

这条路也没有试过，只是接口上走得通。

## 6. 容易漏的几点

- **分辨率不是 480×380。** 眼镜端等比缩放，画布不要改。自己的页面和现成页面才能通用。
- **全彩屏。** 现在整条线只有亮度一个通道，按绿色上色。换成全彩要改 `Page.kt`、`PageView.kt` 和 `brain/core/page.py`，还没做。
- **SDK 不能一起发布。** Rokid 的 SDK 归 Rokid 所有，编译时从厂商的仓库下载。你换的 SDK 也看清楚条款。
- **版本判断。** 大脑按眼镜端的 `app_ver` 决定发不发新格式，比如排队播放要 ≥ 0.5.4、`os` 皮肤要 ≥ 0.5.2。只实现了一部分，就不要把版本号报得很高。
- **别重新踩坑。** 动手前先看 `docs/PITFALLS.md`，保活、按键、收音这三组换哪副眼镜都可能遇到。
