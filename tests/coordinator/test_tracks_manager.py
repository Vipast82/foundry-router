"""tracks/manager.py + the engine hooks: a track is a git worktree and branch
under <workspace>/.tracks/<name>; sprints queued on it run in that worktree
(their commits land on track/<name>, the main checkout never moves);
max_agents is a live [automation] setting (the main sprint counts first, a
track takes slot 1+); states planned/running/merging/merged/stopped/failed with
track_* events; the kilo.jsonc fallback copy; the CLI `tracks analyze`."""

from __future__ import annotations

import json
import os

import pytest

from foundry_coordinator import automation
from foundry_coordinator import states as S
from foundry_coordinator.automation import get as auto_get
from foundry_coordinator.tracks.manager import TrackError
from tests.coordinator.helpers import (by_task, coordinator, git, make_repo, run_until,
                                       write_ok, write_profile)

TASKS = [
    {"id": "T1", "title": "main sprint", "spec": "Write src/a.txt.", "scope": ["src/a.txt"]},
    {"id": "B1", "title": "blender sprint", "spec": "Write art/b.txt.", "scope": ["art/b.txt"],
     "tags": ["needs:blender"]},
    {"id": "B2", "title": "blender sprint 2", "spec": "Write art/b2.txt.", "scope": ["art/b2.txt"],
     "deps": ["B1"], "tags": ["needs:blender"]},
    {"id": "A1", "title": "audio sprint", "spec": "Write docs/a.txt.", "scope": ["docs/a.txt"],
     "tags": ["needs:audio"]},
    {"id": "X1", "title": "shares a file with T1", "spec": "Write src/a.txt.",
     "scope": ["src/a.txt", "src/x.txt"]},
]
EXTRA = """
[automation]
max_agents = 1
"""


def env(tmp_path, extra=EXTRA, scripts=None, max_writers=None):
    root, remote = make_repo(tmp_path, "game", TASKS,
                             extra_files={"kilo.jsonc": '{"mcp": {}}\n'})
    prof = write_profile(tmp_path, "game", root, extra=extra, publish="none", review=False)
    scripts = scripts or {"game": by_task({
        "T1": write_ok("src/a.txt"), "B1": write_ok("art/b.txt"), "B2": write_ok("art/b2.txt"),
        "A1": write_ok("docs/a.txt"), "X1": write_ok("src/x.txt")})}
    c = coordinator(tmp_path, [prof], scripts, max_writers=max_writers)
    return c, c.projects["game"], root


def tracks_events(c, kind=None):
    return [e for e in c.store.events("game", 200)
            if e["kind"].startswith("track") and (kind is None or e["kind"] == kind)]


# ------------------------------------------------------------------ creation

def test_a_track_bound_to_a_slot_always_needs_studio(tmp_path):
    """2026-11-01: AS-F04 / AS-J06 ran on tracks bound to slot-1 with needs `blender` alone,
    so their kilo.jsonc kept the Studio MCP off and the sessions had no Studio tools."""
    c, P, root = env(tmp_path)
    P.profile.raw.setdefault("slots", {})["slot-1"] = {"container": "studio-slot"}
    row = c.tracks.create(P, "blender", ["B1", "B2"], actor="victor", slot="slot-1")
    assert row["needs"] == ["studio", "blender"] and row["data"]["slot"] == "slot-1"
    plain = c.tracks.create(P, "audio", ["A1"], actor="victor")
    assert "studio" not in plain["needs"]                     # no slot: unchanged


def test_create_makes_a_worktree_and_branch_under_dot_tracks(tmp_path):
    c, P, root = env(tmp_path)
    row = c.tracks.create(P, "blender", ["B1", "B2"], actor="victor")
    assert row["state"] == "planned" and row["kind"] == "parallel"
    assert row["branch"] == "track/blender" and row["sprints"] == ["B1", "B2"]
    assert row["needs"] == ["blender"]                        # from the task tags
    wt = row["worktree"]
    assert os.path.isdir(wt) and os.path.normcase(wt).startswith(
        os.path.normcase(os.path.join(os.path.realpath(root), ".tracks")))
    assert git(wt, "rev-parse", "--abbrev-ref", "HEAD") == "track/blender"
    assert git(wt, "rev-parse", "HEAD") == row["base_sha"] == git(root, "rev-parse", "main")
    # the kilo.jsonc fallback copy (no services.track_kilo_config here)
    assert os.path.isfile(os.path.join(wt, "kilo.jsonc"))
    assert row["data"]["kilo_config"].endswith("kilo.jsonc")
    # .tracks/ is excluded, so the main checkout stays clean
    assert git(root, "status", "--porcelain") == ""
    assert tracks_events(c, "track_created")[0]["detail"]["sprints"] == ["B1", "B2"]
    # the main project's Project and the track Project differ only in workspace/branch
    TP = c.tracks.track_project(P, row)
    assert TP.id == "game" and TP.profile.workspace == wt and TP.profile.branch == "track/blender"
    assert TP.profile.resources == ["blender"] and TP.profile.publish == {"mode": "none"}
    assert c.tracks.is_track(TP) and not c.tracks.is_track(P)


def test_set_needs_rewrites_the_track_and_records_it(tmp_path):
    """2026-10-28 assets-local: started with blender only, so Media_Gen stayed off; the
    operator adds images (and audio) to a running track."""
    c, P, root = env(tmp_path)
    c.tracks.create(P, "blender", ["B1", "B2"], actor="victor")
    row = c.tracks.set_needs(P, "blender", ["blender", "textures", "bogus"], "victor")
    assert row["needs"] == ["blender", "images"]
    assert row["data"]["kilo_config"].endswith("kilo.jsonc")
    assert tracks_events(c, "track_needs_changed")[0]["detail"]["needs"] == ["blender", "images"]
    import pytest
    from foundry_coordinator.tracks.manager import TrackError
    with pytest.raises(TrackError):
        c.tracks.set_needs(P, "blender", ["bogus"], "victor")


def test_create_refuses_bad_names_unknown_sprints_and_duplicates(tmp_path):
    c, P, _ = env(tmp_path)
    with pytest.raises(TrackError, match="track name"):
        c.tracks.create(P, "Bad Name", ["B1"])
    with pytest.raises(TrackError, match="sprint ZZ"):
        c.tracks.create(P, "z", ["ZZ"])
    with pytest.raises(TrackError, match="at least one sprint"):
        c.tracks.create(P, "empty", [])
    c.tracks.create(P, "blender", ["B1"])
    with pytest.raises(TrackError, match="already exists"):
        c.tracks.create(P, "blender", ["B2"])
    c.approve("game", "A1", [], "victor")
    c.store.update_task("game", "A1", attempt=1)        # started: it stays on main (v0.181.2)
    with pytest.raises(TrackError, match="already QUEUED on the main checkout"):
        c.tracks.create(P, "audio", ["A1"])


# ------------------------------------------------------------------ running on a track

def test_a_track_sprint_runs_in_the_worktree_and_master_does_not_move(tmp_path):
    c, P, root = env(tmp_path, extra="\n[automation]\nmax_agents = 2\n")
    assert c.max_writers == 2
    base = git(root, "rev-parse", "main")
    c.tracks.create(P, "blender", ["B1", "B2"], actor="victor")
    row = c.tracks.start(P, "blender", "victor")
    assert row["state"] == "running" and row["current_sprint"] == "B1"
    assert c.store.task_track("game", "B1") == "blender"
    assert c.store.queue_entry("game", "B2")["deps"] == ["B1"]   # a chain
    assert run_until(c, lambda: c.store.task("game", "B2")["state"] == S.COMPLETE, limit=80)
    wt = row["worktree"]
    assert os.path.isfile(os.path.join(wt, "art", "b2.txt"))
    assert not os.path.exists(os.path.join(root, "art", "b.txt"))
    assert git(root, "rev-parse", "main") == base                # main never moved
    assert len(git(wt, "log", "--oneline", f"{base}..HEAD").splitlines()) == 2
    # finished: the track waits to merge at the main sprint's next quiet point
    c.tick()
    row = c.store.track("game", "blender")
    assert row["state"] in ("merging", "merged")
    assert tracks_events(c, "track_ready_to_merge")


def test_a_sprint_cancelled_off_main_is_reopened_onto_the_track(tmp_path):
    """2026-10-29 HK-STORE1: cancelled off the main queue to move it onto a track, it was
    accepted but stayed CANCELLED and the track failed at its first tick."""
    c, P, _ = env(tmp_path, extra=chr(10).join(["", "[automation]", "max_agents = 2", ""]))
    c.approve("game", "A1", [], "victor")
    c.cancel("game", "A1", "move to a track")
    c.tracks.create(P, "audio", ["A1"], actor="victor")
    c.tracks.start(P, "audio", "victor")
    t = c.store.task("game", "A1")
    assert t["state"] == S.QUEUED and int(t["attempt"] or 0) == 0
    assert c.store.task_track("game", "A1") == "audio"
    c.tick()
    assert c.store.track("game", "audio")["state"] != "failed"
    assert run_until(c, lambda: c.store.task("game", "A1")["state"] == S.COMPLETE, limit=60)


def test_max_agents_one_keeps_a_track_sprint_waiting_and_a_live_change_lets_it_run(tmp_path):
    c, P, _ = env(tmp_path)                                    # max_agents = 1
    c.tracks.create(P, "blender", ["B1"])
    c.tracks.start(P, "blender", "victor")
    c.approve("game", "T1", [], "victor")
    for _ in range(4):
        c.tick()
    b1 = c.store.task("game", "B1")
    assert b1["state"] == S.READY and "writer slot" in (b1["next_action"] or "")
    # 0.144.3: the note names the live cap and, with no slot held, why a track waits
    assert ("max_agents 1" in b1["next_action"]
            or "a track needs max_agents 2 or more (now 1" in b1["next_action"])
    assert c.store.task("game", "T1")["state"] not in (S.QUEUED, S.READY)   # main went first
    # the chat raises the cap live: no restart, no profile reload
    assert c.tracks.set_max_agents(P, 2, "victor") == 2
    assert auto_get(P, "max_agents") == 2 and c.max_writers == 2
    assert c.store.meta("max_agents:game") == "2"
    assert run_until(c, lambda: c.store.task("game", "B1")["state"] == S.COMPLETE, limit=60)
    ev = [e for e in c.store.events("game", 100) if e["kind"] == "max_agents_changed"][0]
    assert ev["detail"] == {"from": 1, "to": 2, "actor": "victor", "override": False}
    with pytest.raises(TrackError):
        c.tracks.set_max_agents(P, 0, "victor")


def test_the_flag_overrides_the_setting_and_a_track_never_takes_slot_zero(tmp_path):
    c, P, _ = env(tmp_path, extra="\n[automation]\nmax_agents = 3\n", max_writers=2)
    assert c.max_writers == 2 and c.tracks.status(P)["max_agents_override"] == 2
    row = c.tracks.create(P, "blender", ["B1"])
    TP = c.tracks.track_project(P, row)
    assert list(c.tracks.writer_slots(TP)) == [1] and list(c.tracks.writer_slots(P)) == [0, 1]


def test_restart_keeps_the_chat_set_max_agents(tmp_path):
    c, P, _ = env(tmp_path)
    c.tracks.set_max_agents(P, 3, "victor")
    store_path = c.store.path
    c2 = coordinator(tmp_path, [tmp_path / "profiles" / "game" / "project.toml"],
                     {"game": by_task({})}, store_path=store_path, max_writers=None)
    assert c2.max_writers == 3
    # the CLI flag still overrides a stored value
    c3 = coordinator(tmp_path, [tmp_path / "profiles" / "game" / "project.toml"],
                     {"game": by_task({})}, store_path=store_path, max_writers=1)
    assert c3.max_writers == 1


def test_a_cap_set_from_another_process_reaches_the_running_coordinator(tmp_path):
    """2026-11-09: `tracks set-max-agents` from the CLI wrote the store, but the running
    coordinator kept its in-memory 4 and started VQ-13 on a track at a cap of 1."""
    c, P, _ = env(tmp_path, extra="\n[automation]\nmax_agents = 4\n")
    assert c.max_writers == 4
    cli = coordinator(tmp_path, [tmp_path / "profiles" / "game" / "project.toml"],
                      {"game": by_task({})}, store_path=c.store.path, max_writers=None)
    cli.tracks.set_max_agents(cli.projects["game"], 1, "victor")
    assert c.max_writers == 1                                 # no restart needed
    row = c.tracks.create(P, "blender", ["B1"])
    assert list(c.tracks.writer_slots(c.tracks.track_project(P, row))) == []


# ------------------------------------------------------------------ stop / fail

def test_stop_cancels_the_running_sprint_and_keeps_the_worktree(tmp_path):
    c, P, root = env(tmp_path, extra="\n[automation]\nmax_agents = 2\n")
    c.tracks.create(P, "blender", ["B1", "B2"])
    c.tracks.start(P, "blender", "victor")
    assert run_until(c, lambda: c.store.task("game", "B1")["state"] == S.IMPLEMENTING, limit=10)
    row = c.tracks.stop(P, "blender", "victor", "not now")
    assert row["state"] == "stopped" and row["data"]["stopped"]["reason"] == "not now"
    assert c.store.task("game", "B1")["state"] == S.CANCELLED
    assert c.store.task("game", "B2")["state"] in (S.CANCELLED, S.QUEUED, S.BLOCKED)
    assert os.path.isdir(row["worktree"])                       # kept for inspection
    assert not [l for l in c.store.locks() if l["task_id"] == "track:blender"]
    ev = tracks_events(c, "track_stopped")[0]["detail"]
    assert ev["cancelled"] == ["B1", "B2"] and ev["actor"] == "victor"   # the queued one too
    with pytest.raises(TrackError, match="already stopped"):
        c.tracks.stop(P, "blender")
    # the stopped track's task runs with the main project again (no live track)
    assert c.tracks.project_for(P, {"task_id": "B1"}) is P


def test_a_failed_sprint_fails_the_track(tmp_path):
    def boom(ctx):
        return {"final": '```coordinator-report\n{"status": "BLOCKED", "blocker": "no"}\n```'}
    c, P, _ = env(tmp_path, extra="\n[automation]\nmax_agents = 2\n",
                  scripts={"game": by_task({"B1": boom})})
    c.tracks.create(P, "blender", ["B1"])
    c.tracks.start(P, "blender", "victor")
    assert run_until(c, lambda: c.store.task("game", "B1")["state"] == S.BLOCKED, limit=20)
    c.cancel("game", "B1", "give up", "victor")
    c.tick()
    row = c.store.track("game", "blender")
    assert row["state"] == "failed" and "B1 CANCELLED" in row["data"]["failed"]["why"]
    assert tracks_events(c, "track_failed")


# ------------------------------------------------------------------ analysis / proposal

def test_analyze_and_propose_through_the_manager_and_start_plan(tmp_path):
    c, P, _ = env(tmp_path, extra="\n[automation]\nmax_agents = 3\n")
    c.approve("game", "T1", [], "victor")
    c.tick()                                                     # T1 is the main sprint
    an = c.tracks.analyze(P)
    assert an["tracks"][0]["kind"] == "main" and "T1" in an["tracks"][0]["sprints"]
    assert "X1" in an["tracks"][0]["sprints"]                   # shares src/a.txt with T1
    plan = c.tracks.propose(P, actor="victor")
    assert plan["max_agents"] == 3 and plan["agents"] == 3
    names = sorted(t["name"] for t in plan["tracks"])
    assert names == ["a1", "b1"] and plan["plan_id"].startswith("trp-")
    assert c.tracks.plan(plan["plan_id"])["project"] == "game"
    rows = c.tracks.start_plan(P, plan["plan_id"], "victor")
    assert sorted(r["name"] for r in rows) == ["a1", "b1"]
    assert all(r["state"] == "running" for r in rows)
    assert c.store.task_track("game", "B2") == "b1"
    with pytest.raises(TrackError, match="already started"):
        c.tracks.start_plan(P, plan["plan_id"], "victor")
    with pytest.raises(TrackError, match="no proposal"):
        c.tracks.start_plan(P, "trp-nope", "victor")
    st = c.tracks.status(P)
    assert {t["name"] for t in st["tracks"]} == {"a1", "b1"}
    assert st["main"]["sprint"] == "T1" and st["max_agents"] == 3
    b1 = next(t for t in st["tracks"] if t["name"] == "b1")
    assert [s["task_id"] for s in b1["sprints"]] == ["B1", "B2"]


def test_cli_tracks_analyze_prints_and_status_json(tmp_path, capsys):
    from foundry_coordinator import cli
    c, P, _ = env(tmp_path)
    rc = cli._tracks(c, type("A", (), {"tcmd": "analyze", "project": "game", "json": False})())
    out = capsys.readouterr().out
    assert rc == 0 and "main" in out and "t1" in out and "max_agents 1" in out
    rc = cli._tracks(c, type("A", (), {"tcmd": "status", "project": "game", "json": True})())
    st = json.loads(capsys.readouterr().out)
    assert rc == 0 and st["max_agents"] == 1 and st["tracks"] == []
    rc = cli._tracks(c, type("A", (), {"tcmd": "stop", "project": "game", "name": "nope",
                                       "reason": "", "by": "v"})())
    assert rc == 2 and "no track nope" in capsys.readouterr().err


def test_a_sprint_cancelled_before_it_started_leaves_the_track(tmp_path):
    """2026-10-29: MV2-1 was cancelled while it waited behind MV2-0 on track gpt-2; the track
    failed and MV2-0 was moved off its worktree mid-sprint. Now the never-started sprint is
    dropped and the track carries on."""
    c, P, root = env(tmp_path, extra="\n[automation]\nmax_agents = 2\n")
    c.tracks.create(P, "blender", ["B1", "B2"])
    c.tracks.start(P, "blender", "victor")
    assert run_until(c, lambda: c.store.task("game", "B1")["state"] == S.IMPLEMENTING, limit=10)
    c.cancel("game", "B2", "queued by mistake")
    c.tick()
    row = c.store.track("game", "blender")
    assert row["state"] == "running" and row["sprints"] == ["B1"]
    assert tracks_events(c, "track_sprints_dropped")[0]["detail"]["sprints"] == ["B2"]
    assert not tracks_events(c, "track_failed")


def test_a_main_sprint_waiting_for_the_gpu_goes_first(tmp_path):
    """2026-10-29: AS-R5 (main, local) waited for `gpu` held by the assets-2 track; the main
    checkout sat idle. A track sprint does not take the GPU while a main sprint waits for it."""
    c, P, _ = env(tmp_path, extra="\n[automation]\nmax_agents = 3\n".replace("\n", "\n"))
    c.tracks.create(P, "blender", ["B1"], actor="victor")
    c.tracks.start(P, "blender", "victor")
    c.approve("game", "T1", [], "victor")
    b1 = c.store.task("game", "B1")
    TP = c.tracks.project_for(P, b1)
    c.store.update_task("game", "T1", next_action="waiting for gpu (held by game/B1)")
    got = c._acquire(TP, b1, ["gpu"])
    assert got and got["task_id"] == "T1" and "gpu" not in c.store.holds("game", "B1")
    c.store.update_task("game", "T1", next_action="implement session working")
    assert c._acquire(TP, b1, ["gpu"]) is None and "gpu" in c.store.holds("game", "B1")


def test_a_cancelled_main_sprints_gpu_note_holds_nobody_back(tmp_path):
    """v0.181.294: the note survives cancel; a cancelled main sprint still waiting
    "for gpu" held every gpu track sprint back with no end."""
    c, P, _ = env(tmp_path, extra="\n[automation]\nmax_agents = 3\n")
    c.tracks.create(P, "blender", ["B1"], actor="victor")
    c.tracks.start(P, "blender", "victor")
    c.approve("game", "T1", [], "victor")
    b1 = c.store.task("game", "B1")
    TP = c.tracks.project_for(P, b1)
    c.store.update_task("game", "T1", next_action="waiting for gpu (held by game/B1)")
    c.cancel("game", "T1", "not now")
    assert c.store.task("game", "T1")["next_action"].startswith("waiting for gpu")
    assert c._acquire(TP, b1, ["gpu"]) is None and "gpu" in c.store.holds("game", "B1")


def test_the_merge_gate_owns_studio_check_items_and_capture_obligations():
    """2026-10-29 MV2-5 / S52: a missing `gate:MV2-5` evidence item (no path) and a capture
    obligation (capture:<png> + the png path) were demanded of track sprints."""
    from foundry_coordinator.tracks.manager import TrackManager
    owns = TrackManager.merge_gate_owns_item
    assert owns({"title": "gate:MV2-5", "status": "missing", "path": ""})
    assert owns({"title": "suite:MV2_5 tally", "status": "missing"})
    assert owns({"path": "docs/progress/MV2-5_EVIDENCE_RAW.log"})
    assert not owns({"title": "lune", "path": "docs/progress/MV2-5_PLAN.md"})


def test_a_track_sprint_owes_its_visual_approval_to_the_merge(tmp_path):
    """2026-10-29 S52: visual approval ran on a track sprint (no Studio, no frames) and sent it
    back; it is owed at the merge's Studio batch."""
    from types import SimpleNamespace as NS
    c, P, _ = env(tmp_path, extra="\n[automation]\nmax_agents = 2\n".replace("\n", "\n"))
    c.tracks.create(P, "blender", ["B1"], actor="victor")
    c.tracks.start(P, "blender", "victor")
    b1 = c.store.task("game", "B1")
    TP = c.tracks.project_for(P, b1)
    rule = NS(stage="after_close", match="*", kind="visual", artifacts=[])
    TP.profile.approvals = [rule]
    P.profile.approvals = [rule]
    spec = NS(tags=["visual"], task_id="B1")
    assert c._approvals_needed(TP, b1, spec, "after_close", "rev") == []
    assert c.store.task("game", "B1")["data"].get("visual_owed_at_merge")
    t1 = {"task_id": "T1", "data": {}}
    c.approve("game", "T1", [], "victor")
    assert c._approvals_needed(P, c.store.task("game", "T1"), NS(tags=["visual"], task_id="T1"),
                               "after_close", "rev") == ["visual"]


def test_a_track_review_asking_only_for_studio_evidence_is_an_approval(tmp_path):
    """2026-10-29 MV2-5: five review rounds demanding the Studio gate line on a track."""
    c, P, _ = env(tmp_path, extra="\n[automation]\nmax_agents = 2\n".replace("\n", "\n"))
    c.tracks.create(P, "blender", ["B1"], actor="victor")
    c.tracks.start(P, "blender", "victor")
    b1 = c.store.task("game", "B1")
    TP = c.tracks.project_for(P, b1)
    owed = {"verdict": "CHANGES_REQUIRED", "review_id": "r1", "result": {"findings": [
        {"severity": "blocker", "file": "docs/progress/B1_EVIDENCE_RAW.log",
         "message": "The BUILD contract requires GATE B1 PASS in the evidence log"}]}}
    assert c._track_review_owed_only(TP, b1, owed)["verdict"] == "APPROVED"
    real = {"verdict": "CHANGES_REQUIRED", "review_id": "r2", "result": {"findings": [
        {"severity": "major", "file": "art/b.txt", "message": "wrong value on line 3"},
        {"severity": "blocker", "file": "docs/progress/B1_EVIDENCE_RAW.log",
         "message": "no GATE B1 PASS"}]}}
    assert c._track_review_owed_only(TP, b1, real)["verdict"] == "CHANGES_REQUIRED"
    assert c._track_review_owed_only(P, b1, owed)["verdict"] == "CHANGES_REQUIRED"   # main


def test_a_main_close_runs_on_frontier_while_the_gpu_is_taken(tmp_path):
    """2026-10-29 AS-R5: a docs-only CLOSE waited 28 min for `gpu` held by an asset track."""
    c, P, _ = env(tmp_path, extra="\n[automation]\nmax_agents = 2\n".replace("\n", "\n"))
    c.approve("game", "T1", [], "victor")
    t = c.store.task("game", "T1")
    P.profile.roles["implementer"] = "Frontier-Persona"
    P.profile.raw.setdefault("training", {})["local_personas"] = ["Local-Persona"]
    assert c._closeout_frontier(P, t, ["gpu"]) == ""            # GPU free: its own persona
    c.store.acquire(["gpu"], "game", "B1")
    assert c._closeout_frontier(P, t, ["gpu"]) == "Frontier-Persona"
    assert c._closeout_frontier(P, t, ["writer:0"]) == ""       # not a local sprint
    P.profile.roles["implementer"] = "Local-Persona"
    assert c._closeout_frontier(P, t, ["gpu"]) == ""            # no frontier default


def test_a_track_review_arguing_only_about_the_deferral_is_an_approval(tmp_path):
    """2026-10-29 MV2-5 (11 reviews): the reviewer asked for 'an explicit coordinator decision'
    and for Studio spike numbers; both are the merge gate's on a track."""
    c, P, _ = env(tmp_path, extra="\n[automation]\nmax_agents = 2\n".replace("\n", "\n"))
    c.tracks.create(P, "blender", ["B1"], actor="victor")
    c.tracks.start(P, "blender", "victor")
    b1 = c.store.task("game", "B1")
    TP = c.tracks.project_for(P, b1)
    rev = {"verdict": "CHANGES_REQUIRED", "review_id": "r3", "result": {
        "findings": [{"severity": "minor", "file": "docs/progress/B1_PLAN.md",
                      "message": "The note is self-asserted; it is not a coordinator decision"}],
        "required_repairs": ["Fill the SPIKE doc from measured numbers or obtain an explicit "
                             "decision to defer the measurement"]}}
    assert c._track_review_owed_only(TP, b1, rev)["verdict"] == "APPROVED"


def test_a_never_started_main_sprint_moves_onto_a_track_without_cancelling(tmp_path):
    """2026-11-02 vfx-2: moving AS-V08..V12 onto a track meant cancelling them first;
    AS-D18 and S53 saw a CANCELLED dependency, stopped BLOCKED and opened two Lead cases.
    A never-started sprint (QUEUED / READY, attempt 0) now moves as it is: its deps stay,
    its dependents never see a CANCELLED dependency. A started sprint is still refused."""
    c, P, _ = env(tmp_path, extra=chr(10).join(["", "[automation]", "max_agents = 2", ""]))
    c.approve("game", "A1", [], "victor")
    c.approve("game", "X1", ["A1"], "victor")                  # a main sprint depending on it
    c.store.update_task("game", "A1", state=S.READY)           # deps met, waiting its turn
    c.tracks.create(P, "audio", ["A1"], actor="victor")
    c.tracks.start(P, "audio", "victor")
    t = c.store.task("game", "A1")
    assert t["state"] == S.QUEUED and c.store.task_track("game", "A1") == "audio"
    assert [e for e in c.store.events("game", 50) if e["kind"] == "moved_to_track"]
    assert c.store.queue_entry("game", "X1")["deps"] == ["A1"]
    c.tick()
    assert c.store.task("game", "X1")["state"] != S.BLOCKED
    assert c.store.track("game", "audio")["state"] != "failed"
    assert run_until(c, lambda: c.store.task("game", "A1")["state"] == S.COMPLETE, limit=60)
    # a sprint that already ran a session is not moved
    c.approve("game", "B1", [], "victor")
    c.store.update_task("game", "B1", state=S.READY, attempt=1, sessions=1)
    with pytest.raises(TrackError, match="never-started"):
        c.tracks.create(P, "blender", ["B1"], actor="victor")


def test_a_started_ready_sprint_moves_only_with_move_started_and_no_live_session(tmp_path):
    """2026-11-20 FIN-4a: a main-line sprint that had run sessions waited READY behind FIN-2c
    for the main checkout while two slots were idle. `--move-started` moves it when it is
    READY and its last session has ended; a live session still refuses."""
    c, P, _ = env(tmp_path, extra=chr(10).join(["", "[automation]", "max_agents = 2", ""]))
    c.approve("game", "B1", [], "victor")
    c.store.update_task("game", "B1", state=S.READY, attempt=4, sessions=12, session_id="s-old")
    c.store.x("INSERT INTO sessions (session_id, project_id, task_id, status, created_ts, "
              "ended_ts, data) VALUES ('s-old','game','B1','ended',1,2,'{}')")
    c.tracks.move_started = frozenset({"B1"})
    c.tracks.create(P, "fin4a", ["B1"], actor="operator")
    c.tracks.start(P, "fin4a", "operator")
    assert c.store.task_track("game", "B1") == "fin4a"
    assert c.store.task("game", "B1")["state"] == S.QUEUED
    c.approve("game", "X1", [], "victor")
    c.store.update_task("game", "X1", state=S.READY, attempt=1, sessions=1, session_id="s-live")
    c.store.x("INSERT INTO sessions (session_id, project_id, task_id, status, created_ts, data) "
              "VALUES ('s-live','game','X1','working',1,'{}')")
    c.tracks.move_started = frozenset({"X1"})
    with pytest.raises(TrackError, match="never-started"):
        c.tracks.create(P, "other", ["X1"], actor="operator")


def test_a_slotless_studio_track_takes_the_workstation_studio_rows():
    """v0.181.74: vr-c (no slot, needs studio) ran ASSET_CHECK play sessions in the
    workstation Studio while BAL-1 held it; its sessions now take the main Studio rows.
    A slot-bound track, or one that does not need Studio, takes none."""
    from types import SimpleNamespace
    from foundry_coordinator.tracks.manager import TrackManager
    prof = SimpleNamespace(resources=["studio:victor-workstation", "rojo:34872"], fast_lane={})
    base = {"worktree": "w", "branch": "track/x"}
    f = TrackManager._track_fields
    assert f(prof, {**base, "needs": ["studio", "blender"], "data": {}})["resources"] == [
        "blender", "studio:victor-workstation", "rojo:34872"]
    assert f(prof, {**base, "needs": ["studio", "blender"],
                    "data": {"slot": "slot-1"}})["resources"] == ["blender"]
    assert f(prof, {**base, "needs": ["blender"], "data": {}})["resources"] == ["blender"]


# ------------------------------------------------------------------ v0.181.389

SKIP = "max_agents_skip_gate_waits"                            # v0.181.395: off by default


def test_a_sprint_that_waits_in_its_gate_is_not_counted_against_the_cap(tmp_path):
    c, P, _ = env(tmp_path)                                    # max_agents = 1
    automation.set_live(P, SKIP, True)
    row = c.tracks.create(P, "blender", ["B1"])
    TP = c.tracks.track_project(P, row)
    for tid in ("T1", "B1", "A1"):
        c.approve("game", tid, [], "operator")
    assert c.store.acquire(["writer:0"], "game", "T1") is None
    c.store.update_task("game", "T1", state=S.IMPLEMENTING)
    b1 = c.store.task("game", "B1")
    assert c.tracks.agents_running() == 1 and list(c.tracks.writer_slots(TP)) == []
    assert c._acquire(TP, b1, [], writer=True) == {"resource": "writer"}
    # T1's session asks for its Studio run and waits for it (for Studio, or for the run)
    for waits in ({"pending": {"kind": "gate"}}, {"run": {"pid": 1}}):
        c.store.merge_data("game", "T1", studio_calls=waits)
        assert c.tracks.waiting_in_a_gate() == 1 and c.tracks.agents_running() == 0
        assert list(c.tracks.writer_slots(TP)) == [1] and list(c.tracks.writer_slots(P)) == [0, 1]
    assert c.tracks.status(P)["waiting_in_a_gate"] == 1
    assert c._acquire(TP, b1, [], writer=True) is None         # B1 starts meanwhile
    assert "writer:1" in c.store.holds("game", "B1")
    # the run is back: T1 goes on with the seat it kept; both count, and no third one starts
    c.store.merge_data("game", "T1", studio_calls={})
    assert c.tracks.waiting_in_a_gate() == 0 and c.tracks.agents_running() == 2
    assert "writer:0" in c.store.holds("game", "T1")
    a1 = c.store.task("game", "A1")
    assert c._acquire(P, a1, [], writer=True) == {"resource": "writer"}
    assert "max_agents 1" in (c.store.task("game", "A1")["next_action"] or "")


def test_only_a_working_sprints_own_run_counts_as_waiting_in_a_gate(tmp_path):
    c, P, _ = env(tmp_path)
    automation.set_live(P, SKIP, True)
    c.approve("game", "T1", [], "operator")
    assert c.store.acquire(["writer:0"], "game", "T1") is None
    c.store.merge_data("game", "T1", studio_calls={"run": {"pid": 1}})
    for state in (S.VERIFYING, S.BLOCKED, S.REVIEWING):       # a record left from before
        c.store.update_task("game", "T1", state=state)
        assert c.tracks.waiting_in_a_gate() == 0 and c.tracks.agents_running() == 1
    c.store.update_task("game", "T1", state=S.IMPLEMENTING)
    assert c.tracks.waiting_in_a_gate() == 1
    c.store.release("game", "T1", ["writer:0"])               # no seat held: nothing to lend
    assert c.tracks.waiting_in_a_gate() == 0 and c.tracks.agents_running() == 0


def test_the_cap_is_by_count_also_after_seats_past_it_were_taken(tmp_path):
    """Two sprints at work is the cap. A waits in its gate, C starts on a seat past the cap,
    A's run comes back, B ends: A and C are at work, so D does not start on B's seat."""
    c, P, _ = env(tmp_path, extra="\n[automation]\nmax_agents = 2\nmax_agents_skip_gate_waits = true\n")
    for tid in ("T1", "A1", "X1", "B1"):
        c.approve("game", tid, [], "operator")
    assert c.store.acquire(["writer:0"], "game", "T1") is None          # A
    assert c.store.acquire(["writer:1"], "game", "A1") is None          # B
    c.store.update_task("game", "T1", state=S.IMPLEMENTING)
    c.store.update_task("game", "A1", state=S.IMPLEMENTING)
    x1 = c.store.task("game", "X1")
    assert c._acquire(P, x1, [], writer=True) == {"resource": "writer"}
    c.store.merge_data("game", "T1", studio_calls={"run": {"pid": 1}})  # A waits in its gate
    assert c._acquire(P, x1, [], writer=True) is None                   # C takes a third seat
    assert "writer:2" in c.store.holds("game", "X1")
    c.store.merge_data("game", "T1", studio_calls={})                   # A's run is back
    assert c.tracks.agents_running() == 3
    c.store.release("game", "A1", ["writer:1"])                         # B ends
    assert c.tracks.agents_running() == 2 and list(c.tracks.writer_slots(P)) == []
    b1 = c.store.task("game", "B1")
    assert c._acquire(P, b1, [], writer=True) == {"resource": "writer"}  # D waits
    c.store.release("game", "X1", ["writer:2"])                         # C ends: one seat again
    assert c._acquire(P, b1, [], writer=True) is None


# ------------------------------------------------------------------ v0.181.395

def _two_at_work_one_in_its_gate(c, P):
    """max_agents 2: T1 (seat 0) waits for its Studio run, A1 (seat 1) is at work."""
    for tid in ("T1", "A1", "X1", "B1"):
        c.approve("game", tid, [], "operator")
    for i, tid in enumerate(("T1", "A1")):
        assert c.store.acquire([f"writer:{i}"], "game", tid) is None
        c.store.update_task("game", tid, state=S.IMPLEMENTING)
    c.store.merge_data("game", "T1", studio_calls={"run": {"pid": 1}})


def test_by_default_a_sprint_that_waits_in_its_gate_is_counted_and_keeps_its_seat(tmp_path):
    """As up to v0.181.388: every place that asks gives the same answer."""
    from foundry_coordinator import slotfill
    c, P, _ = env(tmp_path, extra="\n[automation]\nmax_agents = 2\n")
    assert c.tracks.setting(P, SKIP) is False
    _two_at_work_one_in_its_gate(c, P)
    st = c.tracks.status(P)
    assert (st["agents_running"], st["waiting_in_a_gate"]) == (2, 0)
    assert c.tracks.agents_running() == 2 and list(c.tracks.writer_slots(P)) == []
    x1 = c.store.task("game", "X1")
    assert c._acquire(P, x1, [], writer=True) == {"resource": "writer"}
    note = c.store.task("game", "X1")["next_action"]
    assert "max_agents 2" in note and "not counted" not in note
    row = c.tracks.create(P, "blender", ["B1"])
    TP = c.tracks.track_project(P, row)
    assert list(c.tracks.writer_slots(TP)) == []
    assert c._acquire(TP, c.store.task("game", "B1"), [], writer=True) == {"resource": "writer"}
    # the slot auto-fill asks the same count
    with pytest.MonkeyPatch.context() as m:
        m.setattr(slotfill, "free_slots", lambda c, P: ["slot-1"])
        assert slotfill.state(c, P)["why"] == "max_agents 2 is in use"
    # a sprint that ends frees a seat, as ever; the waiting one still has its own
    c.store.release("game", "A1", ["writer:1"])
    assert list(c.tracks.writer_slots(P)) == [0, 1] and list(c.tracks.writer_slots(TP)) == [1]
    assert c._acquire(P, x1, [], writer=True) is None
    assert "writer:1" in c.store.holds("game", "X1") and "writer:0" in c.store.holds("game", "T1")


def test_switched_on_while_a_sprint_waits_lets_the_next_one_start(tmp_path):
    from foundry_coordinator import slotfill
    c, P, _ = env(tmp_path, extra="\n[automation]\nmax_agents = 2\n")
    _two_at_work_one_in_its_gate(c, P)
    x1 = c.store.task("game", "X1")
    assert c._acquire(P, x1, [], writer=True) == {"resource": "writer"}
    automation.set_live(P, SKIP, True)
    st = c.tracks.status(P)
    assert (st["agents_running"], st["waiting_in_a_gate"]) == (1, 1)
    with pytest.MonkeyPatch.context() as m:
        m.setattr(slotfill, "free_slots", lambda c, P: ["slot-1"])
        why = slotfill.state(c, P)["why"]
        assert "is in use" not in why and not why.startswith("not read")
    assert c._acquire(P, x1, [], writer=True) is None
    assert "writer:2" in c.store.holds("game", "X1")
    assert c._acquire(P, c.store.task("game", "B1"), [], writer=True) == {"resource": "writer"}
    assert "not counted: 1 waiting in a gate" in c.store.task("game", "B1")["next_action"]


def test_switched_off_over_the_cap_stops_nothing_and_starts_nothing_until_under_it(tmp_path):
    c, P, _ = env(tmp_path, extra="\n[automation]\nmax_agents = 2\nmax_agents_skip_gate_waits = true\n")
    _two_at_work_one_in_its_gate(c, P)
    x1, b1 = c.store.task("game", "X1"), c.store.task("game", "B1")
    assert c._acquire(P, x1, [], writer=True) is None                   # a third one, past the cap
    c.store.update_task("game", "X1", state=S.IMPLEMENTING)
    automation.set_live(P, SKIP, False)
    # all three keep their seats and their state, and a seat already held is not asked again
    assert c.tracks.agents_running() == 3 and c.tracks.status(P)["waiting_in_a_gate"] == 0
    for tid, seat in (("T1", 0), ("A1", 1), ("X1", 2)):
        assert f"writer:{seat}" in c.store.holds("game", tid)
        assert c.store.task("game", tid)["state"] == S.IMPLEMENTING
        assert c._acquire(P, c.store.task("game", tid), [], writer=True) is None
    assert c._acquire(P, b1, [], writer=True) == {"resource": "writer"}
    c.store.release("game", "A1", ["writer:1"])                         # two left: still the cap,
    assert list(c.tracks.writer_slots(P)) == []                         # though seat 1 is free
    assert c._acquire(P, b1, [], writer=True) == {"resource": "writer"}
    c.store.release("game", "T1", ["writer:0"])                         # one left, on seat 2
    assert c.tracks.agents_running() == 1 and c._acquire(P, b1, [], writer=True) is None
    assert "writer:0" in c.store.holds("game", "B1") and list(c.tracks.writer_slots(P)) == []


def test_a_cap_lowered_to_the_number_at_work_holds_the_main_checkout_too(tmp_path):
    """With the setting off all along: the one place where the count differs from v0.181.388."""
    c, P, _ = env(tmp_path, extra="\n[automation]\nmax_agents = 3\n")
    for tid in ("T1", "A1", "X1"):
        c.approve("game", tid, [], "operator")
    for i, tid in ((1, "A1"), (2, "X1")):
        assert c.store.acquire([f"writer:{i}"], "game", tid) is None
    t1 = c.store.task("game", "T1")
    assert list(c.tracks.writer_slots(P)) == [0, 1, 2]
    automation.set_live(P, "max_agents", 2)
    assert list(c.tracks.writer_slots(P)) == []                 # seat 0 is free, the count is not
    assert c._acquire(P, t1, [], writer=True) == {"resource": "writer"}
    c.store.release("game", "X1", ["writer:2"])
    assert c._acquire(P, t1, [], writer=True) is None and "writer:0" in c.store.holds("game", "T1")


def test_a_tracks_own_sprint_that_waits_is_judged_by_the_main_projects_setting(tmp_path):
    c, P, _ = env(tmp_path, extra="\n[automation]\nmax_agents = 2\n")
    row = c.tracks.create(P, "blender", ["B1"])
    TP = c.tracks.track_project(P, row)
    c.approve("game", "B1", [], "operator")
    assert c._acquire(TP, c.store.task("game", "B1"), [], writer=True) is None
    c.store.update_task("game", "B1", state=S.IMPLEMENTING)
    c.store.merge_data("game", "B1", studio_calls={"pending": {"kind": "gate"}})
    assert c.tracks.waiting_in_a_gate() == 0 and c.tracks.agents_running() == 1
    automation.set_live(P, SKIP, True)
    assert c.tracks.waiting_in_a_gate() == 1 and c.tracks.agents_running() == 0


def test_each_sprint_is_counted_by_its_own_projects_setting_and_unread_is_off(tmp_path):
    c, P, _ = env(tmp_path, extra="\n[automation]\nmax_agents = 2\nmax_agents_skip_gate_waits = true\n")
    _two_at_work_one_in_its_gate(c, P)
    assert c.tracks.waiting_in_a_gate() == 1
    c.store.x("UPDATE locks SET project_id='gone' WHERE resource='writer:0'")   # no such project here
    assert c.tracks.waiting_in_a_gate() == 0 and c.tracks.agents_running() == 2
    c.store.x("UPDATE locks SET project_id='game' WHERE resource='writer:0'")
    with pytest.MonkeyPatch.context() as m:
        def broken(P, key):
            raise ValueError("the profile cannot be read")
        m.setattr(c.tracks, "setting", broken)
        assert c.tracks.waiting_in_a_gate() == 0
    assert c.tracks.waiting_in_a_gate() == 1


def test_two_projects_with_different_settings_are_counted_each_by_its_own(tmp_path):
    from types import SimpleNamespace
    c, P, _ = env(tmp_path, extra="\n[automation]\nmax_agents = 2\n")
    _two_at_work_one_in_its_gate(c, P)
    other = SimpleNamespace(id="other", profile=SimpleNamespace(raw={"automation": {SKIP: True}}))
    c.projects["other"] = other
    real = c.store.task
    waits = {"state": S.IMPLEMENTING, "data": {"studio_calls": {"run": {"pid": 2}}}}
    with pytest.MonkeyPatch.context() as m:
        m.setattr(c.store, "task", lambda pid, tid: waits if pid == "other" else real(pid, tid))
        c.store.x("INSERT INTO locks (resource, project_id, task_id, acquired_ts) VALUES ('writer:5','other','O1',1)")
        assert c.tracks.waiting_in_a_gate() == 1 and c.tracks.agents_running() == 2     # only the other's
        automation.set_live(P, SKIP, True)
        assert c.tracks.waiting_in_a_gate() == 2 and c.tracks.agents_running() == 1
        other.profile.raw = {"automation": {SKIP: False}}
        automation._CACHE.clear()
        assert c.tracks.waiting_in_a_gate() == 1                                        # only this one's


def test_the_counting_setting_has_its_field_and_is_saved_through_the_pages_route(client):
    from foundry_automation import schema
    assert schema.AUTOMATION_DEFAULTS[SKIP] is False
    assert "more sprints than" in schema._AUTO_DESC[SKIP] and schema.find_field(f"automation.{SKIP}") is not None
    hdr = {"X-Foundry-Automation": "1", "X-Foundry-Actor": "a"}
    url = "/admin/api/automation/projects/animaluprising/"
    d = client.get(url + "draft").json()
    assert not ((d["doc"].get("settings") or {}).get("automation") or {}).get(SKIP)
    d["doc"].setdefault("settings", {}).setdefault("automation", {})[SKIP] = True
    r = client.put(url + "draft", json={"doc": d["doc"], "etag": d["etag"]}, headers=hdr)
    assert r.status_code == 200, r.text
    doc = client.get(url + "draft").json()["doc"]
    assert doc["settings"]["automation"][SKIP] is True
    ok = client.post(url + "validate", json={"doc": doc}, headers=hdr).json()
    assert not [e for e in ok["errors"] if SKIP in json.dumps(e)]
    doc["settings"]["automation"][SKIP] = "sometimes"
    bad = client.post(url + "validate", json={"doc": doc}, headers=hdr).json()
    assert bad["ok"] is False and [e for e in bad["errors"] if SKIP in json.dumps(e)]
