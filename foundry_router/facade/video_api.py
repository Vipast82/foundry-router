"""OpenAI Videos API on Media_Gen's generate_video (v0.181.279).

Open WebUI 0.13.4 added built-in video generation that talks to an OpenAI-style Videos
endpoint. Foundry had none. These routes map it onto Media_Gen jobs:

  POST   /v1/videos                {prompt, model?, seconds?, size?, input_reference?}
                                   -> a video object, status "queued"
  GET    /v1/videos/{id}           -> status queued / in_progress / completed / failed, progress
  GET    /v1/videos/{id}/content   -> the mp4 (variant=thumbnail: the contact picture)
  DELETE /v1/videos/{id}           -> refused: Media_Gen jobs are deleted in its console

The id is "video_<Media_Gen job id>". Only who asked for it is stored here (kv
"video_job:<id>", 30 days): a video is its caller's, or an admin key's (v0.181.371). Media_Gen renders 2-60 s
(several clips joined past 10 s); `size` picks 720p, 720p vertical or square, `seconds` the
length. A reference image (`input_reference`, multipart or a data URL) is uploaded to
Media_Gen and becomes the first frame.
"""

from __future__ import annotations

import base64
import hashlib
import re
import time
from typing import Optional
from urllib.parse import urlparse

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse

router = APIRouter()
_ID = re.compile(r"^video_([0-9a-f]{12})$")


_OWNER_PREFIX = "video_job:"
_OWNER_TTL_S = 30 * 86400


def _note_owner(svc, jid: str) -> None:
    import json

    from .. import request_context
    now = time.time()
    svc.db.kv_set(_OWNER_PREFIX + jid, json.dumps({"ts": now,
                                                   "caller": request_context.caller_key()}))
    svc.db.execute("DELETE FROM kv WHERE key LIKE ? AND "
                   "CAST(json_extract(value, '$.ts') AS REAL) < ?",
                   (_OWNER_PREFIX + "%", now - _OWNER_TTL_S))


def _may_see(svc, vid: str) -> bool:
    """The caller asked for this video, or has an admin key. One with no record (made before
    v0.181.371, or not through Foundry) is anyone's only while users are off."""
    import json

    from .. import request_context
    from ..client_auth import current
    if "admin" in (current().get("scopes") or []):
        return True
    m = _ID.match(vid or "")
    raw = svc.db.kv_get(_OWNER_PREFIX + m.group(1)) if m else None
    if not raw:
        return request_context.data_scope() is None
    try:
        rec, mine = json.loads(raw).get("caller"), request_context.caller_key()
        if rec == mine:
            return True
        # users off: every call without a key sees the others' videos, as with media jobs
        # (job_caller); the address in the record keeps them apart only while users are on
        return request_context.data_scope() is None \
            and json.loads(rec)[0] == "anonymous" == json.loads(mine)[0]
    except (ValueError, AttributeError, TypeError, IndexError):
        return False


def _err(status: int, message: str, code: str, typ: str = "invalid_request_error"):
    return JSONResponse({"error": {"message": message, "type": typ, "code": code}},
                        status_code=status)


def _cfg(svc):
    return svc.config_store.config.media


def _server(svc) -> str:
    s = (getattr(_cfg(svc), "video_server", "") or "").strip()
    return s if s and s in (getattr(svc.mcp, "servers", None) or {}) else ""


def _resolution(size: str) -> str:
    m = re.match(r"^\s*(\d+)\s*x\s*(\d+)\s*$", size or "")
    if not m:
        return "720p"
    w, h = int(m.group(1)), int(m.group(2))
    if w == h:
        return "square"
    return "720p_vertical" if h > w else "720p"


def _obj(jid: str, status: str, model: str = "media-gen-ltx", progress: int = 0,
         seconds: str = "", size: str = "", error: Optional[str] = None) -> dict:
    out = {"id": f"video_{jid}", "object": "video", "model": model, "status": status,
           "progress": progress, "created_at": int(time.time()), "seconds": seconds,
           "size": size, "quality": "standard"}
    if error:
        out["error"] = {"code": "generation_failed", "message": error[:500]}
    return out


async def _upload_image(svc, data: bytes, mime: str, name: str) -> tuple[str, str]:
    from .. import media_attachments as ma
    url = ma.upload_url(svc)
    if not url:
        return "", "no upload address for Media_Gen (media.attachments_upload_url)"
    sha = hashlib.sha256(data).hexdigest()
    a = ma.Attachment(msg=0, kind="image", data=data, mime=mime, name=name, sha256=sha)
    a.ref = ma.cache_get(sha) or ""
    if not a.ref:
        await ma._upload(url, [a], svc.http)
    return a.ref, a.error


@router.post("/v1/videos")
async def create_video(request: Request):
    from .. import mg_jobs, request_context
    svc = request.app.state.services
    server = _server(svc)
    if not server:
        return _err(501, "no video server is set (media.video_server)", "no_video_backend",
                    "not_implemented")
    ctype = request.headers.get("content-type", "")
    image: Optional[tuple[bytes, str, str]] = None
    if ctype.startswith("multipart/"):
        form = await request.form()
        body = {k: v for k, v in form.items() if isinstance(v, str)}
        ref = form.get("input_reference")
        if ref is not None and hasattr(ref, "read"):
            image = (await ref.read(), str(getattr(ref, "content_type", "") or "image/png"),
                     str(getattr(ref, "filename", "") or "reference.png"))
    else:
        try:
            body = await request.json()
        except ValueError:
            return _err(400, "the body must be JSON or multipart/form-data", "invalid_body")
        ref = body.get("input_reference")
        if isinstance(ref, str) and ref.startswith("data:") and "," in ref:
            head, b64 = ref[5:].split(",", 1)
            image = (base64.b64decode(b64), head.split(";", 1)[0] or "image/png", "reference.png")
    prompt = str(body.get("prompt") or "").strip()
    if not prompt:
        return _err(400, "prompt is required", "missing_prompt")
    try:
        seconds = float(body.get("seconds") or 5)
    except (TypeError, ValueError):
        return _err(400, "seconds must be a number", "invalid_seconds")
    seconds = max(2.0, min(60.0, seconds))
    size = str(body.get("size") or "1280x720")
    args = {"prompt": prompt, "library": getattr(_cfg(svc), "video_library", "personal") or "personal",
            "duration_seconds": seconds, "resolution": _resolution(size)}
    if image is not None:
        ref_id, why = await _upload_image(svc, *image)
        if not ref_id:
            return _err(502, f"the reference image could not be uploaded: {why}", "upload_failed",
                        "api_error")
        args["image"] = ref_id
    tool = getattr(_cfg(svc), "video_tool", "generate_video") or "generate_video"
    try:
        sub = await request_context.mcp_attributed(
            svc.mcp.call_tool_rich(server, tool, args), "video-api", "/v1/videos")
    except Exception as e:                                       # noqa: BLE001
        from ..errors import describe_exception
        return _err(502, f"{server}/{tool} failed: {describe_exception(e)[:300]}",
                    "generation_failed", "api_error")
    ids = mg_jobs.job_ids(sub)
    if not ids:
        return _err(502, f"{server}/{tool} returned no job: {mg_jobs.text_of(sub)[:300]}",
                    "generation_failed", "api_error")
    _note_owner(svc, ids[0])
    return JSONResponse(_obj(ids[0], "queued", str(body.get("model") or "media-gen-ltx"),
                             0, str(int(seconds)), size))


async def _check(svc, vid: str):
    from .. import mg_jobs
    m = _ID.match(vid or "")
    server = _server(svc)
    if not m or not server:
        return None, None, None
    chk = await svc.mcp.call_tool_rich(server, "media_check_job", {"job_id": m.group(1)})
    jobs = mg_jobs.job_info(chk)
    return m.group(1), chk, (jobs[0] if jobs else {})


@router.get("/v1/videos/{vid}")
async def get_video(request: Request, vid: str):
    from .. import mg_jobs
    svc = request.app.state.services
    if not _may_see(svc, vid):
        return _err(404, f"no video {vid}", "not_found")
    jid, chk, job = await _check(svc, vid)
    if jid is None:
        return _err(404, f"no video {vid}", "not_found")
    st = (job or {}).get("status") or mg_jobs.first_status(chk)
    if "not a job id" in (mg_jobs.text_of(chk) or "") or "No job with id" in (mg_jobs.text_of(chk) or ""):
        return _err(404, f"no video {vid}", "not_found")
    status = {"queued": "queued", "running": "in_progress", "done": "completed"}.get(
        st, "failed" if st in ("failed", "cancelled", "canceled", "error") else "in_progress")
    pct = mg_jobs.percent(job, mg_jobs.text_of(chk))
    progress = 100 if status == "completed" else int(pct) if pct else 0
    err = (job or {}).get("error") or (mg_jobs.text_of(chk)[:300] if status == "failed" else None)
    return JSONResponse(_obj(jid, status, progress=progress, error=err))


@router.get("/v1/videos/{vid}/content")
async def video_content(request: Request, vid: str, variant: str = "video"):
    svc = request.app.state.services
    if not _may_see(svc, vid):
        return _err(404, f"no video {vid}", "not_found")
    jid, chk, job = await _check(svc, vid)
    if jid is None:
        return _err(404, f"no video {vid}", "not_found")
    if (job or {}).get("status") != "done":
        return _err(409, f"video {vid} is not finished yet", "not_ready")
    want = ("contact_sheet", "png", "jpg") if variant in ("thumbnail", "spritesheet") else ("mp4",)
    files = {f["key"]: f["url"] for f in (job or {}).get("files") or []}
    url = next((files[k] for k in want if files.get(k)), None)
    if not url:
        return _err(404, f"video {vid} has no {variant} file", "not_found")
    server = _server(svc)
    scfg = (getattr(svc.mcp, "servers", None) or {}).get(server)
    allowed = {(urlparse(getattr(scfg, "url", "") or "").hostname or "").lower()}
    allowed |= {h.lower() for h in (getattr(_cfg(svc), "tool_fetch_hosts", None) or [])}
    if (urlparse(url).hostname or "").lower() not in allowed:
        return _err(502, "the file is on a host Foundry does not fetch from", "fetch_refused",
                    "api_error")
    # passed on as it arrives: a long video never sits in this process's memory
    r = await svc.http.send(svc.http.build_request("GET", url, timeout=300.0), stream=True)
    if r.status_code != 200:
        await r.aclose()
        return _err(502, f"fetching the file answered HTTP {r.status_code}", "fetch_failed",
                    "api_error")
    mime = "video/mp4" if variant == "video" else (r.headers.get("content-type") or "image/jpeg")
    size = r.headers.get("content-length")

    async def body():
        try:
            async for part in r.aiter_bytes():
                yield part
        finally:
            await r.aclose()
    keep = size and not r.headers.get("content-encoding")
    return StreamingResponse(body(), media_type=mime,
                             headers={"content-length": size} if keep else None)


@router.delete("/v1/videos/{vid}")
async def delete_video(request: Request, vid: str):
    return _err(405, "videos are deleted in the media server's console, not through Foundry",
                "not_supported")
