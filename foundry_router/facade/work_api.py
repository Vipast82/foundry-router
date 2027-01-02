"""Work-binding API for a development coordinator (orchestration.py).

Needs a client key with the `orchestration` scope (or `admin`):
  POST /v1/foundry/work/sessions            bind a coding session to project/task/run/role
  POST /v1/foundry/work/sessions/{id}/end   the session is finished (outcome)
  GET  /v1/foundry/work/sessions/{id}       its binding (or 404)
  PUT  /v1/foundry/work/tasks/{project}/{task}   the coordinator's latest task state
  POST /v1/foundry/work/events              lifecycle events (event_id dedupes resends)
  GET  /v1/foundry/work/usage?project=&task=&run=&session=   measured usage
  GET  /v1/foundry/work/denials?session=&since=   Foundry refusals for a session
  GET  /v1/foundry/work/sessions/{id}/served   models/backends that served it (ledger)
  GET  /v1/foundry/personas/{name}/routes      a persona's route chain + client grant

The admin UI reads GET /admin/api/work (ui/routes.py).

v0.181.322: a key given to a user who is not an admin acts only on that user's projects
(project_limits): a session, task, run or event of another project is refused, answered as
unknown or left out, and the training routes, quota state and other clients' persona grants
(they act on the whole router) refuse it. An admin key limited to projects keeps to its list on
the work routes in the same way, and the training routes refuse it (v0.181.429); with the
orchestration scope too it may run a coordinator, so it reads and posts its projects' training data.
"""

from __future__ import annotations

import time
from typing import Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .. import client_auth, key_projects
from .. import project_limits as PL
from ..jsonfit import dumps_fit
from ..orchestration import WorkError

router = APIRouter()


def _work(request: Request):
    return request.app.state.services.work


def _bad(e: Exception, status: int = 400):
    return JSONResponse({"error": str(e), "code": "invalid_work_binding"}, status_code=status)


def _svc(request: Request):
    return request.app.state.services


def _not_yours(what: str) -> JSONResponse:
    return PL.forbidden(f"{what} belongs to a project this client key can't act on")


def _users(request: Request) -> bool:
    """Is the caller a user's key, or a key with the admin scope limited to projects? The checks
    here are for those two only."""
    return PL.held_admin() or PL.held_coordinator() or PL.owner_limited(_svc(request))


def _no_training(request: Request):
    """The refusal of the training routes, for the same two (None: go on)."""
    if PL.held_admin():
        return PL.forbidden("training data is the whole router's: it needs a coordinator's key, or an "
                            "admin key that is not limited to projects", "limited_to_projects")
    return PL.refuse_users_key(_svc(request), "training data")


def _only(svc) -> Optional[list]:
    """The projects the training routes keep this key to (admin and orchestration, and a list); None:
    they work as for a coordinator."""
    if not PL.held_coordinator():
        return None
    cur = client_auth.current()
    return [*cur["projects"], *key_projects.noted(svc, str(cur.get("client_id") or ""))]


def _may(svc, project) -> bool:
    """May one of _users() act on this project?"""
    return PL.allowed(svc, project) or (bool(project) and str(project) in (_only(svc) or []))


def _not_listed(svc, project) -> Optional[JSONResponse]:
    """For such a key: why a post about this project is refused (None: it is one of its own)."""
    only = _only(svc)
    if only is None or str(project or "") in only:
        return None
    why = key_projects.ended(svc, str(client_auth.current().get("client_id") or ""), [str(project or "")])
    return PL.forbidden(why or f"this key is limited to projects, and {str(project or '')[:80] or 'a post without a project'} "
                        "is not one of them: add it to the key on Access → Clients & Keys")


def _session_ok(request: Request, session_id: str) -> bool:
    """May the key act on this session? One of _users(): only a known session of its projects."""
    svc = _svc(request)
    if not _users(request):
        return True
    p = PL.project_of_session(svc.db, session_id)
    return p is not None and _may(svc, p)


def _unknown_session() -> JSONResponse:
    # the same answer whether the session exists in another project or not at all
    return JSONResponse({"error": "unknown session", "code": "not_found"}, status_code=404)


@router.post("/v1/foundry/work/sessions")
async def bind_session(request: Request):
    try:
        data = await request.json()
        d = data if isinstance(data, dict) else {}
        svc = _svc(request)
        if _users(request):
            want = str(d.get("project_id") or "")
            if not _may(svc, want):
                return _not_listed(svc, want) or _not_yours(f"project {want or '(none)'}")
            have = PL.project_of_session(svc.db, str(d.get("session_id") or ""))
            if have is not None and not _may(svc, have):
                return _unknown_session()
            par = str(d.get("parent_session_id") or "")
            if par:
                pp = PL.project_of_session(svc.db, par)
                # (a coordinator names a parent whose own binding failed)
                if not (pp is None and PL.held_coordinator()) and (pp is None or not _may(svc, pp)):
                    return _unknown_session()
            if isinstance(d.get("meta"), dict) and d["meta"].get("pinned_route") and PL.owner_limited(svc):
                # a pinned route skips the helper admission a user's key is refused
                return PL.forbidden("a user's key does not pin a route", "router_wide")
        rec = _work(request).bind(d, client_id=client_auth.current().get("client_id") or "")
    except (WorkError, ValueError) as e:
        return _bad(e, 409 if "bound to project" in str(e) else 400)
    meta = (data or {}).get("meta") if isinstance(data, dict) else None
    if isinstance(meta, dict) and meta.get("agent_lease"):
        # v0.181.310: the agent lease this session serves is freed when the session ends
        try:
            from ..agent_guard import link
            link(request.app.state.services.db, str(meta["agent_lease"])[:64],
                 str(rec.get("session_id") or ""), str(rec.get("project_id") or ""))
        except Exception:                                        # noqa: BLE001
            pass
    return {"ok": True, "binding": rec}


@router.post("/v1/foundry/work/sessions/{session_id}/end")
async def end_session(session_id: str, request: Request):
    try:
        body = await request.json()
    except ValueError:
        body = {}
    if not _session_ok(request, session_id):
        if PL.held_coordinator():           # as for a session nobody bound
            return {"ok": True, "ended": False}
        return _unknown_session()
    try:
        ended = _work(request).end(session_id, (body or {}).get("outcome") or "")
    except WorkError as e:
        return _bad(e)
    from ..agent_guard import release_for_session
    release_for_session(request.app.state.services.db, session_id)
    return {"ok": True, "ended": ended}


@router.get("/v1/foundry/work/sessions/{session_id}")
async def get_session(session_id: str, request: Request):
    rows = request.app.state.services.db.query(
        "SELECT * FROM work_sessions WHERE session_id=?", (session_id,))
    if not rows:
        return JSONResponse({"error": "unknown session", "code": "not_found"}, status_code=404)
    if _users(request) and not _may(_svc(request), str(rows[0].get("project_id") or "")):
        return _unknown_session()
    return {"binding": dict(rows[0])}


def _project_allowed(project_id: str, svc=None) -> bool:
    """A key restricted to some projects (its own list, or its owner's) sees only those."""
    return PL.allowed(svc, project_id) if PL.limit(svc) is not None else True


@router.get("/v1/foundry/work/sessions/{session_id}/served")
async def session_served(session_id: str, request: Request):
    """Which models and backends served (or were reached for) a session's
    calls, from the budget ledger, oldest first, so a coordinator can verify a
    session ran only on the route it expected. Every row except a denial
    counts once it names a model: settled calls, errored calls (the backend
    was reached) and calls still in flight (`pending`, ledger status
    reserved; wait until it is 0 before trusting the answer). An unknown
    session is an empty result, not an error. A key restricted to projects
    sees only sessions bound to one of them."""
    db = request.app.state.services.db
    b = db.query_one("SELECT project_id FROM work_sessions WHERE session_id=?", (session_id,))
    project = (b or {}).get("project_id") or ""
    empty = {"session_id": session_id, "project_id": project, "calls": 0, "served_models": [],
             "backends": [], "routes": [], "errors": 0, "denied": 0, "pending": 0,
             "settled": 0, "last_ts": None}
    pw, pa = "", ()
    if PL.owner_limited(request.app.state.services):
        # a user's key: another project's session reads exactly like an unknown one
        if not b or not PL.allowed(request.app.state.services, project):
            return {**empty, "project_id": ""}
        pw, pa = " AND project_id=?", (project,)
    elif PL.limit(request.app.state.services) is not None:
        if not b:
            return empty                 # unbound: nothing a restricted key may see
        if not _project_allowed(project, request.app.state.services):
            return JSONResponse({"error": f"session {session_id} belongs to a project this "
                                          f"client key can't see", "code": "project_forbidden"},
                                status_code=403)
    rows = db.query(f"SELECT ts, backend, model, status FROM usage_events WHERE session_id=?{pw} "
                    "ORDER BY ts, id", (session_id, *pa))
    out = dict(empty)
    models, backends, routes = [], [], []
    for r in rows:
        st = r["status"] or ""
        if st == "denied":
            out["denied"] += 1
            continue
        if st == "error":
            out["errors"] += 1
        elif st == "reserved":
            out["pending"] += 1
        elif st == "settled":
            out["settled"] += 1
        if not (r["model"] or r["backend"]):
            continue
        out["calls"] += 1
        out["last_ts"] = r["ts"]
        m, be = r["model"] or "", r["backend"] or ""
        if m and m not in models:
            models.append(m)
        if be and be not in backends:
            backends.append(be)
        if (be or m) and {"backend": be, "model": m} not in routes:
            routes.append({"backend": be, "model": m})
    out.update(served_models=models, backends=backends, routes=routes)
    return out


def _route_source(svc, backend: str) -> str:
    """What kind of backend a route is on, from config only (no quota read):
    subscription | metered | local | unknown."""
    s = (getattr(svc.pool, "backends", None) or {}).get(backend)
    if s is None:
        return "unknown"
    cfg = s.config
    from ..budget import is_paid
    if cfg.type == "anthropic-compatible" or cfg.effective_flavor == "cliproxyapi"             or cfg.is_subscription:
        return "subscription"
    return "metered" if is_paid(cfg) else "local"


def _may_inspect_client(svc, client: str) -> bool:
    """May the caller see another client's persona grant? An admin key or an
    unrestricted (no `projects`) key: yes. A project-restricted key: only for
    a configured client that is unrestricted or shares one of its projects
    (an unknown client is refused, so existence isn't revealed either)."""
    me = client_auth.current()
    if "admin" in (me.get("scopes") or []) and not client_auth.limited_admin(me):
        return True
    mine = set(me.get("projects") or [])
    if not mine:
        return True
    c = next((c for c in svc.config_store.config.clients or [] if c.name == client), None)
    if c is None:
        return False
    theirs = set(getattr(c, "projects", None) or [])
    return not theirs or bool(mine & theirs)


@router.get("/v1/foundry/personas/{name}/routes")
async def persona_route_info(name: str, request: Request, client: str = ""):
    """A persona's reachable route chain and whether a client may use it, for
    a coordinator's readiness check. A missing, disabled or ungranted persona
    is reported (exists/enabled/client_allowed false + reason), never a 404.
    `client` names another configured client to check the grant for (default:
    the calling key): allowed for an admin-scoped key, an unrestricted
    caller, or a project-restricted caller asking about a client that serves
    one of its projects; anything else is 403 (no probing of other projects'
    clients). Config only: no quota read, no model call, no secrets.
    A user's key (v0.181.322) asks only about personas granted to it by name, and never
    about another client."""
    svc = request.app.state.services
    if PL.owner_limited(svc):
        grant = list(client_auth.current().get("personas") or [])
        if client or not (name in grant or name.split(":")[0] in grant):
            return PL.forbidden("a user's key asks only about personas given to it by name",
                                "persona_forbidden")
    if client and not _may_inspect_client(svc, client):
        return JSONResponse({"error": f"this client key may not inspect client {client!r}",
                             "code": "client_forbidden"}, status_code=403)
    p = svc.personas.get(name)
    res = {"name": name, "exists": p is not None, "enabled": bool(p and p.get("enabled")),
           "strict": False, "routes": [], "client_allowed": False, "client": "", "reason": ""}
    if p is not None:
        # v0.181.388: the window and output cap a session of this persona runs with (what
        # /api/show and /v1/models say), so a coordinator can keep its coding client's
        # config in step with the router
        # Only where the figure is the persona's own: a strict persona (the lowest window of
        # its whole chain, from the registry) or one with a context window set. For any other
        # persona the window is the largest among the models reachable right now, which moves
        # when a backend goes away and comes back; a config file must not follow that.
        try:
            from .ollama_api import persona_meta
            m = persona_meta(svc, p)
            fixed = bool(m.get("strict")) or int(p.get("context_window") or 0) > 0
            res["limits"] = ({"context": m.get("context_length"),
                              "output": m.get("max_output_tokens")} if fixed else None)
        except Exception:                                         # noqa: BLE001
            res["limits"] = None
    if client:
        c = next((c for c in svc.config_store.config.clients or [] if c.name == client), None)
        res["client"] = client
        if c is None or not c.enabled:
            allowed, why = False, f"client {client!r} is not configured or disabled"
        else:
            grant = list(c.personas or [])
            allowed = not grant or name in grant or name.split(":")[0] in grant
            why = "" if allowed else f"persona not granted to client {client!r}"
    else:
        res["client"] = client_auth.current().get("client_id") or ""
        allowed = client_auth.persona_allowed(name)
        why = "" if allowed else "persona not granted to the calling client key"
    res["client_allowed"] = bool(allowed)
    if p is None:
        res["reason"] = f"persona {name!r} does not exist"
        return res
    res["name"] = p.get("virtual_name") or name
    from .ollama_api import is_strict
    from ..quota_gate import persona_routes
    from ..brain.agent import _model_has_vision
    res["strict"] = is_strict(p)
    for be, m in persona_routes(svc, p):
        try:
            vision = bool(_model_has_vision(svc.registry, m))
        except Exception:                                        # noqa: BLE001
            vision = None
        res["routes"].append({"backend": be, "model": m, "source": _route_source(svc, be),
                              "vision": vision})
    reasons = []
    if not res["enabled"]:
        reasons.append("persona is disabled")
    if why:
        reasons.append(why)
    if not res["routes"]:
        reasons.append("no reachable route" + (" (strict routing refuses)" if res["strict"]
                                               else ""))
    if not res["strict"]:
        reasons.append("flexible routing: routes are candidates, not a fixed chain")
    res["reason"] = "; ".join(reasons) or "ready"
    return res


@router.put("/v1/foundry/work/tasks/{project_id}/{task_id}")
async def put_task(project_id: str, task_id: str, request: Request):
    if _users(request) and not _may(_svc(request), project_id):
        return _not_listed(_svc(request), project_id) or _not_yours(f"project {project_id}")
    try:
        data = await request.json()
        return {"ok": True, **_work(request).put_task(project_id, task_id,
                                                         data if isinstance(data, dict) else {})}
    except (WorkError, ValueError) as e:
        return _bad(e)


@router.post("/v1/foundry/work/events")
async def add_events(request: Request):
    try:
        data = await request.json()
    except ValueError as e:
        return _bad(e)
    events = data.get("events") if isinstance(data, dict) else data
    events = events if isinstance(events, list) else []
    svc = _svc(request)
    skipped = 0
    if _users(request):
        keep = []
        for e in events[:200]:
            ok = isinstance(e, dict) and _may(svc, str(e.get("project_id") or ""))
            if ok and e.get("session_id"):
                sp = PL.project_of_session(svc.db, str(e["session_id"]))
                ok = sp is None or sp == str(e.get("project_id") or "")
            if ok:
                keep.append(e)
            else:
                skipped += 1
        events = keep
    out = {"ok": True, "recorded": _work(request).add_events(events)}
    if skipped:
        out["skipped_project_not_allowed"] = skipped
    return out


@router.get("/v1/foundry/work/usage")
async def usage(request: Request, project: str = "", task: str = "", run: str = "",
                session: str = ""):
    if not (project or task or run or session):
        return _bad(ValueError("give at least one of project, task, run, session"))
    svc = _svc(request)
    if _users(request):
        # a user's key names a project of its own, or a session or run of one, and reads
        # only that project's rows (a run id another project also used is cut to its own)
        if project and not _may(svc, project):
            return _not_yours(f"project {project}")
        if session:
            if not _session_ok(request, session):
                return _unknown_session()
            sp = PL.project_of_session(svc.db, session)
            if project and sp != project:
                return _unknown_session()
            project = sp
        if run:
            rp = PL.project_of_run(svc.db, run)
            if rp is None or not _may(svc, rp) or (project and rp != project):
                return _not_yours(f"run {run}")
            project = rp
        if not project:
            return _bad(ValueError(("a user's" if PL.owner_limited(svc) else "this") + " key names the project too"))
    return _work(request).usage(project, task, run, session)




@router.get("/v1/foundry/usage-hold")
async def usage_hold(request: Request, persona: str = "", project: str = "", task: str = "",
                     session: str = ""):
    """May a session of this persona start or go on now (v0.181.403)? {hold, reason, since, next}:
    hold = Claude or ChatGPT is stopped (usage_stop.py), the persona's first route is one of its
    models and no later one of its list can take the work now. When one can, hold is false and
    `next` names it: {backend, model, local} (usage_next.py). With `project` and `task` the place that
    sprint has itself is not counted, and with `session` `on` says which model that session was
    passed on to (v0.181.419). Without a persona: is anything stopped? It only reads: a call can
    still be told to wait. A
    coordinator asks before a sprint, a review, a close-out and the Lead, and before it goes on
    with a stopped session. The reason names no figure: it reaches a sprint's row, which a user
    may see."""
    g = request.app.state.services.usage_guard
    if not persona:
        return g.hold_any()
    from ..user_access import ask_for
    ask_for(project)                       # v0.181.426: what that project's owner may reach
    from ..usage_next import work_of
    return await g.hold_or_next(persona, work_of(project, task, ""), session)


@router.get("/v1/foundry/helpers/admission")
async def helper_admission(request: Request, persona: str = "", backend: str = "",
                           model: str = "", vision: bool = False, purpose: str = "",
                           models: str = "", project: str = ""):
    """Would optional helper work be admitted right now? For a coordinator
    deciding whether to dispatch a helper unit: quota sources only, except one
    tiny refresh probe started IN THE BACKGROUND when a reading merely went
    stale while idle and the backend is not verified serving (bounded per
    backend by refresh_probe_min_interval_seconds); this call never waits on it. A persona is checked on each reachable route of its chain (the call
    gate re-checks every fallback when it actually runs).

    The first route decides. Only when it is not admitted (UNKNOWN / DEFER)
    may a LATER route of a strict persona's reachable chain be admitted
    instead, and only one that is ADMIT itself, not local, has a free helper
    stream, can see images when the helper needs them (vision=1 or a
    visual purpose) and is in `models` (the coordinator's approved models,
    comma-separated) when given. With `project` only what that project's owner may
    reach counts (v0.181.426). That answer is PINNED: {route, pinned: true};
    the coordinator binds the session with meta.pinned_route, Foundry then
    serves that session only on that route and refuses (optional_deferred),
    never re-routes, once it is no longer admitted. When the first route is
    admitted nothing is pinned (route = the first route, pinned: false): the
    chain and its call-time gating per route stay exactly as before."""
    refused = PL.refuse_users_key(request.app.state.services, "the helper admission check")
    if refused is not None:
        return refused
    svc = request.app.state.services
    from ..user_access import ask_for, gate as access_gate
    ask_for(project)
    gate = svc.quota_gate
    routes = []
    p = None
    if persona:
        p = svc.personas.get(persona)
        if p is None or not p.get("enabled"):
            return JSONResponse({"admit": False, "state": "blocked",
                                 "reason": f"persona {persona!r} missing or disabled"}, status_code=200)
        from ..quota_gate import persona_routes
        routes = persona_routes(svc, p)
        if not routes:
            return {"admit": False, "state": "blocked", "persona": persona, "routes": [],
                    "reason": "no reachable route for this persona (strict routing refuses)"}
    elif backend and model:
        routes = [(backend, model)]
    else:
        return _bad(ValueError("give persona, or backend and model"))
    out = []
    from ..brain.agent import _model_has_vision
    from ..quota_gate import ADMIT, DEFER, UNKNOWN
    for i, (be, m) in enumerate(routes):
        # the first route decides admission: refresh a reading that only went
        # stale while idle (one tiny probe) instead of answering UNKNOWN
        d = dict(await (gate.evaluate_fresh(be, m, wait=False) if i == 0 else gate.evaluate(be, m)))
        # image modality per route, from the model registry (capabilities/tags):
        # a coordinator sending images refuses any route without it
        try:
            d["vision"] = bool(_model_has_vision(svc.registry, m))
        except Exception:                                        # noqa: BLE001
            d["vision"] = None
        # the cutoff a sprint's own (non-optional) calls are held to on this backend:
        # `cutoff_pct` above is the lower one for optional helper work. A coordinator
        # that wants to know whether the route can serve a sprint compares the windows
        # with this one (foundry_coordinator/modelwatch.py).
        try:
            from ..guardrails import effective_cutoff
            d["primary_cutoff_pct"] = (None if d.get("source") == "local" else
                                       float(effective_cutoff(svc.config_store.config, be)))
        except Exception:                                        # noqa: BLE001
            d["primary_cutoff_pct"] = None
        out.append(d)
    streams = {b["backend"]: b for b in svc.ledger.backend_streams()}

    def _free(be: str):
        st = streams.get(be) or {}
        allowed = st.get("streams_allowed")
        return None if allowed is None else max(0, allowed - len(st.get("active") or []))
    first = out[0]
    free = _free(first["backend"])
    pol = svc.config_store.config.helper_policy
    admit = pol.optional_enabled and first["state"] == "admit" and (free is None or free > 0)
    reason = ("optional coding helpers are turned off" if not pol.optional_enabled else
              first["reason"] if first["state"] != "admit" else
              "no free helper stream on " + first["backend"] if free == 0 else first["reason"])
    res = {"admit": admit, "state": first["state"] if pol.optional_enabled else "blocked",
           "reason": reason, "persona": persona, "backend": first["backend"],
           "model": first["model"], "next_eligible": first.get("next_eligible"),
           "streams_free": free, "routes": out, "pinned": False,
           "route": {"backend": first["backend"], "model": first["model"]}}
    # v0.181.425: several Claude accounts: the coordinator's figure for Claude is the one of the
    # account this persona would use now, whatever its connection is called
    accounts = svc.usage_guard.accounts()
    if len(accounts) > 1:
        g = access_gate()                  # (not one that belongs to somebody else)
        shut = g.shut() if g is not None else set()
        res["claude_connections"] = [n for x in accounts.values() for n in x["connections"] if n not in shut]
    if pol.optional_enabled:
        # v0.181.403: its provider is stopped. v0.181.419: a later route may be admitted, below
        held = svc.usage_guard._route_hold((first["backend"], first["model"]))
        if held["hold"]:
            res = {**res, "admit": False, "state": DEFER, "usage_hold": True,
                   "next_eligible": None, "reason": held["reason"]}
            if not svc.usage_guard.passes_on():
                return res
            admit, first = False, {**first, "state": DEFER, "reason": held["reason"]}
    if admit or not pol.optional_enabled or first["state"] not in (UNKNOWN, DEFER):
        return res
    from .ollama_api import is_strict
    if p is None or not is_strict(p):
        return res                       # the pin is honoured by strict routing only
    needs_vision = bool(vision) or purpose == "visual_observation"
    approved = {m.strip() for m in (models or "").split(",") if m.strip()}
    skipped = []
    for d in out[1:]:
        name = f"{d['backend']}/{d['model']}"
        why = ("its provider is stopped" if svc.usage_guard._route_hold((d["backend"], d["model"]))["hold"]
               else "not admitted (" + str(d["state"]).upper() + ")" if d["state"] != ADMIT else
               "local backend (held by the primary)" if d.get("source") == "local" else
               "no image input" if needs_vision and d.get("vision") is not True else
               "not in the approved models" if approved and d["model"] not in approved else
               "no free helper stream" if _free(d["backend"]) == 0 else "")
        if why:
            skipped.append(f"{name}: {why}")
            continue
        res.update(admit=True, state=ADMIT, backend=d["backend"], model=d["model"],
                   next_eligible=None, streams_free=_free(d["backend"]), pinned=True, usage_hold=False,
                   route={"backend": d["backend"], "model": d["model"]},
                   first_route={"backend": first["backend"], "model": first["model"],
                                "state": first["state"], "reason": first["reason"]},
                   reason=f"first route {first['backend']} {str(first['state']).upper()} "
                          f"({first['reason']}); fallback {d['backend']} admitted: "
                          f"{d['reason']}")
        return res
    if skipped:
        res["fallbacks_ineligible"] = skipped
    return res


@router.get("/v1/foundry/work/denials")
async def denials(request: Request, session: str = "", run: str = "", since: float = 0):
    """Refusals recorded by the budget ledger, so a coordinator can tell a
    budget/pause stop from a coding failure without parsing transcripts."""
    if not (session or run):
        return _bad(ValueError("give session or run"))
    svc = _svc(request)
    pw, pa = "", ()
    if _users(request):
        p = PL.project_of_session(svc.db, session) if session else PL.project_of_run(svc.db, run)
        if p is None or not _may(svc, p):
            return _unknown_session() if session else _not_yours(f"run {run}")
        pw, pa = " AND project_id=?", (p,)
    col, val = ("session_id", session) if session else ("run_id", run)
    rows = request.app.state.services.db.query(
        f"SELECT ts, persona, backend, model, account, rule, detail FROM usage_events "
        f"WHERE status='denied' AND {col}=?{pw} AND ts >= ? ORDER BY ts DESC LIMIT 50",
        (val, *pa, since or time.time() - 86400))
    return {"denials": [dict(r) for r in rows]}


# -- training-data capture (capture.py) and pipeline status (foundry_training) ---------

@router.get("/v1/foundry/capture/records")
async def capture_records(request: Request, after_id: int = 0, limit: int = 200,
                          project: str = "", backend: str = "", persona: str = "",
                          purpose: str = "", include_users: int = 0):
    """Captured inference records (already redacted), oldest first, after
    `after_id`: the training pipeline's incremental, idempotent source. Each
    row carries `quality` (request outcome, feedback, perf, coordinator labels)
    joined by request id."""
    svc = request.app.state.services
    if PL.owner_limited(svc):
        # v0.181.322: a user's key reads its own projects' records only
        lim = PL.limit(svc) or []
        if not project or project not in lim:
            return PL.forbidden("a user's key reads the records of one of its projects: "
                                "name it (project=)")
    # a key limited to some projects (an enrolled workstation's) reads those projects' records
    only = PL.limit(svc)
    if only is not None and project and project not in only:
        return PL.forbidden("this key's projects do not include that one")
    from ..owners import users_on
    if include_users and users_on(svc):
        # v0.181.338 (D50, Victor: "admin keys only"): while users are on, reading the users'
        # left-out rows too needs a key with the admin scope; the training pipeline's own key
        # reads without them
        from .. import client_auth
        if "admin" not in (client_auth.current().get("scopes") or []):
            return PL.forbidden("include_users=1 needs a key with the admin scope (Access → "
                                "Clients & Keys); without it the records leave out the "
                                "users' rows")
    cap = svc.capture
    if not cap.cfg.enabled and cap._store is None:
        return {"records": [], "enabled": False, "next_after_id": after_id}
    filtered = not PL.owner_limited(svc) and not include_users
    # v0.181.159: read AND turned into JSON on a worker thread. Reading unpacks
    # every record's messages (measured live: the event loop stood still for 5.2 s
    # and 10.1 s), and writing a page of whole conversations as JSON held it for
    # another 0.3 to 0.5 s each time.
    import asyncio
    import json as _json

    from fastapi.responses import Response

    def build():
        users_row, top = None, None
        if filtered:
            # v0.181.326 (D15): the training pipeline's source leaves out users not ticked
            # "include in training exports" (include_users=1 to read them too); v0.181.331
            # (D43): for the time they owned a project or key
            from .. import training_prep
            try:
                top = training_prep.capture_top(svc)       # first: the owners cover these
            except Exception:                                     # noqa: BLE001
                top = None
            try:
                users_row = training_prep.left_out_rows(svc, training_prep.leave_out(svc),
                                                        top)
            except Exception:                                     # noqa: BLE001
                return None
            if users_row is not None and top is None:
                return None

        def before_at(rows):
            # a row captured after this request's snapshot is never skipped: the page stops
            # before it (the next request reads it with a newer snapshot)
            if top is None:
                return rows, False
            for i, r in enumerate(rows):
                if int(r.get("id") or 0) > top:
                    return rows[:i], True
            return rows, False
        rows, stop = before_at(cap.records(after_id, limit, project, backend=backend,
                                           persona=persona, purpose=purpose, db=svc.db,
                                           projects=only))
        nxt = rows[-1]["id"] if rows else after_id      # the cursor moves past left-out rows
        bnd = rows[0]["boundary"] if rows else None
        if users_row is not None:
            kept = [r for r in rows if not users_row(r)]
            pages = 1
            # a page that was all (or mostly) left out reads on, so a reader that stops at
            # an empty page never stops there for good (at most 20 pages per request)
            while rows and not stop and len(kept) < limit and pages < 20:
                rows, stop = before_at(cap.records(nxt, limit, project, backend=backend,
                                                   persona=persona, purpose=purpose, db=svc.db,
                                                   projects=only))
                if not rows:
                    break
                pages += 1
                nxt = rows[-1]["id"]
                kept += [r for r in rows if not users_row(r)]
            rows = kept[:limit]
            if len(kept) > limit:
                nxt = rows[-1]["id"]
        return _json.dumps({"records": rows, "enabled": bool(cap.cfg.enabled),
                            "next_after_id": nxt, "boundary": bnd},
                           ensure_ascii=False, default=str).encode("utf-8")
    body = await asyncio.to_thread(build)
    if body is None:
        return JSONResponse({"error": "the users could not be read, so no records are served "
                                      "(they would hold users' rows)"}, status_code=503)
    return Response(content=body, media_type="application/json")


def _whole_store(source: str = "") -> JSONResponse:
    if source == "claude_code":
        return PL.forbidden("this key is limited to projects, and Claude Code's sessions belong to none of them: "
                            "give the Foundry Client a key with the orchestration scope and no list of projects "
                            "(Secrets, and its name under Settings, Claude Code sessions)", "limited_to_projects")
    return PL.forbidden("this key is limited to projects, and the mirror sends a workstation's whole training "
                        "store: use a key with the orchestration scope and no list of projects "
                        "(FOUNDRY_TRAINING_KEY)", "limited_to_projects")


@router.get("/v1/foundry/training/events/cursor")
async def training_events_cursor(request: Request, source: str = "", sender: str = ""):
    """Where this sender got to last time (v0.181.162). An unknown source answers
    with an empty cursor, which means "send everything you have"."""
    refused = _no_training(request)
    if refused is not None:
        return refused
    if _only(_svc(request)) is not None:
        return _whole_store(source)
    import asyncio

    from .. import training_mirror
    svc = request.app.state.services
    sender = sender or training_mirror.DEFAULT_SENDER
    return await asyncio.to_thread(training_mirror.with_held, svc, source, {
        "source": source, "sender": sender,
        "cursor": training_mirror.cursor(svc, source, sender),
        "waiting": training_mirror.waiting(svc)})


@router.post("/v1/foundry/training/events")
async def training_events(request: Request):
    """Normalized training events from another machine (the workstation's Kilo,
    coordinator and git records): {"source", "cursor", "events": [...]}.

    The router cannot read a workstation's database or checkout, so those records
    are sent here and kept with everything else: the batch is spooled, the
    preparation worker folds it into the prepared store, the nightly dataset is
    built from it and the archive copies it to the NAS. An event that arrives
    twice is ignored (its id comes from the source record), so a sender may
    resend freely."""
    refused = _no_training(request)
    if refused is not None:
        return refused
    if _only(_svc(request)) is not None:
        return _whole_store()
    import asyncio

    from foundry_training.redact import SecretsUnknown

    from .. import training_mirror
    svc = request.app.state.services
    try:
        body = await request.json()
        if not isinstance(body, dict):
            raise ValueError("body must be a JSON object")
        out = await asyncio.to_thread(
            training_mirror.accept, svc, str(body.get("source") or ""),
            body.get("events") or [], str(body.get("cursor") or ""),
            str(body.get("sender") or training_mirror.DEFAULT_SENDER))
    except SecretsUnknown as e:            # v0.181.435: not this batch's fault, so try again later
        return JSONResponse({"error": f"{e}; try later"}, status_code=503, headers={"retry-after": "600"})
    except ValueError as e:
        return _bad(e)
    return {"ok": True, **out}


@router.get("/v1/foundry/training/outcomes")
async def training_outcomes_list(request: Request, after_id: int = 0, limit: int = 500):
    """The coordinator's outcome labels, oldest first after `after_id`: the training
    pipeline ingests them next to the capture records."""
    refused = _no_training(request)
    if refused is not None:
        return refused
    only = _only(_svc(request))
    mine = f" AND project_id IN ({','.join('?' * len(only))})" if only else ""
    rows = request.app.state.services.db.query(
        "SELECT id, ts, request_id, label, source, project_id, task_id, evidence FROM "
        f"training_outcomes WHERE id > ?{mine} ORDER BY id LIMIT ?",
        (after_id, *(only or []), max(1, min(2000, limit))))
    return {"outcomes": rows, "next_after_id": rows[-1]["id"] if rows else after_id}


@router.post("/v1/foundry/training/outcomes")
async def training_outcomes(request: Request):
    """The coordinator's verified outcome for model calls: {label, request_ids |
    (project_id, task_id[, session_ids, run_id, until_ts, roles]), evidence}.
    Label is gate_pass, review_approved or vision_approved (or gate_fail,
    review_changes, vision_changes). It joins the captured calls by request id;
    the training policy tokens router_ok / router_verified read it."""
    refused = _no_training(request)
    if refused is not None:
        return refused
    from .. import training_quality as tq
    try:
        body = await request.json()
        if not isinstance(body, dict):
            raise ValueError("body must be a JSON object")
        refused = _not_listed(_svc(request), body.get("project_id")) or _others_calls(_svc(request), body)
        if refused is not None:
            return refused
        out = tq.add_outcomes(request.app.state.services.db, body,
                              source=client_auth.current().get("client_id") or "")
    except (ValueError, tq.OutcomeError) as e:
        return _bad(e)
    return {"ok": True, **out}


def _others_calls(svc, body: dict) -> Optional[JSONResponse]:
    """For a key kept to its list: the refusal when request ids it names are no calls of its projects."""
    only, ids = _only(svc), sorted({str(x) for x in (body.get("request_ids") or []) if x})
    if only is None:
        return None
    from .. import training_quality as tq
    own = {r["request_id"] for part in tq._chunks(ids) for r in svc.db.query(
        f"SELECT request_id FROM request_log WHERE request_id IN ({','.join('?' * len(part))}) AND "
        f"project_id IN ({','.join('?' * len(only))})", (*part, *only))}
    return None if own >= set(ids) else PL.forbidden(
        "this key is limited to projects, and some of these request ids are no calls of theirs")


@router.get("/v1/foundry/training/grades")
async def training_grades_list(request: Request, after_id: int = 0, limit: int = 500):
    """What became of the sessions of finished sprints, in the order it was taken in, after
    `after_id`: the training pipeline ingests them next to the outcome labels."""
    refused = _no_training(request)
    if refused is not None:
        return refused
    from .. import training_quality as tq
    rows = tq.grades_after(request.app.state.services.db, after_id, max(1, min(2000, limit)), _only(_svc(request)))
    return {"grades": rows, "next_after_id": rows[-1]["id"] if rows else after_id}


@router.post("/v1/foundry/training/grades")
async def training_grades(request: Request):
    """The coordinator's grades of one finished sprint (v0.181.421): {project_id, task_id, rows:
    [{session_id, grade, why, at_once, repaired_by, commits, ...}], files, files_total,
    approved_head}. The newest answer about a session replaces the one before."""
    refused = _no_training(request)
    if refused is not None:
        return refused
    import asyncio

    from .. import training_quality as tq
    try:
        body = await request.json()
        if not isinstance(body, dict):
            raise ValueError("body must be a JSON object")
        if (refused := _not_listed(_svc(request), body.get("project_id"))) is not None:
            return refused
        out = await asyncio.to_thread(tq.add_grades, request.app.state.services.db, body,
                                      client_auth.current().get("client_id") or "")
    except (ValueError, tq.OutcomeError) as e:
        return _bad(e)
    return {"ok": True, **out}


@router.post("/v1/foundry/training/grades/calls")
async def training_grades_calls(request: Request):
    """{project_id, session_ids} -> the sessions whose model calls are in the prepared store."""
    refused = _no_training(request)
    if refused is not None:
        return refused
    import asyncio

    from .. import training_prep
    from .. import training_quality as tq
    svc = request.app.state.services
    try:
        body = await request.json()
        if not isinstance(body, dict) or not isinstance(body.get("session_ids"), list):
            raise ValueError("body needs project_id and session_ids")
    except ValueError as e:
        return _bad(e)
    if (refused := _not_listed(_svc(request), body.get("project_id"))) is not None:
        return refused
    got = await asyncio.to_thread(tq.with_calls, training_prep._dirs(svc)["store"],
                                  str(body.get("project_id") or ""), body["session_ids"])
    if got is None:
        return JSONResponse({"error": "no training store is prepared here yet", "code": "no_store"},
                            status_code=409)
    return {"sessions": got}


_DATASET_ID = __import__("re").compile(r"^[A-Za-z0-9._-]{8,120}$")
MAX_DATASET_BYTES = 200 * 1024 * 1024


@router.post("/v1/foundry/training/datasets/{dataset_id}")
async def put_training_dataset(dataset_id: str, request: Request):
    """A validated fine-tuning dataset from `foundry_training auto`. Stored as
    files under <data>/training/datasets/; every line is re-scanned for
    secrets and refused if anything still looks like one. Train sets only.
    Re-sending the same bytes is a no-op; different bytes under the same id
    are refused."""
    refused = _no_training(request)
    if refused is not None:
        return refused
    import hashlib
    import json as _json
    import asyncio
    import os
    if not _DATASET_ID.match(dataset_id):
        return _bad(ValueError("bad dataset id"))
    try:
        declared = int(request.headers.get("content-length") or 0)
    except ValueError:
        declared = 0
    if declared > MAX_DATASET_BYTES + 1_000_000:          # refuse before reading the body
        return JSONResponse({"error": f"dataset over {MAX_DATASET_BYTES // 2**20} MB",
                             "code": "too_large"}, status_code=413)
    raw = await request.body()
    if len(raw) > MAX_DATASET_BYTES + 1_000_000:
        return JSONResponse({"error": f"dataset over {MAX_DATASET_BYTES // 2**20} MB",
                             "code": "too_large"}, status_code=413)
    try:
        body = _json.loads(raw)
    except ValueError as e:
        return _bad(e)
    m, data = body.get("manifest") or {}, body.get("data")
    if not isinstance(m, dict) or not isinstance(data, str) or m.get("dataset_id") != dataset_id:
        return _bad(ValueError("body needs manifest (with this dataset_id) and data"))
    for p in (m["projects"] if isinstance(m.get("projects"), list) and m["projects"] else [""]):
        if (refused := _not_listed(_svc(request), p)) is not None:
            return refused
    if m.get("purpose") != "train":
        return _bad(ValueError("only train datasets are accepted (evaluation sets stay local)"))
    sha = hashlib.sha256(data.encode()).hexdigest()
    if body.get("sha256") and body["sha256"] != sha:
        return _bad(ValueError("sha256 does not match the data (truncated upload?)"))
    lines = [l for l in data.splitlines() if l.strip()]
    try:
        lines, cleaned = await asyncio.to_thread(_clean_lines, lines)
    except ValueError as e:
        return _bad(e)
    if cleaned:                         # a record is cleaned once more before it is used
        data, m = "\n".join(lines) + "\n", {**m, "lines_cleaned_again": cleaned}
    svc = request.app.state.services
    db = svc.db
    prior = db.query_one("SELECT sha256, path FROM training_datasets WHERE dataset_id=?",
                         (dataset_id,))
    if prior:
        if prior["sha256"] == sha:
            return {"ok": True, "duplicate": True, "path": prior["path"], "examples": len(lines)}
        return JSONResponse({"error": "a different dataset with this id already exists",
                             "code": "conflict"}, status_code=409)
    pid = str((m.get("projects") or ["unknown"])[0] if len(m.get("projects") or []) == 1
              else "multi")
    safe_pid = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in pid)[:80].strip(".")
    safe_pid = safe_pid or "unknown"                      # never "." / ".." as a folder
    base = svc.capture.data_dir / "training" / "datasets" / safe_pid / dataset_id
    base.mkdir(parents=True, exist_ok=True)
    tmp = base / "data.jsonl.tmp"
    tmp.write_text(data if data.endswith("\n") else data + "\n", encoding="utf-8")
    os.replace(tmp, base / "data.jsonl")
    (base / "manifest.json").write_text(_json.dumps(m, indent=2), encoding="utf-8")
    db.execute("INSERT INTO training_datasets (dataset_id, project_id, kind, target, examples, "
               "sha256, bytes, path, manifest, client_id, uploaded_ts) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
               (dataset_id, pid, str(m.get("kind") or ""), str(m.get("target") or ""), len(lines),
                sha, len(data.encode()), str(base), _manifest_for_db(m),
                client_auth.current().get("client_id") or "", time.time()))
    return {"ok": True, "path": str(base), "examples": len(lines)}


def _clean_lines(lines: list) -> tuple:
    """(the lines, those in which a secret still stood cleaned once more; how many these were)"""
    import json as _json
    from foundry_training.redact import Redactor, scan
    out, n = [], 0
    for i, line in enumerate(lines, 1):
        try:
            rec = _json.loads(line)
        except ValueError:
            raise ValueError(f"line {i} is not JSON") from None
        if scan(rec).count:
            line, n = _json.dumps(Redactor().obj(rec)[0], ensure_ascii=False), n + 1
        out.append(line)
    return out, n


# Stored JSON is shrunk to fit, never sliced (jsonfit.py): a sliced JSON string
# does not parse, and one such row made GET /admin/api/training a plain 500.
_EPISODE_KEEP = ("episode_id", "project_id", "task_id", "kind", "status", "split", "reasons",
                 "outcome", "sources")
_STATUS_KEEP = ("interrupted_runs", "store")


def _manifest_for_db(m: dict) -> str:
    """The manifest copy kept in the database (the full one is manifest.json on
    disk): the episode count is kept even when the episode list is cut."""
    m = dict(m)
    m.setdefault("episode_count", len(m.get("episodes") or []))
    return dumps_fit(m, 200000, keep=("kind", "target", "purpose", "created", "projects",
                                      "validation", "episode_count"))


def _own_status(db, pipeline_id: str, new, only: list) -> dict:
    """What a pipeline reports of `only`'s projects; the others' part stays as it was. (A dataset in
    the report has no project: those of this report are the pipeline's.)"""
    from ..jsonfit import loads_or
    new = new if isinstance(new, dict) else {}
    row = db.query_one("SELECT data FROM training_status WHERE pipeline_id=?", (pipeline_id,))
    old = loads_or(row["data"], None) if row else None
    old = old if isinstance(old, dict) else {}

    def part(d, k, kind):
        return d[k] if isinstance(d.get(k), kind) else kind()
    out = {**new, "projects": {**{k: v for k, v in part(old, "projects", dict).items() if k not in only},
                               **{k: v for k, v in part(new, "projects", dict).items() if k in only}}}
    for k in ("gaps", "datasets"):
        out[k] = [x for d, mine in ((old, False), (new, True)) for x in part(d, k, list)
                  if isinstance(x, dict) and (str(x.get("project_id") or "") in only or (
                      k == "datasets" and not x.get("project_id"))) is mine]
    return out


@router.put("/v1/foundry/training/status/{pipeline_id}")
async def put_training_status(pipeline_id: str, request: Request):
    refused = _no_training(request)
    if refused is not None:
        return refused
    data = await request.json()
    if (only := _only(_svc(request))) is not None:
        data = _own_status(_svc(request).db, pipeline_id[:80], data, only)
    request.app.state.services.db.execute(
        "INSERT INTO training_status (pipeline_id, data, updated_ts) VALUES (?,?,?) "
        "ON CONFLICT(pipeline_id) DO UPDATE SET data=excluded.data, updated_ts=excluded.updated_ts",
        (pipeline_id[:80], dumps_fit(data, 200000, keep=_STATUS_KEEP), time.time()))
    return {"ok": True}


@router.post("/v1/foundry/training/episodes/{pipeline_id}")
async def put_training_episodes(pipeline_id: str, request: Request):
    """Episode summaries (redacted previews only). Re-sending replaces."""
    refused = _no_training(request)
    if refused is not None:
        return refused
    from foundry_training.redact import Redactor, scan
    body = await request.json()
    n = skipped = 0
    db = request.app.state.services.db
    only = _only(_svc(request))
    for e in (body.get("episodes") or [])[:500]:
        if not isinstance(e, dict) or not e.get("episode_id"):
            continue
        if only is not None:
            had = db.query_one("SELECT project_id FROM training_episodes WHERE episode_id=?",
                               (str(e["episode_id"])[:120],))
            if str(e.get("project_id") or "") not in only or (had and had["project_id"] not in only):
                skipped += 1
                continue
        if scan(e).count:              # never store anything that still looks secret
            e = Redactor().obj(e)[0]
        db.execute("INSERT INTO training_episodes (episode_id, pipeline_id, project_id, task_id, "
                   "kind, status, data, updated_ts) VALUES (?,?,?,?,?,?,?,?) ON CONFLICT"
                   "(episode_id) DO UPDATE SET status=excluded.status, data=excluded.data, "
                   "kind=excluded.kind, updated_ts=excluded.updated_ts",
                   (str(e["episode_id"])[:120], pipeline_id[:80], str(e.get("project_id") or ""),
                    str(e.get("task_id") or ""), str(e.get("kind") or ""),
                    str(e.get("status") or ""), dumps_fit(e, 60000, keep=_EPISODE_KEEP),
                    time.time()))
        n += 1
    return {"ok": True, "recorded": n, **({"skipped_project_not_allowed": skipped} if skipped else {})}
