/* 第 5 页 · 歌词加频谱。频谱沿着窗外的护栏站成一排，像一条由声音长出来的天际线；当前一句逐字亮过去。歌词为自写。 */
(function (N) {
  const { A, ease, inv, clamp, lerp, noise, hash, arcPts, polar } = N, NB = 72, BPM = 92;
  const LINES = [[-2.4, '晚风替我关上了门'], [1.0, '灯火一格一格往后退', 3.0], [4.6, '你的声音还留在耳边', 3.0], [8.2, '这一站不急着下车', 2.8]];
  const beat = (t) => { const b = t * BPM / 60; return Math.pow(1 - (b - Math.floor(b)), 2.4); };
  // 低音在近处（右边、最高），高音在远处。合成频谱：低频跟鼓点，中频跟旋律，高频是碎的。真机上换成 FFT 的 72 段
  const spec = (t) => { const o = [], b = beat(t), b2 = beat(t + 60 / BPM / 2); for (let i = 0; i < NB; i++) { const u = 1 - i / NB, lo = Math.exp(-Math.pow((u - .1) / .11, 2)) * (.35 + .65 * b), mel = .16 + .3 * noise(t * 1.4, 5), mi = Math.exp(-Math.pow((u - mel - .22) / .07, 2)) * .85 + Math.exp(-Math.pow((u - mel - .42) / .05, 2)) * .6, hi = (u > .55 ? .34 * b2 : 0) * noise(u * 40 + t * 11, 8); o.push(clamp((lo * .9 + mi + hi) * (.62 + .5 * noise(i * 1.7 + t * 7, 3)) + .05)); } return o; };
  N.page('lyrics', {
    title: '歌词频谱', seed: [350, 190], dur: 11, jump: ['beat'], data: { song: '夜车', pos: 84, len: 212, lines: LINES, spec: null, hist: null, rail: [[104, 221], [476, 262]], tall: [26, 88], info: [452, 40], at: [286, 110], beat: 0 },
    demo: (t) => ({ pos: 84 + t, spec: spec(t), peak: spec(t).map((v, i) => { let m = v; for (let j = 1; j < 9; j++) m = Math.max(m, spec(t - j * .05)[i] - j * .045); return m; }), hist: [1, 2, 3, 4, 5].map((j) => spec(t - j * .085)), beat: beat(t) }),
    bones: (d) => { const [a, b] = d.rail, o = []; for (let i = 0; i < 9; i++) { const u = (i + .5) / 9, x = lerp(a[0], b[0], u), y = lerp(a[1], b[1], u); o.push([[x, y], [x, y - 16 - 50 * u]]); } return o.concat([[a, b], ...[0, 120, 240].map((z) => arcPts(d.info[0], d.info[1], 22, z, z + 120)), [[d.at[0] - 180, d.at[1] + 27], [d.at[0] + 180, d.at[1] + 27]]]); },
    draw(k, t, d) {
      const [a, b] = d.rail, [cx0, base] = d.at, p = k.at(.4, 1.2, 'out'), S = d.spec || Array(NB).fill(.1);
      // ① 频谱天际线 + 前几帧的山脊线往近处推（声音的残影，有纵深）
      (d.hist || []).slice().reverse().forEach((h, q) => { const j = d.hist.length - q, dx = -j * 7, dy = j * 6.5; k.path(h.map((v, i) => { const u = i / (NB - 1), e = u * u * .55 + u * .45; return [lerp(a[0], b[0], e) + dx * lerp(.3, 1, e), lerp(a[1], b[1], e) + dy * lerp(.25, 1, e) - v * lerp(8, 30, e) * p]; }), .46 * p * (1 - j / 6.5), 1.1); });
      k.path([a, b], (u) => p * lerp(.25, .8, u), 1.4, p); k.bars(S, a[0], a[1], b[0], b[1], d.tall[0], d.tall[1], .95, 2.4, p, d.peak); const n = NB;
      for (let i = 0; i < n; i++) { const u = i / (n - 1), e = u * u * .55 + u * .45, x = lerp(a[0], b[0], e), y = lerp(a[1], b[1], e); k.seg(x, y + 3, x, y + 3 + S[i] * lerp(6, 18, e) * p, .2, lerp(1, 2.6, e)); } k.flush();
      // ② 唱片环：圆环 = 整首歌，亮的一段 = 唱到哪；鼓点一下它就撑一下
      const q = k.at(.6, .8), [cx, cy] = d.info, r = 22 + 2.2 * d.beat; k.arc(cx, cy, r, 0, 360, A.dim * q, 1.2); k.arc(cx, cy, r, 0, 360 * d.pos / d.len, q, 3.2, q); k.ticks(cx, cy, 12, 5, 0, 360, 30, (v, i) => q * (.25 + .6 * d.beat * (i % 3 === 0))); k.dot(cx, cy, 3 + 2 * d.beat, q);
      const mm = (s) => Math.floor(s / 60) + ':' + String(Math.floor(s % 60)).padStart(2, '0'); k.text(d.song, cx - 36, cy - 11, 25, { al: 'r', p: k.at(.8, .5, 'lin'), a: .95, ls: 2 }); k.text(mm(d.pos) + ' / ' + mm(d.len), cx - 36, cy + 14, 17, { al: 'r', p: k.at(1, .5, 'lin'), a: A.hi });
      // ③ 歌词：当前句最大最亮，逐字亮过去；下一句在下面等着
      const L = d.lines; let cur = 0; L.forEach((l, i) => { if (t >= l[0] - .25) cur = i; }); const kin = k.at(.9, .6);
      L.forEach((l, i) => { const at = ease.io(inv(t, l[0] - .25, l[0] + .3)), nx = L[i + 1], off = nx ? ease.io(inv(t, nx[0] - .25, nx[0] + .3)) : 0, state = i === 0 ? 1 : at - off; if (off >= 1 || (i > cur + 1) || (i === 0)) return; const prevAt = L[i - 1] ? ease.io(inv(t, L[i - 1][0] - .25, L[i - 1][0] + .3)) : 1, wait = i === cur + 1 || at < 1;
        const size = lerp(23, 41, at), y = lerp(base + 46, base, at) - 40 * off, al = (wait ? lerp(.5, 1, at) * Math.pow(prevAt, 4) : 1) * clamp(1 - off * 2.4) * kin; if (al <= .01) return; const N_ = [...l[1]].length, sing = (j) => lerp(.42, 1, at > 0 ? inv(t, l[0] + j / N_ * l[2], l[0] + (j + .8) / N_ * l[2]) : 0), sc = size / 41;
        k.c.save(); k.c.translate(cx0, y); k.c.scale(sc, sc); k.text(l[1], 0, 0, 41, { al: 'c', f: 'light', a: al, lit: at > .01 ? (j) => lerp(1, sing(j), at) : null, ls: 2 }); k.c.restore();
        if (at >= 1 && !off) { const w = k.w(l[1], 41, 'light', 2), u = inv(t, l[0], l[0] + l[2]); k.path([[cx0 - w / 2, base + 27], [cx0 + w / 2, base + 27]], A.dim * kin, 1.2); k.path([[cx0 - w / 2, base + 27], [cx0 + w / 2, base + 27]], kin, 1.6, u); if (u > 0 && u < 1) k.dot(cx0 - w / 2 + w * u, base + 27, 2.8, kin); } });
    },
  });
})(window.NOVA);
