"""Where a project's checks run: a copy of exactly the commit in the coordinator's own folder,
what a check may see of this machine, and the Python environment the coordinator keeps for it.

The copy is written from the bytes git stored: no checkout, so no filter and no hook of the
repository runs, and nothing that is ignored, uncommitted or left over in the working folder is in
it. Its folder has a random name and is deleted after the run.

This narrows what a check is given. It is not a locked box: a check still runs as the same Windows or
Linux user, and can open and change what that user can, this folder included.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import uuid

import foundry_platform as _plat
from foundry_automation.project_kind import env_name_problem
from foundry_platform import keys as KEYS

from ... import procjob
from ...adapters.git import git_env
from . import packages

LOG = logging.getLogger("foundry_coordinator.checks")
COPIES, ENVS = "checks", "check-envs"          # under the coordinator's state folder
LEFT_S = 86400                                 # a copy this old was left by a run that died
ENVS_KEPT, ENV_UNUSED_S = 3, 14 * 86400
COPY_S = 1800                                  # the longest one copy may take
READY = "foundry-ready.json"

# what every program needs, and nothing else of the coordinator's environment
SEEN = {"PATH", "LANG", "LANGUAGE", "TZ", "TERM"}
SEEN_WINDOWS = {"PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "OS",
                "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "PROGRAMFILES",
                "PROGRAMFILES(X86)", "PROGRAMW6432", "PROGRAMDATA", "COMMONPROGRAMFILES",
                "COMMONPROGRAMFILES(X86)", "COMMONPROGRAMW6432"}


class PlaceError(RuntimeError):
    """The place could not be made: the checks did not run (never a PASS, never a FAIL)."""


# ------------------------------------------------------------------ the copy

def _again(fn, path, _exc) -> None:
    """Git's and pip's files can be read-only. On Windows that stands in the file, elsewhere in its
    folder. A link is never followed: what it points to is not ours."""
    try:
        if _plat.is_windows() and not os.path.islink(path):
            os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        fn(path)
    except OSError:
        pass


def _open_up(path: str) -> None:
    """Every folder below `path` may be read, entered and written by its owner."""
    todo = [path]
    while todo:
        d = todo.pop()
        try:
            os.chmod(d, 0o700)
            with os.scandir(d) as rows:
                todo += [r.path for r in rows if r.is_dir(follow_symlinks=False)]
        except OSError:
            continue


def remove(path: str) -> bool:
    """Delete a folder of ours. False when some of it stays."""
    kw = {"onexc" if sys.version_info >= (3, 12) else "onerror": _again}
    shutil.rmtree(path, **kw)
    if os.path.isdir(path):
        _open_up(path)
        shutil.rmtree(path, **kw)
    return not os.path.lexists(path)


def sweep(state_dir: str) -> None:
    """Copies that a run which died left behind."""
    root = os.path.join(state_dir, COPIES)
    try:
        for n in os.listdir(root):
            p = os.path.join(root, n)
            if time.time() - os.stat(p).st_mtime > LEFT_S and not remove(p):
                LOG.warning("a copy of a check run cannot be deleted: %s", p)
    except OSError:
        pass


_DEVICE = re.compile(r"(con|prn|aux|nul|com\d|lpt\d|conin\$|conout\$)(\..*)?\Z", re.I)


def _bad_name(rel: str, windows: bool = _plat.is_windows()) -> bool:
    """A name that does not become the file it says: outside the copy, or on Windows another file
    (`x.py.` is x.py there, `CONFTE~1.PY` can be conftest.py)."""
    parts = rel.split("/")
    if rel.startswith("/") or ".." in parts or "" in parts or any(p.lower() == ".git" for p in parts):
        return True
    return windows and (bool(re.search(r'[\\:*?"<>|\x00-\x1f]', rel)) or any(
        p[-1] in ". " or _DEVICE.match(p) or re.search(r"~\d", p) for p in parts))


def _entries(workspace: str, revision: str) -> list:
    r = procjob.run_tree(["git", "-C", workspace, "ls-tree", "-r", "-z", "--full-tree", revision],
                         timeout=300, env=git_env())
    if r.returncode != 0:
        raise PlaceError(f"commit {revision[:12]} cannot be read: "
                         + r.stderr.decode("utf-8", "replace").strip()[:200])
    out = []
    for line in r.stdout.split(b"\0"):
        if line:
            meta, _, name = line.partition(b"\t")
            mode, kind, sha = meta.split()[:3]
            out.append((mode.decode(), kind.decode(), sha, name.decode("utf-8", "surrogateescape")))
    return out


def copy_commit(workspace: str, revision: str, dest: str) -> int:
    """Write the files of `revision` into the new folder `dest`. Returns how many."""
    entries = _entries(workspace, revision)
    os.makedirs(dest)
    proc = subprocess.Popen(["git", "-C", workspace, "cat-file", "--batch"], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=git_env(),
                            **procjob._plat.group_kw())
    watch = threading.Timer(COPY_S, lambda: procjob._plat.kill_tree(proc))
    watch.daemon = True
    watch.start()
    n, links = 0, []
    try:
        for mode, kind, sha, rel in entries:
            if kind != "blob":
                continue                                 # a submodule: not part of this repository
            if _bad_name(rel):
                raise PlaceError(f"the file name {rel!r} cannot be written here")
            proc.stdin.write(sha + b"\n")
            proc.stdin.flush()
            head = proc.stdout.readline().split()
            if len(head) != 3 or head[1] != b"blob":
                raise PlaceError(f"git could not give {rel}")
            left = int(head[2])
            path = os.path.join(dest, *rel.split("/"))
            os.makedirs(os.path.dirname(path), exist_ok=True)
            if mode == "120000" and not _plat.is_windows():
                os.symlink(proc.stdout.read(left), os.fsencode(path))
                links.append((rel, path))
            else:
                with open(path, "xb") as f:
                    while left:
                        part = proc.stdout.read(min(left, 1 << 20))
                        if not part:
                            raise PlaceError(f"git stopped while it gave {rel}")
                        f.write(part)
                        left -= len(part)
                if mode == "100755" and not _plat.is_windows():
                    os.chmod(path, 0o755)
            if proc.stdout.read(1) != b"\n":
                raise PlaceError(f"git's answer for {rel} does not end where it should")
            n += 1
        # with everything in place: where each link really leads, through other links too
        top = os.path.realpath(dest)
        for rel, path in links:
            if os.path.commonpath([top, os.path.realpath(path)]) != top:
                raise PlaceError(f"{rel} is a link that leads out of the project")
    except (OSError, ValueError) as e:
        raise PlaceError(f"the copy of {revision[:12]} could not be made: {type(e).__name__}: "
                         f"{e}"[:400]) from None
    finally:
        watch.cancel()
        try:
            proc.stdin.close()
        except OSError:
            pass
        procjob._plat.kill_tree(proc)
        proc.stdout.close()
    return n


class Place:
    """One run's folder: `tree` (the copy, or the working folder itself), `home` and `tmp`. Use as a
    context; everything it made is deleted at the end."""

    def __init__(self, state_dir: str, workspace: str, revision: str, fresh: bool):
        self.state_dir, self.workspace, self.revision, self.fresh = state_dir, workspace, revision, fresh
        self.root = os.path.join(state_dir, COPIES, uuid.uuid4().hex[:12])
        self.home, self.tmp = os.path.join(self.root, "home"), os.path.join(self.root, "tmp")
        self.tree = os.path.join(self.root, "t") if fresh else workspace
        self.env = os.path.join(self.root, "env")           # a Python environment of this run only

    def __enter__(self) -> "Place":
        sweep(self.state_dir)
        try:
            for d in (self.home, self.tmp):
                os.makedirs(d)
            if self.fresh:
                copy_commit(self.workspace, self.revision, self.tree)
        except BaseException as e:
            remove(self.root)
            if isinstance(e, OSError):
                raise PlaceError(f"no folder for the checks: {e}"[:400]) from None
            raise
        return self

    def __exit__(self, *_exc) -> None:
        for wait in (0, 0.5, 2):                # Windows frees an ended program's files a little later
            time.sleep(wait)
            if remove(self.root):
                return
        LOG.warning("a copy of a check run cannot be deleted now: %s (tried again after a day)", self.root)


# ------------------------------------------------------------------ what a check sees

def seen_env(home: str, tmp: str, more=(), hidden=(), python: str = "") -> dict:
    """The whole environment of a check: the names every program needs, those the project's owner
    listed (`more`), a home and a temp folder of its own. `hidden`: names the project's settings
    give a key. Nothing else of the coordinator's is in it."""
    want = set(SEEN) | (SEEN_WINDOWS if _plat.is_windows() else set())
    want |= {KEYS._n(x) for x in more if not env_name_problem(x)}
    hidden = {KEYS._n(x) for x in hidden}
    env = {k: v for k, v in os.environ.items()
           if (KEYS._n(k) in want or k.startswith("LC_")) and KEYS._n(k) not in hidden
           and not KEYS.is_key(k)}
    env.update({"HOME": home, "TMPDIR": tmp, "TEMP": tmp, "TMP": tmp, "CI": "1",
                "PYTHONNOUSERSITE": "1", "PYTHONUTF8": "1", "GIT_TERMINAL_PROMPT": "0",
                "GIT_CONFIG_NOSYSTEM": "1", "GCM_INTERACTIVE": "never",
                # a git command in the copy finds no repository, not one further up either
                "GIT_CEILING_DIRECTORIES": os.path.dirname(home)})
    if _plat.is_windows():
        drive, rest = os.path.splitdrive(home)
        env.update({"USERPROFILE": home, "HOMEDRIVE": drive, "HOMEPATH": rest,
                    "APPDATA": os.path.join(home, "AppData", "Roaming"),
                    "LOCALAPPDATA": os.path.join(home, "AppData", "Local")})
        for k in ("APPDATA", "LOCALAPPDATA"):
            os.makedirs(env[k], exist_ok=True)
    if python:
        bin_dir = os.path.dirname(python)
        env["PATH"] = bin_dir + os.pathsep + env.get("PATH", "")
        env["VIRTUAL_ENV"] = os.path.dirname(bin_dir)
    return env


def program(name: str, env: dict, tree: str) -> str:
    """The program a command starts with. A name with a folder is a file of the project (or a whole
    path); a plain name is looked up on the check's own PATH. Never in the coordinator's current
    folder, where Windows would look first. On Windows a name without an ending gets those of PATHEXT
    first: beside npm.cmd there is a file `npm` that only a Unix shell can run."""
    if os.path.dirname(name):
        places = [name if os.path.isabs(name) else os.path.join(tree, name)]
    else:
        places = [os.path.join(d, name) for d in env.get("PATH", "").split(os.pathsep) if os.path.isabs(d)]
    ends = [""]
    if _plat.is_windows():
        known = [x for x in (env.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD").split(os.pathsep) if x]
        ends = ["", *known] if name.lower().endswith(tuple(x.lower() for x in known)) else [*known, ""]
    for p in places:
        for end in ends:
            hit = os.path.normpath(p) + end
            if os.path.isfile(hit) and (_plat.is_windows() or os.access(hit, os.X_OK)):
                return hit
    raise FileNotFoundError(f"{name} (looked in "
                            + ("the project" if os.path.dirname(name) else "the folders of PATH") + ")")


# ------------------------------------------------------------------ the Python environment
#
# A check can write into the environment it runs in, so no run uses one that another run had. A new
# environment is built in the run's own place. A copy of it is kept before any check runs; the next
# run gets a copy of that copy. What the kept one holds is known by a checksum beside it.

_LOCKS: dict = {}
_KNOWN: dict = {}                              # {kept environment: its checksum}, this process's own
_LOCK = threading.Lock()


def setup_inputs(tree: str, command: list, files: list) -> list:
    """packages.setup_inputs of the files in `tree`."""
    def read(rel: str):
        path = os.path.join(tree, *rel.split("/"))
        if not os.path.isfile(path):
            return None
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                return f.read(1 << 22)
        except OSError:
            return None
    return packages.setup_inputs(read, command, files)


def _hash_file(path: str) -> str:
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return "missing"


def env_key(tree: str, command: list, files: list) -> str:
    what = [sys.version, sys.executable, list(command),
            [[f, _hash_file(os.path.join(tree, *f.split("/")))]
             for f in setup_inputs(tree, command, files)]]
    return hashlib.sha256(json.dumps(what).encode()).hexdigest()[:16]


def env_python(folder: str) -> str:
    return os.path.join(folder, "Scripts", "python.exe") if _plat.is_windows() else \
        os.path.join(folder, "bin", "python")


def copy_env(src: str, dst: str, was: str = "", now: str = "") -> str:
    """Copy an environment and return the checksum of what was copied. An environment holds its own
    path in its settings file and its start programs; `was` and `now` are the random names of the two
    places, which have the same length, so that one can be put where the other was."""
    total = hashlib.sha256()
    old, new = was.encode(), now.encode()
    for here, dirs, names in os.walk(src):
        dirs.sort()
        rel = os.path.relpath(here, src)
        out = os.path.normpath(os.path.join(dst, rel))
        os.makedirs(out)
        for d in [d for d in dirs if os.path.islink(os.path.join(here, d))]:
            dirs.remove(d)
            names.append(d)
        for n in sorted(names):
            path, to = os.path.join(here, n), os.path.join(out, n)
            total.update(os.path.join(rel, n).encode("utf-8", "surrogateescape") + b"\0")
            if os.path.islink(path):
                target = os.readlink(path)
                total.update(b"link " + os.fsencode(target))
                os.symlink(target.replace(was, now) if was else target, to)
                continue
            with open(path, "rb") as f:
                data = f.read()
            total.update(hashlib.sha256(data).digest())
            if old and (n == "pyvenv.cfg" or os.path.basename(here) in ("bin", "Scripts")):
                data = data.replace(old, new)
            with open(to, "wb") as f:
                f.write(data)
            shutil.copystat(path, to)             # Python compares the times with its compiled files
    return total.hexdigest()


def of_the_project(env: str, place: Place) -> str:
    """What in the environment is the project itself ("" = nothing): installed from a folder, or a
    line that points into the place. Such an environment belongs to one commit."""
    tree = os.path.realpath(place.tree)
    for here, dirs, names in os.walk(env):
        if os.path.basename(here) != "site-packages":
            continue
        for d in list(dirs):
            if d.endswith(".dist-info"):
                try:
                    with open(os.path.join(here, d, "direct_url.json"), encoding="utf-8") as f:
                        if str(json.load(f).get("url") or "").startswith("file:"):
                            return d[:-len(".dist-info")]
                except (OSError, ValueError, AttributeError):
                    pass
        for n in names:
            if n.endswith(".egg-link") or n.startswith("__editable__"):
                return n
            if n.endswith(".pth"):
                with open(os.path.join(here, n), encoding="utf-8", errors="replace") as f:
                    for line in f:
                        at = os.path.realpath(os.path.join(here, line.strip()))
                        if line.strip() and (at == tree or at.startswith(tree + os.sep)):
                            return n
        dirs[:] = []
    return ""


def python_env(state_dir: str, project_id: str, place: Place, command: list, files: list,
               run) -> tuple:
    """(python of an environment in this place, what was done). `run(command, python)` fills a command
    in, runs it in the place and returns its exit code and output. Raises SetupFailed."""
    kept = os.path.join(state_dir, ENVS, project_id, env_key(place.tree, command, files))
    clean, record = os.path.join(kept, "clean"), os.path.join(kept, READY)
    me, py, why = os.path.basename(place.root), env_python(place.env), ""
    with _LOCK:
        lock = _LOCKS.setdefault(kept, threading.Lock())
    with lock:
        if os.path.isdir(kept):
            try:
                with open(record, encoding="utf-8") as f:
                    rec = json.load(f)
                got = copy_env(clean, place.env, str(rec["place"]), me)
                if got == _KNOWN.get(kept, rec["sum"]) and os.path.isfile(py):
                    _KNOWN[kept] = got
                    os.utime(record)
                    return py, "a copy of the environment made for the same setup files"
                why = ": the one that was kept is not as it was made"
            except (OSError, ValueError, KeyError, TypeError):
                why = ": the one that was kept could not be read"
            remove(place.env)
            remove(kept)
            _KNOWN.pop(kept, None)
        where = place.env.replace("{", "{{").replace("}", "}}")
        rc, out = run([sys.executable, "-m", "venv",
                       *([] if command else ["--without-pip"]), where], "")
        if rc != 0:
            raise SetupFailed("the Python environment could not be made", out, ours=True)
        if command:
            rc, out = run(command, py)
            if rc != 0:
                raise SetupFailed(f"the setup command ended with exit code {rc}", out)
        own = of_the_project(place.env, place)
        if own:
            return py, (f"a new environment, for this run only: the setup installs the project itself ({own}), "
                        "and an older copy of it must not be what is tested")
        try:
            got = copy_env(place.env, clean)
            with open(record, "w", encoding="utf-8") as f:
                json.dump({"made": time.time(), "place": me, "sum": got, "command": list(command),
                           "files": setup_inputs(place.tree, command, files)}, f)
            _KNOWN[kept] = got
        except OSError:
            remove(kept)                       # not kept: the next run makes its own
    _old_envs(os.path.dirname(kept), kept)
    return py, "a new environment" + why


class SetupFailed(RuntimeError):
    def __init__(self, why: str, output: str = "", ours: bool = False):
        super().__init__(why)
        self.output, self.ours = output, ours


def _old_envs(root: str, now: str) -> None:
    """Environments nobody used for two weeks go; the newest few stay. One that was never finished
    goes after a day."""
    rows = []
    try:
        names = os.listdir(root)
    except OSError:
        return
    for n in names:
        p = os.path.join(root, n)
        try:
            rows.append((os.stat(os.path.join(p, READY)).st_mtime, p))
        except OSError:
            try:
                if p != now and time.time() - os.stat(p).st_mtime > LEFT_S:
                    remove(p)
            except OSError:
                pass
    for used, p in sorted(rows, reverse=True)[ENVS_KEPT:]:
        if p != now and time.time() - used > ENV_UNUSED_S:
            remove(p)
