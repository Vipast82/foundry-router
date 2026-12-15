"""My usage (v0.181.326, Roblox game factory plan phase 4, item 4.11, plan 10 data table, D16).

A user sees their own usage on My account: the calls, tokens and metered cost of their own
projects and their own keys over the last day and week, the agents their projects hold now
against what an admin gave them, and one plain status for the shared subscriptions: ok or
tight (unknown while nothing was read). Never another user's numbers, never the accounts'
windows, names or percentages (D16).

- GET /auth/me/usage: the /ui session of a user who signed in with their password
  (account._me). Admins see the same for their own named projects and keys (their full
  figures stay on the admin pages).

The shared status: tight when any enabled subscription backend's 5-hour or weekly window (also
each CLIProxyAPI provider's) is at 75% or more of its cutoff (Claude 100 → 75%, GPT 95 → about
71%), ok when every fresh reading is under that, unknown when there is no fresh reading. The
status and each user's figures are read at most once a minute.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from .account import _guard, _me, _svc

router = APIRouter()

TIGHT_AT = 0.75                 # of a window's cutoff
_SHARED: dict = {"ts": 0.0, "status": "unknown"}
SHARED_TTL = 60.0
_MINE: dict = {}                # user -> (monotonic ts, figures), read at most once a minute
_MINE_LOCK = threading.Lock()


def shared_status(usage: dict) -> str:
    """ok / tight / unknown from automation_view.normalize_usage's rows (never shown)."""
    worst = None
    for row in (usage or {}).values():
        if not row.get("subscription") or not row.get("enabled", True):
            continue
        cut = row.get("cutoff_pct") or 95.0
        ws = list((row.get("windows") or {}).values())
        for pw in (row.get("provider_windows") or {}).values():   # CLIProxyAPI per provider
            ws += list((pw or {}).values())
        for w in ws:
            u = w.get("used_pct")
            if u is None or w.get("stale"):
                continue
            r = float(u) / float(cut)
            worst = r if worst is None else max(worst, r)
    if worst is None:
        return "unknown"
    return "tight" if worst >= TIGHT_AT else "ok"


async def _shared(svc) -> str:
    now = time.monotonic()
    if _SHARED["ts"] and now - _SHARED["ts"] < SHARED_TTL:
        return _SHARED["status"]
    try:
        from .ui.automation_routes import live_usage
        st = shared_status(await live_usage(svc))
    except Exception:                                            # noqa: BLE001
        import logging
        logging.getLogger(__name__).exception("my usage: the shared status could not be read")
        st = "unknown"
    _SHARED.update(ts=now, status=st)
    return st


def _keys(svc, user: str) -> list:
    return sorted(c.name for c in svc.config_store.config.clients or []
                  if str(getattr(c, "owner", "") or "") == user)


def _figures(svc, user: str) -> dict:
    from .my_slots import _own_projects
    from .automation_view import backend_family
    projects, keys = _own_projects(svc, user), _keys(svc, user)
    out = {"projects": projects, "keys": keys, "day": None, "week": None, "agents": []}
    if not projects and not keys:
        return out
    db = svc.db.reader() if hasattr(svc.db, "reader") else svc.db
    # only the lists that have something: an empty list never matches the rows with no
    # project or no key (every unbound call on the router)
    parts, args = [], []
    if projects:
        parts.append(f"project_id IN ({','.join('?' * len(projects))})")
        args += projects
    if keys:
        parts.append(f"client_id IN ({','.join('?' * len(keys))})")
        args += keys
    mine = "(" + " OR ".join(parts) + ")"
    now = time.time()
    utc = datetime.now(timezone.utc)
    for name, secs in (("day", 86400), ("week", 7 * 86400)):
        f = {"calls": 0, "input_tokens": 0, "output_tokens": 0, "by_family": {},
             "cost_usd": 0.0}
        for r in db.query("SELECT backend, COUNT(*) AS n, SUM(COALESCE(input_tokens,0)) AS i, "
                          "SUM(COALESCE(output_tokens,0)) AS o FROM usage_events WHERE ts >= ? "
                          f"AND status IN ('settled','error') AND {mine} GROUP BY backend",
                          (now - secs, *args)):
            fam = backend_family(str(r["backend"] or ""))
            n, i, o = int(r["n"] or 0), int(r["i"] or 0), int(r["o"] or 0)
            f["calls"] += n
            f["input_tokens"] += i
            f["output_tokens"] += o
            b = f["by_family"].setdefault(fam, {"calls": 0, "tokens": 0})
            b["calls"] += n
            b["tokens"] += i + o
        # request_log.ts is ISO8601 UTC: compared as text, so its index is used
        since = (utc - timedelta(seconds=secs)).isoformat()
        row = db.query_one("SELECT COALESCE(SUM(est_cost_usd),0) AS c FROM request_log WHERE "
                           f"ts >= ? AND {mine}", (since, *args))
        f["cost_usd"] = round(float(row["c"]) if row else 0.0, 4)
        out[name] = f
    from . import agent_leases as AL
    AL.ensure(svc.db)                    # a router where no lease was ever asked for
    cfg = svc.config_store.config.agent_leases
    held: dict = {}
    for r in AL.live(db):
        if r["project"] in projects:
            held[r["grp"]] = held.get(r["grp"], 0) + 1
    groups = {a.group for a in cfg.assignments if a.user == user} | set(held)
    out["agents"] = [{"group": g, "in_use": held.get(g, 0),
                      "given": next((int(a.count) for a in cfg.assignments
                                     if a.user == user and a.group == g), None)}
                     for g in sorted(groups)]
    return out


def _cached(svc, user: str) -> dict:
    now = time.monotonic()
    with _MINE_LOCK:
        hit = _MINE.get((id(svc), user))
        if hit and now - hit[0] < SHARED_TTL:
            return hit[1]
    out = _figures(svc, user)
    with _MINE_LOCK:
        if len(_MINE) > 500:
            _MINE.clear()
        _MINE[(id(svc), user)] = (now, out)
    return out


@router.get("/auth/me/usage")
@_guard
async def my_usage(request: Request):
    s = _me(request)
    svc = _svc(request)
    try:
        out = dict(await run_in_threadpool(_cached, svc, s["user"]))
    except Exception:                                            # noqa: BLE001
        import logging
        logging.getLogger(__name__).exception("my usage: the figures could not be read")
        return JSONResponse({"error": {"code": "unavailable",
                                       "message": "your usage could not be read: try again "
                                                  "in a moment"}}, status_code=503)
    out["shared"] = await _shared(svc)
    out.pop("keys", None)
    return JSONResponse(out, headers={"Cache-Control": "no-store"})
