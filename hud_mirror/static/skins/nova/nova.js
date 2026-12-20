/* NOVA 皮肤 · 引擎：页面登记、数据补间、页面切换时的几何重组。
 * 接法和 hud_mirror/hud.js 一样：const h = new NOVA.Hud(); h.apply(ev, now); h.step(now) && h.render(ctx, now);
 * ev.state.hud = { skin:'nova', page:'nav', data:{…} }，data 是合并好的整份数据。now 用毫秒。眼镜端 Nova.kt 是同一套规则，改一边要改另一边。 */
(function (G) {
  'use strict';
  const N = G.NOVA, { W, H, Kit, ease, inv, clamp, lerp, resample, arcPts } = N;
  const PAGES = {}, EXIT = 1.0, BONES = 14, PTS = 18;
  /** 登记一页：{ title, dur, data:默认数据, jump:[不滑动的数字字段，比如时间点], seed:[x,y] 进场的亮点在哪, demo(t)=>演示数据, bones(d)=>折线组, draw(k, t, d) } */
  N.page = (name, def) => { PAGES[name] = Object.assign({ name, dur: 10, seed: [240, 190], data: {}, jump: [], bones: () => [] }, def); };
  N.pages = PAGES; N.EXIT = EXIT;

  // ---------- 几何重组 ----------
  const SEED = ([x, y]) => { const o = []; for (let i = 0; i < BONES; i++) o.push(arcPts(x, y, 1.5, i * 360 / BONES, (i + .6) * 360 / BONES, 4)); return o; };   // 一个亮点
  const norm = (b) => { const o = []; for (let i = 0; i < BONES; i++) o.push(resample(b[i % b.length], PTS)); return o; };
  /** 上一页的骨架线一根根飞到下一页的位置上。u 0–1。 */
  function morph(k, A, B, u) {
    if (u <= 0 || u >= 1) return; A = norm(A); B = norm(B);
    for (let i = 0; i < BONES; i++) {
      const p = ease.io(inv(u, i / BONES * .28, .72 + i / BONES * .28)), a = Math.pow(Math.sin(Math.PI * clamp(u * 1.02)), .7) * .62, tw = Math.sin(Math.PI * p) * .5 * (i % 2 ? 1 : -1), c = Math.cos(tw), s = Math.sin(tw);
      k.path(A[i].map((q, j) => { const x = lerp(q[0], B[i][j][0], p) - 240, y = lerp(q[1], B[i][j][1], p) - 190; return [240 + x * c - y * s, 190 + x * s + y * c]; }), a, 1.3);
    }
  }

  class Hud {
    constructor(o) { this.settle = !!(o && o.settle); this.k = new Kit(); this.cur = null; this.prev = null; this.boxes = []; this.dirty = true; this.demo = !!(o && o.demo); }
    apply(ev, now) {
      const h = ev && ev.state && ev.state.hud; if (!h || !PAGES[h.page]) { if (this.cur) { this.prev = Object.assign(this.cur, { off: now }); this.cur = null; } return; }
      if (!this.cur || this.cur.name !== h.page) { if (this.cur) this.prev = Object.assign(this.cur, { off: now }); const swap = !!this.prev && now - this.prev.off < EXIT * 1000; this.cur = { name: h.page, solo: !swap, t0: now - (this.settle ? 4000 : 0) + (swap ? 350 : 0), tw: {}, raw: {} }; }
      const c = this.cur, D = h.data || {}, J = PAGES[c.name].jump; for (const key of Object.keys(c.raw)) if (D[key] == null) { delete c.raw[key]; delete c.tw[key]; }   // 没了的字段回默认值
      for (const [key, v] of Object.entries(D)) { if (v == null) continue; if (typeof v === 'number' && typeof c.raw[key] === 'number' && v !== c.raw[key] && !J.includes(key)) c.tw[key] = { from: this._num(c, key, now), at: now }; c.raw[key] = v; }
      this.dirty = true;
    }
    _num(c, key, now) { const w = c.tw[key], v = c.raw[key]; return w ? lerp(w.from, v, ease.out(inv(now, w.at, w.at + 700))) : v; }
    _data(c, now) { const p = PAGES[c.name], d = Object.assign({}, p.data); if (this.demo && p.demo) Object.assign(d, p.demo((now - c.t0) / 1000)); for (const key of Object.keys(c.raw)) d[key] = typeof c.raw[key] === 'number' ? this._num(c, key, now) : c.raw[key]; return d; }
    step(now) { if (this.prev && now - this.prev.off >= EXIT * 1000) { this.prev = null; this.dirty = true; } return !!(this.cur || this.prev) || this.dirty; }
    frameGap() { return 40; }
    render(ctx, now) {
      const k = this.k; ctx.fillStyle = '#000'; ctx.fillRect(0, 0, W, H); this.dirty = false;
      if (this.prev) { const u = (now - this.prev.off) / 1000; if (u >= EXIT) this.prev = null; else { const d = this._data(this.prev, now); k.begin(ctx, (now - this.prev.t0) / 1000, u / EXIT); PAGES[this.prev.name].draw(k, k.t, d); k.begin(ctx, 0, 0); const P = PAGES[this.prev.name], x = u / EXIT; if (this.cur) morph(k, P.bones(d), PAGES[this.cur.name].bones(this._data(this.cur, now)), x);
        else { morph(k, P.bones(d), SEED(P.seed), clamp(x / .88)); const e = inv(x, .58, 1); if (e > 0 && e < 1) k.dot(...P.seed, 3.4 * Math.sin(Math.PI * Math.pow(e, .6)), 1); } } }   // 没有下一页：收回成一个亮点
      if (this.cur) { const t = (now - this.cur.t0) / 1000; if (t >= 0) { const P = PAGES[this.cur.name], d = this._data(this.cur, now); k.begin(ctx, t, 0); P.draw(k, t, d);
        if (this.cur.solo && t < .95) { k.spark(...P.seed, inv(t, 0, .85)); if (!P.ownIntro) morph(k, SEED(P.seed), P.bones(d), inv(t, .16, .95)); } } }   // 从黑屏进来：一个亮点展开
    }
  }

  /** 定点取一帧（导出用）：第 t 秒长什么样，永远一样。一页 = 一个亮点 → 骨架从亮点散开 → 内容 → 收回成一个亮点。 */
  function frame(ctx, name, t, o = {}) {
    const p = PAGES[name], D = o.dur || p.dur, k = frame.k || (frame.k = new Kit()), d = Object.assign({}, p.data, p.demo ? p.demo(t) : {}, o.data);
    if (!o.keep) { ctx.fillStyle = '#000'; ctx.fillRect(0, 0, W, H); }
    k.wt = o.wt || .74; k.begin(ctx, t, o.hold ? 0 : inv(t, D - EXIT, D - .04)); p.draw(k, t, d); let ops = k.ops;
    const sd = SEED(p.seed); if (!o.hold) { k.spark(...p.seed, inv(t, 0, .85)); if (!p.ownIntro) morph(k, sd, p.bones(d), inv(t, .16, .95)); morph(k, p.bones(d), sd, inv(t, D - EXIT, D - .12)); const e = inv(t, D - .42, D); if (e > 0 && e < 1) k.dot(...p.seed, 3.4 * Math.sin(Math.PI * Math.pow(e, .6)), 1); } return ops + k.ops;
  }
  /** 连播：几页首尾相接，中间是几何重组。list = [[页名, 秒数]…] */
  function reel(ctx, list, t) {
    ctx.fillStyle = '#000'; ctx.fillRect(0, 0, W, H); let s = 0; const k = reel.k || (reel.k = new Kit()); k.wt = .74;
    const dat = (p, u) => Object.assign({}, p.data, p.demo ? p.demo(u) : {});
    list.forEach(([n, dur], i) => { const p = PAGES[n], u = t - s; if (u >= 0 && u < dur + EXIT * .6) { const last = i === list.length - 1, off = last ? dur - EXIT : dur - .4; k.begin(ctx, u, inv(u, off, off + EXIT)); p.draw(k, u, dat(p, u)); const nx = list[i + 1]; if (u > off) { k.begin(ctx, 0, 0); morph(k, p.bones(dat(p, u)), nx ? PAGES[nx[0]].bones(dat(PAGES[nx[0]], 0)) : SEED(p.seed), inv(u, off, off + EXIT)); } if (!i) { k.spark(...p.seed, inv(u, 0, .85)); if (!p.ownIntro) morph(k, SEED(p.seed), p.bones(dat(p, u)), inv(u, .16, .95)); } } s += dur; });
  }
  Object.assign(N, { Hud, frame, reel, morph });
})(typeof window !== 'undefined' ? window : globalThis);
