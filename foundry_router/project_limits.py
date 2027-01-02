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


def held_coordinator(cur: Optional[dict] = None) -> bool:
    """A key made by hand with both scopes, admin and orchestration, and a list of projects: it may run
    a coordinator, and on the work and training routes it keeps to its list. (A coordinator's key
    from the enrolment has no admin scope.)"""
    cur = _cur(cur)
    return client_auth.limited_admin(cur) and "orchestration" in cur["scopes"]


def refuse_users_key(svc, what: str) -> Optional[JSONResponse]:
    """A 403 for a key given to a user who is not an admin, on a route that acts on the
    whole router; None otherwise."""
    if owner_limited(svc):
        return forbidden(f"{what} is not for a user's key: it acts on the whole router",
                         "router_wide")
    return None


def own_request(db, request_id: str, only: list) -> bool:
    """Is everything recorded for this request id of these projects? (A client may send the id, so one
    row of them is not enough.)"""
    rows = db.query("SELECT project_id AS p FROM request_log WHERE request_id=? UNION "
                    "SELECT project_id FROM usage_events WHERE request_id=?", (request_id, request_id))
    return bool(rows) and all(r["p"] in only for r in rows)


def own_requests_sql(only: list, column: str) -> tuple[str, list]:
    """The same as a condition on a table's request id `column`."""
    marks = ",".join("?" * len(only))
    return (f"({column} IN (SELECT request_id FROM request_log WHERE project_id IN ({marks})) AND {column} NOT IN "
            f"(SELECT request_id FROM request_log WHERE request_id IS NOT NULL AND COALESCE(project_id,'') "
            f"NOT IN ({marks})))", [*only, *only])


def asked_projects(project: str) -> tuple[list, Optional[JSONResponse]]:
    """For an admin address that shows every project, or the one that is asked for: ([the projects it
    shows, [] = all], why not). A key limited to projects gets its own."""
    held = client_auth.held_to()
    if not project or not held:
        return ([project] if project else held), None
    if project not in held:
        return [], forbidden(f"this key is limited to projects, and {project[:80]} is not one of them: it needs an "
                             "admin's sign-in, or an admin key that is not limited to projects", "limited_to_projects")
    return [project], None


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
