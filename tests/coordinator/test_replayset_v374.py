"""[automation] replay_set: past reviews with a known fault, asked again to compare two personas or
two sets of rules. Real git, the coordinator with its fakes."""
import json
import time
import zlib

import pytest

from foundry_coordinator import control
from foundry_coordinator import quality as Q
from foundry_coordinator import replayset as RS
from foundry_coordinator import states as S
from foundry_coordinator.adapters.foundry import FoundryDenied, FoundryError
from foundry_coordinator.automation import set_live
from tests.coordinator.helpers import (FakeFoundry, coordinator, make_repo, review_json, run_until,
                                       write_profile)

FAULT = {"severity": "major", "kind": "product", "file": "src/a.txt", "line": 1,
         "message": "the price of the sword is charged twice when the shop is opened again"}
OTHER = {**FAULT, "file": "src/b.txt", "message": "nobody can read this module's name"}


def script(ctx):
    script.n += 1
    return {"writes": {"src/a.txt": f"OK {script.n}\n"}, "commit": f"{ctx['task_id']}: work {script.n}",
            "final": '```coordinator-report\n{"status": "DONE", "summary": "did it"}\n```'}


class World:
    """Three finished sprints: T1 and T2 had a fault that was then changed, T3 none."""
    def __init__(self, tmp_path):
        script.n = 0
        tasks = [{"id": t, "title": t, "spec": "Write src/a.txt.", "scope": ["src/**"]} for t in ("T1", "T2", "T3")]
        root, _ = make_repo(tmp_path, "game", tasks)
        pf = write_profile(tmp_path, "game", root, extra="[automation]\nreplay_set = true\nreplay_runs = 2\n")
        seen: dict = {}

        def reply(packet):
            t = json.loads(review_json(packet))["sprint_id"]
            seen[t] = seen.get(t, 0) + 1
            return review_json(packet, "CHANGES_REQUIRED", [FAULT]) if t != "T3" and seen[t] == 1 else review_json(packet)
        self.f = FakeFoundry(reply)
        chat, self.asked, self.say = self.f.chat, [], None

        def spy(persona, messages, **kw):
            if self.say is None:
                return chat(persona, messages, **kw)
            self.asked.append((persona, messages, kw))
            return self.say(persona, messages, chat), {"served_model": f"m-{persona}", "usage": {"total_tokens": 100}}
        self.f.chat = spy
        self.c = c = coordinator(tmp_path, [pf], {"game": script}, {"game": self.f})
        self.P = c.projects["game"]
        for t in ("T1", "T2", "T3"):
            c.approve("game", t, [], "victor")
        assert run_until(c, lambda: all(c.store.task("game", t)["state"] == S.COMPLETE for t in ("T1", "T2", "T3")), 120), [
            (t, c.store.task("game", t)["state"], c.store.task("game", t).get("reason")) for t in ("T1", "T2", "T3")]

    def ticks(self, until, n=400):
        for _ in range(n):
            RS.tick(self.c, self.P)
            if until():
                return True
            time.sleep(0.01)
        return False

    def cases(self):
        return {r["task_id"]: r for r in RS.status(self.c, self.P)["cases"]}

    def collected(self):
        RS.collect(self.c, self.P)
        assert self.ticks(lambda: not RS.status(self.c, self.P)["collecting"])
        return self.cases()

    def run(self, mode, now, new):
        RS.start(self.c, self.P, mode, now, new, "victor")
        assert self.ticks(lambda: not RS.running(self.c.store, self.P))
        return RS.status(self.c, self.P)["runs"][0]


@pytest.fixture(scope="module")
def made(tmp_path_factory):
    return World(tmp_path_factory.mktemp("rs"))


@pytest.fixture
def w(made, monkeypatch):
    """The three finished sprints are made once; what a test adds to them goes with it."""
    monkeypatch.setattr(RS, "MIN_CASES", 3)
    c, made.asked, made.say = made.c, [], None
    RS.migrate(c.store)
    for table in ("replay_cases", "replay_runs", "replay_results"):
        c.store.x(f"DELETE FROM {table}")
    c.store.set_meta("replay_todo:game", "{}")
    for k in ("_replay_calls", "_replay_mem", "_replay_seen", "_replay_on"):
        c.__dict__.pop(k, None)
    set_live(made.P, "replay_set", True)
    return made


def test_the_cases_are_past_faults_that_were_changed_and_clean_sprints(w, monkeypatch):
    monkeypatch.setattr(w.c, "_memory_review_note", lambda P, spec: "LESSON: the sword was charged twice")
    got = w.collected()
    packets = [zlib.decompress(r["packet"]).decode() for r in w.c.store.q("SELECT packet FROM replay_cases")]
    assert len(packets) == 3 and not any("LESSON" in p for p in packets)     # it may name the very fault
    assert {t: r["kind"] for t, r in got.items()} == {"T1": "fault", "T2": "fault", "T3": "clean"}
    assert "charged twice" in got["T1"]["faults"][0] and got["T3"]["faults"] == []
    first = w.c.store.reviews("game", "T1")[0]
    assert got["T1"]["sha"] == first["reviewed_sha"] != w.c.store.reviews("game", "T1")[-1]["reviewed_sha"]
    # nothing was asked, nothing is left open, and the sprints are as they were
    assert not w.c.__dict__.get("_replay_calls") and w.c.store.task("game", "T1")["state"] == S.COMPLETE
    assert len(w.c.store.reviews("game", "T1")) == 2
    RS.collect(w.c, w.P)
    assert not RS._todo(w.c.store, w.P)["todo"]                      # a sprint is taken once


def test_a_fault_nobody_changed_or_that_came_back_is_no_case(w, monkeypatch):
    store, revs = w.c.store, w.c.store.reviews
    monkeypatch.setattr(w.P.ws, "changed_files", lambda a, b: ["docs/x.md"])
    assert set(w.collected()) == {"T3"} and RS.status(w.c, w.P)["left_out"] == 2

    def again(pid, tid):
        out = revs(pid, tid)
        if tid == "T1":
            out[-1] = {**out[-1], "result": {**out[-1]["result"], "findings": [FAULT]}}
        return out
    monkeypatch.setattr(store, "reviews", again)
    assert [x["task"] for x in RS.candidates(store, w.P, 30) if x["kind"] == "fault"] == ["T2"]


def test_two_reviewers_get_the_same_packets_and_the_better_one_shows(w):
    w.collected()

    def say(persona, messages, _chat):
        text = messages[-1]["content"]
        t = json.loads(review_json(text))["sprint_id"]
        if t == "T3":
            return review_json(text)
        return review_json(text, "CHANGES_REQUIRED", [FAULT if persona == "Good" else OTHER])
    w.say = say
    r = w.run("review", {"persona": "Weak"}, {"persona": "Good"})
    x = r["result"]
    assert r["state"] == "done" and x["answers"] == [12, 12] and x["says"] in ("better", "no difference shown")
    assert x["fault"] == {"of": 2, "now": 0.0, "new": 100.0, "diff": 100.0, "margin": 50.0}
    assert x["clean"]["now"] == x["clean"]["new"] == 100.0 and x["errors"] == {"now": 0, "new": 0}
    assert x["models"] == {"now": ["m-Weak"], "new": ["m-Good"]} and x["tokens"] == {"now": 600, "new": 600}
    by: dict = {}
    for persona, messages, _ in w.asked:
        by.setdefault(persona, []).append(json.dumps(messages))
    assert sorted(by["Weak"]) == sorted(by["Good"]) and len(by["Good"]) == 6
    assert len(w.c.store.reviews("game", "T1")) == 2                  # no review of the sprint itself
    assert not [e for e in w.c.store.q("SELECT * FROM transitions WHERE from_state=?", (S.COMPLETE,))]


def test_a_failing_persona_stops_it_and_a_limit_only_waits(w, monkeypatch):
    w.collected()

    def denied(*_a):
        raise FoundryDenied("budget", "budget_denied", "the budget is used", 900)
    w.say = denied
    RS.start(w.c, w.P, "review", {}, {"persona": "New"}, "victor")
    assert w.ticks(lambda: len(w.asked) >= 1 and not w.c.__dict__["_replay_calls"])
    n = len(w.asked)
    assert n <= RS.AT_ONCE
    for _ in range(20):
        RS.tick(w.c, w.P)
    assert (len(w.asked), w.c.store.q("SELECT * FROM replay_results")) == (n, [])          # nothing is lost
    with pytest.raises(ValueError, match="runs already"):
        RS.start(w.c, w.P, "review", {}, {"persona": "New"}, "victor")
    assert "it waits" in RS.status(w.c, w.P)["runs"][0]["note"]
    RS.stop(w.c, w.P)

    def broken(*_a):
        raise RuntimeError("no such persona")
    w.say = broken
    monkeypatch.setattr(w.c, "clock", lambda: time.time() + 60)
    r = w.run("review", {}, {"persona": "Gone"})
    assert r["state"] == "stopped" and "no such persona" in r["note"] and r["result"]["says"] == "too few cases"
    assert not w.c.__dict__["_replay_calls"]


def test_one_side_that_always_fails_ends_it(w):
    w.collected()

    def say(persona, messages, _chat):
        if persona == "Gone":
            raise RuntimeError("no such persona")
        return review_json(messages[-1]["content"])
    w.say = say
    r = w.run("review", {}, {"persona": "Gone"})
    assert r["state"] == "stopped" and "of Gone (new) in a row failed" in r["note"]
    assert r["result"]["answers"][0] < r["result"]["answers"][1]


def test_a_router_that_is_away_a_while_ends_nothing(w, monkeypatch):
    w.collected()
    now = [time.time()]
    monkeypatch.setattr(w.c, "clock", lambda: now[0])

    def away(*_a):
        raise FoundryError("POST /v1/chat/completions: ConnectionRefusedError: refused")
    w.say = away
    RS.start(w.c, w.P, "review", {}, {"persona": "New"}, "victor")
    for _ in range(9):
        now[0] += RS.OUT_S + 1
        n = len(w.asked)
        assert w.ticks(lambda: len(w.asked) > n and not w.c._replay_calls)      # noqa: B023
    assert "it waits" in RS.status(w.c, w.P)["runs"][0]["note"]
    w.say = lambda p, m, _c: review_json(m[-1]["content"])
    now[0] += RS.OUT_S + 1
    assert w.ticks(lambda: not RS.running(w.c.store, w.P))
    r = RS.status(w.c, w.P)["runs"][0]
    assert r["state"] == "done" and r["note"] == "" and r["result"]["errors"] == {"now": 0, "new": 0}


def test_a_router_that_is_away_at_the_binding_ends_nothing(w, monkeypatch):
    w.collected()
    now = [time.time()]
    monkeypatch.setattr(w.c, "clock", lambda: now[0])
    bind, tried = w.P.foundry.bind, []

    def away(*_a, **_k):
        tried.append(1)
        raise FoundryError("POST /v1/foundry/bind: TimeoutError: timed out")
    monkeypatch.setattr(w.P.foundry, "bind", away)
    RS.start(w.c, w.P, "review", {}, {"persona": "New"}, "victor")
    for n in range(12):
        now[0] += RS.OUT_S + 1
        assert w.ticks(lambda: len(tried) > n)                                  # noqa: B023
    r = RS.status(w.c, w.P)["runs"][0]
    assert r["state"] == "running" and "it waits" in r["note"]
    assert not w.c.store.q("SELECT * FROM replay_results")
    monkeypatch.setattr(w.P.foundry, "bind", bind)
    now[0] += RS.OUT_S + 1
    assert w.ticks(lambda: not RS.running(w.c.store, w.P))
    assert RS.status(w.c, w.P)["runs"][0]["state"] == "done"


def test_a_restart_with_the_switch_off_ends_what_ran(w):
    w.collected()
    RS.start(w.c, w.P, "review", {}, {"persona": "New"}, "victor")
    set_live(w.P, "replay_set", False)
    w.c.__dict__.pop("_replay_on", None)
    RS.tick(w.c, w.P)
    assert not RS.running(w.c.store, w.P) and not w.asked


def test_nothing_is_collected_while_paused_and_clean_ones_are_replaced(w, monkeypatch):
    w.c.store.x("UPDATE projects SET paused=1 WHERE project_id='game'")
    try:
        RS.collect(w.c, w.P)
        for _ in range(9):
            RS.tick(w.c, w.P)
        st = RS.status(w.c, w.P)
        assert (st["collecting"], st["left_out"], st["cases"]) == (3, 0, [])
    finally:
        w.c.store.x("UPDATE projects SET paused=0 WHERE project_id='game'")
    assert [x["task"] for x in RS.candidates(w.c.store, w.P, 3, {"T3": 1, "T1": 1})] == ["T2"]


def test_a_finished_build_is_not_paid_twice_and_a_big_sprint_is_left_out(w, monkeypatch):
    w.collected()
    monkeypatch.setattr(w.P.adapter, "rule_texts", lambda which: f"RULES {which}", raising=False)
    now, built, denied = [time.time()], [], [0]
    monkeypatch.setattr(w.c, "clock", lambda: now[0])

    def say(persona, messages, _chat):
        text = messages[-1]["content"]
        if "RULES" in text:
            built.append(text)
            return json.dumps({"files": [{"path": "src/a.txt", "content": "OK\nnew"}]})
        if denied[0] < 4:
            denied[0] += 1
            raise FoundryDenied("budget", "budget_denied", "the budget is used", 60)
        return review_json(text)
    w.say = say
    RS.start(w.c, w.P, "build", {}, {"rules": "short"}, "victor")

    def on():
        now[0] += 1 if w.c._replay_calls else 100
        return not RS.running(w.c.store, w.P)
    assert w.ticks(on, 3000)
    r = RS.status(w.c, w.P)["runs"][0]
    assert r["state"] == "done" and denied[0] == 4 and len(built) == 12 == r["result"]["answers"][0]
    # too big for one answer: no call, no error, both sides
    monkeypatch.setattr(RS, "SOURCE_MAX", 1)
    built.clear()
    now[0] += 100
    r = w.run("build", {}, {"rules": "short"})
    # T1's file did not exist yet; the others are left out, and what is left is too little to go on
    assert r["state"] == "stopped" and "cases can be built in one answer; 3 are needed" in r["note"]
    assert len(built) <= 2 and r["result"]["errors"] == {"now": 0, "new": 0}
    monkeypatch.setattr(RS, "MIN_CASES", 1)
    built.clear()
    now[0] += 100
    r = w.run("build", {}, {"rules": "short"})
    assert r["state"] == "done" and len(built) == 4 and r["cases"] == 1 and r["result"]["errors"] == {"now": 0, "new": 0}


def test_what_cannot_be_compared_is_refused_and_off_stops_it(w):
    with pytest.raises(ValueError, match="has 0 cases"):
        RS.start(w.c, w.P, "review", {}, {"persona": "New"}, "victor")
    w.collected()
    for mode, now, new, why in (("review", {}, {}, "the same"), ("guess", {}, {"persona": "N"}, "mode is one"),
                                ("build", {}, {"rules": "short"}, "no 'full' rules")):
        with pytest.raises(ValueError, match=why):
            RS.start(w.c, w.P, mode, now, new, "victor")
    cid = w.cases()["T2"]["case_id"]
    RS.set_case(w.c, w.P, cid, "off")
    with pytest.raises(ValueError, match="has 2 cases"):
        RS.start(w.c, w.P, "review", {}, {"persona": "New"}, "victor")
    with pytest.raises(ValueError, match="unknown case"):
        RS.set_case(w.c, w.P, "nope", "on")
    RS.set_case(w.c, w.P, cid, "on")
    w.say = lambda p, m, _c: time.sleep(0.3) or review_json(m[-1]["content"])
    RS.start(w.c, w.P, "review", {}, {"persona": "New"}, "victor")
    RS.tick(w.c, w.P)
    assert w.c._replay_calls
    set_live(w.P, "replay_set", False)
    RS.tick(w.c, w.P)
    assert not w.c._replay_calls and RS.status(w.c, w.P) == {"on": False}
    set_live(w.P, "replay_set", True)
    assert RS.status(w.c, w.P)["runs"][0]["note"] == "the replay set was switched off"


def test_a_build_with_other_rules_is_judged_by_the_reviewer(w, monkeypatch):
    w.collected()
    monkeypatch.setattr(w.P.adapter, "rule_texts", lambda which: f"RULES {which}", raising=False)
    built = []

    def say(persona, messages, _chat):
        text = messages[-1]["content"]
        if "RULES" in text:
            built.append((persona, text))
            return json.dumps({"files": [{"path": "src/a.txt", "content": "OK\n" + ("bad" if "RULES full" in text else "good")}]})
        return review_json(text, "CHANGES_REQUIRED", [FAULT]) if "+bad" in text else review_json(text)
    w.say = say
    r = w.run("build", {}, {"rules": "short"})
    x = r["result"]
    assert (x["now"], x["new"], x["says"]) == (0.0, 100.0, "better") and r["grader"] == w.P.profile.persona("reviewer")
    assert {p for p, _ in built} == {w.P.profile.persona("implementer")} and len(built) == 12
    assert "Write src/a.txt." in built[0][1] and "## src/a.txt" in built[0][1]
    assert x["tokens"]["now"] == 1200                                 # the build and its review


@pytest.mark.parametrize("mode,kind,verdict,found,want", [
    ("review", "fault", "CHANGES_REQUIRED", [FAULT], True),
    ("review", "fault", "CHANGES_REQUIRED", [OTHER], False),
    ("review", "fault", "CHANGES_REQUIRED", [{**FAULT, "file": "SRC/A.txt", "message": "x"}], True),   # its place
    ("review", "fault", "CHANGES_REQUIRED", [{**FAULT, "line": 90}], True),                             # its words
    ("review", "fault", "CHANGES_REQUIRED", [{**FAULT, "line": 90, "message": "x"}], False),            # only its file
    ("review", "fault", "APPROVED", [], False),
    ("review", "fault", "CHANGES_REQUIRED", [{**FAULT, "severity": "minor"}], False),
    ("review", "clean", "APPROVED", [], True), ("review", "clean", "CHANGES_REQUIRED", [OTHER], False),
    ("build", "fault", "CHANGES_REQUIRED", [{**FAULT, "file": "docs/a.md"}], True),
    ("build", "fault", "CHANGES_REQUIRED", [OTHER], False),
    ("build", "fault", "CHANGES_REQUIRED", [{**FAULT, "file": ""}], False),
    ("build", "fault", "CHANGES_REQUIRED", [{**FAULT, "file": "", "kind": "evidence"}], True),
])
def test_an_answer_is_judged_by_rule(mode, kind, verdict, found, want):
    assert RS.judge(mode, kind, [{"file": "src/a.txt", "line": 5, "text": FAULT["message"]}], {
        "verdict": verdict, "findings": found}) is want


def test_a_small_difference_says_nothing(w):
    RS.migrate(w.c.store)
    run = {"run_id": "r", "mode": "review", "cases": ["c"] * 20, "times": 1}
    for i in range(20):
        w.c.store.x("INSERT INTO replay_cases (case_id, project_id, kind) VALUES (?,?,?)", (f"c{i}", "game", "fault"))
        for side, good in (("now", i < 10), ("new", i < 11)):
            w.c.store.x("INSERT INTO replay_results (run_id, case_id, side, n, good, model, tokens, error) VALUES "
                        "('r',?,?,0,?,'',0,'')", (f"c{i}", side, int(good)))
    x = RS.result(w.c.store, run)
    assert (x["diff"], x["says"]) == (5.0, "no difference shown") and x["margin"] >= 5
    w.c.store.x("UPDATE replay_results SET good=1 WHERE side='new'")
    assert RS.result(w.c.store, run)["says"] == "better"


def test_another_model_without_a_comparison_is_said_once(w, monkeypatch):
    w.collected()
    from foundry_coordinator import modelwatch
    models = ["a"]
    monkeypatch.setattr(modelwatch, "persona_routes", lambda c, P, who: [{"backend": "b", "model": models[0]}])
    said = lambda: [json.loads(r["detail"]) for r in w.c.store.q(    # noqa: E731
        "SELECT detail FROM events WHERE kind='operator_notice'") if "replay_not_run" in r["detail"]]
    for m, want in (("a", 0), ("x", 1), ("x", 1)):
        models[0] = m
        w.c.__dict__["_replay_seen"] = {}
        RS._notice(w.c, w.P)
        assert len(said()) == want
    assert "b/a became" in said()[0]["text"].replace("> ", "") or "b/a" in said()[0]["text"]


def test_the_page_starts_and_stops_it_through_the_control_actions(w):
    sent = []
    k = object.__new__(control.ControlPlane) if hasattr(control, "ControlPlane") else None
    if k is None:
        k = object.__new__(next(v for v in vars(control).values() if isinstance(v, type) and hasattr(v, "_replay_action")))
    k.c, k._report = w.c, lambda a, status, detail="", **kw: sent.append((status, detail))
    act = lambda **p: k._replay_action({"project_id": "game", "payload": p}, "victor")     # noqa: E731
    act(op="collect")
    assert sent[-1][0] == "applied" and "3 past sprint(s)" in sent[-1][1]
    assert w.ticks(lambda: not RS.status(w.c, w.P)["collecting"])
    act(op="start", mode="review", now={}, new={"persona": "New"})
    assert sent[-1][0] == "applied" and "3 cases, 2 times" in sent[-1][1]
    act(op="stop")
    assert sent[-1][0] == "applied" and "is stopped" in sent[-1][1]
    act(op="stop")
    act(op="drop")
    k._replay_action({"project_id": "nope", "payload": {}}, "victor")
    assert [s for s, _ in sent[-3:]] == ["rejected"] * 3
    set_live(w.P, "replay_set", False)
    act(op="collect")
    assert sent[-1][0] == "rejected" and "off for this project" in sent[-1][1]
    assert Q.status(w.c)["game"]["replay"] == {"on": False}
