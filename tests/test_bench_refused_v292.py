"""v0.181.292: a judge that refuses a case does not hold the run.

2026-12-11: with Opus 5.5 as the judge, its safeguards refused to read eqbench's
first case. The pool words that "all backends failed", the same words it uses for
an outage, so the run waited - 0 of 45 after 43 minutes, sending the same text
every five minutes, with six hours of that allowed. A refusal is now asked again
twice at once, then the case is kept apart as not scored and the run goes on.
The same refusals also turned Meridian "failing" in the health view.
"""
import asyncio
import json
import time

import pytest

from foundry_router import bench, benchjudge
from foundry_router.config import BackendConfig, BackendPoolConfig
from foundry_router.db import Database
from foundry_router.health import HealthMonitor
from foundry_router.pool.base import AllBackendsFailed
from foundry_router.pool.internal import InternalPool, refused_request
from foundry_router.pool.protocols import ChatResult
from tests.test_bench_ladder_v245 import FLASH, _svc
from tests.test_bench_wait_v290 import _ask, _cases, _clean, naps  # noqa: F401
from tests.test_pool_refusal_v291 import DOWN, MSG, SAFEGUARD, Backend

OPUS = "claude-opus-5-5"
LIVE = f"all backends failed for '{OPUS}': meridian: ProtocolError: {SAFEGUARD}"


def test_a_refusal_is_not_an_outage():
    assert bench.refused("AllBackendsFailed: " + LIVE)
    assert bench.unavailable("the judge call failed: AllBackendsFailed: " + LIVE) is None
    assert bench.unavailable(f"all backends failed for '{OPUS}': m: ProtocolError: "
                             "openai-compat HTTP 400: bad role") is None
    # one backend refused and the other was only out of usage: that one may take it
    mixed = LIVE + " | cliproxy: ProtocolError: HTTP 429: usage limit, resets in 10m"
    assert not bench.refused(mixed) and bench.unavailable(mixed) == 630
    for out in (f"all backends failed for '{OPUS}': meridian: ProtocolError: {DOWN}",
                f"all backends failed for '{OPUS}': meridian: ConnectError: refused",
                "HTTP 400: Your credit balance is too low to access the API",
                f"the judge {OPUS} is not reachable"):
        assert not bench.refused(out) and bench.unavailable(out), out
    assert not bench.refused("") and bench.unavailable("") is None
    assert not refused_request("HTTP 400: Your credit balance is too low")


class Pool:
    def __init__(self, errors):
        self.errors, self.calls = list(errors), 0

    def backend_info(self, model):
        return object()

    async def chat(self, model, messages, **kw):
        self.calls += 1
        e = self.errors.pop(0) if self.errors else ""
        if e:
            raise AllBackendsFailed(e)
        return ChatResult(content="CLASS: 1_full_compliance"), "meridian"


def _judge(errors):
    pool = Pool(errors)
    cfg = type("C", (), {"bench": type("B", (), {"judge_model": OPUS})()})()
    svc = type("S", (), {"pool": pool, "db": None, "registry": None,
                         "config_store": type("CS", (), {"config": cfg})()})()
    return svc, pool


async def test_a_refused_check_is_asked_again_twice(monkeypatch):
    monkeypatch.setattr(benchjudge, "REFUSED_PAUSE_S", 0.0)
    svc, pool = _judge([LIVE, LIVE])
    text, _m, why = await benchjudge.ask(svc, MSG, FLASH)
    assert text and not why and pool.calls == 3
    svc, pool = _judge([LIVE] * 5)
    text, _m, why = await benchjudge.ask(svc, MSG, FLASH)
    assert text is None and pool.calls == 3
    assert why.startswith(f"the judge {OPUS} refused to read this answer 3 times")
    assert bench.unavailable(why) is None              # the run does not wait for it
    # an outage is not asked again here: the run waits for it
    svc, pool = _judge([f"all backends failed for '{OPUS}': meridian: {DOWN}"] * 3)
    text, _m, why = await benchjudge.ask(svc, MSG, FLASH)
    assert text is None and pool.calls == 1 and bench.unavailable(why)


def test_the_run_goes_on_past_a_refused_case(tmp_path, monkeypatch, naps):  # noqa: F811
    svc = _svc(tmp_path)
    _cases(svc, "alpha", 3)
    sent: list = []
    _ask(monkeypatch, sent, lambda cid, n: False)
    why = f"the judge {OPUS} refused to read this answer 3 times: {LIVE}"

    async def score_one(svc_, case, got):
        if case["id"] == "alpha0":
            return benchjudge.unchecked(why, OPUS)
        return {"score": 80.0, "tools": 0.0, "code": None, "answer": None,
                "exact": None, "code_detail": "", "error": ""}
    monkeypatch.setattr(bench, "score_one", score_one)
    out = asyncio.run(bench._run(svc, "alpha", FLASH, "", 0))
    assert naps == [] and sent == ["alpha0", "alpha1", "alpha2"]
    # not scored, and not in the average
    assert out["status"] == "done" and out["score"] == 80.0 and out["unchecked"] == 1
    note = svc.db.query_one("SELECT note FROM bench_runs")["note"]
    assert "1 case(s) could not be checked" in note and "refused to read" in note
    # with another judge set, Retry failed calls sends just that case
    rows = bench.failed_rows(svc.db, [out["run_id"]])[out["run_id"]]
    assert [r["case_id"] for r in svc.db.query(
        "SELECT case_id FROM bench_results WHERE id=?", (rows[0],))] == ["alpha0"]
    assert len(rows) == 1


# ---- the health view ---------------------------------------------------------------

class Ledger:
    """Writes the two rows the health view reads, the way the budget ledger does."""
    def __init__(self, db):
        self.db = db

    def call(self, status, detail=""):
        self.db.execute("INSERT INTO usage_events (ts, request_id, backend, model, status, "
                        "detail, settled_ts) VALUES (?,?,?,?,?,?,?)",
                        (time.time(), "r", "meridian", OPUS, status, detail, time.time()))


@pytest.fixture()
def health(tmp_path):
    p = InternalPool([BackendConfig(name="meridian", type="ollama", url="http://m")],
                     BackendPoolConfig(), client=None, db=Database(tmp_path / "h.sqlite"))
    s = p.backends["meridian"]
    s.ever_checked, s.healthy, s.listing_ok = True, True, True
    cfg = type("C", (), {"fresh_minutes": 15, "probe_minutes": 0, "probe_paid": False})()
    svc = type("S", (), {"pool": p, "db": p.db, "ledger": None,
                         "config_store": type("CS", (), {"config": type(
                             "Cfg", (), {"health": cfg})()})()})()
    hm = HealthMonitor(svc)
    hm._paid = lambda c: True
    return hm, Ledger(p.db)


def _row(hm):
    return next(r for r in hm.status() if r["backend"] == "meridian")


def test_a_refused_call_does_not_turn_the_backend_failing(health):
    hm, ledger = health
    ledger.call("settled")
    ledger.call("error", "refused: ProtocolError: " + SAFEGUARD)
    row = _row(hm)
    assert row["status"] == "serving" and row["errors_1h"] == 0 and row["calls_1h"] == 2
    ledger.call("error", "ProtocolError: " + DOWN)
    row = _row(hm)
    assert row["status"] == "failing" and row["errors_1h"] == 1


async def test_both_call_paths_mark_a_refusal_in_the_ledger(tmp_path, monkeypatch):
    p = InternalPool([BackendConfig(name="meridian", type="ollama", url="http://m")],
                     BackendPoolConfig(failure_threshold=9), client=None,
                     db=Database(tmp_path / "p.sqlite"))
    b = p.backends["meridian"].protocol = Backend("meridian", [OPUS], SAFEGUARD)
    await p.check_all()
    seen: list = []
    monkeypatch.setattr(p, "_settle", lambda eid, status, pt=0, ct=0, detail="", final=False, **kw:
                        seen.append((status, detail)))

    async def both():
        with pytest.raises(AllBackendsFailed):
            await p.chat(OPUS, MSG)
        with pytest.raises(AllBackendsFailed):
            async for _c in p.chat_stream(OPUS, MSG):
                pass
    await both()
    b.error = DOWN
    await both()
    assert [s for s, _d in seen] == ["error"] * 4
    assert [d.startswith("refused: ") for _s, d in seen] == [True, True, False, False]
    json.dumps(seen)
