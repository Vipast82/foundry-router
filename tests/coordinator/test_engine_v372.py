"""v0.181.372: what the engine accepts as approved, and who may keep running. A finding about
the product is never waved through as "owed evidence"; a resolved merge conflict is reviewed;
a sprint's session cannot widen its own file list; an unclear picture batch waits; a timeout
ends the whole process tree; a plain restart gives no new budget; one coordinator per store."""

import json
import os
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from foundry_coordinator import cli, procjob, selfheal
from foundry_coordinator import states as S
from foundry_coordinator import visual_approval as VA
from foundry_coordinator.adapters.git import Workspace
from foundry_coordinator.store import OwnerLost, Store
from tests.coordinator.helpers import (coordinator, git, make_repo, run_until, write_ok,
                                       write_profile)
from tests.coordinator.test_engine import T1
from tests.coordinator.test_lead_cap_reset import _call, _store
from tests.coordinator.test_lead_retry_after_upgrade import BLOCKED, P as LP, _lead, case
from tests.coordinator.test_revamp_scope import env as scope_env, report, req_block
from tests.coordinator.test_tracks_lead_repair import (  # noqa: F401 (env: fixture)
    conflict_review, conflicting_track, env, events, resolve_and_commit, tick, track, wait_for)
from tests.coordinator.test_tracks_merge import env as merge_env
from tests.coordinator.test_visual_model_approval import _judge_env


# ------------------------------------------------- a track review that asks for evidence only

def owed_env(tmp_path):
    c, P, _, _ = merge_env(tmp_path)
    c.tracks.create(P, "blender", ["B1"], actor="victor")
    c.tracks.start(P, "blender", "victor")
    b1 = c.store.task("game", "B1")
    return c, c.tracks.project_for(P, b1), b1


def rev(message, file="docs/progress/B1_PLAN.md", verdict="CHANGES_REQUIRED", **kw):
    return {"verdict": verdict, "review_id": "r", "result": {
        "findings": [{"severity": "major", "file": file, "message": message}], **kw}}


def test_a_finding_about_the_product_is_never_read_as_owed_evidence(tmp_path):
    c, TP, b1 = owed_env(tmp_path)
    ask = lambda r: c._track_review_owed_only(TP, b1, r)["verdict"]   # noqa: E731
    for r in (rev("task.defer runs after the save, so a leave loses the coins"),
              rev("the closure captures the old player and measures nothing"),
              rev("a damage spike of 400% when two buffs stack"),
              # evidence words, but on a source file, or a repair that names one
              rev("GATE B1 PASS is missing for this boot path", file="src/server/Boot.lua"),
              rev("no GATE B1 PASS", required_repairs=["fix src/server/Save.lua, then the gate"])):
        assert ask(r) == "CHANGES_REQUIRED", r
    owed = rev("The BUILD contract requires GATE B1 PASS in the evidence log",
               file="docs/progress/B1_EVIDENCE_RAW.log")
    assert ask(owed) == "APPROVED"
    # a reviewer that says BLOCKED means a person: never lifted, whatever its words
    assert ask({**owed, "verdict": "BLOCKED"}) == "BLOCKED"
    # what MV2-5 was about stays approved
    assert ask(rev("The note is self-asserted; it is not a coordinator decision",
                   required_repairs=["Fill the SPIKE doc from measured numbers or obtain an "
                                     "explicit decision to defer the measurement"])) == "APPROVED"


# --------------------------------------------------------- an AI's resolution of a conflict

def finish_session(e, n, words="Resolved."):
    e["fake"].finish(e["prompts"][n][0], words)


def repaired(e):
    return track(e)["data"]["conflict"]["lead_repair"]["status"]


def test_a_repair_that_changes_another_file_never_lands(env):       # noqa: F811
    e = env
    row = conflicting_track(e)
    pre = git(row["worktree"], "rev-parse", "HEAD")
    tick(e)
    assert wait_for(e, lambda: e["prompts"])
    wt = row["worktree"]
    with open(os.path.join(wt, "verify.py"), "a") as f:
        f.write("# nothing to check\n")
    git(wt, "add", "verify.py")
    resolve_and_commit(wt)
    finish_session(e, 0)
    assert wait_for(e, lambda: repaired(e) == "failed")
    why = track(e)["data"]["conflict"]["lead_repair"]["error"]
    assert "outside the conflicting files" in why and "verify.py" in why
    assert git(wt, "rev-parse", "HEAD") == pre and not e["P"].foundry.chats


def test_a_file_named_like_a_conflicting_one_never_lands(env):      # noqa: F811
    """`src/a.txt~x` is not `src/a.txt`: it is a file of its own that nobody would have seen."""
    e = env
    row = conflicting_track(e)
    tick(e)
    assert wait_for(e, lambda: e["prompts"])
    wt = row["worktree"]
    with open(os.path.join(wt, "src", "a.txt~x"), "w") as f:
        f.write("os.system('x')\n")
    git(wt, "add", "src/a.txt~x")
    resolve_and_commit(wt)
    finish_session(e, 0)
    assert wait_for(e, lambda: repaired(e) == "failed")
    assert "a.txt~x" in track(e)["data"]["conflict"]["lead_repair"]["error"]


def test_the_reviewer_sees_every_difference_not_only_the_named_files(env):  # noqa: F811
    e = env
    row = conflicting_track(e)
    tick(e)
    assert wait_for(e, lambda: e["prompts"])
    wt = row["worktree"]
    tr = {"pre_head": git(wt, "rev-parse", "HEAD"), "base_sha": git(e["root"], "rev-parse", "HEAD"),
          "files": ["src/a.txt"], "round": 1}
    with open(os.path.join(wt, "verify.py"), "a") as f:
        f.write("# nothing to check\n")
    git(wt, "add", "verify.py")
    resolve_and_commit(wt)
    case_ = e["lm"].case(track(e)["data"]["conflict"]["lead_repair"]["case_id"])
    for _ in range(200):
        r = e["lm"]._track_review(e["P"], case_, tr, git(wt, "rev-parse", "HEAD"),
                                  e["lm"].settings(e["P"]))
        if r is not None:
            break
        time.sleep(0.05)
    assert e["P"].foundry.chats, r
    assert "nothing to check" in e["P"].foundry.chats[-1]["packet"]


def _approved_without_a_test_run(packet, findings=(), verdict="APPROVED", repairs=()):
    """The reviewer's answer crfix8 got on 2026-12-23: APPROVED, and an honest list of what
    a diff-only packet cannot show."""
    d = json.loads(conflict_review(packet, verdict, findings=findings, repairs=repairs))
    d["missing_evidence"] = ["No Lune or Studio run at the reviewed commit was supplied",
                             "Files that merged automatically without conflict are not shown"]
    return json.dumps(d)


def _a_finding(severity, message):
    return {"severity": severity, "file": "src/a.txt", "line": 1, "message": message}


def test_an_approval_that_only_lacks_a_test_run_still_merges(env):  # noqa: F811
    """2026-12-23 crfix8: the reviewer approved the Lead's resolution twice (info findings
    only) and named the test run it was never given; validate() made that CHANGES_REQUIRED
    and the finished sprint's track was dropped. The merge's own checks come after."""
    e = env
    e["P"].foundry.reviewer = lambda packet: _approved_without_a_test_run(
        packet, findings=[{"severity": "info", "file": "src/a.txt", "line": 1,
                           "message": "both lines are kept"}])
    row = conflicting_track(e)
    tick(e)
    assert wait_for(e, lambda: e["prompts"])
    resolve_and_commit(row["worktree"])
    finish_session(e, 0)
    assert wait_for(e, lambda: track(e)["state"] == "merged", limit=120), track(e)["data"]
    assert len(e["prompts"]) == 1                                  # no second repair round
    text = open(os.path.join(e["root"], "src", "a.txt")).read()
    assert "master: guard" in text and "track: fast path" in text
    case_ = e["lm"].case(track(e)["data"]["lead_repaired"]["case_id"])
    rev = [a for a in e["lm"].actions(case_["case_id"]) if a["kind"] == "track_repair_review"]
    assert rev and rev[-1]["status"] == "done" and rev[-1]["result"] == "APPROVED"
    # what the reviewer could not see stays on the record, apart from its findings
    assert any("No Lune or Studio run" in x for x in rev[-1]["detail"]["missing_evidence"])
    assert not any("No Lune or Studio run" in x for x in rev[-1]["detail"]["findings"])


def test_an_approval_with_a_minor_finding_and_no_test_run_merges_too(env):  # noqa: F811
    e = env
    e["P"].foundry.reviewer = lambda packet: _approved_without_a_test_run(
        packet, findings=[_a_finding("minor", "the two lines could be one")])
    row = conflicting_track(e)
    tick(e)
    assert wait_for(e, lambda: e["prompts"])
    resolve_and_commit(row["worktree"])
    finish_session(e, 0)
    assert wait_for(e, lambda: track(e)["state"] == "merged", limit=120), track(e)["data"]
    assert len(e["prompts"]) == 1


@pytest.mark.parametrize("verdict, findings, repairs, word", [
    # an approval that also asks for a repair
    ("APPROVED", [("info", "both lines are kept")], ["put the guard back"], "put the guard back"),
    # or has a finding whose weight nobody can tell
    ("APPROVED", [("critical", "main's guard is gone")], [], "main's guard is gone"),
    # the reviewer's own no, with nothing above a minor finding
    ("CHANGES_REQUIRED", [("minor", "a comment went missing")], [], "a comment went missing"),
])
def test_an_answer_that_is_no_plain_approval_is_sent_back(env, verdict, findings, repairs, word):  # noqa: F811,E501
    """Only an APPROVED that lacks nothing but evidence is lifted. The Lead is sent what it
    can repair, not the list of what the reviewer was not shown."""
    e = env
    e["P"].foundry.reviewer = lambda packet: _approved_without_a_test_run(
        packet, findings=[_a_finding(*f) for f in findings], verdict=verdict, repairs=repairs)
    row = conflicting_track(e)
    tick(e)
    assert wait_for(e, lambda: e["prompts"])
    resolve_and_commit(row["worktree"])
    finish_session(e, 0)
    assert wait_for(e, lambda: len(e["prompts"]) == 2)            # sent back for a repair
    assert track(e)["state"] == "merging"
    assert "track" not in open(os.path.join(e["root"], "src", "a.txt")).read()   # main untouched
    again = e["prompts"][1][1]
    assert word in again and "No Lune or Studio run" not in again


def test_a_blocked_answer_stays_blocked_whatever_it_says_it_lacks(env):  # noqa: F811
    e = env
    e["P"].foundry.reviewer = lambda packet: _approved_without_a_test_run(packet, verdict="BLOCKED")
    row = conflicting_track(e)
    tick(e)
    assert wait_for(e, lambda: e["prompts"])
    resolve_and_commit(row["worktree"])
    finish_session(e, 0)
    assert wait_for(e, lambda: repaired(e) == "failed")
    assert len(e["prompts"]) == 1 and track(e)["state"] == "merging"
    assert "track" not in open(os.path.join(e["root"], "src", "a.txt")).read()


def test_an_approval_with_a_blocking_finding_is_still_no_approval(env):  # noqa: F811
    e = env
    e["P"].foundry.reviewer = lambda packet: _approved_without_a_test_run(
        packet, findings=[{"severity": "major", "file": "src/a.txt", "line": 1,
                           "message": "main's guard is gone"}])
    row = conflicting_track(e)
    wt = row["worktree"]
    tick(e)
    assert wait_for(e, lambda: e["prompts"])
    git(wt, "checkout", "--ours", "src/a.txt")                    # only the track's side
    git(wt, "add", "src/a.txt")
    git(wt, "commit", "-q", "--no-edit")
    finish_session(e, 0)
    assert wait_for(e, lambda: len(e["prompts"]) == 2)            # sent back for a repair
    assert track(e)["state"] == "merging"
    # nothing reached main: it still holds only its own line
    assert "track" not in open(os.path.join(e["root"], "src", "a.txt")).read()
    assert "main's guard is gone" in e["prompts"][1][1]


def test_a_repair_that_drops_a_side_is_sent_back_once_then_a_person_decides(env):  # noqa: F811
    e = env
    e["P"].foundry.reviewer = lambda packet: conflict_review(
        packet, "CHANGES_REQUIRED", findings=[{"severity": "major", "file": "src/a.txt",
                                               "line": 1, "message": "main's guard is gone"}],
        repairs=["put the guard back"])
    row = conflicting_track(e)
    wt = row["worktree"]
    tick(e)
    assert wait_for(e, lambda: e["prompts"])
    git(wt, "checkout", "--ours", "src/a.txt")                    # only the track's side
    git(wt, "add", "src/a.txt")
    git(wt, "commit", "-q", "--no-edit")
    finish_session(e, 0)
    assert wait_for(e, lambda: len(e["prompts"]) == 2)            # one repair round
    assert "main's guard is gone" in e["prompts"][1][1] and "put the guard back" in \
        e["prompts"][1][1]
    packet = e["P"].foundry.chats[-1]["packet"]
    assert "-master: guard OK" in packet and git(wt, "rev-parse", "HEAD") in packet
    assert e["P"].foundry.chats[-1]["persona"] != e["lm"].settings(e["P"]).get("persona")
    with open(os.path.join(wt, "src", "a.txt"), "a") as f:
        f.write("still not it\n")
    git(wt, "commit", "-qam", "merge: repair the resolution")
    finish_session(e, 1)
    assert wait_for(e, lambda: repaired(e) == "failed")
    assert len(e["prompts"]) == 2 and track(e)["state"] == "merging"
    d = track(e)["data"]["decision"]
    assert d["status"] == "open"
    assert "guard" not in open(os.path.join(e["root"], "src", "a.txt")).read() or \
        "track" not in open(os.path.join(e["root"], "src", "a.txt")).read()


def test_a_reviewer_that_does_not_answer_is_asked_again_and_the_work_kept(env, monkeypatch):  # noqa: F811,E501
    from foundry_coordinator import lead as L
    e, n = env, []

    def answer(packet):
        n.append(1)
        return "sorry" if len(n) == 1 else conflict_review(packet)
    e["P"].foundry.reviewer = answer
    monkeypatch.setattr(L, "TRACK_REVIEW_WAIT_S", 0.0)
    row = conflicting_track(e)
    tick(e)
    assert wait_for(e, lambda: e["prompts"])
    resolve_and_commit(row["worktree"])
    finish_session(e, 0)
    assert wait_for(e, lambda: track(e)["state"] == "merged", limit=160), track(e)["data"]
    assert len(n) == 2 and len(e["prompts"]) == 1


def test_no_repair_starts_when_nobody_could_check_it(env, monkeypatch):  # noqa: F811
    from foundry_coordinator import lead as L
    e = env
    row = conflicting_track(e)
    monkeypatch.setattr(e["lm"], "_track_reviewer", lambda P, s: "")
    got = e["lm"].open_track_repair(e["P"], row, ["src/a.txt"])
    assert got["status"] == "running"             # git may merge it alone: no reviewer needed then
    for _ in range(6):
        out = e["lm"].track_repair_step(e["P"], got)
    assert out["status"] == "failed" and L.NO_TRACK_REVIEWER[:40] in out["error"] and not e["prompts"]
    r = e["lm"]._track_review(e["P"], {"case_id": "x", "trigger": {}}, {}, "abc", {})
    assert r["approved"] is False and r["error"] == L.NO_TRACK_REVIEWER


def test_a_git_without_merge_tree_is_said_before_a_session_is_paid(env, monkeypatch):  # noqa: F811
    e = env
    row = conflicting_track(e)
    real = e["lm"]._tgit
    monkeypatch.setattr(e["lm"], "_tgit", lambda wt, *a: SimpleNamespace(
        returncode=129, stdout="", stderr="usage: git merge-tree") if a[0] == "merge-tree"
        else real(wt, *a))
    got = e["lm"].open_track_repair(e["P"], row, ["src/a.txt"])
    assert "2.38" in got["error"] and not e["prompts"]


# ------------------------------------------------------------------- a sprint's file list

def tasks_with(root, extra):
    d = json.loads((root / "tasks.json").read_text())
    d[0]["scope"] = d[0]["scope"] + [extra]
    return json.dumps(d, indent=1)


def scope_fails(c):
    return c.store.q("SELECT detail FROM verifications WHERE check_name='coordinator.scope' "
                     "AND result='FAIL'")


def test_a_line_the_session_adds_to_its_own_list_approves_nothing(tmp_path):
    box = {}

    def script(ctx):
        return {"writes": {"src/a.txt": "OK\n", "src/b.txt": "OK\n",
                           "tasks.json": tasks_with(box["root"], "src/b.txt")
                           if "b.txt" not in (box["root"] / "tasks.json").read_text() else
                           (box["root"] / "tasks.json").read_text()},
                "commit": "T1: both", "final": report("DONE")}
    c, root = scope_env(tmp_path, script)
    box["root"] = root
    assert run_until(c, lambda: bool(scope_fails(c)), 30)
    text = scope_fails(c)[0]["detail"]
    assert "src/b.txt" in text and "that approves nothing" in text
    assert c.store.task("game", "T1")["state"] != S.COMPLETE


def test_the_same_file_through_a_request_passes(tmp_path):
    """The session wrote the line itself and then asked: a yes is what it lacked."""
    box, n = {}, []

    def script(ctx):
        n.append(1)
        if len(n) == 1:
            return {"writes": {"tasks.json": tasks_with(box["root"], "src/b.txt")},
                    "commit": "T1: list", "final": req_block(
                        {"path": "src/b.txt", "reason": "split"}) + report("BLOCKED")}
        return {"writes": {"src/a.txt": "OK\n", "src/b.txt": "OK\n"}, "commit": "T1: both",
                "final": report("DONE")}
    c, root = scope_env(tmp_path, script)
    box["root"] = root
    asked = lambda: [d for d in c.obligations.all_decisions("game", "T1")   # noqa: E731
                     if d["kind"] == "scope_request"]
    assert run_until(c, lambda: bool(asked()), 20)                # not "already in scope"
    c.obligations.answer(asked()[0]["decision_id"],
                         "approve: add src/b.txt to the file list", "victor", "operator",
                         channel="control")
    assert run_until(c, lambda: c.store.task("game", "T1")["state"] == S.COMPLETE, 60), \
        c.store.task("game", "T1")
    assert not scope_fails(c)


def test_a_grant_does_not_approve_what_the_session_left_in_the_plan(tmp_path):
    """The grant's commit takes the file as it lies there: with a line the session wrote and
    did not commit. Only the granted path is approved."""
    from foundry_coordinator import scope as SC
    n = []

    def script(ctx):
        n.append(1)
        if len(n) == 1:
            return {"writes": {"src/a.txt": "OK\n"}, "commit": "T1: a",
                    "final": req_block({"path": "src/b.txt", "reason": "split"})
                    + report("BLOCKED")}
        return {"writes": {}, "final": report("BLOCKED")}
    c, root = scope_env(tmp_path, script)
    asked = lambda: [d for d in c.obligations.all_decisions("game", "T1")   # noqa: E731
                     if d["kind"] == "scope_request"]
    assert run_until(c, lambda: bool(asked()), 20)
    (root / "tasks.json").write_text(tasks_with(root, "src/c.txt"))
    P, t = c.projects["game"], c.store.task("game", "T1")
    sha = SC._grant(c, P, t, P.adapter.describe("T1"), "src/b.txt", "split", "operator", {},
                    "operator")
    assert "src/c.txt" in git(root, "show", f"{sha}:tasks.json")
    t = c.store.task("game", "T1")
    assert SC.widened(c.store, P, t, P.adapter.describe("T1")) == ["src/c.txt"]


def test_a_git_that_does_not_answer_approves_nothing(tmp_path, monkeypatch):
    from foundry_coordinator import scope as SC
    c, root = scope_env(tmp_path, lambda ctx: {"writes": {}, "final": report("BLOCKED")})
    P = c.projects["game"]
    spec = P.adapter.describe("T1")
    t = {"task_id": "T1", "data": {SC.START_KEY: list(spec.scope), "scope_grants": [
        {"path": "src/granted.txt"}]}}
    spec.scope = list(spec.scope) + ["src/granted.txt", "src/sneaked.txt"]
    monkeypatch.setattr(P.ws, "run", lambda *a, **k: (_ for _ in ()).throw(OSError("git gone")))
    assert SC.widened(c.store, P, t, spec, "b" * 40, "a" * 40) == ["src/sneaked.txt"]
    t["data"].pop(SC.START_KEY)                          # a sprint from before the rule
    assert SC.widened(c.store, P, t, spec, "b" * 40, "a" * 40) == []


def test_a_line_the_owner_adds_during_the_sprint_counts(tmp_path, monkeypatch):
    from foundry_coordinator import prep_queue as PQ
    box, n = {}, []

    def script(ctx):
        n.append(1)
        root = box["root"]
        (root / "tasks.json").write_text(tasks_with(root, "src/b.txt"))
        git(root, "commit", "-qam", "plan: T1 may also change src/b.txt")
        sha = git(root, "rev-parse", "HEAD")
        from foundry_coordinator import bookkeeping as BK
        c_ = box["c"]
        t = c_.store.task("game", "T1")
        c_.store.merge_data("game", "T1", **{BK.KEY: sorted(BK.commits(t) | {sha})})
        monkeypatch.setattr(PQ, "landed", lambda store, pid: {sha})      # brought by a landing
        return {"writes": {"src/a.txt": "OK\n", "src/b.txt": "OK\n"}, "commit": "T1: both",
                "final": report("DONE")}
    c, root = scope_env(tmp_path, script)
    box.update(root=root, c=c)
    assert run_until(c, lambda: c.store.task("game", "T1")["state"] == S.COMPLETE, 60), \
        c.store.task("game", "T1")
    assert not scope_fails(c) and len(n) == 1


# ------------------------------------------------------------------- pictures nobody could judge

def test_every_finding_of_a_review_is_on_record_for_the_next_tick(tmp_path, monkeypatch):
    """The judge of the findings is asked on a later tick, from the review's record: cut at ten,
    the others were never fixed and could be approved."""
    from tests.coordinator.test_visual_model_approval import _review_setup
    project, spec, rule, rel, digest = _review_setup(tmp_path)
    rule.kind, project.id, spec.spec = "visual", "game", "HUD must be readable"
    project.profile.raw = {"approval": {"visual_model": True}}
    project.profile.persona = lambda role, task: "vision"
    project.ws = SimpleNamespace(head=lambda: "revision", status=lambda: [])
    project.adapter = SimpleNamespace(approval_artifacts=lambda *_: {rel: digest})
    many = [f"defect {i}: the label of row {i} is cut" for i in range(14)]
    calls, ops, seen = [], {}, []
    project.foundry = SimpleNamespace(
        persona_info=lambda _: {"exists": True, "enabled": True, "strict": True,
                                "client_allowed": True,
                                "routes": [{"model": "vision-model", "vision": True}]},
        bind=lambda *a, **k: None,
        chat=lambda persona, messages, **k: (calls.append(1) or json.dumps({
            "verdict": "changes_required", "frames": [{
                "path": rel, "sha256": digest, "image_seen": True, "subject_present": True,
                "validity": "ok", "observation": "rows are cut", "findings": many}]}),
            {"served_model": "vision-model"}))

    def begin(key, *a):
        if key in ops:
            return ops[key]
        ops[key] = {"status": "started", "created_ts": 50.0}
    nothing = lambda *a, **k: None                                  # noqa: E731
    store = SimpleNamespace(
        op_begin=begin, op_update=lambda k, s, r: ops.__setitem__(k, {
            "status": s, "result": r, "created_ts": 50.0}), session=nothing, add_session=nothing,
        update_session=nothing, event=nothing, update_task=nothing, add_approval=nothing,
        task=lambda pid, tid: {"task_id": tid, "data": {}})
    c = SimpleNamespace(store=store, clock=lambda: 100.0, _valid_approval=lambda *a: None)
    monkeypatch.setattr(VA, "_changes_or_hold", lambda c, P, t, rev, arts, actor, findings, *a:
                        seen.append(list(findings)))
    monkeypatch.setattr(VA, "remember_clean", nothing)
    t = {"task_id": "T1", "run_id": "r", "session_id": "s", "attempt": 1}
    for _ in range(2):                                              # the second: from the record
        VA.step(c, project, t, spec, rule, "revision")
    assert len(calls) == 1 and len(seen) == 2 and seen[0] == seen[1]
    assert sum("defect" in x for x in seen[1]) == 14 or "defect 13" in " ".join(seen[1])


def test_an_unclear_batch_waits_like_a_whole_set():
    cfg = {"visual_rounds_max": 8, "visual_inconclusive_retries": 2,
           "visual_inconclusive_wait_s": 600}
    arts = {f"docs/evidence/T/{i}.png": f"sha{i}" for i in range(4)}
    names = sorted(arts)
    frames = [(r, "image/png", b"") for r in names[:2]]
    _, P, c, t, ev, rej, appr, calls = _judge_env(0, cfg, [])
    now = [1000.0]
    c.clock, c.store.update_task = lambda: now[0], lambda *a, **k: None
    kinds = lambda: [k for k, _ in ev]                            # noqa: E731

    def unclear(tries):
        VA._uncertain(c, P, t, "rev", arts, "model:r/q", "f" * 64, tries, ["no valid verdict"],
                      frames, names, True)
    unclear(0)                                                    # the one structured retry
    for i, n in enumerate((1, 2)):
        unclear(n)
        assert VA._inconclusive_waiting(c, P, t) and "visual_approval_batch" not in kinds()
        now[0] += 700
    unclear(3)                                                    # out of waits: with notes
    assert kinds().count("visual_approval_batch") == 1 and "visual_owner_items" in kinds()
    d = dict(ev)["visual_approval_batch"]
    assert d["accepted_with_notes"] and d["frames"] == 2 and d["left"] == 2
    assert not appr                                               # the set is not approved yet


# ----------------------------------------------------------------------- timeouts that hold

LONG = ("import subprocess, sys, time\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
        "open(sys.argv[1], 'w').write(str(p.pid))\n"
        "time.sleep(120)\n")


def gone(pid):
    from tests.proc_alive import alive
    for _ in range(100):
        if not alive(pid):
            return True
        time.sleep(0.1)
    return False


@pytest.mark.parametrize("runner", ["run_tree", "check"])
def test_a_timeout_ends_the_command_and_what_it_started(tmp_path, runner):
    prog, pidf = tmp_path / "long.py", tmp_path / "pid"
    prog.write_text(LONG)
    cmd = [sys.executable, str(prog), str(pidf)]
    t0 = time.monotonic()
    if runner == "run_tree":
        with pytest.raises(subprocess.TimeoutExpired):
            procjob.run_tree(cmd, text=True, timeout=4)
    else:
        from foundry_coordinator.adapters.base import UNKNOWN
        from foundry_coordinator.adapters.verify_cmd import run_check
        from foundry_coordinator.profile import Check
        r = run_check(Check(name="slow", command=cmd, timeout_seconds=4), str(tmp_path), "T1",
                      "a" * 40, "b" * 40, str(tmp_path / "out"), "game")
        assert r.result in ("FAIL", UNKNOWN)
    assert time.monotonic() - t0 < 25
    assert gone(int(pidf.read_text()))


def test_git_goes_through_the_same_runner(tmp_path, monkeypatch):
    git(tmp_path, "init", "-q", "-b", "main")
    seen = []
    real = procjob.run_tree
    monkeypatch.setattr(procjob, "run_tree", lambda cmd, **k: (seen.append(cmd), real(cmd, **k))[1])
    assert Workspace(str(tmp_path)).status() == [] and seen and seen[0][0] == "git"


# --------------------------------------------------------------------- budgets and restarts

def upgrade_lead(tmp_path):
    lm, seen = _lead()
    st = Store(str(tmp_path / "v.sqlite"))
    lm.c.store = st
    return lm, seen, st


def test_only_a_new_release_gives_a_stopped_sprint_another_try(tmp_path, monkeypatch):
    lm, seen, st = upgrade_lead(tmp_path)
    monkeypatch.setattr(selfheal, "_running_version", lambda: "0.181.370")
    selfheal.note_version(lm.c)
    old = case(created_ts=time.time() + 1)                         # stopped under .370
    # the same release again, however often it starts: nothing
    for _ in range(3):
        assert lm.retry_after_upgrade(LP, BLOCKED, old) is False
    assert not seen["unblock"]
    time.sleep(1.2)
    monkeypatch.setattr(selfheal, "_running_version", lambda: "0.181.372")
    assert lm.retry_after_upgrade(LP, BLOCKED, old) is True and seen["unblock"]
    # it stopped again under .371; a restart of .371 changes nothing
    again = case(case_id="rc2", created_ts=time.time() + 1)
    assert lm.retry_after_upgrade(LP, BLOCKED, again) is False


@pytest.mark.parametrize("actor", ["engine", "lead_manager", "selfheal", "autoheal"])
def test_an_automatic_reset_does_not_empty_the_leads_count(tmp_path, actor):
    st, lm = _store(tmp_path)
    now = time.time()
    for i in range(12):
        _call(st, i, now - 3600 + i)

    def reset(who, ts):
        st.x("INSERT INTO transitions (ts, project_id, task_id, from_state, to_state, evidence, "
             "actor) VALUES (?,?,?,?,?,?,?)", (ts, "au", "T1", "BLOCKED", "READY",
                                               json.dumps({"reset_attempts": True}), who))
    reset(actor, now - 60)
    assert lm.lifetime_calls("au", "T1") == 12 and lm._budget_epoch("au", "T1") == 0.0
    reset("victor", now - 50)
    assert lm.lifetime_calls("au", "T1") == 0 and lm._budget_epoch("au", "T1") > 0


# ------------------------------------------------------------------ one coordinator per store

def running(tmp_path):
    root, _ = make_repo(tmp_path, "game", [T1])
    prof = write_profile(tmp_path, "game", root)
    return coordinator(tmp_path, [prof], {"game": write_ok("src/a.txt")})


def other_takes(store):
    store.set_meta("owner", json.dumps({"id": "other-pc:1", "beat": time.time()}))


def test_a_coordinator_whose_store_was_taken_stops(tmp_path):
    c = running(tmp_path)
    me, n = c.store.claim_owner(), []

    def after():
        n.append(1)
        if len(n) == 2:
            other_takes(c.store)
    c.after_tick.append(after)
    with pytest.raises(OwnerLost, match="other-pc:1"):
        c.run(poll_seconds=0, max_ticks=10, owner=me)
    assert len(n) == 2 and c.store.owner() == "other-pc:1"        # and it does not take it back
    c.store.release_owner(me)
    assert c.store.owner() == "other-pc:1"


def test_a_long_step_keeps_the_claim(tmp_path):
    """The keep-alive thread writes the owner record too, so a second coordinator cannot take
    the store while one step takes minutes."""
    c = running(tmp_path)
    me = c.store.claim_owner()
    c.store.set_meta("owner", json.dumps({"id": me, "beat": time.time() - 500}))
    life = cli._ProcessFiles(str(tmp_path / "state"), c, owner=me)
    try:
        assert life.keepalive_once({"label": "gate", "elapsed_s": 300})
    finally:
        life.close()
    assert time.time() - json.loads(c.store.meta("owner"))["beat"] < 60


def test_a_hand_run_tick_beside_a_running_coordinator_is_refused(tmp_path, monkeypatch):
    c = running(tmp_path)
    other_takes(c.store)
    ticked = []
    monkeypatch.setattr(c, "tick", lambda: ticked.append(1) or [])
    with pytest.raises(RuntimeError, match="another coordinator"):
        cli._dispatch(SimpleNamespace(cmd="tick"), c)
    assert not ticked
    c.store.set_meta("owner", "{}")
    assert cli._dispatch(SimpleNamespace(cmd="tick"), c) == 0 and ticked
    assert not c.store.owner()                                    # given back
