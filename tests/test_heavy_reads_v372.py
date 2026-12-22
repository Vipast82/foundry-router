"""v0.181.372: large reads, exports and clears never hold up the router's other requests."""
import ast
import asyncio
import io
import json
import sqlite3
import threading
import time
import tracemalloc
import zipfile
from pathlib import Path

import pytest

from foundry_router import datatools, observability, pricing
from foundry_router.db import Database, since

ROUTES = Path(__file__).resolve().parents[1] / "foundry_router" / "ui" / "routes.py"
# short reads by key or with a LIMIT, and single-row writes: reviewed 2026-12-21
SMALL = {"activity", "training_view", "training_datasets", "training_dataset_file",
         "training_episode", "list_interventions", "get_turn_assist", "subscription_budgets",
         "usage_log", "eval_prompts", "upsert_eval_prompt",
         "delete_eval_prompt", "eval_run"}
DB_CALLS = {"query", "query_one", "ro_query", "execute", "execute_count", "executemany",
            "delete_in_steps"}
HEAVY = {"export", "export_all", "export_file", "export_all_file", "clear", "clear_samples",
         "prune", "stats", "summary", "recent", "scoreboard", "generate_digest", "compute_costs",
         "brain_metrics", "clients_activity"}
HEAVY_OF = {"datatools", "ph", "mcp_metrics", "interventions", "pricing", "observability",
            "agents", "semcache", "recall", "evalboard"}


def _loop_reads(source: str) -> set:
    """(route, call) for each heavy call an async route makes itself, not on a worker thread."""
    out = set()

    def walk(node, name):
        for n in ast.iter_child_nodes(node):
            if isinstance(n, (ast.FunctionDef, ast.Lambda)):
                continue                      # run by to_thread, or a small helper
            if isinstance(n, ast.Call):
                f = n.func
                if isinstance(f, ast.Attribute):
                    of = ast.unparse(f.value).split(".")[-1]
                    if f.attr in DB_CALLS and of == "db" or f.attr in HEAVY and of in HEAVY_OF:
                        out.add((name, f.attr))
                elif isinstance(f, ast.Name) and f.id in HEAVY:
                    out.add((name, f.id))
            walk(n, name)
    for fn in ast.walk(ast.parse(source)):
        if isinstance(fn, ast.AsyncFunctionDef) and any(isinstance(d, ast.Call) for d in fn.decorator_list):
            walk(fn, fn.name)
    return out


def test_no_admin_route_reads_much_on_the_event_loop():
    left = {x for x in _loop_reads(ROUTES.read_text(encoding="utf-8")) if x[0] not in SMALL}
    left -= {("semcache_stats", "stats")}                                         # one COUNT
    assert not left, left
    # the lint sees what it should
    bad = ("@router.get('/x')\nasync def x(request):\n    a = svc.db.query('SELECT 1')\n"
           "    return datatools.export(svc.db, 't')\n")
    assert _loop_reads(bad) == {("x", "query"), ("x", "export")}
    good = "@router.get('/x')\nasync def x(request):\n    return await asyncio.to_thread(datatools.export, svc.db)\n"
    assert not _loop_reads(good)


@pytest.fixture()
def big(client):
    c = client
    svc = c.app.state.services
    _fill(svc)
    return c, svc


LIMIT = 0.5                  # the longest the loop may wait
SHARE = 0.5                  # and never most of the job's own time: a read on the loop is all of it
ROUNDS = 3                   # a busy machine stops any process now and then: the best round counts


ROWS = 1000                  # most rows one read may take while it holds the lock every request uses


async def _held(svc, start, before=None):
    """Run the job `start()` makes until a round leaves the loop free, ROUNDS times at most:
    (the job's result, the best round's longest wait, its share of that round's time, the most rows
    a read took under the database lock). The wait is that of the loop and of one small database
    read on it."""
    took, query = [0], svc.db.query

    def counted(*a):
        rows = query(*a)
        took.append(len(rows))
        return rows
    svc.db.query = counted
    try:
        return await _rounds(svc, start, before, lambda: max(took))
    finally:
        svc.db.query = query


async def _rounds(svc, start, before, most):
    best = None
    for n in range(ROUNDS):
        if n and before:
            before()
        begin, worst = time.monotonic(), 0.0
        job = asyncio.ensure_future(start())
        while not job.done():
            t = time.monotonic()
            await asyncio.sleep(0.005)
            svc.db.query_one("SELECT value FROM kv WHERE key='x'")
            worst = max(worst, time.monotonic() - t)
        got = (job.result(), round(worst, 3), round(worst / (time.monotonic() - begin), 2), most())
        if best is None or max(got[1] / LIMIT, got[2] / SHARE) < max(best[1] / LIMIT, best[2] / SHARE):
            best = got
        if _free(best):
            break
    return best


def _free(got) -> bool:
    return got[1] < LIMIT and got[2] < SHARE and got[3] <= ROWS


def _fill(svc, rows=200_000):
    now = time.time()
    svc.db.executemany(
        "INSERT INTO request_log (ts, persona, status, models_used, client_addr, duration_ms) VALUES (?,?,?,?,?,?)",
        ((time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(now - i / 10)), "P", "ok",
          '[{"model":"m","prompt_tokens":10,"completion_tokens":5}]', "1.2.3.4", i * 7919 % 100_003) for i in range(rows)))


async def _ask(c, path, post=None):
    """One request to the app: (status, lines of the answer, its first bytes). The answer is not put
    together: a client that joins 40 MB on this loop would hold it, not the router."""
    path, _, query = path.partition("?")
    body, out = json.dumps(post).encode() if post else b"", {"status": 0, "lines": 0, "head": b""}
    head = {**c.headers, "host": "test", "content-type": "application/json", "content-length": str(len(body))}
    asked = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive():
        if asked:
            return asked.pop()
        await asyncio.Event().wait()          # nobody hangs up

    async def send(m):
        out["status"] = m.get("status", out["status"])
        out["lines"] += m.get("body", b"").count(b"\n")
        out["head"] = (out["head"] + m.get("body", b""))[:300] if len(out["head"]) < 300 else out["head"]
    await c.app({"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "scheme": "http",
                 "method": "POST" if post else "GET", "path": "/admin/api/" + path, "root_path": "",
                 "raw_path": ("/admin/api/" + path).encode(), "query_string": query.encode(),
                 "headers": [(k.lower().encode(), v.encode()) for k, v in head.items()],
                 "client": ("testclient", 50000), "server": ("test", 80), "state": {}}, receive, send)
    assert out["status"] == 200, out["head"]              # in every round, also one that is repeated
    return out["lines"], out["head"]


def test_a_large_export_and_clear_leave_the_router_answering(big):
    c, svc = big
    held = {}

    async def go():
        for path in ("clients/activity?hours=24", "data/export?table=request_log",
                     "data/export-all?tables=request_log&format=csv"):
            (lines, _), *held[path] = got = await _held(svc, lambda: _ask(c, path))
            assert _free(got), held
            if "table=" in path:
                assert lines == 200_000
        (_, head), *held["clear"] = got = await _held(
            svc, lambda: _ask(c, "data/clear", {"table": "request_log"}), before=lambda: _fill(svc))
        assert json.loads(head)["deleted"] == 200_000, head
        assert _free(got), held
    asyncio.run(go())


def test_the_same_check_fails_a_read_on_the_event_loop_or_under_the_shared_lock(big):
    svc = big[1]

    async def under_the_lock():
        return await asyncio.to_thread(lambda: len(svc.db.query("SELECT id, ts FROM request_log")))

    async def on_the_loop():
        return observability.clients_activity(svc)

    async def beside_it():
        return await asyncio.to_thread(observability.clients_activity, svc)
    bad, good = asyncio.run(_held(svc, on_the_loop)), asyncio.run(_held(svc, beside_it))
    assert bad[0]["clients"] and not _free(bad), bad      # no round is free, on any machine
    assert _free(good), good
    locked = asyncio.run(_held(svc, under_the_lock))
    assert locked[0] == locked[3] == 200_000 and not _free(locked), locked


def test_who_uses_the_router_never_has_all_rows_in_memory(client):
    # with all of them there, one garbage collection stopped every thread for as long as it walked them
    svc = client.app.state.services
    _fill(svc, 40_000)
    rows, args = "SELECT ts, models_used, client_addr FROM request_log WHERE ts >= ?", ("2000",)
    tracemalloc.start()
    try:
        out = observability.clients_activity(svc)
        streamed = tracemalloc.get_traced_memory()[1]
        tracemalloc.reset_peak()
        assert len(svc.db.ro_query(rows, args)) == 40_000
        whole = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    e = next(x for x in out["clients"] if x["requests"])
    assert (e["requests"], e["input_tokens"], e["output_tokens"]) == (40_000, 400_000, 200_000)
    assert out["total_requests"] == sum(e["series"]) == 40_000 and e["last_seen"]
    assert streamed < whole / 3, (streamed, whole)


@pytest.mark.parametrize("n", [0, 1, 500, 501, 1000])
def test_a_read_in_slices_loses_no_row(tmp_path, n):
    db = Database(str(tmp_path / "x.sqlite"))
    db.executemany("INSERT INTO event_log (ts, level, source, message) VALUES (?,?,?,?)",
                   (("2026-12-01T00:00:00+00:00", "info", "t", str(i)) for i in range(n)))
    q = "SELECT id, message FROM event_log WHERE source='t' ORDER BY id"
    assert [r["message"] for r in db.reader().query(q)] == [str(i) for i in range(n)]
    assert db.reader().query(q) == db.query(q)


def test_an_exports_file_is_deleted_beside_the_event_loop(client, tmp_path, monkeypatch):
    # also when nobody waits for the answer any more
    from foundry_router.ui import routes
    by, real = [], Path.unlink

    def unlink(self, *a, **k):
        if self.name.startswith("foundry-export-"):
            by.append(threading.current_thread())
        return real(self, *a, **k)
    monkeypatch.setattr(Path, "unlink", unlink)
    monkeypatch.setattr(datatools.tempfile, "tempdir", str(tmp_path))

    async def go():
        await _ask(client, "data/export?table=event_log")
        assert len(by) == 1 and not list(tmp_path.glob("foundry-export-*"))
        wait = threading.Event()

        def slow():
            wait.wait(20)
            return datatools.export_file(client.app.state.services.db, "event_log")
        job = asyncio.ensure_future(routes._export(slow))
        await asyncio.sleep(0.05)
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
        wait.set()
        end = time.monotonic() + 20
        while len(by) < 2 and time.monotonic() < end:
            await asyncio.sleep(0.01)
    asyncio.run(go())
    assert len(by) == 2 and threading.main_thread() not in by
    assert not list(tmp_path.glob("foundry-export-*"))


def test_a_row_that_is_not_as_expected_costs_no_figure(client):
    db = client.app.state.services.db
    for used in ("null", "5", '{"a":1}', "not json", '[3, {"prompt_tokens": 4}]'):
        db.execute("INSERT INTO request_log (ts, persona, status, models_used, client_addr) "
                   "VALUES (?,?,?,?,?)", (time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()),
                                          "P", "ok", used, "1.2.3.4"))
    out = observability.clients_activity(client.app.state.services)
    e = next(x for x in out["clients"] if x["requests"])
    assert (e["requests"], e["input_tokens"]) == (5, 4)


def test_a_row_that_cannot_be_read_leaves_no_read_open(tmp_path):
    db = Database(str(tmp_path / "x.sqlite"))
    add = "INSERT INTO event_log (ts, level, source, message) VALUES ('2026','info','t',{})"
    for text in ("'a'", "CAST(x'ff' AS TEXT)", "'b'"):
        db.execute(add.format(text))
    kept = []                                            # an error somebody still holds
    for read in (db.ro_query, lambda q: list(db.ro_iter(q))):
        with pytest.raises(sqlite3.OperationalError) as e:
            read("SELECT message FROM event_log ORDER BY id")
        kept.append(e)
        db.execute(add.format("'c'"))                    # an open read would not see it
        n = db.query_one("SELECT COUNT(*) AS n FROM event_log")["n"]
        assert db.ro_query("SELECT COUNT(*) AS n FROM event_log") == [{"n": n}]


def test_an_export_leaves_no_file_behind(client, tmp_path, monkeypatch):
    c = client
    tmp = tmp_path / "exports"
    tmp.mkdir()
    monkeypatch.setattr(datatools.tempfile, "tempdir", str(tmp))
    db = c.app.state.services.db
    for i in range(3):
        db.execute("INSERT INTO event_log (ts, level, source, message) VALUES (?,?,?,?)",
                   ("2026-12-01T00:00:00+00:00", "info", "t", f'é "{i}"\r\nx'))
    for fmt in datatools.FORMATS:
        r = c.get(f"/admin/api/data/export?table=event_log&format={fmt}&source=t")
        assert r.status_code == 200 and f"foundry-event_log.{fmt}" in r.headers["content-disposition"]
        if fmt == "json":
            assert [x["message"] for x in json.loads(r.text)] == [f'é "{i}"\r\nx' for i in range(3)]
        z = zipfile.ZipFile(io.BytesIO(c.get(f"/admin/api/data/export-all?format={fmt}").content))
        man = json.loads(z.read("manifest.json"))
        assert {t["table"] for t in man["tables"]} == {n[:-len(fmt) - 1] for n in z.namelist()
                                                       if n != "manifest.json"}
        assert next(t for t in man["tables"] if t["table"] == "event_log")["rows"] >= 3
    r = c.get("/admin/api/data/export?table=event_log&format=json&source=nothing")
    assert json.loads(r.text) == []
    assert c.get("/admin/api/data/export?table=kv").status_code == 400
    assert c.get("/admin/api/data/export?table=event_log&format=xml").status_code == 400
    assert not list(tmp.iterdir())


def test_a_window_reads_by_the_time_index_and_both_ways_a_time_is_written(tmp_path):
    db = Database(str(tmp_path / "x.sqlite"))
    for fmt, ago in (("%Y-%m-%dT%H:%M:%S+00:00", 1), ("%Y-%m-%d %H:%M:%S", 1),
                     ("%Y-%m-%dT%H:%M:%S+00:00", 5), ("%Y-%m-%d %H:%M:%S", 5)):
        db.execute("INSERT INTO perf_samples (ts, model, prompt_tokens) VALUES (?,?,?)",
                   (time.strftime(fmt, time.gmtime(time.time() - ago * 3600)), "m", 7))
    where, args = since(2)
    assert db.query_one(f"SELECT COUNT(*) AS n FROM perf_samples WHERE {where}", args)["n"] == 2
    plan = db.query(f"EXPLAIN QUERY PLAN SELECT prompt_tokens FROM perf_samples WHERE {where}", args)
    assert "SEARCH" in plan[0]["detail"] and "ts>" in plan[0]["detail"]
    assert pricing.compute_costs(db, hours=2)["tokens"]["input"] == 14
