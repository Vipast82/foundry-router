"""v0.181.415: at the size line (and shortly before the time limit) a working session is ASKED to
commit and report; its running call is not cut off, so the next one still reads what the model has
cached. Measured on Kilo 7.8.32 and OpenCode 2.3.2 (made-up model, 2026-12-28): a message sent
while a step runs is read by the next step, and every request starts byte for byte with the one
before. Stopping stays the way out where asking does not work."""

import pytest

from foundry_coordinator import checks_first
from foundry_coordinator import context_window as CW
from foundry_coordinator import states as S
from foundry_coordinator.adapters.base import SessionState
from tests.coordinator.test_context_guard import NOT_DONE, BusyKilo, window  # noqa: F401
from tests.coordinator.test_infra_outages import _commit
from tests.coordinator.test_lead_e2e import Clock
from tests.coordinator.test_revamp_infra import env, events, good

STOPPED = "The coordinator stopped your last step"


class Lab:
    def __init__(self, tmp_path, contexts=(150000, 207000), holds=1, kilo=BusyKilo, **kw):
        self.clock, self.seen = Clock(), []

        def script(ctx):
            self.seen.append(ctx["prompt"])
            if CW.ASK in ctx["prompt"] or STOPPED in ctx["prompt"]:
                return {"writes": {"src/a.txt": "half\n"}, "commit": "T1: wip rows 1-40",
                        "final": NOT_DONE}
            return good(ctx)
        self.k = kilo(script, contexts, holds=holds, **kw)
        self.c = env(tmp_path, self.k, self.clock)
        self.P = self.c.projects["game"]

    def step(self, n=1, s=31):
        for _ in range(n):
            self.c.tick()
            self.clock.advance(s)

    def task(self):
        return self.c.store.task("game", "T1")

    def stage(self):
        return ((self.task()["data"] or {}).get("context_wrapup") or {}).get("stage")

    def until(self, stage, limit=20):
        for _ in range(limit):
            if self.stage() == stage:
                return
            self.step()
        raise AssertionError((stage, self.stage(), self.task()["next_action"]))

    def session(self):
        return self.c.store.session(self.task()["session_id"])

    def done(self, limit=40):
        for _ in range(limit):
            if self.task()["state"] == S.COMPLETE:
                return True
            self.step()
        raise AssertionError((self.task()["state"], self.task()["next_action"]))

    def free(self):
        return [s["attempt"] for s in self.k.starts] == [1, 1]


def test_it_is_asked_while_it_works_and_nothing_is_cut_off(tmp_path):
    lab = Lab(tmp_path, holds=3)
    lab.until("asked")
    begun = lab.session()["prompt_ts"]
    [ask] = [x for x in lab.k.sent if CW.ASK in x[3]]
    assert ask[1] is True and "207,000 tokens of 229,376" in ask[3]
    assert ask[2] == "the-model-it-runs-on"          # the message never moves the turn to another model
    assert "its running step ends first" in (lab.step() or lab.task()["next_action"])
    assert lab.session()["prompt_ts"] == begun       # the turn's clock goes on while it waits
    lab.done()
    assert not lab.k.aborts and lab.free()
    assert sum(CW.ASK in p for p in lab.seen) == 1 and not any(STOPPED in p for p in lab.seen)
    [h] = events(lab.c, "context_handoff")
    assert "context wrap-up" in h["why"] and any("rows 1-40 triaged" in p for p in lab.seen[-1:])


def test_the_last_part_has_the_full_time_from_when_it_was_asked(tmp_path):
    """Not from when that was noticed: the client counts only replies after this time, and the
    session may have given its last one a few seconds before."""
    lab = Lab(tmp_path, holds=None)
    lab.until("asked")
    sid, asked = lab.task()["session_id"], lab.task()["data"]["context_wrapup"]["ts"]
    begun = lab.session()["prompt_ts"]
    lab.k.log[sid].append(("assistant", ""))
    lab.step()
    assert lab.stage() == "prompted" and lab.session()["prompt_ts"] == asked > begun


def test_a_step_that_does_not_end_is_stopped_after_ten_minutes_and_asked_again(tmp_path):
    lab = Lab(tmp_path, holds=None)
    lab.until("asked")
    lab.step(int(CW.STEP_S / 31) - 1)
    assert not lab.k.aborts and lab.stage() == "asked"
    lab.step(4)
    assert len(lab.k.aborts) == 1
    [e] = events(lab.c, "wrapup_step_stopped")
    assert e["why"] == "its step did not end in 10 min"
    lab.done()
    # Kilo runs nothing after that and leaves the waiting message unread: the second one is read
    assert sum(STOPPED in p for p in lab.seen) == 1 and lab.free() and len(lab.k.aborts) == 1
    assert not events(lab.c, "session_failed")


def test_a_session_that_was_sent_on_after_a_pause_has_its_ten_minutes_again(tmp_path):
    lab = Lab(tmp_path, holds=None)
    lab.until("asked")
    lab.clock.advance(3600)                          # paused for an hour, then sent on
    lab.c.store.update_session(lab.task()["session_id"], prompt_ts=lab.clock())
    lab.step(5)
    assert not lab.k.aborts and lab.stage() == "asked"
    lab.k.log[lab.task()["session_id"]].append(("assistant", ""))
    sent_on = lab.session()["prompt_ts"]
    lab.step()
    assert lab.stage() == "prompted" and lab.session()["prompt_ts"] == sent_on


def test_the_hard_stop_line_does_not_wait_for_the_step(tmp_path):
    lab = Lab(tmp_path, contexts=(150000, 207000, 208000, 224000), holds=None)
    lab.until("asked")
    lab.step(4)
    assert len(lab.k.aborts) == 1
    [e] = events(lab.c, "wrapup_step_stopped")
    assert "hard stop line" in e["why"] and e["waited_s"] < 120
    lab.done()
    assert lab.free() and sum(STOPPED in p for p in lab.seen) == 1


def test_a_message_that_cannot_be_sent_stops_the_session_as_before(tmp_path):
    class NoPost(BusyKilo):
        def prompt(self, session_id, text, **kw):
            if self.sessions[session_id].get("busy"):
                raise OSError("connection reset")
            super().prompt(session_id, text, **kw)
    lab = Lab(tmp_path, kilo=NoPost)
    lab.until("aborted")
    assert len(lab.k.aborts) == 1 and events(lab.c, "context_wrapup")[0]["asked"] is False
    lab.done()
    assert lab.free() and sum(STOPPED in p for p in lab.seen) == 1


def test_a_paused_project_is_sent_nothing(tmp_path):
    lab = Lab(tmp_path)
    lab.step(2)
    lab.c.store.x("UPDATE projects SET paused=1 WHERE project_id='game'")
    lab.step(6)
    assert len(lab.k.aborts) == 1 and len(lab.k.sent) == 1
    lab.c.store.x("UPDATE projects SET paused=0 WHERE project_id='game'")
    lab.done()
    assert lab.free() and sum(STOPPED in p for p in lab.seen) == 1


def test_a_session_that_writes_checks_is_not_asked_to_commit(tmp_path, monkeypatch):
    lab = Lab(tmp_path)
    lab.step(2)
    t = lab.task()
    monkeypatch.setattr(checks_first, "writing", lambda t: True)
    assert lab.c._finish_or_stop(lab.P, t, t["session_id"], {
        "session_id": t["session_id"], "context": 1, "usable": 2, "ts": 0}) == "aborted"
    assert len(lab.k.aborts) == 1 and len(lab.k.sent) == 1
    # and it goes on by its own rules, also when the server says "unanswered" or "stalled" for it
    did = []
    monkeypatch.setattr(checks_first, "step", lambda *a: did.append(a))
    for left in (SessionState(status="busy", unanswered=True), SessionState(status="busy", stalled=True),
                 SessionState(status="idle", final_text="x")):
        lab.k.sessions[t["session_id"]]["state"] = left
        lab.step(s=5)
        assert len(lab.k.sent) == 1 and lab.stage() == "aborted"
    assert did


class OpenCode(BusyKilo):
    """What OpenCode 2.3.2 leaves of an abort with a message waiting (measured)."""

    def abort(self, session_id, *, directory):
        self.sessions[session_id].pop("queued", 0)
        super().abort(session_id, directory=directory)
        self.sessions[session_id]["state"] = SessionState(
            status="error", error='{"name": "aborted", "data": {"message": "Step interrupted"}}')
        return True


def test_opencode_is_asked_again_after_a_late_stop_too(tmp_path):
    lab = Lab(tmp_path, holds=None, kilo=OpenCode)
    lab.until("asked")
    lab.step(int(CW.STEP_S / 31) + 3)
    lab.done()
    assert lab.free() and len(lab.k.aborts) == 1 and sum(STOPPED in p for p in lab.seen) == 1


class EndsNow(BusyKilo):
    """Its turn ends in the very moment it is asked; the message shows `late` polls later, or never."""

    def __init__(self, script, contexts, holds=1, late=2, says="idle"):
        super().__init__(script, contexts, holds)
        self.late, self.says = late, says

    def prompt(self, session_id, text, *, directory, persona, agent):
        s = self.sessions[session_id]
        if not s.get("busy"):
            return super().prompt(session_id, text, directory=directory, persona=persona, agent=agent)
        self.sent.append((session_id, True, persona, text))
        s["busy"], s["later"] = False, text
        s["state"] = self._apply(directory, {"final": "still at it"}) if self.says == "idle" else \
            SessionState(status="busy", unanswered=True)

    def state(self, session_id, *, directory, since_ts):
        s = self.sessions[session_id]
        if s.get("later") and self.late is not None:
            self.late -= 1
            if self.late < 0:
                text = s.pop("later")
                s["prompts"].append(text)
                self.log[session_id] += [("user", text), ("assistant", "")]
                s["pending"] = True
        return super().state(session_id, directory=directory, since_ts=since_ts)


@pytest.mark.parametrize("says", ["idle", "unanswered"])
def test_a_turn_that_ends_in_that_moment_is_not_taken_for_the_answer(tmp_path, says):
    lab = Lab(tmp_path, kilo=EndsNow, says=says)
    lab.until("asked")
    lab.step(2, s=5)
    assert lab.task()["state"] == S.IMPLEMENTING and len(lab.k.starts) == 1    # it still waits
    lab.done()
    assert lab.free() and sum(CW.ASK in p for p in lab.seen) == 1 and not lab.k.aborts


@pytest.mark.parametrize("says", ["idle", "unanswered"])
def test_a_message_that_never_arrived_is_asked_again(tmp_path, says):
    """Also what a restart between noting the request and sending it leaves."""
    lab = Lab(tmp_path, kilo=EndsNow, late=None, says=says)
    lab.until("asked")
    lab.done()
    assert lab.free() and not lab.k.aborts
    assert sum(STOPPED in p for p in lab.seen) == 1 and not any(CW.ASK in p for p in lab.seen)


def test_nothing_sends_it_on_before_it_is_asked_again(tmp_path):
    """Its turn ended without a report and its plan has open steps: at the size line that is not
    a reason to tell it to continue."""
    lab = Lab(tmp_path, kilo=EndsNow, late=None)
    lab.P.adapter.pending_build_steps = lambda *a: ["step 3"] if lab.stage() else None
    lab.until("asked")
    lab.done()
    sid = lab.k.sent[0][0]
    assert [CW.ASK in x[3] or STOPPED in x[3] for x in lab.k.sent if x[0] == sid] == [False, True, True]


def test_each_time_it_reaches_a_line_it_can_be_asked(tmp_path):
    key = Lab(tmp_path).c._wrapup_key
    assert len({key({"ts": 100.0}), key({"ts": 900.0}), key({"ts": 100.0, "again": True}),
                key({"ts": 100.0, "reason": "timeout"})}) == 4


def test_the_time_limit_does_not_cut_off_a_session_that_was_asked(tmp_path):
    lab = Lab(tmp_path, contexts=(), holds=None)
    lab.P.profile.limits["session_timeout_minutes"] = 20
    lab.step(3, s=0)
    _commit(lab.P.profile.workspace, "src/a.txt", "half\n", "T1: wip half")
    lab.clock.advance(13 * 60)
    lab.until("asked")
    lab.step(15)                                     # past the 20 minutes, its step still runs
    assert not lab.k.aborts and lab.stage() == "asked"
    lab.k.sessions[lab.task()["session_id"]]["queued"], lab.k.holds = 1, 1       # now it ends
    lab.done()
    assert lab.free() and not lab.k.aborts
    assert sum("it has run 13 of its 20 minutes" in p for p in lab.seen) == 1
    assert any("timeout wrap-up" in h["why"] for h in events(lab.c, "context_handoff"))


def msgs(*rows):
    return [{"info": {"role": r, **({"modelID": x} if r == "assistant" and x else {})},
             "parts": [{"type": "text", "text": x if r == "user" else ""}]} for r, x in rows]


class Log:
    def __init__(self, rows, newest=None):
        self.rows, self.whole = rows, 0
        if newest:
            self.recent = lambda sid, *, directory, n: self.rows[-newest:]

    def transcript(self, sid, *, directory):
        self.whole += 1
        return self.rows


@pytest.mark.parametrize("rows,read", [
    ([("user", "go"), ("assistant", "m")], False),                              # never arrived
    ([("user", "go"), ("assistant", "m"), ("user", CW.ASK + " x")], False),     # waits
    ([("user", "go"), ("user", CW.ASK + " x"), ("assistant", "m")], True),
    ([("user", CW.ASK + " x"), ("assistant", "m"), ("user", "a note"), ("assistant", "m")], True),
])
def test_what_the_conversation_says(rows, read):
    assert CW.taken(Log(msgs(*rows)), "s", "d") is read


def test_the_servers_own_summary_is_not_a_reply():
    rows = msgs(("assistant", "a"), ("user", CW.ASK + " x"), ("assistant", "the-summary-model"))
    rows[-1]["info"].update(summary=True, mode="compaction")
    assert CW.taken(Log(rows), "s", "d") is False and CW.running_model(Log(rows), "s", "d") == "a"
    assert CW.taken(Log(rows + msgs(("assistant", "a"))), "s", "d") is True


def test_opencode_2_messages_as_it_sends_them():
    from foundry_coordinator.adapters.oc2 import to_oc1_messages
    raw = [{"id": "m1", "type": "user", "text": "go", "time": {"created": 1}},
           {"id": "m2", "type": "assistant", "time": {"created": 2}, "model": {"id": "a"}, "content": []},
           {"id": "m3", "type": "user", "text": CW.ASK + " x", "time": {"created": 3}}]
    more = {"id": "m4", "type": "assistant", "time": {"created": 4}, "model": {"id": "a"}, "content": []}
    assert CW.taken(Log(to_oc1_messages(raw)), "s", "d") is False
    assert CW.taken(Log(to_oc1_messages(raw + [more])), "s", "d") is True


def test_a_long_last_turn_is_looked_up_whole():
    rows = msgs(("user", CW.ASK + " x"), *[("assistant", "m")] * 9)
    log = Log(rows, newest=3)
    assert CW.taken(log, "s", "d") is True and log.whole == 1
    short = Log(rows[:2], newest=3)
    assert CW.taken(short, "s", "d") is True and short.whole == 0


def test_the_model_of_the_running_turn():
    assert CW.running_model(Log(msgs(("user", "x"), ("assistant", "a"), ("assistant", "b"),
                                     ("assistant", ""))), "s", "d") == "b"
    assert CW.running_model(Log(msgs(("user", "x"))), "s", "d") == ""
    assert CW.running_model(object(), "s", "d") == ""
