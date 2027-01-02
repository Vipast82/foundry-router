"""v0.181.419, usage_next.py: while Claude or ChatGPT is stopped, what runs by itself goes on with
the next model of the persona's own list, stays with it, and waits only when none is left."""
import asyncio
import json
import threading
import time
import types

import pytest

from foundry_router import client_auth, usage_next as un, usage_stop as us
from foundry_router.config import BudgetsConfig, ClientConfig
from foundry_router.guardrails import Verdict
from tests.test_budgets import HITS, STATE, ledgered  # noqa: F401 (fixture)
from tests.test_orchestration import _bind

CLAUDE, GPT, LOCAL = "claude-sonnet-5-5", "gpt-6.1-sol", "qwen-local"
COORD = {"Authorization": "Bearer coord-key"}


@pytest.fixture()
def r(ledgered, client):  # noqa: F811
    """A router with three personas and a switch for each stop."""
    svc = ledgered
    cfg = svc.config_store.config
    cfg.budgets = BudgetsConfig()
    cfg.clients.append(ClientConfig(name="coordinator", key="coord-key", scopes=["orchestration"]))
    svc.pool.backends["strata"].config.helpers_allowed = 0
    for name, ids in (("All", [CLAUDE, GPT, LOCAL]), ("Paid", [CLAUDE, GPT]), ("Only", [CLAUDE]),
                      ("Local-First", [LOCAL, CLAUDE])):
        svc.personas.upsert(name, execution_mode="direct", routing="strict", model_allowlist=ids,
                            pinned_models=ids)
    kept = {m: svc.registry.get(m) for m in (GPT, LOCAL)}
    g, was = svc.usage_guard, svc.usage_guard.clock
    x = types.SimpleNamespace(svc=svc, g=g, client=client, later=0.0)
    g.clock = lambda: time.time() + x.later

    def stop(p):
        g._start(f"daily:m:{p}", "too fast", "d", p)
        assert g.stop(p)
    x.stop = stop
    x.go_on = lambda p: g._finish(g.stop(p), "victor", "override", {})

    def bind(sid, task="T1"):
        assert _bind(client, sid, "game", task, f"run-{task}").status_code == 200
        return sid
    x.bind = bind

    def ask(persona, sid, path="/v1/chat/completions", messages=None, **more):
        return client.post(path, headers={"Authorization": "Bearer kk", "x-session-id": sid}, json={
            "model": persona, "stream": False, **more,
            "messages": messages or [{"role": "user", "content": "hi"}]})
    x.ask = ask
    x.hold = lambda p: client.get("/v1/foundry/usage-hold", headers=COORD, params={"persona": p}).json()
    yield x
    g.clock = was
    svc.db.execute("DELETE FROM usage_moves")
    svc.db.execute("DELETE FROM usage_waits")
    del kept


def who():
    return [m for _, m in HITS]


def events(svc):
    return [e["message"] for e in svc.db.query("SELECT message FROM event_log WHERE source='usage_guard'")
            if "goes on with" in e["message"]]


# ------------------------------------------------------------------ the order

@pytest.mark.parametrize("path", ["/v1/chat/completions", "/api/chat"])
@pytest.mark.parametrize("stream", [False, True])
def test_the_next_model_of_the_list_takes_over(r, path, stream):
    r.bind("s1")
    assert r.ask("All", "s1", path, stream=stream).status_code == 200 and who() == [CLAUDE]
    r.stop("claude")
    a = r.ask("All", "s1", path, stream=stream)
    assert a.status_code == 200 and "ok" in a.text and who() == [CLAUDE, GPT]
    r.stop("gpt")
    a = r.ask("All", "s1", path, stream=stream)
    assert a.status_code == 200 and "ok" in a.text and who() == [CLAUDE, GPT, LOCAL]
    assert [(m["was"], m["model"]) for m in r.svc.db.query("SELECT * FROM usage_moves")] == [(GPT, LOCAL)]
    assert len(events(r.svc)) == 2


@pytest.mark.parametrize("path", ["/v1/chat/completions", "/api/chat"])
def test_it_waits_only_when_nobody_is_left(r, path):
    r.bind("s1")
    r.stop("claude")
    a = r.ask("Only", "s1", path)
    assert a.status_code == 429 and "usage_hold" in a.text and "Claude is stopped" in a.text
    assert r.hold("Only")["hold"] is True and r.hold("Paid")["hold"] is False
    r.stop("gpt")
    a = r.ask("Paid", "s1", path)
    assert a.status_code == 429 and "usage_hold" in a.text and HITS == []
    assert r.hold("Paid")["hold"] is True and r.hold("Paid")["reason"].startswith("Claude is stopped")


def test_the_answer_for_a_coordinator_names_who_takes_over(r):
    assert r.hold("All")["hold"] is False and "next" not in r.hold("All")
    r.stop("claude")
    assert r.hold("All") == {"hold": False, "reason": "", "stopped": "claude",
                             "next": {"backend": "cliproxy", "model": GPT, "local": False}}
    r.stop("gpt")
    assert r.hold("All")["next"] == {"backend": "strata", "model": LOCAL, "local": True}
    assert r.hold("Local-First") == {"hold": False, "reason": ""}
    assert r.svc.db.query("SELECT * FROM usage_moves") == []      # it only reads


def test_asking_writes_nothing_and_is_judged_as_the_sprints_call(r):
    from foundry_router.config import BudgetRule
    cfg = r.svc.config_store.config
    cfg.budgets = BudgetsConfig(rules=[BudgetRule(name="none-for-paid", match={"persona": "Paid", "backend": "cliproxy"},
                                                  max_calls=1, window_minutes=60),
                                       BudgetRule(name="watch", match={"backend": "cliproxy"}, mode="observe",
                                                  max_calls=1, window_minutes=60)])
    r.svc.db.execute("INSERT INTO usage_events (ts, status, backend, model, persona, paid) VALUES (?,?,?,?,?,1)",
                     (time.time(), "settled", "cliproxy", GPT, "Paid"))
    r.stop("claude")

    def rows():
        return [r.svc.db.query_one(f"SELECT COUNT(*) AS n FROM {t}")["n"]
                for t in ("usage_events", "event_log", "ug_state", "usage_moves", "usage_waits")]
    before = rows()
    for _ in range(3):
        assert r.hold("Paid")["hold"] is True and r.hold("All")["next"]["model"] == GPT
    assert rows() == before


def test_with_wait_nothing_is_passed_on(r, monkeypatch):
    monkeypatch.setattr(r.svc.config_store.config.usage_guard, "when_stopped", "wait")
    r.bind("s1")
    r.stop("claude")
    assert r.ask("All", "s1").status_code == 429 and HITS == []
    assert r.hold("All")["hold"] is True and "next" not in r.hold("All")
    [a] = [a for a in r.svc.control.alerts(None, "open", 50) if a["title"].startswith("Claude is stopped")]
    assert "takes over" not in a["detail"] and "The work waits until then" in a["detail"]


def test_a_person_and_a_persona_without_a_stopped_model_see_nothing_of_it(r):
    r.stop("claude")
    assert r.ask("All", "my-own").status_code == 200 and who() == [CLAUDE]
    r.bind("s1")
    assert r.ask("Local-First", "s1").status_code == 200 and who()[1:] == [LOCAL]
    assert r.svc.db.query("SELECT * FROM usage_moves") == []


def test_a_stopped_provider_is_stepped_over_after_a_failure_too(r):
    r.bind("s1")
    r.stop("claude")
    r.svc.personas.upsert("Local-First", execution_mode="direct", routing="strict",
                          model_allowlist=[LOCAL, CLAUDE, GPT], pinned_models=[LOCAL, CLAUDE, GPT])
    STATE["fail"] = ("strata",)
    a = r.ask("Local-First", "s1")
    assert a.status_code == 200 and who()[-1] == GPT and CLAUDE not in who()


def test_one_at_its_cutoff_is_passed_over_as_always(r, monkeypatch):
    real = r.svc.guardrails.check_paid_call

    async def check(m, *a, **kw):
        return Verdict(False, "over its cutoff") if m == GPT else await real(m, *a, **kw)
    monkeypatch.setattr(r.svc.guardrails, "check_paid_call", check)
    r.bind("s1")
    r.stop("claude")
    assert r.hold("All")["next"]["model"] == LOCAL and r.hold("Paid")["hold"] is True
    assert r.ask("All", "s1").status_code == 200 and who() == [LOCAL]
    a = r.ask("Paid", "s1")
    assert a.status_code == 429 and "usage_hold" in a.text and "over its cutoff" in a.text


def test_no_reading_passes_it_on_as_a_stop_does(r, monkeypatch):
    monkeypatch.setattr(r.g, "unguarded", lambda name, p="claude": p == "claude")
    r.bind("s1")
    assert r.ask("All", "s1").status_code == 200 and who() == [GPT]
    assert r.hold("All")["next"]["model"] == GPT


# ------------------------------------------------------------------ it stays

def test_a_session_moves_once_and_stays_when_claude_goes_on(r):
    r.bind("s1")
    r.bind("s2", "T2")
    r.stop("claude")
    r.ask("All", "s1")
    r.go_on("claude")
    from foundry_router.usage_guard import UsageGuard
    r.svc.ledger.usage_take = UsageGuard(r.svc).take          # a restart forgets nothing
    for _ in range(3):
        assert r.ask("All", "s1").status_code == 200
    assert who() == [GPT] * 4 and len(events(r.svc)) == 1
    r.ask("All", "s2")
    assert who()[-1] == CLAUDE                                # a new one starts at the top


def test_when_its_model_is_stopped_the_list_decides_and_claude_comes_last(r):
    r.bind("s1")
    r.stop("claude")
    r.ask("All", "s1")
    r.ask("Paid", "s1")
    r.go_on("claude")
    r.stop("gpt")
    r.ask("All", "s1")
    assert who() == [GPT, GPT, LOCAL]
    assert r.ask("Paid", "s1").status_code == 200 and who()[-1] == CLAUDE      # nobody else is left
    assert [m["persona"] for m in r.svc.db.query("SELECT persona FROM usage_moves")] == ["All"]


def test_a_failure_further_down_is_no_move(r):
    for first in (LOCAL, GPT):
        rest = GPT if first == LOCAL else LOCAL
        r.svc.personas.upsert("Mid", execution_mode="direct", routing="strict",
                              model_allowlist=[first, CLAUDE, rest], pinned_models=[first, CLAUDE, rest])
        r.bind(first)
        if first == LOCAL:
            r.stop("claude")
        STATE["fail"] = ("strata" if first == LOCAL else "cliproxy",)
        assert r.ask("Mid", first).status_code == 200 and who()[-1] == rest
        STATE["fail"] = ()
        assert r.ask("Mid", first).status_code == 200 and who()[-1] == first      # back at its own
    assert r.svc.db.query("SELECT * FROM usage_moves") == [] and events(r.svc) == []


def moves(r):
    return [(m["was"], m["model"]) for m in r.svc.db.query("SELECT * FROM usage_moves")]


@pytest.mark.parametrize("path", ["/v1/chat/completions", "/api/chat"])
@pytest.mark.parametrize("stream", [False, True])
def test_one_error_of_the_new_model_moves_nobody_on(r, path, stream):
    r.bind("s1")
    r.stop("claude")
    r.ask("All", "s1", path)
    row = moves(r)
    assert who() == [GPT] and row == [(CLAUDE, GPT)]
    STATE["fail"] = ("cliproxy",)
    assert r.ask("All", "s1", path, stream=stream).status_code == 200
    assert who()[-1] == LOCAL and moves(r) == row            # this answer only
    STATE["fail"] = ()
    r.ask("All", "s1", path, stream=stream)
    assert who()[-1] == GPT and moves(r) == row and len(events(r.svc)) == 1


def test_an_error_in_the_first_call_moves_it_to_the_one_it_came_to(r):
    r.bind("s1")
    r.stop("claude")
    STATE["fail"] = ("cliproxy",)
    assert r.ask("All", "s1").status_code == 200 and who()[-1] == LOCAL
    assert moves(r) == [(CLAUDE, GPT)]
    STATE["fail"] = ()
    r.ask("All", "s1")
    assert who()[-1] == GPT and moves(r) == [(CLAUDE, GPT)] and len(events(r.svc)) == 1


def test_one_that_cannot_be_reached_is_passed_over_and_that_is_a_move(r):
    r.bind("s1")
    r.stop("claude")
    r.ask("All", "s1")
    r.svc.pool.backends["cliproxy"].healthy = False
    assert r.ask("All", "s1").status_code == 200 and who()[-1] == LOCAL
    assert moves(r) == [(GPT, LOCAL)]
    r.svc.pool.backends["cliproxy"].healthy = True
    r.ask("All", "s1")
    assert who()[-1] == LOCAL                                # it stays with it


def test_after_an_error_nobody_stands_in_the_line(r):
    """The local place is another sprint's: the call waits for a stream there, as after any failure."""
    r.svc.pool.backends["strata"].config.session_hold_seconds = 0
    r.bind("s1")
    r.bind("s2", "T2")
    r.stop("claude")
    r.ask("All", "s2")
    r.stop("gpt")
    r.ask("All", "s1")
    r.go_on("gpt")
    r.g._drop("allow:gpt")
    assert who() == [GPT, LOCAL] and r.g._free("strata", "game/T2") is False
    STATE["fail"] = ("cliproxy",)
    a = r.ask("All", "s2")
    assert a.status_code == 200 and who()[-1] == LOCAL, a.text
    assert sorted(m["model"] for m in r.svc.db.query("SELECT model FROM usage_moves")) == [GPT, LOCAL]


def test_a_request_inside_another_one_keeps_the_outer_ones_model():
    un._CAME.set(None)
    un.begin({"virtual_name": "A"})
    un._CAME.get()["A"] = GPT
    un.begin({"virtual_name": "B"})
    assert un.came_to("A") == GPT and un.came_to("B") == ""
    un.begin({"virtual_name": "A"})
    assert un.came_to("A") == ""
    un._CAME.set(None)


def test_a_call_beside_the_session_moves_it_nowhere(r):
    r.bind("s1")
    r.stop("claude")
    r.ask("All", "s1")
    ctx = types.SimpleNamespace(session_id="s1", project_id="game", work_task_id="T1", persona="All",
                                client_id="kilo", model=LOCAL, backend="strata", paid=False, request_id="q")
    with un.aside():
        assert r.g.take(ctx) == ""
        assert r.g.way(r.svc.personas.get("All"), [LOCAL, GPT]).ids[0] == LOCAL
    assert [m["model"] for m in r.svc.db.query("SELECT model FROM usage_moves")] == [GPT]
    import inspect
    from foundry_router import frontier_assist
    from foundry_router.brain import agent
    assert "aside()" in inspect.getsource(frontier_assist.call_frontier)
    for fn in ("_helper_chat", "_judge_outcome"):
        assert "aside()" in inspect.getsource(getattr(type(r.svc.agent), fn)), agent


def test_a_model_taken_off_the_list_is_not_asked_again(r):
    ids = [CLAUDE, GPT, LOCAL]
    r.svc.personas.upsert("Pinned", execution_mode="direct", routing="flexible", local_bias_strength="prefer_paid",
                          model_allowlist=ids, pinned_models=ids)
    r.bind("s1")
    r.stop("claude")
    assert r.ask("Pinned", "s1").status_code == 200 and who() == [GPT]
    r.svc.personas.upsert("Pinned", model_allowlist=[CLAUDE, LOCAL], pinned_models=[CLAUDE, LOCAL])
    assert r.ask("Pinned", "s1").status_code == 200 and who() == [GPT, LOCAL]


def test_the_owners_pins_come_first_and_everybody_is_looked_at(r, windows):
    windows(CLAUDE, 1_000_000)
    windows(LOCAL, 8_000)
    r.svc.personas.upsert("Pinned", execution_mode="direct", routing="flexible", local_bias_strength="prefer_paid",
                          model_allowlist=[LOCAL, GPT, CLAUDE], pinned_models=[CLAUDE])
    long = [{"role": "user", "content": "word " * 20_000}]
    r.bind("s1")
    r.stop("claude")
    assert r.ask("Pinned", "s1", messages=long).status_code == 200 and who() == [GPT]        # local is too small
    assert [m["model"] for m in r.svc.db.query("SELECT model FROM usage_moves")] == [GPT]
    r.svc.personas.upsert("Pinned", model_allowlist=[LOCAL, CLAUDE], fallback_policy="refuse")
    a = r.ask("Pinned", r.bind("s2", "T2"))
    assert a.status_code == 429 and "set to refuse those" in a.text and who() == [GPT]


def test_a_persona_with_pins_only_is_known_to_the_answer(r):
    r.svc.personas.upsert("Pins", execution_mode="main", routing="flexible", model_allowlist=[],
                          pinned_models=[CLAUDE, LOCAL])
    r.stop("claude")
    assert r.hold("Pins")["next"]["model"] == LOCAL
    [a] = [x for x in r.svc.control.alerts(None, "open", 50) if x["title"].startswith("Claude is stopped")]
    assert "Pins" in a["detail"]


def test_a_row_is_forgotten_after_two_weeks(r):
    r.bind("s1")
    r.stop("claude")
    r.ask("All", "s1")
    r.go_on("claude")
    r.later = un.KEEP_S + 60
    r.ask("All", "s1")
    assert who() == [GPT, CLAUDE]


# ------------------------------------------------------------------ what a model can take

@pytest.fixture()
def windows(r):
    was = {}

    def put(model, n, caps=None):
        row = r.svc.registry.get(model) or {}
        was.setdefault(model, (row.get("context_length"), row.get("capabilities")))
        r.svc.db.execute("INSERT OR IGNORE INTO models (id) VALUES (?)", (model,))
        r.svc.db.execute("UPDATE models SET context_length=?, capabilities=? WHERE id=?",
                         (n, json.dumps(caps) if caps else None, model))
        cache = getattr(r.svc.registry, "invalidate", None)
        if callable(cache):
            cache()
        assert r.svc.registry.get(model)["context_length"] == n
    yield put
    for m, (n, caps) in was.items():
        r.svc.db.execute("UPDATE models SET context_length=?, capabilities=? WHERE id=?", (n, caps, m))


def test_a_conversation_goes_only_where_it_fits_and_is_never_cut(r, windows):
    windows(CLAUDE, 1_000_000)
    windows(GPT, 8_000)
    windows(LOCAL, 200_000)
    long = [{"role": "user", "content": "word " * 20_000}]
    r.bind("s1")
    r.stop("claude")
    a = r.ask("Paid", "s1", messages=long)
    assert a.status_code == 429 and HITS == []
    text = a.json()["error"]["message"]
    assert f"{GPT} can go on with 6,000 tokens and this conversation has about " in text and "usage_hold" in text
    r.ask("Paid", "s1", messages=long)                       # asked again: counted once
    r.ask("Paid", r.bind("s2", "T2"), messages=long)
    [al] = [x for x in r.svc.control.alerts(None, "open", 50) if x["title"].startswith("Claude is stopped")]
    assert al["detail"].endswith("no other model can hold their conversation: 2 sessions.")
    assert r.ask("All", "s1", messages=long).status_code == 200 and who() == [LOCAL]     # the next one
    assert json.dumps(STATE["last_body"]["messages"]).count("word") == 20_000


def test_what_was_cut_for_the_first_model_already_is_no_reason_to_wait(r, windows):
    windows(CLAUDE, 8_000)
    windows(GPT, 8_000)
    r.bind("s1")
    r.stop("claude")
    long = [{"role": "user", "content": "a"}] + [{"role": x, "content": "word " * 900}
                                                 for x in ("assistant", "user") * 12]
    assert r.ask("Paid", "s1", messages=long).status_code == 200 and who() == [GPT]


def test_the_window_is_the_models_own_less_the_answer(r, windows):
    windows(CLAUDE, 500_000)
    windows(GPT, 272_000)
    windows(LOCAL, 262_144)
    r.svc.personas.upsert("All", context_window=262_144, max_output_tokens=32_768)
    p = r.svc.personas.get("All")
    assert [r.g.holds(p, m) for m in (CLAUDE, GPT, LOCAL)] == [467_232, 239_232, 229_376]
    r.svc.personas.upsert("Paid", max_output_tokens=400_000)
    assert r.g.holds(r.svc.personas.get("Paid"), GPT) == 204_000              # at most a quarter
    r.stop("claude")
    r.stop("gpt")
    for n, code in ((228_000, 200), (231_000, 429)):         # the persona's 262,144 would let it by
        need = un.Need([{"role": "user", "content": "x"}])
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("foundry_router.context_guard.estimate", lambda *a, **k: n)
            why = r.g._too_small(p, LOCAL, [CLAUDE, GPT, LOCAL], need)
        assert bool(why) == (code == 429), (n, why)


def test_a_moved_session_that_outgrows_its_model_is_not_cut(r, windows):
    windows(CLAUDE, 1_000_000)
    windows(GPT, 40_000)
    r.bind("s1")
    r.stop("claude")
    assert r.ask("Paid", "s1").status_code == 200 and who() == [GPT]
    long = [{"role": "user", "content": "word " * 60_000}]
    a = r.ask("Paid", "s1", messages=long)                   # its own model is too small by now
    assert a.status_code == 429 and "would have to be cut" in a.text and "usage_hold" in a.text and who() == [GPT]
    h = ask_hold(r, "Paid", "s1")
    assert h["on"] == {"backend": "cliproxy", "model": GPT, "local": False, "holds": 30_000}
    r.go_on("claude")
    assert r.ask("Paid", "s1", messages=long).status_code == 200 and who() == [GPT, CLAUDE]
    assert json.dumps(STATE["last_body"]["messages"]).count("word") == 60_000
    assert r.svc.db.query("SELECT * FROM usage_moves") == []  # an ordinary session again


def ask_hold(r, persona, session, task="T1"):
    return r.client.get("/v1/foundry/usage-hold", headers=COORD, params={
        "persona": persona, "project": "game", "task": task, "session": session}).json()


def test_a_session_nobody_can_take_is_asked_again_only_when_something_changed(r, windows):
    windows(CLAUDE, 1_000_000)
    windows(GPT, 8_000)
    r.bind("s1")
    r.stop("claude")
    assert ask_hold(r, "Paid", "s1")["hold"] is False
    r.ask("Paid", "s1", messages=[{"role": "user", "content": "word " * 20_000}])
    h = ask_hold(r, "Paid", "s1")
    assert h["hold"] is True and h["fits"] is False and "would have to be cut" in h["reason"]
    assert ask_hold(r, "Paid", "s2")["hold"] is False and r.hold("Paid")["hold"] is False   # this one only
    windows(GPT, 400_000)                                    # a larger window: worth a try
    assert ask_hold(r, "Paid", "s1")["hold"] is False
    windows(GPT, 8_000)
    assert ask_hold(r, "Paid", "s1")["hold"] is True
    assert r.ask("Paid", "s1").status_code == 200            # it became short: forgotten
    assert ask_hold(r, "Paid", "s1")["hold"] is False
    r.ask("Paid", "s1", messages=[{"role": "user", "content": "word " * 20_000}])
    r.go_on("claude")
    assert ask_hold(r, "Paid", "s1")["hold"] is False


def test_pictures_go_only_to_one_that_sees_them(r, windows):
    windows(CLAUDE, 1_000_000, ["completion", "vision"])
    windows(GPT, 400_000, ["completion"])
    windows(LOCAL, 200_000, ["completion", "vision"])
    r.bind("s1")
    r.stop("claude")
    pic = [{"role": "user", "content": [{"type": "text", "text": "look"}, {"type": "image_url", "image_url": {
        "url": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="}}]}]
    a = r.ask("Paid", "s1", messages=pic)
    assert a.status_code == 429 and f"{GPT} cannot see the pictures" in a.text and HITS == []
    assert r.ask("All", "s1", messages=pic).status_code == 200 and who() == [LOCAL]


# ------------------------------------------------------------------ the line for the local model

def crowd(r, n=5):
    r.stop("claude")
    r.stop("gpt")
    STATE["tool_reply"] = "read"                             # each comes back with a tool's result
    return [r.bind(f"s{i}", f"T{i}") for i in range(n)]


def test_five_sprints_at_once_one_goes_on_and_four_wait_in_line(r):
    ids, out = crowd(r), {}
    assert r.hold("All")["hold"] is False
    STATE["delay"] = .3
    jobs = [threading.Thread(target=lambda s=s: out.update({s: r.ask("All", s)})) for s in ids]
    [j.start() for j in jobs]
    [j.join() for j in jobs]
    STATE["delay"] = 0
    codes = sorted(a.status_code for a in out.values())
    assert codes == [200, 429, 429, 429, 429] and who() == [LOCAL]
    assert all("waits in line" in a.text and "usage_hold" in a.text for a in out.values() if a.status_code == 429)
    assert len(r.svc.db.query("SELECT * FROM usage_moves")) == 1
    h = r.hold("All")
    assert h["hold"] is True and "waits in line" in h["reason"] and h["line"] is True
    [first] = [s for s, a in out.items() if a.status_code == 200]
    r.later = un.FRESH_S + 30
    assert r.ask("All", first).status_code == 200            # the one that has its place goes on


def test_everybody_gets_a_turn(r):
    ids, done = crowd(r), []
    r.svc.pool.backends["strata"].config.session_hold_seconds = 0      # (the stream is not kept for who had it: 60 s each, for real)
    for turn in range(5):
        for s in ids:
            if r.ask("All", s).status_code == 200:
                done.append(s)
                ids.remove(s)
                break
        assert len(done) == turn + 1
        assert [r.ask("All", s).status_code for s in ids] == [429] * len(ids)
        r.later += un.PLACE_S + 60                           # it was finished or went quiet
    assert sorted(done) == [f"s{i}" for i in range(5)]


def test_a_finished_turn_frees_the_place_and_a_row_alone_holds_none(r):
    a, b = crowd(r, 2)
    r.ask("All", a)
    STATE["tool_reply"] = None                               # its last answer: the turn is over
    r.ask("All", a)
    assert r.ask("All", b).status_code == 429                # (just taken: it counts two minutes)
    r.later = un.FRESH_S + 5
    assert r.hold("All")["hold"] is False and r.ask("All", b).status_code == 200


def test_a_session_with_its_row_is_never_sent_back_into_the_line(r):
    a, b = crowd(r, 2)
    r.ask("All", a)
    r.later = un.PLACE_S + 60                                # a long tool run: its place went to b
    r.svc.pool.backends["strata"].config.session_hold_seconds = 0
    assert r.ask("All", b).status_code == 200
    assert r.ask("All", a).status_code == 200 and who() == [LOCAL] * 3


def test_a_sprints_review_and_sub_agent_share_its_place(r):
    a, b = crowd(r, 2)
    assert r.ask("All", a).status_code == 200
    r.svc.pool.backends["strata"].config.session_hold_seconds = 0
    assert r.ask("All", r.bind("child", "T0")).status_code == 200
    assert r.ask("All", b).status_code == 429


def test_the_last_place_goes_to_one_of_two_that_both_saw_it_free(r):
    crowd(r, 2)
    ctx = [types.SimpleNamespace(session_id=f"s{i}", project_id="game", work_task_id=f"T{i}", persona="All",
                                 client_id="kilo", model=LOCAL, backend="strata", paid=False,
                                 request_id="q") for i in range(2)]
    assert [bool(r.g.take(c)) for c in ctx] == [False, True] and [bool(r.g.take(c)) for c in ctx] == [False, True]


# ------------------------------------------------------------------ the other ways a call can take

def test_the_routers_own_loop_and_the_flexible_personas(r):
    svc, old = r.svc, r.svc.agent.pool
    svc.agent.pool = svc.pool
    for i, m in enumerate((CLAUDE, GPT, LOCAL)):
        svc.registry.upsert_auto(m, source="discovery")
        svc.registry.upsert_benchmark(m, "general_chat", 90 - i, "measured", "independent", confidence=0.9)
    try:
        _flexible(r)
    finally:
        svc.agent.pool = old


@pytest.mark.parametrize("tools", [False, True])
@pytest.mark.parametrize("full", [False, True])
def test_an_error_in_the_routers_own_loop_moves_nobody_on(r, monkeypatch, tools, full):
    """The brain's loop (no tools of the client) and the main model's route with them. `full`: the
    local place is another sprint's."""
    svc = r.svc
    monkeypatch.setattr(svc.agent, "pool", svc.pool)
    svc.pool.backends["strata"].config.session_hold_seconds = 0
    for i, m in enumerate((CLAUDE, GPT, LOCAL)):
        svc.registry.upsert_auto(m, source="discovery")
        svc.registry.upsert_benchmark(m, "general_chat", 90 - i, "measured", "independent", confidence=0.9)
    svc.personas.upsert("Main", execution_mode="main", routing="flexible", model_allowlist=[],
                        pinned_models=[CLAUDE, GPT, LOCAL])
    more = {"tools": [{"type": "function", "function": {
        "name": "read", "parameters": {"type": "object"}}}]} if tools else {}
    s = r.bind(f"e{tools}{full}")
    r.stop("claude")
    if full:
        monkeypatch.setattr(r.g, "_free", lambda *a: False)
    for fail, one in ((("cliproxy",), LOCAL), ((), GPT), (("cliproxy",), LOCAL), ((), GPT)):
        STATE["fail"] = fail
        a = r.ask("Main", s, **more)
        assert a.status_code == 200 and who()[-1] == one, (fail, a.text)
        assert moves(r) == [(CLAUDE, GPT)]
    assert len(events(svc)) == 1


def _flexible(r):
    r.svc.personas.upsert("Main", execution_mode="main", routing="flexible", model_allowlist=[],
                          pinned_models=[CLAUDE, GPT, LOCAL])
    r.svc.personas.upsert("Pinned", execution_mode="direct", routing="flexible", local_bias_strength="prefer_paid",
                          model_allowlist=[], pinned_models=[CLAUDE, GPT, LOCAL])
    tools = [{"type": "function", "function": {"name": "read", "parameters": {"type": "object"}}}]
    r.stop("claude")
    for i, (persona, more) in enumerate((("Main", {}), ("Main", {"tools": tools}), ("Pinned", {}))):
        s = r.bind(f"f{i}")
        a = r.ask(persona, s, **more)
        assert a.status_code == 200 and who()[-1] == GPT, (persona, a.text)
    r.go_on("claude")
    for i, (persona, more) in enumerate((("Main", {}), ("Main", {"tools": tools}), ("Pinned", {}))):
        r.ask(persona, f"f{i}", **more)
        assert who()[-1] == GPT, persona                     # each stays
    assert CLAUDE not in who()
    r.g._drop("allow:claude")                                # (it was let go on: not again at once)
    r.stop("claude")
    r.stop("gpt")
    n = len(HITS)
    r.svc.personas.upsert("Main", execution_mode="main", routing="flexible", model_allowlist=[],
                          pinned_models=[CLAUDE, GPT])
    a = r.ask("Main", r.bind("f9"))
    assert "is stopped" in a.text and "usage_hold" in a.text and len(HITS) == n


def test_a_persona_without_a_list_has_no_order_and_waits(r):
    r.svc.personas.upsert("Free", execution_mode="direct", routing="flexible", model_allowlist=[],
                          pinned_models=[])
    p = r.svc.personas.get("Free")
    client_auth_now = {"client_id": "coordinator", "scopes": ["orchestration"]}
    was = client_auth.current
    client_auth.current = lambda: client_auth_now
    try:
        assert not r.g._goes_on(p) and r.g._goes_on(r.svc.personas.get("All"))
        r.stop("claude")
        assert r.g.way(p, [CLAUDE, LOCAL]).ids == [CLAUDE, LOCAL] and not r.g.way(p, [CLAUDE]).on
        got = r.g.way(r.svc.personas.get("All"), [CLAUDE, GPT, LOCAL])
        assert got.ids == [GPT, LOCAL] and got.held["provider"] == "claude"
    finally:
        client_auth.current = was


def test_a_local_first_persona_never_stands_in_the_line(r):
    r.svc.personas.upsert("Loose", execution_mode="direct", routing="flexible", model_allowlist=[],
                          pinned_models=[CLAUDE, LOCAL])
    r.stop("claude")                                         # its pick is the local model anyway
    assert r.ask("Loose", r.bind("s1")).status_code == 200 and who() == [LOCAL]
    assert r.svc.db.query("SELECT * FROM usage_moves") == []


def test_a_helper_is_admitted_on_a_later_route_and_a_pinned_one_waits(r, monkeypatch):
    async def fine(be, m, **kw):
        return {"backend": be, "model": m, "state": "admit", "reason": "fine", "next_eligible": None,
                "source": "local" if be == "strata" else "usage"}
    monkeypatch.setattr(r.svc.quota_gate, "evaluate", fine)
    monkeypatch.setattr(r.svc.quota_gate, "evaluate_fresh", fine)
    monkeypatch.setattr(r.svc.config_store.config.helper_policy, "optional_enabled", True)

    def ask(p):
        return r.client.get("/v1/foundry/helpers/admission", headers=COORD, params={"persona": p}).json()
    r.stop("claude")
    a = ask("All")
    assert a["admit"] and a["pinned"] and a["route"]["model"] == GPT and not a["usage_hold"]
    r.stop("gpt")
    a = ask("All")                                           # the local one is the sprint's own
    assert not a["admit"] and a["usage_hold"] and not a["pinned"] and len(a["fallbacks_ineligible"]) == 2
    monkeypatch.setattr(r.svc.config_store.config.usage_guard, "when_stopped", "wait")
    r.go_on("gpt")
    assert not ask("All")["admit"] and ask("All")["usage_hold"]
    monkeypatch.setattr(r.svc.config_store.config.usage_guard, "when_stopped", "next")
    r.client.post("/v1/foundry/work/sessions", headers=COORD, json={
        "session_id": "h1", "project_id": "game", "task_id": "T1", "run_id": "r", "role": "helper",
        "persona": "All", "meta": {"pinned_route": {"backend": "meridian", "model": CLAUDE}}})
    assert r.ask("All", "h1").status_code == 429 and HITS == []


def test_the_helpers_own_list_goes_on_too(app, monkeypatch):
    from foundry_router import frontier_assist
    from foundry_router.pool.protocols import ChatResult
    svc = app.state.services

    async def check(m, *a, **kw):
        return Verdict(False, us.held("a reason"), 120, code="usage_hold") if m == CLAUDE else Verdict(True)

    async def chat(m, *a, **kw):
        return ChatResult(content=f"{m} says"), "x"
    monkeypatch.setattr(svc.guardrails, "check_paid_call", check)
    monkeypatch.setattr(svc.pool, "chat", chat)
    monkeypatch.setattr(svc.pool, "available_models", lambda: [CLAUDE, GPT])
    monkeypatch.setattr(svc.pool, "backend_info", lambda m: {"name": "x", "type": "openai-compatible"})
    got, _ = asyncio.run(frontier_assist.call_frontier(svc, {"frontier_models": [CLAUDE, GPT]}, {}, "c", "s", "u"))
    assert got.text == f"{GPT} says"
    ctx = types.SimpleNamespace(guard=None, messages=[], persona={}, logger=None)
    m, skipped = asyncio.run(svc.agent._helper_model(ctx, {"models": [CLAUDE, GPT]}, "w", {}))
    assert m == GPT and "Claude is stopped" in skipped[0]


# ------------------------------------------------------------------ what is said

def test_one_alert_names_who_takes_over_and_the_box_counts_who_went_on(r):
    r.stop("claude")
    [a] = [x for x in r.svc.control.alerts(None, "open", 50) if x["title"].startswith("Claude is stopped")]
    assert f"{GPT} takes over for" in a["detail"] and "Paid" in a["detail"]
    assert "Nobody else is on the list of Only" in a["detail"]
    r.ask("All", r.bind("s1"))
    r.ask("All", "s1")
    [box] = r.g.boxes()
    assert box["moved"] == 1 and len(events(r.svc)) == 1
    [line] = events(r.svc)
    assert line == f"Claude is stopped: All goes on with {GPT} and stays with it (session s1)"
    assert len([x for x in r.svc.control.alerts(None, "open", 50) if x["kind"] == "usage"]) == 1
