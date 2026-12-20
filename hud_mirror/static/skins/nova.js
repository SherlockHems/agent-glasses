/* NOVA 皮肤接进镜像页：零件、页面、字体都在 nova/ 里，这里只管加载和转发。画法和加一页的写法见 docs/SKIN.md。
 * 大脑发 {"hud": {"skin": "nova", "page": "nav", "data": {…}}} 就显示；眼镜端收到同一条消息画同一个样子。 */
(function () {
  'use strict';
  const DIR = '/skins/nova/', PAGES = ['1_boot', '2_recipe', '3_nav', '4_caption', '5_lyrics', '6_snap'];   // 加一页就在这里加一个文件名
  const JS = ['kit.js', 'nova.js', ...PAGES.map((p) => 'pages/' + p + '.js')];
  if (typeof document === 'undefined') { globalThis.window = globalThis; for (const f of JS) require('./nova/' + f); }   // hud_mirror/check.js 在 node 里跑
  else {
    for (const f of JS) { const s = document.createElement('script'); s.src = DIR + f; s.async = false; document.head.appendChild(s); }
    for (const [name, file] of [['NovaNum', 'Jura-Medium.ttf'], ['NovaNumLight', 'Jura-Light.ttf'], ['NovaCJK', 'NovaCJK-Regular.otf'], ['NovaCJKLight', 'NovaCJK-Light.otf'], ['NovaCJKMid', 'NovaCJK-Medium.otf']]) {
      const f = new FontFace(name, 'url(' + DIR + 'fonts/' + file + ')'); document.fonts.add(f); f.load();
    }
  }
  const P = HUD.Hud.prototype, skin0 = P.skin, plain = P.renderPlain;
  const of = (h) => h.nova || (h.nova = globalThis.NOVA && NOVA.Hud ? new NOVA.Hud() : null);
  /** 状态变了才喂给引擎：不是 nova 皮肤 = 没有页，正开着的那页自己收走。 */
  const feed = (h, now) => { const n = of(h); if (!n || h.novaSaw === h.s.hud) return n; h.novaSaw = h.s.hud; const s = h.s.hud || {}; n.apply({ state: { hud: s.skin === 'nova' ? s : {} } }, now); return n; };
  // 换成别的皮肤时，先让 nova 把退场走完（1 秒）再交出去，和眼镜端一样
  P.skin = function () { const n = this.nova; if (n && (n.cur || n.prev)) return 'nova'; return skin0.call(this); };
  HUD.registerSkin('nova', {
    gap: 33,                                  // 镜像页每 33 ms 看一次，写 40 会变成隔一次才画
    draw(ctx, now, h) {
      const n = feed(h, now), on = !!n && (n.step(now), !!(n.cur || n.prev));
      if (ctx.canvas && ctx.canvas.style) ctx.canvas.style.webkitFontSmoothing = on ? 'antialiased' : '';   // macOS 默认会把字加粗约 15%，镜片上没有这一层
      if (on) n.render(ctx, now); else plain.call(h, ctx, now);                                             // 没有开着的页：露出普通文字
    },
  });
})();
