"""v0.181.434, what the watching Owner said beside what was really done (owner_compare.py). It only records.

Sprints, tracks and the queue come in as the coordinator sends them, clicks as the control center keeps
them, and the Owner's words through a whole look with a stand-in for the model. The figures are read from
the page's own route."""
import asyncio
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from foundry_router import owner_chat, owner_compare as OC, owner_watch as OW
from foundry_router.config import AppConfig, OwnerWatchProject
from tests.test_control_center import COORD
from tests.test_owner_door_v382 import BOSS2, LIMITED, door  # noqa: F401 (fixture)
from tests.test_owner_watch_v418 import LOCAL, PAID, URL, Watch

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "foundry_router/ui/static"


class Both(Watch):
    """A project that is watched and compared, with two sprints in the queue and one free slot."""

    def begin(self, *routes, **more):
        self.board.update(paused=False, pause_note="", seats=[{"seat": s, "kind": "slot", "idle": True} for s in ("slot-1", "slot-2")])
        self.queue("S-1", "S-2", "S-3")
        self.on(*(routes or (LOCAL,)), **{"compare": True, **more})
        self.later(1)
        return self

    def queue(self, *order, track=None, **state):
        for i, tid in enumerate(order, 1):
            self.sprint(tid, state.get(tid.replace("-", ""), "QUEUED"), queue={
                "position": i, "deps": [], "approved_by": "x", "note": "", "track": (track or {}).get(tid, "")})

    def say(self, *would, minutes=1, during=None, fail=None):
        """One look that says this; `during`: what happens while the model answers; `fail`: the first one's error."""
        self.now += minutes * 60
        self.beat()
        OW.tick(self.svc)
        self.now += 20
        self.answers = [fail] * bool(fail) + [{"say": "x", "calls": [], "would": [
            {"do": d, "target": t, "detail": detail, "why": "y"} for d, t, detail in would]}]
        if during:
            async def wait():
                self.now += 10
                during()
                self.now += 10
            self.wait = wait

        async def go():
            await (await OW.start(self.svc, "proj", "boss2"))
        asyncio.run(go())
        self.wait = None

    def track(self, name, *sprints, state="running", by="operator", slot="", **more):
        self.tracks["tracks"] = [t for t in self.tracks["tracks"] if t["name"] != name] + [
            {"name": name, "state": state, "created_by": by, "created_ts": self.now, "updated_ts": self.now, "slot": slot,
             "current_sprint": sprints[0], "sprints": [{"task_id": s, "state": "QUEUED"} for s in sprints], **more}]

    def click(self, kind, on="", ago=0.0, who="anna", status="applied", **payload):
        """`ago`: clicked so long before it was carried out."""
        self.n += 1
        self.db.execute("INSERT INTO cc_actions (action_id, idem_key, actor, kind, project_id, task_id, status, "
                        "created_ts, updated_ts, summary, payload) VALUES (?,?,?,?,'proj',?,?,?,?,'x',?)",
                        (f"a{self.n}", f"k{self.n}", who, kind, on, status, self.now - ago, self.now, json.dumps(payload)))
        return f"a{self.n}"

    off = 0.0                                            # how far the coordinator's clock is ahead
    status = {}                                          # what it says of the project's pause
    arrived = True                                       # have the rows of the sprints arrived?

    def beat(self, **more):
        paused = (self.board or {}).get("paused")
        super().beat(**{"sent_ts": self.now + self.off, **({} if paused is None or self.status is None else {
            "project_pause": {"proj": {"paused": paused, **self.status}}}), **more})
        r = self.c.post("/v1/foundry/telemetry/heartbeat", headers=COORD, json={
            "source": {"id": "bridge:test", "kind": "bridge"}, "sent_ts": self.now + self.off, "projects": ["proj"],
            "backoff_s": 0.0 if self.arrived else 30.0})
        assert r.status_code == 200, r.text

    def flip(self, paused, note="", minutes=1.0, **status):
        """The project is paused, or goes on, as the coordinator and the client tell it."""
        self.board.update(paused=paused, pause_note=note if paused else "")
        self.status = status
        self.later(minutes)

    def notice(self, tid, minutes, by=""):
        """More time was given, as the coordinator tells it."""
        self.n += 1
        self.db.execute("INSERT INTO cc_coord_events (event_id, project_id, task_id, kind, ts, detail, received_ts) VALUES "
                        "(?,'proj',?,'operator_notice',?,?,?)", (f"e{self.n}", tid, self.now, json.dumps(
                            {"kind": "time_extended", "minutes": minutes, **({"by": by} if by else {})}), self.now))

    def wrote(self, text):
        owner_chat.ensure(self.db)
        self.db.execute("INSERT INTO owner_chat_msgs (project, ts, role, text) VALUES ('proj',?,'person',?)", (self.now, text))

    def blocked(self, tid="T-1"):
        self.move(tid, "IMPLEMENTING", "BLOCKED", blocker="x")
        return self

    def page(self, key=BOSS2):
        r = self.door.login(key)[0].get(URL + "?project=proj")
        assert r.status_code == 200, r.text
        return r.json()

    def acts(self, model=None, key=BOSS2):
        """One model's figures, as the page gets them; the picked one's if none is named."""
        [m] = [m for m in self.page(key)["compare"]["models"] if (m["model"] == model if model else m["picked"])]
        return m["acts"]

    def fig(self, act, model=None):
        """The figures of one action that are not 0."""
        [x] = [a for a in self.acts(model) if a["act"] == act]
        out = {k: x[k] for k in ("same", "different", "unsure", "nobody", "again", "itself", "itself_unsaid", "unnamed", "open") if x[k]}
        assert x["count"] == x["same"] + x["different"]
        assert x["left"] == (None if act == "note" else [max(0, n - x["count"]) for n in (10, 20)])
        assert x["unnamed"] <= x["count"] >= x["targets"]
        for side, n in x["missed"].items():
            if n:
                out["not said " + (side or "?")] = n
        return out

    def newest(self, act):
        return [a for a in self.acts() if a["act"] == act][0]["cases"][0]

    def pick(self, *routes):
        OW.save(self.svc, "proj", {"routes": list(routes)}, "boss2")


@pytest.fixture()
def b(door):  # noqa: F811
    OW.RUNNING.clear()
    yield Both(door)
    OW.RUNNING.clear()


# ------------------------------------------------------------------ as delivered, and the switch

def test_it_ships_off_and_then_makes_no_table_and_shows_nothing(b):
    assert OwnerWatchProject().compare is False and AppConfig().owner_watch.projects == {}
    b.begin(compare=False)
    b.say(("unblock", "T-1", ""))
    b.move("T-1", "BLOCKED", "READY", actor="anna")
    b.later(1)
    assert b.db.query("SELECT name FROM sqlite_master WHERE name LIKE '%owner_compare%'") == []
    assert "compare" not in b.page()


def test_what_the_model_is_asked_is_the_same_with_it_and_without_it(b):
    b.begin()
    b.say(("pause", "T-1", ""))
    b.now += 300                                         # (in the same minute as the words it is not certain)
    b.move("T-1", "IMPLEMENTING", "PAUSED", actor="anna")
    b.later(1)
    assert b.fig("pause") == {"same": 1}
    at, co = b.now, OW.coordinator(b.svc.control, "proj")
    take = [{"k": "asked", "key": "k", "ts": at, "due": at, "text": "x"}]
    seen = []
    for on in (True, False):
        OW.save(b.svc, "proj", {"compare": on}, "boss2")
        seen.append((OW.head(b.svc, "proj", co), OW.record(b.svc, "proj", OW._state(b.db, "proj"), take, co)))
    assert seen[0] == seen[1]


def test_the_switch_makes_no_extra_look(b):
    b.begin()
    b.step(60)
    b.step(60)
    assert b.asked == [] and b.rows() == []


def test_the_page_switches_it_and_what_was_open_then_cannot_be_told(b):
    b.begin(compare=False)
    s, h = b.door.login()

    def put(on):
        r = s.put(URL + "/settings", headers=h, json={"project": "proj", "compare": on})
        assert r.status_code == 200 and r.json()["settings"]["compare"] is on, r.text
    put(True)
    b.later(1)
    b.say(("unblock", "T-1", ""))
    assert b.fig("unblock") == {"open": 1}
    put(False)
    b.later(1)
    assert b.fig("unblock") == {"unsure": 1} and b.page()["compare"]["on"] is False
    b.move("T-1", "BLOCKED", "READY", actor="anna")       # nobody compared then
    b.later(1)
    put(True)
    b.later(1)
    assert b.fig("unblock") == {"unsure": 1} and b.page()["compare"]["on"] is True


def test_a_restart_goes_on_where_it_stopped_and_counts_nothing_twice(b):
    b.begin()
    b.say(("unblock", "T-1", ""))
    b.now += 300
    b.move("T-1", "BLOCKED", "READY", actor="anna")
    st = OC._state(b.db, "proj")
    b.later(1)
    OC._keep(b.db, "proj", st)                           # it was stopped before it had kept its place
    b.later(1)
    b.later(1)
    assert b.fig("unblock") == {"same": 1}


def test_a_failure_in_it_does_not_stop_the_watching(b, monkeypatch):
    b.begin()
    monkeypatch.setattr(OC, "_moves", lambda *a: (_ for _ in ()).throw(OSError("full")))
    monkeypatch.setattr(OC, "_names", lambda *a: (_ for _ in ()).throw(OSError("full")))
    b.say(("pause", "T-1", ""))
    assert b.rows()[0]["state"] == "done" and b.rows()[0]["would"][0]["do"] == "pause"


# ------------------------------------------------------------------ a case is counted once

def test_ten_looks_that_say_the_same_are_one_case(b):
    b.begin()
    b.move("T-1", "IMPLEMENTING", "BLOCKED", blocker="x")
    for _ in range(5):
        b.say(("unblock", "T-1", "again"), ("unblock", "T-1", "twice in one answer"))
    assert b.fig("unblock") == {"open": 1} and b.newest("unblock")["looks"] == 5
    b.now += 120
    b.move("T-1", "BLOCKED", "READY", actor="anna")
    b.later(1)
    c = b.newest("unblock")
    assert b.fig("unblock") == {"same": 1} and (c["of"], c["by"], c["side"]) == ("T-1", "anna", "people")
    b.move("T-1", "READY", "IMPLEMENTING")
    b.move("T-1", "IMPLEMENTING", "BLOCKED", blocker="x")       # it stops again: another case
    b.say(("unblock", "T-1", "again"))
    assert b.fig("unblock") == {"same": 1, "open": 1}


def test_nobody_did_it_after_a_day_and_the_same_words_later_are_a_new_case(b):
    b.begin()
    b.blocked()
    b.say(("unblock", "T-1", ""))
    b.later(23 * 60)
    assert b.fig("unblock") == {"open": 1}
    b.later(2 * 60)
    assert b.fig("unblock") == {"nobody": 1}
    b.say(("unblock", "T-1", ""))
    assert b.fig("unblock") == {"nobody": 1, "open": 1}
    b.now += 300
    b.move("T-1", "BLOCKED", "READY", actor="anna")
    b.later(1)
    assert b.fig("unblock") == {"nobody": 1, "same": 1}


def test_a_coordinator_that_is_away_ends_no_case(b):
    b.begin()
    b.say(("unblock", "T-1", ""))
    b.later(30 * 60, beat=False)
    assert b.fig("unblock") == {"open": 1}


# ------------------------------------------------------------------ each model has figures of its own

def test_each_model_is_counted_by_itself_and_finds_its_figures_again(b):
    b.begin()
    b.move("T-1", "IMPLEMENTING", "BLOCKED", blocker="x")
    b.say(("unblock", "T-1", ""))
    b.now += 300
    b.move("T-1", "BLOCKED", "READY", actor="anna")
    b.later(1)
    assert b.fig("unblock") == {"same": 1}
    b.pick(PAID)
    b.later(1)
    now, before = b.page()["compare"]["models"]
    assert (now["model"], now["picked"], before["model"], before["picked"]) == (PAID["model"], True, LOCAL["model"], False)
    assert b.fig("unblock") == {} and b.fig("unblock", LOCAL["model"]) == {"same": 1}
    b.say(("pause", "T-1", ""))
    assert b.fig("pause") == {"open": 1} and b.fig("pause", LOCAL["model"]) == {}
    b.pick(LOCAL)
    assert b.fig("unblock") == {"same": 1} and b.fig("pause", PAID["model"]) == {"open": 1}


def test_two_models_that_say_the_same_have_a_case_each_by_what_each_said(b):
    b.begin()
    b.move("T-1", "IMPLEMENTING", "BLOCKED", blocker="x")
    b.say(("unblock", "T-1", ""))
    b.pick(PAID)
    b.say(("unblock", "T-1", ""))
    b.say(("unblock", "T-1", ""))
    assert b.newest("unblock")["looks"] == 2
    b.svc.pool.backends["box"].models = b.svc.pool.backends["box"].config.models = ["qwen-local", "third"]
    b.pick({**LOCAL, "model": "third"})
    b.say(("cancel", "T-1", ""), ("pause", "T-1", ""))
    b.now += 300
    b.move("T-1", "BLOCKED", "READY", actor="anna")
    b.later(1)
    for m in (LOCAL, PAID):
        assert b.fig("unblock", m["model"]) == {"same": 1}
    assert b.fig("unblock") == {} and b.fig("pause") == {"different": 1}      # somebody had said it: no miss of the third


def test_the_next_model_of_the_list_that_answered_has_the_case_and_the_first_its_tokens(b):
    b.begin(PAID, LOCAL, paid_tokens_per_day=100_000)
    b.say(("unblock", "T-1", ""), fail=RuntimeError("no connection"))
    picked, other = b.page()["compare"]["models"]
    assert (picked["model"], picked["looks"], other["model"], other["looks"]) == (PAID["model"], 0, LOCAL["model"], 1)
    assert picked["tokens"]["paid"] > 0 and picked["tokens"]["local"] == 0 and other["tokens"] == {"paid": 0, "local": 1000}
    assert b.fig("unblock") == {} and b.fig("unblock", LOCAL["model"]) == {"open": 1}


def test_what_nobody_said_belongs_to_the_last_look_or_to_the_picked_model(b):
    b.begin()
    b.move("T-1", "IMPLEMENTING", "PAUSED", actor="anna")
    b.later(1)
    assert b.fig("pause") == {"not said people": 1}       # no look yet: the picked one
    b.say(("wait", "", ""))
    b.pick(PAID)
    b.now += 300
    b.move("T-1", "PAUSED", "READY", actor="anna")
    b.later(1)
    assert b.fig("resume") == {} and b.fig("resume", LOCAL["model"]) == {"not said people": 1}
    b.later(3 * 24 * 60)                                 # however long ago that look was
    b.say(("wait", "", ""))
    b.now += 300
    b.move("T-1", "READY", "PAUSED", actor="anna")
    b.later(1)
    assert b.fig("pause") == {"not said people": 1} and b.fig("pause", LOCAL["model"]) == {"not said people": 1}


def test_the_same_model_at_another_connection_is_one_and_another_id_is_another(b):
    b.begin()
    b.say(("unblock", "T-1", ""))
    b.svc.pool.backends["plan"].models = b.svc.pool.backends["plan"].config.models = ["qwen-local", "maker/qwen-local"]
    b.pick({"backend": "plan", "model": "qwen-local"})
    b.say(("unblock", "T-1", ""))
    assert len(b.page()["compare"]["models"]) == 1 and b.newest("unblock")["looks"] == 2
    b.pick({"backend": "plan", "model": "maker/qwen-local"})
    b.say(("unblock", "T-1", ""))
    assert [m["model"] for m in b.page()["compare"]["models"]] == ["maker/qwen-local", "qwen-local"]


def test_the_picked_model_of_a_persona_is_the_first_of_its_own(b, monkeypatch):
    b.begin()
    p = {"virtual_name": "Helper", "model_allowlist": json.dumps(["claude-fable-5-2", "m-1", "m-2"]),
         "pinned_models": json.dumps(["m-2", "not-allowed"])}
    monkeypatch.setattr(OW, "setting", lambda svc, pid: OwnerWatchProject(enabled=True, compare=True, persona="Helper"))
    monkeypatch.setattr(b.svc.personas, "get", lambda name: p)
    assert OC.picked(b.svc, "proj") == "m-2"
    p["pinned_models"] = "[]"
    assert OC.picked(b.svc, "proj") == "m-1"


# ------------------------------------------------------------------ the same only when it was said before

def test_what_was_done_while_it_still_looked_is_not_the_same(b):
    b.begin()
    b.say(("pause", "T-1", ""), during=lambda: b.move("T-1", "IMPLEMENTING", "PAUSED", actor="anna"))
    b.later(1)
    assert b.fig("pause") == {"unsure": 1} and "before the Owner had said so" in b.newest("pause")["why"]


def test_a_click_before_the_words_counts_from_the_click_not_from_when_it_was_carried_out(b):
    b.begin()
    b.click("pause", "T-1", status="queued")             # it waits for the session to end
    b.say(("pause", "T-1", ""))
    b.now += 1800
    b.move("T-1", "IMPLEMENTING", "PAUSED", actor="anna (control center)")
    b.later(1)
    assert b.fig("pause") == {"unsure": 1}
    b.move("T-1", "PAUSED", "READY", actor="engine")
    b.say(("pause", "T-1", ""))
    b.now += 5                                           # the router's own clock: no doubt about seconds
    b.click("pause", "T-1")
    b.now += 600
    b.move("T-1", "READY", "PAUSED", actor="anna (control center)")
    b.later(1)
    assert b.fig("pause") == {"unsure": 1, "same": 1} and b.newest("pause")["by"] == "anna"


def test_what_was_done_long_before_is_another_matter(b):
    b.begin()
    b.move("T-1", "IMPLEMENTING", "PAUSED", actor="anna")
    b.later(1)
    b.move("T-1", "PAUSED", "IMPLEMENTING", actor="anna")
    b.later(1)
    b.say(("pause", "T-1", ""))
    assert b.fig("pause") == {"open": 1, "not said people": 1}


# ------------------------------------------------------------------ who did it, and what was not said

def test_what_was_not_said_counts_for_people_and_says_whether_it_had_looked(b):
    b.begin()
    b.move("T-1", "IMPLEMENTING", "BLOCKED", blocker="x")
    b.move("T-1", "BLOCKED", "READY", actor="self_heal")       # the coordinator by itself: all day long
    b.later(1)
    assert b.fig("unblock") == {}
    b.move("T-1", "READY", "BLOCKED", blocker="x")
    b.move("T-1", "BLOCKED", "READY", actor="anna")
    b.later(1)
    [x] = [a for a in b.acts() if a["act"] == "unblock"]
    assert x["missed"]["people"] == 1 and x["missed_unseen"] == 1
    b.now += 60
    b.move("T-1", "READY", "BLOCKED", blocker="x")
    b.say(("wait", "", ""))
    b.now += 300
    b.move("T-1", "BLOCKED", "READY", actor="anna")
    b.later(1)
    [x] = [a for a in b.acts() if a["act"] == "unblock"]
    assert x["missed"]["people"] == 2 and x["missed_unseen"] == 1


def test_what_the_coordinator_did_by_itself_stands_apart_and_is_not_counted(b):
    """One sprint that stops ten times, and a coordinator that tries again each time, would fill the ten."""
    b.begin()
    for _ in range(10):
        b.blocked()
        b.say(("unblock", "T-1", ""))
        b.now += 300
        b.move("T-1", "BLOCKED", "READY", actor="self_heal")
        b.move("T-1", "READY", "IMPLEMENTING")
        b.later(1)
    assert b.fig("unblock") == {"itself": 10} and b.newest("unblock")["side"] == "coordinator"


def test_a_person_did_something_else_with_it(b):
    b.begin()
    b.move("T-1", "IMPLEMENTING", "BLOCKED", blocker="x")
    b.say(("unblock", "T-1", ""))
    b.now += 300
    b.move("T-1", "BLOCKED", "CANCELLED", actor="anna")
    b.later(1)
    assert b.fig("unblock") == {"different": 1}


def test_a_stop_by_usage_is_the_coordinators_own(b):
    b.begin()
    b.say(("pause", "T-1", ""))
    b.now += 300
    b.move("T-1", "IMPLEMENTING", "PAUSED", reason=OW.USAGE_STOP_TEXT + " its model's provider")
    b.later(1)
    assert b.fig("pause") == {"itself": 1}


def test_words_that_are_mixed_up_are_not_certain(b):
    b.begin()
    b.move("T-1", "IMPLEMENTING", "BLOCKED", blocker="x")
    b.say(("resume", "T-1", ""))
    b.now += 300
    b.move("T-1", "BLOCKED", "READY", actor="anna")
    b.later(1)
    assert b.fig("resume") == {"unsure": 1} and b.fig("unblock") == {}


# ------------------------------------------------------------------ starts

def test_a_track_from_the_command_line_is_the_start_it_had_named(b):
    b.begin()
    b.say(("track_start", "slot-2", "start S-1 on slot 2"))
    b.now += 600
    b.track("ui", "S-1", slot="slot-2")
    b.later(1)
    assert b.fig("start") == {"same": 1, "unnamed": 1} and b.newest("start")["by"] == "operator"
    b.queue("S-2", "S-3", S1="IMPLEMENTING")
    b.move("S-1", "QUEUED", "IMPLEMENTING")              # its first session belongs to that start
    b.later(1)
    assert b.fig("start") == {"same": 1, "unnamed": 1}


def test_starts_by_the_coordinators_own_switches_stand_apart(b):
    b.begin()
    b.say(("start", "S-1", ""))
    b.now += 600
    b.track("auto-s-1", "S-1", by="slotfill", slot="slot-1")
    b.later(1)
    b.track("auto-s-2", "S-2", by="lane plan (operator)", slot="slot-2")
    b.track("fix", "S-4", by="merge_repair")
    b.move("S-3", "READY", "IMPLEMENTING")               # the main line goes on
    b.later(1)
    assert b.fig("start") == {"itself": 1, "itself_unsaid": 3}
    assert b.newest("start")["side"] == "coordinator"


def test_a_start_from_the_page_has_the_name_and_the_time_of_the_click(b):
    b.begin()
    b.say(("start", "S-1", ""))
    b.now += 5
    b.click("track_start", name="ui", sprints=["S-1"], slot="slot-1")
    b.now += 30
    b.track("ui", "S-1", by="anna (control center)", slot="slot-1")
    b.later(1)
    b.later(1)
    assert b.fig("start") == {"same": 1} and b.newest("start")["by"] == "anna"


def test_another_sprint_on_the_slot_it_named_is_different(b):
    b.begin()
    b.say(("start", "S-1", "on slot-2"))
    b.now += 600
    b.track("x", "S-3", slot="slot-2")
    b.later(1)
    assert b.fig("start") == {"different": 1, "unnamed": 1}


@pytest.mark.parametrize("would,track,why", [
    (("start", "S-1", "on slot-2"), ("S-1", "slot-1"), "another place"),
    (("start", "S-1", "on slot-1 or slot-2"), ("S-1", "slot-1"), "not clear which slot"),
    (("start", "S-1, S-2", ""), ("S-1", "slot-1"), "only a part"),
])
def test_a_start_that_cannot_be_matched_for_certain(b, would, track, why):
    b.begin()
    b.say(would)
    b.now += 600
    b.track("x", track[0], slot=track[1])
    b.later(1)
    assert b.fig("start") == {"unsure": 1} and why in b.newest("start")["why"]


def test_words_that_name_nothing_known_are_shown_as_such(b):
    b.begin()
    b.say(("start", "the next one", "on slot-2"))
    b.say(("start", "the next one", "on slot-2"))
    assert b.fig("start") == {"unsure": 1}
    c = b.newest("start")
    assert c["vague"] and c["of"] == "the next one" and c["looks"] == 2
    limited = [a for a in b.acts(key=LIMITED) if a["act"] == "start"][0]["cases"][0]
    assert limited["of"] == ""                           # the model's own words are not for everybody


def test_tracks_from_before_it_was_switched_on_are_no_starts(b):
    b.track("old", "S-9")
    b.now += 60
    b.begin()
    b.later(1)
    assert b.fig("start") == {}


# ------------------------------------------------------------------ moves

def test_a_track_that_changes_its_slot(b):
    b.track("ui", "S-1", slot="slot-1")
    b.now += 60
    b.begin()
    b.say(("track_move", "ui", "from slot-1 to slot-2"))
    b.later(5)
    b.tracks["tracks"][0]["slot"] = "slot-2"
    b.later(1)
    assert b.fig("move") == {"same": 1, "unnamed": 1} and (b.newest("move")["by"], b.newest("move")["side"]) == ("", "")
    b.say(("track_move", "S-1", "to slot-2, it is there already"))          # the sprint names its track
    b.later(5)
    b.now += 30
    b.click("track_set_slot", name="ui", slot="slot-1")
    b.tracks["tracks"][0]["slot"] = "slot-1"
    b.later(1)
    assert b.fig("move") == {"same": 1, "unsure": 1, "unnamed": 1} and b.newest("move")["by"] == "anna"


def test_a_track_the_owner_moved_itself_is_nobodys_case(b):
    b.track("ui", "S-1", slot="slot-1")
    b.now += 60
    b.begin()
    b.say(("track_move", "S-1", "to slot-2"))
    b.now += 30
    b.click("owner_act", "S-1", who="foundry-owner-watch", act="move", slot="slot-2")
    b.tracks["tracks"][0]["slot"] = "slot-2"
    b.later(1)
    assert b.fig("move") == {"unsure": 1}


def test_a_move_to_another_slot_than_it_named_is_different(b):
    b.track("ui", "S-1", slot="")
    b.now += 60
    b.begin()
    b.say(("track_move", "ui", "to slot-2"))
    b.later(5)
    b.tracks["tracks"][0]["slot"] = "slot-1"
    b.later(1)
    assert b.fig("move") == {"different": 1, "unnamed": 1}


def test_a_sprint_with_sessions_behind_it_on_a_new_track_was_moved(b):
    b.move("S-1", "READY", "IMPLEMENTING")
    b.move("S-1", "IMPLEMENTING", "READY")
    b.now += 600
    b.begin()
    b.now += 60
    b.track("ui", "S-1", slot="slot-2")
    b.later(1)
    assert b.fig("move") == {"not said people": 1} and b.fig("start") == {}


# ------------------------------------------------------------------ the queue, notes, time, the project

def test_an_order_changed_on_the_command_line(b):
    b.begin()
    b.say(("reorder", "S-3", "put it first"))
    b.later(3)
    b.queue("S-3", "S-1", "S-2")
    b.later(1)
    assert b.fig("reorder") == {"open": 1}               # the rest of the queue may still be on its way
    b.later(3)
    assert b.fig("reorder") == {"same": 1, "unnamed": 1}


@pytest.mark.parametrize("detail,want", [("before S-2", "same"), ("after S-2", "unsure"), ("first", "different"),
                                         ("it is more important", "unsure")])
def test_an_order_from_the_page_is_judged_by_the_place(b, detail, want):
    b.begin()
    b.say(("reorder", "S-3", detail))
    b.now += 60
    b.click("queue_reorder", "S-3", position=2)
    b.queue("S-1", "S-3", "S-2")
    b.later(1)
    b.later(3)
    assert b.fig("reorder") == {want: 1}


def test_a_sprint_that_began_before_its_place_changed_is_not_certain_and_a_note_is_no_rival(b):
    b.begin()
    b.say(("reorder", "S-3", "first"), ("note", "S-3", "x"))
    b.now += 600
    b.track("x", "S-3", slot="slot-1")
    b.later(1)
    assert b.fig("reorder") == {"unsure": 1} and b.fig("note") == {"open": 1}


def test_half_of_a_changed_queue_is_no_change(b):
    b.begin()
    b.sprint("S-3", "QUEUED", queue={"position": 1, "deps": []})
    b.later(1)
    b.queue("S-1", "S-2", "S-3")
    b.later(1)
    b.later(5)
    assert b.fig("reorder") == {}


def test_a_note_is_never_called_the_same_and_more_time_is(b):
    b.begin()
    b.say(("note", "T-1", "use the other file"), ("more_time", "T-1", "90 minutes"))
    b.now += 60
    b.click("instruction", "T-1")
    b.click("extend_time", "", task="T-1", minutes=90)
    b.later(1)
    assert b.fig("note") == {"unsure": 1} and b.fig("more_time") == {"same": 1}


def test_the_whole_project_is_one_act_and_not_one_for_each_sprint(b):
    b.begin()
    b.say(("project_pause", "", ""))
    b.later(5)
    b.move("T-1", "IMPLEMENTING", "PAUSED", actor="operator", reason="project paused now by operator")
    b.board["paused"] = True
    b.later(1)
    assert b.fig("project_pause") == {"same": 1, "unnamed": 1} and b.fig("pause") == {}
    b.now += 60
    b.click("project_resume")
    b.move("T-1", "PAUSED", "READY", actor="anna (control center)", reason="project resumed by anna (control center)")
    b.board["paused"] = False
    b.later(1)
    b.later(1)
    assert b.fig("project_resume") == {"not said people": 1} and b.fig("resume") == {}


# ------------------------------------------------------------------ no figure that is too good

def test_said_again_after_it_was_done_is_not_the_same(b):
    """Nobody did it; a day later somebody did, unsaid; then the Owner says it again. An ended case that was
    opened again with its old time made "the same" of that."""
    b.begin()
    b.say(("more_time", "T-1", "60 minutes"))
    b.later(25 * 60)
    b.click("extend_time", task="T-1", minutes=60)
    b.later(1)
    assert b.fig("more_time") == {"nobody": 1, "not said people": 1}
    b.say(("more_time", "T-1", "60 minutes"))
    b.later(1)
    assert b.fig("more_time") == {"nobody": 1, "not said people": 1, "open": 1}


def test_one_act_makes_one_case_the_same_however_it_was_named(b):
    b.track("ta", "S-1", "S-2", state="planned")
    b.begin()
    b.say(("start", "S-1", ""))
    b.say(("start", "S-1, S-2", "together"), ("start", "S-2", ""))
    b.say(("track_start", "ta", ""))
    b.later(5)
    b.tracks["tracks"][0]["state"] = "running"
    b.later(1)
    b.later(5)
    assert b.fig("start") == {"same": 1, "again": 1, "unnamed": 1}


def test_an_act_that_fits_two_cases_is_counted_once(b):
    b.begin()
    b.say(("pause", "T-1", ""))
    cols = "project, rule, act, subject, ids, place, at, moved, begun, said, last, model, doubt, outcome"
    b.db.execute(f"INSERT INTO owner_compare_cases ({cols}) SELECT {cols} FROM owner_compare_cases")
    b.now += 300
    b.move("T-1", "IMPLEMENTING", "PAUSED", actor="anna")
    b.later(1)
    assert b.fig("pause") == {"same": 1, "again": 1}


def test_what_it_had_named_before_is_over_when_it_names_something_else(b):
    b.begin()
    b.say(("start", "S-1", "on slot-1"))
    b.say(("start", "S-1", "on slot-2"))
    b.now += 100
    b.track("x", "S-1", slot="slot-1")
    b.later(1)
    b.later(5)
    assert b.fig("start") == {"unsure": 1, "again": 1}


def test_words_after_a_long_time_without_a_report_are_a_new_case(b):
    b.begin()
    b.say(("pause", "T-1", ""))
    b.now += 30 * 3600
    OC.said(b.svc, "proj", 0, {"state": "done", "model": LOCAL["model"], "would": [{"do": "pause", "target": "T-1"}]})
    b.now += 300
    b.move("T-1", "IMPLEMENTING", "PAUSED", actor="anna")
    b.later(1)
    assert b.fig("pause")["same"] == 1 and b.newest("pause")["said"] > b.now - 3600


@pytest.mark.parametrize("ahead,want", [(0, "same"), (300, "unsure"), (-300, "unsure"), (None, "unsure")])
def test_with_a_clock_that_is_off_it_cannot_be_told(b, ahead, want):
    """It was let go on before the words, the router had seen it, and by the coordinator's clock it was later."""
    b.begin()
    b.blocked()
    b.say(("unblock", "T-1", ""))
    b.off = ahead or 0.0
    b.now += 600
    if ahead is None:
        b.beat(sent_ts=None)
        OW.tick(b.svc)
        b.beat = lambda **more: None
    else:
        b.later(0)
    b.move("T-1", "BLOCKED", "READY", actor="anna", ago=-b.off)
    b.later(1)
    b.off = 0.0
    b.later(1)
    assert b.fig("unblock") == {want: 1}
    assert b.page()["compare"]["unknown"] == ([] if want == "same" else ["clock"])


def test_what_the_router_had_seen_before_the_words_was_done_before_them(b):
    b.begin()
    b.blocked()
    b.later(1)
    b.move("T-1", "BLOCKED", "READY", actor="anna", ago=-50)     # a clock that is nearly a minute ahead
    b.later(1)
    b.now -= 20
    b.db.execute("UPDATE owner_compare_acts SET sure=?", (b.now + 999,))
    b.say(("unblock", "T-1", ""), minutes=0)
    b.later(1)
    assert "same" not in b.fig("unblock")


@pytest.mark.parametrize("late", [True, False])
@pytest.mark.parametrize("act,words", [("move", ("track_move", "ui", "to slot-2")), ("reorder", ("reorder", "S-3", "first")),
                                       ("project_pause", ("project_pause", "", "")), ("start", ("start", "S-8", ""))])
def test_an_old_report_is_not_the_state_of_now(b, act, words, late):
    """`late`: done by hand just before the words, while the router still has the report from before."""
    b.track("ui", "S-9", slot="slot-1")
    b.track("tb", "S-8", state="planned")
    b.now += 60
    b.begin()
    b.later(5)
    b.now += 10
    b.beat = lambda **more: None                         # no report comes while it looks, nor for a minute after
    b.say(words, minutes=0)
    b.now += 75
    OW.tick(b.svc)                                       # it still reads the report from before the words
    del b.beat
    if not late:
        b.later(1)
        b.later(5)
    ui, tb = b.tracks["tracks"]
    if act == "move":
        ui["slot"] = "slot-2"
    elif act == "start":
        tb["state"] = "running"
    elif act == "reorder":
        b.queue("S-3", "S-1", "S-2")
    else:
        b.board["paused"] = True
    b.later(0.5)
    b.later(4)
    assert b.fig(act) == ({"unsure": 1} if late else {"same": 1, "unnamed": 1})


def test_an_open_case_does_not_outlive_its_situation(b):
    """Said at ten; checks, changes and a new session; much later somebody pauses it for a reason of their own."""
    b.begin()
    b.say(("pause", "T-1", "it burns sessions"))
    b.now += 300
    b.move("T-1", "IMPLEMENTING", "VERIFYING")
    b.move("T-1", "VERIFYING", "PAUSED", actor="anna")
    b.later(1)
    assert b.fig("pause") == {"unsure": 1} and "something else had happened" in b.newest("pause")["why"]
    b.move("T-1", "PAUSED", "IMPLEMENTING", actor="anna")
    b.say(("pause", "T-1", ""))
    b.now += 60
    b.move("T-1", "IMPLEMENTING", "VERIFYING")
    b.later(10)
    assert b.fig("pause") == {"unsure": 2} and "before anybody did that" in b.newest("pause")["why"]


def test_a_sentence_said_every_day_is_a_case_for_each_day(b):
    b.begin()
    for _ in range(3):
        for _ in range(3):
            b.say(("pause", "T-1", ""), minutes=8 * 60)
        b.later(1)
    b.now += 300
    b.move("T-1", "IMPLEMENTING", "PAUSED", actor="anna")
    b.later(1)
    f = b.fig("pause")
    assert f["same"] == 1 and f["nobody"] + f.get("again", 0) >= 2


def test_another_wish_in_the_same_situation_is_not_swallowed(b):
    b.begin()
    b.say(("reorder", "S-3", "before S-2"))
    b.later(3)
    b.click("queue_reorder", "S-3", position=2)
    b.queue("S-1", "S-3", "S-2")
    b.later(1)
    b.later(3)
    b.say(("reorder", "S-3", "put it last"))
    assert b.fig("reorder") == {"same": 1, "open": 1}
    b.later(25 * 60)
    assert b.fig("reorder") == {"same": 1, "nobody": 1}


def test_what_was_done_before_it_named_something_else_still_belongs_to_the_old_words(b):
    b.begin()
    b.say(("start", "S-1", "on slot-1"))
    b.later(5)
    b.track("x", "S-1", slot="slot-1")
    b.say(("start", "S-1", "on slot-2"), minutes=2)       # its look had begun after that
    b.later(5)
    assert b.fig("start")["same"] == 1 and b.newest("start")["outcome"] != "same"


def test_another_sprint_was_started_and_the_named_one_not(b):
    b.begin()
    b.say(("start", "S-1", ""), ("start", "S-2", ""))     # it names all that could run
    b.now += 600
    b.track("x", "S-2", slot="slot-1")
    b.later(1)
    assert b.fig("start") == {"same": 1, "open": 1, "unnamed": 1}
    b.later(24 * 60)
    assert b.fig("start") == {"same": 1, "again": 1, "unnamed": 1}      # one start is counted once


def test_one_start_of_another_sprint_is_counted_once_however_many_were_named(b):
    b.begin()
    b.say(("start", "S-1", ""), ("start", "S-2", ""))
    b.now += 600
    b.track("x", "S-3", slot="slot-1")
    b.later(1)
    b.later(24 * 60)
    assert b.fig("start") == {"different": 1, "again": 1, "unnamed": 1}
    assert "another sprint was started" in b.newest("start")["why"]
    b.say(("start", "S-1", "on slot-2"), ("start", "S-2", "on slot-2"), ("unblock", "T-1", ""))
    b.now += 600
    b.track("y", "S-9", slot="slot-2", by="anna")
    b.later(1)
    f = b.fig("start")
    assert (f["different"], f["again"]) == (2, 2)
    b.say(("start", "S-1", "on slot-1"), ("start", "S-3", "on slot-1"))          # one of them was right: that is the one
    b.now += 600
    b.track("z", "S-1", slot="slot-1", by="anna")
    b.later(1)
    assert (b.fig("start")["same"], b.fig("start")["different"]) == (1, 2)


def test_a_sprint_that_only_waits_on_a_track_was_not_started(b):
    b.begin()
    b.say(("start", "S-3", ""))
    b.now += 600
    b.track("x", "S-1", "S-2", "S-3", slot="slot-1")
    b.later(1)
    assert b.fig("start") == {"unsure": 1} and "waits on that track" in b.newest("start")["why"]


def test_a_place_it_had_already_is_no_place_it_was_given(b):
    b.begin()
    b.say(("reorder", "S-1", "before S-3"))
    b.later(3)
    b.click("queue_reorder", "S-1", position=2)           # one back, and still before S-3
    b.queue("S-2", "S-1", "S-3")
    b.later(1)
    b.later(3)
    assert b.fig("reorder") == {"unsure": 1} and "stood there already" in b.newest("reorder")["why"]


def test_an_order_that_was_changed_twice_cannot_be_told(b):
    b.begin()
    b.say(("reorder", "S-3", "first"))
    b.later(3)
    b.click("queue_reorder", "S-3", position=2)
    b.queue("S-1", "S-3", "S-2")
    b.later(1)
    b.click("queue_reorder", "S-1", position=3)
    b.queue("S-3", "S-2", "S-1")
    b.later(1)
    b.later(3)
    assert b.fig("reorder")["unsure"] == 1


def test_after_another_one_is_a_place_in_the_queue_and_no_later_time(b):
    b.begin()
    b.say(("reorder", "S-1", "after S-2"))
    b.now += 60
    b.click("queue_reorder", "S-1", position=2)
    b.queue("S-2", "S-1", "S-3")
    b.later(1)
    b.later(3)
    assert b.fig("reorder") == {"same": 1}


@pytest.mark.parametrize("clicked", [True, False])
def test_a_queue_that_is_reported_late_is_no_change_of_now(b, clicked):
    """Its rows come another way than the coordinator's report: that is on time, and they are six minutes late."""
    b.begin()
    b.arrived = False
    b.now += 30
    if clicked:
        b.click("queue_reorder", "S-3", position=1)
    for _ in range(3):
        b.later(1)
    b.say(("reorder", "S-3", "first"))
    b.later(1)
    b.later(1)
    b.arrived = True
    b.queue("S-3", "S-1", "S-2")
    for _ in range(5):
        b.later(1)
    assert b.fig("reorder") == ({"open": 1, "not said people": 1} if clicked else {"unsure": 1})


def test_a_click_waits_for_the_queue_and_what_stood_before_has_to_be_known(b):
    b.begin()
    b.say(("reorder", "S-3", "first"))
    b.now += 60
    b.arrived = False
    b.click("queue_reorder", "S-3", position=1)
    for _ in range(6):
        b.later(1)
    assert b.fig("reorder") == {"open": 1}               # it is carried out, and its rows are on their way
    b.arrived = True
    b.queue("S-3", "S-1", "S-2")
    for _ in range(4):
        b.later(1)
    assert b.fig("reorder") == {"same": 1}
    b.arrived = False
    for _ in range(4):
        b.later(1)
    b.say(("reorder", "S-2", "first"))
    b.now += 60
    b.click("queue_reorder", "S-2", position=1)          # was it there already? That is not known
    b.later(1)
    b.arrived = True
    b.queue("S-2", "S-3", "S-1")
    for _ in range(4):
        b.later(1)
    assert b.fig("reorder") == {"same": 1, "unsure": 1}
    b.say(("reorder", "S-1", "first"))
    b.now += 60
    b.click("queue_reorder", "S-1", position=1)
    b.arrived = False
    b.later(1)
    for _ in range(25):
        b.later(60)
    assert b.fig("reorder") == {"same": 1, "unsure": 2} and "not reported after" in b.newest("reorder")["why"]


def test_a_click_explains_one_change_only(b):
    b.begin()
    b.click("project_pause")
    b.board["paused"] = True
    b.later(5)
    for paused in (False, True):                          # both by hand, on the command line
        b.board["paused"] = paused
        b.later(5)
    assert b.fig("project_pause") == {"not said people": 1, "not said ?": 1}
    b.click("queue_reorder", "S-3", position=1)
    b.queue("S-3", "S-1", "S-2")
    b.later(3)
    b.queue("S-2", "S-3", "S-1")
    b.later(3)
    assert b.fig("reorder") == {"not said people": 1, "not said ?": 1}


def test_a_click_that_changed_nothing_hides_no_later_change(b):
    b.begin()
    b.board["paused"] = True                             # by hand
    b.later(5)
    b.click("project_pause")                             # it was paused already
    b.later(5)
    for paused in (False, True):
        b.board["paused"] = paused
        b.later(10)
    assert b.fig("project_pause") == {"not said people": 1, "not said ?": 2}


def test_a_sprint_that_had_sessions_was_moved_and_not_started(b):
    b.move("S-1", "READY", "IMPLEMENTING")
    b.move("S-1", "IMPLEMENTING", "READY")
    b.now += 600
    b.begin()
    b.say(("start", "S-1", ""))
    b.now += 300
    b.track("ui", "S-1", slot="slot-2")
    b.later(1)
    assert b.fig("start") == {"unsure": 1} and "moved and not started" in b.newest("start")["why"]


def test_the_oldest_click_that_fits_is_the_one_that_was_carried_out(b):
    b.begin()
    b.click("pause", "T-1", status="queued")
    b.say(("pause", "T-1", ""))
    b.now += 60
    b.click("pause", "T-1")
    b.now += 60
    b.move("T-1", "IMPLEMENTING", "PAUSED", actor="anna (control center)")
    b.later(1)
    assert b.fig("pause") == {"unsure": 1}


def test_a_click_that_was_carried_out_hours_later_is_seen(b):
    b.begin()
    b.later(9 * 60)
    b.click("extend_time", ago=8 * 3600, task="T-1", minutes=60)
    b.later(1)
    assert b.fig("more_time") == {"not said people": 1}


def test_a_step_that_fails_writes_no_act_twice(b, monkeypatch):
    b.track("ui", "S-9", slot="slot-1")
    b.now += 60
    b.begin()
    b.later(5)
    b.tracks["tracks"][0]["slot"] = "slot-2"
    b.queue("S-3", "S-1", "S-2")
    b.board["paused"] = True
    with monkeypatch.context() as m:
        m.setattr(OC, "_settle", lambda *a: (_ for _ in ()).throw(OSError("full")))
        for _ in range(3):
            b.later(1)
    b.later(1)
    for act in ("move", "reorder", "project_pause"):
        assert b.fig(act) == {"not said ?": 1}, act


def test_a_look_that_ends_while_the_project_goes_writes_nothing(b):
    b.begin()
    b.say(("unblock", "T-1", ""))
    co = OW.coordinator(b.svc.control, "proj")
    owner_chat.project_gone(b.svc, "proj")
    OC.look(b.svc, "proj", b.now, co)
    OC.tick(b.svc, set(), b.now)
    assert [b.db.query(f"SELECT * FROM {t}") for t in OC.TABLES] == [[], [], []]


def test_the_rows_of_a_removed_project_go_while_no_look_can_write(b, monkeypatch):
    import threading
    b.begin()
    free = []

    def gone(db, pid):
        t = threading.Thread(target=lambda: free.append(OW._LOCK.acquire(blocking=False)))
        t.start()
        t.join()
    monkeypatch.setattr(OC, "project_gone", gone)
    owner_chat.project_gone(b.svc, "proj")
    assert free == [False]


def test_the_page_says_when_it_was_not_compared(b, monkeypatch):
    b.begin()
    assert b.page()["compare"]["behind"] is False
    with monkeypatch.context() as m:
        m.setattr(OC, "_settle", lambda *a: (_ for _ in ()).throw(OSError("full")))
        b.later(10)
        b.later(1)
        v = b.page()["compare"]
    assert v["behind"] is True and v["seen"] < b.now - 600


def test_another_way_of_counting_starts_clean_and_says_so(b, monkeypatch):
    b.begin()
    for who in ("anna", ""):
        b.blocked()
        b.say(("unblock", "T-1", ""))
        b.now += 300
        if who:
            b.move("T-1", "BLOCKED", "READY", actor=who)
            b.move("T-1", "READY", "IMPLEMENTING")
            b.later(1)
    assert b.fig("unblock") == {"same": 1, "open": 1}
    monkeypatch.setattr(OC, "RULE", OC.RULE + 1)
    b.later(1)
    v = b.page()["compare"]
    assert b.fig("unblock") == {} and v["before"] == 2 and v["since"] == b.now and v["models"][0]["looks"] == 0
    b.now += 60
    b.move("T-1", "BLOCKED", "READY", actor="anna")
    b.later(1)
    assert b.fig("unblock") == {"not said people": 1}


# ------------------------------------------------------------------ whose acts count

OWN = ["engine", "self_heal", "lead_manager", "lead_manager:case-1", "policy", "policy:scope_auto_approve",
       "delegated_policy:lead_manager", "order:so-1", "prep_queue", "prep_queue:pq-1", "crash_guard", "merge",
       "merge_repair", "slot pool", "slotfill", "lane plan (operator)", "timeout default", "model:Reviewer/x",
       "helper:u1", "session ses_1", "standing_budget", "skills_install (a)", "foundry:owner-watch",
       "coordinator (after upgrade, authorized by anna)", "Coordinator vision reviewer",
       "coordinator (decision timeout)", "client-update", "supervisor", "timeout_default", "infra", "renewal"]


@pytest.mark.parametrize("who", OWN)
def test_what_the_coordinator_its_lead_or_a_repair_did_is_its_own(b, who):
    b.begin()
    b.blocked()
    b.say(("unblock", "T-1", ""))
    b.now += 300
    b.move("T-1", "BLOCKED", "READY", actor=who)
    b.later(1)
    assert b.fig("unblock") == {"itself": 1}


@pytest.mark.parametrize("who,unnamed", [("operator", 1), ("", 1), ("anna", 0), ("claude", 0), ("user:anna", 0),
                                         ("phone button (x)", 0), ("anna via launch assistant", 0), ("engineer", 0)])
def test_everybody_else_counts_as_a_person_also_without_a_name(b, who, unnamed):
    """An agent that works for the owner on the command line leaves "operator" or nothing."""
    b.begin()
    b.blocked()
    b.say(("unblock", "T-1", ""))
    b.now += 300
    b.move("T-1", "BLOCKED", "READY", actor=who)
    b.later(1)
    assert b.fig("unblock") == {"same": 1, **({"unnamed": 1} if unnamed else {})}


def test_a_card_in_a_chat_and_a_click_count_as_the_persons_whatever_the_name(b):
    b.begin()
    b.blocked()
    b.say(("unblock", "T-1", ""))
    b.now += 300
    b.click("unblock", "T-1", who="Engine", resolution="x")
    b.move("T-1", "BLOCKED", "READY", actor="Engine (control center)")
    b.later(1)
    assert b.fig("unblock") == {"same": 1} and b.newest("unblock")["by"] == "Engine"


PAUSES = [("paused for the update to v1.2.3", {"actor": "client-update", "note": "paused for the update to v1.2.3"}),
          ("supervisor upgrade u-1", {"actor": "supervisor", "note": "supervisor upgrade u-1"}),
          ("standing order so-1: nothing new starts", {"note": "standing order so-1: nothing new starts"}),
          ("standing order so-1: x", {"actor": "anna (control center)", "note": "lunch"}),      # what an older pause left
          ("paused for the update to v1.2.3", None), ("supervisor upgrade u-1", None), ("standing order so-1: x", None),
          ("", {"actor": "client-update"}), ("", {"note": "supervisor upgrade u-1"})]


@pytest.mark.parametrize("note,status", PAUSES)
def test_a_pause_of_the_project_that_foundry_makes_is_its_own_and_so_is_its_end(b, note, status):
    """The update of the client, an upgrade by the supervisor, a standing order; also where only the note is reported."""
    b.begin()
    b.say(("project_pause", "", ""))
    b.later(5)
    b.board.update(paused=True, pause_note=note)
    b.status = status
    b.later(1)
    b.say(("project_resume", "", ""))
    b.later(5)
    b.flip(False)
    assert b.fig("project_pause") == {"itself": 1} and b.fig("project_resume") == {"itself": 1}
    assert b.newest("project_pause")["by"] in ("client-update", "supervisor", "order")


def test_a_person_who_ends_a_pause_of_foundrys_or_pauses_after_it_counts(b):
    b.begin()
    b.flip(True, "standing order so-1: x")
    b.say(("project_resume", "", ""))
    b.later(5)
    b.click("project_resume")
    b.flip(False)
    assert b.fig("project_resume") == {"same": 1} and b.newest("project_resume")["by"] == "anna"
    b.say(("project_pause", "", ""))
    b.later(5)
    b.flip(True, "until the evening")                    # the command line gives a note and no name
    b.say(("project_resume", "", ""))
    b.later(5)
    b.flip(False)
    assert b.fig("project_pause") == {"same": 1, "unnamed": 1} and b.fig("project_resume") == {"same": 2, "unnamed": 1}


UP = {"upgrade_resume": {"ts": 5.0, "actor": "coordinator (after upgrade, authorized by anna)"}}


@pytest.mark.parametrize("asked,before,after,want", [
    (True, {}, UP, {"itself": 1}),                       # the record says so
    (False, {}, UP, {"itself": 1}),
    (True, {}, {}, {"unsure": 1}),                       # the pause had asked for it, and the record is not there
    (False, UP, UP, {"same": 1, "unnamed": 1}),          # a record of an earlier time
    (False, {}, {"paused": True}, {"unsure": 1}),        # two reports that do not agree
    (False, None, None, {"unsure": 1})])                 # not reported at all
def test_a_project_that_goes_on_after_an_update_was_not_let_go_on_by_a_person(b, asked, before, after, want):
    b.begin()
    b.click("project_pause")
    if before is None:
        b.status = None
        b.db.execute("DELETE FROM cc_project_status")
        b.board.update(paused=True, pause_note="x")
        b.later(1)
    else:
        b.flip(True, "x", actor="anna (control center)", resume_after_upgrade=asked, **before)
    b.say(("project_resume", "", ""))
    b.later(5)
    b.board.update(paused=False, pause_note="")
    b.status = after
    b.later(1)
    assert b.fig("project_resume") == want


@pytest.mark.parametrize("pause,end,want", [
    ({"actor": "client-update"}, {}, "itself"), ({"actor": "anna", "resume_after_upgrade": True}, UP, "itself"),
    ({"actor": "anna", "resume_after_upgrade": True}, {}, "unsure"), ({"actor": "anna"}, {}, "same")])
def test_a_board_that_is_older_than_what_is_said_of_the_pause_changes_nothing(b, pause, end, want):
    b.begin()
    b.flip(True, "", **pause)
    b.say(("project_resume", "", ""))
    b.later(5)
    b.status = {"paused": False, **end}                  # it goes on, and the board does not know it yet
    b.later(1)
    b.board["paused"] = False
    b.later(1)
    f = b.fig("project_resume")
    assert f.pop(want) == 1 and f == ({"unnamed": 1} if want == "same" else {})


def test_a_pause_that_says_neither_who_nor_why_cannot_be_told(b):
    b.begin()
    b.status = None
    b.db.execute("DELETE FROM cc_project_status")
    b.say(("project_pause", "", ""))
    b.later(5)
    b.board["paused"] = True
    del b.board["pause_note"]
    b.later(1)
    assert b.fig("project_pause") == {"unsure": 1} and "does not say who" in b.newest("project_pause")["why"]


PEOPLE = {"operator", "cli", "", "{} (control center)"}


def test_every_name_the_coordinator_and_the_client_write_is_known_here():
    """Who acts in their code is a literal, a constant or a default. A new one has to be put into OWN, or here
    into PEOPLE; a new place that pauses the project has to say who it is (docs/OWNER_WATCH.md)."""
    names, pauses = {}, {}
    for f in [*(ROOT / "foundry_coordinator").rglob("*.py"), *(ROOT / "foundry_client").rglob("*.py")]:
        src, at = f.read_text(encoding="utf-8"), f.relative_to(ROOT).as_posix()
        for m in re.finditer(r'(?:\bactor(?:: str)? ?= ?|\b[A-Z_]*ACTOR ?= ?)f?"([^"]*)"', src):
            names.setdefault(re.sub(r"\{.*\}", "{}", m.group(1)), at)
        n = len(re.findall(r"\.set_project_paused\(", src))
        if n:
            pauses[at] = n
    assert {"engine", "self_heal", "client-update", "supervisor", "lead_manager"} <= set(names)
    assert {n: at for n, at in names.items() if n not in PEOPLE and OC._side(n) != "coordinator"} == {}
    assert pauses == {"foundry_coordinator/assistant.py": 2, "foundry_coordinator/cli.py": 2, "foundry_coordinator/control.py": 2,
                      "foundry_coordinator/orders.py": 2, "foundry_coordinator/supervisor.py": 2, "foundry_client/selfupdate.py": 2}
    for at, words in (("foundry_coordinator/orders.py", "standing order "), ("foundry_coordinator/supervisor.py", "supervisor upgrade "),
                      ("foundry_client/selfupdate.py", "paused for the update to ")):
        assert f'f"{words}' in (ROOT / at).read_text(encoding="utf-8") and words in OC.PAUSE_NOTE


def test_the_prep_queue_leaves_no_name_and_is_known_by_its_words(b):
    b.begin()
    b.say(("pause", "T-1", ""))
    b.now += 300
    b.move("T-1", "IMPLEMENTING", "PAUSED", actor="operator", reason="waits for prep commit pq-1: x")
    b.later(1)
    b.say(("resume", "T-1", ""))
    b.now += 300
    b.move("T-1", "PAUSED", "READY", actor="operator", resumed="hold released by operator")
    b.later(1)
    assert b.fig("pause") == {"itself": 1} and b.fig("resume") == {"itself": 1}


@pytest.mark.parametrize("act,a,z,more", [
    ("pause", "IMPLEMENTING", "PAUSED", {"reason": "Studio reserved for the owner until 12:00"}),
    ("pause", "IMPLEMENTING", "PAUSED", {"reason": "operator pause-and-steer (anna)"}),
    ("unblock", "BLOCKED", "READY", {"resolution": "60 more minutes from anna"})])
def test_a_move_that_is_part_of_something_else_is_not_that_act(b, act, a, z, more):
    b.begin()
    if a == "BLOCKED":
        b.blocked()
    b.say((act, "T-1", ""))
    b.now += 300
    b.move("T-1", a, z, actor="anna", **more)
    b.later(1)
    b.later(5)
    assert b.fig(act) == {"unsure": 1}


def test_more_time_from_the_command_line_by_an_order_and_by_its_own_rule(b):
    b.begin()
    for by, want in (("operator", {"same": 1, "unnamed": 1}), ("order:so-1", {"same": 1, "itself": 1, "unnamed": 1}),
                     ("", {"same": 1, "itself": 2, "unnamed": 1}), ("anna", {"same": 2, "itself": 2, "unnamed": 1})):
        b.say(("more_time", "T-1", "1.5 hours"))
        b.now += 300
        b.notice("T-1", 90, by)
        b.later(1)
        assert b.fig("more_time") == want, by
        b.later(5)


def test_a_slot_given_to_another_project_is_not_a_move_of_a_person(b):
    b.track("ui", "S-9", slot="slot-1")
    b.now += 60
    b.begin()
    b.say(("track_move", "ui", "off its slot"))
    b.later(5)
    b.click("slot_release", slot="slot-1", to="other")
    b.tracks["tracks"][0]["slot"] = ""
    b.later(1)
    assert b.fig("move") == {"itself": 1}


def test_who_planned_a_track_is_not_who_started_it(b):
    b.track("ui", "S-9", state="planned", by="anna")
    b.begin()
    b.say(("start", "S-9", ""))
    b.later(5)
    b.tracks["tracks"][0]["state"] = "running"
    b.later(1)
    assert b.fig("start") == {"same": 1, "unnamed": 1} and b.newest("start")["by"] == ""


# ------------------------------------------------------------------ words that are no "I would do it now"

@pytest.mark.parametrize("words,why", [
    (("pause", "T-1", "if it fails once more"), "on a condition"),
    (("start", "S-1", "after S-2 is complete"), "for later"),
    (("start", "S-1", "later today"), "for later"),
    (("start", "S-1", "tomorrow"), "for later"),
    (("start", "S-1", "tonight"), "for later"),
    (("start", "S-1", "first let the checks end, then start it"), "for later"),
    (("reorder", "S-3", "first, tomorrow"), "for later"),
    (("pause", "T-1, S-1", ""), None),
    (("pause", "T-1 or S-1", ""), "does not name one"),
    (("pause", "everything but T-1", ""), "does not name one"),
    (("more_time", "T-1", "a little"), "how many minutes"),
    (("more_time", "T-1", "30 min"), "another number")])
def test_words_that_mean_something_else_or_everything(b, words, why):
    b.begin()
    b.say(words)
    b.later(4)
    b.now += 60
    if words[0] == "pause":
        b.move("T-1", "IMPLEMENTING", "PAUSED", actor="anna")
    elif words[0] == "start":
        b.track("x", "S-1", slot="slot-1", by="anna")
    elif words[0] == "reorder":
        b.click("queue_reorder", "S-3", position=1)
        b.queue("S-3", "S-1", "S-2")
    else:
        b.click("extend_time", task="T-1", minutes=60)
    b.later(1)
    b.later(3)
    f = b.fig(words[0])
    if why:
        assert f["unsure"] == 1 and "same" not in f and why in b.newest(words[0])["why"]
    else:
        assert f == {"same": 1, "open": 1}


def test_a_persons_own_words_said_again_are_not_its_own(b):
    b.begin()
    b.wrote("I think I will pause T-1 soon")
    b.say(("pause", "T-1", ""))
    b.now += 300
    b.move("T-1", "IMPLEMENTING", "PAUSED", actor="anna")
    b.later(1)
    assert b.fig("pause") == {"unsure": 1} and "had written to the Owner" in b.newest("pause")["why"]


def test_a_persons_words_about_a_sprint_are_about_its_track(b):
    b.begin()
    b.track("ui", "S-1", slot="slot-1")
    b.later(1)
    b.wrote("Move S-1 over to slot-2 later")
    b.say(("track_move", "ui", "to slot-2"))
    b.later(5)
    b.tracks["tracks"][0]["slot"] = "slot-2"
    b.later(1)
    assert b.fig("move") == {"unsure": 1} and "had written to the Owner" in b.newest("move")["why"]


@pytest.mark.parametrize("more,limited,want", [(0, 0, "unsure"), (6, 0, "unsure"), (8, 0, "same"), (8, 1, "unsure")])
def test_old_words_count_as_long_as_they_go_along_with_the_look(b, more, limited, want):
    """The last messages go along whatever their age; for a look without the figures, the last it may see."""
    b.begin()
    b.now -= 5 * 24 * 3600
    b.wrote("I will pause T-1 soon")
    b.db.execute("UPDATE owner_chat_msgs SET open=?", (limited,))
    for _ in range(more):
        b.wrote("how is it going?")
    b.db.execute("INSERT INTO owner_chat_msgs (project, ts, role, text, answers) VALUES ('proj',?,'wake','x',NULL)", (b.now,))
    b.now += 5 * 24 * 3600
    b.say(("pause", "T-1", ""))
    b.now += 300
    b.move("T-1", "IMPLEMENTING", "PAUSED", actor="anna")
    b.later(1)
    assert b.fig("pause") == {want: 1}


# ------------------------------------------------------------------ an older coordinator

def test_a_coordinator_that_reports_less_gives_no_error_and_the_page_says_what_is_not_known(b):
    b.on(LOCAL, compare=True)
    b.sprint("S-1", "QUEUED")
    b.sprint("S-2", "QUEUED")
    b.board, b.tracks = None, None

    def bare(**more):
        b.c.post("/v1/foundry/telemetry/heartbeat", headers=COORD, json={
            "source": {"id": "coordinator:ws", "kind": "coordinator"}, "sent_ts": b.now, "projects": ["proj"]})
    b.beat = bare
    b.later(1)
    b.say(("start", "S-1", ""), ("reorder", "S-2", "first"), ("project_pause", "", ""), ("track_move", "ui", "to slot-2"))
    b.later(1)
    assert b.page()["compare"]["unknown"] == ["tracks", "queue", "project"]
    b.click("track_start", name="ui", sprints=["S-1"], slot="slot-2")       # from the page it is seen all the same
    b.later(12)
    b.later(25 * 60)
    for act in ("reorder", "project_pause", "move"):
        assert b.fig(act)["unsure"] == 1, act
    assert b.fig("start") == {"same": 1}


def test_a_track_without_a_slot_in_the_report_is_not_certain(b):
    b.begin()
    b.say(("start", "S-1", "on slot-2"))
    b.now += 600
    b.track("x", "S-1")
    del b.tracks["tracks"][0]["slot"]
    b.later(1)
    assert b.fig("start") == {"unsure": 1} and b.page()["compare"]["unknown"] == ["slot"]


def test_a_report_that_could_not_be_read_once_is_no_news(b):
    b.track("ui", "S-1", slot="slot-1")
    b.now += 60
    b.begin()
    good, b.tracks = b.tracks, {"error": "locked"}
    b.now += 30
    b.click("track_start", name="ui2", sprints=["S-2"])
    b.later(1)
    b.tracks = good
    b.track("ui2", "S-2", by="anna (control center)")
    b.later(1)
    assert b.fig("start") == {"not said people": 1}


# ------------------------------------------------------------------ tokens, names, and what goes

def test_the_tokens_of_paid_and_local_models_apart_also_when_one_did_not_answer(b):
    b.begin(PAID, LOCAL, paid_tokens_per_day=100_000)
    b.answers = []
    b.say(("wait", "", ""))
    [m] = b.page()["compare"]["models"]
    assert m["tokens"] == {"paid": 1000, "local": 0} and m["model"] == PAID["model"] and m["picked"] is True
    b.pick(LOCAL)
    b.say(("wait", "", ""))
    b.say(("wait", "", ""))
    now, before = b.page()["compare"]["models"]
    assert (now["model"], now["tokens"], now["looks"]) == (LOCAL["model"], {"paid": 0, "local": 2000}, 2)
    assert (before["model"], before["tokens"], before["looks"]) == (PAID["model"], {"paid": 1000, "local": 0}, 1)
    assert OC.split([("a", True, 0), ("b", False, 700), ("a", 1, 900)], 1000) == [
        ("a", True, 700), ("b", False, 200), ("a", True, 100)] and OC.split([], 0) == []
    assert all("tokens" not in m for m in b.page(LIMITED)["compare"]["models"])


def test_a_deleted_user_and_a_removed_project_leave_nothing(b):
    from foundry_router import new_game, owner_chat
    b.begin()
    b.say(("unblock", "T-1", ""))
    b.now += 300
    b.click("unblock", "T-1", who="user:anna")
    b.move("T-1", "BLOCKED", "READY", actor="user:anna (control center)")
    b.later(1)
    assert b.newest("unblock")["by"] == "user:anna" and set(OC.TABLES) <= set(new_game.DATA_TABLES)
    owner_chat.user_gone(b.db, "anna")
    assert b.newest("unblock")["by"] == ""
    owner_chat.project_gone(b.svc, "proj")
    assert [b.db.query(f"SELECT * FROM {t}") for t in OC.TABLES] == [[], [], []]


def test_only_so_many_rows_are_kept(b, monkeypatch):
    monkeypatch.setattr(OC, "CASES", 2)
    b.begin()
    for t in ("S-1", "S-2", "S-3"):
        b.say(("pause", t, ""))
    b.later(61)
    assert [c["of"] for c in [a for a in b.acts() if a["act"] == "pause"][0]["cases"]] == ["S-3", "S-2"]


def test_nothing_in_it_can_send_an_action():
    src = (ROOT / "foundry_router/owner_compare.py").read_text(encoding="utf-8")
    assert "INTO cc_" not in src and "UPDATE cc_" not in src and "create_action" not in src and "svc.pool" not in src


# ------------------------------------------------------------------ what the page draws

def draws(body):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    files = "".join(f"require({json.dumps(str(STATIC / f))});" for f in ("owner_compare.js", "owner_watch.js"))
    r = subprocess.run([node, "-e", f"global.window = {{}}; {files} const W = window.OwnerWatch, C = window.OwnerCompare;"
                        f"const say = v => console.log(JSON.stringify(v));\n{body}"],
                       capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def test_the_card_and_the_drawer_show_the_figures_and_let_no_text_in_as_page(b):
    evil = "<img src=x onerror=alert(1)>"
    b.begin()
    assert "Nothing yet" in draws(f"say(W.cardHtml({json.dumps(b.page())}))")
    b.say(("unblock", "T-1", ""), ("start", evil, evil), ("note", "T-1", "x"))
    b.now += 300
    b.move("T-1", "BLOCKED", "READY", actor=evil)
    b.move("S-3", "READY", "IMPLEMENTING")
    b.track("x", "S-2", by="operator")
    b.later(1)
    card, drawer = draws(f"const v = {json.dumps(b.page())}; say([W.cardHtml(v), W.drawerHtml(v, 'proj')]);")
    assert "<img" not in card + drawer and "&lt;img" in drawer and "Other models" not in card
    for text in ("Said and done", "Try a stopped sprint again", 'data-l="The same">1<', 'data-l="Missing to 10">9<',
                 'data-l="Missing to 20">19<', "cannot be counted", "Ten cases of an action are a first impression, twenty are enough", "<b>qwen-local</b>, the picked model: 1 look, 1,000 tokens, local"):
        assert text in card, text
    assert "the same was done" in drawer and "Not clear which" in drawer and 'id="ow-compare" checked' in drawer
    b.pick(PAID)
    other = draws(f"const v = {json.dumps(b.page())}; say(W.cardHtml(v));")
    small = other[other.index("Other models"):]
    assert "the picked model: 0 looks, no tokens" in other and "<b>qwen-local</b> 1 look, 1,000 tokens, local" in small
    assert "Try a stopped sprint again: 1 compared, 1 the same, 0 different, 0 not said, missing 9 to 10, 19 to 20" in small
    plain = draws(f"const v = {json.dumps(b.page(LIMITED))}; say([W.cardHtml(v), W.drawerHtml(v, 'proj')]);")
    assert "Said and done" in plain[0] and "tokens" not in plain[0] and "ow-compare" not in plain[1]


def test_the_card_says_what_was_counted_without_a_name_and_what_is_behind(b, monkeypatch):
    b.begin()
    b.blocked()
    b.say(("unblock", "T-1", ""))
    b.now += 300
    b.move("T-1", "BLOCKED", "READY", actor="operator")
    b.move("S-3", "READY", "IMPLEMENTING")
    b.later(1)

    def card(**more):
        v = b.page()
        v["compare"].update(more)
        return draws(f"say(W.cardHtml({json.dumps(v)}))")
    text = card()
    assert 'data-l="The same">1<small>1 of them without a name</small>' in text and 'data-l="Different">0<' in text
    assert "was done on the command line" in text
    assert "with 1 sprint or track" in text and "1 not said" in text[text.index("The coordinator by itself"):]
    b.pick(PAID)
    small = card()
    assert "1 the same, 1 of them without a name, 0 different, 0 not said" in small
    b.pick(LOCAL)
    for no in ("Last compared", "way of counting was changed", "clock is not the router"):
        assert no not in text, no
    text = card(behind=True, before=3, unknown=["clock"])
    for yes in ("Last compared", "3 cases from before are kept", "clock is not the router"):
        assert yes in text, yes
    assert "does not report" not in text
    b.say(("pause", "S-3", ""))
    b.now += 300
    b.move("S-3", "IMPLEMENTING", "CANCELLED", actor="anna")
    b.say(("pause", "T-1", ""))
    b.now += 300
    b.move("T-1", "READY", "CANCELLED", actor="operator")
    b.later(1)
    text = card()
    assert 'data-l="Different">2<small>1 of them without a name</small>' in text and 'data-l="The same">0<' in text


def test_without_it_the_card_and_the_drawer_have_nothing_of_it(b):
    b.begin(compare=False)
    card, drawer = draws(f"const v = {json.dumps(b.page())}; say([W.cardHtml(v), W.drawerHtml(v, 'proj')]);")
    assert "Said and done" not in card + drawer and 'id="ow-compare" ><' in drawer


def test_the_page_loads_the_file(b):
    page = (STATIC / "automation.html").read_text(encoding="utf-8")
    assert page.index("/ui/owner_compare.js?v=") < page.index("/ui/owner_watch.js?v=")
    r = b.c.get("/ui/owner_compare.js")
    assert r.status_code == 200 and "OwnerCompare" in r.text
