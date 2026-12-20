/* NOVA 皮肤 · 画图零件库（480×380，黑 = 透明，单绿，靠亮度分层）
 * 只用：直线 / 折线 / 圆弧 / 填充多边形 / 文字 / 矩形裁剪。没有滤镜、阴影、渐变，安卓 Canvas 逐条能照抄。
 * 角度约定：0° = 正上方，顺时针为正（仪表习惯）。亮度 a：0–1，直接等于绿色通道的亮度。
 * 进度 p：0–1，每个零件都能「画到一半」，开机、进场、退场全靠它。 */
(function (G) {
  'use strict';
  const W = 480, H = 380, TAU = Math.PI * 2, RAD = Math.PI / 180;
  const clamp = (v, a = 0, b = 1) => Math.max(a, Math.min(b, v));
  const lerp = (a, b, p) => a + (b - a) * p;
  const inv = (v, a, b) => clamp((v - a) / ((b - a) || 1e-9));
  const ease = {
    lin: (x) => x, out: (x) => 1 - Math.pow(1 - x, 3), in: (x) => x * x * x,
    io: (x) => (x < .5 ? 4 * x * x * x : 1 - Math.pow(-2 * x + 2, 3) / 2),
    expo: (x) => (x >= 1 ? 1 : 1 - Math.pow(2, -10 * x)),
    back: (x) => 1 + 2.4 * Math.pow(x - 1, 3) + 1.4 * Math.pow(x - 1, 2),   // 冲过头再回来：锁定、卡位用
  };
  // 可重复的伪随机与平滑噪声：同一秒永远画出同一帧，导出和真机一致
  const hash = (i, s = 0) => { const x = Math.sin(i * 127.1 + s * 311.7) * 43758.5453; return x - Math.floor(x); };
  const noise = (x, s = 0) => { const i = Math.floor(x), f = x - i, u = f * f * (3 - 2 * f); return lerp(hash(i, s), hash(i + 1, s), u); };
  const polar = (cx, cy, r, deg) => [cx + r * Math.sin(deg * RAD), cy - r * Math.cos(deg * RAD)];
  const arcPts = (cx, cy, r, a0, a1, n = 28, ry = r) => { const o = []; for (let i = 0; i <= n; i++) { const d = lerp(a0, a1, i / n) * RAD; o.push([cx + r * Math.sin(d), cy - ry * Math.cos(d)]); } return o; };
  const bez = (a, b, c, d, n = 20) => { const o = []; for (let i = 0; i <= n; i++) { const t = i / n, u = 1 - t; o.push([0, 1].map((k) => u * u * u * a[k] + 3 * u * u * t * b[k] + 3 * u * t * t * c[k] + t * t * t * d[k])); } return o; };
  function cut(pts, p) {                       // 折线按长度截到 p
    if (p >= 1) return pts; if (p <= 0) return [];
    let L = 0; const s = [0]; for (let i = 1; i < pts.length; i++) s.push(L += Math.hypot(pts[i][0] - pts[i - 1][0], pts[i][1] - pts[i - 1][1]));
    const T = L * p, o = [pts[0]];
    for (let i = 1; i < pts.length; i++) { if (s[i] <= T) o.push(pts[i]); else { const f = (T - s[i - 1]) / (s[i] - s[i - 1]); o.push([lerp(pts[i - 1][0], pts[i][0], f), lerp(pts[i - 1][1], pts[i][1], f)]); break; } }
    return o;
  }
  function resample(pts, n) {                  // 折线等距重采样成 n 个点（几何重组要两边点数一样）
    let L = 0; const s = [0]; for (let i = 1; i < pts.length; i++) s.push(L += Math.hypot(pts[i][0] - pts[i - 1][0], pts[i][1] - pts[i - 1][1]));
    const o = []; let j = 1;
    for (let i = 0; i < n; i++) { const T = L * i / (n - 1); while (j < pts.length - 1 && s[j] < T) j++; const f = inv(T, s[j - 1], s[j]); o.push([lerp(pts[j - 1][0], pts[j][0], f), lerp(pts[j - 1][1], pts[j][1], f)]); }
    return o;
  }
  const INK = []; for (let i = 0; i <= 64; i++) INK.push('rgba(0,255,0,' + (i / 64).toFixed(4) + ')');
  const A = { max: 1, hi: .78, mid: .54, low: .34, dim: .2, hair: .11 };   // 六档亮度，主信息只用 max

  const FONT = { num: 'NovaNum, NovaCJK, "Source Han Sans SC", "Noto Sans CJK SC", sans-serif', light: 'NovaNumLight, NovaCJKLight, "Source Han Sans SC", "Noto Sans CJK SC", sans-serif',
    mid: 'NovaNum, NovaCJKMid, "Source Han Sans SC", "Noto Sans CJK SC", sans-serif' };

  class Kit {
    constructor() { this.c = null; this.t = 0; this.out = 0; this.b = new Map(); this.ops = 0; this.mc = new Map(); this.wt = 1; }   // wt = 全局线宽倍率：真机 480×380 用 1，三倍导出用 .74（更细更准），缩得很小的封面用 1.3
    begin(ctx, t, out) { this.c = ctx; this.t = t; this.out = out; this.ops = 0; this.b.clear(); ctx.lineCap = 'butt'; ctx.lineJoin = 'miter'; ctx.miterLimit = 3; ctx.textBaseline = 'middle'; ctx.textAlign = 'left'; }

    // ---------- 时间 ----------
    /** 第 d 秒开始、用 dur 秒进场的进度；退场时自动倒着收，晚进的先走。 */
    at(d, dur = .5, e = 'out') {
      const p = ease[e](inv(this.t, d, d + dur)); if (!this.out) return p;
      const s = (1 - clamp(d / 2.4)) * .45; return p * (1 - ease.io(inv(this.out, s, s + .55)));
    }
    /** 只在 [a,b] 秒之间存在的东西：淡入淡出各 f 秒。 */
    span(a, b, f = .35) { return Math.min(ease.out(inv(this.t, a, a + f)), 1 - ease.io(inv(this.t, b - f, b))) * (1 - ease.io(inv(this.out, 0, .6))); }

    // ---------- 线（按粗细 + 亮度攒成一批，一次画完；安卓对应 drawLines） ----------
    seg(x1, y1, x2, y2, a, w = 1) { const q = Math.round(clamp(a) * 64); if (!q) return; const k = Math.round(w * this.wt * 100) * 100 + q; let l = this.b.get(k); if (!l) this.b.set(k, l = []); l.push(x1, y1, x2, y2); }
    flush() {
      const c = this.c;
      for (const [k, l] of this.b) { c.strokeStyle = INK[k % 100]; c.lineWidth = Math.floor(k / 100) / 100; c.beginPath(); for (let i = 0; i < l.length; i += 4) { c.moveTo(l[i], l[i + 1]); c.lineTo(l[i + 2], l[i + 3]); } c.stroke(); this.ops++; }
      this.b.clear();
    }
    /** 折线。p = 画到几成；a 可以是函数（沿线 0–1 → 亮度），用来做淡出。 */
    path(pts, a = A.mid, w = 1, p = 1, close = false) {
      if (p <= 0 || pts.length < 2) return; pts = cut(close ? pts.concat([pts[0]]) : pts, p);
      if (typeof a === 'function') { const n = pts.length - 1; for (let i = 0; i < n; i++) this.seg(pts[i][0], pts[i][1], pts[i + 1][0], pts[i + 1][1], a((i + .5) / n, i), w); return this.flush(); }
      const q = Math.round(clamp(a) * 64); if (!q) return;
      const c = this.c; c.strokeStyle = INK[q]; c.lineWidth = w * this.wt; c.beginPath(); pts.forEach((v, i) => (i ? c.lineTo(v[0], v[1]) : c.moveTo(v[0], v[1]))); if (close && p >= 1) c.closePath(); c.stroke(); this.ops++;
    }
    fill(pts, a) { const q = Math.round(clamp(a) * 64); if (!q) return; const c = this.c; c.fillStyle = INK[q]; c.beginPath(); pts.forEach((v, i) => (i ? c.lineTo(v[0], v[1]) : c.moveTo(v[0], v[1]))); c.closePath(); c.fill(); this.ops++; }
    rect(x, y, w, h, a) { this.fill([[x, y], [x + w, y], [x + w, y + h], [x, y + h]], a); }
    dot(x, y, r, a) { const q = Math.round(clamp(a) * 64); if (!q) return; const c = this.c; c.fillStyle = INK[q]; c.beginPath(); c.arc(x, y, r, 0, TAU); c.fill(); this.ops++; }
    /** 挖空：画黑 = 这一块变透明。主文字底下先挖一下，装饰线就不会穿字。 */
    knock(x, y, w, h) { this.c.fillStyle = '#000'; this.c.fillRect(x, y, w, h); this.ops++; }

    /** 把一段画法绕 (x,y) 转 deg°：锅沿、盘子这类斜着的椭圆用。 */
    tilt(x, y, deg, fn) { const c = Math.cos(deg * RAD), s = Math.sin(deg * RAD); this.c.save(); this.c.transform(c, s, -s, c, x - x * c + y * s, y - x * s - y * c); fn(); this.c.restore(); }

    // ---------- 圆弧与刻度 ----------
    arc(cx, cy, r, a0, a1, a = A.mid, w = 1, p = 1) { const q = Math.round(clamp(a) * 64); if (!q || p <= 0 || r <= 0) return; const c = this.c; c.strokeStyle = INK[q]; c.lineWidth = w * this.wt; c.beginPath(); c.arc(cx, cy, r, (a0 - 90) * RAD, (lerp(a0, a1, p) - 90) * RAD, a1 < a0); c.stroke(); this.ops++; }
    /** 刻度圈。f(度, 序号, 0–1) → 亮度，或 [亮度, 长度, 粗细]。ry 给了就是压扁的圈（躺在地上 / 台面上）。 */
    ticks(cx, cy, r, len, a0, a1, step, f, w = 1, ry = r) {
      const n = Math.round((a1 - a0) / step), e = ry / r, le = e === 1 ? 1 : Math.max(e, .55);
      for (let i = 0; i <= n; i++) { if (i === n && Math.abs(a1 - a0) === 360) break; const d = a0 + i * step; let v = f(d, i, i / n), l = len, lw = w; if (Array.isArray(v)) { l = v[1]; lw = v[2] || w; v = v[0]; } if (!(v > 0)) continue;
        const s = Math.sin(d * RAD), k = -Math.cos(d * RAD); this.seg(cx + r * s, cy + r * e * k, cx + (r + l) * s, cy + (r * e + l * le) * k, v, lw); }
      this.flush();
    }
    /** 精密表盘：一圈主刻度 + 向外一层层的同心弧，p 从里往外点亮；最外几圈故意大过镜片，会被镜框切掉。全套界面的「仪器感」都从它来。 */
    dial(cx, cy, R, t, { a = 1, p = 1, n = 6, sweep = t * 46 } = {}) {
      const g = (i) => a * ease.out(inv(p * (n + 2), i, i + 2)), near = (d, s, w) => Math.exp(-(((s - d) % 360 + 360) % 360) / w);
      let q = g(0); if (q > 0) { this.ticks(cx, cy, R, 6, 0, 360, 3, (d, i) => { const M = i % 10 === 0; return [q * (M ? .85 : .3 + .6 * near(d, sweep, 46)), M ? 11 : 6, M ? 2 : 1.1]; }); this.arc(cx, cy, R - 7, sweep - 72, sweep, q, 2.8); this.arc(cx, cy, R - 7, sweep + 96, sweep + 250, q * A.low, 1); }
      if (n > 1 && (q = g(1)) > 0) for (const s of [0, 180]) this.arc(cx, cy, R + 18, s - sweep * .6, s + 52 - sweep * .6, q * A.hi, 1.8);
      if (n > 2 && (q = g(2)) > 0) this.ticks(cx, cy, R + 27, 5, 0, 360, 2, (d) => q * (.16 + .6 * near(d, -sweep * .8, 60)), 1);
      if (n > 3 && (q = g(3)) > 0) { this.arc(cx, cy, R + 42, 0, 360, q * .22, 1); for (const s of [20, 140, 260]) this.arc(cx, cy, R + 42, s + sweep * .4, s + 34 + sweep * .4, q * .8, 3); }
      if (n > 4 && (q = g(4)) > 0) this.ticks(cx, cy, R + 56, 9, 0, 360, 5, (d, i) => [q * (i % 6 ? .26 : .7), i % 6 ? 6 : 12, i % 6 ? 1.1 : 2]);
      if (n > 5 && (q = g(5)) > 0) { this.arc(cx, cy, R + 78, -sweep * .3, 120 - sweep * .3, q * .6, 1.6); this.arc(cx, cy, R + 78, 180 - sweep * .3, 262 - sweep * .3, q * .4, 1.2); this.arc(cx, cy, R + 96, 0, 360, q * .16, 1); }
    }
    /** 空间里的圆环：先立着，绕 X 轴倾 tilt°，再绕 Y 轴转 yaw°，最后在屏幕里转 roll°。近的亮，远的暗。f 可再乘一层亮度。 */
    ring3(cx, cy, r, tilt, yaw, roll, a = A.mid, w = 1, p = 1, f = null, n = 72) {
      const ct = Math.cos(tilt * RAD), st = Math.sin(tilt * RAD), cy_ = Math.cos(yaw * RAD), sy = Math.sin(yaw * RAD), cr = Math.cos(roll * RAD), sr = Math.sin(roll * RAD);
      let q = null; const m = Math.round(n * p);
      for (let i = 0; i <= m; i++) { const d = i / n * TAU; let x = Math.cos(d) * r, y = Math.sin(d) * r * ct, z = Math.sin(d) * r * st; const x1 = x * cy_ + z * sy; z = -x * sy + z * cy_; const k = 620 / (620 + z), X = (x1 * cr - y * sr) * k + cx, Y = (x1 * sr + y * cr) * k + cy;
        if (q) { const near = .5 - .5 * z / r; this.seg(q[0], q[1], X, Y, a * (.22 + .78 * near * near) * (f ? f(i / n, X, Y) : 1), w); } q = [X, Y]; }
      this.flush();
    }

    // ---------- 锁定真实物体 ----------
    /** 对焦框：四个切角。p 从 0 到 1 时由外向内收紧（会冲过头再回弹，用 at(.., 'back') 喂）。 */
    focus(x, y, w, h, p = 1, a = A.hi, lw = 1.6, len = .26) {
      if (p <= 0) return; const g = (1 - p) * 46, L = Math.min(w, h) * len + 4, c = L * .36; x -= g; y -= g; w += g * 2; h += g * 2; a *= clamp(p * 1.6);
      for (const [cx, cy, sx, sy] of [[x, y, 1, 1], [x + w, y, -1, 1], [x + w, y + h, -1, -1], [x, y + h, 1, -1]]) this.path([[cx + sx * L, cy], [cx + sx * c, cy], [cx, cy + sy * c], [cx, cy + sy * L]], a, lw);
      for (const [cx, cy, dx, dy] of [[x + w / 2, y, 0, 1], [x + w / 2, y + h, 0, -1], [x, y + h / 2, 1, 0], [x + w, y + h / 2, -1, 0]]) this.seg(cx, cy, cx + dx * 5, cy + dy * 5, a * .6, 1);
      this.flush();
    }
    /** 标注线：从物体上的点 → 折一下 → 水平托线。返回托线左端，文字就写在它上面。 */
    callout(x0, y0, x1, y1, len, p = 1, a = A.hi) {
      if (p <= 0) return; const k = Math.abs(y1 - y0), dx = x1 - x0, kx = x0 + Math.sign(dx) * Math.max(0, Math.abs(dx) - k * .7);
      this.dot(x0, y0, 2.4, a * clamp(p * 4)); this.arc(x0, y0, 6, 0, 360, a * .55, 1, clamp(p * 3));
      const e = Math.hypot(x0 - kx, 0) + Math.hypot(x1 - kx, y1 - y0); const t = e / (e + Math.abs(len));
      const s = 6.5 / Math.max(1, Math.hypot(kx - x0 || x1 - x0, kx === x0 ? y1 - y0 : 0));
      const st = kx === x0 ? [lerp(x0, x1, s), lerp(y0, y1, s)] : [lerp(x0, kx, s), y0];
      this.path([st, [kx, y0], [x1, y1]], a * .75, 1.2, clamp(p / t)); this.path([[x1, y1], [x1 + len, y1]], a, 1.6, inv(p, t, 1));
    }

    // ---------- 文字 ----------
    _f(size, f) { return size + 'px ' + (FONT[f] || FONT.num); }
    w(s, size, f = 'num', ls = 0) { const k = s + size + f; let v = this.mc.get(k); if (v == null) { this.c.font = this._f(size, f); v = 0; for (const ch of s) v += this.c.measureText(ch).width; this.mc.set(k, v); } return v + ls * Math.max(0, [...s].length - 1); }
    /** 一行字。o: {al:'l|c|r', a, f:'num|light|bold', ls, p, lit}。p<1 时逐字从一条细缝里张开；lit(i) 给每个字单独的亮度。y 是字的垂直中线。 */
    text(s, x, y, size, o = {}) {
      const { al = 'l', a = A.max, f = 'num', ls = 0, p = 1, lit = null, fat = 0 } = o; if (p <= 0 || !s) return 0; const c = this.c, w = this.w(s, size, f, ls), ch = [...s], n = ch.length; let X = al === 'c' ? x - w / 2 : al === 'r' ? x - w : x; const x0 = X;
      c.font = this._f(size, f); const q = p * (n + 2.5);
      for (let i = 0; i < n; i++) {
        const cw = this.mcw(ch[i], size, f), k = clamp((q - i) / 2.5); if (k > 0 && ch[i] !== ' ') {
          const v = INK[Math.round(clamp(a * (lit ? lit(i) : 1) * (k < 1 ? .35 + .65 * k : 1)) * 64)]; c.fillStyle = v; c.font = this._f(size, f);
          if (k < 1) { const h = size * 1.25 * ease.out(k); c.save(); c.beginPath(); c.rect(X - 2, y - h / 2, cw + 4, h); c.clip(); c.fillText(ch[i], X, y + size * .04); c.restore(); if (k < .85) { c.fillRect(X, y - h / 2 - .6, cw * .9, 1.2); c.fillRect(X, y + h / 2 - .6, cw * .9, 1.2); } }
          else { c.fillText(ch[i], X, y + size * .04); if (fat) { c.strokeStyle = v; c.lineWidth = fat; c.strokeText(ch[i], X, y + size * .04); } } this.ops++;
        } X += cw + ls;
      }
      return x0 + w;
    }
    mcw(ch, size, f) { const k = ch + '|' + size + f; let v = this.mc.get(k); if (v == null) { this.c.font = this._f(size, f); v = this.c.measureText(ch).width; this.mc.set(k, v); } return v; }
    /** 滚动数字（里程表）：v 是小数也行，个位会转过去，进位时高位跟着转。al='r' 时 x 是右边界。 */
    roll(v, n, x, y, size, o = {}) {
      const { a = A.max, f = 'num', p = 1, al = 'l', pad = false, fat = 0 } = o; if (p <= 0) return 0; const c = this.c, dw = Math.max(...'0123456789'.split('').map((d) => this.mcw(d, size, f))), h = size * .98; v = Math.max(0, v);
      const spin = (1 - p) * 14; c.font = this._f(size, f); const W0 = dw * n; let X = al === 'r' ? x - dw : x + W0 - dw; const col = INK[Math.round(clamp(a * clamp(p * 1.5)) * 64)]; let carry = inv(v - Math.floor(v), .62, 1);
      c.save(); c.beginPath(); c.rect(X - dw * (n - 1) - 2, y - h / 2, W0 + 4, h); c.clip(); c.fillStyle = col; c.strokeStyle = col; c.lineWidth = fat;
      for (let i = 0; i < n; i++) { const q = Math.floor(v / Math.pow(10, i)), d = q % 10, show = pad || q > 0 || i === 0, r = ease.io(carry) + spin * (1 + i * .4), b = Math.floor(r), fr = r - b;
        for (const [m, dy] of [[b, -fr], [b + 1, 1 - fr]]) { if (!fr && m !== b) continue; if (!show && !(q === 0 && carry > 0 && m === b + 1 && i < n)) continue; const g = String((d + m) % 10), gx = X + (dw - this.mcw(g, size, f)) / 2; c.fillText(g, gx, y + dy * h + size * .04); if (fat) c.strokeText(g, gx, y + dy * h + size * .04); this.ops++; }
        if (d !== 9) carry = 0; X -= dw; }
      c.restore(); return W0;
    }

    // ---------- 声音 ----------
    /** 波形：f(0–1) → -1..1。两端自动收尖。 */
    wave(x, y, w, h, f, a = A.hi, lw = 1.4, p = 1, n = 120) { if (p <= 0) return; const o = []; for (let i = 0; i <= n; i++) { const u = i / n, k = Math.sin(Math.PI * u); o.push([x + w * lerp(.5, u, p), y - f(u) * h * k]); } this.path(o, a, lw); }
    /** 频谱柱：v[] 0–1，沿 (x0,y0)→(x1,y1) 站一排；h0→h1 是两头的最大高度（不一样就有纵深）。 */
    bars(v, x0, y0, x1, y1, h0, h1, a = A.hi, lw = 2, p = 1, cap = null) {
      const n = v.length; for (let i = 0; i < n; i++) { const u = i / (n - 1), k = u * u * .55 + u * .45, x = lerp(x0, x1, k), y = lerp(y0, y1, k), h = lerp(h0, h1, k) * v[i] * clamp(p * 2.2 - u * 1.2); this.seg(x, y, x, y - h, a * lerp(.45, 1, k), lerp(lw * .55, lw, k)); if (cap) { const z = lerp(h0, h1, k) * cap[i] * p; this.seg(x - lw * .5, y - z - 2.5, x + lw * .5, y - z - 2.5, A.max * lerp(.5, 1, k), 1.4); } }
      this.flush();
    }

    // ---------- 贴着地面 / 桌面 ----------
    /** 地面坐标系：灭点 (vx,vy)，z=1 时在灭点下方 drop 像素。返回 (左右, 前后) → 屏幕点。 */
    ground(vx, vy, drop, shift = 0) { return (X, Z) => [vx + (X + shift) / Z, vy + drop / Z]; }
    /** 导航光带：g = ground()，path(Z) 给出中线左右偏移，half 半宽；流动的箭头朝前走。 */
    ribbon(g, path, half, z0, z1, flow, p = 1, o = {}) {
      const { a = 1, gap = 1.16, edge = A.hi } = o, zt = z0 * Math.pow(z1 / z0, p), N = 34, zs = []; for (let i = 0; i <= N; i++) zs.push(z0 * Math.pow(zt / z0, i / N));
      const dir = (z) => { const e = z * .01, d = (path(z + e) - path(z - e)) / (2 * e), l = Math.hypot(d, 60); return [60 / l, d / l]; };
      for (const s of [-1, 1]) this.path(zs.map((z) => { const n = dir(z); return g(path(z) + s * half * n[0], z * (1 - s * n[1] * .06)); }), (u) => a * edge * Math.min(1, u * 5, (1 - u) * 3), 1.5);
      const chev = (q, v) => { this.fill(q, v * .13); this.path(q, v, 1.5, 1, true); }, fr = ((flow % 1) + 1) % 1;                        // 箭头按等比间隔排，近疏远密，正好等于地面等距
      for (let i = -1; i < 60; i++) { const z = z0 * Math.pow(gap, i + 1 - fr); if (z < z0 * .98 || z * gap > zt) continue; const u = inv(Math.log(z), Math.log(z0), Math.log(z1)), z2 = z * Math.pow(gap, .42), z3 = z * Math.pow(gap, .46), c1 = path(z), c2 = path(z3), w = half * .74;
        chev([g(c1 - w, z), g(path(z2), z2 * Math.pow(gap, .3)), g(c1 + w, z), g(c1 + w, z2), g(c2, z3 * Math.pow(gap, .62)), g(c1 - w, z2)], a * lerp(1, .3, u) * Math.min(1, inv(z, z0, z0 * 1.25) + .2)); }
    }
    /** 平面贴图：四个角（左上 右上 右下 左下）→ (u,v) 到屏幕。台面格子、步骤条用。 */
    plane(q) {
      const [p0, p1, p2, p3] = q, dx1 = p1[0] - p2[0], dx2 = p3[0] - p2[0], dx3 = p0[0] - p1[0] + p2[0] - p3[0], dy1 = p1[1] - p2[1], dy2 = p3[1] - p2[1], dy3 = p0[1] - p1[1] + p2[1] - p3[1], D = dx1 * dy2 - dx2 * dy1, g = (dx3 * dy2 - dx2 * dy3) / D, h = (dx1 * dy3 - dx3 * dy1) / D;
      const a = p1[0] - p0[0] + g * p1[0], b = p3[0] - p0[0] + h * p3[0], d = p1[1] - p0[1] + g * p1[1], e = p3[1] - p0[1] + h * p3[1];
      return (u, v) => { const k = g * u + h * v + 1; return [(a * u + b * v + p0[0]) / k, (d * u + e * v + p0[1]) / k]; };
    }
    /** 贴面文字：在 (u,v) 处按当地的方向和大小写字（局部仿射，安卓同款 setMatrix）。size 以平面高度为 1。 */
    planeText(P, s, u, v, size, o = {}) {
      const e = .01, o0 = P(u, v), ux = P(u + e, v), vy = P(u, v + e), k = 1 / (e * 100), asp = o.asp || Math.hypot(ux[0] - o0[0], ux[1] - o0[1]) / Math.hypot(vy[0] - o0[0], vy[1] - o0[1]) * .92, c = this.c;   // 字宽按当地长宽比自动配
      c.save(); c.transform((ux[0] - o0[0]) * k / asp, (ux[1] - o0[1]) * k / asp, (vy[0] - o0[0]) * k, (vy[1] - o0[1]) * k, o0[0], o0[1]); this.text(s, 0, 0, size * 100, o); c.restore();
    }

    // ---------- 线框小模型 ----------
    /** 旋转体：prof = [[半径, 高]…]（-1..1），seg 条经线。转 ry°，俯 rx°；p 从下往上长出来；sweep 是扫描亮环的高度。 */
    lathe(prof, cx, cy, sx, sy, ry, rx, p = 1, a = A.mid, seg = 14, sweep = null) {
      const cX = Math.cos(rx * RAD), sX = Math.sin(rx * RAD), P = (r, h, d) => { const x = r * Math.sin(d), z = r * Math.cos(d); return [cx + x * sx, cy - (h * cX - z * sX * -1 * 1) * sy, z * cX]; };
      const lim = lerp(-1.05, 1.05, p), L = (q, r, k) => { const f = clamp((q[2] + r[2]) * .5 + .62, .12, 1); this.seg(q[0], q[1], r[0], r[1], a * f * k, 1); };
      for (let j = 0; j < prof.length; j++) { const [r, h] = prof[j]; if (h > lim) continue; const g = sweep == null ? 1 : 1 + 2.4 * Math.exp(-Math.pow((h - sweep) / .16, 2)); let q = null; for (let i = 0; i <= 36; i++) { const v = P(r, h, i / 36 * TAU); if (q) L(q, v, g); q = v; } }
      for (let i = 0; i < seg; i++) { const d = i / seg * TAU + ry * RAD; for (let j = 1; j < prof.length; j++) { if (prof[j][1] > lim) continue; const g = sweep == null ? 1 : 1 + 2 * Math.exp(-Math.pow((prof[j][1] - sweep) / .2, 2)); L(P(prof[j - 1][0], prof[j - 1][1], d), P(prof[j][0], prof[j][1], d), g * .8); } }
      this.flush();
    }
    /** 任意线框：lines = [[[x,y,z]…]…]，单位自定。 */
    wire(lines, cx, cy, s, ry, rx, a = A.mid, w = 1.2, p = 1) {
      const cY = Math.cos(ry * RAD), sY = Math.sin(ry * RAD), cX = Math.cos(rx * RAD), sX = Math.sin(rx * RAD);
      for (const l of lines) { const q = l.map(([x, y, z]) => { const x1 = x * cY + z * sY, z1 = -x * sY + z * cY, y1 = y * cX - z1 * sX, z2 = y * sX + z1 * cX, k = 5 / (5 + z2); return [cx + x1 * s * k, cy + y1 * s * k, z2]; }); this.path(q, (u) => a * clamp(.62 - q[Math.min(q.length - 1, Math.floor(u * (q.length - 1)))][2] * .32, .18, 1), w, p); }
    }

    // ---------- 快门 ----------
    /** 六片光圈叶片：open 1 = 全开（圆孔 = r），0 = 合上。 */
    iris(cx, cy, r, open, a = A.hi, rot = 0, n = 6) {
      const R = r * 1.02, q = r * lerp(.02, .93, open); this.arc(cx, cy, R, 0, 360, a, 1.6);
      for (let i = 0; i < n; i++) { const d = i * 360 / n + rot + (1 - open) * 46, p0 = polar(cx, cy, q / Math.cos(Math.PI / n), d), p1 = polar(cx, cy, q / Math.cos(Math.PI / n), d + 360 / n), dx = p1[0] - p0[0], dy = p1[1] - p0[1], l = Math.hypot(dx, dy) || 1, ux = dx / l, uy = dy / l, bx = p0[0] - cx, by = p0[1] - cy, B = bx * ux + by * uy, t = -B + Math.sqrt(Math.max(0, B * B - (bx * bx + by * by) + R * R)); this.path([p0, [p0[0] + ux * t, p0[1] + uy * t]], a, 1.4); }
    }
    /** 亮点：一切从这里展开，也收回到这里。u 0–1：点亮 → 横竖两条细光拉开 → 一圈涟漪散掉。和电影里亮起来的镜片、指尖那一点光对得上。 */
    spark(x, y, u, r = 1) {
      if (u <= 0 || u >= 1) return; const f = Math.sin(Math.PI * Math.pow(u, .55)), e = ease.expo(u); this.dot(x, y, (1.2 + 3.4 * f) * r, Math.min(1, f * 1.6));
      for (const [dx, dy, L] of [[1, 0, 230], [-1, 0, 230], [0, 1, 46], [0, -1, 46]]) this.path([[x + dx * 4, y + dy * 4], [x + dx * L * e * r, y + dy * L * e * r]], (z) => Math.pow(1 - z, 1.6) * f * .95, 1.2);
      this.arc(x, y, 64 * e * r, 0, 360, (1 - u) * .8, 1.1); this.arc(x, y, 30 * e * r, 0, 360, (1 - u) * .45, 1);
    }
    /** 冲击环：从一点炸开（响指、确认）。u 0–1。 */
    burst(x, y, u, r = 120, a = 1) {
      if (u <= 0 || u >= 1) return; const e = ease.expo(u), f = 1 - u; for (let i = 0; i < 3; i++) this.arc(x, y, r * e * (1 - i * .23), 0, 360, a * f * (1 - i * .3), 2.2 - i * .6);
      this.ticks(x, y, r * e * .55, r * .3 * f, 0, 360, 15, (d, i) => a * f * (i % 2 ? .45 : .95), 1.5);
    }
  }
  G.NOVA = Object.assign(G.NOVA || {}, { W, H, A, Kit, ease, clamp, lerp, inv, hash, noise, polar, arcPts, bez, cut, resample, INK, FONT, TAU, RAD });
})(typeof window !== 'undefined' ? window : globalThis);
