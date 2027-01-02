"""Owners of projects, keys, machines, slots and secret groups (Roblox game factory plan
10.1, phase 4 item 4.2, v0.181.316).

Every one of these has an owner: a user (users.py). Nothing is moved by hand to get there:
an owner that was never set is the FIRST ADMIN (the oldest enabled admin user), so every
existing project, key, machine, slot and secret group is Victor's from the moment he makes
his own user (the plan's migration), and stays his until an admin gives it to someone else.

- A project's owner is kept in the router (`project_owners`, beside automation_store). A
  project id stays unique across users (it is one id space: automation_store's).
- A key's owner is `clients[].owner` in the config (Clients & Keys, the Users page).
- A machine or slot has its own owner column; empty = the owner of its project, so an
  enrollment made for a user's project belongs to that user.
- A secret group belongs to its project's owner; `shared` belongs to no user (admins only).

Ownership changes nothing that runs yet: the data filters (4.4) read it. Admin only.
"""

from __future__ import annotations

import threading
import time
from typing import Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .objkey import key_of

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS project_owners (
        project TEXT PRIMARY KEY, owner TEXT NOT NULL, set_ts REAL NOT NULL,
        set_by TEXT NOT NULL DEFAULT '')""",
)
SHARED_GROUP = "shared"
KINDS = ("project", "client", "machine")


class OwnerError(Exception):
    def __init__(self, msg: str, code: str = "bad_request", status: int = 400):
        super().__init__(msg)
        self.code, self.status = code, status


def _ensure(db) -> None:
    if getattr(db, "_project_owners_ready", False):
        return
    for s in SCHEMA:
        db.execute(s)
    try:
        db._project_owners_ready = True
    except AttributeError:
        pass


# ------------------------------------------------------------------------------ reads

def first_admin(svc) -> str:
    """The oldest enabled admin user: the owner of everything nobody was given (""
    while there are no users)."""
    from . import users as U
    U.store_svc(svc)
    r = svc.db.query_one("SELECT name FROM users WHERE role='admin' AND enabled=1 "
                         "ORDER BY created_ts, name LIMIT 1")
    return str(r["name"]) if r else ""


def _users(svc) -> set:
    from . import users as U
    U.store_svc(svc)                      # makes the users table on a new database
    return {r["name"] for r in svc.db.query("SELECT name FROM users")}


def _live(svc, own: str, live: Optional[set] = None) -> str:
    """An owner name that names no user (a deleted user, a restored config version) counts
    as unset, so a user made later with that name never inherits it. `live`: the user
    names, when the caller already read them."""
    own = str(own or "")
    return own if own and own in (live if live is not None else _users(svc)) else ""


def live_owner(svc, own: str) -> str:
    """For other modules: the owner name as it counts ("" when it names no user)."""
    return _live(svc, own)


def _explicit_projects(svc) -> dict:
    _ensure(svc.db)
    from . import users as U
    U.store_svc(svc)
    live = _users(svc)
    return {r["project"]: r["owner"] for r in svc.db.query("SELECT project, owner FROM project_owners")
            if r["owner"] in live}


def project_owner(svc, project: str, _cache: Optional[dict] = None) -> str:
    own = (_cache if _cache is not None else _explicit_projects(svc)).get(project or "")
    return own or first_admin(svc)


def client_owner(svc, client) -> str:
    own = getattr(client, "owner", None) if not isinstance(client, dict) else client.get("owner")
    return _live(svc, own) or first_admin(svc)


def machine_owner(svc, m: dict, _cache: Optional[dict] = None) -> str:
    return _live(svc, m.get("owner")) or project_owner(svc, str(m.get("project") or ""), _cache)


def group_owner(svc, group: str, _cache: Optional[dict] = None) -> str:
    """A secret group's owner: its project's, or "" for `shared` (admins only)."""
    if group == SHARED_GROUP:
        return ""
    return project_owner(svc, group, _cache)


def projects_of(svc, user: str) -> list:
    """The project ids a user owns (by the rules above)."""
    from .machines import _project_ids
    cache = _explicit_projects(svc)
    return [p for p in _project_ids(svc) if project_owner(svc, p, cache) == user]


def view(svc) -> dict:
    """Everything with an owner, for the Users page."""
    from .machines import _project_ids
    from foundry_automation import ROUTER_DOC
    cache = _explicit_projects(svc)
    first = first_admin(svc)
    live = _users(svc)                    # read once for the whole page
    pids = sorted({p for p in _project_ids(svc) if p and p != ROUTER_DOC} | set(cache))
    projects = [{"id": p, "owner": cache.get(p) or first, "explicit": bool(cache.get(p))}
                for p in pids]
    clients = [{"name": c.name, "owner": _live(svc, getattr(c, "owner", ""), live) or first,
                "explicit": bool(_live(svc, getattr(c, "owner", ""), live)),
                "scopes": list(c.scopes or []),
                "projects": list(getattr(c, "projects", None) or [])}
               for c in (svc.config_store.config.clients or [])]
    machines = []
    try:
        for m in svc.machines.list():
            own = _live(svc, m.get("owner"), live)
            machines.append({"name": m["name"], "kind": m.get("kind") or "", "project":
                             m.get("project") or "",
                             "owner": own or cache.get(str(m.get("project") or "")) or first,
                             "explicit": bool(own)})
    except Exception:                                            # noqa: BLE001 (no machines)
        pass
    groups = []
    try:
        names = set(svc.secret_store.groups())
    except Exception:                                            # noqa: BLE001 (no store)
        names = set()
    for g in sorted(names | {SHARED_GROUP}):
        groups.append({"group": g, "owner": "" if g == SHARED_GROUP else (cache.get(g) or first)})
    return {"first_admin": first, "projects": projects, "clients": clients,
            "machines": machines, "secret_groups": groups}


# ------------------------------------------------------------------------------ writes

def _check_user(svc, owner: str) -> str:
    owner = str(owner or "").strip().lower()
    if not owner:
        return ""                    # back to the default (the first admin)
    from . import users as U
    if not U.store_svc(svc).get(owner):
        raise OwnerError(f"no user {owner!r} (Access → Users)", "unknown_user")
    return owner


class _SlotMove(threading.local):
    on = False


# set while the slot pool itself clears a moved slot's owner (it has signed the slot out)
_SLOT_MOVE = _SlotMove()


def set_owner(svc, kind: str, name: str, owner: str, actor: str = "") -> dict:
    """Under the users' write lock, so a user cannot be deleted between the check that they
    exist and the write that names them."""
    from . import users as U
    if kind in ("project", "machine") and not _SLOT_MOVE.on:
        # v0.181.324: never beside a slot move (the move lock first, then the users' lock,
        # the order a move takes them in)
        from .slot_pool import _MOVE_LOCK
        with _MOVE_LOCK, U.store_svc(svc)._wlock:
            return _set_owner(svc, kind, name, owner, actor)
    with U.store_svc(svc)._wlock:
        return _set_owner(svc, kind, name, owner, actor)


def _set_owner(svc, kind: str, name: str, owner: str, actor: str = "") -> dict:
    if kind not in KINDS:
        raise OwnerError("kind is project, client or machine", "bad_kind")
    owner = _check_user(svc, owner)
    name = str(name or "")
    if kind in ("project", "machine") and not _SLOT_MOVE.on:
        # v0.181.324: a slot never comes under another user's Roblox account by an owner
        # change (only Assign to moves it, signing it out first)
        from . import slot_pool as SP
        try:
            why = SP.owner_change_refusal(svc, kind, name, owner)
        except Exception as e:                                   # noqa: BLE001
            raise OwnerError(f"the slots' Roblox sign-ins could not be checked ({e}): try "
                             "again in a moment", "unavailable", 503)
        if why:
            raise OwnerError(why, "signin", 409)
        if kind == "machine":
            SP.keep_free_slot_holder(svc, name)
    if kind == "project":
        from .machines import _project_ids
        _ensure(svc.db)
        known = set(_project_ids(svc)) | set(_explicit_projects(svc))
        if name not in known:
            raise OwnerError(f"no project {name!r}", "not_found", 404)
        was = project_owner(svc, name)
        from . import training_prep           # v0.181.331 (D43): who owned it, and when
        prev = svc.db.query("SELECT owner, set_ts, set_by FROM project_owners WHERE project=?",
                            (name,))
        try:
            training_prep.observe_all(svc)
        except Exception as e:                                   # noqa: BLE001
            raise OwnerError(f"the owners could not be noted for training exports ({e}): "
                             "nothing changed; try again", "unavailable", 503)
        if owner:
            svc.db.execute("INSERT OR REPLACE INTO project_owners (project, owner, set_ts, "
                           "set_by) VALUES (?,?,?,?)", (name, owner, time.time(), actor[:80]))
        else:
            svc.db.execute("DELETE FROM project_owners WHERE project=?", (name,))
        try:
            training_prep.observe(svc, "project", name,
                                  (_explicit_projects(svc).get(name) or ""))
        except Exception as e:                                   # noqa: BLE001
            # never an owner change the training exports did not note: put it back
            if prev:
                svc.db.execute("INSERT OR REPLACE INTO project_owners (project, owner, set_ts, "
                               "set_by) VALUES (?,?,?,?)", (name, prev[0]["owner"],
                                                            prev[0]["set_ts"], prev[0]["set_by"]))
            else:
                svc.db.execute("DELETE FROM project_owners WHERE project=?", (name,))
            clear_cache()
            raise OwnerError(f"the owner change could not be noted for training exports ({e}): "
                             "nothing changed; try again", "unavailable", 503)
    elif kind == "client":
        cur = next((c for c in svc.config_store.config.clients or [] if c.name == name), None)
        if cur is None:
            raise OwnerError(f"no client {name!r}", "not_found", 404)
        admin_key_owner_ok(svc, list(cur.scopes or []), owner)
        sm = svc.machines.get(name)
        if sm and sm.get("kind") == "slot" and not _SLOT_MOVE.on:
            # v0.181.324: a slot's key follows its project's owner (a user's slot key never
            # reads the shared secret group; an admin's never acts as a user's)
            from . import slot_pool as SP
            try:
                want = SP.key_owner_for(svc, sm)
            except SP.SlotPoolError as e:
                raise OwnerError(str(e), e.code, e.status)
            except Exception as e:                               # noqa: BLE001
                raise OwnerError(f"the slot's project owner could not be read ({e})",
                                 "unavailable", 503)
            if owner != want and (nonadmin_user(svc, owner) or nonadmin_user(svc, want)):
                raise OwnerError(f"{name} is a Studio slot's key: it belongs to "
                                 f"{want or 'nobody'} (its project's owner when that is a user "
                                 "who is not an admin)", "slot_key", 409)

        old = str(getattr(cur, "owner", "") or "")
        moved = bool(old) and old != owner and nonadmin_user(svc, old)
        # v0.181.371: whoever the key acted for before, it acts for someone else now
        changed = (_live(svc, old) or first_admin(svc)) != (_live(svc, owner) or first_admin(svc))
        from . import training_prep           # v0.181.331 (D43); the save notes the new one
        try:
            training_prep.observe_all(svc)
        except Exception as e:                                   # noqa: BLE001
            raise OwnerError(f"the owners could not be noted for training exports ({e}): "
                             "nothing changed; try again", "unavailable", 503)

        # v0.181.351: a slot key's lanes key (machines.py) follows it: the same owner, and an
        # owner change revokes it (whoever held it does not keep it; the slot's installer,
        # run again, asks for a new one)
        lanes = ""
        if sm and sm.get("kind") == "slot":
            from .machines import is_lanes_key, lanes_key_name
            lanes = lanes_key_name(name)

        def mutate(raw):
            for c in raw.get("clients") or []:
                if c.get("name") == name:
                    if owner:
                        c["owner"] = owner
                    else:
                        c.pop("owner", None)
                    if moved:
                        retire_key_value(c)
                elif lanes and c.get("name") == lanes and is_lanes_key(c):
                    if owner:
                        c["owner"] = owner
                    else:
                        c.pop("owner", None)
                    if old != owner:
                        retire_key_value(c)
                        c["enabled"] = False
        svc.config_store.save(mutate)
        if moved or changed:
            from .ui.setup_routes import end_key_access
            end_key_access(svc, name)
    else:
        if not svc.machines.get(name):
            raise OwnerError(f"no machine {name!r}", "not_found", 404)
        # v0.181.323: a new owner cancels a pending code (a code made for the old owner would
        # otherwise make keys under the new rules)
        svc.db.execute("UPDATE machines SET code_hash=CASE WHEN owner=? THEN code_hash ELSE NULL "
                       "END, owner=? WHERE name=?", (owner, owner, name))
    clear_cache()
    if kind == "project" and project_owner(svc, name) != was:
        _drop_shares(svc, lambda a: a.get("project") == name)   # v0.181.325: never inherited
    svc.db.log_event("info", "owners", f"{kind} {name}: owner {owner or '(the first admin)'}"
                     f" set by {actor or '?'}")
    return {"kind": kind, "name": name, "owner": owner or first_admin(svc),
            "explicit": bool(owner)}


def _drop_shares(svc, which) -> list:
    """Remove users' agent shares (v0.181.325, My account) that `which(row)` picks."""
    try:
        rows = [a.model_dump() for a in svc.config_store.config.agent_leases.assignments]
    except Exception:                                            # noqa: BLE001
        return []
    gone = [r for r in rows if r.get("share") and which(r)]
    if gone:
        def mutate(raw):
            al = raw.get("agent_leases") or {}
            al["assignments"] = [r for r in al.get("assignments") or []
                                 if not (r.get("share") and which(r))]
        svc.config_store.save(mutate)
    return gone


def owned_by(svc, user: str) -> list:
    """What was given to this user by name (not what falls to them as the first admin)."""
    out = [f"project {p}" for p, o in _explicit_projects(svc).items() if o == user]
    out += [f"key {c.name}" for c in svc.config_store.config.clients or []
            if str(getattr(c, "owner", "") or "") == user]
    try:
        out += [f"machine {m['name']}" for m in svc.machines.list() if m.get("owner") == user]
    except Exception:                                            # noqa: BLE001
        pass
    try:                                   # v0.181.320: rows of Access -> Agent assignments
        out += [f"agent assignment ({a.connection or a.group})" for a in
                svc.config_store.config.agent_leases.assignments if a.user == user]
    except Exception:                                            # noqa: BLE001
        pass
    return out


def forget(svc, user: str) -> list:
    """A user made for the first time inherits nothing: owner entries that still name a
    user of that name (a deleted user, a restored config version) are cleared first.
    Called under the users' write lock. Returns what was cleared."""
    _ensure(svc.db)
    from . import slot_access
    slot_access.user_gone(svc.db, user)              # v0.181.375
    gone = [f"project {r['project']}" for r in
            svc.db.query("SELECT project FROM project_owners WHERE owner=?", (user,))]
    if gone:
        svc.db.execute("DELETE FROM project_owners WHERE owner=?", (user,))
    keys = [c.name for c in svc.config_store.config.clients or []
            if str(getattr(c, "owner", "") or "") == user]
    if keys:
        def mutate(raw):
            for c in raw.get("clients") or []:
                if c.get("owner") == user:
                    c.pop("owner", None)
                    retire_key_value(c)    # v0.181.320: whoever held it does not keep it
        svc.config_store.save(mutate)
        gone += [f"key {k} (its value was replaced: rotate it to use it)" for k in keys]
    try:
        rows = [a for a in svc.config_store.config.agent_leases.assignments if a.user == user]
    except Exception:                                            # noqa: BLE001
        rows = []
    if rows:
        def mutate_rows(raw):
            al = raw.get("agent_leases") or {}
            al["assignments"] = [a for a in al.get("assignments") or [] if a.get("user") != user]
        svc.config_store.save(mutate_rows)
        gone += [f"agent assignment ({a.group})" for a in rows]
    shares = _drop_shares(svc, lambda a: a.get("by") == user)
    from . import training_prep               # v0.181.326 (D15): left out for good
    training_prep.forget_user(svc, user)
    gone += [f"agent share ({r.get('project')}, {r.get('group')})" for r in shares]
    try:
        ms = [m["name"] for m in svc.machines.list() if m.get("owner") == user]
    except Exception:                                            # noqa: BLE001
        ms = []
    if ms:
        svc.db.execute("UPDATE machines SET owner='' WHERE owner=?", (user,))
        gone += [f"machine {m}" for m in ms]
    try:                    # v0.181.324: a slot that held their Roblox session holds no one's
        rs = [m["name"] for m in svc.machines.list() if m.get("roblox_owner") == user]
    except Exception:                                            # noqa: BLE001
        rs = []
    if rs:
        svc.db.execute("UPDATE machines SET roblox_owner='(gone)' WHERE roblox_owner=?", (user,))
        gone += [f"slot {m}'s Roblox sign-in (signs out at its next move)" for m in rs]
    from . import owner_keys                  # v0.181.434
    owner_keys.user_gone(svc.db, user)
    clear_cache()
    if gone:
        svc.db.log_event("info", "owners", f"new user {user}: cleared the owner on "
                         f"{', '.join(gone[:10])} left from an earlier user of that name")
    return gone


# ------------------------------------------------------------------ limits (v0.181.317, 4.4)

# a project id no project can have (project ids are letters, digits, '-' and '_'): a session
# limited to it sees nothing, where an empty list would mean every project
NONE_PROJECT = "(none)"


def users_on(svc) -> bool:
    return bool(getattr(getattr(svc.config_store.config, "users_auth", None), "enabled", False))


def limit_to(have: list, mine: list) -> list:
    """The projects a session may use: its own list (empty = any) cut down to `mine`;
    never empty, so it never reads as "every project"."""
    out = [p for p in (have or []) if p in mine] if have else list(mine)
    return out or [NONE_PROJECT]


def user_projects(svc, user: str) -> list:
    """What a non-admin user's session may see: the projects given to them by name."""
    row = svc.db.query_one("SELECT enabled FROM users WHERE name=?", (user,))
    return limit_to([], projects_of(svc, user) if row and row["enabled"] else [])


def key_owner_user(svc, client_id: str) -> Optional[dict]:
    """While users are on: the user who owns this key when that user is not an enabled
    admin ({name, role, enabled}), else None (the key acts as before). A key nobody was
    given is the first admin's."""
    if not users_on(svc) or not client_id:
        return None
    c = next((c for c in svc.config_store.config.clients or [] if c.name == client_id), None)
    own = str(getattr(c, "owner", "") or "") if c is not None else ""
    if not own:
        return None
    from . import users as U
    U.store_svc(svc)
    row = svc.db.query_one("SELECT name, role, enabled FROM users WHERE name=?", (own,))
    if row is None:
        return None                   # names nobody: unset, the first admin's
    if row["role"] == "admin" and row["enabled"]:
        return None
    return dict(row)


_RCACHE: dict = {}
_RCACHE_TTL = 5.0
_RLOCK = threading.Lock()


_OCACHE: dict = {"ts": 0.0, "svc": None, "explicit": {}, "first": ""}
_GEN = [0]                    # counts the clears: a read that began before one is not kept


def clear_cache() -> None:
    """Every user write and owner change clears it (users.py, set_owner), so a change counts
    at once."""
    with _RLOCK:
        _RCACHE.clear()
        _OCACHE["ts"] = 0.0
        _GEN[0] += 1
    try:
        from .agent_guard import _CACHE as AGC
        AGC["closed"] = {}
        AGC["rules"] = (None, [])
    except Exception:                                            # noqa: BLE001
        pass
    try:
        from .my_usage import _MINE, _MINE_LOCK          # v0.181.326: never the old owner's
        with _MINE_LOCK:
            _MINE.clear()
    except Exception:                                            # noqa: BLE001
        pass


def owners_snapshot(svc) -> tuple:
    """(the projects given by name {project: owner}, the first admin), read at most every 5
    seconds (agent assignments read it on every routed call while users have rows)."""
    now = time.monotonic()
    with _RLOCK:
        if _OCACHE["svc"] == key_of(svc) and _OCACHE["ts"] and now - _OCACHE["ts"] < _RCACHE_TTL:
            return _OCACHE["explicit"], _OCACHE["first"]
        gen = _GEN[0]
    ex, first = _explicit_projects(svc), first_admin(svc)
    with _RLOCK:
        if gen == _GEN[0]:
            _OCACHE.update(ts=now, svc=key_of(svc), explicit=ex, first=first)
    return ex, first


def owner_of(svc, project: str) -> str:
    """A project's owner, from the snapshot above."""
    ex, first = owners_snapshot(svc)
    return ex.get(project or "") or first


def key_user(svc, client_id: str) -> str:
    """While users are on: the name of the enabled non-admin user who owns this key ("" for
    every other key), from the cached user rows."""
    if not client_id or not users_on(svc):
        return ""
    c = next((c for c in svc.config_store.config.clients or [] if c.name == client_id), None)
    own = str(getattr(c, "owner", "") or "") if c is not None else ""
    row = _user_row(svc, own) if own else None
    if not row or not row["enabled"] or row["role"] == "admin":
        return ""
    return own


def _user_row(svc, name: str):
    now = time.monotonic()
    key = (key_of(svc), name)
    with _RLOCK:
        hit = _RCACHE.get(key)
        if hit and now - hit[0] < _RCACHE_TTL:
            return hit[1]
        gen = _GEN[0]
    from . import users as U
    U.store_svc(svc)
    row = svc.db.query_one("SELECT name, role, enabled FROM users WHERE name=?", (name,))
    row = dict(row) if row else None
    with _RLOCK:
        if len(_RCACHE) > 1000:
            _RCACHE.clear()
        if gen == _GEN[0]:
            _RCACHE[key] = (now, row)
    return row


# ------------------------------------------------- whose row (the admin's views, v0.181.371)

def filter_names(svc) -> list:
    """The users the admin's views can be filtered by; [] with fewer than two users (then
    every row is the one user's, and the pages show no owner at all)."""
    names = sorted(_users(svc))
    return names if len(names) > 1 else []


def row_sql(svc, *, owner: bool = False, project: bool = False, client: bool = False,
            unknown: bool = False) -> tuple:
    """(SQL expression, its args): the user a stored row belongs to, for the admin's owner mark
    and filter (plan 10.4, D14). `owner`, `project`, `client`: which of the columns owner,
    project_id and client_id the table has. The order is the one the rows are written with
    (request_context.project_owner): the owner stored on the row, a user's own key, the
    project's owner, an admin's key, the first admin. `unknown`: an owner of NULL means the row
    is from before the owner was kept, so it is nobody's ("")."""
    from . import users as U
    U.store_svc(svc)
    rows = svc.db.query("SELECT name, role FROM users")
    live = {r["name"] for r in rows}
    admins = {r["name"] for r in rows if r["role"] == "admin"}
    parts, args = [], []

    def when(col, by_user):
        for u in sorted(by_user):
            ids = sorted(by_user[u])
            parts.append(f"WHEN {col} IN ({','.join('?' * len(ids))}) THEN ?")
            args.extend([*ids, u])
    if owner and unknown:
        parts.append("WHEN owner IS NULL THEN ''")
    if owner and live:
        parts.append(f"WHEN owner IN ({','.join('?' * len(live))}) THEN owner")
        args.extend(sorted(live))
    keys: dict = {}
    if client:
        for c in svc.config_store.config.clients or []:
            own = str(getattr(c, "owner", "") or "")
            if own in live:
                keys.setdefault(own, []).append(c.name)
    when("client_id", {u: v for u, v in keys.items() if u not in admins})
    if project:
        by: dict = {}
        for pid, own in _explicit_projects(svc).items():
            by.setdefault(own, []).append(pid)
        when("project_id", by)
    when("client_id", {u: v for u, v in keys.items() if u in admins})
    first = first_admin(svc)
    if not parts:
        return "?", [first]
    return f"CASE {' '.join(parts)} ELSE ? END", [*args, first]


def row_owner_fn(svc):
    """The same rule for rows already read (captured calls): f(row) -> the user."""
    from . import users as U
    U.store_svc(svc)
    rows = svc.db.query("SELECT name, role FROM users")
    live = {r["name"] for r in rows}
    admins = {r["name"] for r in rows if r["role"] == "admin"}
    keys = {c.name: str(getattr(c, "owner", "") or "")
            for c in svc.config_store.config.clients or []}
    projects, first = _explicit_projects(svc), first_admin(svc)

    def whose(r: dict) -> str:
        own = str(r.get("owner") or "")
        if own in live:
            return own
        key = keys.get(str(r.get("client_id") or ""), "")
        if key in live and key not in admins:
            return key
        return projects.get(str(r.get("project_id") or "")) or (key if key in live else first)
    return whose


def nonadmin_user(svc, name: str) -> bool:
    """A user who exists and is not an enabled admin."""
    row = _user_row(svc, name) if name else None
    return bool(row) and not (row["role"] == "admin" and row["enabled"])


def retire_key_value(raw_client: dict) -> None:
    """v0.181.319: the key moves away from a user who is not an admin: that user still holds
    its value, so the value is replaced by one nobody was shown (rotate it on Clients & Keys
    to use the key again)."""
    from .client_keys import generate_key, hash_key
    raw_client.pop("key", None)
    raw_client["key_hash"] = hash_key(generate_key())
    raw_client["key_hint"] = "(rotate it to use it)"


def key_refused(svc, client_id: str, on: Optional[bool] = None) -> str:
    """v0.181.319: why a key may not be used at all ("" = it may). A key owned by a disabled
    user is refused; while users are off, so is a key owned by a user who is not an admin
    (nothing could hold it to that user's projects). A key with no owner, or an owner that
    names nobody, is the first admin's and is never refused here. The user's row is kept
    for 5 seconds (every user write clears it)."""
    c = next((c for c in svc.config_store.config.clients or [] if c.name == client_id), None)
    own = str(getattr(c, "owner", "") or "") if c is not None else ""
    if not own:
        return ""
    row = _user_row(svc, own)
    if row is None:
        return ""
    if not row["enabled"]:
        return "this key's user is turned off"
    if not (users_on(svc) if on is None else on) and row["role"] != "admin":
        return "this key belongs to a user: a user's keys work only while users are on"
    return ""


def key_projects(svc, client_id: str, have: list) -> Optional[list]:
    """None = no owner limit. Else the projects a key owned by a non-admin user (or by a
    disabled user) may act in: its own list cut down to its owner's projects."""
    u = key_owner_user(svc, client_id)
    if u is None:
        return None
    mine = projects_of(svc, u["name"]) if u["enabled"] else []
    return limit_to(have, mine)


def admin_key_owner_ok(svc, scopes: list, owner: str) -> None:
    """An admin-scoped key is never given to a user who is not an admin (plan 10.3), and
    neither is an Owner key (v0.181.399)."""
    kind = next((x for x in ("admin", "owner") if x in (scopes or [])), "")
    if not owner or not kind:
        return
    row = svc.db.query_one("SELECT role FROM users WHERE name=?", (owner,))
    if row and row["role"] != "admin":
        raise OwnerError(f"{owner} is not an admin: a key with the {kind} scope cannot be theirs "
                         f"(take that scope off first)", "admin_key", 400)


def owner_ok_for_user(svc, owner: str) -> str:
    """For other modules: check an owner name ("" = the default) and return it."""
    return _check_user(svc, owner)


# ------------------------------------------------------------------------------ routes

router = APIRouter()


def _err(e: OwnerError) -> JSONResponse:
    return JSONResponse({"error": {"message": str(e), "code": e.code}}, status_code=e.status)


def _actor(request: Request) -> dict:
    from .client_auth import current
    c = current()
    if c.get("client_id") not in (None, "anonymous") and "admin" not in (c.get("scopes") or []):
        raise OwnerError("owners are set by an admin", "admin_required", 403)
    return c


@router.get("/admin/api/owners")
async def owners_view(request: Request):
    try:
        _actor(request)
    except OwnerError as e:
        return _err(e)
    from starlette.concurrency import run_in_threadpool
    return await run_in_threadpool(view, request.app.state.services)


def _may_take(svc, kind: str, name: str, owner: str) -> None:
    """v0.181.426: a user's key or project that becomes an admin's or nobody's reaches what the
    admins have from its next call: only an admin who signed in does that."""
    from .user_access import needs_admin, out_of_a_user
    if kind == "client":
        c = next((c for c in svc.config_store.config.clients or [] if c.name == name), None)
        was = str(getattr(c, "owner", "") or "")
    elif kind == "project":
        was = owner_of(svc, name)
    else:
        return
    if out_of_a_user(svc, was, owner.strip().lower()):
        no = needs_admin(svc, f"taking {name} from {was}")
        if no:
            raise OwnerError(no[0], no[1], 403)


@router.post("/admin/api/owners")
async def owners_set(request: Request):
    """{kind, name, owner}: say which user owns a key, machine or project (owner "" = nobody)."""
    from starlette.concurrency import run_in_threadpool
    try:
        actor = _actor(request)
        try:
            b = await request.json()
        except ValueError:
            raise OwnerError("body must be JSON") from None
        if not isinstance(b, dict):
            raise OwnerError("body must be a JSON object")
        extra = sorted(set(b) - {"kind", "name", "owner"})
        if extra:
            raise OwnerError(f"unknown field(s): {', '.join(extra)}", "unknown_field")
        await run_in_threadpool(_may_take, request.app.state.services, str(b.get("kind") or ""),
                                str(b.get("name") or ""), str(b.get("owner") or ""))
        out = await run_in_threadpool(set_owner, request.app.state.services, str(b.get("kind") or ""),
                                      str(b.get("name") or ""), str(b.get("owner") or ""),
                                      str(actor.get("client_id") or ""))
    except OwnerError as e:
        return _err(e)
    return out
