"""Opt-in inference capture for training data (config `training_capture`).

Off by default. When on, Foundry records, for the requests it may capture:

  received      the chat request as the client sent it (OpenAI or Ollama
                dialect): messages in order with roles, system/developer
                text, tool definitions, tool calls / tool results, sampling
                and generation settings. Credentials and auth headers are never
                part of it.
  backend_call  one record per model call attempt the pool made for that
                request: the EFFECTIVE request in Foundry's normalized form
                (model, messages after Foundry's own processing, tools,
                options, max tokens, think, format), the actual backend and
                model, the requested persona, and the outcome: text, tool calls
                (ids, names, arguments), finish reason, usage, timing, error or
                cancellation, and for streams whether the answer was
                reconstructed completely.

Capture boundary (recorded on every row): what Foundry received and what it
handed to the backend adapter. Foundry cannot see an upstream provider's
hidden system prompt or internal processing, nor the backend adapter's
wire-format translation (e.g. OpenAI -> Anthropic Messages).
Reasoning text is stored in its own field and marked as such; training
exports leave it out by default.

Every row carries a `purpose`: agent_turn (a client's turn through the pool, the
default), brain_route (the brain's own routing / assist / background calls),
frontier_assist (a frontier helper call inside a client turn), research
(Research's extraction call), agent_external (an external agent's task: Hermes
as a backend or as a tool), media (an image job, metadata only) and
operator_chat (the Automation chat, captured only with `operator_chat: true`).
`purposes` / `exclude_purposes` (globs) switch purposes on and off. Inline
images in a request are replaced by a `capture-media:sha256:<hex>:<mime>:<bytes>`
reference and their bytes written once to <store dir>/capture-media/, so a
screenshot never pushes a record past `max_body_bytes`.

Which requests: `projects` (empty = every project a coordinator bound) minus
`exclude_projects`; unbound traffic only with `include_unbound` or when its
persona is listed in `personas`. Per call, `backends` / `exclude_backends` and
`personas` / `exclude_personas` (globs, empty include = all) decide whether
that backend call is recorded (begin_call). Records are
redacted (foundry_training.redact plus every secret Foundry knows) BEFORE they
are written, to a separate SQLite file (default <data>/training/capture.sqlite,
directory 0700, file 0600), pruned after `retention_days`.

The training pipeline reads them through GET /v1/foundry/capture/records
(orchestration scope), ordered by id, so ingestion is incremental and
idempotent.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import contextvars
import fnmatch
import hashlib
import json
import logging
import os
import queue
import re
import sqlite3
import threading
import time
import uuid
import zlib
from pathlib import Path
from typing import Any, Optional

from foundry_training.adapters.foundry import BEFORE_UNCLEAN
from foundry_training.redact import ListChanged, reason

from . import turns

log = logging.getLogger(__name__)

BOUNDARY = ("foundry: request as received from the client, and the request Foundry handed "
            "to its backend adapter; not the provider's hidden prompt or the adapter's "
            "wire translation")
SCHEMA = """
CREATE TABLE IF NOT EXISTS capture_records (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  record_uid TEXT UNIQUE,
  ts REAL,
  kind TEXT,                 -- received | backend_call | agent_run | media_job
  request_id TEXT,
  attempt INTEGER,
  client_id TEXT, session_id TEXT, parent_task_id TEXT,
  project_id TEXT, work_task_id TEXT, run_id TEXT, role TEXT,
  persona TEXT, backend TEXT, model TEXT,
  stream INTEGER, status TEXT, reconstruction TEXT,
  redaction TEXT,            -- JSON {status, kinds}
  boundary TEXT,
  body TEXT,                 -- JSON, redacted
  bytes INTEGER, truncated INTEGER
);
CREATE INDEX IF NOT EXISTS idx_capture_project ON capture_records(project_id, id);
CREATE INDEX IF NOT EXISTS idx_capture_ts ON capture_records(ts);
"""
# v0.181.430: whether something here is still to be cleaned once more
UNCLEAN = ("FROM (SELECT id FROM clean_again UNION ALL SELECT 1 FROM clean_again_blobs UNION ALL "
           "SELECT 1 FROM clean_rules WHERE k IN ('lo', 'texts')) LIMIT 1")
PURPOSES = ("agent_turn", "brain_route", "frontier_assist", "research", "agent_external",
            "media", "operator_chat")
DEFAULT_PURPOSE = "agent_turn"
IMAGE_MIN_CHARS = 1024           # smaller inline images stay inline
IMAGE_REF = "capture-media:sha256:"
_DATA_URL = re.compile(r"^data:(image/[a-z0-9.+-]+);base64,(.+)$", re.I | re.S)
_EXT = {"image/png": "png", "image/jpeg": "jpg", "image/jpg": "jpg", "image/webp": "webp",
        "image/gif": "gif"}

_decision: contextvars.ContextVar = contextvars.ContextVar("foundry_capture_decision",
                                                           default=None)
_received: contextvars.ContextVar = contextvars.ContextVar("foundry_capture_received",
                                                           default=False)
_attempt: contextvars.ContextVar = contextvars.ContextVar("foundry_capture_attempt", default=0)
# the request had no coordinator project (its persona may still switch it on)
_unbound: contextvars.ContextVar = contextvars.ContextVar("foundry_capture_unbound",
                                                          default=False)
# a `received` record held back until a persona-allowed backend call starts
_pending: contextvars.ContextVar = contextvars.ContextVar("foundry_capture_pending",
                                                          default=None)
# what the model calls made in this context are for (PURPOSES; "" = agent_turn)
_purpose: contextvars.ContextVar = contextvars.ContextVar("foundry_capture_purpose", default="")


@contextlib.contextmanager
def purpose(name: str):
    """Tag the capture rows of every model call made inside this block."""
    tok = _purpose.set(name)
    try:
        yield
    finally:
        _purpose.reset(tok)


def current_purpose() -> str:
    return _purpose.get() or DEFAULT_PURPOSE


def _image_ref(raw: bytes, mime: str, media_dir: Optional[Path]) -> str:
    sha = hashlib.sha256(raw).hexdigest()
    if media_dir is not None:
        try:
            media_dir.mkdir(parents=True, exist_ok=True)
            p = media_dir / f"{sha}.{_EXT.get(mime.lower(), 'bin')}"
            if not p.exists():
                tmp = p.with_suffix(p.suffix + ".tmp")
                tmp.write_bytes(raw)
                try:
                    os.chmod(tmp, 0o600)
                except OSError:
                    pass
                os.replace(tmp, p)
        except OSError as e:
            log.warning("capture media write failed: %s", e)
    return f"{IMAGE_REF}{sha}:{mime.lower()}:{len(raw)}"


def externalize_images(obj: Any, media_dir: Optional[Path]) -> tuple[Any, int]:
    """(copy of obj with inline images replaced by references, how many).
    Data URLs anywhere, and the plain base64 strings of an Ollama message's
    `images` list."""
    n = 0

    def walk(v, key=""):
        nonlocal n
        if isinstance(v, dict):
            return {k: walk(x, k) for k, x in v.items()}
        if isinstance(v, list):
            if key == "images":
                return [img(x) for x in v]
            return [walk(x) for x in v]
        if isinstance(v, str) and len(v) >= IMAGE_MIN_CHARS and v[:11].lower() == "data:image/":
            m = _DATA_URL.match(v)
            if m:
                try:
                    raw = base64.b64decode(m.group(2), validate=False)
                except (binascii.Error, ValueError):
                    return v
                n += 1
                return _image_ref(raw, m.group(1), media_dir)
        return v

    def img(x):
        nonlocal n
        if not isinstance(x, str) or len(x) < IMAGE_MIN_CHARS:
            return walk(x)
        if x[:11].lower() == "data:image/":
            return walk(x)
        try:
            raw = base64.b64decode(x, validate=True)
        except (binascii.Error, ValueError):
            return x
        n += 1
        mime = ("image/png" if raw[:8] == b"\x89PNG\r\n\x1a\n" else
                "image/jpeg" if raw[:3] == b"\xff\xd8\xff" else
                "image/webp" if raw[8:12] == b"WEBP" else
                "image/gif" if raw[:4] == b"GIF8" else "application/octet-stream")
        return _image_ref(raw, mime, media_dir)
    return walk(obj), n


def _snapshot(v: Any) -> Any:
    """The same content in containers of its own: the caller goes on adding to its lists."""
    if isinstance(v, dict):
        return {k: _snapshot(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_snapshot(x) for x in v]
    return v


def glob_match(globs, name: str) -> bool:
    n = (name or "").lower()
    return any(fnmatch.fnmatchcase(n, str(g).lower()) for g in globs or [])


class _BlobDB:
    """What foundry_training.blobs.BlobStore needs from a database, on top of the
    capture store's own connections: writes on the main one under its lock, reads
    on the read-only one."""

    def __init__(self, store: "CaptureStore"):
        self.s = store

    def q(self, sql, args=()):
        return self.s.ro_query(sql, tuple(args), flush=False)

    def many(self, sql, rows):
        with self.s._lock:
            c = self.s.conn
            c.execute("BEGIN IMMEDIATE")
            try:
                n = 0
                for r in rows:
                    new = c.execute(sql, r).rowcount
                    if new > 0 and self.s._again:        # v0.181.430: text not cleaned in full yet
                        c.execute("INSERT OR IGNORE INTO clean_again_blobs (sha) VALUES (?)", (r[0],))
                    n += new
                c.execute("COMMIT")
                return n
            except BaseException:
                c.execute("ROLLBACK")
                raise


class CaptureStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.path.parent, 0o700)
        except OSError:
            pass
        new = not self.path.exists()
        self._lock = threading.Lock()
        self._ro: Optional[sqlite3.Connection] = None
        self._ro_lock = threading.Lock()
        # v0.181.151: its own lock. Starting the writer thread took _ro_lock, which the
        # background record count holds for the whole of its query: after a restart the
        # first captured request waited for it ON THE EVENT LOOP (a 12.2 s freeze).
        self._writer_lock = threading.Lock()
        self._q: queue.Queue = queue.Queue()             # rows waiting for the writer thread
        self._writer: Optional[threading.Thread] = None
        self.conn = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        # v0.181.282: a new store gives pruned pages back in steps (storage.py)
        self.conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
        self.conn.execute("PRAGMA journal_mode=WAL")
        # the WAL is synced at checkpoints, not at every record: a record is megabytes
        # and a sync per record was part of a 2.2 s pause (a power cut can lose the last
        # records; the store stays intact)
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(SCHEMA)
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(capture_records)")}
        if "purpose" not in cols:          # a store written before v0.153.0
            self.conn.execute("ALTER TABLE capture_records ADD COLUMN purpose TEXT DEFAULT ''")
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_capture_purpose ON "
                          "capture_records(purpose, id)")
        # v0.181.145: each message once (foundry_training/blobs.py). A captured call
        # carries the whole conversation before it; on the live router 148,000 calls
        # of about 340 KB each were mostly the same text again. New records are
        # packed as they are written; `compact()` packs the ones already there.
        from foundry_training import blobs as _blobs
        self.conn.executescript(_blobs.SCHEMA)
        self.conn.execute("CREATE TABLE IF NOT EXISTS capture_meta (k TEXT PRIMARY KEY, v TEXT)")
        # v0.181.297: message text whose copy is verified on the archive (in a capture
        # segment, text put back, or a capture-blobs segment). The gated clean-up
        # removes only these (training_vault.py).
        self.conn.execute("CREATE TABLE IF NOT EXISTS archived_blobs (sha TEXT PRIMARY KEY) "
                          "WITHOUT ROWID")
        # v0.181.430: records written while not every secret was known, and the text that came with
        # them: both are cleaned once more when all are (clean_step). Another version that
        # does not know these tables leaves them alone.
        self.conn.execute("CREATE TABLE IF NOT EXISTS clean_again (id INTEGER PRIMARY KEY, uid TEXT, ts REAL)")
        self.conn.execute("CREATE TABLE IF NOT EXISTS clean_again_blobs (sha TEXT PRIMARY KEY) WITHOUT ROWID")
        # ... and the number of the rules what is here was cleaned with. What has none, because another
        # version wrote it or the number was raised, waits just like the marked ones
        self.conn.execute("CREATE TABLE IF NOT EXISTS clean_rules (k TEXT PRIMARY KEY, v)")
        self._check_rules()
        self._again = False                        # the record being written is one of them
        self._overwrites = False
        self._swapped_by = None
        self.failed = {}                       # (kind, its number) -> why it could not be cleaned; tried again later
        self._swapped: dict = {}                   # sha -> (the cleaned text's sha, secrets in it)
        self.blobs = _blobs.BlobStore(_BlobDB(self), cache_bytes=64 * 1024 * 1024)
        self.compaction: dict = {"state": "idle"}
        self.sweep: dict = {"state": "idle"}
        self._pack_lock = threading.RLock()        # one record's packing + insert
        # records pruned since the last blob clean-up; a restart assumes some were
        self.pruned_since_sweep = 1
        self._compact_stop = False
        self._compactor: Optional[threading.Thread] = None
        # v0.181.294: the shrink (compact) and the blob clean-up (sweep_blobs) never
        # run at the same time, each held for its whole run. The shrink rewrites old
        # records to point at blobs the sweep had not marked, so a sweep running
        # beside it deleted text records still used.
        self._maint = threading.Lock()
        if new:
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass

    def pack_body(self, text: str) -> str:
        """A record's body with its messages, tool list and long strings replaced by
        references (the text itself goes to the blobs table, once)."""
        try:
            v = json.loads(text)
        except ValueError:
            return text
        out = json.dumps(self.blobs.pack(v), ensure_ascii=False)
        return out if len(out) < len(text) else text

    def unpack_body(self, text: str):
        return self.blobs.unpack(json.loads(text or "{}"))

    def insert(self, row: dict) -> int:
        # v0.181.159: packing and the insert are one step for the blob clean-up
        # (sweep_blobs), which must never run between them
        row = dict(row)
        again = bool(row.pop("_again", ""))
        if again and not self._overwrites:         # no copy of it stays behind in the file's free space
            with self._lock:
                self.conn.execute("PRAGMA secure_delete=ON").fetchall()
            self._overwrites = True
        with self._pack_lock:
            if isinstance(row.get("body"), str) and len(row["body"]) > 400:
                self._again = again
                try:
                    row = {**row, "body": self.pack_body(row["body"])}     # `bytes` stays the real size
                finally:
                    self._again = False
            cols = list(row)
            sql = (f"INSERT OR IGNORE INTO capture_records ({', '.join(cols)}) VALUES "
                   f"({', '.join('?' * len(cols))})")
            if again:
                with self._tx() as c:              # never the record without its mark
                    cur = c.execute(sql, [row[x] for x in cols])
                    if cur.rowcount > 0:
                        c.execute("INSERT OR REPLACE INTO clean_again (id, uid, ts) VALUES (?,?,?)",
                                  (cur.lastrowid, row.get("record_uid"), row.get("ts")))
                        self._rule(c, seen=cur.lastrowid)
                    return cur.lastrowid
            with self._tx() as c:
                cur = c.execute(sql, [row[x] for x in cols])
                if cur.rowcount > 0:
                    self._rule(c, seen=cur.lastrowid)
                return cur.lastrowid

    @contextlib.contextmanager
    def _tx(self):
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield self.conn
                self.conn.execute("COMMIT")
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise

    # -- v0.181.430: cleaned once more, when every secret is known (clean_again.py) -------

    def _check_rules(self) -> None:
        """At the start, a few looks by key whatever the size: what stands here without the number
        of the rules. `seen` is the last record written with them, `lo` to `hi` are the records that
        wait, `texts` is where the walk through the stored texts stands (none: done), `n` and `m` say
        how many of both are left as far as they were counted."""
        from foundry_training.redact import RULES
        with self._tx() as c:
            r = dict(c.execute("SELECT k, v FROM clean_rules").fetchall())
            if not all(isinstance(v, str if k == "texts" else int) for k, v in r.items()):
                r = {}                         # damaged: nothing here says that it is clean
                c.execute("DELETE FROM clean_rules")
            top = (c.execute("SELECT seq FROM sqlite_sequence WHERE name='capture_records'").fetchone() or [0])[0]
            seen = r.get("seen", 0) if r.get("rules") == RULES else 0
            if top > seen or not seen and c.execute("SELECT 1 FROM blobs LIMIT 1").fetchone():
                lo = min(seen + 1, r.get("lo") or seen + 1)
                self._rule(c, lo=lo, hi=max(top, lo), texts="", n=None, m=None)
            self._rule(c, rules=RULES, seen=top)

    @staticmethod
    def _rule(c, **kv) -> None:
        for k, v in kv.items():
            if v is None:
                c.execute("DELETE FROM clean_rules WHERE k=?", (k,))
            else:
                c.execute("INSERT INTO clean_rules (k, v) VALUES (?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))

    def _rules(self) -> dict:
        return {r["k"]: r["v"] for r in self.ro_query("SELECT k, v FROM clean_rules", flush=False)}

    def texts_wait(self) -> None:
        """Another router wrote here since the last start: its stored texts are looked through, too."""
        with self._tx() as c:
            if c.execute("SELECT 1 FROM blobs LIMIT 1").fetchone():
                self._rule(c, texts="", m=None)

    def again_waiting(self) -> tuple:
        """(how many records, how many stored texts) wait to be cleaned once more. Records that were
        not counted yet are as many as their numbers allow; texts are -1 then."""
        r = self._rules()
        n = int(self.ro_query("SELECT COUNT(*) AS n FROM clean_again", flush=False)[0]["n"])
        if "lo" in r:
            n += max(1, r["n"] if "n" in r else r["hi"] - r["lo"] + 1)
        return n, max(1, r["m"]) if "m" in r and "texts" in r else -1 if "texts" in r else 0

    def again_left(self) -> bool:
        """Whether anything of it is left to do, the text that came with the records included."""
        return bool(self.ro_query(f"SELECT 1 {UNCLEAN}", flush=False))

    def again_marked(self) -> bool:
        return bool(self.ro_query("SELECT 1 FROM clean_again UNION ALL SELECT 1 FROM clean_again_blobs LIMIT 1",
                                  flush=False))

    def _count_older(self, r: dict) -> None:
        """How many there are, once: by an index, on the reading connection."""
        if "lo" in r and "n" not in r:
            n = self.ro_query("SELECT COUNT(*) AS n FROM capture_records WHERE id BETWEEN ? AND ?",
                              (r["lo"], r["hi"]), flush=False)[0]["n"]
            with self._tx() as c:
                self._rule(c, n=n)
        if "texts" in r and "m" not in r:
            m = self.ro_query("SELECT COUNT(*) AS n FROM blobs WHERE sha > ?", (r["texts"],), flush=False)[0]["n"]
            with self._tx() as c:
                self._rule(c, m=m)

    def older_step(self, blank, seconds: float = 0.05) -> int:
        """Clean what stands here without the number of the rules, for about `seconds`: the stored
        texts where they stand, then the records from the oldest on. Each step and how far it came
        are one transaction, so a break anywhere goes on there. How many were looked at; 0 when none
        is left, -1 when the shrink or the clean-up runs."""
        if not self._maint.acquire(blocking=False):
            return -1
        try:
            r, t0 = self._rules(), time.monotonic()
            self._count_older(r)
            if "texts" in r:
                rows = self.ro_query("SELECT sha, z FROM blobs WHERE sha > ? ORDER BY sha LIMIT 20", (r["texts"],), flush=False)
                done, clean, left = [], [], []
                for x in rows:
                    done.append(x["sha"])
                    if not self._clean_text(x["sha"], x["z"], blank, clean):
                        left.append((x["sha"],))
                    if time.monotonic() - t0 >= seconds:
                        break
                with self._clean_pages() if clean else contextlib.nullcontext(), self._tx() as c:
                    blank.check()
                    c.executemany("INSERT OR IGNORE INTO clean_again_blobs (sha) VALUES (?)", left)
                    c.executemany("UPDATE blobs SET z=?, n=? WHERE sha=?", [x[:3] for x in clean])
                    c.execute("UPDATE clean_rules SET v=MAX(v-?, 0) WHERE k='m'", (len(done),))
                    self._rule(c, **({"texts": done[-1]} if done else {"texts": None, "m": None}))
                self._cached(clean)
                return len(done) or 1
            if "lo" not in r:
                return 0
            rows = self.ro_query("SELECT id, record_uid, body, redaction FROM capture_records WHERE id BETWEEN ? AND ? "
                                 "ORDER BY id LIMIT 20", (r["lo"], r["hi"]), flush=False)
            done, clean, left = [], [], []
            for x in rows:
                done.append(x["id"])
                try:
                    body, k = blank(x["body"] or "")
                except Exception as e:                           # noqa: BLE001
                    self.failed["captured call", x["id"]] = reason(e)
                    left.append((x["id"], x["record_uid"], time.time()))
                    k = 0
                if k:
                    clean.append((body, self._counted(x["redaction"], k), x["id"], x["record_uid"]))
                if time.monotonic() - t0 >= seconds:
                    break
            with self._clean_pages() if clean else contextlib.nullcontext(), self._tx() as c:
                blank.check()
                c.executemany("INSERT OR IGNORE INTO clean_again (id, uid, ts) VALUES (?,?,?)", left)
                c.executemany("UPDATE capture_records SET body=?, redaction=? WHERE id=? AND record_uid IS ?", clean)
                c.execute("UPDATE clean_rules SET v=MAX(v-?, 0) WHERE k='n'", (len(done),))
                self._rule(c, **({"lo": done[-1] + 1} if done and done[-1] < r["hi"] else {"lo": None, "hi": None, "n": None}))
            return len(done) or 1
        finally:
            self._maint.release()

    def _clean_text(self, sha: str, z, blank, clean: list) -> bool:
        """Adds a stored text that holds a secret to `clean`. One that cannot be read stays: nobody
        reads a secret in it. False when it could not be cleaned: it stays with its mark."""
        try:
            text = zlib.decompress(z).decode("utf-8") if z is not None else ""
        except (zlib.error, UnicodeDecodeError):
            return True
        try:
            text, n = blank(text)
        except Exception as e:                                   # noqa: BLE001
            self.failed["stored text", sha] = reason(e)
            return False
        if n:
            data = text.encode("utf-8")
            clean.append((zlib.compress(data, 6), len(data), sha, text))
        return True

    def _cached(self, clean: list) -> None:
        for _, _, sha, text in clean:
            if sha in self.blobs._cache:
                self.blobs._cache[sha] = json.loads(text)

    @staticmethod
    def _counted(redaction, n: int):
        """What a record says about its cleaning, with `n` known secrets more."""
        try:
            red = json.loads(redaction or "{}")
            kinds = dict(red.get("kinds") or {})
            kinds["known-secret"] = int(kinds.get("known-secret") or 0) + n
            return json.dumps({**red, "status": "redacted", "kinds": kinds})
        except (ValueError, TypeError, AttributeError):
            return redaction

    def clean_step(self, blank, seconds: float = 0.05) -> int:
        """Clean the oldest of these records once more, then the texts written for them, for about
        `seconds`; how many are done. Each goes in one transaction with its mark: whatever stops this, it is the record as it
        was with its mark, or the clean one without. -1: the shrink or the clean-up runs."""
        if not self._maint.acquire(blocking=False):
            return -1
        try:
            t0, n = time.monotonic(), 0
            if self._swapped_by is not blank:      # found with another list
                self._swapped.clear()
                self._swapped_by = blank
            while True:
                bad = {i for kind, i in self.failed if kind == "captured call"}
                ids = self.ro_query("SELECT id FROM clean_again ORDER BY id LIMIT ?", (len(bad) + 1,), flush=False)
                at = next((r["id"] for r in ids if r["id"] not in bad), None)
                if at is None:
                    return n + (0 if ids else self._forget_blobs(blank, t0 + seconds))
                rows = self.ro_query(
                    "SELECT a.id, a.uid, r.id AS there, r.body, r.redaction FROM clean_again a LEFT JOIN "
                    "capture_records r ON r.id=a.id AND r.record_uid IS a.uid WHERE a.id=?", (at,), flush=False)
                try:
                    if rows:
                        self._clean_record(rows[0], blank)
                    n += 1
                except (ListChanged, sqlite3.Error, OSError):
                    raise
                except Exception as e:                           # noqa: BLE001
                    self.failed["captured call", at] = reason(e)
                if time.monotonic() - t0 >= seconds:
                    return n
        finally:
            self._maint.release()

    def _clean_record(self, r: dict, blank) -> None:
        from foundry_training import blobs as _b
        from foundry_training.redact import NotCleaned, is_json, still
        body, n, new = r["body"] or "", 0, {}

        def swap(sha: str, run: bool = False) -> str:
            """The cleaned copy of a stored text (itself when nothing is in it)."""
            nonlocal n
            if sha not in self._swapped:
                found = n
                try:
                    z = self.ro_query("SELECT z FROM blobs WHERE sha=?", (sha,), flush=False)[0]["z"]
                    text = zlib.decompress(z).decode("utf-8")
                    if run:                        # a run of messages: what it points at first
                        text = _b._dumps(walk(json.loads(text)))
                    text, k = blank(text)
                    k += n - found
                    n = found
                except (NotCleaned, sqlite3.Error):
                    raise
                except Exception:                                 # noqa: BLE001
                    n = found
                    return sha                     # cannot be read, so nobody reads a secret in it
                data = text.encode("utf-8")
                to = hashlib.sha256(data).hexdigest()
                if to != sha:
                    new[to] = data
                if len(self._swapped) > 200_000:
                    self._swapped.clear()
                self._swapped[sha] = (to, k) if k else (sha, 0)
            to, k = self._swapped[sha]
            n += k
            return to

        def walk(v):
            if _b.is_ref(v):
                return {_b.KEY: swap(v[_b.KEY])}
            if _b.is_span(v):
                return {_b.SPAN_KEY: swap(v[_b.SPAN_KEY], True)}
            if isinstance(v, dict):
                return {k: walk(x) for k, x in v.items()}
            return [walk(x) for x in v] if isinstance(v, list) else v
        if r["there"] is not None:
            try:
                v = walk(json.loads(body))
                body = json.dumps(v, ensure_ascii=False) if n else body
            except (ValueError, RecursionError):
                pass                               # not JSON: cleaned as the text it is
            body, k = blank(body)
            n += k
            if n:
                still(is_json(r["body"] or ""), body)
        red = self._counted(r["redaction"], n)
        packed = [(s, zlib.compress(d, 6), len(d)) for s, d in new.items()]
        try:
            with self._clean_pages(), self._tx() as c:
                blank.check()
                c.executemany("INSERT OR IGNORE INTO blobs (sha, z, n) VALUES (?,?,?)", packed)
                if n:
                    c.execute("UPDATE capture_records SET body=?, redaction=? WHERE id=? AND record_uid IS ?",
                              (body, red, r["id"], r["uid"]))
                c.execute("DELETE FROM clean_again WHERE id=? AND uid IS ?", (r["id"], r["uid"]))
        except BaseException:
            self._swapped.clear()                  # it may name a text that was not written
            raise

    @contextlib.contextmanager
    def _clean_pages(self):
        """What is replaced in here is overwritten in the file too: the archive copies the file."""
        with self._lock:
            was = self.conn.execute("PRAGMA secure_delete").fetchone()[0]
            self.conn.execute("PRAGMA secure_delete=ON").fetchall()
        try:
            yield
        finally:
            with self._lock:
                self.conn.execute(f"PRAGMA secure_delete={'FAST' if was == 2 else int(was)}").fetchall()

    def _forget_blobs(self, blank, until: float) -> int:
        """No record is left to clean: the text that was written for them is cleaned where it stands.
        They point at its cleaned copy now; a record written meanwhile may still
        point here, so nothing is deleted. How many are done."""
        n = 0
        while True:
            bad = {sha for kind, sha in self.failed if kind == "stored text"}
            rows = self.ro_query("SELECT a.sha, b.z FROM clean_again_blobs a LEFT JOIN blobs b ON b.sha=a.sha "
                                 "LIMIT ?", (len(bad) + 50,), flush=False)
            rows = [r for r in rows if r["sha"] not in bad]
            if not rows:
                self._swapped.clear()
                return n
            clean = []
            rows = [r for r in rows if self._clean_text(r["sha"], r["z"], blank, clean)]
            with self._clean_pages(), self._tx() as c:
                blank.check()
                if c.execute("SELECT 1 FROM clean_again LIMIT 1").fetchone():
                    return n + 1                   # locked again meanwhile: these come first
                c.executemany("UPDATE blobs SET z=?, n=? WHERE sha=?", [x[:3] for x in clean])
                c.executemany("DELETE FROM clean_again_blobs WHERE sha=?", [(r["sha"],) for r in rows])
            self._cached(clean)
            n += len(rows)
            if time.monotonic() >= until:
                return n

    # -- v0.181.297: what the archive holds (training_vault.py) ---------------------------

    def mark_archived_blobs(self, shas) -> int:
        shas = [s for s in set(shas or ()) if isinstance(s, str) and s]
        if not shas:
            return 0
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                n = 0
                for s in shas:
                    n += self.conn.execute("INSERT OR IGNORE INTO archived_blobs (sha) VALUES (?)",
                                           (s,)).rowcount
                self.conn.execute("COMMIT")
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise
        return n

    def blob_refs_deep(self, packed) -> set:
        """Every blob a packed record uses: its references, its spans and the
        references inside those spans (the same marking the clean-up does)."""
        from foundry_training import blobs as _b
        out = _b.refs(packed)
        spans = [s for s in out if s]
        for i in range(0, len(spans), 200):
            chunk = spans[i:i + 200]
            for r in self.ro_query(f"SELECT z FROM blobs WHERE sha IN ({','.join('?' * len(chunk))})",
                                   tuple(chunk), flush=False):
                try:
                    inner = json.loads(__import__("zlib").decompress(r["z"]).decode("utf-8"))
                except Exception:                                 # noqa: BLE001
                    continue
                if isinstance(inner, list):
                    _b.refs(inner, out)
        return out

    def delete_records(self, ids, cut: float) -> int:
        """Delete these records (only those still older than `cut`), a few hundred at a
        time. Called by the gated prune with what a verified segment covers.

        `ids` are record ids, or (id, record_uid) pairs: a pair deletes the record only
        while that id still holds that uid (v0.181.297: a replaced or restored store
        hands out ids an old segment lists, so an id alone is not proof of a copy)."""
        items = list(ids)
        n = 0
        off_loop = threading.current_thread() is not threading.main_thread()
        for i in range(0, len(items), 200):
            chunk = items[i:i + 200]
            with self._lock:
                if chunk and isinstance(chunk[0], (tuple, list)):
                    for rid, uid in chunk:
                        n += self.conn.execute(
                            "DELETE FROM capture_records WHERE id=? AND record_uid IS ? AND ts < ?",
                            (rid, uid, cut)).rowcount
                else:
                    n += self.conn.execute(
                        f"DELETE FROM capture_records WHERE id IN ({','.join('?' * len(chunk))}) "
                        f"AND ts < ?", (*chunk, cut)).rowcount
            if off_loop:
                time.sleep(0.004)
        self.pruned_since_sweep += n
        return n

    def sweep_blobs(self, pause: float = 0.05, page: int = 500, step: int = 400,
                    only_archived: bool = False, archive_orphans=None) -> dict:
        """The blob clean-up, never beside the shrink (see _maint).

        v0.181.297: `only_archived` (what the router's retention uses, through the
        prune gate) removes only text whose copy is verified on the archive; first,
        `archive_orphans([(sha, text), ...]) -> bool` is offered the unused text not
        archived yet. Called without them (by hand, or a store with no archive and
        `prune_without_archive` on) it removes every unused piece, as before."""
        if not self._maint.acquire(blocking=False):
            self.sweep = {"state": "skipped", "started": time.time(), "finished": time.time(),
                          "records": 0, "blobs": 0, "kept": 0, "removed": 0,
                          "error": "the shrink is running"}
            return self.sweep
        try:
            return self._sweep_blobs(pause=pause, page=page, step=step,
                                     only_archived=only_archived, archive_orphans=archive_orphans)
        finally:
            self._maint.release()

    def _sweep_blobs(self, pause: float = 0.05, page: int = 500, step: int = 400,
                     only_archived: bool = False, archive_orphans=None) -> dict:
        """Remove the message text no record uses any more (v0.181.159).

        Retention deletes old records, but the text they pointed at stayed: over
        time the store grew back. This marks what every remaining record still
        uses, then deletes the rest a few hundred at a time.

        Safe against records being written meanwhile: every deleting step first
        marks the records added since the last one, and holds the lock a new
        record takes for its packing and its insert, so a record never lands
        between "its text is unused" and the delete. It reads on a connection of
        its own, in pages, resting between them. Not run while the shrink is."""
        from foundry_training import blobs as _b
        st = self.sweep = {"state": "running", "started": time.time(), "records": 0,
                           "blobs": 0, "kept": 0, "removed": 0, "error": ""}
        if self._compactor is not None and self._compactor.is_alive():
            st.update(state="skipped", error="the shrink is running", finished=time.time())
            return st
        keep_path = self.path.with_name("blob-sweep.sqlite")
        for p in (keep_path, Path(str(keep_path) + "-journal")):
            try:
                p.unlink()
            except OSError:
                pass
        keep = sqlite3.connect(str(keep_path), check_same_thread=False)
        keep.execute("PRAGMA journal_mode=OFF")
        keep.execute("PRAGMA synchronous=OFF")
        keep.execute("CREATE TABLE keep (sha TEXT PRIMARY KEY) WITHOUT ROWID")
        rd = sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True,
                             check_same_thread=False, timeout=30)

        def mark(obj, spans: set, out: set):
            if _b.is_ref(obj):
                out.add(obj[_b.KEY])
            elif _b.is_span(obj):
                out.add(obj[_b.SPAN_KEY])
                spans.add(obj[_b.SPAN_KEY])
            elif isinstance(obj, dict):
                for v in obj.values():
                    mark(v, spans, out)
            elif isinstance(obj, list):
                for v in obj:
                    mark(v, spans, out)

        def open_spans(spans: set, out: set):
            todo = [s for s in spans]
            for i in range(0, len(todo), 200):
                chunk = todo[i:i + 200]
                for sha, z in rd.execute(f"SELECT sha, z FROM blobs WHERE sha IN "
                                         f"({','.join('?' * len(chunk))})", chunk).fetchall():
                    try:
                        mark(json.loads(__import__("zlib").decompress(z).decode("utf-8")), set(), out)
                    except Exception:                             # noqa: BLE001
                        pass

        def mark_after(last: int, limit: int = 0) -> int:
            """Mark the records after `last`; returns the last id marked."""
            while True:
                rows = rd.execute("SELECT id, body FROM capture_records WHERE id > ? ORDER BY id "
                                  "LIMIT ?", (last, page)).fetchall()
                if not rows:
                    return last
                out: set = set()
                spans: set = set()
                for rid, body in rows:
                    if body and '"$' in body:
                        try:
                            mark(json.loads(body), spans, out)
                        except ValueError:
                            pass
                new_spans = [s for s in spans if not keep.execute(
                    "SELECT 1 FROM keep WHERE sha=?", (s,)).fetchone()]
                open_spans(set(new_spans), out)
                keep.executemany("INSERT OR IGNORE INTO keep (sha) VALUES (?)", [(s,) for s in out])
                keep.commit()
                last = rows[-1][0]
                st["records"] += len(rows)
                if limit and st["records"] >= limit:
                    return last
                if pause and not limit:
                    time.sleep(pause)

        def archived(shas: list) -> set:
            out: set = set()
            for i in range(0, len(shas), 400):
                chunk = shas[i:i + 400]
                out |= {r[0] for r in rd.execute(
                    f"SELECT sha FROM archived_blobs WHERE sha IN ({','.join('?' * len(chunk))})",
                    chunk)}
            return out

        def archive_unused() -> None:
            """v0.181.297: unused text not archived yet goes to the archive first
            (text pruned before this release, or pruned without a copy)."""
            import zlib as _z
            cur, batch, size = "", [], 0

            def send() -> bool:
                if not batch:
                    return True
                if not archive_orphans(list(batch)):
                    st["error"] = "unused text kept: its archive copy failed"
                    return False
                self.mark_archived_blobs([s for s, _ in batch])
                st["archived"] = st.get("archived", 0) + len(batch)
                batch.clear()
                return True
            while True:
                rows = rd.execute("SELECT sha, z FROM blobs WHERE sha > ? ORDER BY sha LIMIT ?",
                                  (cur, step)).fetchall()
                if not rows:
                    break
                cur = rows[-1][0]
                shas = [r[0] for r in rows]
                used = {r[0] for r in keep.execute(
                    f"SELECT sha FROM keep WHERE sha IN ({','.join('?' * len(shas))})", shas)}
                done = archived([s for s in shas if s not in used])
                for sha, z in rows:
                    if sha in used or sha in done:
                        continue
                    try:
                        text = _z.decompress(z).decode("utf-8")
                    except Exception:                             # noqa: BLE001
                        continue                                  # unreadable: never archived, so kept
                    batch.append((sha, text))
                    size += len(text)
                    if len(batch) >= 200 or size >= 64 * 1024 * 1024:
                        size = 0
                        if not send():
                            return
                if pause:
                    time.sleep(pause)
            send()

        try:
            last = mark_after(0)
            if only_archived and archive_orphans is not None:
                st["phase"] = "archiving unused text"
                archive_unused()
                st["phase"] = ""
            cursor = ""
            while True:
                with self._pack_lock:                        # no record is being written now
                    last = mark_after(last, limit=10 ** 12)  # the ones added since, no resting
                    self.blobs._known.clear()                # "already stored" is re-checked
                    shas = [r[0] for r in rd.execute(
                        "SELECT sha FROM blobs WHERE sha > ? ORDER BY sha LIMIT ?",
                        (cursor, step)).fetchall()]
                    if not shas:
                        break
                    cursor = shas[-1]
                    st["blobs"] += len(shas)
                    used = {r[0] for r in keep.execute(
                        f"SELECT sha FROM keep WHERE sha IN ({','.join('?' * len(shas))})", shas)}
                    gone = [s for s in shas if s not in used]
                    if only_archived and gone:
                        ok = archived(gone)
                        st["held"] = st.get("held", 0) + len(gone) - len(ok)
                        gone = [s for s in gone if s in ok]
                    st["kept"] += len(shas) - len(gone)
                    if gone:
                        with self._lock:
                            self.conn.execute("BEGIN IMMEDIATE")
                            try:
                                self.conn.executemany("DELETE FROM blobs WHERE sha=?", [(s,) for s in gone])
                                self.conn.execute("COMMIT")
                            except BaseException:
                                self.conn.execute("ROLLBACK")
                                raise
                        st["removed"] += len(gone)
                if pause:
                    time.sleep(pause)
            self.blobs._known.clear()
            self._swapped.clear()
            self.blobs._cache.clear()
            self.blobs._cache_n = 0
            st.update(state="done", finished=time.time())
            self._meta("blob_sweep", json.dumps({**{k: st[k] for k in ("finished", "records", "blobs",
                                                                       "kept", "removed")},
                                                 "held": st.get("held", 0),
                                                 "archived": st.get("archived", 0),
                                                 "only_archived": bool(only_archived)}))
        except Exception as e:                                    # noqa: BLE001
            st.update(state="error", error=f"{type(e).__name__}: {e}"[:300], finished=time.time())
            log.exception("blob sweep failed")
        finally:
            rd.close()
            keep.close()
            try:
                keep_path.unlink()
            except OSError:
                pass
        return st

    def sweep_due(self, days: int, now: Optional[float] = None) -> bool:
        """A clean-up is due when records were pruned since the last one and the
        last one is `days` old."""
        if days <= 0 or getattr(self, "sweep", {}).get("state") == "running":
            return False
        try:
            lastrun = json.loads(self._meta("blob_sweep") or "{}")
        except ValueError:
            lastrun = {}
        fin = float(lastrun.get("finished") or 0)
        return self.pruned_since_sweep > 0 and (now or time.time()) - fin >= days * 86400

    def sweep_start(self, only_archived: bool = False, archive_orphans=None) -> dict:
        if getattr(self, "sweep", {}).get("state") == "running":
            return self.sweep

        def run():
            self.sweep_blobs(only_archived=only_archived, archive_orphans=archive_orphans)
            self.pruned_since_sweep = 0
        threading.Thread(target=run, name="foundry-capture-sweep", daemon=True).start()
        time.sleep(0.05)
        return self.sweep

    def insert_later(self, row: dict, on_error=None) -> None:
        """Hand a record to the writer thread and return at once. v0.181.131: the
        request path wrote each record itself, on the event loop, and one INSERT of a
        large request waited 2.2 s on the disk with every stream frozen. `flush()`
        (called by every read) waits for the records still queued. `row` may be a function
        that makes the record: it runs on the writer thread."""
        self._q.put((row, on_error))
        if self._writer is None or not self._writer.is_alive():
            with self._writer_lock:
                if self._writer is None or not self._writer.is_alive():
                    self._writer = threading.Thread(target=self._drain, name="foundry-capture-writer",
                                                    daemon=True)
                    self._writer.start()

    def _drain(self) -> None:
        while True:
            row, on_error = self._q.get()
            try:
                self.insert(row() if callable(row) else row)
            except Exception as e:                                # noqa: BLE001
                if on_error is not None:
                    try:
                        on_error(e)
                    except Exception:                             # noqa: BLE001
                        pass
            finally:
                self._q.task_done()

    def flush(self, timeout: float = 10.0) -> bool:
        """Wait until the queued records are written (True) or `timeout` passes."""
        end = time.monotonic() + timeout
        with self._q.all_tasks_done:
            while self._q.unfinished_tasks:
                left = end - time.monotonic()
                if left <= 0:
                    return False
                self._q.all_tasks_done.wait(left)
        return True

    def query(self, sql: str, args=()) -> list[dict]:
        self.flush()
        with self._lock:
            return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def ro_query(self, sql: str, args=(), flush: bool = True) -> list[dict]:
        """A slow read (the per-project counts read every record) on a second,
        read-only connection: `insert`, which every captured request calls from the
        event loop, never waits for it. v0.181.125: the counts query held the one
        lock for 49 s and the router froze for as long."""
        if flush:
            self.flush()
        with self._ro_lock:
            if self._ro is None:
                self._ro = sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True,
                                           check_same_thread=False, timeout=30)
                self._ro.row_factory = sqlite3.Row
            return [dict(r) for r in self._ro.execute(sql, args).fetchall()]

    # -- shrinking a store written before v0.181.145 ---------------------------------

    def size_bytes(self) -> int:
        n = 0
        for p in (self.path, Path(str(self.path) + "-wal")):
            try:
                n += p.stat().st_size
            except OSError:
                pass
        return n

    def _meta(self, k: str, v: Optional[str] = None) -> Optional[str]:
        if v is not None:
            with self._lock:
                self.conn.execute("INSERT INTO capture_meta (k, v) VALUES (?, ?) ON CONFLICT(k) "
                                  "DO UPDATE SET v=excluded.v", (k, v))
            return v
        # v0.181.151: read on a connection of its own. Not the main one (a long VACUUM
        # holds its lock) and not the shared read-only one (the record count holds its
        # lock for the whole query: the Training page hung behind it).
        c = sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        try:
            r = c.execute("SELECT v FROM capture_meta WHERE k=?", (k,)).fetchone()
        except sqlite3.Error:
            r = None
        finally:
            c.close()
        return r[0] if r else None

    def compact(self, batch: int = 8, pause: float = 0.05, verify_every: int = 100,
                reclaim: bool = True, yield_factor: float = 3.0) -> dict:
        """The shrink, never beside the blob clean-up (see _maint)."""
        if not self._maint.acquire(blocking=False):
            self.compaction = {**(self.compaction or {}), "state": "skipped",
                               "error": "the blob clean-up is running; start the shrink "
                                        "again when it has finished"}
            return self.compaction
        try:
            return self._compact(batch=batch, pause=pause, verify_every=verify_every,
                                 reclaim=reclaim, yield_factor=yield_factor)
        finally:
            self._maint.release()

    def _compact(self, batch: int = 8, pause: float = 0.05, verify_every: int = 100,
                 reclaim: bool = True, yield_factor: float = 3.0) -> dict:
        """Pack every record written before packing existed, a few at a time, then
        give the freed space back to the disk (VACUUM). Runs on its own thread
        (`compact_start`); captured calls keep being written meanwhile (they wait
        only during the final VACUUM, in the writer's queue). It continues after a
        restart from the last record it packed. Every `verify_every`-th record is
        read back and compared before it is replaced; a difference stops the run
        with nothing changed in that batch.

        v0.181.146: the first live run (40 records a batch, 20 ms apart) took the
        disk from the router: ordinary queries of the main database waited 6 to 23 s
        three times in ten minutes. Batches are 8 records now, and after each one
        the thread sleeps `yield_factor` times as long as the batch took, so it uses
        about a quarter of the disk time. `compact_stop()` ends it after the batch
        in hand."""
        self._compact_stop = False
        # v0.181.148: its OWN read connection. It read through the store's shared
        # read-only connection, whose lock is held for the whole of each query; a
        # request that read capture records on the event loop waited behind it
        # (a 61 s freeze on the live router).
        rd = sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True,
                             check_same_thread=False, timeout=30)
        rd.row_factory = sqlite3.Row

        class _Rd:                       # read-back checks on the same private connection
            @staticmethod
            def q(sql, args=()):
                return [dict(r) for r in rd.execute(sql, tuple(args)).fetchall()]
        from foundry_training.blobs import BlobStore
        check = BlobStore(_Rd(), cache_bytes=32 * 1024 * 1024)
        st = self.compaction = {"state": "running", "phase": "packing", "started": time.time(),
                                "bytes_before": self.size_bytes(), "records": 0, "packed": 0,
                                "verified": 0, "text_bytes": 0, "error": ""}
        try:
            r0 = rd.execute("SELECT v FROM capture_meta WHERE k='packed_through'").fetchone()
            last = int((r0[0] if r0 else 0) or 0)
            top = rd.execute("SELECT MAX(id) FROM capture_records").fetchone()[0] or 0
            st["from"], st["to"] = last, top
            while last < top:
                if self._compact_stop:
                    st["state"], st["phase"] = "stopped", ""
                    st["finished"], st["bytes_after"] = time.time(), self.size_bytes()
                    return st
                t_batch = time.monotonic()
                rows = [dict(r) for r in rd.execute(
                    "SELECT id, body FROM capture_records WHERE id > ? AND id <= ? ORDER BY id "
                    "LIMIT ?", (last, top, batch)).fetchall()]
                if not rows:
                    break
                pending: dict = {}
                updates = []
                for r in rows:
                    body = r["body"] or ""
                    st["text_bytes"] += len(body)
                    try:
                        v = json.loads(body)
                    except ValueError:
                        continue
                    packed = self.blobs._walk(v, pending)
                    text = json.dumps(packed, ensure_ascii=False)
                    if len(text) < len(body):
                        updates.append((text, r["id"], v if r["id"] % verify_every == 0 else None,
                                        packed))
                self.blobs.flush(pending)
                for text, rid, v, packed in updates:
                    if v is not None:
                        if check.unpack(packed) != v:
                            raise RuntimeError(f"record {rid} does not read back the same; "
                                               f"stopped, the record was left as it was")
                        st["verified"] += 1
                with self._lock:
                    self.conn.execute("BEGIN IMMEDIATE")
                    try:
                        for text, rid, _, _ in updates:
                            self.conn.execute("UPDATE capture_records SET body=? WHERE id=?",
                                              (text, rid))
                        self.conn.execute(
                            "INSERT INTO capture_meta (k, v) VALUES ('packed_through', ?) "
                            "ON CONFLICT(k) DO UPDATE SET v=excluded.v", (str(rows[-1]["id"]),))
                        self.conn.execute("COMMIT")
                    except BaseException:
                        self.conn.execute("ROLLBACK")
                        raise
                last = rows[-1]["id"]
                st["records"] += len(rows)
                st["packed"] += len(updates)
                st["at"] = last
                if pause or yield_factor:
                    time.sleep(max(pause, yield_factor * (time.monotonic() - t_batch)))
            if reclaim and not self._compact_stop:
                st["phase"] = "reclaiming disk space"
                with self._lock:
                    self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    # v0.181.282: and from now on give pruned pages back in steps
                    self.conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
                    self.conn.execute("VACUUM")
                    self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            st["state"], st["phase"] = "done", ""
        except Exception as e:                                    # noqa: BLE001
            st["state"], st["error"] = "error", f"{type(e).__name__}: {e}"[:300]
            log.exception("capture store compaction failed")
        st["finished"] = time.time()
        st["bytes_after"] = self.size_bytes()
        try:
            rd.close()
        except Exception:                                         # noqa: BLE001
            pass
        return st

    def compact_stop(self) -> dict:
        """End a running shrink after the batch in hand. Starting it again continues
        from the last record it packed."""
        self._compact_stop = True
        return self.compaction

    def compact_start(self) -> dict:
        if self._compactor is not None and self._compactor.is_alive():
            return self.compaction
        if (getattr(self, "sweep", {}) or {}).get("state") == "running":
            self.compaction = {**(self.compaction or {}), "state": "skipped",
                               "error": "the blob clean-up is running; start the shrink "
                                        "again when it has finished"}
            return self.compaction
        self._compactor = threading.Thread(target=self.compact, name="foundry-capture-compact",
                                           daemon=True)
        self._compactor.start()
        time.sleep(0.05)
        return self.compaction

    def prune(self, days: int) -> int:
        """Old records go a few hundred at a time (they are large, and one DELETE held
        the lock for as long as it took to free them all).

        v0.181.297: this deletes with no archive copy. The router's retention calls
        training_vault.Gate.capture instead, which deletes only records a verified
        archive segment holds; this one is what that gate uses when the owner switched
        `data_retention.prune_without_archive` on."""
        if days <= 0:
            return 0
        cut, n = time.time() - days * 86400, 0
        off_loop = threading.current_thread() is not threading.main_thread()
        while True:
            with self._lock:
                d = self.conn.execute(
                    "DELETE FROM capture_records WHERE id IN (SELECT id FROM capture_records "
                    "WHERE ts < ? LIMIT 200)", (cut,)).rowcount
            n += d
            if d < 200:
                self.pruned_since_sweep += n
                return n
            if off_loop:
                time.sleep(0.004)


class Capture:
    def __init__(self, get_config, data_dir: Path, secrets_fn=lambda: set()):
        self.get_config = get_config
        self.data_dir = Path(data_dir)
        self.secrets_fn = secrets_fn
        self._store: Optional[CaptureStore] = None
        self._secrets: tuple[float, set] = (0.0, set())
        self.errors = 0
        self.last_error = ""
        self._counts: Optional[dict] = None          # {"counts", "today", "at"}: see status()
        self._counting = False
        self._counter: Optional[threading.Thread] = None

    @property
    def cfg(self):
        return self.get_config()

    @property
    def store(self) -> CaptureStore:
        if self._store is None:
            p = self.cfg.store_path or str(self.data_dir / "training" / "capture.sqlite")
            self._store = CaptureStore(Path(p))
        return self._store

    # -- what to capture -------------------------------------------------------------

    def wanted(self) -> bool:
        """Decided once per request from the client context (cached). The
        operator chat has its own switch, whatever its client context is."""
        if _purpose.get() == "operator_chat":
            cfg = self.cfg
            return bool(cfg and cfg.enabled and getattr(cfg, "operator_chat", False))
        d = _decision.get()
        if d is not None:
            return d
        cfg = self.cfg
        ok = False
        if cfg and cfg.enabled:
            from . import client_auth
            c = client_auth.current()
            pid = c.get("project_id") or ""
            if c.get("internal"):
                ok = False
            elif pid:
                ok = (not cfg.projects or pid in cfg.projects) and pid not in cfg.exclude_projects
            else:
                # no coordinator project: on with include_unbound, or when a persona
                # was switched on by name (checked per call in allowed())
                ok = bool(cfg.include_unbound or cfg.personas)
                _unbound.set(True)
            if ok and cfg.clients and (c.get("client_id") or "") not in cfg.clients:
                ok = False
        _decision.set(ok)
        return ok

    def allowed(self, backend: str = "", persona: str = "", check_backend: bool = True,
                purpose: Optional[str] = None) -> bool:
        """The per-call switches: purpose, backend and persona include / exclude
        globs. A persona named in `personas` is captured even with no
        coordinator project; an unbound call with no such persona needs
        include_unbound. The operator chat needs `operator_chat: true`."""
        cfg = self.cfg
        p = purpose or current_purpose()
        if glob_match(getattr(cfg, "exclude_purposes", None), p):
            return False
        inc = getattr(cfg, "purposes", None)
        if inc and p != "operator_chat" and not glob_match(inc, p):   # it has its own switch
            return False
        if p == "operator_chat":
            return bool(getattr(cfg, "operator_chat", False)) and not (
                check_backend and backend and (glob_match(cfg.exclude_backends, backend) or (
                    cfg.backends and not glob_match(cfg.backends, backend))))
        if check_backend and backend:
            if glob_match(cfg.exclude_backends, backend):
                return False
            if cfg.backends and not glob_match(cfg.backends, backend):
                return False
        if glob_match(cfg.exclude_personas, persona):
            return False
        if cfg.personas and not glob_match(cfg.personas, persona):
            return False
        if _unbound.get() and not (cfg.include_unbound or cfg.personas):
            return False
        return True

    def _known_secrets(self) -> Optional[set]:
        """The values to redact. A list that cannot be read now is the last one that could;
        None when there never was one: then nothing is captured."""
        from foundry_training.redact import SecretsUnknown, fresh, newest
        ts, vals = self._secrets
        if not fresh(vals, time.time() - ts):
            try:
                vals = newest(self.secrets_fn, vals if ts else None)
            except SecretsUnknown as e:
                self.errors += 1
                self.last_error = str(e)
                return None
            if vals.missing and "cannot be read" in vals.missing:
                self.errors += 1                   # what is written with it is cleaned once more
                self.last_error = vals.missing
            self._secrets = (time.time(), vals)
        return vals

    def _row(self, kind: str, body: dict, **extra):
        """A function that makes the record. v0.181.372: who asked is noted now; pictures,
        redaction and JSON (about 0.2 s for a conversation of 1 MB) are the writer thread's
        work. On the event loop they stopped every other stream."""
        from . import client_auth, request_context
        cfg = self.cfg
        c = client_auth.current()
        known = self._known_secrets()
        if known is None:
            return None
        missing = getattr(known, "missing", "")
        body = _snapshot(body)
        domains = list(cfg.allowed_email_domains or [])
        limit = max(10_000, int(cfg.max_body_bytes or 0) or 4_000_000)
        media = self.store.path.parent / "capture-media"
        head = {"record_uid": uuid.uuid4().hex, "ts": time.time(), "kind": kind,
                "request_id": request_context.request_id() or "",
                "client_id": c.get("client_id") or "", "session_id": c.get("session_id") or "",
                "parent_task_id": c.get("parent_task_id") or "",
                "project_id": c.get("project_id") or "", "work_task_id": c.get("work_task_id") or "",
                "run_id": c.get("run_id") or "", "role": c.get("role") or "",
                "persona": (request_context.route() or {}).get("persona") or "",
                "boundary": BOUNDARY, "purpose": current_purpose(), **extra}

        def make() -> dict:
            from foundry_training.redact import Redactor, cut
            full, images = externalize_images(body, media)
            if images:
                full = {**full, "images_externalized": images}
            red, findings = Redactor(known, allowed_email_domains=domains).obj(full)
            text = json.dumps(red, default=str, ensure_ascii=False)
            size, truncated = len(text.encode()), 0
            if size > limit:
                truncated = 1
                text = json.dumps({"_capture_truncated": True, "bytes": size,
                                   # half a secret would not be found any more
                                   "head": cut(text, limit // 2) if missing else text[:limit // 2]},
                                  ensure_ascii=False)
                size = len(text.encode())
            return {**head, "redaction": json.dumps({"status": findings.status(),
                                                     "kinds": findings.kinds()}),
                    "body": text, "bytes": size, "truncated": truncated,
                    **({"_again": missing} if missing else {})}
        return make

    def _write(self, row) -> None:
        if row is None:
            return
        def failed(e: Exception) -> None:
            self.errors += 1
            self.last_error = f"{type(e).__name__}: {e}"[:300]
            log.warning("training capture write failed: %s", e)
        try:
            self.store.insert_later(row, failed)
        except Exception as e:                                    # noqa: BLE001
            failed(e)

    # -- hooks -----------------------------------------------------------------------

    def record_received(self, body: dict, dialect: str) -> None:
        if _received.get() or not self.wanted():
            return
        _received.set(True)
        keep = {k: body.get(k) for k in body if k not in ("api_key",)}
        row = ("received", {"dialect": dialect, "request": keep},
               dict(stream=1 if body.get("stream", dialect == "ollama") else 0,
                    status="received", model=str(body.get("model") or ""), ts=time.time()))
        cfg = self.cfg
        if cfg.backends or cfg.exclude_backends or cfg.personas or cfg.exclude_personas:
            # Held until a backend call the switches allow starts: the backend and
            # the routed persona are not known yet, and a request whose only calls
            # are filtered out leaves no orphan `received` behind.
            _pending.set([row])           # a list: shared by reference with child tasks
            return
        self._write(self._row(row[0], row[1], **row[2]))

    @staticmethod
    def _persona() -> str:
        from . import request_context
        return (request_context.route() or {}).get("persona") or ""

    def begin_call(self, backend: str = "", persona: Optional[str] = None,
                   purpose: Optional[str] = None) -> Optional[dict]:
        """Start one backend call record (None when not capturing this call).
        `purpose` overrides the context's (capture.purpose())."""
        tok = _purpose.set(purpose) if purpose else None
        try:
            if not self.wanted():
                return None
            persona = self._persona() if persona is None else persona
            if not self.allowed(backend, persona):
                return None
            pend = _pending.get()
            if pend:
                row = pend.pop(0)         # popped in place: a sibling task's call won't repeat it
                self._write(self._row(row[0], row[1], **row[2]))
            n = _attempt.get() + 1
            _attempt.set(n)
            return {"attempt": n, "t0": time.time(), "purpose": current_purpose()}
        finally:
            if tok is not None:
                _purpose.reset(tok)

    def record_event(self, kind: str, body: dict, *, purpose: str, backend: str = "",
                     model: str = "", status: str = "ok", persona: Optional[str] = None,
                     stream: bool = False) -> bool:
        """One self-contained record that is not a pool call: an external
        agent's task (`agent_run`) or a media job (`media_job`). Same switches
        and redaction as a backend call. True when written."""
        tok = _purpose.set(purpose)
        try:
            if not self.wanted():
                return False
            persona = self._persona() if persona is None else persona
            if not self.allowed(backend, persona):
                return False
            row = self._row(kind, body, backend=backend, model=model, status=status,
                            stream=1 if stream else 0, reconstruction="n/a",
                            **({"persona": persona} if persona else {}))
            self._write(row)
            return row is not None
        finally:
            _purpose.reset(tok)

    def finish_call(self, tok: Optional[dict], *, model: str, backend: str, messages: list,
                    tools: Any, settings: dict, result: Any = None, error: str = "",
                    stream: bool = False, reconstruction: str = "", status: str = "ok",
                    stream_acc: Optional[dict] = None) -> None:
        if tok is None:
            return
        out: dict[str, Any] = {}
        if result is not None:
            out = {"content": result.content, "tool_calls": result.tool_calls,
                   "reasoning": getattr(result, "thinking", "") or "",
                   "finish_reason": result.finish_reason,
                   "usage": {"prompt_tokens": result.prompt_tokens,
                             "completion_tokens": result.completion_tokens,
                             "cached_tokens": getattr(result, "cached_tokens", 0)}}
        elif stream_acc is not None:
            out = {"content": stream_acc.get("content", ""),
                   "tool_calls": stream_acc.get("tool_calls") or [],
                   "reasoning": stream_acc.get("thinking", ""),
                   "finish_reason": stream_acc.get("finish_reason") or "",
                   "usage": {"prompt_tokens": stream_acc.get("pt", 0),
                             "completion_tokens": stream_acc.get("ct", 0),
                             "cached_tokens": stream_acc.get("cached", 0)}}
        # each turn as it was written: past work that the router put in front of a question
        # (precedent.py) was for the model, and would come back as "what was asked"
        messages = turns.all_as_written(messages)
        body = {"request": {"model": model, "messages": messages, "tools": tools,
                            "settings": {k: v for k, v in settings.items() if v is not None}},
                "response": out, "error": error[:2000] if error else "",
                "duration_ms": int((time.time() - tok["t0"]) * 1000),
                "reasoning_field": "response.reasoning (exclude from default training exports)"}
        extra = {"purpose": tok["purpose"]} if tok.get("purpose") else {}
        self._write(self._row("backend_call", body, attempt=tok["attempt"], backend=backend,
                              model=model, stream=1 if stream else 0, status=status,
                              reconstruction=reconstruction or ("n/a" if not stream else ""),
                              **extra))

    # -- reading ----------------------------------------------------------------------

    def records(self, after_id: int = 0, limit: int = 200, project: str = "", *,
                backend: str = "", persona: str = "", kind: str = "", since: float = 0.0,
                db=None, purpose: str = "", projects: Optional[list] = None) -> list[dict]:
        """Oldest first after `after_id`, without private work (client_auth.private: only
        the archive has it). `projects`: only theirs. With `db` (the router database) each
        row also carries `quality`: request outcome, feedback, perf and the
        coordinator's labels (training_quality.attach)."""
        from .client_auth import PRIVATE_SQL
        marks = lambda v: ",".join("?" * len(v))                  # noqa: E731
        # v0.181.430: they end before the first one that is still to be cleaned once more
        q = f"SELECT * FROM capture_records WHERE id > ? AND NOT {PRIVATE_SQL}{BEFORE_UNCLEAN}"
        args: list = [after_id]
        if projects is not None:
            q += f" AND project_id IN ({marks(projects)})"
            args += projects
        for col, v in (("project_id", project), ("backend", backend), ("persona", persona),
                       ("kind", kind)):
            if v:
                q += f" AND {col} = ?"
                args.append(v)
        if purpose:
            # rows written before v0.153.0 have no purpose: they were all agent turns
            q += " AND COALESCE(NULLIF(purpose, ''), 'agent_turn') = ?"
            args.append(purpose)
        if since:
            q += " AND ts >= ?"
            args.append(since)
        q += " ORDER BY id LIMIT ?"
        args.append(max(1, min(1000, limit)))
        rows = self.store.ro_query(q, args)
        for r in rows:
            try:
                r["body"] = self.store.unpack_body(r["body"])
            except Exception as e:                                # noqa: BLE001
                # v0.181.372: the page shows the other records, and this one as unreadable
                r["body"], r["unpack_error"] = {}, f"{type(e).__name__}: {e}"[:200]
            r["redaction"] = json.loads(r["redaction"] or "{}")
            r["purpose"] = r.get("purpose") or DEFAULT_PURPOSE
        if db is not None:
            from . import training_quality
            training_quality.attach(db, rows)
        return rows

    def counts_today(self) -> dict:
        """Backend calls captured since local midnight, by backend and persona."""
        lt = time.localtime()
        midnight = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
        out: dict = {"since": midnight, "backends": {}, "personas": {}, "purposes": {},
                     "total": 0}
        for col, key in (("backend", "backends"), ("persona", "personas")):
            for r in self.store.ro_query(
                    f"SELECT {col} AS k, COUNT(*) AS n FROM capture_records "
                    f"WHERE kind='backend_call' AND ts >= ? GROUP BY {col}", (midnight,)):
                out[key][r["k"] or ""] = r["n"]
        # every record that stands for a model call or a job (not `received`)
        for r in self.store.ro_query(
                "SELECT COALESCE(NULLIF(purpose, ''), 'agent_turn') AS k, COUNT(*) AS n "
                "FROM capture_records WHERE kind != 'received' AND ts >= ? GROUP BY k",
                (midnight,)):
            out["purposes"][r["k"]] = r["n"]
        out["total"] = sum(out["backends"].values())
        return out

    COUNTS_FRESH_SECONDS = 300

    def _count(self) -> dict:
        """Records per project and kind. Reads every record (SUM(truncated) sits behind
        the body column), so it takes as long as the store is big: tens of seconds."""
        t0 = time.monotonic()
        rows = self.store.ro_query(
            "SELECT project_id, kind, COUNT(*) AS n, SUM(truncated) AS truncated, "
            "SUM(CASE WHEN redaction LIKE '%\"redacted\"%' THEN 1 ELSE 0 END) AS redacted, "
            "MAX(ts) AS last_ts FROM capture_records GROUP BY project_id, kind")
        self._counts = {"counts": rows, "today": self.counts_today(), "at": time.time(),
                        "took": time.monotonic() - t0}
        return self._counts

    def _count_in_background(self) -> Optional[threading.Thread]:
        if self._counting:
            return self._counter
        self._counting = True

        def run():
            try:
                self._count()
            except Exception as e:                                # noqa: BLE001
                self.last_error = f"counting records: {e}"[:300]
            finally:
                self._counting = False
        self._counter = threading.Thread(target=run, name="foundry-capture-counts", daemon=True)
        self._counter.start()
        return self._counter

    def status(self, wait: bool = True) -> dict:
        """`wait=False` (the admin page, called off the event loop) gives a recount a
        second and a half. A small store is always counted fresh. A large one returns
        its last counts with their age, recounted in the background when they are older
        than five minutes; `counts_pending` says no counts exist yet."""
        cfg = self.cfg
        out = {"enabled": bool(cfg and cfg.enabled), "projects": list(cfg.projects or []),
               "exclude_projects": list(cfg.exclude_projects or []),
               "include_unbound": bool(cfg.include_unbound), "retention_days": cfg.retention_days,
               "backends": list(cfg.backends or []),
               "exclude_backends": list(cfg.exclude_backends or []),
               "personas": list(cfg.personas or []),
               "exclude_personas": list(cfg.exclude_personas or []),
               "purposes": list(getattr(cfg, "purposes", None) or []),
               "exclude_purposes": list(getattr(cfg, "exclude_purposes", None) or []),
               "operator_chat": bool(getattr(cfg, "operator_chat", False)),
               "known_purposes": list(PURPOSES), "max_body_bytes": cfg.max_body_bytes,
               "boundary": BOUNDARY, "errors": self.errors, "last_error": self.last_error}
        if self._store is not None or (cfg and cfg.enabled):
            try:
                c = self._count() if wait else self._counts
                if not wait and (c is None or c["took"] < 1.0
                                 or time.time() - c["at"] > self.COUNTS_FRESH_SECONDS):
                    t = self._count_in_background()
                    if t is not None:
                        t.join(1.5)
                    c = self._counts
                if c is not None:
                    out["counts"], out["today"], out["counts_at"] = c["counts"], c["today"], c["at"]
                out["counts_pending"] = c is None
                out["store"] = str(self.store.path)
                out["store_bytes"] = self.store.size_bytes()
                out["compaction"] = dict(self.store.compaction)
                out["packed_through"] = int(self.store._meta("packed_through") or 0)
            except Exception as e:                                # noqa: BLE001
                out["store_error"] = str(e)[:200]
        return out


def reset_request() -> None:
    """A new HTTP request: decide afresh whether to capture it."""
    _decision.set(None)
    _received.set(False)
    _attempt.set(0)
    _unbound.set(False)
    _pending.set(None)


def stream_accumulator() -> dict:
    return {"content": "", "thinking": "", "tool_calls": [], "finish_reason": "", "pt": 0,
            "ct": 0, "cached": 0, "done": False}


def accumulate(acc: dict, chunk: dict) -> None:
    if chunk.get("content"):
        acc["content"] += chunk["content"]
    if chunk.get("thinking"):
        acc["thinking"] += chunk["thinking"]
    if chunk.get("tool_calls"):
        acc["tool_calls"].extend(chunk["tool_calls"])
    if chunk.get("done"):
        acc["done"] = True
        acc["finish_reason"] = chunk.get("finish_reason") or chunk.get("done_reason") or ""
        acc["pt"] = chunk.get("prompt_tokens") or 0
        acc["ct"] = chunk.get("completion_tokens") or 0
        acc["cached"] = chunk.get("cached_tokens") or 0
