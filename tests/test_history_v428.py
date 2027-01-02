"""v0.181.428: the history file (history.py), the facts about every call for good."""

import json
import re
import sqlite3
import time
import types
from datetime import datetime, timezone
from pathlib import Path

import pytest

from foundry_router import budget, datatools, history as H, perf_history as ph, usage_guard, users
from foundry_router.config import HistoryConfig
from foundry_router.db import Database

ROOT = Path(H.__file__).parent
NOW = 1_800_000_000.0
DAY = 86400.0


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


class Box:
    """A router's data folder: its database, the history file beside it, a clock."""

    def __init__(self, folder, name="d.sqlite"):
        self.folder, self.cfg, self.now = folder, HistoryConfig(), NOW
        self.db = Database(folder / name)
        for sql in (usage_guard.SCHEMA[-1], "ALTER TABLE ug_weekly ADD COLUMN five REAL", "ALTER TABLE ug_weekly ADD COLUMN five_resets_at REAL",
                    users.SCHEMA[0]):
            self.db.execute(sql)
        self.h = self.open()

    def open(self, version="1.0"):
        self.h = H.History(self.db, self.folder / H.NAME, lambda: self.cfg, clock=lambda: self.now, version=version)
        return self.h

    def sample(self, rid="r1", ago=60.0, model="opus", conn="cloud", label="", **more):
        row = {"ts": iso(self.now - ago), "model": model, "backend": conn, "persona": "Implementer", "mode": "stream",
               "prompt_tokens": 1000, "completion_tokens": 200, "cached_tokens": 800, "cache_write_tokens": 50,
               "reasoning_tokens": 20, "ttft_ms": 900.0, "wall_ms": 4000, "queue_ms": 5.0, "finish_reason": "stop",
               "run_label": label, "request_id": rid, "client_id": "kilo", "project_id": "game", "work_task_id": "S-1",
               "run_id": "run1", "role": "implementer", "conversation": "c1", **more}
        self.db.execute(f"INSERT INTO perf_samples ({','.join(row)}) VALUES ({','.join('?' * len(row))})", tuple(row.values()))
        return row

    def ledger(self, rid="r1", ago=64.0, status="settled", model="opus", conn="cloud", took=4.0, **more):
        row = {"ts": self.now - ago, "settled_ts": self.now - ago + took if status != "reserved" else None, "request_id": rid,
               "client_id": "kilo", "session_id": "s1", "persona": "Implementer", "backend": conn, "model": model,
               "account": "", "paid": 0, "status": status, "input_tokens": 1000, "output_tokens": 200, "rule": "",
               "detail": "", "project_id": "game", "work_task_id": "S-1", "run_id": "run1", "role": "implementer",
               "purpose": "main", "user": None, **more}
        self.db.execute(f"INSERT INTO usage_events ({','.join(row)}) VALUES ({','.join('?' * len(row))})", tuple(row.values()))
        return self.db.query_one("SELECT MAX(id) AS i FROM usage_events")["i"]

    def rows(self, sql, *params):
        con = sqlite3.connect(self.folder / H.NAME)
        con.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in con.execute(sql, params)]
        finally:
            con.close()

    def calls(self, order="ts, id"):
        return self.rows(f"SELECT * FROM calls ORDER BY {order}")

    def copy(self, **kw):
        out = self.h.copy(**kw)
        assert self.h.error == "", self.h.error
        return out

    def left(self, table):
        return self.db.query_one(f"SELECT COUNT(*) AS n FROM {table}")["n"]


@pytest.fixture()
def box(tmp_path):
    b = Box(tmp_path)
    yield b
    b.h.close()
    b.db.close()


# ------------------------------------------------------------------------------ what is copied

def test_a_call_is_there_with_the_figures_of_its_sample(box):
    box.ledger()
    s = box.sample()
    box.copy()
    (c,) = box.calls()
    assert (c["tokens_in"], c["tokens_out"], c["tokens_cached"], c["tokens_cache_new"], c["tokens_think"]) == \
        tuple(s[k] for k in ("prompt_tokens", "completion_tokens", "cached_tokens", "cache_write_tokens", "reasoning_tokens"))
    assert (c["wait_ms"], c["wall_ms"], c["queue_ms"]) == (900.0, 4000, 5.0)
    assert (c["conn"], c["model"], c["persona"], c["client"], c["project"], c["sprint"], c["run"], c["role"]) == \
        ("cloud", "opus", "Implementer", "kilo", "game", "S-1", "run1", "implementer")
    assert (c["session"], c["purpose"], c["paid"], c["outcome"], c["finish"], c["bench"]) == ("s1", "main", 0, "ok", "stop", 0)
    assert c["ts"] == NOW - 60 and c["started"] == NOW - 64


@pytest.mark.parametrize("first", ["sample", "ledger"])
def test_the_two_sources_are_one_row_whichever_comes_first(box, first):
    if first == "sample":
        box.sample()
        lid = box.ledger(status="reserved")
        box.copy()
        assert len(box.calls()) == 1 and box.calls()[0]["ledger_id"] is None
        box.db.execute("UPDATE usage_events SET status='settled', settled_ts=? WHERE id=?", (NOW - 60, lid))
    else:
        box.ledger()
        box.copy()
        box.sample()
    box.copy()
    (c,) = box.calls()
    assert c["sample_id"] and c["ledger_id"] and c["tokens_cached"] == 800 and c["session"] == "s1"
    (d,) = box.rows("SELECT * FROM days")
    assert d["calls"] == 1 and d["tokens_in"] == 1000


def test_a_requests_calls_to_several_models_stay_apart(box):
    """Two answers of one model in one request, and a helper of another: each ledger row finds its own."""
    for ago, model, tok in ((300, "opus", 1), (200, "opus", 2), (100, "haiku", 3)):
        box.ledger(ago=ago + 4, model=model, session_id=f"s{tok}")
        box.sample(ago=ago, model=model, prompt_tokens=tok)
    box.copy()
    assert [(c["model"], c["tokens_in"], c["session"]) for c in box.calls()] == \
        [("opus", 1, "s1"), ("opus", 2, "s2"), ("haiku", 3, "s3")]


def test_a_failed_and_a_refused_call_are_kept_without_the_error_text(box):
    box.ledger("r1", status="error", detail="SECRET words of an answer", input_tokens=0, output_tokens=0)
    box.ledger("r2", status="denied", rule="backend-hourly", detail="SECRET for a person")
    box.copy()
    assert {(c["request_id"], c["outcome"], c["rule"]) for c in box.calls()} == {("r1", "error", ""), ("r2", "refused", "backend-hourly")}
    (d,) = box.rows("SELECT SUM(calls) AS calls, SUM(errors) AS errors, SUM(refused) AS refused FROM days")
    assert d == {"calls": 1, "errors": 1, "refused": 1}
    assert b"SECRET" not in (box.folder / H.NAME).read_bytes() + (box.folder / (H.NAME + "-wal")).read_bytes()


def test_a_call_without_a_ledger_row_says_so_and_a_benchmark_is_marked(box):
    box.sample("", label="bench12 opus")
    box.copy()
    (c,) = box.calls()
    assert c["ledger_id"] is None and c["paid"] is None and c["bench"] == 1


def test_a_call_still_running_holds_nothing_up_and_comes_when_it_ends(box):
    lid = box.ledger("slow", status="reserved", ago=500)
    box.ledger("r2")
    box.copy()
    assert [c["request_id"] for c in box.calls()] == ["r2"]
    assert box.h.limit("usage_events") == lid - 1             # its row is not here: it may not be deleted
    box.db.execute("UPDATE usage_events SET status='error', settled_ts=? WHERE id=?", (NOW, lid))
    box.copy()
    assert {c["request_id"] for c in box.calls()} == {"slow", "r2"} and box.h.limit("usage_events") == lid + 1


def test_a_very_new_call_waits_for_the_next_time(box):
    box.sample(ago=60)
    box.sample("new", ago=1)
    box.copy()
    assert len(box.calls()) == 1
    box.now += 240
    box.copy()
    assert len(box.calls()) == 2


# ------------------------------------------------------------------------------ which rows are one call

def _real_call(box, reply=(1000, 200)):
    """One call as the router makes it: reserved in the ledger, settled, its figures recorded."""
    from foundry_router import telemetry
    from foundry_router.config import BackendConfig, BudgetsConfig
    led = budget.Ledger(lambda: BudgetsConfig(enabled=False), box.db)
    eid = led.reserve(budget.context_for("opus", BackendConfig(name="cloud", type="ollama", url="http://127.0.0.1:9")))
    from foundry_router.pool.protocols import ChatResult
    res = ChatResult(content="x", prompt_tokens=reply[0], completion_tokens=reply[1], finish_reason="stop")
    led.settle(eid, "settled", *reply)
    telemetry.record_call(box.db, None, model="opus", backend="cloud", result=res, wall_ms=5, extra={"run_label": "bench7 opus"})


def test_a_call_outside_a_request_is_one_row(box):
    """Benchmarks and timed research have no request id: here on a thread of their own, as they run."""
    import threading
    from foundry_router.loopclient import run_on_own_loop
    box.h.clock = time.time

    async def work():
        _real_call(box)
        _real_call(box, (1000, 300))
    t = threading.Thread(target=lambda: run_on_own_loop(types.SimpleNamespace(http=None), work()))
    t.start()
    t.join()
    assert box.left("perf_samples") == 2 and {r["request_id"] for r in box.db.query("SELECT request_id FROM usage_events")} == {""}
    box.copy(settle=0)
    assert [(c["bench"], c["tokens_in"], c["tokens_out"], bool(c["sample_id"] and c["ledger_id"])) for c in box.calls()] == \
        [(1, 1000, 200, True), (1, 1000, 300, True)]


@pytest.mark.parametrize("first", ["error", "denied", "released"])
def test_a_stream_that_another_connection_answered_counts_once(box, first):
    box.ledger(status=first, conn="one", input_tokens=0, output_tokens=0, took=0.5)
    box.ledger(conn="two", ago=63.5, took=3.5)
    box.sample(conn="one")                                     # the figures name the connection that was asked first
    box.copy()
    (ok,) = [c for c in box.calls() if c["outcome"] == "ok"]
    assert (ok["conn"], ok["tokens_in"], ok["tokens_cached"]) == ("two", 1000, 800)
    assert sum(c["tokens_in"] or 0 for c in box.calls()) == 1000 and len(box.calls()) == 2


def test_it_counts_once_also_when_the_figures_come_first(box):
    lid = [box.ledger(conn="one", status="reserved", input_tokens=0, output_tokens=0), box.ledger(conn="two", status="reserved", ago=63.5)]
    box.sample(conn="one")
    box.copy()
    for i, st in zip(lid, ("error", "settled")):
        box.db.execute("UPDATE usage_events SET status=?, settled_ts=? WHERE id=?", (st, NOW - 60, i))
    box.copy()
    assert sorted((c["conn"], c["outcome"], c["tokens_cached"]) for c in box.calls()) == [("one", "error", None), ("two", "ok", 800)]


def test_a_request_with_two_models_side_by_side_keeps_each_connection(box):
    for conn, tok in (("one", 5), ("two", 6)):
        box.ledger(conn=conn, input_tokens=tok)
        box.sample(conn=conn, prompt_tokens=tok)
    box.copy()
    assert sorted((c["conn"], c["tokens_in"], bool(c["ledger_id"] and c["sample_id"])) for c in box.calls()) == [("one", 5, True), ("two", 6, True)]


def test_a_call_the_router_was_killed_in_is_one_row_also_hours_later(box):
    box.sample(ago=9000)
    box.copy()
    box.ledger(ago=9004, status="error", took=9004)            # the next start closed it
    box.copy()
    (c,) = box.calls()
    assert c["sample_id"] and c["ledger_id"] and c["outcome"] == "error"


def test_two_calls_at_the_very_same_time_are_two(box):
    box.ledger()
    box.ledger()
    box.copy()
    assert len(box.calls()) == 2


def test_the_other_row_is_found_by_an_index(box):
    """Else each copied row reads all calls there are, and the first start takes hours."""
    box.copy()
    seen = []
    con = sqlite3.connect(box.folder / H.NAME)
    con.row_factory = sqlite3.Row

    class Look:
        def execute(self, sql, params=()):
            seen.extend(r["detail"] for r in con.execute("EXPLAIN QUERY PLAN " + sql, params))
            return con.execute(sql, params)
    for rid in ("r1", ""):
        for lacks in ("sample_id", "ledger_id"):
            H.History._same(Look(), lacks, {"request_id": rid, "model": "opus", "conn": "cloud"}, NOW - 4, NOW, (1, 1))
    con.close()
    assert len(seen) == 4 and all("calls_request" in d for d in seen[:2]) and all("calls_ts" in d for d in seen[2:]), seen


def test_a_call_with_a_time_far_ahead_holds_nothing_up(box):
    box.sample("ahead", ago=-400 * DAY)
    for i in range(3):
        box.sample(f"r{i}", ago=60 - i)
    box.copy()
    assert len(box.calls()) == 4 and box.h.limit("perf_samples") == 4


def test_a_ledger_row_that_never_ends_holds_the_clean_up_for_a_day(box):
    lid = box.ledger("stuck", status="reserved")
    box.ledger("r2")
    box.copy()
    assert box.h.limit("usage_events") == lid - 1
    box.now += 2 * DAY
    box.copy()
    assert box.h.limit("usage_events") == lid + 1
    box.db.execute("UPDATE usage_events SET status='error', settled_ts=? WHERE id=?", (box.now, lid))
    box.copy()
    assert {c["request_id"] for c in box.calls()} == {"stuck", "r2"}


# ------------------------------------------------------------------------------ nothing twice, no gap

def test_the_router_stops_within_a_step_and_goes_on_there(box, monkeypatch):
    monkeypatch.setattr(H, "STEP", 10)
    for i in range(60):
        box.sample(f"r{i}", ago=100 - i)
    real, n = H.History._sample, []

    def stop(self, c, r):
        n.append(1)
        if len(n) == 15:
            self._stop.set()                                   # as close() does, from another thread
        real(self, c, r)
    monkeypatch.setattr(H.History, "_sample", stop)
    box.h.copy()
    assert len(box.calls()) == 20
    box.h.close()
    assert box.h.copy() == {}                                  # no round begins after it
    monkeypatch.setattr(H.History, "_sample", real)
    box.open()
    box.copy()
    assert [c["request_id"] for c in box.calls()] == [f"r{i}" for i in range(60)]


def test_switched_off_and_on_again_it_goes_on(box):
    box.sample("a")
    box.copy()
    box.cfg = HistoryConfig(enabled=False)
    box.sample("b", ago=50)
    assert box.h.copy() == {} and len(box.calls()) == 1 and box.h.limit("perf_samples") is None
    box.cfg = HistoryConfig()
    box.copy()
    assert [c["request_id"] for c in box.calls()] == ["a", "b"]


def test_again_and_after_a_restart_nothing_is_there_twice(box):
    for i in range(20):
        box.ledger(f"r{i}", ago=100 + i)
        box.sample(f"r{i}", ago=96 + i)
    box.copy()
    was, days = box.calls(), box.rows("SELECT * FROM days")
    box.copy()
    box.h.close()
    box.open()
    box.copy()
    assert box.calls() == was and box.rows("SELECT * FROM days") == days


def test_a_break_in_the_middle_of_a_step_leaves_no_gap_and_no_double_row(box, monkeypatch):
    monkeypatch.setattr(H, "STEP", 10)
    for i in range(35):
        box.sample(f"r{i}", ago=100 - i)
    real, n = H.History._sample, []

    def breaks(self, c, r):
        n.append(1)
        if len(n) == 17:
            raise OSError("the power went")
        real(self, c, r)
    monkeypatch.setattr(H.History, "_sample", breaks)
    box.h.copy()
    assert box.h.error and len(box.calls()) == 10 and box.h.limit("perf_samples") == 0
    box.h.close()
    box.open()
    box.copy()
    assert [c["request_id"] for c in box.calls()] == [f"r{i}" for i in range(35)]


def test_an_older_backup_of_the_routers_database_is_noticed(box, tmp_path):
    """It uses its row numbers again: the new rows come in, and nothing is there twice."""
    for i in range(5):
        box.ledger(f"a{i}", ago=1000 - i)
        box.sample(f"a{i}", ago=996 - i)
    box.copy()
    for t in H.TABLES:                                         # as it was two calls earlier, and work went on
        box.db.execute(f"DELETE FROM {t} WHERE id > 3")
        box.db.execute("UPDATE sqlite_sequence SET seq=3 WHERE name=?", (t,))
    for i in range(4):
        box.ledger(f"b{i}", ago=500 - i)
        box.sample(f"b{i}", ago=496 - i)
    box.h.close()
    box.open()
    assert box.h.limit("perf_samples") == 0                   # not known yet: nothing may go
    box.copy()
    assert [c["request_id"] for c in box.calls()] == [f"a{i}" for i in range(5)] + [f"b{i}" for i in range(4)]
    assert all(c["sample_id"] and c["ledger_id"] for c in box.calls())


# ------------------------------------------------------------------------------ the clean-up waits

def _old(box, n=6):
    for i in range(n):
        box.sample(f"o{i}", ago=40 * DAY - i)
        box.ledger(f"o{i}", ago=200 * DAY - i)


def _ways(box):
    b = types.SimpleNamespace(db=box.db, cfg=types.SimpleNamespace(retention_days=90))
    return {"hourly, the calls": lambda: ph.prune(box.db, 14), "hourly, the ledger": lambda: budget.Ledger.prune(b),
            "by hand": lambda: datatools.clear(box.db, "perf_samples"), "the speed page": lambda: ph.clear_samples(box.db),
            "one model": lambda: ph.clear_samples(box.db, model="opus")}


@pytest.mark.parametrize("way", ["hourly, the calls", "hourly, the ledger", "by hand", "the speed page", "one model"])
def test_nothing_goes_while_the_copy_does_not_work(box, monkeypatch, way):
    monkeypatch.setattr(time, "time", lambda: NOW)
    _old(box)
    box.copy()
    for i in range(3):
        box.sample(f"n{i}", ago=39 * DAY - i)
        box.ledger(f"n{i}", ago=199 * DAY - i)
    real = H.History._round

    def broken(self, settle):
        raise sqlite3.OperationalError("disk I/O error")
    monkeypatch.setattr(H.History, "_round", broken)
    box.h.copy()
    before = {t: box.left(t) for t in H.TABLES}
    _ways(box)[way]()
    assert {t: box.left(t) for t in H.TABLES} == before and "could not be written" in box.h.error
    monkeypatch.setattr(H.History, "_round", real)
    box.copy()
    _ways(box)[way]()
    assert min(box.left(t) for t in H.TABLES) == 0 and len(box.calls()) == 18


def test_the_hourly_clean_up_stops_at_the_last_copied_row(box):
    _old(box)
    box.copy()
    box.sample("late", ago=40 * DAY)
    assert box.db.delete_in_steps("perf_samples", "1=1") == 6
    assert box.db.query_one("SELECT request_id AS r FROM perf_samples")["r"] == "late"
    assert ph.clear_samples(box.db) == 1                      # by hand: copied first, then deleted
    assert "late" in {c["request_id"] for c in box.calls()}


@pytest.mark.parametrize("used_before", [False, True])
def test_switched_off_the_database_is_cleaned_as_before(box, used_before):
    """A call and a reading a day for 200 days, then the hourly clean-ups: only what they always left is there."""
    import asyncio
    guard = usage_guard.UsageGuard(types.SimpleNamespace(db=box.db, pool=types.SimpleNamespace(backends={})))
    box.now = time.time()
    if used_before:
        box.sample("first", ago=200 * DAY)
        box.ledger("first", ago=200 * DAY)
        box.copy()
    for day in range(200):
        box.sample(f"s{day}", ago=day * DAY + 60)
        box.ledger(f"s{day}", ago=day * DAY + 64)
        box.db.execute("INSERT INTO ug_weekly (account, ts, used, resets_at) VALUES ('cloud:claude',?,1,?)", (box.now - day * DAY, box.now))

    def hourly():
        box.h.copy()
        ph.prune(box.db, 14)
        budget.Ledger.prune(types.SimpleNamespace(db=box.db, cfg=types.SimpleNamespace(retention_days=90)))
        asyncio.run(guard.read_weekly())
        return [box.left(t) for t in (*H.TABLES, "ug_weekly")]
    box.cfg = HistoryConfig(enabled=False)
    readings = sum(day * DAY <= usage_guard.KEEP_READINGS_S - 60 for day in range(200))
    assert hourly() == [14, 90, readings] and readings < 200
    assert (box.folder / H.NAME).exists() is used_before and (not used_before or len(box.calls()) == 1)
    assert ph.clear_samples(box.db) == 14


def test_every_delete_from_the_two_tables_asks_first():
    """Only Database.delete_in_steps deletes from them: it asks the history file."""
    for f in ROOT.rglob("*.py"):
        text = f.read_text(encoding="utf-8")
        assert not re.search(r"(DELETE FROM|DROP TABLE|REPLACE INTO)\s+(IF EXISTS\s+)?(perf_samples|usage_events)", text, re.I), f.name
        for m in re.finditer(r"DELETE FROM \{", text):
            near = text[max(0, m.start() - 2500):m.start()]
            assert f.name in KNOWN_DELETES, f"{f.name}: a new delete from a table by its name: {near[-200:]}"


# files that delete from a table whose name is a variable; each was read: none can be one of the two
KNOWN_DELETES = {"db.py", "training_vault.py", "owner_chat.py"}            # (delete_in_steps itself; the training archive's own tables; the Owner's chat, by project)


# ------------------------------------------------------------------------------ only facts

def test_no_new_text_column_without_a_look(box):
    """A column that can hold text has to be on the list of history.py, after thinking about what it may hold."""
    box.copy()
    for t in box.rows("SELECT name FROM sqlite_master WHERE type='table'"):
        text = {c["name"] for c in box.rows(f"PRAGMA table_info({t['name']})") if c["type"] not in ("INTEGER", "REAL")}
        assert text == H.TEXT_COLUMNS[t["name"]], t["name"]


def test_no_address_no_person_and_no_sentence_gets_in(box):
    box.db.execute("INSERT INTO users (name, role) VALUES ('jane','user')")
    bad = "please write me a poem, and my key is abc"
    box.sample(model="opus@192.0.2.7", client_id="user:jane:tab1", conversation="jane@example.com", finish_reason=bad, role=bad, mode=bad)
    box.ledger(model="opus@192.0.2.7", client_id="user:jane:tab1", session_id="user:jane:tab1", user="jane", purpose=bad, rule=bad, detail=bad)
    box.sample("", client_id="user:jane")
    box.db.execute("INSERT INTO ug_weekly (account, ts, used, resets_at, five, five_resets_at) VALUES ('cloud:jane@example.com',?,10,?,5,?)", (NOW, NOW + 9, NOW + 3))
    box.copy()
    raw = (box.folder / H.NAME).read_bytes() + (box.folder / (H.NAME + "-wal")).read_bytes()
    for word in (b"jane", b"example.com", b"192.0.2.7", b"poem", b"abc"):
        assert word not in raw, word
    people = {c["person"] for c in box.calls()}
    assert len(people) == 1 and re.fullmatch(r"[0-9a-f]{8}", people.pop())
    who = box.db.query_one("SELECT number AS n FROM history_people WHERE name='jane'")["n"]
    assert box.calls()[0]["client"] == f"user:{who}:tab1"
    H.forget_person(box.db, "jane")
    box.db.execute("DELETE FROM users WHERE name='jane'")
    box.sample("later", client_id="user:jane")
    box.copy()
    assert box.db.query("SELECT * FROM history_people") == []
    assert "jane" not in json.dumps(box.db.query("SELECT * FROM history_marks"))
    assert [c["person"] for c in box.calls() if c["request_id"] == "later"] == [""]


def test_a_users_own_key_and_machine_hold_the_number(box, tmp_path):
    """Foundry names them <user>.<name> and <user>-<name>; also after the user is deleted on the page's way."""
    u = users.Users(box.db)
    box.db.execute("INSERT INTO users (name, role, enabled) VALUES ('jane','user',1)")
    for i, client in enumerate(("jane.phone", "jane-laptop", "janet", "kilo", "jane")):
        box.ledger(f"r{i}", client_id=client, session_id=f"{client}/Implementer", user="jane" if client.startswith("jane.") else None)
        box.sample(f"r{i}", client_id=client)
    box.sample("alone", client_id="jane-laptop")
    box.copy()
    who = box.db.query_one("SELECT number AS n FROM history_people WHERE name='jane'")["n"]
    got = {c["request_id"]: (c["client"], c["session"], c["person"]) for c in box.calls()}
    assert got["r0"] == (f"{who}.phone", f"{who}.phone/Implementer", who) and got["r1"] == (f"{who}-laptop", f"{who}-laptop/Implementer", who)
    assert got["r2"] == ("janet", "janet/Implementer", "") and got["r3"][0] == "kilo" and got["r4"][0] == who
    assert got["alone"] == (f"{who}-laptop", None, who)
    u.delete("jane", False)
    box.sample("later", client_id="jane.phone")
    box.h.close()
    box.open()
    box.copy()
    (c,) = [c for c in box.calls() if c["request_id"] == "later"]
    assert (c["client"], c["person"]) == ("-.phone", "") and box.db.query("SELECT * FROM history_people") == []


def test_an_address_in_a_name_is_replaced_by_a_sign_nobody_can_guess(box):
    box.sample(conn="box fe80::1", model="m ::1 a::b::c", persona="jane@example.com")
    box.copy()
    (c,) = box.calls()
    assert re.fullmatch(r"box #[0-9a-f]{8}", c["conn"]) and re.fullmatch(r"m #[0-9a-f]{8} a::b::c", c["model"])
    assert c["persona"] != H.clean("jane@example.com") and c["persona"] == box.h.clean("jane@example.com")


# ------------------------------------------------------------------------------ readings and marks

def test_the_readings_of_a_subscription_with_both_windows(box):
    box.db.execute("INSERT INTO ug_weekly (account, ts, used, resets_at, five, five_resets_at) VALUES ('cloud:claude',?,41.5,?,12,?)", (NOW - 5, NOW + DAY, NOW + 60))
    box.copy()
    box.db.execute("INSERT OR REPLACE INTO ug_weekly (account, ts, used, resets_at, five, five_resets_at) VALUES ('cloud:claude',?,42,?,13,?)", (NOW - 5, NOW + DAY, NOW + 60))
    box.copy()
    (u,) = box.rows("SELECT * FROM usage")
    assert (u["account"], u["provider"], u["week_pct"], u["five_pct"]) == ("cloud:claude", "claude", 42, 13)
    assert box.h.readings_until(NOW - 9) == NOW - 9 and box.h.readings_until(NOW + 9) == 0.0


def test_marks_for_a_version_a_setting_a_stop_and_a_sprint(box):
    db = box.db
    db.execute("CREATE TABLE IF NOT EXISTS ug_state (key TEXT PRIMARY KEY, value TEXT)")
    db.execute("CREATE TABLE IF NOT EXISTS ug_past (id INTEGER PRIMARY KEY, stop TEXT)")
    db.execute("INSERT INTO ug_state VALUES ('stop:claude',?)", (json.dumps({"provider": "claude", "id": 7, "since": NOW - 50, "kind": "fast", "why": "WORDS"}),))
    cols = {r["name"] for r in db.query("PRAGMA table_info(config_versions)")}
    row = {"ts": iso(NOW - 90), "sections": json.dumps(["budgets", "a b c"]), **({"config": "secret: WORDS"} if "config" in cols else {})}
    need = [r for r in db.query("PRAGMA table_info(config_versions)") if r["notnull"] and r["name"] not in row and not r["pk"] and r["dflt_value"] is None]
    row.update({r["name"]: "WORDS" for r in need})
    db.execute(f"INSERT INTO config_versions ({','.join(row)}) VALUES ({','.join('?' * len(row))})", tuple(row.values()))
    box.copy()
    marks = {m["kind"]: m for m in box.rows("SELECT * FROM marks")}
    assert marks["version"]["what"] == "1.0" and marks["config"]["what"] == "budgets"
    assert (marks["stop"]["provider"], marks["stop"]["what"]) == ("claude", "fast")
    box.copy()
    box.h.close()
    box.now += 99
    box.open("1.1")
    box.copy()
    assert [(m["before"], m["what"]) for m in box.rows("SELECT * FROM marks WHERE kind='version' ORDER BY ts")] == [("", "1.0"), ("1.0", "1.1")]
    assert len(box.rows("SELECT * FROM marks")) == 4
    assert b"WORDS" not in (box.folder / H.NAME).read_bytes()


# ------------------------------------------------------------------------------ the first start, and single calls that go

def test_the_first_time_takes_over_all_there_is_and_the_request_records_before_it(box):
    used = json.dumps([{"model": "opus", "backend": "cloud", "prompt_tokens": 7, "completion_tokens": 3},
                       {"model": "haiku", "backend": "cloud", "prompt_tokens": 1, "completion_tokens": 1}])
    for ago, rid in ((300 * DAY, "old"), (50, "new")):
        box.db.execute("INSERT INTO request_log (ts, persona, client_id, status, models_used, request_id, guardrail_events, tool_calls) "
                       "VALUES (?,?,?,?,?,?,'[]','[]')", (iso(NOW - ago), "P", "kilo", "ok", used, rid))
    box.ledger(ago=90 * DAY)
    box.sample(ago=60)
    box.copy()
    box.copy()
    assert [(c["request_id"], c["model"], c["tokens_in"]) for c in box.calls()] == \
        [("old", "opus", 7), ("old", "haiku", 1), ("r1", "opus", 1000), ("r1", "opus", 1000)]
    assert box.calls()[0]["wall_ms"] is None


def test_single_calls_go_after_the_days_you_set_and_their_sums_stay(box):
    for d in (50, 40, 31, 2, 0):
        box.sample(f"d{d}", ago=d * DAY + 60)
    box.copy()
    days = box.rows("SELECT * FROM days ORDER BY day")
    assert len(box.calls()) == 5 and len(days) == 5
    box.cfg = HistoryConfig(keep_days=35)
    box.copy()
    assert [c["request_id"] for c in box.calls()] == ["d31", "d2", "d0"]
    box.sample("late", ago=50 * DAY)                          # comes too late to be counted in a day that is closed
    box.copy()
    assert box.rows("SELECT * FROM days ORDER BY day") == days and len(box.calls()) == 3
    assert box.h.view()["calls"] == 5
    for keep in (90, 0):                                      # kept longer again: what is gone stays as it was summed
        box.cfg = HistoryConfig(keep_days=keep)
        box.sample(f"later{keep}", ago=41 * DAY)
        box.copy()
        assert box.rows("SELECT * FROM days ORDER BY day") == days


def test_a_clock_that_was_wrong_for_a_round_deletes_nothing(box):
    box.sample()
    box.copy()
    box.cfg = HistoryConfig(keep_days=30)
    box.now += 400 * DAY
    box.copy()
    box.now -= 400 * DAY
    box.sample("r2", ago=5)
    box.now += 60
    box.copy()
    assert len(box.calls()) == 2 and box.rows("SELECT SUM(calls) AS n FROM days") == [{"n": 2}]


# ------------------------------------------------------------------------------ alert, full disk, page

class Control:
    def __init__(self, db):
        self.db, self.open = db, {}
        db.execute("CREATE TABLE IF NOT EXISTS cc_alerts (dedupe_key TEXT, status TEXT)")

    def raise_alert(self, key, kind, severity, title, detail, ref):
        self.open[key] = detail
        self.db.execute("INSERT INTO cc_alerts (dedupe_key, status) VALUES (?, 'new')", (key,))

    def _resolve(self, key, why):
        self.open.pop(key, None)
        self.db.execute("DELETE FROM cc_alerts WHERE dedupe_key=?", (key,))


def test_an_hour_without_a_copy_is_an_alert_and_a_copy_ends_it(box, monkeypatch):
    svc = types.SimpleNamespace(db=box.db, control=Control(box.db), history=box.h)
    box.copy()
    with monkeypatch.context() as m:
        m.setattr(H.shutil, "disk_usage", lambda p: types.SimpleNamespace(free=1.5e9))
        for wait, alert in ((1800, False), (1801, True)):
            box.now += wait
            box.h.copy()
            box.h.check(svc)
            assert bool(svc.control.open) is alert
        assert "only 1.5 GB are free" in svc.control.open[H.ALERT] and box.h.view()["late"]
    box.copy()
    box.h.check(svc)
    assert svc.control.open == {} and box.db.query("SELECT * FROM cc_alerts") == []


@pytest.mark.parametrize("why", ["the disk is full", "the file is damaged", "after a restart"])
def test_a_copy_that_fails_for_long_is_an_alert_in_the_inbox(client, monkeypatch, why):
    """With the router's real alerts. Until then, and after, the calls stay and the page says so."""
    svc = client.app.state.services
    h, at = svc.history, [time.time()]
    h.clock = lambda: at[0]
    assert h.copy() is not None and h.error == ""
    ph.record_sample(svc.db, model="m", backend="b", prompt_tokens=5, completion_tokens=6, wall_ms=10)
    svc.db.execute("UPDATE perf_samples SET ts=?", (iso(at[0] - 40 * DAY),))
    if why == "the disk is full":
        monkeypatch.setattr(H.shutil, "disk_usage", lambda p: types.SimpleNamespace(free=1e9, total=1e12, used=9.99e11))
    else:
        h._close()
        for end in ("-wal", "-shm"):
            Path(h.path + end).unlink(missing_ok=True)
        Path(h.path).write_bytes(b"this is no database " * 500)
        if why == "after a restart":
            h.last_ok, h.started = None, at[0]
    said = []
    for _ in range(20):                                        # two hours, every six minutes
        at[0] += 360
        h.copy()
        h.check(svc)
        said.append([a["title"] for a in svc.control.alerts([], "open") if a["kind"] == "history"])
        assert ph.prune(svc.db, 14) == 0                       # not copied: it stays
    assert said[0] == [] and said[-1] == ["The history file is not being filled"]
    page = client.get("/admin/api/history").json()
    assert page["late"] and page["error"]
    client.post("/admin/api/config/history", json={"enabled": False})
    h.check(svc)
    assert [a for a in svc.control.alerts([], "open") if a["kind"] == "history"] == [] and ph.prune(svc.db, 14) == 1


def test_the_routers_low_disk_is_said_before_the_copy_stops(client):
    from foundry_router import disks
    svc = client.app.state.services
    row = {"id": "router", "name": "the router", "fresh": True, "free": 4 * disks.GB, "used_pct": 99, "items": [], "at": NOW}
    said = disks.judge(svc, [row])["storage:low:router"]       # as delivered
    assert "goes on being filled until only 2 GB are free" in said[2]
    assert svc.config_store.config.data_retention.warn_free_gb * disks.GB > H.STOP_FREE


def test_a_copy_that_hangs_is_an_alert_too(monkeypatch):
    import asyncio
    import threading
    go, looks = threading.Event(), []
    svc = types.SimpleNamespace(history=types.SimpleNamespace(copy=lambda: go.wait(20), check=lambda s: looks.append(1)))
    monkeypatch.setattr(H, "FIRST_S", 0)
    monkeypatch.setattr(H, "EVERY_S", 0.02)

    async def run():
        t = asyncio.create_task(H.loop(svc))
        for _ in range(500):
            if len(looks) > 1:
                break
            await asyncio.sleep(0.01)
        t.cancel()
        go.set()
        await asyncio.gather(t, return_exceptions=True)
    asyncio.run(run())
    assert len(looks) > 1


def test_a_long_first_round_is_no_alert_while_it_gets_on(box):
    box.h.started = NOW - 9000
    assert box.h._late()
    box.h._moved = NOW - 30
    assert not box.h._late()
    box.h._moved = NOW - 4000
    assert box.h._late()


def test_a_damaged_file_is_said_and_nothing_is_deleted(tmp_path):
    (tmp_path / H.NAME).write_bytes(b"this is no database " * 500)
    b = Box(tmp_path)
    b.sample(ago=40 * DAY)
    b.h.copy()
    assert "could not be written or read" in b.h.error and "could not be" in b.h.view()["error"]
    assert ph.prune(b.db, 14) == 0 and b.left("perf_samples") == 1
    b.db.close()


def test_the_settings_and_the_page(client):
    svc = client.app.state.services
    v = client.get("/admin/api/history").json()
    assert v["enabled"] is True and v["keep_days"] == 0 and v["file"] == "history.sqlite"
    assert client.post("/admin/api/config/history", json={"keep_days": 90}).json()["history"] == {"enabled": True, "keep_days": 90}
    for bad in ({"keep_days": 5}, {"keep_days": -1}, {"other": 1}, {}, {"enabled": "maybe"}):
        assert client.post("/admin/api/config/history", json=bad).status_code == 400, bad
    assert client.post("/admin/api/config/history", json={"enabled": False}).json()["history"] == {"enabled": False, "keep_days": 90}
    assert svc.config_store.config.history.enabled is False and svc.history.on is False
    client.post("/admin/api/config/history", json={"enabled": True, "keep_days": 0})
    ph.record_sample(svc.db, model="m", backend="b", prompt_tokens=5, completion_tokens=6, wall_ms=10)
    out = client.post("/admin/api/data/clear", json={"table": "perf_samples", "older_than_days": 0}).json()
    assert out["deleted"] == 1 and out["held"] == ""
    assert client.get("/admin/api/history").json()["calls"] == 1


def test_a_backup_holds_the_file(box):
    from foundry_router import backup
    box.sample()
    box.copy()
    for everything in (False, True):
        assert "data/history.sqlite" in [name for name, _ in backup._collect(box.folder, everything)]


def test_a_benchmark_is_deleted_with_its_calls_after_they_are_copied(client):
    from foundry_router import bench
    svc = client.app.state.services
    svc.db.execute("INSERT INTO bench_runs (id, ts, suite, model, label, cases, scored, status) VALUES (77,'2026-01-01','s','m','',1,1,'done')")
    ph.record_sample(svc.db, model="m", backend="b", prompt_tokens=5, completion_tokens=6, wall_ms=10, run_label=bench.run_label(77, "m"))
    assert bench.delete_runs(svc, [77])["samples"] == 1
    assert client.get("/admin/api/history").json()["calls"] == 1


def test_a_retried_call_keeps_its_figures_when_the_copy_comes_between(box):
    """Clear and Delete copy at once: here between the answer's speed sample and the end of its ledger row."""
    box.ledger(status="error", input_tokens=0, output_tokens=0, ago=70, took=2)
    lid = box.ledger(status="reserved", ago=64)
    box.sample(ago=60)
    box.copy(settle=0)
    box.db.execute("UPDATE usage_events SET status='settled', settled_ts=? WHERE id=?", (box.now - 60, lid))
    box.copy(settle=0)
    assert [(c["outcome"], c["tokens_in"], c["tokens_cached"]) for c in box.calls()] == [("error", 0, None), ("ok", 1000, 800)]


@pytest.mark.parametrize("sample", [False, True])
def test_the_owners_own_calls_have_their_project(box, sample):
    for i, kind in enumerate(("chat", "watch")):
        box.ledger(f"r{i}", client_id=f"foundry:owner-{kind}", session_id=f"owner-{kind}:garden", project_id="", work_task_id="")
        if sample:
            box.sample(f"r{i}", client_id=f"foundry:owner-{kind}", project_id="", work_task_id="")
    box.ledger("r2", client_id="kilo", session_id="ses_1", project_id="", work_task_id="")
    box.copy()
    assert [c["project"] for c in box.calls("request_id")] == ["garden", "garden", ""]


def test_a_keys_settings_say_whose_it_is(box):
    box.db.execute("INSERT INTO users (name, role, enabled) VALUES ('jane','user',1)")
    box.h._keys = lambda: {"jane-desk": "", "phone": "jane"}        # the admin's own key, and one of jane's
    for i, client in enumerate(("jane-desk", "phone", "jane-laptop")):
        box.ledger(f"r{i}", client_id=client)
    box.copy()
    who = box.db.query_one("SELECT number AS n FROM history_people WHERE name='jane'")["n"]
    assert [c["person"] for c in box.calls("request_id")] == ["", who, who]


def test_the_router_says_whose_a_key_is(client):
    svc = client.app.state.services
    svc.config_store.save(lambda raw: raw.setdefault("clients", []).append({"name": "phone", "key": "fnd_made_up_key_123456", "owner": "jane"}))
    assert svc.history._keys()["phone"] == "jane"
