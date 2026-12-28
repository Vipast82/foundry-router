"""v0.181.402: words are counted while they are written, and a speed that no model has is not
shown: an answer handed over at once, or one with a hidden part, gives a time but no speed."""

import asyncio
import types

import pytest

from foundry_router import livecount as L
from foundry_router import perf_history as ph
from foundry_router.config import BackendConfig, BackendPoolConfig
from foundry_router.db import Database
from foundry_router.pool.internal import InternalPool
from foundry_router.pool.protocols import ChatResult

K = ("m", "b")


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def _meter():
    c = Clock()
    return L.Meter(c), c


def _feed(count, clock, pieces):
    """[(seconds to wait, text)]"""
    for wait, text in pieces:
        clock.t += wait
        count.chunk({"content": text, "done": False})


def test_a_steady_stream_shows_its_speed():
    m, c = _meter()
    n = L.Count(m, K)
    _feed(n, c, [(0.1, "word" * 10)] * 100)                # 10 tokens each 0.1 s
    assert n.tokens == pytest.approx(1000)
    assert m.rate(K) == pytest.approx(100, rel=.1)
    assert n.speed() == pytest.approx(100, rel=.05)
    assert n.not_a_speed(1000) == ""


def test_an_answer_handed_over_at_once_is_spread_over_the_time_it_took():
    m, c = _meter()
    n = L.Count(m, K)
    _feed(n, c, [(40.0, "word" * 4000)])                   # 40 s of silence, then 4,000 tokens
    assert n.tokens == 4000
    assert max(m.series(K, 600)) < 500 and m.rate(K, now=c.t + 1) < 500
    assert sum(m.series(K, 60, c.t + 1)) * 10 == pytest.approx(4000, rel=.01)   # none lost
    assert n.speed(c.t + 60) is None
    assert n.not_a_speed(4000)


def test_a_burst_in_the_middle_counts_for_the_pause_before_it():
    m, c = _meter()
    n = L.Count(m, K)
    _feed(n, c, [(0.1, "word" * 5)] * 50 + [(20.0, "word" * 2000)])
    assert max(m.series(K, 600, c.t + 1)) < 500


def test_small_pieces_that_arrive_together_are_a_burst_too():
    m, c = _meter()
    n = L.Count(m, K)
    c.t += 30
    _feed(n, c, [(0.0005, "word" * 10)] * 300)             # 3,000 tokens in 0.15 s
    assert max(m.series(K, 600, c.t + 1)) < 700
    assert n.not_a_speed(3000)
    c.t += 5
    _feed(n, c, [(0.0, "end")])                            # a last word much later changes nothing
    assert n.not_a_speed(3000) == "handed over at once"


def test_a_burst_longer_than_a_second_is_spread_too():
    m, c = _meter()
    n = L.Count(m, K)
    c.t += 60
    _feed(n, c, [(0.02, "word" * 200)] * 100)              # 20,000 tokens in 2 s
    assert max(m.series(K, 600, c.t + 1)) < 1700
    assert sum(m.series(K, 60, c.t + 1)) * 10 == pytest.approx(20000, rel=.01)
    assert n.not_a_speed(20000)


def test_text_that_waited_in_the_middle_still_gives_the_speed():
    """A few words, then a file that a server hands over in one piece: it was written after the
    first word, so the whole call has a speed."""
    m, c = _meter()
    n = L.Count(m, K)
    _feed(n, c, [(0.1, "word" * 5)] * 15 + [(38.0, "word" * 2000)])
    assert n.not_a_speed(2100) == ""
    assert n.speed() == pytest.approx(53, rel=.05)


def test_a_part_that_the_server_says_was_hidden_gives_no_speed():
    m, c = _meter()
    n = L.Count(m, K)
    _feed(n, c, [(0.1, "word" * 5)] * 90)
    assert n.not_a_speed(1000, 550) == "part of it was hidden"
    assert n.not_a_speed(500) == ""
    n.chunk({"thinking": "word" * 150, "done": False})
    assert n.not_a_speed(650, 200) == ""


def test_a_time_that_began_before_the_first_text_is_no_speed():
    """A server says "thinking, not shown" at once, and hands the text over half a minute later."""
    m, c = _meter()
    n = L.Count(m, K)
    c.t += 30
    _feed(n, c, [(0.2, "word" * 100)] * 8)
    assert n.not_a_speed(900) == ""
    assert n.not_a_speed(900, 0, 0.1) == "too fast to be told from a burst"
    m, c = _meter()
    n = L.Count(m, K)
    n.chunk({"thinking": "[not shown]", "done": False})
    c.t += 30
    _feed(n, c, [(0.25, "word" * 83)] * 6)
    assert n.not_a_speed(900, 0, 1.5) == "part of it was hidden"


def test_a_sentence_and_a_small_tool_call_keep_their_speed():
    m, c = _meter()
    n = L.Count(m, K)
    _feed(n, c, [(0.05, "word" * 3)] * 10)
    c.t += 0.7
    n.chunk({"content": "", "done": False, "tool_calls": [{"name": "read", "arguments": "x" * 60}]})
    assert n.not_a_speed(75) == ""


def test_a_summary_of_the_thinking_is_not_the_thinking():
    m, c = _meter()
    n = L.Count(m, K)
    c.t += 1
    n.chunk({"thinking": "word" * 150, "done": False})
    _feed(n, c, [(0.1, "word" * 5)] * 300)
    assert n.not_a_speed(2500, 1000) == "part of it was hidden"
    assert n.not_a_speed(1650, 150) == ""


def test_an_answer_of_small_tool_calls_is_not_called_hidden():
    m, c = _meter()
    n = L.Count(m, K)
    for i in range(3):
        c.t += 1.4
        n.chunk({"content": "", "done": False, "tool_calls": [{"name": "read", "arguments": "x" * 60}]})
    assert n.not_a_speed(210) == ""


def test_pieces_without_their_text_are_counted_once_over_several_calls():
    m, c = _meter()
    n = L.Count(m, K)
    for k in range(1, 101):
        c.t += 0.05
        n.chunk({"content": "", "done": False, "progress": {"tokens": k}})
        if k in (50, 100):
            n.chunk({"content": "", "done": False,
                     "tool_calls": [{"name": "w", "arguments": "x" * 200}]})
    assert n.tokens == 100


def test_held_text_that_was_no_call_is_counted_once():
    m, c = _meter()
    n = L.Count(m, K)
    c.t += 1
    n.chunk({"content": "", "done": False, "progress": {"tool_chars": 2000, "tool": ""}})
    n.chunk({"content": "x" * 2000, "done": False})
    assert n.tokens == 500
    n.chunk({"content": "x" * 40, "done": False})
    assert n.tokens == 510


def test_hidden_thinking_gives_no_speed():
    m, c = _meter()
    n = L.Count(m, K)
    _feed(n, c, [(0.1, "word")] * 60)
    assert n.not_a_speed(60) == ""
    assert n.not_a_speed(4000) == "part of it was hidden"


def test_a_tool_call_is_counted_while_it_is_written_and_not_twice():
    m, c = _meter()
    n = L.Count(m, K)
    for size in (400, 800, 1200):
        c.t += 1
        n.chunk({"content": "", "done": False, "progress": {"tool_chars": size, "tool": "write"}})
    assert n.tokens == 300
    n.chunk({"content": "", "done": True, "tool_calls": [{"name": "write", "arguments": "x" * 1200}]})
    assert n.tokens == 300
    n.chunk({"content": "", "done": False, "progress": {"prefill": {"processed": 5}}})
    n.chunk({"content": "", "done": False, "progress": {"queued": {"ahead": 2}}})
    assert n.tokens == 300


def test_text_is_weighed_the_same_way_in_every_script():
    assert L.weight("abcd") == 1 and L.weight("") == 0 and L.weight(None) == 0
    assert L.weight("éé") == 1
    assert L.weight({"a": 1}) > 0                          # arguments may be a dict


def test_a_count_never_breaks_an_answer():
    m, _ = _meter()
    n = L.Count(m, K)
    n.chunk({"content": object(), "progress": 7, "tool_calls": 3})
    n.chunk({})


def test_ten_minutes_are_kept_and_no_more():
    m, c = _meter()
    m.add(K, 600)
    assert sum(m.series(K, 60, c.t + 1)) * 10 == pytest.approx(600)
    c.t += L.WINDOW + 5
    assert m.rate(K) == 0 and sum(m.series(K)) == 0
    assert m.keys() == []
    for i in range(L.MAX_KEYS + 20):
        m.add((f"m{i}", "b"), 1)
    assert len(m._rows) == L.MAX_KEYS


def test_a_gap_leaves_no_old_numbers_behind():
    m, c = _meter()
    for _ in range(300):
        c.t += 1
        m.add(K, 50)
    c.t += 400
    m.add(K, 50)
    pts = m.series(K, 60, c.t + 1)
    assert pts[-1] > 0 and pts[25:-1] == [0.0] * 34


# ------------------------------------------------------------------------------ in the pool

class Backend:
    def __init__(self, chunks, done):
        self.chunks, self.done, self.go = chunks, done, asyncio.Event()

    async def list_models(self):
        return ["m"]

    async def chat(self, model, messages, **kw):
        await asyncio.sleep(0)
        return ChatResult(content="hi", prompt_tokens=1, completion_tokens=500)

    async def chat_stream(self, model, messages, **kw):
        for c in self.chunks:
            yield {"content": c, "done": False}
        await self.go.wait()
        yield {"content": "", "done": True, "prompt_tokens": 1, **self.done}


def _pool(tmp_path, backend):
    p = InternalPool([BackendConfig(name="b", type="ollama", url="http://b")],
                     BackendPoolConfig(), client=None, db=Database(tmp_path / "p.sqlite"))
    p.backends["b"].protocol = backend
    return p


async def test_a_running_request_says_how_much_it_wrote(tmp_path):
    b = Backend(["word" * 20, "word" * 5], {"completion_tokens": 25, "eval_duration_ns": 7,
                                            "timing_source": "estimated"})
    p = _pool(tmp_path, b)
    await p.check_all()
    s = p.chat_stream("m", [{"role": "user", "content": "x"}])
    got = []
    while len(got) < 2:                                    # a call that had to wait says so first
        c = await asyncio.wait_for(s.__anext__(), 10)
        got += [c["content"]] if c.get("content") else []
    assert got == ["word" * 20, "word" * 5]
    assert p.active_requests()[0]["written"] == 25
    b.go.set()
    rest = [c async for c in s]
    done = rest[-1]
    assert done["done"] and done["completion_tokens"] == 25
    assert done["timing_source"] == L.BURST                # both pieces came at once
    assert p.active_requests() == []
    assert L.meter_of(p).keys() == [K]


async def test_a_speed_the_server_measured_stays_a_speed(tmp_path):
    b = Backend(["word"], {"completion_tokens": 400, "eval_duration_ns": 10**9,
                           "timing_source": "server"})
    b.go.set()
    p = _pool(tmp_path, b)
    await p.check_all()
    out = [c async for c in p.chat_stream("m", [{"role": "user", "content": "x"}])]
    assert out[-1]["timing_source"] == "server"


async def test_an_answer_in_one_piece_is_counted_when_it_is_there(tmp_path):
    p = _pool(tmp_path, Backend([], {}))
    await p.check_all()
    await p.chat("m", [{"role": "user", "content": "x"}])
    m = L.meter_of(p)
    assert sum(m.series(K, 60, m.clock() + 1)) * 10 == pytest.approx(500, rel=.02)


# ------------------------------------------------------------------------------ what is kept

def test_a_burst_is_kept_as_a_time_without_a_speed(tmp_path):
    from foundry_router.registry.models_db import ModelRegistry
    from foundry_router.telemetry import record_call
    db = Database(tmp_path / "h.sqlite")
    reg = ModelRegistry(db)

    def call(source, ns):
        r = ChatResult(content="x", prompt_tokens=10, completion_tokens=3700)
        r.eval_duration_ns, r.timing_source = ns, source
        record_call(db, reg, model="claude", backend="b", result=r, ttft_ms=900, wall_ms=40000)
    call(L.BURST, 10**9)
    row = db.query("SELECT * FROM perf_samples")[0]
    assert row["decode_tps"] is None and row["timing_src"] == L.BURST
    assert row["eff_tps"] == pytest.approx(92.5)           # tokens / the whole call stays
    assert not (reg.get("claude") or {}).get("last_eval_tps")
    h = ph.query_history(db, hours=24)
    assert h["summary"]["estimated"] == 1                  # still one the server did not time
    assert h["by_model"][0]["estimated"] == 1


def test_an_average_that_held_a_burst_starts_over_once(tmp_path):
    db = Database(tmp_path / "o.sqlite")
    for model, src, ns in (("claude", "estimated", 10**7), ("cloud", "estimated", 10**9),
                           ("card", "server", 10**7)):
        db.execute("INSERT INTO models (id, eval_tps_avg, eval_samples) VALUES (?,900,5)", (model,))
        ph.record_sample(db, model=model, backend="b", prompt_tokens=5, completion_tokens=100,
                         eval_duration_ns=ns, wall_ms=1000, timing_source=src)

    def left():
        return {r["id"]: r["eval_tps_avg"] for r in Database(tmp_path / "o.sqlite").query(
            "SELECT id, eval_tps_avg FROM models WHERE id IN ('claude','cloud','card')")}
    assert left()["claude"] == 900                         # done when the database was made
    db.kv_set("burst_speeds_forgotten", "")
    assert left() == {"claude": None, "cloud": None, "card": 900}      # measured ones stay
    db.execute("UPDATE models SET eval_tps_avg=70 WHERE id='claude'")
    assert left()["claude"] == 70                          # once
    assert len(db.query("SELECT 1 FROM perf_samples")) == 3


def test_an_answer_faster_than_any_model_is_no_speed():
    m, c = _meter()
    n = L.Count(m, K)
    _feed(n, c, [(0.05, "word" * 200)] * 20)               # evenly, 4,000 tokens in 0.95 s
    assert n.not_a_speed(4000) == "too fast to be told from a burst"


def test_the_live_page_shows_no_old_burst_speed(client):
    svc = client.app.state.services
    db = svc.db
    want = {"claude-old": ("estimated", 3700.0, 0), "card": ("server", 1500.0, 1500.0),
            "cloud": ("estimated", 80.0, 80.0)}
    for model, (src, tps, _) in want.items():
        db.execute("INSERT INTO models (id, eval_tps_avg, eval_samples, last_eval_tps) "
                   "VALUES (?,?,?,?)", (model, tps, 3, tps))
        ph.record_sample(db, model=model, backend="b", prompt_tokens=5, completion_tokens=5,
                         eval_duration_ns=10**9, wall_ms=1000, timing_source=src)
        svc.pool._inflight_enter(model, "b")
    got = {m["model"]: m["perf"] for m in client.get("/admin/api/activity").json()["models"]}
    for model, (_, _, shown) in want.items():
        assert got[model]["decode_tps"] == shown and got[model]["last_decode_tps"] == shown, model
