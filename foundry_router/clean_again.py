"""What is written while not every secret is known is cleaned once more when all are (v0.181.430).

While the secret store is locked, or the list of secrets cannot be read, what the router keeps is
cleaned with the patterns and the secrets it does know. Such a row gets a mark: a captured call in
the capture store (capture.py, `clean_again` there), a control-center record or a tool call's
arguments and errors in the router's database (`clean_again` here, set by triggers of this connection, so that
no way of writing them is forgotten). A mark stays until the row was cleaned with the full list.

Right after the unlock a worker thread does that, in small steps that give way to live calls. Until
the last one is done the archive, retention, a dataset and the downloads wait or end before the
first marked row. A version that does not know the marks leaves them alone
and starts.

No mark alone does not say that a row is clean. The number of the rules (redact.RULES) is kept with
what was cleaned by them; what is found without it, because another version of the router wrote it or the
number was raised, waits like the marked rows and is cleaned once by the same thread, from the oldest on:
`Older` here, CaptureStore.older_step for the captured calls. At the start that costs a few looks,
whatever the size of the databases. Rows that are sent to a model as they stand are in neither
(LEFT, and the columns of CALLS)."""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Optional

from foundry_training.redact import RULES, Blank, ListChanged, Redactor, SecretsUnknown, is_json, reason, still

log = logging.getLogger(__name__)

TABLE = "clean_again"
# tables of the router that hold texts of a call: (the columns, which rows)
CALLS = {"tool_call_log": (("arguments", "error"), "(NEW.arguments IS NOT NULL OR NEW.error<>'')"),
         # its `error` and `result_text` are what the model reads: they stay, their copies are cleaned
         "media_jobs": (("params",), "NEW.op IN ('tool','tool_job')"),
         "interventions": (("next_action",), "NEW.next_action IS NOT NULL"),
         "request_log": (("error", "tool_calls"), "(NEW.error<>'' OR NEW.tool_calls LIKE '%\"error\"%')")}
# not what somebody wrote: settings, sign-ins, numbers of rows, what a batch counted. And what goes to
# a session as it was typed: an order or an answer, and the draft of one
LEFT = {"cc_settings", "cc_op_sessions", "cc_feed", "cc_batches", "cc_actions", "cc_drafts"}
STEP = 0.05                # seconds of work at once
KV = "clean_rules"         # what Older knows, in the router's kv table
WAITS = "the archive's copies, the next dataset, the downloads of these tables and the router's own clean-ups"
SESSIONS = "the sending of Claude Code sessions"       # waits for the store only (training_mirror.held)
SINCE = "clean_again_since"    # kv: since when something waits, and since when the cleaning does not get on
ALERT = "training:clean_waits"
DAY = 86400.0              # after that the one alert goes out
AGAIN = 3600.0             # a row that could not be cleaned is tried again so often
STILL = 60.0               # marking goes on this long after the list was complete again: a list read
                           # before the unlock is used for some seconds more


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def tables(db) -> dict:
    """{table: (its key's columns, its text columns)} of the rows that can get a mark."""
    out = {}
    for r in db.query("SELECT name FROM sqlite_master WHERE type='table' AND (name LIKE 'cc\\_%' ESCAPE '\\' "
                      f"OR name IN ({','.join('?' * len(CALLS))})) ORDER BY name", tuple(CALLS)):
        t = r["name"]
        if t in LEFT:
            continue
        cols = db.query(f"PRAGMA table_info({_q(t)})")
        key = [c["name"] for c in sorted(cols, key=lambda c: c["pk"]) if c["pk"]]
        text = [c["name"] for c in cols if not c["pk"] and "TEXT" in str(c["type"]).upper()
                and (t not in CALLS or c["name"] in CALLS[t][0])]
        if key and text:
            out[t] = (key, text)
    return out


MAKE = (f"CREATE TABLE IF NOT EXISTS {TABLE} (tbl TEXT, k TEXT, n INTEGER, ts REAL, PRIMARY KEY (tbl, k)) "
        "WITHOUT ROWID")


def insert_marked(db, sql: str, args: tuple, table: str) -> tuple:
    """Write one row with its mark, in one transaction: (its number, the mark's key)."""
    with db._lock, db._commit():
        c = db._conn
        c.execute(MAKE)
        n = c.execute(sql, args).lastrowid
        k = json.dumps([n])
        c.execute(f"INSERT OR IGNORE INTO {TABLE} (tbl, k, n, ts) VALUES (?,?,1,?)", (table, k, time.time()))
    return n, k


def mark_from_now(db) -> None:
    """Every row of these tables written from now on over this connection gets a mark. Call it
    before such a write, never inside a transaction."""
    if getattr(db, "marks_rows", False):
        return
    db.execute(MAKE)
    for t, (key, text) in tables(db).items():
        k = "json_array(" + ", ".join(f"NEW.{_q(c)}" for c in key) + ")"
        # `n` says whether the row was written again while it was being cleaned
        do = (f"BEGIN UPDATE {TABLE} SET n=n+1 WHERE tbl='{t}' AND k={k}; "
              f"INSERT INTO {TABLE} (tbl, k, n, ts) SELECT '{t}', {k}, 1, CAST(strftime('%s','now') AS REAL) WHERE NOT EXISTS "
              f"(SELECT 1 FROM {TABLE} WHERE tbl='{t}' AND k={k}); END")
        new, only = (f"WHEN {CALLS[t][1]} ", f" AND {CALLS[t][1]}") if t in CALLS else ("", "")
        other = " OR ".join(f"OLD.{_q(c)} IS NOT NEW.{_q(c)}" for c in text)
        db.execute(f"CREATE TEMP TRIGGER IF NOT EXISTS {_q('again_i_' + t)} AFTER INSERT ON main.{_q(t)} {new}{do}")
        db.execute(f"CREATE TEMP TRIGGER IF NOT EXISTS {_q('again_u_' + t)} AFTER UPDATE ON main.{_q(t)} "
                   f"WHEN ({other}){only} {do}")
    db.marks_rows = True


class Older:
    """The rows of the router's database that were written without the number of the rules: how far
    the walk through each table is. `{"rules", "top": the newest event when the router was last seen
    running, "left": {table: {"at": the key it is at, "n": rows left}}}` in the kv table."""

    START = "foundry-router started"       # every version of the router writes this event once it runs

    def __init__(self, db):
        self.db, self.ran, self._beat, self.failed = db, False, 0.0, {}
        was = self._read(db.kv_get(KV))
        now = self._top()
        same = was.get("rules") == RULES
        # a start that is newer than the last sign of a router with these rules: another one ran
        self.ran = same and (now < was.get("top", 0) or bool(db.query(
            "SELECT 1 FROM event_log WHERE id > ? AND source='main' AND message=? LIMIT 1", (was.get("top", 0), self.START))))
        self.left = was.get("left") or {}
        if not same or self.ran:
            self.left = {}
            for t, (key, _) in tables(db).items():
                top = db.query(f"SELECT MAX(rowid) AS n FROM {_q(t)}")[0]["n"]
                if top:
                    self.left[t] = {"at": None, "n": top, "counted": False}
        self.top = max(now, was.get("top", 0)) if same and not self.ran else now
        self._keep()

    @staticmethod
    def _read(v) -> dict:
        """What was kept; nothing when it is damaged: then everything is cleaned once more."""
        try:
            w = json.loads(v or "{}")
            left = w.get("left") or {}
            if all(type(w.get(k, 0)) is int for k in ("rules", "top")) and all(
                    type(x["n"]) is int and (x["at"] is None or type(x["at"]) is list) for x in left.values()):
                return w
        except (ValueError, TypeError, AttributeError, KeyError, RecursionError):
            pass
        log.warning("how far the rows were cleaned once more cannot be read: it begins again")
        return {}

    def _top(self) -> int:
        return int((self.db.query("SELECT MAX(id) AS n FROM event_log")[0]["n"]) or 0)

    def _keep(self, c=None) -> None:
        v = json.dumps({"rules": RULES, "top": self.top, "left": self.left})
        if c is None:
            self.db.kv_set(KV, v)
        else:
            c.execute("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (KV, v))

    def beat(self, every: float = 60.0) -> None:
        """This router runs: its own start and what it wrote are behind it."""
        now = time.monotonic()
        if now - self._beat >= every or not self._beat:
            self._beat, top = now, self._top()
            if top != self.top:
                self.top = top
                self._keep()

    def waiting(self) -> dict:
        return {t: max(1, x["n"]) for t, x in list(self.left.items())}

    def step(self, blank, seconds: float) -> int:
        """Clean the next rows for about `seconds`; how many were looked at, 0 when none is left."""
        db, know = self.db, tables(self.db)
        for t in [t for t in self.left if t not in know]:
            del self.left[t]
        if not self.left:
            return 0
        t, t0 = next(iter(self.left)), time.monotonic()
        x, (key, text) = self.left[t], know[t]
        cols, by = ", ".join(map(_q, key)), ", ".join(map(_q, key))
        # the rows that could get a mark: the others are in use, such as the order of a picture
        only = CALLS[t][1].replace("NEW.", "") if t in CALLS else "1"
        if not x.get("counted"):
            x.update(n=db.ro_query(f"SELECT COUNT(*) AS n FROM {_q(t)} WHERE {only}")[0]["n"], counted=True)
        # by the key, which a shrink of the file does not change
        past = f"AND ({cols}) > ({','.join('?' * len(key))}) " if x["at"] is not None else ""
        rows = db.ro_query(f"SELECT {cols}, {', '.join(map(_q, text))} FROM {_q(t)} WHERE {only} {past}ORDER BY {by} LIMIT "
                           f"{500 if t in CALLS else 50}", tuple(x["at"] or ()))
        new, left, n = [], [], 0
        for r in rows:
            n += 1
            at = [r[a] for a in key]
            try:
                found = [(c, *blank(r[c])) for c in text if isinstance(r[c], str) and r[c]]
                new += [(c, clean, at, r[c]) for c, clean, k in found if k]
            except Exception as e:                               # noqa: BLE001
                left.append(json.dumps(at, separators=(",", ":"), ensure_ascii=False))
                self.failed[t, left[-1]] = reason(e)
            if time.monotonic() - t0 >= seconds:
                break
        # one transaction: what was cleaned, and how far the walk is. A row that was written again
        # meanwhile was cleaned then, or has a mark
        with db._lock, db._commit():
            c = db._conn
            blank.check()
            if left:                               # it stays as it is, and gets a mark of its own
                c.execute(MAKE)
                c.executemany(f"INSERT OR IGNORE INTO {TABLE} (tbl, k, n, ts) VALUES (?,?,1,?)", [(t, k, time.time()) for k in left])
            for col, clean, at, old in new:
                c.execute(f"UPDATE {_q(t)} SET {_q(col)}=? WHERE {' AND '.join(f'{_q(a)} IS ?' for a in key)} AND {_q(col)}=?",
                          (clean, *at, old))
            if n:
                x.update(at=[rows[n - 1][a] for a in key], n=max(0, x["n"] - n))
            else:
                del self.left[t]
            self._keep(c)
        return n or 1


def _mark_no_more(db) -> None:
    for t in tables(db):
        db.execute(f"DROP TRIGGER IF EXISTS temp.{_q('again_i_' + t)}")
        db.execute(f"DROP TRIGGER IF EXISTS temp.{_q('again_u_' + t)}")
    db.marks_rows = False


def _marked(db) -> dict:
    """{table: marked rows}"""
    if not db.query("SELECT 1 AS x FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)):
        return {}
    return {r["tbl"]: r["n"] for r in db.query(f"SELECT tbl, COUNT(*) AS n FROM {TABLE} GROUP BY tbl")}


def _store(svc):
    """The capture store when there is one, opened if nobody has yet: it may hold marks of an
    earlier run."""
    cap = getattr(svc, "capture", None)
    store = getattr(cap, "_store", None)
    if store is None and getattr(cap, "data_dir", None) is not None and hasattr(cap, "cfg"):
        path = getattr(cap.cfg, "store_path", "") or Path(cap.data_dir) / "training" / "capture.sqlite"
        store = cap.store if Path(path).exists() else None
    return store if hasattr(store, "again_waiting") else None


def waiting(svc) -> dict:
    """{"calls", "texts", "records", "tools", "n", "tables"}: what is still to be cleaned once more.
    `texts`: stored texts of the calls, -1 while they are not counted yet."""
    db, store = getattr(svc, "db", None), _store(svc)
    rows = _marked(db) if hasattr(db, "query") else {}
    older = getattr(getattr(svc, "clean_again", None), "older", None)
    for t, n in (older.waiting() if older is not None else {}).items():
        rows[t] = rows.get(t, 0) + n
    calls, texts = store.again_waiting() if store is not None else (0, 0)
    tools = sum(rows.get(t, 0) for t in CALLS)
    return {"calls": calls, "texts": texts, "tools": tools, "records": sum(rows.values()) - tools,
            "n": calls + sum(rows.values()) + abs(texts), "tables": rows}


def _count(w: dict) -> str:
    said = [f"{n:,} {one if n == 1 else many}" for n, one, many in (
        (w["calls"], "captured call", "captured calls"),
        (max(0, w["texts"]), "stored text of them", "stored texts of them"),
        (w["records"], "control-center record", "control-center records"),
        (w["tools"], "row of the log", "rows of the logs")) if n]
    return " and ".join([", ".join(said[:-1]), said[-1]] if len(said) > 1 else said or ["Stored texts"] * (w["n"] > 0))


def why(svc) -> str:
    """Why nothing of it goes to the archive, a dataset or a download now; "" when all is clean."""
    w = waiting(svc)
    return f"{_count(w)} {'is' if w['n'] == 1 else 'are'} cleaned once more first, with the full list " \
           "of secrets" if w["n"] else ""


def line(svc) -> str:
    """The one line of the page: what waits for the unlock, and how many."""
    from .training_vault import known_secrets
    w, locked = waiting(svc), ""
    try:
        known_secrets(svc)
    except SecretsUnknown as e:
        locked = str(e)
    if not w["n"] and not locked:
        return ""
    what = f"{_count(w) or 'Nothing'} {'is' if w['n'] < 2 else 'are'}"
    me = getattr(svc, "clean_again", None)
    since = f" since {_when(me.since['ts'])}" if me is not None and me.since else ""
    if locked:
        return f"{locked[0].upper()}{locked[1:]}. {WAITS[0].upper()}{WAITS[1:]}{_sent(svc)} wait{since}. " \
               f"{what} waiting to be cleaned once more, as soon as every secret can be read."
    out = f"{what} cleaned once more now, with the full list of secrets. Until that is done {WAITS} wait{since}."
    stuck = me.stuck() if me is not None else ""
    return f"{out} {stuck}" if stuck else out


def _sent(svc) -> str:
    """Claude Code's sessions wait too, where a PC sends them."""
    from .training_mirror import used
    return f", and {SESSIONS}," if used(svc) else ""


def _when(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


# ---- cleaning them

def _row_step(db, blank, seconds: float, failed: Optional[dict] = None) -> int:
    """Clean marked rows of the router's database for about `seconds`; how many marks went. What could
    not be cleaned goes into `failed` and keeps its mark."""
    t0, n, know, failed = time.monotonic(), 0, tables(db), {} if failed is None else failed
    for m in db.query(f"SELECT tbl, k, n FROM {TABLE} ORDER BY ts, tbl, k LIMIT ?", (200 + len(failed),)):
        if (m["tbl"], m["k"]) in failed:
            continue
        key, text = know.get(m["tbl"], ([], []))
        at, where = json.loads(m["k"]), " AND ".join(f"{_q(c)} IS ?" for c in key)
        row = db.query_one(f"SELECT {', '.join(map(_q, text))} FROM {_q(m['tbl'])} WHERE {where}", at) if key else None
        new = {}
        try:
            for c, v in (row or {}).items():
                if isinstance(v, str):
                    clean, k = blank(v)
                    if m["tbl"] == "tool_call_log":      # a long one is written before it was cleaned at all
                        clean = still(is_json(v), Redactor(blank.known, redact_emails=False).obj(clean)[0])
                    if k or clean != v:
                        new[c] = clean
        except Exception as e:                                   # noqa: BLE001
            failed[m["tbl"], m["k"]] = reason(e)
            continue
        # one transaction: the row as it was with its mark, or the clean one without
        with db._lock, db._commit():
            c = db._conn
            blank.check()
            now = c.execute(f"SELECT n FROM {TABLE} WHERE tbl=? AND k=?", (m["tbl"], m["k"])).fetchone()
            if now is not None and now[0] == m["n"]:      # else it was written again meanwhile
                if new:
                    c.execute(f"UPDATE {_q(m['tbl'])} SET {', '.join(f'{_q(x)}=?' for x in new)} WHERE {where}",
                              (*new.values(), *at))
                c.execute("DELETE FROM clean_again WHERE tbl=? AND k=?", (m["tbl"], m["k"]))
                n += 1
        if time.monotonic() - t0 >= seconds:
            break
    return n


class CleanAgain:
    """The router's one of these: `look` every few seconds from its loop."""

    def __init__(self, svc):
        self.svc, self._thread, self._stop = svc, None, threading.Event()
        self._missing = 0.0                      # when a secret was missing last
        self.error = ""                          # what stopped the cleaning last, "" when it went through
        self.since = self._kept()
        self._tried = time.monotonic()
        self.older = Older(svc.db)
        store = _store(svc) if self.older.ran else None
        if store is not None:
            store.texts_wait()

    def _kept(self) -> dict:
        """{"ts": since when something waits, "stuck": since when the cleaning does not get on}"""
        try:
            v = json.loads(self.svc.db.kv_get(SINCE) or "{}")
            return {k: float(x) for k, x in v.items()} if v.get("ts") else {}
        except (ValueError, TypeError, AttributeError):
            return {}

    def failed(self) -> dict:
        """{(what, its number): why} of what could not be cleaned."""
        return {**getattr(_store(self.svc), "failed", {}), **self.older.failed}

    def stuck(self) -> str:
        """Why the cleaning does not get on, and since when; "" when it does."""
        bad, said = self.failed(), []
        if self.error:
            said.append(f"it stopped with: {self.error}")
        if bad:
            first = "; ".join(f"{t} {k[:60]}: {why[:120]}" for (t, k), why in [((a, str(b)), c) for (a, b), c in bad.items()][:3])
            said.append(f"{len(bad):,} could not be cleaned and stay as they are ({first})")
        if not said:
            return ""
        return f"The cleaning does not get on since {_when(self.since.get('stuck') or time.time())}: {', and '.join(said)}. " \
               "It is tried again by itself."

    def _no_list(self) -> bool:
        """Whether it is the list of secrets that is waited for, not the cleaning itself."""
        from .training_vault import known_secrets
        try:
            known_secrets(self.svc)
            return False
        except SecretsUnknown:
            return True

    def _watch(self) -> None:
        """Keeps since when something waits, over a restart too, and tells once when that is a day."""
        from . import training_alerts
        from .training_vault import waits
        now, was, reason = time.time(), self.since, waits(self.svc)
        new = {"ts": min(now, was.get("ts", now))} if reason else {}
        going = self._thread is not None and self._thread.is_alive() and "stuck" in was      # another try
        if new and (self.error or self.failed() or going):
            new["stuck"] = was.get("stuck", now)
        if new != was:
            self.since = new
            self.svc.db.kv_set(SINCE, json.dumps(new))
            if not new:
                training_alerts.resolve(self.svc, ALERT, "every secret is known and nothing waits")
        if new and now - new["ts"] >= DAY:         # an alert that is open is not raised again
            sent = _sent(self.svc) if self._no_list() else ""
            locked = " Unlock the secret store under Access, Secrets; the rest goes on by itself." if "locked" in reason else ""
            training_alerts.raise_(self.svc, ALERT, "high", "Training data waits for more than a day", (
                f"{WAITS[0].upper()}{WAITS[1:]}{sent} wait since {_when(new['ts'])}: {reason}.{locked} {self.stuck()}".rstrip() +
                " Nothing is deleted meanwhile, so the router's disk fills."))

    def look(self) -> None:
        """Marks rows while a secret is missing; else starts the cleaning when something waits."""
        try:
            self._look()
        finally:
            self._watch()

    def _look(self) -> None:
        from .training_vault import known_secrets
        now = time.monotonic()
        self.older.beat()
        try:
            known_secrets(self.svc)
        except SecretsUnknown:
            self._missing = now
            mark_from_now(self.svc.db)
            return
        if getattr(self.svc.db, "marks_rows", False) and now - self._missing > STILL:
            _mark_no_more(self.svc.db)
        store = _store(self.svc)
        if not (self._thread and self._thread.is_alive()) and (
                self.older.left or _marked(self.svc.db) or store is not None and store.again_left()):
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="foundry-clean-again", daemon=True)
            self._thread.start()

    def _pause(self, took: float) -> None:
        live = bool(getattr(getattr(self.svc, "ledger", None), "_active", None))
        self._stop.wait(max(0.25, took * 8) if live else max(0.01, took))

    def _blank(self, had):
        """What takes the secrets out, with the list as it is now: read again before every step, for
        the store can be locked and unlocked, and a secret be set, while this runs. SecretsUnknown
        when one is missing: then no step is made and no mark goes. A step asks again when it ends
        (Blank.check), and stores nothing when the list is not the one it began with."""
        from .training_vault import known_secrets
        return had if had is not None and had.valid() and time.monotonic() - had.read < STILL \
            else Blank(known_secrets(self.svc))

    def _run(self) -> None:
        from . import storage
        db, store, blank = self.svc.db, _store(self.svc), None
        steps = [lambda: _row_step(db, blank, STEP, self.older.failed) if _marked(db) else 0,
                 lambda: self.older.step(blank, STEP)]
        if store is not None:
            steps += [lambda: store.clean_step(blank, STEP) if store.again_marked() else 0,
                      lambda: store.older_step(blank, STEP)]
        if time.monotonic() - self._tried > AGAIN:      # what could not be cleaned has another try
            self._tried = time.monotonic()
            self.older.failed.clear()
            getattr(store, "failed", {}).clear()
        try:
            done = 1
            while done and not self._stop.is_set():
                done = 0
                for step in steps:
                    if storage.running() or self._stop.is_set():      # the next look goes on with it
                        return
                    blank, t0 = self._blank(blank), time.monotonic()
                    try:
                        n = step()
                    except ListChanged:
                        n = 1                    # again, with the new list
                    done += max(0, n)
                    if n:
                        self._pause(time.monotonic() - t0)
            self.error = ""
        except SecretsUnknown:
            return                               # the next look after the unlock goes on with it
        except Exception as e:                   # noqa: BLE001  the marks are still there: again at the next look
            self.error = reason(e)[:200]
            log.warning("cleaning once more stopped: %s", self.error)

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
        try:
            self.older.beat(0)
        except sqlite3.Error:                    # the next start cleans more than it has to
            log.warning("the sign of this run was not written", exc_info=True)
