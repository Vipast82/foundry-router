/* The style of the dashboard on the router's other pages (v0.181.410, docs/DASHBOARD.md): the router's page with
   all its tabs, Automation, Setup and the Control center. It is off until somebody switches it on in the Style menu.

   Colours and fonts only. They are variables, so a page takes them from two words on its root, data-look and
   data-mode, and styles.css has the values. The page's own theme (data-theme) then says whether that style is a light
   or a dark one, which picks the colours for good, warning and bad. This file runs in the head, before anything is
   drawn. In front of it the router writes its own words, for the browsers where nobody chose (window.__look). */
(function (root) {
"use strict";
const FIRST = "forge", STORE = "fr.dash", HEARD = "fr-look";
// the versions of each style, the one it was drawn in first: the same as in dash_looks.js
const MODES = {forge: ["dark", "light"], reactor: ["dark"], city: ["dark"], glass: ["dark", "light"], terminal: ["dark", "light"], metro: ["light", "dark"]};
const NAMES = {forge: "Forge", reactor: "Reactor", city: "Night City", glass: "Glass", terminal: "Terminal", metro: "Metro"};
const has = k => typeof k === "string" && Object.prototype.hasOwnProperty.call(MODES, k);
const dict = x => x && typeof x === "object" && !Array.isArray(x) ? x : {};

/* What this browser keeps (kept) and what the router says (std) make the style of the pages:
   {look, mode}, or null where they stay as they are. light: the device wants a light page. */
function pick(kept, std, light) {
  const k = dict(kept), s = dict(std), look = has(k.look) ? k.look : has(s.style) ? s.style : FIRST;
  if (look === FIRST || !(k.wide === "on" || k.wide !== "off" && s.pages === true)) return null;
  const own = Object.prototype.hasOwnProperty.call(dict(k.modes), look) ? k.modes[look] : "", want = own || s.mode, m = want === "device" ? (light ? "light" : "dark") : want;
  return {look, mode: MODES[look].includes(m) ? m : MODES[look][0]};
}
const API = {pick, MODES, NAMES};
if (typeof module !== "undefined" && module.exports) { module.exports = API; return; }

const doc = root.document, html = doc.documentElement;
let std = dict(root.__look), off = false, held;
const read = () => { try { return JSON.parse(root.localStorage.getItem(STORE) || "{}"); } catch (e) { return {}; } };
const sun = root.matchMedia ? root.matchMedia("(prefers-color-scheme: light)") : null;
/* Shows the style on this page and answers it, or null where the page stays as it is. x: what the open dashboard shows,
   which holds until the page is left; without it, what the browser keeps. says: the router's words, when they changed. */
function paint(x, says) {
  if (says) std = root.__look = dict(says);
  if (x !== undefined) held = x;
  const s = off ? null : held !== undefined ? held : pick(read(), std, !!(sun && sun.matches));
  // only what is new: the dashboard watches the theme, and writing the same word again would call it again, without end
  if (s) for (const [k, v] of [["look", s.look], ["mode", s.mode], ["theme", s.mode]]) { if (html.dataset[k] !== v) html.dataset[k] = v; }
  else { delete html.dataset.look; delete html.dataset.mode; }
  return s;
}
/* The theme button of a page while a style is shown: its other version. false: no style, so the page's own theme changes. */
function flip() {
  const look = html.dataset.look, mode = html.dataset.mode === "light" ? "dark" : "light";
  if (!has(look)) return false;
  if (MODES[look].includes(mode)) {
    const k = dict(read());
    try { root.localStorage.setItem(STORE, JSON.stringify({...k, modes: {...dict(k.modes), [look]: mode}})); } catch (e) { /* private window */ }
    paint({look, mode});
    root.dispatchEvent(new Event(HEARD));
  }
  return true;
}
/* That button: a style with one version has nothing to change, and says so. */
function button(b) {
  const look = html.dataset.look, one = has(look) && MODES[look].length < 2;
  b.disabled = one;
  if (one) b.title = `${NAMES[look]} is ${MODES[look][0]} only`;
}
/* again: called when the style may be another one: the button, another tab, Back, the device. */
function hear(again) {
  const fresh = () => { if (!doc.querySelector(".dash")) held = undefined; again(); };
  root.addEventListener("storage", e => { if (e.key === STORE) fresh(); });
  root.addEventListener("pageshow", e => { if (e.persisted) fresh(); });
  root.addEventListener(HEARD, () => again());
  if (sun && sun.addEventListener) sun.addEventListener("change", fresh);
}
root.Look = {...API, paint, flip, button, hear, leave: x => { off = !!x; }};
paint();
})(typeof window !== "undefined" ? window : globalThis);
