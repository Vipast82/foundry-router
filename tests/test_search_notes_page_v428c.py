"""v0.181.428 on the router: the two settings (notes by words and files, the sessions' own search), the
Memory page's part "Notes to look at", its button's action, and the lessons whose range fits no open sprint."""

import json
import shutil
from pathlib import Path

import pytest

from foundry_automation import schema
from foundry_router import note_care
from foundry_router.control_center import ADMIN_ACTIONS, ControlCenter
from tests.test_chat_memory import _beat, memory_obs
from tests.test_checks_first_page import HDR
from tests.test_control_center import COORD, cc, ingest, login  # noqa: F401
from tests.test_control_ui_behavior import between, run_js

STATIC = Path(__file__).resolve().parents[1] / "foundry_router" / "ui" / "static"
node = pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
NOTE = {"file": "KNOWN_ISSUES.md", "heading": "Shop", "text": "- <b>The lamp</b> is drawn twice."}
CARE = {"ts": 5.0, "notes": 40, "doubles": [{"drop": NOTE, "keep": {**NOTE, "text": "- The lamp is drawn twice."}, "why": "word for word the same"}],
        "doubles_total": 3, "gone": [{"note": NOTE, "files": ["src/old.lua"]}], "gone_total": 1, "secret": "x"}


def test_the_settings_are_on_the_page_off_as_delivered_and_saved_from_it(client):
    d = schema.AUTOMATION_DEFAULTS
    assert (d["memory_choice"], d["session_search"]) == ("files", False)
    fields = {f["key"]: f for f in client.get("/admin/api/automation/schema").json()["fields"]}
    assert fields["automation.memory_choice"]["enum"] == ["files", "words_files"]
    assert fields["automation.session_search"]["type"] == "bool"
    assert all(len(schema._AUTO_DESC[k]) > 40 for k in ("memory_choice", "session_search"))
    url = "/admin/api/automation/projects/animaluprising"
    got = client.get(f"{url}/draft").json()
    doc = got["doc"]
    doc.setdefault("settings", {}).setdefault("automation", {}).update(memory_choice="words_files", session_search=True)
    r = client.put(f"{url}/draft", json={"doc": doc, "etag": got["etag"]}, headers=HDR)
    assert r.status_code == 200, r.text
    again = client.get(f"{url}/draft").json()["doc"]
    assert {k: again["settings"]["automation"][k] for k in ("memory_choice", "session_search")} == {
        "memory_choice": "words_files", "session_search": True}
    ok = client.post(f"{url}/validate", json={"doc": again}, headers=HDR).json()
    assert not [e for e in ok["errors"] if "memory_choice" in json.dumps(e) or "session_search" in json.dumps(e)]
    again["settings"]["automation"]["memory_choice"] = "best"
    bad = client.post(f"{url}/validate", json={"doc": again}, headers=HDR).json()
    assert bad["ok"] is False and any("memory_choice" in json.dumps(e) for e in bad["errors"])


def page(client):
    return client.get("/control/api/memory?project=proj").json()["snapshot"]["data"]


def test_the_list_and_the_searchs_state_reach_the_page(client, cc):  # noqa: F811
    ingest(client, memory_obs(care=CARE, search_tool={"on": False, "why": "kilo.jsonc was left as it is"}))
    login(client)
    d = page(client)
    assert d["search_tool"] == {"on": False, "why": "kilo.jsonc was left as it is"}
    assert d["care"]["doubles"] == CARE["doubles"] and d["care"]["gone"] == CARE["gone"] and d["care"]["doubles_total"] == 3
    assert "secret" not in d["care"]


@pytest.mark.parametrize("sent", [{}, {"care": None, "search_tool": None}, {"care": "x", "search_tool": [1]}])
def test_without_them_the_snapshot_is_as_before(client, cc, sent):  # noqa: F811
    ingest(client, memory_obs(**sent))
    login(client)
    assert not {"care", "search_tool"} & set(page(client))


def test_the_button_needs_a_coordinator_that_can(client, cc):  # noqa: F811
    h = login(client)
    body = {"kind": "memory_check", "project_id": "proj", "file": "", "heading": "", "text": ""}
    _beat(client)
    r = client.post("/control/api/actions", json={**body, "idempotency_key": "k-0000001"}, headers=h)
    assert r.status_code == 409 and "cannot check its notes" in r.text
    _beat(client, features=("project_memory", "memory_check"))
    r = client.post("/control/api/actions", json={**body, "idempotency_key": "k-0000002"}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["summary"] == "look the notes through (proj)" and ControlCenter._prep_payload("memory_check", body) == {}
    assert "memory_check" in ADMIN_ACTIONS


# ---- the lessons ------------------------------------------------------------------------------------

def lesson(db, text, scope, state="active"):
    cols = {r["name"] for r in db.query("PRAGMA table_info(lessons)")}
    row = {k: v for k, v in {"text": text, "rule": text, "scope": scope, "state": state, "seen": 3, "last_seen": 1.0, "anchor": text,
                             "first_seen": 1.0, "created_ts": 1.0, "updated_ts": 1.0, "tasks": "[]", "sources": "[]", "examples": "[]",
                             "kind": "review"}.items() if k in cols}
    db.execute(f"INSERT INTO lessons ({','.join(row)}) VALUES ({','.join('?' * len(row))})", list(row.values()))


def test_lessons_no_waiting_sprint_can_match_are_listed_with_a_proposal(client, cc):  # noqa: F811
    db = cc.db
    for t, s in (("AB-C12", "QUEUED"), ("XY-3", "COMPLETE"), ("UI-4", "IMPLEMENTING")):
        db.execute("INSERT INTO cc_tasks (project_id, task_id, state, data, source_ts, received_ts, seq) VALUES ('proj',?,?,'{}',1,1,1)", (t, s))
    for text, scope in (("fits", "AB-C*"), ("everywhere", ""), ("too narrow", "AB-D1"), ("over", "XY-3,XY-4"), ("one of two", "ZZ*, UI*")):
        lesson(db, text, scope)
    lesson(db, "not approved", "XY*", "proposed")
    login(client)
    got = client.get("/control/api/memory/lessons").json()
    assert (got["total"], got["sprints"]) == (2, 2)
    by = {x["rule"]: x for x in got["lessons"]}
    assert set(by) == {"too narrow", "over"}
    assert by["too narrow"]["wider"] == "AB*" and "widen its range to AB*" in by["too narrow"]["proposal"]
    assert by["over"]["wider"] == "" and "retire it" in by["over"]["proposal"]
    assert [dict(r) for r in db.query("SELECT scope FROM lessons WHERE rule='too narrow'")] == [{"scope": "AB-D1"}]


def test_the_lessons_are_for_admins(client, cc, monkeypatch):  # noqa: F811
    from foundry_router import control_api
    assert client.get("/control/api/memory/lessons").status_code == 401
    login(client)
    real = control_api._op
    monkeypatch.setattr(control_api, "_op", lambda *a, **k: {**real(*a, **k), "role": "user"})
    assert client.get("/control/api/memory/lessons").status_code == 403
    monkeypatch.setattr(control_api, "_op", lambda *a, **k: {**real(*a, **k), "projects": ["proj"]})     # one project of several
    r = client.get("/control/api/memory/lessons")
    assert r.status_code == 403 and "all projects" in r.text
    assert note_care.MOST == 100


# ---- the page ---------------------------------------------------------------------------------------

def shown(tmp_path, d, me="admin", lessons=None):
    src = (STATIC / "automation.html").read_text(encoding="utf-8")
    block = between(src, "function memCareHtml(d)", "function memCandidatesHtml(d)")
    return run_js(tmp_path, f"""
const when = () => "today";
const S = {{me: {{role: {json.dumps(me)}}}, mem: {{busy: false, lessons: {json.dumps(lessons)}}}}};
{block}
console.log(JSON.stringify(memCareHtml({json.dumps(d)})));""")


@node
def test_the_page_shows_each_with_what_could_be_done(tmp_path):
    h = shown(tmp_path, {"care": CARE, "search_tool": {"on": False, "why": "no role rules"}}, lessons={
        "lessons": [{"rule": "Look twice", "scope": "AB-D1", "proposal": "widen its range to AB*"}], "total": 1})
    assert "Not in place: no role rules" in h and "Take out:" in h and "Keep:" in h and "2 more are not shown" in h
    assert "Deleted: src/old.lua" in h and "widen its range to AB*" in h and "<b>The lamp" not in h
    assert h.count("<button") == 1 and 'data-act="m-care"' in h            # the only button asks for the list
    assert "changes" not in h.split("Check the notes")[0].split("Notes to look at")[1] or "only lists" in h


@node
def test_in_place_with_something_left_out_says_both(tmp_path):
    h = shown(tmp_path, {"search_tool": {"on": True, "why": "Foundry Client does not manage <OpenCode>"}})
    assert "In place: new building sessions" in h and "But Foundry Client does not manage &lt;OpenCode&gt;." in h
    assert "But" not in shown(tmp_path, {"search_tool": {"on": True, "why": ""}})


@node
def test_as_delivered_the_page_has_the_button_and_a_user_sees_none(tmp_path):
    h = shown(tmp_path, {"entries": []})
    assert "Not checked yet" in h and "own search" not in h
    assert shown(tmp_path, {"care": CARE}, me="user").strip() == ""


def test_the_click_reads_the_lessons_and_sends_the_action():
    src = (STATIC / "automation.html").read_text(encoding="utf-8")
    click = between(src, 'else if (a === "m-care")', 'else if (a === "m-slice")')
    assert '.projects || []).length) try' in click             # (not asked for a sign-in to some projects)
    assert 'api("memory/lessons")' in click and 'memAction("memory_check"' in click
    assert '${pb ? "" : memCareHtml(d)}' in src
