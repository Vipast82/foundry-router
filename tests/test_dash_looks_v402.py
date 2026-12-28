"""v0.181.402: the six looks of the live dashboard. One page and one set of panels; a look brings its
own colours, font, order and drawing of the map. Each is held to the same rules: what is written can
be read, the kinds of traffic can be told apart by colour-blind people too, no box of the map covers
another at any size, and nothing is fetched from the internet."""

import itertools
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from foundry_router import dash_store as store
from foundry_router.ui import routes

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "foundry_router" / "ui" / "static"
DOM = Path(__file__).with_name("dash_dom.js")
node = pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
NEW = [s for s in store.STYLES if s != "forge"]
CSS = (STATIC / "styles.css").read_text(encoding="utf-8")


def run(tmp_path, body):
    f = tmp_path / "t.js"
    f.write_text(f"const D = require({json.dumps(str(STATIC / 'dash_looks.js'))});\n"
                 "const out = x => console.log(JSON.stringify(x));\n" + body, encoding="utf-8")
    r = subprocess.run(["node", str(f)], capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr[:3000]
    return json.loads(r.stdout.strip().splitlines()[-1])


# ------------------------------------------------------------------- colours

def colours(look, mode=""):
    """Of a look, or of its second version: what that one's block leaves out is the first one's."""
    out = {}
    for at in ("", f'\\[data-mode="{mode}"\\]')[:2 if mode else 1]:
        m = re.search(r'^\[data-look="%s"\]%s \{(.*?)\}' % (look, at), CSS, re.S | re.M)
        out.update(re.findall(r"(--[\w-]+):\s*(#[0-9a-fA-F]{6,8})\b", m[1]))
    return out


# every version of the five: ("metro", "") as it was drawn, ("metro", "dark") the second one
VERSIONS = [(s, "") for s in NEW] + re.findall(r'^\[data-look="(\w+)"\]\[data-mode="(\w+)"\] \{ color', CSS, re.M)
versions = pytest.mark.parametrize("look, mode", VERSIONS, ids=["-".join(filter(None, v)) for v in VERSIONS])


def light(look, mode=""):
    m = re.search(r'^\[data-look="%s"\]%s \{ color-scheme: (\w+);' % (look, f'\\[data-mode="{mode}"\\]' if mode else ""), CSS, re.M)
    return m[1] == "light"


def grounds_of(look, mode, bg):
    """The ground, and what lies on it where it has more than one colour (Glass, Night City)."""
    m = re.search(r'^main\[data-look="%s"\]%s \{ background[^}]*\}' % (look, f'\\[data-mode="{mode}"\\]' if mode else ""), CSS, re.M)
    return [bg] + ([over(c, bg) for c in re.findall(r"#[0-9a-f]{6,8}\b", m[0])] if m and (look in ("glass", "city") or mode and look == "terminal") else [])


def over(c, ground=(0, 0, 0)):
    """The colour on its ground: #rrggbb, or #rrggbbaa for one that lets the ground through."""
    v = [int(c[i:i + 2], 16) / 255 for i in range(1, len(c), 2)]
    a = v[3] if len(v) == 4 else 1
    return [a * x + (1 - a) * y for x, y in zip(v, ground)]


def linear(c):
    return [x / 12.92 if x <= .04045 else ((x + .055) / 1.055) ** 2.4 for x in c]


def ratio(a, b):
    x, y = sorted((sum(f * v for f, v in zip((.2126, .7152, .0722), linear(c))) for c in (a, b)), reverse=True)
    return (x + .05) / (y + .05)


# how the eye without red, or without green, sees a colour (Machado and others, 2009)
EYES = {"all": [[1, 0, 0], [0, 1, 0], [0, 0, 1]],
        "no red": [[.152286, 1.052583, -.204868], [.114503, .786281, .099216], [-.003882, -.048116, 1.051998]],
        "no green": [[.367322, .860646, -.227968], [.280085, .672501, .047413], [-.011820, .042940, .968881]]}


def seen(c, eye):
    """The colour as such an eye sees it, in Lab: a distance of about 2 is the least one notices."""
    v = [min(1, max(0, sum(a * b for a, b in zip(row, linear(over(c)))))) for row in EYES[eye]]
    xyz = [sum(a * b for a, b in zip(row, v)) / w for row, w in
           zip(([.4124, .3576, .1805], [.2126, .7152, .0722], [.0193, .1192, .9505]), (.9505, 1, 1.089))]
    f = [t ** (1 / 3) if t > .008856 else 7.787 * t + 16 / 116 for t in xyz]
    return 116 * f[1] - 16, 500 * (f[0] - f[1]), 200 * (f[1] - f[2])


def apart(cs):
    return min(sum((p - q) ** 2 for p, q in zip(seen(a, e), seen(b, e))) ** .5
               for a, b in itertools.combinations(cs, 2) for e in EYES)


def test_the_page_and_the_router_know_the_same_looks():
    css = re.findall(r'^\[data-look="(\w+)"\] \{', CSS, re.M)
    assert css == NEW and len(store.STYLES) == 6 and store.STYLES[0] == "forge"


@versions
def test_every_look_can_be_read(look, mode):
    v = colours(look, mode)
    grounds = grounds_of(look, mode, over(v["--bg"]))
    assert len(grounds) > 1 or look not in ("glass", "city")
    # a line of the map must not run through the words of a box
    assert len(v["--panel"]) == 7 or "--d-nb" in v
    if look != "metro":                 # its stations have their words above the line
        assert len(v.get("--d-nb", "")) < 9 or int(v["--d-nb"][7:], 16) >= .85 * 255
    panels = [over(v["--panel"], g) for g in grounds]
    boxes = [over(v.get("--d-nb", v["--panel"]), p) for p in panels] + [over(v["--panel-2"])]
    for text in ("--fg", "--fg-2", "--dim"):
        assert min(ratio(over(v[text]), g) for g in grounds + panels + boxes) >= 4.5, text
    assert min(ratio(over(v["--d-bad"]), p) for p in panels) >= 4.5
    assert ratio(over(v["--d-bad"]), over(v["--panel-2"])) >= 4.5            # a chosen row of a detail page
    assert min(ratio(over(v["--d-bad"]), g) for g in grounds) >= 3          # there it is a frame, not text
    assert ratio(over(v["--on-accent"]), over(v["--accent"])) >= 4.5
    for line in ("--d-m", "--d-t", "--d-r", "--d-ok", "--field-line", "--focus"):
        assert min(ratio(over(v[line]), g) for g in panels) >= 3, line


EACH = [("forge", "")] + VERSIONS
each = pytest.mark.parametrize("look, mode", EACH, ids=["-".join(filter(None, v)) for v in EACH])


@each
def test_the_three_kinds_of_traffic_are_told_apart_by_every_eye(look, mode):
    if look == "forge":
        css = (STATIC / "dash.css").read_text(encoding="utf-8")
        sets = [dict(re.findall(r"(--d-[mtr]):\s*(#\w{6})", part)) for part in css.split(':root[data-theme="light"]')[:2]]
    else:
        sets = [colours(look, mode)]
    for v in sets:
        assert apart([v["--d-m"], v["--d-t"], v["--d-r"]]) >= 20


@node
def test_the_lines_of_the_metro_are_told_apart_by_every_eye(tmp_path):
    lines = run(tmp_path, "out(D.LINES);")
    assert sorted(lines) == ["dark", "light"]
    for mode, cs in lines.items():
        panel = over(colours("metro", mode if mode == "dark" else "")["--panel"])
        assert len(cs) == 5 and apart(cs) >= 20
        assert min(ratio(over(c), panel) for c in cs) >= 3, mode


def forge():
    """Its two themes: the dashboard's own colours over the page's."""
    page = (STATIC / "forge.css").read_text(encoding="utf-8")
    out = []
    for part, at in zip((STATIC / "dash.css").read_text(encoding="utf-8").split(':root[data-theme="light"]')[:2], (":root", '[data-theme="light"]')):
        sheet = page[page.index(at):]
        out.append({"--panel": re.search(r"--panel:\s*(#\w{6})", sheet)[1], **dict(re.findall(r"(--d-[mtr]):\s*(#\w{6})", part))})
    return out


@node
@each
def test_a_line_that_nobody_uses_now_is_still_seen_on_the_map(tmp_path, look, mode):
    """As it is drawn, with what the panel lets through: at least 3 to 1."""
    drawn = run(tmp_path, graph() + """
let way = [], ends = new Set(); const best = {}, end = (a, b) => [...a, ...b].map(v => Math.round(v)).join();      // only what goes from one end of a line to the other
const x = new Proxy({}, {get: (o, k) => k in o ? o[k] : k === "beginPath" ? () => { way = []; } : k === "moveTo" || k === "lineTo" ? (...a) => way.push(a)
  : k === "stroke" ? () => { if (way.length > 1 && ends.has(end(way[0], way[way.length - 1]))) best[o.strokeStyle] = Math.max(best[o.strokeStyle] || 0, o.globalAlpha); }
  : () => ({addColorStop() {}}), set: (o, k, v) => { o[k] = v; return true; }});
globalThis.document = {createElement: () => ({getContext: () => x})};
for (const e of d.map.edges) { e[4] = 0; e[5] = 1; }
const L = D.LOOKS["%s"], m = L.places(D.graph(d, D.state()), 900, 480, 1000); for (const l of m.links) ends.add(end(l.p.pts[0], l.p.pts[l.p.pts.length - 1]));
L.draw(x, m, 1, {m: "M", t: "T", r: "R", fg: "F", bg: "G", pn: "P", nb: "N", light: %s}, null, {W: 900, H: 480, d});
out(best);
""" % (look, "true" if look != "forge" and light(look, mode) else "false"))
    sets = forge() if look == "forge" else [colours(look, mode)]
    for v in sets:
        grounds = grounds_of(look, mode, over(v["--bg"])) if "--bg" in v else [[0, 0, 0]]
        inks = {"#7d8b99": drawn["#7d8b99"]} if look == "metro" else {v["--d-" + k.lower()]: drawn[k] for k in "MTR"}
        for c, a in inks.items():
            for p in (over(v["--panel"], g) for g in grounds):
                assert ratio([a * q + (1 - a) * w for q, w in zip(over(c), p)], p) >= 3, (c, a)


def test_what_is_wrong_has_a_shape_of_its_own_in_every_look():
    """Round, or square, or on its point: never the colour alone."""
    base = (STATIC / "dash.css").read_text(encoding="utf-8")
    assert re.search(r"\.dot \{[^}]*border-radius: 50%", base) and re.search(r"\.dot\.is-bad \{[^}]*border-radius: 0", base)
    square = set(re.findall(r'data-look="(\w+)"\] \.dot(?=[,\s{][^}]*border-radius: 0)', CSS))
    turned = set(re.findall(r'data-look="(\w+)"\] \.dot\.is-bad(?=[,\s{][^}]*rotate)', CSS))
    assert square and square == turned


# ------------------------------------------------------------------- the map

GRAPH = """
const kinds = {client: C, persona: E, model: M, backend: B, tool: T, ref: R}, nodes = [], ix = {};
for (const [kind, n] of Object.entries(kinds)) for (let i = 0; i < n; i++) { ix[kind + i] = nodes.length; nodes.push({kind, name: kind + " <" + i + ">", n: 300 - i, bad: 0, live: i % 9 === 5 ? 1 : 0, at: 990}); }
const edges = [], line = (a, b, k, n, live) => { if (a in ix && b in ix) edges.push([ix[a], ix[b], k, n, live, 990]); };
for (let i = 0; i < Math.max(C, E); i++) line("client" + i % (C || 1), "persona" + i % (E || 1), "m", 90 - i, i % 3 ? 0 : 1);
for (let i = 0; i < M; i++) { line("persona" + i % (E || 1), "model" + i, "m", 300 - i, i % 4 ? 0 : 1); line("model" + i, "backend" + i % (B || 1), "m", 300 - i, 0); }
for (let i = 0; i < T; i++) { line("persona" + i * 7 % (E || 1), "tool" + i, "t", 80 - i, 0); line("tool" + i, "ref" + i % (R || 1), "r", 20 + i, 0); }
if (C && M) line("client0", "model0", "m", 5, 0);
const d = {ts: 1000, tps: 61.5, models: [{model: "model <0>", backend: "b", now: 61, usual: 70, seats: 6, live: 1}], map: {nodes, edges, edges_more: 0, more: T > 30 ? {tool: 160} : {}}};
"""


def graph(client=4, persona=5, model=3, backend=2, tool=6, ref=4):
    return (f"const C = {client}, E = {persona}, M = {model}, B = {backend}, T = {tool}, R = {ref};\n" + GRAPH)


SIZES = [(600, 230), (600, 300), (640, 460), (900, 480), (1200, 520), (1900, 700)]
MANY = {"client": 30, "persona": 25, "model": 40, "backend": 12, "tool": 40, "ref": 5}
ONE = {"client": 1, "persona": 1, "model": 1, "backend": 1, "tool": 1, "ref": 1}


@node
@pytest.mark.parametrize("much", [{}, MANY, ONE], ids=["usual", "many", "one"])
@pytest.mark.parametrize("look", store.STYLES)
def test_no_box_of_the_map_covers_another_or_leaves_it(tmp_path, look, much):
    out = run(tmp_path, graph(**much) + f"""
const res = {{}};
for (const [W, H] of {json.dumps(SIZES)}) {{
  const S = D.state({{look: "{look}"}}), g = D.graph(d, S), m = (D.LOOKS["{look}"].places || D.places)(g, W, H, d.ts), P = Object.values(m.P), bad = [];
  const top = p => p.ly === undefined ? p.y : p.ly;
  for (const a of P) {{
    if (a.x - a.w / 2 < -1 || a.x + a.w / 2 > W + 1 || top(a) < 17 || Math.max(a.y, top(a) + 16) > H) bad.push(["outside", a.key, a.x, top(a)]);
    for (const b of P) if (a.key < b.key && Math.abs(a.x - b.x) < (a.w + b.w) / 2 - 2 && Math.abs(top(a) - top(b)) < 33) bad.push(["on top", a.key, b.key, Math.abs(top(a) - top(b))]);
  }}
  for (const l of m.links) if (l.p.pts.some(q => !isFinite(q[0]) || !isFinite(q[1]))) bad.push(["no number", l.a, l.b]);
    else if (l.p.pts.some(q => q[0] < 0 || q[0] > W || q[1] < 0 || q[1] > H)) bad.push(["line leaves", l.a, l.b, l.p.pts]);
  // folded or not, no use is lost: boxes and what stands for the rest
  const kinds = new Set(P.map(p => p.kind)), sum = k => P.filter(p => p.kind === k).reduce((s, p) => s + p.n, 0);
  res[W] = {{bad: bad.slice(0, 5), kinds: [...kinds].sort(), model: sum("model")}};
}}
out(res);
""")
    n = {**{"model": 3}, **much}["model"]
    for w, r in out.items():
        assert r["bad"] == [], w
        assert r["model"] == sum(300 - i for i in range(n))
        assert len(r["kinds"]) == (5 if look in ("reactor", "city") else 6)      # those two have no services


@node
@pytest.mark.parametrize("look", store.STYLES)
def test_every_look_draws_at_every_moment_whatever_there_is_to_draw(tmp_path, look):
    """The drawing itself, on a stand-in that refuses what is not a number."""
    bodies = "".join("(() => {" + graph(**g) + "all.push(d); })();\n" for g in ({}, MANY, ONE, {"persona": 0, "tool": 2},
                                                                              dict.fromkeys(ONE, 0)))
    out = run(tmp_path, "const all = [];\n" + bodies + f"""
let calls = 0, wrong = [], open = 0;
const pen = () => new Proxy({{}}, {{
  get: (o, k) => k in o ? o[k] : k === "createConicGradient" || k === "createRadialGradient" ? (...a) => (a.some(v => !isFinite(v)) && wrong.push(k), {{addColorStop(s, c) {{ if (!(s >= 0 && s <= 1) || /undefined|NaN/.test(c)) wrong.push(c); }}}})
    : (...a) => {{ calls++; if (k === "save") open++; if (k === "restore") open--; if (a.some(v => typeof v === "number" && !isFinite(v) || v === undefined)) wrong.push([k, a]); }},
  set: (o, k, v) => {{ if (v === undefined || typeof v === "number" && !isFinite(v) || /undefined|NaN/.test(String(v))) wrong.push([k, v]); o[k] = v; return true; }}}});
globalThis.document = {{createElement: () => ({{getContext: pen}})}};
const L = D.LOOKS["{look}"], C = {{m: "#c98500", t: "#1f9fc9", r: "#d85c98", bg: "#050d13", pn: "#0a1822", ln: "#14394c", fg: "#dff4fb", dim: "#8fb3c2", ac: "#37c8f2", tk: "#12303f", nb: "#0a1a25", font: "x"}};
for (const light of [true, false]) for (const d of [...all, null]) for (const sel of ["", "model|model <0>"]) {{
  const S = D.state({{sel}}), g = d ? D.graph(d, S) : {{nodes: [], edges: [], more: {{}}}}, m = (L.places || D.places)(g, 900, 480, 1000), x = pen();
  const lit = D.route(sel, m);
  for (const t of [0, .4, 3.7, 1e6]) (L.draw || (() => {{}}))(x, m, t, {{...C, light}}, lit, {{W: 900, H: 480, d}});
}}
out({{wrong: wrong.slice(0, 5), calls, open}});
""")
    assert out["wrong"] == [] and out["open"] == 0
    assert out["calls"] > 100 or look == "forge"


@node
def test_a_line_of_the_metro_is_somebodys_and_never_the_rests(tmp_path):
    """Twenty personas fold to a few boxes; the box for the rest is the busiest of all."""
    out = run(tmp_path, graph(client=6, persona=20, model=8, tool=9) + "const [few, manyModels] = [d, (() => {" + graph(persona=4, model=40, tool=40) + "return d; })()];\n" + """
const m = D.LOOKS.metro.places(D.graph(d, D.state()), 1500, 580, d.ts);
const poor = d => { const m = D.LOOKS.metro.places(D.graph(d, D.state()), 1500, 580, d.ts), real = new Set(m.links.filter(l => !m.P[l.b].more).map(l => l.a + m.P[l.b].kind));
  return m.links.filter(l => l.line !== undefined && m.P[l.b].more && real.has(l.a + m.P[l.b].kind)).length; };
out({rest: Object.values(m.P).filter(p => p.more).length, trains: m.trains.map(t => t.keys.map(k => [m.P[k].kind, !!m.P[k].more])),
  // where a line could go to a real box it does
  poor: poor(few) + poor(manyModels)});
""")
    assert out["rest"] and len(out["trains"]) >= 5 and out["poor"] == 0
    for keys in out["trains"]:
        assert ["persona", False] in keys and ["persona", True] not in keys


@node
def test_the_reactors_dial_leaves_its_middle_to_the_sentence_of_an_empty_map(tmp_path):
    out = run(tmp_path, graph() + """
const said = [], x = new Proxy({}, {get: (o, k) => k in o ? o[k] : k === "fillText" ? s => said.push(s) : () => ({addColorStop() {}}), set: (o, k, v) => { o[k] = v; return true; }});
globalThis.document = {createElement: () => ({getContext: () => x})};
const L = D.LOOKS.reactor, ink = {m: "#c98500", t: "#1f9fc9", r: "#d85c98"}, go = (g, d) => { said.length = 0; L.draw(x, L.places(g, 900, 480, 1000), 1, ink, null, {W: 900, H: 480, d}); return [...said]; };
out([go(D.graph(d, D.state()), d), go({nodes: [], edges: [], more: {}}, d), go({nodes: [], edges: [], more: {}}, null)]);
""")
    assert out[0][-1] == "tokens/s" and out[1:] == [[], []]


def test_a_wall_screen_has_large_letters_in_every_look():
    css = (STATIC / "styles.css").read_text(encoding="utf-8")
    sizes = re.findall(r'(?m)(\.dash\[data-look="\w+"\][^\s{,]*) \{[^}]*font-size', css)
    assert sizes and all(s.endswith(":not(.wall)") for s in sizes)


@node
def test_a_box_keeps_its_place_in_every_look_while_the_numbers_change(tmp_path):
    out = run(tmp_path, graph() + """
const at = (l, d) => JSON.stringify(Object.entries((D.LOOKS[l].places || D.places)(D.graph(d, D.state()), 1900, 700, d.ts).P).map(([k, p]) => [k, p.x, p.y]));
const e = JSON.parse(JSON.stringify(d)); e.map.nodes.forEach((n, i) => { n.live = i % 2; n.n += i % 3; }); e.map.edges.forEach(q => { q[4] = 1; });
out(Object.keys(D.LOOKS).filter(l => at(l, d) !== at(l, e)));
""")
    assert out == []


# ------------------------------------------------------------------- choosing one

@node
def test_every_look_is_offered_with_its_picture_and_has_a_whole_order(tmp_path):
    out = run(tmp_path, """
const S = D.state({styles: true}), h = D.stylesHtml(S), full = Object.keys(D.PANELS).sort().join();
out({keys: Object.keys(D.LOOKS), offered: [...h.matchAll(/data-do="look:(\\w*)"/g)].map(m => m[1]), pictures: (h.match(/<svg /g) || []).length,
  named: Object.values(D.LOOKS).every(l => h.includes(">" + l.name + "<") && h.includes(l.say)), std: [...D.customHtml(D.state({edit: true}), [], null, {}).matchAll(/data-do="std:(\\w+)"/g)].map(m => m[1]),
  order: Object.keys(D.LOOKS).filter(l => D.READY.Everything(l).panels.map(p => p[0]).sort().join() !== full),
  known: Object.keys(D.LOOKS).filter(l => JSON.stringify(D.known(D.READY.Everything(l))) !== JSON.stringify(D.READY.Everything(l))),
  layouts: Object.keys(D.LOOKS).map(l => D.READY.Everything(l)),
  closed: [D.stylesHtml(D.state()), D.stylesHtml(D.state({styles: true, bare: true}))]});
""")
    assert sorted(out["keys"]) == sorted(store.STYLES) and out["keys"][0] == "forge"
    assert out["offered"] == out["keys"] + [""] and out["pictures"] == 6 and out["named"]
    assert out["std"] == out["keys"] and out["order"] == out["known"] == [] and out["closed"] == ["", ""]
    for lay in out["layouts"]:
        assert store.clean_layout(lay) == lay        # it can be saved as it is


@node
def test_a_look_is_kept_and_a_layout_somebody_changed_is_left_alone(tmp_path):
    out = run(tmp_path, """
const a = D.act(D.state(), "look:reactor", []), b = D.act(D.act(D.state(), "panel:log", []), "look:reactor", []), row = S => S.lay.panels.map(p => p[0]).join();
out({first: D.seen(D.state()), std: D.seen(D.state({std: "metro"})), own: D.seen(D.state({std: "metro", look: "city"})), gone: D.seen(D.state({std: "x", look: "constructor"})),
  follows: row(a) === row({lay: D.READY.Everything("reactor")}), same: row(b) === row(D.act(D.state(), "panel:log", [])), dirty: [a.dirty, b.dirty],
  back: D.act(D.state({std: "metro", look: "city"}), "look:", []).look, no: D.act(D.state({look: "city"}), "look:hologram", []).look,
  undo: row(D.act(b, "undo", [])) === row(a), speed: row(D.act(D.act(D.state(), "ready:Speed", []), "look:reactor", [])) === row({lay: D.READY.Speed()}),
  compact: D.act(D.state(), "look:terminal", []).lay.compact});
""")
    assert out == {"first": "forge", "std": "metro", "own": "city", "gone": "forge", "follows": True, "same": True,
                   "dirty": [False, True], "back": "", "no": "city", "undo": True, "speed": True, "compact": True}


@node
def test_a_style_menu_that_was_open_is_closed_with_its_button(tmp_path):
    assert run(tmp_path, """
let S = D.state({styles: true}); const r = [!!D.stylesHtml(S)]; for (let i = 0; i < 2; i++) { S = D.act(S, "gone:style"); r.push(!!D.stylesHtml(S)); } out(r);
""") == [True, False, False]


@node
def test_the_ticker_is_the_terminals_and_can_be_switched_off(tmp_path):
    out = run(tmp_path, """
const d = {models: [{model: "org/opus <b>", now: 61}, {model: "still", now: null}], usage: [{name: "Claude", windows: [{name: "5h", pct: 38.4}, {name: "week", pct: null}]}],
  day: {requests: 60, failed: 2}, disk: {free: 85e9, total: 1e12}};
const S = D.state({look: "terminal"}), off = D.act(S, "gone:tick", []);
out([D.tickHtml(S, d), D.tickHtml(off, d), D.tickHtml(D.state({look: "metro"}), d), D.tickHtml(S, null), D.tickHtml(S, {models: [], usage: null, day: null, disk: null})]);
""")
    assert out[0] == ("<i>opus &lt;b&gt; 61/s</i><i>Claude 5h 38%</i><i>60 requests today, 2 failed</i><i>disk 79 GB free</i>")
    assert out[1:] == ["", "", "", ""]


def open_page(tmp_path, body):
    return run(tmp_path, graph() + f"""
const P = require({json.dumps(str(DOM))}); let std = "forge";
Object.assign(d, {{requests: [], series: [], services: [], usage: [], tools_now: [], models_more: 0, series_rest: null, day: null, sources: {{}}, disk: null, slots: [], sprints: [], memory: [], events: []}});
P.answer = (p, o) => p === "dash" ? JSON.parse(JSON.stringify(d)) : p === "dash/settings" ? (o.method && (std = o.body.style || std), {{first_page: "Overview", style: std}}) : {{layouts: []}};
const looks = () => [P.main.dataset.look, P.main.querySelector(".dash").dataset.look], kept = () => JSON.parse(P.box["fr.dash"] || "{{}}");
(async () => {{ await D.mount(P.main, P.opts); await P.tick(100);
{body}
}})().catch(e => {{ console.error(e.stack); process.exit(1); }});
""")


@node
def test_the_page_changes_its_look_keeps_it_and_leaves_nothing_behind(tmp_path):
    out = open_page(tmp_path, """
const r = {first: looks()}; await P.press("styles"); await P.press("look:metro"); r.chosen = looks(); r.kept = kept().look; r.focus = P.focus();
await P.tick(4000); r.drawn = P.main.querySelector("canvas").pictures > 10;
await P.press("styles"); r.closed = !!P.btn("look:metro"); D.unmount(); r.left = P.main.dataset.look === undefined;
await D.mount(P.main, P.opts); await P.tick(100); r.again = looks(); r.posted = std; out(r);
""")
    assert out == {"first": ["forge", "forge"], "chosen": ["metro", "metro"], "kept": "metro", "focus": "look:metro",
                   "drawn": True, "closed": False, "left": True, "again": ["metro", "metro"], "posted": "forge"}


@node
def test_the_terminals_line_stands_still_with_the_map_when_the_router_is_silent(tmp_path):
    out = open_page(tmp_path, """
await P.press("styles"); await P.press("look:terminal"); await P.tick(3000);
const line = () => { const t = P.main.querySelector(".d-tick"); return [t.hidden, t.firstChild.classList.contains("run")]; }, r = [line()], well = P.answer;
P.answer = () => { throw new Error("no answer"); }; await P.tick(3000); r.push(line());
P.answer = well; await P.tick(8000); r.push(line()); await P.press("run"); r.push(line()); out(r);
""")
    assert out == [[False, True], [False, False], [False, True], [False, False]], out


@node
def test_the_routers_look_holds_where_nobody_chose_one(tmp_path):
    out = open_page(tmp_path, """
await P.press("edit"); await P.press("std:city"); const r = [std, looks()[0], kept().look || ""]; std = "glass";
D.unmount(); await D.mount(P.main, P.opts); await P.tick(100); r.push(looks()[0]);
await P.press("styles"); await P.press("look:reactor"); std = "metro"; D.unmount(); await D.mount(P.main, P.opts); await P.tick(100); r.push(looks()[0]);
await P.press("styles"); if (!P.btn("look:")) await P.press("styles"); await P.press("look:"); r.push(looks()[0]); out(r);
""")
    assert out == ["city", "city", "", "glass", "reactor", "metro"]


# ------------------------------------------------------------------- the files

def test_the_fonts_are_in_the_package_with_their_licences():
    here = sorted(p.name for p in (STATIC / "fonts").iterdir())
    assert here == sorted(routes.FONTS)
    used = re.findall(r"url\(([^)]*)\)", CSS)
    assert sorted(used) == sorted("/ui/fonts/" + n for n in here if n.endswith(".ttf"))
    for name in here:
        data = (STATIC / "fonts" / name).read_bytes()
        if name.endswith(".ttf"):
            assert data[:4] == b"\x00\x01\x00\x00" and len(data) < 400_000
            licence = (STATIC / "fonts" / f"OFL-{re.split(r'[-.]', name)[0]}.txt").read_text(encoding="utf-8")
            assert licence.startswith("Copyright") and "SIL OPEN FONT LICENSE Version 1.1" in licence
    if sys.version_info >= (3, 11):
        import tomllib
        kept = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        assert "ui/static/fonts/*" in kept["tool"]["setuptools"]["package-data"]["foundry_router"]


def test_the_page_loads_the_looks_from_the_router_alone(client):
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert html.index("/ui/dash.js") < html.index("/ui/dash_looks.js") < html.index("\n<script>\n")
    assert html.index("/ui/dash.css") < html.index("/ui/styles.css")
    for path, kind in (("/ui/dash_looks.js", "javascript"), ("/ui/styles.css", "text/css")):
        r = client.get(path)
        assert r.status_code == 200 and kind in r.headers["content-type"]
        assert "http://" not in r.text and "https://" not in r.text and "@import" not in r.text
    for name in routes.FONTS:
        r = client.get("/ui/fonts/" + name)
        assert r.status_code == 200 and r.content == (STATIC / "fonts" / name).read_bytes()
    for name in ("Arial.ttf", "..%2fdash.js", "%2e%2e%2f%2e%2e%2froutes.py", "ofl-manrope.txt"):
        assert client.get("/ui/fonts/" + name).status_code == 404


def test_the_routers_look_is_one_of_the_six_and_leaves_the_first_page_alone(client):
    url = "/admin/api/dash/settings"
    assert client.get(url).json() == {"first_page": "Overview", "style": "forge", "mode": "own", "pages": False}
    assert client.post(url, json={"first_page": "Dashboard"}).status_code == 200
    assert client.post(url, json={"style": "metro"}).json() == {"first_page": "Dashboard", "style": "metro", "mode": "own", "pages": False}
    for bad in ("hologram", "", None, 3, ["metro"]):
        assert client.post(url, json={"style": bad}).status_code == 400
    assert client.get(url).json() == {"first_page": "Dashboard", "style": "metro", "mode": "own", "pages": False}
