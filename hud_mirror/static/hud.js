/* LATTICE HUD 渲染器 —— research/hud_design.md 的参考实现（480×380，只用绿色）。
 * 用法：const h = new HUD.Hud({settle:false}); h.apply(ev, now); h.step(now); h.render(ctx, now);
 * ev = {kind, state:{roll, legacy, hud}, boot, raw}
 * 小节号（§x.y）对应设计稿。 */
'use strict';
(function (global) {
  const W = 480, H = 380, TICK = 100;
  const C = {
    G100: '#00ff00', G85: '#00d800', G70: '#00b400', G55: '#008c00', G45: '#007000',
    G30: '#004c00', G20: '#003200', G12: '#001e00', DIM: '#008000', BLACK: '#000000',
  };
  const CJK = '"PingFang SC","Noto Sans CJK SC","Microsoft YaHei",sans-serif';
  const MONO = 'Menlo,"DejaVu Sans Mono",monospace';

  // 版面常量（§1.1）
  const T = {
    X0: 40, X1: 440, X1N: 340, A0: 106, NOTE_TOP: 34, NOTE_H: 21, TAG_TOP: 80, TAG_H: 18,
    GAUGE: { x: 346, y: 34, w: 94, h: 72, cx: 393, cy: 74, r: 26 },
    RADAR: { x: 346, y: 292, w: 94, h: 54, ox: 393, oy: 344, R: 48 },
    RAIL_TOP: 36, RAIL_BOT: 346, RAIL_ROW: 14, RAIL_MAX: 22,
    DEEP_MAX: 266, CAP_TOP: 114, CAP_H: 28, SEE_TOP: 322, SEE_H: 20,
  };
  const P = { X0: 16, X1: 464 }; // plain（§2）
  // os 皮肤 v3（§7，主人  定的版式）
  const O = {
    X0: 60, X1: 464, GX: 40,                                  // 文字列 / 圆圈槽中心 x（槽 30..50）
    TOP: 8, TOP_H: 18, L0: 14, LMAX: 272, R1: 466,             // 顶行：左上状态 / 右上时钟
    MODE_MAX: 100, NAME_MAX: 52,
    RADAR: { x: 278, y: 8, w: 76, h: 18, cx: 316, y0: 17, half: 30 },
    ROW2: 28, ROW2_H: 16,                                      // 第二行：标签（左）/ 仪表（右）
    CAP_TOPS: [118, 154, 190], CAP_H: 36, CAP_F: 21, CAP_LS: 1, CAP_STEP: 55, CAP_CLIP0: 114, CAP_CLIP1: 228,
    SPEAK_TOP: 190, SPEAK_H: 36, SPEAK_CY: 208, HINT_TOP: 228, HINT_H: 16,
    MID: 190, BUDGET: 168, A0_MIN: 106, NOTE_H: 21, NOTE_CAP: 70, DEEP_H: 24, DEEP_CAP: 252, DEEP_BOT: 334,
    BOT_TOP: 352, BOT_H: 20, EAR: [20, 362], EYE: [42, 362], SEE_X: 58, SEE_MAX: 240,
    TELE: { top: 356, h: 16, w: 160 },
  };
  const LV = { G100: 255, G85: 216, G70: 180, G55: 140, G45: 112, G30: 76, G20: 50, G12: 30 };
  const OS_ST = ['LISTEN', 'THINK', 'DEEP', 'VOICE', 'TEXT', 'IDLE', 'PAUSE', 'STALL'];
  const OS_IV = { LISTEN: 200, THINK: 100, DEEP: 100, VOICE: 100, TEXT: 300, STALL: 200 }; // orb 重画间隔（§7.3）
  const OS_WAIT = ['THINK', 'DEEP', 'STALL'];                 // 计「想了几秒」的状态
  const WEEK = ['周日', '周一', '周二', '周三', '周四', '周五', '周六'];
  // §7.8 感知图标矢量路径（相对图标中心，单位 px；安卓 Path 照抄）
  const ICON = {
    eye: [['M', -8, 0], ['Q', 0, -8, 8, 0], ['Q', 0, 8, -8, 0], ['Z']],
    eyePupil: 2.2,
    ear: [['M', -4.5, -2.5], ['C', -4.5, -8, 4.5, -8.5, 4.5, -1.5], ['C', 4.5, 2, 1, 2.5, 1, 5], ['C', 1, 7.5, -2.5, 8.5, -4, 6]],
    earIn: [['M', -1.5, -2], ['C', -1.5, -4.5, 2, -4.5, 2, -2], ['C', 2, -0.5, 0.5, 0, 0.5, 1.5]],
  };
  function osStatus(s) {
    if (typeof s !== 'string') return 'IDLE';
    const u = s.trim().toUpperCase();
    if (u === 'LIVE') return 'LISTEN';
    return OS_ST.includes(u) ? u : 'IDLE';
  }
  const ease = {
    out: (x) => 1 - Math.pow(1 - Math.max(0, Math.min(1, x)), 3),
    io: (x) => 0.5 - 0.5 * Math.cos(Math.PI * Math.max(0, Math.min(1, x))),
  };
  const lerp = (a, b, k) => a + (b - a) * k;
  const lv = (v) => '#00' + Math.round(Math.max(0, Math.min(255, v))).toString(16).padStart(2, '0') + '00';

  // ---------- 工具 ----------
  function greenify(c, def) {
    if (typeof c !== 'string') return def;
    const m = c.trim().match(/^#?([0-9a-f]{6}|[0-9a-f]{8})$/i);
    if (!m) return def;
    let h = m[1];
    if (h.length === 8) h = h.slice(2); // 安卓 #AARRGGBB
    const v = Math.max(parseInt(h.slice(0, 2), 16), parseInt(h.slice(2, 4), 16), parseInt(h.slice(4, 6), 16));
    return '#00' + v.toString(16).padStart(2, '0') + '00';
  }
  const font = (f, bold, mono) => (bold ? 'bold ' : '') + f + 'px ' + (mono ? MONO : CJK);
  const baseline = (top, h, f) => top + Math.round(h / 2 + f * 0.36);
  const clamp = (v, a, b) => Math.max(a, Math.min(b, v));
  const cps = (s) => Array.from(s == null ? '' : String(s));
  const num = (v, d) => (typeof v === 'number' && isFinite(v) ? v : d);
  const arr = (v) => (Array.isArray(v) ? v.filter((x) => typeof x === 'string') : []);
  const deg = (d) => (d * Math.PI) / 180;

  // §0.2 超宽：先横压到 0.85，仍超宽截断加「…」
  function fit(ctx, s, maxW) {
    const w = ctx.measureText(s).width;
    if (w <= maxW) return { s, sx: 1, w };
    if (w * 0.85 <= maxW) return { s, sx: maxW / w, w: maxW };
    const ch = cps(s);
    while (ch.length && ctx.measureText(ch.join('') + '…').width * 0.85 > maxW) ch.pop();
    const s2 = ch.join('') + '…';
    const w2 = ctx.measureText(s2).width;
    return { s: s2, sx: Math.min(1, maxW / w2), w: Math.min(w2, maxW) };
  }

  // 画一行（可带 dim 前缀），返回 {x, w}
  function text(ctx, s, x, top, h, f, color, maxW, o) {
    o = o || {};
    ctx.font = font(f, o.bold, o.mono);
    const ft = fit(ctx, s, maxW);
    let x0 = x;
    if (o.align === 'right') x0 = x - ft.w;
    else if (o.align === 'center') x0 = x - ft.w / 2;
    const b = baseline(top, h, f);
    ctx.save();
    ctx.translate(x0, b);
    ctx.scale(ft.sx, 1);
    const dimN = o.dimN || 0;
    if (dimN > 0) {
      const ch = cps(ft.s);
      const d = ch.slice(0, dimN).join(''), r = ch.slice(dimN).join('');
      ctx.fillStyle = o.dim || C.DIM;
      ctx.fillText(d, 0, 0);
      ctx.fillStyle = color;
      ctx.fillText(r, ctx.measureText(d).width, 0);
    } else {
      ctx.fillStyle = color;
      ctx.fillText(ft.s, 0, 0);
    }
    ctx.restore();
    return { x: x0, w: ft.w };
  }

  // 等宽逐字加字距（品牌字）
  function spaced(ctx, s, cx, top, h, f, color, gap) {
    ctx.font = font(f, false, true);
    const ch = cps(s);
    const ws = ch.map((c) => ctx.measureText(c).width);
    const total = ws.reduce((a, b) => a + b, 0) + gap * (ch.length - 1);
    let x = cx - total / 2;
    const b = baseline(top, h, f);
    ctx.fillStyle = color;
    ch.forEach((c, i) => { ctx.fillText(c, x, b); x += ws[i] + gap; });
    return { x: cx - total / 2, w: total };
  }

  // 带字间距的一行（§7.0）：逐字画，colorAt(i) 给第 i 个字的颜色（null = 不画该字），返回 {x, w, n}
  function lsFit(ctx, s, ls, maxW) { // 调用前已设好 ctx.font
    let ch = cps(s);
    const width = (arr2) => arr2.reduce((a, c) => a + ctx.measureText(c).width, 0) + ls * Math.max(0, arr2.length - 1);
    let w = width(ch), sx = 1;
    if (w > maxW) {
      if (w * 0.85 <= maxW) sx = maxW / w;
      else {
        while (ch.length && width(ch.concat('…')) * 0.85 > maxW) ch.pop();
        ch = ch.concat('…'); w = width(ch); sx = Math.min(1, maxW / w);
      }
    }
    return { ch, w, sx };
  }
  function lsText(ctx, s, x, top, h, f, ls, colorAt, maxW, o) {
    o = o || {};
    ctx.font = font(f, o.bold, o.mono);
    const { ch, w, sx } = lsFit(ctx, s, ls, maxW);
    const tw = w * sx;
    let x0 = x;
    if (o.align === 'right') x0 = x - tw; else if (o.align === 'center') x0 = x - tw / 2;
    const b = baseline(top, h, f);
    ctx.save(); ctx.translate(x0, b); ctx.scale(sx, 1);
    let cx = 0;
    ch.forEach((c, i) => {
      const col = typeof colorAt === 'function' ? colorAt(i) : colorAt;
      if (col) { ctx.fillStyle = col; ctx.fillText(c, cx, 0); }
      cx += ctx.measureText(c).width + ls;
    });
    ctx.restore();
    return { x: x0, w: tw, n: ch.length };
  }

  function line(ctx, x1, y1, x2, y2, color, lw) {
    ctx.strokeStyle = color; ctx.lineWidth = lw || 1;
    ctx.beginPath(); ctx.moveTo(x1, y1); ctx.lineTo(x2, y2); ctx.stroke();
  }

  // 矢量路径（§7.8 图标）：cmds 相对 (cx, cy)
  function pathOf(ctx, cmds, cx, cy) {
    ctx.beginPath();
    for (const c of cmds) {
      if (c[0] === 'M') ctx.moveTo(cx + c[1], cy + c[2]);
      else if (c[0] === 'Q') ctx.quadraticCurveTo(cx + c[1], cy + c[2], cx + c[3], cy + c[4]);
      else if (c[0] === 'C') ctx.bezierCurveTo(cx + c[1], cy + c[2], cx + c[3], cy + c[4], cx + c[5], cy + c[6]);
      else if (c[0] === 'Z') ctx.closePath();
    }
  }

  // ---------- 视图：roll / 老写法 → 统一结构 ----------
  function view(st) {
    const r = st.roll, lg = st.legacy;
    if (r && typeof r === 'object') {
      return {
        lines: arr(r.lines), cur: Math.max(0, num(r.cur, 0) | 0), done: num(r.done, -1) | 0,
        maxLines: clamp(num(r.max_lines, 4) | 0, 1, 8), sizeSp: num(r.size_sp, null),
        color: greenify(r.color, C.G100), dim: greenify(r.dim_color, C.DIM),
        note: arr(r.note).slice(0, 2), noteTag: ['read', 'next', 'guess'].includes(r.note_tag) ? r.note_tag : 'read',
        noteColor: greenify(r.note_color, C.G45), noteSp: num(r.note_size_sp, null),
        deep: typeof r.deep === 'string' ? [r.deep].filter(Boolean) : [], deepMark: true,
      };
    }
    if (lg && typeof lg === 'object') {
      const v = { lines: [], cur: 0, done: -1, maxLines: 4, sizeSp: null, color: greenify(lg.color, C.G100), dim: C.DIM,
        note: [], noteTag: 'read', noteColor: C.G45, noteSp: null, deep: [], deepMark: true };
      const sz = typeof lg.size === 'string' ? parseFloat(lg.size) : num(lg.size, NaN);
      if (isFinite(sz)) v.sizeSp = sz;
      const rows = []
        .concat(typeof lg.text === 'string' ? lg.text.split('\n') : [])
        .concat(typeof lg.fast === 'string' ? lg.fast.split('\n') : []);
      for (const row of rows) {
        if (row.startsWith('◇')) { if (v.note.length < 2) v.note.push(row.slice(1).trim()); }
        else if (row.startsWith('◆')) v.deep.push(row.slice(1).trim());
        else if (row.trim() && v.lines.length < 6) v.lines.push(row);
      }
      if (typeof lg.slow === 'string' && lg.slow.trim()) {
        v.deep = lg.slow.split('\n').filter((s) => s.trim()).slice(0, 2);
        v.deepMark = false;
      }
      v.maxLines = clamp(v.lines.length, 4, 6);
      return v;
    }
    return null;
  }

  // ---------- 主类 ----------
  class Hud {
    constructor(opts) {
      this.settle = !!(opts && opts.settle);
      this.s = { roll: null, legacy: null, hud: {} };
      this.lastMsg = -1e12;
      this.gv = null; this.gt = 0;
      this.rails = { L: [], R: [] }; this.railShift = { L: 0, R: 0 }; this.railStart = -1e12;
      this.tagFlash = {};
      this.capKey = ''; this.capStart = -1e12;
      this.linesKey = ''; this.linesChange = -1e12;
      this.prevCur = 0; this.scrollStart = -1e12; this.scrollOld = null;
      this.bootStart = -1e12;
      this.boxes = [];
      this.dirty = true;
      // os（§7）
      this.teleOn = !!(opts && opts.tele);
      this.mkPrev = null; this.mkAt = -1e12;          // orb 交叉淡化
      this.orbFrom = null; this.orbTo = null; this.orbAt = -1e12;
      this.seeKey = ''; this.seeAt = -1e12;
      this.voiceOff = -1e12; this.orbTick = -1;
      this.thinkAt = null;                            // 进入 THINK/DEEP/STALL 的时刻（§7.4）
      this.cap = { lines: [], times: [], para: -1e12 }; // 流式字幕：每行每字的出现时刻（§7.5）
      this.eyeAt = -1e12;                             // 最近一次收到 sense.eye=true 的时刻（§7.8）
      this.sns = { eye: { on: false, at: -1e12 }, ear: { on: false, at: -1e12 } };
      this.minuteKey = -1; this.batTick = -1; this.secKey = -1;
    }

    // 收消息（server 推来的事件），只更新状态与动画起点
    apply(ev, now) {
      if (!ev || !ev.state) return;
      const prev = this.s, next = ev.state;
      const nh = next.hud || {};
      this.lastMsg = now;
      // 答案线：文字变化 / cur +1 滚动过渡（§1.4）
      const pv = view(prev), nv = view(next);
      const key = nv ? nv.lines.join('\n') : '';
      if (key !== this.linesKey) { this.linesKey = key; this.linesChange = this.settle ? -1e12 : now; }
      if (pv && nv && nv.cur === pv.cur + 1 && pv.lines[pv.cur] === nv.lines[pv.cur] && !this.settle) {
        this.scrollStart = now; this.scrollOld = pv.lines[pv.cur];
      }
      // 仪表（§1.5）
      if (nh.gauge && typeof nh.gauge === 'object') {
        this.gt = clamp(num(nh.gauge.pct, 0), 0, 100);
        if (this.gv == null) this.gv = this.settle ? this.gt : 0;
        if (this.settle) this.gv = this.gt;
      } else this.gv = null;
      // 标签闪亮（§1.7）
      const pt = arr((prev.hud || {}).tags), nt = arr(nh.tags);
      if (!this.settle) for (const t of nt) if (!pt.includes(t)) this.tagFlash[t] = now;
      // 字幕打字机（§1.8）
      const ck = arr(nh.caption).join('\n');
      if (ck !== this.capKey) { this.capKey = ck; this.capStart = this.settle ? -1e12 : now; }
      // 数据轨（§1.11）：本条消息里带了 tele 才进条目；快照首次带 tele 也进
      const msgTele = ev.raw && ev.raw.body && ev.raw.body.hud && ev.raw.body.hud.tele;
      if (msgTele && typeof msgTele === 'object') this.pushTele(msgTele, now);
      else if (ev.kind === 'snapshot' && nh.tele && !this.rails.L.length && !this.rails.R.length) {
        this.pushTele(nh.tele, now); this.railStart = -1e12;
      }
      // os：orb 状态 / 想了几秒 / 流式字幕 / 感知图标 / see（§7.3 §7.4 §7.5 §7.8）
      const ph = prev.hud || {};
      const pst = osStatus(ph.status), nst = osStatus(nh.status);
      if (pst !== nst || ev.kind === 'snapshot') {
        if (pst !== nst) { this.mkPrev = pst; this.mkAt = this.settle ? -1e12 : now; }
        if (pst === 'VOICE' && nst !== 'VOICE') this.voiceOff = now;
        if (OS_WAIT.includes(nst)) { if (!OS_WAIT.includes(pst) || this.thinkAt == null) this.thinkAt = now; }
        else this.thinkAt = null;
      }
      this.capUpdate(arr(nh.caption).slice(-6), now);
      const ns = nh.sense && typeof nh.sense === 'object' ? nh.sense : {};
      const msgSense = ev.raw && ev.raw.body && ev.raw.body.hud && ev.raw.body.hud.sense;
      if ((msgSense && msgSense.eye === true) || (ev.kind === 'snapshot' && ns.eye === true)) this.eyeAt = now;
      const sk = typeof nh.see === 'string' ? nh.see : '';
      if (sk !== this.seeKey) { this.seeKey = sk; this.seeAt = this.settle ? now - 2000 : now; }
      // 开机（§1.13 / §7.10）
      if (ev.boot && (nh.skin === 'term' || nh.skin === 'os')) {
        this.bootStart = this.settle ? now - (nh.skin === 'os' ? 700 : 900) : now;
        if (nh.skin === 'os' && !this.settle) { this.mkPrev = null; this.mkAt = now + 1250; }
      }
      this.s = { roll: next.roll || null, legacy: next.legacy || null, hud: nh };
      this.senseStep(now);
      this.dirty = true;
    }

    pushTele(t, now) {
      const L = [], R = [];
      const ms = (k, p) => { if (typeof t[k] === 'number') L.push({ s: p + Math.round(t[k]), bar: clamp(t[k] / 1000 * 24, 0, 24) }); };
      ms('asr_ms', 'A'); ms('llm_ms', 'L');
      if (typeof t.tok === 'number') R.push({ s: 'T' + (t.tok >= 10000 ? Math.floor(t.tok / 1000) + 'k' : Math.round(t.tok)) });
      if (typeof t.model === 'string' && t.model) R.push({ s: cps(t.model).slice(0, 5).join('').toUpperCase() });
      let side = 0;
      for (const k of Object.keys(t)) {
        if (['asr_ms', 'llm_ms', 'tok', 'model'].includes(k) || typeof t[k] !== 'number') continue;
        (side++ % 2 ? R : L).push({ s: k[0].toUpperCase() + Math.round(t[k]), bar: /ms$/.test(k) ? clamp(t[k] / 1000 * 24, 0, 24) : null });
      }
      for (const [side2, add] of [['L', L], ['R', R]]) {
        if (!add.length) continue;
        this.rails[side2] = this.rails[side2].concat(add).slice(-T.RAIL_MAX);
        this.railShift[side2] = add.length * T.RAIL_ROW;
      }
      this.railStart = this.settle ? -1e12 : now;
    }

    skin() { const s = (this.s.hud || {}).skin; return s === 'term' || s === 'os' || SKINS[s] ? s : 'plain'; }
    quiet(now) { return now - this.lastMsg > 20000; }
    animT(now) { return this.quiet(now) ? this.lastMsg + 20000 : now; }
    booting(now) {
      const sk = this.skin();
      return (sk === 'term' && now - this.bootStart < 1500) || (sk === 'os' && now - this.bootStart < 1250);
    }

    // ---- os 时间线（§7.4 §7.5 §7.8） ----
    seeLevel(now) {
      const t = now - this.seeAt;
      if (t < 0) return 0;
      if (t < 400) return LV.G45 * ease.io(t / 400);
      if (t < 6400) return LV.G45;
      if (t < 7200) return lerp(LV.G45, LV.G20, ease.io((t - 6400) / 800));
      return LV.G20;
    }

    // §7.5 流式字幕：新数组是旧数组（去掉开头 k 行后）的延长 → 已出现的字保留时刻，只给新字排时刻；否则整段重来
    capUpdate(lines, now) {
      const c = this.cap, old = c.lines;
      if (old.join('\n') === lines.join('\n')) return;
      const S = this.settle ? -1e12 : null;
      let shift = -1;
      if (old.length && lines.length) {
        for (let k = 0; k < old.length; k++) {
          const o = old.slice(k);
          if (o.length > lines.length) continue;
          let ok = true;
          for (let j = 0; j < o.length && ok; j++) {
            ok = j < o.length - 1 ? o[j] === lines[j] : lines[j].startsWith(o[j]);
          }
          if (ok) { shift = k; break; }
        }
      }
      const times = [];
      let last = -1e12;
      if (shift >= 0) {
        for (let j = 0; j < lines.length; j++) {
          const ot = c.times[j + shift] || [], n = cps(lines[j]).length, t = [];
          for (let i = 0; i < n; i++) {
            if (i < ot.length && j + shift < old.length) { t.push(ot[i]); last = Math.max(last, ot[i]); }
            else { const ti = S != null ? S : Math.max(now, last + O.CAP_STEP); t.push(ti); last = ti; }
          }
          times.push(t);
        }
      } else {
        c.para = S != null ? S : now;
        let ti = c.para;
        for (const s of lines) {
          const t = [];
          for (let i = 0, n = cps(s).length; i < n; i++) { t.push(ti); last = ti; if (S == null) ti += O.CAP_STEP; }
          times.push(t);
        }
      }
      c.lines = lines.slice(); c.times = times; c.last = last;
    }
    // 当前可见：最新「已开始出现」的行号 n 与它的开始时刻
    capNewest(now) {
      const c = this.cap;
      let n = -1;
      for (let j = 0; j < c.lines.length; j++) if (c.times[j].length && c.times[j][0] <= now) n = j;
      return n;
    }
    capTimes(now) {
      const c = this.cap, n = this.capNewest(now);
      const vis = c.lines.slice(Math.max(0, n - 2), n + 1);
      const N = Math.max(1, vis.reduce((a, s) => a + cps(s).length, 0));
      const R = (c.last == null ? c.para : c.last) + 640;
      const hold = clamp(1800 + 110 * N, 3500, 7000);
      const st = osStatus((this.s.hud || {}).status);
      const voff = st === 'VOICE' ? Infinity : this.voiceOff > c.para ? Math.max(R, this.voiceOff) : R;
      return { R, F: Math.min(voff + hold, R + 15000) };
    }
    capShowing(now) {
      if (!this.cap.lines.length) return false;
      if (this.settle || this.cap.para < -1e11) return true;
      return this.capNewest(now) >= 0 && now < this.capTimes(now).F + 900;
    }
    // 单字亮度：出现曲线（G100 → G85）
    appear(t0, now) {
      if (this.settle || t0 < -1e11) return LV.G85;
      const u = now - t0;
      if (u < 0) return 0;
      return u < 240 ? LV.G100 * ease.out(u / 240) : u < 640 ? lerp(LV.G100, LV.G85, ease.io((u - 240) / 400)) : LV.G85;
    }

    // §7.8 感知图标：亮 / 灭与切换时刻（眼睛 8 s 没刷新自动灭）
    senseOn(key, now) {
      const s = (this.s.hud || {}).sense;
      if (!s || typeof s !== 'object' || s[key] !== true) return false;
      return key === 'eye' ? this.settle || now - this.eyeAt < 8000 : true;
    }
    senseStep(now) {
      let d = false;
      for (const k of ['eye', 'ear']) {
        const on = this.senseOn(k, now), o = this.sns[k];
        if (on !== o.on) {
          o.on = on;
          o.at = this.settle ? -1e12 : (!on && k === 'eye' && now - this.eyeAt >= 8000 && now - this.eyeAt < 8200 ? this.eyeAt + 8000 : now);
          d = true;
        }
      }
      return d;
    }
    senseA(k, now) {
      const o = this.sns[k], t = now - o.at;
      return o.on ? ease.io(t / 150) : 1 - ease.io(t / 250);
    }

    osDirty(now) {
      const h = this.s.hud || {};
      let d = false;
      const st = osStatus(h.status);
      if (!this.quiet(now) && OS_IV[st]) {
        const k = Math.floor(now / OS_IV[st]);
        if (k !== this.orbTick) { this.orbTick = k; d = true; }
      }
      if (now - this.mkAt < 400 && now - this.mkAt > -150) d = true;
      if (now - this.orbAt < 500) d = true;
      if (now - this.seeAt < 7300) d = true;
      // 想了几秒：每秒变一次（静默态也走，§7.4）
      if (this.thinkAt != null && OS_WAIT.includes(st)) {
        const sk = Math.floor((now - this.thinkAt) / 1000);
        if (sk !== this.secKey) { this.secKey = sk; d = true; }
      }
      // 时钟：分钟变了才重画
      const mk = Math.floor(Date.now() / 60000);
      if (mk !== this.minuteKey) { this.minuteKey = mk; d = true; }
      // 低电量闪（≤10%）
      if (typeof h.bat === 'number' && h.bat <= 10 && !this.quiet(now)) {
        const bk = Math.floor(now / 500);
        if (bk !== this.batTick) { this.batTick = bk; d = true; }
      }
      if (this.senseStep(now)) d = true;
      for (const k of ['eye', 'ear']) if (now - this.sns[k].at < 300) d = true;
      if (this.cap.lines.length && !this.settle) {
        const n = this.capNewest(now);
        const { R, F } = this.capTimes(now);
        const st0 = n >= 0 ? this.cap.times[n][0] : -1e12;
        if (now < R + 100 || now - st0 < 400 || (now > F - 150 && now < F + 1000)) d = true;
      }
      const radar = Array.isArray(h.radar) ? h.radar : [];
      if (!this.quiet(now) && radar.some((p) => p && p.spk)) d = true;
      return d;
    }

    // 每拍（100 ms）推进缓动；返回这一拍要不要重画（§0.3）
    step(now) {
      let d = this.dirty;
      if (this.gv != null && Math.abs(this.gt - this.gv) >= 0.5) {
        this.gv += (this.gt - this.gv) * 0.35;
        if (Math.abs(this.gt - this.gv) < 0.5) this.gv = this.gt;
        d = true;
      }
      if (this.booting(now) || now - this.bootStart < 1600) d = true;
      if (now - this.railStart < 600) d = true;
      if (Object.values(this.tagFlash).some((t) => now - t < 900)) d = true;
      if (now - this.capStart < 100 * (cps(this.capKey).length / 3 + 2)) d = true;
      if (now - this.linesChange < 2100) d = true;
      if (now - this.scrollStart < 400) d = true;
      if (SKINS[this.skin()]) d = true;                          // 外挂皮肤自己管动画，每拍都重画
      if (this.skin() === 'term' && !this.quiet(now)) d = true; // 扫描线 / 雷达扫线 / LIVE 圆点
      if (this.gv != null && this.gt >= 70 && this.skin() === 'term') d = true;
      if (this.skin() === 'os' && this.osDirty(now)) d = true;
      const sec = Math.floor(Date.now() / 1000);
      if (sec !== this.lastSec) { this.lastSec = sec; if (this.skin() === 'term') d = true; }
      this.dirty = false;
      return d;
    }

    box(n, x, y, w, h) { this.boxes.push({ n, x: Math.round(x), y: Math.round(y), w: Math.round(w), h: Math.round(h) }); }

    render(ctx, now) {
      this.boxes = [];
      ctx.save();
      ctx.fillStyle = C.BLACK;
      ctx.fillRect(0, 0, W, H);
      ctx.beginPath(); ctx.rect(0, 0, W, H); ctx.clip();
      const sk = this.skin();
      if (SKINS[sk]) SKINS[sk].draw(ctx, now, this); else if (sk === 'term') this.renderTerm(ctx, now); else if (sk === 'os') this.renderOs(ctx, now); else this.renderPlain(ctx, now);
      ctx.restore();
    }

    // ================= term =================
    renderTerm(ctx, now) {
      const h = this.s.hud || {}, v = view(this.s), at = this.animT(now);
      const boot = this.booting(now), bt = now - this.bootStart;
      const hasGauge = this.gv != null && !boot;

      // §1.12 扫描线（最底层）
      if (!boot) {
        const sy = T.RAIL_TOP + Math.floor(((at % 6000) / 6000) * (T.RAIL_BOT - T.RAIL_TOP));
        line(ctx, T.X0, sy + 0.5, T.X1, sy + 0.5, C.G12, 1);
      }
      // 四角括号（开机时生长）
      const arm = boot ? clamp(bt / 300, 0, 1) * 18 : 18;
      if (arm > 0) {
        ctx.strokeStyle = C.G30; ctx.lineWidth = 2; ctx.beginPath();
        for (const [x, y, sx, sy] of [[2, 2, 1, 1], [478, 2, -1, 1], [2, 378, 1, -1], [478, 378, -1, -1]]) {
          ctx.moveTo(x + sx * arm, y); ctx.lineTo(x, y); ctx.lineTo(x, y + sy * arm);
        }
        ctx.stroke();
      }
      // §1.2 顶栏
      let modeR = 0;
      if (typeof h.mode === 'string' && h.mode) {
        ctx.fillStyle = C.G85; ctx.fillRect(14, 9, 4, 12);
        const r = text(ctx, h.mode, 24, 6, 18, 14, C.G85, 150, { bold: true });
        modeR = r.x + r.w; this.box('mode', 14, 6, modeR - 14, 18);
      }
      if (modeR <= 196) { const r = spaced(ctx, '·LATTICE·', 240, 6, 18, 9, C.G30, 2); this.box('brand', r.x, 6, r.w, 18); }
      const d = new Date();
      const clk = [d.getHours(), d.getMinutes(), d.getSeconds()].map((n) => String(n).padStart(2, '0')).join(':');
      const cr = text(ctx, clk, 466, 6, 18, 12, C.G55, 80, { mono: true, align: 'right' });
      let topL = cr.x;
      if (typeof h.status === 'string' && h.status) {
        const sr = text(ctx, h.status, cr.x - 10, 6, 18, 12, C.G70, 90, { mono: true, bold: true, align: 'right' });
        const dx = sr.x - 8;
        if (h.status === 'LIVE') {
          if (Math.floor(at / 500) % 2 === 0) { ctx.fillStyle = C.G100; ctx.beginPath(); ctx.arc(dx, 15, 3, 0, 7); ctx.fill(); }
        } else if (h.status === 'THINK') {
          ctx.strokeStyle = C.G55; ctx.lineWidth = 1; ctx.beginPath(); ctx.arc(dx, 15, 3, 0, 7); ctx.stroke();
        } else { ctx.fillStyle = C.G55; ctx.beginPath(); ctx.arc(dx, 15, 3, 0, 7); ctx.fill(); }
        topL = dx - 4;
      }
      this.box('status', topL, 6, 466 - topL, 18);
      // 分隔线（开机时擦出）
      const dx1 = boot ? 14 + clamp(bt / 300, 0, 1) * 452 : 466;
      line(ctx, 14, 28.5, dx1, 28.5, C.G20, 1);
      for (let x = 14; x <= dx1; x += 32) line(ctx, x + 0.5, 28, x + 0.5, 31, C.G20, 1);

      // §1.11 数据轨
      line(ctx, 34.5, T.RAIL_TOP, 34.5, T.RAIL_BOT, C.G20, 1);
      line(ctx, 446.5, T.RAIL_TOP, 446.5, T.RAIL_BOT, C.G20, 1);
      this.drawRail(ctx, now, 'L');
      this.drawRail(ctx, now, 'R');

      if (boot) { this.drawBoot(ctx, bt, h); return; }

      if (hasGauge) this.drawGauge(ctx, at, h.gauge);
      const radar = Array.isArray(h.radar) ? h.radar.filter((p) => p && typeof p === 'object') : [];
      if (radar.length) this.drawRadar(ctx, at, radar);

      const xr = hasGauge ? T.X1N : T.X1;
      // §1.3 策略线
      if (v && v.note.length) {
        const nf = clamp(v.noteSp || 15, 12, 16);
        ctx.fillStyle = C.G30; ctx.fillRect(40, 36, 2, 38);
        v.note.forEach((s, j) => {
          const top = T.NOTE_TOP + j * T.NOTE_H, cy = top + T.NOTE_H / 2;
          this.marker(ctx, v.noteTag, 50, cy);
          const r = text(ctx, s, 60, top, T.NOTE_H, nf, v.noteColor, xr - 60);
          this.box('note' + j, 40, top, r.x + r.w - 40, T.NOTE_H);
        });
      }
      // §1.7 标签
      const tags = arr(h.tags).slice(0, 3);
      if (tags.length) {
        ctx.font = font(11);
        let x = 40;
        const ws = tags.map((t) => ctx.measureText(t).width + 12);
        let n = tags.length;
        while (n > 0 && 40 + ws.slice(0, n).reduce((a, b) => a + b, 0) + 6 * (n - 1) > xr) n--;
        for (let i = 0; i < n; i++) {
          const fl = now - (this.tagFlash[tags[i]] || -1e12) < 800;
          ctx.strokeStyle = fl ? C.G100 : C.G30; ctx.lineWidth = 1;
          ctx.strokeRect(x + 0.5, 81.5, ws[i] - 1, 15);
          text(ctx, tags[i], x + 6, 81, 16, 11, fl ? C.G100 : C.G55, ws[i] - 12);
          x += ws[i] + 6;
        }
        if (n) this.box('tags', 40, 81, x - 6 - 40, 16);
      }
      // §1.4 答案线
      let f = 0, p = 0, ml = 4;
      if (v) {
        ml = v.maxLines;
        f = Math.min(v.sizeSp || 24, Math.floor((T.X1 - T.X0) / 20));
        p = Math.min(Math.round(f * 1.35), Math.floor(154 / ml));
        if (p < Math.round(f * 1.2)) f = Math.floor(p / 1.2);
        if (v.lines.length) this.drawLines(ctx, now, v, T.X0, T.X1, T.A0, f, p, true);
        // §1.6 deep
        if (v.deep.length) {
          const D0 = Math.min(T.A0 + ml * p + 6, T.DEEP_MAX);
          ctx.setLineDash([4, 4]); line(ctx, 40, D0 - 1.5, 440, D0 - 1.5, C.G20, 1); ctx.setLineDash([]);
          let bottom = D0;
          v.deep.forEach((s, k) => {
            const top = D0 + k * 22;
            if (top + 22 > 288) return;
            let x = 40;
            if (v.deepMark && k === 0) { this.diamond(ctx, 45, top + 11, 4.5, true, C.G70); x = 56; }
            text(ctx, s, x, top, 22, 16, C.G70, T.X1 - x);
            bottom = top + 22;
          });
          this.box('deep', 40, D0 - 2, 400, bottom - D0 + 2);
        }
      }
      // §1.8 字幕（无答案线时）
      const cap = arr(h.caption).slice(-2);
      if (cap.length && !(v && v.lines.length)) {
        let left = this.settle ? 1e9 : Math.floor((now - this.capStart) / 100) * 3;
        cap.forEach((s, j) => {
          const ch = cps(s), k = clamp(left, 0, ch.length);
          left -= ch.length;
          if (k <= 0) return;
          const top = T.CAP_TOP + j * T.CAP_H;
          const r = text(ctx, ch.slice(0, k).join(''), 40, top, T.CAP_H, 20, C.G85, 400, { bold: true });
          this.box('caption' + j, 40, top, r.w, T.CAP_H);
        });
      }
      // §1.9 see
      if (typeof h.see === 'string' && h.see) {
        const cy = T.SEE_TOP + 10;
        ctx.strokeStyle = C.G55; ctx.lineWidth = 1.2;
        ctx.beginPath(); ctx.ellipse(46, cy, 6, 3.5, 0, 0, 7); ctx.stroke();
        ctx.fillStyle = C.G55; ctx.beginPath(); ctx.arc(46, cy, 2, 0, 7); ctx.fill();
        const a = text(ctx, '看见', 56, T.SEE_TOP, T.SEE_H, 12, C.G45, 40);
        const lx = a.x + a.w + 6;
        line(ctx, lx + 0.5, 326, lx + 0.5, 338, C.G30, 1);
        const r = text(ctx, h.see, lx + 6, T.SEE_TOP, T.SEE_H, 13, C.G70, 340 - lx - 6);
        this.box('see', 40, T.SEE_TOP, r.x + r.w - 40, T.SEE_H);
      }
    }

    drawLines(ctx, now, v, X0, X1, A0, f, p, anim, os) {
      const win = v.lines.slice(v.cur, v.cur + v.maxLines);
      const k = anim ? clamp(Math.floor((now - this.scrollStart) / 100), 0, 3) : 3;
      const off = k < 3 ? Math.round(p * (1 - (os ? ease.out(k / 3) : k / 3))) : 0;
      ctx.save();
      ctx.beginPath(); ctx.rect(0, A0 - 2, W, v.maxLines * p + 2); ctx.clip();
      if (off && this.scrollOld != null) {
        text(ctx, this.scrollOld, X0, A0 - p + off, p, f, v.dim, X1 - X0, { bold: true });
      }
      let lastEnd = null;
      win.forEach((s, i) => {
        const top = A0 + i * p + off;
        const r = text(ctx, s, X0, top, p, f, v.color, X1 - X0, { bold: true, dimN: i === 0 && v.done > 0 ? v.done : 0, dim: v.dim });
        if (s) lastEnd = { x: r.x + r.w, top };
        if (!off) this.box('line' + i, X0, A0 + i * p, r.w, p);
      });
      ctx.restore();
      // 流式光标（os：不闪的细竖条 §7.6）
      if (os) {
        if (lastEnd && v.done < 0 && now - this.linesChange < 2000) {
          const ch = Math.round(f * 0.9), b = baseline(lastEnd.top, p, f), x = Math.round(lastEnd.x + 3);
          if (x + 2 <= X1) { ctx.fillStyle = C.G70; ctx.fillRect(x, b + 2 - ch, 2, ch); }
        }
        return lastEnd;
      }
      if (lastEnd && v.done < 0 && now - this.linesChange < 2000 && Math.floor(now / 250) % 2 === 0) {
        const cw = Math.round(f * 0.45), ch = Math.round(f * 0.9), b = baseline(lastEnd.top, p, f);
        if (lastEnd.x + 2 + cw <= X1) { ctx.fillStyle = C.G100; ctx.fillRect(Math.round(lastEnd.x + 2), b + 2 - ch, cw, ch); }
      }
    }

    marker(ctx, tag, cx, cy) {
      ctx.strokeStyle = C.G55; ctx.fillStyle = C.G55; ctx.lineWidth = 1.5;
      if (tag === 'next') {
        ctx.beginPath(); ctx.moveTo(cx - 3.5, cy - 4); ctx.lineTo(cx + 3.5, cy); ctx.lineTo(cx - 3.5, cy + 4); ctx.closePath(); ctx.fill();
      } else if (tag === 'guess') {
        ctx.beginPath(); ctx.arc(cx, cy, 4, 0, 7); ctx.stroke();
        ctx.beginPath(); ctx.arc(cx, cy, 1.5, 0, 7); ctx.fill();
      } else this.diamond(ctx, cx, cy, 4, false, C.G55);
    }

    diamond(ctx, cx, cy, r, fill, color) {
      ctx.beginPath(); ctx.moveTo(cx, cy - r); ctx.lineTo(cx + r, cy); ctx.lineTo(cx, cy + r); ctx.lineTo(cx - r, cy); ctx.closePath();
      if (fill) { ctx.fillStyle = color; ctx.fill(); } else { ctx.strokeStyle = color; ctx.lineWidth = 1.5; ctx.stroke(); }
    }

    drawGauge(ctx, at, g) {
      const G = T.GAUGE, pct = this.gv;
      ctx.lineCap = 'butt';
      ctx.strokeStyle = C.G20; ctx.lineWidth = 3; ctx.beginPath(); ctx.arc(G.cx, G.cy, G.r, deg(150), deg(390)); ctx.stroke();
      if (pct > 0) { ctx.strokeStyle = C.G70; ctx.beginPath(); ctx.arc(G.cx, G.cy, G.r, deg(150), deg(150 + 240 * pct / 100)); ctx.stroke(); }
      for (let i = 0; i <= 10; i++) {
        const a = deg(150 + 24 * i);
        line(ctx, G.cx + Math.cos(a) * (G.r + 3), G.cy + Math.sin(a) * (G.r + 3), G.cx + Math.cos(a) * (G.r + 6), G.cy + Math.sin(a) * (G.r + 6), C.G30, 1);
      }
      const hi = this.gt >= 70 && Math.floor(at / 250) % 2 === 1;
      ctx.font = font(20, true, true);
      const ns = String(Math.round(pct)), nw = ctx.measureText(ns).width;
      ctx.fillStyle = hi ? C.G55 : C.G100; ctx.fillText(ns, G.cx - nw / 2, 81);
      ctx.font = font(9, false, true); ctx.fillStyle = C.G55; ctx.fillText('%', G.cx + nw / 2 + 1, 81);
      if (typeof g.label === 'string' && g.label) text(ctx, g.label, G.cx, 92, 16, 11, C.G55, 90, { align: 'center' });
      if (g.demo) {
        ctx.strokeStyle = C.G30; ctx.lineWidth = 1; ctx.strokeRect(414.5, 34.5, 25, 9);
        ctx.font = font(8, false, true); ctx.fillStyle = C.G55;
        const dw = ctx.measureText('DEMO').width; ctx.fillText('DEMO', 427 - dw / 2, 41.5);
      }
      this.box('gauge', G.x, G.y, G.w, G.h);
    }

    drawRadar(ctx, at, pts) {
      const R = T.RADAR;
      ctx.strokeStyle = C.G20; ctx.lineWidth = 1;
      for (const r of [16, 32, 48]) { ctx.beginPath(); ctx.arc(R.ox, R.oy, r, deg(210), deg(330)); ctx.stroke(); }
      for (const a of [210, 330]) line(ctx, R.ox, R.oy, R.ox + Math.cos(deg(a)) * R.R, R.oy + Math.sin(deg(a)) * R.R, C.G20, 1);
      ctx.fillStyle = C.G55; ctx.beginPath(); ctx.moveTo(R.ox, R.oy - 5); ctx.lineTo(R.ox + 3, R.oy); ctx.lineTo(R.ox - 3, R.oy); ctx.closePath(); ctx.fill();
      const sw = deg(270 + 60 * Math.sin((2 * Math.PI * at) / 3000));
      line(ctx, R.ox, R.oy, R.ox + Math.cos(sw) * R.R, R.oy + Math.sin(sw) * R.R, C.G30, 1);
      const ph = (at % 500) / 500;
      for (const p of pts.slice(0, 8)) {
        const a = deg(270 + clamp(num(p.x, 0), -1, 1) * 60), dist = Math.max(6, clamp(num(p.d, 0.5), 0, 1) * R.R);
        const x = R.ox + Math.cos(a) * dist, y = R.oy + Math.sin(a) * dist;
        ctx.fillStyle = p.spk ? C.G100 : C.G70; ctx.beginPath(); ctx.arc(x, y, 3, 0, 7); ctx.fill();
        if (p.spk) { ctx.strokeStyle = C.G45; ctx.lineWidth = 1; ctx.beginPath(); ctx.arc(x, y, 4 + 3 * ph, 0, 7); ctx.stroke(); }
      }
      this.box('radar', R.x, R.y, R.w, R.h);
    }

    drawRail(ctx, now, side) {
      const es = this.rails[side];
      if (!es.length) return;
      const k = clamp(Math.floor((now - this.railStart) / 100), 0, 5);
      const off = Math.round(this.railShift[side] * (1 - k / 5));
      ctx.save();
      const x0 = side === 'L' ? 6 : 448;
      ctx.beginPath(); ctx.rect(x0, T.RAIL_TOP, 27, T.RAIL_BOT - T.RAIL_TOP); ctx.clip();
      const n = es.length;
      for (let i = 0; i < n; i++) {
        const age = n - 1 - i, top = T.RAIL_BOT - T.RAIL_ROW * (age + 1) + off;
        const col = age === 0 ? C.G70 : age === 1 ? C.G55 : age <= 3 ? C.G45 : age <= 9 ? C.G30 : C.G20;
        const e = es[i];
        ctx.font = font(9, false, true);
        const ft = fit(ctx, e.s, 26);
        ctx.save();
        const bx = side === 'L' ? 7 : 473 - ft.w;
        ctx.translate(bx, top + 9); ctx.scale(ft.sx, 1); ctx.fillStyle = col; ctx.fillText(ft.s, 0, 0); ctx.restore();
        if (e.bar != null) {
          const bw = Math.max(1, Math.round(e.bar));
          ctx.fillStyle = col; ctx.fillRect(side === 'L' ? 7 : 473 - bw, top + 11, bw, 2);
        }
      }
      ctx.restore();
      this.box('rail' + side, x0, T.RAIL_TOP, 27, T.RAIL_BOT - T.RAIL_TOP);
    }

    drawBoot(ctx, bt, h) {
      const model = (h.tele && typeof h.tele.model === 'string' && h.tele.model) || 'ready';
      const rows = [
        'LATTICE//HUD 0.5 .......... OK',
        'LINK   glass-phone-brain .. OK',
        'EAR    stream ............. OK',
        'CORE   ' + model + ' OK',
        'MODE   ' + ((typeof h.mode === 'string' && h.mode) || 'STANDBY'),
      ];
      const flash = bt >= 1200 ? (bt < 1350 ? C.G100 : C.G55) : C.G70;
      rows.forEach((s, k) => {
        const n = Math.floor(clamp((bt - 300 - 180 * k) / 180, 0, 1) * cps(s).length);
        if (n > 0) text(ctx, cps(s).slice(0, n).join(''), 40, 120 + 16 * k, 16, 12, flash, 400, { mono: true });
      });
      if (bt >= 1200) text(ctx, '> READY', 40, 200, 16, 12, C.G100, 400, { mono: true });
      this.box('boot', 40, 120, 400, 96);
    }

    // ================= os v3（§7，主人  定的版式） =================
    // roll 几何（§7.6）：f 字号、p 行距、A0 答案线顶、noteTop 策略线顶、D0 deep 顶
    osGeo(v, capVis) {
      if (!v) return null;
      const ml = v.maxLines;
      let f = Math.min(v.sizeSp || 24, Math.floor((O.X1 - O.X0) / 20));
      const p = Math.min(Math.round(f * 1.45), Math.floor(O.BUDGET / ml));
      if (p < Math.round(f * 1.2)) f = Math.floor(p / 1.2);
      const A0 = Math.max(O.A0_MIN, O.MID - Math.round((ml * p) / 2));
      return { ml, f, p, A0, noteTop: capVis ? O.NOTE_CAP : A0 - 48, D0: capVis ? O.DEEP_CAP : A0 + ml * p + 8 };
    }

    renderOs(ctx, now) {
      const h = this.s.hud || {}, v = view(this.s), at = this.animT(now);
      const rest = this.settle || this.quiet(now);
      const st = osStatus(h.status);
      ctx.lineCap = 'round';
      const hasLines = !!(v && v.lines.length);
      const capVis = !hasLines && this.capShowing(now);
      const X0 = O.X0, X1 = O.X1, GX = O.GX, MK = 50, DF = 15;
      this.gx = GX; this.tx0 = X0; this.tx1 = X1;
      const g = this.osGeo(v, capVis);
      // §7.3 圆圈锚点：答案线 cur 行 / roll 无答案线时的 cur 行位 / 否则「正在说的那一行」
      const anchor = v && !capVis ? { top: g.A0, h: g.p } : { top: O.SPEAK_TOP, h: O.SPEAK_H };
      anchor.cy = anchor.top + Math.round(anchor.h / 2);
      if (this.booting(now)) {
        this.drawOsBoot(ctx, now - this.bootStart, h, anchor.cy, now, at, rest);
        ctx.lineCap = 'butt';
        return;
      }
      // §7.2 顶行 + §7.7 第二行
      this.drawOsTop(ctx, now, h, at, 1);
      const radar = Array.isArray(h.radar) ? h.radar.filter((q) => q && typeof q === 'object') : [];
      if (radar.length) this.drawOsRadar(ctx, at, rest, radar);
      let tagR = O.R1;
      if (this.gv != null) tagR = this.drawOsGauge(ctx, h.gauge) - 12;
      const tags = arr(h.tags).slice(0, 3);
      if (tags.length) {
        ctx.font = font(10);
        const ws = tags.map((t) => ctx.measureText(t).width);
        let n = tags.length;
        while (n > 0 && O.L0 + ws.slice(0, n).reduce((a, b) => a + b, 0) + 14 * (n - 1) > tagR) n--;
        let x = O.L0;
        for (let i = 0; i < n; i++) {
          if (i) { ctx.fillStyle = lv(LV.G30); ctx.beginPath(); ctx.arc(x - 7, O.ROW2 + 8, 1, 0, 7); ctx.fill(); }
          const fl = this.settle ? 1 : clamp((now - (this.tagFlash[tags[i]] || -1e12)) / 800, 0, 1);
          text(ctx, tags[i], x, O.ROW2, O.ROW2_H, 10, lv(lerp(LV.G100, LV.G45, ease.io(fl))), ws[i] + 1);
          x += ws[i] + 14;
        }
        if (n) this.box('tags', O.L0, O.ROW2, x - 14 - O.L0, O.ROW2_H);
      }
      // §7.6 策略线 note
      if (v && v.note.length) {
        const nf = clamp(v.noteSp || 14, 12, 16);
        let right = 0;
        v.note.forEach((s, j) => {
          const top = g.noteTop + j * O.NOTE_H;
          if (j === 0) this.osNoteMark(ctx, v.noteTag, MK, top + O.NOTE_H / 2);
          const r = text(ctx, s, X0, top, O.NOTE_H, nf, v.noteColor, X1 - X0);
          right = Math.max(right, r.x + r.w);
        });
        this.box('note', MK - 4, g.noteTop, right - 46, v.note.length * O.NOTE_H);
        line(ctx, X0, g.noteTop + 45.5, X0 + 32, g.noteTop + 45.5, lv(LV.G20), 1);
      }
      // §7.6 答案线 + deep
      let curEnd = null;
      if (hasLines) {
        this.drawLines(ctx, now, v, X0, X1, g.A0, g.f, g.p, true, true);
        ctx.font = font(g.f, true);
        const s0 = v.lines[v.cur] || '';
        if (s0) curEnd = X0 + fit(ctx, s0, X1 - X0).w;
      }
      if (v && v.deep.length) {
        ctx.lineCap = 'butt';
        line(ctx, X0, g.D0 - 4 + 0.5, X0 + 32, g.D0 - 4 + 0.5, lv(LV.G20), 1);
        ctx.lineCap = 'round';
        let bottom = g.D0, right = X0;
        v.deep.forEach((s, k) => {
          const top = g.D0 + k * O.DEEP_H;
          if (top + O.DEEP_H > O.DEEP_BOT) return; // 截掉规则（§7.6）
          const r = text(ctx, s, X0, top, O.DEEP_H, DF, lv(LV.G55), X1 - X0);
          bottom = top + O.DEEP_H; right = Math.max(right, r.x + r.w);
        });
        if (bottom > g.D0) this.box('deep', X0, g.D0 - 5, right - X0, bottom - g.D0 + 5);
      }
      // §7.5 流式字幕
      let speakText = false;
      if (capVis) speakText = this.drawOsCaption(ctx, now);
      // §7.8 左下：感知图标 + see
      for (const [k, c] of [['ear', O.EAR], ['eye', O.EYE]]) {
        const a = this.senseA(k, now);
        if (a <= 0.01) continue;
        ctx.save(); ctx.globalAlpha = a;
        ctx.strokeStyle = lv(LV.G70); ctx.fillStyle = lv(LV.G70); ctx.lineWidth = 1.2; ctx.lineJoin = 'round';
        if (k === 'eye') {
          pathOf(ctx, ICON.eye, c[0], c[1]); ctx.stroke();
          ctx.beginPath(); ctx.arc(c[0], c[1], ICON.eyePupil, 0, 7); ctx.fill();
        } else {
          pathOf(ctx, ICON.ear, c[0], c[1]); ctx.stroke();
          pathOf(ctx, ICON.earIn, c[0], c[1]); ctx.stroke();
        }
        ctx.restore();
        this.box(k, c[0] - 8, O.BOT_TOP + 2, 16, 16);
      }
      if (typeof h.see === 'string' && h.see) {
        const l = this.seeLevel(now);
        if (l >= 1) {
          const r = text(ctx, h.see, O.SEE_X, O.BOT_TOP, O.BOT_H, 11, lv(l), O.SEE_MAX);
          this.box('see', O.SEE_X, O.BOT_TOP, r.w, O.BOT_H);
        }
      }
      // §7.9 tele（调试开关，默认关）
      if (this.teleOn && h.tele && typeof h.tele === 'object') {
        const t = h.tele, parts = [];
        if (typeof t.asr_ms === 'number') parts.push('A' + Math.round(t.asr_ms));
        if (typeof t.llm_ms === 'number') parts.push('L' + Math.round(t.llm_ms));
        if (typeof t.tok === 'number') parts.push('T' + (t.tok >= 10000 ? Math.floor(t.tok / 1000) + 'k' : Math.round(t.tok)));
        if (typeof t.model === 'string' && t.model) parts.push(cps(t.model).slice(0, 5).join('').toUpperCase());
        if (parts.length) {
          const r = text(ctx, parts.join(' '), O.R1, O.TELE.top, O.TELE.h, 9, lv(LV.G30), O.TELE.w, { mono: true, align: 'right' });
          this.box('tele', r.x, O.TELE.top, r.w, O.TELE.h);
        }
      }
      // §7.3 状态圆圈（最上层）+ §7.4 想了几秒 + 卡住原因
      const cy = anchor.cy;
      if (this.orbTo == null || this.settle) { this.orbFrom = cy; this.orbTo = cy; this.orbAt = -1e12; }
      else if (cy !== this.orbTo) { this.orbFrom = this.orbY(now); this.orbTo = cy; this.orbAt = now; }
      const oy = this.orbY(now);
      const e = ease.io((now - this.mkAt) / 300);
      if (e < 1 && this.mkPrev) this.drawOrb(ctx, GX, oy, this.mkPrev, at, rest, 1 - e);
      this.drawOrb(ctx, GX, oy, st, at, rest, e);
      this.box('orb', GX - 10, oy - 10, 20, 20);
      if (this.thinkAt != null && OS_WAIT.includes(st)) {
        const secs = Math.floor((now - this.thinkAt) / 1000);
        if (secs >= num(h.stall_hint_s, 4)) {
          text(ctx, secs > 99 ? '99+' : secs + 's', GX, oy + 11, 11, 9, lv(st === 'STALL' ? LV.G70 : LV.G45), 24, { mono: true, align: 'center' });
          this.box('secs', GX - 12, oy + 11, 24, 11);
        }
      }
      if (st === 'STALL' && typeof h.stall === 'string' && h.stall.trim()) {
        const why = h.stall.trim();
        if (hasLines) { // 答案线可见：接在 cur 行末尾，放不下就不画
          ctx.font = font(12);
          const w = ctx.measureText(why).width, x = (curEnd || X0) + 12;
          if (x + w <= X1) { text(ctx, why, x, anchor.top, anchor.h, 12, lv(LV.G55), w + 1); this.box('stall', x, anchor.top, w, anchor.h); }
        } else if (speakText) { // 正在说的那一行有字：放在它下面的提示行
          const r = text(ctx, why, X0, O.HINT_TOP, O.HINT_H, 12, lv(LV.G55), X1 - X0);
          this.box('stall', X0, O.HINT_TOP, r.w, O.HINT_H);
        } else { // 圆圈所在行是空的：直接写在圆圈右边
          const r = text(ctx, why, X0, anchor.top, anchor.h, 13, lv(LV.G55), X1 - X0);
          this.box('stall', X0, anchor.top, r.w, anchor.h);
        }
      }
      ctx.lineCap = 'butt';
    }

    // §7.2 顶行：左上 模式 · 名字 · 电量；右上 日期 + 时间（a = 整体系数，开机淡入用）
    drawOsTop(ctx, now, h, at, a) {
      if (a <= 0.01) return;
      ctx.save(); ctx.globalAlpha = a;
      let x = O.L0, any = false;
      const mode = typeof h.mode === 'string' && h.mode ? h.mode : '';
      const name = typeof h.name === 'string' && h.name ? h.name : '';
      if (mode) { const r = lsText(ctx, mode, x, O.TOP, O.TOP_H, 12, 1, lv(LV.G45), O.MODE_MAX); x = r.x + r.w; any = true; }
      if (name) {
        if (any) { ctx.fillStyle = lv(LV.G30); ctx.beginPath(); ctx.arc(x + 6, O.TOP + 9, 1, 0, 7); ctx.fill(); x += 12; }
        const r = lsText(ctx, name, x, O.TOP, O.TOP_H, 12, 1, lv(LV.G55), O.NAME_MAX); x = r.x + r.w; any = true;
      }
      if (typeof h.bat === 'number' && isFinite(h.bat)) {
        if (any) x += 10;
        x = Math.round(x);
        const pct = clamp(Math.round(h.bat), 0, 100);
        let l = pct < 20 ? LV.G85 : LV.G45;
        if (pct <= 10 && !this.settle && !this.quiet(now)) l = Math.floor(at / 500) % 2 === 0 ? LV.G100 : LV.G30;
        const c = lv(l);
        ctx.strokeStyle = c; ctx.lineWidth = 1; ctx.lineJoin = 'miter';
        ctx.strokeRect(x + 0.5, 13.5, 15, 7);
        ctx.fillStyle = c; ctx.fillRect(x + 16, 15, 2, 4);
        const fw = Math.round((12 * pct) / 100);
        if (fw > 0) ctx.fillRect(x + 2, 15, fw, 4);
        const r = text(ctx, pct + '%', x + 22, O.TOP, O.TOP_H, 10, c, 24);
        x = r.x + r.w; any = true;
      }
      if (any) this.box('status', O.L0, O.TOP, x - O.L0, O.TOP_H);
      const d = new Date();
      const tm = String(d.getHours()).padStart(2, '0') + ':' + String(d.getMinutes()).padStart(2, '0');
      const r1 = lsText(ctx, tm, O.R1, O.TOP, O.TOP_H, 13, 1, lv(LV.G55), 60, { align: 'right' });
      const ds = (d.getMonth() + 1) + '/' + d.getDate() + ' ' + WEEK[d.getDay()];
      const r2 = text(ctx, ds, r1.x - 8, O.TOP, O.TOP_H, 11, lv(LV.G45), 90, { align: 'right' });
      this.box('clock', r2.x, O.TOP, O.R1 - r2.x, O.TOP_H);
      ctx.restore();
    }

    // §7.5 流式字幕：最后 3 行，最新一行在「正在说的那一行」(190..226)，旧行上滚变暗；返回该行是否有字
    drawOsCaption(ctx, now) {
      const c = this.cap, still = this.settle || c.para < -1e11;
      const n = still ? c.lines.length - 1 : this.capNewest(now);
      if (n < 0) return false;
      const e = still || n === 0 ? 1 : ease.out(clamp((now - c.times[n][0]) / 300, 0, 1));
      const off = Math.round(O.CAP_H * (1 - e));
      const F = still ? Infinity : this.capTimes(now).F;
      const fade = now >= F ? 1 - ease.io((now - F) / 900) : 1;
      const base = [0, LV.G30, LV.G55, LV.G85]; // 槽 -1 / 0 / 1 / 2
      ctx.save();
      ctx.beginPath(); ctx.rect(0, O.CAP_CLIP0, W, O.CAP_CLIP1 - O.CAP_CLIP0); ctx.clip();
      let speak = false;
      for (let j = Math.max(0, n - 3); j <= n; j++) {
        const slot = 2 - (n - j);
        const rowL = slot === 2 ? null : lerp(base[slot + 2], base[slot + 1], e);
        if (rowL != null && rowL < 1) continue;
        const top = O.CAP_TOPS[0] + slot * O.CAP_H + off;
        const ts = c.times[j];
        const X0 = this.tx0 || O.X0, X1 = this.tx1 || O.X1;
        const r = lsText(ctx, c.lines[j], X0, top, O.CAP_H, O.CAP_F, O.CAP_LS, (i) => {
          const t0 = ts.length ? ts[Math.min(i, ts.length - 1)] : -1e12;
          let l = this.appear(t0, now);
          if (rowL != null) l = Math.min(l, rowL);
          l *= fade;
          return l >= 1 ? lv(l) : null;
        }, X1 - X0);
        if (!off && slot >= 0 && c.lines[j]) this.box('cap' + slot, X0, top, r.w, O.CAP_H);
        if (slot === 2 && c.lines[j]) speak = true;
      }
      ctx.restore();
      return speak;
    }

    orbY(now) {
      if (this.orbFrom == null) return this.orbTo;
      return lerp(this.orbFrom, this.orbTo, ease.io((now - this.orbAt) / 400));
    }

    // §7.3 八种形态
    drawOrb(ctx, cx, cy, st, at, rest, a) {
      if (a <= 0.01) return;
      ctx.save(); ctx.globalAlpha = a;
      const dot = (x, y, r, l) => { ctx.fillStyle = lv(l); ctx.beginPath(); ctx.arc(x, y, r, 0, 7); ctx.fill(); };
      const ring = (r, l, w) => { ctx.strokeStyle = lv(l); ctx.lineWidth = w; ctx.beginPath(); ctx.arc(cx, cy, r, 0, 7); ctx.stroke(); };
      const arc = (r, a0, sweep, l, w) => { ctx.strokeStyle = lv(l); ctx.lineWidth = w; ctx.beginPath(); ctx.arc(cx, cy, r, deg(a0), deg(a0 + sweep)); ctx.stroke(); };
      if (st === 'LISTEN') {
        const s = rest ? 0 : Math.sin((2 * Math.PI * at) / 2400);
        ring(5 + s, lerp(LV.G45, LV.G70, (s + 1) / 2), 1.2);
        dot(cx, cy, 1.5, LV.G55);
      } else if (st === 'THINK') { // 快脑：单弧快转 0.9 s 一圈
        ring(6, LV.G20, 1);
        arc(6, -90 + (rest ? 0 : (360 * (at % 900)) / 900), 100, LV.G70, 1.6);
      } else if (st === 'DEEP') { // 慢脑：双弧慢转 2.8 s 一圈 + 中心点
        ring(7, LV.G20, 1);
        const a0 = -90 + (rest ? 0 : (360 * (at % 2800)) / 2800);
        arc(7, a0, 60, LV.G70, 1.6); arc(7, a0 + 180, 60, LV.G70, 1.6);
        dot(cx, cy, 1.6, LV.G55);
      } else if (st === 'VOICE') {
        dot(cx, cy, 3, LV.G85);
        if (rest) ring(7, LV.G30, 1);
        else { const ph = (at % 1000) / 1000; ring(4 + 6 * ease.out(ph), LV.G55 * (1 - ph), 1); }
      } else if (st === 'TEXT') {
        const k = Math.floor(at / 300) % 3;
        for (let i = 0; i < 3; i++) dot(cx - 5 + 5 * i, cy, 1.4, rest ? (i === 1 ? LV.G70 : LV.G45) : i === k ? LV.G85 : LV.G30);
      } else if (st === 'PAUSE') {
        ctx.fillStyle = lv(LV.G45);
        ctx.fillRect(cx - 3.5, cy - 4, 2, 8); ctx.fillRect(cx + 1.5, cy - 4, 2, 8);
      } else if (st === 'STALL') { // 卡住：断开的圆（3 段 80°）+ 中间小感叹号，慢慢明暗
        const l = rest ? LV.G70 : lerp(LV.G45, LV.G85, 0.5 + 0.5 * Math.sin((2 * Math.PI * at) / 1200));
        for (let i = 0; i < 3; i++) arc(6.5, -70 + 120 * i, 80, l, 1.4);
        ctx.strokeStyle = lv(l); ctx.lineWidth = 1.4;
        ctx.beginPath(); ctx.moveTo(cx, cy - 3); ctx.lineTo(cx, cy + 0.5); ctx.stroke();
        dot(cx, cy + 2.7, 0.9, l);
      } else {
        dot(cx, cy, 2, LV.G30);
      }
      ctx.restore();
    }

    osNoteMark(ctx, tag, cx, cy) {
      const c = lv(LV.G30);
      ctx.strokeStyle = c; ctx.fillStyle = c; ctx.lineWidth = 1;
      if (tag === 'next') {
        ctx.beginPath(); ctx.moveTo(cx - 2.5, cy - 3); ctx.lineTo(cx + 2.5, cy); ctx.lineTo(cx - 2.5, cy + 3); ctx.closePath(); ctx.fill();
      } else {
        ctx.beginPath(); ctx.arc(cx, cy, 2.5, 0, 7); ctx.stroke();
        if (tag === 'guess') { ctx.beginPath(); ctx.arc(cx, cy, 1, 0, 7); ctx.fill(); }
      }
    }

    // §7.7 仪表：第二行右侧一行字 + 40 px 细条；返回左端 x
    drawOsGauge(ctx, g) {
      const v = this.gv, hi = this.gt >= 70;
      ctx.lineCap = 'butt';
      line(ctx, O.R1 - 40, 45.5, O.R1, 45.5, lv(LV.G20), 1);
      if (v > 0.5) { ctx.fillStyle = lv(hi ? LV.G85 : LV.G55); ctx.fillRect(O.R1 - 40, 45, Math.round((40 * v) / 100), 2); }
      ctx.lineCap = 'round';
      let r = text(ctx, '%', O.R1, O.ROW2, O.ROW2_H, 9, lv(LV.G45), 10, { align: 'right' });
      r = text(ctx, String(Math.round(v)), r.x - 1, O.ROW2, O.ROW2_H, 13, lv(hi ? LV.G85 : LV.G70), 30, { align: 'right' });
      let x = r.x;
      if (g && typeof g.label === 'string' && g.label) { r = text(ctx, g.label, x - 5, O.ROW2, O.ROW2_H, 10, lv(LV.G45), 70, { align: 'right' }); x = r.x; }
      if (g && g.demo) { r = text(ctx, 'DEMO', x - 5, O.ROW2, O.ROW2_H, 7, lv(LV.G30), 30, { align: 'right' }); x = r.x; }
      x = Math.floor(x);
      this.box('gauge', x, O.ROW2, O.R1 - x, 20);
      return x;
    }

    // §7.7 雷达：顶行中间偏右一条 60 px 的「地平线」
    drawOsRadar(ctx, at, rest, pts) {
      const R = O.RADAR;
      ctx.save();
      ctx.beginPath(); ctx.rect(R.x, R.y, R.w, R.h); ctx.clip();
      line(ctx, R.cx - R.half, R.y0 + 0.5, R.cx + R.half, R.y0 + 0.5, lv(LV.G20), 1);
      line(ctx, R.cx + 0.5, R.y0 - 3, R.cx + 0.5, R.y0, lv(LV.G30), 1);
      const ph = (at % 1000) / 1000;
      for (const q of pts.slice(0, 8)) {
        const x = R.cx + clamp(num(q.x, 0), -1, 1) * R.half, d = clamp(num(q.d, 0.5), 0, 1);
        const r = 1.2 + 1.6 * (1 - d);
        ctx.fillStyle = lv(q.spk ? LV.G85 : d < 0.5 ? LV.G55 : LV.G45);
        ctx.beginPath(); ctx.arc(x, R.y0, r, 0, 7); ctx.fill();
        if (q.spk) {
          const rr = rest ? r + 3 : r + 1 + 4 * ease.out(ph), l = rest ? LV.G30 : LV.G55 * (1 - ph);
          ctx.strokeStyle = lv(l); ctx.lineWidth = 1; ctx.beginPath(); ctx.arc(x, R.y0, rr, 0, 7); ctx.stroke();
        }
      }
      ctx.restore();
      this.box('radar', R.x, R.y, R.w, R.h);
    }

    // §7.10 开机 1.25 s：中线展开 → 圆长出 → 名字 → 圆飞到锚点并淡掉，顶行淡入
    drawOsBoot(ctx, bt, h, cyA, now, at, rest) {
      const cx = 240, cy = 190;
      let half = 0;
      if (bt < 350) half = 60 * ease.out(bt / 350);
      else if (bt < 650) half = 60 * (1 - ease.io((bt - 350) / 300));
      if (half > 0.5) line(ctx, cx - half, cy + 0.5, cx + half, cy + 0.5, lv(LV.G45), 1);
      if (bt >= 350) {
        const r = 6 * ease.out((bt - 350) / 300);
        const k = bt < 850 ? 0 : ease.io((bt - 850) / 400);
        const a = 1 - k;
        if (r > 0.3 && a > 0.01) {
          ctx.save(); ctx.globalAlpha = a;
          ctx.strokeStyle = lv(LV.G85); ctx.lineWidth = 1.5;
          ctx.beginPath(); ctx.arc(lerp(cx, O.GX, k), lerp(cy, cyA, k), r, 0, 7); ctx.stroke();
          ctx.restore();
        }
      }
      const label = (typeof h.name === 'string' && h.name) || (typeof h.mode === 'string' && h.mode) || '';
      if (bt >= 550 && label) {
        const a = Math.min(ease.io((bt - 550) / 300), bt < 850 ? 1 : 1 - ease.io((bt - 850) / 300));
        if (a > 0.01) {
          ctx.save(); ctx.globalAlpha = a;
          lsText(ctx, label, cx, 204, 20, 13, 3, lv(LV.G70), 200, { align: 'center' });
          ctx.restore();
        }
      }
      if (bt < 850) this.box('boot', 140, 176, 200, 48);
      if (bt >= 850) this.drawOsTop(ctx, now, h, at, ease.io((bt - 850) / 400));
    }

    // ================= plain（§2） =================
    renderPlain(ctx, now) {
      const h = this.s.hud || {}, v = view(this.s);
      const af = Math.min((v && v.sizeSp) || 24, Math.floor((P.X1 - P.X0) / 20));
      const ap = Math.round(af * 1.3);
      const nf = (v && v.noteSp) || Math.floor(af * 0.75), np = Math.round(nf * 1.35);
      const A0p = 10 + 2 * np + 6;
      if (v && v.note.length) {
        v.note.forEach((s, j) => {
          const r = text(ctx, s, P.X0, 10 + j * np, np, nf, v.noteColor, P.X1 - P.X0);
          this.box('note' + j, P.X0, 10 + j * np, r.w, np);
        });
      }
      const ml = v ? v.maxLines : 4;
      if (v && v.lines.length) this.drawLines(ctx, now, v, P.X0, P.X1, A0p, af, ap, false);
      if (v && v.deep.length) {
        const df = Math.round(af * 0.8), dh = Math.round(af * 1.1);
        v.deep.forEach((s, k) => {
          const top = A0p + ml * ap + 4 + k * dh;
          if (top + dh > 376) return;
          const r = text(ctx, (v.deepMark && k === 0 ? '◆ ' : '') + s, P.X0, top, dh, df, C.G70, P.X1 - P.X0);
          this.box('deep' + k, P.X0, top, r.w, dh);
        });
      }
      const cap = arr(h.caption).slice(-2);
      if (cap.length && !(v && v.lines.length)) {
        cap.forEach((s, j) => {
          const r = text(ctx, s, P.X0, A0p + j * ap, ap, af, C.G85, P.X1 - P.X0, { bold: true });
          this.box('caption' + j, P.X0, A0p + j * ap, r.w, ap);
        });
      }
    }
  }

  // 重叠检查：任意两个内容框面积相交即报
  function overlaps(boxes) {
    const out = [];
    for (let i = 0; i < boxes.length; i++) for (let j = i + 1; j < boxes.length; j++) {
      const a = boxes[i], b = boxes[j];
      const ix = Math.min(a.x + a.w, b.x + b.w) - Math.max(a.x, b.x);
      const iy = Math.min(a.y + a.h, b.y + b.h) - Math.max(a.y, b.y);
      if (ix > 0 && iy > 0) out.push(a.n + ' x ' + b.n + ' (' + ix + 'x' + iy + ')');
    }
    // 出界
    for (const a of boxes) if (a.x < 0 || a.y < 0 || a.x + a.w > W || a.y + a.h > H) out.push(a.n + ' out of 480x380');
    return out;
  }

  // ---------- 固定场景（画廊 / 截图验收） ----------
  const TELE = { asr_ms: 412, llm_ms: 388, model: 'fast', tok: 1532 };
  const EQ = { skin: 'term', mode: 'EQ 作弊器', status: 'LIVE', tele: TELE };
  const L4 = ['被你说中一半，确实宅，', '但我宅得很有计划——', '周六研究怎么做一顿好吃的，', '周日研究怎么约人来吃。'];
  const OSB = { skin: 'os', mode: '漫游', name: 'Nova', bat: 76 };
  const CAP5 = ['终于肯出门了？', '我还以为你要和沙发领证。', '左边面包店刚出炉，', '排四个人，值得，', '信我一次，不好吃算我的。'];
  const SKINS = {};
  const FIXTURES = {
    note_only: { title: '1 只有策略线（对方说话中）', state: { roll: { seq: 1, lines: [], note: ['像要问：你周末是不是很无聊', '策略：别自证，先自嘲再反问'], note_tag: 'read' }, hud: EQ } },
    three_layer: { title: '2 三层：note + lines + deep', state: { roll: { seq: 2, lines: L4, cur: 0, done: 6, max_lines: 4, note: ['下一步：把话题引到「一起吃饭」', '备：她说不会做饭 → 那正好我负责'], note_tag: 'next', deep: '她笑了两次：防备在下降，可以推进' }, hud: EQ } },
    eq_full: { title: '3 三层 + 仪表 + 标签', state: { roll: { seq: 3, lines: L4, cur: 1, done: 4, max_lines: 4, note: ['预判：她会追问你的拿手菜', '备答首句：番茄牛腩，炖两个小时那种'], note_tag: 'guess', deep: '预判命中就直接邀约，别再铺垫' }, hud: Object.assign({}, EQ, { gauge: { label: '说谎概率', pct: 64, demo: true }, tags: ['口是心非', '接住，别较真', '趁热约'] }) } },
    walk: { title: '4 walk：caption + see + radar', state: { roll: null, hud: { skin: 'term', mode: 'WALK · 小满', status: 'LIVE', tele: { asr_ms: 380, llm_ms: 1210, model: 'gem-flash', tok: 20410 }, caption: ['左边那家面包店刚出炉，', '闻到没？要不要绕过去看看。'], see: '面包店 · 排队 4 人', radar: [{ x: -0.5, d: 0.4, spk: true }, { x: 0.2, d: 0.7 }, { x: 0.6, d: 0.9 }] } } },
    plain: { title: '5 plain：无装饰三层', state: { roll: { seq: 4, lines: L4, cur: 1, done: 5, max_lines: 4, note: ['下一步：把话题引到「一起吃饭」', '备：她说不会做饭 → 那正好我负责'], note_tag: 'next', deep: '她笑了两次：防备在下降，可以推进' }, hud: { skin: 'plain' } } },
    boot: { title: '6 开机动画中帧', boot: true, state: { roll: null, hud: EQ } },
    stress: { title: '7 压力：全元素 + 6 行 + 超长', state: { roll: { seq: 5, lines: ['这一行故意写得特别特别长用来测试横向压缩和截断规则到底灵不灵', '第二行：正常长度的一句回答，', '第三行：继续往下说一点理由，', '第四行：举个例子更好懂，', '第五行：最后落到一个判断，', '第六行：然后反问她一句？'], cur: 0, done: 10, max_lines: 6, note: ['像要问：这一条策略线也故意写得很长很长看看会不会压到右边的仪表', '策略：先接情绪，再抛一个轻松的梗'], note_tag: 'read', deep: '慢脑这一行也写得很长：看看会不会跑出右边界或者撞上雷达区域' }, hud: Object.assign({}, EQ, { gauge: { label: '说谎概率', pct: 100, demo: true }, tags: ['六个字的标签', '又六个字标签', '第三个六字签'], see: '十六个字宽的看见标签内容测试一下', radar: [{ x: -1, d: 1, spk: true }, { x: 1, d: 1 }, { x: 0, d: 0 }], caption: ['有答案线时字幕不显示'] }) } },
    legacy: { title: '8 老写法 text（◇ / ◆ 行）', state: { legacy: { text: '◇ 读局：她在试探你的态度\n先别急着解释，\n顺着她的话开个玩笑。\n◆ 别解释三次以上', size: '24sp' }, hud: EQ } },
    plain_8: { title: '9 plain：max_lines 8', state: { roll: { seq: 6, lines: L4.concat(L4), cur: 0, done: -1, max_lines: 8, note: ['策略：先接情绪'], deep: '底部 deep 不出界' }, hud: { skin: 'plain' } } },
    // ---- os 皮肤 v3（§7.15） ----
    os_listen: { title: 'os·1 在听（LISTEN · 耳朵亮）', state: { roll: null, hud: Object.assign({}, OSB, { status: 'LISTEN', sense: { ear: true }, radar: [{ x: -0.3, d: 0.3, spk: true }, { x: 0.5, d: 0.8 }] }) } },
    os_think: { title: 'os·2 快脑在想（THINK · 单弧快转）', think_s: 2, state: { roll: null, hud: Object.assign({}, OSB, { status: 'THINK' }) } },
    os_deep_secs: { title: 'os·3 慢脑在想 7 秒（DEEP · 双弧 + 秒数 · 眼睛亮）', think_s: 7, state: { roll: null, hud: Object.assign({}, OSB, { status: 'DEEP', sense: { eye: true }, see: '街角 · 咖啡店 · 3 人' }) } },
    os_voice_3: { title: 'os·4 说话中：6 行只显示最后 3 行', state: { roll: null, hud: Object.assign({}, OSB, { status: 'VOICE', caption: CAP5 }) } },
    os_voice_scroll: { title: 'os·5 说话中：新一行刚出现、旧行上滚（回放帧）', steps: [
      { dt: -4200, hud: Object.assign({}, OSB, { status: 'VOICE', caption: CAP5.slice(0, 1) }) },
      { dt: -2900, hud: { caption: CAP5.slice(0, 2) } },
      { dt: -1600, hud: { caption: CAP5.slice(0, 3) } },
      { dt: -160, hud: { caption: CAP5.slice(0, 4) } }] },
    os_text: { title: 'os·6 旁听打字（TEXT · 耳朵亮）', state: { roll: null, hud: Object.assign({}, OSB, { status: 'TEXT', sense: { ear: true }, caption: ['旁边小哥：可颂就剩最后一盘了，', '再不排就只能闻味儿了。'] }) } },
    os_stall: { title: 'os·7 卡住 + 原因（STALL · 圆圈旁）', think_s: 12, state: { roll: null, hud: Object.assign({}, OSB, { status: 'STALL', stall: '网络慢，重试中' }) } },
    os_stall_cap: { title: 'os·8 卡住时上一段字幕还在（原因进提示行）', think_s: 9, state: { roll: null, hud: Object.assign({}, OSB, { status: 'STALL', stall: '模型超时', caption: ['我去查一下那家店几点关门，', '稍等我一下下。'] }) } },
    os_low_bat: { title: 'os·9 低电量 15%（亮档） + 一行字', state: { roll: null, hud: Object.assign({}, OSB, { bat: 15, status: 'VOICE', caption: ['我快没电了，你也该回家充充电。'] }) } },
    os_icons_only: { title: 'os·10 只有图标没有文字（在看 + 在听）', state: { roll: null, hud: Object.assign({}, OSB, { status: 'IDLE', sense: { eye: true, ear: true }, see: '路口 · 红灯' }) } },
    os_three_layer: { title: 'os·11 三层文字（DEEP 5 秒）', think_s: 5, state: { roll: { seq: 7, lines: L4, cur: 0, done: 6, max_lines: 4, note: ['下一步：把话题引到「一起吃饭」', '备：她说不会做饭 → 那正好我负责'], note_tag: 'next', deep: '她笑了两次：防备在下降，可以推进' }, hud: { skin: 'os', mode: 'EQ', name: 'Nova', bat: 64, status: 'DEEP', sense: { ear: true } } } },
    os_three_stall: { title: 'os·12 三层 + 卡住（原因接在 cur 行后）', think_s: 6, state: { roll: { seq: 8, lines: ['好呀，', '那你带饮料，我负责主菜。'], cur: 0, done: -1, max_lines: 4, note: ['预判：她会答应，但要讨价还价'], note_tag: 'guess' }, hud: { skin: 'os', mode: 'EQ', name: 'Nova', bat: 64, status: 'STALL', stall: '网络慢' } } },
    os_boot: { title: 'os·13 开机中帧', boot: true, state: { roll: null, hud: Object.assign({}, OSB, { status: 'IDLE' }) } },
    os_stress: { title: 'os·14 压力：全元素 + 8 行 + 超长 + tele + 卡住', tele: true, think_s: 123, state: { roll: { seq: 9, lines: ['这一行故意写得特别特别长用来测试横向压缩和截断规则到底灵不灵', '第二行：正常长度的一句回答，', '第三行：继续往下说一点理由，', '第四行：举个例子更好懂，', '第五行：最后落到一个判断，', '第六行：然后反问她一句？', '第七行：再补一句，', '第八行：收尾。'], cur: 0, done: 10, max_lines: 8, note: ['像要问：这一条策略线也故意写得很长很长看看会不会压到右边去', '策略：先接情绪，再抛一个轻松的梗'], note_tag: 'guess', deep: '慢脑这一行也写得很长：看看会不会跑出右边界或者撞上下面的区域' }, hud: { skin: 'os', mode: '漫游超长模式名测试', name: 'NovaNovaNova', bat: 100, status: 'STALL', stall: '模型超时', tele: TELE, gauge: { label: '说谎概率超长标签测试', pct: 100, demo: true }, tags: ['六个字的标签', '又六个字标签', '第三个六字签'], see: '十六个字宽的看见标签内容测试一下再长一点', sense: { eye: true, ear: true }, radar: [{ x: -1, d: 1, spk: true }, { x: 1, d: 1 }, { x: 0, d: 0 }, { x: 0.4, d: 0.2 }], caption: ['有答案线时字幕不显示'] } } },
    os_cap_slow2: { title: 'os·15 字幕 + 老写法 slow 两行 + note（slow 第 2 行不进字幕区）', state: { legacy: { slow: '慢脑第一行：那家店周一休息\n慢脑第二行：换隔壁那家也行' }, hud: Object.assign({}, OSB, { status: 'VOICE', caption: ['这一句是字幕，', '第二句也是字幕，', '第三句压在说话行。'], gauge: { label: '今日步数', pct: 46 }, tags: ['散步 23 分钟', '风有点大'] }) } },
    os_cap_long: { title: 'os·16 字幕超长（压缩 / 截断）+ roll 只有 deep', state: { roll: { seq: 10, lines: [], max_lines: 6, deep: '无答案线时 deep 让开字幕区' }, hud: { skin: 'os', name: 'Nova', status: 'VOICE', caption: ['这一句字幕故意写到二十二个字宽看看压缩规则行不行', '第二行也很长很长很长很长很长很长很长很长很长很长很长'], see: '街角' } } },
  };

  // 画廊 / ?fixture= 用：定帧（settle）或按 steps 回放（不定帧，在 t 时刻画）
  function fixtureHud(f, t, h) {
    const full = (st) => Object.assign({ roll: null, legacy: null, hud: {} }, st);
    if (f.steps) {
      h = h || new Hud({ settle: false, tele: !!f.tele });
      h.settle = false;
      let cur = {};
      f.steps.forEach((s, i) => {
        cur = Object.assign({}, cur, s.hud || {});
        h.apply({ kind: i ? 'hud' : 'snapshot', state: full({ roll: s.roll || null, hud: cur }), raw: { body: { hud: s.hud } } }, t + s.dt);
      });
      h.lastMsg = t + f.steps[f.steps.length - 1].dt;
      h.step(t);
      return h;
    }
    h = h || new Hud({ settle: true, tele: !!f.tele });
    h.settle = true;
    h.apply({ kind: 'snapshot', state: full(f.state), boot: !!f.boot }, t);
    if (f.think_s != null) h.thinkAt = t - f.think_s * 1000;
    return h;
  }

  /** 外挂皮肤：static/skins/<名字>.js 里调 HUD.registerSkin('<名字>', { draw(ctx, now, hud) {…} })。
   *  hud.s = 当前状态 {roll, legacy, hud}，HUD.view(hud.s) = 整理好的 roll；画布 480×380，黑底已铺好。
   *  大脑推 {"hud": {"skin": "<名字>"}} 或页面带 ?skin=<名字> 就用它。眼镜端不认识的皮肤名按 plain 画。 */
  function registerSkin(name, skin) { SKINS[name] = skin; }

  global.HUD = { registerSkin, SKINS, W, H, TICK, C, Hud, overlaps, FIXTURES, greenify, view, fixtureHud, O, ICON };
})(typeof window !== 'undefined' ? window : globalThis);
