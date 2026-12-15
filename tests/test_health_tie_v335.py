"""v0.181.335: a failure written in the same clock tick as the success before it reads as
failing (time.time() is coarse on Windows with Python 3.12; test_bench_refused_v292 failed
now and then on it)."""
from foundry_router import health as H
from tests.test_bench_refused_v292 import DOWN, health, _row  # noqa: F401  (fixture)


def test_a_failure_in_the_same_tick_as_a_success_is_newer(health, monkeypatch):  # noqa: F811
    hm, ledger = health
    monkeypatch.setattr(H.time, "time", lambda: 1_000_000.0)    # one tick for both rows
    ledger.call("settled")
    ledger.call("error", "ProtocolError: " + DOWN)
    row = _row(hm)
    assert row["status"] == "failing"
    assert "id" not in row["last_ok"] and "id" not in row["last_error"]


def test_a_success_after_a_failure_in_the_same_tick_is_serving(health, monkeypatch):  # noqa: F811
    hm, ledger = health
    monkeypatch.setattr(H.time, "time", lambda: 1_000_000.0)    # one tick for both rows
    ledger.call("error", "ProtocolError: " + DOWN)
    ledger.call("settled")
    assert _row(hm)["status"] == "serving"


def test_newer_without_ids_counts_the_failure():
    assert H._newer({"at": 5}, {"at": 5}) is True
    assert H._newer({"at": 5}, {"at": 5}, {"err": 1, "ok": 2}) is False
    assert H._newer({"at": 5}, {"at": 5}, {"err": 3, "ok": None}) is True
    assert H._newer({"at": 6}, {"at": 5}, {"err": 1, "ok": 9}) is True


def test_the_ledger_evidence_keeps_its_shape(health):  # noqa: F811
    """The ids go to a side dict; the evidence rows are what they were."""
    hm, ledger = health
    ledger.call("settled")
    ev = hm._ledger_evidence(0)
    ids = hm._row_ids
    [b] = ev
    assert set(ev[b]["last_ok"]) == {"at", "model", "source"}
    assert ids[b]["ok"] is not None and ids[b]["err"] is None
