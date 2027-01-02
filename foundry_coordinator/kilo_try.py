"""`foundry-coordinator kilo-delete-try`: what does Kilo's own delete free? Tried on a copy (v0.181.434).

Kilo keeps every session in one database, which only grows. Before Foundry ever lets Kilo delete an old session,
somebody has to know whether that empties the large tables and whether the file gets smaller. Only Kilo itself can
show it, so this command, started by hand, lets it delete some sessions in a copy and counts before and after.

The real database is only read, byte by byte, and never opened (SQLite would write files beside it). Nor may this
second Kilo open it, and each start of Kilo opens a database. So, before its first start, its program file is read: it
must hold the lines by which Kilo takes the place of its database from KILO_DB before all else (read in 7.8.32). Then it
is asked, in an empty folder, `db path` and `debug paths`: both must answer with the folder made for it. What can not be
read, or answers otherwise, is not used, and the command says what is missing.

It runs on a port of its own, with every folder it knows pointing into the copy's folder. Of this PC's variables it is
given only what a program needs to start (no key, and no proxy: the try needs no network), and the sign-ins and shares
are taken out of the copy first, so a delete reaches nobody outside. Before the first delete Kilo must show a session
by a title that only the copy has. At the end, also after Ctrl+C, Kilo is stopped and the copy removed.
After a hard kill the next start of the coordinator, or of this command, does both (clean_left).

Left out: what Kilo keeps in files beside its database, and whatever it fetches from the internet when it starts."""
from __future__ import annotations

import base64
import contextlib
import http.client
import json
import mmap
import os
import re
import secrets
import shutil
import signal
import socket
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path
from typing import Callable, Optional

import foundry_platform as plat

from . import procjob

SPARE = 1 << 30
FOLDER = "foundry-kilo-try"
NOTE = "THIS-IS-A-COPY.txt"
LEFT = "kilo-try-folder.txt"                # in the state folder while it runs: where the copy is
START_S = 300
CHUNK = 1 << 23
_PRIVATE = re.compile(r"credential|account|share|token", re.I)      # tables emptied in the copy
# the only variables of this PC that go along: what Windows and Linux need to start a program. Everything else stays out,
# for no list of what may hold a sign-in is ever complete. A proxy too: this try needs no network
_ALONG = re.compile(r"PATH|PATHEXT|SYSTEMROOT|SYSTEMDRIVE|WINDIR|COMSPEC|TEMP|TMP|TMPDIR|LANG|LC_[A-Z]+|TZ|NUMBER_OF_PROCESSORS|PROCESSOR_\w+"
                    r"|PROGRAMFILES(?:\(X86\))?|PROGRAMDATA", re.I)
_OF_SESSION = re.compile(r"session|aggregate", re.I)                # a column that names a session


class CannotTry(Exception):
    pass


def real_db() -> Path:
    base = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    return Path(base) / "kilo" / "kilo.db"


def size_of(db: Path) -> int:
    return sum(os.stat(str(db) + s).st_size for s in ("", "-wal") if os.path.exists(str(db) + s))


def gb(n: float) -> str:
    return f"{n / 1e9:.1f} GB" if n >= 1e8 else f"{n / 1e6:.1f} MB"


def _copy(src: str, dst: str) -> None:
    with open(src, "rb") as a, open(dst, "xb") as b:
        while piece := a.read(CHUNK):
            b.write(piece)


def copy_db(db: Path, to: Path) -> None:
    """The main file first, then its log. Kilo changes the main file only when it folds the log in, so a copy during
    which that did not happen is one moment's state, also while Kilo writes on."""
    def stamp():
        s = os.stat(db)
        return s.st_size, s.st_mtime_ns
    for _ in range(3):
        for s in ("", "-wal"):
            Path(str(to) + s).unlink(missing_ok=True)
        before = stamp()
        _copy(str(db), str(to))
        if os.path.exists(str(db) + "-wal"):
            _copy(str(db) + "-wal", str(to) + "-wal")
        if stamp() == before:
            break
    else:
        raise CannotTry("Kilo changed its database three times while it was copied: try again when fewer sessions run")
    with closing(sqlite3.connect(str(to))) as c:
        ok = c.execute("PRAGMA quick_check(1)").fetchone()[0]
    if ok != "ok":
        raise CannotTry(f"the copy is not whole ({ok}): try again when no session runs")


def _tables(c) -> dict:
    """{table: [columns]} of the ordinary tables."""
    names = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    return {n: [r[1] for r in c.execute(f"PRAGMA table_info({_q(n)})")] for n in names}


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def prepare(to: Path, families: int) -> tuple:
    """Take out what reaches outside, choose the oldest sessions with their children, and give the first one a title of
    its own. ([ids, a parent before its children], the title)."""
    with closing(sqlite3.connect(str(to))) as c:
        have = _tables(c)
        if not {"id", "parent_id", "title"} <= set(have.get("session") or []):
            raise CannotTry("this is not a Kilo database as Foundry knows it: it has no table `session` with id, parent_id and title")
        c.execute("PRAGMA secure_delete=ON")
        for t in have:
            if _PRIVATE.search(t):
                c.execute(f"DELETE FROM {_q(t)}")
        order = "time_updated" if "time_updated" in have["session"] else "id"
        rows = c.execute(f"SELECT id, parent_id FROM session ORDER BY {order}").fetchall()
        known, kids = {r[0] for r in rows}, {}
        for i, p in rows:
            kids.setdefault(p, []).append(i)
        ids: list = []

        def add(i, seen):
            if i in seen:
                return
            seen.add(i)
            ids.append(i)
            for k in kids.get(i, []):
                add(k, seen)
        seen: set = set()
        for i in [i for i, p in rows if not p or p not in known][:families]:
            add(i, seen)
        if not ids:
            raise CannotTry("there is no session in it")
        title = "foundry-try-" + secrets.token_hex(8)
        c.execute("UPDATE session SET title=? WHERE id=?", (title, ids[0]))
        c.commit()
    return ids, title


def count(to: Path, ids: list) -> dict:
    """{"pages", "free", "page", "tables": {table: {"rows", "mine", "bytes"}}}; `mine` = rows of these sessions, None where
    the table names no session."""
    with closing(sqlite3.connect(str(to), timeout=60)) as c:
        c.execute("PRAGMA temp_store=MEMORY")
        c.execute("CREATE TEMP TABLE chosen_ (id TEXT PRIMARY KEY)")
        c.executemany("INSERT INTO chosen_ VALUES (?)", [(i,) for i in ids])
        out = {"tables": {}}
        for t, cols in _tables(c).items():
            row = {"rows": c.execute(f"SELECT COUNT(*) FROM {_q(t)}").fetchone()[0], "mine": None, "bytes": 0}
            by = ["id"] if t == "session" else [x for x in cols if _OF_SESSION.search(x)]
            if by:
                where = " OR ".join(f"{_q(x)} IN (SELECT id FROM chosen_)" for x in by)
                length = " + ".join(f"COALESCE(LENGTH(CAST({_q(x)} AS BLOB)), 0)" for x in cols)
                row["mine"], row["bytes"] = c.execute(f"SELECT COUNT(*), COALESCE(SUM({length}), 0) FROM {_q(t)} WHERE {where}").fetchone()
            out["tables"][t] = row
        for k, p in (("pages", "page_count"), ("free", "freelist_count"), ("page", "page_size")):
            out[k] = c.execute(f"PRAGMA {p}").fetchone()[0]
    return out


def fold(to: Path) -> int:
    """The log into the file, when nobody has it open any more; the file's size then."""
    with closing(sqlite3.connect(str(to), timeout=60)) as c:
        c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return to.stat().st_size


# The lines of Kilo's program that say where its database is. Inside the program they stand as UTF-16 or as plain text.
_RULE = (
    ("that KILO_DB is read from the environment", r"KILO_DB:process\.env\.KILO_DB\b"),
    ("that a full path in KILO_DB is the database",
     r'\{if\((\w{1,4})\.KILO_DB\)\{if\(\1\.KILO_DB===":memory:"\|\|[\w$.]{1,24}\(\1\.KILO_DB\)\)return \1\.KILO_DB;'),
    ("the command `db path`", r'describe:"print the database path"'),
    ("the command `debug paths`", r'describe:"show global paths'),
)


def _wide(pattern: str) -> bytes:
    """The same pattern for text in which each character has a zero byte behind it."""
    out, i, brackets = [], 0, False
    while i < len(pattern):
        c = pattern[i]
        if c == "[":
            j = pattern.index("]", i) + 1
            unit, i = pattern[i:j], j
        elif c == "\\":
            unit, i = pattern[i:i + 2], i + 2
            if unit in (r"\1", r"\b"):                 # (a group is two bytes a character already; an edge has none)
                out.append(unit if unit == r"\1" else r"(?![A-Z_]\x00)")
                continue
        elif c in "()":
            out.append(c)
            i += 1
            continue
        else:
            unit, i = c, i + 1
        m = re.match(r"\{\d+,\d+\}", pattern[i:]) if unit != "{" else None
        if m:
            i += m.end()
        out.append(f"(?:{unit}\\x00){m.group(0)}" if m else re.sub(r"^([{}])$", r"\\\1", unit) + r"\x00")
    return "".join(out).encode("ascii")


def program_of(exe: str) -> Path:
    """The program itself. What npm installs under the name `kilo` is a small script that looks for it."""
    at = Path(exe if os.path.isfile(exe) else shutil.which(exe) or exe).resolve()
    if at.stat().st_size > 1 << 22:
        return at
    name = "kilo.exe" if plat.is_windows() else "kilo"
    for up in (at.parent, *list(at.parents)[1:6]):
        for found in sorted((up / "node_modules").glob(f"@kilocode/cli-*/bin/{name}")) + sorted(
                (up / "node_modules").glob(f"@kilocode/cli/node_modules/@kilocode/cli-*/bin/{name}")):
            return found                              # (the plain build sorts before the one for old processors)
    return at


def reads_kilo_db(program: Path) -> str:
    """"" when this program takes its database from KILO_DB, else what is missing. The file is only read."""
    try:
        with open(program, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as m:
            for what, pattern in _RULE:
                if not re.search(_wide(pattern), m) and not re.search(pattern.encode("ascii"), m):
                    return what
    except (OSError, ValueError) as e:
        return f"anything, because the file can not be read ({type(e).__name__})"
    return ""


def _inside(p: str, home: Path) -> bool:
    """Is this path in the folder? Both as the system names them, links followed."""
    a, b = (os.path.normcase(os.path.realpath(x)) for x in (p, home))
    return os.path.isabs(p) and a.startswith(b.rstrip("\\/") + os.sep)


class Kilo:
    """A `kilo serve` of its own, which knows nothing but the folder of the copy."""

    def __init__(self, exe: str, home: Path):
        self.exe, self.home, self.proc = exe, home, None
        self.db = home / "data" / "kilo" / "kilo.db"
        self.password = secrets.token_urlsafe(24)
        self.work = home / "work"
        self.work.mkdir()
        self.log = home / "kilo.log"
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]

    def env(self) -> dict:
        env = {k: v for k, v in os.environ.items() if _ALONG.fullmatch(k)}
        home = str(self.home)
        env.update(HOME=home, USERPROFILE=home, APPDATA=str(self.home / "appdata"), LOCALAPPDATA=str(self.home / "localappdata"),
                   XDG_DATA_HOME=str(self.home / "data"), XDG_CONFIG_HOME=str(self.home / "config"),
                   XDG_STATE_HOME=str(self.home / "state"), XDG_CACHE_HOME=str(self.home / "cache"),
                   KILO_DB=str(self.db), KILO_SERVER_PASSWORD=self.password, KILO_DISABLE_AUTOUPDATE="1", KILO_DISABLE_SHARE="1",
                   KILO_DISABLE_PROJECT_CONFIG="1")      # (nor the project settings of a folder above this one)
        return env

    def _ask(self, *args: str) -> list:
        """The lines a short command of this Kilo prints."""
        try:
            r = subprocess.run([self.exe, *args], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
                               cwd=str(self.work), env=self.env(), stdin=subprocess.DEVNULL, **plat.no_window_kw())
            return [x.strip() for x in r.stdout.splitlines() if x.strip()] if r.returncode == 0 else []
        except (OSError, subprocess.SubprocessError):
            return []

    def version(self) -> str:
        return (self._ask("--version") or ["unknown"])[-1][:60]

    def where(self) -> None:
        """Ask it where it works, in the still empty folder. Raises CannotTry unless all of it is in there."""
        no = "Kilo was not started on anything, and nothing was copied"
        lines = self._ask("db", "path")
        if not lines:
            raise CannotTry(f"this Kilo does not answer `kilo db path`, so it is not known which database it would open. {no}")
        if os.path.normcase(os.path.realpath(lines[-1])) != os.path.normcase(os.path.realpath(self.db)):
            raise CannotTry(f"this Kilo would open another database than the copy ({lines[-1][:200]}). {no}")
        said = {k: v.strip() for k, _, v in (x.partition(" ") for x in self._ask("debug", "paths"))}
        for k in ("data", "config", "state", "cache"):
            if not said.get(k):
                raise CannotTry(f"this Kilo does not say its {k} folder (`kilo debug paths`). {no}")
            if not _inside(said[k], self.home):
                raise CannotTry(f"this Kilo's {k} folder is not the one made for it ({said[k][:200]}). {no}")
        for p in self.db.parent.glob(self.db.name + "*"):        # (an empty one it may have made while it was asked)
            p.unlink()

    def call(self, method: str, path: str, timeout: float = 30):
        """(status, JSON or None)."""
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", method=method, headers={
            "authorization": "Basic " + base64.b64encode(f"kilo:{self.password}".encode()).decode()})
        try:
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=timeout) as r:
                code, raw = r.status, r.read()
        except urllib.error.HTTPError as e:
            code, raw = e.code, e.read()
        try:
            return code, json.loads(raw)
        except ValueError:
            return code, None

    def start(self) -> None:
        procjob._create_time(os.getpid())              # (loads what it needs: no time is lost between the start and the note)
        with open(self.log, "wb") as log:
            self.proc = subprocess.Popen([self.exe, "serve", "--hostname", "127.0.0.1", "--port", str(self.port)], cwd=str(self.work),
                                         env=self.env(), stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, **plat.group_kw())
        # for whoever finds this folder after a hard kill: what runs, and how to know that it is this one
        with open(self.home / NOTE, "a", encoding="utf-8") as f:
            f.write(json.dumps({"kilo": self.proc.pid, "began": procjob._create_time(self.proc.pid), "port": self.port, "password": self.password}) + "\n")
        end = time.monotonic() + START_S
        while time.monotonic() < end:
            if self.proc.poll() is not None:
                break
            try:
                if self.call("GET", "/config", 5)[0] == 200:
                    return
            except OSError:
                pass
            time.sleep(0.3)
        tail = self.log.read_text(encoding="utf-8", errors="replace").replace(self.password, "...")[-600:]
        raise CannotTry(f"this Kilo did not start on the copy. It said: {tail.strip() or 'nothing'}")

    def stop(self) -> None:
        plat.kill_tree(self.proc)


def _remove(d: Path) -> bool:
    for _ in range(20):
        shutil.rmtree(d, ignore_errors=True)
        if not d.exists():
            return True
        time.sleep(0.5)                                # (Windows: Kilo's files are let go a moment after it ended)
    return False


def _left(d: Path) -> bool:
    """Is this the folder of a run that is gone? Raises CannotTry when it is somebody else's or still in use."""
    from .supervisor import pid_alive
    if not d.exists():
        return False
    try:
        m = re.search(r"Process (\d+)", (d / NOTE).read_text(encoding="utf-8"))
        old = time.time() - (d / NOTE).stat().st_mtime > 86400     # (no run takes a day: that number is another program by now)
    except (OSError, ValueError):
        m = None
    if not m:
        raise CannotTry(f"{d} is there and is not one of this command's: name another --folder")
    if int(m.group(1)) != os.getpid() and pid_alive(int(m.group(1))) and not old:
        raise CannotTry(f"this command runs already (process {m.group(1)})")
    return True


def _clear(d: Path) -> None:
    """Remove the folder of a run that was killed, and end the Kilo it started. It is ended only when it is certainly that
    one: the process of the noted number began when the noted one did (a number is given again), and it was started
    as `serve` on the noted port. That holds for one that does not answer as well, because it was stopped while it
    started up. When something says that it runs still and it is not certain which one it is, nothing is ended and nothing removed, and it is
    said: an answer on that port that takes the noted password and refuses another one, or a process that may be it."""
    from .supervisor import pid_alive
    try:
        last = json.loads((d / NOTE).read_text(encoding="utf-8").strip().splitlines()[-1])
        pid, port, began, password = int(last["kilo"]), int(last["port"]), float(last.get("began") or 0), str(last["password"])
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError):
        pid = 0                                        # (no Kilo was started yet)
    if pid:
        now = procjob._create_time(pid) if pid_alive(pid) else 0
        same = now is not None and began and abs(now - began) <= 2
        if same and _serves(pid, port):
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                plat.term_tree(pid)
        elif same or now is None or now and not began or _answers(port, password):
            raise CannotTry(f"the Kilo that an earlier run started may still run (process {pid}, port {port}), and it can not be told for certain: "
                            f"look at that process, end it by hand, then delete {d}")
    if not _remove(d):
        raise CannotTry(f"{d}, left by an earlier run, can not be removed")


def _serves(pid: int, port: int) -> bool:
    """Was this process started as `kilo serve` on that port?"""
    try:
        import psutil
        words = " ".join(psutil.Process(pid).cmdline()).split()
    except Exception:                                            # noqa: BLE001 (not here, gone, or not to be seen)
        return False
    return "serve" in words and ("--port", str(port)) in zip(words, [w.strip('"') for w in words[1:]])


def _answers(port: int, password: str) -> bool:
    """Is it our Kilo that answers there? A program that says yes to everything is not."""
    k = Kilo.__new__(Kilo)
    k.port, k.password = port, secrets.token_urlsafe(24)
    try:
        if k.call("GET", "/config", 5)[0] != 401:
            return False
        k.password = password
        return k.call("GET", "/config", 5)[0] == 200
    except (OSError, ValueError, http.client.HTTPException):
        return False


def _noted(state: str) -> Optional[Path]:
    """The copy that the note in the state folder names, wherever it was made: removed, and its folder returned. Raises
    CannotTry, and keeps the note, when it is still in use or does not go."""
    note = Path(state) / LEFT
    try:
        d = Path(note.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None
    try:
        there = d.name == FOLDER and _left(d)
    except CannotTry as e:
        if "runs already" in str(e):
            raise
        raise CannotTry(f"an earlier run noted its copy of Kilo's database in {d}, and what is there now does not say that it is that copy: "
                        "look at it and delete it by hand") from None
    if there:
        _clear(d)
    note.unlink(missing_ok=True)
    return d if there else None


def clean_left(state: str) -> str:
    """At the coordinator's start: the copy a killed run left behind goes. What was done, or ''."""
    try:
        d = _noted(state)
    except CannotTry as e:
        return "" if "runs already" in str(e) else f"kilo-delete-try: {e}"
    return f"kilo-delete-try: the copy of Kilo's database that an earlier run left was removed: {d}" if d else ""


def clean_at_start(state: str, log: Callable[[str], None]) -> None:
    def go():
        said = clean_left(state)
        if said:
            log(said)
    if (Path(state) / LEFT).exists():
        threading.Thread(target=go, name="foundry-kilo-try-left", daemon=True).start()


def _claim(d: Path, state: str, out: Callable[[str], None]) -> None:
    """Our folder. One that a killed run left is removed, here and where the note says (it may have had another --folder,
    and the note names one only); anything else that has the name is not touched."""
    old = _noted(state)
    if old:
        out(f"A copy that an earlier run left was removed: {old}")
    if _left(d):
        _clear(d)
        out(f"A copy that an earlier run left was removed: {d}")
    Path(state).mkdir(parents=True, exist_ok=True)
    (Path(state) / LEFT).write_text(str(d), encoding="utf-8")
    d.mkdir(parents=True)
    os.chmod(d, 0o700)
    (d / NOTE).write_text(f"A copy of Kilo's database, made by kilo-delete-try. It may be removed. Process {os.getpid()}\n", encoding="utf-8")


def _stop_signals():
    """SIGTERM and a closed window end it like Ctrl+C. Returns what puts the old handlers back."""
    if threading.current_thread() is not threading.main_thread():
        return lambda: None

    def stop(*_):
        raise KeyboardInterrupt
    old = {s: signal.signal(s, stop) for n in ("SIGINT", "SIGTERM", "SIGBREAK", "SIGHUP") if (s := getattr(signal, n, None)) is not None}
    return lambda: [signal.signal(s, h) for s, h in old.items()]


def _deaf() -> None:
    """A second Ctrl+C does not stop the cleaning."""
    if threading.current_thread() is threading.main_thread():
        for n in ("SIGINT", "SIGTERM", "SIGBREAK", "SIGHUP"):
            if getattr(signal, n, None) is not None:
                signal.signal(getattr(signal, n), signal.SIG_IGN)


def run(db: str = "", kilo: str = "", folder: str = "", families: int = 20, state: str = ".",
        out: Callable[[str], None] = print) -> int:
    src = Path(db).expanduser().resolve() if db else real_db()
    exe = kilo or shutil.which("kilo") or shutil.which("kilo.cmd") or ""
    try:
        if not src.is_file():
            raise CannotTry(f"there is no Kilo database at {src}: name it with --db")
        if not exe or not (os.path.isfile(exe) or shutil.which(exe)):
            raise CannotTry("kilo was not found: name it with --kilo")
        if families < 1:
            raise CannotTry("--sessions: 1 or more")
        program = program_of(exe)
        missing = reads_kilo_db(program)
        if missing:
            raise CannotTry(f"this Kilo may open its real database when it starts, so it was not started. Its program ({program}) does not show "
                            f"{missing}. Foundry knows that for Kilo 7.8.32")
        where = Path(folder).expanduser().resolve() if folder else Path(state).resolve()
        where.mkdir(parents=True, exist_ok=True)
        n, free = size_of(src), shutil.disk_usage(where).free
        need = 2 * n + SPARE
        out(f"Kilo's database has {gb(n)}: {src}")
        out(f"If this window is closed by force, run the command again or delete {where / FOLDER}. The coordinator's next start removes it too.")
        out(f"A copy goes to {where / FOLDER}. It needs {gb(n)}, as much again while Kilo deletes, and 1 GB stays free: {gb(need)}. Free there: {gb(free)}.")
        if free < need:
            raise CannotTry("that is too little room: nothing was copied. Name a folder on another disk with --folder")
    except CannotTry as e:
        out(f"Not tried: {e}.")
        return 1
    home, k, code = where / FOLDER, None, 1
    back = _stop_signals()
    mine = False
    try:
        _claim(home, state, out)
        mine = True
        k = Kilo(str(program), home)
        copy = k.db
        copy.parent.mkdir(parents=True)
        out("Asking Kilo which database it would open.")
        k.where()
        out("Copying. The real one is only read.")
        copy_db(src, copy)
        ids, title = prepare(copy, families)
        size = fold(copy)
        version = k.version()
        out(f"Starting Kilo {version} on the copy, port {k.port}.")
        k.start()
        code = _measure(k, copy, ids, title, size, version, out)
    except CannotTry as e:
        out(f"Not tried to the end: {e}.")
    except KeyboardInterrupt:
        out("Stopped.")
        code = 130
    except (OSError, sqlite3.Error) as e:
        out(f"Not tried to the end: {type(e).__name__}: {e}.")
    finally:
        _deaf()
        if k is not None:
            k.stop()
        if mine:
            gone = _remove(home)
            if gone:
                (Path(state) / LEFT).unlink(missing_ok=True)
            out("The copy is removed. This command only read the real database." if gone else f"The copy could NOT be removed: delete {home} by hand.")
            code = code if gone else 1
        back()
    return code


def _measure(k: Kilo, copy: Path, ids: list, title: str, size: int, version: str, out) -> int:
    code, d = k.call("GET", f"/session/{ids[0]}")
    if code != 200 or not isinstance(d, dict) or d.get("title") != title:
        raise CannotTry(f"this Kilo does not show the session that only the copy has (HTTP {code}): it may work on another database. Nothing was deleted")
    before = count(copy, ids)
    out(f"Deleting {len(ids)} old sessions in the copy.")
    took, refused, left, with_parent = [], [], [], 0
    for i in ids:
        if k.call("GET", f"/session/{i}")[0] == 404:
            with_parent += 1
            continue
        t = time.monotonic()
        code, _ = k.call("DELETE", f"/session/{i}", 600)
        took.append(time.monotonic() - t)
        if code >= 300:
            refused.append(code)
        elif k.call("GET", f"/session/{i}")[0] != 404:
            left.append(i)
    k.stop()
    after_size = fold(copy)
    after = count(copy, ids)
    out("")
    out(f"Kilo {version}: {len(took)} deletes, the slowest {max(took, default=0):.1f} s."
        + (f" {with_parent} went with their parent session." if with_parent else "")
        + (f" It refused {len(refused)} (HTTP {refused[0]})." if refused else "") + (f" {len(left)} were still there afterwards." if left else ""))
    out(f"{'table':<28}{'rows':>12}{'after':>12}{'of these':>12}{'after':>12}{'their size':>12}")
    stay, lost = [], []
    for t, b in sorted(before["tables"].items(), key=lambda x: (-x[1]["bytes"], x[0])):
        a = after["tables"].get(t) or {"rows": 0, "mine": 0, "bytes": 0}
        if not b["rows"] and not a["rows"]:
            continue
        out(f"{t[:27]:<28}{b['rows']:>12}{a['rows']:>12}{'-' if b['mine'] is None else b['mine']:>12}{'-' if a['mine'] is None else a['mine']:>12}"
            f"{'-' if b['mine'] is None else gb(b['bytes']):>12}")
        if b["mine"]:
            (stay if a["mine"] else lost).append((t, b["bytes"], a["bytes"]))
    held, still = sum(b for _, b, _ in stay + lost), sum(a for _, _, a in stay)
    freed = after["free"] * after["page"] - before["free"] * before["page"]
    out("")
    if refused or left:
        out("FOUND: Kilo did not delete all of them, so the rest says little.")
    if not stay:
        out(f"FOUND: every table lost the rows of these sessions ({gb(held)} in all).")
    else:
        out(f"FOUND: {', '.join(t for t, _, _ in stay)} kept rows of these sessions: {gb(still)} of {gb(held)} is still there.")
    if after_size < size:
        out(f"FOUND: the file shrank from {gb(size)} to {gb(after_size)}.")
    else:
        out(f"FOUND: the file did not shrink ({gb(size)} before, {gb(after_size)} after). {gb(max(0, freed))} more is free inside it, which Kilo uses again before the file grows.")
    return 0
