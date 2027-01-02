"""Update this PC's Foundry stack to a newer release, on demand or automatically (v0.181.257).

2026-11-23, Victor: "Can you build this update feature in to the client, so it can update on
demand / autoupdate". Until now a release went live by hand: move the deploy checkout
(workspace.deploy) to the new tag, then Restart client. A Restart client alone keeps the
coordinator running on its old code (it is adopted), which is how the coordinator stayed on
v0.181.253 after the router moved to .256.

One update is a job journaled to <state_dir>/client-update.json, so it survives the client's
own restart (and a crash) and carries on from the phase it reached:

  checking                fetch the tags (v0.181.361: from every release source the router
                          names, and all that answer must name the same commit, see
                          release_git.py); the tag must exist, be on origin/main, and name
                          its own release in foundry_router/__init__.py; it must be newer
                          than what the deploy checkout holds; no modified tracked files; and
                          no local change the checkout would throw away. A file is a local
                          change when its blob at HEAD appears nowhere in the tag's history
                          (a deploy snapshot that only copies main's files is fine; one that
                          kept its own copy of a file is not). A ref
                          refs/foundry/pre-update/<id> keeps the old HEAD.
  making_gap              Victor chose "make a gap": every project is paused (safe mode, the
                          same pause the upgrade supervisor uses, actor client-update), so no
                          new sprint session starts, and the job waits until nothing of the
                          coordinator's is working (components.safe_point: sessions, lead and
                          repair work, the Studio gate runner), no Lead upgrade is open and
                          the supervisor holds no upgrade lock. client.update_gap_max_minutes
                          caps the wait; then the pauses are released and the job fails.
  installing              an online backup of coordinator.sqlite, then
                          `git checkout --detach <tag>` in the deploy checkout; when the
                          release changed pyproject.toml / requirements.txt, `pip install -e
                          <deploy>[client]` in its venv (v0.181.300)
  restarting_coordinator  the client restarts the coordinator and waits for a heartbeat from
                          the new process naming the new release
  resuming                the job's own pauses are cleared (an operator's are never touched)
  restarting_supervisor   the supervisor loop restarts on the new code
  restarting_client       an import check of the new code, then a fresh client that adopts
                          every running component (selfrestart); the new client finishes the
                          job when it runs the new release

A failure in installing or restarting_coordinator rolls back: the checkout returns to the old
HEAD (and the old release's requirements are installed again when the new ones were), the database is restored only when the new build migrated it, the coordinator restarts
on the old code and the pauses are released. Kilo, OpenCode, Rojo and Blender are never
restarted. The router runs on another machine and is not updated here.

Automatic: client.auto_update (off by default) starts the same job when the release check
(every client.update_check_minutes) finds a newer release than the deploy checkout holds. A
release whose automatic update failed is not tried again automatically (Update now still
can); one that only found no gap is tried again at the next check.

Back to the release before (v0.181.432, goback.py): the same job, started only by the button on
the Updates card (`back`), to the release this client's own notes name.
"""
from __future__ import annotations
import foundry_platform as _plat

import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Callable, Optional

from . import __version__, autostart, goback as GB, release_git as RG, release_source as RS, selfrestart
from .components import console_python, manager_python, safe_point
from .config import expand

STATE_FILE = "client-update.json"
ACTOR = "client-update"
# v0.181.372: the projects stay paused until the new client answers, so a client that does not
# start can still be undone with the database (before, `resuming` came after the coordinator)
PHASES = ("checking", "making_gap", "installing", "restarting_coordinator",
          "restarting_supervisor", "restarting_client", "resuming")
TERMINAL = ("done", "failed", "rolled_back", "cancelled")
# any failure here puts the old build back
ROLLBACK_PHASES = ("installing", "restarting_coordinator", "restarting_supervisor",
                   "restarting_client")
CHECKOUT_S = 900                              # a slow disk or a virus scanner
# phases a cancel can still stop (nothing has changed yet)
CANCELLABLE = ("checking", "making_gap")
HISTORY = 10
NO_WINDOW = _plat.NO_WINDOW
TAG_RE = re.compile(r"^v?\d+(\.\d+){1,3}$")
SOURCE_ALERT = "release_source"               # a release source problem the owner must look at
SOURCE_WAIT_S = 6 * 3600                      # an automatic update after one: not at every check
SOURCE_TOLD_S = 24 * 3600                     # this long without a usable answer: an alert


class UpdateFailed(RuntimeError):
    pass


class Cancelled(RuntimeError):
    pass


def parse_version(v: str) -> tuple:
    nums = re.findall(r"\d+", str(v or "").split("-")[0].split("+")[0])
    return tuple(int(n) for n in nums[:4]) or (0,)


def git(repo: str, *args: str, check: bool = True, timeout: float = 120,
        env: Optional[dict] = None) -> subprocess.CompletedProcess:
    try:
        r = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, env=env,
                           encoding="utf-8", errors="replace", timeout=timeout,
                           stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
    except subprocess.TimeoutExpired:
        if not check:
            raise
        raise UpdateFailed(f"git {' '.join(args[:3])} did not finish within {int(timeout)} s") \
            from None
    if check and r.returncode:
        raise UpdateFailed(f"git {' '.join(args[:3])} failed: {(r.stderr or r.stdout).strip()[:300]}")
    return r


def write_over(repo: str, sha: str) -> None:
    """The files of `sha` over those in the folder; none is deleted and HEAD stays. Git deletes
    first and writes then: a power cut in between would leave newer files that import one that is
    gone, and a client that does not start cannot undo anything. After this, the checkout only
    has the left-over files to delete."""
    git(repo, "checkout", "--quiet", sha, "--", ".", timeout=CHECKOUT_S)


def move_to(repo: str, sha: str) -> None:
    """The checkout at the older `sha`: its files first, the ones it does not have go last. The
    caller knows that no file under git is modified and that nothing lies in the way (in_the_way)."""
    write_over(repo, sha)
    # forced: where `sha` has a file and the newer release a folder of that name, git takes the
    # file just written for somebody's own and refuses (where capitals count in names)
    git(repo, "-c", "advice.detachedHead=false", "checkout", "--quiet", "--force", "--detach",
        sha, timeout=CHECKOUT_S)
    write_over(repo, "HEAD")              # one whose name changed only its case went with the old name


def in_the_way(repo: str, prior: str, sha: str) -> list:
    """Files nobody put under git that `sha` has and `prior` has not: write_over would replace them."""
    new = git(repo, "diff", "--name-only", "-z", "--no-renames", "--diff-filter=A", prior, sha).stdout.split("\0")
    new = [f for f in new if f and os.path.lexists(os.path.join(repo, *f.split("/")))]
    ours = {f.casefold() for f in git(repo, "ls-tree", "-r", "-z", "--name-only", prior).stdout.split("\0")} if new else ()

    def whole(f: str) -> bool:                    # `prior` made a folder of it, and nothing else lies in there
        return any(x.startswith(f.casefold() + "/") for x in ours) and \
            not git(repo, "ls-files", "--others", "--exclude-standard", "--", ":(literal)" + f).stdout.strip()
    return [f for f in new if f.casefold() not in ours and not whole(f)]


def put_back(repo: str, prior: str, sha: str) -> None:
    """The checkout at `prior` again, also when the checkout of `sha` was cut off half way: HEAD
    still names `prior` then, with some of the new files in place. The caller knows that this
    folder had no local changes and that the git it ended is gone."""
    gd = git(repo, "rev-parse", "--absolute-git-dir").stdout.strip()
    try:
        os.unlink(os.path.join(gd, "index.lock"))      # left by the git that was ended
    except OSError:
        pass
    write_over(repo, prior)
    git(repo, "-c", "advice.detachedHead=false", "checkout", "--quiet", "--force", "--detach",
        prior, timeout=CHECKOUT_S)
    if not sha:
        write_over(repo, "HEAD")
        return
    # new files of the release that no index knows: they would stop the next update
    new = git(repo, "diff", "--name-only", "-z", "--no-renames", "--diff-filter=A", prior,
              sha).stdout.split("\0")
    for rel in [f for f in new if f]:
        p = os.path.join(repo, *rel.split("/"))
        if not os.path.isfile(p) or os.path.islink(p):
            continue
        want = git(repo, "rev-parse", f"{sha}:{rel}", check=False).stdout.strip()
        if git(repo, "hash-object", "--path", rel, "--", p, check=False).stdout.strip() == want:
            try:
                os.unlink(p)
            except OSError:
                pass
    write_over(repo, "HEAD")              # one whose name changed only its case went with the new name


def release_at(repo: str, ref: str) -> str:
    r = git(repo, "show", f"{ref}:foundry_router/__init__.py", check=False)
    if r.returncode:
        return ""
    for line in r.stdout.splitlines():
        if line.startswith("__version__"):
            return line.split("=", 1)[1].strip().strip("\"'")
    return ""


def local_changes(repo: str, head: str, target: str) -> list[str]:
    """Files whose content at `head` appears nowhere in `target`'s history: the checkout of
    `target` would throw them away. Files `head` lacks are not local changes."""
    changed = [f for f in git(repo, "diff", "--name-only", "-z", "--no-renames", head,
                              target).stdout.split("\0") if f]
    if not changed:
        return []
    want = set(changed)
    blobs = {}
    for line in git(repo, "ls-tree", "-r", "-z", head).stdout.split("\0"):
        if not line or "\t" not in line:
            continue
        meta, path = line.split("\t", 1)
        if path in want:
            blobs[path] = meta.split()[2]
    if not blobs:
        return []
    known = {line.split(" ", 1)[0] for line in
             git(repo, "rev-list", "--objects", target, timeout=300).stdout.splitlines() if line}
    return sorted(p for p, b in blobs.items() if b not in known)


def schema_versions(db: str) -> dict:
    from foundry_coordinator.supervisor import schema_versions as sv
    return sv(db)


class Ops:
    """What the update does to the running stack. The manager's own methods; tests replace
    this object."""

    def __init__(self, mgr):
        self.mgr = mgr

    # -- the gap -------------------------------------------------------------------
    def store(self):
        from foundry_coordinator.store import Store
        return Store(os.path.join(expand(self.mgr.cfg["client"]["state_dir"]), "coordinator.sqlite"))

    def busy(self) -> str:
        """'' when nothing of the coordinator's is working, else why not."""
        from foundry_coordinator import supervisor as SUP
        cfg = self.mgr.cfg
        state = expand(cfg["client"]["state_dir"])
        ok, why = safe_point(state, (cfg.get("workspace") or {}).get("game") or "")
        if not ok:
            return why
        if SUP.lock_pid(state):
            return "the upgrade supervisor is in the middle of an upgrade"
        db = os.path.join(state, "coordinator.sqlite")
        if os.path.isfile(db):
            try:
                c = sqlite3.connect(f"file:{Path(db).as_posix()}?mode=ro", uri=True, timeout=5)
                try:
                    n = c.execute("SELECT COUNT(*) FROM upgrade_requests WHERE status NOT IN "
                                  "('done','rolled_back','failed','cancelled')").fetchone()[0]
                except sqlite3.Error:
                    n = 0
                finally:
                    c.close()
                if n:
                    return f"{n} Lead upgrade(s) open"
            except sqlite3.Error as e:
                return f"cannot read the coordinator database ({e})"
        return ""

    # -- the stack -----------------------------------------------------------------
    def heartbeat(self) -> dict:
        p = os.path.join(expand(self.mgr.cfg["client"]["state_dir"]), "coordinator.heartbeat")
        try:
            # v0.181.356: read with delete sharing, so the coordinator's write lands meanwhile
            d = json.loads(_plat.read_shared(p))
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def restart(self, name: str) -> None:
        self.mgr.restart(name, force=True)

    def stop(self, name: str) -> None:
        self.mgr.stop(name)

    def start(self, name: str) -> None:
        self.mgr.start(name)

    def component_wanted(self, name: str) -> bool:
        pr = self.mgr.procs.get(name)
        return bool(pr and pr.want)

    def supervisor_busy(self) -> bool:
        from foundry_coordinator import supervisor as SUP
        return bool(SUP.lock_pid(expand(self.mgr.cfg["client"]["state_dir"])))

    def client_runs_from(self) -> str:
        return str(Path(__file__).resolve().parents[1])

    def frozen(self) -> bool:
        return bool(getattr(sys, "frozen", False))

    def smoke(self, deploy: str) -> str:
        """'' when the new code imports and takes this machine's settings, else the error."""
        r = subprocess.run([console_python(sys.executable), "-c",
                            "import foundry_client.__main__, foundry_client.api, "
                            "foundry_client.manager, foundry_client.tray, foundry_client.relay, "
                            "foundry_client.lane, foundry_client.mcp_relay, "
                            "foundry_coordinator.engine, foundry_coordinator.supervisor\n"
                            "from foundry_client import config\nconfig.load()"],
                           cwd=deploy, capture_output=True, text=True, timeout=180,
                           stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
        return "" if r.returncode == 0 else (r.stderr or r.stdout).strip()[-600:]

    def trial(self, deploy: str, sha: str) -> dict:
        """What an older release's own code makes of this machine's settings (goback.py)."""
        py = GB.python_for(self)
        if not py:
            return {"error": "no Python environment for the release checkout"}
        return GB.trial(git, py, deploy, sha, self.settings_file(),
                        expand((self.mgr.cfg.get("workspace") or {}).get("profiles") or ""),
                        expand(self.mgr.cfg["client"]["state_dir"]))

    def settings_file(self) -> str:
        from .config import config_path
        return str(getattr(self.mgr, "cfg_path", None) or config_path())

    def venv_python(self) -> str:
        """The venv the release checkout's code runs in: a frozen manager's (B1), or this
        client's own when it runs from a venv; '' when there is none."""
        from .components import manager_python
        py = manager_python(self.mgr.cfg)
        if py:
            return py
        if not self.frozen() and sys.prefix != getattr(sys, "base_prefix", sys.prefix):
            return console_python(sys.executable)
        return ""

    def pip_install(self, py: str, deploy: str) -> str:
        """pip install -e <deploy>[client] in that venv: '' when it worked, else the error."""
        try:
            r = subprocess.run([py, "-m", "pip", "install", "--quiet",
                                "--disable-pip-version-check", "-e", deploy + "[client]"],
                               cwd=deploy, capture_output=True, text=True, timeout=1800,
                               stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
        except (OSError, subprocess.SubprocessError) as e:
            return str(e)
        return "" if r.returncode == 0 else (r.stderr or r.stdout).strip()[-600:]

    def restart_client(self, deploy: str, journal: str = "") -> None:
        # selfrestart, autostart and components are imported with this module: once the checkout
        # has moved, a lazy import here would load the NEW code into this old client
        if autostart.service_path().is_file() and not _plat.is_windows():
            # the unit gets the new release's restart rules before the restart that needs them
            subprocess.run([console_python(sys.executable), "-m", "foundry_client",
                            "refresh-service"], cwd=deploy, capture_output=True, timeout=120,
                           stdin=subprocess.DEVNULL)
        selfrestart.restart(self.mgr, cwd=deploy, journal=journal, delay=2.0)

    def client_answers(self) -> bool:
        """This client's own page answers (the update is not over before)."""
        import urllib.error
        import urllib.request
        op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            op.open(f"http://127.0.0.1:{self.mgr.cfg['client']['api_port']}/api/status",
                    timeout=3).close()
            return True
        except urllib.error.HTTPError:
            return True
        except (OSError, ValueError):
            return False

    def event(self, text: str) -> None:
        self.mgr._event("update", text)


class Updater:
    def __init__(self, mgr, ops: Optional[Ops] = None, clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep, poll: float = 5.0,
                 health_timeout: float = 240.0, current: str = __version__):
        self.mgr = mgr
        self.ops = ops or Ops(mgr)
        self.clock, self.sleep, self.poll = clock, sleep, poll
        self.health_timeout = health_timeout
        self.current = current
        self.lock = threading.RLock()
        self.thread: Optional[threading.Thread] = None
        self.cancel_evt = threading.Event()

    # ---------------------------------------------------------------- the journal
    @property
    def cfg(self) -> dict:
        return self.mgr.cfg

    def path(self) -> str:
        return os.path.join(expand(self.cfg["client"]["state_dir"]), STATE_FILE)

    def deploy(self) -> str:
        return expand((self.cfg.get("workspace") or {}).get("deploy") or "")

    def load(self) -> dict:
        try:
            with open(self.path(), encoding="utf-8") as fh:
                d = json.load(fh)
            if isinstance(d, dict):
                d.setdefault("job", None)
                d.setdefault("history", [])
                d.setdefault("auto_failed", [])
                return d
        except (OSError, ValueError):
            pass
        return {"job": None, "history": [], "auto_failed": []}

    def save(self, d: dict) -> None:
        p = self.path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(d, fh, indent=1, sort_keys=True, default=str)
        os.replace(tmp, p)

    def _note(self, d: dict, text: str, phase: Optional[str] = None) -> None:
        job = d["job"]
        if phase:
            job["phase"] = phase
        job["updated_ts"] = self.clock()
        job.setdefault("log", []).append({"ts": self.clock(), "phase": job["phase"], "text": text})
        job["log"] = job["log"][-60:]
        self.save(d)
        try:
            self.ops.event(f"{job['tag']}: {text}")
        except Exception:                                         # noqa: BLE001
            pass

    def _finish(self, d: dict, status: str, text: str, error: str = "") -> dict:
        job = d["job"]
        job.update(status=status, error=error[:1500], ended_ts=self.clock())
        self._note(d, text)
        if status in ("failed", "rolled_back") and job.get("auto") and not job.get("retry_auto"):
            d["auto_failed"] = (d.get("auto_failed") or [])[-20:] + [job["tag"]]
        hist = list(d.get("history") or [])
        if job.get("source_retry") and hist and hist[0].get("source_retry") and \
                hist[0].get("tag") == job["tag"]:
            hist.pop(0)                           # the same release tried again: one row, the newest
        d["history"] = ([job] + hist)[:HISTORY]
        if status == "done":
            GB.remember(d, job)
        d["job"] = None
        self.save(d)
        return job

    # ---------------------------------------------------------------- the API
    def status(self) -> dict:
        with self.lock:
            d = self.load()
        cl = self.cfg["client"]
        job = d["job"]
        running = bool(self.thread and self.thread.is_alive())
        return {"job": job, "running": running or bool(job),
                "back": {} if job else self._previous_kept(d),
                "history": [{k: h.get(k) for k in ("id", "tag", "status", "error", "auto", "back",
                                                   "started_ts", "ended_ts", "prior_release")}
                            for h in d["history"]],
                "auto_update": bool(cl.get("auto_update")),
                "installed": self.installed(),
                "cancellable": bool(job and job.get("phase") in CANCELLABLE)}

    def busy(self) -> bool:
        """An update runs, or one that was cut off may still carry on or go back."""
        with self.lock:
            if self.thread and self.thread.is_alive():
                return True
            try:
                with open(self.path(), encoding="utf-8") as fh:
                    return bool(json.load(fh).get("job"))
            except FileNotFoundError:
                return False
            except (OSError, ValueError, AttributeError):
                return True                       # not readable: nobody knows, so take it as yes

    def not_put_back(self) -> Optional[set]:
        """The updates that failed and could not be put back, as far as the notes go: the copy of such a one may
        be the only database from before it. None = the notes could not be read."""
        with self.lock:
            try:
                with open(self.path(), encoding="utf-8") as fh:
                    return {str(h["id"]) for h in json.load(fh).get("history") or [] if h.get("status") == "failed"}
            except FileNotFoundError:
                return set()
            except (OSError, ValueError, AttributeError, KeyError, TypeError):
                return None

    def installed(self) -> str:
        dep = self.deploy()
        if not dep or not os.path.isdir(os.path.join(dep, ".git")):
            return ""
        try:
            return release_at(dep, "HEAD")
        except (UpdateFailed, OSError, subprocess.SubprocessError):
            return ""

    def previous(self, d: Optional[dict] = None) -> dict:
        """The release the button goes back to: {tag, release, sha, says}, or {why} it cannot."""
        dep = self.deploy()
        if not dep or not os.path.isdir(os.path.join(dep, ".git")):
            return {"why": "no release checkout is set (workspace.deploy)"}
        try:
            head = git(dep, "rev-parse", "HEAD").stdout.strip()
            found = GB.find(self.load() if d is None else d, head)
            return found if found.get("why") else {**found, "says": GB.says(found, release_at(dep, head))}
        except (UpdateFailed, OSError, subprocess.SubprocessError) as e:
            return {"why": f"the release checkout could not be read: {e}"[:300]}

    def _previous_kept(self, d: dict) -> dict:
        """previous(), for the page that asks every few seconds: read again when the checkout or
        the notes changed, and after half a minute."""
        try:
            st = os.stat(self.path())
            key = (st.st_mtime_ns, st.st_size)
        except OSError:
            key = ()
        try:
            with open(os.path.join(self.deploy(), ".git", "HEAD"), encoding="utf-8") as fh:
                key += (self.deploy(), fh.read())
        except OSError:
            key += (self.deploy(),)
        now, kept = time.monotonic(), self.__dict__.get("_prev")
        if not kept or kept[0] != key or now - kept[1] > 30:
            kept = self._prev = (key, now, self.previous(d))
        return kept[2]

    def back(self, tag: str) -> dict:
        """Go back to the release before the installed one. `tag` is the one the page asked with:
        another one is refused, so nothing but what was confirmed is installed."""
        return self.start(tag, back=True)

    def start(self, tag: str = "", auto: bool = False, back: bool = False) -> dict:
        """Start an update to `tag` (default: the newest release the check found)."""
        with self.lock:
            d = self.load()
            if d["job"] or (self.thread and self.thread.is_alive()):
                return {"error": "an update is already running", "job": d["job"]}
            dep = self.deploy()
            if not dep or not os.path.isdir(os.path.join(dep, ".git")):
                return {"error": "set the coordinator release checkout (workspace.deploy) in "
                                 "Settings: the update moves that checkout to the new release"}
            if self.ops.frozen() and not manager_python(self.cfg):
                # B1 (v0.181.300): an installed client without the deploy venv runs the
                # coordinator from its own bundle, so moving the checkout would change nothing
                # and the job would time out waiting for the new release, then roll back
                return {"error": "this Foundry Client is an installed build and runs the "
                                 "coordinator from its own bundle: there is no Python "
                                 f"environment (venv) for the release checkout {dep} (looked for "
                                 "<root>/venv beside it, or set workspace.venv in Settings). "
                                 "Run Setup (Components: Foundry release) or the workstation "
                                 "installer once to create it; then Update now can move the "
                                 "coordinator to a new release"}
            if not tag:
                u = self.mgr.update.snapshot()
                tag = u.get("latest") or ""
                if not tag:
                    return {"error": "no release found yet: use Check for updates first"}
            tag = tag.strip()
            if not TAG_RE.match(tag):
                return {"error": f"{tag!r} is not a release tag"}
            if not tag.startswith("v"):
                tag = "v" + tag
            to = self.previous(d) if back else {}
            if back and (to.get("why") or to["tag"] != tag):
                return {"error": to.get("why") or f"the release before the installed one is {to['tag']}, not {tag}"}
            job = {"id": time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6], "tag": tag,
                   "release": tag[1:], "auto": bool(auto), "phase": PHASES[0],
                   "status": "running", "started_ts": self.clock(), "updated_ts": self.clock(),
                   "log": [], "pauses": {}, "error": ""}
            if back:
                job.update(back=True, known_sha=to["sha"])
            d["job"] = job
            self.cancel_evt.clear()
            self._note(d, ("going back" if back else "automatic update" if auto else "update") + f" to {tag} started")
            self._spawn()
            return {"ok": True, "job": job}

    def cancel(self) -> dict:
        with self.lock:
            d = self.load()
            job = d["job"]
            if not job:
                return {"error": "no update is running"}
            if job["phase"] not in CANCELLABLE:
                return {"error": f"too late to cancel: the update is {job['phase'].replace('_', ' ')}"}
            self.cancel_evt.set()
            if not (self.thread and self.thread.is_alive()):
                self._release(d)
                return {"ok": True, "job": self._finish(d, "cancelled", "cancelled")}
            return {"ok": True, "note": "cancelling"}

    def resume_on_start(self) -> None:
        """A job the previous client left running carries on here."""
        with self.lock:
            d = self.load()
            if d["job"] and not (self.thread and self.thread.is_alive()):
                self._note(d, "resumed after a client start")
                self._spawn()

    def maybe_auto(self) -> Optional[dict]:
        """The release check found something: start an automatic update when it is on."""
        if not self.cfg["client"].get("auto_update"):
            return None
        u = self.mgr.update.snapshot()
        latest = u.get("latest") or ""
        if not latest or u.get("error"):
            return None
        with self.lock:
            d = self.load()
            if d["job"] or (self.thread and self.thread.is_alive()):
                return None
            tag = latest if latest.startswith("v") else "v" + latest
            if tag in (d.get("auto_failed") or []):
                return None
            w = d.get("source_wait") or {}
            if w.get("tag") == tag and self.clock() < (w.get("next") or 0):
                return None
        have = self.installed()
        if not have or parse_version(latest) <= parse_version(have):
            return None
        return self.start(tag, auto=True)

    def _spawn(self) -> None:
        self.thread = threading.Thread(target=self._drive, name="foundry-client-update",
                                       daemon=True)
        self.thread.start()

    # ---------------------------------------------------------------- the job
    def _drive(self) -> None:
        try:
            self.run_job()
        except Exception as e:                                    # noqa: BLE001
            with self.lock:
                d = self.load()
                if d["job"]:
                    self._release(d)
                    self._finish(d, "failed", "the update stopped on an internal error",
                                 f"{type(e).__name__}: {e}")

    def run_job(self) -> Optional[dict]:
        while True:
            with self.lock:
                d = self.load()
            job = d["job"]
            if not job:
                return None
            phase = job["phase"]
            if phase == "verifying_client":
                out = self._verify_client(d)
                if out is not None:
                    return out
                continue
            try:
                if self.cancel_evt.is_set() and phase in CANCELLABLE:
                    raise Cancelled()
                out = getattr(self, "_" + phase)(d)
            except Cancelled:
                self._release(d)
                return self._finish(d, "cancelled", "cancelled; nothing was changed")
            except UpdateFailed as e:
                if phase in ROLLBACK_PHASES:
                    return self._rollback(d, f"{phase.replace('_', ' ')}: {e}")
                self._release(d)
                return self._finish(d, "failed", f"stopped at {phase.replace('_', ' ')}; "
                                                 "nothing was changed", str(e))
            except Exception as e:                                # noqa: BLE001
                # v0.181.372: a locked file, a database error, a restart that failed: whatever
                # it was, a half-made change is undone (before, the new release stayed)
                if phase not in ROLLBACK_PHASES:
                    raise
                return self._rollback(d, f"{phase.replace('_', ' ')}: {type(e).__name__}: {e}")
            if out is not None:            # the phase ended the job (done, or a client restart)
                return out
            nxt = PHASES.index(phase) + 1
            if nxt >= len(PHASES):
                return self._finish(d, "done", job.pop("end_text", "") or f"updated to {job['tag']}",
                                    job.pop("end_error", ""))
            self._note(d, f"{phase.replace('_', ' ')} done", PHASES[nxt])

    # checking --------------------------------------------------------------------
    def _release_sha(self, d: dict) -> str:
        """The release's commit, its tag in the deploy checkout. GitHub only (the router's
        default): the checkout's own origin, as always. Else every release source (v0.181.361):
        the same commit on all that answer, else nothing is changed."""
        job, dep = d["job"], self.deploy()
        tag = job["tag"]
        sl = getattr(self.mgr, "release_sources", None)
        sources = sl.refresh() if sl else [RS.github()]
        if not RS.plain(sources):
            return self._from_sources(d, sources)
        try:
            git(dep, "fetch", "--quiet", "origin", "--tags",
                "+refs/heads/main:refs/remotes/origin/main", timeout=300)
        except UpdateFailed:
            if job.get("back"):
                raise
            # v0.181.372: no connection says nothing about the release: tried again later
            job["retry_auto"] = True
            d["source_wait"] = {"tag": tag, "next": self.clock() + SOURCE_WAIT_S,
                                "since": (d.get("source_wait") or {}).get("since") or self.clock()}
            raise
        r = git(dep, "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}", check=False)
        if r.returncode:
            raise UpdateFailed(f"the tag {tag} is not in the repository")
        sha = r.stdout.strip()
        if git(dep, "merge-base", "--is-ancestor", sha, "refs/remotes/origin/main",
               check=False).returncode:
            raise UpdateFailed(f"{tag} is not on main")
        self._checked(d, RG.signed, sources, sources, tag, sha)
        self._sources_ok(d)
        return sha

    def _checked(self, d: dict, fn: Callable, *args):
        """A release_git step; what stops it fails the job. What can be put right without a new
        release (no answer, another certificate, sources that differ) keeps the release out of
        auto_failed: an automatic update tries it again after SOURCE_WAIT_S. All but a source
        that did not answer is an alert at once; that is one after a day."""
        try:
            return fn(*args)
        except (RS.PinMismatch, RG.ReleaseError) as e:
            job, now = d["job"], self.clock()
            if job.get("back"):                   # the owner is at the page, and reads it there
                raise UpdateFailed(str(e)) from None
            quiet = isinstance(e, RG.ReleaseError) and e.retry
            if quiet or isinstance(e, RS.PinMismatch) or e.differs:
                # since: the first try that failed, whatever its release; a good check ends it
                since = (d.get("source_wait") or {}).get("since") or now
                d["source_wait"] = {"tag": job["tag"], "since": since, "next": now + SOURCE_WAIT_S}
                job["retry_auto"] = job["source_retry"] = True
                quiet = quiet and now - since < SOURCE_TOLD_S
            alert = getattr(self.mgr, "_alert", None)
            if alert and not quiet:
                alert(SOURCE_ALERT, f"{job['tag']} was not installed: {e}. Put it right, then "
                                    "press Update now")
            raise UpdateFailed(str(e)) from None

    def _sources_ok(self, d: dict, every: bool = True) -> None:
        """The release can be used: the wait of an earlier try goes, and its alert too when
        every source answered and agreed. An older release says nothing about a newer one's."""
        if d["job"].get("back"):
            return
        d.pop("source_wait", None)
        clear = getattr(self.mgr, "_clear_alert", None)
        if clear and every:
            clear(SOURCE_ALERT)

    def _from_sources(self, d: dict, sources: list) -> str:
        job, dep = d["job"], self.deploy()
        tag = job["tag"]

        def run(args: list, env: Optional[dict], timeout: float) -> tuple:
            try:
                r = git(dep, *args, check=False, timeout=timeout, env=RG.merged_env(env))
            except subprocess.TimeoutExpired:
                return 124, f"git did not finish within {int(timeout)} s"
            return r.returncode, r.stdout if r.returncode == 0 else r.stderr or r.stdout
        rel = self._checked(d, RG.fetch, run, sources, tag)
        for n in rel.notes:
            self._note(d, n)
        self._checked(d, RG.signed, sources, rel.answered, tag, rel.commit)
        self._sources_ok(d, every=len(rel.answered) == len(sources))
        have = git(dep, "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}", check=False)
        if have.returncode:                       # new here: made only when still absent
            git(dep, "update-ref", f"refs/tags/{tag}", rel.obj, "0" * len(rel.obj))
        else:
            at = git(dep, "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}",
                     check=False).stdout.strip()
            if at != rel.commit:
                raise UpdateFailed(f"the deploy checkout already has a tag {tag} at "
                                   f"{at or 'no commit'}, but the release is {rel.commit}")
        self._note(d, f"read {tag} from {rel.read_from()}")
        return rel.commit

    def _checking(self, d: dict) -> None:
        job, dep = d["job"], self.deploy()
        tag = job["tag"]
        sha = self._release_sha(d)
        rel = release_at(dep, sha)
        if rel != job["release"]:
            raise UpdateFailed(f"{tag} names release {rel or 'none'} in foundry_router/__init__.py")
        head = git(dep, "rev-parse", "HEAD").stdout.strip()
        have = release_at(dep, head)
        job.update(sha=sha, prior_sha=head, prior_release=have)
        if head == sha:
            raise UpdateFailed(f"the deploy checkout is already on {tag}")
        if not job.get("back") and have and parse_version(rel) <= parse_version(have):
            raise UpdateFailed(f"{tag} is not newer than the installed {have}")
        dirty = git(dep, "status", "--porcelain", "--untracked-files=no").stdout.strip()
        if dirty:
            raise UpdateFailed("the deploy checkout has modified files; commit or undo them "
                               "first: " + "; ".join(dirty.splitlines()[:10]))
        if job.get("back"):
            self._checking_back(d, head, sha)
        # going back, HEAD is the release an update put here: everything in it is published
        lost = [] if job.get("back") else local_changes(dep, head, sha)
        if lost:
            raise UpdateFailed(f"the deploy checkout has its own version of {len(lost)} file(s) "
                               f"that {tag} would replace: {', '.join(lost[:15])}"
                               + (" …" if len(lost) > 15 else "")
                               + ". Put those changes on main, or check out the release by hand")
        git(dep, "update-ref", f"refs/foundry/pre-update/{job['id']}", head)
        self._note(d, f"{tag} ({sha[:9]}) checks out cleanly over {have or head[:9]}")

    def _checking_back(self, d: dict, head: str, sha: str) -> None:
        """What an update need not ask: is it the very release that was here, and can it read
        what is here now? Nothing has changed yet."""
        job, dep = d["job"], self.deploy()
        now = GB.find(d, head)
        if now.get("why") or now["sha"] != job["known_sha"]:
            raise UpdateFailed("the release checkout changed meanwhile; look at the page again")
        if sha != job["known_sha"]:
            raise UpdateFailed(f"what was installed before is not the published {job['tag']} (it was commit "
                               f"{job['known_sha'][:9]}, the release is {sha[:9]}). {GB.GUIDE}")
        idle = self._can_read(sha)
        self._note(d, f"{job['tag']} can read this machine's settings and database")
        if idle:
            self._note(d, f"{len(idle)} setting(s) it does not know stay in the file and do nothing meanwhile: "
                          + ", ".join(idle[:12]) + (" ..." if len(idle) > 12 else ""))

    def _can_read(self, sha: str) -> list:
        """UpdateFailed when the older release cannot read what is here now (goback.look)."""
        dep, state = self.deploy(), expand(self.cfg["client"]["state_dir"])
        db = os.path.join(state, "coordinator.sqlite")
        try:
            tables = schema_versions(db) if os.path.isfile(db) else {}
        except Exception as e:                                    # noqa: BLE001
            raise UpdateFailed(f"the coordinator's database could not be read ({type(e).__name__}: {e})") from None
        why, idle = GB.look(self.ops.trial(dep, sha), self.ops.settings_file(), tables,
                            expand((self.cfg.get("workspace") or {}).get("profiles") or ""), state)
        if why:
            raise UpdateFailed(why)
        there = in_the_way(dep, "HEAD", sha)
        if there:
            raise UpdateFailed("the older release would replace files that were put into the release checkout by hand: "
                               + ", ".join(there[:10]))
        return idle

    def _leave_out(self, d: dict) -> None:
        """Automatic updates leave out the release that was left and the newest one there is now
        (asked again: the older client looks seconds after its start): else the next check would
        undo the way back. The older client obeys this list too."""
        job = d["job"]
        if "left_out" in job:                     # this step runs again after a stop: it was done
            return
        new = [f"v{job['prior_release']}"] if job.get("prior_release") else []
        try:
            seen = self.mgr.update.poll()
        except Exception as e:                                    # noqa: BLE001
            seen = {"error": f"{type(e).__name__}: {e}"}
        latest = str(seen.get("latest") or self.mgr.update.snapshot().get("latest") or "")
        if (seen.get("error") or not latest) and self.cfg["client"].get("auto_update"):
            self._note(d, "the newest release could not be asked for just now: one that came out since the last check "
                          "would be installed by the automatic updates")
        if latest and parse_version(latest) > parse_version(job["release"]):
            new.append(latest if latest.startswith("v") else "v" + latest)
        have = d.get("auto_failed") or []
        job["left_out"] = [t for t in dict.fromkeys(new) if t not in have]
        d["auto_failed"] = (have + job["left_out"])[-20:]
        self.save(d)

    # making_gap ------------------------------------------------------------------
    def _pause_all(self, d: dict) -> int:
        from foundry_coordinator.telemetry import PROJECT_PAUSE_META
        job = d["job"]
        store = self.ops.store()
        new = 0
        try:
            for proj in store.projects():
                p = proj["project_id"]
                if p in job["pauses"]:
                    continue
                new += 1
                if proj["paused"]:
                    job["pauses"][p] = False         # someone else's pause: left alone
                    continue
                note = f"paused for the update to {job['tag']}"
                meta = {"mode": "safe", "note": note, "actor": ACTOR, "since": self.clock(),
                        "tasks": [], "resume_after_upgrade": False, "version": {},
                        "upgrade_id": job["id"]}
                store.set_meta(PROJECT_PAUSE_META + p, json.dumps(meta, sort_keys=True))
                store.set_project_paused(p, True, note)
                job["pauses"][p] = True
        finally:
            store.conn.close()
        if new:
            self.save(d)
        return new

    def _release(self, d: dict) -> list:
        """Clear the job's own pauses; a pause an operator took over is kept."""
        from foundry_coordinator.telemetry import PROJECT_PAUSE_META
        job = d.get("job") or {}
        owned = [p for p, mine in (job.get("pauses") or {}).items() if mine]
        if not owned:
            return []
        out = []
        try:
            store = self.ops.store()
        except Exception:                                         # noqa: BLE001
            return []
        try:
            for p in owned:
                try:
                    meta = json.loads(store.meta(PROJECT_PAUSE_META + p) or "{}")
                except ValueError:
                    meta = {}
                if meta and (meta.get("actor") != ACTOR or meta.get("upgrade_id") != job["id"]):
                    continue
                store.x("DELETE FROM meta WHERE key=?", (PROJECT_PAUSE_META + p,))
                if store.project(p):
                    store.set_project_paused(p, False, "")
                out.append(p)
                job["pauses"][p] = False
        finally:
            store.conn.close()
        if out:
            self.save(d)
        return out

    def _making_gap(self, d: dict) -> None:
        job = d["job"]
        limit = int(self.cfg["client"].get("update_gap_max_minutes") or 60) * 60
        job.setdefault("gap_since", self.clock())
        n = self._pause_all(d)
        if n:
            self._note(d, f"paused {sum(1 for v in job['pauses'].values() if v)} project(s) so "
                          "no new session starts; waiting for the running ones to finish")
        last = ""
        while True:
            if self.cancel_evt.is_set():
                raise Cancelled()
            self._pause_all(d)                    # a project registered meanwhile
            why = self.ops.busy()
            if not why:
                if job.get("back"):
                    self._can_read(job["sha"])    # settings can have come from the router while it waited
                self._note(d, "nothing is working: the gap is there")
                return
            if why != last:
                job["waiting_for"] = why
                self._note(d, f"waiting: {why}")
                last = why
            if self.clock() - job["gap_since"] > limit:
                job["retry_auto"] = True          # busy, not broken: the next check tries again
                raise UpdateFailed(f"no gap within {limit // 60} min ({why}); the projects "
                                   "carry on and the update can be tried again")
            self.sleep(self.poll)

    # installing ------------------------------------------------------------------
    def _installing(self, d: dict) -> None:
        job, dep = d["job"], self.deploy()
        state = expand(self.cfg["client"]["state_dir"])
        db = os.path.join(state, "coordinator.sqlite")
        if "backup" not in job and os.path.isfile(db):
            bdir = os.path.join(state, "update_backups", job["id"])
            os.makedirs(bdir, exist_ok=True)
            dst = os.path.join(bdir, "coordinator.sqlite")
            src = sqlite3.connect(db, timeout=30)
            out = sqlite3.connect(dst + ".tmp")
            try:
                src.backup(out)
            finally:
                out.close()
                src.close()
            os.replace(dst + ".tmp", dst)
            job["backup"] = dst
            try:
                job["schema_before"] = schema_versions(dst)
            except Exception:                                     # noqa: BLE001
                job["schema_before"] = None
            self._note(d, "coordinator database backed up")
        head = git(dep, "rev-parse", "HEAD").stdout.strip()
        if head != job["sha"]:
            if head != job["prior_sha"]:
                raise UpdateFailed(f"the deploy checkout moved to {head[:9]} during the update")
            if job.get("back") and not job.get("install_started"):      # (after a stop half of it can be written)
                mine = git(dep, "status", "--porcelain", "--untracked-files=no").stdout.splitlines()
                if mine:
                    raise UpdateFailed("files in the release checkout were modified meanwhile: "
                                       + ", ".join(x[3:] for x in mine[:10]))
            job["install_started"] = True
            self.save(d)
            if job.get("back"):
                move_to(dep, job["sha"])
            else:
                git(dep, "-c", "advice.detachedHead=false", "checkout", "--quiet", "--detach",
                    job["sha"], timeout=CHECKOUT_S)
        if git(dep, "rev-parse", "HEAD").stdout.strip() != job["sha"]:
            raise UpdateFailed("the checkout did not land on the release")
        self._note(d, f"deploy checkout moved to {job['tag']}")
        self._requirements(d)
        if self._runs_here():
            err = self.ops.smoke(dep)
            if err:
                raise UpdateFailed(f"the new client does not start on this machine: {err}")

    def _runs_here(self) -> bool:
        """This client's own code is the checkout that moves (not an installed build)."""
        if self.ops.frozen():
            return False
        try:
            return os.path.samefile(self.ops.client_runs_from(), self.deploy())
        except OSError:
            return False

    DEPENDENCY_FILES = ("pyproject.toml", "requirements.txt")

    def _requirements(self, d: dict) -> None:
        """A release whose pyproject.toml / requirements.txt changed gets them installed into
        the venv (pip install -e <deploy>[client]) before anything restarts on it; a failure
        rolls back, and the rollback installs the old release's again."""
        job, dep = d["job"], self.deploy()
        if job.get("deps") == "installed":
            return
        diff = git(dep, "diff", "--name-only", job["prior_sha"], job["sha"], "--",
                   *self.DEPENDENCY_FILES, check=False)
        if diff.returncode != 0 or not diff.stdout.strip():
            return
        venv = getattr(self.ops, "venv_python", None)
        py = venv() if venv else ""
        if not py:
            self._note(d, "the release changes its requirements, but no venv was found to "
                          "install them into")
            return
        job["deps"] = "installing"
        self.save(d)
        err = self.ops.pip_install(py, dep)
        if err:
            raise UpdateFailed(f"pip install of the release's requirements failed: {err}")
        job["deps"] = "installed"
        self._note(d, "the release's requirements installed in the venv")

    # restarting_coordinator ------------------------------------------------------
    def _wait_coordinator(self, release: str, since: float, old_pid: int) -> str:
        """'' once a coordinator other than `old_pid` beats with `release` after `since`."""
        deadline = self.clock() + self.health_timeout
        seen = {}
        while self.clock() < deadline:
            seen = self.ops.heartbeat()
            pid = int(seen.get("pid") or 0)
            ver = str(seen.get("release") or seen.get("version") or "")
            if pid and pid != old_pid and float(seen.get("ts") or 0) >= since and ver == release \
                    and seen.get("ok", True):
                return ""
            self.sleep(min(self.poll, 2.0))
        return (f"no heartbeat from a coordinator on {release} within "
                f"{int(self.health_timeout)} s (last: pid {seen.get('pid')}, "
                f"{seen.get('release') or seen.get('version') or 'no version'}"
                + (f", errors {seen.get('errors')}" if seen.get("errors") else "") + ")")

    def _restarting_coordinator(self, d: dict) -> None:
        job = d["job"]
        if not self.ops.component_wanted("coordinator"):
            self._note(d, "the coordinator is not run by this client: not restarted")
            return
        old = int(self.ops.heartbeat().get("pid") or 0)
        since = self.clock()
        self.ops.restart("coordinator")
        why = self._wait_coordinator(job["release"], since, old)
        if why:
            raise UpdateFailed(why)
        self._note(d, f"coordinator running {job['release']}")

    # resuming --------------------------------------------------------------------
    def _resuming(self, d: dict) -> None:
        rel = self._release(d)
        self._note(d, f"resumed {', '.join(rel)}" if rel else "nothing to resume")

    # restarting_supervisor -------------------------------------------------------
    def _restarting_supervisor(self, d: dict) -> None:
        if not self.ops.component_wanted("supervisor"):
            return
        for _ in range(60):
            if not self.ops.supervisor_busy():
                break
            self.sleep(self.poll)
        else:
            self._note(d, "the upgrade supervisor stayed busy: it picks up the new code at its "
                          "next restart")
            return
        try:
            self.ops.restart("supervisor")
            self._note(d, "upgrade supervisor restarted on the new code")
        except Exception as e:                                    # noqa: BLE001
            self._note(d, f"the upgrade supervisor did not restart ({e}); it keeps the old "
                          "code until its next restart")

    # restarting_client -----------------------------------------------------------
    def _restarting_client(self, d: dict) -> Optional[dict]:
        job, dep = d["job"], self.deploy()
        did = "went back to" if job.get("back") else "updated to"
        if job.get("back"):
            self._leave_out(d)
            job["end_text"] = f"{did} {job['tag']}"       # the older client says it
        if self.ops.frozen():
            job["end_text"] = (f"{did} {job['tag']}: the coordinator and the upgrade "
                               "supervisor run it from the release checkout's venv; this "
                               "installed client (the tray app) keeps its own version until you "
                               "install the new Foundry Client package")
            return None
        if not self._runs_here():
            job["end_text"] = (f"{did} {job['tag']}; the client runs from "
                               f"{self.ops.client_runs_from()}, not the deploy checkout, so it "
                               "was not restarted")
            return None
        self._note(d, "starting a fresh client on the new code", "verifying_client")
        try:
            self.ops.restart_client(dep, self.path())
        except Exception:
            job["phase"] = "restarting_client"
            raise
        return job

    def _verify_client(self, d: dict) -> Optional[dict]:
        """In the client that was started: the new one, or the old one again after the helper
        put the checkout back (selfrestart.HELPER) because the new one did not answer."""
        job = d["job"]
        if job.get("client_failed"):
            return self._rollback(d, job["client_failed"])
        answers = getattr(self.ops, "client_answers", None)
        end = self.clock() + selfrestart.WATCH_S * 2
        while answers and not answers():
            if self.clock() > end:                # the helper ends this client and puts it back
                break
            self.sleep(1.0)
        if self.current != job["release"]:
            job["end_text"] = (f"updated the coordinator to {job['tag']}; the client restarted "
                               f"but runs {self.current}")
            job["end_error"] = f"the client runs {self.current}, not {job['release']}"
        self._note(d, f"the client runs {self.current}", "resuming")
        return None

    # rollback --------------------------------------------------------------------
    def _rollback(self, d: dict, why: str) -> dict:
        job, dep = d["job"], self.deploy()
        steps = []
        what = "going back" if job.get("back") else "the update"
        if job.get("left_out"):
            d["auto_failed"] = [t for t in d.get("auto_failed") or [] if t not in job["left_out"]]
        runs = self.ops.component_wanted("coordinator")
        try:
            head = git(dep, "rev-parse", "HEAD").stdout.strip()
            if head not in (job["prior_sha"], job.get("sha")):
                raise UpdateFailed(f"the checkout is at {head[:9]}, neither the old "
                                   f"{job['prior_sha'][:9]} nor the release: left for you")
            if job.get("install_started") or head != job["prior_sha"]:
                put_back(dep, job["prior_sha"], job.get("sha") or "")
                steps.append(f"checkout back on {job.get('prior_release') or job['prior_sha'][:9]}")
            if job.get("deps") in ("installing", "installed"):
                venv = getattr(self.ops, "venv_python", None)
                py = venv() if venv else ""
                err = self.ops.pip_install(py, dep) if py else "no venv"
                steps.append("the old release's requirements installed again" if not err else
                             f"the old release's requirements could not be installed again "
                             f"({err[-200:]}): run pip install -e <release>[client] in the venv")
            state = expand(self.cfg["client"]["state_dir"])
            db = os.path.join(state, "coordinator.sqlite")
            before = job.get("schema_before")
            if job.get("backup") and before is not None and os.path.isfile(db):
                try:
                    after = schema_versions(db)
                except Exception:                                 # noqa: BLE001
                    after = None
                if after != before:
                    if runs:
                        self.ops.stop("coordinator")
                    src = sqlite3.connect(job["backup"])
                    dst = sqlite3.connect(db, timeout=30)
                    try:
                        src.backup(dst)
                    finally:
                        dst.close()
                        src.close()
                    steps.append("database restored (the new build had migrated it)")
            if runs:
                old = int(self.ops.heartbeat().get("pid") or 0)
                since = self.clock()
                if self.ops.component_wanted("coordinator"):
                    self.ops.restart("coordinator")
                else:
                    self.ops.start("coordinator")      # stopped for the database restore
                bad = self._wait_coordinator(job.get("prior_release") or "", since, old) \
                    if job.get("prior_release") else ""
                steps.append("coordinator restarted on the old code"
                             + (f" (but {bad})" if bad else ""))
        except Exception as e:                                    # noqa: BLE001
            self._release(d)
            return self._finish(d, "failed", f"{what} failed and putting the old build "
                                             "back failed too: check the deploy checkout",
                                f"{why}; rollback: {type(e).__name__}: {e}")
        self._release(d)
        return self._finish(d, "rolled_back", f"{what} failed; " + "; ".join(steps or
                                                                            ["nothing to undo"]),
                            why)
