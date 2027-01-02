"""Agent assignments and leases (Roblox game factory plan 8.3, item 2.2; v0.181.309).

The router decides how many implementer agents each project may run on each backend group.

- **Groups** (`agent_leases.groups`) are named lists of backends: Claude, GPT, local, OpenRouter,
  or any other pool the admin makes. A backend may be in more than one group.
- **Assignments** (`agent_leases.assignments`) give a project a count in a group, with an
  optional lower count while the group's account usage is at or over a percentage (the 75 %
  rule that each coordinator keeps locally today).
- **Leases**: before a coordinator starts an implementer session it asks
  `POST /v1/foundry/agents/lease {project, role, persona, session}`. The router walks the
  persona's route chain in order, takes the groups those backends are in, and grants a lease from
  the first group the project has an assignment with room in. Otherwise it answers "wait" with
  the holders, or, when no group of the chain is assigned to the project at all, refuses with a
  plain reason. A lease is renewed with `.../renew` and freed with `.../release`; one nobody
  renews expires by itself after `lease_seconds`.
- **Off by default.** With `agent_leases.enforce` off, every lease is granted (and recorded, so
  Access → Agent assignments shows who would hold what) and coordinators keep their own local
  caps. Only implementer sessions take an agent; lead, reviewer and helper calls never do.

- **Users** (v0.181.320, plan 4.6 and 10.5): a row may be for a user instead of a project. It
  counts all of that user's projects together (a project's owner, Access -> Users -> Owners). A
  project uses its own row in a group first, then its owner's row. A user's own key (one given
  to a user who is not an admin) reaches only the groups that user's rows, or their projects'
  rows, give (agent_guard.py).
"""
from __future__ import annotations

import logging
import re
import time
import uuid
from typing import Optional

log = logging.getLogger(__name__)

TABLE = """CREATE TABLE IF NOT EXISTS agent_leases (
  id TEXT PRIMARY KEY, project TEXT NOT NULL, role TEXT, persona TEXT, session TEXT,
  grp TEXT, holder TEXT, enforced INTEGER, granted_ts REAL, renewed_ts REAL,
  expires_ts REAL, released_ts REAL)"""
COUNTED_ROLES = ("implementer",)
_ID = re.compile(r"^[A-Za-z0-9._:@/+-]{1,160}\Z")


class LeaseError(ValueError):
    def __init__(self, msg: str, code: str = "invalid", status: int = 400):
        super().__init__(msg)
        self.code, self.status = code, status


def ensure(db) -> None:
    db.execute(TABLE)
    db.execute("CREATE INDEX IF NOT EXISTS idx_agent_leases_live ON agent_leases"
               "(project, grp, released_ts, expires_ts)")


def _cfg(svc):
    return svc.config_store.config.agent_leases


def _clean(v, field: str, required: bool = True) -> str:
    s = str(v or "").strip()
    if not s:
        if required:
            raise LeaseError(f"{field} is required")
        return ""
    if not _ID.match(s):
        raise LeaseError(f"{field} has characters that are not allowed")
    return s


# ---------------------------------------------------------------------------- groups and counts

def groups_of(cfg, backend: str) -> list[str]:
    """The groups a backend is in, in the order the groups are listed."""
    return [g.name for g in cfg.groups if backend in (g.backends or [])]


def with_user_groups(svc, cfg, owner: str):
    """v0.181.426: the settings as the lease of a user's project reads them (users on, no admin's):
    with the connections' own groups the person has a row in (Access → Users: "agents at once") and
    the person's own connections, which nobody counts. A connection with a row of the person's own is
    drawn from there first; a group made by hand that has it too holds beside it (_pick)."""
    from types import SimpleNamespace
    from .owners import nonadmin_user, users_on
    from .user_access import CONN, belongs, group_of
    if not owner or not users_on(svc) or not nonadmin_user(svc, owner):
        return cfg
    backends = svc.config_store.config.backend_pool.internal.backends
    free = {group_of(b) for b in backends if belongs(svc, b) == owner}
    names = {a.group for a in cfg.assignments if a.user == owner and a.group.startswith(CONN)} | free
    own = [SimpleNamespace(name=g, backends=[b.name for b in backends if group_of(b) == g]) for g in sorted(names)]
    return SimpleNamespace(groups=[*own, *cfg.groups], assignments=cfg.assignments, enforce=cfg.enforce,
                           lease_seconds=cfg.lease_seconds, free=free) if own else cfg


def _beside(cfg, group: str) -> list:
    """The other groups that share a connection with this one, where one of the two is a
    connection's own."""
    here = next((set(g.backends or []) for g in cfg.groups if g.name == group), set())
    return [g.name for g in cfg.groups if g.name != group and here & set(g.backends or [])
            and (group.startswith("conn.") or g.name.startswith("conn."))]


def chain_groups(cfg, routes: list) -> list[str]:
    """The groups of a persona's route chain [(backend, model)], first route first, each once."""
    out: list[str] = []
    for be, _m in routes:
        here = groups_of(cfg, str(be))
        for g in [g for g in here if g.startswith("conn.")] or here:
            if g not in out:
                out.append(g)
    return out


def assignment(cfg, project: str, group: str, owner: str = ""):
    """The row a project draws from in a group: its own row first, then its owner's user row
    (plan 8.3: "project row first, then the user row")."""
    for a in cfg.assignments:
        if a.project and a.project == project and a.group == group:
            return a
    if owner:
        for a in cfg.assignments:
            if a.user and a.user == owner and a.group == group:
                return a
    return None


def has_user_rows(cfg) -> bool:
    return any(a.user for a in cfg.assignments)


def owner_fn(svc, cfg, strict: bool = False):
    """project -> owner, read only when some row is for a user ("" otherwise, so a router
    with project rows only reads nothing more than before). strict: a failed read raises
    (the lease then waits instead of granting past a user's total)."""
    if not has_user_rows(cfg):
        return lambda p: ""
    from .owners import owner_of

    def f(p):
        try:
            return owner_of(svc, p)
        except Exception:                                        # noqa: BLE001
            if strict:
                raise
            return ""
    return f


def rows_for(cfg, project: str, group: str, owner: str = "") -> list:
    """Every row a project's lease in `group` must have room in: its own row and its owner's
    user row, each when there is one. A project row is a share inside its owner's row: the
    user's total never grows by giving one of their projects a row of its own (plan 8.3,
    D29). An empty list: the project has no row in the group."""
    return [a for a in cfg.assignments if a.group == group and (
        (a.project and a.project == project and share_counts(cfg, a, owner))
        or (owner and a.user and a.user == owner))]


def share_counts(cfg, a, owner: str) -> bool:
    """v0.181.325: an admin's project row always counts; a user's share only while the user who
    made it still owns the project and has a row in its group (it never outlives the admin's
    grant, nor passes to a new owner)."""
    if not getattr(a, "share", False):
        return True
    return bool(owner) and getattr(a, "by", "") == owner and any(
        x.user == owner and x.group == a.group for x in cfg.assignments)


def open_in(cfg, project: str, group: str, owner: str = "") -> bool:
    """Can the project draw agents in the group at all (a row, and no row at 0)?"""
    rows = rows_for(cfg, project, group, owner)
    return bool(rows) and all(int(a.count) > 0 for a in rows)


def held_by(db, cfg, a, group: str, owner_of, now: Optional[float] = None) -> list:
    """The live leases a row holds: a project row its project's; a user row those of every
    project the user owns (their projects with rows of their own too)."""
    if a.project:
        return live(db, a.project, group, now)
    return [r for r in live(db, group=group, now=now) if owner_of(r["project"]) == a.user]


def used_pct(windows_by_backend: dict, backends: list) -> Optional[float]:
    """The highest `used` percent of the group's backends' account windows (a window marked
    applies: false for the model is left out), None when nothing was read."""
    best = None
    for be in backends:
        for acct in (windows_by_backend.get(be) or {}).get("accounts") or []:
            for w in acct.get("windows") or []:
                if w.get("applies") is False or w.get("rolled_over"):
                    continue
                try:
                    u = float(w.get("used"))
                except (TypeError, ValueError):
                    continue
                best = u if best is None else max(best, u)
    return best


def count_of(a, pct: Optional[float]) -> tuple[int, str]:
    """The assignment's count now, and why ("" or "lower count: usage 80% >= 75%")."""
    if a.low_count is not None and a.low_over_pct is not None and pct is not None \
            and pct >= float(a.low_over_pct):
        return int(a.low_count), f"lower count: usage {pct:.0f}% >= {float(a.low_over_pct):.0f}%"
    return int(a.count), ""


# ---------------------------------------------------------------------------- leases

def live(db, project: str = "", group: str = "", now: Optional[float] = None) -> list[dict]:
    now = time.time() if now is None else now
    q, args = ("SELECT * FROM agent_leases WHERE released_ts IS NULL AND expires_ts > ?", [now])
    if project:
        q += " AND project=?"
        args.append(project)
    if group:
        q += " AND grp=?"
        args.append(group)
    return [dict(r) for r in db.query(q + " ORDER BY granted_ts", tuple(args))]


def _holders(rows: list) -> list[dict]:
    return [{"lease_id": r["id"], "session": r["session"], "persona": r["persona"],
             "since": r["granted_ts"], "holder": r["holder"]} for r in rows]


async def _usage(svc, routes: list) -> dict:
    """{backend: evaluation} for the chain's routes (quota sources only, never a probe)."""
    out: dict = {}
    gate = getattr(svc, "quota_gate", None)
    if gate is None:
        return out
    for be, m in routes:
        if be in out:
            continue
        try:
            out[be] = dict(await gate.evaluate(be, m))
        except Exception:                                        # noqa: BLE001
            out[be] = {}
    return out


def _routes(svc, persona: str) -> list:
    p = svc.personas.get(persona) if persona else None
    if p is None or not p.get("enabled"):
        return []
    from .quota_gate import persona_routes
    return list(persona_routes(svc, p))


_PRUNED = {"ts": 0.0}


def _same_session(db, cfg, project: str, session: str, now: float) -> Optional[dict]:
    for r in live(db, project, now=now):
        if r["session"] == session:              # asked again (a retry): the same lease
            exp = now + float(cfg.lease_seconds)
            db.execute("UPDATE agent_leases SET renewed_ts=?, expires_ts=? WHERE id=?",
                       (now, exp, r["id"]))
            return {"granted": True, "enforced": bool(r["enforced"]), "lease_id": r["id"],
                    "group": r["grp"], "expires_ts": exp, "reason": "already held"}
    return None


async def lease(svc, body: dict, holder: str = "") -> dict:
    """Ask for an agent. Returns {granted, enforced, lease_id?, group?, expires_ts?, wait?,
    holders?, reason}. wait: true = try again later (no free agent, or no route of the persona
    can serve right now); wait: false = the assignments give this persona nothing for the
    project (or the persona does not exist)."""
    db = svc.db
    ensure(db)
    cfg = _cfg(svc)
    project = _clean(body.get("project"), "project")
    role = _clean(body.get("role") or "implementer", "role").lower()
    persona = _clean(body.get("persona"), "persona", required=False)
    session = _clean(body.get("session"), "session")
    now = time.time()
    if now - _PRUNED["ts"] > 3600:
        _PRUNED["ts"] = now
        try:
            prune(db)
        except Exception:                                        # noqa: BLE001
            log.exception("agent lease prune failed")
    if role not in COUNTED_ROLES:
        return {"granted": True, "enforced": False, "counted": False,
                "reason": f"a {role} session does not take an agent"}
    again = _same_session(db, cfg, project, session, now)
    if again:
        return again
    from .user_access import ask_for
    ask_for(project)                       # v0.181.426: the routes its owner may use, no others
    p = svc.personas.get(persona) if persona else None
    if persona and (p is None or not p.get("enabled")):
        if cfg.enforce:
            return {"granted": False, "enforced": True, "wait": False, "holders": [],
                    "reason": f"persona {persona} does not exist or is disabled"}
        routes = []
    else:
        routes = _routes(svc, persona) if persona else []
    owner_of = owner_fn(svc, cfg, strict=bool(cfg.enforce))
    try:
        owner = owner_of(project)
        cfg = with_user_groups(svc, cfg, owner)
    except Exception:                                            # noqa: BLE001
        return {"granted": False, "enforced": True, "wait": True, "holders": [],
                "reason": "the project owners could not be read: wait"}
    if persona:
        groups = chain_groups(cfg, routes)
    else:
        # no persona named: every group the project has a row in (its own or its owner's)
        groups = [g.name for g in cfg.groups if rows_for(cfg, project, g.name, owner)
                  or g.name in getattr(cfg, "free", ())]
    usage = await _usage(svc, routes) if cfg.enforce else {}
    now = time.time()
    # the await above may have let a retry of this same session in: look again
    again = _same_session(db, cfg, project, session, now)
    if again:
        return again
    pick, waits = "", []
    try:
        # v0.181.426: a user's sprint starts when the person has a place, also with `enforce` off
        from .owners import nonadmin_user, users_on
        if owner and groups and users_on(svc) and nonadmin_user(svc, owner):
            from .user_limits import room
            place = f"{project}/{session.split(':')[0]}"
            full = {g: room(svc, cfg, owner, g, place, owner_of) for g in groups}
            free = [g for g in groups if full[g] == ""]
            if not free and any(full.values()):
                return {"granted": False, "enforced": bool(cfg.enforce), "wait": True, "holders": [],
                        "reason": next(w for w in full.values() if w)}
            groups = free or groups
    except Exception:                                            # noqa: BLE001
        return {"granted": False, "enforced": True, "wait": True, "holders": [],
                "reason": "what the owner of this project may use could not be read: wait"}
    if cfg.enforce:
        try:
            pick, waits = _pick(db, cfg, project, groups, owner, owner_of, usage, now)
        except Exception:                                        # noqa: BLE001
            # an owner could not be read: wait rather than grant past a user's total
            return {"granted": False, "enforced": True, "wait": True, "holders": [],
                    "reason": "the project owners could not be read: wait"}
        if not pick:
            if waits:
                full = "; ".join(f"{w['group']}: {len(w['holders'])} of {w['count']}"
                                 + (f" for {w['user']}'s projects" if w["user"] else "")
                                 + (f" ({w['why']})" if w["why"] else "") for w in waits)
                return {"granted": False, "enforced": True, "wait": True,
                        "holders": [h for w in waits for h in w["holders"]],
                        "reason": f"{project} has no free agent ({full}): wait for one"}
            if persona and not routes:
                # the persona exists, but no route of it can serve right now (a backend down)
                return {"granted": False, "enforced": True, "wait": True, "holders": [],
                        "reason": f"no route of {persona} can serve right now: wait"}
            return {"granted": False, "enforced": True, "wait": False, "holders": [],
                    "reason": f"no assigned backend can serve {persona or 'this session'} for "
                              f"{project} (Access → Agent assignments)"}
    else:
        pick = groups[0] if groups else ""
    lid = uuid.uuid4().hex
    exp = now + float(cfg.lease_seconds)
    db.execute("INSERT INTO agent_leases (id, project, role, persona, session, grp, holder, "
               "enforced, granted_ts, renewed_ts, expires_ts) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
               (lid, project, role, persona, session, pick, holder[:120], int(bool(cfg.enforce)),
                now, now, exp))
    return {"granted": True, "enforced": bool(cfg.enforce), "lease_id": lid, "group": pick,
            "expires_ts": exp,
            "reason": "granted" if cfg.enforce else "granted (agent_leases.enforce is off)"}



def _pick(db, cfg, project: str, groups: list, owner: str, owner_of, usage: dict,
          now: float) -> tuple:
    """The first group with room in every row the project draws from, and the waits."""
    pick, waits = "", []
    for g in groups:
        if g in getattr(cfg, "free", ()):
            return g, waits                # the person's own connection
        if not open_in(cfg, project, g, owner):
            continue                       # no row, or a count of 0: no agents there
        gdef = next((x for x in cfg.groups if x.name == g), None)
        pct = used_pct(usage, list(gdef.backends if gdef else []))
        full = None
        beside = _beside(cfg, g)
        rows = [(a, g) for a in rows_for(cfg, project, g, owner)]   # its own row, then its owner's
        if g.startswith("conn."):           # v0.181.426: a group made by hand holds beside it
            rows += [(a, h) for h in beside for a in rows_for(cfg, project, h, owner)]
            if any(int(a.count) <= 0 for a, _h in rows):
                continue
        for a, h in rows:
            n, why = count_of(a, pct)
            held = held_by(db, cfg, a, h, owner_of, now)
            for other in ([] if h.startswith("conn.") else _beside(cfg, h)):
                held += held_by(db, cfg, a, other, owner_of, now)
            if len(held) >= n:
                full = (a, n, why, held)
                break
        if full is None:
            pick = g
            break
        a, n, why, held = full
        waits.append({"group": g, "count": n, "why": why, "holders": _holders(held),
                      "user": a.user})
    return pick, waits


def renew(svc, lease_id: str) -> dict:
    db = svc.db
    ensure(db)
    now = time.time()
    r = db.query_one("SELECT * FROM agent_leases WHERE id=?", (lease_id,))
    if not r:
        raise LeaseError("no such lease", "not_found", 404)
    if r["released_ts"] is not None or float(r["expires_ts"] or 0) <= now:
        raise LeaseError("the lease ended: ask for a new one", "ended", 409)
    exp = now + float(_cfg(svc).lease_seconds)
    db.execute("UPDATE agent_leases SET renewed_ts=?, expires_ts=? WHERE id=?",
               (now, exp, lease_id))
    return {"ok": True, "lease_id": lease_id, "expires_ts": exp}


def release(svc, lease_id: str) -> dict:
    db = svc.db
    ensure(db)
    r = db.query_one("SELECT * FROM agent_leases WHERE id=?", (lease_id,))
    if not r:
        raise LeaseError("no such lease", "not_found", 404)
    if r["released_ts"] is None:
        db.execute("UPDATE agent_leases SET released_ts=? WHERE id=?", (time.time(), lease_id))
    return {"ok": True, "lease_id": lease_id}


def prune(db, days: int = 14) -> None:
    """Ended leases older than `days` go (the table stays small)."""
    cut = time.time() - days * 86400
    db.execute("DELETE FROM agent_leases WHERE COALESCE(released_ts, expires_ts) < ?", (cut,))


# ---------------------------------------------------------------------------- the page

def _projects(svc) -> list[str]:
    """The deployed projects (the router's own settings document is not one)."""
    try:
        from foundry_automation import ROUTER_DOC
        from .machines import _project_ids
        return sorted(p for p in _project_ids(svc) if p and p != ROUTER_DOC)
    except Exception:                                            # noqa: BLE001
        return []


def _backend_names(svc) -> list[str]:
    try:
        return sorted(b.name for b in svc.config_store.config.backend_pool.internal.backends)
    except Exception:                                            # noqa: BLE001
        return []


def capacity(svc, group) -> Optional[int]:
    """The streams the group's backends can run at once: helpers_allowed + 1 per backend that
    sets it; None when any backend has no limit (a subscription or a pool without one)."""
    try:
        streams = {b["backend"]: b for b in svc.ledger.backend_streams()}
    except Exception:                                            # noqa: BLE001
        return None
    total = 0
    for be in group.backends or []:
        n = (streams.get(be) or {}).get("streams_allowed")
        if n is None:
            return None
        total += int(n)
    return total


def by_hand(assignments) -> list:
    """The rows of groups made by hand: those of a connection's own group are given under
    Access → Users (user_access.py)."""
    from .user_access import CONN
    return [a for a in assignments if not a.group.startswith(CONN)]


def warnings(svc, projects: Optional[list] = None) -> list[str]:
    cfg = _cfg(svc)
    out = []
    names = {g.name for g in cfg.groups}
    backends = set(_backend_names(svc))
    for g in cfg.groups:
        for be in g.backends or []:
            if backends and be not in backends:
                out.append(f"group {g.name}: no backend named {be}")
        cap = capacity(svc, g)
        want = sum(int(a.count) for a in cfg.assignments if a.group == g.name)
        if cap is not None and want > cap:
            out.append(f"group {g.name}: the assignments add up to {want}, its backends run "
                       f"{cap} at once")
    known = projects if projects is not None else _projects(svc)
    users = _user_names(svc) if has_user_rows(cfg) else set()
    for a in by_hand(cfg.assignments):
        who = a.project or f"user {a.user}"
        if a.group not in names:
            out.append(f"{who}: no group named {a.group}")
        if a.project and known and a.project not in known:
            out.append(f"{a.project}: no project with that id is deployed")
        if a.user and a.user not in users:
            out.append(f"user {a.user}: no user with that name (Access -> Users)")
    if cfg.enforce:
        have = set(zero_free(svc, cfg, known))
        for p in known:
            if p not in have:
                out.append(f"{p} has no assignment: with enforce on it gets 0 agents, and its "
                           f"sessions cannot use a backend that is in a group")
    return out


def _user_names(svc) -> set:
    try:
        from .owners import _users
        return _users(svc)
    except Exception:                                            # noqa: BLE001
        return set()


def zero_free(svc, cfg, projects: list) -> list:
    """The projects that get at least one agent somewhere (their own row or their owner's)."""
    owner_of = owner_fn(svc, cfg)
    out = []
    for p in projects:
        o = owner_of(p)
        theirs = with_user_groups(svc, cfg, o)
        if any(open_in(theirs, p, g.name, o) for g in theirs.groups) or getattr(theirs, "free", None):
            out.append(p)
        elif any(a.project == p and int(a.count) > 0 and not getattr(a, "share", False)
                 for a in cfg.assignments):
            out.append(p)                  # a row in a group the page has not made yet
    return out


def view(svc) -> dict:
    db = svc.db
    ensure(db)
    cfg = _cfg(svc)
    now = time.time()
    rows = live(db, now=now)
    projects = _projects(svc)
    owner_of = owner_fn(svc, cfg)
    try:
        from .owners import owners_snapshot
        ex, first = owners_snapshot(svc)
        owners = {p: (ex.get(p) or first) for p in projects}
    except Exception:                                            # noqa: BLE001
        owners, first = {}, ""
    return {
        "enforce": bool(cfg.enforce), "lease_seconds": int(cfg.lease_seconds),
        "groups": [{**g.model_dump(), "capacity": capacity(svc, g)} for g in cfg.groups],
        "assignments": [{**a.model_dump(),
                         "active": len(held_by(db, cfg, a, a.group, owner_of, now))}
                        for a in by_hand(cfg.assignments)],
        "users": sorted(_user_names(svc)),
        "owners": owners,
        "leases": [{k: r[k] for k in ("id", "project", "role", "persona", "session", "grp",
                                      "holder", "enforced", "granted_ts", "renewed_ts",
                                      "expires_ts")} for r in rows],
        "backends": _backend_names(svc),
        "projects": projects,
        "warnings": warnings(svc, projects),
        "rev": assignments_rev(by_hand(cfg.assignments)),
    }


def assignments_rev(assignments) -> str:
    """v0.181.339: a short hash of the assignment rows, so a page that saves the whole list
    learns when a user's share (My account) or another admin changed it meanwhile."""
    import hashlib
    import json
    rows = [a.model_dump() if hasattr(a, "model_dump") else dict(a) for a in assignments or []]
    return hashlib.sha256(json.dumps(rows, sort_keys=True, default=str).encode()).hexdigest()[:16]


def no_agents(svc, projects: list) -> list[dict]:
    """v0.181.341 (gap audit item 32, plan 7.2): the Inbox's "no agents assigned" items: the
    session's projects (empty = every project) that get 0 agents while assignments are enforced
    (they wait). Nothing while enforce is off (every lease is granted)."""
    cfg = _cfg(svc)
    if not cfg.enforce:
        return []
    known = _projects(svc)
    mine = [p for p in known if not projects or p in projects]
    have = set(zero_free(svc, cfg, mine))
    return [{"project": p, "text": "no agents assigned: its sprints wait until an admin gives "
             "it (or its owner) agents on Access -> Agent assignments"}
            for p in mine if p not in have]


def zero_projects(svc, cfg_new) -> list[str]:
    """Projects that would get 0 agents with `cfg_new` (enforce on)."""
    known = _projects(svc)
    have = set(zero_free(svc, cfg_new, known))
    return [p for p in known if p not in have]


# ---------------------------------------------------------------------------- HTTP

from fastapi import APIRouter, Request                           # noqa: E402
from fastapi.responses import JSONResponse                       # noqa: E402

router = APIRouter()


def _err(e: LeaseError) -> JSONResponse:
    return JSONResponse({"error": str(e), "code": e.code}, status_code=e.status,
                        headers={"Cache-Control": "no-store"})


async def _json(request: Request) -> dict:
    try:
        b = await request.json()
    except Exception:                                            # noqa: BLE001
        raise LeaseError("the body must be JSON")
    if not isinstance(b, dict):
        raise LeaseError("the body must be a JSON object")
    return b


def _allowed(project: str, svc=None) -> bool:
    from . import client_auth
    cur = client_auth.current()
    allowed = cur.get("projects") or []
    if svc is not None:                    # v0.181.320: a user's key, only that user's projects
        try:
            from .owners import key_projects
            lim = key_projects(svc, str(cur.get("client_id") or ""), list(allowed))
        except Exception:                                        # noqa: BLE001
            return False
        if lim is not None:
            return project in lim
    return not allowed or project in allowed


def _holder() -> str:
    from . import client_auth
    return str(client_auth.current().get("client_id") or "")


def _own(svc, lease_id: str) -> None:
    r = svc.db.query_one("SELECT project FROM agent_leases WHERE id=?", (lease_id,))
    if r and not _allowed(str(r["project"]), svc):
        raise LeaseError("this key may not use that project's leases", "forbidden", 403)


@router.post("/v1/foundry/agents/lease")
async def lease_endpoint(request: Request):
    """{project, role, persona, session}: an agent for an implementer session (plan 8.3)."""
    svc = request.app.state.services
    try:
        b = await _json(request)
        if not _allowed(str(b.get("project") or ""), svc):
            raise LeaseError("this key may not ask for that project", "forbidden", 403)
        out = await lease(svc, b, _holder())
    except LeaseError as e:
        return _err(e)
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


@router.post("/v1/foundry/agents/lease/{lease_id}/renew")
async def renew_endpoint(request: Request, lease_id: str):
    svc = request.app.state.services
    try:
        ensure(svc.db)
        _own(svc, lease_id)
        return JSONResponse(renew(svc, lease_id), headers={"Cache-Control": "no-store"})
    except LeaseError as e:
        return _err(e)


@router.post("/v1/foundry/agents/lease/{lease_id}/release")
async def release_endpoint(request: Request, lease_id: str):
    svc = request.app.state.services
    try:
        ensure(svc.db)
        _own(svc, lease_id)
        return JSONResponse(release(svc, lease_id), headers={"Cache-Control": "no-store"})
    except LeaseError as e:
        return _err(e)


@router.get("/admin/api/agent-assignments")
async def assignments_view(request: Request):
    return JSONResponse(view(request.app.state.services), headers={"Cache-Control": "no-store"})


@router.post("/admin/api/agent-assignments/leases/{lease_id}/release")
async def admin_release(request: Request, lease_id: str):
    try:
        return JSONResponse(release(request.app.state.services, lease_id),
                            headers={"Cache-Control": "no-store"})
    except LeaseError as e:
        return _err(e)


# the settings: only these keys are taken from the page (config POST allow-list)
ALLOWED = ("enforce", "lease_seconds", "groups", "assignments")


@router.post("/admin/api/config/agent_leases")
async def set_agent_leases(request: Request):
    """{enforce?, lease_seconds?, groups?, assignments?, confirm_zero?, rev?}: groups and
    assignments replace their lists. Turning enforce on while a project has no assignment needs
    confirm_zero: true (that project then gets 0 agents). v0.181.339: with rev (from the view),
    a save of assignments answers 409 when the rows changed meanwhile (a user's share)."""
    from .config import AgentLeasesConfig
    svc = request.app.state.services
    try:
        body = await _json(request)
    except LeaseError as e:
        return _err(e)
    cur = svc.config_store.config.agent_leases.model_dump()
    for k in ALLOWED:
        if k in body:
            cur[k] = body[k]
    if isinstance(body.get("assignments"), list):      # v0.181.426: what Access → Users gives stays
        cur["assignments"] = [a for a in body["assignments"] if not (
            isinstance(a, dict) and str(a.get("group") or "").startswith("conn."))]
    try:
        new = AgentLeasesConfig.model_validate(cur)
    except Exception as e:                                       # noqa: BLE001
        return JSONResponse({"error": f"invalid agent assignments: {e}", "code": "invalid"},
                            status_code=400)
    names = [g.name for g in new.groups]
    if len(names) != len(set(names)):
        return JSONResponse({"error": "group names must be unique", "code": "invalid"},
                            status_code=400)
    pairs = [(a.project, a.user, a.group) for a in new.assignments]
    if len(pairs) != len(set(pairs)):
        return JSONResponse({"error": "one assignment per project and group (and per user "
                                      "and group)", "code": "invalid"}, status_code=400)
    missing = [a.group for a in by_hand(new.assignments) if a.group not in names]
    if missing:
        return JSONResponse({"error": f"no group named {', '.join(sorted(set(missing)))}",
                             "code": "invalid"}, status_code=400)
    old = svc.config_store.config.agent_leases
    zero = zero_projects(svc, new) if new.enforce else []
    before = set(zero_projects(svc, old)) if old.enforce else set()
    newly = [p for p in zero if p not in before]
    if newly and body.get("confirm_zero") is not True:
        return JSONResponse({"error": ("turning enforce on" if not old.enforce else "this save")
                                      + " gives these projects 0 agents: " + ", ".join(newly),
                             "code": "confirm_zero", "zero": newly}, status_code=409)
    rev = body.get("rev")
    if rev is not None and not isinstance(rev, str):
        return JSONResponse({"error": "rev is text", "code": "invalid"}, status_code=400)

    def mutate(raw):
        # under the config store's write: the rows as they are now
        now_rows = AgentLeasesConfig.model_validate(raw.get("agent_leases") or {}).assignments
        mine = by_hand(new.assignments)
        new.assignments = [*mine, *(a for a in now_rows if a not in by_hand(now_rows))]
        dumped = new.model_dump(exclude_defaults=True)
        if rev and "assignments" in body:
            if assignments_rev(by_hand(now_rows)) != rev:
                raise LeaseError("the agent assignments changed meanwhile (a user's share or "
                                 "another admin): reload the page and save again",
                                 "changed", 409)
        if dumped:
            raw["agent_leases"] = dumped
        else:
            raw.pop("agent_leases", None)
    want = sorted({a.user for a in new.assignments if a.user})
    if want:
        # v0.181.320: rows name users that exist; the check and the write under the users'
        # lock, so the user cannot be deleted in between (a user named here cannot be deleted)
        from starlette.concurrency import run_in_threadpool
        from . import users as U

        def _save():
            with U.store_svc(svc)._wlock:
                gone = [u for u in want if u not in _user_names(svc)]
                if gone:
                    raise LeaseError(f"no user named {', '.join(gone)} (Access -> Users)")
                svc.config_store.save(mutate)
        try:
            await run_in_threadpool(_save)
        except LeaseError as e:
            return _err(e)
    else:
        try:
            svc.config_store.save(mutate)
        except LeaseError as e:
            return _err(e)
    return {"ok": True, "agent_leases": svc.config_store.config.agent_leases.model_dump(),
            "warnings": warnings(svc), "rev": assignments_rev(
                by_hand(svc.config_store.config.agent_leases.assignments))}
