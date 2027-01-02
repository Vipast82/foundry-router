"""Records from other machines, centralised on the router (v0.181.162).

The router already holds every model call it routed. The rest of the record —
what the coding harness did (Kilo), what the coordinator decided, what was
committed (git) — is made on the workstation, and the router cannot read a
workstation's database or checkout. So the workstation sends those records here:

    POST /v1/foundry/training/events   {"source": "kilo", "cursor": "...",
                                        "events": [ ...normalized events... ]}
    GET  /v1/foundry/training/events/cursor?source=kilo

A batch is written straight to a spool file (`<data>/training/incoming/`) and
answered at once; the preparation worker (training_prep_worker.py) folds the
spool into the prepared store at the start of its next run, because that worker
owns the store and two writers on one SQLite file fight. The sender's `cursor`
is kept per source and handed back, so a sender that stops picks up where it
left off, and an event that arrives twice is ignored (its id is derived from the
source record).

The prepared store is what the nightly dataset is built from and what the
archive copies to the NAS, so a record that reaches here is centralised and
backed up without anything else running.
"""

from __future__ import annotations

import glob
import gzip
import json
import os
import re
import sqlite3
import time
import uuid
from pathlib import Path

MAX_EVENTS = 2000                   # per batch
MAX_BYTES = 32 * 1024 * 1024        # per batch, as JSON
KEEP_FAILED = 20                    # spool files that failed to ingest, kept for a look
_SOURCE = re.compile(r"^[a-z][a-z0-9_.-]{0,40}$")
DEFAULT_SENDER = "workstation"


def spool_dir(svc) -> Path:
    d = Path(svc.capture.data_dir) / "training" / "incoming"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _kv(sender: str, source: str) -> str:
    return f"training_mirror:{sender}:{source}"


def cursor(svc, source: str, sender: str = DEFAULT_SENDER) -> str:
    """Where this sender got to in this source. The sender is part of the key
    because the cursor is that sender's own position (a row number in its own
    store): two machines, or one machine's old and new store, count differently."""
    try:
        return str(svc.db.kv_get(_kv(sender or DEFAULT_SENDER, source)) or "")
    except Exception:                                             # noqa: BLE001
        return ""


def set_cursor(svc, source: str, value: str, sender: str = DEFAULT_SENDER) -> None:
    if value:
        svc.db.kv_set(_kv(sender or DEFAULT_SENDER, source), str(value))


# v0.181.435: Claude Code's own sessions (foundry_training/claude_code.py), many GB on some PCs. They
# come only while there is room, and what waits is never more than CAREFUL_WAITING
CAREFUL = "claude_code"
CAREFUL_WAITING = 500 * 1024 ** 2
CAREFUL_FREE = 5 * 1024 ** 3             # left free on the router's disk when a batch is taken
CAREFUL_FOLD = 3 * 1024 ** 3             # and when one is folded in (it is unpacked then)
CAREFUL_BESIDE = 2 * 1024 ** 3           # left free beside the room the next dataset needs, when it is more


_HALF = re.compile("[\ud800-\udfff]")      # half a sign: UTF-8 cannot hold it


def _careful(p: Path) -> bool:
    return f"-{CAREFUL}-" in p.name


def for_a_build(svc) -> int:
    """The room the next version of the dataset needs: these sessions never take it."""
    from . import training_prep
    try:
        last = (training_prep.status(svc).get("run") or {}).get("dataset")
    except Exception:                                             # noqa: BLE001
        last = None
    return training_prep.needs(training_prep._dirs(svc)["out"] / training_prep.NAME, last)


def _room(svc) -> int:
    """What these sessions leave free on the router's disk, whichever is most: 5 GB, the limit below which the
    router warns, the next dataset or the archive's next copy with something beside it."""
    from .training_archive import room_here
    conf = getattr(getattr(svc, "config_store", None), "config", None)
    warn = getattr(getattr(conf, "data_retention", None), "warn_free_gb", 0) or 0
    copy = room_here(svc) if conf is not None else 0
    return max(CAREFUL_FREE, int(warn * 1e9), max(for_a_build(svc), copy) + CAREFUL_BESIDE)


def used(svc) -> bool:
    """Whether a PC ever sent of a careful source: only then a page speaks of it."""
    try:
        return bool(svc.db.query_one("SELECT 1 AS n FROM kv WHERE key LIKE 'training_mirror:%' AND key LIKE ?", (f"%:{CAREFUL}",)))
    except Exception:                                             # noqa: BLE001
        return False


def fits(svc) -> bool:
    """Whether a run now would take the waiting batches of a careful source in."""
    from .training_prep import _free_at
    free = _free_at(spool_dir(svc))
    return free is None or free >= max(CAREFUL_FOLD, for_a_build(svc) + CAREFUL_BESIDE // 2)


def held(svc, source: str) -> str:
    """Why nothing of this source is taken now, or ''."""
    if source != CAREFUL:
        return ""
    from foundry_training.redact import SecretsUnknown

    from .training_prep import _free_at
    from .training_vault import known_secrets
    try:
        known_secrets(svc)
    except SecretsUnknown as e:
        return f"{e}: Claude Code sessions are taken when the router knows its secrets"
    d = spool_dir(svc)
    free, need = _free_at(d), _room(svc)
    if free is not None and free < need:
        return (f"{free / 1e9:.1f} GB are free on the router; Claude Code sessions are taken with "
                f"{need / 1e9:.1f} GB or more, so that its low-disk limit, the next dataset and the archive's "
                "next copy keep their room")
    n = sum(f.stat().st_size for f in pending(d) if _careful(f) and f.exists())
    if n >= CAREFUL_WAITING:
        return (f"{n / 1e6:.0f} MB of Claude Code sessions wait to be taken in: the next dataset run "
                "does that (Logs, Training, Dataset: Prepare now, or a number of hours)")
    return ""


def with_held(svc, source: str, answer: dict) -> dict:
    """The cursor's answer; for a careful source also whether it may send now."""
    return {**answer, "held": held(svc, source)} if source == CAREFUL else answer


def accept(svc, source: str, events: list, cur: str = "", sender: str = DEFAULT_SENDER) -> dict:
    """Write one batch to the spool. Returns what to tell the sender."""
    sender = sender or DEFAULT_SENDER
    if not _SOURCE.match(str(source or "")) or not _SOURCE.match(str(sender)):
        raise ValueError("source and sender must be short names like kilo, coordinator or git")
    if not isinstance(events, list):
        raise ValueError("events must be a list")
    if len(events) > MAX_EVENTS:
        raise ValueError(f"at most {MAX_EVENTS} events per batch")
    if source == CAREFUL:
        # the sender took out what its own machine knows; here go the router's own secrets too.
        # SecretsUnknown when they cannot be read now: the sender tries again later
        from .training_vault import redactor
        clean = redactor(svc)
        why = held(svc, source)
        if why:
            raise ValueError(why)
        events = clean(events)
    body = json.dumps({"source": source, "events": events}, ensure_ascii=False, default=str)
    if _HALF.search(body):
        body = body.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
    if len(body) > MAX_BYTES:
        raise ValueError(f"a batch may be at most {MAX_BYTES // 2 ** 20} MB; send fewer events")
    d = spool_dir(svc)
    name = f"{sender}-{source}-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}.json.gz"
    tmp = d / (name + ".part")
    try:
        with gzip.open(tmp, "wt", encoding="utf-8") as f:         # compressed: these are large
            f.write(body)
        os.replace(tmp, d / name)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    set_cursor(svc, source, cur, sender)
    return {"accepted": len(events), "cursor": cursor(svc, source, sender), "spooled": name}


def pending(svc_or_dir) -> list:
    d = svc_or_dir if isinstance(svc_or_dir, Path) else spool_dir(svc_or_dir)
    return sorted(Path(p) for p in glob.glob(str(d / "*.json.gz")))


def waiting(svc) -> dict:
    """What the admin page shows: how much is spooled, not yet folded in."""
    files = pending(svc)
    careful = {f for f in files if _careful(f)}
    out = {"files": len(files), "bytes": sum(f.stat().st_size for f in files if f.exists()),
            "oldest": min((f.stat().st_mtime for f in files if f.exists()), default=None)}
    if careful:          # v0.181.435: of these, what may wait as long as it likes (a careful source)
        out.update(careful=len(careful), oldest_other=min(
            (f.stat().st_mtime for f in files if f.exists() and f not in careful), default=None))
    return out


# the store itself cannot be written now: busy, locked, read-only, I/O, corrupt, full,
# cannot be opened, not a database
_STORE_CODES = (5, 6, 8, 10, 11, 13, 14, 26)


def _store_fault(e: Exception) -> bool:
    code = getattr(e, "sqlite_errorcode", None)
    if code is not None:
        return code & 0xFF in _STORE_CODES
    return isinstance(e, sqlite3.DatabaseError) and any(
        w in str(e).lower() for w in ("locked", "busy", "full", "disk i/o", "malformed", "readonly",
                                      "unable to open", "not a database"))


def ingest(store, d: Path, log=lambda s: None, stop=lambda: False, build: int = 0) -> dict:
    """Fold every spooled batch into `store` (the preparation worker's own store).
    A file that cannot be read is renamed .bad and left behind, never retried
    forever. A store that cannot be written now (locked, a full disk) is no fault of
    the batch: it stays in the spool for the next run (`later`). `build`: the room the next
    dataset needs, which a careful source leaves free. Returns counts."""
    from foundry_training.schema import Event
    fields = set(Event.__dataclass_fields__)
    out = {"files": 0, "events": 0, "new": 0, "bad": 0, "sources": {}}
    failing = 0                          # in a row: the store itself, so no use going on
    for p in pending(d):
        if stop():
            break
        if _careful(p):
            from .training_prep import _free_at
            free = _free_at(d)
            if free is not None and free < max(CAREFUL_FOLD, build + CAREFUL_BESIDE // 2):
                out["later"] = out.get("later", 0) + 1       # it stays in the spool
                log(f"mirror: {p.name} waits: only {free / 1e9:.1f} GB free")
                continue
        try:
            with gzip.open(p, "rt", encoding="utf-8") as f:
                batch = json.load(f)
            source = str(batch.get("source") or "")
            rows = [e for e in (batch.get("events") or []) if isinstance(e, dict)]
            events = []
            for e in rows:
                e = {k: v for k, v in e.items() if k in fields}
                e.setdefault("source_adapter", source)
                events.append(Event(**e))
            new, _old = store.put_events(events)
            failing = 0
        except Exception as e:                                    # noqa: BLE001
            if _store_fault(e):
                out["later"] = out.get("later", 0) + 1
                log(f"mirror: {p.name} waits for the next run ({type(e).__name__}: {e})")
                failing += 1
                if failing >= 3:
                    break
                continue
            out["bad"] += 1
            log(f"mirror: {p.name} could not be folded in ({type(e).__name__}: {e}); kept as .bad")
            try:
                os.replace(p, p.with_suffix(p.suffix + ".bad"))
            except OSError:
                pass
            _trim_bad(d)
            continue
        out["files"] += 1
        out["events"] += len(events)
        out["new"] += new
        s = out["sources"].setdefault(source or "?", {"events": 0, "new": 0})
        s["events"] += len(events)
        s["new"] += new
        try:
            p.unlink()
        except OSError:
            pass
    if out["files"]:
        log(f"mirror: {out['new']:,} new event(s) from {out['files']} batch(es) "
            + ", ".join(f"{k} {v['new']:,}" for k, v in sorted(out["sources"].items())))
    return out


def _trim_bad(d: Path) -> None:
    """v0.181.297: kept, all of them. Up to v0.181.296 every .bad file but the newest
    KEEP_FAILED was deleted, and with it events the sender had already moved past.
    They are training records; an alert (training_alerts.py) says they are there."""
    return None


def status(svc) -> dict:
    """Per source: where the sender got to, and what is still spooled."""
    out = {"waiting": waiting(svc), "sources": {}}
    try:
        for r in svc.db.query("SELECT key, value FROM kv WHERE key LIKE 'training_mirror:%'"):
            parts = r["key"].split(":")
            if len(parts) == 3:
                out["sources"].setdefault(parts[2], {})[parts[1]] = r["value"]
    except Exception:                                             # noqa: BLE001
        pass
    return out
