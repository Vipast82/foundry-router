"""Which sprints keep the plan reading they started with (v0.181.380).

From v0.181.380 the Roblox adapter also reads an acceptance heading that has a note in brackets
after it ("## Acceptance (each line = one `PASS:` line ...)"), and reads the whole section. That
gives a sprint its acceptance lines in the prompt and one duty per line. A sprint that started
under an earlier version keeps the reading it started with, so its duties, tags and prompt stay
what they were.

plans_read_before.json in the state folder holds two lists for each project. `sprints`: those
read as before; no sprint ever leaves it. `new`: those that this version or a later one started.
The engine puts a sprint there at the step that first writes something of its start, and takes
it off again when that step wrote nothing. A sprint that has started (a duty in the ledger, a
start time, an attempt or a session) and is on neither list goes to `sprints`: an earlier version
started it, before the update or after a step back to that version. That is looked at each time a
coordinator starts, and before each step of a sprint in work."""

from __future__ import annotations

import contextlib
import json
import os
import threading
import time

import foundry_platform as _plat

FILE = "plans_read_before.json"
STARTED = (("SELECT DISTINCT project_id, task_id FROM obligations", ""),
           ("SELECT project_id, task_id FROM tasks",
            "(started_ts IS NOT NULL OR COALESCE(attempt, 0) > 0 OR COALESCE(sessions, 0) > 0)"),
           # a start that failed after its session had its prompt wrote nothing else
           ("SELECT DISTINCT project_id, task_id FROM sessions", "role = 'implementer'"))
LOCK_WAIT_S = 10.0
_here = threading.local()
_seen: dict = {}
_lock = threading.RLock()


@contextlib.contextmanager
def as_today():
    """Inside it this thread reads every plan as a sprint that starts today. For a question about
    what would happen now (the replay set's builds); never around anything that fills a sprint's
    duties or starts its session."""
    _here.n = getattr(_here, "n", 0) + 1
    try:
        yield
    finally:
        _here.n -= 1


class Unreadable(RuntimeError):
    """The list is there and cannot be read. Nothing is guessed: a wrong guess changes the duties
    of running sprints."""


def _path(state_dir: str) -> str:
    return os.path.join(str(state_dir or ""), FILE)


@contextlib.contextmanager
def _one_writer(path: str):
    """One writer at a time, also among processes (the service and a command): the operating
    system's own lock on the file beside the list. The lock ends with its process, so a coordinator
    that died leaves nothing to clear away; the file itself stays."""
    with _lock:
        held = _plat.file_lock(path + ".lock", timeout=LOCK_WAIT_S, poll=0.02)
        try:
            held.__enter__()
        except _plat.LockTimeout:
            raise Unreadable(f"{path}.lock could not be taken in {LOCK_WAIT_S} s: another process holds it, or "
                             "its folder knows no file locks") from None
        except OSError as e:
            raise Unreadable(f"{path}.lock cannot be opened ({type(e).__name__}: {e})") from None
        try:
            yield
        finally:
            held.__exit__(None, None, None)     # gives the lock back


def _load(path: str, fresh: bool = False) -> dict | None:
    """{"sprints": {project: set}, "new": {project: set}}; None when there is no file."""
    last: Exception | None = None
    for _ in range(5):                   # another process is putting its file in place (Windows)
        try:
            st = os.stat(path)
        except FileNotFoundError:
            return None
        except OSError as e:
            last = e
            time.sleep(0.05)
            continue
        key = (st.st_mtime_ns, st.st_size)
        hit = _seen.get(path)
        if not fresh and hit is not None and hit[0] == key:
            return hit[1]
        try:
            with open(path, encoding="utf-8") as f:
                raw = json.load(f)
            data = {k: {str(p): frozenset(map(str, v)) for p, v in (raw.get(k) or {}).items()}
                    for k in ("sprints", "new")}
        except FileNotFoundError:
            return None
        except OSError as e:
            last = e
            time.sleep(0.05)
            continue
        except (ValueError, AttributeError, TypeError) as e:
            raise Unreadable(
                f"{path} cannot be read ({type(e).__name__}). It says which sprints keep the plan reading "
                f"they started with. Stop the coordinator and put the file back from a backup, or delete it. "
                f"Either way a sprint that has started and is not in the file is read as before v0.181.380 "
                f"from then on") from None
        _seen[path] = (key, data)
        return data
    raise Unreadable(f"{path} cannot be opened: {last}")


def _save(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump({"version": 2, **{k: {p: sorted(v) for p, v in sorted(data[k].items()) if v}
                                    for k in ("sprints", "new")}}, f, indent=1)
        f.flush()
        os.fsync(f.fileno())
    try:
        for i in range(5):               # a reader of another process has it open (Windows)
            try:
                os.replace(tmp, path)
                st = os.stat(path)       # two writes in one tick of the clock may have one size and time
                _seen[path] = ((st.st_mtime_ns, st.st_size),
                               {k: {p: frozenset(v) for p, v in data[k].items()} for k in ("sprints", "new")})
                return
            except PermissionError:
                if i == 4:
                    raise
                time.sleep(0.05)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _started(store, project_id: str = "", task_id: str = "") -> set:
    """{(project, sprint)} with a duty in the ledger, a start time, an attempt or a session; of one
    sprint when it is named. A store without those tables has no such sprint."""
    out: set = set()
    for sql, where in STARTED:
        conds = [c for c in (where, "project_id=? AND task_id=?" if task_id else "") if c]
        sql += " WHERE " + " AND ".join(conds) if conds else ""
        try:
            rows = store.q(sql, (project_id, task_id) if task_id else ())
        except Exception as e:                                    # noqa: BLE001
            if "no such table" not in str(e).lower() and "no such column" not in str(e).lower():
                raise                    # never a list with holes because the store could not be read
            continue
        out.update((str(r["project_id"]), str(r["task_id"])) for r in rows)
    return out


def _copy(had: dict | None) -> dict:
    return {k: {p: set(v) for p, v in ((had or {}).get(k) or {}).items()} for k in ("sprints", "new")}


def _on(data: dict | None, p: str, t: str) -> str:
    return "" if data is None else next((k for k in ("sprints", "new") if t in data[k].get(p, ())), "")


def freeze(store, state_dir: str) -> bool:
    """At a coordinator's start (the service or a command): a started sprint on neither list goes to
    `sprints`. Nothing leaves a list here: a command must not undo what the service is in the
    middle of. True when the file was written."""
    if not state_dir:
        return False
    path = _path(state_dir)
    with _one_writer(path):
        had = _load(path, fresh=True)
        data, changed = _copy(had), had is None
        for p, t in _started(store):
            if not _on(data, p, t):
                data["sprints"].setdefault(p, set()).add(t)
                changed = True
        if changed:
            _save(path, data)
        return changed


def known(store, state_dir: str, project_id: str, task_id: str) -> None:
    """Before a sprint is read for a session: one that has started and is on neither list goes to
    `sprints`. (The file was put back or deleted while the coordinator ran.)"""
    if not state_dir:
        return
    path, p, t = _path(state_dir), str(project_id), str(task_id)
    if _on(_load(path), p, t) or not _started(store, p, t):
        return
    with _one_writer(path):
        data = _copy(_load(path, fresh=True))
        if not _on(data, p, t):
            data["sprints"].setdefault(p, set()).add(t)
            _save(path, data)


def starts(store, state_dir: str, project_id: str, task_id: str) -> None:
    """Right before the first thing is written that says a sprint has started: a sprint on neither
    list goes to `new`, so that a later look does not take it for one of before. One that has
    started already is one of before (`known`)."""
    if not state_dir:
        return
    known(store, state_dir, project_id, task_id)
    path, p, t = _path(state_dir), str(project_id), str(task_id)
    if _on(_load(path), p, t):
        return
    with _one_writer(path):
        data = _copy(_load(path, fresh=True))
        if not _on(data, p, t):
            data["new"].setdefault(p, set()).add(t)
            _save(path, data)


def settle(store, state_dir: str, project_id: str, task_id: str) -> None:
    """After the step that starts a session: a sprint on `new` of which nothing was written comes
    off it again. It has not started, and an earlier version may be the one that starts it."""
    if not state_dir:
        return
    path, p, t = _path(state_dir), str(project_id), str(task_id)
    if _on(_load(path), p, t) != "new" or _started(store, p, t):
        return
    with _one_writer(path):
        data = _copy(_load(path, fresh=True))
        if t in data["new"].get(p, ()):
            data["new"][p].discard(t)
            _save(path, data)


def before(state_dir: str, project_id: str, task_id: str) -> bool:
    """True: an earlier version started this sprint, and it is read as it was then."""
    if not state_dir or getattr(_here, "n", 0):
        return False
    return _on(_load(_path(state_dir)), str(project_id), str(task_id)) == "sprints"
