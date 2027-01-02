"""HTTP surface of the coordinator control center (control_center.py).

Three audiences, three credentials:

  browser (operator)   /ui/control (static page) and /control/api/*: an HttpOnly,
                       SameSite=Strict session cookie made once from a client key
                       with the `operator` (or `admin`) scope. The key itself never
                       stays in the browser. Every mutation also needs the
                       session's CSRF token header and a same-origin request.
  workstation bridge   /v1/foundry/telemetry/*: a client key with the `telemetry`
                       (or `orchestration`) scope. Read-only observations in.
  coordinator          /v1/foundry/control/*: the `orchestration` scope. Claims
                       operator actions and reports what happened to them.

Viewing (any GET, the event stream) changes nothing anywhere and causes no
model call.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse

from . import client_auth, proxy_trust
from .control_center import CONTRACT, ControlError

router = APIRouter()
STATIC = Path(__file__).resolve().parent / "ui" / "static" / "control.html"
COOKIE = "fr_cc"
MAX_STREAMS_PER_ACTOR = 16
_streams: dict[str, int] = {}


def _cc(request: Request):
    return request.app.state.services.control


def _err(e: ControlError) -> JSONResponse:
    return JSONResponse({"error": str(e), "code": e.code, **e.extra}, status_code=e.status)


def _user_session(request: Request):
    """A /ui session (users.py, v0.181.315) as a control-center session: one sign-in for both.
    An admin sees every project. A `user` (v0.181.317, plan 4.4) is an operator limited to
    the projects given to them by name, and never to router-wide data."""
    svc = request.app.state.services
    cfg = svc.config_store.config
    if not getattr(getattr(cfg, "users_auth", None), "enabled", False):
        return None
    from . import users as U
    u = U.store(request).session(U.token_of(request.cookies, proxy_trust.scheme_of(request)))
    if not u:
        return None
    actor = u["user"] if str(u["user"]).startswith("key:") else f"user:{u['user']}"
    base = {"actor": actor, "client_id": actor, "user_session": True,
            "csrf": u["csrf"], "expires_ts": u["expires_ts"], "created_ts": u["created_ts"],
            "last_seen": u["last_seen"]}
    if u["role"] == "admin":
        return {**base, "scopes": ["admin"], "projects": list(u.get("projects") or [])}
    if u["role"] != "user":
        return None
    from .owners import user_projects
    return {**base, "scopes": ["operator"], "role": "user", "user": u["user"],
            "projects": user_projects(svc, u["user"])}


def _owner_limit(request: Request, s: dict) -> dict:
    """A control-center key session whose key belongs to a non-admin user (while users are
    on) is limited to that user's projects, read again on every request (v0.181.317)."""
    if s.get("user_session"):
        return s
    svc = request.app.state.services
    from .owners import key_projects, key_refused, users_on
    if key_refused(svc, str(s.get("client_id") or "")):
        raise ControlError("this key may not be used now: sign in again", "login_required", 401)
    if users_on(svc):
        cid = str(s.get("client_id") or "")
        c = next((c for c in svc.config_store.config.clients or [] if c.name == cid), None)
        if c is None or not c.enabled or not ({"operator", "admin"} & set(c.scopes or [])):
            raise ControlError("this key was removed or turned off: sign in again",
                               "login_required", 401)
    lim = key_projects(svc, str(s.get("client_id") or ""), list(s.get("projects") or []))
    if lim is None:
        return s
    return {**s, "projects": lim, "role": "user"}


def _key_ref(request: Request, client_id: str) -> str:
    c = next((c for c in request.app.state.services.config_store.config.clients or []
              if c.name == client_id), None)
    return str((getattr(c, "key_hash", None) or getattr(c, "key", None) or "") if c else "")


def _key_still(request: Request, s: dict, tok: str) -> bool:
    """v0.181.319: a key session holds a fingerprint of the key it signed in with (an HMAC
    keyed by the session's own token, so the column alone says nothing); a rotated key, or a
    new entry under the same name, no longer matches. Sessions from before have none."""
    fp = str(s.get("key_fp") or "")
    if not fp:
        return True
    from .control_center import key_fp
    return hmac.compare_digest(fp, key_fp(tok, _key_ref(request, str(s.get("client_id") or ""))))


def _session(request: Request):
    """The caller's control-center session with its owner limit, or None. A key session
    whose key was removed or turned off is ended, and the /ui session (if any) is used."""
    tok = request.cookies.get(COOKIE, "")
    s = _cc(request).op_session(tok)
    if s and not _key_still(request, s, tok):
        _cc(request).logout(tok)          # the key was rotated or replaced (v0.181.319)
        s = None
    if s:
        # v0.181.429: the projects its key is limited to now, not when it signed in
        now = next((list(getattr(c, "projects", None) or [])
                    for c in request.app.state.services.config_store.config.clients or []
                    if c.name == s.get("client_id")), [])
        if now:
            s = {**s, "projects": now}
        try:
            return _owner_limit(request, s)
        except ControlError:
            _cc(request).logout(tok)
    s = _user_session(request)
    return _owner_limit(request, s) if s else None


def _own_only(s: dict) -> bool:
    return s.get("role") == "user"


def _not_for_users(s: dict, what: str) -> None:
    """Router-wide data and settings stay with admins (plan 10.3): a user's session, or a
    key of a user's, is refused."""
    if s.get("role") == "user":
        raise ControlError(f"{what} is for admins", "admin_only", 403)


def _op(request: Request, mutate: bool = False) -> dict:
    s = _session(request)
    if not s:
        raise ControlError("sign in to the control center", "login_required", 401)
    if mutate:
        tok = request.headers.get("x-foundry-csrf", "")
        if not tok or not hmac.compare_digest(tok.encode(), (s["csrf"] or "").encode()):
            raise ControlError("missing or wrong CSRF token", "csrf", 403)
        origin = request.headers.get("origin") or request.headers.get("referer") or ""
        if origin:
            host = request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
            o = urlsplit(origin)
            if o.netloc.lower() != host.lower() and \
                    f"{o.scheme}://{o.netloc}".lower() != (proxy_trust.own_origin(request) or None):
                raise ControlError("cross-origin request refused", "csrf", 403)
        if request.headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none"):
            raise ControlError("cross-site request refused", "csrf", 403)
    from .client_auth import signed_in
    if s.get("role") != "user":
        signed_in("")
    else:
        from .owners import key_user
        # a key's owner that cannot be read any more stays a caller of its own (no rights)
        who = str(s.get("user") or "") or key_user(request.app.state.services,
                                                   str(s.get("client_id") or ""))
        if who:
            signed_in(who)
    return s


async def _body(request: Request) -> dict:
    try:
        b = await request.json()
    except ValueError:
        raise ControlError("body must be JSON") from None
    if not isinstance(b, dict):
        raise ControlError("body must be a JSON object")
    return b


def _guard(fn):
    import functools

    @functools.wraps(fn)
    async def wrap(*a, **k):
        try:
            return await fn(*a, **k)
        except ControlError as e:
            return _err(e)
    return wrap


# --------------------------------------------------------------------------- page

@router.get("/ui/control")
async def control_page():
    return FileResponse(STATIC, media_type="text/html",
                        headers={"Cache-Control": "no-store",
                                 "Content-Security-Policy":
                                     "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                                     "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                                     "connect-src 'self'; frame-ancestors 'none'; "
                                     "base-uri 'none'; form-action 'none'",
                                 "X-Content-Type-Options": "nosniff",
                                 "Referrer-Policy": "same-origin"})


# --------------------------------------------------------------------------- operator session

@router.post("/control/api/login")
@_guard
async def login(request: Request):
    b = await _body(request)
    key = str(b.get("key") or "").strip()
    if not key:
        raise ControlError("paste a client key with the operator scope", "operator_key_required", 401)
    cfg = request.app.state.services.config_store.config
    # the pages' own sign-in counts the wrong tries of an address, for both
    from . import users as U
    users, tries = U.store(request), (f"a:{U.limit_key(U.peer(request))}",)
    try:
        mark = users._begin(tries)
    except U.UserError as e:
        raise ControlError(str(e), e.code, e.status, **e.extra) from None
    client, _ = client_auth.identify(cfg, {"authorization": f"Bearer {key}"})
    if client is not None:
        from .owners import key_refused
        why = key_refused(request.app.state.services, client["client_id"])
        if why:
            raise ControlError(why, "operator_key_required", 401)
    out = _cc(request).login(key, client,
                             key_ref=_key_ref(request, client["client_id"]) if client else "")
    users._ok(tries, mark)
    # (the bare header only ever adds the Secure flag to the caller's own cookie)
    secure = proxy_trust.is_https(request) or request.headers.get("x-forwarded-proto") == "https"
    resp = JSONResponse({k: v for k, v in out.items() if k != "token"})
    resp.set_cookie(COOKIE, out["token"], httponly=True, samesite="strict", secure=secure,
                    path="/control", max_age=int(out["expires_ts"] - _cc(request).clock()))
    return resp


@router.get("/control/api/session")
@_guard
async def session_info(request: Request):
    s = _op(request)
    out = {"actor": s["actor"], "csrf": s["csrf"], "expires_ts": s["expires_ts"],
           "projects": s["projects"], "contract": CONTRACT,
           "role": s.get("role") or "admin"}
    if not _own_only(s) and not s["projects"]:
        # v0.181.341 (gap audit item 32): each game's owner, for the admin's owner chip and
        # filter (a user sees only their own games, so they get none)
        try:
            from .owners import owners_snapshot
            ex, first = owners_snapshot(request.app.state.services)
            out["owners"] = {"projects": dict(ex), "first_admin": first}
        except Exception:                                        # noqa: BLE001
            pass
    try:                              # v0.181.341: commit and branch links (workspace.web_url)
        out["web"] = await asyncio.to_thread(repo_links, request.app.state.services,
                                             s["projects"])
    except Exception:                                            # noqa: BLE001
        out["web"] = {}
    try:                              # v0.181.434: which of them are not games, only when one is not
        other = [p for p in await asyncio.to_thread(request.app.state.services.automation.software_projects)
                 if not s["projects"] or p in s["projects"]]
        if other:
            out["software"] = other
    except Exception:                                            # noqa: BLE001
        pass
    return out


def repo_links(svc, projects: list) -> dict:
    """{project: {"url", "provider"}} of the session's projects (empty = every project) whose
    deployed settings name an http(s) workspace.web_url (v0.181.341, gap audit item 32)."""
    from foundry_automation.document import flatten
    st = svc.automation
    out = {}
    for r in st.projects():
        p = str(r.get("project") or "")
        if not p or (projects and p not in projects):
            continue
        row = st._latest(p)
        flat = flatten(((row or {}).get("doc") or {}).get("settings") or {})
        url = str(flat.get("workspace.web_url") or "").strip().rstrip("/")
        if url.lower().startswith(("https://", "http://")) and not any(
                c in url for c in ' "<>`'):
            out[p] = {"url": url, "provider": str(flat.get("workspace.git_provider") or "github")}
    return out


@router.post("/control/api/logout")
@_guard
async def logout(request: Request):
    try:
        _op(request, mutate=True)
    except ControlError as e:
        if e.code != "login_required":
            raise
        # no live session (it ended, or its key was removed): still clear the cookies
        # (v0.181.317), so the page is not stuck between sign-in and the control center
    _cc(request).logout(request.cookies.get(COOKIE, ""))
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(COOKIE, path="/control")
    # v0.181.315: signing out here ends the pages' session too (one sign-in for both)
    from . import users as U
    tok = U.token_of(request.cookies, proxy_trust.scheme_of(request))
    if tok:
        U.store(request).logout(tok)
        for name in (U.COOKIE, U.CSRF_COOKIE):
            resp.delete_cookie(name, path="/")
            resp.delete_cookie(U.HOST_PREFIX + name, path="/", secure=True)
    return resp


# --------------------------------------------------------------------------- reads

@router.get("/control/api/overview")
@_guard
async def overview(request: Request, hours: float = 168):
    s = _op(request)
    # v0.181.138: off the event loop, on the read-only connection (ControlCenter.reading)
    return await asyncio.to_thread(_cc(request).reading().overview, s["projects"],
                                   hours=max(1.0, min(24 * 90.0, hours)))


@router.get("/control/api/sessions/{session_id}")
@_guard
async def session(request: Request, session_id: str):
    s = _op(request)
    return _cc(request).session(session_id, s["projects"])


@router.get("/control/api/sessions/{session_id}/parts")
@_guard
async def parts(request: Request, session_id: str, after: int = 0, before: float = 0,
                limit: int = 200):
    s = _op(request)
    return _cc(request).parts(session_id, s["projects"], after, before, limit)


@router.get("/control/api/tasks/{project_id}/{task_id}/transitions")
@_guard
async def transitions(request: Request, project_id: str, task_id: str, limit: int = 200):
    s = _op(request)
    if s["projects"] and project_id not in s["projects"]:
        raise ControlError("unknown task", "not_found", 404)
    return {"transitions": _cc(request).transitions(project_id, task_id, limit)}


@router.get("/control/api/tasks/{project_id}/{task_id}/view")
@_guard
async def task_view(request: Request, project_id: str, task_id: str):
    """v0.122 sprint view of one task: readiness, required-work checklist,
    evidence per check, recovered results, repeated findings, budgets and
    decisions (control_center.task_view), plus the verification view."""
    s = _op(request)
    return _cc(request).task_view_for(project_id, task_id, s["projects"])


@router.get("/control/api/tasks/{project_id}/{task_id}/helpers")
@_guard
async def task_helpers(request: Request, project_id: str, task_id: str):
    """Ordinary and lane helper units of one task with phase, reason code and
    disposition (a superset of /lanes' units; /lanes is unchanged)."""
    s = _op(request)
    return _cc(request).task_helpers(project_id, task_id, s["projects"])


@router.get("/control/api/tasks/{project_id}/{task_id}/totals")
@_guard
async def task_totals(request: Request, project_id: str, task_id: str):
    s = _op(request)
    return _cc(request).task_totals(project_id, task_id, s["projects"])


@router.get("/control/api/search")
@_guard
async def search(request: Request, q: str = "", project: str = "", session: str = "",
                 kind: str = "", limit: int = 50, offset: int = 0):
    s = _op(request)
    return _cc(request).search(q, s["projects"], project, session, kind, limit, offset)


@router.get("/control/api/snapshots")
@_guard
async def snapshots(request: Request, kind: str, project: str = "", session: str = "",
                    at: float = 0):
    s = _op(request)
    if kind not in ("mcp", "todo", "capabilities", "config", "memory"):
        raise ControlError("kind must be mcp|todo|capabilities|config|memory")
    if s["projects"] and project not in s["projects"]:
        raise ControlError("unknown project", "not_found", 404)
    snap = _cc(request).snapshot(kind, project, session, at)
    return {"snapshot": snap, "requested_at": at or None,
            "note": None if snap else "nothing captured for this scope"
                                      + (" at or before that time" if at else "")}


@router.get("/control/api/memory")
@_guard
async def memory(request: Request, project: str):
    """The project's memory as the coordinator last reported it (files, entries,
    the slice each session got, recent notes); the Memory tab's data."""
    s = _op(request)
    if not project:
        raise ControlError("project is required")
    # "@playbook" is the cross-project playbook snapshot: readable by any operator
    if project == "@playbook":
        _not_for_users(s, "the playbook")
    if project != "@playbook" and s["projects"] and project not in s["projects"]:
        raise ControlError("unknown project", "not_found", 404)
    from .memory_view import summary
    snap = _cc(request).snapshot("memory", project)
    return {"project": project, "snapshot": snap, "summary": summary(snap),
            "note": None if snap else (
                "the coordinator has not reported a playbook (no --playbook path, or the "
                "coordinator is offline)" if project == "@playbook" else
                "the coordinator has not reported memory for this project "
                "(docs/memory missing, [automation] project_memory off, or the "
                "coordinator is offline)")}


@router.get("/control/api/memory/lessons")
@_guard
async def memory_lessons(request: Request):
    """v0.181.428: approved lessons whose range fits no open sprint's name."""
    s = _op(request)
    _not_for_users(s, "the lessons")
    if s["projects"]:                              # they are of all projects, and name their sprints
        raise ControlError("the lessons are for a sign-in to all projects", "admin_only", 403)
    from .note_care import unmatched
    return unmatched(_cc(request).db)


@router.get("/control/api/memory/search")
@_guard
async def memory_search(request: Request, project: str, q: str = "", file: str = "",
                        limit: int = 20):
    s = _op(request)
    if project == "@playbook":
        _not_for_users(s, "the playbook")
    if project != "@playbook" and s["projects"] and project not in s["projects"]:
        raise ControlError("unknown project", "not_found", 404)
    from .memory_view import search
    snap = _cc(request).snapshot("memory", project)
    ents = ((snap or {}).get("data") or {}).get("entries") or []
    return {"project": project, "query": q, "results": search(ents, q, max(1, min(int(limit), 50)),
                                                               file)}


@router.get("/control/api/graph")
@_guard
async def graph(request: Request, project: str = "", task: str = "", minutes: float = 30):
    s = _op(request)
    return await asyncio.to_thread(_cc(request).reading().route_graph, s["projects"], project,
                                   task, max(1.0, min(1440.0, minutes)))


@router.get("/control/api/tracks")
@_guard
async def tracks(request: Request, project: str = ""):
    """Team Lead tracks as the coordinator's heartbeat reports them: per project
    max_agents, the tracks (sprints, state, worktree, needs, merge stage) and
    the Studio timeline (resource journal). Read-only; actions go through
    POST /control/api/actions (track_start, track_stop, track_merge, ...)."""
    s = _op(request)
    if project and s["projects"] and project not in s["projects"]:
        raise ControlError("unknown project", "not_found", 404)
    return _cc(request).tracks_view(s["projects"], project)


@router.get("/control/api/board")
@_guard
async def board(request: Request, project: str = ""):
    """The status board as the coordinator's heartbeat reports it, per project (every seat
    with its sprint or why it is idle, what is stopped and what it holds up, open
    decisions, done in the last day, standing orders, the machine), plus the models the
    router served in its last 100 requests. Read-only."""
    s = _op(request)
    if project and s["projects"] and project not in s["projects"]:
        raise ControlError("unknown project", "not_found", 404)
    return _cc(request).board_view(s["projects"], project)


@router.get("/control/api/quality")
@_guard
async def quality(request: Request, project: str = ""):
    """How well the work goes, per project, as the coordinator's heartbeat reports it: each
    measure for the newest 25 finished sprints and the 25 before them, and the models that
    served each role with their tokens. Read-only; `[automation] quality_records` turns it on."""
    s = _op(request)
    if project and s["projects"] and project not in s["projects"]:
        raise ControlError("unknown project", "not_found", 404)
    return _cc(request).quality_view(s["projects"], project, admin=s.get("role") != "user")


@router.get("/control/api/orders")
@_guard
async def orders(request: Request, project: str = ""):
    """Standing orders as the coordinator's heartbeat reports them, per project (active
    orders with what each waits for and how often it acted, the last ended ones with
    their result), and the watch log's last lines. Read-only; orders are given and
    cancelled through POST /control/api/actions (order_add, order_cancel, extend_time)."""
    s = _op(request)
    if project and s["projects"] and project not in s["projects"]:
        raise ControlError("unknown project", "not_found", 404)
    return _cc(request).orders_view(s["projects"], project)


@router.get("/control/api/queue")
@_guard
async def queue(request: Request, project: str):
    """One project's approved queue (position = priority, deps, approved_by,
    note, track), from the coordinator bridge's task observations. Read-only;
    edits go through POST /control/api/actions (queue_approve, queue_reorder,
    queue_deps, queue_requeue)."""
    s = _op(request)
    out = _cc(request).queue_view(s["projects"], project)
    if s.get("role") != "user" and isinstance(out, dict):
        g = request.app.state.services.usage_guard                          # v0.181.403
        out["usage_hold"] = {**g.hold(), "goes_on": g.passes_on()}
    return out


@router.get("/control/api/inbox")
@_guard
async def inbox(request: Request):
    """"Your decisions" (review A3): every open decision across projects with
    its recommended default, deadline and — for Lead escalations — the one-line
    reason it reached you, plus open operator questions and how many decisions
    the Lead resolved itself this week."""
    s = _op(request)
    out = _cc(request).decisions_inbox(s["projects"])
    try:                              # v0.181.324: slots waiting for their owner's sign-in
        from .slot_pool import signins
        from starlette.concurrency import run_in_threadpool
        out["signins"] = await run_in_threadpool(signins, request.app.state.services,
                                                 s["projects"], not _own_only(s))
    except Exception:                                            # noqa: BLE001
        out["signins"] = []
    try:                              # v0.181.327: Studio hand edits waiting for the owner
        out["studio_edits"] = _cc(request).studio_edits_view(s["projects"]).get("studio_edits") \
            or {}
    except Exception:                                            # noqa: BLE001
        out["studio_edits"] = {}
    try:                              # v0.181.341 (plan 7.2): games that get 0 agents
        from .agent_leases import no_agents
        from starlette.concurrency import run_in_threadpool
        out["no_agents"] = await run_in_threadpool(no_agents, request.app.state.services,
                                                   s["projects"])
    except Exception:                                            # noqa: BLE001
        out["no_agents"] = []
    return out


@router.get("/control/api/lanes")
@_guard
async def lanes(request: Request, project: str, task: str = ""):
    """Proactive helper lanes: units (assignment, parent, model/backend, defer
    reason, findings, proposed diff, feedback), artifacts and kill-switch state."""
    s = _op(request)
    return _cc(request).lanes(s["projects"], project, task)


@router.get("/control/api/artifacts/{artifact_id}/thumbnail")
@_guard
async def artifact_thumbnail(request: Request, artifact_id: str):
    from fastapi.responses import Response
    s = _op(request)
    data, mime = _cc(request).artifact_thumb(artifact_id, s["projects"])
    return Response(content=data, media_type=mime,
                    headers={"Cache-Control": "private, max-age=3600",
                             "X-Content-Type-Options": "nosniff",
                             "Content-Security-Policy": "default-src 'none'"})


@router.get("/control/api/tasks/{project_id}/{task_id}/builds")
@_guard
async def task_builds(request: Request, project_id: str, task_id: str):
    """Build replay (v0.168.0): the task's Blender runs, oldest first, each journal entry
    with the names of its render thumbnails."""
    s = _op(request)
    return _cc(request).build_runs(project_id, task_id, s["projects"])


@router.get("/control/api/builds/{run_id}/thumb/{name:path}")
@_guard
async def build_thumbnail(request: Request, run_id: str, name: str):
    from fastapi.responses import Response
    s = _op(request)
    data, mime = _cc(request).build_thumb(run_id, name, s["projects"])
    return Response(content=data, media_type=mime,
                    headers={"Cache-Control": "private, max-age=3600",
                             "X-Content-Type-Options": "nosniff",
                             "Content-Security-Policy": "default-src 'none'"})


@router.get("/control/api/capabilities")
@_guard
async def capabilities(request: Request):
    s = _op(request)
    cc = _cc(request)
    return {"contract": CONTRACT, "capture_boundary": cc.capture_boundary(),
            "sources": cc.public_sources(s["projects"]),
            "delivery": {"visual": "in-page, while a control-center page is open",
                         "audio": "Web Audio in an open page after you press Enable sound",
                         "notification": "browser notifications from an open page after you "
                                         "allow them; no background push service is installed",
                         "closed_page": "nothing plays; alerts stay stored here and appear "
                                        "when a page opens again"}}


# --------------------------------------------------------------------------- alerts

@router.get("/control/api/alerts")
@_guard
async def alerts(request: Request, status: str = "open", limit: int = 100, log: int = 0):
    s = _op(request)
    return {"alerts": _cc(request).alerts(s["projects"], status, limit, bool(log),
                                          own_only=_own_only(s))}


@router.post("/control/api/alerts/{alert_id}/ack")
@_guard
async def ack(request: Request, alert_id: str):
    s = _op(request, mutate=True)
    return _cc(request).acknowledge(alert_id, s["actor"], s["projects"], own_only=_own_only(s))


@router.post("/control/api/alerts/{alert_id}/dismiss")
@_guard
async def dismiss(request: Request, alert_id: str):
    s = _op(request, mutate=True)
    return _cc(request).dismiss(alert_id, s["actor"], s["projects"], own_only=_own_only(s))


@router.post("/control/api/alerts/dismiss-info")
@_guard
async def dismiss_info(request: Request):
    s = _op(request, mutate=True)
    return _cc(request).dismiss_info(s["actor"], s["projects"], own_only=_own_only(s))


@router.post("/control/api/alerts/{alert_id}/delivery")
@_guard
async def delivery(request: Request, alert_id: str):
    s = _op(request, mutate=True)
    b = await _body(request)
    if s.get("role") == "user" and alert_id != "test":
        a = _cc(request).alert(alert_id)
        if not a or (a.get("project_id") or "") not in s["projects"]:
            raise ControlError("no such alert", "not_found", 404)
    _cc(request).delivery(alert_id, s["actor"], str(b.get("channel")), str(b.get("result")),
                          str(b.get("detail") or ""))
    return {"ok": True}


# --------------------------------------------------------------------------- actions

@router.get("/control/api/actions")
@_guard
async def actions(request: Request, project: str = "", task: str = "", status: str = "",
                  limit: int = 100):
    s = _op(request)
    return {"actions": _cc(request).actions(s["projects"], project, task, status, limit)}


@router.get("/control/api/actions/{action_id}")
@_guard
async def action(request: Request, action_id: str):
    s = _op(request)
    a = _cc(request).action_view(action_id)
    from .control_center import SLOT_POOL_ACTIONS
    if not a or (s["projects"] and (a["project_id"] not in s["projects"]
                                    or a.get("kind") in SLOT_POOL_ACTIONS)):
        raise ControlError("no such action", "not_found", 404)
    return a


@router.post("/control/api/actions")
@_guard
async def create_action(request: Request):
    s = _op(request, mutate=True)
    b = await _body(request)
    return _cc(request).create_action(s["actor"], s["projects"], b, scopes=s["scopes"],
                                      role=str(s.get("role") or ""))


@router.post("/control/api/actions/{action_id}/cancel")
@_guard
async def cancel_action(request: Request, action_id: str):
    s = _op(request, mutate=True)
    return _cc(request).cancel_action(action_id, s["actor"], s["projects"])


# --------------------------------------------------------------------------- settings / drafts

@router.get("/control/api/settings")
@_guard
async def get_settings(request: Request):
    _op(request)
    from .control_center import DEFAULTS, SETTING_LIMITS
    return {"settings": _cc(request).settings(), "defaults": DEFAULTS, "limits": SETTING_LIMITS}


@router.put("/control/api/settings")
@_guard
async def put_settings(request: Request):
    s = _op(request, mutate=True)
    if not {"admin", "operator"} & set(s["scopes"]):
        raise ControlError("operator scope required", "forbidden", 403)
    _not_for_users(s, "changing the control center's settings")
    if s["projects"]:
        raise ControlError("the control center's settings are every project's; this session is "
                           "restricted to projects", "forbidden", 403)
    return {"settings": _cc(request).update_settings(await _body(request), s["actor"])}


# --------------------------------------------------------------------------- daily digest

@router.get("/control/api/digests")
@_guard
async def digests(request: Request):
    """The last 7 daily digests (alerts.py). They span every project, so a
    project-restricted operator gets none."""
    s = _op(request)
    al = request.app.state.services.alerts
    if s["projects"]:
        return {"digests": [], "note": "digests cover every project; this session is restricted"}
    return {"digests": await asyncio.to_thread(al.digests, 7),
            "digest_hour": al.cfg().digest_hour}


@router.post("/control/api/digests")
@_guard
async def build_digest(request: Request):
    s = _op(request, mutate=True)
    if s["projects"]:
        raise ControlError("digests cover every project; this session is restricted",
                           "forbidden", 403)
    al = request.app.state.services.alerts
    return {"digest": await asyncio.to_thread(al.build_digest, "manual", s["actor"])}


@router.get("/control/api/drafts")
@_guard
async def drafts(request: Request):
    s = _op(request)
    return {"drafts": _cc(request).drafts(s["actor"])}


@router.put("/control/api/drafts")
@_guard
async def put_draft(request: Request):
    s = _op(request, mutate=True)
    b = await _body(request)
    _cc(request).save_draft(s["actor"], str(b.get("target") or ""), str(b.get("text") or ""))
    return {"ok": True}


# --------------------------------------------------------------------------- helper policy

HELPER_POLICY_FIELDS = ("optional_enabled", "cutoff_pct", "hysteresis_pct", "cooldown_seconds",
                        "max_observation_age_seconds", "backend_preference",
                        "selective_backends", "required_helper_sessions_per_run",
                        "trust_fetch_time_for", "refresh_probe",
                        "refresh_probe_min_interval_seconds", "decision_cache_seconds",
                        "source_alert_after_seconds", "source_resolve_after_seconds")


def _helper_status(svc) -> dict:
    gate = svc.quota_gate
    out = gate.status()
    caps = []
    streams = {b["backend"]: b for b in svc.ledger.backend_streams()}
    for name, s in (getattr(svc.pool, "backends", None) or {}).items():
        c = s.config
        st = streams.get(name) or {}
        caps.append({"backend": name, "type": c.type, "flavor": c.effective_flavor,
                     "enabled": bool(getattr(c, "enabled", True)),
                     "helpers_allowed": c.helpers_allowed,
                     "streams_allowed": None if c.helpers_allowed is None else c.helpers_allowed + 1,
                     "max_concurrent": c.max_concurrent,
                     "active_sessions": [{"session": a["session"][-12:], "persona": a["persona"],
                                          "idle_s": a["idle_s"]} for a in st.get("active") or []],
                     "in_flight": sum(1 for a in svc.ledger._active.values() if a.backend == name)})
    out["capacity"] = caps
    out["note"] = ("Capacity is a ceiling (helpers_allowed + 1 streams, max_concurrent calls), not "
                   "current activity. Optional work is admitted only while every applicable "
                   "window of the serving account is below the cutoff AND was observed "
                   "recently; UNKNOWN is never admitted.")
    return out


@router.get("/control/api/helpers")
@_guard
async def helpers_status(request: Request):
    _not_for_users(_op(request), "the helper status (backends and account windows)")
    return _helper_status(request.app.state.services)


@router.post("/control/api/helpers/evaluate")
@_guard
async def helpers_evaluate(request: Request):
    """Re-read the quota sources for one backend + model (non-inference)."""
    _not_for_users(_op(request, mutate=True), "the helper status (backends and account windows)")
    b = await _body(request)
    gate = request.app.state.services.quota_gate
    gate._cache.pop(f"{b.get('backend')}|{b.get('model')}", None)
    return await gate.evaluate(str(b.get("backend") or ""), str(b.get("model") or ""))


@router.put("/control/api/helpers/policy")
@_guard
async def helpers_policy(request: Request):
    """Edit helper_policy and per-backend helper ceilings (config.yaml; shows in
    config history). Required-work guardrails are not edited here."""
    s = _op(request, mutate=True)
    if s["projects"]:
        # the policy and backend ceilings are global: a project-restricted
        # operator may read them but not change them for every project
        raise ControlError("helper policy is global; it needs an operator session that is not "
                           "restricted to projects", "forbidden", 403)
    b = await _body(request)
    svc = request.app.state.services
    pol = {k: v for k, v in (b.get("policy") or {}).items() if k in HELPER_POLICY_FIELDS}
    caps = b.get("backends") or {}
    if "cutoff_pct" in pol and not 1 <= float(pol["cutoff_pct"]) <= 99:
        raise ControlError("cutoff_pct must be between 1 and 99")
    for k, lo, hi in (("decision_cache_seconds", 0, 3600), ("source_alert_after_seconds", 0, 86400),
                      ("source_resolve_after_seconds", 0, 86400)):
        if k in pol:
            try:
                v = float(pol[k])
            except (TypeError, ValueError):
                raise ControlError(f"{k} must be a number") from None
            if not lo <= v <= hi:
                raise ControlError(f"{k} must be between {lo} and {hi}")
            pol[k] = v if k == "decision_cache_seconds" else int(v)
    if "trust_fetch_time_for" in pol:
        t = pol["trust_fetch_time_for"]
        if not isinstance(t, list) or not all(isinstance(x, str) for x in t):
            raise ControlError("trust_fetch_time_for must be a list of backend names")
    for name, v in caps.items():
        for k in ("helpers_allowed", "max_concurrent"):
            if k in v and v[k] is not None and (int(v[k]) < 0 or int(v[k]) > 32):
                raise ControlError(f"{name}.{k} must be 0..32 or empty")

    def mutate(raw):
        hp = raw.setdefault("helper_policy", {}) or {}
        hp.update(pol)
        raw["helper_policy"] = hp
        for be in ((raw.get("backend_pool") or {}).get("internal") or {}).get("backends") or []:
            v = caps.get(be.get("name"))
            if not v:
                continue
            for k in ("helpers_allowed", "max_concurrent"):
                if k in v:
                    be[k] = None if v[k] in (None, "") else int(v[k])
    try:
        svc.config_store.save(mutate)
    except Exception as e:                                       # noqa: BLE001
        raise ControlError(f"not saved: {e}") from None
    if caps:
        await svc.rebuild_pool()
    svc.quota_gate._cache.clear()
    svc.db.log_event("info", "helper_policy", f"helper policy changed by {s['actor']}: "
                     + json.dumps({"policy": pol, "backends": caps}, default=str)[:400])
    return _helper_status(svc)


# --------------------------------------------------------------------------- event stream

class _Bump:
    """Wakes every open stream when an observation lands (one ingest, many
    viewers: viewers never reach the workstation)."""

    def __init__(self):
        self.waiters: set[asyncio.Event] = set()
        self.loop = None

    def __call__(self, seq: int) -> None:
        for ev in list(self.waiters):
            try:
                if self.loop and self.loop.is_running():
                    self.loop.call_soon_threadsafe(ev.set)
                else:
                    ev.set()
            except RuntimeError:
                pass


def _bump(request: Request) -> _Bump:
    st = request.app.state
    b = getattr(st, "cc_bump", None)
    if b is None:
        b = st.cc_bump = _Bump()
        _cc(request).add_listener(b)
    if b.loop is None:
        b.loop = asyncio.get_running_loop()
    return b


@router.get("/control/api/stream")
async def stream(request: Request, after: int = 0, sessions: str = ""):
    try:
        s = _op(request)
    except ControlError as e:
        return _err(e)
    actor = s["actor"]
    if _streams.get(actor, 0) >= MAX_STREAMS_PER_ACTOR:
        return _err(ControlError("too many open streams for this operator", "rate_limited", 429))
    hdr_after = request.headers.get("last-event-id", "")
    cursor = int(hdr_after) if hdr_after.isdigit() else max(0, int(after or 0))
    subs = [x for x in sessions.split(",") if x][:12]
    cc = _cc(request)
    bump = _bump(request)
    ev = asyncio.Event()
    bump.waiters.add(ev)
    _streams[actor] = _streams.get(actor, 0) + 1

    async def gen():
        nonlocal cursor
        try:
            yield f"retry: 3000\nevent: hello\ndata: {json.dumps({'seq': cc.last_seq(), 'contract': CONTRACT})}\n\n"
            idle = 0.0
            while True:
                if await request.is_disconnected():
                    return
                now_s = _session(request)
                if now_s is None or now_s["projects"] != s["projects"] \
                        or now_s.get("role") != s.get("role"):
                    # ended, or its projects changed (v0.181.317): the page signs in again
                    yield "event: expired\ndata: {}\n\n"
                    return
                items, last = await asyncio.to_thread(cc.feed, cursor, s["projects"], subs,
                                                      300, _own_only(s))
                if items or last != cursor:
                    cursor = last
                    if items:
                        yield (f"id: {cursor}\nevent: batch\ndata: "
                               f"{json.dumps({'items': items, 'seq': cursor}, default=str)}\n\n")
                        idle = 0.0
                        continue
                ev.clear()
                try:
                    await asyncio.wait_for(ev.wait(), timeout=5)
                except asyncio.TimeoutError:
                    idle += 5
                if idle >= 15:
                    idle = 0.0
                    yield (f"event: heartbeat\ndata: "
                           f"{json.dumps({'server_ts': cc.clock(), 'seq': cursor, 'sources': cc.public_sources(s['projects'])}, default=str)}\n\n")
        finally:
            bump.waiters.discard(ev)
            _streams[actor] = max(0, _streams.get(actor, 1) - 1)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


# --------------------------------------------------------------------------- workstation side

def _client() -> dict:
    return client_auth.current()


def _limited_client(request: Request) -> dict:
    """The caller with `projects` cut to its limit and `owner_limited` set (v0.181.322):
    an admin's key reads as before, a user's key only within its user's projects."""
    from .project_limits import as_client
    return as_client(request.app.state.services)


@router.post("/v1/foundry/telemetry/batch")
@_guard
async def telemetry_batch(request: Request):
    """A batch takes seconds (redaction, then hundreds of writes): it runs on a worker
    thread, one batch at a time and in arrival order, so streams keep flowing meanwhile."""
    b = await _body(request)
    cc, client = _cc(request), _limited_client(request)
    async with _ingest_lock():
        return await asyncio.to_thread(cc.ingest, b, client)


_INGEST_LOCK: dict = {}


def _ingest_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()                 # one lock per event loop (tests make several)
    lock = _INGEST_LOCK.get(loop)
    if lock is None:
        _INGEST_LOCK.clear()
        lock = _INGEST_LOCK[loop] = asyncio.Lock()
    return lock


def _relay_only(c: dict) -> bool:
    """A key admitted on the client relay routes by its operator scope alone
    (no telemetry/orchestration): it may act as a Foundry Client, nothing else."""
    return not ({"telemetry", "orchestration", "admin"} & set(c.get("scopes") or []))


def _told(b: dict, c: dict) -> list:
    """The projects a heartbeat names that this key may act for."""
    from .project_limits import allowed
    named = b.get("projects")
    return [p for p in named[:50] if isinstance(p, str) and allowed(None, p, c)] if isinstance(named, list) else []


@router.post("/v1/foundry/telemetry/heartbeat")
@_guard
async def telemetry_heartbeat(request: Request):
    b = await _body(request)
    c = _limited_client(request)
    if _relay_only(c) and ((b.get("source") or {}).get("kind") != "client"):
        raise ControlError("an operator key may heart-beat as a Foundry Client (source.kind client) "
                           "only", "forbidden", 403)
    if c.get("owner_limited") and (b.get("source") or {}).get("kind") == "client":
        raise ControlError("a user's key never reports as the Foundry Client", "forbidden", 403)
    # v0.181.354 (fix R354-3): how this source reached the router (the socket's own scheme and
    # peer, or a trusted proxy's word): a Windows slot's move to another user reads it
    from .slot_pool import transport_facts
    out = _cc(request).heartbeat(b, c, transport=transport_facts(request))
    if (b.get("source") or {}).get("kind") == "coordinator" and isinstance(b.get("pushes"), dict):
        from . import git_repos                # v0.181.371: the LAN copy syncs after a push
        git_repos.note_pushes(request.app.state.services, b["pushes"],
                              c.get("projects") or [])
    if (b.get("source") or {}).get("kind") == "coordinator":
        from . import owner_jobs               # v0.181.434: a big job of the watching Owner wants to read
        try:
            jobs = await asyncio.to_thread(owner_jobs.hint, request.app.state.services, _told(b, c))
        except Exception:                                        # noqa: BLE001 (it never costs a heartbeat)
            logging.getLogger(__name__).exception("the big jobs of the watching Owner could not be asked for")
            jobs = []
        if jobs:
            out = {**out, "owner_jobs": jobs}
    if (b.get("source") or {}).get("kind") == "client" and isinstance(b.get("router_watch"), dict):
        # v0.181.407: the workstation tells the owner when this router is down, through the same
        # ntfy with a write token of its own. Only a key that may act as the Foundry Client gets it
        from .ui.alerts_routes import PLACE_WHY, client_place, may_have_place, place_held
        svc = request.app.state.services
        place = await asyncio.to_thread(client_place, svc, b["router_watch"]) \
            if may_have_place(svc, c) else None
        if place and place.get("token") and place_held(svc, c):
            out = {**out, "alert_place_why": PLACE_WHY}
        elif place is not None:
            out = {**out, "alert_place": place}
    return out


@router.post("/v1/foundry/control/claim")
@_guard
async def control_claim(request: Request):
    b = await _body(request)
    c = _limited_client(request)
    if str(b.get("source_kind") or "") == "client":
        if c.get("owner_limited"):
            raise ControlError("a user's key never claims the Foundry Client's stack actions",
                               "forbidden", 403)
        # the Foundry Client: stack actions only (control_center.claim_client);
        # an operator, orchestration or admin key may claim them
        if not {"operator", "orchestration", "admin"} & set(c.get("scopes") or []):
            raise ControlError("claiming stack actions needs the operator or orchestration scope",
                               "forbidden", 403)
        return {"actions": _cc(request).claim_client(str(b.get("source_id") or ""),
                                                     int(b.get("limit") or 20),
                                                     client_id=str(c.get("client_id") or ""))}
    if not {"orchestration", "admin"} & set(c.get("scopes") or []):
        raise ControlError("claiming operator actions needs the orchestration scope", "forbidden", 403)
    projects = [str(p) for p in (b.get("projects") or [])][:50]
    if c.get("owner_limited") and not _cc(request)._own_source(str(b.get("source_id") or ""), c):
        raise ControlError("that source reports for another client key", "forbidden", 403)
    # v0.181.324: a user's coordinator never takes the slot pool's orders (a release it
    # answered would move a slot its admin's coordinator still uses)
    from .control_center import SLOT_POOL_ACTIONS
    return {"actions": _cc(request).claim(str(b.get("source_id") or ""), projects,
                                          c.get("projects") or [], int(b.get("limit") or 20),
                                          exclude=SLOT_POOL_ACTIONS if c.get("owner_limited")
                                          else (), client_id=str(c.get("client_id") or ""))}


@router.post("/v1/foundry/control/actions/{action_id}/status")
@_guard
async def control_status(request: Request, action_id: str):
    b = await _body(request)
    c = _limited_client(request)
    cc = _cc(request)
    if c.get("owner_limited"):
        # v0.181.322: a user's key reports only its projects' actions, from its own source
        from .control_center import CLIENT_ACTIONS, SLOT_POOL_ACTIONS
        a = cc.action_view(action_id, with_log=False)
        if not a or a["kind"] in CLIENT_ACTIONS or a["kind"] in SLOT_POOL_ACTIONS or \
                str(a.get("project_id") or "") not in (c.get("projects") or []):
            raise ControlError("no such action for this key", "not_found", 404)
        if not cc._own_source(str(b.get("source_id") or ""), c):
            raise ControlError("that source reports for another client key", "forbidden", 403)
    if _relay_only(c):
        from .control_center import CLIENT_ACTIONS, TALK_CLIENT_ACTIONS
        a = cc.action_view(action_id, with_log=False)
        if not a or a["kind"] not in CLIENT_ACTIONS + TALK_CLIENT_ACTIONS:
            raise ControlError("an operator key reports stack actions only", "forbidden", 403)
    elif not {"orchestration", "admin"} & set(c.get("scopes") or []):
        raise ControlError("reporting operator actions needs the orchestration scope", "forbidden",
                           403)
    return cc.report(action_id, str(b.get("source_id") or ""), str(b.get("status") or ""),
                     str(b.get("detail") or ""), b.get("result") if isinstance(
                         b.get("result"), dict) else None, client_id=str(c.get("client_id") or ""))
