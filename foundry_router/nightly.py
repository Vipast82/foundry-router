"""An encrypted backup of the router every night, in a folder or on a share (v0.181.434, docs/BACKUPS.md).

Off as delivered (config `backups`). It is the file backup.py makes, packed, so the setup wizard and the page
restore it like one made by hand. What lies on the target, one folder per router:

    router-<id>/.foundry-backups.json                     written by "Use this target"; without it nothing goes there
    router-<id>/router/foundry-router-<no>-<date>.fbak     the databases in the data folder, the settings, the keys,
                                                          the secret store, the certificate
    router-<id>/pc-<id>/coordinator-<no>-<date>.fbak       the coordinator's database of a PC (foundry_coordinator/keepsafe.py)

Each file has a new name, so nothing is ever replaced: it is written as .part, read back, renamed
(training_vault.Vault.put_file) and only then listed as good. Older ones go after a new good one, in the same run.
What a run that was cut off left behind is found at the next one: a .part is removed, a whole file under its
name is read and taken. The list is made from the folder each time, so a restored router knows what is there.

It runs in a thread of its own and holds no lock. `loop` is a task of its own too, which waits for no archive and
for no run, and `watch` tells the owner whenever the newest good copy is too old, whatever the reason is.
A backup needs the unlocked secret store: its password is there, in the group that no client key reads."""
from __future__ import annotations

import contextlib
import errno
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Callable, Optional

from . import backup as B
from . import training_archive as TA
from .git_servers import ROUTER_GROUP
from .training_vault import LEGACY as ARCHIVE_NOTE, MARKER as ARCHIVE_MARKER, Vault, VaultError, read_back, sha_file

log = logging.getLogger(__name__)

KIND = "backup"                         # of its alerts (class "storage")
PASSWORD, SHARE_PASSWORD = "BACKUP_PASSWORD", "BACKUP_SHARE_PASSWORD"
STATE, ROUTER_ID = "backups.state", "backups.router_id"
MARKER = ".foundry-backups.json"
NAME = re.compile(r"(foundry-router|coordinator)-(\d{6,9})-(\d{8})-(\d{6})\.fbak\Z")
GROUP = re.compile(r"(router|pc-[0-9a-f]{12})\Z")
BASE = re.compile(r"router-[0-9a-f]{12}\Z")
DAY, HOUR = 86400.0, 3600.0
SPARE = 1 << 30                         # what stays free on the router
TARGET_SPARE = 1 << 29                  # and on the target
STUCK_S = HOUR                          # a run that moved nothing for so long is given up
AGAIN_S = HOUR
NEWEST = 3                              # so many are never cleaned, whatever their dates say
PAPER_AGAIN = 182 * DAY
CHUNK = 1 << 22
_state_lock = threading.RLock()


class Waits(Exception):
    """Why there is no backup now: a code and a sentence for the page."""

    def __init__(self, code: str, text: str):
        super().__init__(text)
        self.code = code


class GivenUp(Exception):
    """This run hung for so long that another one took its place."""


# -- what is remembered ------------------------------------------------------------------

def state(svc) -> dict:
    try:
        d = json.loads(svc.db.kv_get(STATE) or "{}")
        return d if isinstance(d, dict) else {}
    except ValueError:
        return {}


def change(svc, fn: Callable[[dict], object]):
    with _state_lock:
        s = state(svc)
        out = fn(s)
        svc.db.kv_set(STATE, json.dumps(s))
        return out


def router_id(svc) -> str:
    with _state_lock:
        rid = svc.db.kv_get(ROUTER_ID) or ""
        if not re.fullmatch(r"[0-9a-f]{12}", rid):
            rid = uuid.uuid4().hex[:12]
            svc.db.kv_set(ROUTER_ID, rid)
        return rid


def base(svc) -> str:
    return "router-" + router_id(svc)


def conf(svc):
    return svc.config_store.config.backups


def work_dir(svc) -> Path:
    """Inside <data>/backups, which no backup holds."""
    d = B._paths(svc)[0] / "backups" / "nightly"
    d.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(d, 0o700)
    return d


def hold(db, restored: dict) -> None:
    """The router was restored: until the owner says so it writes nothing to the target and cleans nothing
    there, for the router it was copied from may still do both."""
    if not db.kv_get(STATE):
        return
    with _state_lock:
        s = json.loads(db.kv_get(STATE) or "{}")
        s["held"] = {"at": time.time(), "created": restored.get("created"), "host": restored.get("host")}
        db.kv_set(STATE, json.dumps(s))


# -- the passwords ------------------------------------------------------------------------

def has_secret(svc, name: str) -> bool:
    try:
        return bool(svc.secret_store.meta(ROUTER_GROUP, name)["set"])
    except Exception:                                            # noqa: BLE001
        return False


def secrets_now(svc) -> dict:
    """{name: value} of this router's backup passwords, older ones too. Waits while the store is locked."""
    from .secret_store import SecretStoreError
    try:
        return {x["name"]: x["value"] for x in svc.secret_store.bundle([ROUTER_GROUP])
                if x["name"].startswith((PASSWORD, SHARE_PASSWORD))}
    except SecretStoreError as e:
        raise Waits("locked", "the secret store is locked (it is after each start of the router): "
                              "unlock it on Access → Secrets") from e


def openers(known: dict) -> list:
    """The passwords to try, the one of now first."""
    return [known[n] for n in sorted(known, key=lambda n: (n != PASSWORD, n)) if not n.startswith(SHARE_PASSWORD)]


def set_password(svc, password: str, actor: str, now: Optional[float] = None) -> dict:
    """A new backup password. The one before stays in the store under the day it was replaced, for the files
    that were made with it."""
    now = now or time.time()
    st = svc.secret_store
    was = secrets_now(svc).get(PASSWORD)
    if was == password:
        return {"same": True}
    if was:
        name, n = f"{PASSWORD}_{time.strftime('%Y%m%d', time.localtime(now))}", 1
        while has_secret(svc, name + (f"_{n}" if n > 1 else "")):
            n += 1
        st.define(ROUTER_GROUP, name + (f"_{n}" if n > 1 else ""), "", "An earlier password of the nightly backups")
        st.set_value(ROUTER_GROUP, name + (f"_{n}" if n > 1 else ""), was, actor)
    st.define(ROUTER_GROUP, PASSWORD, "", "Opens the nightly backups (Logs → Data)")
    st.set_value(ROUTER_GROUP, PASSWORD, password, actor)
    change(svc, lambda s: s.update(paper={"set": now, "ok": 0}))
    _box(svc)["again"] = 0.0
    return {"same": False}


# -- the target ------------------------------------------------------------------------------

def _gone(e: BaseException) -> bool:
    return isinstance(e, FileNotFoundError) or getattr(e, "errno", None) == errno.ENOENT


class _Moves:
    """Said to the run with each piece, so that one that hangs is found and one that was given up stops."""

    def __init__(self, f, run):
        self.f, self.run = f, run

    def read(self, n: int = -1):
        b = self.f.read(n)
        self.run.moved(len(b))
        return b

    def __getattr__(self, k):
        return getattr(self.f, k)

    def __enter__(self):
        self.f.__enter__()
        return self

    def __exit__(self, *a):
        return self.f.__exit__(*a)


class _Sure:
    """The archive's destinations, where "it is not there" and "it could not be asked" are two answers:
    a clean-up and a second try both rest on the first one."""
    run = None

    def _list(self, rel: str) -> list:
        raise NotImplementedError

    def _stat(self, rel: str):
        raise NotImplementedError

    def _drop(self, rel: str) -> None:
        raise NotImplementedError

    def names(self, rel: str = "") -> list:
        try:
            return sorted(self._list(rel))
        except OSError as e:
            if _gone(e):
                return []
            raise

    def size(self, rel: str) -> Optional[int]:
        try:
            return int(self._stat(rel).st_size)
        except OSError as e:
            if _gone(e):
                return None
            raise

    def exists(self, rel: str) -> bool:
        return self.size(rel) is not None

    def drop(self, rel: str) -> None:
        """Remove it, and see that it is gone."""
        try:
            self._drop(rel)
        except OSError as e:
            if not _gone(e):
                raise
        folder, _, name = rel.rpartition("/")
        if name in self.names(folder):
            raise OSError(f"{name} is still there after it was removed")

    def open_read(self, rel: str):
        f = super().open_read(rel)
        return _Moves(f, self.run) if self.run else f


class Folder(_Sure, TA.Folder):
    def _list(self, rel):
        return os.listdir(self.root / rel)

    def _stat(self, rel):
        return os.stat(self.root / rel)

    def _drop(self, rel):
        os.unlink(self.root / rel)

    def write_file(self, local: Path, rel: str) -> int:
        t = self.root / rel
        t.parent.mkdir(parents=True, exist_ok=True)
        with open(local, "rb") as a, open(t, "xb") as b:
            _pour(a, b, self.run)
            b.flush()
            os.fsync(b.fileno())
        return t.stat().st_size


class _OwnSessions:
    """smbclient with a connection table of its own. The library's one table is the whole process's, and
    asks by server only: without this the archive's sign-in and this one would stand in for each other when
    both are on one server."""

    def __init__(self, lib=None):
        self.lib, self.cache = lib, {}

    def __getattr__(self, name):
        if self.lib is None:
            import smbclient
            self.lib = smbclient
        fn = getattr(self.lib, name)
        return lambda *a, **k: fn(*a, connection_cache=self.cache, **k)

    def close(self) -> None:
        if self.lib is not None and self.cache:
            with contextlib.suppress(Exception):
                self.lib.reset_connection_cache(fail_on_error=False, connection_cache=self.cache)
        self.cache = {}


class Smb(_Sure, TA.Smb):
    def _list(self, rel):
        return self._client().listdir(self._p(rel))

    def _stat(self, rel):
        return self._client().stat(self._p(rel))

    def _drop(self, rel):
        self._client().remove(self._p(rel))

    def write_file(self, local: Path, rel: str) -> int:
        c, target = self._client(), self._p(rel)
        c.makedirs(target.rsplit("\\", 1)[0], exist_ok=True)
        with open(local, "rb") as a, c.open_file(target, mode="wb") as b:
            return _pour(a, b, self.run)


def _pour(a, b, run) -> int:
    n = 0
    while piece := a.read(CHUNK):
        b.write(piece)
        n += len(piece)
        if run:
            run.moved(len(piece))
    return n


SMB_LIB = None                          # a stand-in for smbclient, set by the tests


def destination(svc, run=None, known: Optional[dict] = None):
    """The target that is set, never looked at yet. Raises Waits."""
    c = conf(svc)
    if c.target_type == "folder":
        if not c.target_dir:
            raise Waits("no_target", "no target folder is set")
        d = Folder(c.target_dir)
        data = B._paths(svc)[0].resolve()
        if data == d.root.resolve() or data in d.root.resolve().parents:
            raise Waits("no_target", "the target lies in the router's own data folder: a backup belongs on another disk")
    else:
        if not c.smb_server or not c.smb_share:
            raise Waits("no_target", "the share's server and name are not set")
        pw = ""
        if has_secret(svc, SHARE_PASSWORD):
            # it goes to the server it was typed for and to no other, whoever changed the address
            if state(svc).get("share_for") != c.smb_server:
                raise Waits("no_share_password", "the server was changed: type the share's password again")
            pw = (known or secrets_now(svc)).get(SHARE_PASSWORD, "")
        d = Smb(c.smb_server, c.smb_share, c.smb_path, c.smb_user, pw, client=_OwnSessions(SMB_LIB))
    d.run = run
    return d


def close(dest) -> None:
    c = getattr(dest, "_c", None)
    if isinstance(c, _OwnSessions):
        c.close()


def _arrive(dest) -> None:
    """It answers, and it is no place where the archive lies (looked at before `check`, which makes the folder)."""
    _not_the_archive(dest, False)
    why = dest.check()
    if why:
        raise Waits("away", f"the target cannot be reached: {why}")
    _not_the_archive(dest, True)


def _not_the_archive(dest, sure: bool) -> None:
    """Nothing is ever removed in the training archive, and here old files are."""
    places = []
    if isinstance(dest, Folder):
        places = [Folder(str(p)) for p in (dest.root, *dest.root.parents)]
    else:
        parts = [p for p in dest.sub.split("\\") if p]
        for n in range(len(parts), -1, -1):
            d = Smb(dest.server, dest.share, "\\".join(parts[:n]), dest.user, dest.password, client=dest._c)
            d._ready = dest._ready
            places.append(d)
    for p in places:
        for name in (ARCHIVE_MARKER, ARCHIVE_NOTE):
            try:
                there = p.exists(name)
            except OSError:
                if sure and p is places[0]:
                    raise
                there = False                    # a folder above that this user may not read
            if there:
                raise Waits("archive", f"{p.describe()} holds the training archive, where nothing may be removed: "
                                       "name a folder outside it")


def _marker(dest, folder: str) -> Optional[dict]:
    if dest.size(f"{folder}/{MARKER}") is None:
        return None
    with dest.open_read(f"{folder}/{MARKER}") as f:
        try:
            d = json.loads(f.read().decode("utf-8"))
            return d if isinstance(d, dict) else {}
        except ValueError:
            return {}


def reach(svc, dest) -> None:
    """The target answers and is the one the owner said yes to. Raises Waits."""
    _arrive(dest)
    if (_marker(dest, base(svc)) or {}).get("id") != router_id(svc):
        raise Waits("not_used", f"{dest.describe()} is not set up for this router: is the disk or share really there? "
                                "Then press Use this target")


@contextlib.contextmanager
def _small(text: str):
    with tempfile.TemporaryDirectory(prefix="fbak-") as d:
        p = Path(d) / "small"
        p.write_text(text, encoding="utf-8")
        yield p


def use_target(svc, beside: bool = False, now: Optional[float] = None) -> dict:
    """The owner's yes to the target: a folder of this router with its marker."""
    import socket
    now = now or time.time()
    dest = destination(svc)
    try:
        _arrive(dest)
        rid = router_id(svc)
        if (_marker(dest, base(svc)) or {}).get("id") != rid:
            others = [n for n in dest.names() if BASE.match(n) and n != base(svc)]
            if others and not beside:
                known = [_marker(dest, n) or {} for n in others[:5]]
                raise Waits("other_router", "backups of another router are there already (" + ", ".join(
                    f"{m.get('host') or '?'}, since {m.get('created') or '?'}" for m in known) + "). This router gets a "
                    "folder of its own beside them and never touches theirs. To bring that router back, restore one of its files")
            text = (json.dumps({"id": rid, "host": socket.gethostname(), "by": "foundry-router", "created":
                                         time.strftime("%Y-%m-%d", time.localtime(now)), "note": "Nightly backups of a Foundry "
                                         "router, encrypted. Older ones are removed by it."}, indent=1) + "\n")
            part = f"{base(svc)}/{MARKER}.{uuid.uuid4().hex[:8]}.part"
            with _small(text) as local:
                dest.write_file(local, part)
            if dest.exists(f"{base(svc)}/{MARKER}"):              # a damaged one, under our own id
                dest.drop(f"{base(svc)}/{MARKER}")
            dest.rename_new(part, f"{base(svc)}/{MARKER}")
            reach(svc, dest)
        _box(svc)["again"] = 0.0
        return {"where": dest.describe(), "folder": base(svc), "free": dest.room()[0]}
    finally:
        close(dest)


def try_target(svc) -> dict:
    """Write a small file there, read it back, remove it."""
    dest = destination(svc)
    rel = f"foundry-backup-test-{uuid.uuid4().hex[:8]}.txt"
    try:
        _arrive(dest)
        with _small("Foundry backup write test\n") as local:
            try:
                dest.write_file(local, rel)
                if read_back(dest, rel)[:2] != sha_file(local):
                    raise Waits("away", "the test file did not read back as it was written")
            finally:
                dest.drop(rel)
        return {"where": dest.describe(), "free": dest.room()[0]}
    finally:
        close(dest)


# -- when -----------------------------------------------------------------------------------

def planned(hour: int, now: float) -> float:
    """The last time the clock said `hour`, at or before `now`."""
    t = time.localtime(now)
    at = time.mktime((t.tm_year, t.tm_mon, t.tm_mday, hour, 0, 0, 0, 0, -1))
    return at if at <= now else time.mktime((t.tm_year, t.tm_mon, t.tm_mday - 1, hour, 0, 0, 0, 0, -1))


def newest(s: dict, group: str, now: float, opened: bool = False) -> Optional[dict]:
    """The newest file of a group that was read back. One from the future (the clock was wrong) is none. `opened`: and
    that the check did not find to be no good since."""
    rows = [r for r in (s.get("files") or {}).values() if r["group"] == group and r.get("ok") and r["created"] <= now + HOUR
            and not (opened and r.get("no_good"))]
    return max(rows, key=lambda r: r["created"], default=None)


def due(svc, group: str = "router", now: Optional[float] = None, s: Optional[dict] = None) -> bool:
    now = now or time.time()
    good = newest(s if s is not None else state(svc), group, now)
    return not good or good["created"] < planned(conf(svc).at_hour, now)


def blocked(svc) -> Optional[Waits]:
    """What keeps it from even trying, seen without a look at the target."""
    c = conf(svc)
    if not c.enabled:
        return Waits("off", "the nightly backup is off")
    if state(svc).get("held"):
        return Waits("held", "this router was restored from a backup: say whether it goes on with the backups here")
    try:
        if not has_secret(svc, PASSWORD):
            return Waits("no_password", "no backup password is set")
        close(destination(svc, known=secrets_now(svc)))
    except Waits as e:
        return e
    return None


# -- a run ------------------------------------------------------------------------------------

class Run:
    def __init__(self, job: str):
        self.job, self.started = job, time.time()
        self.phase, self.bytes, self.of = "starting", 0, 0
        self.last = time.monotonic()
        self.dead = False
        self.making: Optional[Path] = None
        self.known: dict = {}

    def moved(self, n: int = 0) -> None:
        if self.dead:
            raise GivenUp()
        self.last = time.monotonic()
        self.bytes += n

    def step(self, phase: str, of: int = 0) -> None:
        self.moved()
        self.phase, self.bytes, self.of = phase, 0, of

    def view(self) -> dict:
        return {"job": self.job, "phase": self.phase, "started": self.started, "bytes": self.bytes, "of": self.of}


def _box(svc) -> dict:
    return svc.__dict__.setdefault("_nightly", {"run": None, "again": 0.0, "lock": threading.Lock()})


def running(svc) -> Optional[dict]:
    r = _box(svc)["run"]
    return r.view() if r else None


def text_of(svc, e: BaseException, known: Optional[dict] = None) -> str:
    """What an error says, without any password in it."""
    from .configops import scrub, secret_values
    t = str(e) if isinstance(e, (Waits, B.BackupError)) else f"{type(e).__name__}: {e}"
    return scrub(t, {*secret_values(svc), *(v for v in (known or {}).values() if v)})[:400]


def start(svc, job: str, wait: bool = False, **kw) -> dict:
    """Begin a run in a thread of its own; one at a time."""
    box = _box(svc)
    with box["lock"]:
        r = box["run"]
        if r and time.monotonic() - r.last < STUCK_S:
            return {"ok": False, "busy": True, "run": r.view()}
        if r:
            r.dead = True
            B._making.discard(r.making)
            log.warning("the backup run that began %.0f minutes ago hangs and was given up", (time.time() - r.started) / 60)
        run = box["run"] = Run(job)
    t = threading.Thread(target=_go, args=(svc, run), kwargs=kw, name="foundry-nightly-backup", daemon=True)
    t.start()
    if wait:
        t.join()
    return {"ok": True, "run": run.view()}


def _go(svc, run: Run, **kw) -> None:
    out = {"job": run.job, "at": time.time(), "ok": False, "text": ""}
    try:
        try:
            run.known = secrets_now(svc)
        except Waits:
            if run.job != "fetch":                   # (a folder needs no password, and a new router has no store yet)
                raise
        out["text"] = {"night": _night, "check": _only_check, "fetch": _fetch}[run.job](svc, run, **kw) or ""
        out["ok"] = True
    except GivenUp:
        return
    except BaseException as e:                                   # noqa: BLE001
        if run.dead:
            return
        out.update(text=text_of(svc, e, run.known), code=getattr(e, "code", "failed"))
        if not isinstance(e, (Waits, B.BackupError, OSError, VaultError)):
            log.error("the nightly backup failed: %s", out["text"])
    finally:
        B._making.discard(run.making)
        box = _box(svc)
        if box["run"] is run:
            if run.job == "night":
                # (one that waits here for room or for the target is not tried every minute)
                box["again"] = 0.0 if out["ok"] and not state(svc).get("ready") else time.time() + AGAIN_S
            try:
                change(svc, lambda s: s.update({"last" if run.job == "night" else "last_" + run.job: out}))
                svc.db.log_event("info" if out["ok"] else "warning", "backup",
                                 ("nightly backup: " if run.job == "night" else f"backup, {run.job}: ") + (out["text"] or "done"))
            except Exception:                                    # noqa: BLE001
                log.exception("what the backup run did could not be noted")
            with box["lock"]:
                if box["run"] is run:
                    box["run"] = None


def _night(svc, run: Run, force: bool = False) -> str:
    """The router's own first: nothing of a PC stands before it. All that has to do with the PCs is in _pcs and _by_itself,
    which let nothing out: an error there is said at the end. Then the check, then the clean-up."""
    dest = destination(svc, run, run.known)
    said, failed = [], []
    try:
        reach(svc, dest)
        run.step("reading the target's folder")
        take_in(svc, dest, run)
        _adopt(svc)
        item, own, fresh = (state(svc).get("ready") or {}).get("router"), None, False
        if item:
            fresh = _send(svc, run, dest, "router", item)
        if force or due(svc):
            try:
                item = _make(svc, run)
            except GivenUp:
                raise
            except Exception as e:                               # noqa: BLE001 (no room here, say: what the PCs sent goes all the same)
                own = e
            else:
                fresh = _send(svc, run, dest, "router", item)
        said += _about(svc, "router") if fresh else []
        sent = _by_itself(svc, run, failed, "the PCs' databases", lambda: _pcs(svc, run, dest, said, failed)) or []
        # the check comes before the clean-up, which removes nothing of a group whose newest file is no good
        bad = None
        if _check_due(svc):
            try:
                said.append(_check(svc, run, dest))
            except GivenUp:
                raise
            except B.BackupError as e:
                bad = e
            except Exception as e:                               # noqa: BLE001
                failed.append("the check did not finish: " + text_of(svc, e, run.known))
        if fresh:
            said += _clean(svc, run, dest, "router")
        for group in sent:
            said += _by_itself(svc, run, failed, f"cleaning up older files of {_who(svc, group)}", lambda: _clean(svc, run, dest, group)) or []
        if own or bad:
            raise own or bad
        if failed:
            raise Waits("pc_failed", ", ".join(said + failed))
        return ", ".join(said) or "nothing was due"
    finally:
        close(dest)


def _by_itself(svc, run: Run, failed: list, what: str, fn: Callable):
    """One step of a PC's part. Whatever goes wrong in it is said, noted in `failed` and ends this step alone."""
    try:
        return fn()
    except GivenUp:
        raise
    except Exception as e:                                       # noqa: BLE001
        try:
            why = text_of(svc, e, run.known)
        except Exception:                                        # noqa: BLE001
            why = type(e).__name__
        failed.append(f"{what}: {why}")
        with contextlib.suppress(Exception):
            svc.db.log_event("warning", "backup", failed[-1])
        return None


def _pcs(svc, run: Run, dest, said: list, failed: list) -> list:
    """What the PCs sent: each by itself. The groups of which there is a new file on the target."""
    fresh = []
    _take_in_pcs(svc, run, dest, failed)
    ready = state(svc).get("ready") or {}
    for group in sorted(set(ready) - {"router"}):
        def one():
            why = "" if ready[group].get("opened") else _look_inside(svc, run, group, ready[group])
            if why:
                said.append(why)
            elif _send(svc, run, dest, group, ready[group]):
                fresh.append(group)
                said.extend(_about(svc, group))
        _by_itself(svc, run, failed, f"what {_who(svc, group)} sent could not be stored", one)
    return fresh


def _take_in_pcs(svc, run: Run, dest, failed: list) -> None:
    def folders():
        return sorted({g for g in dest.names(base(svc)) if GROUP.match(g)} | {r["group"] for r in (state(svc).get("files") or {}).values()})
    groups, left = _by_itself(svc, run, failed, "the PCs' folders on the target", folders), []
    for group in groups or []:
        if group != "router":
            n = len(failed)
            _by_itself(svc, run, failed, f"the folder of {_who(svc, group)} on the target", lambda: take_in(svc, dest, run, group))
            left += [group] if len(failed) > n else []
    if groups is not None:                           # after a restore a PC waits until its folder was read (want)
        _by_itself(svc, run, failed, "noting which folders were read", lambda: change(
            svc, lambda s: s.update(unread=left) if s.get("unread") and left else s.pop("unread", None)))


def _who(svc, group: str) -> str:
    with contextlib.suppress(Exception):
        return pc_name(svc, group)
    return group


def _about(svc, group: str) -> list:
    """What is said of a new file."""
    r, x = newest(state(svc), group, time.time()), hurt(state(svc), group)
    if x:
        svc.db.log_event("warning", "backup", f"{x['name']} was made from a damaged database: {x['why']}")
    return [f"{r['name']} ({r['bytes'] / 1e6:.0f} MB)" if r else group] + (
        [f"the database it was made from is damaged: {x['why']}"] if x else [])


def _clean(svc, run: Run, dest, group: str) -> list:
    n = _keep(svc, run, dest, group)
    return [f"{n} older removed"] if n else []


def _look_inside(svc, run: Run, group: str, item: dict) -> str:
    """What a PC sent is opened here before it goes anywhere: "" when it is a coordinator's database that passes the
    check. One that is not, for whatever reason, is set apart, named, and counts for nothing. What is left to say otherwise."""
    d, name = work_dir(svc) / "check", item["local"].rpartition("--")[2]
    if not (work_dir(svc) / item["local"]).is_file():     # (the note came back with a restore, the file did not)
        change(svc, lambda s: s.get("ready", {}).pop(group, None))
        return f"{name} of {pc_name(svc, group)} is not here any more: the PC is asked for a new one"
    shutil.rmtree(d, ignore_errors=True)
    run.step("opening " + name)
    try:
        room_or_wait(d.parent, int(item["unpacked"]), "opening what a PC sent", svc)
        d.mkdir(mode=0o700)
        _opens(work_dir(svc) / item["local"], d / "out", group, openers(run.known), bool(item.get("damaged")))
    except Waits as e:
        return f"{name} waits: {e}"
    except GivenUp:
        raise
    except Exception as e:                                       # noqa: BLE001 (made by another machine: it may hold anything)
        why = text_of(svc, e, run.known)
        if isinstance(e, OSError) and e.errno == errno.ENOSPC:
            return f"{name} waits: {why}"
        kept_as = "doubt-" + item["local"][6:]
        os.replace(work_dir(svc) / item["local"], work_dir(svc) / kept_as)

        def apart(s):
            s.get("ready", {}).pop(group, None)
            was = s.setdefault("doubt", {}).get(group)
            s["doubt"][group] = {"local": kept_as, "name": name, "why": why, "created": item["created"], "bytes": item["bytes"]}
            return was
        was = change(svc, apart)
        if was:                                       # one of each PC, or they would fill the disk
            with contextlib.suppress(OSError):
                (work_dir(svc) / was["local"]).unlink(missing_ok=True)
        svc.db.log_event("warning", "backup", f"{name} of {pc_name(svc, group)} is no good and was not stored: {why}")
        return f"{name} of {pc_name(svc, group)} is no good: {why}"
    finally:
        shutil.rmtree(d, ignore_errors=True)
    change(svc, lambda s: s["ready"][group].update(opened=True) if group in s.get("ready", {}) else None)
    return ""


def take_in(svc, dest, run, group: str = "router") -> None:
    """The list of a group's files as its folder has it, whoever wrote them: a file that is not known yet is opened at
    both ends. Pieces a cut-off run left are removed. One that can not be read stays as it is known, or is listed with
    the reason, and is no hindrance: only when the folder can not be read either is it the target that is away."""
    folder, found = f"{base(svc)}/{group}", {}
    had = {k: r for k, r in (state(svc).get("files") or {}).items() if r["group"] == group}
    for name in dest.names(folder):
        rel, m = f"{folder}/{name}", NAME.match(name)
        if name.endswith(".part"):
            with contextlib.suppress(OSError):            # a run that hangs may hold it open still: the next time
                dest.drop(rel)
            continue
        if not m:
            continue
        size = None
        try:
            size = dest.size(rel)
            if rel in had and had[rel].get("ok") and had[rel]["bytes"] == size:
                found[rel] = had[rel]
                continue
            run.moved()
            found[rel] = _look_at(dest, rel, group, int(m.group(2)), size or 0, run.known)
        except GivenUp:
            raise
        except Exception as e:                                   # noqa: BLE001
            dest.names(folder)
            found[rel] = had[rel] if rel in had and size is None else {
                "group": group, "name": name, "seq": int(m.group(2)), "bytes": size or 0, "created": 0.0, "unpacked": 0, "ok": False,
                "why": "it can not be read: " + text_of(svc, e, run.known), "found": True}

    def put(s):
        # (only this run writes the list)
        now = s.setdefault("files", {})
        for k in [k for k, r in now.items() if r["group"] == group]:
            del now[k]
        now.update(found)
        s["seq"] = max([int(s.get("seq") or 0), *(r["seq"] for r in found.values())])
        _stays(s, group)
    change(svc, put)


def _stays(s: dict, group: str) -> None:
    """Once after a restore: the newest sound file from before it stays for good, and the one this router was restored
    from. What the check had found since that backup was made is not known any more, and a clean-up by numbers alone
    could take the last one that has everything."""
    r = s.get("restored") or {}
    if not r or group in r["read"]:
        return
    r["read"].append(group)
    mine = [x for x in s["files"].values() if x["group"] == group and x.get("ok") and x["created"] <= r["at"]]
    sound = [x for x in mine if not x.get("damaged") and not x.get("no_good")]
    for x in [*sorted(sound, key=lambda x: x["seq"])[-1:], *(x for x in mine if group == "router" and r["made"] and x["created"] == r["made"])]:
        x["stays"] = True


def _created(header: dict) -> float:
    import calendar
    try:
        return float(calendar.timegm(time.strptime(str(header.get("created")), "%Y-%m-%dT%H:%M:%SZ")))
    except (ValueError, OverflowError):
        return 0.0


def _look_at(dest, rel: str, group: str, seq: int, size: int, known: dict) -> dict:
    """A row for a file this router has no note of."""
    row = {"group": group, "name": rel.rpartition("/")[2], "seq": seq, "bytes": size, "created": 0.0, "unpacked": 0,
           "ok": False, "why": "", "found": True}
    try:
        with dest.open_read(rel) as f:
            header, _ = B.read_header(f)
        row.update(created=_created(header), unpacked=int(header.get("unpacked") or 0), password=header.get("password_of") or "",
                   version=header.get("router_version"), used=int(header.get("used") or 0), damaged=str(header.get("damaged") or ""))
        for pw in openers(known):
            try:
                with dest.open_read(rel) as f:
                    B.probe(f, size, pw)
                row["ok"] = True
                break
            except B.BackupError as e:
                if e.code != "wrong_passphrase":
                    raise
        if not row["ok"]:
            row["why"] = "made with another password" + (f", of {row['password']}" if row["password"] else "")
    except B.BackupError as e:
        row["why"] = str(e)
    except (ValueError, TypeError, KeyError, AttributeError):    # a head that is none
        row.update(ok=False, why="the backup header is damaged")
    return row


def _adopt(svc) -> None:
    """The router's own folder: what was not finished goes, a finished file that was never sent stays. Each file by itself."""
    s = state(svc)
    ready = s.get("ready") or {}
    held = {r.get("local") for r in (*ready.values(), *(s.get("doubt") or {}).values())}
    for p in list(work_dir(svc).iterdir()):
        try:
            if p.name not in held and not _finished(svc, p, ready) and p not in B._making:       # (a PC's file that is coming in right now)
                shutil.rmtree(p, ignore_errors=True) if p.is_dir() else p.unlink(missing_ok=True)
        except Exception as e:                                   # noqa: BLE001 (it lies there until the next night)
            log.warning("%s in the router's backup folder could not be looked at: %s", p.name, type(e).__name__)


def _finished(svc, p: Path, ready: dict) -> bool:
    """A file that was never sent and of which there is no note: it is noted. False for anything else, and for one
    whose head is none."""
    group, _, name = p.name[6:].partition("--")
    if not p.name.startswith("ready-") or not p.name.endswith(".fbak") or not GROUP.match(group) or not NAME.match(name) or group in ready:
        return False
    try:
        with open(p, "rb") as f:
            header, _ = B.read_header(f)
        item = _item(svc, p, group, name, header)
    except (B.BackupError, ValueError, TypeError, KeyError, AttributeError):
        return False
    change(svc, lambda s: s.setdefault("ready", {}).__setitem__(group, item))
    return True


def _item(svc, p: Path, group: str, name: str, header: dict) -> dict:
    return {"local": p.name, "rel": f"{base(svc)}/{group}/{name}", "bytes": p.stat().st_size, "created": _created(header),
            "unpacked": sum(x["size"] for x in header.get("files") or []) or int(header.get("unpacked") or 0),
            "used": int(header.get("used") or 0), "damaged": str(header.get("damaged") or ""), "password": header.get("password_of") or ""}


def next_name(svc, kind: str, now: float) -> tuple:
    def up(s):
        s["seq"] = int(s.get("seq") or 0) + 1
        return s["seq"]
    seq = change(svc, up)
    return f"{kind}-{seq:06d}-{time.strftime('%Y%m%d-%H%M%S', time.localtime(now))}.fbak", seq


def header_of(svc, kind: str, unpacked: int, used: int = 0, damaged: str = "") -> dict:
    """What stands readable at the head of a file, for whoever finds it without this router. `unpacked` is what comes
    out of it. `used` is that without empty pages, also when a database had to be copied whole: what one night is
    compared with the next by."""
    paper = state(svc).get("paper") or {}
    day = time.strftime("%Y-%m-%d", time.localtime(paper["set"])) if paper.get("set") else ""
    return {"kind": kind, "router_id": router_id(svc), "unpacked": int(unpacked), "used": int(used or unpacked), "password_of": day,
            **({"damaged": damaged} if damaged else {})}


def room_or_wait(where: Path, n: int, what: str, svc=None) -> None:
    free = shutil.disk_usage(where).free
    if free < n + SPARE:
        raise Waits("no_room", room_text(n, free, what, svc))


def _gb(n: float) -> str:
    return f"{n / 1e9:.1f} GB" if n >= 1e8 else f"{n / 1e6:.0f} MB"


def room_text(n: int, free: int, what: str, svc=None) -> str:
    """What is needed, what there is, and where empty pages can be given back to the disk."""
    text = "the router's disk is too full for a backup: " + (
        f"{what} needs {_gb(n)} and 1 GB must stay free, {_gb(free)} is free" if n else
        f"it filled up while {what} was copied. 1 GB must stay free, {_gb(free)} is free")
    return text + (_shrink_first(svc, n + SPARE - free) if svc is not None else "")


def _shrink_first(svc, missing: int) -> str:
    """The sentence about the database with the most empty pages, when giving them back helps."""
    from . import storage
    from .update_copy import databases
    here = {p.resolve() for p in databases(B._paths(svc)[0])}
    found = [(int(i.get("reclaimable") or 0), t["label"], i) for t in storage.targets(svc)
             if Path(t["path"]).resolve() in here for i in [storage.inspect(t["path"])]]
    empty, label, info = max(found, key=lambda x: x[0], default=(0, "", {}))
    if empty < min(missing, 1 << 28):
        return ""
    steps = info.get("auto_vacuum") == "incremental"
    return (f". {label} has {_gb(empty)} of empty pages in its file: shrink the database first, on Logs → Storage, "
            "The router's databases, " + ("Give back" if steps else
                                          f"Rewrite once (it needs {_gb(storage.full_needs(info))} free while it runs)"))


def worst(data: Path, config: Path) -> tuple:
    """(bytes on the router's disk at the worst moment, bytes of what the backup holds). The worst moment is the copy
    of the largest database beside a packed file that did not get smaller by packing. Empty pages are not copied
    (backup.copy_live); should one database have to be copied whole after all, room for that is asked then."""
    from .update_copy import compact_size, databases
    dbs = [min(B._on_disk(p), compact_size(p)) for p in databases(data)]
    rest = [config / n for n in B.CONFIG_FILES] + sorted((data / "tls").glob("*"))
    held = sum(dbs) + sum(p.stat().st_size for p in rest if p.is_file())
    return max(dbs, default=0) + held + held // 50, held


def _make(svc, run: Run) -> dict:
    from . import storage
    if storage.running():
        raise Waits("busy", "the databases are being shrunk just now")
    data, config = B._paths(svc)
    d = work_dir(svc)
    run.step("making the backup")
    need, held = worst(data, config)
    room_or_wait(d, need, "it", svc)
    now = time.time()
    name, _ = next_name(svc, "foundry-router", now)
    tmp = d / (name + ".tmp")
    run.making = tmp
    B._making.add(tmp)

    def room(n: int, what: str) -> None:
        run.moved()
        room_or_wait(d, n, what, svc)
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        with os.fdopen(fd, "wb") as out:
            m = B.create(out, run.known.get(PASSWORD) or "", data, config, note="nightly", main_db=Path(svc.db.path).name,
                         packed=True, work=d, extra=header_of(svc, "router", held), room=room)
            out.flush()
            os.fsync(out.fileno())
        run.moved()
        local = d / f"ready-router--{name}"
        os.replace(tmp, local)
        item = _item(svc, local, "router", name, m)
        old = change(svc, lambda s: (s.setdefault("ready", {}).get("router"), s["ready"].__setitem__("router", item))[0])
        if old:                                       # (it was not sent, and here is a newer one)
            change(svc, lambda s: s.setdefault("unsent", []).append(old["local"]))
        return item
    except sqlite3.Error as e:
        raise OSError(f"a database could not be copied: {type(e).__name__}: {e}") from e
    finally:
        B._making.discard(tmp)
        tmp.unlink(missing_ok=True)


def _send(svc, run: Run, dest, group: str, item: dict) -> bool:
    """Onto the target, read back, listed. What an earlier try left under this very name is read first."""
    local, rel = work_dir(svc) / item["local"], item["rel"]
    if not rel.startswith(base(svc) + "/") or not local.is_file():
        change(svc, lambda s: s.get("ready", {}).pop(group, None))
        return False
    run.step("sending " + rel.rpartition("/")[2], item["bytes"] * 2)
    sha, n = sha_file(local)
    there = dest.size(rel)
    if there is not None and read_back(dest, rel)[:2] != (sha, n):
        dest.drop(rel)                                # cut off: the name is this router's own, and new each time
        there = None
    if there is None:
        free = dest.room()[0]
        if free is not None and free < n + TARGET_SPARE:
            raise Waits("target_full", f"the target is full: the backup has {n / 1e9:.1f} GB and {free / 1e9:.1f} GB is free there. "
                                       "Nothing older was removed for it" + _open_question(svc))
        Vault(dest, svc.db, work_dir(svc), router_id(svc)).put_file(local, rel)
        if isinstance(dest, Folder) and read_back(dest, rel)[:2] != (sha, n):
            dest.drop(rel)                            # (a mounted share: the last step was a copy of its own)
            raise OSError("the file did not read back as it was written")
    m = NAME.match(rel.rpartition("/")[2])
    row = {"group": group, "name": m.group(0), "seq": int(m.group(2)), "bytes": n, "sha256": sha, "ok": True, "why": "",
           **{k: item[k] for k in ("created", "unpacked", "password")}, **{k: item[k] for k in ("used", "damaged") if item.get(k)}}

    def put(s):
        s.setdefault("files", {})[rel] = row
        s.get("ready", {}).pop(group, None)
        doubt = s.get("doubt", {}).pop(group, None)   # (a good one came after it)
        return [item["local"], *([doubt["local"]] if doubt else []), *(s.pop("unsent", []) if group == "router" else [])]
    for name in change(svc, put):
        with contextlib.suppress(OSError):            # (Windows, held open by a run that hangs: the next one sees to it)
            (work_dir(svc) / name).unlink(missing_ok=True)
    return True


def kept(rows: list, days: int, weeks: int, months: int) -> set:
    """The names that stay: the newest of each of the last `days` days, `weeks` weeks and `months` months that
    have one, so a long pause removes nothing. By running number: a clock can jump."""
    rows = sorted(rows, key=lambda r: r["seq"], reverse=True)
    out = {r["name"] for r in rows[:NEWEST]}
    for form, n in (("%Y-%m-%d", days), ("%G-%V", weeks), ("%Y-%m", months)):
        seen: set = set()
        for r in rows:
            k = time.strftime(form, time.localtime(r["created"]))
            if k not in seen and len(seen) < n:
                seen.add(k)
                out.add(r["name"])
    return out


def shrunk(s: dict, group: str) -> Optional[dict]:
    """The first file that holds less than half of the largest one before it, until the owner says that it is right
    (`right` then has its number, and only what came from there on is compared). Read from the list of files itself,
    so it stays as long as they do and is there again after a restore."""
    start, top = int((s.get("right") or {}).get(group) or 0), 0
    rows = sorted((r for r in (s.get("files") or {}).values() if r["group"] == group and r.get("ok") and r["unpacked"]
                   and r["seq"] >= start), key=lambda r: r["seq"])
    for r in rows:
        holds = r.get("used") or r["unpacked"]
        if holds * 2 < top:
            return {"name": r["name"], "now": holds, "was": top, "seq": r["seq"], "last": rows[-1]["seq"],
                    "created": r["created"]}
        top = max(top, holds)
    return None


def hurt(s: dict, group: str) -> Optional[dict]:
    """The newest file of a group when it was made from a damaged database, and the last one before the damage. It is
    settled by the next one that was made from a sound database, and stands in the list of files like `shrunk`."""
    rows = sorted((r for r in (s.get("files") or {}).values() if r["group"] == group and r.get("ok")), key=lambda r: r["seq"])
    if not rows or not rows[-1].get("damaged"):
        return None
    sound = [r for r in rows if not r.get("damaged") and not r.get("no_good")]
    return {"name": rows[-1]["name"], "why": rows[-1]["damaged"], "created": rows[-1]["created"], "sound": sound[-1]["name"] if sound else None}


def _open_question(svc) -> str:
    """Why nothing older goes, when that is the reason that the target is full."""
    s, out = state(svc), []
    for g in asked_about(s):
        who = "the router" if g == "router" else pc_name(svc, g)
        why = ("a backup is much smaller than before" if shrunk(s, g) else "its database is damaged" if hurt(s, g) else
               "what it sent is no good" if g in (s.get("doubt") or {}) else
               "the check found a backup that is no good" if g in ((s.get("check") or {}).get("bad") or []) else "")
        if why:
            out.append(f"{who}: {why}")
    return ", and older ones are not cleaned while this is open: " + "; ".join(out) + ". See Logs → Data, Nightly backups" if out else ""


def is_right(svc, group: str, seq: int) -> dict:
    """The owner says that the smaller file he saw is as it should be. From then on older ones are cleaned again."""
    def up(s):
        x = shrunk(s, group)
        if not x or x["seq"] != seq:
            raise Waits("no_file", "that is not the file that is asked about: look at the card again")
        s.setdefault("right", {})[group] = seq
        return shrunk(s, group)
    return {"more": change(svc, up)}


def _keep(svc, run: Run, dest, group: str) -> int:
    """Remove what is older than the numbers say, only files of this router that are good. While one file of the group is
    in doubt (much smaller than before, no good, found bad by the check, or made from a damaged database) nothing goes:
    the older ones may be the better ones. Afterwards those that are no good have places of their own and take none of a good one's."""
    from .config import BackupsConfig
    s, c = state(svc), conf(svc)
    if shrunk(s, group) or hurt(s, group) or group in (s.get("doubt") or {}) or group in ((s.get("check") or {}).get("bad") or []):
        return 0
    agreed, given = s.get("agreed") or {}, BackupsConfig()
    # a lower number counts only when the owner set it on the page, not when a file brought it
    n = [max(getattr(c, k), int(agreed.get(k, getattr(given, k)))) for k in ("keep_days", "keep_weeks", "keep_months")]
    mine = {rel: r for rel, r in (s.get("files") or {}).items() if r["group"] == group and r.get("ok")}
    poor = [r for r in mine.values() if r.get("no_good") or r.get("damaged")]
    stay = kept([r for r in mine.values() if r not in poor], *n) | kept(poor, *n) | {r["name"] for r in mine.values() if r.get("stays")}
    gone = 0
    for rel, r in sorted(mine.items(), key=lambda x: x[1]["seq"]):
        if r["name"] in stay:
            continue
        run.step("removing " + r["name"])
        try:
            dest.drop(rel)
        except OSError as e:
            svc.db.log_event("warning", "backup", f"{r['name']} could not be removed from the target: {text_of(svc, e, run.known)}")
            break
        change(svc, lambda s, rel=rel: s["files"].pop(rel, None))
        gone += 1
    return gone


# -- is it any good? ------------------------------------------------------------------------------

def _check_due(svc, now: Optional[float] = None) -> bool:
    now, c, s = now or time.time(), conf(svc), state(svc)
    last = s.get("check") or {}
    at = float(last.get("at") or 0)
    return c.check_days > 0 and bool(newest(s, "router", now)) and \
        (not last.get("ok") or last.get("again") or at > now + HOUR or now - at >= c.check_days * DAY)


def _only_check(svc, run: Run) -> str:
    dest, failed = destination(svc, run, run.known), []
    try:
        reach(svc, dest)
        take_in(svc, dest, run)
        _by_itself(svc, run, failed, "the PCs' folders on the target", lambda: _take_in_pcs(svc, run, dest, failed))
        return ", ".join([_check(svc, run, dest), *failed])
    finally:
        close(dest)


def _bring(dest, run: Run, rel: str, to: Path) -> None:
    with dest.open_read(rel) as f, os.fdopen(os.open(
            to, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600), "wb") as out:
        while piece := f.read(CHUNK):
            out.write(piece)


def _check(svc, run: Run, dest) -> str:
    """Fetch the newest file of the router and of each PC, open it in an empty folder here, look whether a
    router could start from it, and remove it all. It uses the password in the store: it does not test the paper."""
    s, now, said, bad, waits = state(svc), time.time(), [], {}, {}
    d = work_dir(svc) / "check"
    for g in sorted(asked_about(s), key=lambda g: g != "router"):
        r = newest(s, g, now)
        if not r:
            continue
        run.step("checking " + r["name"], r["bytes"])
        try:
            shutil.rmtree(d, ignore_errors=True)
            d.mkdir(mode=0o700)
            room_or_wait(d, r["bytes"] + int(r.get("unpacked") or 0), "checking " + r["name"])
            f = d / "file"
            _bring(dest, run, f"{base(svc)}/{g}/{r['name']}", f)
            run.step("opening " + r["name"])
            said.append(_opens(f, d / "out", g, openers(run.known)))
            _mark(svc, f"{base(svc)}/{g}/{r['name']}", "")
        except Waits as e:
            # no room is no fault of the backup: said, tried again the next night, and the others are checked
            waits[g] = str(e)
        except GivenUp:
            raise
        except Exception as e:                                   # noqa: BLE001 (what a PC sent may hold anything)
            why = text_of(svc, e, run.known)
            bad[g] = f"{r['name']}: {why}"
            if isinstance(e, (B.BackupError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError)):   # (else it is the way to it, not the file)
                _mark(svc, f"{base(svc)}/{g}/{r['name']}", why)
        finally:
            shutil.rmtree(d, ignore_errors=True)
    for g in (s.get("check") or {}).get("bad") or []:
        if g in waits:                               # found no good before and not opened now: it is so until it was opened
            bad[g] = f"{'the router' if g == 'router' else _who(svc, g)}: the newest was no good when it was last opened"
    if waits:
        change(svc, lambda s: s.update(check_waits="; ".join(waits.values())))
        if not said and not bad:
            return "the check waits: " + "; ".join(waits.values())
    text = "; ".join(bad.values()) if bad else "opened and checked: " + "; ".join(said)
    at = time.time()

    def put(s):
        if not waits:
            s.pop("check_waits", None)
        s["check"] = {"at": at, "ok": not bad, "text": text, "bad": sorted(bad), "again": bool(waits),
                      "good": at if not bad and not waits else (s.get("check") or {}).get("good")}
    change(svc, put)
    if bad:
        raise B.BackupError("the check found a backup that is no good: " + text)
    return text + (f" (not checked: {'; '.join(waits.values())})" if waits else "")


def _mark(svc, rel: str, why: str) -> None:
    """On the row of a file what the check found in it. It stays the newest one of its night, and takes no good one's place."""
    def up(s):
        r = (s.get("files") or {}).get(rel)
        if r is not None:
            r.pop("no_good", None)
            r.update({"no_good": why} if why else {})
    change(svc, up)


# the tables every coordinator's database has had since its first release
COORDINATOR = {"meta", "projects", "queue", "tasks", "sessions", "events"}


def _opens(f: Path, to: Path, group: str, passwords: list, damaged: bool = False) -> str:
    for n, pw in enumerate(passwords, 1):
        try:
            with open(f, "rb") as h:
                if group == "router":
                    to.mkdir(exist_ok=True)
                    m = B.stage(h, pw, to, times=1)
                else:
                    h_, _ = B.read_header(h)
                    h.seek(0)
                    m = B.unpack(h, pw, to, most=int(h_.get("unpacked") or 0), damaged=damaged)
            break
        except B.BackupError as e:
            if e.code != "wrong_passphrase" or n == len(passwords):
                raise
    else:
        raise B.BackupError("no password to open it with", "wrong_passphrase")
    if group != "router":
        if m.get("kind") != "pc" or [x["path"] for x in m.get("files") or []] != ["pc/coordinator.sqlite"]:
            raise B.BackupError("it is not what a coordinator sends", "other_kind")
        c = sqlite3.connect(str(to / "pc" / "coordinator.sqlite"))
        try:
            have = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not COORDINATOR <= have:
                raise B.BackupError("it is not a coordinator's database: it has no table " + ", ".join(sorted(COORDINATOR - have)), "other_kind")
            n = c.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        finally:
            c.close()
        return f"a coordinator with {n} sprints"
    import copy

    import yaml

    from .config import AppConfig, _expand_env, migrate_raw
    at = B.pending_dir(to)
    raw = yaml.safe_load((at / "config" / "config.yaml").read_text(encoding="utf-8")) if (at / "config" / "config.yaml").is_file() else {}
    AppConfig.model_validate(_expand_env(copy.deepcopy(migrate_raw(raw or {})[0])))
    main = json.loads((at / "READY").read_text(encoding="utf-8")).get("main_db") or "foundry.sqlite"
    c = sqlite3.connect(str(at / "data" / main))
    try:
        n = c.execute("SELECT COUNT(*) FROM personas").fetchone()[0]
    finally:
        c.close()
    if not n:
        raise B.BackupError("there is no persona in it")
    return f"a router with {n} personas and {m['files']} files"


def check_paper(svc, typed: str, now: Optional[float] = None) -> dict:
    """Does what stands on the owner's paper open the newest file on the target? What is typed is used for this
    one look and kept nowhere."""
    now, box = now or time.time(), _box(svc)
    tries = [t for t in box.get("tries", []) if now - t < 60]
    if len(tries) >= 5:
        raise Waits("slow", "five tries in a minute: wait a minute")
    box["tries"] = [*tries, now]
    dest = destination(svc)
    try:
        reach(svc, dest)
        names = [n for n in dest.names(base(svc) + "/router") if NAME.match(n)]
        if not names:
            raise Waits("no_file", "there is no backup on the target yet: press Back up now first")
        name = max(names, key=lambda n: int(NAME.match(n).group(2)))
        rel = f"{base(svc)}/router/{name}"
        with dest.open_read(rel) as f:
            header = B.probe(f, dest.size(rel) or 0, typed)
    finally:
        close(dest)
    made, since = _created(header), float((state(svc).get("paper") or {}).get("set") or 0)
    if made + 1 < since:
        raise Waits("older_file", f"it opens {name}, but that one was made before the password was changed: press Back up now, "
                                  "then check the paper again")
    change(svc, lambda s: s.setdefault("paper", {}).update(ok=now))
    box["tries"] = []
    return {"file": name, "created": made}


# -- back again ----------------------------------------------------------------------------------

def on_target(svc) -> list:
    """Every router file there, this router's and others', for a restore. Names only."""
    dest, out = destination(svc), []
    try:
        why = dest.check()
        if why:
            raise Waits("away", f"the target cannot be reached: {why}")
        for b in dest.names():
            if not BASE.match(b):
                continue
            host = (_marker(dest, b) or {}).get("host") or ""
            for name in dest.names(b + "/router"):
                m = NAME.match(name)
                if m:
                    out.append({"path": f"{b}/router/{name}", "name": name, "own": b == base(svc), "host": host, "seq": int(m.group(2)),
                                "day": f"{m.group(3)[:4]}-{m.group(3)[4:6]}-{m.group(3)[6:]}", "time": f"{m.group(4)[:2]}:{m.group(4)[2:4]}"})
    finally:
        close(dest)
    return sorted(out, key=lambda r: (r["own"], r["seq"]), reverse=True)


def fetchable(rel: str) -> bool:
    p = str(rel).split("/")
    return len(p) == 3 and bool(BASE.match(p[0])) and p[1] == "router" and bool(NAME.match(p[2]))


def _fetch(svc, run: Run, path: str = "") -> str:
    """Bring a file where the page's restore takes an uploaded one from."""
    if not fetchable(path):
        raise Waits("no_file", "no such backup")
    dest = destination(svc, run, run.known)
    to = B._upload_path(svc)
    part = to.with_suffix(".fetch")
    try:
        n = dest.size(path)
        if n is None:
            raise Waits("no_file", "that backup is no longer there")
        to.parent.mkdir(parents=True, exist_ok=True)
        room_or_wait(to.parent, n, "fetching it")
        run.step("fetching " + path.rpartition("/")[2], n)
        _bring(dest, run, path, part)
        with open(part, "rb") as f:
            head = B.info(f)
        run.moved()
        os.replace(part, to)
        change(svc, lambda s: s.update(fetched={"path": path, "at": time.time(), **head}))
        return path.rpartition("/")[2]
    finally:
        part.unlink(missing_ok=True)
        close(dest)


def go_on(svc, own_folder: bool = False) -> dict:
    """After a restore: this is the router that makes the backups. In the folder it always had, or, when the
    other one still runs, in one of its own."""
    def up(s):
        held = s.pop("held", None) or {}
        s["since"] = time.time()
        s["restored"] = {"at": time.time(), "made": _created(held), "read": []}        # (_stays)
        # what waited here when the backup was made; what of it still lies here is found again (_adopt)
        s.update(ready={}, unsent=[], doubt={})
        if own_folder:
            s.update(files={}, check={}, pcs={}, right={})
        else:
            s["unread"] = True                       # a PC's file before the folder was read would get a low number
    with _state_lock:
        if own_folder:
            svc.db.kv_set(ROUTER_ID, uuid.uuid4().hex[:12])
        change(svc, up)
    _box(svc)["again"] = 0.0
    return use_target(svc, beside=True) if own_folder else {}


# -- a PC's part ------------------------------------------------------------------------------------

def pc_id(key: str) -> str:
    """The number a PC's files go under: of the key it asks with, never of what it sends."""
    import hashlib
    return hashlib.sha256(("pc:" + key).encode()).hexdigest()[:12]


def pc_name(svc, group: str) -> str:
    return ((state(svc).get("pcs") or {}).get(group[3:]) or {}).get("name") or group


def want(svc, key: str, machine: str, said: str = "", now: Optional[float] = None) -> dict:
    """A PC's coordinator asks once an hour: does the router want its database? The PC is known by the name of its key.
    `machine` is the coordinator's own number: a second one with the same key is refused until the owner forgets the
    first, or the two would clean away each other's files."""
    now, c = now or time.time(), conf(svc)
    if not c.enabled or not c.coordinator:
        return {"due": False, "why": "off"}
    pid = pc_id(key)
    group = "pc-" + pid

    def asked(s):
        p = s.setdefault("pcs", {}).setdefault(pid, {"since": now, "machine": machine})
        if p.setdefault("machine", machine) != machine:
            p["other"] = now
        else:
            p.update(name=key, asked=now, said=said[:600])
        return s
    s = change(svc, asked)
    if s["pcs"][pid]["machine"] != machine:
        return {"due": False, "why": "other_pc", "text": TWO.format(key=key)}
    why = blocked(svc)
    if why:
        return {"due": False, "why": why.code}
    unread = s.get("unread")
    if unread is True or unread and group in unread:
        return {"due": False, "why": "the target's folder is read first"}
    here = (s.get("ready") or {}).get(group)
    if here and here["created"] >= planned(c.at_hour, now):
        return {"due": False, "why": "it waits here for the target"}
    bad = (s.get("doubt") or {}).get(group)
    if bad and bad["created"] >= planned(c.at_hour, now):
        return {"due": False, "why": "the one of this night is no good: " + bad["why"]}
    return {"due": due(svc, group, now, s), "why": ""}


TWO = ('another coordinator already sends its database with the key "{key}". Each PC needs a key of its own (Access → Clients & Keys). '
       "If the other PC is gone, press Forget beside it on Logs → Data, Nightly backups")


class Incoming:
    """The packed database of a PC, encrypted as it comes: no readable copy of it ever lies on this disk."""

    def __init__(self, svc, key: str, size: int, unpacked: int, used: int = 0, damaged: str = ""):
        self.svc, self.group, self.size = svc, "pc-" + pc_id(key), size
        pw = secrets_now(svc).get(PASSWORD)
        if not pw:
            raise Waits("no_password", "no backup password is set")
        d = work_dir(svc)
        room_or_wait(d, size + size // 50, "a PC's database")
        self.now = time.time()
        self.name, _ = next_name(svc, "coordinator", self.now)
        self.tmp = d / f"{self.name}.{uuid.uuid4().hex[:6]}.tmp"
        B._making.add(self.tmp)
        import hashlib
        self.sha, self.got = hashlib.sha256(), 0
        try:
            self.out = os.fdopen(os.open(self.tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600), "wb")
            self.meta = {"created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.now)), "router_version": B._version(),
                         "host": key, "note": "nightly", "format": B.PACKED, **header_of(svc, "pc", unpacked, used, damaged)}
            self.enc = B._EncryptingWriter(self.out, pw, self.meta)
        except BaseException:
            self.close()
            raise

    def write(self, b: bytes) -> None:
        self.got += len(b)
        if self.got > self.size:
            raise Waits("length", "more came than was announced")
        self.sha.update(b)
        self.enc.write(b)

    def done(self, sha256: str) -> dict:
        if self.got != self.size or self.sha.hexdigest() != sha256:
            raise Waits("length", "it did not arrive whole")
        self.enc.finish()
        self.out.flush()
        os.fsync(self.out.fileno())
        self.out.close()
        d = work_dir(self.svc)
        local = d / f"ready-{self.group}--{self.name}"
        os.replace(self.tmp, local)
        item = _item(self.svc, local, self.group, self.name, self.meta)
        old = change(self.svc, lambda s: (s.setdefault("ready", {}).get(self.group), s["ready"].__setitem__(self.group, item))[0])
        if old and old["local"] != item["local"]:
            (d / old["local"]).unlink(missing_ok=True)       # (a PC makes a new one whenever it is asked)
        _box(self.svc)["again"] = 0.0
        return {"name": self.name}

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.out.close()
        B._making.discard(self.tmp)
        self.tmp.unlink(missing_ok=True)


def forget(svc, machine: str) -> bool:
    """No more alerts and no check about a PC that is gone. Its files stay on the target. Should it ask again, it is
    a new one, and what its files say counts again."""
    group = "pc-" + machine

    def up(s):
        p = s.get("pcs", {}).pop(machine, None)
        if p is None:
            return False
        s.get("doubt", {}).pop(group, None)
        ch = s.get("check") or {}
        if group in (ch.get("bad") or []):
            bad = [g for g in ch["bad"] if g != group]
            ch.update(bad=bad, ok=not bad, again=True)
            if not bad:
                ch["text"] = f"{p.get('name') or machine} was forgotten; the others are opened again after the next backup"
        return True
    return bool(change(svc, up))


def asked_about(s: dict) -> list:
    """The router and each PC that was not forgotten, of which there is a file, a doubt or a word of the check."""
    there = {r["group"] for r in (s.get("files") or {}).values()} | set(s.get("doubt") or {})
    return sorted(g for g in there if g == "router" or g[3:] in (s.get("pcs") or {}))


# -- does the owner know? -------------------------------------------------------------------------

def _age(s: dict, group: str, since: float, now: float) -> float:
    r = newest(s, group, now, True)
    return now - (r["created"] if r else since)


def judge(svc, s: dict, now: float) -> dict:
    """{key: (severity, title, text)} of what the owner has to know now."""
    c, out = conf(svc), {}
    week = time.strftime("%G-%V", time.localtime(now))        # in the key: a dismissed one comes back next week
    why = blocked(svc)
    since = float(s.get("since") or now)
    good = newest(s, "router", now, True)
    age = _age(s, "router", since, now)
    # locked and held wait for the owner alone, so he hears of it a day after the night that was missed
    missed = planned(c.at_hour, now)
    while good and missed - DAY > good["created"]:
        missed -= DAY
    missed = max(missed, since) if good else since
    last = s.get("last") or {}
    soon = why is not None and why.code in ("locked", "held") and due(svc, "router", now, s) and now - missed >= DAY
    if soon or age > c.alert_days * DAY:
        text = str(why) if why else last.get("text") if last.get("ok") is False else "no run finished: see Logs → Events"
        # (in the key stands only what waits for the owner himself and does not change by itself. What a run said changes
        # with every try: that is the same alert with a new text, see watch)
        out[f"backup:late:{week}" + (f":{why.code}" if why else "")] = ("high", "The router is not backed up", (
            f"The newest good backup is {age / DAY:.0f} days old" if good else "There is no good backup yet") +
            f". Reason: {text}. Logs → Data, Nightly backups.")
    if c.coordinator and (why is None or why.code != "held"):
        pcs = s.get("pcs") or {}
        for pid, p in sorted(pcs.items()):
            a = _age(s, "pc-" + pid, float(p.get("since") or since), now)
            if a > c.alert_days * DAY:
                quiet = now - float(p.get("asked") or 0)
                out[f"backup:pc:{pid}:{week}" + (f":{why.code}" if why else "")] = ("high", f"{p.get('name') or pid} is not backed up", (
                    f"Its coordinator's database was last stored {a / DAY:.0f} days ago. " if newest(s, "pc-" + pid, now) else
                    "Its coordinator's database was never stored. ") + (
                    f"The PC last asked {quiet / DAY:.1f} days ago: does its coordinator run? " if quiet > DAY else
                    f"Reason: {why or p.get('said') or (last.get('text') if last.get('ok') is False else None) or 'the target or the sending, see Logs → Events'}. ") +
                    "A PC that is gone for good: press Forget on Logs → Data, Nightly backups.")
        if not pcs and now - since > c.alert_days * DAY:
            seen = svc.alerts.coordinator_age() if getattr(svc, "alerts", None) else None
            if seen is not None and seen < 7 * DAY:
                out[f"backup:pc:none:{week}"] = ("warning", "No PC sends its coordinator's database", (
                    "A coordinator is connected, but none has asked to be backed up: it needs the same release as the router. "
                    "Or switch the PCs' part off on Logs → Data, Nightly backups."))
    for g in asked_about(s):
        x = shrunk(s, g)
        if x:
            out[f"backup:small:{g}:{x['seq']}:{week}"] = ("high", "A backup is much smaller than the ones before", (
                f"{x['name']} holds {x['now'] / 1e6:.1f} MB, one before it {x['was'] / 1e6:.1f} MB. It is stored, and no older one is removed until "
                "you say what is true. Look whether something is missing. If it is as it should be, press That is right on "
                "Logs → Data, Nightly backups."))
        x = hurt(s, g)
        if x:
            who = "the router" if g == "router" else pc_name(svc, g)
            out[f"backup:damaged:{g}:{week}"] = ("critical", f"A database of {who} is damaged", (
                f"{x['why']}. {x['name']} was made from it and is stored, as far as it can be read. "
                + (f"The last one from a sound database is {x['sound']}. " if x["sound"] else "")
                + "No older one is removed until a backup is made from a sound database again. Look at the disk of that machine, and restore "
                "from the last sound one if the database can not be repaired."))
    for g, x in sorted((s.get("doubt") or {}).items()):
        if g not in asked_about(s):
            continue
        out[f"backup:doubt:{g}:{week}"] = ("high", f"What {pc_name(svc, g)} sent is no good", (
            f"{x['name']}: {x['why']}. It was not stored on the target and replaced nothing; it is kept on the router until a good one comes. "
            "The next night is tried again."))
    for pid, p in sorted((s.get("pcs") or {}).items()):
        if c.coordinator and now - float(p.get("other") or 0) < 2 * DAY:
            out[f"backup:two:{pid}:{week}"] = ("warning", f"Two PCs use the key {p.get('name')}", "Only one of them is backed up: " + TWO.format(
                key=p.get("name")) + ".")
    ch = s.get("check") or {}
    if c.check_days and ch and not ch.get("ok"):
        out[f"backup:check:{week}"] = ("critical", "A stored backup cannot be restored", (
            f"{ch.get('text')}. It is checked again after the next night's backup."))
    elif c.check_days and good and now - max(float(ch.get("good") or 0), since) > (c.check_days + 14) * DAY:
        out[f"backup:unchecked:{week}"] = ("warning", "The backups were not checked for a long time",
                                           s.get("check_waits") or "The monthly check did not finish.")
    paper = s.get("paper") or {}
    if paper.get("set") and good and (now - paper["set"] > DAY if not paper.get("ok") else now - paper["ok"] > PAPER_AGAIN):
        out[f"backup:paper:{time.strftime('%Y-%m', time.localtime(now))}"] = ("info", "Does your paper open the backups?", (
            "When the router is gone, only the password on paper opens them. Type it once at Check my paper "
            "(Logs → Data, Nightly backups): it is tried on the newest file and not kept."))
    return out


def watch(svc, now: Optional[float] = None) -> list:
    """Raise what is wrong, clear what is not any more. Reads the database only, so nothing can hold it up."""
    now = now or time.time()
    cc = getattr(svc, "control", None)
    if cc is None:
        return []
    s = state(svc)
    due_ = judge(svc, s, now) if conf(svc).enabled else {}
    for key, (sev, title, detail) in due_.items():
        cc.raise_alert(key, KIND, sev, title, detail, {})
        # one that is open says what is so now: its text alone, so it is not told again, and a dismissed one stays as it is
        cc.db.execute("UPDATE cc_alerts SET title=?, detail=?, updated_ts=? WHERE dedupe_key=? AND status IN ('new','acknowledged') "
                      "AND (title<>? OR detail<>?)", (title[:300], detail[:2000], cc.clock(), key, title[:300], detail[:2000]))
    for r in cc.db.query("SELECT dedupe_key FROM cc_alerts WHERE kind=? AND status IN ('new','acknowledged','dismissed')", (KIND,)):
        if r["dedupe_key"] not in due_:
            cc._resolve(r["dedupe_key"], "it is in order again, or said again as a new one")
    return sorted(due_)


def tick(svc, now: Optional[float] = None) -> None:
    """Once a minute, from the watchdog loop."""
    now = now or time.time()
    s = state(svc)
    if not conf(svc).enabled:
        if s.get("since"):
            change(svc, lambda s: s.pop("since", None))
            watch(svc, now)
        return
    if not s.get("since") or s["since"] > now + HOUR:
        change(svc, lambda s: s.update(since=now))
        s = state(svc)
    again = _box(svc)["again"]
    if (due(svc, "router", now, s) or s.get("ready")) and not blocked(svc) and (now >= again or again > now + 2 * AGAIN_S):
        start(svc, "night")
    watch(svc, now)


async def loop(svc) -> None:
    import asyncio
    await asyncio.sleep(90)
    while True:
        try:
            await asyncio.to_thread(tick, svc)
        except Exception:                                        # noqa: BLE001
            log.exception("the look at the nightly backups failed")
        await asyncio.sleep(60)


def view(svc) -> dict:
    """What the page shows. No look at the target."""
    from .usage_stop import the_owner, who_may
    now, s, c = time.time(), state(svc), conf(svc)
    who, why = who_may(svc.config_store.config), blocked(svc)
    good = newest(s, "router", now, True)
    data, config = B._paths(svc)
    try:
        need, held = worst(data, config)
    except OSError:
        need, held = None, None
    free = shutil.disk_usage(data).free
    names = {f"pc-{k}": v.get("name") or k for k, v in (s.get("pcs") or {}).items()}
    return {"settings": c.model_dump(), "waits": {"code": why.code, "text": str(why)} if why else None,
            "held": s.get("held"), "run": running(svc), "last": s.get("last"), "last_fetch": s.get("last_fetch"),
            "fetched": s.get("fetched"), "good": good, "due": bool(c.enabled and due(svc, "router", now, s)),
            "files": sorted(({**r, "path": rel, "who": "" if r["group"] == "router" else names.get(r["group"], r["group"])}
                             for rel, r in (s.get("files") or {}).items()), key=lambda r: r["seq"], reverse=True),
            "pcs": [{"id": k, **v, "good": (newest(s, "pc-" + k, now, True) or {}).get("created")} for k, v in (s.get("pcs") or {}).items()],
            "small": [{"group": g, "who": "the router" if g == "router" else names.get(g, g), **x}
                      for g in asked_about(s) if (x := shrunk(s, g))],
            "damaged": [{"who": "the router" if g == "router" else names.get(g, g), **x}
                        for g in asked_about(s) if (x := hurt(s, g))],
            "doubt": [{"who": names.get(g, g), **{k: x[k] for k in ("name", "why", "created")}} for g, x in sorted((s.get("doubt") or {}).items()) if g in asked_about(s)],
            "unsent": len(s.get("ready") or {}), "password": has_secret(svc, PASSWORD), "share_password": has_secret(svc, SHARE_PASSWORD)
            and s.get("share_for") == c.smb_server, "paper": s.get("paper") or {}, "check": s.get("check"), "check_waits": s.get("check_waits"),
            "store": svc.secret_store.state(), "need": need, "holds": held, "free": free,
            "room": room_text(need, free, "it", svc) if need is not None and free < need + SPARE else None,
            "clock": time.strftime("%H:%M"), "now": now, "min_password": B.MIN_PASSPHRASE,
            "may": bool(the_owner()) or who["code"] in ("protect_first", "admin_key_needed"), "need_text": who["need"]}
