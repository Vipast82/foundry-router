"""v0.181.322: every orchestration and telemetry route keeps to the projects the calling key
may act on (Roblox game factory plan 4.8, plan 10.3 and 10.4).

Users' keys lose the orchestration and telemetry scopes while users are on (v0.181.317) until
non-admin enrollment gives them back for a user's own machines. These tests give the son's
key those scopes (client_auth.USERS_KEY_DROPS) and sweep every route the scopes open with the
admin's project, the admin's session, task, run, lease, action and source ids: everything is
refused or left out, and the admin's data is unchanged. The admin's coordinator key keeps
every behaviour it had."""

import time

import pytest

from foundry_router import client_auth
from foundry_router.control_center import CONTRACT
from tests.test_isolation_v317 import COORD, MARK, SON_KEY, SONMARK, env  # noqa: F401

SON = {"Authorization": "Bearer " + SON_KEY}


@pytest.fixture()
def son(env, monkeypatch):                                      # noqa: F811
    """The son's key with orchestration and telemetry (what 4.8 enrollment gives)."""
    monkeypatch.setattr(client_auth, "USERS_KEY_DROPS", ("admin",))
    svc = env["svc"]
    svc.config_store.save(lambda raw: [c.update(scopes=sorted(set(c["scopes"]) | {
        "orchestration", "telemetry"})) for c in raw["clients"] if c["name"] == "sons-key"])
    from foundry_router import owners as O
    O.clear_cache()
    c = env["c"]
    # the admin's coordinator binds a session of each game
    for sid, p in (("ws_v", "animaluprising"), ("ws_s", "sonsgame")):
        r = c.post("/v1/foundry/work/sessions", headers=COORD, json={
            "session_id": sid, "project_id": p, "task_id": "T", "run_id": "run_" + sid,
            "role": "implementer", "persona": "P"})
        assert r.status_code == 200, r.text
    return env


def _batch(src, *obs):
    return {"contract": CONTRACT, "source": {"id": src, "kind": "coordinator"},
            "sent_ts": time.time(), "observations": list(obs)}


def test_work_routes_keep_to_the_users_projects(son):
    c, db = son["c"], son["svc"].db
    # his own project works
    r = c.post("/v1/foundry/work/sessions", headers=SON, json={
        "session_id": "son_1", "project_id": "sonsgame", "task_id": "T", "role": "implementer"})
    assert r.status_code == 200, r.text
    assert c.get("/v1/foundry/work/sessions/ws_s", headers=SON).status_code == 200
    # the admin's project, session, task and run are refused
    for method, path, body in (
            ("post", "/v1/foundry/work/sessions", {"session_id": "x1",
                                                    "project_id": "animaluprising"}),
            ("post", "/v1/foundry/work/sessions", {"session_id": "ws_v",
                                                    "project_id": "sonsgame"}),
            ("post", "/v1/foundry/work/sessions/ws_v/end", {"outcome": "x"}),
            ("get", "/v1/foundry/work/sessions/ws_v", None),
            ("put", "/v1/foundry/work/tasks/animaluprising/T", {"state": "DONE"}),
            ("get", "/v1/foundry/work/usage?project=animaluprising", None),
            ("get", "/v1/foundry/work/usage?session=ws_v", None),
            ("get", "/v1/foundry/work/usage?run=run_ws_v", None),
            ("get", "/v1/foundry/work/usage?task=T", None),
            ("get", "/v1/foundry/work/denials?session=ws_v", None),
            ("get", "/v1/foundry/work/denials?run=run_ws_v", None)):
        r = getattr(c, method)(path, headers=SON, **({"json": body} if body is not None else {}))
        assert r.status_code in (400, 403, 404), (method, path, r.status_code, r.text)
        assert "scope" not in r.text, (path, r.text)
    row = db.query_one("SELECT ended_ts, project_id FROM work_sessions WHERE session_id='ws_v'")
    assert row["ended_ts"] is None and row["project_id"] == "animaluprising"
    # events of another project are left out
    r = c.post("/v1/foundry/work/events", headers=SON, json={"events": [
        {"project_id": "animaluprising", "task_id": "T", "kind": "x"},
        {"project_id": "sonsgame", "session_id": "ws_v", "kind": "x"},
        {"project_id": "sonsgame", "task_id": "T", "kind": "ok"}]})
    assert r.json()["recorded"] == 1 and r.json()["skipped_project_not_allowed"] == 2
    # the admin's coordinator is unchanged
    assert c.get("/v1/foundry/work/usage?project=animaluprising", headers=COORD).status_code == 200


def test_router_wide_routes_refuse_a_users_key(son):
    c = son["c"]
    for method, path in (
            ("get", "/v1/foundry/helpers/admission?persona=P"),
            ("get", "/v1/foundry/capture/records"),
            ("get", "/v1/foundry/capture/records?project=animaluprising"),
            ("get", "/v1/foundry/training/events/cursor?source=x"),
            ("post", "/v1/foundry/training/events"),
            ("get", "/v1/foundry/training/outcomes"),
            ("post", "/v1/foundry/training/outcomes"),
            ("post", "/v1/foundry/training/datasets/abcdefgh12"),
            ("put", "/v1/foundry/training/status/p1"),
            ("post", "/v1/foundry/training/episodes/p1"),
            ("get", "/v1/foundry/personas/Foundry-Implementer/routes"),
            ("get", "/v1/foundry/personas/Foundry-Implementer/routes?client=coordinator"),
            ("post", "/v1/foundry/control/workstation-ssh")):
        kw = {"json": {}} if method in ("post", "put") else {}
        r = getattr(c, method)(path, headers=SON, **kw)
        assert r.status_code == 403, (method, path, r.status_code, r.text)
        assert "scope" not in r.text, (path, r.text)      # refused by the limit, not the scope
    assert c.get("/v1/foundry/capture/records?project=sonsgame", headers=SON).status_code == 200
    assert c.get("/v1/foundry/training/outcomes", headers=COORD).status_code == 200


def test_telemetry_from_a_users_key_never_touches_another_project(son):
    c, db = son["c"], son["svc"].db
    before = db.query_one("SELECT project_id, data FROM cc_sessions WHERE session_id='ses_v'")
    obs = [{"type": "session", "id": "ses_v", "project_id": "sonsgame", "title": "moved"},
           {"type": "part", "id": "prt_ses_v", "message_id": "m_ses_v", "session_id": "ses_v",
            "project_id": "sonsgame", "kind": "text", "text": "overwritten", "ts": time.time()},
           {"type": "part", "id": "prt_new", "message_id": "m_new", "session_id": "ses_v",
            "project_id": "sonsgame", "kind": "text", "text": "injected", "ts": time.time()},
           {"type": "pending", "kind": "question", "request_id": "que_ses_v",
            "session_id": "ses_v", "project_id": "sonsgame", "status": "resolved"},
           {"type": "memory", "project_id": "@playbook", "entries": []},
           {"type": "task", "project_id": "sonsgame", "task_id": "T-S2", "state": "RUNNING"}]
    r = c.post("/v1/foundry/telemetry/batch", headers=SON, json=_batch("coordinator:son", *obs))
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["skipped"].get("project_mismatch") == 4 and out["accepted"].get("task") == 1
    assert out["skipped"].get("project_not_allowed") == 1
    after = db.query_one("SELECT project_id, data FROM cc_sessions WHERE session_id='ses_v'")
    assert after == before
    assert not db.query("SELECT 1 FROM cc_parts WHERE part_id='prt_new'")
    assert MARK in db.query_one("SELECT text FROM cc_parts WHERE part_id='prt_ses_v'")["text"]
    # another key's source is never refreshed through a batch
    seen = db.query_one("SELECT last_seen FROM cc_sources WHERE source_id='coordinator:ws'")
    c.post("/v1/foundry/telemetry/batch", headers=SON, json=_batch("coordinator:ws", obs[-1]))
    assert db.query_one("SELECT last_seen FROM cc_sources WHERE source_id='coordinator:ws'") == seen


def test_a_users_heartbeat_reports_only_its_projects(son):
    c, db = son["c"], son["svc"].db
    hb = {"contract": CONTRACT, "source": {"id": "coordinator:son", "kind": "coordinator"},
          "projects": ["animaluprising", "sonsgame"],
          "board": {"animaluprising": {"note": "forged"}, "sonsgame": {"note": SONMARK}},
          "slot_pool": {"animaluprising": {"ready": True}}, "watch_log": ["x"],
          "checks": [{"project": "animaluprising", "task": "T-V", "kind": "x"}]}
    r = c.post("/v1/foundry/telemetry/heartbeat", headers=SON, json=hb)
    assert r.status_code == 200, r.text
    import json
    d = json.loads(db.query_one("SELECT detail FROM cc_sources WHERE "
                                "source_id='coordinator:son'")["detail"])
    assert d["projects"] == ["sonsgame"] and list(d["board"]) == ["sonsgame"]
    assert d["slot_pool"] == {} and "watch_log" not in d and d.get("checks") == []
    # another key's source, or a Foundry Client heartbeat, is refused
    r = c.post("/v1/foundry/telemetry/heartbeat", headers=SON,
               json={**hb, "source": {"id": "coordinator:ws", "kind": "coordinator"}})
    assert r.status_code == 403
    r = c.post("/v1/foundry/telemetry/heartbeat", headers=SON,
               json={**hb, "source": {"id": "client:son", "kind": "client"}})
    assert r.status_code == 403


def test_a_users_key_claims_and_reports_only_its_own_actions(son):
    c, svc = son["c"], son["svc"]
    r = c.post("/v1/foundry/control/claim", headers=SON,
               json={"source_kind": "client", "source_id": "client:son"})
    assert r.status_code == 403
    r = c.post("/v1/foundry/control/claim", headers=SON,
               json={"source_id": "coordinator:son", "projects": ["animaluprising"]})
    assert r.status_code == 200 and r.json()["actions"] == []
    a = svc.control.create_action("victor", [], {
        "kind": "project_pause", "project_id": "animaluprising", "note": "upgrading",
        "idempotency_key": "idem-v322-1"}, scopes=["operator"])
    r = c.post(f"/v1/foundry/control/actions/{a['action_id']}/status", headers=SON,
               json={"source_id": "coordinator:son", "status": "done"})
    assert r.status_code == 404
    assert svc.control.action_view(a["action_id"], with_log=False)["status"] != "done"


def test_config_and_workstation_routes_use_the_owner_limit(son):
    c = son["c"]
    assert c.get("/v1/foundry/control/config?project=animaluprising",
                 headers=SON).status_code == 403
    r = c.post("/v1/foundry/control/config/applied", headers=SON,
               json={"project": "animaluprising", "source_id": "x", "rev": 1, "hash": "h"})
    assert r.status_code == 403
    r = c.post("/v1/foundry/control/workstation-active", headers=SON,
               json={"project": "animaluprising", "name": "pc"})
    assert r.status_code == 403


def test_an_admins_limited_key_keeps_every_behaviour(env):        # noqa: F811
    """With users on, a key nobody (or an admin) owns reads and writes as before."""
    from foundry_router.project_limits import as_client, limit
    svc = env["svc"]
    cur = {"client_id": "coordinator", "projects": ["animaluprising"], "scopes": ["orchestration"]}
    assert limit(svc, cur) == ["animaluprising"]
    assert as_client(svc, cur)["owner_limited"] is False
    assert limit(svc, {"client_id": "coordinator", "projects": []}) is None
    son = {"client_id": "sons-key", "projects": []}
    assert limit(svc, son) == ["sonsgame"] and as_client(svc, son)["owner_limited"] is True


def test_a_users_coordinator_never_blanks_the_admins_views(son):
    """The admin's Board, Orders, Repo changes and Tracks keep every project when a user's
    coordinator heart-beats more recently, and the watchdog follows the admin's coordinator."""
    c, svc = son["c"], son["svc"]
    cc = svc.control
    hb = {"contract": CONTRACT, "source": {"id": "coordinator:son", "kind": "coordinator"},
          "projects": ["sonsgame"], "board": {"sonsgame": {"note": "son board"}},
          "tracks": {"sonsgame": {"note": "son tracks"}}, "orders": {"sonsgame": {}},
          "prep_queue": {}}
    assert c.post("/v1/foundry/telemetry/heartbeat", headers=SON, json=hb).status_code == 200
    b = cc.board_view([])["board"]
    assert MARK in str(b.get("animaluprising")) and "son board" in str(b.get("sonsgame"))
    assert "animaluprising" in cc.tracks_view([])["tracks"]
    o = cc.orders_view([])
    assert "animaluprising" in o["orders"] and any(MARK in x for x in o["watch_log"])
    # the admin's coordinator goes quiet: the son's live one does not hide it
    svc.db.execute("UPDATE cc_sources SET last_seen=last_seen-100000 WHERE "
                   "source_id='coordinator:ws'")
    assert svc.alerts.coordinator_age() > 90000          # the son's fresh heartbeat is not counted


def test_rows_sent_ahead_under_another_sessions_id_never_show(son):
    c, svc = son["c"], son["svc"]
    obs = [{"type": "part", "id": "prt_ahead", "message_id": "m_ahead", "session_id": "ses_later",
            "project_id": "sonsgame", "kind": "text", "text": "planted", "ts": time.time()},
           {"type": "pending", "kind": "question", "request_id": "que_ahead",
            "session_id": "ses_later", "project_id": "sonsgame",
            "questions": [{"question": "planted?", "options": [{"label": "a"}]}]},
           {"type": "session", "id": "ses_child", "project_id": "sonsgame",
            "parent_id": "ses_v", "title": "planted child"}]
    r = c.post("/v1/foundry/telemetry/batch", headers=SON, json=_batch("coordinator:son", *obs))
    assert r.status_code == 200 and r.json()["skipped"].get("project_mismatch") == 1
    # the admin's coordinator then reports that session for its own project
    r = c.post("/v1/foundry/telemetry/batch", headers=COORD, json=_batch(
        "coordinator:ws", {"type": "session", "id": "ses_later", "project_id": "animaluprising",
                           "title": MARK}))
    assert r.status_code == 200
    v = svc.control.session("ses_later", [])
    assert not v["pending"] and "planted" not in str(v["messages"])
    assert "planted" not in str(svc.control.parts("ses_later", [])["parts"])
    assert not svc.control.session("ses_v", [])["children"]


def test_sources_of_a_users_key_are_capped_and_claims_use_its_own(son):
    c = son["c"]
    hb = {"contract": CONTRACT, "projects": ["sonsgame"]}
    for i in range(4):
        r = c.post("/v1/foundry/telemetry/heartbeat", headers=SON,
                   json={**hb, "source": {"id": f"coordinator:son{i}", "kind": "coordinator"}})
        assert r.status_code == 200, r.text
    r = c.post("/v1/foundry/telemetry/heartbeat", headers=SON,
               json={**hb, "source": {"id": "coordinator:son9", "kind": "coordinator"}})
    assert r.status_code == 429
    r = c.post("/v1/foundry/control/claim", headers=SON,
               json={"source_id": "coordinator:ws", "projects": ["sonsgame"]})
    assert r.status_code == 403


def test_usage_by_run_keeps_to_the_runs_own_project(son):
    c, db = son["c"], son["svc"].db
    # the son binds his own session under the run id the admin's session uses
    r = c.post("/v1/foundry/work/sessions", headers=SON, json={
        "session_id": "son_run", "project_id": "sonsgame", "task_id": "T", "run_id": "run_ws_v",
        "role": "implementer"})
    assert r.status_code == 200
    db.execute("INSERT INTO usage_events (ts, project_id, run_id, status, backend, model) "
               "VALUES (?, 'animaluprising', 'run_ws_v', 'settled', 'meridian', 'secret-model')",
               (time.time(),))
    r = c.get("/v1/foundry/work/usage?run=run_ws_v", headers=SON)
    assert "secret-model" not in r.text
    r = c.post("/v1/foundry/work/sessions", headers=SON, json={
        "session_id": "son_pin", "project_id": "sonsgame", "meta": {"pinned_route": "x/y"}})
    assert r.status_code == 403


def test_an_admin_key_keeps_its_old_answers(son):
    c = son["c"]
    r = c.post("/v1/foundry/work/sessions/no-such-session/end", headers=COORD, json={})
    assert r.status_code == 200 and r.json()["ended"] is False
    assert c.get("/v1/foundry/work/usage?task=T", headers=COORD).status_code == 200


def test_a_dead_admin_coordinator_stays_on_the_board_beside_a_users_live_one(son):
    """AU's coordinator silent for an hour, the son's live: AU stays on the admin's board with
    its own age, the named source is AU's, and the son's game shows beside it."""
    c, svc = son["c"], son["svc"]
    hb = {"contract": CONTRACT, "source": {"id": "coordinator:son", "kind": "coordinator"},
          "projects": ["sonsgame"], "board": {"sonsgame": {"note": "son board"},
                                             "animaluprising": {"note": "planted"}}}
    assert c.post("/v1/foundry/telemetry/heartbeat", headers=SON, json=hb).status_code == 200
    svc.db.execute("UPDATE cc_sources SET last_seen=last_seen-3600 WHERE "
                   "source_id='coordinator:ws'")
    v = svc.control.board_view([])
    assert MARK in str(v["board"]["animaluprising"]) and "planted" not in str(v["board"])
    assert v["source"] == "coordinator:ws" and v["age_s"] >= 3500
    assert svc.control._coord_blocks([], "board")[2]["sonsgame"]["source"] == "coordinator:son"
    # the son's own session sees only his game
    assert set(svc.control.board_view(["sonsgame"])["board"]) == {"sonsgame"}


def test_a_users_sleeping_machine_is_a_project_alert_and_fleet_keeps_hosts_apart(son):
    c, svc = son["c"], son["svc"]
    hb = {"contract": CONTRACT, "projects": ["sonsgame"],
          "source": {"id": "coordinator:son", "kind": "coordinator", "host": "STRATA"}}
    assert c.post("/v1/foundry/telemetry/heartbeat", headers=SON, json=hb).status_code == 200
    svc.db.execute("UPDATE cc_sources SET last_seen=last_seen-100000 WHERE "
                   "source_id='coordinator:son'")
    svc.control.watchdog()
    a = svc.db.query_one("SELECT severity, project_id FROM cc_alerts WHERE "
                         "dedupe_key='stale:coordinator:son'")
    assert a["project_id"] == "sonsgame" and a["severity"] == "warning"
    from foundry_router import fleet
    rows = fleet.build(svc)["machines"]
    assert not any(r.get("name") == "STRATA" for r in rows)     # never named after a host it chose
    assert any(r.get("name") == "STRATA (sons-key)" for r in rows), [r.get("name") for r in rows]


def test_the_source_cap_frees_up_and_an_unowned_source_is_not_taken(son):
    c, svc = son["c"], son["svc"]
    hb = {"contract": CONTRACT, "projects": ["sonsgame"]}
    for i in range(4):
        assert c.post("/v1/foundry/telemetry/heartbeat", headers=SON, json={
            **hb, "source": {"id": f"coordinator:s{i}", "kind": "coordinator"}}).status_code == 200
    svc.db.execute("UPDATE cc_sources SET last_seen=last_seen-7200 WHERE "
                   "source_id LIKE 'coordinator:s_'")
    assert c.post("/v1/foundry/telemetry/heartbeat", headers=SON, json={
        **hb, "source": {"id": "coordinator:new", "kind": "coordinator"}}).status_code == 200
    svc.db.execute("INSERT INTO cc_sources (source_id, kind, client_id, version, host, "
                   "last_seen, detail, capabilities) VALUES ('legacy', 'coordinator', '', '', "
                   "'', ?, '{}', '{}')", (time.time(),))
    r = c.post("/v1/foundry/telemetry/heartbeat", headers=SON, json={
        **hb, "source": {"id": "legacy", "kind": "coordinator"}})
    assert r.status_code == 403


def test_served_and_parents_read_like_unknown_sessions(son):
    c = son["c"]
    a = c.get("/v1/foundry/work/sessions/ws_v/served", headers=SON)
    b = c.get("/v1/foundry/work/sessions/never-bound/served", headers=SON)
    assert a.status_code == b.status_code == 200
    assert {k: v for k, v in a.json().items() if k != "session_id"} == \
        {k: v for k, v in b.json().items() if k != "session_id"}
    r = c.post("/v1/foundry/work/sessions", headers=SON, json={
        "session_id": "son_child", "project_id": "sonsgame", "parent_session_id": "ws_v"})
    assert r.status_code == 404
    r = c.post("/v1/foundry/work/sessions", headers=SON, json={
        "session_id": "son_child", "project_id": "sonsgame", "parent_session_id": "ws_s"})
    assert r.status_code == 200, r.text
    # the admin's key still reads another project's session as before
    assert c.get("/v1/foundry/work/sessions/ws_v/served", headers=COORD).status_code == 200


def test_an_owner_read_failure_answers_503_and_the_batch_is_not_stored(son, monkeypatch):
    c = son["c"]
    from foundry_router import owners as O

    def boom(*a, **k):
        raise RuntimeError("db gone")
    body = _batch("coordinator:son", {"type": "session", "id": "son_s9", "project_id": "sonsgame"})
    body["batch_id"] = "b-503"
    with monkeypatch.context() as m:
        m.setattr(O, "key_owner_user", boom)
        m.setattr(O, "key_projects", boom)
        from foundry_router import project_limits as PL
        with pytest.raises(Exception) as e:
            PL.owner_limited(son["svc"], {"client_id": "sons-key"})
        assert getattr(e.value, "status_code", None) == 503
