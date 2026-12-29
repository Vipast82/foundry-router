"""The player walk on the router: who reads the list, what the coordinator may ask, the tab."""
import base64
import json
import re
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

from foundry_router.config import ClientConfig
from tests.test_budgets import ledgered  # noqa: F401
from tests.test_control_board import PAGE, PRELUDE
from tests.test_control_center import COORD, cc, login  # noqa: F401
from tests.test_owner_settings_v318 import _admin_deploy, _admin_set, _son, env  # noqa: F401

P = "/control/api/player-walk/"
W = "/v1/foundry/control/walk"
JPG = base64.b64encode(b"\xff\xd8\xff\xe0 a picture").decode()


def _post(client, what, **b):
    r = client.post(W + what, headers=COORD, json={"project": "proj", **b})
    assert r.status_code == 200, r.text
    return r.json()


def _steps(client, run="w0"):
    _post(client, "/run", run_id=run, state="running")
    r = client.get(W + f"?project=proj&run_id={run}", headers=COORD)
    assert r.status_code == 200, r.text
    return r.json()["steps"]


def test_an_admin_and_the_owner_read_the_list_and_nobody_else(env):  # noqa: F811
    son, sh = _son(env)
    r = son.post(P + "sonsgame/rows", headers=sh, json={"text": "Open the shop", "expect": "It opens"})
    assert r.status_code == 200, r.text
    d = son.get(P + "sonsgame").json()
    assert [x["text"] for x in d["rows"]] == ["Open the shop"] and d["rows"][0]["source"] == "the owner"
    assert d["on"] is False and son.post(P + "sonsgame/ask", headers=sh).status_code == 409
    # another project's list, a page without the CSRF header, no session
    assert son.get(P + "animaluprising").status_code == 404
    assert son.post(P + "sonsgame/rows", json={"text": "a", "expect": "b"}).status_code == 403
    assert TestClient(env["peer"], base_url="https://testserver").get(P + "sonsgame").status_code == 401
    # switched on, "Walk now" is taken
    _admin_set(env["c"], "sonsgame", {"automation": {"player_walk": True}})
    _admin_deploy(env["c"], "sonsgame")
    assert son.get(P + "sonsgame").json()["on"] is True
    assert son.post(P + "sonsgame/ask", headers=sh).status_code == 200
    assert son.get(P + "sonsgame").json()["summary"]["asked"] > 0


def test_a_key_of_nobody_does_not_read_the_list(client, cc):  # noqa: F811
    h = login(client)                             # an operator key that belongs to no user
    assert client.get(P + "proj").status_code == 403
    assert client.post(P + "proj/rows", headers=h, json={"text": "a", "expect": "b"}).status_code == 403


def test_the_key_on_an_owners_workstation_does_not_read_the_list(env):  # noqa: F811
    """Every workstation holds an operator key of its user, where the game is built."""
    env["svc"].config_store.config.clients.append(
        ClientConfig(name="pc-relay", key="relay-key-of-son", scopes=["operator"], owner="son"))
    c = TestClient(env["peer"], base_url="https://testserver")
    r = c.post("/control/api/login", json={"key": "relay-key-of-son"})
    assert r.status_code == 200, r.text
    assert c.get("/control/api/automation/projects").status_code == 200      # signed in, limited
    assert c.get(P + "sonsgame").status_code == 403


def test_a_building_session_and_the_telemetry_key_cannot_ask_for_it(client, cc):  # noqa: F811
    from tests.test_control_center import BRIDGE_A_KEY, INF_KEY
    _post(client, "/rows", rows=[{"text": "a secret step", "expect": "x"}], state="active")
    for key in (INF_KEY, BRIDGE_A_KEY):
        r = client.get(W + "?project=proj&run_id=w0", headers={"Authorization": f"Bearer {key}"})
        assert r.status_code in (401, 403) and "secret step" not in r.text


def test_between_walks_the_coordinator_gets_numbers_only(client, cc):  # noqa: F811
    _post(client, "/rows", rows=[{"text": "a secret step", "expect": "x", "severity": "high"}],
          state="active")
    r = client.get(W + "?project=proj", headers=COORD)
    assert "secret" not in r.text and r.json()["rows"] == 1 and r.json()["high_open"] == 1
    # no walk of that id, one that ended: no step. For the one that runs, and every time is logged
    assert client.get(W + "?project=proj&run_id=w0", headers=COORD).status_code == 409
    assert _steps(client)[0]["text"] == "a secret step"
    _post(client, "/run", run_id="w0", state="done")
    assert client.get(W + "?project=proj&run_id=w0", headers=COORD).status_code == 409
    assert len(client.app.state.services.db.query(
        "SELECT 1 FROM event_log WHERE message LIKE '%steps were handed to w0%'")) == 1


def test_an_empty_list_starts_with_the_steps_of_any_game(client, cc):  # noqa: F811
    s = _steps(client)
    assert len(s) == 5 and {x["status"] for x in s} == {"new"}


def test_a_walk_writes_results_pictures_and_its_end(client, cc):  # noqa: F811
    a, b = _steps(client)[:2]
    r = client.post(W + "/result", headers=COORD, json={"project": "proj", "run_id": "w1", "row": a["id"],
                                                        "status": "ok"})
    assert r.status_code == 404                   # no such walk
    _post(client, "/run", run_id="w1", state="running", head="a" * 40, reason="asked")
    assert _post(client, "/result", run_id="w1", row=a["id"], status="ok", shot=JPG)["known"] is True
    _post(client, "/result", run_id="w1", row=b["id"], status="broken", finding="the door is shut",
          shot=base64.b64encode(b"<html>").decode())     # no picture: not kept
    assert _post(client, "/result", run_id="w1", row="gone", status="ok")["known"] is False
    end = _post(client, "/run", run_id="w1", state="done")
    assert end["state"] == "done"
    late = _post(client, "/run", run_id="w1", state="error", note="the coordinator restarted")
    assert late["state"] == "done" and late["last"]["run_id"] == "w1"     # its first word stays
    assert end["status"]["ok"] == 1 and end["status"]["broken"] == 1 and end["high_open"] == 4
    assert end["last"]["run_id"] == "w1"
    svc = client.app.state.services
    assert [r["row_id"] for r in svc.db.query("SELECT row_id FROM walk_shots")] == [a["id"]]
    for bad in ({"shot": "no base64!"}, {"status": "great"}):
        r = client.post(W + "/result", headers=COORD, json={"project": "proj", "run_id": "w1",
                                                            "row": a["id"], "status": "ok", **bad})
        assert r.status_code == 400
    # the pictures of the last three walks stay
    for n in range(2, 5):
        _post(client, "/run", run_id=f"w{n}", state="running")
        _post(client, "/run", run_id=f"w{n}", state="done")
    assert svc.db.query("SELECT row_id FROM walk_shots") == []


def test_what_a_walk_adds_is_not_added_twice_and_a_changed_step_is_new(env):  # noqa: F811
    from foundry_router import player_walk as PW
    son, sh = _son(env)
    db = env["svc"].db
    son.get(P + "sonsgame")                       # makes the tables
    rid = PW.add_row(db, "sonsgame", {"text": "Open the shop", "expect": "It opens"}, "x")
    db.execute("UPDATE walk_rows SET status='broken', finding='f', status_run='w1'")
    r = son.post(P + f"sonsgame/rows/{rid}", headers=sh, json={"sprint": "SHOP-2", "severity": "high"})
    assert r.status_code == 200
    row = son.get(P + "sonsgame").json()["rows"][0]
    assert (row["status"], row["sprint"], row["severity"]) == ("broken", "SHOP-2", "high")
    son.post(P + f"sonsgame/rows/{rid}", headers=sh, json={"expect": "It opens and shows prices", "reason": "prices came"})
    row = son.get(P + "sonsgame").json()["rows"][0]
    assert (row["status"], row["finding"]) == ("new", "")
    for bad in ({"device": "tv"}, {"text": " "}, {"text": "x" * 501}):
        assert son.post(P + f"sonsgame/rows/{rid}", headers=sh, json=bad).status_code == 400, bad
    assert son.post(P + "sonsgame/rows/none", headers=sh, json={"remove": True}).status_code == 404
    assert son.post(P + f"sonsgame/rows/{rid}", headers=sh, json={"remove": True}).status_code == 400
    assert son.post(P + f"sonsgame/rows/{rid}", headers=sh, json={"remove": True, "reason": "not in this game"}).status_code == 200
    assert son.get(P + "sonsgame").json()["rows"] == []


def test_a_step_that_is_on_changes_only_with_a_reason_that_stays(env):  # noqa: F811
    from foundry_router import player_walk as PW
    son, sh = _son(env)
    db = env["svc"].db
    son.get(P + "sonsgame")
    rid = PW.add_row(db, "sonsgame", {"text": "Open the shop", "expect": "It opens", "severity": "high"}, "x")

    def send(where=f"rows/{rid}", who=son, **b):
        return who.post(P + "sonsgame/" + where, headers=sh, json=b)
    for b in ({"text": "Look at the shop"}, {"device": "phone"}, {"severity": "low"}, {"state": "off"},
              {"remove": True}, {"remove": True, "reason": "  "}):
        r = send(**b)
        assert r.status_code == 400 and r.json()["code"] == "reason_needed", b
    assert send(severity="critical", sprint="SHOP-2").status_code == 200          # not less than before
    assert send(severity="high", reason="only slow").status_code == 200
    assert send(state="off", reason="the shop is out").status_code == 200
    assert send(text="Look at the shop").status_code == 200                       # it is off: no reason
    assert send(state="active").status_code == 200
    assert send(remove=True, reason="gone for good").status_code == 200
    assert send("open", sprint="REL-1").status_code == 400
    assert send("open", sprint="REL-1", reason="a demo for the family").status_code == 200
    d = son.get(P + "sonsgame").json()
    assert [(x["what"], x["reason"]) for x in d["log"]] == [
        ("open", "a demo for the family"), ("drop", "gone for good"), ("off", "the shop is out"),
        ("lower", "only slow")]
    assert d["log"][3]["was"].endswith("critical") and d["log"][3]["now"].endswith("high")
    assert d["summary"]["opened"] == ["REL-1"] and all(x["who"] for x in d["log"])


def test_nobody_but_a_person_opens_a_milestone_or_drops_a_step(client, cc):  # noqa: F811
    a = _steps(client)[0]
    for where in ("open", f"rows/{a['id']}"):
        r = client.post(P + "proj/" + where, headers=COORD, json={"remove": True, "sprint": "R", "reason": "x"})
        assert r.status_code in (401, 403), r.text
    assert client.post(W + "/open", headers=COORD, json={"project": "proj"}).status_code in (404, 405)
    assert "opened" in client.get(W + "?project=proj", headers=COORD).json()


def test_how_often_a_step_failed_and_what_the_owner_decides(client, cc):  # noqa: F811
    a = _steps(client)[0]
    db = client.app.state.services.db

    def walk(run, status, **b):
        _post(client, "/run", run_id=run, state="running")
        for _ in range(2):                       # a step of both screens is posted twice
            _post(client, "/result", run_id=run, row=a["id"], status=status, **b)
        for _ in range(2):                       # the end said twice counts once
            out = _post(client, "/run", run_id=run, state="done", split=int(bool(b.get("split"))))
        r = db.query_one("SELECT fails, tries, split FROM walk_rows WHERE id=?", (a["id"],))
        return (r["fails"], r["tries"], r["split"]), out["stuck"]
    assert walk("w1", "broken") == ((1, 0, 0), 0)
    assert walk("w2", "broken", claimed=True) == ((2, 1, 0), 0)
    assert walk("w3", "unseen", claimed=True) == ((2, 1, 0), 0)                    # neither
    assert _steps(client, "w4")[0]["fails"] == 2
    assert walk("w5", "broken", claimed=True, split=True) == ((3, 2, 1), 1)
    assert json.loads(db.query_one("SELECT counts FROM walk_runs WHERE run_id='w5'")["counts"])["split"] == 1
    assert db.kv_get("player_walk_split:proj") == "1"
    assert walk("w6", "ok") == ((0, 0, 0), 0)


def test_the_owner_decides_where_the_readers_differ(env):  # noqa: F811
    from foundry_router import player_walk as PW
    son, sh = _son(env)
    db = env["svc"].db
    son.get(P + "sonsgame")
    rid = PW.add_row(db, "sonsgame", {"text": "Open the shop", "expect": "It opens", "severity": "high"}, "x")
    url = P + f"sonsgame/rows/{rid}"
    assert son.post(url, headers=sh, json={"decide": "ok"}).status_code == 409
    for word, left in (("broken", 1), ("ok", 0)):
        db.execute("UPDATE walk_rows SET status='broken', split=1, fails=2, tries=2")
        assert son.post(url, headers=sh, json={"decide": "maybe"}).status_code == 400
        assert son.post(url, headers=sh, json={"decide": word}).status_code == 200
        d = son.get(P + "sonsgame").json()
        assert d["summary"]["high_open"] == left and d["rows"][0]["split"] == 0
    assert (d["readers"]["ok"], d["readers"]["broken"], d["rows"][0]["fails"]) == (1, 1, 0)


def test_a_list_made_by_v373_gets_the_new_columns(tmp_path):
    from types import SimpleNamespace

    from foundry_router import player_walk as PW
    from foundry_router.db import Database
    db = Database(tmp_path / "f.sqlite")
    for q in PW.DDL[:3]:
        db.execute(q)
    rid = PW.add_row(db, "g", {"text": "a", "expect": "b"}, "x")
    db.execute("UPDATE walk_rows SET status='broken'")
    svc = SimpleNamespace(db=db)
    PW._db(SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(services=svc))))
    r = PW.rows_of(db, "g")[0]
    assert r["id"] == rid and [r[k] for k in PW.COLUMNS] == [1, 0, 0, 0]


def test_the_same_step_is_added_once(client, cc):  # noqa: F811
    row = {"text": "Open the  shop", "expect": "It opens", "device": "tv", "severity": "x"}
    assert _post(client, "/rows", rows=[row, {**row, "text": "open the shop"}, {"text": "no expectation"}],
                 state="proposed")["added"] == 1
    r = client.app.state.services.db.query("SELECT device, severity, state FROM walk_rows")
    assert r == [{"device": "desktop", "severity": "medium", "state": "proposed"}]
    assert client.get(W + "?project=proj", headers=COORD).json()["rows"] == 0        # not walked yet


def test_the_walks_calls_are_archived_and_come_back_nowhere(ledgered, client, monkeypatch):  # noqa: F811
    """The list goes to two models; what the router keeps of those calls reaches no other work."""
    import asyncio
    import sqlite3

    from foundry_router import client_auth, precedent, recall, training_prep_worker
    from tests.test_training_capture import COORD as KEY
    from tests.test_training_capture import _chat, _setup
    _setup(ledgered)
    said = [{"role": "user", "content": "SECRET open the shop"}]
    # the third only has the walk's name: a sprint cannot hide its work with it
    for sid, task, run in (("ses_walk", "PLAYER-WALK", "walk-1"), ("ses_work", "A-1", "w1"),
                           ("ses_name", "PLAYER-WALK", "w1")):
        assert client.post("/v1/foundry/work/sessions", headers=KEY, json={
            "session_id": sid, "project_id": "game", "task_id": task, "run_id": run,
            "role": "visual_reviewer"}).status_code == 200
        assert _chat(client, sid, said).status_code == 200
    cap = ledgered.capture
    path = cap.store.path
    db = sqlite3.connect(path)
    kept = dict(db.execute("SELECT work_task_id, COUNT(*) FROM capture_records GROUP BY 1").fetchall())
    db.close()
    assert kept == {"PLAYER-WALK": 4, "A-1": 2}                      # the archive has them all
    assert {r["run_id"] for r in cap.records()} == {"w1"}
    r = client.get("/v1/foundry/capture/records?project=game", headers=KEY).json()["records"]
    assert {x["run_id"] for x in r} == {"w1"}
    from foundry_training.adapters.foundry import from_db
    assert {r["run_id"] for r in from_db(str(path))} == {"w1"}       # an import from the file too
    rows = list(training_prep_worker.capture_rows(str(path), 0, 0, lambda: False))
    assert {x["run_id"] for x in rows} == {"w1"}                     # recall and the sets read these
    log = ledgered.db.query("SELECT summary FROM request_log ORDER BY id")
    assert [bool(x["summary"]) for x in log] == [False, True, True], log
    # and nothing of other work goes into a walk's prompt
    monkeypatch.setattr(recall, "on_for", lambda *a: True)

    async def search(*a, **k):
        return [{"case_id": "c", "similarity": 1.0, "gist": "g", "solution": "s", "request": "r",
                 "tags": [], "tier": "ok", "tools": []}]
    monkeypatch.setattr(recall, "find", search)
    ledgered.db.execute("INSERT INTO recall_entries (case_id, tier, tools, request, gist, solution) "
                        "VALUES ('c', 'verified', '[]', 'r', 'g', 's')")     # it is in the index

    def notes(task):
        tok = client_auth._client.set({"client_id": "x", "work_task_id": task, "role": "visual_reviewer",
                                       "run_id": "walk-1"})
        try:
            return asyncio.run(precedent.inject(ledgered, {"virtual_name": "p"}, list(said),
                                                lambda name: None))
        finally:
            client_auth._client.reset(tok)
    assert notes("PLAYER-WALK") == [] and len(notes("A-1")) == 1


def test_a_key_limited_to_projects_reads_their_records_only(ledgered, client):  # noqa: F811
    from tests.test_training_capture import _bind, _chat, _setup
    _setup(ledgered)
    for sid, project in (("ses_a", "game"), ("ses_b", "other")):
        _bind(client, sid, project)
        _chat(client, sid)
    ledgered.config_store.config.clients.append(
        ClientConfig(name="ws", key="ws-key", scopes=["orchestration"], projects=["other"]))
    h, url = {"Authorization": "Bearer ws-key"}, "/v1/foundry/capture/records"
    assert client.get(url + "?project=game", headers=h).status_code == 403
    for q in ("", "?project=other"):
        r = client.get(url + q, headers=h).json()["records"]
        assert {x["project_id"] for x in r} == {"other"} and len(r) == 2


def test_a_step_changed_during_the_walk_keeps_no_result_of_its_old_words(client, cc):  # noqa: F811
    a = _steps(client, "w1")[0]
    db = client.app.state.services.db
    db.execute("UPDATE walk_rows SET expect='something else' WHERE id=?", (a["id"],))
    assert _post(client, "/result", run_id="w1", row=a["id"], mark=a["mark"], status="ok")["known"] is False
    now = _steps(client, "w1")[0]
    assert now["status"] == "new" and now["mark"] != a["mark"]
    assert _post(client, "/result", run_id="w1", row=a["id"], mark=now["mark"], status="ok")["known"] is True


def _js() -> str:
    script = re.findall(r"<script(?![^>]*src)[^>]*>(.*?)</script>", PAGE.read_text(encoding="utf-8"),
                        re.S)[0]
    i = script.index("S.pw = {data: null")
    return script[i:script.index("/* =====", i)]


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_the_tab_draws_the_steps_escaped_and_saves_an_edit(tmp_path):
    row = {"id": "r1", "text": "<b>Open</b>", "expect": "It opens", "device": "phone", "severity": "high",
           "source": "the owner", "state": "active", "sprint": "SHOP-2", "status": "broken",
           "finding": "<i>shut</i>", "status_run": "w1", "shot": True, "fails": 3, "tries": 2, "split": 1}
    d = {"on": False, "stuck_at": 2, "readers": {"split": 4, "ok": 1, "broken": 2},
         "log": [{"ts": 5, "who": "son", "what": "drop", "row_id": "x", "was": "<u>old", "now": "",
                  "reason": "<s>gone"}], "summary": {"status": {"ok": 0}}, "rows": [row, {
        **row, "id": "r2", "state": "proposed", "status": "new", "finding": "", "shot": False}],
         "runs": [{"run_id": "w1", "started": 5, "head": "abc", "reason": "asked", "state": "error",
                   "note": "<no>", "counts": {}}]}
    f = tmp_path / "t.js"
    f.write_text(PRELUDE.replace("async function api() { return reply; }", "") + r"""
const calls = []; let refuse = "";
async function api(p, o) { if (o) { calls.push([p, o.body]); if (refuse) throw new Error(refuse); } return reply; }
const toast = () => {}; const vals = {}; let say = "";
globalThis.prompt = () => say;
""" + _js() + "\nreply = " + json.dumps(d) + r""";
(async () => {
  el.focus = () => {}; el.value = "typed";
  await renderWalk(); const first = el.innerHTML;
  await walkClick("pw-edit", {dataset: {id: "r1"}}); const form = el.innerHTML;
  refuse = "too long"; await walkClick("pw-save", {dataset: {}}); const refused = el.innerHTML;
  refuse = ""; await walkClick("pw-save", {dataset: {}});
  await walkClick("pw-state", {dataset: {id: "r2", to: "active"}});
  await walkClick("pw-ask", {dataset: {}});
  const at = calls.length;
  await walkClick("pw-remove", {dataset: {id: "r1"}}); await walkClick("pw-state", {dataset: {id: "r1", to: "off"}});
  const silent = calls.length === at;                     // no reason, nothing sent
  say = "out of the game"; await walkClick("pw-remove", {dataset: {id: "r1"}});
  await walkClick("pw-decide", {dataset: {id: "r1", to: "ok"}});
  await walkClick("pw-open", {dataset: {}});
  console.log(JSON.stringify({first, form, refused, last: el.innerHTML, calls, silent}));
})().catch(e => { console.error(e); process.exit(1); });
""", encoding="utf-8")
    r = subprocess.run(["node", str(f)], capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr[:3000]
    o = json.loads(r.stdout.strip().splitlines()[-1])
    h = o["first"]
    assert "&lt;b&gt;Open" in h and "<b>Open" not in h and "&lt;i&gt;shut" in h and "&lt;no&gt;" in h
    assert "does not work" in h and "player-walk/proj/shot/w1/r1" in h and "player_walk_reset" in h
    assert "SHOP-2 is to repair it" in h and 'data-to="active">Take' in h
    assert "pw-save" in o["form"] and "too long" in o["refused"] and "typed" in o["refused"]
    assert "pw-save" not in o["last"]
    assert [c[0] for c in o["calls"]] == ["player-walk/proj/rows/r1"] * 2 + [
        "player-walk/proj/rows/r2", "player-walk/proj/ask"] + ["player-walk/proj/rows/r1"] * 2 + [
        "player-walk/proj/open"]
    assert o["silent"] and [c[1] for c in o["calls"][4:]] == [
        {"remove": True, "reason": "out of the game"}, {"decide": "ok"}, {"sprint": "typed", "reason": "typed"}]
    assert "3 walk(s) in a row, 2 of them after SHOP-2" in h and "said the opposite 4 time(s)" in h
    assert "&lt;u&gt;old" in h and "&lt;s&gt;gone" in h and "<s>" not in h and "pw-reason" in o["form"]
    assert o["calls"][1][1]["sprint"] == "typed" and o["calls"][2][1] == {"state": "active", "reason": ""}


def test_the_page_has_the_tab_wired():
    html = PAGE.read_text(encoding="utf-8")
    assert 'id="tab-walk"' in html and 'id="v-walk"' in html
    assert 'if (S.view === "walk") return renderWalk();' in html
    assert 'else if (a.startsWith("pw-")) walkClick(a, b);' in html
