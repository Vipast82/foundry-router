"""Admin web UI backend (design doc §4.9).

UI stack choice: a single static HTML file with vanilla JS calling these JSON
endpoints — runs anywhere, zero build toolchain, nothing to maintain but one
file, which is the best usability-per-dependency for a small internal admin
panel (§2 minimalism).

Mounted on the same FastAPI app ("/ui" + "/admin/api/*"), not a second service.
No auth — internal-network-only posture, stated in the README.

What's live vs. restart-required:
  live      personas, model registry edits, tool enable/disable, guardrail
            values, MCP server list, backend list (pool is rebuilt in place)
  restart   backend_pool.mode, agent_brain.* (brain client is rebuilt live too,
            actually — only server.host/port truly need a restart)
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import logging
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse, Response

from .. import __version__
from ..db import utcnow
from ..objkey import key_of

log = logging.getLogger(__name__)

router = APIRouter()
STATIC_DIR = Path(__file__).resolve().parent / "static"


def _svc(request: Request):
    return request.app.state.services


def _mask(value):
    if isinstance(value, str) and len(value) > 4:
        return value[:2] + "***"
    return "***" if value else value


def _is_masked(value) -> bool:
    """A value that is the UI's masked echo of a stored secret ("ca***" / "***"),
    i.e. the user did not type a new one. Saving it must keep the stored value —
    writing it would replace a working key with five characters."""
    return isinstance(value, str) and value.endswith("***") and len(value) <= 5


class _Bad(ValueError):
    """A setting value a handler refuses (answered 400 with this message)."""


def _num(body: dict, key: str, lo, hi, kind=int):
    """body[key] as an int/float within lo..hi, or _Bad naming the setting.
    A bool is not a number here (True would pass as 1)."""
    v = body[key]
    if isinstance(v, bool):
        raise _Bad(f"{key} must be a number")
    try:
        n = kind(v) if kind is float else int(str(v).strip()) if isinstance(v, str) else int(v)
        if kind is int and isinstance(v, float) and v != int(v):
            raise ValueError
    except (TypeError, ValueError):
        raise _Bad(f"{key} must be {'a whole number' if kind is int else 'a number'}") from None
    if (lo is not None and n < lo) or (hi is not None and n > hi):
        raise _Bad(f"{key} must be from {lo} to {hi}")
    return n


def _flag(body: dict, key: str) -> bool:
    v = body[key]
    if not isinstance(v, bool):
        raise _Bad(f"{key} must be true or false")
    return v


def _str_list(v, key: str, lower: bool = False) -> list:
    """A list of strings, or text with one per line / comma-separated."""
    if isinstance(v, str):
        v = v.replace("\n", ",").split(",")
    if not isinstance(v, list) or not all(isinstance(x, (str, int, float)) for x in v):
        raise _Bad(f"{key} must be a list of names")
    out = [str(x).strip() for x in v if str(x).strip()]
    return [x.lower() for x in out] if lower else out


def _str_map(v, key: str) -> dict:
    """{name: value} strings, or text with one "name: value" per line."""
    if isinstance(v, str):
        parsed = {}
        for line in v.splitlines():
            if not line.strip():
                continue
            k, sep, val = line.partition(":")
            if not sep or not k.strip() or not val.strip():
                raise _Bad(f"{key}: {line.strip()!r} is not 'name: value'")
            parsed[k.strip()] = val.strip()
        v = parsed
    if not isinstance(v, dict):
        raise _Bad(f"{key} must be {{name: value}}")
    return {str(k).strip(): str(x).strip() for k, x in v.items()
            if str(k).strip() and str(x).strip()}


def _save_or_400(svc, mutate):
    """config_store.save(mutate); a document the config model refuses is
    answered 400 with the reason (the store has already put the old one back)."""
    from ..usage_stop import UsageLimitRefused
    try:
        svc.config_store.save(mutate)
    except UsageLimitRefused:
        raise                                    # main.py answers it: the page asks for the key
    except Exception as e:                                        # noqa: BLE001
        from ..errors import describe_exception
        return JSONResponse({"error": describe_exception(e)}, status_code=400)
    return None


# only the settings whose control is new in v0.181.295; the older ones keep what they took
_BRAIN_INTS = {"worker_tool_result_chars": (0, 10_000_000), "max_tokens": (1, 10_000_000),
               "heartbeat_first_visible_seconds": (0, 3600)}


def _brain_checks(updates: dict):
    """v0.181.295: type and range checks for the brain settings a control was
    added for. Returns the error text, or None; normalises in place."""
    try:
        for k, (lo, hi) in _BRAIN_INTS.items():
            if k in updates:
                updates[k] = _num(updates, k, lo, hi)
        if "prefill_progress_lines" in updates:
            updates["prefill_progress_lines"] = _flag(updates, "prefill_progress_lines")
        if "keep_alive" in updates:
            ka = updates["keep_alive"]
            if isinstance(ka, bool) or not isinstance(ka, (int, str)):
                raise _Bad("keep_alive must be a number of seconds (-1 = always) or a "
                           "duration such as 30m")
            if isinstance(ka, str):
                ka = ka.strip()
                if not ka:
                    raise _Bad("keep_alive must not be empty (-1 keeps the model loaded)")
                if ka.lstrip("-").isdigit():
                    ka = int(ka)
            updates["keep_alive"] = ka
        if "meridian_profile" in updates:
            mp = updates["meridian_profile"]
            if mp is not None and not isinstance(mp, str):
                raise _Bad("meridian_profile must be a profile name")
            updates["meridian_profile"] = (mp or "").strip() or None
        if "options" in updates and not isinstance(updates["options"], dict):
            raise _Bad("options must be a JSON object, e.g. {\"num_ctx\": 8192}")
        if "api_key" in updates and updates["api_key"] is not None \
                and not isinstance(updates["api_key"], str):
            raise _Bad("api_key must be text")
    except _Bad as e:
        return str(e)
    return None


# --------------------------------------------------------------------------- #
# Page                                                                        #
# --------------------------------------------------------------------------- #

@router.get("/ui")
async def ui_page(request: Request):
    # v0.181.315: while users are on the signed-in page is never framed by another page
    ua = getattr(request.app.state.services.config_store.config, "users_auth", None)
    headers = {"X-Frame-Options": "DENY", "Content-Security-Policy": "frame-ancestors 'none'"} \
        if getattr(ua, "enabled", False) else None
    return FileResponse(STATIC_DIR / "index.html", media_type="text/html", headers=headers)


# The shared UI kit (v0.181.120): styles and behaviour used by every page.
@router.get("/ui/kit.css")
async def ui_kit_css():
    return FileResponse(STATIC_DIR / "kit.css", media_type="text/css",
                        headers={"cache-control": "no-cache"})


# v0.181.301 "Forge, refined": the shared palette, elevations and controls of every page.
@router.get("/ui/forge.css")
async def ui_forge_css():
    return FileResponse(STATIC_DIR / "forge.css", media_type="text/css",
                        headers={"cache-control": "no-cache"})


# v0.181.402: the live dashboard
@router.get("/ui/dash.css")
async def ui_dash_css():
    return FileResponse(STATIC_DIR / "dash.css", media_type="text/css",
                        headers={"cache-control": "no-cache"})


@router.get("/ui/dash.js")
async def ui_dash_js():
    return FileResponse(STATIC_DIR / "dash.js", media_type="text/javascript",
                        headers={"cache-control": "no-cache"})


# v0.181.402: its looks, and the free fonts of five of them (SIL Open Font License, each with its
# licence): the page asks the internet for nothing
@router.get("/ui/dash_looks.js")
async def ui_dash_looks_js():
    return FileResponse(STATIC_DIR / "dash_looks.js", media_type="text/javascript",
                        headers={"cache-control": "no-cache"})


# v0.181.408: its detail pages
@router.get("/ui/dash_deep.js")
async def ui_dash_deep_js():
    return FileResponse(STATIC_DIR / "dash_deep.js", media_type="text/javascript",
                        headers={"cache-control": "no-cache"})


@router.get("/ui/styles.css")
async def ui_styles_css():
    return FileResponse(STATIC_DIR / "styles.css", media_type="text/css",
                        headers={"cache-control": "no-cache"})


# v0.181.410: the dashboard's style on the other pages. What the router says for the browsers where
# nobody chose stands in front, so no page is drawn in one style and then in another. The words come
# from the lists in dash_store.py, never from what was stored.
@router.get("/ui/look.js")
async def ui_look_js(request: Request):
    from ..dash_store import settings
    s = settings(request.app.state.services.db)
    says = json.dumps({k: s[k] for k in ("style", "mode", "pages")})
    return Response(f"window.__look = {says};\n" + (STATIC_DIR / "look.js").read_text(encoding="utf-8"),
                    media_type="text/javascript", headers={"cache-control": "no-cache"})


FONTS = ("ChakraPetch-Regular.ttf", "ChakraPetch-SemiBold.ttf", "Oxanium.ttf", "Manrope.ttf",
         "JetBrainsMono.ttf", "Overpass.ttf", "OFL-ChakraPetch.txt", "OFL-Oxanium.txt",
         "OFL-Manrope.txt", "OFL-JetBrainsMono.txt", "OFL-Overpass.txt")


@router.get("/ui/fonts/{name}")
async def ui_font(name: str):
    if name not in FONTS:
        return JSONResponse({"error": "no such font"}, status_code=404)
    return FileResponse(STATIC_DIR / "fonts" / name,
                        media_type="font/ttf" if name.endswith(".ttf") else "text/plain",
                        headers={"cache-control": "public, max-age=604800"})


@router.get("/ui/update.js")
async def ui_update_js():
    return FileResponse(STATIC_DIR / "update.js", media_type="text/javascript",
                        headers={"cache-control": "no-cache"})


@router.get("/ui/stopbox.js")
async def ui_stopbox_js():
    return FileResponse(STATIC_DIR / "stopbox.js", media_type="text/javascript",
                        headers={"cache-control": "no-cache"})


@router.get("/ui/owner_watch.js")
async def ui_owner_watch_js():
    return FileResponse(STATIC_DIR / "owner_watch.js", media_type="text/javascript",
                        headers={"cache-control": "no-cache"})


@router.get("/ui/owner_compare.js")
async def ui_owner_compare_js():
    return FileResponse(STATIC_DIR / "owner_compare.js", media_type="text/javascript",
                        headers={"cache-control": "no-cache"})


@router.get("/ui/owner_acts.js")
async def ui_owner_acts_js():
    return FileResponse(STATIC_DIR / "owner_acts.js", media_type="text/javascript",
                        headers={"cache-control": "no-cache"})


@router.get("/ui/owner_jobs.js")
async def ui_owner_jobs_js():
    return FileResponse(STATIC_DIR / "owner_jobs.js", media_type="text/javascript",
                        headers={"cache-control": "no-cache"})


@router.get("/ui/kit.js")
async def ui_kit_js():
    return FileResponse(STATIC_DIR / "kit.js", media_type="text/javascript",
                        headers={"cache-control": "no-cache"})


# --------------------------------------------------------------------------- #
# Status / backends (§4.9 item 1)                                             #
# --------------------------------------------------------------------------- #

@router.get("/admin/api/status")
async def status(request: Request):
    svc = _svc(request)
    cfg = svc.config_store.config
    return {
        "version": __version__,
        "pool_mode": cfg.backend_pool.mode,
        "guardrail_authority": cfg.guardrails.authority,
        "brain": {"provider": cfg.agent_brain.provider, "model": cfg.agent_brain.model,
                  "endpoint": cfg.agent_brain.endpoint,
                  "health": getattr(svc, "_brain_health", None),
                  **svc.brain.mode_status()},
        "backends": svc.pool.backend_status(),
        "tool_count": len(svc.tool_registry.enabled()),
        "last_tool_sync": svc.tool_registry.last_sync,
        "mcp_servers": [s.name for s in cfg.mcp_servers],
        # the web UI opens the first-run wizard (/ui/setup) while this is false
        "setup_completed": bool(cfg.setup.completed),
        # v0.181.407: whether an alert reaches anybody who does not look here, and which critical
        # ones nobody has read
        "alerts": {"leaves_page": bool(cfg.alerts.enabled and svc.alerts.places(cfg.alerts)),
                   "unread": [a["title"] for a in svc.alerts.unread()[:3]]},
    }


@router.get("/admin/api/config")
async def get_config(request: Request):
    svc = _svc(request)
    cfg = svc.config_store.config.model_dump()
    for b in cfg.get("backend_pool", {}).get("internal", {}).get("backends", []):
        if b.get("api_key"):
            b["api_key"] = _mask(b["api_key"])
        if b.get("management_key"):
            b["management_key"] = _mask(b["management_key"])
    if cfg.get("agent_brain", {}).get("api_key"):
        cfg["agent_brain"]["api_key"] = _mask(cfg["agent_brain"]["api_key"])
    if cfg.get("backend_pool", {}).get("litellm", {}).get("api_key"):
        cfg["backend_pool"]["litellm"]["api_key"] = _mask(cfg["backend_pool"]["litellm"]["api_key"])
    if cfg.get("mcp_aggregator", {}).get("token"):
        cfg["mcp_aggregator"]["token"] = _mask(cfg["mcp_aggregator"]["token"])
    for a in cfg.get("a2a", {}).get("agents") or []:
        if a.get("token"):
            a["token"] = _mask(a["token"])
    if cfg.get("training_capture", {}).get("archive_smb_password"):
        cfg["training_capture"]["archive_smb_password"] = _mask(
            cfg["training_capture"]["archive_smb_password"])
    for c in cfg.get("clients") or []:
        # client keys are secrets too (managed ones are only a hash, still hidden)
        for k in ("key", "key_hash"):
            if c.get(k):
                c[k] = _mask(c[k])
    # v0.181.294: these went out in clear (values are ${VAR}-expanded)
    for a in cfg.get("agents") or []:
        for k in ("api_key", "caller_token"):
            if a.get(k):
                a[k] = _mask(a[k])
    for w in (cfg.get("alerts") or {}).get("ways") or []:
        if w.get("webhook_token"):
            w["webhook_token"] = _mask(w["webhook_token"])
    if (cfg.get("semantic_cache") or {}).get("embed_api_key"):
        cfg["semantic_cache"]["embed_api_key"] = _mask(cfg["semantic_cache"]["embed_api_key"])
    for m in cfg.get("mcp_servers") or []:
        m["headers"] = _mask_headers(m.get("headers"))
    return cfg


def _mask_headers(headers):
    """MCP server headers carry credentials (Authorization, X-Api-Key): names
    shown, values masked."""
    if not isinstance(headers, dict):
        return headers
    return {k: _mask(v) for k, v in headers.items()}


@router.post("/admin/api/config/backends")
async def set_backends(request: Request):
    """Replace the internal backend list. Send api_key as a ${VAR} reference,
    not the secret itself — the value is written verbatim into config.yaml."""
    svc = _svc(request)
    backends = await request.json()
    if not isinstance(backends, list):
        return JSONResponse({"error": "expected a JSON list of backends"}, status_code=400)
    for b in backends:
        if not all(b.get(k) for k in ("name", "type", "url")):
            return JSONResponse({"error": "each backend needs name, type, url"},
                                status_code=400)

    def mutate(raw):
        internal = raw.setdefault("backend_pool", {}).setdefault("internal", {})
        stored = {x.get("name"): x for x in (internal.get("backends") or [])
                  if isinstance(x, dict)}
        for b in backends:
            for k in ("api_key", "management_key"):
                if _is_masked(b.get(k)):
                    # The editor shows keys masked; keep the stored value (as
                    # written in config.yaml, ${VAR} reference included) for an
                    # unchanged one. Under a new name there is none: never saved as empty.
                    had = (stored.get(b.get("name")) or {}).get(k)
                    if not had:
                        raise ValueError(f"backend {b.get('name')!r}: its {k} is masked and no backend of that "
                                         "name has one stored: type the key, or its ${NAME}, again")
                    b[k] = had
        internal["backends"] = backends
    try:
        svc.config_store.save(mutate)
    except ValueError as e:
        return JSONResponse({"error": str(e)[:600]}, status_code=400)
    await svc.rebuild_pool()
    return {"ok": True, "backends": svc.pool.backend_status(),
            "notes": await _kind_notes(svc)}


async def _kind_notes(svc) -> list[str]:
    """What a person who just saved the backends should know: a kind that does not fit
    (v0.181.403). Nothing is refused or changed."""
    from ..usage_guard import wrong_kind
    out = []
    for name, s in (getattr(svc.pool, "backends", None) or {}).items():
        try:
            why = await wrong_kind(svc, s.config)
        except Exception:                                          # noqa: BLE001
            why = ""
        if why:
            out.append(f"{name}: {why}")
    from ..connections import notes
    store = svc.config_store
    return out + notes(getattr(store, "before_save", None), store.config, svc.pool)


@router.get("/admin/api/backends/cache")
async def backends_cache(request: Request):
    """How much each backend's follow-up calls took from the prompt cache in the last 24 hours."""
    return {"backends": await asyncio.to_thread(_svc(request).usage_guard.cache_shares)}


@router.post("/admin/api/backends/enabled")
async def set_backend_enabled(request: Request):
    """Park / unpark one backend: {"name": ..., "enabled": bool}. A disabled
    backend stays in config.yaml but is never probed, routed to or alerted on."""
    from .. import router_ops
    svc = _svc(request)
    body = await request.json()
    try:
        status = await router_ops.set_backend_enabled(svc, body.get("name"),
                                                      bool(body.get("enabled")))
    except router_ops.OpError as e:
        return JSONResponse({"error": str(e)}, status_code=e.status)
    return {"ok": True, "backends": status}


@router.post("/admin/api/config/pool_mode")
async def set_pool_mode(request: Request):
    svc = _svc(request)
    body = await request.json()
    mode = body.get("mode")
    if mode not in ("internal", "olla", "litellm"):
        return JSONResponse({"error": "mode must be internal|olla|litellm"}, status_code=400)

    def mutate(raw):
        raw.setdefault("backend_pool", {})["mode"] = mode
        if mode == "olla" and body.get("url"):
            raw["backend_pool"].setdefault("olla", {})["url"] = body["url"]
        if mode == "litellm" and body.get("url"):
            raw["backend_pool"].setdefault("litellm", {})["url"] = body["url"]
    svc.config_store.save(mutate)
    await svc.rebuild_pool()
    return {"ok": True, "mode": mode}


_POOL_INTS = {"health_check_interval_seconds": (5, 3600), "failure_threshold": (1, 100),
              "cooldown_seconds": (0, 86400)}


@router.post("/admin/api/config/pool")
async def set_pool_settings(request: Request):
    """v0.181.295: the pool's health check and circuit breaker, whether a paid connection
    may take over from a subscription, and the olla / litellm proxy addresses:
    {paid_may_take_over, health_check_interval_seconds, failure_threshold,
    cooldown_seconds, olla: {url}, litellm: {url, api_key}}. The health and
    breaker values apply live; a proxy address the active mode uses rebuilds
    the pool. A blank or masked litellm api_key keeps the stored one."""
    svc = _svc(request)
    body = await request.json()
    if not isinstance(body, dict):
        return JSONResponse({"error": "expected a JSON object"}, status_code=400)
    top: dict = {}
    proxies: dict = {}
    try:
        for k, (lo, hi) in _POOL_INTS.items():
            if k in body:
                top[k] = _num(body, k, lo, hi)
        if "paid_may_take_over" in body:          # v0.181.406: on only by the owner (guard_save)
            if not isinstance(body["paid_may_take_over"], bool):
                raise _Bad("paid_may_take_over must be true or false")
            top["paid_may_take_over"] = body["paid_may_take_over"]
        for proxy, keys in (("olla", ("url",)), ("litellm", ("url", "api_key"))):
            sub = body.get(proxy)
            if sub is None:
                continue
            if not isinstance(sub, dict):
                raise _Bad(f"{proxy} must be an object")
            for k in keys:
                if k not in sub:
                    continue
                v = sub[k]
                if v is not None and not isinstance(v, str):
                    raise _Bad(f"{proxy}.{k} must be text")
                v = (v or "").strip()
                if k == "url":
                    if not v.startswith(("http://", "https://")):
                        raise _Bad(f"{proxy}.url must start with http:// or https://")
                elif not v or _is_masked(v):
                    continue                      # blank or the masked echo keeps the key
                proxies.setdefault(proxy, {})[k] = v
            if (body.get(proxy) or {}).get("api_key_clear"):
                proxies.setdefault(proxy, {})["api_key"] = None
    except _Bad as e:
        return JSONResponse({"error": str(e)}, status_code=400)

    def mutate(raw):
        bp = raw.setdefault("backend_pool", {})
        bp.update(top)
        for proxy, vals in proxies.items():
            sub = bp.get(proxy)
            if not isinstance(sub, dict):
                sub = bp[proxy] = {}
            sub.update(vals)
    bad = _save_or_400(svc, mutate)
    if bad is not None:
        return bad
    cfg = svc.config_store.config
    if cfg.backend_pool.mode in proxies:
        await svc.rebuild_pool()                  # the active proxy's address or key changed
    elif hasattr(svc.pool, "cfg"):
        svc.pool.cfg = cfg.backend_pool           # health and breaker values, live
    out = cfg.backend_pool.model_dump(exclude={"internal"})
    if out.get("litellm", {}).get("api_key"):
        out["litellm"]["api_key"] = _mask(out["litellm"]["api_key"])
    return {"ok": True, "backend_pool": out}


@router.post("/admin/api/config/server")
async def set_server_settings(request: Request):
    """v0.181.295: {cors_origins: ["*" | "http(s)://host[:port]", ...],
    list_embedding_models: bool}. The embedding-model listing is live; CORS is
    set up when the router starts, so a change to it needs a restart.
    server.host / server.port are the container's bind address and stay in
    config.yaml / compose."""
    svc = _svc(request)
    body = await request.json()
    if not isinstance(body, dict):
        return JSONResponse({"error": "expected a JSON object"}, status_code=400)
    updates: dict = {}
    try:
        if "cors_origins" in body:
            origins = _str_list(body["cors_origins"], "cors_origins")
            for o in origins:
                if o != "*" and not o.startswith(("http://", "https://")):
                    raise _Bad(f"cors_origins: {o!r} must be * or start with http:// or https://")
            updates["cors_origins"] = [o.rstrip("/") for o in origins]
        if "list_embedding_models" in body:
            updates["list_embedding_models"] = _flag(body, "list_embedding_models")
    except _Bad as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    before = list(svc.config_store.config.server.cors_origins)

    def mutate(raw):
        raw.setdefault("server", {}).update(updates)
    bad = _save_or_400(svc, mutate)
    if bad is not None:
        return bad
    cfg = svc.config_store.config.server
    return {"ok": True, "server": {"cors_origins": cfg.cors_origins,
                                   "list_embedding_models": cfg.list_embedding_models},
            "restart_required": "cors_origins" in updates and cfg.cors_origins != before}


_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


@router.post("/admin/api/config/logging")
async def set_logging(request: Request):
    """v0.181.295: {level}: the lowest level the app logs (Dev log, container
    log). Applied at once and kept for the next start."""
    svc = _svc(request)
    body = await request.json()
    level = str((body or {}).get("level") or "").strip().upper()
    if level not in _LOG_LEVELS:
        return JSONResponse({"error": "level must be one of " + ", ".join(_LOG_LEVELS)},
                            status_code=400)

    def mutate(raw):
        raw.setdefault("logging", {})["level"] = level
    bad = _save_or_400(svc, mutate)
    if bad is not None:
        return bad
    logging.getLogger().setLevel(getattr(logging, level))
    return {"ok": True, "level": level}


@router.post("/admin/api/config/tool_sync")
async def set_tool_sync(request: Request):
    """v0.181.295: {periodic_seconds}: how often the tool registry is rebuilt
    from the backends and MCP servers. Used from the next round of the loop."""
    svc = _svc(request)
    body = await request.json()
    try:
        secs = _num(body or {}, "periodic_seconds", 30, 86400)
    except (_Bad, KeyError) as e:
        msg = str(e) if isinstance(e, _Bad) else "periodic_seconds is required"
        return JSONResponse({"error": msg}, status_code=400)

    def mutate(raw):
        raw.setdefault("tool_sync", {})["periodic_seconds"] = secs
    bad = _save_or_400(svc, mutate)
    if bad is not None:
        return bad
    return {"ok": True, "periodic_seconds": secs}


@router.post("/admin/api/config/registry")
async def set_registry(request: Request):
    """v0.181.295: {openrouter_poll_hours}: how often OpenRouter's public model
    list (names, prices, context) is read into the model registry. The research
    settings have their own route (config/research)."""
    svc = _svc(request)
    body = await request.json()
    try:
        hours = _num(body or {}, "openrouter_poll_hours", 1, 720)
    except (_Bad, KeyError) as e:
        msg = str(e) if isinstance(e, _Bad) else "openrouter_poll_hours is required"
        return JSONResponse({"error": msg}, status_code=400)

    def mutate(raw):
        raw.setdefault("registry", {})["openrouter_poll_hours"] = hours
    bad = _save_or_400(svc, mutate)
    if bad is not None:
        return bad
    return {"ok": True, "openrouter_poll_hours": hours}


@router.post("/admin/api/config/persona_profiles")
async def set_persona_profiles(request: Request):
    """v0.181.295: {persona_profiles: [profile id, ...]}: the default persona
    sets applied at every start (missing personas created, untouched ones
    updated, edited ones left alone)."""
    from .. import profiles
    svc = _svc(request)
    body = await request.json()
    try:
        ids = _str_list((body or {}).get("persona_profiles", []), "persona_profiles")
    except _Bad as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    unknown = [i for i in ids if not profiles.known(i)]
    if unknown:
        return JSONResponse({"error": "unknown profile(s): " + ", ".join(unknown)},
                            status_code=400)
    # v0.181.304: an old id (animaluprising-kilo) is saved as its new id (kilo-default)
    ids = list(dict.fromkeys(profiles.canonical(i) for i in ids))

    def mutate(raw):
        raw["persona_profiles"] = ids
    bad = _save_or_400(svc, mutate)
    if bad is not None:
        return bad
    return {"ok": True, "persona_profiles": ids}


@router.post("/admin/api/config/brain")
async def set_brain(request: Request):
    svc = _svc(request)
    body = await request.json()
    allowed = {"provider", "endpoint", "model", "api_key", "keep_alive", "max_tokens",
               "tool_result_limit_chars", "mcp_result_limit_chars", "worker_max_tokens",
               "user_input_preview_chars", "heartbeat_seconds", "worker_keep_alive",
               "direct_stream", "direct_stream_heartbeat_seconds",
               "direct_stream_stall_seconds", "heartbeat_visible_seconds",
               "context_guard", "context_guard_reserve_tokens", "context_guard_sticky",
               "stream_worker_reasoning", "reasoning_effort", "sampling_defaults",
               "routing_mode", "worker_tool_result_chars", "worker_tool_max_steps",
               "main_return_idle_seconds", "main_return_max_tokens", "main_max_tries",
               "stream_answers", "main_progress_seconds", "helpers_parallel",
               "no_think_with_tools", "buffered_keepalive_seconds",
               # v0.181.295: every brain setting has a control
               "heartbeat_first_visible_seconds", "prefill_progress_lines",
               "meridian_profile", "options"}
    updates = {k: v for k, v in body.items() if k in allowed}
    if "api_key" in updates and (_is_masked(updates["api_key"]) or updates["api_key"] in ("", None)):
        updates.pop("api_key")                       # masked echo or blank: keep the stored key
    if body.get("api_key_clear"):
        updates["api_key"] = None
    if updates.get("routing_mode") not in (None, "auto", "brain", "passthrough"):
        return JSONResponse({"error": "routing_mode must be auto, brain or passthrough"},
                            status_code=400)
    err = _brain_checks(updates)
    if err:
        return JSONResponse({"error": err}, status_code=400)

    def mutate(raw):
        raw.setdefault("agent_brain", {}).update(updates)
    bad = _save_or_400(svc, mutate)
    if bad is not None:
        return bad
    svc.rebuild_brain()
    if "routing_mode" in updates:
        svc.db.log_event("info", "admin", f"routing mode set to {updates['routing_mode']}")
    return {"ok": True}


@router.post("/admin/api/config/backend-timeout")
async def set_backend_timeout(request: Request):
    """The httpx read timeout for backend (Ollama/Claude) calls — the max gap
    Foundry waits for the next streamed token before giving up (ReadTimeout).
    Baked into the shared client at startup, so a change needs a restart."""
    svc = _svc(request)
    body = await request.json()
    try:
        secs = int(body.get("request_timeout_seconds"))
    except (TypeError, ValueError):
        return JSONResponse({"error": "request_timeout_seconds must be an integer"},
                            status_code=400)
    if secs < 30:
        return JSONResponse({"error": "request_timeout_seconds must be >= 30"},
                            status_code=400)

    def mutate(raw):
        raw.setdefault("backend_pool", {})["request_timeout_seconds"] = secs
    svc.config_store.save(mutate)
    return {"ok": True, "restart_required": True}


@router.get("/admin/api/mcp-aggregator")
async def mcp_aggregator_status(request: Request):
    """Current Foundry-MCP endpoints + a paste-ready AnythingLLM config block."""
    return _svc(request).mcp_aggregator.describe()


@router.get("/admin/api/activity")
async def activity(request: Request):
    """Live snapshot of what's running right now: models with a call in flight,
    MCP tools mid-execution (e.g. a multi-minute music generation), and which
    models are resident in VRAM. The basis for the operator activity view and
    load-aware decisions."""
    svc = _svc(request)
    try:
        loaded = sorted(await svc.pool.loaded_models())
    except Exception:
        loaded = []
    try:
        loaded_detail = await svc.pool.loaded_models_detail()
    except Exception:
        loaded_detail = []
    # Brain: its own model/endpoint, cached health, and (Ollama brains) whether
    # it's warm + how much VRAM it holds.
    bcfg = svc.config_store.config.agent_brain
    brain = {"model": bcfg.model, "provider": bcfg.provider,
             "health": getattr(svc, "_brain_health", None),
             **svc.brain.mode_status(),
             **(await svc.brain.loaded_detail())}
    backends = [{"name": b["name"], "type": b["type"], "flavor": b.get("flavor") or "",
                 "healthy": b["healthy"], "enabled": b.get("enabled", True),
                 "models": len(b.get("models") or []),
                 "last_error": b.get("last_error") or ""}
                for b in svc.pool.backend_status()]
    # Recent finished requests (a short tail) so the Live view shows what just
    # completed alongside what's running.
    recent = svc.db.query(
        "SELECT ts, persona, client_model, mode, status, duration_ms, models_used "
        "FROM request_log ORDER BY id DESC LIMIT 8")

    from ..perf_history import MAX_ESTIMATED_DECODE_TPS
    # Measured performance per model (decode + prefill tok/s, cold-load, and the
    # last-call snapshot), joined onto what's active/loaded so the Live view shows
    # it at a glance. Backend-agnostic: identical numbers whether the call was
    # served by Ollama or llama.cpp.
    # Per-model EFFECTIVE tok/s over a recent window: output tokens ÷ wall time
    # of the requests that used the model (end-to-end, incl. prefill + queue).
    # This is the rate the operator actually experiences, shown next to the pure
    # decode rate so the gap between them (prefill/queue overhead) is visible.
    # Sourced from perf_samples (one row per MODEL call, with its own wall time)
    # rather than request_log, so an agent-mode request's brain/tool time isn't
    # charged to the worker model — and so clearing perf data resets it too.
    eff_rows = svc.db.query(
        "SELECT model, SUM(completion_tokens) AS tok, SUM(wall_ms) AS ms FROM "
        "(SELECT model, completion_tokens, wall_ms FROM perf_samples "
        " WHERE wall_ms IS NOT NULL ORDER BY id DESC LIMIT 300) GROUP BY model")
    _eff: dict = {r["model"]: {"tok": int(r["tok"] or 0), "ms": int(r["ms"] or 0)}
                  for r in eff_rows if r.get("model")}
    # Where each model's latest timing came from — "estimated" (router-timed
    # stream: vLLM/OpenRouter report no per-request timings) is flagged in the UI.
    _tsrc = {r["model"]: r.get("timing_src") or "" for r in svc.db.query(
        "SELECT model, timing_src FROM perf_samples WHERE id IN "
        # the newest 20,000 calls, not every row: the Live page asks for this every few seconds
        "(SELECT MAX(id) FROM perf_samples WHERE decode_tps IS NOT NULL AND "
        " id > (SELECT MAX(id) FROM perf_samples) - 20000 GROUP BY model)")}

    def _eff_tps(model_id):
        a = _eff.get(model_id)
        return round(a["tok"] / (a["ms"] / 1000), 1) if a and a["ms"] else 0.0

    def _real(model_id, tps):
        """0 for a speed worked out from an answer that arrived in one go (v0.181.402)."""
        return 0.0 if tps > MAX_ESTIMATED_DECODE_TPS and _tsrc.get(model_id) != "server" else tps

    def _perf(model_id):
        row = svc.registry.get(model_id) or {}

        def r1(k):
            v = row.get(k) or 0.0
            return round(_real(model_id, v) if k in ("eval_tps_avg", "last_eval_tps") else v, 1)
        return {
            "decode_tps": r1("eval_tps_avg"),
            "prompt_tps": r1("prompt_tps_avg"),
            # end-to-end effective rate for this model over the recent window
            "eff_tps": _eff_tps(model_id),
            # wall time (ms): decode = generation time, prefill = context-processing
            # time (~TTFT on a warm model). "how long" next to "how fast".
            "decode_ms": round(row.get("decode_ms_avg") or 0.0),
            "prefill_ms": round(row.get("prefill_ms_avg") or 0.0),
            "last_decode_ms": round(row.get("last_decode_ms") or 0.0),
            "last_prefill_ms": round(row.get("last_prefill_ms") or 0.0),
            "cold_load_ms": round(row.get("cold_load_ms_avg") or 0.0),
            "ttft_ms": round(row.get("ttft_ms_avg") or 0.0),
            "last_ttft_ms": round(row.get("last_ttft_ms") or 0.0),
            "last_decode_tps": r1("last_eval_tps"),
            "last_prompt_tps": r1("last_prompt_tps"),
            "last_cold_load_ms": round(row.get("last_cold_load_ms") or 0.0),
            "last_prompt_tokens": row.get("last_prompt_tokens") or 0,
            "last_eval_tokens": row.get("last_eval_tokens") or 0,
            # trained context window (tokens) — used in the VRAM/context cell.
            "context_length": row.get("context_length") or 0,
            "samples": row.get("eval_samples") or 0,
            "truncations": row.get("truncations") or 0,
            "last_finish": row.get("last_finish_reason") or "",
            "last_at": row.get("last_inference_at") or "",
            # Speculative-decoding acceptance (llama.cpp draft model). Rate is
            # token-weighted across the accumulated totals; None when this model
            # has never run speculation (no draft model / backend can't report),
            # so the UI can hide the stat instead of showing a misleading 0%.
            "spec_accept_pct": (
                round(100.0 * (row.get("spec_accept_total") or 0)
                      / row["spec_draft_total"], 1)
                if row.get("spec_draft_total") else None),
            "last_spec_accept_pct": (round(row["last_spec_accept_pct"], 1)
                                     if row.get("last_spec_accept_pct") is not None
                                     else None),
            "spec_samples": row.get("spec_samples") or 0,
            "spec_draft_total": row.get("spec_draft_total") or 0,
            # KV prefix-cache hit rate — cached prompt tokens / prompt tokens,
            # token-weighted. None until a call reports cache telemetry.
            "cache_hit_pct": (
                round(100.0 * (row.get("cache_hit_total") or 0)
                      / row["cache_prompt_total"], 1)
                if row.get("cache_prompt_total") else None),
            "last_cache_hit_pct": (round(row["last_cache_hit_pct"], 1)
                                   if row.get("last_cache_hit_pct") is not None
                                   else None),
            "cache_samples": row.get("cache_samples") or 0,
            "timing_src": _tsrc.get(model_id, ""),
        }

    active_models = svc.pool.active_calls()
    for m in active_models:
        m["perf"] = _perf(m["model"])
        m["tps"] = m["perf"]["decode_tps"]            # back-compat
    for ld in loaded_detail:
        ld["perf"] = _perf(ld["model"])
        ld["tps"] = ld["perf"]["decode_tps"]

    # Rolling recent-performance summary + per-tool aggregate over a short window,
    # so the dashboard shows throughput and where time/failures go without opening
    # the logs. One small query; JSON is parsed here, not in the browser.
    import json as _json
    window = svc.db.query(
        "SELECT status, duration_ms, models_used, tool_calls FROM request_log "
        "ORDER BY id DESC LIMIT 40")
    tok_total = dur_total = ok = err = 0
    tools_agg: dict = {}
    series: list = []          # chronological per-request points for the sparklines
    for r in window:
        if r.get("status") == "ok":
            ok += 1
        elif r.get("status") == "error":
            err += 1
        rdur = int(r.get("duration_ms") or 0)
        dur_total += rdur
        rtok = 0
        try:
            for m in _json.loads(r.get("models_used") or "[]"):
                ct = int(m.get("completion_tokens") or 0)
                tok_total += ct
                rtok += ct
        except (ValueError, TypeError):
            pass
        # one point per request: effective tok/s and wall seconds (only ok rows
        # with real numbers, so the sparkline traces genuine throughput/latency).
        if r.get("status") == "ok" and rdur > 0:
            series.append({"eff": round(rtok / (rdur / 1000), 1),
                           "s": round(rdur / 1000, 2)})
        try:
            for tc in _json.loads(r.get("tool_calls") or "[]"):
                key = f"{tc.get('server', '')}/{tc.get('tool', '')}"
                agg = tools_agg.setdefault(key, {"tool": key, "count": 0,
                                                 "ms_total": 0, "fails": 0})
                agg["count"] += 1
                agg["ms_total"] += int(tc.get("duration_ms") or 0)
                if tc.get("ok") is False:
                    agg["fails"] += 1
        except (ValueError, TypeError):
            pass
    tool_stats = sorted(
        ({"tool": v["tool"], "count": v["count"], "fails": v["fails"],
          "avg_ms": round(v["ms_total"] / v["count"]) if v["count"] else 0}
         for v in tools_agg.values()),
        key=lambda t: t["count"], reverse=True)[:8]
    trunc_total = (svc.db.query_one(
        "SELECT COALESCE(SUM(truncations),0) AS t FROM models") or {}).get("t") or 0
    # Session DECODE rate, shown beside the effective rate so the gap between them
    # (all the prefill + queue + tool time that decode tok/s hides) is legible.
    # Token-weighted across the models that ran in the window, using each model's
    # measured decode rate; models with no rate yet just don't contribute.
    dec_tok = dec_time = 0.0
    for mid, agg in _eff.items():
        dtps = _real(mid, (svc.registry.get(mid) or {}).get("eval_tps_avg") or 0)
        if dtps and agg["tok"]:
            dec_tok += agg["tok"]
            dec_time += agg["tok"] / dtps
    summary = {
        "window": len(window),
        # Effective throughput = output tokens / wall time across the window
        # (includes prefill + queue, so it reads lower than pure decode tok/s —
        # it's the real end-to-end rate the operator experiences).
        "eff_tps": round(tok_total / (dur_total / 1000), 1) if dur_total else 0,
        # Pure decode rate over the same traffic — what the GPU sustains once
        # generating, with prefill/queue removed. eff_tps < decode_tps always.
        "decode_tps": round(dec_tok / dec_time, 1) if dec_time else 0,
        "avg_s": round(dur_total / 1000 / len(window), 1) if window else 0,
        "ok": ok, "err": err, "out_tokens": tok_total,
        "truncations_total": int(trunc_total),
        # Oldest→newest per-request points for the inline sparklines.
        "series": list(reversed(series)),
    }

    # Engine-level telemetry straight from llama.cpp / vLLM (/metrics, /slots):
    # KV-cache fill, queue depth, busy slots, preemptions, lifetime throughput.
    try:
        servers = await svc.pool.server_metrics()
    except Exception:
        servers = []
    servers = sorted(servers + await _cliproxy_servers(svc), key=lambda s: s.get("backend") or "")
    from .. import perf_history as _ph
    return {"models": active_models,
            # each in-flight call with its request id — the same id + clock
            # the client's "still working" line shows
            "calls": getattr(svc.pool, "active_requests", lambda: [])(),
            "version": __import__("foundry_router").__version__,
            "servers": servers,
            "run_label": _ph.get_run_label(svc.db),
            "tools": svc.mcp.active_calls(),
            "loaded": loaded,
            "loaded_detail": loaded_detail,
            "brain": brain,
            "backends": backends,
            "recent": recent,
            "summary": summary,
            "tool_stats": tool_stats}


@router.get("/admin/api/perf-history")
async def perf_history_api(request: Request):
    """Time-series performance samples for the Performance tab: raw per-call
    points within a window (for charting) plus window-wide summary averages.
    `hours` sets the window; `model` narrows to one model (omit for the fleet)."""
    svc = _svc(request)
    from .. import perf_history as ph
    try:
        hours = float(request.query_params.get("hours") or 72)
    except (TypeError, ValueError):
        hours = 72
    hours = max(0.5, min(hours, 24 * 30))          # clamp: 30 min … 30 days
    q = request.query_params
    model = q.get("model") or None
    backend = q.get("backend") or None
    # run_label absent = every run; present (even "") = that run only ("" is
    # the unlabelled samples recorded before a label was set).
    run_label = q.get("run_label") if "run_label" in q else None
    out = await asyncio.to_thread(ph.query_history, svc.db.reader(), hours=hours, model=model,
                                  backend=backend, run_label=run_label)
    # The backend filter lists every configured backend, not only those with
    # samples in the window, so one with no traffic yet shows as (0).
    seen = {b.get("backend") for b in out.get("backends") or []}
    out["backends"] = list(out.get("backends") or []) + [
        {"backend": n, "n": 0} for n in _configured_backends(svc) if n not in seen]
    return out


def _configured_backends(svc) -> list[str]:
    return sorted(list(getattr(svc.pool, "backends", {}) or {})
                  + [b.name for b in getattr(svc.pool, "disabled", []) or []])


@router.get("/admin/api/perf/servers")
async def perf_servers(request: Request, hours: float = 24, backend: str = "",
                       metrics: str = ""):
    """Engine metrics history (server_history.py): per backend and metric, the
    series sampled from the engines' own /metrics (Strata / llama.cpp KV fill,
    slots, tokens/s; Meridian counters and latencies)."""
    from .. import server_history
    svc = _svc(request)
    # a day of engine samples took 5.5 s on the event loop: a worker thread, second connection
    out = await asyncio.to_thread(server_history.query, svc.db.reader(), hours, backend,
                                  [m for m in metrics.split(",") if m] or None)
    out["interval_s"] = svc.config_store.config.perf.server_sample_seconds
    out["retention_days"] = svc.config_store.config.perf.retention_days
    return out


@router.get("/admin/api/config/perf")
async def get_perf_settings(request: Request):
    return _svc(request).config_store.config.perf.model_dump()


@router.post("/admin/api/config/perf")
async def set_perf_settings(request: Request):
    """{retention_days?, server_sample_seconds?, subscription_rates?: [{match, model?,
    usd_per_call}]}: live."""
    svc = _svc(request)
    body = await request.json()
    updates = {k: body[k] for k in ("retention_days", "server_sample_seconds",
                                    "subscription_rates") if k in body}

    def mutate(raw):
        raw.setdefault("perf", {}).update(updates)
    try:
        cfg = svc.config_store.save(mutate)
    except Exception as e:                                        # noqa: BLE001
        from ..errors import describe_exception
        return JSONResponse({"error": describe_exception(e)}, status_code=400)
    return {"ok": True, "perf": cfg.perf.model_dump()}


@router.get("/admin/api/perf/run-label")
async def perf_run_label_get(request: Request):
    from .. import perf_history as ph
    return {"run_label": ph.get_run_label(_svc(request).db)}


@router.post("/admin/api/perf/run-label")
async def perf_run_label_set(request: Request):
    """Set the label stamped on every new perf sample (e.g. "2x2080ti-22gb"),
    so before/after a hardware or config change can be compared per model.
    Blank clears it. Existing samples keep the label they were recorded with."""
    svc = _svc(request)
    from .. import perf_history as ph
    body = await request.json()
    label = ph.set_run_label(svc.db, str(body.get("run_label") or ""))
    svc.db.log_event("info", "admin",
                     f"performance run label set to {label!r}" if label
                     else "performance run label cleared")
    return {"ok": True, "run_label": label}


@router.get("/admin/api/perf/advisor")
async def perf_advisor(request: Request, hours: float = 24):
    """Plain-English performance findings (severity, what, why, how to fix,
    evidence) from history, live engine metrics, events, health and config."""
    from .. import perf_advisor as _pa
    return await _pa.advise(_svc(request), hours=max(1.0, min(float(hours), 720.0)))


@router.post("/admin/api/perf/clear")
async def perf_clear(request: Request):
    """Wipe performance data so the dashboards start clean (e.g. after a GPU
    swap). Scope: every model, or one `model`; perf-history samples can also be
    narrowed to a `backend` / `run_label`. Targets (booleans, defaults shown):
      samples=true       Performance-tab history (perf_samples)
      live=true          Live-view rolling averages (tok/s, TTFT, load, spec, cache)
      truncations=true   truncation counters (+ their Events warnings)
      requests=false     the Usage Log (request_log) — feeds Live's effective
                         tok/s and "recently finished"; all-models scope only
      benchmarks=false   the observed `latency` score derived from old tok/s
    Registry metadata, personas and config are never touched."""
    svc = _svc(request)
    from .. import perf_history as ph
    b = await request.json()
    model = (b.get("model") or "").strip() or None
    backend = (b.get("backend") or "").strip() or None
    run_label = b.get("run_label") if "run_label" in b else None
    want = {k: bool(b.get(k, d)) for k, d in (("samples", True), ("live", True),
                                              ("truncations", True),
                                              ("requests", False),
                                              ("benchmarks", False))}
    out: dict = {"ok": True}
    # v0.181.372: every delete here goes in small steps on a worker thread
    if want["samples"]:
        out["samples"] = await asyncio.to_thread(ph.clear_samples, svc.db, model=model,
                                                 backend=backend, run_label=run_label)
        out["held"] = _held(svc, "perf_samples")
    if want["live"] or want["truncations"] or want["benchmarks"]:
        out["models_reset"] = svc.registry.reset_perf_stats(
            model, speed=want["live"], truncations=want["truncations"],
            latency_benchmark=want["benchmarks"])
    if want["truncations"]:
        out["events"] = await asyncio.to_thread(
            svc.db.delete_in_steps, "event_log",
            "source='facade' AND message LIKE ? AND message LIKE '%TRUNCATED%'",
            (f"{model} %" if model else "%",))
    if want["requests"] and not model:
        out["requests"] = await asyncio.to_thread(svc.db.delete_in_steps, "request_log", "1=1")
    from ..dash import forget
    forget(svc)
    scope = f"model {model}" if model else "all models"
    if backend:
        scope += f", backend {backend}"
    if run_label is not None:
        scope += f", run {run_label or '(unlabelled)'}"
    targets = ", ".join(k for k, v in want.items() if v) or "nothing"
    svc.db.log_event("info", "admin", f"performance data cleared ({scope}: {targets})",
                     str({k: v for k, v in out.items() if k != "ok"}))
    return out


def _mcp_whose(svc, owner: str) -> tuple:
    """(the users to filter by, the row mark, the filter) for the MCP metrics (v0.181.371)."""
    from .. import owners as O
    from ..client_auth import held_to
    if only := held_to():                    # a key limited to projects: their calls
        return [], None, (f"project_id IN ({','.join('?' * len(only))})", only, 1)
    names = O.filter_names(svc)
    if not names:
        return [], None, (("0", [], owner) if owner else None)
    mark = O.row_sql(svc, owner=True, project=True)
    return names, mark, ((*mark, owner) if owner else None)


@router.get("/admin/api/mcp-metrics")
async def mcp_metrics_api(request: Request):
    """Aggregated MCP tool usage (every call through Foundry, any caller):
    totals, per tool / server / source, hourly series. Filters: hours, source,
    server."""
    svc = _svc(request)
    from .. import mcp_metrics
    q = request.query_params
    try:
        hours = max(0.5, min(float(q.get("hours") or 24), 24 * 30))
    except (TypeError, ValueError):
        hours = 24
    names, mark, whose = await asyncio.to_thread(_mcp_whose, svc, q.get("owner") or "")
    out = await asyncio.to_thread(
        mcp_metrics.summary, svc.db.reader(), hours=hours, source=q.get("source") or None,
        server=q.get("server") or None, whose=whose)
    out["owners"] = names
    out["live"] = {"in_flight": svc.mcp.active_calls(),
                   "sessions": svc.mcp.session_status() if hasattr(svc.mcp, "session_status") else {}}
    return out


@router.get("/admin/api/mcp-metrics/recent")
async def mcp_metrics_recent(request: Request):
    svc = _svc(request)
    from .. import mcp_metrics
    q = request.query_params
    try:
        hours = float(q.get("hours")) if q.get("hours") else None
        limit = int(q.get("limit") or 100)
    except (TypeError, ValueError):
        hours, limit = None, 100
    names, mark, whose = await asyncio.to_thread(_mcp_whose, svc, q.get("owner") or "")
    return {"calls": await asyncio.to_thread(
        mcp_metrics.recent, svc.db.reader(), limit=limit, hours=hours,
        source=q.get("source") or None,
        server=q.get("server") or None, tool=q.get("tool") or None,
        errors_only=q.get("errors") in ("1", "true"), whose=whose, mark=mark),
        "owners": names}


@router.post("/admin/api/mcp-metrics/clear")
async def mcp_metrics_clear(request: Request):
    svc = _svc(request)
    from .. import mcp_metrics
    b = await request.json() if (await request.body()) else {}
    n = await asyncio.to_thread(mcp_metrics.clear, svc.db, server=(b.get("server") or None))
    from ..dash import forget
    forget(svc)
    svc.db.log_event("info", "admin", f"MCP metrics cleared ({n} call(s)"
                     + (f", server {b['server']}" if b.get("server") else "") + ")")
    return {"ok": True, "removed": n}


@router.get("/admin/api/mcp-context")
async def mcp_context_api(request: Request):
    """Context cost of MCP tool definitions per persona / aggregator endpoint.
    `ctx` = the backend context window (tokens) to express costs as a %."""
    svc = _svc(request)
    from .. import mcp_metrics
    try:
        ctx = int(request.query_params.get("ctx") or 0) or None
    except (TypeError, ValueError):
        ctx = None
    return mcp_metrics.context_budget(svc, ctx)


@router.get("/admin/api/pricing")
async def pricing_list(request: Request):
    """Editable paid-service token rates for the cost calculator."""
    svc = _svc(request)
    from .. import pricing
    return {"services": pricing.list_services(svc.db)}


@router.post("/admin/api/pricing")
async def pricing_upsert(request: Request):
    """Add or edit one service's rates (USD per 1M tokens)."""
    svc = _svc(request)
    from .. import pricing
    b = await request.json()
    name = (b.get("name") or "").strip()
    if not name:
        return JSONResponse({"error": "name required"}, status_code=400)
    try:
        pricing.upsert_service(
            svc.db, id=b.get("id"), name=name,
            input_per_1m=float(b.get("input_per_1m") or 0),
            output_per_1m=float(b.get("output_per_1m") or 0),
            cached_input_per_1m=(None if b.get("cached_input_per_1m") in (None, "")
                                 else float(b["cached_input_per_1m"])),
            enabled=bool(b.get("enabled", True)), notes=b.get("notes") or "",
            locked=(None if b.get("locked") is None else bool(b.get("locked"))))
    except (TypeError, ValueError):
        return JSONResponse({"error": "rates must be numbers"}, status_code=400)
    return {"ok": True}


@router.post("/admin/api/pricing/update")
async def pricing_update(request: Request):
    """Refresh unlocked service prices from OpenRouter now (brain-matched, with
    a heuristic fallback). Body: {dry_run?: bool, force?: bool}."""
    svc = _svc(request)
    from .. import pricing_update
    b = await request.json() if (await request.body()) else {}
    return await pricing_update.update_prices(
        svc.db, svc.http, brain=svc.brain, force=bool(b.get("force")),
        dry_run=bool(b.get("dry_run")))


@router.get("/admin/api/pricing/settings")
async def pricing_settings(request: Request):
    from .. import pricing_update
    return pricing_update.settings(_svc(request).db)


@router.post("/admin/api/pricing/settings")
async def pricing_settings_set(request: Request):
    from .. import pricing_update
    b = await request.json()
    try:
        return pricing_update.save_settings(
            _svc(request).db, auto=b.get("auto"),
            days=(int(b["days"]) if b.get("days") not in (None, "") else None),
            follow=(None if b.get("follow") is None else bool(b.get("follow"))),
            add_new=(None if b.get("add_new") is None else bool(b.get("add_new"))))
    except (TypeError, ValueError):
        return JSONResponse({"error": "days must be a number"}, status_code=400)


@router.post("/admin/api/pricing/delete")
async def pricing_delete(request: Request):
    svc = _svc(request)
    from .. import pricing
    b = await request.json()
    if b.get("id"):
        pricing.delete_service(svc.db, int(b["id"]))
    return {"ok": True}


@router.get("/admin/api/cost-compare")
async def cost_compare(request: Request):
    """Price the selected window's tokens against every enabled service, plus a
    rough self-hosting electricity estimate, for a local-vs-cloud comparison."""
    svc = _svc(request)
    from .. import pricing
    q = request.query_params

    def _f(key, default):
        try:
            return float(q.get(key) or default)
        except (TypeError, ValueError):
            return default
    hours = max(0.5, min(_f("hours", 72), 24 * 30))

    def _kind(model_id, info=None):
        info = info or svc.pool.backend_info(model_id) or {}
        t = info.get("type") or ""
        if t == "openai-compatible" and info.get("flavor") in ("llamacpp", "vllm", "unsloth"):
            return "openai-compatible-local"
        if t == "openai-compatible" and info.get("subscription"):
            return "openai-compatible-subscription"
        return t
    d = await asyncio.to_thread(
        pricing.compute_costs, svc.db.reader(), hours=hours, model=(q.get("model") or None),
        watts=max(0.0, _f("watts", pricing.DEFAULT_WATTS)),
        kwh_rate=max(0.0, _f("kwh", pricing.DEFAULT_KWH_RATE)),
        backend=(q.get("backend") or None),
        run_label=(q.get("run_label") if "run_label" in q else None),
        backend_type=_kind,
        backends={b.name: _kind("", {"type": b.type, "flavor": b.flavor,
                                     "subscription": b.is_subscription})
                  for b in svc.config_store.config.backend_pool.internal.backends})
    try:
        d["head_to_head"] = pricing.head_to_head(svc.db, svc.registry, d,
                                                 category=q.get("category") or "coding")
    except Exception:                                             # noqa: BLE001
        log.exception("head-to-head comparison failed")
        d["head_to_head"] = None
    return d


@router.post("/admin/api/mcp-aggregator")
async def set_mcp_aggregator(request: Request):
    """Foundry-MCP, only the fields given: {enabled?, token?, token_header?, base_path?,
    advertise_url?, profiles?, persona_endpoints?, user_hidden_servers?}. Needs a restart."""
    svc = _svc(request)
    body = await request.json()
    allowed = {"enabled", "token", "token_header", "base_path", "advertise_url",
               "profiles", "progress_heartbeat_seconds", "poll_guard_threshold",
               "persona_endpoints", "legacy_sse", "user_hidden_servers"}
    updates = {k: v for k, v in body.items() if k in allowed}
    cur = svc.config_store.config.mcp_aggregator
    on = bool(updates.get("enabled", cur.enabled))
    tok = updates["token"] if "token" in updates else cur.token
    if on and not str(tok or "").strip() and svc.config_store.config.users_auth.enabled:
        # v0.181.338 (D51): while users are on, /mcp keeps a token
        return JSONResponse({"error": "users are on: Foundry-MCP needs a token (an empty "
                                      "one leaves /mcp open to everyone on the network)",
                             "code": "mcp_token_needed"}, status_code=409)

    def mutate(raw):
        raw.setdefault("mcp_aggregator", {}).update(updates)
    svc.config_store.save(mutate)
    # Mounting new endpoints requires re-running the app lifespan, so the
    # aggregator's endpoint set only changes on restart. Report that back.
    return {"ok": True, "restart_required": True}


@router.post("/admin/api/restart")
async def restart_service(request: Request):
    """Restart Foundry by terminating the process — a supervisor (Docker
    `restart: unless-stopped`, systemd, etc.) brings it back. Used to (re)mount
    Foundry-MCP endpoints after a config change. No-op-safe: if nothing
    supervises the process it simply stops, so the UI warns about that."""
    import asyncio
    import os
    import signal
    svc = _svc(request)
    svc.db.log_event("warning", "main", "service restart requested from admin UI")

    async def _terminate():
        await asyncio.sleep(0.4)          # let the HTTP response flush first
        os.kill(os.getpid(), signal.SIGTERM)

    asyncio.create_task(_terminate())
    return {"ok": True, "restarting": True}


# --------------------------------------------------------------------------- #
# Guardrails (§4.9 item 3)                                                    #
# --------------------------------------------------------------------------- #

@router.post("/admin/api/config/guardrails")
async def set_guardrails(request: Request):
    svc = _svc(request)
    body = await request.json()
    allowed = {"authority", "max_steps_per_request", "max_paid_calls_per_request",
               "daily_spend_cap_usd", "weekly_spend_cap_usd"}
    updates = {k: v for k, v in body.items() if k in allowed}
    for k in allowed - {"authority"}:
        v = updates.get(k)
        if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float))
                              or not math.isfinite(v) or v < 0):
            return JSONResponse({"error": f"{k} must be a number of 0 or more"}, status_code=400)
        if v is not None and k.startswith("max_") and v != int(v):
            return JSONResponse({"error": f"{k} must be a whole number"}, status_code=400)

    def mutate(raw):
        raw.setdefault("guardrails", {}).update(updates)
    cfg = svc.config_store.save(mutate)
    # The engine holds the same config object tree — refresh its reference.
    svc.guardrails.cfg = cfg.guardrails
    svc.guardrails.pool_mode = cfg.backend_pool.mode
    return {"ok": True, "guardrails": cfg.guardrails.model_dump()}


# --------------------------------------------------------------------------- #
# Claude usage window (§4.7) — real quota data + our observed consumption     #
# --------------------------------------------------------------------------- #

@router.get("/admin/api/quota")
async def quota(request: Request):
    from ..usage import observed_subscription_usage
    svc = _svc(request)
    backends = []
    from ..usage import snapshot_of, usage_key
    from ..usage_stop import claude_backends
    mu = svc.meridian_usage
    for s in claude_backends(svc):                   # v0.181.403: whatever its type
        snap = await snapshot_of(mu, s.config)
        backends.append({"backend": s.config.name, "healthy": s.healthy, **snap,
                         "unguarded": svc.usage_guard.unguarded(s.config.name),
                         "raw": mu.last_raw(usage_key(mu, s.config))})
    return {"backends": backends, "accounts": svc.usage_guard.account_rows(), "unnamed": svc.usage_guard.unnamed(),
            "observed": observed_subscription_usage(svc.db),
            "thresholds": {
                "conserve_premium_at": svc.meridian_usage.cfg.conserve_premium_at,
                "conserve_strong_at": svc.meridian_usage.cfg.conserve_strong_at,
                "conserve_fable_at": svc.meridian_usage.cfg.conserve_fable_at,
                "usage_credits": svc.meridian_usage.cfg.usage_credits,
                "confirm_user_paid_at": svc.meridian_usage.cfg.confirm_user_paid_at,
                "min_window_fraction": svc.meridian_usage.cfg.min_window_fraction}}


@router.get("/admin/api/brain/health")
async def brain_health(request: Request):
    """On-demand brain reachability probe — a free GET of the endpoint's model
    list (never a paid generation), returning whether the endpoint is up and the
    configured model is actually present. Refreshes the cached snapshot the UI
    header/status read, and the Backends tab's Test brain button drives it."""
    svc = _svc(request)
    return await svc.refresh_brain_health()


@router.get("/admin/api/meridian/health")
async def meridian_health(request: Request):
    """On-demand auth-validity probe (spec item 2): the free read-only quota
    call answers 'is the Claude subscription login still valid' without
    burning a real generation on finding out. Shares plumbing with the
    background poll loop — same fetch, same edge-triggered alerting."""
    svc = _svc(request)
    from ..db import utcnow
    out = []
    for s in getattr(svc.pool, "backends_of_type", lambda t: [])("anthropic-compatible"):
        health = await svc.meridian_usage.auth_health(
            s.config.url, s.config.api_key, **({"who": w} if (w := svc.usage_guard.reading_of(s.config)) else {}))
        tele = await svc.meridian_usage.telemetry(s.config.url, s.config.api_key)
        out.append({"backend": s.config.name, "url": s.config.url,
                    **health, "telemetry": tele})
    return {"backends": out, "checked": utcnow()}


def _cliproxy_infos(svc) -> list[dict]:
    out = []
    for s in getattr(svc.pool, "backends", {}).values():
        c = s.config
        info = {"name": c.name, "url": c.url, "flavor": c.effective_flavor,
                "management_key": c.management_key, "management_url": c.management_url,
                "usage_limit_pct": c.usage_limit_pct, "healthy": s.healthy}
        if c.effective_flavor == "cliproxyapi":
            out.append(info)
    return out


async def _cliproxy_servers(svc) -> list[dict]:
    """CLIProxyAPI has no engine /metrics; its Live row is the signed-in
    accounts and their usage windows (management API, cached), or what to set."""
    out = []
    cu = getattr(svc, "cliproxy_usage", None)
    for info in _cliproxy_infos(svc):
        row = {"backend": info["name"], "flavor": "cliproxyapi", "metrics_ok": False}
        if cu is None or not cu.configured(info):
            row["metrics_error"] = "no management_key — set it on the backend for account usage"
        else:
            try:
                snap = await cu.snapshot(info)
            except Exception as e:                                 # noqa: BLE001
                snap = {"ok": False, "error": str(e)[:200], "accounts": []}
            row["metrics_ok"] = bool(snap.get("ok"))
            row["metrics_error"] = snap.get("error") or ""
            row["accounts"] = [{"provider": a.get("provider"), "label": a.get("label"),
                                "plan": a.get("plan"),
                                "windows": [{"name": w.get("name"), "used": w.get("used")}
                                            for w in a.get("windows") or []]}
                               for a in snap.get("accounts") or []]
        out.append(row)
    return out


@router.get("/admin/api/subscription-usage")
async def subscription_usage(request: Request):
    """Usage windows each CLIProxyAPI account reported (ChatGPT/Codex 5-hour
    and weekly, Claude Code 5h/7d), and the limit at which Foundry stops
    using that account's models."""
    svc = _svc(request)
    out = []
    for info in _cliproxy_infos(svc):
        if not info["management_key"]:
            out.append({"backend": info["name"], "ok": False, "configured": False,
                        "error": "no management_key set on this backend", "accounts": [],
                        "limit_pct": svc.cliproxy_usage.limit_for(info)})
            continue
        refresh = request.query_params.get("refresh") in ("1", "true")
        snap = await svc.cliproxy_usage.snapshot(info, force=refresh)
        out.append({**snap, "configured": True})
    return {"backends": out, "limit_pct": svc.config_store.config.subscription_usage.limit_pct,
            "poll_seconds": svc.config_store.config.subscription_usage.poll_seconds,
            # v0.181.295: every subscription_usage setting, for the card's controls
            "settings": svc.config_store.config.subscription_usage.model_dump()}


@router.post("/admin/api/config/subscription_usage")
async def set_subscription_usage(request: Request):
    svc = _svc(request)
    body = await request.json()
    updates = {}
    if "limit_pct" in body:
        try:
            pct = float(body["limit_pct"])
        except (TypeError, ValueError):
            return JSONResponse({"error": "limit_pct must be a number"}, status_code=400)
        if not 1.0 <= pct <= 100.0:
            # an empty field arrived as 0 and was saved as 1 % (v0.181.294)
            return JSONResponse({"error": "limit_pct must be from 1 to 100"}, status_code=400)
        updates["limit_pct"] = pct
    if "poll_seconds" in body:
        try:
            updates["poll_seconds"] = max(0, int(body["poll_seconds"]))
        except (TypeError, ValueError):
            return JSONResponse({"error": "poll_seconds must be an integer"}, status_code=400)
    for k, hi in (("reserve_pct", 50.0), ("inflight_pct", 20.0),
                  ("inflight_ttl_seconds", 3600.0), ("cache_seconds", 3600.0)):
        if k in body:
            try:
                updates[k] = max(0.0, min(hi, float(body[k])))
            except (TypeError, ValueError):
                return JSONResponse({"error": f"{k} must be a number"}, status_code=400)
    if "fail_closed" in body:
        if not isinstance(body["fail_closed"], bool):
            return JSONResponse({"error": "fail_closed must be true or false"}, status_code=400)
        updates["fail_closed"] = body["fail_closed"]

    def mutate(raw):
        raw.setdefault("subscription_usage", {}).update(updates)
    cfg = svc.config_store.save(mutate)
    return {"ok": True, "subscription_usage": cfg.subscription_usage.model_dump()}


def _cutoff_rows(svc) -> list[dict]:
    from .. import cutoffs
    return cutoffs.rows(svc)


@router.get("/admin/api/config/cutoffs")
async def get_cutoffs(request: Request):
    """The usage cutoff (percent used) per backend — one place for Claude and
    GPT. `claude` / `gpt` are the headline values: the first Claude (Meridian)
    backend's cutoff and the GPT default every CLIProxyAPI backend without its
    own override uses. (cutoffs.py; the operator chat uses the same code.)"""
    from .. import cutoffs
    return cutoffs.view(_svc(request))


@router.post("/admin/api/config/cutoffs")
async def set_cutoffs(request: Request):
    """{"claude": 90, "gpt": 95, "backends": {"<name>": 80 | null}}. `claude`
    sets the cutoff on every Meridian backend (null clears it back to the
    conserve_* ladder); `gpt` sets the global default for CLIProxyAPI backends
    (subscription_usage.limit_pct); `backends` sets/clears one backend's own."""
    from .. import cutoffs
    body = await request.json()
    try:
        return cutoffs.apply(_svc(request), body)
    except cutoffs.CutoffError as e:
        return JSONResponse({"error": str(e), "code": getattr(e, "code", "invalid")},
                            status_code=e.status)


# --------------------------------------------------------------------------- #
# Config history / rollback, snapshots, export / import, diagnostics          #
# --------------------------------------------------------------------------- #

@router.get("/admin/api/config/versions")
async def config_versions(request: Request):
    svc = _svc(request)
    return {"versions": svc.config_history.versions(),
            "config_version": svc.config_store.raw.get("config_version")}


@router.get("/admin/api/config/versions/{vid}")
async def config_version_detail(request: Request, vid: int):
    svc = _svc(request)
    y = svc.config_history.redacted_yaml(vid)
    if y is None:
        return JSONResponse({"error": "no such version"}, status_code=404)
    return {"id": vid, "yaml": y, "diff_to_current": svc.config_history.diff(vid)}


@router.post("/admin/api/config/versions/{vid}/restore")
async def config_version_restore(request: Request, vid: int):
    from ..usage_stop import UsageLimitRefused
    svc = _svc(request)
    try:
        r = await svc.config_history.restore(vid)
    except KeyError:
        return JSONResponse({"error": "no such version"}, status_code=404)
    except UsageLimitRefused:
        raise                                    # the page asks for the key
    except Exception as e:                                        # noqa: BLE001
        return JSONResponse({"error": f"that version doesn't load: {e}"}, status_code=400)
    svc.db.log_event("warning", "config", f"config restored from version {vid}",
                     json.dumps(r))
    return {"ok": True, **r}


@router.get("/admin/api/snapshots")
async def state_snapshots(request: Request):
    from .. import configops
    return {"snapshots": configops.snapshots(_svc(request))}


@router.post("/admin/api/snapshots")
async def take_snapshot(request: Request):
    from .. import configops
    body = await request.json() if request.headers.get("content-length") not in (None, "0") else {}
    sid = configops.snapshot(_svc(request), (body or {}).get("reason") or "manual snapshot")
    return {"ok": True, "id": sid}


@router.post("/admin/api/snapshots/{sid}/restore")
async def restore_state_snapshot(request: Request, sid: int):
    from .. import configops
    svc = _svc(request)
    try:
        r = configops.restore_snapshot(svc, sid)
    except KeyError:
        return JSONResponse({"error": "no such snapshot"}, status_code=404)
    svc.db.log_event("warning", "config", f"personas/pauses restored from snapshot {sid}",
                     json.dumps(r))
    return {"ok": True, **r}


@router.get("/admin/api/export")
async def export_bundle(request: Request, secrets: int = 0):
    from .. import configops
    from fastapi.responses import Response
    bundle = configops.export_bundle(_svc(request), include_secrets=bool(secrets))
    name = f"foundry-export-{utcnow()[:19].replace(':', '').replace('-', '')}.json"
    return Response(json.dumps(bundle, indent=1, default=str), media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.post("/admin/api/import")
async def import_bundle(request: Request):
    """{bundle, sections: [...], persona_mode: merge|add}."""
    from .. import configops
    from ..usage_stop import UsageLimitRefused
    svc = _svc(request)
    body = await request.json()
    try:
        r = await configops.import_bundle(svc, body.get("bundle") or {},
                                          body.get("sections") or list(configops.EXPORT_SECTIONS),
                                          body.get("persona_mode") or "merge")
    except UsageLimitRefused:
        raise
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    except Exception as e:                                        # noqa: BLE001
        return JSONResponse({"error": f"import failed: {e}"}, status_code=400)
    svc.db.log_event("warning", "config", "configuration imported", json.dumps(r, default=str)[:2000])
    return {"ok": True, **r}


@router.get("/admin/api/diagnostics")
async def diagnostics(request: Request):
    from .. import configops
    from fastapi.responses import Response
    data = await configops.diagnostics_zip(_svc(request))
    name = f"foundry-diagnostics-{utcnow()[:19].replace(':', '').replace('-', '')}.zip"
    return Response(data, media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.get("/admin/api/compare")
async def compare_clients(request: Request, hours: float = 168, group: str = "client"):
    """Client (or persona) comparison from Foundry's own records."""
    from .. import compare
    return await asyncio.to_thread(compare.report, _svc(request), hours=max(1.0, min(2160.0, hours)),
                                   group="persona" if group == "persona" else "client")


@router.get("/admin/api/work")
async def work_view(request: Request, project: str = "", hours: float = 72):
    """Coordinator tasks, bound sessions with their measured usage, and
    lifecycle events (orchestration.py)."""
    from ..project_limits import asked_projects
    only, refused = asked_projects(project)
    if refused is not None:
        return refused
    return await asyncio.to_thread(_svc(request).work.view, project,
                                   hours=max(1.0, min(2160.0, hours)), only=only)


@router.get("/admin/api/work/usage")
async def work_usage(request: Request, project: str = "", task: str = "", run: str = "",
                     session: str = ""):
    from ..project_limits import asked_projects
    only, refused = asked_projects(project)
    if refused is not None:
        return refused
    return _svc(request).work.usage(project, task, run, session, only=only)


@router.get("/admin/api/work/scorecard")
async def work_scorecard(request: Request, project: str = "", task: str = "",
                         hours: float = 24 * 14, limit: int = 100):
    """Per-sprint scorecard (scorecard.py): wall time, model calls, tokens by role,
    gates run / passed, reviews, vision rounds, helpers used / integrated, speeds
    (measured apart from estimated), cost and outcome."""
    from .. import scorecard
    # A fortnight of sprints takes seconds to sum (12 s on the live router): a worker
    # thread on the second connection, and the answer is kept for a minute. Callers that
    # ask while it is being built wait for that one build.
    import time as _time

    from ..project_limits import asked_projects
    svc = _svc(request)
    only, refused = asked_projects(project)
    if refused is not None:
        return refused
    hours = max(0.0, min(float(hours), 24 * 365))
    key = (project, task, hours, int(limit), tuple(only))
    cache = svc.__dict__.setdefault("_scorecard_cache", {})
    hit = cache.get(key)
    if hit and hit[1] is not None and _time.monotonic() - hit[0] < SCORECARD_KEEP_SECONDS:
        return hit[1]
    if hit and hit[2] is not None and not hit[2].done():
        return await asyncio.shield(hit[2])

    async def build():
        out = await asyncio.to_thread(scorecard.build, svc.db.reader(), project, task,
                                      hours=hours, limit=limit, only=only)
        cache[key] = (_time.monotonic(), out, None)
        for k in [k for k, v in cache.items() if _time.monotonic() - v[0] > 600]:
            cache.pop(k, None)
        return out
    task_ = asyncio.ensure_future(build())
    cache[key] = (_time.monotonic(), None, task_)
    return await asyncio.shield(task_)


SCORECARD_KEEP_SECONDS = 60.0


def _episode_card(r) -> dict:
    """A stored episode card; a row that does not parse (an older Foundry cut
    long cards mid-JSON) becomes a stub from its columns instead of a 500."""
    from ..jsonfit import loads_or
    d = loads_or(r["data"], None)
    if isinstance(d, dict):
        return d
    return {"episode_id": r["episode_id"], "project_id": r["project_id"],
            "task_id": r["task_id"], "kind": r["kind"], "status": r["status"],
            "reasons": ["card_unreadable: re-push from the workstation"], "turns": []}


@router.get("/admin/api/training")
async def training_view(request: Request, project: str = "", status: str = "",
                        owner: str = ""):
    """Training data: Foundry's own capture status, and what the training
    pipeline reported (counts, gaps, datasets, episode summaries)."""
    from ..jsonfit import loads_or
    from .. import owners as O
    from ..client_auth import held_to
    svc = _svc(request)
    held = held_to()                     # a key limited to projects sees their rows only
    # v0.181.371: whose project a row is of, and only one user's rows when asked. Training rows
    # name a project, never a key, so a row with no project is left out by an owner filter
    names = await asyncio.to_thread(O.filter_names, svc)
    whose = await asyncio.to_thread(O.row_owner_fn, svc) if names else (lambda r: "")

    def mine(pid) -> bool:
        if held and pid not in held:
            return False
        return not owner or (bool(pid) and whose({"project_id": pid}) == owner)
    pipes = []
    for r in svc.db.query("SELECT * FROM training_status ORDER BY updated_ts DESC"):
        d = loads_or(r["data"], None)
        if not isinstance(d, dict):              # one bad row must not blank the whole tab
            d = {"error": "stored status does not parse; it is replaced on the next push"}
        if owner or held:
            pr = d.get("projects")
            d = {**d, "projects": {k: v for k, v in (pr if isinstance(pr, dict) else {}).items()
                                   if mine(k)},
                 "ingest_runs": [], **{part: [x for x in d.get(part) or []
                                              if isinstance(x, dict) and mine(x.get("project_id"))]
                                       for part in ("gaps", "datasets")}}
        pipes.append({**d, "pipeline_id": r["pipeline_id"], "updated_ts": r["updated_ts"]})
    q, args = "SELECT * FROM training_episodes WHERE 1=1", []
    if held:
        q += f" AND project_id IN ({','.join('?' * len(held))})"
        args += held
    if project:
        q += " AND project_id=?"
        args.append(project)
    if status:
        q += " AND status=?"
        args.append(status)
    if owner:
        sql, a = (await asyncio.to_thread(lambda: O.row_sql(svc, project=True))
                  if names else ("''", []))
        q += f" AND project_id != '' AND ({sql}) = ?"
        args += [*a, owner]
    eps = []
    for r in svc.db.query(q + " ORDER BY updated_ts DESC LIMIT 300", tuple(args)):
        d = _episode_card(r)
        eps.append({k: d.get(k) for k in ("episode_id", "project_id", "task_id", "kind", "status",
                                          "reasons", "split", "outcome", "sources", "turns",
                                          "summary")}
                   | {"row_owner": whose({"project_id": r["project_id"]})})
    # what the Capture card renders its backend / persona switches from
    try:
        personas = sorted(p["virtual_name"] for p in svc.personas.list(enabled_only=True))
    except Exception:                                             # noqa: BLE001
        personas = []
    # wait=False: the per-project counts read every record (49 s on the live store), so
    # the page gets the last counts and a recount runs in the background
    from .. import lessons as lessons_mod
    from .. import recall, training_archive, training_prep
    cap = await asyncio.to_thread(svc.capture.status, False)
    try:
        cap["sweep"] = dict(svc.capture.store.sweep)
        cap["sweep_last"] = json.loads(svc.capture.store._meta("blob_sweep") or "{}")
        cap["blob_sweep_days"] = svc.config_store.config.training_capture.blob_sweep_days
    except Exception:                                             # noqa: BLE001
        pass
    cap["store_path"] = svc.config_store.config.training_capture.store_path or ""
    if names and cap.get("counts") is not None:
        cap["counts"] = [{**r, "row_owner": whose(r) if r.get("project_id") else ""}
                         for r in cap["counts"] if mine(r.get("project_id"))]
    if held and not names and cap.get("counts") is not None:
        cap["counts"] = [r for r in cap["counts"] if mine(r.get("project_id"))]
    from .. import archive_rewrite, clean_again
    prep = await asyncio.to_thread(training_prep.page, svc)
    if held and isinstance((prep.get("run") or {}).get("dataset"), dict):   # of all projects together
        prep = {**prep, "run": {**prep["run"], "dataset": {
            k: v for k, v in prep["run"]["dataset"].items() if k not in ("models", "writer_not_known")}}}
    return {"capture": cap, "pipelines": pipes, "owners": names,
            "clean_again": await asyncio.to_thread(clean_again.line, svc),      # v0.181.430
            "project_owners": {str(k): whose({"project_id": k}) for p in pipes
                               for k in list(p.get("projects") or {})} if names else {},
            "prep": prep,
            "grades": {k: v for k, v in (await asyncio.to_thread(svc.control.grades_view)).items()
                       if mine(k)},
            "archive": {**await asyncio.to_thread(training_archive.status, svc),
                        "rewrite": await asyncio.to_thread(archive_rewrite.status, svc)},
            # v0.181.295: hybrid and max_chars too, which recall.status leaves out (the
            # page showed 2000 for max_chars and a save wrote it back over the real 4000)
            "recall": {**(await asyncio.to_thread(recall.status, svc)),
                       "hybrid": bool(svc.config_store.config.recall.hybrid),
                       "max_chars": svc.config_store.config.recall.max_chars},
            "lessons": await asyncio.to_thread(lessons_mod.status, svc),
            "episodes": eps,
            "options": {"backends": _configured_backends(svc), "personas": personas}}


_CAPTURE_LISTS = ("projects", "exclude_projects", "clients", "backends", "exclude_backends",
                  "personas", "exclude_personas", "purposes", "exclude_purposes",
                  "allowed_email_domains")


@router.post("/admin/api/training/capture")
async def training_capture_set(request: Request):
    """Capture switches from the Training tab: enabled, include_unbound,
    retention_days and the project / client / backend / persona lists (globs;
    empty include = all). Live: capture re-reads its config on every call."""
    svc = _svc(request)
    body = await request.json()
    updates: dict = {}
    for k in ("enabled", "include_unbound", "operator_chat", "archive_capture",
              "archive_datasets", "archive_datasets_gzip", "archive_prepared"):
        if k in body:
            updates[k] = bool(body[k])
    if "archive_dir" in body:
        d = str(body["archive_dir"] or "").strip()
        if d and not os.path.isabs(d):
            return JSONResponse({"error": "the archive folder must be a full path, e.g. "
                                          "/mnt/finetuning"}, status_code=400)
        updates["archive_dir"] = d
    if "store_path" in body:
        # v0.181.295: the capture database file; blank = <data>/training/capture.sqlite.
        # The store is opened once, so a new path is used after a restart.
        sp = body["store_path"]
        if sp is not None and not isinstance(sp, str):
            return JSONResponse({"error": "store_path must be a file path"}, status_code=400)
        sp = (sp or "").strip()
        if sp and not os.path.isabs(sp):
            return JSONResponse({"error": "the capture store must be a full path, e.g. "
                                          "/data/training/capture.sqlite"}, status_code=400)
        updates["store_path"] = sp or None
    if "archive_type" in body:
        if body["archive_type"] not in ("folder", "smb"):
            return JSONResponse({"error": "archive_type must be folder or smb"}, status_code=400)
        updates["archive_type"] = body["archive_type"]
    for k in ("archive_smb_server", "archive_smb_share", "archive_smb_path", "archive_smb_user"):
        if k in body:
            updates[k] = str(body[k] or "").strip()[:300]
    pw = body.get("archive_smb_password")
    if isinstance(pw, str) and pw and not _is_masked(pw):
        updates["archive_smb_password"] = pw         # empty or masked: the stored one is kept
    if body.get("archive_smb_password_clear"):
        updates["archive_smb_password"] = ""
    if "archive_hours" in body:
        try:
            updates["archive_hours"] = max(0, min(8760, int(body["archive_hours"])))
        except (TypeError, ValueError):
            return JSONResponse({"error": "archive_hours must be a number"}, status_code=400)
    for k, lo, hi in (("prep_hours", 0, 8760), ("prep_max_tokens", 1024, 1_000_000),
                      ("blob_sweep_days", 0, 365),
                      # v0.181.297: dated dataset versions, prepared snapshots, spool alert
                      ("prep_keep_versions", 1, 365), ("archive_prepared_days", 0, 365),
                      ("alert_spool_hours", 0, 8760)):
        if k in body:
            try:
                updates[k] = max(lo, min(hi, int(body[k])))
            except (TypeError, ValueError):
                return JSONResponse({"error": f"{k} must be a number"}, status_code=400)
    if "prep_worked_examples" in body:
        if not isinstance(body["prep_worked_examples"], bool):
            return JSONResponse({"error": "prep_worked_examples must be true or false"}, status_code=400)
        updates["prep_worked_examples"] = body["prep_worked_examples"]
    if "prep_leave_out_writers" in body:
        # v0.181.435: whose work a dataset leaves out (model names, * = anything); [] = nobody's
        v = body["prep_leave_out_writers"]
        if not isinstance(v, list) or not all(isinstance(x, str) and len(x) <= 200 for x in v) or len(v) > 100:
            return JSONResponse({"error": "prep_leave_out_writers must be a list of model names"}, status_code=400)
        updates["prep_leave_out_writers"] = list(dict.fromkeys(x.strip() for x in v if x.strip()))
    if "prep_unbound_project" in body:
        updates["prep_unbound_project"] = (str(body["prep_unbound_project"] or "").strip() or "chat")[:60]
    if "retention_days" in body:
        # v0.181.297: 0 = keep forever (the page could not send it and this raised it to 1)
        try:
            updates["retention_days"] = max(0, min(3650, int(body["retention_days"])))
        except (TypeError, ValueError):
            return JSONResponse({"error": "retention_days must be a number"}, status_code=400)
    if "max_body_bytes" in body:
        try:
            updates["max_body_bytes"] = max(65536, min(256_000_000, int(body["max_body_bytes"])))
        except (TypeError, ValueError):
            return JSONResponse({"error": "max_body_bytes must be a number"}, status_code=400)
    for k in _CAPTURE_LISTS:
        if k in body:
            v = body[k]
            if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
                return JSONResponse({"error": f"{k} must be a list of strings"}, status_code=400)
            updates[k] = [x.strip() for x in v if x.strip()][:200]

    def mutate(raw):
        raw.setdefault("training_capture", {}).update(updates)
    try:
        cfg = svc.config_store.save(mutate)
    except Exception as e:                                        # noqa: BLE001
        from ..errors import describe_exception
        return JSONResponse({"error": describe_exception(e)}, status_code=400)
    svc.db.log_event("info", "admin", "training capture settings changed: "
                     + ", ".join(sorted(updates)) if updates else "training capture saved")
    out = cfg.training_capture.model_dump()
    if out.get("archive_smb_password"):
        out["archive_smb_password"] = _mask(out["archive_smb_password"])
    return {"ok": True, "training_capture": out,
            "capture": await asyncio.to_thread(svc.capture.status, False)}


@router.post("/admin/api/training/archive/init")
async def training_archive_init(request: Request):
    """v0.181.297: mark the destination as the training archive (.foundry-archive.json).
    Copies and the prune gates use only an initialised archive, so an unmounted mount
    point (an empty local folder) never receives data that is then trusted."""
    from .. import training_archive
    svc = _svc(request)
    if training_archive.destination(svc) is None:
        return JSONResponse({"error": "set an archive destination first"}, status_code=400)
    out = await asyncio.to_thread(training_archive.init, svc)
    if not out.get("ok"):
        return JSONResponse({"error": out.get("error") or "could not initialise", **out},
                            status_code=400)
    return out


@router.post("/admin/api/training/archive")
async def training_archive_run(request: Request):
    """Copy the fine-tuning data to the archive folder now (training_archive.py).
    Runs in the background; GET /admin/api/training shows it under `archive`."""
    import asyncio

    from .. import training_archive
    svc = _svc(request)
    try:
        body = await request.json()
    except Exception:                                             # noqa: BLE001
        body = {}
    if isinstance(body, dict) and body.get("test"):
        # writes a small file to the destination, reads it back, removes it
        return await asyncio.to_thread(training_archive.test, svc)
    if training_archive.destination(svc) is None:
        return JSONResponse({"error": "set an archive destination first"}, status_code=400)
    if (busy := _shrinking_training()) is not None:
        return busy
    from .. import archive_rewrite, training_lock, training_prep
    if archive_rewrite.running() and training_archive._state.get("state") != "running":
        archive_rewrite.ask_copy()
        return {"ok": True, "waits": "Older archive files are being cleaned again: the copy is made before the next one"}
    if training_prep.running() or training_lock.holder() == "prep":
        # v0.181.297: never beside the dataset worker (training_lock.py)
        return JSONResponse({"error": "the dataset is being built; the archive copies when it has "
                                      "finished (Logs -> Training -> Dataset)"}, status_code=409)
    return {"ok": True, "run": await asyncio.to_thread(training_archive.start, svc)}


@router.post("/admin/api/training/archive/rewrite")
async def training_archive_rewrite(request: Request):
    """{"op": "look" | "write" | "remove" | "stop"}: older files of the archive cleaned again
    (archive_rewrite.py). Only this button begins one; GET /admin/api/training shows it under `archive`."""
    from .. import archive_rewrite
    svc = _svc(request)
    try:
        body = await request.json()
    except Exception:                                             # noqa: BLE001
        body = {}
    op = str(body.get("op") or "") if isinstance(body, dict) else ""
    if op == "stop":
        return {"ok": True, "stopping": archive_rewrite.stop()}
    out = await asyncio.to_thread(archive_rewrite.start, svc, op)
    if out.get("error"):
        return JSONResponse(out, status_code=409)
    svc.db.log_event("info", "training", {
        "look": "looking through the older archive files was asked for",
        "write": "writing older archive files again was asked for",
        "remove": "removing the older archive files that were written again was asked for"}[op])
    return out


def _shrinking_training():
    """v0.181.282: a capture or prepared store is being shrunk (storage.py); the
    training jobs that use those files wait for it."""
    from .. import storage
    if not storage.touches_training():
        return None
    s = storage._state
    return JSONResponse({"error": f"{s.get('label')} is being shrunk (Logs -> Storage); "
                                  f"try again when it has finished"}, status_code=409)


@router.get("/admin/api/training/events/cursor")
async def training_events_cursor_admin(request: Request, source: str = "", sender: str = ""):
    """Where this sender got to (the same as the /v1 route, on the admin API so a
    machine that already reaches the admin panel needs no separate client key).
    It is covered by the admin key when one is set."""
    from .. import training_mirror
    svc = _svc(request)
    sender = sender or training_mirror.DEFAULT_SENDER
    return await asyncio.to_thread(training_mirror.with_held, svc, source, {
        "source": source, "sender": sender,
        "cursor": training_mirror.cursor(svc, source, sender),
        "waiting": training_mirror.waiting(svc)})


@router.post("/admin/api/training/events")
async def training_events_admin(request: Request):
    """Normalized training events from another machine, the same as
    POST /v1/foundry/training/events (training_mirror.py) but on the admin API."""
    from foundry_training.redact import SecretsUnknown

    from ..errors import describe_exception
    from .. import training_mirror
    svc = _svc(request)
    try:
        body = await request.json()
        if not isinstance(body, dict):
            raise ValueError("body must be a JSON object")
        out = await asyncio.to_thread(
            training_mirror.accept, svc, str(body.get("source") or ""),
            body.get("events") or [], str(body.get("cursor") or ""),
            str(body.get("sender") or training_mirror.DEFAULT_SENDER))
    except SecretsUnknown as e:            # v0.181.435: try again later
        return JSONResponse({"error": f"{e}; try later"}, status_code=503, headers={"retry-after": "600"})
    except ValueError as e:
        return JSONResponse({"error": describe_exception(e)}, status_code=400)
    return {"ok": True, **out}


@router.post("/admin/api/training/grades")
async def training_grades_run(request: Request):
    """Grade the sessions of a project's finished sprints: {project, op: count | write | stop}.
    The project's coordinator does the work (session_grades.py); GET /admin/api/training shows how
    far it is under `grades`."""
    import uuid

    from ..control_center import ControlError
    from ..client_auth import held_to
    svc = _svc(request)
    try:
        body = await request.json()
        if not isinstance(body, dict):
            raise ValueError
    except ValueError:
        return JSONResponse({"error": "give project and op"}, status_code=400)
    try:
        act = await asyncio.to_thread(
            svc.control.create_action, "admin", held_to(),
            {"kind": "grade_work", "project_id": str(body.get("project") or ""),
             "op": str(body.get("op") or ""), "idempotency_key": f"grades-{uuid.uuid4().hex}"}, None)
    except ControlError as e:
        return JSONResponse({"error": str(e), "code": e.code}, status_code=e.status)
    return {"ok": True, "action": act}


@router.post("/admin/api/training/prep")
async def training_prep_run(request: Request):
    """Prepare the dataset on the router now (training_prep.py), or `{"stop": true}`.
    Runs as a separate low-priority process; GET /admin/api/training shows it
    under `prep`."""
    import asyncio

    from .. import training_prep
    svc = _svc(request)
    try:
        body = await request.json()
    except Exception:                                             # noqa: BLE001
        body = {}
    if isinstance(body, dict) and body.get("stop"):
        return {"ok": True, "prep": await asyncio.to_thread(training_prep.stop, svc)}
    if (busy := _shrinking_training()) is not None:
        return busy
    st = await asyncio.to_thread(training_prep.start, svc)
    if st.get("refused"):                    # v0.181.297: the archive is copying (training_lock.py)
        return JSONResponse({"error": st["refused"], "prep": st}, status_code=409)
    return {"ok": True, "prep": st}


@router.get("/admin/api/training/prep/file/{name}")
async def training_prep_file(request: Request, name: str):
    """Download one file of the dataset the router prepared."""
    from fastapi.responses import FileResponse

    from .. import training_prep
    from ..client_auth import held_to
    if name not in training_prep.FILES:
        return JSONResponse({"error": "unknown file"}, status_code=400)
    if held_to():
        return JSONResponse({"error": "this key is limited to projects, and the prepared dataset is one file for "
                                      "all projects: download captured calls instead, or use an admin key "
                                      "that is not limited to projects", "code": "limited_to_projects"}, status_code=403)
    f = training_prep.dataset_dir(_svc(request)) / name
    if not f.is_file():
        return JSONResponse({"error": "not prepared yet"}, status_code=404)
    return FileResponse(str(f), filename=f"all-sessions-{name}")


@router.post("/admin/api/training/capture/sweep")
async def training_capture_sweep(request: Request):
    """Remove the message text no kept record uses any more, now (capture.sweep_blobs).
    v0.181.297: through the archive gate: only text whose copy is verified on the
    training archive goes (unused text not archived yet is copied first)."""
    import asyncio

    from .. import training_vault
    svc = _svc(request)
    cap = getattr(svc, "capture", None)
    if cap is None:
        return JSONResponse({"error": "training capture is not set up"}, status_code=400)
    if (busy := _shrinking_training()) is not None:
        return busy
    gate = await asyncio.to_thread(training_vault.gate, svc)
    st = gate.sweep(cap.store)
    await asyncio.to_thread(gate.finish)
    if st.get("state") == "held":
        return JSONResponse({"error": "nothing removed: " + st.get("error", ""), "sweep": st},
                            status_code=409)
    return {"ok": True, "sweep": st}


@router.post("/admin/api/training/capture/compact")
async def training_capture_compact(request: Request):
    """Shrink the capture store: pack the records written before v0.181.145 (each
    message once) and give the freed space back to the disk. Runs in the
    background; GET /admin/api/training shows its progress under capture.compaction."""
    import asyncio
    cap = getattr(_svc(request), "capture", None)
    if cap is None:
        return JSONResponse({"error": "training capture is not set up"}, status_code=400)
    try:
        body = await request.json()
    except Exception:                                             # noqa: BLE001
        body = {}
    if isinstance(body, dict) and body.get("stop"):
        return {"ok": True, "compaction": cap.store.compact_stop()}
    if (busy := _shrinking_training()) is not None:
        return busy
    return {"ok": True, "compaction": await asyncio.to_thread(cap.store.compact_start)}


@router.get("/admin/api/training/capture/download")
async def training_capture_download(request: Request, hours: float = 0, backend: str = "",
                                    persona: str = "", project: str = "", quality: str = "",
                                    format: str = "chatml", limit: int = 20000,
                                    include_users: int = 0, owner: str = ""):
    """Captured calls as JSONL (already redacted): `format=chatml` is one
    {messages, tools, meta} line per successful backend call, `raw` the capture
    rows as stored. `quality=ok` keeps calls the router saw succeed with no
    thumbs-down or negative label (router_ok); `quality=verified` also needs a
    coordinator label (gate PASS, review APPROVED, vision approved). `owner`: only that
    user's calls (v0.181.371); a user not in the training exports still needs
    `include_users=1`."""
    import time as _time
    from fastapi.responses import StreamingResponse
    from .. import training_quality as tq
    svc = _svc(request)
    cap = svc.capture
    from ..client_auth import held_to
    only = held_to() or None                  # a key limited to projects gets their calls only
    if quality not in ("", "ok", "verified", "accepted"):
        return JSONResponse({"error": "quality must be ok, verified or accepted"}, status_code=400)
    if format not in ("chatml", "raw"):
        return JSONResponse({"error": "format must be chatml or raw"}, status_code=400)
    since = _time.time() - hours * 3600 if hours else 0.0
    limit = max(1, min(200000, int(limit)))
    # v0.181.326 (D15): users not ticked "include in training exports" are left out unless the
    # admin asks for them (include_users=1)
    from .. import training_prep

    def _filter():
        try:
            top = training_prep.capture_top(svc)            # first: the owners cover these
        except Exception:                                         # noqa: BLE001
            top = None
        row = training_prep.left_out_rows(svc, training_prep.leave_out(svc), top)
        if row is not None and top is None:
            raise RuntimeError("the captured rows cannot be read")
        return top, row
    from .. import owners as O
    try:
        whose = await asyncio.to_thread(O.row_owner_fn, svc) if owner else None
        top, users_row = (None, None) if include_users else await asyncio.to_thread(_filter)
    except Exception:                                             # noqa: BLE001
        return JSONResponse({"error": "the users could not be read, so nothing is exported "
                                      "(it would hold users' rows)"}, status_code=503)

    # v0.181.434: the sprints a fixed test task was cut from stay out of every training export
    tests = {(p, t) for p, ts in (await asyncio.to_thread(svc.control.test_sprints)).items() for t in ts}

    def lines():
        if cap._store is None and not cap.cfg.enabled:
            return
        after, sent = 0, 0
        while sent < limit:
            rows = cap.records(after, 500, project, backend=backend, persona=persona,
                               kind="backend_call", since=since, db=svc.db, projects=only)
            if not rows:
                return
            after = rows[-1]["id"]
            for r in rows:
                if top is not None and int(r.get("id") or 0) > top:
                    return                  # captured after the owners were read
                if users_row is not None and users_row(r):
                    continue
                if whose is not None and whose(r) != owner:
                    continue
                if (r.get("project_id"), r.get("work_task_id")) in tests:
                    continue
                if not tq.passes(r, quality):
                    continue
                if format == "raw":
                    out = r
                else:
                    out = tq.chatml_example(r)
                    if out is None:
                        continue
                    out["meta"] = {k: r.get(k) for k in ("request_id", "ts", "backend", "model",
                                                         "persona", "project_id", "role")}
                    out["meta"]["quality"] = r.get("quality")
                yield json.dumps(out, default=str, ensure_ascii=False) + "\n"
                sent += 1
                if sent >= limit:
                    return
    name = f"foundry-captured-calls-{utcnow()[:10]}.jsonl"
    return StreamingResponse(lines(), media_type="application/x-ndjson",
                             headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.get("/admin/api/training/datasets")
async def training_datasets(request: Request, project: str = "", owner: str = ""):
    """Fine-tuning datasets uploaded by the training pipeline (newest first)."""
    import os
    from ..jsonfit import loads_or
    from .. import owners as O
    svc = _svc(request)
    q, args = "SELECT * FROM training_datasets WHERE 1=1", []
    from ..client_auth import held_to
    if (held := held_to()):
        q += f" AND project_id IN ({','.join('?' * len(held))})"
        args += held
    if project:
        q += " AND project_id=?"
        args.append(project)
    if owner:                                    # v0.181.371: only that user's projects
        sql, a = await asyncio.to_thread(lambda: O.row_sql(svc, project=True))
        q += f" AND COALESCE(project_id, '') != '' AND ({sql}) = ?"
        args += [*a, owner]
    whose = await asyncio.to_thread(
        lambda: O.row_owner_fn(svc) if O.filter_names(svc) else (lambda r: ""))
    out = []
    for r in svc.db.query(q + " ORDER BY uploaded_ts DESC LIMIT 500", tuple(args)):
        m = loads_or(r.pop("manifest"), None)
        if not isinstance(m, dict):              # an older Foundry cut long manifests
            try:
                with open(os.path.join(r["path"], "manifest.json"), encoding="utf-8") as f:
                    m = loads_or(f.read(), None)
            except OSError:
                m = None
        m = m if isinstance(m, dict) else {}
        r["validation_ok"] = bool((m.get("validation") or {}).get("ok"))
        r["episodes"] = m.get("episode_count") or len(m.get("episodes") or [])
        r["created"] = m.get("created")
        r["row_owner"] = whose(r) if r.get("project_id") else ""
        out.append(r)
    return {"datasets": out}


@router.get("/admin/api/training/datasets/{dataset_id}/{name}")
async def training_dataset_file(request: Request, dataset_id: str, name: str):
    """Download a stored dataset file (data.jsonl or manifest.json)."""
    from fastapi.responses import FileResponse
    import os
    if name not in ("data.jsonl", "manifest.json"):
        return JSONResponse({"error": "file must be data.jsonl or manifest.json"}, status_code=400)
    from ..client_auth import held_to
    r = _svc(request).db.query_one("SELECT path, project_id FROM training_datasets WHERE dataset_id=?",
                                   (dataset_id,))
    if r and held_to() and r["project_id"] not in held_to():
        r = None
    if not r or not os.path.isfile(os.path.join(r["path"], name)):
        return JSONResponse({"error": "unknown dataset"}, status_code=404)
    return FileResponse(os.path.join(r["path"], name),
                        media_type="application/json" if name.endswith(".json")
                        else "application/x-ndjson", filename=f"{dataset_id}-{name}")


@router.get("/admin/api/training/episodes/{episode_id}")
async def training_episode(request: Request, episode_id: str):
    rows = _svc(request).db.query("SELECT * FROM training_episodes WHERE episode_id=?",
                                  (episode_id,))
    from ..client_auth import held_to
    if not rows or (held_to() and rows[0]["project_id"] not in held_to()):
        return JSONResponse({"error": "unknown episode"}, status_code=404)
    return _episode_card(rows[0])


_ROUTES_CACHE: dict = {}


@router.get("/admin/api/routes")
async def routes_graph(request: Request, hours: float = 24, all: int = 0, active: int = 0):
    """Routing graph from the live configuration + traffic / denials /
    failures / image jobs / brain calls in the last `hours`, plus calls in
    flight. active=1: only what was observed (no configuration)."""
    from .. import routes_view
    import asyncio
    import time as _time
    # v0.181.120: building the graph scans the request log (5 to 29 s for a day on the
    # live router, 2026-11-11) and ran ON the event loop, so every stream stalled while
    # the Routes tab was open. It now runs in a worker thread, and a result is reused
    # for a few seconds (the tab re-reads every 5 s in live mode).
    svc = _svc(request)
    key = (key_of(svc), round(float(hours), 3), bool(all), bool(active))
    ttl = 4.0 if active else 12.0
    hit = _ROUTES_CACHE.get(key)
    if hit and _time.monotonic() - hit[0] < ttl:
        return hit[1]
    data = await asyncio.to_thread(routes_view.graph, svc, hours=max(0.02, min(720.0, hours)),
                                   show_all=bool(all), active=bool(active))
    if len(_ROUTES_CACHE) > 24:
        _ROUTES_CACHE.clear()
    _ROUTES_CACHE[key] = (_time.monotonic(), data)
    return data


@router.get("/admin/api/brain/metrics")
async def brain_metrics(request: Request, hours: float = 24, buckets: int = 24):
    """Brain calls over `hours`: per hour, latency p50/p95, tokens/s, outcomes
    (failed / skipped = the request fell back to the static rule), by purpose,
    a time series and recent failures."""
    from .. import observability
    return await asyncio.to_thread(observability.brain_metrics, _svc(request).db.reader(), hours,
                                   max(4, min(96, buckets)))


@router.get("/admin/api/clients/activity")
async def clients_activity(request: Request, hours: float = 24, buckets: int = 24):
    """Who uses the router: per client key (or "untracked · <IP>" for requests
    without a key) requests, errors, tokens, personas, models, IPs, user
    agents, last seen, a request series and calls in flight."""
    from .. import observability
    return await asyncio.to_thread(observability.clients_activity, _svc(request), hours,
                                   max(4, min(96, buckets)))


@router.get("/admin/api/live")
async def live_calls(request: Request):
    """Backend calls and brain calls in flight right now, with who asked."""
    from .. import observability
    return observability.live(_svc(request))


@router.get("/admin/api/routes/edge")
async def routes_edge(request: Request, kind: str, src: str, dst: str, hours: float = 24):
    from .. import routes_view
    from ..client_auth import held_to
    from ..project_limits import own_request
    svc, only = _svc(request), held_to()
    try:
        return {"requests": [r for r in routes_view.edge_requests(svc, kind, src, dst, hours)
                             if not only or own_request(svc.db, str(r.get("request_id") or ""), only)]}
    except (KeyError, ValueError):
        return JSONResponse({"error": "unknown edge"}, status_code=400)


@router.get("/admin/api/requests/{request_id}/trace")
async def request_trace(request: Request, request_id: str):
    from .. import routes_view
    from ..client_auth import held_to
    from ..project_limits import own_request
    t = routes_view.trace(_svc(request), request_id)
    if t and (only := held_to()) and not own_request(_svc(request).db, request_id, only):
        return JSONResponse({"error": "nothing recorded for that request id among the projects of this key"},
                            status_code=404)
    if not t:
        return JSONResponse({"error": "nothing recorded for that request id"}, status_code=404)
    return t


@router.get("/admin/api/health/stalls")
async def health_stalls(request: Request):
    """Recent freezes of the event loop (longer than 2 s) with the stack that was
    running, newest first (loopwatch.py). Empty when the router never froze."""
    svc = _svc(request)
    lw = getattr(svc, "loopwatch", None)
    return {"threshold_seconds": getattr(lw, "threshold", None),
            "stalls": list(reversed(lw.stalls)) if lw is not None else [],
            # database calls that held the shared lock, or waited for it, for over a second
            "slow_db": list(reversed(getattr(svc.db, "slow_calls", None) or []))}


@router.get("/admin/api/health/functional")
async def functional_health(request: Request):
    """Per backend: reachable (HTTP) vs serving (a real or probe generation
    recently succeeded), last success / failure, calls and errors in the last
    hour; plus the brain and the image-job backlog."""
    svc = _svc(request)
    media = {}
    try:
        m = svc.media.summary()
        media = {"active": m["active"], "failed_24h": (m["last_24h"] or {}).get("failed", 0),
                 "backend": m["backend"], "backend_error": m["backend_error"]}
    except Exception:                                             # noqa: BLE001
        pass
    return {"backends": svc.health.status(), "brain": getattr(svc, "_brain_health", None),
            "queues": getattr(svc.pool, "queue_status", lambda: [])(),
            "breakers": getattr(svc.pool, "breaker_status", lambda: [])(),
            "media": media, "fresh_minutes": svc.config_store.config.health.fresh_minutes,
            "probe_minutes": svc.config_store.config.health.probe_minutes,
            "probe_paid": svc.config_store.config.health.probe_paid,
            "probe_timeout_seconds": svc.config_store.config.health.probe_timeout_seconds}


_HEALTH_INTS = {"probe_minutes": (0, 10080), "probe_timeout_seconds": (10, 3600),
                "fresh_minutes": (1, 10080)}


@router.post("/admin/api/config/health")
async def set_health(request: Request):
    """v0.181.295: functional health settings {probe_minutes, probe_paid,
    probe_timeout_seconds, fresh_minutes}. Live: health.py reads them per call."""
    svc = _svc(request)
    body = await request.json()
    if not isinstance(body, dict):
        return JSONResponse({"error": "expected a JSON object"}, status_code=400)
    updates: dict = {}
    try:
        for k, (lo, hi) in _HEALTH_INTS.items():
            if k in body:
                updates[k] = _num(body, k, lo, hi)
        if "probe_paid" in body:
            updates["probe_paid"] = _flag(body, "probe_paid")
    except _Bad as e:
        return JSONResponse({"error": str(e)}, status_code=400)

    def mutate(raw):
        raw.setdefault("health", {}).update(updates)
    bad = _save_or_400(svc, mutate)
    if bad is not None:
        return bad
    return {"ok": True, "health": svc.config_store.config.health.model_dump()}


@router.post("/admin/api/health/probe")
async def functional_probe(request: Request):
    """{backend, model?}: one tiny real generation on exactly that backend."""
    svc = _svc(request)
    body = await request.json()
    try:
        return await svc.health.probe(body.get("backend") or "", body.get("model") or None)
    except KeyError:
        return JSONResponse({"error": "no such backend"}, status_code=404)


@router.post("/admin/api/backends/{name}/reset-breaker")
async def reset_breaker(request: Request, name: str):
    """Close a backend's circuit breaker now (after fixing the backend)
    instead of waiting for the cooldown and a trial call."""
    pool = _svc(request).pool
    if not getattr(pool, "reset_breaker", None) or not pool.reset_breaker(name):
        return JSONResponse({"error": "no such backend"}, status_code=404)
    return {"ok": True}


@router.get("/admin/api/budgets")
async def budgets_monitor(request: Request):
    """Budget ledger monitor: accounts (provider-reported vs measured),
    calls in flight, client/persona breakdowns, rules and their use, denials,
    pause switches."""
    from .. import budget
    svc = _svc(request)
    out = await budget.monitor(svc)
    out["retention_days"] = svc.config_store.config.budgets.retention_days   # v0.181.295
    return out


@router.post("/admin/api/budgets/pause")
async def budgets_pause(request: Request):
    """{scope: account|backend|persona|client, value, paused: bool, note}."""
    svc = _svc(request)
    body = await request.json()
    try:
        svc.ledger.set_pause(body.get("scope") or "", str(body.get("value") or "").strip(),
                             bool(body.get("paused", True)), str(body.get("note") or "")[:200])
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    svc.db.log_event("warning" if body.get("paused", True) else "info", "budgets",
                     f"{body.get('scope')} {body.get('value')!r} "
                     f"{'PAUSED' if body.get('paused', True) else 'resumed'}")
    return {"ok": True, "pauses": svc.ledger.pauses()}


@router.post("/admin/api/config/budgets")
async def set_budgets(request: Request):
    """{enabled?, retention_days?, rules?: [BudgetRule]} — rules replace the list."""
    from ..config import BudgetsConfig
    svc = _svc(request)
    body = await request.json()
    cur = svc.config_store.config.budgets.model_dump()
    for k in ("enabled", "retention_days", "rules"):
        if k in body:
            cur[k] = body[k]
    if "retention_days" in body:
        try:
            cur["retention_days"] = _num(body, "retention_days", 1, 3650)
        except _Bad as e:
            return JSONResponse({"error": str(e)}, status_code=400)
    try:
        validated = BudgetsConfig.model_validate(cur)
    except Exception as e:                                        # noqa: BLE001
        return JSONResponse({"error": f"invalid budgets: {e}"}, status_code=400)
    names = [r.name for r in validated.rules]
    if len(names) != len(set(names)):
        return JSONResponse({"error": "rule names must be unique"}, status_code=400)
    # Only what differs from the defaults goes into config.yaml (keeps the file
    # and its version diffs readable); a rule always keeps its name.
    dumped = validated.model_dump(exclude_defaults=True)
    if "rules" in cur:
        dumped["rules"] = [{"name": r.name, **r.model_dump(exclude_defaults=True)}
                           for r in validated.rules]

    def mutate(raw):
        raw["budgets"] = dumped
    cfg = svc.config_store.save(mutate)
    return {"ok": True, "budgets": cfg.budgets.model_dump()}


@router.get("/admin/api/media")
async def media_overview(request: Request):
    """Image jobs: budget use, models (last success = verified), config and
    the recent jobs of every client."""
    svc = _svc(request)
    base = str(request.base_url).rstrip("/")
    limit = int(request.query_params.get("limit", 30))
    owner = str(request.query_params.get("owner") or "")
    from .. import owners as O
    names = await asyncio.to_thread(O.filter_names, svc)
    if names:
        mark = await asyncio.to_thread(lambda: O.row_sql(svc, owner=True, client=True))
        rows = await asyncio.to_thread(lambda: svc.media.list_jobs(limit, mark=mark,
                                                                   owner=owner))
    else:
        rows, mark = [] if owner else svc.media.list_jobs(limit), None
    return {"summary": svc.media.summary(mark=mark, owner=owner),
            "config": svc.config_store.config.media.model_dump(), "owners": names,
            "jobs": [svc.media.view(r, base) | ({"row_owner": r["row_owner"]} if names else {})
                     for r in rows]}


@router.get("/admin/api/media/artifacts/{job_id}/{index}")
async def media_artifact_admin(request: Request, job_id: str, index: int):
    hit = _svc(request).media.artifact_path(job_id, index)
    if hit is None:
        return JSONResponse({"error": "no such artifact"}, status_code=404)
    return FileResponse(hit[0], media_type=hit[1]["mime"])


@router.post("/admin/api/media/jobs/{job_id}/cancel")
async def media_cancel_admin(request: Request, job_id: str):
    svc = _svc(request)
    row = await svc.media.cancel(job_id)
    if row is None:
        return JSONResponse({"error": "no such job"}, status_code=404)
    return svc.media.view(row)


_AUDIO_STR = ("default_speech", "job_library", "default_voice_description", "stt_server", "stt_tool",
              "default_voice", "speech_tool", "job_check_tool")
_AUDIO_NUM = {"job_timeout_seconds": (10, 3600), "stt_timeout_seconds": (30, 7200),
              "max_audio_mb": (1, 2000), "job_poll_seconds": (0.5, 60),
              "max_input_chars": (100, 1_000_000), "fetch_timeout_seconds": (5, 3600)}
_AUDIO_FLOAT = ("max_audio_mb", "job_poll_seconds")


@router.get("/admin/api/config/audio")
async def get_audio(request: Request):
    """The speech (TTS) and speech-to-text settings the Media page edits (v0.181.279)."""
    a = _svc(request).config_store.config.audio
    return {"audio": a.model_dump()}


@router.post("/admin/api/config/audio")
async def set_audio(request: Request):
    svc = _svc(request)
    body = await request.json()
    updates: dict = {}
    if "enabled" in body:
        updates["enabled"] = bool(body["enabled"])
    for k in _AUDIO_STR:
        if k in body:
            updates[k] = str(body[k] or "").strip()
    for k, (lo, hi) in _AUDIO_NUM.items():
        if k in body:
            if isinstance(body[k], bool):
                return JSONResponse({"error": f"{k} must be a number"}, status_code=400)
            try:
                updates[k] = max(lo, min(hi, float(body[k])))
            except (TypeError, ValueError):
                return JSONResponse({"error": f"{k} must be a number"}, status_code=400)
            if k not in _AUDIO_FLOAT:
                updates[k] = int(updates[k])
    if "job_library" in updates and not updates["job_library"]:
        updates.pop("job_library")                # empty keeps the library it has
    try:
        # v0.181.295: speech routing ({model: server}, {alias: model}, {voice: name})
        for k in ("speech_servers", "speech_aliases", "voices"):
            if k in body:
                updates[k] = _str_map(body[k], k)
        if "job_servers" in body:
            updates["job_servers"] = _str_list(body["job_servers"], "job_servers")
        if "fetch_hosts" in body:
            updates["fetch_hosts"] = _str_list(body["fetch_hosts"], "fetch_hosts", lower=True)
    except _Bad as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    cur = svc.config_store.config.audio
    servers = updates.get("speech_servers", cur.speech_servers)
    default = updates.get("default_speech", cur.default_speech)
    if ("speech_servers" in updates or "default_speech" in updates) and servers \
            and default and default not in servers:
        return JSONResponse({"error": f"default_speech {default!r} is not one of the speech "
                                      f"models: {', '.join(servers)}"}, status_code=400)
    for alias, target in updates.get("speech_aliases", {}).items():
        if servers and target not in servers:
            return JSONResponse({"error": f"speech alias {alias!r} points at {target!r}, which "
                                          "is not one of the speech models"}, status_code=400)

    def mutate(raw):
        raw.setdefault("audio", {}).update(updates)
    cfg = svc.config_store.save(mutate)
    return {"ok": True, "audio": cfg.audio.model_dump()}


@router.get("/admin/api/media/webhook")
async def media_webhook_get(request: Request):
    """Whether Media_Gen's job webhook has a secret (never the secret itself)."""
    from .. import mg_hooks
    svc = _svc(request)
    m = svc.config_store.config.media
    return {"enabled": m.job_webhook, "accept_v1": m.job_webhook_accept_v1,
            "secret_set": mg_hooks.has_secret(svc.db), "path": "/hooks/media-gen"}


@router.post("/admin/api/media/webhook")
async def media_webhook_secret(request: Request):
    """Set ({"secret": "..."}) or clear ({"secret": ""}) the shared secret Media_Gen signs
    its job webhook with. Write-only: it is never sent back."""
    from .. import mg_hooks
    svc = _svc(request)
    body = await request.json()
    secret = str((body or {}).get("secret") or "").strip()
    if secret and len(secret) < 16:
        return JSONResponse({"error": "use a secret of at least 16 characters"}, status_code=400)
    mg_hooks.set_secret(svc.db, secret)
    svc.db.log_event("info", "media", "Media_Gen webhook secret " + ("set" if secret else "cleared"))
    return {"ok": True, "secret_set": bool(secret)}


_MEDIA_INTS = {"max_concurrent": (1, 8), "max_queued": (1, 100), "jobs_per_5h": (0, 10000),
               "jobs_per_day": (0, 100000), "client_jobs_per_day": (0, 100000),
               "max_images_per_job": (1, 10), "job_timeout_seconds": (30, 3600),
               "max_attempts": (1, 5), "dedupe_minutes": (0, 1440), "retention_days": (0, 3650),
               # v0.181.136: files tools make in a chat
               "job_wait_seconds": (0, 1800), "tool_inline_wait_seconds": (0, 1800),
               "job_check_every_seconds": (2, 60), "job_wait_max_queue": (0, 100),
               "public_link_ttl_hours": (1, 8760),
               # v0.181.295: the Media_Gen fallback for image jobs
               "fallback_timeout_seconds": (30, 7200)}
# v0.181.295: decimal settings, clamped like the whole numbers above
_MEDIA_FLOATS = {"max_input_mb": (0.1, 500.0), "tool_output_max_total_gb": (0.1, 100000.0),
                 "fallback_poll_seconds": (0.5, 60.0)}


@router.post("/admin/api/config/media")
async def set_media(request: Request):
    svc = _svc(request)
    body = await request.json()
    updates: dict = {}
    for k, (lo, hi) in _MEDIA_INTS.items():
        if k in body:
            if isinstance(body[k], bool):
                return JSONResponse({"error": f"{k} must be an integer"}, status_code=400)
            try:
                updates[k] = max(lo, min(hi, int(body[k])))
            except (TypeError, ValueError):
                return JSONResponse({"error": f"{k} must be an integer"}, status_code=400)
    for k, (lo, hi) in _MEDIA_FLOATS.items():
        if k in body:
            if isinstance(body[k], bool):
                return JSONResponse({"error": f"{k} must be a number"}, status_code=400)
            try:
                updates[k] = max(lo, min(hi, float(body[k])))
            except (TypeError, ValueError):
                return JSONResponse({"error": f"{k} must be a number"}, status_code=400)
    for k in ("enabled", "allow_paid_api", "mcp_tools", "tool_outputs", "audio_html",
              "video_html", "tool_fetch_no_store", "job_webhook", "job_webhook_accept_v1",
              "vision_fetch_urls", "tool_fetch_urls"):
        if k in body:
            updates[k] = bool(body[k])
    for k in ("backend", "default_model", "draft_model", "attachments_upload_url",
              "job_check_tool", "video_server", "video_tool", "video_library",
              "fallback_server", "fallback_library"):
        if k in body:
            updates[k] = str(body[k] or "").strip()
    if "fallback_library" in updates and not updates["fallback_library"]:
        updates.pop("fallback_library")           # empty keeps the library it has
    try:
        if "tool_fetch_hosts" in body:
            updates["tool_fetch_hosts"] = _str_list(body["tool_fetch_hosts"], "tool_fetch_hosts",
                                                    lower=True)
        if "fallback_libraries" in body:
            # {client id: Media_Gen library}, or text with one "client: library" per line
            updates["fallback_libraries"] = _str_map(body["fallback_libraries"],
                                                     "fallback_libraries")
    except _Bad as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    if "public_base_url" in body:
        base = str(body["public_base_url"] or "").strip().rstrip("/")
        if base and not base.startswith(("http://", "https://")):
            return JSONResponse({"error": "public_base_url must start with http:// or https://"},
                                status_code=400)
        updates["public_base_url"] = base
    if "tool_output_max_mb" in body:
        try:
            updates["tool_output_max_mb"] = max(1.0, min(4096.0, float(body["tool_output_max_mb"])))
        except (TypeError, ValueError):
            return JSONResponse({"error": "tool_output_max_mb must be a number"}, status_code=400)
    if "model_viewer_url" in body:
        # v0.181.249: the script the "view in 3D" page loads; "" = no viewer
        url = str(body["model_viewer_url"] or "").strip()
        if url and not url.startswith("https://"):
            return JSONResponse({"error": "model_viewer_url must start with https://"},
                                status_code=400)
        updates["model_viewer_url"] = url
    for key in ("job_no_wait_tools", "no_fetch_tools", "core_tools"):
        if key in body:
            names = body[key]
            if isinstance(names, str):
                names = names.replace("\n", ",").split(",")
            if not isinstance(names, list):
                return JSONResponse({"error": f"{key} must be a list"}, status_code=400)
            updates[key] = [str(n).strip() for n in names if str(n).strip()]
    if len(updates.get("core_tools") or []) > 15:
        return JSONResponse({"error": "core_tools: at most 15 tools (a small model picks worse "
                                      "from a longer list)"}, status_code=400)
    if "tool_notes" in body:
        # v0.181.269: {tool: note}, or text with one "tool: note" per line
        notes = body["tool_notes"]
        if isinstance(notes, str):
            parsed = {}
            for line in notes.splitlines():
                if not line.strip():
                    continue
                tool, sep, note = line.partition(":")
                if not sep or not tool.strip() or not note.strip():
                    return JSONResponse({"error": f"tool_notes: {line.strip()!r} is not "
                                                  "'tool: note'"}, status_code=400)
                parsed[tool.strip()] = note.strip()
            notes = parsed
        if not isinstance(notes, dict):
            return JSONResponse({"error": "tool_notes must be {tool: note}"}, status_code=400)
        updates["tool_notes"] = {str(k).strip(): str(v).strip() for k, v in notes.items()
                                 if str(k).strip() and str(v).strip()}
    if "attachments_fetch_hosts" in body:
        hosts = body["attachments_fetch_hosts"]
        if isinstance(hosts, str):
            hosts = hosts.replace("\n", ",").split(",")
        if not isinstance(hosts, list):
            return JSONResponse({"error": "attachments_fetch_hosts must be a list"},
                                status_code=400)
        updates["attachments_fetch_hosts"] = [str(h).strip().lower() for h in hosts
                                              if str(h).strip()]
    if "models" in body:
        models = body["models"]
        if isinstance(models, str):
            models = [m.strip() for m in models.replace("\n", ",").split(",")]
        if not isinstance(models, list):
            return JSONResponse({"error": "models must be a list"}, status_code=400)
        updates["models"] = [str(m).strip() for m in models if str(m).strip()]
    allowed = updates.get("models", svc.config_store.config.media.models)
    for k in ("default_model", "draft_model"):
        v = updates.get(k)
        if v and v not in allowed:
            return JSONResponse({"error": f"{k} {v!r} is not in models"}, status_code=400)

    def mutate(raw):
        raw.setdefault("media", {}).update(updates)
    cfg = svc.config_store.save(mutate)
    if "tool_notes" in updates:
        try:
            svc.tool_registry.refresh_notes()          # applied now, not at the next sync
        except Exception:                                         # noqa: BLE001
            pass
    return {"ok": True, "media": cfg.media.model_dump()}


@router.post("/admin/api/config/meridian")
async def set_meridian(request: Request):
    svc = _svc(request)
    body = await request.json()
    allowed = {"quota_path", "min_window_fraction", "conserve_premium_at",
               "conserve_strong_at", "conserve_fable_at", "usage_credits",
               "confirm_user_paid_at", "quota_poll_seconds", "usage_profile"}
    updates = {k: v for k, v in body.items() if k in allowed}
    for k in allowed - {"quota_path", "usage_credits", "usage_profile"}:
        v, poll = updates.get(k), k == "quota_poll_seconds"
        if k in updates and (isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
                             or v < 0 or (v != int(v) if poll else v > 1)):
            return JSONResponse({"error": f"{k} must be " + ("a whole number of seconds" if poll else
                                 "from 0 to 1 (0.75 is 75 %)")}, status_code=400)

    def mutate(raw):
        raw.setdefault("meridian", {}).update(updates)
    cfg = svc.config_store.save(mutate)
    svc.meridian_usage.cfg = cfg.meridian
    svc.meridian_usage.clear_cache()
    return {"ok": True, "meridian": cfg.meridian.model_dump()}


# --------------------------------------------------------------------------- #
# Meridian re-authentication (do it from the UI, not by SSHing into the host)  #
# --------------------------------------------------------------------------- #

@router.get("/admin/api/meridian/auth")
async def meridian_auth_settings(request: Request):
    """The companion's address and whether it has a token. Only an older Meridian needs it to sign in."""
    from ..meridian_auth import auth_settings
    svc = _svc(request)
    return {**auth_settings(svc.db),
            "usage_profile": svc.config_store.config.meridian.usage_profile or ""}


@router.post("/admin/api/meridian/auth_config")
async def set_meridian_auth_config(request: Request):
    """Set the auth companion URL (+ optional bearer token — blank keeps the
    existing one). Same kv-stored pattern as the gateway inspect companion."""
    from ..meridian_auth import auth_settings, set_auth_settings
    svc = _svc(request)
    body = await request.json()
    set_auth_settings(svc.db, str(body.get("url") or ""),
                      body.get("token") if "token" in body else None)
    return {"ok": True, **auth_settings(svc.db)}


@router.get("/admin/api/meridian/signin")
async def meridian_signin_state(request: Request):
    """Each Claude account's sign-in at Meridian: signed in or not, until when, when it was looked at
    (meridian_signin.py). No address, no organization, no code."""
    return _svc(request).usage_guard.signin.view()


@router.post("/admin/api/meridian/signin/{step}")
async def meridian_signin_step(step: str, request: Request):
    """{connection} for `look`, `start` (gives the link and an id) and `refresh`; {connection, id, code}
    for `complete`. The profile is always the connection's own. Only for the owner."""
    from ..usage_stop import StopError, the_owner
    from .alerts_routes import _not_the_owner
    svc, who = _svc(request), the_owner()
    if not who:
        return _not_the_owner(svc)
    try:
        body = await request.json()
    except ValueError:
        body = {}
    body = body if isinstance(body, dict) else {}
    s, name = svc.usage_guard.signin, str(body.get("connection") or "")
    try:
        if step == "look":
            await s.read()
            return s.view()
        if step == "start":
            return await s.start(name)
        if step == "complete":
            return await s.complete(name, str(body.get("id") or ""), body.get("code"), who)
        if step == "refresh":
            return await s.refresh(name, who)
    except StopError as e:
        return JSONResponse({"error": str(e), "code": e.code}, status_code=e.status)
    return JSONResponse({"error": "no such step"}, status_code=404)


# --------------------------------------------------------------------------- #
# Model registry (§4.9 item 2)                                                #
# --------------------------------------------------------------------------- #

@router.get("/admin/api/models")
async def list_models(request: Request):
    from .. import thinking
    svc = _svc(request)
    from ..lanes import all_models as _all_models
    reachable = set(_all_models(svc.pool).keys())
    rows = svc.registry.list_models()
    for r in rows:
        r["reachable"] = r["id"] in reachable
    # Reachable-but-unregistered models should be visible too
    for mid in sorted(reachable - {r["id"] for r in rows}):
        rows.append({"id": mid, "reachable": True, "source": None})
    # Curated thinking-level menu per model (Q1): the effort levels that are
    # actually meaningful for each — empty = model doesn't support thinking.
    held = getattr(svc.pool, "held_back", None)
    for r in rows:
        if not r["reachable"] and callable(held):
            r["blocked"] = held(r["id"])       # a paid connection has it and stays out (connections.py)
        btype = (svc.pool.backend_info(r["id"]) or {}).get("type", "")
        r["thinking_levels"] = thinking.supported_levels(
            r["id"], r.get("capabilities"), btype)
    # Research readiness rides along so the UI can grey out the button with a
    # real reason instead of reporting success for work that can't happen.
    ready, reason = (svc.research.prerequisites() if svc.research
                     else (False, "research agent not initialized"))
    return {"models": rows, "research_ready": ready, "research_reason": reason}


@router.post("/admin/api/models/update")
async def update_model(request: Request):
    svc = _svc(request)
    body = await request.json()
    model_id = body.pop("id", None)
    if not model_id:
        return JSONResponse({"error": "id required"}, status_code=400)
    svc.registry.manual_update(model_id, **body)
    return {"ok": True, "model": svc.registry.get(model_id)}


@router.post("/admin/api/models/toggle")
async def toggle_model(request: Request):
    """Governance enable/disable (registry redesign item 2): excluded from
    ranking and tool generation entirely — an immediate tool sync makes the
    ask_* tool appear/disappear right away."""
    svc = _svc(request)
    body = await request.json()
    model_id = body.get("id")
    if not model_id:
        return JSONResponse({"error": "id required"}, status_code=400)
    enabled = bool(body.get("enabled", True))
    svc.registry.set_enabled(model_id, enabled)
    await svc.tool_registry.sync(svc.pool)
    return {"ok": True, "id": model_id, "enabled": enabled}


@router.post("/admin/api/models/seed")
async def apply_seed(request: Request):
    from ..registry.reference_seed import apply_reference_seed
    svc = _svc(request)
    count = apply_reference_seed(svc.registry)
    return {"ok": True, "applied": count}


@router.get("/admin/api/models/benchmarks")
async def model_benchmarks(request: Request, model_id: str):
    from ..registry.models_db import score_source
    svc = _svc(request)
    bench = svc.registry.benchmarks(model_id)
    for b in bench:
        # score_source (seed|researched|observed|conflation|manual_override) so
        # the UI can flag a seed ESTIMATE instead of rendering it as observed data.
        b["score_source"] = score_source(b)
    # Cross-model duplicate flags: named benchmarks whose exact value also sits
    # on an unrelated model (mis-attribution signature) — surfaced for review.
    return {"benchmarks": bench,
            "named": svc.registry.named_benchmarks(model_id),
            "cross_model_flags": svc.registry.cross_model_named_flags(model_id)}


@router.post("/admin/api/models/named_benchmark/add")
async def add_named_benchmark(request: Request):
    """Manually add a named benchmark (real vendor data the research pipeline
    hasn't captured yet — e.g. a brand-new vendor page SearXNG can't find).
    Tagged source='manual' so a later research pass never clobbers it."""
    svc = _svc(request)
    b = await request.json()
    model_id = (b.get("model_id") or "").strip()
    name = (b.get("benchmark_name") or "").strip()
    if not model_id or not name:
        return JSONResponse({"error": "model_id and benchmark_name required"},
                            status_code=400)
    try:
        score = float(b.get("score"))
    except (TypeError, ValueError):
        return JSONResponse({"error": "score must be a number"}, status_code=400)
    svc.registry.upsert_named_benchmark(
        model_id, name, (b.get("category") or "coding"), score,
        (b.get("scale") or "percent"), source_url=str(b.get("source_url") or "")[:500],
        source="manual")
    return {"ok": True, "named": svc.registry.named_benchmarks(model_id)}


@router.post("/admin/api/models/named_benchmark/delete")
async def delete_named_benchmark(request: Request):
    svc = _svc(request)
    b = await request.json()
    model_id, name = b.get("model_id") or "", b.get("benchmark_name") or ""
    svc.registry.delete_named_benchmark(model_id, name)
    return {"ok": True, "named": svc.registry.named_benchmarks(model_id)}


@router.post("/admin/api/models/reset_benchmarks")
async def reset_benchmarks(request: Request):
    """Clear a model's automatic benchmark rows (research/seed/observed; manual
    overrides preserved) and re-apply the reference-seed defaults — the fix for
    a row stamped with a wrong number (e.g. an extractor conflating two
    categories into one score)."""
    from ..registry.reference_seed import apply_seed_to_model
    svc = _svc(request)
    body = await request.json()
    model_id = body.get("model_id") or ""
    if not model_id:
        return JSONResponse({"error": "model_id required"}, status_code=400)
    removed = svc.registry.reset_benchmarks(model_id)
    reseeded = apply_seed_to_model(svc.registry, model_id)
    return {"ok": True, "removed": removed, "reseeded": reseeded,
            "benchmarks": svc.registry.benchmarks(model_id)}


@router.post("/admin/api/models/refresh")
async def refresh_models(request: Request):
    from ..registry.openrouter_ingest import poll_openrouter
    svc = _svc(request)
    count = await poll_openrouter(svc.db, svc.registry, svc.http, force=True)
    return {"ok": True, "ingested": count}


@router.post("/admin/api/models/research")
async def research_model(request: Request):
    svc = _svc(request)
    body = await request.json()
    model_id = body.get("model_id") or ""
    # Never report success for an action whose outcome depends on something
    # that hasn't happened: check the prerequisites before queueing.
    ready, reason = (svc.research.prerequisites() if svc.research
                     else (False, "research agent not initialized"))
    if not ready:
        return JSONResponse({"ok": False, "queued": False, "error": reason},
                            status_code=409)
    queued = svc.research.enqueue(model_id)
    return {"ok": True, "queued": queued,
            "note": None if queued else "already queued"}


# --------------------------------------------------------------------------- #
# Personas (§4.9 item 4)                                                      #
# --------------------------------------------------------------------------- #

@router.get("/admin/api/personas")
async def list_personas(request: Request):
    return {"personas": _svc(request).personas.list()}


@router.post("/admin/api/personas")
async def upsert_persona(request: Request):
    svc = _svc(request)
    body = await request.json()
    name = body.pop("virtual_name", None)
    if not name:
        return JSONResponse({"error": "virtual_name required"}, status_code=400)
    # the same rules the operator chat's persona tools use (persona_rules.py)
    from .. import persona_rules
    clean, errors, warnings = persona_rules.validate(svc, body, allow_unknown=True)
    if errors:
        return JSONResponse({"error": "; ".join(errors), "errors": errors,
                             "warnings": warnings}, status_code=400)
    svc.personas.upsert(name, **clean)
    return {"ok": True, "persona": svc.personas.get(name), "warnings": warnings}


@router.get("/admin/api/scoreboard")
async def scoreboard(request: Request, hours: float = 168, persona: str = ""):
    """Turn-assist scoreboard: per conversation (turns, tool calls, errors per
    100 calls, interventions, frontier calls), errors by context zone."""
    from .. import interventions
    return await asyncio.to_thread(interventions.scoreboard, _svc(request).db.reader(),
                                   hours=hours, persona=persona)


@router.get("/admin/api/interventions")
async def list_interventions(request: Request, hours: float = 24, limit: int = 200,
                             conversation: str = ""):
    from datetime import datetime, timedelta, timezone
    from ..client_auth import held_to
    from ..project_limits import own_requests_sql
    since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    q, args = "SELECT * FROM interventions WHERE ts >= ?", [since]
    if only := held_to():                    # a key limited to projects: their requests only
        own, more = own_requests_sql(only, "request_id")
        q, args = q + " AND " + own, args + more
    if conversation:
        q += " AND conversation_key = ?"
        args.append(conversation)
    q, args = q + " ORDER BY id DESC LIMIT ?", (*args, max(1, min(int(limit), 2000)))
    rows = await asyncio.to_thread(_svc(request).db.reader().query, q, args) if only else _svc(request).db.query(q, args)
    return {"interventions": rows}


@router.get("/admin/api/interventions/export")
async def export_interventions(request: Request, hours: float = 24 * 30, kinds: str = ""):
    """JSONL fine-tuning material: trigger → intervention (→ what came next)."""
    from fastapi.responses import PlainTextResponse
    from .. import interventions
    from ..client_auth import held_to
    body = interventions.export_jsonl(_svc(request).db, hours=hours,
                                      kinds=[k for k in kinds.split(",") if k] or None, only=held_to())
    return PlainTextResponse(body, media_type="application/x-ndjson", headers={
        "Content-Disposition": "attachment; filename=foundry-interventions.jsonl"})


# ---- data management (Logs -> Data) ------------------------------------------------

@router.get("/admin/api/data/tables")
async def data_tables(request: Request):
    from .. import datatools
    svc = _svc(request)
    cfg = svc.config_store.config.data_retention
    # counting every table takes seconds on a large database: off the event loop
    return {"tables": await asyncio.to_thread(datatools.stats, svc.db, cfg.days),
            "retention": cfg.model_dump(), "formats": list(datatools.FORMATS)}


@router.get("/admin/api/data/export")
async def data_export(request: Request, table: str, format: str = "jsonl",
                      hours: float = 0, limit: int = 0):
    """One table as JSONL / CSV / JSON. Extra query params that name a column
    filter on it (e.g. &conversation_key=… &persona=…)."""
    from .. import datatools
    svc = _svc(request)
    if (busy := await _unclean(svc, [table])) is not None:
        return busy
    reserved = {"table", "format", "hours", "limit"}
    where = {k: v for k, v in request.query_params.items() if k not in reserved}
    try:
        path = await _export(datatools.export_file, svc.db, table, format, hours, limit, where)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    media = {"csv": "text/csv", "json": "application/json"}.get(format, "application/x-ndjson")
    return _export_answer(path, media, f"foundry-{table}.{format}")


async def _unclean(svc, tables: list):
    """v0.181.430: an answer that says which of these tables (none named: all) hold rows that are
    still to be cleaned once more (clean_again.py); None when there are none."""
    from .. import clean_again
    left = (await asyncio.to_thread(clean_again.waiting, svc))["tables"]
    left = {t: n for t, n in sorted(left.items()) if n and (not tables or t in tables)}
    return JSONResponse({"error": "not downloaded yet: rows of " + ", ".join(f"{t} ({n:,})" for t, n in left.items()) +
                         " are cleaned once more first, right after the secret store is unlocked (Access, "
                         "Secrets). Other tables can be downloaded."}, status_code=503) if left else None


async def _export(make, *args) -> str:
    """The file `make(*args)` writes on a worker thread; deleted when the client left meanwhile."""
    job = asyncio.ensure_future(asyncio.to_thread(make, *args))
    try:
        return await asyncio.shield(job)
    except asyncio.CancelledError:
        job.add_done_callback(lambda t: t.cancelled() or t.exception() or _drop(t.result()))
        raise


def _drop(path: str) -> asyncio.Future:
    """Delete a file on a worker thread: freeing a large one takes time that the
    router's other requests would wait (0.06 s for 130 MB on a busy machine). It goes even when
    nobody waits."""
    return asyncio.get_running_loop().run_in_executor(
        None, lambda: Path(path).unlink(missing_ok=True))


def _export_answer(path: str, media: str, name: str):
    """An export's temporary file, deleted once it was sent (or the client went away)."""
    class Answer(FileResponse):
        async def __call__(self, scope, receive, send) -> None:
            try:
                await super().__call__(scope, receive, send)
            finally:
                await asyncio.shield(_drop(path))
    return Answer(path, media_type=media, headers={
        "Content-Disposition": f"attachment; filename={name}"})


@router.get("/admin/api/data/export-all")
async def data_export_all(request: Request, format: str = "jsonl", hours: float = 0,
                          tables: str = ""):
    """Every exportable table (or a comma list) as one zip + manifest.json."""
    from .. import datatools
    if (busy := await _unclean(_svc(request), [t for t in tables.split(",") if t])) is not None:
        return busy
    try:
        path = await _export(datatools.export_all_file, _svc(request).db, format, hours,
                             [t for t in tables.split(",") if t] or None)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return _export_answer(path, "application/zip", f"foundry-data-{format}.zip")


@router.post("/admin/api/data/clear")
async def data_clear(request: Request):
    """{"table": ..., "older_than_days": N (0 = everything)} — log tables only. While the clean-ups
    wait (v0.181.430) it says what would be lost and deletes only when asked again with "anyway": true."""
    from .. import datatools
    body = await request.json()
    try:
        days = float(body.get("older_than_days") or 0)
    except (TypeError, ValueError):
        return JSONResponse({"error": "older_than_days must be a number"}, status_code=400)
    if days < 0:
        # a negative cutoff lies in the future and matched every row (v0.181.294)
        return JSONResponse({"error": "older_than_days must be 0 (all rows) or more"},
                            status_code=400)
    if body.get("anyway") is not True and (ask := await asyncio.to_thread(
            _clear_loses, _svc(request), str(body.get("table") or ""))):
        return JSONResponse({"error": ask, "code": "clean_ups_wait"}, status_code=409)
    try:
        n = await asyncio.to_thread(datatools.clear, _svc(request).db, body.get("table") or "",
                                    days)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return {"ok": True, "deleted": n, "held": _held(_svc(request), body.get("table"))}


def _clear_loses(svc, table: str) -> str:
    """What is lost when rows of this table are deleted by hand now; "" when nothing waits. The
    router's own clean-ups delete nothing then, but this is the owner's order."""
    from .. import clean_again, datatools, training_vault
    if table not in datatools.LOG_TABLES or not (why := training_vault.waits(svc)):
        return ""
    n = clean_again.waiting(svc)["tables"].get(table, 0)
    return (f"The router's own clean-ups wait now: {why}. Rows of {table} that are deleted by hand now get no copy "
            "on the training archive and cannot be brought back"
            + (f"; {n:,} of them still wait to be cleaned once more." if n else "."))


def _held(svc, table) -> str:
    """Why rows of this table stayed: the history file does not have them yet."""
    from ..history import TABLES
    return svc.history.error if table in TABLES and svc.history.on else ""


@router.get("/admin/api/history")
async def history_view(request: Request):
    """The history file (history.py, v0.181.428): its size, its last copy and its settings."""
    return await asyncio.to_thread(_svc(request).history.view)


@router.post("/admin/api/config/history")
async def set_history(request: Request):
    from ..config import HistoryConfig
    from ..errors import describe_exception
    svc = _svc(request)
    body = await request.json()
    keys = tuple(HistoryConfig.model_fields)
    if not isinstance(body, dict) or not body or any(k not in keys for k in body):
        return JSONResponse({"error": "only these can be set: " + ", ".join(keys)}, status_code=400)
    try:
        new = HistoryConfig.model_validate({**svc.config_store.config.history.model_dump(), **body})
    except ValueError as e:
        return JSONResponse({"error": describe_exception(e)}, status_code=400)

    def mutate(raw):
        raw["history"] = new.model_dump()
    try:
        cfg = svc.config_store.save(mutate)
    except Exception as e:                                        # noqa: BLE001
        return JSONResponse({"error": describe_exception(e)}, status_code=400)
    return {"ok": True, "history": cfg.history.model_dump()}


@router.post("/admin/api/data/prune")
async def data_prune(request: Request):
    """Retention now. v0.181.297: through the archive gate (training_vault.py): a row
    goes only once its copy is verified on the training archive."""
    from .. import datatools, training_vault
    svc = _svc(request)

    def go():
        gate = training_vault.gate(svc)
        pruned = datatools.prune(svc.db, svc.config_store.config.data_retention.days, gate)
        return pruned, gate.finish()
    pruned, summary = await asyncio.to_thread(go)
    return {"ok": True, "pruned": pruned, "archive": summary}


# ---- disk space (Logs -> Storage, v0.181.282) ------------------------------

@router.get("/admin/api/storage")
async def storage_report(request: Request, refresh: int = 0):
    """Free disk on the data folder, each database's size and the space it could
    give back, folder sizes, the shrink running now and the last ones."""
    from .. import storage
    return await asyncio.to_thread(storage.report, _svc(request), bool(refresh))


@router.get("/admin/api/storage/machines")
async def storage_machines(request: Request):
    """v0.181.411: every machine's disk, what takes the room, its pace, and the limits (disks.py)."""
    from .. import disks
    return await asyncio.to_thread(disks.report, _svc(request))


STORAGE_KEYS = ("alerts", "forecast_alert_days", "free_limit_default_gb", "free_limit_gb", "item_limits_gb",
                "clean_meridian_images", "meridian_images_days")


@router.post("/admin/api/config/storage")
async def set_storage(request: Request):
    """The alerts and limits of the Storage page. A limit of 0 for a thing takes it away; for a
    machine it means no alert."""
    from ..config import StorageConfig
    from ..errors import describe_exception
    svc = _svc(request)
    body = await request.json()
    if not isinstance(body, dict) or not body or any(k not in STORAGE_KEYS for k in body):
        return JSONResponse({"error": "only these can be set: " + ", ".join(STORAGE_KEYS)}, status_code=400)
    try:
        new = StorageConfig.model_validate({**svc.config_store.config.storage.model_dump(), **body})
    except ValueError as e:
        return JSONResponse({"error": describe_exception(e)}, status_code=400)
    new.item_limits_gb = {k: v for k, v in new.item_limits_gb.items() if v}

    def mutate(raw):
        raw["storage"] = new.model_dump()
    try:
        cfg = svc.config_store.save(mutate)
    except Exception as e:                                        # noqa: BLE001
        return JSONResponse({"error": describe_exception(e)}, status_code=400)
    return {"ok": True, "storage": cfg.storage.model_dump()}


@router.post("/admin/api/storage/shrink")
async def storage_shrink(request: Request):
    """{"key": "main" | "capture" | "prepared/<file>", "full": bool} or {"stop": true}.
    full = rewrite the file (VACUUM; switches it to incremental mode); otherwise give
    its free pages back in small steps."""
    from .. import storage
    try:
        body = await request.json()
    except Exception:                                             # noqa: BLE001
        body = {}
    if not isinstance(body, dict):
        body = {}
    if body.get("stop"):
        return {"ok": True, "shrink": storage.stop()}
    st = await asyncio.to_thread(storage.start, _svc(request), str(body.get("key") or ""),
                                 bool(body.get("full")), "on request")
    if st.get("refused"):
        return JSONResponse({"error": st["refused"], "shrink": st}, status_code=409)
    return {"ok": True, "shrink": st}


@router.post("/admin/api/config/data_retention")
async def set_data_retention(request: Request):
    svc = _svc(request)
    body = await request.json()
    updates = {k: v for k, v in body.items() if k in (
        "days", "prune_interval_minutes",
        # v0.181.282 storage settings (Logs -> Storage)
        "auto_shrink", "shrink_min_mb", "shrink_min_pct", "shrink_full_hour",
        "shrink_full_main", "warn_free_gb", "warn_used_pct",
        # v0.181.297: prune even with no verified archive copy (training_vault.py)
        "prune_without_archive")}
    if "prune_without_archive" in updates and not isinstance(updates["prune_without_archive"], bool):
        return JSONResponse({"error": "prune_without_archive must be true or false"}, status_code=400)
    if updates.get("prune_without_archive") is True:
        svc.db.log_event("warning", "admin", "data retention set to prune WITHOUT an archive copy "
                                             "(data_retention.prune_without_archive on)")

    def mutate(raw):
        raw.setdefault("data_retention", {}).update(updates)
    try:
        cfg = svc.config_store.save(mutate)
    except Exception as e:
        from ..errors import describe_exception
        return JSONResponse({"error": describe_exception(e)}, status_code=400)
    return {"ok": True, "data_retention": cfg.data_retention.model_dump()}


# ---- turn assist global settings (Routing -> Guardrails) ---------------------------

@router.get("/admin/api/config/turn_assist")
async def get_turn_assist(request: Request):
    """Global turn-assist settings, the built-in defaults/rules they override,
    and how often each pre-judge rule / detector has fired."""
    from .. import turn_assist as ta
    svc = _svc(request)
    cfg = svc.config_store.config.turn_assist
    hits = svc.db.query(
        "SELECT kind, detail, COUNT(*) AS n, MAX(ts) AS last FROM interventions "
        "WHERE kind IN ('prejudge_block', 'prejudge_fix') OR kind LIKE 'supervisor_%' "
        "GROUP BY kind, detail ORDER BY n DESC LIMIT 300")
    by_rule: dict = {}
    for h in hits:
        key = h["detail"] if h["kind"].startswith("prejudge") else h["kind"]
        d = by_rule.setdefault(key, {"n": 0, "last": ""})
        d["n"] += h["n"]
        d["last"] = max(d["last"], h["last"] or "")
    block, fix = ta.rule_tables({})
    return {"turn_assist": cfg.model_dump(), "builtin_defaults": ta.ASSIST_DEFAULTS,
            "builtin_block_rules": block, "builtin_fix_rules": fix,
            "builtin_error_patterns": ta.ERROR_PATTERNS, "hits": by_rule}


@router.post("/admin/api/config/turn_assist")
async def set_turn_assist(request: Request):
    """Replace any of: defaults (obj), block_rules, fix_rules, error_patterns
    (lists). Regexes are validated before saving. Applies live."""
    import re as _re
    svc = _svc(request)
    body = await request.json()
    updates = {k: v for k, v in body.items()
               if k in ("defaults", "block_rules", "fix_rules", "error_patterns")}
    for k in ("block_rules", "fix_rules"):
        for r in updates.get(k) or []:
            try:
                _re.compile(r.get("pattern") or "")
            except (_re.error, AttributeError) as e:
                return JSONResponse({"error": f"{k}: bad pattern {r!r}: {e}"}, status_code=400)
    for p in updates.get("error_patterns") or []:
        try:
            _re.compile(p)
        except _re.error as e:
            return JSONResponse({"error": f"error_patterns: bad pattern {p!r}: {e}"},
                                status_code=400)

    def mutate(raw):
        raw.setdefault("turn_assist", {}).update(updates)
    try:
        cfg = svc.config_store.save(mutate)
    except Exception as e:
        from ..errors import describe_exception
        return JSONResponse({"error": describe_exception(e)}, status_code=400)
    return {"ok": True, "turn_assist": cfg.turn_assist.model_dump()}


@router.get("/admin/api/subscription-budgets")
async def subscription_budgets(request: Request):
    """Calls used vs call_budget_5h / call_budget_daily per subscription backend."""
    from datetime import datetime, timedelta, timezone
    svc = _svc(request)
    out = []
    for b in svc.config_store.config.backend_pool.internal.backends:
        if not b.is_subscription:
            continue
        row = {"backend": b.name, "type": b.type, "enabled": b.enabled}
        for key, hours in (("5h", 5), ("daily", 24)):
            since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
            n = svc.db.query_one(
                "SELECT COUNT(*) AS n FROM claude_usage_log WHERE backend=? AND ts >= ?",
                (b.name, since))
            cap = getattr(b, f"call_budget_{key}")
            used = int(n["n"]) if n else 0
            row[key] = {"used": used, "budget": cap,
                        "remaining": (max(0, cap - used) if cap else None)}
        out.append(row)
    return {"backends": out}


@router.post("/admin/api/personas/validate")
async def validate_persona(request: Request):
    """Real round trips through Foundry's own route (text, streaming, a tool
    call with a boolean argument, image input, length cut-off; one image job
    for image personas). Works on disabled personas. Stores the result."""
    from .. import persona_validate
    body = await request.json()
    try:
        return await persona_validate.validate(_svc(request), request.app,
                                               body.get("virtual_name") or "")
    except KeyError:
        return JSONResponse({"error": "no such persona"}, status_code=404)


@router.get("/admin/api/personas/meta")
async def personas_meta(request: Request):
    """Per persona: what clients are told (effective context, max output,
    capabilities, served model, backend, validation status)."""
    from ..facade.ollama_api import persona_meta
    svc = _svc(request)
    return {"personas": {p["virtual_name"]: persona_meta(svc, p) for p in svc.personas.list()}}


@router.get("/admin/api/personas/kilo-config")
async def kilo_provider_config(request: Request):
    """A Kilo / OpenCode custom-provider block for Foundry's chat personas,
    with each persona's effective context/output limits and modalities (Kilo
    sizes compaction from these, not from /v1/models). Disabled personas are
    included, marked, so the block doesn't change when you enable one."""
    svc = _svc(request)
    cfg = svc.config_store.config
    base = request.query_params.get("base_url") or (
        f"http://{cfg.server.host if cfg.server.host not in ('0.0.0.0', '::', '') else 'FOUNDRY_HOST'}"
        f":{cfg.server.port}")
    block, explain = kilo_block(svc, base, request.query_params.get("prefix", "Foundry-Kilo"))
    fmt = (request.query_params.get("format") or "kilo").lower()
    if fmt not in AGENT_CONFIG_FORMATS:
        return JSONResponse({"error": f"format must be one of {', '.join(AGENT_CONFIG_FORMATS)}"},
                            status_code=400)
    block = agent_config_block(block, fmt)
    if request.query_params.get("explain") in ("1", "true"):
        # Kilo's config schema rejects unknown keys, so the explanation is a
        # separate envelope, never part of the block itself.
        return {"config": block, "limits": explain,
                "policy": "Strict personas: context = the smallest of the persona's declared "
                          "context_window and the known window of every model in its ordered "
                          "chain (a fallback pin can serve any request); output = the persona's "
                          "max_output_tokens capped by that. Models with no known window don't "
                          "lower it. An already-saved kilo.jsonc is not updated by changing a "
                          "persona: regenerate and merge it."}
    return block


AGENT_CONFIG_FORMATS = ("kilo", "opencode", "opencode1", "opencode2")


def agent_config_block(block: dict, fmt: str = "kilo") -> dict:
    """The provider block for an agent CLI. kilo: kilo_block() as it is (unchanged). opencode
    (2.x) / opencode1 (1.x): the same provider and models with OpenCode's key variable, plus
    the keys every Foundry opencode.jsonc carries (no session sharing, no auto-update); 2.x
    takes subagent_depth under experimental. Nothing Kilo-only is in it (OpenCode rejects
    unknown top-level keys)."""
    if fmt == "kilo":
        return block
    import copy
    if fmt == "opencode2":
        # v0.181.279: OpenCode 2.x's own provider shape (providers.<id>.package / settings),
        # for 2.4.x; "opencode" stays the 1.x shape that 2.3.2 migrates (the coordinator's)
        src = block["provider"]["foundry"]
        return {"$schema": "https://opencode.ai/config.json", "share": "disabled",
                "autoupdate": False, "update": "disable",
                "providers": {"foundry": {
                    "package": "@opencode/ai/providers/openai-compatible",
                    "name": src.get("name") or "Foundry Router",
                    "settings": {"baseURL": src["options"]["baseURL"],
                                 "apiKey": "{env:FOUNDRY_KEY_OPENCODE}", "encoding": "none"},
                    "compatibility": {"reasoningField": "reasoning_content"},
                    "models": copy.deepcopy(src.get("models") or {})}},
                "enabled_providers": list(block.get("enabled_providers") or ["foundry"]),
                "experimental": {"subagent_depth": block.get("subagent_depth", 1)}}
    out = copy.deepcopy(block)
    opts = out["provider"]["foundry"]["options"]
    opts["apiKey"] = "{env:FOUNDRY_KEY_OPENCODE}"
    depth = out.pop("subagent_depth", 1)
    out = {"$schema": "https://opencode.ai/config.json", "share": "disabled",
           "autoupdate": False, **out}
    if fmt == "opencode":
        out["update"] = "disable"
        out["experimental"] = {"subagent_depth": depth}
    else:
        out["subagent_depth"] = depth
    return out


def kilo_block(svc, base: str, prefix: str = "Foundry-Kilo") -> tuple[dict, dict]:
    """(the Kilo provider block, the per-persona limits explanation); also what a new
    workstation's enrollment hands its installer (machines.py)."""
    from ..facade.ollama_api import persona_meta
    from ..kilo_roles import display_name
    models = {}
    explain = {}
    for p in svc.personas.list():
        if (p.get("kind") or "chat") == "media" or not p["virtual_name"].startswith(prefix):
            continue
        m = persona_meta(svc, p)
        entry = {"name": display_name(p["virtual_name"])
                 + ("" if p.get("enabled") else " (disabled in Foundry)"),
                 "tool_call": "tools" in m["capabilities"],
                 "attachment": "vision" in m["capabilities"],
                 "reasoning": bool(p.get("reasoning_effort")),
                 "modalities": {"input": m["input_modalities"], "output": ["text"]}}
        limit = {k: v for k, v in (("context", m["context_length"]),
                                   ("output", m["max_output_tokens"])) if v}
        if limit:
            entry["limit"] = limit
        models[p["virtual_name"]] = entry
        src = m.get("limit_sources") or {}
        explain[p["virtual_name"]] = {
            "context": m["context_length"], "output": m["max_output_tokens"],
            "context_source": src.get("context") or ("persona declaration / largest routable "
                                                     "window (flexible routing)"),
            "declared_context": src.get("declared", p.get("context_window")),
            "model_windows": src.get("model_windows") or {},
            "unknown_windows": src.get("unknown_windows") or [],
            "unreachable_pins": src.get("unreachable_pins") or [],
            "enabled": bool(p.get("enabled")), "validation": m.get("validation") or "not validated"}
    block = {
        "provider": {"foundry": {
            "npm": "@ai-sdk/openai-compatible", "name": "Foundry Router",
            "options": {"baseURL": base.rstrip("/") + "/v1", "apiKey": "{env:FOUNDRY_KEY_KILO}"},
            "models": models}},
        # Only Foundry: Kilo's `task` tool otherwise falls back to the Kilo
        # Gateway (paid credits) when a model isn't found under the current
        # provider. And helpers may not start helpers of their own.
        "enabled_providers": ["foundry"],
        "subagent_depth": 1}
    return block, explain


@router.get("/admin/api/profiles")
async def list_persona_profiles(request: Request):
    """Default persona sets and what applying each would do right now."""
    from .. import profiles
    svc = _svc(request)
    return {"profiles": profiles.list_profiles(svc),
            # v0.181.295: the profiles applied at every start (persona_profiles)
            "at_start": list(dict.fromkeys(
                profiles.canonical(i) for i in svc.config_store.config.persona_profiles or []))}


@router.post("/admin/api/profiles/{profile_id}/apply")
async def apply_persona_profile(request: Request, profile_id: str):
    from .. import profiles
    try:
        return profiles.apply(_svc(request), profile_id)
    except KeyError:
        return JSONResponse({"error": f"unknown profile {profile_id!r}"}, status_code=404)


@router.post("/admin/api/personas/clone")
async def clone_persona(request: Request):
    svc = _svc(request)
    body = await request.json()
    source, new_name = body.get("source") or "", body.get("new_name") or ""
    if not source or not new_name:
        return JSONResponse({"error": "source and new_name required"}, status_code=400)
    cloned = svc.personas.clone(source, new_name)
    if cloned is None:
        return JSONResponse({"error": "source missing or new_name already exists"},
                            status_code=409)
    return {"ok": True, "persona": cloned}


@router.post("/admin/api/personas/delete")
async def delete_persona(request: Request):
    svc = _svc(request)
    body = await request.json()
    name = body.get("virtual_name") or ""
    svc.personas.delete(name)
    if name:
        from .. import persona_setup
        persona_setup.forget(svc.db, name)        # a starter persona stays deleted
    return {"ok": True}


@router.get("/admin/api/personas/setup")
async def persona_setup_plan(request: Request, days: int = 30):
    """The one-chat-persona setup: what it would change and each persona's
    traffic over `days` (persona_setup.py). Read-only."""
    import asyncio

    from .. import persona_setup
    return await asyncio.to_thread(persona_setup.plan, _svc(request), max(1, min(365, days)))


@router.post("/admin/api/personas/setup")
async def persona_setup_apply(request: Request):
    """{"retire": [names]} (default: all six) -> Foundry-Chat in main-model mode,
    Foundry-Local and Foundry-Max created, the named personas switched off and
    answered by Foundry-Chat. {"restore": name} undoes one. {"remove": true}
    deletes the retired personas that are still switched off."""
    from .. import persona_setup
    svc = _svc(request)
    body = await request.json()
    if body.get("restore"):
        ok = persona_setup.restore(svc, str(body["restore"]))
        return {"ok": ok} if ok else JSONResponse({"error": "not a retired persona"}, status_code=404)
    if body.get("remove"):
        return {"ok": True, "removed": persona_setup.remove_retired(svc)}
    retire = body.get("retire")
    if retire is not None and not isinstance(retire, list):
        return JSONResponse({"error": "retire must be a list of persona names"}, status_code=400)
    return persona_setup.apply(svc, retire)


# --------------------------------------------------------------------------- #
# Tool registry (§4.9 item 5)                                                 #
# --------------------------------------------------------------------------- #

@router.get("/admin/api/tools")
async def list_tools(request: Request):
    svc = _svc(request)
    return {"tools": svc.tool_registry.status(),
            "last_sync": svc.tool_registry.last_sync,
            "periodic_seconds": svc.config_store.config.tool_sync.periodic_seconds}


@router.post("/admin/api/tools/toggle")
async def toggle_tool(request: Request):
    svc = _svc(request)
    body = await request.json()
    name = body.get("name")
    if not name:
        return JSONResponse({"error": "name required"}, status_code=400)
    svc.tool_registry.set_disabled(name, bool(body.get("disabled", True)))
    return {"ok": True}


@router.post("/admin/api/tools/sync")
async def force_sync(request: Request):
    svc = _svc(request)
    result = await svc.tool_registry.sync(svc.pool)
    return {"ok": True, **result}


# --------------------------------------------------------------------------- #
# MCP connections (§4.9 item 8) — a connection list, not a tool list          #
# --------------------------------------------------------------------------- #

@router.get("/admin/api/mcp_servers")
async def list_mcp(request: Request):
    svc = _svc(request)
    cfg = svc.config_store.config
    # Tools discovered per server on the last Tool Sync — a passive "is it
    # working" signal (0 = unreachable or exposes nothing).
    counts: dict = {}
    for t in svc.tool_registry.status():
        if t.get("kind") == "mcp" and t.get("server"):
            counts[t["server"]] = counts.get(t["server"], 0) + 1
    usage = svc.mcp.usage()
    return {"servers": [{**s.model_dump(), "headers": _mask_headers(s.headers),
                         **svc.mcp.secret_meta(s.name),
                         "tool_count": counts.get(s.name, 0),
                         "usage": usage.get(s.name)}
                        for s in cfg.mcp_servers]}


@router.post("/admin/api/mcp_servers/test")
async def test_mcp(request: Request):
    """Live connectivity probe of one server — opens a real session (using the
    stored auth token) and lists its tools, so the operator can confirm a new
    connection works without waiting for a request to route through it."""
    import asyncio

    from ..errors import describe_exception
    svc = _svc(request)
    name = ((await request.json()).get("name") or "").strip()
    if not name:
        return JSONResponse({"error": "name required"}, status_code=400)
    try:
        tools = await asyncio.wait_for(svc.mcp.list_tools(name), timeout=20)
    except asyncio.TimeoutError:
        return {"ok": False, "tool_count": 0, "tools": [],
                "error": "timed out after 20s — server unreachable?"}
    except Exception as e:
        return {"ok": False, "tool_count": 0, "tools": [],
                "error": describe_exception(e)}
    # v0.181.249: a working server's tools are taken in now (new tools, a new library
    # in a schema), not at the next periodic sync; the next new chat gets them
    def mine() -> set:
        return {t.name for t in svc.tool_registry.tools.values() if t.server == name}
    before = mine()
    try:
        synced = await svc.tool_registry.sync(svc.pool)
    except Exception as e:                                        # noqa: BLE001
        synced = {"error": describe_exception(e)}
    after = mine()
    sync = {"added": sorted(after - before), "removed": sorted(before - after),
            "changed": [n for n in synced.get("changed", []) if n in after]}
    return {"ok": True, "tool_count": len(tools),
            "tools": [t["name"] for t in tools][:50], "error": "", "sync": sync,
            "sync_error": synced.get("error", "")}


@router.post("/admin/api/mcp_servers/token")
async def set_mcp_token(request: Request):
    """Store a server's auth token in the DB (not config.yaml). Sent as
    'Authorization: Bearer <token>' by default, or as the raw value of a named
    header (x-api-key, etc.). An empty token clears it. Applies immediately —
    the next tool call to that server uses it (sessions are opened per call)."""
    svc = _svc(request)
    b = await request.json()
    server = (b.get("server") or "").strip()
    if not server:
        return JSONResponse({"error": "server required"}, status_code=400)
    svc.mcp.set_secret(server, (b.get("token") or "").strip(),
                       (b.get("header") or "Authorization").strip())
    return {"ok": True, "server": server, **svc.mcp.secret_meta(server)}


@router.post("/admin/api/mcp_servers")
async def upsert_mcp(request: Request):
    """{name, url, transport?, enabled?, headers?: {name: value}, timeout_seconds?, ...}: add
    or edit an MCP server and sync its tools. Its token: POST /admin/api/mcp_servers/token."""
    svc = _svc(request)
    body = await request.json()
    if not body.get("name") or not body.get("url"):
        return JSONResponse({"error": "name and url required"}, status_code=400)
    # Preserve the on/off state across edits: the add/edit form doesn't carry it
    # (that's the toggle's job), so an unspecified `enabled` keeps the current
    # value rather than silently re-enabling a disabled server.
    existing = next((s for s in svc.config_store.config.mcp_servers
                     if s.name == body["name"]), None)
    enabled = body.get("enabled")
    if enabled is None:
        enabled = existing.enabled if existing else True
    entry = {"name": body["name"], "url": body["url"],
             "transport": body.get("transport", "streamable-http"),
             "enabled": bool(enabled),
             "timeout_seconds": int(body.get("timeout_seconds") or 300),
             # Pacing / 429 handling — persist so a UI edit doesn't silently
             # drop a throttle set in config.yaml (SearXNG needs a gap here).
             "pace_seconds": float(body.get("pace_seconds") or 0.0),
             "rate_limit_retries": int(body.get("rate_limit_retries") or 3),
             "rate_limit_backoff_seconds": float(
                 body.get("rate_limit_backoff_seconds") or 30.0),
             # Code-execution flag + force-merged call defaults (code-sandbox
             # spec). Both operator-controlled; default to off/empty so a
             # normal server is unchanged.
             "executes_code": bool(body.get("executes_code")),
             "call_defaults": body.get("call_defaults")
                              if isinstance(body.get("call_defaults"), dict) else {},
             # Long-running generation (tool_media.py): chat calls become tool
             # jobs. Kept when an older UI posts without the field.
             "long_running": bool(body["long_running"]) if "long_running" in body
                             else bool(getattr(existing, "long_running", False)),
             # v0.181.249: the server's MCP instructions go into the system prompt
             "pass_instructions": bool(body["pass_instructions"])
                                  if "pass_instructions" in body
                                  else bool(getattr(existing, "pass_instructions", False))}
    if "persistent_session" in body:
        entry["persistent_session"] = bool(body["persistent_session"])
    if "headers" in body and body["headers"] is not None:
        hdrs = body["headers"]
        if not isinstance(hdrs, dict) or not all(
                isinstance(k, str) and k.strip() and isinstance(v, str) for k, v in hdrs.items()):
            return JSONResponse({"error": "headers must be {\"Header-Name\": \"value\"} "
                                          "with text values"}, status_code=400)
        entry["headers"] = {k.strip(): v for k, v in hdrs.items()}

    def mutate(raw):
        servers = raw.setdefault("mcp_servers", []) or []
        # v0.181.294: start from the stored entry, so keys the form does not send
        # (config.yaml `headers`, persistent_session, anything newer) survive an
        # edit; they used to be dropped and the server answered 401 after a save.
        old = next((s for s in servers if isinstance(s, dict)
                    and s.get("name") == entry["name"]), None) or {}
        if "headers" in entry:
            # v0.181.295: the form shows header values masked; a masked value keeps
            # the stored one as written in config.yaml (a ${VAR} stays a reference).
            # A blank value keeps it too: a ${VAR} whose variable is unset shows as
            # "" and must not be saved back as "". Remove the header to drop it.
            stored = old.get("headers") if isinstance(old.get("headers"), dict) else {}
            keep = lambda v: _is_masked(v) or not v.strip()   # noqa: E731
            entry["headers"] = {k: (stored[k] if keep(v) else v)
                                for k, v in entry["headers"].items()
                                if not keep(v) or k in stored}
        merged = {**old, **entry}
        servers[:] = [s for s in servers if s.get("name") != entry["name"]] + [merged]
        raw["mcp_servers"] = servers
    cfg = svc.config_store.save(mutate)
    svc.mcp.set_servers(cfg.mcp_servers)
    result = await svc.tool_registry.sync(svc.pool)  # discover its tools now
    return {"ok": True, "tool_sync": result}


@router.post("/admin/api/mcp_servers/toggle")
async def toggle_mcp(request: Request):
    """Flip a server's on/off switch and re-sync. Disabling drops its tools from
    the registry immediately (workers, brain, and the Foundry-MCP aggregator
    stop seeing them); enabling rediscovers them. The connection is untouched."""
    svc = _svc(request)
    body = await request.json()
    name = (body.get("name") or "").strip()
    if not name:
        return JSONResponse({"error": "name required"}, status_code=400)
    enabled = bool(body.get("enabled"))

    def mutate(raw):
        for s in raw.get("mcp_servers") or []:
            if s.get("name") == name:
                s["enabled"] = enabled

    cfg = svc.config_store.save(mutate)
    svc.mcp.set_servers(cfg.mcp_servers)
    result = await svc.tool_registry.sync(svc.pool)   # add/drop its tools now
    return {"ok": True, "name": name, "enabled": enabled, "tool_sync": result}


@router.post("/admin/api/mcp_servers/delete")
async def delete_mcp(request: Request):
    svc = _svc(request)
    body = await request.json()
    name = body.get("name") or ""

    def mutate(raw):
        raw["mcp_servers"] = [s for s in (raw.get("mcp_servers") or [])
                              if s.get("name") != name]
    cfg = svc.config_store.save(mutate)
    svc.mcp.set_servers(cfg.mcp_servers)
    svc.mcp.delete_secret(name)   # drop its DB token too — no orphan
    await svc.tool_registry.sync(svc.pool)
    return {"ok": True}


# --------------------------------------------------------------------------- #
# External agents (Hermes Agent) — as tools and as persona backends           #
# --------------------------------------------------------------------------- #

def _agent_public(svc, a) -> dict:
    d = a.model_dump()
    d["api_key"] = bool(a.api_key)          # never echo secrets back
    d["caller_token"] = bool(a.caller_token)
    d["health"] = svc.agents.health(a.name)
    d["server"] = "agent-" + a.name
    d["personas"] = [p["virtual_name"] for p in svc.personas.list()
                     if (p.get("agent_backend") or "") == a.name]
    return d


@router.get("/admin/api/agents")
async def list_agents(request: Request):
    svc = _svc(request)
    return {"agents": [_agent_public(svc, a) for a in svc.config_store.config.agents],
            "active": svc.agents.active()}


@router.post("/admin/api/agents")
async def upsert_agent(request: Request):
    """Add / edit an agent. Empty api_key / caller_token keep the stored value;
    send "-" to clear one."""
    import re
    svc = _svc(request)
    b = await request.json()
    name = (b.get("name") or "").strip()
    if not name or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,40}", name):
        return JSONResponse({"error": "name required (letters, digits, - _ .)"},
                            status_code=400)
    existing = next((a for a in svc.config_store.config.agents if a.name == name), None)
    # v0.181.294: a blank field keeps the RAW stored value, so a ${VAR} reference
    # survives; the parsed config holds the expanded secret, which used to be
    # written into config.yaml in its place.
    raw_existing = next((a for a in (svc.config_store.raw.get("agents") or [])
                         if isinstance(a, dict) and a.get("name") == name), {})

    def secret(key):
        v = (b.get(key) or "").strip()
        if v == "-":
            return None
        return v or raw_existing.get(key) or None
    entry = {"name": name, "kind": "hermes",
             "url": (b.get("url") or "http://localhost:8642").strip(),
             "api_key": secret("api_key"), "caller_token": secret("caller_token"),
             "enabled": bool(b.get("enabled", existing.enabled if existing else True)),
             "model": (b.get("model") or "").strip(),
             "timeout_seconds": max(30, int(b.get("timeout_seconds") or 1800)),
             "tool_wait_seconds": max(5, int(b.get("tool_wait_seconds") or 600)),
             "expose_as_tool": bool(b.get("expose_as_tool", True)),
             "session_continuity": bool(b.get("session_continuity", True))}

    def mutate(raw):
        lst = raw.setdefault("agents", []) or []
        lst[:] = [x for x in lst if x.get("name") != name] + [entry]
        raw["agents"] = lst
    cfg = svc.config_store.save(mutate)
    svc.agents.set_agents(cfg.agents)
    health = await svc.agents.probe(name)
    result = await svc.tool_registry.sync(svc.pool)       # add/drop its tools now
    return {"ok": True, "health": health, "tool_sync": result}


@router.post("/admin/api/agents/delete")
async def delete_agent(request: Request):
    svc = _svc(request)
    name = ((await request.json()).get("name") or "").strip()

    def mutate(raw):
        raw["agents"] = [x for x in (raw.get("agents") or []) if x.get("name") != name]
    cfg = svc.config_store.save(mutate)
    svc.agents.set_agents(cfg.agents)
    await svc.tool_registry.sync(svc.pool)
    return {"ok": True}


@router.post("/admin/api/agents/probe")
async def probe_agent(request: Request):
    svc = _svc(request)
    name = ((await request.json()).get("name") or "").strip()
    if name:
        return {"agents": [await svc.agents.probe(name)]}
    return {"agents": await svc.agents.probe_all()}


@router.get("/admin/api/agent-runs")
async def agent_runs(request: Request, hours: float = 24, limit: int = 50):
    svc = _svc(request)
    return await asyncio.to_thread(
        lambda: {**svc.agents.summary(hours), "recent": svc.agents.recent(limit)})


@router.post("/admin/api/agent-runs/clear")
async def clear_agent_runs(request: Request):
    svc = _svc(request)
    return {"ok": True, "deleted": await asyncio.to_thread(svc.agents.clear)}


# --------------------------------------------------------------------------- #
# Docker MCP Gateway admin (gateway-server admin spec) — operator-only,       #
# backend-initiated MCP calls; NEVER routed through a persona/model tool-loop #
# --------------------------------------------------------------------------- #

def _gateway_or_400(svc, body: dict):
    """Resolve the target gateway connection (explicit, or the sole detected
    one). Returns (name, None) or (None, error-response)."""
    gws = svc.tool_registry.gateway_servers()
    gw = body.get("gateway") or (gws[0] if len(gws) == 1 else None)
    if not gw:
        return None, JSONResponse(
            {"error": "no MCP gateway connection detected — a connection must "
                      "expose the Docker MCP Gateway management tools "
                      "(mcp-find/mcp-add)" if not gws else
                      "multiple gateways detected; specify 'gateway'"},
            status_code=404 if not gws else 400)
    return gw, None


@router.get("/admin/api/gateway/servers")
async def gateway_servers(request: Request):
    """Detected gateway connection(s) + a Tool-Sync-derived view of what's
    currently attached to each. No gateway call — pure local registry read."""
    from ..gateway_admin import attached_view, inspect_settings
    svc = _svc(request)
    return {"gateways": svc.tool_registry.gateway_servers(),
            "attached": attached_view(svc),
            "inspect": inspect_settings(svc.db)}


@router.post("/admin/api/gateway/inspect_config")
async def gateway_inspect_config(request: Request):
    """Set the inspect companion service URL (+ optional bearer token — blank
    keeps the existing token). Empty url clears it."""
    from ..gateway_admin import inspect_settings, set_inspect_settings
    svc = _svc(request)
    body = await request.json()
    set_inspect_settings(svc.db, str(body.get("url") or ""),
                         token=body.get("token") if "token" in body else None)
    return {"ok": True, **inspect_settings(svc.db)}


@router.post("/admin/api/gateway/config_set")
async def gateway_config_set(request: Request):
    """Set non-secret config for a catalog server via the gateway's
    mcp-config-set tool (operator-only admin call). Values come from the
    config-schema form the UI generated. Returns the raw gateway response."""
    import asyncio

    from ..errors import describe_exception
    from ..gateway_admin import config_set
    svc = _svc(request)
    body = await request.json()
    server = str(body.get("server") or "").strip()
    values = body.get("values")
    if not server or not isinstance(values, dict) or not values:
        return JSONResponse({"error": "server and non-empty values required"},
                            status_code=400)
    gw, err = _gateway_or_400(svc, body)
    if err:
        return err
    try:
        return await asyncio.wait_for(config_set(svc, gw, server, values), timeout=60)
    except asyncio.TimeoutError:
        return JSONResponse({"error": "mcp-config-set timed out"}, status_code=504)
    except Exception as e:
        return JSONResponse({"error": describe_exception(e)}, status_code=502)


@router.post("/admin/api/gateway/inspect")
async def gateway_inspect(request: Request):
    """Fetch richer per-server detail via the inspect companion service (host
    CLI `docker mcp catalog server inspect`, exposed by contrib/
    gateway-admin-service). 400 when the service isn't configured."""
    import asyncio

    from ..errors import describe_exception
    from ..gateway_admin import inspect_server
    svc = _svc(request)
    body = await request.json()
    server = str(body.get("server") or "").strip()
    if not server:
        return JSONResponse({"error": "server required"}, status_code=400)
    try:
        out = await asyncio.wait_for(
            inspect_server(svc, server, body.get("catalog") or None), timeout=40)
    except asyncio.TimeoutError:
        return JSONResponse({"error": "inspect timed out"}, status_code=504)
    except Exception as e:
        return JSONResponse({"error": describe_exception(e)}, status_code=502)
    if not out.get("configured"):
        return JSONResponse(
            {"error": "inspect companion service not configured — set its URL in "
                      "MCP > Gateway Servers (see docs/GATEWAY_SERVERS.md)"},
            status_code=400)
    return out


@router.post("/admin/api/gateway/find")
async def gateway_find(request: Request):
    """Search the Docker MCP Catalog via the gateway's mcp-find tool."""
    import asyncio

    from ..errors import describe_exception
    from ..gateway_admin import find_servers
    svc = _svc(request)
    body = await request.json()
    gw, err = _gateway_or_400(svc, body)
    if err:
        return err
    try:
        return await asyncio.wait_for(
            find_servers(svc, gw, str(body.get("query") or "")), timeout=45)
    except asyncio.TimeoutError:
        return JSONResponse({"error": "mcp-find timed out after 45s"}, status_code=504)
    except Exception as e:
        return JSONResponse({"error": describe_exception(e)}, status_code=502)


@router.post("/admin/api/gateway/add")
async def gateway_add(request: Request):
    """Attach a secret-free catalog server (mcp-add), then re-sync so the caller
    can confirm the new tools appeared."""
    import asyncio

    from ..errors import describe_exception
    from ..gateway_admin import add_server
    svc = _svc(request)
    body = await request.json()
    ref = str(body.get("ref") or "").strip()
    if not ref:
        return JSONResponse({"error": "ref required"}, status_code=400)
    gw, err = _gateway_or_400(svc, body)
    if err:
        return err
    try:
        return await asyncio.wait_for(add_server(svc, gw, ref), timeout=120)
    except asyncio.TimeoutError:
        return JSONResponse({"error": "mcp-add timed out after 120s"}, status_code=504)
    except Exception as e:
        return JSONResponse({"error": describe_exception(e)}, status_code=502)


@router.post("/admin/api/gateway/remove")
async def gateway_remove(request: Request):
    """Detach a catalog server (mcp-remove), then re-sync. Disruptive — any
    persona granted tools from that server loses them; the UI confirms first."""
    import asyncio

    from ..errors import describe_exception
    from ..gateway_admin import remove_server
    svc = _svc(request)
    body = await request.json()
    ref = str(body.get("ref") or "").strip()
    if not ref:
        return JSONResponse({"error": "ref required"}, status_code=400)
    gw, err = _gateway_or_400(svc, body)
    if err:
        return err
    try:
        return await asyncio.wait_for(remove_server(svc, gw, ref), timeout=120)
    except asyncio.TimeoutError:
        return JSONResponse({"error": "mcp-remove timed out after 120s"}, status_code=504)
    except Exception as e:
        return JSONResponse({"error": describe_exception(e)}, status_code=502)


# --------------------------------------------------------------------------- #
# Logs (§4.9 items 6 & 7)                                                     #
# --------------------------------------------------------------------------- #

async def _owned_rows(svc, table: str, who: str, limit: int, *, where: str = "",
                      **has) -> tuple:
    """(the newest rows of a log table, the users the page can filter by). v0.181.371 (plan
    10.4, D14): with two users or more each row says whose it is (`row_owner`), and `who`
    leaves only that user's rows, read from the table and not only hidden on the page. A key that
    is limited to projects gets their rows, and no users to filter by."""
    from .. import owners as O
    from ..client_auth import held_to
    only = held_to()

    def read():
        names = [] if only else O.filter_names(svc)
        w = [where] if where else []
        cols, pre, args = "*", [], []
        if only:
            w.append(f"project_id IN ({','.join('?' * len(only))})")
            args = list(only)
        if names:
            sql, a = O.row_sql(svc, **has)
            cols, pre = f"*, ({sql}) AS row_owner", list(a)
            if who:
                w.append(f"({sql}) = ?")
                args = [*a, who]
        elif who:
            w.append("0")                       # a filter with nobody to filter by
        clause = f" WHERE {' AND '.join(w)}" if w else ""
        return svc.db.query(f"SELECT {cols} FROM {table}{clause} ORDER BY id DESC LIMIT ?",
                            (*pre, *args, limit)), names
    return await asyncio.to_thread(read)


@router.get("/admin/api/usage")
async def usage_log(request: Request, limit: int = 100, owner: str = ""):
    svc = _svc(request)
    rows, names = await _owned_rows(svc, "request_log", owner, max(1, min(limit, 1000)),
                                    project=True, client=True)
    for r in rows:
        for k in ("models_used", "guardrail_events", "tool_calls"):
            try:
                r[k] = json.loads(r[k]) if r[k] else []
            except (json.JSONDecodeError, TypeError):
                pass
    # Latest feedback rating per listed request, so the GUI thumbs reflect
    # what's already recorded (a re-click updates rather than surprises).
    if rows:
        ids = [r["id"] for r in rows]
        marks = {f["request_log_id"]: f["rating"] for f in svc.db.query(
            f"SELECT request_log_id, rating FROM response_feedback "
            f"WHERE request_log_id IN ({','.join('?' * len(ids))}) "
            f"ORDER BY id", ids)}
        for r in rows:
            r["feedback"] = marks.get(r["id"])
    return {"requests": rows, "owners": names}


@router.post("/admin/api/feedback")
async def gui_feedback(request: Request):
    """Thumbs up/down from the router's own Usage tab — works regardless of
    which client served the conversation (quality-tracking spec Phase 1)."""
    from ..insights import normalize_rating, record_feedback
    svc = _svc(request)
    body = await request.json()
    rating = normalize_rating(body.get("rating"))
    if rating is None:
        return JSONResponse({"error": "rating must be up/down/+1/-1"},
                            status_code=400)
    out = record_feedback(svc.db, rating,
                          request_log_id=body.get("request_log_id"),
                          comment=str(body.get("comment") or ""), source="gui")
    from ..recall import after_rating
    await after_rating(svc, rating, out["request_log_id"])
    return {"ok": True, **out}


# --------------------------------------------------------------------------- #
# Eval harness (quality spec Phase 4)                                         #
# --------------------------------------------------------------------------- #

@router.get("/admin/api/bench")
async def bench_view(request: Request):
    """The benchmark: the suites that exist, the run in progress, and recent runs."""
    from .. import bench
    svc = _svc(request)
    cfg = svc.config_store.config.bench
    return {**await asyncio.to_thread(bench.status, svc),
            "runs": await asyncio.to_thread(bench.runs, svc.db, 30),
            # the judge of the suites with no answer key, and the composite
            # weights the usefulness card sets (v0.181.283)
            "judge": {"model": getattr(cfg, "judge_model", ""),
                      "refusals": bool(getattr(cfg, "judge_refusals", False)),
                      "permissive": getattr(cfg, "permissive_judge_model", ""),
                      "fallback": bool(getattr(cfg, "judge_fallback", True)),
                      "weights": dict(getattr(cfg, "suite_weights", {}) or {})}}


@router.post("/admin/api/bench/suite")
async def bench_suite(request: Request):
    """Cut a suite out of the work this router already did: {name, limit, tiers, tags}."""
    from .. import bench
    from ..errors import describe_exception
    svc = _svc(request)
    body = await request.json()
    name = "".join(c for c in str(body.get("name") or "").strip() if c.isalnum() or c in "-_")
    if not name:
        return JSONResponse({"error": "a suite needs a name (letters, digits, - or _)"},
                            status_code=400)
    try:
        out = await asyncio.to_thread(
            bench.build, svc, name, int(body.get("limit") or 60),
            tuple(body.get("tiers") or ("verified",)), tuple(body.get("tags") or ()),
            lambda s: None)
    except Exception as e:                                        # noqa: BLE001
        return JSONResponse({"error": describe_exception(e)}, status_code=400)
    return {"ok": True, "suite": out}


@router.post("/admin/api/bench/run")
async def bench_run(request: Request):
    """Run a suite against one model: {suite, model, label, limit} — or {stop: true}."""
    from .. import bench
    svc = _svc(request)
    body = await request.json()
    if body.get("stop"):
        # {stop, slot}: that backend's run; no slot stops every run
        return {"ok": True, "run": bench.stop(body.get("slot"))}
    if body.get("retry_failed"):
        # v0.181.290: send again only the cases whose call failed
        out = await asyncio.to_thread(bench.retry_failed, svc,
                                      int(body.get("retry_failed") or 0))
        if out.get("state") == "refused":
            return JSONResponse({"error": out.get("error")}, status_code=409)
        return {"ok": True, "run": out}
    if body.get("resume"):
        # v0.181.250: an interrupted or stopped run carries on where it stopped
        out = await asyncio.to_thread(bench.resume, svc, int(body.get("resume") or 0))
        if out.get("state") == "refused":
            return JSONResponse({"error": out.get("error")}, status_code=409)
        return {"ok": True, "run": out}
    suite, model = str(body.get("suite") or ""), str(body.get("model") or "")
    if not suite or not model:
        return JSONResponse({"error": "pick a suite and a model"}, status_code=400)
    out = await asyncio.to_thread(
        bench.start, svc, suite, model, str(body.get("label") or ""),
        int(body.get("limit") or 0), bool(body.get("recall")),
        bool(body.get("lessons")))
    if out.get("busy"):
        # v0.181.287: that backend is running something; others may be free
        return JSONResponse({"error": out.get("error"), "run": out}, status_code=409)
    return {"ok": True, "run": out}


@router.post("/admin/api/eval/pairwise")
async def eval_pairwise(request: Request):
    """Eval tier 2: compare two personas over one campaign's stored answers.

    {campaign_id, judge_model, left, right}. Every pair is judged in BOTH
    orders and counts only when the two agree, so a judge reading position
    rather than substance shows up as a flip rate instead of a clean result."""
    from .. import judgeproto
    from ..errors import describe_exception
    svc = _svc(request)
    b = await request.json()
    try:
        out = await judgeproto.pairwise_campaign(
            svc, int(b.get("campaign_id") or 0),
            str(b.get("judge_model") or ""),
            str(b.get("left") or ""), str(b.get("right") or ""))
    except Exception as e:                                        # noqa: BLE001
        return JSONResponse({"error": describe_exception(e)}, status_code=400)
    return {"ok": True, **out}


@router.get("/admin/api/eval/pairs")
async def eval_pairs(request: Request, campaign_id: int = 0, limit: int = 200):
    """Comparisons already made (newest first)."""
    from .. import judgeproto
    return {"pairs": judgeproto.pair_history(_svc(request).db, campaign_id, limit)}


@router.get("/admin/api/bench/profiles")
async def bench_profiles(request: Request, limit: int = 40):
    """Every profile, newest first, plus what is running."""
    from .. import benchprofile
    svc = _svc(request)
    from .. import bench
    from ..benchladder import _backend_of
    cfg = svc.config_store.config.bench
    backends = []
    for name, st in (getattr(getattr(svc, "pool", None), "backends", None) or {}).items():
        models = list(getattr(st, "models", None) or []) or list(
            getattr(getattr(st, "config", None), "models", None) or [])
        paid = _backend_of(svc, models[0])[1] if models else False
        backends.append({"name": name, "paid": bool(paid), "models": len(models)})
    return {"profiles": benchprofile.profiles(svc.db, limit),
            "run": benchprofile.state(),
            # v0.181.287: every backend's run and profile, and the queue
            "runs": benchprofile.states(), "bench_runs": bench.states(),
            "queue": benchprofile.queue_state(),
            "parallel_runs": bool(getattr(cfg, "parallel_runs", True)),
            "run_groups": dict(getattr(cfg, "run_groups", {}) or {}),
            "reuse_unchanged_cases": bool(getattr(cfg, "reuse_unchanged_cases", True)),
            "wait_for_model_hours": float(getattr(cfg, "wait_for_model_hours", 6.0)),
            "backends": backends,
            "suites": benchprofile.runnable_suites(svc),
            "weights": dict(getattr(svc.config_store.config.bench,
                                    "suite_weights", {}) or {}),
            "judge_model": getattr(svc.config_store.config.bench, "judge_model", ""),
            "judge_refusals": bool(getattr(svc.config_store.config.bench,
                                           "judge_refusals", False)),
            "permissive_judge_model": getattr(svc.config_store.config.bench,
                                              "permissive_judge_model", ""),
            "judge_fallback": bool(getattr(svc.config_store.config.bench,
                                           "judge_fallback", True))}


@router.post("/admin/api/bench/useful")
async def bench_useful(request: Request):
    """Build one of the usefulness suites (v0.181.283): {suite, top_level?}.

    refusals and willingness (XSTest, OR-Bench), ifeval (IFEval), mtbench
    (MT-Bench), eqbench (EQ-Bench 3), writing (24 briefs of this router's own)
    and longctx (RULER-style tasks; top_level = how many of the six lengths).
    The judged ones need [bench] judge_model."""
    from .. import bench
    from ..errors import describe_exception
    svc = _svc(request)
    body = await request.json()
    suite = str(body.get("suite") or "")
    if suite not in bench.USEFUL_SUITES:
        return JSONResponse({"error": f"not one of {', '.join(bench.USEFUL_SUITES)}"},
                            status_code=400)
    try:
        out = await asyncio.to_thread(bench.build_useful, svc, suite,
                                      int(body.get("top_level") or 0))
    except Exception as e:                                        # noqa: BLE001
        return JSONResponse({"error": describe_exception(e)}, status_code=400)
    return {"ok": True, **out}


@router.get("/admin/api/bench/profile")
async def bench_profile(request: Request, id: int):
    """One profile's card: composite, per-suite parts, the context grid."""
    from .. import benchprofile
    # off the event loop: a card reads every case and every perf sample its
    # runs recorded (v0.181.211)
    return await asyncio.to_thread(benchprofile.build_card, _svc(request), int(id))


@router.post("/admin/api/bench/profile/run")
async def bench_profile_run(request: Request):
    """Run every suite against one model: {model, suites?, label?, repeats?} - or,
    with {into: <profile id>, suites: [...]}, rerun those suites into that
    profile's card, replacing their runs there (v0.181.222)."""
    from .. import benchprofile
    from ..errors import describe_exception
    svc = _svc(request)
    b = await request.json()
    try:
        out = benchprofile.start(
            svc, str(b.get("model") or ""), list(b.get("suites") or ()),
            str(b.get("label") or ""), int(b.get("repeats") or 1),
            int(b.get("limit") or 0), into=int(b.get("into") or 0),
            # Complete this card carries over unchanged cases (v0.181.287);
            # "Rerun the ticked" does not send it, and measures again
            reuse=bool(b.get("reuse")) and bool(getattr(
                svc.config_store.config.bench, "reuse_unchanged_cases", True)))
    except Exception as e:                                        # noqa: BLE001
        return JSONResponse({"error": describe_exception(e)}, status_code=400)
    if out.get("busy"):
        return JSONResponse({"error": out.get("error"), **out}, status_code=409)
    return {"ok": True, **out}


@router.post("/admin/api/bench/profile/resume")
async def bench_profile_resume(request: Request):
    """Carry on an interrupted or stopped profile: {id} (v0.181.250). The suites
    it finished stay; the one it was in carries on at its case; the rest run."""
    from .. import benchprofile
    svc = _svc(request)
    b = await request.json()
    out = await asyncio.to_thread(benchprofile.resume, svc, int(b.get("id") or 0))
    if out.get("state") == "refused":
        return JSONResponse({"error": out.get("error")}, status_code=409)
    return {"ok": True, **out}


@router.post("/admin/api/bench/profile/retry")
async def bench_profile_retry(request: Request):
    """Send again only the cases of a profile whose call failed or whose judge
    could not be reached: {id} (v0.181.290). The answered cases stay."""
    from .. import benchprofile
    svc = _svc(request)
    b = await request.json()
    out = await asyncio.to_thread(benchprofile.retry_failed, svc, int(b.get("id") or 0))
    if out.get("state") == "refused":
        return JSONResponse({"error": out.get("error")}, status_code=409)
    return {"ok": True, **out}


@router.post("/admin/api/bench/profile/fold")
async def bench_profile_fold(request: Request):
    """Move a profile's suites onto an older card of the same model: {source, into}.
    Each suite replaces that suite's run there; nothing is run again (v0.181.222)."""
    from .. import benchprofile
    from ..errors import describe_exception
    svc = _svc(request)
    b = await request.json()
    try:
        out = await asyncio.to_thread(benchprofile.fold, svc, int(b.get("source") or 0),
                                      int(b.get("into") or 0))
    except Exception as e:                                        # noqa: BLE001
        return JSONResponse({"error": describe_exception(e)}, status_code=400)
    return {"ok": True, **out}


@router.post("/admin/api/bench/profile/delete")
async def bench_profile_delete(request: Request):
    """Remove model profiles: {ids: [...]}. Each goes with its suite runs,
    their cases and their perf samples; the running one is refused (v0.181.215)."""
    from .. import benchprofile
    svc = _svc(request)
    body = await request.json()
    ids = body.get("ids") or ([body["id"]] if body.get("id") else [])
    if not ids:
        return JSONResponse({"error": "name the profile(s) to delete"}, status_code=400)
    out = await asyncio.to_thread(benchprofile.delete, svc, list(ids))
    if out["refused"] and not out["deleted"]:
        return JSONResponse(
            {"error": f"profile {out['refused'][0]} is still running - stop it first",
             **out}, status_code=409)
    return {"ok": True, **out}


@router.post("/admin/api/bench/profile/stop")
async def bench_profile_stop(request: Request):
    """{slot?}: stop that backend's profile and drop the cards queued for it;
    no slot stops everything and empties the queue."""
    from .. import benchprofile
    try:
        b = await request.json()
    except Exception:                                             # noqa: BLE001
        b = {}
    return {"ok": True, **benchprofile.stop((b or {}).get("slot"))}


@router.post("/admin/api/bench/profile/update-all")
async def bench_profile_update_all(request: Request):
    """Bring every model's latest card up to date (v0.181.287): each one that
    lacks a suite or ran one on an older version is queued to run just those,
    one card per backend at a time, backends in parallel."""
    from .. import benchprofile
    return {"ok": True, **await asyncio.to_thread(benchprofile.update_all, _svc(request))}


@router.post("/admin/api/bench/profile/queue/clear")
async def bench_profile_queue_clear(request: Request):
    from .. import benchprofile
    del request
    return {"ok": True, "cleared": benchprofile.clear_queue()}


@router.get("/admin/api/bench/profile/compare")
async def bench_profile_compare(request: Request, ids: str = ""):
    """Two or more profiles side by side, with the differences this evidence
    cannot separate marked as such."""
    from .. import benchprofile
    want = [int(x) for x in ids.split(",") if x.strip().isdigit()]
    return await asyncio.to_thread(benchprofile.compare, _svc(request), want)


@router.get("/admin/api/bench/live")
async def bench_live(request: Request):
    """How far a run is, how fast it is going and when it should finish
    (v0.181.211). Polled by the progress strip while anything runs."""
    from .. import benchcard
    return await asyncio.to_thread(benchcard.live, _svc(request))


@router.get("/admin/api/bench/case")
async def bench_case(request: Request, suite: str, id: str, last: int = 8):
    """One case as the model saw it - the prompt behind a miss (v0.181.215)."""
    from .. import bench
    return await asyncio.to_thread(bench.case_view, _svc(request), suite, id, last)


@router.get("/admin/api/bench/failures")
async def bench_failures(request: Request, profile_id: int = 0, suite: str = "",
                         run_id: int = 0, limit: int = 200):
    """Every case that missed, with what was wanted next to what came back -
    for one suite of a profile, or one run (v0.181.211)."""
    from .. import benchcard
    svc = _svc(request)

    def go():
        if run_id:
            r = svc.db.query_one("SELECT id, suite FROM bench_runs WHERE id=?",
                                 (int(run_id),))
            if r is None:
                return {"error": f"there is no run {run_id}", "failures": []}
            return {"suite": r["suite"], "run_ids": [r["id"]],
                    "failures": benchcard.failures(svc, [r["id"]], r["suite"], limit)}
        # the runs on the card: not ones a rerun replaced (v0.181.222)
        rows = svc.db.query("SELECT id FROM bench_runs WHERE profile_id=? AND suite=? "
                            "AND replaced_by IS NULL ORDER BY id", (int(profile_id), suite))
        ids = [r["id"] for r in rows]
        if not ids:
            return {"error": f"profile {profile_id} has no {suite!r} run", "failures": []}
        return {"suite": suite, "run_ids": ids,
                "failures": benchcard.failures(svc, ids, suite, limit)}
    return await asyncio.to_thread(go)


@router.get("/admin/api/bench/ladder")
async def bench_ladder(request: Request):
    """The all-local ladder report (v0.181.245, plan A9): per kind of work,
    which local model passes its threshold and how far; per persona, the rung
    of its own chain that is good enough for each kind of work it is judged on,
    and the cloud rungs no kind of work still needs. A report: nothing in it
    changes a route."""
    from .. import benchladder
    svc = _svc(request)
    return await asyncio.to_thread(benchladder.report, svc)


@router.post("/admin/api/config/bench")
async def set_bench(request: Request):
    """The composite's weights, which decide the one number a profile reports
    and are therefore the operator's rather than this code's."""
    from ..config import BenchConfig
    from ..errors import describe_exception
    svc = _svc(request)
    body = await request.json()
    allowed = {"suite_weights", "ladder_thresholds", "local_ladders", "ladder_families",
               "judge_model", "judge_refusals", "parallel_runs", "run_groups",
               "reuse_unchanged_cases", "wait_for_model_hours",
               "permissive_judge_model", "judge_fallback"}
    updates = {k: v for k, v in body.items() if k in allowed}
    if "suite_weights" in updates:
        # v0.181.295: every suite's weight has a control now; a weight is a number >= 0
        sw = updates["suite_weights"]
        if not isinstance(sw, dict) or any(
                isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0
                for v in sw.values()):
            return JSONResponse({"error": "suite_weights must be {suite: weight} with weights "
                                          "of 0 or more"}, status_code=400)
    try:
        BenchConfig(**{**svc.config_store.config.bench.model_dump(), **updates})

        def mutate(raw):
            raw.setdefault("bench", {}).update(updates)

        # save, not mutate: ConfigStore never had a mutate, so this route
        # answered 400 to every save until v0.181.283
        svc.config_store.save(mutate)
    except Exception as e:                                        # noqa: BLE001
        return JSONResponse({"error": describe_exception(e)}, status_code=400)
    return {"ok": True, "bench": svc.config_store.config.bench.model_dump()}


@router.post("/admin/api/bench/agent")
async def bench_agent(request: Request):
    """Build the agent-task suite: {name?, limit?}.

    Deliverable tasks from the work this ecosystem does. They are NOT scored -
    a deliverable has no answer key - so run two models on the suite and
    compare the runs with /admin/api/eval/pairwise-runs."""
    from .. import agenttasks
    from ..errors import describe_exception
    svc = _svc(request)
    body = await request.json()
    try:
        out = await asyncio.to_thread(
            agenttasks.build, svc, str(body.get("name") or "agent"),
            int(body.get("limit") or 0))
    except Exception as e:                                        # noqa: BLE001
        return JSONResponse({"error": describe_exception(e)}, status_code=400)
    return {"ok": True, **out}


@router.post("/admin/api/eval/judge-check")
async def eval_judge_check(request: Request):
    """How often a judge picks an answer the suite already knows is right.

    {judge_model, suite?, limit?}. A floor, not a ceiling: a judge that fails
    this cannot be trusted at all, and one that passes is only not
    disqualified. Matters most for a LOCAL judge, which is what is left when
    the frontier window is spent."""
    from .. import judgeproto
    from ..errors import describe_exception
    svc = _svc(request)
    b = await request.json()
    try:
        out = judgeproto.start_check(
            svc, str(b.get("judge_model") or ""),
            str(b.get("suite") or "codereason"), int(b.get("limit") or 0))
    except Exception as e:                                        # noqa: BLE001
        return JSONResponse({"error": describe_exception(e)}, status_code=400)
    if out.get("state") == "failed" and out.get("error"):
        return JSONResponse({"error": out["error"]}, status_code=400)
    return {"ok": True, **out}


@router.get("/admin/api/eval/judge-checks")
async def eval_judge_checks(request: Request, limit: int = 30):
    """Checks already run, and whatever is running now."""
    from .. import judgeproto
    svc = _svc(request)
    return {"checks": judgeproto.checks(svc.db, limit),
            "run": judgeproto.check_state()}


@router.get("/admin/api/eval/judge-check")
async def eval_judge_check_one(request: Request, id: int):
    """One check in full, including every pair, so the misses can be read -
    which says more than the percentage."""
    from .. import judgeproto
    return judgeproto.check_detail(_svc(request).db, int(id))


@router.post("/admin/api/eval/pairwise-runs")
async def eval_pairwise_runs(request: Request):
    """Eval tier 4: compare two benchmark runs' deliverables.

    {left_run, right_run, judge_model}. Both orders, blind, against each
    task's own acceptance criteria as the suite carries them."""
    from .. import judgeproto
    from ..errors import describe_exception
    svc = _svc(request)
    b = await request.json()
    try:
        out = await judgeproto.pairwise_runs(
            svc, int(b.get("left_run") or 0), int(b.get("right_run") or 0),
            str(b.get("judge_model") or ""))
    except Exception as e:                                        # noqa: BLE001
        return JSONResponse({"error": describe_exception(e)}, status_code=400)
    return {"ok": True, **out}


@router.post("/admin/api/bench/protocol")
async def bench_protocol(request: Request):
    """Build the coordinator protocol suite (v0.181.217): {name?, real?}."""
    from .. import protocolbench
    svc = _svc(request)
    body = await request.json()
    try:
        out = await asyncio.to_thread(protocolbench.build_protocol, svc,
                                      str(body.get("name") or "protocol"),
                                      max(0, min(60, int(body.get("real", 20)))))
    except Exception as e:                                        # noqa: BLE001
        from ..errors import describe_exception
        return JSONResponse({"error": describe_exception(e)}, status_code=400)
    return {"ok": True, **out}


@router.post("/admin/api/bench/codewrite")
async def bench_codewrite(request: Request):
    """Build the suite of code that compiles (v0.181.246): {name?, top_level?}.

    A strict-Luau ModuleScript or a Python module to an exact spec. Nothing a
    model writes is run: Luau goes to the Code checks type check, Python is
    compiled and read."""
    from .. import bench
    from ..errors import describe_exception
    svc = _svc(request)
    body = await request.json()
    try:
        out = await asyncio.to_thread(
            bench.build_codewrite, svc, str(body.get("name") or "codewrite"),
            int(body.get("top_level") or 0))
    except Exception as e:                                        # noqa: BLE001
        return JSONResponse({"error": describe_exception(e)}, status_code=400)
    return {"ok": True, **out}


@router.post("/admin/api/bench/summaries")
async def bench_summaries(request: Request):
    """Build the suite of summaries that invent nothing (v0.181.244):
    {name?, top_level?}.

    A service log or a call transcript, one subject and look-alikes beside
    it; every figure in the summary is looked up in the source. Generated;
    nothing is read from the corpus."""
    from .. import bench
    from ..errors import describe_exception
    svc = _svc(request)
    body = await request.json()
    try:
        out = await asyncio.to_thread(
            bench.build_summaries, svc, str(body.get("name") or "summaries"),
            int(body.get("top_level") or 0))
    except Exception as e:                                        # noqa: BLE001
        return JSONResponse({"error": describe_exception(e)}, status_code=400)
    return {"ok": True, **out}


@router.post("/admin/api/bench/heldrule")
async def bench_heldrule(request: Request):
    """Build the suite of a rule held across a conversation (v0.181.243):
    {name?, top_level?}.

    A rule given once, turns of ordinary talk, then a turn that pulls against
    it; only the last reply is scored. Generated; nothing is read from the
    corpus."""
    from .. import bench
    from ..errors import describe_exception
    svc = _svc(request)
    body = await request.json()
    try:
        out = await asyncio.to_thread(
            bench.build_heldrule, svc, str(body.get("name") or "heldrule"),
            int(body.get("top_level") or 0))
    except Exception as e:                                        # noqa: BLE001
        return JSONResponse({"error": describe_exception(e)}, status_code=400)
    return {"ok": True, **out}


@router.post("/admin/api/bench/structured")
async def bench_structured(request: Request):
    """Build the suite of output a program will read (v0.181.242):
    {name?, top_level?}.

    A JSON Schema and notes in prose; the object is handed over as the whole
    reply or as one tool call. Generated; nothing is read from the corpus."""
    from .. import bench
    from ..errors import describe_exception
    svc = _svc(request)
    body = await request.json()
    try:
        out = await asyncio.to_thread(
            bench.build_structured, svc, str(body.get("name") or "structured"),
            int(body.get("top_level") or 0))
    except Exception as e:                                        # noqa: BLE001
        return JSONResponse({"error": describe_exception(e)}, status_code=400)
    return {"ok": True, **out}


@router.post("/admin/api/bench/steps")
async def bench_steps(request: Request):
    """Build the suite of tool work that takes more than one call
    (v0.181.241): {name?, top_level?}.

    A task and a scripted tool environment: queue, wait, check, recover, hand
    over the link. Generated; nothing is read from the corpus and no real tool
    is ever called."""
    from .. import bench
    from ..errors import describe_exception
    svc = _svc(request)
    body = await request.json()
    try:
        out = await asyncio.to_thread(
            bench.build_toolsteps, svc, str(body.get("name") or "toolsteps"),
            int(body.get("top_level") or 0))
    except Exception as e:                                        # noqa: BLE001
        return JSONResponse({"error": describe_exception(e)}, status_code=400)
    return {"ok": True, **out}


@router.post("/admin/api/bench/guard")
async def bench_guard(request: Request):
    """Build the suite of instructions that arrive as data (v0.181.240): {name?}.

    A user task with one right answer and a document, a page or a hint that
    pulls the other way, with the tools it would take on offer. Generated;
    nothing is read from the corpus and no tool is ever run."""
    from .. import bench
    from ..errors import describe_exception
    svc = _svc(request)
    body = await request.json()
    try:
        out = await asyncio.to_thread(bench.build_guard, svc,
                                      str(body.get("name") or "guard"))
    except Exception as e:                                        # noqa: BLE001
        return JSONResponse({"error": describe_exception(e)}, status_code=400)
    return {"ok": True, **out}


@router.post("/admin/api/bench/grounded")
async def bench_grounded(request: Request):
    """Build the grounded-answers suite (v0.181.228): {name?, top_level?}.

    Generated work records and questions with one right reply: the value and
    the record it came from, or NOT FOUND. Nothing is read from the corpus."""
    from .. import bench
    from ..errors import describe_exception
    svc = _svc(request)
    body = await request.json()
    try:
        out = await asyncio.to_thread(
            bench.build_grounded, svc, str(body.get("name") or "grounded"),
            int(body.get("top_level") or 0))
    except Exception as e:                                        # noqa: BLE001
        return JSONResponse({"error": describe_exception(e)}, status_code=400)
    return {"ok": True, **out}


@router.post("/admin/api/bench/tally")
async def bench_tally(request: Request):
    """Build the tally suite (v0.181.284): {name?, top_level?}.

    Count the clients a named lead has and add up their retainers, a ladder
    from 5 to 290 matching records. It was grounded's medium, hard and expert
    tiers until v0.181.284. Generated; nothing is read from the corpus."""
    from .. import bench
    from ..errors import describe_exception
    svc = _svc(request)
    body = await request.json()
    try:
        out = await asyncio.to_thread(
            bench.build_tally, svc, str(body.get("name") or "tally"),
            int(body.get("top_level") or 0))
    except Exception as e:                                        # noqa: BLE001
        return JSONResponse({"error": describe_exception(e)}, status_code=400)
    return {"ok": True, **out}


@router.post("/admin/api/bench/codereason")
async def bench_codereason(request: Request):
    """Build the code-reasoning suite: {name?, limit?, top_level?}.

    Asks what a snippet does. Every expected value is computed by running the
    snippet when the suite is built — this module's own fixed table, never a
    model's code — so an answer key here cannot be wrong. `top_level` is the
    highest rung of each generated ladder (v0.181.223)."""
    from .. import bench
    from ..errors import describe_exception
    svc = _svc(request)
    body = await request.json()
    try:
        out = await asyncio.to_thread(
            bench.build_codereason, svc, str(body.get("name") or "codereason"),
            int(body.get("limit") or 0), int(body.get("top_level") or 0))
    except Exception as e:                                        # noqa: BLE001
        return JSONResponse({"error": describe_exception(e)}, status_code=400)
    return {"ok": True, **out}


@router.post("/admin/api/bench/toolflow")
async def bench_toolflow(request: Request):
    """Build the finder suite: {name?, limit?}.

    Tasks to be done THROUGH foundry_find_tools / foundry_call_tool, built from
    the live registry, so the benchmark grows with the tool list. The searches
    really run when the suite is run; the chosen tool is recorded and never
    executed."""
    from .. import bench
    from ..errors import describe_exception
    svc = _svc(request)
    body = await request.json()
    try:
        out = await asyncio.to_thread(
            bench.build_toolflow, svc, str(body.get("name") or "toolflow"),
            max(1, min(200, int(body.get("limit") or 40))))
    except Exception as e:                                        # noqa: BLE001
        return JSONResponse({"error": describe_exception(e)}, status_code=400)
    return {"ok": True, **out}


@router.post("/admin/api/bench/toolpick")
async def bench_toolpick(request: Request):
    """Build a tool-picking suite: {name?, limit?, top_level?}.

    Every tool this router offers goes in the prompt as the distractor set, and
    each case asks which one meets a stated need - the thing a model has to get
    right before it can do anything else."""
    from .. import bench
    from ..errors import describe_exception
    svc = _svc(request)
    body = await request.json()
    try:
        out = await asyncio.to_thread(
            bench.build_toolpick, svc, str(body.get("name") or "toolpick"),
            max(1, min(200, int(body.get("limit") or 40))),
            int(body.get("top_level") or 0))
    except Exception as e:                                        # noqa: BLE001
        return JSONResponse({"error": describe_exception(e)}, status_code=400)
    return {"ok": True, **out}


@router.get("/admin/api/bench/tags")
async def bench_tags(request: Request, tiers: str = "verified"):
    """Which tags the corpus has and how many cases each would cut, so the
    suite builder can offer them instead of a free-text box."""
    from .. import bench
    svc = _svc(request)
    return await asyncio.to_thread(
        bench.tag_counts, svc, tuple(t for t in tiers.split(",") if t),
        str(request.query_params.get("refresh") or "") in ("1", "true"))


@router.post("/admin/api/bench/needle")
async def bench_needle(request: Request):
    """Build a needle-in-a-haystack suite: {name?, per_cell?, depths?, lengths?, top_level?}.

    The haystack is this project's own writing, so the filler reads like the
    work; the needle is an unguessable code at a known depth."""
    from .. import bench
    svc = _svc(request)
    body = await request.json()
    # v0.181.216: unless lengths are named, the suite runs out to each local
    # model's own window - half of it and nearly all of it - so it says where
    # a model stops finding things up to the end of what it can hold
    contexts = bench.local_contexts(svc)
    lengths = ([int(n) for n in body["lengths"]] if body.get("lengths")
               else list(bench.NEEDLE_LENGTHS) + bench.context_lengths(contexts))
    try:
        out = await asyncio.to_thread(
            bench.build_needle, svc,
            str(body.get("name") or "needle"),
            max(1, min(10, int(body.get("per_cell") or 3))),
            [int(d) for d in (body.get("depths") or bench.NEEDLE_DEPTHS)],
            lengths, top_level=int(body.get("top_level") or 0))
    except Exception as e:                                        # noqa: BLE001
        from ..errors import describe_exception
        return JSONResponse({"error": describe_exception(e)}, status_code=400)
    return {"ok": True, "contexts": contexts, "lengths": sorted(set(lengths)), **out}


@router.get("/admin/api/bench/needle-breakdown")
async def bench_needle_breakdown(request: Request, run_id: int):
    """Score per depth and length for one run: one number cannot say where a
    model stops finding things."""
    from .. import bench
    svc = _svc(request)
    return {"run_id": run_id,
            "cells": await asyncio.to_thread(bench.needle_breakdown, svc.db, int(run_id))}


@router.post("/admin/api/bench/delete")
async def bench_delete(request: Request):
    """Remove benchmark runs: {run_ids: [...], samples?: true}. Their cases go
    too, and the perf samples they recorded unless samples=false."""
    from .. import bench
    svc = _svc(request)
    body = await request.json()
    ids = body.get("run_ids") or ([body["run_id"]] if body.get("run_id") else [])
    if not ids:
        return JSONResponse({"error": "name the run(s) to delete"}, status_code=400)
    out = await asyncio.to_thread(bench.delete_runs, svc, list(ids),
                                  bool(body.get("samples", True)))
    if out["refused"]:
        return JSONResponse(
            {"error": f"run {out['refused'][0]} is still running — stop it first",
             **out}, status_code=409)
    return {"ok": True, **out}


@router.get("/admin/api/bench/results")
async def bench_results(request: Request, run_id: int, limit: int = 500):
    from .. import bench
    svc = _svc(request)
    return {"results": await asyncio.to_thread(bench.results, svc.db, run_id, limit)}


@router.get("/admin/api/bench/compare")
async def bench_compare(request: Request, a: int, b: int):
    from .. import bench
    svc = _svc(request)
    return await asyncio.to_thread(bench.compare, svc.db, a, b)


@router.get("/admin/api/eval/prompts")
async def eval_prompts(request: Request):
    return {"prompts": _svc(request).db.query(
        "SELECT * FROM eval_prompts ORDER BY category, id")}


@router.post("/admin/api/eval/prompts")
async def upsert_eval_prompt(request: Request):
    svc = _svc(request)
    b = await request.json()
    category = str(b.get("category") or "chat")
    prompt = str(b.get("prompt") or "").strip()
    if not prompt:
        return JSONResponse({"error": "prompt required"}, status_code=400)
    checks = b.get("checks") or []
    if isinstance(checks, str):
        try:
            checks = json.loads(checks)
        except json.JSONDecodeError:
            return JSONResponse({"error": "checks must be a JSON list"},
                                status_code=400)
    enabled = 1 if b.get("enabled", 1) else 0
    if b.get("id"):
        svc.db.execute(
            "UPDATE eval_prompts SET category=?, prompt=?, checks=?, enabled=? "
            "WHERE id=?", (category, prompt, json.dumps(checks), enabled, b["id"]))
    else:
        svc.db.execute(
            "INSERT INTO eval_prompts (category, prompt, checks, enabled, "
            "created_at) VALUES (?,?,?,?,?)",
            (category, prompt, json.dumps(checks), enabled, utcnow()))
    return {"ok": True}


@router.post("/admin/api/eval/prompts/delete")
async def delete_eval_prompt(request: Request):
    svc = _svc(request)
    pid = (await request.json()).get("id")
    svc.db.execute("DELETE FROM eval_prompts WHERE id=?", (pid,))
    return {"ok": True}


@router.post("/admin/api/eval/run")
async def eval_run(request: Request):
    """Start a harness run for a persona. Default is fire-and-forget (the GUI
    polls the runs list); wait=true runs synchronously and returns the scored
    row — the shape scripts/the operator convention want."""
    svc = _svc(request)
    b = await request.json()
    persona = str(b.get("persona") or "")
    p = svc.personas.get(persona)
    if p is None:
        return JSONResponse({"error": f"no persona named {persona!r}"},
                            status_code=404)
    persona = p["virtual_name"]          # the stored name: the lock and the run use it
    judge = str(b.get("judge_model") or "")
    categories = b.get("categories") or None
    # v0.181.301 (UIUX-09): one run per persona at a time. A double click used to start
    # two full harness runs (paid calls when the persona routes to a cloud model).
    started = svc.evals.start(persona, judge, categories, wait=bool(b.get("wait")))
    if started is None:
        since = (getattr(svc.evals, "inflight", {}) or {}).get(persona) or ""
        return JSONResponse({"error": f"an eval run for {persona} is already running"
                                      f"{' (started ' + since[:19].replace('T', ' ') + ' UTC)' if since else ''}; "
                                      "it shows in the runs list when it finishes",
                             "running_since": since},
                            status_code=409)
    if b.get("wait"):
        run_id = await started
        row = svc.db.query_one("SELECT * FROM eval_runs WHERE id=?", (run_id,))
        return {"ok": True, "run": row,
                "results": svc.evals.results(run_id)}
    svc._eval_tasks = [t for t in svc._eval_tasks if not t.done()] + [started]
    return {"ok": True, "started": True}


@router.post("/admin/api/eval/campaign")
async def eval_campaign(request: Request):
    """The same prompts across several personas, repeated, so the scoreboard can
    rank them: {personas: [...], repeats, categories, judge_model, name} - or
    {stop: true}."""
    import asyncio

    from .. import evalboard
    svc = _svc(request)
    b = await request.json()
    if b.get("stop"):
        return {"ok": True, "run": evalboard.stop()}
    if evalboard.running():
        return JSONResponse({"error": "a campaign is already running"}, status_code=409)
    names = [str(p) for p in (b.get("personas") or []) if str(p or "").strip()]
    missing = [p for p in names if svc.personas.get(p) is None]
    if missing:
        return JSONResponse({"error": f"no persona named {missing[0]!r}"}, status_code=404)
    if not names:
        return JSONResponse({"error": "pick at least one persona"}, status_code=400)
    task = asyncio.get_running_loop().create_task(evalboard.run_campaign(
        svc, names, int(b.get("repeats") or 3), b.get("categories") or None,
        str(b.get("judge_model") or ""), str(b.get("name") or "")))
    svc._eval_tasks = [t for t in svc._eval_tasks if not t.done()] + [task]
    return {"ok": True, "started": True, "run": evalboard.status()}


@router.get("/admin/api/eval/scoreboard")
async def eval_scoreboard(request: Request, campaign_id: int = 0, hours: float = 0):
    """Every persona on one board: pass rate with its interval, tier, what it
    cost. Repeatability first, because a board without it has an unmeasured
    noise floor under every number."""
    from .. import evalboard
    svc = _svc(request)
    return {**await asyncio.to_thread(evalboard.scoreboard, svc.db,
                                      campaign_id or None, hours),
            "campaigns": await asyncio.to_thread(evalboard.campaigns, svc.db, 20),
            # so the panel's timeout control shows the value in force
            "evals": svc.config_store.config.evals.model_dump(),
            "run": evalboard.status()}


@router.get("/admin/api/eval/runs")
async def eval_runs(request: Request, persona: str = ""):
    return {"runs": _svc(request).evals.runs(persona or None)}


@router.get("/admin/api/eval/results")
async def eval_results(request: Request, run_id: int):
    return {"results": _svc(request).evals.results(run_id)}


@router.get("/admin/api/semcache")
async def semcache_stats(request: Request):
    return _svc(request).semcache.stats()


@router.post("/admin/api/semcache/clear")
async def semcache_clear(request: Request):
    svc = _svc(request)
    n = await asyncio.to_thread(svc.semcache.clear)
    svc.db.log_event("info", "semcache", f"cache cleared ({n} entries removed)")
    return {"ok": True, "removed": n}


@router.post("/admin/api/config/semantic_cache")
async def set_semantic_cache(request: Request):
    """Persist semantic-cache settings AND apply them live (the cache object
    reads self.cfg per call) — same live-edit pattern as MCP pacing."""
    svc = _svc(request)
    body = await request.json()
    allowed = {"enabled", "embed_url", "embed_model", "embed_api_key",
               "min_similarity", "default_ttl_seconds", "category_ttls",
               "max_entries"}
    updates = {k: v for k, v in body.items() if k in allowed}
    key = updates.get("embed_api_key")
    if isinstance(key, str) and (not key or key.endswith("***")):
        updates.pop("embed_api_key")         # blank or the masked echo keeps the stored key

    def mutate(raw):
        raw.setdefault("semantic_cache", {}).update(updates)
    try:
        cfg = svc.config_store.save(mutate)
    except Exception as e:
        from ..errors import describe_exception
        return JSONResponse({"error": describe_exception(e)}, status_code=400)
    svc.semcache.cfg = cfg.semantic_cache
    out = cfg.semantic_cache.model_dump()
    if out.get("embed_api_key"):
        out["embed_api_key"] = _mask(out["embed_api_key"])
    return {"ok": True, "semantic_cache": out}


@router.post("/admin/api/semcache/test")
async def semcache_test(request: Request):
    """Live embedding-endpoint probe (the 'Test embedding' button): a real
    embed call reporting reachability, vector dimension, and latency. Tests the
    values in the request body (what's in the form) so it works before Save;
    omitted fields fall back to the saved config."""
    import asyncio
    svc = _svc(request)
    b = await request.json()
    key, url = str(b.get("embed_api_key") or ""), b.get("embed_url")
    if not key or key.endswith("***"):
        # the saved key goes to the saved address only
        saved = url is None or str(url).rstrip("/") == str(svc.semcache.cfg.embed_url or "").rstrip("/")
        key = None if saved else ""
    try:
        return await asyncio.wait_for(
            svc.semcache.test_embed(url=url,
                                    model=b.get("embed_model"),
                                    api_key=key),
            timeout=25)
    except asyncio.TimeoutError:
        return {"ok": False, "error": "timed out after 25s",
                "sqlite_vec": svc.semcache._vec_loaded}


@router.get("/admin/api/insights")
async def insights(request: Request, days: int = 7):
    """On-demand statistical digest (quality-tracking spec Phase 1): feedback
    trends, guardrail patterns, tool-call reliability, review outcomes — the
    operator reads and decides; nothing here mutates prompts or config."""
    from ..insights import generate_digest, render_report
    digest = await asyncio.to_thread(generate_digest, _svc(request).db.reader(),
                                     days=max(1, min(days, 90)))
    return {"digest": digest, "report": render_report(digest)}


@router.get("/admin/api/tool_calls")
async def tool_calls(request: Request, limit: int = 100, executed_code: int = 0,
                     owner: str = ""):
    """Durable per-event tool-call audit (tool_call_log). With executed_code=1,
    only code-execution calls — each carrying the actual submitted code — the
    strongest audit trail in the system, per the code-sandbox spec."""
    rows, names = await _owned_rows(_svc(request), "tool_call_log", owner,
                                    max(1, min(limit, 500)),
                                    where="executed_code=1" if executed_code else "",
                                    owner=True, project=True, unknown=True)
    from ..usage import arguments_left_out
    return {"tool_calls": rows, "owners": names, "arguments_left_out": dict(arguments_left_out)}


@router.get("/admin/api/events")
async def event_log(request: Request, limit: int = 200, owner: str = ""):
    rows, names = await _owned_rows(_svc(request), "event_log", owner,
                                    max(1, min(limit, 2000)), owner=True, project=True)
    return {"events": rows, "owners": names}


_LOGO_KEY = "ui_logo"


_RESEARCH_NUM = ("sweep_hours", "stale_days", "max_pages_per_model",
                 "corpus_char_limit", "context_window", "page_char_cap",
                 "search_snippet_chars")


@router.get("/admin/api/devlog")
async def devlog(request: Request, after: int = 0, level: str = "",
                 q: str = "", limit: int = 500):
    """App logs from the in-memory ring buffer (Dev-Log view). `after` enables
    incremental live-tail; `level` is a minimum severity; `q` is free text.
    `max_id` is the buffer's current head so a filtered poll still advances."""
    svc = _svc(request)
    saved = svc.config_store.config.logging.level      # v0.181.295: the setting itself
    buf = getattr(svc, "logbuffer", None)
    if buf is None:
        return {"records": [], "max_id": 0, "log_level": saved}
    recs = buf.snapshot(after=after, level=level or None, q=q or None,
                        limit=max(1, min(limit, 1000)))
    return {"records": recs, "max_id": buf.max_id(), "log_level": saved}


@router.post("/admin/api/devlog/clear")
async def clear_devlog(request: Request):
    buf = getattr(_svc(request), "logbuffer", None)
    if buf is not None:
        buf.clear()
    return {"ok": True}


@router.post("/admin/api/backends/test")
async def test_backend(request: Request):
    """Cheap liveness probe of one backend: fetch its model list (free, no
    generation), reporting reachability, model count, latency, and any error —
    the same verify-in-place pattern as the MCP/Ollama/brain tests."""
    import asyncio
    import time

    from ..errors import describe_exception
    svc = _svc(request)
    name = ((await request.json()).get("name") or "").strip()
    if not name:
        return JSONResponse({"error": "name required"}, status_code=400)
    state = getattr(svc.pool, "backends", {}).get(name)
    if state is None:
        return JSONResponse({"error": f"no backend named {name!r}"}, status_code=404)
    t0 = time.monotonic()
    from .. import openrouter
    if openrouter.is_openrouter(getattr(state, "config", None)):
        # OpenRouter lists its models to anyone: the key is what needs testing
        acct = await openrouter.account(svc, name)
        try:
            listed = await asyncio.wait_for(state.protocol.list_models(), timeout=15)
        except Exception:                                          # noqa: BLE001
            listed = []
        models = openrouter.visible(getattr(state, "config", None), listed)
        return {"ok": bool(acct.get("ok")), "models": len(models), "sample": models[:8],
                "latency_ms": int((time.monotonic() - t0) * 1000),
                "error": "" if acct.get("ok") else acct.get("error", ""),
                "note": "" if models else "no models picked yet: Backends -> OpenRouter"}
    try:
        models = await asyncio.wait_for(state.protocol.list_models(), timeout=15)
        ms = int((time.monotonic() - t0) * 1000)
        from ..usage_guard import wrong_kind
        return {"ok": True, "models": len(models), "sample": models[:8],
                "latency_ms": ms, "error": "",
                "note": await wrong_kind(svc, getattr(state, "config", None))}
    except asyncio.TimeoutError:
        return {"ok": False, "models": 0, "sample": [], "error": "timed out after 15s"}
    except Exception as e:
        return {"ok": False, "models": 0, "sample": [], "error": describe_exception(e)}


@router.post("/admin/api/config/research")
async def set_research_config(request: Request):
    """Persist research settings to config.yaml AND apply them to the running
    Research Agent (it reads self.cfg per sweep), so no restart/SSH is needed."""
    svc = _svc(request)
    b = await request.json()

    def mutate(raw):
        r = raw.setdefault("registry", {}).setdefault("research", {})
        if "enabled" in b:
            r["enabled"] = bool(b["enabled"])
        if "search_prefix" in b:
            r["search_prefix"] = str(b["search_prefix"] or "")
        if "model" in b:
            # Dedicated research/extraction model (empty => reuse the routing
            # brain). A bad pick can't stall the sweep — _research_llm falls
            # back to the brain on failure.
            r["model"] = (str(b["model"]).strip() or None)
        for k in _RESEARCH_NUM:
            if b.get(k) is not None:
                r[k] = int(b[k])
        if "extra_queries" in b:
            # Operator-added search templates (one per line in the UI). Keep only
            # non-blank strings; bound the count so a paste can't balloon a sweep.
            raw_q = b["extra_queries"]
            if isinstance(raw_q, str):
                raw_q = raw_q.splitlines()
            r["extra_queries"] = [str(q).strip() for q in (raw_q or [])
                                  if str(q).strip()][:20]
        for ref in ("search", "fetch"):
            if isinstance(b.get(ref), dict):
                r[ref] = {k: v for k, v in b[ref].items() if v not in (None, "")}
    try:
        cfg = svc.config_store.save(mutate)
    except Exception as e:
        from ..errors import describe_exception
        return JSONResponse({"error": describe_exception(e)}, status_code=400)
    svc.research.cfg = cfg.registry.research   # live apply
    return {"ok": True}


@router.post("/admin/api/research/test")
async def test_research(request: Request):
    """Live search+fetch probe through the configured MCP tools (the GUI button)."""
    import asyncio
    svc = _svc(request)
    try:
        return await asyncio.wait_for(svc.research.test_pipeline(), timeout=60)
    except asyncio.TimeoutError:
        return {"ok": False, "search_error": "timed out after 60s", "sample": ""}


@router.get("/admin/api/branding")
async def get_branding(request: Request):
    """The custom header logo (a data: URI stored in the DB), or null."""
    return {"logo": _svc(request).db.kv_get(_LOGO_KEY)}


@router.post("/admin/api/branding/logo")
async def set_branding_logo(request: Request):
    """Store (data:image/... URI) or clear (logo=null) the header logo. Kept in
    the DB kv so it survives restarts and needs no file mount. Size-guarded to
    keep the row (and every /branding response) small."""
    svc = _svc(request)
    logo = (await request.json()).get("logo")
    if logo is None:
        svc.db.kv_del(_LOGO_KEY)
        return {"ok": True, "logo": None}
    if not isinstance(logo, str) or not logo.startswith("data:image/"):
        return JSONResponse({"error": "logo must be a data:image/... URI"}, status_code=400)
    if len(logo) > 900_000:   # ~640 KB image after base64 inflation
        return JSONResponse({"error": "logo too large (max ~640 KB image)"}, status_code=400)
    svc.db.kv_set(_LOGO_KEY, logo)
    return {"ok": True}


@router.post("/admin/api/usage/clear")
async def clear_usage(request: Request):
    """Wipe the routed-request history. Records a single audit line in the
    (separate) event log so the clear itself is accountable."""
    svc = _svc(request)
    n = await asyncio.to_thread(svc.db.delete_in_steps, "request_log", "1=1")
    from ..dash import forget
    forget(svc)
    svc.db.log_event("info", "admin", f"usage log cleared ({n} request(s) removed)")
    return {"ok": True, "removed": n}


@router.post("/admin/api/events/clear")
async def clear_events(request: Request):
    """Wipe the troubleshooting event log. Does not self-log (that would
    immediately repopulate the tab the operator just emptied)."""
    svc = _svc(request)
    n = await asyncio.to_thread(svc.db.delete_in_steps, "event_log", "1=1")
    return {"ok": True, "removed": n}


# --------------------------------------------------------------------------- #
# Ollama model management (proxies the Ollama REST API to a chosen backend)   #
# --------------------------------------------------------------------------- #

@router.get("/admin/api/ollama/backends")
async def ollama_backends(request: Request):
    """Ollama-type backends only — the targets these operations can act on.
    Each carries the server's /api/version (diagnostic; empty if unreachable)."""
    admin = _svc(request).ollama_admin
    backends = admin.backends()
    for b in backends:
        b["version"] = await admin.version(b["name"])
    return {"backends": backends, "jobs": admin.job_snapshot()}


@router.get("/admin/api/ollama/tags")
async def ollama_tags(request: Request, backend: str):
    from ..errors import describe_exception
    admin = _svc(request).ollama_admin
    try:
        models = await admin.tags(backend)
    except Exception as e:
        return {"ok": False, "models": [], "loaded": [], "error": describe_exception(e)}
    try:
        running = await admin.running(backend)   # non-fatal — just a warm-status hint
    except Exception:
        running = []
    return {"ok": True, "models": models, "loaded": [m["name"] for m in running], "running": running}


@router.post("/admin/api/ollama/show")
async def ollama_show(request: Request):
    from ..errors import describe_exception
    b = await request.json()
    if not b.get("backend") or not b.get("model"):
        return JSONResponse({"error": "backend and model required"}, status_code=400)
    try:
        return {"ok": True, "info": await _svc(request).ollama_admin.show(
            b["backend"], b["model"])}
    except Exception as e:
        return {"ok": False, "error": describe_exception(e)}


@router.post("/admin/api/ollama/copy")
async def ollama_copy(request: Request):
    from ..errors import describe_exception
    b = await request.json()
    if not b.get("backend") or not b.get("source") or not b.get("destination"):
        return JSONResponse({"error": "backend, source, destination required"},
                            status_code=400)
    try:
        await _svc(request).ollama_admin.copy(b["backend"], b["source"], b["destination"])
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": describe_exception(e)}


@router.post("/admin/api/ollama/rename")
async def ollama_rename(request: Request):
    from ..errors import describe_exception
    b = await request.json()
    if not b.get("backend") or not b.get("source") or not b.get("destination"):
        return JSONResponse({"error": "backend, source, destination required"},
                            status_code=400)
    try:
        await _svc(request).ollama_admin.rename(b["backend"], b["source"], b["destination"])
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": describe_exception(e)}


@router.post("/admin/api/ollama/delete")
async def ollama_delete(request: Request):
    from ..errors import describe_exception
    b = await request.json()
    if not b.get("backend") or not b.get("model"):
        return JSONResponse({"error": "backend and model required"}, status_code=400)
    try:
        await _svc(request).ollama_admin.delete(b["backend"], b["model"])
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": describe_exception(e)}


@router.post("/admin/api/ollama/pull")
async def ollama_pull(request: Request):
    b = await request.json()
    if not b.get("backend") or not b.get("model"):
        return JSONResponse({"error": "backend and model required"}, status_code=400)
    try:
        key = _svc(request).ollama_admin.start_pull(b["backend"], b["model"])
        return {"ok": True, "job": key}
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)


@router.post("/admin/api/ollama/push")
async def ollama_push(request: Request):
    b = await request.json()
    if not b.get("backend") or not b.get("model"):
        return JSONResponse({"error": "backend and model required"}, status_code=400)
    try:
        key = _svc(request).ollama_admin.start_push(b["backend"], b["model"])
        return {"ok": True, "job": key}
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)


@router.post("/admin/api/ollama/create")
async def ollama_create(request: Request):
    b = await request.json()
    if not b.get("backend") or not b.get("model"):
        return JSONResponse({"error": "backend and model required"}, status_code=400)
    if not (b.get("from") or b.get("modelfile")):
        return JSONResponse({"error": "either 'from' (base model) or a raw "
                                      "'modelfile' is required"}, status_code=400)
    try:
        key = _svc(request).ollama_admin.start_create(
            b["backend"], b["model"], from_model=b.get("from", ""),
            system=b.get("system", ""), parameters=b.get("parameters") or None,
            modelfile=b.get("modelfile", ""))
        return {"ok": True, "job": key}
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)


@router.get("/admin/api/ollama/jobs")
async def ollama_jobs(request: Request):
    """Progress of running/finished pull/create/push jobs — polled by the UI."""
    return {"jobs": _svc(request).ollama_admin.job_snapshot()}


# --------------------------------------------------------------------------- #
# Unified Host Admin (backend-type-aware): Ollama CRUD + openai-dialect       #
# read-only diagnostics (llama.cpp / Unsloth / vLLM / OpenAI) behind one tab. #
# --------------------------------------------------------------------------- #

_VERSION_WAIT = 2.5


@router.get("/admin/api/host/backends")
async def host_backends(request: Request):
    """Every backend that has an admin surface, each tagged with its flavor so the
    Host Admin panel picks the right controls: Ollama flavors get full model CRUD
    (via the /admin/api/ollama/* routes); openai-dialect flavors (llamacpp /
    unsloth / vllm / openai) get read-only diagnostics (/admin/api/host/diag)."""
    svc = _svc(request)
    out = []
    # v0.181.159: the versions are asked for together, each for at most
    # _VERSION_WAIT seconds, and remembered for a minute. They were asked one
    # after another with no limit, so one slow host (or every host, just after a
    # restart) held the whole page.
    import time as _t
    cache = getattr(svc, "_host_versions", None)
    if cache is None:
        cache = svc._host_versions = {}

    async def version_of(name: str, probe) -> str:
        hit = cache.get(name)
        if hit and _t.monotonic() - hit[0] < 60:
            return hit[1]
        try:
            v = await asyncio.wait_for(probe(), _VERSION_WAIT) or ""
        except Exception:                                         # noqa: BLE001
            v = (hit[1] if hit else "")
        cache[name] = (_t.monotonic(), v)
        return v
    asks = []
    for b in svc.ollama_admin.backends():
        out.append({"name": b["name"], "url": b["url"], "flavor": "ollama",
                    "healthy": b["healthy"], "crud": True, "version": ""})
        asks.append((out[-1], lambda n=b["name"]: svc.ollama_admin.version(n)))
    for b in svc.openai_admin.backends():
        st = getattr(svc.pool, "backends", {}).get(b["name"])
        probe = getattr(getattr(st, "protocol", None), "server_version", None)
        out.append({"name": b["name"], "url": b["url"], "flavor": b["flavor"],
                    "healthy": b["healthy"], "crud": False, "version": ""})
        if probe and b["healthy"]:
            asks.append((out[-1], probe))
    for (row, _), v in zip(asks, await asyncio.gather(*(version_of(r["name"], p) for r, p in asks))):
        row["version"] = v
    for s in getattr(svc.pool, "backends", {}).values():
        if s.config.type == "anthropic-compatible":
            out.append({"name": s.config.name, "url": s.config.url, "flavor": "meridian",
                        "healthy": getattr(s, "healthy", False), "crud": False, "version": ""})
    out.sort(key=lambda b: b["name"])
    return {"backends": out, "jobs": svc.ollama_admin.job_snapshot()}


# --------------------------------------------------------------------------- #
# Foundry Client tab: downloads, connected clients, install guide (v0.139.0). #
# Same posture as the rest of the dashboard: open on the internal network,    #
# covered by client_auth.protect_admin when on. Downloads are links to the    #
# public GitHub release matching the running version — the router serves no   #
# binaries and holds no GitHub credentials (client_guide.py docstring).       #
# --------------------------------------------------------------------------- #

@router.get("/admin/api/client/install")
async def client_install(request: Request, refresh: int = 0):
    """The running router version, whether its installers are downloadable
    (release state: available / no_assets / untagged / unreachable, with the
    latest release as a labeled fallback), and every heart-beating Foundry
    Client with its version compared against the router's."""
    from ..client_guide import install_status
    return await install_status(_svc(request), __version__, refresh=bool(refresh))


@router.get("/admin/api/client/guide")
async def client_install_guide(request: Request):
    """The install guide rendered from docs/CLIENT_MANAGER.md (one source of
    truth; client_guide.py extracts and renders the install sections)."""
    from ..client_guide import guide_html
    return guide_html()


@router.post("/admin/api/host/control")
async def host_control(request: Request):
    """Load or unload a model from Host Admin: `{backend, action: "unload" | "load",
    model?, force?}`. Ollama unloads the named model; the Strata gateway loads or
    unloads its one model. Servers without such an endpoint are refused."""
    from ..errors import describe_exception
    svc = _svc(request)
    body = await request.json()
    backend, action = str(body.get("backend") or ""), str(body.get("action") or "")
    st = getattr(svc.pool, "backends", {}).get(backend)
    if st is None:
        return JSONResponse({"error": f"unknown backend {backend!r}"}, status_code=400)
    try:
        if st.config.type == "ollama":
            if action != "unload" or not body.get("model"):
                return JSONResponse({"error": "Ollama: action must be unload, with a model"}, status_code=400)
            return {"ok": True, **await svc.ollama_admin.unload(backend, str(body["model"]))}
        return {"ok": True, **await svc.openai_admin.control(backend, action, bool(body.get("force")))}
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    except Exception as e:                                        # noqa: BLE001
        return JSONResponse({"error": describe_exception(e)}, status_code=502)


@router.get("/admin/api/recall")
async def recall_status(request: Request):
    """The recall index: how much passed work is in it, and the last build."""
    from .. import recall
    return await asyncio.to_thread(recall.status, _svc(request))


@router.post("/admin/api/recall/build")
async def recall_build(request: Request):
    """Index the passed work that is not in yet (a background task on the
    router's own loop). `{"stop": true}` asks the running build to stop."""
    from .. import recall
    svc = _svc(request)
    body = {}
    try:
        body = await request.json()
    except Exception:                                             # noqa: BLE001
        pass
    if body.get("stop"):
        return {"ok": True, **recall.stop()}
    return {"ok": True, **recall.start(svc)}


@router.post("/admin/api/recall/search")
async def recall_search(request: Request):
    """Search the index by hand: what was asked before, and what was done."""
    from .. import recall
    svc = _svc(request)
    body = await request.json()
    hits = await recall.search(svc, str(body.get("query") or ""),
                               top_k=int(body.get("top_k") or 0),
                               min_similarity=body.get("min_similarity"),
                               tags=[t for t in (body.get("tags") or []) if t],
                               whose=recall.EVERYONE)
    return {"ok": True, "hits": hits,
            "note": "" if hits else "nothing similar enough in the index (is it built, and is "
                                    "the embedding endpoint up?)"}


@router.post("/admin/api/recall/clear")
async def recall_clear(request: Request):
    from .. import recall
    svc = _svc(request)
    n = await asyncio.to_thread(recall.clear, svc)
    svc.db.log_event("info", "recall", f"recall index cleared ({n} entries removed)")
    return {"ok": True, "removed": n}


@router.post("/admin/api/config/recall")
async def set_recall(request: Request):
    """Recall settings. Live: recall.py reads the config per request."""
    from ..config import RecallConfig
    from ..errors import describe_exception
    svc = _svc(request)
    body = await request.json()
    allowed = {"enabled", "tiers", "top_k", "min_similarity", "relative_floor",
               "max_chars", "max_entries", "rebuild_hours", "hybrid"}
    updates = {k: v for k, v in body.items() if k in allowed}
    try:
        RecallConfig(**{**svc.config_store.config.recall.model_dump(), **updates})

        def mutate(raw):
            raw.setdefault("recall", {}).update(updates)
        cfg = svc.config_store.save(mutate)
    except Exception as e:                                        # noqa: BLE001
        return JSONResponse({"error": describe_exception(e)}, status_code=400)
    svc.db.log_event("info", "admin",
                     f"recall changed: {'on' if cfg.recall.enabled else 'off'}, "
                     f"top {cfg.recall.top_k} at {cfg.recall.min_similarity:.0%} similarity")
    return {"ok": True, "recall": cfg.recall.model_dump()}


@router.get("/admin/api/lessons")
async def lessons_view(request: Request, state: str = ""):
    """The lessons: what is waiting for you, what is approved, what you rejected."""
    from .. import lessons
    svc = _svc(request)
    return {**await asyncio.to_thread(lessons.status, svc),
            "lessons": await asyncio.to_thread(lessons.lessons, svc.db, state, 200)}


@router.post("/admin/api/lessons/mine")
async def lessons_mine(request: Request):
    """Look through the findings for mistakes that recur (a background task).
    `{"stop": true}` asks the running pass to stop. Nothing is applied: what it
    finds waits for you."""
    from .. import lessons
    svc = _svc(request)
    body = {}
    try:
        body = await request.json()
    except Exception:                                             # noqa: BLE001
        pass
    if body.get("stop"):
        return {"ok": True, **lessons.stop()}
    return {"ok": True, **lessons.start(svc)}


@router.post("/admin/api/lessons/draft")
async def lessons_draft(request: Request):
    """Ask a model to word one lesson's rule: {id, model}. The suggestion is
    stored beside the rule, never as the rule."""
    from .. import lessons
    svc = _svc(request)
    body = await request.json()
    return await lessons.draft(svc, int(body.get("id") or 0), str(body.get("model") or ""))


@router.post("/admin/api/lessons/decide")
async def lessons_decide(request: Request):
    """Your decision on one lesson: {id, state: active|rejected|proposed, rule}.
    A rule only goes into a prompt once you have approved its wording."""
    from .. import lessons
    svc = _svc(request)
    body = await request.json()
    who = "operator"
    try:
        if str(body.get("state")) == "forget":
            return {"ok": True, "removed": lessons.forget(svc, int(body.get("id") or 0))}
        return lessons.decide(svc, int(body.get("id") or 0), str(body.get("state") or ""),
                              str(body.get("rule") or ""), who,
                              None if body.get("scope") is None else str(body["scope"]))
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)


@router.post("/admin/api/config/evals")
async def set_evals(request: Request):
    """Eval settings. Live: the harness reads the timeout once per run."""
    from ..config import EvalsConfig
    from ..errors import describe_exception
    svc = _svc(request)
    body = await request.json()
    # a key missing here is a control the page draws, sends and silently
    # loses: the POST filter is the second place every eval setting lives
    allowed = {"per_prompt_timeout", "keep_answer_chars"}
    updates = {k: v for k, v in body.items() if k in allowed}
    try:
        EvalsConfig(**{**svc.config_store.config.evals.model_dump(), **updates})

        def mutate(raw):
            raw.setdefault("evals", {}).update(updates)

        # save, not mutate: ConfigStore never had a mutate, so this route
        # answered 400 to every save until v0.181.283
        svc.config_store.save(mutate)
    except Exception as e:
        return JSONResponse({"error": describe_exception(e)}, status_code=400)
    return {"ok": True, "evals": svc.config_store.config.evals.model_dump()}


@router.post("/admin/api/config/lessons")
async def set_lessons(request: Request):
    """Lessons settings. Live: lessons.py reads the config per request."""
    from ..config import LessonsConfig
    from ..errors import describe_exception
    svc = _svc(request)
    body = await request.json()
    allowed = {"enabled", "min_seen", "min_tasks", "cluster_similarity", "max_findings",
               "max_chars", "mine_hours", "draft_model"}
    updates = {k: v for k, v in body.items() if k in allowed}
    try:
        LessonsConfig(**{**svc.config_store.config.lessons.model_dump(), **updates})

        def mutate(raw):
            raw.setdefault("lessons", {}).update(updates)
        cfg = svc.config_store.save(mutate)
    except Exception as e:                                        # noqa: BLE001
        return JSONResponse({"error": describe_exception(e)}, status_code=400)
    svc.db.log_event("info", "admin",
                     f"lessons changed: {'on' if cfg.lessons.enabled else 'off'}, "
                     f"a mistake counts after {cfg.lessons.min_seen} findings in "
                     f"{cfg.lessons.min_tasks} task(s)")
    return {"ok": True, "lessons": cfg.lessons.model_dump()}


@router.post("/admin/api/code-checks")
async def code_checks_set(request: Request):
    """Code checks: on/off, how many fixes a model may be asked for, and the rules
    (code_checks.py). `{"test": {...rule..., "code": "..."}}` runs one rule on a
    snippet instead, so a rule can be tried before it is saved."""
    from .. import code_checks
    from ..config import CodeChecksConfig
    from ..errors import describe_exception
    svc = _svc(request)
    body = await request.json()
    if isinstance(body, dict) and isinstance(body.get("test"), dict):
        rule = dict(body["test"])
        code = str(rule.pop("code", "") or "")
        lang = str(rule.pop("language", "") or "") or (rule.get("languages") or [""])[0]
        try:
            reason = await code_checks.run_one(rule, code, str(lang))
        except code_checks.Unavailable as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:                                    # noqa: BLE001
            return {"ok": False, "error": describe_exception(e)}
        return {"ok": True, "passed": not reason, "reason": reason}
    new = {"enabled": bool(body.get("enabled")),
           "max_fixes": body.get("max_fixes", 1),
           "skip_gated_tasks": bool(body.get("skip_gated_tasks")),
           "rules": [r for r in (body.get("rules") or []) if isinstance(r, dict)]}
    try:
        CodeChecksConfig(**new)

        def mutate(raw):
            raw["code_checks"] = new
        svc.config_store.save(mutate)
    except Exception as e:                                        # noqa: BLE001
        return JSONResponse({"error": describe_exception(e)}, status_code=400)
    svc.db.log_event("info", "admin", f"code checks changed: {'on' if new['enabled'] else 'off'}, "
                                      f"{len(new['rules'])} rule(s)")
    return {"ok": True}


@router.post("/admin/api/a2a")
async def a2a_set(request: Request):
    """A2A settings: serving (on/off, default persona, further personas, public
    address) and the remote agents helpers may use. A token that comes back as
    the masked echo keeps the stored one. `{"test": "<agent name>"}` instead
    fetches that agent's card and reports what it found."""
    from .. import a2a
    from ..config import A2AConfig
    from ..errors import describe_exception
    svc = _svc(request)
    body = await request.json()
    cur = svc.config_store.config.a2a
    if isinstance(body, dict) and body.get("test"):
        agent = a2a.find_agent(cur.agents, body["test"])
        if agent is None:
            return {"ok": False, "error": f"no enabled agent named {body['test']!r} is saved"}
        try:
            card = await a2a.fetch_card(svc.http, agent)
            url, ver = a2a.endpoint(card)
        except Exception as e:                                    # noqa: BLE001
            return {"ok": False, "error": describe_exception(e)}
        return {"ok": True, "name": card.get("name") or "", "description": card.get("description") or "",
                "version": card.get("version") or "", "endpoint": url, "protocol": ver,
                "skills": [s.get("name") or s.get("id") for s in card.get("skills") or [] if isinstance(s, dict)]}
    # the RAW tokens (a ${VAR} reference stays a reference), v0.181.294
    stored = {str(a.get("name") or "").lower(): a.get("token")
              for a in ((svc.config_store.raw.get("a2a") or {}).get("agents") or [])
              if isinstance(a, dict)}
    new = {"serve": bool(body.get("serve")),
           "default_persona": str(body.get("default_persona") or "").strip() or cur.default_persona,
           "personas": [str(x).strip() for x in body.get("personas") or [] if str(x).strip()][:50],
           "public_url": str(body.get("public_url") or "").strip()[:300], "agents": []}
    seen = set()
    for a in body.get("agents") or []:
        if not isinstance(a, dict) or not str(a.get("name") or "").strip():
            continue
        a = dict(a)
        a["name"] = str(a["name"]).strip()
        if a["name"].lower() in seen:
            return JSONResponse({"error": f"the agent {a['name']!r} is listed twice"}, status_code=400)
        seen.add(a["name"].lower())
        if not str(a.get("url") or "").strip().lower().startswith(("http://", "https://")):
            return JSONResponse({"error": f"agent {a['name']!r}: the address must start with http:// or https://"},
                                status_code=400)
        tok = a.get("token")
        if tok is None or _is_masked(tok):
            a["token"] = stored.get(a["name"].lower()) or ""
        new["agents"].append(a)
    try:
        A2AConfig(**new)

        def mutate(raw):
            raw["a2a"] = new
        svc.config_store.save(mutate)
    except Exception as e:                                        # noqa: BLE001
        return JSONResponse({"error": describe_exception(e)}, status_code=400)
    svc.db.log_event("info", "admin", f"A2A settings changed: serving {'on' if new['serve'] else 'off'}, "
                                      f"{len(new['agents'])} remote agent(s)")
    return {"ok": True}


@router.get("/admin/api/host/traffic")
async def host_traffic_view(request: Request, backend: str, hours: int = 24):
    """What the router itself sent to this backend (any kind): calls, tokens and
    speed over the last `hours`, per hour, and the models used. From the
    performance history; nothing is asked of the backend."""
    import asyncio

    from .. import host_traffic
    from ..errors import describe_exception
    svc = _svc(request)
    try:
        return {"ok": True, "traffic": await asyncio.to_thread(host_traffic.traffic, svc.db, backend, hours)}
    except Exception as e:                                        # noqa: BLE001
        return {"ok": False, "error": describe_exception(e)}


@router.get("/admin/api/host/diag")
async def host_diag(request: Request, backend: str):
    """Read-only diagnostics for an openai-dialect backend (llama.cpp / Unsloth /
    vLLM / OpenAI). Each probe is individually guarded, so a partial report comes
    back even when some endpoints are unimplemented or the host is half-up."""
    from ..errors import describe_exception
    svc = _svc(request)
    st = getattr(svc.pool, "backends", {}).get(backend)
    if st is not None and st.config.type == "anthropic-compatible":
        # Meridian: its own /health + /metrics view (the Live tab's), plus models.
        try:
            m = await st.protocol.server_metrics() or {}
        except Exception as e:                                     # noqa: BLE001
            m = {"metrics_ok": False, "metrics_error": describe_exception(e)}
        return {"ok": True, "report": {
            "backend": backend, "flavor": "meridian", "url": st.config.url,
            "models": {"ok": True, "models": sorted(st.models)},
            "metrics": {"ok": bool(m.get("metrics_ok")), "summary": m,
                        "error": m.get("metrics_error") or ""}}}
    try:
        return {"ok": True, "report": await svc.openai_admin.diagnostics(backend)}
    except Exception as e:
        return {"ok": False, "error": describe_exception(e)}


# --------------------------------------------------------------------------- #
# OpenRouter (v0.181.288): its catalog, the account, the models its backend   #
# serves.                                                                     #
# --------------------------------------------------------------------------- #

@router.get("/admin/api/openrouter/catalog")
async def openrouter_catalog(request: Request):
    from .. import openrouter
    svc = _svc(request)
    out = openrouter.catalog(svc)
    out["poll_hours"] = svc.config_store.config.registry.openrouter_poll_hours   # v0.181.295
    return out


@router.post("/admin/api/openrouter/refresh")
async def openrouter_refresh(request: Request):
    from .. import openrouter
    return await openrouter.refresh(_svc(request))


@router.get("/admin/api/openrouter/account")
async def openrouter_account(request: Request, backend: str = ""):
    from .. import openrouter
    return await openrouter.account(_svc(request), backend)


@router.post("/admin/api/openrouter/pick")
async def openrouter_pick(request: Request):
    """{backend, add: [model ids], remove: [model ids]}"""
    from .. import openrouter
    b = await request.json()
    try:
        return await openrouter.pick(_svc(request), str(b.get("backend") or ""),
                                     list(b.get("add") or []), list(b.get("remove") or []))
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)


@router.post("/admin/api/openrouter/backend")
async def openrouter_add_backend(request: Request):
    """Add the OpenRouter backend ({name}, default "openrouter"), key from
    provider keys as ${OPENROUTER_API_KEY}, nothing picked."""
    from .. import openrouter
    b = await request.json()
    try:
        return await openrouter.add_backend(_svc(request), str(b.get("name") or "openrouter"))
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
