"""v0.181.405: light and dark for the looks of the live dashboard. A look has one version or two; the
button beside Style changes the one that is shown, the choice is kept for each look in this browser,
and where nobody chose, the router's setting holds. In Forge the same button is the theme button of the
router's whole page. The colours of every version are held in tests/test_dash_looks_v402.py."""

import json
import re

import pytest

from foundry_router import dash_store as store
from tests.test_dash_looks_v402 import CSS, STATIC, VERSIONS, colours, graph, grounds_of, light, node, open_page, over, ratio, run

URL = "/admin/api/dash/settings"
SECOND = [v for v in VERSIONS if v[1]]


# ------------------------------------------------------------------- the versions

@node
def test_a_look_has_the_versions_it_has_colours_for(tmp_path):
    has = run(tmp_path, "out(Object.fromEntries(Object.entries(D.LOOKS).map(([k, l]) => [k, l.modes])));")
    assert has.pop("forge") == ["dark", "light"]
    want = {look: ["light" if light(look) else "dark"] for look, mode in VERSIONS if not mode}
    for look, mode in SECOND:
        assert light(look, mode) is (mode == "light") and mode not in want[look]
        want[look].append(mode)
    assert has == want and has["metro"] == ["light", "dark"] and has["glass"] == has["terminal"] == ["dark", "light"]
    assert has["reactor"] == has["city"] == ["dark"]


def test_a_second_version_sets_every_colour_of_the_first():
    """One that is forgotten would be the other version's: dark letters on a dark panel."""
    first = lambda look: set(re.findall(r"(--[\w-]+): [^;]*#[0-9a-f]{6}", re.search(r'^\[data-look="%s"\] \{(.*?)\}' % look, CSS, re.S | re.M)[1]))
    for look, mode in SECOND:
        own = re.search(r'^\[data-look="%s"\]\[data-mode="%s"\] \{(.*?)\}' % (look, mode), CSS, re.S | re.M)[1]
        assert first(look) - set(re.findall(r"(--[\w-]+):", own)) == set(), look


@node
@pytest.mark.parametrize("look", sorted({v[0] for v in SECOND}))
def test_nothing_in_the_drawing_is_lost_on_its_ground(tmp_path, look):
    """What is drawn, in both versions: no white on white, and the edge of a line of the Metro is its panel's."""
    versions = [(m, colours(look, m)) for look_, m in VERSIONS if look_ == look]
    js = "const res = [];\n" + graph()
    for mode, v in versions:
        c = {"m": v["--d-m"], "t": v["--d-t"], "r": v["--d-r"], "bg": v["--bg"], "pn": v["--panel"], "ln": v["--line"], "fg": v["--fg"],
             "dim": v["--fg-2"], "ac": v["--accent"], "tk": v["--d-tk"], "nb": v.get("--d-nb", v["--panel"]), "font": "x", "light": light(look, mode)}
        js += f"""{{ const used = {{}}, x = new Proxy({{}}, {{get: (o, k) => k in o ? o[k] : k === "stroke" || k === "fill" || k === "fillRect" || k === "fillText" ? () => {{
  const c = k === "stroke" ? o.strokeStyle : o.fillStyle; used[c] = Math.max(used[c] || 0, o.globalAlpha); }} : () => ({{addColorStop() {{}}}}), set: (o, k, v) => {{ o[k] = v; return true; }}}});
globalThis.document = {{createElement: () => ({{getContext: () => x}})}};
const L = D.LOOKS["{look}"], m = L.places(D.graph(d, D.state()), 900, 480, 1000); for (const t of [0, .9, 3.1, 7.7]) L.draw(x, m, t, {json.dumps(c)}, null, {{W: 900, H: 480, d}}); res.push(used); }}
"""
    a, b = run(tmp_path, js + "out(res);")
    assert len(versions) == 2 and set(a) and set(b)
    if look == "metro":
        lines = run(tmp_path, "out(D.LINES);")
        for used, mode in ((a, "light"), (b, "dark")):
            here, other = lines[mode], lines["dark" if mode == "light" else "light"]
            assert set(here) <= set(used) and not set(other) & set(used), mode
        assert colours(look, "dark")["--panel"] in b and "#ffffff" in a
    if look == "terminal":                          # the head of what runs along a wire
        assert "#ffffff" in a and "#ffffff" not in b and b[colours(look, "light")["--fg"]] == 1
    if look == "glass":                             # white glints, in streams strong enough to show them
        v = colours(look, "light")
        for ground in grounds_of(look, "light", over(v["--bg"])):
            for kind in ("--d-m", "--d-t", "--d-r"):
                stream = [.72 * q + .28 * w for q, w in zip(over(v[kind]), over(v["--panel"], ground))]
                assert ratio((1, 1, 1), stream) >= 2.5, kind
        assert b[v["--d-m"]] >= .72 and b["#ffffff"] >= .75


# ------------------------------------------------------------------- the choice

@node
def test_a_choice_is_one_looks_own(tmp_path):
    out = run(tmp_path, """
const go = (S, ...cs) => cs.reduce((s, c) => D.act(s, c, []), S), m = S => D.mode(S), S = D.state({look: "metro"}), dark = go(S, "flip");
out({first: m(S), flip: m(dark), kept: dark.modes, twice: go(S, "flip", "flip").modes, other: [m(go(dark, "look:glass")), m(go(dark, "look:reactor", "look:metro"))],
  device: [m({...go(S, "mode:device"), device: "dark"}), m({...go(S, "mode:device"), device: "light"})], up: go(dark, "mode:").modes, layout: [dark.dirty, dark.lay === S.lay],
  no: ["mode:own", "mode:hologram", "mode:constructor"].map(c => go(S, c) === S), one: ["flip", "mode:light", "mode:"].map(c => { const R = D.state({look: "reactor"}); return go(R, c) === R; }),
  forge: ["flip", "mode:light", "mode:"].map(c => { const F = D.state(); return go(F, c) === F; })});
""")
    assert out == {"first": "light", "flip": "dark", "kept": {"metro": "dark"}, "twice": {"metro": "light"}, "other": ["dark", "dark"],
                   "device": ["dark", "light"], "up": {}, "layout": [False, True], "no": [True] * 3, "one": [True] * 3, "forge": [True] * 3}


@node
def test_where_nobody_chose_the_routers_word_holds(tmp_path):
    out = run(tmp_path, """
const at = (w, more) => Object.keys(D.LOOKS).filter(k => k !== "forge").map(k => D.mode(D.state({look: k, stdMode: w, device: "light", ...more}))[0]).join("");
out({own: at("own"), light: at("light"), dark: at("dark"), device: at("device"), chosen: D.mode(D.state({look: "metro", stdMode: "light", modes: {metro: "dark"}})),
  forge: ["own", "light", "dark", "device"].map(w => D.mode(D.state({stdMode: w, device: "light", modes: {forge: "light"}, page: {now: "dark", device: false}})))});
""")
    two = {look for look, _ in SECOND}
    named = [s for s in store.STYLES if s != "forge"]
    first = {s: "l" if light(s) else "d" for s in named}
    want = {w: "".join(first[s] if w == "own" or s not in two else w[0] for s in named) for w in ("own", "light", "dark")}
    assert {k: out[k] for k in want} == want and out["device"] == out["light"] and out["chosen"] == "dark"
    assert out["forge"] == ["dark"] * 4             # it goes by the page around it


@node
def test_the_button_names_what_a_click_gives_and_the_menu_says_what_there_is(tmp_path):
    out = run(tmp_path, r"""
const bar = o => { const h = D.barHtml(D.state(o), null), b = /<button[^>]*data-do="flip"[^>]*>/.exec(h); return b ? [/aria-label="([^"]*)"/.exec(b[0])[1], h.slice(b.index + b[0].length).replace(/<svg.*?<\/svg>/, "").split("<")[0]] : null; };
const row = o => { const h = D.stylesHtml(D.state({styles: true, ...o})), r = h.slice(0, h.indexOf('<button type="button" class="d-style"')); return [...r.matchAll(/data-do="mode:(\w*)" aria-pressed="(\w+)"/g)].map(m => m[1] + "=" + m[2]).join(" ") || r.replace(/<[^>]*>/g, ""); };
const pics = o => [...D.stylesHtml(D.state({styles: true, ...o})).matchAll(/data-look="(\w+)" data-mode="(\w+)"/g)].map(m => m[1] + " " + m[2]);
out({bar: [bar({look: "metro"}), bar({look: "metro", modes: {metro: "dark"}}), bar({look: "reactor"}), bar({}), bar({page: {now: "light", device: true}})],
  gone: bar({look: "metro", lay: {...D.state().lay, gone: ["mode"]}}), bare: bar({look: "metro", bare: true}),
  row: [row({look: "metro"}), row({look: "metro", modes: {metro: "device"}}), row({look: "reactor"}), row({}), row({page: {now: "light", device: true}})],
  pics: [pics({}).join(), pics({modes: {metro: "dark"}, page: {now: "light", device: false}}).join()]});
""")
    assert out["bar"] == [["Dark: the style Metro", "Dark"], ["Light: the style Metro", "Light"], None, ["Light: the whole page", "Light"], ["Dark: the whole page", "Dark"]]
    assert out["gone"] is None and out["bare"] is None
    assert out["row"] == ["light=false dark=false device=false =true", "light=false dark=false device=true =false", "Reactor is dark only.",
                          "light=false dark=true device=false", "light=false dark=false device=true"]
    assert "forge dark" in out["pics"][0] and "metro light" in out["pics"][0] and "forge light" in out["pics"][1] and "metro dark" in out["pics"][1]


# ------------------------------------------------------------------- on the page

PAGE = """
let mode = "own"; const was = P.answer; P.answer = (p, o) => p === "dash/settings" ? (o.method && o.body.mode && (mode = o.body.mode), {...was(p, o), mode}) : was(p, o);
const now = () => [P.main.dataset.mode, P.main.querySelector(".dash").dataset.mode], again = async () => { D.unmount(); await D.mount(P.main, P.opts); await P.tick(100); };
"""


@node
def test_a_choice_is_kept_follows_the_device_and_leaves_nothing_behind(tmp_path):
    out = open_page(tmp_path, PAGE + """
await P.press("styles"); await P.press("look:metro"); await P.press("styles"); const r = {first: now()};
await P.press("flip"); r.dark = now(); r.focus = P.focus(); r.kept = kept().modes; await again(); r.again = now();
const inks = () => [...P.main.querySelector("canvas").inks], hues = m => D.LINES[m].filter(c => inks().includes(c)).length; await P.tick(200); r.drawn = [hues("dark"), hues("light"), inks().includes("#112233")];
await P.press("flip"); await P.tick(200); r.redrawn = [hues("dark"), hues("light"), inks().includes("#ddeeff")]; await P.press("flip");
await P.press("styles"); await P.press("mode:device"); r.device = [now()[0]]; P.sun.matches = true; P.sun.fire("change", {}); await P.tick(50); r.device.push(now()[0]);
P.sun.matches = false; P.sun.fire("change", {}); await P.tick(50); r.device.push(now()[0]);
await P.press("mode:light"); P.sun.fire("change", {}); await P.tick(50); r.chosen = now()[0]; await P.press("mode:"); r.up = [now()[0], kept().modes];
D.unmount(); r.left = P.main.dataset.mode === undefined; P.box["fr.dash"] = JSON.stringify({look: "metro", modes: {metro: "dim", constructor: "dark", reactor: "light"}, stdMode: "x"});
await D.mount(P.main, P.opts); await P.tick(100); r.broken = [now()[0], P.seen.live > 0]; out(r);
""")
    assert out["drawn"][0] >= 3
    assert out == {"first": ["light"] * 2, "dark": ["dark"] * 2, "focus": "flip", "kept": {"metro": "dark"}, "again": ["dark"] * 2, "drawn": [out["drawn"][0], 0, True], "redrawn": [0, out["drawn"][0], True],
                   "device": ["dark", "light", "dark"], "chosen": "light", "up": ["light", {}], "left": True, "broken": ["light", True]}


@node
def test_the_routers_setting_reaches_a_browser_where_nobody_chose(tmp_path):
    out = open_page(tmp_path, PAGE + """
await P.press("styles"); await P.press("look:metro"); await P.press("edit"); await P.press("stdmode:dark"); const r = [mode, now()[0], kept().stdMode, JSON.stringify(kept().modes)];
mode = "light"; await again(); r.push(now()[0]); await P.press("flip"); mode = "device"; await again(); r.push(now()[0]); out([...r, P.said.pop()[1]]);
""")
    assert out == ["dark", "dark", "dark", "{}", "light", "dark", False]


@node
def test_in_forge_the_button_is_the_pages_own(tmp_path):
    out = open_page(tmp_path, PAGE + """
const at = {now: "dark", device: false}, set = []; P.opts.theme = {get: () => ({...at}), set: t => { set.push(t); at.device = t === "device"; at.now = t === "device" ? "light" : t; }};
await again(); const r = [now()[0]]; await P.press("flip"); r.push(now()[0], P.focus()); await P.press("styles"); await P.press("mode:device"); r.push(now()[0]); await P.press("mode:dark"); r.push(now()[0], !!P.btn("mode:"), JSON.stringify(kept().modes));
out([r, set]);
""")
    assert out == [["dark", "light", "flip", "light", "dark", False, "{}"], ["light", "device", "dark"]]


@node
def test_the_pages_theme_follows_the_device_until_somebody_chooses(tmp_path):
    """The page's own code (index.html), with a stand-in for the browser."""
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    code = html[html.index("function noted("):html.index("function setLogo(")]
    out = run(tmp_path, """
const box = {}, btn = {}, os = {matches: false, addEventListener: (_, f) => { os.go = f; }}; let doc;
globalThis.localStorage = {getItem: k => k in box ? box[k] : null, setItem: (k, v) => { box[k] = String(v); }, removeItem: k => { delete box[k]; }};
globalThis.window = globalThis; globalThis.matchMedia = () => os; const $ = () => btn, on = {}; globalThis.addEventListener = (k, f) => { on[k] = f; };
const load = () => { globalThis.document = {documentElement: {dataset: {}}}; return new Function("$", CODE + "; initTheme(); return pageTheme;")($); };
const CODE = """ + json.dumps(code) + """, r = {}, sun = v => { os.matches = v; os.go(); };
let p = load(); r.first = [p.get(), box["fr-theme"]]; sun(true); r.not = p.get().now;
p.set("device"); r.device = p.get(); sun(false); r.moved = [p.get(), box["fr-theme"]]; os.matches = true; p = load(); r.loaded = p.get();
btn.onclick(); r.clicked = p.get(); sun(true); r.stays = p.get().now; p.set("device"); box["fr-theme"] = "dark"; p = load(); r.other = p.get(); r.label = btn.textContent;
p.set("device"); box["fr-theme"] = "light"; delete box["fr-theme-device"]; on.storage({key: "fr-theme"}); r.tab = p.get(); box["fr-theme"] = "dark"; on.storage({key: "x"}); on.pageshow({}); r.quiet = p.get().now; on.pageshow({persisted: true}); r.back = p.get().now;
globalThis.localStorage = {getItem() { throw 1; }, setItem() { throw 1; }, removeItem() { throw 1; }}; p = load(); p.set("light"); r.closed = p.get(); out(r);
""")
    d = lambda now, device: {"now": now, "device": device}
    assert out == {"first": [d("dark", False), "dark"], "not": "dark", "device": d("light", True), "moved": [d("dark", True), "dark"],
                   "loaded": d("light", True), "clicked": d("dark", False), "stays": "dark", "other": d("dark", False), "label": "\u2600 Light",
                   "tab": d("light", False), "quiet": "light", "back": "dark", "closed": d("light", False)}


@node
@pytest.mark.parametrize("page", ["automation", "setup"])
def test_the_other_pages_follow_the_device_too_until_somebody_clicks_there(tmp_path, page):
    html = (STATIC / f"{page}.html").read_text(encoding="utf-8")
    code = html[html.index('let forgeTheme = "dark";'):]
    code = code[:code.index("/* ====" if page == "automation" else "// -----")]
    if page == "automation":
        code = re.search(r"^function store\(.*$", html, re.M)[0] + code
    out = run(tmp_path, """
const btn = {}, os = {}, $ = () => btn, r = []; let box = {};
globalThis.localStorage = {getItem: k => k in box ? box[k] : null, setItem: (k, v) => { box[k] = String(v); }, removeItem: k => { delete box[k]; }};
globalThis.window = globalThis; globalThis.matchMedia = () => os;
const load = (b, light) => { box = b; os.matches = light; globalThis.document = {documentElement: {dataset: {}}}; new Function("$", CODE)($); return [document.documentElement.dataset.theme, box["fr-theme"], box["fr-theme-device"] || ""]; };
const CODE = """ + json.dumps(code) + """;
r.push(load({}, true), load({"fr-theme": "dark"}, true), load({"fr-theme": "dark", "fr-theme-device": "dark"}, true), load({"fr-theme": "dark", "fr-theme-device": "light"}, true));
load({"fr-theme": "dark", "fr-theme-device": "dark"}, false); btn.onclick(); btn.onclick(); r.push([document.documentElement.dataset.theme, box["fr-theme"], box["fr-theme-device"] || ""]); out(r);
""")
    assert out == [["light", "light", ""], ["dark", "dark", ""], ["light", "light", "light"], ["dark", "dark", ""], ["dark", "dark", ""]]


# ------------------------------------------------------------------- the router's setting

def test_the_setting_takes_one_of_four_and_keeps_only_what_was_set(client):
    db = client.app.state.services.db
    assert client.get(URL).json()["mode"] == store.MODE_START == "own"
    for bad in ("hologram", "", None, 1, ["dark"]):
        assert client.post(URL, json={"mode": bad}).status_code == 400
    client.post(URL, json={"style": "metro"})
    assert json.loads(db.kv_get(store.SETTINGS_KEY)) == {"style": "metro"}      # a later start value still reaches this router
    for m in store.MODES:
        assert client.post(URL, json={"mode": m}).json() == {"first_page": "Overview", "style": "metro", "mode": m, "pages": False}
    db.kv_set(store.SETTINGS_KEY, json.dumps({"mode": "x"}))
    assert client.get(URL).json()["mode"] == "own"


@node
def test_the_page_offers_every_setting_the_router_takes(tmp_path):
    out = run(tmp_path, """
const h = D.customHtml(D.state({edit: true, stdMode: "device"}), [], null, {}), b = [...h.matchAll(/data-do="stdmode:(\\w+)" aria-pressed="(\\w+)"/g)];
out([Object.keys(D.MODES), b.map(m => m[1]), b.filter(m => m[2] === "true").map(m => m[1])]);
""")
    assert out == [list(store.MODES), list(store.MODES), ["device"]]


def test_a_layout_without_the_button_can_be_saved(client):
    lay = {"panels": [["flow", 12, 6]], "gone": ["mode"]}
    assert client.post("/admin/api/dash/layouts", json={"name": "Quiet", "layout": lay}).status_code == 200
    assert client.get("/admin/api/dash/layouts").json()["layouts"][0]["layout"]["gone"] == ["mode"]
