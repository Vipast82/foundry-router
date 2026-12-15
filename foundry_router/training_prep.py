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
due. Settings (training_capture.*): `prep_hours` (0 = never on its own),
`prep_max_tokens`, `prep_unbound_project`.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional

NAME = "all-sessions"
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


def due(svc, now: Optional[float] = None) -> bool:
    hours = int(getattr(_cfg(svc), "prep_hours", 24) or 0)
    if hours <= 0 or running():
        return False
    from . import storage, training_lock
    if storage.touches_training():          # v0.181.282: a store is being shrunk
        return False
    if training_lock.holder() == "archive":  # v0.181.297: the archive is copying the stores
        return False
    try:
        if not Path(svc.capture.store.path).exists():
            return False
    except Exception:                                             # noqa: BLE001
        return False
    s = status(svc)
    run = s["run"]
    if run.get("state") == "stopped":
        return True                                               # unfinished: carry on
    early = _early_used(svc)
    if run.get("state") == "done" and early:
        _set_early(svc, "")                       # a good build: the next failure gets its try
    if run.get("state") == "error" and not early:
        # v0.181.335: a failed build tries once more soon (the next hourly pass at least
        # ERROR_RETRY_S after it), then keeps the usual schedule; it waited prep_hours before.
        # One early try per run of failures: _start marks it when the worker starts
        at = float(run.get("error_ts") or 0)
        if at and (now or time.time()) - at >= ERROR_RETRY_S:
            return True
    if (s.get("mirror") or {}).get("waiting", {}).get("files"):
        return True                            # another machine sent records: take them in
    return (now or time.time()) - float(run.get("finished") or 0) >= hours * 3600


def start(svc) -> dict:
    if running():
        return status(svc)
    from . import training_lock
    # v0.181.297: never beside the archive copy (training_lock.py); the hold lasts as long
    # as the worker's process does
    if not training_lock.acquire("prep", alive=lambda: True):
        return {**status(svc), "refused": "the archive is copying the training stores; the "
                                          "dataset is built when it has finished"}
    try:
        return _start(svc)
    except BaseException:
        training_lock.release("prep")
        raise


def _start(svc) -> dict:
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
    try:
        lo = leave_out(svc)                  # v0.181.326 (D15)
    except Exception:                                            # noqa: BLE001
        import logging
        logging.getLogger(__name__).exception("training dataset: the leave-out list failed")
        training_lock.release("prep")
        why = ("the users or owners could not be read, so the dataset is not built (it would "
               "hold users' rows)")
        try:
            # the last run's finish and dataset stay: the next tick tries again
            try:
                prev = json.loads(d["status"].read_text(encoding="utf-8"))
                prev = prev if isinstance(prev, dict) else {}
            except (OSError, ValueError):
                prev = {}
            if prev.get("state") == "error":
                _set_early(svc, "1")              # v0.181.335: this was the early try
            d["status"].write_text(json.dumps({**{k: prev[k] for k in ("finished", "dataset")
                                                  if k in prev},
                                               "state": "error", "phase": "", "error": why,
                                               "error_ts": time.time()}),
                                   encoding="utf-8")
        except OSError:
            pass
        return {**status(svc), "refused": why}
    lo_file = d["root"] / "prep-leave-out.json"
    lo_file.write_text(json.dumps({k: lo[k] for k in ("at", "spans", "accounts", "projects",
                                                      "clients") if k in lo}), encoding="utf-8")
    cmd += ["--leave-out", str(lo_file)]
    try:
        was = json.loads(d["status"].read_text(encoding="utf-8")).get("state")
    except (OSError, ValueError, AttributeError):
        was = ""
    d["status"].write_text(json.dumps({"state": "running", "phase": "starting", "started": time.time(),
                                       "records": 0}), encoding="utf-8")
    if was == "error":
        _set_early(svc, "1")                      # v0.181.335: the early try after a failure
    _proc["p"] = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, cwd=str(Path(__file__).resolve().parent.parent))
    training_lock.set_alive("prep", running)
    return status(svc)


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
    if not spans and at is None:
        return None

    def hit(key, t) -> bool:
        got = spans.get(key)
        if not got:
            return False
        if t is None:
            return True
        return any(a <= t < b + CALL_MARGIN_S for a, b in got)

    def test(project_id, client_id, ts):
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
        return hit(("project", str(project_id or "")), t) or hit(("client", cid), t)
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
    q = ("SELECT project_id, session_id, MIN(id) AS f FROM capture_records WHERE id BETWEEN ? "
         "AND ? AND ts >= ? AND ts < ? AND session_id IS NOT NULL AND session_id != '' AND "
         + cond + " GROUP BY project_id, session_id")
    sets = c["sets"]
    while start <= top:
        end = min(top, start + SESSION_STEP - 1)
        for r in st.ro_query(q, [start, end, a, b if b != float("inf") else 1e300] + extra):
            k = (str(r["project_id"] or ""), str(r["session_id"]))
            sets[k] = min(int(r["f"]), sets.get(k, int(r["f"])))
        start = end + 1
        c["to"] = end
    c["to"] = max(c["to"], top)


def _session_sets(svc, lo: dict, top: Optional[int] = None) -> dict:
    """{(project, session): the id of its first left-out row}: from every span that ended
    (a session that went on after a user's time), and from the open spans of keys and own
    sign-ins (a session another key continues). Each span's rows are read once, then only
    the rows captured since (a row stamped late is still found); one reader at a time."""
    want = [x for x in lo.get("spans") or []
            if x.get("end") is not None or x["kind"] in ("client", "account")]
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
                c = _SESSIONS[k] = {"end": x.get("end"), "to": 0, "sets": {}}
            _read_span(st, x, c, top)
            for kk, f in c["sets"].items():
                out[kk] = min(f, out.get(kk, f))
        for k in [k for k in _SESSIONS if k not in live]:
            del _SESSIONS[k]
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
        f = sets.get((str(r.get("project_id") or ""), sid)) if sid else None
        if f is None:
            return False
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
