"""The gate for what the watching Owner may do (owner_acts.py): one kind of action, through
ControlChannel.poll() as the router sends it. Real git repositories, a fake Foundry control endpoint; no
session starts here."""
import json

import pytest

from foundry_coordinator import owner_acts as OA, states as S
from foundry_coordinator.control import ControlChannel
from foundry_coordinator.obligations import is_model_actor
from tests.coordinator.helpers import coordinator, make_repo, write_profile
from tests.coordinator.test_queue_control import T1, T2, T3, Ctl, order, send

ALL = ["T1", "T2", "T3"]
ANNA = {"name": "user:anna", "way": "page"}
# a yes that has no person behind it for certain
NO_PERSON = [
    "anna", True, 1, ["user:anna"], {}, {"name": "user:anna"}, {"way": "page"}, {"name": "", "way": "key"},
    {"name": "user:anna", "way": "chat"}, {"name": "user:anna", "way": "mcp"}, {"name": "user:anna", "way": "phone"},
    {"name": "user:", "way": "page"}, {"name": "anna", "way": "page"}, {"name": "user:anna", "way": "key"}, {"name": ["anna"], "way": "key"},
    *({"name": n, "way": w} for w in ("page", "key") for n in (
        "foundry-owner-watch", "foundry:owner-watch", "foundry", "owner-agent", "model:x", "claude-code", "gpt-5", "session s1",
        "helper:x", "kilo", "opencode", "open-webui", "openwebui", "mcp", "chat", "coordinator", "engine", "lead_manager:x", "policy",
        "order:7", "anonymous", "assistant", "reviewer"))]


class Gate:
    def __init__(self, tmp_path, sprints):
        root, _ = make_repo(tmp_path, "game", sprints)
        self.c = coordinator(tmp_path, [write_profile(tmp_path, "game", root)], {"game": {}})
        self.ch = ControlChannel(self.c, foundry=Ctl(), source_id="coordinator:test", heartbeat_every_s=0)
        self.n = 0
        for t in sprints:
            self.c.approve("game", t["id"], [], "anna")

    def task(self, tid):
        return self.c.store.task("game", tid)

    def act(self, act, tid, **more):
        """One act as the router sends it, by default after a yes and as the sprint stands now."""
        self.n += 1
        t = self.task(tid)
        p = {"ref": f"r{self.n}", "act": act, "target": tid, "yes": ANNA, "seen": {
            "state": t["state"], "move": OA.last_move(self.c.store, "game", tid)} if t else {}, **more}
        r = send(self.ch, OA.KIND, tid, actor=OA.ACTOR, **p)
        return r["status"], r["detail"]

    def back(self, ref, by=ANNA):
        self.n += 1
        r = send(self.ch, OA.KIND, "", actor="anna", ref=f"r{self.n}", undo=ref, by=by)
        return r["status"], r["detail"]

    def up(self, tid="T3", before="T1", **more):
        o = OA.waiting(self.c, self.c.projects["game"])
        i, j = sorted((o.index(tid), o.index(before)))
        return self.act("reorder", tid, **{"before": before, "stretch": o[i:j + 1], **more})

    def block(self, tid="T2", blocker="a tool broke", **ev):
        if self.task(tid)["state"] != S.READY:
            self.c.store.transition("game", tid, S.READY, {"deps_satisfied": ["x"]})
        self.c.store.transition("game", tid, S.BLOCKED, {"blocker": blocker, **ev})

    def hold(self, tid="T3"):
        self.c.hold("game", tid, OA.HOLD + "x", "it waits", 0, actor=OA.ACTOR)

    def data(self, tid, **more):
        self.c.store.update_task("game", tid, data={**(self.task(tid).get("data") or {}), **more})


@pytest.fixture()
def g(tmp_path):
    return Gate(tmp_path, [T1, T2, T3])


def test_the_heartbeat_says_that_the_gate_is_there(g):
    g.ch.poll()
    assert OA.FEATURE in g.ch.foundry.beats[-1]["features"]
    assert is_model_actor(OA.ACTOR)


@pytest.mark.parametrize("act", [
    "", "publish", "push", "delete", "cancel", "merge", "approve", "queue_approve", "answer", "answer_question",
    "reply_permission", "approve_release", "extend_time", "more_sessions", "budget", "price", "set_key", "login", "security", "settings", "persona",
    "release_usage_stop", "resume_project", "stop", "track_stop", "track_merge", "steer", "Resume", "unblock "])
def test_what_is_not_on_the_closed_list_is_refused(g, act):
    before = [(t, g.task(t)["state"]) for t in ALL]
    status, text = g.act(act, "T1")
    assert status == "rejected" and "not something the Owner may do" in text
    assert [(t, g.task(t)["state"]) for t in ALL] == before and order(g.c) == ALL


@pytest.mark.parametrize("act", OA.ACTS)
def test_nothing_is_done_without_a_yes(g, act):
    status, text = g.act(act, "T1", yes="", before="T3", text="x")
    assert status == "rejected" and "only after a yes" in text
    assert g.act("unblock", "T1", yes="", alone=True) == ("rejected", text)        # this one never by itself
    for alone in ("yes", 1, {"name": "anna"}):
        assert g.act(act, "T1", yes="", alone=alone, before="T3", text="x")[1] == text
    assert "says both" in g.act("note", "T1", alone=True, text="x")[1]


@pytest.mark.parametrize("yes", NO_PERSON, ids=str)
def test_a_yes_with_no_person_behind_it_is_no_yes(g, yes):
    assert OA.person(yes) == ""
    status, text = g.up(yes=yes)
    assert status == "rejected" and ("not certain that a person" in text or "only after a yes" in text)
    assert g.up(ref="a")[0] == "applied"
    assert "not certain that a person" in g.back("a", by=yes)[1] and order(g.c) == ["T3", "T1", "T2"]


def test_a_persons_own_sign_in_and_a_persons_own_key_are_certain(g):
    assert OA.person(ANNA) == "user:anna" and OA.person({"name": "boss2", "way": "key"}) == "boss2"
    for name in ("operator", "admin", "admin-2", "agentsmith", "engineer", "slotmachine", "merge-me", "chatty-anna", "plan-b", "repo-owner"):
        assert OA.person({"name": name, "way": "key"}) == name
    assert g.up(yes={"name": "boss2", "way": "key"}, ref="a")[0] == "applied"
    r = OA._row(g.c.store, "a")
    assert (r["yes_by"], r["yes_way"]) == ("boss2", "key")


# ------------------------------------------------------------------ the queue

def test_a_sprint_is_moved_once_and_put_back_to_its_place(g):
    assert g.up(ref="a") == ("applied", "T3 stands before T1 now") and order(g.c) == ["T3", "T1", "T2"]
    g.c.move("game", "T3", 3, "engine")                      # somebody moved it again: the same number does nothing
    assert g.up(ref="a")[0] == "applied" and order(g.c) == ALL
    assert "moved again" in g.back("a")[1] and order(g.c) == ALL


def test_undo_puts_it_between_its_old_neighbours(g):
    g.up(ref="a")
    assert g.back("a") == ("applied", "T3 is back at its old place, after T2") and order(g.c) == ALL
    assert "already" in g.back("a")[1] and "no such act" in g.back("zz")[1]
    assert "less than a day ago" in g.up()[1]                # the Undo was a person's own move


def test_two_sprints_change_places_once_in_a_week(g):
    assert g.up()[0] == "applied"
    assert "changed places less than" in g.up("T1", "T3")[1]
    assert g.up("T2", "T1")[0] == "applied"                  # another pair
    g.c.clock, was = (lambda: now + 8 * 86400), g.c.clock
    now = was()
    assert g.up("T1", "T3")[0] == "applied"


def test_after_a_persons_move_the_order_stays_for_a_day(g):
    g.c.move("game", "T2", 1, "anna")
    status, text = g.up("T3", "T1")
    assert status == "rejected" and "a person changed the order" in text


def test_the_queue_must_stand_as_it_did(g):
    assert "not as it was" in g.act("reorder", "T3", before="T1", stretch=["T1", "T3"])[1]
    assert "before T2 already" in g.act("reorder", "T1", before="T2", stretch=["T1", "T2"])[1]
    assert "does not say" in g.act("reorder", "T1", before="T1", stretch=[])[1]
    assert order(g.c) == ALL


def test_what_changed_since_is_said_as_it_is(g):
    g.up(ref="a")
    g.c.cancel("game", "T1", "not needed", actor="anna")
    assert "old place is not there any more" in g.back("a")[1]
    g.c.move("game", "T3", 2, "anna")
    assert "moved again" in g.back("a")[1]
    g.block()
    g.act("unblock", "T2", ref="b")
    g.c.pause("game", "T2", "x", actor="anna (control center)")
    g.c.resume("game", "T2", actor="anna (control center)")
    assert "a person did something with T2 since" in g.back("b")[1]
    g.data("T3", readiness_block={"since": 1})
    assert "waits until what it needs is there again" in g.act("note", "T3", text="x")[1]


def test_a_sprint_never_passes_one_it_needs(tmp_path):
    g = Gate(tmp_path, [T1, {**T2, "deps": ["T1"]}, {**T3, "deps": ["T2"]}])
    assert "T3 needs T1 first" in g.up("T3", "T1")[1]        # also through another
    status, text = g.act("reorder", "T1", before="T3", stretch=ALL)
    assert status == "rejected" and "T2 needs T1 first" in text and order(g.c) == ALL


def test_a_plan_that_cannot_be_read_stops_the_move(g, monkeypatch):
    def no(tid):
        raise OSError("gone")
    with monkeypatch.context() as m:
        m.setattr(g.c.projects["game"].adapter, "describe", no)
        assert "could not be read" in g.up()[1]
    assert order(g.c) == ALL


def test_one_that_has_begun_keeps_its_turn(g):
    g.c.store.update_task("game", "T3", sessions=1)
    assert "has begun" in g.up()[1]
    g.c.store.update_task("game", "T3", sessions=0)
    g.c.store.update_task("game", "T1", sessions=1)
    assert "has begun" in g.up()[1]


# ------------------------------------------------------------------ try again, and go on

def test_a_stopped_sprint_is_tried_again_without_an_operators_word(g):
    g.block()
    status, text = g.act("unblock", "T2", ref="a")
    assert status == "applied" and "a tool broke" in text and g.task("T2")["state"] == S.READY
    assert g.c.store.pending_operator_messages("game", "T2") == [] and "lead_assignment" not in g.task("T2")["data"]
    assert g.c.recovery._progress_resets("game", "T2") == []          # the no-progress count goes on
    status, text = g.back("a")
    assert status == "applied" and g.task("T2")["state"] == S.PAUSED
    assert "not by the Owner" in g.act("resume", "T2")[1]             # a person took it back: it stays paused


def test_a_persons_unblock_still_resets_the_count_and_speaks(g):
    g.block()
    g.c.unblock("game", "T2", "use the other tool", actor="anna")
    assert g.c.recovery._progress_resets("game", "T2")
    assert [m["text"] for m in g.c.store.pending_operator_messages("game", "T2")]


@pytest.mark.parametrize("blocker", ["over max_task_minutes (120)", "sessions used: 9 of 9",
                                     "implementation attempts used", "review budget used"])
def test_more_time_or_sessions_is_never_its_to_give(g, blocker):
    g.block(blocker=blocker)
    status, text = g.act("unblock", "T2")
    assert status == "rejected" and "the owner's to give" in text and g.task("T2")["state"] == S.BLOCKED


def test_it_resumes_only_what_it_had_paused(g):
    g.c.pause("game", "T1", "later", actor="anna")
    assert "not by the Owner" in g.act("resume", "T1")[1]
    g.c.hold("game", "T2", "anna", "mine", 0, actor="anna")
    assert "held by anna" in g.act("resume", "T2")[1]
    g.hold()
    assert g.act("resume", "T3") == ("applied", "T3 goes on: it is QUEUED")


def test_a_persons_pause_while_it_looks_for_a_model_holds(g, monkeypatch):
    from foundry_coordinator import usage_hold
    g.hold()

    def slow(*a, **k):
        g.c.pause("game", "T3", "mine", actor="operator")
        return ""
    with monkeypatch.context() as m:
        m.setattr(usage_hold, "why", slow)
        assert "not by the Owner" in g.act("resume", "T3")[1]
    assert g.task("T3")["state"] == S.PAUSED


@pytest.mark.parametrize("how", ["the page", "the command line"])
def test_a_persons_pause_on_a_sprint_it_had_paused_is_the_persons(g, how):
    g.hold()
    if how == "the page":
        r = send(g.ch, "pause", "T3", actor="anna", reason="mine")
        assert r["status"] == "applied" and "until a person lets it go on" in r["detail"]
    else:
        g.c.pause("game", "T3", "mine", actor="operator")
    t = g.task("T3")
    assert t["state"] == S.PAUSED and not t["data"].get("hold") and t["pause_reason"] == "mine"
    g.c.tick()                                                        # no timer starts it again
    assert g.task("T3")["state"] == S.PAUSED and "not by the Owner" in g.act("resume", "T3")[1]


def test_in_a_usage_stop_the_next_model_of_the_list_goes_on_and_none_free_says_so(g, monkeypatch):
    from foundry_coordinator import usage_hold
    g.block()
    with monkeypatch.context() as m:
        m.setattr(usage_hold, "why", lambda *a: "Claude is stopped until tomorrow")
        status, text = g.act("unblock", "T2")
    assert status == "rejected" and "no model of T2's list is free. Claude is stopped" in text
    with monkeypatch.context() as m:
        m.setattr(usage_hold, "why", lambda *a: "")                   # the next of the list is free
        assert g.act("unblock", "T2")[0] == "applied"


# ------------------------------------------------------------------ what may not be touched

@pytest.mark.parametrize("data, says", [
    ({"hold": {"owner": "anna"}}, "held by anna"), ({"hold": "odd"}, "held by somebody else"),
    ({"hold": {"owner": "job:7"}}, "held by job:7"),
    ({"lc_stop": True}, "an answer to a question"), ({"recovery_case": "c"}, "the Lead has a case"),
    ({"decision_wait": {"x": 1}}, "waits for an answer"), ({"auto_heal": {"x": 1}}, "waits for a repair"),
    ({"readiness_block": {"x": 1}}, "until what it needs is there"), ({"usage_hold": {"x": 1}}, "waits for its model")])
def test_each_kind_of_stop_is_left_alone(g, data, says):
    g.block()
    g.data("T2", **data)
    why = OA.untouchable(g.c, g.c.projects["game"], "T2")
    assert says in why
    assert g.act("unblock", "T2") == ("rejected", why) and g.task("T2")["state"] == S.BLOCKED
    assert g.act("note", "T2", text="x") == ("rejected", why)


def test_an_open_question_is_left_alone(g):
    g.block()
    _ = g.c.obligations
    cols = {r["name"]: r for r in g.c.store.q("PRAGMA table_info(decisions)")}
    row = {k: "x" for k, r in cols.items() if r["notnull"] and r["dflt_value"] is None}
    row.update(decision_id="d1", project_id="game", task_id="T2", status="open")
    g.c.store.x(f"INSERT INTO decisions ({','.join(row)}) VALUES ({','.join('?' * len(row))})", tuple(row.values()))
    assert "a question about T2 is open" in OA.untouchable(g.c, g.c.projects["game"], "T2")


def test_what_cannot_be_read_is_a_no(g, monkeypatch):
    P = g.c.projects["game"]
    assert OA.untouchable(g.c, P, "T1") == "" and "not on this project's queue" in OA.untouchable(g.c, P, "T9")
    with monkeypatch.context() as m:
        m.setattr(OA, "_case", lambda *a: 1 / 0)
        assert OA.untouchable(g.c, P, "T1") and g.up("T1", "T3")[0] == "rejected"


def test_own_hold_opens_only_its_own(g):
    P = g.c.projects["game"]
    g.hold()
    assert OA.untouchable(g.c, P, "T3", OA.HOLD) == "" and "is held by" in OA.untouchable(g.c, P, "T3", "job:1")
    assert "is held by" in OA.untouchable(g.c, P, "T3")


def test_a_paused_project_and_a_sprint_that_moved_are_left_alone(g):
    g.block()
    assert "has moved" in g.act("unblock", "T2", seen={"state": "BLOCKED", "move": 1})[1]
    assert "has moved" in g.act("unblock", "T2", seen={"state": "FAILED", "move": OA.last_move(g.c.store, "game", "T2")})[1]
    g.c.store.x("UPDATE projects SET paused=1 WHERE project_id='game'")
    assert g.act("unblock", "T2") == ("rejected", "the project is paused")


def test_an_act_that_came_late_is_dropped_but_one_that_is_done_says_so(g):
    def late(ref):
        g.ch.foundry.queue.append({
            "action_id": "act-late" + ref, "kind": OA.KIND, "project_id": "game", "task_id": "T3", "actor": OA.ACTOR,
            "expected": {}, "expires_ts": 1.0, "payload": {"ref": ref, "act": "reorder", "target": "T3", "before": "T1",
                                                           "stretch": ALL, "yes": ANNA, "seen": {}}})
        g.ch.poll()
        return g.ch.foundry.reports[-1]["status"], g.ch.foundry.reports[-1]["detail"]
    assert late("a") == ("rejected", "it came too late") and order(g.c) == ALL
    g.up(ref="b")
    assert late("b") == ("applied", "T3 stands before T1 now")


# ------------------------------------------------------------------ the limits

def test_the_limits_are_counted_here_too(g):
    now = [g.c.clock()]
    g.c.clock = lambda: now[0]

    def note(tid):
        g.c.store.x("UPDATE operator_messages SET status='delivered'")
        return g.act("note", tid, yes="", alone=True, text="x")
    assert [note("T1")[0] for _ in range(3)] == ["applied", "applied", "rejected"]      # the same twice a day
    assert note("T2")[0] == note("T2")[0] == "applied"
    assert "4 acts in an hour" in note("T3")[1]
    now[0] += 3700
    assert note("T3")[0] == "applied"
    assert note("T1")[0] == "rejected"
    g.c.store.x("UPDATE operator_messages SET status='delivered'")
    assert g.act("note", "T1", text="x")[0] == "applied"                # after a yes no limit holds it


# ------------------------------------------------------------------ the note

def test_its_note_is_marked_as_its_own_and_goes_into_no_memory(g):
    from foundry_coordinator import checks_first
    assert g.act("note", "T1", text="look at\nthe door")[0] == "applied"
    assert "still waits" in g.act("note", "T1", text="two")[1]
    assert "longer than" in g.act("note", "T2", text="x" * 501)[1] and "empty" in g.act("note", "T2", text=" ")[1]
    g.c.store.add_operator_message("m1", "game", "T1", "", "task", "next_session", "anna", "use the key")
    prompt, ids = g.c._with_operator_notes("game", "T1", "PROMPT", "ses1")
    assert len(ids) == 2 and OA.HEAD in prompt and prompt.index("look at the door") < prompt.index("use the key")
    mine = prompt[:prompt.index("use the key")]
    assert "anna" not in mine[:mine.index("look at the door")]
    g.c.store.mark_operator_messages(ids, "delivered", "ses1")
    told = json.dumps([m for m in g.c.store.operator_messages() if not OA.is_note(m)])
    assert "look at the door" not in told
    assert "look at the door" not in str(checks_first.owner_notes(g.c, g.c.projects["game"], g.task("T1")))


def test_without_a_note_of_its_own_the_prompt_is_as_it_was(g):
    g.c.store.add_operator_message("m1", "game", "T1", "", "task", "next_session", "anna", "use the key")
    prompt, _ = g.c._with_operator_notes("game", "T1", "PROMPT", "ses1")
    assert OA.HEAD not in prompt and prompt.startswith("PROMPT") and "use the key" in prompt
    assert OA.note_section([{"action_id": "m1", "text": "a"}]) == ("", [{"action_id": "m1", "text": "a"}])


def test_a_note_is_taken_back_only_while_nobody_has_it(g):
    g.act("note", "T1", text="a", ref="a")
    assert g.back("a")[0] == "applied" and g.c.store.pending_operator_messages("game", "T1") == []
    g.act("note", "T2", text="b", ref="b")
    g.c.store.x("UPDATE operator_messages SET status='delivered'")
    assert "has the note already" in g.back("b")[1]


def test_what_it_did_is_written_down_and_survives_a_restart(g, tmp_path):
    g.up(ref="a")
    ev = [e for e in g.c.store.events("game", 50) if e["kind"] == "owner_act"]
    assert len(ev) == 1
    g.c.store._owner_acts_ready = False                                # as after a start
    assert g.up(ref="a")[0] == "applied" and order(g.c) == ["T3", "T1", "T2"]
