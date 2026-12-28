"""v0.181.391: what a new release does by itself to sprints stopped under the old one (the
Lead's one retry of a coordinator-class case, the end of a crash guard's hold) has a switch,
`retry_after_upgrade`, and waits while the project is paused."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest

from foundry_coordinator import automation, board, crashguard, selfheal
from foundry_coordinator import states as S
from foundry_coordinator.lead import OPEN_STATES, upgrade_acts, upgrade_held_back
from foundry_coordinator.situation import HUMAN, situation
from tests.coordinator.test_budget_policy import game, task
from tests.coordinator.test_crashguard import leftover
from tests.coordinator.test_lead_manager import env, open_case      # noqa: F401  (env: a fixture)
from tests.coordinator.test_lead_manager import task as lead_task
from tests.coordinator.test_lead_retry_after_upgrade import BLOCKED, _lead, case


def _P(**auto):
    return SimpleNamespace(id="au", profile=SimpleNamespace(raw={"automation": dict(auto)}))


@pytest.fixture(autouse=True)
def _fresh_settings():
    automation._CACHE.clear()
    yield
    automation._CACHE.clear()


def test_the_leads_retry_waits_while_the_project_is_paused():
    lm, seen = _lead()
    paused = [True]
    lm.c.store = SimpleNamespace(project=lambda pid: {"paused": paused[0]})
    assert lm.retry_after_upgrade(_P(), BLOCKED, case(), started=200.0) is False
    assert seen == {"cancel": [], "unblock": [], "events": [], "acts": []}        # nothing was used up
    paused[0] = False
    assert lm.retry_after_upgrade(_P(), BLOCKED, case(), started=200.0) is True
    assert seen["cancel"] == ["rc1"] and seen["unblock"] == [("T1", False)]


def test_the_leads_retry_has_a_switch():
    lm, seen = _lead()
    lm.c.store = SimpleNamespace(project=lambda pid: {"paused": False})
    assert lm.retry_after_upgrade(_P(retry_after_upgrade=False), BLOCKED, case(), started=200.0) is False
    assert seen["cancel"] == [] and seen["unblock"] == []
    automation._CACHE.clear()
    assert lm.retry_after_upgrade(_P(retry_after_upgrade=True), BLOCKED, case(), started=200.0) is True


def test_a_pause_that_cannot_be_read_counts_as_a_pause_and_a_setting_as_on():
    def locked(pid):
        raise OSError("database is locked")
    c = SimpleNamespace(store=SimpleNamespace(project=locked))
    assert upgrade_held_back(c, _P()) == "unread" and upgrade_acts(c, _P()) is False
    assert upgrade_acts(SimpleNamespace(), _P()) is False                         # no store at all
    ok = SimpleNamespace(store=SimpleNamespace(project=lambda pid: None))
    assert upgrade_acts(ok, _P()) is True                                         # a project with no row
    assert upgrade_acts(ok, SimpleNamespace(id="au")) is True                     # no profile: the default
    assert upgrade_held_back(ok, _P(retry_after_upgrade=False)) == "off"
    paused = SimpleNamespace(store=SimpleNamespace(project=lambda pid: {"paused": 1}))
    assert upgrade_held_back(paused, _P()) == "paused"
    assert upgrade_held_back(paused, _P(retry_after_upgrade=False)) == "off"      # the switch first


# ---- the Lead's retry through the engine's own tick, with a real Lead and its tables

def _old_coordinator_case(e, **fields):
    """An open coordinator-class case of T1 from before the release that runs now."""
    c, lm = e["c"], e["lm"]
    cid = open_case(e)["case_id"]
    lm._save(cid, classification="coordinator", **fields)
    c.store.merge_data("game", "T1", recovery_case=cid)
    c.store.set_meta(selfheal.VERSIONS_META, json.dumps(
        {"0.0.1": 1.0, selfheal._running_version(): time.time() + 3600}))
    return cid


def _retried(e, cid) -> bool:
    return any(a["kind"] == "retry_after_upgrade" for a in e["lm"].actions(cid))


def test_a_tick_retries_the_sprint_once_on_the_new_release(env):
    cid = _old_coordinator_case(env)
    env["c"].tick()
    assert _retried(env, cid) and env["lm"].case(cid)["state"] not in OPEN_STATES
    assert lead_task(env)["state"] != "BLOCKED"


def test_with_the_switch_off_a_tick_leaves_the_case_on_its_usual_route(env):
    cid = _old_coordinator_case(env)
    automation.set_live(env["P"], "retry_after_upgrade", False)
    env["c"].tick()
    assert not _retried(env, cid) and env["lm"].case(cid)["state"] in OPEN_STATES
    assert lead_task(env)["state"] == "BLOCKED"


def test_a_pause_that_outlasted_the_cases_time_does_not_use_the_retry_up(env):
    """No step runs in a paused project while the case's time limit goes on counting: when
    the project goes on, the retry comes before the limit's escalation."""
    c = env["c"]
    cid = _old_coordinator_case(env, deadline_ts=time.time() - 1)
    c.store.set_project_paused("game", True, "operator")
    before = env["lm"].case(cid)["state"]
    c.tick()
    assert not _retried(env, cid) and env["lm"].case(cid)["state"] == before
    assert lead_task(env)["state"] == "BLOCKED"
    c.store.set_project_paused("game", False, "operator")
    c.tick()
    assert _retried(env, cid) and env["lm"].case(cid)["state"] not in OPEN_STATES
    assert lead_task(env)["state"] != "BLOCKED"


def _call_in_flight(env, cid) -> bool:
    return any(a["status"] == "started" for a in env["lm"].actions(cid))


def test_a_case_with_a_call_in_flight_is_retried_only_once_it_is_past_its_time(env):
    """A Lead call that was running when the project was paused is still "started" when it
    goes on. Within its time the case keeps its call; past it, the escalation would end the
    call anyway, so the retry does."""
    c, lm = env["c"], env["lm"]
    case = open_case(env)
    cid = case["case_id"]
    lm.step(env["P"], lead_task(env), case)                    # the Lead starts its call
    assert _call_in_flight(env, cid)
    lm._save(cid, classification="coordinator")
    c.store.merge_data("game", "T1", recovery_case=cid)
    c.store.set_meta(selfheal.VERSIONS_META, json.dumps(
        {"0.0.1": 1.0, selfheal._running_version(): time.time() + 3600}))
    c.tick()
    assert not _retried(env, cid) and lm.case(cid)["state"] in OPEN_STATES   # within its time
    c.store.set_project_paused("game", True, "operator")
    lm._save(cid, deadline_ts=time.time() - 1)                # the pause outlasts the limit
    c.tick()
    assert not _retried(env, cid) and lm.case(cid)["state"] in OPEN_STATES
    c.store.set_project_paused("game", False, "operator")
    c.tick()
    assert _retried(env, cid) and lm.case(cid)["state"] not in OPEN_STATES
    assert lm.case(cid)["state"] != "NEEDS_VICTOR" and lead_task(env)["state"] != "BLOCKED"
    assert not _call_in_flight(env, cid)                       # its call was ended


def test_a_case_past_its_time_with_no_upgrade_goes_to_the_owner_as_before(env):
    cid = open_case(env)["case_id"]
    env["lm"]._save(cid, classification="coordinator", deadline_ts=time.time() - 1)
    env["c"].store.merge_data("game", "T1", recovery_case=cid)
    env["c"].tick()                                # one release only: nothing to retry on
    assert not _retried(env, cid) and env["lm"].case(cid)["state"] == "NEEDS_VICTOR"


def _held(tmp_path):
    """A sprint the crash guard holds: the coordinator restarted twice inside the same step."""
    c, P, clk = game(tmp_path)
    c.store.update_task("game", "T1", state=S.VERIFYING)
    sd = str(tmp_path / "state")
    for _ in range(2):
        leftover(sd)
        got = crashguard.on_start(c, sd)
    assert got["held"] is True and task(c)["state"] == S.PAUSED
    assert task(c)["data"]["hold"]["owner"] == f"crash_guard:{crashguard._version()}"
    return c, P


def _sweep(c, P) -> list:
    """What the self-repair pass did about holds (its entry point, as the engine calls it)."""
    return [a for a in selfheal.sweep(c, P, force=True) if a.get("rule") == "hold"]


def _notices(c) -> list:
    return [e["detail"] for e in c.store.events("game", limit=500)
            if e["kind"] == "operator_notice" and (e["detail"] or {}).get("kind") == "hold_kept"]


def _board_row(c, P) -> dict:
    [row] = [r for r in board.blockers(c, P) if r["sprint"] == "T1"]
    return row


def test_a_crash_guards_hold_ends_with_the_next_release_but_not_in_a_pause(tmp_path, monkeypatch):
    c, P = _held(tmp_path)
    assert _sweep(c, P) == [] and "kept" not in task(c)["data"]["hold"]   # the same release: held
    monkeypatch.setattr(crashguard, "_version", lambda: "9.9.9")       # a new release runs
    c.store.set_project_paused("game", True, "operator")
    assert _sweep(c, P) == [] and task(c)["state"] == S.PAUSED
    assert task(c)["data"]["hold"]["kept"] == "paused"
    assert "the project is paused, so it goes on when the project does" in task(c)["next_action"]
    assert _notices(c) == [] and _board_row(c, P)["waits_itself"] is True
    c.store.set_project_paused("game", False, "operator")
    [act] = _sweep(c, P)
    assert act["action"] == "resumed the held task" and task(c)["state"] != S.PAUSED


def test_the_switch_keeps_a_crash_guards_hold_and_the_owner_is_told_once(tmp_path, monkeypatch):
    c, P = _held(tmp_path)
    monkeypatch.setattr(crashguard, "_version", lambda: "9.9.9")
    automation.set_live(P, "retry_after_upgrade", False)
    [told] = _sweep(c, P)
    assert told["action"] == "operator notice: hold_kept" and task(c)["state"] == S.PAUSED
    assert task(c)["data"]["hold"]["kept"] == "off"
    assert "retry_after_upgrade is off, so it waits until you resume it" in task(c)["next_action"]
    [n] = _notices(c)
    assert n["task_id"] == "T1" and "Another release runs now" in n["text"]
    assert _board_row(c, P)["waits_itself"] is False                   # it waits for the owner
    sit = situation(task(c))
    assert sit["who"] == HUMAN and "resume it yourself" in sit["label"]
    for _ in range(3):                                                 # said once per hold
        assert _sweep(c, P) == []
    assert len(_notices(c)) == 1 and task(c)["state"] == S.PAUSED
    automation.set_live(P, "retry_after_upgrade", True)
    [act] = _sweep(c, P)
    assert act["action"] == "resumed the held task" and task(c)["state"] != S.PAUSED


def test_the_mark_goes_when_its_reason_is_gone_also_when_the_sprint_stays_held(tmp_path, monkeypatch):
    c, P = _held(tmp_path)
    first = crashguard._version()
    monkeypatch.setattr(crashguard, "_version", lambda: "9.9.9")
    automation.set_live(P, "retry_after_upgrade", False)
    _sweep(c, P)
    assert task(c)["data"]["hold"]["kept"] == "off"
    automation.set_live(P, "retry_after_upgrade", True)
    with monkeypatch.context() as m:                                   # the day's actions are used up
        m.setattr(selfheal, "_allowed", lambda c, P, tid: False)
        assert _sweep(c, P) == []
    assert task(c)["state"] == S.PAUSED and "kept" not in task(c)["data"]["hold"]
    assert _board_row(c, P)["waits_itself"] is True and situation(task(c))["who"] != HUMAN
    automation.set_live(P, "retry_after_upgrade", False)               # kept again ...
    _sweep(c, P)
    assert task(c)["data"]["hold"]["kept"] == "off"
    monkeypatch.setattr(crashguard, "_version", lambda: first)         # ... and the release that
    assert _sweep(c, P) == []                                          # hung runs again: its own
    assert task(c)["state"] == S.PAUSED and "kept" not in task(c)["data"]["hold"]


def test_a_sprint_resumed_meanwhile_gets_no_hold_back(tmp_path, monkeypatch):
    """A pass reads every task once; a sprint the owner resumes before its turn comes keeps
    its state and its next step."""
    c, P = _held(tmp_path)
    stale = task(c)
    c.resume("game", "T1", actor="victor", note="by hand")
    now = task(c)
    assert now["state"] != S.PAUSED and not (now["data"] or {}).get("hold")
    assert selfheal._hold_kept(c, P, stale, stale["data"]["hold"], "off") == []
    after = task(c)
    assert not (after["data"] or {}).get("hold") and after["next_action"] == now["next_action"]
    assert _notices(c) == []


def test_a_hold_under_the_release_that_runs_is_the_coordinators_own(tmp_path):
    c, P = _held(tmp_path)
    automation.set_live(P, "retry_after_upgrade", False)
    assert _sweep(c, P) == [] and _notices(c) == []                    # no other release yet
    assert _board_row(c, P)["waits_itself"] is True and situation(task(c))["who"] != HUMAN


def test_another_owners_hold_is_not_touched_by_the_switch(tmp_path):
    """A hold whose owner is a session that is gone ends as before, paused project or not."""
    c, P, clk = game(tmp_path)
    c.store.update_task("game", "T1", state=S.VERIFYING)
    c.hold("game", "T1", "session:gone", "waits for its session")
    automation.set_live(P, "retry_after_upgrade", False)
    c.store.set_project_paused("game", True, "operator")
    [act] = _sweep(c, P)
    assert act["action"] == "resumed the held task" and _notices(c) == []


def test_the_setting_has_a_default_a_text_and_a_field():
    from foundry_automation import schema
    assert schema.AUTOMATION_DEFAULTS["retry_after_upgrade"] is True
    assert "paused" in schema._AUTO_DESC["retry_after_upgrade"]
    assert schema.find_field("automation.retry_after_upgrade") is not None


def test_the_setting_is_saved_and_comes_back(client):
    hdr = {"X-Foundry-Automation": "1", "X-Foundry-Actor": "a"}
    url = "/admin/api/automation/projects/animaluprising/"
    d = client.get(url + "draft").json()
    d["doc"].setdefault("settings", {}).setdefault("automation", {}).update(retry_after_upgrade=False)
    r = client.put(url + "draft", json={"doc": d["doc"], "etag": d["etag"]}, headers=hdr)
    assert r.status_code == 200, r.text
    again = client.get(url + "draft").json()["doc"]
    assert again["settings"]["automation"]["retry_after_upgrade"] is False
    # the page's own check knows the name and wants a yes or a no
    ok = client.post(url + "validate", json={"doc": again}, headers=hdr).json()
    assert not [e for e in ok["errors"] if "retry_after_upgrade" in json.dumps(e)]
    again["settings"]["automation"]["retry_after_upgrade"] = "sometimes"
    bad = client.post(url + "validate", json={"doc": again}, headers=hdr).json()
    assert bad["ok"] is False
    assert [e for e in bad["errors"] if "retry_after_upgrade" in json.dumps(e)]
    again["settings"]["automation"].pop("retry_after_upgrade")
    again["settings"]["automation"]["retry_after_upgrades"] = False      # a name it does not know
    odd = client.post(url + "validate", json={"doc": again}, headers=hdr).json()
    assert [e for e in odd["errors"] if "retry_after_upgrades" in json.dumps(e)]
