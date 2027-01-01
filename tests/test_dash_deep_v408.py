"""v0.181.408: the dashboard's detail pages: Engines, Journey and Tools (dash_deep.py, dash_deep.js).

What the router answers is checked against what its logs hold; the pages run in Node, in the same
stand-in for a browser as the dashboard itself."""

import json
import re
import time
import types
from datetime import datetime, timezone

import pytest

from foundry_router import dash as D
from foundry_router import dash_deep as X
from foundry_router import perf_history as ph
from foundry_router.db import Database
from tests.test_dash_page_v402 import DATA, STATIC, node, open_page, run

NOW = 1_800_000_000.0                       # a full hour: 08:00 UTC
NONE = {"calls": [], "brain": []}


def _iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


@pytest.fixture()
def db(tmp_path):
    return Database(tmp_path / "d.sqlite")


def _request(db, rid, end, s=10.0, persona="Implementer", client="kilo", outcome="ok", notes=(),
             error="", model="opus"):
    db.execute("INSERT INTO request_log (ts, persona, client_model, client_id, client_addr, "
               "served_model, served_backend, outcome, status, guardrail_events, tool_calls, "
               "request_id, duration_ms, error) VALUES (?,?,?,?,'',?,'cloud',?,?,?,'[]',?,?,?)",
               (_iso(end), persona, model, client, model, outcome,
                "ok" if outcome == "ok" else "error", json.dumps(list(notes)), rid, int(s * 1000),
                error))


def _answer(db, rid, end, wall=4.0, ttft=1.0, model="opus", backend="cloud", prompt=1000, kept=0,
            out=300, queue=0.0, source="server", clocked=True, tps=None, read=None, load=0.0):
    ph.record_sample(db, model=model, backend=backend, persona="Implementer", prompt_tokens=prompt,
                     cached_tokens=kept, completion_tokens=out, wall_ms=int(wall * 1000),
                     ttft_ms=ttft * 1000 if ttft else None, queue_ms=queue * 1000,
                     load_duration_ns=int(load * 1e9), timing_source=source, finish_reason="stop",
                     sent_at=_iso(end - wall) if clocked else None,
                     first_token_at=_iso(end - wall + ttft) if clocked and ttft else None)
    db.execute("UPDATE perf_samples SET ts=?, request_id=?, decode_tps=COALESCE(?, decode_tps), "
               "prefill_tps=COALESCE(?, prefill_tps) WHERE id=(SELECT MAX(id) FROM perf_samples)",
               (_iso(end + .01), rid, tps, read))


def _tool(db, rid, end, s=1.0, server="searxng", tool="searxng_web_search", ok=1, error="", late=0,
          brought=500, source="direct", caller="Implementer · opus", client=""):
    db.execute("INSERT INTO mcp_call_log (ts, source, caller, client, server, tool, ok, duration_ms, "
               "attempts, timed_out, error, result_tokens, request_id) VALUES (?,?,?,?,?,?,?,?,1,?,?,?,?)",
               (_iso(end), source, caller, client, server, tool, ok, int(s * 1000), late, error,
                brought, rid))


def _journey(db, rid, live=NONE, tools=(), now=NOW):
    return X.journey(db.reader(), rid, live, list(tools), now)


# ------------------------------------------------------------------------------ one request

def test_a_request_is_told_from_start_to_end(db):
    """Prepared, answer, tool, answer, finished: on one clock, in seconds from the start."""
    _request(db, "r1", NOW - 50, s=12, notes=["lessons: 4 approved rule(s) in the prompt",
                                              "recall: case-7 (81%), case-9 (77%)"])
    _answer(db, "r1", NOW - 57, wall=4, ttft=1, queue=.5, prompt=1000, kept=800, out=300)
    _tool(db, "r1", NOW - 55, s=2)
    _answer(db, "r1", NOW - 50.5, wall=4, ttft=2, prompt=1500, out=100)
    j = _journey(db, "r1")
    assert [s["k"] for s in j["steps"]] == ["prep", "call", "tool", "call", "end"]
    prep, one, tool, two, end = j["steps"]
    assert (j["s"], j["live"], j["who"], j["persona"], j["model"], j["end"]) == \
        (12, False, "kilo", "Implementer", "opus", "ok")
    assert (prep["a"], prep["b"], prep["rules"], prep["past"]) == (0, .5, 4, 2)
    assert (one["a"], one["sent"], one["word"], one["b"]) == (.5, 1, 2, 5)
    assert (one["prompt"], one["kept"], one["written"], one["finish"]) == (1000, 800, 300, "stop")
    assert (tool["a"], tool["b"], tool["server"], tool["ref"], tool["brought"]) == \
        (5, 7, "searxng", "web", 500)
    assert (two["a"], two["b"]) == (7.5, 11.5) and (end["a"], end["b"]) == (11.5, 12)


def test_another_requests_steps_are_not_in_it_and_a_programs_own_calls_neither(db):
    _request(db, "r1", NOW - 50)
    _answer(db, "r1", NOW - 51)
    _answer(db, "r2", NOW - 51)
    _tool(db, "r2", NOW - 52)
    _tool(db, "", NOW - 52, source="mcp", caller="kilo")     # the router was asked by a program
    assert [s["k"] for s in _journey(db, "r1")["steps"]] == ["prep", "call", "end"]


def test_an_unknown_request_is_none(db):
    assert _journey(db, "nothing") is None


def test_an_answer_that_came_in_one_piece_has_no_first_word(db):
    """An older line without its own clock times is worked back from its end."""
    _request(db, "r1", NOW - 10, s=5)
    _answer(db, "r1", NOW - 10, wall=5, ttft=None, clocked=False, source="burst")
    call = next(s for s in _journey(db, "r1")["steps"] if s["k"] == "call")
    assert call["word"] is None and call["tps"] is None and not call["counted"]
    assert call["b"] - call["a"] == pytest.approx(5, abs=.05)


def test_a_first_word_outside_its_answer_is_not_shown(db):
    _request(db, "r1", NOW - 10, s=5)
    _answer(db, "r1", NOW - 10, wall=5)
    db.execute("UPDATE perf_samples SET first_token_at=?", (_iso(NOW + 500),))
    assert next(s for s in _journey(db, "r1")["steps"] if s["k"] == "call")["word"] is None


def test_what_runs_now_is_the_last_step_and_the_request_is_open(db):
    _answer(db, "r1", NOW - 20)
    call = {"request_id": "r1", "seconds": 8.0, "model": "opus", "backend": "cloud",
            "phase": "reading the prompt", "written": 0, "tps": None, "client_label": "kilo",
            "persona": "Implementer", "progress": {"prefill": {"processed": 400, "total": 900}}}
    tool = {"request_id": "r1", "seconds": 2.0, "server": "crawl4ai", "tool": "md"}
    j = _journey(db, "r1", {"calls": [call, {**call, "request_id": "r2"}], "brain": []},
                 [tool, {**tool, "request_id": ""}])
    assert j["live"] and j["end"] == "" and (j["who"], j["persona"]) == ("kilo", "Implementer")
    assert [(s["k"], bool(s.get("live"))) for s in j["steps"]] == \
        [("call", False), ("call", True), ("tool", True)]
    assert (j["steps"][1]["read"], j["steps"][1]["to_read"]) == (400, 900)
    assert j["steps"][1]["b"] == j["steps"][2]["b"] == j["s"]


def test_a_request_the_router_lost_ends_with_its_last_step(db):
    """The router was stopped in the middle: no line at the end, and it is not called running."""
    _answer(db, "r1", NOW - X.LOST_SECONDS - 60, wall=4)
    j = _journey(db, "r1")
    assert not j["live"] and j["end"] == "" and j["s"] == 4
    _answer(db, "r2", NOW - 5, wall=4)                         # between two answers
    assert _journey(db, "r2")["live"]


def test_a_try_that_was_refused_and_one_that_failed_are_steps(db):
    _request(db, "r1", NOW - 10, s=20, outcome="error", error="upstream closed")
    for i, (status, why) in enumerate((("denied", "over the daily limit"), ("error", "HTTP 500"),
                                       ("completed", ""))):
        db.execute("INSERT INTO usage_events (ts, settled_ts, backend, model, status, detail, "
                   "request_id) VALUES (?,?,?,?,?,?,'r1')",
                   (NOW - 28 + i, NOW - 27 + i, "cloud", "opus", status, why))
    j = _journey(db, "r1")
    bad = [s for s in j["steps"] if s["k"] == "failed"]
    assert [(s["how"], s["why"]) for s in bad] == [("refused", "over the daily limit"),
                                                   ("failed", "HTTP 500")]
    assert (j["end"], j["why"]) == ("error", "upstream closed")


@pytest.mark.parametrize("status, detail, how", [
    ("released", "cancelled while queued", "queued"), ("released", "connection refused", "unreached"),
    ("error", "stream did not complete", "stopped"), ("error", "call did not complete", "stopped")],
    ids=["queued", "unreached", "stream", "call"])
def test_a_try_that_was_given_up_says_how(db, status, detail, how):
    _request(db, "r1", NOW - 10, s=300, outcome="cancelled")
    db.execute("INSERT INTO usage_events (ts, settled_ts, backend, model, status, detail, request_id) "
               "VALUES (?,?,'cloud','opus',?,?,'r1')", (NOW - 309, NOW - 10.2, status, detail))
    steps = _journey(db, "r1")["steps"]
    assert [s["k"] for s in steps] == ["prep", "failed", "end"] and steps[1]["how"] == how
    assert steps[1]["b"] - steps[1]["a"] == pytest.approx(298.8)


def test_a_request_without_any_step_does_not_say_what_happened(db):
    _request(db, "r1", NOW - 10, s=300, outcome="cancelled", notes=["recall: case-7 (81%)"])
    prep, end = _journey(db, "r1")["steps"]
    assert (prep["a"], prep["b"], prep["past"]) == (0, 0, 1)
    assert (end["a"], end["b"], end["known"]) == (0, 300, False)


def test_a_model_is_never_loaded_after_its_first_word(db):
    _request(db, "r1", NOW - 10, s=5)
    _answer(db, "r1", NOW - 10, wall=5, ttft=1, load=3)
    call = next(s for s in _journey(db, "r1")["steps"] if s["k"] == "call")
    assert call["loaded"] == call["word"]


def test_an_id_as_long_as_the_router_takes_it_leads_to_its_request(db):
    from foundry_router.request_context import clean_request_id
    rid = "chatcmpl-" + "x" * 91
    assert clean_request_id(rid) == rid and len(rid) == 100
    _request(db, rid, NOW - 10)
    _tool(db, rid, NOW - 12)
    r = db.reader()
    assert X.ended(r)[0]["id"] == _journey(db, rid)["id"] == rid
    assert X.calls(r, "searxng", None, NOW)["calls"][0]["req"] == rid
    assert D._requests({"calls": [{"request_id": rid, "seconds": 1}]})[0]["id"] == rid


def test_a_long_request_is_cut_and_says_so(db, monkeypatch):
    monkeypatch.setattr(X, "MAX_STEPS", 200)
    _request(db, "r1", NOW - 10, s=1000)
    for i in range(X.MAX_STEPS + 10):
        _tool(db, "r1", NOW - 900 + i, s=.5)
    j = _journey(db, "r1")
    assert len(j["steps"]) == X.MAX_STEPS and j["more"] >= 1


def test_a_long_request_counts_all_that_is_not_in_it(db, monkeypatch):
    monkeypatch.setattr(X, "MAX_STEPS", 40)
    _request(db, "r1", NOW - 10, s=900)
    for i in range(70):
        _tool(db, "r1", NOW - 900 + 10 * i, s=.5)
        _answer(db, "r1", NOW - 895 + 10 * i, wall=4)
    j = _journey(db, "r1")
    assert len(j["steps"]) == 40 and j["steps"][0]["a"] < 20 and j["before"] == 0
    assert j["more"] == 140 - 40 + 2                          # the preparation and the end are steps too


def test_of_a_long_one_that_runs_the_newest_steps_are_sent_and_its_start_stays(db, monkeypatch):
    monkeypatch.setattr(X, "MAX_LIVE", 20)
    for i in range(50):
        _answer(db, "r1", NOW - 600 + 10 * i, wall=4)
        _tool(db, "r1", NOW - 594 + 10 * i, s=1)
    j = _journey(db, "r1", live={"calls": [{"request_id": "r1", "seconds": 3, "model": "opus"}], "brain": []})
    assert j["live"] and len(j["steps"]) == 20 and j["before"] == 100 + 1 - 20 and j["more"] == 0
    assert j["steps"][-1]["live"] and j["steps"][0]["a"] > 400 and 603 < j["s"] < 605       # 604 s since its first answer began


def test_the_requests_to_choose_from_are_the_newest_and_each_is_there_once(db):
    for i in range(X.MAX_LIST + 5):
        _request(db, f"r{i}", NOW - 100 + i, outcome="timeout" if i % 2 else "cancelled")
    _request(db, "", NOW)                                       # the router's own work
    _request(db, "r1", NOW)
    out = X.ended(db.reader())
    ids = [r["id"] for r in out]
    assert ids[:2] == ["r1", f"r{X.MAX_LIST + 4}"] and len(ids) == len(set(ids)) == X.MAX_LIST
    # stopped by the program is no failure
    assert {r["end"]: r["ok"] for r in out[1:]} == {"timeout": False, "cancelled": True}


# ------------------------------------------------------------------------------ the models

def _service(**k):
    return types.SimpleNamespace(**{"type": "openai", "is_subscription": False,
                                    "effective_flavor": "", "url": "", **k})


@pytest.mark.parametrize("service, where", [
    (_service(is_subscription=True, url="https://example.com"), "plan"),
    (_service(type="ollama", url="https://example.com"), "own"),
    (_service(url="http://10.0.0.7:8000"), "own"),
    (_service(url="https://api.example.com/v1"), "paid"),
    (_service(), "")], ids=["plan", "ollama", "lan", "paid", "unknown"])
def test_where_a_model_runs(service, where):
    assert X._where(service) == where


def test_the_day_of_each_model(db):
    db.execute("INSERT OR REPLACE INTO models (id, context_length) VALUES ('opus', 200000)")
    _answer(db, "a", NOW - 100, prompt=1000, kept=600, out=10)
    _answer(db, "b", NOW - 90, prompt=3000, kept=0, out=20)
    _answer(db, "c", NOW - 80, model="small", backend="card", prompt=50)
    _answer(db, "d", NOW - 2 * D.DAY, prompt=99999)
    out = X.engines(db.reader(), {"cloud": _service(is_subscription=True)}, NOW)
    assert out[0] == {"model": "opus", "backend": "cloud", "calls": 2, "asked": 4000, "kept": 600,
                      "longest": 3000, "written": 30, "room": 200000, "where": "plan"}
    assert (out[1]["model"], out[1]["room"], out[1]["where"]) == ("small", None, "")


def test_a_point_is_the_middle_answer_of_its_minute_and_a_gap_stays_one(db):
    for tps in (10, 50, 60):
        _answer(db, "a", NOW - 90, tps=tps, read=1000, ttft=2)
    _answer(db, "a", NOW - 600, tps=99999, source="estimated")   # worked out, and impossible
    _answer(db, "a", NOW - 90, tps=7, backend="other")           # the same model somewhere else
    e = X.engine(db.reader(), "opus", "cloud", 30, NOW)
    assert e["step"] == 60 and e["from"] == NOW - 29 * 60 and len(e["write"]) == 30
    assert (e["ended"][27], e["write"][27], e["read"][27], e["first"][27]) == (3, 50, 1000, 2000)
    i = e["ended"].index(1)
    assert e["write"][i] is None and e["first"][i] == 1000      # it ended, its speed is not known
    assert sum(e["ended"]) == 4 and e["write"].count(None) == 29 and not e["cut"]
    day = X.engine(db.reader(), "opus", "cloud", 1440, NOW)
    assert len(day["write"]) == 48 and sum(day["ended"]) == 4


# ------------------------------------------------------------------------------ the tools

def test_the_tool_servers_by_the_hour_of_the_clock(db):
    now = NOW + 1800                                            # half past
    _tool(db, "", now - 60)
    _tool(db, "", now - 3600, ok=0, s=3)
    _tool(db, "", now - 60, server="memory", tool="search_nodes")
    _tool(db, "", NOW - 23 * 3600 - 1)                          # an hour too old
    t = X.tools(db.reader(), ["searxng", "memory", "idle"], now)
    assert t["from"] == NOW - 23 * 3600 and t["quiet"] == ["idle"] and t["more"] == 0
    s = t["servers"][0]
    assert (s["name"], s["n"], s["bad"], s["ms"]) == ("searxng", 2, 1, 2000)
    assert s["hours"][23] == 1 and s["hours"][22] == 1 and s["failed"][22] == 1
    assert sum(s["hours"]) == 2


def test_who_used_each_kind_of_reference_data_last(db):
    _tool(db, "", NOW - 50)
    _tool(db, "", NOW - 40, ok=0)                               # it brought nothing
    _request(db, "r", NOW - 30, persona="Local", notes=["lessons: 1 approved rule(s) in the prompt"])
    refs = X.tools(db.reader(), [], NOW)["refs"]
    assert refs["web"] == {"at": NOW - 50, "who": "Implementer", "how": "searxng_web_search on searxng"}
    assert refs["rules"] == {"at": NOW - 30, "who": "Local", "how": "1 learned rule added to the question"}
    assert set(refs) == {"web", "rules"}


def test_the_calls_of_one_hour_add_up_to_its_square(db):
    bad = len(range(0, X.MAX_CALLS + 10, 7))
    for i in range(X.MAX_CALLS + 10):
        _tool(db, "gone", NOW - 3000 + i, ok=int(i % 7 > 0), error="" if i % 7 else "too slow",
              late=int(not i % 7))
    _tool(db, "r1", NOW + 5)
    _request(db, "r1", NOW + 9)
    r = db.reader()
    t = X.tools(r, [], NOW + 60)["servers"][0]
    c = X.calls(r, "searxng", int(NOW - 3600), NOW + 60)
    assert (c["n"], c["bad"]) == (t["hours"][22], t["failed"][22]) == (X.MAX_CALLS + 10, bad)
    assert len(c["calls"]) == X.MAX_CALLS and c["calls"][0]["at"] == NOW - 3000 + X.MAX_CALLS + 9
    assert c["tools"] == [["searxng_web_search", X.MAX_CALLS + 10, bad, 1000]]
    assert not any(x["req"] for x in c["calls"])               # its request left no line
    day = X.calls(r, "searxng", None, NOW + 60)
    assert day["n"] == t["n"] and day["calls"][0]["req"] == "r1"
    assert X.calls(r, "searxng", None, NOW + 60, {"gone"})["calls"][1]["req"] == "gone"
    assert X.calls(r, "nobody", None, NOW)["calls"] == []


def test_a_request_is_found_without_reading_the_whole_log(db):
    """The big logs are read by an index: the pages ask again every few seconds."""
    for sql in ("SELECT * FROM request_log WHERE request_id=? ORDER BY id DESC LIMIT 1",
                "SELECT ts FROM perf_samples WHERE request_id=? ORDER BY id LIMIT 200"):
        plan = " ".join(r["detail"] for r in db.query("EXPLAIN QUERY PLAN " + sql, ("r1",)))
        assert "USING INDEX" in plan and "request" in plan, plan


def test_the_reads_of_the_day_start_at_the_day(db):
    """The two sums go by the time index: without it they would walk everything ever logged."""
    asked = []
    r = db.reader()

    class Seen:
        def query(self, sql, args=()):
            asked.append((sql, args))
            return r.query(sql, args)

        def query_one(self, sql, args=()):
            asked.append((sql, args))
            return r.query_one(sql, args)
    X.engines(Seen(), {}, NOW)
    X.engine(Seen(), "m", "b", 30, NOW)
    X.tools(Seen(), [], NOW)
    X.calls(Seen(), "s", None, NOW)
    X.journey(Seen(), "r1", NONE, [], NOW)
    n = 0
    for sql, args in asked:
        if re.search("mcp_call_log|perf_samples|request_log|usage_events|brain_calls", sql):
            plan = " ".join(x["detail"] for x in r.query("EXPLAIN QUERY PLAN " + sql, args))
            assert "SEARCH" in plan and "SCAN" not in plan, (sql, plan)
            n += 1
    assert n >= 10


# ------------------------------------------------------------------------------ the addresses

def test_the_addresses_answer_and_refuse(client):
    get = lambda p: client.get("/admin/api/dash/" + p)          # noqa: E731
    assert get("engines").json() == {"engines": []} and get("requests").json() == {"ended": []}
    assert get("engine?model=x&backend=y").json()["ended"] == [0] * 30
    assert get("engine?model=x&backend=y&minutes=7").status_code == 400
    r = get("journey?id=none")
    assert r.status_code == 404 and "no record" in r.json()["error"]
    assert get("journey").status_code == 404 and get("journey?id=" + "x" * 300).status_code == 404
    t = get("tools").json()
    assert [k[0] for k in t["kinds"]] == list(D.REFS) and t["servers"] == []
    assert all(len(k) == 6 and k[4] is None for k in t["kinds"])    # .420: conversations last
    assert get("calls?server=x").json()["calls"] == []
    assert get("calls?server=x&hour=-1").status_code == 400
    assert get("calls?server=x&hour=99999999999999").status_code == 400
    assert get("engines").headers["cache-control"] == "no-store"


def test_the_page_loads_the_detail_pages_after_the_dashboard(client):
    page = client.get("/ui").text
    at = [page.index(f"/ui/{f}?v=") for f in ("dash.js", "dash_looks.js", "dash_deep.js")]
    assert at == sorted(at)
    r = client.get("/ui/dash_deep.js")
    assert r.status_code == 200 and "javascript" in r.headers["content-type"]
    assert "http://" not in r.text and "https://" not in r.text


def test_a_tool_that_runs_knows_its_request(client):
    from foundry_router.tools import mcp_client as M
    m = client.app.state.services.mcp
    m._inflight["t"] = {"server": "s", "tool": "t", "since": time.monotonic(), "request_id": "r9"}
    try:
        assert [c["request_id"] for c in m.active_calls() if c["tool"] == "t"] == ["r9"]
    finally:
        m._inflight.pop("t")
    assert M._request_id() == ""                                # nobody asks: no request


# ------------------------------------------------------------------------------ the pages

DEEP = STATIC / "dash_deep.js"
CALL = {"k": "call", "a": 1, "b": 9, "sent": 2, "loaded": None, "word": 4, "model": "opus", "backend": "cloud",
        "prompt": 1000, "kept": 600, "written": 200, "thought": 0, "tps": 40, "counted": True, "finish": "stop"}
JOB = {"id": "e1", "at": 900, "s": 20, "live": False, "who": "kilo", "persona": "Implementer", "model": "opus",
       "end": "ok", "why": "", "more": 0, "steps": [
           {"k": "prep", "a": 0, "b": 1, "rules": 3, "past": 0}, CALL,
           {"k": "tool", "a": 9, "b": 11, "server": "search", "tool": "find", "ok": True, "ref": "web", "tries": 1,
            "late": False, "why": "", "brought": 700},
           {"k": "tool", "a": 11, "b": 12, "server": "search", "tool": "find", "ok": False, "ref": "", "tries": 2,
            "late": True, "why": "too slow", "brought": 0},
           {"k": "failed", "a": 12, "b": 13, "model": "opus", "backend": "cloud", "how": "refused", "why": "limit"},
           {**CALL, "a": 13, "b": 19, "sent": 13, "word": None, "tps": None, "kept": 0},
           {"k": "end", "a": 19, "b": 20, "known": True}]}
HOURS = 1_000_000_800
GOT = {"dash/engines": {"engines": [
           {"model": "opus", "backend": "cloud", "calls": 50, "asked": 1000, "kept": 400, "longest": 90000, "written": 9,
            "room": 200000, "where": "plan"},
           {"model": "gone", "backend": "", "calls": 1, "asked": 10, "kept": 0, "longest": 10, "written": 1, "room": None,
            "where": ""}]},
       "dash/engine": {"from": HOURS, "step": 60, "ended": [1, 0, 2], "cut": False, "write": [40, None, 60],
                       "read": [None] * 3, "first": [900, None, 1200], "middle": {"write": 50, "read": None, "first": 1000}},
       "dash/requests": {"ended": [{"id": "e1", "at": 920, "who": "kilo", "persona": "Implementer", "model": "opus",
                                    "ok": True, "end": "ok", "ms": 20000},
                                   {"id": "e2", "at": 800, "who": "kilo", "persona": "", "model": "opus",
                                    "ok": False, "end": "timeout", "ms": 9}]},
       "dash/journey": JOB,
       "dash/tools": {"from": HOURS, "servers": [{"name": "search", "n": 12, "bad": 1, "ms": 850,
                                                  "hours": [0] * 22 + [2, 10], "failed": [0] * 22 + [1, 0]},
                                                 {"name": "it's", "n": 1, "bad": 0, "ms": 5, "hours": [1] + [0] * 23,
                                                  "failed": [0] * 24}],
                      "more": 0, "quiet": ["idle"], "refs": {"web": {"at": 990, "who": "Implementer", "how": "find on search"}},
                      "kinds": [["web", "Web pages", 12, [0] * 23 + [12], 990], ["past", "Past work", 0, [0] * 24, None],
                                ["rules", "Learned rules", 9, [0] * 23 + [9], 990, 2],
                                ["books", "Reference books", 4, [4] + [0] * 23, 940]]},
       "dash/calls": {"from": HOURS, "n": 2, "bad": 1, "tools": [["find", 2, 1, 850]], "calls": [
           {"at": 990, "tool": "find", "ok": True, "who": "Implementer", "ms": 100, "late": False, "why": "",
            "brought": 5, "req": "e1"},
           {"at": 980, "tool": "find", "ok": False, "who": "kilo", "ms": 9, "late": True, "why": "too slow",
            "brought": 0, "req": ""}]}}


def pages(tmp_path, body, data=None, got=None):
    """`run` with the detail pages; html(view, at) is what a page's panels say."""
    return run(tmp_path, f"""
require({json.dumps(str(DEEP))});
const GOT = {json.dumps(got if got is not None else GOT)}, NAMES = {{engines: "dash/engines", engine: "dash/engine", requests: "dash/requests", journey: "dash/journey", tools: "dash/tools", calls: "dash/calls"}};
const got = Object.fromEntries(Object.entries(NAMES).filter(([k, p]) => GOT[p]).map(([k, p]) => [k, {{d: GOT[p], at: 1, err: ""}}]));
const html = (view, at) => Object.fromEntries(D.VIEWS[view].panels.map(p => [p[0], D.bodyHtml(p[0], d, D.state({{view, at: at || {{}}}}), [], got)]));
""" + body, data)


def deep_page(tmp_path, body, data=None, at=(), got=None):
    """The detail pages on an open page, with an address bar."""
    return open_page(tmp_path, f"""
require({json.dumps(str(DEEP))});
const GOT = {json.dumps(got or GOT)}, before = P.answer; let bar = {json.dumps(list(at))}, went = [];
P.answer = (p, o) => {{ const k = p.split("?")[0]; return GOT[k] ? JSON.parse(JSON.stringify(GOT[k])) : before(p, o); }};
D.unmount();
await D.mount(P.main, {{...P.opts, path: {{get: () => bar, set: (parts, step) => {{ bar = parts; went.push([parts.join("/"), step]); }}}}}}); await P.tick(200);
const ids = () => P.main.querySelectorAll(".d-pn").map(e => e.dataset.id).join(" "), asked = k => P.calls.filter(c => c[0].startsWith(k)).length;
""" + body, data)


@node
def test_each_page_opens_and_leads_back_and_the_layout_is_untouched(tmp_path):
    out = pages(tmp_path, """
const S = D.act(D.act(D.state(), "mini:usage"), "off:log"), lay = JSON.stringify(S.lay), res = [];
for (const v of ["engines", "journey", "tools"]) {
  let T = D.act(S, "page:" + v); const n = D.visible(T).length, first = D.visible(T)[0][0];
  T = D.act(T, "mini:" + first); const tray = D.trayHtml(T), left = D.visible(T).length;
  T = D.act(T, "restoreall"); const back = D.visible(T).length;
  T = D.act(D.act(T, "mini:" + first), "restore:" + first);
  // Hide controls leaves the way back; the panels of the dashboard do not answer here
  const bare = does(D.barHtml(D.act(T, "bare"), d)), odd = D.act(T, "mini:flow") === T;
  T = D.act(T, "page:");
  res.push([n, left, back, tray.includes("restore:" + first), bare, odd, T.view === "" && JSON.stringify(T.lay) === lay]);
}
out(res);""")
    for n, left, back, tray, bare, odd, same in out:
        assert left == n - 1 and back == n and tray and odd and same
        assert bare == ["bare"]


@node
def test_the_way_back_stays_when_the_page_buttons_are_switched_off(tmp_path):
    out = pages(tmp_path, """
let S = D.act(D.state(), "gone:pages"); const main = does(D.barHtml(S, d)).filter(x => x.startsWith("page:"));
S = D.act(S, "open:tools:search"); const there = does(D.barHtml(S, d)).filter(x => /^(page|edit|run)/.test(x));
out([main, there, S.at.server]);""")
    assert out == [[], ["page:"], "search"]


@node
def test_a_name_leads_to_its_page_and_an_address_to_its_thing(tmp_path):
    out = pages(tmp_path, """
const S = D.state(), t = c => D.placeOf(D.act(S, c)), u = (...p) => { const T = D.turnTo(S, p); return [T.view, T.at]; };
out([t("open:engines:a/b:4k|cloud"), t("open:journey:r:1"), t("open:tools:it's"), t("open:none:x"), t("page:none"),
  u("engines", "a|b|c"), u("journey", "r1"), u("tools"), u("no", "x"),
  [...new Set(does(D.bodyHtml("reqs", d, S) + D.bodyHtml("models", d, S) + D.bodyHtml("tools", d, S)))]]);""")
    assert out[:5] == [["engines", "a/b:4k|cloud"], ["journey", "r:1"], ["tools", "it's"], [], []]
    assert out[5] == ["engines", {"eng": ["a|b", "c"]}] and out[6][1]["req"] == "r1"
    assert out[7] == ["tools", {}] and out[8] == ["", {}]
    assert out[9] == ["open:journey:r1", "open:engines:opus|cloud", "open:engines:whole|cloud", "open:tools:search"]


@node
def test_the_engines_page_says_what_is_known_and_no_more(tmp_path):
    out = pages(tmp_path, """
const h = html("engines", {eng: ["opus", "cloud"]}), r = html("engines", {eng: ["opus", "cloud"], meas: "read"}), f = html("engines", {eng: ["opus", "cloud"], meas: "first"});
out([h["e-rooms"], h["e-line"], r["e-line"], f["e-line"]]);""")
    rooms = [re.sub(r"<[^>]*>", " ", x) for x in out[0].split("<article")[1:]]
    assert len(rooms) == 3
    assert "a subscription, cloud" in rooms[0] and "1 of 6" in rooms[0] and "90k of 200k" in rooms[0]
    assert "40%" in rooms[0] and "Implementer" in rooms[0]
    assert "no usual speed yet" in rooms[1]
    # a service that reported no memory is not called 0 %
    assert "none told" in rooms[2] and "0%" not in rooms[2] and "Nothing is running" in rooms[2]
    assert out[1].count("<u ") == 2 and "nothing measured" in out[1] and "50/s" in out[1]
    assert "does not say how fast it reads" in out[2]
    assert "1.0 s" in out[3]


@node
def test_a_journey_names_every_step_and_its_times(tmp_path):
    out = pages(tmp_path, """
const at = i => html("journey", {req: "e1", step: i - 1})["j-one"], h = html("journey", {req: "e1"});
out([h["j-list"], h["j-steps"], h["j-one"], h["j-read"], [0, 1, 2, 3, 4, 5, 6].map(at)]);""")
    say = [re.sub(r"<[^>]*>", " ", x) for x in out[4]]
    assert "Running now" in out[0] and "timed out" in out[0] and 'data-do="open:journey:e2"' in out[0]
    assert re.findall(r'data-do="step:(-?\d)"', out[1]) == ["-1", *"012345"] and 'id="d-time"' in out[1]
    assert "Learned rules added   3" in re.sub(r"\s+", " ", say[0]).replace("added 3", "added   3")
    assert out[2] == out[4][1]                                 # the first answer is chosen
    for want in ("Waited for a seat", "Reading, to the first word", "600 tokens", "40/s"):
        assert want in say[1]
    assert "Web pages" in say[2] and "did not answer in time" in say[3] and "too slow" in say[3]
    assert "A limit of the router" in say[4]
    assert "in one piece" in say[5] and "Writing" not in say[5] and "Speed" not in say[5]
    assert "600 from memory, 400 new, 200 written" in out[3] and "is not recorded" in out[3]
    assert "700 tokens" in out[3]


@node
@pytest.mark.parametrize("end, live, want", [
    ("ok", False, "done"), ("cancelled", False, "stopped by the program"), ("error", False, "failed"),
    ("", False, "its end is not recorded"), ("", True, "runs for")])
def test_how_a_journey_ended_is_said_as_it_is_known(tmp_path, end, live, want):
    out = pages(tmp_path, 'out(html("journey", {req: "e1"})["j-steps"]);',
                got={"dash/journey": {**JOB, "end": end, "live": live}})
    head = out.split("d-rows")[0]
    assert want in head and ("d-bad" in head) == (end == "error")
    assert ('id="d-time"' in head) == (not live)               # nothing to play while it runs


@node
def test_the_tools_page_has_a_button_for_every_hour(tmp_path):
    out = pages(tmp_path, """
const h = html("tools", {server: "search", hour: null}), one = html("tools", {server: "it's", hour: %d});
out([h["t-hours"], h["t-who"], h["t-refs"], one["t-hours"], one["t-who"], does(h["t-hours"])]);""" % HOURS)
    hours = [c for c in out[5] if c.startswith("hour:")]
    assert len(hours) == 48 and hours[0] == f"hour:{HOURS}|search" and hours[-1].endswith("|it's")
    assert out[0].count('tabindex="0"') == 2 and "10 calls" in out[0] and "2 calls, 1 failed" in out[0]
    assert "Not called: idle" in out[0]
    assert 'data-do="open:journey:e1"' in out[1] and "<b>kilo</b>" in out[1] and "too late" in out[1]
    assert out[2].count("Not used in the last 24 hours") == 1 and "last 1 min ago" in out[2] and "find on search" in out[2]
    assert "9 calls in 2 conversations" in out[2] and out[2].count("conversation") == 1
    assert out[3].count('aria-pressed="true"') == 1 and "hourall" in out[4]


@node
def test_a_page_without_an_answer_says_why_and_is_never_blank(tmp_path):
    out = pages(tmp_path, """
const res = {};
for (const v of ["engines", "journey", "tools"]) for (const [k, g] of [["asking", {}], ["bad", null]]) {
  const at = {eng: ["a", "b"], req: "e1", server: "search"}, names = ["engines", "engine", "requests", "journey", "tools", "calls"];
  const G = g || Object.fromEntries(names.map(n => [n, {d: null, at: 1, err: "no route"}]));
  for (const [id] of D.VIEWS[v].panels) res[k + " " + id] = D.bodyHtml(id, {...d, requests: [], models: []}, D.state({view: v, at}), [], G).replace(/<[^>]*>/g, "");
}
out(res);""", got={})
    assert all(v.strip() for v in out.values()), out
    assert "cannot show" not in "".join(out.values())
    assert "no route" in out["bad j-steps"] and "Asking" in out["asking t-hours"]


@node
def test_names_from_data_are_text_on_the_detail_pages_too(tmp_path):
    evil = '<img src=x onerror=1>"\'&'

    def spoil(v):
        if isinstance(v, dict):
            return {k: v[k] if k in ("k", "ref", "phase", "where") else spoil(v[k]) for k in v}
        return [spoil(x) for x in v] if isinstance(v, list) else evil if isinstance(v, str) and v else v
    out = pages(tmp_path, f"""
const e = {json.dumps(evil)};
out(Object.values({{...html("engines", {{eng: [e, e]}}), ...html("journey", {{req: e, step: 2}}), ...html("tools", {{server: e, hour: {HOURS}}})}}).join(""));""",
                data={**DATA, "requests": spoil(DATA["requests"]), "models": spoil(DATA["models"])}, got=spoil(GOT))
    assert "<img" not in out and "cannot show" not in out and "&lt;img" in out


@node
def test_the_fullest_window_of_a_subscription_stands_first(tmp_path):
    use = [{"name": "A", "accounts": 1, "note": "", "windows": [
        {"name": "5h", "pct": 10, "resets_at": 8300, "account": 1}, {"name": "week", "pct": None, "resets_at": None, "account": 1}]},
        {"name": "B", "accounts": 1, "note": "", "windows": [{"name": "5h", "pct": 93, "resets_at": 8300, "account": 1}]}]
    out = pages(tmp_path, 'out(D.bodyHtml("usage", d, D.state(), []));', data={**DATA, "usage": use})
    assert re.findall(r"(\d+%|–)</text>", out) == ["93%", "10%", "–"]
    assert "resets 2 h" in out and 'title="resets in' in out


# ------------------------------------------------------------------- on an open page

@node
def test_a_click_opens_the_page_asks_once_and_puts_it_in_the_address(tmp_path):
    out = deep_page(tmp_path, """
const none = asked("dash/");
await P.press("open:journey:r1"); await P.tick(100); const a = [ids(), bar.join("/"), P.focus(), asked("dash/journey")];
await P.press("page:engines"); await P.tick(100); const b = [ids(), bar.join("/"), P.text(".p-e-line")];
await P.press("page:"); await P.tick(100); const n = asked("dash/engine"); await P.tick(60000);
out([a, b, ids().split(" ").length, bar, went.map(x => x[1]), asked("dash/engine") - n, P.text(".d-say") || ""]);""")
    assert out[0] == ["j-list j-steps j-one j-read", "journey/r1", "page:journey", 1]
    assert out[1][0] == "e-rooms e-line" and out[1][1] == "engines/opus|cloud" and "50/s" in out[1][2]
    # the dashboard asks for nothing of a detail page; what was chosen by itself is no step of Back
    assert out[2] == 14 and out[3] == [] and out[4][0] is True and False in out[4] and out[5] == 0


@node
def test_the_address_opens_a_page_and_back_leads_out_of_it(tmp_path):
    out = deep_page(tmp_path, """
const a = [ids(), P.text(".p-t-who") || ""];
bar = []; P.win.fire("hashchange", {}); await P.tick(50); const b = ids().split(" ").length;
bar = ["journey", "e1"]; P.win.fire("hashchange", {}); await P.tick(50);
out([a, b, ids(), went]);""", at=["tools", "search"])
    assert out[0][0] == "t-hours t-who t-refs" and "search" in out[0][1]
    assert out[1] == 14 and out[2].startswith("j-list") and out[3] == []


@node
def test_a_journey_plays_and_the_slider_stays_the_same_one(tmp_path):
    out = deep_page(tmp_path, """
const r = P.main.querySelector("#d-time"), now = () => P.text(".j-now"), start = now();
await P.press("play"); await P.tick(3000); const mid = [now(), P.text(".j-play"), +r.value, P.main.querySelectorAll(".d-step").filter(e => e.classList.contains("on")).length];
await P.tick(12000); const end = [now(), P.text(".j-play")];
r.value = "250"; r.fire("input"); const at = now(), same = P.main.querySelector("#d-time") === r;
await P.press("step:1"); await P.tick(100);
out([start, mid, end, at, now(), same, P.text(".p-j-one").includes("search"), P.focus(), asked("dash/journey")]);""",
                    at=["journey", "e1"])
    assert out[0] == "20 s" and "of 20 s" in out[1][0] and out[1][1] == "Pause" and 100 < out[1][2] < 600
    assert out[1][3] == 1 and out[2] == ["20 s", "Play"]
    assert out[3] == out[4] == "5.0 s of 20 s" and out[5] and out[6] and out[7] == "step:1"
    assert out[8] == 1                                         # what is over is asked for once


@node
def test_the_hours_are_walked_with_the_arrow_keys_and_keep_the_focus(tmp_path):
    out = deep_page(tmp_path, f"""
const b = P.btn("hour:{HOURS + 22 * 3600}|search"); b.focus(); b.click(); await P.tick(12000);
const a = [P.focus(), asked("dash/calls?server=search&hour=")];
const at = () => document.activeElement;
at().fire("keydown", {{key: "ArrowRight"}}); const c = P.focus(); at().fire("keydown", {{key: "ArrowRight"}}); const e = P.focus();
P.btn("hour:{HOURS + 22 * 3600}|search").click(); await P.tick(100);
out([a, c, e, P.text(".p-t-who").includes("the last 24 hours")]);""", at=["tools", "search"])
    assert out[0][0] == f"hour:{HOURS + 22 * 3600}|search" and out[0][1] >= 1
    assert out[1] == out[2] == f"hour:{HOURS + 23 * 3600}|search" and out[3]


@node
def test_a_request_that_is_gone_is_said_and_asked_for_rarely(tmp_path):
    out = deep_page(tmp_path, """
const was = P.answer; P.answer = (p, o) => { if (p.startsWith("dash/journey?id=x")) { const e = new Error("no record of it (HTTP 404)"); e.status = 404; throw e; } return was(p, o); };
bar = ["journey", "x"]; P.win.fire("hashchange", {}); await P.tick(100); const n = asked("dash/journey?id=x"); await P.tick(10000);
out([P.text(".p-j-steps"), n, asked("dash/journey?id=x")]);""", at=["journey", "e1"])
    assert "no record of it" in out[0] and "404" not in out[0] and out[1] == out[2] == 1


@node
def test_the_chosen_step_stays_when_the_request_ends(tmp_path):
    out = deep_page(tmp_path, """
const J = GOT["dash/journey"], steps = J.steps; J.live = true; J.steps = steps.slice(1, 5);
bar = ["journey", "e9"]; P.win.fire("hashchange", {}); await P.tick(100);
await P.press("step:1"); await P.tick(100); const a = P.text(".p-j-one");
J.live = false; J.steps = steps; await P.tick(3000); out([a, P.text(".p-j-one")]);""")
    assert "find" in out[0] and out[0] == out[1]


@node
def test_play_ends_with_the_page_and_the_h_key_works_on_it(tmp_path):
    out = deep_page(tmp_path, """
await P.press("play"); await P.tick(1000); await P.press("page:engines"); await P.press("page:journey"); await P.tick(300);
const a = P.text(".j-play"), t = P.text(".j-now"); await P.tick(2000); const same = P.text(".j-now") === t;
P.key("h"); await P.tick(100); const bare = !!P.btn("bare"), mini = !!P.btn("mini:j-one");
P.key("h"); await P.tick(100); out([a, same, bare, mini, !!P.btn("mini:j-one")]);""", at=["journey", "e1"])
    assert out == ["Play", True, True, False, True]


@node
def test_a_try_is_named_as_it_ended(tmp_path):
    steps = [{"k": "failed", "a": i, "b": i + 1, "model": "opus", "backend": "cloud", "how": how, "why": ""}
             for i, how in enumerate(("refused", "queued", "stopped", "unreached", "failed"))]
    out = pages(tmp_path, 'out([html("journey", {req: "e1"})["j-steps"], html("journey", {req: "e1", step: 5})["j-one"]]);',
                got={"dash/journey": {**JOB, "steps": [*steps, {"k": "end", "a": 5, "b": 9, "known": False}]}})
    assert re.findall(r"opus: ([a-z ]+)<", out[0]) == ["refused", "not started", "stopped", "not reached", "failed"]
    assert "Not recorded" in out[1] and "not written down" in out[1] and "checks" not in out[1]


def test_the_detail_pages_use_the_colours_of_the_style_only():
    """So they are in every style as the dashboard is: no colour of their own, and none that is not set."""
    css = (STATIC / "dash.css").read_text(encoding="utf-8")
    top, own = css.split("/* the detail pages (dash_deep.js) */")
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b|rgba?\(", own)
    used = set(re.findall(r"var\((--[\w-]+)", own)) - {"--cut", "--at", "--k"}
    set_ = set(re.findall(r"(--[\w-]+):", top + (STATIC / "forge.css").read_text(encoding="utf-8")))
    assert used and used <= set_
    assert not re.search(r"#[0-9a-fA-F]{6}\b|rgba?\(", DEEP.read_text(encoding="utf-8"))


@node
def test_the_address_bar_of_the_routers_page(tmp_path):
    """The page's own few lines: what an address opens, what it keeps, what a click in the menu does."""
    page = (STATIC / "index.html").read_text(encoding="utf-8")
    get = lambda rx: re.search(rx, page, re.S | re.M)[0]        # noqa: E731
    code = "\n".join([get(r"^const _hashTab = .*?$"), get(r"^const dashPath = \{.*?^\};"), get(r"^function goTab.*?$")])
    out = run(tmp_path, """
const TABS = {Overview: 1, Dashboard: 1, "Tools & MCP": 1}, location = {hash: ""}, did = [];
const history = {pushState: (a, b, u) => { did.push("push"); location.hash = u; }, replaceState: (a, b, u) => { did.push("replace"); location.hash = u; }};
let current = "Dashboard", drawn = 0; const render = () => { drawn++; };
""" + code + """
const at = h => { location.hash = h; return [_hashTab(), dashPath.get()]; };
const a = [at("#Overview"), at("#Tools%20%26%20MCP"), at("#Dashboard"), at("#Dashboard/journey/a%2Fb%7Cc"), at("#Dashboard/tools/%E0%A4%A"), at("#Nothing/x"), at("#Overview/x")];
dashPath.set(["engines", "a/b|c d"], true); const b = [location.hash, dashPath.get()]; dashPath.set([], false);
const c = location.hash; dashPath.set(["tools"], true); goTab("Dashboard"); const e = [location.hash, current, drawn]; goTab("Overview");
out([a, b, c, e, current, did]);""")
    assert out[0] == [["Overview", []], ["Tools & MCP", []], ["Dashboard", []], ["Dashboard", ["journey", "a/b|c"]],
                      ["Dashboard", []], ["", []], ["Overview", []]]
    assert out[1] == ["#Dashboard/engines/a%2Fb%7Cc%20d", ["engines", "a/b|c d"]] and out[2] == "#Dashboard"
    assert out[3] == ["#Dashboard", "Dashboard", 1] and out[4] == "Overview"
    assert out[5] == ["push", "replace", "push", "replace"]


# ------------------------------------------------------------------- the workstation's watch

@pytest.mark.parametrize("scopes, extra, gets", [
    (["operator"], {}, True), (["inference", "orchestration"], {}, True), (["admin"], {}, True),
    (["telemetry"], {}, False), (["inference", "orchestration"], {"slots": ["slot-1"]}, False),
    (["orchestration"], {"note": "Windows slot lanes key"}, False)],
    ids=["client", "coordinator", "admin", "telemetry", "slot", "lanes"])
def test_only_a_key_that_may_be_the_client_gets_the_watch_place(client, monkeypatch, scopes, extra, gets):
    from foundry_router.client_keys import hash_key
    from foundry_router.control_center import CONTRACT
    from foundry_router.ui import alerts_routes as R
    key, svc = "fnd_some_key_1234567", client.app.state.services
    svc.config_store.save(lambda raw: raw.update(clients=[
        {"name": "k", "key_hash": hash_key(key), "scopes": scopes, **extra}]))
    asked = []
    monkeypatch.setattr(R, "client_place", lambda s, w: asked.append(w) or {"same": True})
    who = svc.config_store.config.clients[0]
    assert R.may_have_place(svc, {"client_id": who.name, "scopes": scopes}) is gets
    r = client.post("/v1/foundry/telemetry/heartbeat", headers={"Authorization": "Bearer " + key}, json={
        "contract": CONTRACT, "source": {"id": "client:pc", "kind": "client"}, "router_watch": {"on": True}})
    if "lanes" in str(extra):
        return                                                  # refused at the door already
    assert r.status_code == 200, r.text
    assert (("alert_place" in r.json()), len(asked)) == (gets, int(gets))
