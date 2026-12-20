"""读配置（tomllib，Python 3.11+ 自带），缺的项用下面的 DEFAULTS 补。

找配置文件的顺序：参数 / 命令行 --config → 环境变量 AGENT_GLASSES_CONFIG → brain/config.toml（你自己的，不进 git）→
brain/config.example.toml（随仓库发布的样例）。自己用时：cp brain/config.example.toml brain/config.toml 再改。
"""
import copy
import os
import tomllib

from .util import BRAIN_DIR, KEY_FILE

DEFAULTS = {
    "pages": {"autostart": "", "skin": ""},      # 自定义页面，见 core/page.py
    "phone": {
        "url": "http://127.0.0.1:8765",     # 数据线（adb forward）
        "poll_interval_s": 0.15,
        "http_timeout_s": 15,
        # 远程（Tailscale，手机 App ≥ 0.5.2）：core/link.py 自动选路
        "prefer": "auto",                  # auto = 数据线通就走数据线，不通走 Tailscale；usb / remote = 只用那一条
        "remote_url": "",                  # 手填 Tailscale 地址（如 http://100.64.0.2:8765）；空 = 用插线时缓存的手机地址
        "remote_token": "",                # 不推荐手填；空 = 用插线时缓存的口令（brain/state/phone_remote.json，0600）
        "link_check_s": 10,                # 每隔多久查一次该走哪条
        "usb_timeout_s": 1.5,              # 探数据线的超时（短）
        "remote_timeout_s": 6,             # 探 Tailscale 的超时
        "remote_codec": "opus",            # 走 Tailscale 时声音压缩：opus | none
        "remote_kbps": 24,                 # Opus 码率：实测 16/24/32 转写和原始 PCM 无可分辨差别；24 保证嘈杂环境两路满码率也 ≤40MB/小时
        "remote_events_wait_ms": 10000,    # 走 Tailscale 时 /events 长轮询（手机 0.5.2）；0 = 照旧每 poll_interval_s 问一次
        "remote_poll_interval_s": 0.5,     # 老 App 不支持长轮询时，走 Tailscale 的 /events 轮询间隔
        "state_file": "",                  # 口令缓存文件；空 = brain/state/phone_remote.json（测试指到临时目录）
    },
    "keys": {
        "keycodes": [80],            # KEYCODE_FOCUS(80) = 镜腿
        "short_max_ms": 1500,
        "long_min_ms": 2000,
        "stale_press_s": 10,
        "cancel_wait_ms": 600,       # 取消 UP（FLAG_CANCELED）后等真 UP 的窗口（手机时钟）；SPRITE_BUTTON_CLICK 先到就立刻结算
        "cancel_slack_ms": 1000,     # 手机一直没新事件时大脑这边再多等这么久（共 1.6 秒）就按取消 UP 算抬手
        # 双击（常驻三态 --resident 用；core/keys.ClickCombiner）：两次短按间隔（第二下按下 − 第一下抬起，眼镜时钟）
        # ≤ double_click_ms = 双击。单击要等窗口过了才触发 → 比以前慢 double_click_ms + double_click_slack_ms；0 = 不认双击
        "double_click_ms": 450,
        "double_click_slack_ms": 150,  # 给 /events 轮询（0.15 秒）的抖动留的余量
    },
    "display": {
        "text_zones": "auto",       # auto | on | off；off = 老 App，只认 {"text"}
        "ack_text": "…",            # 短按一收到就先上镜，表示「收到了」；空字符串=不提示
        "max_lines": 2,
        "max_line_width": 16,
        "slow_max_width": 18,
    },
    "fast": {
        "photo_w": 1920, "photo_h": 1080, "photo_q": 80, "photo_timeout_ms": 7000,
        "collision_detect": True,   # 拍照撞车（主人那一下被眼镜系统抢去拍照）检测，见 core/camera.py
        "collision_pre_s": 3.0,     # 发出 /photo 前这么久内的撞车信号也算（取消 UP 往往先于真 UP 触发的快反）
        "collision_window_s": 2.0,  # 发出 /photo 后这么久内
        "collision_wait_s": 6.0,    # 拿不到「系统拍完」的日志时，从信号起固定等这么久再补拍
        "send_photo": True,
        "audio_seconds": 60,
        "model": "gemini-3.6-flash",
        "fallback_models": ["gemini-3.8-flash"],
        "thinking_level": "minimal",
        "media_resolution": "MEDIA_RESOLUTION_MEDIUM",
        "temperature": 0.3,
        "max_output_tokens": 2048,
        "timeout_s": 25,
        "speak": True,
        "say_on_press": True,    # 主人主动按的一定念一句（模型没给 say 就念 show 第一行）
        "tts": "auto",            # auto = 先让眼镜自己念，眼镜没引擎就 Mac 合成后 play；glass = 只用眼镜；mac = 直接 Mac 合成
        "mac_voice": "Tingting",
        "mac_rate_wpm": 0,        # 0 = say 默认语速
        "profile_max_chars": 3000,
        "recent_fast_n": 3,
        "price_in_per_m": 0.50,      # 美元 / 百万 token，只用来估算花费；按 gemini-3-flash-preview 的官方价填
        "price_out_per_m": 3.00,
    },
    "gemini": {
        "key_name": "GEMINI_API_KEY",
        "key_file": KEY_FILE,        # 钥匙先读环境变量，没有再读这个文件；[fastllm] / [voice] 没另填 key_file 时也用它
        "proxy": "",                 # 空 = 直连（或环境变量 AGENT_GLASSES_PROXY）；"direct" = 有环境变量也直连
        "endpoint": "https://generativelanguage.googleapis.com/v1beta",
        "keepalive_idle_s": 20,      # 提词流式走长连接（省每次约 0.6 秒的 TCP + 代理 CONNECT + TLS）；空闲超过这么久的连接不再用
        "retry_backoff_s": 0.25,     # 连接被掐断（重置 / 对面没回就关 / SSL EOF）：隔这么久换新连接重试同一模型一次，再不行才换 fallback
    },
    "fastllm": {
        # 快模型（任何 OpenAI 兼容的流式接口，core/fastllm.py）。base_url / model / 钥匙缺一样就不用它，全走 Gemini
        "base_url": "",              # 含 /v1 这类路径，不带 /chat/completions
        "endpoint": "",              # base_url 的旧名字，还认
        "model": "",
        "key_name": "FASTLLM_API_KEY",
        "key_file": "",              # 空 = [gemini] key_file
        "proxy": "",
        "extra_body": {},            # 平时合并进请求体（有些接口要在这里关思考，首字才快）
        "extra_body_think": {},      # 开思考（[deep] provider = "fastllm"）时合并进请求体
        "keepalive_idle_s": 15,
        "price_miss_per_m": 0,       # 美元 / 百万 token：输入没命中缓存 / 命中缓存 / 输出；0 = 不计花费
        "price_hit_per_m": 0,
        "price_out_per_m": 0,
    },
    "asr": {
        "engine": "server",          # server（常驻 whisper-server，推荐）| cli | faster_whisper
        "whisper_cli": "/opt/homebrew/bin/whisper-cli",
        "whisper_server": "/opt/homebrew/bin/whisper-server",
        "server_port": 8796,
        "model": "~/models/ggml-large-v3-turbo.bin",
        "vad_model": "~/models/ggml-silero-v5.1.2.bin",
        "language": "zh",
        "threads": 8,
        "beam_size": 1,
        "target_peak_dbfs": -3.0,
        "max_gain": 60.0,
        "silence_peak_dbfs": -70.0,
        "timeout_s": 60,
        "faster_whisper_model": "small",
        "l0_audio_ctx": 512,         # L0 逐句转写的 whisper audio_ctx（0 = 默认 1500 = 30 秒窗）。512 ≈ 10 秒窗，单句 ≤ 8.6 秒放得下；
                                     # 实测 25 句：p50 0.69 秒 vs 默认 2.0 秒，文字跟默认的相似度均值 0.85（多是一两个字的出入）
        "l0_prompt": "以下是普通话的对话。",   # L0 逐句转写的 whisper 引导文字（简体 + 标点）
        "owner_audio_ctx": 1024,     # 主人声道另转（认口令）的窗：1024 ≈ 20 秒，装不下用默认 30 秒窗。实测 45 条口令：
                                     # 1024 认出 44（1.23 秒/句），默认窗 43（1.85 秒），768 是 44（0.89 秒，但同一句
                                     # 随前后留白忽对忽错，不稳），512 是 43（0.62 秒）
        "owner_prompt": "以下是普通话的对话。开始会议模式。开始聊天模式。结束场景。帮我看看。",   # 主人声道引导文字：带上口令词
                                     # （认出 44/45 vs 不带 38/45）；照抄出来的口令过不了 scene.owner_cmd_verify 的佐证
        "aux_server_port": 0,        # 第二台 whisper-server（主人声道另转 + 按镜腿的 60 秒），0 = 不起、都走主那台
        "hallucination_hard": ["字幕志愿者", "请不吝点赞", "明镜", "优优独播剧场", "感谢观看", "谢谢观看", "字幕由",
                               "点赞订阅", "订阅转发", "打赏支持", "Amara.org", "YoYo Television", "中文字幕"],
        "hallucination_soft": ["谢谢大家", "谢谢收看", "请订阅", "下期再见"],
    },
    "owner": {
        "speech_rms_dbfs": -42.0,    # 主人声道这段 RMS 高于它 = 这句是「我」说的
    },
    "tap": {
        "enabled": True,             # 后台用 /ear/since、/audio/since 把声音拉到本机环形缓冲，触发时 0 等待
        "interval_s": 0.3,           # 数据线、场景开着时的拉取间隔（L0 按停顿断句，拉得越勤截句越及时；每次两个本机 HTTP，手机负担小）
        "idle_interval_s": 1.0,      # 待命 / 场景暂停时（只为按镜腿那一下备着最近 60 秒，不用拉那么勤）
        "keep_s": 130,
        "fresh_s": 4.0,
        "kick_after_s": 8.0,         # 某一路连续这么久没数据，就让手机重开这一路（大脑不再依赖手动 ear start / audio/start）
        "kick_every_s": 30.0,        # 两次重开至少隔这么久
        "ear_source": "MIC",
        "remote_interval_s": 1.0,    # 走 Tailscale 时的拉取间隔
    },
    "glasswatch": {
        "enabled": True,             # 眼镜端 GlassEar 心跳停了就让手机重新拉起（core/glasswatch.py）
        "check_s": 5,
        "stale_s": 30,               # glass_dev.hb_age_ms 超过这么久 = 掉线
        "retry_s": 60,               # 失败后每 60 秒重试一次
        "give_up_after": 3,          # 连续 3 次失败就停手、念 notice_fail；心跳自己回来再恢复看护
        "audio_wait_s": 12,          # 心跳回来后再等这么久确认录音也回来了
        "wait_ms": 15000,            # 手机等拉起后新心跳的时间
        "notice": "眼镜端刚才掉线，已经重连",
        "notice_fail": "眼镜端连不上了",
        "fallback_mode_app": True,   # 老 App 没有 /ear/relaunch 时用 /mode?type=app 重建会话
        "install_fallback": True,    # 手机 0.5.2：/ear/relaunch 回 NO_HEARTBEAT 后下一次改调 /ear/install（重装冷启动）；0.5.3 起手机自己做，不重复
        "install_wait_ms": 60000,    # /ear/install 等装包回调最多多久
        "install_fresh_s": 25,       # /ear/install 返回后再等新心跳多久
    },
    "slow": {
        "enabled": True,
        "codex": "codex",
        "sandbox": "read-only",          # 慢思考只动脑不动手；旁人的话会进提示词，别放开
        "timeout_s": 180,
        "attach_photo": True,
        "ephemeral": True,
        "extra_args": [],            # 例 ["-m", "某模型"]；空 = 沿用你 codex 里平时的模型和思考档，其他配置一概不带
        "directive_ttl_min": 30,
    },
    "scene": {
        # 抢跑：对方停顿 early_pause_s 先整句转写，截句时没再出现人声就复用（不转第二遍）；像问句的先调提词模型
        "early_pause_s": 0.3,        # 0 = 关（回到截句后才转写）
        "early_prompt": True,
        "early_questions_only": True,   # 只有 needs_answer 判是问句的才抢跑调模型（非问句多半「跳过」，不值得多花）
        "early_reuse_asr": True,
        "l0_enabled": True,          # 场景模式下 L0 持续转写（关掉则只剩拍照和定时器）
        "speak_notices": True,       # 场景开 / 关、切种类、额度暂停：镜片显示之外再念一句（主人主要靠听）
        "chunk_s": 10,               # 每块秒数
        "tail_hold_s": 0.8,          # 块尾这么近才结束的句子先不发，音频留给下一块（防切句）
        "carry_max_s": 6.0,          # 留给下一块的音频最多这么长，超了照发
        "vad_abs_dbfs": -68.0,       # 能量门：帧电平至少这么高才算人声（眼镜 MIC 原始电平，未放大）
        "vad_margin_db": 8.0,        # 且至少比底噪高这么多 dB
        "vad_min_voiced_s": 0.5,     # 一块里人声帧累计不到这么久 = 静音块，不送转写
        "vad_floor_cap_dbfs": -45.0, # 能量门（回退用）底噪估计封顶（一直有人说话时别把人声当底噪）；屋里底噪实测 -54～-48
        "l0_drop_exact": ["you", "Thank you", "Thanks for watching", "Thank you for watching", "Bye", "音乐",
                          "字幕", "嗯嗯", "MING PAO CANADA | MING PAO TORONTO"],
        "l0_drop_contains": ["字幕by", "字幕组", "索兰娅", "请订阅", "订阅我的频道", "下期再见", "下集再见", "感谢收看",
                             "感谢您的观看", "♪", "【音乐】"],
        "owner_asr": True,           # 主人声道有声音时另转一遍，认「开始会议模式 / 结束」和指令词
        "owner_min_voiced_s": 0.4,
        # 主人声道另转出来的口令要核实才执行（whisper 会把引导文字照抄成「结束场景。」；scene._verify_owner_cmd）
        "owner_cmd_verify": True,
        "owner_cmd_fuzzy": 0.75,     # 主人声道一句话（汉字不比口令多 3 个以上）跟口令的拼音相似度 ≥ 它就算说了口令（core/pinyin.py）
        "owner_cmd_corroborate": 0.7,  # 佐证：同一句全场声道 L0 转写 / 不带口令引导重转里，口令的拼音近似子串相似度 ≥ 它
        "owner_cmd_min_voiced_s": 0.3, # 口令那段主人声道人声至少这么久
        "owner_cmd_cps": [1.2, 15.0],  # 口令那段 汉字数 ÷ 人声秒数 要落在这个区间（字数和时长对得上）
        "kind_words": {"会议": ["开始会议模式", "切到会议模式", "进入会议模式", "切换会议模式"],
                       "聊天": ["开始聊天模式", "切到聊天模式", "进入聊天模式", "切换聊天模式"],
                       "通用": ["开始通用模式", "切到通用模式", "进入通用模式", "切换通用模式"]},
        "end_words": ["结束场景", "结束模式", "关闭场景", "退出场景", "结束会议模式", "结束聊天模式", "场景模式关"],
        "end_exact": ["结束", "结束吧", "结束了", "好结束", "好了结束"],   # 整句就是这几个字才算（防误触）
        "end_prefix_max_chars": 5,   # 主人一句话 ≤5 字、以「结束」开头、不是问句也算（whisper 常把「结束场景」听成「结束传」）
        "meeting_external": True,    # 会议模式也调外部模型（提词、慢思考）；false = 会议只本机转写
        "photo_enabled": True,
        "photo_default_s": 10,       # 拿到第一份 photo_policy 之前每 10 秒一张（去重的照片只存档不送模型）
        "photo_silent_floor_s": 60,  # 慢思考说「静默 / 不拍」时也保底这么久拍一张
        "photo_min_s": 5,
        "photo_max_s": 120,
        "photo_min_gap_s": 5,        # 转头 / 有人开口提前拍：离上一张至少隔这么久
        "photo_first_delay_s": 1.0,  # 开场景后第一张
        "quiet_gap_s": 20,           # 对方安静这么久后又开口 = 「新的人开口」，提前拍一张
        "dedup_max_dist": 8,         # dHash 汉明距离 ≤ 这个 = 和上一张送模型的照片几乎一样，只存档不送模型
                                     # 真机照片标定：同一画面平移 ≤1% → 1～6，平移 2% / 歪 2° → 6～12，不同时刻 16～46
        "sentinel_photo_max_age_s": 10,   # 哨兵触发的快反：10 秒内的现成照片直接用
        "followup_delay_s": 3,       # 哨兵快反上镜后，把下一轮定时轮提前到这么多秒后，顺带复核（不单独补一轮慢思考）
        "head_enabled": True,        # 拉 /status 的 glass_dev.head（眼镜 GlassEar 0.3.0 起有）；没有就安静降级
        "head_poll_s": 1.0,
        "head_still_s": 0.5,         # 头稳再拍：快门前要求头已经静止这么久（眼镜心跳 head.still_ms + 心跳年龄 hb_age_ms 估算）
        "head_still_max_wait_s": 2.0,  # 最多等这么久，等不到照拍
        "blur_check": True,          # 拍糊补拍：Mac 上算清晰度（core/camera.py sharpness），糊了立刻补拍一张、糊照片不送模型
        "blur_min_sharp": 15,        # 清晰度低于它算糊（用 41 张真机照片标定：糊的 ≤ 12，清楚的 ≥ 18.7）
        "blur_retake": True,         # 每次最多补拍一张
        # 摘下眼镜自动暂停（手机 /status 的 auto_reconnect.wearing = CXR onWearingStatusChanged）
        "wear_pause": True,
        "wear_off_s": 60,            # 连续报「没戴」这么久 → 场景暂停：停拍照、停 L0、停提词和慢思考定时轮，镜片一行提示
        "wear_on_s": 10,             # 暂停后连续报「戴着」这么久 → 自动恢复并念一句（手持时会短暂报 true 2～8 秒，所以要 10 秒）
        "wear_mic_off_s": 180,       # 摘下满这么久关两路麦克风省电（摘下静置实测 -51 mA ≈ 每小时 20 个点）；一报戴着立刻重开；0 = 不关
        "wear_pause_text": "已摘下，场景暂停",
        "wear_resume_text": "已戴上，场景继续",
        "wear_resume_say": "场景继续",
        # L0 按停顿断句（l0_mode = "chunk" 退回旧的每 chunk_s 秒切块；手机没有 /ear/since 时自动用切块）
        "l0_mode": "vad",
        "l0_poll_s": 0.1,            # 多久看一次龙头有没有新音频
        "vad_pause_s": 0.6,          # 对方停顿这么久就截一句
        "vad_max_utt_s": 8.0,        # 单句最长这么久就在最近的低谷处强切
        "vad_utt_min_voiced_s": 0.4, # 一句里人声帧累计不到这么久 = 咳嗽 / 碰撞声，丢掉
        "vad_pre_roll_s": 0.3,       # 句首往前多带这么久（别切掉第一个字）
        "vad_post_roll_s": 0.2,      # 句尾往后多带这么久
        # 人声检测：silero = Silero VAD v6（brain/assets/silero_vad_v6.onnx，onnxruntime），不看绝对电平；
        # energy = 旧能量门（门槛 = 底噪 + vad_margin_db）。silero 用不了（缺 onnxruntime / 模型）自动退回 energy
        "vad_engine": "silero",
        "vad_model": "",             # 空 = brain/assets/silero_vad_v6.onnx
        "vad_on": 0.5,               # 没在说话时，Silero 概率 ≥ 它才开一句
        "vad_off": 0.35,             # 句子里概率 ≥ 它都算人声；低于它的帧连续 vad_pause_s 秒 = 停顿，截句
        "vad_gain_target_dbfs": -6.0,  # 喂 Silero 前自动增益：最近 4 秒峰值拉到这里（眼镜 MIC 原始电平很低）
        "vad_gain_max": 100.0,       # 自动增益最多放大这么多倍
        "vad_prime_s": 10,           # 开场景时先拿龙头里最近这么多秒估底噪、热 Silero（不出句子）
        # 回声屏蔽：眼镜 /ear/play 播放期间（开始推送 → 预计播完 + echo_tail_s）的全场声道不进 L0；主人声道照常
        "echo_guard": True,
        "echo_tail_s": 1.0,
        "slow_interval_s": 90,       # 慢思考定时轮间隔（60～120 合适）
        "slow_context_s": 300,       # 定时轮喂最近多少秒的文字记录
        "summary_enabled": True,
        "summary_max_chars": 30000,
    },
    "sentinel": {
        "enabled": True,
        "use_llm": True,             # 规则命中后用快模型复核；False = 只记录规则命中，从不介入（口头指令除外）
        "model": "",                 # 空 = 用 fast.model（fallback 也同快反）
        "interval_s": 25,            # 定时判断间隔（L0 有新句子时会立刻粗筛）
        "cooldown_s": 45,            # 两次介入（含主人按镜腿）之间至少隔这么久
        "window_s": 90,              # 给模型看最近多少秒转写
        "monologue_s": 30,           # 对方连续说这么久 = 一个事件
        "monologue_gap_s": 4,        # 停顿不超过这么久算「连续」
        "monologue_repeat_s": 60,    # 同一段继续说，每多这么久再报一次
        "min_question_chars": 3,
        "command_words": ["帮我看看", "帮我看一下", "提醒我", "记一下", "帮我记", "帮我查"],
        "temperature": 0.2,
        "max_output_tokens": 512,
        "timeout_s": 12,
    },
    "ktv": {
        # 跟读滚动提词（KTV 式，core/ktv.py）；false = 提词两行静态挂着，不跟读
        "enable": True,
        "cols": 20, "rows": 4, "open_max_lines": 3,
        "size_sp": 0, "size_default_sp": 21, "size_pad_cols": 1, "size_min_sp": 12,
        "roll": "auto", "roll_min_glass_ver": "0.4.0", "roll_max_hz": 2, "roll_pos_nowait": True,
        "color": "#00FF00", "dim_color": "#008000", "note_color": "#007000", "note_size_sp": 0, "note_mark": "◇",
        "text_color": "", "hide_hud": True,
        "owner_thr_dbfs": 0, "start_voiced_s": 0.3, "start_window_s": 0.6, "gap_bridge_s": 0.3, "talking_window_s": 0.35,
        "rate_cps": 4.2, "rate_adapt": True, "rate_min": 2.5, "rate_max": 7.0, "rate_alpha": 0.3, "scroll_lag_chars": 1.0,
        "align": True, "align_every_s": 1.0, "align_min_voiced_s": 1.0, "align_max_s": 9.0, "align_tail_chars": 10,
        "align_window_chars": 30, "align_min_sim": 0.55, "align_min_delta": 1.0, "align_priority": 2,
        "cont_when_left_lines": 1.5, "cont_lines": 2, "max_round_lines": 8, "cont_max_tokens": 96,
        "cont_prompt": "ktv_cont.md", "cont_prompt_gemini": "",
        "end_pause_s": 1.5, "other_voice_s": 0.6, "pre_max_s": 30, "queued_max_age_s": 6.0,
        "refresh_keep_sim": 0.6,
        "partial_asr": True, "partial_every_s": 1.0, "partial_pause_s": 0.2, "partial_min_voiced_s": 0.8, "partial_max_s": 6.0, "partial_gpu_ratio": 1.0, "partial_no_fallback": True,
        "partial_priority": 0.5, "pre_prompt": True,
        "live_read": True, "read_min_new_chars": 8, "read_every_s": 1.5, "read_keep_sim": 0.6, "note_max_age_s": 15,
        "read_prompt": "ktv_read.md", "read_prompt_gemini": "", "read_max_tokens": 64,
        "tick_s": 0.1,
    },
    "prompter": {
        # 逐句提词（core/prompter.py）：场景里「对方」每说完一句就用快模型流式判一次，≤2 行上镜片快反区，只显示不朗读
        "enabled": True,
        "provider": "fastllm",      # fastllm | gemini。快模型没配好自动用 Gemini
        "fast_model": "",            # 空 = [fastllm] model
        "model": "",                 # Gemini 这一路（补发 / 兜底 / provider=gemini）的模型；空 = fast.model（fallback 同快反）
        "hedge_after_s": 1.0,        # 快模型发出这么久还没首字 → 补发 Gemini，谁先给提词用谁；0 = 不补发
        "gemini_backup": "off",      # off | nonq（规则判「不是问句」时同时发 Gemini）| all（每句都双发）；快模型跳过而 Gemini 给了就上 Gemini
        "route_rule": True,          # 按 sentinel.needs_answer 判问句 / 非问句选提示词；false = 一律用 *_prompt_s
        "fast_prompt_q": "prompter_q.md",       # 问句版（没有一般性跳过）
        "fast_prompt_s": "prompter_s.md",       # 非问句版（允许跳过）
        "gemini_prompt_q": "prompter.md",
        "gemini_prompt_s": "prompter.md",
        "fact_guard": True,          # 拦编造：对话 / 指挥单 / 档案里没出现过的数字、时间、人名换成「X」（core/factguard.py）
        "early_show": "confirm",     # confirm = 截句确认后才上镜（不闪）；immediate = 出字就上镜，对方接着说了下一次覆盖
        "early_wait_s": 3.0,         # 抢跑的提词等截句确认最多这么久，等不到作废
        "context_s": 90,             # 喂最近多少秒对话
        "context_max_chars": 2500,
        "profile_max_chars": 1500,
        "min_chars": 4,              # 规整后不到 4 个字（嗯 / 对 / 好的）不调模型
        "recent_n": 4,               # 记住最近几条上过镜的提词（给模型看、也防重复）
        "max_inflight": 2,           # 同时最多几句在判；再来只留最新一句待办，不排队
        "push_every_s": 0.3,         # 边出字边推镜片：每个分句或每 0.3 秒推一次（同一时刻最多一个在途显示请求，新的覆盖旧的）
        "first_push_chars": 6,       # 第一次上镜至少凑够这么多字（或一个分句），别只亮一两个字
        "hold_after_fast_s": 8,      # 主人按镜腿 / 口头指令的快反上镜后这么久内，提词不盖掉它
        "skip_word": "跳过",
        "temperature": 0.3,
        "max_output_tokens": 128,    # 提词输出平均 10 个 token、最长约 40
        "timeout_s": 8,
        "display_wait_s": 4,
    },
    "walk": {
        # 漫游陪伴（core/walk.py，python3 brain/run.py --walk）
        "name": "Nova", "name_alias": [],  # 助手名字（人设里用；旁听时主人叫这个名字 = 切回语音并回他）
                                           # 叫名字比对不分大小写、忽略空格（Nova / nova / No va 都算）；中文转写的写法放 name_alias
        "pack": "walk",                    # 提示词在 brain/packs/<pack>/（pack.toml 的 [walk] prompt，默认 walk.md）
        "model": "", "fallback_models": [],   # 空 = 沿用 [fast] 的 model / fallback_models
        "reply_model": "",                 # 主人问话 / 按镜腿单独用的模型（空 = 同 model）；实测附图首字 p50：3.6-flash 2.3 秒、3.1-flash-lite 1.6 秒
        "reply_image": "auto",             # auto = 主人这句不像在问眼前的、且画面模型刚看过（差不多 / reply_image_fresh_s 秒内看过）→ 回话不附图；always = 总附
        "reply_image_fresh_s": 30,         # 边走边聊画面一直在变，只认「差不多」几乎句句附图；这么久内送过图就算看过（0 = 只认差不多）
        # 不附图的回话走快模型流式（纯文字，首字约 0.4 秒；Gemini 不附图约 1.4 秒）；auto = [fastllm] model，空 = 关掉，全走多模态模型。
        # 用 [fastllm] 的地址 / 钥匙 / 价格；首字 reply_text_timeout_s 秒没来或报错 → 退回多模态模型。主动搭话（要看画面）不走这条
        "reply_text_model": "auto", "reply_text_timeout_s": 4, "reply_text_temperature": 0,   # 温度 0 = 同 temperature
        "thinking_level": "minimal", "media_resolution": "MEDIA_RESOLUTION_LOW",   # LOW ≈ 280 token 一张，比 MEDIUM 省一半、快一点
        "temperature": 0.8, "max_output_tokens": 200, "timeout_s": 12,
        "price_in_per_m": 0, "price_out_per_m": 0,   # 0 = 沿用 [fast] 的价格（记账并入 [budget] 每小时上限）
        "profile_max_chars": 800,          # 主人档案带多少字（0 = 不带）
        # 位置（可替换来源）：auto（默认）= 手填 place 有值用手填，否则用手机定位（GlassPhone 0.7.1 GET /location）；config = 只用手填
        "place_source": "auto", "place": "",
        # 手机定位：约每 loc_interval_s 秒问一次手机；按速度估计已走出 loc_move_m 米提前问（两次至少隔 loc_min_gap_s）
        "loc_interval_s": 60, "loc_move_m": 150, "loc_min_gap_s": 15, "loc_tick_s": 2,
        "loc_max_age_s": 30, "loc_timeout_ms": 4000,   # 手机上现成的位置 ≤ max_age 秒直接用，否则现定，最多等 timeout_ms
        "loc_retry_s": 30, "loc_noperm_retry_s": 120,   # 失败（超时 / 连不上）多久再试；没权限 / 定位关着多久再试
        "loc_stale_ok_s": 600,             # 现定超时但手机手上有不超过这么旧的位置 → 先用（标「几分钟前的定位」）
        "loc_requery_m": 400,              # 离上次定地名的点走出这么远才重新反查地名 / 附近（联网搜索花钱，记进预算）
        "loc_keep_m": 1000,                # 重查没查到时：离上次定地名的点不到这么远先沿用旧地名，远了就不提地名
        "loc_search_level": "district",    # 手机没给地址、按坐标联网查时位置文字留到哪：district（默认，实测模型认路偏 1 公里多）/ road
        "nearby": True, "nearby_n": 6, "nearby_cache_days": 7, "nearby_retry_s": 600,   # 有 place 时用带 Google 搜索的 Gemini 查一次附近可去的地方（缓存 logs/walk_nearby.json）
        "search_key_name": "GEMINI_SEARCH_API_KEY", "search_model": "", "search_usd": 0.035, "search_tries": 2,   # search_model 空 = [fast] model；search_usd = 每次搜索计费估算
        # 高德（core/amap.py）：有 AMAP_API_KEY 才用（没有就用手机地址 / 联网搜索）；手机坐标 → 逆地理（准到路）+ 周边搜索（带方位距离）
        # 走出 amap_regeo_move_m 米重查逆地理、amap_around_move_m 米重查周边；失败后 amap_retry_s 秒内不再试
        "amap": True, "amap_key_name": "AMAP_API_KEY", "amap_endpoint": "", "amap_proxy": "", "amap_timeout_s": 4,
        "amap_regeo_radius_m": 300, "amap_around_radius_m": 1200, "amap_types": "", "amap_sortrule": "weight",   # types 空 = core/amap.DEFAULT_TYPES
        "amap_regeo_move_m": 150, "amap_around_move_m": 400, "amap_retry_s": 30,
        "guard_names": True,               # 念出口前防编：没依据的具体地名、「某某说过」引语 → 主动搭话整句不念，回话去掉那一块
        # 看：取图来源可替换（phone_photo = 手机 SDK 定时拍照）；回话只用手上最近一张，从不等新照片
        "frame_source": "phone_photo",
        "photo_interval_s": 4, "photo_timeout_ms": 7000,
        # frame_source = "glass_frames"（眼镜 GlassEar 0.5.3 自己开摄像头的连续帧）的参数，说明见 config.example.toml [walk]
        "glass_fps": 1, "glass_w": 640, "glass_h": 480, "glass_q": 60, "glass_thr": 0.15, "glass_keep_s": 5, "glass_kbps": 200,
        "glass_rot": "auto", "glass_lease_s": 60, "glass_wait_ms": 3000, "glass_blur_min_sharp": 13.5,
        "glass_photo_fallback": False, "glass_photo_fallback_after_s": 30,
        "change_thr": 0.2,                 # 跟上一张送过模型的比，缩略图差异 ≥ 它 = 画面有新东西（真机标定：同一画面 ≤ 0.13，换画面 0.2～1.4）
        "blur_min_sharp": 0,               # 0 = 沿用 scene.blur_min_sharp（15）；糊的照片不送，除非离上次送图已超 blur_accept_after_s
        "blur_accept_after_s": 20,
        "frame_max_age_s": 20,             # 回话附的画面最多这么旧
        "see_min_interval_s": 8,           # 画面变了但这会儿不该开口：最快每这么久让模型看一眼（只更新「看见」和记忆）
        "memory_n": 16,                    # 「一路上看到的」记几条
        "save_photos": "sent",             # sent = 只存送过模型的 | all | none
        # 听
        "owner_pause_s": 0.6,              # 主人声道停顿这么久截句（= 确认主人说完）
        "early_pause_s": 0.3,              # 停顿这么久先转写、抢跑调模型（声音扣住等截句确认）
        "owner_min_voiced_s": 0.4, "owner_max_utt_s": 9.0,
        "barge_min_s": 0.25,               # 主人声道连续有声这么久 = 主人开口：助手立刻停嘴
        "barge_echo_margin_db": 6,         # 眼镜正在放声音时打断门槛再抬高这么多（防眼镜自己的声音漏进主人声道；真机待标定）
        "cont_cancel_s": 0.8,              # 主人一口气说这么久：之前那句还没念出口的回话作废，等这句一起回
        "other_min_s": 0.5,                # 全场有人声、主人声道没声连续这么久 = 旁人在说
        "other_pause_s": 0.6, "other_utt_min_s": 0.6,   # 旁人一句：旁人帧中间空够 other_pause_s（或主人开口）截句；人声不到 other_utt_min_s 不转写
        "transcribe_others": True,
        "dialog_n": 14, "dialog_max_age_s": 600, "min_reply_chars": 2,
        "aside_after_other_s": 6,          # 旁人刚说完这么久内主人接话（没叫助手名字）= 多半在回那个人：不出声回（还没攒够旁听证据时也不插嘴）
        # 自由对话（VOICE）/ 旁听（TEXT）：conv_window_s 内旁人 ≥ conv_other_min_s 秒、主人 ≥ conv_owner_min_s 秒、交替 ≥ conv_switch_min 次 → 旁听
        "conv_window_s": 30, "conv_other_min_s": 1.5, "conv_owner_min_s": 1.0, "conv_switch_min": 2,
        "spurt_gap_s": 0.6, "spurt_min_s": 0.3,
        "text_exit_other_s": 20,           # 旁人这么久没声音（走了）→ 回语音
        "text_exit_quiet_s": 12,           # 两边都安静这么久 → 回语音；主人叫名字立刻回
        "text_min_gap_s": 4, "text_hold_s": 15, "text_max_width": 20,
        # 节奏
        "min_gap_s": 10,                   # 两次主动搭话至少隔这么久
        "quiet_backoff": 1.7, "max_gap_s": 90,   # 连续 N 句主动搭话主人都没接：间隔 × 1.7^N，封顶 90 秒（他可能在想事）
        "after_talk_gap_s": 6,             # 任何一次说话（主人或助手）后这么久内不主动
        "idle_chat_s": 40,                 # 画面没新东西、大家都安静这么久：她可以主动起个话头（模型可选择不说）
        "wearer_quiet_s": 2.5, "others_hold_s": 8,
        "repeat_sim": 0.6,                 # 主动搭话跟最近说过的相似度 ≥ 它就不念
        "reply_hold_s": 3.0,               # 回话等截句确认 / 等主人说完最多这么久
        # 说 / 显示 / 佩戴
        "speak": True, "first_clause_min_chars": 4, "caption_hold_s": 3,
        # 漫游皮肤用 os（极简系统风）；hud status 推 LISTEN / THINK / VOICE / TEXT / IDLE / PAUSE（见 core/walk.py 文件头）
        # mode_label 空 = 「WALK · <name>」；tele：auto = 只在非 os 皮肤推遥测（os 不显示，不白花调用）/ on / off
        "hud": True, "skin": "os", "mode_label": "", "tele": "auto", "tele_every_s": 1.0, "boot": True,
        "os_min_glass_ver": "0.5.2",       # 眼镜 App 低于这个版本发 term（os 版式从 0.5.2 起有）
        "os_caption_width": 18, "os_caption_lines": 6,   # os 字幕：这段话到目前的全部行（每行 ≤ 18 字宽、最多 6 行）
        "wear_pause": True, "wear_off_s": 20, "wear_on_s": 8, "status_poll_s": 1.0,
    },
    "modes": {
        # 常驻三态（core/modes.py，python3 brain/run.py --resident）
        # 待命（关麦，只留镜腿和心跳）/ 场景 / 漫游，同一时间只开一种。双击镜腿 = 唤醒 / 关上；唤醒后「名字 + 动作词」切场景 / 漫游 / 换包
        "wake_mode": "last",             # 待命双击唤醒到：last = 上次用的（没记录 → scene）| scene | walk
        "restore": "last",               # 进程重启：last = 回到上次的模式 | standby = 总是回待命
        "restore_pack": True,            # 重启时背板包也回到上次的（[pack] name / --pack 不是 plain 时以它们为准）
        "state_file": "state/modes.json",  # 相对 brain/
        "ctl_port": 8783,                # 本机切模式口（只绑 127.0.0.1；brain/tools/mode.py 用）；0 = 不开
        "scene_kind": "通用",            # 唤醒到场景时的种类
        "standby_mic_off": True,         # 待命关两路麦克风（/ear/stop + /audio/stop），唤醒时重开
        "standby_tap_interval_s": 3.0,   # 待命关麦时龙头空拉的间隔（唤醒时恢复）；0 = 不改
        "leak_check_s": 30.0,            # 待命时多久查一次「麦克风是不是又自己开了」（重连后手机可能重开），开了就再关
        "standby_listen": False,         # 待命监听口令：只开主人声道、断句 + 本机转写，没叫名字的句子直接丢（默认关：双击唤醒更省电）
        "listen_max_utt_s": 6.0,         # 待命监听单句最长（口令很短）
        "wear_standby_s": 0,             # 唤醒状态下摘下眼镜超过这么久 → 回待命；0 = 沿用 [scene] wear_mic_off_s（180 秒）
        "wear_poll_s": 2.0,              # 唤醒状态下多久看一次佩戴信号（/status?lite=1）
        "voice_cooldown_s": 3.0,         # 一次切换后这么久内不认第二次口令
        "max_gap_chars": 6,              # 名字和动作词之间最多隔几个字（去标点后）
        "name_fuzzy": 0.8,               # 名字拼音近似门槛（诺娃 / 诺瓦 = 1.0，罗娃 = 0.9）
        "word_fuzzy": 0.8,               # 动作词拼音近似门槛
        "confirm_show": True,            # 切换后镜片短提示（【场景】帮你听着）
        "confirm_say": True,             # 切换后念一声（speech.say，吃 [voice] 音量）；false = 只显示
        "notice_hold_s": 4.0,            # 镜片提示留多久（还是这行就清掉）
        "walk_voice_wait_s": 2.5,        # 进漫游前最多等确认那一声念完（漫游自己有回声窗，别把这声当旁人）
        "stop_wait_s": 8.0,              # 切走时等旧模式线程退出最多这么久（拍照循环可能正卡在一次 7 秒的拍照里）
        "words": {                       # 口令动作词（前面得有助手名字，[walk] name / name_alias）
            "walk": ["出去走走", "回去走走", "出发", "陪我走走", "逛逛"],
            "scene": ["开工", "帮我听着", "提词"],
            "standby": ["休息", "下班", "先这样", "关上", "关掉"],
            "eq": ["情商模式"],          # 场景 + eq 包
            "plain": ["正常模式"],       # 场景 + plain 包
        },
        "say": {"standby": "先休息啦", "scene": "好，帮你听着", "walk": "走，出发", "eq": "情商模式", "plain": "正常模式"},
        "show": {"standby": "双击镜腿唤醒", "scene": "帮你听着", "walk": "{name}陪你走走", "eq": "情商模式", "plain": "正常模式"},
    },
    "rec": {
        # 第一视角录像（core/rec.py）
        # 眼镜录摄像头 + 镜片 HUD + 现场声 + 播放声；之后用 brain/tools/rec/pull.py 拉、render.py 合成
        "enabled": True,
        "auto": ["walk", "eq"],          # 进这些模式自动开录、离开自动停：walk = 漫游；eq = 场景 + 情商包；scene = 场景 + 其他包
        "stop_on_standby": True,         # 进待命一律停（含口令手动开的）
        "tag_by_mode": True,             # 录像 id 后面带 _walk / _eq（手动开的带 _manual）
        "w": 1280, "h": 720,             # 传感器方向（同 /ear/frame hires 口径）；落盘是转正的竖图 720×1280
        "fps": 30, "kbps": 6000,
        "hud": True, "hud_fps": 15,      # 镜片画面一起录（480×380 黑底）
        "seg_s": 60,                     # 每段秒数（App 被杀最多丢最后一段）
        "max_min": 40,                   # 单条录满自动停
        "voice": True,                   # 口令「开始录像 / 停止录像」（主人声道，不用叫名字；整句 ≤ voice_max_chars 字才算）
        "voice_max_chars": 16,
        "notice": True,                  # 口令开停时镜片提示一行
        "timeout_s": 10,                 # 单次请求超时（开录 / 停录至少 15 秒）
        "status_poll_s": 20,             # 录着时多久对一次手机（发现手机自己停了）；0 = 不对
        "unsupported_retry_s": 600,      # 手机 App 没有 /ear/rec 时，隔多久再试（换了新 App 不用重启大脑）
        "stop_on_exit": False,           # 大脑退出时停录（默认不停：重启后进同一模式会接着用手机上那条）
        "start_extra": {},               # 开录时原样多带的参数（GlassPhone 0.7.6 还认 hud_kbps / play_latency_ms / wake，如 {"hud_kbps": 1000}）
    },
    "budget": {
        "max_usd_per_hour": 1.0,         # 按钱记账的模型（Gemini + 快模型）滚动 60 分钟估算花费上限；≤0 不限
        "max_slow_calls_per_hour": 40,   # codex 滚动 60 分钟次数上限；≤0 不限
    },
    "strategy": {
        "enable": True,                  # 策略线（core/strategy.py）：主人说话时「下一步 / 备」、等对方时「预判 / 备答首句」
        "next": True, "next_delay_s": 0.3, "next_every_s": 5.0, "next_min_new_chars": 6,
        "guess": True, "guess_max_wait_s": 10.0, "guess_use": True, "guess_hit_min": 0.5, "guess_need_question": True,
        "guess_ttl_s": 90, "keep_sim": 0.6, "max_tokens": 96,
    },
    "deep": {
        "enable": True,                  # 对话中的慢脑（core/deep.py）：KTV 开着时，对方每说完一句想一次（新的作废旧的）；codex 定时轮让位
        # 选型：gemini-3-flash-preview + thinking low 实测耗时 p50 2.3 / p90 2.5 / 最大 5.0 秒，猜对方下一问最准；快模型开思考兜底
        "provider": "gemini", "fast_model": "", "fast_thinking": True,   # fast_model 空 = [fastllm] model
        "gemini_model": "gemini-3-flash-preview", "gemini_thinking": "low", "fallback": "fastllm",
        "trigger": "both",               # other = 对方每说完一句；both = 主人答完（停 1.5 秒）也想一次（提前猜中下一问多半靠这一触发）
        "prompt": "deep.md", "temperature": 0.4, "max_tokens": 3000, "timeout_s": 12, "max_s": 15,
        "context_s": 240, "context_max_chars": 4000, "profile_max_chars": 1500, "min_chars": 4,
        "active_window_s": 90, "max_width": 22, "show_s": 60, "set_directive": True,
    },
    "pack": {
        "name": "plain",                 # 背板包（core/pack.py，brain/packs/<名>/）；plain = 标准版（不覆盖任何东西）
        "ctl_port": 8781,                # 本机切包口（只绑 127.0.0.1）；0 = 不开
    },
    "hud": {
        "send": "auto",                  # auto = 手机 routes 有 /hud 且眼镜 ≥ min_glass_ver 才发；on / off 强制
        "min_glass_ver": "0.5.0", "tele_every_s": 1.0,
    },
    "mirror": {
        "url": "",                       # 桌面镜像页（录屏用）；有值时 roll / hud 原样抄一份 POST 到 <url>/text、<url>/hud，非阻塞、失败不重试
        "timeout_s": 0.8,
    },
    "voice": {
        # 统一朗读入口 core/speech.py（say / say_stream / synth_wav）
        "engine": "volc",                # volc = 火山引擎豆包语音；mac = Mac `say`。volc 没配音色 / 失败（超时、报错、没钥匙）自动退回 mac
        "voice_id": "",                  # 火山音色 ID（官方音色或自己的复刻音色）；空 = 不用火山，直接系统朗读
        "resource_id": "",               # 这个音色发的 X-Api-Resource-Id；空 = 按音色自动选（S_ / icl_ 开头的复刻音色 → seed-icl-2.0，官方 → volc_resource）
        "fallback_voice_id": "",         # voice_id 合成失败时换这个音色再试；空 = 直接退 Mac
        "speed": 0,                      # 豆包语速 -50..100，0 = 正常
        # 分模式覆盖：[voice.<mode>] 小节（如 [voice.walk]）可覆盖 voice_id / resource_id / speed / volume_pct，speech.voice_cfg(cfg, mode) 取合并结果
        "volume_pct": 30,                # 朗读音量百分比：换算成眼镜音量档位 + PCM 细调，所有朗读统一吃它
        "timeout_s": 4,                  # 等首包 / 两包之间的最长秒数，超了退回 mac
        "prompt_mute": True,             # 静音眼镜系统提示音（「拍照模式开启」那组），我们的播放改走闹钟流；None = 不碰眼镜上的现值
        "volc_route": "auto",            # auto：先试 HTTP 合成（要开「语音合成 2.0」），没开就走实时接口照稿念；http / realtime 强制
        "volc_resource": "seed-tts-2.0",
        "proxy": "",                     # 同 [gemini] proxy；只对 http 路生效
        "keep_warm_s": 60,               # 实时会话说完留热多久（留热期内首包约 0.5 秒，冷连约 1.5～2 秒）；0 = 每句新连
        "mac_voice": "Tingting",         # 退回 Mac 时用的声音
        "mac_rate_wpm": 0,
        "stream_first_s": 1.0,           # say_stream：攒够这么多秒音频就先推第一段
        "stream_seg_s": 3.0,             # 之后每段至少这么长（结尾不足照推）
        # 段与段怎么接。auto = 眼镜 GlassEar ≥ 0.5.4 且手机 GlassPhone ≥ 0.7.5 时每段带
        # queue=1 排在正在放的后面（不掐字、段间无缝）；不支持时每段等上一段预计放完再推（不掐字，段间空零点几秒）。off = 一律走后者
        "queue": "auto",
        "queue_wait_max_s": 20,          # 退化路径最多等前一段多久（预计放完时刻出错时的兜底）
        "key_name": "VOLC_SPEECH_API_KEY",
        "key_file": "",                  # 空 = [gemini] key_file
    },
    "store": {
        "logs_dir": "logs",
        "save_audio": True,
    },
}


def _merge(base, over):
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _merge(base[k], v)
        else:
            base[k] = v
    return base


USER_CONFIG = os.path.join(BRAIN_DIR, "config.toml")
EXAMPLE_CONFIG = os.path.join(BRAIN_DIR, "config.example.toml")


def config_path(path=None):
    """用哪份配置（顺序见文件头）。"""
    path = path or os.environ.get("AGENT_GLASSES_CONFIG")
    return path or (USER_CONFIG if os.path.exists(USER_CONFIG) else EXAMPLE_CONFIG)


def _fill_linked(cfg):
    """几处「空 = 跟着别处走」的值在这里一次填好，用的地方不用再各自判断。"""
    fm = cfg["fastllm"].get("model") or ""
    for sec in ("prompter", "deep"):
        cfg[sec]["fast_model"] = cfg[sec].get("fast_model") or fm
    if cfg["walk"].get("reply_text_model") == "auto":
        cfg["walk"]["reply_text_model"] = fm
    for sec in ("fastllm", "voice"):
        cfg[sec]["key_file"] = cfg[sec].get("key_file") or cfg["gemini"]["key_file"]
    for k in ("model", "vad_model", "whisper_cli", "whisper_server"):
        cfg["asr"][k] = os.path.expanduser(cfg["asr"].get(k) or "")
    env = (os.environ.get("AGENT_GLASSES_PROXY") or "").strip()
    for sec, k in (("gemini", "proxy"), ("fastllm", "proxy"), ("voice", "proxy"), ("walk", "amap_proxy")):
        v = str(cfg[sec].get(k) or env).strip()
        cfg[sec][k] = "" if v.lower() == "direct" else v


def load_config(path=None):
    cfg = copy.deepcopy(DEFAULTS)
    path = config_path(path)
    if os.path.exists(path):
        with open(path, "rb") as f:
            _merge(cfg, tomllib.load(f))
    _fill_linked(cfg)
    cfg["_path"] = path
    sf = cfg["phone"].get("state_file")
    if sf and not os.path.isabs(sf):
        cfg["phone"]["state_file"] = os.path.join(BRAIN_DIR, sf)
    logs = cfg["store"]["logs_dir"]
    if not os.path.isabs(logs):
        cfg["store"]["logs_dir"] = os.path.join(BRAIN_DIR, logs)
    return cfg
