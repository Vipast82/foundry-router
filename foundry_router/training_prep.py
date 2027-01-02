"""Dataset preparation on the router (v0.181.159).

The router holds every captured model call. Until now a dataset only existed
when the training pipeline on a workstation pulled the records and exported
one. This module builds the keep-everything dataset on the router itself, on a
schedule, so the archive (training_archive.py) always has a current copy for a
trainer to read:

    <data>/training/prepared/              the worker's own store (each message once)
    <data>/training/datasets/router/all-sessions/<yyyy-mm-dd>[.N]/   (v0.181.297)
        train.jsonl, validation.jsonl, *.text.jsonl, README.md, manifest.json
    <data>/training/datasets/router/all-sessions/LATEST   the newest version's name

Each build is a new dated version, written under a temporary name and renamed when
complete, never rewritten (a build identical to the newest one is not kept). The
archive copies new versions and never overwrites one; the router keeps the newest
`prep_keep_versions` and removes an older one only once all of it is verified on the
archive. The worker never runs while the archive copies (training_lock.py).

The work is done by a separate low-priority process (training_prep_worker.py);
this module starts it, reads its status file, stops it, and decides when it is
due. A run takes in what waits (records of other machines, new captured calls); a full
version is written at most every `prep_hours`, only with room for it, and after the archive
has had its turn (v0.181.397). Settings (training_capture.*): `prep_hours` (0 = never on its own),
`prep_max_tokens`, `prep_unbound_project`.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional

NAME = "all-sessions"
WRITING = "writing the dataset"      # the worker's phase while a version is written
FILES = ("train.jsonl", "validation.jsonl", "train.text.jsonl", "validation.text.jsonl",
         "README.md", "manifest.json")
_proc: dict = {"p": None}


def _cfg(svc):
    return svc.config_store.config.training_capture


def _dirs(svc) -> dict:
    root = Path(svc.capture.data_dir) / "training"
    return {"root": root, "store": root / "prepared", "out": root / "datasets" / "router",
            "status": root / "prep-status.json", "stop": root / "prep.stop",
            "incoming": root / "incoming"}


LATEST = "LATEST"          # names the newest dated version inside the dataset folder


def latest_dir(base: Path) -> Path:
    """v0.181.297: the dataset is written as dated versions, base/<yyyy-mm-dd>[.N]/,
    never rewritten; base/LATEST names the newest. A folder from before that (the
    files directly in base) is what it returns when no version exists yet."""
    try:
        name = (base / LATEST).read_text(encoding="utf-8").strip()
        if name and "/" not in name and "\\" not in name and (base / name).is_dir():
            return base / name
    except OSError:
        pass
    return base


def versions(base: Path) -> list:
    """The dated versions in base, oldest first."""
    try:
        return sorted((p for p in base.iterdir() if p.is_dir() and p.name[:1].isdigit()),
                      key=lambda p: _version_key(p.name))
    except OSError:
        return []


def _version_key(name: str) -> tuple:
    day, _, n = name.partition(".")
    return (day, int(n) if n.isdigit() else 1)


def dataset_dir(svc) -> Path:
    return latest_dir(_dirs(svc)["out"] / NAME)


def running() -> bool:
    p = _proc["p"]
    return p is not None and p.poll() is None


def status(svc) -> dict:
    d = _dirs(svc)
    try:
        st = json.loads(d["status"].read_text(encoding="utf-8"))
        if not isinstance(st, dict):
            st = {}
    except (OSError, ValueError):
        st = {}
    if st.get("state") == "running" and not running():
        # the worker is gone without saying so (a router restart, a kill)
        st["state"], st["error"] = "stopped", st.get("error") or "interrupted (it continues on the next run)"
    cfg = _cfg(svc)
    from . import training_mirror
    from . import training_lock
    out = {"mirror": training_mirror.status(svc),
           "hours": int(getattr(cfg, "prep_hours", 24) or 0),
           "max_tokens": int(getattr(cfg, "prep_max_tokens", 32768) or 32768),
           "unbound_project": getattr(cfg, "prep_unbound_project", "chat") or "chat",
           "keep_versions": int(getattr(cfg, "prep_keep_versions", 3) or 3),
           "worked_examples": bool(getattr(cfg, "prep_worked_examples", True)),
           "leave_out_writers": list(getattr(cfg, "prep_leave_out_writers", None) or []),
           "alert_spool_hours": int(getattr(cfg, "alert_spool_hours", 48) or 0),
           "versions": [p.name for p in versions(_dirs(svc)["out"] / NAME)],
           "lock": training_lock.status(),
           "run": st or {"state": "never"}, "where": str(dataset_dir(svc)), "files": []}
    try:
        for n in FILES:
            f = dataset_dir(svc) / n
            if f.is_file():
                out["files"].append({"name": n, "bytes": f.stat().st_size, "modified": f.stat().st_mtime})
    except OSError:
        pass
    return out


ERROR_RETRY_S = 1800.0
ERROR_KEY = "training_prep_error_retried"


def _early_used(svc) -> bool:
    try:
        return bool(svc.db.kv_get(ERROR_KEY))
    except Exception:                                             # noqa: BLE001
        return False


def _set_early(svc, v: str) -> None:
    try:
        svc.db.kv_set(ERROR_KEY, v)
    except Exception:                                             # noqa: BLE001
        pass


# v0.181.397: what a run may need on the router's disk
MARGIN = 2 * 1024 ** 3               # left free beside a new version
TAKE_IN_ROOM = 1024 ** 3             # taking records in only: the prepared store grows a little
UNFINISHED_AGE_S = 3600.0            # an unfinished folder nothing has written to for this long
_UNFINISHED = re.compile(r"^\.\d{4}-\d{2}-\d{2}\.tmp-\d+-\d+$")      # write_version's own names


def _size(folder: Path) -> int:
    n = 0
    for f in folder.rglob("*"):
        try:
            n += f.stat().st_size if f.is_file() else 0
        except OSError:
            pass
    return n


def _free_at(p: Path) -> Optional[int]:
    """Bytes free where `p` lies (or will lie); None when that cannot be read."""
    while not p.exists() and p != p.parent:
        p = p.parent
    try:
        return shutil.disk_usage(p).free
    except OSError:
        return None


def _free(svc) -> Optional[int]:
    return _free_at(_dirs(svc)["root"])


def needs(base: Path, last: Optional[dict] = None) -> int:
    """Room a build wants: one version the size of the newest, a tenth more, and a margin.
    With no version there, the size the last one had (`last`: the status' dataset); with
    nothing to go by the margin alone, and the worker watches the disk while it writes."""
    vs = versions(base)
    size = _size(vs[-1] if vs else base)
    if not vs:                      # (the pointer file LATEST may still be there)
        files = (last or {}).get("files")
        size = max(size, sum(int(n) for n in files.values()) if isinstance(files, dict) else 0)
    return MARGIN + int(size * 1.1)


def no_room_at(base: Path, last: Optional[dict] = None) -> str:
    """Why a version would not fit into `base`, or ''."""
    free, need = _free_at(base), needs(base, last)
    if free is None or free >= need:
        return ""
    return (f"no new dataset version is written: it needs {need / 1e9:.1f} GB on the router and "
            f"{free / 1e9:.1f} GB are free")


def no_room(svc) -> str:
    return no_room_at(_dirs(svc)["out"] / NAME, status(svc)["run"].get("dataset"))


def tidy(svc, now: Optional[float] = None, mine: bool = False) -> list:
    """Remove the folders of builds that never finished (a killed worker leaves its temporary
    one). Only write_version's own names, only while no build runs, and only when nothing has
    been written there for UNFINISHED_AGE_S: the worker of an earlier router process may still
    be at it. Finished versions and everything else stay. The names removed."""
    from . import training_lock
    if running() or (not mine and training_lock.holder()):
        return []
    now, out, freed = now or time.time(), [], 0
    try:
        found = [d for d in (_dirs(svc)["out"] / NAME).iterdir() if _UNFINISHED.match(d.name)]
    except OSError:
        return []
    for d in found:
        try:
            if d.is_symlink() or not d.is_dir():
                continue
            last = max([d.stat().st_mtime] + [f.stat().st_mtime for f in d.rglob("*")])
            if now - last < UNFINISHED_AGE_S:
                continue
            size = _size(d)
            shutil.rmtree(d)
        except OSError:
            continue
        out.append(d.name)
        freed += size
    if out:
        try:
            svc.db.log_event("info", "training", f"{len(out)} unfinished dataset folder(s) removed "
                                                 f"from the router, {freed / 1e9:.1f} GB")
        except Exception:                                         # noqa: BLE001
            pass
    return out


def _killed(run: dict) -> bool:
    """The worker went away while it wrote a version (status() reads that as "stopped")."""
    return run.get("state") == "stopped" and run.get("phase") == WRITING


def _built(svc, run: dict) -> float:
    """When a version was last built. A status from before v0.181.397 has no `built`: then the
    end of a good run, else the newest version's own time."""
    t = float(run.get("built") or 0)
    if t or "tried" in run:
        return t
    if run.get("state") == "done":
        return float(run.get("finished") or 0)
    vs = versions(_dirs(svc)["out"] / NAME)
    try:
        return vs[-1].stat().st_mtime if vs else 0.0
    except OSError:
        return 0.0


def _build_error(run: dict) -> bool:
    """A build ended in an error. A run that only took records in is not one (`building`; a
    status from before v0.181.397 has no such field and was always a build)."""
    return run.get("state") == "error" and run.get("building") is not False


def _tried(run: dict) -> float:
    """When a build was last tried."""
    t = float(run.get("tried") or 0)
    if _build_error(run):
        t = max(t, float(run.get("error_ts") or run.get("finished") or 0))
    elif _killed(run):
        t = max(t, float(run.get("at") or run.get("started") or 0))
    return t


def _failed(svc, run: dict) -> bool:
    """The last build that was tried gave no version."""
    return _build_error(run) or _killed(run) or \
        float(run.get("tried") or 0) > _built(svc, run)


def _ended(run: dict) -> float:
    """When the last run was last heard of, however it ended."""
    return max(float(run.get(k) or 0) for k in ("finished", "error_ts", "at", "started"))


def _older_first(svc) -> str:
    """The disk is low while older versions wait to leave for the archive: they go first.
    Not with an archive that copies on demand only: nothing would come of the wait."""
    from . import storage, training_archive
    cfg = _cfg(svc)
    keep = max(1, int(getattr(cfg, "prep_keep_versions", 3) or 3))
    n = len(versions(_dirs(svc)["out"] / NAME))
    if n <= keep or training_archive.destination(svc) is None or \
            not getattr(cfg, "archive_datasets", True) or \
            int(getattr(cfg, "archive_hours", 24) or 0) <= 0:
        return ""
    low = storage.low_now(svc)
    return (f"{low}: {n - keep} older dataset version(s) go to the archive before a new one is "
            "written") if low else ""


def plan(svc, now: Optional[float] = None) -> dict:
    """What the hourly pass does (v0.181.397): {"go", "build", "held", "known"}. Two things that
    were one: taking records in (from other machines, or what an interrupted run left) whenever
    some wait, and writing a full version, at most every `prep_hours`. `held`: why a build that
    is due is not made. `known` False: it could not be looked at now."""
    now = now or time.time()
    out = {"go": False, "build": False, "held": "", "known": False}
    hours = int(getattr(_cfg(svc), "prep_hours", 24) or 0)
    if hours <= 0:                          # only by hand: nothing is held back
        return {**out, "known": True}
    if running():
        return out
    from . import storage, training_archive, training_lock, training_mirror
    if storage.touches_training():          # v0.181.282: a store is being shrunk
        return out
    try:
        if not Path(svc.capture.store.path).exists():
            return out
    except Exception:                                             # noqa: BLE001
        return out
    s = status(svc)
    run, early = s["run"], _early_used(svc)
    failed, tried = _failed(svc, run), _tried(run)
    if run.get("state") == "done" and early and not failed:
        _set_early(svc, "")                       # a good build: the next failure gets its try
    # v0.181.335: a failed build tries once more soon (the next hourly pass at least
    # ERROR_RETRY_S after it), then keeps the usual schedule. One early try per run of
    # failures: _start marks it when the worker starts
    build = (failed and not early and tried > 0 and now - tried >= ERROR_RETRY_S) or \
        now - max(tried, _built(svc, run)) >= hours * 3600
    wait = (s.get("mirror") or {}).get("waiting", {})
    others = int(wait.get("files") or 0) - int(wait.get("careful") or 0)
    take_in = run.get("state") == "stopped" or others > 0 or \
        bool(wait.get("careful")) and training_mirror.fits(svc)    # else it would start every hour for nothing
    out["known"] = True
    if not (build or take_in):
        return out
    if build:
        out["held"] = _older_first(svc) or no_room(svc)
        build = not out["held"]
    if training_lock.holder() in ("archive", "rewrite"):  # the archive is copied, or cleaned again
        return out
    try:
        # the archive has its turn first, once: a run here would make it wait again. When it is
        # due at every pass (a short interval, a copy that frees nothing) the two take turns
        if training_archive.due(svc, now) and \
                float(training_archive.last(svc).get("finished") or 0) <= _ended(run):
            return out
    except Exception:                                             # noqa: BLE001
        pass
    free = _free(svc)
    if free is not None and free < TAKE_IN_ROOM:
        out["held"] = out["held"] or f"only {free / 1e9:.1f} GB free on the router: nothing is taken in"
        return out
    out.update(build=build, go=build or take_in)
    return out


def due(svc, now: Optional[float] = None) -> bool:
    return plan(svc, now)["go"]


def page(svc) -> dict:
    """status() for the page, with why a build that is due is held and whether the last one
    that was tried gave no version."""
    s = status(svc)
    return {**s, "held": plan(svc)["held"],
            "failed": s["run"].get("state") != "running" and _failed(svc, s["run"])}


_START_LOCK = threading.Lock()      # v0.181.340: one start at a time (both run in threads)


def start(svc, build: bool = True) -> dict:
    """Start the worker. `build` False: it takes records in and writes no version."""
    if not _START_LOCK.acquire(blocking=False):
        return status(svc)              # another start is reading the leave-out list
    try:
        if running():
            return status(svc)
        return _start_one(svc, build)
    finally:
        _START_LOCK.release()


def _start_one(svc, build: bool = True) -> dict:
    from . import training_lock
    # v0.181.297: never beside the archive copy (training_lock.py); the hold lasts as long
    # as the worker's process does
    if not training_lock.acquire("prep", alive=lambda: True):
        return {**status(svc), "refused": ("older archive files are being cleaned again; press Stop there first, "
                                           "or wait: a dataset that is due is built between two of them"
                                           if training_lock.holder() == "rewrite" else
                                           "the archive is copying the training stores; the "
                                           "dataset is built when it has finished")}
    try:
        tidy(svc, mine=True)
        why = no_room(svc) if build else ""
        if why:
            training_lock.release("prep")
            return {**status(svc), "refused": why}
        return _start(svc, build)
    except BaseException:
        training_lock.release("prep")
        raise


def _start(svc, build: bool = True) -> dict:
    from . import training_lock
    d = _dirs(svc)
    d["root"].mkdir(parents=True, exist_ok=True)
    try:
        d["stop"].unlink()
    except OSError:
        pass
    cfg = _cfg(svc)
    cmd = [sys.executable, "-m", "foundry_router.training_prep_worker",
           "--capture", str(svc.capture.store.path), "--store", str(d["store"]),
           "--out", str(d["out"]), "--status", str(d["status"]),
           "--router-db", str(getattr(svc.db, "path", "") or ""),
           "--incoming", str(d["incoming"]),
           "--unbound", str(getattr(cfg, "prep_unbound_project", "chat") or "chat"),
           "--name", NAME, "--max-tokens", str(int(getattr(cfg, "prep_max_tokens", 32768) or 32768))]
    cmd += ["--nested", "json"]              # v0.181.297: tools / meta as JSON strings
    if not getattr(cfg, "prep_worked_examples", True):
        cmd.append("--no-worked-examples")
    for name in getattr(cfg, "prep_leave_out_writers", None) or []:
        cmd.append(f"--leave-out-writer={name}")
    if not build:
        cmd.append("--take-in-only")
    cmd += ["--bench", str(Path(svc.capture.data_dir) / "bench")]   # v0.181.372 (05/T2)
    why = ("the users or owners could not be read, so the dataset is not built (it would "
           "hold users' rows)")
    try:
        lo = leave_out(svc)                  # v0.181.326 (D15)
        lo["moved"] = moved_sessions(svc, lo)   # v0.181.340
        # v0.181.434: the sprints the fixed test tasks were cut from
        cc = getattr(svc, "control", None)
        lo["tests"] = cc.test_sprints() if cc is not None else {}
        known = _secrets(svc)
    except Exception as e:                                       # noqa: BLE001
        import logging
        from foundry_training.redact import SecretsUnknown
        if isinstance(e, SecretsUnknown):
            why = f"the dataset waits: {e}"
            logging.getLogger(__name__).warning("training dataset: %s", why)
        else:
            logging.getLogger(__name__).exception("training dataset: the leave-out list failed")
        training_lock.release("prep")
        try:
            # the last run's finish and dataset stay: the next tick tries again
            try:
                prev = json.loads(d["status"].read_text(encoding="utf-8"))
                prev = prev if isinstance(prev, dict) else {}
            except (OSError, ValueError):
                prev = {}
            if build and _failed(svc, prev):
                _set_early(svc, "1")              # v0.181.335: this was the early try
            d["status"].write_text(json.dumps({**{k: prev[k] for k in ("finished", "dataset", "built", "tried")
                                                  if k in prev},
                                               "state": "error", "phase": "", "error": why,
                                               "building": build,
                                               "error_ts": time.time()}),
                                   encoding="utf-8")
        except OSError:
            pass
        return {**status(svc), "refused": why}
    lo_file = d["root"] / "prep-leave-out.json"
    lo_file.write_text(json.dumps({k: lo[k] for k in ("at", "spans", "accounts", "projects",
                                                      "clients", "moved", "tests") if k in lo}),
                       encoding="utf-8")
    cmd += ["--leave-out", str(lo_file)]
    prev = status(svc)["run"]
    failed = _failed(svc, prev)
    now = time.time()
    # the worker carries these on: a run that only takes records in builds nothing
    kept = {"built": _built(svc, prev), "tried": now if build else _tried(prev), "building": build}
    if prev.get("dataset"):
        kept["dataset"] = prev["dataset"]
    d["status"].write_text(json.dumps({"state": "running", "phase": "starting", "started": now,
                                       "records": 0, **kept}), encoding="utf-8")
    if failed and build:
        _set_early(svc, "1")                      # v0.181.335: the early try after a failure
    cmd.append("--secrets-stdin")
    p = _proc["p"] = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL,
                                      cwd=str(Path(__file__).resolve().parent.parent))
    _tell_secrets(known, getattr(p, "stdin", None))
    training_lock.set_alive("prep", running)
    return status(svc)


def _secrets(svc) -> list:
    """The secrets the router knows now, for the export's last redaction. SecretsUnknown when
    they cannot be read, or some rows wait to be cleaned once more: then nothing is built."""
    from foundry_training.redact import SecretsUnknown

    from . import clean_again
    from .training_vault import known_secrets
    known = sorted(known_secrets(svc))
    if why := clean_again.why(svc):
        raise SecretsUnknown(why)
    return known


def _tell_secrets(known: list, pipe) -> None:
    """Through the worker's input, never a file or an argument."""
    if pipe is None:
        return
    try:
        with pipe:
            pipe.write(json.dumps(known).encode("utf-8"))
    except OSError:
        pass                             # the worker is gone; its status says why


LEFT_OUT = """CREATE TABLE IF NOT EXISTS training_users_rows (
    kind TEXT NOT NULL, name TEXT NOT NULL, user TEXT NOT NULL, first_ts REAL NOT NULL,
    PRIMARY KEY (kind, name, user))"""
# v0.181.331 (D43): who owned each project and key, and when. A user's rows stay out only for
# the time that user owned it; spans are kept for good (rebuilt datasets read them too).
# `admin`: the owner was nobody or an enabled admin while the span was open (a later promotion
# never lets a user's time in; only the tick does).
SPANS = """CREATE TABLE IF NOT EXISTS training_owner_spans (
    kind TEXT NOT NULL, name TEXT NOT NULL, user TEXT NOT NULL, start_ts REAL NOT NULL,
    end_ts REAL, admin INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (kind, name, user, start_ts))"""
META = "CREATE TABLE IF NOT EXISTS training_spans_meta (k TEXT PRIMARY KEY, v TEXT)"
# v0.181.340 (gap audit): each span's session read, kept so a router start carries on from
# where the last read stopped instead of reading every span's rows again
READS = ("CREATE TABLE IF NOT EXISTS training_session_reads (k TEXT PRIMARY KEY, store TEXT, "
         "span_end REAL, to_id INTEGER, sets TEXT, fp_id INTEGER, fp_uid TEXT)")
SAVE_EVERY_S = 300          # a read that saw new rows is kept at most this often (and at once
                            # when it is a span's first)
GONE = "(gone)"          # a deleted user's rows: left out for good
KINDS = ("project", "client", "account")   # account: a user's own sign-in (client user:<name>)
# a call is captured when it ends: one that ends this long after a move is still tested
# against the owner before it (a long agent call started in the user's time stays out)
CALL_MARGIN_S = 1800.0
# a dataset build tests each call against one snapshot of the owners: a call stamped up to this
# long after it waits for the next build (later than that, the stamp is a clock error and the
# spans decide)
LATE_WINDOW_S = 86400.0
_SESSIONS: dict = {}       # (store, kind, name, start) -> session set read so far
_SESS_LOCK = threading.Lock()
SESSION_STEP = 20000       # captured rows read per query (other reads go between)
_LOCK = threading.RLock()  # every span read-and-write (a stale read never undoes a change)


def _ensure(db) -> None:
    if not getattr(db, "_training_owner_spans", False):
        db.execute(LEFT_OUT)
        db.execute(SPANS)
        db.execute(META)
        db.execute(READS)
        for col in ("fp_id INTEGER", "fp_uid TEXT"):     # a table made before the fingerprint
            try:
                db.execute("ALTER TABLE training_session_reads ADD COLUMN " + col)
            except Exception as e:                                # noqa: BLE001
                if "duplicate column" not in str(e).lower():
                    raise
        db._training_owner_spans = True


def _users(svc) -> dict:
    return {r["name"]: r for r in svc.db.query(
        "SELECT name, role, enabled, training_include FROM users")}


def _is_admin(users: dict, owner: str) -> int:
    """1 for nobody (the first admin's) or an enabled admin; 0 for a user, a deleted one, or a
    name no user has."""
    if owner == "":
        return 1
    r = users.get(owner)
    return int(bool(r) and r["role"] == "admin" and bool(r["enabled"]))


def _project_names(svc) -> list:
    names = getattr(getattr(svc, "automation", None), "project_names", None)
    if names is not None:
        return list(names())
    from .machines import _project_ids
    return _project_ids(svc)


def _current(svc) -> dict:
    """{(kind, name): owner} now: a project's owner given by name ("" when none: the first
    admin's), a key's owner ("" when none), and each user's own sign-in (theirs)."""
    from . import owners as O
    cur = {("project", p): str(o or "") for p, o in O._explicit_projects(svc).items()}
    for p in _project_names(svc):
        cur.setdefault(("project", p), "")
    for u in svc.db.query("SELECT name FROM users"):
        cur[("account", str(u["name"]))] = str(u["name"])
    for c in svc.config_store.config.clients or []:
        if getattr(c, "name", ""):
            cur[("client", str(c.name))] = str(getattr(c, "owner", "") or "")
    return cur


def _meta(db, k: str) -> Optional[str]:
    r = db.query("SELECT v FROM training_spans_meta WHERE k=?", (k,))
    return r[0]["v"] if r else None


def _set_meta(db, k: str, v) -> None:
    db.execute("INSERT OR REPLACE INTO training_spans_meta (k, v) VALUES (?, ?)", (k, str(v)))


def _ready(svc) -> None:
    """The tables, and once: v0.181.326's left-out names become spans from the beginning of
    time (to now, or still open while that user still owns the name: when they were the
    user's is not known, so all of it stays out), and every project and key's owner now opens
    its span from the beginning of time too (a user's history before this release stays out;
    an admin's span changes nothing)."""
    _ensure(svc.db)
    if getattr(svc.db, "_training_spans_ready", False):
        return
    with _LOCK:
        if _meta(svc.db, "migrated") is None:
            now = time.time()
            users = _users(svc)
            cur = _current(svc)
            for r in svc.db.query("SELECT kind, name, user FROM training_users_rows"):
                # still theirs (and still a user): it stays open; an admin's time starts now
                still = cur.get((r["kind"], r["name"])) == r["user"] \
                    and not _is_admin(users, r["user"])
                svc.db.execute("INSERT OR IGNORE INTO training_owner_spans (kind, name, user, "
                               "start_ts, end_ts, admin) VALUES (?,?,?,?,?,0)",
                               (r["kind"], r["name"], r["user"], 0.0, None if still else now))
                if cur.get((r["kind"], r["name"])) == r["user"] and not still:
                    _open(svc.db, r["kind"], r["name"], r["user"], now, 1)
            for (kind, name), owner in cur.items():
                _open(svc.db, kind, name, owner, 0.0, _is_admin(users, owner))
            _set_meta(svc.db, "migrated", now)
            _set_meta(svc.db, "observed", now)
        svc.db._training_spans_ready = True


def _open(db, kind: str, name: str, owner: str, ts: float, admin: int,
          close_at: Optional[float] = None) -> None:
    """`owner` holds it from `ts`. `close_at`: a user's span this ends lasts at least until
    then (a change found late: both spans count, more is left out, never less)."""
    rows = db.query("SELECT user, start_ts, admin FROM training_owner_spans WHERE kind=? AND "
                    "name=? AND end_ts IS NULL", (kind, name))
    if len(rows) == 1 and rows[0]["user"] == owner and int(rows[0]["admin"]) == int(admin):
        now = time.time()
        if not int(admin) and now < float(rows[0]["start_ts"]):
            # the clock went back below a user's start: their span starts earlier
            db.execute("UPDATE OR IGNORE training_owner_spans SET start_ts=? WHERE kind=? AND "
                       "name=? AND user=? AND start_ts=? AND end_ts IS NULL",
                       (min(ts, now), kind, name, owner, rows[0]["start_ts"]))
        return
    if any(r["user"] == owner and int(r["admin"]) == int(admin) for r in rows) and len(rows) > 1:
        # a migrated span still open beside the owner's own: keep the owner's, close the rest
        keep = max((r for r in rows if r["user"] == owner and int(r["admin"]) == int(admin)),
                   key=lambda r: float(r["start_ts"]))
        rows = [r for r in rows if r is not keep]
        start = max([ts] + [float(r["start_ts"]) + 1e-6 for r in rows])
        for r in rows:
            db.execute("UPDATE training_owner_spans SET end_ts=? WHERE kind=? AND name=? AND "
                       "user=? AND start_ts=? AND end_ts IS NULL",
                       (start, kind, name, r["user"], r["start_ts"]))
        return
    # a user's time starts when it started, even when the clock went back; an admin's after
    # the open span (more is left out, never less)
    start = ts if (rows and not admin) else max([ts] + [float(r["start_ts"]) + 1e-6
                                                        for r in rows])
    try:
        seen = float(_meta(db, "observed") or 0)
    except ValueError:
        seen = 0.0
    for r in rows:
        end = start
        if not int(r["admin"]) and close_at is not None:
            end = max(end, close_at)
        if not int(r["admin"]) and end <= float(r["start_ts"]):
            # the clock went back: a user's span never shrinks to nothing
            end = max(float(r["start_ts"]) + 1e-6, seen, time.time())
        db.execute("UPDATE training_owner_spans SET end_ts=? WHERE kind=? AND name=? AND user=? "
                   "AND start_ts=? AND end_ts IS NULL", (end, kind, name, r["user"],
                                                         r["start_ts"]))
    db.execute("INSERT INTO training_owner_spans (kind, name, user, start_ts, end_ts, admin) "
               "VALUES (?,?,?,?,NULL,?) ON CONFLICT(kind, name, user, start_ts) DO UPDATE SET "
               "end_ts=NULL, admin=MIN(admin, excluded.admin)",
               (kind, name, owner, start, int(admin)))


def observe(svc, kind: str, name: str, owner: str, ts: Optional[float] = None) -> None:
    """v0.181.331 (D43): `kind` ("project" or "client") `name` belongs to `owner` ("" for
    nobody: the first admin's) from now on. Called at every owner change (the Owners card, a
    key saved on any page, a project made or given back) and at each export."""
    if kind not in KINDS or not name:
        return
    _ready(svc)
    with _LOCK:
        owner = str(owner or "")
        _open(svc.db, kind, str(name), owner, time.time() if ts is None else float(ts),
              _is_admin(_users(svc), owner))


def remember(svc, kind: str, name: str, owner: str) -> None:
    """v0.181.326's name, kept for callers: the owner now (see observe)."""
    observe(svc, kind, name, owner)


def observe_all(svc) -> None:
    """Every project and key's owner now, read and written under one lock. A change found here
    (a hook that failed or never ran) that gives a name to a user starts at the last time
    every owner was known (more is left out, never less); one that takes it away starts now."""
    _ready(svc)
    with _LOCK:
        now = time.time()
        try:
            since = float(_meta(svc.db, "observed") or now)
        except ValueError:
            since = 0.0
        users = _users(svc)
        for (kind, name), owner in _current(svc).items():
            admin = _is_admin(users, owner)
            _open(svc.db, kind, name, owner, now if admin else min(since, now), admin,
                  close_at=now)
        _set_meta(svc.db, "observed", now)


def forget_user(svc, user: str) -> None:
    """A deleted user's rows stay out for good: their spans become GONE's (a user made again
    under the name never ticks them back in); what they owned opens under its owner now."""
    _ready(svc)
    with _LOCK:
        for r in svc.db.query("SELECT kind, name, start_ts, end_ts, admin FROM "
                              "training_owner_spans WHERE user=?", (user,)):
            key = (r["kind"], r["name"], GONE, r["start_ts"])
            have = svc.db.query("SELECT end_ts, admin FROM training_owner_spans WHERE kind=? "
                                "AND name=? AND user=? AND start_ts=?", key)
            if not have:                       # an admin's time stays an admin's (it goes in)
                svc.db.execute("UPDATE training_owner_spans SET user=? WHERE kind=? AND name=? "
                               "AND user=? AND start_ts=?",
                               (GONE, r["kind"], r["name"], user, r["start_ts"]))
                continue
            # one there already: it covers the longer of the two (open beats any end), and is
            # left out when either was
            a, b = have[0]["end_ts"], r["end_ts"]
            end = None if a is None or b is None else max(float(a), float(b))
            adm = min(int(have[0]["admin"]), int(r["admin"]))
            svc.db.execute("UPDATE training_owner_spans SET end_ts=?, admin=? WHERE kind=? AND "
                           "name=? AND user=? AND start_ts=?", (end, adm, *key))
            svc.db.execute("DELETE FROM training_owner_spans WHERE kind=? AND name=? AND user=? "
                           "AND start_ts=?", (r["kind"], r["name"], user, r["start_ts"]))
        svc.db.execute("UPDATE OR IGNORE training_users_rows SET user=? WHERE user=?",
                       (GONE, user))
        svc.db.execute("DELETE FROM training_users_rows WHERE user=?", (user,))
    observe_all(svc)


def _clients_saved(svc):
    def cb(before: dict, after: dict) -> None:
        for c in after.get("clients") or []:
            if isinstance(c, dict) and c.get("name"):
                try:
                    observe(svc, "client", str(c["name"]), str(c.get("owner") or ""))
                except Exception:                                # noqa: BLE001
                    import logging
                    logging.getLogger(__name__).exception("training: key owner not noted "
                                                          "(the next export notes it)")
    return cb


def _user_changed(svc):
    def cb(name: str) -> None:
        try:
            observe_all(svc)          # a role or enabled change: the owner's spans follow it
        except Exception:                                        # noqa: BLE001
            import logging
            logging.getLogger(__name__).exception("training: a user's change not noted")
    return cb


def install(svc) -> None:
    """Note every key owner change, whichever page makes it, and every user's role change;
    spans start at the router's start (v0.181.326's names become spans once)."""
    cs = svc.config_store
    cs.on_saved = getattr(cs, "on_saved", [])
    cs.on_saved.append(_clients_saved(svc))
    try:
        from . import users as U
        u = U.store_svc(svc)
        u.changed_hooks = getattr(u, "changed_hooks", [])
        u.changed_hooks.append(_user_changed(svc))
        observe_all(svc)
    except Exception:                                            # noqa: BLE001
        import logging
        logging.getLogger(__name__).exception("training: owners not noted at start")


def leave_out(svc) -> dict:
    """v0.181.331 (D43): what an export leaves out: every project's and key's rows from the
    time a user owned it, and the calls a user made with their own sign-in while they were a
    user (unless that user is ticked "include in training exports" on Access → Users; an
    owner who was an enabled admin then, or nobody, goes in), a deleted user's for good. Rows
    from before or after a user's time go in. Everything stays in the store and the archive,
    tagged. Raises when the users or owners cannot be read (nothing is exported, rather than
    an export with a user's rows).
    {"at": time, "users": [...], "spans": [{"kind", "name", "start", "end"}],
     "projects": [names], "clients": [names]} (projects / clients: every name with a
    left-out span)."""
    from . import users as U
    U.store_svc(svc)
    observe_all(svc)
    with _LOCK:
        at = time.time()
        rows = _users(svc)
        spans = svc.db.query("SELECT kind, name, user, start_ts, end_ts, admin FROM "
                             "training_owner_spans")

    def ticked(user: str) -> bool:
        r = rows.get(user)
        return bool(r) and bool(r["training_include"])
    kept = [r for r in spans if not int(r["admin"]) and not ticked(r["user"])]
    return {"at": at,
            "users": sorted({r["user"] for r in kept}),
            "spans": [{"kind": r["kind"], "name": r["name"], "start": float(r["start_ts"]),
                       "end": None if r["end_ts"] is None else float(r["end_ts"])}
                      for r in sorted(kept, key=lambda r: (r["kind"], r["name"], r["start_ts"]))],
            "projects": sorted({r["name"] for r in kept if r["kind"] == "project"}),
            "clients": sorted({r["name"] for r in kept if r["kind"] == "client"})}


def user_test(svc):
    """v0.181.371: a function (project_id, client_id, ts) -> whose call it was: the non-admin
    user who owned its project or its key at that time ("" = an admin's or nobody's; "?" =
    more than one user's, or no time to tell by). For the recall index (recall.py)."""
    from . import users as U
    U.store_svc(svc)
    observe_all(svc)
    spans: dict = {}
    for r in svc.db.query("SELECT kind, name, user, start_ts, end_ts, admin FROM "
                          "training_owner_spans"):
        if not int(r["admin"]):
            spans.setdefault((r["kind"], r["name"]), []).append(
                (float(r["start_ts"]), float("inf") if r["end_ts"] is None
                 else float(r["end_ts"]) + CALL_MARGIN_S, r["user"]))

    def whose(project_id, client_id, ts) -> str:
        cid = str(client_id or "")
        got = spans.get(("project", str(project_id or "")), []) + spans.get(("client", cid), [])
        if cid.startswith("user:"):
            got = got + spans.get(("account", cid[5:].split(":", 1)[0]), [])
        if not got:
            return ""
        try:
            t = float(ts or 0)
        except (TypeError, ValueError):
            t = 0.0
        who = {u for a, b, u in got if a <= t < b} if t > 0 else {"?"}
        return "" if not who else who.pop() if len(who) == 1 else "?"
    return whose


def moved_sessions(svc, lo: dict) -> list:
    """v0.181.340 (gap audit): [[client, session, ts]] for every session a left-out row began
    under a key: the same key going on with that session in another project from that time on
    is left out of a dataset build too (the build cuts a session only within its project).
    Raises when the captured rows cannot be read (the build is then refused)."""
    sets = _session_sets(svc, lo)
    firsts = {(k[0][len(CLIENT_MARK):], k[1]): f for k, f in sets.items()
              if k[0].startswith(CLIENT_MARK) and k[0] != CLIENT_MARK}
    if not firsts:
        return []
    st = svc.capture.store
    ids = sorted(set(firsts.values()))
    ts: dict = {}
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        q = "SELECT id, ts FROM capture_records WHERE id IN (%s)" % ",".join("?" * len(part))
        for r in st.ro_query(q, part):
            ts[int(r["id"])] = r["ts"]
    out = []
    for (client, sess), f in sorted(firsts.items()):
        t = ts.get(f)
        out.append([client, sess, float(t) if isinstance(t, (int, float)) else None])
    return out


def span_test(lo: dict, late: bool = True):
    """A test (project_id, client_id, ts): True when the row is a left-out user's: in a
    left-out span of its project, its key, or (client user:<name>) its user's own sign-in (a
    call ending up to CALL_MARGIN_S after the span still counts), or with no time (or 0)
    while one of those has a span. With `late` (a dataset build), "late" for a row stamped
    after the snapshot `at` (up to LATE_WINDOW_S): it waits for the next build. None when
    nothing can be left out."""
    spans: dict = {}
    for x in lo.get("spans") or []:
        spans.setdefault((x["kind"], x["name"]), []).append(
            (float(x["start"]), float("inf") if x.get("end") is None else float(x["end"])))
    if "spans" not in lo:
        # an older leave-out list (names only): the whole time
        for p in lo.get("projects") or []:
            spans[("project", p)] = [(float("-inf"), float("inf"))]
        for c in lo.get("clients") or []:
            spans[("client", c)] = [(float("-inf"), float("inf"))]
    at = lo.get("at") if late else None
    at = float(at) if isinstance(at, (int, float)) and not isinstance(at, bool) else None
    moved: dict = {}

    def add_moved(client, sess, t0) -> None:
        """A session a left-out call began under `client`: its later calls under that key, in
        any project, are left out (the build adds the ones it finds in the training store)."""
        if not client or not sess:
            return
        client, sess = str(client), str(sess)
        t0 = float(t0) if isinstance(t0, (int, float)) and not isinstance(t0, bool) else None
        prev = moved.get((client, sess), "unset")
        moved[(client, sess)] = t0 if prev == "unset" else (
            None if prev is None or t0 is None else min(prev, t0))
    for m in lo.get("moved") or []:
        try:
            add_moved(m[0], m[1], m[2])
        except (TypeError, IndexError, KeyError):
            continue
    if not spans and at is None and not moved:
        return None

    def hit(key, t) -> bool:
        got = spans.get(key)
        if not got:
            return False
        if t is None:
            return True
        return any(a <= t < b + CALL_MARGIN_S for a, b in got)

    def test(project_id, client_id, ts, session=None):
        try:
            t = float(ts)
            t = t if t > 0 else None
        except (TypeError, ValueError):
            t = None
        cid = str(client_id or "")
        if at is not None and t is not None and at < t <= at + LATE_WINDOW_S:
            return "late"
        if cid.startswith("user:"):
            if hit(("account", cid[5:].split(":", 1)[0]), t):
                return True
        if session and (cid, str(session)) in moved:
            t0 = moved[(cid, str(session))]
            if t0 is None or t is None or t >= t0:
                return True
        return hit(("project", str(project_id or "")), t) or hit(("client", cid), t)
    test.wants_session = True            # v0.181.340: the build passes the session id
    if spans or moved:
        test.add_moved = add_moved       # nobody left out: the build reads nothing more
    return test


def _first_id_from(st, ts: float) -> Optional[int]:
    got = st.ro_query("SELECT MIN(id) AS m FROM capture_records WHERE ts >= ?", [ts])
    return int(got[0]["m"]) if got and got[0]["m"] is not None else None


def _read_span(st, x: dict, c: dict, top: int) -> None:
    """Adds to c["sets"] {(project, session): first id} the captured rows of span x from
    c["to"] up to `top`, in steps of SESSION_STEP rows (other reads go between them)."""
    a = float(x["start"])
    b = float("inf") if x.get("end") is None else float(x["end"]) + CALL_MARGIN_S
    start = c["to"] + 1
    if c["to"] == 0:
        first = _first_id_from(st, a)
        if first is None:
            c["to"] = top
            c["dirty"] = True
            return
        start = max(start, first)
    if x["kind"] == "project":
        cond, extra = "project_id = ?", [x["name"]]
    elif x["kind"] == "client":
        cond, extra = "client_id = ?", [x["name"]]
    else:
        pre = f"user:{x['name']}"
        cond, extra = "(client_id = ? OR substr(client_id, 1, ?) = ?)", [pre, len(pre) + 1,
                                                                        pre + ":"]
    q = ("SELECT project_id, session_id, client_id, MIN(id) AS f FROM capture_records WHERE id "
         "BETWEEN ? AND ? AND ts >= ? AND ts < ? AND session_id IS NOT NULL AND session_id != '' "
         "AND " + cond + " GROUP BY project_id, session_id, client_id")
    sets = c["sets"]
    while start <= top:
        end = min(top, start + SESSION_STEP - 1)
        for r in st.ro_query(q, [start, end, a, b if b != float("inf") else 1e300] + extra):
            f = int(r["f"])
            ks = [(str(r["project_id"] or ""), str(r["session_id"]))]
            if r["client_id"]:
                # v0.181.340: the same key going on with the session in another project (a
                # row with no key is followed only within its project, as the build does)
                ks.append((CLIENT_MARK + str(r["client_id"]), str(r["session_id"])))
            for k in ks:
                if sets.get(k, f + 1) > f:
                    sets[k] = f
                    c["changed"] = True
        start = end + 1
        c["to"] = end
        c["dirty"] = True
    c["to"] = max(c["to"], top)


CLIENT_MARK = "\x00client:"   # a sets key of (CLIENT_MARK + client_id, session): never a project id


def _store_name(st) -> str:
    return str(getattr(st, "path", "") or getattr(st, "db_path", "") or id(st))


def _read_key(x: dict) -> str:
    return f"{x['kind']}\x1f{x['name']}\x1f{float(x['start'])!r}"


def _load_read(svc, st, x: dict, top: int) -> Optional[dict]:
    """The kept read of span x (v0.181.340), or None when there is none, it is for another
    capture store or another end, it read past the store's newest row, or the row it noted
    last is gone or another (a store replaced or restored: read again)."""
    try:
        _ensure(svc.db)
        r = svc.db.query_one("SELECT store, span_end, to_id, sets, fp_id, fp_uid FROM "
                             "training_session_reads WHERE k=?", (_read_key(x),))
    except Exception:                                            # noqa: BLE001
        return None
    if not r or r["store"] != _store_name(st) or r["span_end"] != x.get("end") \
            or int(r["to_id"] or 0) > top or _fingerprint(st, int(r["to_id"] or 0)) != (
                r["fp_id"], r["fp_uid"]):
        return None
    try:
        sets = {(str(p), str(s)): int(f) for p, s, f in json.loads(r["sets"] or "[]")}
    except (ValueError, TypeError):
        return None
    return {"end": x.get("end"), "to": int(r["to_id"] or 0), "sets": sets,
            "saved_at": time.time()}


def _fingerprint(st, to: int) -> tuple:
    """(id, record_uid) of the newest captured row at or below `to`, (None, None) when none."""
    got = st.ro_query("SELECT id, record_uid FROM capture_records WHERE id <= ? ORDER BY id "
                      "DESC LIMIT 1", [int(to)])
    if not got:
        return (None, None)
    return (int(got[0]["id"]), None if got[0]["record_uid"] is None
            else str(got[0]["record_uid"]))


def _save_read(svc, st, x: dict, c: dict, now: Optional[float] = None) -> None:
    now = time.time() if now is None else now
    if c.get("saved_at") is not None and now - c["saved_at"] < SAVE_EVERY_S:
        return                       # the rows since are read again after a restart
    try:
        _ensure(svc.db)
        fp_id, fp_uid = _fingerprint(st, int(c["to"]))
        if c.get("saved_at") is not None and not c.get("changed"):
            # the sets are as kept: only how far the read got (a row that is gone makes the
            # update miss, and the next start reads again)
            svc.db.execute("UPDATE training_session_reads SET to_id=?, fp_id=?, fp_uid=? "
                           "WHERE k=? AND store=?", (int(c["to"]), fp_id, fp_uid,
                                                     _read_key(x), _store_name(st)))
        else:
            svc.db.execute("INSERT OR REPLACE INTO training_session_reads (k, store, span_end, "
                           "to_id, sets, fp_id, fp_uid) VALUES (?,?,?,?,?,?,?)",
                           (_read_key(x), _store_name(st), x.get("end"), int(c["to"]),
                            json.dumps([[p, s, f] for (p, s), f in sorted(c["sets"].items())]),
                            fp_id, fp_uid))
        c["dirty"] = False
        c["changed"] = False
        c["saved_at"] = now
    except Exception:                                            # noqa: BLE001
        pass                         # kept in memory; read again after a restart


def _drop_reads(svc, keep: set) -> None:
    try:
        _ensure(svc.db)
        for r in svc.db.query("SELECT k FROM training_session_reads"):
            if r["k"] not in keep:
                svc.db.execute("DELETE FROM training_session_reads WHERE k=?", (r["k"],))
    except Exception:                                            # noqa: BLE001
        pass


def _session_sets(svc, lo: dict, top: Optional[int] = None) -> dict:
    """{(project, session): the id of its first left-out row}, and {(CLIENT_MARK + key,
    session): the same} (v0.181.340: the key going on with it in another project): from
    every span, ended or open (a session that went on after a user's time, another key or
    another project continuing it). Each span's rows are read once, then only the rows
    captured since (a row stamped late is still found), and the read is kept in the router
    database; one reader at a time."""
    want = list(lo.get("spans") or [])
    if not want:
        return {}
    st = svc.capture.store
    with _SESS_LOCK:
        if top is None:
            top = capture_top(svc)
        out: dict = {}
        live = set()
        for x in want:
            k = (id(st), x["kind"], x["name"], float(x["start"]))
            live.add(k)
            c = _SESSIONS.get(k)
            if c is None or c["end"] != x.get("end"):
                c = _load_read(svc, st, x, top) or {"end": x.get("end"), "to": 0, "sets": {}}
                _SESSIONS[k] = c
            _read_span(st, x, c, top)
            if c.get("dirty"):
                _save_read(svc, st, x, c)
            for kk, f in c["sets"].items():
                out[kk] = min(f, out.get(kk, f))
        gone = [k for k in _SESSIONS if k not in live]
        for k in gone:
            del _SESSIONS[k]
        if gone:
            _drop_reads(svc, {_read_key(x) for x in want})
    return out


def left_out_rows(svc, lo: Optional[dict] = None, top: Optional[int] = None):
    """A test for captured rows (D43): True when the row is a left-out user's (span_test), or
    when an earlier row of its session in its project was (a later call repeats the
    conversation before it). None when nothing is left out. Raises when the captured rows
    cannot be read (the caller refuses rather than guess)."""
    lo = leave_out(svc) if lo is None else lo
    t = span_test(lo, late=False)
    if t is None:
        return None
    sets = _session_sets(svc, lo, top)

    def row(r) -> bool:
        if t(r.get("project_id"), r.get("client_id"), r.get("ts")):
            return True
        sid = str(r.get("session_id") or "")
        if not sid:
            return False
        cid = str(r.get("client_id") or "")
        fs = [x for x in (sets.get((str(r.get("project_id") or ""), sid)),
                          sets.get((CLIENT_MARK + cid, sid)) if cid else None)
              if x is not None]
        if not fs:
            return False
        f = min(fs)
        try:
            return f < int(r.get("id"))
        except (TypeError, ValueError):
            return True
    return row


def capture_top(svc) -> int:
    """The newest captured row's id: an export serves rows up to it, and the owners it reads
    after this cover every one of them."""
    got = svc.capture.store.ro_query("SELECT MAX(id) AS m FROM capture_records")
    return int(got[0]["m"] or 0) if got else 0


def stop(svc) -> dict:
    """Ask the worker to stop after the batch it is on; it is ended if it has not
    within ten seconds. What it has read stays; the next run carries on."""
    d = _dirs(svc)
    p = _proc["p"]
    if running():
        try:
            d["stop"].write_text("stop", encoding="utf-8")
        except OSError:
            pass
        try:
            p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            p.terminate()
    return status(svc)
