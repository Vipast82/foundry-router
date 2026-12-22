"""My machines (v0.181.323, Roblox game factory plan phase 4, item 4.8, plan 9.2 item 5 and
9.3, D28).

A signed-in user's own workstations, on My account: the user makes an enrollment code for one
of their own projects and runs the installer on their own PC. The workstation belongs to that
user, and the keys its enrollment makes belong to that user and are limited to their projects
(owners.key_projects; the orchestration and telemetry routes keep to them, v0.181.322). Only
while users are on; every route checks its own credential (account._me: the /ui session of a
user who signed in with a password, and on every write its CSRF header and a same-origin
request).

- GET /auth/me/machines: the user's own machines (their own owner is the user; a machine that
  only follows a project of theirs stays an admin's, with its slot).
- POST /auth/me/machines {name, project, os?, ip?, note?}: a workstation for one of the user's
  projects and its one-time code. Its name is <user>-<name>. The name of the user's own enrolled workstation with another
  of their projects adds that project (its keys are extended; the first keeps working). A name
  someone else's machine or key already has is refused. No Studio slot beside it (slots are
  given by an admin, 4.9).
- POST /auth/me/machines/{name}/code {rotate?}: a fresh code for one of the user's workstations
  (its project must still be theirs).
- POST /auth/me/machines/{name}/revoke: its keys are turned off, a pending code cancelled, its
  control-center sessions ended and its active-workstation claims dropped.
- POST /auth/me/machines/{name}/remove: a revoked workstation and its keys are deleted.

One user per machine (D28): the installer tells the enrollment whose client the PC already runs,
and the router refuses another user's code before it is spent (machines._d28_refusal); the
installer checks again (foundry_client.workstation.check_owner).
"""

from __future__ import annotations

import contextlib
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from . import client_auth
from . import users as U
from .account import AccountError, _body, _guard, _me, _svc

router = APIRouter()
MAX_MACHINES = 10                       # a user's own workstations


@contextlib.contextmanager
def _as_user(request: Request, user: str):
    """machines.py records who acted from the client context: here, the user."""
    tok = client_auth._client.set({"client_id": f"user:{user}", "scopes": [],
                                   "client_addr": U.peer(request.scope)[:80]})
    try:
        yield
    finally:
        client_auth._client.reset(tok)


def _mine(svc, user: str) -> list:
    """The user's own workstations: their own owner is the user (never one that only follows a
    project of theirs: that one, and its slot, stay an admin's)."""
    from .owners import live_owner
    return [m for m in svc.machines.list()
            if m.get("kind") == "workstation" and live_owner(svc, str(m.get("owner") or "")) == user]


def _own_projects(svc, user: str) -> list:
    from .owners import projects_of
    return projects_of(svc, user)


def _own_machine(svc, user: str, name: str) -> dict:
    m = svc.machines.get(name)
    if not m or m.get("kind") != "workstation" or m not in _mine(svc, user):
        raise AccountError(f"no workstation {name!r} of yours", "not_found", 404)
    return m


def _view(svc, m: dict) -> dict:
    from .machines import Machines
    return {"name": m["name"], "project": m.get("project") or "",
            "projects": Machines.projects_of(m), "host": m.get("host") or "",
            "enrolled": bool(m.get("enrolled_ts")), "enrolled_ts": m.get("enrolled_ts"),
            "code_pending": bool(m.get("code_hash")), "os": m.get("os_name") or "",
            "note": m.get("note") or ""}


@router.get("/auth/me/machines")
@_guard
async def my_machines(request: Request):
    s = _me(request)
    svc = _svc(request)

    def read():
        return {"machines": [_view(svc, m) for m in _mine(svc, s["user"])],
                "projects": _own_projects(svc, s["user"]), "max_machines": MAX_MACHINES}
    return JSONResponse(await run_in_threadpool(read), headers={"Cache-Control": "no-store"})


@router.post("/auth/me/machines")
@_guard
async def add_my_machine(request: Request):
    s = _me(request, write=True)
    svc = _svc(request)
    b = await _body(request)
    user = s["user"]
    name = str(b.get("name") or "").strip()
    # a user's machine is named <user>-<name>, so it never takes a name an admin's machine,
    # slot or key may want, nor another user's (their machines start with their own name)
    if not name.startswith(user + "-"):
        name = f"{user}-{name}"
    project = str(b.get("project") or "").strip()
    from .machines import MachineError, _add_workstation, _os_and_user, ws_key_names
    try:
        os_name, ssh_user = _os_and_user({k: b.get(k) for k in ("os", "ssh_user", "user")})
    except MachineError as e:
        raise AccountError(str(e), e.code, e.status) from None

    def add():
        from .owners import clear_cache
        with U.store_svc(svc)._wlock:
            if project not in _own_projects(svc, user):
                raise AccountError(f"{project or '(none)'} is not one of your projects",
                                   "forbidden", 403)
            known = svc.machines.get(name)
            mine = _mine(svc, user)
            if known is not None and known not in mine:
                raise AccountError(f"{name!r} is already someone else's machine: pick another "
                                   "name", "name_taken", 409)
            if known is None and len(mine) >= MAX_MACHINES:
                raise AccountError(f"you have {len(mine)} workstations: revoke and remove one "
                                   "first (or ask an admin)", "too_many", 429)
            cfg = svc.config_store.config
            for n in ws_key_names(name):
                c = next((x for x in cfg.clients if x.name == n), None)
                if c is not None and str(getattr(c, "owner", "") or "") != user:
                    raise AccountError(f"a key named {n!r} already exists: pick another name",
                                       "name_taken", 409)
            body = {"name": name, "project": project, "ip": str(b.get("ip") or ""),
                    "note": str(b.get("note") or "")[:200], "studio": False}
            try:
                with _as_user(request, user):
                    res = _add_workstation(request, svc, cfg, body, os_name, ssh_user)
            except MachineError as e:
                raise AccountError(str(e), e.code, e.status) from None
            if isinstance(res, JSONResponse) and res.status_code == 200:
                # the machine and the code _add_workstation just made are the user's (set
                # together: a later owner change cancels the code)
                svc.db.execute("UPDATE machines SET owner=?, code_owner=? WHERE name=?",
                               (user, user, name))
                svc.db.log_event("info", "owners", f"machine {name}: owner {user} set by "
                                                   f"user:{user} (My machines)")
            clear_cache()
            return res
    return await run_in_threadpool(add)


@router.post("/auth/me/machines/{name}/code")
@_guard
async def my_machine_code(request: Request, name: str):
    s = _me(request, write=True)
    svc = _svc(request)
    b = await _body(request) if int(request.headers.get("content-length") or 0) else {}
    user = s["user"]

    def mint():
        from .machines import ws_key_names
        with U.store_svc(svc)._wlock:
            m = _own_machine(svc, user, name)
            if m.get("project") not in _own_projects(svc, user):
                raise AccountError(f"{m.get('project')} is no longer your project: ask an admin, "
                                   "or revoke and remove this workstation", "forbidden", 403)
            for n in ws_key_names(name):
                c = next((x for x in svc.config_store.config.clients if x.name == n), None)
                if c is not None and str(getattr(c, "owner", "") or "") != user:
                    raise AccountError(f"a key named {n!r} is not yours (an admin's workstation "
                                       "keys): ask an admin to remove them first", "name_taken",
                                       409)
            if b.get("rotate") is True or m.get("enroll_mode") != "add":
                svc.machines.set_meta(name, enroll_mode="rotate")
            code, exp = svc.machines.mint(name, svc.config_store.config.machines.code_minutes,
                                          by=user)
            with _as_user(request, user):
                svc.machines.event(name, "code_made", U.peer(request.scope), f"by {user}")
            return m, code, exp
    m, code, exp = await run_in_threadpool(mint)
    from .machines import _install_commands
    return JSONResponse({"code": code, "code_expires": exp,
                         "install": _install_commands(request, m, code)},
                        headers={"Cache-Control": "no-store"})


@router.post("/auth/me/machines/{name}/revoke")
@_guard
async def revoke_my_machine(request: Request, name: str):
    s = _me(request, write=True)
    svc = _svc(request)
    user = s["user"]

    def revoke():
        from .machines import revoke_access, ws_key_names
        with U.store_svc(svc)._wlock:
            _own_machine(svc, user, name)
            # an enrollment already past its redeem sees revoked_ts and makes no keys
            svc.db.execute("UPDATE machines SET code_hash=NULL, revoked_ts=? WHERE name=?",
                           (time.time(), name))
            names = {c.name for c in svc.config_store.config.clients or []
                     if c.name in set(ws_key_names(name))
                     and str(getattr(c, "owner", "") or "") == user}

            def mutate(raw):
                for c in raw.get("clients") or []:
                    if c.get("name") in names and c.get("owner") == user:
                        c["enabled"] = False
            svc.config_store.save(mutate)
            revoke_access(svc, name, names)       # sessions, holds, its ssh key on the slots
            with _as_user(request, user):
                svc.machines.event(name, "revoked", U.peer(request.scope), f"by {user}")
    await run_in_threadpool(revoke)
    return {"ok": True}


@router.post("/auth/me/machines/{name}/remove")
@_guard
async def remove_my_machine(request: Request, name: str):
    """A revoked workstation (none of its keys on) goes, with its keys."""
    s = _me(request, write=True)
    svc = _svc(request)
    user = s["user"]

    def remove():
        from .machines import revoke_access, ws_key_names
        with U.store_svc(svc)._wlock:
            _own_machine(svc, user, name)
            names = set(ws_key_names(name))
            cfg = svc.config_store.config
            if any(c.name in names and c.enabled for c in cfg.clients or []):
                raise AccountError("revoke it first: its keys still work", "revoke_first", 409)
            svc.config_store.save(lambda raw: raw.__setitem__("clients", [
                c for c in raw.get("clients") or []
                if not (c.get("name") in names and c.get("owner") == user)]))
            revoke_access(svc, name, {n for n in names
                                      if not any(c.name == n for c in cfg.clients or [])
                                      or any(c.name == n and c.owner == user
                                             for c in cfg.clients or [])})
            svc.machines.remove(name)
            svc.machines.remove_workstation(name)
            with _as_user(request, user):
                svc.machines.event(name, "removed", U.peer(request.scope), f"by {user}")
    await run_in_threadpool(remove)
    return {"ok": True}
