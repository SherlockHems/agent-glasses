/* 第 2 页 · 菜谱。步骤条贴在台面上；锅沿一圈就是倒计时；番茄套上线框扫一遍；墙上暗处写这一步做什么。 */
(function (N) {
  const { A, ease, inv, clamp, lerp, arcPts, bez } = N;
  const TOMATO = [[.02, -1], [.42, -.93], [.74, -.7], [.95, -.35], [1, 0], [.94, .36], [.74, .68], [.45, .86], [.2, .84], [.05, .74]];
  N.page('recipe', {
    title: '菜谱', seed: [126, 101], dur: 10.5, jump: ['cur'],
    data: { steps: ['打蛋', '切葱', '热油', '下锅', '出锅'], cur: 1, todo: '葱切葱花', hint: '3 毫米一段', dish: '番茄炒蛋', timer: 24, total: 60, timerName: '热锅', next: '番茄', nextDo: '等会切块',
      // 现场锚点（镜片坐标）：锅沿椭圆（中心、横竖半径、斜几度）、番茄、台面四角、刀口。真机上由识别结果给
      pan: [37.5, 116.5, 93.5, 31, -5.3], item: [165.5, 214.5, 29.5, 26.5], counter: [[216, 173], [474, 233], [474, 266], [216, 196]], knife: [[200, 287], [276, 292]] },
    demo: (t) => ({ timer: Math.max(0, 24 - Math.max(0, t - 1.2)) }),
    bones: (d) => { const [x, y, r, q] = d.pan, c = d.counter, [ix, iy, rx, ry] = d.item; return [arcPts(x, y, r, 0, 120, 20, q), arcPts(x, y, r, 120, 240, 20, q), arcPts(x, y, r, 240, 360, 20, q), arcPts(ix, iy, rx, 0, 180, 18, ry), arcPts(ix, iy, rx, 180, 360, 18, ry), [c[0], c[1]], [c[3], c[2]], [c[0], c[3]], [c[1], c[2]], [[262, 92], [470, 92]], [[128, 100], [150, 72], [234, 72]], [[188, 194], [214, 156]]]; },
    draw(k, t, d) {
      // ① 锅沿倒计时：一圈 60 格，一格一秒，走掉的暗下去
      const [px, py, pr, pq, pa = 0] = d.pan, end = [px + pr * Math.cos(pa * N.RAD) * .965 + 2, py + pr * Math.sin(pa * N.RAD) - pq * .22], p1 = k.at(.4, .9), left = d.timer / d.total;
      k.tilt(px, py, pa, () => {
      k.ticks(px, py, pr + 5, 9, 0, 360, 6, (a, i) => { const on = a / 360 <= left, hot = Math.abs(a / 360 - left) < .012; return [inv(p1 * 1.5, i / 60 * .5, i / 60 * .5 + .5) * (hot ? 1 : on ? .86 : .22), hot ? 17 : on ? 10 : 6, hot ? 3 : on ? 2 : 1]; }, 1, (pr + 5) * pq / pr);
      k.path(arcPts(px, py, pr, 0, 360, 60, pq), A.low * p1, 1.1, p1); for (let i = 0; i < 2; i++) { const u = (t * .32 + i * .5) % 1; k.path(arcPts(px, py - 34 * u, pr * (1 - u * .12), -80, 80, 24, pq), Math.sin(Math.PI * u) * .3 * p1, 1); } });
      const p2 = k.at(.9, .7, 'io'); k.callout(end[0], end[1], 150, 72, 86, p2);
      k.roll(d.timer, 2, 149, 44, 56, { f: 'light', p: k.at(1.1, .7), pad: true }); k.text('秒', 217, 57, 18, { p: k.at(1.4, .3), a: A.hi }); k.text(d.timerName, 153, 88, 19, { p: k.at(1.3, .4, 'lin'), a: A.hi });
      // ② 主信息：这一步做什么
      const R = 472; k.text(d.todo, R, 74, 47, { al: 'r', f: 'light', p: k.at(.8, .8, 'lin'), ls: 1 }); k.path([[R, 104], [R - 190, 104]], (u) => lerp(.9, .1, u), 1.6, k.at(.7, .6));
      k.text(d.hint, R, 124, 24, { al: 'r', a: .9, p: k.at(1.3, .6, 'lin') }); k.text(d.dish, R, 30, 19, { al: 'r', a: A.hi, p: k.at(.6, .5, 'lin') });
      // ③ 台面步骤条：贴着台面躺下去的五格
      const P = k.plane(d.counter), n = d.steps.length, pg = k.at(1.2, .3) > 0;
      if (pg) for (let i = 0; i < n; i++) {
        const q = k.at(1.2 + i * .13, .5, 'back'), u0 = (i + .04) / n, u1 = (i + .96) / n, up = (1 - q) * -.9, on = i === d.cur, done = i < d.cur; if (q <= 0) continue;
        const box = [P(u0, up), P(u1, up), P(u1, 1 + up), P(u0, 1 + up)]; if (on) k.fill(box, q * (.1 + .04 * Math.sin(t * 4))); k.path(box, q * (on ? 1 : done ? .5 : .34), on ? 1.6 : 1, 1, true);
        if (done) k.path([P(u0, 1 + up), P(u1, 1 + up)], q * .9, 1.8); if (on) k.path([P(u0, 1.2), P(u1, 1.2)], q, 2.2, inv(t, 1.9, 2.5));
        k.planeText(P, d.steps[i], (u0 + u1) / 2, .5 + up, .62, { al: 'c', a: q * (on ? 1 : done ? .55 : .7) });
      }
      // ④ 番茄：线框从下往上长，扫描环上下走
      const [ix, iy, rx, ry] = d.item, p4 = k.at(1.7, 1, 'io'); if (p4 > 0) { k.lathe(TOMATO, ix, iy, rx, ry, t * 22, 24, p4, .62, 12, Math.sin(t * 1.5) * 1.05); const z = k.at(2.4, .6, 'io'); k.callout(ix + rx * .72, iy - ry * .78, 208, 148, 52, z, A.mid); k.text(d.next, 211, 134, 20, { p: k.at(2.8, .4, 'lin'), a: A.hi }); }
      // ⑤ 刀口标尺：沿着葱每 3 毫米一道，亮的那道就是下一刀
      const p5 = k.at(2.2, .7), [a, b] = d.knife, dx = b[0] - a[0], dy = b[1] - a[1], L = Math.hypot(dx, dy), nx = -dy / L, ny = dx / L, m = 13, step = Math.floor(t * 2.2);
      if (p5 > 0) { k.path([[a[0] + nx * -16, a[1] + ny * -16], [b[0] + nx * -16, b[1] + ny * -16]], A.mid, 1, p5); for (let i = 0; i <= m; i++) { const u = i / m, x = a[0] + dx * u, y = a[1] + dy * u, hot = i === m - (step % (m + 1)), v = clamp(p5 * 2 - u); k.seg(x - nx * 16, y - ny * 16, x + nx * (hot ? 17 : -7), y + ny * (hot ? 17 : -7), v * (hot ? 1 : .55), hot ? 2.4 : 1.2); } k.flush(); }
    },
  });
})(window.NOVA);
