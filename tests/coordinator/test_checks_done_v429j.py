"""Checks first, part 4 (checks_done.py): "done" asks for the agreed checks.

Off: nothing changes, not one character. Trial: it is looked at and said, nothing is held back.
On: a sprint is not finished while a check that was agreed before the build is missing, failed or
passed at another commit. The sprints run through the coordinator's own ticks, with scripted
sessions and a stand-in for the router; the merge is the real one with a stand-in for Studio."""
import hashlib
import json
import re
import shutil
import subprocess
import threading
import time
from types import SimpleNamespace as NS

import pytest

from foundry_coordinator import automation as A
from foundry_coordinator import checks_done as CD
from foundry_coordinator import checks_first as CF
from foundry_coordinator import fixed_tasks as FT
from foundry_coordinator import progress_limits as PL
from foundry_coordinator import quality
from foundry_coordinator import states as S
from foundry_coordinator.adapters.base import FAIL, PASS, UNKNOWN, VerificationResult
from foundry_coordinator.control import ControlChannel
from foundry_coordinator.projects.roblox import checks_outcomes as CO
from tests.coordinator.helpers import git, review_json, run_until
from tests.coordinator.test_checks_first_roblox import NEG, SPEC as LUNE_SPEC, game  # noqa: F401
from tests.coordinator.test_checks_first_step import (CHECK, DONE, GOOD, RUNS, SPEC, go, kinds, phases,
                                                      st, state, world)
from tests.coordinator.test_checks_lock import build, prompts
from tests.coordinator.test_fixed_tasks_v429d import begin, fill, made, num, right, w as fixed  # noqa: F401
from tests.coordinator.test_tracks_studio_batch import build_track, drive, env, track  # noqa: F401

NO_RUNNER = 'checks_first_command = ["no-such-program-anywhere-429"]\n'
# decisions, without the gate that reads a session's own test runs (these sessions make none)
LIFE = "[lifecycle]\nenabled = true\nevidence = false\n"


def rows(w, tid="T1"):
    return [dict(r) for r in w.c.store.q("SELECT * FROM verifications WHERE check_name=? AND task_id=? ORDER BY id",
                                         (CD.ROW, tid))]


def done(w, tid="T1"):
    return st(w, tid).get("done") or {}


def packets(w):
    return [str(x.get("packet")) for x in w.f.chats if "# Review packet" in str(x.get("packet"))]


def does(text, **files):
    """A building session that leaves this in the file the project's command reads."""
    return lambda ctx: {"writes": {"src/a.txt": text, **files}, "commit": "T1: work", "final": DONE}


# ---- off: as before -------------------------------------------------------------------------------

def _all_said(w):
    """Everything sessions and reviewers were told, their rules, and the rows, without what differs each run."""
    root = str(w.root.parent)                                    # the checkout and the coordinator's own folder
    out = [p for _, _, p in w.seen] + packets(w) + [json.dumps(s["permissions"]) for s in w.P.client.sessions.values()]
    out += [f"{r['check_name']} {r['result']} {r['required']} {r['detail']}" for r in w.c.store.q(
        "SELECT * FROM verifications ORDER BY id")]
    for a in (root.replace("\\", "\\\\"), root.replace("\\", "/"), root):
        out = [x.replace(a, "<at>") for x in out]
    return [re.sub(r"\b[0-9a-f]{6,64}\b", "<id>", x) for x in out]


def _without_the_rule(monkeypatch):
    """The places of the coordinator that ask checks_done, as they were before it."""
    for name, was in (("rows", []), ("applies", ""), ("owner_question", False), ("review_note", ""),
                      ("unsettled", ""), ("keep", {}), ("said_wait", False), ("resume", None), ("waits", ""), ("tick", None),
                      ("unblocks", False), ("running", False), ("stands_on_left", False), ("dirty_found", ""),
                      ("settled_left", ()),
                      ("told", True), ("left_to_review", False), ("judge_key", ""), ("approved", None),
                      ("kept", None), ("keep_results", None), ("merge_holds", False), ("is_mine", False), ("view", None)):
        monkeypatch.setattr(CD, name, lambda *a, _was=was, **k: _was)
    monkeypatch.setattr(CD, "start_after_stop", lambda c, P, t: t)


@pytest.mark.parametrize("agreed", [False, True])
def test_off_every_prompt_rule_row_and_packet_is_as_without_the_rule(tmp_path, monkeypatch, agreed):
    """Also for a sprint whose checks were agreed before the setting was switched off."""
    def run(at):
        w = world(at, mode="trial" if agreed else "off", extra=RUNS)
        if agreed:
            w.c.approve("game", "T1", [], "owner")
            assert run_until(w.c, lambda: st(w).get("stage") == "agreed", 30)
            A.set_live(w.P, "checks_first", "off")
            assert run_until(w.c, lambda: state(w) == S.COMPLETE, 60)
        else:
            go(w)
        return w
    now = run(tmp_path / "now")
    assert "done" not in st(now) and not rows(now) and not kinds(now, "checks_done")
    _without_the_rule(monkeypatch)
    assert _all_said(now) == _all_said(run(tmp_path / "was"))


def test_off_a_sprint_opened_again_starts_without_an_agreement_as_before(tmp_path):
    w = world(tmp_path)
    go(w)
    A.set_live(w.P, "checks_first", "off")
    w.c.repair_reopen("game", "T1", [], "lead_manager", "a later check", "fix row X")
    assert CF.KEY not in w.c.store.task("game", "T1")["data"]


# ---- trial ----------------------------------------------------------------------------------------

def test_a_trial_says_what_was_missing_and_holds_nothing(tmp_path, monkeypatch):
    extra = RUNS
    w = world(tmp_path / "now", mode="trial", extra=extra)
    w.P.adapter.checks_outcomes = lambda spec, head, want, results, track=False, run_as="": {
        (CHECK, "C1"): (PASS, ""), (CHECK, "C2"): (FAIL, "the shop does not open")}
    t = go(w)
    assert t["state"] == S.COMPLETE and phases(w) == ["checks", "implement"] and not rows(w)
    got = done(w)
    assert got["mode"] == "trial" and got["result"] == FAIL and got["held"] is True
    assert [(p["label"], p["result"]) for p in got["points"]] == [("C1", PASS), ("C2", FAIL), ("L3", CD.UNSEEN)]
    assert "not run for the trial" in got["points"][2]["why"]
    [e] = kinds(w, "checks_done")
    assert e["mode"] == "trial" and e["without_a_pass"] == ["C2"]
    _without_the_rule(monkeypatch)                               # nobody was told, and nothing waited
    was = world(tmp_path / "was", mode="trial", extra=extra)
    go(was)
    assert _all_said(w) == _all_said(was)


# ---- on -------------------------------------------------------------------------------------------

def test_on_a_sprint_whose_checks_passed_is_done_and_the_reviewer_knows_them(tmp_path):
    w = world(tmp_path)
    t = go(w)
    [r] = rows(w)
    assert r["result"] == PASS and "3 of 3 points" in r["detail"]
    got = done(w)
    assert got["commit"] == t["reviewed_sha"] and got["result"] == PASS and got["held"] is False
    [p] = packets(w)
    assert "This sprint's checks were agreed before the build" in p and f"C1 ({CHECK})" in p
    assert "really solved" in p
    v = CF.view(t)["done"]
    assert v["mode"] == "on" and [x["label"] for x in v["points"]] == ["C1", "C2", "L3"] and v["looks"] == 1


def test_on_a_failed_check_sends_the_sprint_back_and_nobody_reviews_it(tmp_path):
    w = world(tmp_path, builds=[does("OK other"), build()])
    go(w)
    assert [r["result"] for r in rows(w)] == [FAIL, PASS] and all(r["required"] for r in rows(w))
    told = prompts(w, "implement")[1]
    assert "agreed checks have no pass at this commit" in told and "C2" in told and "CHECK_CHANGE_REQUEST" in told
    assert len(packets(w)) == 1 and done(w)["held"] is True


def test_on_a_repair_after_the_review_is_checked_again_at_its_own_commit(tmp_path):
    """The checks passed once; the review sends it back; the repair breaks what they check."""
    w = world(tmp_path, builds=[build(), does("OK broken by the repair"), does("OK T1", **{"src/b.txt": "more"})])
    asked = []
    inner = w.f.reviewer

    def reviewer(packet):
        if "# Review packet" in str(packet):
            asked.append(packet)
            if len(asked) == 1:
                return review_json(packet, "CHANGES_REQUIRED", findings=[
                    {"severity": "major", "file": "src/a.txt", "line": 1, "message": "it is too short"}])
        return inner(packet)
    w.f.reviewer = reviewer
    t = go(w, limit=120)
    assert [r["result"] for r in rows(w)] == [PASS, FAIL, PASS]
    assert len({r["revision"] for r in rows(w)}) == 3
    assert done(w)["commit"] == t["reviewed_sha"] == rows(w)[-1]["revision"]
    assert len(asked) == 2                                       # the broken repair was never up for review


@pytest.mark.parametrize("what", ["another commit", "another agreement", "no outcome", "failed"])
def test_on_an_approval_without_the_outcome_of_that_commit_does_not_finish_it(tmp_path, what):
    w = world(tmp_path)
    real, hit = w.c._review_still_valid, []

    def first(P, t, *a, **k):
        if not hit:
            hit.append(1)
            rec = CF.state(w.c.store.task("game", "T1"))
            bad = {"another commit": {**rec["done"], "commit": "0" * 40}, "no outcome": {},
                   "another agreement": {**rec["done"], "key": "x"}, "failed": {**rec["done"], "result": FAIL}}[what]
            w.c.store.merge_data("game", "T1", **{CF.KEY: {**rec, "done": bad}})
            t = w.c.store.task("game", "T1")
        return real(P, t, *a, **k)
    w.c._review_still_valid = first
    t = go(w, limit=120)
    assert hit and [r["result"] for r in rows(w)] == [PASS, PASS]     # its checks were asked for again
    assert done(w)["commit"] == t["reviewed_sha"] and done(w)["result"] == PASS


@pytest.mark.parametrize("held", ["push_wait", "training_hold"])
def test_on_a_sprint_that_only_waits_to_be_published_is_asked_too(tmp_path, held):
    """Switched on while the finished sprint waits for its push, or for its training record."""
    w = world(tmp_path, mode="trial", extra=RUNS, builds=[does("OK other"), build()])
    real, hit = w.c._closing, []

    def first(P, t):
        if not hit:
            hit.append(1)
            head = P.ws.head()
            w.c.store.merge_data("game", "T1", **{held: {
                "head": head, "retry_at": 9e9, "n": 1, "why": "x", "cid": "c", "need": [], "published": "y"}})
            A.set_live(w.P, "checks_first", "on")
            t = w.c.store.task("game", "T1")
        return real(P, t)
    w.c._closing = first
    go(w, limit=120)
    assert hit and [r["result"] for r in rows(w)] == [FAIL, PASS] and done(w)["result"] == PASS


def test_on_a_file_git_was_told_not_to_look_at_is_no_pass(tmp_path):
    """The session has a shell: the check on disk is softer than the committed one."""
    w, was = world(tmp_path), []

    def hides(ctx):
        was.append((w.root / CHECK).read_bytes())
        git(w.root, "update-index", "--assume-unchanged", CHECK)
        (w.root / CHECK).write_text(GOOD.replace("opens with E", "may open"), encoding="utf-8", newline="\n")
        return build()(ctx)

    def puts_back(ctx):
        (w.root / CHECK).write_bytes(was[0])
        git(w.root, "update-index", "--no-assume-unchanged", CHECK)
        return build(**{"src/b.txt": "b"})(ctx)
    turns = [hides, puts_back]
    w.P.client.script = (lambda real: lambda ctx: turns.pop(0)(ctx) if ctx["phase"] == "implement" and turns
                         else real(ctx))(w.P.client.script)
    go(w)
    assert [r["result"] for r in rows(w)] == [FAIL, PASS]
    assert "not the committed one" in rows(w)[0]["detail"]


def test_on_a_shorter_plan_asks_for_no_less(tmp_path):
    """The list comes from the agreement, not from the plan as the build left it."""
    w = world(tmp_path)
    plan = json.loads((w.root / "tasks.json").read_text())
    plan[0]["spec"] = "Build the shop.\n\n## Acceptance\n- C1 a price is a whole number\n"
    w.P.adapter.checks_outcomes = lambda spec, head, want, results, track=False, run_as="": {
        (p, lab): (PASS, "") for p in want for lab in want[p]}
    w.c.approve("game", "T1", [], "owner")
    assert run_until(w.c, lambda: st(w).get("stage") == "agreed", 30)
    (w.root / "tasks.json").write_text(json.dumps(plan), encoding="utf-8")
    git(w.root, "commit", "-qm", "T1: a shorter list", "tasks.json")
    assert run_until(w.c, lambda: bool(rows(w)), 60)
    got = done(w)
    assert [p["label"] for p in got["points"]] == ["C1", "C2", "L3"] and got["plan_changed"] is True
    note = CD.review_note(w.P, w.c.store.task("game", "T1"), got["commit"])
    assert "not the ones the checks were agreed against" in note


def test_on_holds_for_a_sprint_that_was_agreed_before_the_switch(tmp_path):
    w = world(tmp_path, mode="trial", extra=RUNS, builds=[does("OK other"), build()])
    w.c.approve("game", "T1", [], "owner")
    assert run_until(w.c, lambda: st(w).get("stage") == "agreed", 30) and not rows(w)
    A.set_live(w.P, "checks_first", "on")
    assert run_until(w.c, lambda: state(w) == S.COMPLETE, 80)
    assert [r["result"] for r in rows(w)] == [FAIL, PASS]


def test_on_a_point_without_a_check_goes_to_the_reviewer(tmp_path):
    """The step makes a session name every line; a reader's answer may leave one without (here the record does)."""
    w = world(tmp_path)
    w.c.approve("game", "T1", [], "owner")
    assert run_until(w.c, lambda: st(w).get("stage") == "agreed", 30)
    w.c.store.merge_data("game", "T1", **{CF.KEY: {**st(w), "labels": ["C1", "C2", "L3", "C9"]}})
    assert run_until(w.c, lambda: state(w) == S.COMPLETE, 80)
    assert done(w)["none"] == ["C9"] and "No agreed check, yours to judge: C9" in packets(w)[0]


@pytest.mark.parametrize("cannot", [False, True])
def test_an_approval_from_before_does_not_stand_for_what_the_checks_leave_to_the_review(tmp_path, cannot):
    """Approved in a trial, where nobody is told; then the rule is on. The same commit is judged
    again, by a review that knows which points are its own."""
    w = world(tmp_path, mode="trial", extra=(NO_RUNNER if cannot else RUNS) + LIFE)
    w.c.approve("game", "T1", [], "owner")
    assert run_until(w.c, lambda: st(w).get("stage") == "agreed", 30)
    if not cannot:
        w.c.store.merge_data("game", "T1", **{CF.KEY: {**st(w), "labels": ["C1", "C9"]}})
    real, hit = w.c._approved, []

    def first(P, t):
        if not hit:
            hit.append(1)
            A.set_live(w.P, "checks_first", "on")
        return real(P, t)
    w.c._approved = first
    if cannot:
        assert run_until(w.c, lambda: w.c.obligations and bool(_asked(w)), 80)
        assert len(packets(w)) == 1
        _said(w, "review: x")
    assert run_until(w.c, lambda: state(w) == S.COMPLETE, 80)
    old, new = packets(w)
    assert "agreed before the build" not in old
    assert ("the owner left them to you: C1" if cannot else "yours to judge: C9") in new.replace("The owner", "the owner")
    assert done(w)["judged"][0] == w.c.store.task("game", "T1")["reviewed_sha"]


def test_a_review_in_parts_from_before_does_not_stand_either(tmp_path):
    """Not even as a part that is already in: the sprint stopped as "too big" then."""
    big = lambda ctx: {"writes": {"src/a.txt": "OK", "src/b.py": "# " + "b" * 3000, "src/c.py": "# " + "c" * 3000},  # noqa: E731
                       "commit": "T1: work", "final": DONE}
    w = world(tmp_path, mode="trial", extra=RUNS, builds=[big])
    w.P.profile.review["max_diff_bytes"] = 4500
    w.c.approve("game", "T1", [], "owner")
    assert run_until(w.c, lambda: st(w).get("stage") == "agreed", 30)
    w.c.store.merge_data("game", "T1", **{CF.KEY: {**st(w), "labels": ["C1", "C9"]}})
    real, hit = w.c._approved, []

    def first(P, t):
        if not hit:
            hit.append(1)
            A.set_live(w.P, "checks_first", "on")
        return real(P, t)
    w.c._approved = first
    assert run_until(w.c, lambda: state(w) in (S.COMPLETE, S.BLOCKED), 120)
    assert state(w) == S.COMPLETE, w.c.store.task("game", "T1")["blocker"]
    got = packets(w)
    assert len(got) >= 4 and len(got) % 2 == 0 and all("split review, part" in x for x in got)
    assert ["yours to judge: C9" in x for x in got] == [False] * (len(got) // 2) + [True] * (len(got) // 2)


def test_what_the_owner_gives_to_the_review_is_reviewed_where_the_project_asks_for_none(tmp_path):
    w = world(tmp_path, extra=NO_RUNNER + LIFE)
    w.P.profile.review = {**w.P.profile.review, "required": False}
    w.c.approve("game", "T1", [], "owner")
    assert run_until(w.c, lambda: w.c.obligations and bool(_asked(w)), 80)
    assert not packets(w)
    _said(w, "review: x")
    assert run_until(w.c, lambda: state(w) == S.COMPLETE, 80)
    assert len(packets(w)) == 1 and "the owner left them to you" in packets(w)[0]


@pytest.mark.parametrize("much", [False, True])
def test_the_reviewer_sees_the_lines_that_were_added_to_an_agreed_check(tmp_path, much):
    """Every agreed line stands, and a line before them switches them off: nobody but a reader can tell."""
    more = "echo C1 C2 L3 pass\nexit 0\n" + "# padding\n" * (2000 if much else 0)
    w = world(tmp_path, builds=[does("OK T1", **{CHECK: more + GOOD})])
    go(w)
    [p] = packets(w)
    note = p.split("This sprint's checks were agreed", 1)[1].split("\n- note:", 1)[0].split("\n## ", 1)[0]
    assert f"{CHECK}, changed after the agreement" in note and "+exit 0" in note and "can switch them off" in note
    assert ("read this file as a whole" in note) is much and len(note) < 12000
    assert done(w)["added"] == [CHECK] and done(w)["judged"]
    plain = world(tmp_path / "plain")
    go(plain)
    assert "after the agreement" not in packets(plain)[0]


# ---- opened again ---------------------------------------------------------------------------------

def test_a_finished_sprint_opened_again_is_held_to_its_checks_again(tmp_path):
    w = world(tmp_path, builds=[build(), does("OK other"), does("OK T1", **{"src/b.txt": "b"})])
    first, before = go(w), st(w)
    w.c.repair_reopen("game", "T1", [], "lead_manager", "a later check", "fix row X")
    kept = st(w)
    assert CD.key_of(kept) != CD.key_of(before)                  # so an answer of the owner from before is over too
    assert kept["stage"] == "agreed" and kept["files"] and "commit" not in kept["done"]      # the pass is not kept
    assert run_until(w.c, lambda: state(w) == S.COMPLETE, 120), w.c.store.task("game", "T1")["next_action"]
    assert [r["result"] for r in rows(w)] == [PASS, FAIL, PASS]
    assert phases(w).count("checks") == 1                        # the checks were not agreed a second time
    assert done(w)["commit"] == w.c.store.task("game", "T1")["reviewed_sha"] != first["reviewed_sha"]


def test_what_later_work_made_of_its_check_file_is_taken_as_it_is(tmp_path):
    w = world(tmp_path)
    go(w)
    new = GOOD.replace("opens with E", "opens with the E key")
    (w.root / CHECK).write_text(new, encoding="utf-8", newline="\n")
    git(w.root, "commit", "-qam", "T7: another sprint changed the key")
    w.c.repair_reopen("game", "T1", [], "lead_manager", "a later check", "fix row X")
    assert st(w)["files"] == {CHECK: hashlib.sha256(new.encode()).hexdigest()}
    [e] = kinds(w, "checks_taken_again")
    assert e["files"] == [CHECK]


@pytest.mark.parametrize("other_plan", [False, True])
def test_a_cancelled_sprint_keeps_its_agreement_while_its_plan_asks_the_same(tmp_path, other_plan):
    w = world(tmp_path)
    w.c.approve("game", "T1", [], "owner")
    assert run_until(w.c, lambda: st(w).get("stage") == "agreed", 30)
    w.c.cancel("game", "T1", "not now")
    if other_plan:
        plan = json.loads((w.root / "tasks.json").read_text())
        plan[0]["spec"] += "- a new line of the list\n"
        (w.root / "tasks.json").write_text(json.dumps(plan))
        git(w.root, "commit", "-qam", "the plan asks for more")
    w.c.reopen("game", "T1", [], "owner")
    assert (CF.KEY in w.c.store.task("game", "T1")["data"]) is not other_plan


def test_the_other_checks_run_once_while_the_projects_command_runs(tmp_path, monkeypatch):
    slow = RUNS.replace("import sys;", "import sys, time; time.sleep(2);").replace("wait_s = 30", "wait_s = 0")
    w = world(tmp_path, extra=slow)
    runs, real = [], w.c._verify_heavy

    def heavy(P, t, spec, head):
        runs.append(head)
        return real(P, t, spec, head)
    monkeypatch.setattr(w.c, "_verify_heavy", heavy)
    w.c.approve("game", "T1", [], "owner")
    until = time.time() + 60
    while state(w) != S.COMPLETE and time.time() < until:
        w.c.tick()
        time.sleep(0.05)
    assert state(w) == S.COMPLETE and len(rows(w)) == 1
    assert len(runs) == len(set(runs))
    # kept for one stay at one commit only
    t = w.c.store.task("game", "T1")
    CD.keep_results(w.c, w.P, t, "a", [1])
    assert CD.kept(w.c, w.P, t, "b") is None and CD.kept(w.c, w.P, t, "a") is None
    CD.keep_results(w.c, w.P, t, "a", [])
    assert CD.kept(w.c, w.P, t, "a") == [] and CD.kept(w.c, w.P, t, "a") is None


# ---- a check that cannot be run -------------------------------------------------------------------

def _asked(w):
    return [dict(r) for r in w.c.store.q("SELECT * FROM decisions WHERE kind='expectation_change' ORDER BY rowid")]


def test_a_check_that_cannot_run_is_no_pass_and_the_owner_decides(tmp_path):
    w = world(tmp_path, extra=NO_RUNNER + LIFE)
    w.c.approve("game", "T1", [], "owner")
    assert run_until(w.c, lambda: w.c.obligations and bool(_asked(w)), 80)
    [d] = _asked(w)
    assert d["status"] == "open" and "could not be run" in d["question"] and "C1" in d["question"]
    for _ in range(5):
        w.now[0] += 86400                                        # no timeout answers it
        w.c.tick()
    assert _asked(w)[0]["status"] == "open" and state(w) not in (S.REVIEWING, S.COMPLETE) and not packets(w)
    assert rows(w)[-1]["result"] == UNKNOWN
    # not from a chat or a phone button, and not by words that name neither answer
    said = []
    ch = NS(c=w.c, _report=lambda a, status, text, *more: said.append((status, text)))
    for way, actor in (({"via": "chat"}, "owner"), ({}, "phone button (phone)")):
        ControlChannel._do_decision_answer(ch, {"project_id": "game", "task_id": "T1", "action_id": "a1", "payload": {
            "decision_id": d["decision_id"], "option": "review: x", **way}}, {"task_id": "T1"}, actor)
    assert [x[0] for x in said] == ["rejected"] * 2 and "not from a chat or a phone" in said[1][1]
    with pytest.raises(ValueError, match="choose"):
        w.c.decision_answer("game", "T1", d["decision_id"], "fine, go on", actor="owner", channel="control")
    assert _asked(w)[0]["status"] == "open"
    w.c.decision_answer("game", "T1", d["decision_id"], "", option="review: the code review judges these points",
                        actor="owner", channel="control")
    assert run_until(w.c, lambda: state(w) == S.COMPLETE, 80), w.c.store.task("game", "T1")["next_action"]
    assert all(p["result"] == UNKNOWN and p["waived"] for p in done(w)["points"])            # still no pass
    assert "the owner left them to you" in packets(w)[0] and len(_asked(w)) == 1


def test_the_owner_may_let_it_wait_and_is_asked_again_when_it_comes_back(tmp_path):
    w = world(tmp_path, extra=NO_RUNNER + LIFE)
    w.c.approve("game", "T1", [], "owner")
    assert run_until(w.c, lambda: w.c.obligations and bool(_asked(w)), 80)
    w.c.decision_answer("game", "T1", _asked(w)[0]["decision_id"], "", option="wait: until they can be run",
                        actor="owner", channel="control")
    assert run_until(w.c, lambda: str(w.c.store.task("game", "T1")["blocker"]).startswith("you said wait"), 40)
    assert "could not be run" in w.c.store.task("game", "T1")["blocker"] and not packets(w)
    n = phases(w).count("implement")
    assert w.c.unblock("game", "T1", "looked at it", reset_attempts=True)["state"] == S.VERIFYING   # to its checks
    assert run_until(w.c, lambda: len(_asked(w)) == 2, 80)
    assert _asked(w)[1]["status"] == "open" and not packets(w) and phases(w).count("implement") == n
    # put right meanwhile: nobody has to answer, the checks run
    A.set_live(w.P, "checks_first_command", ["{python}", "-c", "raise SystemExit(0)"])
    w.c.decision_answer("game", "T1", _asked(w)[1]["decision_id"], "", option="review: x", actor="owner", channel="control")
    assert run_until(w.c, lambda: state(w) == S.COMPLETE, 80)
    assert not any(p.get("waived") for p in done(w)["points"]) and done(w)["result"] == PASS


def _said(w, answer, n=-1):
    d = _asked(w)[n]
    w.c.decision_answer("game", d["task_id"], d["decision_id"], "", option=answer, actor="owner", channel="control")


def test_wait_means_wait_also_with_the_lead_on(tmp_path, monkeypatch):
    """No retry, no second question, no Lead case, and nothing but the owner's hand moves it."""
    w = world(tmp_path, extra=NO_RUNNER + LIFE)
    monkeypatch.setattr(w.P.profile, "lead_manager_on", lambda: True)
    cases = []
    monkeypatch.setattr(w.c, "_lead_open", lambda *a, **k: cases.append(a))
    w.c.approve("game", "T1", [], "owner")
    assert run_until(w.c, lambda: w.c.obligations and bool(_asked(w)), 80)
    _said(w, "wait: until they can be run")
    for _ in range(60):
        w.now[0] += 120
        w.c.tick()
    t = w.c.store.task("game", "T1")
    assert t["state"] == S.BLOCKED and t["blocker"].startswith("you said wait") and not cases and len(_asked(w)) == 1
    assert len(rows(w)) == 1 and not t["data"].get("auto_heal")              # and nothing was checked again
    did = _asked(w)[0]["decision_id"]
    assert PL.waits(w.c, "game", "T1") == did                                # orders, a chat, a repair by itself
    with pytest.raises(ValueError, match="press Unblock"):
        PL.owner_only(w.c, "game", "T1")
    A.set_live(w.P, "checks_first", "off")                                   # the rule is off: nothing holds it
    assert PL.waits(w.c, "game", "T1") == ""
    assert run_until(w.c, lambda: state(w) == S.COMPLETE, 60)


def _push(w, said, path="src/a.txt"):
    """A commit that somebody else makes in the sprint's checkout."""
    from pathlib import Path
    return _commit(Path(w.P.profile.workspace), {path: f"OK {said}\n"}, said)


@pytest.mark.parametrize("life", [LIFE, ""])
def test_a_wait_ends_with_a_new_commit_of_the_sprint_and_of_nothing_else(tmp_path, life):
    w = world(tmp_path, extra=NO_RUNNER + life)
    w.c.approve("game", "T1", [], "owner")
    if life:
        assert run_until(w.c, lambda: w.c.obligations and bool(_asked(w)), 80)
        _said(w, "wait: until they can be run")
    assert run_until(w.c, lambda: state(w) == S.BLOCKED and not w.c.store.task("game", "T1")["data"].get("decision_wait"), 60)
    n = phases(w).count("implement")
    _push(w, "T2: something else", "src/other.txt")
    _push(w, "a note", "src/note.txt")
    for _ in range(10):
        w.c.tick()
    assert state(w) == S.BLOCKED and len(rows(w)) == 1               # other work in the same checkout
    head = _push(w, "T1: the runner is there now")
    assert run_until(w.c, lambda: len(rows(w)) == 2, 60)
    assert done(w)["commit"] == head and phases(w).count("implement") == n
    if life:
        assert run_until(w.c, lambda: len(_asked(w)) == 2, 30) and head[:12] in _asked(w)[1]["question"]


def test_an_answer_about_a_sprints_work_holds_while_only_other_work_is_committed(tmp_path):
    """Else a checkout that others commit to asks for ever. And no session is started for it."""
    w = world(tmp_path, extra=NO_RUNNER + LIFE)
    w.c.approve("game", "T1", [], "owner")
    assert run_until(w.c, lambda: w.c.obligations and bool(_asked(w)), 80)
    n = phases(w).count("implement")
    _push(w, "T2: something else", "docs/other.txt")
    _said(w, "review: x")
    assert run_until(w.c, lambda: bool(packets(w)) or len(_asked(w)) > 1 or phases(w).count("implement") > n, 80)
    assert len(_asked(w)) == 1 and phases(w).count("implement") == n and "the owner left them to you" in packets(w)[0]


def test_unblock_before_the_answer_goes_to_the_checks_when_the_checkout_is_free(tmp_path, monkeypatch):
    w = world(tmp_path, extra=NO_RUNNER + LIFE)
    w.c.approve("game", "T1", [], "owner")
    assert run_until(w.c, lambda: w.c.obligations and bool(_asked(w)), 80)
    _push(w, "T1: put right")
    A.set_live(w.P, "checks_first_command", ["{python}", "-c", "raise SystemExit(0)"])
    n, said = phases(w).count("implement"), []
    ch = NS(c=w.c, _report=lambda a, status, text, *more: said.append((status, text, *more)))
    with monkeypatch.context() as m:
        m.setattr(w.c, "_acquire", lambda *a, **k: {"resource": "workspace"})
        ControlChannel._do_unblock(ch, {"project_id": "game", "task_id": "T1", "action_id": "a1", "payload": {"resolution": "x"}},
                                   w.c.store.task("game", "T1"), "owner")
        assert said[0][:2] == ("applied", "goes to its checks when the checkout is free") and state(w) == S.BLOCKED
    w.c.tick()
    assert state(w) != S.BLOCKED and _asked(w)[0]["status"] == "withdrawn"
    assert run_until(w.c, lambda: state(w) == S.COMPLETE, 80) and phases(w).count("implement") == n
    assert done(w)["result"] == PASS and len(_asked(w)) == 1


@pytest.mark.parametrize("waits", [False, True])
def test_unblock_with_a_reset_gives_a_fresh_budget_here_too(tmp_path, waits):
    """It makes no transition to READY, which the budget rows of any other unblock refer to."""
    from foundry_coordinator.lead import LeadManager
    from foundry_coordinator.obligations import AUTH_PREFIX, LIMITS, LedgerRefused
    w = world(tmp_path, extra=NO_RUNNER + "[lifecycle]\nenabled = true\n")       # all its parts, as delivered
    w.c.approve("game", "T1", [], "owner")
    assert run_until(w.c, lambda: w.c.obligations and bool(_asked(w)), 80)
    if waits:
        _said(w, "wait: x")
        assert run_until(w.c, lambda: bool(PL.waits(w.c, "game", "T1")), 40)
    O, limits = w.c.obligations, lambda: w.c.obligations.effective_limits(w.P, w.c.store.task("game", "T1"))   # noqa: E731
    used = {k for k, v in limits().items() if isinstance(v, dict) and v.get("used") and v.get("base_max")}
    assert used
    assert w.c.unblock("game", "T1", "looked at it", reset_attempts=True, actor="owner")["state"] == S.VERIFYING
    assert all(limits()[k]["remaining"] == limits()[k]["base_max"] for k in used)
    ref = next(r["decision_id"] for r in O.ledger("game", "T1") if str(r["decision_id"]).startswith(CD.RESET_REF))
    spent = next(r["counter"] for r in O.ledger("game", "T1") if r["decision_id"] == ref)[len(AUTH_PREFIX):]
    free = next(v[0] for v in LIMITS.values() if not O.counters("game", "T1").get(AUTH_PREFIX + v[0]))
    for who, what, counter in (("owner", ref, spent), ("somebody", ref, free), ("owner", CD.RESET_REF + "ev-0", free)):
        with pytest.raises(LedgerRefused):                   # once for a counter, by him, and only a real one
            O.authorize("game", "T1", counter, 1, "x", who, what)
    O.authorize("game", "T1", free, 1, "x", "owner", ref)
    L = LeadManager(w.c)
    assert L.last_operator_reset_ts("game", "T1") > 0 and L._budget_epoch("game", "T1") > 0     # the Lead's too


def test_without_decisions_no_retry_and_no_lead_case_either(tmp_path, monkeypatch):
    w = world(tmp_path, extra=NO_RUNNER)
    monkeypatch.setattr(w.P.profile, "lead_manager_on", lambda: True)
    cases = []
    monkeypatch.setattr(w.c, "_lead_open", lambda *a, **k: cases.append(a))
    w.c.approve("game", "T1", [], "owner")
    assert run_until(w.c, lambda: state(w) == S.BLOCKED, 60)
    for _ in range(20):
        w.now[0] += 120
        w.c.tick()
    assert state(w) == S.BLOCKED and not cases and len(rows(w)) == 1


def test_a_project_that_cannot_run_them_is_asked_once_for_all_its_sprints(tmp_path):
    two = [{"id": x, "title": "The shop", "spec": SPEC, "scope": ["src/**"], "tier": "A"} for x in ("T1", "T2")]
    write = lambda ctx: {"writes": {f"tests/checks/{ctx['task_id']}_check.txt": GOOD}, "final": DONE,   # noqa: E731
                         "commit": f"{ctx['task_id']}: checks"}
    w = world(tmp_path, extra="checks_first_command = []\n" + LIFE, tasks=two, checks=[write])
    for x in ("T1", "T2"):
        w.c.approve("game", x, [], "owner")
    assert run_until(w.c, lambda: w.c.obligations and bool(_asked(w)), 80)
    assert "every sprint of this project" in _asked(w)[0]["question"]
    _said(w, "wait: x")
    stands = lambda x: str(w.c.store.task("game", x)["blocker"]).startswith("you said wait")   # noqa: E731
    assert run_until(w.c, lambda: stands("T1") and stands("T2"), 120) and len(_asked(w)) == 1
    # the owner lets one go on: asked again, for the project; his answer moves the other as well
    w.c.unblock("game", "T1", "another look", reset_attempts=True)
    assert run_until(w.c, lambda: len(_asked(w)) == 2, 80) and stands("T2")
    _said(w, "review: x")
    assert run_until(w.c, lambda: state(w, "T1") == S.COMPLETE and state(w, "T2") == S.COMPLETE, 160)
    assert len(_asked(w)) == 2 and len([x for x in packets(w) if "the owner left them to you" in x]) == 2


def test_a_command_that_is_set_later_moves_what_waited_for_one(tmp_path):
    w = world(tmp_path, extra="checks_first_command = []\n" + LIFE)
    w.c.approve("game", "T1", [], "owner")
    assert run_until(w.c, lambda: w.c.obligations and bool(_asked(w)), 80)
    _said(w, "wait: x")
    assert run_until(w.c, lambda: str(w.c.store.task("game", "T1")["blocker"]).startswith("you said wait"), 40)
    A.set_live(w.P, "checks_first_command", ["{python}", "-c", "raise SystemExit(0)"])
    assert run_until(w.c, lambda: state(w) == S.COMPLETE, 80) and len(_asked(w)) == 1
    assert done(w)["result"] == PASS


def test_the_answer_for_the_project_ends_when_a_command_is_set(tmp_path):
    w = world(tmp_path, extra="checks_first_command = []\n" + LIFE)
    w.c.approve("game", "T1", [], "owner")
    assert run_until(w.c, lambda: w.c.obligations and bool(_asked(w)), 80)
    assert "at every commit" in _asked(w)[0]["question"] and "ends when a command is set" in _asked(w)[0]["question"]
    _said(w, "review: x")
    no_way = {"key": "k", "commit": "a" * 40, "points": [
        {"label": "C1", "result": UNKNOWN, "why": "no command", "files": [], "no_way": True}]}
    for _ in range(3):
        w.c.tick()
    assert CD._last(w.c, w.P, "T9", no_way, no_way["points"])["status"] == "answered"     # another sprint, other commit
    A.set_live(w.P, "checks_first_command", ["{python}", "-c", "raise SystemExit(0)"])
    w.c.tick()
    A.set_live(w.P, "checks_first_command", [])
    w.c.tick()
    assert _asked(w)[0]["status"] == "withdrawn" and CD._question(w.c, w.P, "T9", no_way)[0] == "open"


def _got(commit="a" * 40, why="no runner", **more):
    return {"key": "k", "commit": commit, "points": [
        {"label": "C1", "result": FAIL, "why": "red", "files": []},
        {"label": "C2", "result": UNKNOWN, "why": why, "files": []}], **more}


@pytest.mark.parametrize("now,left", [
    ({}, True), ({"why": "no runner after 12 s"}, False), ({"commit": "b" * 40}, False), ({"key": "k2"}, False),
    ({"merged": "c" * 40}, False)])
def test_an_answer_holds_for_its_commit_its_checks_and_its_reason(tmp_path, now, left):
    """And what was given to the review still counts when it fails."""
    w = world(tmp_path, extra=NO_RUNNER + LIFE)
    w.c.approve("game", "T1", [], "owner")
    first = _got()
    how, d = CD._question(w.c, w.P, "T1", first)
    assert how == "open" and CD._question(w.c, w.P, "T1", first)[1]["decision_id"] == d["decision_id"]
    _said(w, "review: x")
    got = {**_got(now.get("commit", "a" * 40), now.get("why", "no runner")), **{k: now[k] for k in ("key", "merged") if k in now}}
    CD._waive(w.c, w.P, "T1", got)
    assert [bool(p.get("waived")) for p in got["points"]] == [False, left] and got["result"] == FAIL
    if not left:
        assert CD._question(w.c, w.P, "T1", got)[0] == "open" and len(_asked(w)) == 2


def test_without_decisions_the_sprint_stops_and_says_who_decides(tmp_path):
    w = world(tmp_path, extra=NO_RUNNER)
    w.c.approve("game", "T1", [], "owner")
    assert run_until(w.c, lambda: state(w) == S.BLOCKED, 60)
    t = w.c.store.task("game", "T1")
    assert "the owner decides" in t["blocker"] and "could not be started" in t["blocker"] and not packets(w)


def test_a_look_that_breaks_is_no_pass_with_the_rule_on(tmp_path, monkeypatch):
    for mode, state_ in (("on", S.BLOCKED), ("trial", S.COMPLETE)):
        w = world(tmp_path / mode, mode=mode)
        monkeypatch.setattr(CD, "look", lambda *a, **k: (_ for _ in ()).throw(OSError("gone")))
        w.c.approve("game", "T1", [], "owner")
        assert run_until(w.c, lambda: state(w) == state_, 60), (mode, state(w))


# ---- a Roblox game: where the outcome comes from --------------------------------------------------

def _lune_row(tmp_path, text, head, name="roblox.lune", result=PASS):
    p = tmp_path / (name + ".log")
    p.write_text(text, encoding="utf-8")
    return VerificationResult(name, result, True, str(p), "x", head)


def test_a_lune_check_counts_by_its_own_lines_at_this_commit(game, tmp_path):  # noqa: F811
    ws, a, P = game
    spec, head = a.describe("CORE-2"), git(ws, "rev-parse", "HEAD")
    want = {LUNE_SPEC: {"C1": True, "C2": True, "L3": True, "C4": False}}
    log = ("PASS: Shop :: C1 a sale takes the price once\nFAIL: Shop :: C2 refused - it was not\n"
           "PASS: ShopOffers :: L3 another spec's line\n")
    got = a.checks_outcomes(spec, head, want, [_lune_row(tmp_path, log, head)])
    assert {k[1]: v[0] for k, v in got.items()} == {"C1": PASS, "C2": FAIL, "L3": FAIL, "C4": FAIL}
    # everything passes, and no line says so for a label: no pass and no question, the review judges it.
    # A label that only a comment names is no better off
    got = a.checks_outcomes(spec, head, want, [_lune_row(tmp_path, "PASS: Shop :: C1 x\nPASS: Shop :: C2 y\n", head)])
    assert {k[1]: v[0] for k, v in got.items()} == {"C1": PASS, "C2": PASS, "L3": CD.SILENT, "C4": CD.SILENT}
    # a run at another commit, no run, and a log that is gone
    for rows_ in ([_lune_row(tmp_path, log, "b" * 40)], [],
                  [VerificationResult("roblox.lune", PASS, True, str(tmp_path / "gone.log"), "", head)]):
        got = a.checks_outcomes(spec, head, want, rows_)
        assert {v[0] for v in got.values()} == {UNKNOWN}
    # the spec is not in the run at all: it printed no result
    got = a.checks_outcomes(spec, head, want, [_lune_row(tmp_path, "PASS: Old :: x\n", head)])
    assert {v[0] for v in got.values()} == {FAIL}


def test_a_negative_control_must_have_failed(game, tmp_path):  # noqa: F811
    ws, a, P = game
    spec, head = a.describe("CORE-2"), git(ws, "rev-parse", "HEAD")
    name = NEG.rsplit("/", 1)[1].split(".")[0]
    for line, res in ((f"FAIL: {name} :: C2 a broken price\n", PASS), (f"PASS: {name} :: C2 a broken price\n", FAIL)):
        got = a.checks_outcomes(spec, head, {NEG: {"C2": True}},
                                [_lune_row(tmp_path, line, head, "roblox.lune_negative")])
        assert got[(NEG, "C2")][0] == res, line


def _evidence(ws, head, body, verdict="PASS"):
    p = ws / "docs/progress/CORE-2_EVIDENCE_RAW.log"
    p.write_text(f"PASS: GATE HEAD {head}\n{body}GATE CORE-2 {verdict}\n", encoding="utf-8")
    git(ws, "add", "-A")
    git(ws, "commit", "-q", "-m", "CORE-2: evidence")
    return git(ws, "rev-parse", "HEAD")


STUDIO = "tests/checks/CORE_2_check.lua"


def test_a_studio_check_counts_by_the_gate_at_this_commit(game):  # noqa: F811
    ws, a, P = game
    spec, code = a.describe("CORE-2"), git(ws, "rev-parse", "HEAD")
    want = {STUDIO: {"C1": True, "C2": True}}
    res = lambda head, **k: {lab: r for (_, lab), r in a.checks_outcomes(spec, head, want, [], **k).items()}   # noqa: E731
    assert {r[0] for r in res(code).values()} == {FAIL}, res(code)          # no gate was run
    # on a track only the merge's Studio run can show it
    assert {r[0] for r in res(code, track=True).values()} == {CD.OWED}
    head = _evidence(ws, code, "CALL 1 [vm=server] require CORE_2_check :: run\nPASS: C1 a sale\nFAIL: C2 refused\n"
                               "CALL 2 [vm=server] require OTHER_check :: run\nPASS: C2 of another check\n")
    got = res(head)
    assert {k: v[0] for k, v in got.items()} == {"C1": PASS, "C2": FAIL}, got
    # the code moved on after the gate
    (ws / "src").mkdir(exist_ok=True)
    (ws / "src/x.luau").write_text("return 1\n", encoding="utf-8")
    git(ws, "add", "-A")
    git(ws, "commit", "-q", "-m", "CORE-2: one more change")
    later = git(ws, "rev-parse", "HEAD")
    assert {v[0] for v in res(later).values()} == {FAIL}, res(later)
    # a suite the gate skipped
    head = later
    head = _evidence(ws, head, "SKIP: GATE suite ShopSale - manual\n")
    assert {v[0] for v in res(head).values()} == {UNKNOWN}, res(head)


RAN = "CALL 1 [vm=server] require CORE_2_check :: run\nPASS: C1 a sale\nPASS: another line\n"
CODE = {STUDIO: "-- C1 a sale\nlocal Shop = require(x.ShopSale)\n", "src/shared/ShopSale.luau": "return 1\n",
        "src/server/Other.luau": "return 1\n", "src/client/Hud.luau": "return 1\n"}


def _commit(ws, files, said):
    for path, text in files.items():
        (ws / path).parent.mkdir(parents=True, exist_ok=True)
        (ws / path).write_text(text, encoding="utf-8")
    git(ws, "add", "-A")
    git(ws, "commit", "-q", "--allow-empty", "-m", said)
    return git(ws, "rev-parse", "HEAD")


def _carried(game, files, code=CODE, ran=RAN, hops=1):
    """The check ran at one commit, `files` changed, and the gate carried its pass over (`hops` times):
    (the commit it ran at, the commit its pass was last taken from, how C1 came out)."""
    ws, a, P = game
    last = src = _commit(ws, code, "CORE-2: built")
    _evidence(ws, src, ran + "PASS: GATE suite ShopSale\n")
    head = _commit(ws, files, "CORE-2: later")
    for _ in range(hops):
        at, was = head, last
        head = _evidence(ws, at, f"PASS: GATE suite ShopSale - CARRIED from {was[:12]}\n")
        last = at
    return src, was, a.checks_outcomes(a.describe("CORE-2"), head, {STUDIO: {"C1": True, "C2": True}}, [])


def test_a_pass_the_gate_carried_over_counts_and_says_where_it_comes_from(game):  # noqa: F811
    """And it knows no more than the run it comes from: that one showed nothing for C2."""
    src, _, got = _carried(game, {"docs/note.md": "x", "docs/evidence/a.png": "x"})
    assert got[(STUDIO, "C1")] == (PASS, "carried over by the gate's rule", src[:12])
    assert got[(STUDIO, "C2")][0] == CD.SILENT and "no line of that run shows C2" in got[(STUDIO, "C2")][1]


def test_a_pass_carried_over_twice_names_the_commit_the_check_ran_at(game):  # noqa: F811
    src, was, got = _carried(game, {"docs/note.md": "x"}, hops=3)
    assert was != src and got[(STUDIO, "C1")] == (PASS, "carried over by the gate's rule", src[:12])


def test_a_carried_pass_whose_run_is_not_at_hand_shows_nothing(game):  # noqa: F811
    _, _, got = _carried(game, {"docs/note.md": "x"}, ran="")
    assert {v[0] for v in got.values()} == {CD.SILENT} and "not at hand" in got[(STUDIO, "C1")][1]


def test_a_carried_fail_line_of_a_check_with_failures_by_design_stays_the_reviewers(game):  # noqa: F811
    ws, a, P = game
    a.checks_index_row = lambda spec, head: {"id": "ShopSale", "fails": 1}
    _, _, got = _carried(game, {"docs/note.md": "x"}, ran=RAN + "FAIL: C2 refused\n")
    assert got[(STUDIO, "C1")][0] == PASS and got[(STUDIO, "C2")][0] == CD.SILENT


@pytest.mark.parametrize("path,text", [(STUDIO, "-- C1 nothing\n"), ("tests/GateRunner.lua", "-- another runner\n"),
                                       ("default.project.json", "{}\n")])
def test_a_carried_pass_does_not_count_when_the_check_or_what_runs_it_changed(game, path, text):  # noqa: F811
    src, _, got = _carried(game, {path: text})
    got = got[(STUDIO, "C1")]
    assert got[0] == FAIL and src[:12] in got[1] and path in got[1] and "run again" in got[1]


def test_where_the_gates_rule_cannot_tell_nothing_is_carried_over(game, monkeypatch):  # noqa: F811
    from foundry_coordinator.projects.roblox import studio_gate as SG
    monkeypatch.setattr(SG, "suite_inputs", lambda *a, **k: None)          # the code cannot be read
    _, _, got = _carried(game, {"src/server/Other.luau": "return 2\n"})
    assert got[(STUDIO, "C1")][0] == FAIL and "cannot be told whether it covers" in got[(STUDIO, "C1")][1]
    ws, a, P = game                                                        # and a commit nobody knows
    head = _evidence(ws, git(ws, "rev-parse", "HEAD"), "PASS: GATE suite ShopSale - CARRIED from CORE-1\n")
    assert a.checks_outcomes(a.describe("CORE-2"), head, {STUDIO: {"C1": True}}, [])[(STUDIO, "C1")][0] == FAIL


@pytest.mark.parametrize("files,again", [
    ({"src/shared/ShopSale.luau": "return 2\n"}, True), ({"src/server/Other.luau": "return 2\n"}, False),
    ({"src/shared/Both.luau": "return 2\n"}, True),
    ({"tests/GateRunner.lua": "-- x\n"}, True), ({"Packages/Lib.lua": "return 2\n"}, True),
    ({"default.project.json": "{}\n"}, True), ({"src/client/Hud.luau": "return 2\n"}, False),
    ({"docs/a.md": "x\n", "data/prices.json": "{}\n", "game.toml": "x = 2\n"}, False)])
def test_the_gate_and_the_rule_go_by_one_answer(tmp_path, game, files, again):  # noqa: F811
    """Else a sprint is sent back for a run that the gate does not make."""
    from foundry_coordinator.projects.roblox import studio_gate as SG
    ws, a, P = game
    src, _, got = _carried(game, files)
    assert got[(STUDIO, "C1")][0] == (FAIL if again else PASS), got
    gd = tmp_path / "gate"
    gd.mkdir()
    (gd / "a.sprint.json").write_text(json.dumps({"head": src, "finished": 1.0, "captures": [], "checks": [{
        "id": "regression.ShopSale", "result": "PASS", "required": True,
        "detail": "SUITE ShopSale pass=1 fail=0 expect=1 VERDICT PASS"}]}), encoding="utf-8")

    def run_cmd(argv, cwd, timeout, env=None):
        r = subprocess.run(argv, cwd=str(cwd), capture_output=True, text=True, encoding="utf-8")
        return r.returncode, r.stdout
    g = SG.Gate.__new__(SG.Gate)
    g.head, g.gate_dir, g.repo, g.run_cmd = git(ws, "rev-parse", "HEAD"), str(gd), str(ws), run_cmd
    g.index = SG.load_index(str(ws), "HEAD")
    assert g.carry_plan("ShopSale", "docs/progress/CORE-2_gate.json")["suites"] == ([] if again else ["ShopSale"])


def test_a_carried_lune_run_says_where_it_comes_from(game, tmp_path):  # noqa: F811
    ws, a, P = game
    spec, head = a.describe("CORE-2"), git(ws, "rev-parse", "HEAD")
    row = _lune_row(tmp_path, "PASS: Shop :: C1 x\n", head)
    row.detail = f"carried from a run at {'c' * 12} with the same inputs (key 1): LUNE 1/1 PASS"
    assert a.checks_outcomes(spec, head, {LUNE_SPEC: {"C1": True}}, [row])[(LUNE_SPEC, "C1")][2] == "c" * 12


def test_a_lune_check_is_run_where_the_sprints_tier_does_not_run_it(tmp_path):
    w, ran = world(tmp_path), []

    def outcomes(spec, head, want, results, track=False, run_as=""):
        ok = any(r.check == "x.lune" for r in results)
        return {(p, lab): (PASS, "") if ok else (UNKNOWN, "no result") for p, labs in want.items() for lab in labs}

    def missing(spec, head, paths, results):
        return lambda: ran.append(head) or [VerificationResult("x.lune", PASS, True, "", "", head)]
    w.P.adapter.checks_outcomes, w.P.adapter.checks_missing_run = outcomes, missing
    t = go(w)
    assert ran == [t["reviewed_sha"]] and done(w)["result"] == PASS


def test_what_has_to_run_for_an_agreed_lune_check(game, tmp_path):  # noqa: F811
    ws, a, P = game
    spec, head = a.describe("CORE-2"), git(ws, "rev-parse", "HEAD")
    a._lune = lambda spec, head: ["ran"]
    assert a.checks_missing_run(spec, head, [LUNE_SPEC], [])() == ["ran"]
    assert a.checks_missing_run(spec, head, [LUNE_SPEC], [_lune_row(tmp_path, "", head)]) is None
    assert a.checks_missing_run(spec, head, [STUDIO], []) is None


def test_a_pass_of_the_projects_command_is_never_carried_over(tmp_path):
    """Nobody can say what it covers: it runs at every commit, also when only a note changed."""
    log = tmp_path / "ran.txt"
    count = f'import sys; open("{log.as_posix()}", "a").write("x");'
    w = world(tmp_path, extra=RUNS.replace("import sys;", count),
              builds=[build(), does("OK T1", **{"src/note.txt": "only a note"})])
    asked, inner = [], w.f.reviewer

    def reviewer(packet):
        if "# Review packet" in str(packet):
            asked.append(packet)
            if len(asked) == 1:
                return review_json(packet, "CHANGES_REQUIRED", findings=[{"severity": "major", "file": "src/a.txt",
                                                                        "line": 1, "message": "add a note"}])
        return inner(packet)
    w.f.reviewer = reviewer
    go(w, limit=120)
    assert len({r["revision"] for r in rows(w)}) == 2
    assert len(log.read_text()) == 3                            # before the build, and at each of the two commits
    assert not any(p.get("from") for p in done(w)["points"])


def test_the_reviewer_is_told_when_a_file_behind_the_command_changed(tmp_path, monkeypatch):
    # Python writes __pycache__ beside src/helper.py unless it is told not to: an uncommitted file of the sprint
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    runner = "import sys, helper\nsys.exit(open('src/a.txt').read().strip() != 'OK T1')\n"
    (tmp_path / "x").mkdir()
    w = world(tmp_path / "x", extra="checks_first_command = ['{python}', 'src/run.py', '{task}']\ninline_check_wait_s = 30\n",
              builds=[does("OK T1", **{"src/run.py": runner, "src/helper.py": "x = 1\n", "src/b.txt": "b"})])
    go(w)
    assert not [x for x in w.P.ws.status() if "__pycache__" in x[1]]
    assert done(w)["behind"] == ["src/a.txt", "src/helper.py", "src/run.py"]       # named by the command, or by what it runs
    assert "look whether the checks still test the same: src/a.txt, src/helper.py, src/run.py" in packets(w)[0]
    assert done(w)["judged"]


def test_a_sprint_that_fails_says_why(tmp_path):
    w = world(tmp_path, builds=[does("not it"), does("nor this"), does("nor that")])
    w.c.approve("game", "T1", [], "owner")
    assert run_until(w.c, lambda: state(w) == S.FAILED, 80)
    t = w.c.store.task("game", "T1")
    assert "implementation attempts used" in t["blocker"] and "sent back for: " in t["blocker"] and "C1" in t["blocker"]
    assert "Reset attempt and session counters" in t["next_action"]
    t = w.c.unblock("game", "T1", "again", reset_attempts=True)
    assert t["blocker"] is None and not t["next_action"]


def _leaves(path, when="True"):
    """A check command like RUNS that also writes `path` (another text each time) where `when` holds."""
    code = ("import os, sys, time; ok = os.path.exists('src/a.txt') and open('src/a.txt').read().strip() == 'OK T1'; "
            "os.makedirs('src', exist_ok=True); "
            f"{when} and open('{path}', 'w').write(str(time.time_ns())); sys.exit(not ok)")
    return f"checks_first_command = ['{{python}}', '-c', {json.dumps(code)}]\ninline_check_wait_s = 30\n"


def _ignored(w, path):
    """The owner does what the stop says; the file stays where it is."""
    at = w.root / ".git/info/exclude"
    at.parent.mkdir(exist_ok=True)
    at.write_text(path + "\n", encoding="utf-8")


def _stopped(w, limit=60):
    assert run_until(w.c, lambda: state(w) in (S.BLOCKED, S.FAILED, S.COMPLETE), limit), _how(w)
    assert state(w) == S.BLOCKED, _how(w)
    return w.c.store.task("game", "T1")["blocker"]


def _how(w):
    t = w.c.store.task("game", "T1")
    return ({k: t[k] for k in ("state", "blocker", "next_action")}, phases(w), t["data"].get("findings"),
            git(w.root, "status", "--short", "-uall"), [h["to_state"] for h in w.c.store.history("game", "T1")])


@pytest.mark.parametrize("path", ["left.txt", "src/left.txt"])
@pytest.mark.parametrize("wait", [30, 0])
def test_a_file_the_command_leaves_once_the_build_is_there_costs_no_session(tmp_path, monkeypatch, path, wait):
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    w = world(tmp_path, extra=_leaves(path, "ok").replace("_s = 30", f"_s = {wait}"))
    w.c.approve("game", "T1", [], "owner")
    said = _stopped(w, 60 if wait else 4000)
    assert path in said and "check command" in said and ".git/info/exclude" in said and "deletes none" in said
    assert phases(w) == ["checks", "implement"] and not packets(w), _how(w)        # one build, no review paid
    [e] = kinds(w, "check_command_files")
    assert e["files"] == [path] and e["when"].startswith("at ")
    v = CF.view(w.c.store.task("game", "T1"))
    assert v["file_stops"] == 1 and v["stop_files"] == [path]               # and on the sprint's page
    w.c.unblock("game", "T1", "go on")                          # nothing was done about it: the same stop
    assert path in _stopped(w, 60 if wait else 4000) and phases(w) == ["checks", "implement"], _how(w)
    _ignored(w, path)
    w.c.unblock("game", "T1", "it is ignored now")
    assert run_until(w.c, lambda: state(w) == S.COMPLETE, 60 if wait else 4000), _how(w)
    assert phases(w) == ["checks", "implement"] and (w.root / path).is_file()


@pytest.mark.parametrize("gone", [False, True])
@pytest.mark.parametrize("path", ["left.txt", "src/left.txt"])
def test_a_file_the_command_leaves_before_the_build_stops_the_sprint_there(tmp_path, monkeypatch, path, gone):
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    w = world(tmp_path, extra=_leaves(path, "not os.path.exists('.git/elsewhere')"))
    w.c.approve("game", "T1", [], "owner")
    assert path in _stopped(w) and phases(w) == ["checks"], _how(w)
    assert st(w)["stage"] == "agreed" and path in CF.view(w.c.store.task("game", "T1"))["red_first"]
    w.c.unblock("game", "T1", "go on")                          # nothing was done about it: one build, then again
    assert path in _stopped(w) and phases(w) == ["checks", "implement"], _how(w)
    if gone:                                                    # the command writes elsewhere now
        (w.root / ".git/elsewhere").write_text("", encoding="utf-8")
        (w.root / path).unlink()
    else:
        _ignored(w, path)
    w.c.unblock("game", "T1", "it is settled now")
    assert run_until(w.c, lambda: state(w) == S.COMPLETE, 60), _how(w)
    assert phases(w) == ["checks", "implement"] and (w.root / path).is_file() is not gone


def test_a_command_that_changes_a_file_of_the_project_is_named_too(tmp_path):
    w = world(tmp_path, extra=_leaves("verify.py", "ok"))
    w.c.approve("game", "T1", [], "owner")
    assert "verify.py" in _stopped(w) and phases(w) == ["checks", "implement"], _how(w)


def test_in_a_trial_such_a_file_stops_nothing_before_the_build_and_costs_no_session_after_it(tmp_path):
    w = world(tmp_path, mode="trial", extra=_leaves("src/left.txt"))
    w.c.approve("game", "T1", [], "owner")
    assert "src/left.txt" in _stopped(w) and phases(w) == ["checks", "implement"], _how(w)
    _ignored(w, "src/left.txt")
    w.c.unblock("game", "T1", "it is ignored now")
    assert run_until(w.c, lambda: state(w) == S.COMPLETE, 60), _how(w)
    assert phases(w) == ["checks", "implement"]


def _page(w, tmp_path):
    """The sprint's page as the router draws it from what the coordinator sends."""
    from foundry_router.control_center import ControlCenter
    from tests.test_checks_first_page import _draw
    return _draw(tmp_path, ControlCenter._checks_first_view(json.loads(json.dumps(CF.view(w.c.store.task("game", "T1"))))))


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
@pytest.mark.parametrize("leaves", [True, False])
def test_the_page_of_a_trial_says_whether_the_sprint_was_stopped(tmp_path, leaves):
    w = world(tmp_path, mode="trial", extra=_leaves("src/left.txt", str(leaves)))
    w.c.approve("game", "T1", [], "owner")
    if leaves:
        _stopped(w)
        _ignored(w, "src/left.txt")
        w.c.unblock("game", "T1", "it is ignored now")
    assert run_until(w.c, lambda: state(w) == S.COMPLETE, 60), _how(w)
    html = _page(w, tmp_path)
    assert ("Nothing was held back" in html) is not leaves
    assert ("The sprint did stop, for files that the check command left" in html) is leaves
    assert ("1 time(s): src/left.txt" in html) is leaves and ("files in the checkout: src/left.txt" in html) is leaves


def test_a_file_the_session_wrote_is_the_sessions_also_when_the_command_once_left_one_there(tmp_path):
    def build(ctx):
        (w.root / "src/left.txt").write_text("the session's own", encoding="utf-8")
        return does("OK T1")(ctx)
    w = world(tmp_path, extra=_leaves("src/left.txt", "not os.path.exists('.git/elsewhere')"),
              builds=[build, does("OK T1", **{"src/left.txt": "the session's own, and OK"})])
    w.c.approve("game", "T1", [], "owner")
    _stopped(w)
    (w.root / ".git/elsewhere").write_text("", encoding="utf-8")
    (w.root / "src/left.txt").unlink()
    w.c.unblock("game", "T1", "the command writes elsewhere now")
    assert run_until(w.c, lambda: state(w) in (S.COMPLETE, S.BLOCKED, S.FAILED), 60) and state(w) == S.COMPLETE, _how(w)
    assert phases(w) == ["checks", "implement", "implement"], _how(w)
    said = w.seen[-1][2]
    assert "uncommitted changes in task files: src/left.txt" in said and "by the project's check command" not in said


@pytest.mark.parametrize("then", ["ignored at once", "ignored", "taken away", "edited"])
def test_a_report_that_lay_there_before_the_sprint_stops_it_until_the_owner_settled_it(tmp_path, then):
    w = world(tmp_path, extra=_leaves("report.txt", "not os.path.exists('.git/elsewhere')"))
    at = w.root / "report.txt"
    at.write_text("from a run by hand", encoding="utf-8")
    w.c.approve("game", "T1", [], "owner")
    said = _stopped(w)
    assert "report.txt" in said and "were there uncommitted before" in said and phases(w) == ["checks"], _how(w)
    if then != "ignored at once":
        for _ in range(3):                                      # nothing was done about it: one build, then the same stop
            w.c.unblock("game", "T1", "go on")
            said = _stopped(w)
            assert "report.txt" in said and ".git/info/exclude" in said and phases(w) == ["checks", "implement"], _how(w)
    if then.startswith("ignored"):
        _ignored(w, "report.txt")
    else:                                                       # the command writes elsewhere now
        (w.root / ".git/elsewhere").write_text("", encoding="utf-8")
        at.unlink()
        if then == "edited":
            at.write_text("the owner's own", encoding="utf-8")
    w.c.unblock("game", "T1", "it is settled now")
    assert run_until(w.c, lambda: state(w) in (S.COMPLETE, S.BLOCKED, S.FAILED), 60) and state(w) == S.COMPLETE, _how(w)
    assert phases(w) == ["checks", "implement"] and w.c.store.task("game", "T1")["attempt"] == 1, _how(w)
    assert at.is_file() is (then != "taken away") and (then != "edited" or at.read_text() == "the owner's own")


def _by_hand(w, path, committed):
    """The most natural answer to the stop: a line in .gitignore, committed or not."""
    with open(w.root / ".gitignore", "a", encoding="utf-8") as f:
        f.write(f"\n{path}\n")
    if committed:
        git(w.root, "add", ".gitignore")
        git(w.root, "commit", "-q", "-m", "ignore the report", "--", ".gitignore")


@pytest.mark.parametrize("at, earlier", [("before the build", False), ("before the build", True), ("after it", False),
                                         ("after it", True), ("trial", False)])
@pytest.mark.parametrize("committed", [False, True])
def test_a_line_in_gitignore_settles_such_a_stop_committed_or_not(tmp_path, at, committed, earlier):
    path = "src/report.txt" if at == "trial" else "report.txt"
    w = world(tmp_path, mode="trial" if at == "trial" else "on", extra=_leaves(path, "ok" if at == "after it" else "True"))
    if earlier:
        (w.root / path).write_text("from a run by hand", encoding="utf-8")
    w.c.approve("game", "T1", [], "owner")
    said = _stopped(w)
    assert "a line in .gitignore (committed or not)" in said and ".git/info/exclude" in said
    before = phases(w)
    assert before == ["checks", "implement"][:1 if at == "before the build" else 2], _how(w)
    _by_hand(w, path, committed)
    mine = git(w.root, "rev-parse", "HEAD").strip()
    w.c.unblock("game", "T1", "it is ignored now")
    assert run_until(w.c, lambda: state(w) in (S.COMPLETE, S.BLOCKED, S.FAILED), 60) and state(w) == S.COMPLETE, _how(w)
    t = w.c.store.task("game", "T1")
    assert phases(w) == ["checks", "implement"] and t["attempt"] == 1 and CD.LEFT_STOP not in t["data"], _how(w)
    assert path in (w.root / ".gitignore").read_text(encoding="utf-8") and (w.root / path).is_file()
    assert (".gitignore" in git(w.root, "status", "--short")) is not committed
    assert t["data"].get("owner_commits") == ([mine] if committed else None)
    if committed:                                               # his commit is as he made it, under his own words
        assert git(w.root, "log", "-1", "--format=%s", mine).strip() == "ignore the report"
        assert mine in git(w.root, "log", "--format=%H")


@pytest.mark.parametrize("committed", [False, True])
def test_what_a_session_then_does_to_the_owners_change_is_still_its_own(tmp_path, committed):
    def build(ctx):
        out = does("OK T1")(ctx)
        if committed:
            return {**out, "writes": {**out["writes"], ".gitignore": "nothing\n"}}
        return {**out, "run": [["git", "clean", "-fq", ".gitignore"]]}
    w = world(tmp_path, extra=_leaves("report.txt", "not ok"), builds=[build])
    w.c.approve("game", "T1", [], "owner")
    _stopped(w)
    _by_hand(w, "report.txt", committed)
    w.c.unblock("game", "T1", "it is ignored now")
    assert run_until(w.c, lambda: len(phases(w)) > 2 or state(w) in (S.COMPLETE, S.FAILED), 60), _how(w)
    want = "outside the task's files: .gitignore" if committed else "uncommitted changes were modified: .gitignore"
    assert state(w) != S.COMPLETE and want in w.seen[-1][2], _how(w)


def test_a_commit_by_hand_in_the_sprints_own_files_and_one_after_a_session_count_as_before(tmp_path):
    w = world(tmp_path, extra=_leaves("report.txt", "ok"))
    w.c.approve("game", "T1", [], "owner")
    _stopped(w)
    _by_hand(w, "report.txt", True)
    (w.root / "src/b.txt").write_text("by hand", encoding="utf-8")
    git(w.root, "add", "src/b.txt")
    git(w.root, "commit", "-q", "-m", "and this")
    (w.root / "src/a.txt").write_text("changed by hand", encoding="utf-8")
    t = w.c.store.task("game", "T1")
    got = CD.after_stop(w.c, w.P, t)
    assert got["owner_commits"] == [git(w.root, "rev-parse", "HEAD~1").strip()] and "src/a.txt" not in got["baseline_dirty"]
    stop = {**t["data"][CD.LEFT_STOP], "sessions": 1}             # a session ran since the stop
    assert "owner_commits" not in CD.after_stop(w.c, w.P, {**t, "data": {**t["data"], CD.LEFT_STOP: stop}})


@pytest.mark.parametrize("edit", ["before the command", "after it"])
def test_work_in_a_file_the_command_changed_too_is_not_thrown_away_unseen(tmp_path, edit):
    def own():
        with open(w.root / "verify.py", "a", encoding="utf-8") as f:
            f.write("# somebody's uncommitted work\n")
    once = "not os.path.exists('.git/once') and open('.git/once', 'w').close() is None and open('verify.py', 'a')"
    w = world(tmp_path, extra=_leaves("x", once).replace("and open('x', 'w')", "").replace("'a').write(", "'a').write('#' + "),
              builds=[lambda ctx: {**does("OK T1")(ctx), "run": [["git", "checkout", "--", "verify.py"]]}])
    if edit == "before the command":
        own()
    w.c.approve("game", "T1", [], "owner")
    said = _stopped(w)
    assert "verify.py" in said and ("were there uncommitted before" in said) is (edit == "before the command")
    if edit == "after it":
        own()
    w.c.unblock("game", "T1", "go on")
    assert run_until(w.c, lambda: len(phases(w)) > 2 or state(w) in (S.COMPLETE, S.FAILED), 60), _how(w)
    assert state(w) != S.COMPLETE and "pre-existing uncommitted changes were modified: verify.py" in w.seen[-1][2], _how(w)


def test_off_what_the_command_left_is_not_even_looked_up(tmp_path, monkeypatch):
    w = world(tmp_path, extra=_leaves("src/left.txt"))
    w.c.approve("game", "T1", [], "owner")
    _stopped(w)
    t = w.c.store.task("game", "T1")
    [(path, x)] = CF._left(w.c, w.P, "T1")["files"].items()
    ask = lambda t: CD.settled_left(w.c, w.P, t, [path], [], {path: x["left"][0]})      # noqa: E731
    assert ask(t) == {path}
    monkeypatch.setattr(CF, "_left", lambda *a: pytest.fail("looked up"))
    assert ask({**t, "data": {}}) == set()                       # a sprint without the step, whatever the setting
    A.set_live(w.P, "checks_first", "off")
    assert ask(t) == set() and CD.dirty_found(w.c, w.P, t, [path]) == ""
    assert CD.stands_on_left(w.c, w.P, t, None, "", []) is False


def test_a_session_with_work_of_its_own_to_do_is_told_to_leave_such_files(tmp_path):
    """And a file that a session left is still the session's to settle."""
    def build(ctx):
        (w.root / "src").mkdir(exist_ok=True)
        (w.root / "src/mine.txt").write_text("not committed", encoding="utf-8")
        return {"writes": {"src/a.txt": "OK T1"}, "commit": "T1: work", "final": DONE}
    w = world(tmp_path, extra=_leaves("src/left.txt"), builds=[build])
    w.c.approve("game", "T1", [], "owner")
    _stopped(w)
    w.c.unblock("game", "T1", "go on")
    assert run_until(w.c, lambda: len(phases(w)) == 3, 60), _how(w)
    said = w.seen[-1][2]
    assert "src/mine.txt" in said and "check command, not by a session: src/left.txt. Leave" in said, said


def test_a_check_with_failures_by_design_does_not_turn_every_failure_into_a_pass(game):  # noqa: F811
    """The gate counted as many FAIL lines as it expects; whether they are the meant ones, a reader says."""
    ws, a, P = game
    spec, code = a.describe("CORE-2"), git(ws, "rev-parse", "HEAD")
    a.checks_index_row = lambda spec, head: {"id": "ShopSale", "fails": 1}
    head = _evidence(ws, code, "CALL 1 [vm=server] require CORE_2_check :: run\nPASS: C1 a sale\nFAIL: C2 refused\n"
                               "PASS: GATE suite ShopSale\n")
    got = {lab: r for (_, lab), r in a.checks_outcomes(spec, head, {STUDIO: {"C1": True, "C2": True}}, []).items()}
    assert got["C1"][0] == PASS and got["C2"][0] == CD.SILENT and "C2 refused" in got["C2"][1], got


def test_a_green_check_that_does_not_show_a_point_asks_the_reviewer_and_not_the_owner(tmp_path):
    w = world(tmp_path, extra=NO_RUNNER + LIFE)
    w.P.adapter.checks_outcomes = lambda spec, head, want, results, track=False, run_as="": {
        (CHECK, "C1"): (PASS, ""), (CHECK, "C2"): (CD.SILENT, "no line of it names C2"), (CHECK, "L3"): (PASS, "")}
    go(w)
    assert not (w.c.obligations and _asked(w)) and done(w)["none"] == ["C2"] and done(w)["result"] == PASS
    assert f"yours to judge: C2 ({CHECK}: no line of it names C2)" in packets(w)[0]
    assert "Print it also when the check passes" in prompts(w, "checks")[0]


def test_an_old_passed_gate_does_not_lend_its_lines():
    log = ("PASS: GATE HEAD aaaaaaa\nCALL 1 [vm=server] CORE_2_check :: r\nPASS: C1 x\nGATE CORE-2 PASS\n"
           "PASS: GATE HEAD bbbbbbb\nCALL 1 [vm=server] CORE_2_check :: r\nGATE CORE-2 PASS\n")
    assert CO._own_lines(CO.last_gate(log, "CORE-2"), "CORE_2_check") == []


# ---- a track: what its sprints left to the merge --------------------------------------------------

def _owes(c, P, sid="B3"):
    """The sprint agreed a check that only Studio shows (its track has none)."""
    f = f"art/{sid.lower()}.txt"
    text = P.ws.show_at(f"refs/heads/{track(c)['branch']}", f)
    rec = {"stage": "agreed", "commit": "", "files": {f: CF._sha(text)}, "labels": ["C1"], "accept": ""}
    rec["done"] = {"commit": "x", "key": CD.key_of(rec), "mode": "on", "result": CD.OWED, "none": [], "looks": [],
                   "points": [{"label": "C1", "result": CD.OWED, "files": [f], "owed": [f], "why": ""}]}
    c.store.merge_data("game", sid, **{CF.KEY: rec})
    return f


@pytest.mark.parametrize("first", ["", "merge_test_first = true\n"])
@pytest.mark.parametrize("mode,res", [("on", PASS), ("on", FAIL), ("on", UNKNOWN), ("on", CD.SILENT),
                                      ("trial", FAIL), ("off", FAIL)])
def test_a_merge_is_finished_only_when_the_owed_checks_passed_in_it(env, mode, res, first):  # noqa: F811
    c, P, clock, root, pf = env([{"result": "PASS"}], automation=f'checks_first = "{mode}"\n' + first)
    build_track(c, P)
    f, asked = _owes(c, P), []

    def outcomes(spec, head, want, results, track=False, run_as=""):
        asked.append((spec.task_id, run_as, head, track))
        return {(f, "C1"): (res, "as the run printed it")}
    P.adapter.checks_outcomes = outcomes
    drive(c, clock, lambda: track(c)["state"] in ("merged", "failed"))
    row, got = track(c), CF.state(c.store.task("game", "B3"))["done"]
    if mode == "off":
        assert row["state"] == "merged" and not asked and got["result"] == CD.OWED
        return
    assert asked and all(x[0] == "B3" and x[3] is False for x in asked)
    if mode == "on" and res not in (PASS, CD.SILENT):
        assert row["state"] == "failed" and got["held"] is True
        assert "agreed checks have no pass in the merge" in row["data"]["failed"]["why"]
        assert ("nobody decided" in row["data"]["failed"]["why"]) is (res == UNKNOWN)
        return
    if res == CD.SILENT:                 # green, but it shows nothing for C1: the merge's own review judged it
        assert row["state"] == "merged" and got["points"][0]["waived"] and got["points"][0]["result"] == UNKNOWN
        assert any("does not show these points, yours to judge: C1" in str(x.get("packet")) for x in P.foundry.chats)
        return
    assert row["state"] == "merged" and got["result"] == res and got["merged"] and got["held"] is (res != PASS)


@pytest.mark.parametrize("first,verdict", [("", "APPROVED"), ("merge_test_first = true\n", "APPROVED"),
                                           ("", "CHANGES_REQUIRED")])
def test_a_merge_waits_for_the_owner_when_an_owed_check_cannot_be_run(env, first, verdict):  # noqa: F811
    c, P, clock, root, pf = env([{"result": "PASS"}], automation='checks_first = "on"\n' + first)
    build_track(c, P)
    f = _owes(c, P)
    P.profile.lifecycle = {**(P.profile.lifecycle or {}), "enabled": True}
    P.adapter.checks_outcomes = lambda *a, **k: {(f, "C1"): (UNKNOWN, "a manual suite")}
    ask = lambda: c.store.q("SELECT * FROM decisions WHERE kind='expectation_change'") if c.obligations else []  # noqa: E731
    drive(c, clock, lambda: bool(ask()))
    for _ in range(15):
        c.tick()
        clock.t += 600
    assert track(c)["state"] == "merging" and len(ask()) == 1 and "the owner decides" in track(c)["data"]["merge_wait"]
    say = lambda what: c.decision_answer("game", "B3", ask()[-1]["decision_id"], "", option=what, actor="owner",  # noqa: E731
                                         channel="control")
    say("wait: x")                                           # it waits: not failed, and not asked again
    for _ in range(15):
        c.tick()
        clock.t += 600
    assert track(c)["state"] == "merging" and len(ask()) == 1 and "you said wait" in track(c)["data"]["merge_wait"]
    c.tracks.merger.request(P, track(c)["name"], "owner")    # until a person asks for the merge again
    drive(c, clock, lambda: len(ask()) == 2)
    seen = []

    def reviewer(packet):
        seen.append(str(packet))
        return review_json(packet, verdict, findings=[] if verdict == "APPROVED" else [
            {"severity": "major", "file": "art/b3.txt", "line": 1, "message": "nothing shows C1"}])
    P.foundry.reviewer = reviewer
    say("review: x")                                         # a judgement at the merge's commit, not a free pass
    drive(c, clock, lambda: track(c)["state"] in ("merged", "failed"))
    rec = CF.state(c.store.task("game", "B3"))["done"]
    assert len(seen) == 1 and "the owner left them to you: C1" in seen[0]
    assert "its track is merged" in seen[0]
    if verdict == "APPROVED":
        assert track(c)["state"] == "merged" and rec["points"][0]["waived"] is True
    else:
        assert track(c)["state"] == "failed" and rec["points"][0]["result"] == CD.OWED
        assert "nothing shows C1" in track(c)["data"]["failed"]["why"]


def _big(c, size=3000):
    """Two more files of the sprint on its track, each `size` long."""
    from pathlib import Path
    _commit(Path(track(c)["worktree"]), {"src/a3.py": "# " + "a" * size + "\n", "src/b3.py": "# " + "t" * size + "\n"},
            "B3: more")


@pytest.mark.parametrize("how,tries,said", [
    ("unreadable", 2, "the reviewer's answer could not be read twice"), ("breaks", 0, "could not be made (OSError: no disk"),
    ("fails", 3, "the service is down"), ("hangs", 1, "within 6 hours"), ("stopped", 1, "within 6 hours: a usage stop"),
    ("one big file", 0, "insufficiently inspected")])
def test_a_merge_never_waits_without_a_word_for_a_review_that_does_not_come(env, monkeypatch, how, tries, said):  # noqa: F811
    from foundry_coordinator import usage_hold
    c, P, clock, root, pf = env([{"result": "PASS"}], automation='checks_first = "on"\n')
    build_track(c, P)
    f, late, stopped = _owes(c, P), threading.Event(), []
    P.adapter.checks_outcomes = lambda *a, **k: {(f, "C1"): (CD.SILENT, "green, and no line shows C1")}

    def reviewer(packet):
        if how == "fails":
            raise RuntimeError("the service is down")
        if how == "hangs":
            late.wait(50)
        stopped.append(1)
        return "no JSON at all"
    P.foundry.reviewer = reviewer
    if how == "breaks":
        def broken(*a, **k):
            raise OSError("no disk space")
        monkeypatch.setattr(c, "_review_evidence", broken)
    if how == "stopped":                                     # after the first try
        monkeypatch.setattr(usage_hold, "why", lambda *a, **k: "a usage stop" if stopped else "")
    if how == "one big file":
        _big(c, 9000)
        P.profile.review["max_diff_bytes"] = 4500
    try:
        for _ in range(300):
            c.tick()
            clock.t += 1800 if tries == 1 and P.foundry.chats else 60
            time.sleep(0.02)
            if track(c)["state"] == "failed":
                break
    finally:
        late.set()
    row = track(c)
    assert row["state"] == "failed" and said in row["data"]["failed"]["why"], row["data"].get("merge_wait")
    assert len(P.foundry.chats) == tries
    assert not c.store.q("SELECT * FROM events WHERE kind='track_error'")


def test_a_sprint_too_big_for_one_packet_is_reviewed_in_parts_at_the_merge(env):  # noqa: F811
    c, P, clock, root, pf = env([{"result": "PASS"}], automation='checks_first = "on"\n')
    build_track(c, P)
    f = _owes(c, P)
    P.adapter.checks_outcomes = lambda *a, **k: {(f, "C1"): (CD.SILENT, "green, and no line shows C1")}
    _big(c)
    P.profile.review["max_diff_bytes"] = 4500
    drive(c, clock, lambda: track(c)["state"] in ("merged", "failed"), step=60.0)
    assert track(c)["state"] == "merged", track(c)["data"].get("failed")
    assert ["part 1 of 2" in str(x["packet"]) for x in P.foundry.chats] == [True, False]
    assert all("yours to judge: C1" in str(x["packet"]) for x in P.foundry.chats)


@pytest.mark.parametrize("mode", ["trial", "on"])
def test_a_look_that_breaks_at_the_merge_holds_nothing_in_a_trial_and_asks_when_on(env, mode):  # noqa: F811
    c, P, clock, root, pf = env([{"result": "PASS"}], automation=f'checks_first = "{mode}"\n')
    build_track(c, P)
    _owes(c, P)
    P.profile.lifecycle = {**(P.profile.lifecycle or {}), "enabled": True}

    def gone(*a, **k):
        raise OSError("gone")
    P.adapter.checks_outcomes = gone
    ask = lambda: c.store.q("SELECT * FROM decisions WHERE kind='expectation_change'") if c.obligations else []  # noqa: E731
    drive(c, clock, lambda: track(c)["state"] == "merged" if mode == "trial" else bool(ask()))
    said = c.store.q("SELECT * FROM events WHERE kind='warning' AND detail LIKE '%at_the_merge%'")
    assert len(said) == 1 and not c.store.q("SELECT * FROM events WHERE kind='track_error'")
    assert track(c)["state"] == ("merged" if mode == "trial" else "merging") and len(ask()) == (mode == "on")


# ---- what the Quality tab counts ------------------------------------------------------------------

def test_the_quality_line_counts_the_sprints_it_held_and_only_then_exists(tmp_path):
    w = world(tmp_path / "a", builds=[does("OK other"), build()])
    go(w)
    m = quality.agreed_checks(w.c.store, w.P, ["T1"])
    assert m["value"] == 100 and m["of"] == 1 and "proves nothing" in m["label"] and m["better"] == ""
    w2 = world(tmp_path / "b", mode="off")
    go(w2)
    assert quality.agreed_checks(w2.c.store, w2.P, ["T1"]) is None


# ---- the same help on the fixed test tasks --------------------------------------------------------

MINE = "tests/lune/specs/mine.spec.luau"


def _tries(w):
    return [(r["side"], r["state"], r["attempts"]) for r in w.one("SELECT * FROM fixed_tries WHERE run_id=? ORDER BY rowid",
                                                                   w.run()["run_id"])]


def test_checks_first_is_compared_by_the_same_rules_and_starts_nothing_by_itself(fixed):  # noqa: F811
    w = fixed
    st_, why = w.act(op="start", what="checks")
    assert st_ == "rejected" and "first compare the model with itself" in why
    fill(w, "itself", {i: (1, 1) for i in range(1, 14)})
    for _ in range(5):
        w.ticks(lambda: False, 5)
    assert not w.run() and not w.client.sessions                 # nothing starts alone
    w.game.quick = False                                         # a real copy and the tests' own run

    def do(s, n):
        k = num(s)
        if "First only this" not in s["prompts"][0]:
            return {"writes": {f"src/s{k}.luau": right(k)}}
        return {"writes": [{MINE: f"-- my edge case|src/s{k}.luau|edge\n"}, {f"src/s{k}.luau": right(k)},
                           {f"src/s{k}.luau": right(k) + "-- edge\n"}][n - 1]}
    w.do = do
    begin(w, "checks")
    assert w.ticks(lambda: len([t for t in _tries(w) if t[1] in ("solved", "failed")]) >= 2), (_tries(w), w.status()["note"])
    assert _tries(w)[:2] == [("now", "solved", 1), ("new", "solved", 2)]
    now, new = list(w.client.sessions.values())[:2]
    assert new["prompts"][0] == now["prompts"][0] + FT.CHECKS_TURN and now["permissions"] == new["permissions"]
    assert "Your checks are recorded: " + MINE in new["prompts"][1]
    assert "mine :: my edge case" in new["prompts"][2] and len(now["prompts"]) == 1
    w.act(op="stop")


def test_a_sessions_own_checks_count_as_it_wrote_them(fixed, tmp_path):  # noqa: F811
    w = fixed
    w.game.quick = False
    x = json.loads(w.tasks[0]["data"])
    at = str(tmp_path / "work")
    w.game.copy(x, at, {})
    k = int(re.search(r"\d+", x["sprint"])[0])
    spec, code = tmp_path / "work" / MINE, tmp_path / "work" / f"src/s{k}.luau"
    assert w.game.own_checks(at) == ({}, False)
    spec.write_text(f"-- my edge case|src/s{k}.luau|answer\n", encoding="utf-8", newline="\n")
    own, built = w.game.own_checks(at)
    assert list(own) == [MINE] and built is False
    [red] = w.game.own_failing(at, own)
    assert "mine :: my edge case" in red
    code.write_text(right(k), encoding="utf-8", newline="\n")
    assert w.game.own_failing(at, own) == [] and w.game.own_checks(at)[1] is True
    spec.write_text("-- my edge case|src/base.luau|return\n", encoding="utf-8", newline="\n")     # made easier afterwards
    assert "changed after it was recorded" in w.game.own_failing(at, own)[0]
    spec.unlink()
    assert "changed after it was recorded" in w.game.own_failing(at, own)[0]
