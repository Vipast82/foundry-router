"""NATIVE_OPERATOR_HELPERS 5: lane drift (lane_drift.py). A running lane is trial-merged with
the project branch (git merge-tree, no ref changes); real conflicts, not memory files, union
files or count pins, queue one next-session note telling the lane to merge the branch early,
as the operator did by hand on 2026-11-28."""

from __future__ import annotations

import json
import os

from foundry_coordinator import automation, lane_drift
from foundry_coordinator import states as S
from tests.coordinator.helpers import git
from tests.coordinator.test_slotfill import env


def commit(root, rel, text, msg):
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", msg)


def lane(tmp_path):
    c, P, clk = env(tmp_path, approve=("T2",))
    automation.set_live(P, "lane_drift_check", True)
    automation.set_live(P, "lane_drift_min_behind", 1)
    c.tracks.create(P, "t2", ["T2"])
    row = c.tracks.start(P, "t2", "victor")
    return c, P, clk, row


def notes(c):
    return [m for m in c.store.operator_messages() if m["action_id"].startswith("internal:drift:")]


def drift(c):
    return [e["detail"] if isinstance(e["detail"], dict) else json.loads(e["detail"])
            for e in c.store.events("game", 300) if e["kind"] == "lane_drift"]


def refs(root):
    return git(root, "for-each-ref", "--format=%(refname) %(objectname)")


def test_a_real_conflict_queues_one_note_and_changes_no_ref(tmp_path):
    c, P, clk, row = lane(tmp_path)
    root, wt = P.profile.workspace, row["worktree"]
    commit(wt, "src/b.txt", "lane version\n", "T2: lane")
    commit(root, "src/b.txt", "master version\n", "T1: master")
    before = (refs(root), git(root, "status", "--porcelain"), git(wt, "status", "--porcelain"))
    [got] = lane_drift.sweep(c, P, sync=True)
    assert got["real"] == ["src/b.txt"] and got["behind"] == 1 and got["queued"]
    assert (refs(root), git(root, "status", "--porcelain"), git(wt, "status", "--porcelain")) == before
    [m] = notes(c)
    assert m["task_id"] == "T2" and m["delivery"] == "next_session" and m["status"] == "queued"
    assert "`git merge main`" in m["text"] and "src/b.txt" in m["text"] and "Do not rebase" in m["text"]
    assert c.store.track("game", "t2")["data"]["drift"]["real"] == ["src/b.txt"]
    # the next check of the same set: not queued again (and not within the interval at all)
    clk.advance(61 * 60)
    [again] = lane_drift.sweep(c, P, sync=True)
    assert again["queued"] == "" and len(notes(c)) == 1
    assert drift(c)[0]["why_not"] == "this set of files was reported already"
    # a new set while the first note is still undelivered: no second note either
    commit(wt, "src/c.txt", "lane c\n", "T2: c")
    commit(root, "src/c.txt", "master c\n", "T1: c")
    clk.advance(61 * 60)
    [third] = lane_drift.sweep(c, P, sync=True)
    assert third["real"] == ["src/b.txt", "src/c.txt"] and third["queued"] == ""
    assert drift(c)[0]["why_not"] == "a drift note for this lane is not delivered yet"
    assert len(notes(c)) == 1


def test_a_new_file_in_the_set_after_delivery_is_a_new_note(tmp_path):
    c, P, clk, row = lane(tmp_path)
    root, wt = P.profile.workspace, row["worktree"]
    commit(wt, "src/b.txt", "lane\n", "T2: lane")
    commit(root, "src/b.txt", "master\n", "T1: master")
    lane_drift.sweep(c, P, sync=True)
    c.store.x("UPDATE operator_messages SET status='delivered'")
    clk.advance(61 * 60)
    [same] = lane_drift.sweep(c, P, sync=True)
    assert same["queued"] == "" and drift(c)[0]["why_not"] == "this set of files was reported already"
    commit(wt, "src/c.txt", "lane c\n", "T2: c")
    commit(root, "src/c.txt", "master c\n", "T1: c")
    clk.advance(61 * 60)
    [new] = lane_drift.sweep(c, P, sync=True)
    assert new["real"] == ["src/b.txt", "src/c.txt"] and new["queued"] and len(notes(c)) == 2


def test_memory_only_conflicts_and_clean_merges_queue_nothing(tmp_path):
    c, P, clk, row = lane(tmp_path)
    root, wt = P.profile.workspace, row["worktree"]
    commit(wt, "docs/memory/notes.md", "lane memory\n", "T2: memory")
    commit(root, "docs/memory/notes.md", "master memory\n", "T1: memory")
    commit(root, "src/other.txt", "only on master\n", "T1: other")
    [got] = lane_drift.sweep(c, P, sync=True)
    assert got["files"] == ["docs/memory/notes.md"] and got["real"] == [] and not got["queued"]
    assert notes(c) == []


def test_below_min_behind_or_switched_off_nothing_runs(tmp_path):
    c, P, clk, row = lane(tmp_path)
    root, wt = P.profile.workspace, row["worktree"]
    commit(wt, "src/b.txt", "lane\n", "T2: lane")
    commit(root, "src/b.txt", "master\n", "T1: master")
    automation.set_live(P, "lane_drift_min_behind", 5)
    [got] = lane_drift.sweep(c, P, sync=True)
    assert got["skipped"] and got["real"] == [] and notes(c) == []
    automation.set_live(P, "lane_drift_check", False)
    clk.advance(61 * 60)
    assert lane_drift.sweep(c, P, sync=True) == [] and notes(c) == []


def test_a_sprint_near_its_merge_gets_no_note(tmp_path):
    c, P, clk, row = lane(tmp_path)
    root, wt = P.profile.workspace, row["worktree"]
    commit(wt, "src/b.txt", "lane\n", "T2: lane")
    commit(root, "src/b.txt", "master\n", "T1: master")
    c.store.update_task("game", "T2", state=S.CLOSING)
    [got] = lane_drift.sweep(c, P, sync=True)
    assert got["real"] == ["src/b.txt"] and not got["queued"] and notes(c) == []
    assert "its merge handles it" in drift(c)[0]["why_not"]


def test_a_lane_on_a_slot_is_read_from_its_fetched_mirror(tmp_path):
    c, P, clk, row = lane(tmp_path)
    root, wt = P.profile.workspace, row["worktree"]
    commit(wt, "src/b.txt", "lane on the slot\n", "T2: lane")
    commit(root, "src/b.txt", "master\n", "T1: master")
    tip = git(wt, "rev-parse", "HEAD").strip()
    git(root, "update-ref", "refs/lanes/slot-1/t2", tip)
    git(wt, "reset", "-q", "--hard", "HEAD~1")                # the local branch no longer has it
    c.store.merge_track_data("game", "t2", host="slot-1")
    assert lane_drift.tip_ref(c.store.track("game", "t2")) == "refs/lanes/slot-1/t2"
    [got] = lane_drift.sweep(c, P, sync=True)
    assert got["real"] == ["src/b.txt"]


def test_the_background_sweep_writes_its_results_on_the_next_sweep(tmp_path):
    c, P, clk, row = lane(tmp_path)
    root, wt = P.profile.workspace, row["worktree"]
    commit(wt, "src/b.txt", "lane\n", "T2: lane")
    commit(root, "src/b.txt", "master\n", "T1: master")
    assert lane_drift.sweep(c, P) == []                          # started in a thread
    c._lane_drift["game"]["job"].join(60)
    clk.advance(61)
    [got] = lane_drift.sweep(c, P)
    assert got["real"] == ["src/b.txt"] and len(notes(c)) == 1
