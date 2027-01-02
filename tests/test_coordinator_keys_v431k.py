"""A key with a list of projects that runs a coordinator: what it registers, reads and posts is its
projects'. The keys an enrolled workstation has work with every slot host and every address as
before, and so does a coordinator's key without a list."""
import json
import time

import pytest
from fastapi.testclient import TestClient

from foundry_router import client_auth as CA
from foundry_router import machines as M
from foundry_router.client_keys import hash_key
from foundry_router.control_center import CONTRACT

GAME, OTHER = "game-one", "game-two"
W, T, A = "/v1/foundry/work/", "/v1/foundry/training/", "/admin/api/training/"
SSH = "/v1/foundry/control/workstation-ssh"
KEYS = {"full": ["admin"], "hand": ["inference", "orchestration"], "both": ["admin", "orchestration"],
        "free": ["inference", "orchestration"], "ws-1": ["inference", "orchestration"],
        "ws-1-relay": ["operator"], "admin-one": ["admin"], "op": ["operator"]}
LISTED = ("hand", "both", "ws-1", "ws-1-relay", "admin-one", "op")


def H(kind):
    return {"Authorization": f"Bearer fnd_{kind}_key_123456"}


def _ssh(n):
    """A made-up ssh public key."""
    import base64
    return "ssh-ed25519 " + base64.b64encode(b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + bytes([n]) * 32).decode()


@pytest.fixture()
def env(app):
    svc = app.state.services

    def add(raw):
        raw["clients"] = [{"name": k, "key_hash": hash_key(f"fnd_{k}_key_123456"), "scopes": s,
                           "projects": [GAME] if k in LISTED else []} for k, s in KEYS.items()]
        raw.setdefault("client_auth", {})["protect_admin"] = True
    svc.config_store.save(add)
    now = time.time()
    with TestClient(app, base_url="https://testserver") as c:
        db = svc.machines.db
        db.execute("INSERT INTO machines (name, kind, project, created_ts, enrolled_ts) VALUES "
                   "('ws-1','workstation',?,?,?)", (GAME, now, now))
        # slots 1 and 2 share a host; 4 is on the host of 3 under another name (the same ssh host key)
        for n, project, host, keys in ((1, GAME, "192.0.2.1", []), (2, OTHER, "192.0.2.1", []),
                                       (3, OTHER, "192.0.2.3", [_ssh(90)]), (4, OTHER, "slot-four", [_ssh(90)])):
            db.execute("INSERT INTO machines (name, kind, project, slot, host, created_ts, enrolled_ts, enrolled_addr, "
                       "host_keys) VALUES (?,'slot',?,?,?,?,?,?,?)", (
                           f"s{n}", project, f"slot-{n}", f"studio@{host}", now, now, host if n < 3 else "192.0.2.3",
                                                         json.dumps(keys)))
        yield {"c": c, "svc": svc, "db": svc.db, "app": app}


def _register(env, kind, name, key):
    return env["c"].post(SSH, headers=H(kind), json={"name": name, "public_key": key})


def _let_in(env, slot):
    return M.authorized_keys(env["svc"], env["svc"].machines.get(slot))


# ------------------------------------------------------------------ a workstation's ssh key

@pytest.mark.parametrize("kind", ["hand", "both"])
def test_the_hosts_of_its_projects_let_a_workstation_in(env, kind):
    r = _register(env, kind, "pc", _ssh(1))
    assert r.status_code == 200 and r.json()["status"] == "new", r.text
    assert [s["machine"] for s in r.json()["slots"]] == ["s1", "s2"]      # one host, one list of keys
    assert GAME in r.json()["held"] and "Clients & Keys" in r.json()["held"]
    assert [_ssh(1) in _let_in(env, s) for s in ("s1", "s2", "s3", "s4")] == [True, True, False, False]
    assert _ssh(1) in M.authorized_keys(env["svc"])
    # a slot moves: its host's next refresh has the key, and so has the other one's with the same host key
    env["svc"].machines.db.execute("UPDATE machines SET project=? WHERE name='s4'", (GAME,))
    assert [_ssh(1) in _let_in(env, s) for s in ("s3", "s4")] == [True, True]
    assert _register(env, kind, "pc", _ssh(1)).json()["status"] == "seen"
    # the list grows, or goes: nothing else to do
    env["svc"].config_store.save(lambda raw: [k.update(projects=[]) for k in raw["clients"] if k["name"] == kind])
    r = _register(env, kind, "pc", _ssh(1))
    assert len(r.json()["slots"]) == 4 and "held" not in r.json()


@pytest.mark.parametrize("kind", ["free", "ws-1"])
def test_every_host_lets_in_an_enrolled_workstation_and_a_key_without_a_list(env, kind):
    r = _register(env, kind, "pc", _ssh(2))
    assert r.status_code == 200, r.text
    assert set(r.json()) == {"ok", "status", "fingerprint", "slots"} and len(r.json()["slots"]) == 4
    assert all(_ssh(2) in _let_in(env, s) for s in ("s1", "s2", "s3", "s4"))


def test_a_slot_host_asks_with_its_own_key(env):
    svc = env["svc"]
    svc.config_store.save(lambda raw: raw["clients"].extend(
        {"name": s, "key_hash": hash_key(f"fnd_{s}_key_123456"), "scopes": ["secrets"], "projects": [p], "slots": [n]}
        for s, p, n in (("s1", GAME, "slot-1"), ("s3", OTHER, "slot-3"))))
    _register(env, "hand", "pc", _ssh(1))
    _register(env, "ws-1", "ws-1", _ssh(2))
    for slot, want in (("s1", {_ssh(1), _ssh(2)}), ("s3", {_ssh(2)})):
        r = env["c"].get("/v1/foundry/secrets/authorized-keys", headers=H(slot))
        assert r.status_code == 200 and set(r.json()["keys"]) == want, (slot, r.text)
        r = env["c"].get("/v1/foundry/secrets/enrollment", headers=H(slot))
        assert r.status_code == 200 and set(r.json()["ssh_authorized_keys"]) == want, (slot, r.text)


def test_a_workstation_of_another_key_stays_as_it_is(env):
    db = env["svc"].machines
    assert _register(env, "ws-1", "main", _ssh(3)).status_code == 200
    before = db.workstations()
    for name, key in (("main", _ssh(4)), ("mine", _ssh(3))):
        r = _register(env, "hand", name, key)
        assert r.status_code == 409 and "Machines" in r.json()["error"]["message"], r.text
    r = _register(env, "hand", "main", _ssh(3))           # the same PC with another router key: no error
    assert r.status_code == 200 and r.json()["status"] == "seen" and "held" not in r.json(), r.text
    assert db.workstations() == before
    # a key that is gone holds no name
    env["svc"].config_store.save(lambda raw: raw.update(clients=[k for k in raw["clients"] if k["name"] != "ws-1"]))
    db.register_workstation("main", _ssh(3), "ws-gone", "")
    assert _register(env, "hand", "main", _ssh(4)).json()["status"] == "changed"


def test_one_host_is_what_enrolled_from_one_address(env):
    """An ssh host key that two slots report makes one host of them only then."""
    db = env["svc"].machines
    assert M.host_projects(env["svc"], db.get("s3")) == {OTHER}
    db.db.execute("UPDATE machines SET project=? WHERE name='s4'", (GAME,))
    assert M.host_projects(env["svc"], db.get("s3")) == {GAME, OTHER}
    for addr in ("192.0.2.77", "", None):
        db.db.execute("UPDATE machines SET enrolled_addr=? WHERE name='s4'", (addr,))
        assert M.host_projects(env["svc"], db.get("s3")) == {OTHER}, addr
        assert M.host_projects(env["svc"], db.get("s4")) == {GAME}, addr
    db.db.execute("UPDATE machines SET enrolled_addr=''")
    assert M.host_projects(env["svc"], db.get("s3")) == {OTHER}
    assert M.host_projects(env["svc"], db.get("s1")) == {GAME, OTHER}      # the same address on the page


def test_who_asks_a_slots_host_is_let_in_there(env, monkeypatch):
    from foundry_router import slot_pool as SP
    from foundry_router.control_center import SLOT_ASK_FEATURE
    svc = env["svc"]
    monkeypatch.setattr(SP, "_projects", lambda s: [GAME, OTHER])
    for client, asks in (("hand", ""), ("ws-1", GAME), ("free", GAME)):
        monkeypatch.setattr(svc.control, "sources", lambda ps, client=client: [
            {"kind": "coordinator", "fresh": True, "client_id": client, "detail": {"features": [SLOT_ASK_FEATURE]}}]
            if ps == [GAME] else [])
        assert SP._asker(svc, svc.machines.get("s3"), "") == asks, client
        # the host of two projects lets in the PC of either
        assert SP._asker(svc, svc.machines.get("s2"), "") == GAME, client


def test_the_coordinator_says_once_what_the_answer_says(tmp_path, monkeypatch):
    from foundry_coordinator import slot_ssh as S
    said, answer = [], {"status": "seen", "fingerprint": "f", "slots": [], "held": "limited to game-one: add it"}

    class P:
        class foundry:
            @staticmethod
            def _req(*a, **k):
                return dict(answer), {}

    class C:
        state_dir, projects = str(tmp_path), {"g": P}
    monkeypatch.setattr(S, "ensure_key", lambda name="": _ssh(1))
    x = S.SlotSsh(C, log=said.append, name="pc")
    assert x.sync()["held"] == answer["held"] and x.sync()["ok"]
    assert [m for m in said if "add it" in m] == ["slot ssh: " + answer["held"]]
    answer.pop("held")
    assert "held" not in x.sync()


# ------------------------------------------------------------------ work and training

def _bound(env):
    for sid, p in (("own", GAME), ("far", OTHER)):
        r = env["c"].post(W + "sessions", headers=H("full"), json={
            "session_id": sid, "project_id": p, "task_id": "S-1", "run_id": "run-" + sid,
            "role": "implementer", "persona": "P"})
        assert r.status_code == 200, r.text
        env["db"].execute("INSERT INTO request_log (ts, request_id, project_id, work_task_id, session_id, role, outcome) "
                          "VALUES ('2027-01-01T00:00:00+00:00',?,?,'S-1',?,'implementer','ok')", ("req-" + sid, p, sid))
        for path, body in (("outcomes", {"label": "gate_pass", "project_id": p, "task_id": "S-1"}),
                           ("grades", {"project_id": p, "task_id": "S-1", "rows": [
                               {"session_id": sid, "grade": "accepted"}]}),
                           ("episodes/pipe", {"episodes": [{"episode_id": "ep-" + sid, "project_id": p, "status": "x"}]})):
            r = env["c"].post(T + path, headers=H("full"), json=body)
            assert r.status_code == 200, (path, r.text)
    r = env["c"].put(T + "status/pipe", headers=H("full"), json={
        "projects": {GAME: {"n": 1}, OTHER: {"n": 1}}, "gaps": [{"project_id": OTHER, "why": "x"}]})
    assert r.status_code == 200, r.text


def _rows(db, project):
    out = {}
    for t in ("work_sessions", "work_tasks", "work_events", "training_outcomes", "session_grades", "training_episodes",
              "training_datasets"):
        out[t] = [dict(r) for r in db.query(f"SELECT * FROM {t} WHERE project_id=? ORDER BY rowid", (project,))]
    return out


def _dataset(c, kind, did, projects):
    data = json.dumps({"messages": [{"role": "user", "content": "hello"}]}) + "\n"
    return c.post(T + "datasets/" + did, headers=H(kind), json={
        "manifest": {"dataset_id": did, "purpose": "train", "projects": projects, "kind": "calls"}, "data": data})


def test_a_key_with_both_scopes_posts_and_reads_its_projects_only(env):
    c, db = env["c"], env["db"]
    _bound(env)
    before, h = _rows(db, OTHER), H("both")
    for method, path, body, status in (
            ("POST", W + "sessions", {"session_id": "n1", "project_id": OTHER}, 403),
            ("POST", W + "sessions", {"session_id": "far", "project_id": GAME}, 404),
            ("POST", W + "sessions", {"session_id": "n2", "project_id": GAME, "parent_session_id": "far"}, 404),
            ("GET", W + "sessions/far", None, 404), ("GET", W + "sessions/far/served", None, 403),
            ("PUT", W + f"tasks/{OTHER}/S-1", {"state": "COMPLETE"}, 403),
            ("GET", W + f"usage?project={OTHER}", None, 403), ("GET", W + "usage?session=far", None, 404),
            ("GET", W + "denials?run=run-far", None, 403),
            ("POST", T + "outcomes", {"label": "gate_pass", "project_id": OTHER, "task_id": "S-1"}, 403),
            ("POST", T + "outcomes", {"label": "gate_fail", "request_ids": ["req-far"]}, 403),
            ("POST", T + "outcomes", {"label": "gate_fail", "project_id": GAME, "request_ids": ["req-own", "req-far"]}, 403),
            ("POST", T + "grades", {"project_id": OTHER, "task_id": "S-1", "rows": []}, 403),
            ("POST", T + "grades/calls", {"project_id": OTHER, "session_ids": ["far"]}, 403),
            ("GET", T + "events/cursor?source=kilo", None, 403),
            ("POST", T + "events", {"source": "kilo", "cursor": "9", "events": []}, 403)):
        r = c.request(method, path, headers=h, json=body)
        assert r.status_code == status, (method, path, r.status_code, r.text)
        assert status != 403 or "project" in json.dumps(r.json()), path
    for projects in ([OTHER], [GAME, OTHER], []):
        assert _dataset(c, "both", "a-set-of-data", projects).status_code == 403, projects
    # a session it does not know ends as one nobody bound
    for sid in ("far", "nobody"):
        r = c.post(W + f"sessions/{sid}/end", headers=h, json={"outcome": "x"})
        assert (r.status_code, r.json()) == (200, {"ok": True, "ended": False}), sid
    r = c.post(T + "episodes/pipe", headers=h, json={"episodes": [
        {"episode_id": "ep-far", "project_id": GAME}, {"episode_id": "ep-2", "project_id": OTHER},
        {"episode_id": "ep-3", "project_id": GAME}]})
    assert r.json() == {"ok": True, "recorded": 1, "skipped_project_not_allowed": 2}
    assert _rows(db, OTHER) == before
    for path, key in (("outcomes", "outcomes"), ("grades", "grades")):
        assert {x["project_id"] for x in c.get(T + path, headers=h).json()[key]} == {GAME}
    r = c.put(T + "status/pipe", headers=h, json={"projects": {GAME: {"n": 2}, OTHER: {"n": 9}}, "gaps": [
        {"project_id": GAME, "why": "y"}, {"project_id": OTHER, "why": "z"}]})
    assert r.status_code == 200, r.text
    d = json.loads(db.query_one("SELECT data FROM training_status WHERE pipeline_id='pipe'")["data"])
    assert d["projects"] == {GAME: {"n": 2}, OTHER: {"n": 1}} and [g["why"] for g in d["gaps"]] == ["x", "y"]
    for name in ("one", "two"):                 # a report's datasets have no project: the newest report's count
        assert c.put(T + "status/pipe", headers=h, json={"datasets": [
            {"dataset_id": name}, {"dataset_id": "far", "project_id": OTHER}]}).status_code == 200
        d = json.loads(db.query_one("SELECT data FROM training_status WHERE pipeline_id='pipe'")["data"])
        assert [x["dataset_id"] for x in d["datasets"]] == [name]


@pytest.mark.parametrize("kind", ["hand", "both", "free", "ws-1"])
def test_a_coordinators_day(env, kind):
    """Every call of a running coordinator and its training pipeline for a project it runs."""
    c = env["c"]
    _bound(env)
    event = {"event_id": "e1", "type": "x", "project_id": GAME, "task_id": "S-1", "session_id": "nobody"}
    for method, path, body in (
            ("POST", W + "sessions", {"session_id": "n1", "project_id": GAME, "task_id": "S-1", "role": "implementer",
                                      "parent_session_id": "never-bound", "meta": {"pinned_route": {"backend": "x", "model": "y"}}}),
            ("PUT", W + f"tasks/{GAME}/S-1", {"state": "REVIEWING"}), ("POST", W + "events", {"events": [event]}),
            ("GET", W + "sessions/own/served", None), ("POST", W + "sessions/n1/end", {"outcome": "ok"}),
            ("POST", W + "sessions/never-bound/end", {"outcome": "ok"}),
            ("GET", W + f"usage?project={GAME}", None), ("GET", W + "denials?session=own", None),
            ("POST", T + "outcomes", {"label": "review_approved", "project_id": GAME, "task_id": "S-1",
                                      "session_ids": ["own"], "roles": ["implementer"]}),
            ("POST", T + "outcomes", {"label": "gate_pass", "project_id": GAME, "request_ids": ["req-own"]}),
            ("POST", T + "grades", {"project_id": GAME, "task_id": "S-1", "rows": []}),
            ("GET", T + "outcomes", None), ("GET", T + "grades", None),
            ("GET", f"/v1/foundry/capture/records?project={GAME}", None),
            ("PUT", T + "status/p2", {"projects": {GAME: {}}}),
            ("POST", T + "episodes/p2", {"episodes": [{"episode_id": "ep-9", "project_id": GAME}]}),
            ("POST", "/v1/foundry/control/workstation-active", {"project": GAME, "name": "pc"}),
            ("POST", SSH, {"name": "pc", "public_key": _ssh(7)})):
        r = c.request(method, path, headers=H(kind), json=body)
        assert r.status_code == 200, (method, path, r.text)
    assert _dataset(c, kind, "a-set-of-data", [GAME]).status_code == 200
    # no training store is prepared here: the answer a coordinator knows
    r = c.post(T + "grades/calls", headers=H(kind), json={"project_id": GAME, "session_ids": ["own"]})
    assert (r.status_code, r.json().get("code")) == (409, "no_store")


# ------------------------------------------------------------------ the phone service's token

def test_the_token_of_the_phone_service(env, monkeypatch):
    from foundry_router.ui import alerts_routes as R
    place = {}
    monkeypatch.setattr(R, "client_place", lambda svc, watch: dict(place))
    want = {"ws-1": 1, "ws-1-relay": 1, "free": 1, "full": 1, "hand": 0, "both": 0, "op": 0}
    for now in ({"url": "u", "token": "t"}, {"same": True}, {}):
        place.clear()
        place.update(now)
        for kind, gets in want.items():
            r = env["c"].post("/v1/foundry/telemetry/heartbeat", headers=H(kind), json={
                "contract": CONTRACT, "source": {"id": "client:pc", "kind": "client"}, "sent_ts": time.time(),
                "router_watch": {"on": True}})
            assert r.status_code == 200, r.text
            if gets or "token" not in now:             # a client that has the token is told so
                assert r.json()["alert_place"] == now and "alert_place_why" not in r.json(), kind
            else:
                assert "alert_place" not in r.json() and "FOUNDRY_CLIENT_KEY" in r.json()["alert_place_why"], kind


def test_the_client_says_once_why_it_got_none():
    from foundry_client.relay import Relay
    took, said = [], []
    x = Relay.__new__(Relay)
    answers = iter([{"alert_place_why": "give it its own key"}] * 2 + [{"alert_place": {}}])
    x._post, x.beat_payload, x.clock, x.log = lambda *a: next(answers), dict, time.time, said.append
    x.mgr = type("M", (), {"router_watch": type("W", (), {"take": staticmethod(took.append)})})
    for _ in range(3):
        x.heartbeat()
    assert took == [None, None, {}] and len(said) == 1 and "its own key" in said[0]


# ------------------------------------------------------------------ captured conversations

def test_captured_conversations_are_its_projects(env):
    c, svc = env["c"], env["svc"]
    _bound(env)
    svc.config_store.save(lambda raw: raw.setdefault("training_capture", {}).update(enabled=True))
    for p in (GAME, OTHER):
        svc.capture.store.insert({"ts": time.time(), "kind": "backend_call", "project_id": p, "request_id": "r-" + p,
                                  "backend": "b", "model": "m", "persona": "P", "body": svc.capture.store.pack_body(
                                      json.dumps({"messages": [{"role": "user", "content": "text of " + p}],
                                                  "response": {"content": "answer"}})), "redaction": "{}"})
        assert _dataset(c, "full", "set-of-" + p, [p]).status_code == 200
    assert _dataset(c, "full", "set-of-both", [GAME, OTHER]).status_code == 200
    for kind in ("admin-one", "both", "full"):
        h, all_ = H(kind), kind == "full"
        for q, far in (("?format=raw", all_), (f"?format=raw&project={OTHER}", all_), (f"?format=raw&project={GAME}", False)):
            r = c.get(A + "capture/download" + q, headers=h)
            assert r.status_code == 200 and ("text of " + OTHER in r.text) == far, (kind, q, r.text[:300])
            assert ("text of " + GAME in r.text) == (q[-len(OTHER):] != OTHER), (kind, q)
        r = c.get(A + "datasets", headers=h).json()["datasets"]
        assert len(r) == (3 if all_ else 1) and (all_ or r[0]["project_id"] == GAME)
        for did, mine in (("set-of-" + GAME, True), ("set-of-" + OTHER, all_), ("set-of-both", all_)):
            for f in ("data.jsonl", "manifest.json"):
                assert c.get(A + f"datasets/{did}/{f}", headers=h).status_code == (200 if mine else 404), (kind, did)
        for ep, mine in (("ep-own", True), ("ep-far", all_)):
            assert c.get(A + "episodes/" + ep, headers=h).status_code == (200 if mine else 404), (kind, ep)
        d = c.get(A.rstrip("/"), headers=h).json()
        assert {e["project_id"] for e in d["episodes"]} == ({GAME, OTHER} if all_ else {GAME})
        assert set(d["pipelines"][0]["projects"]) == ({GAME, OTHER} if all_ else {GAME})
        assert len(d["pipelines"][0]["gaps"]) == int(all_)
        r = c.get(A + "prep/file/train.jsonl", headers=h)
        assert (r.status_code, r.json().get("code")) == ((404, None) if all_ else (403, "limited_to_projects"))


def test_every_address_of_training_data_is_decided(env):
    """A new one that reads it stands here, and keeps a key limited to projects to its own."""
    have = {r.path for r in env["app"].routes if "GET" in (getattr(r, "methods", ()) or ())
            and r.path.startswith("/admin/api/training")}
    assert have == {A.rstrip("/"), A + "capture/download", A + "datasets", A + "datasets/{dataset_id}/{name}",
                    A + "episodes/{episode_id}", A + "prep/file/{name}", A + "events/cursor"}
    assert CA.limited_admin({"scopes": ["admin", "orchestration"], "projects": [GAME]})
