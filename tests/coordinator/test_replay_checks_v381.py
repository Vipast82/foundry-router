"""The replay set's third question (docs/plans/CHECKS_FIRST_PLAN.md, part 1): would checks agreed before
the build have helped on this game's own past sprints? Real git, the coordinator with its fakes."""
import json
import threading
import time
from types import SimpleNamespace

import pytest

from foundry_coordinator import control, plan_reading
from foundry_coordinator import replayset as RS
from foundry_coordinator.adapters.foundry import FoundryDenied
from foundry_coordinator.automation import set_live
from tests.coordinator.helpers import review_json
from tests.coordinator.test_replayset_v374 import FAULT, World



@pytest.fixture(scope="module")
def made(tmp_path_factory):
    return World(tmp_path_factory.mktemp("rc"))


@pytest.fixture
def w(made, monkeypatch):
    monkeypatch.setattr(RS, "MIN_CASES", 3)
    c, made.asked, made.say = made.c, [], None
    RS.migrate(c.store)
    for table in ("replay_cases", "replay_runs", "replay_results", "replay_lists"):
        c.store.x(f"DELETE FROM {table}")
    c.store.set_meta("replay_todo:game", "{}")
    for k in ("_replay_calls", "_replay_mem", "_replay_seen", "_replay_on"):
        c.__dict__.pop(k, None)
    set_live(made.P, "replay_set", True)
    monkeypatch.setattr(made.P.adapter, "rule_texts", lambda which: f"RULES {which}", raising=False)
    made.collected()
    made.builder, made.reader = (made.P.profile.persona(r) for r in ("implementer", "reviewer"))
    assert made.builder != made.reader
    return made


class Talk:
    """What each persona answers, by the question it gets. `named` is the judge's answer for a sprint."""
    def __init__(self, w, named=lambda task, checks: True, good=lambda with_checks: with_checks, reader=("the shop "
                 "closed and opened again charges once",), fail=lambda kind, text: None):
        self.w, self.named, self.good, self.reader, self.fail = w, named, good, list(reader), fail
        self.calls: list = []
        w.say = self

    def __call__(self, persona, messages, _chat):
        system, text = messages[0]["content"], messages[-1]["content"]
        kind = "list" if system == RS.LIST else "read" if system == RS.READ else "judge" if system == RS.JUDGE \
            else "build" if system == RS.BUILD else "review"
        self.calls.append((kind, persona, text))
        self.fail(kind, text)
        if kind == "list":
            return json.dumps({"checks": ["src/a.txt holds OK", "  src/a.txt   holds OK ", "", "the file ends with a newline"]})
        if kind == "read":
            return json.dumps({"add": [*self.reader, "SRC/a.txt holds ok"]})
        if kind == "judge":
            yes = self.named(text, text)
            return json.dumps({"named": yes, "line": 3 if yes else 0, "why": "check 3 opens the shop twice"})
        if kind == "build":
            ok = self.good("# The checks agreed before this build" in text)
            return json.dumps({"files": [{"path": "src/a.txt", "content": "OK\n" + ("good" if ok else "bad")}]})
        return review_json(text, "CHANGES_REQUIRED", [FAULT]) if "+bad" in text else review_json(text)

    def of(self, kind):
        return [(p, t) for k, p, t in self.calls if k == kind]


AGREED = "1. src/a.txt holds OK\n2. the file ends with a newline\n3. the shop closed and opened again charges once"


def test_the_list_is_agreed_from_the_plan_alone_and_the_build_gets_it(w):
    talk = Talk(w)
    r = w.run("checks", {}, {})
    x = r["result"]
    assert r["state"] == "done" and (x["now"], x["new"], x["says"]) == (0.0, 100.0, "better")
    assert r["now_side"] == {"persona": w.builder, "rules": "full"}
    assert r["new_side"] == {"persona": w.builder, "rules": "full", "checks": True, "reader": w.reader,
                             "judge": w.P.profile.persona("deep_reviewer")}       # the profile has one
    # the builder writes the list from the plan and nothing else: no rules, no file of the game
    lists, reads, builds = talk.of("list"), talk.of("read"), talk.of("build")
    assert len(lists) == 6 == len(reads) and {p for p, _ in lists} == {w.builder} and {p for p, _ in reads} == {w.reader}
    assert all(t == "# The sprint\n\nWrite src/a.txt.\n\nFiles it may change: src/**" for _, t in lists)
    # the reader gets the plan and the builder's checks; what it repeats is not added
    assert all(t == "# The sprint\n\nWrite src/a.txt.\n\nFiles it may change: src/**\n\n# The builder's checks\n\n"
               "1. src/a.txt holds OK\n2. the file ends with a newline" for _, t in reads)
    with_list = [t for _, t in builds if "# The checks agreed before this build" in t]
    plain = [t for _, t in builds if "# The checks agreed before this build" not in t]
    assert len(with_list) == 6 == len(plain) and all("RULES full" in t for _, t in builds)
    # the two builds of a case differ in the list and in nothing else
    assert sorted(t.replace(RS.WITH_CHECKS + AGREED, "") for t in with_list) == sorted(plain)
    assert all(RS.WITH_CHECKS + AGREED + "\n\n# The files now" in t for t in with_list)
    # the reviewer that judges the two builds is told nothing of the list
    reviews = [t for _, t in talk.of("review")]
    assert len(reviews) == 12 and not any("agreed" in t or "holds OK" in t or "charges once" in t for t in reviews)
    lst = x["list"]
    assert (lst["lists"], lst["lines"], lst["added"], lst["from_plan"], lst["tokens"]) == (6, 3.0, 1.0, 0, 1200)
    assert RS.status(w.c, w.P)["modes"] == ["review", "build", "checks"]


def test_the_list_is_written_from_the_plan_file_as_it_was_before_the_work(w, monkeypatch):
    """A game with a plan file per sprint: the list comes from the file at the sprint's first
    commit, whole, not from the short spec of the reviewed commit (with its ticks and notes)."""
    real, show, cases = w.c._reviewed_spec, w.P.ws.show_at, w.c.store.q("SELECT task_id, sha, base FROM replay_cases")
    bases, before = {x["base"] for x in cases}, w.P.ws.is_ancestor
    assert all(before(x["base"], x["sha"]) and x["base"] != x["sha"] for x in cases)     # the commit before the work

    def spec_of(P, tid, sha):
        spec, a, b = real(P, tid, sha)
        spec.data = {**(spec.data or {}), "plan": f"docs/progress/{tid}_PLAN.md"}
        return spec, a, b

    def at(revision, rel):
        if rel.startswith("docs/progress/"):
            if rel.endswith("T3_PLAN.md"):
                return None                                       # T3's plan came with the sprint itself
            return ("## Goal\nA shop.\n\n## Steps\n1. open it\n" + "x" * 70_000) if revision in bases else "TICKED AFTER"
        return show(revision, rel)
    monkeypatch.setattr(w.c, "_reviewed_spec", spec_of)
    monkeypatch.setattr(w.P.ws, "show_at", at)
    talk = Talk(w)
    r = w.run("checks", {}, {})
    lists = [t for _, t in talk.of("list")]
    from_plan = [t for t in lists if t.startswith("# The sprint's plan\n\n## Goal\nA shop.\n\n## Steps\n1. open it\n")]
    assert len(from_plan) == 4 and all(len(t) == len("# The sprint's plan\n\n") + RS.PLAN_MAX for t in from_plan)
    assert len([t for t in lists if t.startswith("# The sprint\n\nWrite src/a.txt.")]) == 2 and not any("TICKED" in t for t in lists)
    assert all(t.startswith(from_plan[0]) or t.startswith("# The sprint\n\n") for _, t in talk.of("read"))
    # the build is told what a sprint is told today, on both sides
    assert all("\n\n# The sprint\n\nWrite src/a.txt." in t for _, t in talk.of("build"))
    assert r["result"]["list"]["from_plan"] == 4 and r["result"]["list"]["lists"] == 6
    assert sorted(x["source"] for x in w.c.store.q("SELECT source FROM replay_lists")) == ["plan"] * 4 + ["spec"] * 2


def test_the_judge_is_asked_only_for_a_known_fault_and_its_share_waits_for_the_labels(w):
    talk = Talk(w, named=lambda text, _t: "charged twice" in text and talk.n())
    seen = []
    talk.n = lambda: seen.append(1) or len(seen) % 2 == 1          # every second list names it
    r = w.run("checks", {}, {"judge": "Judge"})
    judged = talk.of("judge")
    # T1 and T2 had a fault, twice each; the clean T3 has no fault to name
    assert len(judged) == 4 and {p for p, _ in judged} == {"Judge"} and r["new_side"]["judge"] == "Judge"
    assert all(t == "# The checks\n\n" + AGREED + "\n\n# What the review found later\n\n- src/a.txt, line 1: the price of the "
               "sword is charged twice when the shop is opened again" for _, t in judged), judged[0][1]
    lst = r["result"]["list"]
    assert (lst["of"], lst["judged"], lst["lists"], lst["no_judge"]) == (2, 4, 6, 0) and lst["judge_tokens"] == 400
    # nothing of what the judge said before the owner has answered the same question
    assert (lst["labelled"], lst["need"], lst["enough"]) == (0, 4, False) and not {"named", "margin", "agree"} & set(lst)
    assert not {"named", "line", "why", "label"} & {k for x in r["sample"]["next"] for k in x} and r["sample"]["done"] == []
    rows = w.c.store.q("SELECT named, line FROM replay_lists ORDER BY named")
    assert [(r["named"], r["line"]) for r in rows] == [(None, 0)] * 2 + [(0, 0)] * 2 + [(1, 3)] * 2
    # the judge costs nothing of the two sides: their tokens are the calls of the method itself
    assert r["result"]["tokens"] == {"now": 1200, "new": 2400} and r["result"]["each"] == {"now": 200, "new": 400}
    ended = [json.loads(e["detail"]) for e in w.c.store.q("SELECT detail FROM events WHERE kind='replay_ended' ORDER BY id")]
    assert ended and "named" not in ended[-1]["list"]              # nor in the event of its end


def test_the_owner_labels_what_the_judge_was_given_and_sees_its_answer_only_then(w, monkeypatch):
    Talk(w)
    r = w.run("checks", {}, {})
    rid, sm = r["run_id"], r["sample"]
    assert sm["left"] == 4 and len(sm["next"]) == 4 and sm["done"] == []
    first = sm["next"][0]
    assert sorted(first) == ["case_id", "checks", "faults", "n", "task_id"]
    # the same words the judge read
    assert first["checks"] == AGREED.replace("1. ", "").replace("\n2. ", "\n").replace("\n3. ", "\n").split("\n")
    assert first["faults"] == ["src/a.txt, line 1: the price of the sword is charged twice when the shop is opened again"]
    monkeypatch.setattr(RS, "LABELS_MIN", 3)
    for i, (x, label) in enumerate(zip(sm["next"], ("yes", "no", "yes", "yes"))):
        assert "labelled" in RS.set_label(w.c, w.P, rid, x["case_id"], x["n"], label)
        now = RS.status(w.c, w.P)["runs"][0]
        lst = now["result"]["list"]
        assert lst["labelled"] == i + 1 and lst["enough"] is (i + 1 >= 3) and ("named" in lst) is (i + 1 >= 3)
        assert len(now["sample"]["done"]) == i + 1 and now["sample"]["left"] == 3 - i
    lst, done = now["result"]["list"], now["sample"]["done"]
    assert (lst["named"], lst["margin"], lst["agree"]) == (100.0, 50.0, 3)      # the judge said yes four times
    assert sorted(x["label"] for x in done) == ["no", "yes", "yes", "yes"]
    assert all(x["named"] is True and x["line"] == 3 and x["why"] and x["check"] == "the shop closed and opened again "
               "charges once" for x in done)
    # an answer stands: the judge's showed with it
    with pytest.raises(ValueError, match="has your answer already"):
        RS.set_label(w.c, w.P, rid, first["case_id"], first["n"], "no")
    clean = w.c.store.q("SELECT case_id, n FROM replay_lists WHERE named IS NULL")[0]
    for bad in ((rid, clean["case_id"], clean["n"], "yes"), (rid, first["case_id"], first["n"], "maybe"),
                (rid, first["case_id"], first["n"], ""), ("replay-0", first["case_id"], first["n"], "yes"),
                (rid, first["case_id"], "x", "yes")):
        with pytest.raises(ValueError, match="unknown list"):
            RS.set_label(w.c, w.P, *bad)
    with pytest.raises(ValueError, match="unknown list"):          # a list of another project's comparison
        RS.set_label(w.c, SimpleNamespace(id="other"), rid, clean["case_id"], clean["n"], "yes")


def lists_of(w, run_id, rows):
    for case, n, named, label in rows:
        w.c.store.x("INSERT INTO replay_lists (run_id, case_id, n, checks, added, named, line, why, model, tokens, "
                    "judge_tokens, label, source, ts) VALUES (?,?,?,?,0,?,1,'because','',0,0,?,'spec',0)",
                    (run_id, case, n, json.dumps([f"check of {case} {n}", "x" * 400]), named, label))


def test_the_sample_is_the_same_each_time_and_its_order_says_nothing_of_the_judge(w):
    a, b = (x["case_id"] for x in w.c.store.q("SELECT case_id FROM replay_cases WHERE kind='fault' ORDER BY case_id"))
    run = {"run_id": "r", "cases": [a], "state": "done"}
    lists_of(w, "r", [(a, n, int(n < 30), "") for n in range(40)] + [(b, 0, 1, "")])
    got = RS.sample(w.c.store, run)
    assert got == RS.sample(w.c.store, run) and got["left"] == RS.SAMPLE and len(got["next"]) == RS.SHOWN and got["done"] == []
    order = [(x["case_id"], x["n"]) for x in RS._sample_rows(w.c.store, run)]
    assert len(order) == RS.SAMPLE and (b, 0) not in order         # a case that was left out is not asked about
    assert all(x["checks"][1] == "x" * 400 for x in got["next"])   # whole, as the judge had them
    w.c.store.x("UPDATE replay_lists SET named = 1 - named WHERE run_id='r'")
    assert [(x["case_id"], x["n"]) for x in RS._sample_rows(w.c.store, run)] == order
    # a labelled one moves to the done ones, with the judge's answer and the check it named
    w.c.store.x("UPDATE replay_lists SET label='yes' WHERE run_id='r' AND case_id=? AND n=?", order[1])
    got = RS.sample(w.c.store, run)
    assert got["left"] == RS.SAMPLE - 1 and [(x["case_id"], x["n"]) for x in got["next"]] == [order[0], *order[2:5]]
    assert got["done"] == [{"case_id": a, "n": order[1][1], "task_id": got["done"][0]["task_id"], "label": "yes",
                            "named": order[1][1] >= 30, "line": 1, "why": "because", "check": f"check of {a} {order[1][1]}"}]


def test_the_share_of_named_faults_has_a_margin_and_counts_each_case_once(w):
    a, b = (x["case_id"] for x in w.c.store.q("SELECT case_id FROM replay_cases WHERE kind='fault' ORDER BY case_id"))
    run = {"run_id": "r", "cases": [a, b], "state": "done"}
    lists_of(w, "r", [(a, 0, 1, "yes"), (a, 1, 1, "yes"), (b, 0, 0, "yes"), (b, 1, 0, "no")])
    got = RS._lists(w.c.store, run)
    # one case named by both of its lists, one by none: 50 %, and two cases say little
    assert (got["named"], got["margin"], got["of"], got["judged"]) == (50.0, 100.0, 2, 4)
    assert (got["labelled"], got["need"], got["agree"], got["enough"]) == (4, 4, 3, True)
    w.c.store.x("UPDATE replay_lists SET named=1 WHERE run_id='r'")
    got = RS._lists(w.c.store, run)
    assert (got["named"], got["margin"]) == (100.0, 50.0)          # never below one case
    # while it runs nothing is said, whatever is labelled
    assert "named" not in RS._lists(w.c.store, {**run, "state": "running"})


def test_a_failed_call_is_asked_again_without_paying_the_list_twice(w):
    failed = []

    def fail(kind, text):
        if kind == "build" and "agreed before" in text and len(failed) < 1:
            failed.append(1)
            raise ValueError("the model broke off")
    talk = Talk(w, fail=fail)
    r = w.run("checks", {}, {})
    assert r["state"] == "done" and r["result"]["errors"] == {"now": 0, "new": 0}
    assert len(talk.of("list")) == 6 == len(talk.of("read")) and len(talk.of("judge")) == 4
    assert len([1 for _, t in talk.of("build") if "agreed before" in t]) == 7


def test_the_builders_list_is_kept_when_the_reader_fails(w):
    failed = []

    def fail(kind, text):
        if kind == "read" and not failed:
            failed.append(1)
            raise ValueError("the model broke off")
    talk = Talk(w, fail=fail)
    r = w.run("checks", {}, {})
    assert r["state"] == "done" and r["result"]["errors"] == {"now": 0, "new": 0}
    assert len(talk.of("list")) == 6 and len(talk.of("read")) == 7
    assert r["result"]["list"]["tokens"] == 1200                   # the failed call brought no tokens


def test_the_build_is_kept_when_its_review_fails(w):
    failed = []

    def fail(kind, text):
        if kind == "review" and "+good" in text and not failed:
            failed.append(1)
            raise ValueError("the model broke off")
    talk = Talk(w, fail=fail)
    r = w.run("checks", {}, {})
    assert r["state"] == "done" and r["result"]["errors"] == {"now": 0, "new": 0} and failed
    assert len(talk.of("list")) == 6 == len(talk.of("read")) and len(talk.of("judge")) == 4
    assert len(talk.of("build")) == 12 and len(talk.of("review")) == 13


def test_a_judge_that_fails_takes_no_build_with_it(w):
    def fail(kind, text):
        if kind == "judge":
            raise ValueError("the model broke off")
    talk = Talk(w, fail=fail)
    r = w.run("checks", {}, {})
    lst = r["result"]["list"]
    assert r["state"] == "done" and r["result"]["errors"] == {"now": 0, "new": 0} and r["result"]["new"] == 100.0
    assert len(talk.of("judge")) == 4 and len(talk.of("list")) == 6 and len(talk.of("build")) == 12
    assert (lst["judged"], lst["of"], lst["no_judge"], lst["lists"]) == (0, 0, 4, 6) and "sample" not in r
    whys = [x["why"] for x in w.c.store.q("SELECT why FROM replay_lists WHERE why != ''")]
    assert len(whys) == 4 and all(x.startswith("no answer of the judge: ValueError: the model broke off") for x in whys)


def test_a_judge_that_never_answers_stops_the_comparison(w, monkeypatch):
    """A wrong name in the form, or a model that cannot do it: the builds are not paid to the end."""
    monkeypatch.setattr(RS, "STOP_ERRORS", 2)

    def fail(kind, text):
        if kind == "judge":
            raise ValueError("no such persona")
    talk = Talk(w, fail=fail)
    RS.start(w.c, w.P, "checks", {}, {"judge": "Jugde"}, "victor")
    assert w.ticks(lambda: not RS.running(w.c.store, w.P))
    r = RS.status(w.c, w.P)["runs"][0]
    assert r["state"] == "stopped" and r["note"].startswith("the judge Jugde gave no answer 2 times in a row; the last: ValueError")
    assert len(talk.of("build")) < 12 and r["result"]["list"]["no_judge"] >= 2 and r["result"]["errors"] == {"now": 0, "new": 0}
    assert "sample" not in r                                      # nothing to label


def test_a_judge_at_its_limit_is_asked_again_and_nothing_is_paid_twice(w, monkeypatch):
    now, denied = [time.time()], [0]
    monkeypatch.setattr(w.c, "clock", lambda: now[0])

    def fail(kind, text):
        if kind == "judge" and denied[0] < 3:
            denied[0] += 1
            raise FoundryDenied("budget", "budget_denied", "the budget is used", 60)
    talk = Talk(w, fail=fail)
    RS.start(w.c, w.P, "checks", {}, {}, "victor")

    def on():
        now[0] += 1 if w.c._replay_calls else 100
        return not RS.running(w.c.store, w.P)
    assert w.ticks(on, 3000)
    r = RS.status(w.c, w.P)["runs"][0]
    assert r["state"] == "done" and denied[0] == 3 and r["result"]["errors"] == {"now": 0, "new": 0}
    assert len(talk.of("list")) == 6 == len(talk.of("read")) and len(talk.of("judge")) == 7
    assert (r["result"]["list"]["judged"], r["result"]["list"]["no_judge"]) == (4, 0)


def test_a_list_is_kept_and_judged_when_its_build_never_comes(w):
    def fail(kind, text):
        if kind == "build" and "agreed before" in text:
            raise ValueError("the model broke off")
    w.c.__dict__.pop("_replay_mem", None)
    talk = Talk(w, fail=fail)
    RS.start(w.c, w.P, "checks", {}, {}, "victor")
    assert w.ticks(lambda: not RS.running(w.c.store, w.P))
    r = RS.status(w.c, w.P)["runs"][0]
    # six calls of that side in a row failed: it stops, and says what it has
    assert r["state"] == "stopped" and "6 answers with the checks in a row failed" in r["note"]
    assert f"builder {w.builder}, reader {w.reader}" in r["note"] and "the model broke off" in r["note"]
    lst = r["result"]["list"]
    assert 1 <= lst["lists"] <= len(talk.of("read")) and lst["judged"] >= 1 and lst["judged"] == len(
        w.c.store.q("SELECT 1 FROM replay_lists WHERE named IS NOT NULL"))
    assert not w.c.store.q("SELECT 1 FROM replay_results WHERE side='new' AND error = ''")


def test_a_stop_keeps_the_lists_that_are_paid_and_asks_nothing_more(w):
    hold, asked_after = threading.Event(), []

    def fail(kind, text):
        if kind == "build" and "agreed before" in text:
            hold.wait(20)                                         # the build with the list is under way
        if hold.is_set():
            asked_after.append(kind)
    talk = Talk(w, fail=fail)
    RS.start(w.c, w.P, "checks", {}, {}, "victor")
    assert w.ticks(lambda: any("agreed before" in t for _, t in talk.of("build")))
    running = RS.status(w.c, w.P)["runs"][0]
    assert running["state"] == "running" and "sample" not in running and "named" not in running["result"]["list"]
    with pytest.raises(ValueError, match="still going"):
        RS.set_label(w.c, w.P, running["run_id"], "c", 0, "yes")
    assert not w.c.store.q("SELECT 1 FROM replay_lists")           # its list is in no table yet
    RS.stop(w.c, w.P)
    rows = w.c.store.q("SELECT checks, named FROM replay_lists")
    assert len(rows) == 1 and json.loads(rows[0]["checks"])[2] == "the shop closed and opened again charges once"
    r = RS.status(w.c, w.P)["runs"][0]
    assert r["state"] == "stopped" and r["result"]["list"]["lists"] == 1
    time.sleep(0.3)                                               # what else was under way has come home
    hold.set()                                                    # the build's answer comes after the stop
    time.sleep(0.5)
    assert "review" not in asked_after and "judge" not in asked_after and not w.c.__dict__.get("_replay_calls")
    assert not w.c.store.q("SELECT 1 FROM replay_results WHERE side='new'")


def test_the_sample_stays_with_the_comparison_that_ended_while_a_new_one_runs(w):
    Talk(w)
    first = w.run("checks", {}, {})
    assert first["sample"]["left"] == 4
    RS.start(w.c, w.P, "checks", {}, {}, "victor")
    new, old = RS.status(w.c, w.P)["runs"][:2]
    assert new["state"] == "running" and "sample" not in new
    assert old["run_id"] == first["run_id"] and old["sample"] == first["sample"]
    RS.stop(w.c, w.P)
    # a later comparison that ended with no judged list does not take the block away either
    assert "sample" not in RS.status(w.c, w.P)["runs"][0] and RS.status(w.c, w.P)["runs"][1]["sample"] == first["sample"]
    # and one with judged lists has its own block beside it
    third = w.run("checks", {}, {})
    assert len({x["run_id"] for x in RS.status(w.c, w.P)["runs"]}) == 3      # started in the second the other stopped
    runs = RS.status(w.c, w.P)["runs"]
    assert third["sample"]["left"] == 4 and [("sample" in x) for x in runs[:3]] == [True, False, True]
    x = runs[2]["sample"]["next"][0]
    assert "labelled" in RS.set_label(w.c, w.P, first["run_id"], x["case_id"], x["n"], "yes")     # the older one still takes labels
    assert RS.status(w.c, w.P)["runs"][2]["result"]["list"]["labelled"] == 1
    # every one with lists left has its block, however many there are
    for _ in range(3):
        w.run("checks", {}, {})
    runs = RS.status(w.c, w.P)["runs"]
    assert [("sample" in x) for x in runs] == [True, True, True, True, False, True]
    # of those all labelled only the newest three keep theirs
    for x in w.c.store.q("SELECT run_id, case_id, n FROM replay_lists WHERE named IS NOT NULL AND COALESCE(label, '') = ''"):
        RS.set_label(w.c, w.P, x["run_id"], x["case_id"], x["n"], "yes")
    runs = RS.status(w.c, w.P)["runs"]
    assert [("sample" in x) for x in runs] == [True, True, True, False, False, False]
    assert all(x["sample"]["left"] == 0 for x in runs[:3])


@pytest.mark.parametrize("kind,answer,why,asked", [
    ("list", json.dumps({"checks": []}), "holds no check", 24),
    ("list", "I would check that it works.", "holds no check", 24),
    ("list", json.dumps({"checks": [{"id": 1}, 7, None]}), "holds no check", 24),
    ("read", json.dumps({"added": ["x"]}), "reader's answer cannot be read", 24),
])
def test_an_answer_that_cannot_be_read_is_asked_once_more_and_then_an_error(w, monkeypatch, kind, answer, why, asked):
    monkeypatch.setattr(RS, "STOP_ERRORS", 99)
    talk = Talk(w)
    inner = talk.__call__

    def say(persona, messages, chat):
        out = inner(persona, messages, chat)
        return answer if talk.calls[-1][0] == kind else out
    w.say = say
    r = w.run("checks", {}, {})
    errors = [x["error"] for x in w.c.store.q("SELECT error FROM replay_results WHERE side='new' AND error != ''")]
    assert r["state"] == "done" and len(errors) == 6 and all(why in e for e in errors)
    assert r["result"]["errors"] == {"now": 0, "new": 6}
    # each of the six answers was tried twice, and each try asked twice; the builder's list was paid once
    assert len(talk.of(kind)) == asked and len(talk.of("list")) == (24 if kind == "list" else 6)
    assert not w.c.store.q("SELECT 1 FROM replay_lists WHERE named IS NOT NULL") and not talk.of("judge")
    assert not [t for _, t in talk.of("build") if "agreed before" in t]


def test_a_judge_whose_answer_cannot_be_read_is_asked_once_more_and_then_left(w):
    talk = Talk(w)
    inner = talk.__call__

    def say(persona, messages, chat):
        out = inner(persona, messages, chat)
        return json.dumps({"named": "yes", "line": 1, "why": ""}) if talk.calls[-1][0] == "judge" else out
    w.say = say
    r = w.run("checks", {}, {})
    assert r["state"] == "done" and r["result"]["errors"] == {"now": 0, "new": 0} and len(talk.of("judge")) == 8
    assert (r["result"]["list"]["judged"], r["result"]["list"]["no_judge"]) == (0, 4)
    # what the two asks of each list cost is counted, though nothing came of them
    assert r["result"]["list"]["judge_tokens"] == 800 and not w.c.store.q("SELECT 1 FROM replay_lists WHERE named IS NOT NULL")


def test_a_check_is_a_line_of_text_and_nothing_else():
    assert RS._lines([{"check": " a  b "}, {"x": 1}, 5, None, True, "c", " A b ", {"text": "d"}, ""], 10) == ["a b", "c", "d"]
    assert RS._lines("a", 10) == [] and RS._lines(["x" * 900], 10) == ["x" * RS.CHECK_CHARS]
    assert RS._lines([str(i) for i in range(50)], RS.CHECKS_MOST) == [str(i) for i in range(30)]
    assert RS.fault_lines([{"file": "a.lua", "line": 0, "text": "t" * 900}] * 9) == ["a.lua: " + "t" * 900] * 5


def test_an_empty_answer_of_the_reader_is_a_good_one_and_a_wrong_line_is_no_line(w):
    talk = Talk(w, reader=())
    inner = talk.__call__

    def say(persona, messages, chat):
        out = inner(persona, messages, chat)
        return json.dumps({"named": True, "line": 9, "why": "w" * 900}) if talk.calls[-1][0] == "judge" else out
    w.say = say
    r = w.run("checks", {}, {})
    assert r["state"] == "done" and (r["result"]["list"]["lines"], r["result"]["list"]["added"]) == (2.0, 0.0)
    rows = w.c.store.q("SELECT line, why FROM replay_lists WHERE named=1")
    assert len(rows) == 4 and all(x["line"] == 0 and len(x["why"]) == 600 for x in rows)


def test_who_reads_or_judges_the_checks_never_wrote_them_and_the_rules_must_exist(w, monkeypatch):
    with pytest.raises(ValueError, match="would read its own checks"):
        RS.start(w.c, w.P, "checks", {"persona": w.reader}, {}, "victor")
    with pytest.raises(ValueError, match="would judge its own checks"):
        RS.start(w.c, w.P, "checks", {}, {"judge": w.builder}, "victor")
    monkeypatch.setattr(w.P.adapter, "rule_texts", lambda which: "", raising=False)
    with pytest.raises(ValueError, match="no 'full' rules"):
        RS.start(w.c, w.P, "checks", {}, {}, "victor")
    assert not RS.running(w.c.store, w.P)


def test_a_case_too_big_for_one_answer_costs_nothing(w, monkeypatch):
    monkeypatch.setattr(RS, "SOURCE_MAX", 1)
    talk = Talk(w)
    r = w.run("checks", {}, {})
    assert r["state"] == "stopped" and "cases can be built in one answer; 3 are needed" in r["note"]
    assert not talk.of("list") and not talk.of("judge") and not w.c.store.q("SELECT 1 FROM replay_lists")
    assert r["result"]["errors"] == {"now": 0, "new": 0}


@pytest.mark.parametrize("mode", ["checks", "build"])
def test_a_case_whose_stored_start_is_not_before_its_work_is_left_out_and_costs_nothing(w, monkeypatch, mode):
    """A track that was rebased and opened again: at its stored start stand the finished sprint's
    files and its plan."""
    monkeypatch.setattr(RS, "MIN_CASES", 2)
    cases = w.c.store.q("SELECT case_id, task_id, sha FROM replay_cases")
    t2 = {x["sha"] for x in cases if x["task_id"] == "T2"}
    before = w.P.ws.is_ancestor
    monkeypatch.setattr(w.P.ws, "is_ancestor", lambda a, b: b not in t2 and before(a, b))
    talk = Talk(w)
    seen = w.c.store.q("SELECT COALESCE(MAX(id), 0) AS n FROM events")[0]["n"]      # the world is one for all tests
    r = w.run(mode, {}, {} if mode == "checks" else {"rules": "short"})
    assert r["state"] == "done" and r["cases"] == len(cases) - len(t2) and r["result"]["errors"] == {"now": 0, "new": 0}
    assert len(talk.of("build")) == 4 * (len(cases) - len(t2))
    assert len(talk.of("list")) == (2 * (len(cases) - len(t2)) if mode == "checks" else 0)
    out = [json.loads(e["detail"]) for e in w.c.store.q(
        "SELECT detail FROM events WHERE kind='replay_case_left_out' AND id > ?", (seen,))]
    assert len(out) == len(t2) and all(x["why"] == "its stored start is not a commit before its work" for x in out)


def test_the_judges_failures_count_in_a_row_and_a_list_without_a_fault_is_none(w):
    """Six in a row stop a comparison, not six in all."""
    mem, n = {}, iter(range(99))
    keep = lambda got: RS._keep_list(w.c, ("", "", "replay-x", "c", "new", next(n)), {"checks": ["a"], **got}, mem)   # noqa: E731
    keep({"no_judge": "ValueError: broke off"})
    keep({"no_judge": "ValueError: broke off again"})
    assert (mem["no_judge"], mem["judge_last"]) == (2, "ValueError: broke off again")
    keep({})                                                      # a case without a fault: nobody was asked
    assert mem["no_judge"] == 2
    keep({"named": False, "why": "none of them"})
    assert mem["no_judge"] == 0
    keep({"no_judge": "ValueError: broke off"})
    assert mem["no_judge"] == 1
    w.c.store.x("DELETE FROM replay_lists WHERE run_id='replay-x'")


def test_a_comparison_whose_answers_are_all_in_is_done_whatever_the_last_ones_were(w, monkeypatch):
    monkeypatch.setattr(RS, "STOP_ERRORS", 12)                    # reached with the very last call

    def fail(kind, text):
        if kind == "build" and "agreed before" in text:
            raise ValueError("the model broke off")
    w.c.__dict__.pop("_replay_mem", None)
    Talk(w, fail=fail)
    r = w.run("checks", {}, {})
    assert r["state"] == "done" and r["note"] == "" and r["result"]["errors"] == {"now": 0, "new": 6}


def test_two_comparisons_started_in_one_second_have_their_own_names(w, monkeypatch):
    monkeypatch.setattr(w.c, "clock", lambda: 1_800_000_000.0)
    Talk(w)
    RS.start(w.c, w.P, "checks", {}, {}, "victor")
    RS.stop(w.c, w.P)
    RS.start(w.c, w.P, "checks", {}, {}, "victor")
    RS.stop(w.c, w.P)
    assert [x["run_id"] for x in w.c.store.q("SELECT run_id FROM replay_runs ORDER BY run_id")] == [
        "replay-1800000000", "replay-1800000000b"]


def test_the_builds_read_the_plan_as_a_sprint_is_told_today(w, monkeypatch):
    seen = []
    real = w.c._reviewed_spec
    monkeypatch.setattr(w.c, "_reviewed_spec", lambda P, tid, sha: (
        seen.append(plan_reading.before("state", "game", "T1")), real(P, tid, sha))[1])
    monkeypatch.setattr(plan_reading, "_path", lambda state_dir: str(listed))
    listed = w.c.state_dir and __import__("pathlib").Path(w.c.state_dir) / "listed.json"
    listed.write_text(json.dumps({"sprints": {"game": ["T1"]}}), encoding="utf-8")
    assert plan_reading.before("state", "game", "T1")              # a sprint that started before
    Talk(w)
    w.run("checks", {}, {})
    assert seen and not any(seen) and plan_reading.before("state", "game", "T1")
    with plan_reading.as_today():
        with plan_reading.as_today():
            assert not plan_reading.before("state", "game", "T1")
        assert not plan_reading.before("state", "game", "T1")
        # only for the one who asked: a sprint's own session in another thread reads as it started
        other = []
        t = threading.Thread(target=lambda: other.append(plan_reading.before("state", "game", "T1")))
        t.start()
        t.join()
        assert other == [True]
    assert plan_reading.before("state", "game", "T1")


def test_the_page_starts_it_and_labels_through_the_control_actions(w):
    Talk(w)
    sent = []
    k = object.__new__(next(v for v in vars(control).values() if isinstance(v, type) and hasattr(v, "_replay_action")))
    k.c, k._report = w.c, lambda a, status, detail="", **kw: sent.append((status, detail))
    act = lambda **p: k._replay_action({"project_id": "game", "payload": p}, "victor")     # noqa: E731
    act(op="start", mode="checks", now={"persona": "", "rules": "full"}, new={"persona": "", "rules": "full", "judge": "Judge"})
    assert sent[-1][0] == "applied" and "3 cases, 2 times" in sent[-1][1]
    assert w.ticks(lambda: not RS.running(w.c.store, w.P))
    r = RS.status(w.c, w.P)["runs"][0]
    assert r["mode"] == "checks" and r["new_side"]["judge"] == "Judge" and r["state"] == "done"
    x = r["sample"]["next"][0]
    act(op="label", run_id=r["run_id"], case_id=x["case_id"], n=x["n"], label="no")
    assert sent[-1] == ("applied", "labelled: a check would not have failed")
    assert RS.status(w.c, w.P)["runs"][0]["result"]["list"]["labelled"] == 1
    act(op="label", run_id=r["run_id"], case_id=x["case_id"], n=x["n"], label="yes")
    assert sent[-1][0] == "rejected" and "has your answer already" in sent[-1][1]
    act(op="label", run_id=r["run_id"], case_id=x["case_id"], n=x["n"], label="perhaps")
    act(op="label", run_id="other", case_id=x["case_id"], n=x["n"], label="yes")
    assert [s for s, _ in sent[-2:]] == ["rejected"] * 2 and "unknown list" in sent[-1][1]
    act(op="start", mode="checks", now={"persona": "", "rules": "full"}, new={"persona": "", "rules": "full", "judge": w.builder})
    assert sent[-1][0] == "rejected" and "would judge its own checks" in sent[-1][1]


def test_the_old_questions_are_as_they_were(w):
    talk = Talk(w, good=lambda with_checks: True)
    r = w.run("build", {}, {"rules": "short"})
    assert r["state"] == "done" and "list" not in r["result"] and "sample" not in r
    assert not talk.of("list") and not talk.of("judge") and not w.c.store.q("SELECT 1 FROM replay_lists")
    assert not any("agreed before" in t for _, t in talk.of("build"))
    assert r["new_side"] == {"persona": w.builder, "rules": "short"}
    # the prompt of a build, word for word as before
    texts = sorted({t.split("\n\n# The files now")[0] for _, t in talk.of("build")})
    assert texts == [f"# Rules\n\nRULES {k}\n\n# The sprint\n\nWrite src/a.txt.\n\nFiles it may change: src/**"
                     for k in ("full", "short")]
