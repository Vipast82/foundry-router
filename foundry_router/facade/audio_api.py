"""OpenAI audio endpoints (audit B4).

  POST /v1/audio/speech            JSON {model, input, voice, response_format, speed}
                                   -> audio bytes (Kokoro / Chatterbox via their MCP server)
  POST /v1/audio/transcriptions    multipart {file, language?, response_format?} -> the text
                                   (v0.181.279: Media_Gen transcribe_media, audio.stt_server)
  POST /v1/audio/translations      501: Media_Gen transcribes, it does not translate

Open WebUI ("OpenAI" TTS engine) and AnythingLLM ("OpenAI compatible" TTS)
call /v1/audio/speech with these shapes. Both need the `media` client scope.

Speech is made by an MCP server's speech tool (`audio.speech_tool`,
generate_speech). Since 2026-10-27 that is Media_Gen (every old TTS model name
maps to it): the tool queues a job, Foundry polls `media_check_job` until it is
done (audio.job_timeout_seconds), picks the file that matches response_format
(mp3 by default, ogg for opus/ogg, flac for wav/flac) and downloads it, only
from that MCP server's host (or audio.fetch_hosts). A server that answers with
audio or a URL directly (Kokoro / Chatterbox) still works when configured.
"""

from __future__ import annotations

import base64
import re
from typing import Optional
from urllib.parse import urlparse

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

router = APIRouter()

# Kokoro voice ids: <lang letter><f|m>_<name>, e.g. af_heart, bm_george, jf_alpha
_KOKORO_VOICE = re.compile(r"^[a-z][fm]_[a-z0-9]+$")
_URL = re.compile(r"https?://[^\s\"'<>)\]]+")
_AUDIO_EXT = re.compile(r"\.(wav|mp3|ogg|opus|flac|aac|m4a|pcm)(\?|$)", re.I)
_JOB_ID = re.compile(r"job_id:\s*([0-9a-f]{12})")
_STATUS = re.compile(r"STATUS:\s*([a-z]+)", re.I)
_JOB_FILE = re.compile(r"^\s*(ogg|mp3|flac|wav|opus|m4a):\s*(https?://\S+)", re.I | re.M)
# OpenAI response_format -> the job file kinds to try, in order
_FORMAT_PREF = {"mp3": ("mp3", "ogg", "flac"), "aac": ("mp3", "ogg", "flac"),
                "opus": ("ogg", "mp3", "flac"), "ogg": ("ogg", "mp3", "flac"),
                "wav": ("flac", "mp3", "ogg"), "flac": ("flac", "mp3", "ogg"),
                "pcm": ("flac", "mp3", "ogg")}


def _cfg(svc):
    return svc.config_store.config.audio


def _error(status: int, message: str, code: str, typ: str = "invalid_request_error"):
    return JSONResponse({"error": {"message": message, "type": typ, "code": code}},
                        status_code=status)


def resolve_speech_server(cfg, model: Optional[str]) -> tuple[str, str]:
    """(model key, MCP server name) for an OpenAI `model` value: a configured
    key (kokoro / chatterbox), an OpenAI alias (tts-1 ...), else the default."""
    m = (model or "").strip().lower()
    key = m if m in cfg.speech_servers else cfg.speech_aliases.get(m) or cfg.default_speech
    return key, cfg.speech_servers.get(key, "")


def is_job_server(cfg, server: str) -> bool:
    return server in (cfg.job_servers or [])


def speech_arguments(cfg, key: str, text: str, voice: Optional[str], speed,
                     server: str = "") -> dict:
    """Tool arguments for the server. Media_Gen (a job server): text, the chat
    library, and a voice: `audio.voices` maps a client voice to a registered
    voice name or a description, anything else gets the default description;
    speed becomes a delivery style. Kokoro takes voice + speed (an OpenAI voice
    name like `alloy` becomes the default Kokoro voice); Chatterbox takes text only."""
    args: dict = {"text": text}
    if server and is_job_server(cfg, server):
        args["library"] = cfg.job_library
        mapped = (cfg.voices or {}).get((voice or "").strip())
        if mapped and not re.search(r"[\s,]", mapped):
            args["voice"] = mapped
        else:
            args["voice_description"] = mapped or cfg.default_voice_description
        try:
            s = float(speed) if speed is not None else None
        except (TypeError, ValueError):
            s = None
        if s is not None and s >= 1.15:
            args["style"] = "slightly faster pace"
        elif s is not None and s <= 0.85:
            args["style"] = "slower, relaxed pace"
        return args
    if key == "kokoro":
        v = (voice or "").strip()
        args["voice"] = v if _KOKORO_VOICE.match(v) else cfg.default_voice
        try:
            s = float(speed) if speed is not None else None
        except (TypeError, ValueError):
            s = None
        if s is not None:
            args["speed"] = min(max(s, 0.25), 4.0)    # OpenAI's range
    return args


def sniff_mime(data: bytes, fallback: str = "application/octet-stream") -> str:
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "audio/wav"
    if data[:3] == b"ID3" or data[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
        return "audio/mpeg"
    if data[:4] == b"OggS":
        return "audio/ogg"
    if data[:4] == b"fLaC":
        return "audio/flac"
    return fallback


def audio_url(text: str) -> Optional[str]:
    """The audio URL in a tool's text result: the first one that looks like an
    audio file, else the first URL at all."""
    urls = [u.rstrip(".,;:!") for u in _URL.findall(text or "")]
    return next((u for u in urls if _AUDIO_EXT.search(u)), urls[0] if urls else None)


def _allowed_host(svc, server: str, url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    if not host:
        return False
    allowed = {h.lower() for h in (_cfg(svc).fetch_hosts or [])}
    scfg = (getattr(svc.mcp, "servers", None) or {}).get(server)
    if scfg is not None and getattr(scfg, "url", ""):
        allowed.add((urlparse(scfg.url).hostname or "").lower())
    return host in allowed


async def _fetch(svc, url: str, max_bytes: int) -> tuple[bytes, str]:
    cfg = _cfg(svc)
    async with svc.http.stream("GET", url, timeout=cfg.fetch_timeout_seconds) as r:
        if r.status_code >= 400:
            raise RuntimeError(f"audio download {url} answered HTTP {r.status_code}")
        chunks, size = [], 0
        async for chunk in r.aiter_bytes():
            size += len(chunk)
            if size > max_bytes:
                raise RuntimeError(f"audio larger than {max_bytes // 1_000_000} MB")
            chunks.append(chunk)
        ctype = (r.headers.get("content-type") or "").split(";")[0].strip()
    return b"".join(chunks), ctype


def job_files(text: str) -> dict:
    """{kind: url} from a finished job's text (`  mp3: http://.../x.mp3`)."""
    return {k.lower(): u.rstrip(".,;") for k, u in _JOB_FILE.findall(text or "")}


async def run_job(svc, server: str, args: dict, fmt: Optional[str], clock=None,
                  sleep=None) -> str:
    """Submit the speech job and wait for it: the URL of the file matching
    `fmt`. Raises RuntimeError when the job fails, is cancelled or times out."""
    import asyncio
    import time
    from .. import request_context
    cfg = _cfg(svc)
    clock = clock or time.monotonic
    sleep = sleep or asyncio.sleep
    sub = await request_context.mcp_attributed(
        svc.mcp.call_tool_rich(server, cfg.speech_tool, args), "audio-api", "/v1/audio/speech")
    from .. import mg_jobs
    ids = mg_jobs.job_ids(sub)
    if not ids:
        raise RuntimeError(f"{server}/{cfg.speech_tool} returned no job_id: "
                           f"{(sub.text or '')[:200]}")
    jid = ids[0]
    deadline = clock() + max(5, int(cfg.job_timeout_seconds))
    # Media_Gen 5.29: the check waits on the server (wait_seconds), so no 2 s poll that trips
    # its STOP guard on every call
    from .. import tool_media
    long_poll = tool_media._check_waits(svc, server, cfg.job_check_tool)
    early = False
    while True:
        args = {"job_id": jid}
        if long_poll:
            args["wait_seconds"] = max(1, int(min(15, deadline - clock())))
            if early:                        # the last long-poll came back at once: no tight loop
                await sleep(max(0.2, float(cfg.job_poll_seconds)))
        else:
            await sleep(max(0.2, float(cfg.job_poll_seconds)))
        t_call = clock()
        chk = await request_context.mcp_attributed(
            svc.mcp.call_tool_rich(server, cfg.job_check_tool, args),
            "audio-api", "/v1/audio/speech")
        text = mg_jobs.text_of(chk)
        st = mg_jobs.first_status(chk)
        early = long_poll and clock() - t_call < args.get("wait_seconds", 0) / 2
        if st == "done":
            # structuredContent's files[] first (key = the format), else the text's lines
            files = {f["key"]: f["url"] for j in mg_jobs.structured_jobs(chk)
                     for f in j["files"] if f["key"]} or job_files(text)
            for kind in _FORMAT_PREF.get((fmt or "mp3").lower(), ("mp3", "ogg", "flac")):
                if files.get(kind):
                    return files[kind]
            if files:
                return next(iter(files.values()))
            raise RuntimeError(f"job {jid} is done but lists no file: {text[:200]}")
        if st in ("failed", "cancelled", "canceled", "error"):
            raise RuntimeError(f"job {jid} {st}: {text[:300]}")
        if clock() >= deadline:
            raise RuntimeError(f"job {jid} not done after {cfg.job_timeout_seconds} s "
                               f"(status {st or 'unknown'}); it may still finish on {server}")


async def synthesize(svc, server: str, args: dict,
                     fmt: Optional[str] = None) -> tuple[bytes, str]:
    """Run the speech tool and return (audio bytes, mime type). A job server
    (Media_Gen): submit, wait, fetch the file. Else accepts an MCP audio block,
    an embedded resource blob, or a URL in the text."""
    from .. import request_context
    cfg = _cfg(svc)
    max_bytes = int(cfg.max_audio_mb * 1_000_000)
    if is_job_server(cfg, server):
        url = await run_job(svc, server, args, fmt)
        if not _allowed_host(svc, server, url):
            raise PermissionError(f"{server} returned an audio URL on another host "
                                  f"({urlparse(url).hostname}); add it to audio.fetch_hosts "
                                  f"to allow it")
        data, ctype = await _fetch(svc, url, max_bytes)
        sniffed = sniff_mime(data, "")
        return data, sniffed or (ctype if ctype.startswith("audio/") else "audio/mpeg")
    rich = await request_context.mcp_attributed(
        svc.mcp.call_tool_rich(server, cfg.speech_tool, args), "audio-api", "/v1/audio/speech")
    for b in rich.blocks:
        if b.get("type") == "audio" and b.get("data"):
            data = base64.b64decode(b["data"])
            return data, b.get("mimeType") or sniff_mime(data)
        if b.get("type") == "resource" and b.get("blob") and \
                str(b.get("mimeType") or "").startswith("audio/"):
            data = base64.b64decode(b["blob"])
            return data, b["mimeType"]
    links = [b.get("uri") for b in rich.blocks if b.get("type") == "resource_link"]
    url = next((u for u in links if u), None) or audio_url(rich.text)
    if not url:
        raise RuntimeError(f"{server}/{cfg.speech_tool} returned no audio and no URL: "
                           f"{rich.text[:200]}")
    if not _allowed_host(svc, server, url):
        raise PermissionError(f"{server} returned an audio URL on another host "
                              f"({urlparse(url).hostname}); add it to audio.fetch_hosts "
                              f"to allow it")
    data, ctype = await _fetch(svc, url, max_bytes)
    sniffed = sniff_mime(data, "")
    return data, sniffed or (ctype if ctype.startswith("audio/") else "audio/wav")


@router.post("/v1/audio/speech")
async def speech(request: Request):
    from ..usage import RequestLogger
    svc = request.app.state.services
    cfg = _cfg(svc)
    if not cfg.enabled:
        return _error(404, "audio endpoints are turned off (audio.enabled)", "audio_disabled")
    try:
        body = await request.json()
    except ValueError:
        return _error(400, "body must be JSON", "invalid_json")
    if not isinstance(body, dict):
        return _error(400, "body must be a JSON object", "invalid_json")
    text = body.get("input")
    if not isinstance(text, str) or not text.strip():
        return _error(400, "`input` (the text to speak) is required", "missing_input")
    if len(text) > cfg.max_input_chars:
        return _error(400, f"`input` is longer than {cfg.max_input_chars} characters",
                      "input_too_long")
    key, server = resolve_speech_server(cfg, body.get("model"))
    if not server:
        return _error(400, f"no speech server configured for model {body.get('model')!r} "
                           f"(audio.speech_servers)", "model_not_found")
    known = getattr(svc.mcp, "servers", None) or {}
    if server not in known:
        return _error(503, f"speech server {server!r} is not one of Foundry's MCP servers; "
                           f"add it on the MCP tab (or start it in the Foundry Client)",
                      "speech_server_missing", "api_error")
    args = speech_arguments(cfg, key, text, body.get("voice"), body.get("speed"), server)
    logger = RequestLogger(svc.db, "", str(body.get("model") or key), "speech", text[:200])
    try:
        data, mime = await synthesize(svc, server, args, body.get("response_format"))
    except PermissionError as e:
        logger.finish("error", str(e))
        return _error(502, str(e), "audio_host_not_allowed", "api_error")
    except Exception as e:                                  # noqa: BLE001
        from ..errors import describe_exception
        detail = describe_exception(e)
        logger.finish("error", detail)
        return _error(502, f"speech generation failed on {server}: {detail[:400]}",
                      "speech_failed", "api_error")
    logger.finish("ok")
    return Response(content=data, media_type=mime,
                    headers={"x-foundry-speech-server": server,
                             "x-foundry-speech-voice": str(args.get("voice") or
                                                           args.get("voice_description") or
                                                           "")[:120]})


_NO_STT = ("Foundry has no speech-to-text server set (audio.stt_server): "
           "/v1/audio/transcriptions is not available. Use your client's own (browser / "
           "local Whisper) speech-to-text, or set the server on the Media page.")
_NO_TRANSLATE = ("Foundry's speech-to-text (Media_Gen transcribe_media) writes down what is said "
                 "in its own language; it does not translate to English. Use "
                 "/v1/audio/transcriptions and translate the text with a chat model.")


async def _wait_job(svc, server: str, jid: str, timeout: float, clock=None, sleep=None):
    """The final media_check_job report of a Media_Gen job, long-polling when the tool
    takes wait_seconds. Raises RuntimeError on failure or timeout."""
    import asyncio
    import time
    from .. import mg_jobs, tool_media
    cfg = _cfg(svc)
    clock = clock or time.monotonic
    sleep = sleep or asyncio.sleep
    deadline = clock() + max(5.0, float(timeout))
    long_poll = tool_media._check_waits(svc, server, cfg.job_check_tool)
    early = False
    while True:
        args = {"job_id": jid}
        if long_poll:
            args["wait_seconds"] = max(1, int(min(15, deadline - clock())))
            if early:
                await sleep(max(0.2, float(cfg.job_poll_seconds)))
        else:
            await sleep(max(0.2, float(cfg.job_poll_seconds)))
        t_call = clock()
        chk = await svc.mcp.call_tool_rich(server, cfg.job_check_tool, args)
        st = mg_jobs.first_status(chk)
        if st == "done":
            return chk
        if st in ("failed", "cancelled", "canceled", "error"):
            raise RuntimeError(f"job {jid} {st}: {mg_jobs.text_of(chk)[:300]}")
        if clock() >= deadline:
            raise RuntimeError(f"job {jid} not done after {int(timeout)} s (status {st or 'unknown'})")
        early = long_poll and clock() - t_call < args.get("wait_seconds", 0) / 2


def _job_file(chk, *keys: str) -> Optional[str]:
    """The URL of the first of `keys` a finished job lists (structured, else text lines)."""
    from .. import mg_jobs
    files = {f["key"]: f["url"] for j in mg_jobs.job_info(chk) for f in j.get("files") or []}
    return next((files[k] for k in keys if files.get(k)), None)


@router.post("/v1/audio/transcriptions")
async def transcriptions(request: Request):
    """OpenAI speech-to-text (Open WebUI's and AnythingLLM's "OpenAI" STT engine) on
    Media_Gen's transcribe_media (v0.181.279): multipart `file` (audio or video), optional
    `language`, `response_format` json (default) / text / srt / vtt / verbose_json. The file is
    uploaded to Media_Gen's /upload, transcribed on its CPU lane, and the words come back in
    the asked format."""
    import hashlib
    import json as _json
    from fastapi.responses import PlainTextResponse
    from .. import media_attachments as ma
    from .. import mg_jobs, request_context
    svc = request.app.state.services
    cfg = _cfg(svc)
    if not cfg.enabled:
        return _error(404, "audio endpoints are turned off (audio.enabled)", "audio_disabled")
    server = (cfg.stt_server or "").strip()
    if not server or server not in (getattr(svc.mcp, "servers", None) or {}):
        return _error(501, _NO_STT, "no_stt_backend", "not_implemented")
    try:
        form = await request.form()
    except Exception:                                            # noqa: BLE001
        return _error(400, "send the audio as multipart/form-data with a `file` field",
                      "invalid_request")
    up = form.get("file")
    if up is None or not hasattr(up, "read"):
        return _error(400, "a `file` field with the audio is required", "missing_file")
    data = await up.read()
    if not data:
        return _error(400, "the file is empty", "empty_file")
    if len(data) > cfg.max_audio_mb * 1_000_000:
        return _error(413, f"the file is larger than {cfg.max_audio_mb:g} MB (audio.max_audio_mb)",
                      "file_too_large")
    name = str(getattr(up, "filename", "") or "audio.webm")
    mime = str(getattr(up, "content_type", "") or "") or ma.sniff_mime(data) or "audio/webm"
    language = str(form.get("language") or "auto").strip() or "auto"
    fmt = str(form.get("response_format") or "json").strip().lower()
    if fmt not in ("json", "text", "srt", "vtt", "verbose_json"):
        return _error(400, "response_format must be json, text, srt, vtt or verbose_json",
                      "invalid_response_format")
    url = ma.upload_url(svc)
    if not url:
        return _error(503, "no upload address for the speech-to-text server "
                           "(media.attachments_upload_url)", "no_upload_url", "api_error")
    sha = hashlib.sha256(data).hexdigest()
    a = ma.Attachment(msg=0, kind=ma.kind_of(mime, name) or "audio", data=data, mime=mime,
                      name=name, sha256=sha)
    a.ref = ma.cache_get(sha) or ""
    if not a.ref:
        await ma._upload(url, [a], svc.http)
    if not a.ref:
        return _error(502, f"the upload to {server} failed: {a.error or 'no reference'}",
                      "upload_failed", "api_error")
    try:
        sub = await request_context.mcp_attributed(
            svc.mcp.call_tool_rich(server, cfg.stt_tool, {
                "media": a.ref, "library": cfg.job_library, "language": language}),
            "audio-api", "/v1/audio/transcriptions")
        ids = mg_jobs.job_ids(sub)
        if not ids:
            raise RuntimeError(f"{server}/{cfg.stt_tool} returned no job_id: "
                               f"{(getattr(sub, 'text', '') or '')[:200]}")
        chk = await _wait_job(svc, server, ids[0], cfg.stt_timeout_seconds)
    except Exception as e:                                       # noqa: BLE001
        from ..errors import describe_exception
        return _error(502, f"speech-to-text failed: {describe_exception(e)[:300]}",
                      "stt_failed", "api_error")
    key = {"srt": "srt", "vtt": "vtt"}.get(fmt, "words_json")
    furl = _job_file(chk, key) if fmt in ("srt", "vtt") else _job_file(chk, "words_json", "txt")
    if not furl or not _allowed_host(svc, server, furl):
        return _error(502, f"{server} finished the transcription but listed no {key} file",
                      "stt_failed", "api_error")
    try:
        raw, _ctype = await _fetch(svc, furl, 20_000_000)
    except Exception as e:                                       # noqa: BLE001
        return _error(502, f"could not fetch the transcript ({type(e).__name__})",
                      "stt_failed", "api_error")
    text = raw.decode("utf-8", "replace")
    if fmt in ("srt", "vtt"):
        return PlainTextResponse(text, media_type="text/vtt" if fmt == "vtt" else "text/plain")
    lines, duration = [], None
    if furl == _job_file(chk, "words_json"):
        try:
            doc = _json.loads(text)
            lines = [ln for ln in doc.get("lines") or [] if isinstance(ln, dict)]
            duration = doc.get("duration")
        except ValueError:
            lines = []
        plain = " ".join(str(ln.get("text") or "").strip() for ln in lines).strip()
    else:
        # the txt file: paragraphs with [mm:ss] times in front
        plain = " ".join(re.sub(r"^\s*\[\d{1,2}:\d{2}(?::\d{2})?\]\s*", "", p).strip()
                         for p in text.splitlines() if p.strip())
    if fmt == "text":
        return PlainTextResponse(plain)
    if fmt == "verbose_json":
        return JSONResponse({"task": "transcribe", "language": language, "duration": duration,
                             "text": plain,
                             "segments": [{"id": i, "start": ln.get("start"), "end": ln.get("end"),
                                           "text": ln.get("text") or ""}
                                          for i, ln in enumerate(lines)]})
    return JSONResponse({"text": plain})


@router.post("/v1/audio/translations")
async def translations(request: Request):
    return _error(501, _NO_TRANSLATE, "no_translation_backend", "not_implemented")
