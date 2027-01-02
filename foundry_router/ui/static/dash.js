/* The live dashboard (v0.181.402, docs/DASHBOARD.md): a moving map of the traffic and panels
   with graphs, from one answer of the router (GET /admin/api/dash).

   Two halves. The first is plain functions: what a layout is, what a click does to it (act), where
   the boxes of the map stand, and the HTML of every part. They touch no page, so the tests run
   them in Node. The second half (mount) puts them on the page, asks for the data and draws.
   Every name that comes from data goes through esc(). */
(function (root) {
"use strict";
const esc = s => String(s == null ? "" : s).replace(/[&<>"']/g,
  c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));

const dict = o => Object.assign(Object.create(null), o);   // a name like "constructor" finds nothing in it
const PANELS = dict({flow: "Live traffic", reqs: "Requests right now", tps: "Writing speed, last 10 minutes",
  models: "Models", tools: "Tools (MCP), last 24 hours", data: "Reference data, last 24 hours",
  usage: "Subscription use", health: "Services", slots: "Studio slots", latency: "Wait for the first word",
  spend: "Tokens by persona, last 24 hours", memory: "Memory and disk", queue: "Sprint queue",
  log: "What just happened", cache: "Cached share, 30 days"});
const PARTS = dict({menu: "Router menu", title: "Title", speed: "Speed number", motion: "Motion button",
  chips: "Traffic filters", min: "Minimize buttons", style: "Style button", mode: "Light and dark button", tick: "Ticker (Terminal style)", pages: "Page buttons"});
const LAYERS = {m: "Models", t: "Tools", r: "Reference data"};
const WIDTHS = [["S", 3], ["M", 4], ["L", 6], ["XL", 12]];
const SECTIONS = dict({layouts: "Layouts", space: "Spacing", data: "Data to show", parts: "Top of the page and buttons",
  panels: "Panels: switch them on or off, and set width and height", keys: "This browser", all: "For every browser"});
const FULL = [["flow", 7, 6], ["reqs", 5, 3], ["tps", 5, 3], ["models", 4, 3], ["tools", 4, 3], ["data", 4, 3],
  ["usage", 3, 2], ["health", 3, 2], ["slots", 3, 2], ["latency", 3, 2], ["spend", 3, 2], ["memory", 3, 2],
  ["queue", 3, 2], ["log", 3, 2]];
/* Panels that are in no layout until somebody adds them under Customize, also not by "Show everything". */
const EXTRA = [["cache", 4, 3]];
const lay = (panels, more) => ({panels: panels.map(p => [...p]), mini: [], tall: null, gone: [], off: [], compact: false,
  wall: false, ...more});
/* A height of 0 rows: as high as its content, and as its neighbours in the row. The map has no content to go by: six rows. */
const MOST = 24, MAP_ROWS = 6;
const fits = panels => panels.map(([id, w]) => [id, w, 0]);
const ready = (panels, more) => lay(fits(panels), more);
/* The looks: Forge here, the other five in dash_looks.js. {name, say, modes, def, compact, places, draw, pic}
   modes: the versions it has, "light" and "dark"; the first is the one it was drawn in. */
const LOOKS = dict();
const FIRST = "forge";
/* What holds where nobody chose light or dark. "own": as each look was drawn. The router's word (dash_store.MODE_START)
   replaces what stands in state() as soon as it was read. */
const MODES = dict({own: "As each style was drawn", light: "Light", dark: "Dark", device: "Same as the device"});
const READY = dict({                                           // every look has its own order for everything
  "Everything": l => { const k = LOOKS[l] || {}; return ready(k.def || FULL, {compact: !!k.compact}); },
  "Speed": () => ready([["flow", 8, 6], ["tps", 4, 3], ["models", 4, 3], ["reqs", 4, 3], ["latency", 4, 3], ["memory", 4, 3]]),
  "Tools and data": () => ready([["flow", 8, 6], ["tools", 4, 3], ["data", 4, 3], ["log", 6, 3], ["reqs", 6, 3]]),
  "Sprints": () => ready([["queue", 6, 3], ["slots", 6, 3], ["reqs", 4, 3], ["log", 4, 3], ["usage", 4, 3], ["flow", 12, 6]]),
  "Wall screen": () => ready([["flow", 12, 7], ["tps", 4, 3], ["models", 4, 3], ["usage", 4, 3]], {wall: true}),
});
const START = "Everything";
/* The detail pages (dash_deep.js, v0.181.408): {name, say, panels: [[id, w, h]], open(at, arg), key(at), asks(S, got), first(S, got, d),
   act(S, what, arg)}. They stand in the same grid as the dashboard's panels, with the same buttons; what is minimized there is S.tuck.
   DEEP holds the names of their panels. */
const VIEWS = dict(), DEEP = dict();
const nameOf = id => PANELS[id] || DEEP[id] || "";
/* A layout has two arrangements, {panels, mini}: its own for a wide window, and `tall`. While nobody changed the one for a tall
   window (null), it is worked out of the other: the map across the top, the rest in rows that fill the width. */
const TWO = ["reqs", "tps", "models", "tools", "queue", "log", "cache"];          // two of these fill a row, three of the others
function tallOf(l) {
  const out = [], rest = [];
  let row = [], sum = 0;
  const close = () => { row.forEach(p => { p[1] = 12 / row.length; }); row = []; sum = 0; };
  for (const [id, , h] of l.panels) {
    if (id === "flow") { out.push([id, 12, h]); continue; }
    const p = [id, 6, h], w = TWO.includes(id) ? 6 : 4;
    rest.push(p);
    if (l.mini.includes(id)) continue;
    if (sum + w > 12) close();
    row.push(p); sum += w;
  }
  if (row.length) close();
  return {panels: [...out, ...rest], mini: [...l.mini]};
}
const side = S => S.tall ? S.lay.tall || tallOf(S.lay) : S.lay;
const panelsOf = S => VIEWS[S.view] ? VIEWS[S.view].panels : side(S).panels;
const minis = S => VIEWS[S.view] ? S.tuck : side(S).mini;

// ---- small words ---------------------------------------------------------------------------
const num = v => typeof v === "number" && isFinite(v);
function fmtN(v) {
  if (!num(v)) return "–";
  const a = Math.abs(v);
  if (a < 1000) return String(a < 10 && v % 1 ? Math.round(v * 10) / 10 : Math.round(v));
  if (a < 999500) return (v / 1e3).toFixed(a < 9950 ? 1 : 0) + "k";
  if (a < 999.5e6) return (v / 1e6).toFixed(a < 9.95e6 ? 1 : 0) + "M";
  return (v / 1e9).toFixed(1) + "B";
}
function fmtMs(v) {
  if (!num(v)) return "–";
  if (v < 1000) return Math.round(v) + " ms";
  if (v < 60000) return (v / 1000).toFixed(v < 9950 ? 1 : 0) + " s";
  return fmtDur(v / 1000);
}
function fmtDur(s, short) {
  if (!num(s)) return "–";
  s = Math.max(0, Math.round(s));
  if (s < 60) return s + " s";
  if (s < 3600) return Math.floor(s / 60) + " min";
  if (s < 86400) return Math.floor(s / 3600) + " h" + (short ? "" : " " + (Math.floor(s / 60) % 60) + " min");
  return Math.floor(s / 86400) + " d" + (short ? "" : " " + (Math.floor(s / 3600) % 24) + " h");
}
function fmtB(v) {
  if (!num(v)) return "–";
  const u = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (v >= 1000 && i < 4) { v /= 1024; i++; }
  return (v < 10 && i ? v.toFixed(1) : Math.round(v)) + " " + u[i];
}
const clock = t => { const d = new Date(t * 1000), z = n => String(n).padStart(2, "0");
  return `${z(d.getHours())}:${z(d.getMinutes())}:${z(d.getSeconds())}`; };
const many = (n, one, more) => `${fmtN(n)} ${n === 1 ? one : more || one + "s"}`;
const pct = v => Math.max(0, Math.min(100, num(v) ? v : 0));

// ---- the state of the page, and what a click does to it ------------------------------------
/* lay: the layout shown (kept on the router when it is saved); name: which one it is; dirty: it
   was changed since. bare, run, edit, shut and sel belong to this browser. view: the detail page that is open ("" is the
   dashboard), at: what is chosen on them, tuck: what is minimized there. tall: the window is higher than it is wide. */
function state(o) {
  return {name: START, lay: READY[START](), dirty: false, bare: false, run: true, edit: false, shut: {}, sel: "", nokey: false, look: "", std: FIRST, styles: false, view: "", at: {}, tuck: [], all: [], tall: false,
    modes: {}, stdMode: "own", wide: "", stdWide: false, device: "dark", page: {now: "dark", device: false}, ...o};
}
/* The look that is shown: this browser's own choice, else the router's, else Forge. */
const seen = S => LOOKS[S.look] ? S.look : LOOKS[S.std] ? S.std : FIRST;
/* The version that is shown of a look: this browser's choice for it, else the router's, else the one it was drawn in.
   Forge is the look of the router's whole page, so there it is the page's own theme. device and page say how those are now. */
function mode(S, k) {
  k = k || seen(S);
  const all = LOOKS[k].modes, want = k === FIRST ? S.page.now : S.modes[k] || S.stdMode, m = want === "device" ? S.device : want;
  return all.includes(m) ? m : all[0];
}
/* The style on the router's other pages too: this browser's own choice, else the router's. */
const wide = S => S.wide ? S.wide === "on" : S.stdWide;
const onPages = S => wide(S) && seen(S) !== FIRST ? {look: seen(S), mode: mode(S)} : null;
/* What the button and the row ask for: "" gives the choice up; null when there is nothing to choose. */
const asked = (S, cmd) => { const all = LOOKS[seen(S)].modes, arg = cmd === "flip" ? (mode(S) === "dark" ? "light" : "dark") : cmd.slice(5);
  return all.length > 1 && (arg === "" ? seen(S) !== FIRST : arg !== "own" && MODES[arg]) ? arg : null; };
/* Another look; a ready-made layout nobody changed follows it. */
function relook(S, more) {
  const T = {...S, ...more};
  return seen(T) !== seen(S) && !S.dirty && READY[S.name] ? {...T, lay: READY[S.name](seen(T))} : T;
}
const copy = l => lay(l.panels || [], {mini: [...l.mini || []], gone: [...l.gone || []], off: [...l.off || []],
  compact: !!l.compact, wall: !!l.wall, tall: l.tall ? {panels: l.tall.panels.map(p => [...p]), mini: [...l.tall.mini || []]} : null});
/* A layout from the router or from this browser's store, with what this page knows of it. One without `tall` is from before
   v0.181.427, when nobody could set a height. */
function known(l) {
  if (!l || !Array.isArray(l.panels)) return null;
  try { return sorted(l); } catch (e) { return null; }       // damaged: the next copy, or the layout of the start
}
function sorted(l) {
  const old = !("tall" in l), out = copy({...l, tall: l.tall && Array.isArray(l.tall.panels) ? l.tall : null});
  const size = (v, a, b, or) => Math.max(a, Math.min(b, Math.round(v) || or));
  for (const x of out.tall ? [out, out.tall] : [out]) {
    const seen = dict();
    x.panels = x.panels.filter(p => PANELS[p[0]] && !seen[p[0]] && (seen[p[0]] = 1))
      .map(([id, w, h]) => [id, size(w, 3, 12, 3), size(h, 0, MOST, 0)]);
    x.mini = x.mini.filter(y => PANELS[y]);
  }
  if (old) out.panels = fits(out.panels);
  out.gone = out.gone.filter(x => PARTS[x]);
  out.off = out.off.filter(x => typeof x === "string");
  return out;
}
/* The same for the page of a release before v0.181.427, which finds it in this browser after the router went back. */
const before = l => { const {tall, ...o} = copy(l); return {...o, panels: o.panels.map(([id, w, h]) => [id, w, Math.min(9, h || usual(id)[2])])}; };
const flip = (a, x) => a.includes(x) ? a.filter(y => y !== x) : [...a, x];
const usual = id => { const p = [...FULL, ...EXTRA].find(z => z[0] === id); return [...p]; };
const fresh = (S, id) => S.tall ? tallOf({panels: fits([usual(id)]), mini: [id]}).panels[0] : fits([usual(id)])[0];      // one that is switched on

/* The page an address names, and the address of a page: ["journey", "r1"]. */
function turnTo(S, parts) {
  const [v, arg] = parts || [], V = VIEWS[v];
  if (S.view && S.view !== v && S.at.play) S = {...S, at: {...S.at, play: false}};
  return !V ? S.view ? {...S, view: ""} : S : {...S, view: v, sel: "", at: arg ? V.open(S.at, arg) : S.at};
}
const placeOf = S => { const V = VIEWS[S.view], k = V && V.key(S.at); return V ? k ? [S.view, k] : [S.view] : []; };

function act(S, cmd, saved) {
  const i = cmd.indexOf(":"), what = i < 0 ? cmd : cmd.slice(0, i), arg = i < 0 ? "" : cmd.slice(i + 1);
  if (what === "page") return arg === S.view ? S : turnTo(S, [arg]);
  if (what === "open") { const j = arg.indexOf(":"); return VIEWS[arg.slice(0, j)] ? turnTo(S, [arg.slice(0, j), arg.slice(j + 1)]) : S; }
  if (VIEWS[S.view]) {
    const t = S.tuck, there = VIEWS[S.view].panels.some(p => p[0] === arg);
    if (what === "mini") return there && !t.includes(arg) ? {...S, tuck: [...t, arg]} : S;
    if (what === "restore") return t.includes(arg) ? {...S, tuck: t.filter(x => x !== arg)} : S;
    if (what === "all") return there ? {...S, all: S.all.includes(arg) ? S.all.filter(x => x !== arg) : [...S.all, arg]} : S;
    if (what === "restoreall") return {...S, tuck: t.filter(x => !VIEWS[S.view].panels.some(p => p[0] === x))};
    const T = VIEWS[S.view].act(S, what, arg);
    if (T) return T;
  }
  const L = copy(S.lay), E = S.tall ? L.tall || tallOf(L) : L, at = id => E.panels.findIndex(p => p[0] === id);      // E: the arrangement that is shown
  const changed = more => ({...S, lay: L, dirty: true, ...more});
  const placed = more => { if (S.tall) L.tall = E; return changed(more); };
  const shown = l => ({...S, lay: l, dirty: false, sel: "", bare: l.wall ? true : S.bare});
  switch (what) {
    case "all": if (!arg) break;
      return HERE[arg] ? {...S, all: flip(S.all, arg)} : S;
    case "edit": return {...S, edit: !S.edit};
    case "bare": return {...S, bare: !S.bare};
    case "run": return {...S, run: !S.run};
    case "sel": return {...S, sel: S.sel === arg ? "" : arg};
    case "fold": return SECTIONS[arg] ? {...S, shut: {...S.shut, [arg]: !S.shut[arg]}} : S;
    case "wide": return {...S, wide: wide(S) ? "off" : "on"};
    case "styles": return {...S, styles: !S.styles};
    case "look": return arg && !LOOKS[arg] ? S : relook(S, {look: arg});
    case "flip": case "mode": { const m = asked(S, cmd), k = seen(S), modes = {...S.modes};
      if (m === null || k === FIRST) return S;               // the page's own theme is changed by the page
      if (m) modes[k] = m; else delete modes[k];
      return {...S, modes}; }
    case "ready": return READY[arg] ? {...shown(READY[arg](seen(S))), name: arg} : S;
    case "load": { const l = known(((saved || []).find(x => x.name === arg) || {}).layout);
      return l ? {...shown(l), name: arg} : S; }
    case "nokey": return {...S, nokey: !S.nokey};
    case "undo": { const l = READY[S.name] ? READY[S.name](seen(S)) : known(((saved || []).find(x => x.name === S.name) || {}).layout);
      return l ? {...S, lay: l, dirty: false, sel: ""} : S; }        // it is not there any more: nothing is taken back
    case "roomy": L.compact = false; return changed();
    case "compact": L.compact = true; return changed();
    case "off": L.off = flip(L.off, arg); return changed({sel: ""});
    case "gone": if (!PARTS[arg]) return S; L.gone = flip(L.gone, arg); return changed(arg === "style" ? {styles: false} : undefined);
    case "panel": if (!PANELS[arg]) return S;
      E.mini = E.mini.filter(x => x !== arg);
      if (at(arg) >= 0) E.panels.splice(at(arg), 1); else E.panels.push(fresh(S, arg));
      return placed();
    case "width": { const [id, w] = arg.split(":");
      if (!PANELS[id] || !WIDTHS.some(z => z[1] === +w)) return S;
      if (at(id) < 0) E.panels.push(fresh(S, id));
      E.panels[at(id)][1] = +w; E.mini = E.mini.filter(x => x !== id);
      return placed(); }
    case "size": { const [id, w, h] = arg.split(":"), ok = (v, a, b) => /^\d+$/.test(v) && +v >= a && +v <= b;
      if (!PANELS[id] || !ok(w, 3, 12) || !ok(h, 0, MOST)) return S;
      if (at(id) < 0) E.panels.push(fresh(S, id));
      const p = E.panels[at(id)], on = E.mini.includes(id);
      if (p[1] === +w && p[2] === +h && !on) return S;
      p[1] = +w; p[2] = +h; E.mini = E.mini.filter(x => x !== id);
      return placed(); }
    case "back": case "fwd": { const d = what === "fwd" ? 1 : -1, a = at(arg);
      let b = a + d;                          // over a minimized one: it is not to be seen
      while (E.panels[b] && E.mini.includes(E.panels[b][0])) b += d;
      if (a < 0 || !E.panels[b]) return S;
      [E.panels[a], E.panels[b]] = [E.panels[b], E.panels[a]];
      return placed(); }
    case "drop": { const [from, to] = arg.split(":"), a = at(from), b = at(to);
      if (a < 0 || b < 0 || a === b) return S;
      const [p] = E.panels.splice(a, 1);
      E.panels.splice(b, 0, p);
      return placed(); }
    case "mini": if (at(arg) < 0 || E.mini.includes(arg)) return S; E.mini.push(arg); return placed({sel: ""});
    case "restore": if (!E.mini.includes(arg)) return S; E.mini = E.mini.filter(x => x !== arg); return placed();
    case "restoreall": E.mini = []; return placed();
  }
  if (cmd !== "all") return S;
  E.mini = []; L.gone = []; L.off = [];                    // order and widths stay
  for (const p of FULL) if (at(p[0]) < 0) E.panels.push(fresh(S, p[0]));
  return placed({shut: {}, bare: false});
}
const movable = S => !S.bare && !S.view;                   // by hand: not without controls, not on a detail page
const HOLD = 400, SLIP = 6, UNDO = 8000;                  // a long press (ms), a drag and no click (px), how long Undo stays (ms)
const visible = S => panelsOf(S).filter(p => !minis(S).includes(p[0]));

// ---- how large a panel is, and where it stands ---------------------------------------------
/* The grid has 12 columns; a row is 84 px and the gap, in 8 steps. */
const STEPS = 8, PHONE = 640, ROWS_LEAST = 2, MORE = 30;
/* The width in px under which a panel cannot be read: there it takes more columns than were chosen. */
const NEED = dict({flow: 590, tools: 330, models: 270, reqs: 270, log: 270, tps: 230, cache: 230, "j-list": 250, "j-steps": 480, "t-hours": 480});
/* So many rows of a list make the height of a panel that fits its content; the rest is behind "N more". Where there is more
   height than that, more of them are shown. */
const CAP = dict({reqs: 8, tps: 6, models: 8, tools: 12, data: 8, usage: 12, health: 20, slots: 8, spend: 10, memory: 8, queue: 12, log: 6, cache: 6,
  "e-rooms": 6, "j-list": 10, "j-steps": 20, "j-read": 8, "t-hours": 14, "t-who": 14});
const PHONE_ROWS = dict({flow: 7});
/* Where "N more" leads: a page of the dashboard, or one of the router's, that has all of it. Where no page has, and on a detail page,
   the panel itself opens. */
const HISTORY = "#History/q=cache";
const MORE_AT = dict({reqs: "page:journey", tps: "page:engines", models: "page:engines", tools: "page:tools", data: "page:tools", usage: "#Usage%20Log",
  slots: "#Fleet", memory: "#Pool", queue: "/ui/control", cache: HISTORY});
const HERE = {health: 1, spend: 1, log: 1}, opens = id => !!DEEP[id] || !!HERE[id];
const widthAt = (id, w, W, gap) => W <= PHONE ? 12 : Math.min(12, Math.max(w, Math.ceil(((NEED[id] || (DEEP[id] ? 330 : 205)) + gap) / ((W + gap) / 12))));
/* [{id, w, h, fit}], h in steps, in their order: {id: {x, y, w, h}}. They stand in rows that end together: one goes beside the last,
   or under a shorter one of the same row, or begins the next row. One that fits its content is stretched to the end of its row, or
   to the one below it; a height set by hand stays. `full`, where nobody chose the widths: one with room beside it takes that too. */
function pack(items, full) {
  const at = dict();
  let row = [], y0 = 0, top = Array(12).fill(0);
  // under others: where they end together, and no strip is left beside it that nothing fits in
  const under = (i, w, t) => { let n = i; while (top[n] === t) n++; return (!i || top[i - 1] !== t) && (n - i === w || n - i - w >= 3); };
  const close = () => { const end = Math.max(y0, ...top);
    for (const a of row) if (a.fit) a.h = Math.min(end, ...row.filter(b => b.y >= a.y + a.h && b.x < a.x + a.w && a.x < b.x + b.w).map(b => b.y)) - a.y;
    if (full) for (const a of row) a.w = Math.min(12, ...row.filter(b => b.x >= a.x + a.w && b.y < a.y + a.h && a.y < b.y + b.h).map(b => b.x)) - a.x;
    row = []; y0 = end; top = Array(12).fill(end); };
  for (const {id, w, h, fit} of items) {
    const room = y0 + (Math.max(...top) - y0) * (row.every(a => a.fit) ? 1.35 : 1);
    let x = -1, y = Infinity;
    for (let i = 0; i + w <= 12; i++) { const t = Math.max(...top.slice(i, i + w));
      if (t < y && (t === y0 || t + h <= room && under(i, w, t))) { y = t; x = i; } }
    if (x < 0) { close(); x = 0; y = y0; }
    top.fill(y + h, x, x + w);
    row.push(at[id] = {x, y, w, h, fit});
  }
  close();
  return at;
}
/* How many rows are seen whole, by where each one ends; `more` is what the line "N more" needs. */
const whole = (ends, H, more) => !ends.length || Math.max(...ends) <= H + 1 ? ends.length : Math.max(0, ends.findIndex(b => b > H - more + 1));
/* The size a hand gives a panel: [columns, rows]. `was.n` columns are seen of it now, and fewer than `was.least` cannot be read in
   this window: seen as it is, its width stays as it was chosen. A height that was hardly changed stays as it was: 0, as high as its content. */
function sized(how, px, py, colw, rowh, was) {
  const n = Math.max(was.least || 3, Math.min(12, Math.round(px / colw))), w = how === "s" || n === was.n ? was.w : n;
  const h = Math.round(py / rowh), same = how === "e" || Math.abs(py - was.py) < rowh / 2;
  return [w, same ? was.h : Math.max(ROWS_LEAST, Math.min(MOST, h))];
}
const rowsText = (id, h) => h ? many(h, "row") + " high" : "as high as its content";
function moreHtml(id, n, tail) {
  if (opens(id)) { const on = !n, t = on ? "Show fewer" : `${fmtN(n)} ${tail ? "earlier" : "more"}`;
    return `<button type="button" class="d-more" data-do="all:${id}" aria-expanded="${on}" aria-label="${esc(`${t}: ${nameOf(id)}`)}">${t}</button>`; }
  const to = MORE_AT[id] || "", t = n ? `${fmtN(n)} more` : "more", say = ` id="dash-more-${id}" title="${esc(nameOf(id))}: see all of it" aria-label="${esc(`${t}: ${nameOf(id)}`)}"`;
  return to.startsWith("page:") ? VIEWS[to.slice(5)] ? `<button type="button" class="d-more" data-do="${to}"${say}>${t}</button>` : `<span class="d-more">${t}</span>`
    : `<a class="d-more" href="${to}"${say}>${t}</a>`;
}

/* What the router did not send: its answer has an end too. */
const left = (d, k) => { const n = (d.more || {})[k] || d[k + "_more"] || 0; return n > 0 ? `<p class="dim" data-more="${n}">and ${fmtN(n)} more</p>` : ""; };

// ---- the parts around the panels -----------------------------------------------------------
const btn = (cmd, label, o) => { o = o || {};
  return `<button type="button" class="db ${o.cls || ""}" data-do="${esc(cmd)}"` +
    (o.on === undefined ? "" : ` aria-pressed="${!!o.on}"`) + (o.aria ? ` aria-label="${esc(o.aria)}"` : "") +
    (o.more || "") + `>${o.icon || ""}${esc(label)}</button>`; };
const ICON = {
  back: '<svg width="10" height="12" viewBox="0 0 10 12" aria-hidden="true"><path d="M8 1 2 6l6 5"/></svg>',
  fwd: '<svg width="10" height="12" viewBox="0 0 10 12" aria-hidden="true"><path d="m2 1 6 5-6 5"/></svg>',
  mini: '<svg width="12" height="12" viewBox="0 0 12 12" aria-hidden="true"><path d="M1 9h10"/></svg>',
  plus: '<svg width="12" height="12" viewBox="0 0 12 12" aria-hidden="true"><path d="M6 1v10M1 6h10"/></svg>',
  fold: '<svg width="12" height="10" viewBox="0 0 12 10" aria-hidden="true"><path d="m1 2 5 6 5-6"/></svg>',
  Dark: '<svg width="14" height="14" viewBox="0 0 14 14" aria-hidden="true"><path d="M12 8.4A5.4 5.4 0 1 1 5.6 2 4.4 4.4 0 0 0 12 8.4z"/></svg>',
  Light: '<svg width="14" height="14" viewBox="0 0 14 14" aria-hidden="true"><path d="M9.6 7A2.6 2.6 0 1 1 4.4 7a2.6 2.6 0 0 1 5.2 0zM7 .5v1.7M7 11.8v1.7M.5 7h1.7M11.8 7h1.7M2.4 2.4l1.2 1.2M10.4 10.4l1.2 1.2M11.6 2.4l-1.2 1.2M3.6 10.4l-1.2 1.2"/></svg>'};
const has = (S, part) => !S.lay.gone.includes(part);

// the model services that do not answer; a tool server whose calls failed says so in its panel
const downNow = d => ((d || {}).services || []).filter(s => s.kind === "models" && s.ok === false).map(s => s.name);
function headline(d) {
  if (!d) return "Asking the router…";
  const down = downNow(d);
  const n = (d.requests || []).length;
  const run = n ? `${many(n, "request")} running` : "nothing is running";
  if (!down.length) return `Everything is up, ${run}`;
  return `${down.length > 3 ? `${down.length} services are` : down.join(", ") + (down.length > 1 ? " are" : " is")} not answering, ${run}`;
}
/* While the controls are hidden the title is too, except when a service is down. */
const alarm = (S, d) => S.bare && has(S, "title") && downNow(d).length ? headline(d) : "";
const keyed = S => S.nokey ? "" : ' aria-keyshortcuts="h"';
function barHtml(S, d) {
  // a wall screen keeps the big number: it is data, not a control
  if (S.bare) return btn("bare", "Show controls", {cls: "sm peek", more: keyed(S)}) + (S.lay.wall && has(S, "speed") ? speedHtml(d) : "");
  return `<div class="d-title">${has(S, "title") ? `<h2>${esc(headline(d))}</h2>` : ""}${pagesHtml(S)}</div>` +
    (has(S, "speed") ? speedHtml(d) : "") +
    `<div class="d-btns">` + (has(S, "style") ? btn("styles", "Style", {on: S.styles}) : "") + (has(S, "mode") ? flipHtml(S) : "") + (S.view ? "" : btn("edit", "Customize", {on: S.edit})) +
    (has(S, "motion") && !S.view ? btn("run", S.run ? "Pause motion" : "Start motion") : "") +
    btn("bare", "Hide controls", {more: keyed(S) + ` title="Only the data stays.${S.nokey ? "" : " The H key does the same."}"`}) + "</div>";
}
/* The buttons of the pages; switched off, a detail page still has its way back. */
function pagesHtml(S) {
  const all = Object.keys(VIEWS);
  if (!all.length || !has(S, "pages")) return S.view ? `<div class="d-pages" role="navigation" aria-label="Pages of the dashboard">${btn("page:", "Back to the dashboard", {cls: "sm", icon: ICON.back})}</div>` : "";
  return `<div class="d-pages" role="navigation" aria-label="Pages of the dashboard">` + ["", ...all].map(v => btn("page:" + v, v ? VIEWS[v].name : "Dashboard",
    {cls: "sm", more: ` title="${esc(v ? VIEWS[v].say : "The map and all panels")}"${S.view === v ? ' aria-current="page"' : ""}`})).join("") + "</div>";
}
/* A name that opens a detail page; the row around it (class d-to) can be clicked as a whole. */
const go = (cmd, text) => VIEWS[cmd.split(":")[1]] ? `<button type="button" class="d-go" data-do="${esc(cmd)}">${esc(text)}</button>` : `<b>${esc(text)}</b>`;
const speedHtml = d => `<div class="d-speed"><span class="num">${d ? fmtN(d.tps) : "–"}</span>` +
  `<span class="dim">tokens a second<br>being written</span></div>`;
/* One click to the other version of this look; it names what the click gives, as the page's theme button does. */
function flipHtml(S) {
  const k = seen(S), to = mode(S) === "dark" ? "Light" : "Dark";
  const what = k === FIRST ? `${to}: the whole page` : `${to}: the style ${LOOKS[k].name}`;
  return LOOKS[k].modes.length < 2 ? "" : btn("flip", to, {icon: ICON[to], aria: what, more: ` title="${esc(what)}"`});
}
function modesHtml(S) {
  const k = seen(S), L = LOOKS[k], one = k === FIRST, now = one ? (S.page.device ? "device" : S.page.now) : S.modes[k] || "";
  if (L.modes.length < 2) return `<div class="d-modes"><span>${esc(L.name)} is ${esc(L.modes[0])} only.</span></div>`;
  return `<div class="d-modes" role="group" aria-label="Light or dark: ${esc(L.name)}"><b>${esc(L.name)}</b>` +
    ["light", "dark", "device"].map(m => btn("mode:" + m, MODES[m], {on: now === m})).join("") +
    (one ? `<span class="dim">for the whole page, menu too</span>` :
      btn("mode:", "As the router says", {on: !now}) + `<span class="dim">${now ? "" : `now ${mode(S)}; set it under Customize`}</span>`) + "</div>";
}
/* The six looks as small pictures, drawn in their own colours. */
const picture = (S, k) => `<span class="d-pic" data-look="${k}" data-mode="${mode(S, k)}"><svg width="72" height="46" viewBox="0 0 72 46" aria-hidden="true">${LOOKS[k].pic}</svg></span>`;
function stylesHtml(S) {
  if (!S.styles || S.bare || !has(S, "style")) return "";
  return modesHtml(S) + Object.keys(LOOKS).map(k => `<button type="button" class="d-style" data-do="look:${k}" aria-pressed="${S.look === k}">${picture(S, k)}` +
    `<span><b>${esc(LOOKS[k].name)}</b><span class="dim">${esc(LOOKS[k].say)}, ${LOOKS[k].modes.length > 1 ? "light and dark" : `${LOOKS[k].modes[0]} only`}</span></span></button>`).join("") +
    `<button type="button" class="d-style" data-do="look:" aria-pressed="${!LOOKS[S.look]}"><span><b>As the router says</b><span class="dim">now ${esc(LOOKS[LOOKS[S.std] ? S.std : FIRST].name)}; set it under Customize</span></span></button>` +
    `<div class="d-wide">${btn("wide", "On the router's other pages too", {on: wide(S), cls: "tg"})}<span class="dim">Its colours and fonts on every tab, Automation, Setup and the Control center.${seen(S) === FIRST ? " Forge is their own look, so with it nothing changes." : ""}</span></div>`;
}
/* One moving line of figures, in the Terminal look only (it is there twice, so it runs on). It repeats what the panels say. */
function tickHtml(S, d) {
  if (!d || seen(S) !== "terminal" || !has(S, "tick")) return "";
  const t = d.models.filter(m => num(m.now)).slice(0, 8).map(m => `${m.model.split("/").pop()} ${fmtN(m.now)}/s`);
  for (const a of d.usage || []) for (const w of a.windows) if (num(w.pct)) t.push(`${a.name} ${w.name} ${Math.round(w.pct)}%`);
  if (d.day) t.push(`${fmtN(d.day.requests)} requests today, ${fmtN(d.day.failed)} failed`);
  if (d.disk) t.push(`disk ${fmtB(d.disk.free)} free`);
  if (!t.length) return "";
  return t.map(x => `<i>${esc(x)}</i>`).join("");
}
function trayHtml(S) {
  const m = panelsOf(S).filter(p => minis(S).includes(p[0]));
  if (S.bare || !m.length) return "";
  return `<span class="dim">Minimized:</span>` + m.map(p => btn("restore:" + p[0], nameOf(p[0]),
    {icon: ICON.plus, aria: "Bring back " + nameOf(p[0])})).join("") +
    (m.length > 1 ? btn("restoreall", "Bring all back") : "");
}
function customHtml(S, saved, d, all) {
  if (!S.edit || S.bare || S.view) return "";
  const sec = (k, body) => `<div class="d-sec" data-sec="${k}"><h3><button type="button" class="d-fold" data-do="fold:${k}" ` +
    `aria-expanded="${!S.shut[k]}">${ICON.fold}${esc(SECTIONS[k])}</button></h3>${S.shut[k] ? "" : body}</div>`;
  const row = x => `<div class="d-row">${x}</div>`;
  const own = (saved || []).find(x => x.name === S.name);
  const models = [...new Set(((d || {}).models || []).map(m => m.model))];
  for (const o of S.lay.off) if (o.startsWith("model:") && !models.includes(o.slice(6))) models.push(o.slice(6));
  models.sort((a, b) => a.toLowerCase() < b.toLowerCase() ? -1 : 1);      // by name: a switch does not move away under the pointer
  const first = (all || {}).first_page;
  return sec("layouts",
      row(Object.keys(READY).map(k => btn("ready:" + k, k, {on: S.name === k && !S.dirty})).join("")) +
      ((saved || []).length ? `<p class="dim">Your own, kept on the router for every browser:</p>` + row(saved.map(x =>
        btn("load:" + x.name, x.name, {on: S.name === x.name && !S.dirty}) +
        btn("delete:" + x.name, "Delete", {cls: "sm", aria: "Delete the layout " + x.name})).join("")) : "") +
      row(`<label class="d-name">Name <input id="dash-name" maxlength="40" autocomplete="off" value="${esc(own ? S.name : "")}"></label>` +
        btn("save", "Save this layout") + (S.dirty ? btn("undo", "Undo my changes") : ""))) +
    sec("space", row(btn("roomy", "Roomy", {on: !S.lay.compact}) + btn("compact", "Compact", {on: S.lay.compact}))) +
    sec("data", row(Object.keys(LAYERS).map(k => btn("off:" + k, LAYERS[k], {on: !S.lay.off.includes(k), cls: "tg"})).join("") +
      models.map(m => btn("off:model:" + m, m, {on: !S.lay.off.includes("model:" + m), cls: "tg"})).join(""))) +
    sec("parts", row(Object.keys(PARTS).map(k => btn("gone:" + k, PARTS[k], {on: has(S, k), cls: "tg"})).join(""))) +
    sec("panels", `<p class="d-narrow dim">In a window this narrow every panel has the whole width. Sizes are set in a wider one.</p><div class="d-choose">` + Object.keys(PANELS).map(id => {
      const p = side(S).panels.find(z => z[0] === id);
      return `<div>${btn("panel:" + id, PANELS[id], {on: !!p, cls: "wide tg"})}` + WIDTHS.map(([t, w]) =>
        btn(`width:${id}:${w}`, t, {on: !!p && p[1] === w, cls: "sq", aria: `${PANELS[id]}: width ${t}`})).join("") +
        (p ? `<span class="d-size"><span class="dim">Width ${p[1]} of 12</span>` + [[-1, "−", "narrower"], [1, "+", "wider"]].map(([n, t, say]) => btn(`wider:${id}:${n}`, t, {cls: "sq", aria: `${PANELS[id]}: ${say}`})).join("") +
          `<span class="dim">${p[2] ? many(p[2], "row") : "fits"}</span>` + [[-1, "−", "lower"], [1, "+", "higher"]].map(([n, t, say]) => btn(`higher:${id}:${n}`, t, {cls: "sq", aria: `${PANELS[id]}: ${say}`})).join("") +
          btn(`size:${id}:${p[1]}:0`, "Fit", {on: !p[2], cls: "sq", aria: `${PANELS[id]}: as high as its content`}) + "</span>" : "") + "</div>";
    }).join("") + "</div>") +
    sec("keys", row(btn("nokey", "The H key hides and shows the controls", {on: !S.nokey, cls: "tg"}))) +
    sec("all", `<p class="dim">The page that opens first:</p>` + row(["Overview", "Dashboard"].map(p =>
      btn("first:" + p, p, {on: first === p})).join("")) +
      `<p class="dim">The style of a browser where nobody chose one:</p>` + row(Object.keys(LOOKS).map(k =>
      btn("std:" + k, LOOKS[k].name, {on: (LOOKS[S.std] ? S.std : FIRST) === k})).join("")) +
      `<p class="dim">Light or dark, for a style where nobody chose. A style with one version stays as it is, and Forge goes by the theme button of the page:</p>` +
      row(Object.keys(MODES).map(m => btn("stdmode:" + m, MODES[m], {on: S.stdMode === m})).join("")) +
      `<p class="dim">That style on the router's other pages too, where nobody chose:</p>` +
      row(btn("stdwide:on", "Yes", {on: S.stdWide}) + btn("stdwide:off", "No", {on: !S.stdWide}))) +
    row(btn("all", "Show everything"));
}
function headHtml(S, id) {
  const name = nameOf(id);
  return `<h3 class="cut" id="dash-h-${id}">${esc(name)}</h3>` +
    (id === "flow" && !S.bare && has(S, "chips") ? `<span class="d-chips">` + Object.keys(LAYERS).map(k =>
      btn("off:" + k, LAYERS[k], {on: !S.lay.off.includes(k), cls: "sm tg", icon: `<i class="dot k-${k}"></i>`})).join("") + "</span>" : "") +
    (S.edit && movable(S) ? btn("back:" + id, "", {cls: "sm", icon: ICON.back, aria: `Move ${name} back`}) +
      btn("fwd:" + id, "", {cls: "sm", icon: ICON.fwd, aria: `Move ${name} forward`}) +
      btn("panel:" + id, "Hide", {cls: "sm", aria: `Hide ${name}`}) : "") +
    (!S.bare && has(S, "min") ? btn("mini:" + id, "", {cls: "sm mn", icon: ICON.mini, aria: "Minimize " + name}) : "");
}
function emptyText(S) {
  return panelsOf(S).length ? "Every panel is minimized. Bring them back from the strip above, or with Show controls."
    : "Every panel is switched off. Open Customize and switch some on.";
}

// ---- the panels ----------------------------------------------------------------------------
const none = t => `<p class="d-none">${esc(t)}</p>`;
const bar = (p, k) => `<span class="d-bar"><span class="k-${k}" style="width:${pct(p).toFixed(1)}%"></span></span>`;
const cells = (hours, k, label) => { const mx = Math.max(1, ...hours);
  return `<span class="d-cells" role="img" aria-label="${esc(label)}">` + hours.map(v =>
    `<i class="${v ? "k-" + k : ""}" style="opacity:${v ? (.3 + .7 * v / mx).toFixed(2) : 1}"></i>`).join("") + "</span>"; };
const cols = (vals, k, label) => { const mx = Math.max(1, ...vals);
  return `<span class="d-cols" role="img" aria-label="${esc(label)}">` + vals.map(v =>
    `<i class="${v ? "k-" + k : ""}" style="height:${Math.max(4, 100 * v / mx).toFixed(0)}%"></i>`).join("") + "</span>"; };
const adding = "The router is adding up the day.";
const hidden = "Switched off here, under Customize, Data to show.";
const modelOff = (S, m) => S.lay.off.includes("m") || S.lay.off.includes("model:" + m);

function doing(r) {
  const p = r.phase || "";
  if (p === "generating" || p === "writing tool call")
    return [2, r.written == null ? `writing, ${fmtDur(r.s)}` : `${fmtN(r.written)} written${num(r.tps) ? `, ${fmtN(r.tps)}/s` : ""}`];
  if (p === "reading prompt")
    return [1, r.to_read ? `reading ${fmtN(r.read || 0)} of ${fmtN(r.to_read)}` : "reading", r.to_read ? 100 * (r.read || 0) / r.to_read : null];
  return [0, num(r.ahead) && r.ahead > 0 ? `${r.ahead} ahead, ${fmtDur(r.s)}` : `waiting, ${fmtDur(r.s)}`];
}
/* What the speed beside a request is (a title, where one is shown). */
const speedTip = r => num(r.written) && num(r.tps) ? ' title="Its average since its first word."' : "";
/* Waiting, reading, writing: where a request is. */
const stepsHtml = (step, part) => `<div class="d-steps" role="img" aria-label="${["Waiting", "Reading", "Writing"][step]}">` + [0, 1, 2].map(i =>
  `<i class="${i < step ? "done" : i === step ? "now" : ""} s${i}"${i === step && num(part) ? ` style="--part:${pct(part).toFixed(0)}%"` : ""}></i>`).join("") + "</div>";
const BODY = {
  reqs(d, S) {
    const rows = d.requests.filter(r => !modelOff(S, r.model));
    if (!rows.length) return none(d.requests.length ? `${many(d.requests.length, "request")} running. ${hidden}` : "Nothing is running.");
    return rows.map(r => { const [step, text, part] = doing(r);
      return `<div class="d-req d-to"><div class="d-two"><span class="cut">${r.id ? go("open:journey:" + r.id, r.persona || r.who || "?") : `<b>${esc(r.persona || r.who || "?")}</b>`} ` +
        `<span class="dim">${esc(r.model)}</span></span><span class="num"${speedTip(r)}>${esc(text)}</span></div>` +
        stepsHtml(step, part) + "</div>"; }).join("") + left(d, "requests");
  },
  tps(d, S) {
    const rows = d.series.filter(s => !modelOff(S, s.model) && s.tps.some(v => v > 0));
    if (d.series_rest && !S.lay.off.includes("m") && d.series_rest.some(v => v > 0)) rows.push({model: "The other models", tps: d.series_rest});
    if (!rows.length) return none(d.series.some(s => s.tps.some(v => v > 0)) ? hidden : "Nothing was written in the last 10 minutes.");
    return rows.map(s => { const m = d.models.find(x => x.model === s.model && x.backend === s.backend);
      const now = m ? m.now : s.tps[s.tps.length - 1], line = [...s.tps.slice(0, -1), Math.max(now || 0, s.tps[s.tps.length - 1])];
      const peak = Math.max(...line), top = Math.max(10, peak), n = line.length - 1 || 1;      // the last ten seconds are not over yet
      const pts = line.map((v, i) => `${(i * 300 / n).toFixed(1)},${(38 - v / top * 35).toFixed(1)}`);
      return `<div class="d-line"><div class="d-two"><span class="cut">${esc(s.model)}</span><span><b class="num big">${fmtN(now)}</b> ` +
        `<span class="dim">peak ${fmtN(peak)}</span></span></div><svg viewBox="0 0 300 40" preserveAspectRatio="none" role="img" ` +
        `aria-label="${esc(s.model)}: ${fmtN(now)} tokens a second now, at most ${fmtN(peak)} in ten minutes">` +
        `<path d="M0,40 L${pts.join(" L")} L300,40 Z"/><polyline points="${pts.join(" ")}"/></svg></div>`; }).join("") +
      (d.series_more > 0 ? `<p class="dim" data-more="${d.series_more}">and ${d.series_more} more, which wrote less</p>` : "");
  },
  models(d, S) {
    const rows = d.models.filter(m => !modelOff(S, m.model));
    if (!rows.length) return none(d.models.length ? hidden : d.day ? "No model was used in the last 24 hours." : adding);
    return rows.map(m => { const top = Math.max(m.usual || 0, m.now || 0) * 1.25 || 1, part = 157 * (m.now || 0) / top;
      return `<div class="d-model d-to"><svg width="60" height="60" viewBox="0 0 60 60" role="img" aria-label="${m.now == null ? "no speed known" : fmtN(m.now) + " tokens a second"}">` +
        `<circle cx="30" cy="30" r="25"/><circle class="on" cx="30" cy="30" r="25" stroke-dasharray="${part.toFixed(1)} 200" transform="rotate(-90 30 30)"/>` +
        `<text x="30" y="36" text-anchor="middle">${fmtN(m.now)}</text></svg><div><div class="cut">${go(`open:engines:${m.model}|${m.backend}`, m.model)}</div>` +
        `<div class="cut dim">${esc(m.backend)}</div>` +
        (m.seats ? `<div class="d-kv"><span class="dim">seats</span>${bar(100 * (m.busy || 0) / m.seats, "m")}<span class="num">${m.busy || 0} of ${m.seats}</span></div>` : "") +
        `<div class="d-two"><span class="dim">${m.usual ? `usually ${fmtN(m.usual)}/s per answer${m.measured ? "" : ", worked out"}` : "no usual speed yet"}</span>` +
        `<span class="num">${m.live ? `${m.live} running` : m.n == null ? "" : `${fmtN(m.n)} calls${rows.some(o => o !== m && o.model === m.model) ? " in all" : ""}`}</span></div></div></div>`; }).join("") +
      (d.models_more ? `<p class="dim" data-more="${d.models_more}">and ${d.models_more} more</p>` : "");
  },
  tools(d, S) {
    if (!d.day) return none(adding);
    if (!d.day.servers.length) return none("No tool was called in the last 24 hours.");
    return `<div class="d-tool dim"><span></span><span class="d-two"><span>24 h ago</span><span>now</span></span><span>calls</span><span>time</span><span>failed</span></div>` +
      d.day.servers.map(([name, n, bad, ms, h]) => `<div class="d-tool d-to"><span class="cut">${go("open:tools:" + name, name)}</span>${cells(h, "t", "Calls by the hour, last 24 hours")}` +
        `<span class="num">${fmtN(n)}</span><span class="num dim">${fmtMs(ms)}</span><span class="num ${bad ? "d-bad" : "dim"}">${fmtN(bad)}</span></div>`).join("") +
      (d.day.servers_more ? `<p class="dim" data-more="${d.day.servers_more}">and ${d.day.servers_more} more servers</p>` : "");
  },
  data(d) {
    if (!d.day) return none(adding);
    return d.day.refs.map(([, name, n, h, at, talks]) => `<div class="d-ref"><div><b class="cut">${esc(name)}</b><div class="cut dim">` +
      `${talks ? `in ${fmtN(talks)} conversation${talks === 1 ? "" : "s"}, ` : ""}${at ? "last " + fmtDur(d.ts - at) + " ago" : "not used"}</div></div>${cols(h, "r", "Uses by the hour, last 24 hours")}` +
      `<b class="num big">${fmtN(n)}</b></div>`).join("");
  },
  usage(d) {
    if (!d.usage) return none("Asking the providers.");
    const g = [];
    for (const a of d.usage) for (const w of a.windows)
      g.push([a.name + (a.accounts > 1 ? ` ${w.account}` : ""), w.name, w.pct, w.resets_at]);
    g.sort((a, b) => (num(b[2]) ? b[2] : -1) - (num(a[2]) ? a[2] : -1));        // the fullest first: it is the one that stops work
    const quiet = d.usage.filter(a => !a.windows.length);
    if (!g.length && !quiet.length) return none("No subscription is set up.");
    return `<div class="d-gauges">` + g.map(([who, w, p, at]) => `<div><svg viewBox="0 0 80 48" role="img" aria-label="${esc(who)}, ${esc(w)}: ${num(p) ? Math.round(p) + " percent used" : "unknown"}">` +
      `<path d="M8 44a32 32 0 0 1 64 0"/><path class="on${num(p) && p >= 90 ? " hot" : ""}" pathLength="100" stroke-dasharray="${pct(p).toFixed(1)} 200" d="M8 44a32 32 0 0 1 64 0"/>` +
      `<text x="40" y="43" text-anchor="middle">${num(p) ? Math.round(p) + "%" : "–"}</text></svg><div class="cut" title="${esc(who)}, ${esc(w)}">${esc(who)}, ${esc(w)}</div>` +
      `<div class="cut dim"${at ? ` title="resets in ${fmtDur(at - d.ts)}">resets ${fmtDur(at - d.ts, true)}` : ">"}</div></div>`).join("") + "</div>" +
      quiet.map(a => `<p class="dim">${esc(a.name)}: ${esc(a.note)}</p>`).join("");
  },
  health(d) {
    if (!d.services.length) return none("No service is set up.");
    return `<div class="d-health">` + d.services.map(s => { const w = s.ok === false ? "is-bad" : s.ok ? "is-ok" : "";
      const say = s.ok === false ? (s.kind === "tools" ? "failing" : "down") : s.kind === "tools" ? (s.calls ? `${fmtN(s.calls)} calls` : s.calls === 0 ? "not used" : "")
        : s.ok ? (s.busy ? `${s.busy} busy` : "up") : "not asked yet";
      return `<div title="${esc(s.note || "")}"><i class="dot ${w}"></i><span class="cut">${esc(s.name)}</span><span class="num ${s.ok === false ? "d-bad" : "dim"}">${esc(say)}</span></div>`; }).join("") + "</div>" +
      (d.services_more ? `<p class="dim" data-more="${d.services_more}">and ${d.services_more} more</p>` : "");
  },
  slots(d) {
    if (!d.slots) return none("Reading the slots.");
    if (!d.slots.length) return none("No Studio slot is set up.");
    return d.slots.map(s => `<div class="d-slot"><div class="d-two"><span class="cut"><b>${esc(s.name)}</b> ${esc(s.sprints.join(", ") || s.project || "")}</span>` +
      `<span class="num ${/refused|failed/.test(s.state) ? "d-bad" : "dim"}">${esc(s.use === "gate" ? "running checks" : s.use === "bound" ? "in use" : s.state)}</span></div></div>`).join("") + left(d, "slots");
  },
  latency(d) {
    if (!d.day) return none(adding);
    const w = d.day.wait;
    if (!w.n || !w.bars.length) return none("No answer was timed in the last 24 hours.");
    return `<div class="d-tall">${cols(w.bars, "m", "How long requests waited for the first word")}</div><div class="d-two d-ax dim"><span>0 s</span>` +
      `<span><b class="num">${fmtMs(w.p50)}</b> typical, <b class="num">${fmtMs(w.p95)}</b> slowest 5%</span><span>${fmtMs(w.step_ms * w.bars.length)}+</span></div>`;
  },
  spend(d) {
    if (!d.day) return none(adding);
    const t = d.day.tokens.map(([k, a, b]) => [k || "no persona", a + b, b]), mx = Math.max(1, ...t.map(x => x[1]));
    if (!t.length) return none("No tokens were counted in the last 24 hours.");
    const [a, b, n] = d.day.tokens_more;
    return t.map(([k, n, w]) => `<div class="d-spend" title="${fmtN(w)} of them written"><span class="cut">${esc(k)}</span>${bar(100 * n / mx, "m")}<span class="num">${fmtN(n)}</span></div>`).join("") +
      (a + b ? `<p class="dim" data-more="${n || 1}">${n ? `${fmtN(n)} more` : "the others"}: ${fmtN(a + b)}</p>` : "");
  },
  memory(d) {
    const rows = [];
    if (d.disk) rows.push(["Router disk", `${fmtB(d.disk.free)} free`, d.disk.used_pct]);
    for (const e of d.engines || []) {
      if (num(e.ram)) rows.push([`Main memory, ${e.backend}`, `${Math.round(e.ram)}%`, e.ram]);
      if (num(e.kv)) rows.push([`Text kept in memory, ${e.backend}`, `${Math.round(e.kv)}%`, e.kv]);
    }
    return (rows.length ? rows.map(([k, v, p]) => `<div class="d-mem"><div class="d-two"><span class="cut">${esc(k)}</span><span class="num">${v}</span></div>${bar(p, "t")}</div>`).join("")
      : none(d.disk === null && d.engines === null ? "Reading." : "Nothing reports its memory.")) +
      `<p class="dim" data-more="0">No engine reports the memory of its graphics card.</p>`;
  },
  queue(d) {
    if (!d.queue) return none("Reading the queue.");
    if (!d.queue.length) return none("No sprint in the last 3 days.");
    return `<div class="d-queue">` + d.queue.map(q => { const st = q.state || "", w = /fail|block|error/i.test(st) ? "is-bad" : /await|pause|changes_required/i.test(st) ? "is-wait" : /^(implementing|verifying|reviewing|closing)$/i.test(st) ? "is-run" : "";
      return `<div class="${w}" title="${esc([q.project, q.phase, q.why].filter(Boolean).join(" · "))}"><b class="d-wrap">${esc(q.id)}</b><span class="d-wrap">${esc(st.replace(/_/g, " ").toLowerCase())}</span></div>`; }).join("") + "</div>" + left(d, "queue");
  },
  log(d, S, feed) {
    const rows = [...feed || [], ...(d.events || []).map(e => ({at: e.at, k: /err|crit/i.test(e.level) ? "bad" : /warn/i.test(e.level) ? "warn" : "", text: e.text}))]
      .sort((a, b) => b.at - a.at);
    if (!rows.length) return none("Nothing yet.");
    return rows.map(e => `<div class="d-ev"><span class="num dim">${clock(e.at)}</span><i class="dot ${e.k === "bad" || e.k === "warn" ? "is-" + e.k : "k-" + (e.k || "n")}"></i><span class="d-wrap">${esc(e.text)}</span></div>`).join("");
  },
  /* The one panel with a question of its own (HOME): Monitor, History, "Does the cache work?". A day without a figure is a gap. */
  cache(d, S, feed, got) {
    const x = got.cache, a = x && x.d, err = x && x.err ? `<p class="d-err">${a ? `Not read since ${clock(x.at / 1000)}` : "Could not be read"}: ${esc(x.err)}</p>` : "";
    const to = (where, text) => `<p class="dim" data-more="0"><a class="d-more" href="${where}">${text}</a></p>`;
    if (!a) return err ? err + to(HISTORY, "Open the history") : none("Asking the history. The first time can take some seconds.");
    if (a.state !== "ok") return err + none(a.enabled ? "The history is switched on, and nothing is in it yet." : "The history is switched off. To switch it on: Logs, Data, History file.") + (a.enabled ? "" : to("#Data", "Open Logs, Data"));
    const off = a.enabled ? "" : `<p class="d-err">The history is switched off: nothing new is added.</p>`;
    const lines = ((a.charts || [])[0] || {series: []}).series, known = a.rows.filter(r => num(r.share)), n = a.days.length - 1 || 1, more = a.groups - a.rows.length + known.length - lines.length;
    if (!lines.length) return err + off + none(a.rows.length ? "No connection reported a cache in these days." : "No calls in these days.") + to(HISTORY, "Open the history");
    const at = (v, i) => `${(i * 300 / n).toFixed(1)},${(38 - pct(v) * .35).toFixed(1)}`, whole = v => `${Math.round(v)}%`;
    return err + off + `<div class="d-two d-ax dim"><span>${esc(a.days[0])}</span><span>0 to 100%</span><span>today</span></div>` + lines.map(s => {
      const all = (known.find(r => r.name === s.name) || {}).share, low = (a.low || []).filter(l => l.name === s.name), runs = [];
      let last = -1;
      s.values.forEach((v, i) => { if (!num(v)) return; if (last < 0 || last !== i - 1) runs.push([]); runs[runs.length - 1].push([v, i]); last = i; });
      const says = `${whole(s.values[last])} ${last === a.days.length - 1 ? "today" : "on " + a.days[last]}`;
      return `<div class="d-line"><div class="d-two"><span class="cut" title="${esc(s.name)}">${esc(s.name)}</span><span class="num">` +
        (low.length ? `<span class="d-bad" title="${esc("Far below its usual day: " + low.map(l => `${l.day} ${whole(l.share)}`).join(", "))}">${many(low.length, "low day")}</span> &nbsp;` : "") +
        `<b class="big" title="Of everything read in these days">${num(all) ? whole(all) : "–"}</b> <span class="dim">${esc(says)}</span></span></div><svg viewBox="0 0 300 40" preserveAspectRatio="none" role="img" ` +
        `aria-label="${esc(`${s.name}: ${num(all) ? whole(all) + " of these days from the cache, " : ""}${says}${runs.length > 1 ? ", with days that have no figure" : ""}`)}">` + runs.map(g => {
          const pts = g.map(([v, i]) => at(v, i));            // a day that stands alone is a dot
          return (g.length > 1 ? `<path d="M${pts[0].split(",")[0]},40 L${pts.join(" L")} L${pts[pts.length - 1].split(",")[0]},40 Z"/>` : "") +
            `<polyline stroke-linecap="round"${g.length > 1 ? "" : ' style="stroke-width:5"'} points="${pts.join(" ")}${g.length > 1 ? "" : ` ${(g[0][1] * 300 / n + .1).toFixed(1)},${pts[0].split(",")[1]}`}"/>`; }).join("") + "</svg></div>"; }).join("") +
      (more > 0 ? `<p class="dim" data-more="${more}">and ${fmtN(more)} more connection${more === 1 ? "" : "s"}</p>` : "") +
      (a.rows.length > known.length ? `<p class="dim" data-more="0">No cache figure from ${esc(a.rows.filter(r => !num(r.share)).slice(0, 3).map(r => r.name).join(", "))}${a.rows.length - known.length > 3 ? " and others" : ""}.</p>` : "") +
      to(HISTORY, "Open the history");
  },
};
/* What the dashboard itself asks for on top of its answer, like a detail page: only while the panel is to be seen, twice an hour. The
   question can take seconds on a large file, so it ends when the page is left. */
const HOME = {first: () => null, asks: S => visible(S).some(p => p[0] === "cache") ? [["cache", "history/ask?q=cache&days=30", 1800, true]] : []};
// which timer of the router a panel lives on: its last error is said in the panel
const SOURCE = {tools: "day", data: "day", latency: "day", spend: "day", usage: "usage", slots: "slots", memory: "disk engines", queue: "queue", log: "events"};
/* What is wrong with the sources of a panel, and whether it has figures all the same. */
function trouble(d, names) {
  const bad = names.split(" ").map(k => (d.sources || {})[k] || {}).filter(s => s.error);
  return {say: bad.map(s => `${s.at ? `Not read since ${clock(s.at)}: ` : "Could not be read: "}${s.error}`).join(". "), blank: bad.length === names.split(" ").length && !bad.some(s => s.at)};
}
function bodyHtml(id, d, S, feed, got) {
  if (!d) return none("Asking the router…");
  const src = SOURCE[id] ? trouble(d, SOURCE[id]) : {say: "", blank: false};
  const note = src.say ? `<p class="d-err">${esc(src.say)}</p>` : "";
  let html;
  try { html = src.blank ? "" : BODY[id](d, S, feed, got || {}); }
  catch (e) { html = none("This panel cannot show the router's answer."); }
  return note + html;
}

/* What happened between two answers: requests that began and ended, tools that began. */
function news(a, b) {
  if (!a || !b) return [];
  const out = [], key = r => r.id || `${r.who}|${r.persona}|${r.model}`, old = new Map(a.requests.map(r => [key(r), r]));
  const cur = new Set(b.requests.map(key)), who = r => r.persona || r.who || "A request";
  for (const r of b.requests) if (!old.has(key(r))) out.push({at: b.ts, k: "m", text: `${who(r)} started on ${r.model}`});
  // a list that was cut says nothing about the ones it left out
  if (a.requests.length < 40 && b.requests.length < 40) for (const [k, r] of old) if (!cur.has(k))
    out.push({at: b.ts, k: "m", text: `${who(r)} ended${r.written ? `, about ${fmtN(r.written)} tokens` : ""}`});
  const was = new Set((a.tools_now || []).map(t => `${t.server}|${t.tool}|${t.from}`));
  for (const t of b.tools_now || []) if (!was.has(`${t.server}|${t.tool}|${t.from}`))
    out.push({at: b.ts, k: "t", text: `${t.from[1] || "Someone"} called ${t.tool} on ${t.server}`});
  return out;
}

// ---- the map ---------------------------------------------------------------------------------
const KIND = {client: ["request", "programs"], persona: ["request", "personas"], model: ["call", "models"],
  backend: ["call", "services"], tool: ["call", "tool servers"], ref: ["use", "kinds of data"]};
const colour = k => k === "tool" ? "t" : k === "ref" ? "r" : "m";
/* Boxes and lines that are switched on: {nodes: [{key, kind, name, n, live, bad}], edges: [{a, b, k, n, live, at}], more} */
function graph(d, S) {
  const off = S.lay.off, all = d.map.nodes, drop = new Set();
  all.forEach((n, i) => {
    if (off.includes("m") && (n.kind === "model" || n.kind === "backend") || off.includes("t") && n.kind === "tool" ||
        off.includes("r") && n.kind === "ref" || n.kind === "model" && off.includes("model:" + n.name)) drop.add(i);
  });
  all.forEach((n, i) => {                 // a service with only switched-off models goes with them
    if (n.kind !== "backend") return;
    const from = d.map.edges.filter(e => e[1] === i).map(e => e[0]);
    if (from.length && from.every(j => drop.has(j))) drop.add(i);
  });
  const key = n => n.kind + "|" + n.name;
  return {nodes: all.filter((n, i) => !drop.has(i)).map(n => ({key: key(n), kind: n.kind, name: n.name, n: n.n, live: n.live, bad: n.bad})),
    edges: d.map.edges.filter(e => !drop.has(e[0]) && !drop.has(e[1])).map(e =>
      ({a: key(all[e[0]]), b: key(all[e[1]]), k: e[2], n: e[3] || 0, live: e[4], at: e[5]})), more: d.map.more || {}};
}
/* At most `cap` boxes of a kind: the busiest, by name so that a box keeps its place, and one box
   for the rest. Lines of the rest go to that box. */
function fold(g, caps) {
  const by = {}, to = {}, nodes = [];
  for (const n of g.nodes) (by[n.kind] = by[n.kind] || []).push(n);
  for (const kind of Object.keys(by)) {
    const ns = by[kind], cap = Math.max(2, caps[kind] || 8), extra = g.more[kind] || 0;
    let shown = ns, rest = [];
    if (ns.length + (extra ? 1 : 0) > cap) {
      const rank = [...ns].sort((a, b) => (b.live > 0) - (a.live > 0) || (b.n || 0) - (a.n || 0) || (a.name < b.name ? -1 : 1));
      shown = rank.slice(0, cap - 1); rest = rank.slice(cap - 1);
    }
    shown = [...shown].sort((a, b) => a.name.toLowerCase() < b.name.toLowerCase() ? -1 : 1);
    if (rest.length || extra) {
      const m = {key: "more|" + kind, kind, more: true, name: `and ${rest.length + extra} more`, bad: 0,
        n: extra || rest.some(x => x.n == null) ? null : rest.reduce((s, x) => s + x.n, 0), live: rest.reduce((s, x) => s + x.live, 0)};
      rest.forEach(x => { to[x.key] = m.key; });
      shown.push(m);
    }
    nodes.push(...shown);
  }
  const es = new Map();
  for (const e of g.edges) {
    const a = to[e.a] || e.a, b = to[e.b] || e.b, id = a + ">" + b + ">" + e.k, x = es.get(id);
    if (x) { x.n += e.n; x.live += e.live; x.at = Math.max(x.at || 0, e.at || 0) || null; } else es.set(id, {...e, a, b});
  }
  return {nodes, edges: [...es.values()]};
}
function poly(pts) {
  let s = 0; const d = [0];
  for (let i = 1; i < pts.length; i++) { s += Math.hypot(pts[i][0] - pts[i - 1][0], pts[i][1] - pts[i - 1][1]); d.push(s); }
  return {pts, d, len: s};
}
function along(p, s) {
  s = Math.max(0, Math.min(p.len, s));
  let i = 1;
  while (i < p.d.length - 1 && p.d[i] < s) i++;
  const a = p.pts[i - 1], b = p.pts[i] || a, k = (s - p.d[i - 1]) / ((p.d[i] - p.d[i - 1]) || 1);
  return [a[0] + (b[0] - a[0]) * k, a[1] + (b[1] - a[1]) * k, Math.atan2(b[1] - a[1], b[0] - a[0])];
}
const curve = (a, b, c, d, n) => Array.from({length: (n || 22) + 1}, (_, i) => { const t = i / (n || 22), u = 1 - t;
  return [0, 1].map(k => u * u * u * a[k] + 3 * u * u * t * b[k] + 3 * u * t * t * c[k] + t * t * t * d[k]); });

/* Where every box stands, and the lines between them. Four columns: programs, personas, models
   over tools, services over reference data. */
function columns(g, W, H, o) {
  const BOX = o && o.box || 40, count = k => g.nodes.filter(n => n.kind === k).length;
  const top = Math.max(count("model"), count("backend")), low = Math.max(count("tool"), count("ref"));
  const cut = !low ? H : !top ? 0 : H * Math.max(.38, Math.min(.62, top / (top + low)));
  const room = {client: [0, H], persona: [0, H], model: [0, cut], backend: [0, cut], tool: [cut, H], ref: [cut, H]};
  const caps = {};
  for (const k of Object.keys(room)) caps[k] = Math.max(2, Math.floor((room[k][1] - room[k][0]) / BOX));
  const f = fold(g, caps), P = {}, w = Math.max(104, Math.min(156, W * .19)), e = w / 2 + 3;
  const x = {client: e, persona: e + (W - 2 * e) * .33, model: e + (W - 2 * e) * .67, tool: e + (W - 2 * e) * .67, backend: W - e, ref: W - e};
  for (const k of Object.keys(room)) {
    const ns = f.nodes.filter(n => n.kind === k), [a, b] = room[k], step = (b - a) / Math.max(1, ns.length);
    ns.forEach((n, i) => { P[n.key] = {...n, x: x[k], y: a + step * (i + .5), w, step}; });
  }
  return {f, P, w};
}
const KEEP = 20;                                            // seconds a line counts as used just now
function places(g, W, H, now, o) {
  const {f, P, w} = columns(g, W, H, o);
  const most = Math.max(1, ...f.edges.map(q => q.n));
  const links = f.edges.filter(q => P[q.a] && P[q.b]).map(q => {
    const a = P[q.a], b = P[q.b], x1 = a.x + w / 2, x2 = b.x - w / 2, m = (x1 + x2) / 2;
    // two boxes in one column (a tool a model's service runs): a bow beside them
    const pts = x2 > x1 && o && o.path ? o.path([x1, a.y], [x2, b.y], q) : x2 > x1 ? curve([x1, a.y], [m, a.y], [m, b.y], [x2, b.y]) : curve([x1, a.y], [x1 + 30, a.y], [x1 + 30, b.y], [b.x + w / 2, b.y]);
    return {a: q.a, b: q.b, k: q.k, n: q.n, v: 1 + 49 * q.n / most, live: q.live > 0 || !!q.at && now - q.at < KEEP, p: poly(pts)};
  });
  return {P, links};
}
/* A narrow window: one line of boxes below the other, at most three in each. Every style draws it as the first one does. */
const SLIM = 560;
function stacked(g, W, H, now) {
  const all = ["client", "persona", "model", "backend", "tool", "ref"], f = fold(g, Object.fromEntries(all.map(k => [k, 3])));
  const lines = all.map(k => f.nodes.filter(n => n.kind === k)).filter(l => l.length), w = Math.min(150, (W - 16) / 3), P = {}, step = H / Math.max(1, lines.length);
  lines.forEach((l, i) => l.forEach((n, j) => { P[n.key] = {...n, x: W * (j + .5) / l.length, y: step * (i + .5), w, step}; }));
  const most = Math.max(1, ...f.edges.map(q => q.n)), half = Math.min(20, step / 2);
  const links = f.edges.filter(q => P[q.a] && P[q.b]).map(q => {
    const a = P[q.a], b = P[q.b], down = b.y > a.y, y1 = a.y + (down ? half : -half), y2 = b.y - (down ? half : -half), m = (y1 + y2) / 2;
    return {a: q.a, b: q.b, k: q.k, n: q.n, v: 1 + 49 * q.n / most, live: q.live > 0 || !!q.at && now - q.at < KEEP, p: poly(curve([a.x, y1], [a.x, m], [b.x, m], [b.x, y2]))};
  });
  return {P, links, slim: true};
}
/* The whole route of a box: everything before it and after it. null when nothing is picked. */
function route(sel, m) {
  if (!sel || !m.P[sel]) return null;
  const go = (f, t) => { const s = new Set([sel]), todo = [sel];
    while (todo.length) { const id = todo.pop(); for (const l of m.links) if (l[f] === id && !s.has(l[t])) { s.add(l[t]); todo.push(l[t]); } }
    return s; };
  return new Set([...go("a", "b"), ...go("b", "a")]);
}
function nodeSay(p) {
  if (p.live) return `${p.live} running`;
  return p.n == null ? "" : many(p.n, (KIND[p.kind] || ["use"])[0]);
}
function nodesHtml(S, m) {
  const lit = route(S.sel, m);
  return Object.values(m.P).map(p => `<button type="button" class="d-nd k-${colour(p.kind)}${lit && !lit.has(p.key) ? " off" : ""}${p.live ? " live" : ""}" ` +
    `style="left:${p.x.toFixed(1)}px;top:${(p.ly === undefined ? p.y : p.ly).toFixed(1)}px;width:${p.w.toFixed(0)}px" data-do="${esc("sel:" + p.key)}" aria-pressed="${S.sel === p.key}" title="${esc(p.name)}">` +
    `<span class="cut">${esc(p.kind === "model" ? p.name.split("/").pop() : p.name)}</span><span class="cut dim">${esc(nodeSay(p))}</span></button>`).join("");
}
function pickedHtml(S, m, d) {
  const p = m.P[S.sel];
  if (!p) return "";
  const to = p.more ? "" : {model: "engines", tool: "tools", ref: "tools"}[p.kind] || "";
  const rows = p.kind === "model" ? d.models.filter(x => x.model === p.name && num(x.now)) : [];
  return `<b>${esc(p.more ? `${p.name} ${(KIND[p.kind] || ["", ""])[1]}` : p.name)}</b><span>${esc([
    p.n == null ? "" : `${many(p.n, (KIND[p.kind] || ["use"])[0])} in the last 24 hours`, p.live ? `${p.live} running now` : "",
    rows.length ? `${fmtN(rows.reduce((s, x) => s + x.now, 0))} tokens a second` : "", p.bad ? `${fmtN(p.bad)} failed` : ""].filter(Boolean).join(", "))}</span>` +
    (VIEWS[to] ? btn(p.kind === "ref" ? "page:tools" : `open:${to}:${p.name}${p.kind === "model" ? "|" : ""}`, "Look closer", {cls: "sm", aria: "Look closer at " + p.name}) : "");
}

// ---- drawing ---------------------------------------------------------------------------------
const glow = {};
function sprite(c) {
  if (!glow[c]) {
    const g = document.createElement("canvas"); g.width = g.height = 48;
    const x = g.getContext("2d"), r = x.createRadialGradient(24, 24, 0, 24, 24, 24);
    r.addColorStop(0, c); r.addColorStop(.35, c + "88"); r.addColorStop(1, c + "00");
    x.fillStyle = r; x.fillRect(0, 0, 48, 48); glow[c] = g;
  }
  return glow[c];
}
const MAX_DOTS = 160;
const trace = (x, p) => { x.beginPath(); p.pts.forEach((q, i) => i ? x.lineTo(q[0], q[1]) : x.moveTo(q[0], q[1])); };
/* f(line, how far along, number of the line, number of the dot) for everything that moves now, at most MAX_DOTS. */
function each(m, t, speed, f) {
  let left = MAX_DOTS;
  m.links.forEach((l, i) => {
    if (!l.live || left <= 0) return;
    const n = Math.min(left, Math.max(1, Math.round(Math.sqrt(l.v) * l.p.len / 420))), v = speed * (.7 + Math.sqrt(l.v) / 9);
    left -= n;
    for (let j = 0; j < n; j++) f(l, (t * v + l.p.len * (j / n) + i * 37) % (l.p.len || 1), i, j);
  });
}
LOOKS.forge = {name: "Forge", say: "glowing iron", modes: ["dark", "light"], def: FULL,
  pic: '<path class="m" stroke-width="3" d="M6 12C30 12 34 30 66 30"/><path class="t" stroke-width="2" d="M6 34C28 34 36 14 66 14"/><path class="r" stroke-width="2" d="M6 23C30 23 40 38 66 38"/><circle class="ac f" cx="36" cy="21" r="3"/>',
  ink: .8,                                  // how strongly a line's core is drawn: at least 3 to 1 on the panel (held by a test)
  places: (g, W, H, now) => places(g, W, H, now),
  draw(x, m, t, C, lit) {
    const on = l => !lit || lit.has(l.a) && lit.has(l.b);
    for (const l of m.links) {
      x.globalAlpha = on(l) ? (l.live ? .6 : .32) : .08; x.strokeStyle = C[l.k] || C.m; x.lineWidth = 1.2 + Math.sqrt(l.v) * 1.4;
      trace(x, l.p); x.stroke();
      x.globalAlpha = on(l) ? LOOKS.forge.ink : .08; x.lineWidth = 1.4; x.stroke();
    }
    x.globalCompositeOperation = C.light ? "source-over" : "lighter";
    each(m, t, 130, (l, s) => {
      x.globalAlpha = on(l) ? 1 : .15;
      if (C.light) {                      // a glow is not to be seen on paper: a bead with a white rim
        const q = along(l.p, s); x.beginPath(); x.arc(q[0], q[1], 4.6, 0, 7); x.fillStyle = "#fff"; x.fill();
        x.beginPath(); x.arc(q[0], q[1], 3.2, 0, 7); x.fillStyle = C[l.k] || C.m; x.fill();
        return;
      }
      const g = sprite(C[l.k] || C.m);
      for (let k = 0; k < 7; k++) { const q = along(l.p, s - k * 4), z = 16 - k * 1.8; x.globalAlpha *= .86; x.drawImage(g, q[0] - z / 2, q[1] - z / 2, z, z); }
    });
    x.globalCompositeOperation = "source-over";
  },
};

// ---- on the page -----------------------------------------------------------------------------
const STORE = "fr.dash";
let page = null;                                            // the one that is open

const higher = () => window.innerHeight > window.innerWidth;
function recall() {
  let k = {}; const r = window.__look;
  try { k = dict(JSON.parse(localStorage.getItem(STORE) || "{}")); } catch (e) { /* private window, or not ours */ }
  if (r) Object.assign(k, {std: r.style, stdMode: r.mode, stdWide: r.pages});      // what the router said with this page is newer than what was kept
  return {k, S: state({name: typeof k.name === "string" ? k.name : START, lay: known(k.full) || known(k.lay) || READY[START](), tall: higher(),
    dirty: !!k.dirty, bare: !!k.bare, tuck: Array.isArray(k.tuck) ? k.tuck.filter(x => DEEP[x]) : [], nokey: !!k.nokey, look: LOOKS[k.look] ? k.look : "", std: LOOKS[k.std] ? k.std : FIRST,
    modes: Object.fromEntries(Object.entries(dict(k.modes)).filter(([l, m]) => LOOKS[l] && ["light", "dark", "device"].includes(m))), stdMode: MODES[k.stdMode] ? k.stdMode : "own", wide: k.wide === "on" || k.wide === "off" ? k.wide : "", stdWide: k.stdWide === true, shut: k.shut && typeof k.shut === "object" ? k.shut : {}})};
}

async function mount(el, o) {
  unmount();
  const kept = recall(), quiet = window.matchMedia ? matchMedia("(prefers-reduced-motion: reduce)") : null,
    sun = window.matchMedia ? matchMedia("(prefers-color-scheme: light)") : null;
  const G = page = {el, o, S: kept.S, d: null, saved: [], all: {}, feed: [], got: {}, secs: {}, m: null, clock: 0, off: [], failed: 0, run: kept.k.run};
  // the person's own choice of motion wins; without one the device's wish does
  G.S.run = G.run === undefined ? !(quiet && quiet.matches) : !!G.run;
  el.innerHTML = `<div class="dash"><div class="d-top"></div><div class="d-in"><p class="d-alarm" hidden></p><div class="d-say sr-only" role="status"></div><div class="d-lost" role="alert" hidden></div>` +
    `<div class="d-tick" aria-hidden="true" hidden><div><span></span><span></span></div></div><section class="d-styles" aria-label="Style" hidden></section>` +
    `<section class="d-custom" aria-label="Customize" hidden></section><div class="d-tray" role="group" aria-label="Minimized panels" hidden></div>` +
    `<div class="d-grid"></div><div class="d-frame" aria-hidden="true" hidden></div><p class="d-empty" hidden></p></div><div class="d-ghost" aria-hidden="true" hidden></div><div class="d-undo" hidden></div></div>`;
  const q = s => el.querySelector(s);
  G.root = q(".dash");
  // the page that is open stands in the browser's address: Back works, and a link leads to it
  const path = o.path || {get: () => [], set() {}};
  G.S = turnTo(G.S, path.get());
  const on = (t, e, f, op) => { t.addEventListener(e, f, op); G.off.push(() => t.removeEventListener(e, f, op)); };
  on(G.root, "click", e => { const b = e.target.closest("[data-do]"); if (b && G.root.contains(b)) run(b.dataset.do); });
  on(G.root, "keydown", e => { if (e.key === "Enter" && e.target.id === "dash-name") { e.preventDefault(); run("save"); } });
  if (quiet && quiet.addEventListener) on(quiet, "change", () => { if (G.run === undefined) { G.S = {...G.S, run: !quiet.matches}; show(""); } });
  // how the device and the page around are now
  const around = () => { G.S = {...G.S, device: sun && sun.matches ? "light" : "dark", page: o.theme ? o.theme.get() : G.S.page}; };
  around();
  if (sun && sun.addEventListener) on(sun, "change", () => { around(); show(""); });
  // the theme button in the page's header changed the version of the style
  on(window, "fr-look", () => { const r = document.documentElement.dataset, k = seen(G.S);
    if (onPages(G.S) && r.look === k && LOOKS[k].modes.includes(r.mode)) { G.S = {...G.S, modes: {...G.S.modes, [k]: r.mode}}; keep(); show(""); } });
  // another tab chose a style, a version or where it is shown: here too (its layout stays its own)
  on(window, "storage", e => {
    if (e.key !== STORE || !e.newValue) return;
    const {look, modes, wide: w} = recall().S, x = {look, modes, wide: w};
    if (Object.keys(x).some(n => JSON.stringify(x[n]) !== JSON.stringify(G.S[n]))) { G.S = relook(G.S, x); show(""); } });
  on(window, "keydown", e => {
    const a = e.target;
    if (G.S.nokey) return;
    if ((e.key !== "h" && e.key !== "H") || e.ctrlKey || e.metaKey || e.altKey || e.repeat) return;
    if (a && (a.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName || "")) || o.busy && o.busy()) return;
    run("bare");
  });
  on(window, "hashchange", () => { const T = turnTo(G.S, path.get()); if (JSON.stringify(placeOf(T)) !== JSON.stringify(placeOf(G.S))) { G.S = T; show("page:"); } });
  on(G.root, "input", e => { const V = VIEWS[G.S.view]; if (V && V.input) V.input(G, e); });
  on(G.root, "keydown", e => { const V = VIEWS[G.S.view]; if (V && V.keydown) V.keydown(G, e); });
  on(window, "resize", () => { if (higher() !== G.S.tall) { if (G.move) settle(false); G.S = {...G.S, tall: higher()}; show(""); } });
  on(document, "visibilitychange", () => { if (!document.hidden) ask(); });
  // a panel is moved by its title bar; in Customize by any place of it
  on(G.root, "pointerdown", e => {
    if (G.press || G.move || e.isPrimary === false || e.button || e.ctrlKey || e.metaKey || e.shiftKey || !movable(G.S)) return;
    const s = e.target.closest(".d-pn"), z = e.target.dataset.sz;
    if (s && G.secs[s.dataset.id] && z) {                   // an edge or the corner: at once, by finger too
      e.preventDefault(); G.press = {id: s.dataset.id, by: e.pointerId, x: e.clientX, y: e.clientY, mouse: e.pointerType === "mouse", size: z}; return lift(); }
    if (!s || !G.secs[s.dataset.id] || e.target.closest("button, a, input, select, textarea, label, summary, [data-do]") || !(G.S.edit || e.target.closest(".d-ph"))) return;
    if (e.offsetX > e.target.clientWidth && e.target.scrollHeight > e.target.clientHeight) return;          // its scroll bar
    const p = G.press = {id: s.dataset.id, by: e.pointerId, x: e.clientX, y: e.clientY, mouse: e.pointerType === "mouse"};
    if (!p.mouse) p.t = setTimeout(() => { if (navigator.vibrate) navigator.vibrate(12); lift(); }, HOLD);
  });
  on(window, "pointermove", e => { const p = G.press, m = G.move;
    if (p && p.by === e.pointerId && Math.hypot(e.clientX - p.x, e.clientY - p.y) > SLIP) { if (p.mouse && e.buttons !== 0) lift(); else settle(false); }     // a finger that moves on scrolls
    if (!G.move || G.move.by !== e.pointerId) return;
    if (m && m.mouse && e.buttons === 0) return settle(false);                  // let go outside of the window
    aim(e.clientX, e.clientY); });
  on(G.root, "dblclick", e => { const s = e.target.closest(".d-pn"), id = s && s.dataset.id;            // on an edge: as high as its content again
    if (e.target.dataset.sz && movable(G.S) && G.secs[id]) change(id, `size:${id}:${panelsOf(G.S).find(p => p[0] === id)[1]}:0`, "New size"); });
  on(window, "pointerup", e => { if ((G.move || G.press || {}).by === e.pointerId) settle(true); });
  on(window, "pointercancel", e => { if ((G.move || G.press || {}).by === e.pointerId) settle(false); });
  on(window, "blur", () => settle(false));
  on(window, "keydown", e => { if (e.key === "Escape" && G.move) { e.preventDefault(); settle(false); say(`${nameOf(G.last)} stays as it was`); } }, true);
  // a long press asks for a menu too, and a picture or a link has a drag of its own
  on(G.root, "contextmenu", e => { if (G.move || G.press && !G.press.mouse) e.preventDefault(); });
  on(G.root, "dragstart", e => { if (G.move || G.press) e.preventDefault(); });
  on(q(".d-undo"), "pointerenter", () => { if (G.undo) G.undo.over = true; });
  on(q(".d-undo"), "pointerleave", () => { if (G.undo) G.undo.over = false; });
  const theme = new MutationObserver(() => { around(); G.C = null; G.dirty = true; show(""); });
  theme.observe(document.documentElement, {attributes: true, attributeFilter: ["data-theme"]});
  const size = new ResizeObserver(() => { if (page !== G) return;
    const w = q(".d-grid").clientWidth; if (w !== G.width) { G.width = w; G.tallest = {}; arrange(); } else if (G.box) mapShow(); });
  G.off.push(() => theme.disconnect(), () => size.disconnect(), () => { clearTimeout(G.timer); cancelAnimationFrame(G.raf);
    clearTimeout((G.press || {}).t); clearTimeout((G.undo || {}).t); cancelAnimationFrame((G.move || {}).raf); });
  size.observe(q(".d-grid"));

  function keep() {
    try { localStorage.setItem(STORE, JSON.stringify({name: G.S.name, lay: before(G.S.lay), full: G.S.lay, dirty: G.S.dirty, bare: G.S.bare, tuck: G.S.tuck, shut: G.S.shut, nokey: G.S.nokey, run: G.run, look: G.S.look, std: G.S.std, modes: G.S.modes, stdMode: G.S.stdMode, wide: G.S.wide, stdWide: G.S.stdWide})); } catch (e) { /* private window */ }
  }
  /* The panel is in the hand. The page is not built anew meanwhile (show); the numbers in the panels go on. */
  function lift() {
    const p = G.press;
    clearTimeout(p.t); G.press = null; G.last = p.id;
    if (!movable(G.S) || !G.secs[p.id]) return;
    G.move = {...p, to: "", x0: p.x, y0: p.y}; G.root.classList.add(p.size ? "sizing" : "moving"); if (!p.size) G.secs[p.id].classList.add("held");
    const g = q(".d-ghost"); g.textContent = nameOf(p.id); g.hidden = false;
    if (p.size) {
      const r = G.secs[p.id].getBoundingClientRect(), css = getComputedStyle(q(".d-grid")), gap = parseFloat(css.columnGap), [, w, h] = panelsOf(G.S).find(z => z[0] === p.id);
      const W = q(".d-grid").clientWidth, colw = (W + gap) / 12;
      Object.assign(G.move, {gap, colw, rowh: parseFloat(css.gridAutoRows) * STEPS, dx: r.right - p.x, dy: r.bottom - p.y, was: {w, h, py: r.height + gap, n: Math.round((r.width + gap) / colw), least: widthAt(p.id, 3, W, gap)}});
    }
    aim(p.x, p.y);
    const roll = () => { const m = G.move; if (!m) return;                      // near the edge of the window the page goes along
      const by = Math.hypot(m.x - m.x0, m.y - m.y0) <= SLIP ? 0 : m.y < 70 ? m.y - 70 : m.y > innerHeight - 70 ? m.y - innerHeight + 70 : 0;
      if (by) { scrollBy(0, by / 4); aim(m.x, m.y); }
      m.raf = requestAnimationFrame(roll); };
    G.move.raf = requestAnimationFrame(roll);
  }
  /* Where it would go: the panel under the pointer. Between two panels the last one stays the aim. */
  function aim(x, y) {
    const m = G.move, t = m.size ? null : document.elementFromPoint(x, y), s = t && t.closest(".d-pn");
    m.x = x; m.y = y; q(".d-ghost").style.transform = `translate(${x + 14}px, ${y + 14}px)`;
    if (m.size) {                                           // the frame shows the size it would have
      const r = G.secs[m.id].getBoundingClientRect(), o = q(".d-in").getBoundingClientRect(), f = q(".d-frame");
      const [w, h] = sized(m.size, x + m.dx - r.left + m.gap, y + m.dy - r.top + m.gap, m.colw, m.rowh, m.was);
      m.to = w === m.was.w && h === m.was.h ? "" : `${w}:${h}`;
      f.hidden = false; f.style.left = `${r.left - o.left}px`; f.style.top = `${r.top - o.top}px`;
      f.style.width = `${(w === m.was.w ? r.width : w * m.colw - m.gap)}px`; f.style.height = `${h && h !== m.was.h ? h * m.rowh - m.gap : r.height}px`;
      q(".d-ghost").textContent = `${nameOf(m.id)}: ${w} of 12 wide, ${rowsText(m.id, h)}`;
      return;
    }
    if (t && t === q(".d-grid")) return;
    const to = s && G.secs[s.dataset.id] === s && s.dataset.id !== m.id ? s.dataset.id : "";
    if (to === m.to) return;
    if (m.to) G.secs[m.to].classList.remove("before", "after");
    m.to = to;
    if (to) { const ids = panelsOf(G.S).map(p => p[0]); s.classList.add(ids.indexOf(m.id) < ids.indexOf(to) ? "after" : "before"); }
  }
  /* The end of it: dropped, or put back where it was. */
  function settle(drop) {
    const m = G.move, late = G.late;
    if (G.press) { clearTimeout(G.press.t); G.press = null; }
    if (!m) return;
    G.move = null; G.late = undefined; cancelAnimationFrame(m.raf); q(".d-ghost").hidden = true;
    G.root.classList.remove("moving", "sizing"); G.secs[m.id].classList.remove("held"); q(".d-frame").hidden = true;
    if (m.to && !m.size) G.secs[m.to].classList.remove("before", "after");
    if (late !== undefined) show(late);
    if (!drop || !m.to || !movable(G.S)) return late === undefined ? arrange() : undefined;      // what came meanwhile gets its place
    change(m.id, `${m.size ? "size" : "drop"}:${m.id}:${m.to}`, m.size ? "New size" : "Moved");
  }
  /* One change by hand, with its Undo. */
  function change(id, cmd, what) {
    const {lay, name, dirty} = G.S;
    run(cmd);
    if (G.S.lay === lay) return;
    G.undo = {id, was: {lay, name, dirty}, lay: G.S.lay, name: G.S.name, over: false};
    const u = q(".d-undo"); put(u, `<span>${what}: ${esc(nameOf(id))}</span>` + btn("unmove", "Undo")); u.hidden = false;
    say(`${what}: ${nameOf(id)}. Undo is at the bottom for some seconds.`);
    const wait = () => { G.undo.t = setTimeout(() => G.undo.over || u.contains(document.activeElement) ? wait() : gone(), UNDO); };
    wait();
  }
  function gone() { clearTimeout(G.undo.t); G.undo = null; const u = q(".d-undo"); put(u, ""); u.hidden = true; }
  const say = t => { q(".d-say").textContent = t; };
  function put(e, html) { if (e.__html === html) return false; e.innerHTML = html; e.__html = html; return true; }
  /* The same, and the button that had the focus has it again. */
  function swap(b, html) {
    const a = document.activeElement, had = a !== b && b.contains(a) ? a.dataset.do || a.id : "";
    if (!put(b, html) || !had) return;
    const n = [...b.querySelectorAll("[data-do]")].find(x => x.dataset.do === had) || (/^[\w-]+$/.test(had) ? b.querySelector("#" + had) : null) || b;
    n.focus({preventScroll: true});
  }

  /* One click. The ones that need the router come first; the rest is act(). */
  async function run(cmd) {
    if (G.move) settle(false);                             // a key, or another finger on a button
    if (cmd === "unmove") {                                // the whole layout as it was, not a second move
      const u = G.undo;
      if (!u) return;
      G.S = {...G.S, ...u.was}; keep(); show(cmd);
      return say(`${nameOf(u.id)} is back as it was`);
    }
    const name = cmd.slice(cmd.indexOf(":") + 1);
    try {
      if (cmd === "save") {
        const want = ((q("#dash-name") || {}).value || "").trim().split(/\s+/).join(" ");
        if (!want) { (q("#dash-name") || el).focus(); return o.toast("Give the layout a name first", true); }
        const find = l => l.find(x => x.name.toLowerCase() === want.toLowerCase()), knew = find(G.saved);
        const there = (await o.api("dash/layouts")).layouts;  // another browser may have been here
        if (page !== G) return;                               // G.saved stays as it was until a yes, or the next Save would not ask
        const same = find(there), new2 = same && knew && same.at !== knew.at;
        if (same && (same.name !== G.S.name || new2 || !knew) && !confirm(new2 ? `${same.name} was changed by another browser since. Replace it?` : `Replace the layout ${same.name}?`)) return;
        G.saved = (await o.api("dash/layouts", {method: "POST", body: {name: want, layout: G.S.lay, replace: !!same}})).layouts;
        if (page !== G) return;
        G.S = {...G.S, name: want, dirty: false}; if (G.undo) gone(); keep(); show(cmd);
        return o.toast(`Saved as ${G.S.name}`);
      }
      if (cmd.startsWith("delete:")) {
        if (!confirm(`Delete the layout ${name} for every browser? This cannot be undone.`)) return;
        G.saved = (await o.api("dash/layouts/delete", {method: "POST", body: {name}})).layouts;
        if (page !== G) return;
        if (G.S.name === name) G.S = {...G.S, name: START, dirty: true};      // what is shown stays
        keep(); show(cmd);
        return o.toast(`${name} is deleted`);
      }
      if (cmd.startsWith("std:")) {
        G.all = await o.api("dash/settings", {method: "POST", body: {style: name}});
        if (page !== G) return;
        G.S = relook(G.S, {std: G.all.style}); keep(); show(cmd);
        return o.toast(`${LOOKS[name].name} is the style of every browser that did not choose one`);
      }
      if (cmd.startsWith("stdmode:")) {
        G.all = await o.api("dash/settings", {method: "POST", body: {mode: name}});
        if (page !== G) return;
        G.S = {...G.S, stdMode: name}; keep(); show(cmd);
        return o.toast(`${MODES[name]}: for every browser that did not choose light or dark`);
      }
      if (cmd.startsWith("stdwide:")) {
        G.all = await o.api("dash/settings", {method: "POST", body: {pages: name === "on"}});
        if (page !== G) return;
        G.S = {...G.S, stdWide: G.all.pages === true}; keep(); show(cmd);
        return o.toast(name === "on" ? "The style is shown on the other pages too, in every browser that did not choose" : "The other pages keep their own colours, in every browser that did not choose");
      }
      if (cmd.startsWith("first:")) {
        G.all = await o.api("dash/settings", {method: "POST", body: {first_page: name}});
        if (page === G) show(cmd);
        return o.toast(`${name} opens first now, in every browser`);
      }
    } catch (e) { return o.toast(e.stale ? "The layout was not saved: the page was left" : e.message, true); }
    if (cmd === "ask") return ask(true);
    if ((cmd === "flip" || cmd.startsWith("mode:")) && seen(G.S) === FIRST) {        // the page's own theme, menu and all
      const m = asked(G.S, cmd);
      if (m && o.theme) { o.theme.set(m); around(); G.C = null; G.dirty = true; show(cmd); }
      return;
    }
    if (/^(wider|higher):/.test(cmd)) {                     // from the size that is seen
      const [how, id, n] = cmd.split(":"), p = panelsOf(G.S).find(z => z[0] === id), s = G.secs[id];
      if (!p) return;
      const grid = q(".d-grid"), W = grid.clientWidth, gap = W ? parseFloat(getComputedStyle(grid).columnGap) || 0 : 0, at = W && s && +(s.style["--w"] || s.style.getPropertyValue("--w")) || p[1];
      const w = Math.max(3, Math.min(12, at + +n));
      if (how === "wider" && W && w < widthAt(id, 3, W, gap)) return o.toast(`${nameOf(id)} cannot be read narrower than this in a window of this width`);
      const h = p[2] || Math.round(+(s ? s.style["--h"] || s.style.getPropertyValue("--h") : 0) / STEPS) || usual(id)[2];
      return run(how === "wider" ? `size:${id}:${w}:${p[2]}` : `size:${id}:${p[1]}:${Math.max(ROWS_LEAST, Math.min(MOST, h + +n))}`);
    }
    const was = G.S;
    G.S = act(G.S, cmd, G.saved);
    if (G.S === was) { if (cmd === "undo") o.toast(G.have ? `${was.name} is not on the router any more. Save your layout to keep it.` : "The saved layouts were not read yet: try again in a moment.", true); return; }
    if (cmd === "run") G.run = G.S.run;                    // only this click is a choice of motion
    keep();
    if (placeOf(was).join("/") !== placeOf(G.S).join("/")) path.set(placeOf(G.S), was.view !== G.S.view);
    show(cmd);
    if (was.view !== G.S.view) { say(`${G.S.view ? VIEWS[G.S.view].name : "Dashboard"} is open`); if (window.scrollTo && window.scrollY > 0) window.scrollTo(0, 0); }
    else if (was.all.length > G.S.all.length) { const s = G.secs[cmd.slice(4)]; if (s && s.scrollIntoView) s.scrollIntoView({block: "nearest"}); }      // a long list was shut again
    if (cmd.startsWith("mini:")) say(`${nameOf(name)} is minimized`);
    else if (cmd.startsWith("restore:")) say(`${nameOf(name)} is back`);
    else if (cmd === "bare") say(G.S.bare ? "Controls are hidden. The button Show controls brings them back." : "Controls are shown");
  }

  const stay = e => { if (G.move && e.cancelable) e.preventDefault(); };
  /* Everything but the numbers. The focus goes to the same button, or to the one that undoes it. */
  function show(cmd) {
    if (G.move) { G.late = cmd; return; }                  // never under a drag: afterwards
    const S = G.S, had = document.activeElement && G.root.contains(document.activeElement) ? document.activeElement : null;
    const typed = q("#dash-name") ? q("#dash-name").value : null;
    if (G.undo && (S.lay !== G.undo.lay || S.name !== G.undo.name || !movable(S))) gone();       // something else was changed since
    G.root.classList.toggle("bare", S.bare); G.root.classList.toggle("wall", S.lay.wall);
    G.root.classList.toggle("cp", S.lay.compact); G.root.classList.toggle("editing", S.edit && movable(S)); G.root.classList.toggle("movable", movable(S)); G.root.classList.toggle("tall", S.tall);
    document.body.classList.toggle("dash-bare", S.bare || !has(S, "menu"));
    if (G.root.dataset.look !== seen(S) || G.root.dataset.mode !== mode(S)) {
      G.root.dataset.look = el.dataset.look = seen(S); G.root.dataset.mode = el.dataset.mode = mode(S); G.C = null; G.dirty = true; }
    if (o.theme && o.theme.paint) o.theme.paint(onPages(S), {style: S.std, mode: S.stdMode, pages: S.stdWide});
    const st = q(".d-styles"), sh = stylesHtml(S); put(st, sh); st.hidden = !sh;
    tick();
    put(q(".d-top"), barHtml(S, null)); figures();
    const c = q(".d-custom"), html = customHtml(S, G.saved, G.d, G.all);
    if (put(c, html) && typed !== null && q("#dash-name") && cmd !== "save" && !/^(load|ready|delete):/.test(cmd || "")) q("#dash-name").value = typed;
    c.hidden = !html;
    const t = q(".d-tray"), tray = trayHtml(S); put(t, tray); t.hidden = !tray;
    const grid = q(".d-grid"), vis = visible(S);
    for (const id of Object.keys(G.secs)) if (!vis.some(p => p[0] === id)) {
      if (id === "flow") { size.unobserve(G.box); G.box = G.cv = G.m = null; }
      G.secs[id].remove(); delete G.secs[id];
    }
    vis.forEach(([id, w, h], i) => {
      let s = G.secs[id];
      if (!s) {
        s = G.secs[id] = document.createElement("section");
        s.className = "d-pn p-" + id; s.dataset.id = id; s.setAttribute("aria-labelledby", "dash-h-" + id);
        // the body is the last one; "N more" stands below it on the page
        s.innerHTML = `<div class="d-ph"></div><div class="d-foot" hidden></div>${PANELS[id] ? '<i class="d-sz" data-sz="e"></i><i class="d-sz" data-sz="s"></i><i class="d-sz" data-sz="se"></i>' : ""}` +
          `<div class="d-pb"></div>`;
        if (id === "flow") {
          s.lastChild.innerHTML = `<div class="d-map"><canvas aria-hidden="true"></canvas><div class="d-nodes"></div><p class="d-none" hidden></p><p class="d-err" hidden></p><div class="d-picked" hidden></div></div>`;
          G.box = s.querySelector(".d-map"); G.cv = s.querySelector("canvas"); size.observe(G.box);
        }
      }
      if (grid.children[i] !== s) grid.insertBefore(s, grid.children[i] || null);
      s.style.setProperty("--w", w); s.style.setProperty("--h", (h || (DEEP[id] ? 3 : usual(id)[2])) * STEPS);           // until it is measured
      // once a panel is in the hand the finger moves it and not the page; a browser wants to know before the touch who may say so
      s.firstChild.ontouchmove = movable(S) && !S.edit ? stay : null; s.ontouchmove = movable(S) && S.edit ? stay : null;
      put(s.firstChild, headHtml(S, id));
    });
    const e = q(".d-empty"); e.hidden = vis.length > 0; e.textContent = vis.length ? "" : emptyText(S);
    G.tallest = {}; dig(); bodies();
    // a button that was rebuilt, or that stands in a panel that moved, has lost it
    if (had && had.isConnected && !had.closest("[hidden]")) { if (document.activeElement !== had) had.focus({preventScroll: true}); } else if (had) {
      const id = (cmd || "").slice((cmd || "").indexOf(":") + 1), undo = {mini: "restore:", restore: "mini:"}[(cmd || "").split(":")[0]];
      const to = /^(open|page):/.test(cmd || "") ? button("page:" + S.view) || button("page:") || button("bare") : had.id === "dash-name" ? q("#dash-name") : button(had.dataset.do) || undo && button(undo + id) || button("edit") || button("bare");
      if (to) to.focus();
    }
  }
  /* The figures of the top alone, so that its buttons stay the same ones. */
  function figures() {
    const set = (e, t) => { if (e && e.textContent !== t) e.textContent = t; }, a = q(".d-alarm"), al = alarm(G.S, G.d);
    set(q(".d-title h2"), headline(G.d)); set(q(".d-speed .num"), G.d ? fmtN(G.d.tps) : "–"); set(a, al); a.hidden = !al;
  }
  /* Its text changes in place, so that the line does not start over with every answer. */
  function tick() { const t = q(".d-tick"), h = tickHtml(G.S, G.d), run = t.firstChild; put(run.firstChild, h); put(run.lastChild, h); run.classList.toggle("run", G.S.run && !G.failed); t.hidden = !h; }
  function bodies() {
    const sel = window.getSelection && getSelection(), held = Object.values(G.secs).some(s => sel && !sel.isCollapsed && s.lastChild.contains(sel.anchorNode));
    G.held = held ? G.held || Date.now() : 0;
    for (const id of Object.keys(G.secs)) {
      if (id === "flow") { mapShow(); continue; }
      if (id === (G.move || G.press || {}).id) continue;     // a finger on it would lose its hold with the text it lies on
      const b = G.secs[id].lastChild;
      // no list gets a cut row under a drag: the ones that show only a part wait for its end
      if (G.move && !G.secs[id].querySelector(".d-foot").hidden) continue;
      // text somebody is selecting is left alone, for half a minute
      if (held && b.contains(sel.anchorNode) && Date.now() - G.held < 30000) continue;
      swap(b, bodyHtml(id, G.d, G.S, G.feed, G.got));
    }
    arrange();
    if (VIEWS[G.S.view] && VIEWS[G.S.view].paint) VIEWS[G.S.view].paint(G);
  }
  /* What of a panel's text can be left out one by one: the rows of a list, or the boxes of a grid in it. */
  const rowsOf = b => [...b.children].flatMap(x => x.matches(".d-gauges, .d-health, .d-queue") ? [...x.children] : x.matches(".d-err, .d-none, .d-tool.dim, .d-tall, .d-ax") ? [] : [x]);
  const counted = x => x.dataset.more === undefined ? 1 : +x.dataset.more, low = xs => Math.max(...xs.map(x => x.getBoundingClientRect().bottom));
  /* Every panel gets its place and its height, and shows the rows that fit whole. Not under a hand. */
  function arrange() {
    const grid = q(".d-grid"), W = grid.clientWidth, S = G.S;
    if (G.move || !W || !grid.getBoundingClientRect) return;
    const css = getComputedStyle(grid), step = parseFloat(css.gridAutoRows), gap = parseFloat(css.columnGap), phone = W <= PHONE, now = Date.now();
    if (!step) return;
    const list = visible(S).map(([id, w, h]) => ({id, s: G.secs[id], b: G.secs[id].lastChild, w: widthAt(id, w, W, gap), rows: phone ? PHONE_ROWS[id] || 0 : h}));
    // on a detail page one that does not fit beside the last takes what is left there, if it can be read in that
    if (VIEWS[S.view]) list.reduce((left, p) => { const least = widthAt(p.id, 3, W, gap); if (p.w > left) p.w = left >= least ? left : p.w; return (left >= p.w ? left : 12) - p.w; }, 12);
    for (const p of list) {
      p.all = S.all.includes(p.id); p.fit = !p.rows || p.all && opens(p.id);
      p.s.style.setProperty("--w", p.w); p.s.style.setProperty("--x", 1);     // (where it stood it could reach past the last column)
      p.s.classList.toggle("fit", p.fit);
      p.list = !id0(p.id) ? [] : DEEP[p.id] ? [...p.b.querySelectorAll(".it")] : rowsOf(p.b); p.tail = !!p.b.querySelector(".tail"); p.list.forEach(x => { if (x.hidden) x.hidden = false; });
      const f = p.s.querySelector(".d-foot"); f.classList.add("apart");      // measured without its line, which is counted on top; hidden it would lose the focus
    }
    for (const p of list) {
      if (!p.fit || p.id === "flow") { p.h = (p.rows || MAP_ROWS) * STEPS; continue; }
      const n = CAP[p.id], over = !(p.list.length > n) ? 0 : p.all ? -MORE : Math.max(0, low(p.list) - low(p.list.slice(0, n)) - MORE);
      const need = Math.ceil((p.s.getBoundingClientRect().height - over + gap) / step), was = G.tallest[p.id];
      // higher at once, lower only after a minute: the page below must not jump with every request
      p.h = was && was.h > need && now - was.at < 60000 ? was.h : need;
      G.tallest[p.id] = {h: p.h, at: p.h === need ? now : was.at};
    }
    const at = pack(list, !!VIEWS[S.view] || S.tall && !S.lay.tall);
    for (const p of list) { const a = at[p.id], set = (k, v) => p.s.style.setProperty(k, v);
      set("--w", a.w); set("--x", a.x + 1); set("--y", a.y + 1); set("--h", a.h); p.s.classList.remove("fit"); p.s.classList.add("set"); }
    const cut = list.map(p => { if (!p.list.length) return 0;
      // what stands below the list on a detail page (what the colours mean) stays: the rows have the height above it
      const f = p.b.getBoundingClientRect(), under = DEEP[p.id] ? Math.max(0, p.b.children[p.b.children.length - 1].getBoundingClientRect().bottom - low(p.list)) : 0;
      const n = whole(p.list.map(x => x.getBoundingClientRect().bottom - f.top), p.b.clientHeight - under, MORE);
      return n && n < p.list.length && !counted(p.list[n - 1]) ? n - 1 : n; });                 // no heading without a row
    list.forEach((p, i) => { if (!id0(p.id)) return;
      // of a request that runs the last steps are seen, of all others the first ones
      const k = p.list.length - cut[i], [rest, seen] = p.tail ? [p.list.slice(0, k), p.list.slice(k)] : [p.list.slice(cut[i]), p.list.slice(0, cut[i]).reverse()];
      // the row with the focus and the chosen one are seen, in the place of the last that fit
      const mine = x => x === document.activeElement || x.contains(document.activeElement) || x.classList.contains("on") || x.getAttribute("aria-pressed") === "true";
      for (const x of rest.filter(mine)) { const y = seen.find(z => counted(z) && !mine(z)); if (y) { seen.splice(seen.indexOf(y), 1); rest[rest.indexOf(x)] = y; } }
      const n = rest.reduce((s, x) => s + counted(x), 0), f = p.s.querySelector(".d-foot");
      const show = n > 0 || !opens(p.id) && rest.length > 0 || p.all && (p.list.length > CAP[p.id] || p.rows > 0);
      rest.forEach(x => { x.hidden = true; }); swap(f, show ? moreHtml(p.id, n, p.tail) : ""); if (f.hidden !== !show) f.hidden = !show; f.classList.remove("apart"); });
    if (G.box) mapShow();
  }
  G.off.push(() => { if (G.cut) G.cut.abort(); });
  const id0 = id => id !== "flow";                          // a panel with a list
  /* What a detail page asks for on top of the dashboard's answer: read when the page opens or another thing is chosen, and again
     when it is old. What nobody chose is chosen as soon as there is something to choose from. */
  function dig() {
    const V = VIEWS[G.S.view] || HOME;
    if (document.hidden) return;
    const at = V.first(G.S, G.got, G.d);
    if (at) { G.S = {...G.S, at}; path.set(placeOf(G.S), false); }
    for (const [name, ask, every, ends] of V.asks(G.S, G.got)) {
      let x = G.got[name];
      if (!x || x.ask !== ask) x = G.got[name] = {ask, d: null, at: 0, err: ""};
      if (x.since ? Date.now() - x.since < 60000 : x.at && Date.now() - x.at < (x.err ? Math.min(every, 300) : every) * 1000) continue;
      const my = x.since = Date.now(), here = () => page === G && G.got[name] === x && x.since === my;
      if (ends && typeof AbortController !== "undefined") G.cut = new AbortController();
      (ends && G.cut ? o.api(ask, {signal: G.cut.signal}) : o.api(ask)).then(d => { if (here()) { x.d = d; x.err = ""; x.none = false; } },
        e => { if (here() && !(e && e.stale)) { x.none = e.status === 404; x.err = x.none ? e.message.replace(/ \(HTTP \d+\)$/, "") : e.message; if (x.none) x.d = null; } })
        .then(() => { if (!here()) return; x.since = 0; x.at = Date.now(); dig(); bodies(); });
    }
  }
  function mapShow() {
    if (!G.box) return;
    const W = G.box.clientWidth, H = G.box.clientHeight, no = G.box.querySelector(".d-none"), pk = G.box.querySelector(".d-picked");
    if (!W || !H) return;
    const g = G.d ? graph(G.d, G.S) : {nodes: [], edges: [], more: {}};
    G.m = (W < SLIM ? stacked : LOOKS[seen(G.S)].places)(g, W, H, G.d ? G.d.ts : 0);
    if (G.S.sel && !G.m.P[G.S.sel]) G.S = {...G.S, sel: ""};
    const nd = G.box.querySelector(".d-nodes"), a = document.activeElement, had = nd.contains(a) ? a.dataset.do : "";
    if (put(nd, nodesHtml(G.S, G.m)) && had) { const b = [...nd.children].find(x => x.dataset.do === had); if (b) b.focus(); }
    const src = G.d ? trouble(G.d, "day") : {say: ""}, err = G.box.querySelector(".d-err");
    err.textContent = src.say; err.hidden = !src.say;
    no.hidden = g.nodes.length > 0 || src.blank;
    no.textContent = !G.d ? "Asking the router…" : G.d.map.nodes.length ? hidden : G.d.day ? "No traffic in the last 24 hours." : adding;
    const pick = G.d ? pickedHtml(G.S, G.m, G.d) : ""; swap(pk, pick); pk.hidden = !pick;
    G.lit = route(G.S.sel, G.m); G.dirty = true;
  }
  function paint() {
    const cv = G.cv, m = G.m;
    if (!cv || !m) return;
    const W = G.box.clientWidth, H = G.box.clientHeight, dpr = Math.min(1.5, window.devicePixelRatio || 1), w = Math.round(W * dpr), h = Math.round(H * dpr);
    if (!w || !h) return;
    if (cv.width !== w || cv.height !== h) { cv.width = w; cv.height = h; }
    if (!G.C) {
      const st = getComputedStyle(G.root), v = k => st.getPropertyValue(k).trim();
      G.C = {light: st.colorScheme === "light", font: st.getPropertyValue("--num-font").trim() || "sans-serif"};
      for (const k of ["m", "t", "r", "tk", "nb"]) G.C[k] = v("--d-" + k);
      for (const [k, n] of [["bg", "--bg"], ["pn", "--panel"], ["ln", "--line"], ["fg", "--fg"], ["dim", "--fg-2"], ["ac", "--accent"]]) G.C[k] = v(n);
    }
    const x = cv.getContext("2d");
    x.setTransform(dpr, 0, 0, dpr, 0, 0); x.globalAlpha = 1; x.globalCompositeOperation = "source-over"; x.setLineDash([]);
    x.clearRect(0, 0, W, H); x.lineCap = "round"; x.lineJoin = "round";
    x.textAlign = "left"; LOOKS[m.slim ? FIRST : seen(G.S)].draw(x, m, G.clock, G.C, G.lit, {W, H, d: G.d});
  }
  // at most 30 pictures a second, none while nothing moves; a hidden page gets no frames at all
  function frame(ts) {
    if (page !== G) return;
    G.raf = requestAnimationFrame(frame);
    if (ts - (G.at || 0) < 31) return;
    const dt = Math.min(.1, (ts - (G.at || ts)) / 1000);
    G.at = ts;
    const V = VIEWS[G.S.view];
    if (V && V.tick) V.tick(G, dt);
    const moves = G.S.run && !G.failed && G.m && G.m.links.some(l => l.live);
    if (moves) G.clock += dt;
    if (moves || G.dirty) { G.dirty = false; paint(); }
  }
  async function ask(again) {
    clearTimeout(G.timer);
    if (page !== G) return;
    if ((!G.asking || again === true) && !document.hidden) {
      const my = G.turn = (G.turn || 0) + 1;                // "Try again" does not wait for one that hangs
      G.asking = true;
      let wait;
      try {
        // a router that takes the question and never answers is lost too
        const ctl = typeof AbortController === "undefined" ? null : new AbortController();
        const late = new Promise((_, no) => (function arm(from) { wait = setTimeout(() => {
          if (Date.now() - from > 12000) return arm(Date.now());        // the page stood still, for instance while it asked for the key
          no(new Error("nothing came back in 10 seconds")); if (ctl) ctl.abort(); }, 10000); })(Date.now()));
        const d = await Promise.race([o.api("dash", ctl ? {signal: ctl.signal} : {}), late]);
        if (page !== G || my !== G.turn) return;
        if (!d.map || !d.requests) throw new Error("the answer is not a dashboard");
        G.feed = [...news(G.d, d), ...G.feed].slice(0, 30);
        const same = G.d && JSON.stringify(G.d.models.map(m => m.model)) === JSON.stringify(d.models.map(m => m.model));
        G.d = d; G.failed = 0; G.denied = false;
        figures(); tick();
        if (!G.have) loadSaved();
        if (G.S.edit && !same && !(document.activeElement && document.activeElement.id === "dash-name")) show("data"); else { dig(); bodies(); }
      } catch (e) {
        if (e && e.stale || page !== G || my !== G.turn) return;
        G.failed = G.failed || Date.now() / 1000; G.why = e.message;
        G.denied = e.status === 401 || e.status === 403;     // asking again would only ask for the key again
      } finally { clearTimeout(wait); if (my === G.turn) G.asking = false; }
      const lost = q(".d-lost"), there = lost.contains(document.activeElement);
      if (there && !G.failed) (button("edit") || button("bare")).focus();
      lost.hidden = !G.failed; G.root.classList.toggle("lost", !!G.failed);
      put(lost, G.failed ? `No answer from the router since ${clock(G.failed)}: ${esc(G.why)}. ${G.d ? "The numbers are the last ones it gave." : ""} ${btn("ask", "Try again", {cls: "sm"})}` : "");
    }
    if (!G.denied) G.timer = setTimeout(ask, G.failed ? 5000 : 2000);
    if (G.failed) tick();                                   // its line stands still too
  }
  /* The saved layouts and the settings: another browser may have changed them. */
  function loadSaved() {
    if (Date.now() - (G.tried || 0) < 20000) return;
    G.tried = Date.now();
    Promise.all([o.api("dash/layouts"), o.api("dash/settings")]).then(([l, s]) => {
      if (page !== G) return;
      G.saved = l.layouts || []; G.all = s; G.have = true;
      if (MODES[s.mode] && s.mode !== G.S.stdMode) { G.S = {...G.S, stdMode: s.mode}; keep(); }
      if ((s.pages === true) !== G.S.stdWide) { G.S = {...G.S, stdWide: s.pages === true}; keep(); }
      if (LOOKS[s.style] && s.style !== G.S.std) { G.S = relook(G.S, {std: s.style}); keep(); }
      if (!G.S.dirty && !READY[G.S.name]) {
        const x = G.saved.find(y => y.name === G.S.name), n = x && known(x.layout);
        G.S = n ? {...G.S, lay: n} : {...G.S, name: START, dirty: true};
        keep();
      }
      show("");
    }).catch(e => { if (!(e && e.stale) && page === G && !G.told) { G.told = true; o.toast("The saved layouts could not be read: " + e.message, true); } });
  }
  function button(cmd) { return [...G.root.querySelectorAll("[data-do]")].find(b => b.dataset.do === cmd); }

  show("");
  G.raf = requestAnimationFrame(frame);
  ask();
}
function unmount() {
  if (!page) return;
  const G = page;
  page = null;
  G.off.forEach(f => f());
  document.body.classList.remove("dash-bare");
  delete G.el.dataset.look; delete G.el.dataset.mode;
}

const Dash = {VIEWS, DEEP, BODY, turnTo, placeOf, go, doing, speedTip, stepsHtml, btn, none, bar, cells, cols, num, pct, clock, many, modelOff, adding, dict, LOOKS, MODES, seen, mode, onPages, stylesHtml, tickHtml, columns, curve, sprite, each, trace, KEEP, MAX_DOTS, mount, unmount, PANELS, PARTS, READY, FULL, EXTRA, HOME, side, tallOf, before, widthAt, pack, whole, sized, moreHtml, stacked, SECTIONS, LAYERS, state, act, known, visible, barHtml, trayHtml, customHtml,
  headHtml, bodyHtml, emptyText, headline, alarm, trouble, news, graph, fold, places, route, nodesHtml, pickedHtml, fmtN, fmtMs, fmtDur, fmtB, esc, poly, along};
if (typeof module !== "undefined" && module.exports) module.exports = Dash; else root.Dash = Dash;
})(typeof window === "undefined" ? globalThis : window);
