"""v0.181.410: the dashboard's style on the router's other pages, when somebody switches it on. Colours and
fonts only. Off, every page is as it was; on, the page takes the style and the version the dashboard shows,
before anything is drawn, and everything on it can still be read."""

import json
import re

import pytest

from foundry_router import dash_store as store
from tests.test_dash_looks_v402 import CSS, STATIC, VERSIONS, colours, light, node, open_page, over, ratio, run

URL = "/admin/api/dash/settings"
LOOK = STATIC / "look.js"
PAGES = ("index", "automation", "setup", "control")
FORGE = (STATIC / "forge.css").read_text(encoding="utf-8")


# ------------------------------------------------------------------- colours

def block(css, selector):
    m = re.search(r"^ *" + re.escape(selector) + r" \{(.*?)\}", css, re.S | re.M)
    return dict(re.findall(r"(--[\w-]+):\s*(#[0-9a-fA-F]{6,8})\b", re.sub(r"/\*.*?\*/", "", m[1], flags=re.S))) if m else {}


def page_colours(look, mode):
    """What a whole page has: Forge, light or dark, under the style, under what the style has for pages."""
    kind = "light" if light(look, mode) else "dark"
    auto = (STATIC / "automation.html").read_text(encoding="utf-8")
    out = {}
    for css in (FORGE, auto):
        out.update(block(css, ":root"))
        if kind == "light":
            out.update(block(css, ':root[data-theme="light"]'))
    out.update(colours(look, mode))
    for sel in (f':root[data-look="{look}"]', f':root[data-look="{look}"][data-mode="{kind}"]'):
        out.update(block(CSS[CSS.index("/* A whole page in a style"):], sel))
    return out


@pytest.mark.parametrize("look, mode", VERSIONS, ids=["-".join(filter(None, v)) for v in VERSIONS])
def test_everything_on_a_page_can_be_read_in_every_style(look, mode):
    v = page_colours(look, mode)
    bg = over(v["--bg"])
    see = lambda k: over(v[k], bg)      # noqa: E731
    low = []
    for ground in ("--bg", "--panel", "--panel-2", "--raised", "--field"):
        assert len(v[ground]) == 7, f"{ground} lets the ground through, and a table lies on it"
        for word in ("--fg", "--fg-2", "--dim", "--accent", "--accent-2", "--ok", "--bad", "--warn", "--info",
                     "--claude", "--chatgpt", "--local", "--other"):
            if ratio(see(word), see(ground)) < 4.5:
                low.append((word, ground))
    for s in ("ok", "bad", "warn", "info"):
        low += [(w, f"--{s}-bg") for w in ("--fg", f"--{s}") if ratio(see(w), see(f"--{s}-bg")) < 4.5]
        low += [("--on-heat", f"--{s}")] if ratio(see("--on-heat"), see(f"--{s}")) < 4.5 else []
    low += [("--on-accent", "--accent")] if ratio(see("--on-accent"), see("--accent")) < 4.5 else []
    low += [("--field-line", "--panel")] if ratio(see("--field-line"), see("--panel")) < 3 else []
    assert not low
    # a link is not only the words around it once more
    assert v["--accent"] != v["--fg"]


def test_white_on_a_status_colour_is_white_only_without_a_style():
    """A page's own rule with a fixed white on such a colour has one beside it for the styles, whose colours are paler."""
    for page in PAGES:
        css = (STATIC / f"{page}.html").read_text(encoding="utf-8").split("</style>")[0]
        fixed = [sel.strip() for sel, body in re.findall(r"^([^\n{}@]+)\{([^{}]*)\}", css, re.M)
                 if re.search(r"background:var\(--(ok|bad|warn|info)\)", body) and re.search(r"(?<![-\w])color:#", body)]
        styled = "".join(re.findall(r"^:root\[data-look\] :is\((.*)\) \{ color:var\(--on-heat\); \}$", css, re.M))
        assert [f for f in fixed if f not in styled.split(", ")] == [], page
        assert len(fixed) == (3 if page == "control" else 0)


def test_a_style_of_a_page_wins_over_forge_light_and_dark():
    """forge.css says light with two words in its selector, so a light style needs two as well."""
    assert ':root[data-look="metro"],\n[data-look="metro"] { color-scheme: light;' in CSS
    for look, mode in VERSIONS:
        if light(look, mode) and not mode:
            assert f':root[data-look="{look}"],\n' in CSS
    for page in PAGES:
        html = (STATIC / f"{page}.html").read_text(encoding="utf-8")
        assert html.index("/ui/look.js") < html.index("/ui/forge.css") < html.index("</style>") < html.index("/ui/styles.css") < html.index("<body")
        assert re.search(r'<script src="/ui/look\.js"></script>', html), "it must run before the page is drawn"


def test_the_pages_that_stay_as_they_are():
    for page in ("login", "account", "newgame"):
        html = (STATIC / f"{page}.html").read_text(encoding="utf-8")
        assert "look.js" not in html and "styles.css" not in html


# ------------------------------------------------------------------- which style a page has

@node
def test_the_pages_have_the_style_and_the_version_the_dashboard_shows(tmp_path):
    """look.js decides by itself, long before the dashboard is loaded: for every choice the same as dash.js."""
    out = run(tmp_path, f"const L = require({json.dumps(str(LOOK))});" + """
let n = 0, on = 0; const wrong = [];
for (const look of ["", "gone", "constructor", ...Object.keys(D.LOOKS)]) for (const style of Object.keys(D.LOOKS)) for (const mine of ["", "light", "dark", "device"]) for (const mode of Object.keys(D.MODES))
  for (const wide of ["", "on", "off"]) for (const pages of [true, false]) for (const light of [true, false]) {
    const kept = {look, wide, modes: mine ? {[look || style]: mine} : {}}, a = L.pick(kept, {style, mode, pages}, light);
    const S = D.state({look: D.LOOKS[look] && look !== "constructor" ? look : "", std: style, modes: kept.modes, stdMode: mode, wide, stdWide: pages, device: light ? "light" : "dark"}), b = D.onPages(S);
    n++; on += !!a; if (JSON.stringify(a) !== JSON.stringify(b)) wrong.push([kept, style, mode, pages, light, a, b]); }
out({n, on: on > 500 && on < n, wrong: wrong.slice(0, 3), modes: L.MODES, same: Object.fromEntries(Object.entries(D.LOOKS).map(([k, l]) => [k, l.modes])),
  names: L.NAMES, called: Object.fromEntries(Object.entries(D.LOOKS).map(([k, l]) => [k, l.name])), odd: [null, 7, "x", [], {modes: 3, wide: true, look: {}}].map(k => L.pick(k, k, true))});
""")
    assert out["n"] > 5000 and out["on"] and out["wrong"] == []
    assert out["modes"] == out["same"] and out["names"] == out["called"] and list(out["modes"]) == list(store.STYLES)
    assert out["odd"] == [None] * 5


BROWSER = f"const LOOKJS = {json.dumps(LOOK.read_text(encoding='utf-8'))};" + """
const btn = {title: ""}, $ = () => btn; let box = {}, on, os, shut = false, dash = null, root;
globalThis.localStorage = {getItem: k => { if (shut) throw 1; return k in box ? box[k] : null; }, setItem: (k, v) => { if (shut) throw 1; box[k] = String(v); }, removeItem: k => { if (shut) throw 1; delete box[k]; }};
globalThis.window = globalThis; globalThis.Event = class { constructor(t) { this.type = t; } };
globalThis.addEventListener = (k, f) => { (on[k] = on[k] || []).push(f); }; globalThis.dispatchEvent = e => (on[e.type] || []).forEach(f => f(e));
const fire = (k, e) => (on[k] || []).forEach(f => f(e || {})), now = () => [root.theme, root.look || "", root.mode || ""], keep = x => { box["fr.dash"] = JSON.stringify(x); }, kept = () => JSON.parse(box["fr.dash"]);
/* A page is opened: look.js in its head, then its own theme code. */
function load(says) { on = {}; os = {matches: false, addEventListener: (_, f) => { (os.go = os.go || []).push(f); }}; globalThis.matchMedia = () => os; root = {}; dash = null; btn.disabled = false;
  globalThis.document = {documentElement: {dataset: root}, querySelector: () => dash}; globalThis.__look = says; new Function("module", LOOKJS)(); const first = now(); if (typeof CODE !== "undefined") globalThis.theme = new Function("$", CODE)($); return first; }
"""


def theme_code(page):
    html = (STATIC / f"{page}.html").read_text(encoding="utf-8")
    if page == "index":
        return html[html.index("function noted("):html.index("function setLogo(")] + "; initTheme(); return pageTheme;"
    code = html[html.index('let forgeTheme = "dark";'):]
    code = code[:code.index("/* ====" if page == "automation" else "// -----")]
    return (re.search(r"^function store\(.*$", html, re.M)[0] if page == "automation" else "") + code


@node
@pytest.mark.parametrize("page", PAGES[:3])
def test_a_page_in_a_style_and_out_of_it(tmp_path, page):
    out = run(tmp_path, f"var CODE = {json.dumps(theme_code(page))};" + BROWSER + """
const r = {}; box = {"fr-theme": "light"}; keep({look: "metro"}); r.off = [load({style: "forge", mode: "own", pages: false}), now()]; btn.onclick(); r.own = [now(), box["fr-theme"], kept()];
keep({look: "metro", wide: "on", tuck: ["x"]}); r.on = [load({}), now(), /Dark/.test(btn.textContent), box["fr-theme"]];
btn.onclick(); r.flip = [now(), /Light/.test(btn.textContent), box["fr-theme"], kept()]; load({}); r.again = now();
keep({look: "glass", wide: "on", modes: {glass: "light"}}); fire("storage", {key: "other"}); const quiet = now(); fire("storage", {key: "fr.dash"}); r.tab = [quiet, now()];
keep({look: "city", wide: "on"}); fire("pageshow", {persisted: true}); r.one = [now(), btn.disabled, btn.title]; btn.onclick(); r.stays = [now(), box["fr-theme"]];
keep({look: "", wide: "on"}); fire("storage", {key: "fr.dash"}); r.forge = [now(), btn.disabled, box["fr-theme"], /only/.test(btn.title)];
keep({look: "terminal", modes: {terminal: "device"}, wide: "on"}); load({}); os.matches = true; os.go.forEach(f => f()); r.device = now();
box = {}; r.router = [load({style: "reactor", mode: "own", pages: true}), now()]; keep({wide: "off"}); r.no = load({style: "reactor", mode: "own", pages: true})[1];
out(r);
""")
    assert out["off"][1] == ["light", "", ""] and not out["off"][0][0]           # nothing of a style, before or after the page's own code
    assert out["own"] == [["dark", "", ""], "dark", {"look": "metro"}]
    assert out["on"] == [["light", "metro", "light"], ["light", "metro", "light"], True, "dark"]
    assert out["flip"] == [["dark", "metro", "dark"], True, "dark", {"look": "metro", "wide": "on", "tuck": ["x"], "modes": {"metro": "dark"}}]
    assert out["again"] == ["dark", "metro", "dark"]
    assert out["tab"] == [["dark", "metro", "dark"], ["light", "glass", "light"]]
    assert out["one"] == [["dark", "city", "dark"], True, "Night City is dark only"]
    assert out["stays"] == [["dark", "city", "dark"], "dark"]
    assert out["forge"] == [["dark", "", ""], False, "dark", False]
    assert out["device"] == ["light", "terminal", "light"]
    assert out["router"] == [["dark", "reactor", "dark"]] * 2 and out["no"] == ""


@node
@pytest.mark.parametrize("page", PAGES[:3])
@pytest.mark.parametrize("style", [{}, {"look": "metro", "wide": "on"}], ids=["off", "on"])
def test_a_page_that_was_open_all_the_time_does_not_undo_a_choice(tmp_path, page, style):
    """Light is chosen in another tab; then the dashboard there keeps something, or the device changes."""
    out = run(tmp_path, f"var CODE = {json.dumps(theme_code(page))};" + BROWSER + f"const style = {json.dumps(style)};" + """
const r = []; box = {"fr-theme": "dark"}; keep(style); load({}); const note = () => [box["fr-theme"], box["fr-theme-device"] || ""];
box["fr-theme"] = "light"; fire("storage", {key: "fr-theme"}); keep({...style, name: "x"}); fire("storage", {key: "fr.dash"}); r.push(note(), now()[0]);
box["fr-theme"] = box["fr-theme-device"] = "dark"; os.go.slice(-1)[0](); fire("pageshow", {persisted: true}); r.push(note());
btn.onclick(); r.push(note()); out(r);
""")
    assert out[0] == ["light", ""] and out[1] == "light" and out[2] == ["dark", "dark"]
    # a click counts, for the page's own theme only while no style is shown
    assert out[3] == (["dark", "dark"] if style else ["light", ""])


@node
def test_what_the_open_dashboard_shows_holds_on_the_whole_page(tmp_path):
    out = run(tmp_path, f"var CODE = {json.dumps(theme_code('index'))};" + BROWSER + """
const r = {}; shut = true; load({style: "forge", mode: "own", pages: false}); dash = {}; theme.paint({look: "glass", mode: "dark"}, {style: "glass", mode: "own", pages: true}); r.shown = [now(), theme.get().now, window.__look.pages];
btn.onclick(); r.flip = now(); fire("storage", {key: "fr.dash"}); r.other = now(); theme.paint(null); r.forge = [now(), btn.disabled];
shut = false; box = {}; dash = null; fire("storage", {key: "fr.dash"}); r.left = now(); Look.leave(true); Look.paint(); r.hc = now(); Look.leave(false); Look.paint(); r.back = now(); out(r);
""")
    # a private window keeps nothing: the click still counts on this page
    assert out == {"shown": [["dark", "glass", "dark"], "dark", True], "flip": ["light", "glass", "light"], "other": ["light", "glass", "light"],
                   "forge": [["dark", "", ""], False], "left": ["dark", "glass", "dark"], "hc": ["dark", "", ""], "back": ["dark", "glass", "dark"]}


@node
def test_a_picture_drawn_again_does_not_write_the_theme_again(tmp_path):
    """The dashboard watches data-theme and draws itself when it is written, and drawing says the style: the
    same word written twice would go on without end, and the page would stand still."""
    out = run(tmp_path, f"var CODE = {json.dumps(theme_code('index'))};" + BROWSER + """
const r = []; for (const [x, y] of [[null, {look: "metro", mode: "light"}], [{look: "city", mode: "dark"}, null]]) {
  load({style: "forge", mode: "own", pages: false}); dash = {}; let writes = 0; const draw = z => theme.paint(z, {style: "metro", mode: "own", pages: true}); draw(x);
  document.documentElement.dataset = new Proxy(root, {set: (o, k, v) => { o[k] = v; if (k === "theme" && ++writes < 50) draw(now_); return true; }}); let now_ = x;
  draw(x); draw(x); const still = writes; now_ = y; draw(y); r.push([still, writes, now()]); }
out(r);
""")
    assert out == [[0, 1, ["light", "metro", "light"]], [0, 0, ["dark", "", ""]]]


def test_the_control_center_keeps_its_high_contrast():
    html = (STATIC / "control.html").read_text(encoding="utf-8")
    code = html[html.index("function applyDisplay()"):]
    code = code[:code.index("--fs")]
    assert code.index("root.dataset.theme =") < code.index('Look.leave(P.theme === "hc"); Look.paint();')
    assert html.index("Look.hear(") > 0


# ------------------------------------------------------------------- the switch on the dashboard

@node
def test_the_switch_in_the_style_menu(tmp_path):
    out = open_page(tmp_path, """
const seen = []; P.opts.theme = {get: () => ({now: "dark", device: false}), set() {}, paint: (x, says) => { seen.push([x && x.look + " " + x.mode, says.pages]); }};
const last = () => seen[seen.length - 1], again = async () => { D.unmount(); await D.mount(P.main, P.opts); await P.tick(100); }, r = {};
await again(); r.first = last(); await P.press("styles"); r.off = P.btn("wide").attrs["aria-pressed"]; await P.press("wide"); r.forge = [last(), P.focus(), kept().wide];
await P.press("look:metro"); r.metro = last(); await P.press("flip"); r.dark = last(); await again(); r.kept = last();
document.documentElement.dataset.look = "metro"; document.documentElement.dataset.mode = "light"; P.win.fire("fr-look", {}); await P.tick(50); r.header = [last(), kept().modes.metro, P.main.dataset.mode];
if (!P.btn("wide")) await P.press("styles"); await P.press("wide"); r.no = [last(), kept().wide]; P.win.fire("fr-look", {}); await P.tick(50); r.quiet = kept().modes.metro; out(r);
""")
    assert out == {"first": [None, False], "off": "false", "forge": [[None, False], "wide", "on"], "metro": ["metro light", False], "dark": ["metro dark", False],
                   "kept": ["metro dark", False], "header": [["metro light", False], "light", "light"], "no": [[None, False], "off"], "quiet": "light"}


@node
def test_an_open_dashboard_takes_the_style_another_tab_chose(tmp_path):
    out = open_page(tmp_path, """
const seen = []; P.opts.theme = {get: () => ({now: "dark", device: false}), set() {}, paint: x => { seen.push(x && x.look + " " + x.mode); }};
const last = () => seen[seen.length - 1], r = [], other = async x => { const v = JSON.stringify({...kept(), ...x}); localStorage.setItem("fr.dash", v); P.win.fire("storage", {key: "fr.dash", newValue: v}); await P.tick(50); };
await other({look: "metro", wide: "on", modes: {}}); r.push(last(), P.main.dataset.look); await other({modes: {metro: "dark"}}); r.push(last());
await P.press("bare"); r.push([kept().look, kept().modes.metro, kept().wide]); const n = seen.length; await other({name: "x"}); r.push(seen.length === n);
await other({wide: "off"}); r.push(last()); out(r);
""")
    assert out == ["metro light", "metro", "metro dark", ["metro", "dark", "on"], True, None]


@node
def test_the_routers_word_counts_where_the_browser_keeps_nothing(tmp_path):
    out = open_page(tmp_path, """
const seen = []; P.opts.theme = {get: () => ({now: "dark", device: false}), set() {}, paint: x => { seen.push(x && x.look); }};
window.__look = {style: "glass", mode: "light", pages: true}; P.answer = () => new Promise(() => {}); localStorage.setItem("fr.dash", "not json"); D.unmount(); D.mount(P.main, P.opts); out(seen);
""")
    assert out and set(out) == {"glass"}


def test_the_theme_button_says_what_it_does_and_why_it_does_not():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert html.count('"Toggle light / dark theme"') == 2
    assert 'if (b.disabled) toast(b.title); else b.click();' in html


@node
def test_the_routers_word_for_every_browser(tmp_path):
    out = open_page(tmp_path, """
let pages = false; const sent = [], seen = []; P.opts.theme = {get: () => ({now: "dark", device: false}), set() {}, paint: x => { seen.push(x && x.look); }};
P.answer = (p, o) => p === "dash" ? JSON.parse(JSON.stringify(d)) : p === "dash/settings" ? (o.method && (sent.push(o.body), "pages" in o.body && (pages = o.body.pages)), {first_page: "Overview", style: "city", mode: "own", pages}) : {layouts: []};
D.unmount(); await D.mount(P.main, P.opts); await P.tick(100); await P.press("edit"); await P.press("stdwide:on"); const r = [sent, seen[seen.length - 1], kept().wide, kept().stdWide];
pages = false; D.unmount(); await D.mount(P.main, P.opts); await P.tick(100); await P.press("edit"); r.push(seen[seen.length - 1], P.btn("stdwide:off").attrs["aria-pressed"]);
window.__look = {style: "glass", mode: "light", pages: true}; P.answer = () => new Promise(() => {}); D.unmount(); D.mount(P.main, P.opts); r.push(seen[seen.length - 1]); out(r);
""")
    assert out == [[{"pages": True}], "city", "", True, None, "true", "glass"]


# ------------------------------------------------------------------- the router

def test_the_setting_is_yes_or_no_and_starts_with_no(client):
    assert client.get(URL).json()["pages"] is False
    for bad in ("yes", 1, None, [], "true"):
        assert client.post(URL, json={"pages": bad}).status_code == 400
    assert client.post(URL, json={"pages": True}).json() == {"first_page": "Overview", "style": "forge", "mode": "own", "pages": True}
    assert client.post(URL, json={"style": "city"}).json()["pages"] is True
    db = client.app.state.services.db
    db.kv_set(store.SETTINGS_KEY, json.dumps({"pages": "yes"}))
    assert client.get(URL).json()["pages"] is False


def test_the_file_brings_the_routers_words_and_only_words_from_the_lists(client):
    says = lambda: json.loads(re.match(r"window\.__look = (\{.*?\});\n", client.get("/ui/look.js").text)[1])      # noqa: E731
    r = client.get("/ui/look.js")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/javascript") and r.headers["cache-control"] == "no-cache"
    assert r.text.endswith(LOOK.read_text(encoding="utf-8")) and says() == {"style": "forge", "mode": "own", "pages": False}
    client.post(URL, json={"style": "glass", "mode": "device", "pages": True})
    assert says() == {"style": "glass", "mode": "device", "pages": True}
    db = client.app.state.services.db
    db.kv_set(store.SETTINGS_KEY, json.dumps({"style": "</script><script>x", "mode": ["a"], "pages": "x", "first_page": "y"}))
    assert says() == {"style": "forge", "mode": "own", "pages": False}
    db.kv_set(store.SETTINGS_KEY, "not json")
    assert says() == {"style": "forge", "mode": "own", "pages": False}
