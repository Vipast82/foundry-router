"""Standing orders for the watching Owner: "when S-5 is done, pause S-6, then start the next three" (step 9 C).

One condition and up to six steps, made only of the acts that are switched on for the project (owner_acts.py). The
form is filled by hand, or by one call of a picked model from a person's own words. Code checks every field, names
every sprint, and says the order back in its own words. Nothing counts before a person's yes to exactly those words.

From then on no model has a part in it. `tick` runs with the router's minute: it waits for the condition, which is
written down once it came true, and then does one step at a time, each through the same gate as any act. Waiting for
a slot, a seat or a free model is no failure. What fails stops the order, and it asks. An order ends by its date,
14 days at most. What it paused stays paused until then, and after that a person is asked whether it goes on.

Each act has a number made of the order, its place in it and the try, and stands in `owner_acts` before it is sent. The
gate does a step once: after a restart, or with an older database, the same number gets the answer it had. Only a
person's "Try again", and a step that had to wait, are a new try. Before each step the key or the account that gave the
order is looked at again: it must still count as a person's, be set as it was at the yes, and may write in the project.

When the router's database was put back to an older copy, every open order stops and asks (`put_back`): what was ended or
answered since is not in it. Every change is counted in the database and in a small file beside it, so a copy that somebody
put back by hand shows too."""
from __future__ import annotations

import datetime
import json
import logging
import secrets
import threading
from pathlib import Path
from typing import Any, Optional

from . import owner_acts as OA
from . import owner_watch as OW
from .chat_engine import ChatError, _json_block

log = logging.getLogger("foundry.owner_orders")

STEPS, NAMED, OPEN_MOST = 6, 5, 10
DAYS, DAYS_MOST = 7, 14
AGAIN_S, ENDING_S = 300, 900             # between two tries of what has to wait; how long an end waits for an act
OPEN = ("waits", "runs", "stuck")
NOT_ANY_MORE = "who gave it may not say yes any more"
PUT_BACK = "the router went back to an older copy of its database, so it asks whether this order still holds"
COUNT = "owner_orders.count"             # the file beside the database
_LOCK = threading.RLock()
SCHEMA = [
    """CREATE TABLE IF NOT EXISTS owner_orders (
      id INTEGER PRIMARY KEY AUTOINCREMENT, ref TEXT UNIQUE, project TEXT, cond TEXT, says TEXT, acts TEXT,
      status TEXT, why TEXT DEFAULT '', by_who TEXT, by_way TEXT, by_ts REAL, until_ts REAL, met_ts REAL,
      retry_ts REAL DEFAULT 0, ending TEXT DEFAULT '', end_ts REAL, by_looks TEXT DEFAULT '')""",
    "CREATE INDEX IF NOT EXISTS idx_owner_orders ON owner_orders(project, status)",
    "CREATE TABLE IF NOT EXISTS owner_orders_count (one INTEGER PRIMARY KEY, n INTEGER)",
    "INSERT OR IGNORE INTO owner_orders_count VALUES (1, 0)",
]


def ensure(db) -> None:
    for sql in SCHEMA:
        db.execute(sql)


def _there(db) -> bool:
    return bool(db.query_one("SELECT 1 AS x FROM sqlite_master WHERE name='owner_orders'"))


def _file(db) -> Optional[Path]:
    p = Path(str(getattr(db, "path", "") or ""))
    return p.parent / COUNT if p.is_file() else None


def _counted(db) -> None:
    """One more change: in the database first, so the file is never ahead of it."""
    from .update_copy import _write
    db.execute("UPDATE owner_orders_count SET n=n+1")
    try:
        f = _file(db)
        if f:
            _write(f, str(db.query_one("SELECT n FROM owner_orders_count")["n"]))
    except OSError:
        log.exception("the number of changes to the standing orders was not written")


def started(svc) -> None:
    """At the router's start. A file that is ahead of the database: an older copy was put back."""
    if not _there(svc.db):
        return
    ensure(svc.db)
    try:
        f = _file(svc.db)
        ahead = bool(f) and int(f.read_text(encoding="utf-8")) > svc.db.query_one("SELECT n FROM owner_orders_count")["n"]
    except (OSError, ValueError):
        return                                   # no such file: nothing is known, and nothing stops
    if ahead:
        put_back(svc)


def put_back(svc) -> None:
    """The database is an older copy: every open order stops and asks. (A restore says so itself: access_kept.apply.)"""
    if not _there(svc.db):
        return
    ensure(svc.db)
    with _LOCK:
        for r in svc.db.query("SELECT id FROM owner_orders WHERE status != 'over' AND ending='' ORDER BY id"):
            o = _get(svc.db, r["id"])
            for a in o["acts"]:
                if a["st"] == "sent":
                    _drop(svc.db, a["ref"], "the router went back to an older copy of its database")
                    a["st"] = ""
            _stuck(svc, o, PUT_BACK)
        _counted(svc.db)


def user_gone(db, user: str) -> None:
    if _there(db):
        db.execute("UPDATE owner_orders SET by_who='user:', status=CASE WHEN status='over' THEN 'over' ELSE 'stuck' END, "
                   "why=CASE WHEN status='over' THEN why ELSE 'who gave it is no user any more' END WHERE by_who IN (?,?)",
                   (user, f"user:{user}"))


def project_gone(db, pid: str) -> None:
    if _there(db):
        db.execute("DELETE FROM owner_orders WHERE project=?", (pid,))


# ------------------------------------------------------------------------------- the form

def _when(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%d %B %Y, %H:%M UTC").lstrip("0")


def _and(names: list) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _line(s: dict) -> str:
    """One step in words made by code."""
    x = _and(s["sprints"])
    return {"pause": f"pause {x}, until the order ends", "resume": f"let {x} go on", "unblock": f"try {x} again",
            "start": f"start {x} on {s['slot'] or ('a free slot' if len(s['sprints']) == 1 else 'free slots')}",
            "reorder": f"move {x} before {s['before']} in the queue", "move": f"move the track of {x} to {s['slot']}",
            "note": f"give the next session of {x} this note: \"{s['text']}\""}[s["do"]]


def _int(v: Any, least: int, most: int, what: str) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or not least <= v <= most:
        raise ChatError(f"{what} must be a whole number from {least} to {most}")
    return v


def _known(v: Any, allowed: set, where: str) -> dict:
    if not isinstance(v, dict):
        raise ChatError(f"{where} is not filled in")
    odd = sorted(str(k)[:40] for k in set(v) - allowed)
    if odd:
        raise ChatError(f"{where}: not known here: {', '.join(odd[:5])}")
    return v


def check(svc, pid: str, form: Any) -> dict:
    """The form as it will be kept, with every sprint by its name, and what the order says. Refuses, with the word
    it does not understand, whatever does not fit; it never guesses."""
    from . import owner_compare as OC
    db, now, cfg = svc.db, svc.control.clock(), OW.setting(svc, pid)
    if not (cfg.enabled and cfg.orders):
        raise ChatError("standing orders are switched off for this project", "off", 409)
    f = _known(form, {"when", "steps", "days"}, "the order")
    rows = {r["task_id"].lower(): r for r in db.query("SELECT task_id, state FROM cc_tasks WHERE project_id=?", (pid,))}
    slots = OC._names(db, pid, OW.coordinator(svc.control, pid))["slots"]

    def sprint(v: Any, where: str, over: bool = False) -> str:
        r = rows.get(str(v or "").strip().lower())
        if r is None:
            raise ChatError(f"{where}: {OW._s(v, 60) or 'no sprint'} is no sprint of this project")
        if r["state"] in OW.FINISHED and not (over and r["state"] == "COMPLETE"):
            raise ChatError(f"{where}: {r['task_id']} is {r['state']}")
        return r["task_id"]

    w = _known(f.get("when"), {"kind", "sprint", "at"}, "When")
    kind, cond = w.get("kind"), {"kind": w.get("kind"), "sprint": "", "at": 0}
    if kind in ("done", "stopped"):
        cond["sprint"] = sprint(w.get("sprint"), "When", over=kind == "done")
        begins = f"When {cond['sprint']} is done and merged" if kind == "done" else f"When {cond['sprint']} has stopped"
    elif kind == "time":
        at = w.get("at")
        if isinstance(at, bool) or not isinstance(at, (int, float)) or not now - 60 <= at <= now + DAYS_MOST * 86400:
            raise ChatError(f"When: the time must lie within the next {DAYS_MOST} days")
        cond["at"], begins = int(at), f"On {_when(at)}"
    else:
        raise ChatError("When: it is not clear what the order waits for. A sprint is done, a sprint has stopped, or a time")
    days = _int(f.get("days", DAYS), 1, DAYS_MOST, "Days")
    if cond["at"] > now + days * 86400:
        raise ChatError("the order would end before that time: give it more days")

    got = f.get("steps")
    if not isinstance(got, list) or not 1 <= len(got) <= STEPS:
        raise ChatError(f"an order has 1 to {STEPS} steps")
    steps, taken = [], {cond["sprint"]}          # "the next" are none that the order names before
    for n, s in enumerate(got, 1):
        here = f"Step {n}"
        s = _known(s, {"do", "sprints", "next", "running", "before", "slot", "text"}, here)
        do = s.get("do")
        if do not in OA.ACTS:
            raise ChatError(f"{here}: {OW._s(do, 60) or 'nothing'} is not something the Owner may do")
        if do not in OA.on(cfg):
            raise ChatError(f"{here}: \"{OA.ACTS[do]}\" is switched off. Switch it on under What it may do first")
        names = s.get("sprints") or []
        if not isinstance(names, list) or len(names) > NAMED:
            raise ChatError(f"{here}: at most {NAMED} sprints")
        ids = list(dict.fromkeys(sprint(x, here) for x in names))
        if s.get("next"):
            if do != "start" or ids:
                raise ChatError(f"{here}: \"the next\" goes with start alone, without names")
            n_ = _int(s["next"], 1, NAMED, f"{here}: how many to start")
            wait = [x for x in OC._waiting(db, pid) or [] if x not in taken]
            if len(wait) < n_:
                raise ChatError(f"{here}: only {len(wait)} sprints wait in the main line of the queue")
            ids = wait[:n_]
        if s.get("running"):
            if do != "pause" or ids:
                raise ChatError(f"{here}: \"what runs now\" goes with pause alone, without names")
            ids = sorted(r["task_id"] for r in rows.values() if r["state"] in ("IMPLEMENTING", "CHANGES_REQUIRED"))
            if not 1 <= len(ids) <= NAMED:
                raise ChatError(f"{here}: {len(ids)} sprints run now; name 1 to {NAMED}")
        if not ids:
            raise ChatError(f"{here}: it does not say which sprint")
        taken |= set(ids)
        one = {"do": do, "sprints": ids, "before": "", "slot": "", "text": ""}
        if s.get("slot"):
            one["slot"] = slots.get(OC._slot(str(s["slot"]))) or ""
            if not one["slot"] or do not in ("start", "move"):
                raise ChatError(f"{here}: {OW._s(s['slot'], 40)} is no slot of this project" if not one["slot"] else
                                f"{here}: a slot goes with start and with moving a track")
        if (do == "move" and not one["slot"]) or (one["slot"] or do == "reorder") and len(ids) != 1:
            raise ChatError(f"{here}: " + ("it does not say to which slot" if len(ids) == 1 else "name one sprint only"))
        if s.get("before") or do == "reorder":
            one["before"] = sprint(s.get("before"), here)
            if do != "reorder" or one["before"] == ids[0]:
                raise ChatError(f"{here}: \"before\" goes with a move in the queue, and names another sprint")
        if s.get("text") or do == "note":
            one["text"] = " ".join(str(s.get("text") or "").split())
            if do != "note" or not 1 <= len(one["text"]) <= 400:
                raise ChatError(f"{here}: a note has 1 to 400 characters, and only a note has words")
        steps.append(one)
    says = [f"{begins}:", *(f"{i}. {_line(s)[0].upper()}{_line(s)[1:]}." for i, s in enumerate(steps, 1)),
            f"One after the other. It ends when all is done, and after {days} day{'s' if days > 1 else ''} at the latest."]
    so = ""
    try:
        so = _met(svc, pid, cond, now)
    except ChatError as e:
        raise ChatError(f"When: {e}") from None
    return {"form": {"when": cond, "steps": steps, "days": days}, "says": says, "at_once": so == ""}


def give(svc, pid: str, form: Any, says: Any, by: dict) -> None:
    """A person's yes to an order, in the very words that were shown. `by`: from owner_acts.person."""
    got, db, now = check(svc, pid, form), svc.db, svc.control.clock()
    if says != got["says"]:
        raise ChatError("the order reads otherwise now: look at it again", "stale", 409)
    looks = OA.stands(svc, pid, by)
    if not looks:
        raise ChatError("this sign-in may not give an order in this project", "person_only", 403)
    acts = [{"n": n, "act": s["do"], "target": x, "before": s["before"], "slot": s["slot"], "text": s["text"],
             "st": "", "ref": "", "said": ""} for n, s in enumerate(got["form"]["steps"], 1) for x in s["sprints"]]
    with _LOCK:
        OA.ensure(db)
        ensure(db)
        if (db.query_one("SELECT COUNT(*) AS n FROM owner_orders WHERE project=? AND status != 'over'", (pid,))
                or {})["n"] >= OPEN_MOST:
            raise ChatError(f"{OPEN_MOST} orders are open already: end one first", "too_many", 409)
        db.execute("INSERT INTO owner_orders (ref, project, cond, says, acts, status, by_who, by_way, by_ts, until_ts, "
                   "by_looks) VALUES (?,?,?,?,?,'waits',?,?,?,?,?)",
                   (secrets.token_hex(8), pid, json.dumps(got["form"]["when"]), json.dumps(got["says"]), json.dumps(acts),
                    by["name"], by["way"], now, now + got["form"]["days"] * 86400, looks))
        _counted(db)
    db.log_event("info", "owner_watch", f"{pid}: a standing order of {by['name']}: {' '.join(got['says'])}"[:900])


# ------------------------------------------------------------------------------- the order runs

def _met(svc, pid: str, cond: dict, now: float) -> str:
    """"" = what the order waits for is so; else what is missing. Raises when it can never be."""
    db, tid = svc.db, cond["sprint"]
    if cond["kind"] == "time":
        return "" if now >= cond["at"] else f"it waits for {_when(cond['at'])}"
    t = OA._task(db, pid, tid)
    st = t.get("state")
    if not st or st == "CANCELLED":
        raise ChatError(f"{tid} " + ("was cancelled" if st else "is gone") + ", so what the order waits for does not come")
    if cond["kind"] == "stopped":
        if st == "COMPLETE":
            raise ChatError(f"{tid} is COMPLETE, so what the order waits for does not come")
        since = (db.query_one("SELECT ts FROM cc_transitions WHERE project_id=? AND task_id=? ORDER BY src_id DESC LIMIT 1",
                              (pid, tid)) or {}).get("ts")
        for_s = OW.setting(svc, pid).stopped_minutes * 60        # (a stop that heals by itself is none)
        return "" if st in OA.STOPPED and now - float(since or now) >= for_s else f"it waits until {tid} has stopped"
    if st != "COMPLETE":
        return f"it waits until {tid} is done"
    co = OW.coordinator(svc.control, pid)
    if not co.get("fresh"):
        return "the coordinator does not answer"
    for k in (co.get("tracks") or {}).get("tracks") or []:
        if isinstance(k, dict) and tid in [s.get("task_id") for s in k.get("sprints") or [] if isinstance(s, dict)]:
            if k.get("state") in ("planned", "running", "merging"):
                return f"{tid} is done; it waits until its track {k.get('name')} is merged"
            if k.get("state") in ("failed", "stopped"):
                raise ChatError(f"{tid} is done, but its track {k.get('name')} is {k['state']} and not merged")
    return ""


def _put(db, o: dict, **more) -> None:
    o.update(more)
    db.execute("UPDATE owner_orders SET acts=?, status=?, why=?, met_ts=?, retry_ts=?, ending=?, end_ts=?, by_who=?, "
               "by_way=?, by_looks=? WHERE id=?", (json.dumps(o["acts"]), o["status"], o["why"], o["met_ts"], o["retry_ts"],
                                       o["ending"], o["end_ts"], o["by_who"], o["by_way"], o["by_looks"], o["id"]))
    _counted(db)


def _get(db, i: Any, pid: str = "") -> Optional[dict]:
    o = db.query_one("SELECT * FROM owner_orders WHERE id=? AND (?='' OR project=?)", (i, pid, pid))
    return {**o, "acts": OA._uj(o["acts"], []), "cond": OA._uj(o["cond"], {}), "says": OA._uj(o["says"], [])} if o else None


def _alert(o: dict) -> str:
    return f"owner_order:{o['project']}:{o['ref']}"


def _stuck(svc, o: dict, why: str) -> None:
    _put(svc.db, o, status="stuck", why=why)
    svc.control.raise_alert(_alert(o), "watch", "info", "A standing order stopped", f"{why}. Try again, leave the step "
                            "out or end the order: on the Owner's card, Automation, Status.", {"project_id": o["project"]})


def tick(svc, now: float) -> None:
    """Once a minute, without a model. Nothing when there never was an order."""
    if _there(svc.db):
        _all(svc, now)
    with _LOCK:
        _ask(svc, now)


def _all(svc, now: float) -> None:
    for r in svc.db.query("SELECT id, project FROM owner_orders WHERE status != 'over' ORDER BY id"):
        try:
            with _LOCK:
                _go(svc, r["id"], now)
        except Exception:                                        # noqa: BLE001
            log.exception("a standing order of %s could not go on", r["project"])
    keep = {pid: c.keep_days for pid, c in OW.settings(svc).items()}
    for r in svc.db.query("SELECT DISTINCT project FROM owner_orders WHERE status='over'"):
        svc.db.execute("DELETE FROM owner_orders WHERE project=? AND status='over' AND end_ts < ?",
                       (r["project"], now - keep.get(r["project"], 90) * 86400))


def _go(svc, i: int, now: float) -> None:
    o, db = _get(svc.db, i), svc.db
    if not o or o["status"] == "over":
        return
    pid, cfg = o["project"], OW.setting(svc, o["project"])
    cur = next((a for a in o["acts"] if a["st"] not in ("done", "out")), None)
    if cur and cur["st"] == "sent":
        OA._refresh(svc, pid)
        if o["ending"] or now > o["until_ts"]:
            _drop(db, cur["ref"])
        r = db.query_one("SELECT o.status, o.said, o.by_ts, a.result FROM owner_acts o LEFT JOIN cc_actions a ON "
                         "a.idem_key='owner-act-' || o.ref WHERE o.ref=?", (cur["ref"],))
        if r and r["status"] == "sent":
            if not (o["ending"] or now > o["until_ts"]) or now - float(r["by_ts"] or 0) < ENDING_S:
                return
        elif r and r["status"] in ("refused", "lost"):
            said, cur["st"] = r["said"] or "it was not done", ""
            # (one that never reached the gate, or that has to wait there, is tried again)
            if r["status"] != "lost" and not (OA._uj(r["result"], {}) or {}).get("wait"):
                cur["said"] = said
                _stuck(svc, o, f"Step {cur['n']}, {cur['target']}: {said}")
            else:
                cur["try"] = int(cur.get("try") or 0) + (r["status"] != "lost")      # (what was lost keeps its number)
                _put(db, o, why=f"Step {cur['n']}, {cur['target']}: {said}", retry_ts=now + AGAIN_S)
        elif r:
            cur.update(st="done", said=r["said"] or "")
            _put(db, o, why="", retry_ts=0)
        else:                                    # written down, but the router stopped before it was sent
            cur["st"] = ""
            _put(db, o)
    if o["ending"] or now > o["until_ts"]:
        return _over(svc, o, o["ending"] or "its last day is over", now)
    if o["status"] == "stuck":
        return
    if not (cfg.enabled and cfg.orders):
        return _stuck(svc, o, "standing orders are switched off")
    if OA.stopped(db, pid):
        return _put(db, o, why="Stop acting is pressed, so it waits")
    if not o["by_looks"] or OA.stands(svc, pid, {"name": o["by_who"], "way": o["by_way"]}) != o["by_looks"]:
        return _stuck(svc, o, NOT_ANY_MORE)
    if o["status"] == "waits":
        try:
            why = _met(svc, pid, o["cond"], now)
        except ChatError as e:
            return _stuck(svc, o, str(e))
        if why:
            return _put(db, o, why=why) if why != o["why"] else None
        _put(db, o, status="runs", why="", met_ts=now)           # once true, it stays true
    while True:
        cur = next((a for a in o["acts"] if a["st"] not in ("done", "out")), None)
        if cur is None:
            return _over(svc, o, "all is done", now)
        if now < float(o["retry_ts"] or 0):
            return
        what, text, f, source = _next(svc, pid, cfg, cur)
        here = f"Step {cur['n']}, {cur['target']}: {text}"
        if what == "stuck":
            return _stuck(svc, o, here)
        if what == "wait":
            return _put(db, o, why=here, retry_ts=now + 60)
        if what == "done":
            cur.update(st="done", said=text)
            _put(db, o, why="")
            continue
        return _send(svc, o, cur, f, source, now)


def _next(svc, pid: str, cfg, a: dict) -> tuple:
    """(go | done | wait | stuck, why, what the gate must still find, the coordinator): one act, as things are now."""
    db, act, tid = svc.db, a["act"], a["target"]
    if act not in OA.on(cfg):
        return "stuck", f"\"{OA.ACTS[act]}\" is switched off", {}, ""
    t = OA._task(db, pid, tid)
    st, track = t.get("state"), ((OA._uj(t.get("data"), {}) or {}).get("queue") or {}).get("track")
    if not st or st == "CANCELLED":
        return "stuck", "it was cancelled" if st else "it is no sprint of this project any more", {}, ""
    so = ("it is complete already" if st in OW.FINISHED else
          "it is paused already" if act == "pause" and st == "PAUSED" else
          "it has stopped already" if act == "pause" and st in OA.STOPPED else
          "it has begun already" if act == "start" and (track or st not in ("QUEUED", "READY")) else
          "it is not paused" if act == "resume" and st != "PAUSED" else
          "it has not stopped" if act == "unblock" and st not in OA.STOPPED else "")
    if so:
        return "done", so, {}, ""
    source, no = OA._source(svc, pid, act, True)
    if no:
        return "wait", no, {}, ""
    f = {"state": st, "move": OA._move(db, pid, tid), "stretch": [], "seen_slot": ""}
    if act == "pause" and OA._unfit(act, t):
        return "wait", f"it is {st}: a check, a review or its end is not broken off", {}, ""
    if act == "reorder":
        f["stretch"], _, no = OA._stretch(db, pid, tid, a["before"])
        if no:
            return ("done" if no.endswith("already") else "stuck"), no, {}, ""
    if act == "move":
        f["seen_slot"] = OA._slot_of(svc, pid, tid)
        if not track:
            return "stuck", "it is on no track", {}, ""
        if f["seen_slot"] == a["slot"]:
            return "done", f"its track is on {a['slot']} already", {}, ""
    return "go", "", f, source


def _send(svc, o: dict, a: dict, f: dict, source: str, now: float) -> None:
    db = svc.db
    a.update(st="sent", ref=f"{o['ref']}-{o['acts'].index(a) + 1}-{a.get('try') or 0}", said="")
    _put(db, o, why="", retry_ts=0)              # first here: a row that is missing was never sent
    db.execute("INSERT OR REPLACE INTO owner_acts (ref, project, act, target, before, stretch, text, state, move, ts, status, "
               "by_who, by_way, by_ts, slot, seen_slot, step) VALUES (?,?,?,?,?,?,?,?,?,?,'sent',?,?,?,?,?,?)",
               (a["ref"], o["project"], a["act"], a["target"], a["before"], json.dumps(f["stretch"]), a["text"],
                f["state"], f["move"], now, o["by_who"], o["by_way"], now, a["slot"], f["seen_slot"], o["ref"]))
    r = db.query_one("SELECT * FROM owner_acts WHERE ref=?", (a["ref"],))
    OA._send(svc, r, {**OA._payload(r), "yes": {"name": o["by_who"], "way": o["by_way"]}}, source, OA.ACTOR,
             "action_id", OA.says(r).rstrip("?") + f" (standing order of {o['by_who']})")


def _drop(db, ref: str, said: str = "the order was ended") -> None:
    """An act that no coordinator has fetched is not done any more."""
    db.execute("UPDATE owner_acts SET status='lost', said=? WHERE ref=? AND status='sent' AND "
               "NOT EXISTS (SELECT 1 FROM cc_actions a WHERE a.idem_key='owner-act-' || owner_acts.ref AND a.status != 'accepted')",
               (said, ref))


def _over(svc, o: dict, why: str, now: float) -> None:
    """The order ends. What it paused stays so, and a person is asked about each."""
    _put(svc.db, o, status="over", why=why, end_ts=now)
    svc.control._resolve(_alert(o), why)
    svc.db.log_event("info", "owner_watch", f"{o['project']}: a standing order of {o['by_who']} is over: {why}")
    _ask(svc, now)


def held(db) -> list:
    """[(project, sprint, the order's number)]: what standing orders keep paused, as the coordinator reports it."""
    return [(t["project_id"], t["task_id"], ref) for t in db.query(
        "SELECT project_id, task_id, data FROM cc_tasks WHERE state='PAUSED' AND data LIKE '%owner-watch:order:%' "
        "ORDER BY project_id, task_id") for ref in [OA.order_of(t)] if ref]


def _ask(svc, now: float) -> None:
    """Asks for each sprint that is paused by an order that is over, or that is not known here: may it go on? It goes
    by what the sprint says itself, whatever became of the step."""
    db = svc.db
    for pid, tid, step in held(db):
        o = db.query_one("SELECT status, why FROM owner_orders WHERE ref=?", (step,)) if _there(db) else None
        if o and o["status"] != "over":
            continue
        OA.ensure(db)
        t, move = OA._task(db, pid, tid), OA._move(db, pid, tid)
        r = db.query_one("SELECT status, move, COALESCE(done_ts, 0) AS ts FROM owner_acts WHERE project=? AND step=? AND "
                         "act='resume' AND target=? ORDER BY id DESC LIMIT 1", (pid, step, tid))
        # (a no holds; what was let go on a moment ago is not reported yet; a yes that came to nothing is asked again)
        if r and (r["status"] in ("asks", "sent", "no") or now - r["ts"] < AGAIN_S or
                  r["status"] not in ("refused", "lost", "gone") and r["move"] == move):
            continue
        why, ref = f"The order is over: {o['why']}." if o else "The order is not known here any more.", secrets.token_hex(12)
        db.execute("INSERT INTO owner_acts (ref, project, act, target, state, move, ts, status, step, why) VALUES "
                   "(?,?,'resume',?,?,?,?,'asks',?,?)", (ref, pid, tid, t["state"], move, now, step, why))
        svc.control.raise_alert(OA._alert(pid, ref), "watch", "info", f"{tid}: the Owner asks",
                                f"{why} {OA.says({'act': 'resume', 'target': tid, 'step': step})} Yes or no: on the Owner's "
                                "card, Automation, Status.", {"project_id": pid, "task_id": tid})


def answer(svc, pid: str, i: Any, do: str, by: dict) -> None:
    """Try again, leave the step out, or end it. `by` has a name only for the first two: they are a new yes."""
    now, db = svc.control.clock(), svc.db
    with _LOCK:
        o = _get(db, i, pid) if type(i) is int and _there(db) else None
        if not o:
            raise ChatError("no such order", "not_found", 404)
        if o["status"] == "over":
            raise ChatError("this order is over", "stale", 409)
        if do == "end":
            _put(db, o, ending=f"{by['name']} ended it")
            return _go(svc, o["id"], now)
        cur = next((a for a in o["acts"] if a["st"] not in ("done", "out")), None)
        if o["status"] != "stuck" or do == "out" and (cur is None or not o["met_ts"]):
            raise ChatError("there is nothing to answer: the order goes on by itself", "stale", 409)
        looks = OA.stands(svc, pid, by)
        if not looks:
            raise ChatError("this sign-in may not let an order go on in this project", "person_only", 403)
        if do == "out":
            cur["st"] = "out"
        elif cur:
            cur["try"] = int(cur.get("try") or 0) + 1
        svc.control._resolve(_alert(o), f"answered by {by['name']}", "answered")
        _put(db, o, status="runs" if o["met_ts"] else "waits", why="", retry_ts=0, by_who=by["name"], by_way=by["way"],
             by_looks=looks)


def told(svc, pid: str, plain: bool) -> list:
    """The open orders in lines, for the chat with the Owner."""
    if not _there(svc.db):
        return []
    return [f"- A standing order of {o['by']}: {' '.join(o['says'])} " + {
        "waits": "It has not begun", "runs": f"Done: {sum(a['st'] == 'done' for a in o['acts'])} of {len(o['acts'])}",
        "stuck": "It stopped, and a person must answer it on the page"}[o["status"]] + (f": {o['why']}" if o["why"] else "") + "."
            for o in (view(svc, pid, plain) or {}).get("orders") or [] if o["status"] != "over"]


def asks(svc, pid: str, plain: bool) -> list:
    """Orders that wait for a person, for the Overview's small card."""
    return [] if not _there(svc.db) else [
        {"task": "", "text": "A standing order stopped" + ("." if plain else f": {r['why']}")} for r in svc.db.query(
            "SELECT why FROM owner_orders WHERE project=? AND status='stuck' ORDER BY id", (pid,))]


def view(svc, pid: str, plain: bool) -> Optional[dict]:
    """The orders on the card and in the drawer. None = there never was one, and they are off."""
    db, cfg = svc.db, OW.setting(svc, pid)
    on = bool(cfg.enabled and cfg.orders)
    rows = [_get(db, r["id"]) for r in db.query(
        "SELECT id FROM owner_orders WHERE project=? ORDER BY status='over', id DESC LIMIT 20", (pid,))] if _there(db) else []
    if not rows and not on:
        return None
    out = []
    for o in rows:
        cur = next((a for a in o["acts"] if a["st"] not in ("done", "out")), None)
        # (the coordinator's reason can name a subscription)
        why = o["why"] if not plain or o["why"] in (PUT_BACK, NOT_ANY_MORE) or not o["met_ts"] or o["status"] == "over" else \
            f"Step {cur['n']}, {cur['target']}, " + ("could not be done" if o["status"] == "stuck" else "waits") \
            if o["why"] and cur else ""
        out.append({"id": o["id"], "says": o["says"], "status": o["status"], "why": why, "by": o["by_who"], "ts": o["by_ts"],
                    "until": o["until_ts"], "end": o["end_ts"], "can_leave_out": o["status"] == "stuck" and bool(o["met_ts"] and cur),
                    "acts": [{k: a[k] for k in ("n", "act", "target", "st")} | {"said": "" if plain else a["said"]}
                             for a in o["acts"]]})
    return {"on": on, "orders": out, "may": [{"act": a, "name": OA.ACTS[a]} for a in OA.on(cfg)] if on else []}


# ------------------------------------------------------------------------------- a person's words into the form

FORM = {"type": "object", "required": ["when", "steps", "days", "unclear"], "additionalProperties": False, "properties": {
    "when": {"type": "object", "required": ["kind", "sprint", "at"], "additionalProperties": False, "properties": {
        "kind": {"type": "string", "enum": ["done", "stopped", "time", "unclear"]}, "sprint": {"type": "string"},
        "at": {"type": "string"}}},
    "steps": {"type": "array", "maxItems": STEPS, "items": {
        "type": "object", "required": ["do", "sprints", "next", "running", "before", "slot", "text"],
        "additionalProperties": False, "properties": {
            "do": {"type": "string", "enum": [*OA.ACTS, "something else"]},
            "sprints": {"type": "array", "items": {"type": "string"}, "maxItems": NAMED}, "next": {"type": "integer"},
            "running": {"type": "boolean"}, "before": {"type": "string"}, "slot": {"type": "string"},
            "text": {"type": "string"}}}},
    "days": {"type": "integer"}, "unclear": {"type": "string"}}}


def _asked(svc, pid: str, text: str, now: datetime.datetime) -> list:
    from . import owner_compare as OC
    slots = OC._names(svc.db, pid, OW.coordinator(svc.control, pid))["slots"]
    ids = [r["task_id"] for r in svc.db.query("SELECT task_id FROM cc_tasks WHERE project_id=? AND state NOT IN "
                                              "('COMPLETE','CANCELLED') ORDER BY task_id LIMIT 300", (pid,))]
    return [{"role": "system", "content":
             "You write a person's order into a form. You carry nothing out. Use only what the person says; when a word "
             "can mean two things, or something does not fit the form, say so in \"unclear\" in one sentence, in the "
             "person's language, and leave the rest empty. Otherwise \"unclear\" is empty.\n"
             "when.kind: done (a sprint is finished), stopped (a sprint is blocked or failed), time (at = date and time as "
             "ISO 8601). steps, in the person's order, \"do\": " + "; ".join(f"{k} = {v}" for k, v in OA.ACTS.items()) +
             ". Anything else is \"something else\". \"next\": a number, only for \"start the next N\", else 0. "
             "\"running\": true only for \"pause what runs now\". \"text\": the words of a note, exactly as the person wrote "
             f"them. \"days\": after how many days it ends; {DAYS} when nothing is said.\n"
             f"Sprints: {', '.join(ids) or 'none'}. Slots: {', '.join(slots.values()) or 'none'}. "
             f"Now it is {now.isoformat(timespec='minutes')}. Answer with the one JSON object only."},
            {"role": "user", "content": text}]


async def read(svc, pid: str, text: Any, zone: Any = 0) -> dict:
    """A person's words as a checked form: one call, to the first picked model that can answer. Nothing is kept and
    nothing begins."""
    import asyncio
    from . import client_auth, owner_chat, request_context
    from .budget import is_paid
    from .usage_stop import KEEPS_TO_STOP
    cfg = OW.setting(svc, pid)
    if not (cfg.enabled and cfg.orders):
        raise ChatError("standing orders are switched off for this project", "off", 409)
    text = " ".join(str(text or "").split())
    if not 3 <= len(text) <= 1500:
        raise ChatError("the order has 3 to 1500 characters")
    tz = datetime.timezone(datetime.timedelta(minutes=zone if type(zone) is int and abs(zone) <= 840 else 0))
    KEEPS_TO_STOP.set(True)
    me = {k: v for k, v in client_auth.current().items() if k in owner_chat.WRITER}
    client_auth._client.set({**me, "client_id": owner_chat.CLIENT, "session_key": f"{owner_chat.PERSONA}:{pid}"})
    request_context.route_begin()
    request_context.note_route(persona=owner_chat.PERSONA, queue_class="A")
    routes, none = await asyncio.to_thread(OW.picked, svc, cfg)
    messages = await asyncio.to_thread(_asked, svc, pid, text, datetime.datetime.fromtimestamp(svc.control.clock(), tz))
    why = none

    async def waits() -> None:
        return None
    for backend, model in routes:
        s = (getattr(svc.pool, "backends", None) or {}).get(backend)
        route = (backend, model, s is None or is_paid(s.config))
        try:
            await asyncio.to_thread(owner_chat._may, svc, pid, route)
            res = await OW._ask(svc, *route, messages, True, 1200, {"waits": waits}, FORM)
            got = json.loads(_json_block(res.content or ""))
            break
        except (ValueError, TypeError):
            why = f"{model} gave no form"
        except ChatError as e:
            why = str(e)
        except Exception as e:                                   # noqa: BLE001 (the next one of the list)
            why = f"{model}: {OW._s(e, 200)}"
    else:
        raise ChatError(f"no model could read it: {why}. Fill in the form by hand", "no_model", 409)
    if not isinstance(got, dict) or got.get("unclear"):
        raise ChatError(OW._s((got or {}).get("unclear") if isinstance(got, dict) else "", 300) or "it is not clear", "unclear")
    w = got.get("when")
    if isinstance(w, dict) and w.get("kind") == "time":
        try:
            at = datetime.datetime.fromisoformat(str(w.get("at") or "").replace("Z", "+00:00"))
            w["at"] = int((at if at.tzinfo else at.replace(tzinfo=tz)).timestamp())
        except (ValueError, OverflowError):
            raise ChatError("When: the time is not clear") from None
    elif isinstance(w, dict):
        w.pop("at", None)
    for s in got.get("steps") if isinstance(got.get("steps"), list) else []:
        said = " ".join(str(s.get("text") or "").split()) if isinstance(s, dict) else ""
        if said and said.lower() not in text.lower():
            raise ChatError("the note is not in your own words: write it into the form yourself", "unclear")
    got.pop("unclear", None)
    return await asyncio.to_thread(check, svc, pid, got)
