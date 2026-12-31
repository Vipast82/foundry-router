"""v0.181.310: what holds a session to its project's agent assignments (agent_guard.py): the
lease tied to the work session, the budget-rule backstop and the closed backends (D20). Nothing
acts while agent_leases.enforce is off."""

from types import SimpleNamespace

import pytest

from foundry_router import agent_guard as AG
from foundry_router import user_access as UA
from foundry_router import agent_leases as AL
from foundry_router.config import AgentLeasesConfig


KEY = "coord-test-key-agent-leases"


@pytest.fixture()
def client(client, app):
    """The conftest client with a coordinator key (the orchestration scope /v1/foundry needs)."""
    # in the saved config: a settings save reloads the config from it
    def put(raw):
        raw["clients"] = list(raw.get("clients") or []) + [
            {"name": "coord", "key": KEY, "scopes": ["inference", "orchestration"]}]
    app.state.services.config_store.save(put)
    client.headers.update({"Authorization": f"Bearer {KEY}"})
    return client

GROUPS = [{"name": "claude", "backends": ["meridian"]}, {"name": "local", "backends": ["strata"]}]


def _app_cfg(**kw):
    return SimpleNamespace(agent_leases=AgentLeasesConfig.model_validate(kw))


def test_nothing_acts_while_enforce_is_off():
    cfg = _app_cfg(groups=GROUPS, assignments=[{"project": "crash", "group": "claude"}])
    assert AG.backstop_rules(cfg) == []
    assert AG.closed_backends(cfg, "crash") == set()


def test_the_backstop_rules():
    cfg = _app_cfg(enforce=True, groups=GROUPS, assignments=[
        {"project": "crash", "group": "claude", "count": 3},
        {"project": "crash", "group": "local", "count": 0}])
    rules = AG.backstop_rules(cfg)
    assert [r.name for r in rules] == ["agents:crash:claude"]
    r = rules[0]
    assert r.match == {"project": "crash", "role": "implementer", "backend": ["meridian"]}
    assert r.max_active == 3 and r.active_by == "session" and r.mode == "enforce"


def test_closed_backends():
    cfg = _app_cfg(enforce=True, groups=GROUPS + [{"name": "both", "backends": ["meridian", "strata"]}],
                   assignments=[{"project": "crash", "group": "local", "count": 1},
                                {"project": "au", "group": "claude", "count": 0}])
    assert AG.closed_backends(cfg, "crash") == {"meridian"}
    # a project with no row with a count: every grouped backend is closed
    assert AG.closed_backends(cfg, "au") == {"meridian", "strata"}
    # a session with no project (chat, other clients) is never closed
    assert AG.closed_backends(cfg, "") == set()


def test_the_ledger_checks_the_backstop_after_install(app):
    svc = app.state.services
    AG.install(svc)
    try:
        def put(raw):
            raw["agent_leases"] = {"enforce": True, "groups": GROUPS, "assignments": [
                {"project": "crash", "group": "claude", "count": 1}]}
        svc.config_store.save(put)
        names = [r.name for r in svc.ledger.rules()]
        assert "agents:crash:claude" in names
        svc.config_store.save(lambda raw: raw.pop("agent_leases", None))
        assert not [r for r in svc.ledger.rules() if r.name.startswith("agents:")]
    finally:
        svc.ledger.extra_rules = None


def test_the_lease_is_tied_to_its_session_and_freed_when_it_ends(app, client, monkeypatch):
    svc = app.state.services
    monkeypatch.setattr(AL, "_routes", lambda svc, persona: [("meridian", "sonnet")])
    real_get = svc.personas.get
    monkeypatch.setattr(svc.personas, "get", lambda n: real_get(n) or {"enabled": True})
    lease = client.post("/v1/foundry/agents/lease", json={
        "project": "crash", "persona": "P", "session": "t1:r1"}).json()
    r = client.post("/v1/foundry/work/sessions", json={
        "session_id": "kilo-1", "project_id": "crash", "task_id": "t1", "run_id": "r1",
        "role": "implementer", "persona": "P", "meta": {"agent_lease": lease["lease_id"]}})
    assert r.status_code == 200, r.text
    row = svc.db.query_one("SELECT work_session, released_ts FROM agent_leases WHERE id=?",
                           (lease["lease_id"],))
    assert row["work_session"] == "kilo-1" and row["released_ts"] is None
    assert client.post("/v1/foundry/work/sessions/kilo-1/end", json={"outcome": "done"}).json()["ok"]
    row = svc.db.query_one("SELECT released_ts FROM agent_leases WHERE id=?", (lease["lease_id"],))
    assert row["released_ts"] is not None
    # a session of another project cannot take that lease over
    other = client.post("/v1/foundry/agents/lease", json={
        "project": "crash", "persona": "P", "session": "t2:r1"}).json()
    client.post("/v1/foundry/work/sessions", json={
        "session_id": "kilo-2", "project_id": "au", "task_id": "t2", "run_id": "r1",
        "role": "implementer", "persona": "P", "meta": {"agent_lease": other["lease_id"]}})
    row = svc.db.query_one("SELECT work_session FROM agent_leases WHERE id=?", (other["lease_id"],))
    assert row["work_session"] is None
    # ending a session no lease is tied to is harmless
    assert client.post("/v1/foundry/work/sessions/kilo-2/end", json={}).json()["ok"]


def _state(name, models, priority=0):
    from foundry_router.config import BackendConfig
    return SimpleNamespace(config=BackendConfig(name=name, priority=priority, type="anthropic-compatible",
                                                url="http://192.0.2.1"),
                           models=list(models), healthy=True, cooldown_until=0, ever_checked=True)


class _Shut:
    """What user_access.gate says when these connections are closed to the call."""
    held = False

    def __init__(self, *names):
        self.names = set(names)

    def shut(self, model=""):
        return set(self.names)

    def why(self, b, model=""):
        return "closed" if b.name in self.names else ""


def test_the_pool_leaves_closed_backends_out(monkeypatch):
    from foundry_router.pool.internal import InternalPool
    pool = object.__new__(InternalPool)
    pool.cfg = SimpleNamespace(paid_may_take_over=True)
    pool.backends = {"meridian": _state("meridian", ["sonnet"], 2),
                     "cliproxy": _state("cliproxy", ["sonnet"], 1)}
    assert [s.config.name for s in pool._candidates("sonnet")] == ["meridian", "cliproxy"]
    monkeypatch.setattr(AG, "closed_now", lambda m="": {"meridian"})
    assert [s.config.name for s in pool._candidates("sonnet")] == ["cliproxy"]


def test_a_strict_chain_skips_models_only_closed_backends_serve(monkeypatch):
    from foundry_router.facade import ollama_api as O
    from foundry_router.pool.internal import InternalPool
    pool = object.__new__(InternalPool)
    pool.cfg = SimpleNamespace(paid_may_take_over=True)
    pool.backends = {"meridian": _state("meridian", ["sonnet"]),
                     "strata": _state("strata", ["qwen"])}
    svc = SimpleNamespace(pool=pool, registry=SimpleNamespace(get=lambda m: {}))
    monkeypatch.setattr("foundry_router.lanes.all_models", lambda p: ["sonnet", "qwen"])
    persona = {"model_allowlist": '["sonnet", "qwen"]', "pinned_models": '["sonnet", "qwen"]'}
    assert O.strict_candidates(svc, persona) == ["sonnet", "qwen"]
    monkeypatch.setattr(UA, "gate", lambda: _Shut("meridian"))
    assert O.strict_candidates(svc, persona) == ["qwen"]
    assert O.strict_candidates(svc, {**persona, "backend": "meridian"}) == []
    monkeypatch.setattr(AG, "current_project", lambda: "crash")
    assert AG.refusal("Foundry-Implementer") == (
        "no assigned backend can serve Foundry-Implementer for crash (Access → Agent assignments)")


def test_the_strict_route_refuses_with_the_plain_reason():
    import inspect
    from foundry_router.facade import ollama_api as O
    src = inspect.getsource(O)
    assert '"agent_backend_closed", why' in src and "_closed_refusal(" in src


def test_closed_now_is_empty_without_install_or_enforce(monkeypatch):
    monkeypatch.setattr(AG, "_SVC", None)
    assert AG.closed_now() == set()
    monkeypatch.setattr(AG, "_SVC", SimpleNamespace(config_store=SimpleNamespace(
        config=_app_cfg(groups=GROUPS))))
    monkeypatch.setattr(AG, "current_project", lambda: "crash")
    assert AG.closed_now() == set()


def test_an_ended_or_other_group_session_holds_no_backstop_place(app, monkeypatch):
    from foundry_router import orchestration as OR
    svc = app.state.services
    AL.ensure(svc.db)
    now = 1.0
    svc.db.execute("INSERT INTO agent_leases (id, project, role, session, grp, enforced, "
                   "granted_ts, renewed_ts, expires_ts) VALUES ('LC','crash','implementer',"
                   "'t1','claude',1,?,?,?)", (now, now, now + 9e9))
    reg = SimpleNamespace(lookup=lambda k: {
        "live-claude": {"meta": '{"agent_lease": "LC"}'},
        "live-plain": {"meta": "{}"}}.get(k))
    monkeypatch.setattr(OR, "_REGISTRY", reg)
    claude = SimpleNamespace(name="agents:crash:claude")
    gpt = SimpleNamespace(name="agents:crash:gpt")
    assert AG.counts(svc.db, claude, "live-claude") is True
    assert AG.counts(svc.db, gpt, "live-claude") is False      # fell back: not a gpt place
    assert AG.counts(svc.db, gpt, "live-plain") is True        # no lease: counted
    assert AG.counts(svc.db, claude, "ended") is False         # binding gone: lease freed
    assert AG.counts(svc.db, SimpleNamespace(name="my-rule"), "ended") is True


def test_the_ledger_uses_the_filter_and_the_usage_view_lists_derived_rules(app):
    import inspect
    from foundry_router import budget
    svc = app.state.services
    svc.ledger.active_filter = lambda rule, key: False
    try:
        assert svc.ledger._counts(SimpleNamespace(name="x"), "k") is False
    finally:
        svc.ledger.active_filter = None
    assert svc.ledger._counts(SimpleNamespace(name="x"), "k") is True
    assert "for rule in (ledger.rules(cfg) if cfg else [])" in inspect.getsource(budget)


def test_the_refusal_code_has_a_category():
    from foundry_router.errors import denial_category
    assert denial_category("agent_backend_closed") == "route"
    from foundry_coordinator.adapters import denial
    import inspect
    assert '("agent_backend_closed", "route")' in inspect.getsource(denial)


def test_a_chain_whose_open_backend_is_only_down_is_not_called_closed(monkeypatch):
    from foundry_router.facade import ollama_api as O
    from foundry_router.pool.internal import InternalPool
    pool = object.__new__(InternalPool)
    down = _state("strata", ["qwen"])
    down.healthy, down.cooldown_until = False, 9e18
    pool.backends = {"meridian": _state("meridian", ["sonnet"]), "strata": down}
    svc = SimpleNamespace(pool=pool, registry=SimpleNamespace(get=lambda m: {}))
    monkeypatch.setattr("foundry_router.lanes.all_models", lambda p: ["sonnet", "qwen"])
    monkeypatch.setattr(UA, "gate", lambda: _Shut("meridian"))
    persona = {"model_allowlist": '["sonnet", "qwen"]'}
    # qwen stays in the chain (its open backend is down, as without the assignments)
    assert O.strict_candidates(svc, persona) == ["qwen"]
    assert O.strict_candidates(svc, persona, ignore_closed=True) == ["sonnet", "qwen"]
