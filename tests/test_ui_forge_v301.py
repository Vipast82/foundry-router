"""v0.181.301 "Forge, refined": the shared stylesheet every page loads, the light theme's
contrast, one eval run per persona at a time, and the accessibility fixes UIUX-07..15."""

import asyncio
import pathlib
import re
import threading
import time

STATIC = pathlib.Path(__file__).resolve().parents[1] / "foundry_router" / "ui" / "static"
CLIENT_STATIC = pathlib.Path(__file__).resolve().parents[1] / "foundry_client" / "static"


def _read(p):
    return p.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------- forge.css

def test_every_page_loads_the_shared_stylesheet(client):
    for page in ("index.html", "automation.html", "control.html", "setup.html"):
        assert '<link rel="stylesheet" href="/ui/forge.css?v=126">' in _read(STATIC / page), page
    r = client.get("/ui/forge.css")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/css")
    assert ":root[data-theme=\"light\"]" in r.text


def test_client_page_has_its_own_identical_copy():
    # the Foundry Client serves the page without the router, so it ships a copy
    assert _read(CLIENT_STATIC / "forge.css") == _read(STATIC / "forge.css")
    html = _read(CLIENT_STATIC / "client.html")
    assert '<link rel="stylesheet" href="/forge.css?v=126">' in html
    assert "prefers-color-scheme: dark" in html


def _palette(css, selector):
    i = css.index(selector + " {")
    block = css[i:css.index("\n}", i)]
    return dict(re.findall(r"--([a-z0-9-]+):\s*(#[0-9a-fA-F]{6})", block))


def _lum(h):
    c = [int(h[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    c = [x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4 for x in c]
    return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]


def _ratio(a, b):
    la, lb = sorted((_lum(a), _lum(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def test_light_theme_text_colours_pass_aa_on_panels():
    css = _read(STATIC / "forge.css")
    light = _palette(css, ':root[data-theme="light"]')
    assert light["accent"].lower() == "#9c4805"           # UIUX-10
    assert light["ok"].lower() == "#1e6c33" and light["warn"].lower() == "#8a5b00"
    for fg in ("fg", "dim", "accent", "ok", "bad", "warn", "info"):
        for bg in ("panel", "bg", "panel-2"):
            assert _ratio(light[fg], light[bg]) >= 4.5, (fg, bg, round(_ratio(light[fg], light[bg]), 2))
    # field borders reach 3:1 against the panel in both themes (WCAG 1.4.11)
    dark = _palette(css, ":root")
    assert _ratio(light["field-line"], light["panel"]) >= 3
    assert _ratio(dark["field-line"], dark["panel"]) >= 3
    for fg in ("fg", "dim", "accent", "ok", "bad", "warn", "info"):
        assert _ratio(dark[fg], dark["panel"]) >= 4.5, fg


def test_status_cells_use_on_heat_not_a_fixed_dark_text():
    html = _read(STATIC / "index.html")
    assert "table.pf-grid td.cell { color: var(--on-heat);" in html
    assert "color:var(--on-heat);font-weight:700\">${r.tier}</span>" in html
    assert "color:#000;font-weight:700\">${r.tier}" not in html


def test_duplicated_palettes_are_gone():
    for page in ("automation.html", "control.html", "setup.html"):
        s = _read(STATIC / page)
        # the shared tokens are defined once, in forge.css (control keeps its hc theme)
        assert "--panel:#1c1814" not in s and "--panel:#ffffff" not in s, page
    s = _read(STATIC / "automation.html")
    assert "var(--muted)" not in s or "--muted" in _read(STATIC / "forge.css")


# ---------------------------------------------------------------------------- eval run dedupe (UIUX-09)

def test_eval_run_refuses_a_second_run_for_the_same_persona(client, app):
    release = threading.Event()
    calls = []

    async def slow_run(persona, judge="", categories=None):
        calls.append(persona)
        while not release.is_set():
            await asyncio.sleep(0.01)
        return 0
    svc = app.state.services
    svc.evals.run = slow_run
    try:
        r1 = client.post("/admin/api/eval/run", json={"persona": "Foundry-Chat"})
        assert r1.status_code == 200 and r1.json()["started"]
        r2 = client.post("/admin/api/eval/run", json={"persona": "Foundry-Chat"})
        assert r2.status_code == 409
        assert "already running" in r2.json()["error"]
        # an unknown persona is still a 404, not a 409
        assert client.post("/admin/api/eval/run", json={"persona": "Ghost"}).status_code == 404
    finally:
        release.set()
    for _ in range(200):
        if not svc.evals.inflight:
            break
        time.sleep(0.01)
    assert not svc.evals.inflight                      # released when the run ends
    r3 = client.post("/admin/api/eval/run", json={"persona": "Foundry-Chat"})
    assert r3.status_code == 200
    for _ in range(200):
        if not svc.evals.inflight:
            break
        time.sleep(0.01)
    assert calls == ["Foundry-Chat", "Foundry-Chat"]


def test_eval_run_releases_the_persona_when_the_run_fails(client, app):
    async def broken(persona, judge="", categories=None):
        raise RuntimeError("boom")
    svc = app.state.services
    svc.evals.run = broken
    client.post("/admin/api/eval/run", json={"persona": "Foundry-Chat"})
    for _ in range(200):
        if not svc.evals.inflight:
            break
        time.sleep(0.01)
    assert not svc.evals.inflight


def _slow(calls, release):
    async def slow_run(persona, judge="", categories=None, **kw):
        calls.append(persona)
        while not release.is_set():
            await asyncio.sleep(0.01)
        return 0
    return slow_run


def _drained(evals):
    for _ in range(300):
        if not evals.inflight:
            return True
        time.sleep(0.01)
    return False


def test_the_lock_is_on_the_stored_name_not_the_spelling(client, app):
    """Review M1: get() forgives case and a ':latest' tag, so the lock must too."""
    release, calls = threading.Event(), []
    svc = app.state.services
    svc.evals.run = _slow(calls, release)
    try:
        assert client.post("/admin/api/eval/run", json={"persona": "Foundry-Chat"}).status_code == 200
        for other in ("foundry-chat", "Foundry-Chat:latest", "FOUNDRY-CHAT:latest"):
            r = client.post("/admin/api/eval/run", json={"persona": other})
            assert r.status_code == 409, other
            assert "Foundry-Chat" in r.json()["error"] and r.json()["running_since"]
        r = client.post("/admin/api/eval/run", json={"persona": "foundry-chat", "wait": True})
        assert r.status_code == 409
    finally:
        release.set()
    assert _drained(svc.evals)
    assert calls == ["Foundry-Chat"]                    # one run, under its stored name


def test_wait_true_takes_and_frees_the_lock(client, app):
    """Review L3: the synchronous path holds the persona while it runs and frees it after."""
    svc = app.state.services
    seen = []

    async def run(persona, judge="", categories=None, **kw):
        seen.append(dict(svc.evals.inflight))
        return svc.db.execute(
            "INSERT INTO eval_runs (ts, persona, judge_model, prompts_run, status) "
            "VALUES ('2026-12-12T00:00:00', ?, '', 0, 'done')", (persona,))
    svc.evals.run = run
    d = client.post("/admin/api/eval/run", json={"persona": "foundry-chat:latest", "wait": True})
    assert d.status_code == 200, d.text
    assert d.json()["run"]["persona"] == "Foundry-Chat"
    assert list(seen[0]) == ["Foundry-Chat"]            # held during the run
    assert not svc.evals.inflight                       # and free after


async def test_a_task_cancelled_before_it_starts_frees_the_persona(app):
    """Review L2: the done-callback releases the lock on every outcome, a cancel before
    the coroutine's first step included."""
    svc = app.state.services
    ran = []

    async def run(persona, judge="", categories=None, **kw):
        ran.append(persona)
        return 0
    svc.evals.run = run
    task = svc.evals.start("Foundry-Chat")
    assert task is not None and "Foundry-Chat" in svc.evals.inflight
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    await asyncio.sleep(0)                              # done-callbacks run on the next step
    assert not svc.evals.inflight and ran == []


async def test_a_campaign_skips_a_persona_already_running_and_says_so(app, monkeypatch):
    """Review L1: campaigns go through the same lock (their own harness shares the table)."""
    from foundry_router import evalboard
    svc = app.state.services
    ran = []

    async def run(self, persona, judge_model="", categories=None, campaign_id=None):
        ran.append(persona)
        return 0
    from foundry_router import evalharness
    monkeypatch.setattr(evalharness.EvalHarness, "run", run)
    svc.evals.inflight["Foundry-Chat"] = "2026-12-12T00:00:00"   # a single run is going
    try:
        await evalboard.run_campaign(svc, ["Foundry-Chat"], repeats=2)
        st = evalboard.status()
        assert ran == [] and st["skipped"] == ["Foundry-Chat", "Foundry-Chat"]
        assert st["done"] == 2
    finally:
        svc.evals.inflight.pop("Foundry-Chat", None)
    # and while a campaign step runs, a GUI run for that persona is refused
    held = []

    async def run2(self, persona, judge_model="", categories=None, campaign_id=None):
        held.append(svc.evals.start(persona))           # what a click during the step gets
        return 0
    monkeypatch.setattr(evalharness.EvalHarness, "run", run2)
    await evalboard.run_campaign(svc, ["foundry-chat"], repeats=1)
    assert held == [None] and not svc.evals.inflight


# ---------------------------------------------------------------------------- accessibility

def test_modal_and_drawers_are_labelled_dialogs():
    html = _read(STATIC / "index.html")
    assert 'aria-labelledby="modal-title"' in html
    assert 'aria-labelledby="pe-title"' in html and 'aria-labelledby="me-title"' in html
    # the backdrop closes a modal only when the press started on it too
    assert "_modalDown" in html and "_modalDown" in _read(STATIC / "automation.html")


def test_main_nav_is_a_nav_not_a_tablist():
    html = _read(STATIC / "index.html")
    i = html.index('groupRow.setAttribute("aria-label", "Sections")')
    body = html[i - 3000:i + 6000]
    assert 'role="tablist"' not in body
    assert "aria-current" in body


def test_busy_button_is_shared():
    kit = _read(STATIC / "kit.js")
    assert "FK.busyButton = async function" in kit
    html = _read(STATIC / "index.html")
    for anchor in ('#ev-run', '#bk-make'):
        i = html.index(anchor)
        assert "FK.busyButton" in html[i:i + 600], anchor
    assert "FK.busyButton(btn, fn)" in _read(STATIC / "setup.html")


def test_sortable_headers_and_flow_edges_take_the_keyboard():
    kit = _read(STATIC / "kit.js")
    assert "th.tabIndex = 0" in kit or "tabIndex = 0" in kit
    assert 'tabindex="0" role="button"' in kit


def test_run_toasts_name_the_action():
    html = _read(STATIC / "index.html")
    assert '"Agent removed")' in html and '"Client deleted")' in html
    assert '"Tool turned on" : "Tool turned off"' in html
    assert '"Server turned off" : "Server turned on"' in html


def test_config_labels_are_plain_words_with_the_key_beside_them():
    html = _read(STATIC / "index.html")
    assert re.search(r"<label[^>]*>Most paid calls per request<span class=\"cfg-key\">max_paid_calls_per_request</span></label>", html)
    assert re.search(r"<label[^>]*>Name<span class=\"cfg-key\">virtual_name</span></label>", html)
    # no setting label is a bare snake_case key any more (authority is a word)
    bare = re.findall(r"<label(?: title=\"[^\"]*\")?>([a-z]+_[a-z_]+)</label>", html)
    assert bare == [], bare


def test_control_palette_explains_unavailable_commands():
    s = _read(STATIC / "control.html")
    assert "aria-disabled=\"true\"" in s
    assert "No human checkpoint is waiting on this task." in s


# ---------------------------------------------------------------------------- review fixes (UI)

def _adopt_title_js():
    html = _read(STATIC / "index.html")
    i = html.index("const _hasWords = ")
    return html[i:html.index("function _showTip(", i)]


def _node_json(tmp_path, code):
    import json
    import shutil
    import subprocess
    if not shutil.which("node"):
        import pytest
        pytest.skip("node not installed")
    f = tmp_path / "t.js"
    f.write_text(code, encoding="utf-8")
    r = subprocess.run(["node", str(f)], capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr[:2000]
    return json.loads(r.stdout.strip().splitlines()[-1])


FAKE_EL = r"""
function El(tag, attrs, text, labels) {
  this.tagName = tag; this.a = Object.assign({}, attrs); this.textContent = text || "";
  this.labels = labels || []; this.dataset = {};
}
El.prototype.hasAttribute = function (k) { return k in this.a; };
El.prototype.getAttribute = function (k) { return k in this.a ? this.a[k] : null; };
El.prototype.setAttribute = function (k, v) { this.a[k] = String(v); };
El.prototype.removeAttribute = function (k) { delete this.a[k]; };
const document = {querySelectorAll: () => []};
"""


def test_a_labelled_field_keeps_its_label_as_its_name(tmp_path):
    """Review L5: an <input> has no textContent, which must not make its tip its name."""
    out = _node_json(tmp_path, FAKE_EL + _adopt_title_js() + r"""
const labelled = new El("INPUT", {title: "min seconds between calls"}, "", [{}]);
_adoptTitle(labelled);
const bare = new El("INPUT", {title: "port"}, "", []);
_adoptTitle(bare);
const sel = new El("SELECT", {title: "pick one"}, "a b", [{}]);
_adoptTitle(sel);
console.log(JSON.stringify({labelled: labelled.a, bare: bare.a, sel: sel.a}));
""")
    assert "aria-label" not in out["labelled"]
    assert out["labelled"]["aria-description"] == "min seconds between calls"
    assert out["bare"]["aria-label"] == "port"            # no label: the tip is all it has
    assert "aria-label" not in out["sel"]


def test_an_icon_button_is_not_described_by_its_own_name(tmp_path):
    """Review L6: no "Remove, Remove" and no "Close, Close (Esc)"."""
    out = _node_json(tmp_path, FAKE_EL + _adopt_title_js() + r"""
const x = new El("BUTTON", {title: "Remove"}, "✕");
document.querySelectorAll = () => [x];
nameIconButtons({querySelectorAll: () => [x]});
_adoptTitle(x);
const close = new El("BUTTON", {title: "Close (Esc)", "aria-label": "Close"}, "✕");
_adoptTitle(close);
const word = new El("BUTTON", {title: "Starts the run now"}, "Run");
_adoptTitle(word);
console.log(JSON.stringify({x: x.a, close: close.a, word: word.a}));
""")
    assert out["x"]["aria-label"] == "Remove" and "aria-description" not in out["x"]
    assert "aria-description" not in out["close"]
    assert out["word"]["aria-description"] == "Starts the run now"


def test_the_modal_no_longer_regroups_its_body_and_never_focuses_danger_first():
    html = _read(STATIC / "index.html")
    i = html.index("function openModal(")
    body = html[i:html.index("$(\".modal-x\", _modal).onclick", i)]
    assert "groupControls(" not in body                  # review L10
    assert '"[autofocus]"' in body and '"button:not(.danger)"' in body   # review L11
    assert 'details:not([open])' in body


def test_a_thumbnail_that_fails_to_load_says_so():
    html = _read(STATIC / "index.html")
    assert "thumbFailed(img, `HTTP ${r.status}`)" in html and "Image unavailable" in html
    assert ".thumb-btn.failed {" in html                 # review L12


def test_cfg_key_text_is_not_faded_below_aa():
    html = _read(STATIC / "index.html")
    rule = html[html.index(".cfg-key {"):]
    rule = rule[:rule.index("}")]
    assert "opacity" not in rule and "var(--dim)" in rule   # review L13 (--dim is 5.05:1 or better)


def test_field_rule_skips_checkboxes_and_focus_ring_keeps_corners():
    css = _read(STATIC / "forge.css")
    assert "input:where(:not([type=checkbox]):not([type=radio]):not([type=range])" in css   # L7
    ring = css[css.index(":focus-visible {"):]
    assert "border-radius" not in ring[:ring.index("}")]   # review L8


def test_setup_keeps_its_tables_and_enter_respects_disabled_commands():
    assert 'data-no-tables="1"' in _read(STATIC / "setup.html")                 # review L9
    assert "NO_TABLES" in _read(STATIC / "kit.js")
    s = _read(STATIC / "control.html")
    assert """c.querySelector('[data-cmd]:not([aria-disabled="true"])')""" in s    # review L14
