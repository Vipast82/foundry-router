"""Questions to the history file (v0.181.432): Monitor, History, and the admin chat's `history` tool.

history.py keeps the facts; this module only reads them. The questions are fixed (QUESTIONS), each for a period
of whole days, per connection, model, persona, program, project, sprint or role, and on request beside a second
period. Nothing a caller sends becomes SQL: names are compared as values, everything else is picked from lists.

What is missing stays missing. None means "not known" and is never turned into 0:
  a day without any call         a gap (the router or the history may have been off)
  no token figures               a group whose calls say no tokens at all; single ones are counted in a note
  no cache figure                a backend that does not report its cache counts as 0 in the file. So a
                                 connection's cache is known from the first day it ever reported one
  middle values                  from the single calls. Where there are very many, from a sample, and it says so
  no call in a period            where the period is known, that is a real 0 for calls and tokens

Reading holds nobody up: a connection of its own that can only read, one question at a time, LIMIT_S at most, on a
worker thread, and ended when nobody waits for it any more. Only an admin gets an answer (`refused`).
"""

from __future__ import annotations

import asyncio
import contextlib
import csv
import io
import re
import sqlite3
import statistics
import threading
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from .history import day_of, day_start

LIMIT_S = 15.0                 # one question, at most
LOOK_S = 0.2                   # how often it is looked whether somebody still waits for the answer
WAITING_MAX = 3                # questions that wait for the one before them
SAMPLE = 80_000                # single calls that are looked at for middle values ...
SCAN = 400_000                 # ... and that are read to find them, when a filter leaves few
ROWS = 100                     # lines of the table; the rest in one
LINES = 6                      # groups in a chart
FEW = 30                       # a middle value out of a sample says so when fewer calls of its group are in it
DAYS_MAX = 3660
LOW_POINTS, LOW_DAYS, LOW_TOKENS = 20, 5, 10_000     # a day far below the usual share (_low)

GROUPS = {"conn": ("connection", ("conn",)), "model": ("model", ("model",)),
          "route": ("model and connection", ("model", "conn")), "persona": ("persona", ("persona",)),
          "client": ("program", ("client",)), "project": ("project", ("project",)),
          "sprint": ("sprint", ("project", "sprint")), "role": ("role", ("role",))}
FILTERS = ("conn", "model", "persona", "client", "project", "sprint", "role")

# title, its usual group and days, what the table is sorted by, its columns, what two periods are compared by
QUESTIONS = {
    "cache": ("Does the cache work?", "conn", 30, "read",
              ("share", "read", "cached", "cache_new", "calls"), ("share", "read")),
    "tokens": ("What used up the week?", "sprint", 7, "new",
               ("new", "part", "cached", "written", "calls", "price"), ("new", "calls")),
    "sprint": ("What did a sprint cost?", "sprint", 30, "new",
               ("sessions", "calls", "new", "cached", "written", "hours", "price", "first", "last"), ("new", "hours", "price")),
    "speed": ("Is a model getting slower?", "route", 30, "calls",
              ("wait_mid", "wait_slow", "speed_mid", "speed_slow", "calls"), ("wait_mid", "speed_mid")),
    "errors": ("What fails?", "route", 30, "failed",
               ("calls", "failed", "failed_pct", "refused"), ("failed_pct", "failed")),
}
# label, unit (tok, n, pct, ms, tps, h, usd, ts), what it means
COLUMNS = {
    "share": ("From the cache", "pct", "The part of the tokens read that came from the prompt cache"),
    "read": ("Tokens read", "tok", "All tokens of the prompts, the ones from the cache too"),
    "cached": ("Read from the cache", "tok", "Tokens of the prompts that came from the cache"),
    "cache_new": ("New in the cache", "tok", "Tokens that were written into the cache; not every backend says so"),
    "written": ("Tokens written", "tok", "Tokens of the answers"),
    "new": ("New tokens", "tok", "Tokens read that did not come from the cache, and tokens written"),
    "part": ("Part of all", "pct", "Its part of all new tokens in this period"),
    "calls": ("Calls", "n", "Calls that were answered or failed"),
    "failed": ("Failed", "n", "Calls that were sent and failed"),
    "failed_pct": ("Failed, part", "pct", "Failed calls out of all calls"),
    "refused": ("Refused", "n", "Calls that a limit or a rule did not let through; they are not in Calls"),
    "hours": ("Model hours", "h", "The time the models worked, all calls added up, also those side by side"),
    "price": ("List price (estimate)", "usd", "What these tokens would cost at today's list prices. Not a bill"),
    "sessions": ("Sessions", "n", "Different sessions in this period"),
    "first": ("First call", "ts", "The first call in this period"),
    "last": ("Last call", "ts", "The last call in this period"),
    "wait_mid": ("Wait, middle", "ms", "Until the first token: half of the calls waited longer"),
    "wait_slow": ("Wait, slowest tenth", "ms", "One call in ten waited longer than this"),
    "speed_mid": ("Speed, middle", "tps", "Tokens per second while it writes: half of the calls were slower"),
    "speed_slow": ("Speed, slowest tenth", "tps", "One call in ten was slower than this"),
}
MARKS = ("version", "config", "stop", "go_on")
NOT_YOU = "This is for an admin who is not limited to projects."
_DAY = re.compile(r"\d{4}-\d\d-\d\d")
_SUMS = ("calls", "errors", "refused", "tokens_in", "tokens_cached", "tokens_cache_new", "tokens_out", "wall_ms")

_one = threading.Lock()
_queue = threading.BoundedSemaphore(WAITING_MAX)


class Bad(ValueError):
    """A question that cannot be asked like this."""


class NotNow(Exception):
    """No answer this time, and why, in words for the owner."""
    code = "not_now"


class TooLong(NotNow):
    code = "too_long"


class Ended(NotNow):
    """The page was left or asks something else: nobody reads this."""
    code = "ended"


# ------------------------------------------------------------------------------ what is asked

def _day(value: Any, name: str) -> str:
    t = str(value or "")
    try:
        if _DAY.fullmatch(t) and date.fromisoformat(t).year >= 2000:
            return t
    except ValueError:
        pass
    raise Bad(f"{name}: a day like 2027-01-31")


def _plus(day: str, n: int) -> str:
    return (date.fromisoformat(day) + timedelta(days=n)).isoformat()


def _span(a: str, b: str) -> int:
    return (date.fromisoformat(b) - date.fromisoformat(a)).days + 1


def parse(given: dict, today: str) -> dict:
    """The question as it is asked, every part checked. days=0: all there is."""
    known = ("q", "by", "days", "from", "to", "compare", "before_from", "before_to", "bench", *FILTERS)
    p = {k: v for k, v in given.items() if v not in (None, "")}
    if set(p) - set(known):
        raise Bad("only these can be asked with: " + ", ".join(known))
    q = str(p.get("q") or "cache")
    if q not in QUESTIONS:
        raise Bad("q: one of " + ", ".join(QUESTIONS))
    by = str(p.get("by") or QUESTIONS[q][1])
    if by not in GROUPS:
        raise Bad("by: one of " + ", ".join(GROUPS))
    if q == "sprint":
        by = "sprint"
    for k in FILTERS:
        try:
            str(p.get(k, "")).encode()
        except UnicodeEncodeError:
            raise Bad(f"{k}: this name cannot be written as text") from None
    out = {"q": q, "by": by, "bench": str(p.get("bench", "")).lower() in ("1", "true", "yes"),
           "only": {k: str(p[k])[:200] for k in FILTERS if k in p}, "before": None}
    if "from" in p or "to" in p:
        b = _day(p.get("to") or today, "to")
        a = _day(p["from"], "from") if "from" in p else _plus(b, 1 - QUESTIONS[q][2])
    else:
        try:
            n = int(float(p.get("days", QUESTIONS[q][2])))
        except (TypeError, ValueError, OverflowError):
            raise Bad(f"days: a whole number up to {DAYS_MAX}, 0 = all there is") from None
        if not 0 <= n <= DAYS_MAX:
            raise Bad(f"days: a whole number up to {DAYS_MAX}, 0 = all there is")
        a, b = (_plus(today, 1 - n) if n else "", today)
    if a and a > b:
        raise Bad("the period ends before it begins")
    if a > today:
        raise Bad("this period has not begun yet")
    b = min(b, today)
    if a and _span(a, b) > DAYS_MAX:
        raise Bad(f"at most {DAYS_MAX} days")
    out.update({"from": a, "to": b})
    if p.get("before_from") or p.get("before_to"):
        x, y = _day(p.get("before_from"), "before_from"), min(_day(p.get("before_to"), "before_to"), today)
        if x > y or _span(x, y) > DAYS_MAX:
            raise Bad("the period to compare with ends before it begins, or is too long")
        out["before"] = (x, y)
    elif str(p.get("compare", "")).lower() in ("before", "1", "true", "yes"):
        if not a:
            raise Bad("all there is has nothing before it: choose a period to compare")
        out["before"] = (_plus(a, -_span(a, b)), _plus(a, -1))
    elif "compare" in p and str(p["compare"]).lower() not in ("0", "false", "no"):
        raise Bad("compare: before, or give before_from and before_to")
    return out


# --------------------------------------------------------------------------------- the file

@contextlib.contextmanager
def _reader(path: str, stop: Optional[threading.Event] = None):
    """A connection that can only read, for one question: one view of the file for all of it, and an
    end after LIMIT_S, or as soon as `stop` is set."""
    stop = stop or threading.Event()
    if not _queue.acquire(blocking=False):
        raise NotNow("other questions are still being answered: try again in a moment")
    try:
        got, end = False, time.monotonic() + LIMIT_S
        while not got and not stop.is_set():
            left = end - time.monotonic()
            got = _one.acquire(timeout=max(0.0, min(0.1, left)))
            if left <= 0:
                break
    finally:
        _queue.release()
    if not got and stop.is_set():
        raise Ended("nobody waits for this answer any more")
    if not got:
        raise NotNow("another question is still being answered: try again in a moment")
    con = None
    try:
        con = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=5,
                              check_same_thread=False, isolation_level=None)
        con.row_factory = sqlite3.Row
        end = time.monotonic() + LIMIT_S
        con.set_progress_handler(lambda: stop.is_set() or time.monotonic() > end, 20_000)
        con.execute("PRAGMA temp_store=MEMORY")
        con.execute("BEGIN")
        yield con
    except sqlite3.DatabaseError as e:
        if stop.is_set():
            raise Ended("nobody waits for this answer any more") from None
        if "interrupt" in str(e):
            raise TooLong(f"this took longer than {LIMIT_S:g} seconds and was ended: choose a shorter period, or ask again") from None
        raise NotNow(f"the history file cannot be read ({type(e).__name__}; docs/HISTORY.md says what to do)") from None
    finally:
        if con is not None:
            con.close()
        _one.release()


def _name(by: str, key: tuple) -> str:
    if by == "route":
        return f"{key[0] or '(no model)'} on {key[1] or '(no connection)'}"
    if by == "sprint":
        return " / ".join(x for x in (key[0], key[1] or "(no sprint)") if x)
    return key[0] or f"(no {GROUPS[by][0]})"


def _plain(name: Any) -> str:
    """A model's name so that the ways to write it are one: claude-opus-4-8, anthropic/claude-opus-4.8, Claude Opus 4.8."""
    t = re.sub(r"\[[^\]]*\]|:.*$", "", str(name or "").lower().rpartition("/")[2])
    return re.sub(r"[^a-z0-9]", "", re.sub(r"-(20\d{6}|\d{4}-\d\d-\d\d)$", "", t))


def prices_of(services: list) -> dict:
    """{a model's plain name: its price} from the Cost page's table."""
    out: dict = {}
    for s in services:
        for n in (s.get("name"), s.get("source_id")):
            if _plain(n) and s.get("input_per_1m") is not None and s.get("output_per_1m") is not None:
                out.setdefault(_plain(n), s)
    return out


class _Period:
    """What one question needs from one period. Sums come from `days` (read once, into a small table of
    the question's own), middle values from `calls`."""

    def __init__(self, c, p: dict, a: str, b: str, prices: dict):
        self.c, self.p, self.a, self.b, self.prices = c, p, a, b, prices
        self.q, self.by, self.keys = p["q"], p["by"], GROUPS[p["by"]][1]
        self.step, self.sample, self.only, self.args = 1, False, "", []
        for k, v in p["only"].items():
            self.only += f" AND {k} = ?"
            self.args.append(v)
        self.k = ", ".join(f"COALESCE({x},'') AS {x}" for x in self.keys)
        self.g = ", ".join(self.keys)
        # the benchmarks' calls and those of no sprint stand in `mine` too: the notes count them
        self.out = ("" if p["bench"] else " AND bench = 0") + (" AND sprint != ''" if self.q == "sprint" else "")
        c.execute("DROP TABLE IF EXISTS temp.mine")
        c.execute(f"CREATE TEMP TABLE mine AS SELECT day, {self.k}, COALESCE(conn,'') AS its_conn, COALESCE(model,'') AS its_model, "
                  f"COALESCE(bench,0) AS bench, {', '.join(f'SUM({s}) AS {s}' for s in _SUMS)} FROM days "
                  f"WHERE day >= ? AND day <= ?{self.only} GROUP BY day, {', '.join(str(i + 2) for i in range(len(self.keys) + 3))}",
                  (a, b, *self.args))
        self.rows = {self._key(r): dict(r) for r in self._days(self.g)}
        self.known = c.execute("SELECT 1 FROM days WHERE day >= ? AND day <= ? LIMIT 1", (a, b)).fetchone() is not None
        if self.q in ("tokens", "sprint"):
            self._price()
        if self.q != "errors":
            self._look()
        if self.q == "speed":
            self._middle()

    def _key(self, r) -> tuple:
        return tuple(r[x] for x in self.keys)

    def _days(self, group: str) -> list:
        """The sums of the days. `told` = the tokens read where the connection said what came from its cache."""
        return self.c.execute(
            f"SELECT {group}, {', '.join(f'SUM({s}) AS {s}' for s in _SUMS)}, "
            "SUM(CASE WHEN c_day IS NOT NULL AND day >= c_day THEN tokens_in ELSE 0 END) AS told "
            f"FROM mine LEFT JOIN cache ON c_conn = its_conn WHERE 1{self.out} GROUP BY {group}").fetchall()

    def _price(self) -> None:
        names: dict = {}
        for r in self._days(f"{self.g}, its_model"):
            m = r["its_model"]
            if m not in names:
                names[m] = self.prices.get(_plain(m))
            s, row = names[m], self.rows[self._key(r)]
            if s is None:
                continue
            hit = min(r["tokens_cached"], r["tokens_in"])
            at = s["cached_input_per_1m"] if s.get("cached_input_per_1m") is not None else s["input_per_1m"]
            row["usd"] = row.get("usd", 0.0) + (
                (r["tokens_in"] - hit) * s["input_per_1m"] + hit * at + r["tokens_out"] * s["output_per_1m"]) / 1e6
            row["priced"] = row.get("priced", 0) + r["tokens_in"] + r["tokens_out"]

    def _look(self) -> None:
        """The single calls of this period, or a sample of them: blocks of neighbours, so that few pages
        of the file are read. For middle values they become a table of their own."""
        found = self.c.execute(f"SELECT COALESCE(SUM(calls + refused),0) FROM mine WHERE 1{self.out}").fetchone()[0]
        read = found
        if not (self.p["only"].get("project") and self.p["only"].get("sprint")):
            read = self.c.execute("SELECT COALESCE(SUM(calls + refused),0) FROM days WHERE day >= ? AND day <= ?",
                                  (self.a, self.b)).fetchone()[0]
        self.step = max(1, -(-found // SAMPLE), -(-read // SCAN))
        some = f" AND (((id >> 4) * 2654435761) >> 16) % {self.step} = 0" if self.step > 1 else ""
        # (a sprint is found by an index that leaves out the calls without one)
        where = (f"ts >= ? AND ts < ?{some}{self.only}" + ("" if self.p["bench"] else " AND COALESCE(bench,0) = 0")
                 + (" AND sprint != ''" if self.p["only"].get("sprint") or self.q == "sprint" else ""))
        args, table = (day_start(self.a), day_start(self.b, 1), *self.args), f"calls WHERE {where}"
        if self.q == "speed":
            self.c.execute("DROP TABLE IF EXISTS temp.looked")
            self.c.execute(
                f"CREATE TEMP TABLE looked AS SELECT strftime('%Y-%m-%d', ts, 'unixepoch', 'localtime') AS day, {self.k}, "
                "outcome, tokens_in, tokens_cached, tokens_out, wait_ms, "
                "CASE WHEN decode_ms > 0 AND tokens_out > 1 THEN tokens_out * 1000.0 / decode_ms END AS speed "
                f"FROM {table}", args)
            table, args = "looked", ()
        r = self.c.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(outcome='ok'),0) AS ok, "
            "COALESCE(SUM(outcome='ok' AND COALESCE(tokens_in,0)=0 AND COALESCE(tokens_out,0)=0),0) AS blind, "
            "COALESCE(SUM(outcome='ok' AND tokens_in > 0 AND tokens_cached IS NULL),0) AS no_cache, "
            f"COALESCE(SUM(outcome='ok' AND wait_ms IS NULL),0) AS no_wait FROM {table}", args).fetchone()
        self.sample, self.looked, self.found = True, dict(r), found

    def _quantiles(self, col: str, slow: float, keys: Optional[list] = None) -> list:
        """The middle value and the slowest tenth per group, or of these groups per day."""
        part, only, args = self.g, "", []
        if keys is not None:
            one = f"({', '.join('?' * len(self.keys))})"
            part, args = f"{part}, day", [x for k in keys for x in k]
            only = f" AND ({self.g}) IN (VALUES {', '.join([one] * len(keys))})"
        return self.c.execute(
            f"WITH x AS (SELECT {part}, {col} AS v, ROW_NUMBER() OVER (PARTITION BY {part} ORDER BY {col}) AS r, "
            f"COUNT(*) OVER (PARTITION BY {part}) AS n FROM looked WHERE {col} IS NOT NULL{only}) "
            f"SELECT {part}, MAX(CASE WHEN r = (n + 1) / 2 THEN v END) AS mid, "
            f"MAX(CASE WHEN r = MAX(1, CAST(n * {slow} + 0.999999 AS INTEGER)) THEN v END) AS slow FROM x GROUP BY {part}", args).fetchall()

    def _middle(self) -> None:
        for col, name, slow in (("wait_ms", "wait", .9), ("speed", "speed", .1)):
            for r in self._quantiles(col, slow):
                row = self.rows.get(self._key(r))
                if row is not None:
                    row[f"{name}_mid"], row[f"{name}_slow"] = r["mid"], r["slow"]
        if self.step > 1:
            seen = {self._key(r): r["n"] for r in self.c.execute(
                f"SELECT {self.g}, SUM(wait_ms IS NOT NULL OR speed IS NOT NULL) AS n FROM looked GROUP BY {self.g}")}
            for k, row in self.rows.items():
                if row["calls"] and seen.get(k, 0) < FEW:
                    row["few"] = seen.get(k, 0)

    # -- figures ------------------------------------------------------------------------------

    @staticmethod
    def figures(r: dict) -> dict:
        """One line's figures from its sums; None = not known."""
        tokens = r["tokens_in"] + r["tokens_out"]
        said = tokens > 0 or not r["calls"]            # (an answered call always has some; no call, no tokens)
        hit = r["tokens_cached"] if r["told"] else None
        out = {"calls": r["calls"], "failed": r["errors"], "refused": r["refused"],
               "failed_pct": 100 * r["errors"] / r["calls"] if r["calls"] else None,
               "read": r["tokens_in"] if said else None, "written": r["tokens_out"] if said else None,
               "cached": hit, "cache_new": r["tokens_cache_new"] or None,
               "share": min(100.0, 100 * hit / r["told"]) if r["told"] else None,
               "new": max(0, r["tokens_in"] - r["tokens_cached"]) + r["tokens_out"] if said else None,
               "hours": r["wall_ms"] / 3.6e6 if r["wall_ms"] or not r["calls"] else None}
        if r.get("priced"):
            out["price"], out["price_of"] = r["usd"], 100 * r["priced"] / tokens if tokens else None
        for k in ("wait_mid", "wait_slow", "speed_mid", "speed_slow", "few", "sessions", "first", "first_day", "last"):
            out[k] = r.get(k)
        return out

    @staticmethod
    def add(rows: list) -> dict:
        out = {k: sum(r.get(k) or 0 for r in rows) for k in (*_SUMS, "told", "usd", "priced")}
        return out

    def side(self, r: Optional[dict]) -> dict:
        """One line's figures in this period. A group that is not in it made no call there: where the
        period is known that is a real 0."""
        return self.figures(r if r is not None else self.add([])) if r is not None or self.known else {}

    def order(self) -> list:
        """The groups, the largest first."""
        sort = QUESTIONS[self.q][3]
        f = {k: self.figures(r) for k, r in self.rows.items()}
        return sorted(f, key=lambda k: (-(f[k][sort] or 0), -(f[k]["calls"] or 0), k))

    def sessions(self, keys: list, gone: str) -> None:
        """Sessions, first and last call. Of a sprint whose first single calls are deleted only the day of its
        first call is known, from the sums, and not how many sessions it had."""
        bench = "" if self.p["bench"] else " AND COALESCE(bench,0) = 0"
        begun = {self._key(r): r["day"] for r in self.c.execute(
            f"SELECT {self.g}, MIN(day) AS day FROM mine WHERE calls + refused > 0{self.out} GROUP BY {self.g}")}
        for k in keys:
            r = self.c.execute(
                "SELECT COUNT(DISTINCT NULLIF(session,'')) AS n, MIN(ts) AS a, MAX(ts) AS b FROM calls "
                f"WHERE project = ? AND sprint = ? AND sprint != '' AND ts >= ? AND ts < ?{self.only}{bench}",
                (*k, day_start(self.a), day_start(self.b, 1), *self.args)).fetchone()
            if r["a"] is not None:                     # (None: its single calls are deleted)
                self.rows[k].update(sessions=r["n"] or None, first=r["a"], last=r["b"])
            if begun.get(k, gone) < gone:
                self.rows[k].update(sessions=None, first=None, first_day=begun[k])

    def older(self, keys: list) -> list:
        """Those of these sprints that made calls before the period too."""
        bench = "" if self.p["bench"] else " AND COALESCE(bench,0) = 0"
        old = {(r[0], r[1]) for r in self.c.execute(
            f"SELECT DISTINCT COALESCE(project,''), sprint FROM days WHERE day < ? AND sprint != '' AND calls > 0{self.only}{bench}", (self.a, *self.args))}
        return [k for k in keys if k in old]

    def per_day(self, keys: Optional[list]) -> dict:
        """{day: {group: figures}} of these groups; None = of all together, as {day: {(): figures}}."""
        out: dict = {}
        if keys is None:
            rows = [((), r) for r in self._days("day")]
        else:
            want = set(keys)
            rows = [(self._key(r), r) for r in self._days(f"day, {self.g}") if self._key(r) in want]
        sums: dict = {}
        for k, r in rows:
            sums[(r["day"], k)] = dict(r)
        if self.q == "speed" and keys:
            for col, name, slow in (("wait_ms", "wait", .9), ("speed", "speed", .1)):
                for r in self._quantiles(col, slow, keys):
                    row = sums.get((r["day"], self._key(r)))
                    if row is not None:
                        row[f"{name}_mid"], row[f"{name}_slow"] = r["mid"], r["slow"]
        for (d, k), r in sums.items():
            out.setdefault(d, {})[k] = self.figures(r)
        return out


# --------------------------------------------------------------------------------- an answer

def _round(v: Any) -> Any:
    return round(v, 4 if abs(v) < 1 else 2) if isinstance(v, float) and v < 1e9 else v


def _low(days: dict, keys: list, by: str) -> list:
    """Days far below a group's usual share from the cache: LOW_POINTS under its middle day, and only for
    days that read enough to say something."""
    out = []
    for k in keys:
        got = [(d, f[k]["share"]) for d, f in sorted(days.items())
               if k in f and f[k]["share"] is not None and (f[k]["read"] or 0) >= LOW_TOKENS]
        if len(got) < LOW_DAYS:
            continue
        usual = statistics.median(v for _, v in got)
        out += [{"day": d, "name": _name(by, k), "share": _round(v), "usual": _round(usual)}
                for d, v in got if v < usual - LOW_POINTS]
    return sorted(out, key=lambda x: x["day"], reverse=True)[:60]


def _marks(c, p: dict, a: str, b: str) -> list:
    """What may explain a change, newest first. A sprint's own states only when it is asked for."""
    kinds, more, args = list(MARKS), "", []
    if p["only"].get("sprint"):
        more = " OR (kind = 'sprint' AND sprint = ?" + (" AND project = ?)" if p["only"].get("project") else ")")
        args = [p["only"][k] for k in ("sprint", "project") if p["only"].get(k)]
    out = []
    for r in c.execute(f"SELECT * FROM marks WHERE ts >= ? AND ts < ? AND (kind IN ({','.join('?' * len(kinds))}){more}) "
                       "ORDER BY ts DESC, id DESC LIMIT 200", (day_start(a), day_start(b, 1), *kinds, *args)):
        what, who = r["what"] or "", " ".join(x for x in (r["provider"], r["account"]) if x)
        out.append({"ts": r["ts"], "day": day_of(r["ts"]), "kind": r["kind"], "text": {
            "version": f"Foundry {what}" + (f", before it {r['before']}" if r["before"] else ""),
            # only an update (or the first start) changes the config's own version: nobody set that
            "config": ("Settings taken over by the new version" if "config_version" in what.split(", ") else "Setting changed") + (
                f": {what}" if what else ""),
            "stop": f"Usage stop{': ' + who if who else ''}" + (f" ({what})" if what else ""),
            "go_on": f"Usage stop over{': ' + who if who else ''}" + (f" ({what})" if what else ""),
            "sprint": f"{r['sprint']}: {r['before'] or 'new'} to {what}"}.get(r["kind"], what)})
    return out


def _usage(c, days: list) -> Optional[dict]:
    """The week's percent per subscription: each day's highest reading."""
    got: dict = {}
    for r in c.execute("SELECT account, strftime('%Y-%m-%d', ts, 'unixepoch', 'localtime') AS day, MAX(week_pct) AS pct "
                       "FROM usage WHERE ts >= ? AND ts < ? AND week_pct IS NOT NULL GROUP BY 1, 2",
                       (day_start(days[0]), day_start(days[-1], 1))):
        got.setdefault(r["account"], {})[r["day"]] = r["pct"]
    if not got:
        return None
    names = sorted(got, key=lambda n: -max(got[n].values()))[:LINES]
    return {"title": "The week's percent, highest reading of the day", "unit": "pct", "max": 100,
            "series": [{"name": n, "values": [_round(got[n].get(d)) for d in days]} for n in names]}


CHARTS = {"cache": (("share", "From the cache, per day"),), "tokens": (("new", "New tokens, per day"),),
          "sprint": (("new", "New tokens, per day"),), "errors": (("failed_pct", "Failed calls, per day"),),
          "speed": (("wait_mid", "Wait for the first token, per day (middle value)"),
                    ("speed_mid", "Writing speed, per day (middle value)"))}


def _count(n: float) -> str:
    return f"{n:,.0f}"


def _notes(c, p: dict, now: _Period, was: Optional[_Period], first: str, asked: tuple, today: str, cut: int, h,
           gone: str, older: list) -> list:
    """What the figures do not hold, in plain words, for both periods."""
    out = []
    a, b = now.a, now.b
    if not h.on:
        out.append("The history is switched off: nothing new is added to these figures.")
    if (asked[0] and asked[0] < first) or (p["before"] and p["before"][0] < first):
        out.append(f"The history begins on {first}. What was before is not known.")
    if b == today:
        out.append("Today is not over: its figures still grow, a few minutes late.")
    both = [(now, "", "")] + ([(was, " of the period before", "in the period before, ")] if was is not None else [])
    less = [(x, of) for x, of, _ in both if x.a < gone]
    if less and (p["q"] == "speed" or p["q"] == "sprint" and was is None and now.a < gone):
        out.append(f"Single calls before {gone} are deleted (Keep single calls, on Logs, Data). Their sums are still here. " + (
            "How many sessions a sprint had is not known when it made calls before that day." if p["q"] == "sprint" else
            " ".join(f"There are no middle values{of or ' of this period'}." if x.b < gone else
                     f"The middle values{of or ' of this period' * (was is not None)} come only from the days since then." for x, of in less)))
    for x, of, at in both:
        if not x.sample:
            continue
        n, about = x.looked, "about " if x.step > 1 else ""
        if x.step > 1:
            what = f"The middle values{of} come" if p["q"] == "speed" else f"What is said here about missing figures{of} comes"
            out.append(f"{what} from a sample of {_count(n['n'])} calls out of {_count(x.found)}. The sums are of all calls.")
        part = lambda k: f"{at}{about}{100 * n[k] / n['ok']:.1f}% of the answered calls"            # noqa: E731
        if p["q"] == "speed":
            if n["no_wait"]:
                out.append(f"{part('no_wait')} have no waiting time and are left out.")
            continue
        if n["blind"]:
            out.append(f"{part('blind')} have no token figures. They count as calls, and their tokens are missing in the sums.")
        if n["no_cache"] and p["q"] == "cache":
            out.append(f"{part('no_cache')} have no cache figure. Where their connection usually gives one, they count as not from the cache.")
    if older:
        rest = len(older) - 3
        out.append(f"{', '.join(older[:3])}{f' and {rest} more' if rest > 0 else ''} made calls before {a} too: only the part in this period is counted here.")
    if p["q"] in ("cache", "tokens", "sprint"):
        silent = [r[0] or "(no connection)" for r in c.execute(
            f"SELECT its_conn FROM mine WHERE its_conn NOT IN (SELECT c_conn FROM cache){now.out} GROUP BY its_conn "
            "HAVING SUM(tokens_in) > 0 ORDER BY SUM(tokens_in) DESC")]
        if silent:
            out.append(f"{', '.join(silent[:5])}{' and others' if len(silent) > 5 else ''} never reported a cache: either there is none, or it is "
                       "not said. " + ("No share is shown for that." if p["q"] == "cache" else "All tokens read there count as new."))
    if p["q"] in ("tokens", "sprint"):
        out.append("The list price is an estimate: today's prices from Monitor, Cost, without what writing into a cache costs extra. A "
                   "subscription is not billed like that. Models without a price there are left out, and the part that has one is said.")
    if not p["bench"]:
        n = c.execute("SELECT COALESCE(SUM(calls),0) FROM mine WHERE bench != 0").fetchone()[0]
        if n:
            out.append(f"{_count(n)} calls of benchmarks are left out.")
    if p["q"] == "sprint":
        n = c.execute("SELECT COALESCE(SUM(calls),0) FROM mine WHERE sprint = ''" + ("" if p["bench"] else " AND bench = 0")).fetchone()[0]
        if n:
            out.append(f"{_count(n)} calls belong to no sprint and are not in this table.")
    if was is not None and _span(a, b) != _span(was.a, was.b):
        out.append(f"The two periods are not equally long ({_span(a, b)} and {_span(was.a, was.b)} days): compare parts and middle values, not sums.")
    if cut:
        out.append(f"The table shows the first {ROWS} of {_count(ROWS + cut)}; the last line adds up the rest.")
    return [x[0].upper() + x[1:] if x.startswith(("about ", "in the period before")) else x for x in out]


def ask(h, given: dict, services: Any = (), want_days: bool = False, stop: Optional[threading.Event] = None) -> dict:
    """The answer to one question, for the page, the download and the chat. `services` = the Cost page's
    price list, or a callable for it. `want_days`: also every shown group's figures per day. `stop` ends it."""
    today = day_of(h.clock())
    p = parse(given, today)
    title, _, _, _, columns, compared = QUESTIONS[p["q"]]
    head = {"q": p["q"], "title": title, "by": p["by"], "by_label": GROUPS[p["by"]][0], "only": p["only"], "bench": p["bench"],
            "from": p["from"], "to": p["to"], "before": p["before"], "enabled": h.on, "first_day": None, "last_copy": None,
            "columns": [{"key": k, "label": COLUMNS[k][0], "unit": COLUMNS[k][1], "tip": COLUMNS[k][2]} for k in columns],
            "compared": list(compared) if p["before"] else [], "rows": [], "total": None, "rest": None, "groups": 0, "days": [],
            "charts": [], "marks": [], "low": [], "notes": []}
    if h.path == ":memory:" or not Path(h.path).is_file():
        return {**head, "state": "none"}
    with _reader(h.path, stop) as c:
        first = c.execute("SELECT MIN(day) FROM days").fetchone()[0]
        last = c.execute("SELECT value FROM state WHERE key='last_ok'").fetchone()
        head.update(first_day=first, last_copy=float(last[0]) if last else None)
        if not first:
            return {**head, "state": "empty"}
        asked = (p["from"], p["to"])
        a, b = max(p["from"] or first, first), min(p["to"], today)
        head.update({"from": p["from"] or first, "state": "ok"})
        if a > b:
            return {**head, "notes": [f"The history begins on {first}. This period has no day in it."]}
        c.execute("CREATE TEMP TABLE cache AS SELECT COALESCE(conn,'') AS c_conn, MIN(day) AS c_day FROM days "
                  f"WHERE tokens_cached > 0 AND {'1' if p['q'] in ('cache', 'tokens', 'sprint') else '0'} GROUP BY 1")
        prices = prices_of(services() if callable(services) else services) if p["q"] in ("tokens", "sprint") else {}
        was = None
        if p["before"] and p["before"][1] >= first:
            was = _Period(c, p, max(p["before"][0], first), p["before"][1], prices)
        now = _Period(c, p, a, b, prices)
        keys = now.order()
        both = keys + [k for k in (was.order() if was else []) if k not in now.rows]
        shown, rest = both[:ROWS], both[ROWS:]
        gone = c.execute("SELECT value FROM state WHERE key='gone'").fetchone()
        gone = day_of(float(gone[0])) if gone and float(gone[0] or 0) > 0 else ""
        older: list = []
        if p["q"] == "sprint":
            now.sessions([k for k in shown if k in now.rows], gone)
            older = [_name("sprint", k) for k in now.older([k for k in shown if k in now.rows])]
        total = now.figures(now.add(list(now.rows.values())))

        def line(name: str, rows_now: Optional[dict], rows_was: Optional[dict], key: Any = None) -> dict:
            f = now.side(rows_now)
            out = {"name": name, **{k: _round(f.get(k)) for k in columns}}
            if "part" in columns:
                out["part"] = _round(100 * f["new"] / total["new"]) if f.get("new") is not None and total["new"] else None
            w = was.side(rows_was) if was is not None else {}
            if p["before"]:
                for x, y in ((f, w), (w, f)):          # (what made no call cost nothing)
                    if x.get("calls") == 0 and y.get("price") is not None:
                        x["price"] = 0.0
                out.update({k: _round(f.get(k)) for k in compared})
                out["before"] = {k: _round(w.get(k)) for k in compared}
            for x, to in ((f, out), (w, out.get("before"))):       # what a figure rests on goes with it
                for k in ("price_of", "few"):
                    if to is not None and x.get(k) is not None and ("price" if k == "price_of" else "wait_mid") in to:
                        to[k] = _round(x[k])
            if f.get("first_day"):
                out["first_day"] = f["first_day"]
            if key and all(key):
                out["only"] = dict(zip(now.keys, key))
            return out
        rows = [line(_name(p["by"], k), now.rows.get(k), was.rows.get(k) if was else None, k) for k in shown]
        all_was = was.add(list(was.rows.values())) if was else None
        head["rows"], head["groups"] = rows, len(both)
        head["total"] = line("all", now.add(list(now.rows.values())), all_was) if both else None
        if rest:
            head["rest"] = line(f"{len(rest)} more", now.add([now.rows[k] for k in rest if k in now.rows]),
                                was.add([was.rows[k] for k in rest if k in was.rows]) if was else None)

        # the days: known = the router worked and the history was on, so that no call is a real 0
        days = [_plus(a, i) for i in range(_span(a, b))]
        known = {r[0] for r in c.execute("SELECT DISTINCT day FROM days WHERE day >= ? AND day <= ?", (a, b))}
        one = p["by"] == "sprint" and p["q"] in ("tokens", "sprint")          # (a line per sprint says nothing)
        drawn = None if one else [k for k in keys[:LINES] if now.rows[k]["calls"]]
        per = now.per_day(None if one else (shown if want_days or p["q"] == "cache" else drawn))

        def value(d: str, k: tuple, what: str):
            f = per.get(d, {}).get(k)
            if f is None:
                return 0 if what == "new" and d in known else None
            return _round(f[what])
        for what, text in CHARTS[p["q"]]:
            head["charts"].append({"title": text, "unit": COLUMNS[what][1], "max": 100 if what == "share" else None, "series": [
                {"name": "all" if one else _name(p["by"], k), "values": [value(d, k, what) for d in days]} for k in ([()] if one else drawn)]})
        for x in head["charts"]:                       # a line without any value only stands in the legend
            x["series"] = [y for y in x["series"] if any(v is not None for v in y["values"])]
        if p["q"] == "tokens":
            u = _usage(c, days)
            if u:
                head["charts"].append(u)
        if p["q"] == "cache":
            head["low"] = _low(per, shown, p["by"])
        head["days"] = days
        head["marks"] = _marks(c, p, a, b)
        head["notes"] = _notes(c, p, now, was, first, asked, today, len(rest), h, gone, older)
        if want_days:
            if one:
                per = now.per_day(shown)
            head["per_day"] = [{"day": d, "name": _name(p["by"], k), **{x: _round(per[d][k].get(x)) for x in columns}}
                               for d in days for k in shown if k in per.get(d, {})]
    return head


def _cell(v: Any) -> Any:
    """A text that a spreadsheet would take for a formula gets a ' in front."""
    return "'" + v if isinstance(v, str) and v[:1] in "=+-@\t\r" else v


def table(a: dict, what: str) -> str:
    """The table, or the figures per day, as CSV. An empty field = not known."""
    f = io.StringIO()
    w = csv.writer(f)
    if what == "days":
        cols = [c for c in a["columns"] if c["key"] not in ("sessions", "first", "last", "part", "price")]
        w.writerow(["day", a["by_label"], *(c["key"] for c in cols)])
        for r in a.get("per_day") or []:
            w.writerow([r["day"], _cell(r["name"]), *(r[c["key"]] for c in cols)])
        return f.getvalue()
    keys = a["compared"] or [c["key"] for c in a["columns"]]
    times = {c["key"] for c in a["columns"] if c["unit"] == "ts"}
    # what a price covers, and out of how few calls a middle value comes
    more = [(k, t) for k, t, on in (("price_of", "price_covers_pct", "price"), ("few", "middle_from_only_calls", "wait_mid")) if on in keys]
    w.writerow([a["by_label"], *([x for k in keys for x in (f"{k}_before", k)] if a["compared"] else keys),
                *(x for _, t in more for x in ([f"{t}_before", t] if a["compared"] else [t]))])
    for r in [*a["rows"], *([a["rest"]] if a["rest"] else [])]:
        vals = [time.strftime("%Y-%m-%d %H:%M", time.localtime(r[k])) if k in times and r.get(k) else r.get(k) for k in keys]
        if "first" in keys and r.get("first_day"):
            vals[keys.index("first")] = r["first_day"]
        if a["compared"]:
            vals = [x for k, v in zip(keys, vals) for x in (r["before"][k], v)]
        vals += [x for k, _ in more for x in ([r["before"].get(k), r.get(k)] if a["compared"] else [r.get(k)])]
        w.writerow([_cell(r["name"]), *vals])
    return f.getvalue()


def short(a: dict, lines: int = 12) -> dict:
    """The answer for the chat, whose model sees 3,000 characters of a result."""
    if a["state"] != "ok":
        return {"title": a["title"], "answer": "there is no history yet" + ("" if a["enabled"] else "; it is switched off (Logs, Data)")}
    said = {"price_of": "price_covers_pct_of_tokens", "few": "middle_values_from_only_so_many_calls"}

    def thin(r: Optional[dict]) -> Optional[dict]:
        if r is None:
            return None
        keys = a["compared"] or [c["key"] for c in a["columns"] if c["key"] not in ("first", "last", "cache_new")]
        out = {"name": str(r["name"])[:60], **{k: round(r[k], 1) if isinstance(r[k], float) and abs(r[k]) >= 1 else r[k] for k in keys}}
        if a["compared"]:
            out["before"] = {k: v for k, v in r["before"].items() if k not in said}
        for of, x in (("", r), ("_before", r.get("before") or {})):
            out.update({f"{t}{of}": round(x[k]) for k, t in said.items() if x.get(k) is not None})
        return out
    out = {"title": a["title"], "from": a["from"], "to": a["to"], "per": a["by_label"],
           "units": {c["key"]: c["unit"] for c in a["columns"] if c["unit"] in ("pct", "ms", "tps", "h", "usd")},
           "total": thin(a["total"]), "rows": [thin(r) for r in a["rows"][:lines]]}
    if a["before"]:
        out["before"] = "{} to {}".format(*a["before"])
    if a["low"]:
        out["days_far_below_usual"] = [f"{x['day']} {x['name']}: {x['share']:.0f}%, usually {x['usual']:.0f}%" for x in a["low"][:6]]
    out["notes"] = [n for n in a["notes"] if not n.startswith("The table shows")]
    out["marks"] = [f"{m['day']} {m['text']}"[:90] for m in a["marks"][:8]]
    out["null"] = "not known, never 0"

    def left() -> str:
        n = [(a["groups"] - len(out["rows"]), "lines"), (len(a["marks"]) - len(out["marks"]), "marks (what changed)"),
             (len(a["low"]) - len(out.get("days_far_below_usual", [])), "days far below the usual")]
        return ", ".join(f"{k} more {what}" for k, what in n if k > 0)
    while True:                                       # a longer one would get to the model with a torn end
        out.pop("left_out", None)
        if left():
            out["left_out"] = left() + ": on Monitor, History"
        if len(repr(out)) <= 2700 or not (len(out["rows"]) > 3 or out["marks"]):
            return out
        out["marks"] and out["marks"].pop() or out["rows"].pop()


# ------------------------------------------------------------------------- who, and the routes

def _protected(cfg) -> bool:
    return bool(cfg.users_auth.enabled or cfg.client_auth.protect_admin)


def refused(svc) -> bool:
    """Only an admin who is not limited to projects. Where the router's pages are open to everybody at
    home (no sign-in, no admin key), a caller without a key is the owner at the page, as on the other
    pages; a key that is no admin's gets nothing there either."""
    from .client_auth import current
    who = current()
    if who.get("projects") or who.get("internal"):       # (internal = an operator's chat, which has a tool of its own)
        return True
    if "admin" in (who.get("scopes") or []):
        return False
    return _protected(svc.config_store.config) or who.get("client_id") != "anonymous"


def answer(svc, given: dict, **more) -> dict:
    from . import pricing
    return ask(svc.history, given, services=lambda: pricing.list_services(svc.db), **more)


router = APIRouter()


async def _asked(request: Request, **more):
    svc = request.app.state.services
    if refused(svc):
        return JSONResponse({"error": NOT_YOU, "code": "admin_only"}, status_code=403)
    given = {k: v for k, v in request.query_params.items() if k != "what"}
    stop = threading.Event()
    work = asyncio.create_task(asyncio.to_thread(answer, svc, given, stop=stop, **more))
    work.add_done_callback(lambda t: t.cancelled() or t.exception())
    try:
        while not (await asyncio.wait({work}, timeout=LOOK_S))[0]:
            if await request.is_disconnected():          # the page was left, or asks something else
                stop.set()
        return work.result()
    except Bad as e:
        return JSONResponse({"error": str(e), "code": "bad_question"}, status_code=400)
    except NotNow as e:
        return JSONResponse({"error": str(e), "code": e.code}, status_code=503)
    finally:
        stop.set()


@router.get("/admin/api/history/ask")
async def history_ask(request: Request):
    """Monitor, History: ?q=cache|tokens|sprint|speed|errors&days=30 (or from=, to=)&by=&compare=before
    (or before_from=, before_to=)&bench=1, and one name per filter: conn, model, persona, client, project, sprint, role."""
    return await _asked(request)


@router.get("/admin/api/history/ask.csv")
async def history_csv(request: Request):
    """The same question as a file: what=table (the lines of the page) or what=days (their figures per day)."""
    what = request.query_params.get("what") or "table"
    a = await _asked(request, want_days=what == "days")
    if isinstance(a, Response):
        return a
    if what not in ("table", "days"):
        return JSONResponse({"error": "what: table or days", "code": "bad_question"}, status_code=400)
    return Response(await asyncio.to_thread(table, a, what), media_type="text/csv; charset=utf-8", headers={
        "Content-Disposition": f"attachment; filename=foundry-history-{a['q']}{'-days' if what == 'days' else ''}.csv"})
