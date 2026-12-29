"""v0.181.419: another model of the persona's list does the work while Claude or ChatGPT is
stopped (usage_hold.goes_to, reseat): its seat, the Lead's rule, what is said about it."""
from types import SimpleNamespace

import pytest

from foundry_coordinator import engine, modelwatch, situation
from foundry_coordinator import states as S
from foundry_coordinator import usage_hold as UH
from tests.coordinator.helpers import FakeFoundry, coordinator, make_repo, run_until, write_ok, write_profile

T1 = {"id": "T1", "title": "Make the thing", "spec": "Write src/a.txt containing OK.", "scope": ["src/a.txt"]}
GPT, QWEN, CLAUDE = "gpt-6.1-sol", "qwen-local", "claude-sonnet-5-5"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(UH, "KEEP_S", 0)
    UH._KEPT.clear()
    yield
    UH._KEPT.clear()


class Router(FakeFoundry):
    """Answers as usage_next.hold_or_next does."""
    to, line, on, served = None, False, None, ()

    def usage_hold(self, persona, project="", task="", session=""):
        self.asks = getattr(self, "asks", []) + [(persona, task, session)]
        if not persona:
            return {"hold": bool(self.to or self.line), "reason": "stopped"}
        if self.line and not task:
            return {"hold": True, "reason": "Claude is stopped; in line", "line": True}
        out = {"hold": False, "reason": ""}
        if self.to:
            out.update(stopped="claude", next={"backend": "b", "model": self.to, "local": self.to == QWEN})
        return {**out, "on": self.on} if session and self.on else out

    def served_models(self, sid):
        return {"served_models": list(self.served), "routes": [
            {"backend": "b", "model": m} for m in self.served]}

    def persona_info(self, persona):
        return {"routes": [{"backend": "b", "model": m} for m in (CLAUDE, GPT, QWEN)]}


@pytest.fixture()
def game(tmp_path):
    root, _ = make_repo(tmp_path, "game", [T1])
    ff = Router()
    pf = write_profile(tmp_path, "game", root, extra='\n[resources]\nclaude_agents = 3\n'
                       'claude_personas = ["Foundry-Kilo-Local"]\n')
    c = coordinator(tmp_path, [pf], {"game": write_ok("src/a.txt")}, foundry={"game": ff})
    c.approve("game", "T1", [], "victor")
    c.ff = ff
    return c


def seats(c, t=None):
    P = c.projects["game"]
    return sorted({r.split("#")[0] for r in c._session_locks(P, t or c.store.task("game", "T1"))}
                  & {"gpu", "claude"})


def test_the_seat_is_the_one_of_the_model_that_does_the_work(game):
    assert seats(game) == ["claude"]
    game.ff.to = GPT
    assert seats(game) == []
    game.ff.to = QWEN
    assert seats(game) == ["gpu"]


def test_its_own_place_in_the_line_is_no_reason_to_wait(game):
    P, t = game.projects["game"], game.store.task("game", "T1")
    game.ff.to, game.ff.line = QWEN, True
    assert UH.why(P, "Foundry-Kilo-Local").startswith("waiting: Claude is stopped")
    assert UH.why(P, "Foundry-Kilo-Local", t) == "" and seats(game) == ["gpu"]


def test_a_running_session_changes_its_seat_once_and_keeps_it_after_the_stop(game):
    P, sid = game.projects["game"], "ses_1"
    game.store.save_session = getattr(game.store, "save_session", None)
    game.store.x("UPDATE tasks SET state=?, session_id=? WHERE task_id='T1'", (S.IMPLEMENTING, sid))
    game.store.session = lambda s: {"persona": "Foundry-Kilo-Local"}
    game.store.acquire(["claude"], "game", "T1")
    UH.reseat(game, P, game.store.task("game", "T1"), sid)
    assert game.store.holds("game", "T1") == ["claude"]       # nothing is stopped
    game.ff.to, game.ff.on = QWEN, {"backend": "b", "model": QWEN, "local": True}
    for _ in range(3):
        UH.reseat(game, P, game.store.task("game", "T1"), sid)
    assert game.store.holds("game", "T1") == ["gpu"]
    ev = [e for e in game.store.q("SELECT * FROM events WHERE kind='usage_moved'")]
    assert len(ev) == 1
    game.ff.to = None                                         # Claude goes on; this session stays
    assert seats(game) == ["gpu"] and not game._stale_fallback_gpu(P, {
        "resource": "gpu", "project_id": "game", "task_id": "T1"})
    assert UH.goes_to(P, "Another", game.store.task("game", "T1")) == {}
    game.store.x("UPDATE tasks SET state=?, session_id='ses_2' WHERE task_id='T1'", (S.IMPLEMENTING,))
    assert seats(game) == ["claude"]                          # a new session starts at the top


def moved(c, model, sid="ses_1", state=S.IMPLEMENTING, **more):
    c.store.x("UPDATE tasks SET state=?, session_id=? WHERE task_id='T1'", (state, sid))
    c.store.session = lambda s: {"persona": "Foundry-Kilo-Local"}
    c.ff.to, c.ff.on = model, {"backend": "b", "model": model, "local": model == QWEN, **more}
    UH.reseat(c, c.projects["game"], c.store.task("game", "T1"), sid)
    return c.store.task("game", "T1")


def test_a_seat_that_was_taken_is_asked_for_again(game):
    game.store.acquire(["gpu"], "game", "T9")
    game.store.acquire(["claude"], "game", "T1")
    t = moved(game, QWEN)
    assert game.store.holds("game", "T1") == [] and t["data"]["usage_moved"]["model"] == QWEN
    game.store.release("game", "T9", ["gpu"])
    game.ff.to = None                                         # also when the stop is over
    UH.reseat(game, game.projects["game"], t, "ses_1")
    assert game.store.holds("game", "T1") == ["gpu"]
    assert len(game.store.q("SELECT * FROM events WHERE kind='usage_moved'")) == 1


def test_one_that_went_back_to_its_first_model_has_its_seat_back(game):
    game.store.acquire(["claude"], "game", "T1")
    t = moved(game, QWEN)
    assert game.store.holds("game", "T1") == ["gpu"]
    P, real = game.projects["game"], game.ff.usage_hold
    game.ff.to = game.ff.on = None
    game.ff.usage_hold = lambda *a, **k: (_ for _ in ()).throw(OSError("no answer"))
    UH.reseat(game, P, t, "ses_1")
    assert game.store.holds("game", "T1") == ["gpu"]          # no answer says nothing
    game.ff.usage_hold = real
    UH._KEPT.clear()
    UH.reseat(game, P, t, "ses_1")
    assert game.store.holds("game", "T1") == ["claude"]
    assert not game.store.task("game", "T1")["data"].get("usage_moved")


def test_a_closeout_and_the_lead_start_at_the_top_again(game):
    t = moved(game, QWEN)
    game.ff.to = game.ff.on = None                            # the stop is over
    P = game.projects["game"]
    assert seats(game) == ["gpu"] and UH.no_local(P, "Foundry-Kilo-Local", False, t) == ""
    game.store.x("UPDATE tasks SET state=? WHERE task_id='T1'", (S.CLOSING,))
    assert seats(game) == ["claude"]
    game.store.merge_data("game", "T1", closeout_session="ses_1")     # its own, passed on itself
    assert seats(game) == ["gpu"]


def test_a_moved_session_is_asked_to_finish_by_its_new_models_window(game, monkeypatch):
    from foundry_coordinator import context_window as CW, infra
    monkeypatch.setattr(CW, "model_limits", lambda P, persona: (500_000, 32_768))
    P = game.projects["game"]
    assert CW.wrapup(P, "x") == int(467_232 * CW.RED)
    t = moved(game, QWEN, holds=229_376)
    on = game._moved(t, "ses_1")
    assert on["moved"]["holds"] == 229_376 and game._moved(t, "ses_2") == {}
    assert CW.wrapup(P, "x", **on) == 229_376 - CW.WRAPUP_MARGIN and CW.hard_stop(P, "x", **on) == 229_376 - 6000
    s = SimpleNamespace(context=225_000)
    monkeypatch.setattr(CW, "ceiling", CW.ceiling)
    assert infra.over_ceiling(P, s, {}, "x") is None and infra.over_ceiling(P, s, {}, "x", **on)
    # and the check of a working session goes by it
    asked = []
    game.projects["game"].client.recent = lambda *a, **k: [{"info": {"role": "assistant", "tokens": {"input": 210_000}}}]
    monkeypatch.setattr(game, "_finish_or_stop", lambda P, t, sid, w: asked.append(w) or "asked")
    assert game._context_guard(P, game.store.task("game", "T1"), "ses_1") is True
    assert asked[0]["usable"] == 229_376 and asked[0]["threshold"] == 205_376
    # a smaller window of the persona's own still counts
    monkeypatch.setattr(CW, "model_limits", lambda P, persona: (100_000, 0))
    assert CW.usable(P, "x", **on) == 100_000


def test_a_session_nobody_can_take_is_not_sent_on_every_five_minutes(game):
    P = game.projects["game"]
    game.ff.to = GPT
    real = game.ff.usage_hold
    game.ff.usage_hold = lambda persona, project="", task="", session="": (
        {"hold": True, "reason": "Claude is stopped; it would have to be cut", "fits": False}
        if session == "ses_1" else real(persona, project, task, session))
    t = game.store.task("game", "T1")
    assert UH.why(P, "Foundry-Kilo-Local", t) == "" and "cut" in UH.why(P, "Foundry-Kilo-Local", t, "ses_1")
    game.store.x("UPDATE tasks SET state=?, resume_state=?, pause_until=1, session_id='ses_1' WHERE task_id='T1'",
                 (S.PAUSED, S.IMPLEMENTING))
    game.store.merge_data("game", "T1", usage_hold="Foundry-Kilo-Local", resume_session="ses_1",
                          resume_action="continue")
    game._paused(P, game.store.task("game", "T1"))
    assert game.store.task("game", "T1")["state"] == S.PAUSED
    game.ff.usage_hold = real
    game._paused(P, game.store.task("game", "T1"))
    assert game.store.task("game", "T1")["state"] != S.PAUSED


def test_the_lead_waits_only_where_it_may_not_use_the_local_model(game):
    P = game.projects["game"]
    assert UH.no_local(P, "Lead", False) == ""
    game.ff.to = GPT
    assert UH.no_local(P, "Lead", False) == ""
    game.ff.to = QWEN
    assert UH.no_local(P, "Lead", True) == ""
    assert "allow_local_route" in UH.no_local(P, "Lead", False) and QWEN in UH.no_local(P, "Lead", False)


def test_the_lead_asks_before_it_takes_a_lock(monkeypatch):
    from foundry_coordinator import lead
    ff = Router()
    ff.to = QWEN
    P, waited = SimpleNamespace(id="g", client=None, foundry=ff), []

    def me(ok):
        return SimpleNamespace(_action=lambda key: None, _usage_waits=waited.append,
                               settings=lambda P: {"allow_local_route": ok},
                               _ws_locks=lambda P: (_ for _ in ()).throw(LookupError("it goes on")))
    args = (P, {"task_id": "T1", "data": {}}, {"case_id": "c"}, "k")
    kw = dict(kind="lead_call", directory="d", persona="Lead", agent="a", permissions=[], title="t",
              text_fn=None, timeout_s=1, diagnosis=True)
    fn = next(f for n, f in vars(lead.LeadManager).items() if callable(f) and "text_fn" in getattr(
        f, "__code__", SimpleNamespace(co_varnames=())).co_varnames and "diagnosis" in f.__code__.co_varnames)
    got = fn(me(False), *args, **kw)
    assert got["status"] == "pending" and "may not use one" in got["waiting"] and waited
    with pytest.raises(LookupError):
        fn(me(True), *args, **kw)


def test_the_stop_is_a_line_in_the_log_and_no_alert_per_session(game):
    P = game.projects["game"]
    game.store.session = lambda s: {"persona": "Foundry-Kilo-Local"}
    game.store.x("UPDATE tasks SET state=?, session_id='ses_1' WHERE task_id='T1'", (S.IMPLEMENTING,))
    game.ff.served = [GPT]
    d = modelwatch.check_served(game, P, game.store.task("game", "T1"))
    assert d["alert_class"] == "watch" and "digest" not in d
    game.store.merge_data("game", "T1", served_alerts={})
    game.ff.to = GPT
    d = modelwatch.check_served(game, P, game.store.task("game", "T1"))
    assert d["digest"] is True and "alert_class" not in d and "usage alarm" in d["text"]
    for served, quiet in (((QWEN,), False), ((GPT, QWEN), False), ((GPT,), True)):
        game.store.merge_data("game", "T1", served_alerts={})
        game.ff.served = served                               # one that nobody asked to take over
        d = modelwatch.check_served(game, P, game.store.task("game", "T1"))
        assert ("digest" in d) is quiet and ("alert_class" in d) is not quiet, served
    moved(game, GPT)
    moved(game, QWEN)                                         # ... and one that was passed on twice
    game.ff.served = (GPT, QWEN)
    game.store.merge_data("game", "T1", served_alerts={})
    assert modelwatch.check_served(game, P, game.store.task("game", "T1"))["digest"] is True


def test_a_review_by_the_model_that_wrote_the_code_is_named(game):
    game.ff.served = [CLAUDE, "Foundry-Kilo-Sonnet"]          # (the stand-in answers as its persona)
    assert run_until(game, lambda: game.store.task("game", "T1")["state"] == S.COMPLETE)
    [rev] = [r for r in game.store.reviews("game", "T1") if r["valid"]]
    assert rev["result"]["same_model"] is True and rev["result"]["served_model"] == "Foundry-Kilo-Sonnet"
    import json
    [e] = game.store.q("SELECT detail FROM events WHERE kind='review'")
    assert "the model that wrote the code" in json.loads(e["detail"])["note"]


def test_an_earlier_session_of_the_sprint_counts_too(game):
    P, t = game.projects["game"], game.store.task("game", "T1")
    for sid, role in (("a", "implementer"), ("b", "implementer"), ("c", "reviewer")):
        game.store.add_session(sid, "game", "T1", "r", role, "implement", 1, "kilo", "p")
    by = {"a": [GPT], "b": [CLAUDE], "c": [QWEN]}
    game.ff.served_models = lambda sid: {"served_models": by.get(sid, [])}
    t["session_id"] = "b"
    assert [UH.same_model(game, P, t, m) for m in (GPT, CLAUDE, QWEN)] == [True, True, False]


def test_another_models_review_is_not(game):
    game.ff.served = [CLAUDE]
    assert run_until(game, lambda: game.store.task("game", "T1")["state"] == S.COMPLETE)
    [rev] = [r for r in game.store.reviews("game", "T1") if r["valid"]]
    assert "same_model" not in rev["result"] and rev["result"]["served_model"]


def test_what_the_router_said_about_the_others_is_kept():
    said = ("usage_hold: Claude is stopped. Nobody else on this persona's list can take it now: gpt-6.1-sol "
            "holds 8,000 tokens and this conversation has about 20,000")
    for text in (said, '{"error": {"message": "%s", "code": "usage_hold"}}' % said):
        assert UH.waits(text).endswith("this conversation has about 20,000"), text
    assert UH.waits("usage_hold: Claude is stopped") == UH.STOPPED
    assert situation and engine
