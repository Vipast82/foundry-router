"""[automation] merge_test_first (tracks/candidate.py): the merged code is checked in the main
checkout while the branch main stays where it is; main moves when the checks are green."""

import os
from types import SimpleNamespace

import pytest

from foundry_coordinator import quality as Q
from foundry_coordinator import states as S
from foundry_coordinator.adapters.base import FAIL, PASS, VerificationResult
from foundry_coordinator.adapters.git import GitError
from foundry_coordinator.tracks import candidate as CD
from tests.coordinator import test_tracks_merge as TM
from tests.coordinator.helpers import git, run_until
from tests.coordinator.test_tracks_studio_batch import (  # noqa: F401
    SPRINTS, build_track, detail, drive, env, events, run_args, run_info, track)

ON = "merge_test_first = true\n"


def main_sha(root):
    return git(root, "rev-parse", "refs/heads/main")


def on_branch(root):
    return git(root, "symbolic-ref", "--short", "HEAD")


def watch(c, root):
    """(branch, main) at the start of every Studio run."""
    seen, real = [], c.studio_calls._start

    def start(P, t, req):
        seen.append((on_branch(root), main_sha(root)))
        return real(P, t, req)
    c.studio_calls._start = start
    return seen


def lead_on(c):
    c.lead = c.lead or SimpleNamespace(enabled=lambda P_: True)
    c.lead.enabled = lambda P_: True


def commit_doc(root, name="docs/note.md", text="n\n"):
    p = os.path.join(root, *name.split("/"))
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    git(root, "add", name)
    git(root, "commit", "-q", "-m", f"note {name}")
    return git(root, "rev-parse", "HEAD")


def left_clean(root):
    assert on_branch(root) == "main" and git(root, "status", "--porcelain") == ""
    assert git(root, "branch", "--list", "merge-check/*") == ""


def test_main_moves_only_after_a_green_studio_batch(env):  # noqa: F811
    c, P, clock, root, pf = env([{"result": "PASS"}], automation=ON)
    base, seen = main_sha(root), watch(c, root)
    build_track(c, P)
    drive(c, clock, lambda: track(c)["state"] == "merged")
    assert seen == [("merge-check/blender", base)]
    row = track(c)
    assert main_sha(root) == row["merged_sha"] != base
    assert os.path.isfile(os.path.join(root, "art", "b1.txt"))
    assert not row["data"].get("candidate") and row["data"]["gate"]["result"] == PASS
    [ff] = events(c, "track_fast_forwarded")
    assert detail(ff["detail"])["tested_first"] is True
    left_clean(root)
    # the evidence the run wrote landed with it: nothing of the track is left behind
    assert git(root, "rev-list", "main..track/blender") == ""


def test_off_moves_main_first_as_before(env):  # noqa: F811
    c, P, clock, root, pf = env([{"result": "PASS"}])
    base, seen = main_sha(root), watch(c, root)
    build_track(c, P)
    drive(c, clock, lambda: track(c)["state"] == "merged")
    assert seen[0][0] == "main" and seen[0][1] != base and not events(c, "track_candidate")


def test_a_red_batch_never_reaches_main_and_is_repaired_on_the_track(env):  # noqa: F811
    c, P, clock, root, pf = env([{"result": "FAIL"}, {"result": "PASS"}, {"result": "PASS"}],
                                automation=ON, with_suites=("B2",))
    lead_on(c)
    base, seen = main_sha(root), watch(c, root)
    build_track(c, P)
    drive(c, clock, lambda: events(c, "track_candidate_red"))
    row, b2 = track(c), c.store.task("game", "B2")
    assert row["state"] == "running" and main_sha(root) == base and on_branch(root) == "main"
    assert c.store.task_track("game", "B2") == "blender" and b2["state"] != S.COMPLETE
    la = b2["data"]["lead_assignment"]["assignment"]
    assert "row S46 FAIL" in la and "does not have this code yet" in la
    assert c.store.task("game", "B1")["state"] == S.COMPLETE
    assert detail(events(c, "track_studio_batch_red")[0]["detail"])["on_main"] is False
    assert not c.tracks.delivered(P, c.store.task("game", "B1"))
    drive(c, clock, lambda: track(c)["state"] == "merged")
    assert set(seen) == {("merge-check/blender", base)} and len(seen) >= 4    # two whole batches
    assert not events(c, "track_failed")
    left_clean(root)


def test_three_red_rounds_fail_the_track_and_main_stays(env):  # noqa: F811
    c, P, clock, root, pf = env([{"result": "FAIL"}], automation=ON)
    lead_on(c)
    base = main_sha(root)
    build_track(c, P)
    drive(c, clock, lambda: track(c)["state"] == "failed", limit=900)
    assert len(events(c, "track_candidate_red")) == CD.ROUNDS and main_sha(root) == base
    assert "main does not have this code" in track(c)["data"]["failed"]["why"]
    assert not track(c)["data"].get("candidate") and not track(c)["data"].get("ff_spans")
    assert not c.tracks.delivered(P, c.store.task("game", "B1"))
    left_clean(root)


def test_rows_that_another_sprint_verifies_later_land_with_the_code(env):  # noqa: F811
    c, P, clock, root, pf = env([{"result": "FAIL"}, {"result": "PASS"}], automation=ON,
                                with_suites=("B2",))
    lead_on(c)
    P.adapter.verification_owner = lambda s: "V1" if s == "B2" else ""
    base = main_sha(root)
    build_track(c, P)
    drive(c, clock, lambda: track(c)["state"] == "failed")
    assert main_sha(root) != base and c.store.task("game", "B2")["state"] == S.COMPLETE
    assert detail(events(c, "track_studio_repair")[0]["detail"])["owed"] == {"B2": "V1"}
    left_clean(root)


def test_the_checkout_is_mains_while_studio_is_busy(env):  # noqa: F811
    c, P, clock, root, pf = env([{"result": "PASS"}], automation=ON)
    c.store.acquire(["studio"], "game", "T1")
    build_track(c, P)
    for _ in range(6):
        c.tick()
        clock.t += 5
        assert on_branch(root) == "main"
    assert track(c)["data"]["merge_stage"] == "studio_batch"
    assert "Studio" in track(c)["data"]["merge_wait"]
    # it went to the candidate for the project's checks only, never once per tick
    assert len(events(c, "track_candidate_checkout")) == 1
    c.store.release("game", "T1", ["studio"])
    drive(c, clock, lambda: track(c)["state"] == "merged")
    left_clean(root)


@pytest.mark.parametrize("what,again", [("docs/note.md", ["B2", "B3", "B3"]),
                                        ("src/z.txt", ["B2", "B3", "B2", "B3"])])
def test_main_that_moved_meanwhile_is_tested_again(env, what, again):  # noqa: F811
    """A run that passed stays passed only when documents alone changed."""
    c, P, clock, root, pf = env([{"result": "PASS"}, {"result": "ERROR", "error": "MCP gone"},
                                 {"result": "PASS"}], automation=ON, with_suites=("B2",))
    build_track(c, P)
    drive(c, clock, lambda: events(c, "track_gate_retry"))
    assert on_branch(root) == "main"
    sha = commit_doc(root, what)
    drive(c, clock, lambda: track(c)["state"] == "merged")
    assert run_args(pf) == again
    assert git(root, "merge-base", "--is-ancestor", sha, "main") == ""
    assert len(events(c, "track_candidate_again")) == 1
    left_clean(root)


def test_a_commit_made_on_the_candidate_is_never_lost(env):  # noqa: F811
    c, P, clock, root, pf = env([{"result": "FAIL"}], automation=ON)
    base = main_sha(root)
    real = c.studio_calls._start
    c.studio_calls._start = lambda *a: (commit_doc(root), real(*a))[1]
    build_track(c, P)
    drive(c, clock, lambda: track(c)["state"] == "failed")
    log = git(root, "log", "--format=%s", f"{base}..main").splitlines()
    assert log == ["note docs/note.md"]                     # it alone: not the red run's evidence
    assert not os.path.exists(os.path.join(root, "art", "b1.txt"))
    assert "note docs/note.md" in git(root, "log", "--format=%s", "track/blender")
    left_clean(root)


def merge_env(tmp_path):
    return TM.env(tmp_path, extra=TM.EXTRA + ON)


def test_a_red_gate_without_studio_never_reaches_main(tmp_path):
    c, P, clock, root = merge_env(tmp_path)
    base, where = main_sha(root), []

    def verify(spec, phase, revision, base_=None):
        where.append((on_branch(root), git(root, "rev-parse", "HEAD") == revision))
        return [VerificationResult("x.lint", FAIL, True, "", "line 3 is wrong", revision)]
    TM.finish_track(c, P, "blender", ["B1"])
    P.adapter.verify = verify
    assert run_until(c, lambda: c.store.track("game", "blender")["state"] == "failed", limit=20)
    assert where == [("merge-check/blender", True)] and main_sha(root) == base
    c.tick()
    left_clean(root)
    # asked for again once it can pass: the same work lands
    del P.adapter.verify
    c.tracks.merger.request(P, "blender", "victor")
    assert run_until(c, lambda: c.store.track("game", "blender")["state"] == "merged", limit=20)
    assert os.path.isfile(os.path.join(root, "art", "b.txt"))
    left_clean(root)


def test_main_sprints_wait_and_nothing_is_pushed_while_it_is_tested(tmp_path, monkeypatch):
    c, P, clock, root = merge_env(tmp_path)
    TM.finish_track(c, P, "blender", ["B1"])
    mg = c.tracks.merger

    def running(P_, row, spec, head, base):
        c.store.merge_track_data("game", "blender", merge_bg={"head": head, "since": 1})
        return "running", None
    with monkeypatch.context() as m:
        m.setattr(mg, "_bg_verify", running)
        assert run_until(c, lambda: on_branch(root) == "merge-check/blender", limit=10)
        c.approve("game", "T1", [], "victor")
        for _ in range(3):
            c.tick()
        t = c.store.task("game", "T1")
        assert t["state"] == S.QUEUED and "track blender" in t["next_action"]
        assert on_branch(root) == "merge-check/blender"
        with pytest.raises(GitError, match="being tested"):
            P.ws.push("origin", "main")
        # another finished track waits its turn
        row = c.store.track("game", "blender")
        assert mg.checks_busy(P) == "blender" and mg.checks_busy(P, but="blender") == ""
        assert mg._other_checks(P, {**row, "name": "other"})
    assert run_until(c, lambda: c.store.track("game", "blender")["state"] == "merged", limit=20)
    assert run_until(c, lambda: c.store.task("game", "T1")["state"] == S.COMPLETE, limit=40)
    left_clean(root)


@pytest.mark.parametrize("state", ["stopped", "gone"])
def test_a_stop_half_way_gives_the_checkout_back(tmp_path, state):
    """The coordinator ended while the candidate was checked out, and the track is no more."""
    c, P, clock, root = merge_env(tmp_path)
    TM.finish_track(c, P, "blender", ["B1"])
    base, tip = main_sha(root), git(root, "rev-parse", "track/blender")
    git(root, "checkout", "-q", "-B", "merge-check/blender", tip)
    if state == "gone":
        c.store.x("DELETE FROM tracks")
    else:
        c.store.update_track("game", "blender", state="stopped", data={
            "candidate": {"branch": "merge-check/blender", "base": base, "tip": tip, "was": {}}})
    c.tick()
    assert on_branch(root) == "main" and main_sha(root) == base
    if state == "gone":                       # nobody knows whose commits these are: kept
        assert git(root, "rev-parse", f"merge-kept/blender-{tip[:12]}") == tip
        [n] = events_of(c, "operator_notice")
        assert "merge-kept/blender-" in str(n["detail"])
        left_clean(root)
    else:
        assert not c.store.track("game", "blender")["data"].get("candidate")
        left_clean(root)


def test_a_stop_between_the_two_steps_of_landing(tmp_path):
    c, P, clock, root = merge_env(tmp_path)
    TM.finish_track(c, P, "blender", ["B1"])
    base, tip = main_sha(root), git(root, "rev-parse", "track/blender")
    git(root, "checkout", "-q", "-B", "merge-check/blender", tip)
    git(root, "update-ref", "refs/heads/main", tip, base)
    row = c.store.update_track("game", "blender", state="merging", data={
        **c.store.track("game", "blender")["data"], "merge_stage": "done", "merge_head": tip,
        "merge_base": base, "ff_spans": [[base, tip]], "candidate": {
            "branch": "merge-check/blender", "base": base, "tip": tip, "tested": tip, "was": {}}})
    assert row and run_until(c, lambda: c.store.track("game", "blender")["state"] == "merged",
                             limit=10)
    assert main_sha(root) == tip
    left_clean(root)


def test_rojo_is_restarted_for_another_project_file(tmp_path, monkeypatch):
    c, P, clock, root = merge_env(tmp_path)
    TM.finish_track(c, P, "blender", ["B1"])
    wt = c.store.track("game", "blender")["worktree"]
    commit_doc(wt, "default.project.json", "{}\n")
    monkeypatch.setattr("foundry_automation.studio_sync.mode_of", lambda p: "rojo")
    mg, asked = c.tracks.merger, []
    monkeypatch.setattr(mg, "_reload_studio", lambda P_, r: asked.append(on_branch(root)) or "")
    for _ in range(6):
        c.tick()
    # it holds the checkout while Studio loads, and no check has started
    assert asked == ["merge-check/blender"] and on_branch(root) == "merge-check/blender"
    assert "loads the merged project" in c.store.track("game", "blender")["data"]["merge_wait"]
    assert mg.checks_busy(P) == "blender" and not events_of(c, "track_merged")
    clock.t += 200
    assert run_until(c, lambda: c.store.track("game", "blender")["state"] == "merged", limit=10)
    assert asked == ["merge-check/blender"]                  # Studio has it already
    left_clean(root)


def test_a_studio_that_never_answers_ends_the_merge_although_main_moves(env):  # noqa: F811
    c, P, clock, root, pf = env([{"result": "ERROR", "error": "MCP gone"}], automation=ON)
    base, n = main_sha(root), []

    def moves(kind=c.store.event):
        def event(pid, tid, k, detail=None, **kw):
            r = kind(pid, tid, k, detail=detail, **kw)
            if k == "track_gate_retry":
                n.append(1)
            return r
        return event
    c.store.event = moves()
    build_track(c, P)
    for _ in range(900):
        c.tick()
        clock.t += 5
        if len(n) > len(events(c, "note_made")) and on_branch(root) == "main":
            commit_doc(root, f"src/m{len(n)}.txt")            # code: everything is tested again
            c.store.event("game", "", "note_made", detail={})
        if track(c)["state"] == "failed":
            break
    assert track(c)["state"] == "failed" and len(n) == 2 and main_sha(root) != base
    assert len(events(c, "track_candidate_again")) == 2
    left_clean(root)


def test_code_committed_on_the_candidate_is_tested_before_it_lands(env):  # noqa: F811
    c, P, clock, root, pf = env([{"result": "PASS"}], automation=ON)
    real, done = c.studio_calls._start, []

    def start(P_, t, req):
        r = real(P_, t, req)
        if not done and on_branch(root).startswith("merge-check/"):
            done.append(commit_doc(root, "src/late.txt"))
        return r
    c.studio_calls._start = start
    build_track(c, P)
    drive(c, clock, lambda: track(c)["state"] == "merged")
    assert len(run_args(pf)) >= 2 and len(events(c, "track_candidate_again")) == 1
    last = c.store.q("SELECT detail FROM events WHERE kind='studio_calls_started' ORDER BY id DESC LIMIT 1")
    assert git(root, "ls-tree", "--name-only", detail(last[0]["detail"])["head"], "src/late.txt")
    assert os.path.isfile(os.path.join(root, "src", "late.txt"))
    left_clean(root)


def test_landing_waits_while_the_checkout_is_on_another_branch(tmp_path):
    c, P, clock, root = merge_env(tmp_path)
    TM.finish_track(c, P, "blender", ["B1"])
    base, tip = main_sha(root), git(root, "rev-parse", "track/blender")
    c.store.update_track("game", "blender", state="merging", data={
        **c.store.track("game", "blender")["data"], "merge_stage": "done", "merge_head": tip,
        "merge_base": base, "ff_spans": [[base, tip]], "candidate": {
            "branch": "merge-check/blender", "base": base, "tip": tip, "tested": tip, "was": {}}})
    git(root, "checkout", "-q", "-b", "mine")
    for _ in range(3):
        c.tick()
    row = c.store.track("game", "blender")
    assert row["state"] == "merging" and "is on mine" in row["data"]["merge_wait"]
    assert main_sha(root) == base == git(root, "rev-parse", "mine")
    git(root, "checkout", "-q", "main")
    assert run_until(c, lambda: c.store.track("game", "blender")["state"] == "merged", limit=10)
    assert main_sha(root) == tip and git(root, "rev-parse", "mine") == base


def test_a_stop_right_after_the_ff_step_still_has_the_candidate(tmp_path, monkeypatch):
    c, P, clock, root = merge_env(tmp_path)
    base = main_sha(root)
    TM.finish_track(c, P, "blender", ["B1"])
    mg, seen = c.tracks.merger, []
    real = mg._set

    def once(P_, row, **kv):
        real(P_, row, **kv)
        if kv.get("merge_stage") == "gate" and "merge_base" in kv and not seen:
            seen.append(dict(c.store.track("game", "blender")["data"].get("candidate") or {}))
            raise KeyboardInterrupt                                  # the process ends here
    monkeypatch.setattr(mg, "_set", once)
    with pytest.raises(KeyboardInterrupt):
        for _ in range(10):
            c.tick()
    assert seen[0]["base"] == base and main_sha(root) == base


def test_a_checkout_that_cannot_go_back_holds_the_main_sprints(tmp_path):
    c, P, clock, root = merge_env(tmp_path)
    git(root, "checkout", "-q", "-b", "merge-check/blender")
    commit_doc(root, "a.txt", "theirs\n")
    with open(os.path.join(root, "a.txt"), "w", encoding="utf-8", newline="\n") as f:
        f.write("half written\n")
    c.approve("game", "T1", [], "victor")
    c.store.update_task("game", "T1", state=S.BLOCKED, next_action="the owner's words")
    c.approve("game", "T2", [], "victor")
    for _ in range(3):
        c.tick()
    assert c.tracks.merger.candidate_on(P) == "blender" == c.tracks.merger.checks_busy(P)
    assert c.store.task("game", "T1")["next_action"] == "the owner's words"
    t2 = c.store.task("game", "T2")
    assert t2["state"] == S.QUEUED and "track blender" in t2["next_action"]
    [n] = [e for e in events_of(c, "operator_notice") if "candidate_stuck" in str(e["detail"])]
    git(root, "checkout", "-q", "--", "a.txt")
    c.tick()
    assert on_branch(root) == "main" and c.tracks.merger.candidate_on(P) == ""
    assert not c.store.meta("owner_notice:game:track:blender:candidate_stuck")


def test_evidence_of_a_red_run_goes_to_the_track_or_is_kept(tmp_path):
    c, P, clock, root = merge_env(tmp_path)
    TM.finish_track(c, P, "blender", ["B1"])
    base, tip = main_sha(root), git(root, "rev-parse", "track/blender")
    row = c.store.update_track("game", "blender", state="stopped", data={
        "candidate": {"branch": "merge-check/blender", "base": base, "tip": tip, "tested": tip,
                      "was": {}}})
    git(root, "checkout", "-q", "-B", "merge-check/blender", tip)
    shot = commit_doc(root, "docs/evidence/B1/shot.txt")
    commit_doc(row["worktree"], "art/more.txt")             # the track went on: no fast-forward
    c.tick()
    assert on_branch(root) == "main" and main_sha(root) == base
    assert git(root, "rev-parse", f"merge-kept/blender-{shot[:12]}") == shot


def test_a_stop_while_the_checkout_leaves_loses_no_commit(tmp_path, monkeypatch):
    c, P, clock, root = merge_env(tmp_path)
    TM.finish_track(c, P, "blender", ["B1"])
    base, tip = main_sha(root), git(root, "rev-parse", "track/blender")
    c.store.update_track("game", "blender", state="stopped", data={
        "candidate": {"branch": "merge-check/blender", "base": base, "tip": tip, "tested": tip,
                      "was": {}}})
    git(root, "checkout", "-q", "-B", "merge-check/blender", tip)
    note = commit_doc(root)
    with monkeypatch.context() as m:
        m.setattr(CD, "_bring", lambda *a: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            CD.settle(c.tracks.merger, P)
    assert on_branch(root) == "main" and main_sha(root) == base
    git(root, "branch", "-q", "-D", "merge-check/blender")      # the next test makes it anew
    c.tick()
    assert git(root, "rev-parse", f"merge-kept/blender-{note[:12]}") == note
    assert any(note[:12] in str(e["detail"]) for e in events_of(c, "operator_notice"))
    assert not c.store.meta("candidate_leaving:game")


def test_checks_that_ran_while_someone_moved_the_checkout_do_not_count(tmp_path):
    c, P, clock, root = merge_env(tmp_path)
    where = []

    def verify(spec, phase, revision, base_=None):
        where.append(on_branch(root))
        if len(where) == 1:
            git(root, "checkout", "-q", "main")
        return [VerificationResult("x.lint", PASS, True, "", "", revision)]
    TM.finish_track(c, P, "blender", ["B1"])
    P.adapter.verify = verify
    assert run_until(c, lambda: c.store.track("game", "blender")["state"] == "merged", limit=20)
    assert where == ["merge-check/blender"] * 2
    left_clean(root)


def test_a_merged_plan_nobody_can_read_fails_the_track_and_frees_studio(tmp_path, monkeypatch):
    c, P, clock, root = merge_env(tmp_path)
    TM.finish_track(c, P, "blender", ["B1"])
    mg, real = c.tracks.merger, c.tracks.merger._spec

    def spec(P_, row):
        if on_branch(root).startswith("merge-check/"):
            raise ValueError("no row for B1")
        return real(P_, row)
    monkeypatch.setattr(mg, "_spec", spec)
    assert run_until(c, lambda: c.store.track("game", "blender")["state"] == "failed", limit=20)
    c.tick()
    left_clean(root)


def test_the_setting_off_leaves_other_merges_as_they_were(tmp_path, monkeypatch):
    c, P, clock, root = TM.env(tmp_path, extra=TM.EXTRA)
    mg = c.tracks.merger
    monkeypatch.setattr(mg, "checks_busy", lambda P_, but="": "blender")
    assert not mg._other_checks(P, {"name": "other", "data": {}})


def events_of(c, kind):
    return [e for e in c.store.events("game", 400) if e["kind"] == kind]


def test_the_page_counts_the_checks_that_were_red_on_main(tmp_path):
    c, P, clock, root = merge_env(tmp_path)
    put = lambda kind, **d: c.store.event("game", "", kind, detail=d)          # noqa: E731
    put("track_studio_batch_red", sprints=["B1"])                      # from before: on main
    put("track_studio_batch_red", sprints=["B1"], on_main=False)
    put("track_studio_batch_green", sprints=["B1", "C1"])
    put("track_studio_batch_green", sprints=["C1"])
    put("track_studio_batch_red", sprints=["T9"], on_main=True)        # not of these sprints
    m = Q.red_on_main(c.store, P, ["B1", "C1"])
    assert (m["value"], m["of"], m["better"]) == (25.0, 4, "lower")
    assert m["parts"] == [{"label": "red before main moved", "n": 1}]
