"""v0.181.421: what became of the sessions of finished sprints, on the router: the coordinator's
post, the grade of an example, past work, the exports, the Training page and the sprint's page."""

import json
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from foundry_coordinator import session_grades as SG
from foundry_router import control_center as CCM
from foundry_router import new_game
from foundry_router import training_quality as tq
from foundry_training.sessions import TIER_WORDS, TIERS, tier_of
from tests.test_budgets import STATE, ledgered  # noqa: F401 (fixture)
from tests.test_control_center import COORD as CC_COORD
from tests.test_control_center import cc  # noqa: F401
from tests.test_recall_checked_v416 import Router
from tests.test_training_capture import COORD, _bind, _chat, _setup

URL = "/v1/foundry/training/grades"
STATIC = Path(__file__).resolve().parents[1] / "foundry_router" / "ui" / "static"
node = pytest.mark.skipif(not shutil.which("node"), reason="node not installed")


def row(sid, grade="accepted", **kw):
    return {"session_id": sid, "grade": grade, "why": "", "at_once": True, "commits": [["a" * 40, "b" * 40]], **kw}


def post(task="T1", *rows, **kw):
    return {"project_id": "game", "task_id": task, "rows": list(rows), **kw}


# ---- the endpoint -----------------------------------------------------------------------------------

def test_the_post_is_checked_whole_and_the_newest_answer_counts(ledgered, client):  # noqa: F811
    _setup(ledgered, projects=["game"])
    db = ledgered.db
    for bad in ([], {}, post("T1", {"grade": "accepted"}), post("T1", row("s1"), row("s2", "good")),
                {"project_id": "game", "rows": []}, post("T1", *[row(f"s{i}") for i in range(tq.MAX_GRADES + 1)])):
        assert client.post(URL, headers=COORD, json=bad).status_code == 400
    assert db.query("SELECT * FROM session_grades") == []        # nothing of a bad post was kept
    body = post("T1", row("s1"), row("s2", "repaired", why="review", repaired_by="s1"),
                files=["src/a.lua", "docs/b.md"], files_total=2, approved_head="c" * 40)
    assert client.post(URL, headers=COORD, json=body).json()["recorded"] == 2
    ids = [r["id"] for r in db.query("SELECT id FROM session_grades ORDER BY id")]
    assert client.post(URL, headers=COORD, json=body).json()["recorded"] == 0   # the same again: no change
    assert [r["id"] for r in db.query("SELECT id FROM session_grades ORDER BY id")] == ids
    assert client.post(URL, headers=COORD, json=post("T1", row("s1", "dropped", why="track_given_up"))
                       ).json()["recorded"] == 1
    got = client.get(URL, headers=COORD, params={"after_id": ids[-1]}).json()
    assert [(g["session_id"], g["grade"]) for g in got["grades"]] == [("s1", "dropped")]
    assert tq.grade_counts(db) == {"game": {"dropped": 1, "repaired": 1}}
    assert tq.sprint_files(db, "game", "T1")["files"] == ["src/a.lua", "docs/b.md"]
    assert client.post(URL, headers={"Authorization": "Bearer kk"}, json=body).status_code in (401, 403)


def test_the_game_projects_records_go_with_the_game():
    assert {"session_grades", "sprint_files"} <= set(new_game.DATA_TABLES)


def test_which_sessions_have_calls(ledgered, client, tmp_path, monkeypatch):  # noqa: F811
    import sqlite3

    from foundry_router import training_prep
    _setup(ledgered, projects=["game"])
    monkeypatch.setattr(training_prep, "_dirs", lambda svc: {"store": tmp_path / "prepared"})
    ask = {"project_id": "game", "session_ids": ["s1", "s2", "s3"]}
    assert client.post(URL + "/calls", headers=COORD, json=ask).status_code == 409
    (tmp_path / "prepared").mkdir()
    c = sqlite3.connect(tmp_path / "prepared" / "normalized.sqlite")
    c.execute("CREATE TABLE events (project_id, session_id, event_type, deleted)")
    c.executemany("INSERT INTO events VALUES (?,?,?,?)", [("game", "s1", "model_call", 0), ("game", "s2", "model_call", 1),
                                                          ("else", "s3", "model_call", 0)])
    c.commit()
    c.close()
    assert client.post(URL + "/calls", headers=COORD, json=ask).json() == {"sessions": ["s1"]}
    assert client.post(URL + "/calls", headers=COORD, json={"session_ids": "x"}).status_code == 400


# ---- the grade of an example ---------------------------------------------------------------------------

@pytest.mark.parametrize("labels, down, grade, want", [
    (["gate_pass"], False, "", "verified"), (["gate_pass"], False, "accepted", "verified"),
    (["gate_pass"], False, "dropped", "verified"), (["gate_pass"], False, "repaired", "verified"),
    ([], False, "accepted", "accepted"), ([], True, "accepted", "failed"), ([], False, "repaired", "repaired"),
    (["review_changes"], False, "", "failed"), (["review_changes"], False, "accepted", "repaired"),
    (["review_changes", "gate_pass"], False, "repaired", "repaired"), (["gate_fail"], False, "dropped", "failed"),
    ([], False, "dropped", "failed"), ([], False, "no_commit", "ok"), ([], False, "not_known", "ok"),
    ([], False, "", "ok")])
def test_how_a_grade_is_read_beside_the_steps_own_labels(labels, down, grade, want):
    assert tier_of(["ok"], labels, down, grade) == want
    if not grade:
        assert tier_of(["ok"], labels, down) == want


def test_every_tier_has_its_words():
    assert set(TIER_WORDS) == set(TIERS)


async def test_the_dataset_and_past_work_use_the_grades(tmp_path, monkeypatch):
    r = Router(tmp_path, monkeypatch, ["verified", "accepted"])
    r.chat("r1", "s1", "how do I restart nginx proxy manager on my homelab container?", "KEPT: restart it",
           logged=False)                                        # its call is gone from the request log
    r.chat("r2", "s2", "which container runs the crawler service on the homelab today?", "BACK: host nine")
    r.chat("r3", "s3", "please fix the nginx proxy manager upstream timeout problem", "CHECKED: raised it")
    r.chat("r4", "s4", "summarise this page about proxy hardening for the firewall please", "PLAIN: here it is")
    r.label("r3", "gate_pass")
    r.label("r2", "review_changes")
    before = r.prepare()
    assert before == {"verified": 1, "failed": 1, "unknown": 1, "ok": 1}
    tq.add_grades(r.db, {"project_id": "chat", "task_id": "T-1", "rows": [row("s1"), row("s2", "repaired"), row("s3")]})
    assert r.prepare() == {"verified": 1, "accepted": 1, "repaired": 1, "ok": 1}
    assert await r.build() == {"KEPT": "accepted", "CHECKED": "verified"}       # never what was sent back
    text, _notes = await r.prompt()
    assert "its sprint was approved with this work in it" in text
    r.cfg.recall.tiers = ["verified"]
    text, _notes = await r.prompt()
    assert "CHECKED" in text and "KEPT" not in text              # the default stays: only checked work
    r.cfg.recall.tiers = ["verified", "accepted"]
    tq.add_grades(r.db, {"project_id": "chat", "task_id": "T-1", "rows": [row("s1", "dropped")]})
    r.prepare()
    assert (await r.build())["KEPT"] == "failed"                 # its track was given up later
    text, _notes = await r.prompt()
    assert "CHECKED" in text and "KEPT" not in text


def test_a_sprint_of_three_thousand_calls_has_one_grade_for_all(tmp_path):
    from foundry_router.db import Database
    db = Database(tmp_path / "r.sqlite")
    tq.add_grades(db, {"project_id": "game", "task_id": "T1", "rows": [row("s1")]})
    calls = [{"kind": "backend_call", "project_id": "game", "session_id": "s1", "request_id": f"r{i}"} for i in range(3000)]
    db.executemany("INSERT INTO request_log (ts, persona, status, outcome, request_id) VALUES (?,?,?,?,?)",
                   [("t", "P", "ok", "ok", c["request_id"]) for c in calls])
    tq.attach(db, calls)
    assert all(tq.passes(c, "accepted") and tq.passes(c, "ok") and not tq.passes(c, "verified") for c in calls)
    db.execute("INSERT INTO training_outcomes (ts, request_id, label, source, project_id, task_id) "
               "VALUES (1,'r0','review_changes','t','game','T1')")
    tq.attach(db, calls[:1])
    assert not tq.passes(calls[0], "accepted")                   # a step that was sent back stays out


def test_the_download_takes_accepted(ledgered, client):  # noqa: F811
    _setup(ledgered, projects=["game"])
    _bind(client, "s1", "game")
    assert _chat(client, "s1").status_code == 200
    get = lambda q: [x for x in client.get(f"/admin/api/training/capture/download?quality={q}").text.splitlines() if x]  # noqa: E731
    assert len(get("ok")) == 1 and get("verified") == get("accepted") == []
    client.post(URL, headers=COORD, json=post("T1", row("s1")))
    assert len(get("accepted")) == 1 and get("verified") == []
    assert client.get("/admin/api/training/capture/download?quality=good").status_code == 400


def test_the_workstations_export_takes_accepted(tmp_path, monkeypatch):
    from foundry_training.adapters import foundry as FA
    from foundry_training.export import export
    from tests.training.helpers import (capture_db, capture_rows, kilo_export, pipeline, profile,
                                        workspace)
    from tests.training.test_capture_everything import PID
    ws, _base, _head = workspace(tmp_path)
    recs = list(FA.from_db(capture_db(tmp_path, capture_rows(kilo_export()))))
    for r in recs:
        r["quality"] = {"outcome": "ok", "status": "ok", "feedback": None, "labels": []}
    sid = next(r["session_id"] for r in recs if r["kind"] == "backend_call")
    given = [{"id": 1, "ts": time.time(), "project_id": PID, "session_id": sid, "task_id": "T", "grade": "dropped"}]
    monkeypatch.setattr(FA, "from_api", lambda url, key, after=0, **kw: iter([r for r in recs if r["id"] > after]))
    monkeypatch.setattr(FA, "outcomes_from_api", lambda url, key, after=0, **kw: iter(()))
    monkeypatch.setattr(FA, "grades_from_api", lambda url, key, after=0, **kw: iter([g for g in given if g["id"] > after]))
    p = pipeline(tmp_path, [profile(tmp_path, PID, ws)])
    cfg = p._cfg(PID)
    cfg.exclude = True
    cfg.export["calls_quality"] = "accepted"

    def made():
        return export(p.store, [PID], "calls", "chatml-tools", {PID: cfg})["examples"]
    p.ingest_foundry(url="http://router.invalid", key="k")
    assert made() == 0
    given.append({**given[0], "id": 2, "grade": "accepted"})      # the newest answer counts
    assert p.ingest_foundry(url="http://router.invalid", key="k")["grades"] == 1
    assert made() > 0
    cfg.export["calls_quality"] = "verified"
    assert made() == 0


# ---- the pages ----------------------------------------------------------------------------------------------

RUN = {"state": "done", "op": "count", "by": "<x>", "done": 2, "total": 2, "started": 1.0, "ended": 2.0, "secret": "x",
       "counts": {"sprints": 2, "sessions": 5, "grades": {"accepted": 3, "dropped": 1, "repaired": 1},
                  "why": {"repaired: review": 1, "dropped: not_in_result": 1},
                  "months": {"2026-10": {"sessions": 5, "asked": 5, "without_calls": 2}},
                  "dropped": [{"task_id": "T<1>", "session_id": "ses-1", "why": "not_in_result", "commits": ["abc"]}],
                  "problems": ["T9: <b>gone</b>"]}}


def _beat(client, features=("grade_work",), grades=None):
    body = {"source": {"id": "coordinator:ws", "kind": "coordinator", "version": "x", "capabilities": {"actions": []}},
            "contract": CCM.CONTRACT, "coordinator_version": "x", "features": list(features),
            "projects": ["game", "new"], "sent_ts": time.time(), "grades": grades or {}}
    assert client.post("/v1/foundry/telemetry/heartbeat", headers=CC_COORD, json=body).status_code == 200


def _grades(client):
    return client.get("/admin/api/training").json()["grades"]


def test_the_training_page_gets_the_counts_and_the_last_pass(client, cc):  # noqa: F811
    assert _grades(client) == {}
    tq.add_grades(cc.db, post("T1", row("s1"), row("s2", "no_commit")))
    assert _grades(client) == {"game": {"here": {"accepted": 1, "no_commit": 1}, "online": False, "run": None}}
    _beat(client, grades={"game": RUN, "new": "text"})
    g = _grades(client)
    assert g["game"]["online"] and g["new"] == {"here": {}, "online": True, "run": None}
    r = g["game"]["run"]
    assert "secret" not in r and r["grades"]["accepted"] == 3 and r["months"]["2026-10"]["without_calls"] == 2
    assert r["dropped"][0]["commits"] == ["abc"] and r["state"] == "done"


def test_the_button_is_an_admins_and_goes_to_a_coordinator_that_can(client, cc):  # noqa: F811
    go = lambda **b: client.post("/admin/api/training/grades", json=b)       # noqa: E731
    assert go(project="game", op="count").status_code == 409
    _beat(client, features=())
    assert go(project="game", op="count").status_code == 409                 # an older coordinator
    _beat(client)
    r = go(project="game", op="count")
    assert r.status_code == 200 and "count what became of" in r.json()["action"]["summary"]
    [a] = cc.db.query("SELECT kind, payload, project_id FROM cc_actions")
    assert (a["kind"], json.loads(a["payload"]), a["project_id"]) == ("grade_work", {"op": "count"}, "game")
    assert go(project="game", op="write").status_code == go(project="game", op="stop").status_code == 200
    assert go(project="game", op="delete").status_code == go(project="", op="count").status_code == 400
    with pytest.raises(CCM.ControlError) as e:
        cc.create_action("son", ["game"], {"kind": "grade_work", "project_id": "game", "op": "write",
                                           "idempotency_key": "kuseraaaa"}, scopes=["operator"], role="user")
    assert e.value.status == 403


def test_a_chat_grades_nothing_unless_an_admin_opened_it():
    from foundry_router.chat_router_tools import _admin_path_problem as problem
    assert "Finished work" in problem("/admin/api/training/grades", "POST")
    assert problem("/admin/api/training/grades", "POST", full=True) == ""
    assert problem("/admin/api/training", "GET") == ""


def _js(tmp_path, code):
    f = tmp_path / "t.js"
    f.write_text(code, encoding="utf-8")
    r = subprocess.run(["node", str(f)], capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr[:3000]
    return json.loads(r.stdout)


ESC = ('const esc = s => String(s ?? "").replace(/[&<>"\']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '
       '\'"\': "&quot;", "\'": "&#39;"}[c]));\n')


@node
def test_the_finished_work_row(client, cc, tmp_path):  # noqa: F811
    tq.add_grades(cc.db, post("T1", row("s1")))
    _beat(client, grades={"game": RUN})
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    part = html[html.index("const GRADE_WORDS"):html.index("async function tabTraining(")]
    g = _grades(client)
    busy = {"game": {**g["game"], "run": {**g["game"]["run"], "state": "running", "waiting": "checks of T5 run"}}}
    out = _js(tmp_path, ESC + part + f"const g = {json.dumps(g)}, b = {json.dumps(busy)}, w = t => 'at ' + t;\n"
              "console.log(JSON.stringify({why: GRADE_WHY, words: Object.keys(GRADE_WORDS), one: gradesHtml(g, w), "
              "busy: gradesHtml(b, w), none: gradesHtml({}, w), off: gradesHtml({game: {here: {}, online: false, run: null}}, w)}));")
    assert out["why"] == SG.WHY and set(out["words"]) == set(tq.GRADES) == set(SG.GRADES)
    assert "T&lt;1&gt;" in out["one"] and "<b>gone" not in out["one"] and "2 of 5" in out["one"]
    assert "the review asked for changes" in out["one"] and "nothing was written" in out["one"]
    assert re.findall(r'data-grade="(\w+)" data-project="game"', out["one"]) == ["count", "write"]
    assert re.findall(r'data-grade="(\w+)"', out["busy"]) == ["stop"] and "checks of T5 run" in out["busy"]
    assert "disabled" in out["off"] and "no project" in out["none"]
    for x in out.values():
        assert "undefined" not in json.dumps(x) and "NaN" not in json.dumps(x)


@node
def test_the_sprints_page_lists_its_own_files(client, cc, tmp_path):  # noqa: F811
    tq.add_grades(cc.db, post("T1", row("s1"), files=["src/<a>.lua"], files_total=3))
    task = {"project_id": "game", "task_id": "T1", "state": "COMPLETE", "data": {}}
    v = cc.task_view(task)
    assert v["files"]["files"] == ["src/<a>.lua"]
    assert cc.task_view({**task, "state": "VERIFYING"})["files"] is None
    html = (STATIC / "control.html").read_text(encoding="utf-8")
    part = html[html.index("function sprintFiles"):html.index("// checks first (coordinator checks_first.py): only")]
    out = _js(tmp_path, ESC + part + f"console.log(JSON.stringify([sprintFiles({json.dumps(v)}), sprintFiles(null), sprintFiles({{}})]));")
    assert "src/&lt;a&gt;.lua" in out[0] and "and 2 more" in out[0] and out[1:] == ["", ""]


def test_accepted_can_be_chosen_on_each_page():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert '<option value="accepted">verified, or in an approved sprint</option>' in html
    assert '<option value="verified,accepted">verified and accepted</option>' in html
    assert "'accepted' is work of a finished sprint" in html
    from foundry_automation import schema as S
    f = S.find_field("training.export.calls_quality")
    assert S.check_value(f, "accepted") is None and S.check_value(f, "repaired")


# ---- the dashboard's dial ------------------------------------------------------------------------------------

@node
def test_the_dial_says_what_its_number_is(tmp_path):
    from tests.test_dash_page_v402 import DATA
    d = {**DATA, "engines": []}
    out = _js(tmp_path, f"const D = require({json.dumps(str(STATIC / 'dash.js'))});\n"
              f"require({json.dumps(str(STATIC / 'dash_deep.js'))});\nconst d = {json.dumps(d)};\n"
              "console.log(JSON.stringify([D.bodyHtml('e-rooms', d, D.state(), [], {engines: {d: {engines: []}}}), "
              "D.bodyHtml('reqs', d, D.state(), [])]));")
    room, reqs = out
    assert '<text class="un" x="50" y="56" text-anchor="middle">tokens/s</text>' in room
    assert "All requests of this model together, over the last 5 seconds." in room
    assert "usually 70/s per answer" in room and "usually 70 per answer" in room
    assert 'title="Its average since its first word."' in room and 'title="Its average since its first word."' in reqs
