# brain：眼镜的大脑

跑在电脑上的一个 Python 进程。它从手机拿声音、照片和按键，问模型，再把字和语音送回眼镜。
只认手机的 HTTP 接口，不直接碰眼镜。换眼镜看 `docs/PORTING.md`，踩坑看 `docs/PITFALLS.md`。

## 准备

1. Python 3.11+。大脑本身只用标准库，可选依赖：`python3 -m pip install -r brain/requirements.txt`，缺了会自动退回。
2. `whisper.cpp`（`brew install whisper-cpp`）和转写模型文件，路径填在 `[asr] model`。
3. 钥匙：设环境变量，或写进 `~/.config/agent-glasses/keys.env`，每行 `名字=值`。`GEMINI_API_KEY` 必填，没有会直接退出。可选 `FASTLLM_API_KEY`（快模型）、`VOLC_SPEECH_API_KEY`（语音合成）、`AMAP_API_KEY`（漫游查周边）。
4. 配置：`cp brain/config.example.toml brain/config.toml`，照文件里的注释填。
5. `codex` CLI，慢思考用。没装就把 `[slow] enabled` 设成 `false`。

## 启动

真机先让眼镜端上线、开麦，再起大脑：

```bash
python3 glass.py mode app
python3 glass.py ear start --source MIC
python3 brain/run.py --once        # 第一次用它：立刻跑一次快反和慢思考，然后退出
python3 brain/run.py --resident    # 平时用它：待命 / 场景 / 漫游在一个进程里切
```

日志出现 `READY` 就可以用了，`Ctrl-C` 退出。启动时会拉起 `whisper-server`（8796，第二台 8795）。

| 参数 | 作用 |
|---|---|
| 不带参数 | 只有快反：单击镜腿问一次 |
| `--once` | 跑一次快反，等慢思考结束后退出 |
| `--scene [通用\|会议\|聊天]` | 一启动就进场景模式 |
| `--walk` | 一启动就进漫游。和 `--scene`、`--once` 互斥 |
| `--resident` | 常驻三态。和上面三个互斥 |
| `--stream` | 连续意识流，单独一个进程，说明见 [stream/README.md](stream/README.md)。`--stream-dir`、`--grants` 换目录和边界 |
| `--pack 名字` | 用哪个背板包：`eq`、`plain` |
| `--phone 地址`、`--prefer auto\|usb\|remote`、`--remote-url 地址` | 连哪台手机、走哪条路 |
| `--no-slow`、`--no-speak`、`--no-tap` | 关慢思考、不朗读、不在后台拉声音 |
| `--config`、`--logs-dir`、`--modes-state` | 换配置文件、存档目录、模式状态文件 |
| `--asr-port`、`--asr-aux-port`、`--modes-ctl-port`、`--pack-ctl-port` | 换端口。同时跑第二个大脑时必须换 |
| `-v` | 详细日志 |

## 三种模式（`--resident`）

| 模式 | 做什么 | 单击镜腿 |
|---|---|---|
| 待命 | 关麦省电，只等按键 | 拍照回答，没有声音上下文 |
| 场景 | 持续转写，对方说完就提词；后台出策略、纠错和小结 | 用照片加最近 60 秒声音回答 |
| 漫游 | 助手边看边听，用语音陪你走路聊天 | 说说眼前 |

切换有四种办法：

- **双击镜腿**：唤醒或关上。
- **滑动**：往前滑唤醒或轮换，往后滑关上。
- **说话**：助手名字加动作词，例如：Nova，出去走走。词表在 `[modes.words]`。
- **命令**：`python3 brain/tools/mode.py scene`，`walk`、`standby`、`status` 同理。

摘下眼镜会自动暂停，久了关麦、回待命。背板包是一组提示词、配置和界面，用 `python3 brain/tools/pack.py eq` 切，文件在 `brain/packs/`。`eq` 包里的说谎仪表是演示，不是真的测谎。

## 分层

| 层 | 做什么 | 代码（都在 `brain/core/`） |
|---|---|---|
| L0 听写 | 人声检测断句，本机 whisper 转写，标出我和对方 | `tap.py` `vad.py` `asr.py` `echo.py` |
| L1 哨兵 | 规则加快模型，判断要不要主动插话 | `sentinel.py` |
| L2 快反、提词 | 快反用 Gemini 看图答；提词先用快模型，1 秒没出字就同时问 Gemini | `pipeline.py` `prompter.py` `ktv.py` `factguard.py` |
| 对话慢脑、策略线 | 每轮多想几秒，给一条更深的建议 | `deep.py` `strategy.py` |
| L3 慢思考 | 后台用 `codex`（只读沙箱）纠错，给下一轮出指挥单，收尾写小结 | `slow.py` |

快模型是任意 OpenAI 兼容接口，在 `[fastllm]` 填地址和模型名；不填就全部走 Gemini。

## 其他文件

| 文件 | 管什么 |
|---|---|
| `run.py` | 入口：读配置、选路、起各个线程、分发按键 |
| `core/modes.py`、`core/scene.py`、`core/walk.py` | 三态切换、场景模式、漫游模式 |
| `core/phone.py`、`core/link.py`、`core/glasswatch.py` | 手机 HTTP 客户端、数据线和远程选路、眼镜端掉线拉回 |
| `core/keys.py`、`core/camera.py`、`core/rec.py` | 按键识别、拍照与取帧、第一视角录像 |
| `core/display.py`、`core/hud.py`、`core/page.py`、`core/mirror.py` | 文字上镜、界面状态、自定义页、电脑上的镜像 |
| `core/speech.py`、`core/tts_volc.py` | 朗读排队与打断、可选的语音合成 |
| `core/gemini.py`、`core/fastllm.py`、`core/amap.py` | 模型和地图客户端 |
| `core/config.py`、`core/store.py`、`core/budget.py`、`core/pack.py` | 默认配置、存档、花费上限、背板包 |
| `core/audio.py`、`core/opus.py`、`core/pinyin.py`、`core/util.py` | 音频、解压、口令模糊匹配、小工具 |
| `stream/` | 连续意识流：自己醒、自己定下次什么时候醒、自己决定说不说做不做 |
| `prompts/`、`packs/` | 提示词、背板包。改说话风格改这里，不用动代码 |
| `tools/latency_report.py` | 看提词慢在哪一段 |
| `tools/rec/pull.py`、`tools/rec/render.py` | 把录像拉到电脑、合成成片 |

## 配置和个人文件

- 查找顺序：`--config`，环境变量 `AGENT_GLASSES_CONFIG`，`brain/config.toml`，`brain/config.example.toml`。没写的键用 `core/config.py` 里的默认值。
- 访问模型要代理：设环境变量 `AGENT_GLASSES_PROXY`。
- 花费上限：`[budget] max_usd_per_hour`、`max_slow_calls_per_hour`。快模型要填了单价才计入。
- `brain/profile.md` 是你的个人档案，第一次跑快反或提词时自动生成空模板。写上称呼、偏好、常见的人，回答会更像你。
- `brain/config.toml`、`brain/profile.md`、`brain/logs/`、`brain/state/` 都被 git 忽略，不会提交。

## 存档

在 `brain/logs/` 下按天分目录：`decisions.jsonl` 是每次判断的输入、输出和耗时，`type` 分 `fast`、`prompt`、`slow`、`scene` 等；`transcript.jsonl` 是逐句转写；`directives.jsonl` 是指挥单；另有 `modes.jsonl`、`walk.jsonl`、`scene_summaries/`、`photos/`、`audio/`、`brain.log`。
里面有你和别人的真实对话，不要发给别人。不想存录音，把 `[store] save_audio` 设成 `false`。

## 测试

```bash
sh brain/tests/run_all.sh          # 不要真机、不联网、不花钱
sh brain/tests/run_all.sh --e2e    # 只跑端到端，要 whisper.cpp，几分钟
```

日志在 `brain/logs/_tests/`。手动试可以起假手机，连自己的端口：

```bash
python3 brain/tests/mock_phone.py --port 8790
python3 brain/run.py --phone http://127.0.0.1:8790 --asr-port 8797 --scene
```
