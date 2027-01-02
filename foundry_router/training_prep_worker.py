"""The worker behind training_prep.py (v0.181.159): a process of its own.

    python -m foundry_router.training_prep_worker --capture <capture.sqlite>
        --store <dir> --out <dir> --status <file> [--router-db <foundry.sqlite>]
        [--unbound chat] [--max-tokens 32768] [--pause 0.02]

It reads the router's capture store (read-only, a few hundred records at a time,
never one long read), keeps what it has read in a training store of its own
(each message once), and writes the keep-everything dataset from it
(foundry_training.sessions). A process, not a thread: unpacking and re-reading
hundreds of thousands of conversations is CPU work, and in a thread it would
take the router's interpreter from the chats it is serving. It runs at low
priority, rests between batches, picks up where the last run stopped, and stops
when its status file's folder gains a `prep.stop` file.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Optional

PAGE = 200


class _RouterDb:
    """The router's database for this process: read-only, one short read at a time."""

    def __init__(self, conn):
        self.conn = conn

    def query(self, sql: str, args=()) -> list:
        return [dict(r) for r in self.conn.execute(sql, tuple(args)).fetchall()]


def router_db(path: str) -> Optional[_RouterDb]:
    """None when there is none, or it is from before requests were rated."""
    if not path or not os.path.exists(path):
        return None
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
    c.row_factory = sqlite3.Row
    db = _RouterDb(c)
    if len(db.query("SELECT name FROM sqlite_master WHERE type='table' AND name IN "
                    "('request_log', 'response_feedback')")) < 2:
        c.close()
        return None
    return db


def capture_rows(path: str, after_id: int, pause: float, should_stop, unreadable=None, db=None):
    """Capture records after `after_id`, oldest first, PAGE at a time: each page is
    its own short read, so the router's store is never held open for the run.
    `db` (v0.181.416): the router's own, for how each call ended and was rated."""
    from foundry_training.adapters.foundry import before_unclean
    from foundry_training.blobs import BlobStore

    from .client_auth import private
    from .training_quality import attach
    while not should_stop():
        c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
        c.row_factory = sqlite3.Row
        try:
            rows = [dict(r) for r in c.execute(
                f"SELECT * FROM capture_records WHERE id > ?{before_unclean(c)} ORDER BY id LIMIT ?",
                (after_id, PAGE))]
            if not rows:
                return
            unpack = lambda v: v                                  # noqa: E731
            if c.execute("SELECT 1 FROM sqlite_master WHERE name='blobs'").fetchone():
                class _Ro:
                    def q(self, sql, args=()):
                        return [dict(x) for x in c.execute(sql, tuple(args)).fetchall()]
                unpack = BlobStore(_Ro()).unpack
            good = []
            for d in rows:
                if private(d):
                    continue                 # recall and the training sets read this store
                # v0.181.372 (05/T7): one record that cannot be read is counted and passed over;
                # before, it stopped this build and every later one at the same place
                try:
                    d["body"] = unpack(json.loads(d["body"] or "{}"))
                    d["redaction"] = json.loads(d["redaction"] or "{}")
                except Exception as e:                            # noqa: BLE001 (a damaged blob too)
                    if unreadable is not None:
                        unreadable.append({"id": d["id"], "error": f"{type(e).__name__}: {e}"[:200]})
                    continue
                good.append(d)
        finally:
            c.close()
        if db is not None:
            attach(db, good)
        for d in good:
            yield d
        after_id = rows[-1]["id"]
        if pause:
            time.sleep(pause * len(rows))


class _Kept:
    """What the ingest step reads from a redaction pass that changed nothing."""
    count = 0

    @staticmethod
    def status() -> str:
        return "clean"

    @staticmethod
    def kinds() -> list:
        return []


class _AlreadyRedacted:
    """v0.181.161: the capture store's records were redacted when the router wrote
    them, and the dataset export redacts once more with the secrets known then.
    Redacting a third time in between was 70 % of the run (measured on the live
    store: 300 records, 127 MB of text, 41 s, of which 29 s in the redactor)."""

    @staticmethod
    def obj(payload):
        return payload, _Kept()


def outcome_rows(db_path: str, after_id: int):
    if not db_path or not os.path.exists(db_path):
        return
    c = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30)
    c.row_factory = sqlite3.Row
    try:
        if not c.execute("SELECT 1 FROM sqlite_master WHERE name='training_outcomes'").fetchone():
            return
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM training_outcomes WHERE id > ? ORDER BY id", (after_id,))]
    finally:
        c.close()
    for r in rows:
        try:
            r["evidence"] = json.loads(r["evidence"]) if isinstance(r.get("evidence"), str) else r.get("evidence")
        except ValueError:
            pass
        yield r


def bench_sources(folder: str) -> dict:
    """The conversations (and, for suites from before v0.181.372, the tasks) the router's
    bench cases were cut from."""
    conv, tasks = set(), set()
    for f in sorted(Path(folder).glob("*.jsonl")) if folder else []:
        try:
            with f.open(encoding="utf-8") as fh:
                for line in fh:
                    try:
                        c = json.loads(line)
                    except ValueError:
                        continue
                    if c.get("conversation_id"):
                        conv.add(str(c["conversation_id"]))
                    elif c.get("task_id"):
                        tasks.add(str(c["task_id"]))
        except OSError:
            continue
    return {"conversations": sorted(conv), "tasks": sorted(tasks)}


def _watch(base: Path, every: float = 2.0):
    """v0.181.397: called after each session of an export; ends it before the disk is full
    (the calls that come in meanwhile are written to the same one)."""
    from foundry_router import training_prep
    seen = [0.0]

    def tick():
        if time.monotonic() - seen[0] < every:
            return
        seen[0] = time.monotonic()
        free = training_prep._free_at(base)
        if free is not None and free < training_prep.TAKE_IN_ROOM:
            raise OSError(f"stopped while the version was written: only {free / 1e9:.1f} GB were "
                          "left on the router's disk")
    return tick


def write_version(store, base: Path, name: str, max_tokens: int, nested: str = "json",
                  today: str = "", leave_out: Optional[dict] = None,
                  bench: Optional[dict] = None, known_secrets=(), known=None,
                  worked_examples: bool = True, leave_out_writers=()) -> dict:
    """v0.181.297: the dataset as a dated version, base/<yyyy-mm-dd>[.N]/, written
    under a temporary name and renamed when complete; an existing version is never
    written into. A build whose data files are the same as the newest version's is
    not kept (its temporary folder is removed) and the newest stays LATEST."""
    import shutil

    from foundry_router import training_prep
    from foundry_training import sessions
    base.mkdir(parents=True, exist_ok=True)
    day = today or time.strftime("%Y-%m-%d", time.gmtime())
    tmp = base / f".{day}.tmp-{os.getpid()}-{int(time.time())}"
    if tmp.exists():
        shutil.rmtree(tmp)
    lo = leave_out or {}
    from foundry_training import fixed_sprints
    fixed_sprints.keep(store, lo.get("tests"))
    gone = set(lo.get("projects") or [])
    # v0.181.331 (D43): each call is tested against the time a user owned its project or key
    test = training_prep.span_test(lo)
    try:
        m = sessions.export(store, list(store.projects()), name=name,
                            max_tokens=max_tokens, out_dir=str(tmp), nested=nested,
                            log=lambda s: None, leave_out_call=test, hide_projects=gone,
                            bench=bench, known_secrets=known_secrets, tick=_watch(base),
                            known=known, worked_examples=worked_examples,
                            leave_out_writers=leave_out_writers)
        calls = int((m.get("skipped") or {}).get("left_out_user", 0))
        if test is not None and (gone or lo.get("clients") or calls):
            # how much was left out, never whose
            m["left_out"] = {"projects": len(gone & set(store.projects())),
                             "keys": len(lo.get("clients") or []), "calls": calls}
        prev = training_prep.versions(base)
        if prev:
            try:
                old = json.loads((prev[-1] / "manifest.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                old = {}
            same = ("sha256", "max_tokens", "nested_fields", "reasoning_included", "tools")
            if old.get("sha256") and all(old.get(k) == m.get(k) for k in same):
                shutil.rmtree(tmp, ignore_errors=True)     # our own temporary copy of the same data
                return {**old, "path": str(prev[-1]), "version": prev[-1].name, "unchanged": True}
        n, final = 1, base / day
        while final.exists():
            n += 1
            final = base / f"{day}.{n}"
        m["version"] = final.name
        with open(tmp / "manifest.json", "w", encoding="utf-8") as f:
            json.dump({k: v for k, v in m.items() if k != "path"}, f, indent=2)
        os.rename(tmp, final)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)         # unfinished, and our own: a full disk gets it back
        raise
    latest_tmp = base / f".{training_prep.LATEST}.tmp"
    latest_tmp.write_text(final.name, encoding="utf-8")
    os.replace(latest_tmp, base / training_prep.LATEST)
    m["path"] = str(final)
    return m


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="foundry_router.training_prep_worker")
    ap.add_argument("--capture", required=True)
    ap.add_argument("--store", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--status", required=True)
    ap.add_argument("--router-db", default="")
    ap.add_argument("--incoming", default="", help="spool of records sent by other machines")
    ap.add_argument("--unbound", default="chat")
    ap.add_argument("--name", default="all-sessions")
    ap.add_argument("--max-tokens", type=int, default=32768)
    ap.add_argument("--pause", type=float, default=0.02)
    ap.add_argument("--nested", choices=("json", "object"), default="json",
                    help="tools and meta as JSON strings (json, default) or as objects")
    ap.add_argument("--bench", default="", help="folder of the router's bench suites")
    ap.add_argument("--leave-out", default="",
                    help="JSON file {projects, clients} the dataset leaves out (D15)")
    ap.add_argument("--no-worked-examples", action="store_true",
                    help="leave out the worked example a first prompt may hold")
    ap.add_argument("--leave-out-writer", action="append", default=[],
                    help="a model whose replies stay out of the dataset, * = anything")
    ap.add_argument("--take-in-only", action="store_true",
                    help="read what is new into the store and write no dataset version")
    ap.add_argument("--secrets-stdin", action="store_true",
                    help="read a JSON list of known secrets to blank from standard input")
    a = ap.parse_args(argv)
    try:
        known = json.loads(sys.stdin.buffer.read()) if a.secrets_stdin else []
    except (OSError, ValueError):
        known = None                     # said below, in the status
    try:
        os.nice(10)
    except (AttributeError, OSError):
        pass
    status_path = Path(a.status)
    stop_file = status_path.parent / "prep.stop"
    st = {"state": "running", "phase": "reading", "started": time.time(), "pid": os.getpid(),
          "records": 0, "new_events": 0, "error": "", "building": not a.take_in_only}
    try:                                   # what the router wrote down about the last build
        was = json.loads(status_path.read_text(encoding="utf-8"))
        st.update({k: was[k] for k in ("built", "tried", "dataset") if k in was})
    except (OSError, ValueError, TypeError):
        pass
    last_write = [0.0]

    def save(force=False):
        if not force and time.time() - last_write[0] < 2:
            return
        last_write[0] = time.time()
        st["at"] = time.time()
        tmp = status_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(st), encoding="utf-8")
        os.replace(tmp, status_path)

    def should_stop():
        return stop_file.exists()

    save(True)
    try:
        if not isinstance(known, list):
            raise ValueError("the list of known secrets did not arrive, so nothing is built")
        leave_out = None
        if a.leave_out:
            # v0.181.326 (D15): read first; a list that cannot be read stops the run before
            # anything is read or written
            try:
                leave_out = json.loads(Path(a.leave_out).read_text(encoding="utf-8"))
            except (OSError, ValueError) as e:
                raise ValueError(f"the leave-out list cannot be read: {e}") from None
            if not isinstance(leave_out, dict):
                raise ValueError("the leave-out list cannot be read: not an object")
            try:
                Path(a.leave_out).unlink()       # it names users: read once, never kept
            except OSError:
                pass
        from foundry_training.adapters import foundry
        from foundry_training.ingest import Ingestor
        from foundry_training.store import TrainingStore
        store = TrainingStore(a.store, allow_in_repo=True)
        if a.incoming:
            # v0.181.162: what other machines sent (training_mirror.py). First, so a run
            # that is stopped later has still taken in what was waiting.
            from foundry_router import training_mirror, training_prep
            st["phase"] = "records from other machines"
            save(True)
            st["mirror"] = training_mirror.ingest(store, Path(a.incoming), log=lambda s: None,
                                                  stop=should_stop,
                                                  build=training_prep.needs(Path(a.out) / a.name, st.get("dataset")))
            st["phase"] = "reading"
            save(True)
        ing = Ingestor(store)
        ing.redactor = lambda extra_domains=(): _AlreadyRedacted()
        key = "foundry:capture"
        st["from"] = int(store.checkpoint(key) or 0)

        def counted(rows):
            for r in rows:
                st["records"] += 1
                st["through"] = r["id"]
                save()
                yield r
        unreadable: list = []
        rdb = router_db(a.router_db)
        c = ing.run(key, foundry.records(counted(capture_rows(a.capture, st["from"], a.pause,
                                                              should_stop, unreadable, rdb)),
                                         None, a.unbound),
                    foundry.normalize, cursor_of=lambda rid, payload: payload.get("id") or 0)
        st["new_events"] = c.get("new_events", 0)
        st["unreadable"] = len(unreadable)
        st["unreadable_first"] = unreadable[:5]
        st["skipped"] = c.get("skipped", 0)
        okey = "foundry-outcomes:router"
        o = ing.run(okey, foundry.outcome_records(outcome_rows(a.router_db, int(store.checkpoint(okey) or 0))),
                    foundry.normalize_outcome, cursor_of=lambda rid, payload: payload.get("id") or 0)
        st["outcomes"] = o.get("new_events", 0)
        if should_stop():
            st.update(state="stopped", phase="", finished=time.time())
            save(True)
            return 0
        if a.take_in_only:
            st.update(state="done", phase="", finished=time.time(), took_in_only=True)
            save(True)
            return 0
        from foundry_router import training_prep
        # what was just taken in used room too
        why = training_prep.no_room_at(Path(a.out) / a.name, st.get("dataset"))
        if why:
            raise OSError(why)
        st["phase"] = training_prep.WRITING
        save(True)
        from foundry_router.training_quality import Known
        m = write_version(store, Path(a.out) / a.name, a.name, a.max_tokens, a.nested,
                          leave_out=leave_out, bench=bench_sources(a.bench), known_secrets=known,
                          known=Known(rdb) if rdb is not None else None,
                          worked_examples=not a.no_worked_examples,
                          leave_out_writers=a.leave_out_writer)
        st.update(state="done", phase="", finished=time.time(), built=time.time(),
                  dataset={k: m.get(k) for k in ("path", "sessions", "conversations", "examples",
                                                 "tokens", "tiers", "skipped", "files", "version",
                                                 "unchanged")})
        # who wrote what is in it, for the page (the most turns first)
        st["dataset"]["models"] = dict(list((m.get("models") or {}).items())[:60])
        if a.leave_out_writer:             # how many that costs which nobody asked for by name
            st["dataset"]["writer_not_known"] = m.get("conversations_with_a_writer_not_known", 0)
        if m.get("left_out"):
            st["dataset"]["left_out"] = m["left_out"]
        save(True)
        return 0
    except BaseException as e:                                    # noqa: BLE001
        import traceback
        st.update(state="error", phase="", finished=time.time(), error_ts=time.time(),
                  error=f"{type(e).__name__}: {e}"[:600], trace=traceback.format_exc()[-1200:])
        save(True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
