"""Data management: per-table stats, retention pruning, export, clearing.

Everything Foundry records lives in one SQLite file. This module lets the
operator (Logs -> Data) see how big each table is, keep log tables bounded
(`data_retention.days`), export any table — or all of them as one zip — as
JSONL / CSV / JSON for analysis by an AI or a spreadsheet, and clear log
tables. The `kv` table is never exported: it holds auth tokens.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import tempfile
import zipfile
from datetime import datetime, timedelta, timezone
from typing import Optional

from .db import Database
from .history import TABLES

log = logging.getLogger(__name__)

# Never exported or cleared: holds Meridian / gateway auth tokens.
# The player walk's list is for its own page only (player_walk.py).
PRIVATE_TABLES = {"kv", "sqlite_sequence", "walk_rows", "walk_runs", "walk_shots", "walk_log"}
# Append-only logs: safe to prune by age and to clear. Everything else is
# configuration or learned state (personas, models, pricing, eval prompts…)
# — exportable, never cleared from here.
LOG_TABLES = {"request_log", "perf_samples", "server_samples", "event_log", "claude_usage_log",
              "response_feedback", "tool_call_log", "review_log", "eval_runs",
              "eval_results", "semantic_cache", "mcp_call_log", "agent_runs",
              "interventions", "assist_turns", "brain_calls"}
_TS_COLS = ("ts", "created_at", "started_at", "updated_at", "last_updated")
FORMATS = ("jsonl", "csv", "json")


def _shadow(db: Database) -> set:
    """A virtual table and the tables it keeps for itself.

    A full-text index (recall_fts) is one name in the schema and several tables
    on disk - `_config`, `_data`, `_docsize`, `_idx` - which are its private
    business: they have no rowid to order by, their contents mean nothing on
    their own, and exporting or pruning them would corrupt the index. They are
    found from the schema rather than from a list of suffixes, so the next
    virtual table needs no edit here (v0.181.179)."""
    names = [r["name"] for r in db.query(
        "SELECT name FROM sqlite_master WHERE type='table'")]
    virtual = [r["name"] for r in db.query(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND sql LIKE 'CREATE VIRTUAL TABLE%'")]
    out = set(virtual)
    for v in virtual:
        out.update(n for n in names if n.startswith(v + "_"))
    return out


def tables(db: Database) -> list[str]:
    rows = db.query("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
    hidden = _shadow(db) | PRIVATE_TABLES
    return [r["name"] for r in rows if r["name"] not in hidden
            and not r["name"].startswith("sqlite_")]


def _columns(db: Database, table: str) -> list[str]:
    return [r["name"] for r in db.query(f"PRAGMA table_info({table})")]


def _ts_sql(col: str) -> str:
    """A time column as a comparable datetime: ISO text in most tables, epoch
    seconds (REAL/INTEGER) in a few (usage_events)."""
    return (f"(CASE WHEN typeof({col}) IN ('real','integer') THEN datetime({col}, 'unixepoch') "
            f"ELSE datetime({col}) END)")


def ts_column(db: Database, table: str) -> Optional[str]:
    cols = _columns(db, table)
    return next((c for c in _TS_COLS if c in cols), None)


def _check(db: Database, table: str) -> None:
    if table not in tables(db):
        raise ValueError(f"unknown or private table: {table!r}")


def stats(db: Database, retention: Optional[dict] = None) -> list[dict]:
    out = []
    # counting a large table reads all of it: on the second connection, so the request
    # path's lock is not held meanwhile (the caller runs this off the event loop)
    read = getattr(db, "ro_query", None) or db.query
    for t in tables(db):
        ts = ts_column(db, t)
        row = (read(
            f"SELECT COUNT(*) AS n" + (f", MIN({ts}) AS oldest, MAX({ts}) AS newest" if ts else "")
            + f" FROM {t}") or [None])[0]
        out.append({"table": t, "rows": row["n"] if row else 0,
                    "ts_column": ts, "oldest": (row or {}).get("oldest"),
                    "newest": (row or {}).get("newest"),
                    "log": t in LOG_TABLES,
                    "retention_days": (retention or {}).get(t, 0) if t in LOG_TABLES else None})
    return out


def _cutoff(hours: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")


def _rows(db: Database, table: str, hours: float = 0, limit: int = 0,
          where: Optional[dict] = None):
    """The rows as a stream (Database.ro_iter): v0.181.372, an export of a large table held the
    lock every request waits for, and the whole table in memory."""
    _check(db, table)
    cols = set(_columns(db, table))
    q, args = f"SELECT * FROM {table}", []
    conds = []
    ts = ts_column(db, table)
    if hours and ts:
        conds.append(f"{_ts_sql(ts)} >= datetime(?)")
        args.append(_cutoff(hours))
    for k, v in (where or {}).items():
        if k in cols and v not in (None, ""):
            conds.append(f"{k} = ?")
            args.append(v)
    if conds:
        q += " WHERE " + " AND ".join(conds)
    q += f" ORDER BY {ts or 'rowid'}"
    if limit:
        q += " LIMIT ?"
        args.append(int(limit))
    read = getattr(db, "ro_iter", None) or db.query
    for r in read(q, args):              # blobs (embeddings) aren't text
        for k, v in list(r.items()):
            if isinstance(v, (bytes, bytearray, memoryview)):
                r[k] = f"<{len(bytes(v))} bytes>"
        yield r


def _write(rows, fmt: str, f) -> int:
    """`rows` into the text file `f`; how many there were."""
    n, w = 0, None
    if fmt == "json":
        f.write("[")
    for r in rows:
        if fmt == "csv":
            if w is None:
                w = csv.DictWriter(f, fieldnames=list(r.keys()))
                w.writeheader()
            w.writerow(r)
        elif fmt == "json":
            f.write((",\n" if n else "\n") + json.dumps(r, ensure_ascii=False, indent=1))
        else:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
        n += 1
    if fmt == "json":
        f.write("\n]" if n else "]")
    return n


def export(db: Database, table: str, fmt: str = "jsonl", hours: float = 0,
           limit: int = 0, where: Optional[dict] = None) -> str:
    buf = io.StringIO()
    _export_to(buf, db, table, fmt, hours, limit, where)
    return buf.getvalue()


def _export_to(f, db, table, fmt, hours, limit, where) -> None:
    if fmt not in FORMATS:
        raise ValueError(f"format must be one of {FORMATS}")
    _write(_rows(db, table, hours, limit, where), fmt, f)


def _to_file(suffix: str, write) -> str:
    """A temporary file made by `write(path)`; its path. Whoever sends it deletes it."""
    fd, path = tempfile.mkstemp(prefix="foundry-export-", suffix=suffix)
    os.close(fd)
    try:
        write(path)
    except BaseException:
        os.unlink(path)
        raise
    return path


def export_file(db: Database, table: str, fmt: str = "jsonl", hours: float = 0,
                limit: int = 0, where: Optional[dict] = None) -> str:
    """One table in a temporary file (its path): run it on a worker thread."""
    def write(path):
        with open(path, "w", encoding="utf-8", newline="") as f:
            _export_to(f, db, table, fmt, hours, limit, where)
    return _to_file(f".{fmt}", write)


def export_all_file(db: Database, fmt: str = "jsonl", hours: float = 0,
                    only: Optional[list] = None) -> str:
    """export_all in a temporary file (its path): run it on a worker thread."""
    return _to_file(".zip", lambda path: export_all(db, fmt, hours, only, path))


def export_all(db: Database, fmt: str = "jsonl", hours: float = 0,
               only: Optional[list] = None, path: str = "") -> bytes:
    """Every exportable table (or `only`) as one zip, plus a manifest.json
    describing the tables and their columns — enough for an AI to parse. Into the file
    `path` when it is given (then b"" is returned)."""
    if fmt not in FORMATS:
        raise ValueError(f"format must be one of {FORMATS}")
    buf = io.BytesIO()
    manifest = {"exported_at": datetime.now(timezone.utc).isoformat(),
                "window_hours": hours or None, "format": fmt, "tables": []}
    with zipfile.ZipFile(path or buf, "w", zipfile.ZIP_DEFLATED) as z:
        for t in tables(db):
            if only and t not in only:
                continue
            with z.open(f"{t}.{fmt}", "w", force_zip64=True) as raw, \
                    io.TextIOWrapper(raw, encoding="utf-8", newline="") as f:
                n = _write(_rows(db, t, hours), fmt, f)
            manifest["tables"].append({"table": t, "rows": n,
                                       "columns": _columns(db, t),
                                       "time_column": ts_column(db, t),
                                       "kind": "log" if t in LOG_TABLES else "state"})
        z.writestr("manifest.json", json.dumps(manifest, indent=1))
    return buf.getvalue()


def clear(db: Database, table: str, older_than_days: float = 0) -> int:
    """Delete rows from a LOG table — all of them, or those older than N days."""
    _check(db, table)
    if table not in LOG_TABLES:
        raise ValueError(f"{table} holds configuration/state, not logs — not clearable here")
    if table in TABLES and db.history is not None:
        db.history.catch_up()                # v0.181.428: what it does not have yet stays
    ts = ts_column(db, table)
    if older_than_days and ts:
        # log tables only grow at the new end: stop at the first slice with nothing old
        return db.delete_in_steps(table, f"{_ts_sql(ts)} < datetime(?)",
                                  (_cutoff(older_than_days * 24),), ordered=True)
    return db.delete_in_steps(table, "1=1")


def prune(db: Database, days: dict, gate=None) -> dict:
    """Apply retention: {table: days}; 0 / missing = keep.

    v0.181.297: with a `gate` (training_vault.Gate, what the router's retention and
    "Prune now" pass) a row goes only once its copy is verified on the training
    archive; a direct call without one deletes as before."""
    done = {}
    known = set(tables(db))
    for t, d in (days or {}).items():
        try:
            d = float(d or 0)
        except (TypeError, ValueError):
            continue
        if d <= 0 or t not in LOG_TABLES or t not in known:
            continue
        try:
            ts = ts_column(db, t)
            if gate is not None:
                if not ts:
                    continue                 # no time column: nothing is "older than N days"
                n = gate.table(db, t, f"{_ts_sql(ts)} < datetime(?)", (_cutoff(d * 24),),
                               ordered=True, kind=f"router-{t}")
            else:
                n = clear(db, t, older_than_days=d)
            if n:
                done[t] = n
        except Exception:                                         # noqa: BLE001
            log.exception("retention prune failed for %s", t)
    if done:
        db.log_event("info", "retention",
                     "pruned " + ", ".join(f"{t}: {n}" for t, n in done.items()))
    return done
