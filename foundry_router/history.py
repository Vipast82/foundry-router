"""The history file (v0.181.428): what Foundry did, kept for good.

The router's own database forgets its calls after two weeks and its ledger after three months.
This module copies the facts about them every few minutes into a file of their own,
`history.sqlite` in the data folder, which every backup holds like the other databases there.

  calls   one row per model call: when, through which connection, which model and persona, for which
          project and sprint, its tokens, its waiting time, how it ended
  usage   one row per reading of a subscription: percent of the week and of the five hours
  marks   what may explain a change: a new version, a changed setting (which, never its value), a
          usage stop and its end, a sprint's new state
  days    the same figures per day and group, worked out from `calls`

Facts only: no prompt, no answer, no tool argument, no error text, no key, no address, and a person
only as a number (the router's own database knows whose). TEXT_COLUMNS lists every column that holds
text; a test fails when another one appears.

A call is known from two places: `perf_samples` (its figures, one row per finished call) and
`usage_events` (the ledger: whose work it was; also the calls that failed or were refused). The two are
put together by the request's id, the connection and the model (`_same`). A call found in only one of them is
kept as it is.

Nothing is deleted from those two tables before it is here: `Database.delete_in_steps` asks `limit`, so that
holds for every clean-up there is, and for one that is written later. What was copied is remembered in the history file
itself, in the same transaction as the rows: a break in the middle leaves neither a gap nor a row twice.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import re
import secrets
import shutil
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger(__name__)

EVERY_S = 240                  # a call is here within five minutes
FIRST_S = 60                   # after a start
STEP = 500                     # rows per transaction
PAUSE_S = 0.005                # between two steps
SETTLE_S = 10                  # a call this young may not be in the ledger yet: next time
APART_S = 3600                 # a program may use a request's id again: its two rows are never further apart
CLOSE_S = 5                    # ... and when the connection differs, or there is no id, only this far
AHEAD_S = 60                   # a time further ahead than this is a clock that was wrong, not a young call
STUCK_S = 86400                # a ledger row that is "running" for so long holds no clean-up up any more
LATE_S = 3600                  # without a copy for so long: an alert
STOP_FREE = 2e9                # below so much free room nothing is written any more
TRIM_EVERY_S = 3600
MIN_KEEP_DAYS = 30
NAME = "history.sqlite"
ALERT = "history:late"
TABLES = ("perf_samples", "usage_events")      # what is not deleted before it is here

_GROUP = ("conn", "model", "persona", "client", "project", "sprint", "role", "person", "bench")
_SUMS = ("tokens_in", "tokens_cached", "tokens_cache_new", "tokens_out", "tokens_think", "wall_ms")

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT)",
    # ledger rows of calls that were still running, looked at again each time
    "CREATE TABLE IF NOT EXISTS running (ledger_id INTEGER PRIMARY KEY, ts REAL)",
    "CREATE TABLE IF NOT EXISTS stale (day TEXT PRIMARY KEY)",
    """CREATE TABLE IF NOT EXISTS calls (
      id INTEGER PRIMARY KEY,
      ts REAL NOT NULL,             -- when it ended (UTC seconds)
      started REAL,
      conn TEXT, model TEXT, persona TEXT, mode TEXT, client TEXT, project TEXT, sprint TEXT,
      run TEXT, role TEXT, session TEXT, conversation TEXT, request_id TEXT, purpose TEXT,
      person TEXT,                  -- a number, never a name
      paid INTEGER,
      bench INTEGER,                -- 1 = a benchmark's own call
      outcome TEXT,                 -- ok | error | refused | released (never sent)
      rule TEXT,                    -- why it was refused: the rule's short name
      finish TEXT,
      tokens_in INTEGER, tokens_cached INTEGER, tokens_cache_new INTEGER,
      tokens_out INTEGER, tokens_think INTEGER,
      wait_ms REAL,                 -- until the first token
      queue_ms REAL, prefill_ms REAL, decode_ms REAL, wall_ms REAL,
      sample_id INTEGER, sample_ts TEXT,     -- its row in perf_samples, NULL = none
      ledger_id INTEGER, ledger_ts REAL,     -- its row in usage_events, NULL = none
      old_id INTEGER)                        -- from the request records of before both""",
    "CREATE UNIQUE INDEX IF NOT EXISTS calls_sample ON calls(sample_id, sample_ts) WHERE sample_id IS NOT NULL",
    "CREATE UNIQUE INDEX IF NOT EXISTS calls_ledger ON calls(ledger_id, ledger_ts) "
    "WHERE ledger_id IS NOT NULL",
    "CREATE UNIQUE INDEX IF NOT EXISTS calls_old ON calls(old_id) WHERE old_id IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS calls_ts ON calls(ts)",
    "CREATE INDEX IF NOT EXISTS calls_request ON calls(request_id) WHERE request_id != ''",
    "CREATE INDEX IF NOT EXISTS calls_sprint ON calls(project, sprint, ts) WHERE sprint != ''",
    """CREATE TABLE IF NOT EXISTS usage (
      account TEXT, ts REAL, provider TEXT, week_pct REAL, week_resets REAL, five_pct REAL, five_resets REAL,
      PRIMARY KEY (account, ts))""",
    "CREATE INDEX IF NOT EXISTS usage_ts ON usage(ts)",
    """CREATE TABLE IF NOT EXISTS marks (
      id INTEGER PRIMARY KEY, ts REAL NOT NULL,
      kind TEXT,                    -- version | config | stop | go_on | sprint
      source TEXT, project TEXT, sprint TEXT, provider TEXT, account TEXT, before TEXT, what TEXT)""",
    "CREATE UNIQUE INDEX IF NOT EXISTS marks_once ON marks(kind, source, ts)",
    "CREATE INDEX IF NOT EXISTS marks_ts ON marks(ts)",
    """CREATE TABLE IF NOT EXISTS days (
      day TEXT NOT NULL,            -- on the router's clock
      conn TEXT, model TEXT, persona TEXT, client TEXT, project TEXT, sprint TEXT, role TEXT, person TEXT,
      bench INTEGER, calls INTEGER, errors INTEGER, refused INTEGER,
      tokens_in INTEGER, tokens_cached INTEGER, tokens_cache_new INTEGER, tokens_out INTEGER,
      tokens_think INTEGER, wall_ms REAL, wait_ms REAL, wait_n INTEGER)""",
    "CREATE INDEX IF NOT EXISTS days_day ON days(day)",
)

# every column that may hold text. One that is not here fails tests/test_history_v428.py: think
# first whether it can hold a prompt, an answer, an error, a key, an address or a person's name
TEXT_COLUMNS = {
    "state": {"key", "value"}, "running": set(), "stale": {"day"},
    "calls": {"conn", "model", "persona", "mode", "client", "project", "sprint", "run", "role", "session",
              "conversation", "request_id", "purpose", "person", "outcome", "rule", "finish", "sample_ts"},
    "usage": {"account", "provider"},
    "marks": {"kind", "source", "project", "sprint", "provider", "account", "before", "what"},
    "days": {"day", "conn", "model", "persona", "client", "project", "sprint", "role", "person"},
}

# both in the router's own database: whose a number is, and marks (the salt of `clean`, and a deleted
# user's name as a hash, so that it is still known as a person's when a last call comes later)
PEOPLE = "CREATE TABLE IF NOT EXISTS history_people (name TEXT PRIMARY KEY, number TEXT NOT NULL)"
SECRET = "CREATE TABLE IF NOT EXISTS history_marks (kind TEXT, mark TEXT, PRIMARY KEY (kind, mark))"

_SAMPLE = ("id, ts, model, backend, persona, mode, prompt_tokens, completion_tokens, cached_tokens, "
           "cache_write_tokens, reasoning_tokens, decode_ms, prefill_ms, ttft_ms, wall_ms, queue_ms, finish_reason, "
           "run_label, request_id, client_id, project_id, work_task_id, run_id, role, conversation")
_LEDGER = ("id, ts, settled_ts, request_id, client_id, session_id, persona, backend, model, paid, status, "
           "input_tokens, output_tokens, rule, project_id, work_task_id, run_id, role, purpose, user")
_OUTCOME = {"settled": "ok", "error": "error", "denied": "refused", "released": "released"}

_MAIL = re.compile(r"[^\s@/:|]+@[^\s@/:|]+\.[A-Za-z]{2,}")
_ADDR = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])|(?<![0-9A-Fa-f:])(?:[0-9A-Fa-f]{1,4}:+){3,7}[0-9A-Fa-f]{1,4}(?![0-9A-Fa-f:])")
_ADDR6 = re.compile(r"[0-9A-Fa-f:]*::[0-9A-Fa-f:.]*")
_PART = re.compile(r"[^|:/\s]+")
_OWNER = re.compile(r"owner-(?:chat|watch):([^:|\s]+)$")
_USER = re.compile(r"(^|\|)user:([^:|]+)")
_CODE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,47}")
_BENCH = re.compile(r"bench\d* ?")


class Wait(Exception):
    """Nothing is copied now, and why, in words for the owner."""


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def clean(value: Any, limit: int = 120, salt: str = "") -> str:
    """A name or an id as it may be kept: one line, short, and no e-mail or network address in it."""
    def sign(m) -> str:
        return "#" + _sha(salt + m.group())[:8]

    def six(m) -> str:
        try:
            ipaddress.IPv6Address(m.group())
        except ValueError:
            return m.group()
        return sign(m)
    t = _MAIL.sub(sign, " ".join(str(value or "").split()))
    return _ADDR6.sub(six, _ADDR.sub(sign, t))[:limit]


def code(value: Any) -> str:
    """A short fixed word of Foundry's own ('stop', 'backend-helpers'); anything else is dropped."""
    t = str(value or "")
    return t if _CODE.fullmatch(t) else ""


def _epoch(value: Any) -> Optional[float]:
    if isinstance(value, (int, float)):
        return float(value)
    try:
        d = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()


def _n(v: Any) -> Optional[int]:
    return None if v is None else int(v)


def day_of(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def day_start(day: str, plus: int = 0) -> float:
    y, m, d = (int(x) for x in day.split("-"))
    return time.mktime((y, m, d + plus, 0, 0, 0, 0, 0, -1))


def forget_person(db, name: str) -> None:
    """A deleted user's number is nobody's from now on: the facts stay, whose they were does not."""
    db.execute(PEOPLE)
    db.execute(SECRET)
    db.execute("INSERT OR IGNORE INTO history_marks (kind, mark) VALUES ('gone',?)", (_sha(name),))
    db.execute("DELETE FROM history_people WHERE name=?", (name,))
    h = getattr(db, "history", None)
    if h is not None:
        h._people.pop(name, None)


class History:
    def __init__(self, db, path: Any, cfg, clock=time.time, version: str = "", keys=dict):
        """`cfg` = a callable: the config's `history` part, read anew each time. `keys` = the same for
        {name of a program's key: the user it belongs to, '' = no user}."""
        self.db, self.path, self._cfg, self.clock = db, str(path), cfg, clock
        self.version, self._keys, self._owners = version, keys, {}
        self._con: Optional[sqlite3.Connection] = None
        self._lock = threading.RLock()                 # the history's own connection
        self._one = threading.Lock()                   # one copy at a time
        self._safe: dict[str, int] = {}                # {table: the last id that may be deleted}
        self._people: dict[str, str] = {}
        self._users: set[str] = set()                  # all users, and the hashes of deleted ones: per round
        self._gone: set[str] = set()
        self._salt = ""
        self._stop = threading.Event()                 # the router stops: a round ends after its step
        self._moved: Optional[float] = None            # a round that is under way: when it last got on
        self.keep_from = 0.0
        self._trimmed = 0.0
        self.started = clock()
        self.error = ""                                # why the last copy did not work
        self.last_ok: Optional[float] = None
        db.history = self
        db.delete_limit = self.limit

    # -- what others ask ---------------------------------------------------------------------

    @property
    def on(self) -> bool:
        return bool(self._cfg().enabled)

    def limit(self, table: str) -> Optional[int]:
        """The last row of this table that may be deleted; None = no limit. Before the first look
        after a start, and when the file cannot be read, that is none."""
        if table not in TABLES or not self.on:
            return None
        return self._safe.get(table, 0)

    def readings_until(self, before: float) -> float:
        """The readings of the subscriptions older than this may go: `before`, or earlier."""
        if not self.on:
            return before
        return before if self.last_ok is not None and self.last_ok >= before else 0.0

    def catch_up(self) -> str:
        """Right before something is deleted by hand: copy all there is. '' = done, else why not."""
        if not self.on:
            return ""
        self.copy(settle=0)
        return self.error

    def copy(self, settle: float = SETTLE_S) -> dict:
        """One round. Never raises; `error` says why one did not work."""
        out: dict = {}
        if not self.on or self._stop.is_set():
            return out
        with self._one:
            self._moved = self.clock()
            try:
                out = self._round(settle)
                self.error = ""
            except Wait as e:
                self.error = str(e)
            except sqlite3.DatabaseError as e:
                self.error = (f"the history file {Path(self.path).name} could not be written or read "
                              f"({type(e).__name__}; docs/HISTORY.md says what to do)")
                log.warning("the history file was not filled", exc_info=True)
                self._close()
            except Exception as e:                               # noqa: BLE001
                self.error = f"the copy failed ({type(e).__name__})"
                log.exception("the history file was not filled")
            finally:
                self._moved = None
        return out

    def _go(self) -> None:
        """Between two steps: on, or an end because the router stops. What is done stays done."""
        if self._stop.is_set():
            raise Wait("the router is stopping")
        self._moved = self.clock()

    def check(self, svc) -> None:
        """The alert after an hour without a copy, and its end."""
        from .training_alerts import resolve
        now = self.clock()
        since = self._ok_at() or self.started
        late = self._late()
        cc = getattr(svc, "control", None)
        if cc is None:
            return
        if late:
            cc.raise_alert(ALERT, "history", "high", "The history file is not being filled", (
                f"Nothing was copied for {int((now - since) / 60)} minutes: {self.error or 'the copy does not run'}. "
                "Until it works again the router deletes only the calls that were copied before, so its own database "
                "grows. Logs, Data shows the history file; it can also be switched off there."), {})
        elif self._open_alert(svc):
            resolve(svc, ALERT, "the history file is filled again" if self.on else "the history was switched off")

    def _late(self) -> bool:
        now = self.clock()                             # (a start gets a few minutes to do it, a long first round its time)
        last = max(self._ok_at() or self.started, self._moved or 0.0)
        return self.on and now - last > LATE_S and now - self.started > 2 * EVERY_S

    def _open_alert(self, svc) -> bool:
        return bool(svc.db.query_one("SELECT 1 AS x FROM cc_alerts WHERE dedupe_key=? AND status IN "
                                     "('new','acknowledged','dismissed')", (ALERT,)))

    def size(self) -> int:
        try:
            return sum(p.stat().st_size for p in (Path(self.path), Path(self.path + "-wal")) if p.is_file())
        except OSError:
            return 0

    def view(self) -> dict:
        """What Logs, Data shows. Reads a few hundred rows at most."""
        cfg = self._cfg()
        out = {"enabled": bool(cfg.enabled), "keep_days": int(cfg.keep_days), "min_keep_days": MIN_KEEP_DAYS,
               "file": Path(self.path).name, "bytes": self.size(), "error": self.error, "last_copy": None,
               "calls": 0, "first_day": None, "last_day": None, "waiting": None, "late": False}
        if not out["bytes"] and not cfg.enabled:
            return out
        try:
            with self._lock:
                c = self._open()
                r = c.execute("SELECT COALESCE(SUM(calls),0), MIN(day), MAX(day) FROM days").fetchone()
                out.update(calls=r[0], first_day=r[1], last_day=r[2], last_copy=self._ok_at())
                pos = {t: int(self._get(c, f"pos:{t}") or 0) for t in TABLES}
            out["waiting"] = sum(max(0, (self._top(t) or 0) - pos[t]) for t in TABLES)
        except sqlite3.DatabaseError as e:
            self._close()
            out["error"] = out["error"] or f"the history file cannot be read ({type(e).__name__})"
        out["late"] = self._late()
        return out

    def close(self) -> None:
        """For good: a round under way ends after its step (the next start goes on there)."""
        self._stop.set()
        if self._one.acquire(timeout=20):              # (longer only when the disk does not answer)
            try:
                self._close()
            finally:
                self._one.release()

    # -- the file ----------------------------------------------------------------------------

    def _open(self) -> sqlite3.Connection:
        with self._lock:
            if self._con is None:
                c = sqlite3.connect(self.path, timeout=30, check_same_thread=False, isolation_level=None)
                try:
                    c.row_factory = sqlite3.Row
                    c.execute("PRAGMA auto_vacuum=INCREMENTAL")
                    c.execute("PRAGMA journal_mode=WAL")
                    c.execute("PRAGMA synchronous=FULL")     # what is copied may be deleted elsewhere: it is on the disk
                    for s in SCHEMA:
                        c.execute(s)
                except BaseException:
                    c.close()
                    raise
                self._con = c
            return self._con

    def _close(self) -> None:
        with self._lock:
            self._safe = {}                            # (not known any more: nothing may be deleted)
            con, self._con = self._con, None
            if con is not None:
                try:
                    con.close()
                except sqlite3.Error:
                    pass

    def _tx(self, work) -> Any:
        """work(connection) in one transaction."""
        with self._lock:
            c = self._open()
            c.execute("BEGIN IMMEDIATE")
            try:
                out = work(c)
                c.execute("COMMIT")
                return out
            except BaseException:
                if c.in_transaction:
                    c.execute("ROLLBACK")
                raise

    @staticmethod
    def _get(c, key: str) -> Optional[str]:
        r = c.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        return r[0] if r else None

    @staticmethod
    def _put(c, key: str, value: Any) -> None:
        c.execute("INSERT OR REPLACE INTO state (key, value) VALUES (?,?)", (key, str(value)))

    def _ok_at(self) -> Optional[float]:
        if self.last_ok is None and self._lock.acquire(timeout=5):
            try:
                v = self._get(self._open(), "last_ok")
                self.last_ok = float(v) if v else None
            except (sqlite3.Error, ValueError):
                return None
            finally:
                self._lock.release()
        return self.last_ok

    # -- the router's database ---------------------------------------------------------------

    def _read(self, sql: str, params: tuple = ()) -> list[dict]:
        return self.db.ro_query(sql, params)

    def _top(self, table: str) -> Optional[int]:
        return (self._read(f"SELECT MAX(rowid) AS m FROM {table}") or [{}])[0].get("m")

    def _from(self, c, table: str) -> int:
        """The row after which to go on. From the start when the router's database is another one than
        the last time (a restored backup uses its numbers again); what is here already is not taken twice."""
        pos, was = int(self._get(c, f"pos:{table}") or 0), self._get(c, f"at:{table}")
        if not pos:
            return 0
        top = self._top(table)
        if top is None or top < pos:
            return 0
        r = self._read(f"SELECT ts FROM {table} WHERE rowid=?", (pos,))
        return 0 if r and was is not None and str(r[0]["ts"]) != was else pos

    def _steps(self, table: str, columns: str, each, until: Optional[float] = None) -> int:
        """each(connection, row) for every row that is not here yet, a step at a time. `until`: younger
        rows wait for the next time; one with a time that is not here yet does not."""
        with self._lock:
            pos = self._from(self._open(), table)
        n, ahead = 0, self.clock() + AHEAD_S
        while True:
            self._go()
            rows = self._read(f"SELECT rowid AS _at, {columns} FROM {table} WHERE rowid > ? ORDER BY rowid LIMIT ?",
                              (pos, STEP))
            full = len(rows) == STEP
            if until is not None:
                cut = next((i for i, r in enumerate(rows) if until < (_epoch(r["ts"]) or 0) <= ahead), None)
                if cut is not None:
                    rows, full = rows[:cut], False

            def work(c, rows=rows):
                for r in rows:
                    each(c, r)
                self._put(c, f"pos:{table}", rows[-1]["_at"])
                self._put(c, f"at:{table}", rows[-1]["ts"])
            if rows:
                self._tx(work)
                n += len(rows)
                pos = rows[-1]["_at"]
                self._room()
            if not full:
                break
            time.sleep(PAUSE_S)
        with self._lock:                               # (also when nothing was new: it stands)
            self._open().execute("INSERT OR REPLACE INTO state (key, value) VALUES (?,?)", (f"pos:{table}", str(pos)))
        return n

    def _room(self) -> None:
        if self.path == ":memory:":
            return
        free = shutil.disk_usage(Path(self.path).parent).free
        if free < STOP_FREE:
            raise Wait(f"only {free / 1e9:.1f} GB are free on the router's disk, and below {STOP_FREE / 1e9:g} GB "
                       "nothing is written")

    def _person(self, name: str) -> str:
        """The number that stands for a person. It is made up, and only the router's database knows whose it is."""
        if not name:
            return ""
        if name not in self._people:
            if not self._is_user(name):
                return ""                              # deleted since: nobody's
            self.db.execute("INSERT OR IGNORE INTO history_people (name, number) VALUES (?,?)",
                            (name, secrets.token_hex(4)))
            if not self._is_user(name):                # (deleted at this moment)
                self.db.execute("DELETE FROM history_people WHERE name=?", (name,))
                return ""
            self._people[name] = self.db.query_one(
                "SELECT number FROM history_people WHERE name=?", (name,))["number"]
        return self._people[name]

    def _is_user(self, name: str) -> bool:
        return bool(self._has("users") and self.db.query_one("SELECT 1 AS x FROM users WHERE name=?", (name,)))

    def _know(self) -> None:
        """At the start of a round: who is a user, who was one, and the salt."""
        self.db.execute(PEOPLE)
        self.db.execute(SECRET)
        self._users = {r["name"] for r in self.db.query("SELECT name FROM users")} if self._has("users") else set()
        self._gone = {r["mark"] for r in self.db.query("SELECT mark FROM history_marks WHERE kind='gone'")}
        self._owners = self._keys()
        if not self._salt:
            if not self.db.query_one("SELECT 1 AS x FROM history_marks WHERE kind='salt'"):
                self.db.execute("INSERT INTO history_marks (kind, mark) VALUES ('salt',?)", (secrets.token_hex(16),))
            self._salt = self.db.query_one("SELECT mark FROM history_marks WHERE kind='salt'")["mark"]

    def _whose(self, name: str) -> str:
        """The user this name belongs to, '' = none. Foundry names a user's own keys <user>.<name> and their
        machines <user>-<name>; no user's name is the beginning of another one's in that way (users.py)."""
        for i in [i for i, ch in enumerate(name) if ch in ".-" and i] + [len(name)]:
            if name[:i] in self._users or self._gone and _sha(name[:i]) in self._gone:
                return name[:i]
        return ""

    def _id(self, value: Any) -> str:
        """A caller's or a session's id. One that Foundry made from a user's name holds the number instead."""
        def part(m) -> str:
            who = self._whose(m.group())
            return (self._person(who) or "-") + m.group()[len(who):] if who else m.group()
        t = _USER.sub(lambda m: f"{m.group(1)}user:{self._person(m.group(2)) or '-'}", str(value or ""))
        return self.clean(_PART.sub(part, t))

    def _by(self, client: Any) -> str:
        """The number of the person whose program or key this is, '' = nobody's."""
        t = str(client or "")
        m, key = _USER.match(t), t.split("|")[0].split(":")[0]
        if not m and key in self._owners:                # its settings say whose it is
            return self._person(self._owners[key]) if self._owners[key] in self._users else ""
        return self._person(m.group(2) if m else self._whose(key))

    def clean(self, value: Any, limit: int = 120) -> str:
        return clean(value, limit, self._salt)

    # -- one round ---------------------------------------------------------------------------

    def _round(self, settle: float) -> dict:
        self._room()
        now = self.clock()
        self._know()
        self.keep_from = self._kept(now)
        self._before()
        out = {"ledger": self._ledger(), "samples": self._steps(
            "perf_samples", _SAMPLE, self._sample, until=now - settle)}
        with self._lock:
            c = self._open()
            first = c.execute("SELECT MIN(ledger_id) FROM running WHERE ts > ?", (now - STUCK_S,)).fetchone()[0]
            pos = {t: int(self._get(c, f"pos:{t}") or 0) for t in TABLES}
        self._safe = {"perf_samples": pos["perf_samples"],
                      "usage_events": min(pos["usage_events"], first - 1) if first else pos["usage_events"]}
        out["old"] = self._requests()
        out["usage"] = self._usage()
        out["marks"] = self._marks()
        out["days"] = self._days()
        self._trim(now)
        self._tx(lambda c: self._put(c, "last_ok", self.clock()))
        self.last_ok = self.clock()
        return out

    def _kept(self, now: float) -> float:
        """Calls older than this are not kept one by one. It never goes back: where calls were deleted, the sums
        of their days stay as they are. And it does not run ahead of the calls, so a wrong clock deletes nothing."""
        with self._lock:
            c = self._open()
            gone = float(self._get(c, "gone") or 0)
            newest = [c.execute("SELECT MAX(ts) FROM calls").fetchone()[0]]
        days = int(self._cfg().keep_days)
        if not days:
            return gone
        newest += [_epoch((self._read(f"SELECT ts FROM {t} ORDER BY rowid DESC LIMIT 1") or [{}])[0].get("ts")) for t in TABLES]
        last = max((t for t in newest if t), default=now) + 86400
        return max(gone, day_start(day_of(min(now, last)), -days))

    def _before(self) -> None:
        """Once, before anything is copied: where the request records are the only source."""
        with self._lock:
            if self._get(self._open(), "old_until") is not None:
                return
        first = [_epoch((self._read(f"SELECT MIN(ts) AS t FROM {t}") or [{}])[0].get("t")) for t in TABLES]
        self._tx(lambda c: self._put(c, "old_until", min([t for t in first if t is not None], default=self.clock())))

    def _add(self, c, row: dict) -> None:
        if row["ts"] < self.keep_from:
            return
        c.execute(f"INSERT INTO calls ({','.join(row)}) VALUES ({','.join('?' * len(row))})", tuple(row.values()))
        self._touch(c, row["ts"])

    @staticmethod
    def _touch(c, ts: float) -> None:
        c.execute("INSERT OR IGNORE INTO stale (day) VALUES (?)", (day_of(ts),))

    def _names(self, r: dict) -> dict:
        """What both sources say about a call, as it is kept."""
        return {"conn": self.clean(r["backend"]), "model": self.clean(r["model"]), "persona": self.clean(r["persona"]),
                "client": self._id(r["client_id"]), "project": self.clean(r["project_id"]),
                "sprint": self.clean(r["work_task_id"]), "run": self.clean(r["run_id"]), "role": code(r["role"]),
                "request_id": self.clean(r["request_id"])}

    @staticmethod
    def _same(c, lacks: str, names: dict, start: float, end: float, tokens: tuple) -> Any:
        """The row of this call that came from the other source and `lacks` this one, None = there is none.
        With a request's id: of this request and model, by its end or its beginning (a router that was killed
        ends a call late). A stream that the first connection could not take may name that one here and the
        real one there: then only right beside it. Without an id (benchmarks, research): the connection,
        the model and the end, and the tokens decide between two. (its id, its time, did it fail?)"""
        has = "ledger_id" if lacks == "sample_id" else "sample_id"
        rows = c.execute(
            "SELECT id, ts, started, conn, outcome, tokens_in, tokens_out FROM calls WHERE "
            + ("request_id=? AND request_id != '' " if names["request_id"] else "request_id=? AND ts BETWEEN ? AND ? ")
            + f"AND model=? AND {lacks} IS NULL AND {has} IS NOT NULL AND outcome IN ('ok','error')",
            (names["request_id"], *(() if names["request_id"] else (end - CLOSE_S, end + CLOSE_S)), names["model"])).fetchall()
        fits = []
        for x in rows:
            far, here = abs(x["ts"] - end), x["conn"] == names["conn"]
            began = abs((x["started"] or 0) - start) <= AHEAD_S
            if far <= CLOSE_S and (here or names["request_id"]) or here and (far < APART_S or began):
                fits.append((x["outcome"] != "ok", far > CLOSE_S, not here, (x["tokens_in"], x["tokens_out"]) != tokens, far, x["id"], x["ts"]))
        best = min(fits, default=None)
        return (*best[-2:], best[0]) if best else None

    def _goes_on(self, ledger_id: Any, request_id: Any, model: Any) -> bool:
        """Did this request ask the same model again after that failed try?"""
        return bool(request_id and self._read(
            "SELECT 1 AS x FROM usage_events WHERE id > ? AND request_id=? AND model=? AND status IN ('settled','reserved') "
            "LIMIT 1", (ledger_id, request_id, model)))

    def _sample(self, c, r: dict) -> None:
        ts = _epoch(r["ts"])
        if ts is None or c.execute("SELECT 1 FROM calls WHERE sample_id=? AND sample_ts=?",
                                   (r["id"], r["ts"])).fetchone():
            return
        names = self._names(r)
        label = str(r["run_label"] or "")
        figures = {
            "mode": code(r["mode"]), "conversation": self.clean(r["conversation"]), "finish": code(r["finish_reason"]),
            "bench": int(bool(_BENCH.match(label))), "tokens_in": _n(r["prompt_tokens"]),
            "tokens_cached": _n(r["cached_tokens"]), "tokens_cache_new": _n(r["cache_write_tokens"]),
            "tokens_out": _n(r["completion_tokens"]), "tokens_think": _n(r["reasoning_tokens"]),
            "wait_ms": r["ttft_ms"], "queue_ms": r["queue_ms"], "prefill_ms": r["prefill_ms"],
            "decode_ms": r["decode_ms"], "wall_ms": r["wall_ms"], "sample_id": r["id"], "sample_ts": r["ts"]}
        start = ts - float(r["wall_ms"] or 0) / 1000.0
        row = self._same(c, "sample_id", names, start, ts, (figures["tokens_in"], figures["tokens_out"]))
        if row and row[2] and self._goes_on(c.execute("SELECT ledger_id FROM calls WHERE id=?", row[:1]).fetchone()[0],
                                            r["request_id"], r["model"]):
            row = None                                   # the figures are those of the try that is not here yet
        if not row:
            return self._add(c, {"ts": ts, **names, **figures, "outcome": "ok", "started": start,
                                 "person": self._by(r["client_id"])})
        c.execute(f"UPDATE calls SET {','.join(k + '=?' for k in figures)} WHERE id=?", (*figures.values(), row[0]))
        self._touch(c, row[1])

    def _ledger(self) -> int:
        """The ledger: first the calls that were still running the last time, then the new ones."""
        with self._lock:
            ids = [r[0] for r in self._open().execute("SELECT ledger_id FROM running ORDER BY ledger_id")]
        for i in range(0, len(ids), STEP):
            self._go()
            part = ids[i:i + STEP]
            rows = {r["id"]: r for r in self._read(
                f"SELECT {_LEDGER} FROM usage_events WHERE id IN ({','.join('?' * len(part))})", tuple(part))}

            def work(c, part=part, rows=rows):
                for lid in part:
                    r = rows.get(lid)
                    if r is None or r["status"] != "reserved":
                        c.execute("DELETE FROM running WHERE ledger_id=?", (lid,))
                        if r is not None:
                            self._ledger_row(c, r)
            self._tx(work)
        return self._steps("usage_events", _LEDGER, self._ledger_row)

    def _ledger_row(self, c, r: dict) -> None:
        if r["status"] == "reserved":
            c.execute("INSERT OR IGNORE INTO running (ledger_id, ts) VALUES (?,?)", (r["id"], r["ts"]))
            return
        outcome = _OUTCOME.get(r["status"])
        if outcome is None or r["ts"] is None:           # ('observed': the call itself has its own row)
            return
        names, rule = self._names(r), code(r["rule"])
        if c.execute("SELECT 1 FROM calls WHERE ledger_id=? AND ledger_ts=?", (r["id"], r["ts"])).fetchone():
            return
        ts = float(r["settled_ts"] or r["ts"])
        said = {"started": r["ts"], "session": self._id(r["session_id"]), "purpose": code(r["purpose"]),
                "person": self._person(r["user"] or "") or self._by(r["client_id"]), "paid": int(bool(r["paid"])), "outcome": outcome,
                "rule": rule, "ledger_id": r["id"], "ledger_ts": r["ts"]}
        owner = _OWNER.match(str(r["session_id"] or "")) if not names["project"] else None
        if owner:                                        # the watching Owner's own calls
            names["project"] = said["project"] = self.clean(owner.group(1))
        row = outcome in ("ok", "error") and self._same(
            c, "ledger_id", names, r["ts"], ts, (_n(r["input_tokens"]), _n(r["output_tokens"])))
        if row and outcome == "error" and self._goes_on(r["id"], r["request_id"], r["model"]):
            row = None                                   # another connection answered: the figures are that one's
        if not row:
            return self._add(c, {"ts": ts, **names, **said, "bench": 0, "tokens_in": _n(r["input_tokens"]),
                                 "tokens_out": _n(r["output_tokens"])})
        said["conn"] = names["conn"]                     # (the ledger knows which one it was)
        c.execute(f"UPDATE calls SET {','.join(k + '=?' for k in said)} WHERE id=?", (*said.values(), row[0]))
        self._touch(c, row[1])

    def _requests(self) -> int:
        """Once: the request records from before both tables. They know a request's models and tokens, no more."""
        with self._lock:
            c = self._open()
            if self._get(c, "old_done"):
                return 0
            until, pos = float(self._get(c, "old_until") or 0), int(self._get(c, "pos:old") or 0)
        n = 0
        while True:
            self._go()
            rows = self._read("SELECT id, ts, persona, mode, models_used, status, request_id, client_id, project_id, "
                              "work_task_id, run_id, role FROM request_log WHERE id > ? ORDER BY id LIMIT ?", (pos, STEP))

            def work(c, rows=rows):
                got = 0
                for r in rows:
                    ts = _epoch(r["ts"])
                    if ts is None or ts >= until:
                        continue
                    try:
                        used = json.loads(r["models_used"] or "[]")
                    except ValueError:
                        continue
                    for i, m in enumerate(used if isinstance(used, list) else []):
                        if not isinstance(m, dict) or not m.get("model") or i > 99:
                            continue
                        key = r["id"] * 100 + i
                        if c.execute("SELECT 1 FROM calls WHERE old_id=?", (key,)).fetchone():
                            continue
                        self._add(c, {"ts": ts, **self._names({**r, "backend": m.get("backend"), "model": m["model"]}),
                                      "mode": code(r["mode"]), "bench": 0, "person": "",
                                      "outcome": "error" if r["status"] == "error" else "ok",
                                      "tokens_in": _n(m.get("prompt_tokens")),
                                      "tokens_cached": _n(m.get("cached_tokens")),
                                      "tokens_out": _n(m.get("completion_tokens")), "old_id": key})
                        got += 1
                if rows:
                    self._put(c, "pos:old", rows[-1]["id"])
                if len(rows) < STEP or (_epoch(rows[-1]["ts"]) or 0) >= until:
                    self._put(c, "old_done", 1)
                    return got, True
                return got, False
            got, done = self._tx(work)
            n += got
            if done:
                return n
            pos = rows[-1]["id"]
            self._room()
            time.sleep(PAUSE_S)

    def _has(self, table: str) -> set:
        return {r["name"] for r in self._read(f"PRAGMA table_info({table})")}

    def _usage(self) -> int:
        from .usage_stop import account_provider
        cols = self._has("ug_weekly")
        if not cols:
            return 0
        five = "five, five_resets_at" if "five" in cols else "NULL AS five, NULL AS five_resets_at"

        def each(c, r):
            c.execute("INSERT OR REPLACE INTO usage (account, ts, provider, week_pct, week_resets, five_pct, five_resets) "
                      "VALUES (?,?,?,?,?,?,?)", (self.clean(r["account"]), r["ts"], code(account_provider(r["account"])),
                                                 r["used"], r["resets_at"], r["five"], r["five_resets_at"]))
        return self._steps("ug_weekly", f"account, ts, used, resets_at, {five}", each)

    def _mark(self, c, ts: Any, kind: str, source: Any, **more) -> int:
        ts = _epoch(ts)
        if ts is None:
            return 0
        row = {"ts": ts, "kind": kind, "source": self.clean(source), **more}
        return c.execute(f"INSERT OR IGNORE INTO marks ({','.join(row)}) VALUES ({','.join('?' * len(row))})",
                         tuple(row.values())).rowcount

    def _marks(self) -> int:
        n = 0
        if self.version:
            def version(c):
                r = c.execute("SELECT what FROM marks WHERE kind='version' ORDER BY ts DESC, id DESC LIMIT 1").fetchone()
                if r is None or r[0] != self.version:
                    return self._mark(c, self.started, "version", self.version, before=r[0] if r else "",
                                      what=self.clean(self.version))
                return 0
            n += self._tx(version)
        if self._has("config_versions"):
            def config(c, r):
                try:
                    parts = json.loads(r["sections"] or "[]")
                except ValueError:
                    parts = []
                what = ", ".join(p for p in map(code, parts if isinstance(parts, list) else []) if p)
                self._mark(c, r["ts"], "config", r["id"], what=what[:300])
            n += self._steps("config_versions", "id, ts, sections", config)
        if self._has("ug_past"):
            n += self._stops()
        if self._has("cc_transitions"):
            def moved(c, r):
                self._mark(c, r["ts"], "sprint", f"{r['project_id']}/{r['task_id']}/{r['src_id']}",
                           project=self.clean(r["project_id"]), sprint=self.clean(r["task_id"]), before=code(r["from_state"]),
                           what=code(r["to_state"]))
            n += self._steps("cc_transitions", "project_id, task_id, src_id, ts, from_state, to_state", moved)
        return n

    def _stops(self) -> int:
        """Usage stops: the ones that are on and the last ones that are over, from their own records."""
        from .usage_stop import PROVIDERS
        rows = []
        for r in self._read("SELECT key, value FROM ug_state WHERE key IN (%s)" % ",".join("?" * len(PROVIDERS)),
                            tuple(f"stop:{p}" for p in PROVIDERS)):
            v = json.loads(r["value"] or "{}") or {}
            by = v.get("by")
            rows += [{"provider": r["key"].partition(":")[2], **x} for x in
                     (by.values() if isinstance(by, dict) and by else [v]) if isinstance(x, dict)]
        rows += [json.loads(r["stop"] or "{}") or {} for r in self._read("SELECT stop FROM ug_past")]

        def work(c):
            n = 0
            for s in rows:
                p, a = code(s.get("provider")), self.clean(s.get("account"))
                src, more = f"{p}:{s.get('id')}", {"provider": p, "account": a}
                n += self._mark(c, s.get("since"), "stop", src, what=code(s.get("kind")), **more)
                if s.get("ended"):
                    n += self._mark(c, s["ended"], "go_on", src, what=code(s.get("how")), **more)
            return n
        return self._tx(work)

    def _days(self) -> int:
        """Work the days out again that got something new."""
        with self._lock:
            days = [r[0] for r in self._open().execute("SELECT day FROM stale ORDER BY day")]
        group = ",".join(_GROUP)
        for day in days:
            self._go()
            a, b = day_start(day), day_start(day, 1)

            def work(c, day=day, a=a, b=b):
                if a >= self.keep_from:                  # (an older day's calls are gone: its sums stay)
                    c.execute("DELETE FROM days WHERE day=?", (day,))
                    c.execute(
                        f"INSERT INTO days (day,{group},calls,errors,refused,{','.join(_SUMS)},wait_ms,wait_n) "
                        f"SELECT ?,{group},SUM(outcome IN ('ok','error')),SUM(outcome='error'),SUM(outcome='refused'),"
                        f"{','.join(f'SUM(COALESCE({s},0))' for s in _SUMS)},SUM(COALESCE(wait_ms,0)),COUNT(wait_ms) "
                        f"FROM calls WHERE ts >= ? AND ts < ? GROUP BY {group}", (day, a, b))
                c.execute("DELETE FROM stale WHERE day=?", (day,))
            self._tx(work)
            time.sleep(PAUSE_S)
        return len(days)

    def _trim(self, now: float) -> None:
        """keep_days: single calls older than that go; the sums per day stay for good."""
        if not self.keep_from or 0 <= now - self._trimmed < TRIM_EVERY_S:
            return
        self._tx(lambda c: self._put(c, "gone", self.keep_from))
        while self._tx(lambda c: c.execute("DELETE FROM calls WHERE id IN (SELECT id FROM calls WHERE ts < ? LIMIT ?)",
                                           (self.keep_from, STEP * 4)).rowcount):
            self._go()
            time.sleep(PAUSE_S)
        with self._lock:
            self._open().execute("PRAGMA incremental_vacuum(20000)").fetchall()
        self._trimmed = now


async def loop(svc) -> None:
    """Every few minutes, beside everything else. The alert is looked at also while a copy hangs."""
    import asyncio
    await asyncio.sleep(FIRST_S)
    job = None
    try:
        while True:
            if job is None or job.done():
                job = asyncio.create_task(asyncio.to_thread(svc.history.copy))
            await asyncio.wait({job}, timeout=EVERY_S)
            try:
                await asyncio.to_thread(svc.history.check, svc)
            except Exception:                                    # noqa: BLE001
                log.exception("the history file's alert was not checked")
            await asyncio.sleep(EVERY_S)
    finally:
        if job is not None:
            job.cancel()
