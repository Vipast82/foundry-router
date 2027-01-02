"""Counts what the cleaning of training data (redact.py) would take out of what is stored.

    python -m foundry_training.cleaning_count --router      on the router, inside its container
    python -m foundry_training.cleaning_count --pc          on the PC

It reads and counts, nothing else: databases are opened read-only, nothing is copied, changed or
sent, and no value, part of a value or length of one is ever shown or stored. The one file it
writes is its progress file: numbers, names of places and the row reached. docs/CLEANING_COUNT.md
says how to read the result."""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import logging
import os
import re
import signal
import sqlite3
import sys
import time
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Optional

from .redact import EMAIL, Findings, Redactor, everyday

STATE = "cleaning-count.json"
VERSION = 2                       # of the progress file
WHOLE = 64_000_000                # a file that is one JSON value is read whole up to here
PIECE_BYTES, PIECE_S = 2_000_000, 0.25
ROWS = 2000                       # of small rows in one piece
PART_S = 120.0                    # a place is closed this often: what was counted until then is kept
MOST_KEPT = 2_000_000             # different ones told apart at once, in memory
TEXT = {".jsonl", ".json", ".log", ".txt", ".csv", ".md", ".out", ".err", ".ndjson"}
DB = {".sqlite", ".db", ".sqlite3"}
# what holds secrets because that is what it is for
ON_PURPOSE = {"secrets.sqlite", "secrets.json", "provider-keys.env", "config.yaml", "client.toml"}
ON_PURPOSE_TABLES = {"kv", "sqlite_sequence", "sqlite_stat1", "sqlite_stat4"}
# what a search index keeps for itself; its `_content` is a text like any other
INDEX = ("_data", "_idx", "_docsize", "_config", "_segments", "_segdir", "_stat", "_node", "_parent", "_rowid")
DATES = ("ts", "timestamp", "created_ts", "ingested_ts", "created_at", "started_ts", "started_at",
         "opened_ts", "updated_ts", "updated_at", "last_updated", "last_ts", "first_seen", "time")


def rules() -> str:
    """Which cleaning this is: a place counted with another one is counted again."""
    from . import redact
    return hashlib.sha256(Path(redact.__file__).read_bytes()).hexdigest()[:12]


# ---- is it a real one

_TEST_WORDS = re.compile(r"(?i)example|test|dummy|fake|sample|changeme|placeholder|secret|passw|hunter|"
                         r"foo|bar\b|lorem|redacted|your|todo|xxx|\.\.\.|abcdef|123456|made.?up|mock|demo")
_CODE = re.compile(r"[()\[\]{}<>;]|^\$|=\w|^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+$|^[./\\]|^[A-Za-z]:[\\/]")
_TEST_MAIL = re.compile(r"(?i)@(?:.*\.)?(?:example|test|invalid|localhost|local)(?:\.\w+)?$|noreply|no-reply")


def made_up(v: str, kind: str = "") -> bool:
    """A test key, an example, a placeholder or a piece of code, as far as its form tells."""
    if kind == "email":
        return bool(_TEST_MAIL.search(v)) or bool(_TEST_WORDS.search(v.split("@")[0]))
    if kind == "private-key":
        return len(v) < 100 or "..." in v
    if kind == "known-secret":
        return False
    return bool(_TEST_WORDS.search(v) or _CODE.search(v)) or len(set(v)) <= max(4, min(8, len(v) // 4)) \
        or v.isalpha() and (v.islower() or v.istitle() or len(v) < 12) or v.isdigit() and len(v) < 6


# ---- counting

class Tally(Findings):
    """What one part of a place held. A value is hashed with the salt of this process and
    forgotten."""

    def __init__(self, salt: bytes, seen: dict, names: dict, hashes: dict):
        super().__init__()
        self.salt, self.seen, self.names, self.hashes = salt, seen, names, hashes
        self.kinds_: dict = {}         # kind -> [pieces, different real, different made up, real pieces, oldest, newest]
        self.named: dict = {}          # name -> [pieces, oldest, newest]
        self.part: dict = {}           # kind -> the different ones of this part
        self.hit: list = []            # the numbers of the row being read
        self.full = False
        self.perhaps = True            # told of what may stand without its name behind a mark, too
        self.unread: dict = {}         # why -> pieces that could not be looked into

    def add(self, kind: str, path: str, value: str = "") -> None:
        v = value if isinstance(value, str) else str(value)
        left = re.sub(r"\[REDACTED:[\w\-]*\]?", "", v).strip()
        if left != v.strip() and len(re.sub(r"(?i)bearer|basic|token|\W", "", left)) < 4:
            return                                     # it was cleaned before
        fake = made_up(v, kind)
        h = hashlib.blake2b(v.encode("utf-8", "replace"), key=self.salt, digest_size=12).digest()
        # by value, whatever found it: a field, a header or an address can hold one that is known
        known = {n for f, n in self.names.items() if f in v}
        if self.hashes:
            known |= {self.hashes.get("sha256:" + hashlib.sha256(x.encode("utf-8", "replace")).hexdigest())
                      for x in re.findall(r"fnd_[A-Za-z0-9_\-]{20,}", v)} - {None}
        k = self.kinds_.setdefault(kind, [0, 0, 0, 0, None, None])
        k[0] += 1
        k[3] += not fake
        here, all_ = self.part.setdefault(kind, set()), self.seen.setdefault(kind, {})
        if h not in here:
            if len(here) < MOST_KEPT:
                here.add(h)
                k[2 if fake else 1] += 1
            else:
                self.full = True
        if len(all_) < MOST_KEPT:
            all_[h] = fake
        self.hit.append(k)
        for name in known:
            n = self.named.setdefault(name, [0, None, None])
            n[0] += 1
            self.hit.append(n)

    def dated(self, ts: Optional[float]) -> None:
        """The date of everything found since the last call."""
        for x in self.hit:
            _stretch(x, ts)
        self.hit = []


def _stretch(x: list, ts: Optional[float]) -> None:
    if ts:
        x[-2] = ts if x[-2] is None else min(x[-2], ts)
        x[-1] = ts if x[-1] is None else max(x[-1], ts)


def when(v) -> Optional[float]:
    """A date as a number of seconds, from a number or a text; None when it is none."""
    try:
        if isinstance(v, str):
            if not re.match(r"\d{4}-\d\d-\d\d", v):
                v = float(v)
            else:
                d = datetime.fromisoformat(v.replace("Z", "+00:00"))
                v = (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()
        v = float(v)
        v = v / 1000 if v > 1e11 else v
        return v if 1e9 < v < 5e9 else None
    except (TypeError, ValueError, OverflowError):
        return None


# ---- a database, read-only

class Reader:
    """Short reads from a database another program may be writing.

    `mode=ro` reads what is committed, never writes the file or the log, and between two reads holds
    nothing, so the log can be emptied. Only a database that is written with such a log (-wal) and has
    none beside it is open nowhere: there `immutable` leaves no file beside it."""

    def __init__(self, path: Path):
        self.path, self.conn, self.live = path, None, None

    def _open(self) -> sqlite3.Connection:
        with open(self.path, "rb") as f:
            logged = f.read(20)[18:20] == b"\x02\x02"
        live = not logged or Path(str(self.path) + "-wal").exists()
        if self.conn is None or live != self.live:
            self.close()
            self.conn = sqlite3.connect(self.path.resolve().as_uri() + ("?mode=ro" if live else "?immutable=1"),
                                        uri=True, timeout=5, isolation_level=None)
            self.conn.text_factory = lambda b: b.decode("utf-8", "replace")
            self.live = live
        return self.conn

    def q(self, sql: str, args=(), most: int = 0) -> list:
        """The rows, or as many of them as make one piece (`most` characters or a moment)."""
        for again in range(4):
            try:
                cur, out, size, t0 = self._open().execute(sql, args), [], 0, time.monotonic()
                for row in cur:
                    out.append(row)
                    size += sum(len(v) for v in row if isinstance(v, (str, bytes))) if most else 0
                    if most and (size > most or time.monotonic() - t0 > PIECE_S):
                        break
                cur.close()                    # nothing of the database is held from here on
                return out
            except sqlite3.OperationalError:
                self.close()
                if again == 3:
                    raise
                time.sleep(0.2 * (again + 1))
        return []

    def close(self) -> None:
        if self.conn is not None:
            self.conn.close()
            self.conn = None


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


class Table:
    """One table: read by rowid, or a table keyed by a content hash by the first two figures of
    it (256 steps), so that no hash is written down as the place reached."""

    def __init__(self, db: Reader, name: str):
        self.db, self.name = db, name
        cols = db.q(f"PRAGMA table_info({_q(name)})")
        self.cols = [c[1] for c in cols]
        keys = [c[1] for c in cols if c[5]]
        self.by_sha = False
        try:
            db.q(f"SELECT rowid FROM {_q(name)} LIMIT 1")
        except sqlite3.Error:
            if keys != ["sha"]:
                raise ValueError("a table without row numbers") from None
            self.by_sha = True
        self.date = next((c for c in DATES if c in self.cols), None)
        self.take = [c for c in cols if c[1] != self.date and not (self.by_sha and c[1] == "sha")
                     and not re.search(r"INT|REAL|FLOA|DOUB", (c[2] or "").upper())]
        self._after = ""                    # within a step of a hashed table

    def low(self) -> int:
        """Where the reading begins: in front of the first row."""
        if self.by_sha:
            return 0
        return min(0, int(self.db.q(f"SELECT MIN(rowid) FROM {_q(self.name)}")[0][0] or 1) - 1)

    def top(self) -> int:
        if self.by_sha:
            return 256
        return int(self.db.q(f"SELECT MAX(rowid) FROM {_q(self.name)}")[0][0] or 0)

    def piece(self, at: int, top: int) -> tuple:
        """([(sha, date, [values])], the place reached): one short read."""
        sel = ", ".join([_q(self.date) if self.date else "NULL"] + [_q(c[1]) for c in self.take])
        if self.by_sha:
            lo, hi = self._after or f"{at:02x}", f"{at + 1:02x}" if at < 255 else "g"
            rows = self.db.q(f"SELECT sha, {sel} FROM {_q(self.name)} WHERE sha > ? AND sha < ? ORDER BY sha "
                             f"LIMIT {ROWS}", (lo, hi), PIECE_BYTES)
            self._after = rows[-1][0] if rows else ""
            return [(r[0], when(r[1]), r[2:]) for r in rows], at if rows else at + 1
        rows = self.db.q(f"SELECT rowid, {sel} FROM {_q(self.name)} WHERE rowid > ? AND rowid <= ? ORDER BY rowid "
                         f"LIMIT {ROWS}", (at, top), PIECE_BYTES)
        return [(None, when(r[1]), r[2:]) for r in rows], rows[-1][0] if rows else top


def size_of(v) -> int:
    return len(v) if isinstance(v, (str, bytes)) else 8


# ---- the run

class Count:
    def __init__(self, roots: list, state: Path, names: dict, hashes: dict, *, pace: float = 1.0, again: bool = False,
                 only: str = "", archive: str = "", say=None, sleep=time.sleep, clock=time.monotonic, uncompared: Optional[dict] = None):
        self.roots, self.state_path, self.names, self.hashes = roots, Path(state), names, hashes
        self.archive = archive
        self.pace, self.only, self.sleep, self.clock = pace, only, sleep, clock
        self.say = say or (lambda s: print(s, flush=True))
        self.salt = os.urandom(32)
        self.red = Redactor(names)
        said = [*names.items(), *hashes.items()]
        self.names = {f: n for v, n in names.items() for f in Redactor([v]).known}
        # by name only: what a place was compared with, and with which cleaning it was counted
        self.compared = sorted({self.red.text(n) for n in {*names.values(), *hashes.values()}})
        self.rules = rules()
        self.uncompared = dict(uncompared or {})     # what of the known secrets is not compared: why
        self.plain = Redactor(names, redact_emails=True)
        self.missed: dict = {}             # place -> why
        self.skipped: dict = {}            # ending -> files
        self.seen: dict = {}               # place -> kind -> {hash: made up}: this process only
        self.whole: set = set()            # places read from their beginning by this process
        self.hits: dict = {}               # blobs file -> the texts in which something was found
        self.spans: dict = {}
        self.best = 0.0
        self.read = 0
        self.stopped = False
        self.st = {"version": VERSION, "places": {}}
        if not again:
            try:
                old = json.loads(self.state_path.read_text(encoding="utf-8"))
                if old.get("version") == VERSION:
                    self.st = old
            except (OSError, ValueError, AttributeError):
                pass
        # one hash over the whole list of what is compared, never one for a secret: two bytes, enough to
        # see that the list is another one, and made so that it is slow to work out
        salt = bytes.fromhex(self.st.setdefault("salt", os.urandom(16).hex()))
        self.list = hashlib.scrypt(json.dumps(sorted([self.red.text(n), v] for v, n in said)).encode("utf-8", "replace"), salt=salt,
                                   n=4096, r=8, p=1, dklen=2).hex()

    def number(self) -> int:
        """The number of the list a place is counted with now. Only the newest list has its hash in the file."""
        was = self.st.get("list") or {}
        if was.get("hash") != self.list:
            self.st["list"] = {"hash": self.list, "no": int(was.get("no") or 0) + 1}
        return self.st["list"]["no"]

    def changed(self) -> Optional[str]:
        """The day of the oldest count that was made with another list than the one of now; None when there is none."""
        was = self.st.get("list") or {}
        no = was.get("no") if was.get("hash") == self.list else None
        return min((s.get("day") or "" for s in self.st["places"].values() if s.get("list") != no), default=None)

    # -- what there is

    def places(self) -> Iterator[tuple]:
        """(name, kind of place, what) in the order they are read: texts before the records that
        point to them."""
        dbs, groups = [], {}
        for root in self.roots:
            root = Path(root)
            if not root.is_dir():
                self.miss(self.clean(str(root)), "there is no such folder here")
                continue
            for folder, dirs, files in os.walk(root, onerror=lambda e: self.miss(
                    self.clean(str(getattr(e, "filename", "") or "")), type(e).__name__)):
                dirs.sort()
                for d in [d for d in dirs if (Path(folder) / d).is_symlink()]:
                    dirs.remove(d)
                    self.miss(self.clean(str(Path(folder) / d)), "a link, not followed")
                for f in sorted(files):
                    p = Path(folder) / f
                    ext = p.suffix.lower()
                    inner = Path(p.stem).suffix.lower() if ext == ".gz" else ""
                    if p == self.state_path or p.name == STATE:
                        continue
                    if p.is_symlink():
                        self.miss(self.clean(str(p)), "a link, not followed")
                        continue
                    if f in ON_PURPOSE or f.startswith("config.yaml"):
                        self.miss(self.clean(str(p)), "holds secrets on purpose, not counted")
                    elif ext == ".fbak":
                        self.miss(self.clean(str(p)), "a backup, encrypted")
                    elif ext in DB or ".sqlite" in f and not f.endswith(("-wal", "-shm", "-journal", ".gz")):
                        dbs.append(p)
                    elif ext in TEXT or inner in TEXT or re.search(r"\.log\.\d+$", f):
                        groups.setdefault((str(p.parent), "*" + (inner + ext if inner else ext)), []).append(p)
                    elif not f.endswith(("-wal", "-shm", "-journal")):
                        what = "a packed database" if ".sqlite" in f else "not looked into"
                        self.skipped[(ext or "no ending", what)] = self.skipped.get((ext or "no ending", what), 0) + 1
        found = []
        for p in dbs:
            r = Reader(p)
            try:
                names = [x[0] for x in r.q("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
                own = [x[0] for x in r.q("SELECT name FROM sqlite_master WHERE sql LIKE 'CREATE VIRTUAL TABLE%'")]
                for n in names:
                    if n in ON_PURPOSE_TABLES:
                        if n == "kv":
                            self.miss(self.clean(f"{p}: {n}"), "holds secrets on purpose, not counted")
                    elif n in own or any(n == v + x for v in own for x in INDEX):
                        self.miss(self.clean(f"{p}: {n}"), "a search index over other texts")
                    else:
                        found.append((n != "blobs", str(p), n, p))
            except Exception as e:                               # noqa: BLE001
                self.miss(self.clean(str(p)), type(e).__name__)
            finally:
                r.close()
        for _, _, n, p in sorted(found, key=lambda x: x[:3]):
            yield self.clean(f"{p}: {n}"), "table", (p, n)
        for (folder, ext), files in sorted(groups.items()):
            yield self.clean(str(Path(folder) / ext)), "files", files

    def clean(self, name: str) -> str:
        return self.plain.text(name.replace("\\", "/"))

    def miss(self, place: str, why: str) -> None:
        self.missed[place] = why

    # -- reading

    def wait(self, took: float, size: int) -> None:
        """Gives way: as long as the piece took, four times as long while the machine is busy."""
        rate = size / took if took > 0 else 0
        self.best = max(self.best * 0.999, rate)
        busy = size > 100_000 and rate < self.best / 4
        try:
            busy = busy or os.getloadavg()[0] > (os.cpu_count() or 1)
        except (AttributeError, OSError):
            pass
        self.sleep(min(10.0, max(0.02, took * self.pace * (4 if busy else 1))))

    def look(self, t: Tally, v, blobs: Optional[Path] = None, ts: Optional[float] = None) -> None:
        if isinstance(v, bytes):
            v, why = _text_of(v)
            if why:
                self.unread(t, why)
        if not isinstance(v, str) or not v:
            return
        o = v
        if v[:1] in "{[":
            try:
                o = json.loads(v)
            except ValueError:
                pass
        self.red.obj(o, f=t)
        if blobs is not None and ts and self.hits.get(str(blobs)) and "$" in v:
            self.refs(o, blobs, ts)

    def unread(self, t: Tally, why: str) -> None:
        t.unread[why] = t.unread.get(why, 0) + 1

    def refs(self, o, blobs: Path, ts: float) -> None:
        """The date of a record is the date of what was found in the texts it points to."""
        from . import blobs as B
        hits = self.hits[str(blobs)]
        todo, had = [o], set()
        while todo:
            x = todo.pop()
            if B.is_ref(x) or B.is_span(x):
                sha = x.get(B.KEY) or x.get(B.SPAN_KEY)
                if sha in had:
                    continue
                had.add(sha)
                for k in hits.get(sha, ()):
                    _stretch(k, ts)
                if B.is_span(x):
                    known = self.spans.setdefault(str(blobs), {})
                    if sha not in known:
                        r = Reader(blobs)
                        try:
                            z = r.q("SELECT z FROM blobs WHERE sha=?", (sha,))
                            inside = B.refs(json.loads(zlib.decompress(z[0][0]))) if z else set()
                            known[sha] = tuple(s for s in inside if s in hits)
                        finally:
                            r.close()
                    for s in known[sha]:
                        for k in hits[s]:
                            _stretch(k, ts)
            elif isinstance(x, dict):
                todo += list(x.values())
            elif isinstance(x, list):
                todo += x

    def tally(self, place: str) -> Tally:
        return Tally(self.salt, self.seen.setdefault(place, {}), self.names, self.hashes)

    def close_part(self, place: str, t: Tally, at: int, done: bool) -> Tally:
        s = self.st["places"][place]
        s["at"], s["done"] = at, done
        for why, n in t.unread.items():
            s.setdefault("unread", {})[why] = s.setdefault("unread", {}).get(why, 0) + n
        if t.kinds_ or t.named:
            s["parts"].append({"kinds": t.kinds_, "named": t.named, **({"full": True} if t.full else {})})
        self.save()
        return self.tally(place)

    def save(self) -> None:
        tmp = self.state_path.with_name(self.state_path.name + ".new")
        tmp.write_text(json.dumps(self.st, indent=1), encoding="utf-8")
        os.replace(tmp, self.state_path)

    def current(self, s: dict) -> bool:
        """Whether a place was counted with this cleaning, and compared with every secret known now."""
        return s.get("rules") == self.rules and set(self.compared) <= set(s.get("with") or [])

    def start(self, place: str, top: int, low: int = 0) -> dict:
        s = self.st["places"].get(place)
        if s is None or s.get("top") != top and s.get("kind") == "files" or not self.current(s):
            s = self.st["places"][place] = self.fresh(top, low)
        if s["at"] == low and not s["parts"]:
            self.whole.add(place)
        return s

    def fresh(self, top: int = 0, low: int = 0) -> dict:
        return {"at": low, "top": top, "done": False, "parts": [], "with": self.compared, "list": self.number(), "rules": self.rules,
                "day": datetime.now(timezone.utc).strftime("%Y-%m-%d")}

    def error(self, place: str, e: BaseException) -> None:
        s = self.st["places"].setdefault(place, self.fresh())
        k = type(e).__name__
        s.setdefault("errors", {})[k] = s.setdefault("errors", {}).get(k, 0) + 1

    def table(self, place: str, p: Path, name: str) -> None:
        db = Reader(p)
        try:
            tb = Table(db, name)
            s = self.start(place, tb.top(), tb.low())
            blobs = None
            if name != "blobs":
                blobs = next((b for b in (p, p.parent / "blobs.sqlite", p.parent.parent / "blobs.sqlite")
                              if str(b) in self.hits), None)
            at, top, t, since = s["at"], s["top"], self.tally(place), self.clock()
            while at < top:
                t0 = self.clock()
                rows, nxt = tb.piece(at, top)
                size = sum(size_of(v) for _, _, vs in rows for v in vs)
                for sha, ts, vs in rows:
                    for v in vs:
                        try:
                            self.look(t, v, blobs, ts)
                        except Exception as e:                   # noqa: BLE001
                            self.error(place, e)
                    if sha and t.hit:
                        self.hits.setdefault(str(p), {})[sha] = list(t.hit)
                    t.dated(ts)
                at, took = nxt, self.clock() - t0
                self.read += size
                self.progress(place, at, top)
                if self.clock() - since > PART_S and not tb._after:
                    t, since = self.close_part(place, t, at, False), self.clock()
                if took * self.pace > 1:
                    db.close()                 # nothing of it stays open through a long wait
                self.wait(took, size)
            self.close_part(place, t, at, True)
        finally:
            db.close()

    def files(self, place: str, files: list) -> None:
        s = self.start(place, len(files))
        s["kind"] = "files"
        t, since = self.tally(place), self.clock()
        for i, p in enumerate(files):
            if i < s["at"]:
                continue
            try:
                day = p.stat().st_mtime
                for block in self.blocks(p, lambda why: self.unread(t, why)):
                    t0, size = self.clock(), 0
                    for line in block:
                        size += len(line)
                        ts = day
                        if line[:1] == "{" and line.count("\n") < 2:
                            m = re.search(r'"(?:ts|timestamp|created_ts|created_at)": ?("[^"]{10,40}"|[\d.]+)', line[:4000])
                            ts = when(m.group(1).strip('"')) if m else None
                        try:
                            self.look(t, line)
                        except Exception as e:                   # noqa: BLE001
                            self.error(place, e)
                        t.dated(ts or day)
                    self.read += size
                    self.progress(place, i, len(files))
                    self.wait(self.clock() - t0, size)
            except Exception as e:                               # noqa: BLE001
                self.error(place, e)
            if self.clock() - since > PART_S:
                t, since = self.close_part(place, t, i + 1, False), self.clock()
        self.close_part(place, t, len(files), True)

    @staticmethod
    def blocks(p: Path, unread=lambda why: None) -> Iterator[list]:
        """A text file in pieces: a file that is one JSON value whole, records line by line, other
        lines together (a key may go over many of them)."""
        packed = p.suffix.lower() == ".gz"
        with (gzip.open(p, "rb") if packed else open(p, "rb")) as f:
            code = _code(f.read(4096))
        if not code:
            return unread(NO_TEXT)
        with (gzip.open(p, "rt", encoding=code, errors="replace") if packed
              else open(p, encoding=code, errors="replace")) as f:
            if (p.stem if packed else p.name).lower().endswith(".json"):
                text = f.read(WHOLE)
                if not f.read(1):
                    yield [text]
                    return
                unread("read line by line: too long for one JSON value")
                f.seek(0)
            out, text, size = [], [], 0
            while True:
                line = f.readline(8_000_000)
                size += len(line)
                if line[:1] in ("{", "["):
                    if text:
                        out.append("".join(text))
                        text = []
                    out.append(line)
                elif line:
                    text.append(line)
                if not line or size > PIECE_BYTES / 4:
                    if text:
                        out.append("".join(text))
                    if out:
                        yield out
                    out, text, size = [], [], 0
                if not line:
                    return

    # -- what it says

    def progress(self, place: str, at: int, top: int) -> None:
        now = self.clock()
        if now - getattr(self, "_said", 0) >= 30:
            self._said = now
            took = max(1e-3, now - self.began)
            self.say(f"... {place}: {min(99, 100 * at // max(1, top))} %, {self.read / 1e6:,.0f} MB read in "
                     f"{span(took)}")

    def rough(self, todo: list) -> None:
        """How long it takes, from a few pieces of the biggest places read beforehand."""
        sizes = {}
        for place, kind, what in todo:
            try:
                if kind == "table":
                    sizes.setdefault(str(what[0]), [what[0].stat().st_size, []])[1].append((place, what))
                else:
                    sizes[place] = [sum(p.stat().st_size for p in what), None]
            except OSError:
                pass
        total = sum(s for s, _ in sizes.values())
        read, took = 0, 0.0
        for size, tables in sorted((x for x in sizes.values() if x[1]), key=lambda x: -x[0])[:5]:
            for place, (p, name) in sorted(tables, key=lambda x: x[1][1] != "blobs")[:3]:
                db = Reader(p)
                try:
                    tb = Table(db, name)
                    top, t0 = tb.top(), self.clock()
                    rows, _ = tb.piece(128 if tb.by_sha else top // 2, top)
                    for _, _, vs in rows:
                        for v in vs:
                            self.look(Tally(self.salt, {}, {}, {}), v)
                            read += size_of(v)
                    took += self.clock() - t0
                except Exception:                                # noqa: BLE001
                    pass                                         # said when its turn comes
                finally:
                    db.close()
                self.sleep(0.05)
        rate = read / took if took > 0 and read > 200_000 else 4e6
        self.say(f"About {total / 1e9:.1f} GB to read in {len(todo)} places: roughly {span(total / rate * (1 + self.pace))}"
                 ", a guess from its first pieces. Ctrl+C stops it; the same command goes on where it was.")

    def run(self) -> int:
        self.began = self.clock()
        todo = []
        for place, kind, what in self.places():
            if self.only and self.only.lower() not in place.lower():
                continue
            s = self.st["places"].get(place)
            if s and self.current(s) and s.get("done") and (kind == "table" or s.get("top") == len(what)):
                continue
            todo.append((place, kind, what))
        try:
            if todo:
                self.rough(todo)
            for place, kind, what in todo:
                try:
                    self.table(place, *what) if kind == "table" else self.files(place, what)
                except Exception as e:                           # noqa: BLE001
                    self.st["places"].get(place, {})["done"] = False
                    self.miss(place, type(e).__name__ if not isinstance(e, ValueError) or "row numbers" not in str(e)
                              else "a table without row numbers")
        except KeyboardInterrupt:
            self.stopped = True
        self.save()
        self.report()
        return 3 if self.stopped else 0

    def report(self) -> None:
        say, places = self.say, self.st["places"]
        say("")
        named: dict = {}
        for place, s in places.items():
            for part in s["parts"]:
                for n, x in part["named"].items():
                    y = named.setdefault(n, {}).setdefault(place, [0, None, None])
                    y[0] += x[0]
                    _stretch(y, x[1]), _stretch(y, x[2])
        changed = self.changed() if self.compared else None
        n = len(self.compared)
        say("KNOWN BY VALUE, and found (these are the ones to change first):" if named else
            "KNOWN BY VALUE: not compared, for no secret is known here by value." if not n else
            "KNOWN BY VALUE: not compared, for the secrets have changed since the count (below)." if changed is not None else
            f"KNOWN BY VALUE: none of the {n} that were compared was found in what was read.")
        for n in sorted(named, key=lambda n: -sum(x[0] for x in named[n].values())):
            say(f"  {self.clean(n)}")
            for place, x in sorted(named[n].items()):
                say(f"      {x[0]:,} in {place}, {days(x[1], x[2])}")
        if changed is not None:
            say(f"  NOT COMPARED: a secret was added, changed or taken away since places were counted{f' ({changed})' if changed else ''}; "
                "which one is not kept. --again compares those of now")
        for what, why in sorted(self.uncompared.items()):
            say(f"  NOT COMPARED: {what}: {why}")
        open_ = [p for p, s in places.items() if not s["done"] or s.get("errors") or s.get("unread") or not self.current(s)]
        if open_ or self.missed or self.skipped:
            say(f"  not all was read: {len(open_)} places in part, {len(self.missed)} not at all, "
                f"{sum(self.skipped.values()):,} other files (below)")
        if n:
            day = min((s.get("day") or "" for s in places.values()), default="")
            say(f"  compared with the values of {day or 'today'} or later: " +
                ", ".join(self.compared))
        if self.archive:
            say(f"  THE TRAINING ARCHIVE'S COPY: {self.archive}")
        say("")
        say("FOUND, by place and kind (pieces; different ones: likely real / likely made up; dates):")
        none = []
        for place, s in sorted(places.items()):
            kinds: dict = {}
            for part in s["parts"]:
                for k, x in part["kinds"].items():
                    kinds.setdefault(k, []).append(x)
            bad = "".join(f", {n} pieces failed ({k}), --again tries them once more" for k, n in (s.get("errors") or {}).items())
            bad += "".join(f", {n:,} pieces not read ({why})" for why, n in (s.get("unread") or {}).items())
            if not self.current(s):
                bad += ", counted by an earlier run, with fewer secrets or another cleaning"
            if not kinds and s["done"] and not bad:
                none.append(place)
                continue
            say(f"  {place}{'' if s['done'] else ' (not finished)'}{bad}")
            for k, xs in sorted(kinds.items(), key=lambda kv: -sum(x[0] for x in kv[1])):
                old = [None, None]
                for x in xs:
                    _stretch(old, x[4]), _stretch(old, x[5])
                real, fake = self.different(place, k, xs)
                more = "at least " if any(p.get("full") for p in s["parts"]) else ""
                say(f"      {k}: {sum(x[0] for x in xs):,} pieces; {more}{real} / {fake}; {days(*old)}")
        say(f"  nothing in {len(none)} other places" if none else "")
        say("")
        say("NOT READ:")
        for place, why in sorted(self.missed.items()):
            say(f"  {place}: {why}")
        for (ext, what), n in sorted(self.skipped.items()):
            say(f"  {n:,} files {ext if re.fullmatch(r'[.][a-z0-9]{1,8}|no ending', ext) else 'of other endings'}: {what}")
        if self.stopped:
            say("Stopped before the end: the same command goes on where it was.")

    def different(self, place: str, kind: str, xs: list) -> tuple:
        if place in self.whole and self.st["places"][place]["done"] and kind in self.seen.get(place, {}):
            all_ = list(self.seen[place][kind].values())
            return f"{all_.count(False):,}", f"{all_.count(True):,}"
        if len(xs) == 1:
            return f"{xs[0][1]:,}", f"{xs[0][2]:,}"
        return tuple(f"{max(x[i] for x in xs):,} to {sum(x[i] for x in xs):,}" for i in (1, 2))


def _text_of(b: bytes) -> tuple:
    """(the text in these bytes or "", why there is none)"""
    packed = False
    for _ in range(3):                         # packed, and perhaps packed inside that
        for unpack in (zlib.decompress, gzip.decompress):
            try:
                b, packed = unpack(b), True
                break
            except (zlib.error, OSError, EOFError):
                pass
        else:
            break
    code = _code(b[:4096])
    try:
        if code:
            return b.decode(code, "replace" if packed else "strict"), ""
    except UnicodeDecodeError:
        pass
    return "", NO_TEXT


NO_TEXT = "bytes that are no text, such as a picture"


def _code(b: bytes) -> str:
    """How a text is written that begins with these bytes; "" when it is none."""
    if b[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return "utf-16"
    if b[:2] == b"\x1f\x8b":
        return ""
    if b"\0" not in b:
        return "utf-8"
    at = [b[i::2].count(0) * 2 / max(1, len(b)) for i in (0, 1)]       # two bytes a letter, without a sign of it
    return "utf-16-le" if at[1] > 0.5 > 10 * at[0] else "utf-16-be" if at[0] > 0.5 > 10 * at[1] else ""


def span(s: float) -> str:
    return f"{s:.0f} s" if s < 90 else f"{s / 60:.0f} min" if s < 5400 else f"{s / 3600:.1f} h"


def days(a: Optional[float], b: Optional[float]) -> str:
    if not a:
        return "date not known"
    d = [datetime.fromtimestamp(x, timezone.utc).strftime("%Y-%m-%d") for x in (a, b)]
    return d[0] if d[0] == d[1] else f"{d[0]} to {d[1]}"


# ---- what each side knows

def router_side(unlock=None) -> tuple:
    """(folders, {value: name}, {hash of a client key: name}, {what could not be compared: why})"""
    names, hashes, missed = {}, {}, {}
    data = Path(os.environ.get("FOUNDRY_DATA_DIR", "/data"))
    roots = [data]
    try:
        import copy
        import yaml
        from foundry_router import config as C, configops, provider_keys
        path = C.config_path()
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        C._FILE_ENV.clear()
        C._FILE_ENV.update(provider_keys.read(path.parent))
        conf = C.AppConfig.model_validate(C._expand_env(copy.deepcopy(C.migrate_raw(raw)[0]))).model_dump()
        for n, v in configops.named_secrets(conf, _router_tokens(data, missed)):
            names.setdefault(v, n)
        for c in _find(conf, "key_hash"):
            hashes[str(c["key_hash"])] = f"client key of {c.get('name') or '?'}"
        t = conf.get("training_capture") or {}
        if (t.get("archive_type") or "folder") == "smb":
            if t.get("archive_smb_server"):
                missed["the training archive"] = ("on a network share: count it with --folder on a machine that has "
                                                  "the share open")
            else:
                missed["the training archive"] = "none is set"
        elif t.get("archive_dir") and not Path(t["archive_dir"]).is_dir():
            missed["the training archive"] = "there is no such folder here"
        elif t.get("archive_dir"):
            roots.append(Path(t["archive_dir"]))
        else:
            missed["the training archive"] = "none is set"
    except Exception as e:                                       # noqa: BLE001
        missed["the secrets in the settings"] = f"not compared ({type(e).__name__})"
        for k, v in os.environ.items():
            if re.search(r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD)", k, re.I) and len(v) >= 6 and not everyday(v):
                names.setdefault(v, k)
    store = data / "secrets.sqlite"
    if store.exists():
        try:
            got, left = store_values(store, unlock)
            for v, n in got.items():
                names.setdefault(v, n)
            if left:
                missed["the secret store"] = (f"locked, {len(left)} not compared by value (--unlock asks for the "
                                              f"passphrase): " + ", ".join(left))
        except WrongPassphrase:
            raise
        except Exception as e:                                   # noqa: BLE001
            missed["the secret store"] = f"not compared ({type(e).__name__})"
    return roots, names, hashes, missed


def _router_tokens(data: Path, missed: dict) -> list:
    """The (name, value) pairs of the router's own table that hold a token."""
    from foundry_router.configops import KV_SECRETS
    db = data / "foundry.sqlite"
    if not db.exists():
        return []
    r = Reader(db)
    try:
        return r.q(KV_SECRETS)
    except (sqlite3.Error, OSError) as e:
        missed["the tokens of MCP servers and companion services"] = f"not compared ({type(e).__name__})"
        return []
    finally:
        r.close()


def _find(o, key: str) -> Iterator[dict]:
    if isinstance(o, dict):
        if o.get(key):
            yield o
        for v in o.values():
            yield from _find(v, key)
    elif isinstance(o, list):
        for v in o:
            yield from _find(v, key)


class WrongPassphrase(Exception):
    pass


def store_values(path: Path, unlock=None) -> tuple:
    """({value: name}, [names that stay unread]) of the router's secret store, opened read-only."""
    import threading
    from foundry_router.secret_store import SecretStore
    r = Reader(path)
    st = SecretStore.__new__(SecretStore)
    st.conn = r._open()
    st.conn.row_factory = sqlite3.Row
    st._lock, st._key, st._key_id = threading.RLock(), None, ""
    try:
        left = [f"{x[0]}/{x[1]}" for x in r.q("SELECT grp, name FROM secrets WHERE ciphertext IS NOT NULL")]
        pws = r.q("SELECT * FROM studio_passwords")
        keys = r.q("SELECT * FROM slot_key_deliveries")
        left += [f"Studio password of {x['machine']}" for x in pws] + [f"slot key of {x['machine']}" for x in keys]
        if not left or unlock is None:
            return {}, left
        try:
            st._key, st._key_id = st._try_key(unlock())
        except Exception as e:                                   # noqa: BLE001
            if getattr(e, "code", "") == "wrong_passphrase":
                raise WrongPassphrase from None
            raise
        out = {s["value"]: f"{s['group']}/{s['name']} (secret store)" for s in st.bundle(st.groups())}
        for x in pws:
            out[st._spw_open(x)] = f"Studio password of {x['machine']}"
        for x in keys:
            out[st._sk_open(x)] = f"slot key of {x['machine']}"
        return {v: n for v, n in out.items() if len(v) >= 6}, []
    finally:
        r.close()


def pc_side() -> tuple:
    names, missed = {}, {}
    home = Path.home()
    roots = [Path(os.path.expanduser(os.environ.get("FOUNDRY_TRAINING_STORE") or "~/.foundry-training")),
             Path(os.path.expanduser(os.environ.get("FOUNDRY_COORD_STATE") or home / ".foundry-coordinator"))]
    for k, v in os.environ.items():
        if re.search(r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD)", k, re.I) and len(v) >= 6 and not everyday(v):
            names.setdefault(v, k)
    try:
        from foundry_client import config as FC, secrets as FS
        conf = FC.peek()
        FS.configure(conf)
        roots.append(FC.config_dir())
        state = (conf.get("client") or {}).get("state_dir")
        if state:                                                # an installed one keeps it elsewhere
            roots.append(Path(FC.expand(str(state))))
        ask = set(FS.KNOWN)
        for c in (conf.get("components") or {}).values():
            ask |= {str(n) for n in (c.get("secrets") or [])} if isinstance(c, dict) else set()
        for n in sorted(ask):
            v = FS.get(n)
            if v and len(v) >= 6:
                names.setdefault(v, n)
    except Exception as e:                                       # noqa: BLE001
        missed["the client's stored secrets"] = f"not compared ({type(e).__name__})"
    missed["Kilo's, OpenCode's and Claude Code's own session files"] = "not Foundry's: add one with --folder"
    missed["the training archive"] = "the router's: run the command there as well"
    missed["what the router knows by value"] = "only the router can compare it: run the command there as well"
    return [r for i, r in enumerate(roots) if r not in roots[:i]], names, {}, missed


# what of `missed` is about secrets, not about places
COMPARED = ("the secrets in the settings", "the secret store", "the client's stored secrets",
            "what the router knows by value")


def gentle() -> None:
    """The last in the queue for processor and disk."""
    try:
        if os.name == "nt":
            import ctypes
            k = ctypes.windll.kernel32
            k.GetCurrentProcess.restype = ctypes.c_void_p
            k.SetPriorityClass(ctypes.c_void_p(k.GetCurrentProcess()), 0x40)
        else:
            os.nice(19)
            os.sched_setscheduler(0, os.SCHED_IDLE, os.sched_param(0))
    except Exception:                                            # noqa: BLE001
        pass


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="cleaning_count", description="Counts what the cleaning would take out of "
                                 "stored data. Reads only; never shows a value.")
    side = ap.add_mutually_exclusive_group(required=True)
    side.add_argument("--router", action="store_true", help="on the router, inside its container")
    side.add_argument("--pc", action="store_true", help="on the PC")
    ap.add_argument("--folder", action="append", default=[], help="one more folder to count (may be given again)")
    ap.add_argument("--only", default="", help="only places with this in their name")
    ap.add_argument("--unlock", action="store_true", help="router: ask for the passphrase of the secret store")
    ap.add_argument("--state", default="", help="the progress file (default: in the first folder)")
    ap.add_argument("--again", action="store_true", help="start from the beginning")
    ap.add_argument("--pace", type=float, default=1.0, help="how long it waits after a piece, in times of what the "
                                                            "piece took (0.2 is quick, 5 is very gentle)")
    a = ap.parse_args(argv)
    logged, ended = logging.root.manager.disable, None
    logging.disable(logging.CRITICAL)
    where = "starting"
    try:
        for s in (sys.stdout, sys.stderr):                       # a name the console cannot write
            if hasattr(s, "reconfigure"):
                s.reconfigure(errors="replace")
        gentle()
        unlock = None
        if a.unlock:
            import getpass
            unlock = (lambda: getpass.getpass("Passphrase of the secret store (not shown, not kept): "))
        roots, names, hashes, missed = router_side(unlock) if a.router else pc_side()
        where = "counting"
        left = missed.get("the training archive") or (
            "" if len(roots) > 1 or a.pc else "the settings that name it cannot be read")
        archive = f"not looked at ({left})" + (", unless it is in a folder given with --folder" if a.folder else "") if left else \
            f"counted as well, in the places that begin with {roots[-1].as_posix()}"
        c = Count(roots + [Path(f) for f in a.folder], Path(a.state) if a.state else Path(roots[0]) / STATE,
                  names, hashes, pace=max(0.0, min(50.0, a.pace)), again=a.again, only=a.only, archive=archive,
                  uncompared={k: v for k, v in missed.items() if k in COMPARED})
        c.missed.update({k: v for k, v in missed.items() if k not in COMPARED})
        try:
            ended = signal.signal(signal.SIGTERM, lambda *x: (_ for _ in ()).throw(KeyboardInterrupt()))
        except ValueError:
            pass
        return c.run()
    except KeyboardInterrupt:
        print("Stopped.")
        return 3
    except WrongPassphrase:
        print("This passphrase does not open the secret store. Nothing was counted.")
        return 2
    except Exception as e:                                       # noqa: BLE001
        # never the text of an error: it can quote what was read
        print(f"It stopped while {where}: {type(e).__name__}.")
        return 1
    finally:                                                     # as it was, for whoever called it
        logging.disable(logged)
        if ended is not None:
            signal.signal(signal.SIGTERM, ended)


if __name__ == "__main__":
    done = main()
    logging.disable(logging.CRITICAL)                            # nor does the end say what was read
    sys.exit(done)
