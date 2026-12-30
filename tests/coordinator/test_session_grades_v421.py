"""v0.181.421: what became of each session of a finished sprint (session_grades.py).

Real git repositories in a temp folder and the coordinator's real store. The lab writes the
records a coordinator writes (sessions with their heads, transitions, verifications, reviews)."""

import json
import os
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

from foundry_coordinator import bookkeeping as BK
from foundry_coordinator import session_grades as SG
from foundry_coordinator import states as S
from foundry_coordinator.adapters.git import Workspace
from foundry_coordinator.store import Store
from foundry_coordinator.adapters.base import VerificationResult

T0 = 1_790_000_000
CODE = "local {n} = compute_the_value_for({n}, 12345)\n"


class Lab:
    def __init__(self, tmp):
        self.repo, self.now = str(tmp / "game"), T0
        os.makedirs(self.repo)
        self.path = str(tmp / "state" / "coordinator.sqlite")
        self.store = Store(self.path)
        self.git("init", "-q", "-b", "main")
        self.git("config", "core.autocrlf", "false")
        self.store.x("INSERT INTO projects (project_id, name, workspace, profile_path) VALUES "
                     "('g','g',?,'')", (self.repo,))
        self.commit("init", {"readme.md": "x\n"})
        self.n = 0

    def git(self, *a, inp=None):
        env = dict(os.environ, GIT_AUTHOR_DATE=f"{self.now} +0000", GIT_COMMITTER_DATE=f"{self.now} +0000",
                   GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com", GIT_COMMITTER_NAME="t",
                   GIT_COMMITTER_EMAIL="t@example.com", GIT_EDITOR="true")
        return subprocess.run(["git", "-C", self.repo, *a], capture_output=True, text=True, env=env,
                              check=True, input=inp).stdout.strip()

    def head(self):
        return self.git("rev-parse", "HEAD")

    def commit(self, subject, files=None, coord=""):
        self.now += 10
        for rel, text in (files or {}).items():
            p = os.path.join(self.repo, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", subject)
        sha = self.head()
        if coord:                                     # as bookkeeping.commit records its own
            self.landed(coord, sha)
            self.store.x("INSERT INTO events (event_id, ts, project_id, task_id, kind, detail) VALUES "
                         "(?,?,'g',?,'coordinator_commit',?)",
                         (sha, self.now + 1, coord, json.dumps({"sha": sha, "message": subject})))
        return sha

    def landed(self, tid, *shas):
        """What a merge writes on every sprint that is open on the main checkout."""
        t = self.store.task("g", tid)
        self.store.merge_data("g", tid, **{BK.KEY: [*(t["data"].get(BK.KEY) or []), *shas]})

    def sprint(self, tid, track=""):
        self.store.x("INSERT INTO tasks (project_id, task_id, state, base_sha, data) VALUES ('g',?,?,?,?)",
                     (tid, S.READY, self.head(), json.dumps({"task_base": self.head()})))
        self.store.x("INSERT INTO queue (project_id, task_id, position, track) VALUES ('g',?,1,?)",
                     (tid, track))

    def session(self, tid, work=lambda: None, phase="implement", **data):
        """One implementer session: `work` runs between its start and its end."""
        self.n += 1
        self.now += 100
        sid, start, t0 = f"ses-{self.n}", self.head(), self.now
        work()
        self.now += 10
        d = {"head_start": start, "head_end": self.head(), **data}
        self.store.x("INSERT INTO sessions (session_id, project_id, task_id, run_id, role, phase, "
                     "created_ts, ended_ts, data) VALUES (?,'g',?,?,'implementer',?,?,?,?)",
                     (sid, tid, f"run-{self.n}", phase, t0, self.now,
                      json.dumps({k: v for k, v in d.items() if v is not None})))
        return sid

    def move(self, tid, frm, to, actor="engine", **ev):
        S.check(frm, to, {**dict.fromkeys(("published", "approvals_ok"), True), **ev})
        self.now += 1
        self.store.x("INSERT INTO transitions (ts, project_id, task_id, from_state, to_state, evidence, "
                     "actor) VALUES (?,'g',?,?,?,?,?)", (self.now, tid, frm, to, json.dumps(ev), actor))

    def busy(self, tid):
        """A session of another sprint that runs all this time, somewhere else."""
        self.store.x("INSERT INTO sessions (session_id, project_id, task_id, role, phase, created_ts, "
                     "ended_ts, data) VALUES (?,'g',?,'implementer','implement',?,?,'{}')",
                     (f"busy-{tid}", tid, T0, T0 + 10 ** 6))

    def checks(self, tid, sha, *fails, detail="expected 3, got 2"):
        vid = self.store.save_verification("g", tid, sha, "verify", [
            VerificationResult("unit", "PASS", True), *[VerificationResult(f, "FAIL", True, detail=detail) for f in fails]])
        if fails:
            self.move(tid, S.VERIFYING, S.CHANGES_REQUIRED, verification_id=vid, findings=list(fails))
        else:
            self.move(tid, S.VERIFYING, S.REVIEWING, verification_id=vid, head_sha=sha, all_required_pass=True)

    def review(self, tid, verdict="APPROVED", sha="", **ev):
        self.now += 1
        rid = f"rev-{self.now}"
        self.store.x("INSERT INTO reviews (review_id, project_id, task_id, reviewed_sha, verdict, valid, "
                     "ts) VALUES (?,'g',?,?,?,1,?)", (rid, tid, sha or self.head(), verdict, self.now))
        if verdict == "APPROVED":
            self.move(tid, S.REVIEWING, S.APPROVED, review_id=rid, reviewed_commit_sha=sha or self.head())
        else:
            self.move(tid, S.REVIEWING, S.CHANGES_REQUIRED, review_id=rid, findings=["fix it"],
                      verdict=verdict, **ev)

    def complete(self, tid, head=""):
        self.move(tid, S.CLOSING, S.COMPLETE, closeout_id="c", review_valid=True)
        self.store.x("UPDATE tasks SET state=?, head_sha=?, updated_ts=? WHERE task_id=?",
                     (S.COMPLETE, head or self.head(), self.now, tid))

    def passed(self, tid):
        """Checks, review and closing go well."""
        self.checks(tid, self.head())
        self.review(tid)
        self.complete(tid)

    def track(self, name, sprints, state="running", **data):
        self.store.x("INSERT OR REPLACE INTO tracks (project_id, name, state, sprints, data, created_ts) "
                     "VALUES ('g',?,?,?,?,?)", (name, state, json.dumps(sprints), json.dumps(data), self.now))

    def grade(self, tid):
        rec = SG.Records(self.store.q, "g")
        return SG.Sprint(rec, SG.History(SG.Git(self.repo), "main", rec.tasks), tid, dict(rec.done())[tid]).grade()

    def rows(self, tid):
        return {r["session_id"]: r for r in self.grade(tid)["rows"]}


@pytest.fixture
def lab(tmp_path):
    return Lab(tmp_path)


def code(n):
    return CODE.format(n=n) + CODE.format(n=n + "_more")


# ---- the plain cases ----------------------------------------------------------------------------

def test_a_sprint_that_went_straight(lab):
    lab.sprint("T1")
    a = lab.session("T1", lambda: lab.commit("T1: the shop", {"src/shop.lua": code("shop")}))
    lab.passed("T1")
    r = lab.rows("T1")[a]
    assert (r["grade"], r["why"], r["at_once"], r["repaired_by"]) == ("accepted", "", True, "")
    assert r["commits"] == [[lab.head(), lab.head()]] and r["approved_head"] == lab.head()
    assert r["approved_main"] == lab.head()


def test_sent_back_by_a_review_and_repaired(lab):
    lab.sprint("T1")
    a = lab.session("T1", lambda: lab.commit("T1: one", {"src/a.lua": code("a")}))
    lab.checks("T1", lab.head())
    lab.review("T1", "CHANGES_REQUIRED")
    b = lab.session("T1", lambda: lab.commit("T1: two", {"src/a.lua": code("b")}))
    lab.checks("T1", lab.head(), "unit-tests")
    c = lab.session("T1", lambda: lab.commit("T1: three", {"src/a.lua": code("c")}))
    lab.passed("T1")
    r = lab.rows("T1")
    assert [(r[x]["grade"], r[x]["why"], r[x]["repaired_by"], r[x]["at_once"]) for x in (a, b, c)] == [
        ("repaired", "review", c, False), ("repaired", "check", c, False), ("accepted", "", "", True)]


def test_a_session_that_put_its_own_work_right(lab):
    lab.sprint("T1")

    def work():
        lab.commit("T1: one", {"src/a.lua": code("a")})
    a = lab.session("T1", work)
    lab.checks("T1", lab.head())
    lab.now += 1
    lab.store.x("INSERT INTO reviews (review_id, project_id, task_id, reviewed_sha, verdict, valid, ts) "
                "VALUES ('rev-x','g','T1',?,'CHANGES_REQUIRED',1,?)", (lab.head(), lab.now))
    lab.move("T1", S.REVIEWING, S.IMPLEMENTING, review_id="rev-x", session_id=a, continuation="k",
             fast_lane="the review's findings")
    sha = lab.commit("T1: one, right", {"src/a.lua": code("b")})
    d = json.loads(lab.store.q("SELECT data FROM sessions WHERE session_id=?", (a,))[0]["data"])
    lab.store.update_session(a, data={**d, "head_end": sha})
    lab.passed("T1")
    r = lab.rows("T1")[a]
    assert (r["grade"], r["why"], r["at_once"], r["made"]) == ("accepted", "same_session", False, 2)


@pytest.mark.parametrize("kind", ["infra", "same commit passed", "planned progress", "proof missing",
                                  "session broke", "review of the same commit"])
def test_what_is_not_the_works_fault_does_not_make_it_repaired(lab, kind):
    lab.sprint("T1")
    a = lab.session("T1", lambda: lab.commit("T1: one", {"src/a.lua": code("a")}))
    sha = lab.head()
    if kind == "infra":
        lab.checks("T1", sha, "studio.gate", detail="need exactly one Studio matching '[TEST]', found 0")
    elif kind == "same commit passed":
        lab.checks("T1", sha, "unit-tests")
        lab.checks("T1", sha)
    elif kind == "planned progress":
        lab.move("T1", S.VERIFYING, S.CHANGES_REQUIRED, verification_id="v", build_progress=True,
                 findings=["go on"])
    elif kind == "proof missing":
        lab.move("T1", S.VERIFYING, S.CHANGES_REQUIRED, verification_id="v", submission_gate="refused",
                 findings=["no evidence"])
    elif kind == "session broke":
        lab.move("T1", S.IMPLEMENTING, S.CHANGES_REQUIRED, findings=["timed out"], free=True)
    else:
        lab.checks("T1", sha)
        lab.review("T1", "CHANGES_REQUIRED")
        lab.review("T1")
    if kind != "review of the same commit":
        lab.session("T1", lambda: lab.commit("T1: two", {"src/b.lua": code("b")}))
    lab.passed("T1")
    r = lab.rows("T1")[a]
    assert (r["grade"], r["why"], r["at_once"]) == ("accepted", "", True)


def test_no_commit_and_no_record(lab):
    lab.sprint("T1")
    a = lab.session("T1")
    b = lab.session("T1", lambda: lab.commit("T1: x", {"src/a.lua": code("a")}), head_end=None)
    c = lab.session("T1", lambda: lab.commit("T1: y", {"src/b.lua": code("b")}))
    lab.passed("T1")
    r = lab.rows("T1")
    assert (r[a]["grade"], r[a]["at_once"]) == ("no_commit", None)
    assert (r[b]["grade"], r[b]["why"]) == ("not_known", "no_start_or_end")
    assert r[c]["grade"] == "accepted"


def test_the_transition_is_the_second_source_of_an_end(lab):
    lab.sprint("T1")
    a = lab.session("T1", lambda: lab.commit("T1: x", {"src/a.lua": code("a")}), head_end=None)
    lab.move("T1", S.IMPLEMENTING, S.VERIFYING, session_id=a, head_sha=lab.head(), session_idle=True)
    lab.passed("T1")
    assert lab.rows("T1")[a]["grade"] == "accepted"


def test_thrown_away(lab):
    lab.sprint("T1")
    a = lab.session("T1", lambda: lab.commit("T1: wrong way", {"src/old.lua": code("old")}))
    lab.git("reset", "-q", "--hard", "HEAD~1")
    b = lab.session("T1", lambda: lab.commit("T1: right way", {"src/new.lua": code("new")}))
    lab.passed("T1")
    r = lab.rows("T1")
    assert (r[a]["grade"], r[a]["why"], r[a]["at_once"]) == ("dropped", "not_in_result", None)
    assert r[b]["grade"] == "accepted"


def test_taken_back_with_a_revert(lab):
    lab.sprint("T1")
    a = lab.session("T1", lambda: lab.commit("T1: wrong way", {"src/old.lua": code("old")}))

    def back():
        lab.now += 10
        lab.git("revert", "--no-edit", "HEAD")
        lab.commit("T1: right way", {"src/new.lua": code("new")})
    b = lab.session("T1", back)
    lab.passed("T1")
    r = lab.rows("T1")
    assert (r[a]["grade"], r[a]["why"]) == ("dropped", "taken_back")
    assert r[b]["grade"] == "accepted"
    # taken back by a later sprint: it was accepted then, and stays so
    lab.sprint("T2")
    lab.session("T2", lambda: (setattr(lab, "now", lab.now + 10), lab.git("revert", "--no-edit", "HEAD")))
    lab.passed("T2")
    assert lab.rows("T1")[b]["grade"] == "accepted"


# ---- whose commit it is ----------------------------------------------------------------------------

def test_two_sprints_on_one_branch_and_the_coordinators_commits_between(lab):
    lab.sprint("T1")
    lab.sprint("T2")

    def both():
        lab.commit("T1: mine", {"src/one.lua": code("one")})
        lab.commit("T2: not mine", {"src/two.lua": code("two")})
        lab.commit("T1: gate evidence", {"docs/evidence/T1/log.md": "ran\n"}, coord="T1")
        lab.commit("the owner's own words\n\nCo-Authored-By: Claude <a@example.com>",
                   {"docs/owner.md": "x\n"})
    a = lab.session("T1", both)
    lab.busy("T2")
    only = lab.session("T1", lambda: (lab.commit("T1: closing", {"docs/s.md": "s\n"}, coord="T1"),
                                      lab.commit("T2: more", {"src/two.lua": code("three")})))
    lab.passed("T1")
    got = lab.grade("T1")
    r = {x["session_id"]: x for x in got["rows"]}
    assert (r[a]["grade"], r[a]["made"]) == ("accepted", 1)
    assert r[only]["grade"] == "no_commit"                 # nothing in it was its own
    assert got["files"] == ["src/one.lua"]


def test_a_landed_track_and_a_repo_change_are_not_the_sessions(lab):
    lab.sprint("T1")
    lab.store.x("CREATE TABLE IF NOT EXISTS prep_queue (id TEXT, project_id TEXT, message TEXT, status TEXT, sha TEXT)")
    lab.store.x("INSERT INTO prep_queue VALUES ('p','g','the new tool versions','landed','')")
    before = lab.head()

    def work():
        lab.commit("work without a sprint's name", {"src/track.lua": code("track")})
        lab.track("side", ["T9"], "merged", ff_spans=[[before, lab.head()]])
        lab.commit("the new tool versions", {"tools.txt": "2\n"})
    a = lab.session("T1", work)
    lab.passed("T1")
    assert lab.rows("T1")[a]["grade"] == "no_commit"


# ---- history rewritten -------------------------------------------------------------------------------

def test_reworded_by_the_coordinator(lab):
    lab.sprint("T1")
    a = lab.session("T1", lambda: lab.commit("no name on it", {"src/a.lua": code("a")}))
    old = lab.head()
    at = lab.now
    lab.now += 50
    lab.git("commit", "-q", "--amend", "-m", "T1: no name on it", "--date", f"{at + 7} +0000")
    lab.store.merge_data("g", "T1", commit_map={old[:12]: lab.head()})
    lab.passed("T1")
    r = lab.rows("T1")[a]
    assert r["grade"] == "accepted" and r["commits"] == [[old, lab.head()]]


def _on_branch(lab, tid, *subjects, name="side"):
    """The sprint's commits on a track of its own, main moved on meanwhile."""
    lab.sprint(tid, track=name)
    lab.git("switch", "-q", "-c", name)
    out = [lab.session(tid, lambda s=s, i=i: lab.commit(s, {f"src/{tid}{i}.lua": code(f"v{i}")}))
           for i, s in enumerate(subjects)]
    tip = lab.head()
    lab.checks(tid, tip)
    lab.review(tid)
    lab.complete(tid)
    lab.git("switch", "-q", "main")
    lab.commit("T9: main moved on", {"src/other.lua": code("other")})
    return out, tip


def test_a_track_rebased_onto_main(lab):
    (a, b), tip = _on_branch(lab, "T1", "T1: one", "T1: two")
    lab.git("switch", "-q", "side")
    lab.now += 500
    lab.git("rebase", "-q", "main")
    new = lab.head()
    lab.git("switch", "-q", "main")
    lab.git("merge", "-q", "--ff-only", "side")
    lab.git("branch", "-D", "side")
    lab.track("side", ["T1"], "merged")
    r = lab.rows("T1")
    assert new != tip and r[a]["grade"] == r[b]["grade"] == "accepted"
    assert r[b]["commits"] == [[tip, new]] and r[b]["approved_head"] == tip
    assert r[b]["approved_main"] == new


def test_a_rebase_that_changed_the_subject_is_told_by_the_patch(lab):
    (a,), tip = _on_branch(lab, "T1", "wip on the shop")
    lab.git("cherry-pick", tip)
    lab.git("commit", "-q", "--amend", "-m", "T1: the shop")
    lab.git("branch", "-D", "side")
    lab.track("side", ["T1"], "merged")
    r = lab.rows("T1")[a]
    assert (r["grade"], r["commits"]) == ("accepted", [[tip, lab.head()]])


def test_a_track_merge_that_keeps_the_commits(lab):
    (a,), tip = _on_branch(lab, "T1", "T1: one")
    lab.now += 10
    lab.git("merge", "-q", "--no-ff", "-m", "merge side", "side")
    lab.track("side", ["T1"], "merged")
    r = lab.rows("T1")[a]
    assert (r["grade"], r["commits"]) == ("accepted", [[tip, tip]])


def test_a_squash_is_not_known_and_never_thrown_away(lab):
    (a, b), _tip = _on_branch(lab, "T1", "T1: one", "T1: two")
    lab.git("merge", "-q", "--squash", "side")
    lab.now += 10
    lab.git("commit", "-q", "-m", "T1: all of it")
    lab.git("branch", "-D", "side")
    lab.track("side", ["T1"], "merged")
    r = lab.rows("T1")
    assert [(r[x]["grade"], r[x]["why"]) for x in (a, b)] == [("not_known", "squashed")] * 2


def test_squashed_by_a_session_of_the_sprint(lab):
    lab.sprint("T1")
    a = lab.session("T1", lambda: lab.commit("T1: one", {"src/a.lua": code("a")}))

    def squash():
        lab.git("reset", "-q", "--soft", "HEAD~1")
        lab.commit("T1: one and two", {"src/b.lua": code("b")})
    lab.session("T1", squash)
    lab.passed("T1")
    r = lab.rows("T1")[a]
    assert (r["grade"], r["why"]) == ("not_known", "squashed")


def test_a_commit_that_is_gone(lab):
    (a,), tip = _on_branch(lab, "T1", "T1: one")
    lab.git("branch", "-D", "side")
    lab.track("side", ["T1"], "merged")
    lab.git("reflog", "expire", "--expire=now", "--all")
    lab.git("gc", "-q", "--prune=now")
    r = lab.rows("T1")[a]
    assert (r["grade"], r["why"]) == ("not_known", "commit_gone")


def test_a_track_on_its_way_given_up_and_put_on_main_by_hand(lab):
    (a,), tip = _on_branch(lab, "T1", "T1: one")
    lab.track("side", ["T1"], "running")
    r = lab.grade("T1")
    assert r["rows"][0]["grade"] == "accepted" and r["rows"][0]["commits"] == [[tip, ""]]
    assert r["track"] == "side:live"
    lab.track("side", ["T1"], "stopped")
    r = lab.grade("T1")
    assert (r["rows"][0]["grade"], r["rows"][0]["why"]) == ("dropped", "track_given_up")
    assert r["track"] == "side:stopped"
    lab.track("side", ["T1"], "stopped", delivered={"by": "x"})
    r = lab.grade("T1")
    assert (r["rows"][0]["grade"], r["rows"][0]["why"]) == ("not_known", "by_hand")


def test_done_again_counts_by_its_last_end(lab):
    lab.sprint("T1")
    a = lab.session("T1", lambda: lab.commit("T1: one", {"src/a.lua": code("a")}))
    lab.passed("T1")
    first = lab.head()
    lab.move("T1", S.COMPLETE, S.QUEUED, repair_of="track side", reason="red after the merge")
    b = lab.session("T1", lambda: lab.commit("T1: two", {"src/a.lua": code("b")}))
    lab.passed("T1")
    r = lab.rows("T1")
    assert r[a]["approved_head"] == r[b]["approved_head"] == lab.head() != first
    # the checks after its merge were red: the first one was not right at once
    assert (r[a]["grade"], r[a]["why"], r[a]["repaired_by"], r[a]["at_once"]) == ("repaired", "merged", b, False)
    assert (r[b]["grade"], r[b]["at_once"]) == ("accepted", True)


def test_repaired_after_a_red_merge_stays_so_when_its_track_ends(lab):
    """tracks/settle.py turns the failed track into a merged one: what was sent back is told by the sprint."""
    lab.sprint("T1", track="side")
    a = lab.session("T1", lambda: lab.commit("T1: one", {"src/a.lua": code("a")}))
    lab.passed("T1")
    lab.track("side", ["T1"], "failed")
    lab.move("T1", S.COMPLETE, S.QUEUED, repair_of="track side merge Studio batch", reason="red after the merge")
    lab.store.x("UPDATE queue SET track='' WHERE task_id='T1'")              # as the coordinator does: on main
    b = lab.session("T1", lambda: lab.commit("T1: two", {"src/a.lua": code("b")}))
    lab.passed("T1")
    before = lab.rows("T1")
    lab.track("side", ["T1"], "merged", settled={"by": "coordinator", "sprints": ["T1"]})
    after = lab.rows("T1")
    for r in (before, after):
        assert (r[a]["grade"], r[a]["why"], r[a]["repaired_by"], r[a]["at_once"]) == ("repaired", "merged", b, False)
    assert after[b]["grade"] == "accepted"


def test_opened_again_the_coordinators_commits_are_still_known(lab):
    """engine.repair_reopen keeps only two things of a sprint's data: its list of them is gone."""
    lab.sprint("T1")
    a = lab.session("T1", lambda: lab.commit("T1: one", {"src/a.lua": code("a")}))
    gate = lab.session("T1", lambda: lab.commit("T1: gate evidence", {"docs/evidence/a.md": "ran\n"}, coord="T1"))
    lab.store.x("UPDATE tasks SET data='{}' WHERE task_id='T1'")
    lab.passed("T1")
    got = lab.grade("T1")
    assert [(r["session_id"], r["grade"]) for r in got["rows"]] == [(a, "accepted"), (gate, "no_commit")]
    assert got["files"] == ["src/a.lua"]


# ---- what the live records showed (2026-12-29) --------------------------------------------------------

def test_a_track_that_landed_beside_an_open_sprint_keeps_its_own_commits(lab):
    """The merge writes the landed commits on every open main sprint's list."""
    lab.sprint("M1")
    before = lab.head()
    (a, b), tip = _on_branch(lab, "T1", "T1: one", "without a name")
    shas = lab.git("rev-list", f"{before}..{tip}").split()
    lab.git("rebase", "-q", "main", "side")
    lab.git("switch", "-q", "main")
    lab.git("merge", "-q", "--ff-only", "side")
    lab.landed("M1", *shas, *lab.git("rev-list", f"{before}..HEAD").split())
    lab.track("side", ["T1"], "merged", ff_spans=[[before, lab.head()]])
    got = lab.grade("T1")
    assert [(r["session_id"], r["grade"], r["made"]) for r in got["rows"]] == [(a, "accepted", 1), (b, "accepted", 1)]
    assert got["files"][0] == "src/T10.lua"
    # and they are not the open sprint's
    m = lab.session("M1", lambda: lab.commit("M1: mine", {"src/m.lua": code("m")}))
    lab.passed("M1")
    assert lab.rows("M1")[m]["made"] == 1 and lab.grade("M1")["files"] == ["src/m.lua"]


def test_the_coordinators_commit_after_a_rebase_is_known_by_its_words_and_moment(lab):
    lab.sprint("T1", track="side")
    lab.git("switch", "-q", "-c", "side")
    a = lab.session("T1", lambda: lab.commit("T1: one", {"src/a.lua": code("a")}))
    lab.commit("T1: gate evidence", {"docs/evidence/a.md": "ran\n"}, coord="T1")
    lab.git("switch", "-q", "main")
    lab.commit("T9: main moved on", {"src/other.lua": code("other")})
    lab.git("rebase", "-q", "main", "side")
    lab.track("side", ["T1"], "running")
    again = lab.session("T1", lambda: None, head_start=lab.git("rev-parse", "HEAD~2"))
    lab.passed("T1")
    lab.git("switch", "-q", "main")
    got = lab.grade("T1")
    r = {x["session_id"]: x["grade"] for x in got["rows"]}
    assert r == {a: "accepted", again: "no_commit"} and got["files"] == ["src/a.lua"]


def test_a_stopped_track_that_was_put_on_main_by_hand_is_not_given_up(lab):
    (a,), tip = _on_branch(lab, "T1", "T1: one")
    lab.git("merge", "-q", "--squash", "side")
    lab.now += 10
    lab.git("commit", "-q", "-m", "prep: land what the track had")
    # changed again later: today's main does not hold these lines any more
    lab.commit("T8: other way", {"src/T10.lua": code("something_else")})
    lab.track("side", ["T1"], "stopped")
    r = lab.rows("T1")[a]
    assert (r["grade"], r["why"]) == ("not_known", "by_hand")


@pytest.mark.parametrize("actor,why", [("model:Reviewer/some-model", "picture"), ("sam", "owner"),
                                       ("coordinator:visual_approval", "")])
def test_who_sent_it_back_from_the_approval(lab, actor, why):
    """And it is said of the session that made the work, not of the one that closed after it."""
    lab.sprint("T1")
    a = lab.session("T1", lambda: lab.commit("T1: one", {"src/a.lua": code("a")}))
    lab.checks("T1", lab.head())
    lab.review("T1")
    close = lab.session("T1", lambda: lab.commit("T1: closing", {"docs/s.md": "s\n"}, coord="T1"), phase="closeout")
    lab.move("T1", S.CLOSING, S.AWAITING_HUMAN, closeout_id="c", awaiting="visual")
    lab.move("T1", S.AWAITING_HUMAN, S.CHANGES_REQUIRED, actor=actor, findings=["the roof is missing"])
    b = lab.session("T1", lambda: lab.commit("T1: the roof", {"src/roof.lua": code("roof")}))
    lab.passed("T1")
    r = lab.rows("T1")
    assert r[close]["grade"] == "no_commit" and r[b]["grade"] == "accepted"
    want = ("repaired", why, b, False) if why else ("accepted", "", "", True)
    assert tuple(r[a][k] for k in ("grade", "why", "repaired_by", "at_once")) == want


def test_a_session_whose_record_stayed_open_does_not_take_the_later_ones_commits(lab):
    lab.sprint("T1")
    start = lab.head()
    first = lab.session("T1", lambda: lab.commit("T1: zero", {"src/a0.lua": code("v0")}))
    later = [lab.session("T1", lambda i=i: lab.commit(f"T1: number {i}", {f"src/a{i}.lua": code(f"v{i}")}))
             for i in range(1, 4)]
    idle = lab.session("T1", lambda: None)
    lab.store.x("UPDATE sessions SET ended_ts=?, data=? WHERE session_id=?", (
        lab.now + 5, json.dumps({"head_start": start, "head_end": lab.head()}), first))
    lab.passed("T1")
    r = lab.rows("T1")
    assert [(r[x]["grade"], r[x]["made"]) for x in (first, *later, idle)] == [("accepted", 1)] * 4 + [("no_commit", 0)]


def test_a_rebased_commit_stays_with_the_session_that_made_it(lab):
    """The later session's range holds it again, under another id."""
    lab.sprint("T1", track="side")
    lab.git("switch", "-q", "-c", "side")
    a = lab.session("T1", lambda: lab.commit("T1: one", {"src/a.lua": code("a")}))
    lab.git("switch", "-q", "main")
    lab.commit("T9: main moved on", {"src/other.lua": code("other")})
    lab.git("switch", "-q", "side")

    def work():
        lab.git("rebase", "-q", "main")
        lab.commit("T1: two", {"src/b.lua": code("b")})
    b = lab.session("T1", work)
    lab.passed("T1")
    lab.git("switch", "-q", "main")
    lab.track("side", ["T1"], "running")
    r = lab.rows("T1")
    assert [(r[x]["grade"], r[x]["made"]) for x in (a, b)] == [("accepted", 1)] * 2


def test_names_that_were_stacked_by_later_rewording(lab):
    for t in ("T1", "T2", "T3"):
        lab.sprint(t)
    s = "T1: T2: T1: T2: T3: the shop"
    a = lab.session("T3", lambda: lab.commit(s, {"src/shop.lua": code("shop")}))
    for t in ("T3", "T1", "T2"):
        lab.passed(t)
    assert lab.rows("T3")[a]["grade"] == "accepted" and lab.grade("T3")["files"] == ["src/shop.lua"]
    assert lab.grade("T1")["files"] == lab.grade("T2")["files"] == []


# ---- what the review found ------------------------------------------------------------------------------

def test_a_word_with_a_number_is_no_sprint(lab):
    lab.sprint("T1")
    base = lab.head()
    a = lab.session("T1", lambda: lab.commit("T1: Phase2: add the shop", {"src/shop.lua": code("shop")}))
    lab.passed("T1")
    assert lab.rows("T1")[a]["grade"] == "accepted"
    P = SimpleNamespace(id="g", ws=Workspace(lab.repo), profile=SimpleNamespace(branch="main"))
    assert SG.summary_files(lab.store, P, lab.store.task("g", "T1"), base, lab.head())[0] == ["src/shop.lua"]


@pytest.mark.parametrize("subject,why", [("T2: the shop", "names_other"), ("the shop", "no_name")])
def test_whose_it_is_cannot_be_told(lab, subject, why):
    lab.sprint("T1")
    lab.sprint("T2")                                         # no session of it ran
    a = lab.session("T1", lambda: lab.commit(subject, {"src/shop.lua": code("shop")}))
    lab.passed("T1")
    r = lab.rows("T1")[a]
    assert (r["grade"], r["why"], r["at_once"]) == ("not_known", why, None)


def test_a_review_that_went_through_the_fast_lane_is_a_review(lab):
    lab.sprint("T1")
    a = lab.session("T1", lambda: lab.commit("T1: one", {"src/a.lua": code("a")}))
    lab.checks("T1", lab.head())
    lab.now += 1
    lab.store.x("INSERT INTO reviews (review_id, project_id, task_id, reviewed_sha, verdict, valid, ts) "
                "VALUES ('r1','g','T1',?,'CHANGES_REQUIRED',1,?)", (lab.head(), lab.now))
    lab.move("T1", S.REVIEWING, S.CHANGES_REQUIRED, review_id="r1", findings=["x"], verification_id="v")
    b = lab.session("T1", lambda: lab.commit("T1: two", {"src/a.lua": code("b")}))
    lab.passed("T1")
    r = lab.rows("T1")[a]
    assert (r["grade"], r["why"], r["repaired_by"]) == ("repaired", "review", b)


def test_what_the_lead_put_right_is_not_the_sessions_own_repair(lab):
    lab.sprint("T1")
    a = lab.session("T1", lambda: lab.commit("T1: one", {"src/a.lua": code("a")}))
    lab.checks("T1", lab.head(), "unit-tests")
    lab.move("T1", S.CHANGES_REQUIRED, S.BLOCKED, blocker="stuck")
    lab.commit("T1: the Lead's fix", {"src/a.lua": code("b")})
    lab.move("T1", S.BLOCKED, S.VERIFYING, resolution="lead", decision_id="d", lead_commit=lab.head())
    lab.passed("T1")
    r = lab.rows("T1")[a]
    assert (r["grade"], r["why"], r["repaired_by"], r["at_once"]) == ("repaired", "check", "", False)


def test_a_gate_that_passed_later_on_the_same_work(lab):
    """A Studio run's failure names no commit, and its own evidence is committed after it."""
    lab.sprint("T1")
    a = lab.session("T1", lambda: lab.commit("T1: one", {"src/a.lua": code("a")}))
    lab.move("T1", S.VERIFYING, S.CHANGES_REQUIRED, verification_id="studio_calls:7",
             findings=["row 3 was red"], studio_calls="7")
    lab.commit("T1: gate evidence", {"docs/evidence/a.md": "ran\n"}, coord="T1")
    b = lab.session("T1", lambda: None)
    lab.passed("T1")
    r = lab.rows("T1")
    assert (r[a]["grade"], r[a]["at_once"], r[b]["grade"]) == ("accepted", True, "no_commit")


def test_a_session_without_a_commit_repairs_nothing(lab):
    lab.sprint("T1")
    a = lab.session("T1", lambda: lab.commit("T1: one", {"src/a.lua": code("a")}))
    lab.checks("T1", lab.head(), "unit-tests")
    b = lab.session("T1", lambda: None)
    lab.checks("T1", lab.head(), "unit-tests")               # said of the work, so of `a`
    c = lab.session("T1", lambda: lab.commit("T1: two", {"src/a.lua": code("c")}))
    lab.passed("T1")
    r = lab.rows("T1")
    assert [(r[x]["grade"], r[x]["repaired_by"]) for x in (a, b, c)] == [
        ("repaired", c), ("no_commit", ""), ("accepted", "")]


def test_a_squashed_removal_is_not_thrown_away(lab):
    lab.commit("T9: old", {"src/old.lua": code("old"), "src/x.lua": code("x")})
    lab.sprint("T1", track="side")
    lab.git("switch", "-q", "-c", "side")

    def work():
        os.remove(os.path.join(lab.repo, "src/old.lua"))
        lab.commit("T1: the old one goes")
    a = lab.session("T1", work)
    b = lab.session("T1", lambda: lab.commit("T1: a number", {"src/n.lua": "n = 1\n"}))
    lab.passed("T1")
    lab.git("switch", "-q", "main")
    lab.git("merge", "-q", "--squash", "side")
    lab.now += 10
    lab.git("commit", "-q", "-m", "all of it")
    lab.track("side", ["T1"], "merged")
    r = lab.rows("T1")
    assert [(r[x]["grade"], r[x]["why"]) for x in (a, b)] == [("not_known", "squashed")] * 2


def test_too_little_to_say_is_not_thrown_away(lab):
    lab.sprint("T1")
    a = lab.session("T1", lambda: lab.commit("T1: a number", {"src/n.lua": "n = 1\n"}))
    lab.git("reset", "-q", "--hard", "HEAD~1")
    lab.session("T1", lambda: lab.commit("T1: another", {"src/n.lua": "n = 2\n"}))
    lab.passed("T1")
    r = lab.rows("T1")[a]
    assert (r["grade"], r["why"]) == ("not_known", "unclear")


@pytest.mark.parametrize("times,grade", [(1, "dropped"), (2, "accepted"), (3, "dropped")])
def test_taken_back_and_put_in_again(lab, times, grade):
    lab.sprint("T1")
    a = lab.session("T1", lambda: lab.commit("T1: one", {"src/a.lua": code("a")}))
    one = lab.head()
    for i in range(times):
        lab.now += 10
        lab.git("revert", "--no-edit", one if i == 2 else "HEAD")
    lab.passed("T1")
    assert lab.rows("T1")[a]["grade"] == grade


def test_taken_back_on_a_track_that_is_still_on_its_way(lab):
    lab.sprint("T1", track="side")
    lab.git("switch", "-q", "-c", "side")
    a = lab.session("T1", lambda: lab.commit("T1: one", {"src/a.lua": code("a")}))
    b = lab.session("T1", lambda: (lab.git("revert", "--no-edit", "HEAD"),
                                   lab.commit("T1: two", {"src/b.lua": code("b")})))
    lab.passed("T1")
    lab.git("switch", "-q", "main")
    lab.track("side", ["T1"], "running")
    r = lab.rows("T1")
    assert (r[a]["grade"], r[a]["why"], r[b]["grade"]) == ("dropped", "taken_back", "accepted")


def test_what_a_merge_brought_in_is_not_the_sessions(lab):
    lab.sprint("T1", track="side")
    lab.git("switch", "-q", "-c", "side")
    first = lab.session("T1", lambda: lab.commit("T1: one", {"src/a.lua": code("a")}))
    lab.git("switch", "-q", "main")
    lab.commit("words of the owner", {"src/owner.lua": code("owner")})
    lab.git("switch", "-q", "side")
    merged = lab.session("T1", lambda: lab.git("merge", "-q", "--no-ff", "-m", "main into side", "main"))
    lab.passed("T1")
    lab.git("switch", "-q", "main")
    lab.track("side", ["T1"], "running")
    got = lab.grade("T1")
    r = {x["session_id"]: x for x in got["rows"]}
    assert r[first]["grade"] == "accepted" and (r[merged]["grade"], r[merged]["made"]) == ("accepted", 1)
    assert got["files"] == ["src/a.lua"]


def test_a_track_moved_onto_the_merge_keeps_the_sessions_own_commits(lab):
    """The session merged its track into main's line: its own commits are behind the second parent."""
    lab.sprint("T1", track="side")
    lab.git("switch", "-q", "-c", "side")

    def work():
        lab.commit("T1: one", {"src/a.lua": code("a")})
        lab.commit("T1: two", {"src/b.lua": code("b")})
        lab.git("switch", "-q", "main")
        lab.commit("words of the owner", {"src/owner.lua": code("owner")})
        lab.commit("T9: other work", {"src/other.lua": code("other")})
        lab.git("switch", "-q", "--detach", "main")
        lab.now += 10
        lab.git("merge", "-q", "--no-ff", "-m", "Merge the two", "side")
        lab.git("branch", "-f", "side", "HEAD")
        lab.git("switch", "-q", "side")
    lab.busy("T9")
    a = lab.session("T1", work)
    lab.passed("T1")
    lab.git("switch", "-q", "main")
    lab.track("side", ["T1"], "running")
    got = lab.grade("T1")
    subjects = {lab.git("log", "-1", "--format=%s", c[0]) for c in got["rows"][0]["commits"]}
    assert (got["rows"][0]["session_id"], got["rows"][0]["grade"]) == (a, "accepted")
    assert subjects == {"T1: one", "T1: two"}
    assert got["files"][:2] == ["src/a.lua", "src/b.lua"] and "src/other.lua" not in got["files"]


def test_who_put_it_right_when_that_one_was_sent_back_for_something_else(lab):
    """b answered the review; what the picture review said of b later does not change that."""
    lab.sprint("T1")

    def work(n):
        return lab.session("T1", lambda: lab.commit(f"T1: {n}", {f"src/{n}.lua": code(n)}))
    a = work("a")
    lab.checks("T1", lab.head())
    lab.review("T1", "CHANGES_REQUIRED")
    b = work("b")
    lab.checks("T1", lab.head())
    lab.review("T1")
    lab.move("T1", S.APPROVED, S.AWAITING_HUMAN, awaiting="visual")
    lab.move("T1", S.AWAITING_HUMAN, S.CHANGES_REQUIRED, actor="model:Reviewer/m", findings=["dark"])
    c = work("c")
    lab.checks("T1", lab.head(), "unit-tests")
    d = work("d")
    lab.checks("T1", lab.head())
    lab.review("T1")
    lab.move("T1", S.APPROVED, S.AWAITING_HUMAN, awaiting="visual")
    lab.move("T1", S.AWAITING_HUMAN, S.COMPLETE, approval_id="p", closeout_id="c")
    lab.complete("T1")
    r = lab.rows("T1")
    assert [(r[x]["grade"], r[x]["why"], r[x]["repaired_by"]) for x in (a, b, c, d)] == [
        ("repaired", "review", b), ("repaired", "picture", d), ("repaired", "check", d), ("accepted", "", "")]


def test_a_closing_session_that_put_it_right_itself(lab):
    lab.sprint("T1")
    a = lab.session("T1", lambda: lab.commit("T1: one", {"src/a.lua": code("a")}))
    lab.checks("T1", lab.head())
    lab.review("T1")
    lab.session("T1", lambda: lab.commit("T1: first closing", {"docs/a.md": "a\n"}), phase="closeout")
    lab.move("T1", S.CLOSING, S.CHANGES_REQUIRED, findings=["closeout: the notes are missing"])
    b = lab.session("T1", lambda: lab.commit("T1: the notes", {"docs/b.md": "b\n"}), phase="closeout")
    lab.complete("T1")
    r = lab.rows("T1")[a]
    assert (r["grade"], r["why"], r["repaired_by"]) == ("repaired", "closing", b)


def test_a_session_that_only_reworded_older_work(lab):
    lab.sprint("T1", track="side")
    lab.git("switch", "-q", "-c", "side")
    lab.session("T1", lambda: lab.commit("T1: one", {"src/a.lua": code("a")}))
    lab.now += 5000
    b = lab.session("T1", lambda: lab.git("commit", "-q", "--amend", "-m", "T1: other words"))
    lab.passed("T1")
    lab.git("switch", "-q", "main")
    lab.track("side", ["T1"], "running")
    r = lab.rows("T1")[b]
    assert (r["grade"], r["why"]) == ("not_known", "rewrote")


# ---- its files -------------------------------------------------------------------------------------------

def test_the_sprints_files_code_first(lab):
    lab.sprint("T1")

    def work():
        lab.commit("T1: a", {"docs/plan.md": "p\n", "src/z.lua": code("z"), "tests/z.spec.lua": code("t"),
                             "src/gone.lua": code("gone")})
        os.remove(os.path.join(lab.repo, "src/gone.lua"))
        lab.commit("T1: b", {"src/a b.lua": code("ab")})
    lab.session("T1", work)
    lab.passed("T1")
    assert lab.grade("T1")["files"] == ["src/a b.lua", "src/z.lua", "tests/z.spec.lua", "docs/plan.md"]


def test_the_summary_lists_the_sprints_own_files(lab):
    from foundry_coordinator.projects.roblox.closeout_template import shipped
    lab.sprint("T1")
    base = lab.head()
    lab.commit("T1: a", {"docs/plan.md": "p\n", "src/z.lua": code("z")})
    lab.commit("T2: b", {"src/two.lua": code("two")})
    lab.commit("T1: log", {"docs/evidence/log.md": "p\n"}, coord="T1")
    P = SimpleNamespace(id="g", ws=Workspace(lab.repo), profile=SimpleNamespace(branch="main"))
    files, note = SG.summary_files(lab.store, P, lab.store.task("g", "T1"), base, lab.head())
    assert (files, note) == (["src/z.lua", "docs/plan.md"], "")
    broken = SimpleNamespace(tasks=lambda p: 1 / 0)
    files, note = SG.summary_files(broken, P, {"task_id": "T1", "data": {}}, base, lab.head())
    assert "src/two.lua" not in files and "src/z.lua" in files and "name this sprint" in note
    P.ws = Workspace(lab.repo + "-not-there")
    files, note = SG.summary_files(lab.store, P, lab.store.task("g", "T1"), base, lab.head())
    assert files == [] and "git could not say" in note
    assert shipped({"changed": [], "changed_note": note}) == [f"- ({note})"]
    many = [f"src/{i}.lua" for i in range(70)]
    assert shipped({"changed": many, "changed_total": 95})[-1] == "- and 35 more"
    assert shipped({}) == ["- (no files)"]


# ---- the backfill -------------------------------------------------------------------------------------------

def _three(lab):
    for n in ("T1", "T2", "T3"):
        lab.sprint(n)
        lab.session(n, lambda n=n: lab.commit(f"{n}: x", {f"src/{n}.lua": code(n)}))
        lab.passed(n)


def _args(**kw):
    return SimpleNamespace(**{"project": "g", "write": False, "again": False, "sprint": [], "repo": "",
                              "branch": "", "calls_from": "", "rows": "", **kw})


def test_the_counted_report_only_reads(lab, tmp_path):
    _three(lab)
    lab.store.conn.close()
    before = open(lab.path, "rb").read()
    said = []
    rows = tmp_path / "rows.jsonl"
    assert SG.command(_args(rows=str(rows)), os.path.dirname(lab.path), said.append) == 0
    text = "\n".join(said)
    assert "3 of 3 finished sprints, 3 implementer sessions" in text and "not asked" in text
    assert "nothing was written" in text
    assert open(lab.path, "rb").read() == before
    assert len(rows.read_text().splitlines()) == 3
    q = SG.reader(lab.path)
    with pytest.raises(Exception, match="readonly"):
        q("INSERT INTO meta VALUES ('a','b')")
    q.close()


def test_the_command_line_reaches_it(lab, capsys):
    from foundry_coordinator import cli
    _three(lab)
    state = os.path.dirname(lab.path)
    assert cli.main(["--state", state, "grade-work", "g"]) == 0
    assert "accepted   3" in capsys.readouterr().out
    assert cli.main(["--state", state, "grade-work", "g", "--write"]) == 0
    assert lab.store.q("SELECT COUNT(*) AS n FROM session_grades")[0]["n"] == 3
    assert cli.main(["--state", state, "grade-work", "nope"]) == 2


def test_which_sessions_have_no_calls_by_month(lab, tmp_path):
    import sqlite3
    _three(lab)
    d = tmp_path / "train"
    d.mkdir()
    c = sqlite3.connect(d / "normalized.sqlite")
    c.execute("CREATE TABLE events (project_id, session_id, event_type, deleted)")
    c.execute("INSERT INTO events VALUES ('g','ses-2','model_call',0)")
    c.commit()
    c.close()
    said = []
    assert SG.command(_args(calls_from=str(d)), os.path.dirname(lab.path), said.append) == 0
    month = time.strftime("%Y-%m", time.gmtime(T0))
    assert any(x.split() == [month, "3", "2", "of", "3"] for x in said)


def test_a_backfill_twice_gives_the_same(lab):
    _three(lab)
    state = os.path.dirname(lab.path)
    assert SG.command(_args(write=True), state, lambda x: None) == 0
    one = lab.store.q("SELECT * FROM session_grades ORDER BY session_id")
    lab.store.x("UPDATE sprint_files SET sent=1")
    assert SG.command(_args(write=True, again=True), state, lambda x: None) == 0
    assert lab.store.q("SELECT * FROM session_grades ORDER BY session_id") == one
    assert lab.store.q("SELECT COUNT(*) AS n FROM sprint_files WHERE sent=0")[0]["n"] == 0
    said = []
    assert SG.command(_args(write=True), state, said.append) == 0
    assert said[0].startswith("0 of 0")                       # all done: nothing is worked out again


def test_a_backfill_stopped_in_the_middle_goes_on(lab):
    _three(lab)
    q, stop = SG.reader(lab.path), threading.Event()
    done = []

    def write(got):
        SG.keep(lab.store, "g", got)
        done.append(got["task_id"])
        stop.set()
    job = SG.Job("g", lab.repo, "main", q, write=write, stop=stop, pause=0)
    job.run()
    assert done == ["T1"]
    again = SG.Job("g", lab.repo, "main", q, write=lambda got: done.append(got["task_id"]), pause=0)
    assert [x[0] for x in again.list] == ["T2", "T3"]
    again.run()
    q.close()
    assert done == ["T1", "T2", "T3"]


def test_a_backfill_waits_for_checks_and_for_a_merge(lab):
    _three(lab)
    assert SG.busy(lab.store.q, "g") == ({}, "")
    lab.track("side", [], "merging")
    assert "side" in SG.busy(lab.store.q, "g")[1]
    q, done, told = SG.reader(lab.path), [], []
    job = SG.Job("g", lab.repo, "main", q, write=done.append, pause=0, tell=told.append)
    job.stop.wait = lambda s: lab.track("side", [], "merged")     # what ends the wait
    job.run()
    q.close()
    assert len(done) == 3 and "side" in told[0]["waiting"]


def test_a_backfill_waits_once_for_a_run_of_checks_and_a_count_never(lab, monkeypatch):
    _three(lab)
    lab.sprint("T7")
    lab.store.x("UPDATE tasks SET state=? WHERE task_id='T7'", (S.VERIFYING,))
    lab.move("T7", S.IMPLEMENTING, S.VERIFYING, head_sha="x", session_idle=True)
    monkeypatch.setattr(SG.time, "time", lambda: float(lab.now))
    waits, done = [], []

    def run(write):
        q = SG.reader(lab.path)
        job = SG.Job("g", lab.repo, "main", q, write=write, pause=0)
        job.stop.wait = lambda s: (waits.append(s), setattr(lab, "now", lab.now + s))
        job.run()
        q.close()
        return job.done
    assert run(None) == 3 and waits == []
    assert run(done.append) == 3 and len(done) == 3
    assert sum(waits) == SG.CHECKS_S                        # before the first sprint only


def test_one_pass_at_a_time(lab):
    assert SG.claim(lab.store, "g", "write", 3, "x", "me") is None
    assert "runs already" in SG.claim(lab.store, "g", "count", 3, "x", "you")
    SG.progress(lab.store, "g", "you", state="done")              # not its pass
    assert SG._run(lab.store, "g")["state"] == "running"
    SG.progress(lab.store, "g", "me", state="done")
    assert SG.claim(lab.store, "g", "count", 3, "x", "you") is None


# ---- in the coordinator ---------------------------------------------------------------------------------------

class Router:
    def __init__(self):
        self.got, self.down = [], ""

    def session_grades(self, post):
        if self.down:
            raise RuntimeError(self.down)
        self.got.append(post)

    def sessions_with_calls(self, project, ids):
        return ids[:1]


def _coordinator(lab):
    P = SimpleNamespace(id="g", foundry=Router(), profile=SimpleNamespace(workspace=lab.repo, branch="main"))
    return SimpleNamespace(store=lab.store, projects={"g": P}, log=lambda m: said.append(m)), P


said: list = []


def _tick(c, P):
    SG._state(c)["at"][P.id] = 0
    SG.tick(c, P)
    SG._state(c)["live"][P.id].join(60)


def test_a_sprint_that_finishes_is_graded_and_sent_and_older_ones_wait_for_the_backfill(lab, monkeypatch):
    said.clear()
    lab.sprint("OLD")
    lab.session("OLD", lambda: lab.commit("OLD: x", {"src/old.lua": code("old")}))
    lab.passed("OLD")
    c, P = _coordinator(lab)
    monkeypatch.setattr(SG.time, "time", lambda: float(lab.now))
    lab.now += 5
    SG.tick(c, P)
    assert SG._state(c)["live"] == {}                       # the first look only starts the clock
    _tick(c, P)
    lab.now += 5
    lab.sprint("NEW")
    a = lab.session("NEW", lambda: lab.commit("NEW: x", {"src/new.lua": code("new")}))
    lab.passed("NEW")
    P.foundry.down = "connection refused"
    _tick(c, P)
    _tick(c, P)
    assert P.foundry.got == [] and len([x for x in said if "refused" in x]) == 1     # told once
    P.foundry.down = ""
    _tick(c, P)
    assert [(p["task_id"], p["rows"][0]["session_id"], p["files"]) for p in P.foundry.got] == [
        ("NEW", a, ["src/new.lua"])]
    _tick(c, P)
    assert len(P.foundry.got) == 1                           # sent once


def test_a_track_given_up_later_corrects_its_rows(lab, monkeypatch):
    said.clear()
    c, P = _coordinator(lab)
    monkeypatch.setattr(SG.time, "time", lambda: float(lab.now))
    _tick(c, P)
    lab.now += 5
    lab.track("side", ["T1"], "running")
    _on_branch(lab, "T1", "T1: one")
    _tick(c, P)
    lab.track("side", ["T1"], "stopped")
    _tick(c, P)
    assert said == []
    assert [p["rows"][0]["grade"] for p in P.foundry.got] == ["accepted", "dropped"]


def test_one_that_cannot_be_graded_holds_up_neither_the_others_nor_the_sending(lab, monkeypatch):
    said.clear()
    c, P = _coordinator(lab)
    monkeypatch.setattr(SG.time, "time", lambda: float(lab.now))
    _tick(c, P)
    lab.now += 5
    _three(lab)
    real, tried = SG.Sprint, []

    def sprint(rec, hist, task, ts):
        tried.append(task)
        if task == "T1":
            raise RuntimeError("odd record")
        return real(rec, hist, task, ts)
    monkeypatch.setattr(SG, "Sprint", sprint)
    for _ in range(3):
        _tick(c, P)
    assert sorted(p["task_id"] for p in P.foundry.got) == ["T2", "T3"]
    assert tried.count("T1") == 1 and len([x for x in said if "odd record" in x]) == 1
    monkeypatch.setattr(SG, "Sprint", real)
    lab.now += 3700                                          # tried again after an hour
    _tick(c, P)
    assert sorted(p["task_id"] for p in P.foundry.got) == ["T1", "T2", "T3"]


def test_given_up_is_looked_at_again_the_next_day(lab, monkeypatch):
    said.clear()
    c, P = _coordinator(lab)
    monkeypatch.setattr(SG.time, "time", lambda: float(lab.now))
    _tick(c, P)
    lab.now += 5
    lab.track("side", ["T1"], "stopped")
    _on_branch(lab, "T1", "T1: one")
    _tick(c, P)
    lab.git("merge", "-q", "--squash", "side")
    lab.now += 10
    lab.git("commit", "-q", "-m", "prep: by hand")
    _tick(c, P)
    assert [p["rows"][0]["grade"] for p in P.foundry.got] == ["dropped"]
    lab.now += 90000
    _tick(c, P)
    assert [p["rows"][0]["why"] for p in P.foundry.got] == ["track_given_up", "by_hand"] and said == []


def test_the_tables_are_made_without_ending_anothers_write(lab):
    with pytest.raises(RuntimeError):
        with lab.store.tx():
            lab.store.x("INSERT INTO meta (key, value) VALUES ('half','1')")
            lab.store._session_grades_ready = False
            SG.migrate(lab.store)
            raise RuntimeError("undone")
    assert lab.store.meta("half") is None


def test_one_the_router_cannot_take_does_not_hold_up_the_others(lab):
    _three(lab)
    r = Router()
    for t in ("T1", "T2", "T3"):
        SG.keep(lab.store, "g", lab.grade(t))
    take = r.session_grades
    r.session_grades = lambda post: (_ for _ in ()).throw(RuntimeError("POST x: HTTP 400 bad")) \
        if post["task_id"] == "T1" else take(post)
    assert SG.send(lab.store, "g", r) == 2 and SG.send(lab.store, "g", r) == 0


def test_the_pages_button(lab):
    said.clear()
    _three(lab)
    c, P = _coordinator(lab)
    with pytest.raises(ValueError, match="unknown op"):
        SG.start(c, P, "delete", "x")
    with pytest.raises(ValueError, match="nothing runs"):
        SG.start(c, P, "stop", "x")
    SG.start(c, P, "count", "x")
    SG._state(c)["jobs"]["g"]["thread"].join(60)
    st = SG.status(c)["g"]
    assert st["state"] == "done" and st["counts"]["grades"] == {"accepted": 3} and "me" not in st
    assert [x["without_calls"] for x in st["counts"]["months"].values()] == [0]      # the router has them
    assert lab.store.q("SELECT COUNT(*) AS n FROM session_grades")[0]["n"] == 0        # only counted
    SG.start(c, P, "write", "x")
    SG._state(c)["jobs"]["g"]["thread"].join(60)
    assert lab.store.q("SELECT COUNT(*) AS n FROM session_grades")[0]["n"] == 3
