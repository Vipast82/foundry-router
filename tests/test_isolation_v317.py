"""v0.181.317: data filters by owner (Roblox game factory plan 10.4, phase 4 item 4.4).

The cross-user refusal test: a non-admin user signs in and tries to read and change each
kind of another user's data, through every control center route, every /admin route, the
secret pulls and a key of their own. Every attempt is refused, and the same sweep as the
admin finds the data, so the sweep would see a leak."""

import re
import time

import pytest
from fastapi.testclient import TestClient

from foundry_router import users as U
from foundry_router.control_center import CONTRACT
from tests.as_owner import signed_in_admin  # noqa: F401  (every owner change here is a signed-in admin's)

PW = "correct horse battery"
KEY = "fnd_admin_key_123456"
COORD_KEY = "fnd_coord_key_1234567"
SON_KEY = "fnd_son_key_12345678"
SON_ADMIN_KEY = "fnd_son_admin_key_123"
H = {"Authorization": "Bearer " + KEY}
COORD = {"Authorization": "Bearer " + COORD_KEY}
MARK = "VICTORS-PRIVATE-7f3a"          # in every kind of the admin's data
SONMARK = "SONS-OWN-41c2"


class Peer:
    def __init__(self, app, addr="192.168.0.20"):
        self.app, self.addr = app, addr

    async def __call__(self, scope, receive, send):
        if scope.get("type") in ("http", "websocket"):
            scope = {**scope, "client": (self.addr, 50123)}
        await self.app(scope, receive, send)


def _batch(*obs):
    return {"contract": CONTRACT, "source": {"id": "coordinator:ws", "kind": "coordinator"},
            "sent_ts": time.time(), "observations": list(obs)}


def _seed(c, project, mark, ses, task):
    obs = [{"type": "task", "project_id": project, "task_id": task, "state": "AWAITING_HUMAN",
            "session_id": ses, "run_id": task + "-a1", "attempt": 1, "phase": "implement",
            "title": mark + " task"},
           {"type": "session", "id": ses, "project_id": project, "task_id": task,
            "title": mark + " session", "status": {"value": "busy", "source": "test"}},
           {"type": "part", "id": "prt_" + ses, "message_id": "m_" + ses, "session_id": ses,
            "project_id": project, "kind": "text", "text": mark + " said this", "ts": time.time()},
           {"type": "pending", "kind": "question", "request_id": "que_" + ses, "session_id": ses,
            "project_id": project, "task_id": task,
            "questions": [{"question": mark + " which one?", "options": [{"label": "a"}]}]}]
    r = c.post("/v1/foundry/telemetry/batch", headers=COORD, json=_batch(*obs))
    assert r.status_code == 200, r.text


@pytest.fixture()
def env(app, monkeypatch):
    from foundry_router import machines
    from foundry_router.client_keys import hash_key
    monkeypatch.setattr(machines, "_project_ids", lambda svc: ["animaluprising", "sonsgame"])
    svc = app.state.services

    def add(raw):
        raw["clients"] = [
            {"name": "ops", "key_hash": hash_key(KEY), "scopes": ["admin"]},
            {"name": "coordinator", "key_hash": hash_key(COORD_KEY),
             "scopes": ["inference", "orchestration"]},
            {"name": "sons-key", "key_hash": hash_key(SON_KEY),
             "scopes": ["operator", "secrets", "inference"]},
            {"name": "sons-admin", "key_hash": hash_key(SON_ADMIN_KEY), "scopes": ["admin"]}]
    svc.config_store.save(add)
    peer = Peer(app)
    with TestClient(peer, base_url="https://testserver") as c:
        for name, role in (("victor", "admin"), ("son", "user")):
            r = c.post("/admin/api/users", json={"name": name, "role": role, "password": PW})
            assert r.status_code == 200, r.text
        app.state.tls = True
        r = c.post("/admin/api/config/users_auth", json={"enabled": True}, headers=H)
        assert r.status_code == 200, r.text
        r = c.post("/admin/api/owners", headers=H,
                   json={"kind": "project", "name": "sonsgame", "owner": "son"})
        assert r.status_code == 200, r.text
        r = c.post("/admin/api/owners", headers=H,
                   json={"kind": "client", "name": "sons-key", "owner": "son"})
        assert r.status_code == 200, r.text
        _seed(c, "animaluprising", MARK, "ses_v", "T-V")
        _seed(c, "sonsgame", SONMARK, "ses_s", "T-S")
        # one coordinator runs both games: its heartbeat carries both projects' blocks
        hb = {"contract": CONTRACT, "source": {"id": "coordinator:ws", "kind": "coordinator"},
              "projects": ["animaluprising", "sonsgame"],
              "board": {"animaluprising": {"note": MARK}, "sonsgame": {"note": SONMARK}},
              "tracks": {"animaluprising": {"note": MARK}, "sonsgame": {"note": SONMARK}},
              "orders": {"animaluprising": {"note": MARK}, "sonsgame": {"note": SONMARK}},
              "prep_queue": {"animaluprising": {"note": MARK}},
              "watch_log": [MARK + " watch line"], "slot_pool": {"note": MARK},
              "kilo": {"note": MARK}, "errors": [MARK],
              "checks": [{"project": "animaluprising", "task": "T-V", "kind": MARK}]}
        r = c.post("/v1/foundry/telemetry/heartbeat", headers=COORD, json=hb)
        assert r.status_code == 200, r.text
        # a bridge that watches both games reports its stream and capabilities per project
        br = {"contract": CONTRACT,
              "source": {"id": "bridge:ws", "kind": "bridge",
                         "capabilities": {"animaluprising": {MARK: True},
                                          "sonsgame": {SONMARK: True}}},
              "projects": ["animaluprising", "sonsgame"],
              "event_stream": {"animaluprising": MARK, "sonsgame": SONMARK}}
        r = c.post("/v1/foundry/telemetry/heartbeat", headers=COORD, json=br)
        assert r.status_code == 200, r.text
        # a router-wide alert (no project) that names the admin's things
        svc.control.raise_alert("test:global", "secret_access", "warning", MARK + " global",
                                MARK + " detail", {})
        yield {"c": c, "peer": peer, "app": app, "svc": svc}


def _signed_in(env, name):
    c = TestClient(env["peer"], base_url="https://testserver")
    r = c.post("/auth/login", json={"username": name, "password": PW})
    assert r.status_code == 200, r.text
    tok = c.cookies.get(U.HOST_PREFIX + U.CSRF_COOKIE)
    return c, {"X-Foundry-CSRF": tok, "x-foundry-csrf": tok}


def _url(path):
    vals = {"project_id": "animaluprising", "task_id": "T-V", "session_id": "ses_v",
            "thread_id": "x", "alert_id": "x", "action_id": "x", "run_id": "x",
            "artifact_id": "x"}
    p = re.sub(r"\{([a-z_]+)(:path)?\}", lambda m: vals.get(m.group(1), "x"), path)
    return p + ("?project=animaluprising&kind=memory&q=VICTORS&session=ses_v&task=T-V"
                "&sessions=ses_v")


def _control_gets(app):
    for r in app.routes:
        p = getattr(r, "path", "")
        if p.startswith("/control/api/") and "GET" in (getattr(r, "methods", None) or ()) \
                and p != "/control/api/stream":
            yield p


def test_the_admin_sweep_sees_the_data(env):
    """The control: the same sweep, signed in as the admin, finds the admin's data, so the
    user's sweep below would see a leak."""
    c, _ = _signed_in(env, "victor")
    hits = [p for p in _control_gets(env["app"]) if MARK in c.get(_url(p)).text]
    for p in ("/control/api/overview", "/control/api/capabilities", "/control/api/board",
              "/control/api/tracks", "/control/api/orders", "/control/api/alerts",
              "/control/api/sessions/{session_id}/parts", "/control/api/search"):
        assert p in hits, (p, hits)


def test_a_user_reads_nothing_of_another_users_projects(env):
    c, _ = _signed_in(env, "son")
    s = c.get("/control/api/session").json()
    assert s["projects"] == ["sonsgame"] and s["role"] == "user"
    leaks, errors = [], []
    for p in _control_gets(env["app"]):
        r = c.get(_url(p))
        if r.status_code >= 500:
            errors.append((p, r.status_code))
        if MARK in r.text:
            leaks.append(p)
    assert not errors, errors
    assert not leaks, f"another user's data came back from: {leaks}"
    # their own project they do see, the shared coordinator's block for it included
    assert SONMARK in c.get("/control/api/sessions/ses_s/parts").text
    assert SONMARK in c.get("/control/api/board?project=sonsgame").text
    assert SONMARK in c.get("/control/api/capabilities").text


def test_a_user_changes_nothing_of_another_users_projects(env):
    c, h = _signed_in(env, "son")
    base = {"project_id": "animaluprising", "task_id": "T-V", "session_id": "ses_v",
            "expected": {"task_state": "AWAITING_HUMAN"}}
    tries = [
        {"kind": "answer_question", "request_id": "que_ses_v", "answers": [["a"]]},
        {"kind": "pause"}, {"kind": "instruction", "text": "stop"},
        {"kind": "project_pause", "mode": "safe"},
        {"kind": "queue_requeue"},
        {"kind": "track_start", "track": "t1"},
        {"kind": "order_add", "order": "keep_going", "minutes": 30},
        {"kind": "prep_add", "entry": {"kind": "script", "script": "x"}},
        {"kind": "memory_add", "file": "DECISIONS.md", "text": "x"},
        {"kind": "assistant_plan", "request": "do things"},
        {"kind": "playbook_add", "project_id": "@playbook", "file": "howto/x.md", "text": "x"},
        {"kind": "playbook_add", "project_id": "sonsgame", "file": "howto/x.md", "text": "x"},
        {"kind": "client_restart", "component": "coordinator"},
    ]
    for i, t in enumerate(tries):
        body = {**base, **t, "idempotency_key": f"son-try-{i:04d}"}
        r = c.post("/control/api/actions", headers=h, json=body)
        assert r.status_code in (400, 403, 404), (t["kind"], r.status_code, r.text)
    svc = env["svc"]
    assert not [a for a in svc.control.actions([]) if a.get("project_id") == "animaluprising"]
    targets = svc.control.alerts([], "", 100)
    assert any(a["project_id"] == "animaluprising" for a in targets)
    assert any(a["project_id"] == "" for a in targets)
    for al in targets:
        if al["project_id"] == "sonsgame":
            continue
        aid = al["alert_id"]
        for verb in ("ack", "dismiss"):
            assert c.post(f"/control/api/alerts/{aid}/{verb}", headers=h).status_code in (403, 404)
        assert c.post(f"/control/api/alerts/{aid}/delivery", headers=h,
                      json={"channel": "visual", "result": "ok"}).status_code in (403, 404)
        assert svc.control.alert(aid)["status"] == "new"
    assert c.post("/control/api/alerts/dismiss-info", headers=h).status_code == 200
    assert svc.control.alert(targets[0]["alert_id"])["status"] in ("new", "acknowledged")
    assert not [a for a in svc.control.actions([]) if a.get("kind", "").startswith("playbook")]


def test_router_wide_data_and_settings_stay_with_admins(env):
    c, h = _signed_in(env, "son")
    for p in ("/control/api/helpers", "/control/api/automation/usage",
              "/control/api/automation/seed", "/control/api/memory?project=@playbook",
              "/control/api/memory/search?project=@playbook&q=x",
              "/control/api/chat/backend", "/control/api/services"):
        r = c.get(p)
        assert r.status_code == 403 and r.json()["code"] == "admin_only", (p, r.text)
    assert c.put("/control/api/settings", headers=h, json={"session_hours": 1}).status_code == 403
    assert c.post("/control/api/helpers/evaluate", headers=h, json={}).status_code == 403
    assert c.post("/control/api/automation/dry-run", headers=h, json={"doc": {}}).status_code == 403
    t = c.post("/control/api/chat/threads", headers=h, json={"title": "x"})
    if t.status_code == 200:
        tid = t.json().get("thread", t.json()).get("thread_id") or t.json().get("id") or "x"
        r = c.post(f"/control/api/chat/threads/{tid}/turns", headers=h, json={"text": "hi"})
        assert r.status_code == 403
    assert c.get("/control/api/digests").json()["digests"] == []


def test_a_user_reaches_no_admin_route(env):
    c, h = _signed_in(env, "son")
    bad = []
    for r in env["app"].routes:
        p = getattr(r, "path", "")
        if not p.startswith("/admin") or "GET" not in (getattr(r, "methods", None) or ()):
            continue
        got = c.get(re.sub(r"\{[^}]+\}", "x", p))
        if got.status_code not in (401, 403):
            bad.append((p, got.status_code))
    assert not bad, bad
    assert c.post("/admin/api/owners", headers=h,
                  json={"kind": "project", "name": "animaluprising", "owner": "son"}).status_code == 403


def test_a_users_key_is_limited_to_their_projects(env):
    c = TestClient(env["peer"], base_url="https://testserver")
    r = c.post("/control/api/login", json={"key": SON_KEY})
    assert r.status_code == 200, r.text
    s = c.get("/control/api/session").json()
    assert s["projects"] == ["sonsgame"] and s["role"] == "user"
    assert MARK not in c.get("/control/api/sessions/ses_v/parts").text
    assert c.get("/control/api/helpers").status_code == 403
    k = {"Authorization": "Bearer " + SON_KEY}
    for q in ("project=animaluprising", ""):
        r = c.get("/v1/foundry/secrets/bundle?" + q, headers=k)
        assert r.status_code == 403, (q, r.text)
    # taking the project away takes it from the key at once (read on every request)
    env["c"].post("/admin/api/owners", headers=H,
                  json={"kind": "project", "name": "sonsgame", "owner": ""})
    assert c.get("/control/api/session").json()["projects"] == ["(none)"]
    assert SONMARK not in c.get("/control/api/sessions/ses_s/parts").text


def test_a_user_never_holds_an_admin_key(env):
    r = env["c"].post("/admin/api/owners", headers=H,
                      json={"kind": "client", "name": "sons-admin", "owner": "son"})
    assert r.status_code == 400 and "admin" in r.text
    assert env["c"].patch("/admin/api/setup/clients/sons-key", headers=H,
                          json={"scopes": ["admin"]}).status_code == 400

    def plant(raw):                                   # as a restored config version would
        for x in raw["clients"]:
            if x["name"] == "sons-admin":
                x["owner"] = "son"
    env["svc"].config_store.save(plant)
    c = TestClient(env["peer"], base_url="https://testserver")
    k = {"Authorization": "Bearer " + SON_ADMIN_KEY}
    assert c.get("/admin/api/users", headers=k).status_code == 403
    assert c.post("/auth/login", json={"key": SON_ADMIN_KEY}).status_code in (401, 403)


def test_off_by_default_owners_limit_nothing(app, monkeypatch):
    """While users are off nothing is limited by owners; a key owned by a user who is not
    an admin is refused then (v0.181.319: nothing would hold it to that user's projects),
    and a key with no owner acts as before."""
    from foundry_router import owners as O
    from foundry_router.client_keys import hash_key
    svc = app.state.services
    c = TestClient(app)
    assert c.post("/admin/api/users", json={"name": "son", "role": "user",
                                            "password": PW}).status_code == 200

    def add(raw):
        raw["clients"] = [{"name": "k", "key_hash": hash_key(SON_KEY), "scopes": ["operator"],
                           "owner": "son"}]
    svc.config_store.save(add)
    assert O.key_projects(svc, "k", []) is None
    assert c.post("/control/api/login", json={"key": SON_KEY}).status_code == 401
    assert O.key_refused(svc, "k")

    def unown(raw):
        raw["clients"][0]["owner"] = ""
    svc.config_store.save(unown)
    r = c.post("/control/api/login", json={"key": SON_KEY})
    assert r.status_code == 200
    assert c.get("/control/api/session").json()["projects"] == []


def test_a_removed_key_ends_its_control_center_session(env):
    c = TestClient(env["peer"], base_url="https://testserver")
    assert c.post("/control/api/login", json={"key": SON_KEY}).status_code == 200
    assert c.get("/control/api/session").status_code == 200

    def drop(raw):
        raw["clients"] = [x for x in raw["clients"] if x["name"] != "sons-key"]
    env["svc"].config_store.save(drop)
    assert c.get("/control/api/session").status_code == 401
    assert MARK not in c.get("/control/api/overview").text


def test_a_users_key_relays_and_claims_nothing(env):
    """The operator scope opens the Foundry Client's relay paths; a user's key never
    reports as the admin's client or claims the admin's work."""
    k = {"Authorization": "Bearer " + SON_KEY}
    c = env["c"]
    hb = {"contract": CONTRACT, "source": {"id": "client:ws", "kind": "client"}}
    assert c.post("/v1/foundry/telemetry/heartbeat", headers=k, json=hb).status_code == 403
    assert c.post("/v1/foundry/control/claim", headers=k,
                  json={"source_id": "client:ws", "source_kind": "client",
                        "projects": ["animaluprising"]}).status_code == 403
    assert c.post("/v1/foundry/telemetry/batch", headers=k,
                  json=_batch()).status_code == 403


def test_a_stale_key_cookie_falls_back_to_the_pages_session(env):
    """A control center cookie whose key was removed is ended, and the person's own /ui
    session still works (no loop between sign-in and the control center)."""
    c, h = _signed_in(env, "son")
    assert c.post("/control/api/login", json={"key": SON_KEY}).status_code == 200

    def drop(raw):
        raw["clients"] = [x for x in raw["clients"] if x["name"] != "sons-key"]
    env["svc"].config_store.save(drop)
    s = c.get("/control/api/session")
    assert s.status_code == 200 and s.json()["actor"] == "user:son"
