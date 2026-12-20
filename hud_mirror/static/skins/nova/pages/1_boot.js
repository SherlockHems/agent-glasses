/* 第 1 页 · 开机问候。眼镜线框转正 → 镜头穿过镜片 → 镜圈化成陀螺环 → 早上好 → 一圈刻度向外扩成很多圈：每一个人。 */
(function (N) {
  const { A, ease, inv, clamp, lerp, noise, hash, arcPts, polar } = N;
  // 眼镜线框：两只圆角方镜圈 + 鼻梁 + 两条镜腿（自己画的，不是谁家的款）
  const rim = (s) => { const o = []; for (let i = 0; i <= 40; i++) { const a = i / 40 * N.TAU, c = Math.cos(a), v = Math.sin(a), x = s * .62 + Math.sign(c) * Math.pow(Math.abs(c), .62) * .5, y = Math.sign(v) * Math.pow(Math.abs(v), .62) * .42; o.push([x, y, x * x * .22]); } return o; };
  const GLASS = [rim(-1), rim(1), [[-.13, -.12, 0], [-.06, -.2, -.03], [.06, -.2, -.03], [.13, -.12, 0]], ...[-1, 1].map((s) => [[s * 1.12, -.2, .28], [s * 1.2, -.2, .5], [s * 1.2, -.17, 1.5], [s * 1.18, .12, 1.95]])];
  N.page('boot', {
    title: '开机问候', seed: [240, 178], dur: 10.5, ownIntro: true, jump: ['swap'],
    data: { hello: '早上好', name: '我是 Nova', line1: '从今天起', line2: '我属于', line3: '每一个人', time: '7:30', bat: 82, chain: ['眼镜', '手机', '服务器', '电脑'], swap: 5.6, big: false },
    bones: () => [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13].map((i) => arcPts(240, 168, i % 2 ? 150 : 132, i * 25.7, i * 25.7 + 21)),
    draw(k, t, d) {
      const sw = d.swap, two = inv(t, sw, sw + .9), q = ease.io(two), cx = 240, cy = lerp(d.big ? 190 : 168, 190, q);
      // ① 眼镜转正、穿过去
      const g = inv(t, .25, 1.2), z = inv(t, 1.15, 1.8); if (z < 1 && !d.big) k.wire(GLASS, 240, 178, lerp(lerp(8, 118, ease.expo(inv(t, .15, .9))), 118 * 7, ease.in(z)), lerp(-64, 0, ease.io(g)), lerp(-16, 0, ease.io(g)), (1 - z) * inv(t, .15, .4), 1.9, ease.io(inv(t, .2, 1)));
      // ② 表盘 + 三只陀螺环。环压在暗处，字的后面完全留空
      const p = k.at(1.25, 1.1, 'expo') * (d.big ? 1 : inv(t, 1.25, 1.3)), R = (d.big ? 166 : lerp(150, 158, q)) * lerp(2.2, 1, p), B = [122, 66], ox = 8;
      const grow = d.big ? 1 : lerp(.25, 1, ease.io(inv(t, sw + .1, sw + 2.4))); k.dial(cx, cy, R, t, { a: p, p: grow });
      const al = p * (1 - q), hush = (u, x, y) => clamp(Math.max(Math.abs(x - cx) / B[0], Math.abs(y - cy - ox) / B[1]) * 7 - 7); if (al > 0 && !d.big) {
        const com = (o, v) => (u, x, y) => hush(u, x, y) * (.4 + 1.0 * Math.exp(-(((u * 1 - t * v + o) % 1 + 1) % 1) * 5)), b = .8;
        k.ring3(cx, cy, R * .93, 64 + 5 * Math.sin(t * .7), t * 13, 24 + t * 3, al * b, 1.5, k.at(1.5, 1), com(0, .16));
        k.ring3(cx, cy, R * .9, 64 + 5 * Math.cos(t * .6), -t * 15 + 40, -31 - t * 2, al * b * .9, 1.3, k.at(1.65, 1), com(.4, -.13));
        k.ring3(cx, cy, R * .85, 74, t * 19 + 90, 88 + t * 4, al * .5, 1.1, k.at(1.8, 1), com(.7, .2));
      }
      // ③ 链路自检：眼镜 → 手机 → 服务器 → 电脑，通一段亮一段
      if (!d.big && k.span(.7, 4.9) > 0) { const s = k.span(.7, 4.9), y = 354, x0 = 78, dx = 108; d.chain.forEach((n, i) => { const on = inv(t, .9 + i * .42, 1.2 + i * .42), x = x0 + i * dx; if (i) { k.seg(x - dx + 34, y, x - 34, y, s * .16, 1); k.seg(x - dx + 34, y, lerp(x - dx + 34, x - 34, inv(t, .55 + i * .42, .95 + i * .42)), y, s * A.hi, 1.6); } k.text(n, x, y, 17, { al: 'c', a: s * lerp(.3, .86, on) }); if (on > 0 && on < 1) k.arc(x, y, 14 + 16 * on, 0, 360, s * (1 - on), 1.4); }); k.flush(); }
      // ④ 主信息
      if (!d.big) {
        if (q < 1) { const pa = k.at(1.95, .8, 'lin') * (1 - inv(t, sw - .25, sw + .35)), pb = k.at(2.55, .8, 'lin') * (1 - inv(t, sw - .4, sw + .2)); k.text(d.hello, cx, 148, 70, { al: 'c', p: pa, ls: 4, f: 'light' }); k.text(d.name, cx, 210, 34, { al: 'c', p: pb, a: .92, ls: 1 }); }
        const e = k.at(.9, .6) * (1 - q); k.text(d.time, 16, 22, 20, { a: A.hi, p: e }); k.text(String(d.bat), 438, 22, 20, { al: 'r', a: A.hi, p: e }); k.arc(454, 22, 8.5, 0, 360, e * A.dim, 2.4); k.arc(454, 22, 8.5, 0, 360 * d.bat / 100, e * A.hi, 2.4, e);
      } else if (q < .5) { k.text(d.hello, cx, 160, 92, { al: 'c', ls: 2 }); k.text(d.name, cx, 242, 50, { al: 'c', f: 'mid' }); }
      // ⑤ 一圈变很多圈：同一只表盘一层层往外长，长出镜片
      if (two > 0) {
        if (!d.big) k.burst(cx, cy, inv(t, sw + .05, sw + 1.2), 270, .8);
        const b = d.big ? 1 : 0; k.text(d.line1, cx, b ? 108 : 112, b ? 38 : 30, { al: 'c', a: .95, p: k.at(sw + .35, .6, 'lin'), ls: 3, f: b ? 'mid' : 'num' }); k.text(d.line2, cx, 174, b ? 70 : 63, { al: 'c', p: k.at(sw + .65, .6, 'lin'), ls: 3, f: b ? 'num' : 'light' }); k.text(d.line3, cx, b ? 250 : 242, b ? 70 : 63, { al: 'c', p: k.at(sw + 1.0, .8, 'lin'), ls: 3, f: b ? 'num' : 'light' });
      }
    },
  });
})(window.NOVA);
