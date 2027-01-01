// A stand-in for the few things of a browser page that dash.js uses, for the tests that open the
// page (test_dash_page_v402.py). It parses the HTML dash.js writes itself, nothing else. Time stands
// still: tick(ms) lets timers and drawing run.
"use strict";
const VOID = new Set(["input", "br", "path", "circle", "polyline", "rect"]);
const plain = s => s.replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&amp;/g, "&");
const G = globalThis;
let now = 1e12, timers = [], frames = [], ids = 1;
Date.now = () => now;
G.setTimeout = (f, ms) => { timers.push({id: ++ids, at: now + (ms || 0), f}); return ids; };
G.clearTimeout = id => { timers = timers.filter(t => t.id !== id); };
G.requestAnimationFrame = f => { frames.push({id: ++ids, f}); return ids; };
G.cancelAnimationFrame = id => { frames = frames.filter(t => t.id !== id); };
const turn = () => new Promise(r => setImmediate(r));
async function tick(ms) {
  for (const end = now + ms; now < end;) {
    now = Math.min(end, now + 33);
    const f = frames; frames = []; f.forEach(x => x.f(now));
    const due = timers.filter(t => t.at <= now); timers = timers.filter(t => t.at > now); due.forEach(t => t.f());
    await turn();
  }
}
class Target {
  constructor() { this.on = {}; }
  addEventListener(t, f) { (this.on[t] = this.on[t] || []).push(f); }
  removeEventListener(t, f) { this.on[t] = (this.on[t] || []).filter(x => x !== f); }
  fire(t, e) { e = {type: t, target: this, preventDefault() {}, ...e}; for (let n = this; n; n = n.parentNode) (n.on && n.on[t] || []).forEach(f => f(e)); return e; }
  listeners() { return Object.values(this.on).reduce((s, a) => s + a.length, 0); }
}
class El extends Target {
  constructor(tag) { super(); this.tagName = tag.toUpperCase(); this.attrs = {}; this.children = []; this.parentNode = null; this.dataset = {}; this.value = ""; this.text = "";
    this.style = {setProperty: (k, v) => { this.style[k] = v; }};
    const c = this.classes = new Set();
    this.classList = {toggle: (k, on) => { on = on === undefined ? !c.has(k) : on; if (on) c.add(k); else c.delete(k); return on; }, add: k => c.add(k), remove: (...k) => k.forEach(x => c.delete(x)), contains: k => c.has(k)}; }
  set className(v) { this.classes.clear(); v.split(/\s+/).filter(Boolean).forEach(k => this.classes.add(k)); }
  setAttribute(k, v) { this.attrs[k] = v; if (k === "class") this.className = v; if (k === "id") this.id = v; if (k === "value") this.value = v;
    if (k.startsWith("data-")) this.dataset[k.slice(5)] = v; if (k === "hidden") this.hidden = true; }
  getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
  get lastChild() { return this.children[this.children.length - 1]; }
  get firstChild() { return this.children[0]; }
  get textContent() { return this.text + this.children.map(c => c.textContent).join(""); }
  set textContent(t) { this.children.forEach(c => { c.parentNode = null; }); this.children = []; this.text = t; }
  set innerHTML(h) { this.textContent = ""; parse(this, h); }
  remove() { const p = this.parentNode; if (p) p.children = p.children.filter(c => c !== this); this.parentNode = null; }
  // a browser takes the focus away from what is moved
  insertBefore(e, ref) { if (e.contains(G.document.at)) G.document.at = null; e.remove(); this.children.splice(ref ? this.children.indexOf(ref) : this.children.length, 0, e); e.parentNode = this; }
  contains(e) { for (; e; e = e.parentNode) if (e === this) return true; return false; }
  get isConnected() { return G.document.body.contains(this); }
  matches(sel) { return sel.split(",").some(s => { const parts = s.trim().split(/\s+/); let n = this; if (!n.one(parts.pop())) return false;
    while (parts.length) { const p = parts.pop(); do n = n.parentNode; while (n && !n.one(p)); if (!n) return false; } return true; }); }
  one(s) { return [...s.matchAll(/^[a-z][\w-]*|\.[\w-]+|#[\w-]+|\[[^\]]+\]/gi)].every(([m]) => m[0] === "." ? this.classes.has(m.slice(1)) : m[0] === "#" ? this.id === m.slice(1)
    : m[0] === "[" ? (m === "[hidden]" ? !!this.hidden : m.slice(1, -1) in this.attrs) : this.tagName === m.toUpperCase()); }
  closest(s) { for (let n = this; n; n = n.parentNode) if (n.matches && n.matches(s)) return n; return null; }
  querySelectorAll(s) { return this.children.flatMap(c => [...(c.matches(s) ? [c] : []), ...c.querySelectorAll(s)]); }
  querySelector(s) { return this.querySelectorAll(s)[0] || null; }
  focus() { G.document.at = this; }
  click() { this.fire("click"); }
  get clientWidth() { return 900; }
  get clientHeight() { return 480; }
  getContext() { const el = this; return new Proxy({}, {get: (o, k) => k in o ? o[k] : k === "clearRect" ? () => { el.pictures = (el.pictures || 0) + 1; el.inks = new Set(); } : () => ({addColorStop() {}}), set: (o, k, v) => { o[k] = v; if (k === "strokeStyle" && el.inks) el.inks.add(v); return true; }}); }
}
function parse(root, html) {
  let at = root;
  for (const [, close, tag, attrs, text] of html.matchAll(/<(\/?)([a-zA-Z][\w-]*)((?:\s+[\w:-]+(?:="[^"]*")?)*)\s*\/?>|([^<]+)/g)) {
    if (text !== undefined) { at.text += plain(text); continue; }
    if (close) { at = at.parentNode; continue; }
    const e = new El(tag); e.parentNode = at; at.children.push(e);
    for (const [, k, , v] of attrs.matchAll(/([\w:-]+)(="([^"]*)")?/g)) e.setAttribute(k, plain(v || ""));
    if (!VOID.has(tag)) at = e;
  }
  if (at !== root) throw new Error("the HTML does not close: " + at.tagName + " " + html.slice(0, 200));
}
const doc = G.document = new Target();
Object.assign(doc, {hidden: false, at: null, body: new El("body"), documentElement: new El("html"), createElement: t => new El(t)});
Object.defineProperty(doc, "activeElement", {get: () => doc.at && doc.at.isConnected ? doc.at : doc.body});
const win = new Target();
const mq = Object.assign(new Target(), {matches: false}), sun = Object.assign(new Target(), {matches: false});      // less motion; a light device
const box = {};
const put = o => { for (const k of Object.keys(o)) Object.defineProperty(G, k, {value: o[k], configurable: true, writable: true}); };
put({window: G, addEventListener: (...a) => win.addEventListener(...a), removeEventListener: (...a) => win.removeEventListener(...a), matchMedia: q => /color-scheme/.test(q) ? sun : mq,
  localStorage: {getItem: k => k in box ? box[k] : null, setItem: (k, v) => { box[k] = v; }}, getComputedStyle: e => { const day = e && e.dataset && e.dataset.mode === "light"; return {getPropertyValue: () => day ? "#ddeeff" : "#112233", colorScheme: day ? "light" : "dark"}; },
  getSelection: () => null, navigator: {}, innerHeight: 800, scrollBy: (x, y) => { page.rolled = (page.rolled || 0) + y; }, confirm: () => { page.asked = (page.asked || 0) + 1; return page.yes; }});
const seen = {live: 0};
for (const n of ["MutationObserver", "ResizeObserver"]) G[n] = class { observe() { if (!this.on) { this.on = 1; seen.live++; } } unobserve() {} disconnect() { if (this.on) { this.on = 0; seen.live--; } } };
/* page.answer(path, opts) is the router; page.said what the toasts said. */
const page = {yes: true, said: [], calls: [], win, mq, sun, box, seen, tick, turn, main: new El("main"), waiting: () => timers.length + frames.length,
  opts: {api: (p, o) => { page.calls.push([p, o || {}]); return Promise.resolve().then(() => page.answer(p, o || {})); }, toast: (t, bad) => page.said.push([t, !!bad]), busy: () => false},
  key: (key, target) => win.fire("keydown", {key, target: target || doc.activeElement}),
  btn: cmd => page.main.querySelectorAll("[data-do]").find(b => b.dataset.do === cmd), press: async cmd => { const b = page.btn(cmd); if (!b) throw new Error("no button " + cmd); b.focus(); b.click(); await turn(); await turn(); await turn(); },
  focus: () => doc.activeElement.dataset.do || doc.activeElement.tagName, text: s => { const e = page.main.querySelector(s); return !e || e.closest("[hidden]") ? null : e.textContent; }};
/* page.under is what the pointer is over. page.hand(kind) is a mouse or a finger: down(on), move(over, x, y), up(). */
doc.elementFromPoint = () => page.under || null;
page.hand = (pointerType, pointerId = 1) => { let x = 100, y = 400; const e = more => ({pointerType, pointerId, isPrimary: true, button: 0, buttons: 1, clientX: x, clientY: y, ...more}); return {
  down: (on, more) => { page.under = on; on.fire("pointerdown", e(more)); }, up: () => win.fire("pointerup", e({buttons: 0})), away: () => win.fire("pointercancel", e()),
  move: (over, dx = 40, dy = 0, more) => { x += dx; y += dy; page.under = over; win.fire("pointermove", e(more)); }}; };
doc.body.insertBefore(page.main, null);
module.exports = page;
