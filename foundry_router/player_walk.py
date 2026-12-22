"""The player walk's step list and what each walk saw (v0.181.373).

A walk is a new player's first visit, played by a model in Studio: one row per step, with what
the player must see. The list lives here and nowhere else: a building session that could read it
would build for the list, not for the player. So

- a signed-in admin or the project's owner reads and edits it (Automation -> Player walk); an
  operator key that belongs to no user does not;
- the project's coordinator fetches it for one walk with its orchestration key, keeps it in
  memory and writes no text of it into its store, its log or a prompt of a building session;
- it is on no admin API, so the operator chat's admin calls do not show it;
- the walk's own model calls hold its text: the router archives them, and gives them to no search,
  prompt, training set, page or key (client_auth.private).

What is not hidden: a program that runs as the same system user as the coordinator, on the same
machine, could take that key.

A row counts as working only when the player and a second reader, who is not told what the
player said, both saw it work. The router keeps the pictures of the last SHOT_RUNS walks.
"""

from __future__ import annotations

import base64
import binascii
import functools
import hashlib
import json
import time
import uuid

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from . import client_auth
from .automation_store import StoreError
from .control_api import ControlError, _body, _err as _cerr, _op

router = APIRouter()
C = "/control/api/player-walk"
W = "/v1/foundry/control/walk"

DDL = (
    """CREATE TABLE IF NOT EXISTS walk_rows (
      project TEXT, id TEXT, ord REAL, text TEXT, expect TEXT, device TEXT, severity TEXT,
      source TEXT, state TEXT, sprint TEXT, created_ts REAL, created_by TEXT,
      status TEXT, finding TEXT, status_run TEXT, status_ts REAL, PRIMARY KEY (project, id))""",
    """CREATE TABLE IF NOT EXISTS walk_runs (
      project TEXT, run_id TEXT, head TEXT, reason TEXT, started REAL, ended REAL, state TEXT,
      note TEXT, counts TEXT, PRIMARY KEY (project, run_id))""",
    """CREATE TABLE IF NOT EXISTS walk_shots (
      project TEXT, run_id TEXT, row_id TEXT, mime TEXT, blob BLOB,
      PRIMARY KEY (project, run_id, row_id))""",
)
DEVICES = ("desktop", "phone", "both")
SEVERITIES = ("critical", "high", "medium", "low")
STATES = ("active", "proposed", "off")
STATUSES = ("new", "ok", "broken", "unseen")     # unseen: the walk did not get there
HIGH = ("critical", "high")
MAX_ROWS = 200
MAX_TEXT = 500
MAX_FINDING = 1000
MAX_SHOT = 900_000
SHOT_RUNS = 3
RUN_MAX_S = 6 * 3600
SHOT_MIME = {b"\xff\xd8\xff": "image/jpeg", b"\x89PNG": "image/png"}
# what every new game starts with: true of any game, so it gives nothing away
STARTER = (
    ("Join the game and wait 20 seconds without touching anything.",
     "The world has loaded, the player stands in it, and nothing on screen is broken, empty or "
     "off the edge.", "both", "critical"),
    ("Look at the first screen as someone who has never seen this game.",
     "Within a few seconds it is clear what to do first and which button or place to go to.",
     "both", "high"),
    ("Walk around with the movement controls and turn the camera.",
     "The player moves and the camera turns; the player does not get stuck or fall out of the "
     "world.", "both", "critical"),
    ("Open every button and menu on the main screen, one after the other, and close it again.",
     "Each opens, shows real content, can be closed, and none covers another.", "both", "high"),
    ("Do the first thing the game asks of a new player.",
     "It can be done with what the screen shows, and the game answers with something the player "
     "notices.", "desktop", "high"),
)


def _db(request: Request):
    svc = request.app.state.services
    if not getattr(svc, "_walk_ddl", False):
        for q in DDL:
            svc.db.execute(q)
        svc._walk_ddl = True
    return svc.db


def _guard(fn):
    @functools.wraps(fn)
    async def wrap(*a, **k):
        try:
            return await fn(*a, **k)
        except ControlError as e:
            return _cerr(e)
        except StoreError as e:
            return JSONResponse({"error": str(e), "code": e.code}, status_code=e.status)
    return wrap


def _reader(request: Request, project: str, mutate: bool = False) -> tuple[dict, str]:
    """The session of an admin or of the project's owner, and the project. Reading is as
    limited as writing. A user is a person who signed in: every workstation holds a key of its
    user's, and what builds the game there must not read the list with it."""
    from .owner_settings import _full, _project
    s = _op(request, mutate=mutate)
    if not (_full(s) or (s.get("role") == "user" and s.get("user_session"))):
        raise ControlError("the walk's steps are for an admin or the project's owner",
                           "admin_only", 403)
    return s, _project(request, s, project)


def _word(v, allowed: tuple, default: str) -> str:
    v = str(v or default).strip().lower()
    if v not in allowed:
        raise ControlError(f"{v!r} is not one of {', '.join(allowed)}")
    return v


def _text(v, n: int, what: str, need: bool = True) -> str:
    v = " ".join(str(v or "").split())
    if need and not v:
        raise ControlError(f"{what} is empty")
    if len(v) > n:
        raise ControlError(f"{what} is longer than {n} characters")
    return v


def _mark(r: dict) -> str:
    """The step as it was handed out: a result of another wording is not this step's."""
    return hashlib.sha256(json.dumps([r["text"], r["expect"], r["device"]]).encode()).hexdigest()[:16]


def rows_of(db, project: str, state: str = "") -> list[dict]:
    q = "SELECT * FROM walk_rows WHERE project=?" + (" AND state=?" if state else "")
    return db.query(q + " ORDER BY ord, id", (project, state) if state else (project,))


def add_row(db, project: str, r: dict, by: str) -> str:
    if db.query_one("SELECT COUNT(*) AS n FROM walk_rows WHERE project=?", (project,))["n"] >= MAX_ROWS:
        raise ControlError(f"a walk has at most {MAX_ROWS} steps")
    rid = uuid.uuid4().hex[:10]
    top = db.query_one("SELECT MAX(ord) AS n FROM walk_rows WHERE project=?", (project,))["n"]
    db.execute(
        "INSERT INTO walk_rows (project, id, ord, text, expect, device, severity, source, state, "
        "sprint, created_ts, created_by, status, finding, status_run, status_ts) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'new','','',0)",
        (project, rid, float(top or 0) + 1, _text(r.get("text"), MAX_TEXT, "the step"),
         _text(r.get("expect"), MAX_TEXT, "what the player must see"),
         _word(r.get("device"), DEVICES, "desktop"), _word(r.get("severity"), SEVERITIES, "medium"),
         _text(r.get("source"), 80, "the source", False), _word(r.get("state"), STATES, "active"),
         _text(r.get("sprint"), 80, "the sprint", False), time.time(), str(by or "")[:80]))
    return rid


def summary(db, project: str) -> dict:
    """What the coordinator may ask between walks: numbers, no text."""
    n = {k: 0 for k in STATUSES}
    high = 0
    for r in rows_of(db, project, "active"):
        n[r["status"] if r["status"] in n else "new"] += 1
        high += r["status"] != "ok" and r["severity"] in HIGH
    last = db.query_one("SELECT run_id, head, ended, state FROM walk_runs WHERE project=? AND "
                        "state='done' ORDER BY ended DESC LIMIT 1", (project,))
    return {"rows": sum(n.values()), "status": n, "high_open": high,
            "asked": float(db.kv_get(f"player_walk_ask:{project}") or 0), "last": last or None}


# ---------------------------------------------------------------------------- the page

@router.get(C + "/{project}")
@_guard
async def page(request: Request, project: str):
    _, p = _reader(request, project)

    def read():
        db = _db(request)
        runs = db.query("SELECT * FROM walk_runs WHERE project=? ORDER BY started DESC LIMIT 20", (p,))
        for r in runs:
            r["counts"] = json.loads(r["counts"] or "{}")
        shots = {(r["run_id"], r["row_id"]) for r in db.query(
            "SELECT run_id, row_id FROM walk_shots WHERE project=?", (p,))}
        rows = rows_of(db, p)
        for r in rows:
            r["shot"] = (r["status_run"], r["id"]) in shots
        return {"project": p, "rows": rows, "runs": runs, "summary": summary(db, p),
                "on": _on(request, p)}
    return await run_in_threadpool(read)


def _on(request: Request, project: str) -> bool:
    dep = request.app.state.services.automation.deployed(project)
    doc = (dep or {}).get("doc") or {}
    a = (doc.get("settings") or {}).get("automation") or {}
    return isinstance(a, dict) and a.get("player_walk") is True


@router.post(C + "/{project}/rows")
@_guard
async def add(request: Request, project: str):
    s, p = _reader(request, project, True)
    b = await _body(request)

    def write():
        db = _db(request)
        if b.get("starter") is True:
            for t, e, d, v in STARTER if not rows_of(db, p) else ():
                add_row(db, p, {"text": t, "expect": e, "device": d, "severity": v,
                                "source": "every new game"}, _who(s))
            return {"ok": True}
        return {"ok": True, "id": add_row(db, p, {**b, "source": b.get("source") or "the owner"},
                                          _who(s))}
    return await run_in_threadpool(write)


def _who(s: dict) -> str:
    return str(s.get("user") or s.get("client_id") or "")


@router.post(C + "/{project}/rows/{row}")
@_guard
async def change(request: Request, project: str, row: str):
    _, p = _reader(request, project, True)
    b = await _body(request)

    def write():
        db = _db(request)
        cur = db.query_one("SELECT * FROM walk_rows WHERE project=? AND id=?", (p, row))
        if not cur:
            raise ControlError("unknown step", "not_found", 404)
        if b.get("remove") is True:
            db.execute("DELETE FROM walk_rows WHERE project=? AND id=?", (p, row))
            db.execute("DELETE FROM walk_shots WHERE project=? AND row_id=?", (p, row))
            return {"ok": True}
        new = dict(cur)
        for k, fix in (("text", lambda v: _text(v, MAX_TEXT, "the step")),
                       ("expect", lambda v: _text(v, MAX_TEXT, "what the player must see")),
                       ("sprint", lambda v: _text(v, 80, "the sprint", False)),
                       ("device", lambda v: _word(v, DEVICES, "desktop")),
                       ("severity", lambda v: _word(v, SEVERITIES, "medium")),
                       ("state", lambda v: _word(v, STATES, "active"))):
            if k in b:
                new[k] = fix(b[k])
        # another step than the one that was walked: its old result says nothing about it
        if (new["text"], new["expect"], new["device"]) != (cur["text"], cur["expect"], cur["device"]):
            new.update(status="new", finding="", status_run="", status_ts=0)
        db.execute("UPDATE walk_rows SET text=?, expect=?, device=?, severity=?, state=?, sprint=?, "
                   "status=?, finding=?, status_run=?, status_ts=? WHERE project=? AND id=?",
                   (*(new[k] for k in ("text", "expect", "device", "severity", "state", "sprint",
                                       "status", "finding", "status_run", "status_ts")), p, row))
        return {"ok": True}
    return await run_in_threadpool(write)


@router.post(C + "/{project}/ask")
@_guard
async def ask(request: Request, project: str):
    _, p = _reader(request, project, True)
    if not _on(request, p):
        raise ControlError("the player walk is off for this project (Settings, player_walk)",
                           "off", 409)
    now = time.time()
    await run_in_threadpool(lambda: _db(request).kv_set(f"player_walk_ask:{p}", repr(now)))
    return {"ok": True, "asked": now}


@router.get(C + "/{project}/shot/{run}/{row}")
@_guard
async def shot(request: Request, project: str, run: str, row: str):
    _, p = _reader(request, project)
    r = await run_in_threadpool(lambda: _db(request).query_one(
        "SELECT mime, blob FROM walk_shots WHERE project=? AND run_id=? AND row_id=?", (p, run, row)))
    if not r:
        raise ControlError("no picture", "not_found", 404)
    return Response(bytes(r["blob"]), media_type=r["mime"],
                    headers={"cache-control": "private, max-age=3600",
                             "x-content-type-options": "nosniff"})


# ---------------------------------------------------------------------------- the coordinator

def _coord(request: Request, project) -> str:
    from .automation_api import _coord_project
    return _coord_project(str(project or ""), request.app.state.services)


@router.get(W)
@_guard
async def for_walk(request: Request, project: str = "", run_id: str = ""):
    """The numbers; for the walk that runs now, its active steps too. Every time they are handed
    out is one line in the event log."""
    p = _coord(request, project)

    def read():
        db = _db(request)
        out = summary(db, p)
        if run_id:
            if not db.query_one("SELECT 1 AS x FROM walk_runs WHERE project=? AND run_id=? AND "
                                "state='running' AND started>?", (p, run_id, time.time() - RUN_MAX_S)):
                raise ControlError("no walk of that id is running", "no_walk", 409)
            db.log_event("info", "player-walk", f"{p}: the steps were handed to {run_id[:80]}",
                         f"key: {client_auth.current().get('client_id')}")
            if not rows_of(db, p):
                for t, e, d, v in STARTER:
                    add_row(db, p, {"text": t, "expect": e, "device": d, "severity": v,
                                    "source": "every new game"}, "coordinator")
            out["steps"] = [{**{k: r[k] for k in ("id", "text", "expect", "device", "severity",
                                                  "status")}, "mark": _mark(r)}
                            for r in rows_of(db, p, "active")]
        return out
    return await run_in_threadpool(read)


@router.post(W + "/run")
@_guard
async def run_state(request: Request):
    """{project, run_id, state: running | done | error, head, reason, note, counts}. A walk ends
    once: the first word stays, and `state` of the answer is the one that is stored."""
    b = await _body(request)
    p, rid = _coord(request, b.get("project")), _text(b.get("run_id"), 80, "run_id")
    state = _word(b.get("state"), ("running", "done", "error"), "running")

    def write():
        db, now = _db(request), time.time()
        if not db.query_one("SELECT 1 AS x FROM walk_runs WHERE project=? AND run_id=?", (p, rid)):
            db.execute("UPDATE walk_runs SET state='error', ended=?, note='another walk started' "
                       "WHERE project=? AND state='running'", (now, p))
            db.execute("INSERT INTO walk_runs (project, run_id, head, reason, started, ended, state, "
                       "note, counts) VALUES (?,?,?,?,?,0,'running','','{}')",
                       (p, rid, _text(b.get("head"), 64, "head", False),
                        _text(b.get("reason"), 200, "reason", False), now))
        if state != "running":
            db.execute("UPDATE walk_runs SET state=?, ended=?, note=?, counts=? WHERE project=? "
                       "AND run_id=? AND state='running'", (state, now, _text(str(b.get("note") or "")[:500], 500, "note",
                                                          False),
                                        json.dumps(summary(db, p)["status"]), p, rid))
            keep = [r["run_id"] for r in db.query("SELECT run_id FROM walk_runs WHERE project=? "
                                                  "ORDER BY started DESC LIMIT ?", (p, SHOT_RUNS))]
            db.execute("DELETE FROM walk_shots WHERE project=? AND run_id NOT IN (%s)"
                       % ",".join("?" * len(keep)), (p, *keep))
        now_is = db.query_one("SELECT state FROM walk_runs WHERE project=? AND run_id=?", (p, rid))
        return {"ok": True, **summary(db, p), "state": now_is["state"]}
    return await run_in_threadpool(write)


@router.post(W + "/result")
@_guard
async def result(request: Request):
    """{project, run_id, row, mark, status: ok | broken | unseen, finding, shot: base64}. A step
    that was changed during the walk takes no result of its old wording."""
    b = await _body(request)
    p, rid = _coord(request, b.get("project")), str(b.get("run_id") or "")
    status = _word(b.get("status"), STATUSES[1:], "unseen")
    row = str(b.get("row") or "")
    blob = b""
    if b.get("shot"):
        try:
            blob = base64.b64decode(str(b["shot"]), validate=True)
        except (binascii.Error, ValueError):
            raise ControlError("the picture is not base64") from None
        if len(blob) > MAX_SHOT:
            raise ControlError(f"a picture is at most {MAX_SHOT} bytes")
    mime = next((m for k, m in SHOT_MIME.items() if blob.startswith(k)), "")

    def write():
        db = _db(request)
        if not db.query_one("SELECT 1 AS x FROM walk_runs WHERE project=? AND run_id=? AND "
                            "state='running'", (p, rid)):
            raise ControlError("this walk does not run", "not_found", 404)
        cur = db.query_one("SELECT * FROM walk_rows WHERE project=? AND id=?", (p, row))
        if cur is None or (b.get("mark") and b["mark"] != _mark(cur)):
            return {"ok": True, "known": False}
        n = db.execute_count("UPDATE walk_rows SET status=?, finding=?, status_run=?, status_ts=? "
                             "WHERE project=? AND id=?",
                             (status, str(b.get("finding") or "")[:MAX_FINDING], rid, time.time(),
                              p, row))
        if n and mime:
            db.execute("INSERT OR REPLACE INTO walk_shots (project, run_id, row_id, mime, blob) "
                       "VALUES (?,?,?,?,?)", (p, rid, row, mime, blob))
        return {"ok": True, "known": bool(n)}
    return await run_in_threadpool(write)


@router.post(W + "/rows")
@_guard
async def propose(request: Request):
    """{project, rows: [{text, expect, device, severity, source, sprint}], state}: steps drawn from
    finished sprints' plans (active) or defects seen beside the steps (proposed: the owner decides)."""
    b = await _body(request)
    p = _coord(request, b.get("project"))
    state = _word(b.get("state"), ("active", "proposed"), "proposed")
    rows = [r for r in (b.get("rows") if isinstance(b.get("rows"), list) else []) if isinstance(r, dict)]

    def write():
        db, added = _db(request), 0
        have = {" ".join(r["text"].lower().split()) for r in rows_of(db, p)}
        for r in rows[:20]:
            r = {k: str(r.get(k) or "")[:n] for k, n in (
                ("text", MAX_TEXT), ("expect", MAX_TEXT), ("device", 10), ("severity", 10),
                ("source", 80), ("sprint", 80))}
            r["device"] = r["device"] if r["device"] in DEVICES else "desktop"
            r["severity"] = r["severity"] if r["severity"] in SEVERITIES else "medium"
            key = " ".join(r["text"].lower().split())
            if not key or not r["expect"].strip() or key in have:
                continue
            try:
                add_row(db, p, {**r, "state": state}, "coordinator")
            except ControlError:                          # the list is full
                break
            have.add(key)
            added += 1
        return {"ok": True, "added": added}
    return await run_in_threadpool(write)
