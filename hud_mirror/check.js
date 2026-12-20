/* 镜像页自检：node hud_mirror/check.js。把内置的每个示例画面、每套外挂皮肤都画一遍，脚本加载不了或画时报错就退出 1。 */
'use strict';
const fs = require('fs'), path = require('path');
const dir = path.join(__dirname, 'static');
require(path.join(dir, 'hud.js'));
const H = globalThis.HUD, sk = path.join(dir, 'skins');
for (const f of fs.readdirSync(sk).filter((x) => x.endsWith('.js'))) require(path.join(sk, f));
let drew = 0;
const grad = { addColorStop() {} };
const ctx = new Proxy({}, {
  get: (t, k) => k in t ? t[k] : k === 'measureText' ? (s) => ({ width: String(s).length * 10 })
    : /^create.*Gradient$/.test(String(k)) ? () => grad : () => { if (k === 'fillText') drew++; },
  set: (t, k, v) => { t[k] = v; return true; },
});
let n = 0, bad = 0;
function draw(name, hud, t) {
  const before = drew;
  try { hud.render(ctx, t); n++; if (drew === before && name !== 'empty') throw new Error('一个字都没画'); }
  catch (e) { bad++; console.log(name + '：' + e.stack.split('\n').slice(0, 2).join(' ')); }
}
for (const [name, f] of Object.entries(H.FIXTURES)) draw(name, H.fixtureHud(f, 1e5), 1e5);
for (const name of Object.keys(H.SKINS)) {
  const h = H.fixtureHud(H.FIXTURES.os_stress, 1e5);
  h.skin = () => name;
  draw('皮肤 ' + name, h, 1e5);
}
console.log('画了 ' + n + ' 个画面，出错 ' + bad + ' 个');
process.exit(bad ? 1 : 0);
