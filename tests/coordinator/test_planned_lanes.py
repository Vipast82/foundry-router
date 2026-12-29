"""NATIVE_OPERATOR_HELPERS 3: lane plans (lane_plans.py). What lane_conductor.py and
start_tour1b.py did from outside on 2026-11-28: FIN-6s2 / FIN-6s3 / FIN-6s and TOUR-1b were
never queued, so slot_auto_fill could not see them; they started on the first free slot once
the sprints they waited for were COMPLETE with their lanes merged, and after FIN-6s RDY-1 was
approved behind it."""

from __future__ import annotations

import json
import types

from foundry_coordinator import automation, board, cli, lane_plans, slotfill
from foundry_coordinator import states as S
from tests.coordinator.helpers import git
from tests.coordinator.test_slotfill import env, working


def events(c, kind):
    return [e["detail"] if isinstance(e["detail"], dict) else json.loads(e["detail"])
            for e in c.store.events("game", 300) if e["kind"] == kind]


def lane_row(c, name, state, sprints, slot=""):
    now = c.clock()
    c.store.x("INSERT INTO tracks (project_id, name, kind, worktree, branch, base_sha, state, "
              "current_sprint, needs, sprints, created_by, created_ts, updated_ts, data) VALUES "
              "(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
              ("game", name, "parallel", "wt", f"track/{name}", "x", state, "", "[]",
               json.dumps(sprints), "t", now, now, json.dumps({"slot": slot} if slot else {})))


def done(c, tid):
    c.store.update_task("game", tid, state=S.COMPLETE)


def step(c, clk):
    clk.advance(61)
    return slotfill.step(c, c.projects["game"])


def test_switched_off_a_plan_is_kept_and_the_board_says_what_would_start(tmp_path):
    c, P, clk = env(tmp_path, approve=("T1",))
    assert automation.get(P, "planned_lanes") is False
    p = lane_plans.add(c, P, "r1l", ["R1"], after=["T1"], by="Victor")
    assert p["status"] == "waiting" and p["slot"] == "any"
    done(c, "T1")
    assert step(c, clk) is None and c.store.track("game", "r1l") is None
    [v] = slotfill.state(c, P)["lane_plans"]
    assert v["why"] == "would start on slot-1 (planned_lanes is off)"


def test_it_starts_once_what_it_waits_for_is_done_and_merged(tmp_path):
    c, P, clk = env(tmp_path, approve=("T1",))
    automation.set_live(P, "planned_lanes", True)
    lane_plans.add(c, P, "r1l", ["R1"], after=["T1"], by="Victor", note="split FIN-6s")
    assert step(c, clk) is None
    assert "waits for T1" in lane_plans.view(c, P)[0]["why"]
    done(c, "T1")
    lane_row(c, "t1lane", "merging", ["T1"])
    assert step(c, clk) is None
    assert lane_plans.view(c, P)[0]["why"] == "waits for T1's lane t1lane to merge"
    c.store.update_track("game", "t1lane", state="merged")
    got = step(c, clk)
    assert got["lane"] == "r1l" and got["slot"] == "slot-1" and got["sprints"] == ["R1"]
    row = c.store.track("game", "r1l")
    assert row["state"] == "running" and row["data"]["slot"] == "slot-1"
    assert c.store.task_track("game", "R1") == "r1l"
    assert events(c, "planned_lane_started")[0]["by"] == "Victor"
    [p] = lane_plans.plans(c, P)
    assert p["status"] == "started" and p["started"]["slot"] == "slot-1"
    assert step(c, clk) is None                                  # never twice
    assert len(events(c, "planned_lane_started")) == 1


def test_then_approve_queues_the_follow_up_once(tmp_path):
    """FIN-6s: `queue approve RDY-1 --deps FIN-6s` once its lane existed."""
    c, P, clk = env(tmp_path, approve=("T1",))
    automation.set_live(P, "planned_lanes", True)
    done(c, "T1")
    lane_plans.add(c, P, "r1l", ["R1"], after=["T1"], then_approve=["R2:R1"], by="Victor")
    got = step(c, clk)
    assert got["approved"] == ["R2"]
    assert c.store.queue_entry("game", "R2")["deps"] == ["R1"]
    assert c.store.task("game", "R2")["state"] == S.QUEUED


def test_each_condition_alone_keeps_it_waiting(tmp_path):
    c, P, clk = env(tmp_path, approve=("T1",))
    automation.set_live(P, "planned_lanes", True)
    done(c, "T1")
    lane_plans.add(c, P, "ptl", ["PT-1"], by="Victor")
    lane_plans.add(c, P, "r1l", ["R1"], after=["T1"], slot="slot-2", by="Victor")
    why = {v["lane"]: v["why"] for v in lane_plans.view(c, P)}
    assert why["ptl"] == "PT-1 is workstation-only"
    # its named slot is busy
    lane_row(c, "busy", "running", ["X1"], slot="slot-2")
    assert step(c, clk) is None
    assert {v["lane"]: v["why"] for v in lane_plans.view(c, P)}["r1l"] == "slot-2 is not free"
    c.store.update_track("game", "busy", state="merged")
    # the project paused
    c.store.x("UPDATE projects SET paused=1 WHERE project_id='game'")
    assert step(c, clk) is None
    c.store.x("UPDATE projects SET paused=0 WHERE project_id='game'")
    # every agent seat taken
    automation.set_live(P, "max_agents", 1)
    c.max_writers_override = None
    working(c, "T2") if c.store.task("game", "T2") else None
    if c.tracks.agents_running() >= c.tracks.max_agents():
        assert step(c, clk) is None
    automation.set_live(P, "max_agents", 3)
    got = step(c, clk)
    assert got and got["lane"] == "r1l" and got["slot"] == "slot-2"


def test_a_sprint_whose_plan_is_not_on_the_branch_waits(tmp_path):
    c, P, clk = env(tmp_path, approve=("T1",))
    automation.set_live(P, "planned_lanes", True)
    root = P.profile.workspace
    import os
    os.makedirs(os.path.join(root, "docs", "progress"), exist_ok=True)
    with open(os.path.join(root, "docs", "progress", "T2_PLAN.md"), "w") as f:
        f.write("# T2\n")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "plans")
    done(c, "T1")
    lane_plans.add(c, P, "r1l", ["R1"], after=["T1"], by="Victor")
    assert step(c, clk) is None
    assert lane_plans.view(c, P)[0]["why"] == "R1's plan is not on main yet"
    assert lane_plans.plan_on_branch(P, "T2") is True


def test_the_queue_pick_leaves_a_planned_sprint_to_its_plan(tmp_path):
    c, P, clk = env(tmp_path, approve=("T1", "T2"))
    working(c, "T1")
    automation.set_live(P, "slot_auto_fill", True)
    assert slotfill.pick(c, P)["sprint"] == "T2"
    lane_plans.add(c, P, "t2l", ["T2"], after=["X1"], by="Victor")
    got = slotfill.pick(c, P)
    assert got.get("sprint") != "T2" and "T2 waits for its lane plan" in got.get("why", "")


def test_the_board_shows_no_sprint_as_ready_that_waits_for_its_lane_plan(tmp_path):
    c, P, clk = env(tmp_path, approve=("T1", "T2"))
    working(c, "T1")

    def slot():
        return next(s for s in board.seats(c, P) if s["seat"] == "slot-1")
    lane_plans.add(c, P, "t2l", ["T2"], after=["X1"], by="Victor")
    assert slot()["could_run"] == ["T2"]                         # switched off: as before
    automation.set_live(P, "planned_lanes", True)
    assert slot()["could_run"] == []
    assert "nothing is ready: T2 waits for its lane plan" in slot()["why"]
    lane_plans.drop(c, P, "t2l", by="Victor")
    assert slot()["could_run"] == ["T2"] and "ready to start on a slot: T2" in slot()["why"]


def test_bad_plans_are_refused(tmp_path):
    c, P, clk = env(tmp_path, approve=("T1",))
    for args, why in ((("x", []), "at least one sprint"), (("x", ["R1"], ["R1"]), "itself"),
                      (("x", ["R1"], [], "slot-9"), "no enabled Studio slot")):
        try:
            lane_plans.add(c, P, *args)
            raise AssertionError(args)
        except lane_plans.PlanError as e:
            assert why in str(e)
    lane_plans.add(c, P, "r1l", ["R1"])
    for args, why in ((("r1l", ["R2"]), "waiting already"), (("other", ["R1"]), "another waiting")):
        try:
            lane_plans.add(c, P, *args)
            raise AssertionError(args)
        except lane_plans.PlanError as e:
            assert why in str(e)
    lane_plans.drop(c, P, "r1l", by="Victor")
    assert lane_plans.plans(c, P)[0]["status"] == "dropped"
    assert lane_plans.planned_sprints(c, P) == set()


def test_the_cli_plans_lists_and_unplans(tmp_path, capsys):
    c, P, clk = env(tmp_path, approve=("T1",))
    a = types.SimpleNamespace(project="game", tcmd="plan", name="r1l", sprints=["R1"],
                              after="T1", slot="any", then_approve=["R2:R1"], by="Victor",
                              note="")
    assert cli._tracks(c, a) == 0
    assert "lane plan r1l: R1 on any after T1; then approves R2" in capsys.readouterr().out
    assert cli._tracks(c, types.SimpleNamespace(project="game", tcmd="plans", json=False)) == 0
    assert "r1l" in capsys.readouterr().out
    assert cli._tracks(c, types.SimpleNamespace(project="game", tcmd="unplan", name="r1l",
                                                by="Victor")) == 0
    assert cli._tracks(c, types.SimpleNamespace(project="game", tcmd="unplan", name="r1l",
                                                by="Victor")) == 2
    assert ("tracks", "plan") in cli._WRITING and ("tracks", "unplan") in cli._WRITING
