"""Access -> Users: what a user may use (v0.181.426; the rules are in user_access.py)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from . import user_access as UA
from . import user_limits as UL
from .claude_accounts import key_of

router = APIRouter()
LIMITS = ("max_calls_day", "max_tokens_day", "max_usd_day", "max_usd_month")
GRANT = {"user", "connection", "count", "models", *LIMITS}
BELONGS = {"connection", "belongs_to"}


class AccessError(Exception):
    def __init__(self, msg: str, code: str = "bad_request", status: int = 400):
        super().__init__(msg)
        self.code, self.status = code, status


def _svc(request: Request):
    return request.app.state.services


def _connection(svc, name: Any):
    b = next((b for b in svc.config_store.config.backend_pool.internal.backends if b.name == name), None)
    if b is None:
        raise AccessError(f"no connection named {str(name)[:60]!r} (Backends)", "unknown_connection", 404)
    return b


def _models(svc, b: Any) -> list:
    st = (getattr(svc.pool, "backends", None) or {}).get(b.name)
    return sorted({*(getattr(st, "models", None) or []), *(b.models or [])})


def kind_of(b: Any) -> str:
    from .connections import is_plan, per_use
    return "subscription" if is_plan(b) else "per_use" if per_use(b) else "local"


def user_view(svc, user: str) -> dict:
    """One user's page: every connection with what was given, and which personas can run."""
    cfg = svc.config_store.config
    c, backends, g = cfg.agent_leases, cfg.backend_pool.internal.backends, UA._as(svc, user)
    rows = []
    for b in backends:
        who, given = UA.belongs(svc, b), UA.user_rows(c, backends, b, user)
        own = next((a for a, how in given if how == "own"), None)
        why = g.why(b)
        kind, names = kind_of(b), _models(svc, b)
        if not why and names and all(shut := [g.why(b, m) for m in names]):
            why = shut[0]                                # given, and yet none of its models can be used
        agents = UL.agents_of(svc, user, key_of(b))
        rows.append({
            "connection": b.name, "kind": kind, "enabled": bool(b.enabled), "personal": bool(who) and who == user,
            "open": not why, "why": why, "may_give": not who and kind != "subscription",
            "note": UA.SUBSCRIPTION if kind == "subscription" and who != user else "",
            "groups": [how for _a, how in given if how != "own"],
            "row": None if own is None else {k: getattr(own, k) for k in ("count", "models", *LIMITS)},
            # the number of agents that holds, and the group made by hand it comes from
            "agents": agents["count"], "agents_from": agents["group"], "used": UL.show(svc, user, key_of(b)),
            "models": names, "unpriced": [] if kind != "per_use" else [m for m in names if not UL.priced(svc, b, m)]})
    personas = [{"name": p["virtual_name"], "can": UA.persona_open(svc, p, g)
                 and not str(p.get("agent_backend") or "")}
                for p in svc.personas.list(enabled_only=True) if (p.get("kind") or "chat") != "media"]
    return {"user": user, "connections": rows, "personas": personas}


def view(svc) -> dict:
    from .owners import users_on
    said = {b.name: UA.belongs(svc, b) for b in svc.config_store.config.backend_pool.internal.backends}
    admins = [r["name"] for r in svc.db.query("SELECT name FROM users WHERE role='admin' AND enabled=1 ORDER BY name")]
    return {"users_on": users_on(svc), "sentence": UA.SUBSCRIPTION, "admins": admins,
            "users": [{**p, **user_view(svc, p["name"])} for p in UA.people(svc)],
            "belongs": {n: ("nobody: its user was deleted" if o == UA.GONE else o) for n, o in said.items() if o},
            "ownerless": UA.ownerless(svc)}


@router.get("/admin/api/user-access")
async def get_view(request: Request):
    """What every user may use, connection by connection, and the keys nobody was given."""
    return await run_in_threadpool(view, _svc(request))


@router.get("/admin/api/user-access/before")
async def get_before(request: Request):
    """What closes when users are switched on: {users, without_key (the last 7 days), since (the first
    request the router still knows), ownerless}."""
    svc = _svc(request)

    def read():
        from .users import keyless_seen
        first = svc.db.query_one("SELECT MIN(ts) AS t FROM request_log") or {}
        return {"users": UA.loses(svc), "without_key": keyless_seen(svc), "since": first.get("t"),
                "without_key_gets": UA.WITHOUT_KEY,
                "ownerless": UA.ownerless(svc)}
    return await run_in_threadpool(read)


def try_it(svc, user: str, persona: str) -> dict:
    """What a call of this user to this persona would find. Nothing is sent to a model."""
    p = next((p for p in svc.personas.list(enabled_only=True) if p["virtual_name"] == persona), None)
    if p is None:
        raise AccessError(f"no persona named {persona[:60]!r}", "unknown_persona", 404)
    g, rows = UA._as(svc, _check_user(svc, user)), []
    if str(p.get("agent_backend") or ""):
        return {"user": user, "persona": persona, "answers": False, "routes": [],
                "why": "it answers through an agent, and that is the admins'"}
    for b, model, why in UA.persona_routes(svc, p, g):
        full = "" if why else next((x for x in UL.show(svc, user, key_of(b)) if x["used"] >= x["most"]), "")
        rows.append({"connection": b.name, "model": model, "open": not why and not full, "why": why or (
            f"the limit is reached: {full['limit'].replace('_', ' ')}" if full else "")})
    rows.sort(key=lambda r: not r["open"])
    return {"user": user, "persona": persona, "answers": any(r["open"] for r in rows), "routes": rows[:200],
            "why": "" if rows else "no connection has a model of this persona now"}


@router.get("/admin/api/user-access/try")
async def get_try(request: Request, user: str = "", persona: str = ""):
    """Would this persona answer this user now, and over what? No model is called."""
    try:
        return await run_in_threadpool(try_it, _svc(request), user, persona)
    except AccessError as e:
        return JSONResponse({"error": str(e), "code": e.code}, status_code=e.status)


def _check_user(svc, name: Any) -> str:
    from .owners import nonadmin_user
    if not isinstance(name, str) or not name or not UA.people(svc) or name not in {
            p["name"] for p in UA.people(svc)} or not nonadmin_user(svc, name):
        raise AccessError(f"no user {str(name)[:40]!r} who needs this: an admin may use everything "
                          "that belongs to nobody else (Access → Users)", "unknown_user")
    return name


def give(svc, body: dict, by: str) -> None:
    """Set or take away one user's row for one connection."""
    from . import users as U
    from .config import AgentAssignment
    b = _connection(svc, body.get("connection"))
    with U.store_svc(svc)._wlock:
        user = _check_user(svc, body.get("user"))
        count = body.get("count", 1)
        if type(count) is not int or count < 0:
            raise AccessError("count is a whole number, 0 takes it away", "bad_type")
        row = None
        if count:
            who, kind = UA.belongs(svc, b), kind_of(b)
            if who == user:
                raise AccessError(f"{b.name} belongs to {user} already", "own")
            if who:
                raise AccessError(f"{b.name} belongs to somebody else", "belongs", 409)
            if kind == "subscription":
                raise AccessError(UA.SUBSCRIPTION, "subscription", 409)
            try:
                row = AgentAssignment.model_validate({
                    **{k: v for k, v in body.items() if k != "connection" and v is not None},
                    "count": count, "group": UA.group_of(b), "connection": b.name})
            except ValueError as e:
                raise AccessError(f"invalid: {e}", "invalid") from None
            if kind == "per_use" and not UA.money_limit(row):
                raise AccessError(f"{b.name} is paid per call: set a dollar limit for a day or a month",
                                  "needs_limit")
            if kind == "per_use":
                there = [m for m in _models(svc, b) if UA.fits(row.models, m)] or row.models
                if not any(UL.priced(svc, b, m) for m in there):
                    raise AccessError(f"no price is known for {', '.join(there[:3]) or 'the models of ' + b.name}: "
                                      "a dollar limit cannot be counted without one (Models)", "no_price", 409)
            elif UA.money_limit(row):
                raise AccessError(f"{b.name} is not paid per call: a dollar limit counts nothing there",
                                  "not_paid")

        def mutate(raw):
            al = raw.get("agent_leases") or {}
            rows = [a for a in al.get("assignments") or []
                    if not (a.get("user") == user and a.get("group") == UA.group_of(b))]
            if row is not None:
                rows.append(row.model_dump(exclude_defaults=True))
            raw["agent_leases"] = {**al, "assignments": rows}
        svc.config_store.save(mutate)
    svc.db.log_event("info", "user_access", f"{by}: {user} " + (
        f"may use {b.name}" if count else f"may not use {b.name} any more"))


def assign(svc, body: dict, by: str) -> None:
    """Whose personal connection this is ("" = the admins'). Only an admin who signed in."""
    from . import users as U
    from .owners import users_on
    from .usage_stop import the_owner, who_may
    b = _connection(svc, body.get("connection"))
    if not the_owner():
        raise AccessError(f"whose connection {b.name} is: {who_may(svc.config_store.config)['need']}",
                          who_may(svc.config_store.config)["code"], 403)
    if not users_on(svc):
        raise AccessError("switch users on first (Access → Users)", "users_off", 409)
    with U.store_svc(svc)._wlock:
        user = body.get("belongs_to")
        if user != "":
            from .owners import _users
            if not isinstance(user, str) or user not in _users(svc):
                raise AccessError(f"no user {str(user)[:40]!r} (Access → Users)", "unknown_user")
        keys = UA.same_account(svc, b)
        names = {x.name for x in svc.config_store.config.backend_pool.internal.backends if key_of(x) in keys}
        from .connections import is_plan
        if user and not is_plan(b):
            raise AccessError(f"{b.name} is no subscription: only a subscription can belong to one user. Give it "
                              "with limits instead", "no_subscription", 409)

        def mutate(raw):
            for x in ((raw.get("backend_pool") or {}).get("internal") or {}).get("backends") or []:
                if x.get("name") in names:
                    x.pop("belongs_to", None)
                    if user:
                        x["belongs_to"] = user
        if user:                                     # closed to everybody else before it opens
            UA.set_belongs(svc, b, user, by)
        svc.config_store.save(mutate)
        if not user:
            UA.set_belongs(svc, b, "", by)
    svc.db.log_event("warning", "user_access", f"{by}: {b.name} belongs to {user or 'the admins'}")


@router.post("/admin/api/config/user_access")
async def save_access(request: Request):
    """{user, connection, count (0 takes it away), models?,
    max_calls_day?, max_tokens_day?, max_usd_day?, max_usd_month?}: what a user may use; or
    {connection, belongs_to: user or ""}: whose personal connection it is. To give more needs an
    admin who signed in; to take away does not."""
    svc = _svc(request)
    from .client_auth import current
    try:
        body = await request.json()
        if not isinstance(body, dict):
            raise AccessError("a JSON object is needed")
        allowed = BELONGS if "belongs_to" in body else GRANT
        if extra := sorted(set(body) - allowed):
            raise AccessError(f"unknown field(s): {', '.join(map(str, extra))[:200]}", "unknown_field")
        by = str(current().get("user") or current().get("client_id") or "admin")
        await run_in_threadpool(assign if "belongs_to" in body else give, svc, body, by)
        return {"ok": True, **(await run_in_threadpool(view, svc))}
    except AccessError as e:
        return JSONResponse({"error": str(e), "code": e.code}, status_code=e.status)
    except ValueError as e:
        return JSONResponse({"error": f"invalid: {e}"[:500], "code": "invalid"}, status_code=400)
