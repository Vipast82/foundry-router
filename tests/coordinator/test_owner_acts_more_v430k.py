"""Pause, start and move at the gate of the watching Owner (owner_acts.py), and the end of its pauses. Real git
repositories with two slots; a fake Foundry control endpoint; no session runs."""
import json

import pytest

from foundry_coordinator import owner_acts as OA, states as S
from foundry_coordinator.control import ControlChannel
from foundry_coordinator.tracks.manager import TrackError
from tests.coordinator.test_owner_acts_v430k import ANNA, Gate
from tests.coordinator.test_queue_control import Ctl
from tests.coordinator.test_slotfill import env, working


class More(Gate):
    """T1 is at work on the main checkout; T2 (a file of its own) and X1 (shares T1's) wait; two slots are free."""
    def __init__(self, tmp_path):
        self.c, self.P, self.clk = env(tmp_path)
        working(self.c, "T1")
        self.ch = ControlChannel(self.c, foundry=Ctl(), source_id="coordinator:test", heartbeat_every_s=0)
        self.n = 0

    def tick(self, hours=0.0):
        self.clk.advance(hours * 3600 + 61)
        OA.tick(self.c, self.P)

    def lanes(self):
        return [(r["name"], r["state"], (r["data"] or {}).get("slot") or "") for r in self.c.store.tracks("game")]

    def track(self, tid="T2"):
        return self.c.store.queue_entry("game", tid)["track"]

    def moved(self, tid="T2", slot="slot-2", seen_slot="slot-1", **more):
        t = self.task(tid)
        return self.act("move", tid, slot=slot, seen={
            "state": t["state"], "move": OA.last_move(self.c.store, "game", tid), "slot": seen_slot}, **more)


@pytest.fixture()
def m(tmp_path):
    return More(tmp_path)


def test_it_says_that_it_can_do_these_too(m):
    m.ch.poll()
    assert OA.MORE in m.ch.foundry.beats[-1]["features"]


# ------------------------------------------------------------------ pause

def test_its_pause_ends_after_four_hours(m):
    status, text = m.act("pause", "T2", ref="a")
    assert status == "applied" and "for 4 hours" in text and m.task("T2")["state"] == S.PAUSED
    assert m.task("T2")["data"]["hold"]["expires_ts"] is None         # (the self-repair never ends it)
    m.tick(3.9)
    assert m.task("T2")["state"] == S.PAUSED
    m.tick(0.2)
    assert m.task("T2")["state"] == S.QUEUED and not m.task("T2")["data"].get("hold")


@pytest.mark.parametrize("what", ["the project is paused", "no model is free", "another hold", "a person paused it", "a person let it go on"])
def test_what_else_happened_decides_about_its_end(m, what, monkeypatch):
    from foundry_coordinator import usage_hold
    m.act("pause", "T2")
    if what == "the project is paused":
        m.c.store.set_project_paused("game", True)
    elif what == "another hold":
        m.c.hold("game", "T2", "prep", "it commits", 0, actor="prep_queue")
    elif what == "a person paused it":
        m.c.pause("game", "T2", "mine", actor="anna")
    elif what == "a person let it go on":
        m.c.resume("game", "T2", actor="anna")
        m.c.pause("game", "T2", "later again", actor="anna")
    with monkeypatch.context() as mp:
        mp.setattr(usage_hold, "why", lambda *a: "stopped" if what == "no model is free" else "")
        m.tick(5)
        assert m.task("T2")["state"] == S.PAUSED
    m.c.store.set_project_paused("game", False)
    m.tick()                                                          # what only waited goes on
    assert m.task("T2")["state"] == (S.QUEUED if what in ("the project is paused", "no model is free") else S.PAUSED)


def test_a_pause_of_an_order_lasts_until_the_order_ends(m):
    status, text = m.act("pause", "T2", order="o1")
    assert status == "applied" and "until the order ends" in text
    m.tick(400)
    assert m.task("T2")["state"] == S.PAUSED
    assert m.act("resume", "T2", order="o1")[0] == "applied" and m.task("T2")["state"] == S.QUEUED


def test_no_check_is_broken_off_and_by_itself_only_after_three_red_ones(m):
    m.c.store.update_task("game", "T1", state=S.VERIFYING)
    status, text = m.act("pause", "T1")
    assert status == "rejected" and "not broken off" in text
    assert m.ch.foundry.reports[-1]["result"]["wait"] is True
    assert "did not fail 3 times" in m.act("pause", "T2", yes="", alone=True)[1]
    for _ in range(3):
        m.c.store.transition("game", "T1", S.CHANGES_REQUIRED, {"verification_id": "v", "findings": ["red"]})
        m.c.store.update_task("game", "T1", state=S.VERIFYING)
    m.c.store.update_task("game", "T1", state=S.CHANGES_REQUIRED)
    assert m.act("pause", "T1", yes="", alone=True)[0] == "applied"


@pytest.mark.parametrize("keep", [False, True])
def test_a_pause_is_taken_back_or_kept(m, keep):
    m.act("pause", "T2", ref="a")
    m.n += 1
    from tests.coordinator.test_queue_control import send
    r = send(m.ch, OA.KIND, "T2", actor="anna", ref=f"r{m.n}", undo="a", by=ANNA, keep=keep)
    assert r["status"] == "applied"
    m.tick(5)
    assert m.task("T2")["state"] == (S.PAUSED if keep else S.QUEUED) and not m.task("T2")["data"].get("hold")


# ------------------------------------------------------------------ start

def test_it_starts_a_ready_sprint_on_a_free_slot(m):
    assert m.act("start", "T2", slot="slot-2", ref="a") == ("applied", f"T2 started on slot-2, on track {m.track()}")
    assert m.lanes() == [(m.track(), "running", "slot-2")]
    assert "has begun" in m.act("start", "T2")[1] or "cannot start" in m.act("start", "T2")[1]
    assert m.back("a")[0] == "applied" and m.task("T2")["state"] == S.PAUSED      # paused, never cancelled


@pytest.mark.parametrize("tid, says", [("X1", "cannot start now"), ("PT-1", "workstation-only"), ("T1", "has begun")])
def test_what_is_not_ready_does_not_start(m, tid, says):
    status, text = m.act("start", tid)
    assert status == "rejected" and says in text and m.lanes() == []


def test_a_seat_and_a_slot_are_needed(m, monkeypatch):
    with monkeypatch.context() as mp:
        mp.setattr(m.c.tracks, "max_agents", lambda: 0)
        assert m.act("start", "T2")[1] == "every seat is taken"
    assert "slot-9 is not free" in m.act("start", "T2", slot="slot-9")[1]
    from foundry_coordinator import slotfill
    with monkeypatch.context() as mp:
        mp.setattr(slotfill, "free_slots", lambda *a: [])
        assert m.act("start", "T2")[1] == "no slot is free" and m.ch.foundry.reports[-1]["result"]["wait"] is True


def test_a_planned_lane_goes_first(m, monkeypatch):
    from foundry_coordinator import lane_plans
    plan = [{"status": lane_plans.WAITING, "slot": "slot-1", "lane": "x", "sprints": ["X1"]}]
    with monkeypatch.context() as mp:
        mp.setattr(lane_plans, "_on", lambda P: True)
        mp.setattr(lane_plans, "plans", lambda c, P: plan)
        mp.setattr(lane_plans, "check", lambda c, P, p, free=None: ("it waits for T1", ""))
        assert "a planned lane waits for it" in m.act("start", "T2", slot="slot-1")[1]
        mp.setattr(lane_plans, "check", lambda c, P, p, free=None: ("", "slot-1"))
        assert "goes first" in m.act("start", "T2")[1]
        mp.setattr(lane_plans, "check", lambda c, P, p, free=None: ("it waits for T1", ""))
        assert "on slot-2" in m.act("start", "T2")[1]


def before_and_after(m):
    q, t = m.c.store.queue_entry("game", "T2"), m.task("T2")
    return q["deps"], q["approved_by"], q["track"], q["position"], t["state"], t["attempt"], t["sessions"]


@pytest.mark.parametrize("where", ["create", "start", "late"])
def test_a_start_that_fails_leaves_the_sprint_as_it_was(m, monkeypatch, where):
    was, real = before_and_after(m), m.c.tracks.start

    def no(*a, **k):
        raise TrackError("the disk is full")

    def late(P, name, actor="operator"):
        m.c.store.approve("game", "T2", [], actor, track=name)
        no()
    with monkeypatch.context() as mp:
        mp.setattr(m.c.tracks, "create" if where == "create" else "start", late if where == "late" else no)
        status, text = m.act("start", "T2")
    assert status == "rejected" and "stands as it did: the disk is full" in text
    assert before_and_after(m) == was and m.task("T2")["state"] == S.QUEUED
    assert all(x[1] == "stopped" for x in m.lanes()) and m.c.tracks.start == real
    assert m.act("start", "T2")[0] == "applied"                       # and it can start later


def test_a_sprint_a_person_cancelled_meanwhile_stays_cancelled(m, monkeypatch):
    real = m.c.tracks.create

    def slow(*a, **k):
        row = real(*a, **k)
        m.c.cancel("game", "T2", "not needed", actor="anna")
        return row
    with monkeypatch.context() as mp:
        mp.setattr(m.c.tracks, "create", slow)
        assert m.act("start", "T2")[0] == "rejected"
    assert m.task("T2")["state"] == S.CANCELLED


def test_a_start_that_a_stop_of_the_coordinator_cut_off_is_cleared(m, monkeypatch):
    was = before_and_after(m)
    with monkeypatch.context() as mp:
        mp.setattr(m.c.tracks, "start", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()))
        with pytest.raises(KeyboardInterrupt):
            OA.carry_out(m.c, m.P, {"payload": {"ref": "z", "act": "start", "target": "T2", "yes": ANNA, "seen": {
                "state": S.QUEUED, "move": OA.last_move(m.c.store, "game", "T2")}}})
    assert [x[1] for x in m.lanes()] == ["planned"]
    m.tick()
    assert [x[1] for x in m.lanes()] == ["stopped"] and before_and_after(m) == was
    assert OA._row(m.c.store, "z")["status"] == "refused"


def cut(m, monkeypatch, where, **more):
    """The coordinator stops in the middle of a pause."""
    real = m.c.hold

    def stops(*a, **k):
        if where == "after":
            real(*a, **k)
        raise KeyboardInterrupt
    a = {"payload": {"ref": "z", "act": "pause", "target": "T2", "yes": ANNA, "seen": {
        "state": S.QUEUED, "move": OA.last_move(m.c.store, "game", "T2")}, **more}}
    with monkeypatch.context() as mp:
        mp.setattr(m.c, "hold", stops)
        with pytest.raises(KeyboardInterrupt):
            OA.carry_out(m.c, m.P, a)
    return a


def test_a_pause_that_was_cut_off_ends_like_any_other(m, monkeypatch):
    cut(m, monkeypatch, "after")
    m.tick()
    assert OA._row(m.c.store, "z")["status"] == "done" and m.task("T2")["state"] == S.PAUSED
    m.tick(4)
    assert m.task("T2")["state"] == S.QUEUED


def test_sent_again_a_pause_that_was_cut_off_says_what_became_of_it(m, monkeypatch):
    a = cut(m, monkeypatch, "after", order="o")
    status, text, _ = OA.carry_out(m.c, m.P, a)
    assert status == "applied" and "until the order ends" in text
    a["payload"]["ref"] = "y"
    m.c.release_hold("game", "T2", actor="anna", note="")
    cut(m, monkeypatch, "before", ref="y")
    m.tick()
    assert OA._row(m.c.store, "y")["status"] == "refused" and m.task("T2")["state"] == S.QUEUED


def test_a_start_that_has_to_wait_after_all_says_so(m, monkeypatch):
    real = m.c.tracks.create

    def slow(*a, **k):
        row = real(*a, **k)
        m.c.store.set_project_paused("game", True)
        return row
    t = m.task("T2")
    with monkeypatch.context() as mp:
        mp.setattr(m.c.tracks, "create", slow)
        status, _, got = OA.carry_out(m.c, m.P, {"payload": {"ref": "z", "act": "start", "target": "T2", "yes": ANNA, "order": "o",
                                                             "seen": {"state": t["state"], "move": OA.last_move(m.c.store, "game", "T2")}}})
    assert status == "rejected" and got["wait"] is True


def test_a_start_that_went_half_way_says_where_to_look(m, monkeypatch):
    real = m.c.tracks.start

    def half(*a, **k):
        real(*a, **k)
        raise TrackError("the disk is full")
    with monkeypatch.context() as mp:
        mp.setattr(m.c.tracks, "start", half)
        status, text = m.act("start", "T2")
    [(name, state, _)] = m.lanes()
    assert status == "rejected" and state == "running" and f"look at its track {name}" in text and "stands as it did" not in text


# ------------------------------------------------------------------ move

def test_a_track_goes_to_another_slot_and_back(m):
    m.act("start", "T2", slot="slot-1")
    assert "not where it was" in m.moved(seen_slot="")[1]
    status, text = m.moved(ref="a")
    assert status == "applied" and "is on slot-2 now" in text and m.lanes()[0][2] == "slot-2"
    assert "on slot-2 already" in m.moved(seen_slot="slot-2")[1]
    assert m.back("a")[0] == "applied" and m.lanes()[0][2] == "slot-1"


def test_no_running_work_is_moved(m):
    assert "on no track" in m.moved("X1")[1]
    m.act("start", "T2", slot="slot-1")
    m.c.store.update_task("game", "T2", state=S.IMPLEMENTING)
    assert "not broken off for a move" in m.moved()[1]
    m.c.store.update_task("game", "T2", state=S.READY)
    m.c.hold("game", "T2", "anna", "mine", 0, actor="anna")
    assert "is held by anna" in m.moved()[1] and m.lanes()[0][2] == "slot-1"


def test_what_an_order_sends_says_whose_words_they_are(m):
    assert m.act("note", "T2", text="use the small map", order="o1")[0] == "applied"
    prompt, _ = m.c._with_operator_notes("game", "T2", "PROMPT", "ses1")
    assert "## Note from anna, sent by a standing order\nuse the small map" in prompt and OA.HEAD not in prompt


def test_nothing_is_looked_at_while_it_never_did_anything(m):
    OA.tick(m.c, m.P)
    assert m.c.store.q("SELECT name FROM sqlite_master WHERE name='owner_acts'") == [] and json.dumps(m.lanes()) == "[]"
