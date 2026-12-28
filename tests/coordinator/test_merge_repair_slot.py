"""NATIVE_OPERATOR_HELPERS 4: with [automation] merge_red_repair_slot on, the Lead repair of a
red merge Studio batch runs on a repair lane on a free slot instead of waiting on the main
queue behind the running main sprint (2026-11-28 TOUR-1a: the operator moved it by hand with
`tracks start --slot`, lane tour1ar)."""

from __future__ import annotations

import json

from foundry_coordinator import states as S
from tests.coordinator.test_tracks_studio_batch import build_track, detail, drive, env, events, track  # noqa: F401

SLOTS = '''
[slots.slot-1]
container = "au-slot-1"
'''


def lead_on(c):
    from types import SimpleNamespace as _NS
    c.lead = c.lead or _NS(enabled=lambda P_: True)
    if hasattr(c.lead, "settings"):
        c.lead.enabled = lambda P_: True


def red_merge(env, automation):
    c, P, clock, root, pf = env([{"result": "FAIL"}, {"result": "PASS"}], with_suites=("B2",),
                                automation=automation + SLOTS)
    lead_on(c)
    build_track(c, P)
    drive(c, clock, lambda: track(c)["state"] == "failed")
    return c, P


def repair_event(c):
    return detail(events(c, "track_studio_repair")[0]["detail"])


def test_switched_on_the_repair_runs_on_a_repair_lane_on_the_free_slot(env):
    c, P = red_merge(env, "merge_red_repair_slot = true\n")
    lane = c.store.track("game", "blenderr")
    assert lane and lane["state"] == "running" and lane["data"]["slot"] == "slot-1"
    assert lane["sprints"] == ["B2"] and c.store.task_track("game", "B2") == "blenderr"
    b2 = c.store.task("game", "B2")
    assert b2["data"]["lead_assignment"]["via"] == "merge_repair"
    assert "Lead repair on slot-1 (lane blenderr): B2" in track(c)["data"]["failed"]["why"]
    ev = repair_event(c)
    assert ev["reopened"] == ["B2"] and ev["repair_lane"] == "blenderr"
    moved = detail(events(c, "merge_repair_on_slot")[0]["detail"])
    assert moved["slot"] == "slot-1" and moved["sprints"] == ["B2"] and moved["digest"]


def test_switched_off_the_repair_stays_on_the_main_line(env):
    c, P = red_merge(env, "")
    assert c.store.track("game", "blenderr") is None
    assert not c.store.task_track("game", "B2")
    assert "Lead repair on main: B2" in track(c)["data"]["failed"]["why"]
    assert "repair_lane" not in repair_event(c) and "repair_slot_why" not in repair_event(c)


def test_a_workstation_only_sprint_stays_on_the_main_line(env):
    c, P = red_merge(env, 'merge_red_repair_slot = true\nworkstation_only_sprints = ["B2"]\n')
    assert not c.store.task_track("game", "B2")
    assert repair_event(c)["repair_slot_why"] == "B2 workstation-only"
    assert "Lead repair on main: B2" in track(c)["data"]["failed"]["why"]


def test_no_free_slot_keeps_it_on_the_main_line(env):
    c, P, clock, root, pf = env([{"result": "FAIL"}, {"result": "PASS"}], with_suites=("B2",),
                                automation="merge_red_repair_slot = true\n" + SLOTS)
    lead_on(c)
    now = c.clock()
    c.store.x("INSERT INTO tracks (project_id, name, kind, worktree, branch, base_sha, state, "
              "current_sprint, needs, sprints, created_by, created_ts, updated_ts, data) VALUES "
              "(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
              ("game", "other", "parallel", "wt", "track/other", "x", "running", "", "[]",
               json.dumps(["T1"]), "t", now, now, json.dumps({"slot": "slot-1"})))
    build_track(c, P)
    drive(c, clock, lambda: track(c)["state"] == "failed")
    assert not c.store.task_track("game", "B2")
    assert repair_event(c)["repair_slot_why"] == "no slot is free"
    assert c.store.task("game", "B2")["state"] != S.COMPLETE
