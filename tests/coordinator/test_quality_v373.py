"""The quality records (quality.py): what served each ended session, and what became of each
review finding. Real git, the coordinator with its fakes."""

import json
import os
import time

from foundry_coordinator import automation, control, quality as Q
from foundry_coordinator import states as S
from foundry_coordinator.adapters.base import sum_tokens
from tests.coordinator.helpers import FakeFoundry, coordinator, git, make_repo, write_ok, write_profile

T = [{"id": t, "title": t, "spec": "Write src/a.txt.", "scope": ["src/a.txt"]} for t in ("T1", "T2")]


class Router(FakeFoundry):
    def __init__(self):
        super().__init__()
        self.answers, self.asked, self.away = {}, [], False

    def served_models(self, sid):
        self.asked.append(sid)
        return None if self.away else self.answers.get(sid, {})      # unknown: an empty answer


class Clock:
    def __init__(self):
        self.t = time.time()

    def __call__(self):
        return self.t


def world(tmp_path, on=True):
    root, _ = make_repo(tmp_path, "game", T)
    prof = write_profile(tmp_path, "game", root,
                         extra="[automation]\nquality_records = true\n" if on else "")
    f, clk = Router(), Clock()
    c = coordinator(tmp_path, [prof], {"game": write_ok("src/a.txt")}, foundry={"game": f}, clock=clk)
    return c, c.projects["game"], f, clk, root


def run(c, P, clk, n=1):
    """Sweeps until `n` of them have written."""
    out = 0
    for _ in range(400):
        got = Q.sweep(c, P)
        if got:
            out += got
            n -= 1
            if not n:
                return out
            clk.t += Q.SWEEP_EVERY_S + 1
        time.sleep(0.01)
    return out


def run_once(c, P):
    """One whole sweep: started, waited for, written."""
    from foundry_coordinator import model_calls as MC
    got = Q.sweep(c, P)
    for _ in range(400):
        if not MC.of(c).started(("quality", P.id)):
            return got
        time.sleep(0.01)
        got = Q.sweep(c, P)
    raise AssertionError("the sweep never ended")


def ended(c, sid, tid="T1", role="implementer", persona="P", tokens=None):
    c.store.add_session(sid, "game", tid, "r", role, "implement", 1, "kilo", persona)
    c.store.update_session(sid, status="idle", ended_ts=time.time(), outcome="idle",
                           data={"tokens": tokens or {}})


def commit(root, rel, text):
    p = os.path.join(str(root), *rel.split("/"))
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", f"T1: {rel}")
    return git(root, "rev-parse", "HEAD")


def test_off_asks_nobody_and_writes_nothing(tmp_path):
    c, P, f, clk, _ = world(tmp_path, on=False)
    ended(c, "s1")
    assert not Q.on(P) and Q.sweep(c, P) == 0 and f.asked == []
    st = Q.status(c)["game"]
    assert st["on"] is st["broken_on"] is False and not st["broken"] and not st["labels"]["asked"]
    assert not c.store.q("SELECT name FROM sqlite_master WHERE name='session_facts'")
    automation.set_live(P, "quality_records", True)
    assert Q.on(P)


def test_a_session_is_kept_with_the_model_that_served_it_and_every_token_kind(tmp_path):
    c, P, f, clk, _ = world(tmp_path)
    f.answers["s1"] = {"served_models": ["claude-sonnet-5-5"], "backends": ["meridian"], "calls": 7}
    ended(c, "s1", tokens={"input": 10, "output": 5, "reasoning": 3, "cache_read": 900})
    ended(c, "s2", persona="Foundry-Max")                      # the router knows nothing yet
    c.store.add_session("s3", "game", "T1", "r", "implementer", "implement", 1, "kilo", "P")  # runs
    assert run(c, P, clk) == 2
    rows = {r["session_id"]: r for r in c.store.q("SELECT * FROM session_facts")}
    assert set(rows) == {"s1", "s2"}
    assert rows["s1"]["known"] == 1 and rows["s1"]["models"] == '["claude-sonnet-5-5"]'
    assert '"cache_read": 900' in rows["s1"]["tokens"] and '"reasoning": 3' in rows["s1"]["tokens"]
    # never the persona's name in the model's place; asked again later, a few times only
    assert rows["s2"]["known"] == 0 and rows["s2"]["models"] == "[]"
    f.answers["s2"] = {"served_models": ["qwen3.8-flash"], "calls": 1}
    clk.t += Q.SWEEP_EVERY_S + 1
    assert run(c, P, clk) == 1 and f.asked.count("s1") == 1
    assert c.store.q("SELECT known FROM session_facts WHERE session_id='s2'")[0]["known"] == 1


def test_a_session_the_router_never_knew_is_given_up(tmp_path):
    c, P, f, clk, _ = world(tmp_path)
    ended(c, "s1")
    run(c, P, clk, n=Q.TRIES)
    clk.t += Q.SWEEP_EVERY_S + 1
    assert Q.sweep(c, P) == 0 and f.asked.count("s1") == Q.TRIES


def test_a_router_that_is_away_uses_up_no_try(tmp_path):
    c, P, f, clk, _ = world(tmp_path)
    ended(c, "s1")
    f.away = True
    for _ in range(Q.TRIES + 2):
        assert run_once(c, P) == 0
        clk.t += Q.SWEEP_EVERY_S + 1
    f.away = False
    f.answers["s1"] = {"served_models": ["claude-sonnet-5-5"], "calls": 1}
    run(c, P, clk)
    assert c.store.q("SELECT known, tries FROM session_facts") == [{"known": 1, "tries": 1}]


def test_an_error_over_one_session_never_holds_up_the_others(tmp_path):
    c, P, f, clk, _ = world(tmp_path)
    ended(c, "bad")
    ended(c, "s1")
    real = f.served_models
    f.served_models = lambda sid: 1 / 0 if sid == "bad" else real(sid)
    f.answers["s1"] = {"served_models": ["m"], "calls": 1}
    run(c, P, clk)
    assert {r["session_id"]: r["known"] for r in c.store.q("SELECT * FROM session_facts")} == {
        "bad": 0, "s1": 1}


def test_a_failed_sweep_never_stops_the_tick(tmp_path, monkeypatch):
    c, P, f, clk, _ = world(tmp_path)
    ended(c, "s1")
    monkeypatch.setattr(Q, "_read", lambda *a: 1 / 0)
    logged = []
    c.log = logged.append
    for _ in range(100):
        c.tick()
        if any("quality records failed" in m for m in logged):
            break
        time.sleep(0.01)
    assert any("quality records failed: ZeroDivisionError" in m for m in logged)


def review(c, sha, verdict, *findings, repairs=()):
    r = c.store.save_review("game", "T1", sha, "reviewer", "R", verdict, True, "", {
        "findings": [{"severity": s, "file": f, "message": m} for s, f, m in findings],
        "required_repairs": list(repairs)}, "")
    time.sleep(0.002)
    return r


def outcomes(c):
    return {r["text"]: r["outcome"] for r in c.store.q("SELECT text, outcome FROM finding_facts")}


def test_what_became_of_each_finding(tmp_path):
    c, P, f, clk, root = world(tmp_path)
    crash = ("blocker", "src/a.txt", "the shop crashes when the coin count is negative")
    label = ("minor", "src/a.txt", "the price label is cut at the phone width of 390")
    a = git(root, "rev-parse", "HEAD")
    review(c, a, "CHANGES_REQUIRED", crash, label)
    Q.migrate(c.store)
    assert Q._reviews_due(c.store, P, 0, {}, 0) == []          # no later review yet: not settled
    b = commit(root, "src/a.txt", "fixed one\n")
    review(c, b, "CHANGES_REQUIRED", label)
    d = commit(root, "docs/evidence/T1/run.log", "again\n")
    review(c, d, "CHANGES_REQUIRED", ("major", "src/b.txt", "the save is never written on leave"))
    review(c, d, "APPROVED")
    run(c, P, clk)
    got = outcomes(c)
    assert got[crash[2]] == "fixed"
    assert got["the save is never written on leave"] == "dropped"     # approved at the same commit
    rows = [r["outcome"] for r in c.store.q("SELECT outcome FROM finding_facts WHERE text=? "
                                            "ORDER BY review_ts", (label[2],))]
    assert rows == ["again", "paper"]                          # only a log changed after it


def test_a_finding_of_a_sprint_that_ended_unreviewed_and_a_commit_git_lost(tmp_path):
    c, P, f, clk, root = world(tmp_path)
    head = git(root, "rev-parse", "HEAD")
    review(c, "0" * 40, "CHANGES_REQUIRED", ("major", "src/a.txt", "first"))
    review(c, head, "CHANGES_REQUIRED", ("major", "src/b.txt", "second one entirely"))
    c.approve("game", "T1", [], "victor")                       # the sprint's row
    c.store.update_task("game", "T1", state=S.COMPLETE)
    run(c, P, clk)
    assert outcomes(c) == {"second one entirely": "unchecked"}   # git is asked again first
    for _ in range(Q.LOST_TRIES - 1):
        Q._mem(c).clear()                                       # a coordinator that started again
        clk.t += Q.LOST_AGAIN_S + 1
        run_once(c, P)
    assert outcomes(c) == {"first": "", "second one entirely": "unchecked"}


def test_a_finding_asked_again_at_the_same_commit_was_not_fixed_the_first_time(tmp_path):
    c, P, f, clk, root = world(tmp_path)
    crash = ("major", "src/a.txt", "the shop crashes when the coin count is negative")
    a = git(root, "rev-parse", "HEAD")
    review(c, a, "CHANGES_REQUIRED", crash)
    review(c, a, "CHANGES_REQUIRED", crash)
    b = commit(root, "src/a.txt", "fixed\n")
    review(c, b, "APPROVED")
    run(c, P, clk)
    assert [r["outcome"] for r in c.store.q("SELECT outcome FROM finding_facts ORDER BY review_ts")] \
        == ["again", "fixed"]


def part(c, sha, verdict, n, *findings, of=2):
    return c.store.save_review("game", "T1", sha, "reviewer", "R", verdict, True, "", {
        "packet": {"split": {"part": n, "of": of}},
        "findings": [{"severity": s, "file": f, "message": m} for s, f, m in findings]}, "")


def test_a_split_review_is_settled_by_a_whole_round_only(tmp_path):
    c, P, f, clk, root = world(tmp_path)
    Q.migrate(c.store)
    crash = ("major", "src/a.txt", "the shop crashes when the coin count is negative")
    label = ("major", "src/b.txt", "the price label is cut at the phone width of 390")
    a = git(root, "rev-parse", "HEAD")
    part(c, a, "CHANGES_REQUIRED", 1, crash, label)
    part(c, a, "APPROVED", 2)                                   # the other half of the same round
    assert Q._reviews_due(c.store, P, 0, {}, 0) == []
    b = commit(root, "src/a.txt", "fixed\n")
    part(c, b, "APPROVED", 1)
    assert Q._reviews_due(c.store, P, 0, {}, 0) == []           # the second half still runs
    part(c, b, "CHANGES_REQUIRED", 2, label)
    run(c, P, clk)
    assert outcomes(c) == {crash[2]: "fixed", label[2]: "again"}


def test_other_sprints_commits_and_thrown_away_reviews_settle_nothing(tmp_path):
    c, P, f, clk, root = world(tmp_path)
    c.approve("game", "T1", [], "victor")
    Q.migrate(c.store)
    a = git(root, "rev-parse", "HEAD")
    review(c, a, "CHANGES_REQUIRED", ("major", "src/a.txt", "the coin count is wrong"))
    commit(root, "src/z.txt", "theirs\n")
    git(root, "commit", "-q", "--amend", "-m", "T2: theirs")
    b = commit(root, "docs/note.md", "mine\n")
    early = review(c, b, "CHANGES_REQUIRED", ("major", "src/a.txt", "asked by nobody"))
    c.store.merge_data("game", "T1", early_review_discarded=[early])
    assert Q._reviews_due(c.store, P, 0, {}, 0) == []
    review(c, b, "APPROVED")
    run(c, P, clk)
    assert outcomes(c) == {"the coin count is wrong": "paper"}


def test_a_repair_that_repeats_a_finding_is_counted_once_and_another_role_may_answer(tmp_path):
    c, P, f, clk, root = world(tmp_path)
    c.approve("game", "T1", [], "victor")
    a = git(root, "rev-parse", "HEAD")
    review(c, a, "CHANGES_REQUIRED", ("major", "src/a.txt", "write the save when the player leaves"),
           repairs=["write the save when the player leaves", "name the evidence of the phone run"])
    b = commit(root, "src/a.txt", "fixed\n")
    c.store.save_review("game", "T1", b, "deep_reviewer", "D", "APPROVED", True, "", {}, "")
    Q.migrate(c.store)
    assert Q._reviews_due(c.store, P, 0, {}, 0) == []           # its own role may still look
    c.store.update_task("game", "T1", state=S.COMPLETE)
    run(c, P, clk)
    assert outcomes(c) == {"write the save when the player leaves": "fixed",
                           "name the evidence of the phone run": "fixed"}


def test_a_session_that_went_on_is_counted_again_and_a_timeout_has_its_tokens(tmp_path, monkeypatch):
    c, P, f, clk, _ = world(tmp_path)
    ended(c, "s1", tokens={"input": 5, "output": 1})
    ended(c, "cut")
    f.answers["s1"] = f.answers["cut"] = {"served_models": ["m"], "calls": 1}
    monkeypatch.setattr(P.client, "messages", lambda sid, directory: [
        {"info": {"tokens": {"input": 9, "output": 2, "cache": {"read": 30}}}}], raising=False)
    run(c, P, clk)
    rows = lambda: {r["session_id"]: (json.loads(r["tokens"]), r["calls"]) for r in     # noqa: E731
                    c.store.q("SELECT * FROM session_facts")}
    assert rows() == {"s1": ({"input": 5, "output": 1}, 1),
                      "cut": ({"input": 9, "output": 2, "cache_read": 30}, 1)}
    f.answers["s1"] = {"served_models": ["m", "n"], "calls": 8}
    c.store.update_session("s1", ended_ts=time.time() + 5, data={"tokens": {"input": 50, "output": 7}})
    clk.t += Q.SWEEP_EVERY_S + 1
    run(c, P, clk)
    assert rows()["s1"] == ({"input": 50, "output": 7}, 8) and f.asked.count("cut") == 1


def test_a_router_that_answers_only_errors_uses_up_no_try(tmp_path):
    c, P, f, clk, _ = world(tmp_path)
    ended(c, "s1")
    f.served_models = lambda sid: 1 / 0
    for _ in range(Q.TRIES + 1):
        assert run_once(c, P) == 0
        clk.t += Q.SWEEP_EVERY_S + 1
    assert not c.store.q("SELECT * FROM session_facts")


def test_a_code_review_call_is_recorded_from_its_answer(tmp_path):
    c, P, f, clk, _ = world(tmp_path)
    c.approve("game", "T1", [], "victor")
    Q.note_review_call(c, P, c.store.task("game", "T1"), {"rsid": "review-r-1", "role": "reviewer", "persona": "R"}, {
        "served_model": "claude-sonnet-5-5", "served_backend": "meridian", "usage": {
            "prompt_tokens": 100, "completion_tokens": 30, "prompt_tokens_details": {"cached_tokens": 80},
            "completion_tokens_details": {"reasoning_tokens": 10}}})
    [m] = Q.models(c.store, P, ["T1"])
    assert m == {"role": "reviewer", "model": "claude-sonnet-5-5", "sessions": 1, "counted": 1, "calls": 1,
                 "input": 20, "output": 20, "reasoning": 10, "cache_read": 80, "cache_write": 0}
    off = world(tmp_path / "off", on=False) if (tmp_path / "off").mkdir() is None else None
    Q.note_review_call(off[0], off[1], {"task_id": "T1"}, {"rsid": "r"}, {})
    assert not off[0].store.q("SELECT name FROM sqlite_master WHERE name='session_facts'")


def test_the_measures_compare_the_newest_sprints_with_the_ones_before(tmp_path, monkeypatch):
    c, P, f, clk, root = world(tmp_path)
    monkeypatch.setattr(Q, "WINDOWS", (("recent", 1), ("before", 1)))
    for i, tid in enumerate(("T1", "T2")):
        c.store._record("game", tid, "REVIEW", "COMPLETE", {}, "t")
        time.sleep(0.002)
    f.answers["n1"] = {"served_models": ["claude-sonnet-5-5"], "calls": 4}
    ended(c, "n1", "T2", tokens={"input": 5, "output": 2})
    for s in ("o1", "o2"):
        ended(c, s, "T1")
    run(c, P, clk)
    b = Q.build(c.store, P)
    m = {x["key"]: x for x in b["measures"]}
    assert (b["sprints"], b["sprints_before"]) == (1, 1)
    assert (m["sessions_per_sprint"]["value"], m["sessions_per_sprint"]["before"]) == (1.0, 2.0)
    assert (m["served_known"]["value"], m["served_known"]["before"]) == (100.0, 0.0)
    assert b["models"] == [{"role": "implementer", "model": "claude-sonnet-5-5", "sessions": 1, "counted": 1,
                            "calls": 4, "input": 5, "output": 2, "reasoning": 0, "cache_read": 0,
                            "cache_write": 0}]
    # one measure that fails is one row, not the page
    monkeypatch.setattr(Q, "MEASURES", [lambda *a: 1 / 0, *Q.MEASURES])
    assert Q.build(c.store, P)["measures"][0]["error"] == "ZeroDivisionError"


def test_the_heartbeat_carries_the_block(tmp_path):
    c, P, f, clk, _ = world(tmp_path)
    me = control.ControlChannel.__new__(control.ControlChannel)
    me.c = c
    assert me._quality_status()["game"]["on"] is True


def test_every_token_kind_is_counted():
    ms = [{"info": {"tokens": {"input": 5, "output": 2, "reasoning": 1,
                               "cache": {"read": 100, "write": 7}}}}, {"info": {}},
          {"info": {"tokens": {"input": 1, "output": 1, "cache": None}}}]
    assert sum_tokens(ms) == {"input": 6, "output": 3, "reasoning": 1, "cache_read": 100,
                              "cache_write": 7}
    assert sum_tokens([]) == {"input": 0, "output": 0}
