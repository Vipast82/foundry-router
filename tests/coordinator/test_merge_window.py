"""NATIVE_OPERATOR_HELPERS 1: the merge window. A lane merge waiting in stage `wait` is timed
from when it started waiting (merge_window_since), not from the track row's last change, and with
[automation] merge_window on the main line yields to it at its next session boundary for a
bounded time (what C:/Roblox/_scratch/merge_window.py did by pausing FIN-6, 2026-11-27/28)."""

from __future__ import annotations

import json

from foundry_coordinator import automation
from foundry_coordinator import states as S
from foundry_coordinator.tracks.merge import wait_clock
from tests.coordinator.test_tracks_merge import env, finish_track


def notices(c, kind):
    out = []
    for e in c.store.events("game", 300):
        d = e["detail"] if isinstance(e["detail"], dict) else json.loads(e["detail"] or "{}")
        if e["kind"] == "operator_notice" and d.get("kind") == kind:
            out.append(d)
    return out


def merging(c, name="lane", since=None, **data):
    """A lane in stage wait, inserted directly (the drain only reads the row)."""
    now = c.clock()
    d = {"merge_stage": "wait", **data}
    if since is not None:
        d["merge_window_since"] = since
    c.store.x("INSERT INTO tracks (project_id, name, kind, worktree, branch, base_sha, state, "
              "current_sprint, needs, sprints, created_by, created_ts, updated_ts, data) VALUES "
              "(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
              ("game", name, "parallel", "wt", f"track/{name}", "x", "merging", "", "[]", "[]",
               "t", now, now, json.dumps(d)))


def test_the_wait_clock_is_stamped_once_kept_while_waiting_and_cleared_on_leaving():
    assert wait_clock({}, "wait", 100.0) == {"merge_window_since": 100.0, "merge_hold_since": None}
    assert wait_clock({"merge_stage": "wait", "merge_window_since": 50.0}, "wait", 100.0) == {}
    # back to wait from another stage (a fast-forward retry): a new wait, a new clock
    assert wait_clock({"merge_stage": "ff", "merge_window_since": 50.0}, "wait", 100.0)[
        "merge_window_since"] == 100.0
    assert wait_clock({"merge_stage": "wait", "merge_window_since": 50.0}, "rebase", 100.0) == {
        "merge_window_since": None, "merge_hold_since": None}


def test_a_changing_wait_reason_no_longer_restarts_the_wait(tmp_path):
    """vis2a / tour1a: the reason named FIN-6's state, each change rewrote the row, and the
    drain's clock (updated_ts) restarted every time."""
    c, P, clock, root = env(tmp_path)
    c.approve("game", "T1", [], "victor")
    c.tick()
    c.tick()
    assert c.store.task("game", "T1")["state"] == S.IMPLEMENTING
    sess = c.projects["game"].client.sessions[c.store.task("game", "T1")["session_id"]]
    sess["pending"] = False                                     # the main session stays busy
    finish_track(c, P, "blender", ["B1"])
    for _ in range(2):
        c.tick()
    row = c.store.track("game", "blender")
    assert row["data"]["merge_stage"] == "wait"
    since = row["data"]["merge_window_since"]
    assert since == clock.t
    for i, why in enumerate(("main sprint busy: T1 VERIFYING", "main sprint busy: T1 REVIEWING",
                             "main sprint busy: T1 IMPLEMENTING")):
        clock.t += 600
        c.tracks.merger._wait(P, c.store.track("game", "blender"), why)
        row = c.store.track("game", "blender")
        assert row["data"]["merge_wait"] == why
        assert row["data"]["merge_window_since"] == since                  # the clock holds
    assert row["updated_ts"] > since


def test_switch_off_the_landing_drain_is_unchanged(tmp_path):
    """It reads its own clock (merge_wait_since, else the row's last change), never the window's."""
    c, P, clock, _ = env(tmp_path)
    assert automation.get(P, "merge_window") is False
    merging(c, since=clock.t - 3600)
    assert c._landing_drain(P) == ""
    c.store.merge_track_data("game", "lane", merge_wait_since=clock.t - 3600)
    assert "lane" in c._landing_drain(P)


def test_leaving_wait_keeps_the_landing_drains_own_clock(tmp_path):
    """v0.181.372: a merge's wait goes on in its gate. The window's clock must not end it."""
    c, P, clock, _ = env(tmp_path)
    merging(c, since=clock.t - 60, merge_wait_since=clock.t - 60, merge_wait="main is busy")
    c.tracks.merger._set(P, c.store.track("game", "lane"), merge_stage="gate")
    d = c.store.track("game", "lane")["data"]
    assert d["merge_wait_since"] == clock.t - 60 and "merge_window_since" not in d


def test_switch_on_a_waiting_gate_is_still_the_landing_drains(tmp_path):
    c, P, clock, _ = env(tmp_path)
    automation.set_live(P, "merge_window", True)
    merging(c, merge_wait_since=clock.t - 31 * 60)
    c.store.merge_track_data("game", "lane", merge_stage="gate")
    assert c._landing_drain(P) == "track lane's merge"
    c.store.merge_track_data("game", "lane", merge_stage="wait")   # not timed by the window yet
    assert c._landing_drain(P) == ""


def test_switch_on_the_main_line_yields_then_the_hold_expires_and_cools_down(tmp_path):
    c, P, clock, _ = env(tmp_path)
    automation.set_live(P, "merge_window", True)
    merging(c, since=clock.t - 5 * 60, merge_wait="main checkout has uncommitted changes: x")
    assert c._landing_drain(P) == ""                            # 5 of 10 minutes
    clock.t += 5 * 60
    got = c._landing_drain(P)
    assert got == "track lane's merge (merge window, 0/25 min)"
    held = c.store.track("game", "lane")["data"]["merge_hold_since"]
    assert held == clock.t
    clock.t += 24 * 60
    assert "24/25" in c._landing_drain(P)
    clock.t += 61
    assert c._landing_drain(P) == ""                            # expired: the main line goes on
    d = c.store.track("game", "lane")["data"]
    assert "merge_hold_since" not in d and d["merge_hold_expired"] == clock.t
    n = notices(c, "merge_window_expired")
    assert len(n) == 1 and "uncommitted changes" in n[0]["text"] and n[0]["track"] == "lane"
    clock.t += 59 * 60
    assert c._landing_drain(P) == ""                            # cooling down
    clock.t += 61
    assert "merge window" in c._landing_drain(P)                # may hold again
    assert len(notices(c, "merge_window_expired")) == 1


def test_switch_on_a_merge_that_cannot_use_the_gap_holds_nothing(tmp_path):
    c, P, clock, _ = env(tmp_path)
    automation.set_live(P, "merge_window", True)
    merging(c, "dec", since=clock.t - 3600, decision={"status": "open"})
    merging(c, "rep", since=clock.t - 3600,
            conflict={"lead_repair": {"status": "running", "case_id": "rc-1"}})
    merging(c, "gate", since=clock.t - 3600)
    c.store.merge_track_data("game", "gate", merge_stage="gate_running")
    merging(c, "person", since=clock.t - 3600, main_dirty=5.0)  # waits for a person
    merging(c, "nostamp")                                       # from an older release
    assert c._landing_drain(P) == ""


def test_switch_on_the_drain_holds_a_main_sprint_between_sessions_not_a_working_one(tmp_path):
    c, P, clock, _ = env(tmp_path)
    automation.set_live(P, "merge_window", True)
    c.approve("game", "T1", [], "victor")
    c.store.update_task("game", "T1", state=S.CHANGES_REQUIRED, attempt=1, sessions=1,
                        started_ts=clock.t)
    merging(c, since=clock.t - 11 * 60)
    c._start_implementation(P, c.store.task("game", "T1"))
    t = c.store.task("game", "T1")
    assert t["state"] == S.CHANGES_REQUIRED and not c.store.holds("game", "T1")
    assert "merge window" in t["next_action"] and "landing drain" in t["next_action"]
    # a working session is never touched: the drain is only read at a session start
    c.store.update_task("game", "T1", state=S.IMPLEMENTING)
    c.tracks.tick(P)
    assert c.store.task("game", "T1")["state"] == S.IMPLEMENTING


def test_switch_on_a_finished_lane_merges_while_the_main_sprint_waits_at_its_boundary(tmp_path):
    c, P, clock, root = env(tmp_path)
    automation.set_live(P, "merge_window", True)
    finish_track(c, P, "blender", ["B1"])
    c.approve("game", "T1", [], "victor")
    # T1 between sessions with work in flight; the lane waited past the window
    c.store.update_task("game", "T1", state=S.CHANGES_REQUIRED, attempt=1, sessions=1,
                        started_ts=clock.t)
    c.store.merge_track_data("game", "blender", merge_window_since=clock.t - 11 * 60)
    for _ in range(6):
        c.tick()
        if c.store.track("game", "blender")["state"] == "merged":
            break
    assert c.store.track("game", "blender")["state"] == "merged"
    assert "merge_window_since" not in c.store.track("game", "blender")["data"]
    assert c._landing_drain(P) == ""                            # nothing holds T1 any more
