# 给镜片加一个自定义界面

镜片是 480×380 的单绿画布，黑色等于透明。加一页 = 在 `pages/` 里加一个 Python 文件，不用动眼镜端和手机端。

## 1. 写一页

```python
# pages/hello.py
from core.page import Page


class Hello(Page):
    title = "你好"
    fps = 2                # 每秒最多画几帧
    skin = "frame"         # 外壳，可不写

    def setup(self, ctx):  # 上屏前一次
        self.n = 0

    def on_tap(self, ctx): # 镜腿短按
        self.n += 1

    def draw(self, c, t, ctx):   # 每帧从黑屏重画；t = 上屏后几秒
        c.text(240, 130, "你好", size=90, align="center")
        c.text(240, 250, f"按了 {self.n} 下", size=28, v=0.6, align="center")
```

## 2. 在浏览器里看

```bash
python3 hud_mirror/server.py       # 然后打开 http://127.0.0.1:8799/page.html?page=hello
```

存盘就刷新，代码写错会显示出错的行号。空格当作镜腿短按，V 只留画面。给页面喂数据：`server.py --data my.json`，页面里用 `ctx.data` 读，文件一改画面就变。

不开浏览器，直接看一帧：`python3 tools/page.py shot hello -o out/hello.png`，agent 用这个看自己画得对不对。

## 3. 导出

```bash
python3 tools/page.py export hello --seconds 6 --fps 30 -o out/hello       # 透明底 PNG 序列
python3 tools/page.py export hello --seconds 6 --fps 30 -o out/hello.mov   # 透明底视频（ProRes 4444），.webm 也行，要 ffmpeg
```

## 4. 上真眼镜

```bash
python3 tools/page.py push hello            # Ctrl-C 撤下；结束时打印每块耗时
```

想让大脑一启动就显示：`brain/config.toml` 里 `[pages] autostart = "hello"`。页面盖在内置 HUD 上面，撤下后 HUD 还在。

**这条通道还没在真机上验证**：两个 App 已编译通过，分块拼接有单元测试，电脑到模拟手机这段逐像素对过。真机上先跑 `push clock --seconds 30`，看它打印的每块耗时，再决定 `fps`。

工作方式：电脑把这一帧和上一帧比，只把变了的那块压成 16 级灰度 PNG，经手机分成 8 KB 一段发给眼镜；眼镜贴好回执，电脑才发下一块，所以链路慢时自动降帧率。整屏一般 2～6 KB。想流畅就让每帧变动的面积小一点，动画留给小图标，别整屏滚动。

## 画布

坐标单位是镜片像素，左上角是 (0, 0)。`v` 是亮度 0～1，最终压到 16 级。

| 方法 | 说明 |
|---|---|
| `c.text(x, y, 字, size, v, align, max_w)` | 一行字，y 是顶边；给了 `max_w` 就自动缩字号 |
| `c.wrap(x, y, 字, size, v, max_w, lines)` | 自动折行，返回下一行的 y |
| `c.line`、`c.poly`、`c.rect`、`c.circle` | 线、折线或多边形、方框（`r` 圆角，`fill=True` 填满）、圆 |
| `c.arc(cx, cy, r, 起, 止)` | 圆弧，0 度在正上方，顺时针 |
| `c.bar(x, y, w, h, p)`、`c.spark(x, y, w, h, 数列)` | 进度条（p 为 0～1）、小折线图 |
| `c.image(路径, x, y, w, h)` | 贴图，取亮度 |
| `c.d`、`c.im` | 底层 Pillow 对象，尺寸是 2 倍（960×760），想怎么画都行 |

经验：正文不小于 20，主角数字 60 以上；四边各留 14 像素；大片填满会刺眼、费电、挡视线，多用线条。字体默认找系统中文字体，要换就设环境变量 `AGENT_GLASSES_FONT`，或在皮肤里写 `font`。

两个例子：`pages/clock.py`（最小）、`pages/today.py`（带数据、动画、按键）。

## 皮肤：外壳和内容分开

页面只画内容；边框、背景、标题这些外壳放在皮肤里，换皮肤不用改页面：

```python
# pages/skins/neon.py
from core.page import Skin


class Neon(Skin):
    title, fps = "霓虹", 8
    font = None                    # 或字体文件路径

    def under(self, c, t, page):   # 画在内容下面
        c.circle(240, 190, 170 + 4 * (t % 1), v=0.15)

    def over(self, c, t, page):    # 画在内容上面
        c.text(40, 24, page.title, size=18, v=0.6)
```

预览加 `&skin=neon`，命令行加 `--skin neon`，`none` 是不要外壳。例子：`pages/skins/frame.py`、`pages/skins/nova.py`。

线条一直在动的整页界面（导航光带、锅沿倒计时这种）画在眼镜上更合适：写法见 [SKIN.md](SKIN.md)，自带六页。

内置 HUD（提词、字幕、状态那一套）的皮肤是另一条线：镜像页里放一个 JS 文件就能换，上真机要把画法移植成 Kotlin，见 `hud_mirror/static/skins/README.md`。
