"""v0.181.372: large reads, exports and clears never hold up the router's other requests."""
import ast
import asyncio
import io
import json
import time
import zipfile
from pathlib import Path

import httpx
import pytest

from foundry_router import datatools, pricing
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
    now = time.time()
    svc.db.executemany(
        "INSERT INTO request_log (ts, persona, status, models_used, client_addr) VALUES (?,?,?,?,?)",
        ((time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(now - i / 10)), "P", "ok",
          '[{"model":"m","prompt_tokens":10,"completion_tokens":5}]', "1.2.3.4") for i in range(200_000)))
    return c, svc


def test_a_large_export_and_clear_leave_the_router_answering(big):
    c, svc = big
    slow = []

    async def go():
        transport = httpx.ASGITransport(app=c.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test",
                                     headers=dict(c.headers), timeout=120) as h:
            async def during(job):
                """The longest time the loop, and one small database read on it, had to wait."""
                worst = 0.0
                while not job.done():
                    t = time.monotonic()
                    await asyncio.sleep(0.005)
                    svc.db.query_one("SELECT value FROM kv WHERE key='x'")
                    worst = max(worst, time.monotonic() - t)
                slow.append(round(worst, 2))
                return job.result()
            for path in ("clients/activity?hours=24", "data/export?table=request_log",
                         "data/export-all?tables=request_log&format=csv"):
                r = await during(asyncio.ensure_future(h.get("/admin/api/" + path)))
                assert r.status_code == 200, r.text[:300]
                if "table=" in path:
                    assert r.text.count("\n") == 200_000
            r = await during(asyncio.ensure_future(
                h.post("/admin/api/data/clear", json={"table": "request_log"})))
            assert r.json()["deleted"] == 200_000, r.text
    asyncio.run(go())
    assert max(slow) < 0.5, slow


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
