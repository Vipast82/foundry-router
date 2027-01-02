"""The chat with the watching Owner (v0.181.428): one conversation and one memory for each project.

The Owner here reads and says, as in a wake (owner_watch.py): the same fixed list of reading tools, the
same picked models and no other, no Fable model, and nothing that changes anything. People write its
memory; the model cannot.

A message is a person's: it runs as that person's own call (what was given to a user, and that user's
limits), goes before background work, and does not count against the limits of the wakes. A wake runs by
itself and writes one line in here when it ends. Every answer starts from a short state: the memory, how
the project stands, the last few messages. Never from the whole conversation; with pictures in it, see owner_past.py.

The message is kept before a model is asked. An answer that was cut off (the router was restarted) is
marked, and the person can ask again; it is never asked again by itself.

Who may not see the figures of the shared subscriptions does not see the words of a wake, nor of an
answer to somebody who may: they can name them. An answer to what such a person wrote is made without
them, whoever asks for it again, and so is a wake that starts with such a person's words.

It is there while the project's Owner is on. While it is off nobody is answered and nothing new is kept;
only what is too old still goes.
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import logging
from typing import Any, Optional

from . import owner_past, owner_pics
from . import owner_watch as OW
from .chat_engine import ChatError, _s, _uj

log = logging.getLogger(__name__)

CLIENT, PERSONA = "foundry:owner-chat", "owner-chat"     # how its calls are named in the ledger
TEXT_MAX, SAY_CHARS, TOKENS = 4000, 4000, 1200           # one message, one answer, tokens of one answer
LAST, LAST_CHARS, LAST_TOTAL = 8, 500, 2400              # the last messages that go along
ROWS = 400                                               # rows kept for one project
PAGE = 40
ENTRIES, ENTRY_CHARS, MEMORY_CHARS = 30, 300, 4000       # the memory of one project
SWITCHED_OFF = 30                                        # entries that are off and still kept
# The owner's choice, here and nowhere else: may a message use a provider that a usage stop holds?
STOPPED_TOO = False
LET_GO_ON = "An admin can let it go on, on the Usage page"
SPRINT = ("A sprint uses the local model. This answer can take minutes, and costs that sprint 4 to 6 "
          "minutes.")
WAITS = "A sprint uses the local model, so this waits for a pause of it"
# what goes along of the writer's sign-in: who it is, and never a session or a sprint a header named
WRITER = ("scopes", "personas", "users_on", "owner_user", "user", "peer", "client_addr", "user_agent", "origin",
          "origin_shared")
CUT_OFF = "the router was restarted before the answer was done"
ENDED = "the watching Owner was switched off while it answered"
NO_FIGURES = (SPRINT, WAITS, CUT_OFF, ENDED)             # notes with these words are for everybody

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS owner_chat_msgs (
      id INTEGER PRIMARY KEY AUTOINCREMENT, project TEXT NOT NULL, ts REAL, role TEXT, by_who TEXT DEFAULT '',
      text TEXT DEFAULT '', would TEXT, state TEXT DEFAULT 'done', answers INTEGER, wake INTEGER,
      open INTEGER DEFAULT 0, model TEXT, backend TEXT, paid INTEGER DEFAULT 0, tokens_in INTEGER DEFAULT 0,
      tokens_out INTEGER DEFAULT 0, note TEXT DEFAULT '', beat REAL, limited INTEGER DEFAULT 0, asked TEXT,
      pics INTEGER DEFAULT 0)""",
    "CREATE INDEX IF NOT EXISTS idx_owner_chat_msgs ON owner_chat_msgs(project, id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_owner_chat_wake ON owner_chat_msgs(project, wake) "
    "WHERE wake IS NOT NULL",
    """CREATE TABLE IF NOT EXISTS owner_chat_memory (
      id INTEGER PRIMARY KEY AUTOINCREMENT, project TEXT NOT NULL, text TEXT, state TEXT DEFAULT 'on',
      ts REAL, by_who TEXT DEFAULT '', limited INTEGER DEFAULT 0)""",
    "CREATE INDEX IF NOT EXISTS idx_owner_chat_memory ON owner_chat_memory(project, state)",
    *owner_pics.SCHEMA,
    *owner_past.SCHEMA,
    # (last: it needs the column a table of v0.181.428 does not have yet)
    "CREATE INDEX IF NOT EXISTS idx_owner_chat_asked ON owner_chat_msgs(project, asked) WHERE asked IS NOT NULL",
]
TABLES = ("owner_chat_msgs", "owner_chat_memory")
# (`limited`: written by somebody who may not see the figures; `open`: such a person may read it;
# `asked`: the message came from another program, and by this that program's request is known again;
# `pics`: how many pictures came with it)

# project -> the id of the answer that is being made, in this process
TALKING: dict = {}
# project -> the connection its answer is being asked on, from before the call has its turn there
ASKING: dict = {}
_TASKS: set = set()


def ensure(db) -> None:
    """Makes the tables. An open page asks every two seconds: that only looks whether they are there."""
    if int((db.query_one("SELECT COUNT(*) AS n FROM sqlite_master WHERE tbl_name IN (?,?,?,?) AND name NOT LIKE "
                         "'sqlite_%'", (*TABLES, owner_pics.TABLE, owner_past.TABLE)) or {}).get("n") or 0) < len(SCHEMA):
        for sql in SCHEMA[:-1]:
            db.execute(sql)
        with OW._LOCK:
            have = {c["name"] for c in db.query("PRAGMA table_info(owner_chat_msgs)")}
            for name, kind in (("asked", "TEXT"), ("pics", "INTEGER DEFAULT 0")):
                if name not in have:
                    db.execute(f"ALTER TABLE owner_chat_msgs ADD COLUMN {name} {kind}")
        db.execute(SCHEMA[-1])


def _there(db, table: str) -> bool:
    return bool(db.query_one("SELECT 1 AS x FROM sqlite_master WHERE type='table' AND name=?", (table,)))


def on(svc, pid: str) -> bool:
    return bool(OW.setting(svc, pid).enabled)


def _need_on(svc, pid: str) -> None:
    if not on(svc, pid):
        raise ChatError("the watching Owner is switched off for this project", "off", 409)
    OW.ensure(svc.db)                      # (somebody can write before the first look)
    ensure(svc.db)


def _clean(svc, v: Any, n: int) -> str:
    """Text as it is kept: its lines stay, a known key does not."""
    from . import configops
    return _s(configops.scrub(str(v or "")[:n * 2].replace("\r\n", "\n"), OW._secrets(svc)), n).strip()


# ------------------------------------------------------------------------------- the memory

def kept(db, pid: str) -> list:
    """What is remembered about this project, oldest first. It stands in the first part of a prompt, which
    the model's cache keeps, so nothing in it changes until somebody edits it."""
    ensure(db)
    return [r["text"] for r in db.query("SELECT text FROM owner_chat_memory WHERE project=? AND state='on' "
                                        "ORDER BY id", (pid,))]


def memory(db, pid: str) -> list:
    return [{"id": r["id"], "text": r["text"], "on": r["state"] == "on", "ts": r["ts"], "by": r["by_who"] or ""}
            for r in db.query("SELECT * FROM owner_chat_memory WHERE project=? ORDER BY state DESC, id", (pid,))]


def limited_words(db, pid: str) -> bool:
    """Did somebody who may not see the figures write in the memory, or one of the last messages?"""
    ensure(db)
    return bool(db.query_one(
        "SELECT 1 AS x FROM owner_chat_memory WHERE project=? AND state='on' AND limited=1 UNION ALL SELECT 1 FROM "
        "(SELECT limited FROM owner_chat_msgs WHERE project=? AND role IN ('person','owner') AND state='done' "
        "ORDER BY id DESC LIMIT ?) WHERE limited=1", (pid, pid, LAST)))


def remember(svc, pid: str, by: str, text: Any = None, entry: Any = None, state: Any = None,
             limited: bool = False) -> None:
    """Adds an entry, or (`entry`) changes one of this project: its text, or whether it is on. `limited`:
    the writer may not see the figures of the shared subscriptions."""
    _need_on(svc, pid)
    if text is not None and not isinstance(text, str) or state is not None and not isinstance(state, bool):
        raise ChatError("text must be text, and on must be true or false")
    db, now = svc.db, svc.control.clock()
    with OW._LOCK:
        old = None
        if entry is not None:
            old = db.query_one("SELECT * FROM owner_chat_memory WHERE project=? AND id=?", (pid, entry))
            if not old:
                raise ChatError("there is no such entry", "not_found", 404)
        new = old["text"] if text is None and old else " ".join(_clean(svc, text, TEXT_MAX).split())
        active = old is None or old["state"] == "on" if state is None else state
        if not new:
            raise ChatError("say what to remember")
        if len(new) > ENTRY_CHARS:
            raise ChatError(f"an entry has at most {ENTRY_CHARS} characters ({len(new)} here)")
        others = [r for r in db.query("SELECT id, text, state FROM owner_chat_memory WHERE project=?", (pid,))
                  if not old or r["id"] != old["id"]]
        if any(r["text"] == new and r["state"] == "on" for r in others) and active:
            raise ChatError("that is remembered already")
        live = [r["text"] for r in others if r["state"] == "on"]
        if active and (len(live) >= ENTRIES or sum(map(len, live)) + len(new) > MEMORY_CHARS):
            raise ChatError(f"the memory of a project holds at most {ENTRIES} entries and {MEMORY_CHARS:,} "
                            "characters: switch one off first", "full", 409)
        if old:
            whose = old["limited"] if text is None else int(limited)           # (on or off keeps the writer's)
            db.execute("UPDATE owner_chat_memory SET text=?, state=?, ts=?, by_who=?, limited=? WHERE project=? "
                       "AND id=?", (new, "on" if active else "off", now, by, whose, pid, old["id"]))
        else:
            db.execute("INSERT INTO owner_chat_memory (project, text, state, ts, by_who, limited) VALUES "
                       "(?,?,'on',?,?,?)", (pid, new, now, by, int(limited)))
        db.execute("DELETE FROM owner_chat_memory WHERE project=? AND state='off' AND id NOT IN (SELECT id FROM "
                   "owner_chat_memory WHERE project=? AND state='off' ORDER BY ts DESC, id DESC LIMIT ?)",
                   (pid, pid, SWITCHED_OFF))


# ------------------------------------------------------------------------------- what goes

def _trim(db, pid: str, cfg, now: float) -> None:
    """What goes: rows older than the days of the log, then the oldest above ROWS. An answer that is being
    made stays."""
    db.execute("DELETE FROM owner_chat_msgs WHERE project=? AND state!='running' AND (ts < ? OR id NOT IN "
               "(SELECT id FROM owner_chat_msgs WHERE project=? ORDER BY id DESC LIMIT ?))",
               (pid, now - cfg.keep_days * OW.DAY, pid, ROWS))
    owner_pics.trim(db, pid, cfg.pictures_keep_mb)
    owner_past.trim(db, pid)


def tidy(svc, projects: list, now: float) -> None:
    """Once a minute. For the projects that are watched: a wake the chat does not have yet. For every project
    with rows, also one whose Owner is off: what is old. Never raises: the looks go on."""
    db = svc.db
    try:
        for pid in projects:
            wakes_in(svc, pid)
        for r in db.query("SELECT DISTINCT project FROM owner_chat_msgs") if _there(db, TABLES[0]) else []:
            _trim(db, r["project"], OW.setting(svc, r["project"]), now)
    except Exception:
        log.exception("old rows of the chats with the watching Owner did not go")


def user_gone(db, user: str) -> None:
    """A deleted user's name does not stay on what they wrote, and their keys for a chat end. Called by
    users.delete."""
    from . import owner_keys
    owner_keys.user_gone(db, user)
    owner_pics.user_gone(db, user)
    for t in TABLES:
        if _there(db, t):
            db.execute(f"UPDATE {t} SET by_who='' WHERE by_who IN (?,?)", (user, f"user:{user}"))
    from . import owner_compare
    owner_compare.user_gone(db, user)
    from . import owner_acts
    owner_acts.user_gone(db, user)
    from . import owner_jobs
    owner_jobs.user_gone(db, user)


def project_gone(svc, pid: str) -> None:
    """A project that is removed leaves nothing here, nor in the watcher's own tables and settings: a later
    project of the same name starts empty."""
    if pid in OW.settings(svc):                # first, so that no look writes after the rows are gone
        svc.config_store.save(lambda raw: ((raw.get("owner_watch") or {}).get("projects") or {}).pop(pid, None))
    from . import owner_compare
    with OW._LOCK:                             # (a look that runs just now writes before this, or not at all)
        owner_compare.project_gone(svc.db, pid)
        from . import owner_acts
        owner_acts.project_gone(svc.db, pid)
    from . import owner_jobs
    owner_jobs.project_gone(svc, pid)
    with OW._LOCK:
        for t in (*TABLES, owner_pics.TABLE, owner_past.TABLE, "owner_watch_log", "owner_watch_state"):
            if _there(svc.db, t):
                svc.db.execute(f"DELETE FROM {t} WHERE project=?", (pid,))
    from . import owner_keys
    owner_keys.project_gone(svc.db, pid)


# ------------------------------------------------------------------------------- the wakes write into it

def wakes_in(svc, pid: str) -> None:
    """Every wake that ended and is not in the chat yet: one row with what it said. One without an answer
    is a short line, and the next one without an answer takes that line's place. Never raises: the next
    look makes up for it."""
    db = svc.db
    try:
        ensure(db)
        with OW._LOCK:
            top = (db.query_one("SELECT MAX(wake) AS i FROM owner_chat_msgs WHERE project=?", (pid,)) or {}).get("i")
            for r in db.query("SELECT * FROM owner_watch_log WHERE project=? AND kind='wake' AND state!='running' "
                              "AND id > ? AND COALESCE(beat, ts) >= ? ORDER BY id",
                              (pid, int(top or 0), svc.control.clock() - OW.DAY)):
                done = r["state"] == "done"
                f = {"ts": r["ts"], "role": "wake" if done else "note", "text": r["say"] or "", "would": r["would"],
                     "state": r["state"], "wake": r["id"], "model": r["model"], "backend": r["backend"],
                     "paid": r["paid"] or 0, "tokens_in": r["tokens_in"] or 0, "tokens_out": r["tokens_out"] or 0,
                     "note": r["note"] or ""}
                last = db.query_one("SELECT id, role FROM owner_chat_msgs WHERE project=? ORDER BY id DESC LIMIT 1",
                                    (pid,))
                if not done and last and last["role"] == "note":
                    db.execute(f"UPDATE owner_chat_msgs SET {', '.join(k + '=?' for k in f)} WHERE id=?",
                               (*f.values(), last["id"]))
                else:
                    db.execute(f"INSERT OR IGNORE INTO owner_chat_msgs (project, {', '.join(f)}) VALUES "
                               f"(?{',?' * len(f)})", (pid, *f.values()))
    except Exception:
        log.exception("a wake of the watching Owner of %s is not in its chat yet", pid)


# ------------------------------------------------------------------------------- what goes along

def _words(would: Any, ids: Optional[set]) -> str:
    return "; ".join(f"{x['do']} {OW._at(x, ids)}".strip() for x in _uj(would, []) or [])


def lately(svc, pid: str, people: bool = False, plain: bool = False, before: int = 0, after: int = 0,
           without: tuple = ()) -> str:
    """The last messages as a data block ("" = there is none): the newest ones that fit. `people`: only
    what people wrote and the answers to them (a wake has its own list of what it said). `plain`: only
    what somebody without the subscriptions' figures may read. `after`, `without`: owner_past.since."""
    db, now, sec = svc.db, svc.control.clock(), OW._secrets(svc)
    ensure(db)
    rows = db.query("SELECT * FROM owner_chat_msgs WHERE project=? AND (?=0 OR id < ?) AND state='done' AND "
                    "role IN ('person','owner',?) AND (?=0 OR open=1) AND id > ?"
                    + (f" AND COALESCE(answers, id) NOT IN ({','.join('?' * len(without))})" if without else "")
                    + " ORDER BY id DESC LIMIT ?",
                    (pid, before, before, "person" if people else "wake", int(plain), after, *without, LAST))
    lines, size, ids = [], 0, OW.known(svc, pid) if plain else None
    for r in rows:
        who = {"person": "the person wrote", "owner": "you answered"}.get(r["role"], "you woke and said")
        text = OW._plain(sec, " ".join(str(r["text"] or "").split()) or _words(r["would"], ids), LAST_CHARS)
        if r["pics"]:
            text = f"{text} (with {r['pics']} picture{'s' if r['pics'] > 1 else ''} you do not see any more)".strip()
        line = f"- {OW._ago(now, r['ts'])}, {who}: {text}"
        if size + len(line) > LAST_TOTAL:
            break
        lines.append(line)
        size += len(line) + 1
    return "" if not lines else "\n".join(["", "The last messages in the chat about this project:", "<<<DATA",
                                           *reversed(lines), "DATA>>>"])


def _question(svc, pid: str, text: str, plain: bool, before: int,
              pics: int = 0, past: Any = ()) -> tuple[str, str]:
    """The two parts an answer starts from. The first is the very same as a wake's, for the model's cache. With a
    `past` (owner_past.of) between them, the second says only what came since."""
    from . import owner_acts
    st = OW._state(svc.db, pid) or OW.fresh_state(svc.db, svc.control.clock())
    co = OW.coordinator(svc.control, pid)
    said = text.replace("<<<", "<<").replace(">>>", ">>")        # (kept without a known key)
    row = svc.db.query_one("SELECT asked, pics FROM owner_chat_msgs WHERE project=? AND id=?", (pid, before)) or {}
    here = "the page of this chat in Foundry" if row.get("asked") else "this page"
    after, without = owner_past.since(past, plain)
    return OW.head(svc, pid, co), "\n".join([
        *(["What stands above is from when it was written. This is how it stands now:"] if past else []),
        OW.record(svc, pid, st, st["pending"][-10:], co, plain=plain)
        + owner_acts.told(svc, pid, plain) + lately(svc, pid, plain=plain, before=before, after=after, without=without),
        "This time you were not woken: a person writes to you and waits for the answer. Answer in \"say\", in "
        f"the person's language, as short as the question allows; this answer may have {TOKENS} tokens. "
        "\"would\" may be empty. You cannot do or promise anything: say so when you are asked to. Only the "
        f"person can add to what you remember, with \"Remember\" on {here}.",
        *owner_pics.words(pics, int(row.get("pics") or 0) - pics),
        "The person writes:", said or "(only the picture)"])


# ------------------------------------------------------------------------------- one message, one answer

class Skip(ChatError):
    """This model is not asked. `plain`: the same for somebody who sees no figures and no connections."""

    def __init__(self, text: str, plain: str = ""):
        super().__init__(text, "no_model", 409)
        self.plain = plain or text


def _may(svc, pid: str, route: tuple) -> None:
    """Before every call, in the writer's own name: on, still picked, its connection on, not held by a
    usage stop, and open to this person. Raises Skip."""
    from .usage_stop import PROVIDERS
    from .user_access import gate
    backend, model, _paid = route
    try:
        OW._still(svc, pid, route)
    except ChatError as e:
        raise Skip(str(e)) from None
    s = (getattr(svc.pool, "backends", None) or {}).get(backend)
    if s is None or not getattr(s.config, "enabled", True):
        raise Skip(f"{model}: its connection {backend} is off", f"{model}: its connection is off")
    if not STOPPED_TOO:
        h = svc.usage_guard._route_hold((backend, model))
        if h["hold"]:
            raise Skip(f"{h['reason']}. {LET_GO_ON}",
                       f"{PROVIDERS.get(h.get('provider'), 'its provider')} is stopped. {LET_GO_ON}")
    g = gate()
    if g is not None and g.why(s.config, model):
        raise Skip(f"{model}: {g.why(s.config, model)}", f"{model} was not given to you: an admin gives it")


def _failed(svc, pid: str, route: tuple, e: Exception, plain: bool) -> str:
    """Why this model did not answer. `plain`: in words without a figure or a name, except for the person's own
    limits; the log has the whole text."""
    from .user_access import plain as no_names
    model, text = route[1], f"{route[1]}: {_s(owner_pics.no_data(str(e)), 300)}"
    if getattr(e, "code", "") == "usage_hold":        # the stop began while the call waited for its turn
        try:
            _may(svc, pid, route)
        except Skip as s:
            return s.plain if plain else str(s)
    if not plain or getattr(e, "code", "") == "user_limit":
        return no_names(text)
    log.warning("the chat of %s: %s", pid, text)
    return f"{model} is busy" if getattr(e, "rule", "") == "backend-helpers" else f"{model} did not answer"


def _waits(svc, route: tuple) -> str:
    """What the chat says while a message waits behind a sprint: for how long, and what comes then."""
    s = (getattr(svc.pool, "backends", None) or {}).get(route[0])
    m = max(1, round(float(getattr(getattr(s, "config", None), "queue_timeout_seconds", 300) or 0) / 60))
    return (f"{WAITS}, up to {m} minute{'s' if m > 1 else ''}. A working sprint seldom makes one. After that the "
            "next model on the list is asked, or you ask again.")


def _begun(svc, pid: str, backend: str) -> bool:
    """Has the answer's call its stream and its place at the server, or does it still wait for them?"""
    if svc.ledger is not None and not any(c.backend == backend and c.session_id == f"{PERSONA}:{pid}"
                                          for c in list(svc.ledger._active.values())):
        return False
    q = next((x for x in svc.pool.queue_status() if x["backend"] == backend), {}) \
        if hasattr(svc.pool, "queue_status") else {}
    return not any(x.get("client") == CLIENT for x in q.get("waiters") or [])


def _busy(db, pid: str, now: float) -> bool:
    return pid in TALKING or bool(db.query_one(
        "SELECT 1 AS x FROM owner_chat_msgs WHERE project=? AND state='running' AND COALESCE(beat, ts) >= ?",
        (pid, now - OW.GONE_S)))


def _store(svc, pid: str, text: Any, again: Any, by: str, plain: bool, asked: str = "",
           pictures: Any = None) -> tuple:
    """Keeps the message and the place of its answer: (id of the message, id of the answer, the text, whether
    the answer is made without the figures: when who asks or who wrote may not see them)."""
    _need_on(svc, pid)
    pics = owner_pics.read(pictures, OW.setting(svc, pid)) if again is None else []
    db, now = svc.db, svc.control.clock()
    with OW._LOCK:
        if _busy(db, pid, now):
            raise ChatError("it is answering already: wait for that answer", "running", 409)
        if again is not None:
            last = db.query_one("SELECT * FROM owner_chat_msgs WHERE project=? AND role='person' ORDER BY id DESC "
                                "LIMIT 1", (pid,))
            if not last or last["id"] != again:
                raise ChatError("only the last message can be asked again", "not_found", 404)
            if db.query_one("SELECT 1 AS x FROM owner_chat_msgs WHERE project=? AND answers=? AND state='done'",
                            (pid, last["id"])):
                raise ChatError("it has its answer already", "answered", 409)
            db.execute("DELETE FROM owner_chat_msgs WHERE project=? AND answers=? AND (state!='running' OR "
                       "COALESCE(beat, ts) < ?)", (pid, last["id"], now - OW.GONE_S))
            mid, text, plain = last["id"], last["text"], plain or bool(last["limited"])
        else:
            if not isinstance(text, str) or not text.strip() and not pics:
                raise ChatError("say something")
            if len(text.strip()) > TEXT_MAX:
                raise ChatError(f"a message has at most {TEXT_MAX:,} characters")
            text = _clean(svc, text.strip(), TEXT_MAX)
            mid = db.execute("INSERT INTO owner_chat_msgs (project, ts, role, by_who, text, open, limited, asked, "
                             "pics) VALUES (?,?,'person',?,?,1,?,?,?)",
                             (pid, now, by, text, int(plain), asked or None, len(pics)))
            try:
                owner_pics.keep(db, pid, mid, pics)
            except Exception as e:                                # noqa: BLE001 (a full disk: then nothing is kept)
                log.exception("the pictures of a message to the watching Owner of %s were not kept", pid)
                for sql in ("DELETE FROM owner_chat_msgs WHERE project=? AND id=?",
                            "DELETE FROM owner_chat_pics WHERE project=? AND msg=?"):
                    db.execute(sql, (pid, mid))
                raise ChatError(f"the message was not kept, because its pictures could not be: {_s(e, 120)}. Try "
                                "again later, or send it without them", "pictures", 422) from None
        # only one at a time, also when another router process has the same database
        if not db.execute_count(
                "INSERT INTO owner_chat_msgs (project, ts, role, state, answers, open, beat) SELECT ?,?,'owner',"
                "'running',?,?,? WHERE NOT EXISTS (SELECT 1 FROM owner_chat_msgs WHERE project=? AND "
                "state='running' AND COALESCE(beat, ts) >= ?)",
                (pid, now, mid, int(plain), now, pid, now - OW.GONE_S)):
            raise ChatError("it is answering already: wait for that answer, then press Ask again", "running", 409)
        aid = db.query_one("SELECT MAX(id) AS i FROM owner_chat_msgs WHERE project=? AND answers=?", (pid, mid))["i"]
        TALKING[pid] = aid
    return mid, aid, text, plain


async def say(svc, pid: str, by: str, plain: bool, text: Any = None, again: Any = None,
              asked: str = "", key: str = "", pictures: Any = None) -> asyncio.Task:
    """Keeps a message (or takes the last one `again`) and begins its answer. The answer goes on as a task
    with the writer's own sign-in, also when the page is closed. `asked`: see SCHEMA; `key`: whose tokens of the day
    it uses (owner_keys.py); `pictures`: as data URLs (owner_pics.py)."""
    loop = asyncio.get_running_loop()
    stored = loop.create_future()

    async def go() -> None:
        # the task keeps the message too: a page that goes away in between cannot leave a place taken
        try:
            begun = await asyncio.to_thread(_store, svc, pid, text, again, by, plain, asked, pictures)
        except BaseException as e:                                # noqa: BLE001
            if not stored.done():
                stored.set_exception(e if isinstance(e, Exception) else ChatError("the router stops now"))
            return
        if not stored.done():
            stored.set_result(None)
        await _answer(svc, pid, *begun, key)
    t = loop.create_task(go(), context=contextvars.copy_context())
    _TASKS.add(t)
    t.add_done_callback(_TASKS.discard)
    await stored
    return t


def _say_so(db, pid: str, aid: int, note: str) -> None:
    """What the page says under an answer that is being made."""
    db.execute("UPDATE owner_chat_msgs SET note=? WHERE project=? AND id=? AND state='running'", (note, pid, aid))


def _set(db, pid: str, aid: int, **f) -> None:
    f = {k: json.dumps(v, separators=(",", ":")) if isinstance(v, list) else v for k, v in f.items()}
    db.execute(f"UPDATE owner_chat_msgs SET {', '.join(k + '=?' for k in f)} WHERE project=? AND id=?",
               (*f.values(), pid, aid))


async def _beat(svc, pid: str, aid: int) -> None:
    while True:
        await asyncio.sleep(OW.BEAT_S)
        try:
            await asyncio.to_thread(_set, svc.db, pid, aid, beat=svc.control.clock())
        except Exception:
            log.exception("an answer of the watching Owner could not say that it is being made")


def _end(svc, pid: str, aid: int, row: dict, key: str = "", fresh: int = 0, turn: tuple = ()) -> None:
    row = {**row, "beat": svc.control.clock()}                     # (when it ended)
    with OW._LOCK:
        try:
            if not on(svc, pid):               # what it said is not kept any more, only that it was stopped
                row = {"state": "cut_off", "note": ENDED, **{k: row[k] for k in ("tokens_in", "tokens_out", "beat")}}
            if key:
                from . import owner_keys
                owner_keys.note_used(svc.db, key, fresh, row["beat"])
            _set(svc.db, pid, aid, **row)
            if row["state"] == "done" and turn:
                owner_past.keep(svc.db, pid, *turn)
            _trim(svc.db, pid, OW.setting(svc, pid), svc.control.clock())
        finally:
            if TALKING.get(pid) == aid:
                TALKING.pop(pid)


async def _answer(svc, pid: str, mid: int, aid: int, text: str, plain: bool, key: str = "") -> None:
    from . import client_auth, configops, owner_keys, request_context
    from .budget import is_paid
    from .usage_stop import KEEPS_TO_STOP
    KEEPS_TO_STOP.set(not STOPPED_TOO)          # also for a stop that begins while the call waits for its turn
    # the writer's own call: a user reaches what was given to that user. A session of its own for each
    # project, so two projects never share a place at the local server or a prompt cache
    me = {k: v for k, v in client_auth.current().items() if k in WRITER}
    client_auth._client.set({**me, "client_id": CLIENT, "session_key": f"{PERSONA}:{pid}"})
    request_context.route_begin()
    request_context.note_route(persona=PERSONA, queue_class="A")
    got: dict = {"in": 0, "out": 0, "read": [], "answers": 0, "broken": False, "guess": False}
    row: dict = {"state": "failed", "note": "no model answered"}
    turn, pics, past = None, [], []
    whys, blind = [], []                     # why none answered; the models that cannot see the pictures
    alive = asyncio.ensure_future(_beat(svc, pid, aid))
    try:
        cfg = OW.setting(svc, pid)
        routes, none = await asyncio.to_thread(OW.picked, svc, cfg)
        if not routes:
            whys.append("no model can answer now" if plain else none)
        pics, gone = await asyncio.to_thread(owner_pics.of, svc.db, pid, mid)
        if gone:                                 # (also said to the model)
            blind.append(owner_pics.gone_words(gone))
        past = await asyncio.to_thread(owner_past.of, svc.db, pid, plain, mid, cfg)
        old = sum(p["pics"] for p in past)
        first, second = await asyncio.to_thread(_question, svc, pid, text, plain, mid, len(pics), past)
        sec = await asyncio.to_thread(OW._secrets, svc)
        for backend, model in routes:
            s = (getattr(svc.pool, "backends", None) or {}).get(backend)
            route = (backend, model, s is None or is_paid(s.config))
            try:
                await asyncio.to_thread(_may, svc, pid, route)
                sees = not (pics or old) or await asyncio.to_thread(owner_pics.sees, svc, backend, model)
                if pics and not sees:
                    blind.append(f"{model} cannot see pictures, so it was not asked")
                    raise Skip(blind[-1])
                if key and route[2] and (full := await asyncio.to_thread(
                        owner_keys.limit_reached, svc.db, key, svc.control.clock())):
                    raise Skip(full)               # (a local model of the list may still answer)
                sprint = [] if route[2] or not await asyncio.to_thread(OW.local_sprint, svc) else [True]
                await asyncio.to_thread(_say_so, svc.db, pid, aid, _waits(svc, route) if sprint else "")

                async def waits(sprint=sprint, backend=backend) -> None:
                    # what it costs the sprint is said when the call really began
                    if sprint and await asyncio.to_thread(_begun, svc, pid, backend):
                        sprint.clear()
                        await asyncio.to_thread(_say_so, svc.db, pid, aid, SPRINT)
                ASKING[pid] = backend
                chat = {"check": lambda route=route: _may(svc, pid, route), "waits": waits, "tokens": TOKENS,
                        "chars": SAY_CHARS, "last": "answer the person now", "pictures": pics,
                        "past": owner_past.sent(past, sees)}
                try:
                    out = await OW._talk(svc, pid, route, first, second, got, False, plain=plain, chat=chat)
                except Exception as e:                            # noqa: BLE001
                    if not (old and sees and owner_past.refused(e)):
                        raise
                    # with the earlier pictures it can refuse every question from now on: once more without
                    log.warning("the chat of %s: %s refused the earlier pictures: %s", pid, model,
                                _s(owner_pics.no_data(str(e)), 300))
                    alone = (await asyncio.to_thread(_question, svc, pid, text, plain, mid, len(pics)))[1]
                    out = await OW._talk(svc, pid, route, first, alone, got, False, plain=plain,
                                         chat={**chat, "past": []})
                    await asyncio.to_thread(owner_past.drop, svc.db, pid)
                    past = []
                    blind.append(f"{model} did not take the earlier picture{'s' if old > 1 else ''} again, so it "
                                 "answered without")
            except Skip as e:
                whys.append(e.plain if plain else str(e))
                continue
            except Exception as e:                                # noqa: BLE001
                whys.append(await asyncio.to_thread(_failed, svc, pid, route, e, plain))
                continue
            if not sees:
                blind.append(f"{model} cannot see pictures, so it answered without the earlier "
                             f"picture{'s' if old > 1 else ''}")
            # as it was sent, to the letter: the cache knows it by that. Only a known key goes
            turn = [{**m, "content": configops.scrub(m["content"], sec)} for m in got["turn"]]
            row = {"state": "done", "text": _clean(svc, out["say"], SAY_CHARS), "note": "; ".join(blind),
                   "model": model, "backend": backend, "paid": int(route[2]), "would": [
                       {**w, **{k: OW._plain(sec, w[k], 400) for k in ("target", "detail", "why")}}
                       for w in out["would"]]}
            break
        else:
            if pics and blind and len(blind) == len(whys) + bool(gone):
                whys.append(owner_pics.NONE_SEES)
            row["note"] = _clean(svc, "; ".join(dict.fromkeys(whys)), 600) or "no model answered"
    except asyncio.CancelledError:
        row = {"state": "cut_off", "note": CUT_OFF}
        raise
    except Exception as e:                                        # noqa: BLE001 (the person reads it)
        log.exception("an answer of the watching Owner of %s failed", pid)
        row["note"] = "the answer failed; the router's log says why" if plain else _s(owner_pics.no_data(str(e)), 200)
    finally:
        alive.cancel()
        ASKING.pop(pid, None)
        row.update(tokens_in=got["in"], tokens_out=got["out"])
        await asyncio.shield(asyncio.to_thread(_end, svc, pid, aid, row, key, got.get("fresh", 0),
                                                      (mid, plain, len(pics), not owner_past.since(past, plain)[0], turn)))


# ------------------------------------------------------------------------------- what the page shows

def view(svc, pid: str, plain: bool, before: int = 0) -> dict:
    """The newest rows (or those before one), oldest first. `plain`: for a person who may not see the
    figures of the shared subscriptions."""
    if not on(svc, pid):
        return {"on": False, "project": pid}
    db, now = svc.db, svc.control.clock()
    ensure(db)
    busy = _busy(db, pid, now)         # before the rows: an answer that ends in between is read once more
    rows = db.query("SELECT * FROM owner_chat_msgs WHERE project=? AND (?=0 OR id < ?) ORDER BY id DESC LIMIT ?",
                    (pid, before, before, PAGE + 1))
    more, rows = len(rows) > PAGE, rows[:PAGE][::-1]
    out, ids = [], OW.known(svc, pid) if plain else None
    pics = owner_pics.shown(db, pid, [r["id"] for r in rows if r["pics"]])
    for r in rows:
        x = {"id": r["id"], "ts": r["ts"], "role": r["role"], "by": r["by_who"] or "", "text": r["text"] or "",
             "state": r["state"] or "done", "note": r["note"] or "", "model": r["model"] or "",
             "paid": bool(r["paid"]), "tokens": int(r["tokens_in"] or 0) + int(r["tokens_out"] or 0),
             "would": [{**w, "says": OW.DO.get(w["do"], w["do"]), "target": OW._at(w, ids)}
                       for w in _uj(r["would"], []) or []],
             "hidden": False}
        if x["state"] == "running" and TALKING.get(pid) != r["id"] and float(r["beat"] or r["ts"]) < now - OW.GONE_S:
            x.update(state="cut_off", note=CUT_OFF)
        if r["pics"]:
            x.update(pics=pics.get(r["id"], []), pics_gone=r["pics"] - len(pics.get(r["id"], [])))
        if plain and not r["open"]:
            x.update(hidden=bool(x["text"]), text="", tokens=0,
                     note=x["note"] if x["note"].startswith(NO_FIGURES) else "")
            for w in x["would"]:
                w["detail"] = w["why"] = ""
        out.append(x)
    last = db.query_one("SELECT id FROM owner_chat_msgs WHERE project=? AND role='person' ORDER BY id DESC LIMIT 1",
                        (pid,))
    a = last and db.query_one("SELECT id, state, beat, ts FROM owner_chat_msgs WHERE project=? AND answers=? "
                              "ORDER BY id DESC LIMIT 1", (pid, last["id"]))
    v = {"on": True, "project": pid, "msgs": out, "more": more, "running": busy, "memory": memory(db, pid),
         "again": last["id"] if last and not busy and (not a or a["state"] != "done") else None,
         "limits": {"text": TEXT_MAX, "entry": ENTRY_CHARS, "entries": ENTRIES,
                    "pictures": OW.setting(svc, pid).pictures, "picture_mb": OW.setting(svc, pid).picture_mb},
         "server_ts": now}
    if not plain:
        v["tokens_day"] = int((db.query_one(
            "SELECT SUM(COALESCE(tokens_in,0)+COALESCE(tokens_out,0)) AS n FROM owner_chat_msgs WHERE project=? AND "
            "role='owner' AND ts >= ?", (pid, now - OW.DAY)) or {}).get("n") or 0)
    return v
