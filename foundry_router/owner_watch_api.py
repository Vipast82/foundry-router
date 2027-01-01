"""The page's side of the watching Owner (owner_watch.py): /control/api/owner-watch.

The control center's own sign-in, and its CSRF token on every write. Who may see a project sees its
card and its log; a sign-in limited to projects, or a user's, sees no figure of the shared
subscriptions there. Settings and "Look now" are an admin's: both decide what a model may use.
"""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from . import owner_chat_api
from . import owner_watch as OW
from .chat_api import _admin_of, _eng, _guard
from .chat_engine import ChatError
from .control_api import _body, _op
from .control_center import ControlError

router = APIRouter()
router.include_router(owner_chat_api.router)       # v0.181.428: the chat with it
P = "/control/api/owner-watch"


def _project(request: Request, s: dict, pid) -> str:
    pid = str(pid or "").strip()
    eng = _eng(request)
    # what a coordinator reports is known at once; the chat's own list is the longer way
    if not pid or not ((not s["projects"] and OW.coordinator(eng.svc.control, pid))
                       or pid in eng.allowed_projects(s["projects"])):
        raise ControlError("unknown project", "not_found", 404)
    return pid


def _admin(request: Request, s: dict, what: str) -> None:
    if _admin_of(request, s) is None:
        raise ControlError(f"{what} is an admin's: sign in as an admin, or with a key that has the admin "
                           "scope and is not limited to projects", "admin_only", 403)


def _limited(s: dict) -> bool:
    return s.get("role") == "user" or bool(s["projects"])


async def _view(request: Request, s: dict, pid: str) -> JSONResponse:
    v = await asyncio.to_thread(OW.view, _eng(request).svc, pid, _admin_of(request, s) is not None,
                                _limited(s))
    return JSONResponse(v, headers={"Cache-Control": "no-store"})


@router.get(P)
@_guard
async def get(request: Request, project: str = ""):
    s = _op(request)
    return await _view(request, s, await asyncio.to_thread(_project, request, s, project))


@router.get(P + "/log")
@_guard
async def older(request: Request, project: str = "", before: float = 0):
    """The log rows before a time, newest first."""
    s = _op(request)
    pid = await asyncio.to_thread(_project, request, s, project)
    svc, plain = _eng(request).svc, _limited(s)
    return {"log": await asyncio.to_thread(lambda: OW.rows(svc.db, pid, svc.control.clock(), 40, before, plain,
                                                           OW.known(svc, pid) if plain else None))}


async def _overview(request: Request, projects: list, limited: bool) -> JSONResponse:
    return JSONResponse({"signed_in": True, "projects": await asyncio.to_thread(
        OW.small, _eng(request).svc, projects, limited)}, headers={"Cache-Control": "no-store"})


@router.get(P + "/overview")
@_guard
async def overview(request: Request):
    """The small cards on the router's Overview: the projects that are watched and this sign-in's."""
    s = _op(request)
    return await _overview(request, s["projects"], _limited(s))


@router.get("/admin/api/owner-watch")
@_guard
async def overview_by_key(request: Request):
    """The same for the admin's key that page keeps, when nobody signed in to the control center. A
    router that asks for no key says nothing here: these are sprints, not the router's own figures."""
    from .client_auth import current
    from .owners import key_projects
    cur = current()
    own = list(cur.get("projects") or [])
    if "admin" not in (cur.get("scopes") or []) or cur.get("internal") or \
            key_projects(_eng(request).svc, str(cur.get("client_id") or ""), own) is not None:
        return JSONResponse({"signed_in": False, "projects": []}, headers={"Cache-Control": "no-store"})
    return await _overview(request, own, bool(own))


@router.put(P + "/settings")
@_guard
async def settings(request: Request):
    """{"project": id, <any setting of config.OwnerWatchProject>}."""
    s = _op(request, mutate=True)
    _admin(request, s, "what the watching Owner may use")
    b = await _body(request)
    pid = await asyncio.to_thread(_project, request, s, b.pop("project", ""))
    if not b:
        raise ChatError("nothing to change")
    OW.save(_eng(request).svc, pid, b, s["actor"])
    return await _view(request, s, pid)


@router.post(P + "/look")
@_guard
async def look(request: Request):
    """{"project": id}: "Look now". It answers as soon as the look began."""
    s = _op(request, mutate=True)
    _admin(request, s, "\"Look now\"")
    b = await _body(request)
    pid = await asyncio.to_thread(_project, request, s, b.get("project"))
    await OW.start(_eng(request).svc, pid, s["actor"])
    return await _view(request, s, pid)
