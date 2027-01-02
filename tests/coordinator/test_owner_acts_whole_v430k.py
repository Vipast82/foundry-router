"""The whole way of one act of the watching Owner: the router's own order, as it leaves, taken by the coordinator's own
poll and put into the gate, and the answer back. Both stores are real; only the web between them is left out."""
import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from foundry_coordinator import owner_acts as GATE, states as S
from foundry_coordinator.telemetry import TelemetryBridge
from foundry_router import access_kept, key_makers, users, owner_acts as OA, owner_orders as OO, owner_watch as OW
from foundry_router.config import AppConfig, ClientConfig, OwnerWatchProject
from foundry_router.control_center import ControlCenter
from foundry_router.db import Database
from tests.coordinator.test_owner_acts_v430k import ANNA, Gate
from tests.coordinator.test_queue_control import T1, T2, T3, order


class Web:
    """What the coordinator calls at the router, without the web between them."""
    def __init__(self, control):
        self.control = control

    def heartbeat(self, p):
        self.control.heartbeat(p, {"name": "coordinator"})

    def claim_actions(self, source_id, projects, limit=20):
        return self.control.claim(source_id, projects, [], limit)

    def action_status(self, action_id, source_id, status, detail, result=None):
        self.control.report(action_id, source_id, status, detail, result)


def router(path, clock, **settings):
    """The router's side of it: its database, its control center and the settings of one project."""
    db = Database(path / "router.db")
    cfg = AppConfig()
    cfg.users_auth.enabled = True
    cfg.clients = [ClientConfig(name="jane", key_hash="sha256:jane", scopes=["admin"])]
    cfg.owner_watch.projects["game"] = OwnerWatchProject(enabled=True, **settings)

    def save(mutate):
        raw = {"owner_watch": {"projects": {k: v.model_dump() for k, v in cfg.owner_watch.projects.items()}}}
        mutate(raw)
        cfg.owner_watch.projects = {k: OwnerWatchProject(**v) for k, v in raw["owner_watch"]["projects"].items()}
    svc = NS(db=db, control=ControlCenter(db, clock=clock), config_store=NS(config=cfg, save=save))
    users.store_svc(svc)
    for name, role in (("anna", "admin"), ("bea", "admin")):
        db.execute("INSERT OR IGNORE INTO users (name, role, enabled, pw_hash) VALUES (?,?,1,'x')", (name, role))
    key_makers.install(svc)
    OA.install(svc)
    OW.ensure(db)
    return svc


class Both(Gate):
    """The gate's side with three sprints that wait, and a router that it reports to."""
    def __init__(self, tmp_path):
        super().__init__(tmp_path, [T1, T2, T3])
        self.c.clock = lambda: time.time() + 7200                       # who queued them did so two hours ago
        self.join(tmp_path)

    def join(self, tmp_path):
        self.svc = router(tmp_path, lambda: self.c.clock(), acts={a: "ask" for a in OA.ACTS}, orders=True)
        self.ch.foundry = Web(self.svc.control)
        self.look = 0
        self.poll()

    def poll(self):
        """One round of the coordinator, and how the sprints stand after it, as the router has them."""
        self.ch.poll()
        db, store, P = self.svc.db, self.c.store, self.c.projects["game"]
        bridge = TelemetryBridge([P], store.path, None)
        for q in store.queue("game"):
            t = store.task("game", q["task_id"])
            notes = [{"action_id": m["action_id"], "status": m["status"]} for m in store.q(
                "SELECT * FROM operator_messages WHERE task_id=?", (t["task_id"],))]
            db.execute("INSERT OR REPLACE INTO cc_tasks (project_id, task_id, state, data) VALUES ('game',?,?,?)", (
                t["task_id"], t["state"], json.dumps({"queue": {"position": q["position"], "track": q["track"]},
                                                      "hold": bridge._task_obs(P, t, [], []).get("hold"),
                                                      "operator_messages": notes})))
            for h in store.history("game", t["task_id"]):
                if not db.query_one("SELECT 1 AS x FROM cc_transitions WHERE project_id='game' AND src_id=?", (h["id"],)):
                    db.execute("INSERT INTO cc_transitions (project_id, task_id, src_id, ts, from_state, to_state, actor, data) "
                               "VALUES ('game',?,?,?,?,?,?,'{}')", (h["task_id"], h["id"], h["ts"], h["from_state"],
                                                                    h["to_state"], h["actor"]))

    def says(self, do, target, detail=""):
        """A look that says this, and the newest row that came of it."""
        self.look += 1
        OA.propose(self.svc, "game", self.look, {"state": "done", "model": "m", "would": [
            {"do": do, "target": target, "detail": detail, "why": "y"}]})
        return self.newest()

    def newest(self):
        v = OA.view(self.svc, "game", False)
        x = max(v["asks"] + v["done"], key=lambda x: x["id"])
        assert x["status"] != "left", x
        return x

    def yes(self, i, by=ANNA):
        OA.decide(self.svc, "game", i, True, by, False)
        self.poll()
        return self.newest()


    def taken_back(self, i, by=ANNA, **more):
        """Through the router's own function, by its name: `.undo` stands for something else in tests."""
        take = vars(OA)["undo"]
        take(self.svc, "game", i, by, **more)


@pytest.fixture()
def w(tmp_path):
    return Both(tmp_path)


def test_a_move_in_the_queue_there_and_back(w):
    x = w.yes(w.says("reorder", "T3", "before T1")["id"])
    assert (x["status"], x["by"]) == ("done", "user:anna"), x
    assert order(w.c) == ["T3", "T1", "T2"]
    row = GATE._row(w.c.store, w.svc.db.query_one("SELECT ref FROM owner_acts")["ref"])
    assert (row["yes_by"], row["yes_way"], row["act"]) == ("user:anna", "page", "reorder")
    w.taken_back(x["id"])
    w.poll()
    assert w.newest()["status"] == "undone" and order(w.c) == ["T1", "T2", "T3"]


def test_a_note_reaches_the_next_session(w):
    x = w.yes(w.says("note", "T1", "look at the small map first")["id"])
    assert x["status"] == "done" and "look at the small map first" in w.c._with_operator_notes("game", "T1", "P", "s")[0]


def test_a_stopped_sprint_is_tried_again(w):
    w.block("T2")
    w.poll()
    x = w.yes(w.says("unblock", "T2")["id"])
    assert x["status"] == "done" and "Its own words when it stopped: a tool broke" in x["said"]
    assert w.task("T2")["state"] != S.BLOCKED


def test_a_key_of_a_persons_own_says_it_too_and_what_the_gate_refuses_comes_back(w):
    i = w.says("reorder", "T3", "before T1")["id"]
    w.c.move("game", "T2", 1, "anna")                                  # not reported yet
    x = w.yes(i, {"name": "jane", "way": "key"})
    assert x["status"] == "refused" and "not as it was" in x["said"] and order(w.c) == ["T2", "T1", "T3"]


@pytest.mark.parametrize("by", [{"name": "kilo", "way": "key"}, {"name": "user:", "way": "page"}, {"name": "jane", "way": "chat"}])
def test_a_yes_of_nobody_never_arrives(w, by):
    x = w.yes(w.says("reorder", "T3", "before T1")["id"], by)
    assert x["status"] == "lost" and order(w.c) == ["T1", "T2", "T3"]
    assert w.c.store.q("SELECT name FROM sqlite_master WHERE name='owner_acts'") == []


# ------------------------------------------------------------------ standing orders

def gives(w, when, *steps, by=ANNA):
    form = {"when": when, "steps": list(steps), "days": 2}
    OO.give(w.svc, "game", form, OO.check(w.svc, "game", form)["says"], by)


def minute(w, s=60):
    """One minute of the router, and then one round of the coordinator."""
    w.late = getattr(w, "late", 0) + s
    w.c.clock = lambda: time.time() + 7200 + w.late
    w.poll()
    OA.tick(w.svc, w.c.clock())
    w.poll()
    OA.tick(w.svc, w.c.clock())
    return OO.view(w.svc, "game", False)["orders"][0]


def test_an_order_pauses_moves_and_asks_at_its_end(w):
    gives(w, {"kind": "time", "at": int(w.c.clock())}, {"do": "pause", "sprints": ["T2"]},
          {"do": "reorder", "sprints": ["T3"], "before": "T1"})
    for _ in range(4):
        o = minute(w)
    assert o["status"] == "over" and [a["st"] for a in o["acts"]] == ["done", "done"], o
    t = w.task("T2")
    assert t["state"] == S.PAUSED and t["data"]["hold"]["owner"].startswith(GATE.HOLD + "order:") and order(w.c)[0] == "T3"
    minute(w, 5 * 3600)
    assert w.task("T2")["state"] == S.PAUSED                       # no timer ends it: a person is asked
    [q] = OA.view(w.svc, "game", False)["asks"]
    assert "standing order had paused" in q["says"] and w.yes(q["id"])["status"] == "done" and w.task("T2")["state"] == S.QUEUED


def test_an_order_does_not_touch_what_a_person_holds_and_says_so(w):
    gives(w, {"kind": "time", "at": int(w.c.clock())}, {"do": "pause", "sprints": ["T2"]})
    w.c.hold("game", "T2", "anna", "mine", 0, actor="anna")
    for _ in range(3):
        o = minute(w)
    assert o["status"] == "over" and o["acts"][0]["said"] == "it is paused already" and OA.view(w.svc, "game", False)["asks"] == []
    assert w.task("T2")["data"]["hold"]["owner"] == "anna"


def notes(w, tid="T1"):
    return [m["text"] for m in w.c.store.q("SELECT text FROM operator_messages WHERE task_id=?", (tid,))]


def now(w):
    return {"kind": "time", "at": int(w.c.clock())}


def resume(w, **more):
    """An act that came to the gate by another way than the router's own list."""
    w.look += 1
    t = w.task("T2")
    return GATE.carry_out(w.c, w.c.projects["game"], {"payload": {"ref": f"d{w.look}", "act": "resume", "target": "T2", "yes": ANNA, "seen": {
        "state": t["state"], "move": GATE.last_move(w.c.store, "game", "T2")}, **more}})


NOTE = {"do": "note", "sprints": ["T1"], "text": "be quick"}


def alone(w, act):
    w.svc.config_store.config.owner_watch.projects["game"].acts[act] = "alone"
    OA.ensure(w.svc.db)
    w.svc.db.execute("INSERT OR REPLACE INTO owner_acts_modes (project, act, mode, ts, by_who, model) VALUES ('game',?,"
                     "'alone',1,'x','m')", (act,))


def test_what_an_order_paused_only_the_order_lets_go_on(w):
    w.block("T3")
    w.poll()
    gives(w, now(w), {"do": "pause", "sprints": ["T2"]}, {"do": "reorder", "sprints": ["T1"], "before": "T3"})
    for _ in range(2):
        minute(w)
    hold = w.task("T2")["data"]["hold"]["owner"]
    assert hold.startswith(GATE.BY_ORDERS)
    alone(w, "resume")
    OA.propose(w.svc, "game", 1, {"state": "done", "model": "m", "would": [
        {"do": "resume", "target": "T2", "detail": "", "why": "y"}]})
    x = OA.view(w.svc, "game", False)["done"][0]
    assert (x["act"], x["status"], x["said"]) == ("resume", "left", "a standing order holds it")
    for more in ({"order": "another"}, {}):                            # and the gate says so itself
        status, text, _ = resume(w, **more)
        assert status == "rejected" and "a standing order holds T2" in text
    assert w.task("T2")["state"] == S.PAUSED
    assert resume(w, order=hold.removeprefix(GATE.BY_ORDERS))[0] == "applied"


@pytest.mark.parametrize("where", ["written", "stored", "fetched"])
def test_a_step_is_done_once_wherever_the_router_stops(w, monkeypatch, where):
    gives(w, now(w), NOTE)
    real = w.svc.control.owner_act

    def stops(*a, **k):
        if where != "written":
            real(*a, **k)
        if where == "fetched":
            w.poll()
        raise KeyboardInterrupt
    with monkeypatch.context() as m:
        m.setattr(w.svc.control, "owner_act", stops)
        with pytest.raises(KeyboardInterrupt):
            minute(w)
    for s in (60, 300, 300, 300, 300):
        o = minute(w, s)
    assert o["status"] == "over" and notes(w) == ["be quick"] and [a["st"] for a in o["acts"]] == ["done"]


def test_a_step_is_done_once_over_an_older_database(w):
    db = w.svc.db
    gives(w, now(w), {**NOTE, "text": "one"}, {**NOTE, "sprints": ["T2"], "text": "two"})
    before = db.query("SELECT * FROM owner_orders")
    for _ in range(4):
        o = minute(w)
    assert o["status"] == "over" and (notes(w), notes(w, "T2")) == (["one"], ["two"])
    db.execute("DELETE FROM owner_orders")
    for r in before:
        db.execute(f"INSERT INTO owner_orders ({', '.join(r)}) VALUES ({', '.join('?' * len(r))})", tuple(r.values()))
    db.execute("DELETE FROM owner_acts")
    db.execute("DELETE FROM cc_actions")
    for _ in range(4):
        o = minute(w)
    assert o["status"] == "over" and (notes(w), notes(w, "T2")) == (["one"], ["two"])


def test_a_step_that_was_done_at_a_later_try_is_known_to_an_older_database(w):
    w.c.store.add_operator_message(GATE.NOTE + "x", "game", "T1", "", "task", "next_session", GATE.ACTOR, "before it")
    gives(w, now(w), NOTE)
    before = w.svc.db.query("SELECT acts, status FROM owner_orders")[0]
    assert minute(w)["status"] == "stuck"                              # one note at a time
    w.c.store.mark_operator_messages([w.c.store.operator_message(GATE.NOTE + "x")["msg_id"]], "withdrawn", "", "taken back")
    OO.answer(w.svc, "game", 1, "again", ANNA)
    assert minute(w)["acts"][0]["st"] == "done" and notes(w) == ["before it", "be quick"]
    w.c.store.x("UPDATE operator_messages SET status='delivered'")
    w.svc.db.execute("UPDATE owner_orders SET acts=?, status=?", (before["acts"], before["status"]))
    w.svc.db.execute("DELETE FROM owner_acts")
    w.svc.db.execute("DELETE FROM cc_actions")
    for _ in range(2):
        o = minute(w)
    assert o["status"] == "over" and notes(w) == ["before it", "be quick"]


def copy(src, dst):
    a, b = sqlite3.connect(src), sqlite3.connect(dst)
    a.backup(b)
    a.close()
    b.close()


@pytest.mark.parametrize("how", ["restart", "by hand", "restore"])
def test_after_an_older_database_an_order_asks_and_after_a_restart_it_goes_on(w, tmp_path, how):
    db = w.svc.db.path
    gives(w, now(w), NOTE, {**NOTE, "sprints": ["T2"], "text": "two"})
    w.poll()
    copy(db, tmp_path / "older.db")
    OA.tick(w.svc, w.c.clock())
    w.poll()                                                            # the first step is done
    assert notes(w) == ["be quick"]
    if how != "restart":
        OO.answer(w.svc, "game", 1, "end", {"name": "user:anna"})       # ended, and the older copy does not know it
    w.svc.db.close()
    if how != "restart":
        for end in ("-wal", "-shm"):
            Path(str(db) + end).unlink(missing_ok=True)
        copy(tmp_path / "older.db", db)
    if how == "restore":
        (tmp_path / OO.COUNT).unlink()                                  # the router's own way needs no such file
    w.join(tmp_path)
    if how == "restore":
        access_kept.note(tmp_path, {"unread": []})
        access_kept.apply(w.svc, tmp_path)
    o = minute(w)
    if how != "restart":
        assert (o["status"], o["why"]) == ("stuck", OO.PUT_BACK) and minute(w)["status"] == "stuck"
        assert OO.view(w.svc, "game", True)["orders"][0]["why"] == OO.PUT_BACK
        OO.answer(w.svc, "game", 1, "again", ANNA)
    for _ in range(3):
        o = minute(w)
    assert o["status"] == "over" and (notes(w), notes(w, "T2")) == (["be quick"], ["two"])
    w.svc.db.close()
    w.join(tmp_path)                                                    # and it asks once only
    assert OO.view(w.svc, "game", False)["orders"][0]["status"] == "over"


def asked(w):
    return [(x["target"], x["status"]) for x in OA.view(w.svc, "game", False)["asks"]]


def back_to(w, rows):
    """The router's database as it was: its orders, and nothing of what became of them."""
    db = w.svc.db
    for t in ("owner_orders", "owner_acts", "cc_actions"):
        db.execute("DELETE FROM " + t)
    for r in rows:
        db.execute(f"INSERT INTO owner_orders ({', '.join(r)}) VALUES ({', '.join('?' * len(r))})", tuple(r.values()))


@pytest.mark.parametrize("how", ["from before the step", "without the order", "without the table"])
def test_what_an_order_paused_is_asked_about_over_an_older_database(w, how):
    gives(w, now(w), {"do": "pause", "sprints": ["T2"]}, NOTE)
    before = w.svc.db.query("SELECT * FROM owner_orders")
    while OO.view(w.svc, "game", False)["orders"][0]["acts"][0]["st"] != "done":
        minute(w)
    back_to(w, before if how == "from before the step" else [])
    if how == "without the table":
        for t in ("owner_orders", "owner_acts", "owner_acts_modes", "owner_acts_stop"):
            w.svc.db.execute("DROP TABLE " + t)
    for _ in range(3):
        w.poll()
        w.late += 60
        OA.tick(w.svc, w.c.clock())
    if how == "from before the step":
        o = OO.view(w.svc, "game", False)["orders"][0]
        assert o["status"] == "over" and o["acts"][0]["said"] == "it is paused already"
    assert asked(w) == [("T2", "asks")] and w.task("T2")["state"] == S.PAUSED
    assert w.yes(w.newest()["id"])["status"] == "done" and w.task("T2")["state"] == S.QUEUED
    w.late += 3600
    OA.tick(w.svc, w.c.clock())
    assert asked(w) == []


@pytest.mark.parametrize("then", ["it goes on", "it is ended"])
@pytest.mark.parametrize("where", ["before the pause", "before the hold", "after the hold"])
def test_the_coordinator_stops_in_the_middle_of_a_pause(w, monkeypatch, where, then):
    gives(w, now(w), {"do": "pause", "sprints": ["T2"]})
    real = w.c.hold

    def stops(*a, **k):
        if where == "before the hold":
            w.c.pause(a[0], a[1], a[3], actor=k["actor"])
        if where == "after the hold":
            real(*a, **k)
        raise KeyboardInterrupt
    with monkeypatch.context() as m:
        m.setattr(w.c, "hold", stops)
        with pytest.raises(KeyboardInterrupt):
            minute(w)
    if then == "it is ended":
        OO.answer(w.svc, "game", 1, "end", {"name": "user:anna"})
    for _ in range(3):
        o = minute(w, 90)
    if where == "before the pause" and then == "it goes on":
        assert o["status"] == "stuck" and "the coordinator stopped while it did this" in o["why"] and asked(w) == []
        OO.answer(w.svc, "game", 1, "again", ANNA)
        for _ in range(3):
            o = minute(w)
    assert o["status"] == "over"
    paused = where != "before the pause" or then == "it goes on"
    assert asked(w) == ([("T2", "asks")] if paused else [])
    assert w.task("T2")["state"] == (S.PAUSED if paused else S.QUEUED)
    if paused:
        assert o["acts"][0]["st"] == "done" and w.yes(w.newest()["id"])["status"] == "done"


def test_a_pause_from_a_look_that_was_cut_off_has_its_undo(w, monkeypatch):
    i, real = w.says("pause", "T2")["id"], w.c.hold

    def stops(*a, **k):
        real(*a, **k)
        raise KeyboardInterrupt
    with monkeypatch.context() as m:
        m.setattr(w.c, "hold", stops)
        with pytest.raises(KeyboardInterrupt):
            w.yes(i)
    w.c.clock = lambda: time.time() + 7200 + 90
    w.poll()
    x = w.newest()
    assert x["status"] == "done" and x["can_undo"]["name"] == "Let it go on" and x["can_keep"]


def test_a_pause_that_was_cut_off_and_is_a_persons_since_stays_theirs(w, monkeypatch):
    gives(w, now(w), {"do": "pause", "sprints": ["T2"]})
    real = w.c.hold

    def stops(*a, **k):
        real(*a, **k)
        raise KeyboardInterrupt
    with monkeypatch.context() as m:
        m.setattr(w.c, "hold", stops)
        with pytest.raises(KeyboardInterrupt):
            minute(w)
    GATE.kept_paused(w.c, "game", "T2", "mine now", "anna (control center)")
    for _ in range(3):
        minute(w, 90)
    t = w.task("T2")
    assert t["state"] == S.PAUSED and not t["data"].get("hold") and t["pause_reason"] == "mine now" and asked(w) == []


def test_only_a_hold_of_the_owners_is_reported(w):
    P = w.c.projects["game"]
    bridge = TelemetryBridge([P], w.c.store.path, None)
    w.c.hold("game", "T1", "anna", "mine", 0, actor="anna")
    w.c.hold("game", "T2", GATE.BY_ORDERS + "o", "x", 0, actor=GATE.ACTOR)
    seen = [bridge._task_obs(P, w.task(t), [], []) for t in ("T1", "T2", "T3")]
    assert ["hold" in o for o in seen] == [False, True, False] and seen[1]["hold"]["owner"] == GATE.BY_ORDERS + "o"


def test_a_start_that_was_cut_off_is_not_done(w, monkeypatch):
    i = w.says("reorder", "T3", "before T1")["id"]                      # (any act whose end is not known)
    with monkeypatch.context() as m:
        m.setattr(GATE, "_reorder", lambda c, P, tid, p, ref, now: GATE._write(c.store, ref, P.id, tid, "start", p, now) or 1 / 0)
        m.setattr(w.ch, "_report", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()))
        with pytest.raises(KeyboardInterrupt):
            w.yes(i)
    w.c.clock = lambda: time.time() + 7200 + 90
    w.poll()
    x = w.newest()
    assert x["status"] == "refused" and "outcome uncertain" in x["said"] and order(w.c) == ["T1", "T2", "T3"]


def test_who_pauses_by_hand_what_an_order_paused_is_not_asked(w):
    gives(w, now(w), {"do": "pause", "sprints": ["T2"]}, {**NOTE})
    while OO.view(w.svc, "game", False)["orders"][0]["acts"][0]["st"] != "done":
        minute(w)
    GATE.kept_paused(w.c, "game", "T2", "mine now", "anna (control center)")
    for _ in range(3):
        o = minute(w)
    assert o["status"] == "over" and asked(w) == [] and w.task("T2")["state"] == S.PAUSED


def test_a_question_ends_when_a_person_keeps_it_paused_and_a_no_holds(w):
    gives(w, now(w), {"do": "pause", "sprints": ["T2", "T3"]})
    for _ in range(4):
        minute(w)
    assert asked(w) == [("T3", "asks"), ("T2", "asks")]
    GATE.kept_paused(w.c, "game", "T3", "mine now", "anna (control center)")
    w.poll()
    [q] = OA.view(w.svc, "game", False)["asks"]
    OA.decide(w.svc, "game", q["id"], False, ANNA, False)
    minute(w, 40 * 86400)
    minute(w, 40 * 86400)
    assert asked(w) == [] and [w.task(t)["state"] for t in ("T2", "T3")] == [S.PAUSED, S.PAUSED]


def test_an_act_from_a_look_is_found_again_after_a_stop(w, monkeypatch):
    i, real = w.says("note", "T1", "look at the small map first")["id"], w.svc.control.owner_act

    def stops(*a, **k):
        real(*a, **k)
        raise KeyboardInterrupt
    with monkeypatch.context() as m:
        m.setattr(w.svc.control, "owner_act", stops)
        with pytest.raises(KeyboardInterrupt):
            w.yes(i)
        w.poll()
        assert w.newest()["status"] == "done"
        with pytest.raises(KeyboardInterrupt):
            w.taken_back(i)
    w.poll()
    minute_later = w.c.clock() + 600
    w.c.clock = lambda: minute_later
    assert w.newest()["status"] == "undone"


@pytest.mark.parametrize("name", ["agentsmith", "engineer", "plan-b", "repo-owner"])
def test_keep_it_paused_holds_whatever_the_persons_name_begins_with(w, name):
    x = w.yes(w.says("pause", "T2")["id"])
    w.taken_back(x["id"], {"name": name, "way": "key"}, keep=True)
    w.poll()
    t = w.task("T2")
    assert t["state"] == S.PAUSED and not t["data"].get("hold") and w.newest()["status"] == "kept"
    assert "not by the Owner" in resume(w)[1]


def test_who_pauses_it_again_by_hand_keeps_it_paused(w):
    w.yes(w.says("pause", "T2")["id"])
    assert GATE.kept_paused(w.c, "game", "T2", "r", "self_heal") is None
    assert GATE.kept_paused(w.c, "game", "T2", "r", "kilo (control center)") is None
    assert GATE.kept_paused(w.c, "game", "T2", "r", "agentsmith (control center)")["state"] == S.PAUSED
    assert not w.task("T2")["data"].get("hold")


def test_what_goes_by_itself_is_done_without_a_name(w):
    w.svc.config_store.config.owner_watch.projects["game"].acts["reorder"] = "alone"
    OA.ensure(w.svc.db)
    w.svc.db.execute("INSERT OR REPLACE INTO owner_acts_modes (project, act, mode, ts, by_who, model) VALUES ('game','reorder','alone',1,'x','m')")
    x = w.says("reorder", "T3", "before T1")
    assert x["status"] == "sent" and x["alone"] is True
    w.poll()
    assert w.newest()["status"] == "done" and order(w.c)[0] == "T3"
    assert w.c.store.q("SELECT yes_by FROM owner_acts")[0]["yes_by"] == ""
