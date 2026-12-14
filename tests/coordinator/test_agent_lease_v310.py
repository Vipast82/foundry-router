"""v0.181.310: the coordinator asks the router for an agent before an implementer session starts
(agent_lease.py; Roblox game factory plan 8.3). A wait leaves the sprint where it is; a router
without the lease API (older than v0.181.309) or one that cannot be reached changes nothing."""

import inspect
from types import SimpleNamespace

import pytest

from foundry_coordinator import agent_lease as AL
from foundry_coordinator.adapters.foundry import FoundryError
from foundry_coordinator.store import Store


class Router:
    def __init__(self, answer=None, error=None):
        self.answer, self.error = answer, error
        self.asked, self.renewed, self.released = [], [], []

    def agent_lease(self, project, role, persona, session):
        self.asked.append((project, role, persona, session))
        if self.error:
            raise FoundryError(self.error)
        return self.answer

    def agent_lease_renew(self, lid):
        if self.error:
            raise FoundryError(self.error)
        self.renewed.append(lid)
        return {"ok": True}

    def agent_lease_release(self, lid):
        self.released.append(lid)
        return {"ok": True}


@pytest.fixture()
def eng(tmp_path):
    AL._NO_ROUTER.clear()
    AL._LAST_TICK.clear()
    store = Store(str(tmp_path / "c.sqlite"))
    store.approve("crash", "T1", [], "test")
    return SimpleNamespace(store=store)


def _P(router):
    return SimpleNamespace(id="crash", foundry=router)


def test_granted_keeps_the_lease_and_binds_it(eng):
    r = Router({"granted": True, "enforced": True, "lease_id": "L1", "group": "claude"})
    assert AL.ask(eng, _P(r), "T1", "run1", "implementer", "Foundry-Implementer") == "L1"
    assert r.asked == [("crash", "implementer", "Foundry-Implementer", "T1:run1")]
    lease = eng.store.task("crash", "T1")["data"][AL.KEY]
    assert lease["id"] == "L1" and lease["run_id"] == "run1" and lease["group"] == "claude"
    assert AL.bind_meta(eng, _P(r), "T1", "run1", "implementer") == {AL.KEY: "L1"}
    assert AL.bind_meta(eng, _P(r), "T1", "run1", "reviewer") == {}


def test_wait_raises_and_keeps_nothing(eng):
    r = Router({"granted": False, "wait": True, "reason": "crash has no free agent (claude: 1 of 1)"})
    with pytest.raises(AL.AgentWait) as e:
        AL.ask(eng, _P(r), "T1", "run1", "implementer", "P")
    assert str(e.value) == "waiting for an agent: crash has no free agent (claude: 1 of 1)"
    assert AL.KEY not in eng.store.task("crash", "T1")["data"]


def test_only_implementers_ask_and_old_or_absent_routers_change_nothing(eng):
    r = Router({"granted": True, "lease_id": "L1"})
    assert AL.ask(eng, _P(r), "T1", "run1", "reviewer", "P") == "" and r.asked == []
    assert AL.ask(eng, _P(None), "T1", "run1", "implementer", "P") == ""
    assert AL.ask(eng, _P(SimpleNamespace()), "T1", "run1", "implementer", "P") == ""
    old = Router(error="POST /v1/foundry/agents/lease: HTTP 404  Not Found")
    assert AL.ask(eng, _P(old), "T1", "run1", "implementer", "P") == ""
    assert AL.ask(eng, _P(old), "T1", "run2", "implementer", "P") == ""
    assert len(old.asked) == 1                       # not asked again for a while
    AL._NO_ROUTER.clear()
    down = Router(error="POST /v1/foundry/agents/lease: timed out")
    assert AL.ask(eng, _P(down), "T1", "run1", "implementer", "P") == ""
    assert [e for e in eng.store.events("crash") if e["kind"] == "agent_lease_unread"]


def test_tick_renews_a_running_session_and_frees_an_ended_one(eng, monkeypatch):
    r = Router({"granted": True, "lease_id": "L1"})
    AL.ask(eng, _P(r), "T1", "run1", "implementer", "P")
    eng.store.add_session("kilo-1", "crash", "T1", "run1", "implementer", "implement", 1, "k", "P")
    eng.store.update_task("crash", "T1", session_id="kilo-1", state="IMPLEMENTING")
    lease = eng.store.task("crash", "T1")["data"][AL.KEY]
    eng.store.merge_data("crash", "T1", **{AL.KEY: {**lease, "renewed": 0}})
    AL.tick(eng, _P(r))
    assert r.renewed == ["L1"]
    AL._LAST_TICK.clear()
    eng.store.update_session("kilo-1", status="ended", ended_ts=1.0)
    AL.tick(eng, _P(r))
    assert r.released == ["L1"] and AL.KEY not in eng.store.task("crash", "T1")["data"]


def test_a_lease_the_router_ended_is_dropped(eng):
    r = Router({"granted": True, "lease_id": "L1"})
    AL.ask(eng, _P(r), "T1", "run1", "implementer", "P")
    eng.store.add_session("kilo-1", "crash", "T1", "run1", "implementer", "implement", 1, "k", "P")
    eng.store.update_task("crash", "T1", session_id="kilo-1", state="IMPLEMENTING")
    lease = eng.store.task("crash", "T1")["data"][AL.KEY]
    eng.store.merge_data("crash", "T1", **{AL.KEY: {**lease, "renewed": 0}})
    r.error = "POST /v1/foundry/agents/lease/L1/renew: HTTP 409 ended the lease ended"
    AL.tick(eng, _P(r))
    assert AL.KEY not in eng.store.task("crash", "T1")["data"]
    # a stalled tick: the running session asks again with the same key and is counted again
    r.error = None
    AL._NO_ROUTER.clear()              # the failed re-ask above marked the router unreachable
    r.answer = {"granted": True, "lease_id": "L2"}
    eng.store.merge_data("crash", "T1", **{AL.KEY: {**lease, "renewed": 0}})
    AL._LAST_TICK.clear()
    calls = []
    real = r.agent_lease_renew
    def renew_once(lid):
        if not calls:
            calls.append(lid)
            raise FoundryError("POST .../renew: HTTP 409 ended")
        return real(lid)
    r.agent_lease_renew = renew_once
    AL.tick(eng, _P(r))
    assert eng.store.task("crash", "T1")["data"][AL.KEY]["id"] == "L2"
    assert r.asked[-1][3] == "T1:run1"


def test_a_paused_sprint_gives_its_agent_back_and_a_ready_one_keeps_it(eng):
    r = Router({"granted": True, "lease_id": "L1"})
    AL.ask(eng, _P(r), "T1", "a1", "implementer", "P")
    eng.store.update_task("crash", "T1", state="READY")
    lease = eng.store.task("crash", "T1")["data"][AL.KEY]
    eng.store.merge_data("crash", "T1", **{AL.KEY: {**lease, "renewed": 0}})
    AL.tick(eng, _P(r))
    assert r.renewed == [] and r.released == []      # a start try asks again itself
    AL._LAST_TICK.clear()
    eng.store.add_session("kilo-1", "crash", "T1", "r1", "implementer", "implement", 1, "k", "P")
    eng.store.update_task("crash", "T1", state="PAUSED", session_id="kilo-1")
    AL.tick(eng, _P(r))
    assert r.released == ["L1"] and AL.KEY not in eng.store.task("crash", "T1")["data"]


def test_a_new_key_frees_the_old_lease_first(eng):
    r = Router({"granted": True, "lease_id": "L1"})
    AL.ask(eng, _P(r), "T1", "a1", "implementer", "P")
    r.answer = {"granted": True, "lease_id": "L2"}
    AL.ask(eng, _P(r), "T1", "a1-close0", "implementer", "P")
    assert r.released == ["L1"]
    assert eng.store.task("crash", "T1")["data"][AL.KEY]["id"] == "L2"
    # the same key again: the same lease, nothing freed
    AL.ask(eng, _P(r), "T1", "a1-close0", "implementer", "P")
    assert r.released == ["L1"]


def test_the_engine_asks_before_any_lock_and_keeps_the_lease_over_the_transition():
    from foundry_coordinator import engine as E
    impl = inspect.getsource(E.Coordinator._start_implementation)
    early = impl.index('agent_lease.ask(self, P, tid, f"a{attempt}"')
    assert early < impl.index("self._acquire(P, t, self._workspace_locks(P)")
    assert 'lease_key=f"a{attempt}"' in impl
    assert impl.index("data[_LEASE] = _held") < impl.index("self.store.transition(pid, tid, S.IMPLEMENTING")
    src = inspect.getsource(E.Coordinator._start_session)
    ask = src.index("AL.ask(self, P, tid, lease_key or run_id, role")
    assert ask < src.index("self.store.op_begin(key")
    assert ask < src.index("P.client.start_session(")
    bind = inspect.getsource(E.Coordinator._bind)
    assert "AL.bind_meta(self, P, tid, run_id, role)" in bind
    assert '**({"meta": lease_meta} if lease_meta else {})' in bind
    assert "agent_lease\", fromlist=[\"tick\"]).tick(self, P)" in inspect.getsource(E)


def test_the_adapter_paths():
    from foundry_coordinator.adapters.foundry import FoundryClient
    calls = []
    c = object.__new__(FoundryClient)
    c._req = lambda m, p, body=None, **kw: (calls.append((m, p, body)) or ({"ok": True}, {}))
    c.agent_lease("crash", "implementer", "P", "T1:r1")
    c.agent_lease_renew("a/b")
    c.agent_lease_release("L1")
    assert calls == [
        ("POST", "/v1/foundry/agents/lease",
         {"project": "crash", "role": "implementer", "persona": "P", "session": "T1:r1"}),
        ("POST", "/v1/foundry/agents/lease/a%2Fb/renew", {}),
        ("POST", "/v1/foundry/agents/lease/L1/release", {})]
