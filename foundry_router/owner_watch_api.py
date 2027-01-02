"""The page's side of the watching Owner (owner_watch.py): /control/api/owner-watch.

The control center's own sign-in, and its CSRF token on every write. Who may see a project sees its
card and its log; a sign-in limited to projects, or a user's, sees no figure of the shared
subscriptions there. Settings and "Look now" are an admin's: both decide what a model may use.
"""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from . import owner_acts, owner_chat_api, owner_jobs, owner_keys, owner_orders
from . import owner_watch as OW
from .chat_api import _admin_of, _eng, _guard
from .chat_engine import ChatError
from .control_api import _body, _op
from .control_center import ControlError

router = APIRouter()
router.include_router(owner_chat_api.router)       # v0.181.428: the chat with it
router.include_router(owner_keys.router)           # v0.181.434: keys for that chat alone
P = "/control/api/owner-watch"


def _project(request: Request, s: dict, pid) -> str:
    pid = str(pid or "").strip()
    eng = _eng(request)
    # what a coordinator reports is known at once; the chat's own list is the longer way
    if not pid or not ((not s["projects"] and OW.coordinator(eng.svc.control, pid))
                       or pid in eng.allowed_projects(s["projects"])):
        raise ControlError("unknown project", "not_found", 404)
    return pid


def _full(request: Request, s: dict) -> bool:
    """An admin whose sign-in is limited to nothing, neither to projects nor to personas."""
    return _admin_of(request, s) is not None and not owner_keys.limited_to_personas(request, str(s.get("client_id") or ""))


def _admin(request: Request, s: dict, what: str) -> None:
    if not _full(request, s):
        raise ControlError(f"{what} is an admin's: sign in as an admin, or with a key that has the admin "
                           "scope and is not limited to projects or personas", "admin_only", 403)


def _limited(s: dict) -> bool:
    return s.get("role") == "user" or bool(s["projects"])


async def _view(request: Request, s: dict, pid: str) -> JSONResponse:
    v = await asyncio.to_thread(OW.view, _eng(request).svc, pid, _full(request, s), _limited(s))
    if v.get("acts") or v.get("orders") or v.get("settings"):
        try:                                   # the page says before the click when this sign-in cannot say yes
            await asyncio.to_thread(_person, request, s)
        except ChatError as e:
            v["cannot"] = str(e)
    if v["admin"]:
        from . import owner_model                      # v0.181.434: how another program joins its chat
        from .ui.setup_routes import _base_url
        v["outside"] = owner_model.how(pid, _base_url(request), bool(v["settings"]["pictures"]))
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
    if owner_jobs.owners_change(_eng(request).svc, pid, b):
        from .owner_jobs_api import _persons
        _persons(request, s)              # the big jobs are on, and these models answer there: the rule of the jobs' own settings
    if owner_acts.switched_on(OW.setting(_eng(request).svc, pid), b.get("acts"), b.get("enabled"), b.get("orders")):
        _person(request, s)               # what it may do after a yes is switched on by a person too; off by any admin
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


# ---- what it may do after a yes (owner_acts.py). A yes, a no and an Undo belong to whoever may write in the
# project, and only to a person (owner_acts.person): the name comes from the sign-in, never from the request.

def _person(request: Request, s: dict) -> dict:
    """Who says this, when it is a person for certain (owner_acts.person)."""
    from .client_auth import INTERNAL_ACTOR_HEADER, INTERNAL_ADMIN_HEADER, current
    inside = bool(current().get("internal")) or any(h in request.headers for h in (INTERNAL_ACTOR_HEADER,
                                                                                   INTERNAL_ADMIN_HEADER))
    return owner_acts.person(_eng(request).svc, s, inside)


async def _acting(request: Request, s: dict, *fields: str) -> tuple:
    b = await _body(request)
    odd = sorted(set(b) - {"project", *fields})
    if odd:
        raise ChatError("not known here: " + ", ".join(str(x)[:40] for x in odd[:5]))
    return b, await asyncio.to_thread(_project, request, s, b.get("project"))


@router.post(P + "/act")
@_guard
async def act(request: Request):
    """{"project": id, "id": question, "yes": true|false}: answers one question of the Owner, once."""
    s = _op(request, mutate=True)
    b, pid = await _acting(request, s, "id", "yes")
    if not isinstance(b.get("yes"), bool):
        raise ChatError("yes must be true or false")
    await asyncio.to_thread(owner_acts.decide, _eng(request).svc, pid, b.get("id"), b["yes"], _person(request, s),
                            _limited(s))
    return await _view(request, s, pid)


@router.post(P + "/act/undo")
@_guard
async def act_undo(request: Request):
    """{"project": id, "id": what it did, "keep": true}: takes one act back. `keep`: a pause stays, as your own."""
    s = _op(request, mutate=True)
    b, pid = await _acting(request, s, "id", "keep")
    await asyncio.to_thread(owner_acts.undo, _eng(request).svc, pid, b.get("id"), _person(request, s),
                            b.get("keep") is True)
    return await _view(request, s, pid)


@router.post(P + "/act/stop")
@_guard
async def act_stop(request: Request):
    """{"project": id, "stop": true|false, "all": true}: "Stop acting", at once. Whoever may write in the project
    stops it there; to stop it everywhere, and to let it act again, is an admin's."""
    s = _op(request, mutate=True)
    b, pid = await _acting(request, s, "stop", "all")
    if not isinstance(b.get("stop"), bool) or not isinstance(b.get("all", False), bool):
        raise ChatError("stop and all must be true or false")
    if not b["stop"] or b.get("all"):
        _admin(request, s, "to let the Owner act again, or to stop it in every project,")
    if not b["stop"]:
        _person(request, s)
    await asyncio.to_thread(owner_acts.stop if b["stop"] else owner_acts.go_on, _eng(request).svc,
                            "" if b.get("all") else pid, s["actor"])
    return await _view(request, s, pid)


# ---- standing orders (owner_orders.py): shown first, given by a person's yes to the words that were shown

@router.post(P + "/order/show")
@_guard
async def order_show(request: Request):
    """{"project": id, "form": {...}}: the order in code's own words, every sprint by its name. Nothing is kept."""
    s = _op(request, mutate=True)
    b, pid = await _acting(request, s, "form")
    return await asyncio.to_thread(owner_orders.check, _eng(request).svc, pid, b.get("form"))


@router.post(P + "/order/read")
@_guard
async def order_read(request: Request):
    """{"project": id, "text": "...", "zone": minutes}: a person's words as such a form. One call of a picked model."""
    s = _op(request, mutate=True)
    _admin(request, s, "to let a model read an order")
    b, pid = await _acting(request, s, "text", "zone")
    return await owner_orders.read(_eng(request).svc, pid, b.get("text"), b.get("zone"))


@router.post(P + "/order")
@_guard
async def order(request: Request):
    """{"project": id, "form": {...}, "says": [...]}: a person's yes to the order as it was shown."""
    s = _op(request, mutate=True)
    b, pid = await _acting(request, s, "form", "says")
    await asyncio.to_thread(owner_orders.give, _eng(request).svc, pid, b.get("form"), b.get("says"), _person(request, s))
    return await _view(request, s, pid)


@router.post(P + "/order/answer")
@_guard
async def order_answer(request: Request):
    """{"project": id, "id": order, "do": "again"|"out"|"end"}: try the step again, leave it out, or end the order.
    The first two let it go on, so they are a person's; whoever may write in the project ends it."""
    s = _op(request, mutate=True)
    b, pid = await _acting(request, s, "id", "do")
    if b.get("do") not in ("again", "out", "end"):
        raise ChatError("do must be again, out or end")
    by = {"name": s["actor"]} if b["do"] == "end" else _person(request, s)
    await asyncio.to_thread(owner_orders.answer, _eng(request).svc, pid, b.get("id"), b["do"], by)
    return await _view(request, s, pid)
