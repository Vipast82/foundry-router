"""Agent assignments, what holds a session to them (Roblox game factory plan 8.3; v0.181.310).

The backstop and the closed groups act only while `agent_leases.enforce` is on. What a user may
reach at all (v0.181.426, user_access.py) holds as soon as users are on.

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
  Calls that carry no bound session (chat, other clients) are never closed, except:
- **A call without a key (v0.181.371).** While users are on it is nobody's: every group is
  closed for it. The operator chat is a signed-in admin's, so it is not one.
- **A user's own key (v0.181.320, plan 10.5, D20).** While users are on, a call made with a key
  given to a user who is not an admin reaches only the groups that user's rows (or their
  projects' rows) give. A project row is a share inside its owner's row (both must have
  room; a row at 0 closes the group). A user row's backstop rule matches all of the user's
  projects together. Such a key never takes another user's bound session (client_auth drops
  it), and here a session of a project the key's user does not own is not used either.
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
        # v0.181.338 (D46): a user's call with no bound session (keyed user:<name>:<its own
        # session header>, or client/persona without one; budget CallCtx.key) holds a place
        # in its user's row only while it is in flight, so a chat that ended never keeps the
        # user's sprint sessions waiting
        if name.startswith("agents:@") and ("/" in key or key.startswith("user:")):
            return _in_flight(key)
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
    if hit.startswith("conn.") and not group.startswith("conn."):
        return True                          # v0.181.426: leased on a connection's own row: it is
    return not hit or hit == group           # at work on one of this group's connections


def _in_flight(key: str) -> bool:
    try:
        return any(c.key("session") == key for c in list(_SVC.ledger._active.values()))
    except Exception:                                            # noqa: BLE001
        return True                     # cannot tell: it counts (fail closed)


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

_TTL = 5.0                  # rows for users follow project owners, read at most this often


def _user_rows(c) -> bool:
    return any(getattr(a, "user", "") for a in c.assignments)


def _owner_of(project: str) -> str:
    try:
        from .owners import owner_of
        return owner_of(_SVC, project) if _SVC is not None else ""
    except Exception:                                            # noqa: BLE001
        return ""


def _projects_of(user: str) -> list:
    """Every project `user` owns: those given to them by name, and for the first admin also
    every project nobody was given. Raises when the owners cannot be read."""
    from .owners import owners_snapshot
    ex, first = owners_snapshot(_SVC)
    mine = {p for p, o in ex.items() if o == user}
    if user and user == first:             # only then the deployed list is needed
        from .agent_leases import _projects
        mine |= {p for p in _projects(_SVC) if p not in ex}
    return sorted(mine)


# a key with these scopes is a coordinator's or a workstation's (its sprint work is counted
# through its bound sessions), never a person's own client
MACHINE_SCOPES = {"orchestration", "telemetry"}


def _machine_keys() -> set:
    """The keys of enrolled workstations (coordinator, Kilo, relay, OpenCode): a machine's,
    never a person's own client."""
    try:
        from .machines import ws_key_names
        return {k for m in _SVC.machines.list() if m.get("kind") == "workstation"
                for k in ws_key_names(str(m.get("name") or "")) if m.get("name")}
    except Exception:                                            # noqa: BLE001
        return set()


def _nonadmin(user: str) -> bool:
    """While users are on: `user` exists and is not an enabled admin."""
    try:
        from .owners import nonadmin_user, users_on
        return users_on(_SVC) and nonadmin_user(_SVC, user)
    except Exception:                                            # noqa: BLE001
        return False


def _literal(s: str) -> str:
    """`s` as an fnmatch pattern that matches only itself."""
    return "".join(f"[{ch}]" if ch in "*?[" else ch for ch in str(s))


def backstop_rules(app_cfg) -> list:
    c = _cfg(app_cfg)
    if c is None or not c.enforce:
        return []
    hit = _CACHE["rules"]
    users = _user_rows(c)
    if hit[0] is c and (not users or time.monotonic() - (hit[2] if len(hit) > 2 else 0) < _TTL):
        return hit[1]                     # a save makes a new config object
    if users and _SVC is None:
        return hit[1] if hit[0] is c else []
    from .config import BudgetRule
    groups = {g.name: list(g.backends or []) for g in c.groups}
    out = []
    for a in c.assignments:
        bes = groups.get(a.group) or []
        if not bes or int(a.count) <= 0:
            continue                               # a count of 0: its backends are closed
        if getattr(a, "user", ""):
            try:
                projects = _projects_of(a.user)
            except Exception:                                    # noqa: BLE001
                # the owners could not be read: keep the rules built last time
                if hit[0] is c:
                    return hit[1]
                continue                   # the project rows still get theirs
            # v0.181.338 (D46): while users are on, the calls a non-admin user's own keys make
            # with no bound session count against the same number (escaped: rules match with
            # fnmatch, and a key name is any text)
            keys = []
            if _nonadmin(a.user):
                mk = _machine_keys()
                keys = [_literal(k.name) for k in (app_cfg.clients or [])
                        if str(getattr(k, "owner", "") or "") == a.user and k.name
                        and k.name not in mk
                        and not set(getattr(k, "scopes", None) or []) & MACHINE_SCOPES]
            if not projects and not keys:
                continue
            if not keys:                   # as before v0.181.338
                match = {"backend": bes, "project": projects, "role": "implementer"}
            else:
                arms = [{"client": keys, "project": ""}]
                if projects:
                    arms.insert(0, {"project": projects, "role": "implementer"})
                match = {"backend": bes, "any": arms}
            out.append(BudgetRule(
                name=f"agents:@{a.user}:{a.group}",
                match=match,
                max_active=int(a.count),
                active_by="session", window_minutes=0, idle_seconds=300))
            continue
        if getattr(a, "share", False):
            # v0.181.325: a user's share caps its project only while it counts (its maker still
            # owns the project and has a row in the group); the user row's rule caps the rest
            from .agent_leases import share_counts
            if not share_counts(c, a, _owner_of(a.project)):
                continue
        out.append(BudgetRule(
            name=f"agents:{a.project}:{a.group}",
            match={"project": a.project, "role": "implementer", "backend": bes},
            max_active=int(a.count),
            active_by="session", window_minutes=0, idle_seconds=300))
    _CACHE["rules"] = (c, out, time.monotonic())   # one write: never a mixed pair
    return out


# ---------------------------------------------------------------------------- closed backends

def _closed_for(c, open_groups: set) -> set:
    grouped, open_be = set(), set()
    for g in c.groups:
        for be in g.backends or []:
            grouped.add(be)
            if g.name in open_groups:
                open_be.add(be)
    return grouped - open_be


def closed_backends(app_cfg, project: str, owner: str = "") -> set:
    """Backends a project's bound sessions may not use: in some group, and in none the project
    draws from with a count above 0 (its own row first, then its owner's user row)."""
    c = _cfg(app_cfg)
    if c is None or not c.enforce or not project:
        return set()
    key = (project, owner)
    held = _CACHE["closed"].get(key)
    if held is not None and held[0] is c:  # a save makes a new config object
        return held[1]
    from .agent_leases import open_in
    open_groups = {g.name for g in c.groups if open_in(c, project, g.name, owner)}
    # a project row in a group the page has not made yet changes nothing (no backends)
    out = _closed_for(c, open_groups)
    if len(_CACHE["closed"]) > 256:
        _CACHE["closed"].clear()
    _CACHE["closed"][key] = (c, out)
    return out


def _all_grouped(c) -> set:
    return {be for g in c.groups for be in (g.backends or [])}


def user_closed(app_cfg, user: str) -> set:
    """Backends a user's own key may not use (calls with no bound session of the user's own):
    in some group, and in none the user's row opens (count above 0), or, in a group with no
    row for the user, none of their projects' rows opens. Read from the owner snapshot (no
    database work per call; kept for 5 seconds)."""
    c = _cfg(app_cfg)
    if c is None or not c.enforce or not user:
        return set()
    key = ("@user", user)
    held = _CACHE["closed"].get(key)
    now = time.monotonic()
    if held is not None and held[0] is c and now - held[2] < _TTL:
        return held[1]
    try:
        mine = set(_projects_of(user))
    except Exception:                                            # noqa: BLE001
        return _all_grouped(c)             # fail closed
    open_groups = set()
    for g in c.groups:
        urow = [a for a in c.assignments if a.group == g.name and getattr(a, "user", "") == user]
        if urow:
            if int(urow[0].count) > 0:
                open_groups.add(g.name)
        elif any(a.group == g.name and a.project in mine and int(a.count) > 0
                 for a in c.assignments if a.project and not getattr(a, "share", False)):
            open_groups.add(g.name)
    out = _closed_for(c, open_groups)
    if len(_CACHE["closed"]) > 256:
        _CACHE["closed"].clear()
    _CACHE["closed"][key] = (c, out, now)
    return out


def current_user() -> Optional[str]:
    """The non-admin user whose own key the current request carries ("" for none, None when
    it could not be read: the caller fails closed)."""
    svc = _SVC
    if svc is None:
        return ""
    try:
        from .client_auth import current
        cur = current()
        if "owner_user" in cur:            # read once by the middleware for this request
            v = cur["owner_user"]
            return None if v is None else str(v or "")
        if cur.get("users_on"):
            return None                    # v0.181.371: a call without a key: nobody's
        from .owners import key_user
        return key_user(svc, str(cur.get("client_id") or ""))
    except Exception:                                            # noqa: BLE001
        return None


def user_held() -> bool:
    """Is the current request a user's key held to agent assignments (enforce on)?"""
    svc = _SVC
    try:
        c = _cfg(svc.config_store.config) if svc is not None else None
    except Exception:                                            # noqa: BLE001
        return False
    if c is None or not c.enforce:
        return False
    return current_user() != ""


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


def closed_now(model: str = "") -> set:
    """The backends closed to the current request for `model` (without one: for every model):
    user_access.gate says it."""
    from .user_access import gate
    g = gate()
    return g.shut(model) if g is not None else set()


def leased_closed() -> set:
    """The backends the agent assignments close to a call that is not a user's (empty while
    enforce is off)."""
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
    u = current_user()
    if u is None:
        return _all_grouped(c)             # the key's owner could not be read: fail closed
    p = current_project()
    if p:
        return closed_backends(app_cfg, p, _owner_of(p) if _user_rows(c) else "")
    return set()


def refusal(persona_name: str) -> Optional[str]:
    """The plain reason when the current request's project, or the user whose key it carries,
    has nothing open in a chain."""
    from .user_access import refusal as held_refusal
    if why := held_refusal(persona_name):
        return why
    u = current_user()
    p = current_project()
    if u is None:
        from .client_auth import current
        if (current() or {}).get("client_id", "anonymous") == "anonymous":
            return (f"no assigned backend can serve {persona_name} for a call without a key: "
                    f"give this program a client key (Access → Clients & Keys)")
        return (f"no assigned backend can serve {persona_name}: this key's owner could not "
                f"be read (Access → Agent assignments)")
    if u and not (p and _owner_of(p) == u):
        return (f"no assigned backend can serve {persona_name} for {u}'s keys "
                f"(Access → Agent assignments)")
    if p:
        return (f"no assigned backend can serve {persona_name} for {p} "
                f"(Access → Agent assignments)")
    return None
