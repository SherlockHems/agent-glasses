# 全链路踩坑表

换个人照着做也会踩到的坑，按链路分组。每条写现象、根因、解法，解法指到本仓库的文件或配置键。
配置键的写法是 `[节] 键`，都在 `brain/config.toml` 里改（样例见 `brain/config.example.toml`）。标了内置默认的键样例里没列，默认值在 `brain/core/config.py`，要改就自己加到 `config.toml`。

- 数字都是在一副 Rokid 眼镜 + 一部安卓手机 + 一台 Mac 上测的。换设备会变，当量级看。
- 写根因没查清的，解法只是绕过去，没有证明为什么。
- 文件名省略了长路径：眼镜端 `.kt` 在 `glass-app/app/src/main/java/dev/agentglasses/ear/`，手机端 `.kt` 在 `phone-app/app/src/main/java/dev/agentglasses/phone/`。

## 1. 开发者模式与安装

| 现象 | 根因 | 解法 |
|---|---|---|
| 首次连接报 `GLASSES_APP_INSTALL_FAILED(5003)`，或 `/ear/install` 回 `result:false`，其实已经装上 | SDK 的安装回调不准 | 别信回调。看 `python3 glass.py status --raw` 里 `glass_dev.app_ver` 是不是新版本、心跳有没有在走 |
| 开了 R8 后，眼镜端收不到消息或直接崩 | SDK 的 native 层按名字回调 Java，被裁掉或改名就找不到 | 整包保留 `com.rokid.cxr.**`，并加 `-dontobfuscate`，见 `glass-app/app/proguard-rules.pro`。只裁剪不改名，APK 从约 5 MB 降到约 1.5 MB |
| 改了眼镜端代码，装上去的还是旧版 | 眼镜端 APK 是打包在手机 App 里的，手机 App 重启会把内置那份拷回来 | 先编 `glass-app`，再编 `phone-app`，装好手机 App 后执行 `python3 glass.py ear install`（要先在 app 模式：`python3 glass.py mode app`）。装包会清掉录音，再执行一次 `python3 glass.py ear start --source MIC` |
| 眼镜端一弹录音授权框，程序就退，反复弹 | 授权框让程序失去前台，会话被判退出；手机的自动重连又把授权框顶掉 | 先 `python3 glass.py autoreconnect off`，戴上眼镜用镜腿点允许，再打开 |
| 手机 App 重启后拍照返回 false，电量是旧值 | SDK 的权限只存在进程内存里 | 每次启动先静默调一次 `requestAuthorization`，见 `MainActivity.kt`（手机端）。手机要装厂商 App 并登录 |

## 2. 眼镜系统与保活

| 现象 | 根因 | 解法 |
|---|---|---|
| 镜腿按久一点（约 0.7～1.5 秒）或双击，眼镜端程序没了，手机上会话仍显示 `Started` | 系统把这一下当长按，回桌面并强停程序。前台服务和 `START_STICKY` 都挡不住 | 不看会话状态，看心跳（5 秒一次）。`brain/core/glasswatch.py` 发现心跳停了就调 `/ear/relaunch` 拉回。`[glasswatch] stale_s` 从 30 改到 12、`check_s` 从 5 改到 2，恢复时间从约 33 秒缩到约 14 秒。每下轻点不超过 0.5 秒 |
| 灭屏放着约 1 小时（实测约 58 分钟）后，声音无声停止 | 系统进程强停了程序，触发条件根因没查清 | 前台服务 + 唤醒锁（`EarService.kt`）；手机每 45 分钟预防性重开一次（`GlassService.kt` 的 `keepOpenMin`）；兜底还是上一条的自动拉回 |
| 眼镜端退出后再打开，界面在，但手机收不到任何消息 | 推断：进程没死，同一进程里第二个 `CXRServiceBridge` 发不出消息 | 一个进程只建一个桥，界面重建时改绑（`Link.kt` 的 `rebind`）；真要退出就结束进程（`Core.kt`）。还拉不起来就重装一遍冷启动，开关是 `[glasswatch] install_fallback` |
| 摘下约 30 秒后会话被关，戴回没有任何事件 | 系统摘下就关会话，戴回不通知 | 手机定时探测并重建，见 `GlassService.kt`，用 `python3 glass.py autoreconnect` 看状态 |
| 短按后拍照偶尔等满超时也没有照片（15 次里 2 次） | 系统把同一下按键也当成拍照键，抢走相机；SDK 的拍照请求被丢掉，没有错误回调 | 认两个撞车信号：带取消标志（`flags & 0x20`）的抬起，和系统的按键广播。等系统拍完（约 6 秒）再补拍，超时从 15 秒降到 7 秒。见 `brain/core/keys.py`、`brain/core/camera.py`，开关 `[fast] collision_detect` |
| 长按开关经常误触 | 手拿眼镜时手指会压住镜腿 2.3～6.7 秒 | 长按停用（`[keys] long_min_ms = 600000`），改用双击和滑动，见 `brain/core/modes.py`。双击会被系统顺手拍一张，滑动不会 |

## 3. 眼镜与手机链路

| 现象 | 根因 | 解法 |
|---|---|---|
| 发文字返回成功，镜片上什么也没有 | 返回值只代表请求发出去了，不代表眼镜收下 | 用眼镜端自己的回执判断：`EarLink.kt` 的 `sendAndWait`，回包里要有 `glass_reply` |
| 发大块数据很慢 | 手机到眼镜约 1 Mbps（989～1076 kbps），4 KB 到 32 KB 的块都不丢 | 少发字节，不用调块大小。自定义页只发变化的区域、4 位灰度 PNG，见 `brain/core/page.py` |
| 手机 App 重启后大脑再也收不到声音或按键 | 音频位置和事件序号从零开始，大脑还拿旧位置要数据 | 两边都要能对齐：事件序号变小就从新序号接着拉（`brain/run.py`）；音频位置对不上时手机回 `X-Reset: 1` 和新的 `X-Next-Pos`（`AudioRing.kt`），大脑照新位置走 |

## 4. 收音与转写

| 现象 | 根因 | 解法 |
|---|---|---|
| 只听得到自己，听不到对方 | SDK 音频流只收佩戴者：本人约 -22～-28 dBFS，旁人低于 -50 | 两路一起收：SDK 那路用来判断是不是我在说，眼镜端自己录的 `MIC` 源收全场（`VOICE_COMMUNICATION` 源输出全 0，别用）。见 `Ear.kt`、`brain/core/tap.py` |
| 有声音，但转写很差 | 电平太低：本人约 -37 dBFS，半米外约 -50 | 转写前放大 13～27 倍：`[asr] target_peak_dbfs`、`max_gain` |
| 一句话总要等 8 秒才出字 | 按音量断句时，底噪（-54～-48 dBFS）被当成有人说话，15 句全是到上限才切 | 用 Silero 人声检测（`[scene] vad_engine = "silero"`，要装 `onnxruntime`）。靠停顿截句从 12/30 提到 28/30，说完到截句中位 0.36 秒 |
| 转写本身要 2 秒 | whisper 默认按 30 秒窗口算，短句也一样 | 短句缩窗（`[asr] l0_audio_ctx = 512`），中位约 2.0 秒降到 0.69 秒。停顿 0.3 秒就整句先转，结果复用（`[scene] early_pause_s`）。不要只转尾巴再拼，会出乱码 |
| 按一下镜腿，逐句提词就卡住 | 60 秒音频的转写排在前面，堵住了短句 | 起第二台 whisper（`[asr] aux_server_port`），等待从 4.6 秒降到 1.2 秒，多占约 1.8 GB 内存 |
| 没人说结束场景的口令，场景自己关了 | whisper 在含糊的声音上会照抄引导词 | 口令过三关：有人声、时长对得上、另一路也听到。开关 `[scene] owner_cmd_verify`。实测真口令 44/45 认出，360 段普通声音 0 误触 |
| 静音时转出谢谢观看之类的话 | whisper 的静音幻听 | 黑名单过滤：`[asr] hallucination_hard`、`hallucination_soft`（内置默认） |

## 5. 说话人与回声

| 现象 | 根因 | 解法 |
|---|---|---|
| 分不清谁在说 | 全场声道里两个人混在一起 | 不用声纹。看同一时刻 SDK 那路有没有能量，有就是我。阈值 `[owner] speech_rms_dbfs = -42`，自己的话被标成对方就调低 |
| 眼镜念的话被当成对方说的，接着又触发一次提词 | 扬声器的声音被自己的麦克风录回来 | 播放期间和之后 0.5 秒屏蔽收音：`brain/core/echo.py`、`[scene] echo_guard`、`echo_tail_s`。状态提示只显示不念（`speak_notices = false`），不然念的时候会漏听对方 |

## 6. 拍照与取帧

| 现象 | 根因 | 解法 |
|---|---|---|
| 拍照有快门声，还弹缩略图，之后约 30 秒开不了相机 | 走的是系统拍照，相机被系统占着（`CAMERA_IN_USE`） | 眼镜端自己用 Camera2 开相机，见 `CamStream.kt`，`[scene] photo_source = "glass_hires"`。640×480 首帧 0.28～0.35 秒。两种方式不要混用 |
| 拿到的照片是十几分钟前的（实测 828 秒） | 灭屏或退到后台开不了相机，接口回了缓存的旧帧 | 每帧都看年龄：`X-Server-Time` 减 `X-Frame-Rx-At`，太旧就不用，见 `brain/core/camera.py`，`[scene] glass_preview_max_age_s` |
| 照片是横的 | 传感器装反了 270° | `[walk] glass_rot`，默认 `auto`，不对就手动改成 90 |
| 转头时拍的照片糊，模型照样一本正经地描述 | 曝光时头在动 | 等头稳再拍，糊了补拍，还糊就不送模型：`[scene] head_still_s`、`blur_check`、`blur_min_sharp`、`blur_retake` |

## 7. 模型与延迟

| 现象 | 根因 | 解法 |
|---|---|---|
| 换了更新的模型，反而更慢 | 思考关不干净：Gemini 3.8 Flash 中位 3.6～5.2 秒，3.6 Flash 是 2.3 秒 | 先测首字时间再选模型，用 `[fast] model` 换。兼容接口的快模型要在 `[fastllm] extra_body` 里显式关思考 |
| 每次请求多花近 1 秒 | 每次都重新建连接 | 复用长连接，首字从 1.74 秒降到 0.98 秒。空闲太久会被对方掐断，`[gemini] keepalive_idle_s = 20`，断了 0.25 秒后重试。快模型 1 秒没首字就同时问 Gemini：`[prompter] hedge_after_s` |
| 对方问了问题，模型却判成不用提词 | 一套提示词兼顾两种情况，快模型爱偷懒，9 个问句漏了 5 个 | 问句和非问句分两套提示词（`brain/prompts/prompter_q.md`、`prompter_s.md`），57 个漏 2 个。开关 `[prompter] route_rule` |
| 替你回答时编出价格、人名、店名 | 模型不知道，又必须给一句，提示词拦不住 | 用代码拦：对话、资料、档案里没出现过的具体值换成字母 X，见 `brain/core/factguard.py`，`[prompter] fact_guard` |
| 慢思考的建议总是过时 | 完整的慢思考一次 45～54 秒，对话早翻篇了 | 对话中用快模型开思考（约 2.3 秒，`brain/core/deep.py`），完整的慢思考只做纠错和小结 |
| 平时很快，有时突然慢几倍 | 同一台电脑上有别的活在抢显卡：whisper 中位从 0.66 秒到 1.07 秒，最慢 5.0 秒 | 用的时候不跑别的本机模型、编译、剪辑。用 `python3 brain/tools/latency_report.py` 看慢在哪一段 |

## 8. 镜片显示

| 现象 | 根因 | 解法 |
|---|---|---|
| 想改一个字，整页都要重发，排版也受限 | SDK 的 JSON 视图只能整页更新，局部更新没有文档 | 眼镜端自己画，见 `HudView.kt`。要完全自定义就推 PNG，见 `brain/core/page.py`，样例在 `pages/` |
| 预览里好看，镜片上看不见 | 单绿光学屏，黑色等于透明，暗色几乎没有 | 画布 480×380，用亮绿、粗线、少字。先用 `python3 tools/page.py shot clock -o out/clock.png` 看黑底效果 |
| 提词一整段放上去，念着念着找不到位置 | 眼睛要在镜片和对方之间来回 | 一行不超过 20 个字，按念的进度滚动：`brain/core/ktv.py`、`[ktv]` |

## 9. 朗读

| 现象 | 根因 | 解法 |
|---|---|---|
| `/ear/say` 回 `SAY_FAILED` | 眼镜系统没有 TTS 引擎：引擎列表是空的，初始化返回 -1 | 在电脑上合成 WAV，再推给眼镜放（`/ear/play`），一句约 1.3 秒。见 `brain/core/speech.py` |
| 说两个字就断，后面不说了 | 长句分段合成，新一段到了就掐掉上一段，每段只放了 77～504 毫秒 | 排队播放：`/ear/play?queue=1`，见 `Voice.kt` 和 `[voice] queue`。手机 App ≥ 0.7.5、眼镜端 ≥ 0.5.4。版本不够时大脑会等上一段放完再推，段间有 0.3～0.8 秒停顿 |
| 系统总念拍照模式开启之类的提示 | 系统提示音走 music 这组音量 | `[voice] prompt_mute = true`：静音这组，朗读改走闹钟音量，见 `Sys.kt`。代价是通知声也没了 |

## 10. 出门远程

| 现象 | 根因 | 解法 |
|---|---|---|
| 在家正常，出门就时断时续：连发 20 次，9 次 20 秒超时，成功的中位也要约 5 秒 | 手机网络和家里网络打不通直连，流量绕去很远的公共中继 | 在离你近的地方自建一个中继。改完 20/20 成功，中位约 140 毫秒，最大 497 毫秒。大脑这边只填 `[phone] prefer`、`remote_url`，选路在 `brain/core/link.py` |
| 出门后大脑连手机回 403 | 远程请求要带口令，口令只在插数据线时给 | 出门前用数据线连着跑一次大脑，口令会存进 `brain/state/phone_remote.json`。局域网地址也会被拒，只认回环和组网地址，见 `RemoteAccess.kt` |
| 流量很大 | 两路原始声音约 230 MB/小时 | 远程自动改用 Opus，最坏约 34 MB/小时。Mac 上要有 `libopus`。按键事件改长轮询：`[phone] remote_events_wait_ms` |

## 11. 录像

| 现象 | 根因 | 解法 |
|---|---|---|
| 中途眼镜端被强停，后半段没录到 | 程序拉回来了，但没人让它接着录 | 大脑自动续录，`[rec] resume_max = 3`。每 60 秒一段，被杀只丢正在写的那段 |
| 录像拉到电脑很慢 | 走蓝牙链路只有约 0.14～0.16 MB/s | `python3 brain/tools/rec/pull.py --latest` 会先让眼镜连上家里的 Wi-Fi，约 14 MB/s，拉完关掉。手机热点只有 0.28～1.23 MB/s；Wi-Fi 直连没走通 |

## 12. 续航

| 现象 | 根因 | 解法 |
|---|---|---|
| 电量一直显示 94%，实际只剩 77% | SDK 给的是缓存值 | 用眼镜端心跳里的 `glass_dev.bat_pct` |
| 用不了半天 | 两路收音、灭屏不戴，每小时掉 15～20 个百分点；戴着重度用约 32 个，大约 3 小时 | 不用就回待命关麦（`[modes] standby_mic_off`）；摘下 3 分钟自动关麦（`[scene] wear_mic_off_s`）。实测方法：`python3 glass.py battery --watch 60` |

## 13. 开发环境

| 现象 | 根因 | 解法 |
|---|---|---|
| Gradle 找不到 Java，或版本不对 | 要 JDK 17，Homebrew 装的不会自动进路径 | 编译前设好 `JAVA_HOME` |
| 终端能上网，Gradle 下载超时 | Gradle 不认终端的代理环境变量 | 在你自己的 `~/.gradle/gradle.properties` 里写 `systemProp.https.proxyHost` 和 `systemProp.https.proxyPort` |
| `adb` 突然连不上手机 App | 数据线松动，端口转发掉了 | 重新执行 `python3 glass.py setup` |
| 跑完测试，正在用的大脑不转写了 | 测试和常驻大脑用了同一个 whisper 端口 | 自己起第二个大脑时，换掉 `--asr-port`、`--modes-ctl-port`、`--pack-ctl-port` |
