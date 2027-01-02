"""What the watching Owner may do: after a yes, or by itself where that was switched on (step 9 B).

A look (owner_watch.py) says what it would do. For the acts that are switched on for its project this
module makes a question of it: shown on the Owner's card, with Yes and No. A yes sends one action of a kind of
its own, `owner_act`, to the project's coordinator. No route, key, chat or phone can send that kind: only
`_send` in here calls control_center.owner_act. What an act may be, and whether the sprint may be touched, is
decided by the gate in the coordinator (foundry_coordinator/owner_acts.py), from its own closed list and its
own store.

A yes, an Undo and "let it act again" are a person's: `person` reads the sign-in, and refuses a key that a program
may hold, a model, a session, and every call that the router makes for a chat or a tool. The act carries who said
it and by which way; the gate judges both again. Nothing in here or there publishes, merges, deletes, approves, answers, spends a budget, changes a
setting or lifts a usage stop, and there is no switch for it.

"By itself" can be switched on for an act only after two weeks on "ask me" with enough cases and none that went
another way (`enough`), only for the model that had them, and never for "unblock". Such an act says so: it carries
`alone` and no yes. Two that did not hold, an Undo, or a person who does the opposite put it back to "ask me".

`stopped(db, project)` is the one mark "Stop acting" sets. It stands in the database, works at once, and is
read before a question is made, when a yes is given, and when the coordinator fetches the act.

Off as delivered: `owner_watch.projects.<id>.acts` names no act. Then no model is asked anything else, no row is
written and nothing is sent.
"""
from __future__ import annotations

import json
import logging
import secrets
from typing import Any, Optional

from . import owner_watch as OW
from .chat_engine import ChatError, _s, _uj

log = logging.getLogger(__name__)

FEATURE = "owner_acts"                   # what a coordinator that has the gate declares
ACTOR = "foundry-owner-watch"            # the gate's own name for it (the same there)
MORE = "owner_acts_more"                 # and one whose gate can pause, start and move
ACTS = {"resume": "Let a sprint go on that the Owner had paused", "unblock": "Try a stopped sprint again",
        "reorder": "Move a sprint in the queue", "note": "Give a sprint a note", "pause": "Pause a sprint",
        "start": "Start a sprint on a free slot", "move": "Move a track to another slot"}
NEWER = ("pause", "start", "move")
# (a newer version's acts stay in the table, and are passed over here)
HERE = "act IN (" + ",".join(f"'{a}'" for a in ACTS) + ")"
SAID = {"track_start": "start", "track_move": "move"}        # owner_watch.DO has two words for these
WEEKS_S, CASES = 14 * 86400, 20          # on "ask me" so long, and so many cases, before "by itself"
IN_HOUR, IN_DAY, SAME, ONE = 4, 12, 2, 3  # by itself, as the gate counts them: over them it asks
ASKS = 5                                 # questions open at once in one project
TTL_S = 120                              # an act that is not fetched by then is dropped
ASK_S, UNDO_S, PEACE_S, AFTER_S = 86400, 86400, 3600, 7200
AGAIN_S = 7 * 86400                      # the same question about a sprint that has not moved
STOPPED = ("BLOCKED", "FAILED")
AGAIN = "stopped again"
OPEN = ("asks", "sent")
SCHEMA = [
    """CREATE TABLE IF NOT EXISTS owner_acts (
      id INTEGER PRIMARY KEY AUTOINCREMENT, ref TEXT UNIQUE, project TEXT, look INTEGER, act TEXT, target TEXT,
      before TEXT DEFAULT '', stretch TEXT DEFAULT '[]', text TEXT DEFAULT '', why TEXT DEFAULT '', model TEXT,
      state TEXT, move INTEGER, ts REAL, status TEXT, said TEXT DEFAULT '', action_id TEXT, by_who TEXT DEFAULT '',
      by_way TEXT DEFAULT '', by_ts REAL, done_ts REAL, became TEXT, undo_action TEXT, undo_by TEXT DEFAULT '', undo_way TEXT DEFAULT '', undo_ts REAL,
      undo_said TEXT DEFAULT '', slot TEXT DEFAULT '', seen_slot TEXT DEFAULT '', alone INTEGER DEFAULT 0,
      step TEXT DEFAULT '', kept INTEGER DEFAULT 0)""",
    # since when an act asks or goes by itself, and for which model; the settings alone are not enough
    """CREATE TABLE IF NOT EXISTS owner_acts_modes (project TEXT, act TEXT, mode TEXT, ts REAL, by_who TEXT,
      model TEXT DEFAULT '', why TEXT DEFAULT '', PRIMARY KEY (project, act))""",
    "CREATE INDEX IF NOT EXISTS idx_owner_acts ON owner_acts(project, ts)",
    "CREATE TABLE IF NOT EXISTS owner_acts_stop (project TEXT PRIMARY KEY, ts REAL, by_who TEXT)",
]


COLUMNS = {"slot": "TEXT DEFAULT ''", "seen_slot": "TEXT DEFAULT ''", "alone": "INTEGER DEFAULT 0",
           "step": "TEXT DEFAULT ''", "kept": "INTEGER DEFAULT 0"}       # of a table that was there before them


def ensure(db) -> None:
    for sql in SCHEMA:
        db.execute(sql)
    have = {r["name"] for r in db.query("PRAGMA table_info(owner_acts)")}
    for name, kind in COLUMNS.items():
        if name not in have:
            db.execute(f"ALTER TABLE owner_acts ADD COLUMN {name} {kind}")


def _there(db) -> bool:
    have = {r["name"] for r in db.query("SELECT name FROM sqlite_master WHERE name IN ('owner_acts_modes', "
                                        "'owner_acts_stop')")}
    if have == {"owner_acts_stop"}:
        ensure(db)
    return bool(have)


def key_is_persons(svc, key, way: bool = True) -> str:
    """Why the sign-in with this key does not count as a person's ("" = it does). `way`: with what helps."""
    from foundry_coordinator.owner_acts import person as certain
    from . import key_makers
    if key is None or not key.enabled:
        return "the key of this sign-in is gone or switched off"
    if not certain({"name": key.name, "way": "key"}):
        return f"the key {key.name} is named like a program's. Make one with your own name"
    more = sorted(set(key.scopes or []) - {"admin", "operator"})
    if more or not key.scopes:
        return (f"the key {key.name} also has the scope {', '.join(more)}, so a program may use it. Sign in with a key "
                "that has only admin or operator, or under your name (Access -> Users)") if more else \
            f"the key {key.name} has no scope"
    if not key_makers.by_person(svc, key):
        return f"no person is known who made the key {key.name}" + (f". {key_makers.way_in(svc)}" if way else "")
    return ""


def person(svc, s: dict, inside: bool = False) -> dict:
    """{"name", "way"} of the person who is signed in, or a refusal that says what is missing. `s`: the page's
    session; `inside`: the router itself makes this call, for a chat or a tool."""
    from foundry_coordinator.owner_acts import person as certain
    from .usage_stop import who_may
    cfg = svc.config_store.config
    name, way = str(s.get("actor") or ""), "page" if s.get("user_session") else "key"
    if s.get("user_session") and name.startswith("key:"):        # a page that was opened with a key
        name, way = name[4:], "key"
    who, why, code = who_may(cfg), "", "person_only"
    if inside:
        why = "this call comes from a chat or a tool"
    elif who["code"] == "protect_first":
        why, code = who["need"], who["code"]
    elif way == "key":
        key = str(s.get("client_id") or "").removeprefix("key:")
        why = key_is_persons(svc, next((c for c in cfg.clients or [] if c.name == key), None))
    elif not certain({"name": name, "way": way}):
        why = "nobody is known by name here"
    else:
        from . import key_makers
        if not key_makers.user_by_person(svc, name.removeprefix("user:")):
            why = f"no person is known who made the account {name.removeprefix('user:')}. {key_makers.way_in(svc)}"
    if why:
        raise ChatError(f"only a person says this: {why}", code, 403)
    return {"name": name, "way": way}


def stands(svc, pid: str, by: dict) -> str:
    """How the key or the account behind a yes is set now, while it may still say yes in this project ("" = it may not)."""
    from . import key_makers, owners
    name, page = str(by.get("name") or ""), by.get("way") == "page"
    try:
        person(svc, {"actor": name, "client_id": name, "user_session": page})
    except ChatError:
        return ""
    if page:
        user = name.removeprefix("user:")
        u = svc.db.query_one("SELECT role, enabled FROM users WHERE name=?", (user,)) or {}
        may = owners.users_on(svc) and u.get("enabled") and (u["role"] == "admin" or pid in owners.user_projects(svc, user))
        return str(u["role"]) if may else ""
    c = next(c for c in svc.config_store.config.clients if c.name == name)
    here = owners.key_projects(svc, name, list(c.projects or []))
    here = list(c.projects or []) if here is None else here
    return "" if owners.key_refused(svc, name) or here and pid not in here else "".join(key_makers.key_looks(c))


def switched_on(old, acts: Any, enabled: Any = None, orders: Any = None) -> bool:
    """Would these settings let it do more than now: an act that is off, one by itself, or standing orders?"""
    new = acts if isinstance(acts, dict) else old.acts or {}
    was = old.acts or {} if old.enabled else {}
    return bool((old.enabled if enabled is None else enabled) and (
        any(v != "off" and was.get(k, "off") not in (v, "alone") for k, v in new.items())
        or (old.orders if orders is None else orders) and not (old.orders and old.enabled)))


def install(svc) -> None:
    """Once at the router's start: the claim asks `may_go` before it hands out an act."""
    _there(svc.db)
    svc.control.owner_act_check = lambda c, r, source, now: may_go(svc, c, r, source, now)
    from . import owner_orders
    owner_orders.started(svc)


def user_gone(db, user: str) -> None:
    """A deleted user's name does not stay on what they said. (`user:` alone: somebody, by name not known.)"""
    if _there(db):
        db.execute("UPDATE owner_acts SET by_who='user:' WHERE by_who IN (?,?)", (user, f"user:{user}"))
        db.execute("UPDATE owner_acts SET undo_by='user:' WHERE undo_by IN (?,?)", (user, f"user:{user}"))
        db.execute("UPDATE owner_acts_stop SET by_who='user:' WHERE by_who IN (?,?)", (user, f"user:{user}"))
        db.execute("UPDATE owner_acts_modes SET by_who='user:' WHERE by_who IN (?,?)", (user, f"user:{user}"))
    from . import owner_orders
    owner_orders.user_gone(db, user)


def project_gone(db, pid: str) -> None:
    if _there(db):
        db.execute("DELETE FROM owner_acts WHERE project=?", (pid,))
        db.execute("DELETE FROM owner_acts_stop WHERE project=?", (pid,))
        db.execute("DELETE FROM owner_acts_modes WHERE project=?", (pid,))
    from . import owner_orders
    owner_orders.project_gone(db, pid)


def on(cfg) -> list:
    """The acts that are switched on for a project, in the list's order."""
    return [a for a in ACTS if cfg.enabled and (cfg.acts or {}).get(a) in ("ask", "alone")]


# ------------------------------------------------------------------------------- "by itself"

def _mode(db, pid: str, act: str) -> dict:
    return (db.query_one("SELECT * FROM owner_acts_modes WHERE project=? AND act=?", (pid, act)) or {}) if _there(db) \
        else {}


def enough(svc, pid: str, act: str) -> dict:
    """{"ok", "good", "text"}: may this act go by itself, for the model that is picked first? A good case: a person did
    the same as it had said, or said yes, did not take it back, and the sprint had not stopped again two hours later."""
    from . import owner_compare as OC
    db, now, model = svc.db, svc.control.clock(), OC.picked(svc, pid)
    if act == "unblock":
        return {"ok": False, "good": 0, "text": "This one always asks."}
    m = _mode(db, pid, act)
    good = bad = 0
    if _there(db):
        for r in db.query("SELECT status, by_ts, undo_ts, became FROM owner_acts WHERE project=? AND act=? AND model=? AND "
                          "by_who != '' AND step=''", (pid, act, model)):
            good += r["status"] in ("done", "kept") and AGAIN not in (r["became"] or "")
            bad += r["status"] in ("no", "undone") and now - float(r["undo_ts"] or r["by_ts"] or 0) < WEEKS_S
    if OC.there(db):
        for r in db.query("SELECT outcome, done FROM owner_compare_cases WHERE project=? AND act=? AND model=? AND "
                          "rule=? AND outcome IN ('same','different')", (pid, act, model, OC.RULE)):
            good += r["outcome"] == "same"
            bad += r["outcome"] == "different" and now - float(r["done"] or 0) < WEEKS_S
    left = WEEKS_S - (now - float(m.get("ts") or now)) if m.get("mode") == "ask" else WEEKS_S
    no = [f"{int(left // 86400) + 1} more days on \"Ask me\""] if left > 0 else []
    no += [f"{CASES - good} more good cases"] if good < CASES else []
    no += [f"no case in two weeks that went another way ({bad} did)"] if bad else []
    return {"ok": bool(model) and not no, "good": good,
            "text": f"{good} good cases with {model or 'no model'}. " + (
                f"By itself needs: {'; '.join(no)}." if no else "Enough to let it go by itself.")}


def may_switch(svc, pid: str, cfg) -> None:
    """Refuses settings that let an act go by itself before it has shown that it can."""
    old = OW.setting(svc, pid).acts or {}
    for act, mode in (cfg.acts or {}).items():
        if mode == "alone" and not (old.get(act) == "alone" and _mode(svc.db, pid, act).get("mode") == "alone"):
            e = enough(svc, pid, act)
            if not e["ok"]:
                raise ChatError(f"{ACTS[act]}, by itself: not yet. {e['text']}", "too_early", 409)


def switched(svc, pid: str, cfg, who: str) -> None:
    """Writes down since when each act asks or goes by itself, and for which model."""
    from .owner_compare import picked
    db, acts = svc.db, cfg.acts or {}
    if not on(cfg) and not _there(db):
        return
    ensure(db)
    for act in ACTS:
        was, now_ = _mode(db, pid, act).get("mode") or "off", acts.get(act) or "off"
        if was != now_:
            db.execute("INSERT OR REPLACE INTO owner_acts_modes (project, act, mode, ts, by_who, model) VALUES "
                       "(?,?,?,?,?,?)", (pid, act, now_, svc.control.clock(), who, picked(svc, pid)))


def _ask_again(svc, pid: str, act: str, why: str) -> None:
    """An act that went by itself asks from now on."""
    m = _mode(svc.db, pid, act)
    if m.get("mode") != "alone":
        return
    svc.db.execute("UPDATE owner_acts_modes SET mode='ask', ts=?, why=? WHERE project=? AND act=?",
                   (svc.control.clock(), why, pid, act))

    def mutate(raw):
        p = ((raw.get("owner_watch") or {}).get("projects") or {}).get(pid) or {}
        if (p.get("acts") or {}).get(act) == "alone":
            p["acts"][act] = "ask"
    svc.config_store.save(mutate)
    svc.db.log_event("warn", "owner_watch", f"{pid}: {ACTS[act]}: the watching Owner asks again. {why}")
    svc.control.raise_alert(f"owner_act_asks:{pid}:{act}:{int(svc.control.clock())}", "watch", "info",
                            f"{ACTS[act]}: the Owner asks again", why, {"project_id": pid})


def _alone(svc, pid: str, cfg, act: str, tid: str, model: str, now: float) -> bool:
    """May this one go without a question? Only for the model that was looked at when it was switched on, and while
    no limit is reached."""
    db, m = svc.db, _mode(svc.db, pid, act)
    if (cfg.acts or {}).get(act) != "alone" or m.get("mode") != "alone" or not model or m.get("model") != model:
        return False
    if act == "pause" and int(((OW._state(db, pid) or {}).get("fails") or {}).get(tid) or 0) < 3:
        return False
    rows = db.query("SELECT act, target, by_ts FROM owner_acts WHERE project=? AND alone=1 AND by_ts > ? AND status IN "
                    "('sent','done','undone','kept')", (pid, now - 86400))
    here = [r for r in rows if r["target"] == tid]
    return not _source(svc, pid, act, True)[1] and len([r for r in rows if r["by_ts"] > now - 3600]) < IN_HOUR and len(rows) < IN_DAY and len(here) < ONE and \
        len([r for r in here if r["act"] == act]) < SAME


# ------------------------------------------------------------------------------- Stop acting

def stopped(db, pid: str) -> dict:
    """{"ts", "by", "all"} while "Stop acting" is pressed for this project or for all ({} = it is not)."""
    if not _there(db):
        return {}
    r = db.query_one("SELECT project, ts, by_who FROM owner_acts_stop WHERE project IN ('', ?) ORDER BY project",
                     (pid,))
    return {"ts": r["ts"], "by": r["by_who"], "all": not r["project"]} if r else {}


def stop(svc, pid: str, who: str) -> None:
    """`pid` '' = every project. What was not fetched yet is withdrawn by the claim; questions go away. Not those about
    what an order had paused: they can be answered when it may act again."""
    db = svc.db
    ensure(db)
    db.execute("INSERT OR IGNORE INTO owner_acts_stop (project, ts, by_who) VALUES (?,?,?)",
               (pid, svc.control.clock(), who))
    for r in db.query("SELECT id, project FROM owner_acts WHERE status='asks' AND step='' AND (?='' OR project=?)",
                      (pid, pid)):
        _gone(svc, r["project"], r["id"], f"{who} pressed Stop acting")
    db.log_event("info", "owner_watch", f"the watching Owner acts no more in {pid or 'any project'}: {who}")


def go_on(svc, pid: str, who: str) -> None:
    ensure(svc.db)
    svc.db.execute("DELETE FROM owner_acts_stop WHERE project=?", (pid,))
    svc.db.log_event("info", "owner_watch", f"the watching Owner may act again in {pid or 'every project'}: {who}")


# ------------------------------------------------------------------------------- what a look is told

def words(cfg) -> str:
    """What is added to the question to the model ("" = nothing, so it stays as it was)."""
    acts = on(cfg)
    if not acts:
        return ""
    alone = [a for a in acts if cfg.acts[a] == "alone"]
    how = {"resume": "resume (only a sprint that the Owner had paused)", "unblock": "unblock (only a sprint that is "
           "BLOCKED or FAILED, and not for more time or sessions)", "reorder": "reorder (only sprints that wait and "
           "have not begun; detail is then only: before <the id of the sprint it should stand before>)",
           "note": "note (detail is then only the note itself, at most 400 characters, for the sprint's next session)",
           "pause": "pause (for 4 hours; only when its checks failed several times in a row and it would only go on "
                    "failing)",
           "start": "start (only a sprint that waits, was never started and needs nothing that is not done; detail is "
                    "then only the name of the free slot)",
           "move": "track_move (target is a sprint on the track, detail only the name of the slot it should go to)"}
    ask = [a for a in acts if a not in alone]
    return " ".join((["These are done at once, without a question: " + "; ".join(how[a] for a in alone) + "."] if alone else []) + (
        ["One exception: these are shown to the owner as a question, and done when the owner says yes: "
         + "; ".join(how[a] for a in ask) + ". Ask only when it is worth the owner's time."] if ask else []))


# ------------------------------------------------------------------------------- from a look to a question

def _task(db, pid: str, tid: str) -> dict:
    return db.query_one("SELECT task_id, state, data FROM cc_tasks WHERE project_id=? AND task_id=?", (pid, tid)) or {}


def _move(db, pid: str, tid: str) -> int:
    return int((db.query_one("SELECT MAX(src_id) AS n FROM cc_transitions WHERE project_id=? AND task_id=?",
                             (pid, tid)) or {}).get("n") or 0)


def _source(svc, pid: str, act: str = "", more: bool = False) -> tuple:
    """(the one coordinator that answers for this project and has the gate, why there is none). `more`: for an act by
    itself, or one of a standing order."""
    here = [s for s in svc.control.sources([pid]) if s["kind"] == "coordinator" and s["fresh"]]
    if not here:
        return "", "the coordinator does not answer"
    if len(here) > 1:
        return "", "two coordinators report this project"
    if (MORE if more or act in NEWER else FEATURE) not in (here[0]["detail"].get("features") or []):
        return "", "this coordinator cannot do it yet: it needs an update"
    return here[0]["source_id"], ""


def _stretch(db, pid: str, tid: str, before: str) -> tuple:
    """(the waiting main line between both, the sprints it would pass, why not)."""
    from .owner_compare import _waiting
    order = _waiting(db, pid) or []
    for x in (tid, before):
        if x not in order:
            return [], [], f"{x} does not wait in the main line of the queue"
    i, j = order.index(tid), order.index(before)
    part, passed = (order[j:i + 1], order[j:i]) if j < i else (order[i:j + 1], order[i + 1:j])
    return part, passed, "" if passed else f"{tid} stands before {before} already"


def _touched(db, pid: str, tid: str, now: float) -> bool:
    """Did a person do something with this sprint in the last hour?"""
    from .owner_compare import _side
    return any(_side(r["actor"] or "") == "people" for r in db.query(
        "SELECT actor FROM cc_transitions WHERE project_id=? AND task_id=? AND ts > ? UNION ALL SELECT actor FROM "
        "cc_actions WHERE project_id=? AND task_id=? AND kind != 'owner_act' AND created_ts > ?",
        (pid, tid, now - PEACE_S, pid, tid, now - PEACE_S)))


def order_of(t: dict) -> str:
    """The number of the standing order that keeps this sprint paused ("" = none does)."""
    from foundry_coordinator.owner_acts import BY_ORDERS
    hold = (_uj(t.get("data"), {}) or {}).get("hold")
    who = str(hold.get("owner") or "") if isinstance(hold, dict) else ""
    return who[len(BY_ORDERS):] if who.startswith(BY_ORDERS) else ""


def _ordered(t: dict) -> str:
    """Why a look leaves a sprint alone that a standing order had paused: it goes on with the order."""
    return "a standing order holds it" if order_of(t) else ""


def _unfit(act: str, t: dict) -> str:
    """Why this act is none for a sprint in this state. (The gate looks closer.)"""
    st = t.get("state")
    if not st or st in OW.FINISHED:
        return f"it is {st}" if st else "it is no sprint of this project"
    if act == "unblock" and st not in STOPPED:
        return f"it is {st}, it has not stopped"
    if act == "resume" and st != "PAUSED":
        return f"it is {st}, not paused"
    track = ((_uj(t.get("data"), {}) or {}).get("queue") or {}).get("track")
    if act == "pause" and st not in ("QUEUED", "READY", "IMPLEMENTING", "CHANGES_REQUIRED"):
        return f"it is {st}"
    if act == "start" and (st not in ("QUEUED", "READY") or track):
        return f"it is {st}" + (f", on track {track}" if track else "")
    if act == "move" and not track:
        return "it is on no track"
    return ""


def propose(svc, pid: str, look: int, row: dict) -> None:
    """After a look: a question for each thing it would do that is switched on here. What does not become one
    is kept with the reason. Never stops the look."""
    try:
        cfg = OW.setting(svc, pid)
        acts = on(cfg)
        if row.get("state") != "done" or not acts:
            return
        ensure(svc.db)
        for w in row.get("would") or []:
            act = SAID.get(w["do"], w["do"])
            if act in acts:
                _propose(svc, pid, look, {**w, "do": act}, row.get("model") or "")
    except Exception:
        log.exception("what the watching Owner of %s would do could not be asked", pid)


def _tracks(svc, pid: str) -> list:
    return [t for t in (OW.coordinator(svc.control, pid).get("tracks") or {}).get("tracks") or []
            if isinstance(t, dict) and t.get("state") in ("planned", "running", "merging")]


def _slot_of(svc, pid: str, tid: str) -> str:
    """The slot of the track this sprint is on."""
    return next((str(t.get("slot") or "") for t in _tracks(svc, pid) if tid in [
        s.get("task_id") for s in t.get("sprints") or [] if isinstance(s, dict)]), "")


def _propose(svc, pid: str, look: int, w: dict, model: str) -> None:
    from . import owner_compare as OC
    db, now, act, tid = svc.db, svc.control.clock(), w["do"], w["target"]
    if act == "move":                            # it may name the track
        tid = next((str(t.get("current_sprint") or "") for t in _tracks(svc, pid) if t.get("name") == tid), "") or tid
    t = _task(db, pid, tid)
    f: dict = {"state": t.get("state"), "move": _move(db, pid, tid), "before": "", "stretch": [], "text": "",
               "slot": "", "seen_slot": _slot_of(svc, pid, tid) if act == "move" else ""}
    no = "Stop acting is pressed" if stopped(db, pid) else _source(svc, pid, act)[1] or _ordered(t) or _unfit(act, t)
    if act in ("start", "move"):
        f["slot"] = OC._where(w["detail"], OC._names(db, pid, OW.coordinator(svc.control, pid)),
                              f["seen_slot"] or None) or ""
        if f["slot"] == "?" or act == "move" and not f["slot"]:
            no, f["slot"] = no or "it does not say to which slot", ""
    if not no and act == "reorder":
        ids = {r["task_id"].lower(): r["task_id"] for r in db.query(
            "SELECT task_id FROM cc_tasks WHERE project_id=?", (pid,))}
        place = OC._queue_place(w["detail"], ids, tid)
        f["before"] = place[7:] if place.startswith("before ") else ""
        if not f["before"]:
            no = "it does not say which sprint it should stand before"
        else:
            f["stretch"], _, no = _stretch(db, pid, tid, f["before"])
    if act == "note":
        f["text"] = w["detail"].strip()
        no = no or ("" if f["text"] else "the note is empty")
    same = db.query("SELECT status, said, move, state, before, slot, text FROM owner_acts WHERE project=? AND act=? AND "
                    "target=? AND ts > ? ORDER BY id DESC LIMIT 20", (pid, act, tid, now - AGAIN_S))
    if any(r["status"] in OPEN for r in same):
        return
    if not no and any((r["status"] in ("no", "refused") or r["said"] == NOBODY_SAID)
                      and (r["move"], r["state"]) == (f["move"], f["state"])
                      and (r["before"] or "", r["slot"] or "") == (f["before"], f["slot"]) for r in same):
        return                                   # answered already, and nothing has moved since
    no = no or ("a person did something with it in the last hour" if _touched(db, pid, tid, now) else "")
    if not no and (db.query_one("SELECT COUNT(*) AS n FROM owner_acts WHERE project=? AND status='asks'",
                                (pid,)) or {})["n"] >= ASKS:
        no = f"{ASKS} questions are open already"
    if no and same and same[0]["status"] == "left" and same[0]["said"] == no:
        return                                   # said already
    alone = not no and _alone(svc, pid, OW.setting(svc, pid), act, tid, model, now)
    ref = secrets.token_hex(12)
    db.execute("INSERT INTO owner_acts (ref, project, look, act, target, before, stretch, text, why, model, state, "
               "move, ts, status, said, slot, seen_slot, alone, by_ts) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
               (ref, pid, look, act, tid, f["before"], json.dumps(f["stretch"]), f["text"], w["why"], model,
                f["state"], f["move"], now, "left" if no else "sent" if alone else "asks", no, f["slot"],
                f["seen_slot"], int(alone), now if alone else None))
    if alone:
        r = db.query_one("SELECT * FROM owner_acts WHERE ref=?", (ref,))
        _send(svc, r, {**_payload(r), "alone": True}, _source(svc, pid, act)[0], ACTOR, "action_id",
              says(r).rstrip("?") + " (by itself)")
    elif not no:
        svc.control.raise_alert(_alert(pid, ref), "watch", "info", f"{tid}: the Owner asks",
                                f"{says({**f, 'act': act, 'target': tid})} Yes or no: on the "
                                "Owner's card, Automation, Status.", {"project_id": pid, "task_id": tid})


def _alert(pid: str, ref: str) -> str:
    return f"owner_act:{pid}:{ref}"


def says(r: dict) -> str:
    """The question in words made by code, never the model's."""
    t, r = r["target"], {"before": "", **r}
    return {"resume": f"Let {t} go on, which {'a standing order' if r.get('step') else 'the Owner'} had paused?", "unblock": f"Try {t} again?",
            "reorder": f"Move {t} before {r['before']} in the queue?",
            "pause": f"Pause {t} for 4 hours?" if not r.get("step") else f"Pause {t}?",
            "start": f"Start {t}" + (f" on {r['slot']}?" if r.get("slot") else " on a free slot?"),
            "move": f"Move the track of {t} to {r.get('slot')}?",
            "note": f"Give {t}'s next session a note?"}[r["act"]]


# ------------------------------------------------------------------------------- yes, no and Undo

def _get(svc, pid: str, i: Any) -> dict:
    ensure(svc.db)
    _refresh(svc, pid)
    r = svc.db.query_one(f"SELECT * FROM owner_acts WHERE id=? AND project=? AND {HERE}", (i if type(i) is int else -1, pid))
    if not r or r["status"] == "left":
        raise ChatError("no such question of the Owner", "not_found", 404)
    return r


def _gone(svc, pid: str, i: int, said: str) -> None:
    r = svc.db.query_one("SELECT ref FROM owner_acts WHERE id=?", (i,))
    if svc.db.execute_count("UPDATE owner_acts SET status='gone', said=? WHERE id=? AND status='asks'", (said, i)):
        svc.control._resolve(_alert(pid, r["ref"]), said)


def decide(svc, pid: str, i: Any, yes: bool, by: dict, plain: bool) -> None:
    """One person's yes or no, once. `by`: from `person`. `plain`: a sign-in that may not read a model's own words; it cannot say yes
    to a note it is not shown."""
    r, db, now, who = _get(svc, pid, i), svc.db, svc.control.clock(), by["name"]
    if r["status"] != "asks":
        raise ChatError(f"this question is over: {r['said'] or r['status']}", "stale", 409)
    if yes and plain and r["act"] == "note":
        raise ChatError("only an admin can say yes to a note: it holds a model's own words", "admin_only", 403)
    if yes:
        if stopped(db, pid):
            raise ChatError("Stop acting is pressed", "stopped", 409)
        source, no = _source(svc, pid, r["act"], bool(r["step"]))
        if no:
            raise ChatError(no, "away", 409)
    if not db.execute_count("UPDATE owner_acts SET status=?, by_who=?, by_way=?, by_ts=? WHERE id=? AND status='asks'",
                            ("sent" if yes else "no", who, by["way"], now, r["id"])):
        raise ChatError("somebody else answered it a moment ago", "stale", 409)
    svc.control._resolve(_alert(pid, r["ref"]), f"answered by {who}", "answered")
    if yes:
        _send(svc, r, {**_payload(r), "yes": by}, source, ACTOR, "action_id",
              says(r).rstrip("?") + f" (yes: {who})")


def _payload(r: dict) -> dict:
    return {"ref": r["ref"], "act": r["act"], "target": r["target"], "before": r["before"] or "",
            "stretch": _uj(r["stretch"], []), "text": r["text"] or "", "slot": r["slot"] or "",
            **({"order": r["step"]} if r["step"] else {}),
            "seen": {"state": r["state"], "move": r["move"], "slot": r["seen_slot"] or ""}}


def undo(svc, pid: str, i: Any, by: dict, keep: bool = False) -> None:
    """`keep`: a pause of the Owner stays, and is this person's from now on."""
    r, db, now, who = _get(svc, pid, i), svc.db, svc.control.clock(), by["name"]
    ref = secrets.token_hex(12)
    no = _no_undo(db, r, now) or ("only a pause can be kept" if keep and r["act"] != "pause" else "")
    source, away = _source(svc, pid)
    if no or away:
        raise ChatError(no or away, "stale", 409)
    if not db.execute_count("UPDATE owner_acts SET undo_by=?, undo_way=?, undo_ts=?, kept=?, undo_said='', "
                            "undo_action=? WHERE id=? AND (undo_action IS NULL OR undo_said != '')",
                            (who, by["way"], now, int(keep), "owner-act-" + ref, r["id"])):
        raise ChatError("somebody else took it back a moment ago", "stale", 409)
    _send(svc, r, {"ref": ref, "undo": r["ref"], "by": by, "keep": keep}, source, who, "undo_action",
          f"take back what the Owner did with {r['target']}")


def _send(svc, r: dict, payload: dict, source: str, actor: str, col: str, summary: str) -> None:
    """The one place where an act leaves the router. It is found again by its number (`ref`), which is written down
    before, so a stop right after it changes nothing."""
    aid = svc.control.owner_act(actor, r["project"], r["target"], payload, summary, source, TTL_S)
    svc.db.execute(f"UPDATE owner_acts SET {col}=? WHERE id=?", (aid, r["id"]))


def _known(c, a: dict, p: dict) -> bool:
    """Is this the act that a person said yes to, or took back, as it stands in the table of questions? An action
    that came into the list by another way is none."""
    undo = bool(p.get("undo"))
    r = c.execute("SELECT act, target, by_who, by_way, undo_by, undo_way, status, alone FROM owner_acts WHERE project=? AND "
                  "ref=?", (a["project_id"], p.get("undo") or p.get("ref"))).fetchone()
    if r is None:
        return False
    act, target, by, way, undo_by, undo_way, status, alone = tuple(r)
    if not undo and alone:                       # by itself: nobody said yes, and it says so
        return p.get("alone") is True and not p.get("yes") and not by and (act, status, target, p.get("target")) == (
            p.get("act"), "sent", a["task_id"], target)
    from foundry_coordinator.owner_acts import person as certain
    said = p.get("by") if undo else p.get("yes")
    return bool(certain(said)) and (said["name"], said["way"]) == ((undo_by, undo_way) if undo else (by, way)) and \
        target == a["task_id"] and (undo or (act, status) == (p.get("act"), "sent") and p.get("target") == target)


def may_go(svc, c, a: dict, source: str, now: float) -> Optional[str]:
    """Asked inside the claim with its own cursor `c`: "" = hand it out, a sentence = withdraw it, None = not to
    this source."""
    if (_uj(a["expected"], {}) or {}).get("source") != source:
        return None
    if now > float(a["expires_ts"] or 0):
        return "the coordinator fetched it too late"
    p = _uj(a["payload"], {}) or {}
    if not _known(c, a, p):
        return "nobody is known who said yes to it"
    if p.get("undo"):
        return ""                                # a person's own
    if c.execute("SELECT 1 FROM owner_acts_stop WHERE project IN ('', ?)", (a["project_id"],)).fetchone():
        return "Stop acting was pressed"
    cfg = OW.setting(svc, a["project_id"])
    # (when an order ends, what it had paused is asked for, whatever is switched on)
    if p.get("act") not in on(cfg) and not (p.get("order") and p.get("act") == "resume") or \
            p.get("alone") and cfg.acts.get(p["act"]) != "alone" or \
            p.get("order") and not cfg.orders and p.get("act") != "resume":
        return "it was switched off"
    from .owner_compare import _side
    rows = c.execute("SELECT actor FROM cc_actions WHERE project_id=? AND (task_id=? AND kind != 'owner_act' OR task_id='' AND "
                     "kind IN ('project_pause','project_resume','order_add','order_cancel')) AND status IN "
                     "('accepted','claimed')", (a["project_id"], a["task_id"])).fetchall()
    if any(_side(str(r[0] or "")) == "people" for r in rows):
        return "a person does something with it at this moment"
    return ""


# ------------------------------------------------------------------------------- what became of it

# "lost": the yes never reached the gate, so the same may be asked again at the next look
OVER = {"applied": "done", "rejected": "refused", "failed": "refused", "expired": "lost", "cancelled": "lost"}
NOBODY_SAID = "nobody answered in a day"


def _refresh(svc, pid: str) -> None:
    """What the coordinator answered, which questions are over, and how a sprint stands two hours later."""
    from foundry_coordinator.owner_acts import LATE
    db, now = svc.db, svc.control.clock()
    cfg = OW.setting(svc, pid)
    for r in db.query("SELECT o.*, a.status AS a_status, a.status_detail AS a_said, a.updated_ts AS a_ts, a.expires_ts "
                      "AS a_until FROM owner_acts o LEFT JOIN cc_actions a ON a.idem_key='owner-act-' || o.ref WHERE "
                      f"o.project=? AND o.status IN ('asks','sent') AND o.{HERE}", (pid,)):
        if r["status"] == "asks":
            t = _task(db, pid, r["target"])
            moved = (t.get("state"), _move(db, pid, r["target"])) != (r["state"], r["move"]) if r["act"] != "note" \
                else not t or t["state"] in OW.FINISHED
            if r["act"] == "reorder" and not moved:
                moved = _stretch(db, pid, r["target"], r["before"])[0] != _uj(r["stretch"], [])
            why = ("it was switched off" if r["act"] not in on(cfg) and not r["step"] else f"{r['target']} went on without it" if moved
                   else f"{r['target']} is not paused by the order any more" if r["step"] and order_of(t) != r["step"]
                   else NOBODY_SAID if now - r["ts"] > ASK_S and not r["step"] else "")
            if why:
                _gone(svc, pid, r["id"], why)
        elif r["a_status"] in OVER:
            db.execute("UPDATE owner_acts SET status=?, said=?, done_ts=? WHERE id=? AND status='sent'",
                       ("lost" if r["a_said"] == LATE else OVER[r["a_status"]], r["a_said"] or "", r["a_ts"], r["id"]))
        elif r["a_status"] == "accepted" and now > float(r["a_until"] or 0) or \
                not r["a_status"] and now - float(r["by_ts"] or now) > 2 * TTL_S:
            db.execute("UPDATE owner_acts SET status='lost', said=?, done_ts=? WHERE id=? AND status='sent'",
                       ("the coordinator did not fetch it", now, r["id"]))
    for r in db.query("SELECT o.id, o.kept, a.status AS s, a.status_detail AS said, o.undo_ts FROM owner_acts o LEFT JOIN cc_actions "
                      "a ON a.action_id=o.undo_action OR a.idem_key=o.undo_action WHERE o.project=? AND o.undo_action IS NOT NULL AND "
                      "o.undo_said='' AND o.status='done'", (pid,)):
        if r["s"] in OVER:
            db.execute("UPDATE owner_acts SET status=?, undo_said=? WHERE id=?",
                       (("kept" if r["kept"] else "undone") if r["s"] == "applied" else "done", r["said"] or r["s"], r["id"]))
        elif now - float(r["undo_ts"] or now) > 2 * TTL_S and (not r["s"] or r["s"] == "accepted"):
            db.execute("UPDATE owner_acts SET undo_said='the coordinator did not fetch it' WHERE id=?", (r["id"],))
    for r in db.query("SELECT id, target, done_ts FROM owner_acts WHERE project=? AND status='done' AND act IN "
                      "('resume','unblock','start') AND became IS NULL AND done_ts < ?", (pid, now - AFTER_S)):
        m = db.query_one("SELECT to_state FROM cc_transitions WHERE project_id=? AND task_id=? AND ts <= ? ORDER BY "
                         "src_id DESC LIMIT 1", (pid, r["target"], r["done_ts"] + AFTER_S)) or {}
        s = m.get("to_state") or ""
        db.execute("UPDATE owner_acts SET became=? WHERE id=?", (
            f"Two hours later it had {AGAIN} ({s})." if s in STOPPED else
            f"Two hours later it was {s}." if s else "", r["id"]))
    for act in ACTS:
        m = _mode(db, pid, act)
        if m.get("mode") == "alone":
            why = _not_held(db, pid, act, float(m["ts"] or 0))
            if why:
                _ask_again(svc, pid, act, why)


def _not_held(db, pid: str, act: str, since: float) -> str:
    """Why an act that goes by itself asks again: a person took one back or did the opposite within the hour, or two
    of them did not last."""
    from .owner_compare import _side
    rows = db.query("SELECT target, status, done_ts, became FROM owner_acts WHERE project=? AND act=? AND "
                    "alone=1 AND done_ts > ?", (pid, act, since))
    for r in rows:
        if r["status"] == "undone":
            return f"A person took one back ({r['target']})."
        if r["status"] != "done":
            continue
        if act in ("reorder", "move"):
            if _moved_by_hand(db, pid, act, r["target"], float(r["done_ts"] or 0)):
                return f"A person moved it within the hour ({r['target']})."
            continue
        if act not in ("resume", "start", "pause"):
            continue
        after = db.query("SELECT actor, from_state, to_state FROM cc_transitions WHERE project_id=? AND task_id=? AND "
                         "ts > ? AND ts <= ?", (pid, r["target"], r["done_ts"], r["done_ts"] + PEACE_S))
        if any(_side(x["actor"] or "") == "people" and (
                x["from_state"] == "PAUSED" if act == "pause" else x["to_state"] in ("PAUSED", "CANCELLED"))
                for x in after):
            return f"A person did the opposite within the hour ({r['target']})."
    bad = [r["target"] for r in rows if AGAIN in (r["became"] or "")]
    return f"Two of them did not last: {', '.join(bad[-2:])} stopped again." if len(bad) >= 2 else ""


def _moved_by_hand(db, pid: str, act: str, tid: str, ts: float) -> bool:
    """Did a person move this sprint in the queue, or its track, in the hour after `ts`: on the page, or as the comparison
    saw it in the coordinator's reports?"""
    from . import owner_compare as OC
    track = ((_uj(_task(db, pid, tid).get("data"), {}) or {}).get("queue") or {}).get("track") or ""
    for r in db.query("SELECT task_id, payload, actor FROM cc_actions WHERE project_id=? AND kind=? AND status='applied' AND "
                      "created_ts > ? AND created_ts <= ?",
                      (pid, "queue_reorder" if act == "reorder" else "track_set_slot", ts, ts + PEACE_S)):
        if OC._side((r["actor"] or "") + OC.PAGE) == "people" and (
                r["task_id"] == tid if act == "reorder" else track and (_uj(r["payload"], {}) or {}).get("name") == track):
            return True
    return OC.there(db) and any(tid in (_uj(r["ids"], []) or []) for r in db.query(
        "SELECT ids FROM owner_compare_acts WHERE project=? AND act=? AND side != 'coordinator' AND ts > ? AND ts <= ?",
        (pid, act, ts, ts + PEACE_S)))


def tick(svc, now: float) -> None:
    """With the router's look at the projects. Nothing when it was never on."""
    from . import owner_orders
    if not _there(svc.db):
        if not owner_orders.held(svc.db):
            return
        ensure(svc.db)                           # (a database from before the first order)
    for r in svc.db.query("SELECT DISTINCT project FROM owner_acts WHERE status IN ('asks','sent','done')"):
        _refresh(svc, r["project"])
    for pid, cfg in OW.settings(svc).items():
        for act in on(cfg):                      # (switched on by hand in the file: the two weeks begin now)
            if not _mode(svc.db, pid, act):
                svc.db.execute("INSERT INTO owner_acts_modes (project, act, mode, ts, by_who) VALUES (?,?,'ask',?,'')",
                               (pid, act, now))
        # (the rows of an order stay as long as an order can, and a no as long as the sprint is paused)
        svc.db.execute("DELETE FROM owner_acts WHERE project=? AND ts < ? AND status NOT IN ('asks','sent') AND "
                       "(step='' OR ts < ?) AND NOT (step != '' AND status='no' AND EXISTS (SELECT 1 FROM cc_tasks t WHERE "
                       "t.project_id=project AND t.task_id=target AND t.state='PAUSED'))", (pid, now - cfg.keep_days * 86400, now - 20 * 86400))
    owner_orders.tick(svc, now)


UNDO = {"resume": ("Pause it", "Its running session stops now. The work in its files stays."),
        "unblock": ("Pause it", "Its running session stops now. The work in its files stays."),
        "reorder": ("Put it back", "To its old place, when its neighbours are still there."),
        "note": ("Take it back", "While no session has read it."),
        "pause": ("Let it go on", "It goes on where it stopped."),
        "start": ("Pause it", "Its running session stops now. The track and the work in its files stay."),
        "move": ("Move it back", "To its old slot, when that is free and no session has worked on the new one.")}


def _no_undo(db, r: dict, now: float) -> str:
    if r["status"] != "done":
        return "there is nothing to take back"
    if now - float(r["done_ts"] or 0) > UNDO_S:
        return "it is more than a day old"
    t = _task(db, r["project"], r["target"])
    if not t or t["state"] in OW.FINISHED:
        return f"{r['target']} is finished"
    if r["act"] in ("resume", "unblock", "start") and t["state"] == "PAUSED":
        return f"{r['target']} is paused already"
    if r["act"] == "pause" and t["state"] != "PAUSED":
        return f"{r['target']} went on already"
    if r["act"] in ("resume", "unblock", "start"):
        from .owner_compare import _side
        m = db.query_one("SELECT actor FROM cc_transitions WHERE project_id=? AND task_id=? AND src_id > ? ORDER BY "
                         "src_id DESC LIMIT 1", (r["project"], r["target"], r["move"] or 0)) or {}
        if _side(m.get("actor") or "") == "people":
            return f"a person did something with {r['target']} since"
    if r["act"] == "note" and any(
            isinstance(m, dict) and m.get("action_id") == "internal:owner-note:" + r["ref"] and m.get("status") != "queued"
            for m in (_uj(t["data"], {}) or {}).get("operator_messages") or []):
        return "a session has the note already"
    return ""


def told(svc, pid: str, plain: bool) -> str:
    """For the chat with the Owner: what it asks and which orders are open, as a data block ("" = nothing)."""
    from . import owner_orders
    rows = [f"- It asks, and waits for a yes or a no on the page: {x['text']}" for x in asks(svc, pid)]
    rows += owner_orders.told(svc, pid, plain)
    sec = OW._secrets(svc) if rows else None
    return "" if not rows else "\n".join(["", "What is open now, on the Owner's card of the page:", "<<<DATA", *(
        OW._plain(sec, r, 700).replace("<<<", "<<").replace(">>>", ">>") for r in rows[:15]), "DATA>>>"])


def asks(svc, pid: str) -> list:
    """Its open questions, for the Overview's small card."""
    if not _there(svc.db):
        return []
    _refresh(svc, pid)
    return [{"task": r["target"], "text": says(r)} for r in svc.db.query(
        f"SELECT act, target, before, slot, step FROM owner_acts WHERE project=? AND status='asks' AND {HERE} ORDER BY id", (pid,))]


def view(svc, pid: str, plain: bool) -> Optional[dict]:
    """What the card and the drawer show. None = it was never on here, and is off."""
    db, now, cfg = svc.db, svc.control.clock(), OW.setting(svc, pid)
    if not _there(db):
        return {"on": on(cfg), "stopped": {}, "asks": [], "done": [], "counts": {}, "acts": ACTS,
                "ready": {} if plain else {a: enough(svc, pid, a) for a in ACTS if a != "unblock"}} if on(cfg) else None
    _refresh(svc, pid)
    rows = db.query(f"SELECT * FROM owner_acts WHERE project=? AND {HERE} ORDER BY id DESC LIMIT 60", (pid,))
    if not rows and not on(cfg) and not stopped(db, pid):
        return None
    out = []
    for r in rows:
        x = {k: r[k] for k in ("id", "act", "target", "before", "status", "ts", "done_ts", "became", "slot")}
        x.update(alone=bool(r["alone"]), order=bool(r["step"]))
        x.update(says=says(r), said=r["said"] or "", by=r["by_who"] or "", model="" if plain else r["model"] or "",
                 why="" if plain else r["why"] or "", text="" if plain else r["text"] or "",
                 yes=r["status"] == "asks" and not (plain and r["act"] == "note"))
        if plain and r["action_id"]:             # (the coordinator's reason can name a subscription)
            x["said"] = ""
        if r["act"] == "reorder":
            part = _uj(r["stretch"], [])
            x["passes"] = [p for p in part if p != r["target"] and (part[-1] == r["target"] or p != r["before"])]
        if r["undo_ts"]:
            x["undo"] = {"by": r["undo_by"], "ts": r["undo_ts"], "said": r["undo_said"] or "It is on its way."}
        if r["status"] == "done" and not (r["undo_ts"] and not r["undo_said"]):
            no = _no_undo(db, r, now)
            x.update(no_undo=no) if no else x.update(can_undo=dict(zip(("name", "hint"), UNDO[r["act"]])),
                                                     can_keep=r["act"] == "pause")
            if r["step"] and r["act"] == "pause" and "can_undo" in x:
                x["can_undo"]["hint"] = "It goes on where it stopped. The order goes on too."
        out.append(x)
    counts: dict = {}
    for r in db.query(f"SELECT act, status, by_who, COUNT(*) AS n FROM owner_acts WHERE project=? AND {HERE} AND by_who != '' AND step='' "
                      "GROUP BY act, status", (pid,)):
        n = counts.setdefault(r["act"], {"yes": 0, "no": 0, "undone": 0})
        n["no" if r["status"] == "no" else "yes"] += r["n"]
        n["undone"] += r["n"] if r["status"] == "undone" else 0
    return {"on": on(cfg), "stopped": stopped(db, pid), "asks": [x for x in out if x["status"] == "asks"],
            "done": [x for x in out if x["status"] != "asks"][:20], "counts": counts, "acts": ACTS,
            "ready": {a: enough(svc, pid, a) for a in ACTS if a != "unblock"} if cfg.enabled and not plain else {},
            "modes": {a: {"mode": m.get("mode"), "since": m.get("ts"), "why": m.get("why") or ""}
                      for a in ACTS for m in [_mode(db, pid, a)] if m},
            "problem": next((w for a in on(cfg) for w in [_source(
                svc, pid, a, cfg.acts[a] == "alone")[1]] if w), "")}
