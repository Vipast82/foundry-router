"""HTTP surface of the operator chat (chat_engine.py): /control/api/chat/*.

Same credential as the rest of the control center: the operator session cookie
(fr_cc) on every call, plus the CSRF header and same-origin checks on every
POST/PUT/DELETE (control_api._op). A turn runs under the signed-in operator's
name and project allow-list; nothing here is reachable with a bare client key.
"""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .chat_engine import CLASS_LABEL, CONFIRM_CLASSES, ChatError
from .control_api import _body, _not_for_users, _op
from .control_center import ControlError
from .person import nobody
from .proxy_trust import asked, client_unknown

router = APIRouter()


def _admin_of(request: Request, s: dict) -> Optional[dict]:
    """v0.181.360: who a Full admin chat acts for, or None when this session is not a real
    admin's: the admin scope, not a user's, not limited to projects. A key session's scopes
    are read from the key as it is now, not from when it signed in."""
    if "admin" not in (s.get("scopes") or []) or s.get("role") == "user" or s.get("projects"):
        return None
    cid = str(s.get("client_id") or "")
    if not s.get("user_session"):
        c = next((c for c in request.app.state.services.config_store.config.clients or []
                  if c.name == cid), None)
        if c is None or not c.enabled or "admin" not in (c.scopes or []) \
                or getattr(c, "projects", None):
            return None
    peer = request.client
    if client_unknown(request):       # never the proxy's address in the caller's place
        peer = None
    return {"client_id": cid, "base": str(request.base_url).rstrip("/"),
            "peer": (peer.host, peer.port) if peer else ("", 0), "asked": asked(request)}


P = "/control/api/chat"


def _eng(request: Request):
    return request.app.state.services.chat


def _guard(fn):
    import functools

    @functools.wraps(fn)
    async def wrap(*a, **k):
        try:
            return await fn(*a, **k)
        except (ChatError, ControlError) as e:
            return JSONResponse({"error": str(e), "code": e.code, **e.extra}, status_code=e.status)
    return wrap


@router.get(P + "/threads")
@_guard
async def threads(request: Request, limit: int = 50):
    s = _op(request)
    return {"threads": _eng(request).threads(s["actor"], limit)}


@router.post(P + "/threads")
@_guard
async def create_thread(request: Request):
    s = _op(request, mutate=True)
    b = await _body(request)
    return _eng(request).create_thread(s["actor"], str(b.get("title") or ""),
                                       str(b.get("project") or ""))


@router.get(P + "/threads/{thread_id}")
@_guard
async def thread(request: Request, thread_id: str):
    s = _op(request)
    eng = _eng(request)
    return {**eng.thread(thread_id, s["actor"]),
            "full_admin": eng.full_admin_view(thread_id, s["actor"], _admin_of(request, s))}


@router.post(P + "/threads/{thread_id}/full-admin")
@_guard
async def full_admin(request: Request, thread_id: str):
    """{"on": true|false}: Full admin for this chat, for an admin only, for a limited time."""
    s = _op(request, mutate=True)
    b = await _body(request)
    if not isinstance(b.get("on"), bool):
        raise ChatError("on must be true or false")
    return _eng(request).set_full_admin(thread_id, s["actor"], _admin_of(request, s), b["on"])


@router.post(P + "/threads/{thread_id}/rename")
@_guard
async def rename_thread(request: Request, thread_id: str):
    s = _op(request, mutate=True)
    b = await _body(request)
    return _eng(request).rename_thread(thread_id, s["actor"], str(b.get("title") or ""))


@router.post(P + "/threads/{thread_id}/delete")
@_guard
async def delete_thread(request: Request, thread_id: str):
    s = _op(request, mutate=True)
    _eng(request).delete_thread(thread_id, s["actor"])
    return {"ok": True}


@router.post(P + "/threads/{thread_id}/turns")
@_guard
async def turn(request: Request, thread_id: str):
    """One operator message -> one turn (model calls, auto tool calls, a confirm
    card when needed). Synchronous: the reply is the stored turn."""
    s = _op(request, mutate=True)
    _not_for_users(s, "the operator chat")
    b = await _body(request)
    eng = _eng(request)
    if not eng.svc.control.rate_ok(s["actor"]):
        raise ControlError("too many chat turns; wait a minute", "rate_limited", 429)
    return await eng.turn(thread_id, str(b.get("text") or ""), s["actor"], s["projects"],
                          s["scopes"], admin=_admin_of(request, s), nobody=nobody(request, s))


@router.post(P + "/confirms/{confirm_id}")
@_guard
async def decide(request: Request, confirm_id: str):
    """{"decision": "confirm"|"decline", "picked": [call ids], "fills": {call id: {label:
    what the admin typed}}}. `reveals` in the answer is shown once and kept nowhere."""
    s = _op(request, mutate=True)
    _not_for_users(s, "the operator chat")
    b = await _body(request)
    picked = b.get("picked")
    if picked is not None and not isinstance(picked, list):
        raise ChatError("picked must be a list of call ids")
    fills = b.get("fills")
    if fills is not None and not isinstance(fills, dict):
        raise ChatError("fills must be {call id: {label: text}}")
    out = await _eng(request).decide(confirm_id, s["actor"], s["projects"],
                                     [str(x) for x in picked] if picked is not None else None,
                                     str(b.get("decision") or "confirm"), s["scopes"],
                                     admin=_admin_of(request, s), fills=fills, nobody=nobody(request, s))
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


@router.get(P + "/settings")
@_guard
async def get_settings(request: Request):
    s = _op(request)
    eng = _eng(request)
    tools, models = eng.limits()
    return {"auto_classes": eng.auto_classes(), "classes": [
        {"id": c, "label": CLASS_LABEL[c]} for c in CONFIRM_CLASSES], "catalog": eng.catalog(),
        "max_tool_calls": tools, "max_model_calls": models,
        "full_admin_minutes": eng.admin_minutes(), "projects_by_talk": _talk_on(eng),
        "full_admin_available": _admin_of(request, s) is not None,
        "projects_by_talk_cannot": nobody(request, s) if _talk_on(eng) else ""}       # why this sign-in's yes counts for nothing


def _talk_on(eng) -> bool:
    from .talk_tools import on
    return on(eng.svc)


@router.put(P + "/settings")
@_guard
async def put_settings(request: Request):
    s = _op(request, mutate=True)
    if s["projects"]:
        raise ControlError("auto-run classes are global; they need an operator session that is not "
                           "restricted to projects", "forbidden", 403)
    b = await _body(request)
    eng = _eng(request)
    lim = {k: b[k] for k in ("max_tool_calls", "max_model_calls", "full_admin_minutes")
           if b.get(k) is not None}
    if lim.get("full_admin_minutes") == eng.admin_minutes():
        lim.pop("full_admin_minutes")                  # the drawer sends it back unchanged
    if "full_admin_minutes" in lim and _admin_of(request, s) is None:
        raise ControlError("how long Full admin lasts is set by an admin", "admin_only", 403)
    talk = b.get("projects_by_talk")             # v0.181.434: an admin's switch
    if talk is not None and not isinstance(talk, bool):
        raise ControlError("projects_by_talk must be true or false", "bad_request", 400)
    if talk is not None and talk != _talk_on(eng):
        if _admin_of(request, s) is None:
            raise ControlError("projects by talking are switched on and off by an admin", "admin_only", 403)

        def switch(raw):
            raw.setdefault("operator_chat", {})["projects_by_talk"] = talk
        eng.svc.config_store.save(switch)
    if lim:
        hi = {"max_tool_calls": 200, "max_model_calls": 50, "full_admin_minutes": 720}
        try:
            lim = {k: max(5 if k == "full_admin_minutes" else 1, min(hi[k], int(v))) for k, v in lim.items()}
        except (TypeError, ValueError):
            raise ControlError("limits must be whole numbers", "bad_request", 400) from None

        def mutate(raw):
            raw.setdefault("operator_chat", {}).update(lim)
        eng.svc.config_store.save(mutate)
    out = {"auto_classes": eng.set_auto_classes(b.get("auto_classes") or {}, s["actor"])
           if b.get("auto_classes") is not None else eng.auto_classes()}
    out["max_tool_calls"], out["max_model_calls"] = eng.limits()
    out["full_admin_minutes"] = eng.admin_minutes()
    out["projects_by_talk"] = _talk_on(eng)
    return out


@router.get(P + "/backend")
@_guard
async def get_backend(request: Request):
    """The chat's own model chain and what it could use (Chat settings)."""
    _not_for_users(_op(request), "the chat's model chain")
    from .chat_router_tools import chat_backend_view
    return chat_backend_view(_eng(request))


@router.put(P + "/backend")
@_guard
async def put_backend(request: Request):
    """{routes: [{backend, model}]} — [] = the built-in chain."""
    s = _op(request, mutate=True)
    if s["projects"]:
        raise ControlError("the chat backend is global; it needs an operator session that is not "
                           "restricted to projects", "forbidden", 403)
    from .chat_router_tools import apply_chat_routes, chat_backend_view
    b = await _body(request)
    eng = _eng(request)
    await apply_chat_routes(eng, b.get("routes") or [], f"{s['actor']} (Chat settings)")
    eng._audit("", "", "chat_backend", s["actor"], "chat backend: " + (", ".join(
        f"{r.get('model')}@{r.get('backend')}" for r in b.get("routes") or []) or "built-in chain"))
    return chat_backend_view(eng)


@router.get(P + "/audit")
@_guard
async def audit(request: Request, thread: str = "", limit: int = 200):
    s = _op(request)
    eng = _eng(request)
    if thread:
        eng._thread_row(thread, s["actor"])          # the operator's own thread only
        return {"audit": eng.audit(thread, limit)}
    rows = [r for r in eng.audit("", limit * 3) if r.get("actor") == s["actor"]][:limit]
    return {"audit": rows}


@router.get("/control/api/services")
@_guard
async def services(request: Request):
    """The service registry for the Automation page's Services tab: what the Foundry Client
    reports (status, provider, needed-by, MCP probes) and the sprints waiting for a service.
    Restart / enable buttons post the client_restart / client_service_enable actions."""
    s = _op(request)
    _not_for_users(s, "the Foundry Client's services")
    return _eng(request).services_view(s["projects"], full=True)


# ------------------------------------------------------------------ the Owner door (v0.181.382)
# owner_door.py: the chat's tools as a tool server for an Owner agent in Kilo or OpenCode. All
# of it is the whole router's, so a sign-in limited to projects, or a user's, sees none of it;
# every change here needs a real admin (_admin_of). The door itself takes an Owner key only.

O = P + "/owner"


def _owner_reader(s: dict) -> dict:
    _not_for_users(s, "the Owner door")
    if s["projects"]:
        raise ControlError("the Owner door is the whole router's; this sign-in is limited to "
                           "projects", "forbidden", 403)
    return s


def _owner_admin(request: Request, s: dict) -> dict:
    if _admin_of(request, s) is None:
        raise ControlError("the Owner door is changed by an admin: sign in as an admin, or with a "
                           "key that has the admin scope and is not limited to projects",
                           "admin_only", 403)
    return s


def _owner_view(request: Request, s: dict) -> dict:
    from . import owner_door as OD
    from . import owner_goals as OG
    from . import proxy_trust
    eng = _eng(request)
    svc = eng.svc
    agg = svc.config_store.config.mcp_aggregator
    base = (agg.base_path or "/mcp").rstrip("/") or "/mcp"
    return {"enabled": OD.enabled(svc), "keys": OD.keys(svc),
            "foundry_mcp_on": bool(agg.enabled), "path": base + "/owner",
            "mounted": bool(getattr(request.app.state, "owner_door_mounted", False)),
            "users_on": bool(svc.config_store.config.users_auth.enabled),
            # this page came from Docker's gateway address: the door refuses that address
            "gateway": proxy_trust.gateway_of(proxy_trust.socket_peer(request)),
            "admin": _admin_of(request, s) is not None,
            "tools": len(OD.offered(eng)), "left_out": list(OD.LEFT_OUT),
            # a card asked under the key this page is signed in with is not this page's to confirm
            "cards": [{**c, "same_key": OD.same_key(s, str(c.get("asked_by") or ""))}
                      for c in OD.drawer_cards(eng)],
            "memory": OD.memory(eng.db, every=True), "kinds": OD.KIND_LABEL,
            "goals": OG.view(svc),
            "limits": {"text": OD.TEXT_MAX, "entries": OD.ENTRIES_MAX}}


@router.get(O)
@_guard
async def owner_get(request: Request):
    s = _op(request)
    return JSONResponse(_owner_view(request, _owner_reader(s)),
                        headers={"Cache-Control": "no-store"})


@router.put(O + "/settings")
@_guard
async def owner_settings(request: Request):
    """{"enabled": bool, "goals": bool}: any of them."""
    from . import owner_door as OD
    s = _op(request, mutate=True)
    _owner_admin(request, s)
    b = await _body(request)
    new: dict = {}
    if b.get("enabled") is not None:
        if not isinstance(b["enabled"], bool):
            raise ChatError("enabled must be true or false")
        new["enabled"] = b["enabled"]
    if b.get("goals") is not None:
        if not isinstance(b["goals"], bool):
            raise ChatError("goals must be true or false")
        new["goals"] = b["goals"]
    eng = _eng(request)
    if new:
        def mutate(raw):
            raw.setdefault("owner_tools", {}).update(new)
        eng.svc.config_store.save(mutate)
        what = "; ".join(([f"switched {'on' if new['enabled'] else 'off'}"] if "enabled" in new else [])
                         + ([f"standing goals switched {'on' if new['goals'] else 'off'}"]
                            if "goals" in new else []))
        eng._audit(OD.DOOR, "", "owner_door", s["actor"], "Owner door " + what)
        eng.db.log_event("warning" if new.get("enabled") else "info",
                         "chat", f"Owner door {what}, by {s['actor']}")
    return _owner_view(request, s)


@router.post(O + "/cards/{card_id}")
@_guard
async def owner_card(request: Request, card_id: str):
    """{"decision": "confirm"|"decline"}: a change that waits at the Owner door."""
    s = _op(request, mutate=True)
    _owner_admin(request, s)
    b = await _body(request)
    picked = b.get("picked")
    if picked is not None and not isinstance(picked, list):
        raise ChatError("picked must be a list of call ids")
    decision = b.get("decision")
    if decision not in ("confirm", "decline"):
        raise ChatError("decision must be confirm or decline")
    eng = _eng(request)
    from . import owner_door as OD
    ids = OD.call_ids(eng, card_id)                # 404 for a card that is not the door's
    asker = OD.asked_by(eng, card_id)
    if decision == "confirm" and OD.same_key(s, asker):
        eng._audit(OD.DOOR, "", "refused", s["actor"],
                   f"card {card_id}: asked under this sign-in's own key, not confirmed by it")
        users_on = bool(eng.svc.config_store.config.users_auth.enabled)
        raise ControlError(f"this change was asked for under the key {asker!r}, and this page is "
                           "signed in with that key. A different sign-in confirms it: another "
                           "admin key (Access -> Clients & Keys)"
                           + (", or your own user sign-in (sign out here first)" if users_on else "")
                           + ". You can decline it here", "same_key", 403)
    if decision == "confirm":
        picked = ids if picked is None else [str(x) for x in picked]
        if not picked or any(x not in ids for x in picked):
            raise ChatError("picked must name calls of this card (leave it out for all of them)")
    out = await eng.decide(card_id, s["actor"], [], list(picked or []) if decision == "confirm" else [],
                           decision, s["scopes"], door=True)
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


@router.post(O + "/goals")
@_guard
async def owner_goal_add(request: Request):
    """{"text", "done_when", "project"?, "sprints"?}: one standing goal (owner_goals.py)."""
    from . import owner_door as OD
    from . import owner_goals as OG
    s = _op(request, mutate=True)
    _owner_admin(request, s)
    b = await _body(request)
    eng = _eng(request)
    OG.need_on(eng.svc)
    r = OG.add(eng.db, b.get("text"), b.get("done_when"), b.get("project"), b.get("sprints"),
               s["actor"], eng.clock())
    eng._audit(OD.DOOR, "", "owner_goal", s["actor"], f"goal {r['id']} added ({r['done_when']})")
    return {"goal": r, "goals": OG.view(eng.svc)}


@router.post(O + "/goals/{goal_id}/close")
@_guard
async def owner_goal_close(request: Request, goal_id: int):
    """{"why"?}: close one goal. Nothing is deleted."""
    from . import owner_door as OD
    from . import owner_goals as OG
    s = _op(request, mutate=True)
    _owner_admin(request, s)
    b = await _body(request)
    eng = _eng(request)
    OG.need_on(eng.svc)
    r = OG.close(eng.db, goal_id, b.get("why"), s["actor"], eng.clock())
    eng._audit(OD.DOOR, "", "owner_goal", s["actor"], f"goal {r['id']} closed")
    return {"goal": r, "goals": OG.view(eng.svc)}


@router.post(O + "/memory")
@_guard
async def owner_memory_add(request: Request):
    """{"kind", "text"}: one entry; or {"import": "kind: text" lines}: all of them or none."""
    from . import owner_door as OD
    s = _op(request, mutate=True)
    _owner_admin(request, s)
    b = await _body(request)
    eng = _eng(request)
    if b.get("import") is not None:
        out = OD.memory_import(eng.db, b["import"], s["actor"], eng.clock())
        eng._audit(OD.DOOR, "", "owner_memory", s["actor"],
                   f"import: {out['added']} added, {out['already_there']} already there")
    else:
        r = OD.memory_add(eng.db, b.get("kind"), b.get("text"), s["actor"], eng.clock())
        out = {"entry": r}
        eng._audit(OD.DOOR, "", "owner_memory", s["actor"], f"entry {r['id']} added ({r['kind']})")
    return {**out, "memory": OD.memory(eng.db, every=True)}


@router.post(O + "/memory/{entry_id}")
@_guard
async def owner_memory_edit(request: Request, entry_id: int):
    """{"text"?, "kind"?, "on"?}: change one entry, or switch it off or on."""
    from . import owner_door as OD
    s = _op(request, mutate=True)
    _owner_admin(request, s)
    b = await _body(request)
    if b.get("on") is not None and not isinstance(b["on"], bool):
        raise ChatError("on must be true or false")
    eng = _eng(request)
    r = OD.memory_edit(eng.db, entry_id, s["actor"], eng.clock(), b.get("text"), b.get("kind"),
                       b.get("on"))
    eng._audit(OD.DOOR, "", "owner_memory", s["actor"], f"entry {r['id']} changed"
               + ("" if b.get("on") is None else f" (switched {'on' if b['on'] else 'off'})"))
    return {"entry": r, "memory": OD.memory(eng.db, every=True)}


@router.get(O + "/audit")
@_guard
async def owner_audit(request: Request, limit: int = 200):
    from . import owner_door as OD
    _owner_reader(_op(request))
    return {"audit": _eng(request).audit(OD.DOOR, limit)}
