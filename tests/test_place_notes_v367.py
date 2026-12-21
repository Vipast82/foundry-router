"""v0.181.367: the settings page says when a game's place ids in its settings and in its
game.toml differ. The coordinator reports it in its heartbeat (`games`); the page asks with
the rule warnings, and a session sees only its own projects."""

import json
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from foundry_router.automation_store import StoreError
from foundry_router.control_center import CONTRACT, ControlCenter
from tests.test_control_center import COORD, OP_B_KEY, cc, login  # noqa: F401

PAGE = Path(__file__).resolve().parents[1] / "foundry_router" / "ui" / "static" / "automation.html"
NOTE = "game.toml [ids] test_place = 101, the project's roblox.test_place_id = 7"


def _beat(client, games):
    r = client.post("/v1/foundry/telemetry/heartbeat", headers=COORD, json={
        "source": {"id": "coordinator:ws", "kind": "coordinator", "version": "0.181.367",
                   "capabilities": {"actions": []}},
        "contract": CONTRACT, "coordinator_version": "0.181.367", "features": [],
        "sent_ts": time.time(), "projects": ["proj"], "games": games})
    assert r.status_code == 200, r.text


def _check(client, h, project="proj"):
    r = client.post("/control/api/automation/check", headers=h,
                    json={"doc": {}, "project": project})
    assert r.status_code == 200, r.text
    return r.json()


def test_the_check_answers_with_the_projects_place_notes(client, cc):
    h = login(client)
    assert _check(client, h)["settings"] == []                 # no coordinator yet
    _beat(client, {"proj": {"place_notes": [NOTE, 5, "x" * 900]}, "other": {"place_notes": ["no"]}})
    got = _check(client, h)
    assert got["settings"][0] == NOTE and len(got["settings"]) == 2
    assert len(got["settings"][1]) <= 510 and "warnings" in got
    # a session kept to another project gets none of them
    assert _check(client, login(client, OP_B_KEY))["settings"] == []


def test_an_older_coordinator_or_a_broken_block_gives_none(client, cc):
    h = login(client)
    _beat(client, {"proj": "nonsense"})
    assert _check(client, h)["settings"] == []
    _beat(client, ["nonsense"])
    assert _check(client, h)["settings"] == []


def test_another_projects_block_is_cut_from_a_limited_sessions_sources():
    assert "games" in ControlCenter._PER_PROJECT


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_the_page_shows_them_escaped_and_nothing_when_there_are_none(tmp_path):
    s = PAGE.read_text(encoding="utf-8")
    fn = re.search(r"function placeNotesHtml\(\) \{.*?\n\}", s, re.S).group(0)
    f = tmp_path / "t.js"
    f.write_text('const esc = s => String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;");\n'
                 "const S = {};\n" + fn + "\nconst none = placeNotesHtml();\n"
                 'S.placeNotes = ["a <b>", "c"];\n'
                 "console.log(JSON.stringify([none, placeNotesHtml()]));\n", encoding="utf-8")
    r = subprocess.run(["node", str(f)], capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    none, html = json.loads(r.stdout)
    assert none == "" and "<li>a &lt;b></li><li>c</li>" in html and 'role="status"' in html
    # the settings view draws it, and the check that fills it names the project
    assert '<div id="place-notes">${placeNotesHtml()}</div>' in s
    assert "project: pid}" in s


def test_a_slot_never_gets_a_live_place(app, client):
    """Its gates use the slot's place as the TEST place, so a LIVE one is refused when it is
    saved, by either route, and nothing is written."""
    from tests.test_machines import _add, _deployed, _svc
    _deployed(app)
    svc = _svc(app)
    _add(client)
    st = svc.automation
    d = st.draft("animaluprising", "t")
    d["doc"]["settings"].setdefault("animaluprising", {}).update(
        live_universe_id=901, never_publish_place_ids=[801])
    d = st.save_draft("animaluprising", d["doc"], d["etag"], "t")
    st.deploy("animaluprising", d["etag"], "t", "ids")
    slot = lambda: st.deployed("animaluprising")["doc"]["settings"]["slots"]["slot-2"]
    host = "/admin/api/machines/slot-2/host"
    before = slot()
    for body, words in (({"place_id": 801}, "never-publish list"),
                        ({"place_id": 5, "universe_id": 901}, "LIVE universe")):
        r = client.post(host, json=body)
        assert r.status_code == 409 and words in r.text, (body, r.text)
    assert slot() == before
    with pytest.raises(StoreError) as e:                        # the slot's own never list
        st.put_slot("animaluprising", "slot-2", {"place_id": 7, "rojo_never_place_ids": [7]}, "t")
    assert e.value.code == "live_place" and slot() == before
    assert client.post(host, json={"place_id": 5, "universe_id": 6}).status_code == 200
    # a move that fails puts back what the slot had, also a place saved before this check
    st.put_slot("animaluprising", "slot-2", {"place_id": 801}, "t", undo=True)
    assert slot()["place_id"] == 801
    assert client.post(host, json={"vnc_lan": False}).status_code == 200     # not about the place
