"""Older files of the training archive cleaned again, by the owner's button (Logs -> Training -> Archive).

The rows that left the router are on the archive in raw/<kind>/.../<segment>.jsonl.gz, often the only copy
(training_vault.py). They were cleaned by the rules of their day. Here they are read again with the rules and
the secrets of today, and a file in which something is found is written once more, without it.
**Nothing here starts by itself**, not at a start, not with new rules, not after a stop.

  "look"    reads every such file, counts what would go and changes nothing
  "write"   writes the files the look found something in, the first time only ten of them
  "remove"  takes away the older files that are still beside their new ones

No file is ever written over. A file goes through these steps:

  1. the archive's marker is right; the file is read whole and is the one the index knows (sha256)
  2. each line is cleaned and compared (archive_compare.py). A line in doubt stays as it was and is counted
  3. the list of secrets is still the newest
  4. SEG.r2.jsonl.gz.<id>.part, its name in the list first; on the disk; read back whole; renamed to a free name
  5. MANIFEST.jsonl, read back; then the list and the router's index in one transaction
  6. the old file stays until the next one is through 5 (or the pass is at its end). Right before it goes the
     new one is read whole once more. Then MANIFEST.jsonl gets a line with `removed`

So at every moment one of the two is whole and listed, and what is left to do is in the table
`archive_rewrite`. Each doubt is an error and ends the pass; "go on" begins with what was left.

It holds training_lock under its own name for one file at a time. Between two files the nightly copy, a copy
asked for by hand and a dataset that is due have their turn first. An update of the router does not wait for it.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import logging
import os
import re
import shutil
import threading
import time
import uuid
import zlib
from pathlib import Path
from typing import Iterable, Optional

from . import training_lock, training_vault as tv

log = logging.getLogger(__name__)

NAME = "rewrite"                       # of the lock
KV = "training_archive.rewrite:"       # + the archive's id: what the page shows
LIST_KV = "training_archive.rewrite_list"
FIRST = 10                             # files of the first "write"
SPARE = 512_000_000
LOOK, WRITE, UNPACKED = (360, 540), (420, 600), 5      # measured: seconds for a GB unpacked; a file grows about so much
HOUR = 3600.0
SETTLED = 6 * HOUR                     # a file written this long after the list changed was cleaned with it
TABLE = """CREATE TABLE IF NOT EXISTS archive_rewrite (
  archive_id TEXT, path TEXT, state TEXT, rules INTEGER, list INTEGER, bytes INTEGER, lines INTEGER,
  hits INTEGER, doubts INTEGER, doubtful TEXT, kinds TEXT, part TEXT, new_path TEXT, new_sha TEXT,
  new_bytes INTEGER, said TEXT, ts REAL, PRIMARY KEY (archive_id, path))"""
# state: clean    nothing to take out (doubts: lines that stay as they are)
#        found    would be written again
#        writing  `part` is being written, or stands already under `new_path`
#        listed   the new file is listed, the old one is still there
#        done     the old one is gone
#        left     not read as it should be: `said`

# names of fields the page may show; any other is "another field", for a name can be a secret itself
FIELDS = frozenset("""arguments args body body_raw command content cookie cookies cwd data delta description detail
diff effective env environment error events file file_path headers input instructions items key kwargs label line
log message messages meta metadata model name new_string next_action note old_string options output params password
path payload plan prompt query reason request response result result_text row stderr stdout sql system task text
title token tool tool_calls tools url user value values""".split()) | {"the name of a field"}

SAID = {"archive": "the archive copy is running", "prep": "a dataset is being built"}

_mu = threading.Lock()
_state: dict = {"state": "idle"}
_stop = {"why": ""}
_copy = {"asked": False}


class Stopped(Exception):
    pass


class Trouble(Exception):
    """Ends the pass; the text is shown on the page."""


def ensure(db) -> None:
    tv.ensure_index(db)
    db.execute(TABLE)


def running() -> bool:
    return _state.get("state") == "running"


def stop(why: str = "") -> bool:
    """End after the file in hand."""
    if not running():
        return False
    _stop["why"] = why or "stopped by you"
    _state["stopping"] = _stop["why"]
    return True


def empty(svc) -> None:
    """Takes the files a pass works with off the router: they hold the rows as they were."""
    try:
        for p in (tv.tmp_dir(svc) / NAME).glob("*"):
            p.unlink(missing_ok=True)
    except OSError as e:
        log.warning("a working file of the older archive files is removed later (%s)", type(e).__name__)


def ask_copy() -> None:
    """"Copy now" was pressed while a pass holds the lock: it is done before the next file."""
    _copy["asked"] = True


# ---- what is known ---------------------------------------------------------------------------

def list_number(db, known) -> dict:
    """{"no", "since"}: the number of today's list of secrets, over a restart too. One short salted hash
    over the whole list is kept, never one for a secret."""
    try:
        was = json.loads(db.kv_get(LIST_KV) or "{}")
    except ValueError:
        was = {}
    salt = bytes.fromhex(was.get("salt") or os.urandom(16).hex())
    h = hashlib.scrypt(json.dumps(sorted(str(s) for s in known)).encode("utf-8", "replace"), salt=salt,
                       n=4096, r=8, p=1, dklen=2).hex()
    if was.get("hash") != h:
        was = {"salt": salt.hex(), "hash": h, "no": int(was.get("no") or 0) + 1, "since": time.time()}
        db.kv_set(LIST_KV, json.dumps(was))
    return {"no": was["no"], "since": was["since"]}


def _kept(db, aid: str) -> dict:
    try:
        d = json.loads(db.kv_get(KV + aid) or "{}")
        return d if isinstance(d, dict) else {}
    except ValueError:
        return {}


def _keep(db, aid: str, **new) -> dict:
    d = {**_kept(db, aid), **new}
    db.kv_set(KV + aid, json.dumps(d))
    return d


def _segments(db, aid: str) -> list:
    return db.query("SELECT * FROM archive_segments WHERE archive_id=? AND path LIKE 'raw/%.jsonl.gz' "
                    "ORDER BY created, path", (aid,))


def _rows(db, aid: str) -> dict:
    return {r["path"]: r for r in db.query("SELECT * FROM archive_rewrite WHERE archive_id=?", (aid,))}


def _extra(seg: dict) -> dict:
    try:
        d = json.loads(seg.get("extra") or "{}")
        return d if isinstance(d, dict) else {}
    except ValueError:
        return {}


def _todo(db, aid: str, number: dict, left: bool = False) -> list:
    """The files that are to be looked through with today's rules and secrets; with `left` those that did not
    read as they were written the last time, too."""
    from foundry_training.redact import RULES
    rows, out = _rows(db, aid), []
    for s in _segments(db, aid):
        r = rows.get(s["path"])
        if r is not None and (r["rules"], r["list"]) == (RULES, number["no"]) and not (left and r["state"] == "left"):
            continue
        if r is not None and r["state"] in ("writing", "listed"):
            continue                                       # a pass that broke off sees to it
        if r is None and _extra(s).get("rules") == RULES and float(s["created"] or 0) > number["since"] + SETTLED:
            continue                                       # written by these rules, with this list
        out.append(s)
    return out


def status(svc) -> dict:
    """What the page shows. Reads the router's database only, never the archive."""
    try:
        return _status(svc)
    except Exception as e:                                        # noqa: BLE001
        log.warning("the state of the older archive files was not read", exc_info=True)
        return {"run": dict(_state), "waits": f"{type(e).__name__}: {str(e)[:200]}"}


def _status(svc) -> dict:
    from foundry_training.redact import RULES
    db = svc.db
    aid = tv.remembered_id(db)
    out: dict = {"run": dict(_state), "archive_id": aid, "files": 0, "bytes": 0}
    if not aid:
        return out
    ensure(db)
    segs = _segments(db, aid)
    there = {s["path"] for s in segs}
    rows, kept = _rows(db, aid), _kept(db, aid)
    out.update(files=len(segs), bytes=sum(s["bytes"] or 0 for s in segs), last=kept.get("last") or {},
               first_done=bool(kept.get("first_done")), unknown=kept.get("unknown") or {},
               rate=kept.get("rate") or 0)
    try:
        number = list_number(db, tv.known_secrets(svc))
        todo = {s["path"] for s in _todo(db, aid, number)}
    except Exception as e:                                        # noqa: BLE001
        out["waits"] = str(e)[:300]
        todo = None
    now = [r for r in rows.values() if r["path"] in there]
    found = [r for r in now if r["state"] == "found"]
    kinds: dict = {}
    for r in found:
        for k, n in json.loads(r["kinds"] or "{}").items():
            kinds[k] = kinds.get(k, 0) + n
    doubts = [r for r in now if r["doubts"]]
    out.update(looked=len(segs) - len(todo) if todo is not None else None,
               to_look=len(todo) if todo is not None else None,
               found=len(found), found_bytes=sum(r["bytes"] or 0 for r in found),
               kinds=sorted(([*k.split("|", 1), n] for k, n in kinds.items()), key=lambda x: -x[2])[:200],
               doubts=sum(r["doubts"] for r in doubts),
               doubtful=[{"path": r["path"], "lines": json.loads(r["doubtful"] or "[]")} for r in doubts][:50],
               done=sum(1 for r in rows.values() if r["state"] == "done"),
               beside=sum(1 for r in rows.values() if r["state"] == "listed"),
               broken=sum(1 for r in rows.values() if r["state"] == "writing"),
               left=[{"path": r["path"], "why": r["said"]} for r in now if r["state"] == "left"][:50],
               rules=RULES, first=FIRST)
    look = sum(s["bytes"] or 0 for s in segs if todo and s["path"] in todo)
    for key, size, per in (("look", look, LOOK), ("write", out["found_bytes"], WRITE)):    # [from, to] in seconds
        at = [size / out["rate"] * per[0] / LOOK[0]] * 2 if out["rate"] else [size / 1e9 * UNPACKED * s for s in per]
        out["seconds_" + key] = at
    big = max([r["bytes"] or 0 for r in found] or [0])
    out["needs"] = {"archive": 2 * big + SPARE, "router": 2 * big + SPARE}
    return out


def why_not(svc, what: str) -> str:
    """Why this cannot begin now; "" when it can."""
    from . import training_archive
    if running():
        return "it is running already"
    if training_archive.destination(svc) is None:
        return "no archive destination is set"
    why = tv.waits(svc)
    if why:
        return why
    if what == "look":
        return ""
    st = status(svc)
    if what == "remove":
        return "" if st.get("beside") else "no older file is kept beside a new one"
    if not (st.get("found") or st.get("beside") or st.get("broken")):
        return "nothing to write again" if not st.get("to_look") else \
            "look through the older files first: nothing was found yet"
    if st.get("to_look") and not st.get("broken"):
        return f"look through the older files first: {st['to_look']:,} were not looked at with today's rules and secrets"
    return ""


def start(svc, what: str) -> dict:
    """Begin "look", "write" or "remove" in a thread of its own. {"ok"} or {"error"}."""
    if what not in ("look", "write", "remove"):
        return {"error": "look, write, remove or stop"}
    ensure(svc.db)
    with _mu:
        why = why_not(svc, what)
        if why:
            return {"error": why}
        _stop["why"] = ""
        _state.clear()
        _state.update(state="running", what=what, started=time.time(), n=0, of=0, phase="begins")
    threading.Thread(target=run, args=(svc, what), name="foundry-archive-rewrite", daemon=True).start()
    return {"ok": True}


def run(svc, what: str) -> dict:
    """One pass, in this thread. Never raises: what ended it is in the result."""
    _state.update(state="running", what=what)
    _state.setdefault("started", time.time())
    out = {"what": what, "started": _state["started"], "n": 0, "ended": "", "error": ""}
    aid, p, d = "", None, None
    from . import training_archive
    try:
        d = training_archive.destination(svc)
        p = Pass(svc)
        aid = p.aid
        getattr(p, what)()
    except Stopped as e:
        out["ended"] = str(e)
    except Trouble as e:
        out["error"] = training_archive.no_address(d, e)[:500]
    except Exception as e:                                        # noqa: BLE001
        out["error"] = training_archive.failed("the pass over the older archive files", d, e)[:400]
    finally:
        empty(svc)
        training_lock.release(NAME)
        out.update(finished=time.time(), n=p.n if p else 0, notes=(p.notes if p else [])[:20])
        try:
            aid = aid or tv.remembered_id(svc.db)
            if aid:
                _keep(svc.db, aid, last=out)
            said = {"look": "older archive files were looked through", "write": "older archive files were written again",
                    "remove": "older archive files were removed"}[what]
            end = out["error"] and f"; it ended: {out['error']}" or out["ended"] and f"; {out['ended']}" or ""
            svc.db.log_event("warning" if out["error"] else "info", "training", f"{said}: {out['n']}{end}"[:300])
        except Exception:                                         # noqa: BLE001
            log.exception("the end of a pass over the archive was not noted")
        _state.clear()
        _state.update(state="idle")
        _stop["why"] = ""
        if _copy["asked"]:
            _copy["asked"] = False
            training_archive.start(svc)
    return out


# ---- one pass --------------------------------------------------------------------------------

class Pass:
    def __init__(self, svc):
        from foundry_training.redact import RULES, Blank

        from . import training_archive
        from .archive_compare import Compare
        self.svc, self.db, self.n, self.notes, self.rules = svc, svc.db, 0, [], RULES
        self.tried: dict = {}
        ensure(self.db)
        d = training_archive.destination(svc)
        err = "no archive destination is set" if d is None else d.check()
        if err:
            raise Trouble(err)
        aid = tv.archive_id(d)
        if not aid:
            raise Trouble("the archive is not there, or not initialised (no .foundry-archive.json)")
        if aid != tv.remembered_id(self.db):
            raise Trouble("this is another archive than the one the router's index belongs to")
        why = tv.waits(svc)
        if why:
            raise Trouble(why)
        self.d, self.aid = d, aid
        known = tv.known_secrets(svc)
        self.blank = Blank(known)
        self.clean = tv.redactor(svc)
        self.number = list_number(self.db, known)
        self.cmp = Compare([*self.blank.forms, *(self.blank.parts.forms if self.blank.parts else ())])
        self.tmp = tv.tmp_dir(svc) / NAME
        self.tmp.mkdir(parents=True, exist_ok=True)
        empty(svc)                                         # what a router left that was stopped

    # the turn of the others ----------------------------------------------------------------
    def turn(self) -> None:
        """Before each file: who is due goes first, then the lock is ours for one file."""
        from . import storage, training_archive, training_prep
        empty(self.svc)
        training_lock.release(NAME)
        self._halt()
        now = time.time()
        late = now - self.tried.get("copy", 0) > HOUR
        if _copy["asked"] or late and training_archive.due(self.svc):
            _state["phase"] = "the nightly copy has its turn"
            _copy["asked"], self.tried["copy"] = False, now
            training_archive.run(self.svc)
        if now - self.tried.get("prep", 0) > HOUR:
            todo = training_prep.plan(self.svc)
            if todo["go"]:
                _state["phase"] = "the dataset has its turn"
                self.tried["prep"] = now
                training_prep.start(self.svc, todo["build"])
        while storage.touches_training() or not training_lock.acquire(NAME):
            _state["phase"] = f"waits: {SAID.get(training_lock.holder(), 'a store is being shrunk')}"
            self._halt()
            time.sleep(1.0)
        self._halt()
        self._same_archive()

    def _halt(self) -> None:
        if _stop["why"]:
            raise Stopped(_stop["why"])

    def _same_archive(self) -> None:
        if tv.archive_id(self.d) != self.aid:
            raise Trouble("the archive does not answer as the one it was; nothing was removed")

    def _secrets(self) -> None:
        """The list this pass works with is still the newest."""
        why = tv.waits(self.svc)
        if why:
            raise Trouble(why)
        if not self.blank.valid() and list_number(self.db, tv.known_secrets(self.svc))["no"] != self.number["no"]:
            raise Trouble("a secret was set or changed meanwhile: look through the older files once more")

    # the list ------------------------------------------------------------------------------
    def _set(self, path: str, c=None, **new) -> None:
        new["ts"] = time.time()
        keys = list(new)
        sql = (f"INSERT INTO archive_rewrite (archive_id, path, {', '.join(keys)}) VALUES (?,?{',?' * len(keys)}) "
               f"ON CONFLICT(archive_id, path) DO UPDATE SET {', '.join(f'{k}=excluded.{k}' for k in keys)}")
        (c or self.db).execute(sql, (self.aid, path, *new.values()))

    def _row(self, path: str) -> dict:
        return self.db.query_one("SELECT * FROM archive_rewrite WHERE archive_id=? AND path=?", (self.aid, path)) or {}

    def _with(self, state: str) -> list:
        return self.db.query("SELECT * FROM archive_rewrite WHERE archive_id=? AND state=? ORDER BY ts", (self.aid, state))

    def _seg(self, path: str) -> dict:
        return self.db.query_one("SELECT * FROM archive_segments WHERE archive_id=? AND path=?", (self.aid, path)) or {}

    # reading -------------------------------------------------------------------------------
    def _fetch(self, seg: dict) -> Path:
        """Step 1: the file as the archive returns it, in a file here; it is the one the index knows."""
        free = shutil.disk_usage(self.tmp).free
        if free < 2 * (seg["bytes"] or 0) + SPARE:
            raise Trouble(f"too little room on the router: {free / 1e9:.1f} GB free")
        to, h, n = self.tmp / "old.jsonl.gz", hashlib.sha256(), 0
        with self.d.open_read(seg["path"]) as f, open(to, "wb") as out:
            while True:
                b = f.read(tv.CHUNK)
                if not b:
                    break
                h.update(b)
                n += len(b)
                out.write(b)
        if (h.hexdigest(), n) != (seg["sha256"], seg["bytes"]):
            raise _Left(f"it does not read as it was written ({n:,} of {seg['bytes'] or 0:,} bytes, another checksum)")
        return to

    def _line(self, old: str) -> tuple:
        """(the line as it is to be, in doubt, [(field, kind)]) of one line."""
        try:
            o = json.loads(old)
            if tv.line_of(o) != old:
                return old, True, []               # not as Foundry writes one
            new = tv.line_of(self.clean(o))
            if new == old:
                return old, False, []
            if not self.cmp.doubt(old, new):
                twice = tv.line_of(self.clean(json.loads(new)))
                if twice == new:
                    return new, False, list(self.cmp.marks)
                if not self.cmp.doubt(old, twice) and tv.line_of(self.clean(json.loads(twice))) == twice:
                    return twice, False, list(self.cmp.marks)
        except Exception as e:                                    # noqa: BLE001
            log.info("a line of an archived file could not be cleaned: %s", type(e).__name__)
        try:                                       # with the known secrets only
            new, n = self.blank(old)
            if n and new != old and not self.cmp.doubt(old, new) and tv.line_of(json.loads(new)) == new:
                return new, True, list(self.cmp.marks)
        except Exception as e:                                    # noqa: BLE001
            log.info("a line of an archived file stays as it was: %s", type(e).__name__)
        return old, True, []

    def _through(self, src: Path, seg: dict, to: Optional[Path] = None) -> dict:
        """Step 2, every line of a file; with `to` they are written there."""
        out = {"lines": 0, "changed": 0, "hits": 0, "doubts": 0, "doubtful": [], "kinds": {}, "keys": []}
        raw = open(to, "wb") if to else None
        gz = gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) if raw else None
        t0 = time.monotonic()
        try:
            with gzip.open(src, "rb") as f:
                for b in f:
                    if not b.endswith(b"\n"):
                        raise _Left("its last line is cut off")
                    old = b[:-1].decode("utf-8")
                    new, doubt, marks = self._line(old)
                    out["lines"] += 1
                    out["changed"] += new != old
                    out["hits"] += len(marks)
                    for field, kind in marks:
                        k = f"{kind}|{field if field in FIELDS else 'another field'}"
                        out["kinds"][k] = out["kinds"].get(k, 0) + 1
                    if doubt:
                        out["doubts"] += 1
                        if len(out["doubtful"]) < 20:
                            out["doubtful"].append(out["lines"])
                    if gz:
                        gz.write(new.encode("utf-8") + b"\n")
                        if k := self._key(seg["kind"], old):
                            out["keys"].append(k)
                    took = time.monotonic() - t0
                    if took > 0.05:                        # as long as it worked it rests: live calls go first
                        time.sleep(min(took, 1.0))
                        t0 = time.monotonic()
        except (gzip.BadGzipFile, zlib.error, EOFError, UnicodeDecodeError) as e:
            raise _Left(f"it cannot be unpacked ({type(e).__name__})") from e
        finally:
            if gz:
                gz.close()
                raw.close()
        if seg["rows"] is not None and out["lines"] != seg["rows"]:
            raise _Left(f"it has {out['lines']:,} lines, the index says {seg['rows']:,}")
        return out

    @staticmethod
    def _key(kind: str, line: str) -> str:
        """What the router's index knows this line by, as training_vault.py gave it."""
        if kind not in ("capture", "media"):
            return ""
        try:
            row = json.loads(line).get("row") or {}
        except (ValueError, AttributeError):
            return ""
        return str(row.get("record_uid") or "row:" + tv._sha(line)) if kind == "capture" else str(row.get("id") or "")

    # "look" --------------------------------------------------------------------------------
    def look(self) -> None:
        self.turn()
        self.from_manifest()
        todo = _todo(self.db, self.aid, self.number, left=True)
        _state.update(of=len(todo))
        bytes_, t0, rest = 0, time.monotonic(), 0.0
        for seg in todo:
            t = time.monotonic()
            self.turn()
            rest += time.monotonic() - t
            self._secrets()
            _state.update(phase="reading", file=seg["path"], n=self.n)
            try:
                got = self._through(self._fetch(seg), seg)
                self._set(seg["path"], state="found" if got["changed"] else "clean", rules=self.rules,
                          list=self.number["no"], bytes=seg["bytes"], lines=got["lines"], hits=got["hits"],
                          doubts=got["doubts"], doubtful=json.dumps(got["doubtful"]), kinds=json.dumps(got["kinds"]),
                          said="")
            except _Left as e:
                self._left(seg, str(e))
            self.n += 1
            bytes_ += seg["bytes"] or 0
            took = time.monotonic() - t0 - rest
            if took > 0.5:
                _keep(self.db, self.aid, rate=bytes_ / took)

    def _left(self, seg: dict, why: str) -> None:
        self.notes.append(f"{seg['path']}: {why}")
        self._set(seg["path"], state="left", rules=self.rules, list=self.number["no"], bytes=seg["bytes"], said=why[:300])

    # "write" -------------------------------------------------------------------------------
    def write(self) -> None:
        self.turn()
        self.from_manifest()
        for r in self._with("writing"):
            self.mend(r)
        first = not _kept(self.db, self.aid).get("first_done")
        todo = [r for r in self._with("found") if (r["rules"], r["list"]) == (self.rules, self.number["no"])]
        if first:                                          # the ten with the most different kinds
            todo.sort(key=lambda r: (-len(json.loads(r["kinds"] or "{}")), -(r["hits"] or 0), r["path"]))
            todo = todo[:max(0, FIRST - len(self._with("listed")))]
        else:
            todo.sort(key=lambda r: r["path"])
        _state.update(of=len(todo))
        for r in todo:
            self.turn()
            self._secrets()
            _state.update(phase="writing", file=r["path"], n=self.n)
            try:
                done = self.one(self._seg(r["path"]))
            except _Left as e:
                self._left(self._seg(r["path"]) or r, str(e))
                continue
            self.n += done
            if not first and done:
                for x in self._with("listed"):
                    if x["path"] != r["path"]:
                        self.take_away(x)
        if first:
            n = len(self._with("listed"))
            if not n:                                      # nothing to look at yet: the next press is the first one again
                raise Stopped("no file was written again")
            _keep(self.db, self.aid, first_done=True)
            raise Stopped(f"the first files are written ({n}); their older ones are kept beside them until you go on")
        for x in self._with("listed"):
            self.turn()
            self.take_away(x)

    def remove(self) -> None:
        self.turn()
        self.from_manifest()
        rows = self._with("listed")
        _state.update(of=len(rows))
        for x in rows:
            self.turn()
            _state.update(phase="removing", file=x["path"], n=self.n)
            self.take_away(x)
            self.n += 1

    def one(self, seg: dict) -> int:
        """Steps 1 to 5 for one file. 1 when it was written again, 0 when nothing in it changes."""
        d = self.d
        if not seg:
            raise Trouble("a file that was looked at is no longer in the router's index")
        free = d.free()
        if free is not None and free < 2 * (seg["bytes"] or 0) + SPARE:
            raise Trouble(f"too little room on the archive: {free / 1e9:.1f} GB free")
        local = self.tmp / "new.jsonl.gz"
        got = self._through(self._fetch(seg), seg, local)
        said = dict(rules=self.rules, list=self.number["no"], lines=got["lines"], hits=got["hits"], doubts=got["doubts"],
                    doubtful=json.dumps(got["doubtful"]), kinds=json.dumps(got["kinds"]), said="")
        if not got["changed"]:
            self._set(seg["path"], state="clean", **said)
            return 0
        self._secrets()                                    # 3
        new = self._free_name(seg["path"])                 # 4
        part = f"{new}.{uuid.uuid4().hex[:8]}.part"
        sha, size = tv.sha_file(local)
        self._set(seg["path"], state="writing", part=part, new_path=new, new_sha=sha, new_bytes=size, **said)
        d.write_file(local, part, to_disk=True)
        rsha, rn, lines = tv.read_back(d, part, gz=True)
        if (rsha, rn, lines) != (sha, size, got["lines"]):
            raise Trouble(f"{new}: the copy read back from the archive differs; the file before stays")
        self._same_archive()
        d.move(part, new)
        d.sync(new)
        if d.there(new) != size:
            raise Trouble(f"{new} is not there as it was written; the file before stays")
        self.list_it(seg, self._row(seg["path"]), got["keys"])
        return 1

    def _free_name(self, path: str) -> str:
        m = re.fullmatch(r"(.+?)(?:\.r(\d{1,4}))?\.jsonl\.gz", path)
        n = int(m[2] or 1) + 1
        while True:
            name = f"{m[1]}.r{n}.jsonl.gz"
            if self.d.there(name) is None:
                return name
            self.notes.append(f"{name} is on the archive already and nobody knows it: it was left")
            n += 1

    def list_it(self, seg: dict, row: dict, keys: Iterable[str] = ()) -> None:
        """Step 5: MANIFEST.jsonl, read back; then the list and the index in one transaction."""
        entry = {**_extra(seg), "path": row["new_path"], "sha256": row["new_sha"], "bytes": row["new_bytes"],
                 "kind": seg["kind"], "rows": seg["rows"], "id_lo": seg["id_lo"], "id_hi": seg["id_hi"],
                 "created": seg["created"], "verified_at": time.time(), "replaces": seg["path"],
                 "replaces_sha256": seg["sha256"], "rewritten_at": time.time(), "rules": self.rules,
                 "rewritten_by": tv._version()}
        if not self.listed(row["new_path"], row["new_sha"]):
            self._manifest(entry)
        self._index(seg["path"], entry, keys, row)

    def _index(self, old: str, entry: dict, keys: Iterable[str] = (), row: Optional[dict] = None) -> None:
        extra = {k: v for k, v in entry.items() if k not in (
            "path", "kind", "sha256", "bytes", "rows", "id_lo", "id_hi", "created", "verified_at", "archive_id")}
        with self.db._lock, self.db._commit():
            c = self.db._conn
            n = c.execute("UPDATE archive_segments SET path=?, sha256=?, bytes=?, verified_at=?, extra=? "
                          "WHERE archive_id=? AND path=?",
                          (entry["path"], entry["sha256"], entry["bytes"], entry["verified_at"],
                           json.dumps(extra, ensure_ascii=False, default=str), self.aid, old)).rowcount
            if n != 1:
                raise Trouble(f"{old} is no longer in the router's index")
            if extra.get("keys"):                          # one by one: a search by path alone reads them all
                moved = c.executemany("UPDATE archive_keys SET path=? WHERE archive_id=? AND kind=? AND key=? AND path=?",
                                      [(entry["path"], self.aid, entry["kind"], k, old) for k in keys]).rowcount
                if moved != extra["keys"]:
                    c.execute("UPDATE archive_keys SET path=? WHERE archive_id=? AND kind=? AND path=?",
                              (entry["path"], self.aid, entry["kind"], old))
            if row:                                        # the new file was looked at as it was written
                self._set(entry["path"], c, state="clean", said="", **{k: row[k] for k in (
                    "rules", "list", "lines", "doubts", "doubtful")}, hits=0, kinds="{}", bytes=entry["bytes"])
            # an older one that is still kept beside `old` is now replaced by the newest
            c.execute("UPDATE archive_rewrite SET new_path=?, new_sha=?, new_bytes=? WHERE archive_id=? AND state='listed' AND new_path=?",
                      (entry["path"], entry["sha256"], entry["bytes"], self.aid, old))
            self._set(old, c, state="listed", new_path=entry["path"], new_sha=entry["sha256"],
                      new_bytes=entry["bytes"], part="")

    # MANIFEST.jsonl ------------------------------------------------------------------------
    def _manifest(self, entry: dict) -> None:
        line = json.dumps({**entry, "archive_id": self.aid}, ensure_ascii=False, sort_keys=True)
        with tv._manifest_lock:
            cut = not tv._ends_with_newline(self.d, tv.MANIFEST)
            self.d.append_text(tv.MANIFEST, "\n" * cut + line + "\n")
            self.d.sync(tv.MANIFEST)
        if line.encode("utf-8") not in self._tail(len(line) * 4 + 262_144).split(b"\n"):
            raise Trouble("MANIFEST.jsonl did not read back; the file before stays")

    def _tail(self, most: int) -> bytes:
        size = self.d.there(tv.MANIFEST)
        if not size:
            return b""
        with self.d.open_read(tv.MANIFEST) as f:
            f.seek(max(0, size - most))
            return f.read()

    def _entries(self):
        """Every line of MANIFEST.jsonl that can be read."""
        if self.d.there(tv.MANIFEST) is None:
            raise Trouble("MANIFEST.jsonl is not on the archive")
        with self.d.open_read(tv.MANIFEST) as f:
            left = b""
            while True:
                b = f.read(tv.CHUNK)
                *lines, left = (left + b).split(b"\n") if b else (left, b"")
                for ln in lines:
                    try:
                        o = json.loads(ln)
                    except ValueError:
                        continue
                    if isinstance(o, dict) and o.get("archive_id", self.aid) == self.aid:
                        yield o
                if not b:
                    return

    def listed(self, path: str, sha: str) -> bool:
        def has(o) -> bool:
            return isinstance(o, dict) and o.get("path") == path and o.get("sha256") == sha
        for ln in self._tail(524_288).split(b"\n"):
            try:
                if has(json.loads(ln)):
                    return True
            except ValueError:
                continue
        return any(has(o) for o in self._entries())

    def from_manifest(self) -> None:
        """What the archive says and this router does not know: after a database that was put back, a file
        written again is taken over; files of another router, or of one before this, are only counted."""
        _state["phase"] = "reading MANIFEST.jsonl"
        new, gone, raw = {}, {}, {}
        for o in self._entries():
            if o.get("removed"):
                gone[str(o["removed"])] = str(o.get("replaced_by") or "")
            elif str(o.get("path") or "").startswith("raw/") and str(o["path"]).endswith(".jsonl.gz"):
                raw[o["path"]] = o.get("bytes") or 0
                if o.get("replaces"):
                    new[str(o["replaces"])] = o
        have = {s["path"]: s for s in _segments(self.db, self.aid)}
        begun = {(r["path"], r["new_path"]) for r in self._with("writing")}
        for old in [p for p in new if p in have]:
            while old in new and old in have:              # it may have been written again more than once
                e = new[old]
                while e["path"] in gone and e["path"] in new:      # written again since, and rightly gone
                    e = new.pop(e["path"])
                if (old, e["path"]) in begun:              # mend() goes on with it
                    break
                if not self._whole(e["path"], e["sha256"], e["bytes"]):
                    if old in gone or self.d.there(old) is None:
                        raise Trouble(f"{old} was replaced by {e['path']}, and that one does not read as it was written")
                    self.notes.append(f"{e['path']} does not read as it was written; {old} stays")
                    break
                self._index(old, e)
                if old in gone:
                    self._set(old, state="done")
                have[e["path"]] = have.pop(old)
                old = e["path"]
        other = [p for p in raw if p not in have and p not in gone and p not in new]
        _keep(self.db, self.aid, unknown={"files": len(other), "bytes": sum(raw[p] for p in other)})

    # a pass that broke off, and the end of an old file -------------------------------------
    def _whole(self, path: str, sha: str, size) -> bool:
        if self.d.there(path) is None:
            return False
        got = tv.read_back(self.d, path)
        return got[:2] == (sha, size)

    def mend(self, r: dict) -> None:
        """A file whose writing broke off."""
        d, seg = self.d, self._seg(r["path"])
        if r["part"] and d.there(r["part"]) is not None:
            self._same_archive()
            d.take_away(r["part"])
        if not seg:
            raise Trouble(f"{r['path']} is no longer in the router's index")
        if d.there(r["new_path"]) is not None:
            if self._whole(r["new_path"], r["new_sha"], r["new_bytes"]):
                self.list_it(seg, r)
                return
            if not self._whole(r["path"], seg["sha256"], seg["bytes"]):
                raise Trouble(f"neither {r['path']} nor {r['new_path']} reads as it was written; nothing was removed")
            self._same_archive()
            d.take_away(r["new_path"])
        self._set(r["path"], state="found", part="")

    def take_away(self, r: dict) -> None:
        """Step 6: the old file goes, right after the new one was read whole once more."""
        d, old, new = self.d, r["path"], r["new_path"]
        if (self._seg(new) or {}).get("sha256") != r["new_sha"]:
            raise Trouble(f"{new} is not what the router's index says; {old} stays")
        self._same_archive()
        if not self._whole(new, r["new_sha"], r["new_bytes"]):
            raise Trouble(f"{new} does not read as it was written; {old} stays")
        if not self.listed(new, r["new_sha"]):
            raise Trouble(f"{new} is not in MANIFEST.jsonl; {old} stays")
        was = d.there(old)
        if was is not None:
            self._same_archive()
            d.take_away(old)
            if d.there(old) is not None:
                raise Trouble(f"{old} could not be taken away")
            self._same_archive()
        self._manifest({"removed": old, "replaced_by": new, "removed_at": time.time()})
        self._set(old, state="done")


class _Left(Exception):
    """This one file is left as it is and named; the pass goes on."""
