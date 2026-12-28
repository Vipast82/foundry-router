"""2026-10-27: GF-GATE1's session went 207k -> 230k tokens in one Studio call and died in
Kilo's compaction ("Compaction exhausted"), losing two hours of uncommitted triage. The
handoff ceiling only applied to an IDLE session. Now a BUSY implement session past the stop
line (min(Red 90%, usable - 24k)) is asked to commit and report (stopped first until
v0.181.415, test_finish_request_v415.py), then handed off to a fresh session without
charging an attempt."""

import json

import pytest

from foundry_coordinator import context_window as CW
from foundry_coordinator import states as S
from foundry_coordinator.adapters.base import SessionState
from tests.coordinator.test_lead_e2e import Clock
from tests.coordinator.test_revamp_infra import FlakyKilo, env, events, good

NOT_DONE = "```coordinator-report\n" + json.dumps(
    {"status": "NOT DONE", "summary": "rows 1-40 triaged, committed", "next": "row 41"}) + "\n```"


class BusyKilo(FlakyKilo):
    """The first prompt keeps the session busy while its context grows; abort() ends
    the turn like Kilo does (MessageAbortedError). A prompt sent while it works waits
    until the running step has ended (`holds` polls; None = never) and is read by the
    next step. Measured on Kilo 7.8.32 and OpenCode 2.3.2, also what an abort leaves of
    a message that waits: Kilo calls it unanswered and runs nothing."""

    def __init__(self, script, contexts, holds=1):
        super().__init__(script, down=False)
        self.contexts = list(contexts)
        self.ctx = 0
        self.aborts = []
        self.holds = holds
        self.sent = []                   # (session, was it working, persona, text)
        self.log = {}                    # session -> its messages (role, text)

    def state(self, session_id, *, directory, since_ts):
        s = self.sessions.get(session_id)
        if s is not None and s.get("busy"):
            if self.contexts:
                self.ctx = self.contexts.pop(0)
            if s.get("queued") and self.holds is not None:
                s["queued"] -= 1
                if not s["queued"]:      # the step ended: the next one reads the message
                    s["busy"], s["pending"] = False, True
                    self.log[session_id].append(("assistant", ""))
            return SessionState(status="busy")
        return super().state(session_id, directory=directory, since_ts=since_ts)

    def prompt(self, session_id, text, *, directory, persona, agent):
        s = self.sessions[session_id]
        self.sent.append((session_id, bool(s.get("busy")), persona, text))
        self.log.setdefault(session_id, []).append(("user", text))
        if s.get("busy"):
            s["prompts"].append(text)
            s["queued"] = self.holds or 1
            return
        super().prompt(session_id, text, directory=directory, persona=persona, agent=agent)
        self.log[session_id].append(("assistant", ""))
        if len(s["prompts"]) == 1 and not self.aborts and len(self.starts) == 1:
            s["busy"], s["pending"] = True, False

    def abort(self, session_id, *, directory):
        self.aborts.append(session_id)
        s = self.sessions[session_id]
        if s.get("busy"):
            s["busy"] = False
            s["state"] = SessionState(status="busy", unanswered=True) if s.pop("queued", 0) else \
                SessionState(status="error", error=json.dumps(
                    {"name": "MessageAbortedError", "data": {"message": "Aborted"}}))
        return True

    def transcript(self, session_id, *, directory):
        return [{"info": {"role": role, **({"modelID": "the-model-it-runs-on", "tokens": {
            "input": 500, "output": 90, "cache": {"read": self.ctx - 500, "write": 0}}}
            if role == "assistant" else {})}, "parts": [{"type": "text", "text": text}]}
            for role, text in self.log.get(session_id, [])]


@pytest.fixture(autouse=True)
def window(monkeypatch):
    monkeypatch.setattr(CW, "model_limits", lambda P, persona: (262144, 32768))


def test_the_stop_line_keeps_a_large_tool_result_of_headroom():
    from types import SimpleNamespace
    P = SimpleNamespace(profile=SimpleNamespace(limit=lambda k, d: d))
    assert CW.wrapup(P, "Foundry-Kilo-Local") == 229376 - 24000          # 205,376 < Red
    assert CW.hard_stop(P, "Foundry-Kilo-Local") == 229376 - 6000
    assert CW.context_of([{"info": {"role": "user"}},
                          {"info": {"role": "assistant", "tokens": {
                              "input": 21806, "cache": {"read": 207906}}}}]) == 229712


def test_a_busy_session_near_its_window_commits_and_hands_off_free(tmp_path):
    clock = Clock()
    n = []

    def script(ctx):
        n.append(ctx["prompt"])
        if CW.ASK in ctx["prompt"]:
            return {"writes": {"src/a.txt": "half\n"}, "commit": "T1: wip triage rows 1-40",
                    "final": NOT_DONE}
        return good(ctx)
    k = BusyKilo(script, [150000, 190000, 207000])
    c = env(tmp_path, k, clock)
    for _ in range(30):
        c.tick()
        clock.advance(31)
    t = c.store.task("game", "T1")
    assert t["state"] == S.COMPLETE, (t["state"], t["next_action"])
    assert not k.aborts                                   # asked once, at 207k
    [w] = events(c, "context_wrapup")
    assert w["context"] == 207000 and w["threshold"] == 205376 and w["asked"] is True
    wrap = [p for p in n if CW.ASK in p]
    assert len(wrap) == 1 and "207,000 tokens of 229,376" in wrap[0]
    [h] = events(c, "context_handoff")
    assert "context wrap-up" in h["why"]
    # the fresh session continues from the WIP commit; no attempt was charged
    assert [s["attempt"] for s in k.starts] == [1, 1]
    assert any("rows 1-40 triaged" in p for p in n[-1:])
    assert "context_wrapup" not in (t["data"] or {})


def test_under_the_stop_line_nothing_happens(tmp_path):
    clock = Clock()
    k = BusyKilo(lambda ctx: good(ctx), [120000, 150000])
    c = env(tmp_path, k, clock)
    for _ in range(6):
        c.tick()
        clock.advance(31)
    assert not k.aborts and not events(c, "context_wrapup")
    assert c.store.task("game", "T1")["state"] == S.IMPLEMENTING


class TrimmedKilo(BusyKilo):
    """The router trims every turn and reports only the trimmed size (125k), while its
    guard note says the real history is 215k (2026-11-09 NW-1a)."""

    def transcript(self, session_id, *, directory):
        rows = super().transcript(session_id, directory=directory) or [
            {"info": {"role": "assistant", "tokens": {}}}]
        for m in rows:
            if m["info"]["role"] == "assistant":
                m["info"]["tokens"] = {
                    "input": 500, "output": 90, "cache": {"read": 124500, "write": 0}}
                m["parts"] = [{"type": "reasoning", "text": (
                    "⚠️ context guard: ~215k tokens would overflow the 200k window "
                    "— collapsed 46 older message(s) into a tool ledger → ~124k sent.")}]
        return rows


def test_a_router_trimmed_session_is_handed_off_by_the_guard_note(tmp_path):
    """v0.181.114: the token counts stayed at 125k (the router's trimmed size), so the
    handoff never fired; the router's guard note carries the real size."""
    clock = Clock()
    n = []

    def script(ctx):
        n.append(ctx["prompt"])
        if CW.ASK in ctx["prompt"]:
            return {"writes": {"src/a.txt": "half\n"}, "commit": "T1: wip",
                    "final": NOT_DONE}
        return good(ctx)
    k = TrimmedKilo(script, [125000, 125000, 125000])
    c = env(tmp_path, k, clock)
    for _ in range(30):
        c.tick()
        clock.advance(31)
    t = c.store.task("game", "T1")
    assert t["state"] == S.COMPLETE, (t["state"], t["next_action"])
    [w] = events(c, "context_wrapup")
    assert w["context"] == 215000
    # the wrap-up turn itself is not hard-stopped by the note (it commits the work)
    assert not k.aborts
    assert not [e for e in events(c, "context_handoff") if "hard stop" in e["why"]]
    assert CW.context_of(k.transcript("x", directory=""), guard_notes=False) == 125000
