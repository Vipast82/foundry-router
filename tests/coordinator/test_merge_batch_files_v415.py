"""v0.181.415 (2026-12-28): a track's merge Studio batch runs in the main checkout while the
main sprint is verified there. The files that run writes are the coordinator's, which commits them
when it ends; everything else in the checkout is judged as before. And the allow-list's lines are
written before a revision is checked, so writing them no longer sends a sprint in review back."""

import json
import os
import time

import pytest

from foundry_coordinator import states as S
from foundry_coordinator.adapters.base import FAIL, PASS
from tests.coordinator.helpers import coordinator, make_repo, run_until, write_profile
from tests.coordinator.test_tracks_studio_batch import build_track, drive, env, track  # noqa: F401
from tests.coordinator.test_w1_nohuman import T1, _state, report

LINES, RAW = "docs/progress/B3_studio_lines.txt", "docs/progress/B3_EVIDENCE_RAW.log"


class Batch:
    """The merge batch of a track, its Studio run for B3 going on (`before`: files that lay in
    the checkout when it started). The run has written its files; it is not looked at again
    until let_end()."""

    def __init__(self, env, monkeypatch, before=(), first=None):
        self.c, self.P, self.clock, self.root, self.pf = env([{"result": "PASS"}])
        if first:
            first(self)
        build_track(self.c, self.P)
        for rel, text in dict(before).items():
            self.write(rel, text)
        self.sc = self.c.studio_calls
        self.tick, self.ended = self.sc.tick, False
        monkeypatch.setattr(self.sc, "tick", lambda *a, **k: self.tick(*a, **k) if self.ended else None)
        drive(self.c, self.clock, lambda: self.run())
        want = os.path.join(self.root, ".plan", "tmp", "gate", "B3", "calls_pipeline.json")
        for _ in range(600):
            try:
                with open(want) as f:
                    if json.load(f).get("phase") == "done":
                        break
            except (OSError, ValueError):
                pass
            time.sleep(0.05)
        assert os.path.exists(os.path.join(self.root, LINES))

    def write(self, rel, text):
        p = os.path.join(self.root, *rel.split("/"))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)

    def run(self):
        return self.sc._d(self.P, "B3").get("run")

    def let_end(self):
        self.ended = True
        drive(self.c, self.clock, lambda: track(self.c)["state"] == "merged")

    def check(self, tid="T1", phase="verify", **data):
        head = self.P.ws.head()
        t = dict(self.c.store.task("game", tid) or {"task_id": tid, "data": {}}, base_sha=head)
        t["data"] = {**(t["data"] or {}), "task_base": head, "baseline_dirty": {}, **data}
        [r] = [r for r in self.c._generic_checks(self.P, t, self.P.adapter.describe(tid), head, phase)
               if r.check == "coordinator.unrelated_preserved"]
        return r


@pytest.mark.parametrize("phase", ["verify", "closeout"])
def test_the_files_of_the_running_batch_are_not_the_main_sprints(env, monkeypatch, phase):  # noqa: F811
    b = Batch(env, monkeypatch)
    assert b.run() and {LINES, RAW} <= {p for _, p in b.P.ws.status()}
    r = b.check(phase=phase)
    assert r.result == PASS and "being written by a merge Studio run" in r.detail and LINES in r.detail
    b.let_end()                                      # it committed them itself
    r = b.check(phase=phase)
    assert r.result == PASS and "merge Studio run" not in r.detail


@pytest.mark.parametrize("stray", [
    "docs/progress/B3_notes.txt",                    # the batch's sprint, not a file its run writes
    "docs/progress/B1_studio_lines.txt",             # such a file of a sprint that has no run now
    "docs/evidence/B3/s46/not_logged.png",           # a picture the run did not log
    "src/other.txt"])
def test_everything_else_is_judged_as_before(env, monkeypatch, stray):  # noqa: F811
    b = Batch(env, monkeypatch)
    b.write(stray, "x")
    r = b.check()
    assert r.result == FAIL and stray in r.detail
    assert LINES not in r.detail.split("being written")[0]


def test_a_picture_the_run_logged_is_its_own(env, monkeypatch):  # noqa: F811
    b, pic = Batch(env, monkeypatch), "docs/evidence/B3/s46/seen.png"
    b.write(pic, "x")
    assert b.check().result == FAIL
    gate = f".plan/tmp/gate/B3/{b.run()['head'][:12]}.calls.json"
    with open(os.path.join(b.root, gate)) as f:
        calls = json.load(f)
    calls["raw_results"] = {**(calls.get("raw_results") or {}), "captures": f"PASS: CAPTURE {pic}\n"}
    b.write(gate, json.dumps(calls))
    assert b.check().result == PASS


def test_a_file_that_was_there_before_the_run_is_judged_until_the_run_changes_it(env, monkeypatch):  # noqa: F811
    left = "docs/progress/B3_gate_expect_full.json"
    b = Batch(env, monkeypatch, before={left: "{}"})
    r = b.check()
    assert r.result == FAIL and left in r.detail
    b.write(left, '{"S51": 2}')
    assert b.check().result == PASS


def test_a_file_the_sprint_started_with_may_be_rewritten_by_the_run_only(env, monkeypatch):  # noqa: F811
    b = Batch(env, monkeypatch, before={RAW: "old\n"})
    assert b.check(baseline_dirty={RAW: "0" * 16}).result == PASS
    b.write("src/mine.txt", "changed")
    r = b.check(baseline_dirty={RAW: "0" * 16, "src/mine.txt": "0" * 16})
    assert r.result == FAIL and "pre-existing" in r.detail and "src/mine.txt" in r.detail


def test_no_file_is_left_out_without_a_run(env, monkeypatch):  # noqa: F811
    b = Batch(env, monkeypatch)
    m, paths = b.c.tracks.merger, [LINES, RAW, "src/a.txt"]
    assert m.batch_files(b.P, "T1", paths) == {LINES, RAW}
    assert m.batch_files(b.P, "B3", paths) == set()              # the batch's own sprint
    assert m.batch_files(b.c.tracks.project_for(b.P, b.c.store.task("game", "B1")), "T1", paths) == set()
    d = b.sc._d(b.P, "B3")
    b.sc._save(b.P, "B3", {**d, "run": {**d["run"], "run_id": "another"}})
    assert m.batch_files(b.P, "T1", paths) == set()              # a run that is not the batch's
    assert b.check().result == FAIL
    b.sc._save(b.P, "B3", {k: v for k, v in d.items() if k != "run"})
    assert m.batch_files(b.P, "T1", paths) == set()
    assert b.check().result == FAIL                              # (and the kept result is not reused)


def test_a_sprint_that_is_verified_beside_a_running_batch_passes(env, monkeypatch):  # noqa: F811
    """As it stood that night: its work was done and it was being verified when the run began."""
    def t1_done(b):
        b.c.approve("game", "T1", [], "victor")
        drive(b.c, b.clock, lambda: b.c.store.task("game", "T1")["state"] == S.COMPLETE)
    b = Batch(env, monkeypatch, first=t1_done)
    b.c.store.x("UPDATE tasks SET state=? WHERE task_id='T1'", (S.VERIFYING,))
    drive(b.c, b.clock, lambda: b.c.store.task("game", "T1")["state"] != S.VERIFYING, limit=80)
    drive(b.c, b.clock, lambda: b.c.store.task("game", "T1")["state"] in (
        S.COMPLETE, S.CHANGES_REQUIRED, S.BLOCKED), limit=80)
    t = b.c.store.task("game", "T1")
    assert t["state"] == S.COMPLETE and b.run(), (t["state"], t["next_action"])
    b.let_end()


# ------------------------------------------------------------------ grants come first

def _allow_listed(tmp_path, monkeypatch=None):
    from tests.coordinator.test_revamp_scope import GATE_RUNNER

    def agent(ctx):
        return {"writes": {"src/a.txt": "OK", "tests/GateRunner.lua":
                           GATE_RUNNER.replace("client = 22", "client = 23")},
                "commit": "T1: work plus the boot row", "final": report()}
    root, _ = make_repo(tmp_path, "game", [T1], extra_files={"tests/GateRunner.lua": GATE_RUNNER})
    c = coordinator(tmp_path, [write_profile(tmp_path, "game", root)], {"game": agent})
    if monkeypatch:
        monkeypatch.setattr(c, "_grant_first", lambda *a: False)
    c.approve("game", "T1", [], "victor")
    assert run_until(c, lambda: _state(c) == S.COMPLETE)
    sets = c.store.q("SELECT DISTINCT revision FROM verifications WHERE task_id='T1' "
                     "AND phase='verify'")
    back = [h for h in c.store.history("game", "T1")
            if h["from_state"] == S.REVIEWING and h["to_state"] == S.VERIFYING]
    return c, sets, back


def test_the_allow_lists_line_is_written_before_the_revision_is_checked(tmp_path):
    c, sets, back = _allow_listed(tmp_path)
    [g] = c.store.task("game", "T1")["data"]["scope_grants"]
    assert g["path"] == "tests/GateRunner.lua" and g["actor"] == "policy:scope_auto_approve"
    assert len(sets) == 1 and not back               # one revision checked, and reviewed


def test_the_scope_check_still_writes_a_line_that_was_not_seen(tmp_path, monkeypatch):
    c, sets, back = _allow_listed(tmp_path, monkeypatch)
    assert c.store.task("game", "T1")["data"]["scope_grants"]
    assert len(sets) == 2 and back                   # (then the commit moves the head under the review)
