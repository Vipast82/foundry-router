"""My slots and my agents (v0.181.325, Roblox game factory plan phase 4, item 4.10, plan 8.2 and
8.3, D29).

Inside what an admin gave them, a user moves their own slots between their own projects and
splits their agents per project, on My account. Giving a user slots or agents stays admin-only
(Access → Machines, Access → Agent assignments). Only while users are on; every route checks
its own credential (account._me: the /ui session of a user who signed in with a password, and
on every write its CSRF header and a same-origin request).

- GET /auth/me/slots: the slots that serve one of the user's projects (state, sign-in), the
  user's projects, the user's agent rows and the project rows (shares) of their projects.
- POST /auth/me/slots/{name}/assign {project}: moves a slot of one of the user's projects to
  another of the user's projects (the slot pool's Assign to: the old project's coordinator
  releases it, the new one reseeds it). Never to another user's project, never while the slot
  still needs a Roblox sign-in, never forced.
- POST /auth/me/slots/{name}/studio-password (v0.181.348, plan D61): a Windows slot's Studio
  account and its current password, for the slot's new owner only (the user its pending or last
  sign-in names, for that sign-in's password), with the session's CSRF header; each showing is
  an event naming the user (never the value).
- POST /auth/me/slots {name, project, ip, note?} (v0.181.375, plan D73; only while an admin has
  users' own slot keys on): a Linux slot host of the user's own, for one of their projects, and
  its one-time code. It is theirs from the start: named <user>-<name>, never moved to another
  user. POST .../{name}/code makes a fresh code, POST .../{name}/remove takes it away; both for
  a host of the user's own only.
- POST /auth/me/agents {project, group, count | null}: the user's share of one of their agent
  rows for one of their projects (count at most the user's own count in that group; null
  removes the share, so the project draws from the user's row again). A share never raises the
  user's total (a lease needs room in both rows, v0.181.320).
"""

from __future__ import annotations

import ipaddress

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from . import users as U
from .account import AccountError, _body, _guard, _me, _svc

router = APIRouter()
MOVES_PER_MINUTE = 6         # v0.181.339: slot moves and share saves, per user
MAX_OWN_SLOTS = 4            # slot hosts of a user's own (v0.181.375)
PASSWORDS_PER_MINUTE = 6     # v0.181.348: Studio password showings, per user
SHARES_PER_MINUTE = 20


def _slow_down(what: str) -> JSONResponse:
    return JSONResponse({"error": {"message": f"too many {what} in a minute: wait a moment, "
                                   "then try again", "code": "rate_limited"}},
                        status_code=429, headers={"Cache-Control": "no-store", "Retry-After": "60"})


def _own_projects(svc, user: str) -> list:
    """The known projects given to the user by name (never one that is the first admin's only
    because nobody was given it, nor the router's own document)."""
    from . import owners as O
    from .machines import _project_ids
    from foundry_automation import ROUTER_DOC
    ex = O._explicit_projects(svc)
    return [p for p in _project_ids(svc) if p != ROUTER_DOC and ex.get(p) == user]


def _owned(svc, user: str, project: str) -> bool:
    """`project` is the user's now (given to them by name; read fresh)."""
    return bool(project) and project in _own_projects(svc, user)


def _deployed(svc) -> set:
    from .slot_pool import _projects
    return set(_projects(svc))


def _slots(svc, user: str) -> list:
    own = set(_own_projects(svc, user))
    return [m for m in svc.machines.list()
            if m.get("kind") == "slot" and m.get("slot") and str(m.get("project") or "") in own]


def _slot_view(svc, m: dict, own: list) -> dict:
    from . import slot_access as SA
    from . import slot_pool as SP
    st = SP.state_of(svc, m)
    r = st.get("ready") or {}
    to = (st.get("last_move") or {}).get("to_project") if st["state"] == "releasing" else ""
    return {"name": m["name"], "slot": m["slot"], "project": m.get("project") or "",
            "state": st["state"], "ready": str(r.get("state") or ""),
            "signin": st.get("signin"), "tracks": st.get("tracks") or [],
            "moving_to": to if not to or to in own else "another project",
            # v0.181.348 (D61): a Windows slot's Studio account (its password on request)
            "windows": str(m.get("os") or "") == "windows",
            # v0.181.375 (D73): is this user's workstation let in, and is the host their own
            "access": {k: v for k, v in SA.view(svc, m).items() if k in ("supported", "needs_code", "keys")},
            "own": bool(SA.own_user(svc, m["name"])), "enrolled": bool(m.get("enrolled_ts")),
            "code_pending": bool(m.get("code_hash"))}


def _studio_mine(svc, user: str, m: dict) -> bool:
    """The user is the slot's new owner: its sign-in names them and the stored password is
    this sign-in's (a later owner's reset makes an older one unreadable here)."""
    meta = svc.secret_store.studio_password_meta(m["name"]) or {}
    sid = str(m.get("signin_id") or "")
    return bool(meta.get("set")) and bool(sid) and str(m.get("roblox_owner") or "") == user \
        and str(meta.get("signin_id") or "") == sid and str(meta.get("owner") or "") == user


def _agents(svc, user: str) -> dict:
    own = set(_own_projects(svc, user))
    rows = svc.config_store.config.agent_leases.assignments
    return {"rows": [{"group": a.group, "count": a.count} for a in rows if a.user == user],
            "shares": [{"project": a.project, "group": a.group, "count": a.count,
                        "admin": not a.share}
                       for a in rows if a.project and a.project in own]}


@router.get("/auth/me/slots")
@_guard
async def my_slots(request: Request):
    s = _me(request)
    svc = _svc(request)

    def read():
        from . import slot_access as SA
        own = _own_projects(svc, s["user"])
        dep = _deployed(svc)
        return {"own_keys": SA.on(svc), "slots": [_slot_view(svc, m, own) for m in _slots(svc, s["user"])],
                "projects": own, "move_to": [p for p in own if p in dep],
                "agents": _agents(svc, s["user"])}
    return JSONResponse(await run_in_threadpool(read), headers={"Cache-Control": "no-store"})


_PLAIN = {"busy": "the slot is being moved or changed: wait, then try again",
          "unavailable": "the router could not check the move now: try again in a moment",
          "old_coordinator": "the project's coordinator is too old to let a slot go: ask an admin",
          "not_found": "no such slot or project", "not_yours": "that project is no longer yours",
          "signin": "the slot needs a Roblox sign-in first", "invalid": "the move was refused",
          # v0.181.354: a Windows slot never serves a project whose studio_sync is manual
          "studio_sync": "that project's studio_sync is manual, which a Windows slot cannot "
                         "run: ask an admin to set it to rojo or mcp_push"}


def _plain(e) -> str:
    return _PLAIN.get(getattr(e, "code", ""), "the move was refused")


def _own_host(svc, user: str, name: str) -> dict:
    from . import slot_access as SA
    m = svc.machines.get(name)
    if not m or m.get("kind") != "slot" or SA.own_user(svc, name) != user:
        raise AccountError(f"no slot host {name!r} of your own", "not_found", 404)
    return m


@router.post("/auth/me/slots")
@_guard
async def add_my_slot(request: Request):
    s = _me(request, write=True)
    svc = _svc(request)
    b = await _body(request)
    user = s["user"]
    name = str(b.get("name") or "").strip()
    mine_as = user.replace(".", "-")                    # a machine's name has no dot
    name = name if name.startswith(mine_as + "-") else f"{mine_as}-{name}"
    project, ip = str(b.get("project") or "").strip(), str(b.get("ip") or "").strip()

    try:
        ip = str(ipaddress.ip_address(ip))
    except ValueError:
        raise AccountError("ip: the slot host's own address, like 192.168.0.52", "invalid", 400) from None

    def add():
        from . import slot_access as SA
        from .automation_store import StoreError
        from .machines import MachineError, add_slot
        from .my_machines import _as_user
        with U.store_svc(svc)._wlock:
            if not SA.on(svc):
                raise AccountError("a slot host of your own needs users' own slot keys: ask an admin to turn "
                                   "them on (Access → Machines)", "off", 409)
            if not _owned(svc, user, project) or project not in _deployed(svc):
                raise AccountError(f"{project or 'that'} is not one of your projects with settings",
                                   "not_yours", 403)
            slots = [m for m in svc.machines.list() if m.get("kind") == "slot"]
            mine = {m["name"] for m in slots if SA.own_user(svc, m["name"]) == user}
            if svc.machines.get(name) and name not in mine:
                raise AccountError(f"{name!r} is already someone else's machine: pick another name",
                                   "name_taken", 409)
            if name not in mine and len(mine) >= MAX_OWN_SLOTS:
                raise AccountError(f"you have {len(mine)} slot hosts: remove one first", "too_many", 429)
            if any(str(m.get("host") or "").split("@")[-1].lower() == ip.lower() and m["name"] not in mine
                   and str(m.get("owner") or "") != user for m in svc.machines.list()):
                raise AccountError("that address is already another machine's", "address_taken", 409)
            try:
                with _as_user(request, user):
                    res = add_slot(request, svc, svc.config_store.config, {
                        "project": project, "slot": name, "ip": ip, "note": str(b.get("note") or "")[:200]},
                        "linux", "", by=user)
            except (MachineError, StoreError) as e:
                raise AccountError(str(e), getattr(e, "code", "invalid"), getattr(e, "status", 409)) from None
            SA.set_own(svc, name, user)
            svc.db.execute("UPDATE machines SET owner=?, roblox_owner=? WHERE name=?", (user, user, name))
            return res
    return await run_in_threadpool(add)


@router.post("/auth/me/slots/{name}/code")
@_guard
async def my_slot_code(request: Request, name: str):
    s = _me(request, write=True)
    svc = _svc(request)

    def mint():
        from .machines import _install_commands
        with U.store_svc(svc)._wlock:
            m = _own_host(svc, s["user"], name)
            code, exp = svc.machines.mint(name, svc.config_store.config.machines.code_minutes, by=s["user"])
            svc.machines.event(name, "code_made", U.peer(request.scope), f"by {s['user']}")
            return {"code": code, "code_expires": exp, "install": _install_commands(request, m, code)}
    return JSONResponse(await run_in_threadpool(mint), headers={"Cache-Control": "no-store"})


@router.post("/auth/me/slots/{name}/remove")
@_guard
async def remove_my_slot(request: Request, name: str):
    s = _me(request, write=True)
    svc = _svc(request)

    def remove():
        from .automation_store import StoreError
        from .lane_keys import LaneKeyError
        from .machines import MachineError, delete
        from .my_machines import _as_user
        with U.store_svc(svc)._wlock, _as_user(request, s["user"]):
            try:
                delete(svc, _own_host(svc, s["user"], name))
            except (MachineError, StoreError, LaneKeyError) as e:
                raise AccountError(str(e), getattr(e, "code", "invalid"), getattr(e, "status", 409)) from None
    await run_in_threadpool(remove)
    return {"ok": True}


@router.post("/auth/me/slots/{name}/assign")
@_guard
async def move_my_slot(request: Request, name: str):
    s = _me(request, write=True)
    svc = _svc(request)
    b = await _body(request)
    to = str(b.get("project") or "").strip()
    user = s["user"]
    from .rate_limit import allow
    if not allow("slot_move", user, MOVES_PER_MINUTE):
        return _slow_down("slot moves")

    def move():
        try:
            return _move()
        except AccountError:
            raise
        except Exception:                                        # noqa: BLE001
            import logging
            logging.getLogger(__name__).exception("my slots: move of %s failed", name)
            raise AccountError("the move could not be checked: try again in a moment, or ask "
                               "an admin", "unavailable", 503)

    def _move():
        from . import slot_pool as SP
        m = svc.machines.get(name)
        if not m or m.get("kind") != "slot" or not _owned(svc, user,
                                                         str(m.get("project") or "")):
            raise AccountError(f"no slot {name!r} of yours", "not_found", 404)
        if not _owned(svc, user, to):
            raise AccountError(f"{to or 'that'} is not one of your projects", "not_yours", 403)
        if to not in _deployed(svc):
            raise AccountError(f"{to} has no deployed settings yet (an admin deploys a new "
                               "game's first settings)", "not_deployed", 409)
        m = SP.sync(svc, m)
        if SP.pending(m):
            raise AccountError(f"{m['slot']} still needs your Roblox sign-in (Inbox): finish it "
                               "first", "signin", 409)
        if SP.needs_signin(svc, m, user):
            raise AccountError(f"{m['slot']} may still hold another Roblox account: an admin "
                               "moves it (Access → Machines)", "signin", 409)
        try:
            out = SP.assign(svc, name, to, f"user:{user}", for_user=user,
                            from_project=str(m.get("project") or ""))
        except SP.SlotPoolError as e:
            # the reason in plain words, never the router's own detail (sources, errors)
            raise AccountError(_plain(e), e.code, e.status)
        return {"state": out.get("state"), "detail": "moving" if out.get("state") == "releasing"
                else "moved" if out.get("state") == "moved" else str(out.get("state") or "")}
    try:
        out = await run_in_threadpool(move)
    except AccountError as e:
        return JSONResponse({"error": {"message": str(e), "code": e.code}},
                            status_code=e.status, headers={"Cache-Control": "no-store"})
    svc.db.log_event("info", "slot_pool", f"{user} moved slot {name} to {to}: {out['state']}")
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


@router.post("/auth/me/slots/{name}/studio-password")
@_guard
async def my_studio_password(request: Request, name: str):
    s = _me(request, write=True)
    svc = _svc(request)
    user = s["user"]
    from .rate_limit import allow
    if not allow("studio_password", user, PASSWORDS_PER_MINUTE):
        return _slow_down("password showings")

    def read():
        from . import slot_pool as SP
        m = svc.machines.get(name)
        if not m or m.get("kind") != "slot" or not _owned(svc, user,
                                                         str(m.get("project") or "")):
            raise AccountError(f"no slot {name!r} of yours", "not_found", 404)
        if str(m.get("os") or "") != "windows" or not _studio_mine(svc, user, m):
            raise AccountError("no Studio password of this slot is yours (it is made when the "
                               "slot moves to you)", "not_found", 404)
        try:
            # v0.181.354 (C-7): the current password only (a pending one is never theirs)
            v = SP.studio_password_view(svc, m, f"user:{user}", True, pending_too=False)
        except SP.SlotPoolError as e:
            raise AccountError("the router cannot show it now (its secret store is locked: "
                               "ask an admin)" if e.status == 503 else str(e), e.code, e.status)
        return {"account": v["account"], "password": v.get("password") or "",
                "set_at": v["set_at"], "pending": bool(v.get("pending"))}
    try:
        out = await run_in_threadpool(read)
    except AccountError as e:
        return JSONResponse({"error": {"message": str(e), "code": e.code}},
                            status_code=e.status, headers={"Cache-Control": "no-store"})
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


@router.post("/auth/me/agents")
@_guard
async def set_my_share(request: Request):
    s = _me(request, write=True)
    svc = _svc(request)
    b = await _body(request)
    user = s["user"]
    from .rate_limit import allow
    if not allow("agent_share", user, SHARES_PER_MINUTE):
        return _slow_down("share saves")
    project = str(b.get("project") or "").strip()
    group = str(b.get("group") or "").strip()
    count = b.get("count")
    if count is not None:
        if isinstance(count, bool) or not isinstance(count, int) or not 0 <= count <= 64:
            return JSONResponse({"error": {"message": "count: a whole number (0-64), or null to "
                                           "remove the share", "code": "invalid"}},
                                status_code=400)

    def save():
        # the users' lock: the project cannot change owner, nor the user row change hands,
        # between the check and the write
        with U.store_svc(svc)._wlock:
            try:
                ok = _owned(svc, user, project)
            except Exception:                                    # noqa: BLE001
                raise AccountError("your projects could not be read: try again in a moment",
                                   "unavailable", 503)
            if not ok:
                raise AccountError(f"{project or 'that'} is not one of your projects",
                                   "not_yours", 403)
            done = {}

            def mutate(raw):
                al = raw.setdefault("agent_leases", {}) or {}
                raw["agent_leases"] = al
                rows = al.setdefault("assignments", []) or []
                al["assignments"] = rows
                mine = next((r for r in rows if r.get("user") == user
                             and r.get("group") == group), None)
                if mine is None:
                    raise AccountError(f"you have no agents in {group or 'that group'} (an admin "
                                       "gives them on Access → Agent assignments)", "no_row", 409)
                top = int(mine.get("count", 1))
                share = next((r for r in rows if r.get("project") == project
                              and r.get("group") == group and not r.get("user")), None)
                if share is not None and not share.get("share"):
                    # a row an admin made for the project stays the admin's (it may close or
                    # cut a group for that one game)
                    raise AccountError(f"{project}'s row in {group} was set by an admin: ask an "
                                       "admin to change it", "admin_row", 409)
                if count is None:
                    if share is not None:
                        rows.remove(share)
                    done["share"] = None
                    return
                if count > top:
                    raise AccountError(f"at most {top} (your own count in {group})",
                                       "over_total", 409)
                if share is None:
                    share = {"project": project, "group": group, "share": True}
                    rows.append(share)
                share["by"] = user
                share["count"] = count
                if share.get("low_count") is not None and share["low_count"] > count:
                    share["low_count"] = count
                done["share"] = {"project": project, "group": group, "count": count}
            try:
                svc.config_store.save(mutate)
            except AccountError:
                raise
            except Exception:                                    # noqa: BLE001
                import logging
                logging.getLogger(__name__).exception("my agents: share not saved")
                raise AccountError("the share could not be saved", "invalid", 400)
            return done
    try:
        out = await run_in_threadpool(save)
    except AccountError as e:
        return JSONResponse({"error": {"message": str(e), "code": e.code}},
                            status_code=e.status, headers={"Cache-Control": "no-store"})
    svc.db.log_event("info", "agent_leases", f"{user} set {project}'s share of {group} to "
                     f"{count if count is not None else '(none: the user row)'}")
    return JSONResponse({**out, "agents": _agents(svc, user)},
                        headers={"Cache-Control": "no-store"})
