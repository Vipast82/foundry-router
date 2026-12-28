"""v0.181.372: work that runs side by side (tracks, repo changes, slots) and must not lose,
mix up or wrongly accept anything. Real git repositories; one coordinator with its fakes."""

import io
import json
import os
import subprocess
import sys
import tarfile
import threading
import time
from types import SimpleNamespace

import pytest

from foundry_coordinator import build_rerun, model_calls, prep_queue as PQ
from foundry_coordinator import slot_blender as SB
from foundry_coordinator import slots
from foundry_coordinator import states as S
from foundry_coordinator import workstation_gate as WG
from foundry_coordinator.adapters.git import GitError, Workspace
from foundry_coordinator.tracks import merge as M
from foundry_coordinator.tracks.manager import TrackError
from tests.coordinator.helpers import git, run_until
from tests.coordinator.test_merge_files_v368 import gated  # noqa: F401 (fixture)
from tests.coordinator.test_prep_queue import game, land, make_patch  # noqa: F401
from tests.coordinator.test_tracks_merge import env, events, finish_track
from tests.coordinator.test_workstation_gate import _coord


def put(root, rel, data):
    p = os.path.join(str(root), *rel.split("/"))
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as f:
        f.write(data if isinstance(data, bytes) else data.encode("utf-8"))


def commit(root, msg, *a):
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", msg, *a)
    return git(root, "rev-parse", "HEAD")


# -------------------------------------------------- a dependency whose work is not on main

@pytest.mark.parametrize("state", ["failed", "stopped"])
def test_work_left_on_a_track_that_ended_holds_its_dependents(tmp_path, state):
    c, P, clock, root = env(tmp_path)
    finish_track(c, P, "blender", ["B1"])
    row = c.store.track("game", "blender")
    c.store.update_track("game", "blender", state=state)
    b1 = c.store.task("game", "B1")
    assert b1["state"] == S.COMPLETE and not c.tracks.delivered(P, b1)
    assert c._dep_unmerged_track(P, b1, "T2") == "blender"
    # merged by hand: the work is there, whatever the track says
    git(root, "merge", "-q", "--ff-only", row["branch"])
    assert c.tracks.delivered(P, b1)
    assert c._dep_unmerged_track(P, b1, "T2") == ""


def test_a_sprint_behind_a_failed_track_is_told_once_and_the_owner_can_let_it_go_on(tmp_path):
    from foundry_coordinator import control as K
    c, P, clock, root = env(tmp_path)
    finish_track(c, P, "blender", ["B1"])
    b1 = c.store.task("game", "B1")
    told = lambda: [e["detail"] for e in c.store.events("game", 400)           # noqa: E731
                    if e["kind"] == "operator_notice" and "track_not_merged" in str(e["detail"])]
    assert c._dep_unmerged_track(P, b1, "T2") == "blender" and not told()      # it still merges
    c.store.update_track("game", "blender", state="failed")
    for _ in range(3):
        assert c._dep_unmerged_track(P, b1, "T2") == "blender"
    assert len(told()) == 1 and "Retry merge" in str(told()[0]) and "T2" in str(told()[0])
    # squashed onto main by hand: git sees no ancestor, the owner says so
    with pytest.raises(TrackError):
        c.tracks.merger.decide(P, "nosuch", M.ON_MAIN_ALREADY, "victor")
    c.tracks.merger.decide(P, "blender", M.ON_MAIN_ALREADY, "victor")
    assert c.tracks.delivered(P, b1) and c._dep_unmerged_track(P, b1, "T2") == ""
    c.store.update_track("game", "blender", state="merging")
    with pytest.raises(TrackError, match="only a failed or stopped"):
        c.tracks.merger.decide(P, "blender", M.ON_MAIN_ALREADY, "victor")
    # the page's button sends the very words the coordinator knows
    here = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    with open(os.path.join(here, "foundry_router", "ui", "static", "automation.html"),
              encoding="utf-8") as f:
        assert f'data-opt="{M.ON_MAIN_ALREADY}"' in f.read()
    assert "track_merge" in K.TRACK_KINDS


def test_two_dependencies_on_one_failed_track_are_told_once_each(tmp_path):
    c, P, clock, root = env(tmp_path)
    finish_track(c, P, "blender", ["B1", "C1"])
    c.store.update_track("game", "blender", state="failed")
    for _ in range(4):
        for dep in ("B1", "C1"):
            assert c._dep_unmerged_track(P, c.store.task("game", dep), "T2") == "blender"
    rows = [e for e in c.store.events("game", 400) if e["kind"] == "operator_notice"]
    assert len(rows) == 2


def test_the_mark_already_on_main_can_be_taken_back_and_a_new_merge_drops_it(tmp_path):
    c, P, clock, root = env(tmp_path)
    finish_track(c, P, "blender", ["B1"])
    b1, mg = c.store.task("game", "B1"), c.tracks.merger
    c.store.update_track("game", "blender", state="failed")
    mg.decide(P, "blender", M.ON_MAIN_ALREADY, "victor")
    assert c.tracks.delivered(P, b1)
    mg.decide(P, "blender", M.NOT_ON_MAIN, "victor")
    assert not c.tracks.delivered(P, b1)
    mg.decide(P, "blender", M.ON_MAIN_ALREADY, "victor")
    mg.request(P, "blender", "victor")
    c.store.update_track("game", "blender", state="failed")      # that merge failed too
    assert not c.tracks.delivered(P, b1)
    here = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    with open(os.path.join(here, "foundry_router", "ui", "static", "automation.html"),
              encoding="utf-8") as f:
        assert f'data-opt="{M.NOT_ON_MAIN}"' in f.read()


def test_files_left_in_main_stop_the_gate_and_the_owner_is_told_once(tmp_path, monkeypatch):
    c, P, clock, root = env(tmp_path)
    finish_track(c, P, "blender", ["B1"])
    mg, started = c.tracks.merger, []
    monkeypatch.setattr(mg, "_bg_verify", lambda *a: (started.append(1), ("running", None))[1])
    monkeypatch.setattr(mg, "_carried", lambda *a: False)
    monkeypatch.setattr(mg, "_merged_files", lambda *a: ["src/b.txt"])
    merging(c, merge_stage="gate", gate={}, merge_bg=None)
    row = lambda: c.store.track("game", "blender")                             # noqa: E731
    told = lambda: [e for e in c.store.events("game", 400)                     # noqa: E731
                    if e["kind"] == "operator_notice" and "uncommitted" in str(e["detail"])]
    left = ["src/a.txt"]
    monkeypatch.setattr(mg, "_main_dirty", lambda P_: left)
    mg._gate(P, row())
    assert not started and not told()
    clock.t += M.FF_BLOCKED_ALERT_S + 1
    for _ in range(3):
        mg._gate(P, row())
    assert not started and len(told()) == 1 and "src/a.txt" in str(told()[0]["detail"])
    left[:] = ["docs/notes.md"]                                  # no gate reads the documents
    mg._gate(P, row())
    assert started == [1] and not row()["data"].get("main_dirty")


@pytest.mark.parametrize("data,holds", [({"merge_stage": "gate"}, True),
                                        ({"merge_stage": "gate", "gate_wait": "wrong_place"}, False),
                                        ({"merge_stage": "gate", "main_dirty": 5.0}, False),
                                        ({"merge_stage": "gate_running"}, False)])
def test_a_gate_that_waits_long_goes_before_new_main_sprints(tmp_path, data, holds):
    """It needs a quiet main, so back-to-back main sprints kept it waiting for ever. One that
    waits for a person holds nobody up."""
    c, P, clock, root = env(tmp_path)
    finish_track(c, P, "blender", ["B1"])
    merging(c, **{"merge_wait_since": clock.t, **data})
    assert c._landing_drain(P) == ""
    clock.t += 31 * 60
    assert bool(c._landing_drain(P)) is holds


def test_a_gate_that_waited_does_not_start_on_files_a_main_sprint_is_writing(tmp_path, monkeypatch):
    c, P, clock, root = env(tmp_path)
    finish_track(c, P, "blender", ["B1"])
    mg, started = c.tracks.merger, []
    monkeypatch.setattr(mg, "_bg_verify", lambda *a: (started.append(1), ("running", None))[1])
    monkeypatch.setattr(mg, "_studio_gate", lambda *a: False)
    monkeypatch.setattr(mg, "_carried", lambda *a: False)
    monkeypatch.setattr(mg, "_merged_files", lambda *a: ["src/b.txt"])
    merging(c, merge_stage="gate", gate={}, merge_bg=None)
    row = lambda: c.store.track("game", "blender")                             # noqa: E731
    monkeypatch.setattr(c.tracks, "main_quiescent", lambda P_: (False, "main sprint busy: T1"))
    mg._gate(P, row())
    assert not started and "T1" in row()["data"]["merge_wait"]
    monkeypatch.setattr(c.tracks, "main_quiescent", lambda P_: (True, ""))
    put(root, "src/a.txt", "half written\n")
    monkeypatch.setattr(mg, "_main_dirty", lambda P_: ["src/a.txt"])
    mg._gate(P, row())
    assert not started and "src/a.txt" in row()["data"]["merge_wait"]
    monkeypatch.setattr(mg, "_main_dirty", lambda P_: [])
    mg._gate(P, row())
    assert started == [1]


def test_a_sprint_of_a_failed_track_counts_as_a_main_sprint(tmp_path):
    c, P, clock, root = env(tmp_path)
    c.tracks.create(P, "blender", ["B1"])
    c.tracks.start(P, "blender", "victor")
    assert run_until(c, lambda: c.store.task("game", "B1")["state"] == S.IMPLEMENTING, limit=20)
    ids = lambda rows: {t["task_id"] for t in rows}              # noqa: E731
    assert "B1" not in ids(c.tracks.main_tasks(P))
    c.store.update_track("game", "blender", state="failed")
    assert "B1" in ids(c.tracks.main_tasks(P)) and "B1" in ids(c.tracks.resources.main_tasks(P))
    assert c.tracks.project_for(P, c.store.task("game", "B1")) is P
    quiet, why = c.tracks.main_quiescent(P)
    assert not quiet and "B1" in why


# ------------------------------------------------------------------------- merge attempts

def merging(c, **data):
    row = c.store.track("game", "blender")
    return c.store.update_track("game", "blender", state="merging", data={**row["data"], **data})


def test_a_second_merge_request_never_leaves_the_first_ones_gate_behind(tmp_path, monkeypatch):
    c, P, clock, root = env(tmp_path)
    finish_track(c, P, "blender", ["B1"])
    mg = c.tracks.merger
    ended, freed = [], []
    real = mg.abort
    monkeypatch.setattr(mg, "abort", lambda P_, r, why: (ended.append(why), real(P_, r, why)))
    monkeypatch.setattr(c.tracks.resources, "release_studio",
                        lambda P_, n, why: freed.append(n))
    # a gate that runs: refused, nothing touched
    merging(c, merge_stage="gate_running", gate={"pid": os.getpid(), "result": ""})
    with pytest.raises(TrackError, match="merge gate runs"):
        mg.request(P, "blender", "victor")
    assert not ended and c.store.track("game", "blender")["data"]["merge_stage"] == "gate_running"
    # every other stage: the old attempt ends first, its Studio lease goes back
    for stage in ("wait", "studio_batch", "gate", "ff"):
        merging(c, merge_stage=stage, gate={}, studio_batch=None)
        ended.clear(), freed.clear()
        mg.request(P, "blender", "victor")
        assert len(ended) == 1 and freed == ["blender"], stage
        assert c.store.track("game", "blender")["data"].get("merge_stage") in (None, "", "wait",
                                                                               "rebase")


def test_main_stays_put_while_a_merge_gate_runs_in_studio(tmp_path):
    c, P, clock, root = env(tmp_path)
    finish_track(c, P, "blender", ["B1"])
    merging(c, merge_stage="gate_running", gate={"pid": os.getpid()})
    assert c.tracks.merger.checks_busy(P) == "blender"
    ok, why = PQ.safe_point(c, P)
    assert not ok and "blender" in why
    merging(c, merge_stage="gate", gate={}, merge_bg=None)       # it only waits: main is free
    assert c.tracks.merger.checks_busy(P) == ""


def test_the_gate_looks_for_its_verdict_at_the_head_it_starts_on(tmp_path):
    c, P, clock, root = env(tmp_path)
    finish_track(c, P, "blender", ["B1"])
    was = git(root, "rev-parse", "HEAD")
    merging(c, merge_stage="gate", merge_head=was, gate_retry_at=0)
    put(root, "src/z.txt", "a repo change landed while the gate waited\n")
    now = commit(root, "prep: z")
    row = c.tracks.merger._bind_head(P, c.store.track("game", "blender"))
    assert row["data"]["merge_head"] == now
    # a head that does not hold the merge is never taken
    git(root, "checkout", "-q", "--orphan", "lonely")
    git(root, "commit", "-q", "--allow-empty", "-m", "a head with none of the merge")
    row = c.tracks.merger._bind_head(P, row)
    assert row["data"]["merge_head"] == now


def test_a_docs_fix_after_a_red_gate_does_not_hide_the_first_files(tmp_path, gated, monkeypatch):
    c, P, clock, root = env(tmp_path)
    finish_track(c, P, "blender", ["B1"])
    red = []
    real = M.MergeManager._bg_verify

    def verify(self, P_, row, *a, **k):
        if not red:
            red.append(row["data"]["merge_base"])
            self.tm.fail(P_, row, "the gate is red")
            return "running", 0
        red.append(row["data"]["merge_base"])
        return real(self, P_, row, *a, **k)
    monkeypatch.setattr(M.MergeManager, "_bg_verify", verify)
    assert run_until(c, lambda: c.store.track("game", "blender")["state"] == "failed", limit=12)
    row = c.store.track("game", "blender")
    put(row["worktree"], "docs/note.txt", "a word about it\n")
    commit(row["worktree"], "B1: docs")
    c.tracks.merger.request(P, "blender", "victor")
    assert run_until(c, lambda: c.store.track("game", "blender")["state"] in ("merged", "failed"),
                     limit=16)
    assert set(gated[-1]) == {"art/b.txt", "docs/note.txt"}
    assert red[0] == red[-1] and len(red) > 1                    # one base for the whole work


def test_a_file_in_the_way_waits_with_gits_words_and_tells_a_person(tmp_path):
    c, P, clock, root = env(tmp_path)
    finish_track(c, P, "blender", ["B1"])
    put(root, "art/b.txt", "somebody's own file\n")              # untracked, in the way
    assert run_until(c, lambda: (c.store.track("game", "blender")["data"].get("ff_blocked")),
                     limit=12)
    row = c.store.track("game", "blender")
    assert "art/b.txt" in row["data"]["merge_wait"] and row["data"]["merge_wait_since"]
    assert not events(c, "operator_notice")
    clock.t += M.FF_BLOCKED_ALERT_S + 60
    c.tick()
    c.tick()
    note = events(c, "operator_notice")
    assert len(note) == 1 and "art/b.txt" in note[0]["detail"]["text"]
    assert not events(c, "track_ff_retry")                       # no rebase for nothing
    os.remove(os.path.join(root, "art", "b.txt"))
    assert run_until(c, lambda: c.store.track("game", "blender")["state"] == "merged", limit=8)
    assert not c.store.track("game", "blender")["data"].get("ff_blocked")


# ----------------------------------------------------------------- conflicts it may settle

HUNK = ("| ID | S |\n<<<<<<< HEAD\n| S12 | {a} |\n| S1 | {a} only |\n=======\n| S12 | {b} |\n"
        "| S2 | {b} only |\n>>>>>>> x\n")


def test_the_tracks_own_row_wins_in_a_rebase_and_in_a_merge():
    rebase = M.union_rows(HUNK.format(a="main", b="track"))
    merge = M.union_rows(HUNK.format(a="track", b="main"), track_first=True)
    for text, mine, other in ((rebase, "S2", "S1"), (merge, "S1", "S2")):
        rows = [x for x in text.splitlines() if x.startswith("| S")]
        assert "| S12 | track |" in rows and "| S12 | main |" not in rows
        assert any(mine in x for x in rows) and any(other in x for x in rows) and len(rows) == 3


@pytest.mark.parametrize("how", ["rebase", "merge"])
def test_the_same_conflict_ends_the_same_both_ways(tmp_path, how):
    d = tmp_path / "g"
    d.mkdir()
    git(d, "init", "-q", "-b", "main")
    head = "| ID | S |\n| --- | --- |\n"
    put(d, "docs/progress/STATE.md", head + "| S12 | open |\n")
    commit(d, "b")
    git(d, "checkout", "-q", "-b", "track/t")
    put(d, "docs/progress/STATE.md", head + "| S12 | COMPLETE |\n")
    commit(d, "S12: t")
    git(d, "checkout", "-q", "main")
    put(d, "docs/progress/STATE.md", head + "| S12 | NOT STARTED |\n")
    commit(d, "S2: m")
    git(d, "checkout", "-q", "track/t")
    subprocess.run(["git", "-C", str(d), how, "main"], capture_output=True)
    assert M._resolve_memory_conflicts(str(d), how)
    text = (d / "docs" / "progress" / "STATE.md").read_text(encoding="utf-8")
    assert "| S12 | COMPLETE |" in text and "NOT STARTED" not in text


@pytest.mark.parametrize("track,main", [
    (b"caf\xe9 track\n", b"main\n"),                             # not text it can join
    (b"a\nb\nc\n", None)])                                       # main deleted it
def test_a_conflict_it_cannot_settle_is_left_to_a_person(tmp_path, track, main):
    d = tmp_path / "g"
    d.mkdir()
    git(d, "init", "-q", "-b", "main")
    put(d, "docs/memory/n.md", b"a\nb\n")
    put(d, "a.txt", "x")
    commit(d, "b")
    git(d, "checkout", "-q", "-b", "track/t")
    put(d, "docs/memory/n.md", track)
    commit(d, "S1: t")
    git(d, "checkout", "-q", "main")
    if main is None:
        git(d, "rm", "-q", "docs/memory/n.md")
        git(d, "commit", "-q", "-m", "S2: retire")
    else:
        put(d, "docs/memory/n.md", main)
        commit(d, "S2: m")
    git(d, "checkout", "-q", "track/t")
    subprocess.run(["git", "-C", str(d), "rebase", "main"], capture_output=True)
    assert M._resolve_memory_conflicts(str(d), "rebase") is False


# --------------------------------------------------------------------- repo changes, names

def test_a_branch_lands_with_the_same_bytes(game, tmp_path):        # noqa: F811
    c, P, root, remote, pushes = game
    git(root, "checkout", "-q", "-b", "hand")
    put(root, "tools/run.bat", b"@echo off\r\necho hi\r\n")
    put(root, "src/n.lua", b"-- caf\xe9\nreturn 1\n")
    put(root, "docs/caf\u00e9.md", "x\n")
    git(root, "-c", "core.autocrlf=false", "add", "-A")
    git(root, "commit", "-q", "-m", "hand edits")
    want = git(root, "ls-tree", "-r", "hand")
    git(root, "checkout", "-q", "main")
    e = PQ.add(c, "game", "branch", "prep: hand edits", source="hand")
    assert land(c, P)["result"] == "landed", PQ.get(c.store, e["id"])
    assert git(root, "ls-tree", "-r", "HEAD") == want


def test_a_name_outside_ascii_is_committed(game):                  # noqa: F811
    c, P, root, *_ = game
    put(root, "docs/memory/caf\u00e9.md", "hi\n")
    put(root, 'docs/memory/plain.md', "hi\n")
    ws = Workspace(str(root))
    sha = ws.commit_paths(["docs/memory/caf\u00e9.md"], "T1: note")
    assert sha and ws.changed_files(sha + "~1", sha) == ["docs/memory/caf\u00e9.md"]
    assert not git(root, "diff", "--cached", "--name-only")


def stopped_while_landing(c, P, root, tmp_path, monkeypatch, after=None):
    """Two entries; the coordinator dies in the second one."""
    ids = [PQ.add(c, "game", "patch", f"prep: {n}", source=make_patch(
        root, tmp_path, n, {f"src/{n}.txt": "x\n"}))["id"] for n in ("one", "two")]
    start, real, n = git(root, "rev-parse", "HEAD"), PQ._apply_one, []

    def apply(*a, **k):
        n.append(1)
        if len(n) == 2:
            raise KeyboardInterrupt
        return real(*a, **k)
    with monkeypatch.context() as mp:
        mp.setattr(PQ, "_apply_one", apply)
        # a crash: the marker is not cleared either
        mp.setattr(c.store, "x", lambda sql, *a, _x=c.store.x: None if "DELETE FROM meta" in sql
                   else _x(sql, *a))
        with pytest.raises(KeyboardInterrupt):
            land(c, P)
    return ids, start


def test_recovery_goes_back_only_over_its_own_commits(game, tmp_path, monkeypatch):  # noqa: F811
    c, P, root, *_ = game
    ids, start = stopped_while_landing(c, P, root, tmp_path, monkeypatch)
    assert git(root, "rev-parse", "HEAD") != start
    PQ._recover(c, P)
    assert git(root, "rev-parse", "HEAD") == start
    ids, start = stopped_while_landing(c, P, root, tmp_path, monkeypatch)
    put(root, "src/mine.txt", "an operator's work\n")
    mine = commit(root, "by hand")
    PQ._recover(c, P)
    assert git(root, "rev-parse", "HEAD") == mine                # kept, and said
    ev = [e for e in c.store.events("game", 50) if e["kind"] == "prep_recover_kept"]
    assert ev and ev[0]["detail"]["commit"] == mine


def test_a_session_nobody_can_ask_about_counts_as_busy(game):       # noqa: F811
    c, P, *_ = game
    P.client.state = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no answer"))
    assert PQ._session_busy(c, P, {"task_id": "T1"}, "ses_1") is True


# ----------------------------------------------------------------------- notes and commits

def test_a_refused_memory_commit_leaves_no_file_behind_and_is_tried_again(game, monkeypatch):  # noqa: F811,E501
    c, P, root, *_ = game
    first = c.memory.add(P, "KNOWN_ISSUES.md", "Rojo", "Restart it after a rename.", "victor")
    assert first["ok"], first
    rel = first["path"]
    path = os.path.join(root, *rel.split("/"))
    with open(path, "rb") as f:
        crlf = f.read().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    git(root, "config", "core.autocrlf", "false")     # as on Linux: the CRLF bytes are committed
    put(root, rel, crlf)
    commit(root, "docs: line ends")
    with open(path, "rb") as f:
        before = f.read()
    note = ("done\nMEMORY_NOTE: " + json.dumps({"file": "KNOWN_ISSUES.md", "heading": "Studio",
                                                "text": "One place at a time."}))
    state = SimpleNamespace(final_text=note)
    t = {"task_id": "T1", "session_id": "ses_9"}
    real = P.ws.commit_paths
    monkeypatch.setattr(P.ws, "commit_paths", lambda *a, **k: (_ for _ in ()).throw(
        GitError("the hook said no")))
    out = c.memory.apply_notes(P, t, state)
    assert out and out[0]["status"] == "failed"
    with open(path, "rb") as f:
        assert f.read() == before
    monkeypatch.setattr(P.ws, "commit_paths", real)
    out = c.memory.apply_notes(P, t, state)
    assert out and out[0]["status"] == "committed"
    with open(path, "rb") as f:
        now = f.read()
    assert b"One place at a time." in now and b"\n" not in now.replace(b"\r\n", b"")
    # a file that is not UTF-8 is not rewritten
    put(root, rel, b"# x\ncaf\xe9\n")
    commit(root, "docs: old bytes")
    bad = c.memory.add(P, "KNOWN_ISSUES.md", "Rojo", "again", "victor")
    assert not bad["ok"] and "UTF-8" in bad["error"]
    with open(path, "rb") as f:
        assert f.read() == b"# x\ncaf\xe9\n"


# --------------------------------------------------------------------- one workstation only

def test_a_failed_poll_leaves_a_standby_on_standby():
    c, P = _coord({"active": False, "holder": {"client": "ws", "name": "LINUX"}})
    g = WG.WorkstationGate(c, name="PC")
    g.check()
    assert g.on_standby("au")
    P.foundry.answer = RuntimeError("the router restarts")
    g.check()
    assert g.on_standby("au")["name"] == "LINUX"
    assert not [e for e in c.store.events if e[1] == "workstation_active"]


# ------------------------------------------------------------------------ Blender on a slot

class Slot:
    """A slot session: the real sending and receiving code, a local program as the slot."""

    def __init__(self, tmp_path, answer: bytes, rc: int = 0):
        self.tar = tmp_path / "sent.tar"
        prog = tmp_path / "slot.py"
        out = tmp_path / "answer.bin"
        out.write_bytes(answer)
        prog.write_text(
            "import sys, io, tarfile\n"
            f"data = sys.stdin.buffer.read(); open({str(self.tar)!r}, 'wb').write(data)\n"
            "names = tarfile.open(fileobj=io.BytesIO(data)).getnames() if data else []\n"
            f"if {SB._END_MARK!r} not in names: sys.exit({SB.INCOMPLETE_EXIT})\n"
            f"sys.stdout.buffer.write(open({str(out)!r}, 'rb').read()); sys.exit({rc})\n",
            encoding="utf-8")
        self.cmd = [sys.executable, str(prog)]

    def open(self):
        return subprocess.Popen(self.cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE)


def outputs(name="out/a.png", data=b"z" * 300_000):
    b = io.BytesIO()
    with tarfile.open(fileobj=b, mode="w") as tf:
        ti = tarfile.TarInfo(name)
        ti.size = len(data)
        tf.addfile(ti, io.BytesIO(data))
    return b.getvalue()


def test_a_whole_exchange_brings_the_files(tmp_path):
    repo = tmp_path / "r"
    put(repo, "a.py", "1")
    back, rc, why = SB.exchange(Slot(tmp_path, outputs()).open(), str(repo), ["a.py"], [])
    assert (back, rc, why) == (["out/a.png"], 0, "")
    assert os.path.getsize(repo / "out" / "a.png") == 300_000


@pytest.mark.parametrize("case", ["gone", "cap"])
def test_changes_that_do_not_go_whole_never_count_as_a_run(tmp_path, monkeypatch, case):
    repo = tmp_path / "r"
    put(repo, "a.py", "1")
    put(repo, "b.py", "2")
    files = ["a.py", "gone.py", "b.py"] if case == "gone" else ["a.py", "b.py"]
    if case == "cap":
        monkeypatch.setattr(SB, "SEND_CAP", 1)
    back, rc, why = SB.exchange(Slot(tmp_path, outputs()).open(), str(repo), files, [])
    assert back == [] and rc == SB.INCOMPLETE_EXIT and "not sent whole" in why


def test_outputs_over_the_size_limit_are_no_success(tmp_path, monkeypatch):
    repo = tmp_path / "r"
    put(repo, "a.py", "1")
    monkeypatch.setattr(SB, "BACK_CAP", 1000)
    back, rc, why = SB.exchange(Slot(tmp_path, outputs()).open(), str(repo), ["a.py"], [])
    assert back == [] and rc == SB.INCOMPLETE_EXIT and "stays on the slot" in why


def test_outputs_that_break_off_never_replace_a_file(tmp_path):
    repo = tmp_path / "r"
    put(repo, "a.py", "1")
    put(repo, "out/a.png", b"the old one")
    back, rc, why = SB.exchange(Slot(tmp_path, outputs()[:100_000]).open(), str(repo), ["a.py"],
                                [])
    assert back == [] and rc == SB.INCOMPLETE_EXIT and "broke off" in why
    assert (repo / "out" / "a.png").read_bytes() == b"the old one"
    assert os.listdir(repo / "out") == ["a.png"]                 # no half file left


def test_the_slots_script_starts_blender_only_after_the_end_mark():
    s = SB.remote_script("x", 5, 0, ["-b"])
    assert s.index(SB._END_MARK) < s.index("running on")
    assert f"exit {SB.INCOMPLETE_EXIT}" in s


def test_git_that_cannot_list_the_changes_starts_no_run(tmp_path):
    with pytest.raises(RuntimeError, match="could not list"):
        SB.local_changes(str(tmp_path / "no-repo-here"))


@pytest.mark.parametrize("name", [".git/hooks/pre-commit", ".GIT/hooks/pre-commit",
                                  "sub/.Git/config", ".git./config", "GIT~1/config",
                                  ".git::$INDEX_ALLOCATION/config"])
def test_no_spelling_of_the_git_folder_comes_back_from_a_slot(tmp_path, name):
    assert slots.git_dir(name)
    assert SB.receive(io.BytesIO(outputs(name)), str(tmp_path)) == []
    assert slots._extract(outputs(name), str(tmp_path), lambda n: True) == []
    assert slots.fetch_rel(name, "/work/g", str(tmp_path))[0] == ""
    assert not slots.git_dir(".github/x.yml") and not slots.git_dir("src/legit/.gitignore")


def test_a_rebuild_writes_its_script_only_under_its_own_folder(tmp_path):
    src = tmp_path / "copy.py"
    src.write_text("1", encoding="utf-8")
    p = {"slot": {"host": "h"}, "commit": "c", "args": [], "script_copy": str(src),
         "script_path": "../../../../outside.py"}
    with pytest.raises(build_rerun.RerunError, match="leaves the output folder"):
        build_rerun.run(SimpleNamespace(id="g", workspace=str(tmp_path)), str(tmp_path / "s"),
                        "g", "T1", "r1", "r2", p)


# --------------------------------------------------------------- calls beside the tick

def test_a_model_call_never_holds_the_tick():
    c, go, made = SimpleNamespace(), threading.Event(), []

    def slow():
        made.append(threading.current_thread().daemon)
        go.wait(20)
        return "answer"
    calls = model_calls.of(c)
    t0 = time.monotonic()
    with pytest.raises(model_calls.Pending):
        calls.get(("p", "T1", "k"), slow, wait_s=0.05)
    for _ in range(50):
        with pytest.raises(model_calls.Pending):
            calls.get(("p", "T1", "k"), slow)
    assert time.monotonic() - t0 < 5 and calls.running("p", "T1") and not calls.running("p", "T2")
    go.set()
    for _ in range(200):
        if not calls.running("p"):
            break
        time.sleep(0.02)
    assert calls.get(("p", "T1", "k"), slow) == "answer" and made == [True]    # once, a daemon
    calls.done(("p", "T1", "k"))
    assert not calls.started(("p", "T1", "k"))
    # an error is raised once and may then be tried again
    with pytest.raises(ValueError):
        calls.get(("p", "T1", "e"), lambda: (_ for _ in ()).throw(ValueError("x")))
    assert not calls.started(("p", "T1", "e"))
