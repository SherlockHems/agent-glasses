这里放内置 HUD 的外挂皮肤（JS 画布模块），一个文件一个皮肤，镜像页打开时自动加载：

```js
// hud_mirror/static/skins/neon.js
HUD.registerSkin('neon', {
  draw(ctx, now, hud) {          // ctx：480×380 画布，黑底已铺好；hud.s = {roll, legacy, hud}
    const v = HUD.view(hud.s);   // 整理好的跟读滚动提词
    ctx.fillStyle = '#0f0';
    ctx.fillText(hud.s.hud.mode || '', 20, 30);
  },
});
```

写完跑 `node hud_mirror/check.js`：每套皮肤画一遍，报错就退出 1。

大脑推 `{"hud": {"skin": "neon"}}`，或网址带 `?skin=neon` 就用它。皮肤可以自己带动画：默认 10 帧/秒重画。
眼镜端的 HUD 是 Kotlin 画的，不跑 JS：要上真机，把画法移植进 `glass-app/.../HudView.kt`，并在 `proto/Hud.kt` 里登记皮肤名；
在那之前眼镜收到不认识的名字按 plain 画。只想让自定义页面换外壳，用 `pages/skins/*.py`，不用动眼镜端。
