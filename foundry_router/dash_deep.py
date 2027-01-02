"""The dashboard's detail pages (v0.181.408, docs/DASHBOARD.md): what one model did, one request from
start to end, and who called which tool.

All of it is read only and read when somebody has the page open: each answer is one or two bounded
reads on a worker thread and the second database connection. What a page shows of this moment comes
from the dashboard's own answer (dash.py). No prompt, no answer text and no tool arguments are in
here; the error of a call that failed is, shortened, and may quote what was asked for."""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from .dash import (DAY, REFS, ROUTER, _dump, _epoch, _median, _ms, _s, caller_node, dash_of,
                   ref_of)

MAX_ENGINES = 60
MAX_SAMPLES = 4000              # finished answers read for one chart
MAX_LIST = 40                   # requests to choose from
MAX_STEPS = 1000                # of one request
MAX_LIVE = 200                  # ... of one that still runs
MAX_SERVERS = 200
MAX_CALLS = 200                 # of one tool server, newest first
SPANS = {30: 60, 1440: 1800}    # minutes of a chart -> seconds of one point
LOST_SECONDS = 180              # nothing of a request runs for so long: it will not end any more
# what the pool writes when a call was given up from outside (pool/internal.py)
STOPPED = ("stream did not complete", "call did not complete")
SLACK = 2.0                     # seconds two clocks of one request may differ


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


def _failed(outcome: Any) -> bool:
    return outcome in ("error", "timeout")


# ---------------------------------------------------------------------------- the models

def _where(config) -> str:
    """Where a service's models run: "plan" (a subscription), "own" (a machine on this network),
    "paid" (billed by use) or "" when its settings do not say."""
    from .usage import _LOCAL_FLAVORS, _on_the_lan
    if getattr(config, "is_subscription", False):
        return "plan"
    if getattr(config, "type", "") == "ollama" or \
            getattr(config, "effective_flavor", None) in _LOCAL_FLAVORS:
        return "own"
    url = getattr(config, "url", "")
    return "" if not url else "own" if _on_the_lan(url) else "paid"


def engines(db, configs: dict, now: float) -> list:
    """Every model of the last 24 hours with the size of its prompts and how much of them the
    service had kept from before."""
    rows = db.query(
        "SELECT model, backend, COUNT(*) AS n, SUM(prompt_tokens) AS p, SUM(cached_tokens) AS c, "
        "MAX(prompt_tokens) AS top, SUM(completion_tokens) AS w FROM perf_samples WHERE ts >= ? "
        "GROUP BY +model, backend ORDER BY n DESC LIMIT ?", (_iso(now - DAY), MAX_ENGINES))
    room = {r["id"]: r["context_length"] for r in db.query("SELECT id, context_length FROM models")}
    out = []
    for r in rows:
        c = configs.get(r["backend"])
        out.append({"model": _s(r["model"]), "backend": _s(r["backend"]), "calls": r["n"],
                    "asked": r["p"] or 0, "kept": r["c"] or 0, "longest": r["top"] or None,
                    "written": r["w"] or 0, "room": room.get(r["model"]) or None,
                    "where": _where(c) if c is not None else ""})
    return out


def engine(db, model: str, backend: str, minutes: int, now: float) -> dict:
    """One model over the last 30 minutes or 24 hours: a point is the middle one of the answers
    that ended in it. None where nothing ended or nothing was measured."""
    from .perf_history import MAX_ESTIMATED_DECODE_TPS
    step = SPANS[minutes]
    count = minutes * 60 // step
    first = (int(now // step) - count + 1) * step
    vals: dict = {k: [[] for _ in range(count)] for k in ("write", "read", "first")}
    ended = [0] * count
    rows = db.query(
        "SELECT ts, decode_tps, prefill_tps, ttft_ms, timing_src FROM perf_samples "
        "WHERE model=? AND ts >= ? AND COALESCE(backend, '')=? ORDER BY ts DESC LIMIT ?",
        (model, _iso(first), backend, MAX_SAMPLES))
    for r in rows:
        i = int((_epoch(r["ts"]) - first) // step)
        if not 0 <= i < count:
            continue
        ended[i] += 1
        v = r["decode_tps"]
        if v and r["timing_src"] != "burst" and \
                (r["timing_src"] == "server" or v <= MAX_ESTIMATED_DECODE_TPS):
            vals["write"][i].append(v)
        if r["prefill_tps"]:
            vals["read"][i].append(r["prefill_tps"])
        if r["ttft_ms"]:
            vals["first"][i].append(r["ttft_ms"])

    def line(k):
        return [None if not v else round(_median(v), 1) for v in vals[k]]
    return {"from": first, "step": step, "ended": ended, "cut": len(rows) >= MAX_SAMPLES,
            "write": line("write"), "read": line("read"), "first": line("first"),
            "middle": {k: _round(_median([x for v in vals[k] for x in v])) for k in vals}}


def _round(v: Optional[float]) -> Optional[float]:
    return None if v is None else round(v, 1)


# ---------------------------------------------------------------------------- one request

def _who(r: dict) -> str:
    from .observability import client_label
    return client_label(r["client_id"], r["client_addr"]) if r["client_id"] or r["client_addr"] \
        else ROUTER


def ended(db) -> list:
    """The requests that ended last, to choose one from."""
    rows = db.query(
        "SELECT ts, request_id, client_id, client_addr, persona, client_model, served_model, "
        "outcome, status, duration_ms FROM request_log ORDER BY id DESC LIMIT ?", (MAX_LIST * 2,))
    out, seen = [], set()
    for r in rows:
        if not r["request_id"] or r["request_id"] in seen:
            continue                # a call of the router's own work has no request to look at
        seen.add(r["request_id"])
        out.append({"id": _s(r["request_id"], 100), "at": round(_epoch(r["ts"])), "who": _s(_who(r)),
                    "persona": _s(r["persona"]), "model": _s(r["served_model"] or r["client_model"]),
                    "ok": not _failed(r["outcome"] or r["status"]),
                    "end": _s(r["outcome"] or r["status"] or "", 20), "ms": r["duration_ms"]})
    return out[:MAX_LIST]


def _call_step(r: dict) -> dict:
    """One finished answer of a model. Its own clock times where they were taken, else worked back
    from its end."""
    end = _epoch(r["ts"])
    wall = (r["wall_ms"] or 0) / 1000
    sent = _epoch(r["sent_at"]) if r["sent_at"] else end - wall
    if wall and sent + wall <= end + SLACK:
        end = sent + wall           # the row is written a moment after the last word
    end = max(end, sent)
    word = _epoch(r["first_token_at"]) if r["first_token_at"] else \
        sent + r["ttft_ms"] / 1000 if r["ttft_ms"] else None
    if word is not None and not sent - SLACK <= word <= end + SLACK:
        word = None
    word = None if word is None else min(max(word, sent), end)
    loaded = sent + r["load_ms"] / 1000 if r["load_ms"] and r["load_ms"] >= 50 else None
    return {"k": "call", "a": sent - (r["queue_ms"] or 0) / 1000, "b": end, "sent": sent,
            "loaded": None if loaded is None else min(loaded, end if word is None else word),
            "word": word,
            "model": _s(r["model"]), "backend": _s(r["backend"]), "prompt": r["prompt_tokens"],
            "kept": r["cached_tokens"] or 0, "written": r["completion_tokens"],
            "thought": r["reasoning_tokens"] or 0,
            "tps": None if r["timing_src"] == "burst" else r["decode_tps"],
            "counted": r["timing_src"] == "server", "finish": _s(r["finish_reason"], 30)}


def _why_not(r: dict) -> str:
    """How a try that brought no whole answer ended: "refused" by a limit, "queued" (stopped before
    it had a seat), "stopped" halfway, "unreached" or "failed"."""
    if r["status"] == "denied":
        return "refused"
    if r["status"] == "released":
        return "queued" if r["detail"] == "cancelled while queued" else "unreached"
    return "stopped" if r["detail"] in STOPPED else "failed"


def journey(db, rid: str, live: dict, tools_now: list, now: float) -> Optional[dict]:
    """One request as steps on one clock, in seconds from its start. None when nothing is known of
    it. A program's own tool calls are not in it: the router does not see which chat they are for."""
    req = db.query_one("SELECT * FROM request_log WHERE request_id=? ORDER BY id DESC LIMIT 1",
                       (rid,))
    running = [c for c in live["calls"] if c.get("request_id") == rid]
    helping = [b for b in live["brain"] if b.get("request_id") == rid]
    using = [t for t in tools_now if t.get("request_id") == rid]
    # of one that runs the newest steps, and few of them: they are read again every second
    runs = bool(running or helping or using)
    way, most = ("DESC", MAX_LIVE) if runs else ("ASC", MAX_STEPS)
    samples = db.query(
        "SELECT ts, model, backend, prompt_tokens, completion_tokens, cached_tokens, "
        "reasoning_tokens, ttft_ms, wall_ms, load_ms, queue_ms, decode_tps, timing_src, "
        "finish_reason, arrived_at, sent_at, first_token_at FROM perf_samples WHERE request_id=? "
        f"ORDER BY id {way} LIMIT ?", (rid, most))
    left_out, began = 0, []
    if len(samples) == most:
        left_out = db.query_one("SELECT COUNT(*) AS n FROM perf_samples WHERE request_id=?", (rid,))["n"] - most
    if left_out and runs:
        first = db.query_one("SELECT ts, wall_ms, arrived_at FROM perf_samples WHERE request_id=? ORDER BY id LIMIT 1", (rid,))
        began = [_epoch(first["arrived_at"]) if first["arrived_at"] else _epoch(first["ts"]) - (first["wall_ms"] or 0) / 1000]
    denied = db.query(
        "SELECT ts, settled_ts, backend, model, status, detail FROM usage_events WHERE "
        "request_id=? AND status IN ('error', 'denied', 'released') ORDER BY id LIMIT 40", (rid,))
    if req is None and not samples and not running and not denied and not helping and not using:
        return None
    steps = [_call_step(r) for r in samples]
    for r in denied:
        steps.append({"k": "failed", "a": r["ts"], "b": r["settled_ts"] or r["ts"],
                      "model": _s(r["model"]), "backend": _s(r["backend"]),
                      "how": _why_not(r), "why": _s(r["detail"], 160)})
    for r in db.query("SELECT ts, purpose, model, latency_ms, prompt_tokens, completion_tokens, "
                      "outcome FROM brain_calls WHERE request_id=? ORDER BY id LIMIT 60", (rid,)):
        end = _epoch(r["ts"])
        steps.append({"k": "helper", "a": end - (r["latency_ms"] or 0) / 1000, "b": end,
                      "model": _s(r["model"]), "purpose": _s(r["purpose"], 40),
                      "prompt": r["prompt_tokens"], "written": r["completion_tokens"],
                      "ok": (r["outcome"] or "ok") == "ok"})
    done = req is not None and not running
    begin = [s["a"] for s in steps] + [now - c["seconds"] for c in (*running, *helping, *using)] + \
        [_epoch(r["arrived_at"]) for r in samples if r["arrived_at"]] + began
    if req is not None:
        end = _epoch(req["ts"])
        begin.append(end - (req["duration_ms"] or 0) / 1000)
    else:
        end = now
    start = min(begin)
    # by time first: the log of the tool calls has no index on the request
    span = (_iso(start - SLACK), _iso((end if done else now) + SLACK), rid)
    tools = db.query("SELECT ts, server, tool, ok, duration_ms, attempts, timed_out, error, "
                     "result_tokens FROM mcp_call_log WHERE ts >= ? AND ts <= ? AND request_id=? "
                     f"ORDER BY id {way} LIMIT ?", (*span, most))
    if len(tools) == most:
        left_out += db.query_one("SELECT COUNT(*) AS n FROM mcp_call_log WHERE ts >= ? AND ts <= ? AND request_id=?",
                                 span)["n"] - most
    for r in tools:
        t = _epoch(r["ts"])
        steps.append({"k": "tool", "a": t - (r["duration_ms"] or 0) / 1000, "b": t,
                      "server": _s(r["server"], 60), "tool": _s(r["tool"], 60), "ok": bool(r["ok"]),
                      "ref": ref_of(r["server"] or "", r["tool"] or "") if r["ok"] else "",
                      "tries": r["attempts"], "late": bool(r["timed_out"]),
                      "why": _s(r["error"], 160), "brought": r["result_tokens"] or 0})
    for c in running:
        p = c.get("progress") or {}
        pre = p.get("prefill") if isinstance(p.get("prefill"), dict) else {}
        q = p.get("queued") if isinstance(p.get("queued"), dict) else {}
        steps.append({"k": "call", "a": now - c["seconds"], "b": now, "live": True,
                      "model": _s(c.get("model")), "backend": _s(c.get("backend")),
                      "phase": c.get("phase"), "written": c.get("written"), "tps": c.get("tps"),
                      "read": pre.get("processed"), "to_read": pre.get("total"),
                      "ahead": q.get("ahead")})
    for b in helping:
        steps.append({"k": "helper", "a": now - b["seconds"], "b": now, "live": True,
                      "model": _s(b.get("model")), "purpose": _s(b.get("purpose"), 40)})
    for t in using:
        steps.append({"k": "tool", "a": now - t["seconds"], "b": now, "live": True,
                      "server": _s(t["server"], 60), "tool": _s(t["tool"], 60)})
    steps.sort(key=lambda s: (s["a"], s["b"]))
    notes = _notes(req)
    known = bool(steps)
    if runs and len(steps) > most:
        left_out, steps = left_out + len(steps) - most, steps[-most:]
    # (its preparation is long over when its first steps are not in here)
    if not (runs and left_out) and (steps and steps[0]["a"] - start >= .001 or notes["rules"] or notes["past"]):
        steps.insert(0, {"k": "prep", "a": start, "b": max(start, steps[0]["a"]) if steps else start,
                         **notes})
    last = max([s["b"] for s in steps] or [start])
    # no line at its end and nothing of it runs: the router was stopped in the middle of it
    lost = not done and not (running or helping or using) and now - last > LOST_SECONDS
    end = max(end, last) if done else last if lost else now
    if done and end - last >= .05:
        steps.append({"k": "end", "a": last, "b": end, "known": known})
    if not runs:
        left_out, steps = left_out + max(0, len(steps) - most), steps[:most]
    for s in steps:
        for k in ("a", "b", "sent", "loaded", "word"):
            if s.get(k) is not None:
                s[k] = round(min(max(s[k] - start, 0), end - start), 3)
    one = running[0] if running else {}
    first = samples[0] if samples else {}
    return {"id": _s(rid, 100), "at": round(start, 1), "s": round(end - start, 3), "live": not done and not lost,
            "who": _s(_who(req) if req else one.get("client_label") or ""),
            "persona": _s((req or {}).get("persona") or one.get("persona")),
            "model": _s((req or {}).get("served_model") or one.get("model") or first.get("model")),
            "end": _s((req or {}).get("outcome") or (req or {}).get("status") or "", 20),
            "why": _s((req or {}).get("error"), 200),
            "more": 0 if runs else left_out, "before": left_out if runs else 0, "steps": steps}


def _notes(req: Optional[dict]) -> dict:
    """How many learned rules and pieces of past work the router put before the question."""
    rules = past = 0
    try:
        notes = json.loads((req or {}).get("guardrail_events") or "[]")
    except ValueError:
        notes = []
    for n in notes if isinstance(notes, list) else []:
        m = re.match(r"lessons: (\d+) approved", n) if isinstance(n, str) else None
        if m:
            rules = max(rules, int(m.group(1)))
        elif isinstance(n, str) and n.startswith("recall: "):
            past = max(past, n.count("%"))            # one for each piece
    return {"rules": rules, "past": past}


# ---------------------------------------------------------------------------- the tools

def tools(db, names: list, now: float) -> dict:
    """Every tool server by the hours of the clock, and who used each kind of reference data last."""
    first = (int(now // 3600) - 23) * 3600
    rows = db.query(
        "SELECT server, substr(ts, 1, 13) AS h, COUNT(*) AS n, SUM(CASE WHEN ok THEN 0 ELSE 1 END) "
        "AS bad, SUM(duration_ms) AS ms FROM mcp_call_log WHERE ts >= ? GROUP BY +server, h",
        (_iso(first),))
    by: dict = defaultdict(lambda: {"n": 0, "bad": 0, "ms": 0, "hours": [0] * 24,
                                    "failed": [0] * 24})
    for r in rows:
        i = int((_epoch(r["h"] + ":00:00+00:00") - first) // 3600)
        if not 0 <= i < 24:
            continue
        s = by[r["server"] or "?"]
        s["n"] += r["n"]
        s["bad"] += r["bad"] or 0
        s["ms"] += r["ms"] or 0
        s["hours"][i] += r["n"]
        s["failed"][i] += r["bad"] or 0
    out = [{"name": _s(k, 60), "n": v["n"], "bad": v["bad"], "ms": _ms(v["ms"] / v["n"]),
            "hours": v["hours"], "failed": v["failed"]}
           for k, v in sorted(by.items(), key=lambda x: (-x[1]["n"], x[0]))]
    quiet = sorted(set(names) - set(by))
    return {"from": first, "servers": out[:MAX_SERVERS], "more": max(0, len(out) - MAX_SERVERS),
            "quiet": [_s(n, 60) for n in quiet[:MAX_SERVERS]], "refs": _last_used(db, now)}


def _last_used(db, now: float) -> dict:
    """{kind: {at, who, how}} of the newest use of each kind of reference data."""
    out: dict = {}
    since = _iso(now - DAY)
    for r in db.query("SELECT ts, source, caller, client, server, tool FROM mcp_call_log WHERE "
                      "ts >= ? AND ok=1 ORDER BY ts DESC LIMIT 2000", (since,)):
        k = ref_of(r["server"] or "", r["tool"] or "")
        if k and k not in out:
            out[k] = {"at": round(_epoch(r["ts"])),
                      "who": _s(caller_node(r["source"] or "", r["caller"] or "",
                                            r["client"] or "")[1]),
                      "how": _s(f"{r['tool']} on {r['server']}", 100)}
    for k, like, one, many in (
            ("rules", "%lessons: % approved%", "learned rule", "learned rules"),
            ("past", '%"recall: %', "piece of past work", "pieces of past work")):
        r = db.query_one("SELECT ts, persona, guardrail_events FROM request_log WHERE ts >= ? AND "
                         "guardrail_events LIKE ? ORDER BY ts DESC LIMIT 1", (since, like))
        n = _notes(r)[k] if r else 0
        if n:
            out[k] = {"at": round(_epoch(r["ts"])), "who": _s(r["persona"] or ROUTER),
                      "how": f"{n} {one if n == 1 else many} added to the question"}
    return out


def calls(db, server: str, hour: Optional[int], now: float, running: set = frozenset()) -> dict:
    """What one tool server was asked: by tool, and the newest calls one by one."""
    a = hour if hour is not None else (int(now // 3600) - 23) * 3600
    args = (server, _iso(a), _iso(a + 3600 if hour is not None else now + 60))
    where = "FROM mcp_call_log WHERE server=? AND ts >= ? AND ts < ?"
    sums = db.query("SELECT tool, COUNT(*) AS n, SUM(CASE WHEN ok THEN 0 ELSE 1 END) AS bad, "
                    f"AVG(duration_ms) AS ms {where} GROUP BY tool ORDER BY n DESC LIMIT 200", args)
    rows = db.query("SELECT ts, source, caller, client, tool, ok, duration_ms, timed_out, error, "
                    f"result_tokens, request_id {where} ORDER BY ts DESC LIMIT ?",
                    (*args, MAX_CALLS))
    ids = sorted({r["request_id"] for r in rows if r["request_id"]})
    known = {r["request_id"] for r in db.query(
        "SELECT DISTINCT request_id FROM request_log WHERE request_id IN "
        f"({','.join('?' * len(ids))})", ids)} | set(running) if ids else set()
    return {"from": a, "n": sum(r["n"] for r in sums), "bad": sum(r["bad"] or 0 for r in sums),
            "tools": [[_s(r["tool"], 60), r["n"], r["bad"] or 0, _ms(r["ms"])] for r in sums],
            "calls": [{"at": round(_epoch(r["ts"])), "tool": _s(r["tool"], 60), "ok": bool(r["ok"]),
                       "who": _s(caller_node(r["source"] or "", r["caller"] or "",
                                             r["client"] or "")[1]),
                       "ms": r["duration_ms"], "late": bool(r["timed_out"]),
                       "why": _s(r["error"], 160), "brought": r["result_tokens"] or 0,
                       # only what the router ran for a request leads to one
                       "req": _s(r["request_id"], 100) if r["request_id"] in known else ""}
                      for r in rows]}


# ---------------------------------------------------------------------------- the addresses

router = APIRouter()


def _answer(out: Any) -> Response:
    return Response(_dump(out), media_type="application/json", headers={"Cache-Control": "no-store"})


def _no(text: str, status: int) -> JSONResponse:
    return JSONResponse({"error": text}, status_code=status)


@router.get("/admin/api/dash/engines")
async def dash_engines(request: Request):
    svc = request.app.state.services
    configs = {n: s.config for n, s in list((getattr(svc.pool, "backends", None) or {}).items())}
    return _answer({"engines": await asyncio.to_thread(engines, svc.db.reader(), configs,
                                                       time.time())})


@router.get("/admin/api/dash/engine")
async def dash_engine(request: Request, model: str = "", backend: str = "", minutes: int = 30):
    if minutes not in SPANS:
        return _no("minutes is 30 or 1440", 400)
    svc = request.app.state.services
    return _answer(await asyncio.to_thread(engine, svc.db.reader(), model, backend, minutes,
                                           time.time()))


@router.get("/admin/api/dash/requests")
async def dash_requests(request: Request):
    svc = request.app.state.services
    return _answer({"ended": await asyncio.to_thread(ended, svc.db.reader())})


@router.get("/admin/api/dash/journey")
async def dash_journey(request: Request, id: str = ""):
    from . import observability
    from .client_auth import held_to
    from .project_limits import own_request
    svc = request.app.state.services
    if (only := held_to()) and not await asyncio.to_thread(own_request, svc.db.reader(), id[:200], only):
        return _no("The router has no record of this request among the projects of your key.", 404)
    live = observability.live(svc)
    try:
        now_used = svc.mcp.active_calls()
    except Exception:                                             # noqa: BLE001
        now_used = []
    out = await asyncio.to_thread(journey, svc.db.reader(), id, live, now_used, time.time()) \
        if 0 < len(id) <= 200 else None
    if out is None:
        return _no("The router has no record of this request: it is not running, and its lines "
                   "were cleared or never written.", 404)
    return _answer(out)


@router.get("/admin/api/dash/tools")
async def dash_tools(request: Request):
    svc = request.app.state.services
    names = list(getattr(svc.mcp, "servers", None) or {})
    out = await asyncio.to_thread(tools, svc.db.reader(), names, time.time())
    day = dash_of(svc).sources["day"].data
    out["kinds"] = [[k, v, None if day is None else day["refs"].get(k, 0),
                     [] if day is None else day["ref_hours"][k],
                     None if day is None else round(day["seen"].get(("ref", k), 0)) or None,
                     None if day is None else day["talks"].get(k)]
                    for k, v in REFS.items()]
    return _answer(out)


@router.get("/admin/api/dash/calls")
async def dash_calls(request: Request, server: str = "", hour: Optional[int] = None):
    if hour is not None and not 0 <= hour <= 32503680000:
        return _no("hour is the start of an hour, in seconds", 400)
    from . import observability
    svc = request.app.state.services
    running = {c.get("request_id") for c in observability.live(svc)["calls"]}
    return _answer(await asyncio.to_thread(calls, svc.db.reader(), server, hour, time.time(),
                                           running))
