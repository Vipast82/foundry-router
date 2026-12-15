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
            d["status"].write_text(json.dumps({**{k: prev[k] for k in ("finished", "dataset")
                                                  if k in prev},
                                               "state": "error", "phase": "", "error": why}),
                                   encoding="utf-8")
        except OSError:
            pass
        return {**status(svc), "refused": why}
    lo_file = d["root"] / "prep-leave-out.json"
    if lo["projects"] or lo["clients"]:
        lo_file.write_text(json.dumps({"projects": lo["projects"], "clients": lo["clients"]}),
                           encoding="utf-8")
        cmd += ["--leave-out", str(lo_file)]
    else:
        try:
            lo_file.unlink()
        except OSError:
            pass
    d["status"].write_text(json.dumps({"state": "running", "phase": "starting", "started": time.time(),
                                       "records": 0}), encoding="utf-8")
    _proc["p"] = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, cwd=str(Path(__file__).resolve().parent.parent))
    training_lock.set_alive("prep", running)
    return status(svc)


LEFT_OUT = """CREATE TABLE IF NOT EXISTS training_users_rows (
    kind TEXT NOT NULL, name TEXT NOT NULL, user TEXT NOT NULL, first_ts REAL NOT NULL,
    PRIMARY KEY (kind, name, user))"""
GONE = "(gone)"          # a deleted user's rows: left out for good
_NOTED: set = set()      # already written (kind, name, user)


def _ensure(db) -> None:
    if not getattr(db, "_training_users_rows", False):
        db.execute(LEFT_OUT)
        db._training_users_rows = True


def remember(svc, kind: str, name: str, owner: str) -> None:
    """v0.181.326 (D15): `kind` ("project" or "client") `name` belongs (or belonged) to `owner`.
    Kept for good for a user who is not an enabled admin, so their rows stay out of the dataset
    after the project or key goes to someone else (until that user is ticked)."""
    if not owner or not name or (id(svc.db), kind, name, owner) in _NOTED:
        return
    from . import owners as O
    if not O.nonadmin_user(svc, owner):
        return
    _ensure(svc.db)
    svc.db.execute("INSERT OR IGNORE INTO training_users_rows (kind, name, user, first_ts) "
                   "VALUES (?,?,?,?)", (kind, name, owner, time.time()))
    if len(_NOTED) > 5000:
        _NOTED.clear()
    _NOTED.add((id(svc.db), kind, name, owner))


def forget_user(svc, user: str) -> None:
    """A deleted user's rows stay out for good (a user made again under the name never ticks
    them back in)."""
    _ensure(svc.db)
    _NOTED.clear()
    svc.db.execute("UPDATE OR IGNORE training_users_rows SET user=? WHERE user=?", (GONE, user))
    svc.db.execute("DELETE FROM training_users_rows WHERE user=?", (user,))


def _clients_saved(svc):
    def cb(before: dict, after: dict) -> None:
        for raw in (before, after):
            for c in raw.get("clients") or []:
                if isinstance(c, dict) and c.get("owner") and c.get("name"):
                    try:
                        remember(svc, "client", str(c["name"]), str(c["owner"]))
                    except Exception:                            # noqa: BLE001
                        import logging
                        logging.getLogger(__name__).exception("training: key owner not noted")
    return cb


def install(svc) -> None:
    """Note every key a user is given, whichever page makes or changes it."""
    cs = svc.config_store
    cs.on_saved = getattr(cs, "on_saved", [])
    cs.on_saved.append(_clients_saved(svc))


def leave_out(svc) -> dict:
    """v0.181.326 (D15): what the dataset leaves out: every project and every key that is or
    ever was a user's (given by name, made on My account, enrolled), unless that user is an
    enabled admin or is ticked "include in training exports" on Access → Users; a deleted
    user's for good. Everything stays in the store and the archive, tagged. Raises when the
    users or owners cannot be read (no dataset is built, rather than one with a user's rows)."""
    from . import owners as O
    from . import users as U
    U.store_svc(svc)
    _ensure(svc.db)
    for p, o in O._explicit_projects(svc).items():          # what is theirs now
        remember(svc, "project", p, o)
    for c in svc.config_store.config.clients or []:
        remember(svc, "client", c.name, str(getattr(c, "owner", "") or ""))
    rows = {r["name"]: r for r in svc.db.query(
        "SELECT name, role, enabled, training_include FROM users")}

    def out(user: str) -> bool:
        r = rows.get(user)
        return r is None or (not (r["role"] == "admin" and r["enabled"])
                             and not r["training_include"])
    kept = [r for r in svc.db.query("SELECT kind, name, user FROM training_users_rows")
            if out(r["user"])]
    return {"users": sorted({r["user"] for r in kept}),
            "projects": sorted({r["name"] for r in kept if r["kind"] == "project"}),
            "clients": sorted({r["name"] for r in kept if r["kind"] == "client"})}


def left_out_rows(svc):
    """A test for capture rows (D15): True when the row is a left-out user's. None when nothing
    is left out (every row goes)."""
    lo = leave_out(svc)
    if not lo["projects"] and not lo["clients"]:
        return None
    ps, cs = set(lo["projects"]), set(lo["clients"])
    return lambda r: str(r.get("project_id") or "") in ps or str(r.get("client_id") or "") in cs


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
