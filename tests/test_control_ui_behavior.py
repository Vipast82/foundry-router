"""Behavior of the control-center page's own logic, run in node against the
real inline script (functions sliced out of control.html, browser APIs
stubbed): layout/preference persistence and migration, following the active
coordinator session without moving a pinned history view, notification
permission states (no claimed delivery without permission), and the proactive
lanes panel (hostile text escaped, unavailable metrics say N/A, not-inspected
results flagged, quota defer reasons shown)."""

import json
import re
import shutil
import subprocess

import pytest

from tests.test_control_ui import _script

pytestmark = pytest.mark.skipif(not shutil.which("node"), reason="node not installed")

PRELUDE = """
const ESC_MAP = {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"};
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ESC_MAP[c]);
const clamp = (v, a, b) => Math.max(a, Math.min(b, v));
"""


def run_js(tmp_path, body: str):
    f = tmp_path / "t.js"
    f.write_text(PRELUDE + body, encoding="utf-8")
    r = subprocess.run(["node", str(f)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[:3000]
    return json.loads(r.stdout.strip().splitlines()[-1])


def between(src: str, start: str, end: str) -> str:
    i = src.index(start)
    return src[i:src.index(end, i)]


def test_layout_and_preferences_persist_and_migrate(tmp_path):
    s = _script()
    block = between(s, "const PREF_KEY", "function loadPrefs")
    out = run_js(tmp_path, block + """
const stored = {v: 2, fontSize: 15, sidebar: {order: ["helpers", "identity", "gone"], hidden: ["mcp"], collapsed: []},
                layout: {presets: {landscape: {inspectorW: 512, inspectorPos: "bottom", graphH: 99, helperW: 600, helpers: 2}}},
                showLanes: false};
const m = migratePrefs(JSON.parse(JSON.stringify(stored)));
const bad = migratePrefs("garbage");
console.log(JSON.stringify({font: m.fontSize, order: m.sidebar.order, hidden: m.sidebar.hidden,
  land: m.layout.presets.landscape, portrait: m.layout.presets.portrait.inspectorW,
  lanes: m.showLanes, v: m.v, badOrder: bad.sidebar.order.length, badLanes: bad.showLanes}));
""")
    assert out["font"] == 15 and out["land"]["inspectorW"] == 512 and out["land"]["graphH"] == 99
    assert out["order"][:2] == ["helpers", "identity"] and "gone" not in out["order"]
    assert "lanes" in out["order"] and out["hidden"] == ["mcp"]          # new section appended
    assert out["lanes"] is False and out["badLanes"] is True              # user choice kept
    # PREF_VERSION 3 (v0.122): saved v2 orders get the sprint sections right after Identity
    # PREF_VERSION 4 (v0.123): Lead recovery follows the sprint sections
    assert out["portrait"] == 330 and out["v"] == 4 and out["badOrder"] >= 23
    # v0.181.384: "Checks agreed before the build" follows the sprint sections, before Lead recovery
    assert out["order"][2:11] == ["readiness", "checklist", "decisions", "budgets", "evidence",
                                  "recovered", "findings", "checks", "lead"]


def test_following_the_coordinator_never_moves_a_pinned_view(tmp_path):
    s = _script()
    fn = between(s, "function applyFollow()", "/* ======")
    out = run_js(tmp_path, """
let POPOUT = ""; const P = {followCoordinator: true}; const opened = [];
const main = {id: "main", sid: "ses_old", pinned: false};
const paneById = () => main; const tdata = t => (t && t.data) || {};
let task = {data: {session_id: "ses_new"}};
const curTask = () => task; const renderPaneHead = () => {};
const openInPane = (p, sid, o) => { opened.push([sid, o.follow]); p.sid = sid; };
""" + fn + """
applyFollow();                                   // session changed: follow it
main.pinned = true; task = {data: {session_id: "ses_third"}};
applyFollow();                                   // a pinned history view is never moved
main.pinned = false; P.followCoordinator = false; applyFollow();
P.followCoordinator = true; POPOUT = "pane"; applyFollow();
console.log(JSON.stringify({opened, sid: main.sid}));
""")
    assert out["opened"] == [["ses_new", True]] and out["sid"] == "ses_new"


@pytest.mark.parametrize("perm,expect", [("denied", []), ("default", []),
                                         ("granted", [["a1", "notification", "shown"]]),
                                         ("throws", [["a1", "notification", "failed"]])])
def test_notifications_need_permission_and_report_honestly(tmp_path, perm, expect):
    s = _script()
    fn = between(s, "function notifyOS(a)", "function renderSoundBtn")
    out = run_js(tmp_path, f"""
const reports = []; const report = (id, ch, res) => reports.push([id, ch, res]);
const P = {{notify: {{enabled: true, critical: true, high: true, completion: false, stale: true}}}};
class Notification {{ constructor() {{ if ("{perm}" === "throws") throw new Error("blocked"); }} }}
Notification.permission = "{perm}" === "throws" ? "granted" : "{perm}";
const window = {{Notification}};
""" + fn + """
notifyOS({alert_id: "a1", title: "Question", detail: "x", kind: "question", severity: "critical"});
notifyOS({alert_id: "a2", title: "Done", kind: "completion", severity: "info"});   // class muted
console.log(JSON.stringify(reports));
""")
    assert out == expect


def test_lanes_panel_escapes_and_is_honest_about_missing_data(tmp_path):
    s = _script()
    method = between(s, "  lanes(s) {\n    if (!P.showLanes)", "  sessions(s) {")
    out = run_js(tmp_path, """
const P = {showLanes: true}; const nowS = () => 1000; let loads = 0;
const loadLanes = () => { loads++; };
const NA = why => `<span class="dim" title="${esc(why || "")}">N/A</span>`;
const kv = rows => rows.filter(Boolean).map(([k, v]) => `<div>${esc(k)}</div><div>${v}</div>`).join("");
const relAge = s => Math.round(s) + "s"; const tsText = t => t ? "T" + t : "";
const lanesKey = (p, t) => String(p || "") + "|" + String(t || "");
const S = {project: "proj", task: "T2", lanesKey: "proj|T2", openDiffs: new Set(["hu-2"]), lanesAt: 999, lanes: {state: {enabled: true, paused: false, lanes: {visual: true}},
  artifacts: [{artifact_id: "art 1", rel_path: "docs/evidence/T2/m.png", generation: 2, width: 6, height: 4,
               sha256: "abcdef0123456789abcdef", revision: "1234567890abcdef", status: "current", valid: "ok", has_thumb: 1}],
  units: [
   {unit_id: "hu-1", lane: "visual", status: "done", feedback: "rejected", persona: "V", backend: "vision",
    artifact_id: "art 1", reason: "served by qwen-text, which is not one of the vision-validated routes",
    envelope: {not_inspected: true, summary: "<script>alert(1)</script>", findings: []}, created_ts: 1},
   {unit_id: "hu-2", lane: "failure_triage", status: "deferred", reason: "meridian: DEFER — Weekly 72.0% used",
    envelope: {findings: [{severity: "high", confidence: 0.9, observed: "<img src=x onerror=alert(1)>",
                           hypothesis: "h", paths: ["src/a.luau"]}],
               patch: "--- a/src/a.luau\\n+++ b/src/a.luau\\n@@ -1 +1 @@\\n-x\\n+<b>y</b>\\n",
               checks: {drift: {"src/a.luau": "changed"}}}, created_ts: 2}]}};
const R = {
""" + method + """
};
const html = R.lanes(null);
console.log(JSON.stringify({html, loads}));
""")
    h = out["html"]
    assert "<script>" not in h and "&lt;script&gt;" in h
    assert "<img src=x" not in h and "&lt;img" in h and "&lt;b&gt;y&lt;/b&gt;" in h
    assert "Not inspected" in h and "vision-validated" in h
    assert "Weekly 72.0% used" in h and "rebase needed" in h
    assert ">N/A<" in h                                       # turnaround/tokens unavailable
    assert "/control/api/artifacts/art%201/thumbnail" in h   # id URL-encoded
    assert "Pause proactive lanes" in h and out["loads"] == 0
    assert '<details data-diff="hu-2" open>' in h                 # an opened diff stays open


# ------------------------------------------------------------------ graph fit, placement, floats

def _graph_js(tmp_path, body):
    s = _script()
    return run_js(tmp_path, between(s, "/*glayout-start*/", "/*glayout-end*/") + body)


def _nodes(n_sessions=10):
    nodes = [{"id": "coordinator", "kind": "coordinator"}]
    nodes += [{"id": f"s{i}", "kind": "session"} for i in range(n_sessions)]
    nodes += [{"id": f"p{i}", "kind": "persona"} for i in range(4)]
    nodes += [{"id": f"b{i}", "kind": "backend"} for i in range(3)]
    nodes += [{"id": f"m{i}", "kind": "model"} for i in range(3)]
    return nodes


def test_graph_fits_a_wide_short_band_without_shrinking_labels(tmp_path):
    """Victor's case: a ~2000x170 strip. The old layout shrank a 970-wide,
    ~400-tall drawing to fit 170 px (text ~5 px). Now long columns split into
    sub-columns across the width and the scale never drops below readable."""
    out = _graph_js(tmp_path, f"""
const r = graphLayout({json.dumps(_nodes(10))}, 2000, 170, false, null);
const ys = Object.values(r.pos).map(p => p.y), xs = Object.values(r.pos).map(p => p.x);
console.log(JSON.stringify({{scale: r.scale, fits: r.fits, W: r.W, H: r.H, maxY: Math.max(...ys), maxX: Math.max(...xs)}}));
""")
    assert out["scale"] >= 0.95 and out["fits"]                    # readable AND inside the box
    assert out["H"] * out["scale"] <= 170 and out["W"] * out["scale"] <= 2000
    assert out["maxX"] > 1000                                       # spread across the width


def test_graph_never_shrinks_below_readable_and_scrolls_instead(tmp_path):
    out = _graph_js(tmp_path, f"""
const r = graphLayout({json.dumps(_nodes(80))}, 400, 120, false, null);
const z = graphLayout({json.dumps(_nodes(3))}, 900, 400, false, 0.1);
const big = graphLayout({json.dumps(_nodes(3))}, 900, 400, false, 9);
console.log(JSON.stringify({{scale: r.scale, fits: r.fits, zoomMin: z.scale, zoomMax: big.scale}}));
""")
    assert out["scale"] == 0.95 and out["fits"] is False            # floor holds; the box scrolls
    assert out["zoomMin"] == 0.95 and out["zoomMax"] == 3           # zoom is clamped both ways


def test_tall_box_uses_the_vertical_arrangement(tmp_path):
    out = _graph_js(tmp_path, f"""
const r = graphLayout({json.dumps(_nodes(6))}, 420, 1200, true, null);
console.log(JSON.stringify({{fits: r.fits, scale: r.scale, W: r.W}}));
""")
    assert out["fits"] and out["scale"] >= 0.95 and out["W"] <= 420 / 0.95


def test_floating_cards_stay_on_screen_and_usable(tmp_path):
    s = _script()
    out = run_js(tmp_path, between(s, "/*floats-start*/", "/*floats-end*/") + """
console.log(JSON.stringify({
  off: clampFloat({x: 5000, y: -300, w: 500, h: 300}, 1280, 720),
  tiny: clampFloat({x: 10, y: 10, w: 20, h: 10}, 1280, 720),
  huge: clampFloat({x: 0, y: 0, w: 9999, h: 9999}, 800, 600),
  dflt: clampFloat(undefined, 1280, 720),
  clean: sanitizeFloats({"graph": {x: 1.4, y: "bad", w: 300, h: 200}, "sec:lanes": {x: 1}, "evil<x>": {x: 1}, "sec:": {}}),
}));
""")
    assert out["off"] == {"x": 772, "y": 8, "w": 500, "h": 300}
    assert out["tiny"]["w"] == 240 and out["tiny"]["h"] == 140
    assert out["huge"] == {"x": 8, "y": 8, "w": 784, "h": 584}
    assert out["dflt"]["x"] + out["dflt"]["w"] <= 1280 - 8
    assert set(out["clean"]) == {"graph", "sec:lanes"} and out["clean"]["graph"]["x"] == 1
    assert "y" not in out["clean"]["graph"] or out["clean"]["graph"].get("y") is None


def test_graph_placement_and_floats_persist_per_preset(tmp_path):
    s = _script()
    block = between(s, "const PREF_KEY", "function loadPrefs")     # includes the floats helpers
    out = run_js(tmp_path, block + """
const stored = {v: 2, layout: {preset: "landscape", presets: {
  landscape: {inspectorW: 400, graphPos: "float", floats: {graph: {x: 100, y: 90, w: 700, h: 300},
                                                           "sec:lanes": {x: 20, y: 30, w: 400, h: 500}}},
  portrait: {graphPos: "nonsense"}}}};
const m = migratePrefs(JSON.parse(JSON.stringify(stored)));
const fresh = migratePrefs(null);
const old = migratePrefs({v: 2, layout: {presets: {landscape: {inspectorW: 390, graphH: 150}}}});
console.log(JSON.stringify({land: m.layout.presets.landscape, port: m.layout.presets.portrait,
  freshLand: fresh.layout.presets.landscape.graphPos, freshPort: fresh.layout.presets.portrait.graphPos,
  oldLand: old.layout.presets.landscape}));
""")
    land = out["land"]
    assert land["graphPos"] == "float" and land["inspectorW"] == 400
    assert land["floats"]["graph"] == {"x": 100, "y": 90, "w": 700, "h": 300}
    assert land["floats"]["sec:lanes"]["h"] == 500
    assert out["port"]["graphPos"] == "bottom" and out["port"]["floats"] == {}   # bad value -> default
    assert out["freshLand"] == "side" and out["freshPort"] == "bottom"
    assert out["oldLand"]["graphH"] == 150 and out["oldLand"]["floats"] == {}    # older prefs migrate


def test_graph_popout_and_float_controls_exist():
    s = _script()
    assert 'popout({popout: "graph"' in s and 'POPOUT === "graph"' in s
    assert 'id="g-pos"' in s and 'data-float="1"' in s and "function dockFloat" in s
    assert 'head.onkeydown' in s and 'e.altKey' in s                     # keyboard move/resize
    assert "body.narrow-ui #floatLayer { display:none; }" in PAGE_TEXT()


def PAGE_TEXT():
    from tests.test_control_ui import PAGE
    return PAGE.read_text(encoding="utf-8")


def test_popped_out_cards_leave_the_main_view_and_come_back(tmp_path):
    """A section/graph open in its own window is left out of the main page;
    when that window says it closed (or stops announcing itself for ~75 s) it returns."""
    s = _script()
    out = run_js(tmp_path, between(s, "/*popped-start*/", "/*popped-end*/") + """
const m = new Map([["w1", {id: "sec:lanes", project: "A", seen: 1000}], ["w2", {id: "graph", project: "A", seen: 70000}]]);
const changed = prunePopped(m, 77000);
console.log(JSON.stringify({ids: [popId("section:lanes"), popId("graph"), popId("pane"), popId(""),
  popId("pane", "ses_1")],
  changed, left: [...m.keys()], again: prunePopped(m, 77100), ttl: POP_TTL_MS}));
""")
    assert out["ids"] == ["sec:lanes", "graph", "", "", "pane:ses_1"]    # panes too (by session)
    assert out["changed"] is True and out["left"] == ["w2"] and out["again"] is False
    assert out["ttl"] >= 60000      # a minimized window's throttled (~1/min) timer can't flap it
    assert 'isPopped("graph")' in s and "data-showhere" in s and '"fr.cc.popouts"' in s
    assert 'addEventListener("pagehide"' in s
    assert 'isPopped("pane:" + p.sid)' in s and "function poppedPlaceholder" in s


def test_active_only_keeps_running_agents_and_their_whole_path(tmp_path):
    g = {"nodes": [{"id": i, "kind": k} for i, k in (
            ("coordinator", "coordinator"), ("s:busy", "session"), ("s:old", "session"),
            ("s:child", "session"), ("p:Local", "persona"), ("b:strata", "backend"),
            ("m:qwen", "model"), ("p:Old", "persona"), ("mcp:Roblox", "mcp"))],
         "edges": [
            {"from": "coordinator", "to": "s:busy", "kind": "lifecycle", "state": "active"},
            {"from": "coordinator", "to": "s:old", "kind": "lifecycle", "state": "completed"},
            {"from": "s:busy", "to": "s:child", "kind": "delegation", "state": "completed"},
            {"from": "s:child", "to": "p:Local", "kind": "inference", "state": "active"},
            {"from": "p:Local", "to": "b:strata", "kind": "inference", "state": "active"},
            {"from": "b:strata", "to": "m:qwen", "kind": "inference", "state": "active"},
            {"from": "s:old", "to": "p:Old", "kind": "inference", "state": "completed"},
            {"from": "s:busy", "to": "mcp:Roblox", "kind": "tool", "state": "completed"}]}
    s = _script()
    out = run_js(tmp_path, between(s, "/*glayout-start*/", "/*glayout-end*/") + f"""
const a = activeSubgraph({json.dumps(g)});
const none = activeSubgraph({{nodes: [{{id: "x", kind: "session"}}], edges: [{{from: "coordinator", to: "x", kind: "lifecycle", state: "completed"}}]}});
console.log(JSON.stringify({{nodes: a.nodes.map(n => n.id).sort(), edges: a.edges.length, none: none.nodes.length}}));
""")
    # the running child's chain reads end to end; finished work and idle tools are gone
    assert out["nodes"] == sorted(["coordinator", "s:busy", "s:child", "p:Local", "b:strata",
                                   "m:qwen"])
    assert out["edges"] == 5 and out["none"] == 0
    assert 'id="g-active"' in s and "graphActiveOnly" in s


def test_popouts_are_scoped_by_project_and_counted_per_window(tmp_path):
    """Popping section X in project A leaves a tab showing project B alone; with
    two windows of the same card, closing one keeps it out of the main page."""
    s = _script()
    out = run_js(tmp_path, between(s, "/*popped-start*/", "/*popped-end*/") + """
const m = new Map([["w1", {id: "sec:lanes", project: "A", seen: 1}], ["w2", {id: "sec:lanes", project: "A", seen: 1}]]);
const inA = poppedHas(m, "sec:lanes", "A"), inB = poppedHas(m, "sec:lanes", "B");
m.delete("w1");                                    // one of the two windows closed
const stillA = poppedHas(m, "sec:lanes", "A");
m.delete("w2");
console.log(JSON.stringify({inA, inB, stillA, gone: poppedHas(m, "sec:lanes", "A")}));
""")
    assert out == {"inA": True, "inB": False, "stillA": True, "gone": False}
    # the messages carry project + a per-window token; main page keys by token
    assert "token, project:" in s and "S.popped.set(tok," in s and "poptoken" in s


def test_lanes_follow_the_selection_and_route_the_project_wide_action(tmp_path):
    s = _script()
    block = between(s, "/*lanes-load-start*/", "/*lanes-load-end*/")
    out = run_js(tmp_path, """
const S = {project: "A", task: "T1"}; const nowS = () => 5; let rendered = 0;
const scheduleInspector = () => { rendered++; };
let resolveApi; const api = url => new Promise(r => { resolveApi = () => r({url}); });
""" + block + """
(async () => {
  const p = loadLanes();
  S.project = "B"; S.task = "T9";                  // selection changed while the request was in flight
  resolveApi(); await p;
  const stale = S.lanes === undefined && rendered === 0;
  const q = loadLanes(); resolveApi(); await q;
  const tasks = new Map([["A/T1", {project_id: "A", task_id: "T1", received_ts: 1}],
                         ["A/T2", {project_id: "A", task_id: "T2", received_ts: 5}],
                         ["B/T9", {project_id: "B", task_id: "T9", received_ts: 9}]]);
  console.log(JSON.stringify({stale, key: S.lanesKey, url: S.lanes.url,
    pick: lanesActionTask("A", "", tasks), keep: lanesActionTask("A", "T1", tasks), none: lanesActionTask("Z", "", tasks)}));
})();
""")
    assert out["stale"] is True                     # the old project's reply was dropped
    assert out["key"] == "B|T9" and "project=B" in out["url"] and "task=T9" in out["url"]
    assert out["pick"] == "T2" and out["keep"] == "T1" and out["none"] == ""
    assert "S.lanes = null; S.lanesAt = 0; S.lanesKey = \"\"" in s      # reset on selection change
    assert "task_id: tid, expected: {}" in s


def test_open_links_do_not_jump_and_narrow_layout_respects_popped_panes():
    s = _script()
    fn = between(s, "function wireOpenButtons(root)", "function tokRows")
    assert "ev.preventDefault(); openBeside(b.dataset.open)" in fn
    assert "tpPopped ? poppedPlaceholder() : tp.el" in s
    assert 'details[data-diff]' in s and '"toggle"' in s


def test_graph_redraw_keeps_focus_and_never_interrupts_a_drag(tmp_path):
    s = _script()
    out = run_js(tmp_path, between(s, "/*glayout-start*/", "/*glayout-end*/") + """
const e = {from: "s:a", to: "p:b", kind: "inference", label: ""};
console.log(JSON.stringify({n: graphFocusKey({node: "s:a"}), e: graphFocusKey({edge: "3", ekey: edgeKey(e)}),
  none: graphFocusKey({}), ek: edgeKey(e)}));
""")
    assert out["n"] == "n:s:a" and out["e"] == "e:" + out["ek"] and out["none"] == ""
    fn = between(s, "function renderGraph()", "function graphZoom")
    assert "if (S.graphDragging) { S.graphRenderPending = true; return; }" in fn
    assert "restoreFocus();" in fn and 'data-ekey="${esc(edgeKey(e))}"' in fn


def test_active_only_keeps_queued_and_deferred_lane_work(tmp_path):
    g = {"nodes": [{"id": i, "kind": k} for i, k in (
            ("coordinator", "coordinator"), ("s:main", "session"), ("u:1", "lane_unit"),
            ("u:2", "lane_unit"), ("u:3", "lane_unit"), ("u:old", "lane_unit"), ("p:x", "persona"))],
         "edges": [
            {"from": "coordinator", "to": "s:main", "kind": "lifecycle", "state": "completed"},
            {"from": "s:main", "to": "u:1", "kind": "lineage", "state": "queued"},
            {"from": "s:main", "to": "u:2", "kind": "lineage", "state": "deferred"},
            {"from": "s:main", "to": "u:3", "kind": "lineage", "state": "waiting"},
            {"from": "s:main", "to": "u:old", "kind": "lineage", "state": "completed"},
            {"from": "s:main", "to": "p:x", "kind": "inference", "state": "waiting"}]}
    s = _script()
    out = run_js(tmp_path, between(s, "/*glayout-start*/", "/*glayout-end*/") + f"""
const a = activeSubgraph({json.dumps(g)});
console.log(JSON.stringify({{nodes: a.nodes.map(n => n.id).sort()}}));
""")
    assert out["nodes"] == sorted(["coordinator", "s:main", "u:1", "u:2", "u:3"])
    assert "queued, waiting or deferred lane work" in s


# ------------------------------------------------------------------ verification panel honesty

def _verification_html(tmp_path, task: dict) -> str:
    s = _script()
    method = between(s, "  verification(s) {\n", "  capabilities(s) {")
    out = run_js(tmp_path, """
const S = {tasks: new Map()}; const taskKey = (p, t) => p + "/" + t;
const tdata = t => (t && t.data) || {};
const short = (s, n = 10) => s ? String(s).slice(0, n) : "";
const NA = why => `<span class="dim">N/A</span>`;
const kv = rows => rows.filter(Boolean).map(([k, v]) => `<div>${esc(k)}</div><div>${v}</div>`).join("");
const fullTs = ts => ts ? "TS" + ts : ""; const approvalCard = () => "";
const stateCls = st => ""; let TASK = """ + json.dumps(task) + """;
const curTask = () => TASK;
""" + between(s, "/*build-start*/", "/*build-end*/") + """
""" + between(s, "/*repo-links-start*/", "/*repo-links-end*/") + """
const R = {
""" + method + """
};
// ASCII-only stdout: node writes UTF-8, the test reads with the locale codec
console.log(JSON.stringify({html: R.verification(null)}).replace(/[^\x00-\x7f]/g,
  c => String.fromCharCode(92) + "u" + c.charCodeAt(0).toString(16).padStart(4, "0")));
""")
    return out["html"]


def test_verification_panel_labels_previous_run_and_older_revision(tmp_path):
    h = _verification_html(tmp_path, {
        "project_id": "proj", "task_id": "T-1", "state": "IMPLEMENTING",
        "data": {"attempt": 2, "limits": {"max_attempts": 3}, "head_sha": "b" * 40,
                 "workspace_head": "c" * 40, "reviewed_sha": "9" * 40,
                 "verification": [{"check_name": "<b>unit</b>", "result": "PASS", "required": 1,
                                   "evidence": "<img src=x onerror=alert(1)>"}],
                 "reviews": [{"reviewed_sha": "9" * 40, "verdict": "CHANGES_REQUIRED", "valid": 1,
                              "persona": "<script>x</script>", "ts": 900}]},
        "verification_view": {
            "current_sha": "c" * 40, "current_source": "workspace HEAD", "previous_run": True,
            "checks": {"revision": "a" * 40, "executed_ts": 1010, "previous_run": True, "stale": True},
            "review": {"reviewed_sha": "9" * 40, "ts": 900, "previous_run": True, "stale": True},
            "attempts": {"label": "2/3 attempts used"}, "recovery": None}})
    assert "Checks (previous run) @ <code>aaaaaaaaaaaa</code> · TS1010" in h
    assert "Review (previous run)" in h and "TS900" in h
    assert h.count("checks are for an older revision") == 2
    assert "results below are from a previous run" in h
    assert "<script>" not in h and "&lt;script&gt;" in h
    assert "<img src=x" not in h and "<b>unit</b>" not in h


def test_verification_panel_current_checks_have_no_older_revision_warning(tmp_path):
    h = _verification_html(tmp_path, {
        "project_id": "proj", "task_id": "T-1", "state": "REVIEWING",
        "data": {"attempt": 1, "limits": {"max_attempts": 3}, "head_sha": "a" * 40,
                 "workspace_head": "a" * 40,
                 "verification": [{"check_name": "unit", "result": "PASS", "required": 1}]},
        "verification_view": {"current_sha": "a" * 40, "previous_run": False,
                              "checks": {"revision": "a" * 40, "executed_ts": 5,
                                         "previous_run": False, "stale": False},
                              "attempts": {"label": "1/3 attempts used"}}})
    assert "older revision" not in h and "previous run" not in h
    assert "Checks @ <code>aaaaaaaaaaaa</code>" in h


def test_verification_panel_shows_operator_recovery_on_exhausted_budget(tmp_path):
    h = _verification_html(tmp_path, {
        "project_id": "proj", "task_id": "T-1", "state": "BLOCKED",
        "data": {"attempt": 3, "limits": {"max_attempts": 3}, "blocker": "budget"},
        "verification_view": {
            "previous_run": False,
            "attempts": {"label": "3/3 attempts used · operator recovery authorized (fresh budget)"},
            "recovery": {"kind": "unblock", "reset_attempts": True, "by": "<victor>", "ts": 77,
                         "status": "accepted", "resolution": "<fixed>"}}})
    assert "3/3 attempts used · operator recovery authorized (fresh budget)" in h
    assert "by &lt;victor&gt;" in h and "&lt;fixed&gt;" in h and "<victor>" not in h


def test_bell_badge_counts_only_what_still_needs_the_operator(tmp_path):
    s = _script()
    out = run_js(tmp_path, between(s, "/*bell-start*/", "/*bell-end*/") + """
const ack = [{status: "acknowledged", severity: "info"}];
const r1 = bellCount(ack, []);
const r2 = bellCount([...ack, {status: "new", severity: "warning"}], [{status: "open"}]);
const r3 = bellCount([{status: "resolved"}], [{status: "answered"}]);
console.log(JSON.stringify([r1.badge, r1.open.length, r2.badge, r3.badge]));
""")
    assert out == [0, 1, 2, 0]    # acknowledged alone: no badge, still listed


# ------------------------------------------------------------------ BUILD continuing

BUILD_VIEW = {"open_steps": 4, "steps": ["- [ ] <b>wire</b> the shop UI", "- [ ] tests"],
              "truncated": False, "head_sha": "d" * 40, "ts": 1200}
MARKER = ("Continue the committed plan's open BUILD steps; "
          "final gate and review remain required.")


def _build_task(state="CHANGES_REQUIRED", build=BUILD_VIEW, findings=None, label="1/3 attempts used"):
    return {"project_id": "proj", "task_id": "T-1", "state": state,
            "data": {"attempt": 1, "limits": {"max_attempts": 3}, "head_sha": "d" * 40,
                     "findings": findings or [], "next_action": "continue BUILD from committed plan"},
            "verification_view": {"previous_run": True, "attempts": {"label": label},
                                  "build": build},
            "task_view": {"build": build}}


def test_verification_panel_shows_build_continuing_as_info_not_a_failure(tmp_path):
    h = _verification_html(tmp_path, _build_task(findings=[MARKER]))
    # the engine's own record: info pill and box, never the red/warn treatment
    assert 'class="pill info" data-build="continuing"' in h and ">BUILD continuing</span>" in h
    assert "BUILD continuing — 4 checklist steps still open, progress committed at dddddddddddd" in h
    assert 'class="infobox" data-build="continuing"' in h
    assert "errbox" not in h and "warnbox" not in h and "pill bad" not in h and "pill warn" not in h
    # not an attempt, not a decision; the progress marker is not listed as a finding
    assert "1/3 attempts used" in h and "BUILD continuation: no attempt used" in h
    assert "uses no attempt and needs no decision" in h
    assert ">Findings<" not in h and MARKER.replace("'", "&#39;") not in h
    # the CHANGES_REQUIRED state word is not shown as if checks failed
    assert ">CHANGES_REQUIRED<" not in h
    assert "&lt;b&gt;wire&lt;/b&gt;" in h and "<b>wire</b>" not in h


def test_build_continuing_keeps_real_findings_and_the_live_state_visible(tmp_path):
    # the next BUILD session is running: the state stays visible next to the note
    h = _verification_html(tmp_path, _build_task(state="IMPLEMENTING",
                                                 build={**BUILD_VIEW, "open_steps": 12,
                                                        "truncated": True},
                                                 findings=["a real failure"]))
    assert ">IMPLEMENTING</span>" in h and ">BUILD continuing</span>" in h
    assert "12+ checklist steps still open" in h
    assert ">Findings<" in h and "a real failure" in h


def test_no_build_record_means_a_normal_changes_required(tmp_path):
    """Without the engine's record nothing says "continuing", whatever the text
    of next_action or a finding says."""
    t = _build_task(build=None, findings=[MARKER, "unit tests failed"])
    t["data"]["last_report"] = {"status": "DONE", "summary": "BUILD continuing, 5/9 steps"}
    h = _verification_html(tmp_path, t)
    assert "BUILD continuing" not in h and "infobox" not in h
    assert ">CHANGES_REQUIRED</span>" in h and "unit tests failed" in h
    assert MARKER.replace("'", "&#39;") in h          # listed as the finding it is


def test_task_state_pill_and_header_use_the_build_record(tmp_path):
    s = _script()
    out = run_js(tmp_path, """
const stateCls = st => ({CHANGES_REQUIRED: "warn", IMPLEMENTING: "info"})[st] || "";
const fullTs = ts => "TS" + ts;
""" + between(s, "/*build-start*/", "/*build-end*/") + """
const B = %s;
console.log(JSON.stringify({
  cont: taskStatePill({state: "CHANGES_REQUIRED", verification_view: {build: B}}),
  viaView: taskStatePill({state: "CHANGES_REQUIRED", task_view: {build: B}}),
  plain: taskStatePill({state: "CHANGES_REQUIRED", verification_view: {build: null}}),
  paused: taskStatePill({state: "PAUSED", verification_view: {build: B}}),
  one: buildContText({open_steps: 1}), none: buildContHtml(null), empty: taskStatePill(null)}));
""" % json.dumps(BUILD_VIEW))
    assert out["cont"].startswith('<span class="pill info" data-build="continuing"')
    assert "pill warn" not in out["cont"] and out["viaView"] == out["cont"]
    assert out["plain"] == '<span class="pill warn">CHANGES_REQUIRED</span>'
    assert ">PAUSED</span>" in out["paused"] and "BUILD continuing" in out["paused"]
    assert "1 checklist step still open" in out["one"]
    assert out["none"] == "" and out["empty"] == ""
    src = _script()
    assert '$("#task-state").innerHTML = t ? taskStatePill(t) : "";' in src
    assert '["Coordinator", t ? `${taskStatePill(t)} phase' in src


def test_task_picker_state_filter_persists_and_counts(tmp_path):
    """2026-11-03 Victor: a tick box per task state in the picker (hide COMPLETE, QUEUED ...).
    The choice survives a reload (deepMerge keeps only default keys, so the old showCancelled
    flag never did); the default still hides only CANCELLED; the list shows each state's count."""
    s = _script()
    prefs = between(s, "const PREF_KEY", "function loadPrefs")
    flt = between(s, "const ACTIVE_STATES", "function setHiddenStates")
    out = run_js(tmp_path, prefs + """
const els = {"#state-filter-list": {innerHTML: ""}, "#state-filter-sum": {textContent: ""}};
const $ = sel => els[sel];
""" + flt + """
const fresh = migratePrefs(null).hiddenStates;
const kept = migratePrefs({v: 4, hiddenStates: ["COMPLETE", "QUEUED"]}).hiddenStates;
const all = [{state: "COMPLETE"}, {state: "COMPLETE"}, {state: "QUEUED"}, {state: "IMPLEMENTING"},
             {state: "<b>"}];
renderStateFilter(all, new Set(["COMPLETE"]));
console.log(JSON.stringify({fresh, kept, list: els["#state-filter-list"].innerHTML,
                            sum: els["#state-filter-sum"].textContent}));
""")
    assert out["fresh"] == ["CANCELLED"] and out["kept"] == ["COMPLETE", "QUEUED"]
    lst = out["list"]
    assert lst.index("IMPLEMENTING") < lst.index("COMPLETE")          # active states first
    assert 'data-state="COMPLETE" >' in lst and 'data-state="QUEUED" checked' in lst
    assert '<span class="sf-n">2</span>' in lst and "<b>" not in lst  # counts, escaped
    assert out["sum"] == "States (3/5)"
