"""What I may use, and my own Claude account (My account, v0.181.426).

- GET /auth/me/access: what an admin gave the signed-in user (the kind and the models, never a shared
  connection's name or account), the agents at once and the limits with what is used, the personas that
  can answer them, and the connections that belong to them: signed in or not, the week, a stop and why.
- POST /auth/me/claude/start {connection} and .../complete {connection, id, code}: sign in to one's own
  Claude account. Only for a connection that belongs to the person who is signed in; the code goes
  straight to Meridian and is not kept (meridian_signin.py). A stop is lifted by an admin only.
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from . import user_access as UA
from . import user_limits as UL
from .account import AccountError, _body, _guard, _me, _svc
from .claude_accounts import key_of

router = APIRouter()
KIND = {"local": "Local models", "per_use": "Paid per call", "subscription": "Subscription"}


def _own(svc, user: str) -> list:
    return [b for b in svc.config_store.config.backend_pool.internal.backends if UA.belongs(svc, b) == user]


def _own_row(svc, b) -> dict:
    guard = svc.usage_guard
    signin = next((r for r in guard.signin.view()["rows"] if r["connection"] == b.name), {})
    acct = next((r for r in guard.account_rows() if b.name in r["connections"]), {})
    stop = acct.get("stop") or {}
    return {"connection": b.name, "enabled": bool(b.enabled), "can_sign_in": bool(signin.get("profile")),
            **{k: signin.get(k) for k in ("signed_in", "doubt", "until", "checked")},
            "used": acct.get("used"), "resets_at": acct.get("resets_at"),
            "stopped": {"since": stop.get("since"), "why": stop.get("why")} if stop else None}


def view(svc, user: str) -> dict:
    from .owners import nonadmin_user
    out = {"own": [_own_row(svc, b) for b in _own(svc, user)], "everything": not nonadmin_user(svc, user)}
    if out["everything"]:
        return out
    from .user_access_api import _models, kind_of
    cfg, g = svc.config_store.config, UA._as(svc, user)
    given, seen = [], set()
    for b in cfg.backend_pool.internal.backends:
        if not b.enabled or key_of(b) in seen or UA.belongs(svc, b) or g.why(b):
            continue
        seen.add(key_of(b))
        given.append({"kind": KIND[kind_of(b)], "models": [m for m in _models(svc, b) if not g.why(b, m)],
                      "agents": UL.agents_of(svc, user, key_of(b))["count"] or None,
                      "used": [{k: x[k] for k in ("limit", "most", "used")} for x in UL.show(svc, user, key_of(b))]})
    out["given"] = given
    out["personas"] = [p["virtual_name"] for p in svc.personas.list(enabled_only=True)
                       if (p.get("kind") or "chat") != "media" and not str(p.get("agent_backend") or "")
                       and UA.persona_open(svc, p, g)]
    return out


@router.get("/auth/me/access")
@_guard
async def my_access(request: Request):
    s = _me(request)
    return JSONResponse(await run_in_threadpool(view, _svc(request), s["user"]),
                        headers={"Cache-Control": "no-store"})


@router.post("/auth/me/claude/{step}")
@_guard
async def my_claude(step: str, request: Request):
    from .usage_stop import StopError
    s, svc, b = _me(request, write=True), _svc(request), await _body(request)
    name = str(b.get("connection") or "")
    if step not in ("start", "complete"):
        raise AccountError("no such step", "not_found", 404)
    if name not in {x.name for x in await run_in_threadpool(_own, svc, s["user"])}:
        raise AccountError("this connection is not yours", "not_yours", 404)
    signin = svc.usage_guard.signin
    try:
        if step == "start":
            d = await signin.start(name)
            return JSONResponse({k: d[k] for k in ("id", "url", "until")}, headers={"Cache-Control": "no-store"})
        d = await signin.complete(name, str(b.get("id") or ""), b.get("code"), s["user"])
    except StopError as e:
        raise AccountError(str(e), e.code, e.status) from None
    # (another connection with the same account may be somebody else's: only that there is one)
    return {"signed_in": d.get("signed_in"), "same_account": bool(d.get("twins"))}
