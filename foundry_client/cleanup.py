"""Old copies of the coordinator's database that updates left behind (v0.181.414).

Before each update the client copies the coordinator's database to <state folder>/update_backups/<update>/.
A copy is only needed to go back from that update, and each is as large as the database, so they add up.

Once a day, and when the settings change, a thread of its own lists them for the router's Storage page: name, size, age, and why
each may go or stays. It removes only while client.clean_update_backups is on (off as delivered), and then
only copies that are older than the newest client.keep_update_backups, after the newest one was opened and
passed the database's own check. Nothing goes while an update runs, for it may still go back. A folder that
holds anything but such a copy, or that is a link, stays and says so. Each removal is an event."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
import threading
import time
from typing import Callable, Optional

from .disk import _is_link, _long

DAY = 86400
FIRST_S = 900                  # after a start
AGAIN_S = 3600                 # after a look that failed as a whole
NAME = re.compile(r"\d{8}-\d{6}-[0-9a-f]{6}")          # selfupdate.start: the update's id
COPY = "coordinator.sqlite"
OURS = (COPY, COPY + "-wal", COPY + "-shm")
EMPTY = "it is empty"
SHOW = 40


class Stopped(Exception):
    pass


def check_copy(path: str, stop: Optional[threading.Event] = None) -> str:
    """'' when the database opens and passes quick_check, else why not. It is opened so that nothing is
    written beside it."""
    try:
        if any(os.path.exists(path + t) and os.path.getsize(path + t) for t in ("-wal", "-journal")):
            return "it has changes beside it that were never written into it"
        uri = "file:" + _uri(path) + "?mode=ro&immutable=1"
        c = sqlite3.connect(uri, uri=True, timeout=10)
        try:
            if stop is not None:
                c.set_progress_handler(lambda: 1 if stop.is_set() else 0, 200_000)
            got = c.execute("PRAGMA quick_check(1)").fetchone()
            if not got or got[0] != "ok":
                return "the database's own check found: " + str(got[0] if got else "nothing")[:120]
            if not c.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table'").fetchone()[0]:
                return "there is no table in it"
            return ""
        finally:
            c.close()
    except (sqlite3.Error, OSError) as e:
        if stop is not None and stop.is_set():
            raise Stopped() from None
        return f"it could not be opened: {type(e).__name__}: {e}"[:160]


def _uri(path: str) -> str:
    from urllib.parse import quote
    p = os.path.abspath(path).replace("\\", "/")
    return quote(p if p.startswith("/") else "/" + p, safe="/:")


class Cleanup:
    def __init__(self, cfg_fn: Callable[[], dict], state_fn: Callable[[], str], busy_fn: Callable[[], bool],
                 stop: threading.Event, clock: Callable[[], float] = time.time,
                 event: Callable[[str, str], None] = lambda *a: None,
                 broken_fn: Callable[[], Optional[set]] = set):
        self.cfg_fn, self.state_fn, self.busy_fn = cfg_fn, state_fn, busy_fn
        self.stop, self.clock, self.event = stop, clock, event
        self.broken_fn = broken_fn                     # updates that could not be put back; None = not known
        self.thread: Optional[threading.Thread] = None
        self.next = clock() + FIRST_S
        self.seen: tuple = ()
        self.checked: dict = {}                        # what the newest copy was -> its answer
        self.last: dict = {}
        self.cleaned = self._read()

    def _file(self) -> str:
        return os.path.join(self.state_fn(), "update-cleanup.json")

    def _read(self) -> dict:
        """What the last removal freed: {at, n, bytes}, kept over a restart."""
        try:
            with open(self._file(), encoding="utf-8") as f:
                v = json.load(f)
            return v if isinstance(v, dict) else {}
        except (OSError, ValueError):
            return {}

    def settings(self) -> tuple:
        c = self.cfg_fn().get("client") or {}
        keep = c.get("keep_update_backups")
        return c.get("clean_update_backups") is True, max(1, keep) if type(keep) is int else 2

    def folder(self) -> str:
        return os.path.join(self.state_fn(), "update_backups")

    def maybe_start(self) -> bool:
        """Called every 30 seconds. Looks once a day, and soon after the settings or the folders changed."""
        if self.thread and self.thread.is_alive():
            return False
        now = self.clock()
        try:
            names = tuple(sorted(os.listdir(self.folder())))[:500]
        except OSError:
            names = ()
        seen = (*self.settings(), names)
        if now < self.next and (not self.last or seen == self.seen):
            return False
        if self.busy_fn():
            return False                               # (looked at when the update has ended)
        self.seen, self.next = seen, now + AGAIN_S
        self.thread = threading.Thread(target=self._run, name="foundry-client-cleanup", daemon=True)
        self.thread.start()
        return True

    def _run(self) -> None:
        try:
            self.once()
            self.next = self.clock() + DAY
        except Stopped:
            pass
        except Exception as e:                                   # noqa: BLE001
            self.event("client", f"the old update copies could not be looked at: {type(e).__name__}: {e}"[:300])

    # -- the look ------------------------------------------------------------------------

    def _copies(self) -> list:
        """[{name, bytes, at, why}]: every entry; `why` = the reason it can never go, or ''."""
        out = []
        base = _long(self.folder())
        if not os.path.isdir(base):
            return []
        with os.scandir(_long(self.state_fn())) as it:           # the folder itself may be no link
            if any(e.name == "update_backups" and _is_link(e) for e in it):
                return [{"name": "update_backups", "bytes": None, "at": None,
                         "why": "the folder is a link to another place"}]
        with os.scandir(base) as it:
            for e in sorted(it, key=lambda e: e.name):
                out.append(self._copy(e))
        return out

    @staticmethod
    def _copy(e: os.DirEntry) -> dict:
        r = {"name": e.name[:80], "bytes": None, "at": None, "why": ""}
        try:
            if _is_link(e):
                return {**r, "why": "it is a link"}
            if not e.is_dir(follow_symlinks=False) or not NAME.fullmatch(e.name):
                return {**r, "why": "an update did not make it"}
            with os.scandir(e.path) as it:
                inside = list(it)
            size, strange, whole = 0, [], False
            for f in inside:
                st = f.stat(follow_symlinks=False)
                if _is_link(f) or not stat.S_ISREG(st.st_mode) or f.name not in OURS:
                    strange.append(f.name)
                    continue
                size += st.st_size
                if f.name == COPY:
                    whole, r["at"] = True, st.st_mtime
            r["bytes"] = size
            if strange:
                r["why"] = f"it also holds {strange[0][:60]}, which an update does not put there"
            elif not whole:
                r["why"] = "there is no whole copy in it" if inside else EMPTY
        except OSError as x:
            r["why"] = f"it could not be read: {type(x).__name__}"
        return r

    def _newest_is_good(self, name: str) -> str:
        p = os.path.join(self.folder(), name, COPY)
        st = os.stat(p)
        key = (name, st.st_size, st.st_mtime_ns)
        if key not in self.checked:
            self.checked = {key: check_copy(p, self.stop)}
        return self.checked[key]

    def look(self) -> dict:
        """{on, keep, rows: [{name, bytes, at, go, why}]}; reads only."""
        on, keep = self.settings()
        rows = self._copies()
        ours = sorted((r for r in rows if not r["why"]), key=lambda r: (r["at"], r["name"]), reverse=True)
        bad = self._newest_is_good(ours[0]["name"]) if len(ours) > keep else ""
        broken = self.broken_fn()
        for n, r in enumerate(ours):
            r["go"] = False
            if n < keep:
                r["why"] = "the newest copy" if n == 0 else f"one of the newest {keep}"
                if n == 0 and bad:
                    r["why"] += "; " + bad
            elif bad:
                r["why"] = "the newest copy is not good, so no older one goes"
            elif broken is None:
                r["why"] = "the notes about the updates could not be read, so none goes"
            elif r["name"] in broken:
                r["why"] = "that update failed and could not be put back: this may be the only copy from before it"
            else:
                r.update(go=True, why=f"older than the newest {keep}, and the newest one was opened and checked")
        for r in rows:
            if r["why"] == EMPTY:                      # what a removal left that could not finish
                r.update(go=True, why="it is empty: its copy went before")
            r.setdefault("go", False)
        rows.sort(key=lambda r: (not r["go"], -(r["at"] or 0), r["name"]))
        return {"on": on, "keep": keep, "rows": rows, "at": self.clock()}

    # -- the removal -----------------------------------------------------------------------

    def once(self) -> dict:
        got = self.look()
        if got["on"]:
            for r in [r for r in got["rows"] if r["go"]]:
                if self.stop.is_set():
                    raise Stopped()
                if self.busy_fn() or self.settings() != (True, got["keep"]):
                    break
                why = self._remove(r["name"])
                if why:
                    self.event("client", f"the old update copy {r['name']} was not removed: {why}"[:300])
                    r.update(go=False, why="could not be removed: " + why)
                else:
                    r["gone"] = True
                    self.event("client", f"removed the old update copy {r['name']} "
                                         f"({(r['bytes'] or 0) / 1e9:.2f} GB): {r['why']}")
            gone = [r for r in got["rows"] if r.get("gone")]
            got["rows"] = [r for r in got["rows"] if not r.get("gone")]
            if gone:
                self.cleaned = {"at": self.clock(), "n": len(gone), "bytes": sum(r["bytes"] or 0 for r in gone)}
                try:
                    with open(self._file(), "w", encoding="utf-8") as f:
                        json.dump(self.cleaned, f)
                except OSError:
                    pass                               # (the event says it too)
        self.last = got
        return got

    def _remove(self, name: str) -> str:
        """The files by name and then the folder, which must be empty by then: '' or why not."""
        base = _long(self.folder())
        with os.scandir(base) as it:
            e = next((e for e in it if e.name == name), None)
        if e is None:
            return "it is no longer there"
        now = self._copy(e)
        if now["why"] and now["why"] != EMPTY:
            return now["why"]
        if name in (self.broken_fn() or ()):
            return "that update could not be put back"
        try:
            # the copy itself goes last: a removal that is cut off leaves a copy, not a part of one
            for f in reversed(OURS):
                try:
                    os.unlink(os.path.join(e.path, f))
                except FileNotFoundError:
                    pass
        except OSError as x:
            return f"{type(x).__name__}: {x.strerror or x}"
        try:
            os.rmdir(e.path)
        except OSError:
            pass                                       # the copy is gone; the empty folder goes at the next look
        return ""

    def beat(self) -> list:
        """What the router's page shows: at most one list, of at most SHOW rows."""
        if not self.last:
            return []
        d = {k: self.last[k] for k in ("on", "keep", "at")}
        return [{"what": "update_backups", **d, "cleaned": self.cleaned, "rows": self.last["rows"][:SHOW],
                 "more": max(0, len(self.last["rows"]) - SHOW)}]
