/* 第 6 页 · 响指触发。听到响指（冲击环）→ 对焦框从四面收紧锁住 → 快门叶片一合一开，框从手上跳到物体上 → 照片缩到角上 → 标注线拉出识别结果。 */
(function (N) {
  const { A, ease, inv, clamp, lerp, noise, arcPts, polar } = N;
  const TOMATO = [[.02, -1], [.42, -.93], [.74, -.7], [.95, -.35], [1, 0], [.94, .36], [.74, .68], [.45, .86], [.2, .84], [.05, .74]];
  N.page('snap', {
    title: '响指触发', seed: [273, 101], dur: 10, jump: ['snap', 'lock', 'shot', 'found'],
    // 时间点（秒）：snap 打响 / lock 锁定 / shot 快门 / found 出结果。真机上各由事件触发
    data: { snapAt: [273, 101], hand: [292, 130, 176, 168], label: [186, 56], ear: [300, 318, 168], target: [165.5, 214.5, 82, 74], snap: 1.5, lock: 2.15, shot: 2.95, found: 4.0, wait: '等一个响指', got: '响指', name: '番茄', does: '做番茄炒蛋', go: '打开菜谱', model: TOMATO },
    bones: (d) => { const [x, y, w, h] = d.hand, f = (a, b, sx, sy) => [[a + sx * 26, b], [a, b], [a, b + sy * 26]]; return [f(x - w / 2, y - h / 2, 1, 1), f(x + w / 2, y - h / 2, -1, 1), f(x + w / 2, y + h / 2, -1, -1), f(x - w / 2, y + h / 2, 1, -1), ...[0, 1, 2, 3, 4, 5].map((i) => arcPts(x, y, 112, i * 60, i * 60 + 44))]; },
    draw(k, t, d) {
      const [tx, ty, tw, th] = d.target, [hx, hy, hw, hh] = d.hand, [sx, sy] = d.snapAt, [ex, ey, ew] = d.ear, cutAt = d.shot + .26, after = inv(t, d.snap, d.snap + .25);
      // ① 待命：底部一条安静的声波，手边一圈慢转的虚线
      const w0 = k.at(.4, .6) * (1 - inv(t, d.lock, d.lock + .4)); if (w0 > 0) { const hit = t > d.snap ? Math.exp(-(t - d.snap) * 6) : 0; k.wave(ex, ey, ew, 30, (u) => (noise(u * 34 + t * 8, 2) - .5) * (.16 + 3.4 * hit * Math.exp(-Math.pow((u - .5) / .16, 2))), w0, 1.8, w0); k.text(d.wait, ex + ew / 2, ey + 34, 24, { al: 'c', a: .92 * w0 * (1 - after), p: k.at(.6, .6, 'lin') }); k.ticks(sx, sy, 50, 7, 0, 360, 12, (a, i) => w0 * (1 - after) * (((i + Math.floor(t * 9)) % 30) < 6 ? 1 : .3), 1.6); k.arc(sx, sy, 43, t * 60, t * 60 + 80, w0 * (1 - after) * A.mid, 1.2); }
      // ② 打响：冲击环
      k.burst(sx, sy, inv(t, d.snap, d.snap + .75), 210); const gp = k.span(d.snap + .05, d.lock + .75, .2); if (gp > 0) { k.callout(sx - 9, sy - 8, d.label[0], d.label[1], -118, ease.out(inv(t, d.snap + .05, d.snap + .4)), gp); k.text(d.got, d.label[0] - 2, d.label[1] - 27, 48, { al: 'r', f: 'light', a: gp, p: inv(t, d.snap + .1, d.snap + .4) }); }
      // ③ 对焦：两只反着转的刻度环边转边收，锁定那一下停住
      const L = inv(t, d.snap + .2, d.lock + .25), lk = ease.out(L), keep = t < d.found ? 1 : 1 - .55 * inv(t, d.found, d.found + .5), o = k.out ? 1 - ease.io(inv(k.out, .2, .8)) : 1;
      if (L > 0) {
        const re = ease.back(inv(t, cutAt, cutAt + .7)), big = lerp(112, 62, re), px = lerp(hx, tx, re), py = lerp(hy, ty, re), r = lerp(230, big, lk), al = clamp(L * 3) * o * keep, rot = (1 - lk) * 190, idle = t > d.lock + .25 ? 0 : 1, cx = lerp(240, px, lk), cy = lerp(190, py, lk);
        k.ticks(cx, cy, r, 7, rot, 360 + rot, 6, (a, i) => al * (i % 15 === 0 ? 1 : i % 5 === 0 ? .6 : .28), 1.4); k.arc(cx, cy, r - 6, -rot, -rot + 64, al * .9, 2.4); k.arc(cx, cy, r - 6, 180 - rot, 244 - rot, al * .9, 2.4);
        const e = ease.back(inv(t, d.snap + .35, d.lock + .1)), W = lerp(440, lerp(hw, tw, re), e), H_ = lerp(340, lerp(hh, th, re), e), X = lerp(240, px, e), Y = lerp(190, py, e), blink = t > d.lock + .1 && t < d.shot && Math.floor((t - d.lock) * 9) % 2 ? .45 : 1; k.focus(X - W / 2, Y - H_ / 2, W, H_, 1, clamp(L * 2.5) * o * blink, 2.6);
      }
      // ④ 快门：六片叶子合上再打开，全画面的框缩成一张小照片
      const s = inv(t, d.shot, d.shot + .62); if (s > 0 && s < 1) { const op = s < .42 ? 1 - ease.in(s / .42) : ease.out((s - .42) / .58); k.iris(240, 190, 168, op, 1 - .5 * inv(s, .7, 1), s * 24); if (s > .36 && s < .5) k.path([[8, 8], [472, 8], [472, 372], [8, 372]], 1, 2.6, 1, true); }
      const f = ease.io(inv(t, d.shot + .5, d.shot + 1.1)); if (f > 0) { const a = o * lerp(1, .8, f), x0 = lerp(8, 376, f), y0 = lerp(8, 14, f), w = lerp(464, 90, f), h = lerp(364, 68, f), z = lerp(1, .58, f), mx = lerp(tx, x0 + w * .4, f), my = lerp(ty, y0 + h * .55, f); k.path([[x0, y0], [x0 + w, y0], [x0 + w, y0 + h], [x0, y0 + h]], a, lerp(2.4, 1.4, f), 1, true); k.lathe(d.model, mx, my, 30 * z, 27 * z, 20, 24, 1, .6 * a, 10); k.path([[x0 + 5, y0 + h - 8], [x0 + w * .3, y0 + h * .72], [x0 + w * .62, y0 + h * .8], [x0 + w - 5, y0 + h * .66]], a * .3 * f, 1); }
      // ⑤ 识别：线框贴着实物长出来，标注线拉到右边，名字最大
      const p5 = inv(t, d.found - .5, d.found + .3) * o; if (p5 > 0) k.lathe(d.model, tx, ty, 29.5, 26.5, t * 26, 24, ease.io(p5), .8, 12, Math.sin((t - d.found) * 1.7) * 1.05);
      k.callout(tx + tw / 2 + 4, ty - 20, 276, 170, 190, inv(t, d.found, d.found + .55) * o); k.text(d.name, 278, 131, 64, { f: 'light', p: inv(t, d.found + .3, d.found + .9) * o, ls: 4 }); k.text(d.does, 279, 197, 29, { p: inv(t, d.found + .8, d.found + 1.4) * o, a: .95 });
      // ⑥ 开始干活：进度条走满，接着就切到菜谱页
      const g = inv(t, d.found + 1.7, d.found + 2.2) * o, run = inv(t, d.found + 2.4, d.found + 4.6); if (g > 0) { const x = 279, y = 222, w = 184, h = 42; k.path([[x + 9, y], [x + w, y], [x + w, y + h - 9], [x + w - 9, y + h], [x, y + h], [x, y + 9]], g, 1.6, g, true); k.fill([[x + 4, y + h - 4], [x + 4 + (w - 14) * run, y + h - 4], [x + 4 + (w - 14) * run, y + h - 6], [x + 4, y + h - 6]], g); k.text(d.go, x + 14, y + h / 2 - 3, 24, { p: g }); for (let i = 0; i < 3; i++) k.path([[x + w - 46 + i * 11, y + 11], [x + w - 39 + i * 11, y + 18], [x + w - 46 + i * 11, y + 25]], g * (Math.floor(t * 6) % 3 === i ? 1 : .35), 2.2); }
    },
  });
})(window.NOVA);
