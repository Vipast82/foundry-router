"""[automation] progress_limits: a sprint goes on while it moves, asks the owner when it does not or
at the ceiling, and is told to change its approach when the same gate row is red twice."""

from __future__ import annotations

import json
import os

import pytest

from foundry_coordinator import budget_policy, infra, progress_limits as PL, quality as Q
from foundry_coordinator import states as S
from foundry_coordinator.obligations import DecisionRefused
from tests.coordinator.test_budget_policy import events, game, notices, room, task, tick_step, use


def on(tmp_path, top=60, **limits):
    c, P, clk = game(tmp_path, **limits)
    P.profile.automation.update(progress_limits=True, progress_ceiling_sessions=top)
    return c, P, clk


def push(P, rel, subject):
    p = os.path.join(P.ws.path, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "a", encoding="utf-8") as f:
        f.write("x\n")
    P.ws.run("add", "-A")
    P.ws.run("commit", "-q", "-m", subject)


def src(P):
    return next(x for x in P.adapter.describe("T1").scope if x.startswith("src/")).replace(
        "**", "new.lua").replace("*", "new.lua")


def commit(c, P, n, files=1):
    """A session of the sprint that committed (what _lc_session_ended records)."""
    was = P.ws.head()
    push(P, src(P) if files else "docs/notes.md", f"T1: work {n}")
    c.recovery.mark_session(P, task(c), f"ses_c{n}", prev_head=was, head=P.ws.head(), work_files=files)


def gate(c, *red, ok=(), stale=(), head="a" * 40, **kw):
    return PL.note_gate(c, c.projects["game"], "T1", head, {**kw, "rows": {
        **{r: {"verdict": "FAIL", "fresh": True} for r in red}, **{r: {"verdict": "PASS", "fresh": True} for r in ok},
        **{r: {"verdict": "PASS", "fresh": False} for r in stale}}})


def review(c, n, *asked):
    c.store.x("INSERT INTO reviews (review_id, project_id, task_id, role, reviewed_sha, verdict, valid, "
              "result, ts) VALUES (?,?,?,?,?,?,1,?,?)",
              (f"rev{n}", "game", "T1", "reviewer", f"{n:040d}",
               "CHANGES_REQUIRED" if asked else "APPROVED", json.dumps({"findings": [
                   {"severity": "major", "file": "src/a.lua", "message": m} for m in asked]}), 100.0 + n))


def built(c, n, start=0):
    for i in range(start, start + n):
        c.store.add_session(f"ses_b{i}", "game", "T1", "run", "implementer", "BUILD", 1, "fake", "P")


def question(c):
    return [d for d in c.obligations.active_decisions("game", "T1") if d["kind"] == PL.KIND]


def answer(c, d, option, text=""):
    return c.decision_answer("game", "T1", d["decision_id"], text, option=option, actor="victor",
                             channel="control")


def test_each_kind_of_progress_counts_and_paper_does_not(tmp_path):
    c, P, _ = on(tmp_path)
    assert PL.gains(c, P, "T1", 0) == []
    commit(c, P, 1, files=0)                             # only the plan changed
    assert gate(c, "R1", "R2") == []
    gate(c)                                              # no row ran: R1 and R2 did not pass
    gate(c, "R3", stale=("R1",))                         # taken over from an older run, R2 not asked for
    gate(c, "R1", ok=("R2",), timeout=True)
    review(c, 1, "The coin counter overlaps the shop button on a phone")
    assert PL.gains(c, P, "T1", 0) == []
    commit(c, P, 2)
    tick_step(c, P, 3)
    assert gate(c, "R2", "R3", ok=("R1", "R9")) == ["R1"]
    review(c, 2, "The coin counter overlaps the shop button on a phone")
    got = PL.gains(c, P, "T1", 0)
    assert "commit" in got[0]
    assert "plan step: step 3: open -> done" in got and "gate row R1 passes now" in got
    assert not any("finding" in x for x in got)          # asked again: not closed
    review(c, 3)
    assert any(x.startswith("closed finding: The coin counter") for x in PL.gains(c, P, "T1", 0))
    # a row that flips counts once
    t0 = PL.gates(c.store, "game", "T1")[-1]["ts"]
    gate(c, "R1")
    assert gate(c, ok=("R1",)) == [] and not any("R1" in x for x in PL.gains(c, P, "T1", t0))


def test_a_sprint_that_commits_is_renewed_as_often_as_it_needs(tmp_path):
    c, P, clk = on(tmp_path, max_sessions_per_task=2, max_attempts=9)
    for n in range(4):                                   # the old limit was once a day
        use(c, "sessions", 2)
        clk.advance(60)
        commit(c, P, n)
        assert c._lc_budget(P, task(c), free=False) == ("attempt_ordinary", False), n
        assert room(c, P)["remaining"] == 2
    got = notices(c, "budget_renewed")
    assert len(got) == 4 and got[-1]["per_day"] == 0 and "Renewal 4 in a day" in got[-1]["text"]
    assert not question(c)


def test_a_sprint_that_stands_still_asks_the_owner_and_only_the_owner_answers(tmp_path):
    c, P, clk = on(tmp_path, max_sessions_per_task=2)
    use(c, "sessions", 2)
    assert c._lc_budget(P, task(c), free=False) == (None, True)
    t = task(c)
    assert t["state"] == S.BLOCKED and t["data"]["decision_wait"]["resume"] == S.READY
    [d] = question(c)
    assert "Nothing moved since its last budget" in d["question"] and d["options"][1] == PL.STOP
    assert d["category"] == "product" and not d.get("deadline_ts") and not d.get("recommended")
    for who, authority in (("lead_manager:x", "lead_policy"), ("timeout_default", "timeout_default")):
        with pytest.raises(DecisionRefused):
            c.obligations.answer(d["decision_id"], {"option": "go on"}, who, authority)
    c._lc_blocked(P, task(c))
    assert task(c)["state"] == S.BLOCKED                  # it waits
    clk.advance(60)
    answer(c, d, d["options"][0], "try the other animation service")
    c._lc_blocked(P, task(c))
    assert task(c)["state"] == S.READY
    assert "try the other animation service" in c.store.q(
        "SELECT text FROM operator_messages WHERE task_id='T1'")[0]["text"]
    # the answer is worth one fresh budget, not two
    assert c._lc_budget(P, task(c), free=False) == ("attempt_ordinary", False)
    assert room(c, P)["remaining"] == 2
    use(c, "sessions", 2)
    clk.advance(60)
    assert c._lc_budget(P, task(c), free=False) == (None, True)
    new = [x for x in question(c) if x["status"] == "open"]
    assert len(new) == 1 and "question 2" in new[0]["question"]
    answer(c, new[0], PL.STOP)                           # another answer than the first: no conflict
    c._lc_blocked(P, task(c))
    assert task(c)["state"] == S.BLOCKED and events(c, "sprint_parked")
    assert not [x for x in question(c) if x["status"] == "open"]


def test_the_ceiling_asks_also_while_it_moves_and_go_on_gives_that_many_again(tmp_path):
    c, P, clk = on(tmp_path, top=3)
    built(c, 2)
    c.store.add_session("ses_dead", "game", "T1", "run", "implementer", "BUILD", 1, "fake", "P")
    c.store.x("UPDATE sessions SET outcome='lost' WHERE session_id='ses_dead'")
    assert not PL.at_ceiling(c, P, task(c))              # the lost one does not count
    built(c, 1, 2)
    commit(c, P, 1)
    c._start_implementation(P, task(c))
    [d] = question(c)
    assert "it has used 3 building sessions" in d["question"] and "with new commits" in d["question"]
    assert d["options"][0] == "go on: up to 3 more sessions" and task(c)["state"] == S.BLOCKED
    # Unblock is the owner's "go on" too
    PL.owner_unblocked(c, "game", "T1", "victor")        # not from the control center: nothing
    assert question(c)[0]["status"] == "open"
    PL.owner_unblocked(c, "game", "T1", "victor", "control")
    c.unblock("game", "T1", "keep going", actor="victor")
    assert not PL.at_ceiling(c, P, task(c))
    built(c, 3, 3)
    assert PL.at_ceiling(c, P, task(c)) and len(question(c)) == 2


def test_an_unblock_that_is_not_the_owners_brings_the_same_question_back(tmp_path):
    c, P, _ = on(tmp_path, top=1)
    built(c, 1)
    assert PL.at_ceiling(c, P, task(c))
    c.unblock("game", "T1", "the lead says so", reset_attempts=True, actor="lead_manager:x")
    assert PL.at_ceiling(c, P, task(c))
    assert len(question(c)) == 1 and task(c)["state"] == S.BLOCKED


def test_the_minutes_go_on_with_progress_and_ask_without(tmp_path, monkeypatch):
    c, P, clk = on(tmp_path, max_task_minutes=100)
    c.store.update_task("game", "T1", started_ts=clk.t - 7200)
    commit(c, P, 1)
    for _ in range(3):                                   # past the old limit of one base a day
        assert budget_policy.try_extend_time(c, P, task(c), 6000) == ""
        clk.advance(60)
        commit(c, P, int(clk.t))
    assert len(notices(c, "time_extended")) == 3
    PL.began(c, P, "T1")
    c.store.merge_data("game", "T1", task_minutes_extra=0, task_minutes_grants=[
        {"ts": clk.t + 1, "minutes": 1, "by": "policy"}])
    clk.advance(60)
    monkeypatch.setattr(infra, "active_seconds", lambda c_, t_, now=None: 120 * 60)
    c._start_implementation(P, task(c))
    assert "minutes are used and nothing moved" in question(c)[0]["question"]


def test_a_stop_no_person_chose_becomes_the_owners_question(tmp_path):
    c, P, clk = on(tmp_path)
    c.store.transition("game", "T1", S.BLOCKED, {"blocker": "x"}, blocker="x")
    did = c.obligations.open_decision("game", "T1", "no_progress", "again?", options=["stop the task"],
                                      blocks=["T1"])
    c.store.x("UPDATE decisions SET status='answered', answer=?, authority='timeout_default', "
              "answered_ts=? WHERE decision_id=?", (json.dumps({"stop": True}), clk.t, did))
    c._lc_stop_block(P, task(c), {"decision_id": did, "kind": "no_progress"}, "self-repair exhausted")
    [d] = question(c)
    t = task(c)
    assert t["data"]["decision_wait"]["ids"] == [d["decision_id"]] and "lc_stop" not in t["data"]
    assert c.obligations.decision(did)["status"] == "withdrawn"
    answer(c, d, d["options"][0])
    c._lc_blocked(P, task(c))
    assert task(c)["state"] == S.READY
    # the owner's own stop stays a stop
    c.store.transition("game", "T1", S.BLOCKED, {"blocker": "x"}, blocker="x")
    c.store.x("UPDATE decisions SET status='answered', authority='operator' WHERE decision_id=?", (did,))
    c._lc_stop_block(P, task(c), {"decision_id": did, "kind": "no_progress"}, "stop")
    assert not [x for x in question(c) if x["status"] == "open"]


def test_the_same_row_twice_brings_what_was_tried_and_a_new_way(tmp_path, monkeypatch):
    c, P, _ = on(tmp_path)
    monkeypatch.setattr(P.ws, "commits", lambda a, b: [
        ("1" * 40, "T1: wait longer for the pet"), ("2" * 40, "T1: gate outputs (coordinator)")])
    gate(c, "R1", "R2")
    assert PL.other_way(c, P, "T1") == ""
    gate(c, "R4")                                        # R1 was not asked for: it did not pass
    gate(c, "R1", "R3", ok=("R2",))
    text = PL.other_way(c, P, "T1")
    assert "- R1: red in 2 gates, never green between them" in text and "R2" not in text and "R3" not in text
    assert "wait longer for the pet" in text and "(coordinator)" not in text
    gate(c, "R3", ok=("R1",))
    assert "R1" not in PL.other_way(c, P, "T1")
    P.profile.automation["progress_limits"] = False
    assert PL.other_way(c, P, "T1") == ""


def test_off_nothing_changes(tmp_path):
    c, P, _ = game(tmp_path, max_sessions_per_task=1)
    built(c, 99)
    assert not PL.at_ceiling(c, P, task(c))
    use(c, "sessions", 1)
    commit(c, P, 1)
    assert budget_policy.try_renew(c, P, task(c), "sessions") is False
    assert c._lc_budget(P, task(c), free=False) == (None, True) and not question(c)
    assert task(c)["state"] == S.FAILED


def test_the_quality_page_says_what_a_sprint_stood_still_for(tmp_path):
    c, P, _ = game(tmp_path)
    c.obligations.open_decision("game", "T1", PL.KIND, "go on?", options=["go on", "stop"])
    did = question(c)[0]["decision_id"]
    c.store.x("DELETE FROM transitions")
    for ts, to, ev in ((0, "BLOCKED", {"reason": "33 sessions used (max_sessions_per_task 18)"}),
                       (7200, "READY", {}),
                       (9000, "BLOCKED", {"blocker": "waiting", "decision_id": did}),
                       (12600, "READY", {}), (13000, "COMPLETE", {})):
        c.store.x("INSERT INTO transitions (ts, project_id, task_id, from_state, to_state, evidence, "
                  "actor) VALUES (?,?,?,?,?,?,?)", (ts, "game", "T1", "", to, json.dumps(ev), "engine"))
    m = Q.blocked_hours(c.store, P, ["T1"])
    assert m["value"] == 3.0 and m["parts"] == [
        {"label": "hours for one of Foundry's limits", "n": 2.0},
        {"label": "hours for the owner's answer", "n": 1.0}]


# --------------------------------------------------------------- what the review of this found

def test_the_owners_words_are_read_and_never_guessed():
    for option, text, want in (
            ("go on: up to 60 more sessions", "", "go_on"), ("go on", "don't touch the shop", "go_on"),
            ("", "yes, but use the other rig", "go_on"), ("", "no", "stop"), ("", "park it", "stop"),
            (PL.STOP, "", "stop"), ("", "cancel this", "stop"), ("", "use the other rig", None),
            ("", "don't touch the shop, go on", None), ("go on", "stop", None), ("", "", None)):
        got = PL.read(option, text)
        assert (got is None) if want is None else got.get(want) is True, (option, text, got)
    assert not PL._goes_on('{"option": "cancel"}') and not PL._goes_on("go on") and not PL._goes_on('{"stop": true}')


def test_an_answer_that_says_neither_is_refused(tmp_path):
    c, P, _ = on(tmp_path, top=1)
    built(c, 1)
    assert PL.at_ceiling(c, P, task(c))
    with pytest.raises(ValueError, match="go on"):
        answer(c, question(c)[0], "", "use the other rig")
    assert question(c)[0]["status"] == "open"
    answer(c, question(c)[0], "", '{"stop": true}')
    c._lc_blocked(P, task(c))
    assert task(c)["data"]["lc_stop"]["kind"] == PL.KIND


def test_unblock_after_the_owners_own_stop_is_a_go_on(tmp_path):
    c, P, _ = on(tmp_path, top=1)
    built(c, 1)
    assert PL.at_ceiling(c, P, task(c))
    answer(c, question(c)[0], PL.STOP)
    c._lc_blocked(P, task(c))
    with pytest.raises(ValueError, match="Inbox"):       # a plan of the assistant, the command line
        PL.owner_only(c, "game", "T1")
    PL.owner_unblocked(c, "game", "T1", "victor", "control")
    c.unblock("game", "T1", "I thought about it", actor="victor")
    assert task(c)["state"] == S.READY and not PL.at_ceiling(c, P, task(c)) and not PL.waits(c, "game", "T1")


def test_a_chat_does_not_answer_with_an_unblock(tmp_path):
    from types import SimpleNamespace as NS

    from foundry_coordinator.control import ControlChannel
    c, P, _ = on(tmp_path, top=1)
    built(c, 1)
    assert PL.at_ceiling(c, P, task(c))
    me = NS(c=c, _report=lambda a, status, text, *x: (status, text))
    a = {"project_id": "game", "task_id": "T1", "payload": {"resolution": "x", "via": "chat"}}
    status, text = ControlChannel._do_unblock(me, a, task(c), "victor")
    assert status == "rejected" and "Inbox" in text and task(c)["state"] == S.BLOCKED
    del a["payload"]["via"]
    assert ControlChannel._do_unblock(me, a, task(c), "victor")[0] == "applied"
    assert not PL.at_ceiling(c, P, task(c))


def test_more_minutes_from_elsewhere_do_not_answer_either(tmp_path):
    c, P, clk = on(tmp_path, top=1, max_task_minutes=100)
    built(c, 1)
    assert PL.at_ceiling(c, P, task(c))
    with pytest.raises(ValueError, match="Inbox"):
        c.extend_time("game", "T1", 60, actor="victor")
    assert not (task(c)["data"].get("task_minutes_grants"))
    c.extend_time("game", "T1", 60, actor="victor", channel="control")
    assert question(c)[0]["status"] != "open"


def test_go_on_starts_a_session_although_the_guards_count_standstills(tmp_path):
    c, P, clk = on(tmp_path, max_sessions_per_task=2)
    use(c, "sessions", 2)
    c._lc_budget(P, task(c), free=False)
    assert PL.owner_way(c, P, task(c)) == ""
    clk.advance(60)
    answer(c, question(c)[0], "go on", "try the other rig")
    c._lc_blocked(P, task(c))
    assert "try the other rig" in PL.owner_way(c, P, task(c))
    clk.advance(60)
    commit(c, P, 5, files=0)                             # its session ended: once is enough
    assert PL.owner_way(c, P, task(c)) == ""


def test_minutes_that_may_not_grow_by_themselves_grow_when_the_owner_says_so(tmp_path, monkeypatch):
    c, P, clk = on(tmp_path, max_task_minutes=100)
    P.profile.automation["task_minutes_auto_extend"] = False
    c.store.update_task("game", "T1", started_ts=clk.t - 7200)
    monkeypatch.setattr(infra, "active_seconds", lambda c_, t_, now=None: 120 * 60)
    assert c._minutes_used(P, task(c))
    [d] = question(c)
    assert "task_minutes_auto_extend is off" in d["question"]
    clk.advance(60)
    answer(c, d, "go on")
    c._lc_blocked(P, task(c))
    assert not c._minutes_used(P, task(c)) and len(question(c)) == 1
    assert budget_policy.try_extend_time(c, P, task(c), 1) .startswith("extending")     # once per answer


def test_the_lead_gets_a_used_up_limit_first(tmp_path, monkeypatch):
    c, P, clk = on(tmp_path, max_sessions_per_task=2)
    use(c, "sessions", 2)
    seen = []
    monkeypatch.setattr(c, "_stop_handled", lambda P_, t, to, ev, cls, f: seen.append((cls, ev["reason"])) or {"x": 1})
    assert c._lc_budget(P, task(c), free=False) == (None, True)
    assert seen[0][0] == "sessions_exhausted" and "budget ledger" in seen[0][1] and not question(c)
    monkeypatch.setattr(c, "_stop_handled", lambda *a: None)
    c._lc_budget(P, task(c), free=False)
    assert len(question(c)) == 1


def test_a_report_that_blames_the_tools_is_a_session_and_a_continued_one_counts_again(tmp_path):
    c, P, _ = on(tmp_path, top=3)
    built(c, 2)
    c.store.x("UPDATE sessions SET data=? WHERE session_id='ses_b0'", (json.dumps(
        {"report": {"status": "BLOCKED", "blocker": "Kilo HTTP 503, Studio is down"}}),))
    assert PL.sessions(c, "game", "T1") == 2
    c.store.event("game", "T1", "fast_lane_continuation", detail={})
    assert PL.sessions(c, "game", "T1") == 3 and PL.at_ceiling(c, P, task(c))
    c.store.x("UPDATE sessions SET outcome='lost'")
    P.profile.automation["progress_ceiling_sessions"] = 1
    assert PL.sessions(c, "game", "T1") == 2             # no more dead ones than the ceiling


def test_a_continued_session_meets_the_ceiling_too(tmp_path):
    c, P, _ = on(tmp_path, top=1)
    built(c, 1)
    # as in the engine: the sprint is VERIFYING, and only a stop with its verification leaves it
    c.store.transition("game", "T1", S.IMPLEMENTING, {"session_id": "ses_b0", "base_sha": "x", "run_id": "r"})
    c.store.transition("game", "T1", S.VERIFYING, {"head_sha": "a" * 40, "session_idle": True})
    assert c.fast_lane._continue(P, task(c), None, "a" * 40, "v", "k", "Studio gate FAIL", ["R1 is red"], "why") is None
    t = task(c)
    assert t["state"] == S.CHANGES_REQUIRED and t["data"]["findings"] == ["R1 is red"] and not question(c)
    assert not c.fast_lane._fl(P, "T1").get("pending")
    c._start_implementation(P, t)                        # the next start asks
    assert len(question(c)) == 1 and task(c)["state"] == S.BLOCKED
    assert task(c)["data"]["findings"] == ["R1 is red"]


def test_red_gates_without_a_step_ask_the_owner_and_go_on_counts_them_again(tmp_path):
    c, P, _ = on(tmp_path)
    c.store.transition("game", "T1", S.IMPLEMENTING, {"session_id": "s", "base_sha": "x", "run_id": "r"})
    c.store.transition("game", "T1", S.VERIFYING, {"head_sha": "a" * 40, "session_idle": True})
    c.store.merge_data("game", "T1", fast_lane={"red_gates": 4})
    c._limit_stop(P, task(c), S.BLOCKED, {"verification_id": "v", "blocker": "4 red"}, "fast_lane_red_gates",
                  "its Studio gate was red 4 times", verification_id="v", head_sha="a" * 40)
    [d] = question(c)
    assert task(c)["state"] == S.BLOCKED and "red 4 times" in d["question"]
    answer(c, d, "go on")
    c._lc_blocked(P, task(c))
    assert task(c)["state"] == S.READY and task(c)["data"]["fast_lane"]["red_gates"] == 0


def test_more_minutes_after_the_owners_own_stop_let_it_go_on(tmp_path):
    c, P, clk = on(tmp_path, top=1, max_task_minutes=100)
    built(c, 1)
    assert PL.at_ceiling(c, P, task(c))
    answer(c, question(c)[0], PL.STOP)
    c._lc_blocked(P, task(c))
    assert PL.own_stop(c, "game", "T1")
    c.extend_time("game", "T1", 60, actor="victor", channel="control")
    assert task(c)["state"] == S.READY and not PL.at_ceiling(c, P, task(c))


def test_an_unblock_after_a_restart_in_the_middle_of_one(tmp_path):
    c, P, clk = on(tmp_path, top=1)
    built(c, 1)
    assert PL.at_ceiling(c, P, task(c))
    answer(c, question(c)[0], PL.STOP)
    c._lc_blocked(P, task(c))
    PL.owner_unblocked(c, "game", "T1", "victor", "control")     # ... and the coordinator went down
    PL.owner_unblocked(c, "game", "T1", "victor", "control")
    assert c.unblock("game", "T1", "again", actor="victor")["state"] == S.READY


def test_a_track_sprints_commits_are_read_in_its_track(tmp_path):
    from types import SimpleNamespace as NS
    c, P, clk = on(tmp_path)
    lane = NS(ws=type(P.ws)(str(tmp_path / "lane")), adapter=P.adapter, id=P.id, profile=P.profile)
    P.ws.run("worktree", "add", "-q", "-b", "track/ux", str(tmp_path / "lane"))
    c.store.merge_data("game", "T1", task_base=P.ws.head())
    push(lane, src(P), "T1: on the track")
    assert PL.gains(c, P, "T1", 0) == []
    c.tracks.project_for = lambda P_, t: lane
    assert PL.gains(c, P, "T1", 0) == ["1 new commit(s)"]        # as the ledger asks, with the main project
    PL.began(c, P, "T1")
    assert task(c)["data"][PL.HEADS][-1][1] == lane.ws.head()


@pytest.mark.parametrize("who", ["lead_policy", "delegated_policy"])
def test_a_stop_by_the_lead_or_a_policy_is_asked_too(tmp_path, who):
    c, P, clk = on(tmp_path)
    c.store.transition("game", "T1", S.BLOCKED, {"blocker": "x"}, blocker="x")
    did = c.obligations.open_decision("game", "T1", "no_progress", "again?", options=["stop the task"], blocks=["T1"])
    c.store.x("UPDATE decisions SET status='answered', answer=?, authority=?, answered_ts=? WHERE decision_id=?",
              (json.dumps({"stop": True}), who, clk.t, did))
    c._lc_stop_block(P, task(c), {"decision_id": did, "kind": "no_progress"}, "stop")
    assert len(question(c)) == 1


def test_a_chat_does_not_answer_the_question_itself(tmp_path):
    from types import SimpleNamespace as NS

    from foundry_coordinator.control import ControlChannel
    c, P, _ = on(tmp_path, top=1)
    built(c, 1)
    assert PL.at_ceiling(c, P, task(c))
    did = question(c)[0]["decision_id"]
    me = NS(c=c, store=c.store, _report=lambda a, status, text, *x: (status, text))
    a = {"project_id": "game", "task_id": "T1", "payload": {"decision_id": did, "option": "go on", "answer": "go on",
                                                            "via": "chat"}}
    assert ControlChannel._do_decision_answer(me, a, task(c), "victor")[0] == "rejected"
    assert question(c)[0]["status"] == "open"
    del a["payload"]["via"]
    assert ControlChannel._do_decision_answer(me, a, task(c), "victor")[0] == "applied"


def test_a_new_release_and_a_cancel_do_not_overrule_it_either(tmp_path, monkeypatch):
    from types import SimpleNamespace as NS

    from foundry_coordinator import assistant, selfheal
    from foundry_coordinator.control import ControlChannel
    c, P, clk = on(tmp_path, top=1)
    built(c, 1)
    assert PL.at_ceiling(c, P, task(c))
    answer(c, question(c)[0], PL.STOP)
    c._lc_blocked(P, task(c))
    seen = []
    monkeypatch.setattr(selfheal, "first_stop", lambda *a: seen.append(a) or {"class": "x", "reason": ""})
    monkeypatch.setattr(selfheal, "signatures", lambda *a: seen.append(a) or [])
    monkeypatch.setattr(selfheal, "note_version", lambda c_: {"1": 0.0, "2": 9e12})
    monkeypatch.setattr(selfheal, "_running_version", lambda: "2")
    assert selfheal.upgrade_reruns(c, P) == [] == selfheal.fixed_releases(c, P) and not seen
    me = NS(c=c, _report=lambda a, status, text, *x: (status, text))
    a = {"project_id": "game", "task_id": "T1", "payload": {"reason": "x", "via": "chat"}}
    assert ControlChannel._do_cancel(me, a, task(c), "victor")[0] == "rejected"
    with pytest.raises(ValueError, match="Inbox"):
        assistant.Assistant._not_the_owners(NS(c=c), P, "T1")
    del a["payload"]["via"]
    assert ControlChannel._do_cancel(me, a, task(c), "victor")[0] == "applied"
    assert task(c)["state"] == S.CANCELLED and not selfheal._owners_stop(c, P, "T1")
    c.reopen("game", "T1", [], "victor")                     # by whatever hand: the owner cancelled it
    assert not PL.waits(c, "game", "T1")


def test_a_cancelled_sprint_takes_its_open_question_along_and_a_chat_stops_no_track_around_it(tmp_path):
    c, P, clk = on(tmp_path, top=1)
    built(c, 1)
    assert PL.at_ceiling(c, P, task(c))
    c.store.add_track("game", "ux", "ui", P.profile.workspace, "track/ux", "0" * 40, [], ["T1"], "victor", state="running")
    with pytest.raises(ValueError, match="Inbox"):
        PL.track_waits(c, "game", "ux")
    c.cancel("game", "T1", "not needed")
    PL.track_waits(c, "game", "ux")
    assert not [d for d in question(c) if d["status"] == "open"]


def test_a_standing_order_does_not_overrule_the_owners_stop(tmp_path):
    from foundry_coordinator import orders
    c, P, clk = on(tmp_path, top=1)
    built(c, 1)
    orders.add(c, P, "keep_going", task_id="T1", by="victor")
    assert PL.at_ceiling(c, P, task(c))
    answer(c, question(c)[0], PL.STOP)
    c._lc_blocked(P, task(c))
    clk.advance(3600)
    assert not orders.tick(c, P) and task(c)["state"] == S.BLOCKED


def test_a_restart_in_the_middle_of_parking_asks_again(tmp_path, monkeypatch):
    c, P, clk = on(tmp_path)
    c.store.transition("game", "T1", S.BLOCKED, {"blocker": "x"}, blocker="x")
    did = c.obligations.open_decision("game", "T1", "no_progress", "again?", options=["stop the task"], blocks=["T1"])
    c.store.x("UPDATE decisions SET status='answered', answer=?, authority='timeout_default', "
              "answered_ts=? WHERE decision_id=?", (json.dumps({"stop": True}), clk.t, did))
    with monkeypatch.context() as m:
        m.setattr(PL, "parked", lambda *a: None)         # the coordinator went down here
        c._lc_stop_block(P, task(c), {"decision_id": did, "kind": "no_progress"}, "self-repair exhausted")
    assert not question(c)
    c._lc_blocked(P, task(c))
    assert len(question(c)) == 1 and "lc_stop" not in task(c)["data"]
    c._lc_blocked(P, task(c))
    assert len(question(c)) == 1


def test_commits_are_read_from_git(tmp_path):
    c, P, _ = on(tmp_path)
    PL.began(c, P, "T1")
    assert PL.gains(c, P, "T1", c.clock()) == []
    push(P, "docs/notes.md", "T1: notes")
    push(P, src(P), "T1: gate outputs (coordinator)")
    push(P, "other/x.lua", "T9: another sprint")
    assert PL.gains(c, P, "T1", c.clock()) == []
    push(P, src(P), "T1: the pet follows")
    assert PL.gains(c, P, "T1", c.clock()) == ["1 new commit(s)"]
    c.store.merge_data("game", "T1", limit_heads=[[0, "0" * 40]])        # rewritten: git cannot say
    assert PL._commits(c, P, "T1", c.clock()) is None


def test_the_gate_event_is_never_cut(tmp_path):
    c, P, _ = on(tmp_path)
    gate(c, *(f"a_rather_long_row_name_{n:04}" for n in range(400)))
    assert len(PL.gates(c.store, "game", "T1")[0]["red"]) > 100
