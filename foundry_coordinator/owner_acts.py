"""The gate of the watching Owner (step 9 B): the one place where something it asked for is done.

The router's Owner (foundry_router/owner_acts.py) sends an action of its own kind, `owner_act`. No page,
key, chat or phone can send that kind. What it may be stands in ACTS and nowhere else: a name that is not in
there is refused, whatever a model, a setting or a text asks for. Nothing in here merges, approves, answers,
cancels, spends a budget, changes a setting or lifts a usage stop. What is in ALONE may come without a yes, when
it says so (`alone`): then the router's switch allowed it, and the limits in here hold.

A sprint that a standing order paused is let go on by that order and by a person, and by no other act. A step of an
order has a number made of the order, its place and the try: once it is done, every try of it gets the same answer.

Before anything is done, the plain facts of the sprint are read again in this store (`untouchable`): a stop,
an open question, a Lead's case, a hold or pause of somebody else. What cannot be read counts as a no. Each
act has a `ref`, and one ref is done once, also when the router's database was put back from a backup; the
limits are counted from the table in here for the same reason.

What the Owner does stands under ACTOR: a model's name for obligations.py, so it can answer no question, and
Foundry's own for the comparison (owner_compare.py), so it never counts as a person.

The payload: {ref, act, target, before, stretch, slot, text, seen: {state, move, slot}, yes, alone, order, undo,
by, keep}. `order`: the standing order this is a step of; a sprint it pauses stays paused until the order ends.
`keep`: the undo of a pause that leaves the sprint paused, as the person's own. `yes`: {"name", "way"}
of the person who said yes to it. `undo`: the ref of the act that `by`, the same kind of pair, takes back. The
router writes these from the sign-in, never from what was sent, and `person` judges them here once more: a yes
with no person behind it is no yes, whoever wrote it.
"""
from __future__ import annotations

import json
import re
from typing import Optional

from . import states as S

KIND, FEATURE = "owner_act", "owner_acts"
MORE = "owner_acts_more"                 # it can pause, start and move as well
ACTOR = "foundry-owner-watch"
ACTS = ("resume", "unblock", "reorder", "note", "pause", "start", "move")
ALONE = ("resume", "reorder", "note", "pause", "start", "move")      # never "unblock"
HOLD = "owner-watch:"                    # who holds a sprint the Owner paused
BY_ORDERS = HOLD + "order:"              # and one that a standing order paused, with the order's own number
NOTE = "internal:owner-note:"            # its notes in the table of operator messages
NOTE_CHARS = 500
PAUSE_HOURS = 4                          # how long a pause from a look lasts
RED = 3                                  # checks that failed in a row before it pauses a sprint by itself
EVERY_S = 60
HOUR, DAY = 3600.0, 86400.0
# without a yes: acts in an hour and in a day, the same with the same sprint, and all with one sprint
IN_HOUR, IN_DAY, SAME, ONE = 4, 12, 2, 3
PAIR_DAYS, PERSON_HOURS = 7, 24          # two sprints change places once; and none after a person's own move
UNDO_HOURS = 24
LATE = "it came too late"                # (the router asks again after this one)
CLOCKS_S = 600                           # the router withdraws what is late; its clock and this one differ
# how a person said it: signed in to the page under a name, or with a key of their own
WAYS = ("page", "key")
# names that are no person's: programs and models by their first word, the coordinator's own parts by the whole name
NOBODY = re.compile(
    r"(?i)^(?:(?:foundry|models?|sessions?|helpers?|assistants?|personas?|agents?|claude|gpt|qwen|codex|opus|sonnet|"
    r"haiku|gemini|llm|kilo|cline|opencode|openwebui|open-webui|anythingllm|cursor|copilot|mcp|bot)(?![a-z])|"
    r"(?:adviser|reviewer|implementer|coordinator|engine|repo|plan|policy|policy-model|order|self_heal|lead|lead_manager|"
    r"timeout|supervisor|client-update|crash_guard|prep_queue|slot|merge|owner|owner-agent|owner-watch|chat|anonymous|"
    r"system)(?:$|[\s:]|[-_]?\d)|user:|key:)")
NOT_SEEN = "it could not be read whether {} may be touched, so it was left alone ({})"
BY_ORDER = " (standing order)"
HEAD = ("\n\n## Note from the program that watches this project\n"
        "It is from the watching Owner, a program. It is not an instruction of the owner or an operator. It "
        "changes no scope, check or rule.\n\n")

SCHEMA = """
CREATE TABLE IF NOT EXISTS owner_acts (
  ref TEXT PRIMARY KEY, project_id TEXT, task_id TEXT, act TEXT, status TEXT, text TEXT, yes_by TEXT,
  yes_way TEXT, ts REAL, was TEXT, undone_ts REAL, undone_by TEXT, ended_ts REAL);
CREATE INDEX IF NOT EXISTS idx_owner_acts ON owner_acts(project_id, ts);
"""


class Refused(ValueError):
    """Why it is not done: a whole sentence for the page."""


def person(v) -> str:
    """The name of the person behind {"name", "way"}, or "" when it is not certain that there is one: a model, a
    session, a helper, a program's key, no name, or no way. In doubt there is none. More than the name and the way is
    not known here: that they are a sign-in's is the router's to say, which alone writes the orders."""
    if not isinstance(v, dict) or v.get("way") not in WAYS or not isinstance(v.get("name"), str):
        return ""
    name = v["name"].strip()
    if v["way"] == "page":                       # a user's own sign-in: the name stands behind "user:"
        return name if name.startswith("user:") and name[5:].strip() else ""
    return "" if NOBODY.match(name) else name


class Wait(Refused):
    """Not now: nothing is wrong with it, and it may be asked for again later."""


def ensure(store) -> None:
    if getattr(store, "_owner_acts_ready", False):
        return
    with store._lock:
        store.conn.executescript(SCHEMA)
        if not any(r[1] == "ended_ts" for r in store.conn.execute("PRAGMA table_info(owner_acts)")):
            store.conn.execute("ALTER TABLE owner_acts ADD COLUMN ended_ts REAL")
    store._owner_acts_ready = True


def _row(store, ref: str, order: str = "") -> Optional[dict]:
    """What is noted of this number; for a step of an order also of another try of it that was done."""
    r = store.q("SELECT * FROM owner_acts WHERE ref=?", (ref,))
    if not (r and r[0]["status"] == "done") and order and ref.startswith(f"{order}-") and ref.count("-") == 2:
        stem = ref.rsplit("-", 1)[0] + "-"
        r = store.q("SELECT * FROM owner_acts WHERE substr(ref, 1, ?)=? AND status='done' LIMIT 1", (len(stem), stem)) or r
    if not r:
        return None
    try:
        was = json.loads(r[0]["was"] or "{}")
    except ValueError:
        was = {}
    return {**r[0], "was": was}


# ---------------------------------------------------------------------------- may this sprint be touched

def untouchable(c, P, tid: str, own_hold: str = "", order: str = "") -> str:
    """Why nothing by itself may touch this sprint now ("" = it may). Plain facts of this store, each asked
    for on its own; what cannot be read is a no. `own_hold`: how the owner of the caller's own hold begins
    (HOLD); a sprint paused under it is not somebody else's, unless a standing order holds it that is not `order`. It says nothing about the project's pause."""
    try:
        return _untouchable(c, c.projects[P.id], tid, own_hold, order)
    except Exception as e:                                       # noqa: BLE001
        return NOT_SEEN.format(tid, type(e).__name__)


def _untouchable(c, P, tid: str, own_hold: str, order: str) -> str:
    from . import progress_limits
    t = c.store.task(P.id, tid)
    if t is None:
        return f"{tid} is not on this project's queue"
    if t["state"] in S.TERMINAL:
        return f"{tid} is {t['state']}"
    d = t.get("data") or {}
    hold = d.get("hold")
    if hold:
        who = str(hold.get("owner") or "") if isinstance(hold, dict) else ""
        if not own_hold or not who.startswith(own_hold):
            return f"{tid} is held by {who or 'somebody else'}"
        if who.startswith(BY_ORDERS) and who != BY_ORDERS + order:
            return f"a standing order holds {tid}"
    elif t["state"] == S.PAUSED:
        return f"{tid} was paused, and not by the Owner"
    if d.get("lc_stop"):
        return f"{tid} was stopped by an answer to a question"
    if d.get("recovery_case") or d.get("lead_trigger") or _case(c.store, P.id, tid):
        return f"the Lead has a case open for {tid}"
    if t["state"] == S.AWAITING_HUMAN or d.get("decision_wait") or d.get("question"):
        return f"{tid} waits for an answer"
    _ = c.obligations                            # its table is there
    open_ = c.store.q("SELECT decision_id FROM decisions WHERE project_id=? AND task_id=? AND status='open' "
                      "LIMIT 1", (P.id, tid))
    if open_ or progress_limits.waits(c, P.id, tid):
        return f"a question about {tid} is open"
    if d.get("auto_heal"):
        return f"{tid} waits for a repair and goes on by itself"
    if d.get("readiness_block"):
        return f"{tid} waits until what it needs is there again"
    if t.get("pause_until") or d.get("usage_hold"):
        return f"{tid} waits for its model and goes on by itself"
    return ""


def _case(store, pid: str, tid: str) -> bool:
    from .lead import OPEN_STATES
    if not store.q("SELECT 1 AS x FROM sqlite_master WHERE type='table' AND name='recovery_cases'"):
        return False
    return bool(store.q("SELECT 1 AS x FROM recovery_cases WHERE project_id=? AND task_id=? AND state IN "
                        f"({','.join('?' * len(OPEN_STATES))}) LIMIT 1", (pid, tid, *OPEN_STATES)))


def last_move(store, pid: str, tid: str) -> int:
    """The number of the sprint's last move: what the router shows as the newest one of its history."""
    r = store.q("SELECT MAX(id) AS n FROM transitions WHERE project_id=? AND task_id=?", (pid, tid))
    return int((r[0]["n"] if r else 0) or 0)


# ---------------------------------------------------------------------------- one act

def carry_out(c, P, a: dict) -> tuple:
    """(status, sentence, result) for the router. The same ref gives the same answer and is done once."""
    p = a.get("payload") or {}
    ref, act, tid = str(p.get("ref") or ""), str(p.get("act") or ""), str(p.get("target") or "")
    store, now = c.store, c.clock()
    try:
        ensure(store)
        if not ref:
            raise Refused("it came without its number")
        old = _row(store, ref, str(p.get("order") or ""))
        if old and (old["act"], old["status"]) == ("pause", "begun"):
            _cut_off(c, c.projects[P.id], old)
            old = _row(store, ref)
        if old:
            return ("applied" if old["status"] == "done" else "failed" if old["status"] == "begun" else
                    "rejected", old["text"] or "outcome uncertain: the coordinator stopped while it did this",
                    {"act": old["act"]})
        if float(a.get("expires_ts") or 0) and now > float(a["expires_ts"]) + CLOCKS_S:
            raise Refused(LATE)
        P = c.projects[P.id]                     # never a track's own
        if p.get("undo"):
            return _take_back(c, P, ref, str(p["undo"]), person(p.get("by")), now, bool(p.get("keep")))
        if act not in ACTS:
            raise Refused(f"{act[:40] or 'nothing'} is not something the Owner may do")
        p = {**p, "who": person(p.get("yes")), "way": (p.get("yes") or {}).get("way") if isinstance(
            p.get("yes"), dict) else ""}
        if p.get("yes") and not p["who"]:
            raise Refused("it is not certain that a person said yes to it")
        if not p["who"]:
            if act not in ALONE or p.get("alone") is not True:
                raise Refused("the Owner does this only after a yes")
            _limits(store, P.id, act, tid, now)
        elif p.get("alone"):
            raise Refused("it says both, that a person said yes and that nobody did")
        why = untouchable(c, P, tid, HOLD if act in ("resume", "note") else "", str(p.get("order") or ""))
        if why:
            raise Refused(why)
        if act != "note" and (store.project(P.id) or {}).get("paused"):
            raise Wait("the project is paused")
        text, was = {"resume": _resume, "unblock": _unblock, "reorder": _reorder, "note": _note, "pause": _pause,
                     "start": _start, "move": _move}[act](c, P, tid, p, ref, now)
    except Refused as e:
        _close(store, ref, "refused", str(e)[:500])
        return "rejected", str(e)[:500], {"act": act[:40], **({"wait": True} if isinstance(e, Wait) else {})}
    except (S.TransitionError, ValueError) as e:
        _close(store, ref, "refused", str(e)[:500])
        return "rejected", str(e)[:500], {"act": act[:40]}
    store.event(P.id, tid, "owner_act", detail={"act": act, "text": text, "ref": ref, "yes": p["who"], "order": str(p.get("order") or ""),
                                                "digest": True})
    return "applied", text, {"act": act, "was": was}


def _limits(store, pid: str, act: str, tid: str, now: float) -> None:
    """Counted here as well as in the router: these are the most, whatever is set there."""
    rows = store.q("SELECT act, task_id, ts FROM owner_acts WHERE project_id=? AND status IN ('done','begun') AND "
                   "ts > ? AND COALESCE(yes_by,'')=''", (pid, now - DAY))
    here = [r for r in rows if r["task_id"] == tid]
    for n, most, what in ((len([r for r in rows if r["ts"] > now - HOUR]), IN_HOUR, "acts in an hour"),
                          (len(rows), IN_DAY, "acts in a day"),
                          (len([r for r in here if r["act"] == act]), SAME, f"times the same with {tid} in a day"),
                          (len(here), ONE, f"acts with {tid} in a day")):
        if n >= most:
            raise Refused(f"its limit is reached: {most} {what}")


def _write(store, ref: str, pid: str, tid: str, act: str, p: dict, now: float, status: str = "begun",
           text: str = "", was: Optional[dict] = None) -> None:
    store.x("INSERT INTO owner_acts (ref, project_id, task_id, act, status, text, yes_by, yes_way, ts, was) VALUES "
            "(?,?,?,?,?,?,?,?,?,?)", (ref, pid, tid, act, status, text, p["who"][:120], p.get("way") or "", now,
                                    json.dumps(was or {})))


def _close(store, ref: str, status: str, text: str) -> None:
    store.x("UPDATE owner_acts SET status=?, text=? WHERE ref=? AND status='begun'", (status, text, ref))


def _as_seen(store, pid: str, tid: str, p: dict) -> dict:
    """The sprint, when it still stands as it did when the Owner looked."""
    t, seen = store.task(pid, tid), p.get("seen") or {}
    if t["state"] != seen.get("state") or last_move(store, pid, tid) != seen.get("move"):
        # (an order looks again and goes on with what it finds)
        raise (Wait if p.get("order") else Refused)(f"{tid} has moved since the Owner looked: it is {t['state']} now")
    return t


def _model_free(c, P, t: dict, session: str = "") -> None:
    """In a usage stop work goes on with the next free model of the sprint's own list. The question is the
    one the engine asks before a session, and so is the answer."""
    from . import usage_hold
    Pt = c.tracks.project_for(P, t)
    why = usage_hold.why(Pt, Pt.profile.persona("implementer", t["task_id"]), t, session)
    if why:
        raise Wait(f"no model of {t['task_id']}'s list is free. {why}"[:500])


def _resume(c, P, tid: str, p: dict, ref: str, now: float) -> tuple:
    t = _as_seen(c.store, P.id, tid, p)
    if t["state"] != S.PAUSED:
        raise Refused(f"{tid} is {t['state']}, not paused")
    _model_free(c, P, t, str((t.get("data") or {}).get("resume_session") or ""))
    with c.store.tx():
        _as_seen(c.store, P.id, tid, p)          # the router was asked in between
        no = untouchable(c, P, tid, HOLD, str(p.get("order") or ""))       # a person's pause changes neither of the two
        if no:
            raise Refused(no)
        _write(c.store, ref, P.id, tid, "resume", p, now)
    after = c.resume(P.id, tid, actor=ACTOR, note="the watching Owner let it go on")
    text = f"{tid} goes on: it is {after['state']}"
    _close(c.store, ref, "done", text)
    return text, {}


OUT_OF = ("over max_task_minutes", "sessions used", "implementation attempts used", "review budget used")


def _unblock(c, P, tid: str, p: dict, ref: str, now: float) -> tuple:
    from . import selfheal
    from .decision_policy import BUDGET_TRIGGERS
    t = _as_seen(c.store, P.id, tid, p)
    if t["state"] not in (S.BLOCKED, S.FAILED):
        raise Refused(f"{tid} is {t['state']}, it has not stopped")
    hist = c.store.history(P.id, tid)
    last = (hist[-1].get("evidence") or {}) if hist else {}
    try:
        stop = selfheal.first_stop(c, P, t, selfheal._episode(hist)[1])
    except Exception as e:                                       # noqa: BLE001
        raise Refused(NOT_SEEN.format(tid, type(e).__name__)) from None
    why = " ".join(str(x or "") for x in (stop["reason"], last.get("reason"), last.get("blocker"), t.get("blocker")))
    if {stop["class"], str(last.get("blocker_class") or "")} & {*BUDGET_TRIGGERS, "task_minutes"} or \
            any(x in why for x in OUT_OF):
        raise Refused(f"{tid} has used what it was given. More of it is the owner's to give")
    _model_free(c, P, t)
    reason = str(stop["reason"] or t.get("blocker") or "no reason is written down")[:400]
    text = f"{tid} is tried again. Its own words when it stopped: {reason}"
    with c.store.tx():
        _as_seen(c.store, P.id, tid, p)
        no = untouchable(c, P, tid)
        if no:
            raise Refused(no)
        _write(c.store, ref, P.id, tid, "unblock", p, now, "done", text)
        c.unblock(P.id, tid, f"tried again by the watching Owner; it had stopped: {reason}", actor=ACTOR, quiet=True)
    return text, {}


def _note(c, P, tid: str, p: dict, ref: str, now: float) -> tuple:
    from .lead import redacted
    text = " ".join(str(p.get("text") or "").split())
    if not text:
        raise Refused("the note is empty")
    if len(text) > NOTE_CHARS:
        raise Refused(f"the note is longer than {NOTE_CHARS} characters")
    try:
        text = redacted(P, text)
    except Exception as e:                                       # noqa: BLE001
        raise Refused(f"it could not be checked for keys, so it was not sent ({type(e).__name__})") from None
    with c.store.tx():
        if any(is_note(m) for m in c.store.pending_operator_messages(P.id, tid)):
            raise Refused(f"a note of the Owner still waits for {tid}'s next session")
        said = f"{tid}'s next session gets the note"
        _write(c.store, ref, P.id, tid, "note", p, now, "done", said)
        # a person's own words, when a standing order of theirs sends them
        who = f"{p['who'].removeprefix('user:')}{BY_ORDER}" if p.get("order") and p["who"] else ACTOR
        c.store.add_operator_message(NOTE + ref, P.id, tid, "", "task", "next_session", who, text)
    return said, {}


def is_note(m: dict) -> bool:
    return str(m.get("action_id") or "").startswith(NOTE)


def note_section(notes: list) -> tuple:
    """(the Owner's own notes under a heading that says what they are, the operator's messages)."""
    mine = [n for n in notes if is_note(n)]
    if not mine:
        return "", notes
    own = [str(n["text"]) for n in mine if not str(n.get("actor") or "").endswith(BY_ORDER)]
    out = HEAD + "\n\n".join(own) + "\n" if own else ""
    for n in mine:
        if str(n.get("actor") or "").endswith(BY_ORDER):
            out += f"\n\n## Note from {n['actor'].removesuffix(BY_ORDER)}, sent by a standing order\n{n['text']}\n"
    return out, [n for n in notes if not is_note(n)]


# ---------------------------------------------------------------------------- the order of the queue

def waiting(c, P) -> list:
    """The sprints of the main line that have not begun, in the order of the queue. (Those on a track go by
    the track's order, and one that has begun goes by when it did.)"""
    out = []
    for q in c.store.queue(P.id):
        t = c.store.task(P.id, q["task_id"])
        if t and not q.get("track") and t["state"] in (S.QUEUED, S.READY):
            out.append(q["task_id"])
    return out


def _begun(t: dict) -> bool:
    return bool(t.get("started_ts") or t.get("sessions") or (t.get("data") or {}).get("queue_ts"))


def _needs(c, P, tid: str, seen: Optional[set] = None) -> set:
    """Every sprint this one needs first, also through others: from the queue and from its plan, without those
    a person took out. A plan that cannot be read raises."""
    seen = set() if seen is None else seen
    t, q = c.store.task(P.id, tid), c.store.queue_entry(P.id, tid)
    if t is None or q is None or t["state"] in S.TERMINAL:
        return seen
    dropped = set((t.get("data") or {}).get("deps_dropped") or [])
    for d in [*q["deps"], *(x for x in P.adapter.describe(tid).deps or [] if x not in dropped)]:
        if d not in seen and d != tid:
            seen.add(d)
            _needs(c, P, d, seen)
    return seen


def _stretch(order: list, tid: str, before: str) -> tuple:
    """(the part of the queue between both, the sprints it passes)."""
    i, j = order.index(tid), order.index(before)
    if j < i:
        return order[j:i + 1], order[j:i]
    return order[i:j + 1], order[i + 1:j]


def _reorder(c, P, tid: str, p: dict, ref: str, now: float) -> tuple:
    before, store = str(p.get("before") or ""), c.store
    if not before or before == tid:
        raise Refused("it does not say which sprint it should stand before")
    with store.tx():
        order = waiting(c, P)
        for x in (tid, before):
            if x not in order:
                raise Refused(f"{x} does not wait in the main line of the queue")
        for x in (tid, before):
            if _begun(store.task(P.id, x)):
                raise Refused(f"{x} has begun: its turn goes by when it did, not by the queue")
        part, passed = _stretch(order, tid, before)
        if part != list(p.get("stretch") or []):
            raise (Wait if p.get("order") else Refused)("the queue is not as it was when the Owner looked")
        if not passed:
            raise Refused(f"{tid} stands before {before} already")
        _keeps_needs(c, P, tid, passed, order.index(before) < order.index(tid))
        _turned(store, P.id, tid, passed, now)
        i = order.index(tid)
        was = {"prev": order[i - 1] if i else "", "next": order[i + 1] if i + 1 < len(order) else "",
               "before": before, "passed": passed}
        text = f"{tid} stands before {before} now"
        _write(store, ref, P.id, tid, "reorder", p, now, "done", text, was)
        _put(c, P, tid, before, ACTOR)
    return text, was


def _put(c, P, tid: str, before: str, actor: str) -> None:
    ids = [q["task_id"] for q in c.store.queue(P.id) if q["task_id"] != tid]
    c.move(P.id, tid, ids.index(before) + 1, actor)


def _keeps_needs(c, P, tid: str, passed: list, up: bool) -> None:
    try:
        wrong = [x for x in passed if x in _needs(c, P, tid)] if up else \
                [x for x in passed if tid in _needs(c, P, x)]
    except Exception as e:                                       # noqa: BLE001
        raise Refused(f"what these sprints need first could not be read, so the order stays ({type(e).__name__})"
                      ) from None
    if wrong:
        raise Refused(f"{tid} needs {wrong[0]} first" if up else f"{wrong[0]} needs {tid} first")


def _turned(store, pid: str, tid: str, passed: list, now: float) -> None:
    """Two sprints change places once in PAIR_DAYS, so no ring of moves goes on. After a person's own move the
    order stays as it is for a day."""
    import time
    for r in store.q("SELECT detail FROM events WHERE project_id=? AND kind='queue_moved' AND ts > ?",
                     (pid, time.time() - PERSON_HOURS * HOUR)):
        try:
            who = (json.loads(r["detail"] or "{}") or {}).get("actor")
        except ValueError:
            who = ""
        if who != ACTOR:
            raise Refused("a person changed the order of the queue less than a day ago")
    for r in store.q("SELECT task_id, was FROM owner_acts WHERE project_id=? AND act='reorder' AND status='done' "
                     "AND ts > ?", (pid, now - PAIR_DAYS * DAY)):
        for x in json.loads(r["was"] or "{}").get("passed") or []:
            if {r["task_id"], x} in [{tid, y} for y in passed]:
                raise Refused(f"{r['task_id']} and {x} changed places less than {PAIR_DAYS} days ago")


# ---------------------------------------------------------------------------- pause, start and move

IN_WORK = (S.QUEUED, S.READY, S.IMPLEMENTING, S.CHANGES_REQUIRED)     # anything later is a check, a review or the end


def _red(store, pid: str, tid: str) -> int:
    """How often its checks or its review failed in a row."""
    n = 0
    for h in store.history(pid, tid):
        if h["to_state"] == S.CHANGES_REQUIRED and h["from_state"] in (S.VERIFYING, S.REVIEWING):
            n += 1
        elif h["to_state"] in (S.APPROVED, S.COMPLETE):
            n = 0
    return n


def _checks_run(c, P, tid: str) -> bool:
    calls = getattr(c, "studio_calls", None)
    return bool(calls is not None and getattr(calls, "running", calls.active)(P, tid))


def _pause(c, P, tid: str, p: dict, ref: str, now: float) -> tuple:
    store, order = c.store, str(p.get("order") or "")
    t = _as_seen(store, P.id, tid, p)
    if t["state"] in (S.BLOCKED, S.FAILED):
        raise Refused(f"{tid} is {t['state']}: it has stopped already")
    if t["state"] not in IN_WORK or _checks_run(c, P, tid):
        raise Wait(f"{tid} is {t['state']}: a check, a review or its end is on, and that is not broken off")
    if not p["who"] and _red(store, P.id, tid) < RED:
        raise Refused(f"its checks did not fail {RED} times in a row")
    owner = BY_ORDERS + order if order else HOLD + ref
    _write(store, ref, P.id, tid, "pause", p, now, was={
        "owner": owner, "until": 0 if order else now + PAUSE_HOURS * HOUR, "state": t["state"],
        "move": last_move(store, P.id, tid)})
    _as_seen(store, P.id, tid, p)
    # no end that the self-repair reads: it would let it go on while the project is paused, or no model is free
    c.hold(P.id, tid, owner, _why(owner), 0, actor=ACTOR)
    return _paused(store, _row(store, ref))


def _why(owner: str) -> str:
    return "a standing order paused it" if owner.startswith(BY_ORDERS) else "the watching Owner paused it"


def _paused(store, r: dict) -> tuple:
    """Writes down that the pause stands: (what it did, what is known of its hold)."""
    hold = ((store.task(r["project_id"], r["task_id"]) or {}).get("data") or {}).get("hold") or {}
    was = {**r["was"], "set_ts": hold.get("set_ts")}
    text = f"{r['task_id']} is paused (it was {was['state']}), " + (
        f"for {PAUSE_HOURS} hours" if was["until"] else "until the order ends")
    store.x("UPDATE owner_acts SET was=? WHERE ref=?", (json.dumps(was), r["ref"]))
    _close(store, r["ref"], "done", text)
    return text, was


def _cut_off(c, P, r: dict) -> None:
    """A pause that a stop of the coordinator cut off: it is done when its own hold stands, and else it is not. Paused
    already and without a hold: when that is its own pause, and no person's since, the hold is put to it now."""
    tid, mine = r["task_id"], r["was"].get("owner") or HOLD
    t = c.store.task(P.id, tid) or {}
    hold = (t.get("data") or {}).get("hold")
    if t.get("state") == S.PAUSED and not hold and t.get("pause_reason") == _why(mine):
        last = c.store.history(P.id, tid)[-1]
        if last["actor"] == ACTOR and last["id"] > int(r["was"].get("move") or last["id"]):
            c.hold(P.id, tid, mine, _why(mine), 0, actor=ACTOR)
            hold = (c.store.task(P.id, tid).get("data") or {}).get("hold")
    if t.get("state") == S.PAUSED and isinstance(hold, dict) and hold.get("owner") == mine:
        _paused(c.store, r)
    else:
        _close(c.store, r["ref"], "refused", "the coordinator stopped while it did this")


def _planned_slots(c, P) -> set:
    """The slots that a waiting lane plan names. A plan that may start now goes first."""
    from . import lane_plans
    if not lane_plans._on(P):
        return set()
    wait = [x for x in lane_plans.plans(c, P) if x.get("status") == lane_plans.WAITING]
    if any(not lane_plans.check(c, P, x)[0] for x in wait):
        raise Wait("a planned lane may start now and goes first")
    return {x.get("slot") for x in wait} - {None, "", "any"}


def _free(c, P, slot: str) -> list:
    from . import slotfill
    planned = _planned_slots(c, P)
    free = [s for s in slotfill.free_slots(c, P) if s not in planned]
    if slot and slot not in free:
        raise Wait(f"{slot} is not free" + (": a planned lane waits for it" if slot in planned else ""))
    if not free:
        raise Wait("no slot is free")
    return [slot] if slot else free


def _start(c, P, tid: str, p: dict, ref: str, now: float) -> tuple:
    """One sprint on a free slot, by the rules the coordinator fills its slots with, and only when it is ready and
    never ran. When it cannot start, the sprint stands as it did."""
    from . import slotfill
    store, tm = c.store, c.tracks
    t = _as_seen(store, P.id, tid, p)
    if t["state"] not in (S.QUEUED, S.READY) or _begun(t):
        raise Refused(f"{tid} has begun already")
    if tm.agents_running() >= tm.max_agents():
        raise Wait("every seat is taken")
    got = slotfill.pick(c, P, _free(c, P, str(p.get("slot") or "")), only=tid)
    if got.get("sprint") != tid or got.get("rule") != "ready":
        raise Wait(f"{tid} cannot start now: {got.get('why') or 'something it needs is not done'}"[:500])
    _model_free(c, P, t)
    entry, name, slot = store.queue_entry(P.id, tid) or {}, slotfill._lane_name(c, P, tid), got["slot"]
    was = {"track": name, "slot": slot, "deps": entry.get("deps") or [], "state": t["state"],
           "by": entry.get("approved_by") or "", "note": entry.get("note") or "", "move": last_move(store, P.id, tid)}
    _write(store, ref, P.id, tid, "start", p, now, was=was)
    try:
        tm.create(P, name, [tid], None, ACTOR, slot=slot)
        # that can take minutes: does everything stand as it did?
        _as_seen(store, P.id, tid, p)
        why = untouchable(c, P, tid) or ("the project is paused" if (store.project(P.id) or {}).get("paused") else "")
        if why:
            raise (Wait if why == "the project is paused" else Refused)(why)
        tm.start(P, name, ACTOR)
    except Exception as e:                                       # noqa: BLE001 (each way out leaves the sprint alone)
        raise (Wait if isinstance(e, Wait) else Refused)(f"{tid} {_not_started(c, P, tid, was)}: {e}"[:500]) from None
    text = f"{tid} started on {slot}, on track {name}"
    _close(store, ref, "done", text)
    return text, was


def _not_started(c, P, tid: str, was: dict) -> str:
    """Takes away the track of a start that did not come about. The sprint is never cancelled. Says how it stands."""
    store, name = c.store, was.get("track") or ""
    row = store.track(P.id, name)
    if row and row["state"] != "planned":
        return f"was not started as it should be: look at its track {name}, which is {row['state']}"
    if not row:
        return "could not start, and stands as it did"
    q, t = store.queue_entry(P.id, tid) or {}, store.task(P.id, tid) or {}
    if q.get("track") == name and t.get("state") == S.QUEUED and not _begun(t):
        store.approve(P.id, tid, was.get("deps") or [], was.get("by") or ACTOR, note=was.get("note") or "", track="")
    c.tracks.stop(P, name, ACTOR, "it could not start", cancel=False)
    return "could not start, and stands as it did"


def _move(c, P, tid: str, p: dict, ref: str, now: float) -> tuple:
    """The track of this sprint goes to another free slot, while no session of it is open."""
    store, tm, slot = c.store, c.tracks, str(p.get("slot") or "")
    name = str((store.queue_entry(P.id, tid) or {}).get("track") or "")
    row = store.track(P.id, name) if name else None
    if not row or row["state"] != "running":
        raise Refused(f"{tid} is on no track that runs")
    old = str((row.get("data") or {}).get("slot") or "")
    if not slot:
        raise Refused("it does not say to which slot")
    if slot == old:
        raise Refused(f"its track is on {slot} already")
    if old != str((p.get("seen") or {}).get("slot") or ""):
        raise Refused(f"its track is not where it was when the Owner looked: it is on {old or 'no slot'} now")
    _as_seen(store, P.id, tid, p)
    for s in row["sprints"]:
        t = store.task(P.id, s)
        if t is None or t["state"] in S.TERMINAL:
            continue
        why = untouchable(c, P, s)
        if why:
            raise Refused(why)
        if t["state"] not in (S.QUEUED, S.READY, S.CHANGES_REQUIRED, S.BLOCKED, S.FAILED) or _checks_run(c, P, s):
            raise Wait(f"{s} is {t['state']}: its work is not broken off for a move")
    _free(c, P, slot)
    was = {"track": name, "from": old, "to": slot, "sessions": len(_sessions(store, P.id, row))}
    _write(store, ref, P.id, tid, "move", p, now, was=was)
    try:
        tm.set_slot(P, name, slot, ACTOR)
    except ValueError as e:
        raise Refused(str(e)) from None
    text = f"track {name} is on {slot} now" + (f" (it was on {old})" if old else "")
    _close(store, ref, "done", text)
    return text, was


def _sessions(store, pid: str, row: dict) -> list:
    return [s for tid in row["sprints"] for s in store.sessions(pid, tid)]


def tick(c, P) -> None:
    """Once a minute: a pause from a look ends, and an act that a stop of the coordinator cut off is closed.
    Nothing while the Owner never did anything here. Never raises."""
    try:
        at, now = c.__dict__.setdefault("_owner_acts_at", {}), c.clock()
        if 0 <= now - at.get(P.id, -1e18) < EVERY_S:
            return
        at[P.id] = now
        if not c.store.q("SELECT 1 AS x FROM sqlite_master WHERE type='table' AND name='owner_acts'"):
            return
        ensure(c.store)
        P = c.projects[P.id]
        for r in c.store.q("SELECT ref, task_id, was FROM owner_acts WHERE project_id=? AND act='start' AND "
                           "status='begun'", (P.id,)):
            how = _not_started(c, P, r["task_id"], json.loads(r["was"] or "{}"))
            _close(c.store, r["ref"], "refused", f"the coordinator stopped while it did this. {r['task_id']} {how}")
        for r in c.store.q("SELECT ref FROM owner_acts WHERE project_id=? AND act='pause' AND status='begun'", (P.id,)):
            _cut_off(c, P, _row(c.store, r["ref"]))
        for r in c.store.q("SELECT * FROM owner_acts WHERE project_id=? AND act='pause' AND status='done' AND "
                           "undone_ts IS NULL AND ended_ts IS NULL", (P.id,)):
            _time_over(c, P, r, json.loads(r["was"] or "{}"), now)
    except Exception as e:                                       # noqa: BLE001
        c.log(f"{P.id}: the watching Owner's pauses could not be looked at: {type(e).__name__}: {e}")


def _time_over(c, P, r: dict, was: dict, now: float) -> None:
    tid = r["task_id"]
    t = c.store.task(P.id, tid) or {}
    hold = (t.get("data") or {}).get("hold")
    if t.get("state") != S.PAUSED or not isinstance(hold, dict) or \
            (hold.get("owner"), hold.get("set_ts")) != (was.get("owner"), was.get("set_ts")):
        # it went on, or somebody else holds it now
        c.store.x("UPDATE owner_acts SET ended_ts=? WHERE ref=?", (now, r["ref"]))
        return
    if not was.get("until") or now < float(was["until"]) or (c.store.project(P.id) or {}).get("paused") or \
            untouchable(c, P, tid, HOLD):
        return
    try:
        _model_free(c, P, t, str((t.get("data") or {}).get("resume_session") or ""))
    except Refused:
        return
    c.store.x("UPDATE owner_acts SET ended_ts=? WHERE ref=?", (now, r["ref"]))
    after = c.resume(P.id, tid, actor=ACTOR, note=f"the watching Owner's pause of {PAUSE_HOURS} hours is over")
    c.store.event(P.id, tid, "owner_act", detail={"act": "pause", "ref": r["ref"], "yes": "", "digest": True,
                                                  "text": f"the pause is over, {tid} goes on: it is {after['state']}"})


# ---------------------------------------------------------------------------- what a person takes back

def kept_paused(c, pid: str, tid: str, reason: str, actor: str) -> Optional[dict]:
    """Somebody pauses a sprint the Owner had paused: it stays paused, and nothing ends that but a person. (Who it is
    need not be certain: to stay paused is the careful side.) None = it is not such a sprint, or nobody asked who may."""
    name = str(actor or "").removesuffix(" (control center)").removeprefix("key:")
    return None if not name.startswith("user:") and NOBODY.match(name) else _theirs(c, pid, tid, reason, actor)


def _theirs(c, pid: str, tid: str, reason: str, actor: str) -> Optional[dict]:
    t = c.store.task(pid, tid)
    hold = ((t or {}).get("data") or {}).get("hold")
    if not t or t["state"] != S.PAUSED or not isinstance(hold, dict) or \
            not str(hold.get("owner") or "").startswith(HOLD):
        return None
    with c.store.tx():
        c.release_hold(pid, tid, actor=actor, note="it is a person's pause now", resume=False)
        c.store.update_task(pid, tid, pause_reason=str(reason or "operator")[:500])
    return c.store.task(pid, tid)


def _take_back(c, P, ref: str, what: str, who: str, now: float, keep: bool = False) -> tuple:
    """`who` takes back the act `what`, as that person. Resume, unblock and start cannot be taken back: the sprint is
    paused, and a session that runs in it is stopped. `keep`: a pause stays, and is that person's now."""
    store, r = c.store, _row(c.store, what)
    if not who:
        raise Refused("it is not certain that a person takes it back")
    if not r or r["project_id"] != P.id or r["status"] != "done":
        raise Refused("there is no such act of the Owner")
    if r["undone_ts"]:
        raise Refused("it was taken back already")
    if now - float(r["ts"]) > UNDO_HOURS * HOUR:
        raise Refused("it is more than a day old")
    tid, actor = r["task_id"], f"{who} (control center)"
    t = store.task(P.id, tid)
    if t is None or t["state"] in S.TERMINAL:
        raise Refused(f"{tid} is {t['state'] if t else 'gone'}")
    if r["act"] == "pause":
        text = _pause_back(c, P, tid, t, r["was"], actor, keep)
    elif r["act"] == "move":
        text = _move_back(c, P, tid, r["was"], actor)
    elif r["act"] in ("resume", "unblock", "start"):
        if t["state"] == S.PAUSED:
            raise Refused(f"{tid} is paused already")
        new = store.history(P.id, tid)[-1]       # (to start a sprint is no move of its own)
        if new["id"] != r["was"].get("move") and _persons(new.get("actor")):
            raise Refused(f"a person did something with {tid} since")
        c.pause(P.id, tid, "taken back: the watching Owner had let it go on", actor=actor)
        text = f"{tid} is paused (it was {t['state']}), and nothing but a person lets it go on"
    elif r["act"] == "note":
        with store.tx():
            m = store.operator_message(NOTE + what)
            if not m or m["status"] != "queued":
                raise Refused("a session has the note already")
            store.mark_operator_messages([m["msg_id"]], "withdrawn", "", f"taken back by {actor}")
        text = "the note was taken back before a session had it"
    else:
        with store.tx():
            text = _put_back(c, P, tid, r["was"], actor)
    with store.tx():
        store.x("UPDATE owner_acts SET undone_ts=?, undone_by=? WHERE ref=?", (now, who[:120], what))
        _write(store, ref, P.id, tid, "undo", {"who": who}, now, "done", text)
    store.event(P.id, tid, "owner_act", detail={"act": "undo", "text": text, "ref": what, "yes": who, "digest": True})
    return "applied", text, {"act": "undo", "undone": what}


def _pause_back(c, P, tid: str, t: dict, was: dict, actor: str, keep: bool) -> str:
    hold = (t.get("data") or {}).get("hold")
    if t["state"] != S.PAUSED or not isinstance(hold, dict) or hold.get("owner") != was.get("owner"):
        raise Refused(f"{tid} is not paused by the Owner any more")
    if keep:
        if not _theirs(c, P.id, tid, "the person kept it paused", actor):
            raise Refused(f"{tid} is not paused by the Owner any more")
        return f"{tid} stays paused, and nothing but a person lets it go on"
    if (c.store.project(P.id) or {}).get("paused"):
        raise Refused("the project is paused")
    after = c.release_hold(P.id, tid, actor=actor, note="taken back: the watching Owner had paused it")
    return f"{tid} goes on: it is {after['state']}"


def _move_back(c, P, tid: str, was: dict, actor: str) -> str:
    row, old = c.store.track(P.id, was.get("track") or ""), was.get("from") or ""
    if not row or row["state"] != "running" or str((row.get("data") or {}).get("slot") or "") != was.get("to"):
        raise Refused("its track was moved again, or runs no more")
    if len(_sessions(c.store, P.id, row)) != was.get("sessions"):
        raise Refused(f"a session has worked on {was['to']} since")
    if old:
        _free(c, P, old)
    c.tracks.set_slot(P, row["name"], old or "none", actor)
    return f"track {row['name']} is back on {old or 'no slot'}"


def _persons(actor) -> bool:
    """Is this actor of a move a person, as the page or the command line names one?"""
    name = str(actor or "").removesuffix(" (control center)")
    return bool(person({"name": name, "way": "page" if name.startswith("user:") else "key"}))


def _put_back(c, P, tid: str, was: dict, actor: str) -> str:
    """To exactly the old place: between the same two sprints, or first, or last."""
    order, prev, nxt = waiting(c, P), was.get("prev") or "", was.get("next") or ""
    gone = Refused("its old place is not there any more, so the queue stays as it is")
    if tid not in order or _begun(c.store.task(P.id, tid)):
        raise Refused(f"{tid} has begun")
    i = order.index(tid)
    if order[i + 1:i + 2] != [was.get("before")]:
        last = c.store.q("SELECT detail FROM events WHERE project_id=? AND task_id=? AND kind='queue_moved' ORDER BY id DESC "
                         "LIMIT 1", (P.id, tid))
        mine = last and (json.loads(last[0]["detail"] or "{}") or {}).get("actor") == ACTOR
        raise gone if mine else Refused(f"{tid} was moved again since")
    rest = [x for x in order if x != tid]
    if prev and prev not in rest or nxt and nxt not in rest:
        raise gone
    at = rest.index(nxt) if nxt else len(rest)
    if (rest[at - 1] if at else "") != prev:
        raise gone
    if nxt:
        _put(c, P, tid, nxt, actor)
    else:
        ids = [q["task_id"] for q in c.store.queue(P.id) if q["task_id"] != tid]
        c.move(P.id, tid, ids.index(prev) + 2, actor)
    return f"{tid} is back at its old place" + (f", before {nxt}" if nxt else f", after {prev}")
