"""v0.181.320: agent assignments per user and backend allow-lists for users' keys (Roblox game
factory plan phase 4, item 4.6, plan 8.3 and 10.5, D19 and D20). A row may be for a user: it
counts all of that user's projects together; a project uses its own row first, then its
owner's. While enforce is on, a user's own key reaches only the groups their rows give."""

from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from foundry_router import agent_guard as AG
from foundry_router import agent_leases as AL
from foundry_router import client_auth
from foundry_router.config import AgentLeasesConfig, BackendConfig

ROOT = Path(__file__).resolve().parents[1]
PW = "correct horse battery"
KEY = "fnd_admin_key_123456"
COORD = "fnd_coord_key_123456"
SONKEY = "fnd_son_tool_key_123456"
H = {"Authorization": "Bearer " + KEY}
C = {"Authorization": "Bearer " + COORD}
GROUPS = [{"name": "claude", "backends": ["meridian"]}, {"name": "local", "backends": ["strata"]}]


class Peer:
    def __init__(self, app, addr="192.168.0.20"):
        self.app, self.addr = app, addr

    async def __call__(self, scope, receive, send):
        if scope.get("type") in ("http", "websocket"):
            scope = {**scope, "client": (self.addr, 50123)}
        await self.app(scope, receive, send)


@pytest.fixture()
def env(app, monkeypatch):
    from foundry_router import machines
    from foundry_router.client_keys import hash_key
    from foundry_router import owners as O
    monkeypatch.setattr(machines, "_project_ids",
                        lambda svc: ["animaluprising", "crash", "sonsgame"])
    svc = app.state.services
    svc.config_store.save(lambda raw: raw.update(clients=[
        {"name": "ops", "key_hash": hash_key(KEY), "scopes": ["admin"]},
        {"name": "coord", "key_hash": hash_key(COORD), "scopes": ["inference", "orchestration"]},
        {"name": "son.tool", "key_hash": hash_key(SONKEY),
         "scopes": ["inference", "orchestration"]}]))
    real_get = svc.personas.get
    monkeypatch.setattr(svc.personas, "get", lambda name: real_get(name) or {
        "enabled": True, "virtual_name": name})
    monkeypatch.setattr(AL, "_routes", lambda svc, persona: [("meridian", "sonnet"),
                                                             ("strata", "qwen")])

    async def usage(svc, routes):
        return {}
    monkeypatch.setattr(AL, "_usage", usage)
    O.clear_cache()
    peer = Peer(app)
    with TestClient(peer, base_url="https://testserver") as c:
        for name, role in (("victor", "admin"), ("son", "user")):
            assert c.post("/admin/api/users", json={"name": name, "role": role,
                                                    "password": PW}, headers=H).status_code == 200
        for p in ("crash", "sonsgame"):
            assert c.post("/admin/api/owners", headers=H, json={
                "kind": "project", "name": p, "owner": "son"}).status_code == 200
        assert c.post("/admin/api/owners", headers=H, json={
            "kind": "client", "name": "son.tool", "owner": "son"}).status_code == 200
        yield {"c": c, "peer": peer, "svc": svc, "app": app}
    O.clear_cache()


def _set(env, body):
    return env["c"].post("/admin/api/config/agent_leases", json=body, headers=H)


def _ask(env, project, session, headers=C):
    return env["c"].post("/v1/foundry/agents/lease", headers=headers, json={
        "project": project, "role": "implementer", "persona": "Foundry-Implementer",
        "session": session})


CONNS = [{"name": "meridian", "type": "anthropic-compatible", "url": "http://192.0.2.1"},
         {"name": "strata", "type": "openai-compatible", "url": "http://192.0.2.2",
          "flavor": "llamacpp"}]


def _conns(env):
    env["svc"].config_store.save(lambda raw: raw["backend_pool"]["internal"].update(
        backends=[dict(b) for b in CONNS]))


def _users_on(env):
    _conns(env)
    env["app"].state.tls = True
    assert env["c"].post("/admin/api/config/users_auth", json={"enabled": True},
                         headers=H).status_code == 200


def test_a_user_row_counts_all_their_projects_together(env):
    r = _set(env, {"enforce": True, "groups": GROUPS, "confirm_zero": True, "assignments": [
        {"project": "animaluprising", "group": "claude", "count": 1},
        {"user": "son", "group": "local", "count": 1}]})
    assert r.status_code == 200, r.text
    a = _ask(env, "crash", "s1").json()
    assert a["granted"] and a["group"] == "local"          # no claude row: the son's local row
    b = _ask(env, "sonsgame", "s2").json()
    assert not b["granted"] and b["wait"] and "son's projects" in b["reason"]
    v = env["c"].get("/admin/api/agent-assignments", headers=H).json()
    row = next(x for x in v["assignments"] if x.get("user") == "son")
    assert row["active"] == 1 and v["owners"]["crash"] == "son" and "son" in v["users"]
    env["c"].post(f"/v1/foundry/agents/lease/{a['lease_id']}/release", headers=C)
    assert _ask(env, "sonsgame", "s2").json()["granted"]
    # AU draws only from its own row; the son's row is not AU's (AU is the first admin's)
    assert _ask(env, "animaluprising", "a1").json()["group"] == "claude"
    assert not _ask(env, "animaluprising", "a2").json()["granted"]


def test_a_project_row_is_a_share_inside_its_owners_row(env):
    """The son's 2 local agents split 1 to each game: a project row never adds to the user's
    total (plan 8.3, D29)."""
    _set(env, {"enforce": True, "groups": GROUPS, "confirm_zero": True, "assignments": [
        {"user": "son", "group": "local", "count": 2},
        {"project": "sonsgame", "group": "local", "count": 1},
        {"project": "crash", "group": "local", "count": 1}]})
    assert _ask(env, "crash", "s1").json()["granted"]
    assert not _ask(env, "crash", "s2").json()["granted"]     # crash's share is full
    assert _ask(env, "sonsgame", "s3").json()["granted"]
    _set(env, {"enforce": True, "groups": GROUPS, "confirm_zero": True, "assignments": [
        {"user": "son", "group": "local", "count": 2},
        {"project": "sonsgame", "group": "local", "count": 2}]})
    r = _ask(env, "sonsgame", "s4").json()                    # the son's 2 are both held
    assert not r["granted"] and "son's projects" in r["reason"]
    # a row at 0 closes the group for the project, whatever the owner's row says
    _set(env, {"enforce": True, "groups": GROUPS, "confirm_zero": True, "assignments": [
        {"user": "son", "group": "local", "count": 5},
        {"project": "sonsgame", "group": "local", "count": 0}]})
    assert not _ask(env, "sonsgame", "s5").json()["granted"]


def test_saving_user_rows(env):
    base = {"enforce": False, "groups": GROUPS}
    r = _set(env, {**base, "assignments": [{"user": "nobody", "group": "local"}]})
    assert r.status_code == 400 and "no user named nobody" in r.text
    r = _set(env, {**base, "assignments": [{"user": "son", "project": "crash", "group": "local"}]})
    assert r.status_code == 400
    r = _set(env, {**base, "assignments": [{"group": "local"}]})
    assert r.status_code == 400
    r = _set(env, {**base, "assignments": [{"user": "son", "group": "local"},
                                           {"user": "son", "group": "local"}]})
    assert r.status_code == 400
    r = _set(env, {**base, "assignments": [{"user": "son", "group": "local"},
                                           {"project": "crash", "group": "local"}]})
    assert r.status_code == 200, r.text
    raw = env["svc"].config_store.config.agent_leases.model_dump(exclude_defaults=True)
    assert raw["assignments"] == [{"user": "son", "group": "local"},
                                  {"project": "crash", "group": "local"}]
    # a user named in a row cannot be deleted
    r = env["c"].post("/admin/api/users/son/delete", headers=H)
    assert r.status_code == 409 and "agent assignment" in r.text


def test_turning_enforce_on_counts_the_owners_row(env):
    r = _set(env, {"enforce": True, "groups": GROUPS,
                   "assignments": [{"user": "son", "group": "local", "count": 2}]})
    assert r.status_code == 409 and r.json()["zero"] == ["animaluprising"]   # not crash/sonsgame


def test_backstop_rules_and_closed_backends_for_users(env):
    cfg = SimpleNamespace(agent_leases=AgentLeasesConfig.model_validate({
        "enforce": True, "groups": GROUPS, "assignments": [
            {"user": "son", "group": "local", "count": 2},
            {"project": "sonsgame", "group": "local", "count": 1}]}))
    AG.install(env["svc"])
    rules = {r.name: r for r in AG.backstop_rules(cfg)}
    assert rules["agents:@son:local"].match["project"] == ["crash", "sonsgame"]
    assert rules["agents:@son:local"].max_active == 2
    assert rules["agents:sonsgame:local"].match["project"] == "sonsgame"
    assert AG.closed_backends(cfg, "crash", "son") == {"meridian"}
    assert AG.closed_backends(cfg, "crash", "") == {"meridian", "strata"}
    assert AG.closed_backends(cfg, "animaluprising", "victor") == {"meridian", "strata"}
    assert AG.user_closed(cfg, "son") == {"meridian"}
    zero = SimpleNamespace(agent_leases=AgentLeasesConfig.model_validate({
        "enforce": True, "groups": GROUPS, "assignments": [
            {"user": "son", "group": "local", "count": 0},
            {"project": "sonsgame", "group": "local", "count": 1}]}))
    assert AG.closed_backends(zero, "sonsgame", "son") == {"meridian", "strata"}
    assert AG.user_closed(zero, "son") == {"meridian", "strata"}
    assert AG.user_closed(cfg, "victor") == {"meridian", "strata"}
    # project rows only: nothing about owners is read and nothing changes from v0.181.310
    only = SimpleNamespace(agent_leases=AgentLeasesConfig.model_validate({
        "enforce": True, "groups": GROUPS,
        "assignments": [{"project": "crash", "group": "local"}]}))
    assert [r.name for r in AG.backstop_rules(only)] == ["agents:crash:local"]


def test_a_users_key_reaches_only_their_groups_and_projects(env):
    _set(env, {"enforce": True, "groups": GROUPS, "confirm_zero": True, "assignments": [
        {"project": "animaluprising", "group": "claude", "count": 1},
        {"user": "son", "group": "local", "count": 1}]})
    _users_on(env)
    son = {"Authorization": "Bearer " + SONKEY}
    # a user's key keeps the orchestration scope since v0.181.323 (the routes keep it to its
    # user's projects): another user's project is refused, its own is served ...
    assert _ask(env, "animaluprising", "x1", son).status_code == 403
    assert _ask(env, "crash", "x1", son).status_code != 403
    AG.install(env["svc"])
    tok = client_auth._client.set({"client_id": "son.tool"})
    try:
        # ... and the lease routes hold such a key to its user's projects as well
        assert AL._allowed("crash", env["svc"]) and AL._allowed("sonsgame", env["svc"])
        assert not AL._allowed("animaluprising", env["svc"])
        assert AG.current_user() == "son"
        assert AG.closed_now() == {"meridian"}
        assert "given to son" in AG.refusal("Foundry-Chat")
    finally:
        client_auth._client.reset(tok)
    tok = client_auth._client.set({"client_id": "coord"})          # the admin's keys: unchanged
    try:
        assert AG.current_user() == "" and AG.closed_now() == set()
    finally:
        client_auth._client.reset(tok)


def test_a_new_user_inherits_no_stale_rows(env):
    def put(raw):
        raw.setdefault("agent_leases", {}).setdefault("assignments", []).append(
            {"user": "ghost", "group": "local", "count": 1})
        raw["agent_leases"]["groups"] = GROUPS
    env["svc"].config_store.save(put)                              # a restored config version
    assert env["c"].post("/admin/api/users", json={"name": "ghost", "role": "user",
                                                   "password": PW}, headers=H).status_code == 200
    assert not [a for a in env["svc"].config_store.config.agent_leases.assignments
                if a.user == "ghost"]


def test_the_page_offers_users_in_the_assignments():
    s = (ROOT / "foundry_router" / "ui" / "static" / "index.html").read_text(encoding="utf-8")
    assert 'data-f="who"' in s and "Users (all their projects)" in s
    assert "o = a.user ? {user: a.user} : {project: a.project}" in s


def test_a_users_key_never_takes_another_projects_session(env):
    """A bound session id of a project the key's user does not own is dropped: the call is
    neither that project's nor given its backends (the review's high finding)."""
    from fastapi import Request
    _set(env, {"enforce": True, "groups": GROUPS, "confirm_zero": True, "assignments": [
        {"project": "animaluprising", "group": "claude", "count": 1},
        {"user": "son", "group": "local", "count": 1}]})
    c = env["c"]
    for sid, project in (("au-sess", "animaluprising"), ("son-sess", "crash")):
        r = c.post("/v1/foundry/work/sessions", headers=C, json={
            "session_id": sid, "project_id": project, "task_id": "t1", "run_id": "r1",
            "role": "implementer", "persona": "P"})
        assert r.status_code == 200, r.text
    AG.install(env["svc"])

    async def ctx(request: Request):
        cur = client_auth.current()
        return {"session_id": cur.get("session_id"), "project_id": cur.get("project_id"),
                "closed": sorted(AG.closed_now())}
    env["app"].add_api_route("/v1/test-ctx-v320", ctx, methods=["GET"])
    _users_on(env)
    son = {"Authorization": "Bearer " + SONKEY}
    r = c.get("/v1/test-ctx-v320", headers={**son, "x-foundry-session": "au-sess"}).json()
    assert r == {"session_id": None, "project_id": None, "closed": ["meridian"]}
    r = c.get("/v1/test-ctx-v320", headers={**son, "x-session-id": "au-sess"}).json()
    assert r["project_id"] is None and r["closed"] == ["meridian"]
    r = c.get("/v1/test-ctx-v320", headers={**son, "x-foundry-session": "son-sess"}).json()
    assert r["project_id"] == "crash" and r["closed"] == ["meridian"]
    # the coordinator's own key keeps AU's session (and AU's claude row)
    r = c.get("/v1/test-ctx-v320", headers={**C, "x-foundry-session": "au-sess"}).json()
    assert r["project_id"] == "animaluprising" and r["closed"] == ["strata"]


def test_project_rows_only_read_no_owner(env, monkeypatch):
    """A router whose rows are all for projects reads no owner on a routed call."""
    from foundry_router import owners as O
    cfg = SimpleNamespace(agent_leases=AgentLeasesConfig.model_validate({
        "enforce": True, "groups": GROUPS,
        "assignments": [{"project": "crash", "group": "local"}]}))
    AG.install(env["svc"])
    monkeypatch.setattr(env["svc"].config_store, "config", SimpleNamespace(
        agent_leases=cfg.agent_leases, clients=[], users_auth=None,
        backend_pool=SimpleNamespace(internal=SimpleNamespace(
            backends=[BackendConfig(**b) for b in CONNS]))))

    def boom(*a, **k):
        raise AssertionError("owners read")
    monkeypatch.setattr(O, "owners_snapshot", boom)
    monkeypatch.setattr(AG, "current_project", lambda: "crash")
    assert AG.closed_now() == {"meridian"}
    assert [r.name for r in AG.backstop_rules(cfg)] == ["agents:crash:local"]


def test_image_jobs_keep_to_the_assignments(env, monkeypatch):
    from foundry_router.media import MediaError
    media = env["svc"].media
    st = SimpleNamespace(config=SimpleNamespace(name="meridian", type="openai", url="u",
                                                api_key="k", enabled=True))
    monkeypatch.setattr(media, "resolve_model", lambda m: ("gpt-image-1", None))
    monkeypatch.setattr(media, "resolve_backend", lambda m, p=None: (st, {"name": "meridian"}))
    monkeypatch.setattr(AG, "closed_now", lambda m="": {"meridian"})
    monkeypatch.setattr(AG, "refusal", lambda n: f"no assigned backend can serve {n} for son's keys")
    import asyncio
    with pytest.raises(MediaError) as e:
        asyncio.run(media.submit("generate", prompt="a cat"))
    assert e.value.code == "agent_backend_closed" and "son's keys" in str(e.value)


def test_a_users_call_is_held_through_the_real_middleware(env, monkeypatch):
    """The son's key, through the real middleware and the pool's own candidate code (nothing
    mocked between): a model only Claude serves is gone, his session headers are his own,
    and an agent-backed persona does not serve him."""
    from fastapi import Request
    from foundry_router import request_context
    from foundry_router.facade import ollama_api as O
    from foundry_router.pool.internal import InternalPool
    _set(env, {"enforce": True, "groups": GROUPS, "confirm_zero": True, "assignments": [
        {"user": "son", "group": "local", "count": 1}]})
    AG.install(env["svc"])
    st = lambda n, ms: SimpleNamespace(config=BackendConfig(
        **next(b for b in CONNS if b["name"] == n), priority=0),
                                       models=ms, healthy=True, cooldown_until=0,
                                       ever_checked=True)
    pool = object.__new__(InternalPool)
    pool.cfg = SimpleNamespace(paid_may_take_over=True)
    pool.backends = {"meridian": st("meridian", ["sonnet"]), "strata": st("strata", ["qwen"])}
    fake = SimpleNamespace(pool=pool, registry=SimpleNamespace(get=lambda m: {}),
                           agents=SimpleNamespace(get=lambda n: object(), healthy=lambda n: True))
    monkeypatch.setattr("foundry_router.lanes.all_models", lambda p: ["sonnet", "qwen"])
    persona = {"model_allowlist": '["sonnet", "qwen"]', "pinned_models": '["sonnet", "qwen"]'}

    async def probe(request: Request):
        request_context.capture(request.headers)
        return {"strict": O.strict_candidates(fake, persona),
                "pool": [s.config.name for s in pool._candidates("sonnet")],
                "headers": request_context.client_headers(),
                "agent": O._agent_backend_refusal(fake, "hermes")}
    env["app"].add_api_route("/v1/test-probe-v320", probe, methods=["GET"])
    _users_on(env)
    son = {"Authorization": "Bearer " + SONKEY, "x-session-id": "victors-kilo-1"}
    r = env["c"].get("/v1/test-probe-v320", headers=son).json()
    assert r["strict"] == ["qwen"] and r["pool"] == []
    assert r["headers"] == {"x-session-id": "user:son:victors-kilo-1"}
    assert "user's keys" in r["agent"]
    r = env["c"].get("/v1/test-probe-v320", headers={**C, "x-session-id": "victors-kilo-1"}).json()
    assert r["strict"] == ["sonnet", "qwen"] and r["pool"] == ["meridian"]
    assert r["headers"] == {"x-session-id": "victors-kilo-1"} and r["agent"] is None


def test_a_failed_owner_read_waits_instead_of_granting(env, monkeypatch):
    from foundry_router import owners as O
    _set(env, {"enforce": True, "groups": GROUPS, "confirm_zero": True, "assignments": [
        {"user": "son", "group": "local", "count": 1}]})

    def boom(*a, **k):
        raise RuntimeError("database is locked")
    monkeypatch.setattr(O, "owner_of", boom)
    r = _ask(env, "crash", "s1").json()
    assert not r["granted"] and r["wait"] and "could not be read" in r["reason"]


def test_a_users_key_limited_to_one_project_takes_only_its_sessions(env):
    from fastapi import Request
    env["svc"].config_store.save(lambda raw: [c.update(projects=["crash"]) for c in raw["clients"]
                                              if c["name"] == "son.tool"])
    c = env["c"]
    r = c.post("/v1/foundry/work/sessions", headers=C, json={
        "session_id": "sg-sess", "project_id": "sonsgame", "task_id": "t1", "run_id": "r1",
        "role": "implementer", "persona": "P"})
    assert r.status_code == 200, r.text

    async def ctx(request: Request):
        return {"project_id": client_auth.current().get("project_id")}
    env["app"].add_api_route("/v1/test-ctx2-v320", ctx, methods=["GET"])
    _users_on(env)
    r = c.get("/v1/test-ctx2-v320", headers={"Authorization": "Bearer " + SONKEY,
                                             "x-foundry-session": "sg-sess"}).json()
    assert r["project_id"] is None                     # his project, but not this key's
