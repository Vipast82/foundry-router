"""v0.181.403: a usage alarm of the router stops the sprints' Claude sessions (usage_hold.py)."""
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from foundry_coordinator import infra, selfheal, situation
from foundry_coordinator import states as S
from foundry_coordinator import usage_hold as UH
from foundry_coordinator.adapters.base import SessionState
from foundry_coordinator.adapters.foundry import FoundryDenied
from foundry_coordinator.adapters.scripted import ScriptedClient
from tests.coordinator.helpers import FakeFoundry, coordinator, make_repo, run_until, \
    write_ok, write_profile
from tests.coordinator.test_lead_manager import env as _lead_env  # noqa: F401
from tests.coordinator.test_scenarios_helpers import adm, env, helper_sids, units  # noqa: F401

lead_env = _lead_env
T1 = {"id": "T1", "title": "Make the thing", "spec": "Write src/a.txt containing OK.",
      "scope": ["src/a.txt"]}
WHY = "a usage alarm has stopped Claude for sprints"
# what the router answers a running session (Kilo keeps the body, or only the message)
REFUSED = '''APIError 429 {"error": {"message": "usage_hold: a usage alarm has stopped Claude",
"code": "usage_hold", "foundry_category": "budget", "reset_seconds": 120}}'''


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(UH, "AGAIN_S", 0)
    monkeypatch.setattr(UH, "LATER_S", 0)
    UH._KEPT.clear()
    yield
    UH._KEPT.clear()


class Router(FakeFoundry):
    held = True

    def usage_hold(self, persona, **kw):
        self.holds_asked = getattr(self, "holds_asked", []) + [persona]
        return {"hold": self.held, "reason": WHY if self.held else ""}


def P(fn):
    return SimpleNamespace(id="g", foundry=SimpleNamespace(usage_hold=fn))


def test_only_a_clear_yes_holds(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(UH.time, "monotonic", lambda: clock[0])
    asked = []

    def answer(v):
        def fn(persona):
            asked.append(persona)
            if isinstance(v, Exception):
                raise v
            return v
        return fn
    assert UH.why(P(answer({"hold": True, "reason": "x"})), "A") == "waiting: x"
    assert UH.why(P(answer({"hold": False})), "A") == "waiting: x" and len(asked) == 1   # kept
    clock[0] = 31
    assert UH.why(P(answer({"hold": False})), "A") == ""
    for bad in (None, {}, {"hold": "yes"}, OSError("down"), RuntimeError("HTTP 404 Not Found")):
        UH._KEPT.clear()
        assert UH.why(P(answer(bad)), "A") == ""
    n = len(asked)
    clock[0] += 600                                           # an older router is left alone
    UH.why(P(answer({"hold": True})), "A")
    assert len(asked) == n
    assert UH.why(SimpleNamespace(id="g", foundry=None), "A") == ""
    assert UH.why(P(answer({"hold": True})), "") == ""


def test_a_sprint_waits_with_the_reason_and_starts_by_itself(tmp_path, monkeypatch):
    monkeypatch.setattr(UH, "KEEP_S", 0)
    root, _ = make_repo(tmp_path, "game", [T1])
    ff = Router()
    pf = write_profile(tmp_path, "game", root)
    pf.write_text(pf.read_text().replace("[closeout]", '[closeout]\nmode = "session"\n'
                                                       'template = false'))
    c = coordinator(tmp_path, [pf],
                    {"game": write_ok("src/a.txt")}, foundry={"game": ff})
    c.approve("game", "T1", [], "victor")

    def task():
        return c.store.task("game", "T1")
    for _ in range(4):
        c.tick()
    t = task()
    assert t["state"] == S.READY and not t["session_id"] and t["attempt"] == 0
    assert t["next_action"] == "waiting: " + WHY
    assert c.store.locks() == [] and [b for b in ff.binds if b["role"] == "implementer"] == []
    ff.held = False                                          # over, or lifted with one click
    assert run_until(c, lambda: task()["state"] in (S.VERIFYING, S.REVIEWING))
    ff.held = True                                           # the review waits too
    assert run_until(c, lambda: task()["state"] == S.PAUSED)
    for _ in range(3):
        c.tick()
    t = task()
    assert t["state"] == S.PAUSED and t["resume_state"] == S.REVIEWING and ff.chats == []
    assert "usage alarm" in t["pause_reason"] and t["next_action"] == "waiting: " + WHY
    assert "Foundry-Kilo-Sonnet" in ff.holds_asked            # the reviewer's persona was asked
    ff.held = False
    assert run_until(c, lambda: task()["state"] in (S.APPROVED, S.CLOSING))
    ff.held = True                                           # and the close-out
    for _ in range(4):
        c.tick()
    t = task()
    assert t["state"] == S.PAUSED and t["resume_state"] == S.CLOSING
    assert not t["data"].get("closeout_session")
    assert [k["resource"].split(":")[0] for k in c.store.locks()] == ["workspace"]
    ff.held = False
    assert run_until(c, lambda: task()["state"] == S.COMPLETE)


@pytest.mark.parametrize("busy", [False, True])
def test_a_running_session_waits_between_two_calls_and_goes_on(tmp_path, monkeypatch, busy):
    """The router refuses its next call. The sprint is paused, with the session, its context and
    its files; once the stop is lifted the same session goes on and finishes. Twice."""
    monkeypatch.setattr(UH, "KEEP_S", 0)
    root, _ = make_repo(tmp_path, "game", [T1])
    ff = Router()
    ff.held = False
    prompts = []

    def agent(ctx):
        prompts.append((ctx["session_id"], ctx["prompt"]))
        if len(prompts) <= 2:                                # the alarm comes during its call
            ff.held = True
            return {"writes": {"src/a.txt": f"half {len(prompts)}"}, "error": REFUSED}
        return {"writes": {"src/a.txt": "OK"}, "commit": "T1: done"}

    class Client(ScriptedClient):
        def state(self, sid, **kw):
            s = super().state(sid, **kw)
            if busy and s.denial:                            # Kilo asks again and again
                return SessionState(status="busy", retry=True, error=s.error, denial=s.denial)
            return s
    pf = write_profile(tmp_path, "game", root)
    c = coordinator(tmp_path, [pf], {"game": Client(agent)}, foundry={"game": ff})
    c.approve("game", "T1", [], "victor")

    def task():
        return c.store.task("game", "T1")
    for n in (1, 2):
        assert run_until(c, lambda: task()["state"] == S.PAUSED)
        for _ in range(4):
            c.tick()
        t = task()
        assert t["state"] == S.PAUSED and len(prompts) == n   # it waits, nothing is sent
        assert t["resume_state"] == S.IMPLEMENTING and t["attempt"] == 1 and t["sessions"] == 1
        assert t["data"]["resume_session"] == prompts[0][0]
        assert (Path(root) / "src/a.txt").read_text() == f"half {n}"     # its work is kept
        assert situation.situation(t)["label"].startswith(
            "Waiting: a usage alarm has stopped Claude or ChatGPT")
        # it keeps the checkout with its files and its place in the line, and nothing else
        assert [r.split(":")[0] for r in c.store.holds("game", "T1")] == ["workspace"]
        p = c.projects["game"]
        c.store.x("UPDATE locks SET acquired_ts=1 WHERE task_id='T1'")
        assert selfheal.stale_locks(c, p) == [] and c.store.holds("game", "T1")
        assert c._main_sprint_in_flight(p, {"task_id": "T9", "state": S.READY}) == "T1"
        ff.held = False                                      # lifted, or over
        assert c.store.acquire(["writer:0"], "game", "T8") is None      # another writes just now
        c.tick()
        assert task()["state"] == S.PAUSED and len(prompts) == n
        with pytest.raises(ValueError, match="by itself"):
            c.resume("game", "T1")
        assert task()["data"]["resume_session"] == prompts[0][0]
        c.store.release("game", "T8", ["writer:0"])
        assert run_until(c, lambda: len(prompts) == n + 1)
    assert run_until(c, lambda: task()["state"] == S.COMPLETE)
    assert len({sid for sid, _ in prompts[:3]}) == 1          # one session did it all
    t = task()
    assert t["attempt"] == 1 and "usage_hold" not in t["data"]


def test_a_refused_review_is_asked_again_and_costs_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(UH, "KEEP_S", 0)
    root, _ = make_repo(tmp_path, "game", [T1])
    ff = Router()
    ff.held = False
    ff.deny = FoundryDenied("budget", "usage_hold", "usage_hold: stopped", 120)
    c = coordinator(tmp_path, [write_profile(tmp_path, "game", root)],
                    {"game": write_ok("src/a.txt")}, foundry={"game": ff})
    c.approve("game", "T1", [], "victor")

    def task():
        return c.store.task("game", "T1")
    assert run_until(c, lambda: task()["state"] == S.PAUSED)
    assert task()["resume_state"] == S.REVIEWING and "usage alarm" in task()["pause_reason"]
    ff.deny = None
    assert run_until(c, lambda: task()["state"] == S.COMPLETE)
    assert task()["attempt"] == 1


def test_a_router_that_does_not_answer_releases_nothing_for_a_day(monkeypatch):
    clock, said = [0.0], [{"hold": True, "reason": "x"}]
    monkeypatch.setattr(UH.time, "monotonic", lambda: clock[0])

    def ask(persona):
        if isinstance(said[0], Exception):
            raise said[0]
        return said[0]
    assert UH.why(P(ask), "A") == "waiting: x"
    said[0] = OSError("connection refused")
    for t in (60, 600, 86_000):
        clock[0] = t
        assert UH.why(P(ask), "A") == "waiting: x", t
    clock[0] = 86_500
    assert UH.why(P(ask), "A") == ""
    said[0] = {"hold": True, "reason": "y"}                  # back: its answer counts again
    clock[0] = 86_531
    assert UH.why(P(ask), "A") == "waiting: y"
    said[0] = {"hold": False}
    clock[0] = 86_590
    assert UH.why(P(ask), "A") == ""


def test_a_subagent_that_waits_stops_its_parent_too():
    kids = [{"id": "k1"}, {"id": "k2"}]
    states = {"k1": SessionState(status="idle"), "k2": SessionState(
        status="busy", retry=True, denial={"category": "budget", "code": "usage_hold"})}
    held = [True]
    c = SimpleNamespace(store=SimpleNamespace(session=lambda sid: {"persona": f"Model of {sid}"}))
    # its parent's own model is of the other provider and goes on: only the subagent's is stopped
    project = SimpleNamespace(
        id="g", foundry=SimpleNamespace(usage_hold=lambda p: {
            "hold": held[0] and p in ("", "Model of k2"), "reason": "x"}),
        client=SimpleNamespace(children=lambda sid, directory: kids,
                               state=lambda sid, directory, since_ts: states[sid]))
    assert UH.why(project, "Parent") == ""
    d = UH.child_refused(c, project, "s", "")
    assert UH.refused(d) and d["persona"] == "Model of k2" and UH.why(project, d["persona"])
    states["k2"] = SessionState(status="busy")
    assert not UH.child_refused(c, project, "s", "")
    # one that ended with it in an earlier stop is no reason to end its parent's call now
    states["k2"] = SessionState(status="idle", denial={"category": "budget", "code": "usage_hold"})
    assert not UH.child_refused(c, project, "s", "")
    UH._KEPT.clear()
    held[0] = False
    project.client = None                                    # nobody is asked without an alarm
    assert not UH.child_refused(c, project, "s", "")


def test_a_running_helper_waits_and_its_time_stands_still(env):  # noqa: F811
    c, ff = env["c"], env["ff"]
    ff.answer = lambda persona: adm("admit", "ok")
    c.tick()
    [sid] = helper_sids(env)[:1]
    env["fake"].retry[sid] = "usage_hold: a usage alarm has stopped Claude for sprints"
    u = next(x for x in units(c).values() if x["session_id"] == sid)
    for _ in range(12):                                      # far longer than its own limit
        env["clock"][0] += 600
        c.tick()
    x = next(x for x in units(c).values() if x["unit_id"] == u["unit_id"])
    assert (x["status"], x["session_id"], x["reason_code"]) == ("running", sid, "usage_hold")
    assert c.clock() - x["updated_ts"] < 60


def test_what_a_check_waited_costs_no_minutes():
    rows = [{"to_state": "VERIFYING", "ts": 1000.0}, {"to_state": "PAUSED", "ts": 8200.0}]
    c = SimpleNamespace(store=SimpleNamespace(history=lambda p, t: rows))
    t = {"project_id": "game", "task_id": "T1", "started_ts": 0, "data": {}}
    assert infra.active_seconds(c, t, 99_999.0) == 7200       # paused time never counted
    t["data"] = {"usage_held_s": 7000}
    assert infra.active_seconds(c, t, 99_999.0) == 200


def test_a_waiting_lead_case_is_neither_stuck_nor_out_of_time(lead_env, monkeypatch):  # noqa: F811
    """Hours of waiting before its session starts, then between two calls of the session."""
    from tests.coordinator import test_lead_manager as TL
    monkeypatch.setattr(UH, "KEEP_S", 0)
    e = lead_env
    c, project, lm = e["c"], e["P"], e["lm"]
    held, now = [True], [c.clock() - 12 * 3600 - 60]
    monkeypatch.setattr(c, "clock", lambda: now[0])
    monkeypatch.setattr(lm, "clock", lambda: now[0])
    e["ff"].usage_hold = lambda persona: {"hold": held[0], "reason": WHY}
    monkeypatch.setattr(c, "_lead_any", lambda: lm)
    case = TL.open_case(e)
    left = case["deadline_ts"] - now[0]

    def wait(hours):
        nonlocal case
        for _ in range(int(hours * 60)):
            now[0] += 60
            case = lm.step(project, TL.task(e), case)
            assert selfheal.stuck_cases(c, project) == []
    wait(6)
    assert case["state"] == "DIAGNOSING" and e["fake"].prompts == []
    assert case["validation"]["lead_waiting"] == "waiting: " + WHY
    assert case["deadline_ts"] - now[0] > left - 120
    held[0] = False
    real = project.client.state
    refused = SessionState(status="busy", retry=True, error="usage_hold: x",
                           denial={"category": "budget", "code": "usage_hold"})
    monkeypatch.setattr(project.client, "state", lambda sid, **kw: refused)
    e["replies"].append(TL.reply(TL.report()))
    wait(6)
    assert case["state"] == "DIAGNOSING" and len(TL.lead_prompts(e)) == 1
    assert "usage alarm" in case["validation"]["lead_waiting"]
    monkeypatch.setattr(project.client, "state", real)
    monkeypatch.setattr(lm, "clock", time.time)
    case = TL.drive(e, case, lambda x: x["state"] != "DIAGNOSING")
    assert case["state"] != "NEEDS_VICTOR" and len(TL.lead_prompts(e)) == 1   # one call did it


def test_the_lead_waits_before_it_takes_a_lock():
    from foundry_coordinator import lead
    lm = object.__new__(lead.LeadManager)
    lm._action = lambda key: None
    lm._ws_locks = lambda P: pytest.fail("a waiting Lead took the workspace")
    project = SimpleNamespace(id="g", client=None,
                              foundry=SimpleNamespace(usage_hold=lambda p: {"hold": True,
                                                                            "reason": WHY}))
    r = lm._session_call(project, {"task_id": "T1"}, {}, "k", "lead", directory="", persona="Lead",
                         agent="", permissions=[], title="", text_fn=None, timeout_s=1,
                         diagnosis=True)
    assert r == {"status": "pending", "waiting": "waiting: " + WHY}


def test_the_lead_waits_behind_a_sprint_that_the_stop_paused():
    """Its case's time stands still too: the checkout is not free before Claude goes on."""
    from foundry_coordinator import lead
    lm, waits = object.__new__(lead.LeadManager), []
    lm._action = lambda key: None
    lm._ws_locks = lambda P: ["workspace:g"]
    lm._usage_waits = lambda case: waits.append(case)
    other = {"state": S.PAUSED, "data": {"usage_hold": "A"}}
    lm.store = SimpleNamespace(
        acquire=lambda locks, p, t: {"project_id": "g", "task_id": "T1"}, task=lambda p, t: other)
    project = SimpleNamespace(id="g", client=None,
                              foundry=SimpleNamespace(usage_hold=lambda p: {"hold": False}))

    def ask():
        return lm._session_call(project, {"task_id": "T2"}, {"case_id": "c"}, "k", "lead",
                                directory="", persona="Lead", agent="", permissions=[], title="",
                                text_fn=None, timeout_s=1, diagnosis=True)
    assert "held by g/T1" in ask()["waiting"] and len(waits) == 1
    other["data"] = {}
    ask()
    assert len(waits) == 1


def test_a_held_review_or_helper_does_not_go_to_another_backend(env):  # noqa: F811
    c, ff = env["c"], env["ff"]
    held = {**adm("defer", WHY), "usage_hold": True}
    ff.answer = lambda persona: held
    c.tick()
    u = units(c)
    assert {x["status"] for x in u.values()} == {"deferred"} and helper_sids(env) == []
    assert all(WHY in x["reason"] for x in u.values())
    assert len(set(ff.asked)) == 1                            # nobody else was asked


@pytest.mark.parametrize("asked_first", [True, False])
def test_a_waiting_review_of_the_lead_costs_no_call_and_no_try(lead_env, asked_first):  # noqa: F811
    from foundry_coordinator import lead as LM
    from tests.coordinator import test_lead_manager as TL
    L, asked = lead_env["lm"], []

    def chat(persona, messages, **kw):
        asked.append(persona)
        raise FoundryDenied("budget", "usage_hold", "usage_hold: stopped", 120)
    held = [asked_first]
    project = SimpleNamespace(id="g", foundry=SimpleNamespace(
        chat=chat, usage_hold=lambda p: {"hold": held[0], "reason": "x"}))
    case = TL.open_case(lead_env)
    j = LM._JournaledFoundry(L, project, case, "repair:x:review", {"max_quota_calls": 9})
    before = L.case(case["case_id"])["counters"].get("quota_calls", 0)
    for _ in range(4):
        with pytest.raises(LM._UsageWaits):
            j.chat("Reviewer", [])
    assert len(asked) == (0 if asked_first else 4)
    assert L._action("repair:x:review") is None
    assert L.case(case["case_id"])["counters"].get("quota_calls", 0) == before


def test_a_session_whose_server_is_away_when_the_stop_ends_is_not_given_up(tmp_path, monkeypatch):
    from foundry_coordinator.adapters.oc1 import AgentServerError
    monkeypatch.setattr(UH, "KEEP_S", 0)
    root, _ = make_repo(tmp_path, "game", [T1])
    ff = Router()
    ff.held = False
    prompts, away = [], [False]

    def agent(ctx):
        prompts.append(ctx["session_id"])
        if len(prompts) == 1:
            ff.held = True
            return {"writes": {"src/a.txt": "half"}, "error": REFUSED}
        return {"writes": {"src/a.txt": "OK"}, "commit": "T1: done"}

    class Client(ScriptedClient):
        def state(self, sid, **kw):
            if away[0]:
                raise AgentServerError("connection refused")
            return super().state(sid, **kw)
    c = coordinator(tmp_path, [write_profile(tmp_path, "game", root)], {"game": Client(agent)},
                    foundry={"game": ff})
    c.approve("game", "T1", [], "victor")
    assert run_until(c, lambda: c.store.task("game", "T1")["state"] == S.PAUSED)
    ff.held, away[0] = False, True                           # the agent server restarts just now
    for _ in range(3):
        c.tick()
    t = c.store.task("game", "T1")
    assert t["state"] == S.PAUSED and t["data"]["resume_session"] == prompts[0]
    away[0] = False
    assert run_until(c, lambda: c.store.task("game", "T1")["state"] == S.COMPLETE)
    assert prompts[:2] == [prompts[0]] * 2 and c.store.task("game", "T1")["attempt"] == 1


def test_a_helper_whose_client_gave_up_asking_is_asked_again_later(env, monkeypatch):  # noqa: F811
    c, ff = env["c"], env["ff"]
    ff.answer = lambda persona: adm("admit", "ok")
    c.tick()
    [sid] = helper_sids(env)[:1]
    p = c.projects[units(c)[next(iter(units(c)))]["project_id"]]
    real = p.client.state
    monkeypatch.setattr(p.client, "state", lambda s, **kw: SessionState(
        status="error", error="usage_hold", denial={
            "category": "budget", "code": "usage_hold", "retry_after": 1800})
        if s == sid else real(s, **kw))
    env["clock"][0] += 60
    c.tick()
    x = next(x for x in units(c).values() if x["session_id"] in (sid, "", None)
             and x["status"] == "deferred")
    assert "usage_hold" in x["reason"] and x["next_eligible"] > c.clock()


def test_a_coordinator_from_before_reads_the_same_words():
    """v0.181.402's own reader, with the message alone, as an agent server hands it on while it
    asks again: a budget refusal that names its time, so its session is kept."""
    from foundry_router.usage_stop import WHY as REASONS, held
    for p in ("claude", "gpt"):
        for why in REASONS.values():
            text = held(why, p)[:300]
            assert "budget_denied" in text and "reset_seconds 1800" in text, text
