"""The one file of the training archive that is replaced: capture/capture.sqlite, the nightly copy of
the capture store (training_archive.py makes it and calls this).

Some shares refuse to rename a file over one that is there, and another router may use the same archive.
So nothing is ever renamed over anything. The copy goes there in steps, and at every one of them the copy
before or the new one is there whole, under a name that is written down:

  1. written as capture.sqlite.<id>.part (the name goes to the router's database first), sent to the
     disk, read back whole from the archive and compared (sha256 and bytes)
  2. CAPTURE.json says: where capture.sqlite is missing, capture.new.<store>.sqlite is the copy, with its sha256
  3. renamed to that name, which belongs to this store alone
  4. capture.sqlite, the copy before, is renamed to capture.sqlite.<id>.old, and the new one to capture.sqlite
  5. CAPTURE.json says that capture.sqlite is the copy
  6. the .old file is removed, when it is still the file that was looked at in step 4

**A copy that is not this store's is never replaced.** Each capture store has an id of its own, and
CAPTURE.json says it with the number of records and the highest one. When the copy there is of another
store, or this store has gone back behind it (a lower highest record, or not half as many records), it is
renamed to capture.<date>.<id>.sqlite in step 4 and stays for good: an alert says it once, and Foundry never
removes it. That happens once in `APART` days; before that the run ends with an error, for then two routers
take turns over one file. Until the owner has seen to it nothing is pruned from the capture store.

The next run first finishes what it finds, and only then writes. Nothing is opened for writing that
could be the only whole copy, and no copy is removed before another one was read back whole in the same
run. A part that was never read back whole is no copy; it goes by its name in the database. A new copy that
waits since before capture.sqlite was written is older than it (another version of Foundry wrote that
meanwhile): both stay until the next one is read back. What is not understood stays: a CAPTURE.json that is
cut off says nothing, and is never a reason to remove anything.

Whether a file is there is asked with `there`, which answers None only for "no such file"; a share
that does not answer is an error and ends the run. Before anything is renamed or removed the marker
of the archive is read once more: a folder that is no longer mounted looks empty.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
import uuid
from pathlib import Path

from .training_vault import archive_id, ensure_index, read_back

log = logging.getLogger(__name__)

HOME = "capture"
NAME = "capture/capture.sqlite"
NOTE = "capture/CAPTURE.json"
EARLIER = NAME + ".part"             # as the copy was called while it was written before these steps
KV = "training_archive.rolling:"     # + the archive's id: {"parts", "new", "now", "old", "aside"}
ALERT = "training:capture_aside:"    # + the name of the file that was set aside
APART = 30                           # days between two copies that are set aside
ASIDE = re.compile(r"capture\.\d{4}-\d\d-\d\d\.[0-9a-f]{4}\.sqlite")
ENTRY = ("sha256", "bytes", "rows", "top", "store", "made", "when")
NEAR = 3                             # seconds: two files written further apart are two files
FEW = 20                             # records: fewer are no reason to set a copy aside
SPARE = 50_000_000
MEANWHILE = "it was put there by another router while this one worked"


def _look(con) -> dict:
    """{"rows", "top"}: how many records, and the highest number one ever had."""
    rows, most = con.execute("SELECT COUNT(*), COALESCE(MAX(id), 0) FROM capture_records").fetchone()
    seq = con.execute("SELECT seq FROM sqlite_sequence WHERE name='capture_records'").fetchone()
    return {"rows": rows, "top": max(most, int(seq[0] or 0) if seq else 0)}


def facts(store) -> dict:
    """What the capture store is now: its own id, made when it is first asked for, its records and size."""
    sid = store._meta("store_id") or store._meta("store_id", uuid.uuid4().hex)
    con = sqlite3.connect(store.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=60)
    try:
        return {"store": sid, "bytes": store.size_bytes(), **_look(con)}
    finally:
        con.close()


def checked(store, copy: Path) -> dict:
    """{"rows", "top"} of a copy of the capture store, after SQLite has looked through it."""
    con = sqlite3.connect(copy.resolve().as_uri() + "?immutable=1", uri=True)
    try:
        said = con.execute("PRAGMA quick_check(1)").fetchone()[0]
        last, got = con.execute("SELECT COALESCE(MAX(id), 0) FROM capture_records").fetchone()[0], _look(con)
    finally:
        con.close()
    src = sqlite3.connect(store.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=60)
    try:                                   # one that came since is not in it, one that went since is
        least = src.execute("SELECT COUNT(*) FROM capture_records WHERE id<=?", (last,)).fetchone()[0]
    finally:
        src.close()
    if said != "ok" or got["rows"] < least:
        raise OSError(f"the new copy failed its check ({str(said)[:120]}, {got['rows']} of {least} records); "
                      "the one before stays")
    return got


def waits(db, aid: str) -> str:
    """Why no new copy is made, until the owner has done something; "" when none waits. Nothing is pruned from
    the capture store meanwhile (training_vault.Gate)."""
    try:
        return str(json.loads(db.kv_get(KV + aid) or "{}").get("kept") or "")
    except (ValueError, AttributeError):
        return ""


def known(db, last: dict) -> None:
    """Keeps that this router made a copy on this archive, as its last run says: the next run may only wait, or
    find no archive, and then says nothing of it."""
    aid = last.get("archive_id")
    if not aid or not (last.get("capture") or {}).get("bytes"):
        return
    try:
        st = json.loads(db.kv_get(KV + aid) or "{}")
    except ValueError:
        st = {}
    if isinstance(st, dict) and not st.get("copied"):
        db.kv_set(KV + aid, json.dumps({**st, "copied": True}))


class Rolling:
    """`now`: facts() of the store."""

    def __init__(self, db, dest, aid: str, now: dict):
        self.db, self.d, self.aid, self.now = db, dest, aid, now
        self.saw = None                    # (bytes, time) of capture.sqlite when this run first looked at it
        self.new = f"capture/capture.new.{now['store'][:8]}.sqlite"
        try:
            st = json.loads(db.kv_get(KV + aid) or "{}")
        except ValueError:
            st = {}
        self.st = st if isinstance(st, dict) else {}

    def _save(self, **new) -> None:
        self.st.update(new)
        self.db.kv_set(KV + self.aid, json.dumps(self.st))

    def _same_archive(self) -> None:
        if archive_id(self.d) != self.aid:
            raise OSError("the archive does not answer as the one this copy belongs to; nothing was removed")

    def _rename(self, a: str, b: str) -> None:
        """`a` gets the free name `b`. A share that says yes and did nothing is an error, too."""
        size = self.d.there(a)
        self.d.move(a, b)
        if self.d.there(a) is not None or self.d.there(b) != size:
            raise OSError(f"{a} could not be renamed to {b}")

    def _remove(self, rel: str) -> None:
        self._same_archive()
        self.d.take_away(rel)
        if self.d.there(rel) is not None:
            raise OSError(f"{rel} could not be removed")

    # the note ------------------------------------------------------------------------------
    def _note(self) -> dict:
        """What CAPTURE.json says; {} when it is not there or cannot be understood."""
        if self.d.there(NOTE) is None:
            return {}
        with self.d.open_read(NOTE) as f:
            raw = f.read()
        try:
            o = json.loads(raw.decode("utf-8"))
        except ValueError:
            return {}
        return o if isinstance(o, dict) else {}

    def _say(self, entry: dict, where: str, **more) -> None:
        if where == NAME:
            entry = {**entry, "when": self.d.when(NAME)}
        o = {**entry, "copy": where, **more,
             "about": f"The copy of a capture store. Where {NAME} is missing, the file named here is the copy."}
        if where != NAME and (was := self._is_now()):      # what capture.sqlite is, as long as it is the one before
            o["before"] = was
        self.d.write_text(NOTE, json.dumps(o, indent=1) + "\n")
        self.d.sync(NOTE)
        if self._note() != o:
            raise OSError(f"{NOTE} did not read back; the copy before stays")

    def _is_now(self) -> dict:
        """What CAPTURE.json says of the file that is capture.sqlite now; {} when it says nothing of it."""
        note = self._note()
        e = note if note.get("copy") == NAME else note.get("before")
        if not isinstance(e, dict) or not e.get("store") or e.get("bytes") != self.d.there(NAME) or \
                not all(isinstance(e.get(k), (int, float)) for k in ("rows", "top", "when")) or \
                abs(self.d.when(NAME) - e["when"]) > NEAR:
            return {}
        return {k: e.get(k) for k in ENTRY}

    # may it be replaced ----------------------------------------------------------------------
    def stays(self) -> str:
        """Why the copy that is there is not to be replaced by one of this store; "" when it may be."""
        size = self.d.there(NAME)
        if size is None:
            return ""
        was, now = self._is_now(), self.now
        if not was:                        # an earlier version wrote it, or the note is cut off
            if not self._before(NAME):
                return "nothing says that it is of this router's capture store"
            return f"it is {size:,} bytes, and the store has only {now['bytes']:,}" \
                if size > 2 * now["bytes"] + SPARE and not self._pruned(self.d.when(NAME)) else ""
        if was["store"] != now["store"]:
            return "it is the copy of another capture store"
        if int(was["top"] or 0) > now["top"]:
            return f"it goes up to record {was['top']:,}, and the store only to {now['top']:,}"
        if int(was["rows"] or 0) > 2 * (now["rows"] + self._pruned(was.get("made") or 0)) + FEW:
            return f"it has {was['rows']:,} records, and the store only {now['rows']:,}"
        return ""

    def _pruned(self, since: float) -> int:
        """Records that retention put into the archive's own pieces since a copy was made: they are not lost."""
        ensure_index(self.db)
        r = self.db.query_one("SELECT SUM(rows) AS n FROM archive_segments WHERE archive_id=? AND kind='capture' AND created>=?",
                              (self.aid, since - 86400)) or {}
        return int(r.get("n") or 0)

    def _before(self, rel: str) -> bool:
        """Whether this router put something on this archive before that file was written."""
        if self.st.get("copied") or self.st.get("now"):
            return True
        ensure_index(self.db)
        r = self.db.query_one("SELECT MIN(created) AS t FROM archive_segments WHERE archive_id=?", (self.aid,)) or {}
        return bool(r.get("t")) and r["t"] < self.d.when(rel)

    def may(self) -> str:
        """`stays`, and an error when one was set aside not long ago: asked before a new copy is made, and
        once more before it takes its place."""
        size = self.d.there(NAME)
        is_ = (size, self.d.when(NAME)) if size is not None else None
        was, self.saw = self.saw, self.saw or is_
        why = MEANWHILE if was and is_ and (was[0] != is_[0] or abs(was[1] - is_[1]) > NEAR) else self.stays()
        late = next((a["name"] for a in self.st.get("aside") or [] if time.time() - a["at"] < APART * 86400
                     and self.d.there(a["name"]) is not None), "") if why else ""
        if late:
            self._save(kept=why)
            raise OSError(f"capture.sqlite is kept: {why}. Two routers on one folder? Give each its own. "
                          f"If not, remove or move away {late}")
        if self.st.get("kept"):
            self._save(kept="")
        return why

    def _aside(self, rel: str, why: str) -> None:
        """Renamed to a dated name, whole. Nothing here ever removes it."""
        self._same_archive()
        to = f"capture/capture.{time.strftime('%Y-%m-%d')}.{uuid.uuid4().hex[:4]}.sqlite"
        self._save(aside=[*(self.st.get("aside") or []), {"name": to, "at": time.time(), "why": why, "told": False}])
        self._rename(rel, to)

    def news(self) -> tuple:
        """([a copy that was set aside and not told yet], [names of those the owner has removed], what told()
        keeps when both were said)."""
        new, gone, left = [], [], []
        for a in self.st.get("aside") or []:
            size = self.d.there(a["name"])
            if size is None:
                gone.append(a["name"])
                continue
            if not a["told"]:
                new.append({**a, "bytes": size})
            left.append({**a, "told": True})
        if gone:
            self._same_archive()
        return new, gone, left

    def told(self, left: list) -> None:
        self._save(aside=left)

    def beside(self) -> dict:
        """The other files that hold a copy or a part of one: {"aside": [names], "unknown": [names]}."""
        mine = {p.rsplit("/", 1)[1] for p in (NAME, self.new, *(self.st.get("parts") or []), (self.st.get("old") or {}).get("name") or NAME)}
        got = [n for n in self.d.names(HOME) if n.startswith("capture.") and n not in mine]
        return {"aside": sorted(n for n in got if ASIDE.fullmatch(n)), "unknown": sorted(n for n in got if not ASIDE.fullmatch(n))}

    # an earlier run ------------------------------------------------------------------------
    def _is(self, rel: str, *entries) -> dict:
        """The entry whose file `rel` is, read whole; {} when it is none of them."""
        entries = [e for e in entries if isinstance(e, dict) and e.get("sha256")]
        size = self.d.there(rel) if entries else None
        if size is None or size not in [e.get("bytes") for e in entries]:
            return {}
        sha, n, _ = read_back(self.d, rel)
        return next((e for e in entries if (e["sha256"], e.get("bytes")) == (sha, n)), {})

    def first(self) -> None:
        """Finishes what an earlier run began, and removes what it left."""
        d, new = self.d, self.st.get("new")
        if new and d.there(self.new) is None:  # read back whole, and then it broke off
            if self._is(new["part"], new):
                self._same_archive()
                self._rename(new["part"], self.new)
            elif self._is(NAME, new):
                self._say({k: new.get(k) for k in ENTRY}, NAME)
                self._save(new=None, now=new)
            else:
                self._same_archive()
                self._save(new=None)
        if d.there(self.new) is not None:
            note = self._note()
            whole = self._is(self.new, self.st.get("new"), note if note.get("copy") == self.new else None)
            if d.there(NAME) is not None and d.when(NAME) > d.when(self.new):
                pass                           # written since: the one that waits is older, both stay for now
            elif whole:
                self.may()
                self._place({k: whole.get(k) for k in ENTRY})
            elif self._is(NAME, self.st.get("now")):
                self._remove(self.new)
        self._before_goes()
        self.drop()

    def clear(self) -> None:
        """Takes away the parts this router wrote, by their names, but one that was read back whole."""
        whole = (self.st.get("new") or {}).get("part")
        for p in [x for x in self.st.get("parts") or [] if x != whole]:
            if self.d.there(p) is not None:
                self._remove(p)
            self._same_archive()
            self._save(parts=[x for x in self.st["parts"] if x != p])

    def drop(self) -> None:
        """What was not finished goes; if the share does not let it, next time."""
        try:
            self.clear()
        except Exception as e:                                    # noqa: BLE001
            log.info("training archive: a part of the capture copy is removed at the next run (%s)", type(e).__name__)

    # this run ------------------------------------------------------------------------------
    def begin(self) -> str:
        """The name to write the new copy under."""
        self.saw = None
        self.may()
        part = f"{NAME}.{uuid.uuid4().hex[:8]}.part"
        self._save(parts=[*(self.st.get("parts") or []), part])
        return part

    def finish(self, part: str, copy: dict, sent: tuple = ()) -> None:
        """`part` was written whole and sent to the disk: read back, and put in place. `copy` is what
        checked() said of it, `sent` the (sha256, bytes) of what it was copied from; without it SQLite wrote
        it there and looked through it."""
        sha, size, _ = read_back(self.d, part)
        if sent and (sha, size) != tuple(sent):
            raise OSError(f"the new copy read back from the archive differs ({size} bytes, expected {sent[1]}); "
                          "the one before stays")
        entry = {"sha256": sha, "bytes": size, "rows": copy["rows"], "top": copy["top"], "store": self.now["store"],
                 "made": time.time()}
        self.now = {**self.now, "rows": copy["rows"], "top": copy["top"]}
        self._same_archive()
        self._save(new={**entry, "part": part})
        if self.d.there(self.new) is not None:     # an older one of this store: this one is whole
            self._say(entry, part)
            self._remove(self.new)
        self._say(entry, self.new, written_as=part)
        self._rename(part, self.new)
        self._place(entry)
        self.clear()
        if self.d.there(EARLIER) is not None and self._before(EARLIER):
            self._remove(EARLIER)

    def _place(self, entry: dict) -> None:
        """capture.new.<store>.sqlite, read back whole a moment ago, becomes capture.sqlite."""
        d = self.d
        if d.there(self.new) != entry["bytes"]:
            raise OSError(f"{self.new} is not there as it was written; the copy before stays")
        if self._note().get("sha256") != entry["sha256"]:
            self._say(entry, self.new)
        d.sync(self.new)
        self._before_goes(now=entry)
        self._same_archive()
        if d.there(NAME) is not None:
            seen = {"name": f"{NAME}.{uuid.uuid4().hex[:8]}.old", "bytes": d.there(NAME), "when": d.when(NAME)}
            why = self.may()
            if why:
                self._aside(NAME, why)
            else:
                self._save(old=seen)
                self._rename(NAME, seen["name"])
        self._rename(self.new, NAME)
        d.sync(NAME)
        self._say(entry, NAME)
        self._save(new=None, now=entry)
        self._before_goes()

    def _before_goes(self, now: dict = {}) -> None:                 # noqa: B006
        """The copy before, out of the way since step 4: removed when it is the file that was looked at then,
        else set aside. `now`: the new copy, which waits beside it; without it, it is capture.sqlite."""
        old, d = self.st.get("old"), self.d
        if not old:
            return
        size = d.there(old["name"])
        if size is None:
            self._same_archive()
        elif not now and d.there(NAME) is None:
            self._rename(old["name"], NAME)                      # the new one is gone: this is the copy
        elif not now and d.there(NAME) != (self.st.get("now") or {}).get("bytes"):
            return
        elif size == old["bytes"] and abs(d.when(old["name"]) - old["when"]) <= NEAR:
            self._remove(old["name"])
        else:
            self._aside(old["name"], MEANWHILE)
        self._save(old=None)
