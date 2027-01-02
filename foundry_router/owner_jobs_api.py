"""The routes of the watching Owner's big jobs (owner_jobs.py).

The page: /control/api/owner-watch/jobs, with the control center's own sign-in and its CSRF token on every
write. Who may see the project sees how a job stands and what it found. Who may write in the project (`writes`) may
also stop it and switch the jobs off.
Everything else is an admin's whose sign-in is limited to nothing; to switch them on, to start one, to raise a limit
and to change who answers is a person's for certain (owner_acts.person), so nobody's while the page is not
protected. A sign-in limited to projects sees no model and no figure.

The coordinator: /v1/foundry/control/owner-jobs, with its own key and for its own projects. It is told what
to read and sends it; it cannot begin a job, and nothing it sends is asked of a model in other words than
the router's own."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from . import owner_jobs as OJ
from .chat_api import _admin_of, _eng, _guard
from .chat_engine import ChatError
from .control_api import _body, _op
from .control_center import ControlError
from .owner_keys import limited_to_personas
from .player_walk import _guard as _coord_guard

router = APIRouter()
P = "/control/api/owner-watch/jobs"
W = "/v1/foundry/control/owner-jobs"


def writes(s: dict) -> bool:
    """May this sign-in write in its projects? One without the scope of an operator or an admin only looks."""
    return bool({"operator", "admin"} & set(s.get("scopes") or []))


def _full(request: Request, s: dict) -> bool:
    """An admin whose sign-in is limited to nothing, neither to projects nor to personas."""
    return _admin_of(request, s) is not None and not limited_to_personas(request, str(s.get("client_id") or ""))


async def _view(request: Request, s: dict, pid: str) -> JSONResponse:
    from .owner_watch_api import _limited, _person
    v = await asyncio.to_thread(OJ.view, _eng(request).svc, pid, _full(request, s), _limited(s))
    v["writes"] = writes(s)
    if v["admin"]:
        try:                                   # the page says before the click what this sign-in cannot do
            await asyncio.to_thread(_person, request, s)
        except ChatError as e:
            v["cannot"] = str(e)
    return JSONResponse(v, headers={"Cache-Control": "no-store"})


def _admins(request: Request, s: dict) -> None:
    """An admin whose sign-in is limited to nothing."""
    from .owner_watch_api import _admin
    _admin(request, s, "a big job")


def _persons(request: Request, s: dict) -> None:
    """... and a person for certain: no model, session, chat tool or key of a program begins or agrees to anything."""
    from .owner_watch_api import _person
    _admins(request, s)
    _person(request, s)


async def _asked(request: Request, s: dict) -> tuple:
    """(the body, the project) of a write, of somebody who may write in the project."""
    from .owner_watch_api import _project
    if not writes(s):
        raise ControlError("this sign-in may look at the project, and not change anything in it", "forbidden", 403)
    b = await _body(request)
    return b, await asyncio.to_thread(_project, request, s, b.pop("project", ""))


@router.get(P)
@_guard
async def get(request: Request, project: str = ""):
    from .owner_watch_api import _project
    s = _op(request)
    return await _view(request, s, await asyncio.to_thread(_project, request, s, project))


@router.get(P + "/plan")
@_guard
async def plan(request: Request, project: str = "", job: str = "", sprint: str = ""):
    """The text of one new plan, as it would be written."""
    from .owner_watch_api import _limited, _project
    s = _op(request)
    pid = await asyncio.to_thread(_project, request, s, project)
    if _limited(s):
        raise ChatError("the texts of a job are not for a sign-in that is limited to projects", "forbidden", 403)
    got = await asyncio.to_thread(OJ.plan_of, _eng(request).svc, pid, job, sprint)
    return JSONResponse(got, headers={"Cache-Control": "no-store"})


@router.put(P + "/settings")
@_guard
async def settings(request: Request):
    """{"project": id, <any setting of config.OwnerJobsProject>}. {"enabled": false} alone is possible for everybody who
    may write in the project."""
    s = _op(request, mutate=True)
    b, pid = await _asked(request, s)
    if b != {"enabled": False}:
        _admins(request, s)
        if await asyncio.to_thread(OJ.persons, _eng(request).svc, pid, b):
            _persons(request, s)
    await asyncio.to_thread(OJ.save, _eng(request).svc, pid, b, s["actor"])
    return await _view(request, s, pid)


@router.post(P + "/prepare")
@_guard
async def prepare(request: Request):
    """{"project", "goal"}: the coordinator reads the sprints, code counts. No model is asked."""
    s = _op(request, mutate=True)
    _persons(request, s)
    b, pid = await _asked(request, s)
    await asyncio.to_thread(OJ.prepare, _eng(request).svc, pid, str(b.get("goal") or ""), s["actor"])
    return await _view(request, s, pid)


@router.post(P + "/start")
@_guard
async def start(request: Request):
    """{"project", "job", "sprints": [ids], "tokens": the limit, "write": new plans for the outdated ones too}."""
    s = _op(request, mutate=True)
    _persons(request, s)
    b, pid = await _asked(request, s)
    svc, job = _eng(request).svc, str(b.get("job") or "")
    await asyncio.to_thread(OJ.start, svc, pid, job, b.get("sprints"), b.get("tokens"), s["actor"],
                            b.get("write") is True)
    await OJ.advance(svc, job)
    return await _view(request, s, pid)


@router.post(P + "/change")
@_guard
async def change(request: Request):
    """{"project", "job", "op": "stop" | "raise" | "list" | "same", "tokens"}. To stop it is possible for everybody who may
    write in the project."""
    s = _op(request, mutate=True)
    b, pid = await _asked(request, s)
    if b.get("op") != "stop":
        _persons(request, s)
    svc, job = _eng(request).svc, str(b.get("job") or "")
    await asyncio.to_thread(OJ.change, svc, pid, job, str(b.get("op") or ""), b.get("tokens"), s["actor"])
    await OJ.advance(svc, job)
    return await _view(request, s, pid)


@router.get(W)
@_coord_guard
async def wants(request: Request, project: str = ""):
    """What the coordinator should read for the job of this project."""
    from .automation_api import _coord_project
    svc = request.app.state.services
    return await asyncio.to_thread(OJ.wants, svc, _coord_project(project, svc))


@router.post(W + "/report")
@_coord_guard
async def report(request: Request):
    """What it read."""
    from .automation_api import _coord_project
    svc = request.app.state.services
    b = await _body(request)
    pid = _coord_project(str(b.get("project") or ""), svc)
    got = await asyncio.to_thread(OJ.report, svc, pid, b)
    if got["taken"]:
        await OJ.advance(svc, str(b.get("job") or ""))
    return got
