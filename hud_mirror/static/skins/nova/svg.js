/* 把零件和页面录成 SVG：冒充一张画布，把每条画图指令原样记成矢量。
 * NOVA.svg((k) => k.dial(240, 190, 150, 2), { w: 480, h: 380 }) → SVG 字符串；NOVA.pageSVG('nav', 4) → 整页。
 * 颜色写 currentColor，外面给什么颜色就是什么颜色；亮度写在 opacity 里。零件库只用了这里列的十几条指令，搬到安卓也只要对上这些。 */
(function (G) {
  'use strict'; const N = G.NOVA, f = (v) => +v.toFixed(2), real = document.createElement('canvas').getContext('2d');
  class Rec {
    constructor() { this.out = []; this.d = ''; this.st = []; this.m = null; Object.assign(this, { lineWidth: 1, strokeStyle: '', fillStyle: '', font: '' }); }
    beginPath() { this.d = ''; } moveTo(x, y) { this.d += `M${f(x)} ${f(y)}`; } lineTo(x, y) { this.d += `L${f(x)} ${f(y)}`; } closePath() { this.d += 'Z'; } rect() {} clip() {}
    arc(x, y, r, a, b, ccw) { let w = b - a; if (ccw) { w = a - b; } if (Math.abs(w) >= N.TAU - 1e-6) { this.d += `M${f(x + r)} ${f(y)}A${f(r)} ${f(r)} 0 1 1 ${f(x - r)} ${f(y)}A${f(r)} ${f(r)} 0 1 1 ${f(x + r)} ${f(y)}`; return; } this.d += `M${f(x + r * Math.cos(a))} ${f(y + r * Math.sin(a))}A${f(r)} ${f(r)} 0 ${Math.abs(w) > Math.PI ? 1 : 0} ${ccw ? 0 : 1} ${f(x + r * Math.cos(b))} ${f(y + r * Math.sin(b))}`; }
    al(s) { const m = /,([\d.]+)\)$/.exec(s); return m ? f(+m[1]) : 0; } tr() { return this.m ? ` transform="matrix(${this.m.map((v) => +v.toFixed(5)).join(' ')})"` : ''; }
    stroke() { if (this.d) this.out.push(`<path d="${this.d}" fill="none" stroke="currentColor" stroke-width="${f(this.lineWidth)}" opacity="${this.al(this.strokeStyle)}"${this.tr()}/>`); }
    fill() { if (this.d) this.out.push(`<path d="${this.d}" fill="currentColor" opacity="${this.al(this.fillStyle)}"${this.tr()}/>`); }
    fillRect() {} strokeText() {} measureText(s) { real.font = this.font; return real.measureText(s); }
    fillText(s, x, y) { const z = /^([\d.]+)px (.*)$/.exec(this.font); this.out.push(`<text x="${f(x)}" y="${f(y)}" font-size="${z[1]}" font-family='${z[2].replace(/"/g, '')}' dominant-baseline="central" fill="currentColor" opacity="${this.al(this.fillStyle)}"${this.tr()}>${s.replace(/&/g, '&amp;').replace(/</g, '&lt;')}</text>`); }
    save() { this.st.push(this.m); } restore() { this.m = this.st.pop(); } transform(...m) { this.m = m; } translate(x, y) { this.m = [1, 0, 0, 1, x, y]; } scale(a, b) { const m = this.m || [1, 0, 0, 1, 0, 0]; this.m = [m[0] * a, 0, 0, m[3] * b, m[4], m[5]]; }
  }
  const wrap = (r, w, h) => `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${w} ${h}" width="${w}" height="${h}" color="#40ff8a" stroke-linecap="butt" stroke-linejoin="miter">\n${r.out.join('\n')}\n</svg>\n`;
  N.svg = (draw, { w = 480, h = 380, wt = .74, t = 99 } = {}) => { const r = new Rec(), k = new N.Kit(); k.wt = wt; k.begin(r, t, 0); draw(k); return wrap(r, w, h); };
  N.pageSVG = (name, t, o = {}) => { const r = new Rec(); N.frame(r, name, t, Object.assign({ hold: true }, o)); return wrap(r, 480, 380); };
})(window);
