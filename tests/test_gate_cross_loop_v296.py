"""v0.181.296: the backend slot gate across event loops.

Benchmarks run on their own asyncio.run() loop in a thread (loopclient.py) and
share the pool's FairGate with the server's loop. A slot freed on one loop was
handed to a waiter on the other with fut.set_result() - not thread-safe: the
waiter's loop slept on until its own timeout, holding the slot, with the backend
idle. Live: every Strata eqbench case after a health probe or a chat call waited
its full 300 s and was recorded as 0.
"""
import asyncio
import threading
import time

from foundry_router.pool.internal import FairGate


def _in_thread(coro_fn):
    """Run coro_fn() on its own loop in a thread; returns (thread, box)."""
    box: dict = {}

    def run():
        try:
            box["result"] = asyncio.run(coro_fn())
        except BaseException as e:                                # noqa: BLE001
            box["error"] = e

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t, box


def test_slot_freed_on_another_loop_wakes_the_waiter_at_once():
    g = FairGate(1)
    holder_has_slot = threading.Event()
    waiter_queued = threading.Event()
    release_now = threading.Event()

    async def holder():
        await g.acquire("server", timeout=5)
        holder_has_slot.set()
        while not release_now.is_set():
            await asyncio.sleep(0.01)
        g.release()                       # on the holder's loop, not the waiter's

    async def waiter():
        t0 = time.monotonic()
        task = asyncio.ensure_future(g.acquire("bench", timeout=20))
        while not g.waiters:
            await asyncio.sleep(0.01)
        waiter_queued.set()
        await task
        took = time.monotonic() - t0
        g.release()
        return took

    th1, _ = _in_thread(holder)
    assert holder_has_slot.wait(5)
    th2, box = _in_thread(waiter)
    assert waiter_queued.wait(5)
    t_release = time.monotonic()
    release_now.set()
    th1.join(5)
    th2.join(25)
    assert "error" not in box, box.get("error")
    # it used to sleep until its own 20 s timeout fired
    assert time.monotonic() - t_release < 3.0
    assert g.active == 0 and not g.waiters


def test_grant_to_a_waiter_that_gave_up_passes_the_slot_on():
    """The slot is on its way to a waiter on another loop when that waiter's
    own timeout fires: the slot must go to the next waiter, not be lost."""
    g = FairGate(1)

    async def scenario():
        await g.acquire("server", timeout=5)
        loop = asyncio.get_running_loop()
        gone = loop.create_future()
        gone.cancel()                      # a waiter that has already given up
        from foundry_router.pool.internal import _Waiter
        g.waiters.append(_Waiter(gone, "bench", "A", time.monotonic(), {}, loop=loop))
        g.order.append("bench")
        nxt = asyncio.ensure_future(g.acquire("chat", timeout=5))
        await asyncio.sleep(0.05)
        g.release()
        await asyncio.wait_for(nxt, 2)
        assert g.active == 1
        g.release()
        assert g.active == 0 and not g.waiters

    asyncio.run(scenario())


def test_waiter_on_a_closed_loop_does_not_keep_the_slot():
    """A benchmark thread that ended while queued: its loop is closed, so the
    slot cannot be handed to it and goes to the next waiter or back to free."""
    g = FairGate(1)
    dead = asyncio.new_event_loop()
    fut = dead.create_future()
    dead.close()

    async def scenario():
        await g.acquire("server", timeout=5)
        from foundry_router.pool.internal import _Waiter
        g.waiters.append(_Waiter(fut, "bench", "A", time.monotonic(), {}, loop=dead))
        g.order.append("bench")
        g.release()
        assert g.active == 0 and not g.waiters

    asyncio.run(scenario())


def test_same_loop_handover_is_unchanged():
    g = FairGate(1)

    async def scenario():
        await g.acquire("a", timeout=5)
        t = asyncio.ensure_future(g.acquire("b", timeout=5))
        await asyncio.sleep(0.02)
        assert g.waiting_count() == 1
        g.release()
        await asyncio.wait_for(t, 1)
        assert g.active == 1 and g.served_from_queue == 1
        g.release()
        assert g.active == 0

    asyncio.run(scenario())


def test_many_threads_never_exceed_capacity_or_leak():
    g = FairGate(2)
    peak = {"now": 0, "max": 0}
    lock = threading.Lock()

    async def worker():
        for _ in range(15):
            await g.acquire("w", timeout=20)
            with lock:
                peak["now"] += 1
                peak["max"] = max(peak["max"], peak["now"])
            await asyncio.sleep(0.002)
            with lock:
                peak["now"] -= 1
            g.release()

    threads = [_in_thread(worker) for _ in range(4)]
    for t, box in threads:
        t.join(30)
        assert not t.is_alive()
        assert "error" not in box, box.get("error")
    assert peak["max"] <= 2
    assert g.active == 0 and not g.waiters


# ---- a case that timed out before the model said anything ---------------------

import pytest                                                    # noqa: E402

from foundry_router import bench                                 # noqa: E402
from tests.test_bench_ladder_v245 import FLASH, _svc             # noqa: E402
from tests.test_bench_wait_v290 import _cases, _clean, naps      # noqa: E402,F401

EMPTY = {"content": "", "turns": [], "asked_turns": 2, "tool_calls": [],
         "completion_tokens": 0, "timed_out": 300, "seconds": 300.1}


def test_no_reply_in_time_is_a_failed_call_not_a_zero():
    s = asyncio.run(bench.score_one(None, {"id": "EQ-11", "reference": {
        "eqbench": {"kind": "roleplay"}}}, dict(EMPTY)))
    assert s["score"] is None and s["answer"] is None
    assert s["error"].startswith("no reply within 300 s")
    # the run does not hold on it as an outage, and it is not a judge refusal
    assert bench.unavailable(s["error"]) is None and not bench.refused(s["error"])


def test_anything_said_is_still_scored_as_before():
    assert bench.said_anything({"turns": ["I'm thinking"], "timed_out": 300})
    assert bench.said_anything({"content": "x"})
    assert bench.said_anything({"tool_calls": [{"name": "t"}]})
    assert bench.said_anything({"completion_tokens": 12})
    assert not bench.said_anything(dict(EMPTY))


def test_an_empty_answer_without_a_timeout_is_still_the_models(tmp_path):
    s = asyncio.run(bench.score_one(_svc(tmp_path), {"id": "c", "reference": {
        "content": "ok", "must_include": ["ok"]}}, {"content": "", "seconds": 2.0}))
    assert s["error"] == "" and s["score"] is not None


def test_a_run_keeps_it_out_of_the_average_and_retry_sends_it(tmp_path, monkeypatch,
                                                             naps):  # noqa: F811
    svc = _svc(tmp_path)
    _cases(svc, "alpha", 3)

    async def ask(svc_, model, case, *a, **k):
        if case["id"] == "alpha1":
            return dict(EMPTY)
        return {"content": "ok", "seconds": 1.0, "completion_tokens": 5, "prompt_tokens": 50}
    monkeypatch.setattr(bench, "ask", ask)
    out = asyncio.run(bench._run(svc, "alpha", FLASH, "", 0))
    assert naps == []                                   # not held as an outage
    assert out["status"] == "done" and out["score"] == 100.0
    assert out.get("delivered", 0) == 0
    row = svc.db.query_one("SELECT * FROM bench_results WHERE case_id='alpha1'")
    assert row["score"] is None and row["error"].startswith("no reply within 300 s")
    failed = bench.failed_rows(svc.db, [out["run_id"]])[out["run_id"]]
    assert failed == [row["id"]]


def test_toolsteps_running_out_of_its_wall_is_still_a_miss():
    got = dict(EMPTY, steps={"timed_out": True})
    assert not bench.said_anything(got)
    # left to the steps scorer: its time budget is part of what it measures
    src = __import__("inspect").getsource(bench.score_one)
    assert 'not got.get("steps")' in src


def test_retry_also_sends_the_old_no_reply_zeros(tmp_path, monkeypatch, naps):  # noqa: F811
    svc = _svc(tmp_path)
    _cases(svc, "alpha", 2)

    async def ask(svc_, model, case, *a, **k):
        return {"content": "ok", "seconds": 1.0, "completion_tokens": 5, "prompt_tokens": 50}
    monkeypatch.setattr(bench, "ask", ask)
    out = asyncio.run(bench._run(svc, "alpha", FLASH, "", 0))
    rid = out["run_id"]
    # what 0.181.295 and before saved for an empty timeout
    svc.db.execute("UPDATE bench_results SET score=0.0, error='', "
                   "code_detail='timed_out=300 why=nothing' WHERE case_id='alpha0'")
    svc.db.execute("UPDATE bench_results SET score=0.0, error='', "
                   "code_detail='timed_out=300 kind=roleplay' WHERE case_id='alpha1'")
    want = svc.db.query_one("SELECT id FROM bench_results WHERE case_id='alpha0'")["id"]
    # the one that said something before its time ran out is the model's score
    assert bench.failed_rows(svc.db, [rid]) == {rid: [want]}
