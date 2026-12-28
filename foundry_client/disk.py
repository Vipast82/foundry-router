"""What takes the room on this computer (v0.181.411), for the router's Storage page.

Once a day a thread of its own adds up the folders Foundry knows, in small steps with a rest after each: the game, its
git history, each sprint's folder, other checkouts of it, the coordinator's data, the copies made before
updates, Kilo's sessions, the training store and Docker's disk file. The heartbeat carries the last answer
and, fresh every time, how much is free. It only reads names and sizes, follows no link, and a folder it
could not read is reported as that, not as empty. <state folder>/disk-report.json keeps the answer over a
restart."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import threading
import time
from pathlib import Path
from typing import Callable, Optional

import foundry_platform as _plat

DAY = 86400
FIRST_S = 600                  # after a start
AGAIN_S = 6 * 3600             # after a walk that failed as a whole
REST_EVERY, REST_S = 150, 0.02
MAX_ITEMS = 80


class Stopped(Exception):
    pass


def _is_link(e: os.DirEntry) -> bool:
    if e.is_symlink():
        return True
    try:                       # a junction (Windows); a folder of OneDrive is no link
        return getattr(e.stat(follow_symlinks=False), "st_reparse_tag", 0) == stat.IO_REPARSE_TAG_MOUNT_POINT \
            if _plat.is_windows() else False
    except OSError:
        return True


def _long(path: str) -> str:
    """Windows finds a path of more than about 260 letters only when it is written like this."""
    if not _plat.is_windows() or path.startswith("\\\\?\\"):
        return path
    p = os.path.abspath(path)
    return "\\\\?\\UNC" + p[1:] if p.startswith("\\\\") else "\\\\?\\" + p


def measure(path: str, skip: tuple = (), stop: Optional[threading.Event] = None) -> tuple:
    """(bytes, folders that could not be read). `skip` = names left out at the top. Raises OSError when
    `path` itself cannot be read."""
    path = _long(path)
    if not os.path.isdir(path):
        return os.stat(path, follow_symlinks=False).st_size, 0
    total = bad = n = 0
    todo = [path]
    while todo:
        here = todo.pop()
        try:
            with os.scandir(here) as it:        # (closed before anything waits: an open folder
                inside = list(it)               # could not be removed meanwhile)
            for e in inside:
                n += 1
                if n % REST_EVERY == 0:
                    if stop is not None and stop.wait(REST_S):
                        raise Stopped()
                    if stop is None:
                        time.sleep(REST_S)
                if here == path and e.name in skip:
                    continue
                try:
                    if _is_link(e):
                        continue
                    if e.is_dir(follow_symlinks=False):
                        todo.append(e.path)
                    else:
                        total += e.stat(follow_symlinks=False).st_size
                except FileNotFoundError:
                    continue
                except OSError:
                    bad += 1
        except FileNotFoundError:
            if here == path:
                raise                           # (a folder below it that has just gone is none)
        except OSError:
            if here == path:
                raise
            bad += 1
    return total, bad


def _norm(p: str) -> str:
    return os.path.normcase(os.path.abspath(p))


def checkouts(game: str) -> list:
    """The other folders git knows for this game, from git's own notes; no git is started."""
    out = []
    base = os.path.join(game, ".git", "worktrees")
    try:
        names = sorted(os.listdir(base))
    except OSError:
        return []
    for n in names[:200]:
        try:
            with open(os.path.join(base, n, "gitdir"), encoding="utf-8", errors="replace") as f:
                at = os.path.dirname(f.read(4096).strip())
        except OSError:
            continue
        if at and os.path.isdir(at):
            out.append(os.path.normpath(at))
    return out


def places(cfg: dict, home: str = "", env: Optional[dict] = None) -> list:
    """[(key, label, path, names left out at the top, is it a part of another one)] of what there is here."""
    from .config import expand
    env = os.environ if env is None else env
    home = home or os.path.expanduser("~")
    ws = cfg.get("workspace") or {}
    games = [ws.get("game") or ""] + [(p or {}).get("game") or "" for _, p in sorted((ws.get("projects") or {}).items())]
    out, seen, keys = [], set(), set()

    def add(key: str, label: str, path: str, skip: tuple = (), part: bool = False) -> None:
        if path and _norm(path) not in seen and os.path.exists(path) and len(out) < MAX_ITEMS:
            seen.add(_norm(path))
            if key in keys:                            # (two folders of one name)
                key += "-" + hashlib.sha256(_norm(path).encode()).hexdigest()[:6]
                label += f" ({path})"
            keys.add(key)
            out.append((key, label, path, skip, part))

    for g in games:
        g = expand(g)
        if not g or not os.path.isdir(g) or _norm(g) in seen:
            continue
        name = os.path.basename(os.path.normpath(g))
        add(f"game/{name}", f"{name}: the game's own files", g, (".git", ".tracks"))
        add(f"git/{name}", f"{name}: git history", os.path.join(g, ".git"))
        tracks = os.path.join(g, ".tracks")
        try:
            subs = sorted(e.path for e in os.scandir(tracks) if not _is_link(e) and e.is_dir(follow_symlinks=False))
        except OSError:
            subs = []
        for p in subs:
            try:
                if not os.listdir(p):
                    continue
            except OSError:
                pass                                   # (measuring it says what is wrong)
            add(f"tracks/{name}/{os.path.basename(p)}", f"{name}: sprint folder {os.path.basename(p)}", p)
        for p in checkouts(g):
            if not _norm(p).startswith(_norm(tracks) + os.sep):
                add(f"checkout/{name}/{os.path.basename(p)}", f"{name}: other checkout {os.path.basename(p)}", p,
                    part=_norm(p).startswith(_norm(g) + os.sep))      # (one inside the game is in its size already)
    state = expand((cfg.get("client") or {}).get("state_dir") or "")
    if state and os.path.isdir(state):
        for n, label in (("update_backups", "Copies of the coordinator's database made before updates"),
                         ("slot-saves", "Files saved from slots"), ("backups", "Older copies in the coordinator's folder")):
            add(f"state/{n}", label, os.path.join(state, n))
        add("state/coordinator.sqlite", "Coordinator's database", os.path.join(state, "coordinator.sqlite"))
        add("state", "Coordinator's other files", state,
            ("update_backups", "slot-saves", "backups", "coordinator.sqlite"))
    add("foundry-backups", "Copies made by hand (.foundry-backups)", os.path.join(home, ".foundry-backups"))
    for n, label in (("kilo", "Kilo"), ("opencode", "OpenCode")):
        add(f"{n}/db", f"{label}'s sessions", os.path.join(env.get("XDG_DATA_HOME") or os.path.join(home, ".local", "share"),
                                                           n, f"{n}.db"))
    add("training", "Training store on this computer",
        env.get("FOUNDRY_TRAINING_STORE") or os.path.join(home, ".foundry-training"))
    if env.get("LOCALAPPDATA"):
        for rel in (("wsl", "disk", "docker_data.vhdx"), ("wsl", "data", "ext4.vhdx")):
            add("docker/disk", "Docker's disk file", os.path.join(env["LOCALAPPDATA"], "Docker", *rel))
    return out


def _disk_of(path: str) -> tuple:
    """(what tells disks apart, its name)."""
    dev = os.stat(path).st_dev
    drive = os.path.splitdrive(os.path.abspath(path))[0]
    if drive:
        return dev, drive
    p = os.path.realpath(path)
    while not os.path.ismount(p):
        p = os.path.dirname(p)
    return dev, p


class DiskReport:
    def __init__(self, cfg_fn: Callable[[], dict], state_fn: Callable[[], str], stop: threading.Event,
                 clock: Callable[[], float] = time.time, event: Callable[[str, str], None] = lambda *a: None,
                 home: str = "", env: Optional[dict] = None):
        self.cfg_fn, self.state_fn, self.stop, self.clock, self.event = cfg_fn, state_fn, stop, clock, event
        self.home, self.env = home, env
        self.thread: Optional[threading.Thread] = None
        self.next = clock() + FIRST_S
        self.last = self._load()
        self.looked = float("-inf")
        self.ways: list = []
        self.rooms: dict = {}
        self.lookers: dict = {}

    def _file(self) -> Path:
        return Path(self.state_fn()) / "disk-report.json"

    def _load(self) -> dict:
        try:
            v = json.loads(self._file().read_text("utf-8"))
            return v if isinstance(v, dict) and isinstance(v.get("items"), list) \
                and all(isinstance(i, dict) for i in v["items"]) else {}
        except (OSError, ValueError):
            return {}

    def maybe_start(self) -> bool:
        """Called every 30 seconds. Starts the day's walk when it is due."""
        self.look()
        now = self.clock()
        at = self.last.get("at") if isinstance(self.last.get("at"), (int, float)) else 0
        if now < self.next or (0 <= now - at < DAY) or (self.thread and self.thread.is_alive()):
            return False
        self.next = now + AGAIN_S
        self.thread = threading.Thread(target=self._run, name="foundry-client-disk", daemon=True)
        self.thread.start()
        return True

    def _run(self) -> None:
        try:
            self.walk()
        except Stopped:
            pass
        except Exception as e:                                   # noqa: BLE001
            self.event("client", f"the folders could not be measured: {type(e).__name__}: {e}"[:300])

    def walk(self) -> dict:
        items = []
        for key, label, path, skip, part in places(self.cfg_fn(), self.home, self.env):
            row = {"key": key, "label": label, "at": self.clock(), **({"part": True} if part else {})}
            try:
                row["disk"] = _disk_of(path)[1]
                row["bytes"], bad = measure(path, skip, self.stop)
                if path.endswith((".sqlite", ".db")):
                    for tail in ("-wal", "-shm"):
                        try:
                            row["bytes"] += os.stat(path + tail).st_size
                        except OSError:
                            pass
                if bad:                                      # more than that: it is not the whole of it
                    row.update(bytes=None, error=f"{bad} folders or files in it could not be read")
            except FileNotFoundError:
                continue                                     # gone since it was listed
            except OSError as e:
                row.update(bytes=None, error=f"could not be read: {type(e).__name__}")
            items.append(row)
        self.last = {"at": self.clock(), "items": items}
        try:
            f = self._file()
            f.parent.mkdir(parents=True, exist_ok=True)
            tmp = f.with_name(f.name + ".new")
            tmp.write_text(json.dumps(self.last), "utf-8")
            os.replace(tmp, f)
        except OSError:
            pass                                             # (measured again after a restart)
        return self.last

    def look(self) -> None:
        """Free room, once a minute. Each place has a thread of its own, for one on a dead share waits long."""
        from .config import expand
        now = self.clock()
        if now - self.looked < 60:
            return
        self.looked = now
        cfg = self.cfg_fn()
        ways = [expand((cfg.get("workspace") or {}).get("game") or ""), expand(self.state_fn())]
        for i in self.last.get("items") or []:
            d = i.get("disk")
            if d and (d + os.sep if _plat.is_windows() else d) not in ways:
                ways.append(d + os.sep if _plat.is_windows() else d)
        self.ways = [w for w in ways if w][:8]
        for w in self.ways:
            t = self.lookers.get(w)
            if t is None or not t.is_alive():
                self.lookers[w] = t = threading.Thread(target=self._room, args=(w,), name="foundry-client-room", daemon=True)
                t.start()

    def _room(self, path: str) -> None:
        try:
            u = shutil.disk_usage(path)
            self.rooms[path] = {"disk": _disk_of(path)[1], "total": u.total, "free": u.free, "at": self.clock()}
        except OSError:
            pass                                             # (its last figure stays, with its time)

    def beat(self) -> list:
        """[{disk, total, free, at, items}]: the game's disk first, then any other that holds an item.
        It only hands on what is known, so a heartbeat never waits for a disk."""
        out: list = []
        for w in self.ways:
            r = self.rooms.get(w)
            if r and r["disk"] not in [o["disk"] for o in out] and len(out) < 6:
                out.append({**r, "items": []})
        for i in self.last.get("items") or []:
            # what no disk is known for is shown with the first one
            at = next((o for o in out if o["disk"] == i.get("disk")), out[0] if out else None)
            if at is not None:
                at["items"].append({k: i[k] for k in ("key", "label", "bytes", "at", "error", "part") if k in i})
        return out
