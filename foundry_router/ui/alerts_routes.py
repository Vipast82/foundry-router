"""Admin API of Alerts & digest (alerts.py): settings in config.yaml (shown in
config history like every other edit), a test alert, the digest list and an
on-demand digest. The webhook token is write-only: reads say only whether one
is set."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

router = APIRouter()

FIELDS = ("enabled", "coordinator_down_minutes", "webhook_url", "webhook_format", "classes",
          "digest_enabled", "digest_hour", "digest_to_webhook")


def _svc(request: Request):
    return request.app.state.services


@router.get("/admin/api/alerts/settings")
async def alerts_settings(request: Request):
    from ..alerts import CLASS_LABELS
    from ..config import ALERT_CLASSES
    svc = _svc(request)
    return {"settings": await asyncio.to_thread(svc.alerts.settings_view),
            "classes": list(ALERT_CLASSES), "labels": CLASS_LABELS}


@router.put("/admin/api/alerts/settings")
async def put_alerts_settings(request: Request):
    """{enabled?, coordinator_down_minutes?, webhook_url?, webhook_format?,
    webhook_token? ('' keeps the stored one), clear_token?, classes?: {cls: bool},
    digest_enabled?, digest_hour?, digest_to_webhook?}"""
    from ..config import ALERT_CLASSES, AlertsConfig
    svc = _svc(request)
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": "body must be JSON"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "body must be a JSON object"}, status_code=400)
    raw_now = dict((svc.config_store.raw or {}).get("alerts") or {})
    cur = svc.config_store.config.alerts.model_dump()
    for k in FIELDS:
        if k in body:
            cur[k] = body[k]
    if isinstance(body.get("classes"), dict):
        unknown = [c for c in body["classes"] if c not in ALERT_CLASSES]
        if unknown:
            return JSONResponse({"error": f"unknown alert class(es): {', '.join(unknown)}"},
                                status_code=400)
        cur["classes"] = {c: bool(body["classes"].get(c, svc.config_store.config.alerts
                                                       .class_on(c))) for c in ALERT_CLASSES}
    url = str(cur.get("webhook_url") or "").strip()
    if url and not url.lower().startswith(("http://", "https://")):
        return JSONResponse({"error": "the webhook URL must start with http:// or https://"},
                            status_code=400)
    cur["webhook_url"] = url
    try:
        validated = AlertsConfig.model_validate(cur)
    except Exception as e:                                        # noqa: BLE001
        return JSONResponse({"error": f"invalid alert settings: {e}"}, status_code=400)
    dumped = validated.model_dump(exclude_defaults=True)
    dumped.pop("webhook_token", None)
    token = body.get("webhook_token")
    if body.get("clear_token"):
        pass                                         # dropped: no token
    elif isinstance(token, str) and token.strip():
        dumped["webhook_token"] = token.strip()
    elif raw_now.get("webhook_token"):
        dumped["webhook_token"] = raw_now["webhook_token"]   # keeps a ${VAR} reference

    def mutate(raw):
        if dumped:
            raw["alerts"] = dumped
        else:
            raw.pop("alerts", None)
    svc.config_store.save(mutate)
    return {"ok": True, "settings": await asyncio.to_thread(svc.alerts.settings_view)}


@router.get("/admin/api/usage-guard")
async def usage_guard_view(request: Request):
    """The usage safeguards (usage_guard.py): settings, the alarms that are on, whether new
    Claude sessions are held, and each subscription's pace."""
    return await asyncio.to_thread(_svc(request).usage_guard.view)


@router.put("/admin/api/usage-guard")
async def put_usage_guard(request: Request):
    """Any of UsageGuardConfig's fields; one that is left out keeps its value."""
    from ..config import UsageGuardConfig
    from ..usage_stop import the_owner
    svc = _svc(request)
    if not the_owner():
        return _not_the_owner(svc)
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": "body must be JSON"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "body must be a JSON object"}, status_code=400)
    unknown = sorted(set(body) - set(UsageGuardConfig.model_fields))
    if unknown:
        return JSONResponse({"error": f"unknown setting(s): {', '.join(unknown)}"},
                            status_code=400)
    try:
        dumped = UsageGuardConfig.model_validate(
            {**svc.config_store.config.usage_guard.model_dump(), **body}
        ).model_dump(exclude_defaults=True)
    except ValueError as e:
        return JSONResponse({"error": f"invalid usage settings: {_why(e)}"}, status_code=400)

    def mutate(raw):
        if dumped:
            raw["usage_guard"] = dumped
        else:
            raw.pop("usage_guard", None)
    svc.config_store.save(mutate)
    return {"ok": True, **await asyncio.to_thread(svc.usage_guard.view)}


def _why(e: ValueError) -> str:
    """Which settings are wrong and why, without the values."""
    errors = getattr(e, "errors", None)
    return "; ".join(f"{'.'.join(str(p) for p in x['loc'])}: {x['msg']}"
                     for x in errors()) if callable(errors) else "not valid"


def _not_the_owner(svc) -> JSONResponse:
    from ..usage_stop import who_may
    who = who_may(svc.config_store.config)
    return JSONResponse({"error": who["need"], "code": who["code"]}, status_code=403)


async def _by_admin(request: Request, act):
    """Run act(owner's name, body, provider): only for who proves to be the owner
    (usage_stop.the_owner). A session, the chats and every tool are refused here."""
    from ..usage_stop import StopError, the_owner
    who = the_owner()
    if not who:
        return _not_the_owner(_svc(request))
    try:
        body = await request.json()
    except ValueError:
        body = {}
    try:
        body = body if isinstance(body, dict) else {}
        await act(who, body, str(body.get("provider") or "claude"))
    except StopError as e:
        return JSONResponse({"error": str(e), "code": e.code}, status_code=e.status)
    return {"ok": True, **await asyncio.to_thread(_svc(request).usage_guard.view)}


@router.post("/admin/api/usage-guard/cause")
async def usage_guard_cause(request: Request):
    """{provider: claude|gpt, cause, change}: what stopped it, and what was changed
    (usage_stop.py)."""
    g = _svc(request).usage_guard
    return await _by_admin(request, lambda who, b, p: asyncio.to_thread(
        g.set_cause, who, b.get("cause"), b.get("change"), p))


@router.post("/admin/api/usage-guard/check")
async def usage_guard_check(request: Request):
    """{provider}: the trial conversation, four short calls, about 45,000 tokens."""
    g = _svc(request).usage_guard
    return await _by_admin(request, lambda who, b, p: g.run_check(who, p))


@router.post("/admin/api/usage-guard/resume")
async def usage_guard_resume(request: Request):
    """{provider}: let it go on after a passed check."""
    g = _svc(request).usage_guard
    return await _by_admin(request, lambda who, b, p: asyncio.to_thread(
        g.resume, who, p))


@router.post("/admin/api/usage-guard/override")
async def usage_guard_override(request: Request):
    """{provider, confirm}: let it go on without a check, by the typed sentence."""
    g = _svc(request).usage_guard
    return await _by_admin(request, lambda who, b, p: asyncio.to_thread(
        g.override, who, b.get("confirm"), p))


@router.post("/admin/api/alerts/test")
async def alerts_test(request: Request):
    svc = _svc(request)
    return await asyncio.to_thread(svc.alerts.test_alert, "admin")


@router.get("/admin/api/alerts/digests")
async def alerts_digests(request: Request, limit: int = 7):
    svc = _svc(request)
    return {"digests": await asyncio.to_thread(svc.alerts.digests, limit)}


@router.post("/admin/api/alerts/digest")
async def alerts_digest_now(request: Request):
    svc = _svc(request)
    return {"digest": await asyncio.to_thread(svc.alerts.build_digest, "manual", "admin")}
