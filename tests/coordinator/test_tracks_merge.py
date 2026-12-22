"""tracks/merge.py: a finished track merges only at a quiescent point of the
main sprint (rebase onto master, fast-forward, the project's checks on the
merged files in the main checkout, track_merged, worktree removed; the merge
commits are the coordinator's for the main sprint's scope checks); a rebase
conflict opens a decision; with finished work its timeout retries the merge, then keeps the
branch as a failed (re-requestable) track, never a stopped one; a red merge gate
fails the track with the findings; the operator can request the merge early."""

from __future__ import annotations

import os

import pytest

from foundry_coordinator import states as S
from foundry_coordinator.bookkeeping import KEY as COORD_COMMITS
from foundry_coordinator.tracks.manager import TrackError
from foundry_coordinator.tracks.merge import DECISION_DEFAULT
from tests.coordinator.helpers import (GIT_ENV, by_task, coordinator, git, make_repo,
                                       run_until,
                                       write_ok, write_profile)

TASKS = [
    {"id": "T1", "title": "main sprint", "spec": "Write src/a.txt.", "scope": ["src/a.txt"]},
    {"id": "T2", "title": "main sprint 2", "spec": "Write src/c.txt.", "scope": ["src/c.txt"]},
    {"id": "B1", "title": "track sprint", "spec": "Write art/b.txt.", "scope": ["art/b.txt"],
     "tags": ["needs:blender"]},
    {"id": "C1", "title": "conflicting sprint", "spec": "Write src/a.txt.", "scope": ["src/a.txt"]},
]
EXTRA = """
[automation]
max_agents = 2
decision_timeout_minutes = 30
"""


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def env(tmp_path, scripts=None, extra=EXTRA):
    root, _ = make_repo(tmp_path, "game", TASKS)
    prof = write_profile(tmp_path, "game", root, extra=extra, publish="none", review=False)
    clock = Clock()
    scripts = scripts or {"game": by_task({
        "T1": write_ok("src/a.txt"), "T2": write_ok("src/c.txt"), "B1": write_ok("art/b.txt"),
        "C1": write_ok("src/a.txt", "OK by C1")})}
    c = coordinator(tmp_path, [prof], scripts, clock=clock, max_writers=None)
    return c, c.projects["game"], clock, root


def events(c, kind):
    return [e for e in c.store.events("game", 300) if e["kind"] == kind]


def finish_track(c, P, name, sprints, limit=80):
    c.tracks.create(P, name, sprints)
    c.tracks.start(P, name, "victor")
    assert run_until(c, lambda: all(c.store.task("game", s)["state"] == S.COMPLETE
                                    for s in sprints), limit=limit)


def test_happy_path_merges_at_a_quiet_point_and_cleans_up(tmp_path):
    c, P, clock, root = env(tmp_path)
    base = git(root, "rev-parse", "main")
    finish_track(c, P, "blender", ["B1"])
    assert run_until(c, lambda: c.store.track("game", "blender")["state"] == "merged", limit=6)
    row = c.store.track("game", "blender")
    assert git(root, "rev-parse", "main") == row["merged_sha"] != base
    assert os.path.isfile(os.path.join(root, "art", "b.txt"))
    assert not os.path.isdir(row["worktree"]) and row["data"]["worktree_removed"]
    assert git(root, "rev-parse", "--verify", "refs/heads/track/blender")   # the branch stays
    assert row["data"]["merged_files"] == ["art/b.txt"]
    assert row["data"]["gate"]["result"] == "PASS" and row["data"]["gate"]["studio"] is False
    assert row["data"]["gate"]["checks"] == {"project-check": "PASS"}
    kinds = [e["kind"] for e in c.store.events("game", 300)]
    for k in ("track_rebased", "track_fast_forwarded", "track_merged", "track_worktree_removed"):
        assert k in kinds, k
    m = events(c, "track_merged")[0]["detail"]
    assert m["files"] == 1 and m["sprints"] == ["B1"] and m["gate"] == "PASS"
    assert git(root, "status", "--porcelain") == ""


def test_merge_waits_while_the_main_sprint_is_live_then_exempts_its_commits(tmp_path):
    c, P, clock, root = env(tmp_path)
    c.approve("game", "T1", [], "victor")
    c.tick()                                                     # T1 QUEUED -> READY
    c.tick()                                                     # T1 READY -> IMPLEMENTING
    assert c.store.task("game", "T1")["state"] == S.IMPLEMENTING
    c.tracks.create(P, "blender", ["B1"])
    c.tracks.start(P, "blender", "victor")
    # the scripted T1 session answers on its first poll; keep it "live" by
    # holding the task IMPLEMENTING: the track finishes and must wait
    main_sid = c.store.task("game", "T1")["session_id"]
    sess = c.projects["game"].client.sessions[main_sid]
    sess["pending"] = False                                      # never answers (busy)
    assert run_until(c, lambda: c.store.task("game", "B1")["state"] == S.COMPLETE, limit=60)
    for _ in range(3):
        c.tick()
    row = c.store.track("game", "blender")
    assert row["state"] == "merging" and row["data"]["merge_stage"] == "wait"
    assert "main sprint busy: T1 IMPLEMENTING" in row["data"]["merge_wait"]
    assert events(c, "track_merge_waiting")
    assert not os.path.isfile(os.path.join(root, "art", "b.txt"))
    # the main session finishes its turn: T1 moves on (VERIFYING...), still not quiet
    sess["pending"] = True
    assert run_until(c, lambda: c.store.task("game", "T1")["state"] == S.COMPLETE, limit=60)
    # quiet now: the merge lands; T1 is COMPLETE so nothing to exempt, but a
    # second main sprint queued before the merge gets the merge commits as the
    # coordinator's own (B1 only_coordinator)
    c.approve("game", "T2", [], "victor")
    assert run_until(c, lambda: c.store.track("game", "blender")["state"] == "merged", limit=10)
    shas = c.store.track("game", "blender")["data"]["merged_commits"]
    assert shas and set(shas) <= set(c.store.task("game", "T2")["data"].get(COORD_COMMITS) or [])
    assert run_until(c, lambda: c.store.task("game", "T2")["state"] == S.COMPLETE, limit=60)


def test_conflict_opens_a_decision_and_its_timeout_never_strands_finished_work(tmp_path):
    c, P, clock, root = env(tmp_path)
    c.tracks.create(P, "conf", ["C1"])
    c.tracks.start(P, "conf", "victor")
    # the main sprint changes the same file meanwhile
    c.approve("game", "T1", [], "victor")
    assert run_until(c, lambda: c.store.task("game", "T1")["state"] == S.COMPLETE
                     and c.store.task("game", "C1")["state"] == S.COMPLETE, limit=80)
    assert run_until(c, lambda: (c.store.track("game", "conf")["data"].get("decision") or {})
                     .get("status") == "open", limit=6)
    row = c.store.track("game", "conf")
    assert row["state"] == "merging" and row["data"]["conflict"]["files"] == ["src/a.txt"]
    d = row["data"]["decision"]
    assert d["default"] == DECISION_DEFAULT and d["deadline_ts"] == clock() + 30 * 60
    assert "src/a.txt" in d["question"]
    assert row["data"]["conflict"]["lead_repair"] == "no lead repair available"
    assert events(c, "track_conflict")[0]["detail"]["default"] == DECISION_DEFAULT
    # the worktree is left rebase-free (aborted) and master untouched by the track
    assert git(row["worktree"], "status", "--porcelain") == ""
    assert "OK by C1" not in open(os.path.join(root, "src", "a.txt")).read()
    with pytest.raises(TrackError, match="option must be"):
        c.tracks.merger.decide(P, "conf", "something else", "victor")
    # 2026-11-03: C1 is COMPLETE, so the timeout retries the merge (twice) instead of
    # stopping the track; the conflict comes back each time and reopens the decision
    from foundry_coordinator.tracks.merge import TIMEOUT_RETRIES
    for n in range(1, TIMEOUT_RETRIES + 1):
        clock.t += 31 * 60
        c.tick()
        assert c.store.track("game", "conf")["data"]["timeout_retries"] == n
        assert run_until(c, lambda: (c.store.track("game", "conf")["data"].get("decision") or {})
                         .get("status") == "open", limit=6)
        assert c.store.track("game", "conf")["state"] == "merging"
    assert len(events(c, "track_timeout_retry")) == TIMEOUT_RETRIES
    # then the branch is kept as a FAILED track (re-requestable), not stopped
    clock.t += 31 * 60
    c.tick()
    row = c.store.track("game", "conf")
    assert row["state"] == "failed" and row["data"]["decision"]["status"] == "answered"
    assert row["data"]["decision"]["by"] == "coordinator (decision timeout)"
    assert row["data"]["decision"]["answer"] == "keep the branch, no merge"
    assert os.path.isdir(row["worktree"])
    assert c.tracks.merger.request(P, "conf", "victor")["state"] == "merging"
    # never silently: the COMPLETE sprint whose work did not merge is named in an alert
    notes = [e for e in events(c, "operator_notice")
             if e["detail"].get("category") == "track_work_unmerged"]
    assert len(notes) == 1 and notes[0]["detail"]["unmerged_sprints"] == ["C1"]
    assert notes[0]["detail"]["alert_class"] == "self_repair_exhausted"


def test_conflict_decision_retry_after_the_operator_fixed_master(tmp_path):
    c, P, clock, root = env(tmp_path)
    c.tracks.create(P, "conf", ["C1"])
    c.tracks.start(P, "conf", "victor")
    c.approve("game", "T1", [], "victor")
    assert run_until(c, lambda: (c.store.track("game", "conf")["data"].get("decision") or {})
                     .get("status") == "open", limit=90)
    # the operator removes master's edit, then retries the merge
    git(root, "rm", "-q", "src/a.txt")
    git(root, "commit", "-q", "-m", "T1: drop src/a.txt for the track")
    row = c.tracks.merger.decide(P, "conf", "retry the merge", "victor")
    assert row["state"] == "merging" and row["data"]["merge_stage"] == "wait"
    assert run_until(c, lambda: c.store.track("game", "conf")["state"] == "merged", limit=8)
    assert "OK by C1" in open(os.path.join(root, "src", "a.txt")).read()


def test_a_red_merge_gate_fails_the_track_with_findings(tmp_path):
    c, P, clock, root = env(tmp_path)
    c.tracks.create(P, "blender", ["B1"])
    c.tracks.start(P, "blender", "victor")
    # master gains a file verify.py rejects (an operator commit); the track's own
    # checks in its worktree never see it, the merge result does
    os.makedirs(os.path.join(root, "src"), exist_ok=True)
    with open(os.path.join(root, "src", "a.txt"), "w") as f:
        f.write("not ok at all")
    git(root, "add", "src/a.txt")
    git(root, "commit", "-q", "-m", "T1: a bad file on master")
    assert run_until(c, lambda: c.store.task("game", "B1")["state"] == S.COMPLETE, limit=80)
    assert run_until(c, lambda: c.store.track("game", "blender")["state"] == "failed", limit=6)
    row = c.store.track("game", "blender")
    assert row["data"]["gate"]["result"] == "FAIL"
    assert "merge gate red" in row["data"]["failed"]["why"]
    assert row["data"]["gate"]["checks"] == {"project-check": "FAIL"}
    assert git(root, "rev-parse", "main") == row["data"]["merge_head"]   # landed, not reverted
    assert os.path.isdir(row["worktree"])
    # the operator may retry the merge gate after fixing master (every sprint is COMPLETE)
    row = c.tracks.merger.request(P, "blender", "victor")
    assert row["state"] == "merging" and row["data"]["merge_stage"] == "wait"


def test_a_retried_merge_re_runs_the_gate_on_the_files_it_brought(tmp_path):
    """2026-10-29 mv2-1: re-requested after a red check, the merge found its commits already
    on master (0 new files) and passed "no code files" without re-checking anything."""
    c, P, clock, root = env(tmp_path)
    c.tracks.create(P, "blender", ["B1"])
    c.tracks.start(P, "blender", "victor")
    os.makedirs(os.path.join(root, "src"), exist_ok=True)
    with open(os.path.join(root, "src", "a.txt"), "w") as f:
        f.write("not ok at all")
    git(root, "add", "src/a.txt")
    git(root, "commit", "-q", "-m", "T1: a bad file on master")
    assert run_until(c, lambda: c.store.task("game", "B1")["state"] == S.COMPLETE, limit=80)
    assert run_until(c, lambda: c.store.track("game", "blender")["state"] == "failed", limit=6)
    first = c.store.track("game", "blender")["data"]["merged_files"]
    assert first
    c.tracks.merger.request(P, "blender", "victor")      # nothing fixed: it must fail again
    assert run_until(c, lambda: c.store.track("game", "blender")["state"] in ("failed", "merged"),
                     limit=10)
    row = c.store.track("game", "blender")
    assert row["state"] == "failed" and row["data"]["merged_files"] == first


def test_merge_request_before_the_sprints_finish_is_refused_and_after_is_honored(tmp_path):
    c, P, clock, root = env(tmp_path)
    c.tracks.create(P, "blender", ["B1"])
    c.tracks.start(P, "blender", "victor")
    with pytest.raises(TrackError, match="not finished"):
        c.tracks.merger.request(P, "blender", "victor")
    assert run_until(c, lambda: c.store.track("game", "blender")["state"] == "merged", limit=60)
    with pytest.raises(TrackError, match="already merged"):
        c.tracks.merger.request(P, "blender", "victor")
    with pytest.raises(TrackError, match="no track"):
        c.tracks.merger.request(P, "nope", "victor")


def test_merge_waits_on_a_dirty_main_checkout(tmp_path):
    c, P, clock, root = env(tmp_path)
    c.tracks.create(P, "blender", ["B1"])
    c.tracks.start(P, "blender", "victor")
    # an operator's uncommitted edit of a TRACKED file (untracked files never block)
    with open(os.path.join(root, "tasks.json"), "a") as f:
        f.write(" ")
    assert run_until(c, lambda: c.store.task("game", "B1")["state"] == S.COMPLETE, limit=80)
    for _ in range(3):
        c.tick()
    row = c.store.track("game", "blender")
    assert row["state"] == "merging" and "uncommitted changes" in row["data"]["merge_wait"]
    git(root, "checkout", "--", "tasks.json")
    assert run_until(c, lambda: c.store.track("game", "blender")["state"] == "merged", limit=6)


def _track_that_merged_main(tmp_path):
    """A track whose sprint and the main sprint both changed src/a.txt; the track
    merged main and resolved it in its merge commit (what GF-NAME1 did)."""
    c, P, clock, root = env(tmp_path)
    row = c.tracks.create(P, "conf", ["C1"])
    wt = row["worktree"]
    os.makedirs(os.path.join(wt, "src"), exist_ok=True)
    open(os.path.join(wt, "src", "a.txt"), "w").write("track\n")
    git(wt, "add", "src/a.txt")
    git(wt, "commit", "-q", "--no-verify", "-m", "C1: track edit")
    os.makedirs(os.path.join(root, "src"), exist_ok=True)
    open(os.path.join(root, "src", "a.txt"), "w").write("main\n")
    git(root, "add", "src/a.txt")
    git(root, "commit", "-q", "--no-verify", "-m", "T1: main edit")
    import subprocess
    subprocess.run(["git", "-C", wt, "merge", "--no-edit", "main"], capture_output=True)
    open(os.path.join(wt, "src", "a.txt"), "w").write("main\ntrack\n")
    git(wt, "add", "src/a.txt")
    git(wt, "commit", "-q", "--no-verify", "--no-edit")
    return c, P, root, wt


def test_a_track_that_merged_main_is_not_rebased(tmp_path):
    """0.146.2: a rebase dropped the track's merge commit and replayed its edit over
    main, conflicting by construction (GF-NAME1, Lead case rc-bb1526ee)."""
    c, P, root, wt = _track_that_merged_main(tmp_path)
    c.tracks.merger._rebase(P, c.store.track("game", "conf"))
    row = c.store.track("game", "conf")
    assert not row["data"].get("conflict"), row["data"].get("conflict")
    assert events(c, "track_fast_forwarded")             # merged into main, no conflict
    assert events(c, "track_rebased")[-1]["detail"]["how"] == "none"
    assert open(os.path.join(root, "src", "a.txt")).read() == "main\ntrack\n"
    assert git(root, "rev-list", "--merges", "-n", "1", "main")       # the merge commit kept


def test_a_track_with_merge_commits_integrates_a_moved_main_by_merge(tmp_path):
    c, P, root, wt = _track_that_merged_main(tmp_path)
    open(os.path.join(root, "src", "c.txt"), "w").write("later main work\n")
    git(root, "add", "src/c.txt")
    git(root, "commit", "-q", "--no-verify", "-m", "T2: later main work")
    c.tracks.merger._rebase(P, c.store.track("game", "conf"))
    row = c.store.track("game", "conf")
    assert not row["data"].get("conflict"), row["data"].get("conflict")
    assert events(c, "track_rebased")[-1]["detail"]["how"] == "merge"
    assert events(c, "track_fast_forwarded")             # merged into main, no conflict
    assert open(os.path.join(root, "src", "a.txt")).read() == "main\ntrack\n"
    assert os.path.isfile(os.path.join(root, "src", "c.txt"))


def test_untracked_files_in_the_main_checkout_do_not_block_the_merge(tmp_path):
    """AU keeps permanent untracked files; the merge waited forever on them (GF-NAME1)."""
    c, P, clock, root = env(tmp_path)
    os.makedirs(os.path.join(root, ".kilo"), exist_ok=True)
    open(os.path.join(root, ".kilo", "TRIAL.md"), "w").write("local notes\n")
    assert c.tracks.merger._main_dirty(P) == []
    open(os.path.join(root, "verify.py"), "a").write("# tracked edit\n")
    assert c.tracks.merger._main_dirty(P) == ["verify.py"]


def test_memory_only_conflicts_are_merged_keeping_both_sides(tmp_path):
    """backend-1 / S57a 2026-10-28 replay: master and the track each appended a section to
    docs/memory/CONVENTIONS.md; the merge stopped and the timeout stopped the track. A
    conflict only in docs/memory/** keeps both sides and the rebase continues; any other
    conflicting file still aborts."""
    import subprocess
    from foundry_coordinator.tracks.merge import _resolve_memory_conflicts

    def g(*a):
        return subprocess.run(["git", "-C", str(tmp_path), *a], capture_output=True, text=True)
    g("init", "-q", "-b", "main"); g("config", "user.email", "t@t"); g("config", "user.name", "t")
    (tmp_path / "docs" / "memory").mkdir(parents=True)
    f = tmp_path / "docs" / "memory" / "CONVENTIONS.md"
    f.write_text("# Conventions\n")
    g("add", "-A"); g("commit", "-qm", "base")
    g("checkout", "-qb", "track")
    f.write_text("# Conventions\n## Tests: config pins\n- track note\n")
    g("commit", "-qam", "track note")
    g("checkout", "-q", "main")
    f.write_text("# Conventions\n## API surface\n- main note\n")
    g("commit", "-qam", "main note")
    g("checkout", "-q", "track")
    assert g("rebase", "main").returncode != 0
    assert _resolve_memory_conflicts(str(tmp_path), "rebase") is True
    text = f.read_text()
    assert "main note" in text and "track note" in text and "<<<<<<<" not in text
    assert g("status", "--porcelain").stdout.strip() == ""


def test_the_regression_index_count_conflict_is_resolved_with_the_real_count(tmp_path):
    """2026-11-16: every AU lane adds an index row and bumps the one count line in the
    Lune spec; each merge conflicted there and stopped (ORI-2 x3, FIN-5a1, FIN-3a). The spec
    hunk is resolved: master's comments and ids, plus the track's, count = real rows. When
    the index file itself conflicts the merge still stops for a human."""
    import subprocess
    from foundry_coordinator.tracks.merge import _resolve_memory_conflicts

    def g(*a):
        return subprocess.run(["git", "-C", str(tmp_path), *a], capture_output=True, text=True)

    def index(rows):
        body = "".join(f'    {{\n        id = "{r}",\n    }},\n' for r in rows)
        return "return {\n" + body + "}\n"

    def spec(notes, n, ids):
        return ("local T = {}\n" + "".join(f"        -- {x}\n" for x in notes) +
                f"        T.eq(\n            #index.entries,\n            {n},\n"
                f'            "entry count (' + " + ".join(ids) + ')"\n        )\nreturn T\n')
    g("init", "-q", "-b", "main"); g("config", "user.email", "t@t"); g("config", "user.name", "t")
    (tmp_path / "tests" / "lune" / "specs").mkdir(parents=True)
    ix = tmp_path / "tests" / "RegressionIndex.lua"
    sp = tmp_path / "tests" / "lune" / "specs" / "RegressionIndex.spec.luau"
    ix.write_text(index(["A", "B"]) + "\n\n\n\n-- tail\n")
    sp.write_text(spec(["B: + B (2)"], 2, ["A", "B"]))
    g("add", "-A"); g("commit", "-qm", "base")
    g("checkout", "-qb", "track")
    ix.write_text(index(["A", "B", "T1"]) + "\n\n\n\n-- tail\n")
    sp.write_text(spec(["B: + B (2)", "T: + T1 (3)"], 3, ["A", "B", "T1"]))
    g("commit", "-qam", "track row")
    g("checkout", "-q", "main")
    ix.write_text("-- head\n\n\n\n" + index(["A", "B", "M1", "M2"]) + "\n\n\n\n-- tail\n")
    sp.write_text(spec(["B: + B (2)", "M: + M1 + M2 (4)"], 4, ["A", "B", "M1", "M2"]))
    g("commit", "-qam", "main rows")
    g("checkout", "-q", "track")
    # 1. both sides appended rows at the same place: the index conflicts too -> a human
    assert g("merge", "--no-edit", "main").returncode != 0
    assert "tests/RegressionIndex.lua" in g("diff", "--name-only", "--diff-filter=U").stdout
    assert _resolve_memory_conflicts(str(tmp_path), "merge") is False
    g("merge", "--abort")
    # 2. the track's row sits far from master's (git merges the index): only the count
    many = [f"R{i}" for i in range(12)]
    g("checkout", "-q", "main")
    ix.write_text(index(["A", "B"] + many))
    sp.write_text(spec(["B: + B (2)"], 14, ["A", "B"] + many))
    g("commit", "-qam", "base 2")
    g("checkout", "-qb", "track2")
    ix.write_text(index(["A", "T1", "B"] + many))
    sp.write_text(spec(["B: + B (2)", "T: + T1 (15)"], 15, ["A", "B", "T1"] + many))
    g("commit", "-qam", "track2 row")
    g("checkout", "-q", "main")
    ix.write_text(index(["A", "B"] + many + ["M1", "M2"]))
    sp.write_text(spec(["B: + B (2)", "M: + M1 + M2 (16)"], 16, ["A", "B"] + many + ["M1", "M2"]))
    g("commit", "-qam", "main rows 2")
    g("checkout", "-q", "track2")
    assert g("merge", "--no-edit", "main").returncode != 0
    assert g("diff", "--name-only", "--diff-filter=U").stdout.split() == [
        "tests/lune/specs/RegressionIndex.spec.luau"]
    assert _resolve_memory_conflicts(str(tmp_path), "merge") is True
    assert ix.read_text().count('id = "') == 17
    text = sp.read_text()
    assert "<<<<<<<" not in text and "            17," in text
    assert "-- M: + M1 + M2 (16)" in text and "-- T: + T1 (15)" in text
    assert "+ M1 + M2 + T1)" in text
    assert g("status", "--porcelain").stdout.strip() == ""


def test_counted_spec_refuses_a_hunk_that_is_not_the_count():
    from foundry_coordinator.tracks.merge import counted_spec
    bad = "<<<<<<< HEAD\nlocal a = 1\n=======\nlocal a = 2\n>>>>>>> main\n"
    with pytest.raises(ValueError):
        counted_spec(bad, 3)


def test_a_stopped_track_whose_sprints_all_finished_can_still_merge(tmp_path):
    """2026-11-03: birds, poi and rt2 were stopped with every sprint COMPLETE; `tracks merge`
    refused them ("already stopped") and their work never reached master."""
    c, P, clock, root = env(tmp_path)
    c.tracks.create(P, "blender", ["B1"])
    c.tracks.start(P, "blender", "victor")
    # keep the main checkout busy so the finished track waits, then stop it
    c.approve("game", "T1", [], "victor")
    c.tick()
    c.tick()
    sess = c.projects["game"].client.sessions[c.store.task("game", "T1")["session_id"]]
    sess["pending"] = False
    assert run_until(c, lambda: c.store.task("game", "B1")["state"] == S.COMPLETE, limit=80)
    c.tracks.stop(P, "blender", "victor", "test")
    assert c.store.track("game", "blender")["state"] == "stopped"
    row = c.tracks.merger.request(P, "blender", "victor")
    assert row["state"] == "merging" and row["data"]["merge_stage"] == "wait"
    assert "stopped" not in row["data"]
    sess["pending"] = True
    assert run_until(c, lambda: c.store.track("game", "blender")["state"] == "merged", limit=80)
    assert os.path.isfile(os.path.join(root, "art", "b.txt"))


def test_a_stopped_track_with_unfinished_sprints_stays_stopped(tmp_path):
    c, P, clock, root = env(tmp_path)
    c.approve("game", "T1", [], "victor")
    c.tick()
    c.tick()
    sess = c.projects["game"].client.sessions[c.store.task("game", "T1")["session_id"]]
    sess["pending"] = False
    c.tracks.create(P, "blender", ["B1"])
    c.tracks.start(P, "blender", "victor")
    c.tracks.stop(P, "blender", "victor", "test")
    with pytest.raises(TrackError, match="stopped with unfinished"):
        c.tracks.merger.request(P, "blender", "victor")


def test_state_table_conflicts_merge_rows_without_duplicates(tmp_path):
    """2026-11-03 copy1 / rt2: each side added its sprint's row to docs/progress/STATE.md and
    the merge needed a Lead repair session. Rows from both sides are kept; a row both sides
    changed appears once (the track's); a conflict in any other file still aborts."""
    import subprocess
    from foundry_coordinator.tracks.merge import _resolve_memory_conflicts, union_safe

    def g(*a):
        return subprocess.run(["git", "-C", str(tmp_path), *a], capture_output=True, text=True)
    g("init", "-q", "-b", "main"); g("config", "user.email", "t@t"); g("config", "user.name", "t")
    (tmp_path / "docs" / "progress").mkdir(parents=True)
    f = tmp_path / "docs" / "progress" / "STATE.md"
    head = "| Sprint | Status |\n|---|---|\n| S1 | DONE |\n| X | open |\n"
    f.write_text(head)
    g("add", "-A"); g("commit", "-qm", "base")
    g("checkout", "-qb", "track")
    f.write_text(head.replace("| X | open |", "| X | track view |") + "| T9 | DONE |\n")
    g("commit", "-qam", "track row")
    g("checkout", "-q", "main")
    f.write_text(head.replace("| X | open |", "| X | main view |") + "| M7 | DONE |\n")
    g("commit", "-qam", "main row")
    g("checkout", "-q", "track")
    assert g("rebase", "main").returncode != 0
    assert _resolve_memory_conflicts(str(tmp_path), "rebase") is True
    text = f.read_text()
    assert "| M7 | DONE |" in text and "| T9 | DONE |" in text and "<<<<<<<" not in text
    assert text.count("| X |") == 1 and "| X | track view |" in text
    assert g("status", "--porcelain").stdout.strip() == ""
    assert union_safe("docs\\progress\\STATE.md") and not union_safe("docs/design/ASSET_LEDGER.md")


def test_a_rebase_that_fails_without_a_conflict_opens_the_decision_not_a_loop(tmp_path):
    """v0.181.294: `git rebase master` failing for a reason other than a conflict
    (here an untracked file in the track worktree that master now tracks) counted as
    "memory conflicts resolved"; the ff then failed and the track went rebase -> ff ->
    wait on every tick. It must reach the conflict decision with git's message."""
    c, P, clock, root = env(tmp_path)
    c.tracks.create(P, "blender", ["B1"])
    c.tracks.start(P, "blender", "victor")
    with open(os.path.join(root, "tasks.json"), "a") as f:     # hold the merge back
        f.write(" ")
    assert run_until(c, lambda: c.store.task("game", "B1")["state"] == S.COMPLETE, limit=80)
    for _ in range(2):
        c.tick()
    wt = c.store.track("game", "blender")["worktree"]
    # master moves: an operator commits newfile.txt on main
    with open(os.path.join(root, "newfile.txt"), "w") as f:
        f.write("on master\n")
    git(root, "add", "--", "newfile.txt")
    git(root, "commit", "-m", "operator: new file", "--", "newfile.txt")
    # the track worktree holds an untracked file at that path
    with open(os.path.join(wt, "newfile.txt"), "w") as f:
        f.write("untracked in the track\n")
    git(root, "checkout", "--", "tasks.json")
    assert run_until(c, lambda: (c.store.track("game", "blender")["data"].get("decision")
                                 or {}).get("status") == "open", limit=6)
    assert events(c, "track_ff_retry") == []
    assert not os.path.isdir(os.path.join(wt, ".git", "rebase-merge"))


def test_integrated_is_false_while_a_rebase_is_in_progress(tmp_path):
    from foundry_coordinator.tracks.merge import _integrated, _unmerged
    root, _ = make_repo(tmp_path, "g", TASKS)
    base = git(root, "rev-parse", "HEAD")
    git(root, "checkout", "-b", "side")
    with open(os.path.join(root, "f.txt"), "w") as f:
        f.write("side\n")
    git(root, "add", "f.txt")
    git(root, "commit", "-m", "side")
    git(root, "checkout", "main")
    with open(os.path.join(root, "f.txt"), "w") as f:
        f.write("main\n")
    git(root, "add", "f.txt")
    git(root, "commit", "-m", "main")
    git(root, "checkout", "side")
    import subprocess
    subprocess.run(["git", "-C", str(root), "rebase", "main"], capture_output=True, env=GIT_ENV)
    assert _unmerged(str(root)) == ["f.txt"]
    assert _integrated(str(root), "refs/heads/main") is False      # stopped mid-rebase
    subprocess.run(["git", "-C", str(root), "rebase", "--abort"], capture_output=True, env=GIT_ENV)
    assert _integrated(str(root), "refs/heads/main") is False      # main not in side
    assert _integrated(str(root), base) is True
