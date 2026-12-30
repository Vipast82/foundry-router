"""Panels of the dashboard are moved by their title bar, at any time (dash.js, "The panel is in the hand")."""
import json

import pytest

from tests.test_dash_page_v402 import JS, node, open_page

HELP = f"const JS_LOOKS = {json.dumps(str(JS.with_name('dash_looks.js')))};" + """
const sec = id => P.main.querySelectorAll(".d-pn").find(s => s.dataset.id === id), head = id => sec(id).firstChild.querySelector("h3"), body = id => sec(id).lastChild;
const ids = n => P.main.querySelectorAll(".d-pn").map(s => s.dataset.id).slice(0, n || 3).join(), all = () => ids(99);
const marks = () => P.main.querySelectorAll(".d-pn").flatMap(s => ["held", "before", "after"].filter(k => s.classList.contains(k)).map(k => s.dataset.id + ":" + k)).join();
const mouse = P.hand("mouse"), finger = P.hand("touch", 5), root = P.main.querySelector(".dash"), moving = () => root.classList.contains("moving");
const move = (h, from, to) => { h.down(head(from)); h.move(body(to)); h.up(); };
"""


def page(tmp_path, text):
    return open_page(tmp_path, HELP + text)


@node
def test_by_its_title_bar_without_customize_and_it_is_kept(tmp_path):
    out = page(tmp_path, """
const was = all(), node = sec("log"); mouse.down(head("log")); mouse.move(body("flow")); const held = marks(), ghost = P.text(".d-ghost") === head("log").textContent && head("log").textContent !== ""; mouse.up();
out({was: was.split(",").slice(0, 3).join(), now: ids(), same: node === sec("log"), held, ghost, left: marks(), hand: moving(), gone: P.text(".d-ghost"), kept: kept().lay.panels.slice(0, 2).map(p => p[0]), dirty: kept().dirty});
""")
    assert out == {"was": "flow,reqs,tps", "now": "log,flow,reqs", "same": True, "held": "flow:before,log:held", "ghost": True,
                   "left": "", "hand": False, "gone": None, "kept": ["log", "flow"], "dirty": True}


@node
def test_to_a_later_place_the_line_is_on_the_other_side(tmp_path):
    out = page(tmp_path, """
mouse.down(head("flow")); mouse.move(body("tps")); const line = marks(); mouse.move(P.main.querySelector(".d-grid")); const gap = marks(); mouse.up(); out([line, gap, ids()]);
""")
    assert out == ["flow:held,tps:after", "flow:held,tps:after", "reqs,tps,flow"]


@node
def test_only_the_title_bar_and_a_click_stays_a_click(tmp_path):
    out = page(tmp_path, """
const was = all(), seen = [];
move({...mouse, down: () => mouse.down(body("log"))}, "log", "flow"); seen.push(all() === was);                       // text of a panel
mouse.down(P.btn("mini:log")); mouse.move(body("flow")); seen.push(moving()); mouse.up();                                    // a button in the bar
mouse.down(head("log")); mouse.move(head("log"), 3); seen.push(moving()); mouse.up();                                        // a click that shook
for (const more of [{button: 2}, {ctrlKey: true}, {isPrimary: false}]) { mouse.down(head("log"), more); mouse.move(body("flow")); seen.push(moving()); mouse.up(); }
await P.press("mini:log"); seen.push(!!sec("log")); out([seen, P.text(".d-undo")]);
""")
    assert out == [[True, False, False, False, False, False, False], None]


@node
def test_in_customize_any_place_of_it_as_before(tmp_path):
    out = page(tmp_path, """
await P.press("edit"); mouse.down(body("log")); mouse.move(body("flow")); mouse.up(); const now = ids();
mouse.down(P.btn("fwd:log")); mouse.move(body("tps")); const button = moving(); mouse.up(); await P.press("fwd:log"); out([now, button, ids()]);
""")
    assert out == ["log,flow,reqs", False, "flow,log,reqs"]


@node
@pytest.mark.parametrize("how", ["bare", "page:journey"])
def test_not_without_controls_and_not_on_a_detail_page(tmp_path, how):
    out = page(tmp_path, f"""
if ("{how}" === "bare") await P.press("bare"); else {{ require({json.dumps(str(JS.with_name("dash_deep.js")))}); P.main.dataset.x = 1; D.unmount(); await D.mount(P.main, {{...P.opts, path: {{get: () => ["journey"], set() {{}}}}}}); await P.tick(100); }}
const s = P.main.querySelector(".d-pn"), h = s && s.querySelector("h3"), was = JSON.stringify(kept().lay || 0);
const dash = P.main.querySelector(".dash"); if (h) {{ mouse.down(h); mouse.move(s); }} out([!!h, dash.classList.contains("moving"), dash.classList.contains("movable"), s ? !!s.firstChild.ontouchmove : false, JSON.stringify(kept().lay || 0) === was]);
""")
    assert out == [True, False, False, False, True]


@node
def test_a_finger_presses_long_and_a_scroll_stays_a_scroll(tmp_path):
    out = page(tmp_path, """
const was = all(), t = () => { const e = {cancelable: true, stopped: 0, preventDefault() { this.stopped++; }}; head("log").parentNode.ontouchmove(e); return e.stopped; };
const menu = on => { const e = {stopped: 0, preventDefault() { e.stopped++; }}; on.fire("contextmenu", e); return e.stopped; }, seen = {};
seen.mouseMenu = menu(head("log"));
finger.down(head("log")); seen.early = t(); finger.move(head("log"), 0, 30); await P.tick(900); seen.scroll = [moving(), t()]; finger.away(); finger.up();
finger.down(head("log")); await P.tick(200); seen.press = [moving(), menu(head("log"))]; finger.away(); await P.tick(900); seen.taken = moving();   // the browser took it for a scroll
finger.down(head("log")); await P.tick(450); seen.hold = [moving(), t(), menu(head("log"))]; finger.move(body("flow"), 0, 30); finger.up(); seen.after = [t(), menu(head("log"))];
out({...seen, moved: all() !== was, ids: ids()});
""")
    assert out == {"mouseMenu": 0, "early": 0, "scroll": [False, 0], "press": [False, 1], "taken": False, "hold": [True, 1, 1],
                   "after": [0, 0], "moved": True, "ids": "log,flow,reqs"}


@node
def test_esc_and_everything_else_that_ends_it_puts_it_back(tmp_path):
    out = page(tmp_path, """
const was = all(), seen = [], go = f => { mouse.down(head("log")); mouse.move(body("flow")); f(); seen.push(moving() || marks() !== "" || all() !== was); mouse.up(); };
go(() => P.key("Escape")); go(() => mouse.away()); go(() => P.win.fire("blur")); go(() => mouse.move(body("flow"), 1, 0, {buttons: 0})); go(() => { mouse.move(null); mouse.up(); }); go(() => { mouse.move(body("log")); mouse.up(); });
finger.down(head("log")); P.win.fire("pointerup", {pointerId: 9}); await P.tick(450); const other = moving(); finger.up();
out([seen, other, all() === was, P.text(".d-undo"), "lay" in kept() ? kept().dirty : false]);
""")
    assert out == [[False] * 6, True, True, None, False]


@node
def test_undo_puts_back_the_whole_layout(tmp_path):
    """Not a second move: panels that are minimized or gone stand between the places too."""
    out = page(tmp_path, """
await P.press("mini:reqs"); await P.press("edit"); await P.press("panel:tps"); await P.press("edit"); const was = JSON.stringify(kept().lay);
move(mouse, "log", "flow"); const said = P.text(".d-undo"), moved = JSON.stringify(kept().lay) !== was; await P.press("unmove"); const back = JSON.stringify(kept().lay) === was;
move(mouse, "flow", "log"); await P.press("unmove"); out([said, moved, back, JSON.stringify(kept().lay) === was, P.text(".d-undo"), P.focus()]);
""")
    assert out[0].startswith("Moved: ") and out[0].endswith("Undo") and out[1:5] == [True, True, True, None] and out[5] == "edit"


@node
def test_undo_gives_back_that_the_layout_was_not_changed(tmp_path):
    out = page(tmp_path, """
await P.press("edit"); if (!P.btn("ready:Speed")) await P.press("fold:layouts"); await P.press("ready:Speed"); await P.press("edit"); const a = [kept().name, kept().dirty], w = all().split(",");
move(mouse, w[1], w[0]); const b = [kept().name, kept().dirty]; await P.press("unmove"); out([a, b, [kept().name, kept().dirty], all() === w.join()]);
""")
    assert out[0] == out[2] == ["Speed", False] and out[1][1] is True and out[3] is True


@node
def test_undo_goes_after_some_seconds_and_with_any_other_change(tmp_path):
    out = page(tmp_path, """
const seen = [], there = () => seen.push(P.text(".d-undo") !== null);
move(mouse, "log", "flow"); await P.tick(7000); there(); await P.tick(1500); there();
move(mouse, "log", "reqs"); P.btn("unmove").focus(); await P.tick(9000); there(); P.btn("edit").focus(); await P.tick(9000); there();
move(mouse, "log", "flow"); await P.press("mini:tps"); there();
move(mouse, "log", "reqs"); await P.press("flip"); there(); await P.press("bare"); there(); out(seen);
""")
    assert out == [True, False, True, False, False, True, False]


@node
def test_the_answers_every_two_seconds_do_not_drop_it(tmp_path):
    out = page(tmp_path, """
const was = P.text(".d-speed .num"), node = sec("log"), bar = head("log"); mouse.down(bar); mouse.move(body("flow")); await P.tick(7000);
const during = [moving(), marks(), P.text(".d-speed .num") !== was, node === sec("log"), bar === head("log")]; mouse.up(); out([during, ids()]);
""")
    assert out == [[True, "flow:before,log:held", True, True, True], "log,flow,reqs"]


@node
def test_the_page_is_not_built_anew_under_it(tmp_path):
    out = page(tmp_path, """
require(JS_LOOKS); const node = sec("log"); mouse.down(head("log")); mouse.move(body("flow")); P.sun.matches = true; P.sun.fire("change"); const bar = head("log");
P.win.fire("storage", {key: "fr.dash", newValue: P.box["fr.dash"] = JSON.stringify({look: "terminal"})}); const during = [moving(), root.dataset.look, bar === head("log")];
mouse.up(); const end = [ids(), root.dataset.look];
mouse.down(head("tps")); mouse.move(body("log")); P.key("h"); const key = [moving(), marks(), root.classList.contains("bare")]; mouse.up(); out([during, end, key, ids()]);
""")
    assert out[0][0] is True and out[0][1] != "terminal" and out[0][2] is True
    assert out[1] == ["log,flow,reqs", "terminal"] and out[2] == [False, "", True] and out[3] == "log,flow,reqs"


@node
def test_the_text_under_a_finger_stays_while_it_holds(tmp_path):
    """In Customize the finger may lie on a panel's text: it loses its touch when that text is replaced."""
    out = page(tmp_path, """
let n = 0; P.answer = (p, o) => { const r = answer(p, o); return p === "dash" ? {...r, requests: r.requests.slice(0, ++n % 2)} : r; };
await P.press("edit"); await P.tick(2100); const b = body("reqs"), t = b.firstChild; finger.down(t); await P.tick(4500); const during = [moving(), b.firstChild === t]; finger.up(); await P.tick(4500); out([during, b.firstChild === t]);
""")
    assert out == [[True, True], False]


@node
def test_a_press_near_the_edge_moves_nothing_before_the_finger_does(tmp_path):
    out = page(tmp_path, """
const f = P.hand("touch", 5); f.move(null, 0, 370); f.down(head("log")); await P.tick(900); const still = [moving(), P.rolled || 0]; f.move(body("flow"), 20, 0); await P.tick(200); out([still, P.rolled > 0]);
""")
    assert out == [[True, 0], True]


@node
def test_undo_goes_with_a_save(tmp_path):
    out = page(tmp_path, """
const save = async () => { P.main.querySelector("#dash-name").value = "Mine"; await P.press("save"); await P.tick(100); };
await P.press("edit"); if (!P.main.querySelector("#dash-name")) await P.press("fold:layouts"); await save(); mouse.down(head("log")); mouse.move(body("flow")); mouse.up(); const a = P.text(".d-undo") !== null; await save(); out([a, P.text(".d-undo"), kept().dirty]);
""")
    assert out == [True, None, False]


@node
def test_near_the_edge_the_page_goes_along(tmp_path):
    out = page(tmp_path, """
mouse.down(head("log")); mouse.move(body("flow")); await P.tick(200); const mid = P.rolled || 0; mouse.move(body("flow"), 0, 390); await P.tick(200); const low = P.rolled; P.rolled = 0;
mouse.move(body("flow"), 0, -770); await P.tick(200); const top = P.rolled; mouse.up(); P.rolled = 0; await P.tick(200); out([mid, low > 0, top < 0, P.rolled]);
""")
    assert out == [0, True, True, 0]


@node
def test_a_page_that_is_left_under_a_drag_leaves_nothing_running(tmp_path):
    out = page(tmp_path, """
move(mouse, "log", "flow"); finger.down(head("log")); D.unmount(); const a = [P.waiting(), P.win.listeners()];
await D.mount(P.main, P.opts); await P.tick(100); mouse.down(head("reqs")); mouse.move(body("flow")); D.unmount(); out([a, [P.waiting(), P.win.listeners()]]);
""")
    assert out == [[0, 0], [0, 0]]
