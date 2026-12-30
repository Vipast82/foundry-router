"""Checks first (docs/plans/CHECKS_FIRST_PLAN.md, part 2), the router's side: the settings are
saved from the Automation page's own endpoint, the sprint's page gets what the coordinator
recorded and nothing else, and the page's section draws it."""
import json

import pytest

from foundry_automation import schema
from foundry_router.control_center import ControlCenter
from tests.test_control_center import COORD, cc, ingest, login, task_obs  # noqa: F401
from tests.test_control_ui_behavior import _script, between, run_js

HDR = {"X-Foundry-Automation": "1", "X-Foundry-Actor": "victor"}
RECORD = {"stage": "agreed", "commit": "a" * 40, "files": ["tests/checks/T_1_check.lua"],
          "labels": ["C1", "C2", "L3"], "reader": "Foundry-Kilo-Sonnet", "note": "1 remark(s)",
          "remarks": ["C2: the check presses F, the plan says E"], "sent_back": 1}


# ------------------------------------------------------------------ the settings

def test_the_four_settings_are_on_the_page_with_their_choices():
    by = schema.FIELDS_BY_KEY
    d = schema.AUTOMATION_DEFAULTS
    assert (d["checks_first"], d["checks_first_persona"], d["checks_first_files"], d["checks_first_command"]) == \
        ("off", "", [], [])
    assert schema._AUTO_ENUMS["checks_first"] == ("off", "trial", "on") == schema.CHECKS_FIRST_MODES
    for k in ("checks_first", "checks_first_persona", "checks_first_files", "checks_first_command"):
        assert len(schema._AUTO_DESC[k]) > 40, k
    said = schema._AUTO_DESC["checks_first"]                            # with the lock (checks_lock.py)
    assert "cannot edit them with its edit tools" in said and "does not yet" not in said
    assert list(by["automation.checks_first"].enum) == ["off", "trial", "on"]
    assert by["automation.checks_first_persona"].role_binding == "reviewer"


def test_the_page_lists_them_and_the_reader_is_a_persona_field(client):
    fields = {f["key"]: f for f in client.get("/admin/api/automation/schema").json()["fields"]}
    f = fields["automation.checks_first"]
    assert f["default"] == "off" and list(f.get("enum") or f.get("choices") or []) == ["off", "trial", "on"]
    assert fields["automation.checks_first_persona"].get("role_binding") == "reviewer"
    assert fields["automation.checks_first_files"]["default"] == []
    assert fields["automation.checks_first_command"]["default"] == []


@pytest.mark.parametrize("bad", ["../outside/*.txt", "/etc/x", "C:/x.txt", "a/../b", "", "x\ny"])
def test_check_file_patterns_stay_inside_the_checkout(bad):
    with pytest.raises(schema.SettingsError) as e:
        schema.automation_table("project.toml", {"checks_first_files": [bad]})
    assert "checks_first_files" in str(e.value)
    assert schema.automation_table("project.toml", {"checks_first_files": ["tests/{task_}_*.py"]})[
        "checks_first_files"] == ["tests/{task_}_*.py"]


def test_the_setting_is_saved_from_the_pages_own_endpoint(client):
    pid = "animaluprising"
    d = client.get(f"/admin/api/automation/projects/{pid}/draft").json()
    doc = d["doc"]
    auto = doc.setdefault("settings", {}).setdefault("automation", {})
    assert auto.get("checks_first", "off") == "off"
    auto.update(checks_first="trial", checks_first_persona="Foundry-Kilo-Opus")
    r = client.put(f"/admin/api/automation/projects/{pid}/draft", json={"doc": doc, "etag": d["etag"]}, headers=HDR)
    assert r.status_code == 200, r.text
    ch = {c["path"]: c for c in client.get(f"/admin/api/automation/projects/{pid}/diff").json()["changes"]}
    assert "automation.checks_first" in ch and "automation.checks_first_persona" in ch
    again = client.get(f"/admin/api/automation/projects/{pid}/draft").json()
    assert again["doc"]["settings"]["automation"]["checks_first"] == "trial"
    ok = client.post(f"/admin/api/automation/projects/{pid}/validate", json={"doc": again["doc"]}, headers=HDR).json()
    assert not [e for e in ok["errors"] if "checks_first" in json.dumps(e)]
    # a value that is none of the three does not pass the page's check, with the setting named
    again["doc"]["settings"]["automation"]["checks_first"] = "sometimes"
    bad = client.post(f"/admin/api/automation/projects/{pid}/validate", json={"doc": again["doc"]}, headers=HDR).json()
    assert bad["ok"] is False
    assert any("checks_first" in json.dumps(e) and "off" in json.dumps(e) for e in bad["errors"]), bad["errors"]


# ------------------------------------------------------------------ the sprint's page

def view(client, tid="T-1", pid="proj"):
    r = client.get(f"/control/api/tasks/{pid}/{tid}/view")
    assert r.status_code == 200, r.text
    return r.json()["view"]


def test_the_sprints_view_carries_what_the_coordinator_recorded(client, cc):  # noqa: F811
    ingest(client, task_obs("IMPLEMENTING", checks_first=RECORD), headers=COORD)
    login(client)
    v = view(client)["checks_first"]
    assert v == {**RECORD, "group": "", "why": "", "red_first": "", "answered": False,
                 "locked": False, "retried": False, "requests": []}       # an older coordinator's record
    ingest(client, task_obs("IMPLEMENTING", checks_first={**RECORD, "locked": True, "retried": True, "requests": [
        {"n": 1, "file": "tests/checks/T_1_check.lua", "check": "C2", "wrong": "w", "should": "s",
         "answer": "yes", "who": "Foundry-Kilo-Sonnet", "why": "y", "changed": True, "secret": "x"}]}),
        headers=COORD)
    v = view(client)["checks_first"]
    assert v["locked"] is True and v["retried"] is True
    assert v["requests"] == [{"n": 1, "file": "tests/checks/T_1_check.lua", "check": "C2", "wrong": "w",
                              "should": "s", "answer": "yes", "who": "Foundry-Kilo-Sonnet", "why": "y",
                              "changed": True, "change_note": ""}]
    # what the page does not draw does not travel with the task either
    t0 = client.get("/control/api/overview").json()["tasks"][0]
    assert "checks_first" not in (t0.get("data") or {})
    t = client.get("/control/api/overview").json()["tasks"][0]
    assert t["task_view"]["checks_first"]["stage"] == "agreed"


def test_a_coordinator_that_says_nothing_gives_nothing(client, cc):  # noqa: F811
    ingest(client, task_obs("IMPLEMENTING"), headers=COORD)
    login(client)
    assert view(client)["checks_first"] is None


@pytest.mark.parametrize("sent", ["agreed", ["agreed"], 5, {}, None])
def test_what_is_not_a_record_is_not_shown(sent):
    assert ControlCenter._checks_first_view(sent) is None


def test_the_view_takes_known_keys_only_and_bounds_each():
    v = ControlCenter._checks_first_view({
        "stage": "<img src=x>", "commit": "c" * 500, "files": ["f" * 900] * 50, "labels": "C1",
        "reader": {"a": 1}, "note": None, "remarks": ["r" * 900] * 40, "sent_back": "many",
        "accept": "secret", "writer": "x", "base": "y", "why": "w" * 900, "group": "with", "red_first": 7})
    assert v["stage"] == "" and len(v["commit"]) == 64 and len(v["files"]) == 20 and len(v["files"][0]) == 300
    assert v["labels"] == [] and v["note"] == "" and len(v["remarks"]) == 12 and len(v["remarks"][0]) == 400
    assert v["sent_back"] == 0 and len(v["why"]) == 400 and v["group"] == "with" and v["red_first"] == "7"
    assert not {"accept", "writer", "base"} & set(v)
    assert ControlCenter._checks_first_view({"stage": "skipped", "sent_back": 99})["sent_back"] == 9
    assert ControlCenter._checks_first_view({"stage": "agreed", "sent_back": float("inf")})["sent_back"] == 0
    assert ControlCenter._checks_first_view({"stage": "agreed", "answered": "yes"})["answered"] is False


def _draw(tmp_path, record):
    s = _script()
    fn = between(s, "const CHECKS_STAGE", "function sprintPill(") + between(s, "function sprintPill(", "\n") + "\n"
    kv = between(s, "function kv(rows)", "\n") + "\n"
    return run_js(tmp_path, 'const short = (s, n = 10) => s ? String(s).slice(0, n) : "";\n' + kv + fn
                  + f"console.log(JSON.stringify(checksFirstHtml({json.dumps(record)})));")


def test_the_page_draws_the_record(tmp_path):
    html = _draw(tmp_path, {**RECORD, "answered": True, "group": "with", "red_first": "not run: lune not on PATH"})
    unread = _draw(tmp_path, {**RECORD, "answered": False, "note": "no answer from the reader in time", "remarks": []})
    assert "Not read" in unread and "no answer from the reader in time" in unread and "Read by" not in unread
    assert "asked: Foundry-Kilo-Sonnet" in unread
    for piece in ("agreed", "<code>aaaaaaaaaaaa</code>", "<code>tests/checks/T_1_check.lua</code>", "C1, C2, L3",
                  "Read by", "Foundry-Kilo-Sonnet", "1 remark(s)", "<li>C2: the check presses F, the plan says E</li>",
                  "1 time(s)", "not run: lune not on PATH", "with the step",
                  "This coordinator is an older version: it records the checks and does not stop"):
        assert piece in html, piece                    # RECORD is what an older coordinator sends
    held = _draw(tmp_path, {**RECORD, "answered": True, "locked": True, "retried": True, "requests": [
        {"n": 1, "file": "tests/checks/T_1_check.lua", "check": "C2", "wrong": "<b>it wants F</b>",
         "should": "it must want E", "answer": "no", "who": "Foundry-Kilo-Sonnet", "why": "the plan says F"},
        {"n": 2, "file": "tests/checks/T_1_check.lua", "wrong": "a typo", "should": "Shop", "answer": "yes",
         "who": "victor", "why": "allowed by the owner", "changed": True},
        {"n": 3, "file": "tests/checks/T_1_check.lua", "wrong": "x", "should": "y", "answer": ""},
        {"n": 4, "file": "tests/checks/T_1_check.lua", "wrong": "x", "should": "y", "answer": "yes", "who": "v", "why": "y"}]})
    for piece in ("cannot edit these files with its edit tools", "Adding checks is allowed",
                  "Requests to change an agreed check", "&lt;b&gt;it wants F&lt;/b&gt;", "Should say: it must want E",
                  "Foundry-Kilo-Sonnet: the plan says F", "victor: allowed by the owner",
                  "The check was changed and recorded again.", ">waiting<", "started a second time"):
        assert piece in held, piece
    assert "<b>it wants F</b>" not in held and "an older version" not in held and "The change is being made." in held
    changing = _draw(tmp_path, {**RECORD, "stage": "changing", "locked": True})
    assert "one check is being changed as agreed" in changing and "cannot edit these files" in changing
    skipped = _draw(tmp_path, {"stage": "skipped", "why": "a tier C sprint"})
    assert "not for this sprint" in skipped and "a tier C sprint" in skipped and "does not stop" not in skipped
    assert "cannot edit" not in skipped
    assert "Nothing recorded." in _draw(tmp_path, None) and "Nothing recorded." in _draw(tmp_path, {})


def test_nothing_a_session_or_a_model_wrote_reaches_the_page_as_html(tmp_path):
    bad = '<img src=x onerror="alert(1)">'
    html = _draw(tmp_path, {"stage": "not_agreed", "why": bad, "files": [bad], "labels": [bad], "reader": bad,
                            "note": bad, "remarks": [bad], "red_first": bad, "commit": bad, "group": bad})
    assert "<img" not in html and "&lt;img src=x" in html


def test_the_section_has_its_place_on_the_sprints_page():
    s = _script()
    assert 'const SECTIONS_V5 = ["checks"];' in s
    assert '"identity", ...SECTIONS_V3, ...SECTIONS_V5, ...SECTIONS_V4, "builds", ...SECTIONS_V6' in s
    assert 'checks: "Checks agreed before the build"' in s
    assert "  checks(s) {" in s and "return checksFirstHtml(v.checks_first);" in s
