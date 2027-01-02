"""What the watching Owner said it would do, beside what was really done (v0.181.434). It only records.

Nothing in here starts, pauses or sends anything, and no model is asked for it: it reads the looks the
Owner makes anyway (owner_watch.py), and the control center's own tables. What the Owner is asked is the
same with it and without it.

A *case* is one thing the Owner would have done: one action, one sprint or track, one situation. However many
looks say the same, it is one case. It ends when it was done, when something else happened to that sprint,
when the Owner names something else, or 24 hours after it was first said. Once it has ended it is never opened
again: said again after that it is a new case, with its own time.

    same        a person did the same, for certain after the Owner had said so, and nothing else had
                happened to that sprint in between
    different   a person did something else with it, or started another sprint instead
    unsure      it cannot be told. Every doubt ends here
    itself      the coordinator did it by itself
    again       the Owner named something else later, or one act had made another case the same already
    nobody      nobody did it within the day

Only `same` and `different` are counted, up to 10 and 20. Later somebody decides by them what the Owner may do
alone, so a figure that is too good is the worst fault this file can have.

An *act* is something that really happened. Whoever decides for the owner counts as a person: the owner on
the page, in the chat or on the phone, and an agent that works for them on the command line. What the
coordinator does by itself is known by the names and reasons it writes (`OWN`, `OWN_WHY`) and stands apart. An
act the Owner had not said is "not said".

Times are compared in the router's clock. The moment the coordinator names is used only while its clock is
right (`_clock`), and what is read from its report is "not before the report that did not have it yet".

The figures are kept for each model by itself, by its id in the router's own list of models: the same id at
another connection is the same model, another id (a date in it, a provider before it) is another. A case
belongs to the model that said it, and two models that say the same have a case each. What nobody had said
belongs to the model that answered the last look before it, or to the picked one when there was none.

Off as delivered, for each project: `owner_watch.projects.<id>.compare`. Its tables are made when it is
switched on, and not before.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Optional

from .chat_engine import _s, _uj

log = logging.getLogger(__name__)

HOUR, DAY = 3600.0, 86400.0
ENOUGH = (10, 20)                        # how many cases the page counts up to
RULE = 1                                 # the way of counting. Raise it when a case would be judged otherwise:
#                                          rows of another rule stay, and are never counted with these
CASE_S = DAY                             # a case ends so long after it was first said
CLOCKS_S = 60                            # the coordinator's clock may be so far from the router's
QUEUE_S = 120                            # a changed queue is reported so soon after the change
START_S = 600                            # a track that was started is reported so soon after its sprint began
BEHIND_S = 300                           # the page says when it has not been compared for so long
ACTION_S = 12 * HOUR                     # a pause waits for its session: how long after the click it may come
CASES, LISTED = 5000, 20                 # kept for a model in a project, and shown for an action

ACTS = {
    "start": "Start a sprint, or fill a free slot", "move": "Move a track to another slot",
    "unblock": "Try a stopped sprint again", "pause": "Pause a sprint", "resume": "Let a paused sprint go on",
    "reorder": "Change the order of the queue", "more_time": "Give a sprint more time",
    "note": "Give a sprint a note", "project_pause": "Pause the project",
    "project_resume": "Let the project go on",
}
# what the Owner can say (owner_watch.DO) that is compared. The rest stays in the log only
SAID = {"start": "start", "track_start": "start", "track_move": "move", "unblock": "unblock", "pause": "pause",
        "resume": "resume", "reorder": "reorder", "more_time": "more_time", "note": "note",
        "project_pause": "project_pause", "project_resume": "project_resume"}
PROJECT = ("project_pause", "project_resume")
BY_ALL = ("start", "move")               # what the coordinator chooses too: shown, and not counted
# a person who does one of these with a sprint has decided about it, whatever the Owner said
DECIDES = ("start", "move", "unblock", "pause", "resume", "cancel", "approve", "send_back")
GO_ON = ("start", "resume", "unblock")   # three words that a model mixes up: one for another is not certain
PAGE = " (control center)"               # a click, or a card in a chat: behind it stands the person's name
# What the coordinator, its Lead and its repairs write as the one who did it (foundry_coordinator). Everybody
# else counts as a person, also where no name is given: the command line writes "operator" for a pause, a
# "go on" and a "try again", and nothing for a changed queue, a changed slot or a paused project.
OWN = re.compile(r"""(?ix)^(?:
    engine | foundry(?:[:\ ].*)?                                             # its timer
  | coordinator(?:\ \((?:after\ upgrade,.*|decision\ timeout\))|\ vision\ reviewer)?   # going on after an update; its defaults
  | client-update | supervisor                                              # updates, which pause every project
  | self_heal | crash_guard | prep_queue(?::.*)? | skills_install\b.*        # its repairs and its queue of commits
  | policy(?::.*)? | delegated_policy\b.* | standing_budget\b.* | timeout[_\ ]default | infra | renewal   # its rules
  | order(?::.*)?                                                           # a standing order that is due
  | lead_manager(?::.*)? | helper:.* | session\ \S+ | model:.*          # the Lead, its helpers, sessions, judges
  | merge | merge_repair | slot\ pool | slot_pool                           # merges, and slots between projects
  | slot[_ ]?fill | lane[_ ]plan\b.*                                        # a free slot, and planned lanes
  | foundry:owner-watch | foundry-owner-watch                               # this Owner, and what it did (owner_acts.py)
)$""")
# the prep queue holds sprints and lets them go without its name ("operator"): these words are only its own
OWN_WHY = re.compile(r"^(?:waits for prep commit |hold released by operator$)")
NO_NAME = ("", "operator")               # nobody is named: a person, or a session of the coordinator's own that
#                                          used the command line. It counts, and the page says how many
# A pause of the whole project by a standing order, or by an update of an older client, is known by its note
PAUSE_NOTE = {"standing order ": "order", "supervisor upgrade ": "supervisor", "paused for the update to ": "client-update"}
# moves of a sprint that are part of something else, and no act by themselves
PART_OF = re.compile(r"^(?:project paused now by |project resumed by |project resumed after upgrade |"
                     r"operator pause-and-steer \(|continue with operator instruction$|\d+ more minutes from )")
STUDIO = "Studio reserved for the owner until "
# a condition is no "I would do it now"
MAYBE = re.compile(r"(?i)\b(?:if|unless|once|when|until|as soon as|as long as|in case|provided|later|tomorrow|tonight|"
                   r"this evening|next (?:week|day|morning)|in \d+ ?(?:m|min|minutes?|h|hours?)|at \d+[:.]\d\d)\b")
THEN = re.compile(r"(?i)\b(?:after|afterwards|then)\b")     # in the order of the queue that is a place
NOT_IT = re.compile(r"(?i)\b(?:not|except|but|other than|instead of|rather than)\b")

SCHEMA = [
    "CREATE TABLE IF NOT EXISTS owner_compare_state (project TEXT PRIMARY KEY, data TEXT)",
    # `moved`: the last move of a sprint (src_id) when it was said, `at` the same for a track; `until`: when the
    # Owner named something else; `doubt`: why it can never be the same; `act_id`: what ended it
    """CREATE TABLE IF NOT EXISTS owner_compare_cases (
      id INTEGER PRIMARY KEY AUTOINCREMENT, project TEXT, rule INTEGER, act TEXT, subject TEXT, ids TEXT,
      place TEXT, at TEXT, moved INTEGER, begun REAL, said REAL, last REAL, looks INTEGER DEFAULT 1, model TEXT,
      until REAL, doubt TEXT DEFAULT '', outcome TEXT DEFAULT '', done REAL, by_who TEXT, side TEXT, why TEXT,
      unnamed INTEGER DEFAULT 0, act_id INTEGER)""",
    "CREATE INDEX IF NOT EXISTS idx_owner_compare_cases ON owner_compare_cases(project, act, subject)",
    # `first`: the sprint a track begins with; `src`: the sprint's move behind it; `sure`: not before this
    """CREATE TABLE IF NOT EXISTS owner_compare_acts (
      id INTEGER PRIMARY KEY AUTOINCREMENT, project TEXT, rule INTEGER, ref TEXT, act TEXT, both INTEGER DEFAULT 0,
      ids TEXT, first TEXT, place TEXT, src INTEGER, ts REAL, sure REAL, seen REAL, by_who TEXT, side TEXT,
      unnamed INTEGER DEFAULT 0, click TEXT, odd TEXT, looked INTEGER DEFAULT 0, model TEXT, case_id INTEGER)""",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_owner_compare_acts ON owner_compare_acts(project, rule, ref)",
]
TABLES = ("owner_compare_state", "owner_compare_cases", "owner_compare_acts")


def ensure(db) -> None:
    for sql in SCHEMA:
        db.execute(sql)


def there(db) -> bool:
    return bool(db.query_one("SELECT 1 AS x FROM sqlite_master WHERE type='table' AND name=?", (TABLES[2],)))


def _state(db, pid: str) -> dict:
    r = db.query_one("SELECT data FROM owner_compare_state WHERE project=?", (pid,))
    return _uj((r or {}).get("data"), {}) or {}


def _keep(db, pid: str, st: dict) -> None:
    db.execute("INSERT INTO owner_compare_state (project, data) VALUES (?,?) ON CONFLICT(project) DO "
               "UPDATE SET data=excluded.data", (pid, json.dumps(st, separators=(",", ":"))))


def _fresh(db, now: float, old: Optional[dict] = None) -> dict:
    """A new place to read on from. What was counted before (`old`) stays, when it was counted the same way."""
    from .owner_watch import _top
    old = old or {}
    same = old.get("rule") == RULE
    return {"rule": RULE, "began": same and old.get("began") or now, "since": now, "moves": _top(db, "cc_transitions"),
            "seen": now, "tracks": None, "tracks_at": now, "order": None, "order_at": now, "paused": None,
            "paused_at": now, "pause": {}, "upgraded": None, "flips": old.get("flips") or 0, "used": old.get("used") or [], "clock": None,
            "models": same and old.get("models") or {}, "ends": []}


def picked(svc, pid: str) -> str:
    """The model that is picked now: the first of the list, or of the persona's own, reachable or not. "" = none."""
    from . import owner_watch as OW
    from .judgeproto import is_fable
    from .persona_list import _jl, fixed
    cfg = OW.setting(svc, pid)
    if cfg.persona:
        p = svc.personas.get(cfg.persona) or {}
        own, pins = fixed(p), _jl(p.get("pinned_models"))
        ids = [m for m in pins if m in own] + [m for m in own if m not in pins]
    else:
        ids = [r.model for r in cfg.routes]
    return next((m for m in ids if not is_fable(m)), "")


def _tally(st: dict, model: str, now: float) -> dict:
    """What is counted for one model besides its cases."""
    m = st["models"].setdefault(model, {"looks": 0, "paid": 0, "local": 0})
    m["last"] = now
    return m


def _place(db, pid: str, now: float) -> dict:
    st = _state(db, pid)
    if st and st.get("rule") != RULE:          # (also after going back to an older router)
        _shut(db, pid, now, "the way of counting was changed before anything happened")
        return _fresh(db, now, st)
    return st if st and not st.get("off") else _fresh(db, now, st)


def _shut(db, pid: str, now: float, why: str) -> None:
    """What is still open can never be told."""
    db.execute("UPDATE owner_compare_cases SET outcome='unsure', done=?, why=? WHERE project=? AND outcome=''",
               (now, why, pid))


def _list(v: Any) -> list:
    return v if isinstance(v, list) else []


# ------------------------------------------------------------------------------- the hooks of owner_watch

def tick(svc, on: set, now: float) -> None:
    """Once a minute, for the projects that are not compared (`on`: those that are). What was still open when
    it was switched off can never be told."""
    from .owner_watch import _LOCK
    db = svc.db
    try:
        if not there(db):
            return
        with _LOCK:                            # (a project that is removed just now writes nothing any more)
            for r in db.query("SELECT project, data FROM owner_compare_state"):
                st = _uj(r["data"], {}) or {}
                if r["project"] in on or st.get("off"):
                    continue
                _shut(db, r["project"], now, "the comparison was switched off before anything happened")
                _keep(db, r["project"], {**st, "off": now})
    except Exception:
        log.exception("the comparison of the watching Owner could not be closed")


def look(svc, pid: str, now: float, co: dict) -> None:
    """Once a minute, for a project that is compared: what was done since the last time, and which cases that
    ends. It never stops the watching."""
    from .owner_watch import setting
    db = svc.db
    try:
        cfg = setting(svc, pid)
        if not (cfg.enabled and cfg.compare):
            return                             # switched off, or the project was removed, while this waited
        ensure(db)
        st = _place(db, pid, now)
        st["picked"] = picked(svc, pid)
        _clock(st, co, now)
        _moves(db, pid, st, now, co)
        _actions(db, pid, st, now, co)
        if co.get("fresh"):
            at = min(float(co.get("last_seen") or 0), now)      # what it reports is as old as its report
            _tracks(db, pid, st, co.get("tracks"), now, at)
            _order(db, pid, st, now, min(_rows_at(svc, pid) or float(st["order_at"]), now))
            _paused(db, pid, st, co.get("board"), now, at)
        _settle(db, pid, st, now, co)
        if int(now // HOUR) != int(float(st.get("seen") or 0) // HOUR):
            _prune(db, pid, now)
        st["seen"] = now
        _keep(db, pid, st)
    except Exception:
        log.exception("what the watching Owner of %s said could not be compared", pid)


def _rows_at(svc, pid: str) -> float:
    """How old the rows of the sprints are: they come another way than the coordinator's report, and may be late
    while that is on time. What sends them says each 15 seconds whether everything had arrived. 0 = nobody says so now."""
    return max((float(s.get("last_seen") or 0) for s in svc.control.sources([]) if s.get("kind") == "bridge" and pid in (
        (s.get("detail") or {}).get("projects") or []) and not s["detail"].get("backoff_s")), default=0.0)


def _clock(st: dict, co: dict, now: float) -> None:
    """Is the coordinator's clock the router's? Each report says when it was sent, and the router knows when it
    came. For a day after a wrong one no moment the coordinator names is used."""
    if co and (co.get("sent") is None or abs(float(co["sent"]) - float(co.get("last_seen") or 0)) > CLOCKS_S):
        st["clock"] = now
    elif st.get("clock") and now - st["clock"] > DAY:
        st["clock"] = None


def split(marks: list, total: int) -> list:
    """[(model, is it paid, its tokens)] of one look. `marks`: (model, paid, the tokens before it) for each
    model that was asked."""
    ends = [m[2] for m in marks[1:]] + [total]
    return [(model, bool(paid), end - n) for (model, paid, n), end in zip(marks, ends)]


def said(svc, pid: str, rid: int, row: dict, tokens: Optional[list] = None) -> None:
    """A look has ended: what it said, from this moment on. `tokens`: split(); they count also when it said
    nothing, for each model that was asked."""
    from . import owner_watch as OW
    db = svc.db
    try:
        cfg = OW.setting(svc, pid)
        if not (cfg.enabled and cfg.compare):
            return
        ensure(db)
        now = svc.control.clock()
        st = _place(db, pid, now)
        for model, paid, n in tokens or []:
            _tally(st, model, now)["paid" if paid else "local"] += int(n)
        if row.get("state") == "done":
            begun = float((db.query_one("SELECT ts FROM owner_watch_log WHERE id=?", (rid,)) or {}).get("ts") or now)
            model = str(row.get("model") or "")
            _tally(st, model, now)["looks"] += 1
            # (one older than two days stays: what is done next belongs to the model of the last look)
            n = sum(t < now - 2 * DAY for t, _ in st["ends"])
            st["ends"] = st["ends"][max(0, n - 1):][-500:] + [[now, model]]
            names = _names(db, pid, OW.coordinator(svc.control, pid))
            for w in row.get("would") or []:
                if SAID.get(w.get("do")):
                    for c in _read(names, SAID[w["do"]], w):
                        _case(db, pid, st, names, c, begun, now, model)
        _keep(db, pid, st)
    except Exception:
        log.exception("what the watching Owner of %s said could not be kept for the comparison", pid)


def user_gone(db, user: str) -> None:
    """A deleted user's name does not stay on what they did."""
    if there(db):
        for t in TABLES[1:]:
            db.execute(f"UPDATE {t} SET by_who='' WHERE by_who IN (?,?)", (user, f"user:{user}"))


def project_gone(db, pid: str) -> None:
    if there(db):
        db.execute("DELETE FROM owner_compare_state WHERE project=?", (pid,))
        db.execute("DELETE FROM owner_compare_cases WHERE project=?", (pid,))
        db.execute("DELETE FROM owner_compare_acts WHERE project=?", (pid,))


def _prune(db, pid: str, now: float) -> None:
    db.execute("DELETE FROM owner_compare_acts WHERE project=? AND seen < ? AND act NOT IN "
               f"({', '.join('?' * len(ACTS))})", (pid, now - 3 * DAY, *ACTS))
    # what the coordinator does by itself all day is no figure, except starts and moves
    db.execute("DELETE FROM owner_compare_acts WHERE project=? AND seen < ? AND side='coordinator' AND case_id IS NULL "
               "AND act NOT IN (?,?)", (pid, now - 3 * DAY, *BY_ALL))
    # the newest of each model: one in use never pushes out another's
    db.execute("DELETE FROM owner_compare_cases WHERE id IN (SELECT id FROM (SELECT id, ROW_NUMBER() OVER (PARTITION BY "
               "model ORDER BY id DESC) AS n FROM owner_compare_cases WHERE project=?) WHERE n > ?)", (pid, CASES))
    db.execute("DELETE FROM owner_compare_acts WHERE id IN (SELECT id FROM (SELECT id, ROW_NUMBER() OVER (PARTITION BY "
               "model ORDER BY id DESC) AS n FROM owner_compare_acts WHERE project=?) WHERE n > ?)", (pid, CASES))


# ------------------------------------------------------------------------------- what the Owner named

def _names(db, pid: str, co: dict) -> dict:
    """What a text can name: {sprints, tracks, slots} as {small letters: as it is called}, the sprints of each
    track, and the slot it is on."""
    sprints = {r["task_id"].lower(): r["task_id"] for r in
               db.query("SELECT task_id FROM cc_tasks WHERE project_id=?", (pid,))}
    tracks, slots, of, on, cur, live_ = {}, {}, {}, {}, {}, set()
    for t in _list((co.get("tracks") or {}).get("tracks")):
        if not isinstance(t, dict) or not t.get("name"):
            continue
        name, live = str(t["name"]), t.get("state") in ("planned", "running")
        ids = [str(s.get("task_id")) for s in _list(t.get("sprints")) if isinstance(s, dict) and s.get("task_id")]
        sprints.update({i.lower(): i for i in ids})
        if live or name not in of:
            tracks[name.lower()], of[name], on[name] = name, ids, t.get("slot")
            cur[name] = str(t.get("current_sprint") or "") or next(iter(ids), "")
            live_ |= {name} if live else set()
        if t.get("slot"):
            slots[_slot(str(t["slot"]))] = str(t["slot"])
    for s in _list((co.get("board") or {}).get("seats")):
        if isinstance(s, dict) and s.get("kind") == "slot" and s.get("seat"):
            slots[_slot(str(s["seat"]))] = str(s["seat"])
    return {"sprints": sprints, "tracks": tracks, "slots": slots, "of": of, "on": on, "cur": cur, "live": live_}


def _slot(s: str) -> str:
    """ "Slot 3", "slot_3" and "slot-3" are one."""
    return re.sub(r"^(slot)[\s_-]*(\w+)$", r"\1-\2", s.strip().lower())


def _in(text: str, known: dict) -> list:
    """The known names in a text, each once, in its order."""
    whole = text.strip().lower()
    if whole in known:
        return [known[whole]]
    words = [w.rstrip(".-_").lower() for w in re.findall(r"\w[\w.\-]*", text)]
    return list(dict.fromkeys(known[w] for w in words if w in known))


def _slots_in(text: str, known: dict) -> list:
    got = _in(text, known)
    for m in re.finditer(r"(?i)\bslot[\s_-]*(\w+)", text):
        s = known.get(_slot("slot " + m.group(1)))
        if s and s not in got:
            got.append(s)
    return got


def _where(text: str, names: dict, here: Optional[str] = None) -> Optional[str]:
    """The slot a text names: None = none, "?" = more than one, "" = off its slot. `here`: where it is now."""
    got = [s for s in _slots_in(text, names["slots"]) if s != here]
    if got:
        return got[0] if len(got) == 1 else "?"
    return "" if re.search(r"(?i)\b(?:home|no slot|off its slot)\b", text) else None


def _queue_place(text: str, ids: dict, me: str) -> str:
    """ "before X", "after X", "first", "last", or "?": where in the queue a text wants a sprint."""
    got = []
    for m in re.finditer(r"(?i)\b(before|ahead of|above|in front of|after|behind|below)\s+(?:sprint\s+)?(\w[\w.\-]*)", text):
        x = ids.get(m.group(2).rstrip(".-_").lower())
        if x and x != me:
            got.append(("after " if m.group(1).lower() in ("after", "behind", "below") else "before ") + x)
    if not got:
        if re.search(r"(?i)\b(?:first|front|top|head)\b", text):
            got.append("first")
        if re.search(r"(?i)\b(?:last|end|bottom|back)\b", text):
            got.append("last")
    return got[0] if len(got) == 1 else "?"


def _plain(text: str, names: list) -> bool:
    """Does a text that names several things only name them ("S-1, S-2 and S-3")? "S-1, not S-2" does not."""
    for n in sorted(names, key=len, reverse=True):
        text = re.sub(rf"(?i)(?<![\w.\-]){re.escape(n)}(?![\w\-])", " ", text)
    return not re.sub(r"(?i)\b(?:and|sprints?|tracks?)\b|[\s,;&+.()\"']", "", text)


def _minutes(text: str) -> Optional[str]:
    """ "60 min" for the time a text names, None = it names none, "?" = more than one."""
    got = {int(float(n) * (60 if u.lower().startswith("h") else 1))
           for n, u in re.findall(r"(?i)\b(\d+(?:\.\d+)?)\s*(?:more\s+)?(min|m\b|h)", text)}
    return None if not got else f"{got.pop()} min" if len(got) == 1 else "?"


def _read(names: dict, act: str, w: dict) -> list:
    """The cases one suggestion is about, as {act, ids, place, raw, doubt}; no `ids` = it is not clear of what
    it speaks. `doubt`: why it can never be the same."""
    target, detail = str(w.get("target") or ""), str(w.get("detail") or "")
    both = f"{target} {detail}"
    doubt = "it said so on a condition, or for later" if MAYBE.search(both) or act != "reorder" and THEN.search(both) else ""

    def case(ids, place=None, raw=""):
        return {"act": act, "ids": ids, "place": place, "raw": raw, "doubt": doubt}
    if act in PROJECT:
        return [case([])]
    sprints, tracks = _in(target, names["sprints"]), _in(target, names["tracks"])
    vague = [case([], raw=_s(target or detail, 80))]
    if NOT_IT.search(target) or len(sprints + tracks) > 1 and not _plain(target, sprints + tracks):
        return vague                       # "S-1 or S-2" names everything, and means one
    if act == "start":
        ids = sprints or [x for t in tracks[:1] for x in names["of"][t] or [t]] if len(tracks) < 2 or sprints else []
        if not ids:
            ids = _in(detail, names["sprints"])
            ids = ids if len(ids) < 2 or _plain(detail, ids) else []
        return [case(ids, _where(both, names))] if ids else vague
    if not sprints and not tracks:
        sprints = _in(detail, names["sprints"])
        sprints = sprints if len(sprints) == 1 else []
    if act == "move":
        tracks = tracks or [t for t in names["of"] if t in names["live"] and set(sprints) & set(names["of"][t])]
        return [case([t], _where(both, names, names["on"].get(t))) for t in tracks] or vague
    sprints = sprints or [names["cur"][t] for t in tracks if names["cur"].get(t)]
    return [case([x], _queue_place(detail, names["sprints"], x) if act == "reorder" else
                 _minutes(both) if act == "more_time" else None) for x in sprints] or vague


def _track_at(names: dict, c: dict) -> str:
    """Where a track stands: another slot, another sprint, or its end is another situation."""
    t = c["ids"][0]
    return f"{names['cur'].get(t)}|{names['on'].get(t)}" if t in names["live"] else "ended"


def _wrote(db, pid: str, names: dict, c: dict, begun: float, now: float) -> bool:
    """Had a person named it to the Owner before? Then it may only have said their words again. What counts is the
    last day, however much it is; what goes along with every look, however old it is (owner_chat.lately); and
    what it remembers."""
    from .owner_chat import LAST
    have = {r["name"] for r in db.query("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'owner_chat_%'")}
    texts = []
    if "owner_chat_memory" in have:
        texts = db.query("SELECT text FROM owner_chat_memory WHERE project=? AND state='on'", (pid,))
    if "owner_chat_msgs" in have:
        texts += db.query("SELECT text FROM owner_chat_msgs WHERE project=? AND role='person' AND ts >= ?", (pid, now - DAY))
        for plain in (0, 1):                   # (a look for somebody who sees no figures has other messages)
            texts += db.query(
                "WITH l AS (SELECT id, answers FROM owner_chat_msgs WHERE project=? AND state='done' AND role IN "
                "('person','owner') AND (?=0 OR open=1) AND ts <= ? ORDER BY id DESC LIMIT ?) SELECT text FROM owner_chat_msgs "
                "WHERE role='person' AND (id IN (SELECT id FROM l) OR id IN (SELECT answers FROM l))", (pid, plain, begun, LAST))
    texts = [str(r["text"] or "") for r in texts]
    if c["act"] in PROJECT:
        return any(re.search(r"(?i)\b(?:project|everything|all)\b", x) for x in texts)
    # a track and its sprints are one: somebody names the sprint, and the Owner its track
    tracks = [t for t, ids in names["of"].items() if t in c["ids"] or set(ids) & set(c["ids"])]
    known = {x.lower(): x for x in [*c["ids"], *tracks, *(i for t in tracks if t in c["ids"] for i in names["of"][t])]}
    return any(_in(x, known) for x in texts)


def _case(db, pid: str, st: dict, names: dict, c: dict, begun: float, now: float, model: str) -> None:
    """One thing it said. It goes to the open case that means the same, or it is a new one. A case that has
    ended is never opened again, and no case ever gets an earlier time."""
    vague = not c["ids"] and c["act"] not in PROJECT
    subject = "?" + c["raw"].lower() if vague else " ".join(sorted(c["ids"]))
    more = ("UPDATE owner_compare_cases SET last=?, looks=looks+1 WHERE id=?",)
    old = db.query_one("SELECT * FROM owner_compare_cases WHERE project=? AND rule=? AND model=? AND act=? AND subject=? "
                       "ORDER BY id DESC LIMIT 1", (pid, RULE, model, c["act"], subject))
    if old and old["last"] == now:
        return                                 # said twice in one answer
    if old and old["outcome"] and not old["until"] and (
            old["done"] >= begun - (CLOCKS_S if old["act_id"] else 0) or vague and now - old["last"] < DAY):
        db.execute(more[0], (now, old["id"]))  # this look had begun before that was done: the same words still
        return
    for o in db.query("SELECT * FROM owner_compare_cases WHERE project=? AND rule=? AND model=? AND act=? AND outcome='' "
                      "AND until IS NULL", (pid, RULE, model, c["act"])):
        ids = _uj(o["ids"], []) or []
        if not (set(ids) & set(c["ids"]) or c["act"] in PROJECT):
            continue
        if o["last"] == now:
            return                             # the same sprint in other words, in one answer
        if (o["subject"], o["place"]) == (subject, c["place"]) and now < o["said"] + CASE_S and not _after(db, pid, o) \
                and (c["act"] != "move" or o["at"] == _track_at(names, c)):
            db.execute(more[0] if not c["doubt"] or o["doubt"] else more[0].replace(" WHERE", ", doubt=? WHERE"),
                       (now, o["id"]) if not c["doubt"] or o["doubt"] else (now, c["doubt"], o["id"]))
            return
        # it means something else now. What was done before this moment still belongs to the old words
        db.execute("UPDATE owner_compare_cases SET until=? WHERE id=?", (now, o["id"]))
    doubt, moved = c["doubt"], 0
    if not vague:
        moved = (db.query_one("SELECT MAX(src_id) AS n FROM cc_transitions WHERE project_id=? AND ts < ?", (pid, begun))
                 or {}).get("n") or 0
        if not doubt and _wrote(db, pid, names, c, begun, now):
            doubt = "somebody had written to the Owner about it before"
    db.execute("INSERT INTO owner_compare_cases (project, rule, act, subject, ids, place, at, moved, begun, said, last, "
               "model, doubt, outcome, done, why) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
               (pid, RULE, c["act"], subject, json.dumps(c["ids"]), c["place"],
                _track_at(names, c) if c["act"] == "move" and not vague else "", moved, begun, now, now, model, doubt,
                "unsure" if vague else "", now if vague else None,
                "it does not name one sprint or track that is known here" if vague else ""))


def _after(db, pid: str, c: dict) -> list:
    """The moves of a case's sprints since it was said (the Owner had not seen them when it began to look)."""
    ids = _uj(c["ids"], []) or [] if isinstance(c["ids"], str) else c["ids"]
    if not ids:
        return []
    return db.query("SELECT src_id, ts, from_state, to_state FROM cc_transitions WHERE project_id=? AND task_id IN "
                    f"({', '.join('?' * len(ids))}) AND (src_id > ? OR ts > ?) ORDER BY src_id",
                    (pid, *ids, c["moved"] or 0, c["begun"] + CLOCKS_S))


# ------------------------------------------------------------------------------- what was really done

def _side(who: str, why: str = "") -> str:
    """people, coordinator, or "" = nobody is named (it counts as a person)."""
    bare = who.removesuffix(PAGE)
    if bare == who or bare.startswith("foundry:"):       # (a click has a person's name, whatever that is)
        if OWN.match(bare) or OWN_WHY.match(why):
            return "coordinator"
    return "people" if who else ""


def _click(db, pid: str, st: dict, kinds: tuple, upto: float, done: float, match, once: bool = True) -> Optional[dict]:
    """The click on the page, or the order from a chat, behind something the coordinator reports. The oldest
    one that fits: a click explains one change only (`once`), and none that came after it (`upto`) or that had been
    carried out long before it (`done`)."""
    for r in db.query("SELECT action_id, actor, kind, task_id, payload, created_ts FROM cc_actions WHERE "
                      f"project_id=? AND kind IN ({', '.join('?' * len(kinds))}) AND created_ts BETWEEN ? AND ? "
                      "AND status NOT IN ('rejected','failed','expired','cancelled') AND (status != 'applied' OR "
                      "COALESCE(updated_ts, created_ts) >= ?) ORDER BY created_ts",
                      (pid, *kinds, upto - ACTION_S, upto + 2 * CLOCKS_S, done - 2 * CLOCKS_S)):
        if r["action_id"] not in st["used"] and match(r, _uj(r["payload"], {}) or {}):
            if once:
                st["used"] = st["used"][-500:] + [r["action_id"]]
            return r
    return None


def _act(db, pid: str, st: dict, now: float, ref: str, act: str, ids: list, ts: float, who: str = "", why: str = "",
         place: Optional[str] = None, sure: Optional[float] = None, asked: Optional[dict] = None, first: str = "",
         since: Optional[float] = None, both: bool = False, odd: str = "", src: Optional[int] = None) -> None:
    """One thing that was done. `sure`: it was certainly not done before this moment, in the router's clock; None =
    the coordinator names the moment. `asked`: the click it comes from, whose moment and name count."""
    side = _side(who, why)
    if asked:
        ts = sure = float(asked["created_ts"] or 0)
        who = str(asked["actor"] or "")
        side = _side(who + PAGE)
    elif sure is None:
        sure = 0.0 if st["clock"] else ts - CLOCKS_S
    ts, who = min(ts, now), who.removesuffix(PAGE)
    frm = max(ts - DAY, since or 0.0)
    db.execute("INSERT OR IGNORE INTO owner_compare_acts (project, rule, ref, act, both, ids, first, place, src, ts, sure, "
               "seen, by_who, side, unnamed, click, odd, looked, model) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
               (pid, RULE, ref, act, int(both), json.dumps(ids), first, place, src, ts, min(sure, now), now, _s(who, 80),
                side, int(not asked and side != "coordinator" and who in NO_NAME), (asked or {}).get("action_id"), odd,
                int(any(frm <= t <= ts for t, _ in st["ends"])), _before(db, pid, st, ts)))


def _before(db, pid: str, st: dict, ts: float) -> str:
    """The model that answered the last look before this moment, or the picked one when there was none."""
    got = [m for t, m in st["ends"] if t <= ts]
    if got:
        return got[-1]
    # a look from before it was switched on
    r = db.query_one("SELECT model FROM owner_watch_log WHERE project=? AND kind='wake' AND state='done' AND ts <= ? "
                     "ORDER BY id DESC LIMIT 1", (pid, min(ts, st["since"]))) or {}
    return str(r.get("model") or st.get("picked") or "")


def _moves(db, pid: str, st: dict, now: float, co: dict) -> None:
    """The sprints' moves since the last time, whoever made them."""
    from .owner_watch import STOPPED, _top, _word
    top = _top(db, "cc_transitions")
    # (the table was packed and counts anew: by the time then, like owner_watch._moves)
    where, frm = ("ts > ?", float(st["seen"])) if top < st["moves"] else ("rowid > ?", st["moves"])
    rows = db.query("SELECT rowid AS n, task_id, src_id, ts, from_state, to_state, actor, data FROM cc_transitions "
                    f"WHERE {where} AND project_id=? AND ts >= ? ORDER BY rowid LIMIT 2000", (frm, pid, st["since"]))
    st["moves"] = rows[-1]["n"] if len(rows) == 2000 else max([top, *(r["n"] for r in rows)])
    on_track = {str(s.get("task_id")) for t in _list((co.get("tracks") or {}).get("tracks")) if isinstance(t, dict)
                for s in _list(t.get("sprints")) if isinstance(s, dict)}
    for r in rows:
        tid, a, b, ts, who = r["task_id"], r["from_state"], r["to_state"], float(r["ts"] or now), str(r["actor"] or "")
        d = _uj(r["data"], {}) or {}
        why = str(d.get("reason") or d.get("blocker") or d.get("resumed") or d.get("resolution") or "")
        word = _word(a, b)
        if word == "start":
            # on a track the track's start is the act. In the main line it is the first session
            if b != "IMPLEMENTING" or tid in on_track or _queue(db, pid, tid).get("track") or _ran(db, pid, tid, r["src_id"]):
                continue
        elif word in ("resume", "unblock") and b in STOPPED or word not in DECIDES:
            continue
        elif word not in ACTS and _side(who, why) == "coordinator":
            continue
        if PART_OF.match(why):
            continue                       # the project's pause, a note, or more time: that is the act
        before = db.query_one("SELECT MAX(ts) AS t FROM cc_transitions WHERE project_id=? AND task_id=? AND src_id < ?",
                              (pid, tid, r["src_id"])) or {}
        asked = None
        if who.endswith(PAGE):
            kinds = ("unblock", "queue_requeue") if word == "unblock" else (word,)
            asked = _click(db, pid, st, kinds, ts, ts, lambda x, p: x["task_id"] == tid)
        _act(db, pid, st, now, f"move:{tid}:{r['src_id']}", word, [tid], ts, who, why, asked=asked, src=r["src_id"],
             first=tid, place="" if word == "start" else None, since=before.get("t"),
             odd="it was paused because the Studio was reserved" if why.startswith(STUDIO) else "")


def _queue(db, pid: str, tid: str) -> dict:
    r = db.query_one("SELECT data FROM cc_tasks WHERE project_id=? AND task_id=?", (pid, tid)) or {}
    q = (_uj(r.get("data"), {}) or {}).get("queue")
    return q if isinstance(q, dict) else {}


def _ran(db, pid: str, tid: str, before: Optional[int] = None) -> bool:
    """Did this sprint have a session before (this move)?"""
    return bool(db.query_one("SELECT 1 AS x FROM cc_transitions WHERE project_id=? AND task_id=? AND "
                             "to_state='IMPLEMENTING' AND (? IS NULL OR src_id < ?) LIMIT 1", (pid, tid, before, before)))


def _actions(db, pid: str, st: dict, now: float, co: dict) -> None:
    """What only the click itself shows: notes, more time, the order, the whole project, a track brought home.
    Starts and moves of tracks are read from the tracks, unless this coordinator does not report them. And more
    time that was given without a click: the coordinator sends a notice of it."""
    kinds = {"instruction": "note", "extend_time": "more_time", "queue_reorder": "reorder", "queue_deps": "reorder",
             "project_pause": "project_pause", "project_resume": "project_resume", "track_bring_home": "move"}
    blind = not isinstance((co.get("tracks") or {}).get("tracks"), list)
    if blind and now - st["tracks_at"] > START_S:          # (once is no news: it could not read them just then)
        st["tracks"] = None
    if blind and st["tracks"] is None:
        kinds.update(track_start="start", track_set_slot="move")
    since = max(st["since"], min(float(st["seen"]), now) - HOUR)     # carried out since the last time, however old
    for r in db.query("SELECT action_id, actor, kind, task_id, payload, created_ts FROM cc_actions WHERE project_id=? "
                      f"AND status='applied' AND created_ts >= ? AND COALESCE(updated_ts, created_ts) >= ? AND kind IN "
                      f"({', '.join('?' * len(kinds))})", (pid, st["since"], since, *kinds)):
        p, place = _uj(r["payload"], {}) or {}, None
        if r["kind"] in ("track_start", "track_set_slot") and r["created_ts"] < st["tracks_at"]:
            continue                       # the tracks themselves have shown that one
        ids = [str(x) for x in (r["task_id"] or p.get("task"), p.get("name"), *_list(p.get("sprints"))) if x]
        if r["kind"] in ("track_start", "track_set_slot"):
            place = str(p["slot"]) if "slot" in p else None
        elif r["kind"] == "track_bring_home":
            place = ""
        elif r["kind"] == "extend_time":
            place = f"{p.get('minutes')} min"
        elif r["kind"] == "queue_reorder":
            place = json.dumps(st["order"])          # how it stood before
        _act(db, pid, st, now, "act:" + r["action_id"], kinds[r["kind"]], ids, now, place=place, asked=r,
             first=str((_list(p.get("sprints")) or [""])[0]),
             odd="what it waits for was changed, not its place" if r["kind"] == "queue_deps" else
             "how the queue stood before had not been reported" if r["kind"] == "queue_reorder" and
             float(st["order_at"]) < r["created_ts"] - QUEUE_S else "")
    for r in db.query("SELECT event_id, task_id, ts, detail FROM cc_coord_events WHERE project_id=? AND "
                      "kind='operator_notice' AND ts >= ? AND received_ts >= ?", (pid, st["since"], since)):
        d = _uj(r["detail"], {}) or {}
        who = str(d.get("by") or "policy")           # (its own rule gives no name)
        if d.get("kind") == "time_extended" and r["task_id"] and not who.endswith(PAGE):
            _act(db, pid, st, now, "event:" + r["event_id"], "more_time", [r["task_id"]], float(r["ts"]), who,
                 place=f"{d.get('minutes')} min")


def _tracks(db, pid: str, st: dict, block: Optional[dict], now: float, at: float) -> None:
    """Tracks that began, and tracks that changed their slot, wherever that was ordered. `at`: how old the report is."""
    if not isinstance((block or {}).get("tracks"), list):
        return
    old, new, prev = st["tracks"], {}, float(st["tracks_at"])
    for t in block["tracks"]:
        if not isinstance(t, dict) or not t.get("name"):
            continue
        name, state, made = str(t["name"]), str(t.get("state") or ""), float(t.get("created_ts") or 0)
        slot = str(t.get("slot") or "") if "slot" in t else None
        key = f"{name}:{int(made)}"
        new[key] = [state, slot]
        if old is None:
            continue
        was = old.get(key)
        ids = [str(s["task_id"]) for s in _list(t.get("sprints")) if isinstance(s, dict) and s.get("task_id")]
        open_ = [str(s["task_id"]) for s in _list(t.get("sprints")) if isinstance(s, dict) and s.get("task_id")
                 and s.get("state") not in ("COMPLETE", "CANCELLED")]
        if state != "planned" and (was[0] == "planned" if was else made >= st["since"]):
            who = str(t.get("created_by") or "")
            # one click may start several tracks. Who planned a track is not who started it
            asked = _click(db, pid, st, ("track_start",), now if was else made, prev if was else made, lambda x, p:
                           p.get("name") == name or name in _list(p.get("names")) or
                           bool(p.get("plan_id") and not p.get("names")), once=False) if was or who.endswith(PAGE) else None
            if was and not asked and _side(who) != "coordinator":
                who = ""
            first = str(t.get("current_sprint") or "") or next(iter(ids), "")
            # a sprint that had sessions before was not started: it was moved onto this track
            ran = bool(ids) and _ran(db, pid, ids[0], None) and not _first_since(db, pid, ids[0], made)
            _act(db, pid, st, now, f"track:{key}", "move" if ran else "start", [name, *ids], made if not was else now,
                 who, place=slot, sure=prev - CLOCKS_S if was else None, asked=asked, both=ran, first=first)
        elif was and state == was[0] == "running" and None not in (slot, was[1]) and slot != was[1] and not _click(
                db, pid, st, ("owner_act",), now, prev, lambda x, p: p.get("act") == "move" and not p.get("undo")
                and p.get("slot") == slot and x["task_id"] in ids):      # (the watching Owner's own is nobody's)
            asked = _click(db, pid, st, ("track_set_slot",), now, prev, lambda x, p: p.get("name") == name)
            given = not asked and not slot and _click(db, pid, st, ("slot_release",), now, prev, lambda x, p:
                                                      str(p.get("slot") or "") == was[1], once=False)
            _act(db, pid, st, now, f"slot:{key}:{was[1]}:{slot}:{int(prev)}", "move", [name, *open_], now,
                 "slot pool" if given else "", place=slot, sure=prev - CLOCKS_S, asked=asked)
    st["tracks"], st["tracks_at"] = new, at


def _first_since(db, pid: str, tid: str, ts: float) -> bool:
    """Did this sprint's first session begin only after `ts` (so its track started it)?"""
    r = db.query_one("SELECT MIN(ts) AS t FROM cc_transitions WHERE project_id=? AND task_id=? AND "
                     "to_state='IMPLEMENTING'", (pid, tid)) or {}
    return r.get("t") is not None and float(r["t"]) >= ts - CLOCKS_S


def _waiting(db, pid: str) -> Optional[list]:
    """The sprints of the main line that have not begun, in the order of the queue. None = not reported, or
    only half of a change has arrived."""
    got = []
    for r in db.query("SELECT task_id, data FROM cc_tasks WHERE project_id=? AND state IN ('QUEUED','READY')", (pid,)):
        q = (_uj(r["data"], {}) or {}).get("queue")
        if isinstance(q, dict) and isinstance(q.get("position"), (int, float)) and not q.get("track"):
            got.append((q["position"], r["task_id"]))
    if not got or len({p for p, _ in got}) < len(got):
        return None
    return [t for _, t in sorted(got)]


def _order(db, pid: str, st: dict, now: float, at: float) -> None:
    """An order changed on the command line: the page's own changes are read from the click. (The coordinator
    changes no order by itself; the parts of a sprint it splits only come in between.) `at`: how old the rows are."""
    new = _waiting(db, pid)
    if new is None:
        return
    old, st["order"] = st["order"], new
    prev, st["order_at"] = float(st["order_at"]), at
    if old is None:
        return
    a, b = [x for x in old if x in new], [x for x in new if x in old]
    if a == b:
        return
    moved = [x for x in a if [y for y in a if y != x] == [y for y in b if y != x]]
    ids = moved or [x for x, y in zip(a, b) if x != y]
    # (a move of the watching Owner itself is nobody's, and explains the change as a click does)
    if not _click(db, pid, st, ("queue_reorder", "owner_act"), now, prev,
                  lambda x, p: x["kind"] == "queue_reorder" or p.get("act") == "reorder" and not p.get("undo")):
        _act(db, pid, st, now, f"order:{int(prev)}", "reorder", ids, now, sure=prev - QUEUE_S, place=json.dumps(old),
             odd="" if len(ids) == 1 else "it is not clear which sprint was moved")


def _whose(s: dict, board: dict) -> str:
    """Which part of Foundry made the pause that is reported now, "" = none that is known. An update and the
    supervisor leave their name with it, a standing order a note."""
    s = s if s.get("paused") else {}
    if _side(str(s.get("actor") or "")) == "coordinator":
        return str(s["actor"])
    notes = (str(board.get("pause_note") or ""), str(s.get("note") or ""))
    return next((who for words, who in PAUSE_NOTE.items() if any(n.startswith(words) for n in notes)), "")


def _paused(db, pid: str, st: dict, board: Optional[dict], now: float, at: float) -> None:
    """The project was paused, or goes on. Foundry does that by itself too: for an update, and for a standing
    order. The end of such a pause is Foundry's as well, and going on after an update leaves a record."""
    new = (board or {}).get("paused")
    if not isinstance(new, bool):
        return
    s = _uj((db.query_one("SELECT data FROM cc_project_status WHERE project_id=?", (pid,)) or {}).get("data"), {}) or {}
    up, known, was = s.get("upgrade_resume") or {}, st.get("upgraded"), st.get("pause") or {}
    agree = not s or bool(s.get("paused")) == new      # (the board may be older than what is said of the pause)
    if agree:
        st["upgraded"] = up.get("ts")
    st["pause"] = {} if not new else {"own": _whose(s, board) or (not agree and was.get("own") or ""), "after": bool(
        s.get("resume_after_upgrade") if agree else was.get("after"))}
    old, st["paused"] = st["paused"], new
    prev, st["paused_at"] = float(st["paused_at"]), at
    if old is None or old == new:
        return
    st["flips"] += 1
    kind, who, odd = "project_pause" if new else "project_resume", st["pause"].get("own") or "", ""
    if _click(db, pid, st, (kind,), now, prev, lambda x, p: True):
        return
    if new and not who:
        odd = "" if "pause_note" in board or s.get("paused") else "this coordinator does not say who paused it"
    elif not new:
        who = str(up.get("actor") or "coordinator") if up.get("ts") and up["ts"] != known else was.get("own") or ""
        odd = "" if who or s and agree and not was.get("after") else "an update may have let it go on, and no person"
    _act(db, pid, st, now, f"project:{st['flips']}", kind, [], now, who, sure=prev - CLOCKS_S, odd=odd)


# ------------------------------------------------------------------------------- what became of a case

BEGINS = ("QUEUED", "READY", "IMPLEMENTING")       # what a sprint goes through when it is started


def _between(c: dict, a: dict, since: list, clock_bad: bool) -> bool:
    """Did something else happen to the sprint between the words and this act? That it became free to start, and
    the session a start begins with, are nothing else."""
    for r in since:
        before = r["src_id"] < a["src"] if a["src"] and not a["click"] else \
            r["src_id"] != a["src"] and (clock_bad or r["ts"] < a["ts"])
        free = r["from_state"] in BEGINS[:2] and r["to_state"] in BEGINS[:2]
        if before and not (a["act"] in BY_ALL and (free or r["to_state"] == "IMPLEMENTING" and r["ts"] >= a["sure"])):
            return True
    return False


def _verdict(c: dict, a: dict, since: list, st: dict, seen: float, acts: list) -> Optional[tuple]:
    """(outcome, why) when this act ends this case, or None. ("", "") = it does, but that must wait. `since`: what
    happened to its sprints since it was said; `seen`: how old the coordinator's last report is."""
    if not (a["ts"] >= c["begun"] or a["seen"] >= c["said"]) or a["ts"] > min(c["until"] or a["ts"], c["said"] + CASE_S):
        return None
    mine, his, act = set(c["ids"]), set(a["ids"]), c["act"]
    hit = bool(mine & his) or act in PROJECT
    own = a["side"] == "coordinator"
    # seen before it was said, or not certainly done after that
    early = a["sure"] <= c["said"] or a["seen"] <= c["said"]
    if not (hit and (a["act"] == act or a["both"] and act == "start")):
        if early or act == "note":         # (a note can never be the same, so it is never different either)
            return None
        other = _between(c, a, since, bool(st["clock"]))
        if hit and act in BY_ALL and a["act"] in BY_ALL:
            return "unsure", "it was started, or moved, in another way than the Owner named"
        if act in BY_ALL and a["act"] in BY_ALL and c["place"] not in (None, "", "?") and a["place"] == c["place"]:
            return ("unsure", "the coordinator put another sprint on that slot") if own else \
                ("unsure", "something else had happened to it before") if other else \
                ("different", "another sprint came on that slot")
        if act in PROJECT and a["act"] in PROJECT:
            return "unsure", "the project was let go on, or paused, in between"
        if not hit or own or act in PROJECT:
            return None                    # (what the coordinator does ends the case by the sprint's moves)
        if act == "reorder" and a["act"] in BY_ALL:
            return "unsure", "it was started before its place was changed"
        if a["act"] in GO_ON and act in GO_ON:
            return "unsure", "it was let go on in another way than the Owner named"
        if a["act"] not in DECIDES:
            return None
        return ("unsure", "something else had happened to it before") if other else ("different", "")
    if early:
        return "unsure", "the coordinator's clock is not the router's, so the moment is not certain" \
            if st["clock"] and not a["sure"] else "it was done before the Owner had said so, or at about the same time"
    if own:
        return "itself", ""
    why = a["odd"] or ("something else had happened to it before" if _between(c, a, since, bool(st["clock"])) else "")
    place = c["place"]
    if act == "note":
        why = "a note was given; whether it says the same cannot be compared"
    elif act == "more_time" and place != a["place"]:
        why = why or ("it did not say how many minutes" if place is None else "another number of minutes was given")
    elif act == "reorder" and not why:
        if st["order_at"] - a["seen"] < QUEUE_S:
            return ("", "") if seen < c["said"] + CASE_S else ("unsure", "the queue was not reported after that")
        if any(b["id"] != a["id"] and b["act"] == "reorder" and b["seen"] > c["said"] for b in acts):
            return "unsure", "the order was changed more than once"
        if _stands(place, c["ids"][0], _uj(a["place"], None)):
            return "unsure", "it stood there already"
        ok = _stands(place, c["ids"][0], st["order"])
        if ok is False:
            return "different", "to another place"
        why = "" if ok else "which place in the queue it meant, or got, is not clear"
    elif act in BY_ALL and not why:
        if act == "start" and a["both"]:
            why = "it had sessions before, so it was moved and not started"
        elif act == "start" and a["first"] not in mine:
            why = "it only waits on that track, another sprint goes first"
        elif not mine <= his:
            why = "only a part of what it named was started together"
        elif act == "start" and len(mine) > 1 and mine != his - set(a["ids"][:1]):
            why = "other sprints were started with them"
        elif place == "?" or act == "move" and place is None:
            why = "it is not clear which slot it meant"
        elif place is not None and a["place"] is None:
            why = "this coordinator does not report the slot"
        elif place is not None and place != a["place"]:
            if act == "move":
                return "different", "to another slot"
            why = "it began at another place"
    why = why or c["doubt"]
    return ("unsure", why) if why else ("same", "")


def _stands(place: Optional[str], me: str, order: Optional[list]) -> Optional[bool]:
    """Is this sprint where the Owner wanted it? None = that cannot be told."""
    if not order or me not in order or place in (None, "?"):
        return None
    i = order.index(me)
    if place in ("first", "last"):
        return i == (0 if place == "first" else len(order) - 1)
    way, _, x = place.partition(" ")
    return None if x not in order else i < order.index(x) if way == "before" else i > order.index(x)


def _settle(db, pid: str, st: dict, now: float, co: dict) -> None:
    # the newest first: when one act fits two cases of a model, the last words have it
    cases = db.query("SELECT * FROM owner_compare_cases WHERE project=? AND rule=? AND outcome='' ORDER BY id DESC", (pid, RULE))
    if not cases:
        return
    acts = [{**a, "ids": _uj(a["ids"], []) or []} for a in db.query(
        "SELECT * FROM owner_compare_acts WHERE project=? AND rule=? AND seen >= ? ORDER BY ts, id",
        (pid, RULE, min(c["begun"] for c in cases) - HOUR))]
    names, seen = _names(db, pid, co), min(float(co.get("last_seen") or 0), now)
    ends = []
    for c in cases:
        since = _after(db, pid, c)
        c = {**c, "ids": _uj(c["ids"], []) or []}
        a, v = next(((a, v) for a in acts for v in [_verdict(c, a, since, st, seen, acts)] if v), (None, None))
        ends.append((c, since, a, v))
    for c, since, a, v in sorted(ends, key=lambda x: not x[3] or x[3][0] != "same"):     # (what fits has the act first)
        if not v:
            _expire(db, c, since, st, names, acts, now, co)
        elif v[0]:
            _close(db, c, now, *(("again", ONCE) if _counted(db, c, a, v[0]) else v), act=a)
        else:                                  # (it is this case's already, so it is not "not said")
            db.execute("UPDATE owner_compare_acts SET case_id=? WHERE id=? AND case_id IS NULL", (c["id"], a["id"]))


ONCE = "one act counts once, and this one is counted already"


def _counted(db, c: dict, a: dict, outcome: str) -> bool:
    """Has this act ended another case of this model already, that is counted? It fills the 10 and the 20 once."""
    return outcome in ("same", "different") and bool(db.query_one(
        "SELECT 1 AS x FROM owner_compare_cases WHERE project=? AND rule=? AND model=? AND act_id=? AND "
        "(outcome='same' AND ?='same' OR act=? AND outcome IN ('same','different'))",
        (c["project"], RULE, c["model"], a["id"], outcome, c["act"])))


def _expire(db, c: dict, since: list, st: dict, names: dict, acts: list, now: float, co: dict) -> None:
    """A case that no act has ended: what else ends it."""
    if not co.get("fresh"):
        return                             # what was done may be on its way
    if c["until"] and now >= c["until"] + QUEUE_S:
        return _close(db, c, now, "again", "the Owner said something else about it later")
    last = since[-1] if since else None
    begins = c["act"] in BY_ALL and since and all(r["to_state"] in BEGINS for r in since)
    if begins and not any(r["to_state"] == "IMPLEMENTING" for r in since):
        last = None                        # it only became free to start
    if last and now >= last["ts"] + (START_S if begins else QUEUE_S) + CLOCKS_S:
        return _close(db, c, now, *(("nobody", "the sprint ended before that") if last["to_state"] in ("COMPLETE", "CANCELLED")
                                    else ("unsure", "something else happened to it before anybody did that")))
    reported = isinstance((co.get("tracks") or {}).get("tracks"), list)
    if c["act"] == "move" and reported and c["at"] != _track_at(names, c):
        return _close(db, c, now, "unsure", "the track went on to another sprint, or ended, before anybody did that")
    if now < c["said"] + CASE_S:
        return
    if c["act"] in BY_ALL and not reported or c["act"] == "reorder" and (st["order"] is None or st["order_at"] < c["said"]) \
            or c["act"] in PROJECT and st["paused"] is None:
        return _close(db, c, now, "unsure", "this coordinator does not report it")
    others = [a for a in acts if c["act"] == a["act"] == "start" and a["side"] != "coordinator" and a["sure"] > c["said"]
              and a["seen"] > c["said"] and a["ts"] <= c["said"] + CASE_S and not set(c["ids"]) & set(a["ids"])]
    if others and not last:
        a = next((a for a in others if not _counted(db, c, a, "different")), None)
        return _close(db, c, now, *(("different", "another sprint was started, and this one not within a day") if a else
                                    ("again", "another sprint was started, and that is counted already")), act=a or others[0])
    _close(db, c, now, "nobody", "")


def _close(db, c: dict, now: float, outcome: str, why: str, act: Optional[dict] = None) -> None:
    a = act or {"ts": now, "by_who": "", "side": "", "unnamed": 0, "id": None}
    db.execute("UPDATE owner_compare_cases SET outcome=?, why=?, done=?, by_who=?, side=?, unnamed=?, act_id=? WHERE id=?",
               (outcome, why, a["ts"], a["by_who"], a["side"], a["unnamed"], a["id"], c["id"]))
    if act:
        db.execute("UPDATE owner_compare_acts SET case_id=? WHERE id=? AND case_id IS NULL", (c["id"], act["id"]))


# ------------------------------------------------------------------------------- what the page shows

def _figures(db, pid: str, model: str, plain: bool, listed: int) -> list:
    """One model's figures for each action, and the newest cases behind them."""
    acts: dict = {k: {"act": k, "says": v, "count": 0, "targets": 0, "same": 0, "different": 0, "unsure": 0, "nobody": 0,
                      "again": 0, "itself": 0, "itself_unsaid": 0, "open": 0, "unnamed": 0, "unnamed_same": 0,
                      "missed": {"people": 0, "": 0}, "missed_unseen": 0, "cases": []} for k, v in ACTS.items()}
    mine = (pid, RULE, model)
    for r in db.query("SELECT act, outcome, COUNT(*) AS n, SUM(unnamed) AS u FROM owner_compare_cases WHERE project=? AND "
                      "rule=? AND model=? GROUP BY act, outcome", mine):
        x = acts.get(r["act"])
        if x:
            x[r["outcome"] or "open"] += r["n"]
            if r["outcome"] in ("same", "different"):
                x["unnamed"] += r["u"] or 0
            if r["outcome"] == "same":
                x["unnamed_same"] = r["u"] or 0
    for r in db.query("SELECT act, COUNT(DISTINCT subject) AS n FROM owner_compare_cases WHERE project=? AND rule=? AND "
                      "model=? AND outcome IN ('same','different') GROUP BY act", mine):
        if r["act"] in acts:
            acts[r["act"]]["targets"] = r["n"]
    for r in db.query("SELECT act, side, SUM(CASE WHEN looked=0 THEN 1 ELSE 0 END) AS unseen, COUNT(*) AS n FROM "
                      "owner_compare_acts WHERE project=? AND rule=? AND model=? AND case_id IS NULL GROUP BY act, side", mine):
        x = acts.get(r["act"])
        if x and r["side"] != "coordinator":
            x["missed"][r["side"] or ""] += r["n"]
            x["missed_unseen"] += r["unseen"] or 0
        elif x and r["act"] in BY_ALL:
            x["itself_unsaid"] += r["n"]
    for x in acts.values():
        x["count"] = x["same"] + x["different"]
        # (whether two notes say the same cannot be compared, so their number never grows)
        x["left"] = None if x["act"] == "note" else [max(0, n - x["count"]) for n in ENOUGH]
        for r in db.query("SELECT * FROM owner_compare_cases WHERE project=? AND rule=? AND model=? AND act=? ORDER BY id "
                          "DESC LIMIT ?", (*mine, x["act"], listed)):
            vague = str(r["subject"]).startswith("?")
            x["cases"].append({
                "of": ("" if plain else str(r["subject"])[1:]) if vague else ", ".join(_uj(r["ids"], []) or []),
                "vague": vague, "place": r["place"], "said": r["said"], "looks": r["looks"],
                "outcome": r["outcome"] or "open", "done": r["done"], "by": r["by_who"] or "", "side": r["side"] or "",
                "why": r["why"] or ""})
    return list(acts.values())


def view(svc, pid: str, plain: bool = False, listed: int = LISTED) -> Optional[dict]:
    """The figures of each model: the picked one's first, then the others', the newest first. None = it was
    never on. `plain`: for a person who is no admin: no tokens, and no words of a model."""
    from . import owner_watch as OW
    db, cfg = svc.db, OW.setting(svc, pid)
    on = bool(cfg.enabled and cfg.compare)
    st = _state(db, pid) if there(db) else {}
    if not st or on and st.get("rule") != RULE:          # (the next minute begins anew)
        return {"on": True, "since": None, "models": [], "unknown": []} if on else None
    now_, used = picked(svc, pid), st["models"] if st.get("rule") == RULE else {}
    last = {m: v.get("last") or 0 for m, v in used.items()}
    for t, col in (("owner_compare_cases", "last"), ("owner_compare_acts", "ts")):
        for r in db.query(f"SELECT model, MAX({col}) AS t FROM {t} WHERE project=? AND rule=? GROUP BY model", (pid, RULE)):
            last[r["model"] or ""] = max(last.get(r["model"] or "", 0), r["t"] or 0)
    models = []
    for m in [*([now_] if now_ else []), *sorted((x for x in last if x != now_), key=lambda x: -last[x])]:
        v = used.get(m) or {}
        x = {"model": m, "picked": m == now_, "looks": v.get("looks") or 0, "last": last.get(m),
             "acts": _figures(db, pid, m, plain, listed)}
        if not plain:
            x["tokens"] = {"paid": v.get("paid") or 0, "local": v.get("local") or 0}
        models.append(x)
    co = OW.coordinator(svc.control, pid)
    tracks = (co.get("tracks") or {}).get("tracks")
    unknown = [] if not co else [k for k, no in (
        ("tracks", not isinstance(tracks, list)),
        ("slot", isinstance(tracks, list) and any(isinstance(t, dict) and "slot" not in t for t in tracks)),
        ("queue", st.get("order") is None and bool(db.query_one(
            "SELECT 1 AS x FROM cc_tasks WHERE project_id=? AND state IN ('QUEUED','READY') LIMIT 1", (pid,)))),
        ("project", not isinstance((co.get("board") or {}).get("paused"), bool)),
        ("clock", bool(st.get("clock")))) if no]
    before = (db.query_one("SELECT COUNT(*) AS n FROM owner_compare_cases WHERE project=? AND rule<>?", (pid, RULE)) or {}).get("n")
    return {"on": on, "since": st.get("began"), "models": models, "unknown": unknown, "enough": list(ENOUGH),
            "before": before or 0, "seen": st.get("seen"),
            "behind": on and svc.control.clock() - float(st.get("seen") or 0) > BEHIND_S}
