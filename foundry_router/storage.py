"""Disk space on the router (v0.181.282): what each store takes, what it could give
back, and giving it back.

Everything the router prunes (log tables, control-center rows, captured calls past
their retention, blobs no record uses) is deleted with DELETE, and SQLite keeps the
freed pages inside the file: the space is reused for new rows but never returned to
the disk, so each database stays at the largest size it ever reached. Only the
capture card's manual Shrink ran VACUUM.

Two ways to give the space back:
- incremental: a database in auto_vacuum=INCREMENTAL mode hands free pages back in
  small steps (`PRAGMA incremental_vacuum`), each holding the database's lock for
  milliseconds. Safe at any time; run automatically after a prune.
- full: VACUUM rewrites the whole file, switching it to incremental mode on the way
  (a database made before this release is in mode none, and only a VACUUM changes
  that). It holds the database for the whole rewrite and needs room for a copy of
  the live data twice over (SQLite's temporary copy and the WAL). For the capture
  and prepared stores this runs automatically in a quiet hour; for the router's
  own database only on request (or with `data_retention.shrink_full_main`), because
  every request waits for it.

Nothing here deletes data: both ways only give back pages that are already free.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import threading
import time
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)

STEP_PAGES = 2048            # pages one incremental step frees (8 MB at 4 KB pages)
STEP_PAUSE = 0.05            # seconds between steps: the router's writes get the lock
FULL_MARGIN = 1 << 30        # free disk kept beyond what a full shrink needs
WARN_EVERY = 6 * 3600        # a low-disk warning goes to the event log at most this often
SCAN_TTL = 600               # folder sizes are walked at most every ten minutes
FULL_AGAIN = 20 * 3600       # one automatic full shrink of a database a day at most
PREPARED = ("normalized.sqlite", "blobs.sqlite", "raw/raw.sqlite", "curated.sqlite")
_AV = {0: "none", 1: "full", 2: "incremental"}

_state: dict = {"state": "idle"}
_stop = threading.Event()
_thread: Optional[threading.Thread] = None
_scan: dict = {"at": 0.0, "data": None, "running": False}
_scan_lock = threading.Lock()
_warned: dict = {"at": 0.0}
_full_at: dict = {}          # key -> when its last automatic full shrink started


# -- what there is ------------------------------------------------------------------

def _real(p: str) -> bool:
    return bool(p) and p != ":memory:" and not p.startswith("file:")


def data_dir(svc) -> Path:
    p = str(getattr(svc.db, "path", "") or "")
    if _real(p):
        return Path(p).resolve().parent
    return Path(getattr(svc.capture, "data_dir", ".")).resolve()


def targets(svc) -> list[dict]:
    """The databases the router can shrink, in the order the automatic pass looks
    at them. The capture store is named by its path, not opened: a router with
    capture off never made one."""
    out = []
    p = str(getattr(svc.db, "path", "") or "")
    if _real(p):
        out.append({"key": "main", "label": "Router database", "kind": "main", "path": Path(p)})
    cap = getattr(svc, "capture", None)
    if cap is not None:
        cp = getattr(cap.cfg, "store_path", "") or str(Path(cap.data_dir) / "training" / "capture.sqlite")
        out.append({"key": "capture", "label": "Training capture store", "kind": "capture",
                    "path": Path(cp)})
        try:
            from . import training_prep
            root = training_prep._dirs(svc)["store"]
            for rel in PREPARED:
                out.append({"key": "prepared/" + rel, "label": "Prepared store " + rel,
                            "kind": "prepared", "path": root / rel})
        except Exception:                                         # noqa: BLE001
            log.exception("prepared store paths")
    return out


def inspect(path: Path) -> dict:
    """One database file: its size, its WAL, its free pages and its vacuum mode,
    read on a read-only connection of its own."""
    path = Path(path)
    out: dict = {"path": str(path), "exists": path.is_file()}
    if not out["exists"]:
        return out
    try:
        out["bytes"] = path.stat().st_size
    except OSError:
        out["bytes"] = 0
    try:
        out["wal_bytes"] = Path(str(path) + "-wal").stat().st_size
    except OSError:
        out["wal_bytes"] = 0
    try:
        c = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        try:
            ps = c.execute("PRAGMA page_size").fetchone()[0]
            pc = c.execute("PRAGMA page_count").fetchone()[0]
            fl = c.execute("PRAGMA freelist_count").fetchone()[0]
            av = c.execute("PRAGMA auto_vacuum").fetchone()[0]
        finally:
            c.close()
        out.update(page_size=ps, pages=pc, free_pages=fl, reclaimable=fl * ps,
                   live_bytes=max(0, pc - fl) * ps, auto_vacuum=_AV.get(av, str(av)))
    except sqlite3.Error as e:
        out["error"] = f"{type(e).__name__}: {e}"[:200]
    return out


def full_needs(info: dict) -> int:
    """Free disk a full shrink needs: SQLite's temporary copy of the live data, the
    WAL the rewrite goes through, and a margin."""
    return 2 * int(info.get("live_bytes") or info.get("bytes") or 0) + FULL_MARGIN


def _walk(root: Path) -> dict:
    """Bytes under each top-level entry of the data folder and of its training folder,
    and every .sqlite file found."""
    top: dict = {}
    training: dict = {}
    dbs: list = []
    files = 0
    for dirpath, dirnames, filenames in os.walk(root):
        rel = Path(dirpath).relative_to(root)
        parts = rel.parts
        for f in filenames:
            p = Path(dirpath) / f
            try:
                n = p.lstat().st_size
            except OSError:
                continue
            files += 1
            first = parts[0] if parts else f
            top[first] = top.get(first, 0) + n
            if parts and parts[0] == "training":
                second = parts[1] if len(parts) > 1 else f
                training[second] = training.get(second, 0) + n
            if f.endswith(".sqlite"):
                dbs.append(str(p))
    return {"top": top, "training": training, "sqlite": dbs, "files": files}


def _scan_now(root: Path) -> None:
    try:
        data = _walk(root)
        data["at"] = time.time()
        _scan["data"] = data
    except Exception as e:                                        # noqa: BLE001
        _scan["data"] = {"error": f"{type(e).__name__}: {e}"[:200], "at": time.time()}
    finally:
        _scan["running"] = False
        _scan["at"] = time.time()


def folders(svc, refresh: bool = False, wait: float = 0.0) -> Optional[dict]:
    """Folder sizes from the last walk; a walk older than SCAN_TTL starts again in
    the background (a media folder can hold many files)."""
    root = data_dir(svc)
    with _scan_lock:
        stale = refresh or time.time() - _scan["at"] > SCAN_TTL
        if stale and not _scan["running"]:
            _scan["running"] = True
            t = threading.Thread(target=_scan_now, args=(root,), name="foundry-storage-scan",
                                 daemon=True)
            t.start()
        else:
            t = None
    if t is not None and wait:
        t.join(wait)
    return _scan["data"]


def disk(svc) -> dict:
    root = data_dir(svc)
    try:
        u = shutil.disk_usage(root)
    except OSError as e:
        return {"where": str(root), "error": str(e)[:200]}
    return {"where": str(root), "total": u.total, "used": u.used, "free": u.free,
            "used_pct": round(100.0 * u.used / u.total, 1) if u.total else None}


def low(cfg, d: dict) -> str:
    """Why the disk counts as low, or ''."""
    if d.get("free") is None:
        return ""
    gb = int(getattr(cfg, "warn_free_gb", 0) or 0)
    pct = int(getattr(cfg, "warn_used_pct", 0) or 0)
    if gb and d["free"] < gb * 1e9:
        return f"{d['free'] / 1e9:.1f} GB free on {d['where']} (warning below {gb} GB)"
    if pct and (d.get("used_pct") or 0) >= pct:
        return f"{d['used_pct']}% used on {d['where']} (warning at {pct}%)"
    return ""


def low_now(svc) -> str:
    """low() for the disk as it is now; '' when it cannot be read."""
    try:
        return low(svc.config_store.config.data_retention, disk(svc))
    except Exception:                                             # noqa: BLE001
        return ""


def report(svc, refresh: bool = False) -> dict:
    cfg = svc.config_store.config.data_retention
    d = disk(svc)
    known = {}
    dbs = []
    for t in targets(svc):
        info = inspect(t["path"])
        known[str(Path(t["path"]).resolve())] = True
        dbs.append({"key": t["key"], "label": t["label"], "kind": t["kind"], **info,
                    "full_room": d.get("free") is not None and info.get("exists")
                    and d["free"] >= full_needs(info),
                    "full_needs": full_needs(info) if info.get("exists") else 0})
    scan = folders(svc, refresh=refresh, wait=3.0 if refresh else 0.0)
    for p in sorted((scan or {}).get("sqlite") or []):
        rp = str(Path(p).resolve())
        if rp in known or "archive-tmp" in Path(p).parts:
            continue
        info = inspect(Path(p))
        dbs.append({"key": "", "label": str(Path(p).relative_to(data_dir(svc)))
                    if Path(p).is_relative_to(data_dir(svc)) else p,
                    "kind": "other", **info})
    return {"disk": d, "low": low(cfg, d), "databases": dbs, "folders": scan,
            "scanning": bool(_scan["running"]),
            "shrink": dict(_state), "last": history(svc), "blocked": blocked(svc),
            "clock": time.strftime("%H:%M"),
            "settings": {k: getattr(cfg, k) for k in SETTINGS}}


SETTINGS = ("auto_shrink", "shrink_min_mb", "shrink_min_pct", "shrink_full_hour",
            "shrink_full_main", "warn_free_gb", "warn_used_pct")


# -- giving space back ---------------------------------------------------------------

def running() -> bool:
    return _state.get("state") == "running"


def touches_training() -> bool:
    """A shrink of the capture or a prepared store is running: the dataset
    preparation and the archive copy wait for it."""
    return running() and str(_state.get("kind")) in ("capture", "prepared")


def blocked(svc) -> str:
    """Another job is using the training stores: a shrink waits."""
    try:
        from . import training_archive, training_prep
        if training_prep.running():
            return "the training dataset preparation is running"
        if training_archive._state.get("state") == "running":
            return "the training archive copy is running"
    except Exception:                                             # noqa: BLE001
        pass
    st = getattr(getattr(svc, "capture", None), "_store", None)
    if st is not None:
        if (getattr(st, "compaction", {}) or {}).get("state") == "running":
            return "the capture store's Shrink (packing) is running"
        if (getattr(st, "sweep", {}) or {}).get("state") == "running":
            return "the capture store's blob clean-up is running"
    return ""


def worth(info: dict, cfg) -> bool:
    free = int(info.get("reclaimable") or 0)
    if not info.get("exists") or free <= 0:
        return False
    if free < int(getattr(cfg, "shrink_min_mb", 512) or 0) * (1 << 20):
        return False
    size = int(info.get("bytes") or 0) or 1
    return 100.0 * free / size >= float(getattr(cfg, "shrink_min_pct", 10) or 0)


def _handle(svc, t: dict):
    """(lock, connection, own) for a database: the router's own connection and lock
    for the main database and an open capture store, so the shrink queues with
    their writes; a connection of its own otherwise."""
    if t["kind"] == "main":
        return svc.db._lock, svc.db._conn, False
    if t["kind"] == "capture":
        st = getattr(svc.capture, "_store", None)
        if st is not None:
            return st._lock, st.conn, False
    c = sqlite3.connect(str(t["path"]), timeout=30, isolation_level=None, check_same_thread=False)
    return threading.Lock(), c, True


def _checkpoint(path: Path) -> None:
    """Give the WAL back too, on a connection of its own (it may wait for readers;
    the router's lock is not held meanwhile). A rewrite goes through the WAL, which
    keeps its largest size until a TRUNCATE checkpoint gets through."""
    for _ in range(3):
        try:
            c = sqlite3.connect(str(path), timeout=10, isolation_level=None)
            try:
                busy = c.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
            finally:
                c.close()
            if not busy:
                return
        except sqlite3.Error:
            log.exception("checkpoint of %s", path)
        time.sleep(2)


def _incremental(lock, conn, st: dict) -> None:
    while not _stop.is_set():
        with lock:
            before = conn.execute("PRAGMA freelist_count").fetchone()[0]
            if not before:
                break
            # every row has to be stepped through: each one is a page given back
            conn.execute(f"PRAGMA incremental_vacuum({STEP_PAGES})").fetchall()
            if conn.in_transaction:
                conn.commit()
            after = conn.execute("PRAGMA freelist_count").fetchone()[0]
        st["pages_freed"] = st.get("pages_freed", 0) + max(0, before - after)
        st["free_pages"] = after
        if after >= before:
            break
        time.sleep(STEP_PAUSE)


def _full(lock, conn) -> None:
    with lock:
        if conn.in_transaction:            # VACUUM cannot run inside a transaction
            conn.commit()
        conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
        conn.execute("VACUUM")


def _run(svc, t: dict, full: bool) -> None:
    st = _state
    lock = conn = None
    own = False
    try:
        lock, conn, own = _handle(svc, t)
        if full:
            st["phase"] = "rewriting the file (VACUUM)"
            _full(lock, conn)
        else:
            st["phase"] = "returning free pages"
            _incremental(lock, conn, st)
        st["phase"] = "returning the WAL"
        _checkpoint(Path(t["path"]))
        st["state"] = "stopped" if _stop.is_set() else "done"
    except Exception as e:                                        # noqa: BLE001
        st.update(state="error", error=f"{type(e).__name__}: {e}"[:300])
        log.exception("shrinking %s failed", t["key"])
    finally:
        if own and conn is not None:
            try:
                conn.close()
            except Exception:                                     # noqa: BLE001
                pass
    after = inspect(Path(t["path"]))
    st.update(phase="", finished=time.time(),
              bytes_after=int(after.get("bytes") or 0) + int(after.get("wal_bytes") or 0),
              auto_vacuum_after=after.get("auto_vacuum"))
    st["freed"] = max(0, int(st.get("bytes_before") or 0) - st["bytes_after"])
    _scan["at"] = 0.0                       # the folder sizes are measured again
    _remember(svc, dict(st))
    if st["state"] in ("done", "stopped") and st["freed"]:
        try:
            svc.db.log_event("info", "storage",
                             f"{t['label']}: {st['freed'] / 1e9:.2f} GB given back to the disk "
                             f"({'full rewrite' if full else 'free pages'}, {st.get('why')})")
        except Exception:                                         # noqa: BLE001
            pass
    elif st["state"] == "error":
        try:
            svc.db.log_event("warning", "storage", f"{t['label']}: shrink failed", st.get("error", ""))
        except Exception:                                         # noqa: BLE001
            pass


def start(svc, key: str, full: bool = False, why: str = "on request") -> dict:
    """Start giving a database's free pages back. Refuses (state 'refused' with a
    reason) when a shrink or a training job is running, the database does not
    exist, incremental is asked of a database not in incremental mode, or a full
    rewrite has no room."""
    global _thread
    if running():
        return {**_state, "refused": "a shrink is already running"}
    t = next((x for x in targets(svc) if x["key"] == key), None)
    if t is None:
        return {"state": "refused", "refused": f"no database {key!r}"}
    why_not = blocked(svc) if t["kind"] in ("capture", "prepared") else ""
    if why_not:
        return {"state": "refused", "refused": why_not + "; try again when it has finished"}
    info = inspect(t["path"])
    if not info.get("exists"):
        return {"state": "refused", "refused": f"{t['label']} does not exist yet"}
    if info.get("error"):
        return {"state": "refused", "refused": info["error"]}
    if not full and info.get("auto_vacuum") != "incremental":
        return {"state": "refused",
                "refused": f"{t['label']} is not in incremental mode yet: it needs one full shrink "
                           f"(a rewrite of the file) first"}
    if full:
        d = disk(svc)
        need = full_needs(info)
        if d.get("free") is not None and d["free"] < need:
            return {"state": "refused",
                    "refused": f"a full shrink of {t['label']} needs {need / 1e9:.1f} GB free "
                               f"and {d['free'] / 1e9:.1f} GB is free"}
    _stop.clear()
    _state.clear()
    _state.update(state="running", key=key, label=t["label"], kind=t["kind"],
                  mode="full" if full else "incremental", why=why, started=time.time(),
                  bytes_before=int(info.get("bytes") or 0) + int(info.get("wal_bytes") or 0),
                  free_pages=info.get("free_pages"), page_size=info.get("page_size") or 4096,
                  error="")
    _thread = threading.Thread(target=_run, args=(svc, t, full), name="foundry-storage-shrink",
                               daemon=True)
    _thread.start()
    return dict(_state)


def stop() -> dict:
    """Stop an incremental shrink after the step in hand (a full rewrite cannot be
    stopped part way: SQLite finishes it)."""
    if running():
        _stop.set()
    return dict(_state)


def _remember(svc, st: dict) -> None:
    try:
        rows = history(svc)
        rows.insert(0, {k: st.get(k) for k in ("key", "label", "mode", "why", "state", "error",
                                               "started", "finished", "bytes_before",
                                               "bytes_after", "freed", "auto_vacuum_after")})
        svc.db.kv_set("storage.shrinks", json.dumps(rows[:12]))
    except Exception:                                             # noqa: BLE001
        log.exception("could not record the shrink")


def history(svc) -> list:
    try:
        return json.loads(svc.db.kv_get("storage.shrinks") or "[]")
    except Exception:                                             # noqa: BLE001
        return []


# -- the hourly pass -----------------------------------------------------------------

def warn(svc, now: Optional[float] = None) -> str:
    """A low disk goes to the event log as a warning, at most every WARN_EVERY."""
    cfg = svc.config_store.config.data_retention
    why = low(cfg, disk(svc))
    now = now or time.time()
    if why and (not _warned["at"] or now - _warned["at"] >= WARN_EVERY):
        _warned["at"] = now
        try:
            svc.db.log_event("warning", "storage", "Low disk space: " + why,
                             "Logs -> Data -> Storage shows what takes the space.")
        except Exception:                                         # noqa: BLE001
            pass
    return why


def auto(svc, now: Optional[float] = None) -> Optional[dict]:
    """After the hourly prune: warn on a low disk, then start at most one shrink.
    A database in incremental mode gives its free pages back whenever enough are
    free; one that still needs its one-time full rewrite gets it in the quiet hour
    (shrink_full_hour or the hour after, on the router's clock), the router's own
    database only with shrink_full_main, each when the disk has room for it."""
    cfg = svc.config_store.config.data_retention
    warn(svc, now)
    if not getattr(cfg, "auto_shrink", True) or running():
        return None
    now = now or time.time()
    hour = time.localtime(now).tm_hour
    fh = int(getattr(cfg, "shrink_full_hour", -1))
    quiet = fh >= 0 and hour in (fh % 24, (fh + 1) % 24)
    free = disk(svc).get("free")
    for t in targets(svc):
        info = inspect(t["path"])
        if not worth(info, cfg):
            continue
        if t["kind"] in ("capture", "prepared") and blocked(svc):
            continue
        if info.get("auto_vacuum") == "incremental":
            return start(svc, t["key"], full=False, why="automatic")
        if not quiet or (t["kind"] == "main" and not getattr(cfg, "shrink_full_main", False)):
            continue
        if now - _full_at.get(t["key"], 0) < FULL_AGAIN:
            continue
        if free is not None and free < full_needs(info):
            continue
        _full_at[t["key"]] = now
        return start(svc, t["key"], full=True, why="automatic, quiet hour")
    return None
