"""Training archive: one more copy of the fine-tuning data, somewhere else.

Two kinds of destination (`training_capture.archive_type`), both set on the
admin page (Logs -> Training -> Capture -> Archive):

  folder  (v0.181.147)  a path the router can write to: a second disk, or a share
                        that is mounted on the host and passed into the container.
  smb     (v0.181.150)  a Windows / SMB share the router connects to ITSELF:
                        server, share, sub-folder, user and password. Nothing is
                        mounted and nothing is set up on the host, which an
                        unprivileged container could not do anyway.

What goes there, each kind behind its own switch:

  capture/capture.sqlite     one consistent copy of the capture store, taken with
                             SQLite's online backup while capture keeps writing
                             (`archive_capture`)
  capture/capture-media/     the images captured requests refer to
  datasets/<project>/<id>/   the prepared datasets, as uploaded
                             (`archive_datasets`): what a trainer reads
  ARCHIVE.json               when, how large, what failed

v0.181.297 (training_vault.py has the append-only layout and the prune gates):

  datasets/router/all-sessions/<yyyy-mm-dd>/   each dataset version, copied once, read
                             back (sha256) and listed in MANIFEST.jsonl; a file already
                             there is never overwritten. With `archive_datasets_gzip`
                             (v0.181.414, off as delivered) the large .jsonl files go there
                             packed, as train.jsonl.gz: read back, unpacked, both sha256 compared
  prepared/<yyyy-mm-dd>/     a dated snapshot of the prepared store every
                             `archive_prepared_days`, all four files from one moment
  raw/<kind>/...             what retention removes from the router, written before it goes
  MANIFEST.jsonl             one line per verified object

The run takes training_lock: the dataset worker never runs beside it. The capture
snapshot (capture/capture.sqlite) is still a rolling copy of the store as it is now.

Runs every `archive_hours` (24) from the maintenance loop and on demand
(POST /admin/api/training/archive). The working database never lives on the
share: SQLite on a network filesystem is prone to corruption, so the share holds
copies. A file is written as `<name>.part` and renamed when complete, so a reader
never sees half a file and the previous copy stays until then. How the capture store's
copy takes the place of the one before, and when it does not: archive_rolling.py. For an SMB
destination the capture store is first copied to a temporary file on the router
(it needs that much free space there), then uploaded, then the temporary file is
removed.

A copy that would not fit is not started. Nothing here deletes anything outside
the archive destination and its own temporary file.
"""

from __future__ import annotations

import contextlib
import errno
import json
import logging
import os
import re
import shutil
import sqlite3
import threading
import time
import traceback
import uuid
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)

KV = "training_archive.last"
MARGIN = 512 * 1024 * 1024
CHUNK = 4 * 1024 * 1024
_lock = threading.Lock()
_state: dict = {"state": "idle"}


def _cfg(svc):
    return svc.config_store.config.training_capture


# -- destinations ------------------------------------------------------------------------

class Folder:
    kind = "folder"

    def __init__(self, path: str):
        self.root = Path(path)

    def describe(self) -> str:
        return str(self.root)

    def check(self) -> str:
        if not self.root.is_dir():
            return f"{self.root} does not exist or is not mounted"
        if not os.access(self.root, os.W_OK):
            return f"{self.root} is not writable"
        return ""

    def free(self) -> Optional[int]:
        try:
            return shutil.disk_usage(self.root).free
        except OSError:
            return None

    def room(self) -> tuple:
        """(free, total) bytes, or (None, None)."""
        try:
            u = shutil.disk_usage(self.root)
            return u.free, u.total
        except OSError:
            return None, None

    def same(self, rel: str, size: int, mtime: float) -> bool:
        t = self.root / rel
        try:
            s = t.stat()
        except OSError:
            return False
        return s.st_size == size and s.st_mtime >= mtime - 2

    def put(self, local: Path, rel: str) -> int:
        t = self.root / rel
        t.parent.mkdir(parents=True, exist_ok=True)
        part = t.with_name(t.name + ".part")
        shutil.copy2(local, part)
        os.replace(part, t)
        return t.stat().st_size

    def write_text(self, rel: str, text: str) -> None:
        t = self.root / rel
        t.parent.mkdir(parents=True, exist_ok=True)
        t.write_text(text, encoding="utf-8")

    def local_path(self, rel: str) -> Optional[Path]:
        return self.root / rel                       # SQLite can write here directly

    def remove(self, rel: str) -> None:
        try:
            (self.root / rel).unlink()
        except OSError:
            pass

    # v0.181.297: what the append-only layout needs (training_vault.py)
    def write_file(self, local: Path, rel: str, to_disk: bool = False) -> int:
        """Copy `local` to exactly `rel` (a temporary name the caller chose)."""
        t = self.root / rel
        t.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(local, t)
        if to_disk:
            self.sync(rel)
        return t.stat().st_size

    def open_read(self, rel: str):
        return open(self.root / rel, "rb")

    def exists(self, rel: str) -> bool:
        return (self.root / rel).exists()

    def size(self, rel: str) -> Optional[int]:
        try:
            return (self.root / rel).stat().st_size
        except OSError:
            return None

    def rename_new(self, src: str, dst: str) -> None:
        """Rename, never over an existing file."""
        s, t = self.root / src, self.root / dst
        if t.exists():
            raise FileExistsError(f"{dst} already exists on the archive")
        t.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(s, t)                            # fails if t appeared meanwhile
        except FileExistsError:
            raise FileExistsError(f"{dst} already exists on the archive")
        except (OSError, NotImplementedError, AttributeError):
            # no hard links here (CIFS): a copy opened with O_EXCL, which also refuses an
            # existing file, where os.rename would replace it on POSIX
            with open(s, "rb") as src, open(t, "xb") as out:
                shutil.copyfileobj(src, out, CHUNK)
                out.flush()
                try:
                    os.fsync(out.fileno())
                except OSError:
                    pass
        s.unlink()

    def append_text(self, rel: str, text: str) -> None:
        t = self.root / rel
        t.parent.mkdir(parents=True, exist_ok=True)
        with open(t, "a", encoding="utf-8", newline="") as f:
            f.write(text)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass


    # what archive_rolling.py and archive_rewrite.py need: every doubt is an error
    def there(self, rel: str) -> Optional[int]:
        """The size of a file, None only when there is no such file."""
        try:
            return (self.root / rel).stat().st_size
        except FileNotFoundError:
            return None

    def when(self, rel: str) -> float:
        """When it was written, by the archive's clock; a rename does not change it."""
        return (self.root / rel).stat().st_mtime

    def names(self, rel: str) -> list:
        home = self.root / rel
        return [p.name for p in home.iterdir()] if home.is_dir() else []

    def take_away(self, rel: str) -> None:
        (self.root / rel).unlink()

    def move(self, src: str, dst: str) -> None:
        """Rename to a name that is free, without copying what is in it."""
        if self.there(dst) is not None:
            raise FileExistsError(f"{dst} already exists on the archive")
        os.rename(self.root / src, self.root / dst)

    def sync(self, rel: str) -> None:
        """What is in the file, and its name, are on the disk and not only in memory."""
        with open(self.root / rel, "rb+") as f:
            try:
                os.fsync(f.fileno())
            except OSError as e:
                if e.errno not in (errno.EINVAL, errno.ENOTSUP):   # a share that knows no such thing
                    raise
        with contextlib.suppress(OSError):                         # Windows opens no folder
            fd = os.open((self.root / rel).parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)


def _to_disk(f) -> None:
    """An open file of the share: what this side still holds goes there, then the server is asked to
    write it to its disk."""
    f.flush()
    getattr(f, "raw", f).flush()


def _denied(e: BaseException) -> bool:
    """An SMB access-denied answer (smbprotocol's SMBOSError carries NtStatus 0xc0000022)."""
    text = f"{type(e).__name__} {e}".lower()
    return isinstance(e, PermissionError) or "access_denied" in text or "0xc0000022" in text


class Smb:
    """An SMB share reached with smbprotocol's `smbclient` (pure Python: no mount,
    no kernel support, no privileges)."""
    kind = "smb"

    def __init__(self, server: str, share: str, sub: str, user: str, password: str,
                 client=None):
        self.server, self.share = server.strip(), share.strip().strip("\\/")
        self.sub = sub.strip().strip("\\/").replace("/", "\\")
        self.user, self.password = user.strip(), password
        self._c = client                              # injected by tests
        self._ready = False

    def room(self) -> tuple:
        """(free, total) bytes, or (None, None)."""
        try:
            v = self._client().stat_volume(self._p())
            return int(v.caller_available_size), int(v.total_size)
        except Exception:                                         # noqa: BLE001
            return None, None

    def describe(self) -> str:
        return f"\\\\{self.server}\\{self.share}" + (f"\\{self.sub}" if self.sub else "")

    def _client(self):
        if self._c is None:
            import smbclient                          # smbprotocol
            self._c = smbclient
        if not self._ready:
            self._c.register_session(self.server, username=self.user or None,
                                     password=self.password or None)
            self._ready = True
        return self._c

    def _p(self, rel: str = "") -> str:
        rel = rel.strip("/").replace("/", "\\")
        return self.describe() + (f"\\{rel}" if rel else "")

    def check(self) -> str:
        if not self.server or not self.share:
            return "the SMB server and share name are both needed"
        try:
            c = self._client()
            c.makedirs(self._p(), exist_ok=True)
            c.listdir(self._p())
        except Exception as e:                                    # noqa: BLE001
            return f"{self.describe()}: {type(e).__name__}: {str(e)[:200]}"
        return ""

    def free(self) -> Optional[int]:
        try:
            v = self._client().stat_volume(self._p())
            return int(v.caller_available_size)
        except Exception:                                         # noqa: BLE001
            return None

    def same(self, rel: str, size: int, mtime: float) -> bool:
        try:
            s = self._client().stat(self._p(rel))
        except Exception:                                         # noqa: BLE001
            return False
        return s.st_size == size and s.st_mtime >= mtime - 2

    def put(self, local: Path, rel: str) -> int:
        c = self._client()
        target = self._p(rel)
        parent = target.rsplit("\\", 1)[0]
        c.makedirs(parent, exist_ok=True)
        part = target + ".part"
        n = 0
        with open(local, "rb") as src, c.open_file(part, mode="wb") as dst:
            while True:
                b = src.read(CHUNK)
                if not b:
                    break
                dst.write(b)
                n += len(b)
        try:
            c.replace(part, target)
        except Exception as e:                                    # noqa: BLE001
            if not _denied(e):
                raise
            # v0.181.280: Samba on a POSIX dataset (TrueNAS) maps an rw- file to read and
            # write but not "delete", and replacing an existing file needs delete on it, so
            # every copy after the first was refused (STATUS_ACCESS_DENIED; the archive had
            # been stuck since 2026-11-16). Deleting it is allowed by write access on the
            # folder, so the old copy goes first and the finished .part is renamed into place.
            c.remove(target)
            c.replace(part, target)
        return n

    def write_text(self, rel: str, text: str) -> None:
        c = self._client()
        target = self._p(rel)
        c.makedirs(target.rsplit("\\", 1)[0], exist_ok=True)
        with c.open_file(target, mode="wb") as f:
            f.write(text.encode("utf-8"))
            _to_disk(f)

    def local_path(self, rel: str) -> Optional[Path]:
        return None                                   # not a path SQLite can write to

    def remove(self, rel: str) -> None:
        try:
            self._client().remove(self._p(rel))
        except Exception:                                         # noqa: BLE001
            pass

    # v0.181.297: what the append-only layout needs (training_vault.py)
    def write_file(self, local: Path, rel: str, to_disk: bool = False) -> int:
        c = self._client()
        target = self._p(rel)
        c.makedirs(target.rsplit("\\", 1)[0], exist_ok=True)
        n = 0
        with open(local, "rb") as src, c.open_file(target, mode="wb") as dst:
            while True:
                b = src.read(CHUNK)
                if not b:
                    break
                dst.write(b)
                n += len(b)
            if to_disk:
                _to_disk(dst)
        return n

    def open_read(self, rel: str):
        return self._client().open_file(self._p(rel), mode="rb")

    def exists(self, rel: str) -> bool:
        return self.size(rel) is not None

    def size(self, rel: str) -> Optional[int]:
        try:
            return int(self._client().stat(self._p(rel)).st_size)
        except Exception:                                         # noqa: BLE001
            return None

    def rename_new(self, src: str, dst: str) -> None:
        """Rename, never over an existing file (an SMB rename refuses an existing
        target unless asked to replace it, which this never does)."""
        if self.exists(dst):
            raise FileExistsError(f"{dst} already exists on the archive")
        c = self._client()
        t = self._p(dst)
        c.makedirs(t.rsplit("\\", 1)[0], exist_ok=True)
        # smbclient.rename refuses an existing target (never replace here)
        c.rename(self._p(src), t)

    def append_text(self, rel: str, text: str) -> None:
        c = self._client()
        target = self._p(rel)
        c.makedirs(target.rsplit("\\", 1)[0], exist_ok=True)
        with c.open_file(target, mode="ab") as f:
            f.write(text.encode("utf-8"))
            _to_disk(f)

    # what archive_rolling.py and archive_rewrite.py need: every doubt is an error
    def there(self, rel: str) -> Optional[int]:
        """The size of a file, None only when there is no such file."""
        try:
            return int(self._client().stat(self._p(rel)).st_size)
        except OSError as e:
            if e.errno == errno.ENOENT:
                return None
            raise

    def when(self, rel: str) -> float:
        """When it was written, by the archive's clock; a rename does not change it."""
        return float(self._client().stat(self._p(rel)).st_mtime)

    def names(self, rel: str) -> list:
        return [n for n in self._client().listdir(self._p(rel)) if n not in (".", "..")] if self.exists(rel) else []

    def take_away(self, rel: str) -> None:
        self._client().remove(self._p(rel))

    def move(self, src: str, dst: str) -> None:
        self._client().rename(self._p(src), self._p(dst))         # refuses a name that is taken

    def sync(self, rel: str) -> None:
        """`write_file` and `write_text` asked for it while the file was open."""


def no_address(d, text) -> str:
    """`text` without the address of the share, as it goes to the log, an event or an alert: the page shows
    it where it is set, and nowhere else is it needed."""
    text, server = str(text), getattr(d, "server", "")
    if not server:
        return text
    rest = "".join(rf"(?:\\+{re.escape(x)}" for x in d.describe().strip("\\").split("\\")[1:])
    return re.sub(rf"(?i)(?<![\w.\-])\\*(?<![\w.\-]){re.escape(server)}(?![\w\-]){rest}{')?' * rest.count('(?:')}", "the archive", text)


def failed(what: str, d, e: BaseException) -> str:
    """Logs that `what` failed and where in the code; returns what the error says. Both without the address."""
    text = f"{type(e).__name__}: {no_address(d, e)}"
    log.error("%s failed at %s: %s", what, " < ".join(
        f"{x.name}:{x.lineno}" for x in reversed(traceback.extract_tb(e.__traceback__))), text)
    return text


def destination(svc):
    """The configured destination, or None when the archive is off."""
    cfg = _cfg(svc)
    if (getattr(cfg, "archive_type", "folder") or "folder") == "smb":
        if not (getattr(cfg, "archive_smb_server", "") or "").strip():
            return None
        return Smb(cfg.archive_smb_server, getattr(cfg, "archive_smb_share", "") or "",
                   getattr(cfg, "archive_smb_path", "") or "",
                   getattr(cfg, "archive_smb_user", "") or "",
                   getattr(cfg, "archive_smb_password", "") or "")
    d = (getattr(cfg, "archive_dir", "") or "").strip()
    return Folder(d) if d else None


def folder(svc) -> Optional[Path]:
    """The archive folder (folder destinations only; kept for callers of v0.181.147)."""
    d = destination(svc)
    return d.root if isinstance(d, Folder) else None


def last(svc) -> dict:
    try:
        raw = svc.db.kv_get(KV)
        d = json.loads(raw) if raw else {}
        return d if isinstance(d, dict) else {}
    except Exception:                                             # noqa: BLE001
        return {}


def status(svc) -> dict:
    cfg = _cfg(svc)
    d = destination(svc)
    out = {"type": getattr(cfg, "archive_type", "folder") or "folder",
           "dir": (getattr(cfg, "archive_dir", "") or "").strip(),
           "smb": {"server": getattr(cfg, "archive_smb_server", "") or "",
                   "share": getattr(cfg, "archive_smb_share", "") or "",
                   "path": getattr(cfg, "archive_smb_path", "") or "",
                   "user": getattr(cfg, "archive_smb_user", "") or "",
                   "has_password": bool(getattr(cfg, "archive_smb_password", "") or "")},
           "on": d is not None, "where": d.describe() if d is not None else "",
           "capture": bool(getattr(cfg, "archive_capture", True)),
           "datasets": bool(getattr(cfg, "archive_datasets", True)),
           "datasets_gzip": bool(getattr(cfg, "archive_datasets_gzip", False)),
           "prepared": bool(getattr(cfg, "archive_prepared", True)),
           "hours": int(getattr(cfg, "archive_hours", 24) or 0),
           "prepared_days": int(getattr(cfg, "archive_prepared_days", 7) or 0),
           "run": dict(_state), "last": last(svc)}
    from . import training_vault
    aid = training_vault.remembered_id(svc.db)
    out["archive_id"] = aid
    try:                                     # v0.181.297: what the append-only layout holds
        rows = svc.db.query("SELECT kind, COUNT(*) AS n, SUM(bytes) AS b, MAX(verified_at) AS t "
                            "FROM archive_segments WHERE archive_id=? GROUP BY kind", (aid,))
        out["segments"] = {r["kind"]: {"objects": r["n"], "bytes": r["b"] or 0, "last": r["t"]}
                           for r in rows}
    except Exception:                                             # noqa: BLE001
        out["segments"] = {}
    if isinstance(d, Folder):                # cheap, local: shown on every page load
        out["exists"] = d.root.is_dir()
        out["writable"] = bool(d.root.is_dir() and os.access(d.root, os.W_OK))
        out["free_bytes"] = d.free() if d.root.is_dir() else None
        if out["exists"]:
            here = training_vault.archive_id(d)
            out["initialised"] = bool(here) or (d.root / training_vault.LEGACY).exists()
            out["archive_id"] = here or aid
    elif d is not None:
        out["initialised"] = True if aid else None      # an SMB share is asked on Test / init
    return out


def init(svc) -> dict:
    """v0.181.297: mark the destination as this router's training archive (writes
    .foundry-archive.json with a new id; an existing marker is kept). Only then do
    copies written there count as kept for good."""
    from . import training_vault
    d = destination(svc)
    if d is None:
        return {"ok": False, "error": "no archive destination is set"}
    err = d.check()
    if err:
        return {"ok": False, "error": err, "where": d.describe()}
    try:
        got = training_vault.init_archive(d, Path(getattr(svc.capture, "data_dir", ".")) /
                                          "training" / "archive-tmp", note="initialised by the owner")
    except Exception as e:                                        # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {e}", "where": d.describe()}
    training_vault._remember(svc.db, got["id"])
    try:
        svc.db.log_event("info", "training", "training archive " + ("initialised" if got["created"] else "already initialised") +
                         f" as {got['id']}")
    except Exception:                                             # noqa: BLE001
        pass
    return {"ok": True, "where": d.describe(), **got}


# v0.181.397: a low disk does not wait for `archive_hours` while older dataset versions could
# leave: an hour after a clean run, six after one that failed
LOW_S, LOW_RETRY_S = 3600.0, 6 * 3600.0


def due(svc, now: Optional[float] = None) -> bool:
    hours = int(getattr(_cfg(svc), "archive_hours", 24) or 0)
    if destination(svc) is None or hours <= 0 or _state.get("state") == "running":
        return False
    from . import storage, training_lock, training_prep
    if storage.touches_training():          # v0.181.282: a store is being shrunk
        return False
    # v0.181.297: never beside the dataset worker (training_lock.py)
    if training_prep.running() or training_lock.holder() == "prep":
        return False
    was = last(svc)
    since = (now or time.time()) - float(was.get("finished") or 0)
    if since >= hours * 3600:
        return True
    return since >= (LOW_RETRY_S if was.get("errors") else LOW_S) and \
        bool(training_prep._older_first(svc))


def test(svc) -> dict:
    """Write a small file to the destination, read its size back, remove it."""
    d = destination(svc)
    if d is None:
        return {"ok": False, "error": "no archive destination is set"}
    err = d.check()
    if err:
        return {"ok": False, "error": err, "where": d.describe()}
    name = f"foundry-archive-test-{int(time.time())}.txt"
    tmp = Path(getattr(svc.capture, "data_dir", ".")) / "training" / name
    try:
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text("Foundry archive write test\n", encoding="utf-8")
        n = d.put(tmp, name)
        ok = d.same(name, n, 0)
        d.remove(name)
        return {"ok": bool(ok), "where": d.describe(), "free_bytes": d.free(),
                "error": "" if ok else "the test file did not read back"}
    except Exception as e:                                        # noqa: BLE001
        return {"ok": False, "where": d.describe(), "error": f"{type(e).__name__}: {str(e)[:200]}"}
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def _copy_tree(src: Path, d, rel_root: str) -> tuple[int, int]:
    """New and changed files only (by size and time). (files copied, bytes)."""
    n = b = 0
    if not src.is_dir():
        return 0, 0
    for p in src.rglob("*"):
        if not p.is_file():
            continue
        rel = rel_root + "/" + p.relative_to(src).as_posix()
        s = p.stat()
        if d.same(rel, s.st_size, s.st_mtime):
            continue
        try:
            d.put(p, rel)
        except Exception as e:                                    # noqa: BLE001
            raise OSError(f"{p.name}: {type(e).__name__}: {e}") from e
        n += 1
        b += s.st_size
    return n, b


def _backup_to(store, target: Path, progress) -> int:
    """A consistent copy of the capture store in a local file. `nolock=1`: a
    mounted network folder often has no working file locks, and this process is
    the only writer of the copy."""
    target.parent.mkdir(parents=True, exist_ok=True)
    for p in (target, Path(str(target) + "-journal")):
        try:
            p.unlink()
        except OSError:
            pass
    src = sqlite3.connect(store.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=60)
    dst = sqlite3.connect(target.resolve().as_uri() + "?nolock=1", uri=True)
    try:
        dst.execute("PRAGMA journal_mode=OFF")
        dst.execute("PRAGMA synchronous=OFF")
        # v0.181.281: one step. In steps of 4096 pages SQLite starts the copy over whenever
        # another connection writes between two steps, and capture writes every few seconds
        # while sprints run: the 3.8 GB copy of 2026-12-05 sat at 2% for good. One step is
        # one read transaction, a consistent snapshot; the capture store is in WAL mode, so
        # its writers carry on meanwhile.
        progress(0, 1)
        src.backup(dst, pages=-1,
                   progress=lambda _s, remaining, total: progress(total - remaining, total))
        dst.commit()
    finally:
        dst.close()
        src.close()
    return target.stat().st_size


def _unclean(copy: Path) -> bool:
    """Whether a copy of the capture store holds records that are still to be cleaned once more."""
    from .capture import UNCLEAN
    con = sqlite3.connect(copy.resolve().as_uri() + "?immutable=1", uri=True)
    try:
        # without the number of the rules nothing says that it is clean
        return not con.execute("SELECT 1 FROM sqlite_master WHERE name='clean_rules'").fetchone() or \
            bool(con.execute(f"SELECT 1 {UNCLEAN}").fetchone())
    finally:
        con.close()


def _archive_capture(svc, d, store, out: dict) -> None:
    from .archive_rolling import EARLIER, Rolling, checked, facts
    from .training_vault import remembered_id
    roll = Rolling(svc.db, d, out.get("archive_id") or remembered_id(svc.db), facts(store))
    try:
        _capture_copy(svc, d, store, out, roll, checked, EARLIER)
    finally:
        try:
            _tell_aside(svc, d, roll)
            out["beside"] = roll.beside()
        except Exception as e:                                    # noqa: BLE001
            log.info("training archive: what is beside the capture copy is told at the next run (%s)", type(e).__name__)
    if (out.get("capture") or {}).get("bytes") is not None:
        files, _ = _copy_tree(store.path.parent / "capture-media", d, "capture/capture-media")
        out["capture"]["media_files"] = files


def _tell_aside(svc, d, roll) -> None:
    """One alert for each copy that was set aside (archive_rolling.py); it ends when the owner has removed the file."""
    from . import training_alerts
    from .archive_rolling import ALERT
    new, gone, left = roll.news()
    for a in new:
        text = (f"{a['name']} on the training archive ({a['bytes'] / 1e9:.2f} GB) was capture.sqlite, and was not replaced: "
                f"{a['why']}. It is kept whole under this name and Foundry never removes it. Look whether you need "
                "it, and remove it yourself when you do not. What was cleaned since is not cleaned in it.")
        svc.db.log_event("warning", "training", text[:300])
        training_alerts.raise_(svc, ALERT + a["name"], "high", "A copy of a capture store was set aside", text)
    for name in gone:
        training_alerts.resolve(svc, ALERT + name, "the file is no longer on the archive")
    if new or gone:                            # noted last: told twice is better than not at all
        roll.told(left)


def _capture_copy(svc, d, store, out: dict, roll, checked, earlier: str) -> None:
    from .training_vault import sha_file, waits
    roll.first()                               # what a run that broke off left
    if store.again_left():                     # v0.181.430: cleaned once more first (clean_again.py)
        out["capture"] = {"bytes": None, "waits": waits(svc) or "its texts are cleaned once more first"}
        return
    size, free = store.size_bytes(), d.free()
    if free is not None and free < size + MARGIN:
        half = d.there(earlier)
        out["errors"].append(
            f"capture store: {size / 1e9:.1f} GB to copy, {free / 1e9:.1f} GB free on the "
            f"archive (the previous copy is kept until a new one is complete)"
            + (f"; {earlier} is {half / 1e9:.1f} GB, a copy that an earlier version did not finish" if half else ""))
        return

    def progress(done, total):
        _state["pages"], _state["of"] = done, total
    part = roll.begin()
    direct = d.local_path(part)
    if direct is not None:                     # SQLite writes there itself, so it looks through the copy there
        try:
            _backup_to(store, direct, progress)
            if _unclean(direct):               # written since the look above
                roll.clear()
                out["capture"] = {"bytes": None, "waits": waits(svc) or "its texts are cleaned once more first"}
                return
            _state["phase"] = "reading the capture store's copy back"
            d.sync(part)
            copy = checked(store, direct)
            n = direct.stat().st_size
            roll.finish(part, copy)
        except BaseException:
            roll.drop()
            raise
    else:
        tmp = store.path.parent / "archive-tmp" / "capture.sqlite"
        local_free = shutil.disk_usage(store.path.parent).free
        if local_free < size + MARGIN:
            out["errors"].append(
                f"capture store: {size / 1e9:.1f} GB has to be copied on the router before it "
                f"is uploaded, and the router has {local_free / 1e9:.1f} GB free")
            return
        try:
            _backup_to(store, tmp, progress)
            if _unclean(tmp):
                out["capture"] = {"bytes": None, "waits": waits(svc) or "its texts are cleaned once more first"}
                return
            copy = checked(store, tmp)
            sent = sha_file(tmp)
            n = sent[1]
            _state["phase"] = "uploading the capture store"
            d.write_file(tmp, part, to_disk=True)
            _state["phase"] = "reading the capture store's copy back"
            roll.finish(part, copy, sent)
        except BaseException:
            roll.drop()
            raise
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass
    out["capture"] = {"bytes": n, "rows": copy["rows"]}


PREPARED_KV = "training_archive.prepared_last"
PREPARED_FILES = ("normalized.sqlite", "blobs.sqlite", "raw/raw.sqlite", "curated.sqlite")


def _size_here(p: Path) -> int:
    """A database's size with what its log still holds."""
    return sum(f.stat().st_size for f in (p, p.with_name(p.name + "-wal")) if f.is_file())


def room_here(svc) -> int:
    """The room the largest copy takes that is made on the router before it goes to the archive; 0 when nothing
    is copied here. Whatever may wait (training_mirror.held) leaves it free."""
    from . import training_prep
    cfg, cap, sizes = _cfg(svc), getattr(svc, "capture", None), [0]
    if cap is None or destination(svc) is None:
        return 0
    if getattr(cfg, "archive_prepared", True):
        root = training_prep._dirs(svc)["store"]
        sizes += [_size_here(root / rel.replace("/", os.sep)) for rel in PREPARED_FILES]
    if getattr(cfg, "archive_capture", True) and (getattr(cfg, "archive_type", "folder") or "folder") == "smb" \
            and getattr(cap, "_store", None) is not None:
        sizes.append(cap._store.size_bytes())                 # a folder gets the capture store directly
    return max(sizes) + MARGIN if any(sizes) else 0


def _archive_prepared(svc, d, out: dict, vault=None) -> None:
    """The prepared store (v0.181.162): what the router keeps for good, including
    the records other machines sent.

    v0.181.297: a dated snapshot, prepared/<yyyy-mm-dd>/, every `archive_prepared_days`
    (0 = every run), never replacing an older one. The four files are copied while
    the dataset worker cannot run (training_lock.py), so they are one consistent
    moment: no raw row points at text the copied blobs file lacks. Each copy is
    checked (PRAGMA quick_check) before upload and read back after."""
    from . import training_prep
    from .training_vault import Vault
    cfg = _cfg(svc)
    days = int(getattr(cfg, "archive_prepared_days", 7) or 0)
    try:
        prev = float(svc.db.kv_get(PREPARED_KV) or 0)
    except Exception:                                             # noqa: BLE001
        prev = 0.0
    if days > 0 and prev and time.time() - prev < days * 86400:
        out["prepared"] = {"files": 0, "bytes": 0, "next": prev + days * 86400}
        return
    root = training_prep._dirs(svc)["store"]
    present = [rel for rel in PREPARED_FILES if (root / rel.replace("/", os.sep)).is_file()]
    if not present:
        return
    tmp_dir = Path(svc.capture.data_dir) / "training" / "archive-tmp"
    size, free = max(_size_here(root / rel.replace("/", os.sep)) for rel in present), training_prep._free_at(root)
    if free is not None and free < size + MARGIN:                   # before the first file: a snapshot is whole or not there
        out["errors"].append(
            f"prepared store: its largest file ({size / 1e9:.1f} GB) has to be copied on the router before it goes "
            f"to the archive, and the router has {free / 1e9:.1f} GB free")
        return
    if vault is None:
        from .training_vault import current_id
        aid, why = current_id(d, svc.db, tmp_dir)
        if not aid:
            raise OSError(why)
        vault = Vault(d, svc.db, tmp_dir, aid)
    day = time.strftime("%Y-%m-%d", time.gmtime())
    folder = f"prepared/{day}"
    if any(d.exists(f"{folder}/{rel.replace('/', '_')}") for rel in present):
        folder = f"prepared/{day}-{time.strftime('%H%M%S', time.gmtime())}"
    files, total = 0, 0
    for rel in present:
        src = root / rel.replace("/", os.sep)

        class _Store:                       # what _backup_to needs
            path = src
        tmp = tmp_dir / rel.replace("/", "_")
        try:
            _backup_to(_Store, tmp, lambda a, b: None)
            con = sqlite3.connect(tmp.resolve().as_uri() + "?mode=ro", uri=True)
            try:
                check = con.execute("PRAGMA quick_check").fetchone()[0]
            finally:
                con.close()
            if check != "ok":
                raise OSError(f"{rel}: the snapshot failed its check ({check})")
            e = vault.put_object(tmp, f"{folder}/{rel.replace('/', '_')}", "prepared",
                                 extra={"source": rel, "snapshot": folder})
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass
        files += 1
        total += e["bytes"]
    out["prepared"] = {"files": files, "bytes": total, "folder": folder}
    try:
        svc.db.kv_set(PREPARED_KV, str(time.time()))
    except Exception:                                             # noqa: BLE001
        pass


def _ds_key(src_root: Path, p: Path) -> tuple:
    """(archive path, the local file's identity) of a dataset file."""
    s = p.stat()
    rel = "datasets/" + p.relative_to(src_root).as_posix()
    return rel, f"{rel}|{s.st_size}|{int(s.st_mtime)}"


PACK_FROM = 1_000_000          # a smaller file gains nothing
PACK_LEAVES = 2_000_000_000    # free room that packing never uses up


def _packs(svc, p: Path, parts: tuple) -> bool:
    """v0.181.414: does this file go to the archive packed (.gz)? The large .jsonl files of the
    router's own dated versions, with `archive_datasets_gzip` on."""
    from . import training_prep
    return bool(getattr(_cfg(svc), "archive_datasets_gzip", False)) and p.suffix == ".jsonl" and \
        len(parts) == 4 and parts[:2] == ("router", training_prep.NAME) and parts[2][:1].isdigit() and \
        p.stat().st_size >= PACK_FROM


def _put_packed(vault, p: Path, target: str, rel: str, key: str) -> str:
    """The file as `target` (.gz). It counts as archived only after the archive's copy was read back
    and both checksums are right: the packed file's and that of what it unpacks to. '' or why it was
    not packed (no room for the temporary file): the caller copies it as it is then."""
    from .training_vault import pack
    size = p.stat().st_size
    pack_dir = vault.tmp / "pack"
    pack_dir.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(pack_dir).free
    if free < size + PACK_LEAVES:              # (it is far smaller when packed; that is not known before)
        return f"{free / 1e9:.1f} GB free here, too little to pack {p.name} first"
    tmp = pack_dir / f"{p.name}-{uuid.uuid4().hex[:8]}.gz"
    try:
        inside = pack(p, tmp)
        if inside[1] != size or _ds_key(p.parents[3], p)[1] != key:
            raise OSError("it changed while it was read")
        vault.put_object(tmp, target, "dataset", keys=[key], inside=inside, extra={
            "source": rel, "packed": "gzip", "unpacked_sha256": inside[0], "unpacked_bytes": inside[1]})
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass
    return ""


def _copy_datasets(svc, d, src: Path, vault, said: Optional[dict] = None) -> tuple:
    """v0.181.297: dataset files, each verified (sha256 read back) and listed in
    MANIFEST.jsonl; a file already on the archive is never overwritten: one that
    differs is written beside it under a dated name. Temporary folders (a build in
    progress) are skipped. (files copied, bytes)."""
    from .training_vault import read_back, sha_file
    n = b = 0
    if not src.is_dir():
        return 0, 0
    for p in sorted(src.rglob("*")):
        if not p.is_file():
            continue
        parts = p.relative_to(src).parts
        if any(x.startswith(".") for x in parts) or p.name.endswith(".part") or p.name == "LATEST":
            continue                       # a build in progress; LATEST only points at a version
        rel, key = _ds_key(src, p)
        if vault.covered_keys("dataset", [key]):
            continue                                   # this very file is verified there
        size = p.stat().st_size
        target = rel
        try:
            if _packs(svc, p, parts) and not d.exists(rel):      # (one that is there already is checked below)
                name = rel + ".gz"
                if d.exists(name):
                    name = f"{rel[:-len('.jsonl')]}.{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}-" \
                           f"{uuid.uuid4().hex[:6]}.jsonl.gz"
                why = _put_packed(vault, p, name, rel, key)
                if not why:
                    n += 1
                    b += size
                    continue
                if said is not None:
                    said["not_packed"] = why
            if d.exists(target):
                # copied before v0.181.297 (never checked), or changed since
                if d.size(target) == size:
                    lsha, ln = sha_file(p)
                    rsha, rn, _ = read_back(d, target)
                    if (lsha, ln) == (rsha, rn):
                        now = time.time()
                        vault.record({"path": target, "sha256": lsha, "bytes": ln, "kind": "dataset",
                                      "created": now, "verified_at": now, "source": rel,
                                      "router_version": vault.version,
                                      "note": "already on the archive; read back and matched"},
                                     keys=[key])
                        continue
                tag = time.strftime('%Y%m%d-%H%M%S', time.gmtime()) + "-" + uuid.uuid4().hex[:6]
                stem, dot, ext = target.rpartition(".")
                target = f"{stem}.{tag}.{ext}" if dot and "/" not in ext else f"{target}.{tag}"
            vault.put_object(p, target, "dataset", extra={"source": rel}, keys=[key])
        except Exception as e:                                    # noqa: BLE001
            raise OSError(f"{p.name}: {type(e).__name__}: {e}") from e
        n += 1
        b += size
    return n, b


def _prune_versions(svc, vault, src_root: Path) -> list:
    """Dated versions of the router's dataset beyond the newest `prep_keep_versions`
    are removed from the router once every file of them is verified on the archive
    (v0.181.297). The newest version is always kept."""
    import shutil as _sh

    from . import training_prep
    keep = max(1, int(getattr(_cfg(svc), "prep_keep_versions", 3) or 3))
    base = training_prep._dirs(svc)["out"] / training_prep.NAME
    vs = training_prep.versions(base)
    latest = training_prep.latest_dir(base)
    removed = []
    for v in vs[:-keep] if len(vs) > keep else []:
        if v == latest:
            continue
        files = [p for p in v.rglob("*") if p.is_file()]
        if files and all(vault.covered_keys("dataset", [_ds_key(src_root, p)[1]]) for p in files):
            _sh.rmtree(v, ignore_errors=True)
            removed.append(v.name)
    return removed


def run(svc) -> dict:
    """One archive pass. Never raises: what failed is in the result."""
    if not _lock.acquire(blocking=False):
        return dict(_state)
    from . import training_lock
    # v0.181.297: never beside the dataset worker; it gets its turn after this run
    if not training_lock.acquire("archive"):
        _lock.release()
        return {"ok": False, "errors": [], "state": "waiting",
                "skipped": "older archive files are being cleaned again; the archive copies before the next one"
                           if training_lock.holder() == "rewrite" else
                           "the dataset worker is running; the archive copies when it has finished"}
    out: dict = {"started": time.time(), "errors": []}
    d = None
    try:
        _state.clear()
        _state.update({"state": "running", "phase": "checking", "started": out["started"]})
        from .archive_rolling import known
        known(svc.db, last(svc))                   # before this run's own words take the place of those
        d = destination(svc)
        err = "no archive destination is set" if d is None else d.check()
        aid = ""
        if not err:
            # v0.181.297: only an initialised archive gets copies (an unmounted mount point
            # is an empty local folder and must not receive what is then trusted)
            from .training_vault import current_id
            cap0 = getattr(svc, "capture", None)
            aid, err = current_id(d, svc.db, Path(getattr(cap0, "data_dir", ".")) / "training" /
                                  "archive-tmp")
        if err:
            out["errors"].append(no_address(d, err))
        else:
            out["where"] = d.describe()
            out["archive_id"] = aid
            cfg = _cfg(svc)
            cap = getattr(svc, "capture", None)
            vault = None
            if cap is not None:
                from .training_vault import Vault
                tmp = Path(cap.data_dir) / "training" / "archive-tmp"
                vault = Vault(d, svc.db, tmp, aid)
                # what a router left that was stopped while it packed (only one copy runs at a time)
                for left in (tmp / "pack").glob("*.gz"):
                    with contextlib.suppress(OSError):
                        left.unlink()
                from .archive_rewrite import empty
                empty(svc)                         # the same of a pass over the older files
            if getattr(cfg, "archive_datasets", True) and cap is not None:
                _state["phase"] = "datasets"
                src = Path(cap.data_dir) / "training" / "datasets"
                gone = []
                try:
                    # v0.181.397: before the copy too: what is verified there already leaves
                    # also when a later file cannot be copied
                    gone = _prune_versions(svc, vault, src)
                    if gone:
                        out["datasets"] = {"files": 0, "bytes": 0, "versions_removed_locally": gone}
                    said: dict = {}
                    n, b = _copy_datasets(svc, d, src, vault, said)
                    out["datasets"] = {"files": n, "bytes": b, **said}
                    gone = gone + _prune_versions(svc, vault, src)
                    if gone:
                        out["datasets"]["versions_removed_locally"] = gone
                except OSError as e:
                    out["errors"].append(f"datasets: {no_address(d, e)}")
            if getattr(cfg, "archive_capture", True) and cap is not None and (
                    cap._store is not None or cfg.enabled):
                _state["phase"] = "capture store"
                try:
                    _archive_capture(svc, d, cap.store, out)
                except Exception as e:                            # noqa: BLE001
                    out["errors"].append(f"capture store: {type(e).__name__}: {no_address(d, e)[:200]}")
            if getattr(cfg, "archive_prepared", True) and cap is not None:
                _state["phase"] = "prepared store"
                try:
                    _archive_prepared(svc, d, out, vault)
                except Exception as e:                            # noqa: BLE001
                    out["errors"].append(f"prepared store: {type(e).__name__}: {no_address(d, e)[:200]}")
            out["free_bytes"] = d.free()
            try:
                d.write_text("ARCHIVE.json", json.dumps({**out, "finished": time.time()}, indent=1))
            except Exception as e:                                # noqa: BLE001
                out["errors"].append(f"ARCHIVE.json: {type(e).__name__}: {no_address(d, e)}")
    except Exception as e:                                        # noqa: BLE001
        out["errors"].append(failed("training archive", d, e))
    finally:
        out["finished"] = time.time()
        out["ok"] = not out["errors"]
        try:
            svc.db.kv_set(KV, json.dumps(out))
            if out["errors"]:
                svc.db.log_event("warning", "training", "training archive: " + "; ".join(
                    out["errors"])[:300])
        except Exception:                                         # noqa: BLE001
            pass
        _state.clear()
        _state.update({"state": "idle"})
        training_lock.release("archive")
        _lock.release()
    return out


def start(svc) -> dict:
    if _state.get("state") == "running":
        return dict(_state)
    threading.Thread(target=run, args=(svc,), name="foundry-training-archive", daemon=True).start()
    time.sleep(0.05)
    return dict(_state)
