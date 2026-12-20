# NOVA 皮肤：给镜片加一个整页界面

镜片是 480×380 的单绿画布，黑色等于透明，靠亮暗分层。NOVA 是一套整页皮肤：细线、表盘、贴着路面和台面的图形，25 帧/秒。自带六页：开机问候 `boot`、菜谱 `recipe`、骑行导航 `nav`、字幕翻译 `caption`、歌词频谱 `lyrics`、响指识物 `snap`。

## 先选走哪条路

| 你要什么 | 走哪条 | 要重编眼镜端吗 |
|---|---|---|
| 显示几行字、一张小图，改起来快 | `pages/` 里写 Python，见 [CUSTOM_HUD.md](CUSTOM_HUD.md)；想要 NOVA 的样子就加 `--skin nova` | 不用 |
| 线条一直在动、贴着真实物体的整页 | 这份文档：网页版一个 js 文件 + 眼镜端一个 Kotlin 文件 | 要 |

前一条是电脑画好位图发过去，动得越多发得越慢；这一条只发数据，画在眼镜上。

## 对你的 agent 说这一句就行

> 照 docs/SKIN.md，给 NOVA 加一个跑步页：主信息是配速，左上大数字；主图形是贴着地面的光带；右边用进度弧显示这趟跑了几成。先写网页版，用 `tools/nova_shot.py sheet` 出一张联系表自己检查，给我看过再移植到眼镜端，用 `compare` 对到一致。

## 从大脑发一页

```json
{"hud": {"skin": "nova", "page": "nav", "data": {"turn": "left", "dist": 280, "road": "梧桐路"}}}
```

- **更新**：同一页只发变了的字段，`{"hud": {"data": {"dist": 275}}}`。数字会用 0.7 秒滑过去；时间点、序号这类（`cur`、`snap`、`lock`、`shot`、`found`、`swap`、`beat`）直接跳。某个字段发 `null` = 回默认值。
- **换页**：发新的 `page`，`data` 从头来。旧页自己收走，骨架线飞到新页的位置上。
- **清屏**：`{"hud": {"page": null}}` 收掉这一页，或 `{"hud": null}` 全清。没有开着的页时，露出普通文字界面。
- `data` 里写的第几秒都从这一页打开那一刻算起。每页有哪些字段，看 `hud_mirror/static/skins/nova/pages/` 里那一页的 `data`，眼镜端字段同名。
- 主信息别太长，超了会压到别的字：菜谱 `todo` 5 个字、识物 `name` 3 个字、导航 `road` 6 个字、译文 `zh` 10 个字以内。
- 图形贴在哪（锅沿、路口、食材的位置）全靠 `data` 里的坐标。仓库里没有实时识别和跟踪，也还没有哪个功能会自动推这六页：`demo_nova.py` 是手动推的例子，要常驻就在大脑里接上你自己的数据。
- 手机只转发，不解析 `data`；眼镜断线重连后手机会把整份重发。

能直接跑的例子：`python3 hud_mirror/server.py` 起镜像页，再跑 `python3 hud_mirror/demo_nova.py`。加 `--phone` 就推到真眼镜。

## 1. 写一页（网页版，先在这里调好）

新建 `hud_mirror/static/skins/nova/pages/7_run.js`，再把文件名加进 `skins/nova.js` 的 `PAGES` 和 `skins/nova/index.html` 的 script 列表：

```js
NOVA.page('run', {
  title: '跑步', dur: 8, seed: [240, 120],                       // seed：进场的亮点在哪，最好落在真实物体上
  data: { pace: 5.3, done: 0.4, vp: [240, 120] },                // 字段和默认值；真机上由大脑发来
  demo: (t) => ({ done: 0.4 + t * 0.002 }),                      // 只给预览用的假数据，真机不走这里
  bones: () => [[[240, 290], [240, 130]], NOVA.arcPts(150, 190, 312, 75, 103)],   // 换页时飞来飞去的几根骨架线
  draw(k, t, d) {                                                // 每帧从黑屏重画；t = 打开后几秒
    const g = k.ground(d.vp[0], d.vp[1], 180); k.ribbon(g, () => 0, 55, 1.05, 6, t, k.at(.4, 1));          // 贴地光带
    k.text(d.pace.toFixed(1), 16, 54, 76, { f: 'light', p: k.at(.6, .7, 'lin') }); k.text('分钟/公里', 18, 104, 22, { p: k.at(1, .5, 'lin'), a: NOVA.A.hi });
    k.arc(150, 190, 312, 103, 75, NOVA.A.low, 1.2, k.at(.8, .8)); k.arc(150, 190, 312, 103, 103 - 28 * d.done, 1, 2.2, k.at(1, .8));
  },
});
```

`k.at(第几秒, 用几秒, 曲线)` 返回 0～1 的进度，所有零件都吃这个进度；退场会自动倒着收，不用另写。

## 2. 看效果

```bash
python3 hud_mirror/server.py                          # 然后打开 http://127.0.0.1:8799/skins/nova/index.html
python3 tools/nova_shot.py sheet run -o out/run.jpg   # 不开浏览器：一页 12 帧的联系表，agent 用它自查
```

预览页按数字键换页，空格重播，S 开关辉光。

## 3. 搬到眼镜端

眼镜端在 `glass-app/app/src/main/java/dev/agentglasses/nova/`。零件库 `Kit.kt` 和 `kit.js` 同名同参数同常数，所以基本是逐行翻译。新建 `RunPage.kt`：

```kotlin
package dev.agentglasses.nova

class RunPage : NovaPage("run", 240f, 120f) {            // 页名、亮点位置
    private val pace = num("pace", 5.3f)                 // 字段：键、默认值；num 会自动滑动
    private val done = num("done", .4f)
    private val vp = vec("vp", 240f, 120f)
    private val mid = Curve { 0f }                       // 要传进零件的函数、拼字，都写成成员，不在 draw 里新建
    private val paceText = IntText { "${it / 10}.${it % 10}" }

    override fun bones(b: Bones) { b.line(240f, 290f, 240f, 130f); b.line().arc(150f, 190f, 312f, 75f, 103f) }

    override fun draw(k: Kit, t: Float) {
        k.ribbon(k.ground(vp.v[0], vp.v[1], 180f), mid, 55f, 1.05f, 6f, t, k.at(.4f, 1f))
        k.text(paceText.of(rnd(pace.v * 10)), 16f, 54f, 76f, f = Font.LIGHT, p = k.at(.6f, .7f, Ease.LIN)); k.text("分钟/公里", 18f, 104f, 22f, a = A.HI, p = k.at(1f, .5f, Ease.LIN))
        k.arc(150f, 190f, 312f, 103f, 75f, A.LOW, 1.2f, k.at(.8f, .8f)); k.arc(150f, 190f, 312f, 103f, 103 - 28 * done.v, 1f, 2.2f, k.at(1f, .8f))
    }
}
```

然后在 `Nova.kt` 的 `PAGES` 里加一行 `"run" to { RunPage() },`。不用动 `MainActivity.kt` 和协议。

| 网页版 | 眼镜端 |
|---|---|
| `data: { a: 1, b: '字', c: [1, 2], d: ['甲'] }` | `num("a", 1f)`、`str("b", "字")`、`vec("c", 1f, 2f)`、`strs("d", "甲")`，用的时候取 `.v` |
| `jump: ['snap']`（不滑动的数字） | `time("snap", 1.5f)` |
| `[[x0, y0], [x1, y1]]` | `k.pts(x0, y0, x1, y1)`，更多点接 `.add(x, y)` |
| `N.arcPts(…)`、`bez(…)` | `k.pts().arc(…)`、`k.pts().bez(…)` |
| `k.path(点, (u) => 亮度, 粗, p)` | `k.fade(点, 粗, p) { u, _ -> 亮度 }` |
| `k.ticks(…, (度, i) => [亮度, 长, 粗])` | `k.ticks(…) { 度, i, _ -> k.tick(亮度, 长, 粗) }` |
| `` `${数} 公里` `` | 成员 `IntText { "$it 公里" }`，画的时候 `.of(rnd(数))` |

规矩：`draw` 里不新建对象（数组、字符串、捕获变量的 lambda），单测 `NovaTest` 会量每帧分配了多少字节，超了就红；`k.pts()` 全页共用一份，上一份画完才能再要。页面代码抛异常时这一页会被收掉，不会把 App 带崩，原因看 `adb logcat -s nova`。

## 4. 对到一致，再上镜

```bash
python3 tools/nova_shot.py compare run --at 2,5 -o out/compare.jpg   # 左网页版、右安卓版、最右差异
(cd glass-app && ./gradlew testDebugUnitTest)                        # 状态机、每帧分配、六页出图
```

安卓版的图是 Robolectric 用真的 Skia 在电脑上画的，不要眼镜也不要模拟器；第一次跑要下载约 200 MB 的安卓框架。之后按 [AGENTS.md](../AGENTS.md) 第 1 步先编 `glass-app` 再编 `phone-app`，装上去。

**真眼镜上还没测过**：帧率、耗电、绿光下的观感都没有实测数字。上镜先跑 `demo_nova.py --phone`。

## 零件（`k.` 开头，两边同名）

| 要什么 | 写法 |
|---|---|
| 一行字，逐字从细缝里张开 | `text(字, x, y中线, 字号, 对齐、亮度、字体、字距、进度)` |
| 滚动数字 | `roll(数, 位数, x, y, 字号, 字体、进度)` |
| 同心表盘 | `dial(cx, cy, 半径, t, 进度、几圈)` |
| 斜着的椭圆（锅沿、盘子） | `tilt(x, y, 斜几度) { 里面照常画 }` |
| 圆弧、刻度圈、压扁贴地的圈 | `arc(cx, cy, r, 起度, 止度, 亮度, 粗, p)`；`ticks(cx, cy, r, 长, 起, 止, 步, …)` |
| 空间里转的圆环 | `ring3(cx, cy, r, 倾, 偏, 滚, 亮度, 粗, p)` |
| 锁定真实物体 | `focus(x, y, w, h, at(.5, .5, 冲过头再回弹))` |
| 标注线 | `callout(物体x, y, 文字x, y, 托线长, p)`，字写在托线上方 |
| 贴着地面的光带 | `ground(灭点x, y, 落差)`，再 `ribbon(地面, 中线函数, 半宽, 近, 远, 流动, p)` |
| 贴着台面的格子和字 | `plane(左上 右上 右下 左下)`，再 `planeText(平面, 字, u, v, 字高)` |
| 波形、频谱柱 | `wave(x, y, 宽, 高, …)`；`bars(数组, x0, y0, x1, y1, 远高, 近高, …)` |
| 线框小模型 | `lathe(侧影, cx, cy, 宽, 高, 转角, 俯角, p)`；`wire(折线组, …)` |
| 快门、亮点、冲击环 | `iris`、`spark`、`burst` |
| 任意折线 | `path(点, 亮度, 粗, p)` |

角度 0 在正上方，顺时针。全部绘图指令列在 `Pen.kt`，一共十来条：线、折线、弧、圆点、矩形、字、裁剪、矩阵。没有滤镜、阴影、渐变，换别的眼镜只要重写 `CanvasPen.kt`。

## 样子的规矩

1. 一页一个主图形、一个主信息。主信息字号 ≥ 42、亮度 1、用细体；次要信息 18～30，最小不低于 13。
2. 图形要贴着真实的东西：路面、锅沿、桌面、说话的人。位置写进 `data`，不要写死在画法里。
3. 线细而准：常规 1，强调 1.6，最粗 3。不用实心大块，箭头和按钮都镂空，填底亮度 ≤ 0.15。
4. 亮度只用六档（`A.MAX` 到 `A.HAIR`），装饰不超过 0.34，只有主信息用 1。中间留给现实。
5. 画面上每个数都要有含义、能对上（时速 18 公里，距离就每秒少 5 米）。没有含义的装饰数字一律不放。
6. 进场从一个亮点展开，退场收回一个亮点；1.5 秒内要能读到主信息。

## 字体

在 `hud_mirror/static/skins/nova/fonts/`，网页和眼镜端共用这一份，都是 SIL OFL，可商用、可随仓库分发，授权书在同一个目录。数字和英文是 Jura；中文是 NovaCJK，由思源黑体裁字、改字重得来，按 OFL 改了名，含 GB2312 六千多字，生僻字落回系统字体。
