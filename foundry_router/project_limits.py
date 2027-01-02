"""v0.181.322: the projects the calling key may act on, for every orchestration and telemetry
route (Roblox game factory plan 4.8, plan 10.3 and 10.4).

Two kinds of limit:

- a key's own project list (ClientConfig.projects, the admin's coordinator and workstation
  keys): the routes that act on a project keep to it, as before;
- the owner's limit (owners.key_projects): a key given to a user who is not an admin acts
  only within that user's projects (its own list cut down to them, never empty). Such a key
  is also refused on routes that act on the whole router (training, the persona routes,
  quota state, the Foundry Client relay, the SSH trust every slot shares).

While users are off, or for a key nobody was given, the owner's limit is None and nothing
changes. A failed owner read answers 503 (fail closed: the caller sends again).
"""
from __future__ import annotations

from typing import Optional

from fastapi.responses import JSONResponse

from . import client_auth


def _cur(cur: Optional[dict]) -> dict:
    return cur if cur is not None else client_auth.current()


def _unreadable():
    # 503, not "no project": a batch refused here is sent again, where one taken with
    # every observation skipped would be stored as done and its telemetry lost
    from fastapi import HTTPException
    return HTTPException(503, "the key owners could not be read: try again")


def owner_limited(svc, cur: Optional[dict] = None) -> bool:
    """Is the key given to a user who is not an admin (or to a disabled user)?"""
    cur = _cur(cur)
    cid = str(cur.get("client_id") or "")
    if not cid or cid == "anonymous" or svc is None:
        return False
    try:
        from .owners import key_owner_user
        return key_owner_user(svc, cid) is not None
    except Exception:                                            # noqa: BLE001
        raise _unreadable() from None      # fail closed; the caller sends again


def limit(svc, cur: Optional[dict] = None) -> Optional[list]:
    """The projects the key may act on; None = every project."""
    cur = _cur(cur)
    have = [str(p) for p in (cur.get("projects") or [])]
    cid = str(cur.get("client_id") or "")
    if cid and cid != "anonymous" and svc is not None:
        try:
            from .owners import key_projects
            lim = key_projects(svc, cid, have)
        except Exception:                                        # noqa: BLE001
            raise _unreadable() from None  # fail closed; the caller sends again
        if lim is not None:
            return list(lim)
    return have or None


def allowed(svc, project: str, cur: Optional[dict] = None) -> bool:
    lim = limit(svc, cur)
    return lim is None or (bool(project) and str(project) in lim)


def as_client(svc, cur: Optional[dict] = None) -> dict:
    """The caller's client record with `projects` cut to its limit (an empty list only
    when the key may act on every project) and `owner_limited` set: what the control
    center's ingest, heartbeat and claim read."""
    cur = dict(_cur(cur))
    lim = limit(svc, cur)
    cur["projects"] = list(lim) if lim is not None else []
    cur["owner_limited"] = owner_limited(svc, cur)
    return cur


def forbidden(message: str, code: str = "project_forbidden") -> JSONResponse:
    return JSONResponse({"error": message, "code": code}, status_code=403)


def held_admin(cur: Optional[dict] = None) -> bool:
    """An admin key (scope admin alone) limited to projects (v0.181.429): on the work and training
    routes it keeps to its list."""
    cur = _cur(cur)
    return client_auth.limited_admin(cur) and "orchestration" not in cur["scopes"]


def refuse_users_key(svc, what: str) -> Optional[JSONResponse]:
    """A 403 for a key given to a user who is not an admin, on a route that acts on the
    whole router; None otherwise."""
    if owner_limited(svc):
        return forbidden(f"{what} is not for a user's key: it acts on the whole router",
                         "router_wide")
    return None


def project_of_session(db, session_id: str) -> Optional[str]:
    """The project a work session is bound to (None: no such session)."""
    if not session_id:
        return None
    r = db.query_one("SELECT project_id FROM work_sessions WHERE session_id=?", (session_id,))
    return None if r is None else str(r.get("project_id") or "")


def project_of_run(db, run_id: str) -> Optional[str]:
    if not run_id:
        return None
    r = db.query_one("SELECT project_id FROM work_sessions WHERE run_id=? LIMIT 1", (run_id,))
    return None if r is None else str(r.get("project_id") or "")
