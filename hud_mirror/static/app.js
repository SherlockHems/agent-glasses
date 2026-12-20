/* 镜像页逻辑：连 SSE（失败退轮询）、缩放 / 视频模式 / 原始 JSON / 画廊。 */
'use strict';
(function () {
  const Q = new URLSearchParams(location.search);
  const $ = (id) => document.getElementById(id);
  const lens = $('lens');
  const hud = new HUD.Hud({ settle: false, tele: Q.get('tele') === '1' });
  const opt = {
    scale: [1, 2, 3].includes(+Q.get('scale')) ? +Q.get('scale') : 2,
    pixel: Q.get('pixel') === '1', glow: Q.get('glow') === '1', boxes: Q.get('boxes') === '1',
    video: Q.get('video') === '1', json: Q.get('json') === '1', gallery: Q.get('gallery') === '1',
    freeze: Q.get('freeze') === '1',   // 只画 fixture 那一刻（截图用），不往下走
  };
  let ctx = null, raws = [];
  const now = () => performance.now();

  // ---------- 画布尺寸 ----------
  function setup(canvas, scale, pixel) {
    const dpr = pixel ? 1 : window.devicePixelRatio || 1;
    const k = pixel ? 1 : scale * dpr;
    canvas.width = HUD.W * k; canvas.height = HUD.H * k;
    canvas.style.width = HUD.W * scale + 'px'; canvas.style.height = HUD.H * scale + 'px';
    canvas.classList.toggle('pixel', pixel);
    const c = canvas.getContext('2d');
    c.setTransform(k, 0, 0, k, 0, 0);
    return c;
  }
  function drawBoxes(c, boxes) {
    c.save(); c.strokeStyle = '#f0f'; c.lineWidth = 1; c.font = '8px Menlo'; c.fillStyle = '#f0f';
    for (const b of boxes) { c.strokeRect(b.x + 0.5, b.y + 0.5, b.w - 1, b.h - 1); c.fillText(b.n, b.x + 1, b.y + 8); }
    c.restore();
  }
  function apply() {
    document.body.classList.toggle('video', opt.video);
    document.body.classList.toggle('json', opt.json);
    document.body.classList.toggle('gallery', opt.gallery);
    lens.classList.toggle('glow', opt.glow);
    document.querySelectorAll('[data-scale]').forEach((b) => b.classList.toggle('on', +b.dataset.scale === opt.scale));
    $('bPixel').classList.toggle('on', opt.pixel); $('bGlow').classList.toggle('on', opt.glow);
    $('bBoxes').classList.toggle('on', opt.boxes); $('bJson').classList.toggle('on', opt.json);
    $('bGallery').classList.toggle('on', opt.gallery);
    ctx = setup(lens, opt.scale, opt.pixel);
    hud.dirty = true;
    if (opt.gallery) gallery();
  }

  // ---------- 单屏渲染循环（≤10 帧/秒，没变化不重画） ----------
  let lastFrame = -1e12, frozen = null;
  function frame() {
    if (frozen != null) { if (frozen === 0) { hud.render(ctx, fxT); frozen = 1; if (opt.boxes) drawBoxes(ctx, hud.boxes); } return; }
    const t = now();
    if (t - lastFrame < ((HUD.SKINS[hud.skin()] || {}).gap || HUD.TICK) - 3) return; // 拍子按时间算：33 ms 看一次，够间隔才推进 / 重画；外挂皮肤可以用 gap 要更密的拍子
    lastFrame = t;
    if (hud.step(t) && !opt.gallery) {
      hud.render(ctx, t);
      if (opt.boxes) drawBoxes(ctx, hud.boxes);
    }
  }
  setInterval(frame, 33);
  if (Q.get('skin')) hud.skin = () => Q.get('skin');   // ?skin=名：不等大脑推，先看这套皮肤
  window.__hud = hud; // 调试 / 自测用（取当前 boxes、状态）

  // ---------- 原始 JSON ----------
  function showRaw() {
    if (!opt.json) return;
    const el = $('json');
    el.innerHTML = '';
    for (const r of raws.slice(-40).reverse()) {
      const pre = document.createElement('pre');
      const d = new Date(r.t * 1000);
      const ts = d.toTimeString().slice(0, 8) + '.' + String(d.getMilliseconds()).padStart(3, '0');
      pre.innerHTML = '<span class="t">' + ts + '  POST ' + r.path + '</span>\n';
      pre.appendChild(document.createTextNode(JSON.stringify(r.body, null, 1)));
      el.appendChild(pre);
    }
  }
  function onEvent(ev) {
    if (ev.kind === 'snapshot') raws = ev.raws || [];
    else if (ev.raw) { raws.push(ev.raw); if (raws.length > 80) raws = raws.slice(-80); }
    hud.apply(ev, now());
    showRaw();
  }

  // ---------- 连接：SSE，失败退轮询 ----------
  let lastVer = -1, pollTimer = null;
  function conn(ok, txt) { const c = $('conn'); c.textContent = txt; c.className = ok ? 'ok' : 'bad'; }
  function poll() {
    fetch('/state').then((r) => r.json()).then((s) => {
      conn(true, '轮询');
      if (s.ver !== lastVer) {
        const first = lastVer < 0; lastVer = s.ver;
        const raw = (s.raw || [])[s.raw.length - 1];
        onEvent(first ? { kind: 'snapshot', state: s, raws: s.raw } : { kind: 'poll', state: s, raw, boot: !!(raw && raw.body && raw.body.hud && raw.body.hud.boot) });
      }
    }).catch(() => conn(false, '断开'));
  }
  function connect() {
    if (!window.EventSource || Q.get('poll') === '1') { pollTimer = setInterval(poll, 250); return; }
    const es = new EventSource('/events');
    es.onopen = () => conn(true, 'SSE 在线');
    es.onmessage = (m) => { try { onEvent(JSON.parse(m.data)); } catch (e) { console.error(e); } };
    es.onerror = () => conn(false, 'SSE 重连中…');
  }

  // ---------- 固定场景 / 画廊 ----------
  function fixtureHud(name, t) {
    const f = HUD.FIXTURES[name];
    return HUD.fixtureHud(f, t);
  }
  function gallery() {
    const g = $('gallery');
    g.innerHTML = '';
    const t = now(), res = {};
    for (const name of Object.keys(HUD.FIXTURES)) {
      const cell = document.createElement('div'); cell.className = 'cell';
      const cv = document.createElement('canvas');
      const c = setup(cv, opt.scale >= 2 ? 1 : 1, opt.pixel);
      const h = fixtureHud(name, t);
      h.render(c, t);
      if (opt.boxes) drawBoxes(c, h.boxes);
      const ov = HUD.overlaps(h.boxes);
      // 全帧只能有绿色：任何像素 R 或 B 非 0 都算错（框调试模式下跳过）
      let nonGreen = 0;
      if (!opt.boxes) {
        const px = c.getImageData(0, 0, cv.width, cv.height).data;
        for (let i = 0; i < px.length; i += 4) if (px[i] || px[i + 2]) nonGreen++;
      }
      if (nonGreen) ov.push('非绿像素 ' + nonGreen);
      res[name] = { overlaps: ov, boxes: h.boxes, nonGreen };
      cell.innerHTML = '<div>' + HUD.FIXTURES[name].title + ' <span class="ov' + (ov.length ? ' bad' : '') + '">' +
        (ov.length ? '重叠: ' + ov.join('; ') : '无重叠 · 全绿') + '</span></div>';
      cell.appendChild(cv);
      g.appendChild(cell);
    }
    window.__gallery = res;
    window.__overlaps = Object.fromEntries(Object.entries(res).map(([k, v]) => [k, v.overlaps]));
  }

  // ---------- 控件 ----------
  document.querySelectorAll('[data-scale]').forEach((b) => (b.onclick = () => { opt.scale = +b.dataset.scale; apply(); }));
  $('bPixel').onclick = () => { opt.pixel = !opt.pixel; apply(); };
  $('bGlow').onclick = () => { opt.glow = !opt.glow; apply(); };
  $('bBoxes').onclick = () => { opt.boxes = !opt.boxes; apply(); };
  $('bVideo').onclick = () => { opt.video = true; apply(); };
  $('bJson').onclick = () => { opt.json = !opt.json; apply(); showRaw(); };
  $('bGallery').onclick = () => { opt.gallery = !opt.gallery; apply(); };
  document.addEventListener('keydown', (e) => {
    const k = e.key.toLowerCase();
    if (['1', '2', '3'].includes(k)) { opt.scale = +k; apply(); }
    else if (k === 'v') { opt.video = !opt.video; apply(); }
    else if (k === 'escape') { opt.video = false; apply(); }
    else if (k === 'j') { opt.json = !opt.json; apply(); showRaw(); }
    else if (k === 'p') { opt.pixel = !opt.pixel; apply(); }
    else if (k === 'g') { opt.glow = !opt.glow; apply(); }
    else if (k === 'b') { opt.boxes = !opt.boxes; apply(); }
  });
  window.addEventListener('resize', () => { hud.dirty = true; });

  apply();
  const fx = Q.get('fixture');
  let fxT = 0;
  if (fx && HUD.FIXTURES[fx]) {
    const t = now();
    fxT = t;
    if (opt.freeze) frozen = 0;
    const f = HUD.FIXTURES[fx];
    hud.teleOn = hud.teleOn || !!f.tele;
    HUD.fixtureHud(f, t, hud);
    hud.settle = false;
    conn(true, 'fixture ' + fx);
    window.__boxes = () => hud.boxes;
  } else if (!opt.gallery) {
    connect();
  }
})();
