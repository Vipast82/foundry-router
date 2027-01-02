"""What the watching Owner does without a question, the router's side: "by itself" (owner_acts.py) and a person's
standing orders (owner_orders.py). No model has a part in an order that runs; the gate's side is in
tests/coordinator/test_owner_acts_more_v430k.py and, both together, test_owner_acts_whole_v430k.py."""
import asyncio
import json
from types import SimpleNamespace as NS

import pytest

from foundry_coordinator import owner_acts as GATE
from foundry_router import client_auth, new_game, owner_chat, owner_acts as OA, owner_compare as OC, owner_orders as OO, owner_watch as OW
from foundry_router.chat_engine import ChatError
from tests.test_owner_acts_v430k import ALL, URL, Acts, draws, with_key
from tests.test_owner_door_v382 import BOSS, BOSS2, LIMITED, OPERATOR, door  # noqa: F401 (fixture)

DAY = 86400
WAITS = ("no free slot", {"act": "start", "wait": True})


class Orders(Acts):
    """Both kinds are switched on, and the coordinator can do all of it."""
    features = [OA.FEATURE, OA.MORE]

    def begin(self, acts=None, orders=True, **more):
        super().begin(acts=acts, orders=orders, **more)
        self.board, self.tracks = {"seats": [], "orders": []}, {"tracks": [
            {"name": "side", "state": "running", "slot": "slot-1", "sprints": [{"task_id": "T-1"}]},
            {"name": "old", "state": "merged", "slot": "slot-2", "sprints": []}]}
        self.now += 600                                  # T-1 has stood still for longer than a passing stop
        self.beat()
        return self

    def post(self, path, body=None, key=BOSS2):
        s, h = self.door.login(key)
        return s.post(URL + "/order" + path, headers=h, json={"project": "proj", **(body or {})})

    def shown(self, when, *steps, days=7):
        r = self.post("/show", {"form": {"when": when, "steps": list(steps), "days": days}})
        assert r.status_code == 200, r.text
        return r.json()

    def odd(self, when, *steps, days=7):
        r = self.post("/show", {"form": {"when": when, "steps": list(steps), "days": days}})
        assert r.status_code == 400, r.text
        return r.json()["error"]

    def give(self, when, *steps, days=7, key=BOSS2):
        got = self.shown(when, *steps, days=days)
        r = self.post("", {"form": got["form"], "says": got["says"]}, key)
        assert r.status_code == 200, r.text
        return self.order()

    def order(self, i=None):
        rows = self.page()["orders"]["orders"]
        return next(o for o in rows if i in (None, o["id"]))

    def answer(self, do, key=BOSS2, i=None):
        r = self.post("/answer", {"id": i or self.order()["id"], "do": do}, key)
        assert r.status_code == 200, r.text
        return self.order(i)

    def minute(self, s=60):
        """The router's own minute, and what it hands the coordinator then."""
        self.now += s
        self.beat()
        OA.tick(self.svc, self.now)
        return self.claim()

    def did(self, a, status="applied", detail="it is done", result=None, to=""):
        self.svc.control.report(a["action_id"], "coordinator:ws", status, detail, result)
        if to:
            tid = a["payload"]["target"]
            self.move(tid, OA._task(self.db, "proj", tid)["state"], to, GATE.ACTOR)
            if to == "PAUSED":                           # as the coordinator reports it
                self.sprint(tid, to, hold={"owner": GATE.BY_ORDERS + a["payload"]["order"], "set_ts": self.now})


@pytest.fixture()
def b(door):  # noqa: F811
    OW.RUNNING.clear()
    yield Orders(door)
    OW.RUNNING.clear()


DONE = {"kind": "done", "sprint": "S-1"}
NOTE = {"do": "note", "sprints": ["S-2"], "text": "be quick"}


# ------------------------------------------------------------------ by itself

def good(b, act, n=OA.CASES, model="qwen-local", outcome="same"):
    """So many counted cases in the comparison."""
    OC.ensure(b.db)
    for _ in range(n):
        b.db.execute("INSERT INTO owner_compare_cases (project, rule, act, model, outcome, done) VALUES ('proj',?,?,?,?,?)",
                     (OC.RULE, act, model, outcome, b.now))


def switch(b, key=BOSS2, **acts):
    s, h = b.door.login(key)
    return s.put(URL + "/settings", headers=h, json={"project": "proj", "acts": {**ALL, **acts}})


def alone(b, act="reorder"):
    b.begin(orders=False)
    good(b, act)
    b.now += OA.WEEKS_S + 60
    b.beat()
    r = switch(b, **{act: "alone"})
    assert r.status_code == 200, r.text


def test_by_itself_needs_two_weeks_and_enough_good_cases(b):
    b.begin(orders=False)
    good(b, "reorder", OA.CASES - 1)
    r = switch(b, reorder="alone")
    assert r.status_code == 409 and "more days" in r.json()["error"] and "1 more good cases" in r.json()["error"]
    b.now += OA.WEEKS_S + 60
    b.beat()
    assert switch(b, reorder="alone").status_code == 409
    good(b, "reorder", 1)
    good(b, "start", OA.CASES, model="another")                        # another model's do not count
    assert switch(b, start="alone").status_code == 409
    good(b, "reorder", 1, outcome="different")
    assert "went another way" in switch(b, reorder="alone").json()["error"]
    b.now += OA.WEEKS_S + 60
    b.beat()
    assert b.page()["acts"]["ready"]["reorder"]["ok"] is True
    assert switch(b, reorder="alone").status_code == 200 and switch(b, unblock="alone").status_code == 400
    assert OW.setting(b.svc, "proj").acts["reorder"] == "alone"


def test_only_a_person_lets_it_go_by_itself(b):
    b.begin(orders=False)
    good(b, "reorder")
    b.now += OA.WEEKS_S + 60
    b.beat()
    r = switch(b, with_key(b, "house", "admin", "inference"), reorder="alone")
    assert r.status_code == 403 and "only a person" in r.json()["error"]


def test_what_goes_by_itself_says_that_nobody_said_yes(b):
    alone(b)
    b.say(("reorder", "S-3", "before S-1"), ("unblock", "T-1", ""))
    assert [x["act"] for x in b.asks()] == ["unblock"]
    [a] = b.claim()
    assert a["payload"]["alone"] is True and "yes" not in a["payload"] and a["payload"]["act"] == "reorder"
    b.told(a)
    d = b.page()["acts"]["done"][0]
    assert d["status"] == "done" and d["alone"] is True and d["by"] == ""


def test_switched_back_to_ask_while_it_is_on_its_way_it_does_not_go(b):
    alone(b)
    b.say(("reorder", "S-3", "before S-1"))
    assert switch(b).status_code == 200
    assert b.claim() == [] and b.page()["acts"]["done"][0]["said"] == "it was switched off"


def test_over_its_limits_or_with_another_model_it_asks(b):
    alone(b)
    for n in range(OA.IN_HOUR):
        b.db.execute("INSERT INTO owner_acts (ref, project, act, target, ts, status, alone, by_ts) VALUES (?,'proj','note',?,?,'done',1,?)",
                     (f"r{n}", f"X-{n}", b.now, b.now))
    b.say(("reorder", "S-3", "before S-1"))
    assert [x["act"] for x in b.asks()] == ["reorder"] and b.claim() == []
    assert OA._alone(b.svc, "proj", OW.setting(b.svc, "proj"), "reorder", "S-2", "another", b.now + 2 * DAY) is False
    assert OA._alone(b.svc, "proj", OW.setting(b.svc, "proj"), "reorder", "S-2", "qwen-local", b.now + 2 * DAY) is True


def test_an_undo_makes_it_ask_again(b):
    alone(b)
    b.say(("reorder", "S-3", "before S-1"))
    b.told(b.claim()[0])
    b.ok("/undo", {"id": b.page()["acts"]["done"][0]["id"]})
    b.told(b.claim()[0])
    v = b.page()
    assert v["settings"]["acts"]["reorder"] == "ask" and "took one back" in v["acts"]["modes"]["reorder"]["why"]
    assert switch(b, reorder="alone").status_code == 409                  # and the two weeks begin anew


def test_a_pause_of_the_owners_can_be_kept(b):
    b.begin(orders=False)
    b.done(("pause", "S-1", ""))
    b.move("S-1", "READY", "PAUSED", GATE.ACTOR)
    [x] = [x for x in b.page()["acts"]["done"] if x["act"] == "pause"]
    assert x["says"] == "Pause S-1 for 4 hours?" and x["can_keep"] is True
    b.ok("/undo", {"id": x["id"], "keep": True})
    [a] = b.claim()
    assert a["payload"]["keep"] is True and a["payload"]["by"] == {"name": "boss2", "way": "key"}
    b.told(a)
    assert b.page()["acts"]["done"][0]["status"] == "kept"


def test_an_older_coordinator_is_not_asked_for_the_newer_acts(b):
    b.features = [OA.FEATURE]
    b.begin(orders=False)
    b.beat()
    b.say(("pause", "S-1", ""), ("note", "S-1", "be quick"))
    assert [x["act"] for x in b.asks()] == ["note"]


# ------------------------------------------------------------------ what an order may say

def test_it_is_read_back_in_codes_own_words(b):
    b.begin()
    got = b.shown({"kind": "done", "sprint": "s-1"}, {"do": "pause", "sprints": ["t-1"]},
                  {"do": "start", "next": 2, "slot": ""}, {"do": "note", "sprints": ["S-3"], "text": " be   quick "}, days=3)
    assert got["says"] == ["When S-1 is done and merged:", "1. Pause T-1, until the order ends.",
                           "2. Start S-2 and S-3 on free slots.", "3. Give the next session of S-3 this note: \"be quick\".",
                           "One after the other. It ends when all is done, and after 3 days at the latest."]
    assert got["at_once"] is False and got["form"]["steps"][1]["sprints"] == ["S-2", "S-3"]
    assert b.shown({"kind": "stopped", "sprint": "T-1"}, NOTE)["at_once"] is True
    assert b.db.query("SELECT name FROM sqlite_master WHERE name='owner_orders'") == []          # nothing is kept


@pytest.mark.parametrize("when, step, days, says", [
    ({"kind": "done", "sprint": "S-77"}, NOTE, 7, "S-77 is no sprint"), ({"kind": "unclear"}, NOTE, 7, "not clear what"),
    ({"kind": "done"}, NOTE, 7, "no sprint"), ({"kind": "time", "at": 5}, NOTE, 7, "next 14 days"), (DONE, NOTE, 15, "1 to 14"),
    (DONE, {"do": "publish", "sprints": ["S-2"]}, 7, "publish is not something"), (DONE, {"do": "note", "sprints": ["S-2"]}, 7, "1 to 400"),
    (DONE, {"do": "pause", "sprints": []}, 7, "does not say which sprint"), (DONE, {"do": "start", "next": 9}, 7, "1 to 5"),
    (DONE, {"do": "pause", "sprints": ["S-2"], "next": 2}, 7, "goes with start alone"), (DONE, {**NOTE, "force": True}, 7, "not known here: force"),
    (DONE, {"do": "reorder", "sprints": ["S-3"]}, 7, "no sprint"), (DONE, {"do": "reorder", "sprints": ["S-3"], "before": "S-3"}, 7, "another sprint"),
    (DONE, {"do": "move", "sprints": ["T-1"]}, 7, "to which slot"), (DONE, {"do": "start", "sprints": ["S-2"], "slot": "slot-9"}, 7, "no slot"),
    (DONE, {"do": "pause", "sprints": ["S-2"], "slot": "slot-1"}, 7, "a slot goes with"),
    (DONE, {"do": "unblock", "sprints": ["S-1", "S-2", "S-3", "T-1", "S-1", "S-2"]}, 7, "at most 5")])
def test_what_it_does_not_understand_it_names_and_never_guesses(b, when, step, days, says):
    b.begin()
    assert says in b.odd(when, step, days=days)


def test_only_what_is_switched_on_goes_into_an_order(b):
    b.begin(acts={"note": "ask"})
    assert "switched off" in b.odd(DONE, {"do": "pause", "sprints": ["S-2"]})
    b.begin(orders=False)
    r = b.post("/show", {"form": {"when": DONE, "steps": [NOTE], "days": 7}})
    assert r.status_code == 409 and "switched off" in r.json()["error"] and "orders" not in b.page()


# ------------------------------------------------------------------ who gives it

def test_a_person_says_yes_to_the_very_words_that_were_shown(b):
    b.begin()
    got = b.shown(DONE, NOTE)
    r = b.post("", {"form": got["form"], "says": [*got["says"][:-1], "x"]})
    assert r.status_code == 409 and "reads otherwise" in r.json()["error"]
    r = b.post("", {"form": got["form"], "says": got["says"]}, with_key(b, "kilo-box", "admin"))
    assert r.status_code == 403 and "only a person" in r.json()["error"] and b.page()["orders"]["orders"] == []
    o = b.give(DONE, NOTE, key=OPERATOR)
    assert o["by"].endswith("-op") and o["status"] == "waits"


def test_any_who_may_write_ends_it_and_only_a_person_lets_it_go_on(b):
    b.begin()
    i = b.give(DONE, NOTE)["id"]
    b.move("S-1", "READY", "CANCELLED")
    b.minute()
    assert b.order()["status"] == "stuck" and "was cancelled" in b.order()["why"]
    tool = with_key(b, "kilo-box", "operator")
    assert b.post("/answer", {"id": i, "do": "again"}, tool).status_code == 403
    assert b.post("/answer", {"id": i, "do": "more"}).status_code == 400
    assert b.answer("end", tool)["status"] == "over" and b.post("/answer", {"id": i, "do": "again"}).status_code == 409


NOW = {"kind": "stopped", "sprint": "T-1"}


def change(b, name, **more):
    def mutate(raw):
        row = next(c for c in raw["clients"] if c["name"] == name)
        raw["clients"].remove(row) if more.get("gone") else row.update(more)
    b.svc.config_store.save(mutate)


@pytest.mark.parametrize("more", [{"gone": True}, {"enabled": False}, {"scopes": ["operator"]}, {"projects": ["proj"]},
                                  {"projects": ["other"]}, {"scopes": ["admin", "inference"]}])
def test_it_stops_when_the_key_that_gave_it_is_gone_or_was_changed(b, more):
    b.begin()
    b.give(DONE, NOTE)
    b.move("S-1", "READY", "COMPLETE")
    me = client_auth._client.set({"client_id": "boss"})                 # a person does it
    try:
        change(b, "boss2", **more)
    finally:
        client_auth._client.reset(me)
    s, h = b.door.login(BOSS)
    assert b.minute() == [] and b.minute() == []
    o = OO.view(b.svc, "proj", False)["orders"][0]
    assert (o["status"], o["why"]) == ("stuck", OO.NOT_ANY_MORE)
    i = o["id"]
    r = s.post(URL + "/order/answer", headers=h, json={"project": "proj", "id": i, "do": "again"})
    assert r.status_code == 200, r.text                                  # another person lets it go on, in their name
    [a] = b.minute()
    assert a["payload"]["yes"] == {"name": "boss", "way": "key"}


def test_it_stops_when_the_account_that_gave_it_may_not_say_yes_any_more(b):
    b.begin()
    svc = b.svc
    svc.config_store.save(lambda raw: raw.setdefault("users_auth", {}).update(enabled=True))
    me = client_auth._client.set({"client_id": "boss2"})
    try:
        for name in ("ada", "jane"):
            svc.users.save({"name": name, "role": "admin", "password": "a long pass word 2"}, False)
        by = {"name": "user:jane", "way": "page"}
        assert OA.stands(svc, "proj", by) == "admin"
        form = {"when": DONE, "steps": [NOTE], "days": 7}
        OO.give(svc, "proj", form, OO.check(svc, "proj", form)["says"], by)
        b.move("S-1", "READY", "COMPLETE")
        svc.users.save({"name": "jane", "enabled": False}, False)
        assert OA.stands(svc, "proj", by) == ""
        svc.users.save({"name": "jane", "enabled": True, "role": "user"}, False)
        assert OA.stands(svc, "proj", by) != "admin"
    finally:
        client_auth._client.reset(me)
    assert b.minute() == []
    o = OO.view(svc, "proj", False)["orders"][0]
    assert (o["status"], o["why"]) == ("stuck", OO.NOT_ANY_MORE)


def test_stop_leaves_the_question_at_the_end_of_an_order(b):
    b.begin()
    b.give(NOW, {"do": "pause", "sprints": ["S-2"]})
    [a] = b.minute()
    b.did(a, to="PAUSED")
    b.minute()
    [q] = b.asks()
    b.ok("/stop", {"stop": True})
    assert [x["id"] for x in b.asks()] == [q["id"]] and b.send("", {"id": q["id"], "yes": True}).status_code == 409
    b.ok("/stop", {"stop": False})
    b.ok("", {"id": q["id"], "yes": True})
    assert b.claim()[0]["payload"]["act"] == "resume"


def test_what_goes_without_a_question_needs_a_coordinator_that_knows_it(b):
    alone(b)
    b.features = [OA.FEATURE]
    b.beat()
    b.say(("reorder", "S-3", "before S-1"))
    assert b.claim() == [] and [x["act"] for x in b.asks()] == ["reorder"]       # it asks instead
    OW.save(b.svc, "proj", {"orders": True}, "boss2")
    b.give(NOW, NOTE)
    assert b.minute() == [] and "needs an update" in b.order()["why"] and b.order()["status"] == "runs"


def test_a_look_is_told_each_act_once():
    cfg = NS(enabled=True, acts={"reorder": "alone", "note": "ask", "pause": "off"})
    at_once, asked = OA.words(cfg).split("One exception")
    assert "reorder (" in at_once and "reorder" not in asked and "note (" in asked and "note" not in at_once
    cfg.acts = {"reorder": "alone"}
    assert "One exception" not in OA.words(cfg)


def test_who_moves_it_back_by_hand_makes_it_ask_again(b):
    alone(b)
    b.say(("reorder", "S-3", "before S-1"))
    [a] = b.claim()
    b.did(a)
    b.now += 600
    b.db.execute("INSERT INTO cc_actions (action_id, idem_key, actor, kind, project_id, task_id, payload, status, created_ts) "
                 "VALUES ('m','m','anna','queue_reorder','proj','S-3','{}','applied',?)", (b.now,))
    b.page()
    assert OW.setting(b.svc, "proj").acts["reorder"] == "ask" and "moved it within the hour" in b.page()["acts"]["modes"]["reorder"]["why"]


def test_a_yes_to_what_stopped_again_is_no_good_case(b):
    b.begin(orders=False)
    OA.ensure(b.db)
    for i, became in enumerate(("Two hours later it was IMPLEMENTING.", "Two hours later it had stopped again (BLOCKED).", None)):
        b.db.execute("INSERT INTO owner_acts (ref, project, act, target, model, status, by_who, became, ts) VALUES "
                     "(?,'proj','start','S-1','qwen-local','done','boss2',?,?)", (f"g{i}", became, b.now))
    assert OA.enough(b.svc, "proj", "start")["good"] == 2


def test_the_chat_knows_what_is_open(b):
    b.begin()
    assert OA.told(b.svc, "proj", False) == ""
    b.give(DONE, NOTE)
    b.minute()
    said = OA.told(b.svc, "proj", False)
    assert "be quick" in said and "until S-1 is done" in said and "<<<DATA" in said
    assert said in owner_chat._question(b.svc, "proj", "What does my order wait for?", False, 0)[1]


# ------------------------------------------------------------------ it runs

def test_it_waits_then_does_one_step_at_a_time_and_ends(b):
    b.begin()
    b.give(DONE, {"do": "pause", "sprints": ["S-2"]}, {"do": "start", "sprints": ["S-3"]})
    asked = len(b.asked)
    assert b.minute() == [] and "until S-1 is done" in b.order()["why"]
    b.move("S-1", "READY", "COMPLETE")
    [a] = b.minute()
    p = a["payload"]
    assert (p["act"], p["target"], p["yes"]) == ("pause", "S-2", {"name": "boss2", "way": "key"}) and p["order"]
    assert b.minute() == [] and b.order()["status"] == "runs"             # the next only when this is done
    b.did(a, to="PAUSED")
    [a] = b.minute()
    assert (a["payload"]["act"], a["payload"]["target"]) == ("start", "S-3")
    b.did(a, to="IMPLEMENTING")
    assert b.minute() == []
    o = b.order()
    assert (o["status"], o["why"]) == ("over", "all is done") and [x["st"] for x in o["acts"]] == ["done", "done"]
    [q] = b.asks()                                                        # what it paused stays so, and it asks
    assert q["says"] == "Let S-2 go on, which a standing order had paused?" and len(b.asked) == asked
    b.ok("", {"id": q["id"], "yes": True})
    assert b.claim()[0]["payload"]["act"] == "resume"


def test_what_has_to_wait_is_tried_again_and_what_fails_stops_it(b):
    b.begin()
    b.give({"kind": "stopped", "sprint": "T-1"}, {"do": "start", "sprints": ["S-3"]}, NOTE)
    [a] = b.minute()
    b.did(a, "rejected", *WAITS)
    assert b.minute() == [] and "no free slot" in b.order()["why"]
    [a2] = b.minute(OO.AGAIN_S)
    assert a2["payload"]["ref"] != a["payload"]["ref"]                    # a number of its own at every try
    b.did(a2, "rejected", "it has begun already", {"act": "start"})
    assert b.minute() == [] and b.minute(OO.AGAIN_S) == []
    o = b.order()
    assert o["status"] == "stuck" and "begun already" in o["why"] and o["can_leave_out"] is True
    assert "A standing order stopped" in OW.small(b.svc, ["proj"], False)[0]["asks"][0]["text"]
    b.answer("out")
    [a] = b.minute()
    assert a["payload"]["act"] == "note" and a["payload"]["text"] == "be quick"


def test_a_lost_one_is_sent_again_and_stop_acting_holds_it(b):
    b.begin()
    b.give({"kind": "stopped", "sprint": "T-1"}, NOTE)
    b.now += 60
    OA.tick(b.svc, b.now)
    b.ok("/stop", {"stop": True})
    assert b.claim() == [] and b.minute(OO.AGAIN_S) == [] and b.minute(OO.AGAIN_S) == []
    assert "Stop acting" in b.order()["why"]
    b.ok("/stop", {"stop": False})
    [a] = b.minute(OO.AGAIN_S)
    b.did(a)
    b.minute()
    assert b.order()["status"] == "over"


def test_what_is_so_already_is_no_failure(b):
    b.begin()
    b.move("S-2", "READY", "PAUSED", "operator")
    b.give({"kind": "stopped", "sprint": "T-1"}, {"do": "pause", "sprints": ["S-2"]}, {"do": "resume", "sprints": ["S-3"]})
    assert b.minute() == []
    o = b.order()
    assert o["status"] == "over" and [x["said"] for x in o["acts"]] == ["it is paused already", "it is not paused"]
    assert b.asks() == []                                                 # a person's pause is not asked about


def test_after_its_last_day_nothing_more_is_done(b):
    b.begin()
    b.give(DONE, NOTE, days=1)
    b.move("S-1", "READY", "COMPLETE")
    assert b.minute(DAY + 60) == [] and b.order()["status"] == "over" and "last day" in b.order()["why"]


def test_switched_off_it_stops_and_says_so(b):
    b.begin()
    b.give({"kind": "stopped", "sprint": "T-1"}, NOTE, NOTE)
    [a] = b.minute()
    b.did(a)
    OW.save(b.svc, "proj", {"orders": False}, "boss2")
    assert b.minute() == [] and "switched off" in b.order()["why"]


def test_a_restart_between_writing_and_sending_sends_it_once(b, monkeypatch):
    b.begin()
    b.give({"kind": "stopped", "sprint": "T-1"}, NOTE)
    b.now += 60
    with monkeypatch.context() as m:
        m.setattr(OA, "_send", lambda *a, **k: 1 / 0)                     # written down, and then the router stopped
        OA.tick(b.svc, b.now)
    assert b.claim() == []
    got = [a for _ in range(5) for a in b.minute(OO.AGAIN_S)]
    assert len({a["payload"]["ref"] for a in got}) == 1                   # (offered again only to hear what became of it)
    b.did(got[0])
    b.minute()
    assert b.order()["status"] == "over" and b.minute(OO.AGAIN_S) == []


def test_a_sprint_on_a_track_is_done_when_the_track_is_merged(b):
    b.begin()
    b.give({"kind": "done", "sprint": "T-1"}, NOTE)
    b.move("T-1", "BLOCKED", "COMPLETE")
    assert b.minute() == [] and "until its track side is merged" in b.order()["why"]
    b.tracks["tracks"][0]["state"] = "merged"
    assert len(b.minute()) == 1


def test_its_rows_go_with_the_project_and_a_name_with_its_user(b):
    b.begin()
    b.give(DONE, NOTE)
    assert {"owner_orders", "owner_acts_modes"} <= set(new_game.DATA_TABLES)
    b.db.execute("UPDATE owner_orders SET by_who='user:ada'")
    OA.user_gone(b.db, "ada")
    o = b.order()
    assert o["by"] == "user:" and o["status"] == "stuck" and "no user any more" in o["why"]
    OA.project_gone(b.db, "proj")
    assert b.db.query("SELECT * FROM owner_orders") == [] and b.db.query("SELECT * FROM owner_acts_modes") == []


# ------------------------------------------------------------------ a person's own words

def reads(b, monkeypatch, answer, text, key=BOSS2):
    """One reading, with this answer of the picked model."""
    from foundry_router import owner_chat
    got = []

    async def ask(svc, backend, model, paid, messages, final, tokens, chat, form):
        got.append({"messages": messages, "form": form})
        return NS(content=json.dumps(answer))
    with monkeypatch.context() as m:
        m.setattr(OW, "_ask", ask)
        m.setattr(OW, "picked", lambda svc, cfg: ([("box", "qwen-local")], ""))
        m.setattr(owner_chat, "_may", lambda *a: None)
        try:
            return asyncio.run(OO.read(b.svc, "proj", text, 60)), got
        except ChatError as e:
            return str(e), got


def empty(**more):
    return {"do": "pause", "sprints": [], "next": 0, "running": False, "before": "", "slot": "", "text": "", **more}


def test_words_become_a_form_that_is_checked_like_any_other(b, monkeypatch):
    b.begin()
    words = "When S-1 is done pause S-2, and tell S-3: be quick"
    got, asked = reads(b, monkeypatch, {"when": {"kind": "done", "sprint": "s-1", "at": ""}, "days": 7, "unclear": "", "steps": [
        empty(sprints=["S-2"]), empty(do="note", sprints=["S-3"], text="be quick")]}, words)
    assert got["says"][1:3] == ["1. Pause S-2, until the order ends.", "2. Give the next session of S-3 this note: \"be quick\"."]
    assert len(asked) == 1 and asked[0]["form"] is OO.FORM and words in asked[0]["messages"][1]["content"]
    assert b.page()["orders"]["orders"] == []


@pytest.mark.parametrize("more, says", [
    ({"unclear": "Which sprint is the map?"}, "Which sprint is the map?"),
    ({"steps": [empty(do="something else", sprints=["S-2"])]}, "not something the Owner may do"),
    ({"steps": [empty(do="note", sprints=["S-2"], text="delete it all")]}, "not in your own words"),
    ({"when": {"kind": "time", "sprint": "", "at": "soon"}}, "time is not clear")])
def test_what_is_not_clear_makes_no_order(b, monkeypatch, more, says):
    b.begin()
    got, _ = reads(b, monkeypatch, {"when": {"kind": "done", "sprint": "S-1", "at": ""}, "days": 7, "unclear": "",
                                    "steps": [empty(sprints=["S-2"])], **more}, "do the thing with the map")
    assert says in got


def test_only_an_admin_lets_a_model_read(b):
    b.begin()
    assert b.post("/read", {"text": "pause it all"}, LIMITED).status_code == 403


# ------------------------------------------------------------------ the page

def test_the_switches_say_when_by_itself_can_be_picked(b):
    b.begin()
    [html] = draws(f"const v = {json.dumps(b.page())}; say([A.settingsHtml(v)]);")
    assert html.count('value="alone" disabled') == len(OA.ACTS) - 1 and "It always asks." in html
    assert "more good cases" in html and 'id="ow-orders" checked' in html
    good(b, "reorder")
    b.now += OA.WEEKS_S + 60
    b.beat()
    v = b.page()
    html, shut = draws(f"const v = {json.dumps(v)}; say([A.settingsHtml(v), A.settingsHtml({{...v, cannot: 'x'}})]);")
    assert html.count('value="alone" disabled') == len(OA.ACTS) - 2 and "Enough to let it go by itself." in html
    assert shut.count('value="alone" disabled') == len(OA.ACTS) - 1


def test_an_order_stands_on_the_card_and_in_the_drawer(b):
    evil = "<img src=x onerror=alert(1)>"
    b.begin()
    b.give({"kind": "stopped", "sprint": "T-1"}, {**NOTE, "text": evil})
    card, drawer = draws(f"const v = {json.dumps(b.page())}; say([W.cardHtml(v), W.drawerHtml(v, 'proj')]);")
    assert "When T-1 has stopped:" in card and "&lt;img" in card and "<img" not in card + drawer
    assert 'data-oa-order="end:1"' in card and "data-oa-order=\"again" not in card and "Give a standing order" in drawer
    b.did(b.minute()[0], "rejected", "it is held", {"act": "note"})
    b.minute()
    v = b.page()
    card, shut = draws(f"const v = {json.dumps(v)}; say([W.cardHtml(v), W.cardHtml({{...v, cannot: 'why'}})]);")
    assert "it is held" in card and 'data-oa-order="again:1"' in card and 'data-oa-order="out:1"' in card
    assert "data-oa-order=\"again" not in shut and 'data-oa-order="end:1"' in shut and "You cannot answer" in shut


def test_the_form_sends_of_each_step_what_belongs_to_it(b):
    b.begin()
    out = draws("""const f = {kind: "done", sprint: " S-1 ", days: "3", steps: [{do: "pause", running: true, sprints: "S-9", text: "x"},
        {do: "start", next: "2", sprints: "S-9"}, {do: "start", sprints: "S-3", slot: "slot-1"}, {do: "note", sprints: "S-1, S-2", text: "t", before: "S-3"},
        {do: "reorder", sprints: "S-3", before: "S-1"}]};
      const got = A.formOf(f); say([got, A.formOf(A.filled({form: {when: {kind: "time", sprint: "", at: 1800000000}, days: 2, steps: [{do: "note", sprints: ["S-1"], text: "t", before: "", slot: ""}]}}, ""))]);""")
    assert out[0] == {"when": {"kind": "done", "sprint": "S-1"}, "days": 3, "steps": [
        {"do": "pause", "running": True}, {"do": "start", "next": 2}, {"do": "start", "sprints": ["S-3"], "slot": "slot-1"},
        {"do": "note", "sprints": ["S-1", "S-2"], "text": "t"}, {"do": "reorder", "sprints": ["S-3"], "before": "S-1"}]}
    assert out[1] == {"when": {"kind": "time", "at": 1800000000}, "days": 2, "steps": [{"do": "note", "sprints": ["S-1"], "text": "t"}]}
    b.shown(out[0]["when"], *[s for s in out[0]["steps"] if not s.get("running")], days=3)


def test_the_form_is_drawn_and_a_change_takes_the_yes_away(b):
    b.begin()
    v = b.page()["orders"]
    plain, shown, shut = draws(f"""const v = {json.dumps(v)}, f = A.fresh(), got = {json.dumps(b.shown(DONE, NOTE))};
      say([A.orderForm(v, f, false, ""), A.orderForm(v, A.filled(got, ""), true, ""), A.orderForm(v, A.filled(got, ""), true, "why")]);""")
    assert "data-of-yes" not in plain and "data-of-read" not in plain and "Pause a sprint" in plain
    assert "data-of-yes" in shown and "data-of-read" in shown and "When S-1 is done and merged:" in shown
    assert "data-of-yes" not in shut and "You cannot answer" in shut
