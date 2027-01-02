"""Backup and restore of a whole router (Logs → Data → Backup & restore, the setup wizard,
the router installer's --restore).

A backup is ONE encrypted file (`.fbak`) holding:
  - every SQLite database in the data folder, as a consistent online copy (the main DB:
    personas, clients' usage, machines, automation settings and history; the secret store,
    whose values stay encrypted under its own passphrase);
  - the HTTPS certificate (`tls/`), so pinned slots keep trusting the router;
  - config.yaml and provider-keys.env;
  - optionally every other file in the data folder (media, training captures).

Encryption: the archive (a tar stream) is cut into 1 MiB chunks, each AES-256-GCM
encrypted under a key derived with scrypt from a backup passphrase that the person types
when making the backup. Each chunk's associated data binds the file header, the chunk
number and a last-chunk flag, so a reordered, cut or edited file fails to decrypt. The
passphrase is never stored.

Restoring stages the files under <data>/restore/pending and checks each one's sha256.
The router applies a staged restore at its next start, before it opens anything: the
current files move to <data>/restore/previous/ (one generation kept) and the backup's
files take their place. A restored secret store is locked until its own passphrase is
entered (Access → Secrets).

CLI (the router installer runs these in the container; the passphrase is read from
stdin, never from an argument):
    python -m foundry_router.backup info FILE
    python -m foundry_router.backup create FILE [--files]
    python -m foundry_router.backup restore FILE
    python -m foundry_router.backup unpack FILE NEW-FOLDER

The nightly backups (nightly.py) are files of the same kind, packed (format 2).
"""

from __future__ import annotations

import errno
import gzip
import hashlib
import io
import json
import logging
import os
import re
import secrets as _rand
import shutil
import socket
import sqlite3
import struct
import sys
import tarfile
import tempfile
import threading
import time
import zlib
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Callable, Optional

log = logging.getLogger(__name__)

MAGIC = b"FNDRBAK1\n"
FORMAT = 1
PACKED = 2                          # v0.181.434: the same, with the tar stream gzipped inside
CHUNK = 1 << 20
MIN_PASSPHRASE = 12
KDF = {"alg": "scrypt", "n": 2 ** 15, "r": 8, "p": 1}
SKIP_DIRS = {"restore", "backups", "update"}        # (update/: notes to and from the update helper)
SIDE_SUFFIXES = ("-wal", "-shm", "-journal")
CONFIG_FILES = ("config.yaml", "provider-keys.env")
MAX_HEADER = 64 * 1024
CHECK = b"foundry-router-backup-v1"
CHECK_NONCE = bytes([0xFF] * 8)


class BackupError(Exception):
    def __init__(self, message: str, code: str = "invalid", status: int = 400):
        super().__init__(message)
        self.code = code
        self.status = status


def _aead(key: bytes):
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError as e:                                     # pragma: no cover
        raise BackupError("the router image lacks the 'cryptography' package",
                          "unavailable", 503) from e
    return AESGCM(key)


def _derive(passphrase: str, salt: bytes, kdf: dict) -> bytes:
    return hashlib.scrypt(passphrase.encode("utf-8"), salt=salt, n=int(kdf["n"]),
                          r=int(kdf["r"]), p=int(kdf["p"]), dklen=32,
                          maxmem=128 * 1024 * 1024)


def _version() -> str:
    from . import __version__
    return __version__


def _vtuple(v: str) -> tuple:
    out = []
    for part in str(v or "0").split("."):
        digits = "".join(ch for ch in part if ch.isdigit())
        out.append(int(digits or 0))
    return tuple(out)


# -- encrypted stream -------------------------------------------------------------------

class _EncryptingWriter(io.RawIOBase):
    """File-like sink: buffers plaintext, writes [len][ciphertext] chunks to `out`."""

    def __init__(self, out: BinaryIO, passphrase: str, meta: dict):
        super().__init__()
        if len(passphrase or "") < MIN_PASSPHRASE:
            raise BackupError(f"the backup passphrase needs at least {MIN_PASSPHRASE} "
                              "characters", "weak_passphrase")
        salt = _rand.token_bytes(16)
        self._prefix = _rand.token_bytes(4)
        self._aes = _aead(_derive(passphrase, salt, KDF))
        # tells a wrong passphrase apart from a damaged file
        check = self._aes.encrypt(self._prefix + CHECK_NONCE, CHECK, b"check")
        header = {"format": FORMAT, "kdf": KDF, "salt": salt.hex(), "check": check.hex(),
                  "nonce_prefix": self._prefix.hex(), "chunk": CHUNK, **meta}
        hb = json.dumps(header, sort_keys=True).encode("utf-8")
        out.write(MAGIC + struct.pack(">I", len(hb)) + hb)
        self._hd = hashlib.sha256(MAGIC + hb).digest()
        self._out = out
        self._buf = bytearray()
        self._n = 0
        self._done = False

    def writable(self):
        return True

    def _emit(self, data: bytes, last: bool) -> None:
        nonce = self._prefix + struct.pack(">Q", self._n)
        ad = self._hd + struct.pack(">QB", self._n, 1 if last else 0)
        ct = self._aes.encrypt(nonce, bytes(data), ad)
        self._out.write(struct.pack(">I", len(ct)) + ct)
        self._n += 1

    def write(self, b) -> int:
        self._buf += b
        while len(self._buf) > CHUNK:
            self._emit(self._buf[:CHUNK], False)
            del self._buf[:CHUNK]
        return len(b)

    def finish(self) -> None:
        if not self._done:
            self._emit(self._buf, True)
            self._buf = bytearray()
            self._done = True


def read_header(f: BinaryIO) -> tuple[dict, bytes]:
    head = f.read(len(MAGIC))
    if head != MAGIC:
        raise BackupError("this is not a Foundry router backup (.fbak)", "not_a_backup")
    raw = f.read(4)
    if len(raw) != 4:
        raise BackupError("the backup file is cut short", "damaged")
    (n,) = struct.unpack(">I", raw)
    if n > MAX_HEADER:
        raise BackupError("the backup header is damaged", "damaged")
    hb = f.read(n)
    try:
        header = json.loads(hb)
    except ValueError as e:
        raise BackupError("the backup header is damaged", "damaged") from e
    if int(header.get("format", 0)) not in (FORMAT, PACKED):
        raise BackupError(f"backup format {header.get('format')} is not supported by this "
                          "router version", "unsupported")
    return header, hashlib.sha256(MAGIC + hb).digest()


class _DecryptingReader(io.RawIOBase):
    def __init__(self, f: BinaryIO, passphrase: str):
        super().__init__()
        self.header, self._hd = read_header(f)
        kdf = self.header.get("kdf") or {}
        if kdf.get("alg") != "scrypt" or int(kdf.get("n", 0)) > 2 ** 20:
            raise BackupError("the backup uses an unknown key derivation", "unsupported")
        self._aes = _aead(_derive(passphrase or "", bytes.fromhex(self.header["salt"]), kdf))
        self._prefix = bytes.fromhex(self.header["nonce_prefix"])
        from cryptography.exceptions import InvalidTag
        try:
            ok = self._aes.decrypt(self._prefix + CHECK_NONCE,
                                   bytes.fromhex(self.header.get("check") or ""), b"check") == CHECK
        except (InvalidTag, ValueError):
            ok = False
        if not ok:
            raise BackupError("wrong passphrase for this backup", "wrong_passphrase", 403)
        self._max = int(self.header.get("chunk", CHUNK)) + 16
        self._f = f
        self._n = 0
        self._buf = b""
        self._eof = False

    def readable(self):
        return True

    def _next(self) -> None:
        raw = self._f.read(4)
        if len(raw) != 4:
            raise BackupError("the backup file is cut short", "damaged")
        (n,) = struct.unpack(">I", raw)
        if n > self._max:
            raise BackupError("the backup file is damaged", "damaged")
        ct = self._f.read(n)
        if len(ct) != n:
            raise BackupError("the backup file is cut short", "damaged")
        nonce = self._prefix + struct.pack(">Q", self._n)
        from cryptography.exceptions import InvalidTag
        for last in (0, 1):
            try:
                self._buf += self._aes.decrypt(nonce, ct, self._hd + struct.pack(">QB", self._n, last))
                break
            except InvalidTag:
                continue
        else:
            raise BackupError("the backup file is damaged", "damaged")
        self._n += 1
        if last:
            self._eof = True
            if self._f.read(1):
                raise BackupError("the backup file has data after its end", "damaged")

    def readinto(self, b) -> int:
        while not self._buf and not self._eof:
            self._next()
        n = min(len(b), len(self._buf))
        b[:n] = self._buf[:n]
        self._buf = self._buf[n:]
        return n


def probe(f: BinaryIO, size: int, passphrase: str) -> dict:
    """The header of a backup that this passphrase opens and that is there to its end: its last
    piece is read and opened, nothing else. Raises BackupError."""
    rd = _DecryptingReader(f, passphrase)
    at, step = f.tell(), rd._max + 4
    n = max(0, size - at - 1) // step
    f.seek(at + n * step)
    rd._n = n
    rd._next()
    if not rd._eof:
        raise BackupError("the backup file is cut short", "damaged")
    return rd.header


def _opened(rd: "_DecryptingReader") -> BinaryIO:
    """The tar stream of a backup, unpacked when it was packed."""
    f = io.BufferedReader(rd, CHUNK)
    return io.BufferedReader(gzip.GzipFile(fileobj=f, mode="rb"), CHUNK) \
        if int(rd.header.get("format") or 0) == PACKED else f


# a packed file that does not unpack (its pieces opened, so it was written like that)
_UNPACK = (tarfile.TarError, EOFError, zlib.error, gzip.BadGzipFile)


# -- what goes in ------------------------------------------------------------------------

def _is_sqlite(p: Path) -> bool:
    return p.suffix in (".sqlite", ".sqlite3", ".db") and p.is_file()


def _core(rel, p: Path) -> bool:
    """What every backup holds: the databases in the data folder itself and the certificate."""
    return rel.parts[0] == "tls" or \
        (len(rel.parts) == 1 and p.suffix in (".sqlite", ".sqlite3", ".db"))


def _collect(data: Path, include_files: bool) -> list[tuple[str, Path]]:
    """(archive name, source path) for every file to back up; side files are left out."""
    out: list[tuple[str, Path]] = []
    for p in sorted(data.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(data)
        if rel.parts[0] in SKIP_DIRS or p.name.endswith(SIDE_SUFFIXES) or p.name.endswith(".tmp"):
            continue
        if include_files or _core(rel, p):
            out.append(("data/" + rel.as_posix(), p))
    return out


def _sqlite_copy(src: Path, dst: Path, pace: Optional[Callable] = None) -> None:
    """A consistent copy of a live SQLite DB (the online backup API; WAL readers allowed).

    With `pace` in pieces of 256 pages and a call after each. The reader's own transaction stays open
    meanwhile, so all pieces are of one state and a write of others does not start the copy over."""
    s = sqlite3.connect(Path(src).resolve().as_uri() + "?mode=ro", uri=True)
    try:
        d = sqlite3.connect(str(dst))
        try:
            if pace is None:
                s.backup(d)
            else:
                d.execute("PRAGMA synchronous=OFF")              # (pace does it, in small pieces)
                s.isolation_level = None
                s.execute("BEGIN")
                s.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()

                def piece(*_):
                    if pace():
                        raise pace.why
                s.backup(d, pages=256, progress=piece)
        finally:
            d.close()
    finally:
        s.close()


class _Hashing(io.RawIOBase):
    """Exactly `size` bytes of `f`, hashed: a file that grows meanwhile is cut there, one that
    got shorter is filled up with zeros (`got` says how much was the file's)."""

    def __init__(self, f: BinaryIO, size: int):
        super().__init__()
        self.f = f
        self.h = hashlib.sha256()
        self.left = size
        self.got = 0
        self.short = False

    def readable(self):
        return True

    def readinto(self, b) -> int:
        n = min(len(b), self.left)
        data = b"" if self.short else self.f.read(n)
        self.got += len(data)
        if n and not data:
            self.short, data = True, bytes(n)
        self.left -= len(data)
        self.h.update(data)
        b[:len(data)] = data
        return len(data)


def create(out: BinaryIO, passphrase: str, data: Path, config: Path,
           include_files: bool = False, note: str = "", main_db: str = "foundry.sqlite", *,
           packed: bool = False, work: Optional[Path] = None, extra: Optional[dict] = None,
           room: Callable[[int, str], None] = lambda n, what: None) -> dict:
    """Write an encrypted backup of `data` (the data folder) and `config` (config.yaml's
    folder) to `out`. Returns the manifest (names, sizes, hashes; no contents).

    With `include_files` the data folder is in use: a file that is gone when its turn comes is
    left out and named in the manifest's `gone`; one that got shorter while it was read is
    kept as far as it could be read, with `kept` bytes, and restored at that length.

    v0.181.434 (nightly.py): `packed` writes format 2 and leaves the empty pages of a database out,
    `work` is where the copies lie meanwhile, `extra` goes into the plain header, and `room` is asked
    before each piece with the bytes it writes at the most. The head says how much comes out of the file
    (`unpacked`), and it is written first: when a database had to be copied whole and is much larger than
    was reckoned, the file is begun again with the right number. So it is when a database is damaged: what is
    wrong in it stands in the head (`damaged`), for a router that knows nothing of this file but the file. The
    database is in the backup all the same."""
    data, config = Path(data), Path(config)
    meta = {"created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "router_version": _version(), "host": socket.gethostname(),
            "include_files": bool(include_files), "note": str(note or "")[:200],
            "main_db": main_db, **(extra or {}), **({"format": PACKED} if packed else {})}
    todo, whole, faults = _collect(data, include_files), set(), {}
    if packed:                          # the one most likely to begin again goes first: then little was done in vain
        todo.sort(key=lambda x: _empty(x[1]), reverse=True)
    while True:
        try:
            return _write(out, passphrase, todo, config, meta, packed, work, room, whole, faults)
        except _Again as e:
            if e.whole:
                whole.add(e.name)
                if "unpacked" in meta:
                    meta["unpacked"] += e.more
            if e.fault:
                faults[e.name] = e.fault
                meta["damaged"] = "; ".join(f"{k}: {v}" for k, v in faults.items())
            out.seek(0)
            out.truncate()


class _Again(Exception):
    """A copy is so much larger than the head of the file says, or its database is damaged and the head does not say so."""

    def __init__(self, name: str, whole: bool, more: int, fault: str):
        super().__init__(name)
        self.name, self.whole, self.more, self.fault = name, whole, more, fault


LARGER = 1 << 28                        # (less than this is covered by what must stay free)


def _empty(p: Path) -> int:
    from .update_copy import compact_size
    return max(0, _on_disk(p) - compact_size(p)) if _is_sqlite(p) else 0


def _write(out: BinaryIO, passphrase: str, todo: list, config: Path, meta: dict, packed: bool, work: Optional[Path],
           room: Callable[[int, str], None], whole: set, faults: dict) -> dict:
    enc = _EncryptingWriter(out, passphrase, meta)
    sink = gzip.GzipFile(filename="", fileobj=enc, mode="wb", compresslevel=4, mtime=0) if packed else enc
    files: list[dict] = []
    gone: list[str] = []
    with tempfile.TemporaryDirectory(prefix="fbak-", dir=work) as tmp:
        with tarfile.open(fileobj=sink, mode="w|", format=tarfile.PAX_FORMAT) as tar:
            def add(name: str, f: BinaryIO):
                ti = tarfile.TarInfo(name)
                ti.mode = 0o600
                with f:
                    st = os.fstat(f.fileno())
                    ti.size, ti.mtime = st.st_size, int(st.st_mtime)
                    room(ti.size, name)
                    hf = _Hashing(f, ti.size)
                    tar.addfile(ti, io.BufferedReader(hf))
                files.append({"path": name, "size": ti.size, "sha256": hf.h.hexdigest(),
                              **({"kept": hf.got} if hf.short else {})})
            snap = Path(tmp) / "snap.sqlite"
            for name, src in todo:
                snap.unlink(missing_ok=True)
                try:
                    if _is_sqlite(src):
                        if packed:
                            how, fault = copy_live(src, snap, room, name, name in whole)
                            more = snap.stat().st_size - (_on_disk(src) - _empty(src)) if how == "whole" and name not in whole else 0
                            if more > LARGER or fault and name not in faults:
                                raise _Again(name, how == "whole", max(0, more), fault)
                        else:
                            _sqlite_copy(src, snap)
                        f = open(snap, "rb")
                    else:
                        f = open(src, "rb")
                except (OSError, sqlite3.Error):
                    if src.exists() or _core(PurePosixPath(name).relative_to("data"), src):
                        raise
                    gone.append(name)
                    continue
                add(name, f)
            for fn in CONFIG_FILES:
                p = config / fn
                if p.is_file():
                    add("config/" + fn, open(p, "rb"))
            manifest = {"format": FORMAT, **meta, "files": files,
                        **({"gone": gone} if gone else {})}
            mb = json.dumps(manifest, indent=1).encode("utf-8")
            ti = tarfile.TarInfo("manifest.json")
            ti.size = len(mb)
            ti.mtime = int(time.time())
            tar.addfile(ti, io.BytesIO(mb))
    if sink is not enc:
        sink.close()                     # (its end; the encrypted stream stays open)
    enc.finish()
    return manifest


def _on_disk(p: Path) -> int:
    """A database as its copy can be at the most: the file and what its log still holds."""
    n = 0
    for s in ("", "-wal"):
        try:
            n += os.stat(str(p) + s).st_size
        except OSError:
            pass
    return n


class _Pace:
    """What is called again and again while a database is copied. Every STEP bytes it puts the copy on the disk
    and then rests as long as that took, so the disk never has a heap to write while the program that owns the
    database waits for it. `room` is asked at the same time: a disk that fills up meanwhile ends the copy."""
    STEP, REST = 8 << 20, 0.005       # (and it looks no more often than every REST seconds)
    SECOND = 1.0

    def __init__(self, dst: Path, room: Callable[[int, str], None], name: str):
        self.dst, self.room, self.name = str(dst), room, name
        self.at, self.looked, self.why = 0, 0.0, None

    def __call__(self, *_) -> int:
        t = time.perf_counter()
        if t - self.looked < self.REST:
            return 0
        self.looked = t
        try:
            n = os.stat(self.dst).st_size
            if n - self.at < self.STEP:
                return 0
            self.at = n
            f = os.open(self.dst, os.O_RDWR | getattr(os, "O_BINARY", 0))
            try:
                os.fsync(f)
            finally:
                os.close(f)
            self.room(0, self.name)
        except FileNotFoundError:
            return 0
        except Exception as e:                                   # noqa: BLE001 (raised where the copy ends)
            self.why = e
            return 1
        time.sleep(min(time.perf_counter() - t, 1.0))
        return 0

    def reading(self, *_) -> int:
        """The same question once a second while the copy is only read: others write on, and fill the disk."""
        t = time.perf_counter()
        if t - self.looked < self.SECOND:
            return 0
        self.looked = t
        try:
            self.room(0, self.name)
        except Exception as e:                                   # noqa: BLE001
            self.why = e
            return 1
        return 0


def _fault(con) -> str:
    """What SQLite finds wrong in a database: "" or its first words."""
    said = [str(r[0]) for r in con.execute("PRAGMA integrity_check(20)").fetchall()]
    return "" if said == ["ok"] else ("; ".join(said[:3]) or "it can not be read")[:300]


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _facts(con) -> dict:
    """What a copy must have like its original: tables, indexes, triggers and views as they were written, the
    numbers in the file's head, and per table how many rows there are and which row numbers they have (a full-text
    index finds its rows by them)."""
    out = {"all": con.execute("SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name").fetchall()}
    for k in ("user_version", "application_id", "page_size", "encoding", "auto_vacuum"):
        out[k] = con.execute(f"PRAGMA {k}").fetchone()[0]
    for kind, name, _, sql in out["all"]:
        if kind != "table" or re.match(r"\s*CREATE\s+VIRTUAL\s", str(sql), re.I):
            continue                                 # (a virtual table's rows are in tables of its own beside it)
        try:
            out["rows " + name] = con.execute("SELECT COUNT(*), MIN(rowid), MAX(rowid), SUM((rowid % 1000003) * (rowid % 1009)) "
                                              f"FROM {_q(name)}").fetchone()
        except sqlite3.OperationalError:             # WITHOUT ROWID
            out["rows " + name] = con.execute(f"SELECT COUNT(*) FROM {_q(name)}").fetchone()
    if "rows sqlite_sequence" in out:
        out["sequence"] = con.execute("SELECT * FROM sqlite_sequence ORDER BY 1").fetchall()
    return out


def _used_pages(src: Path, dst: Path, room: Callable[[int, str], None], name: str) -> Optional[str]:
    """A copy of a live database without its empty pages, which are neither read nor written: VACUUM INTO, which
    reads one state of the database in one go while others write on. It takes no lock that a writer waits for.

    `own` keeps the very state the copy was made from, so the copy is compared with that and not with a database
    that moved on. That both are the same state is known from data_version, which changes with each write of others:
    asked before `own` and after the copy's first steps. When something was written in between, both begin again, at
    once and not after the whole copy. None, and no file, when the copy is not as its original: the caller then
    copies page by page. Otherwise what is wrong in both of them, or ""."""
    from .update_copy import _other_kind
    uri = Path(src).resolve().as_uri() + "?mode=ro"
    opened: list = []

    def reader(p: str):
        opened.append(sqlite3.connect(p, uri=True, isolation_level=None, timeout=10))
        return opened[-1]
    good, pace = None, _Pace(dst, room, name)
    try:
        own, copy, look = reader(uri), reader(uri), reader(uri)
        copy.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
        if _other_kind(copy):
            return None
        for _ in range(200):
            _gone(dst)
            pace, same = _Pace(dst, room, name), []
            before = look.execute("PRAGMA data_version").fetchone()[0]
            own.execute("BEGIN")
            own.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()

            def beat() -> int:
                # (inside the copy's transaction: its state is fixed, and every 100 steps never fall into the BEGIN)
                if not same and copy.in_transaction:
                    same.append(look.execute("PRAGMA data_version").fetchone()[0] == before)
                return 1 if same == [False] else pace()
            copy.set_progress_handler(beat, 100)
            try:
                copy.execute("VACUUM INTO ?", (str(dst),))
            except sqlite3.Error as e:
                if pace.why:
                    raise pace.why from None
                if getattr(e, "sqlite_errorcode", 0) == sqlite3.SQLITE_FULL:
                    raise OSError(errno.ENOSPC, f"the disk got full while {name} was copied") from e
                if same != [False]:
                    return None
            finally:
                copy.set_progress_handler(None, 0)
            if not same:                             # so small that it was done before the first look
                same.append(look.execute("PRAGMA data_version").fetchone()[0] == before)
            if same == [True]:
                break
            own.execute("ROLLBACK")
            time.sleep(0.002)
        else:
            return None
        made = reader(Path(dst).resolve().as_uri() + "?mode=ro")
        for c in (made, own):
            c.set_progress_handler(pace.reading, 1000)
        if _facts(made) == _facts(own):
            fault = _fault(made)
            if not fault or fault == _fault(own):
                good = fault
        return good
    except sqlite3.Error:
        if pace.why:
            raise pace.why from None
        return None
    finally:
        for c in reversed(opened):
            c.close()
        if good is None:
            _gone(dst)


def _gone(p: Path) -> None:
    for s in ("", "-wal", "-shm", "-journal"):
        Path(str(p) + s).unlink(missing_ok=True)


def copy_live(src: Path, dst: Path, room: Callable[[int, str], None], name: str, whole: bool = False) -> tuple:
    """A copy of a live database: ("used", without its empty pages, or "whole"; what is wrong in the database, or "").
    One that is damaged is copied as far as it can be read: the copy is as its original. `room` is asked before, with
    the bytes it writes at the most, and while it writes and reads. `whole`: do not even try the first way."""
    from .update_copy import compact_size
    size = _on_disk(src)
    if not whole:
        room(min(size, compact_size(src)), name)
        fault = _used_pages(src, dst, room, name)
        if fault is not None:
            return "used", fault
    room(size, name)
    pace = _Pace(dst, room, name)
    _sqlite_copy(src, dst, pace)
    # (immutable: nobody else has this file, and its head asks for a log beside it)
    made = sqlite3.connect(Path(dst).resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        made.set_progress_handler(pace.reading, 1000)
        return "whole", _fault(made)
    except sqlite3.Error as e:
        if pace.why:
            raise pace.why from None
        return "whole", str(e)[:300]
    finally:
        made.close()


def pack_plain(out: BinaryIO, files: list, meta: dict) -> dict:
    """[(name, path)] as the inside of a format 2 file, not encrypted: what a PC sends to its
    router, which encrypts it as it comes (nightly_api.py)."""
    rows = []
    with gzip.GzipFile(filename="", fileobj=out, mode="wb", compresslevel=4, mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w|", format=tarfile.PAX_FORMAT) as tar:
            def add(name: str, f: BinaryIO, size: int):
                ti = tarfile.TarInfo(name)
                ti.mode, ti.size, ti.mtime = 0o600, size, int(time.time())
                hf = _Hashing(f, size)
                tar.addfile(ti, io.BufferedReader(hf))
                return hf.h.hexdigest()
            for name, path in files:
                with open(path, "rb") as f:
                    n = os.fstat(f.fileno()).st_size
                    rows.append({"path": name, "size": n, "sha256": add(name, f, n)})
            manifest = {**meta, "format": PACKED, "files": rows}
            mb = json.dumps(manifest, indent=1).encode("utf-8")
            add("manifest.json", io.BytesIO(mb), len(mb))
    return manifest


def info(f: BinaryIO) -> dict:
    """The plain header (date, router version, host, note); needs no passphrase."""
    header, _ = read_header(f)
    return {k: header.get(k) for k in ("created", "router_version", "host", "include_files", "note")}


# -- restore -----------------------------------------------------------------------------

def _safe_name(name: str) -> PurePosixPath:
    p = PurePosixPath(name)
    if p.is_absolute() or ".." in p.parts or not p.parts:
        raise BackupError(f"unsafe path in the backup: {name!r}", "damaged")
    if p.parts[0] == "config":
        if len(p.parts) != 2 or p.parts[1] not in CONFIG_FILES:
            raise BackupError(f"unexpected file in the backup: {name!r}", "damaged")
    elif p.parts[0] == "data":
        if len(p.parts) < 2 or p.parts[1] in SKIP_DIRS:
            raise BackupError(f"unexpected file in the backup: {name!r}", "damaged")
    elif name != "manifest.json":
        raise BackupError(f"unexpected file in the backup: {name!r}", "damaged")
    return p


def pending_dir(data: Path) -> Path:
    return Path(data) / "restore" / "pending"


SPARE = 1 << 30                     # what stays free beside a restore


def _room_for(data: Path, header: dict, times: int) -> None:
    """A packed file says how large it gets. A restore writes it out and then copies it in place."""
    n = header.get("unpacked")
    if not isinstance(n, int) or n <= 0:
        return
    at = data if data.is_dir() else data.parent
    free, need = shutil.disk_usage(at).free, n * times + SPARE
    if free < need:
        raise BackupError(f"opening this backup needs {need / 1e9:.1f} GB free and {free / 1e9:.1f} GB "
                          "is free: make room first", "no_room", 507)


def stage(f: BinaryIO, passphrase: str, data: Path, times: int = 2) -> dict:
    """Decrypt and check a backup into <data>/restore/pending. Applied at the next start."""
    data = Path(data)
    rd = _DecryptingReader(f, passphrase)
    if rd.header.get("kind", "router") != "router":
        raise BackupError("this file holds a coordinator's database, not a router: open it with "
                          "python -m foundry_router.backup unpack FILE NEW-FOLDER", "other_kind")
    bv = rd.header.get("router_version") or "0"
    if _vtuple(bv) > _vtuple(_version()):
        raise BackupError(f"this backup is from router v{bv}, newer than this router "
                          f"(v{_version()}): upgrade the router first", "newer_backup", 409)
    _room_for(data, rd.header, times)
    root = Path(data) / "restore"
    work = root / "incoming"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    got: dict[str, str] = {}
    manifest: Optional[dict] = None
    try:
        inside = _opened(rd)
        with tarfile.open(fileobj=inside, mode="r|") as tar:
            for m in tar:
                p = _safe_name(m.name)
                if not m.isfile():
                    raise BackupError(f"unexpected entry in the backup: {m.name!r}", "damaged")
                src = tar.extractfile(m)
                if m.name == "manifest.json":
                    manifest = json.loads(src.read(MAX_HEADER * 64))
                    continue
                dst = work.joinpath(*p.parts)
                dst.parent.mkdir(parents=True, exist_ok=True)
                h = hashlib.sha256()
                fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "wb") as out:
                    while True:
                        chunk = src.read(CHUNK)
                        if not chunk:
                            break
                        h.update(chunk)
                        out.write(chunk)
                got[m.name] = h.hexdigest()
            # read to the last chunk, so a file cut after the tar's end is caught too
            while inside.read(CHUNK):
                pass
            while rd.read(CHUNK):
                pass
        if not manifest:
            raise BackupError("the backup has no manifest", "damaged")
        want = {x["path"]: x["sha256"] for x in manifest.get("files") or []}
        if want != got:
            raise BackupError("the backup's files do not match its manifest", "damaged")
        for x in manifest.get("files") or []:
            if "kept" in x:                  # it got shorter while the backup was made
                os.truncate(work.joinpath(*PurePosixPath(x["path"]).parts), int(x["kept"]))
        main = "data/" + str(manifest.get("main_db") or "foundry.sqlite")
        if main not in got:
            raise BackupError(f"the backup has no main database ({main})", "damaged")
        for name in got:
            if name.endswith(".sqlite"):
                c = sqlite3.connect(str(work.joinpath(*PurePosixPath(name).parts)))
                try:
                    ok = c.execute("PRAGMA quick_check").fetchone()[0]
                finally:
                    c.close()
                if ok != "ok":
                    raise BackupError(f"{name} in the backup is damaged ({ok})", "damaged")
        (work / "READY").write_text(json.dumps(manifest), encoding="utf-8")
        pend = pending_dir(data)
        shutil.rmtree(pend, ignore_errors=True)
        os.replace(work, pend)
    except _UNPACK as e:
        shutil.rmtree(work, ignore_errors=True)
        raise BackupError(f"the backup file is damaged ({e})", "damaged") from e
    except BaseException:
        shutil.rmtree(work, ignore_errors=True)
        raise
    return summary(manifest)


def unpack(f: BinaryIO, passphrase: str, folder: Path, most: int = 0, damaged: bool = False) -> dict:
    """Any backup into a new or an empty folder, each file checked. Nothing is ever written over. With `most` it stops
    when more bytes come out than that. `damaged`: the sender said that his database is, so that is no reason to stop."""
    folder = Path(folder)
    if folder.exists() and (not folder.is_dir() or any(folder.iterdir())):
        raise BackupError(f"{folder} is not empty: name a new folder", "not_empty")
    rd = _DecryptingReader(f, passphrase)
    made = not folder.exists()
    folder.mkdir(parents=True, exist_ok=True)
    try:
        _room_for(folder, rd.header, 1)
        got, manifest, wrote = {}, None, 0
        inside = _opened(rd)
        with tarfile.open(fileobj=inside, mode="r|") as tar:
            for m in tar:
                p = PurePosixPath(m.name)
                if not m.isfile() or p.is_absolute() or not p.parts or ".." in p.parts or "\\" in m.name or ":" in m.name:
                    raise BackupError(f"unsafe entry in the backup: {m.name!r}", "damaged")
                src = tar.extractfile(m)
                if m.name == "manifest.json":
                    manifest = json.loads(src.read(MAX_HEADER * 64))
                    continue
                dst = folder.joinpath(*p.parts)
                dst.parent.mkdir(parents=True, exist_ok=True)
                h = hashlib.sha256()
                with os.fdopen(os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600), "wb") as out:
                    while chunk := src.read(CHUNK):
                        wrote += len(chunk)
                        if most and wrote > most:
                            raise BackupError("more comes out of it than it says", "damaged")
                        h.update(chunk)
                        out.write(chunk)
                got[m.name] = h.hexdigest()
            while inside.read(CHUNK):
                pass
            while rd.read(CHUNK):
                pass
        if not manifest or {x["path"]: x["sha256"] for x in manifest.get("files") or []} != got:
            raise BackupError("the backup's files do not match its manifest", "damaged")
        for name in got:
            p = folder.joinpath(*PurePosixPath(name).parts)
            if _is_sqlite(p) and not damaged:
                c = sqlite3.connect(str(p))
                try:
                    ok = c.execute("PRAGMA quick_check(1)").fetchone()[0]
                finally:
                    c.close()
                if ok != "ok":
                    raise BackupError(f"{name} in the backup is damaged ({ok})", "damaged")
        return manifest
    except BaseException as e:
        for p in folder.iterdir():
            shutil.rmtree(p, ignore_errors=True) if p.is_dir() else p.unlink(missing_ok=True)
        if made:
            folder.rmdir()
        if isinstance(e, (*_UNPACK, sqlite3.DatabaseError)):
            raise BackupError(f"the backup file is damaged ({e})", "damaged") from e
        raise


def summary(manifest: dict) -> dict:
    files = manifest.get("files") or []
    return {"created": manifest.get("created"), "router_version": manifest.get("router_version"),
            "host": manifest.get("host"), "note": manifest.get("note"),
            "files": len(files), "bytes": sum(int(x.get("size") or 0) for x in files),
            "gone": len(manifest.get("gone") or []),
            "cut_short": sum(1 for x in files if "kept" in x),
            "has_secret_store": any(x["path"] == "data/secrets.sqlite" for x in files),
            "has_provider_keys": any(x["path"] == "config/provider-keys.env" for x in files)}


def _changed(manifest: dict) -> str:
    s = summary(manifest)
    return "".join(f", {s[k]} {words}" for k, words in (
        ("gone", "deleted before their turn and left out"),
        ("cut_short", "got shorter while they were read")) if s[k])


def staged(data: Path) -> Optional[dict]:
    p = pending_dir(data) / "READY"
    if not p.is_file():
        return None
    try:
        return summary(json.loads(p.read_text(encoding="utf-8")))
    except ValueError:
        return None


# v0.181.426: who is an admin in the backup and is none now comes back as an ordinary user, unless an
# admin who signed in names them here; a project that changed hands since stays with its owner of now,
# unless they name it. It goes with the staged restore
def _keep_file(data: Path, what: str = "ADMINS") -> Path:
    return pending_dir(data) / f"KEEP_{what}"


def keep_admins(data: Path, what: str = "ADMINS") -> list:
    try:
        v = json.loads(_keep_file(Path(data), what).read_text(encoding="utf-8"))
        return [str(n) for n in v] if isinstance(v, list) else []
    except (OSError, ValueError):
        return []


def admins_again(data: Path, db_file: Path, config_file: Path) -> dict:
    """{names, kept, needed, projects, text} of the staged restore, against the files that stand now."""
    from . import access_kept
    pend = pending_dir(Path(data))
    try:
        main = str(json.loads((pend / "READY").read_text(encoding="utf-8")).get("main_db") or "foundry.sqlite")
        was = access_kept.read(db_file, config_file)
        a = access_kept.staged_admins(pend / "data" / main, was, keep_admins(data))
        projects = access_kept.staged_projects(pend / "data" / main, was, keep_admins(data, "PROJECTS"))
        return {**a, "text": access_kept.admins_text(a), "projects": projects}
    except Exception as e:                                       # noqa: BLE001
        return {"names": [], "kept": [], "needed": False, "shut": [], "projects": [],
                "text": f"Who is an admin and whose the projects are in this backup could not be read ({type(e).__name__})."}


class RestoreStuck(SystemExit):
    """The replaced files could not be put back. The router must not start: it would make new,
    empty databases in their place."""


# <data>/restore/phase.json says how far a restore came, so a power cut or a kill at any point is
# undone or finished at the next start (v0.181.372). Before, that start deleted `previous`, which
# then held the only copy of the replaced databases.
#   aside    the current files move to `previous`. A file is in one place, or whole in both:
#            undo moves back what is not in its own place
#   placing  the backup's files are copied in. Undo deletes them, then goes on as `aside`
#   done     everything is in place: only the staged copy is left to delete
MAX_TRIES = 3


def _phase_file(data: Path) -> Path:
    return data / "restore" / "phase.json"


def _sync(path: Path) -> None:
    """Onto the disk before the next step is recorded."""
    try:
        fd = os.open(path, os.O_RDWR | getattr(os, "O_BINARY", 0))
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _set_phase(data: Path, st: dict, phase: str) -> None:
    st["phase"] = phase
    tmp = _phase_file(data).with_suffix(".tmp")
    tmp.write_text(json.dumps(st), encoding="utf-8")
    _sync(tmp)
    os.replace(tmp, _phase_file(data))


def _move(src: Path, dst: Path) -> None:
    """Move a file or folder; `dst` never exists half written, also from one disk to another."""
    try:
        os.replace(src, dst)
        return
    except OSError:
        if not src.exists():
            raise
    part = dst.with_name(dst.name + ".part")
    if src.is_dir():
        shutil.rmtree(part, ignore_errors=True)
        shutil.copytree(src, part)
    else:
        shutil.copy2(src, part)
        _sync(part)
    os.replace(part, dst)
    if src.is_dir():
        shutil.rmtree(src)
    else:
        src.unlink()


def _undo(data: Path, config: Path, st: dict) -> None:
    """Put the replaced files back. Safe to run again when it was cut off itself."""
    prev = data / "restore" / "previous"
    if st["phase"] == "placing":
        for name in st["trees"]:
            if (data / name).is_dir():
                shutil.rmtree(data / name)
        for name in st["files"]:
            p = PurePosixPath(name).parts
            if p[0] == "config" or len(p) == 2:
                (config if p[0] == "config" else data).joinpath(*p[1:]).unlink(missing_ok=True)
        _set_phase(data, st, "aside")
    for home, kept in ((data, prev / "data"), (config, prev / "config")):
        for p in sorted(kept.iterdir()) if kept.is_dir() else []:
            if not p.name.endswith(".part") and not (home / p.name).exists():
                home.mkdir(parents=True, exist_ok=True)
                _move(p, home / p.name)
    _phase_file(data).unlink(missing_ok=True)


def _finish(data: Path) -> None:
    shutil.rmtree(pending_dir(data), ignore_errors=True)
    if (pending_dir(data) / "READY").is_file():
        os.replace(pending_dir(data) / "READY", pending_dir(data) / "APPLIED")
    _phase_file(data).unlink(missing_ok=True)


def _stuck(data: Path, e: BaseException) -> RestoreStuck:
    log.exception("the replaced files could not be put back")
    return RestoreStuck(
        f"foundry-router: a restore did not finish, and the files it replaced could not be put "
        f"back ({type(e).__name__}: {e}). They are in {data / 'restore' / 'previous'}. The router "
        "does not start until this works: free disk space or fix the folder's rights, then start "
        "it again.")


def _give_up(pend: Path, why: str) -> None:
    """The staged restore is not tried again at the next start."""
    try:
        os.replace(pend / "READY", pend / "FAILED")
        (pend / "FAILED.txt").write_text(why + "\n", encoding="utf-8")
    except OSError:
        pass


def _continue(data: Path, config: Path) -> tuple[int, Optional[dict]]:
    """An attempt that ended without its last step: finished (its manifest is returned) or
    undone. How often this restore was tried already comes first."""
    pf = _phase_file(data)
    if not pf.is_file():
        return 0, None
    try:
        st = json.loads(pf.read_text(encoding="utf-8"))
        if st["phase"] == "done":
            _finish(data)
            return 0, st["manifest"]
        log.warning("a restore was cut off while its files were being put in place: undoing it")
        _undo(data, config, st)
    except (OSError, ValueError, KeyError) as e:
        raise _stuck(data, e) from e
    return int(st.get("tries") or 1), None


def before_restore(data: Path, db_file: Path, config_file: Path) -> tuple:
    """(what a staged restore must not loosen, whether it was noted at an earlier start). Noted
    on the disk before the files change, so a start that is cut off right after the restore
    leaves it to the next one."""
    from . import self_update, update_box, usage_stop
    note = Path(data) / "restore" / "before.json"
    try:
        v = json.loads(note.read_text(encoding="utf-8"))
        return {"stops": [(str(k), x) for k, x in v["stops"]], "by_itself": tuple(v["by_itself"]),
                "paid": v.get("paid") is True, "keep_admins": list(v.get("keep_admins") or []),
                "keep_projects": list(v.get("keep_projects") or [])}, True
    except (OSError, ValueError, KeyError, TypeError):
        pass
    if not pending_dir(Path(data)).is_dir():
        return {"stops": [], "by_itself": (False, ""), "paid": False, "keep_admins": [], "keep_projects": []}, False
    out = {"stops": usage_stop.read_kept(db_file), "by_itself": self_update.by_itself(config_file),
           "paid": usage_stop.paid_allowed(config_file), "keep_admins": keep_admins(data),
           "keep_projects": keep_admins(data, "PROJECTS")}
    try:
        update_box._write(note, json.dumps(out).encode())
    except OSError:
        log.exception("what was before the restore could not be noted")
    return out, False


def before_restore_done(data: Path) -> None:
    (Path(data) / "restore" / "before.json").unlink(missing_ok=True)


def apply_pending(data: Path, config: Path) -> Optional[dict]:
    """Put a staged restore in place. Call before the config or any DB is opened.
    The replaced files go to <data>/restore/previous/ (the generation before is removed).
    All or nothing: if any step fails, the current files are put back, the staged restore
    is marked FAILED (not retried at every start) and the error is raised. An attempt that a
    power cut or a kill ended is undone at the next start and tried again, MAX_TRIES in all."""
    data, config = Path(data), Path(config)
    _sweep(data, 0)
    pend = pending_dir(data)
    tries, done = _continue(data, config)
    if done:
        return _applied(done, data)
    ready = pend / "READY"
    if not ready.is_file():
        return None
    if tries >= MAX_TRIES:
        _give_up(pend, f"cut off {tries} times")
        log.error("the restore was cut off %d times: it is not tried again, and the router goes "
                  "on with its own files", tries)
        return None
    manifest = json.loads(ready.read_text(encoding="utf-8"))
    prev = data / "restore" / "previous"
    shutil.rmtree(prev, ignore_errors=True)
    (prev / "data").mkdir(parents=True)
    (prev / "config").mkdir(parents=True)
    # the current state to move aside: every top-level DB (+ side files), tls/, the file
    # trees the backup restores, and the config files
    files = [x["path"] for x in manifest.get("files") or []]
    trees = {PurePosixPath(x).parts[1] for x in files
             if x.startswith("data/") and len(PurePosixPath(x).parts) > 2} | {"tls"}
    tops = {PurePosixPath(x).parts[1] for x in files
            if x.startswith("data/") and len(PurePosixPath(x).parts) == 2}
    st = {"tries": tries + 1, "files": files, "trees": sorted(trees), "manifest": manifest}
    try:
        _set_phase(data, st, "aside")
        for p in sorted(data.iterdir()):
            if p.name in SKIP_DIRS:
                continue
            top_db = p.is_file() and (p.suffix in (".sqlite", ".sqlite3", ".db")
                                      or any(p.name.endswith(x) for x in SIDE_SUFFIXES))
            # a top-level file the backup brings (include_files) is moved aside too: before,
            # it was written over, and a failed restore deleted it
            if top_db or (p.is_dir() and p.name in trees) or p.name in tops:
                _move(p, prev / "data" / p.name)
        for fn in CONFIG_FILES:
            if (config / fn).exists():
                _move(config / fn, prev / "config" / fn)
        _set_phase(data, st, "placing")
        for name in files:
            parts = PurePosixPath(name).parts
            dst = (config if parts[0] == "config" else data).joinpath(*parts[1:])
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(pend.joinpath(*parts), dst)
            try:                         # the router's own: keys, the TLS key, everybody's data
                os.chmod(dst, 0o600)
                if len(parts) > 2:
                    os.chmod(dst.parent, 0o700)
            except OSError:
                pass
            _sync(dst)
        _set_phase(data, st, "done")
    except BaseException as e:
        try:
            if _phase_file(data).is_file():
                _undo(data, config, st)
        except (OSError, ValueError, KeyError) as e2:
            raise _stuck(data, e2) from e
        _give_up(pend, f"{type(e).__name__}: {e}")
        raise
    _finish(data)
    return _applied(manifest, data)


def _applied(manifest: dict, data: Path) -> dict:
    log.warning("restored the router from a backup made %s on %s (router v%s); the replaced "
                "files are in %s", manifest.get("created"), manifest.get("host"),
                manifest.get("router_version"), data / "restore" / "previous")
    return summary(manifest)


# -- admin API ---------------------------------------------------------------------------

from fastapi import APIRouter, Request                                    # noqa: E402
from fastapi.responses import FileResponse, JSONResponse                   # noqa: E402
from starlette.background import BackgroundTask                            # noqa: E402

router = APIRouter()
A = "/admin/api/backup"
_downloads: dict[str, tuple[Path, float]] = {}
_making: set = set()                 # backups being written now
_dl_lock = threading.Lock()
DOWNLOAD_TTL = 600


def download_dir(data: Path) -> Path:
    """Backups made for a download, and nothing else: <data>/backups itself holds the ones a
    person made there with the command line."""
    return Path(data) / "backups" / "download"


def _svc(request: Request):
    return request.app.state.services


def _paths(svc) -> tuple[Path, Path]:
    return Path(svc.db.path).parent, Path(svc.config_store.path).parent


def _err(e: BackupError) -> JSONResponse:
    return JSONResponse({"error": {"message": str(e), "code": e.code}}, status_code=e.status,
                        headers={"Cache-Control": "no-store"})


def _sweep(data: Path, ttl: float = DOWNLOAD_TTL) -> None:
    """Delete the backups nobody can download any more: the expired ones, and those a stopped
    router left behind (their links are gone)."""
    now = time.time()
    with _dl_lock:
        for k, (_p, exp) in list(_downloads.items()):
            if exp < now:
                _downloads.pop(k, None)
        keep = _making | {p for p, _exp in _downloads.values()}
        for p in download_dir(data).glob("*.fbak"):
            try:
                if p not in keep and p.stat().st_mtime < now - ttl:
                    p.unlink()
            except OSError:
                continue                 # still being sent (Windows): the next sweep


async def _admins_now(svc, data: Path) -> dict:
    import asyncio
    return await asyncio.to_thread(admins_again, data, Path(svc.db.path), Path(svc.config_store.path))


@router.get(A)
async def backup_status(request: Request):
    svc = _svc(request)
    data, _ = _paths(svc)
    _sweep(data)
    st = staged(data)
    return {"staged": st, "admins": await _admins_now(svc, data) if st else None, "min_passphrase": MIN_PASSPHRASE,
            "restored": getattr(svc, "restored_from", None), "version": _version()}


def under_way() -> bool:
    """Is a backup being written right now? (self_update.py waits for it)"""
    return bool(_making)


@router.post(A)
async def make_backup(request: Request):
    """{passphrase, include_files?, note?} -> {download: url}. The file is made now and can
    be downloaded once within 10 minutes."""
    import asyncio
    from .secrets_api import _need_transport
    from .secret_store import SecretStoreError
    svc = _svc(request)
    try:
        _need_transport(request)
    except SecretStoreError as e:
        return JSONResponse({"error": {"message": str(e), "code": e.code}}, status_code=e.status)
    try:
        body = await request.json()
    except Exception:                                            # noqa: BLE001
        body = {}
    data, config = _paths(svc)
    out_dir = download_dir(data)
    out_dir.mkdir(parents=True, exist_ok=True)
    _sweep(data)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    host = "".join(ch for ch in socket.gethostname() if ch.isalnum() or ch in "-_")[:40] or "router"
    path = out_dir / f"foundry-router-{host}-{stamp}.fbak"

    def run():
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as out:
            return create(out, str(body.get("passphrase") or ""), data, config,
                          include_files=bool(body.get("include_files")), note=body.get("note") or "",
                          main_db=Path(svc.db.path).name)
    _making.add(path)
    try:
        manifest = await asyncio.to_thread(run)
        token = _rand.token_urlsafe(18)
        with _dl_lock:
            _downloads[token] = (path, time.time() + DOWNLOAD_TTL)
    except BackupError as e:
        path.unlink(missing_ok=True)
        return _err(e)
    except Exception:
        path.unlink(missing_ok=True)
        raise
    finally:
        _making.discard(path)
    timer = threading.Timer(DOWNLOAD_TTL + 5, _sweep, args=(data,))
    timer.daemon = True
    timer.start()
    svc.db.log_event("info", "backup", f"backup made ({len(manifest['files'])} files, "
                     f"{path.stat().st_size} bytes{_changed(manifest)})")
    return {"ok": True, "download": f"{A}/download/{token}", "name": path.name,
            "bytes": path.stat().st_size, **summary(manifest)}


@router.get(A + "/download/{token}")
async def download_backup(request: Request, token: str):
    _sweep(_paths(_svc(request))[0])
    with _dl_lock:
        item = _downloads.pop(token, None)
    if not item:
        return JSONResponse({"error": "this download link was used or has expired: make the "
                                      "backup again"}, status_code=404)
    path = item[0]
    return FileResponse(path, media_type="application/octet-stream", filename=path.name,
                        headers={"Cache-Control": "no-store"},
                        background=BackgroundTask(lambda: path.unlink(missing_ok=True)))


def _upload_path(svc) -> Path:
    data, _ = _paths(svc)
    return data / "restore" / "upload.fbak"


@router.post(A + "/restore/upload")
async def upload_backup(request: Request):
    """The raw .fbak as the request body. Answers its plain header (no passphrase yet)."""
    svc = _svc(request)
    dst = _upload_path(svc)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(".part")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as out:
        async for chunk in request.stream():
            out.write(chunk)
    try:
        with open(tmp, "rb") as f:
            head = info(f)
    except BackupError as e:
        tmp.unlink(missing_ok=True)
        return _err(e)
    os.replace(tmp, dst)
    return {"ok": True, "backup": head, "bytes": dst.stat().st_size, "version": _version()}


@router.post(A + "/restore")
async def restore_backup(request: Request):
    """{passphrase} -> decrypts and checks the uploaded backup and stages it. The router
    applies it when it restarts (the UI restarts it next)."""
    import asyncio
    from .secrets_api import _need_transport
    from .secret_store import SecretStoreError
    svc = _svc(request)
    from .usage_stop import the_owner, who_may
    ug = svc.usage_guard                 # (owner_cutoffs: also of backends that are gone)
    who = who_may(svc.config_store.config)
    had = getattr(getattr(svc.pool, "plan_models", None), "had", "")       # v0.181.406: connections.py
    limits = bool(ug.stops() or ug.plans() or ug.owner_cutoffs() or had)  # v0.181.403: it brings old ones back
    # v0.181.404: and the keys, the users and the settings of then, so whoever has an owner asks
    # them. A page that is open to everyone (a new router) has none.
    if (limits or who["code"] != "protect_first") and not the_owner():
        what = "the subscriptions' old limits" if limits else "the keys and settings of then"
        return JSONResponse({"error": f"it brings {what} back: {who['need']}", "code": who["code"]},
                            status_code=403)
    try:
        _need_transport(request)
    except SecretStoreError as e:
        return JSONResponse({"error": {"message": str(e), "code": e.code}}, status_code=e.status)
    try:
        body = await request.json()
    except Exception:                                            # noqa: BLE001
        body = {}
    src = _upload_path(svc)
    if not src.is_file():
        return JSONResponse({"error": "upload the backup file first"}, status_code=400)
    data, _ = _paths(svc)

    def run():
        with open(src, "rb") as f:
            return stage(f, str(body.get("passphrase") or ""), data)
    try:
        s = await asyncio.to_thread(run)
    except BackupError as e:
        return _err(e)
    src.unlink(missing_ok=True)
    svc.db.log_event("warning", "backup", f"a restore from the backup made {s['created']} on "
                     f"{s['host']} is staged: applied at the next router start")
    return {"ok": True, "staged": s, "admins": await _admins_now(svc, data)}


@router.post(A + "/restore/admins")
async def restore_admins(request: Request):
    """{keep: [names], projects: [ids]}: who of the staged restore's former admins is an admin again, and
    which projects go back to their owner of then. Only an admin who signed in; all others come back as
    ordinary users, and every other project stays with its owner of now."""
    svc = _svc(request)
    from .usage_stop import the_owner, who_may
    if not the_owner():
        who = who_may(svc.config_store.config)
        return JSONResponse({"error": f"who is an admin after the restore: {who['need']}", "code": who["code"]},
                            status_code=403)
    try:
        body = await request.json()
        keep, projects = body["keep"], body.get("projects")
    except (ValueError, KeyError, TypeError, AttributeError):
        keep = projects = None
    data, _ = _paths(svc)
    if staged(data) is None:
        return JSONResponse({"error": "no restore is waiting"}, status_code=409)
    a = await _admins_now(svc, data)
    if not isinstance(keep, list) or not all(isinstance(n, str) for n in keep) \
            or set(keep) - {*a["names"], *a["kept"]}:
        return JSONResponse({"error": "keep is a list of the names this restore shows"}, status_code=400)
    if projects is not None and (not isinstance(projects, list) or not all(isinstance(p, str) for p in projects)
                                 or set(projects) - {x["project"] for x in a["projects"] if not x["only"]}):
        return JSONResponse({"error": "projects is a list of the projects this restore shows"}, status_code=400)
    if projects is not None:
        _keep_file(data, "PROJECTS").write_text(json.dumps(sorted(set(projects))), encoding="utf-8")
        svc.db.log_event("warning", "backup", f"{the_owner()}: after the restore back to their owner of then: "
                         f"{', '.join(projects) or 'no project'}")
    _keep_file(data).write_text(json.dumps(sorted(set(keep))), encoding="utf-8")
    svc.db.log_event("warning", "backup", f"{the_owner()}: after the restore admins again: {', '.join(keep) or 'nobody more'}")
    return {"ok": True, "admins": await _admins_now(svc, data)}


@router.delete(A + "/restore")
async def cancel_restore(request: Request):
    svc = _svc(request)
    data, _ = _paths(svc)
    shutil.rmtree(pending_dir(data), ignore_errors=True)
    _upload_path(svc).unlink(missing_ok=True)
    return {"ok": True}


# -- CLI ---------------------------------------------------------------------------------

def _read_passphrase(prompt: str) -> str:
    if sys.stdin.isatty():
        import getpass
        return getpass.getpass(prompt)
    return sys.stdin.readline().rstrip("\r\n")


def main(argv: Optional[list] = None) -> int:
    import argparse
    from .config import config_path, data_dir
    ap = argparse.ArgumentParser(prog="python -m foundry_router.backup")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("info").add_argument("file")
    c = sub.add_parser("create")
    c.add_argument("file")
    c.add_argument("--files", action="store_true", help="also media and training files")
    r = sub.add_parser("restore", help="stage a restore; applied when the router starts")
    r.add_argument("file")
    u = sub.add_parser("unpack", help="open a backup into a new folder; changes nothing else")
    u.add_argument("file")
    u.add_argument("folder")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "unpack":
            pw = _read_passphrase("backup passphrase: ")
            with open(a.file, "rb") as f:
                m = unpack(f, pw, Path(a.folder))
            print(f"unpacked and checked: {len(m['files'])} files of the backup made {m.get('created')} in {a.folder}")
            return 0
        if a.cmd == "info":
            with open(a.file, "rb") as f:
                print(json.dumps(info(f), indent=1))
            return 0
        if a.cmd == "create":
            pw = _read_passphrase("backup passphrase: ")
            fd = os.open(a.file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as out:
                m = create(out, pw, data_dir(), config_path().parent, include_files=a.files)
            print(f"backup written: {a.file} ({len(m['files'])} files{_changed(m)})")
            return 0
        pw = _read_passphrase("backup passphrase: ")
        with open(a.file, "rb") as f:
            s = stage(f, pw, data_dir())
        again = admins_again(data_dir(), data_dir() / "foundry.sqlite", config_path())
        print(f"restore staged: the backup made {s['created']} on {s['host']} "
              f"(router v{s['router_version']}, {s['files']} files). "
              "It is applied when the router starts.")
        if again["text"] or again["projects"]:
            print("Before it is put in place:")
            for x in [again["text"], *(p["text"] for p in again["projects"])]:
                if x:
                    print("  " + x)
            print("  To choose otherwise, restore on the router's page instead (Logs -> Data).")
        return 0
    except BackupError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
