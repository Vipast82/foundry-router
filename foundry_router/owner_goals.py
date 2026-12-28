"""The owner's standing goals and the timed check (v0.181.386, Owner seat phase 2).

A goal is the owner's own words plus a "done when" from a fixed set that the router can read
from its own tables. Nothing here asks a model: free text is a label, never judged.

    sprints_complete   these sprints of one project are all COMPLETE
    queue_empty        every sprint the router knows for the project is COMPLETE or CANCELLED
    by_hand            no check; the owner closes it

A goal is `open` until its check holds, then `done` (it waits in the Owner's inbox so the owner
hears of it), then `closed` by the owner. Nothing is deleted.

`tick` is the timed check. It runs on the router's own timer (main.py, the control-center
watchdog loop, as its own step), and does nothing unless a sprint changed since its last look
(a goal is looked at when it is added). It only reads the control center's tables, and writes
this module's own table, one mark in the router's key-value table, and a line in the event log
when a goal is reached.

Switched off by default: `owner_tools.goals`.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from typing import Any, Optional

from .chat_engine import ChatError, _s, _uj

log = logging.getLogger(__name__)

CHECKS = ("sprints_complete", "queue_empty", "by_hand")
CHECK_SAYS = {
    "sprints_complete": "these sprints are all complete",
    "queue_empty": "every sprint of the project is complete or cancelled",
    "by_hand": "you close it yourself",
}
TEXT_MAX, WHY_MAX, SPRINTS_MAX = 300, 300, 40
OPEN_MAX = 40                 # goals that may stand at once (open or reached and not yet closed)
CLOSED_SHOWN = 10
FEED_KINDS = ("task", "transition", "project_status")     # what can move a goal
CURSOR = "goals_feed_seq"
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}\Z")       # as long as a sprint id may be
FINISHED = ("COMPLETE", "CANCELLED")

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS owner_goals (
      id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT, project TEXT, done_when TEXT, state TEXT,
      progress TEXT, mark TEXT, created_ts REAL, by_who TEXT, checked_ts REAL, changed_ts REAL,
      done_ts REAL, closed_ts REAL, closed_by TEXT, closed_why TEXT)""",
]


def ensure(db) -> None:
    for sql in SCHEMA:
        db.execute(sql)


def on(svc) -> bool:
    return bool(getattr(getattr(svc.config_store.config, "owner_tools", None), "goals", False))


def need_on(svc) -> None:
    if not on(svc):
        raise ChatError("standing goals are switched off (the router's page: Automation -> Chat -> "
                        "Owner...)", "goals_off", 409)


# ---------------------------------------------------------------------------- one goal

def known_projects(db) -> list:
    return sorted({r["project_id"] for r in db.query(
        "SELECT DISTINCT project_id FROM cc_tasks UNION SELECT DISTINCT project_id FROM "
        "cc_project_status") if r.get("project_id")})


def clean(db, text: Any, check: Any, project: Any = None, sprints: Any = None) -> tuple:
    """(text, project, done_when) as stored, or a ChatError that says what is wrong."""
    text = " ".join(str(text or "").split())
    check = str(check or "").strip().lower()
    project = str(project or "").strip()
    if not text:
        raise ChatError("the goal has no text")
    if len(text) > TEXT_MAX:
        raise ChatError(f"a goal holds at most {TEXT_MAX} characters; this one has {len(text)}")
    if check not in CHECKS:
        raise ChatError("done_when must be one of: " + "; ".join(
            f"{c} ({CHECK_SAYS[c]})" for c in CHECKS))
    when: dict = {"check": check}
    if check == "by_hand":
        if sprints:
            raise ChatError("a goal you close yourself names no sprints; use sprints_complete")
        if project and not _ID.match(project):
            raise ChatError(f"{project!r} is not a project id")
        return text, project, when
    if not project:
        raise ChatError(f"{check} needs the project")
    known = known_projects(db)
    if project not in known:
        raise ChatError(f"the router knows no project {project!r}"
                        + (": " + ", ".join(known[:12]) if known else " (it knows none yet)"))
    if check == "queue_empty":
        if sprints:
            raise ChatError("queue_empty looks at every sprint of the project; name sprints with "
                            "sprints_complete")
        return text, project, when
    if not isinstance(sprints, list) or not sprints:
        raise ChatError("sprints_complete needs the sprint ids, as a list")
    ids: list = []
    for x in sprints:
        x = str(x or "").strip()
        if not _ID.match(x):
            raise ChatError(f"{x!r} is not a sprint id")
        if x not in ids:
            ids.append(x)
    if len(ids) > SPRINTS_MAX:
        raise ChatError(f"a goal names at most {SPRINTS_MAX} sprints; this one names {len(ids)}")
    when["sprints"] = ids
    return text, project, when


def measure(db, project: str, when: dict) -> dict:
    """Where a goal stands, from the control center's sprint table. Never a guess: a sprint the
    router has not seen counts as not complete and is named."""
    check = when.get("check")
    if check == "by_hand":
        return {"done": False, "says": "open until you close it"}
    if check not in CHECKS:
        return {"done": False, "says": "this goal's check cannot be read; close it and add it again"}
    rows = {r["task_id"]: r["state"] for r in db.query(
        "SELECT task_id, state FROM cc_tasks WHERE project_id=?", (project,))}
    if check == "queue_empty":
        left = sorted(t for t, s in rows.items() if s not in FINISHED)
        done = bool(rows) and not left
        return {"done": done, "met": len(rows) - len(left), "of": len(rows), "left": left[:SPRINTS_MAX],
                "says": ("the router has seen no sprint of this project yet" if not rows else
                         "every sprint is complete or cancelled" if done else
                         f"{len(left)} of {len(rows)} sprints still to finish")}
    want = [str(x) for x in when.get("sprints") or []]
    state = {t: rows.get(t) for t in want}
    left = [t for t in want if state[t] != "COMPLETE"]
    cancelled = [t for t in left if state[t] == "CANCELLED"]
    unseen = [t for t in left if state[t] is None]
    says = "all complete" if not left else f"{len(want) - len(left)} of {len(want)} complete"
    if cancelled:
        says += f"; cancelled, so this goal cannot be reached as written: {', '.join(cancelled)}"
    if unseen:
        says += f"; not seen by the router yet: {', '.join(unseen)}"
    return {"done": bool(want) and not left, "met": len(want) - len(left), "of": len(want),
            "left": left, "states": {t: state[t] or "not seen" for t in left}, "says": says}


def _mark(m: dict) -> str:
    return hashlib.sha256(json.dumps(m, sort_keys=True).encode()).hexdigest()[:24]


def _dict(text: Any) -> dict:
    v = _uj(text, {})
    return v if isinstance(v, dict) else {}


def _out(r: dict) -> dict:
    when = _dict(r.get("done_when"))
    out = {"id": r["id"], "text": r["text"], "state": r["state"], "project": r.get("project") or "",
           "done_when": when.get("check"), "done_when_says": CHECK_SAYS.get(when.get("check"), ""),
           "progress": _dict(r.get("progress")), "since_ts": r.get("created_ts"),
           "by": r.get("by_who"), "checked_ts": r.get("checked_ts")}
    if isinstance(when.get("sprints"), list):
        out["sprints"] = [str(x) for x in when["sprints"]]
    for k in ("done_ts", "closed_ts", "closed_by", "closed_why"):
        if r.get(k):
            out[k] = r[k]
    return out


def goals(db, every: bool = False) -> list:
    """Open and reached goals, oldest first; with `every`, the last closed ones after them."""
    rows = [_out(r) for r in db.query("SELECT * FROM owner_goals WHERE state IN ('open','done') "
                                      "ORDER BY id")]
    if every:
        rows += [_out(r) for r in db.query("SELECT * FROM owner_goals WHERE state='closed' "
                                           "ORDER BY closed_ts DESC, id DESC LIMIT ?", (CLOSED_SHOWN,))]
    return rows


def reached(db) -> list:
    return [_out(r) for r in db.query("SELECT * FROM owner_goals WHERE state='done' ORDER BY id")]


def addable(db, text: Any, check: Any, project: Any, sprints: Any) -> tuple[str, str, dict]:
    """clean(), and the goal is not there yet and has room: (text, project, done_when).
    Asked when a goal is asked for too, so no card is made for one that could not be added."""
    text, project, when = clean(db, text, check, project, sprints)
    n = db.query_one("SELECT COUNT(*) AS n FROM owner_goals WHERE state IN ('open','done')")["n"]
    if n >= OPEN_MAX:
        raise ChatError(f"at most {OPEN_MAX} goals stand at once ({n} now); close some first")
    if db.query_one("SELECT id FROM owner_goals WHERE state IN ('open','done') AND text=? AND "
                    "project=? AND done_when=?", (text, project, json.dumps(when, sort_keys=True))):
        raise ChatError("this goal stands already", "duplicate", 409)
    return text, project, when


def add(db, text: Any, check: Any, project: Any, sprints: Any, by: str, now: float) -> dict:
    text, project, when = addable(db, text, check, project, sprints)
    blob, m = json.dumps(when, sort_keys=True), measure(db, project, when)
    db.execute("INSERT INTO owner_goals (text, project, done_when, state, progress, mark, created_ts, "
               "by_who, checked_ts, changed_ts, done_ts) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
               (text, project, blob, "done" if m["done"] else "open", json.dumps(m), _mark(m), now,
                _s(by, 80), now, now, now if m["done"] else None))
    g = _out(db.query_one("SELECT * FROM owner_goals ORDER BY id DESC LIMIT 1"))
    if m["done"]:
        _log(db, g["id"], text)
    return g


def _log(db, goal_id: Any, text: str) -> None:
    try:
        db.log_event("info", "owner", f"goal {goal_id} reached: {_s(text, 200)}")
    except Exception:                                            # noqa: BLE001 (the record stands)
        pass


def standing(db, goal_id: Any) -> dict:
    """The goal, if it can still be closed; else a ChatError that says why not."""
    try:
        r = db.query_one("SELECT * FROM owner_goals WHERE id=?", (goal_id,))
    except (OverflowError, TypeError, ValueError):               # an id no row can have
        r = None
    if not r:
        raise ChatError(f"no goal {goal_id!r}", "not_found", 404)
    if r["state"] == "closed":
        raise ChatError(f"goal {r['id']} is closed already", "closed", 409)
    return r


def close(db, goal_id: Any, why: Any, by: str, now: float) -> dict:
    r = standing(db, goal_id)
    why = " ".join(str(why or "").split())
    if len(why) > WHY_MAX:
        raise ChatError(f"the reason holds at most {WHY_MAX} characters")
    db.execute("UPDATE owner_goals SET state='closed', closed_ts=?, closed_by=?, closed_why=? WHERE "
               "id=? AND state!='closed'", (now, _s(by, 80), why, r["id"]))
    return _out(db.query_one("SELECT * FROM owner_goals WHERE id=?", (r["id"],)))


OFF = "goals were switched off"


def _alerts(svc) -> None:
    """v0.181.413: each reached goal has an alert (class "goal": it leaves the page only where that is
    ticked) until it is closed or goals are switched off. The alert names no project: goals are the
    owner's, and a project's alerts are shown to that project's users."""
    db, up = svc.db, on(svc)
    for r in db.query("SELECT a.dedupe_key, g.state FROM cc_alerts a LEFT JOIN owner_goals g ON "
                      "a.dedupe_key='goal:'||g.id WHERE a.dedupe_key >= 'goal:' AND a.dedupe_key < 'goal;' "
                      "AND a.status IN ('new','acknowledged','dismissed')"):
        if not up or r["state"] != "done":
            svc.control._resolve(r["dedupe_key"], "the goal was closed" if up else OFF)
    if not up:
        return
    for r in db.query("SELECT g.id, g.text, g.project, g.progress FROM owner_goals g LEFT JOIN cc_alerts a ON "
                      "a.dedupe_key='goal:'||g.id WHERE g.state='done' AND (a.alert_id IS NULL OR "
                      "(a.status='resolved' AND a.resolution=?)) ORDER BY g.id", (OFF,)):
        says = _dict(r["progress"]).get("says") or "reached"
        svc.control.raise_alert(
            f"goal:{r['id']}", "goal", "info", f"Goal reached: {_s(r['text'], 200)}",
            (f"{r['project']}: " if r["project"] else "") + f"{says}. Close it on the page: Automation, "
            "Chat, Owner.", {})


def view(svc) -> dict:
    """For the Owner drawer and the tool `owner_goals`."""
    db = svc.db
    return {"on": on(svc), "goals": goals(db, True) if on(svc) else [],
            "checks": [{"id": c, "says": CHECK_SAYS[c]} for c in CHECKS],
            "projects": known_projects(db) if on(svc) else [],
            "limits": {"text": TEXT_MAX, "why": WHY_MAX, "sprints": SPRINTS_MAX, "standing": OPEN_MAX}}


# ---------------------------------------------------------------------------- the timed check

def _feed(db, since: Optional[int]) -> tuple:
    """(the newest row of the control center's feed, whether a sprint moved after `since`).
    Read on the database's second, read-only connection where there is one, and only the rows
    that came after the last look: the feed has no index by kind."""
    q = getattr(db, "ro_query", None) or db.query
    top = int((q("SELECT MAX(seq) AS n FROM cc_feed") or [{}])[0].get("n") or 0)
    if since is None or since > top:              # the first look, or the feed was emptied
        return top, True
    marks = ",".join("?" * len(FEED_KINDS))
    hit = q(f"SELECT 1 AS x FROM cc_feed WHERE seq > ? AND seq <= ? AND kind IN ({marks}) LIMIT 1",
            (since, top, *FEED_KINDS))
    return top, bool(hit)


def tick(svc) -> dict:
    """One pass, and the alerts of what is reached. {"skipped": why} or {"looked": n, "moved": [ids],
    "reached": [ids]}."""
    try:
        return _look(svc)
    finally:
        try:
            _alerts(svc)
        except Exception:                                        # noqa: BLE001 (tried again next time)
            log.exception("the alerts of reached goals were not set")


def _look(svc) -> dict:
    if not on(svc):
        return {"skipped": "off"}
    db = svc.db
    rows = db.query("SELECT * FROM owner_goals WHERE state='open' ORDER BY id")
    if not rows:
        return {"skipped": "no open goal"}
    was = db.kv_get(CURSOR)
    seq, changed = _feed(db, int(was) if str(was or "").isdigit() else None)
    if not changed:
        if str(seq) != str(was):
            db.kv_set(CURSOR, str(seq))           # what came since was not a sprint: not read again
        return {"skipped": "nothing changed"}
    now = svc.control.clock()
    moved: list = []
    got: list = []
    failed = False
    for r in rows:
        try:
            m = measure(db, r.get("project") or "", _dict(r.get("done_when")))
        except Exception as e:                                   # noqa: BLE001 (the others stand)
            m, failed = {"done": False, "says": f"could not be checked: {type(e).__name__}"}, True
        mark = _mark(m)
        if mark == r.get("mark") and r.get("checked_ts"):
            db.execute("UPDATE owner_goals SET checked_ts=? WHERE id=?", (now, r["id"]))
            continue
        # `AND state='open'`: the owner may have closed it since the list was read
        if not db.execute_count(
                "UPDATE owner_goals SET progress=?, mark=?, checked_ts=?, changed_ts=?, state=?, "
                "done_ts=? WHERE id=? AND state='open'",
                (json.dumps(m), mark, now, now, "done" if m["done"] else "open",
                 now if m["done"] else None, r["id"])):
            continue
        moved.append(r["id"])
        if m["done"]:
            got.append(r["id"])
            _log(db, r["id"], r["text"])
    if not failed:                                # a goal that could not be read is read again next time
        db.kv_set(CURSOR, str(seq))
    return {"looked": len(rows), "moved": moved, "reached": got}
