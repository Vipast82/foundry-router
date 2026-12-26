/* The looks of the live dashboard (v0.181.402, docs/DASHBOARD.md): for each one the order of its
   panels, where the boxes of the map stand and how the map is drawn. Colours, fonts and shapes are
   in styles.css, under the same name. dash.js does everything else, so a panel works in all of them.

   places(g, W, H, now) answers {P: {key: box}, links: [{a, b, k, n, v, live, p}]}; draw(x, m, t, C, lit, o)
   paints one picture at the time t. Both are plain functions of what they are given. */
(function (root) {
"use strict";
const Dash = typeof module !== "undefined" && module.exports ? require("./dash.js") : root.Dash;
const {LOOKS, places, columns, fold, poly, along, curve, sprite, each, trace, KEEP} = Dash;
const TAU = Math.PI * 2;
const rnd = n => { const x = Math.sin(n * 127.1) * 43758.5453; return x - Math.floor(x); };
// a number from a name: the same line keeps its bend, whatever else comes and goes
const mark = s => { let h = 7; for (let i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) % 65521; return h; };
const recent = (q, now) => q.live > 0 || !!q.at && now - q.at < KEEP;
const thick = f => Math.max(1, ...f.edges.map(q => q.n));
/* Two looks have no place for the services: their boxes and lines are left out (the panels have them). */
const noServices = g => { const k = new Set(g.nodes.filter(n => n.kind === "backend").map(n => n.key));
  return {...g, nodes: g.nodes.filter(n => !k.has(n.key)), edges: g.edges.filter(e => !k.has(e.a) && !k.has(e.b))}; };

// ---- Reactor: everything turns around the speed --------------------------------------------------
const dial = H => Math.max(34, Math.min(62, H * .15));
function reactorPlaces(g0, W, H, now) {
  const g = noServices(g0), cx = W / 2, cy = H / 2, w = Math.min(116, (W / 2 - 60) * .38), rx = cx - w / 2 - 4, ry = cy - 20, R = dial(H);
  const each = Math.max(1, Math.floor((cy - R - 58) / 42) + 1), side = Math.max(2, Math.floor((H - 30) / 40));
  const f = fold(g, {client: side, persona: side, model: each * 2, tool: side, ref: side}), P = {};
  const arc = (kind, k, s) => { const ns = f.nodes.filter(n => n.kind === kind), st = (H - 30) / Math.max(1, ns.length);
    ns.forEach((n, i) => { const y = (i - (ns.length - 1) / 2) * st;
      P[n.key] = {...n, w, x: cx + s * rx * k * Math.sqrt(Math.max(.1, 1 - (y / (ry * 1.9)) ** 2)), y: cy + y}; }); };
  arc("client", 1, -1); arc("persona", .55, -1); arc("tool", .55, 1); arc("ref", 1, 1);
  const ms = f.nodes.filter(n => n.kind === "model"), up = Math.ceil(ms.length / 2);
  ms.forEach((n, i) => { const top = i < up, j = top ? up - 1 - i : i - up; P[n.key] = {...n, w, x: cx, y: cy + (top ? -1 : 1) * (R + 38 + 42 * j)}; });
  const most = thick(f);
  const links = f.edges.filter(q => P[q.a] && P[q.b]).map(q => {
    const a = P[q.a], b = P[q.b], mx = (a.x + b.x) / 2, my = (a.y + b.y) / 2, far = Math.abs(a.x - b.x) > rx * .8;
    const c = [mx + (cx - mx) * .35, far ? cy + .75 * (my < cy ? -1 : 1) * ry : my + (cy - my) * .35];
    return {a: q.a, b: q.b, k: q.k, n: q.n, v: 1 + 49 * q.n / most, live: recent(q, now), p: poly(curve([a.x, a.y], c, c, [b.x, b.y]))};
  });
  return {P, links};
}
function reactorDraw(x, m, t, C, lit, o) {
  const {W, H, d} = o, cx = W / 2, cy = H / 2, R = dial(H), rx = W / 2 - 60, ry = H / 2 - 20, on = l => !lit || lit.has(l.a) && lit.has(l.b);
  const ring = (r, a, b, w, c, al) => { x.globalAlpha = al; x.strokeStyle = c; x.lineWidth = w; x.beginPath(); x.arc(cx, cy, r, a, b); x.stroke(); };
  x.lineCap = "butt";
  [.61, 1].forEach((k, i) => { x.globalAlpha = .35; x.strokeStyle = C.ac; x.lineWidth = 1; x.setLineDash(i ? [2, 9] : [10, 6]); x.lineDashOffset = (i ? -1 : 1) * t * 14;
    x.beginPath(); x.ellipse(cx, cy, rx * k, ry * (k < 1 ? .8 : 1), 0, 0, TAU); x.stroke(); });
  x.setLineDash([]);
  if (x.createConicGradient) {
    const s = x.createConicGradient(t * .7 % TAU, cx, cy);
    s.addColorStop(0, C.ac + "00"); s.addColorStop(.86, C.ac + "00"); s.addColorStop(1, C.ac + "40");
    x.globalAlpha = 1; x.fillStyle = s; x.beginPath(); x.ellipse(cx, cy, rx, ry, 0, 0, TAU); x.fill();
  }
  for (const l of m.links) { x.globalAlpha = on(l) ? LOOKS.reactor.ink : .08; x.strokeStyle = C[l.k]; x.lineWidth = 1 + Math.sqrt(l.v) * .55; trace(x, l.p); x.stroke(); }
  x.globalAlpha = 1; x.fillStyle = C.bg; x.beginPath(); x.arc(cx, cy, R, 0, TAU); x.fill();
  for (let i = 0; i < 60; i++) { const a = i / 60 * TAU + t * .12, r = R + (i % 5 ? 10 : 7); x.globalAlpha = i % 5 ? .35 : .9; x.strokeStyle = C.ac; x.lineWidth = 1.5;
    x.beginPath(); x.moveTo(cx + Math.cos(a) * r, cy + Math.sin(a) * r); x.lineTo(cx + Math.cos(a) * (R + 14), cy + Math.sin(a) * (R + 14)); x.stroke(); }
  const now = d ? d.tps || 0 : 0, most = Math.max(100, ...(d ? d.models : []).map(q => (q.usual || 0) * (q.seats || 1)));
  ring(R - 2, 0, TAU, 5, C.tk, 1); ring(R - 2, -Math.PI / 2, -Math.PI / 2 + TAU * Math.min(1, now / most), 5, C.m, 1);
  for (const a of [0, 2.09, 4.19]) ring(R + 20, a - t * .5, a - t * .5 + 1.1, 2, C.t, .9);
  const pu = t % 2.4 / 2.4;
  if (now) ring(R + pu * 90, 0, TAU, 2, C.m, .5 * (1 - pu));
  x.globalAlpha = 1; x.fillStyle = C.fg; x.textAlign = "center"; x.textBaseline = "middle";
  // an empty map has its own sentence here
  if (Object.keys(m.P).length) {
    x.font = `600 ${Math.round(R * .5)}px ${C.font}`; x.fillText(Dash.fmtN(d ? d.tps : null), cx, cy - 5);
    x.font = `11px ${C.font}`; x.fillStyle = C.dim; x.fillText("tokens/s", cx, cy + R * .36);
  }
  x.globalCompositeOperation = "lighter"; x.lineCap = "round";
  each(m, t, 120, (l, s) => { const g2 = sprite(C[l.k]), al = on(l) ? 1 : .12;
    for (let k = 0; k < 9; k++) { const q = along(l.p, s - k * 5), z = 13 - k * 1.2; x.globalAlpha = al * (1 - k / 9); x.drawImage(g2, q[0] - z / 2, q[1] - z / 2, z, z); }
    const h = along(l.p, s); x.globalAlpha = al; x.fillStyle = "#fff"; x.beginPath(); x.arc(h[0], h[1], 1.7, 0, TAU); x.fill(); });
  x.globalCompositeOperation = "source-over";
}

// ---- Night City: a tower for each box, as high as it is busy ----------------------------------------
function cityPlaces(g0, W, H, now) {
  const g = noServices(g0), zig = W >= 1050, w = zig ? 104 : Math.min(116, (W - 8) / 5 - 6), off = zig ? 52 : 0;
  const x0 = w / 2 + 4 + off, pitch = (W - 2 * x0) / 4, KINDS = ["client", "persona", "model", "tool", "ref"];
  const from = k => H * (k === "model" ? .46 : .3), span = k => H * .95 - 12 - from(k), need = zig ? 40 : 76, caps = {};
  for (const k of KINDS) caps[k] = Math.max(2, Math.floor(span(k) / need) + 1);
  const f = fold(g, caps), P = {};
  KINDS.forEach((k, c) => {
    const ns = f.nodes.filter(n => n.kind === k), big = k === "model", st = span(k) / Math.max(1, ns.length - 1), most = Math.max(1, ...ns.map(n => n.n || 0));
    ns.forEach((n, i) => {
      const y = ns.length > 1 ? from(k) + st * i : from(k) + span(k) / 2, above = ns.length > (zig ? 2 : 1) ? (zig ? 2 : 1) * st - (big ? 62 : 56) : H;
      const want = big ? 34 + 112 * Math.sqrt((n.n || 0) / most) : 18 + 46 * Math.sqrt((n.n || 0) / most), h = Math.max(8, Math.min(want, above, y - 46));
      P[n.key] = {...n, w, x: x0 + pitch * c + (i % 2 ? 1 : -1) * off, y, h, r: big ? 28 : 18, ly: y - h - 28};
    });
  });
  const most = thick(f);
  const links = f.edges.filter(q => P[q.a] && P[q.b]).map(q => {
    const a = P[q.a], b = P[q.b], dx = b.x - a.x, dy = b.y - a.y, u = (dx + 2 * dy) / 2, s = mark(q.a + q.b) % 2;
    // streets run along the two directions of the ground; more, shorter blocks until they stay on it
    const walk = n => { const pts = [[a.x, a.y]]; let X = a.x, Y = a.y;
      for (let j = 0; j < n; j++) { const one = [u / n, .5], two = [(dx - u) / n, -.5];
        for (const z of s ? [one, two] : [two, one]) { X += z[0]; Y += z[0] * z[1]; pts.push([X, Y]); } }
      return pts; };
    let pts = walk(1);
    const off = pts => pts.some(z => z[1] < 34 || z[1] > H - 8 || z[0] < 4 || z[0] > W - 4);
    for (let n = 2; n < 13 && off(pts); n++) pts = walk(n);
    if (off(pts)) pts = [[a.x, a.y], [b.x, b.y]];
    return {a: q.a, b: q.b, k: q.k, n: q.n, v: 1 + 49 * q.n / most, live: recent(q, now), p: poly(pts)};
  });
  return {P, links};
}
function cityDraw(x, m, t, C, lit, o) {
  const {W, H} = o, on = l => !lit || lit.has(l.a) && lit.has(l.b), ph = t * 150 % (W + 500) - 250, sp = 46;
  x.lineWidth = 1;
  for (let i = -Math.ceil(2 * H / sp); i < (W + 2 * H) / sp; i++) for (const s of [1, -1]) {
    const a = i * sp, b = a + s * H * 2, near = Math.max(0, 1 - Math.abs((a + b) / 2 - ph) / 200);
    x.globalAlpha = .14 + near * .4; x.strokeStyle = near > .05 ? "#a45cff" : "#5b3a94"; x.beginPath(); x.moveTo(a, 0); x.lineTo(b, H); x.stroke();
  }
  for (const l of m.links) {
    x.globalAlpha = on(l) ? .85 : .25; x.strokeStyle = "#0a0414"; x.lineWidth = 9; trace(x, l.p); x.stroke();
    x.globalAlpha = on(l) ? LOOKS.city.ink : .1; x.strokeStyle = C[l.k]; x.lineWidth = 1.4 + Math.sqrt(l.v) * .35; trace(x, l.p); x.stroke();
  }
  x.globalCompositeOperation = "lighter";
  each(m, t, 95, (l, s) => { const car = (at, dir, c) => {
      const q = along(l.p, at), b = along(l.p, at - dir * 12), nx = -Math.sin(q[2]) * dir * 3.2, ny = Math.cos(q[2]) * dir * 3.2;
      x.globalAlpha = on(l) ? 1 : .12; x.strokeStyle = c; x.lineWidth = 2.6; x.beginPath(); x.moveTo(b[0] + nx, b[1] + ny); x.lineTo(q[0] + nx, q[1] + ny); x.stroke();
      x.drawImage(sprite(c), q[0] + nx - 9, q[1] + ny - 9, 18, 18); };
    car(s, 1, "#ffe9b8"); car(l.p.len - s, -1, C[l.k]); });
  x.globalCompositeOperation = "source-over";
  for (const p of Object.values(m.P).sort((a, b) => a.y - b.y)) {
    const c = C[p.kind === "tool" ? "t" : p.kind === "ref" ? "r" : "m"], dim = lit && !lit.has(p.key), a = p.r, b = a / 2, X = p.x, Y = p.y, h = p.h, id0 = mark(p.key);
    const face = (q, fill) => { x.beginPath(); q.forEach((z, i) => i ? x.lineTo(z[0], z[1]) : x.moveTo(z[0], z[1])); x.closePath(); x.fillStyle = fill; x.fill(); x.stroke(); };
    x.globalAlpha = dim ? .35 : 1; x.strokeStyle = c; x.lineWidth = 1.3;
    face([[X - a, Y], [X, Y + b], [X, Y + b - h], [X - a, Y - h]], "#1d1038"); face([[X + a, Y], [X, Y + b], [X, Y + b - h], [X + a, Y - h]], "#2b1750");
    face([[X - a, Y - h], [X, Y + b - h], [X + a, Y - h], [X, Y - b - h]], "#3a2068");
    const cols = a > 25 ? 4 : 3, rows = Math.floor(h / 10);
    for (let r = 1; r < rows; r++) for (let k = 0; k < cols; k++) for (let s = 0; s < 2; s++) {
      const id = id0 + r * 31 + k * 7 + s;             // a window is lit; in a busy tower they change
      if (!(p.live ? rnd(id + Math.floor(t * .5 + rnd(id) * 9)) > .42 : rnd(id) > .9)) continue;
      const px = (k + .5) / cols * a;
      x.globalAlpha = (dim ? .2 : 1) * (.5 + .5 * rnd(id + 5)); x.fillStyle = rnd(id + 1) > .35 ? c : "#ffe9b8"; x.fillRect((s ? X + px : X - px) - 1.7, Y + b - px / 2 - r * 10 - 1, 3.4, 4.4);
    }
    if (p.live && !dim) { x.globalCompositeOperation = "lighter"; x.globalAlpha = .45 + .45 * Math.sin(t * 3 + id0); x.drawImage(sprite(c), X - 13, Y - h - 13, 26, 26); x.globalCompositeOperation = "source-over"; }
  }
}

// ---- Glass: streams of light ------------------------------------------------------------------------
function glassDraw(x, m, t, C, lit) {
  const on = l => !lit || lit.has(l.a) && lit.has(l.b), day = C.light;        // in the light a stream is coloured glass with white glints in it
  m.links.forEach((l, i) => {
    const w = 3 + Math.sqrt(l.v) * 3.2, n = l.p.pts.length - 1, sway = l.live ? 7 : 0;
    l.g = sway ? poly(l.p.pts.map((q, k) => [q[0], q[1] + Math.sin(k / n * Math.PI) * Math.sin(t * .9 + i + k * .32) * sway])) : l.p;
    x.lineCap = "butt"; x.strokeStyle = C[l.k]; x.globalAlpha = on(l) ? (l.live ? day ? .72 : .5 : day ? .2 : .28) : .07; x.lineWidth = w; trace(x, l.g); x.stroke();
    x.globalAlpha = on(l) ? LOOKS.glass.ink : .07; x.lineWidth = 1.6; x.stroke();
    x.strokeStyle = day ? C[l.k] : "#ffffff"; x.lineWidth = 1; x.globalAlpha = on(l) ? .34 : .04; x.beginPath();
    l.g.pts.forEach((q, k) => k ? x.lineTo(q[0], q[1] - w / 2) : x.moveTo(q[0], q[1] - w / 2)); x.stroke();
  });
  x.lineCap = "round"; x.strokeStyle = "#ffffff";
  m.links.forEach((l, i) => { if (!l.live) return;
    x.lineWidth = Math.max(2, (3 + Math.sqrt(l.v) * 3.2) * .34); x.globalAlpha = on(l) ? .75 : .08; x.setLineDash([26, 90]); x.lineDashOffset = -t * (60 + l.v * 1.6) - i * 40;
    trace(x, l.g); x.stroke(); });
  x.setLineDash([]); x.fillStyle = "#ffffff";
  each(m, t, 55, (l, s, i, j) => { const q = along(l.g, s), r = 2 + 2.4 * rnd(i * 9 + j), y = q[1] + Math.sin(t * 2 + j * 2 + i) * Math.sqrt(l.v) * 1.2;
    x.globalAlpha = on(l) ? .9 : .1; x.beginPath(); x.arc(q[0], y, r * .55, 0, TAU); x.fill();
    x.globalAlpha *= .4; x.beginPath(); x.arc(q[0], y, r * 1.4, 0, TAU); x.fill(); });
}

// ---- Terminal: wires with bytes on them -----------------------------------------------------------------
const STEP = 9;
const wire = (a, b, q) => { const m = Math.round((a[0] + (b[0] - a[0]) * (.22 + .56 * rnd(mark(q.a + q.b)))) / STEP) * STEP; return [a, [m, a[1]], [m, b[1]], b]; };
function terminalDraw(x, m, t, C, lit, o) {
  const {W, H} = o, on = l => !lit || lit.has(l.a) && lit.has(l.b), hex = "0123456789ABCDEF";
  x.font = `11px ${C.font}`; x.textAlign = "center"; x.textBaseline = "middle"; x.lineCap = "butt"; x.lineJoin = "miter";
  x.fillStyle = C.ln; x.globalAlpha = .8;
  for (let a = STEP; a < W; a += STEP * 4) for (let b = STEP; b < H; b += STEP * 3) x.fillRect(a, b, 1.2, 1.2);
  for (const l of m.links) { x.globalAlpha = on(l) ? LOOKS.terminal.ink : .13; x.strokeStyle = C[l.k]; x.lineWidth = l.v > 20 ? 2 : 1; x.setLineDash(l.live ? [] : [3, 5]); trace(x, l.p); x.stroke(); }
  x.setLineDash([]);
  each(m, t, 150, (l, s, i) => { const h = Math.floor(s / STEP), n = Math.floor(l.p.len / STEP);
    for (let k = 0; k < 7; k++) { const z = h - k; if (z < 1 || z > n - 1) continue;
      const q = along(l.p, z * STEP); x.globalAlpha = (on(l) ? 1 : .12) * (1 - k / (C.light ? 16 : 8)); x.fillStyle = C.nb; x.fillRect(q[0] - 4.5, q[1] - 6, 9, 12);
      x.fillStyle = k ? C[l.k] : C.light ? C.fg : "#ffffff"; x.fillText(k ? hex[Math.floor(rnd(z * 3 + i + Math.floor(t * 6)) * 16)] : "\u2588", q[0], q[1]); } });
  const y = t * 70 % (H + 80) - 40;
  x.fillStyle = C.ac; for (let k = 0; k < 40; k += 4) { x.globalAlpha = .07 * k / 40; x.fillRect(0, y - 40 + k, W, 4); }
}

// ---- Metro: a line for each of the five busiest personas ---------------------------------------------------
/* A line runs from the program that asks most, over the persona, to its busiest model and that model's service;
   a branch of the same colour goes to its busiest tool and the data of that. Every other way is a grey footpath,
   so nothing that happened is missing. Lines at one station lie side by side. */
// the five lines on paper and at night: told apart by colour-blind people too, and at least 3 to 1 on the panel
const LINES = {light: ["#ef6306", "#0635ef", "#049f9f", "#7e3725", "#0692ef"], dark: ["#fa8d2e", "#3e6cea", "#59c0af", "#aa6741", "#47b8f0"]}, FOOT = "#7d8b99";
// a train: its body, the edge of it, its windows, its lamp
const TRAIN = {light: ["#14202b", "", "#ffffff", "#ffd84d"], dark: ["#0d151d", "#e6edf4", "#ffe39a", "#ffffff"]};
function metroPlaces(g, W, H, now) {
  const {f, P} = columns(g, W, H, {box: 58}), most = thick(f), id = q => q.a + ">" + q.b + ">" + q.k;
  const out = {}, into = {};
  for (const q of f.edges) if (P[q.a] && P[q.b]) { (out[q.a] = out[q.a] || []).push(q); (into[q.b] = into[q.b] || []).push(q); }
  const best = (qs, kind, end) => (qs || []).filter(q => P[q[end]].kind === kind).sort((a, b) => !!P[a[end]].more - !!P[b[end]].more || b.n - a.n || (a.a + a.b < b.a + b.b ? -1 : 1))[0];
  // who has a line: a persona, or a program that asks a model or a tool without one
  const owners = f.nodes.filter(n => n.kind === "persona" || n.kind === "client" && (out[n.key] || []).some(q => P[q.b].kind !== "persona"))
    .filter(n => out[n.key] && !n.more).sort((a, b) => (b.kind === "persona") - (a.kind === "persona") || (b.n || 0) - (a.n || 0) || (a.key < b.key ? -1 : 1)).slice(0, LINES.light.length).sort((a, b) => P[a.key].y - P[b.key].y);
  const ways = [], used = new Set();
  owners.forEach((o, i) => {
    const a = o.kind === "persona" ? best(into[o.key], "client", "a") : null, md = best(out[o.key], "model", "b"), sv = md && best(out[md.b], "backend", "b");
    const tl = best(out[o.key], "tool", "b"), rf = tl && best(out[tl.b], "ref", "b") || !tl && best(out[o.key], "ref", "b");
    for (const w of [[a, md, sv], [tl, rf]]) { const qs = w.filter(Boolean); if (qs.length) { ways.push({i, qs}); qs.forEach(q => used.add(id(q))); } }
  });
  for (const p of Object.values(P)) p.ln = [];
  for (const w of ways) for (const q of w.qs) for (const k of [q.a, q.b]) if (!P[k].ln.includes(w.i)) P[k].ln.push(w.i);
  for (const p of Object.values(P)) { p.ln.sort((a, b) => a - b); p.y += 15;
    p.gap = p.ln.length > 1 ? Math.max(3, Math.min(11, (p.step - 48) / (p.ln.length - 1))) : 0; p.half = (p.ln.length - 1) * p.gap / 2; if (p.half < 0) p.half = 0;
    p.ly = p.y - p.half - 25; }
  // the first name of a column keeps the edge, also in a low map
  for (const p of Object.values(P)) if (p.ly < 18) { p.y += 18 - p.ly; p.ly = 18; }
  const lane = (k, i) => { const p = P[k], j = p.ln.indexOf(i); return [p.x, p.y + (j < 0 ? 0 : j * p.gap - p.half)]; };
  const track = (a, b) => { const dx = b[0] - a[0], d = Math.abs(b[1] - a[1]), s = Math.max(dx * .3, (dx - d) / 2); return d < 1 ? [a, b] : [a, [a[0] + s, a[1]], [b[0] - s, b[1]], b]; };
  const base = q => ({a: q.a, b: q.b, k: q.k, n: q.n, v: 1 + 49 * q.n / most, live: recent(q, now)}), links = [], trains = [];
  for (const q of f.edges) if (P[q.a] && P[q.b] && !used.has(id(q))) links.push({...base(q), foot: true, p: poly(track(lane(q.a, -1), lane(q.b, -1)))});
  for (const w of ways) {
    const pts = [], stops = [];
    for (const q of w.qs) { const seg = track(lane(q.a, w.i), lane(q.b, w.i)); links.push({...base(q), line: w.i, p: poly(seg)});
      if (!pts.length) { pts.push(seg[0]); stops.push(0); } pts.push(...seg.slice(1)); stops.push(pts.length - 1); }
    const p = poly(pts);
    trains.push({i: w.i, p, stops: stops.map(k => p.d[k]), keys: w.qs.flatMap(q => [q.a, q.b]), live: w.qs.some(q => recent(q, now))});
  }
  return {P, links, trains};
}
function metroDraw(x, m, t, C, lit) {
  const on = l => !lit || lit.has(l.a) && lit.has(l.b), hue = LINES[C.light ? "light" : "dark"], [body, edge, pane, lamp] = TRAIN[C.light ? "light" : "dark"];
  x.strokeStyle = FOOT; x.lineWidth = 1.6; x.setLineDash([2, 5]);
  for (const l of m.links) if (l.foot) { x.globalAlpha = on(l) ? LOOKS.metro.ink : .12; trace(x, l.p); x.stroke(); }
  x.setLineDash([]);
  for (const l of m.links) if (!l.foot) { x.globalAlpha = on(l) ? 1 : .14; x.strokeStyle = C.pn; x.lineWidth = 9; trace(x, l.p); x.stroke(); x.strokeStyle = hue[l.line]; x.lineWidth = 6; trace(x, l.p); x.stroke(); }
  x.fillStyle = C.fg;                                                // somebody walks
  each({links: m.links.filter(l => l.foot)}, t, 60, (l, s) => { const q = along(l.p, s); x.globalAlpha = on(l) ? 1 : .12; x.beginPath(); x.arc(q[0], q[1], 2.6, 0, TAU); x.fill(); });
  for (const p of Object.values(m.P)) { x.globalAlpha = lit && !lit.has(p.key) ? .25 : 1; x.beginPath(); x.arc(p.x, p.y - p.half, 7, Math.PI, 0); x.arc(p.x, p.y + p.half, 7, 0, Math.PI); x.closePath();
    x.fillStyle = C.pn; x.fill(); x.strokeStyle = C.fg; x.lineWidth = 3; x.stroke(); }
  for (const l of m.trains) { if (!l.live) continue;
    const n = l.stops.length - 1, ok = !lit || l.keys.every(k => lit.has(k)), z = (t * .34 + l.i * .37) % n, k = Math.floor(z), f = Math.min(1, (z - k) / .8), e = f * f * (3 - 2 * f);
    const s = l.stops[k] + (l.stops[k + 1] - l.stops[k]) * e;
    if (f === 1) { const w = (z - k - .8) / .2, q = along(l.p, s); x.globalAlpha = (ok ? .6 : .05) * (1 - w); x.strokeStyle = hue[l.i]; x.lineWidth = 3; x.beginPath(); x.arc(q[0], q[1], 11 + w * 12, 0, TAU); x.stroke(); }
    for (let c = 2; c >= 0; c--) { const q = along(l.p, s - c * 17 + 17); x.save(); x.translate(q[0], q[1]); x.rotate(q[2]); x.globalAlpha = ok ? 1 : .12;
      x.fillStyle = body; x.beginPath(); if (x.roundRect) x.roundRect(-8, -6, 16, 12, c ? 3 : 5); else x.rect(-8, -6, 16, 12); x.fill(); if (edge) { x.strokeStyle = edge; x.lineWidth = 1.5; x.stroke(); }
      x.fillStyle = c ? pane : lamp; x.fillRect(c ? -5 : 1, -3, c ? 4 : 5, 6); if (c) x.fillRect(1, -3, 4, 6); x.restore(); } }
}

// ---- the six ---------------------------------------------------------------------------------------------------
const small = [["usage", 3, 2], ["health", 3, 2], ["slots", 3, 2], ["latency", 3, 2]], last = [["spend", 3, 2], ["memory", 3, 2], ["queue", 3, 2], ["log", 3, 2]];
// ink: how strongly the core of a line is drawn, at least 3 to 1 on the panel (held by a test)
Object.assign(LOOKS, {
  reactor: {name: "Reactor", say: "everything around a dial", modes: ["dark"], places: reactorPlaces, draw: reactorDraw, ink: .75,
    def: [["models", 3, 3], ["flow", 6, 6], ["reqs", 3, 3], ["tps", 3, 3], ["data", 3, 3], ["tools", 6, 3], ["log", 3, 3], ["queue", 3, 3], ...small, ["spend", 6, 2], ["memory", 6, 2]],
    pic: '<circle cx="36" cy="22" r="8" class="m"/><circle cx="36" cy="22" r="14" class="ac" stroke-dasharray="3 3"/><path class="t" d="M6 10Q26 12 28 20M66 10Q46 12 44 20"/><path class="r" d="M6 36Q26 32 28 24M66 36Q46 32 44 24"/>'},
  city: {name: "Night City", say: "a town whose towers grow with the work", modes: ["dark"], places: cityPlaces, draw: cityDraw, ink: .8,
    def: [["flow", 12, 6], ["reqs", 4, 3], ["tps", 4, 3], ["models", 4, 3], ["tools", 6, 3], ["data", 3, 3], ["log", 3, 3], ...small, ["spend", 4, 2], ["memory", 4, 2], ["queue", 4, 2]],
    pic: '<path class="m f" d="M12 38V20l6-3 6 3v18l-6 3zM30 40V10l7-4 7 4v30l-7 3z"/><path class="t f" d="M50 38V24l5-3 5 3v14l-5 3z"/><path class="r" d="M4 42 30 30M44 34l22 8"/>'},
  glass: {name: "Glass", say: "round, streams of light", modes: ["dark", "light"], places: (g, W, H, now) => places(g, W, H, now, {box: 42}), draw: glassDraw, ink: .8,
    def: [["flow", 8, 6], ["reqs", 4, 3], ["tps", 4, 3], ["models", 4, 3], ["tools", 4, 3], ["data", 4, 3], ...small, ...last],
    pic: '<path class="m" stroke-width="6" stroke-opacity=".7" d="M6 12C30 12 40 20 66 14"/><path class="t" stroke-width="4" stroke-opacity=".7" d="M6 14C30 20 40 38 66 34"/><path class="fg" stroke-dasharray="6 9" d="M6 12C30 12 40 20 66 14"/><rect class="fg" x="26" y="26" width="20" height="9" rx="4.5"/>'},
  terminal: {name: "Terminal", say: "wires with bytes", modes: ["dark", "light"], compact: true, places: (g, W, H, now) => places(g, W, H, now, {path: wire}), draw: terminalDraw, ink: .75,
    def: [["flow", 6, 6], ["reqs", 3, 3], ["log", 3, 3], ["models", 3, 3], ["tps", 3, 3], ["tools", 6, 3], ["data", 3, 3], ["queue", 3, 3], ...small, ["spend", 6, 2], ["memory", 6, 2]],
    pic: '<path class="m" d="M6 12h18v12h20v-10h22"/><path class="t" d="M6 34h26V24M44 34h22"/><path class="ac" d="m8 20 4 3-4 3M15 27h7"/><rect class="r" x="44" y="28" width="14" height="10"/>'},
  metro: {name: "Metro", say: "a map of lines and stations", modes: ["light", "dark"], places: metroPlaces, draw: metroDraw, ink: 1,
    def: [["flow", 12, 7], ["reqs", 6, 3], ["tools", 6, 3], ["tps", 4, 3], ["models", 4, 3], ["data", 4, 3], ...small, ...last],
    pic: '<path class="m" stroke-width="4" d="M6 12h18l12 12h30"/><path class="t" stroke-width="4" d="M6 34h22l10-10"/><circle class="fg st" cx="38" cy="24" r="4"/><circle class="fg st" cx="8" cy="12" r="3.4"/><circle class="fg st" cx="8" cy="34" r="3.4"/><circle class="fg st" cx="64" cy="24" r="3.4"/>'},
});
Dash.LINES = LINES;
if (typeof module !== "undefined" && module.exports) module.exports = Dash;
})(typeof window === "undefined" ? globalThis : window);
