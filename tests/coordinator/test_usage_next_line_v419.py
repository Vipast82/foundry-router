"""v0.181.419: five sprints of one persona at once, a real router with one local stream, and
Claude and ChatGPT stopped. (This file runs with a coordinator from before v0.181.419 too.)"""
import time

import pytest

from foundry_coordinator import states as S
from foundry_coordinator import usage_hold as UH
from tests.coordinator.helpers import FakeFoundry, coordinator, make_repo, write_profile
from tests.test_budgets import HITS, STATE, ledgered  # noqa: F401 (fixture)
from tests.test_usage_next_v419 import COORD, LOCAL, r  # noqa: F401 (fixture)

GAMES = [f"g{i}" for i in range(5)]


class Door(FakeFoundry):
    """The coordinator's way to the router, for what a stop is about."""

    def __init__(self, client):
        super().__init__()
        self.client = client

    def usage_hold(self, persona, project="", task="", session=""):
        a = self.client.get("/v1/foundry/usage-hold", headers=COORD, params={
            "persona": persona, "project": project, "task": task, "session": session})
        assert a.status_code == 200, a.text
        return a.json()

    def bind(self, session_id, project_id, task_id, run_id, role, persona, parent="", **kw):
        super().bind(session_id, project_id, task_id, run_id, role, persona, parent, **kw)
        a = self.client.post("/v1/foundry/work/sessions", headers=COORD, json={
            "session_id": session_id, "project_id": project_id, "task_id": task_id, "run_id": run_id,
            "role": role, "persona": persona, "parent_session_id": parent})
        assert a.status_code == 200, a.text
        return a.json()


def test_five_sprints_one_place_and_everybody_gets_a_turn(r, tmp_path, monkeypatch):  # noqa: F811
    UH._KEPT.clear()
    asked = []

    def agent(ctx):
        a = r.ask("All", ctx["session_id"])
        asked.append((ctx["project_id"], ctx["session_id"], a.status_code))
        if a.status_code != 200:
            return {"error": f"APIError {a.status_code} {a.text}"}
        return {"writes": {"src/a.txt": "OK"}, "commit": "T1: done"}
    pfs, door = [], Door(r.client)
    for g in GAMES:
        root, _ = make_repo(tmp_path, g, [{"id": "T1", "title": "Make it", "spec": "Write it.",
                                           "scope": ["src/a.txt"]}])
        pf = write_profile(tmp_path, g, root)
        pf.write_text(pf.read_text().replace("Foundry-Kilo-Local", "All").replace("Foundry-Kilo-Sonnet", "All"))
        pfs.append(pf)
    c = coordinator(tmp_path, pfs, {g: agent for g in GAMES}, foundry={g: door for g in GAMES},
                    clock=lambda: time.time() + r.later, max_writers=5)
    r.stop("claude")
    r.stop("gpt")
    STATE["tool_reply"] = "read"                              # a sprint's session has more to do
    # all five were told "go on" in the same half minute: the coordinator keeps an answer that long
    began = time.monotonic()
    assert [UH.why(c.projects[g], "All") for g in GAMES] == [""] * 5
    for g in GAMES:
        c.approve(g, "T1", [], "victor")

    def tasks():
        return {g: c.store.task(g, "T1") for g in GAMES}
    for _ in range(6):
        c.tick()
    assert time.monotonic() - began < 30
    first = [g for g, _, code in asked if code == 200]
    assert len(first) == 1 and HITS == [("strata", LOCAL)]
    if not hasattr(UH, "goes_to"):                            # an older coordinator starts them all
        assert len(asked) == 5
    for g, t in tasks().items():
        if g not in {p for p, _, _ in asked}:                 # this one lets them wait for the seat
            assert t["state"] == S.READY or c.store.holds(g, "T1").count("gpu") == 1   # or its turn
            continue
        assert t["attempt"] == 1 and t["sessions"] == 1, (g, t["state"])
        if g not in first:                                    # refused at its first call
            assert t["state"] == S.PAUSED and t["resume_state"] == S.IMPLEMENTING
            assert t["data"]["resume_session"] and "usage alarm" in t["pause_reason"]
            assert [x.split(":")[0] for x in c.store.holds(g, "T1")] == ["workspace"]
    turns = []
    for _ in range(12):
        r.later += 700                                        # the one before is done or quiet
        UH._KEPT.clear()
        n = len(HITS)
        for _ in range(8):
            c.tick()
        turns.append(len(HITS) - n)
        if all(t["state"] == S.COMPLETE for t in tasks().values()):
            break
    done = tasks()
    assert {g: t["state"] for g, t in done.items()} == {g: S.COMPLETE for g in GAMES}, turns
    assert all(t["attempt"] == 1 for t in done.values())
    # each did it in the session it began with, none was given up, and no call went elsewhere
    assert all(len({s for p, s, _ in asked if p == g}) == 1 for g in GAMES)
    assert {m for _, m in HITS} == {LOCAL}


@pytest.fixture(autouse=True)
def _clean():
    yield
    UH._KEPT.clear()
