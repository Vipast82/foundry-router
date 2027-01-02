"""v0.181.402: `GET /admin/api/dash`, the live dashboard's one small answer."""

import asyncio
import json
import time
import types
from datetime import datetime, timedelta, timezone

import pytest

from foundry_router import dash as D
from foundry_router import livecount
from foundry_router import perf_history as ph
from foundry_router.db import Database


def _ts(ago=0.0):
    return (datetime.now(timezone.utc) - timedelta(seconds=ago)).isoformat()


def _req(db, ago=60, persona="Implementer", client="kilo", model="opus", backend="cloud",
         outcome="ok", notes=(), addr=""):
    db.execute("INSERT INTO request_log (ts, persona, client_model, client_id, client_addr, "
               "served_model, served_backend, outcome, status, guardrail_events, tool_calls) "
               "VALUES (?,?,?,?,?,?,?,?,?,?,'[]')",
               (_ts(ago), persona, model, client, addr, model, backend, outcome,
                "ok" if outcome == "ok" else "error", json.dumps(list(notes))))


def _tool(db, ago=60, source="direct", caller="Implementer · opus", client="", server="search",
          tool="web_search", ok=1, ms=100):
    db.execute("INSERT INTO mcp_call_log (ts, source, caller, client, server, tool, ok, "
               "duration_ms) VALUES (?,?,?,?,?,?,?,?)",
               (_ts(ago), source, caller, client, server, tool, ok, ms))


def _sample(db, model="opus", persona="Implementer", ttft=900, tps_ns=10**9, out=100,
            source="server", prompt=1000):
    ph.record_sample(db, model=model, backend="cloud", persona=persona, prompt_tokens=prompt,
                     completion_tokens=out, eval_duration_ns=tps_ns, ttft_ms=ttft, wall_ms=2000,
                     timing_source=source)


@pytest.fixture()
def db(tmp_path):
    return Database(tmp_path / "d.sqlite")


def _names(view, kind):
    return {n[1]: c for n, c in view["nodes"].items() if n[0] == kind}


# ------------------------------------------------------------------------------ the day

def test_the_day_adds_up_what_the_logs_say(db):
    for _ in range(3):
        _req(db, notes=["lessons: 4 approved rule(s) in the prompt", "something else"])
    _req(db, persona="Local", client="", model="qwen", backend="card", outcome="error",
         notes=["recall: case-7 (81%)", "lessons: 2 rule(s) are scoped to other work"])
    _req(db, ago=2 * D.DAY)                                  # older than the window
    _sample(db)
    _sample(db, persona="Local", model="qwen", ttft=100, out=50, source="estimated")
    v = D.Day().read(db.reader())
    assert (v["ok"], v["fail"]) == (3, 1)
    assert _names(v, "client") == {"kilo": 3, D.ROUTER: 1}
    assert _names(v, "model") == {"opus": 3, "qwen": 1}
    assert v["edges"][(("persona", "Implementer"), ("model", "opus"), "m")] == 3
    assert v["edges"][(("persona", "Implementer"), ("ref", "rules"), "r")] == 3
    assert v["refs"]["rules"] == 3 and v["refs"]["past"] == 1 and v["refs"]["web"] == 0
    assert v["tokens"] == [["Implementer", 1000, 100], ["Local", 1000, 50]]
    assert v["wait"]["n"] == 2 and v["wait"]["hours"][23] in (100, 900)
    assert v["speeds"][("opus", "cloud")] == (100.0, True)
    assert v["speeds"][("qwen", "cloud")] == (50.0, False)   # worked out, and said so
    assert v["hours"][23] == [4, 1] and sum(h[0] for h in v["hours"]) == 4


def test_a_tool_call_starts_at_who_the_router_knows_called(db):
    _tool(db)
    _tool(db, source="aggregator", caller="all", client="claude-code/2.1.0 (cli)", server="docs")
    _tool(db, source="aggregator", caller="all", client="", server="docs")
    _tool(db, source="research", caller="opus", server="search", ok=0)
    _tool(db, source="other", caller="", server="media", tool="media_status")
    v = D.Day().read(db.reader())
    starts = {(e[0], e[1][1]) for e in v["edges"] if e[1][0] == "tool"}
    assert starts == {(("persona", "Implementer"), "search"), (("client", "claude-code"), "docs"),
                      (("client", "Unnamed program"), "docs"), (("client", D.RESEARCH), "search"),
                      (("client", D.ROUTER), "media")}
    assert not [e for e in v["edges"] if e[0][0] == "persona" and e[1] == ("tool", "docs")]
    assert v["refs"] == {"rules": 0, "past": 0, "web": 1, "books": 2, "media": 0}
    assert ["search", "web_search", 2, 1, 100] in v["tools"]
    by = {s[0]: s for s in v["servers"]}
    assert by["search"][:4] == ["search", 2, 1, 100] and by["search"][4][23] == 2
    assert v["ref_hours"]["books"] == [0] * 23 + [2]


def test_only_new_rows_are_read_again_and_a_cleared_log_starts_over(db):
    reads = []

    class Reader:
        def query(self, sql, params=()):
            rows = db.query(sql, params)
            if "LIMIT" in sql:
                reads.append(len(rows))
            return rows
    d = D.Day()
    for _ in range(5):
        _req(db)
    assert d.read(Reader())["ok"] == 5 and sum(reads) == 5
    reads.clear()
    _req(db)
    assert d.read(Reader())["ok"] == 6 and sum(reads) == 1
    db.execute("DELETE FROM request_log")
    assert d.read(Reader())["ok"] == 0
    _req(db)
    assert d.read(Reader())["ok"] == 1


def test_what_is_older_than_a_day_leaves(db):
    _req(db)
    _tool(db)
    d = D.Day()
    now = time.time()
    assert d.read(db.reader(), now)["ok"] == 1
    v = d.read(db.reader(), now + D.DAY + 2 * D.BUCKET)
    assert v["ok"] == 0 and not v["nodes"] and not v["edges"] and not v["seen"]
    assert not d.pieces


def test_an_impossible_speed_is_nobodys_usual_speed(db):
    _sample(db, model="old", tps_ns=10**7, source="estimated")          # 10,000 tokens a second
    _sample(db, model="new", source=livecount.BURST)
    v = D.Day().read(db.reader())
    assert v["speeds"] == {}


@pytest.mark.parametrize("server,tool,want", [
    ("searxng", "web_search", "web"), ("crawl4ai", "md", "web"), ("Roblox-docs", "roblox_search", "books"),
    ("context7", "query-docs", "books"), ("Media_Gen", "generate_image", "media"),
    ("Media_Gen", "search_library", ""), ("Media_Gen", "media_check_job", ""),
    ("memory", "create_entities", ""), ("memory", "search_nodes", ""),
    ("robloxstudio", "execute_luau", ""), ("sqlite", "read_query", ""),
    ("x", "sequentialthinking", "")])
def test_what_kind_of_reference_data_a_tool_brings(server, tool, want):
    assert D.ref_of(server, tool) == want


@pytest.mark.parametrize("ua,want", [
    ("claude-code/2.1.0 (external, cli)", "claude-code"), ("Kilo Code", "Kilo Code"),
    ("python-httpx/0.27", "python-httpx"), ("", ""), (None, ""), ("<script>", "")])
def test_the_programs_short_name(ua, want):
    assert D.program_of(ua) == want


# ------------------------------------------------------------------------------ the sources

def test_how_the_waits_are_spread():
    assert D._spread([]) == {"step_ms": None, "bars": []}
    s = D._spread([400] * 95 + [90_000] * 5)
    assert s["step_ms"] * 14 >= 400 and sum(s["bars"]) == 100
    s = D._spread([1000 * i for i in range(20)])
    assert s["step_ms"] == 2000 and s["bars"][0] == 2 and sum(s["bars"]) == 20


async def test_a_slow_source_never_holds_up_the_answer():
    gate, runs = asyncio.Event(), []

    async def slow(svc):
        runs.append(1)
        await gate.wait()
        return "there"
    s = D.Source("x", 0.0, slow)
    s.poke(None)
    s.poke(None)
    await asyncio.sleep(0)
    s.poke(None)
    assert s.data is None and s.state() == {"at": None} and runs == [1]
    gate.set()
    await s.task
    assert s.data == "there" and s.state()["at"]


async def test_a_source_that_fails_says_so_and_keeps_its_last_figures():
    out = [[1], RuntimeError("engine\nis away")]

    async def fn(svc):
        x = out.pop(0)
        if isinstance(x, Exception):
            raise x
        return x
    s = D.Source("x", 0.0, fn)
    for _ in range(2):
        s.poke(None)
        await s.task
    assert s.data == [1] and s.state()["error"].startswith("RuntimeError: engine")


async def test_a_source_is_left_alone_until_its_time():
    n = []

    async def fn(svc):
        n.append(1)
    s = D.Source("x", 60, fn)
    s.poke(None)
    await s.task
    s.poke(None)
    assert len(n) == 1


# ------------------------------------------------------------------------------ the answer

def _wait_for_day(client, tries=100):
    for _ in range(tries):
        body = client.get("/admin/api/dash").json()
        if body["day"] is not None:
            return body
        client.app.state.services._dash._body = b""
        time.sleep(0.05)
    raise AssertionError(body["sources"])


def test_the_first_answer_says_what_is_not_there_yet(client):
    r = client.get("/admin/api/dash")
    b = r.json()
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert b["requests"] == [] and b["tps"] == 0 and b["series"] == []
    assert set(b["sources"]) == {"day", "usage", "slots", "queue", "engines", "disk", "events"}
    if b["day"] is None:
        assert b["sources"]["day"]["at"] is None
    b = _wait_for_day(client)
    assert b["day"]["requests"] == 0 and b["day"]["wait"]["p50"] is None
    assert b["map"]["edges"] == []


def test_running_work_is_on_the_map_with_its_words(client):
    svc = client.app.state.services
    _req(svc.db)
    m = livecount.meter_of(svc.pool)
    cid = svc.pool._inflight_enter("opus", "cloud")
    call = svc.pool._calls[cid]
    call.update(client="kilo", persona="Implementer")
    call["count"] = livecount.Count(m, ("opus", "cloud"))
    call["count"].chunk({"content": "word" * 30})
    svc.mcp._inflight[1] = {"server": "search", "tool": "web_search", "since": time.monotonic(),
                            "attr": {"source": "direct", "caller": "Implementer · opus"}}
    b = _wait_for_day(client)
    assert b["requests"][0]["written"] == 30 and b["requests"][0]["who"] == "kilo"
    assert b["tools_now"][0]["from"] == ["persona", "Implementer"]
    nodes = b["map"]["nodes"]
    live = {(nodes[e[0]]["name"], nodes[e[1]]["name"]) for e in b["map"]["edges"] if e[4]}
    assert live == {("kilo", "Implementer"), ("Implementer", "opus"), ("opus", "cloud"),
                    ("Implementer", "search")}
    row = [x for x in b["models"] if x["model"] == "opus"][0]
    assert row["live"] == 1 and row["n"] == 1
    assert len(b["series"][0]["tps"]) == D.SERIES_POINTS


def test_a_model_that_writes_in_one_piece_has_no_speed_yet_rather_than_none(client):
    svc = client.app.state.services
    svc.pool._inflight_enter("opus", "cloud")
    b = client.get("/admin/api/dash").json()
    row = b["models"][0]
    assert row["live"] == 1 and row["now"] is None and b["tps"] == 0
    if b["day"] is None:
        assert row["n"] is None and b["map"]["nodes"][0]["n"] is None
    first = time.monotonic()                      # the read the first question began ends before ours is put in
    while not svc._dash.sources["engines"].task.done() and time.monotonic() - first < 20:
        time.sleep(.02)
    assert svc._dash.sources["engines"].task.done()
    svc._dash.sources["engines"].data = [{"backend": "cloud", "tps": 61.5}]
    svc._dash.sources["engines"].tried = time.monotonic()
    svc._dash._body = b""
    row = client.get("/admin/api/dash").json()["models"][0]
    assert row["now"] == 61.5 and row["src"] == "engine"


def test_clearing_records_counts_the_day_again(client):
    svc = client.app.state.services
    _req(svc.db)
    _sample(svc.db, model="a")
    _sample(svc.db, model="b")
    assert _wait_for_day(client)["day"]["wait"]["n"] == 2
    assert client.post("/admin/api/perf/clear", json={"model": "a", "live": False,
                                                      "truncations": False}).status_code == 200
    assert svc._dash.day.stale
    v = svc._dash.day.read(svc.db.reader())
    assert v["wait"]["n"] == 1 and v["ok"] == 1


def test_nothing_new_is_not_added_up_again(db, monkeypatch):
    d = D.Day()
    _req(db)
    first = d.read(db.reader())
    assert d.read(db.reader()) is first
    _req(db)
    assert d.read(db.reader())["ok"] == 2


async def test_the_subscription_figures_read_no_ledger_and_name_no_account(monkeypatch):
    from foundry_router import budget

    async def monitor(svc):
        raise AssertionError("the whole budget monitor is too much for a timer")

    async def accounts(svc):
        w = [{"name": "5h", "used_pct": 38, "resets_in_s": 60, "account_label": who}
             for who in ("somebody@example.com", "other@example.com")]
        return {"x": {"account": "x:codex", "kind": "subscription", "provider_windows": w},
                "l": {"account": "card", "kind": "local", "provider_windows": None}}, None
    monkeypatch.setattr(budget, "monitor", monitor)
    monkeypatch.setattr(budget, "provider_accounts", accounts)
    out = await D._usage(None)
    assert len(out) == 1 and out[0]["accounts"] == 2
    assert [w["account"] for w in out[0]["windows"]] == [1, 2] and "@" not in json.dumps(out)


def test_the_slots_are_read_and_never_changed(db, monkeypatch):
    from foundry_router import slot_pool
    for name in ("state_of", "settle", "sync", "ensure", "moves"):
        monkeypatch.setattr(slot_pool, name, lambda *a, **k: 1 / 0)
    beat = {"projects": ["game"], "slot_use": {"game": {"s1": "gate"}},
            "tracks": {"game": {"tracks": [
                {"name": "t", "state": "running", "slot": "s1", "current_sprint": "GO-1"},
                {"name": "u", "state": "merged", "slot": "s1", "current_sprint": "GO-0"}]}}}
    ms = [{"name": "m1", "kind": "slot", "slot": "s1", "project": "game"},
          {"name": "m2", "kind": "slot", "slot": "s2", "project": ""},
          {"name": "pc", "kind": "workstation", "slot": "", "project": ""}]
    svc = types.SimpleNamespace(db=db, machines=types.SimpleNamespace(list=lambda: ms),
                                control=types.SimpleNamespace(sources=lambda: [
                                    {"kind": "coordinator", "fresh": True, "detail": beat}]))
    rows = D._slot_rows(svc)                               # no table of moves yet
    assert rows == [{"name": "m1", "slot": "s1", "project": "game", "state": "assigned",
                     "use": "gate", "sprints": ["GO-1"]},
                    {"name": "m2", "slot": "s2", "project": "", "state": "free", "use": "",
                     "sprints": []}]
    db.execute("CREATE TABLE slot_moves (id INTEGER PRIMARY KEY, machine, state, from_project)")
    db.execute("INSERT INTO slot_moves (machine, state, from_project) VALUES "
               "('m1','done','game'), ('m1','refused','game')")
    assert D._slot_rows(svc)[0]["state"] == "refused"


def test_three_screens_cost_what_one_costs(client, monkeypatch):
    built = []
    real = D.Dash.build
    monkeypatch.setattr(D.Dash, "build", lambda self, svc: built.append(1) or real(self, svc))
    monkeypatch.setattr(D, "KEEP_SECONDS", 60)
    bodies = {client.get("/admin/api/dash").content for _ in range(3)}
    assert len(built) == 1 and len(bodies) == 1


def test_forty_models_and_two_hundred_tools_stay_small(client):
    svc = client.app.state.services
    long = "a-very-long-name-that-somebody-gave-to-it-" * 3
    for i in range(70):
        _req(svc.db, persona=f"P{i % 45} {long}", client=f"c{i} {long}", model=f"m{i} {long}",
             backend=f"b{i % 9}")
        _sample(svc.db, persona=f"P{i % 45}", model=f"m{i} {long}")
    for i in range(300):
        _tool(svc.db, server=f"s{i % 60} {long}", tool=f"t{i} {long}", caller=f"P{i % 45} {long}")
    for i in range(30):
        svc.db.log_event("error", "pool", "x" * 5000)
        svc.pool._inflight_enter(f"m{i} {long}", "b1")
    b = _wait_for_day(client)
    svc._dash._body = b""
    raw = client.get("/admin/api/dash").content
    assert len(raw) <= D.MAX_BYTES
    kinds = {}
    for n in b["map"]["nodes"]:
        kinds[n["kind"]] = kinds.get(n["kind"], 0) + 1
    assert max(kinds.values()) <= D.MAX_NODES
    assert b["map"]["more"]["model"] == 30 and b["map"]["more"]["tool"] == 20
    assert b["models_more"] and b["day"]["tools_more"] >= 260
    n = len(b["map"]["nodes"])
    assert all(e[0] < n and e[1] < n for e in b["map"]["edges"])


def test_what_does_not_fit_into_the_answer_is_counted(client):
    """v0.181.427: requests and sprints past the fortieth, and those left out to keep the answer small."""
    svc = client.app.state.services
    _wait_for_day(client)
    for i in range(50):
        svc.pool._inflight_enter(f"m{i}", "b1")
    d = svc._dash
    d.sources["queue"].data = [{"id": f"S{i}", "state": "x", "project": "g", "why": "", "phase": "", "attempt": None} for i in range(60)]
    out = d.build(svc)
    assert len(out["requests"]) == len(out["queue"]) == D.MAX_ROWS and out["more"] == {"requests": 10, "queue": 20}
    while D._shorten(out):
        pass
    assert out["more"]["requests"] + len(out["requests"]) == 50 and out["more"]["queue"] + len(out["queue"]) == 60


def test_not_a_number_from_an_engine_does_not_break_the_page():
    out = json.loads(D._dump({"a": float("nan"), "b": [1.5, float("inf")], "c": {"d": (1, "x")}}))
    assert out == {"a": None, "b": [1.5, None], "c": {"d": [1, "x"]}}


def test_a_source_that_breaks_leaves_the_rest(client, monkeypatch):
    def boom(svc):
        raise RuntimeError("no slots today")
    monkeypatch.setattr(D, "_slot_rows", boom)
    b = _wait_for_day(client)
    for _ in range(100):
        if "error" in b["sources"]["slots"]:
            break
        client.app.state.services._dash._body = b""
        time.sleep(0.05)
        b = client.get("/admin/api/dash").json()
    assert b["slots"] is None and "no slots today" in b["sources"]["slots"]["error"]


def test_the_sprint_queue_and_events_are_short_rows(db):
    db.execute("INSERT INTO work_tasks (project_id, task_id, state, data, updated_ts) "
               "VALUES ('g','GO-1','IMPLEMENTING',?,?)",
               (json.dumps({"phase": "gate", "attempt": 2, "blocker": "b" * 900}), time.time()))
    db.execute("INSERT INTO work_tasks (project_id, task_id, state, data, updated_ts) "
               "VALUES ('g','GO-2','PLANNED','not json',?)", (time.time(),))
    db.execute("INSERT INTO work_tasks (project_id, task_id, state, data, updated_ts) "
               "VALUES ('g','OLD','COMPLETE','{}',?)", (time.time() - 9 * D.DAY,))
    rows = {r["id"]: r for r in D._queue_rows(db)}
    assert set(rows) == {"GO-1", "GO-2"}
    assert rows["GO-1"]["attempt"] == 2 and len(rows["GO-1"]["why"]) == 100
    db.log_event("warning", "pool", "y" * 900)
    ev = asyncio.run(D._events(types.SimpleNamespace(db=db)))
    assert len(ev[0]["text"]) == 160 and ev[0]["level"] == "warning"


def test_no_prompt_and_no_arguments_are_in_the_answer(client):
    svc = client.app.state.services
    svc.db.execute("INSERT INTO request_log (ts, persona, client_id, served_model, status, summary, "
                   "tool_calls, error) VALUES (?,?,?,?,?,?,?,?)",
                   (_ts(), "Local", "web", "qwen", "ok", "MY PRIVATE QUESTION",
                    json.dumps([{"tool": "x", "arguments": {"q": "MY PRIVATE QUESTION"}}]),
                    "MY PRIVATE QUESTION"))
    b = _wait_for_day(client)
    assert b["day"]["requests"] == 1 and "PRIVATE" not in json.dumps(b)


# ------------------------------------------------------------------- with users on

PW, KEY, CHAT = "correct horse battery", "fnd_admin_key_123456", "fnd_chat_key_1234567"


@pytest.fixture()
def users(app):
    """The router with users on, an admin and a child: (a client, sign in as, the header for writes)."""
    from fastapi.testclient import TestClient

    from foundry_router import users as U
    from foundry_router.client_keys import hash_key

    async def peer(scope, receive, send):                    # the app sees an address of the LAN
        await app({**scope, "client": ("192.168.0.20", 50123)} if scope["type"] == "http" else scope, receive, send)
    app.state.services.config_store.save(lambda raw: raw.update(clients=[
        {"name": "ops", "key_hash": hash_key(KEY), "scopes": ["admin"]},
        {"name": "chat", "key_hash": hash_key(CHAT), "scopes": ["inference"]}]))
    with TestClient(peer, base_url="https://testserver") as c:
        h = {"Authorization": "Bearer " + KEY}
        for name, role in (("mother", "admin"), ("child", "user")):
            assert c.post("/admin/api/users", json={"name": name, "role": role, "password": PW}).status_code == 200
        assert c.post("/admin/api/config/users_auth", json={"enabled": True, "allow_http_login": True}, headers=h).status_code == 200

        def sign_in(name):
            c.cookies.clear()
            assert c.post("/auth/login", json={"username": name, "password": PW}).status_code == 200
            return {"X-Foundry-CSRF": c.cookies.get(U.HOST_PREFIX + U.CSRF_COOKIE) or c.cookies.get(U.CSRF_COOKIE)}
        yield c, sign_in


def test_with_users_on_only_an_admin_sees_the_dashboards_figures(users):
    c, sign_in = users
    assert c.get("/admin/api/dash").status_code == 401
    assert c.get("/admin/api/dash", headers={"Authorization": "Bearer " + CHAT}).status_code == 403
    assert c.get("/admin/api/dash", headers={"Authorization": "Bearer " + KEY}).status_code == 200
    sign_in("child")
    assert c.get("/admin/api/dash").status_code == 403
    sign_in("mother")
    r = c.get("/admin/api/dash")
    assert r.status_code == 200 and "map" in r.json()
