"""The live dashboard's data (v0.181.402): one small answer, `GET /admin/api/dash`.

Three kinds of figures, each read in its own way so that no request waits for a slow one:

- **now**: running calls, tools in use, speeds, services. From memory, on every answer.
- **the last 24 hours** (`Day`): who used what, tokens, waiting times, tools, reference data. The
  log tables are read once when the dashboard is first opened, then only their new rows.
- **slow sources** (subscription use, Studio slots, sprint queue, engines, disk, events): each on a
  timer of its own, in the background. The answer says how old each one is and what went wrong.

Nothing runs while nobody has the dashboard open. An answer is kept for one second, so three open
screens cost what one costs, and it is held under MAX_BYTES. No prompt, no answer text and no
tool arguments are in it."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from fastapi import APIRouter, Request, Response

from . import prompt_kept

log = logging.getLogger("foundry.dash")

DAY = 86400
BUCKET = 600                    # the day is kept in pieces of ten minutes
KEEP_SECONDS = 1.0              # one answer serves everyone who asks within it
MAX_BYTES = 60_000
MAX_NODES = 40                  # per kind; the rest is a number
MAX_EDGES = 220
MAX_ROWS = 40                   # requests, tools, sprints
MAX_SERIES = 6
MAX_REST = 12                   # models in the line "the others"
SERIES_POINTS = 60              # ten minutes, ten seconds each
CHUNK = 1000                    # rows read at a time
MAX_WAITS = 4000                # waiting times kept per ten minutes

ROUTER = "The router itself"
RESEARCH = "Router's own research"
REFS = {"rules": "Learned rules", "past": "Past work", "web": "Web pages",
        "books": "Reference books", "media": "Media made"}


def _s(v: Any, n: int = 80) -> str:
    v = str(v or "")
    return v if len(v) <= n else v[:n - 1] + "…"


def _median(vals: list, q: float = 0.5) -> Optional[float]:
    if not vals:
        return None
    v = sorted(vals)
    return v[min(len(v) - 1, int(q * len(v)))]


def _epoch(ts: Any) -> float:
    try:
        d = datetime.fromisoformat(str(ts))
        return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()
    except ValueError:
        return 0.0


def program_of(user_agent: Any) -> str:
    """The program's short name out of a User-Agent: "claude-code/2.1 (…)" -> "claude-code"."""
    m = re.match(r"\s*([A-Za-z][\w .+-]{0,39}?)(?=[/(;,]|\s*$)", str(user_agent or ""))
    return m.group(1).strip() if m else ""


_BOOKS = re.compile(r"docs?\b|_docs?|context7|wiki|reference", re.I)
_BOOK_TOOL = re.compile(r"^roblox_|docs?\b", re.I)
_MEDIA = re.compile(r"media|image|video|music|speech|voice|comfy|audio", re.I)
_MAKES_NOTHING = re.compile(r"^(media|list|search|check|get|find|analy[sz]e|status|cancel|info)"
                            r"(_|$)|_(status|info|jobs?)$", re.I)
_WEB = re.compile(r"web|crawl|searx|search|fetch|brows|scrape|playwright", re.I)
_WEB_TOOL = re.compile(r"web|url|crawl|fetch|brows|scrape", re.I)


def ref_of(server: str, tool: str) -> str:
    """Which kind of reference data a tool call brings, or ''. By the names, so a server with an
    unusual one is left out rather than guessed at."""
    if _BOOKS.search(server) or _BOOK_TOOL.search(tool):
        return "books"
    if _MEDIA.search(server):
        return "" if _MAKES_NOTHING.search(tool) else "media"
    return "web" if _WEB.search(server) or _WEB_TOOL.search(tool) else ""


def caller_node(source: str, caller: str, client: str) -> tuple:
    """(kind, name) of who a tool call's line starts at.

    A persona's own calls start at the persona. A program that uses a tool through Foundry-MCP
    starts at the program: the router does not know for which of its chats."""
    if source in ("direct", "worker", "brain"):
        p = (caller or "").split(" · ")[0].strip()
        return ("persona", p) if p else ("client", ROUTER)
    if source == "aggregator":
        return "client", program_of(client) or "Unnamed program"
    if source == "research":
        return "client", RESEARCH
    return "client", ROUTER


class _Piece:
    """Ten minutes of the day."""

    __slots__ = ("nodes", "bad", "edges", "tokens", "tools", "refs", "ttft", "decode", "ok",
                 "fail")

    def __init__(self):
        self.nodes, self.bad, self.edges = Counter(), Counter(), Counter()
        self.tokens: dict = defaultdict(lambda: [0, 0])
        self.tools: dict = defaultdict(lambda: [0, 0, 0])
        self.refs = Counter()
        self.ttft: dict = defaultdict(list)
        self.decode: dict = defaultdict(list)
        self.ok = self.fail = 0


class Day:
    """The last 24 hours, added up. `read` runs on a worker thread and leaves a finished
    `view`; a reader never sees a half-done one."""

    def __init__(self):
        self.pieces: dict = {}
        self.last: dict = {}                # table -> the newest row taken
        self.seen: dict = {}                # node or edge -> when it was last used
        self.view: Optional[dict] = None
        self.stale = False                  # rows were deleted: read the day again
        self.fresh = False                  # rows were read that are not in the view yet

    # -- reading

    def _start(self, db, table: str, since: str) -> int:
        rows = db.query(f"SELECT MIN(id) AS a, MAX(id) AS b FROM {table} WHERE ts >= ?", (since,))
        if rows and rows[0]["a"] is not None:
            return int(rows[0]["a"]) - 1
        rows = db.query(f"SELECT MAX(id) AS b FROM {table}")
        return int((rows[0]["b"] if rows else 0) or 0)

    def _gone(self, db) -> bool:
        """The rows it stands on were deleted (usage log cleared): count again from the start."""
        for table, last in self.last.items():
            if last and not db.query(f"SELECT 1 FROM {table} WHERE id=?", (last,)):
                return True
        return False

    def read(self, db, now: Optional[float] = None) -> dict:
        now = time.time() if now is None else now
        if self.stale or (self.last and self._gone(db)):
            self.stale = False
            self.pieces, self.last, self.seen, self.view = {}, {}, {}, None
        since = datetime.fromtimestamp(now - DAY, timezone.utc).isoformat()
        for table, cols, take in (
                ("request_log", "id, ts, persona, client_model, client_id, client_addr, "
                 "served_model, served_backend, outcome, status, guardrail_events", self._request),
                ("perf_samples", "id, ts, model, backend, persona, prompt_tokens, "
                 "completion_tokens, ttft_ms, decode_tps, timing_src", self._call),
                ("mcp_call_log", "id, ts, source, caller, client, server, tool, ok, "
                 "duration_ms", self._tool)):
            if table not in self.last:
                self.last[table] = self._start(db, table, since)
            while True:
                rows = db.query(f"SELECT {cols} FROM {table} WHERE id > ? ORDER BY id LIMIT ?",
                                (self.last[table], CHUNK))
                for r in rows:
                    t = _epoch(r["ts"])
                    if now - DAY <= t <= now + 60:
                        k = int(t // BUCKET)
                        piece = self.pieces.get(k)
                        if piece is None:
                            piece = self.pieces[k] = _Piece()
                        take(piece, r, t)
                if rows:
                    self.fresh = True
                    self.last[table] = rows[-1]["id"]
                if len(rows) < CHUNK:
                    break
        if not self.fresh and self.view is not None and 0 <= now - self.view["at"] < 60:
            return self.view                # nothing new to add up
        old = (now - DAY) // BUCKET
        for k in [k for k in self.pieces if k < old]:
            del self.pieces[k]
        for k in [k for k, t in self.seen.items() if t < now - DAY]:
            del self.seen[k]
        self.view, self.fresh = self._sum(now), False
        try:
            self.view["talks"] = prompt_kept.conversations(db, now - DAY)
        except Exception:                                         # noqa: BLE001
            pass                          # the calls are counted all the same
        return self.view

    def _node(self, piece: _Piece, n: tuple, t: float, bad: bool = False) -> tuple:
        piece.nodes[n] += 1
        if bad:
            piece.bad[n] += 1
        self.seen[n] = max(t, self.seen.get(n, 0))
        return n

    def _edge(self, piece: _Piece, a: tuple, b: tuple, kind: str, t: float) -> None:
        k = (a, b, kind)
        piece.edges[k] += 1
        self.seen[k] = max(t, self.seen.get(k, 0))

    def _request(self, piece: _Piece, r: dict, t: float) -> None:
        from .observability import client_label
        bad = (r["outcome"] or r["status"]) in ("error", "timeout")
        piece.ok, piece.fail = piece.ok + (not bad), piece.fail + bad
        who = client_label(r["client_id"], r["client_addr"]) \
            if r["client_id"] or r["client_addr"] else ROUTER
        at = self._node(piece, ("client", who), t, bad)
        if r["persona"]:
            p = self._node(piece, ("persona", r["persona"]), t, bad)
            self._edge(piece, at, p, "m", t)
            at = p
            for note in self._notes(r["guardrail_events"]):
                ref = ("rules" if re.match(r"lessons: \d+ approved", note) else
                       "past" if note.startswith("recall: ") else "")
                if ref:
                    piece.refs[ref] += 1
                    self._edge(piece, p, self._node(piece, ("ref", ref), t), "r", t)
        model = r["served_model"] or ("" if r["persona"] else r["client_model"])
        if model:
            m = self._node(piece, ("model", model), t, bad)
            self._edge(piece, at, m, "m", t)
            if r["served_backend"]:
                self._edge(piece, m, self._node(piece, ("backend", r["served_backend"]), t, bad),
                           "m", t)

    @staticmethod
    def _notes(v: Any) -> list:
        if not v or ("lessons: " not in v and "recall: " not in v):
            return []
        try:
            return [x for x in json.loads(v) if isinstance(x, str)]
        except (TypeError, ValueError):
            return []

    def _call(self, piece: _Piece, r: dict, t: float) -> None:
        from .perf_history import MAX_ESTIMATED_DECODE_TPS
        tok = piece.tokens[r["persona"] or ROUTER]
        tok[0] += r["prompt_tokens"] or 0
        tok[1] += r["completion_tokens"] or 0
        waits = piece.ttft[r["model"] or "?"]
        if r["ttft_ms"] and len(waits) < MAX_WAITS:
            waits.append(r["ttft_ms"])
        speeds = piece.decode[(r["model"] or "?", r["backend"] or "")]
        v = r["decode_tps"]
        if v and r["timing_src"] != "burst" and len(speeds) < MAX_WAITS and \
                (r["timing_src"] == "server" or v <= MAX_ESTIMATED_DECODE_TPS):
            speeds.append((v, r["timing_src"] == "server"))

    def _tool(self, piece: _Piece, r: dict, t: float) -> None:
        server, tool = r["server"] or "?", r["tool"] or "?"
        x = piece.tools[(server, tool)]
        x[0] += 1
        x[1] += 0 if r["ok"] else 1
        x[2] += r["duration_ms"] or 0
        a = caller_node(r["source"] or "", r["caller"] or "", r["client"] or "")
        if a[0] == "client":                # a persona was counted with its request
            self._node(piece, a, t)
        n = self._node(piece, ("tool", server), t, not r["ok"])
        self._edge(piece, a, n, "t", t)
        ref = ref_of(server, tool) if r["ok"] else ""
        if ref:
            piece.refs[ref] += 1
            self._edge(piece, n, self._node(piece, ("ref", ref), t), "r", t)

    # -- adding up

    def _sum(self, now: float) -> dict:
        nodes, bad, edges, refs = Counter(), Counter(), Counter(), Counter()
        tokens: dict = defaultdict(lambda: [0, 0])
        tools: dict = defaultdict(lambda: [0, 0, 0])
        ttft: dict = defaultdict(list)
        decode: dict = defaultdict(list)
        hours: list = [[] for _ in range(24)]
        reqs = [[0, 0] for _ in range(24)]
        servers: dict = defaultdict(lambda: [0, 0, 0, [0] * 24])
        ref_hours: dict = defaultdict(lambda: [0] * 24)
        ok = fail = 0
        for k, p in self.pieces.items():
            nodes.update(p.nodes)
            bad.update(p.bad)
            edges.update(p.edges)
            refs.update(p.refs)
            ok, fail = ok + p.ok, fail + p.fail
            h = min(23, max(0, 23 - int((now - (k + 1) * BUCKET) // 3600)))
            reqs[h][0] += p.ok + p.fail
            reqs[h][1] += p.fail
            for (server, _tool), v in p.tools.items():
                d = servers[server]
                for i in range(3):
                    d[i] += v[i]
                d[3][h] += v[0]
            for ref, n in p.refs.items():
                ref_hours[ref][h] += n
            for src, dst in ((p.tokens, tokens), (p.tools, tools)):
                for key, v in src.items():
                    d = dst[key]
                    for i, x in enumerate(v):
                        d[i] += x
            for key, v in p.ttft.items():
                ttft[key].extend(v)
                hours[h].extend(v)
            for key, v in p.decode.items():
                decode[key].extend(v)
        speeds = {}
        for key, v in decode.items():
            own = [x for x, server in v if server]
            use = own or [x for x, _ in v]
            if use:
                speeds[key] = (round(_median(use), 1), bool(own))
        waits = [x for v in ttft.values() for x in v]
        return {
            "at": now, "nodes": nodes, "bad": bad, "edges": edges, "seen": dict(self.seen),
            "ok": ok, "fail": fail, "hours": reqs, "speeds": speeds,
            "tokens": sorted(([k, v[0], v[1]] for k, v in tokens.items() if v[0] or v[1]),
                             key=lambda x: -(x[1] + x[2])),
            "tools": sorted(([k[0], k[1], v[0], v[1], round(v[2] / v[0])]
                             for k, v in tools.items()), key=lambda x: -x[2]),
            "servers": sorted(([k, v[0], v[1], round(v[2] / v[0]), v[3]]
                               for k, v in servers.items()), key=lambda x: -x[1]),
            "refs": {k: refs.get(k, 0) for k in REFS},
            "ref_hours": {k: ref_hours[k] for k in REFS}, "talks": {},
            "wait": {"n": len(waits), "p50": _ms(_median(waits)), "p95": _ms(_median(waits, .95)),
                     **_spread(waits),
                     "hours": [_ms(_median(v)) for v in hours],
                     "models": sorted(([_s(k), _ms(_median(v)), len(v)] for k, v in ttft.items()
                                       if v), key=lambda x: -x[2])[:12]}}


def _ms(v: Optional[float]) -> Optional[int]:
    return None if v is None else round(v)


def _spread(waits: list, bars: int = 14) -> dict:
    """How the waits are spread: `bars` of `step_ms` each, wide enough to hold 95% of them; the
    last one holds every longer wait too."""
    if not waits:
        return {"step_ms": None, "bars": []}
    top = _median(waits, .95) * 1.25
    step = next((s for s in (50, 100, 250, 500, 1000, 2000, 5000, 10000, 30000, 60000)
                 if s * bars >= top), 60000)
    out = [0] * bars
    for w in waits:
        out[min(bars - 1, max(0, int(w // step)))] += 1
    return {"step_ms": step, "bars": out}


class Source:
    """A slow figure on a timer of its own. `poke` starts a read when one is due and none runs;
    it never waits for it."""

    def __init__(self, name: str, every: float, fn: Callable):
        self.name, self.every, self.fn = name, every, fn
        self.data: Any = None
        self.at = self.tried = 0.0          # of the last good read, of the last try's start
        self.error = ""
        self.task: Optional[asyncio.Task] = None

    def poke(self, svc) -> None:
        if self.task is not None and not self.task.done():
            return
        if self.tried and time.monotonic() - self.tried < self.every:
            return
        self.tried = time.monotonic()
        self.task = asyncio.get_running_loop().create_task(self._run(svc))

    async def _run(self, svc) -> None:
        try:
            self.data = await self.fn(svc)
            self.at, self.error = time.time(), ""
        except Exception as e:                                    # noqa: BLE001
            self.error = _s(f"{type(e).__name__}: {e}", 160)
            log.debug("dashboard source %s failed", self.name, exc_info=True)
        # the next one starts `every` after this one ENDED: a slow source is not read back to back
        self.tried = time.monotonic()

    def state(self) -> dict:
        busy = self.task is not None and not self.task.done()
        out: dict = {"at": round(self.at, 1) or None}
        if self.error:
            out["error"] = self.error
        if busy and time.monotonic() - self.tried > 3 * self.every + 5:
            out["late"] = round(time.monotonic() - self.tried)
        return out


# ---------------------------------------------------------------------------- the slow sources

async def _usage(svc) -> list:
    """How full each subscription is, as its provider says it. Of several accounts behind one
    backend the number is shown, not the label: that is mostly an e-mail address."""
    from . import budget
    out = []
    now = time.time()
    accounts, _ = await budget.provider_accounts(svc)
    for a in accounts.values():
        wins, labels = [], []
        for w in a.get("provider_windows") or []:
            left = w.get("resets_in_s")
            if left is None and w.get("resets_at"):
                at = w["resets_at"]
                at = _epoch(at) if isinstance(at, str) else \
                    float(at) / (1000 if float(at) > 1e11 else 1)
                left = at - now if at else None
            label = str(w.get("account_label") or "")
            if label not in labels:
                labels.append(label)
            wins.append({"name": _s(w.get("name"), 40), "pct": w.get("used_pct"),
                         "resets_at": round(now + left) if left is not None else None,
                         "account": labels.index(label) + 1})
        if wins or a.get("kind") == "subscription":
            out.append({"name": _s(a.get("account"), 60), "windows": wins[:6],
                        "accounts": len(labels),
                        "note": "" if wins else _s(a.get("provider_error")
                                                   or "no usage figures", 120)})
    return out[:12]


def _slot_rows(svc) -> list:
    """The Studio slots as they are written down. It only reads: what the Machines page does on
    the way (ending a move, giving an order) stays there."""
    from .slot_pool import LIVE_TRACKS
    rows = [m for m in svc.machines.list() if m["kind"] == "slot" and m.get("slot")]
    if not rows:
        return []
    try:
        moves = {r["machine"]: r for r in svc.db.reader().query(
            "SELECT machine, state, from_project FROM slot_moves WHERE id IN "
            "(SELECT MAX(id) FROM slot_moves GROUP BY machine)")}
    except Exception:                                             # noqa: BLE001
        moves = {}                                                # no slot was ever moved
    beats = [x.get("detail") or {} for x in svc.control.sources()
             if x.get("kind") == "coordinator" and x.get("fresh")]
    out = []
    for m in rows[:24]:
        project, slot = str(m.get("project") or ""), str(m["slot"])
        mv = moves.get(m["name"]) or {}
        state = "assigned" if project else "free"
        if mv.get("state") == "releasing":
            state = "releasing"
        elif mv.get("state") in ("refused", "failed") and mv.get("from_project") == project:
            state = mv["state"]
        uses, sprints = set(), []
        for d in beats if project else []:
            uses.add(((d.get("slot_use") or {}).get(project) or {}).get(slot))
            for t in ((d.get("tracks") or {}).get(project) or {}).get("tracks") or []:
                if t.get("state") in LIVE_TRACKS and \
                        slot in (str(t.get("slot") or ""), str(t.get("host") or "")):
                    sprints.append(_s(t.get("current_sprint") or t.get("name"), 40))
        out.append({"name": _s(m["name"], 40), "slot": _s(slot, 40), "project": _s(project, 40),
                    "state": state, "use": "gate" if "gate" in uses else
                    "bound" if "bound" in uses else "", "sprints": sorted(set(sprints))[:4]})
    return out


async def _slots(svc) -> list:
    return await asyncio.to_thread(_slot_rows, svc)


def _queue_rows(db) -> list:
    out = []
    for r in db.query("SELECT project_id, task_id, state, data, updated_ts FROM work_tasks "
                      "WHERE updated_ts >= ? ORDER BY updated_ts DESC LIMIT ?",
                      (time.time() - 3 * DAY, MAX_ROWS * 5)):
        try:
            d = json.loads(r["data"] or "{}")
        except ValueError:
            d = {}
        d = d if isinstance(d, dict) else {}
        out.append({"project": _s(r["project_id"], 40), "id": _s(r["task_id"], 40),
                    "state": _s(r["state"], 40), "phase": _s(d.get("phase"), 30),
                    "attempt": d.get("attempt") if isinstance(d.get("attempt"), int) else None,
                    "why": _s(d.get("blocker") or d.get("pause_reason") or d.get("awaiting"), 100),
                    "at": round(r["updated_ts"] or 0)})
    return out


async def _queue(svc) -> list:
    return await asyncio.to_thread(_queue_rows, svc.db.reader())


async def _engines(svc) -> list:
    """What the engines say about themselves. Memory of the graphics cards is in none of them."""
    fn = getattr(svc.pool, "server_metrics", None)
    out = []
    for m in (await fn() if fn else []):
        out.append({"backend": _s(m.get("backend"), 60), "ok": m.get("metrics_ok") is not False,
                    "tps": m.get("live_decode_tps"), "ram": m.get("ram_used_pct"),
                    "kv": m.get("kv_cache_usage_pct"), "running": m.get("requests_running"),
                    "waiting": m.get("requests_waiting")})
    return out[:24]


async def _disk(svc) -> dict:
    from . import storage
    d = await asyncio.to_thread(storage.disk, svc)
    if d.get("error"):
        raise OSError(d["error"])
    return {k: d.get(k) for k in ("total", "used", "free", "used_pct")}


async def _events(svc) -> list:
    rows = await asyncio.to_thread(
        svc.db.reader().query,
        "SELECT ts, level, source, message FROM event_log ORDER BY id DESC LIMIT 14")
    return [{"at": round(_epoch(r["ts"])), "level": r["level"] or "info",
             "source": _s(r["source"], 30), "text": _s(r["message"], 160)} for r in rows]


# ---------------------------------------------------------------------------- the answer

class Dash:
    def __init__(self):
        self.day = Day()
        self.sources = {s.name: s for s in (
            Source("day", 5, self._day), Source("usage", 60, _usage), Source("slots", 15, _slots),
            Source("queue", 15, _queue), Source("engines", 4, _engines),
            Source("disk", 60, _disk), Source("events", 4, _events))}
        self._at, self._body = 0.0, b""

    async def _day(self, svc) -> dict:
        return await asyncio.to_thread(self.day.read, svc.db.reader())

    def body(self, svc) -> bytes:
        """The answer as bytes. Nothing in here waits."""
        now = time.monotonic()
        if self._body and now - self._at < KEEP_SECONDS:
            return self._body
        for s in self.sources.values():
            s.poke(svc)
        out = self.build(svc)
        body = _dump(out)
        while len(body) > MAX_BYTES:            # long names: the least used lines go first
            if not _shorten(out):
                break
            body = _dump(out)
        self._body, self._at = body, now
        return body

    def build(self, svc) -> dict:
        from . import observability
        from .livecount import meter_of
        now = observability.live(svc)
        day = self.sources["day"].data
        got = {n: s.data for n, s in self.sources.items()}
        try:
            tools_now = svc.mcp.active_calls()
        except Exception:                                         # noqa: BLE001
            tools_now = []
        out = {
            "ts": round(time.time(), 1),
            "requests": _requests(now),
            # what is not in this answer, by the name of its list
            "more": {"requests": max(0, len(now["calls"]) - MAX_ROWS),
                     "queue": max(0, len(got["queue"] or []) - MAX_ROWS)},
            "tools_now": [{"server": _s(x["server"], 40), "tool": _s(x["tool"], 60),
                           "s": x["seconds"], "from": list(caller_node(
                               x.get("source") or "", x.get("caller") or "",
                               x.get("client") or ""))} for x in tools_now[:MAX_ROWS]],
            **_speeds(svc, meter_of(svc.pool), now["calls"], day, got["engines"] or []),
            "services": _services(svc, day),
            "map": _map(day, now, tools_now),
            "day": None if day is None else {
                "requests": day["ok"] + day["fail"], "failed": day["fail"], "hours": day["hours"],
                "tokens": [[_s(k), a, b] for k, a, b in day["tokens"][:12]],
                "tokens_more": [sum(x[1] for x in day["tokens"][12:]),
                                sum(x[2] for x in day["tokens"][12:]), max(0, len(day["tokens"]) - 12)],
                "tools": [[_s(a, 40), _s(b, 60), n, f, ms]
                          for a, b, n, f, ms in day["tools"][:MAX_ROWS]],
                "tools_more": max(0, len(day["tools"]) - MAX_ROWS),
                "servers": [[_s(a, 40), n, f, ms, h] for a, n, f, ms, h in day["servers"][:12]],
                "servers_more": max(0, len(day["servers"]) - 12),
                "refs": [[k, REFS[k], n, day["ref_hours"][k],
                          round(day["seen"].get(("ref", k), 0)) or None, day["talks"].get(k)]
                         for k, n in day["refs"].items()],
                "wait": day["wait"]},
            **{k: got[k] for k in ("usage", "slots", "engines", "disk", "events")},
            "queue": got["queue"] and got["queue"][:MAX_ROWS],
            "sources": {n: s.state() for n, s in self.sources.items()}}
        return out


def _dump(out: dict) -> bytes:
    def text(v) -> bytes:
        return json.dumps(v, ensure_ascii=False, separators=(",", ":"), default=str,
                          allow_nan=False).encode("utf-8", "replace")
    try:
        return text(out)
    except ValueError:                  # an engine reported "not a number": a browser reads none
        return text(_finite(out))


def _finite(v: Any) -> Any:
    if isinstance(v, float):
        return v if math.isfinite(v) else None
    if isinstance(v, dict):
        return {k: _finite(x) for k, x in v.items()}
    return [_finite(x) for x in v] if isinstance(v, (list, tuple)) else v


def _shorten(out: dict) -> bool:
    m = out["map"]
    if len(m["edges"]) > 40:
        cut = len(m["edges"]) // 4
        m["edges"], m["edges_more"] = m["edges"][:-cut], m["edges_more"] + cut
        return True
    for k in ("events", "queue", "tools_now", "requests"):
        if len(out.get(k) or []) > 5:
            more = out.setdefault("more", {})
            more[k] = more.get(k, 0) + len(out[k]) - len(out[k]) // 2
            out[k] = out[k][:len(out[k]) // 2]
            return True
    n = len(m["nodes"])
    if n > 60:                              # the least used boxes, with their lines
        drop = set(sorted(range(n), key=lambda i: (m["nodes"][i]["live"],
                                                   m["nodes"][i]["n"] or 0))[:n // 4])
        for i in drop:
            kind = m["nodes"][i]["kind"]
            m["more"][kind] = m["more"].get(kind, 0) + 1
        new = {old: i for i, old in enumerate(x for x in range(n) if x not in drop)}
        m["nodes"] = [m["nodes"][x] for x in new]
        kept = [e for e in m["edges"] if e[0] in new and e[1] in new]
        m["edges_more"] += len(m["edges"]) - len(kept)
        m["edges"] = [[new[e[0]], new[e[1]], *e[2:]] for e in kept]
        return True
    for k in ("services", "slots"):
        if len(out.get(k) or []) > 12:
            out[k + "_more"] = out.get(k + "_more", 0) + len(out[k]) - len(out[k]) // 2
            out[k] = out[k][:len(out[k]) // 2]
            return True
    if len(out["models"]) > 10:
        cut = len(out["models"]) // 2
        out["models_more"] += len(out["models"]) - cut
        out["models"] = out["models"][:cut]
        return True
    d = out.get("day") or {}
    if len(d.get("tools") or []) > 8:
        cut = len(d["tools"]) // 2
        d["tools"], d["tools_more"] = d["tools"][:cut], d["tools_more"] + len(d["tools"]) - cut
        return True
    return False


def _requests(now: dict) -> list:
    out = []
    for c in now["calls"][:MAX_ROWS]:
        p = (c.get("progress") or {})
        pre = p.get("prefill") if isinstance(p.get("prefill"), dict) else {}
        q = p.get("queued") if isinstance(p.get("queued"), dict) else {}
        out.append({"id": _s(c.get("request_id"), 100), "who": _s(c.get("client_label")),
                    "persona": _s(c.get("persona")), "model": _s(c.get("model")),
                    "backend": _s(c.get("backend")), "phase": c.get("phase"), "s": c["seconds"],
                    "written": c.get("written"), "tps": c.get("tps"),
                    "ahead": q.get("ahead"), "read": pre.get("processed"),
                    "to_read": pre.get("total")})
    return out


def _speeds(svc, meter, calls: list, day: Optional[dict], engines: list) -> dict:
    """Every model with traffic: its speed now, what is usual for it, who uses it."""
    running: Counter = Counter()
    whole: set = set()                      # models with an answer asked for in one piece
    for c in calls:
        k = (c["model"], c["backend"])
        running[k] += 1
        if c.get("written") is None:
            whole.add(k)
    usual = (day or {}).get("speeds") or {}
    keys = set(meter.keys()) | set(running) | set(usual)
    engine = {e["backend"]: e["tps"] for e in engines if e.get("tps")}
    caps = {}
    for name, s in list((getattr(svc.pool, "backends", None) or {}).items()):
        caps[name] = (getattr(s.config, "max_concurrent", None), s.busy)
    nodes = (day or {}).get("nodes") or {}
    rows = []
    for k in keys:
        now: Optional[float] = round(meter.rate(k), 1)
        src = "counted"
        if not now and k in whole and engine.get(k[1]) and \
                len([x for x in running if x[1] == k[1]]) == 1:
            now, src = round(engine[k[1]], 1), "engine"
        elif not now and k in whole:
            now = None                      # one piece: only its engine could say, and does not
        u = usual.get(k)
        seats, busy = caps.get(k[1], (None, None))
        rows.append({"model": _s(k[0]), "backend": _s(k[1]), "now": now, "src": src,
                     "live": running.get(k, 0), "usual": u[0] if u else None,
                     "measured": bool(u and u[1]), "seats": seats, "busy": busy,
                     "n": None if day is None else nodes.get(("model", k[0]), 0)})
    rows.sort(key=lambda r: (-r["live"], -(r["now"] or 0), -(r["n"] or 0), r["model"]))
    series, rest = [], [0.0] * SERIES_POINTS
    lines = sorted(meter.keys(), key=lambda k: -meter.total(k))
    for k in lines[:MAX_SERIES]:
        series.append({"model": _s(k[0]), "backend": _s(k[1]),
                       "tps": meter.series(k, SERIES_POINTS)})
    for k in lines[MAX_SERIES:MAX_SERIES + MAX_REST]:
        rest = [round(a + b, 1) for a, b in zip(rest, meter.series(k, SERIES_POINTS))]
    return {"models": rows[:MAX_NODES], "models_more": max(0, len(rows) - MAX_NODES),
            "tps": round(sum(r["now"] or 0 for r in rows), 1),
            "series": series, "series_rest": rest if len(lines) > MAX_SERIES else None,
            "series_more": max(0, len(lines) - MAX_SERIES - MAX_REST)}


def _services(svc, day: Optional[dict]) -> list:
    out = []
    try:
        rows = svc.pool.backend_status()
    except Exception:                                             # noqa: BLE001
        rows = []
    for b in rows:
        if not b.get("enabled", True):
            continue
        ok = b.get("healthy")
        out.append({"name": _s(b["name"], 60), "kind": "models", "ok": ok, "busy": b.get("busy"),
                    "note": "" if ok or ok is None else _s(b.get("last_error"), 120)})
    try:
        usage = svc.mcp.usage()
    except Exception:                                             # noqa: BLE001
        usage = {}
    calls: Counter = Counter()
    bad: Counter = Counter()
    for server, _tool, n, fail, _avg in (day or {}).get("tools") or []:
        calls[server] += n
        bad[server] += fail
    for name in sorted(getattr(svc.mcp, "servers", None) or {}):
        # nobody asks a tool server how it is: what its calls of the day say is all there is
        n = calls.get(name, 0)
        ok = None if not n else bad[name] < n
        out.append({"name": _s(name, 60), "kind": "tools", "ok": ok,
                    "calls": None if day is None else n,
                    "failed": None if day is None else bad.get(name, 0),
                    "note": "" if ok is not False else
                    _s((usage.get(name) or {}).get("last_error"), 120)})
    return out[:80]


def _map(day: Optional[dict], now: dict, tools_now: list) -> dict:
    nodes: Counter = Counter((day or {}).get("nodes") or {})
    bad = (day or {}).get("bad") or {}
    edges: Counter = Counter((day or {}).get("edges") or {})
    seen = (day or {}).get("seen") or {}
    live: Counter = Counter()

    def go(*path, kind="m"):
        for n in path:
            nodes[n] += 0
            live[n] += 1
        for a, b in zip(path, path[1:]):
            edges[(a, b, kind)] += 0
            live[(a, b, kind)] += 1

    for c in now["calls"]:
        who = ("client", c["client_label"] if c.get("addr") or
               c.get("client") not in ("", None, "anonymous") else ROUTER)
        path = [who]
        if c.get("persona"):
            path.append(("persona", c["persona"]))
        path.append(("model", c["model"]))
        if c.get("backend"):
            path.append(("backend", c["backend"]))
        go(*path)
    for b in now["brain"]:
        go(("persona", b["persona"]) if b.get("persona") else ("client", b["client_label"]),
           ("model", b.get("model") or "brain"))
    for t in tools_now:
        go(caller_node(t.get("source") or "", t.get("caller") or "", t.get("client") or ""),
           ("tool", t["server"]), kind="t")
    kept, more = [], {}
    by: dict = defaultdict(list)
    for n in nodes:
        by[n[0]].append(n)
    for kind, ns in by.items():
        ns.sort(key=lambda n: (-live[n], -nodes[n], n[1]))
        kept += ns[:MAX_NODES]
        if len(ns) > MAX_NODES:
            more[kind] = len(ns) - MAX_NODES
    ids = {n: i for i, n in enumerate(kept)}        # an edge names its ends by place in the list
    es = [e for e in edges if e[0] in ids and e[1] in ids]
    es.sort(key=lambda e: (-live[e], -edges[e]))
    return {
        "nodes": [{"kind": n[0], "name": _s(REFS.get(n[1], n[1]) if n[0] == "ref" else n[1]),
                   "n": None if day is None else nodes[n],
                   "bad": None if day is None else bad.get(n, 0), "live": live[n],
                   "at": round(seen.get(n, 0)) or None} for n in kept],
        # [from, to, kind, count, live, last used]
        "edges": [[ids[a], ids[b], k, None if day is None else edges[(a, b, k)], live[(a, b, k)],
                   round(seen.get((a, b, k), 0)) or None] for a, b, k in es[:MAX_EDGES]],
        "edges_more": max(0, len(es) - MAX_EDGES), "more": more}


def forget(svc) -> None:
    """Usage or performance records were cleared: the day is counted again."""
    d = getattr(svc, "_dash", None)
    if d is not None:
        d.day.stale = True


def dash_of(svc) -> Dash:
    d = getattr(svc, "_dash", None)
    if d is None:
        d = svc._dash = Dash()
    return d


router = APIRouter()


@router.get("/admin/api/dash")
async def dash_feed(request: Request):
    """Everything the live dashboard shows, added up here (see the top of this file)."""
    svc = request.app.state.services
    return Response(dash_of(svc).body(svc), media_type="application/json",
                    headers={"Cache-Control": "no-store"})
