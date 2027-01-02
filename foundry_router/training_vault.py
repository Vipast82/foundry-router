"""Append-only training archive and the gates every prune goes through (v0.181.297).

The owner's rule: nothing that could be training data is deleted or rewritten on
the router unless an untouched copy of it is on the archive (TrueNAS: an SMB
share, or a folder such as an NFS export mounted on the host) AND that copy was
read back and matched. Before this release the hourly prunes (capture records at
30 days, media jobs, control-center transcripts, interventions and the other log
tables) deleted rows with no copy anywhere, and the archive was a rolling mirror
that kept only what was still on the router.

Layout on the archive (under the configured destination):

    .foundry-archive.json                          this archive's identity (a uuid)
    raw/<kind>/<yyyy>/<mm>/<segment>.jsonl.gz      one JSON line per row
    raw/<kind>/<yyyy>/<mm>/<segment>.files/...     files that belong to a segment (media)
    MANIFEST.jsonl                                 one line per archived object

    kinds: capture        capture records, message text put back in (not blob references)
           capture-blobs  message text no remaining record uses, before the clean-up drops it
           media          media_jobs rows, with the job's files beside the segment
           router-<table> a router table retention prunes (interventions, cc_parts, ...)

The identity marker is written only when the owner presses "Initialise this
archive" (POST /admin/api/training/archive/init), or for an archive Foundry
already wrote to before this release (it has ARCHIVE.json). A destination with no
marker counts as not set up, so an unmounted mount point (an empty local folder)
never receives copies that are then trusted. The router's index of what is
archived (`archive_segments`, `archive_keys`) carries the archive id, and only
entries for the archive the destination names now count.

A segment is written to a temporary name, read back from the archive and hashed
(sha256, byte count and, for .jsonl.gz, the number of lines), and only then
renamed to its final name, which must not exist yet. Foundry never changes an archived
file, except when you press "Write them again" (archive_rewrite.py): then a file that
holds a secret is written once more under a new name without it, and the older one goes
when the new one was read back. The manifest line is appended after the rename, and only then
is the segment recorded in the index. Every line goes through the capture
redactor (the router's secrets and the usual key patterns) before it is written.

A prune deletes only rows a recorded segment covers: capture records by their
record_uid, a router table's rows only while they still read exactly as they were
archived (each row's line is hashed). When no archive is set, it cannot be
reached or it is not initialised, nothing is deleted (data waits on the router),
an Event is logged and an alert raised - unless the owner switched
`data_retention.prune_without_archive` on (default off). That switch changes nothing
while the archive waits because not every secret is known (the secret store is locked)
or rows are cleaned once more (clean_again.py): then nothing is deleted at all.

Operational tables (UNGATED_TABLES: samples, metrics, caches) are not training
material and prune as before.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import logging
import re
import threading
import time
import uuid
import zlib
from pathlib import Path
from typing import Iterable, Optional

log = logging.getLogger(__name__)

SEG_ROWS = 2000                    # rows of a router table per segment
SEG_BYTES = 32 * 1024 * 1024       # uncompressed JSON per segment (held in memory)
SEG_MIN_ROWS = 500                 # a smaller remainder waits for more rows ...
SEG_MIN_AGE = 24 * 3600            # ... unless this kind's last segment is older than this
CAPTURE_PAGE = 200                 # capture records per segment at most
CAPTURE_BYTES = 32 * 1024 * 1024   # and at most this much body per segment
MEDIA_JOBS = 20                    # media jobs per segment
SLICE = 2000                       # most rowids read per step while walking a router table
SLICE_FIRST = 200
SLICE_MIN = 25
SLICE_BYTES = 8 * 1024 * 1024      # a slice that read more than this is made smaller
SLICE_SLOW = 0.2                   # seconds; as Database.delete_in_steps
SLICE_FAST = 0.03
HOLD_PROBE = 200                   # rows looked at to tell whether a held table has old rows
CHUNK = 4 * 1024 * 1024
RID = "_vault_rowid_"
MANIFEST = "MANIFEST.jsonl"
MARKER = ".foundry-archive.json"
LEGACY = "ARCHIVE.json"            # written by every archive run since v0.181.147
KIND = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,80}$")
HELD_KEY = "training:prune_held"
FAIL_KEY = "training:prune_failed"
MEDIA_CAP_KEY = "training:media_cap_held"
OPEN_KV = "training_vault.open_alerts"
SIDE_KV = "training_vault.side_pass"
SIDE_FRESH = 3 * 3600
ID_KV = "training_vault.archive_id"

# not training material: they prune by age as before (decision 2026-12-12)
UNGATED_TABLES = frozenset({"perf_samples", "server_samples", "semantic_cache",
                            "claude_usage_log", "event_log"})

_manifest_lock = threading.Lock()

INDEX = [
    """CREATE TABLE IF NOT EXISTS archive_segments (
      archive_id TEXT, path TEXT, kind TEXT, sha256 TEXT, bytes INTEGER, rows INTEGER,
      id_lo INTEGER, id_hi INTEGER, ids TEXT, created REAL, verified_at REAL, extra TEXT,
      PRIMARY KEY (archive_id, path))""",
    "CREATE INDEX IF NOT EXISTS idx_archive_segments_kind ON archive_segments(archive_id, kind, "
    "id_lo, id_hi)",
    """CREATE TABLE IF NOT EXISTS archive_keys (
      archive_id TEXT, kind TEXT, key TEXT, path TEXT,
      PRIMARY KEY (archive_id, kind, key, path))""",
]


def _hide(dest, text) -> str:
    from .training_archive import no_address
    return no_address(dest, text)


class VaultError(RuntimeError):
    """A copy could not be written or did not read back the same; nothing is deleted."""


def ensure_index(db) -> None:
    """Create the index tables. A table from a build before the archive id existed is
    renamed aside (never dropped) and a new one made."""
    for name in ("archive_segments", "archive_keys"):
        try:
            cols = {r["name"] for r in db.query(f"PRAGMA table_info({name})")}
        except Exception:                                         # noqa: BLE001
            cols = set()
        if cols and "archive_id" not in cols:
            db.execute(f"ALTER TABLE {name} RENAME TO {name}_pre_id_{int(time.time())}")
    for sql in INDEX:
        db.execute(sql)


# -- encoding ------------------------------------------------------------------------------

def _enc(v):
    if isinstance(v, (bytes, bytearray, memoryview)):
        return {"$b64": base64.b64encode(bytes(v)).decode("ascii")}
    return str(v)


def line_of(obj) -> str:
    """One row as one JSON line, the same text every time for the same row."""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      default=_enc)


def _plain(obj):
    """bytes -> {"$b64"} so the redactor sees only JSON types."""
    if isinstance(obj, dict):
        return {k: _plain(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_plain(v) for v in obj]
    if isinstance(obj, (bytes, bytearray, memoryview)):
        return _enc(obj)
    return obj


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def ranges(ids: Iterable[int]) -> str:
    """[1,2,3,7,9,10] -> "1-3,7,9-10"."""
    out, run = [], None
    for i in sorted({int(x) for x in ids}):
        if run and i == run[1] + 1:
            run[1] = i
            continue
        if run:
            out.append(f"{run[0]}-{run[1]}" if run[1] != run[0] else str(run[0]))
        run = [i, i]
    if run:
        out.append(f"{run[0]}-{run[1]}" if run[1] != run[0] else str(run[0]))
    return ",".join(out)


def unranges(text: str) -> list:
    out = []
    for part in (text or "").split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:                                  # rowids are never negative
            a, b = part.split("-", 1)
            out.extend(range(int(a), int(b) + 1))
        else:
            out.append(int(part))
    return out


def sha_file(path: Path) -> tuple:
    h, n = hashlib.sha256(), 0
    with open(path, "rb") as f:
        while True:
            b = f.read(CHUNK)
            if not b:
                break
            h.update(b)
            n += len(b)
    return h.hexdigest(), n


def read_back(dest, rel: str, gz: bool = False, inner: Optional[dict] = None) -> tuple:
    """(sha256, bytes, lines) of a file as the archive returns it. `lines` is the
    number of JSON lines inside a .gz (None otherwise, or when it does not inflate).
    `inner` (v0.181.414) gets the sha256 and the bytes of what is inside the .gz."""
    h, n = hashlib.sha256(), 0
    z = zlib.decompressobj(16 + zlib.MAX_WBITS) if gz else None
    lines, ok = 0, gz
    ih, size = hashlib.sha256(), 0

    def unpacked(b: bytes) -> int:
        nonlocal size
        if inner is not None:
            ih.update(b)
            size += len(b)
        return b.count(b"\n")
    with dest.open_read(rel) as f:
        while True:
            b = f.read(CHUNK)
            if not b:
                break
            h.update(b)
            n += len(b)
            if ok:
                try:
                    lines += unpacked(z.decompress(b))
                except zlib.error:
                    ok = False
    if ok:
        try:
            lines += unpacked(z.flush())
            ok = z.eof and not z.unused_data
        except zlib.error:
            ok = False
    if inner is not None:
        inner.update(sha256=ih.hexdigest() if ok else "", bytes=size)
    return h.hexdigest(), n, (lines if ok else None)


def pack(local: Path, to: Path) -> tuple:
    """`local` gzipped into `to`; (sha256, bytes) of what went in."""
    h, n = hashlib.sha256(), 0
    with open(local, "rb") as f, open(to, "wb") as raw, \
            gzip.GzipFile(filename="", fileobj=raw, mode="wb", compresslevel=6, mtime=0) as gz:
        while True:
            b = f.read(CHUNK)
            if not b:
                break
            h.update(b)
            n += len(b)
            gz.write(b)
    return h.hexdigest(), n


def _ends_with_newline(dest, rel: str) -> bool:
    """True when `rel` is missing, empty or ends with a newline."""
    size = dest.size(rel)
    if not size:
        return True
    with dest.open_read(rel) as f:
        try:
            f.seek(size - 1)
            last = f.read(1)
        except Exception:                                         # noqa: BLE001
            data = f.read()
            last = data[-1:]
    return last == b"\n"


def _version() -> str:
    try:
        from . import __version__
        return __version__
    except Exception:                                             # noqa: BLE001
        return ""


# -- the archive's identity -----------------------------------------------------------------

def archive_id(dest) -> Optional[str]:
    """The id in the destination's marker file, None when there is none."""
    try:
        if not dest.exists(MARKER):
            return None
        with dest.open_read(MARKER) as f:
            d = json.loads(f.read().decode("utf-8"))
        aid = str(d.get("id") or "").strip()
        return aid or None
    except Exception:                                             # noqa: BLE001
        return None


def init_archive(dest, tmp_dir: Path, note: str = "") -> dict:
    """Write the marker (never over an existing one). {"id", "created": bool}."""
    have = archive_id(dest)
    if have:
        return {"id": have, "created": False}
    aid = uuid.uuid4().hex
    body = json.dumps({"id": aid, "created": time.time(), "by": "foundry-router",
                       "router_version": _version(), "note": note,
                       "rule": "Foundry never changes an archived file, except when its owner has "
                               "older files cleaned again"},
                      indent=2) + "\n"
    tmp_dir = Path(tmp_dir)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    local = tmp_dir / f"marker-{aid}.json"
    local.write_text(body, encoding="utf-8")
    part = f"{MARKER}.{aid[:8]}.part"
    try:
        dest.write_file(local, part)
        dest.rename_new(part, MARKER)
    except FileExistsError:
        dest.remove(part)
        return {"id": archive_id(dest), "created": False}
    finally:
        try:
            local.unlink()
        except OSError:
            pass
    got = archive_id(dest)
    if got != aid:
        raise VaultError("the archive marker did not read back")
    return {"id": aid, "created": True}


def current_id(dest, db=None, tmp_dir: Optional[Path] = None) -> tuple:
    """(archive id or None, why not). An archive Foundry wrote to before this release
    (ARCHIVE.json there, no marker) gets its marker now; any other destination without
    one is not set up until the owner initialises it."""
    aid = archive_id(dest)
    if aid:
        _remember(db, aid)
        return aid, ""
    try:
        legacy = dest.exists(LEGACY)
    except Exception:                                             # noqa: BLE001
        legacy = False
    if legacy and tmp_dir is not None:
        try:
            got = init_archive(dest, tmp_dir, note="marked on first use: ARCHIVE.json was there")
            _remember(db, got["id"])
            if db is not None and got.get("created"):
                db.log_event("info", "training", f"training archive marked as {got['id']} "
                                                 "(an archive written before v0.181.297)")
            return got["id"], ""
        except Exception as e:                                    # noqa: BLE001
            return None, f"the archive marker could not be written: {type(e).__name__}: {e}"
    return None, ("the archive is not initialised (no .foundry-archive.json): check the share or "
                  "folder is really mounted, then press 'Initialise this archive' on "
                  "Logs -> Training -> Archive")


def _remember(db, aid: str) -> None:
    if db is None:
        return
    try:
        if db.kv_get(ID_KV) != aid:
            db.kv_set(ID_KV, aid)
    except Exception:                                             # noqa: BLE001
        pass


def remembered_id(db) -> str:
    try:
        return db.kv_get(ID_KV) or ""
    except Exception:                                             # noqa: BLE001
        return ""


# -- the vault -----------------------------------------------------------------------------

class Vault:
    """Writes verified, never-overwritten objects to one archive destination and
    keeps the router's index of what is there."""

    def __init__(self, dest, db, tmp_dir: Path, archive: str, version: str = "", redact=None):
        if not archive:
            raise VaultError("no archive id: the archive is not initialised")
        self.dest, self.db, self.archive = dest, db, archive
        self.tmp = Path(tmp_dir)
        self.version = version or _version()
        self.redact = redact or (lambda o: o)
        self.cleans = redact is not None
        ensure_index(db)

    # files ----------------------------------------------------------------------------
    def put_file(self, local: Path, rel: str, gz_lines: Optional[int] = None,
                 inside: Optional[tuple] = None) -> dict:
        """Upload `local` to `rel`: temporary name, read back and compare, rename. The
        final name must not exist (never overwritten). `inside` = (sha256, bytes) of what
        the .gz holds: compared too, unpacked from what the archive returned (v0.181.414)."""
        local = Path(local)
        if self.dest.exists(rel):
            raise VaultError(f"{rel} is already on the archive; it is never overwritten")
        sha, n = sha_file(local)
        part = f"{rel}.{uuid.uuid4().hex[:8]}.part"
        try:
            self.dest.write_file(local, part)
            got: Optional[dict] = {} if inside is not None else None
            rsha, rn, rlines = read_back(self.dest, part, gz=gz_lines is not None or got is not None, inner=got)
        except Exception as e:                                    # noqa: BLE001
            self.dest.remove(part)
            raise VaultError(f"{rel}: {type(e).__name__}: {_hide(self.dest, e)[:200]}") from e
        if (rsha, rn) != (sha, n) or (gz_lines is not None and rlines != gz_lines):
            self.dest.remove(part)
            raise VaultError(f"{rel}: the copy read back from the archive differs "
                             f"({rn} bytes, sha256 {rsha[:12]}, lines {rlines}; expected {n} bytes, "
                             f"sha256 {sha[:12]}, lines {gz_lines})")
        if inside is not None and (got["sha256"], got["bytes"]) != tuple(inside):
            self.dest.remove(part)
            raise VaultError(f"{rel}: what the copy on the archive unpacks to is not the file it was made of")
        try:
            self.dest.rename_new(part, rel)
        except Exception as e:                                    # noqa: BLE001
            self.dest.remove(part)
            raise VaultError(f"{rel}: could not be put in place: {type(e).__name__}: {_hide(self.dest, e)}") from e
        if self.dest.size(rel) != n:
            raise VaultError(f"{rel}: not found at its final name after the rename")
        return {"path": rel, "sha256": sha, "bytes": n}

    def record(self, entry: dict, ids_text: str = "", keys: Iterable[str] = ()) -> None:
        """MANIFEST.jsonl first, then the router's index. A segment the manifest does
        not list is never trusted by a prune."""
        entry = {**entry, "archive_id": self.archive}
        line = json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n"
        try:
            with _manifest_lock:
                # a line cut short by a failed append must not swallow the next one
                if not _ends_with_newline(self.dest, MANIFEST):
                    line = "\n" + line
                self.dest.append_text(MANIFEST, line)
        except Exception as e:                                    # noqa: BLE001
            raise VaultError(f"{MANIFEST}: {type(e).__name__}: {_hide(self.dest, e)[:200]}") from e
        extra = {k: v for k, v in entry.items() if k not in (
            "path", "kind", "sha256", "bytes", "rows", "id_lo", "id_hi", "created", "verified_at",
            "archive_id")}
        self.db.execute(
            "INSERT OR REPLACE INTO archive_segments (archive_id, path, kind, sha256, bytes, rows, "
            "id_lo, id_hi, ids, created, verified_at, extra) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (self.archive, entry["path"], entry["kind"], entry["sha256"], entry["bytes"],
             entry.get("rows"), entry.get("id_lo"), entry.get("id_hi"), ids_text, entry["created"],
             entry["verified_at"], json.dumps(extra, ensure_ascii=False, default=str)))
        for k in keys:
            self.db.execute("INSERT OR IGNORE INTO archive_keys (archive_id, kind, key, path) "
                            "VALUES (?,?,?,?)", (self.archive, entry["kind"], str(k), entry["path"]))

    def put_object(self, local: Path, rel: str, kind: str, extra: Optional[dict] = None,
                   keys: Iterable[str] = (), inside: Optional[tuple] = None) -> dict:
        """One file (a dataset file, a store snapshot), verified and listed in the manifest."""
        got = self.put_file(local, rel, inside=inside)
        entry = {**got, "kind": kind, "created": time.time(), "verified_at": time.time(),
                 "router_version": self.version, **(extra or {})}
        self.record(entry, keys=keys)
        return entry

    # segments -----------------------------------------------------------------------------
    def write_segment(self, kind: str, lines: Iterable[str], ids: Optional[list] = None,
                      keys: Optional[list] = None, files: Iterable[tuple] = (),
                      extra: Optional[dict] = None) -> dict:
        """One append-only segment: `lines` (JSON text, no newline) gzipped, the
        `files` [(local path, name)] beside it, all verified, then listed."""
        if not KIND.match(kind or ""):
            raise ValueError(f"bad segment kind {kind!r}")
        now = time.time()
        t = time.gmtime(now)
        ints = sorted(int(i) for i in ids) if ids else []
        lo, hi = (ints[0], ints[-1]) if ints else (None, None)
        seg = f"{int(now)}-" + (f"{lo}-{hi}-" if ints else "") + uuid.uuid4().hex[:8]
        base = f"raw/{kind}/{t.tm_year:04d}/{t.tm_mon:02d}/{seg}"
        self.tmp.mkdir(parents=True, exist_ok=True)
        local = self.tmp / f"{kind}-{seg}.jsonl.gz"
        try:
            got_files = [self.put_file(Path(p), f"{base}.files/{name}") for p, name in files]
            rows = 0
            with open(local, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as gz:
                for ln in lines:
                    gz.write(ln.encode("utf-8") + b"\n")
                    rows += 1
            if rows == 0 and not got_files:
                raise VaultError("an empty segment is not written")
            got = self.put_file(local, base + ".jsonl.gz", gz_lines=rows)
        finally:
            try:
                local.unlink()
            except OSError:
                pass
        entry = {**got, "kind": kind, "rows": rows, "id_lo": lo, "id_hi": hi,
                 "created": now, "verified_at": time.time(), "router_version": self.version,
                 **({"keys": len(keys)} if keys else {}),
                 **({"files": got_files} if got_files else {}), **self._rules(), **(extra or {})}
        self.record(entry, ranges(ints) if ints else "", keys or ())
        return entry

    def _rules(self) -> dict:
        """The number of the rules its lines were cleaned with (archive_rewrite.py need not read it again)."""
        if not self.cleans:
            return {}
        from foundry_training.redact import RULES
        return {"rules": RULES}

    # what is covered ------------------------------------------------------------------------
    def covered(self, kind: str, ids: Iterable[int]) -> set:
        want = {int(i) for i in ids}
        if not want:
            return set()
        out: set = set()
        for r in self.db.query("SELECT ids FROM archive_segments WHERE archive_id=? AND kind=? AND "
                               "id_lo<=? AND id_hi>=?", (self.archive, kind, max(want), min(want))):
            out |= want.intersection(unranges(r["ids"] or ""))
        return out

    def covered_keys(self, kind: str, keys: Iterable[str]) -> set:
        keys = [str(k) for k in keys]
        out: set = set()
        for i in range(0, len(keys), 400):
            chunk = keys[i:i + 400]
            out |= {r["key"] for r in self.db.query(
                f"SELECT DISTINCT key FROM archive_keys WHERE archive_id=? AND kind=? AND key IN "
                f"({','.join('?' * len(chunk))})", (self.archive, kind, *chunk))}
        return out

    def has(self, path: str) -> Optional[dict]:
        return self.db.query_one("SELECT * FROM archive_segments WHERE archive_id=? AND path=?",
                                 (self.archive, path))

    def last_segment(self, kind: str) -> float:
        r = self.db.query_one("SELECT MAX(created) AS t FROM archive_segments WHERE archive_id=? "
                              "AND kind=?", (self.archive, kind))
        return float((r or {}).get("t") or 0)


def index_rows(db, kind: str = "", limit: int = 0, archive: str = "") -> list:
    """The router's index of verified objects (for status pages and tests)."""
    try:
        ensure_index(db)
        where, args = [], []
        if kind:
            where.append("kind=?")
            args.append(kind)
        if archive:
            where.append("archive_id=?")
            args.append(archive)
        q = ("SELECT * FROM archive_segments" + (" WHERE " + " AND ".join(where) if where else "")
             + " ORDER BY created")
        if limit:
            q += " LIMIT ?"
            args.append(int(limit))
        return db.query(q, tuple(args))
    except Exception:                                             # noqa: BLE001
        return []


def tmp_dir(svc) -> Path:
    return Path(getattr(svc.capture, "data_dir", ".")) / "training" / "archive-tmp"


def known_secrets(svc) -> set:
    """Every secret the router knows, to take out of training data. SecretsUnknown when they
    cannot be read, a locked secret store that holds some included: what asks then waits."""
    from foundry_training.redact import SecretsUnknown, known_from
    store = getattr(svc, "secret_store", None)
    known = known_from(getattr(getattr(svc, "capture", None), "secrets_fn", None))
    if known.missing or store is not None and known_from(store.unread):
        raise SecretsUnknown(known.missing or "the secret store is locked (Access, Secrets)")
    return known


def waits(svc) -> str:
    """Why nothing goes to the archive now, and so nothing is deleted; "" when it can: not every
    secret is known, or rows written meanwhile are still to be cleaned once more."""
    from foundry_training.redact import SecretsUnknown

    from . import clean_again
    try:
        known_secrets(svc)
    except SecretsUnknown as e:
        return str(e)
    return clean_again.why(svc)


def redactor(svc):
    """The capture redactor with the router's own secrets, as a function on objects. Without
    them (SecretsUnknown) nothing is archived: the rows wait and the page says why."""
    from foundry_training.redact import Redactor
    known = known_secrets(svc)
    domains = ()
    try:
        domains = tuple(getattr(svc.config_store.config.training_capture,
                                "allowed_email_domains", ()) or ())
    except Exception:                                             # noqa: BLE001
        pass
    r = Redactor(known, allowed_email_domains=domains)
    return lambda obj: r.obj(_plain(obj))[0]


# -- capture helpers --------------------------------------------------------------------------

def capture_line(store, row: dict, shas: set, redact=None) -> str:
    """A capture record with its message text put back in place of blob references.
    The blobs it used are added to `shas` only when the text was put back: a record
    whose text could not be read keeps its blobs unmarked, so the clean-up archives
    them on their own before it removes them."""
    row = dict(row)
    body = row.get("body")
    try:
        packed = json.loads(body or "{}")
        refs = store.blob_refs_deep(packed)
        row["body"] = store.blobs.unpack(packed)
        shas |= refs
    except Exception as e:                                        # noqa: BLE001
        row["body"] = None
        row["body_raw"] = body
        row["unpack_error"] = f"{type(e).__name__}: {str(e)[:200]}"
    obj = {"table": "capture_records", "row": row}
    return line_of(redact(obj) if redact else obj)


# -- the gate ---------------------------------------------------------------------------------

class Gate:
    """What one prune pass may delete. Built once per pass (it checks the archive
    once); `finish()` logs and raises or clears the alerts. Only the retention loop's
    gate (owner=True) raises and clears them; another pass (the control center's)
    leaves its result for that one, so a flaky share does not flip an alert."""

    def __init__(self, svc, dest=None, check: bool = True, owner: bool = True):
        self.svc = svc
        self.owner = owner
        self.held: dict = {}
        self.failed: dict = {}
        self.ok: dict = {}
        self.unsafe: dict = {}
        self.ungated: dict = {}
        self.media_cap: Optional[dict] = None
        self.vault: Optional[Vault] = None
        self.archive = self.waits = self._low = ""
        cfg = svc.config_store.config
        self.unsafe_ok = bool(getattr(getattr(cfg, "data_retention", None), "prune_without_archive",
                                      False))
        reason = ""
        try:
            self.waits = waits(svc)
        except Exception as e:                                    # noqa: BLE001
            self.waits = f"what is still to be cleaned cannot be read ({type(e).__name__})"
        try:
            if dest is None and not self.waits:
                from . import training_archive
                dest = training_archive.destination(svc)
            if self.waits:
                reason = self.waits
            elif dest is None:
                reason = "no archive destination is set"
            elif check:
                reason = dest.check()
            if not reason:
                aid, why = current_id(dest, svc.db, tmp_dir(svc))
                if aid:
                    self.archive = aid
                else:
                    reason = why
        except Exception as e:                                    # noqa: BLE001
            reason = f"{type(e).__name__}: {str(e)[:200]}"
        if not reason:
            try:
                self.vault = Vault(dest, svc.db, tmp_dir(svc), self.archive, redact=redactor(svc))
            except Exception as e:                                # noqa: BLE001
                from foundry_training.redact import SecretsUnknown
                reason = f"{type(e).__name__}: {str(e)[:200]}"
                if isinstance(e, SecretsUnknown):
                    reason = self.waits = str(e)
        # v0.181.430: what only waits is never deleted without a copy, whatever is switched on
        self.mode = "archive" if not reason else (
            "unsafe" if self.unsafe_ok and not self.waits else "hold")
        self.dest = dest
        self.reason = reason = _hide(dest, reason)
        self.not_initialised = "not initialised" in reason

    # bookkeeping ----------------------------------------------------------------------------
    def _hold(self, kind: str) -> None:
        self.held[kind] = self.held.get(kind, 0) + 1

    def _fail(self, kind: str, e: BaseException) -> None:
        text = _hide(self.dest, e)
        self.failed[kind] = f"{type(e).__name__}: {text}"[:500] if not isinstance(e, VaultError) else text[:500]
        log.warning("training archive: %s kept, its copy failed: %s", kind, text)

    def _ok(self, kind: str, n: int = 0) -> None:
        self.ok[kind] = self.ok.get(kind, 0) + int(n or 0)

    def _unsafe(self, kind: str, n: int) -> None:
        if n:
            self.unsafe[kind] = self.unsafe.get(kind, 0) + int(n)

    def summary(self) -> dict:
        return {"mode": self.mode, "reason": self.reason, "archive_id": self.archive,
                "deleted": dict(self.ok), "held": sorted(self.held), "failed": dict(self.failed),
                "deleted_without_archive": dict(self.unsafe), "ungated": dict(self.ungated),
                **({"waits": self.waits} if self.waits else {}),
                **({"media_cap": self.media_cap} if self.media_cap else {})}

    def _redact(self, obj):
        return self.vault.redact(obj) if self.vault is not None else obj

    # router tables --------------------------------------------------------------------------
    def table(self, db, table: str, where: str, params: Iterable = (), *, ordered: bool = False,
              kind: str = "") -> int:
        """DELETE FROM table WHERE <where>, for rows a verified segment holds."""
        kind = kind or f"router-{table}"
        params = tuple(params)
        try:
            if table in UNGATED_TABLES:
                n = db.delete_in_steps(table, where, params, ordered=ordered)
                if n:
                    self.ungated[table] = self.ungated.get(table, 0) + n
                return n
            if self.mode == "unsafe":
                n = db.delete_in_steps(table, where, params, ordered=ordered)
                self._unsafe(kind, n)
                return n
            if self.mode != "archive":
                if self._has_old(db, table, where, params):
                    self._hold(kind)
                return 0
            n = self._walk(db, table, where, params, ordered, kind)
        except Exception as e:                                    # noqa: BLE001
            self._fail(kind, e)
            return 0
        return n

    @staticmethod
    def _has_old(db, table: str, where: str, params: tuple) -> bool:
        """Whether the oldest rows (lowest rowids) include one the prune would take: a
        bounded look, never a scan of the table."""
        return bool(db.query_one(
            f"SELECT 1 AS x FROM {table} WHERE rowid IN (SELECT rowid FROM {table} ORDER BY rowid "
            f"LIMIT {HOLD_PROBE}) AND ({where}) LIMIT 1", params))

    def _walk(self, db, table, where, params, ordered, kind) -> int:
        lo = (db.query_one(f"SELECT MIN(rowid) AS a FROM {table}") or {}).get("a")
        if lo is None:
            self._ok(kind)
            return 0
        hi = (db.query_one(f"SELECT MAX(rowid) AS b FROM {table}") or {}).get("b")
        a, last = int(lo), int(hi if hi is not None else lo)
        off_loop = threading.current_thread() is not threading.main_thread()
        size = SLICE_FIRST
        buf: list = []
        nbytes = n = 0
        try:
            while a <= last:
                b = a + size
                t0 = time.monotonic()
                rows = db.query(f"SELECT rowid AS {RID}, * FROM {table} WHERE rowid >= ? AND "
                                f"rowid < ? AND ({where}) ORDER BY rowid", (a, b) + params)
                took = time.monotonic() - t0
                got = 0
                for r in rows:
                    rid = r.pop(RID)
                    obj = {"table": table, "rowid": rid, "row": r}
                    fp = _sha(line_of(obj))
                    ln = line_of(self._redact(obj))
                    buf.append((rid, fp, ln))
                    got += len(ln)
                    nbytes += len(ln)
                    if len(buf) >= SEG_ROWS or nbytes >= SEG_BYTES:
                        n += self._flush(db, table, where, params, kind, buf)
                        buf, nbytes = [], 0
                # the next slice is sized by how long this one held the database and how
                # much it read (v0.181.128: big rows held the lock for seconds)
                if took > SLICE_SLOW or got > SLICE_BYTES:
                    size = max(SLICE_MIN, size // 4)
                elif took < SLICE_FAST and got < SLICE_BYTES // 4:
                    size = min(SLICE, size * 2)
                if ordered and not rows and db.query_one(
                        f"SELECT 1 AS x FROM {table} WHERE rowid >= ? AND rowid < ? LIMIT 1", (a, b)):
                    break
                a = b
                if off_loop:
                    time.sleep(0.004)
            if buf:
                # a small remainder waits for more rows, unless this kind has not had a
                # segment for a day (thousands of tiny files a year otherwise)
                if len(buf) >= SEG_MIN_ROWS or \
                        time.time() - self.vault.last_segment(kind) > SEG_MIN_AGE:
                    n += self._flush(db, table, where, params, kind, buf)
        except Exception as e:                                    # noqa: BLE001
            self._fail(kind, e)
            return n
        self._ok(kind, n)
        return n

    def _flush(self, db, table, where, params, kind, buf) -> int:
        ids = [rid for rid, _, _ in buf]
        self.vault.write_segment(kind, (ln for _, _, ln in buf), ids=ids)
        fp = {rid: (f, _sha(ln)) for rid, f, ln in buf}
        n = 0
        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]
            rows = db.query(f"SELECT rowid AS {RID}, * FROM {table} WHERE rowid IN "
                            f"({','.join('?' * len(chunk))}) AND ({where})", tuple(chunk) + params)
            same = []
            for r in rows:
                rid = r.pop(RID)
                # a row changed since it was archived stays; the next pass archives it again. Not one
                # that only lost its secrets since (clean_again.py): its line on the archive had none
                obj = {"table": table, "rowid": rid, "row": r}
                if rid in fp and (fp[rid][0] == _sha(line_of(obj)) or
                                  fp[rid][1] == _sha(line_of(self._redact(obj)))):
                    same.append(rid)
            if same:
                n += db.execute_count(f"DELETE FROM {table} WHERE rowid IN "
                                      f"({','.join('?' * len(same))})", tuple(same))
        return n

    def _copy_waits(self) -> str:
        """Why the archive gets no new copy of the capture store until the owner has done something. Not on a
        low disk: what is pruned was read back from the archive first, so it goes on, and _log() says so."""
        from . import archive_rolling, storage
        why = archive_rolling.waits(self.svc.db, self.archive)
        self._low = storage.low_now(self.svc) if why else ""
        return "" if self._low else why

    # capture ----------------------------------------------------------------------------------
    def capture(self, store, days: int) -> int:
        """The capture prune: records older than `days`, after their copy is verified.
        Covered by record_uid, so a replaced or restored store (ids handed out again)
        never counts as archived. 0 days = keep forever."""
        days = int(days or 0)
        if days <= 0:
            return 0
        cut = time.time() - days * 86400
        kind = "capture"
        try:
            if self.mode == "unsafe":
                n = store.prune(days)
                self._unsafe(kind, n)
                return n
            if self.mode != "archive" or self._copy_waits():
                if store.ro_query("SELECT 1 AS x FROM capture_records WHERE ts < ? LIMIT 1", (cut,)):
                    self._hold(kind)
                return 0
        except Exception as e:                                    # noqa: BLE001
            self._fail(kind, e)
            return 0
        last = n = 0
        off_loop = threading.current_thread() is not threading.main_thread()
        try:
            while True:
                heads = store.ro_query("SELECT id, record_uid, bytes FROM capture_records WHERE "
                                       "ts < ? AND id > ? ORDER BY id LIMIT 500", (cut, last))
                if not heads:
                    break
                last = heads[-1]["id"]
                done_uids = self.vault.covered_keys(kind, [h["record_uid"] for h in heads
                                                           if h["record_uid"]])
                todo = [h for h in heads if not h["record_uid"] or h["record_uid"] not in done_uids]
                gone = [(h["id"], h["record_uid"]) for h in heads
                        if h["record_uid"] and h["record_uid"] in done_uids]
                # a segment is at most CAPTURE_PAGE records or CAPTURE_BYTES of body
                group: list = []
                size = 0
                for h in todo + [None]:
                    if h is not None and (not group or (len(group) < CAPTURE_PAGE and
                                                        size + int(h["bytes"] or 0) <= CAPTURE_BYTES)):
                        group.append(h)
                        size += int(h["bytes"] or 0)
                        continue
                    if group:
                        gone += self._capture_group(store, kind, group)
                    group, size = ([h], int(h["bytes"] or 0)) if h is not None else ([], 0)
                    if off_loop:
                        time.sleep(0.004)
                n += store.delete_records(gone, cut)
        except Exception as e:                                    # noqa: BLE001
            self._fail(kind, e)
            return n
        self._ok(kind, n)
        return n

    def _capture_group(self, store, kind: str, heads: list) -> list:
        ids = [h["id"] for h in heads]
        rows = store.ro_query(f"SELECT * FROM capture_records WHERE id IN "
                              f"({','.join('?' * len(ids))}) ORDER BY id", tuple(ids))
        shas: set = set()
        lines, keys, pairs = [], [], []
        for r in rows:
            ln = capture_line(store, r, shas, self._redact)
            # a record with no uid is keyed by its own text
            key = r.get("record_uid") or ("row:" + _sha(ln))
            if not r.get("record_uid") and self.vault.covered_keys(kind, [key]):
                pairs.append((r["id"], r.get("record_uid")))
                continue
            lines.append(ln)
            keys.append(key)
            pairs.append((r["id"], r.get("record_uid")))
        if lines:
            self.vault.write_segment(kind, lines, ids=[p[0] for p in pairs], keys=keys)
            store.mark_archived_blobs(shas)
        return pairs

    def archive_blobs(self, pairs: list) -> bool:
        """The clean-up's text no record uses any more, archived before it goes."""
        from . import training_alerts
        if self.vault is None:
            return False
        key = f"{FAIL_KEY}:capture-blobs"
        try:
            self.vault.write_segment("capture-blobs", (line_of(self._redact({"sha": s, "text": t}))
                                                       for s, t in pairs))
        except Exception as e:                                    # noqa: BLE001
            e = _hide(self.dest, e)
            log.warning("training archive: unused message text kept, its copy failed: %s", e)
            training_alerts.raise_(self.svc, key, "high",
                                   "Capture clean-up paused: archive copy failed",
                                   f"Message text no record uses any more is kept on the router "
                                   f"until its copy is verified on the archive. {e}")
            _open_add(self.svc, key)
            return False
        self._ok("capture-blobs", len(pairs))
        training_alerts.resolve(self.svc, key, "unused message text archived")
        _open_drop(self.svc, key)
        return True

    def sweep(self, store) -> dict:
        """Start the blob clean-up the way this gate allows (its own thread)."""
        why = self._copy_waits() if self.mode == "archive" else ""
        if why:
            self._hold("capture-blobs")
            return {"state": "held", "error": f"kept: the archive's copy of the capture store waits ({why})"}
        if self.mode == "archive":
            return store.sweep_start(only_archived=True, archive_orphans=self.archive_blobs)
        if self.mode == "unsafe":
            self._unsafe("capture-blobs", 1)
            return store.sweep_start()
        self._hold("capture-blobs")
        return {"state": "held", "error": "kept: " + (self.reason or "no verified archive copy")}

    # media --------------------------------------------------------------------------------------
    def media(self, media, rows: list) -> set:
        """Of these media_jobs rows (to be deleted with their files), the ids whose
        row and files are on the archive."""
        ids = [r["id"] for r in rows]
        if not ids:
            return set()
        if self.mode == "unsafe":
            self._unsafe("media", len(ids))
            return set(ids)
        if self.mode != "archive":
            self._hold("media")
            return set()
        done: set = set()
        try:
            done = self.vault.covered_keys("media", ids)
            todo = [r for r in rows if r["id"] not in done]
            for i in range(0, len(todo), MEDIA_JOBS):
                batch = todo[i:i + MEDIA_JOBS]
                files, lines = [], []
                for r in batch:
                    d = Path(media.dir) / str(r["id"])
                    names = []
                    if d.is_dir():
                        for p in sorted(d.rglob("*")):
                            if p.is_file():
                                name = f"{r['id']}/{p.relative_to(d).as_posix()}"
                                files.append((p, name))
                                names.append(name)
                    lines.append(line_of(self._redact({"table": "media_jobs", "row": dict(r),
                                                       "files": names})))
                self.vault.write_segment("media", lines, keys=[str(r["id"]) for r in batch],
                                         files=files)
                done |= {r["id"] for r in batch}
        except Exception as e:                                    # noqa: BLE001
            self._fail("media", e)
            return done
        self._ok("media", len(done))
        return done

    def note_media_cap(self, total: int, cap: int, kept: int) -> None:
        """The tool-output size cap could not free space: those jobs wait for a copy."""
        self.media_cap = {"bytes": int(total), "cap": int(cap), "jobs": int(kept)}

    # the end of a pass ---------------------------------------------------------------------------
    def finish(self) -> dict:
        svc = self.svc
        s = self.summary()
        try:
            self._log()
            if self.owner:
                self._alerts()
            else:
                svc.db.kv_set(SIDE_KV, json.dumps({"ts": time.time(), **s}, default=str))
        except Exception:                                         # noqa: BLE001
            log.exception("training prune gate: reporting failed")
        return s

    def _log(self) -> None:
        db = self.svc.db
        if self.mode == "hold" and self.held:
            kinds = ", ".join(sorted(self.held))
            db.log_event("warning", "training", (f"retention kept {kinds}: no verified archive copy "
                                                 f"({self.reason}); nothing is deleted until " +
                                                 ("then" if self.waits else "the archive is reachable"))[:300])
        for kind, err in self.failed.items():
            db.log_event("warning", "training", f"retention kept {kind}: its archive copy failed: {err}"[:300])
        done = {k: v for k, v in self.ok.items() if v}
        if done:
            db.log_event("info", "retention", "archived and pruned " + ", ".join(
                f"{k}: {v}" for k, v in sorted(done.items())))
        if self._low and done.get("capture"):
            db.log_event("warning", "training", (
                "the archive's copy of the capture store waits for you (Logs -> Training -> Archive), and retention went on all "
                f"the same, with what was read back from the archive, because the disk is low: {self._low}")[:300])
        if self.mode == "unsafe" and self.unsafe:
            db.log_event("warning", "training", (
                "pruned WITHOUT an archive copy (data_retention.prune_without_archive is on; "
                f"{self.reason}): " + ", ".join(f"{k}: {v}" for k, v in sorted(self.unsafe.items())))[:300])

    def _alerts(self) -> None:
        from . import training_alerts
        svc = self.svc
        side: dict = {}
        try:
            side = json.loads(svc.db.kv_get(SIDE_KV) or "{}")
            if time.time() - float(side.get("ts") or 0) > SIDE_FRESH:
                side = {}
        except Exception:                                         # noqa: BLE001
            side = {}
        held = set(self.held) | (set(side.get("held") or []) if side.get("mode") == "hold" else set())
        failed = {**(side.get("failed") or {}), **self.failed}
        reason = self.reason or side.get("reason") or ""
        if self.waits or side.get("waits"):
            pass                            # clean_again.py tells it, once, when it lasts a day
        elif held and (self.mode == "hold" or side.get("mode") == "hold"):
            kinds = ", ".join(sorted(held))
            uninit = self.not_initialised or "not initialised" in (side.get("reason") or "")
            title = ("Retention paused: the training archive is not initialised" if uninit else
                     "Retention paused: the training archive is not reachable")
            text = (f"Nothing was pruned from {kinds}: {reason}. Old rows stay on the router until their "
                    "copy is written and verified on the archive (Logs -> Training -> Archive). To prune "
                    "without a copy anyway, switch on 'prune without an archive copy' on Logs -> Data "
                    "(not recommended).")
            training_alerts.raise_(svc, HELD_KEY, "high", title, text)
            _open_add(svc, HELD_KEY)
        else:
            why = ("pruning without an archive copy (switched on)" if self.mode == "unsafe"
                   else "the training archive is reachable again")
            training_alerts.resolve(svc, HELD_KEY, why)
            _open_drop(svc, HELD_KEY)
        if self.mode == "unsafe":
            failed = {}                     # nothing waits for a copy now
        for kind, err in failed.items():
            key = f"{FAIL_KEY}:{kind}"
            training_alerts.raise_(svc, key, "high", f"Retention paused for {kind}: archive copy failed",
                                   f"Rows stay on the router until their copy is verified. {err}")
            _open_add(svc, key)
        for key in _open_list(svc) if self.mode in ("archive", "unsafe") else []:
            if key.startswith(FAIL_KEY + ":") and key.split(":", 2)[-1] not in failed \
                    and not key.endswith(":capture-blobs"):
                training_alerts.resolve(svc, key, "archive copy verified" if self.mode == "archive"
                                        else "pruning without an archive copy (switched on)")
                _open_drop(svc, key)
            elif key.endswith(":capture-blobs") and self.mode == "unsafe":
                training_alerts.resolve(svc, key, "pruning without an archive copy (switched on)")
                _open_drop(svc, key)
        if self.media_cap and self.mode != "unsafe":
            mc = self.media_cap
            training_alerts.raise_(
                svc, MEDIA_CAP_KEY, "high",
                f"Media tool outputs over their size cap: {mc['bytes'] / 1e9:.1f} GB of "
                f"{mc['cap'] / 1e9:.1f} GB",
                f"{mc['jobs']} finished tool job(s) over media.tool_output_max_total_gb are kept on the "
                f"router's disk until their copy is verified on the archive ({reason or 'copy failed'}). "
                "Fix the archive, raise the cap, or switch on 'prune without an archive copy'.")
            _open_add(svc, MEDIA_CAP_KEY)
        else:
            training_alerts.resolve(svc, MEDIA_CAP_KEY, "media tool outputs are within their cap")
            _open_drop(svc, MEDIA_CAP_KEY)


def _open_list(svc) -> list:
    try:
        v = json.loads(svc.db.kv_get(OPEN_KV) or "[]")
        return [str(x) for x in v] if isinstance(v, list) else []
    except Exception:                                             # noqa: BLE001
        return []


def _open_add(svc, key: str) -> None:
    cur = _open_list(svc)
    if key not in cur:
        try:
            svc.db.kv_set(OPEN_KV, json.dumps(cur + [key]))
        except Exception:                                         # noqa: BLE001
            pass


def _open_drop(svc, key: str) -> None:
    cur = _open_list(svc)
    if key in cur:
        try:
            svc.db.kv_set(OPEN_KV, json.dumps([k for k in cur if k != key]))
        except Exception:                                         # noqa: BLE001
            pass


def holding(svc, reason: str, owner: bool = True) -> Gate:
    """A gate that deletes nothing (used when building the real one failed)."""
    g = Gate.__new__(Gate)
    g.svc, g.held, g.failed, g.ok, g.unsafe, g.ungated, g.vault = svc, {}, {}, {}, {}, {}, None
    g.unsafe_ok, g.mode, g.reason, g.owner, g.archive = False, "hold", reason, owner, ""
    g.dest, g._low = None, ""
    g.media_cap, g.not_initialised, g.waits = None, False, reason     # nor do the tables that need no copy
    return g


def gate(svc, owner: bool = True) -> Gate:
    try:
        return Gate(svc, owner=owner)
    except Exception as e:                                        # noqa: BLE001
        log.exception("training prune gate could not be built")
        return holding(svc, f"{type(e).__name__}: {e}", owner=owner)


def prune_control(svc) -> dict:
    """The control center's hourly retention, through the gate. Its result goes to
    the retention loop's gate, which owns the alerts."""
    g = gate(svc, owner=False)
    try:
        svc.control.prune(gate=g)
    finally:
        out = g.finish()
    return out
