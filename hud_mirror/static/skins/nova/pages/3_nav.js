/* 第 3 页 · 骑行导航。主图形 = 贴着路面的光带，到路口拐弯；左上一眼读到「还有几米、往哪拐」；车把中间浮一只虚拟码表，其余留空。 */
(function (N) {
  const { A, ease, inv, clamp, lerp, noise, arcPts, polar } = N;
  const ARROW = { left: [[34, 46], [34, 16], [6, 16]], right: [[6, 46], [6, 16], [34, 16]], straight: [[20, 46], [20, 4]] }, HEAD = { left: [[17, 4], [5, 16], [17, 28]], right: [[23, 4], [35, 16], [23, 28]], straight: [[8, 16], [20, 4], [32, 16]] };
  N.page('nav', {
    title: '骑行导航', seed: [247, 191], dur: 10,
    data: { turn: 'left', dist: 280, road: '梧桐路', speed: 18, heading: 10, left_km: 2.4, left_min: 8, done: .38, vp: [247, 191], drop: 105, lane: -6, half: 92, bike: [242, 338] },
    // 演示：时速 18 公里 = 每秒 5 米，距离、路线进度都按这个走
    demo: (t) => ({ dist: 280 - 5 * t, speed: 18 + 1.1 * Math.sin(t * .9) + .5 * Math.sin(t * 2.3), heading: 10 + 2.5 * Math.sin(t * .5), left_km: 2.4 - .005 * t, done: .38 + .0013 * t }),
    bones: () => [[[242, 278], [247, 194]], [[168, 278], [240, 196]], [[316, 278], [254, 196]], arcPts(242, 334, 44, -130, 0), arcPts(242, 334, 44, 0, 130), arcPts(242, 334, 36, -130, 0), arcPts(242, 334, 36, 0, 130), ARROW.left.map(([x, y]) => [x + 14, y + 22]), HEAD.left.map(([x, y]) => [x + 14, y + 22]), [[16, 104], [180, 104]], arcPts(150, 190, 312, 75, 89), arcPts(150, 190, 312, 89, 103), [[120, 214], [225, 214]], [[214, 103], [236, 172]]],
    draw(k, t, d) {
      const hf = d.half, zt = 3.7 - .6 * inv(280 - d.dist, 0, 60), sg = d.turn === 'left' ? -1 : 1, g = k.ground(d.vp[0], d.vp[1], d.drop, d.lane);
      // ① 路面光带：直行段 + 拐弯段
      const pr = k.at(.35, 1.1, 'io'), flow = t * 1.35, o = 1; k.ribbon(g, () => 0, hf, 1.2, zt, flow, pr, { a: o, gap: 1.27 });
      const pc = k.at(1.3, .7, 'out'); if (pc > 0 && d.turn !== 'straight') {
        const c = []; for (let i = 0; i <= 14; i++) { const u = i / 14 * 1.57; c.push([sg * hf * 1.7 * (1 - Math.cos(u)), zt + 1.2 * Math.sin(u)]); } c.push([sg * 900, zt + 1.2]);
        const off = (s) => c.map(([x, z], i) => { const u = Math.min(i, 14) / 14 * 1.57; return g(x + sg * s * hf * Math.cos(u), z + s * -.75 * Math.sin(u)); });
        k.path(off(-1), (u) => A.hi * (1 - u) + .05, 1.4, pc); k.path(off(1), (u) => A.hi * (1 - u) + .05, 1.4, pc);
        for (let i = 0; i < 4; i++) { const u = ((i / 4 + t * .42) % 1), x = sg * (hf * 1.9 + 560 * u), z = zt + 1.2, a = Math.pow(Math.sin(Math.PI * u), .7) * .85 * pc, e = sg * 58, q = [g(x, z - .62), g(x + e, z), g(x, z + .85), g(x + e * 1.1, z + .85), g(x + e * 2.1, z), g(x + e * 1.1, z - .62)]; k.fill(q, a * .15); k.path(q, a, 1.4, 1, true); }
      }
      // ② 路口锚点：地上一圈圈涟漪 + 立柱 + 标注线连到主信息
      const m = k.at(1.1, .6, 'back'), [px, py] = g(0, zt + 1.2), far = 1 / (zt + 1.2);
      if (m > 0) { for (let i = 0; i < 2; i++) { const u = (t * .6 + i * .5) % 1; k.path(arcPts(px, py, (hf + 300 * u) * far, 0, 360, 30, (hf + 300 * u) * far * .2), (1 - u) * .7 * m, 1.3); } const top = py - 45 * m; k.path([[px, py], [px, top]], (u) => .25 + .7 * u, 2); const dm = [[px, top - 13], [px + 8, top - 4], [px, top + 5], [px - 8, top - 4]]; k.path(dm, m, 1.6, 1, true); k.dot(px, top - 4, 2.2, m); }
      const co = k.at(1.5, .6, 'io'); k.path([[px - 11, py - 48], [214, 103], [16, 103]], (u) => lerp(.85, .4, u), 1.2, co);
      // ③ 主信息：箭头 + 距离 + 路名
      const pa = k.at(.5, .6), ax = 36, ay = 56, pt = ([a, b]) => [ax + (a - 20) * .86, ay + (b - 22) * .86]; k.arc(ax, ay, 27, 0, 360, pa, 1.6, pa); k.arc(ax, ay, 22.5, t * 40, t * 40 + 70, A.low * pa, 1); k.path(ARROW[d.turn].map(pt), 1, 3.6, pa); k.path(HEAD[d.turn].map(pt), 1, 3.6, inv(pa, .6, 1));
      const w = k.roll(d.dist, 3, 70, 54, 80, { f: 'light', p: k.at(.6, .9) }); k.text('米', 76 + w, 75, 26, { p: k.at(1, .4) });
      k.text((d.turn === 'left' ? '左转 ' : d.turn === 'right' ? '右转 ' : '直行 ') + d.road, 14, 125, 27, { p: k.at(1.2, .7, 'lin'), a: .95, ls: 1 });
      // ④ 虚拟码表：浮在车把中间，旁边只写一个当前朝向
      const pk = k.at(.7, .9, 'out'), [cx, cy] = d.bike, DIR = ['北', '东北', '东', '东南', '南', '西南', '西', '西北'][Math.round(d.heading / 45) % 8];
      k.path([[cx - 48, cy - 4], [cx - 62, cy - 4]], A.hi * pk, 1.6); k.text('朝' + DIR, cx - 68, cy - 4, 18, { al: 'r', a: A.hi, p: k.at(1.2, .5, 'lin') });
      const sp = d.speed / 30; k.ticks(cx, cy - 4, 37, 6, -135, 135, 9, (a, i, u) => (pk > 0 && u <= sp * pk ? [1, 7, 2.2] : [.28 * pk, 5, 1.2])); k.arc(cx, cy - 4, 31, -135, 135, A.dim * pk, 1);
      k.text(String(Math.round(d.speed)), cx, cy - 5, 38, { al: 'c', f: 'light', p: pk }); k.text('公里/时', cx, cy + 25, 13, { al: 'c', p: pk, a: A.hi });
      // ⑤ 右缘：全程进度弧，亮点 = 现在骑到哪
      const pe = k.at(.9, .9), R = 312, c0 = 103, c1 = 75, at = lerp(c0, c1, d.done); k.arc(150, 190, R, c0, c1, A.low, 1.2, pe); k.arc(150, 190, R, c0, at, 1, 2.2, pe); k.ticks(150, 190, R - 7, 5, c1, c0, 2.8, (a, i) => pe * (i % 5 ? .2 : .55)); const [ex, ey] = polar(150, 190, R, at); k.dot(ex, ey, 3.2, pe); k.arc(ex, ey, 8 + 3 * Math.sin(t * 4), 0, 360, pe * .5, 1);
      k.text(String(Math.round(d.left_min)), 416, 35, 46, { al: 'r', f: 'light', p: k.at(1.1, .5), a: .92 }); k.text('分钟', 422, 43, 19, { p: k.at(1.2, .5), a: A.hi }); k.text('还有 ' + d.left_km.toFixed(1) + ' 公里', 462, 72, 19, { al: 'r', p: k.at(1.3, .5), a: A.hi });
    },
  });
})(window.NOVA);
