"""When each note was written (v0.181.428). The files hold no dates, and blaming the largest one
takes over a minute, so one `git log` over the memory folder is read, once, in a thread; a note
that comes later gets the time it was indexed. Only for a project that uses it (the new choice of
notes, the search for sessions)."""

from __future__ import annotations

import threading
import time
from typing import Callable, Iterable

from . import layout

SCHEMA = ("CREATE TABLE IF NOT EXISTS memory_dates (project_id TEXT, entry_id TEXT, ts REAL, "
          "PRIMARY KEY (project_id, entry_id))")
LOG = ("log", "--first-parent", "-m", "-p", "-U0", "--no-color", "--no-renames", "--no-ext-diff",
       "--no-textconv", "--format=%x01%ct", "--", layout.MEMORY_DIR)
_LOCK = threading.Lock()


def has(q: Callable) -> bool:
    return bool(q("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_dates'"))


def of(q: Callable, project: str, ids: Iterable[str] = ()) -> dict:
    """{entry_id: when}, {} before they are known. `ids`: only these."""
    if not has(q):
        return {}
    ids = list(ids)
    if not ids:
        return {r["entry_id"]: r["ts"] for r in q("SELECT entry_id, ts FROM memory_dates WHERE project_id=?",
                                                  (project,))}
    out: dict = {}
    for i in range(0, len(ids), 400):
        part = ids[i:i + 400]
        out.update((r["entry_id"], r["ts"]) for r in q(
            f"SELECT entry_id, ts FROM memory_dates WHERE project_id=? AND entry_id IN ({','.join('?' * len(part))})",
            (project, *part)))
    return out


def parse(text: str) -> dict:
    """{(file, line): when it was first written} from LOG's output."""
    from ..adapters.git import unquote
    out: dict = {}
    at, file, head = 0.0, "", False
    for line in text.split("\n"):
        if line.startswith("\x01"):
            at, file = float(line[1:].strip() or 0), ""
        elif line.startswith("diff --git "):
            file, head = "", True
        elif head and line.startswith("+++ "):
            name = unquote(line[4:].rstrip("\t\r"))
            file = name[2 + len(layout.MEMORY_DIR) + 1:] if name.startswith("b/" + layout.MEMORY_DIR + "/") else ""
        elif line.startswith("@@"):
            head = False
        elif file and not head and line.startswith("+"):
            key = (file, line[1:].strip())
            out[key] = min(at, out.get(key, at))
    return out


def dated(rows: Iterable[dict], when: dict) -> dict:
    """{entry_id: when its newest line was written}; 0 for one git does not hold."""
    return {r["entry_id"]: max([when.get((r["file"], x.strip()), 0.0) for x in (r["text"] or "").split("\n")
                                if x.strip()] or [0.0]) for r in rows}


class Dates:
    """Keeps memory_dates for the projects that use it. Nothing here waits for git."""

    def __init__(self, store, log: Callable = lambda m: None, clock: Callable = time.time):
        self.store, self.log, self.clock = store, log, clock
        self.ready: set = set()
        self.live: dict = {}
        self.again: dict = {}
        self.seen: dict = {}

    def _missing(self, project: str) -> list:
        return self.store.q("SELECT entry_id, file, text FROM memory_entries e WHERE project_id=? AND NOT EXISTS "
                            "(SELECT 1 FROM memory_dates d WHERE d.project_id=e.project_id AND "
                            "d.entry_id=e.entry_id)", (project,))

    def tick(self, project: str, git) -> None:
        """`git(*args)` reads the project's repository. New notes are found by the index itself,
        whoever wrote them: the coordinator, a command, or a person in the file."""
        if project in self.ready:
            now = self.store.q("SELECT file, hash FROM memory_files WHERE project_id=? ORDER BY file", (project,))
            if now != self.seen.get(project):
                self._put(project, {r["entry_id"]: self.clock() for r in self._missing(project)})
                self.seen[project] = now
            return
        th = self.live.get(project)
        if (th is not None and th.is_alive()) or time.time() < self.again.get(project, 0):
            return
        with _LOCK:
            self.store.x(SCHEMA)
        if not self._missing(project):
            self.ready.add(project)
            return
        th = self.live[project] = threading.Thread(target=self._fill, args=(project, git), daemon=True,
                                                   name=f"note-dates-{project}")
        th.start()

    def _fill(self, project: str, git) -> None:
        try:
            now = self.clock()
            when = parse(git(*LOG))
            got = dated(self._missing(project), when)
            # not in a commit yet: it is new
            self._put(project, {k: v or now for k, v in got.items()})
            self.store.x("DELETE FROM memory_dates WHERE project_id=? AND entry_id NOT IN (SELECT entry_id FROM "
                         "memory_entries WHERE project_id=?)", (project, project))
            self.ready.add(project)
        except Exception as e:                                    # noqa: BLE001
            self.again[project] = time.time() + 3600
            self.log(f"{project}: the dates of the notes could not be read: {type(e).__name__}: {e}"[:300])

    def _put(self, project: str, got: dict) -> None:
        if got:
            with self.store.tx():
                for k, v in got.items():
                    self.store.x("INSERT OR IGNORE INTO memory_dates (project_id, entry_id, ts) VALUES (?,?,?)",
                                 (project, k, v))
