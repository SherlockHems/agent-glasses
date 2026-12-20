# 给 agent 的指引

你在替主人安装和修改一套 AI 眼镜系统。按顺序做，每步对照预期，不对就看下面的不行就。**标了 🙋 的步骤只有人能做**：停下来，用一句话告诉主人做什么，等主人说好了再继续。

规矩：

- **就在这个仓库所在的目录里装**，不要另外复制一份。除了本文写明的位置（`~/.config/agent-glasses/`、`~/models/`、安卓 SDK），不往别处放东西。
- **先查再装**：已经有的依赖直接用，不重装，不顺手升级主人的东西。
- 不要把钥匙写进仓库里的任何文件，不要打印钥匙的值，不要自己去主人电脑上翻找钥匙。
- 不要替主人在手机或眼镜上点授权框、登录账号，不要替主人接受条款。
- 不要打开 `grants.toml` 里 `[outside.…]` 的任何一项，不要把 `[slow] sandbox` 改成可写。
- 命令都在仓库根目录跑。

## 先问主人要装哪一档 🙋

动手之前先问这一句，等主人回答：

> 你要装哪一档？一，只在电脑上看意识流，不用眼镜，几分钟。二，全套眼镜，要一副 Rokid 眼镜、一部安卓 12 以上的手机、一把 Gemini 钥匙，还要下载几个 GB 的依赖和模型。

| 主人选 | 做哪些步 |
|---|---|
| 一，只看意识流 | 只做第 1 步，然后跳到最后的收尾清单 |
| 二，全套，设备和钥匙都齐 | 第 1 到 7 步，按顺序 |
| 二，但现在没有钥匙 | 第 1 到 3 步，第 4 步里不要钥匙的部分，第 5 步的不要钥匙那条。然后停下，请主人填钥匙 |
| 二，但现在没有眼镜或手机 | 第 1 到 5 步，第 6、7 步跳过，写进收尾清单 |

## 1. 在电脑上看意识流（两档都做，不用眼镜）

**先放录像**，不要钥匙，不要模型，不用装东西：

```bash
python3 --version                  # 预期：3.11 以上
python3 tools/replay_stream.py     # 会一直占着终端，放到后台跑
```

预期：打印一个网址。请主人用浏览器打开 http://127.0.0.1:8799/stream.html ，约 1 分 50 秒放完。告诉主人这是录像，不是现场在想。看完停掉它，下面要用同一个端口。

**再看它现场想**，要 Codex CLI 已登录，会用掉主人的额度，先问一声：

```bash
codex login status                        # 预期：Logged in
sh brain/stream/demo/night.sh start       # 三个后台进程：意识流、喂料、浏览器页
sh brain/stream/demo/night.sh status      # 等 30 秒再看，预期：三个都在跑，日志里有一行：想……
sh brain/stream/demo/night.sh stop        # 主人看够了就停。不停会一直跑、一直用额度
```

喂的是编出来的一天，按真实时钟放，13:30 之前启动能看到完整的。第一个念头约 20 秒出来，之后它自己定什么时候醒，几分钟没动静是正常的。

不行就：

- 没有 codex 或没登录 → 🙋 请主人装好并登录，或者给一个 OpenAI 兼容接口：照 [brain/stream/README.md](brain/stream/README.md) 的配置一节，加进 `brain/stream/demo/demo.toml`。这条路只对着本机假服务测过。主人都不想要，就停在录像这一步。
- `端口被占`、`Address already in use` → 8799 或 8798 有别的程序。多半是刚才的录像没停。
- 看出错原因 → `brain/state/stream_demo/stream.out`。

选第一档的，到这里就装完了。

## 2. 准备环境

**先查**，缺什么才装什么：

```bash
brew list --versions openjdk@17 whisper-cpp opus ffmpeg        # 每个都该有一行版本号
brew --prefix openjdk@17 && ls "$(brew --prefix)/share/android-commandlinetools"    # 安卓命令行工具
command -v adb sdkmanager
```

缺的再装，已有的从命令里删掉。`HOMEBREW_NO_AUTO_UPDATE=1` 是为了不顺手升级别的：

```bash
export HOMEBREW_NO_AUTO_UPDATE=1 HOMEBREW_NO_INSTALL_UPGRADE=1
brew install openjdk@17 whisper-cpp opus ffmpeg
brew install --cask android-commandlinetools android-platform-tools
```

**环境变量写进一个文件**。你每次开的终端可能都是新的，只 export 一次会丢。下面整段照抄：

```bash
mkdir -p ~/.config/agent-glasses
python3 -m venv ~/.config/agent-glasses/venv
cat > ~/.config/agent-glasses/env.sh <<'EOF'
export JAVA_HOME="$(brew --prefix openjdk@17)/libexec/openjdk.jdk/Contents/Home"
export ANDROID_HOME="$(brew --prefix)/share/android-commandlinetools"
export PATH="$HOME/.config/agent-glasses/venv/bin:$ANDROID_HOME/platform-tools:$PATH"
# 上网要走代理时，去掉下面两行的井号，端口换成主人的。大脑连模型看第一行，其他命令看第二行
# export AGENT_GLASSES_PROXY=http://127.0.0.1:端口
# export https_proxy=http://127.0.0.1:端口 http_proxy=http://127.0.0.1:端口 no_proxy=127.0.0.1,localhost
EOF
. ~/.config/agent-glasses/env.sh
python3 -m pip install -r brain/requirements.txt
```

**从这里往后，每开一个新终端，先跑一次** `. ~/.config/agent-glasses/env.sh`。已经有安卓 SDK 装在别处的，把 `ANDROID_HOME` 改成那个目录。

安卓 SDK 组件。先看有没有，`ls "$ANDROID_HOME/platforms" "$ANDROID_HOME/build-tools"` 里有 `android-35` 和 `35.0.0` 就跳过。没有就装：

🙋 装之前要接受安卓 SDK 的条款。请主人自己跑 `sdkmanager --licenses` 看完逐条同意，或者明确说由你代为接受。

```bash
sdkmanager "platforms;android-35" "build-tools;35.0.0" "platform-tools"
```

预期：`"$JAVA_HOME/bin/java" -version` 显示 17，`adb version` 有输出。

不行就：

- 下载慢或连不上 → 打开 env.sh 里的代理两行。**gradle 不认这两个变量**，要在主人的 `~/.gradle/gradle.properties` 里写 `systemProp.https.proxyHost=127.0.0.1` 和 `systemProp.https.proxyPort=端口`，改之前先问，别覆盖原有内容。
- `brew` 不存在 → 请主人先装 [Homebrew](https://brew.sh)。Linux 没试过，路径要自己改。

**跑一遍测试**。不要真机，不联网，不花钱：

```bash
sh brain/tests/run_all.sh
```

预期：11 行，每行都是 `PASS`，合计约 500 个用例。**正常要 4 到 7 分钟**，机器忙的时候更久；每跑完一组才出一行，其中 `test_rec`（录像合成）一组就要 1 分半到 4 分钟，中间没有输出不是卡死。放到后台跑，同时可以往下做第 3 步。
不行就：看 `brain/logs/_tests/<名字>.log`。机器很忙时，计时类的用例偶尔会红，等编译停了单独重跑那一个：`python3 brain/tests/<名字>.py`。

## 3. 编译两个 App（顺序不能反）

```bash
(cd glass-app && ./gradlew assembleDebug)                    # 眼镜端
(cd phone-app && ./gradlew assembleDebug testDebugUnitTest)  # 手机端，会把上一步的眼镜安装包打进去
```

预期：两次 `BUILD SUCCESSFUL`。依赖已经下载过的话各要几秒到两三分钟；第一次要下载 gradle 和依赖，时间看网速，没测过。
电脑同时在干别的，加 `--max-workers=3`。依赖都下载过、这会儿没网，加 `--offline`；第一次编译不能加。

**核验安装包**：

```bash
BT="$ANDROID_HOME/build-tools/35.0.0"
G=glass-app/app/build/outputs/apk/debug/app-debug.apk; P=phone-app/app/build/outputs/apk/debug/app-debug.apk
for f in $G $P; do "$BT/aapt2" dump badging $f | head -1; "$BT/apksigner" verify $f && echo 签名有效; done
unzip -p $P assets/glassear.apk | cmp - $G && echo 手机包里的眼镜程序和刚编的一致
```

预期：包名是 `dev.agentglasses.ear` 和 `dev.agentglasses.phone`，两次签名有效，最后一行一致。眼镜包约 6 MB，手机包约 13 MB。
要用 `aapt2`。旧的 `aapt` 会在系统图标上报错，那不是包坏了。

不行就：

- 依赖下载失败 → `maven.rokid.com` 要能访问，厂商的 SDK 只在那里有。
- `SDK location not found`、`Unable to locate a Java Runtime` → 这个终端没跑 env.sh。
- 找不到眼镜安装包 → 先编 glass-app。改过 `glass-app/` 后，两个都要按顺序重编。

## 4. 配置

不要钥匙的部分：

```bash
[ -f brain/config.toml ] || cp brain/config.example.toml brain/config.toml      # 已有就别覆盖
touch ~/.config/agent-glasses/keys.env && chmod 600 ~/.config/agent-glasses/keys.env
ls -lh ~/models/ggml-large-v3-turbo.bin       # 已经有就跳过下面这行
mkdir -p ~/models && curl -L -C - -o ~/models/ggml-large-v3-turbo.bin https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-large-v3-turbo.bin   # 约 1.6 GB，先问主人
```

没装 Codex CLI 的，在 `brain/config.toml` 的 `[slow]` 里设 `enabled = false`。

🙋 **钥匙请主人自己填**，写进 `~/.config/agent-glasses/keys.env`，一行一个。填好跟你说一声就行，不要让主人把钥匙发给你：

```
GEMINI_API_KEY=…      # 全套必填，看图和兜底。在 https://aistudio.google.com/apikey 申请
FASTLLM_API_KEY=…     # 建议：任何 OpenAI 兼容、首字快的流式接口
```

有第二把的话，再把它的 `base_url` 和 `model` 填进 `brain/config.toml` 的 `[fastllm]`。不填也能跑，提词会慢一些。其余选项（语音、地图、代理）在配置文件开头有清单。

**主人现在没有钥匙**：别停在这里等。跳过这一段，去做第 5 步里不要钥匙的那条，做完再统一告诉主人还差什么。

## 5. 不接真机，先验证大脑

**不要钥匙**，转写是真的，模型是假的。要第 4 步的转写模型：

```bash
python3 brain/tests/test_mock_plumbing.py     # 约 1 分钟
```

预期：每行都是 ✓，最后一行：全部通过。

**有 Gemini 钥匙再加一条**，会真的问一次模型，花费很小：

```bash
python3 brain/tests/mock_phone.py --port 8790 > /dev/null 2>&1 & MOCK=$!; sleep 1
python3 brain/run.py --once --no-slow --phone http://127.0.0.1:8790 --asr-port 8797
kill $MOCK
```

预期：日志里依次有拍照、转写、模型输出，最后自己退出。没有钥匙时它会打印启动不了和该填哪里，不是坏了。

## 6. 准备真机 🙋

1. 眼镜按厂商的 App（Hi Rokid）配对好，账号已登录，打开眼镜的开发者模式。入口以厂商文档为准。
2. 手机打开开发者选项和 USB 调试，有 USB 安装 开关的也打开。
3. 用数据线把手机接到电脑，手机弹出允许 USB 调试时点允许。

## 7. 安装、连上、跑起来

```bash
adb devices                                    # 预期：一行 <序列号>  device
python3 glass.py setup --install --launch      # 装手机 App、建 adb forward、打开 App
```

🙋 手机上弹安装确认就点安装；App 打开后点：2. 授权并启动服务。

```bash
python3 glass.py status        # 预期：授权有了，会话是 Started
python3 glass.py mode app      # 把眼镜端程序装进眼镜并拉起，第一次要一两分钟
```

🙋 眼镜里弹麦克风、相机授权时，主人用镜腿点允许。

```bash
python3 glass.py ear status                  # 预期：有心跳，麦克风权限已给
python3 glass.py ear start --source MIC
python3 glass.py text "你好"                  # 🙋 问主人镜片上看到没有
python3 glass.py photo                       # 预期：照片存到 photos/
python3 brain/run.py --once                  # 立刻跑一次：拍照 → 转写 → 答案上镜片
python3 brain/run.py --resident              # 常驻，放后台。双击镜腿唤醒或关上
```

预期：日志出现 `READY`；短按镜腿，几秒后镜片有字。

**让它主动开口**：出门时用漫游，`python3 brain/run.py --walk`，或者常驻着的时候跑 `python3 brain/tools/mode.py walk`。这是真机上跑过的主动开口。连续意识流另开一个进程 `python3 brain/run.py --stream`，它跟着漫游的日志看和听；加 `--phone http://127.0.0.1:8765` 才会把字送上镜片，这一段还没在真机上跑过，要告诉主人。
跑之前提醒主人：麦克风和相机会一直开着，先告诉身边的人。

三种模式、口令和存档见 [brain/README.md](brain/README.md)。

不行就：

- `unauthorized` → 手机上没点允许调试，拔插一次重来。
- 授权没有回调 → Hi Rokid 没登录，或眼镜绑的不是这台手机。
- 手机 App 重装或重启过 → 授权只存在进程里，要主人再点一次启动服务。
- 心跳没了 → 眼镜系统强停了程序。大脑跑着时会自动拉回，手动是 `python3 glass.py mode app`。
- 其他现象先查 [docs/PITFALLS.md](docs/PITFALLS.md)。

## 收尾清单

装完，或者走到做不下去的地方，按这张单子回报主人，一项不少，没做的写没做：

1. 装的是哪一档，装在哪个目录。
2. 意识流：录像放过没有，现场想过没有，**后台进程停了没有**（`sh brain/stream/demo/night.sh status`）。
3. 测试：几组 PASS、几组 FAIL，用例总数；手机端单元测试过没过。
4. 两个安装包的完整路径、大小，核验过没有。
5. 往仓库外面放了什么：`~/.config/agent-glasses/` 里的文件、`~/models/` 里的模型、brew 装了哪几个、动没动 `~/.gradle/gradle.properties`。
6. 真机那几步走到哪，主人在镜片上亲眼看到字没有。
7. **还差主人做什么**，一条一句：填钥匙、插线、点允许……
8. 中途出过什么错，怎么绕过去的；哪些没验证。

然后停掉你起的后台进程：录像回放、模拟手机、`(cd glass-app && ./gradlew --stop)`。

## 主人想改东西时

| 主人说 | 去哪改 |
|---|---|
| 让它更主动、更安静一点 | 意识流的性子在 `brain/stream/prompt.md`，漫游的在 `brain/packs/walk/walk.md`。说明和边界见 [brain/stream/README.md](brain/stream/README.md) |
| 给它多接一个信息来源 | 照 [docs/STREAM_INPUTS.md](docs/STREAM_INPUTS.md)，在 `brain/stream/inputs/` 加一个小文件 |
| 让它替我发消息、花钱 | 先把 [README.md](README.md) 的边界和安全一节念给主人听。边界文件由主人自己改，你不要替主人打开 |
| 镜片上显示某某 | 写一页：[docs/CUSTOM_HUD.md](docs/CUSTOM_HUD.md)，先在浏览器里给主人看 |
| 一直在动的整页界面（导航、菜谱、字幕翻译……） | [docs/SKIN.md](docs/SKIN.md)：先写网页版给主人看，再移植到眼镜端 |
| 说话风格、提词规则 | `brain/prompts/`，或在 `brain/packs/` 新建一个包 |
| 换模型、调快慢 | `brain/config.toml` |
| 换成别的眼镜 | [docs/PORTING.md](docs/PORTING.md) |
| 出门也能用 | 手机和电脑都登录 Tailscale，插一次数据线让大脑记住口令，见 [brain/README.md](brain/README.md) |

**加一页**：在 `pages/` 写一个文件 → `tools/page.py shot` 画一帧自己先看 → `hud_mirror` 给主人看 → `tools/page.py push` 上镜。
**换皮肤**：自定义页用 `--skin 名字`（`pages/skins/`）；内置 HUD 用 `python3 glass.py ear cfg --json '{"skin":"os"}'`，可选 `plain`、`term`、`os`。新做内置皮肤按 `hud_mirror/static/skins/README.md`。
皮肤里贴着实物的标注，位置全靠大脑发来的数据，识别和跟踪没做。别跟主人说它会自动贴合。

改完跑 `sh brain/tests/run_all.sh`；动了 Kotlin 再跑第 3 步。要把改动公开，先跑 `python3 tools/scan_secrets.py`，零命中再推。它会拿 `~/.config/*/keys.env` 里的钥匙逐个比对，只报位置，不打印值。
