"""The pictures a review did not accept after its last fix round: yes or no from the owner
(v0.181.373; the coordinator's half is foundry_coordinator/pictures.py).

A sprint's picture review ends after two fix rounds. What is left comes here as one row per
picture with what the reviewer still says about it. The sprint closes meanwhile. "Yes" keeps the
picture; "no", with the owner's words, opens the sprint again for it. A signed-in admin or the
project's owner answers (Automation -> Pictures); no key and no chat answers for them.

v0.181.374, the label rows: past pictures the owner says "looks right" or "has a fault" of, to learn how
often the picture reviewer is right (foundry_coordinator/picture_labels.py). What the reviewer said is
not in the row, so the page cannot show it.
"""

from __future__ import annotations

import base64
import binascii
import time

from fastapi import APIRouter, Request
from fastapi.responses import Response
from starlette.concurrency import run_in_threadpool

from .control_api import ControlError, _body
from .player_walk import SHOT_MIME, _coord, _guard, _reader, _text, _who

router = APIRouter()
C = "/control/api/pictures"
W = "/v1/foundry/control/pictures"

DDL = """CREATE TABLE IF NOT EXISTS picture_asks (
      project TEXT, id TEXT, task TEXT, title TEXT, rel TEXT, sha TEXT, revision TEXT, finding TEXT,
      mime TEXT, blob BLOB, state TEXT, yes INTEGER, note TEXT, by TEXT, asked_ts REAL,
      answered_ts REAL,
      PRIMARY KEY (project, id))"""
DDL_LABELS = """CREATE TABLE IF NOT EXISTS picture_labels (
      project TEXT, id TEXT, task TEXT, rel TEXT, mime TEXT, blob BLOB, state TEXT, good INTEGER,
      by TEXT, asked_ts REAL, answered_ts REAL,
      PRIMARY KEY (project, id))"""
LABELS_SHOWN = 12
MAX_IMAGE = 6_000_000
MAX_OPEN = 300                            # of a project
KEEP = 100                                # answered ones shown on the page
# state: open -> answered -> done (the coordinator acted on it)


def _db(request: Request):
    svc = request.app.state.services
    if not getattr(svc, "_pictures_ddl", False):
        svc.db.execute(DDL)
        svc.db.execute(DDL_LABELS)
        svc._pictures_ddl = True
    return svc.db


ROW = ("id, task, title, rel, revision, finding, state, yes, note, by, asked_ts, answered_ts, "
       "mime != '' AS picture")


# ---------------------------------------------------------------------------- the page

@router.get(C + "/{project}")
@_guard
async def page(request: Request, project: str):
    _, p = _reader(request, project)

    def read():
        db = _db(request)
        lab = {r["state"]: r["n"] for r in db.query(
            "SELECT state, COUNT(*) AS n FROM picture_labels WHERE project=? GROUP BY state", (p,))}
        return {"project": p,
                "labels": {"open": lab.get("open", 0), "answered": sum(lab.values()) - lab.get("open", 0),
                           "rows": db.query("SELECT id, task, rel FROM picture_labels WHERE project=? AND "
                                            "state='open' ORDER BY id LIMIT ?", (p, LABELS_SHOWN))},
                "open": db.query(f"SELECT {ROW} FROM picture_asks WHERE project=? AND state='open' "
                                 "ORDER BY task, rel", (p,)),
                "answered": db.query(f"SELECT {ROW} FROM picture_asks WHERE project=? AND state!='open' "
                                     "ORDER BY answered_ts DESC LIMIT ?", (p, KEEP))}
    return await run_in_threadpool(read)


@router.get(C + "/{project}/{ask}/image")
@_guard
async def image(request: Request, project: str, ask: str):
    _, p = _reader(request, project)
    r = await run_in_threadpool(lambda: next(filter(None, (_db(request).query_one(
        f"SELECT mime, blob FROM {t} WHERE project=? AND id=? AND mime!=''", (p, ask))
        for t in ("picture_asks", "picture_labels"))), None))
    if not r:
        raise ControlError("no picture", "not_found", 404)
    return Response(bytes(r["blob"]), media_type=r["mime"],
                    headers={"cache-control": "private, max-age=3600",
                             "x-content-type-options": "nosniff"})


@router.post(C + "/{project}/{ask}")
@_guard
async def answer(request: Request, project: str, ask: str):
    """{yes: true | false, note}, of a label row: does it look right. An answer may be changed until
    the coordinator took it."""
    s, p = _reader(request, project, True)
    b = await _body(request)
    if not isinstance(b.get("yes"), bool):
        raise ControlError("yes must be true or false")
    note = _text(b.get("note"), 1000, "the note", False)

    def write():
        n = _db(request).execute_count(
            "UPDATE picture_asks SET state='answered', yes=?, note=?, by=?, answered_ts=? WHERE "
            "project=? AND id=? AND state!='done'",
            (int(b["yes"]), note, _who(s)[:80], time.time(), p, ask)) or _db(request).execute_count(
            "UPDATE picture_labels SET state='answered', good=?, by=?, answered_ts=? WHERE project=? AND "
            "id=? AND state!='done'", (int(b["yes"]), _who(s)[:80], time.time(), p, ask))
        if not n:
            raise ControlError("this picture is no longer asked about", "not_found", 404)
        return {"ok": True}
    return await run_in_threadpool(write)


# ---------------------------------------------------------------------------- the coordinator

def _items(b: dict) -> list:
    """[(item, mime, bytes)] of a coordinator's pictures; what is no picture has no bytes."""
    out = []
    for x in (b.get("items") if isinstance(b.get("items"), list) else [])[:20]:
        if not isinstance(x, dict):
            continue
        try:
            blob = base64.b64decode(str(x.get("image") or ""), validate=True)
        except (binascii.Error, ValueError):
            raise ControlError("the picture is not base64") from None
        if len(blob) > MAX_IMAGE:
            raise ControlError(f"a picture is at most {MAX_IMAGE} bytes")
        mime = next((m for k, m in SHOT_MIME.items() if blob.startswith(k)), "")
        out.append((x, mime, blob if mime else b""))
    return out


@router.post(W + "/ask")
@_guard
async def asked(request: Request):
    """{project, items: [{id, task, title, rel, sha, revision, finding, image: base64}]}. Sent
    again it changes nothing; a newer picture of the same frame takes the older one's place."""
    b = await _body(request)
    p = _coord(request, b.get("project"))
    rows = []
    for x, mime, blob in _items(b):
        rows.append((_text(x.get("id"), 64, "id"), _text(x.get("task"), 80, "task"),
                     str(x.get("title") or "")[:200], str(x.get("rel") or "")[:300],
                     str(x.get("sha") or "")[:64], str(x.get("revision") or "")[:64],
                     str(x.get("finding") or "")[:2000], mime, blob))

    def write():
        db, new = _db(request), 0
        for r in rows:
            if db.query_one("SELECT 1 AS x FROM picture_asks WHERE project=? AND id=?", (p, r[0])):
                continue
            db.execute("DELETE FROM picture_asks WHERE project=? AND task=? AND rel=? AND state='open'",
                       (p, r[1], r[3]))
            if db.query_one("SELECT COUNT(*) AS n FROM picture_asks WHERE project=? AND state='open'",
                            (p,))["n"] >= MAX_OPEN:
                raise ControlError(f"{MAX_OPEN} pictures of this project wait for an answer already",
                                   "full", 409)
            db.execute("INSERT INTO picture_asks (project, id, task, title, rel, sha, revision, finding, "
                       "mime, blob, state, yes, note, by, asked_ts, answered_ts) "
                       "VALUES (?,?,?,?,?,?,?,?,?,?,'open',0,'','',?,0)", (p, *r, time.time()))
            new += 1
        return {"ok": True, "new": new}
    return await run_in_threadpool(write)


@router.get(W)
@_guard
async def answers(request: Request, project: str = ""):
    """The answers the coordinator has not taken yet, and the sprints with a question still open."""
    p = _coord(request, project)

    def read():
        db = _db(request)
        asks = db.query("SELECT id, task, sha, revision FROM picture_asks WHERE project=? AND "
                        "state='open' ORDER BY task, rel", (p,))
        still = list(dict.fromkeys(r["task"] for r in asks))
        rows = db.query("SELECT id, task, rel, sha, revision, finding, yes, note, by, answered_ts AS at FROM "
                        "picture_asks WHERE project=? AND state='answered' ORDER BY task, rel", (p,))
        return {"open": len(still), "open_tasks": still, "questions": asks,
                "answers": [{**r, "yes": bool(r["yes"])} for r in rows]}
    return await run_in_threadpool(read)


@router.post(W + "/labels")
@_guard
async def labels_asked(request: Request):
    """{project, items: [{id, task, rel, image: base64}]}. Sent again it changes nothing."""
    b = await _body(request)
    p = _coord(request, b.get("project"))
    rows = [(_text(x.get("id"), 64, "id"), str(x.get("task") or "")[:80], str(x.get("rel") or "")[:300], m, blob)
            for x, m, blob in _items(b)]
    if not all(r[3] for r in rows):
        raise ControlError("an item is not a picture")

    def write():
        db, new = _db(request), 0
        for r in rows:
            if db.query_one("SELECT COUNT(*) AS n FROM picture_labels WHERE project=? AND state='open'",
                            (p,))["n"] >= MAX_OPEN:
                raise ControlError(f"{MAX_OPEN} pictures of this project wait for a label already", "full", 409)
            new += db.execute_count(
                "INSERT OR IGNORE INTO picture_labels (project, id, task, rel, mime, blob, state, good, by, "
                "asked_ts, answered_ts) VALUES (?,?,?,?,?,?,'open',NULL,'',?,0)", (p, *r, time.time()))
        return {"ok": True, "new": new}
    return await run_in_threadpool(write)


@router.get(W + "/labels")
@_guard
async def labels(request: Request, project: str = ""):
    """The labels the coordinator has not taken yet."""
    p = _coord(request, project)
    rows = await run_in_threadpool(lambda: _db(request).query(
        "SELECT id, good, answered_ts AS at FROM picture_labels WHERE project=? AND state='answered' ORDER BY id",
        (p,)))
    return {"answers": [{**r, "good": bool(r["good"])} for r in rows]}


@router.post(W + "/labels/taken")
@_guard
async def labels_taken(request: Request):
    """{project, answers: [[id, at]]}: counted. The picture goes, the row stays."""
    return await _taken(request, "picture_labels")


@router.post(W + "/withdraw")
@_guard
async def withdraw(request: Request):
    """{project, ids}: open questions about pictures the sprint no longer has. An answered one stays."""
    b = await _body(request)
    p = _coord(request, b.get("project"))
    ids = [str(x)[:64] for x in (b.get("ids") if isinstance(b.get("ids"), list) else [])][:MAX_OPEN]

    def write():
        db = _db(request)
        return {"ok": True, "gone": sum(db.execute_count(
            "DELETE FROM picture_asks WHERE project=? AND id=? AND state='open'", (p, i)) for i in ids)}
    return await run_in_threadpool(write)


@router.post(W + "/taken")
@_guard
async def taken(request: Request):
    """{project, answers: [[id, at]]}: acted on. The picture itself goes, the row stays to be
    read. An answer changed since it was read is not taken: it comes again."""
    return await _taken(request, "picture_asks")


async def _taken(request: Request, table: str):
    b = await _body(request)
    p = _coord(request, b.get("project"))
    got = [x for x in (b.get("answers") if isinstance(b.get("answers"), list) else [])
           if isinstance(x, list) and len(x) == 2 and isinstance(x[1], (int, float))][:MAX_OPEN]

    def write():
        db = _db(request)
        for i, at in got:
            db.execute(f"UPDATE {table} SET state='done', mime='', blob=x'' WHERE project=? AND "
                       "id=? AND state='answered' AND answered_ts=?", (p, str(i), float(at)))
        return {"ok": True}
    return await run_in_threadpool(write)
