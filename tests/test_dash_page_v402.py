"""v0.181.402: the live dashboard's page. Its own functions run in Node (dash.js touches no page
until it is mounted): what every click does to a layout, that nothing that is hidden is ever out of
reach, where the boxes of the map stand, and what the panels say when there is nothing to say."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from foundry_router import dash_store as store
from foundry_router.dash_store import BadLayout, clean_layout

STATIC = Path(__file__).resolve().parents[1] / "foundry_router" / "ui" / "static"
JS = STATIC / "dash.js"
node = pytest.mark.skipif(not shutil.which("node"), reason="node not installed")

# what the router answers (GET /admin/api/dash), small and made up
DAY = {"requests": 60, "failed": 2, "hours": [[1, 0]] * 24, "tokens": [["Implementer", 90000, 4000], ["", 100, 5]],
       "tokens_more": [0, 0], "tools": [], "tools_more": 0,
       "servers": [["search", 12, 1, 850, [0] * 23 + [12]]], "servers_more": 0,
       "refs": [["rules", "Learned rules", 7, [0] * 23 + [7], 990, 2], ["past", "Past work", 0, [0] * 24, None]],
       "wait": {"n": 60, "p50": 1500, "p95": 8400, "step_ms": 1000, "bars": [10, 30, 20] + [0] * 11}}
DATA = {"ts": 1000.0, "tps": 61.5, "tools_now": [], "models_more": 0, "series_rest": None,
        "requests": [{"id": "r1", "who": "kilo", "persona": "Implementer", "model": "opus", "backend": "cloud",
                      "phase": "generating", "s": 20, "written": 1204, "tps": 61.5, "ahead": None, "read": None,
                      "to_read": None}],
        "models": [{"model": "opus", "backend": "cloud", "now": 61.5, "src": "counted", "live": 1, "usual": 70,
                    "measured": True, "seats": 6, "busy": 1, "n": 50},
                   {"model": "whole", "backend": "cloud", "now": None, "src": "counted", "live": 1, "usual": None,
                    "measured": False, "seats": 6, "busy": 1, "n": 2}],
        "series": [{"model": "opus", "backend": "cloud", "tps": [0] * 58 + [55, 60]}],
        "services": [{"name": "cloud", "kind": "models", "ok": True, "busy": 1, "note": ""},
                     {"name": "search", "kind": "tools", "ok": None, "calls": 0, "failed": 0, "note": ""}],
        "map": {"nodes": [{"kind": "client", "name": "kilo", "n": 50, "bad": 0, "live": 1, "at": 990},
                          {"kind": "persona", "name": "Implementer", "n": 50, "bad": 1, "live": 1, "at": 990},
                          {"kind": "model", "name": "opus", "n": 50, "bad": 0, "live": 1, "at": 990},
                          {"kind": "backend", "name": "cloud", "n": 50, "bad": 0, "live": 1, "at": 990},
                          {"kind": "tool", "name": "search", "n": 12, "bad": 1, "live": 0, "at": 900},
                          {"kind": "ref", "name": "Web pages", "n": 12, "bad": 0, "live": 0, "at": 900},
                          {"kind": "client", "name": "other", "n": 3, "bad": 0, "live": 0, "at": 500}],
                "edges": [[0, 1, "m", 50, 1, 990], [1, 2, "m", 50, 1, 990], [2, 3, "m", 50, 1, 990],
                          [1, 4, "t", 12, 0, 900], [4, 5, "r", 12, 0, 900], [6, 2, "m", 3, 0, 500]],
                "edges_more": 0, "more": {}},
        "day": DAY, "usage": [{"name": "Claude", "accounts": 1, "note": "",
                               "windows": [{"name": "5h", "pct": 38, "resets_at": 8300, "account": 1}]}],
        "slots": [], "queue": [{"project": "game", "id": "GO-1", "state": "AWAITING_HUMAN", "phase": "review",
                                "attempt": 1, "why": "a picture", "at": 900}],
        "engines": [], "disk": {"total": 10, "used": 4, "free": 6 * 10**9, "used_pct": 40},
        "events": [{"at": 950, "level": "error", "source": "pool", "text": "cloud was away"}], "sources": {}}


def run(tmp_path, body, data=None):
    f = tmp_path / "t.js"
    f.write_text(f"const D = require({json.dumps(str(JS))});\nconst d = {json.dumps(data or DATA)};\n"
                 "const out = x => console.log(JSON.stringify(x));\n"
                 "const does = h => [...h.matchAll(/data-do=\"([^\"]*)\"/g)].map(m => m[1].replace(/&amp;/g, '&')"
                 ".replace(/&#39;/g, \"'\").replace(/&quot;/g, '\"').replace(/&lt;/g, '<'));\n"
                 # every button of the page in a state, as a person could press it
                 "const all = (S, saved) => [...does(D.barHtml(S, d)), ...does(D.trayHtml(S)),"
                 " ...does(D.customHtml(S, saved || [], d, {})),"
                 " ...D.visible(S).flatMap(p => does(D.headHtml(S, p[0])))];\n" + body, encoding="utf-8")
    r = subprocess.run(["node", str(f)], capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr[:3000]
    return json.loads(r.stdout.strip().splitlines()[-1])


# ------------------------------------------------------------------- hiding, and the way back

@node
def test_from_every_state_the_buttons_on_screen_lead_back_to_everything(tmp_path):
    """Presses whatever is on screen, thousands of times over, and from every state it gets to,
    looks for the shortest way back with buttons that are on screen."""
    out = run(tmp_path, """
let seed = 5; const rnd = n => (seed = seed * 16807 % 2147483647) % n;
const open = S => !S.bare && !S.lay.gone.length && !S.lay.mini.length && !S.lay.off.length && S.lay.panels.length === 14;
let worst = 0, states = new Set(), stuck = [];
for (let r = 0; r < 60; r++) {
  let S = D.state();
  for (let i = 0; i < 60; i++) {
    const can = all(S).filter(c => !/^(save|delete|first|all|ready|restoreall)/.test(c));
    S = D.act(S, can[rnd(can.length)], []);
    const key = JSON.stringify([S.bare, S.edit, S.lay]);
    if (states.has(key)) continue;
    states.add(key);
    // the way back: Show controls, Customize, Show everything
    let T = S, n = 0;
    while (!open(T) && n < 6) {
      const c = all(T), next = c.includes("all") ? "all" : T.bare ? "bare" : "edit";
      if (!c.includes(next)) break;
      T = D.act(T, next, []); n++;
    }
    if (!open(T)) stuck.push(key);
    worst = Math.max(worst, n);
  }
}
out({worst, states: states.size, stuck: stuck.length});
""")
    assert out["stuck"] == 0 and out["states"] > 1000
    assert out["worst"] <= 3


@node
def test_hide_controls_leaves_one_button_and_it_is_the_way_back(tmp_path):
    out = run(tmp_path, """
let S = D.act(D.act(D.state(), "edit"), "mini:usage"), a = all(S).length;
S = D.act(S, "bare");
const left = all(S), text = D.barHtml(S, d);
const back = D.act(S, "bare");
out({a, left, text, back: all(back).length, edit: back.edit, mini: back.lay.mini});
""")
    assert out["left"] == ["bare"] and "Show controls" in out["text"] and 'aria-keyshortcuts="h"' in out["text"]
    assert out["back"] == out["a"] and out["edit"] and out["mini"] == ["usage"]


@node
def test_a_minimized_panel_comes_back_to_its_place_and_size(tmp_path):
    out = run(tmp_path, """
let S = D.act(D.state(), "width:models:6"); const was = JSON.stringify(S.lay.panels);
S = D.act(S, "mini:models"); const seen = D.visible(S).map(p => p[0]), tray = does(D.trayHtml(S));
S = D.act(S, "mini:usage"); const two = does(D.trayHtml(S));
S = D.act(S, "restore:models");
out({hidden: !seen.includes("models"), tray, two, same: JSON.stringify(S.lay.panels) === was, back: D.act(S, "restoreall").lay.mini});
""")
    assert out == {"hidden": True, "tray": ["restore:models"],
                   "two": ["restore:models", "restore:usage", "restoreall"], "same": True, "back": []}


@node
def test_each_part_of_the_top_has_a_switch_and_customize_and_hide_have_none(tmp_path):
    out = run(tmp_path, """
let S = D.act(D.state(), "edit");
const parts = Object.keys(D.PARTS);
for (const p of parts) S = D.act(S, "gone:" + p);
const c = all(S), bar = D.barHtml(S, d);
out({parts, still: ["edit", "bare"].every(x => c.includes(x)), bar: does(bar), title: bar.includes("<h2>"),
     unknown: JSON.stringify(D.act(S, "gone:edit")) === JSON.stringify(S), mini: c.some(x => x.startsWith("mini:")),
     switches: parts.every(p => c.includes("gone:" + p))});
""")
    assert out["parts"] == list(store.PARTS)
    assert out["still"] and out["bar"] == ["edit", "bare"] and not out["title"]
    assert out["unknown"] and not out["mini"] and out["switches"]


@node
def test_every_section_of_customize_folds_and_opens_again(tmp_path):
    out = run(tmp_path, """
let S = D.act(D.state(), "edit"); const n = all(S).length;
for (const k of Object.keys(D.SECTIONS)) S = D.act(S, "fold:" + k);
const h = D.customHtml(S, [], d, {}), folds = does(h);
for (const k of Object.keys(D.SECTIONS)) S = D.act(S, "fold:" + k);
out({folds, closed: (h.match(/aria-expanded="false"/g) || []).length, same: all(S).length === n});
""")
    assert out["folds"][-1] == "all" and len(out["folds"]) == out["closed"] + 1 and out["same"]


@node
def test_show_everything_keeps_the_order_and_the_widths(tmp_path):
    out = run(tmp_path, """
let S = D.act(D.act(D.act(D.state(), "fwd:flow"), "width:log:12"), "panel:queue");
S = D.act(D.act(D.act(S, "gone:title"), "off:t"), "mini:reqs");
const order = S.lay.panels.map(p => p[0]);
S = D.act(S, "all");
out({start: S.lay.panels.slice(0, 13).map(p => p[0]).join() === order.join(), last: S.lay.panels[13][0],
     log: S.lay.panels.find(p => p[0] === "log")[1], l: S.lay});
""")
    assert out["start"] and out["last"] == "queue" and out["log"] == 12
    assert out["l"]["mini"] == out["l"]["gone"] == out["l"]["off"] == []


# ------------------------------------------------------------------- the layout

@node
def test_moving_steps_over_a_minimized_panel_and_stops_at_the_ends(tmp_path):
    out = run(tmp_path, """
let S = D.act(D.state(), "mini:reqs");
const ids = S => S.lay.panels.map(p => p[0]).slice(0, 3).join();
const a = D.act(S, "fwd:flow"), end = D.act(S, "back:flow");
const drop = D.act(D.state(), "drop:log:flow");
out({a: ids(a), end: end === S, drop: drop.lay.panels[0][0], n: drop.lay.panels.length, bad: D.act(S, "drop:x:flow") === S});
""")
    assert out == {"a": "tps,reqs,flow", "end": True, "drop": "log", "n": 14, "bad": True}


@node
def test_ready_layouts_are_the_ones_the_router_knows_and_each_is_valid(tmp_path):
    out = run(tmp_path, """
const l = Object.fromEntries(Object.entries(D.READY).map(([k, f]) => [k, f()]));
const wall = D.act(D.state(), "ready:Wall screen");
out({l, panels: Object.keys(D.PANELS), bare: wall.bare, big: D.barHtml(wall, d).includes("d-speed")});
""")
    assert tuple(out["l"]) == store.READY and tuple(out["panels"]) == store.PANELS
    for name, lay in out["l"].items():
        assert clean_layout(lay) == lay, name
        assert sum(1 for p in lay["panels"] if p[0] == "flow") == 1
    assert out["bare"] and out["big"]


@node
def test_a_change_marks_the_layout_and_undo_takes_it_back(tmp_path):
    out = run(tmp_path, """
const saved = [{name: "Mine", layout: {panels: [["log", 12, 3], ["nonsense", 3, 2], ["log", 3, 3]], mini: ["x"], wall: false}}];
let S = D.act(D.state(), "load:Mine", saved); const got = JSON.parse(JSON.stringify(S.lay));
S = D.act(S, "panel:flow", saved); const dirty = S.dirty;
S = D.act(S, "undo", saved);
out({got, dirty, back: S.lay.panels.length, name: S.name, clean: !S.dirty, none: D.act(S, "load:other", saved) === S});
""")
    assert out["got"]["panels"] == [["log", 12, 3]] and out["got"]["mini"] == []
    assert out["dirty"] and out["back"] == 1 and out["name"] == "Mine" and out["clean"] and out["none"]


# ------------------------------------------------------------------- the panels

@node
def test_every_panel_shows_its_data_and_every_panel_says_when_there_is_none(tmp_path):
    empty = {**DATA, "requests": [], "models": [], "series": [], "services": [], "day": None, "usage": None,
             "slots": None, "queue": None, "engines": None, "disk": None, "events": None,
             "map": {"nodes": [], "edges": [], "edges_more": 0, "more": {}}}
    out = run(tmp_path, "const S = D.state();\nout(Object.fromEntries(Object.keys(D.PANELS).filter(k => k !== 'flow')"
              ".map(k => [k, D.bodyHtml(k, d, S, [])])));")
    for k, want in {"reqs": "1.2k written, 62/s", "tps": "peak 62", "models": "usually 70/s per answer", "tools": "850 ms",
                    "data": "in 2 conversations, last 10 s ago", "usage": "38%", "health": "not used", "latency": "8.4 s",
                    "spend": "94k", "memory": "5.6 GB free", "queue": "awaiting human", "log": "cloud was away",
                    "slots": "No Studio slot"}.items():
        assert want in out[k], (k, out[k][:400])
    assert ">–</text>" in out["models"]                     # a model whose speed nobody knows
    assert "NaN" not in json.dumps(out) and "undefined" not in json.dumps(out)
    none = run(tmp_path, "const S = D.state();\nout(Object.fromEntries(Object.keys(D.PANELS).filter(k => k !== 'flow')"
               ".map(k => [k, [D.bodyHtml(k, d, S, []), D.bodyHtml(k, null, S, [])]])));", empty)
    for k, (now, first) in none.items():
        assert re.sub(r"<[^>]+>", "", now).strip(), k
        assert "cannot show" not in now and "undefined" not in now and "NaN" not in now, (k, now)
        assert "Asking the router" in first


@node
def test_a_source_that_failed_is_named_in_its_panel(tmp_path):
    d = {**DATA, "slots": None, "sources": {"slots": {"at": None, "error": "OSError: <gone>"},
                                            "usage": {"at": 900, "error": "too slow"}}}
    out = run(tmp_path, "const S = D.state(); out([D.bodyHtml('slots', d, S), D.bodyHtml('usage', d, S)]);", d)
    assert "Could not be read: OSError: &lt;gone&gt;" in out[0] and "No Studio slot" not in out[0]
    assert "Not read since" in out[1] and "38%" in out[1]          # the last figures stay


@node
def test_names_from_data_are_text_and_never_markup(tmp_path):
    evil = '<img src=x onerror="alert(1)">\' & "'
    raw = json.dumps(DATA)
    for name in ("Implementer", "opus", "kilo", "search", "Claude", "GO-1", "cloud was away", "a picture", "game", "cloud"):
        raw = raw.replace(json.dumps(name)[1:-1] + '"', json.dumps(evil)[1:-1] + '"')
    out = run(tmp_path, """
let S = D.state({edit: true, name: "Mine"}); const saved = [{name: d.models[0].model, layout: S.lay}];
const m = D.places(D.graph(d, S), 900, 500, d.ts); S.sel = Object.keys(m.P)[0]; S.lay.off = ["model:" + d.models[0].model];
const S2 = D.state();
out([D.barHtml(S, d), D.customHtml(S, saved, d, {}), D.nodesHtml(S, m), D.pickedHtml(S, m, d),
     ...Object.keys(D.PANELS).filter(k => k !== "flow").map(k => D.bodyHtml(k, d, S2, [{at: 1, k: "m", text: d.models[0].model}]))].join("\\n"));
""", json.loads(raw))
    assert "<img" not in out and "&lt;img" in out
    assert not re.search(r'="[^"]*"alert', out)


@node
def test_what_happened_between_two_answers(tmp_path):
    out = run(tmp_path, """
const b = JSON.parse(JSON.stringify(d)); b.requests = [{...b.requests[0], id: "r2", persona: "", who: "phone"}];
b.tools_now = [{server: "search", tool: "web_search", s: 1, from: ["persona", "Implementer"]}];
out([D.news(null, d), D.news(d, d), D.news(d, b).map(x => x.text)]);
""")
    assert out[:2] == [[], []]
    assert out[2] == ["phone started on opus", "Implementer ended, about 1.2k tokens", "Implementer called web_search on search"]


@node
def test_what_somebody_switched_off_is_never_called_nothing(tmp_path):
    out = run(tmp_path, """
const S = D.act(D.state(), "off:m"), one = D.act(D.state(), "off:model:opus");
out([["reqs", "tps", "models"].map(k => D.bodyHtml(k, d, S)), D.bodyHtml("reqs", d, one)]);
""")
    assert "1 request running. Switched off here" in out[0][0] and "Switched off here" in out[0][1] and "Switched off here" in out[0][2]
    assert "Switched off here" in out[1]


@node
def test_the_headline_names_model_services_only_and_an_alarm_outlives_hide_controls(tmp_path):
    d = {**DATA, "services": [{"name": "cloud", "kind": "models", "ok": False}, {"name": "search", "kind": "tools", "ok": False, "calls": 1}]}
    out = run(tmp_path, """
const S = D.state(), bare = D.act(S, "bare"), up = {...d, services: d.services.slice(1)};
out([D.headline(d), D.headline(up), D.alarm(S, d), D.alarm(bare, d), D.alarm(bare, up), D.alarm(D.act(bare, "gone:title"), d)]);
""", d)
    assert out == ["cloud is not answering, 1 request running", "Everything is up, 1 request running", "",
                   "cloud is not answering, 1 request running", "", ""]


@node
@pytest.mark.parametrize("state,mark", [("IMPLEMENTING", "is-run"), ("VERIFYING", "is-run"), ("REVIEWING", "is-run"), ("CLOSING", "is-run"),
                                        ("AWAITING_HUMAN", "is-wait"), ("PAUSED", "is-wait"), ("CHANGES_REQUIRED", "is-wait"),
                                        ("BLOCKED", "is-bad"), ("FAILED", "is-bad"), ("QUEUED", ""), ("READY", ""), ("COMPLETE", "")])
def test_a_sprint_is_marked_by_the_state_the_coordinator_gives(tmp_path, state, mark):
    from foundry_coordinator import states
    assert getattr(states, state) == state
    out = run(tmp_path, "out(D.bodyHtml('queue', d, D.state()));", {**DATA, "queue": [{"id": "GO-1", "state": state}]})
    assert f'<div class="{mark}" title=' in out


@node
def test_undo_takes_nothing_back_when_the_layout_is_gone(tmp_path):
    out = run(tmp_path, """
const S = D.act(D.state({name: "Mine"}), "panel:flow", []);
const odd = ["constructor", "toString", "__proto__"].map(n => { const T = D.act(D.state({name: n}), "mini:log", []); return D.act(T, "undo", []) === T; });
out([D.act(S, "undo", []) === S, odd, D.act(S, "ready:constructor") === S]);
""")
    assert out == [True, [True, True, True], True]


# ------------------------------------------------------------------- the map

@node
def test_a_box_lights_its_whole_route_and_nothing_else(tmp_path):
    out = run(tmp_path, """
const S = D.state(), m = D.places(D.graph(d, S), 900, 500, d.ts), r = k => [...D.route(k, m)].sort();
out({tool: r("tool|search"), other: r("client|other"), none: D.route("", m), gone: D.route("tool|x", m),
     live: m.links.filter(l => l.live).length});
""")
    assert out["tool"] == ["client|kilo", "persona|Implementer", "ref|Web pages", "tool|search"]
    assert out["other"] == ["backend|cloud", "client|other", "model|opus"]
    assert out["none"] is None and out["gone"] is None and out["live"] == 3


@node
def test_what_is_switched_off_leaves_the_map(tmp_path):
    out = run(tmp_path, """
const kinds = off => { const S = D.state(); S.lay.off = off; const g = D.graph(d, S); return [g.nodes.map(n => n.name).join(), g.edges.length]; };
out([kinds([]), kinds(["t"]), kinds(["r"]), kinds(["m"]), kinds(["model:opus"])]);
""")
    assert out[0][1] == 6
    assert out[1] == ["kilo,Implementer,opus,cloud,Web pages,other", 4]
    assert "Web pages" not in out[2][0] and "search" in out[2][0]
    assert out[3] == out[4]                                 # its service has nobody else
    assert "cloud" not in out[4][0]


@node
@pytest.mark.parametrize("w,h", [(600, 300), (660, 300), (900, 480), (1900, 700)])
def test_forty_models_and_two_hundred_tools_fold_and_stay_apart(tmp_path, w, h):
    nodes = [{"kind": k, "name": f"{k} {i}", "n": 300 - i, "bad": 0, "live": 1 if i == 35 else 0, "at": 1}
             for k, n in (("client", 30), ("persona", 25), ("model", 40), ("backend", 12), ("tool", 40), ("ref", 5)) for i in range(n)]
    ix = {n["name"]: i for i, n in enumerate(nodes)}
    edges = [[ix[f"persona {i % 25}"], ix[f"model {i}"], "m", 300 - i, 0, 1] for i in range(40)]
    d = {**DATA, "map": {"nodes": nodes, "edges": edges, "edges_more": 0, "more": {"tool": 160}}}
    out = run(tmp_path, f"""
const S = D.state(), m = D.places(D.graph(d, S), {w}, {h}, d.ts), P = Object.values(m.P);
let hit = 0; for (const a of P) for (const b of P) if (a !== b && Math.abs(a.x - b.x) < a.w && Math.abs(a.y - b.y) < 34) hit++;
out({{hit, outside: P.filter(p => p.x - p.w / 2 < 0 || p.x + p.w / 2 > {w} || p.y < 15 || p.y > {h} - 15).length,
  tools: m.P["more|tool"].name, shown: P.filter(p => p.kind === "tool" && !p.more).length, live: !!m.P["model|model 35"],
  models: m.P["more|model"].n + P.filter(p => p.kind === "model" && !p.more).reduce((s, p) => s + p.n, 0),
  lines: m.links.reduce((s, l) => s + l.n, 0)}});
""", d)
    assert out["hit"] == 0 and out["outside"] == 0 and out["live"]
    assert out["tools"] == f"and {200 - out['shown']} more"
    assert out["models"] == sum(300 - i for i in range(40)) == out["lines"]      # nothing got lost


@node
def test_a_box_keeps_its_place_while_the_numbers_change(tmp_path):
    out = run(tmp_path, """
const S = D.state(), at = d => Object.fromEntries(Object.entries(D.places(D.graph(d, S), 900, 500, d.ts).P).map(([k, p]) => [k, [p.x, p.y]]));
const a = at(d), e = JSON.parse(JSON.stringify(d)); e.map.nodes[6].n = 999; e.map.nodes[6].live = 4; e.map.nodes[0].live = 0;
out(JSON.stringify(a) === JSON.stringify(at(e)));
""")
    assert out is True


@node
def test_numbers_are_short_and_a_missing_one_is_a_dash(tmp_path):
    out = run(tmp_path, """out([D.fmtN(0), D.fmtN(7.25), D.fmtN(999.6), D.fmtN(9960), D.fmtN(1204), D.fmtN(999600), D.fmtN(8.24e6), D.fmtN(null),
      D.fmtMs(24), D.fmtMs(1100), D.fmtMs(9960), D.fmtMs(null), D.fmtDur(59.6), D.fmtDur(3700), D.fmtDur(90000), D.fmtDur(3700, true), D.fmtB(0), D.fmtB(85e9)]);""")
    assert out == ["0", "7.3", "1000", "10k", "1.2k", "1.0M", "8.2M", "–", "24 ms", "1.1 s", "10 s", "–", "1 min",
                   "1 h 1 min", "1 d 1 h", "1 h", "0 B", "79 GB"]


# ------------------------------------------------------------------- the open page

DOM = Path(__file__).with_name("dash_dom.js")


def open_page(tmp_path, body, data=None):
    """Runs `body` on a page that is open on a stand-in for a browser (dash_dom.js)."""
    return run(tmp_path, f"""
const P = require({json.dumps(str(DOM))});
let saved = [], first = "Overview", tps = 60;
const answer = P.answer = (p, o) => {{
  if (p === "dash") return {{...JSON.parse(JSON.stringify(d)), ts: d.ts + P.calls.length, tps: tps++}};
  if (p === "dash/settings") {{ if (o.method) first = o.body.first_page; return {{first_page: first}}; }}
  if (p === "dash/layouts") {{ if (o.method) saved = [...saved.filter(x => x.name !== o.body.name), {{name: o.body.name, layout: JSON.parse(JSON.stringify(o.body.layout)), at: P.calls.length}}];
    return {{layouts: JSON.parse(JSON.stringify(saved))}}; }}
  if (p === "dash/layouts/delete") {{ saved = saved.filter(x => x.name !== o.body.name); return {{layouts: saved}}; }}
}};
const lost = () => P.text(".d-lost"), kept = () => JSON.parse(P.box["fr.dash"] || "{{}}");
(async () => {{ await D.mount(P.main, P.opts); await P.tick(100);
{body}
}})().catch(e => {{ console.error(e.stack); process.exit(1); }});
""", data)


@node
def test_a_button_keeps_the_focus_and_stays_itself_while_the_figures_change(tmp_path):
    out = open_page(tmp_path, """
const b = P.btn("edit"), was = P.text(".d-speed .num"); b.focus();
await P.tick(5000);
out({same: P.btn("edit") === b, focus: P.focus(), was, now: P.text(".d-speed .num"), title: P.text(".d-title h2")});
""")
    assert out["same"] and out["focus"] == "edit" and out["was"] != out["now"]
    assert out["title"] == "Everything is up, 1 request running"


@node
def test_the_focus_follows_a_panel_that_moves_goes_or_comes(tmp_path):
    out = open_page(tmp_path, """
const f = [];
for (const c of ["edit", "back:tps", "fwd:tps", "width:tps:6", "mini:tps", "restore:tps", "bare", "bare"]) { await P.press(c); f.push(P.focus()); }
out(f);
""")
    assert out == ["edit", "back:tps", "fwd:tps", "width:tps:6", "restore:tps", "mini:tps", "bare", "bare"]


@node
@pytest.mark.parametrize("how", ["never", "error"])
def test_a_router_that_stops_answering_is_said_and_nothing_moves_on(tmp_path, how):
    out = open_page(tmp_path, f"""
const cv = P.main.querySelector("canvas"), a = cv.pictures; await P.tick(1000); const moving = cv.pictures - a;
P.answer = (p, o) => p !== "dash" ? answer(p, o) : {'new Promise(() => {})' if how == 'never' else 'Promise.reject(new Error("refused"))'};
await P.tick(13000); const say = lost(), b = cv.pictures; await P.tick(3000); const still = cv.pictures - b, rows = P.text(".p-models");
P.answer = answer; await P.press("ask"); await P.tick(200);
out({{moving, say, still, rows, after: lost(), again: cv.pictures - b >= 3}});
""")
    assert out["moving"] > 20 and out["still"] == 0 and "opus" in out["rows"]
    assert out["say"].startswith("No answer from the router since") and "the last ones it gave" in out["say"]
    assert ("nothing came back in 10 seconds" if how == "never" else "refused") in out["say"]
    assert out["after"] is None and out["again"]


@node
def test_a_refused_key_is_not_asked_for_again_and_again(tmp_path):
    out = open_page(tmp_path, """
P.answer = () => Promise.reject(Object.assign(new Error("an admin key is needed"), {status: 401}));
await P.tick(3000); const n = P.calls.length; await P.tick(30000); const quiet = P.calls.length - n, say = lost();
P.answer = answer; await P.press("ask"); await P.tick(100); const back = lost(), m = P.calls.length; await P.tick(4100);
out({quiet, say, back, on: P.calls.length - m});
""")
    assert out["quiet"] == 0 and "an admin key is needed" in out["say"] and out["back"] is None and out["on"] >= 2


@node
def test_only_the_motion_button_is_a_choice_of_motion(tmp_path):
    out = open_page(tmp_path, """
const label = () => P.btn("run").textContent, seen = [label()];
await P.press("mini:log"); P.mq.matches = true; P.mq.fire("change"); seen.push(label(), kept().run === undefined);
await P.press("run"); seen.push(label(), kept().run); P.mq.fire("change"); seen.push(label());
D.unmount(); await D.mount(P.main, P.opts); seen.push(label());
out(seen);
""")
    assert out == ["Pause motion", "Start motion", True, "Pause motion", True, "Pause motion", "Pause motion"]


@node
def test_the_h_key_hides_and_shows_unless_somebody_types_or_switched_it_off(tmp_path):
    out = open_page(tmp_path, """
const bare = () => P.main.querySelector(".dash").classList.contains("bare"), s = [];
P.key("h"); s.push(bare()); P.key("H"); s.push(bare());
await P.press("edit"); P.key("h", P.main.querySelector("#dash-name")); s.push(bare());
await P.press("nokey"); P.key("h"); s.push(bare(), kept().nokey, !P.btn("bare").attrs["aria-keyshortcuts"]);
await P.press("bare"); s.push(bare()); await P.press("bare"); s.push(bare());
out(s);
""")
    assert out == [True, False, False, False, True, True, True, False]


@node
def test_save_undo_delete_and_what_another_browser_did_meanwhile(tmp_path):
    out = open_page(tmp_path, """
const name = v => { P.main.querySelector("#dash-name").value = v; }, r = {};
await P.press("edit"); await P.press("save"); r.empty = P.said.pop();
name("  My   desk "); await P.press("panel:log"); await P.press("save"); r.saved = [P.said.pop(), saved.map(x => x.name), kept().dirty, P.asked];
await P.press("panel:queue"); await P.press("save"); r.again = [P.said.pop()[0], P.asked];
saved[0].at = 999; P.yes = false; await P.press("panel:flow"); await P.press("save"); await P.press("save"); r.other = [P.asked, saved[0].layout.panels.length];
P.yes = true; saved = []; P.main.querySelector("#dash-name").value = "x"; await P.press("undo"); r.said = P.said.length; r.undo = kept().dirty;
await P.press("save"); await P.press("delete:x"); r.gone = [saved.length, kept().name, kept().dirty];
out(r);
""")
    assert out["empty"] == ["Give the layout a name first", True]
    assert out["saved"] == [["Saved as My desk", False], ["My desk"], False, None]
    assert out["again"] == ["Saved as My desk", None]
    assert out["other"] == [2, 12]                 # asked at every Save, never overwritten after a no
    assert out["undo"] is False                    # the list this page read is still the one it knows
    assert out["gone"] == [0, "Everything", True]


@node
def test_a_saved_layout_is_shown_as_the_router_has_it_and_one_that_is_gone_stays_on_screen(tmp_path):
    out = open_page(tmp_path, """
D.unmount(); P.box["fr.dash"] = JSON.stringify({name: "Desk", lay: {panels: [["log", 3, 2]]}, dirty: false});
saved = [{name: "Desk", layout: {panels: [["flow", 12, 6], ["reqs", 6, 3]]}, at: 1}];
const ids = () => P.main.querySelectorAll(".d-pn").map(s => s.dataset.id).join();
await D.mount(P.main, P.opts); const first = ids(); await P.tick(100); const then = ids();
D.unmount(); saved = []; await D.mount(P.main, P.opts); await P.tick(100);
out([first, then, ids(), kept().name, kept().dirty]);
""")
    assert out == ["log", "flow,reqs", "flow,reqs", "Everything", True]


@node
def test_leaving_the_tab_leaves_nothing_behind(tmp_path):
    out = open_page(tmp_path, """
const doc = globalThis.document, count = () => [P.win.listeners(), doc.listeners(), P.mq.listeners(), P.seen.live];
const open = count(); await P.press("gone:menu").catch(() => 0); P.key("h"); const hid = doc.body.classList.contains("dash-bare");
for (let i = 0; i < 5; i++) await D.mount(P.main, P.opts);
await P.tick(100); const again = count(), n = P.calls.length; await P.tick(4000); const polls = P.calls.length - n;
D.unmount(); await P.tick(100); const left = P.calls.length; await P.tick(9000);
out({open, again, polls, end: count(), waiting: P.waiting(), more: P.calls.length - left, hid, bare: doc.body.classList.contains("dash-bare")});
""")
    assert out["open"] == out["again"] and out["polls"] <= 3
    assert out["end"] == [0, 0, 0, 0] and out["more"] == 0 and out["waiting"] == 0
    assert out["hid"] and not out["bare"]


@node
def test_a_panel_is_dragged_only_while_customize_is_open_and_the_page_does_not_jump(tmp_path):
    out = open_page(tmp_path, """
const sec = id => P.main.querySelectorAll(".d-pn").find(s => s.dataset.id === id), ids = () => P.main.querySelectorAll(".d-pn").map(s => s.dataset.id).slice(0, 3).join();
const drag = (a, b) => { sec(a).fire("dragstart", {dataTransfer: {setData() {}}}); sec(b).fire("dragover"); sec(b).fire("drop"); sec(a).fire("dragend"); };
drag("log", "flow"); const shut = ids(); await P.press("edit");
const body = sec("log").lastChild; body.focus(); drag("log", "flow"); const open = ids();
sec("reqs").fire("drop"); out([shut, open, ids(), globalThis.document.activeElement === body]);
""")
    assert out == ["flow,reqs,tps", "log,flow,reqs", "log,flow,reqs", True]


@node
def test_a_hidden_page_asks_nothing_and_asks_at_once_when_it_is_seen_again(tmp_path):
    out = open_page(tmp_path, """
const doc = globalThis.document; doc.hidden = true; await P.tick(2500); const n = P.calls.length; await P.tick(20000); const quiet = P.calls.length - n;
doc.hidden = false; doc.fire("visibilitychange"); await P.tick(50); const seen = P.calls.length - n; await P.tick(4100);
out([quiet, seen, P.calls.length - n]);
""")
    assert out[:2] == [0, 1] and out[2] in (2, 3)


@node
def test_a_late_answer_does_not_replace_a_newer_one(tmp_path):
    out = open_page(tmp_path, """
let slow; P.answer = p => new Promise(ok => { slow = () => ok({...answer("dash"), tps: 5}); }); await P.tick(12500);
const say = lost(); P.answer = p => new Promise(ok => { slow = () => ok({...answer("dash"), tps: 7}); }); await P.press("ask"); const old = slow;
P.answer = () => ({...answer("dash"), tps: 9}); await P.press("ask"); const good = P.text(".d-speed .num"), foc = P.focus(); old(); await P.tick(100);
out([!!say, good, P.text(".d-speed .num"), lost(), foc]);
""")
    assert out == [True, "9", "9", None, "edit"]


@node
def test_the_time_limit_does_not_count_while_the_page_stood_still(tmp_path):
    out = open_page(tmp_path, """
let ok; P.answer = p => new Promise(r => { ok = r; }); await P.tick(2100);
const real = Date.now, t = real(); Date.now = () => real() + 60000; await P.tick(10100); const a = lost(); ok(answer("dash")); await P.tick(50);
out([a, lost()]);
""")
    assert out == [None, None]


@node
def test_a_box_of_the_map_keeps_the_focus_and_its_route(tmp_path):
    out = open_page(tmp_path, """
await P.press("sel:model|opus"); const a = [P.focus(), P.text(".d-picked")];
P.answer = (p, o) => { const x = answer(p, o); if (p === "dash") x.map.nodes[2].live = 4; return x; }; await P.tick(2500);
out([...a, P.focus(), P.btn("sel:model|opus").attrs["aria-pressed"], P.btn("sel:tool|search").classes.has("off"), P.text(".d-picked"),
     P.btn("sel:client|kilo").classes.has("off")]);
""")
    assert out[0] == out[2] == "sel:model|opus" and out[3] == "true"
    assert out[4] is True and out[6] is False       # a tool is not on the way to a model, the client is
    assert "1 running now" in out[1] and "4 running now" in out[5]


@node
def test_layouts_that_could_not_be_read_are_asked_for_again_and_said_once(tmp_path):
    out = open_page(tmp_path, """
D.unmount(); P.box["fr.dash"] = JSON.stringify({name: "Desk", lay: {panels: [["log", 3, 2]]}, dirty: true});
P.answer = (p, o) => p === "dash" ? answer(p, o) : Promise.reject(new Error("busy")); await D.mount(P.main, P.opts); await P.tick(50000);
const said = P.said.map(x => x[0]); await P.press("edit"); await P.press("undo"); const undo = P.said.pop()[0], keep = kept().dirty;
P.answer = answer; saved = [{name: "Desk", layout: {panels: [["flow", 12, 6]]}, at: 1}]; await P.tick(24000); await P.press("undo");
out([said, undo, keep, kept().lay.panels.length, kept().dirty]);
""")
    assert out[0] == ["The saved layouts could not be read: busy"]
    assert out[1].startswith("The saved layouts were not read yet") and out[2] is True
    assert out[3:] == [1, False]


@node
def test_a_failed_source_of_the_map_is_said_on_the_map(tmp_path):
    empty = {**DATA, "day": None, "map": {"nodes": [], "edges": [], "more": {}}, "sources": {"day": {"at": None, "error": "OSError: <x>"},
             "engines": {"at": 900, "error": "refused"}, "disk": {"at": 900}}}
    out = open_page(tmp_path, "out([P.text('.d-map .d-err'), P.text('.d-map .d-none'), P.text('.p-memory .d-pb')]);", empty)
    assert out[0] == "Could not be read: OSError: <x>" and out[1] is None and "refused" in out[2]


# ------------------------------------------------------------------- the page in the admin UI

def test_the_page_is_a_tab_and_loads_its_files(client):
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert '"Dashboard":      tabDashboard' in html and '["Dashboard",   ["Dashboard"]]' in html
    assert html.index("/ui/dash.js") < html.index("\n<script>\n")
    assert "Dash.unmount()" in html
    for path, kind in (("/ui/dash.js", "javascript"), ("/ui/dash.css", "text/css")):
        r = client.get(path)
        assert r.status_code == 200 and kind in r.headers["content-type"]
        assert "http://" not in r.text and "https://" not in r.text      # it asks the internet for nothing
        assert "@import" not in r.text and "url(" not in r.text


def test_the_colours_are_readable_in_both_themes():
    """Text, and the three colours of the map as lines, on the panels they stand on."""
    css, forge = ((STATIC / n).read_text(encoding="utf-8") for n in ("dash.css", "forge.css"))

    def lum(c):
        v = [int(c[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        v = [x / 12.92 if x <= .03928 else ((x + .055) / 1.055) ** 2.4 for x in v]
        return .2126 * v[0] + .7152 * v[1] + .0722 * v[2]

    def ratio(a, b):
        x, y = sorted((lum(a), lum(b)), reverse=True)
        return (x + .05) / (y + .05)
    dark_f, light_f = forge.split(':root[data-theme="light"]', 1)
    dark_d, light_d = css.split(':root[data-theme="light"]', 1)
    for f, d in ((dark_f, dark_d), (light_f, light_d)):
        v = dict(re.findall(r"(--[\w-]+):\s*(#[0-9a-fA-F]{6})", f.split("}")[0] if f is light_f else f))
        w = dict(re.findall(r"(--d-[\w]+):\s*(#[0-9a-fA-F]{6})", d.split("}")[0] if d is light_d else d.split("}")[0]))
        for text in (v["--fg"], v["--fg-2"], w["--d-bad"]):
            assert ratio(text, v["--panel"]) >= 4.5
        for line in ("--d-m", "--d-t", "--d-r"):
            assert ratio(w[line], v["--panel"]) >= 3


# ------------------------------------------------------------------- what the router keeps

GOOD = {"panels": [["flow", 12, 7], ["log", 3, 2]], "mini": ["log"], "gone": ["title"], "off": ["t", "model:opus"],
        "compact": True, "wall": False}


def test_a_layout_is_saved_shared_replaced_and_deleted(client):
    url = "/admin/api/dash/layouts"
    assert client.get(url).json() == {"layouts": [], "max": 30}
    r = client.post(url, json={"name": "  Wall   by the door ", "layout": GOOD})
    assert r.status_code == 200
    x = client.get(url).json()["layouts"]
    assert [i["name"] for i in x] == ["Wall by the door"]
    assert x[0]["layout"] == {**GOOD, "off": ["model:opus", "t"]}
    other = {**GOOD, "mini": []}
    assert client.post(url, json={"name": "wall by the door", "layout": other}).status_code == 409
    assert client.post(url, json={"name": "wall by the door", "layout": other, "replace": True}).status_code == 200
    x = client.get(url).json()["layouts"]
    assert len(x) == 1 and x[0]["name"] == "wall by the door" and x[0]["layout"]["mini"] == []
    assert client.post(url + "/delete", json={"name": "nobody"}).status_code == 404
    assert client.post(url + "/delete", json={"name": "wall by the door"}).json()["layouts"] == []


@pytest.mark.parametrize("change", [
    {"panels": [["nope", 3, 2]]}, {"panels": [["flow", 3, 2], ["flow", 3, 2]]}, {"panels": [["flow", 2, 2]]},
    {"panels": [["flow", 13, 2]]}, {"panels": [["flow", 3, 0]]}, {"panels": [["flow", 3.5, 2]]}, {"panels": [["flow", True, 2]]},
    {"panels": [["flow", 3]]}, {"panels": "flow"}, {"panels": None}, {"mini": ["x"]}, {"mini": "log"}, {"gone": ["edit"]},
    {"gone": [["title"]]}, {"off": ["<b>"]}, {"off": ["model:" + "x" * 200]}, {"off": ["t"] * 61}, {"off": [3]},
    {"html": "<b>"}])
def test_a_layout_holds_known_names_and_sizes_only(client, change):
    with pytest.raises(BadLayout):
        clean_layout({**GOOD, **change})
    r = client.post("/admin/api/dash/layouts", json={"name": "x", "layout": {**GOOD, **change}})
    assert r.status_code == 400 and r.json()["error"]


@pytest.mark.parametrize("name", ["", "   ", "x" * 41, "a\x00b", "a\u202eb", None, 5, ["a"], "everything", "Wall  Screen"])
def test_a_layouts_name_is_a_short_readable_one(client, name):
    assert client.post("/admin/api/dash/layouts", json={"name": name, "layout": GOOD}).status_code == 400


def test_thirty_layouts_are_kept_and_no_more_and_none_is_large(client):
    url = "/admin/api/dash/layouts"
    for i in range(30):
        assert client.post(url, json={"name": f"n{i}", "layout": GOOD}).status_code == 200
    r = client.post(url, json={"name": "one more", "layout": GOOD})
    assert r.status_code == 409 and "delete one" in r.json()["error"]
    assert client.post(url, json={"name": "n3", "layout": GOOD, "replace": True}).status_code == 200
    assert client.post(url, content=b"[" + b"1," * 9000 + b"1]").status_code == 400
    for raw in (b"no json", b"[]", b'"x"', b"", b"[" * 15000, b'{"a":' * 3000, b'{"name": "x", "layout": {"\\ud800": 1}}', b'{"\\ud800": 1}'):
        assert client.post(url, content=raw).status_code == 400
        assert client.post(url + "/delete", content=raw).status_code in (400, 404)


def test_a_store_that_cannot_be_read_or_is_newer_breaks_nothing(client):
    db = client.app.state.services.db
    db.kv_set(store.LAYOUTS_KEY, "[1]")
    assert store.layouts(db) == [] and db.kv_get(store.LAYOUTS_KEY + "_unread") == "[1]"
    db.kv_set(store.LAYOUTS_KEY, "{broken")
    assert client.get("/admin/api/dash/layouts").json()["layouts"] == []
    client.post("/admin/api/dash/layouts", json={"name": "Mine", "layout": GOOD})
    assert db.kv_get(store.LAYOUTS_KEY + "_unread") == "{broken"      # a save does not wipe it out
    db.kv_set(store.LAYOUTS_KEY, json.dumps({"New": {"layout": {**GOOD, "hologram": True}}, "Old": {"layout": GOOD}, "x": 3}))
    assert [x["name"] for x in client.get("/admin/api/dash/layouts").json()["layouts"]] == ["Old"]
    client.post("/admin/api/dash/layouts", json={"name": "Mine", "layout": GOOD})
    assert "New" in json.loads(db.kv_get(store.LAYOUTS_KEY))        # a newer release finds its own again
    db.kv_set(store.SETTINGS_KEY, json.dumps({"first_page": "Hologram"}))
    assert client.get("/admin/api/dash/settings").json()["first_page"] == "Overview"


def test_the_first_page_is_the_overview_until_somebody_changes_it(client):
    url = "/admin/api/dash/settings"
    assert client.get(url).json()["first_page"] == "Overview"
    assert client.post(url, json={"first_page": "Pool"}).status_code == 400
    assert client.post(url, json={"last_page": "Dashboard"}).status_code == 400
    assert client.post(url, json={"first_page": "Dashboard"}).json()["first_page"] == "Dashboard"
    assert client.get(url).json()["first_page"] == "Dashboard"
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert 'api("dash/settings")' in html and "firstPage().then(render)" in html


@node
def test_the_page_offers_every_first_page_the_router_takes(tmp_path):
    out = run(tmp_path, "out(does(D.customHtml(D.state({edit: true}), [], d, {first_page: 'Dashboard'})).filter(x => x.startsWith('first:')));")
    assert out == ["first:" + p for p in store.FIRST_PAGES]


def test_the_addresses_are_for_admins(app):
    from foundry_router.route_classes import classify
    for p in ("/admin/api/dash/layouts", "/admin/api/dash/layouts/delete", "/admin/api/dash/settings"):
        assert classify(p) == "admin"
    assert classify("/ui/dash.js") == classify("/ui/dash.css") == "open"


# ------------------------------------------------------------------- with users on

PW, KEY, CHAT = "correct horse battery", "fnd_admin_key_123456", "fnd_chat_key_1234567"


@pytest.fixture()
def users(app):
    """The router with users on, an admin and a child: (a client, sign in as, the header for writes)."""
    from fastapi.testclient import TestClient

    from foundry_router import users as U
    from foundry_router.client_keys import hash_key

    async def peer(scope, receive, send):                    # the app sees an address of the LAN
        await app({**scope, "client": ("192.168.0.20", 50123)} if scope["type"] == "http" else scope, receive, send)
    app.state.services.config_store.save(lambda raw: raw.update(clients=[
        {"name": "ops", "key_hash": hash_key(KEY), "scopes": ["admin"]},
        {"name": "chat", "key_hash": hash_key(CHAT), "scopes": ["inference"]}]))
    with TestClient(peer, base_url="https://testserver") as c:
        h = {"Authorization": "Bearer " + KEY}
        for name, role in (("mother", "admin"), ("child", "user")):
            assert c.post("/admin/api/users", json={"name": name, "role": role, "password": PW}).status_code == 200
        assert c.post("/admin/api/config/users_auth", json={"enabled": True, "allow_http_login": True}, headers=h).status_code == 200

        def sign_in(name):
            c.cookies.clear()
            assert c.post("/auth/login", json={"username": name, "password": PW}).status_code == 200
            return {"X-Foundry-CSRF": c.cookies.get(U.HOST_PREFIX + U.CSRF_COOKIE) or c.cookies.get(U.CSRF_COOKIE)}
        yield c, sign_in


def test_with_users_on_only_an_admin_keeps_layouts_and_settings(users):
    c, sign_in = users
    urls = {"/admin/api/dash/layouts": {"name": "Desk", "layout": GOOD}, "/admin/api/dash/settings": {"first_page": "Dashboard"},
            "/admin/api/dash/layouts/delete": {"name": "Desk"}}
    for url, body in urls.items():
        assert c.post(url, json=body).status_code == 401
    child = sign_in("child")
    for url, body in urls.items():
        assert c.post(url, json=body, headers=child).status_code == 403
    assert c.get("/admin/api/dash/layouts").status_code == 403
    mother = sign_in("mother")
    for url, body in urls.items():
        assert c.post(url, json=body).status_code == 403                 # a write needs the page's own header
        assert c.post(url, json=body, headers=mother).status_code == 200
    assert c.get("/admin/api/dash/layouts").json()["layouts"] == []
