/* 第 4 页 · 实时字幕加翻译。声波绕着说话的人一圈圈推出来 → 英文逐词亮起 → 一根根线把词送到中文的位置上。 */
(function (N) {
  const { A, ease, inv, clamp, lerp, noise, arcPts, bez } = N;
  // 一句 = { t0 开始说, words:[词, 时长], zh, zt 中文开始出现, link:[[英文第几个词起, 到第几个, 中文第几个字起, 到第几个]] }
  const TALK = [
    { t0: .9, en: 'We can ship the first batch by Friday', at: [0, .2, .38, .7, .85, 1.15, 1.6, 1.8], len: 2.4, zh: '第一批货周五前能发', zt: 2.7, link: [[2, 2, 7, 8], [4, 5, 0, 3], [6, 7, 4, 6]] },
    { t0: 5.5, en: 'But I need your answer today', at: [0, .22, .36, .7, .9, 1.35], len: 1.9, zh: '但今天就要你答复', zt: 6.9, link: [[2, 2, 3, 4], [4, 4, 6, 7], [5, 5, 1, 2]] },
  ];
  const level = (t, S) => { let v = .04; for (const s of S) { const u = t - s.t0; if (u > 0 && u < s.len) for (let i = 0; i < s.at.length; i++) { const e = (s.at[i + 1] || s.len) - s.at[i]; v = Math.max(v, Math.pow(Math.sin(Math.PI * clamp((u - s.at[i]) / e)), .6) * (.6 + .4 * N.hash(i, s.t0))); } } return v; };
  N.page('caption', {
    title: '实时字幕翻译', seed: [240, 40], dur: 11, data: { talk: TALK, from: 'EN', to: '中', mouth: [241, 0], level: null },
    demo: (t) => ({ level: level(t, TALK), hist: Array.from({ length: 24 }, (_, i) => level(t - i / 23 * 1.5, TALK)) }),   // hist = 最近 1.5 秒的音量，新的在前
    bones: () => [...[0, 1, 2, 3].map((i) => arcPts(240, 2, 40 + i * 26, 128, 232, 18)), [[148, 120], [28, 248]], [[332, 120], [452, 248]], [[28, 248], [28, 360]], [[452, 248], [452, 360]], bez([150, 280], [150, 300], [330, 296], [330, 316]), bez([330, 280], [330, 300], [170, 296], [170, 316])],
    draw(k, t, d) {
      const lv = d.level == null ? .3 : d.level, [mx, my] = d.mouth;
      // ① 声波：波形弯成弧，从说话的人嘴边一圈圈推出来；越往外是越早的声音。声音大，起伏就大
      const p0 = k.at(.4, .9), hist = d.hist || [], M = 7; for (let i = 0; i < M; i++) {
        const u = ((t * 1.1) % 1 + i) / M, r = 34 + 112 * u, v = hist.length ? hist[Math.min(hist.length - 1, Math.round(u * (hist.length - 1)))] : lv, born = t - u * M / 1.1, sp = 60 - u * 8, o = [];
        for (let j = 0; j <= 56; j++) { const q = j / 56 * 2 - 1, g = Math.cos(q * Math.PI / 2), w = (noise(q * 15 + 40 + Math.floor(t * 1.1 - i + M * 9) * 13, 2) - .5) * 30 * v * g; o.push(N.polar(mx, my, r + w, 180 + q * sp)); }
        k.path(o, (z) => p0 * Math.min(1, u * 5) * Math.pow(1 - u, .8) * (.16 + .95 * v) * Math.sin(Math.PI * clamp(z * .9 + .05)), lerp(2.6, 1.1, u)); }
      // ② 投影光锥：两条细线从说话的人落到字幕两端，字是从他那里来的
      const cone = k.at(.7, .8, 'io'); for (const s of [-1, 1]) { k.path([[mx + s * 92, my + 118], [mx + s * 212, 248], [mx + s * 212, 360]], (z) => cone * lerp(.06, .6, z), 1.2, cone); k.path([[mx + s * 212, 360], [mx + s * 190, 360]], A.mid * cone, 1.2); }
      k.text(d.from + ' → ' + d.to, 418, 228, 18, { al: 'r', a: A.hi, p: k.at(.8, .5, 'lin') });
      // ③ 原文逐词亮 + ④ 连线 + ⑤ 译文
      d.talk.forEach((s, n) => {
        const nx = d.talk[n + 1], end = nx ? nx.t0 - .55 : 1e9, go = inv(t, end, end + .5), u = t - s.t0; if (u < 0 || go >= 1) return; const gone = 1 - ease.io(go), kz = k.out ? 1 - ease.io(inv(k.out, 0, .6)) : 1;
        const W = s.en.split(' '), ez = 22, sp = 8, ws = W.map((w) => k.w(w, ez)), tot = ws.reduce((a, b) => a + b, 0) + sp * (W.length - 1); let x = 240 - tot / 2; const ex = [];
        W.forEach((w, i) => { const a = inv(u, s.at[i], s.at[i] + .16), now = u < (s.at[i + 1] || s.len); ex.push([x, x + ws[i]]); if (a > 0) { k.text(w, x, 266 - go * 16, ez, { a: gone * kz * lerp(.4, now ? 1 : .72, a), p: clamp(a * 1.2) }); if (now) k.rect(x, 281, ws[i] * a, 2, gone * kz); } x += ws[i] + sp; });
        const zs = 42, ls = 2, zw = k.w(s.zh, zs, 'light', ls), zx = 240 - zw / 2, cw = zw / [...s.zh].length, zy = 336;
        s.link.forEach(([a, b, c, e], i) => { const q = inv(t, s.zt + i * .22 - .2, s.zt + i * .22 + .45), f = 1 - inv(t, s.zt + i * .22 + 1.5, s.zt + i * .22 + 2.5) * .62; if (q <= 0) return; const x0 = (ex[a][0] + ex[b][1]) / 2, x1 = zx + (c + e + 1) / 2 * cw, al = gone * kz * f; k.path(bez([x0, 283], [x0, 303], [x1, 291], [x1, 310]), al * .95, 1.8, ease.io(q)); k.path([[ex[a][0], 283], [ex[b][1], 283]], al * .8, 1.6, q); if (q > .8) k.path([[zx + c * cw + 2, 311], [zx + (e + 1) * cw - 3, 311]], al, 1.8, inv(q, .8, 1)); if (q < 1) { const h = N.cut(bez([x0, 283], [x0, 303], [x1, 291], [x1, 310]), ease.io(q)).pop(); if (h) k.dot(h[0], h[1], 3, gone); } });
        // 译文：连到哪几个字，哪几个字先亮
        [...s.zh].forEach((ch, i) => { const j = s.link.findIndex(([, , c, e]) => i >= c && i <= e), st = s.zt + (j < 0 ? .3 : j * .22 + .3) + (j < 0 ? 0 : (i - s.link[j][2]) * .07), q = inv(t, st, st + .35) * gone * kz; k.text(ch, zx + i * cw, zy + go * -14, zs, { p: q, f: 'light' }); });
      });
    },
  });
})(window.NOVA);
