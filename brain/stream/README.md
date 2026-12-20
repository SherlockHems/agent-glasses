# stream：一条一直醒着的意识流

没有按钮，没有唤醒词，没有逐步确认。它自己醒着，自己决定什么时候醒、什么时候开口、什么时候动手。

```bash
python3 brain/run.py --stream          # 不要眼镜、不要 Gemini 钥匙也能跑。要 codex CLI 已登录，或者换成接口，见下面
python3 hud_mirror/server.py           # 另开一个终端，浏览器打开 http://127.0.0.1:8799/stream.html 看它在想什么
```

## 和定时任务差在哪

| | 定时任务 | 这里 |
|---|---|---|
| 什么时候跑 | 人写死的间隔 | 每想完一轮，它自己定下次几秒后醒，并写下在等什么（最短 20 秒；主人醒着最长 10 分钟，睡着最长 45 分钟） |
| 从哪儿开始想 | 每次从零 | 接着上一个念头。最近的原文、滚动浓缩、长期记忆三层都在，杀掉重开也接得上 |
| 睡着时来了新东西 | 等下一次 | 耳朵一直开着：每来一批（两秒内的并成一批），马上由一次便宜的快判断定立刻醒、早点醒还是只记着，连同理由和耗时记进流里。它在想别的事时也照听 |
| 没事的时候 | 照样发一份 | 沉默是正常结果，每次都写下为什么不说 |
| 动手 | 弹窗等你点 | 你一次写好边界，边界内直接做、做完记账；边界外不做，只记一行想做但没权限 |
| 夜里 | 一样 | 主人睡着时把这一天归进长期记忆，写一句第二天用得上的判断 |

## 读代码的顺序

| 文件 | 管什么 |
|---|---|
| `mind.py` | 主循环：等、醒、想、做、定下次。从这里读起 |
| `log.py` | 一条流就是一个只追加的 `stream.jsonl`。全部状态由它一行行算出来，所以重启等于接着想 |
| `attention.py`、`glance.md` | 睡着时的耳朵：快判断怎么攒批、怎么问、挂了怎么按规则兜底；`glance.md` 是它的提示词 |
| `hands.py`、`grants.example.toml` | 手和边界 |
| `mouth.py` | 镜片上一行字、耳边一句话、每天的流水账 |
| `model.py` | 用什么模型想：codex 命令行，或 OpenAI 兼容接口 |
| `prompt.md`、`tidy.md`、`research.md` | 平时想、睡前整理、查资料的提示词。改它的性子改这里 |
| `inputs/` | 信息入口，一个文件一个 |
| `stats.py` | 一条命令出统计 |

## 流目录

默认 `brain/state/stream/`，用 `--stream-dir` 换。不进 git。

```
stream.jsonl     看到的、想到的、说的、做的、没做成的，每样一行，只追加
memory/          长期记忆：people promises preferences open_loops tomorrow，旧版本在 memory/old/
work/            它自己的工作目录，写的东西都在这
journal/         每天一份流水账，给人看
inbox/           万能入口：往 .jsonl 追加 {"src": "消息", "text": "……"}，或者丢一个 .txt
calendar/        放 .ics        notes/       放你的待办和笔记 .md，它只读
recordings/      放录音         health/      放苹果健康的 export.xml
```

## 接上你自己的生活

| 入口 | 怎么接 |
|---|---|
| 眼睛、耳朵 | 另开一个 `python3 brain/run.py --walk` 或 `--resident` 连着眼镜，这边跟着它写的日志看和听 |
| 身体 | 手机上用 Health Auto Export 这类 App，往 `http://这台电脑:8798/health` 推 JSON。默认只听本机；要让手机连，把 `host` 改成局域网地址并设 `token` |
| 录音 | 让录音 App 同步到 `recordings/`，用本机 whisper 转写，要 ffmpeg 和 `[asr]` 配好 |
| 日程、笔记 | 把 `.ics` 和 `.md` 放进对应目录，或者在配置里把 `dir` 指到你现成的文件夹 |
| 其他 | 在 `inputs/` 放一个小文件，写法在 `inputs/__init__.py` 开头，十几行 |

镜片和耳朵要接真眼镜时加 `--phone http://127.0.0.1:8765`，或者在配置里写 `glasses = true`。

## 配置

写在 `brain/config.toml`，不写就用 `mind.py` 里 `DEFAULTS` 的值：

```toml
[stream]
min_wake_s = 20                  # 它自己定的间隔只在这两头收住
max_wake_s = 600                 # 主人醒着最长睡多久
max_wake_asleep_s = 2700         # 主人睡着最长睡多久

[stream.model]
provider = "codex"               # 或 "http"：任何 OpenAI 兼容接口，再填 base_url、name、key_name 和两个单价
name = ""                        # 留空 = codex 账号自己的默认模型。我们自己跑的是 GPT-6.3 Astra（填 "gpt-6.3-astra"）；填了用不了会退回默认并记一行日志。http 必须填
effort = "medium"

[stream.attention]
merge_s = 2                      # 几秒内来的并成一批判断
[stream.attention.model]         # 快判断用什么模型；没写的照抄上面，可以换成更便宜更快的
effort = "low"
timeout_s = 15                   # 超过就按规则兜底

[stream.inputs.health]
port = 8798
# host = "你的局域网地址"
# token = "十六位以上"

[stream.inputs.recordings]
on = false                       # 关掉一个入口
```

## 边界

`cp brain/stream/grants.example.toml brain/stream/grants.toml` 再改。默认：

- 可以：在自己的 `work/` 里读写整理起草，联网查资料，上镜片，出声
- 不行：对外发消息、花钱、下单、碰 `work/` 以外的文件。它想做时只会留一行 `want`，不会弹窗
- 额度：每天最多想几轮、快判断几次、花多少钱。到八成放慢一倍，到顶后按最长间隔醒，不会停

对外的事要开，就在 `[outside.…]` 里给它一个你自己写的脚本。**开之前想清楚**：它读得到陌生人发来的消息，里面可能藏着骗它的话；一旦能对外发，骗成一次就收不回来。至少把 `only_to` 写死，`per_day` 压低。

codex 在这里只负责想，不能动手（`core/codexbox.py`）：单独的配置目录，关掉命令行、连接器、子代理和电脑操作，只读沙箱兜底。模型回一段 JSON，真正动手的是 `hands.py`。查资料那一次只多开网页搜索，查询词会离开你的电脑。

## 看它活得怎么样

```bash
python3 brain/stream/stats.py [流目录]      # 跑了多久、醒了几次、间隔分布、沉默几次、说了做了什么、被什么惊醒、断过没有
tail -f brain/state/stream/journal/$(date +%F).md
```

## 虚构的一天

`demo/` 里有一个编出来的人和一天，喂料程序按真实时钟一条条放进各个真入口，材料里只写发生了什么，不写该怎么反应。

```bash
sh brain/stream/demo/night.sh start      # 意识流、喂料、浏览器页一起挂后台，13:30 之前启动能看到完整的一天
sh brain/stream/demo/night.sh status     # 还有 stats、stop
```

## 测试

```bash
python3 brain/stream/tests/test_stream.py     # 假时钟、假模型，几秒跑完
```

真模型的实测另外跑，要花额度：

```bash
python3 brain/stream/tests/live_ears.py cases <结果目录> [--fresh]                 # 虚构的一天里要紧的、相似的琐事、陷阱，逐条单独喂，看叫不叫得醒、几秒开口
python3 brain/stream/tests/live_ears.py play <结果目录> --start 13:47 --minutes 20   # 按真实快慢连着喂一段
```

假模型那份覆盖快判断叫醒、琐事不醒、判断挂了走兜底、合并、上限切换、想事情时照听、自己定醒来、被惊醒、沉默、边界内直接做、边界外不做、重启接着想、模型挂了退避、额度放慢、睡前整理和每个入口。

## 局限

- 十万火急的词（着火、救护车、心率越线这类）不等快判断直接叫醒，所以会被电视里的台词吵醒，醒来多半自己接着睡。
- 从一条要紧的新东西进来到它开口，用本机 codex 配 GPT-6.3 Astra 实测 17 到 21 秒（28 次）：攒批 2 秒，快判断 6 秒，想一轮 10 秒。抢不了几秒钟之内的事。
- 快判断挂了就按一张很宽的词表判，词也认不出的两分钟后自己看一眼；想事情的那个模型也挂了（例如额度用尽），它就只能记着，缓过来再想。
- 身体数据只有一个点跳出去时，它分不清是真的还是表带松了。
- 它会判断错。别把它当医疗、安防设备用。
- 你的日程、消息、身体数据会作为提示词发给你配置的模型服务商。
