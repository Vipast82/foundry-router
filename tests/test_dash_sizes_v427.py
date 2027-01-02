"""The dashboard's cards of any size (v0.181.427): what a layout holds, for wide and for tall windows."""
import re
import json

import pytest

from foundry_router import dash_store as store
from tests.test_dash_deep_v408 import GOT, deep_page
from tests.test_dash_page_v402 import JS, node, open_page, run

URL = "/admin/api/dash/layouts"
NEW = {"panels": [["flow", 12, 11], ["log", 5, 0], ["reqs", 7, 4]], "mini": ["log"],
       "tall": {"panels": [["log", 12, 3], ["flow", 12, 7]], "mini": ["flow"]},
       "gone": [], "off": [], "compact": False, "wall": False}
OLD = {"panels": [["flow", 7, 6], ["reqs", 5, 3], ["log", 3, 2]], "mini": [], "gone": [], "off": [], "compact": False, "wall": False}


def kept(client):
    return json.loads(client.app.state.services.db.kv_get(store.LAYOUTS_KEY))


def release_before(v):
    """What v0.181.426 took for a layout: these parts only, a height from 1 to 9."""
    assert set(v) <= {"panels", "mini", "gone", "off", "compact", "wall"}
    assert all(type(w) is int and type(h) is int and 3 <= w <= 12 and 1 <= h <= 9 for _, w, h in v["panels"])
    return v


# ------------------------------------------------------------------- on the router

def test_both_arrangements_and_the_heights_are_kept(client):
    assert client.post(URL, json={"name": "Mine", "layout": NEW}).status_code == 200
    (x,) = client.get(URL).json()["layouts"]
    assert x["layout"] == NEW


def test_going_back_keeps_the_layouts_and_coming_again_finds_the_newest(client):
    client.post(URL, json={"name": "Mine", "layout": NEW})
    d = kept(client)
    was = release_before(d["Mine"]["layout"])
    assert was["panels"] == [["flow", 12, 9], ["log", 5, 2], ["reqs", 7, 4]] and was["mini"] == ["log"]
    # the release before saves over it: its layout is the newest one, and nobody set a height in it
    d["Mine"] = {"layout": OLD, "at": 5.0}
    client.app.state.services.db.kv_set(store.LAYOUTS_KEY, json.dumps(d))
    (x,) = client.get(URL).json()["layouts"]
    assert x["layout"] == {**OLD, "panels": [["flow", 7, 0], ["reqs", 5, 0], ["log", 3, 0]], "tall": None}


@pytest.mark.parametrize("full", [{**NEW, "hologram": 1}, 3, None, {**NEW, "tall": {"panels": [["new", 3, 1]]}}])
def test_a_form_from_a_later_release_falls_back_to_the_one_everybody_knows(client, full):
    client.app.state.services.db.kv_set(store.LAYOUTS_KEY, json.dumps({"Mine": {"layout": OLD, "full": full, "at": 1}}))
    (x,) = client.get(URL).json()["layouts"]
    assert x["layout"]["panels"][0] == ["flow", 7, 0] and x["layout"]["tall"] is None


@pytest.mark.parametrize("change", [
    {"panels": [["log", 3, 25]]}, {"panels": [["log", 3, -1]]}, {"tall": []}, {"tall": {}}, {"tall": {"panels": [["log", 2, 0]]}},
    {"tall": {"panels": [["log", 3, 0], ["log", 3, 0]]}}, {"tall": {"panels": [["log", 3, True]]}},
    {"tall": {"panels": [], "mini": ["x"]}}, {"tall": {"panels": [], "gone": []}}])
def test_the_tall_one_is_checked_like_the_other(client, change):
    r = client.post(URL, json={"name": "x", "layout": {**NEW, **change}})
    assert r.status_code == 400 and r.json()["error"]


def test_the_page_and_the_router_have_the_same_usual_heights(tmp_path):
    out = run(tmp_path, "out([D.FULL.map(p => [p[0], p[2]]), D.before(D.state().lay)]);")
    assert {k: v for k, v in out[0]} == {p: store.OLD_ROWS.get(p, 2) for p in store.PANELS if p not in store.NEW_PANELS}
    release_before(out[1])


test_the_page_and_the_router_have_the_same_usual_heights = node(test_the_page_and_the_router_have_the_same_usual_heights)


# ------------------------------------------------------------------- what the page does with it

@node
def test_a_layout_from_before_has_no_heights_by_hand(tmp_path):
    out = run(tmp_path, f"out([D.known({json.dumps(OLD)}), D.known({json.dumps(NEW)}), D.known({{...{json.dumps(NEW)}, tall: 5}}).tall]);")
    assert out[0] == {**OLD, "panels": [["flow", 7, 0], ["reqs", 5, 0], ["log", 3, 0]], "tall": None}
    assert out[1] == NEW and out[2] is None


@node
def test_every_ready_layout_has_a_tall_one_with_the_traffic_across_the_top(tmp_path):
    out = run(tmp_path, """
require(""" + json.dumps(str(JS.with_name("dash_looks.js"))) + """);
const every = []; for (const k of Object.keys(D.LOOKS)) for (const r of Object.keys(D.READY)) { const l = D.READY[r](k); every.push([r, l, D.tallOf(l)]); }
out(every);
""")
    assert len(out) == 30
    for name, lay, tall in out:
        assert tall["panels"][0] == ["flow", 12, 0], name
        assert sorted(p[0] for p in tall["panels"]) == sorted(p[0] for p in lay["panels"])
        full = 0
        for _, w, h in tall["panels"][1:]:
            full += w
            assert full <= 12 and h == 0
            full %= 12
        assert full == 0, (name, tall)                      # the last row is full too


@node
def test_a_change_of_one_leaves_the_other_alone(tmp_path):
    out = run(tmp_path, """
const S = D.state(), T = {...S, tall: true}, seen = {};
for (const c of ["width:log:4", "panel:tps", "drop:log:flow", "fwd:reqs", "mini:tools"]) {
  const t = D.act(T, c), w = D.act(S, c);
  seen[c] = [JSON.stringify(t.lay.panels) === JSON.stringify(S.lay.panels) && !t.lay.mini.length && t.lay.tall !== null, w.lay.tall === null,
    JSON.stringify(D.side(t)) !== JSON.stringify(D.side(T)), t.dirty];
}
const both = D.act({...D.act(T, "mini:log"), tall: false}, "mini:log");
out({seen, shared: D.act(T, "gone:title").lay.tall, back: JSON.stringify(D.act({...both, tall: true}, "restoreall").lay.mini),
  on: D.side(D.act(D.act(T, "panel:tps"), "panel:tps")).panels.at(-1), undo: D.act(both, "undo").lay.tall});
""")
    assert out["seen"] == {k: [True, True, True, True] for k in out["seen"]} and len(out["seen"]) == 5
    assert out["shared"] is None                             # what is not an arrangement belongs to both
    assert out["back"] == '["log"]' and out["on"] == ["tps", 6, 0] and out["undo"] is None


TURN = """
const turn = (w, h) => { globalThis.innerWidth = w; globalThis.innerHeight = h; P.win.fire("resize"); };
const ids = () => P.main.querySelectorAll(".d-pn").map(s => s.dataset.id).join(), first = () => ids().split(",").slice(0, 2).join();
"""


@node
def test_the_shape_of_the_window_picks_one_and_each_is_kept_in_this_browser(tmp_path):
    out = open_page(tmp_path, TURN + """
turn(1600, 900); await P.press("edit"); await P.press("fwd:flow"); const wide = ids();
turn(1160, 1500); const start = first(); await P.press("fwd:reqs"); await P.press("width:log:12"); const tall = ids();
turn(1600, 900); const again = ids() === wide; turn(1160, 1500);
const k = kept(); out([wide.startsWith("reqs,flow"), start, tall !== wide, again, ids() === tall, k.full.tall.panels.find(p => p[0] === "log"), k.lay]);
""")
    assert out[:5] == [True, "flow,reqs", True, True, True] and out[5] == ["log", 12, 0]
    release_before(out[6])


# ------------------------------------------------------------------- how large, and where

@node
def test_rows_end_together_and_a_height_by_hand_stays(tmp_path):
    out = run(tmp_path, """
const P = (id, w, h, fit = true) => ({id, w, h, fit});
out([D.pack([P("flow", 7, 48), P("reqs", 5, 21), P("tps", 5, 14), P("models", 4, 25), P("tools", 4, 18), P("data", 4, 20)]),
  D.pack([P("a", 6, 40, false), P("b", 6, 10), P("c", 6, 25), P("d", 6, 9)]), D.pack([])]);
""")
    a, b, none = out
    assert a["tps"] == {"x": 7, "y": 21, "w": 5, "h": 27, "fit": True} and a["reqs"]["h"] == 21 and a["flow"]["h"] == 48
    assert [(a[k]["x"], a[k]["y"], a[k]["h"]) for k in ("models", "tools", "data")] == [(0, 48, 25), (4, 48, 25), (8, 48, 25)]
    # c stands under b, d would stick out below the one that was set by hand: it begins the next row
    assert b["a"]["h"] == 40 and (b["c"]["y"], b["c"]["h"]) == (10, 30) and (b["d"]["x"], b["d"]["y"]) == (0, 40) and none == {}


@node
def test_no_two_panels_ever_overlap_and_everything_is_placed(tmp_path):
    out = run(tmp_path, """
let seed = 7; const r = n => (seed = seed * 48271 % 2147483647) % n; let bad = 0;
for (let k = 0; k < 400; k++) { const it = Array.from({length: 1 + r(14)}, (_, i) => ({id: "p" + i, w: 3 + r(10), h: 8 + r(60), fit: r(3) > 0})), a = D.pack(it), v = Object.values(a);
  if (v.length !== it.length) bad++;
  it.forEach((p, i) => { const q = v[i]; if (q.w !== p.w || q.x < 0 || q.x + q.w > 12 || (p.fit ? q.h < p.h : q.h !== p.h)) bad++; });
  v.forEach((p, i) => v.slice(0, i).forEach(q => { if (p.x < q.x + q.w && q.x < p.x + p.w && p.y < q.y + q.h && q.y < p.y + p.h) bad++; })); }
out(bad);
""")
    assert out == 0


@node
def test_rows_of_a_tall_window_fill_the_width_until_somebody_sets_it(tmp_path):
    out = run(tmp_path, """
const P = (id, w, h) => ({id, w, h, fit: true}), it = [P("spend", 4, 40), P("memory", 6, 20), P("queue", 6, 18), P("log", 12, 20), P("last", 5, 9)];
const place = a => Object.values(a).map(p => [p.x, p.y, p.w]); let seed = 11, bad = 0; const r = n => (seed = seed * 48271 % 2147483647) % n;
for (let k = 0; k < 400; k++) { const v = Object.values(D.pack(Array.from({length: 1 + r(14)}, (_, i) => P("p" + i, 3 + r(10), 8 + r(60))), true));
  v.forEach((p, i) => { if (p.x + p.w > 12 || v.slice(0, i).some(q => p.x < q.x + q.w && q.x < p.x + p.w && p.y < q.y + q.h && q.y < p.y + p.h)) bad++; }); }
out([place(D.pack(it)), place(D.pack(it, true)), bad]);
""")
    assert out == [[[0, 0, 4], [4, 0, 6], [4, 20, 6], [0, 40, 12], [0, 60, 5]], [[0, 0, 4], [4, 0, 8], [4, 20, 8], [0, 40, 12], [0, 60, 12]], 0]


@node
def test_a_chosen_width_counts_where_it_fits(tmp_path):
    out = run(tmp_path, """out([D.widthAt("log", 4, 920, 12), D.widthAt("log", 3, 920, 12), D.widthAt("log", 3, 1650, 12), D.widthAt("flow", 6, 920, 12), D.widthAt("flow", 6, 1650, 12), D.widthAt("data", 3, 700, 12), D.widthAt("log", 3, 640, 12)]);""")
    assert out == [4, 4, 3, 8, 6, 4, 12]


@node
def test_only_whole_rows_are_seen_and_the_rest_is_counted(tmp_path):
    out = run(tmp_path, """out([D.whole([20, 40, 60], 60, 30), D.whole([20, 40, 60, 80], 75, 30), D.whole([40, 40, 80, 80], 75, 30), D.whole([90], 50, 30), D.whole([], 50, 30),
  D.moreHtml("usage", 7), D.moreHtml("queue", 1), D.moreHtml("log", 3), D.moreHtml("memory", 0)]);""")
    assert out[:5] == [3, 2, 2, 0, 0]
    assert 'href="#Usage%20Log"' in out[5] and "7 more" in out[5] and 'href="/ui/control"' in out[6]
    assert 'data-do="all:log"' in out[7] and ">more</a>" in out[8]           # no page has all of the log: it opens in place


@node
def test_the_size_by_hand(tmp_path):
    out = run(tmp_path, """const was = {w: 4, h: 0, py: 300}, f = (how, x, y, w = was) => D.sized(how, x, y, 100, 96, w);
out([f("se", 620, 500), f("e", 620, 500), f("s", 620, 500), f("se", 620, 320), f("se", 50, 20), f("se", 5000, 9000), f("s", 0, 400, {w: 4, h: 3, py: 288})]);""")
    assert out == [[6, 5], [6, 0], [4, 5], [6, 0], [3, 2], [12, 24], [4, 4]]


@node
def test_sizes_by_buttons_and_their_limits(tmp_path):
    out = run(tmp_path, """const S = D.state(), p = c => { const T = D.act(S, c); return T === S ? null : T.lay.panels.find(x => x[0] === "log"); };
out([p("size:log:5:4"), p("size:log:5:0"), ["size:log:13:2", "size:log:2:2", "size:log:5:25", "size:log:5:-1", "size:log:x:2", "size:no:5:2", "size:log:5", "size:log:3:0"].map(p)]);""")
    assert out[:2] == [["log", 5, 4], ["log", 5, 0]] and out[2] == [None] * 8


@node
def test_by_keyboard_in_customize(tmp_path):
    out = open_page(tmp_path, """
const log = () => kept().full.panels.find(p => p[0] === "log"); await P.press("edit"); if (!P.btn("wider:log:1")) await P.press("fold:panels");
const seen = []; for (const c of ["wider:log:1", "higher:log:1", "higher:log:-1", "higher:log:-1", "size:log:4:0"]) { await P.press(c); seen.push(log().slice(1)); } out(seen);
""")
    assert out == [[4, 0], [4, 3], [4, 2], [4, 2], [4, 0]]


@node
def test_a_drag_of_the_corner_with_undo_and_esc(tmp_path):
    out = open_page(tmp_path, """
const E = P.main.querySelector(".d-pn").constructor, sec = id => P.main.querySelectorAll(".d-pn").find(s => s.dataset.id === id), box = (x, y, w, h) => ({left: x, top: y, right: x + w, bottom: y + h, width: w, height: h});
E.prototype.getBoundingClientRect = function () { return box(0, 0, 288, 180); };
const real = globalThis.getComputedStyle; globalThis.getComputedStyle = e => ({...real(e), gridAutoRows: "12px", columnGap: "12px"});
const log = () => kept().full.panels.find(p => p[0] === "log").slice(1), grip = (id, z) => sec(id).querySelectorAll(".d-sz").find(i => i.dataset.sz === z), root = P.main.querySelector(".dash"), seen = [];
for (const kind of ["mouse", "touch"]) { const f = P.hand(kind, 3);
  f.down(grip("log", "se")); f.move(null, 230, 190); seen.push(root.classList.contains("sizing"), P.text(".d-frame") !== null); f.up(); seen.push(log(), P.text(".d-undo")); await P.press("unmove"); seen.push("full" in kept() && log()); }
const m = P.hand("mouse"); m.down(grip("log", "e")); m.move(null, 230, 190); P.key("Escape"); m.up(); seen.push(log(), P.text(".d-undo"), P.text(".d-frame"));
await P.press("bare"); m.down(grip("log", "se")); seen.push(root.classList.contains("sizing")); out(seen);
""")
    one = [True, True, [7, 4], "New size: What just happenedUndo", [3, 0]]
    assert out == one + one + [[3, 0], None, None, False]


def test_the_styles_let_no_panel_scroll():
    css = JS.with_name("dash.css").read_text(encoding="utf-8")
    assert "min-height: 0; overflow: hidden;" in css and not re.search(r"\.d-pb[^{}]*\{[^}]*overflow[^;]*(auto|scroll)", css)
    assert "overflow-anchor: none" in css                    # the page stays where it is when a panel changes its size


@node
def test_measured_again_a_panel_shows_the_same_rows(tmp_path):
    """The line "N more" takes its place from the rows once, not again at every later look."""
    out = open_page(tmp_path, """
const E = P.main.querySelector(".d-pn").constructor, sec = id => P.main.querySelectorAll(".d-pn").find(s => s.dataset.id === id), box = (y, h) => ({left: 0, top: y, right: 288, bottom: y + h, width: 288, height: h});
const S = sec("spend"), B = S.children[S.children.length - 1], foot = S.querySelector(".d-foot"), rows = () => [...B.children];
E.prototype.getBoundingClientRect = function () { const i = rows().indexOf(this); return i >= 0 ? box(i * 80, 78) : box(0, 180); };
Object.defineProperty(E.prototype, "clientWidth", {configurable: true, get() { return 1160; }});
Object.defineProperty(E.prototype, "clientHeight", {configurable: true, get() { return this === B ? (foot.hidden || foot.classList.contains("apart") ? 119 : 92) : 180; }});
const real = globalThis.getComputedStyle; globalThis.getComputedStyle = e => ({...real(e), gridAutoRows: "12px", columnGap: "12px"});
const seen = []; await P.press("edit"); if (!P.btn("higher:spend:1")) await P.press("fold:panels");
for (const c of ["higher:spend:1", "wider:log:1", "wider:log:1"]) { await P.press(c); seen.push(rows().filter(x => !x.hidden).length + " of " + rows().length + ", " + foot.textContent); } out(seen);
""")
    assert len(set(out)) == 1, out
    n, _, rest = out[0].partition(" of ")
    assert int(n) == 1 and rest == "2, 1 more", out


# ------------------------------------------------------------------- Engines, Journey and Tools

MEASURED = """
const E = P.main.querySelector(".d-pn").constructor, ROW = 30, box = (y, h) => ({left: 0, top: y, right: 1160, bottom: y + h, width: 1160, height: h});
const sec = id => P.main.querySelectorAll(".d-pn").find(s => s.dataset.id === id), body = s => s.children[s.children.length - 1], rows = id => body(sec(id)).querySelectorAll(".it"), shown = id => rows(id).filter(x => !x.hidden);
const inner = b => { const n = b.querySelectorAll(".it").filter(x => !x.hidden).length; return n * ROW + 20; };                    // 20: what stands below the list
E.prototype.getBoundingClientRect = function () {
  const b = this.closest(".d-pb"); if (this.classList.contains("d-pb")) return box(0, high(this));
  if (!b) { const s = this.classList.contains("d-pn") ? this : null; return box(0, s ? high(body(s)) + 40 : 30); }
  const all = b.querySelectorAll(".it").filter(x => !x.hidden), i = all.indexOf(this); return i >= 0 ? box(i * ROW, ROW) : this === b.children[b.children.length - 1] ? box(all.length * ROW, 20) : box(0, ROW); };
const line = s => { const f = s.querySelector(".d-foot"); return !f.hidden && !f.classList.contains("apart"); };
const high = b => { const s = b.closest(".d-pn"); return !s.classList.contains("fit") && s.style["--h"] ? +s.style["--h"] * 12 - 12 - 40 - (line(s) ? 28 : 0) : inner(b); };
Object.defineProperty(E.prototype, "clientWidth", {configurable: true, get() { return 1160; }});
Object.defineProperty(E.prototype, "clientHeight", {configurable: true, get() { return this.classList.contains("d-pb") ? high(this) : 180; }});
const real = globalThis.getComputedStyle; globalThis.getComputedStyle = e => ({...real(e), gridAutoRows: "12px", columnGap: "12px"});
const foot = id => { const f = sec(id).querySelector(".d-foot"); return f.hidden ? "" : f.textContent; };
"""


@node
def test_a_long_list_of_a_detail_page_opens_in_place(tmp_path):
    steps = [{"k": "tool", "a": i, "b": i + 1, "server": "search", "tool": f"find{i}", "ok": True} for i in range(50)]
    got = {**GOT, "dash/journey": {**GOT["dash/journey"], "steps": steps, "s": 50, "live": False}}
    out = deep_page(tmp_path, MEASURED + """
await P.press("step:1"); const names = () => shown("j-steps").map(x => x.dataset.do.slice(5)), a = [names().length, names()[0], foot("j-steps")];
const b = P.btn("all:j-steps"); b.focus(); await P.press("all:j-steps"); const all = [names().length, foot("j-steps"), P.focus()];
await P.press("all:j-steps"); const back = [names().length, foot("j-steps"), P.focus()];
await P.press("play"); const play = names().length; out([a, all, back, play, foot("j-one")]);
""", got=got, at=["journey", "e1"])
    n, first, said = out[0]
    assert 20 <= n < 30 and first == "0" and said == f"{50 - n} more"
    assert out[1] == [50, "Show fewer", "all:j-steps"] and out[2] == [n, said, "all:j-steps"]
    assert out[3] == 50 and out[4] == ""                     # all steps are seen while it plays; a short panel has no such line


@node
def test_of_a_running_request_the_last_steps_are_seen(tmp_path):
    steps = [{"k": "tool", "a": i, "b": i + 1, "server": "search", "tool": f"find{i}", "ok": True, "live": i == 49} for i in range(50)]
    got = {**GOT, "dash/journey": {**GOT["dash/journey"], "steps": steps, "s": 50, "live": True}}
    out = deep_page(tmp_path, MEASURED + """
await P.press("step:1"); const x = shown("j-steps").map(x => x.dataset.do); out([x.length, x[x.length - 1], foot("j-steps")]);
""", got=got, at=["journey", "e1"])
    assert out[1] == "step:49" and out[2] == f"{50 - out[0]} earlier"


@node
def test_a_heading_is_no_row_and_never_stands_alone(tmp_path):
    """Tools of a server, then its calls: the line counts tools and calls only, and a heading that would be last goes too."""
    for tools in range(10, 16):
        x = {**GOT["dash/calls"], "n": 500, "tools": [[f"t{i}", 9 - i % 3, 0, 20] for i in range(tools)],
             "calls": [{"at": 1e9, "who": "A", "tool": "t", "ok": True, "ms": 5} for _ in range(40)]}
        out = deep_page(tmp_path, MEASURED + """
await P.press("page:journey"); await P.press("page:tools"); const x = shown("t-who"); out([x.length, x[x.length - 1].tagName.toLowerCase(), x.some(e => e.tagName.toLowerCase() === "h4"), foot("t-who"), rows("t-who").find(e => e.tagName.toLowerCase() === "h4").textContent]);
""", got={**GOT, "dash/calls": x}, at=["tools", "search"])
        n, last, head, said, title = out
        assert last != "h4" and said == f"{tools + 40 - n + int(head)} more" and title == "The newest 40 of 500 calls", (tools, out)


@node
def test_the_line_n_more_keeps_the_focus_while_the_page_is_read_again(tmp_path):
    """It is never hidden while the panels are measured: a browser would take the focus away from it."""
    out = open_page(tmp_path, MEASURED + """
const f = sec("spend").querySelector(".d-foot"), seen = []; let h = f.hidden; Object.defineProperty(f, "hidden", {configurable: true, get: () => h, set: v => { seen.push(v); h = v; }});
h = false; await P.tick(6000); out([seen, f.classList.contains("apart")]);
""")
    assert out[1] is False and len(out[0]) <= 1, out


@node
def test_what_a_reference_was_used_for_is_not_cut(tmp_path):
    long = "3 learned rules added to the question of a persona with a long name"
    tools = {**GOT["dash/tools"], "refs": {"web": {"at": 990, "who": "Implementer", "how": long}}}
    out = deep_page(tmp_path, """
const p = P.main.querySelectorAll(".p-t-refs p").filter(e => e.textContent === GOT["dash/tools"].refs.web.how); out(p.map(e => [e.classList.contains("cut"), e.classList.contains("d-wrap")]));
""", got={**GOT, "dash/tools": tools}, at=["tools", "search"])
    assert out == [[False, True]]


# ------------------------------------------------------------------- by hand, in a window where a card is wider than chosen

HAND = """
const E = P.main.querySelector(".d-pn").constructor, sec = id => P.main.querySelectorAll(".d-pn").find(s => s.dataset.id === id), box = (x, y, w, h) => ({left: x, top: y, right: x + w, bottom: y + h, width: w, height: h});
let wide = 380; E.prototype.getBoundingClientRect = function () { return box(0, 0, wide, 180); };
Object.defineProperty(E.prototype, "clientWidth", {configurable: true, get() { return 1160; }});
const real = globalThis.getComputedStyle; globalThis.getComputedStyle = e => ({...real(e), gridAutoRows: "12px", columnGap: "12px"});
const at = id => ((kept() || {}).full || {panels: []}).panels.find(p => p[0] === id), grip = (id, z) => sec(id).querySelectorAll(".d-sz").find(i => i.dataset.sz === z), m = P.hand("mouse"), seen = [];
"""


@node
def test_a_press_that_does_not_move_changes_nothing(tmp_path):
    """The log is seen 4 wide and 3 is stored: neither a click nor a change of the height alone stores the 4."""
    out = open_page(tmp_path, HAND + """
m.down(grip("log", "se")); m.up(); seen.push(P.text(".d-undo"), at("log") || null);
m.down(grip("log", "se")); m.move(null, 3, 200); m.up(); seen.push(at("log")); await P.press("unmove");
m.down(grip("log", "se")); m.move(null, 103, 2); m.up(); seen.push(at("log")); out(seen);
""")
    assert out == [None, None, ["log", 3, 4], ["log", 5, 0]]


@node
def test_the_frame_ends_where_a_card_can_still_be_read(tmp_path):
    out = open_page(tmp_path, HAND + """
await P.press("edit"); if (!P.btn("wider:log:-1")) await P.press("fold:panels"); await P.press("width:flow:12");
wide = 1160; m.down(grip("flow", "e")); m.move(null, -900, 0); seen.push(P.text(".d-ghost")); m.up(); seen.push(at("flow")[1], D.widthAt("flow", 3, 1160, 12));
seen.push(sec("log").style["--w"]); await P.press("wider:log:-1"); seen.push(at("log")[1]); await P.press("wider:log:1"); seen.push(at("log")[1]); out(seen);
""")
    said, flow, least, shown, kept, more = out
    assert flow == least == 7 and "7 of 12 wide" in said, out
    assert int(shown) == kept == 3 and more == 4, out


@node
def test_a_drag_leaves_no_cut_row_and_its_end_puts_everything_in_place(tmp_path):
    out = open_page(tmp_path, MEASURED + """
const spend = sec("spend"), f = spend.querySelector(".d-foot"), m = P.hand("mouse"), b = body(spend); let built = 0;
f.hidden = false; const was = b.innerHTML; Object.defineProperty(b, "innerHTML", {configurable: true, get: () => was, set() { built++; }}); b.__html = "older";
m.down(sec("log").querySelectorAll(".d-sz")[2]); m.move(null, 60, 60); await P.tick(2500); const during = built; P.key("Escape"); await P.tick(2500); out([during, built]);
""")
    assert out[0] == 0 and out[1] >= 1, out


@node
def test_while_it_is_measured_no_card_reaches_past_the_last_column(tmp_path):
    out = open_page(tmp_path, HAND + """
const bad = []; E.prototype.getBoundingClientRect = function () {
  for (const s of P.main.querySelectorAll(".d-pn")) if (s.classList.contains("fit") && +s.style["--x"] + +s.style["--w"] > 13) bad.push(s.dataset.id);
  return box(0, 0, 380, 180); };
await P.press("edit"); if (!P.btn("width:log:12")) await P.press("fold:panels");
for (const w of [3, 12, 4, 6]) for (const id of ["log", "usage", "models", "health"]) await P.press(`width:${id}:${w}`);
out([bad.length, P.main.querySelectorAll(".d-pn").some(s => +s.style["--x"] > 6)]);
""")
    assert out == [0, True]


# ------------------------------------------------------------------- rows that stay, and what is counted

@node
def test_the_chosen_row_and_the_one_with_the_focus_stay_in_sight(tmp_path):
    steps = [{"k": "tool", "a": i, "b": i + 1, "server": "search", "tool": f"find{i}", "ok": True, "live": i == 49} for i in range(50)]
    got = {**GOT, "dash/journey": {**GOT["dash/journey"], "steps": steps, "s": 50, "live": True}}
    out = deep_page(tmp_path, MEASURED + """
await P.press("step:3"); const x = shown("j-steps").map(x => x.dataset.do), n = foot("j-steps");
P.btn("step:45").focus(); await P.press("step:4"); const y = shown("j-steps").map(x => x.dataset.do); out([x, n, y]);
""", got=got, at=["journey", "e1"])
    x, n, y = out
    assert x[0] == "step:3" and x[-1] == "step:49" and n == f"{50 - len(x)} earlier" and len(set(x)) == len(x)
    assert "step:4" in y and "step:3" not in y and len(y) == len(x)


@node
def test_what_the_router_left_out_is_counted(tmp_path):
    out = run(tmp_path, """
const d2 = {requests: [{id: "a", persona: "P", model: "m", phase: "writing", s: 1}], more: {requests: 7, queue: 2}, queue: [{id: "Q", state: "ready", project: "p"}], slots: [{name: "s", sprints: [], state: "free"}], slots_more: 3,
  series: [{model: "m", backend: "b", tps: [1, 2]}], series_more: 4, models: [], sources: {}, day: {tokens: [["A", 5, 5], ["B", 1, 1]], tokens_more: [3, 3, 9]}, disk: {free: 1e9, used_pct: 5}, engines: []};
const S = D.state(), got = {}; for (const id of ["reqs", "queue", "slots", "tps", "spend", "memory"]) got[id] = D.bodyHtml(id, d2, S, [], {}).match(/data-more="\\d+"[^<]*/g); out(got);
""")
    assert out["reqs"] == ['data-more="7">and 7 more'] and out["queue"] == ['data-more="2">and 2 more'] and out["slots"] == ['data-more="3">and 3 more']
    assert out["tps"] == ['data-more="4">and 4 more, which wrote less'] and out["spend"] == ['data-more="9">9 more: 6']
    assert out["memory"][0].startswith('data-more="0"')


@node
def test_a_damaged_layout_in_the_browser_gives_way_to_the_good_copy(tmp_path):
    out = run(tmp_path, f"""const ok = {json.dumps(OLD)}; out([[{{panels: [null]}}, {{...ok, tall: {{panels: [3]}}}}, {{...ok, tall: {{panels: [], mini: 7}}}}, {{...ok, off: 5}}, 7].map(D.known), D.known(ok).panels.length]);""")
    assert out == [[None] * 5, 3]


@node
def test_a_list_no_page_has_all_of_opens_in_place(tmp_path):
    out = run(tmp_path, """const S = D.state(), T = D.act(S, "all:log"); out([T.all, D.act(T, "all:log").all, D.act(S, "all:flow") === S, D.act(S, "all").dirty, T.dirty]);""")
    assert out == [["log"], [], True, True, False]
