"""v0.181.404, ui/static/update.js: the line about a newer release on every page, and what
Overview -> Update shows in each state (run in node with a stand-in for the page)."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[1] / "foundry_router" / "ui" / "static"
node = pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
STUB = """
const made = [];
globalThis.window = globalThis; globalThis.location = {pathname: PATH, hash: HASH};
globalThis.addEventListener = () => {}; globalThis.localStorage = {getItem: () => null};
globalThis.setTimeout = () => 0; globalThis.clearTimeout = () => {};
globalThis.document = {readyState: "loading", addEventListener: () => {}, head: {append: () => {}},
  createElement: t => ({tag: t, setAttribute() {}, remove() { made.length = 0; }}),
  getElementById: () => made[0] || null, querySelector: () => null, body: {prepend: e => made.push(e)}};
globalThis.fetch = async () => ({ok: OK, json: async () => (NOTICE)});
"""


def js(tmp_path, code, path="/ui/control", hash="", ok=True, notice=None):
    src = STUB.replace("PATH", json.dumps(path)).replace("HASH", json.dumps(hash)) \
        .replace("OK", json.dumps(ok)).replace("NOTICE", json.dumps(notice or {}))
    f = tmp_path / "t.js"
    f.write_text(src + (STATIC / "update.js").read_text(encoding="utf-8") + "\n(async () => {" + code + "})();",
                 encoding="utf-8")
    r = subprocess.run(["node", str(f)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr[-2000:]
    return r.stdout


def view(**over):
    v = {"version": "0.1.0", "available": True, "looked": 1, "error": "", "under_way": False, "waiting": False,
         "newest": {"version": "0.2.0", "at": "2026-12-26T01:00:00Z", "notes": "- one", "signed": True, "why": ""},
         "helper": {"there": True, "beat": 1, "facts": {}, "last": {}, "stuck": ""}, "blocked": {}, "gap": {},
         "room": {"copy": 3 << 30, "free": 60 << 30, "missing": 0, "holds": ["foundry.sqlite", "the settings"],
                  "left_out": ["training/raw.sqlite"]},
         "busy": {"calls": [], "sprints": [], "other": []}, "may": True, "need": "", "clock": "08:34", "stops": [], "folder": "/srv/router",
         "settings": {"check": True, "check_hours": 6, "auto": False, "auto_at": "04:00"},
         "command": "sudo bash install/router-update.sh now",
         "setup_command": "sudo bash install/router-update.sh setup"}
    v.update(over)
    return v


def html(tmp_path, **over):
    return js(tmp_path, f"console.log(UpdateUI.html({json.dumps(view(**over))}))")


def test_every_page_loads_it_and_it_is_served(client):
    for page in ("index", "control", "automation", "newgame", "setup"):
        text = (STATIC / f"{page}.html").read_text(encoding="utf-8")
        assert text.count('<script src="/ui/update.js?v=404"></script>') == 1, page
    r = client.get("/ui/update.js")
    assert r.status_code == 200 and "javascript" in r.headers["content-type"]
    index = (STATIC / "index.html").read_text(encoding="utf-8")
    assert '"Update":' in index and '["Overview", "Update"]' in index
    # the line has its own row in the page with the side menu
    assert '"note note"' in index and "grid-area:note" in r.text


@node
def test_the_notes_are_shown_as_text(tmp_path):
    notes = "## What <script>x</script>\n\n- a `b<c>` **d**\n  goes on\n\n<img src=x onerror=alert(1)>\n[x](javascript:alert(1))"
    out = js(tmp_path, f"console.log(UpdateUI.notes({json.dumps(notes)}))")
    assert "<h4>What &lt;script&gt;x&lt;/script&gt;</h4>" in out and "<img" not in out and "href" not in out
    assert "<li>a <code>b&lt;c&gt;</code> <b>d</b> goes on</li>" in out


@node
@pytest.mark.parametrize("notice,want", [
    ({"available": "0.2.0", "version": "0.1.0"}, "Foundry Router v0.2.0 is out."),
    ({"available": "<b>", "version": "0.1.0"}, "v&lt;b&gt; is out"),
    ({"available": "0.2.0", "version": "0.1.0", "under_way": True}, "is being updated"),
    ({"available": "0.2.0", "version": "0.1.0", "stuck": True}, "needs a person"),
    ({"available": "", "version": "0.1.0"}, None)], ids=range(5))
def test_the_line_on_every_page(tmp_path, notice, want):
    code = "await UpdateUI.notice(); console.log(made.length ? made[0].innerHTML : 'NOTHING')"
    out = js(tmp_path, code, notice=notice)
    assert (want in out and '<a href="/ui#Update">' in out) if want else "NOTHING" in out
    # nothing for somebody who is no admin, and not on the page it points to
    assert "NOTHING" in js(tmp_path, code, notice=notice, ok=False)
    assert "NOTHING" in js(tmp_path, code, notice=notice, path="/ui", hash="#Update")


@node
def test_ready_shows_what_it_interrupts_and_the_copy(tmp_path):
    out = html(tmp_path, busy={"calls": [{"model": "m<1>", "count": 2, "seconds": 41}],
                               "sprints": [{"project": "game", "id": "GO-1", "state": "IMPLEMENTING"}], "other": []})
    assert 'id="fru-now"' in out and 'id="fru-gap"' in out
    assert "2 calls to m&lt;1&gt;" in out and "<b>GO-1</b> of game" in out
    assert "3.0 GB: foundry.sqlite, the settings" in out and "not touched: training/raw.sqlite" in out
    assert 'id="fru-gap"' not in html(tmp_path)                    # nothing runs: nothing to wait for


def test_only_what_the_question_named_is_interrupted():
    """The page's own words to the server (the flow itself was used in a browser)."""
    js_ = (STATIC / "update.js").read_text(encoding="utf-8")
    assert 'anyway: a === "now" && !!busyHtml(fresh.busy)' in js_ and "anyway: true" not in js_
    assert 'e.body.code !== "busy"' in js_ and "if (here()) { seen" in js_


@node
def test_no_button_where_nothing_can_start(tmp_path):
    room = html(tmp_path, blocked={"code": "no_room", "text": "there is no room for the copy: 5 GB missing"})
    assert 'id="fru-now"' not in room and "There is no room" in room and 'href="#Data"' in room
    assert "router-update.sh" not in room                         # (nothing says that it helps there)
    assert "router-update.sh now --no-copy" in html(
        tmp_path, blocked={"code": "no_room", "text": "x"}, room={**view()["room"], "missing": 5 << 30})
    setup = html(tmp_path, blocked={"code": "no_helper", "text": "the helper is not set up"}, helper={
        "there": False, "beat": None, "facts": {}, "last": {}, "stuck": ""})
    assert 'id="fru-now"' not in setup and "cd /srv/router &amp;&amp; sudo bash install/router-update.sh setup" in setup
    opened = html(tmp_path, may=False, need="protect the page first")
    assert 'id="fru-now"' not in opened and "protect the page first" in opened
    assert "sudo bash install/router-update.sh now" in opened
    assert 'data-upd="auto"  disabled' in opened                    # nor "by itself"
    odd = html(tmp_path, may=False, folder="/srv/a b'; rm")
    assert "cd &#39;/srv/a b&#39;\\&#39;&#39;; rm&#39; &amp;&amp;" in odd


@node
def test_steps_and_results(tmp_path):
    def last(state, step, **more):
        return {"there": True, "beat": 1, "facts": {}, "stuck": "", "last": {
            "state": state, "step": step, "version": "0.2.0", "from": "0.1.0", "at": 9e9, "reason": "", "log": "", **more}}
    out = html(tmp_path, under_way=True, helper=last("working", "try"))
    assert "Installing v0.2.0" in out and out.count('class="m-done"') == 2 and out.count('class="m-now"') == 1
    assert 'id="fru-now"' not in out
    out = html(tmp_path, helper=last("back", "wait", reason="it <did> not answer", log="<b>x"))
    assert "went back to v0.1.0" in out and "it &lt;did&gt; not answer" in out and "&lt;b&gt;x" in out
    assert out.count('class="m-bad"') == 1 and 'id="fru-now"' in out
    out = html(tmp_path, version="0.2.0", available=False, helper=last("done", "wait"))
    assert "v0.2.0 was installed" in out and 'href="#Secrets"' in out
    # what went wrong on the way to a version that is behind us is history
    assert "was not installed" not in html(tmp_path, version="0.3.0", helper=last("failed", "build"))
    assert "was not installed" not in html(tmp_path, version="0.2.0", helper=last("failed", "check", **{"from": ""}))
    assert "is on GitHub, but it cannot be installed yet: its signature" in html(
        tmp_path, available=False, newest={"version": "0.2.0", "signed": False, "why": "its signature is missing"})
