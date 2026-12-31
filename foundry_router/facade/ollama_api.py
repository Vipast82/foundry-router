"""Ollama-compatible API facade (design doc §4.1).

Implements the subset of Ollama's API clients actually use:
  POST /api/chat        — primary endpoint, streaming + non-streaming
  GET  /api/tags        — advertises enabled personas as installed models
  POST /api/generate    — legacy completion endpoint
  GET  /  /api/version  — connect-time health pings
  POST /api/show, GET /api/ps — stubs some clients call

Pure translation: Ollama request in -> Agent Brain events out -> Ollama-format
stream back. Routing decisions all live behind AgentRunner.

A request is served in one of four modes:
  agent       persona selected, no client-side tools -> full routing agent
  direct      persona selected, client sent its own `tools` (Kilo/Cline) ->
              one model is chosen by static policy and the tools are forwarded
              verbatim, because the routing agent can't hold two tool-calling
              conversations in one (DESIGN DECISION, see note below)
  passthrough model name matches a raw backend model -> forwarded untouched
  fallback    brain unreachable mid-agent-mode -> static rule (§4.2)
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse

from .. import client_gap, walltime
from .. import __version__
from .. import client_compaction, context_guard, keepalive, request_context, telemetry
from ..brain import prompts
from ..brain.agent import RequestContext, takes_pictures
from ..brain.fallback import guess_category, pick_fallback_model
from ..brain.user_intent import parse_confirmation
from ..connections import why_held
from ..guardrails import RequestGuardState
from ..pool.base import AllBackendsFailed
from ..pool.protocols import ChatResult
from ..usage import RequestLogger, account_call, logged_stream, note_subscription_failure
from . import translate as tr

log = logging.getLogger(__name__)

router = APIRouter()


def _svc(request: Request):
    return request.app.state.services


def _canonical_messages(raw: list[dict]) -> list[dict]:
    out = []
    for m in raw or []:
        role = m.get("role") or "user"
        if role == "developer":          # OpenAI's newer name for the system role
            role = "system"
        if role not in ("system", "user", "assistant", "tool"):
            role = "user"
        if role == "assistant":
            # Foundry's own status lines (keep-alive, routing notes) come back
            # as the turn's thinking / text — never feed them to a model, it
            # imitates them (fake "still working" clocks as its reasoning).
            m = dict(m)
            if m.get("thinking"):
                m["thinking"] = prompts.scrub_router_lines(m["thinking"])
            if isinstance(m.get("content"), str) and m["content"]:
                m["content"] = prompts.scrub_router_content(m["content"])
        out.append({"role": role, "content": m.get("content") or "",
                    # Ollama multimodal convention: images: ["<base64>", ...].
                    # This function is the universal entry point — dropping the
                    # field here silently blinded the whole app (found live).
                    **({"images": m["images"]} if m.get("images") else {}),
                    **({"tool_calls": m["tool_calls"]} if m.get("tool_calls") else {}),
                    **({"thinking": m["thinking"]}
                       if role == "assistant" and m.get("thinking") else {}),
                    **({"tool_call_id": m["tool_call_id"]} if m.get("tool_call_id") else {}),
                    # Ollama names the tool a result belongs to with `tool_name`
                    # (canonical `name`, which the Ollama adapter maps back).
                    **({"name": m.get("tool_name") or m.get("name")}
                       if role == "tool" and (m.get("tool_name") or m.get("name")) else {})})
    # Pair tool calls with their results (stable ids) once, at the door, so
    # every backend format sees a consistent history.
    from ..pool.protocols import pair_tool_call_ids
    return pair_tool_call_ids(out)


def _last_user_text(messages: list[dict]) -> str:
    for m in reversed(messages):
        if m["role"] == "user":
            return m["content"]
    return ""


def _not_given(name: str) -> JSONResponse:
    """v0.181.426: the running call has only what was given to it, and that cannot serve `name`."""
    from ..user_access import refusal
    return JSONResponse({"error": refusal(name), "code": "not_given", "category": "config"},
                        status_code=403)


def _model_not_found(name: str, svc) -> JSONResponse:
    from ..user_access import held
    if held():
        return _not_given(name)
    if why := why_held(svc.pool, name):           # there is one, at a paid connection that stays out
        return JSONResponse({"error": f"model '{name}' is not served now{why}",
                             "code": "route_unavailable", "category": "route"}, status_code=503)
    return JSONResponse({"error": f"model '{name}' not found"}, status_code=404)


def _client_model_denied(name: str, persona) -> "JSONResponse | None":
    """A client restricted to certain personas (clients[].personas) may use
    only those — not other personas, not raw backend model names."""
    from .. import client_auth
    cl = client_auth.current()
    if not cl.get("personas"):
        return None
    if persona is not None and client_auth.persona_allowed(persona["virtual_name"]):
        return None
    return JSONResponse({"error": f"client {cl.get('client_id')!r} may not use model "
                                  f"{name!r}", "code": "model_not_allowed", "category": "config"}, status_code=403)


def _visible_personas(svc) -> list:
    """Chat personas this client may use (image personas are media policies,
    not chat models, so they're never listed as models)."""
    from .. import client_auth
    from ..user_access import gate, persona_open
    g = gate()                             # v0.181.426: one at least of its models was given
    return [p for p in svc.personas.list(enabled_only=True)
            if client_auth.persona_allowed(p["virtual_name"])
            and (p.get("kind") or "chat") != "media" and persona_open(svc, p, g)]


def _persona_gate(persona) -> "JSONResponse | None":
    """A disabled persona is not served (Foundry's own validation runs are
    the one exception), and an image persona is not a chat model."""
    if persona is None:
        return None
    from .. import client_auth
    name = persona["virtual_name"]
    if not persona.get("enabled", 1) and not client_auth.current().get("internal"):
        return JSONResponse({"error": f"persona {name!r} is disabled. Enable it in Foundry "
                                      f"(Personas) to use it.", "code": "persona_disabled", "category": "config"},
                            status_code=403)
    if (persona.get("kind") or "chat") == "media":
        return JSONResponse({"error": f"{name!r} is an image persona: use "
                                      f"/v1/images/generations or the generate_image tool, "
                                      f"not chat.", "code": "image_persona", "category": "config"}, status_code=400)
    return None


# --------------------------------------------------------------------------- #
# Health / discovery endpoints                                                #
# --------------------------------------------------------------------------- #

@router.api_route("/", methods=["GET", "HEAD"])
async def root(request: Request):
    """Ollama's liveness probe — byte-for-byte what a real Ollama answers
    ("Ollama is running"); several clients string-match it. A browser
    (Accept: text/html) is sent to the dashboard instead."""
    if "text/html" in (request.headers.get("accept") or ""):
        from fastapi.responses import RedirectResponse
        return RedirectResponse("/ui", status_code=307)
    return PlainTextResponse("Ollama is running")


# Model management. Foundry serves personas (routing policies) and backend
# models it discovers, so there is nothing to download, copy or delete through
# the client API. /api/pull for a name Foundry already serves reports success
# (clients often "pull" before first use); everything else gets a clear Ollama-
# shaped error pointing at the dashboard, instead of a bare 404/405.
def _served_name(svc, name: str) -> bool:
    return bool(name) and (svc.personas.resolve(name) is not None
                           or svc.pool.backend_info(name) is not None)


@router.post("/api/pull")
async def pull(request: Request):
    svc = _svc(request)
    body = await request.json()
    name = body.get("model") or body.get("name") or ""
    if not _served_name(svc, name):
        return JSONResponse({"error": f"pull model manifest: '{name}' is not served by "
                                      f"Foundry Router — add it on a backend (Foundry "
                                      f"dashboard → Backends) or use a persona name"},
                            status_code=404)
    if body.get("stream", True):
        return StreamingResponse(iter([json.dumps({"status": "success"}) + "\n"]),
                                 media_type="application/x-ndjson")
    return {"status": "success"}


@router.post("/api/push")
@router.post("/api/create")
@router.post("/api/copy")
@router.delete("/api/delete")
@router.post("/api/blobs/{digest}")
@router.head("/api/blobs/{digest}")
async def manage_unsupported(request: Request):
    return JSONResponse({"error": f"{request.url.path} is not available through Foundry "
                                  f"Router: it serves personas and discovered backend "
                                  f"models. Manage models in the Foundry dashboard "
                                  f"(Backends / Ollama admin) or on the backend itself."},
                        status_code=400)


@router.get("/api/version")
async def version() -> dict:
    # Answers from memory only (no pool, DB or MCP access), so it works while the
    # router is still warming up.
    # Clients gate features on Ollama's version number; we advertise one whose
    # API surface we match (do NOT bump this to our version). Foundry's own
    # version rides alongside in a separate field.
    return {"version": "0.9.0", "foundry_router": __version__}


@router.get("/api/tags")
async def tags(request: Request) -> dict:
    svc = _svc(request)
    # DESIGN DECISION (see design doc §7): /api/tags exposes only the virtual
    # persona names. Raw backend model names are still ACCEPTED by /api/chat
    # (passthrough mode) for anyone who wants to bypass routing — they're just
    # not advertised, keeping client dropdowns policy-only.
    # Exception: embedding models are listed under their real names (audit C4)
    # — personas are chat policies, and embedder pickers (AnythingLLM, Open
    # WebUI) read this list. /api/embed takes exactly these names.
    return {"models": [tr.persona_tag_entry(p) for p in _visible_personas(svc)]
            + [_embedding_tag_entry(svc, m) for m in embedding_models(svc)]}


def embedding_models(svc) -> list[str]:
    """Reachable, enabled embedding-only models (registry `embedding` flag or
    capability, or an unmistakable embedding name), sorted. Empty when
    server.list_embedding_models is off."""
    from ..registry.tagging import is_embedding_name
    try:
        if not svc.config_store.config.server.list_embedding_models:
            return []
    except AttributeError:
        pass
    out = []
    for mid in sorted(svc.pool.available_models()):
        meta = svc.registry.get(mid) or {}
        if meta.get("enabled") is not None and not meta.get("enabled"):
            continue
        if (meta.get("embedding") or "embedding" in _jl_list(meta.get("capabilities"))
                or is_embedding_name(mid)):
            out.append(mid)
    return out


def _embedding_tag_entry(svc, model_id: str) -> dict:
    info = svc.pool.backend_info(model_id) or {}
    family = info.get("flavor") or info.get("type") or "embedding"
    return {"name": model_id, "model": model_id,
            "modified_at": tr.now_iso(), "size": 0,
            "digest": hashlib.sha256(model_id.encode()).hexdigest(),
            "details": {"parent_model": "", "format": "", "family": family,
                        "families": [family], "parameter_size": "",
                        "quantization_level": ""},
            "capabilities": ["embedding"]}


@router.get("/api/ps")
async def ps(request: Request) -> dict:
    """Models resident on the backends right now, in Ollama's /api/ps shape
    (name/model/size/size_vram/expires_at/context_length/details). These are
    the RAW backend models — the thing actually occupying VRAM — so clients
    that show "running models" (Open WebUI) see the real fleet state. Backends
    that report no VRAM bytes (llama.cpp / vLLM) show size_vram 0."""
    svc = _svc(request)
    try:
        detail = await svc.pool.loaded_models_detail()
    except Exception:
        detail = []
    from ..user_access import held
    if held():                             # v0.181.426: only what was given
        mine = svc.pool.available_models()
        detail = [{**d, "backend": ""} for d in detail if d.get("model") in mine]
    out = []
    for d in detail:
        name = d.get("model")
        if not name:
            continue
        out.append({"name": name, "model": name,
                    "size": int(d.get("size") or d.get("size_vram") or 0),
                    "digest": d.get("digest") or "",
                    "details": d.get("details") or {},
                    "expires_at": d.get("expires_at") or "",
                    "size_vram": int(d.get("size_vram") or 0),
                    "context_length": int(d.get("context") or 0),
                    "backend": d.get("backend") or ""})
    return {"models": out}


def _embed_inputs(v) -> list[str]:
    if isinstance(v, str):
        return [v]
    if isinstance(v, list):
        return [x if isinstance(x, str) else json.dumps(x) for x in v]
    return []


def _resolve_embed_model(svc, model: str) -> str:
    """v0.181.122: an embedding model asked for without its tag ("nomic-embed-text")
    resolves to the served one ("nomic-embed-text:latest"), as Ollama itself does.
    The exact name always wins; nothing else is guessed."""
    if not model or svc.pool.backend_info(model) is not None:
        return model
    try:
        served = list(svc.pool.available_models())
    except Exception:                                             # noqa: BLE001
        return model
    if ":" not in model:
        if model + ":latest" in served:
            return model + ":latest"
        same = sorted(m for m in served if str(m).split(":")[0] == model)
        if len(same) == 1:
            return same[0]
    return model


async def _do_embed(svc, body: dict, inputs: list[str]):
    """Shared by /api/embed and /api/embeddings: route to the backend serving
    the (raw) embedding model with the same failover as chat. Personas are
    chat policies, not embedders, so only real backend model names resolve."""
    from ..usage import RequestLogger
    model = _resolve_embed_model(svc, body.get("model") or "")
    if svc.pool.backend_info(model) is None:
        return None, _model_not_found(model, svc)
    from ..client_auth import persona_allowed
    from ..request_context import data_scope
    if data_scope() == "?nokey" and not persona_allowed(model):
        # v0.181.371: a call without a key gets what is named for it, also here
        return None, JSONResponse({"error": f"without a client key the embedding model {model} is "
                                   "not allowed here: send a key, or an admin names the model "
                                   "under Access -> Users, beside the personas"},
                                  status_code=403)
    logger = RequestLogger(svc.db, "", model, "embed",
                           (inputs[0] if inputs else "")[:200])
    t0 = time.monotonic_ns()
    try:
        res, backend = await svc.pool.embed(
            model, inputs, options=body.get("options") or None,
            keep_alive=body.get("keep_alive"), truncate=body.get("truncate"),
            dimensions=body.get("dimensions"))
    except AllBackendsFailed as e:
        logger.finish("error", str(e))
        return None, JSONResponse({"error": str(e)}, status_code=502)
    logger.record_model_call(model, backend, res.get("prompt_eval_count") or 0, 0, 0.0)
    logger.finish("ok")
    res["total_duration"] = res.get("total_duration") or (time.monotonic_ns() - t0)
    return res, None


@router.post("/api/embed")
async def embed(request: Request):
    """Ollama /api/embed — `input` is a string or a list; returns
    {"model", "embeddings", "total_duration", "load_duration", "prompt_eval_count"}.
    Works against Ollama, llama.cpp (--embeddings) and vLLM embedding models."""
    svc = _svc(request)
    body = await request.json()
    res, err = await _do_embed(svc, body, _embed_inputs(body.get("input")))
    if err is not None:
        return err
    return {"model": body.get("model"), "embeddings": res["embeddings"],
            "total_duration": res["total_duration"],
            "load_duration": res.get("load_duration") or 0,
            "prompt_eval_count": res.get("prompt_eval_count") or 0}


@router.post("/api/embeddings")
async def embeddings_legacy(request: Request):
    """Ollama's legacy single-prompt endpoint: {"prompt"} -> {"embedding"}."""
    svc = _svc(request)
    body = await request.json()
    res, err = await _do_embed(svc, body, _embed_inputs(body.get("prompt") or ""))
    if err is not None:
        return err
    embs = res["embeddings"]
    return {"embedding": embs[0] if embs else []}


def _persona_context_length(svc, persona: dict):
    """Report the context length for a virtual persona.

    Priority order (highest wins):
      1. ``context_window`` override on the persona (admin-set in the web UI,
         pins a fixed value regardless of backend discovery) — lets operators
         tell clients
         "this persona can absorb up to N tokens" even when workers vary in
         size (found live: a Foundry persona reported 2048 because one tiny
         fallback worker had that window; the real workers held 32K-128K).
      2. The **maximum** known context_length among routable candidates —
         AnythingLLM / Open WebUI size their token budget from /api/show, so
         reporting the largest available window lets long-context work (RAG,
         document analysis) actually use it instead of being bottlenecked by
         the smallest worker that happens to be healthy.

    Why MAX not MIN: MIN was a "safe floor" in v1 but it punished operators
    running heterogeneous workers — a single small model capped every persona's
    reported budget even though every larger worker could handle more. Foundry's
    job is to *rout* to the best available worker, so clients should know the
    ceiling they can reach, not the floor of the weakest backend.
    """
    # 1) Persona-level override (admin-set via the web UI). A 0/blank/negative
    #    value means "auto" and falls through to backend discovery.
    cw = persona.get("context_window")
    if cw:
        try:
            v = int(cw)
            if v > 0:
                return v
        except (TypeError, ValueError):
            pass

    # 2) Max context across routable candidates.
    category = persona.get("benchmark_category") or "general_chat"
    from .. import persona_list
    # (of the persona's own models, when it has a list)
    available = persona_list.keep(persona, svc.pool.available_models().keys())
    ranked = svc.registry.ranked_for_category(category, available, limit=50, per_tier=50)
    lengths = [int(r["context_length"]) for r in ranked if r.get("context_length")]
    return max(lengths) if lengths else None


# Capabilities beyond the always-on baseline that clients gate features on, and
# the order they're advertised in.
_CAP_ORDER = ["completion", "chat", "tools", "vision", "thinking", "insert"]
_EXTRA_CAPS = ("vision", "thinking", "insert")


def _persona_capabilities(svc, persona: dict) -> list[str]:
    """Capabilities to advertise on /api/show: the baseline (completion/chat/
    tools) plus any of vision/thinking/insert that a REACHABLE model declares —
    honoring the persona's model_allowlist. Foundry steers each request to a
    capable worker (e.g. images -> a vision model), so the persona exposes the
    union its fleet can reach. Vision is also honored from the legacy 'vision'
    tag for models tagged before capability auto-probing existed."""
    import json as _json

    def _jl(v):
        try:
            out = _json.loads(v or "[]")
            return out if isinstance(out, list) else []
        except (_json.JSONDecodeError, TypeError):
            return []

    caps = {"completion", "chat", "tools"}
    from .. import persona_list
    # what the persona's own models can do (its allow-list, or its pinned route; every
    # reachable model for a persona with neither)
    for mid in persona_list.keep(persona, svc.pool.available_models()):
        meta = svc.registry.get(mid) or {}
        mcaps = _jl(meta.get("capabilities"))
        caps.update(c for c in _EXTRA_CAPS if c in mcaps)
        if takes_pictures(meta):                      # the probe's word, or the tag
            caps.add("vision")
        if _model_thinks(svc, mid, meta):
            caps.add("thinking")
    return [c for c in _CAP_ORDER if c in caps]


def _model_thinks(svc, model_id: str, meta: dict) -> bool:
    """Whether Foundry would really send a thinking control to this model —
    the same check dispatch makes (thinking.supports_thinking). Registry
    capabilities alone miss llama.cpp / vLLM / Claude models: those servers
    don't declare `thinking`, so a reasoning model (Strata, qwen3) hid the
    client's Think toggle (audit C2)."""
    info = (getattr(svc.pool, "backend_info", None) or (lambda _m: None))(model_id) or {}
    from .. import thinking
    return thinking.supports_thinking(model_id, (meta or {}).get("capabilities"),
                                      info.get("type") or "")


async def _raw_show(svc, name: str):
    """/api/show for a RAW backend model (passthrough by name): an Ollama
    backend's own /api/show is proxied verbatim; for llama.cpp / vLLM /
    Claude a minimal Ollama-shaped answer is built from the registry (context
    length + capabilities), so clients sizing their token budget still work."""
    info = svc.pool.backend_info(name)
    if info is None:
        return None
    if info.get("type") == "ollama":
        try:
            r = await svc.http.post(f"{info['url'].rstrip('/')}/api/show",
                                    json={"model": name}, timeout=15)
            if r.status_code < 400:
                return r.json()
        except Exception:
            pass
    meta = svc.registry.get(name) or {}
    try:
        caps = json.loads(meta.get("capabilities") or "[]") or []
    except (TypeError, ValueError):
        caps = []
    if name in embedding_models(svc):
        caps = ["embedding"]         # not a chat model: no completion/tools
    arch = info.get("flavor") or info.get("type") or "remote"
    model_info: dict = {"general.architecture": arch}
    if meta.get("context_length"):
        model_info["general.context_length"] = int(meta["context_length"])
        model_info[f"{arch}.context_length"] = int(meta["context_length"])
    from ..user_access import plain
    return {"modelfile": plain(f"# served by backend {info.get('name')} ({arch})") + "\n",
            "parameters": "", "template": "{{ .Prompt }}",
            "details": {"parent_model": "", "format": "", "family": arch,
                        "families": [arch], "parameter_size": "",
                        "quantization_level": ""},
            "model_info": model_info,
            "capabilities": (caps if caps == ["embedding"]
                             else sorted(set(caps) | {"completion", "tools"}))}


def persona_meta(svc, persona: dict) -> dict:
    """What a client should assume about a persona: the context window it can
    really use, the output cap, and what it accepts.

    Strict personas report the EFFECTIVE limits of their route: the lowest of
    the persona's context_window and the known window of EVERY model in its
    ordered chain (a fallback pin can serve any request, so the client must
    fit the smallest), and the persona's max output capped by that. A model
    with no known window doesn't lower it; `limit_sources` says which value
    set the cap and which pins are unknown or unreachable. Flexible personas
    keep the existing behaviour (the persona override, else the largest
    routable window), since they can be served by different models."""
    strict = is_strict(persona)
    declared = [str(c) for c in _jl_list(persona.get("capabilities"))]
    served = None
    if strict:
        cands = strict_candidates(svc, persona)
        allow = _jl_list(persona.get("model_allowlist"))
        served = cands[0] if cands else (str(allow[0]) if allow else None)

    def _int(v):
        try:
            v = int(v)
            return v if v > 0 else None
        except (TypeError, ValueError):
            return None

    model_meta = (svc.registry.get(served) or {}) if served else {}
    sources: dict = {}
    if strict:
        ctx, sources = strict_context(svc, persona, _int)
    else:
        ctx = _persona_context_length(svc, persona)
    out = _int(persona.get("max_output_tokens"))
    if out and ctx:
        out = min(out, ctx)
    caps = _persona_capabilities(svc, persona)
    if strict:
        mcaps = set(_jl_list(model_meta.get("capabilities"))) | (
            {"vision"} if takes_pictures(model_meta) else set())
        caps = ["completion", "chat"]
        if "tools" in declared or not declared:
            caps.append("tools")
        # vision only when the persona declares image input (or declares
        # nothing and its model is known to see images)
        if "image_input" in declared or (not declared and "vision" in mcaps):
            caps.append("vision")
        if "thinking" in mcaps or (served and _model_thinks(svc, served, model_meta)):
            caps.append("thinking")
    validation = {}
    try:
        validation = json.loads(persona.get("validation") or "{}") or {}
    except (TypeError, ValueError):
        pass
    return {"context_length": ctx, "max_output_tokens": out, "capabilities": caps,
            "input_modalities": ["text", "image"] if "vision" in caps else ["text"],
            "strict": strict, "served_model": served,
            "backend": (persona.get("backend") or None),
            "validation": validation.get("status"), "limit_sources": sources}


def _failover_event(svc, asked: str, failed: str, why: str, nxt: str) -> None:
    """One line in the event log when a model did not answer and the next one is asked
    (v0.181.389). A model that REFUSED the request (HTTP 400, 413, 422: something in
    what was sent) is said as that, since the same request will be refused again; before, the
    next model answered and only the request's own record showed it."""
    try:
        from ..pool.internal import refused_request
        refused = refused_request(why)
        svc.db.log_event(
            "warning", "routing",
            f"{asked}: {failed} " + ("refused the request" if refused else "did not answer")
            + f"; {nxt} is asked instead",
            detail=str(why or "")[:600])
    except Exception:                                             # noqa: BLE001 (never the request)
        pass


def strict_chain(persona) -> list[str]:
    """A strict persona's whole ordered chain (pins that are allowlisted, then
    the rest of the allowlist), reachable or not."""
    allow = [str(a) for a in _jl_list((persona or {}).get("model_allowlist"))]
    pins = [str(p) for p in _jl_list((persona or {}).get("pinned_models"))]
    return [p for p in pins if p in allow] + [a for a in allow if a not in pins]


def strict_context(svc, persona, _int) -> tuple:
    """(effective context, sources) for a strict persona: min of the
    declaration and every chain model's known window."""
    declared = _int(persona.get("context_window"))
    windows = []
    unknown = []
    for m in strict_chain(persona):
        meta = svc.registry.get(m) or {}
        w = _int(meta.get("context_length"))
        (windows.append((w, m)) if w else unknown.append(m))
    cands = ([(declared, "persona declaration")] if declared else []) +         [(w, f"model window of {m} (registry)") for w, m in windows]
    ctx, by = min(cands, key=lambda c: (c[0], c[1] != "persona declaration")) if cands         else (None, "none known")
    reachable = set(strict_candidates(svc, persona))
    return ctx, {"context": by, "declared": declared,
                 "model_windows": {m: w for w, m in windows}, "unknown_windows": unknown,
                 "unreachable_pins": [m for m in strict_chain(persona) if m not in reachable
                                      and not any(str(r).split(":")[0] == m.split(":")[0]
                                                  for r in reachable)]}


def openai_model_entry(svc, persona: dict, created: int) -> dict:
    """/v1/models entry with the metadata coding clients size themselves from
    (OpenRouter-style top_provider/architecture plus plain aliases). Extra
    fields are ignored by clients that don't know them."""
    m = persona_meta(svc, persona)
    entry = {"id": persona["virtual_name"], "object": "model", "created": created,
             "owned_by": "foundry-router"}
    if m["context_length"]:
        entry["context_length"] = entry["context_window"] = m["context_length"]
    if m["max_output_tokens"]:
        entry["max_output_tokens"] = m["max_output_tokens"]
    if m["context_length"] or m["max_output_tokens"]:
        entry["top_provider"] = {k: v for k, v in (
            ("context_length", m["context_length"]),
            ("max_completion_tokens", m["max_output_tokens"])) if v}
    entry["architecture"] = {"input_modalities": m["input_modalities"],
                             "output_modalities": ["text"]}
    entry["capabilities"] = {"tools": "tools" in m["capabilities"],
                             "vision": "vision" in m["capabilities"],
                             "reasoning": "thinking" in m["capabilities"]}
    # v0.181.278: a display name (Open WebUI reads id and name) and OpenRouter-style
    # supported_parameters (OpenCode 2.x and others size their requests from it)
    entry["name"] = persona.get("display_name") or persona["virtual_name"]
    params = ["max_tokens", "max_completion_tokens", "temperature", "top_p", "stop", "seed",
              "response_format", "structured_outputs"]
    if "tools" in m["capabilities"]:
        params += ["tools", "tool_choice", "parallel_tool_calls"]
    if "thinking" in m["capabilities"]:
        params += ["reasoning", "include_reasoning", "reasoning_effort"]
    entry["supported_parameters"] = params
    entry["foundry"] = {k: v for k, v in (
        ("description", persona.get("description") or None),
        ("routing", "strict" if m["strict"] else "flexible"),
        ("served_model", m["served_model"]), ("backend", m["backend"]),
        ("validation", m["validation"])) if v}
    return entry


@router.post("/api/show")
async def show(request: Request) -> JSONResponse:
    svc = _svc(request)
    body = await request.json()
    name = body.get("model") or body.get("name") or ""
    persona = svc.personas.resolve(name)
    if persona is None:
        raw = await _raw_show(svc, name)
        return JSONResponse(raw) if raw is not None else _model_not_found(name, svc)
    from ..user_access import persona_open
    if not persona_open(svc, persona):
        return _not_given(persona["virtual_name"])
    meta = persona_meta(svc, persona)
    think = None
    if "thinking" in (meta.get("capabilities") or []):
        # the levels the served model takes; a flexible persona maps any level itself
        from .. import thinking as _th
        served = meta.get("served_model") or ""
        levels = []
        if served:
            mm = svc.registry.get(served) or {}
            btype = (svc.pool.backend_info(served) or {}).get("type", "")
            levels = _th.supported_levels(served, mm.get("capabilities"), btype)
        think = tr.thinking_block(levels or ["off", "low", "medium", "high"],
                                  _th.normalize(persona.get("reasoning_effort"))
                                  if persona.get("reasoning_effort") else None)
    return JSONResponse(tr.show_response(
        persona, context_length=meta["context_length"], capabilities=meta["capabilities"],
        thinking=think))


# --------------------------------------------------------------------------- #
# /api/chat                                                                   #
# --------------------------------------------------------------------------- #

@router.post("/api/chat")
async def chat(request: Request):
    svc = _svc(request)
    from .. import request_context
    request_context.capture(request.headers)
    body = await request.json()
    if isinstance(body, dict) and body.get("stream") is False:
        # v0.181.278: a slow buffered reply keeps the connection alive (facade/buffered.py)
        from . import buffered
        return await buffered.hold_open(lambda: _chat_dispatch(svc, body), buffered.seconds(svc))
    return await _chat_dispatch(svc, body)


async def _chat_dispatch(svc, body: dict):
    """/api/chat semantics for an already-parsed body — shared with
    /api/generate, which adapts its prompt into a chat so it gets the exact
    same routing, telemetry and response stats."""
    model_name = body.get("model") or ""
    stream = body.get("stream", True)
    cap = getattr(svc, "capture", None)
    if cap is not None:
        cap.record_received(body, "ollama")     # no-op unless capture is on for this request
    client_tools = body.get("tools") or None
    messages = _canonical_messages(body.get("messages") or [])
    options = body.get("options") or None
    user_text = _last_user_text(messages)
    # Ollama structured output: "json" or a JSON schema object.
    client_format = body.get("format") or None
    # Client-set reasoning effort (Q2 passthrough): Ollama-native top-level
    # `think`, or an OpenAI-style `reasoning_effort` (top-level or in options).
    # Highest precedence when resolving the worker's think level. Logged so the
    # operator can see exactly what a client like Cline actually sends.
    client_think = body.get("think")
    if client_think is None:
        client_think = body.get("reasoning_effort") or (options or {}).get("reasoning_effort")
    # Client-sent sampling wins over the persona's sampling_options (sampling.
    # resolve_options), so log it beside the think value: a client that sends
    # e.g. temperature 0 silently replaces the persona's tuned values.
    client_sampling = {k: (options or {}).get(k) for k in
                       ("temperature", "top_p", "top_k", "min_p", "repeat_penalty",
                        "presence_penalty") if (options or {}).get(k) is not None}
    if client_think is not None or client_sampling:
        svc.db.log_event("info", "facade",
                         f"client set reasoning effort: think={client_think!r} "
                         f"model={model_name}"
                         + (f" sampling={client_sampling}" if client_sampling else ""))

    persona = svc.personas.resolve(model_name)      # a retired name -> its stand-in
    summary_req = _is_client_summary_request(messages)
    request_context.note_route(client_tools=len(client_tools or []), compaction=summary_req)
    denied = _client_model_denied(model_name, persona)
    if denied is not None:
        return denied
    gate = _persona_gate(persona)
    if gate is not None:
        return gate
    from ..user_access import persona_open
    if persona is not None and not persona_open(svc, persona):
        return _not_given(persona["virtual_name"])

    if persona is None:
        if svc.pool.backend_info(model_name) is not None:
            return await _passthrough_chat(svc, model_name, messages, client_tools,
                                           options, stream, user_text,
                                           think=(_summary_think(svc, model_name)
                                                  if summary_req else client_think),
                                           fmt=client_format,
                                           keep_alive=body.get("keep_alive"))
        return _model_not_found(model_name, svc)

    # AGENT-BACKED persona: an external agent (Hermes) answers the whole turn.
    agent_name = (persona.get("agent_backend") or "").strip()
    if agent_name and getattr(svc, "agents", None) is not None:
        refusal = _agent_backend_refusal(svc, agent_name)
        if refusal is None:
            return await _agent_backend_chat(svc, persona, agent_name, model_name,
                                             messages, stream, user_text, client_tools)
        if is_strict(persona):
            return JSONResponse({"error": f"{persona['virtual_name']}: agent "
                                          f"{agent_name!r} unavailable ({refusal}); strict "
                                          f"routing, so no model was substituted",
                                 "code": "route_unavailable"}, status_code=503)
        # Loop protection / agent down: serve the persona with its normal model
        # policy instead, and say why in the event log.
        svc.db.log_event("warning", "agents",
                         f"persona {persona['virtual_name']}: agent {agent_name!r} "
                         f"not used — {refusal}; routing to a model instead")

    # the client conversation this request belongs to: a Media_Gen job it leaves running is
    # remembered with it, and the job's webhook notice is shown here later (mg_hooks.py)
    try:
        from ..agents import conversation_key as _conv_of
        _hdrs = request_context.client_headers()
        request_context.set_conversation(_conv_of(
            body.get("messages") or messages,
            next((_hdrs[k] for k in request_context.SESSION_HEADERS if _hdrs.get(k)), "")))
    except Exception:                                             # noqa: BLE001
        log.exception("working out the conversation key failed")
    why = svc.usage_guard.refusal(persona)      # v0.181.403: before a route is chosen
    if why:
        return _usage_held(why, RequestLogger(svc.db, persona["virtual_name"], model_name,
                                              "direct", user_text))
    exec_mode = persona.get("execution_mode") or "agent"
    # v0.181.118: this request's queue class (purpose, persona, client, default), read by
    # the pool's slot gate and the ledger's stream wait
    from .. import client_auth as _ca, queue_class as _qc
    request_context.note_route(queue_class=_qc.classify(_ca.current(), persona))
    # v0.181.117: chat attachments -> media-gen references when Media_Gen is in this request's
    # tool set (media_attachments.py); the same list comes back when nothing applies
    from .. import media_attachments
    # v0.181.279: http(s) picture links reach a persona that takes image input
    try:
        messages = await media_attachments.inline_images(svc, persona, messages)
    except Exception:                                             # noqa: BLE001
        log.exception("fetching picture links for a vision model failed")
    messages = await media_attachments.apply(
        svc, persona, body.get("messages") or [], messages, client_tools,
        direct=bool(is_strict(persona) or client_tools or exec_mode == "direct"
                    or client_format is not None))
    # v0.181.249: tool servers' own usage notes (MCP instructions) where the server is set
    # to pass them and its tools are in this request's tool set (server_notes.py)
    from .. import server_notes
    messages = server_notes.apply(
        svc, persona, messages, client_tools,
        direct=bool(is_strict(persona) or client_tools or exec_mode == "direct"
                    or client_format is not None))
    # `direct` = thin proxy: pick ONE model per the persona's static policy and
    # forward the client's request verbatim. Triggered by client-supplied tools
    # (Kilo/Cline agent loops) OR by an explicit `direct` execution_mode — the
    # latter is essential for agentic clients like Cline that DON'T attach a
    # `tools` field on every turn (a plan-mode / no-tools turn would otherwise
    # fall through to the brain loop and leak its internal ask_<model> delegation
    # calls into the client, which Cline can't parse).
    # PASSTHROUGH routing: the brain is off (routing_mode=passthrough), not
    # configured, or known-down (auto mode). Don't wait on it — a persona
    # without MCP tools is served by direct dispatch (static policy pick +
    # guardrails + failover, request forwarded as-is); one WITH MCP tools
    # still runs the worker-owned tool loop, which never needed the brain.
    # Strict personas never involve the brain or the pipeline: direct only.
    if is_strict(persona):
        return await _direct_dispatch_chat(svc, persona, model_name, messages,
                                           client_tools, options, stream, user_text,
                                           client_think=client_think,
                                           client_format=client_format,
                                           client_keep_alive=body.get("keep_alive"))
    # v0.181.140 MAIN-MODEL mode: no router model. With MCP tools the first model on
    # the route owns the tool loop (agent.run_main); without them it is a plain
    # direct dispatch. A client's own tools, a structured-output request and a
    # compaction summary take the direct path below, as for every persona.
    if exec_mode == "main" and not client_tools and client_format is None and not summary_req:
        from .. import helpers as _helpers
        if _persona_has_mcp_tools(persona) or _helpers.parse(persona):
            return await _agent_chat(svc, persona, model_name, messages, stream,
                                     user_text, mode="main")
        return await _direct_dispatch_chat(svc, persona, model_name, messages,
                                           client_tools, options, stream, user_text,
                                           client_think=client_think,
                                           client_format=client_format,
                                           log_mode="main", note="main-model mode",
                                           client_keep_alive=body.get("keep_alive"))
    brain_skip = svc.brain.skip_reason() if hasattr(svc.brain, "skip_reason") else None
    if brain_skip and not client_tools and exec_mode == "agent" \
            and not _persona_has_mcp_tools(persona):
        return await _direct_dispatch_chat(svc, persona, model_name, messages,
                                           client_tools, options, stream, user_text,
                                           client_think=client_think,
                                           client_format=client_format,
                                           log_mode="passthrough", note=brain_skip,
                                           client_keep_alive=body.get("keep_alive"))

    # A client's compaction summary is a plain one-shot answer: serve it
    # directly (never through the brain loop) so thinking-off applies. So is a
    # structured-output request (response_format / format, e.g. Mealie's
    # {"text": ...} schema), in any mode: neither the brain loop nor the
    # pipeline carries the client's format, and their tools and narration don't
    # belong in a JSON answer.
    if client_tools or exec_mode in ("direct", "main") or client_format is not None \
            or (summary_req and exec_mode != "pipeline"):
        return await _direct_dispatch_chat(svc, persona, model_name, messages,
                                           client_tools, options, stream, user_text,
                                           client_think=client_think,
                                           client_format=client_format,
                                           client_keep_alive=body.get("keep_alive"))

    # Pipeline personas (Foundry-Coding) run the Prepare->Execute->Check
    # mode instead of the generic brain loop — a distinct execution mode,
    # like direct-dispatch, bookended by the paid steps.
    if exec_mode == "pipeline":
        return await _agent_chat(svc, persona, model_name, messages, stream,
                                 user_text, mode="pipeline")

    return await _agent_chat(svc, persona, model_name, messages, stream, user_text)


# ---- agent-backed personas (Hermes) ---------------------------------------------

def _agent_backend_refusal(svc, agent_name: str):
    """Why an agent-backed persona can't use its agent right now, or None."""
    caller = request_context.agent_caller()
    if caller:
        return (f"request came from agent {caller!r} (loop protection — an agent "
                f"can't be served by an agent)")
    from ..user_access import held
    if held():
        # v0.181.320 (D20), .426: an agent's own model calls cannot be held to what a user was
        # given, so a user's call is not served by an agent
        return "agents are not given to a user's keys"
    if svc.agents.get(agent_name) is None:
        return "agent is not configured or disabled"
    if svc.agents.healthy(agent_name) is False:
        return "agent is unreachable (health check failed)"
    return None


async def _agent_backend_chat(svc, persona, agent_name, model_name, messages, stream,
                              user_text, client_tools=None):
    """Forward the conversation to an external agent and relay its answer:
    content streams as content, the agent's tool activity as thinking lines,
    and one Hermes session per client conversation so it keeps its memory.
    Client tools are not forwarded — the agent runs its own tools."""
    agents = svc.agents
    logger = RequestLogger(svc.db, persona["virtual_name"], model_name, "agent", user_text)
    if client_tools:
        svc.db.log_event("info", "agents",
                         f"persona {persona['virtual_name']}: {len(client_tools)} client "
                         f"tool(s) not forwarded — agent {agent_name} uses its own tools")
    session_key = ""
    a = agents.get(agent_name)
    if a is not None and a.session_continuity:
        from ..agents import conversation_key
        hdrs = request_context.client_headers()
        client_session = next((hdrs[k] for k in request_context.SESSION_HEADERS
                               if hdrs.get(k)), "")
        session_key = persona["virtual_name"] + ":" + conversation_key(messages, client_session)
    hb = float(getattr(svc.config_store.config.agent_brain, "heartbeat_seconds", 25) or 25)
    t0 = time.monotonic_ns()
    backend_label = f"agent:{agent_name}"

    def _stats(done: dict) -> dict:
        return {"prompt_tokens": done.get("prompt_tokens") or 0,
                "completion_tokens": done.get("completion_tokens") or 0,
                "cached_tokens": done.get("cached_tokens") or 0,
                "total_duration_ns": time.monotonic_ns() - t0,
                "done_reason": done.get("finish_reason") or "stop",
                "timing_source": "wall",
                "served_by": done.get("agent_model") or agent_name,
                "backend": backend_label, "agent": agent_name,
                "agent_tools": len(done.get("tools") or []),
                "agent_session": done.get("session_id") or ""}

    def _finish_log(done: dict, status: str, error: str = "") -> None:
        logger.record_model_call(done.get("agent_model") or agent_name, backend_label,
                                 done.get("prompt_tokens") or 0,
                                 done.get("completion_tokens") or 0, 0.0)
        logger.finish(status, error)

    stream_iter = agents.chat_stream(agent_name, messages, session_key=session_key,
                                     caller=persona["virtual_name"])
    if not stream:
        content, thinking, done = [], [], {}
        try:
            async for ev in stream_iter:
                if ev.get("done"):
                    done = ev
                elif ev.get("content"):
                    content.append(ev["content"])
                elif ev.get("thinking"):
                    thinking.append(ev["thinking"])
        except Exception as e:                                     # noqa: BLE001
            _finish_log(done, "error", str(e))
            return JSONResponse({"error": f"agent {agent_name}: {e}"}, status_code=502)
        _finish_log(done, "ok")
        msg = {"role": "assistant", "content": "".join(content)}
        if thinking:
            msg["thinking"] = "".join(thinking)
        return JSONResponse({"model": model_name, "created_at": tr.now_iso(),
                             "message": msg, "done": True, **tr._stats(_stats(done))})

    async def gen():
        done: dict = {}
        status, error = "ok", ""
        start = time.monotonic()
        pacer = keepalive.Pacer(keepalive.visible_every(svc.config_store.config.agent_brain))
        try:
            async for kind, ev in _stream_with_heartbeat(stream_iter, hb, start):
                if kind == "beat":
                    # invisible keep-alive, with a visible status only at milestones
                    yield tr.chat_chunk(model_name, "",
                                        thinking=pacer.line(f"agent {agent_name}", ev))
                    continue
                if ev.get("done"):
                    done = ev
                    continue
                if ev.get("content") or ev.get("thinking"):
                    yield tr.chat_chunk(model_name, ev.get("content") or "",
                                        thinking=ev.get("thinking") or None)
        except Exception as e:                                     # noqa: BLE001
            status, error = "error", str(e)
            yield tr.error_chunk(tr.client_error(f"agent {agent_name}: {e}")[0])
        finally:
            _finish_log(done, status, error)
        if status == "error":
            return
        yield tr.chat_chunk(model_name, "", done=True, stats=_stats(done))
    return StreamingResponse(logged_stream(logger, gen()), media_type="application/x-ndjson")


# ---- agent mode ---------------------------------------------------------------

def _build_ctx(svc, persona: dict, model_name: str, messages: list[dict],
               user_text: str, mode: str = "agent") -> RequestContext:
    from ..usage_next import begin
    begin(persona)
    pending = prompts.find_pending_question(svc.db, messages)
    ctx = RequestContext(
        persona=persona,
        messages=prompts.sanitize_history(messages),
        guard=RequestGuardState(),
        logger=RequestLogger(svc.db, persona["virtual_name"], model_name,
                             mode, user_text),
        pending_question=pending,
    )
    # Paid-usage confirmation handshake: the previous turn paused a
    # user-requested paid dispatch to ask "continue?" — restore the steering
    # and read the reply. "yes" arms guard.user_approved_paid, which bypasses
    # tier conservation (never the dollar caps) for THIS request only.
    pending_paid = prompts.find_pending_paid(svc.db, messages)
    if pending_paid:
        decision = parse_confirmation(user_text)
        target = pending_paid.get("target") or "the requested model"
        ctx.user_model_request = {"target": target,
                                  "model_ids": pending_paid.get("model_ids") or [],
                                  "paid": True, "confirmed": decision}
        ctx.paid_confirmation = decision
        if decision is True:
            ctx.guard.user_approved_paid = True
            ctx.guard.credits_warned = True
            svc.db.log_event("info", "guardrails",
                             f"user CONFIRMED spending paid usage for {target}",
                             user_text[:200])
        elif decision is False:
            svc.db.log_event("info", "guardrails",
                             f"user DECLINED paid usage for {target} — "
                             f"routing locally", user_text[:200])
    return ctx


def _direct_mcp_tools(svc, persona: dict, client_tools) -> dict:
    """name -> ToolDef of the persona's attached MCP tools to offer in direct
    mode (merged with the client's tools). Empty when the persona has none
    attached or turned mcp_tools_in_direct off. When the client brings its own
    tools, mcp_with_client_tools on the client key, else on the persona, else
    "all" decides (tool_policy). A client tool with the same name wins — the client's own
    toolbox is never shadowed."""
    return _direct_mcp_split(svc, persona, client_tools)[0]


def _client_tool_override(svc) -> tuple:
    """(this client's mcp_with_client_tools, who set it): the client key's
    own setting, or client_auth.keyless_mcp_with_client_tools for a request
    without a (known) key. (None, "") when nothing is set there."""
    try:
        from ..client_auth import current
        cid = current().get("client_id") or "anonymous"
        cfg = svc.config_store.config
        if cid == "anonymous":
            v = getattr(cfg.client_auth, "keyless_mcp_with_client_tools", None)
            return v, "keyless clients"
        c = next((c for c in cfg.clients or [] if c.name == cid), None)
        return (getattr(c, "mcp_with_client_tools", None), f"client {cid}") if c else (None, "")
    except Exception:                                             # noqa: BLE001
        return None, ""


def _direct_mcp_split(svc, persona: dict, client_tools) -> tuple[dict, int, str]:
    """(offered name -> ToolDef, how many granted tools were withheld because
    the client brought its own, how it was decided — e.g. "client anythingllm:
    only searxng, kokoro-tts")."""
    from .. import tool_policy
    if not persona or not _persona_has_mcp_tools(persona):
        return {}, 0, ""
    flag = persona.get("mcp_tools_in_direct")
    if flag is not None and not int(flag):
        return {}, 0, ""
    try:
        tools = svc.tool_registry.mcp_tools_for_persona(persona)
    except Exception:
        return {}, 0, ""
    from ..tool_media import JOBS_SERVER
    client_names = {((t or {}).get("function") or {}).get("name") for t in (client_tools or [])}
    # tool_job_status (tool_media.py) follows the policy result, not the grant:
    # offered only when a long-running tool survived the filter, and last.
    status = next((t for t in tools if t.server == JOBS_SERVER), None)
    granted = [t for t in tools if t.name not in client_names and t.server != JOBS_SERVER]
    override, who = _client_tool_override(svc) if client_tools else (None, "")
    offered, mode, source = tool_policy.select(persona, granted, client_tools, override)
    from .. import tool_finder
    if tool_finder.is_finder(persona):
        # find-on-demand: the policy decides whether tools ride along at all; when they do,
        # the model gets the two finder tools, which reach every granted tool
        if not offered:
            return {}, len(granted), ""
        pair = {t.name: t for t in tool_finder.tooldefs() if t.name not in client_names}
        return pair, 0, ("find on demand: " + str(len(granted)) + " granted tools "
                                    "behind foundry_find_tools / foundry_call_tool")
    raw = override if source == "client" else persona.get("mcp_with_client_tools")
    why = ({"client": who, "persona": f"persona {persona.get('virtual_name')}"}.get(source, "default")
           + ": " + tool_policy.describe(raw)) if client_tools else ""
    out = {t.name: t for t in offered}
    if status is not None and status.name not in client_names \
            and svc.tool_registry._has_long_running(list(offered)):
        out[status.name] = status
    return out, len(granted) - len(offered), why


class _LazyFailover:
    """The failover candidate list, built on first need (see _failover_list)."""

    def __init__(self, first: str, factory):
        self.items = [first]
        self._factory = factory
        self._built = False

    async def get(self, i: int):
        if i >= len(self.items) and not self._built:
            self._built = True
            try:
                full = await self._factory()
                if full and full[0] == self.items[0]:
                    self.items = list(full)
            except Exception:                                     # noqa: BLE001
                log.exception("failover candidate lookup failed")
        return self.items[i] if i < len(self.items) else None


_LOCAL_OPENAI_FLAVORS = ("llamacpp", "vllm", "unsloth")


def _recovering_backends(svc, persona) -> list[str]:
    """Enabled backends that serve a model on the persona's allowlist (or are its
    pinned backend) but are unhealthy right now: down, restarting, in cooldown."""
    allow = {str(a) for a in _jl_list((persona or {}).get("model_allowlist"))}
    pinned = ((persona or {}).get("backend") or "").strip()
    out = []
    for name, s in (getattr(svc.pool, "backends", None) or {}).items():
        if s.healthy or not s.ever_checked:
            continue
        if pinned and name != pinned:
            continue
        held = getattr(svc.pool, "blocked", None)
        if any(not callable(held) or not held(s.config, m)      # one that stays out is not waited for
               for m in allow & set(s.config.served([*s.models, *(s.config.models or [])]))):
            out.append(name)
    return out


async def _await_recovery(svc, persona) -> list[str]:
    """v0.181.118: a strict persona with nothing reachable, because its backend just
    went down, waits a short while for it instead of being refused at once (the
    2026-11-10 Strata outage: 57 refusals, then the coordinator's backoff of up to
    480 s). Returns the candidates once reachable, [] when the hold runs out."""
    from .. import queue_class as _qc
    hold = _qc.recovery_hold(_qc.current())
    down = _recovering_backends(svc, persona)
    if hold <= 0 or not down:
        return []
    t0 = time.monotonic()
    while time.monotonic() - t0 < hold:
        await asyncio.sleep(min(2.0, hold))
        cands = strict_candidates(svc, persona)
        if cands:
            svc.db.log_event(
                "info", "routing",
                f"{(persona or {}).get('virtual_name')}: held {int(time.monotonic() - t0)}s "
                f"for {', '.join(down)} to come back, then routed normally")
            return cands
    return []


def _is_paid_backend(info: dict) -> bool:
    """A backend whose models cost money or subscription quota: Meridian
    (anthropic-compatible), a subscription proxy flagged cloud (CLIProxyAPI),
    or a non-local openai-dialect endpoint (OpenAI / OpenRouter API key).
    Local servers (Ollama, llama.cpp, vLLM, Unsloth) are free."""
    t = (info or {}).get("type")
    if t == "anthropic-compatible" or (info or {}).get("subscription"):
        return True
    return t == "openai-compatible" and (info or {}).get("flavor") not in _LOCAL_OPENAI_FLAVORS


def is_strict(persona) -> bool:
    """routing=strict: the persona's allowlist is the whole route."""
    return str((persona or {}).get("routing") or "").strip().lower() == "strict"


def strict_candidates(svc, persona, ignore_closed: bool = False) -> list[str]:
    """A strict persona's models, in order: pinned_models that are allowlisted
    (the explicit fallback chain) first, then the rest of model_allowlist —
    only the reachable, chat-capable ones. Nothing outside the allowlist.
    `ignore_closed`: as if no backend were closed by the agent assignments."""
    allow = [str(a) for a in _jl_list((persona or {}).get("model_allowlist"))]
    pins = [str(p) for p in _jl_list((persona or {}).get("pinned_models"))]
    order = [p for p in pins if p in allow] + [a for a in allow if a not in pins]
    pinned_backend = ((persona or {}).get("backend") or "").strip()
    # A bound helper session admitted on a FALLBACK route of this chain is
    # served only by that one route (helper admission, quota_gate.py): never
    # by the first route whose quota was unknown, never by another fallback.
    from ..orchestration import current_pinned_route
    route_pin = current_pinned_route()
    if route_pin:
        if pinned_backend and pinned_backend != route_pin["backend"]:
            return []
        pinned_backend = route_pin["backend"]
    from ..user_access import gate
    g = None if ignore_closed else gate()          # v0.181.310, .426: closed to this caller
    closed = g.shut() if g is not None else set()
    if pinned_backend and pinned_backend in closed:
        return []
    if pinned_backend:
        from ..pool.internal import usable
        # Exact backend identity: only what THAT backend serves, and only
        # while it's usable — never the same model id from another backend.
        s = (getattr(svc.pool, "backends", None) or {}).get(pinned_backend)
        if s is None or not getattr(s.config, "enabled", True) or \
                (s.ever_checked and not usable(s)):
            return []
        held = getattr(svc.pool, "blocked", None)    # it is paid per use and stays out (connections.py)
        avail = {m for m in s.config.served([*s.models, *(s.config.models or [])])
                 if (not callable(held) or not held(s.config, m))
                 and (g is None or not g.why(s.config, m))}
    else:
        # a persona may name a lane's model (lanes.py); ranking never picks one
        from ..lanes import all_models as _all_models
        avail = set(_all_models(svc.pool))
    out = []
    for m in order:
        hit = m if m in avail else next(
            (a for a in avail if str(a).split(":")[0] == m.split(":")[0]), None)
        if not hit or hit in out:
            continue
        meta = svc.registry.get(hit)
        if meta and meta.get("embedding"):
            continue
        out.append(hit)
    if route_pin:
        out = [h for h in out if h == route_pin["model"]]
    if g is not None and not pinned_backend and isinstance(getattr(svc.pool, "backends", None), dict):
        # a model only closed backends serve leaves the chain (the pool skips them anyway);
        # one whose open backend is only down stays, as it would without the assignments
        out = [h for h in out if any(
            not g.why(st.config, h) for st in (svc.pool.backends or {}).values()
            if h in st.models or h in (st.config.models or []))]
    return out


def strict_refusal(svc, persona, logger, code: str, detail: str, denials=None,
                   status: int = 503, retry_after=None):
    """Clear, machine-readable refusal for a strict persona. Never a silent
    substitute: the client sees why and what to do."""
    name = persona["virtual_name"]
    msg = (f"{name}: {detail}. This persona uses strict routing, so no other "
           f"model, backend or account was used.")
    logger.finish("error", msg)
    svc.db.log_event("warning", "routing", msg, json.dumps({"code": code,
                                                          "denials": denials or []}))
    from ..errors import denial_category
    body = {"error": msg, "code": code, "persona": name, "denials": denials or [],
            "category": denial_category(code)}
    from ..user_access import plain_body
    body = plain_body(body)
    headers = {}
    if retry_after:
        body["reset_seconds"] = int(retry_after)
        headers["Retry-After"] = str(max(1, int(retry_after)))
    return JSONResponse(body, status_code=status, headers=headers)


async def _own_next(svc, persona, denied: str, user_text: str, eff) -> "str | None":
    """Another of a listed persona's own models that may take the request now (a local one,
    or a paid one the guardrail allows), after `denied` was refused. None: there is none."""
    try:
        rest = (await _failover_list(svc, persona, denied, user_text, eff, limit=6))[1:]
    except Exception as e:                                        # noqa: BLE001
        log.warning("the next own model of %s could not be looked for: %s: %s",
                    (persona or {}).get("virtual_name"), type(e).__name__, e)
        rest = []
    if not rest:
        return None
    try:
        # it was only looked at (no reservation): count it as a call in flight, as the
        # ordinary failover does for the model it goes on with
        cu = getattr(svc, "cliproxy_usage", None)
        if cu is not None:
            cu.count_call(rest[0], svc.pool.backend_info(rest[0]) or {})
    except Exception:                                             # noqa: BLE001
        pass
    return rest[0]


def _list_refusal(svc, persona, logger, messages=None, denials=None, why: str = ""):
    """A persona with a fixed model list (persona_list.py) whose own models cannot answer:
    one clear refusal that names it and says why, and a line in the event log. Never a
    substitute model."""
    from .. import persona_list
    from ..errors import denial_category
    msg = persona_list.message(persona, why or persona_list.why_none(
        svc.pool, svc.registry, persona, messages, denials))
    logger.record_guardrail("no model of the persona's own list could answer")
    logger.finish("error", msg)
    persona_list.record(svc.db, persona, msg, denials)
    from ..user_access import plain_body
    return JSONResponse(plain_body({
        "error": msg, "code": persona_list.CODE, "persona": persona["virtual_name"],
        "denials": list(denials or []), "category": denial_category(persona_list.CODE)}),
        status_code=503)


async def _failover_list(svc, persona, first: str, user_text: str, eff,
                         limit: int = 3, need=None) -> list[str]:
    """`first` plus the next models this persona's policy allows, for
    model-level failover in direct / passthrough dispatch. Local alternatives
    are free; a paid alternative is included only if the usage/cost guardrail
    clears it right now."""
    from ..brain.fallback import fallback_candidates
    from ..budget import context_from_info
    guard, out = getattr(svc, "usage_guard", None), [first]
    if is_strict(persona):
        # Strict: fail over only within the persona's own allowlist chain.
        cands = strict_candidates(svc, persona)
    else:
        try:
            cands = fallback_candidates(svc.pool, svc.registry, persona, user_text, limit=6)
        except Exception:
            cands = []
        from .. import persona_list
        cands = persona_list.keep(persona, cands)     # a fixed list: its own models only
    from ..usage_next import way_of
    way = way_of(svc, persona, cands, need)           # v0.181.419: without the stopped ones
    for mid in way.ids:
        if mid in out:
            continue
        info = svc.pool.backend_info(mid) or {}
        if info and guard is not None and guard.holds_call(context_from_info(mid, info)):
            if way.on:
                continue
            break                        # v0.181.403: a stopped provider is not stepped over
        if _is_paid_backend(info):
            v = await svc.guardrails.check_paid_call(mid, info, svc.registry.get(mid),
                                                     RequestGuardState(), eff, reserve=False)
            if not v.allowed:
                continue
        out.append(mid)
        if len(out) >= limit:
            break
    return out


def _request_has_images(messages) -> bool:
    return any(m.get("images") for m in messages or [] if m.get("role") in ("user", "tool"))


def _sees_images(svc, model_id: str) -> bool:
    """Known to take images: probed/declared vision, or a Claude route."""
    from ..brain.agent import _model_has_vision
    return (_model_has_vision(svc.registry, model_id)
            or (svc.pool.backend_info(model_id) or {}).get("type") == "anthropic-compatible")


def _known_blind(svc, model_id: str) -> bool:
    """Known NOT to take images: its probed capabilities (Ollama /api/show,
    llama.cpp /props) list no vision. A model with no probed capabilities
    (vLLM, CLIProxyAPI, a swapping llama.cpp) is trusted as before — guessing
    would block images to models that read them."""
    meta = svc.registry.get(model_id) or {}
    return bool(_jl_list(meta.get("capabilities"))) and not _sees_images(svc, model_id)


async def _vision_route(svc, persona, current: str, user_text: str, eff, need=None) -> tuple:
    """(first vision-capable model on this persona's own route that the
    guardrail allows now, or None; the vision models checked). Strict: its
    chain only. Flexible: the persona's ranked candidates."""
    from ..brain.fallback import fallback_candidates
    if is_strict(persona):
        cands = strict_candidates(svc, persona)
    else:
        try:
            cands = fallback_candidates(svc.pool, svc.registry, persona, user_text, limit=50)
        except Exception:                                         # noqa: BLE001
            cands = []
        from .. import persona_list
        cands = persona_list.keep(persona, cands)     # its allow-list, or its pinned route
    from ..budget import USAGE_HOLD_S, BudgetDenied
    from ..usage_next import way_of
    checked, way = [], way_of(svc, persona, cands, need)
    for mid in way.ids:
        meta = svc.registry.get(mid) or {}
        if mid == current or not _sees_images(svc, mid) or (
                meta.get("enabled") is not None and not meta.get("enabled")):
            continue
        v = await svc.guardrails.check_paid_call(mid, svc.pool.backend_info(mid),
                                                 svc.registry.get(mid), RequestGuardState(), eff)
        if v.allowed:
            return mid, checked
        if v.code == "usage_hold" and not way.on:     # it waits, and goes to no other model
            raise BudgetDenied(v.reason, "usage_hold", "usage_hold", USAGE_HOLD_S)
        checked.append(f"{mid} (denied: {v.reason})")
    if way.held:                         # one that sees pictures may be among the stopped ones
        raise BudgetDenied(way.refusal(), "usage_hold", "usage_hold", USAGE_HOLD_S)
    return None, checked


_SUMMARY_MARKERS = ("summarize the provided coding session",)


def _is_client_summary_request(messages) -> bool:
    """Cline's compaction summarizer: a system prompt starting 'Summarize the
    provided coding session…' plus one user message holding the transcript."""
    for m in messages or []:
        if m.get("role") == "system":
            text = m.get("content")
            if isinstance(text, list):
                text = " ".join(str(p.get("text") or "") for p in text if isinstance(p, dict))
            if str(text or "").strip().lower().startswith(_SUMMARY_MARKERS):
                return True
    return False


def _summary_think(svc, model_id: str):
    """think value for a client's compaction summary: OFF, overriding every
    Foundry setting (persona force_reasoning_effort, persona / global
    reasoning_effort) — reasoning only eats the summary's output budget.
    llama.cpp / vLLM get chat_template_kwargs.enable_thinking=false and Claude
    no thinking block, both harmless on non-thinking models. Ollama rejects a
    think field on models without thinking, so there it's sent only when the
    model can think (a non-thinking model has nothing to switch off)."""
    from .. import thinking
    btype = (svc.pool.backend_info(model_id) or {}).get("type", "")
    if btype == "ollama":
        meta = svc.registry.get(model_id) or {}
        return False if thinking.supports_thinking(model_id, meta.get("capabilities"),
                                                   btype) else None
    return False


def _log_summary_outcome(svc, model_id, text_chars, think_chars, res, elapsed_ms) -> None:
    """Events entry for a client's compaction summary: an empty summary is
    exactly what makes Cline report 'Compaction skipped'."""
    fin = getattr(res, "finish_reason", "") or ""
    msg = (f"Cline compaction summary via {model_id}: {text_chars:,} chars of summary, "
           f"{think_chars:,} chars of thinking, {getattr(res, 'prompt_tokens', 0):,} prompt "
           f"tokens, finish={fin or '?'}, {elapsed_ms / 1000:.0f}s")
    try:
        if text_chars:
            svc.db.log_event("info", "compaction", msg)
        else:
            svc.db.log_event("warning", "compaction",
                             msg + " — EMPTY: Cline will report 'Compaction skipped'")
    except Exception:                                            # noqa: BLE001
        pass


def _slot_shift(box, sent) -> float:
    """Move `sent` past the time the call waited in Foundry for a backend
    stream / queue slot (the pool notes it in `box`); returns that wait in ms."""
    from datetime import timedelta
    q = float((box or [0.0])[0] or 0.0)
    if q < 1.0:
        return 0.0
    sent.wall = sent.wall + timedelta(milliseconds=q)
    sent.mono = sent.mono + q / 1000.0
    return q


def _timeline(svc, gap: dict, arrived, sent, first_tok_wall, ttft_ms, t_round,
              router_ms, model_id: str) -> dict:
    """System-clock timestamps for one backend call + a cross-check of the
    stopwatch against the system clock (a >500ms disagreement is logged)."""
    wall_now = walltime.now()
    mono_wall_ms = (time.monotonic_ns() - t_round) / 1e6
    diffs = [abs(mono_wall_ms - (walltime.ms_between(sent.wall, wall_now) or 0))]
    if ttft_ms is not None and first_tok_wall is not None:
        diffs.append(abs(ttft_ms - (walltime.ms_between(sent.wall, first_tok_wall) or 0)))
    if gap.get("client_gap_wall_ms") is not None:
        diffs.append(abs(gap["client_gap_ms"] - gap["client_gap_wall_ms"]))
    diff = round(max(diffs), 1)
    if diff > 500:
        try:
            svc.db.log_event("warning", "timing",
                             f"clock check on {model_id}: stopwatch and system clock "
                             f"disagree by {diff:.0f} ms for one request — the system "
                             f"clock was adjusted, or the host is suspending/stalling")
        except Exception:                                        # noqa: BLE001
            pass
    out = {"sent_at": walltime.iso(sent.wall), "clock_diff_ms": diff,
           "first_token_at": walltime.iso(first_tok_wall)}
    if router_ms is not None:          # first call of the request: the full timeline
        out.update({"router_ms": router_ms, "arrived_at": walltime.iso(arrived.wall),
                    "client_gap_ms": gap.get("client_gap_ms"),
                    "client_tool": gap.get("client_tool") or "",
                    "prev_reply_at": walltime.iso(gap.get("prev_reply_at"))})
    return out


def _waiting_detail(svc, model_id: str) -> str:
    """Status detail before the first token when the backend has reported no
    progress. llama.cpp streams prompt-processing progress as soon as it
    starts on a request, so silence there means it hasn't started yet (still
    receiving / parsing / queueing) — not that it is reading the prompt."""
    flavor = ((svc.pool.backend_info(model_id) or {}).get("flavor") or "")
    if flavor == "llamacpp":
        return "sent — waiting for llama.cpp to start on it"
    return "reading the prompt"


def _persona_has_mcp_tools(persona: dict) -> bool:
    try:
        return bool(json.loads(persona.get("preferred_mcp_tools") or "[]"))
    except (json.JSONDecodeError, TypeError):
        return False


def _run_events(svc, ctx: RequestContext):
    """Select the event source for this request's execution mode."""
    if ctx.logger.mode == "pipeline":
        return svc.agent.run_pipeline(ctx)
    if ctx.logger.mode == "main":
        return svc.agent.run_main(ctx)
    persona = ctx.persona or {}
    # Worker-side tool calling is the opt-out default: a persona with MCP tools
    # attached lets the selected worker own the tool loop, unless it explicitly
    # sets brain_handles_tools. A tool-less persona has nothing to hand off, so
    # it stays on the brain-mediated path (which is a no-op difference there).
    try:
        has_tools = bool(json.loads(persona.get("preferred_mcp_tools") or "[]"))
    except (json.JSONDecodeError, TypeError):
        has_tools = False
    if has_tools and not persona.get("brain_handles_tools"):
        return svc.agent.run_worker_tools(ctx)
    return svc.agent.run(ctx)


async def _agent_events_to_chat_chunks(svc, ctx: RequestContext, model_name: str):
    """The heart of §4.5, corrected to the REAL Ollama wire format: think
    events stream as `thinking`-typed chunks (message.thinking populated,
    content empty) — the native reasoning field clients render as a
    collapsible panel. Literal <think> tags glued into content rendered as
    raw text in every client (found live). The final answer is the only
    thing that ever lands in content."""
    t0 = time.monotonic_ns()

    # Semantic cache (quality spec Phase 3): an eligible repeated question
    # skips the whole routing loop — served with a visible ⚡ badge, logged as
    # mode "cache". Eligibility is narrow (single-turn, non-agent persona);
    # any cache failure degrades to a normal routed request.
    from .. import client_auth
    from ..semcache import cache_badge
    sem = getattr(svc, "semcache", None)
    cacheable = False
    if sem is not None and ctx.persona is not None and not client_auth.private():
        cacheable, _why = sem.eligibility(ctx.persona, ctx.messages)
    if cacheable:
        try:
            hit = await sem.lookup(ctx.persona, _last_user_text(ctx.messages),
                                   sem.scope(ctx.messages))
        except Exception:
            log.exception("semantic cache lookup failed")
            hit = None
        if hit:
            ctx.logger.mode = "cache"
            yield tr.chat_chunk(
                model_name, "",
                thinking=f"Semantic cache hit (similarity "
                         f"{hit['similarity']:.0%}) — serving the stored "
                         f"answer, no model call.\n")
            body = hit["answer"] + cache_badge(hit["similarity"], hit["age_seconds"])
            for piece in tr.chunk_text(body):
                yield tr.chat_chunk(model_name, piece)
            ctx.logger.finish("ok")
            yield tr.chat_chunk(model_name, "", done=True,
                                stats={"total_duration_ns": time.monotonic_ns() - t0})
            return

    status, error = "ok", ""
    answers: list[str] = []
    deltas: list[str] = []          # v0.181.141: answer text streamed word by word
    shown: list[str] = []           # every answer text sent, for what is added below it
    fell_back = False
    try:
        async for ev in _run_events(svc, ctx):
            if ev.kind == "keepalive":
                yield tr.chat_chunk(model_name, "")      # bytes only, nothing rendered
            elif ev.kind == "answer_delta":
                deltas.append(ev.text)
                yield tr.chat_chunk(model_name, ev.text)
                shown.append(ev.text)
            elif ev.kind == "think_raw":
                # A model's own reasoning streamed token by token — verbatim.
                # (Appending "\n" per event put one token per line.)
                yield tr.chat_chunk(model_name, "", thinking=ev.text)
            elif ev.kind == "think":
                yield tr.chat_chunk(model_name, "", thinking=ev.text + "\n")
            elif ev.kind == "answer":
                # Safety net for literal <think> tags in answer text: worker
                # output is scrubbed at the dispatch layer, but a brain-prose
                # answer (post-nudge) never passes through it — reroute any
                # reasoning to the native field here, last exit before the wire.
                reasoning, clean = prompts.split_think(ev.text)
                if reasoning:
                    yield tr.chat_chunk(model_name, "", thinking=reasoning + "\n")
                answers.append(clean)
                shown.append(clean)
                for piece in tr.chunk_text(clean):
                    yield tr.chat_chunk(model_name, piece)
            elif ev.kind == "ask_user":
                status = "asked_user"
                # Pending state is stored SERVER-SIDE (§4.6) keyed by the
                # conversation fingerprint — the next request resumes from it.
                # Nothing internal is written into visible content (found live:
                # the old HTML-comment marker rendered raw in AnythingLLM).
                prompts.store_pending_question(svc.db, ctx.messages, ev.text)
                yield tr.chat_chunk(model_name, ev.text)
            elif ev.kind == "brain_down":
                ctx.logger.mode = "fallback"
                svc.db.log_event("error", "brain",
                                 "brain unreachable — static fallback engaged", ev.text)
                async for chunk in _fallback_chunks(svc, ctx, model_name):
                    shown.append((json.loads(chunk).get("message") or {}).get("content") or "")
                    yield chunk
                fell_back = True
            elif ev.kind == "error":
                status, error = "error", ev.text
                yield tr.chat_chunk(model_name, f"\n[foundry-router] {ev.text}")
    except Exception as e:  # last-ditch: never leave a stream unterminated
        log.exception("stream failed")
        status, error = "error", str(e)
        yield tr.chat_chunk(model_name, f"\n[foundry-router] internal error: {e}")
    finally:
        ctx.logger.finish(status, error)
    if deltas:
        answers.insert(0, "".join(deltas))
    # Images/audio persona tools made: links after the answer (tool_media.py).
    media_md = _media_footer(svc, ctx.media)
    end = tr.fence_end("".join(shown))          # the first thing below the answer closes its code block
    if media_md:
        yield tr.chat_chunk(model_name, end + media_md)
        end = ""
    # Store a clean routed answer for future hits (only status ok — never an
    # error apology or an ask_user question; never one with media links,
    # which expire). Store failures are non-fatal.
    if cacheable and status == "ok" and not ctx.media and any(a.strip() for a in answers):
        try:
            await sem.store(ctx.persona, _last_user_text(ctx.messages),
                            "\n\n".join(a for a in answers if a.strip()),
                            sem.scope(ctx.messages))
        except Exception:
            log.exception("semantic cache store failed")
    used = [u for u in (ctx.logger.models_used or []) if u.get("model")]
    if (status == "ok" and (fell_back or any(a.strip() for a in answers)) and used
            and route_visible(svc, ctx.persona)):
        last = used[-1]
        brain = "" if ctx.logger.mode in ("fallback", "cache", "main") else getattr(svc.brain, "model", "")
        yield tr.chat_chunk(model_name, end + route_footer(
            svc, last["model"], last.get("backend") or "", len(used), brain))
    yield tr.chat_chunk(model_name, "", done=True,
                        stats=_logger_stats(ctx.logger, time.monotonic_ns() - t0))


def _media_footer(svc, sink: list) -> str:
    """Markdown links for the images/audio persona tools made (tool_media.py);
    "" when none. Never raises — a link problem must not break the reply.
    Media_Gen jobs this conversation left running that have since ended (the job
    webhook, mg_hooks.py) come first, each once."""
    try:
        from .. import mg_hooks
        ready = mg_hooks.take_ready(svc, request_context.conversation())
    except Exception:                                             # noqa: BLE001
        log.exception("reading the ready job notices failed")
        ready = []
    if ready:
        sink = ready + list(sink or [])
    if not sink:
        return ""
    try:
        from .. import tool_media
        return tool_media.render(svc, sink)
    except Exception:                                             # noqa: BLE001
        log.exception("rendering media links failed")
        return ""


def _logger_stats(logger, total_ns: int) -> dict:
    """Final-chunk stats for a routed (agent / pipeline / fallback) request:
    the tokens of every model call it made. A routed turn can span several
    models (brain + worker + review), so there's no single decode duration —
    eval_duration falls back to wall time, i.e. an honest end-to-end rate."""
    used = getattr(logger, "models_used", None) or []
    return {"prompt_tokens": sum(int(m.get("prompt_tokens") or 0) for m in used),
            "completion_tokens": sum(int(m.get("completion_tokens") or 0) for m in used),
            "total_duration_ns": total_ns,
            # which real model(s) answered this persona turn, in call order
            "served_by": ", ".join(dict.fromkeys(m.get("model") for m in used
                                                 if m.get("model")))}


async def _fallback_chunks(svc, ctx: RequestContext, model_name: str):
    """§4.2 brain-unreachable path: the persona's static policy ranks candidate
    models (local first — the blind path never reaches for paid) and the
    conversation is forwarded directly with the persona's sampling + thinking,
    streaming. A candidate that fails BEFORE producing output is skipped for
    the next one — so a dead brain plus a dead backend still gets an answer
    from whatever is up."""
    from .. import sampling
    from ..brain.fallback import fallback_candidates
    cands = fallback_candidates(svc.pool, svc.registry, ctx.persona,
                                _last_user_text(ctx.messages))
    from .. import persona_list
    if not cands and persona_list.has_list(ctx.persona):
        msg = persona_list.message(ctx.persona, persona_list.why_none(
            svc.pool, svc.registry, ctx.persona, ctx.messages))
        persona_list.record(svc.db, ctx.persona, msg)
        yield tr.chat_chunk(model_name, "[foundry-router] " + msg)
        return
    if not cands:
        yield tr.chat_chunk(model_name, "",
                            thinking="Routing brain unreachable and no backend is "
                                     "reachable either — cannot serve this request.\n")
        yield tr.chat_chunk(model_name,
                            "[foundry-router] No models are currently reachable.")
        return
    brain_cfg = svc.config_store.config.agent_brain
    options = sampling.resolve_options(brain_cfg.sampling_defaults, ctx.persona, None)
    errors: list[str] = []
    from ..usage_next import Need, way_of
    way = way_of(svc, ctx.persona, cands, Need(ctx.messages))
    every = cands
    if way.on:
        cands = list(way.ids)
    for i, fb_model in enumerate(cands):
        if persona_list.has_list(ctx.persona) and _is_paid_backend(svc.pool.backend_info(fb_model) or {}):
            # a persona's own paid model on this path is asked for at the guardrail first
            v = await svc.guardrails.check_paid_call(
                fb_model, svc.pool.backend_info(fb_model), svc.registry.get(fb_model),
                RequestGuardState(), svc.guardrails.effective(ctx.persona))
            if not v.allowed and getattr(v, "code", "") == "usage_hold" and not way.on:
                yield tr.chat_chunk(model_name, "[foundry-router] " + v.reason)
                return                           # it waits; no other model is taken instead
            if not v.allowed:
                errors.append(f"{fb_model}: {v.reason}")
                continue
        yield tr.chat_chunk(model_name, "",
                            thinking=(f"Routing brain unavailable — static policy selected "
                                      f"{fb_model} (no brain call needed).\n" if i == 0 else
                                      f"{cands[i - 1]} failed — failing over to {fb_model}.\n"))
        backend = (svc.pool.backend_info(fb_model) or {}).get("name") or "fallback"
        t_fb = time.monotonic()
        ttft_ms = None
        produced = False
        try:
            hb = float(brain_cfg.heartbeat_seconds or 0)
            pacer = keepalive.Pacer(keepalive.visible_every(brain_cfg))
            src = svc.pool.chat_stream(
                fb_model, ctx.messages, options=options,
                think=_think_for(svc, fb_model, ctx.persona),
                max_tokens=brain_cfg.worker_max_tokens)
            async for kind, chunk in _stream_with_heartbeat(src, hb, t_fb):
                if kind == "beat":
                    yield tr.chat_chunk(model_name, "",
                                        thinking=pacer.line(fb_model, chunk))
                    continue
                if chunk.get("done"):
                    res = ChatResult.from_done_frame(chunk)
                    account_call(ctx.logger, svc.registry, svc.pool, fb_model, backend, res,
                                 svc.meridian_usage)
                    telemetry.record_call(
                        svc.db, svc.registry, model=fb_model, backend=backend, result=res,
                        persona=ctx.logger.persona, mode="fallback", ttft_ms=ttft_ms,
                        wall_ms=(time.monotonic() - t_fb) * 1000.0,
                        max_tokens=brain_cfg.worker_max_tokens)
                    continue
                c, th = chunk.get("content") or "", chunk.get("thinking") or ""
                if (c or th) and ttft_ms is None:
                    ttft_ms = (time.monotonic() - t_fb) * 1000.0
                if c or th:
                    produced = True
                    yield tr.chat_chunk(model_name, c, thinking=th or None)
            return
        except AllBackendsFailed as e:
            if getattr(e, "code", "") == "usage_hold":
                yield tr.chat_chunk(model_name, f"[foundry-router] {e}")
                return
            errors.append(f"{fb_model}: {e}")
            if produced:
                yield tr.chat_chunk(model_name, f"\n[foundry-router] fallback stream broke: {e}")
                return
            if way.left:                 # after a failure nobody stands in the line (usage_next.py)
                cands += [m for m in way_of(svc, ctx.persona, every, Need(ctx.messages)).ids
                          if m not in cands]
    if way.held and not errors:
        yield tr.chat_chunk(model_name, "[foundry-router] " + way.refusal())
        return
    if persona_list.has_list(ctx.persona):
        msg = persona_list.message(ctx.persona, "none of them answered (" + " | ".join(errors)[:400] + ")")
        persona_list.record(svc.db, ctx.persona, msg)
        yield tr.chat_chunk(model_name, "\n[foundry-router] " + msg)
        return
    yield tr.chat_chunk(model_name, "\n[foundry-router] every fallback model failed: "
                                    + " | ".join(errors)[:600])


async def _agent_chat(svc, persona, model_name, messages, stream, user_text,
                      mode: str = "agent"):
    ctx = _build_ctx(svc, persona, model_name, messages, user_text, mode=mode)
    if stream:
        return StreamingResponse(logged_stream(ctx.logger,
                                               _agent_events_to_chat_chunks(svc, ctx, model_name)),
                                 media_type="application/x-ndjson")
    # Non-streaming: collapse the same event stream into one message —
    # narration accumulates in the native `thinking` field, the answer alone
    # lands in `content`.
    parts: list[str] = []
    thinking_parts: list[str] = []
    final: dict = {}
    async for raw in _agent_events_to_chat_chunks(svc, ctx, model_name):
        obj = json.loads(raw)
        if obj.get("done"):
            final = obj
            continue
        msg = obj["message"]
        if msg.get("thinking"):
            thinking_parts.append(msg["thinking"])
        if msg.get("content"):
            parts.append(msg["content"])
    message: dict = {"role": "assistant", "content": "".join(parts)}
    if thinking_parts:
        message["thinking"] = "".join(thinking_parts)
    body = {"model": model_name, "created_at": tr.now_iso(), "message": message}
    body.update({k: v for k, v in final.items() if k not in body})
    body["done"] = True
    return JSONResponse(body)


def _think_for(svc, model_id: str, persona=None, client_think=None):
    """The `think` value for a direct-dispatch worker. Precedence:
    persona.reasoning_effort (when force_reasoning_effort is set) > client request
    > persona.reasoning_effort > global agent_brain default. Then gated to models
    that support thinking (Ollama by capability, Claude always). Ollama gets a
    bool/level; Anthropic turns it into a budget block.

    The force flag exists because some clients (e.g. Cline) send their own
    `think` value — which would otherwise override the persona — and the operator
    may want the persona to win so thinking is controlled entirely in Foundry."""
    from .. import thinking
    p = persona or {}
    p_eff = p.get("reasoning_effort")
    if p.get("force_reasoning_effort") and p_eff:
        eff = p_eff                                    # persona wins over the client
    elif client_think not in (None, ""):
        eff = client_think                             # client passthrough
    else:
        eff = p_eff or getattr(svc.config_store.config.agent_brain,
                               "reasoning_effort", None)
    from .. import lanes as _lanes
    if _lanes.thinking_off(svc, model_id):
        eff = "off"                     # a lane answers short jobs without thinking
    meta = svc.registry.get(model_id) or {}
    btype = (svc.pool.backend_info(model_id) or {}).get("type", "")
    return thinking.think_value(eff, model_id, meta.get("capabilities"), btype)


def _think_label(svc, model_id: str, persona=None, client_think=None) -> str:
    """What reasoning setting this call sends, and who decided it — so a turn
    with no thinking says why (persona forces off, client sent think:false,
    model has no thinking capability)."""
    try:
        v = _think_for(svc, model_id, persona, client_think)
    except Exception:                                             # noqa: BLE001
        return "think ?"
    p = persona or {}
    if p.get("_think_why"):
        who = f"{p.get('_think_src') or 'adaptive'} ({p['_think_why']})"
    elif p.get("force_reasoning_effort") and p.get("reasoning_effort"):
        who = "persona (forced)"
    elif client_think not in (None, ""):
        who = "client"
    elif p.get("reasoning_effort"):
        who = "persona"
    else:
        who = "default"
    if v is None:
        return "think: model default"
    if v is False or str(v).lower() in ("off", "false", "none"):
        return f"think: off by {who}"
    return f"think: {'on' if v is True else v} by {who}"


def _think_level(svc, model_id: str, persona=None, client_think=None) -> str:
    """The thinking level this request will run with, as a short word
    (off / low / medium / high / max / default) — recorded per turn so a change
    between turns (which rewrites part of the prompt) is visible."""
    import re as _re
    m = _re.match(r"think: (\S+)", _think_label(svc, model_id, persona, client_think))
    return m.group(1) if m else "?"


def _available_paid(svc, persona) -> list:
    """Reachable non-local (paid) chat models of the persona's own list (every reachable one
    for a persona with no list). v0.181.387: a pinned route with no allow-list is a list
    too, so "escalate when local busy" no longer reaches a paid model that is not pinned."""
    from .. import persona_list as _own
    out = []
    for m in svc.pool.available_models():
        if (svc.pool.backend_info(m) or {}).get("type") == "ollama":
            continue
        meta = svc.registry.get(m)
        if meta and meta.get("embedding"):
            continue
        if not _own.on_list(persona, m):          # its allow-list, or its pinned route
            continue
        out.append(m)
    return out


def _escalate_if_local_busy(svc, persona, model_id, user_text):
    """Load-aware escalation (opt-in per persona): if the LOCAL model we're about
    to use already has a call in flight, swap to the best available PAID model.
    The usage guardrail runs immediately after and gates that swap on quota%/cost
    — so a busy-local request goes to Claude only while the window/spend allows,
    and otherwise falls through to a local model (queuing) via the normal deny
    path. No-op when the persona hasn't opted in, the pick is already paid, the
    model is idle, or no paid model is reachable."""
    if not (persona or {}).get("escalate_when_local_busy"):
        return model_id
    # v0.181.118: any LOCAL backend counts (this only looked at Ollama, so it never
    # fired for Strata / llama.cpp), and "busy" also means its one stream or its
    # slots are taken, not only a call in flight at this instant.
    info = svc.pool.backend_info(model_id) or {}
    if not info or _is_paid_backend(info):
        return model_id
    busy = any(a["model"] == model_id and a["count"] >= 1 for a in svc.pool.active_calls())
    if not busy and info.get("name") in (getattr(svc.pool, "backends", None) or {}):
        from .. import lanes as _lanes
        busy = not _lanes.model_free(svc, model_id)
    if not busy:
        return model_id
    paid = _available_paid(svc, persona)
    if not paid:
        return model_id
    category = (persona or {}).get("benchmark_category") or guess_category(user_text)
    ranked = svc.registry.ranked_for_category(category, paid, limit=1)
    paid_id = ranked[0]["id"] if ranked else paid[0]
    svc.db.log_event("info", "routing",
                     f"local {model_id} busy → escalating to paid {paid_id} "
                     f"(gated by usage/cost guardrail)")
    return paid_id


# Stream wrapper (heartbeat beats, stall watchdog, upstream close) lives in
# keepalive so the agent / worker loops share it.
from ..keepalive import StreamStalled, _is_output, stream_with_heartbeat as _stream_with_heartbeat  # noqa: E402,F401


def _paid_pin_order(svc, persona) -> list:
    """Reachable PAID models named in the persona's `pinned_models`, in pin order,
    restricted to the model_allowlist — the manual priority list a prefer_paid
    direct persona (Cline PLAN) cascades through (Opus 4.8 -> Sonnet 5 -> local).

    Only prefer_paid personas start in the paid tier, so paid pins are meaningful
    only there; for a local-first persona this returns [] and the existing local
    pin handling (pick_fallback_model) stands. Local pins are excluded here — they
    belong to the local fallback, not the paid cascade — and embedding models are
    dropped (they can't serve /api/chat)."""
    if (persona or {}).get("local_bias_strength") != "prefer_paid":
        return []
    allow = _jl_list((persona or {}).get("model_allowlist"))
    allowset = set(allow) | {str(a).split(":")[0] for a in allow}
    avail = set(svc.pool.available_models())
    out = []
    for p in _jl_list((persona or {}).get("pinned_models")):
        if p not in avail:
            continue
        if not _is_paid_backend(svc.pool.backend_info(p) or {}):
            continue                                   # local pins -> local fallback
        if allow and not (p in allowset or str(p).split(":")[0] in allowset):
            continue
        meta = svc.registry.get(p)
        if meta and meta.get("embedding"):
            continue
        out.append(p)
    return out


def _direct_num_ctx(svc, persona, model_id) -> "int | None":
    """The num_ctx to load an OLLAMA worker with on the DIRECT path — the persona's
    context_window, capped at the model's trained max. Mirrors the agent path's
    _num_ctx_for so the operator's context_window BOUNDS what Cline actually loads,
    not just what /api/show advertises. Without this a client sending a huge prompt
    makes Ollama cold-load a giant KV cache and time out (e.g. a model with a 262K
    unpinned context). None => inject nothing (persona set no context_window)."""
    cw = (persona or {}).get("context_window")
    try:
        cw = int(cw) if cw else 0
    except (TypeError, ValueError):
        cw = 0
    if cw <= 0:
        return None
    model_max = (svc.registry.get(model_id) or {}).get("context_length")
    try:
        return min(cw, int(model_max)) if model_max else cw
    except (TypeError, ValueError):
        return cw


def _local_fallback(svc, persona) -> "str | None":
    """Best reachable LOCAL model for the persona, ranked by its category. For a persona
    with a fixed model list (persona_list.py): among its own local models, or None. For one
    without: any local model, or None if nothing local is up. The landing spot of direct
    dispatch when a paid model is denied."""
    allow = set(_jl_list((persona or {}).get("model_allowlist")))
    allow_bases = {str(a).split(":")[0] for a in allow}
    # Local = Ollama or a llama.cpp / vLLM / Unsloth server (the same test as
    # the paid cascade uses), not just Ollama — a llama.cpp coder is the usual
    # Cline local and must be the landing spot when paid models are denied.
    local = [m for m in svc.pool.available_models()
             if not _is_paid_backend(svc.pool.backend_info(m) or {})]
    from .. import persona_list
    # a persona with a fixed list: its own local models or none (v0.181.387; it used to
    # degrade to any local model)
    local = persona_list.keep(persona, local)
    ranked = svc.registry.ranked_for_category(
        (persona or {}).get("benchmark_category") or "general_chat", local, limit=1)
    return ranked[0]["id"] if ranked else (local[0] if local else None)


def _jl_list(v) -> list:
    """json.loads a persona JSON field, tolerating None / bad JSON, always a list."""
    try:
        out = json.loads(v or "[]")
        return out if isinstance(out, list) else []
    except (json.JSONDecodeError, TypeError):
        return []


# ---- direct dispatch (client brought its own tools) ------------------------------

def _output_cap(svc, persona) -> int:
    """Max output tokens for a worker call: the persona's max_output_tokens
    when set, else agent_brain.worker_max_tokens. Reasoning tokens count
    against it — a coding turn that thinks AND writes a big file edit needs
    room, or the reply is cut before its tool call completes (Cline then says
    'output-token limit reached before a tool call')."""
    try:
        v = int((persona or {}).get("max_output_tokens") or 0)
    except (TypeError, ValueError):
        v = 0
    return v if v > 0 else int(svc.config_store.config.agent_brain.worker_max_tokens or 8192)


def _fit_output_cap(svc, persona, model_id: str, convo, tools, out_cap: int) -> int:
    """Shrink the output cap so prompt + reply fit the model's window. llama.cpp
    just stops at the window, but stricter servers (Strata, vLLM) REFUSE a request
    whose max_tokens can't fit — and near a full context a 32K-65K persona cap
    can't. Only lowers the cap; never below 1024 (a prompt that leaves less room
    than that is the guard's / client's problem, not something a smaller reply fixes)."""
    from .. import lanes as _lanes
    out_cap = _lanes.output_cap(svc, model_id, out_cap)       # a lane caps its replies
    window = _guard_window(svc, persona, model_id)
    if not window or not out_cap:
        return out_cap
    try:
        est = context_guard.estimate(convo, tools, model_id)
    except Exception:                                             # noqa: BLE001
        return out_cap
    room = int((window - est) * 0.95) - 256          # 5% for estimate error
    if room >= out_cap or room < 1024:
        return out_cap
    return room


def _truncation_note(res, cap: int, persona, svc=None, model_id: str = "",
                     options=None) -> str:
    """Thinking line (and Events entry) for a reply cut at an output limit.

    Compares what the reply actually got with the cap Foundry sent: if the
    backend stopped it well SHORT of that, the limit is on the server
    (llama.cpp -n/--n-predict, a llama-swap default, Ollama num_predict, or
    the context filling up) — raising Foundry's cap then changes nothing.

    A client-sent cap (Ollama num_predict / OpenAI max_tokens) replaces
    Foundry's, so it is the cap that was really sent. Cline sends "window
    minus its estimate of the prompt", and its estimate counts screenshots by
    their base64 size — near a full window it asks for only a few hundred
    tokens. That is reported as the client's cap, not the server's."""
    if (getattr(res, "finish_reason", "") or "").lower() not in ("length", "max_tokens"):
        return ""
    got = int(getattr(res, "completion_tokens", 0) or 0)
    try:
        client_cap = int((options or {}).get("num_predict") or 0)
    except (TypeError, ValueError):
        client_cap = 0
    where = ("this persona's max output tokens" if (persona or {}).get("max_output_tokens")
             else "Global settings → worker_max_tokens")
    incomplete = (f" — the call to {res.cut_call} was incomplete, so it did not run"
                  if getattr(res, "cut_call", "") else
                  " — before any answer was written"
                  if not (getattr(res, "tool_calls", None) or (res.content or "").strip()) else "")
    if client_cap > 0:
        cap = client_cap
        where = "the client's own max tokens"
    if client_cap > 0 and (not got or got >= cap * 0.9):
        note = (f"⚠️ reply cut at the {cap:,}-token limit the CLIENT asked for{incomplete} "
                f"(Foundry allowed {_output_cap(svc, persona) if svc else '?'}). Cline asks "
                f"for \"context window minus its prompt estimate\"; a tiny cap means it "
                f"thinks the context is full — its estimate counts screenshots by their "
                f"base64 size. Type /compact, or send a message without an image so the "
                f"screenshot can be folded.\n")
    elif got and cap and got < cap * 0.9:
        note = (f"⚠️ reply cut at {got:,} output tokens{incomplete}, but Foundry allowed "
                f"{cap:,} — the BACKEND stopped it. Check the server's own limit "
                f"(llama.cpp -n / --n-predict, llama-swap cmd, Ollama num_predict) or "
                f"whether the context window filled up.\n")
    else:
        note = (f"⚠️ reply cut at the {cap:,}-token output limit ({where}){incomplete}. "
                f"Reasoning counts toward this limit; raise it if this repeats.\n")
    if svc is not None:
        try:
            svc.db.log_event("warning", "truncation",
                             f"{model_id or '?'}: reply cut at {got or '?'} output tokens "
                             f"(cap sent {cap}{', client cap' if client_cap > 0 else ''})"
                             f"{incomplete}",
                             f"persona={(persona or {}).get('virtual_name', '')}")
        except Exception:                                         # noqa: BLE001
            pass
    return note


def _guard_window(svc, persona, model_id: str) -> int:
    """The context window the chosen model will actually be served with: the
    persona's context_window and the model's known window (llama.cpp n_ctx /
    vLLM max_model_len / Ollama GGUF / registry), whichever is smaller."""
    vals = []
    try:
        from ..turn_assist import config as _assist_cfg
        soft = _assist_cfg(persona, svc.config_store.config.turn_assist).get(
            "soft_budget_tokens") if persona else 0
    except Exception:                                             # noqa: BLE001
        soft = 0
    for v in ((persona or {}).get("context_window"),
              (svc.registry.get(model_id) or {}).get("context_length"), soft):
        try:
            if v and int(v) > 0:
                vals.append(int(v))
        except (TypeError, ValueError):
            pass
    return min(vals) if vals else 0


_GUARD_MAX_AUTO_RESERVE = 8192

# Persona tool loop (direct mode): when the round cap is reached while the
# model still wants Foundry's own tools, those calls are answered "not run" and
# the model gets one more round to write its answer from what it gathered. The
# tool list stays the same, so a local model's prompt cache still hits.
_WRAP_UP_PROMPT = ("Tool-round limit reached: no more tools can run in this turn. Write your "
                   "final answer now from what you have already gathered. Say clearly what "
                   "you could not check, so the user can ask you to continue.")


def route_visible(svc, persona) -> bool:
    """Show the route on this reply: the persona's route_footer, or the calling
    client key's (AnythingLLM / Open WebUI hide reasoning). Never for a quiet
    (data-generation) persona."""
    p = persona or {}
    if p.get("quiet_narration"):
        return False
    if p.get("route_footer"):
        return True
    try:
        from ..client_auth import current
        cid = current().get("client_id")
        return any(c.name == cid and getattr(c, "route_footer", False)
                   for c in svc.config_store.config.clients or [])
    except Exception:                                              # noqa: BLE001
        return False


def _family_label(svc, model_id: str, backend: str = "") -> str:
    from ..automation_view import backend_family
    info = svc.pool.backend_info(model_id) or {}
    fam = backend_family(backend or info.get("name") or "", info.get("flavor") or "",
                         info.get("type") or "")
    return {"claude": "Claude", "chatgpt": "ChatGPT", "local": "local"}.get(fam, fam)


def route_footer(svc, model_id: str, backend: str, model_calls: int = 1,
                 brain: str = "") -> str:
    """The visible route line under an answer."""
    if not model_id:
        return ""
    return (f"\n\n— via {model_id} @ {backend or '?'} ({_family_label(svc, model_id, backend)})"
            + (f" · routed by brain {brain}" if brain else "")
            + (f" · {model_calls} model calls" if model_calls > 1 else ""))


def route_reasoning(svc, model_id: str, backend: str) -> str:
    rid = (request_context.request_id() or "")[:8]
    return (f"⚙️ {_family_label(svc, model_id, backend)} · {model_id} @ {backend or '?'} "
            f"[Foundry {__version__} · req {rid}]\n")


def _cap_note(cap: int) -> str:
    """Shown to the client when the model still gave no answer after the cap."""
    return (f"\n\n⚠️ Foundry stopped after {cap} tool rounds before the model wrote a final "
            f"answer. Ask it to continue, or raise agent_brain.worker_tool_max_steps.")


def _apply_context_guard(svc, persona, model_id, messages, tools, options, logger=None,
                         out_cap: int = 0):
    """Trim what's sent to the model so it fits its window. Returns
    (messages, note or '')."""
    cfg = svc.config_store.config.agent_brain
    if getattr(cfg, "context_guard", "trim") == "off":
        return messages, ""
    window = _guard_window(svc, persona, model_id)
    if not window:
        return messages, ""
    reserve = int(getattr(cfg, "context_guard_reserve_tokens", 0) or 0)
    if not reserve:
        # Last-resort guard: keep only enough room for a reply to START
        # (<= 8k), not the whole output cap. The client owns its context —
        # Cline compacts at 90% of the window (~236k of 262k) and needs the
        # guard NOT to trim below that, or it never sees its history grow
        # past its trigger. A reply that then runs out of room ends with
        # finish=length and the client compacts on the next turn.
        try:
            reserve = int((options or {}).get("num_predict") or 0)
        except (TypeError, ValueError):
            reserve = 0
        reserve = reserve or out_cap or int(cfg.worker_max_tokens or 8192)
        reserve = min(reserve, _GUARD_MAX_AUTO_RESERVE, window // 4)
    memo = None
    if persona is not None and getattr(cfg, "context_guard_sticky", True):
        from ..agents import conversation_key as _ck
        memo = context_guard.memo_for(f"{persona.get('virtual_name')}|{model_id}|{_ck(messages)}")
    out, rep = context_guard.fit(messages, tools, window, reserve, model_id, memo=memo)
    if not rep:
        return messages, ""
    if rep.get("advanced") is False:
        return out, ""                 # the same cut as last turn: nothing new to log or say
    note = context_guard.describe(rep)
    svc.db.log_event("warning", "context", f"{model_id}: {note}",
                     json.dumps(rep))
    if logger is not None:
        logger.record_guardrail(note)
    return out, note


def _compaction_stuck_note(svc, persona, model_id, client_convo, tools, logger=None) -> str:
    """Warn when Cline's own auto-compaction can't make progress (its last
    summary is followed directly by the user's latest message) and the
    conversation is near the window. Logged once per stuck episode."""
    try:
        window = _guard_window(svc, persona, model_id)
        note, det = client_compaction.warning(client_convo, tools, window, model_id)
        if not note:
            return ""
        if client_compaction.first_report(client_convo, det):
            svc.db.log_event("warning", "compaction", f"{model_id}: {note}",
                             json.dumps(det))
        if logger is not None:
            logger.record_guardrail(note)
        return note
    except Exception:                                             # noqa: BLE001
        return ""


def _prompt_accounting(svc, model_id, res, convo, tools, stats: dict,
                       client_convo=None) -> dict:
    """Make the prompt size the client sees the size of ITS conversation.
    Clients (Cline) decide when to auto-compact from this number, so it must
    reflect the history the client holds:

      * Ollama's prompt_eval_count counts only tokens it re-processed (cached
        ones excluded) — after the first turn a fraction of the real context;
      * when the context guard trimmed the request, the backend only saw the
        trimmed copy. Reporting that smaller number kept Cline just under its
        compaction threshold forever ("Compaction skipped") while Foundry kept
        trimming — the model silently lost history every turn.

    The client is told the size of the conversation it sent (the tokens the
    backend actually processed stay visible as foundry.prompt_sent /
    prompt_evaluated). Real totals from non-Ollama backends calibrate the
    estimator."""
    try:
        btype = (svc.pool.backend_info(model_id) or {}).get("type")
        if btype == "ollama":
            est = context_guard.estimate(convo, tools, model_id)
            if res.prompt_tokens and res.prompt_tokens < est * 0.6:
                stats["prompt_evaluated"] = res.prompt_tokens
                stats["prompt_tokens"] = est
        elif res.prompt_tokens and not getattr(res, "context_tokens", 0):
            context_guard.learn(model_id, convo, tools, res.prompt_tokens)
        if client_convo is not None and client_convo is not convo:
            full = context_guard.estimate(client_convo, tools, model_id)
            sent = int(stats.get("prompt_tokens") or 0)
            if full > sent:
                stats["prompt_sent"] = sent
                stats["prompt_tokens"] = full
    except Exception:                                             # noqa: BLE001
        pass
    return stats


def _local_down_notes(svc, model_id: str) -> list[str]:
    """When a request lands on Claude because the local backend(s) are marked
    down, say so — otherwise a mid-session switch from local to Sonnet looks
    random."""
    def _cloud(i: dict) -> bool:
        return i.get("type") == "anthropic-compatible" or bool(i.get("subscription"))

    info = svc.pool.backend_info(model_id) or {}
    if not _cloud(info):
        return []
    out = []
    for b in getattr(svc.pool, "backend_status", lambda: [])():
        if _cloud(b) or b.get("healthy") or b.get("enabled") is False:
            continue
        err = (b.get("last_error") or "health checks failing")[:140]
        out.append(f"local backend {b['name']} is marked down ({err}) → using {model_id}")
    return out[:2]


def _plain_reply(model_name: str, text: str, stream: bool):
    """A router-written final answer (no model call) in the client's format."""
    if stream:
        return StreamingResponse(iter([tr.chat_chunk(model_name, text),
                                       tr.chat_chunk(model_name, "", done=True, stats={})]),
                                 media_type="application/x-ndjson")
    return JSONResponse({"model": model_name, "created_at": tr.now_iso(),
                         "message": {"role": "assistant", "content": text},
                         "done": True, **tr._stats({})})


def _refuse_fallback(svc, persona, logger, messages, denials: list):
    """fallback_policy=refuse: every paid model was denied, and this persona
    must not quietly answer with a local model (Cline PLAN — a plan written
    by the local coder would be trusted as a Claude plan). A real error, so
    the client shows it instead of treating it as the model's answer."""
    why = "; ".join(denials)[:600] or "no paid model allowed"
    msg = (f"{persona['virtual_name']}: every frontier model is unavailable ({why}). "
           f"fallback_policy=refuse, so no local model was used. Retry later, or "
           f"switch to Act mode to continue locally.")
    logger.finish("error", msg)
    from .. import interventions
    from ..agents import conversation_key
    interventions.record(svc.db, conversation_key=conversation_key(messages),
                         persona=persona["virtual_name"], kind="fallback_refused",
                         detail=why, intervention=msg)
    return JSONResponse({"error": msg}, status_code=503)


async def _direct_dispatch_chat(svc, persona, model_name, messages, client_tools,
                                options, stream, user_text, client_think=None,
                                client_format=None, log_mode: str = "direct",
                                note: str = "", client_keep_alive=None):
    # DESIGN DECISION: when a coding client sends its own tool definitions
    # (Kilo/Cline agent loops), the routing agent would have to interleave two
    # tool protocols in one conversation. Instead the persona's static policy
    # picks one model and the client's tools are forwarded verbatim — the
    # client stays in charge of its own agent loop, the router just picks who
    # answers. Revisit if per-turn re-routing inside coding sessions matters.
    logger = RequestLogger(svc.db, persona["virtual_name"], model_name,
                           log_mode, user_text)
    # Client-side time since Foundry's previous reply in this conversation
    # (the client running the tool that reply asked for).
    gap = client_gap.arrived(messages)
    arrived = walltime.Stamp()          # same moment on the system clock + stopwatch
    # Cline's context compaction sends its own one-shot "summarize this
    # session" request and asks for NO thinking: reasoning would eat the
    # summary's output budget (8,192 tokens), leave no text, and Cline then
    # reports "Compaction skipped" and keeps the oversized history.
    summary_req = _is_client_summary_request(messages)
    eff = svc.guardrails.effective(persona)
    model_id = None
    route_notes: list[str] = []      # why this model (shown as thinking)
    if summary_req:
        route_notes.append("Cline context-compaction summary request — thinking forced "
                           "off so the whole output budget goes to the summary")
    refuse_local = (persona.get("fallback_policy") or "").strip().lower() == "refuse"
    denials: list[str] = []
    strict = is_strict(persona)
    # v0.181.118 (lanes.py): what decides whether this request may use a lane, and the
    # conversation's pin
    from .. import lanes as _lanes
    _facts = _lanes.facts_for(
        persona, messages,
        bool(client_tools) or (bool(persona.get("mcp_tools_in_direct", 1))
                               and _persona_has_mcp_tools(persona)))
    pins = [] if strict else _paid_pin_order(svc, persona)
    # v0.181.419: while a subscription is stopped, what runs by itself goes on with the next model
    # of the persona's own list (usage_next.py)
    from .. import usage_next as _un
    _un.begin(persona)
    _need = _un.Need(messages, lambda: list(client_tools or []) + [
        td.spec() for td in _direct_mcp_split(svc, persona, client_tools)[0].values()])
    # v0.181.160: a main-model persona keeps its route when the chat program brings
    # its own tools (AnythingLLM @agent, Open WebUI tools) or asks for a format.
    # Before, such a request left main-model mode entirely: the model was picked by
    # the older single-pick policy (no fit to the model's window or its routing
    # cap, no return to the local model once it is idle) and it had no helpers.
    main_mode = (persona.get("execution_mode") == "main") and not strict and not summary_req
    from .. import persona_list as _plist
    _by_setting = False           # the model was changed by a setting the owner switched on
    main_ladder: list = []
    main_ctx = None
    if main_mode:
        from .. import main_route as _main_route
        from ..brain.agent import RequestContext as _Ctx
        main_ctx = _Ctx(persona=persona, messages=messages, guard=RequestGuardState(), logger=logger)
        try:
            main_ladder, _notes = await svc.agent._main_ladder(main_ctx, persona)
        except Exception:                                         # noqa: BLE001
            log.exception("main-model ladder failed; using the direct pick")
            main_ladder, _notes = [], []
            if _plist.has_list(persona):
                return _list_refusal(svc, persona, logger, messages,
                                     why="its route could not be worked out (the router's log says why)")
        for n in _notes:
            route_notes.append(n[0].upper() + n[1:])
            logger.record_guardrail("main: " + n)
        _route, _way = main_ladder, _un.way_of(svc, persona, main_ladder, _need)
        main_ladder = _way.ids
        for cand in main_ladder:
            info = svc.pool.backend_info(cand)
            if info is None:
                continue
            v = await svc.guardrails.check_paid_call(cand, info, svc.registry.get(cand),
                                                     RequestGuardState(), eff)
            if v.allowed:
                model_id = cand
                _main_route.home_set(_main_route.conv_key(persona, messages), cand)
                break
            if v.code == "usage_hold" and not _way.on:       # it waits; no later model is taken
                return _usage_held(v.reason, logger)
            logger.record_guardrail(f"main: {cand} denied ({v.reason})")
            denials.append(f"{cand}: {v.reason}")
        if model_id is None and _way.held:
            _way.left += denials
            return _usage_held(_way.refusal(), logger)
        if model_id is None and _plist.has_list(persona):
            # its own models or none: nothing of the direct pick below is tried
            return _list_refusal(svc, persona, logger, messages, denials)
        if model_id is None:
            main_mode, main_ladder = False, []        # nothing on the route: the direct pick decides
    if not strict and model_id is None:
        model_id = await _un.stays(svc, persona, eff, _need)
    if strict:
        # From here on the pool may only use this persona's backend (or the
        # single best one when none is set): no cross-backend failover.
        from .. import request_context as _rc
        from ..orchestration import current_pinned_route
        _route_pin = current_pinned_route()
        # a helper session pinned to an admitted fallback route: that backend only
        _rc.pin_backend((_route_pin or {}).get("backend")
                        or (persona.get("backend") or "").strip() or "*first")
        # STRICT: the allowlist (in pinned order) is the whole route. Each
        # candidate is budget-checked; a denial moves to the next listed model
        # (shown to the client), never outside the list. Nothing listed is
        # reachable / allowed -> a clear refusal, never a substitute.
        cands = strict_candidates(svc, persona)
        if not cands and not _route_pin:
            cands = await _await_recovery(svc, persona)
        if not cands and _route_pin:
            return strict_refusal(svc, persona, logger, "route_unavailable",
                                  f"this session is pinned by helper admission to "
                                  f"{_route_pin['backend']}/{_route_pin['model']}, which is not "
                                  f"a reachable route of this persona's chain (not re-routed)")
        if not cands:
            from ..agent_guard import refusal as _closed_refusal
            why = (_closed_refusal(persona.get("virtual_name") or "")
                   if strict_candidates(svc, persona, ignore_closed=True)
                   else None)
            if why:
                # v0.181.310 (D20): never a silent switch to a backend outside the assignment
                return strict_refusal(svc, persona, logger, "agent_backend_closed", why)
            allow = _jl_list(persona.get("model_allowlist"))
            return strict_refusal(svc, persona, logger, "route_unavailable",
                                  ("no model in its allowlist is reachable "
                                   f"({', '.join(map(str, allow)) or 'allowlist is empty'})"
                                   + why_held(svc.pool, *allow)))
        cands, _lane_notes = _lanes.order_chain(svc, persona, cands, _facts)
        route_notes.extend(_lane_notes)
        _way = _un.way_of(svc, persona, cands, _need)
        cands = _way.ids
        if not cands and not _way.held:          # its model is gone and nobody else can go on: it waits
            return _usage_held(_way.refusal("the model this session was passed on to cannot be asked now"),
                               logger)
        resets, paused = [], []
        # 2026-11-03: the paid API hit its daily spend cap and every strict persona dropped
        # to its next MODEL (ChatGPT at its weekly cap, then the one local stream), although
        # Meridian serves the same Claude model by subscription. Without an explicit backend
        # pin, each backend serving the model is budget-checked in priority order and the
        # first allowed one is pinned for this request (still no failover beyond it).
        explicit = bool((_route_pin or {}).get("backend") or (persona.get("backend") or "").strip())
        infos_of = getattr(svc.pool, "backend_infos", None)
        for cand in cands:
            infos = ([svc.pool.backend_info(cand)] if explicit or not callable(infos_of)
                     else (infos_of(cand) or [svc.pool.backend_info(cand)]))
            first_why = ""
            for info in infos:
                v = await svc.guardrails.check_paid_call(
                    cand, info, svc.registry.get(cand), RequestGuardState(), eff)
                if v.allowed:
                    model_id = cand
                    if info and info is not infos[0]:
                        _rc.pin_backend(info.get("name"))
                        route_notes.append(f"{cand} via {info.get('name')} "
                                           f"({infos[0].get('name')}: {first_why})")
                    break
                if v.code == "usage_hold" and not _way.on:
                    return _usage_held(v.reason, logger)
                first_why = first_why or str(v.reason)
                logger.record_guardrail(f"denied {cand}"
                                        + (f" on {info.get('name')}" if info and len(infos) > 1
                                           else "") + f": {v.reason}")
                if getattr(v, "retry_after", None):
                    resets.append(v.retry_after)
                paused.append(getattr(v, "code", "") == "paused")
                if v.code == "usage_hold":           # (stopped a moment ago: the next model)
                    _way.held = _way.held or {"reason": first_why, "provider": _un.provider_of(cand)}
                    if _un.provider_of(cand) != "claude":
                        break            # (v0.181.425: another Claude account may go on with it)
            if model_id is not None:
                break
            denials.append(f"{cand}: {first_why}")
        if model_id is None and _way.held:
            _way.left += denials
            return _usage_held(_way.refusal(), logger)
        if model_id is None:
            # Every candidate stopped by a pause switch: say so, so an automated
            # client waits for a human rather than for a budget reset.
            if paused and all(paused):
                return strict_refusal(svc, persona, logger, "paused",
                                      "its route is paused in Foundry ("
                                      + "; ".join(denials)[:500] + ")", denials, status=429)
            return strict_refusal(svc, persona, logger, "budget_denied",
                                  "every model in its route was denied by the usage "
                                  "budget (" + "; ".join(denials)[:500] + ")"
                                  + why_held(svc.pool, *_jl_list(persona.get("model_allowlist"))),
                                  denials, status=429,
                                  retry_after=min(resets) if resets else None)
        if _way.held:
            route_notes.append(f"{_way.held['reason'].split(': ', 1)[0]} → {model_id}, the next model "
                               "on this persona's list")
        if denials:
            route_notes.append("strict route: " + " → ".join(
                [d.split(":")[0] + " denied" for d in denials] + [model_id]))
    elif model_id is not None:
        pass                                          # the main-model ladder chose (above)
    elif pins:
        # Paid-pin priority cascade (prefer_paid persona, e.g. Cline PLAN): try each
        # pinned paid model in pin order — Opus 4.8 -> Sonnet 5 -> ... — each probed
        # with its OWN guardrail state so no credits/paid-call bleed between them.
        # The first one conservation allows wins; if every pinned paid is denied
        # (window/spend exhaustion), degrade to the local fallback below. This is
        # the manual priority order the operator asked for, still fully gated.
        for cand in pins:
            v = await svc.guardrails.check_paid_call(
                cand, svc.pool.backend_info(cand), svc.registry.get(cand),
                RequestGuardState(), eff)
            if v.allowed:
                model_id = cand
                break
            if v.code == "usage_hold":           # the next one of its own list, or it waits
                model_id, _way = await _un.next_own(svc, persona, _need, eff, cand)
                if model_id is None:
                    return _usage_held(_way.refusal() or v.reason, logger)
                break
            logger.record_guardrail(f"denied pinned {cand}: {v.reason}")
            denials.append(f"{cand}: {v.reason}")
        if model_id is None and refuse_local:
            return _refuse_fallback(svc, persona, logger, messages, denials)
        if model_id is None:
            model_id = _local_fallback(svc, persona)
            if model_id is None and _plist.has_list(persona):
                # another model of its own list that is not pinned, before it fails
                model_id = await _own_next(svc, persona, "", user_text, eff)
                if model_id is not None:
                    route_notes.append(f"every pinned paid model is denied → {model_id}, another "
                                       f"model of this persona's own list")
            if model_id is None and _plist.has_list(persona):
                return _list_refusal(svc, persona, logger, messages, denials)
            if model_id is None:
                logger.finish("error", "all pinned paid models denied and no "
                                       "local model is reachable")
                return JSONResponse(
                    {"error": "all pinned paid models denied by the usage/cost "
                              "guardrail and no local model is reachable"},
                    status_code=503)
    else:
        # No paid pins: the original single-pick policy (unpinned / local-first
        # personas, e.g. Cline ACT). allow_paid_first lets a prefer_paid persona
        # start in the paid tier; the guardrail below still enforces conservation.
        model_id = pick_fallback_model(svc.pool, svc.registry, persona, user_text,
                                       allow_paid_first=True)
        if model_id is None and _plist.has_list(persona):
            return _list_refusal(svc, persona, logger, messages)
        if model_id is None:
            logger.finish("error", "no backends reachable")
            if why := why_held(svc.pool, ""):    # nothing but what a paid connection keeps back
                return JSONResponse({"error": f"no model can answer now{why}", "code": "route_unavailable",
                                     "category": "route"}, status_code=503)
            return _model_not_found(model_name, svc)
        # Load-aware: if the chosen local model is busy, try paid (guardrail gates it).
        _picked = model_id
        # a free local model or lane first (free of charge), then a paid model
        model_id, _divert_note = _lanes.divert(svc, persona, model_id, _facts)
        if _divert_note:
            route_notes.append(_divert_note)
            _by_setting = bool(persona.get("divert_when_busy"))
        else:
            model_id = _escalate_if_local_busy(svc, persona, model_id, user_text)
            if model_id != _picked:
                route_notes.append(f"local {_picked} is busy with another request → "
                                   f"escalated to {model_id} (escalate when local busy)")

        verdict = await svc.guardrails.check_paid_call(
            model_id, svc.pool.backend_info(model_id), svc.registry.get(model_id),
            RequestGuardState(), eff)
        if not verdict.allowed:
            # Denied (window exhausted / conserved / spend cap): fall back to a
            # LOCAL model, preferring the persona's allowlisted locals. Only error
            # if literally nothing local is reachable.
            _held = verdict.code == "usage_hold"
            if _held and model_id != _picked and not _un.provider_of(_picked):
                model_id, _by_setting = _picked, False       # its own local model, busy or not
                route_notes.append(f"the one it was to be sent to is stopped → {_picked} after all")
            elif _held:                          # the next one of its own list, or it waits
                model_id, _way = await _un.next_own(svc, persona, _need, eff, model_id)
                if model_id is None:
                    return _usage_held(_way.refusal() or verdict.reason, logger)
        if not verdict.allowed and not _held:
            logger.record_guardrail(f"denied {model_id}: {verdict.reason}")
            if refuse_local:
                return _refuse_fallback(svc, persona, logger, messages,
                                        [f"{model_id}: {verdict.reason}"])
            _denied, _was = f"{model_id}: {verdict.reason}", model_id
            model_id = _local_fallback(svc, persona)
            if model_id is None and _plist.has_list(persona):
                # another model of its own list, before it fails
                model_id = await _own_next(svc, persona, _was, user_text, eff)
                if model_id is not None:
                    route_notes.append(f"{_was} is denied right now → {model_id}, another model "
                                       f"of this persona's own list")
            if model_id is None and _plist.has_list(persona):
                return _list_refusal(svc, persona, logger, messages, [_denied])
            if model_id is None:
                logger.finish("error", verdict.reason)
                return JSONResponse({"error": f"guardrail denied paid call and no "
                                              f"local model is reachable: {verdict.reason}"},
                                    status_code=503)

    # Images on the direct path (audit C5): a model that can't see them is
    # swapped for a vision model on this persona's own route, or the client
    # gets a clear answer instead of a blind (or failing) model call. Any image
    # in the request counts, not just the newest turn, so a conversation stays
    # on one model after a screenshot instead of bouncing (prompt cache).
    if not _by_setting and not _plist.on_list(persona, model_id):
        # the last look before a model is asked: whatever picked it, a persona with a fixed
        # list is not answered from outside it
        return _list_refusal(svc, persona, logger, messages,
                             why=f"the route came to {model_id}, which is not one of them")
    need_vision = _request_has_images(messages)
    if need_vision and _known_blind(svc, model_id):
        from ..budget import BudgetDenied
        try:
            swap, checked = await _vision_route(svc, persona, model_id, user_text, eff, _need)
        except BudgetDenied as e:
            return _usage_held(str(e), logger)
        if swap is None:
            text = (f"{persona['virtual_name']} can't read the attached image: no model on "
                    f"its route can see images ({model_id} can't"
                    + (f"; also checked: {', '.join(checked)[:300]}" if checked else "")
                    + "). Remove the image, or use a vision persona.")
            logger.record_guardrail("image attached but no vision model on the route: "
                                    + model_id)
            if _plist.has_list(persona):
                # its own models or none: said in the reply, and written to the event log
                _plist.record(svc.db, persona, text)
            logger.finish("error", text)
            return _plain_reply(model_name, text, stream)
        route_notes.append(f"image attached: {model_id} can't see images → {swap}")
        model_id = swap
    if not route_notes:
        route_notes.extend(_local_down_notes(svc, model_id))
    why = _un.take_of(svc, model_id)     # its place, and which model its session stays with
    if why:
        return _usage_held(why, logger)
    for n in route_notes:
        logger.record_guardrail(n)
    _lanes.remember(svc, persona, _facts, model_id)
    request_context.note_route(
        served_model=model_id, backend=(svc.pool.backend_info(model_id) or {}).get("name"),
        routing="strict" if strict else "flexible")
    t0 = time.monotonic_ns()
    brain_cfg = svc.config_store.config.agent_brain
    # keep a heavy model warm between turns; a client-sent keep_alive wins
    keep_alive = (client_keep_alive if client_keep_alive is not None
                  else brain_cfg.worker_keep_alive)
    hb = brain_cfg.heartbeat_seconds or 0
    # quiet_narration (data-generation personas): Foundry's own status lines
    # stay out of the reasoning stream; keep-alive frames still flow, empty.
    quiet = bool(persona.get("quiet_narration"))

    def _q(text):
        return None if quiet else text
    # Merge sampling defaults (global < persona < client) + resolve the persona's
    # structured-output format for this worker.
    from .. import sampling
    options = sampling.resolve_options(brain_cfg.sampling_defaults, persona, options)
    # Structured output would force JSON and break a tool-calling turn, so only
    # apply the persona's format when the client isn't driving its own tools.
    # A client-sent Ollama `format` (json / JSON schema) wins over the persona's.
    fmt = None if client_tools else (client_format if client_format is not None
                                     else sampling.resolve_format(persona))
    # Bound the Ollama worker's loaded context to the persona's context_window
    # (capped at the model's trained max). The agent path already did this; the
    # DIRECT path did not, so a client like Cline sending a huge prompt made
    # Ollama cold-load a giant KV cache and time out. The persona bound wins over
    # a larger client-sent num_ctx (prevents client-driven blowups) but yields to
    # a smaller one (never forces MORE context than the client asked for).
    base_options = options

    def _opts_for(mid):
        opts = base_options
        if (svc.pool.backend_info(mid) or {}).get("type") == "ollama":
            nctx = _direct_num_ctx(svc, persona, mid)
            if nctx:
                opts = dict(opts or {})
                client_ctx = opts.get("num_ctx")
                try:
                    client_ctx = int(client_ctx) if client_ctx else 0
                except (TypeError, ValueError):
                    client_ctx = 0
                opts["num_ctx"] = min(nctx, client_ctx) if client_ctx else nctx
        return opts
    options = _opts_for(model_id)
    # Model failover: if the chosen model's backend(s) fail before answering,
    # try the next model this persona's policy allows (paid ones only if the
    # guardrail clears them) instead of returning an error.
    # Computed lazily — only when the first model actually fails. Building it
    # runs guardrail checks for paid alternatives (which can call the Meridian
    # usage endpoint), so doing it up front added latency to EVERY request.
    async def _failover_factory():
        if main_ladder:
            # the next models on the persona's route, in the order chosen above
            lst = [model_id]
            cap = int(getattr(brain_cfg, "main_max_tries", 3) or 3)
            # (asked again when one was left out: after a failure nobody stands in the line)
            for m in _un.way_of(svc, persona, _route, _need).ids if _way.left else main_ladder:
                if m in lst or len(lst) >= cap:
                    continue
                info = svc.pool.backend_info(m)
                if info is None:
                    continue
                v = await svc.guardrails.check_paid_call(m, info, svc.registry.get(m),
                                                         RequestGuardState(), eff, reserve=False)
                if getattr(v, "code", "") == "usage_hold" and not _way.on:
                    break
                if v.allowed:
                    lst.append(m)
            return lst
        lst = await _failover_list(svc, persona, model_id, user_text, eff, need=_need)
        if need_vision:          # an image request fails over to vision models only
            lst = lst[:1] + [m for m in lst[1:] if not _known_blind(svc, m)]
        # v0.181.118: failover never puts a request on a lane it doesn't fit
        lst = lst[:1] + [m for m in lst[1:] if _lanes.fits(svc, m, _facts)]
        return lst
    failover = _LazyFailover(model_id, _failover_factory)
    # Persona MCP tools in direct mode (opt-in per persona by attaching tools):
    # merged with the client's own tools. Calls to a Foundry-owned tool are run
    # here and the model continues; calls to a client tool go back to the
    # client exactly as before. A persona with no MCP tools (e.g. a Cline
    # persona that relies on Cline's own MCP servers) is completely unchanged.
    # A structured-output request (client format, no client tools) is a one-shot
    # JSON answer: the persona's MCP tools are left off so the format can be
    # applied, instead of the tools winning and the schema being dropped.
    # Client brought its own tools: mcp_with_client_tools on the client key,
    # else on the persona, else all, decides which granted tools still ride
    # along (tool_policy).
    mcp_withheld, mcp_mode = 0, ""
    if client_format is not None and not client_tools:
        mcp_defs = {}
    else:
        mcp_defs, mcp_withheld, mcp_mode = _direct_mcp_split(svc, persona, client_tools)
        if main_mode:
            from .. import helpers as _helpers
            _ask = _helpers.tooldef(persona)
            if _ask is not None and _ask.name not in {
                    ((t or {}).get("function") or {}).get("name") for t in (client_tools or [])}:
                mcp_defs = {**mcp_defs, _ask.name: _ask}     # ask_helper, run here
    if mcp_withheld:
        logger.record_guardrail(f"{mcp_withheld} persona MCP tool(s) left out: the client "
                                f"brought {len(client_tools or [])} of its own "
                                f"(MCP tools with client tools, {mcp_mode})")
    all_tools = (list(client_tools or []) + [td.spec() for td in mcp_defs.values()]) or None
    if mcp_defs:
        fmt = None                        # structured output would break tool calls
    from ..guardrails import tool_steps
    tool_cap = int(tool_steps(persona, getattr(brain_cfg, "worker_tool_max_steps", 25) or 25))
    from .. import tool_finder
    if tool_finder.FIND_TOOL in mcp_defs:
        # v0.181.111: rounds spent looking tools up are not task rounds
        tool_cap += tool_finder.FREE_FINDS
    base_convo = prompts.sanitize_history(messages)
    from .. import mixed_rounds
    _mixed_scope = mixed_rounds.scope_for(messages)
    if mcp_defs:
        # persona calls of earlier mixed turns go back into their turns (A4)
        base_convo, _n_mixed = mixed_rounds.restore(svc.db, persona["virtual_name"], base_convo,
                                                    _mixed_scope)
        if _n_mixed:
            log.debug("restored %d mixed tool round(s) for %s", _n_mixed,
                      persona["virtual_name"])
    client_convo = list(base_convo)      # what the client holds (before any trim)
    # v0.181.184: the rules the operator approved and the precedent for this
    # request (precedent.py, shared with the brain's tool loop). Before the
    # context guard below, because a block added after the trim is a block that
    # can push the prompt past the window; after client_convo, because what the
    # client holds is not changed by what we add to the prompt.
    from .. import precedent
    # a client's own request for a summary gets neither: it is no work of its own
    for _pnote in [] if summary_req else await precedent.inject(
            svc, persona, base_convo,
            lambda name: getattr(svc.config_store.config, name, None), logger,
            own_tools=bool(client_tools)):
        route_notes.append(_pnote)
    full_convo = list(base_convo)        # with those blocks, untrimmed: what a fallback is fitted from
    out_cap = _output_cap(svc, persona)
    # Never send more than the model's window (Cline's auto-compact can lag).
    base_convo, _guard_note = _apply_context_guard(svc, persona, model_id, base_convo,
                                                   all_tools, options, logger, out_cap)
    if _guard_note:
        route_notes.append(_guard_note)
    _stuck_note = _compaction_stuck_note(svc, persona, model_id, client_convo,
                                         all_tools, logger)
    if _stuck_note:
        route_notes.append(_stuck_note)
    # Subscription usage (CLIProxyAPI): show where the account stands, so a
    # Plan turn on GPT says e.g. "ChatGPT plus usage: 5-hour 42%, weekly 61%".
    _binfo_u = svc.pool.backend_info(model_id) or {}
    _cu = getattr(svc, "cliproxy_usage", None)
    if _cu is not None and _cu.configured(_binfo_u):
        try:
            _ust = await _cu.model_status(model_id, _binfo_u)
            if _ust.get("note"):
                route_notes.append(_ust["note"])
        except Exception:                                         # noqa: BLE001
            pass
    out_cap = _fit_output_cap(svc, persona, model_id, base_convo, all_tools, out_cap)

    # ---- turn assist (turn_assist.py rules + frontier_assist.py helpers) --------
    # Only for client-tool turns (Cline Act); everything is off unless the
    # persona's `assist` JSON turns it on. See docs/TURN_ASSIST.md.
    from .. import turn_assist as ta, frontier_assist as fa, interventions as iv
    from ..agents import conversation_key as _conv_key
    acfg = ta.config(persona, svc.config_store.config.turn_assist)
    if strict and not acfg.get("strict_frontier"):
        # A strict persona's route is its one backend/model. Frontier helpers
        # (advisor, auditor, escalation advice) would be another model on
        # another subscription, so they stay off unless the persona's assist
        # JSON names them explicitly with strict_frontier: true.
        frontier_wanted = (acfg.get("advisor") or (acfg.get("auditor") or "off") != "off"
                           or acfg.get("supervisor") == "escalate")
        acfg["advisor"] = False
        acfg["auditor"] = "off"
        if acfg.get("supervisor") == "escalate":
            acfg["supervisor"] = "nudge"
        if frontier_wanted and client_tools:
            route_notes.append("strict routing: turn-assist frontier helpers off "
                               "(set assist.strict_frontier to allow them)")
    assist_on = ta.enabled(acfg) and not summary_req and bool(client_tools)
    advisor_on = assist_on and bool(acfg.get("advisor")) and bool(acfg.get("frontier_models"))
    conv_key = _conv_key(messages) if assist_on else ""
    _rid8 = (request_context.request_id() or "")[:8]
    assist_turn_id = None
    assist_visible: list[str] = []     # text the client must keep (advice, verdicts)
    audit_rejections = [0]             # rejections made inside THIS request
    loop_blocks = [0]                  # identical calls blocked inside THIS request
    turn_stats = iv.new_call_stats()   # cache numbers over this request's model calls
    turn_think = ""
    advice = ""                        # the advisor's answer added to this turn's tool result

    def _iv(kind, **kw):
        iv.record(svc.db, conversation_key=conv_key, persona=persona["virtual_name"],
                  model=model_id or "", request_id=_rid8, kind=kind, **kw)

    if assist_on:
        prep = ta.prepare(base_convo, acfg)
        base_convo = prep.messages
        route_notes.extend(prep.notes)
        sup = prep.supervision
        smode = acfg.get("supervisor") or "off"
        start = ta.tail_start(base_convo)
        for f in sup.new:
            _iv("supervisor_" + f.kind, mode=smode, detail=f.detail,
                intervention=(ta._note_for(f, max(sup.level, 1))
                              if smode in ("nudge", "escalate") else ""),
                excerpt=ta._text(base_convo[f.at].get("content"))[-1500:])
        for m in base_convo[start:]:
            t = ta._text(m.get("content"))
            if t.startswith(ta.NOTE_TAG + ": identical"):
                _iv("dedupe", mode="on", detail=t[:300])
            elif "your Luau code, line" in t or "call list_roblox_studios once" in t:
                _iv("roblox", mode="on", detail=t[:300])
        if smode == "escalate" and sup.new:
            if sup.level >= int(acfg.get("sup_escalate_block_at") or 4):
                text = ta.blocked_reply(sup.findings, sup.level)
                _iv("blocked", mode=smode, detail=sup.new[-1].detail, intervention=text)
                logger.finish("ok")
                return _plain_reply(model_name, text, stream)
            if sup.level == int(acfg.get("sup_escalate_advice_at") or 3):
                adv, ans = await fa.auto_advice(svc, acfg, persona, conv_key, base_convo,
                                                sup.new[-1].detail)
                _iv("auto_advice", mode=smode, detail=sup.new[-1].detail, intervention=adv,
                    frontier_model=ans.model if ans else "",
                    prompt_tokens=ans.prompt_tokens if ans else 0,
                    completion_tokens=ans.completion_tokens if ans else 0)
                at, advice = sup.new[-1].at, adv
                base_convo = list(base_convo)
                base_convo[at] = ta._append(base_convo[at], adv)
                if ans:
                    assist_visible.append(adv)
                route_notes.append("🧑‍🏫 supervisor escalation: advisor consulted")
        if prep.think:
            persona = {**persona, "reasoning_effort": prep.think,
                       "force_reasoning_effort": 1, "_think_why": prep.think_why,
                       "_think_src": acfg.get("think_policy") or "adaptive"}
        _evs = ta.events(base_convo, ta.error_rx(acfg))
        _new = [e for e in _evs if e.result_idx >= start]
        assist_turn_id = iv.record_turn(
            svc.db, conversation_key=conv_key, persona=persona["virtual_name"],
            model=model_id, sprint=iv.sprint_of(messages),
            context_tokens=context_guard.estimate(client_convo, all_tools, model_id),
            new_calls=len(_new), new_errors=sum(1 for e in _new if not e.ok),
            total_calls=len(_evs), think=_think_level(svc, model_id, persona, client_think),
            think_why=prep.think_why or "persona")
        turn_think = _think_level(svc, model_id, persona, client_think)
        # Audits and advice get their own rounds instead of taking the model's.
        tool_cap += int(acfg.get("frontier_rounds") or 0)
        if advisor_on:
            all_tools = list(all_tools or []) + [fa.CONSULT_TOOL]
            fmt = None

    async def _assist_after(res, rest, convo, own=None):
        """After a model round with no Foundry-owned calls: pre-judge its client
        calls, audit a final report. Returns (continue, convo, visible, notes, rest).
        own = (calls, results) of a mixed turn's Foundry-owned calls, already
        run: a re-ask keeps them paired in the assistant turn."""
        nonlocal persona
        notes: list[str] = []
        own_calls, own_results = own or ([], [])
        if not assist_on:
            return False, convo, "", notes, rest
        pmode = acfg.get("prejudge") or "off"
        if rest and pmode != "off":
            j = ta.prejudge(rest, acfg)
            for before, after, desc in j.fixes:
                _iv("prejudge_fix", mode=pmode, detail=desc, intervention=after, excerpt=before)
                notes.append(f"✎ pre-judge ({pmode}): {desc}")
            for tc, rule, advice in j.blocked:
                _iv("prejudge_block", mode=pmode, detail=rule,
                    intervention=ta.blocked_result(rule, advice),
                    excerpt=json.dumps(tc.get("arguments"), ensure_ascii=False)[:1500])
                notes.append(f"⛔ pre-judge ({pmode}): {rule}")
            if pmode == "enforce" and j.blocked:
                results = []
                for tc in rest:
                    hit = next(((r, a) for t, r, a in j.blocked if t is tc), None)
                    results.append({"role": "tool", "tool_call_id": tc.get("id"),
                                    "tool_name": tc.get("name"),
                                    "content": ta.blocked_result(*hit) if hit else
                                    f"{ta.NOTE_TAG} pre-judge] not run: another call in the "
                                    f"same turn was blocked. Re-issue it if you still need it."})
                return True, convo + [_assistant_turn(res, own_calls + rest)] + own_results \
                    + results, "", notes, rest
            rest = j.calls
        if rest and (acfg.get("loop_block_at") or acfg.get("loop_block_any_at")):
            hits = ta.loop_check(convo, rest, acfg, ta.error_rx(acfg))
            if hits:
                loop_blocks[0] += 1
                h0 = hits[0]
                text = ta.loop_block_text(h0, acfg)
                _iv("loop_break", mode="on", detail=f"{h0.call.get('name')} ×{h0.repeats}",
                    intervention=text, excerpt=h0.excerpt)
                notes.append(f"🔁 loop-breaker: {h0.call.get('name')} would be call #{h0.repeats} "
                             f"in a row — blocked")
                if loop_blocks[0] > int(acfg.get("loop_block_max") or 2):
                    stop = ta.loop_stop_text(h0)
                    _iv("blocked", mode="loop", detail=stop[:300], intervention=stop)
                    return False, convo, "\n\n" + stop + "\n\n", notes, []
                # the re-ask thinks harder: the model is stuck, a one-off prompt change is worth it
                persona = {**persona, "reasoning_effort": acfg.get("think_escalate") or "high",
                           "force_reasoning_effort": 1, "_think_why": "repeated call blocked",
                           "_think_src": "loop-breaker"}
                blocked = {id(h.call): h for h in hits}
                results = []
                for tc in rest:
                    h = blocked.get(id(tc))
                    results.append({"role": "tool", "tool_call_id": tc.get("id"),
                                    "tool_name": tc.get("name"),
                                    "content": ta.loop_block_text(h, acfg) if h else
                                    f"{ta.NOTE_TAG} loop-breaker] not run: another call in the "
                                    f"same turn was blocked. Re-issue it if you still need it."})
                return True, convo + [_assistant_turn(res, own_calls + rest)] + own_results \
                    + results, "", notes, rest
        amode = acfg.get("auditor") or "off"
        if rest or amode == "off" or not fa.is_final_report(res, summary_req, convo, acfg):
            return False, convo, "", notes, rest
        done_rej = fa.rejections_since_user(convo) + audit_rejections[0]
        cap = int(acfg.get("auditor_max_rejections") or 0)
        a = await fa.audit(svc, acfg, persona, conv_key, convo, res.content or "")
        ftok = dict(frontier_model=a.frontier.model if a.frontier else "",
                    prompt_tokens=a.frontier.prompt_tokens if a.frontier else 0,
                    completion_tokens=a.frontier.completion_tokens if a.frontier else 0)
        report_tail = (res.content or "")[-3000:]
        if a.accepted:
            if a.frontier:
                _iv("audit_accept", mode=amode, detail=a.verdict_text[:1000],
                    excerpt=report_tail, **ftok)
            notes.append("✅ auditor: " + (f"accepted by {a.frontier.model}" if a.frontier
                                          else a.verdict_text)
                         + (f" ({a.note})" if a.note else ""))
            return False, convo, "", notes, rest
        if amode == "enforce" and done_rej < cap:
            audit_rejections[0] += 1
            text = fa.reject_turn(a.verdict_text, done_rej + 1, cap)
            _iv("audit_reject", mode=amode, detail=a.verdict_text[:2000], intervention=text,
                excerpt=report_tail, **ftok)
            notes.append(f"🧾 auditor: NOT ACCEPTED ({done_rej + 1}/{cap})")
            convo = convo + [{"role": "assistant", "content": res.content or ""},
                             {"role": "user", "content": text}]
            return True, convo, "\n\n" + text + "\n\n", notes, rest
        _iv("audit_lint" if not a.frontier else "audit_reject", mode=amode,
            detail=a.verdict_text[:2000], excerpt=report_tail, **ftok)
        if amode == "enforce":
            return False, convo, (f"\n\n{fa.AUDIT_TAG} still not accepted after {cap} "
                                  f"rejections:\n{a.verdict_text}"), notes, rest
        notes.append("🧾 auditor (observe): would reject — "
                     + (a.verdict_text.splitlines() or [""])[0][:200])
        return False, convo, "", notes, rest

    # Images/audio the persona tools make this request (tool_media.py): stored,
    # then shown as links after the final reply.
    media_sink: list = []
    show_media = client_format is None and not summary_req

    async def _exec_foundry_tools(calls: list, narrate=None, convo=None) -> list:
        """Run the Foundry-owned tool calls of one model turn; returns the tool
        messages to append. Failures come back to the model as tool errors
        (it can recover or answer without the tool) instead of aborting."""
        from ..brain.agent import call_tool_rich, _model_has_vision
        limit = int(getattr(brain_cfg, "worker_tool_result_chars", 0) or 24000)
        out = []
        from .. import helpers as _hp
        helped: dict = {}

        def _say(ev):
            if narrate and getattr(ev, "kind", "") == "think" and ev.text:
                narrate("🤝 " + ev.text + "\n")
        if main_ctx is not None:
            main_ctx.messages = convo or base_convo
            main_ctx.media = media_sink
            asks = [c for c in calls if c["name"] == _hp.TOOL and not c.get("arguments_error")
                    and getattr(mcp_defs.get(_hp.TOOL), "server", None) == _hp.SERVER]
            if len(asks) > 1 and getattr(brain_cfg, "helpers_parallel", True):
                async for ev in svc.agent._helpers_together(main_ctx, model_id, asks, eff, helped):
                    _say(ev)
        for tc in calls:
            if advisor_on and tc["name"] == fa.CONSULT_TOOL_NAME:
                if narrate:
                    narrate("🧑‍🏫 consult_senior…\n")
                args = tc.get("arguments") if isinstance(tc.get("arguments"), dict) else {}
                text, ans, why = await fa.consult(svc, acfg, persona, conv_key,
                                                  convo or base_convo, args)
                _iv("advisor", mode="tool", detail=str(args.get("question") or "")[:1000],
                    intervention=text, excerpt=str(args.get("what_i_tried") or "")[:1500],
                    frontier_model=ans.model if ans else "",
                    prompt_tokens=ans.prompt_tokens if ans else 0,
                    completion_tokens=ans.completion_tokens if ans else 0)
                if ans:
                    assist_visible.append(text)
                if narrate:
                    narrate(f"🧑‍🏫 consult_senior → {ans.model if ans else 'unavailable: ' + why}\n")
                out.append({"role": "tool", "name": tc["name"], "tool_call_id": tc.get("id"),
                            "content": text})
                continue
            td = mcp_defs[tc["name"]]
            if main_ctx is not None and td.server == _hp.SERVER and not tc.get("arguments_error"):
                # ask_helper: another model does part of the task (brain/agent.py)
                t_call = time.monotonic()
                if id(tc) in helped:
                    held, took = helped.pop(id(tc))
                    t_call -= took
                else:
                    held = {}
                    async for ev in svc.agent._run_helper(main_ctx, model_id, tc.get("arguments"),
                                                          eff, held):
                        _say(ev)
                text = held.get("text") or "ERROR: the helper returned nothing. Do this part yourself."
                logger.record_tool_call(tc["name"], td.server, int((time.monotonic() - t_call) * 1000),
                                        ok=not text.startswith("ERROR:"), caller=model_id,
                                        arguments=tc.get("arguments"))
                out.append({"role": "tool", "name": tc["name"], "tool_call_id": tc.get("id"),
                            "content": text})
                continue
            if tc.get("arguments_error"):
                out.append({"role": "tool", "name": tc["name"], "tool_call_id": tc.get("id"),
                            "content": f"ERROR: the arguments were not valid JSON "
                                       f"({tc['arguments_error'][:200]}). Call the tool again "
                                       f"with a JSON object matching its schema."})
                continue
            if narrate:
                narrate(f"🔧 {td.server}/{td.mcp_tool}…\n")
            t_call = time.monotonic()
            try:
                rich = await request_context.mcp_attributed(
                    call_tool_rich(svc.mcp, td.server, td.mcp_tool, tc.get("arguments") or {},
                                   sink=media_sink if show_media else None,
                                   persona=persona.get("virtual_name"), progress=narrate),
                    "direct", f"{persona['virtual_name']} · {model_id}")
                dur = int((time.monotonic() - t_call) * 1000)
                logger.record_tool_call(tc["name"], td.server, dur, ok=True, caller=model_id,
                                        arguments=tc.get("arguments"),
                                        executes_code=svc.mcp.executes_code(td.server))
                text = rich.text or "(empty tool result)"
                if main_ctx is not None:
                    dheld: dict = {}
                    async for ev in svc.agent._digest(main_ctx, model_id,
                                                      f"{td.server}/{td.mcp_tool}", text, eff, dheld):
                        _say(ev)
                    text = dheld.get("text") or text
                msg = {"role": "tool", "name": tc["name"], "tool_call_id": tc.get("id"),
                       "content": text[:limit] + (f"\n…[truncated: {len(text) - limit} more chars]"
                                                  if len(text) > limit else "")}
                if rich.images() and _model_has_vision(svc.registry, model_id):
                    msg["images"] = rich.images()[:4]
                if narrate:
                    narrate(f"🔧 {td.server}/{td.mcp_tool} → {len(text)} chars in {dur}ms\n")
            except Exception as e:                            # noqa: BLE001
                dur = int((time.monotonic() - t_call) * 1000)
                from ..errors import describe_exception
                detail = describe_exception(e)
                logger.record_tool_call(tc["name"], td.server, dur, ok=False, error=detail,
                                        caller=model_id, arguments=tc.get("arguments"))
                msg = {"role": "tool", "name": tc["name"], "tool_call_id": tc.get("id"),
                       "content": f"ERROR: tool {td.server}/{td.mcp_tool} failed: {detail[:400]}"}
                if narrate:
                    narrate(f"🔧 {td.server}/{td.mcp_tool} failed: {detail[:120]}\n")
            out.append(msg)
        return out

    own_names = set(mcp_defs) | ({fa.CONSULT_TOOL_NAME} if advisor_on else set())

    def _split_calls(res):
        """(foundry-owned calls, client calls) of one model turn."""
        own = [tc for tc in (res.tool_calls or []) if tc.get("name") in own_names]
        rest = [tc for tc in (res.tool_calls or []) if tc.get("name") not in own_names]
        return own, rest

    def _assistant_turn(res, own):
        return {"role": "assistant", "content": res.content or "",
                "tool_calls": [{"id": tc.get("id"), "type": "function",
                                "function": {"name": tc["name"],
                                             "arguments": tc.get("arguments") or {}}}
                               for tc in own]}

    async def _mixed_turn(res, own, rest, convo, narrate, rnd):
        """A turn with Foundry-owned AND client calls (audit A4): run Foundry's
        now (at the round cap they are answered "not run"), hand the client
        calls back unchanged, and save the persona round so later requests'
        history holds it (mixed_rounds). Same return as _assist_after."""
        if rnd < tool_cap:
            own_results = await _exec_foundry_tools(own, narrate, convo)
        else:
            own_results = [{"role": "tool", "name": tc["name"], "tool_call_id": tc.get("id"),
                            "content": f"NOT RUN: Foundry's tool-round limit ({tool_cap}) "
                                       f"was reached."} for tc in own]
        cont, convo2, vis, notes, rest = await _assist_after(res, rest, convo,
                                                             own=(own, own_results))
        if cont:
            return cont, convo2, vis, notes, rest
        if not rest:
            # the pre-judge left no client call: a plain persona-tool round
            return True, convo + [_assistant_turn(res, own)] + own_results, vis, notes, rest
        mixed_rounds.save(svc.db, persona["virtual_name"], res.tool_calls or [], own_names,
                          own_results, rest, _mixed_scope)
        notes.append(f"🔧 mixed turn: {len(own)} persona tool call(s) run, {len(rest)} client "
                     f"call(s) handed back; the persona results join the next request")
        return False, convo, vis, notes, rest

    def _wrap_up_turns(res, own):
        """The model's last turn, a "not run" result for each of its pending
        Foundry-owned calls (tool calls stay paired), and the wrap-up request."""
        skipped = [{"role": "tool", "name": tc["name"], "tool_call_id": tc.get("id"),
                    "content": f"NOT RUN: Foundry's tool-round limit ({tool_cap}) was reached."}
                   for tc in own]
        return [_assistant_turn(res, own)] + skipped + [{"role": "user",
                                                         "content": _WRAP_UP_PROMPT}]

    last_backend = ""

    async def _run(narrate=None):
        """The worker call(s) + all post-call bookkeeping: one call, or — with
        persona MCP tools — a bounded loop that runs Foundry-owned tool calls
        and re-asks the model. Raises AllBackendsFailed."""
        nonlocal last_backend
        convo = list(base_convo)
        said: list[str] = []          # text / reasoning from earlier tool rounds
        thought: list[str] = []
        wrapping = False              # the extra round after the cap (answer, no tools)
        for rnd in range(tool_cap + 2):
            t_call = time.monotonic_ns()
            res, backend = await svc.pool.chat(
                model_id, convo,
                tools=all_tools, options=options, keep_alive=keep_alive,
                max_tokens=out_cap,
                think=(_summary_think(svc, model_id) if summary_req
                       else _think_for(svc, model_id, persona, client_think)),
                fmt=fmt)
            # Empirical tool-calling reliability: direct dispatch is where worker
            # models actually exercise tool calling (client-supplied tools).
            svc.registry.record_tool_call(model_id, ok=True)
            account_call(logger, svc.registry, svc.pool, model_id, backend, res,
                         svc.meridian_usage)
            telemetry.record_call(
                svc.db, svc.registry, model=model_id, backend=backend, result=res,
                persona=logger.persona, mode=logger.mode,
                wall_ms=(time.monotonic_ns() - t_call) / 1e6,
                max_tokens=out_cap)
            last_backend = backend
            own, rest = _split_calls(res)
            if assist_on:
                iv.note_call(turn_stats, res)
                iv.fill_next(svc.db, conv_key, res.content or "", res.tool_calls or [])
            mixed = False
            if own and rest:
                cont, convo2, vis, anotes, rest = await _mixed_turn(res, own, rest, convo,
                                                                    narrate, rnd)
                for n in anotes:
                    logger.record_guardrail(n)
                    if narrate:
                        narrate(n + "\n")
                if cont:
                    if (res.content or "").strip():
                        said.append(res.content.strip())
                    if vis.strip():
                        said.append(vis.strip())
                    if (res.thinking or "").strip():
                        thought.append(res.thinking.strip())
                    said.extend(assist_visible)
                    assist_visible.clear()
                    convo = convo2
                    continue
                if vis:
                    res.content = (res.content or "") + vis
                said.extend(assist_visible)
                assist_visible.clear()
                own, mixed = [], True       # handled: a client-call turn from here
            if not own and rnd < tool_cap and not mixed:
                cont, convo2, vis, anotes, rest = await _assist_after(res, rest, convo)
                for n in anotes:
                    logger.record_guardrail(n)
                    if narrate:
                        narrate(n + "\n")
                if cont:
                    if (res.content or "").strip():
                        said.append(res.content.strip())
                    if vis.strip():
                        said.append(vis.strip())
                    if (res.thinking or "").strip():
                        thought.append(res.thinking.strip())
                    convo = convo2
                    continue
                if vis:
                    res.content = (res.content or "") + vis
            if own and rnd >= tool_cap and not rest and not wrapping:
                # cap reached with only Foundry-owned calls pending: one more
                # round for the answer instead of ending with interim text
                logger.record_guardrail(f"persona tool loop hit the {tool_cap}-round cap; "
                                        "asked the model for its final answer")
                if narrate:
                    narrate(f"⚠️ tool-round limit ({tool_cap}) reached — asking for the "
                            "final answer\n")
                if (res.content or "").strip():
                    said.append(res.content.strip())
                if (res.thinking or "").strip():
                    thought.append(res.thinking.strip())
                convo = convo + _wrap_up_turns(res, own)
                wrapping = True
                continue
            if not own or rnd >= tool_cap:
                if own:
                    logger.record_guardrail(f"persona tool loop hit the {tool_cap}-round cap"
                                            + ("; still no final answer" if wrapping else ""))
                iv.finish_turn(svc.db, assist_turn_id, res.completion_tokens, turn_stats,
                               conv_key, turn_think, bool(_guard_note))
                res.tool_calls = rest          # never hand Foundry-owned calls to the client
                if own and wrapping:
                    res.content = tr.add_below(res.content, _cap_note(tool_cap))
                # Keep what the model said / reasoned in earlier tool rounds
                # (live streaming shows it as it happens; buffered must too).
                if said:
                    res.content = "\n\n".join(said + [res.content or ""]).strip()
                if thought:
                    res.thinking = "\n".join(thought + [res.thinking or ""]).strip()
                media_md = _media_footer(svc, media_sink)
                if media_md:
                    res.content = tr.add_below(res.content, media_md)
                logger.finish("ok")
                return res
            if (res.content or "").strip():
                said.append(res.content.strip())
            if (res.thinking or "").strip():
                thought.append(res.thinking.strip())
            convo = convo + [_assistant_turn(res, own)] + await _exec_foundry_tools(
                own, narrate, convo)
            said.extend(assist_visible)
            assist_visible.clear()
        raise AllBackendsFailed("persona tool loop ended unexpectedly")

    def _on_error(e: BaseException, finish: bool = True) -> None:
        if "invalid tool call" in str(e):
            svc.registry.record_tool_call(model_id, ok=False)
        if "does not support chat" in str(e).lower():
            svc.registry.mark_embedding(model_id)
        binfo = svc.pool.backend_info(model_id)
        if binfo and binfo.get("type") == "anthropic-compatible":
            note_subscription_failure(svc.meridian_usage, binfo, e)
        if finish:
            logger.finish("error", str(e))

    def _refit_for(mid: str) -> None:
        """v0.181.114: the context guard sized the conversation for the FIRST candidate
        (e.g. Claude's 200k window). When failover moves to another model (NW-1a: Claude
        and GPT budget-denied, local Qwen with 262k served), fit the client's untrimmed
        history to THAT model's window, so a model with room gets the whole history and
        a stable prompt prefix instead of a fresh trim (and a full re-read) every turn.
        It gets what the first model got: the approved rules, the precedent and this turn's
        assist notes; and a reply limit that fits its own window."""
        nonlocal base_convo, out_cap
        cap = _output_cap(svc, persona)
        base_convo, _note = _apply_context_guard(svc, persona, mid, full_convo, all_tools,
                                                 _opts_for(mid), logger, cap)
        if assist_on:
            again = ta.prepare(base_convo, acfg)
            base_convo = again.messages
            if advice and again.supervision.new:
                at = again.supervision.new[-1].at
                base_convo = list(base_convo)
                base_convo[at] = ta._append(base_convo[at], advice)
        out_cap = _fit_output_cap(svc, persona, mid, base_convo, all_tools, cap)
        if _cu is not None:
            _cu.count_call(mid, svc.pool.backend_info(mid) or {})    # it was only checked before

    async def _run_with_failover(narrate=None):
        """_run() over the failover list: a model whose backends all fail is
        recorded and the next allowed model is tried. Re-raises the last error
        when every candidate failed."""
        nonlocal model_id, options
        last = None
        i, prev = -1, None
        while True:
            i += 1
            mid = await failover.get(i)
            if mid is None:
                break
            if i:
                logger.record_guardrail(f"failover: {prev} failed ({str(last)[:120]}) "
                                        f"-> {mid}")
                _failover_event(svc, model_name, prev, str(last), mid)
                if narrate:
                    why = str(last).split(": ", 1)[-1][:160] if last else ""
                    narrate(f"⚠️ {prev} failed" + (f" ({why})" if why else "")
                            + f" — failing over to {mid}\n")
            prev = mid
            model_id, options = mid, _opts_for(mid)
            if i:
                _refit_for(mid)
            try:
                return await _run(narrate)
            except AllBackendsFailed as e:
                if getattr(e, "code", "") == "usage_hold":
                    raise                # it waits; no later model is taken instead
                last = e
                _on_error(e, finish=False)
        raise last if last else AllBackendsFailed("no candidate model")

    def _finalize(res):
        tool_calls = [{**({"id": tc["id"]} if tc.get("id") else {}),
                       "function": {"name": tc["name"], "arguments": tc["arguments"]}}
                      for tc in res.tool_calls] or None
        return tool_calls, _prompt_accounting(
            svc, model_id, res, base_convo, all_tools,
            tr.result_stats(res, time.monotonic_ns() - t0, model=model_id,
                            backend=last_backend), client_convo)

    # LIVE STREAMING (opt-in): forward the worker's tokens as they generate — each
    # chunk is real proof the backend is working, resets the read timeout (no
    # total-time wall), and shows the client typing live. Enabled for local Ollama
    # AND openai-dialect backends (llama.cpp / Unsloth / vLLM / OpenRouter) AND
    # Claude via Meridian — each streams with full tool + reasoning fidelity, and
    # the Claude subscription accounting runs on the stream's done frame.
    binfo0 = svc.pool.backend_info(model_id) or {}
    _btype = binfo0.get("type")
    if brain_cfg.direct_stream and stream and _btype in ("ollama", "openai-compatible",
                                                           "anthropic-compatible"):
        backend_name = binfo0.get("name") or model_id
        _tag = ("local" if _btype == "ollama" else
                "Claude" if _btype == "anthropic-compatible" else
                (binfo0.get("flavor") or "openai"))

        async def sgen():
            nonlocal model_id, options, binfo0, _btype, backend_name
            if note:
                yield tr.chat_chunk(model_name, "", done=False,
                                    thinking=f"⚙️ passthrough ({note}) — {persona['virtual_name']} "
                                             f"policy picked {model_id}\n")
            for n in route_notes:
                yield tr.chat_chunk(model_name, "", done=False, thinking=f"⚠️ {n}\n")
            _rid = (request_context.request_id() or "")[:8]
            yield tr.chat_chunk(model_name, "", done=False,
                                thinking=f"⚙️ {_tag} · {model_id} — streaming… "
                                         f"[{'think: off (compaction summary)' if summary_req else _think_label(svc, model_id, persona, client_think)} · "
                                         f"Foundry {__version__} · req {_rid} · "
                                         f"arrived {walltime.hms(arrived.wall)}]\n")
            if mcp_defs:
                yield tr.chat_chunk(model_name, "", done=False,
                                    thinking=f"🔧 {len(mcp_defs)} persona MCP tool(s) available "
                                             f"alongside {len(client_tools or [])} client tool(s)"
                                             + (f" ({mcp_withheld} left out — {mcp_mode})"
                                                if mcp_withheld else "") + "\n")
            elif mcp_withheld:
                yield tr.chat_chunk(model_name, "", done=False,
                                    thinking=f"🔧 {mcp_withheld} persona MCP tool(s) left out — "
                                             f"the client brought {len(client_tools or [])} "
                                             f"of its own ({mcp_mode})\n")
            hb = float(brain_cfg.direct_stream_heartbeat_seconds or 0)
            stall = float(getattr(brain_cfg, "direct_stream_stall_seconds", 0) or 0)
            pacer = keepalive.Pacer(keepalive.visible_every(brain_cfg))   # one per request
            # before a call's first token: prompt-reading progress lines, and
            # an earlier first "still working" line when there's no progress
            reporter = keepalive.PrefillReporter(
                enabled=bool(getattr(brain_cfg, "prefill_progress_lines", True)))
            fail_reason = ""
            attempt = -1
            while True:
                attempt += 1
                mid = await failover.get(attempt)
                if mid is None:
                    break
                if attempt:
                    logger.record_guardrail(f"failover: {model_id} failed ({fail_reason}) -> {mid}")
                    _failover_event(svc, model_name, model_id, fail_reason, mid)
                    yield tr.chat_chunk(model_name, "", done=False,
                                        thinking=f"⚠️ {model_id} failed"
                                                 + (f" ({fail_reason})" if fail_reason else "")
                                                 + f" — failing over to {mid}\n")
                    model_id, options = mid, _opts_for(mid)
                    binfo0 = svc.pool.backend_info(mid) or {}
                    backend_name = binfo0.get("name") or mid
                    _refit_for(mid)
                produced = False         # any output sent -> no failover possible
                text_chars = think_chars = 0
                shown: list[str] = []            # the text of every round, as the client has it
                convo = list(base_convo)
                err = None
                wrapping = False     # the extra round after the cap (answer, no tools)
                try:
                    for rnd in range(tool_cap + 2):
                        acc_tools: list = []
                        round_text: list[str] = []      # this round's streamed content (for the auditor)
                        final = None
                        ttft_ms = None
                        t_round = time.monotonic_ns()
                        # arrival at Foundry -> sent to the backend (first call only)
                        router_ms = logger.elapsed_ms if (rnd == 0 and attempt == 0) else None
                        sent = walltime.Stamp()
                        _slot = request_context.slot_wait_begin()
                        first_tok_wall = None
                        # status clock = this backend call's start — the same
                        # clock Live's "Models generating now" shows for it
                        hb_start = time.monotonic()
                        _src = svc.pool.chat_stream(
                            model_id, convo,
                            tools=all_tools, options=options, keep_alive=keep_alive,
                            max_tokens=out_cap,
                            think=(_summary_think(svc, model_id) if summary_req
                       else _think_for(svc, model_id, persona, client_think)),
                fmt=fmt)
                        prog: dict = {}
                        reporter.reset()
                        wait_pacer = keepalive.Pacer(keepalive.visible_every(brain_cfg),
                                                     first=keepalive.first_visible(brain_cfg))
                        async for _kind, _payload in _stream_with_heartbeat(
                                _src, hb, hb_start, stall, prog, progress_events=True):
                            if _kind == "progress":
                                # prompt-reading progress before the first
                                # token: a few lines per call, not one per frame
                                _pl = (reporter.line(prog, _payload)
                                       if ttft_ms is None else None)
                                if _pl and not quiet:
                                    yield tr.chat_chunk(model_name, "", done=False,
                                                        thinking=_pl)
                                continue
                            if _kind == "beat":
                                # Keep-alive bytes every beat; a visible status
                                # line only at milestones (30s, 60s, then every
                                # heartbeat_visible_seconds) — not a new line
                                # in the client's thinking panel every 5s.
                                # Nothing produced and no progress report yet
                                # (queued, or no progress support): the first
                                # line comes sooner (heartbeat_first_visible_seconds).
                                _pc = (wait_pacer if ttft_ms is None and not prog.get("prefill")
                                       else pacer)
                                yield tr.chat_chunk(
                                    model_name, "", done=False,
                                    thinking=_pc.line(
                                        f"{_tag} · {model_id}", _payload,
                                        f"sent {walltime.hms(sent.wall)} · "
                                        f"now {walltime.hms(walltime.now())[:8]} UTC · "
                                        + (keepalive.progress_detail(prog)
                                           or (_waiting_detail(svc, model_id)
                                               if ttft_ms is None else "generating"))))
                                continue
                            chunk = _payload
                            if chunk.get("done"):
                                final = chunk
                                continue
                            if chunk.get("tool_calls"):
                                acc_tools.extend(chunk["tool_calls"])   # deliver at done
                            c = chunk.get("content") or ""
                            th = chunk.get("thinking") or ""
                            if (c or th or chunk.get("tool_calls")) and ttft_ms is None:
                                # First generated token of ANY kind — the
                                # time-to-first-token, prefill-dominated.
                                ttft_ms = (time.monotonic_ns() - t_round) / 1e6
                                first_tok_wall = walltime.now()
                            if c or th:
                                produced = True
                                text_chars += len(c)
                                round_text.append(c)
                                shown.append(c)
                                think_chars += len(th)
                                yield tr.chat_chunk(model_name, c, done=False,
                                                    thinking=th or None)
                        final = final or {}
                        finals = acc_tools or (final.get("tool_calls") or [])
                        res = ChatResult.from_done_frame(final, tool_calls=finals)
                        if not res.content and round_text:
                            res.content = "".join(round_text)
                        svc.registry.record_tool_call(model_id, ok=True)
                        account_call(logger, svc.registry, svc.pool, model_id, backend_name, res,
                                     svc.meridian_usage, binfo=binfo0)
                        # The wait for a backend stream / queue slot is Foundry's
                        # time: sent_at, ttft and wall start at the real send.
                        queue_ms = _slot_shift(_slot, sent)
                        if queue_ms:
                            t_round += int(queue_ms * 1e6)
                            if ttft_ms is not None:
                                ttft_ms = max(0.0, ttft_ms - queue_ms)
                            if router_ms is not None:
                                router_ms += queue_ms
                        # Perf + truncation telemetry, per model call.
                        _tl = _timeline(svc, gap, arrived, sent, first_tok_wall,
                                        ttft_ms, t_round, router_ms, model_id)
                        _tl["queue_ms"] = round(queue_ms, 1)
                        telemetry.record_call(
                            svc.db, svc.registry, model=model_id, backend=backend_name,
                            result=res, persona=logger.persona, mode=logger.mode,
                            ttft_ms=ttft_ms, wall_ms=(time.monotonic_ns() - t_round) / 1e6,
                            max_tokens=out_cap, extra=_tl)
                        own, rest = _split_calls(res)
                        if assist_on:
                            iv.note_call(turn_stats, res)
                            iv.fill_next(svc.db, conv_key, res.content or "",
                                         res.tool_calls or [])
                        mixed = False
                        if own and rest:
                            # persona AND client calls in one turn (audit A4)
                            produced = True
                            notes = []
                            # same keep-alive pattern as the plain tool round
                            # below: a long persona tool never goes silent
                            mixed_task = asyncio.ensure_future(_mixed_turn(
                                res, own, rest, convo, notes.append, rnd))
                            t_tools = time.monotonic()
                            tpacer = keepalive.Pacer(keepalive.visible_every(brain_cfg))
                            try:
                                while True:
                                    done_t, _ = await asyncio.wait(
                                        {mixed_task}, timeout=hb if hb > 0 else 15.0)
                                    while notes:
                                        yield tr.chat_chunk(model_name, "", done=False,
                                                            thinking=_q(notes.pop(0)))
                                    if done_t:
                                        break
                                    yield tr.chat_chunk(model_name, "", done=False, thinking=_q(
                                        tpacer.line("🔧 tools", time.monotonic() - t_tools)))
                            finally:
                                if not mixed_task.done():
                                    mixed_task.cancel()   # client went away
                            cont, convo2, vis, anotes, rest = mixed_task.result()
                            for n in anotes:
                                logger.record_guardrail(n)
                                yield tr.chat_chunk(model_name, "", done=False,
                                                    thinking=_q(n + "\n"))
                            while assist_visible:
                                yield tr.chat_chunk(model_name, "\n\n" + assist_visible.pop(0)
                                                    + "\n\n", done=False)
                            if vis:
                                yield tr.chat_chunk(model_name, vis, done=False)
                            if cont:
                                convo = convo2
                                continue
                            own, mixed = [], True
                        if own and rnd < tool_cap:
                            # Foundry-owned tools: run them, feed the results
                            # back, and keep streaming the model's next turn.
                            produced = True
                            notes: list[str] = []
                            # Run them as a task so the stream keeps flowing:
                            # progress lines as they happen, keep-alive bytes
                            # between, so a minutes-long tool (image/music
                            # generation) never looks like a dead connection.
                            tools_task = asyncio.ensure_future(
                                _exec_foundry_tools(own, notes.append, convo))
                            t_tools = time.monotonic()
                            tpacer = keepalive.Pacer(keepalive.visible_every(brain_cfg))
                            try:
                                while True:
                                    done_t, _ = await asyncio.wait(
                                        {tools_task}, timeout=hb if hb > 0 else 15.0)
                                    while notes:
                                        yield tr.chat_chunk(model_name, "", done=False,
                                                            thinking=_q(notes.pop(0)))
                                    if done_t:
                                        break
                                    yield tr.chat_chunk(model_name, "", done=False, thinking=_q(
                                        tpacer.line("🔧 tools", time.monotonic() - t_tools)))
                            finally:
                                if not tools_task.done():
                                    tools_task.cancel()   # client went away
                            convo = convo + [_assistant_turn(res, own)] + tools_task.result()
                            while assist_visible:
                                yield tr.chat_chunk(model_name, "\n\n" + assist_visible.pop(0)
                                                    + "\n\n", done=False)
                            continue
                        if own and not rest and not wrapping:
                            # cap reached with only Foundry-owned calls pending:
                            # one more round for the answer
                            produced = True
                            logger.record_guardrail(
                                f"persona tool loop hit the {tool_cap}-round cap; "
                                "asked the model for its final answer")
                            yield tr.chat_chunk(model_name, "", done=False, thinking=_q(
                                f"⚠️ tool-round limit ({tool_cap}) reached — asking for the "
                                "final answer\n"))
                            convo = convo + _wrap_up_turns(res, own)
                            wrapping = True
                            continue
                        if not own and rnd < tool_cap and not mixed:
                            cont, convo2, vis, anotes, rest = await _assist_after(res, rest, convo)
                            for n in anotes:
                                logger.record_guardrail(n)
                                yield tr.chat_chunk(model_name, "", done=False,
                                                    thinking=_q(n + "\n"))
                            if vis:
                                produced = True
                                yield tr.chat_chunk(model_name, vis, done=False)
                            if cont:
                                produced = True
                                convo = convo2
                                continue
                        iv.finish_turn(svc.db, assist_turn_id, res.completion_tokens, turn_stats,
                                       conv_key, turn_think, bool(_guard_note))
                        if own:
                            logger.record_guardrail(
                                f"persona tool loop hit the {tool_cap}-round cap"
                                + ("; still no final answer" if wrapping else ""))
                        res.tool_calls = rest
                        _tn = _truncation_note(res, out_cap, persona, svc, model_id, options)
                        foot = (not rest and text_chars and client_format is None
                                and not summary_req and route_visible(svc, persona))
                        below = []
                        if own and wrapping:
                            below.append(_cap_note(tool_cap))
                        if _tn and foot:
                            # Under the answer, as text: reasoning after the answer's end
                            # shows as a stray <think> in the clients that need the route line.
                            below.append("\n\n" + _tn.rstrip("\n"))
                            _tn = ""
                        below.append(_media_footer(svc, media_sink))
                        if foot:
                            below.append(route_footer(svc, model_id, backend_name,
                                                      len(logger.models_used)))
                        below = [b for b in below if b]
                        if below:
                            below[0] = tr.fence_end("".join(shown)) + below[0]
                        for b in below:
                            yield tr.chat_chunk(model_name, b, done=False)
                        logger.finish("ok")
                        tcs_out = [{**({"id": t["id"]} if t.get("id") else {}),
                                    "function": {"name": t["name"], "arguments": t["arguments"]}}
                                   for t in rest] or None
                        if _tn:
                            yield tr.chat_chunk(model_name, "", done=False, thinking=_tn)
                        yield tr.chat_chunk(
                            model_name, "", done=True, tool_calls=tcs_out,
                            stats=_prompt_accounting(
                                svc, model_id, res, convo, all_tools,
                                tr.result_stats(res, time.monotonic_ns() - t0,
                                                model=model_id, backend=backend_name),
                                client_convo))
                        client_gap.finished(messages, [t["function"]["name"]
                                                       for t in tcs_out or []])
                        if summary_req:
                            _log_summary_outcome(svc, model_id, text_chars, think_chars,
                                                 res, logger.elapsed_ms)
                        return
                except StreamStalled as e:
                    # The backend went silent (a hung / queued Claude session,
                    # a wedged llama.cpp slot). The upstream request is already
                    # closed; hand the turn to the next allowed model if the
                    # client hasn't seen any output yet.
                    msg = (f"{model_id} produced no output for {e.seconds}s "
                           f"(direct_stream_stall_seconds={int(stall)}) — abandoned")
                    svc.db.log_event("warning", "routing", msg, backend_name)
                    logger.record_guardrail(msg)
                    if not produced and await failover.get(attempt + 1):
                        fail_reason = f"no output for {e.seconds}s"
                        continue
                    logger.finish("error", msg)
                    err = RuntimeError(msg)
                except AllBackendsFailed as e:
                    if not produced and getattr(e, "code", "") != "usage_hold" \
                            and await failover.get(attempt + 1):
                        _on_error(e, finish=False)
                        fail_reason = str(e).split(": ", 1)[-1][:160]
                        continue
                    _on_error(e)      # exhaustion detection, embedding flag, log
                    err = e
                except Exception as e:                            # noqa: BLE001
                    logger.finish("error", str(e))
                    err = e
                # A real error, not reply text: the client shows a failed
                # request (Cline: retry, and automatic compaction when it's a
                # context overflow) instead of treating it as the model's answer.
                if summary_req:
                    try:
                        svc.db.log_event("warning", "compaction",
                                         f"Cline compaction summary via {model_id} FAILED: "
                                         f"{str(err)[:300]} — Cline will report "
                                         f"'Compaction skipped'")
                    except Exception:                            # noqa: BLE001
                        pass
                yield tr.error_chunk(tr.client_error(err)[0])
                return
        out = logged_stream(logger, sgen())
        return StreamingResponse(_quiet_stream(out) if quiet else out,
                                 media_type="application/x-ndjson")

    if not stream:
        try:
            result = await _run_with_failover()
        except AllBackendsFailed as e:
            _on_error(e)
            denied = _budget_denied_response(e)
            if denied is not None:
                return denied
            msg, overflow = tr.client_error(e)
            return JSONResponse({"error": msg}, status_code=400 if overflow else 502)
        tool_calls, stats = _finalize(result)
        msg: dict = {"role": "assistant", "content": result.content}
        if result.thinking:
            msg["thinking"] = result.thinking
        if route_visible(svc, persona) and not summary_req:
            msg["thinking"] = route_reasoning(svc, model_id, last_backend) + (msg.get("thinking") or "")
            if result.content and not tool_calls and client_format is None:
                msg["content"] = tr.add_below(result.content, route_footer(
                    svc, model_id, last_backend, len(logger.models_used)))
        if tool_calls:
            msg["tool_calls"] = tool_calls
        return JSONResponse({"model": model_name, "created_at": tr.now_iso(),
                             "message": msg, "done": True, **tr._stats(stats)})

    async def gen():
        # KEEP-ALIVE: the worker call can run for MINUTES (cold-loading a large
        # model + processing a big context). Poll it with asyncio.wait() (NOT
        # wait_for/shield — that would re-raise the task's exception here and tear
        # the stream, which Cline reports as "stream terminated"), emitting an
        # empty keep-alive chunk every `hb`s so the reverse proxy and client don't
        # idle-timeout the connection.
        notes: list[str] = []
        task = asyncio.create_task(_run_with_failover(narrate=notes.append))
        try:
            _wi = svc.pool.backend_info(model_id) or {}
            btype = _wi.get("type") or ""
            where = ("Claude" if btype == "anthropic-compatible" else
                     "cloud" if _wi.get("subscription") else "local")
            # IMMEDIATE beat so the client shows activity from the first moment (not a
            # silent "thinking…") — in the NATIVE thinking field, so content stays
            # clean. Names WHICH model is answering (local vs Claude).
            if note:
                yield tr.chat_chunk(model_name, "", done=False,
                                    thinking=f"⚙️ passthrough ({note}) — {persona['virtual_name']} "
                                             f"policy picked {model_id}\n")
            for n in route_notes:
                yield tr.chat_chunk(model_name, "", done=False, thinking=f"⚠️ {n}\n")
            if hb:
                yield tr.chat_chunk(model_name, "", done=False,
                                    thinking=f"⚙️ routing to {where} · {model_id} — working… "
                                             f"[{'think: off (compaction summary)' if summary_req else _think_label(svc, model_id, persona, client_think)} · "
                                             f"Foundry {__version__} · req "
                                             f"{(request_context.request_id() or '')[:8]}]\n")
            started = time.monotonic()
            pacer = keepalive.Pacer(keepalive.visible_every(brain_cfg))
            while hb:
                done, _ = await asyncio.wait({task}, timeout=hb)
                if done:
                    break
                while notes:
                    yield tr.chat_chunk(model_name, "", done=False, thinking=notes.pop(0))
                yield tr.chat_chunk(
                    model_name, "", done=False,
                    thinking=pacer.line(f"{where} · {model_id}", time.monotonic() - started))
            # Retrieve the result (or the failure) OUTSIDE the poll loop, so any error
            # becomes a clean in-band message + done, never a torn stream.
            err = None
            try:
                result = await task
            except AllBackendsFailed as e:
                _on_error(e)
                err = str(e)
            except Exception as e:                                # noqa: BLE001
                logger.finish("error", str(e))
                err = str(e)
            while notes:
                yield tr.chat_chunk(model_name, "", done=False, thinking=notes.pop(0))
            if err is not None:
                yield tr.error_chunk(tr.client_error(err)[0])
                return
            tool_calls, stats = _finalize(result)
            _tn = _truncation_note(result, out_cap, persona, svc, model_id, options)
            if _tn:
                yield tr.chat_chunk(model_name, "", thinking=_tn)
            if result.thinking:
                # The model's own reasoning (Claude extended thinking, a local
                # model's think block) — to the native thinking pane, not content.
                yield tr.chat_chunk(model_name, "", thinking=result.thinking)
            _content = result.content
            if route_visible(svc, persona) and not summary_req:
                if not hb:
                    yield tr.chat_chunk(model_name, "", thinking=route_reasoning(
                        svc, model_id, last_backend))
                if _content and not tool_calls and client_format is None:
                    _content = tr.add_below(_content, route_footer(
                        svc, model_id, last_backend, len(logger.models_used)))
            yield tr.chat_chunk(model_name, _content, tool_calls=tool_calls)
            yield tr.chat_chunk(model_name, "", done=True, stats=stats)
        finally:
            # Client went away mid-call (Cline restart, Kilo cancel): stop the
            # backend work instead of letting it run to the end unseen.
            if not task.done():
                task.cancel()
                logger.finish("cancelled", "client disconnected — backend call cancelled")
    out = logged_stream(logger, gen())
    return StreamingResponse(_quiet_stream(out) if quiet else out,
                             media_type="application/x-ndjson")


def _usage_held(why: str, logger) -> JSONResponse:
    """A usage alarm stopped the sprints' Claude work (usage_guard.py): a 429 with its own code,
    so the coordinator keeps the session and goes on with it later."""
    from ..budget import USAGE_HOLD_S, BudgetDenied
    logger.finish("error", why)
    return _budget_denied_response(BudgetDenied(why, "usage_hold", "usage_hold", USAGE_HOLD_S))


def _budget_denied_response(e) -> "JSONResponse | None":
    """A budget ledger denial (or a pause) as a 429 with its code and reset
    time, so clients see a quota refusal rather than a backend failure."""
    from ..budget import BudgetDenied
    if not isinstance(e, BudgetDenied):
        return None
    from ..errors import denial_category
    body = {"error": e.message, "code": e.code, "rule": e.rule,
            "category": denial_category(e.code)}
    headers = {}
    if e.reset_s:
        # a coordinator before v0.181.403 goes by the body and would prompt the session again
        # after this long; the client that asks again by itself goes by the header
        body["reset_seconds"] = 1800 if e.code == "usage_hold" else int(e.reset_s)
        headers["Retry-After"] = str(max(1, int(e.reset_s)))
    return JSONResponse(body, status_code=429, headers=headers)


async def _quiet_stream(agen):
    """Drop Foundry's status lines from the thinking field of each NDJSON
    chunk (the model's own reasoning passes through). A chunk left with no
    content is still sent — it is the keep-alive."""
    async for raw in agen:
        try:
            obj = json.loads(raw)
            msg = obj.get("message") or {}
            th = msg.get("thinking")
            if th:
                kept = prompts.scrub_router_lines(th)
                if kept != th:
                    if kept.strip():
                        msg["thinking"] = kept
                    else:
                        msg.pop("thinking", None)
                    raw = tr._line(obj)
        except Exception:                                         # noqa: BLE001
            pass
        yield raw


# ---- passthrough (raw backend model requested by name) ----------------------------

def _note_exhaustion(svc, model: str, err: BaseException) -> None:
    """A Claude-window-exhaustion-shaped failure from Meridian is real usage
    signal (its quota sources can be blind) — record it on every path."""
    binfo = svc.pool.backend_info(model) or {}
    if binfo.get("type") == "anthropic-compatible":
        try:
            note_subscription_failure(svc.meridian_usage, binfo, err)
        except Exception:
            pass


async def _passthrough_chat(svc, model_name, messages, client_tools, options,
                            stream, user_text, think=None, fmt=None, keep_alive=None):
    """A raw backend model requested by name: no routing, the client's request
    forwarded as-is — tools, options, think, format and keep_alive included —
    with the backend's real stats (durations, done_reason) handed back and the
    call recorded in the Live / Performance telemetry."""
    logger = RequestLogger(svc.db, "", model_name, "passthrough", user_text)
    binfo = svc.pool.backend_info(model_name) or {}
    request_context.note_route(served_model=model_name, backend=binfo.get("name"))
    # A raw model name gets the same usage/spend gate as a persona route. The
    # client named this model, so a denial is a clear 429 (never a silent swap).
    if _is_paid_backend(binfo):
        v = await svc.guardrails.check_paid_call(
            model_name, binfo, svc.registry.get(model_name), RequestGuardState(),
            svc.guardrails.effective(None))
        if not v.allowed:
            from ..budget import BudgetDenied
            logger.record_guardrail(f"denied {model_name}: {v.reason}")
            logger.finish("error", v.reason)
            return _budget_denied_response(BudgetDenied(
                v.reason, "usage_guardrail",
                v.code if v.code in ("paused", "usage_hold") else "budget_denied",
                v.retry_after))
    max_tokens = svc.config_store.config.agent_brain.worker_max_tokens
    t0 = time.monotonic_ns()
    client_messages = messages
    messages, guard_note = _apply_context_guard(svc, None, model_name, messages,
                                                client_tools, options, logger)
    stuck_note = _compaction_stuck_note(svc, None, model_name, client_messages,
                                        client_tools, logger)
    if not stream:
        try:
            result, backend = await svc.pool.chat(
                model_name, messages, tools=client_tools, options=options,
                max_tokens=max_tokens, keep_alive=keep_alive, think=think, fmt=fmt)
        except AllBackendsFailed as e:
            _note_exhaustion(svc, model_name, e)
            logger.finish("error", str(e))
            denied = _budget_denied_response(e)
            if denied is not None:
                return denied
            msg, overflow = tr.client_error(e)
            return JSONResponse({"error": msg}, status_code=400 if overflow else 502)
        account_call(logger, svc.registry, svc.pool, model_name, backend, result,
                     svc.meridian_usage)
        telemetry.record_call(
            svc.db, svc.registry, model=model_name, backend=backend, result=result,
            persona=logger.persona, mode=logger.mode, wall_ms=logger.elapsed_ms,
            max_tokens=max_tokens)
        logger.finish("ok")
        msg: dict = {"role": "assistant", "content": result.content}
        if result.thinking:
            msg["thinking"] = result.thinking
        tool_calls = [{**({"id": tc["id"]} if tc.get("id") else {}),
                       "function": {"name": tc["name"], "arguments": tc["arguments"]}}
                      for tc in result.tool_calls]
        if tool_calls:
            msg["tool_calls"] = tool_calls
        return JSONResponse({"model": model_name, "created_at": tr.now_iso(),
                             "message": msg, "done": True,
                             **tr._stats(_prompt_accounting(
                                 svc, model_name, result, messages, client_tools,
                                 tr.result_stats(result, time.monotonic_ns() - t0,
                                                 model=model_name, backend=backend),
                                 client_messages))})

    async def gen():
        status, error = "ok", ""
        # The backend that will actually serve the stream (first candidate) —
        # logged instead of a placeholder so per-backend perf splits work.
        backend_name = (svc.pool.backend_info(model_name) or {}).get("name") or ""
        ttft_ms = None
        acc_tools: list = []
        final = None
        brain_cfg = svc.config_store.config.agent_brain
        hb = float(brain_cfg.direct_stream_heartbeat_seconds or brain_cfg.heartbeat_seconds or 0)
        pacer = keepalive.Pacer(keepalive.visible_every(brain_cfg))
        start = time.monotonic()
        if guard_note:
            yield tr.chat_chunk(model_name, "", thinking=f"⚠️ {guard_note}\n")
        if stuck_note:
            yield tr.chat_chunk(model_name, "", thinking=f"⚠️ {stuck_note}\n")
        try:
            src = svc.pool.chat_stream(model_name, messages,
                                       tools=client_tools, options=options,
                                       keep_alive=keep_alive, think=think,
                                       max_tokens=max_tokens, fmt=fmt)
            prog: dict = {}
            async for kind, chunk in _stream_with_heartbeat(src, hb, start, 0, prog):
                if kind == "beat":
                    # A raw model reading a long prompt (or writing a long tool
                    # call) sends nothing visible: keep the connection alive.
                    yield tr.chat_chunk(model_name, "",
                                        thinking=pacer.line(
                                            model_name, chunk,
                                            keepalive.progress_detail(prog)
                                            or (_waiting_detail(svc, model_name) if ttft_ms is None
                                                else "")))
                    continue
                if chunk.get("done"):
                    tools = acc_tools or (chunk.get("tool_calls") or [])
                    final = ChatResult.from_done_frame(chunk, tool_calls=tools)
                    account_call(logger, svc.registry, svc.pool, model_name, backend_name,
                                 final, svc.meridian_usage)
                    # Perf + spec/cache telemetry on the raw-passthrough path
                    # too, so a model driven by name (not via a persona) still
                    # shows decode/prefill tok/s, draft acceptance and cache
                    # hit in the live view.
                    telemetry.record_call(
                        svc.db, svc.registry, model=model_name, backend=backend_name,
                        result=final, persona=logger.persona, mode=logger.mode,
                        ttft_ms=ttft_ms, wall_ms=logger.elapsed_ms, max_tokens=max_tokens)
                    continue
                if chunk.get("tool_calls"):
                    acc_tools.extend(chunk["tool_calls"])       # delivered at done
                c, th = chunk.get("content") or "", chunk.get("thinking") or ""
                if (c or th or chunk.get("tool_calls")) and ttft_ms is None:
                    ttft_ms = logger.elapsed_ms
                if c or th:
                    yield tr.chat_chunk(model_name, c, thinking=th or None)
        except AllBackendsFailed as e:
            _note_exhaustion(svc, model_name, e)
            status, error = "error", str(e)
            yield tr.error_chunk(tr.client_error(e)[0])
        finally:
            logger.finish(status, error)
        if status == "error":
            return
        if final is not None:
            tcs = [{**({"id": t["id"]} if t.get("id") else {}),
                                    "function": {"name": t["name"], "arguments": t["arguments"]}}
                   for t in final.tool_calls] or None
            yield tr.chat_chunk(model_name, "", done=True, tool_calls=tcs,
                                stats=_prompt_accounting(
                                    svc, model_name, final, messages, client_tools,
                                    tr.result_stats(final, time.monotonic_ns() - t0,
                                                    model=model_name, backend=backend_name),
                                    client_messages))
        else:
            yield tr.chat_chunk(model_name, "", done=True,
                                stats={"total_duration_ns": time.monotonic_ns() - t0})
    return StreamingResponse(logged_stream(logger, gen()), media_type="application/x-ndjson")


# --------------------------------------------------------------------------- #
# /api/generate (legacy)                                                      #
# --------------------------------------------------------------------------- #

@router.post("/api/generate")
async def generate(request: Request):
    """Legacy completion endpoint, adapted onto /api/chat: the prompt (+system,
    images) becomes a one-turn chat dispatched through _chat_dispatch — so it
    gets identical routing, options / think / format / keep_alive handling,
    telemetry and real response stats — and each chat chunk is re-shaped into
    a generate chunk ("response" instead of "message").

    Ollama's empty-prompt convention is honoured without a model call: an empty
    prompt means "load the model" (done_reason "load"), and with keep_alive 0
    "unload" — clients such as Open WebUI use it to warm/evict models."""
    svc = _svc(request)
    from .. import request_context
    request_context.capture(request.headers)
    body = await request.json()
    model_name = body.get("model") or ""
    stream = body.get("stream", True)
    prompt = body.get("prompt") or ""
    persona = svc.personas.resolve(model_name)      # a retired name -> its stand-in, as in chat
    if persona is None and svc.pool.backend_info(model_name) is None:
        return _model_not_found(model_name, svc)
    denied = _client_model_denied(model_name, persona)
    if denied is not None:
        return denied
    if not prompt and not body.get("images"):
        ka = body.get("keep_alive")
        reason = "unload" if ka in (0, "0", "0s", "0m") else "load"
        return JSONResponse({"model": model_name, "created_at": tr.now_iso(),
                             "response": "", "done": True, "done_reason": reason})
    messages = [{"role": "user", "content": prompt}]
    if body.get("images"):  # /api/generate carries images at the top level
        messages[0]["images"] = body["images"]
    if body.get("system"):
        messages.insert(0, {"role": "system", "content": body["system"]})
    chat_body = {"model": model_name, "messages": messages, "stream": bool(stream)}
    for k in ("options", "format", "think", "keep_alive"):
        if body.get(k) is not None:
            chat_body[k] = body[k]
    resp = await _chat_dispatch(svc, chat_body)

    def _reshape(obj: dict) -> dict:
        if "error" in obj and "message" not in obj:
            return obj                    # Ollama error line: pass through as-is
        msg = obj.get("message") or {}
        out = {"model": model_name, "created_at": obj.get("created_at") or tr.now_iso(),
               "response": msg.get("content") or "", "done": bool(obj.get("done"))}
        if msg.get("thinking"):
            out["thinking"] = msg["thinking"]
        if obj.get("done"):
            for k, v in obj.items():
                if k not in ("message", "model", "created_at", "done"):
                    out[k] = v
        return out

    if isinstance(resp, StreamingResponse):
        async def gen():
            buf = b""
            async for piece in resp.body_iterator:
                buf += piece if isinstance(piece, bytes) else piece.encode("utf-8")
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if line.strip():
                        yield (json.dumps(_reshape(json.loads(line)), ensure_ascii=False)
                               + "\n").encode("utf-8")
            if buf.strip():
                yield (json.dumps(_reshape(json.loads(buf)), ensure_ascii=False)
                       + "\n").encode("utf-8")
        if stream:
            return StreamingResponse(gen(), media_type="application/x-ndjson")
        # stream:false but the path streamed anyway — collapse it.
        parts, thinking, final = [], [], {}
        async for line in gen():
            o = json.loads(line)
            parts.append(o.get("response") or "")
            if o.get("thinking"):
                thinking.append(o["thinking"])
            if o.get("done"):
                final = o
        out = {**final, "response": "".join(parts), "done": True}
        if thinking:
            out["thinking"] = "".join(thinking)
        return JSONResponse(out)
    if resp.status_code != 200:
        return resp
    return JSONResponse(_reshape(json.loads(resp.body)))
