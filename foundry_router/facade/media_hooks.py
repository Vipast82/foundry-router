"""POST /hooks/media-gen: Media_Gen's job webhook (mg_hooks.py has the what and why).

No client key: Media_Gen sends none. The HMAC signature over the body (and, for v2, its
timestamp) with the secret set on the Media page is the credential; a refusal is logged
without the secret or the signature."""

from __future__ import annotations

import json
import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

log = logging.getLogger(__name__)
router = APIRouter()
MAX_BODY = 256 * 1024


@router.post("/hooks/media-gen")
async def media_gen_hook(request: Request):
    from .. import mg_hooks
    svc = request.app.state.services
    mcfg = svc.config_store.config.media
    if not getattr(mcfg, "job_webhook", True):
        return JSONResponse({"error": "the Media_Gen job webhook is turned off"}, status_code=404)
    body = await request.body()
    if len(body) > MAX_BODY:
        return JSONResponse({"error": "body too large"}, status_code=413)
    ok, why = mg_hooks.verify(svc.db, mcfg, body, request.headers)
    if not ok:
        host = request.client.host if request.client else "?"
        svc.db.log_event("warning", "media", f"Media_Gen webhook refused from {host}", why)
        return JSONResponse({"error": "refused: " + why}, status_code=401)
    try:
        payload = json.loads(body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JSONResponse({"error": "body must be JSON"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"error": "body must be a JSON object"}, status_code=400)
    try:
        out = await mg_hooks.receive(svc, payload)
    except Exception:                                            # noqa: BLE001
        log.exception("Media_Gen webhook failed")
        return JSONResponse({"error": "could not handle the delivery"}, status_code=500)
    return {"ok": True, "verified": why, **out}
