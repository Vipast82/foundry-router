"""The page's side of the chat with the watching Owner (owner_chat.py): /control/api/owner-watch/chat.

Who may see a project's card may read its chat and write in it: with the control center's own sign-in,
for that sign-in's own projects, and with its CSRF token on every write. Another project's id, and the id
of another project's message or entry, is unknown here."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from . import client_auth, owner_pics, request_context
from . import owner_chat as OC
from .chat_api import _eng, _guard
from .chat_engine import ChatError
from .control_api import _body, _op
from .control_center import ControlError

router = APIRouter()
P = "/control/api/owner-watch/chat"


async def _mine(request: Request, s: dict, project) -> str:
    """The project's id, when this sign-in may see it."""
    from .owner_watch_api import _project
    return await asyncio.to_thread(_project, request, s, project)


async def _view(request: Request, s: dict, pid: str, before: int = 0) -> JSONResponse:
    from .owner_watch_api import _limited
    v = await asyncio.to_thread(OC.view, _eng(request).svc, pid, _limited(s), before)
    return JSONResponse(v, headers={"Cache-Control": "no-store"})


def _by(s: dict) -> str:
    """Who writes: a user by name, whatever key they signed in with, so that the name can be taken out
    when the user is deleted (owner_chat.user_gone)."""
    who = str(client_auth.current().get("owner_user") or "") if s.get("role") == "user" else ""
    return f"user:{who}" if who else s["actor"]


def _id(b: dict) -> int:
    v = b.get("id")
    if isinstance(v, bool) or not isinstance(v, int):
        raise ChatError("id must be a number")
    return _known(v)


def _known(v: int) -> int:
    if not 0 <= v < 2 ** 63:                  # (no row has such a number, and the database takes none)
        raise ChatError("there is no such message or entry", "not_found", 404)
    return v


@router.get(P)
@_guard
async def get(request: Request, project: str = "", before: int = 0):
    s = _op(request)
    return await _view(request, s, await _mine(request, s, project), _known(before))


async def _say(request: Request, s: dict, pid: str, **what) -> JSONResponse:
    from .owner_watch_api import _limited
    svc = _eng(request).svc
    if not svc.control.rate_ok(s["actor"]):
        raise ControlError("too many messages; wait a minute", "rate_limited", 429)
    # a call with a request's id is one somebody waits for (usage_stop.automated); this one has no
    # session of a client, so nothing else of the request's headers goes along
    request_context.capture({"x-request-id": request.headers.get("x-request-id") or ""})
    await OC.say(svc, pid, _by(s), _limited(s), **what)
    return await _view(request, s, pid)


@router.post(P)
@_guard
async def write(request: Request):
    """{"project": id, "text": what the person writes, "pictures": [data URLs]}. It answers as soon as
    the message is kept; the page reads the answer when it is there."""
    s = _op(request, mutate=True)
    b = await owner_pics.body(request, _eng(request).svc)
    if b is None:
        raise ControlError("body must be a JSON object")
    pid = await _mine(request, s, b.get("project"))
    return await _say(request, s, pid, text=b.get("text") or "", pictures=b.get("pictures"))


@router.get(P + "/picture")
@_guard
async def picture(request: Request, project: str = "", id: int = 0):
    """One picture of this project's chat, for who may see the project."""
    s = _op(request)
    pid = await _mine(request, s, project)
    svc = _eng(request).svc
    mime, data = await asyncio.to_thread(owner_pics.one, svc.db, pid, _known(id))
    return Response(data, media_type=mime, headers={
        "Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff", "Vary": "Cookie",
        "Content-Disposition": "inline", "Content-Security-Policy": "default-src 'none'; sandbox"})


@router.post(P + "/again")
@_guard
async def again(request: Request):
    """{"project": id, "id": the last message}: its answer failed or was cut off."""
    s = _op(request, mutate=True)
    b = await _body(request)
    pid = await _mine(request, s, b.get("project"))
    return await _say(request, s, pid, again=_id(b))


@router.post(P + "/memory")
@_guard
async def remember(request: Request):
    """{"project": id, "text": what to remember}."""
    s = _op(request, mutate=True)
    b = await _body(request)
    pid = await _mine(request, s, b.get("project"))
    from .owner_watch_api import _limited
    await asyncio.to_thread(OC.remember, _eng(request).svc, pid, _by(s), b.get("text") or "", limited=_limited(s))
    return await _view(request, s, pid)


@router.put(P + "/memory")
@_guard
async def change(request: Request):
    """{"project": id, "id": entry, "text": new text and / or "on": true|false}."""
    s = _op(request, mutate=True)
    b = await _body(request)
    pid = await _mine(request, s, b.get("project"))
    if b.get("text") is None and b.get("on") is None:
        raise ChatError("nothing to change")
    from .owner_watch_api import _limited
    await asyncio.to_thread(OC.remember, _eng(request).svc, pid, _by(s), b.get("text"), _id(b), b.get("on"),
                            _limited(s))
    return await _view(request, s, pid)
