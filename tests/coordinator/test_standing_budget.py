"""NATIVE_OPERATOR_HELPERS 2: standing_budget orders (orders.py, budget_policy.try_standing).
The owner's standing approval of 2026-11-28 ("Yes, standing approval") for FIN-6, BAL-2,
FIN-3b, TOUR-1b, FIN-6s and RDY-1, which C:/Roblox/_scratch/budget_keeper.py carried out from
outside: a sprint out of sessions or over its minutes that made progress since its last grant
(a plan step ticked, or a scripted Studio gate PASS) gets its budget back (unblock
--reset-attempts) or 360 more minutes (extend-time); anything else waits for the owner."""

from __future__ import annotations

import json

import pytest

from foundry_coordinator import automation, budget_policy, cli, infra, orders
from foundry_coordinator import states as S
from foundry_coordinator.obligations import STANDING_ACTOR, LedgerRefused
from tests.coordinator.test_budget_policy import game, room, task, tick_step, use

OWNER = 'owner 2026-11-28 standing approval ("Yes, standing approval")'


def events(c, kind):
    return [json.loads(r["detail"]) for r in c.store.q(
        "SELECT detail FROM events WHERE kind=? ORDER BY id", (kind,))]


def notices(c, kind):
    return [d for d in events(c, "operator_notice") if d.get("kind") == kind]


def gate_pass(c, run_id="r1", result="PASS"):
    """A scripted Studio gate run finished (studio_calls.py's event), stamped on the test's
    clock (store.event stamps the wall clock, the same clock as c.clock() when live)."""
    import uuid
    c.store.x("INSERT INTO events (event_id, ts, project_id, task_id, session_id, kind, state, "
              "detail) VALUES (?,?,?,?,?,?,?,?)",
              (f"ev-{uuid.uuid4().hex}", c.clock(), "game", "T1", "", "studio_calls_done", "",
               json.dumps({"result": result, "run_id": run_id})))


def order(c, P, **params):
    automation.set_live(P, "standing_budget_orders", True)
    return orders.add(c, P, "standing_budget", params={"sprints": ["T1", "FIN-*"], **params},
                      by="Victor", note=OWNER)


def standing_rows(c):
    return [r for r in c.obligations.ledger("game", "T1")
            if str(r["decision_id"] or "").startswith("standing:")]


def test_switched_off_the_order_is_refused_and_nothing_changes(tmp_path):
    c, P, clk = game(tmp_path, max_sessions_per_task=3)
    assert automation.get(P, "standing_budget_orders") is False
    with pytest.raises(orders.OrderError, match="switched off"):
        orders.add(c, P, "standing_budget", params={"sprints": ["T1"]}, by="Victor")
    use(c, "sessions", 3)
    gate_pass(c)
    assert budget_policy.try_standing(c, P, task(c), "sessions") is False
    assert orders.covering(c, P, "T1") == []


def test_bad_standing_orders_are_refused_with_the_reason(tmp_path):
    c, P, clk = game(tmp_path)
    automation.set_live(P, "standing_budget_orders", True)
    for params, why in (({}, "needs the sprints"), ({"sprints": ["T1"], "minutes": 5}, "30 to 1440"),
                        ({"sprints": ["T1"], "progress": ["vibes"]}, "progress"),
                        ({"sprints": ["T1"], "per_day": 0}, "per_day")):
        with pytest.raises(orders.OrderError, match=why):
            orders.add(c, P, "standing_budget", params=params, by="Victor")
    o = order(c, P)
    assert o["params"] == {"sprints": ["FIN-*", "T1"], "minutes": 360,
                           "progress": ["plan_step", "studio_gate_pass"], "per_day": 4,
                           "gap_minutes": 20, "total": 12}
    assert orders.describe(o).startswith("standing budget for FIN-*, T1 (budget reset or +360 min")
    with pytest.raises(orders.OrderError, match="active already"):
        order(c, P)


def test_out_of_sessions_with_a_step_ticked_is_renewed_before_the_stop(tmp_path):
    """FIN-6 at 13:04 on 11-28: "55 sessions used"; the Lead recovery had opened a case
    before the keeper reset it. Now the grant comes at the session start, no stop, no case."""
    c, P, clk = game(tmp_path, max_sessions_per_task=4, max_attempts=3)
    o = order(c, P)
    use(c, "sessions", 4)
    automation.set_live(P, "budget_renewals_per_day", 0)          # the built-in renewal says no
    clk.advance(60)
    tick_step(c, P, 3)
    assert c._lc_budget(P, task(c), free=False) == ("attempt_ordinary", False)
    assert task(c)["state"] == S.READY and room(c, P)["remaining"] == 4
    rows = standing_rows(c)
    assert {r["actor"] for r in rows} == {STANDING_ACTOR}
    assert all(o["order_id"] in r["decision_id"] for r in rows)
    [n] = notices(c, "standing_budget_granted")
    assert n["digest"] and n["order_id"] == o["order_id"] and n["note"] == OWNER
    assert n["steps"] == ["step 3: open -> done"] and n["how"] == "before the stop"
    assert "budget back (+4 sessions)" in n["what"]
    assert events(c, "order_action")[-1]["task"] == "T1"
    # straight away again, no new progress: refused, one notice, the stop goes on
    use(c, "sessions", 4)
    clk.advance(25 * 60)
    assert c._lc_budget(P, task(c), free=False) == (None, True)
    [d] = notices(c, "standing_budget_declined")
    assert "no progress since" in d["text"] and "Needs the owner" in d["text"]


def test_a_studio_gate_pass_counts_as_progress_and_a_fail_does_not(tmp_path):
    c, P, clk = game(tmp_path, max_sessions_per_task=3)
    order(c, P)
    use(c, "sessions", 3)
    clk.advance(60)
    gate_pass(c, "r-fail", "FAIL")
    ok, why, _ = orders.standing_check(c, P, orders.covering(c, P, "T1")[0], task(c))
    assert not ok and "no progress" in why
    gate_pass(c, "r-ok")
    assert budget_policy.try_standing(c, P, task(c), "sessions") is True
    assert notices(c, "standing_budget_granted")[0]["gate_passes"] == ["r-ok"]
    # only plan steps asked for: a gate PASS is not enough
    orders.cancel(c, orders.covering(c, P, "T1")[0]["order_id"], by="Victor")
    order(c, P, progress=["plan_step"])
    use(c, "sessions", 3)
    clk.advance(60)
    gate_pass(c, "r-ok2")
    assert budget_policy.try_standing(c, P, task(c), "sessions") is False


def test_over_its_minutes_with_progress_gets_the_orders_minutes(tmp_path, monkeypatch):
    c, P, clk = game(tmp_path, max_task_minutes=100)
    order(c, P)
    automation.set_live(P, "task_minutes_auto_extend", False)
    c.store.update_task("game", "T1", started_ts=clk.t - 7200)
    monkeypatch.setattr(infra, "active_seconds", lambda c_, t_, now=None: 120 * 60)
    clk.advance(60)
    gate_pass(c)
    c._start_implementation(P, task(c))
    t = task(c)
    assert t["state"] != S.FAILED
    assert t["data"]["task_minutes_extra"] == 360
    assert t["data"]["task_minutes_grants"][-1]["by"].startswith("order:so-")
    assert notices(c, "standing_budget_granted")[0]["what"] == "360 more minutes"


def test_caps_per_day_gap_and_total(tmp_path):
    c, P, clk = game(tmp_path, max_sessions_per_task=2)
    order(c, P, per_day=2, gap_minutes=10, total=3)
    for i in range(1, 4):
        use(c, "sessions", 2)
        clk.advance(11 * 60)
        gate_pass(c, f"r{i}")
        got = budget_policy.try_standing(c, P, task(c), "sessions")
        assert got is (i <= 2), i
    assert "2 grants in the last day" in notices(c, "standing_budget_declined")[-1]["why"]
    clk.advance(86400)
    gate_pass(c, "r4")
    assert budget_policy.try_standing(c, P, task(c), "sessions") is True     # third of 3
    use(c, "sessions", 2)
    clk.advance(86400)
    gate_pass(c, "r5")
    assert budget_policy.try_standing(c, P, task(c), "sessions") is False
    assert "3/3 grants" in notices(c, "standing_budget_declined")[-1]["why"]
    # within the gap
    c2, P2, clk2 = game(tmp_path / "b", max_sessions_per_task=2)
    order(c2, P2, gap_minutes=30)
    use(c2, "sessions", 2)
    clk2.advance(60)
    gate_pass(c2, "a")
    assert budget_policy.try_standing(c2, P2, task(c2), "sessions") is True
    use(c2, "sessions", 2)
    clk2.advance(60)
    gate_pass(c2, "b")
    assert budget_policy.try_standing(c2, P2, task(c2), "sessions") is False


def test_a_sprint_the_order_does_not_name_is_untouched(tmp_path):
    c, P, clk = game(tmp_path, max_sessions_per_task=2)
    automation.set_live(P, "standing_budget_orders", True)
    orders.add(c, P, "standing_budget", params={"sprints": ["FIN-*"]}, by="Victor")
    use(c, "sessions", 2)
    gate_pass(c)
    assert budget_policy.try_standing(c, P, task(c), "sessions") is False
    assert notices(c, "standing_budget_declined") == []


def test_the_ledger_refuses_a_standing_row_without_an_active_order(tmp_path):
    c, P, clk = game(tmp_path, max_sessions_per_task=2)
    use(c, "sessions", 2)
    with pytest.raises(LedgerRefused, match="no active standing_budget order"):
        c.obligations.reset(P, task(c), "sessions", "x", STANDING_ACTOR, "standing:sessions:so-x:1")
    o = order(c, P)
    with pytest.raises(LedgerRefused, match="only the"):
        c.obligations.reset(P, task(c), "sessions", "x", "victor",
                            f"standing:sessions:{o['order_id']}:1")
    assert c.obligations.reset(P, task(c), "sessions", "x", STANDING_ACTOR,
                               f"standing:sessions:{o['order_id']}:1")
    automation.set_live(P, "standing_budget_orders", False)
    use(c, "sessions", 2)
    with pytest.raises(LedgerRefused):
        c.obligations.reset(P, task(c), "sessions", "x", STANDING_ACTOR,
                            f"standing:sessions:{o['order_id']}:2")


def test_the_sweep_puts_back_a_budget_stop_with_progress_and_leaves_other_stops(tmp_path):
    """The keeper's two paths: a sprint already BLOCKED on its sessions (the stop came before
    the order) is unblocked with its budget reset; any other blocker is the owner's."""
    c, P, clk = game(tmp_path, max_sessions_per_task=3)
    o = order(c, P)
    use(c, "sessions", 3)
    c.store.transition("game", "T1", S.BLOCKED, {
        "blocker": "3 sessions used (max_sessions_per_task 3)", "blocker_class": "sessions_exhausted",
        "reason": "3 sessions used (max_sessions_per_task 3)"},
        blocker="3 sessions used (max_sessions_per_task 3)")
    clk.advance(31)
    assert orders.tick(c, P) == []                               # no progress yet
    assert notices(c, "standing_budget_declined")
    gate_pass(c)
    clk.advance(31)
    [act] = orders.tick(c, P)
    assert act["action"] == "the budget reset and put back" and act["how"] == "after the stop"
    t = task(c)
    assert t["state"] == S.READY and room(c, P)["remaining"] == 3
    assert c.store.history("game", "T1")[-1]["actor"] == f"order:{o['order_id']}"
    # another kind of stop: left alone
    c.store.transition("game", "T1", S.BLOCKED, {"blocker": "needs a decision on the map",
                                                 "reason": "needs a decision on the map"},
                       blocker="needs a decision on the map")
    clk.advance(25 * 60)
    gate_pass(c, "r2")
    assert orders.tick(c, P) == []
    assert task(c)["state"] == S.BLOCKED
    assert "not a budget stop" in notices(c, "standing_budget_declined")[-1]["why"]


def test_until_complete_ends_when_every_named_sprint_finished(tmp_path):
    c, P, clk = game(tmp_path)
    automation.set_live(P, "standing_budget_orders", True)
    o = orders.add(c, P, "standing_budget", params={"sprints": ["T1"]},
                   until={"type": "complete"}, by="Victor")
    assert o["until"] == {"type": "complete"}
    c.store.update_task("game", "T1", state=S.COMPLETE)
    clk.advance(31)
    orders.tick(c, P)
    assert orders.get(c.store, o["order_id"])["status"] == orders.DONE


def test_the_cli_gives_a_standing_budget_order(tmp_path, capsys, monkeypatch):
    c, P, clk = game(tmp_path)
    # the CLI builds its own coordinator from the profile file: the switch, as if set there
    monkeypatch.setattr(orders, "_standing_on", lambda P_: True)
    base = ["--state", str(tmp_path / "state"), "--profiles", c.cli_args["prof"]]
    kw = {"clients": c.cli_args["clients"], "foundry": c.cli_args["foundry"]}
    assert cli.main(base + ["orders", "add", "game", "standing_budget", "--sprints", "T1,FIN-6",
                            "--grant-minutes", "auto", "--progress", "studio_gate_pass",
                            "--per-day", "3", "--total", "5", "--until-complete", "--by",
                            "Victor"], **kw) == 0
    out = capsys.readouterr().out
    assert "standing budget for FIN-6, T1 (budget reset or the minutes the open steps need" in out
    [o] = [x for x in orders.orders(c.store, "game", orders.ACTIVE)]
    assert o["params"]["per_day"] == 3 and o["params"]["total"] == 5
    assert o["params"]["minutes"] == "auto" and o["params"]["progress"] == ["studio_gate_pass"]
    assert o["until"] == {"type": "complete"} and o["created_by"] == "Victor"


def test_projects_without_the_ledger_get_the_room_back_too(tmp_path):
    from tests.coordinator.test_tracks_merge import env
    c, P, clock, _ = env(tmp_path)
    c.approve("game", "T1", [], "victor")
    c.store.update_task("game", "T1", state=S.READY, sessions=8, attempt=1, started_ts=clock.t)
    assert not c._lc(P, "obligations")
    automation.set_live(P, "standing_budget_orders", True)
    orders.add(c, P, "standing_budget", params={"sprints": ["T1"]}, by="Victor")
    clock.t += 60
    gate_pass(c)
    c._start_implementation(P, c.store.task("game", "T1"))
    t = c.store.task("game", "T1")
    assert t["state"] == S.IMPLEMENTING and t["sessions"] == 9
    assert t["data"]["standing_allowance"] == {"sessions": 8, "attempts": 1}
    assert notices(c, "standing_budget_granted")
