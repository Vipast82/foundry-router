"""Agent assignments, what holds a session to them (Roblox game factory plan 8.3; v0.181.310).

Nothing here acts while `agent_leases.enforce` is off.

- **Session link.** A coordinator sends the lease id in the session's binding
  (meta.agent_lease). The lease is tied to that work session and freed when the session ends,
  so a coordinator that forgets to release it does not hold the agent until the lease time
  runs out.
- **Backstop.** Each assignment becomes a budget rule while enforce is on:
  match {project, role: implementer, backend: the group's backends}, max_active = the count,
  active_by session. A coordinator that skips the lease is still held. These rules are derived,
  never written into budgets.rules, so Victor's rule list does not change.
- **Closed backends (D20).** A bound session's calls never reach a backend that is in a group
  its project has no assignment for. The pool leaves such backends out (pool/internal.py
  _candidates), and a strict persona's chain skips models only they serve, so the session is
  refused with a plain reason instead of a silent switch. A backend in no group stays open.
  Calls that carry no bound session (chat, other clients) are never closed.
"""
from __future__ import annotations

import time
from typing import Optional

_SVC = None                 # set by install(): the router's services
_CACHE: dict = {"rules": (None, []), "closed": {}, "lease_grp": {}}


def install(svc) -> None:
    global _SVC
    _SVC = svc
    try:
        svc.ledger.extra_rules = lambda: backstop_rules(svc.config_store.config)
        svc.ledger.active_filter = lambda rule, key: counts(svc.db, rule, key)
    except Exception:                                            # noqa: BLE001
        pass


def counts(db, rule, key: str) -> bool:
    """Does an active session still hold a place in a backstop rule (agents:<project>:<group>)?
    Not once its work binding ended (its lease was freed and given to the next session), and not
    when its lease is in another group (a session that fell back to this group's backends)."""
    name = str(getattr(rule, "name", "") or "")
    if not name.startswith("agents:"):
        return True
    group = name.split(":", 2)[2] if name.count(":") >= 2 else ""
    from .orchestration import _REGISTRY
    if _REGISTRY is None:
        return True
    b = _REGISTRY.lookup(key)
    if b is None:
        return False
    try:
        import json
        meta = b.get("meta") or {}
        meta = json.loads(meta) if isinstance(meta, str) else meta
        lid = str((meta or {}).get("agent_lease") or "")
    except Exception:                                            # noqa: BLE001
        lid = ""
    if not lid:
        return True
    hit = _CACHE["lease_grp"].get(lid)
    if hit is None:
        try:
            r = db.query_one("SELECT grp FROM agent_leases WHERE id=?", (lid,))
            hit = str((r or {}).get("grp") or "")
        except Exception:                                        # noqa: BLE001
            return True
        if len(_CACHE["lease_grp"]) > 2048:
            _CACHE["lease_grp"].clear()
        _CACHE["lease_grp"][lid] = hit
    return not hit or hit == group


def _cfg(app_cfg):
    return getattr(app_cfg, "agent_leases", None)


# ---------------------------------------------------------------------------- session link

def link(db, lease_id: str, session_id: str, project: str) -> None:
    """Tie a lease to the work session that serves it (from the session's binding). Only a
    lease of the session's own project, still held."""
    if not lease_id or not session_id or not project:
        return
    from . import agent_leases as AL
    AL.ensure(db)
    if not _CACHE.get("altered"):
        cols = {str(r.get("name")) for r in db.query("PRAGMA table_info(agent_leases)")}
        if "work_session" not in cols:
            db.execute("ALTER TABLE agent_leases ADD COLUMN work_session TEXT")
        _CACHE["altered"] = True
    db.execute("UPDATE agent_leases SET work_session=? WHERE id=? AND project=? "
               "AND released_ts IS NULL", (session_id, lease_id, project))


def release_for_session(db, session_id: str) -> int:
    """The session ended: free the lease tied to it."""
    if not session_id:
        return 0
    try:
        return int(db.execute_count(
            "UPDATE agent_leases SET released_ts=? WHERE work_session=? AND released_ts IS NULL",
            (time.time(), session_id)) or 0)
    except Exception:                                            # noqa: BLE001
        return 0                                   # no table or column yet: nothing tied


# ---------------------------------------------------------------------------- backstop

def backstop_rules(app_cfg) -> list:
    c = _cfg(app_cfg)
    if c is None or not c.enforce:
        return []
    held, rules = _CACHE["rules"]
    if held is c:                         # a save makes a new config object
        return rules
    from .config import BudgetRule
    groups = {g.name: list(g.backends or []) for g in c.groups}
    out = []
    for a in c.assignments:
        bes = groups.get(a.group) or []
        if not bes or int(a.count) <= 0:
            continue                               # a count of 0: its backends are closed
        out.append(BudgetRule(
            name=f"agents:{a.project}:{a.group}",
            match={"project": a.project, "role": "implementer", "backend": bes},
            max_active=int(a.count),
            active_by="session", window_minutes=0, idle_seconds=300))
    _CACHE["rules"] = (c, out)            # one write: a reader never sees a mixed pair
    return out


# ---------------------------------------------------------------------------- closed backends

def closed_backends(app_cfg, project: str) -> set:
    """Backends a project's bound sessions may not use: in some group, and in none the project
    has a row with a count above 0."""
    c = _cfg(app_cfg)
    if c is None or not c.enforce or not project:
        return set()
    held = _CACHE["closed"].get(project)
    if held is not None and held[0] is c:  # a save makes a new config object
        return held[1]
    open_groups = {a.group for a in c.assignments if a.project == project and int(a.count) > 0}
    grouped, open_be = set(), set()
    for g in c.groups:
        for be in g.backends or []:
            grouped.add(be)
            if g.name in open_groups:
                open_be.add(be)
    out = grouped - open_be
    if len(_CACHE["closed"]) > 256:
        _CACHE["closed"].clear()
    _CACHE["closed"][project] = (c, out)
    return out


def current_project() -> str:
    """The project of the bound session the current request carries ('' for none)."""
    try:
        from .client_auth import current
        from .orchestration import _REGISTRY
        sid = current().get("session_id") or ""
        if not sid or _REGISTRY is None:
            return ""
        return str((_REGISTRY.lookup(sid) or {}).get("project_id") or "")
    except Exception:                                            # noqa: BLE001
        return ""


def closed_now() -> set:
    """The backends closed to the current request (empty while enforce is off)."""
    svc = _SVC
    if svc is None:
        return set()
    try:
        app_cfg = svc.config_store.config
    except Exception:                                            # noqa: BLE001
        return set()
    c = _cfg(app_cfg)
    if c is None or not c.enforce:
        return set()
    return closed_backends(app_cfg, current_project())


def refusal(persona_name: str) -> Optional[str]:
    """The plain reason when the current request's project has nothing open in a chain."""
    p = current_project()
    if not p:
        return None
    return f"no assigned backend can serve {persona_name} for {p} (Access → Agent assignments)"
