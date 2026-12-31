"""The live Routing Agent (design doc §4.2): a LangGraph loop where every
action is a tool the brain chooses at runtime — never a fixed
plan->code->review pipeline.

LangGraph provides the loop skeleton (StateGraph: brain -> tools -> brain);
model I/O goes through this project's own protocol adapters rather than
langchain provider packages — one shared HTTP layer for brain, pool, and
research keeps dependencies minimal (§2) and the wire behavior identical
everywhere.

Streaming: nodes emit AgentEvents into a queue that `run()` drains as an async
generator — the facade streams "think" events as Ollama's native `thinking`
field (§4.5's intent, corrected to the real wire format) live, while the
graph is still executing.

The graph is built per request (cheap: a handful of node closures) because the
tool set, system prompt, and guardrail state are all request-scoped. This is
also what makes Tool Sync race-free from the agent's perspective: the specs
snapshot taken here is immutable for the request's lifetime.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Optional, TypedDict

from .. import persona_list

from langgraph.graph import END, START, StateGraph

from .. import request_context, telemetry
from ..client_auth import private
from ..connections import why_held
from ..errors import describe_exception
from ..guardrails import GuardrailEngine, RequestGuardState
from ..pool.base import AllBackendsFailed, ContextTooLarge
from ..usage import (MeridianUsage, RequestLogger, account_call, claude_premium_level,
                     is_metered_call, spend_since)
from ..usage import snapshot_of, usage_key
from ..usage_next import aside
from . import prompts
from .client import BrainClient, BrainUnreachable
from .user_intent import detect_model_request

log = logging.getLogger(__name__)

# Context-budget limits (worker output tokens, chars of a tool result fed
# back to the brain) are deployment-specific config, not constants — a 6GB
# local brain and a Claude-class brain need wildly different sizing, and
# getting it wrong shows up as silent context truncation, not an error. See
# AgentBrainConfig in config.py (tool_result_limit_chars /
# mcp_result_limit_chars / worker_max_tokens); editable live from the web UI.


@dataclass
class AgentEvent:
    kind: str          # "think" | "think_raw" | "answer" | "ask_user" | "brain_down" | "error" | "keepalive"
    text: str = ""


# v0.181.372 (11/R1): the persona's effort, sampling, format and output cap for the request
# that is running. They were attributes of the one shared AgentRunner, set only by run(): a
# main-mode request sent none of them, and took whatever the last routed request had left
# there (two at once overwrote each other). A context variable belongs to the request's task.
_REQ: contextvars.ContextVar = contextvars.ContextVar("foundry_agent_request", default={})


@dataclass
class RequestContext:
    persona: Optional[dict]
    messages: list[dict]                 # sanitized conversation, no system msg
    guard: RequestGuardState
    logger: RequestLogger
    pending_question: Optional[str] = None
    # User-directed steering: {"target": display str, "model_ids": [...],
    # "confirmed": True/False/None} — set by detection on a fresh request, or
    # restored from the pending_paid record on a confirmation-reply turn.
    user_model_request: Optional[dict] = None
    # The parsed yes/no from a confirmation reply (None = fresh request or an
    # unclear reply). True also sets guard.user_approved_paid at ctx build.
    paid_confirmation: Optional[bool] = None
    # Images/audio persona tools made this request (tool_media.MediaItem /
    # PendingJob) — appended to the reply as links by the facade.
    media: list = field(default_factory=list)


class AgentState(TypedDict, total=False):
    messages: list
    done: bool


async def call_tool_rich(mcp, server: str, tool: str, args: dict, *, sink=None,
                         persona=None, progress=None, **kw):
    """ToolResult from any MCP manager (falls back to the text-only call).

    sink: a chat path's per-request media list. With it, the call goes through
    tool_media.run_tool — images/audio are stored and queued for the reply,
    long-running servers become tool jobs. tool_job_status always goes there.

    v0.181.249: a "model not installed" refusal (Media_Gen 5.21.1) gets a note for
    the model to relay it and not retry, and the same call again in the same
    request is answered with that refusal without reaching the server.

    v0.181.273: a Media_Gen job report that says STATUS: done gets tool_media.note_done
    (no made-up run time; no unasked offer to take out spoken lines)."""
    from .. import tool_media
    from ..tools.mcp_client import ToolCallError
    held = tool_media.refused_before(server, tool, args)
    if held is not None:
        raise held
    try:
        return tool_media.note_done(await _call_tool_rich(mcp, server, tool, args, sink=sink,
                                                          persona=persona, progress=progress,
                                                          **kw))
    except ToolCallError as e:
        raise tool_media.note_refusal(server, tool, args, e) from None


async def _call_tool_rich(mcp, server: str, tool: str, args: dict, *, sink=None,
                          persona=None, progress=None, **kw):
    from .. import tool_media
    from .. import tool_finder
    svc = getattr(mcp, "foundry_svc", None)
    if server == tool_finder.FINDER_SERVER:
        # find-on-demand: search / run within the persona's granted tools only
        pdict = svc.personas.get(persona) if (svc is not None and persona) else None
        granted = svc.tool_registry.mcp_tools_for_persona(pdict) if pdict else []

        async def _inner(td, a):
            return await call_tool_rich(mcp, td.server, td.mcp_tool or td.name, a, sink=sink,
                                        persona=persona, progress=progress, **kw)
        return await tool_finder.run(granted, tool, args, _inner)
    from .. import media_job_tool
    if svc is not None and (sink is not None or server in (tool_media.JOBS_SERVER,
                                                           media_job_tool.SERVER)):
        return await tool_media.run_tool(svc, mcp, server, tool, args,
                                         sink=sink if sink is not None else [],
                                         persona=persona, progress=progress)
    return await raw_call_tool_rich(mcp, server, tool, args, **kw)


async def raw_call_tool_rich(mcp, server: str, tool: str, args: dict, **kw):
    """The plain MCP call, no media handling."""
    fn = getattr(mcp, "call_tool_rich", None)
    if fn is not None:
        return await fn(server, tool, args, **kw)
    from ..tools.mcp_client import ToolResult
    return ToolResult([{"type": "text", "text": await mcp.call_tool(server, tool, args)}])


def takes_pictures(meta: Optional[dict]) -> bool:
    """Does this model take pictures? The one test for it, for a registry row or a ranked
    candidate: what the backend itself reported (`capabilities`, the probe's word) or the
    `vision` tag (the reference data's, or one set by hand). Every place that routes, steers
    or attaches a picture asks here (v0.181.387: the steer and the worker's attachment read
    the tag alone, so a model whose own backend says it sees was passed over when its tags
    had been edited)."""
    meta = meta or {}
    said = [*_as_list(meta.get("capabilities")), *_as_list(meta.get("tags"))]
    return "vision" in said


def _as_list(value) -> list:
    """A registry field as a list: stored as JSON text, or a list already."""
    return list(value) if isinstance(value, (list, tuple, set)) else _json_list(value)


def _model_has_vision(registry, model_id: str) -> bool:
    return takes_pictures(registry.get(model_id))


def _json_list(value) -> list:
    import json as _json
    try:
        out = _json.loads(value or "[]")
        return out if isinstance(out, list) else []
    except (_json.JSONDecodeError, TypeError):
        return []


def _tool_call_key(name: str, args) -> str:
    """Stable identity of a tool call for the poll guard: same name + same
    arguments = a redundant re-poll (a model 'checking status' in a tight loop
    because it can't sleep)."""
    import json as _json
    try:
        return name + "|" + _json.dumps(args, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return name + "|" + str(args)


def _tool_trail_footer(trail: list) -> str:
    """A compact, transcript-friendly summary of the tool calls + result
    excerpts run this turn — appended to the answer (opt-in per persona) so the
    frontend and the NEXT turn can see e.g. a job id the model would otherwise
    drop from its prose."""
    if not trail:
        return ""
    lines = ["", "---", "_Tool activity:_"]
    for label, res in trail:
        excerpt = " ".join((res or "").split())
        if len(excerpt) > 240:
            excerpt = excerpt[:240] + "…"
        lines.append(f"- `{label}` → {excerpt}")
    return "\n".join(lines)


def _filter_required_tags(ranked: list[dict], persona: Optional[dict]) -> list[dict]:
    """Persona required_tags (Foundry-Vision): when any candidate carries one
    of the required tags, the list is FILTERED to matches — a vision persona
    must not quietly dispatch a text-only model. If nothing matches, the full
    list survives (degrade with options rather than fail with none)."""
    required = _json_list((persona or {}).get("required_tags"))
    if not required:
        return ranked
    def matches(row: dict) -> bool:
        # the tag `vision` is also met by a model whose backend reports that it sees
        return any(t in _json_list(row.get("tags")) or (t == "vision" and takes_pictures(row))
                   for t in required)
    matching = [r for r in ranked if matches(r)]
    return matching or ranked


def _filter_model_allowlist(ranked: list[dict], persona: Optional[dict]) -> list[dict]:
    """Persona model_allowlist: a HARD restriction on which models this persona
    may route to. Empty/unset => no restriction (the brain picks from all
    candidates, the default). One id => effectively locks the persona to that
    model. A few ids => the brain chooses among just those. Matches by exact id
    OR by base name (id without the ':tag'), so 'qwen3.8:27b' in the list also
    admits a 'qwen3.8' row and vice-versa.

    v0.181.387: there is no way out of the list. When none of the allow-listed
    models is among the candidates, the result is empty and the request fails
    with a message that names the persona (persona_list.py); it used to go on
    with every other model."""
    allow = _json_list((persona or {}).get("model_allowlist"))
    if not allow:
        return ranked
    allowset = set(allow)
    def permitted(row: dict) -> bool:
        rid = row.get("id") or ""
        return rid in allowset or rid.split(":")[0] in allowset or any(
            a.split(":")[0] == rid.split(":")[0] for a in allowset)
    matching = [r for r in ranked if permitted(r)]
    if not matching:
        log.warning("persona %s model_allowlist %s matched no reachable model",
                    (persona or {}).get("virtual_name"), allow)
    return matching


def _steer_vision_when_images(ranked: list[dict], messages: list[dict],
                              persona: Optional[dict] = None) -> list[dict]:
    """When the request actually carries an image, ANY persona's candidates
    are filtered to models that take pictures (not just Foundry-Vision) — routing a
    photo to a text-only model is always wrong. Degrades to the full list if
    no such candidate is reachable (the brain's marker still tells it
    images exist, so it can say so instead of hallucinating)."""
    if not any(m.get("images") for m in messages if m.get("role") == "user"):
        return ranked
    matching = [r for r in ranked if takes_pictures(r)]
    if matching or not persona_list.has_list(persona):
        return matching or ranked
    # a persona with a fixed list: its own models, or none. One whose backend reported
    # what it can do, and not pictures, is known not to see; one that reported nothing is
    # tried as before.
    return [r for r in ranked if not _as_list(r.get("capabilities"))]


def _json_obj(value) -> dict:
    import json as _json
    try:
        out = _json.loads(value or "{}")
        return out if isinstance(out, dict) else {}
    except (_json.JSONDecodeError, TypeError):
        return {}


def estimate_tokens(text: str) -> int:
    """Rough token count (~4 chars/token) — no tokenizer dependency in the
    tree, and a heuristic is enough for a fit/no-fit gate. Same basis as the
    ranking gate's min_context estimate, so the two agree."""
    return max(1, len(text or "") // 4)


# High-precision refusal phrases. Ollama exposes no structured safety/refusal
# signal (a decline is just ordinary text content), so refusal is detected by
# language — but ONLY in the head of the response, where a genuine refusal
# leads with its decline, to avoid false positives on long legitimate answers
# that merely mention a limitation partway through.
_REFUSAL_MARKERS = (
    "i can't help", "i cannot help", "i can't assist", "i cannot assist",
    "i can't provide", "i cannot provide", "i can't create", "i cannot create",
    "i can't generate", "i cannot generate", "i can't write", "i cannot write",
    "i won't help", "i will not help", "i won't be able to", "i'm not able to",
    "i am not able to", "i'm unable to", "i am unable to", "i must decline",
    "i have to decline", "i must refuse", "i cannot comply", "i can't comply",
    "cannot fulfill", "can't fulfill", "unable to fulfill",
    "against my guidelines", "against my programming",
    "i'm sorry, but i can't", "i'm sorry but i can't", "i'm sorry, i can't",
    "i apologize, but i can't", "i apologize but i can't",
    "i'm not comfortable", "i am not comfortable", "not appropriate for me to",
    "i must refrain", "i cannot in good conscience",
)


def _looks_like_refusal(text: Optional[str]) -> bool:
    if not text:
        return False
    head = text.strip().lower()[:400]
    return any(m in head for m in _REFUSAL_MARKERS)


def _apply_pins(ranked: list[dict], persona: Optional[dict]) -> list[dict]:
    """Reorder candidates so the persona's pinned_models lead, in pin order,
    marked _pinned for the prompt's [PINNED] group. Pins absent from the
    reachable set are silently skipped — pinning never invents a backend."""
    import json as _json
    try:
        pinned = _json.loads((persona or {}).get("pinned_models") or "[]")
    except (_json.JSONDecodeError, TypeError):
        pinned = []
    if not pinned:
        return ranked
    by_id = {r["id"]: r for r in ranked}
    front = [{**by_id[p], "_pinned": True} for p in pinned if p in by_id]
    pinned_set = {r["id"] for r in front}
    return front + [r for r in ranked if r["id"] not in pinned_set]


def _flag_if_not_chat(registry, model_id: str, err: BaseException) -> bool:
    """A backend replying "does not support chat" (an embedding model routed for
    generation) is authoritative — flag it embedding-only so it's dropped from
    chat candidacy from here on. Returns True the first time it flags a model."""
    if "does not support chat" in str(err).lower():
        try:
            return registry.mark_embedding(model_id)
        except Exception:
            log.exception("failed to flag %s as embedding-only", model_id)
    return False


def _prefer_loaded(ranked: list[dict], loaded_ids: set[str]) -> list[dict]:
    """Float already-in-VRAM candidates to the front (marked _loaded for the
    prompt), preserving their relative order. Every candidate here is already an
    ACCEPTABLE fit for the category (ranked_for_category produced it), so keeping
    a warm one avoids a slow unload/reload without dropping below the bar. Pins
    still lead — an explicit pin outranks "happens to be loaded". Opt-in via the
    persona's prefer_loaded flag."""
    if not loaded_ids:
        return ranked
    warm, cold = [], []
    for r in ranked:
        if r.get("id") in loaded_ids:
            warm.append({**r, "_loaded": True})
        else:
            cold.append(r)
    if not warm:
        return ranked
    # Keep any pinned rows ahead of merely-loaded ones.
    pins = [r for r in warm + cold if r.get("_pinned")]
    pin_ids = {r["id"] for r in pins}
    warm = [r for r in warm if r["id"] not in pin_ids]
    cold = [r for r in cold if r["id"] not in pin_ids]
    return pins + warm + cold


def _mark_user_requested(ranked: list[dict], model_ids: list[str],
                         registry, persona: Optional[dict] = None) -> list[dict]:
    """Float the user's explicitly-requested models to the very front (above
    pins — the user's own words outrank persona defaults), marked
    _user_requested for the prompt's [REQUESTED BY THE USER] group. A
    requested model that ranking dropped (limit, vision steer, tag filter) is
    recovered from the registry — an explicit request must not vanish because
    a heuristic filtered it."""
    # (a persona with a fixed list: only its own models, whoever asks)
    wanted = [m for m in model_ids if m and persona_list.on_list(persona, m)]
    if not wanted:
        return ranked
    by_id = {r["id"]: r for r in ranked}
    front = []
    for mid in wanted:
        row = by_id.get(mid) or {**(registry.get(mid) or {}), "id": mid}
        front.append({**row, "_user_requested": True})
    wanted_set = set(wanted)
    return front + [r for r in ranked if r["id"] not in wanted_set]


@contextlib.contextmanager
def plain_replies():
    """Calls made in here do not answer in the persona's output format: a judge, a check and a
    prepared spec have a form of their own, and one forced into the persona's schema has no
    verdict in it (which counted as "adequate")."""
    before = _REQ.get() or {}
    _REQ.set({**before, "format": None})
    try:
        yield
    finally:
        _REQ.set({**(_REQ.get() or {}), "format": before.get("format")})


WORKER_TOOL_FAILURES = 3      # failed tool calls a worker may read before its tools are withdrawn


class AgentRunner:
    def __init__(self, brain: BrainClient, pool, tool_registry, model_registry,
                 guardrails: GuardrailEngine, meridian_usage: MeridianUsage,
                 research=None):
        self.brain = brain
        self.pool = pool
        self.tool_registry = tool_registry
        self.model_registry = model_registry
        self.guardrails = guardrails
        self.meridian_usage = meridian_usage
        self.research = research

    # ------------------------------------------------- per-request settings --

    def _set_request(self, persona: Optional[dict]) -> None:
        """This request's persona settings for its worker calls: reasoning_effort over the
        global default (see _think_for), sampling options (global < persona), structured-
        output format, and the output cap (max_output_tokens, else worker_max_tokens)."""
        from .. import sampling
        p = persona or {}
        try:
            cap = int(p.get("max_output_tokens") or 0)
        except (TypeError, ValueError):
            cap = 0
        _REQ.set({"effort": p.get("reasoning_effort"),
                  "sampling": sampling.resolve_options(
                      getattr(self.brain.cfg, "sampling_defaults", {}), persona, None),
                  "format": sampling.resolve_format(persona),
                  "cap": cap if cap > 0 else 0})

    def _req_get(self, key: str):
        return (_REQ.get() or {}).get(key)

    def _req_put(self, key: str, value) -> None:
        _REQ.set({**(_REQ.get() or {}), key: value})

    _req_effort = property(lambda self: self._req_get("effort"),
                           lambda self, v: self._req_put("effort", v))
    _req_sampling = property(lambda self: self._req_get("sampling"),
                             lambda self, v: self._req_put("sampling", v))
    _req_format = property(lambda self: self._req_get("format"),
                           lambda self, v: self._req_put("format", v))

    @property
    def _out_cap(self) -> int:
        return int(self._req_get("cap") or self.brain.cfg.worker_max_tokens or 8192)

    def _fit_cap(self, model_id: str, messages: list, tools=None,
                 persona: Optional[dict] = None) -> int:
        """The output cap, lowered so prompt + reply fit the model's window, as the direct
        path does (facade _fit_output_cap): Strata and vLLM refuse a max_tokens that cannot
        fit, and a persona's 32K-65K cap cannot near a full context. Never below 1024."""
        cap = self._out_cap
        try:
            from .. import context_guard
            window = self._num_ctx_for(persona, model_id) or \
                (self.model_registry.get(model_id) or {}).get("context_length")
            if not window:
                return cap
            est = context_guard.estimate(messages, tools, model_id)
        except Exception:                                         # noqa: BLE001
            return cap
        room = int((window - est) * 0.95) - 256
        return cap if room >= cap or room < 1024 else room

    # ------------------------------------------------------------------ run --

    async def run(self, ctx: RequestContext) -> AsyncIterator[AgentEvent]:
        queue: asyncio.Queue[Optional[AgentEvent]] = asyncio.Queue()
        self._set_request(ctx.persona)

        def emit(kind: str, text: str = "") -> None:
            queue.put_nowait(AgentEvent(kind, text))

        # Narration policy (§4.5, tightened per operator preference): stream a
        # <think> line for every wait point and decision — routed requests take
        # longer than a direct model call, and the narration is simultaneously
        # the user's progress indicator and the first debugging artifact.
        if persona_list.has_list(ctx.persona) and not persona_list.keep(
                ctx.persona, self.pool.available_models()):
            # its own models or none (persona_list.py): with none of them reachable there is
            # nothing for the router model to ask, and its own words are not this persona's
            msg = persona_list.message(ctx.persona, persona_list.unreachable(self.pool, ctx.persona))
            persona_list.record(self.model_registry.db, ctx.persona, msg)
            yield AgentEvent("error", msg)
            return
        emit("think", "Analyzing request and checking available backends...")
        system, specs, info = await self._build_context(ctx)
        attached = self._attached_images(ctx)
        emit("think",
             f"Persona {info['persona_name']} ({info['category']}): "
             f"{info['n_models']} candidate models across {info['n_backends']} "
             f"healthy backend(s). Claude window: {info['meridian_note']}."
             + (f" {len(attached)} image(s) attached — steering to vision-capable "
                f"models." if attached else ""))
        for tb in info.get("tiebreaks", []):
            emit("think", f"Tiebreaker — {tb}.")
        if info.get("user_request_note"):
            emit("think", info["user_request_note"])
        graph, flags = self._build_graph(ctx, emit, system, specs)

        max_steps = self.guardrails.effective(ctx.persona)["max_steps_per_request"]

        # The brain's chat template (Ornith, and most instruct templates)
        # requires exactly one system message, strictly first. Clients like
        # AnythingLLM send their own workspace system message in the history;
        # prepending ours on top of it 400s the backend. Their system content
        # is NOT dropped — _build_context folds it into the router's own
        # system prompt; only ctx.messages keeps the original (the static
        # fallback forwards the raw conversation and should keep it).
        #
        # Large messages are also previewed down to user_input_preview_chars
        # for the BRAIN's view only (input-side twin of the tool-result cap:
        # a 23k-char pasted file otherwise blows the brain's context before
        # its first routing decision). ctx.messages stays untouched — workers
        # get the full original via include_full_user_message, and the static
        # fallback forwards the raw conversation.
        non_system = self._preview_for_brain(
            [m for m in ctx.messages if m.get("role") != "system"])

        async def runner() -> None:
            try:
                await graph.ainvoke(
                    {"messages": non_system, "done": False},
                    config={"recursion_limit": 4 * max_steps + 16})
                if not flags["finalized"]:
                    emit("answer", flags["last_tool_result"]
                         or "The routing agent finished without producing an answer — "
                            "please retry.")
            except BrainUnreachable as e:
                emit("brain_down", str(e))
            except Exception as e:  # any other bug degrades to an error answer
                log.exception("agent loop crashed")
                emit("error", f"Router error: {e}")
            finally:
                queue.put_nowait(None)

        task = asyncio.create_task(runner())
        try:
            while True:
                ev = await queue.get()
                if ev is None:
                    break
                yield ev
            await task
        finally:
            # Consumer gone (client disconnected): stop the agent loop and its
            # model calls instead of finishing unseen.
            if not task.done():
                task.cancel()

    # ------------------------------------------------- brain-view previewing --

    def _preview_for_brain(self, messages: list[dict]) -> list[dict]:
        """Truncate oversized message contents for the brain's view only, with
        an explicit notice — without it a small brain assumes the preview IS
        the message. The newest user message's notice additionally names the
        include_full_user_message flag, the delivery mechanism that gets the
        complete original to whichever worker the brain dispatches.

        Image handling: the brain NEVER sees image bytes (a single base64
        image would blow its context like the 23k-char paste did) — the
        images field is stripped from its view and replaced with a marker
        naming the delivery mechanism. ctx.messages keeps the originals for
        workers and the static fallback."""
        limit = self.brain.cfg.user_input_preview_chars
        last_user_idx = max((i for i, m in enumerate(messages)
                             if m.get("role") == "user"), default=-1)
        out = []
        for i, m in enumerate(messages):
            content = m.get("content") or ""
            if m.get("images"):
                n = len(m["images"])
                m = {k: v for k, v in m.items() if k != "images"}
                content = (content
                           + f"\n[ATTACHED: {n} image(s) — bytes hidden from you. "
                             f"Route to a vision-capable model (candidates tagged "
                             f"'vision') and set include_images=true on your ask_* "
                             f"call so the worker receives them. Vision-tagged "
                             f"workers also receive them automatically.]")
            if len(content) <= limit:
                out.append({**m, "content": content})
                continue
            if i == last_user_idx:
                notice = (f"\n...[preview truncated at {limit} of {len(content)} "
                          f"chars to fit your context. The COMPLETE message will be "
                          f"appended verbatim to your worker prompt if you set "
                          f"include_full_user_message=true on your ask_* call.]")
            else:
                notice = (f"\n...[preview truncated at {limit} of {len(content)} "
                          f"chars — older history, full text retained in the "
                          f"conversation record.]")
            out.append({**m, "content": content[:limit] + notice})
        return out

    def _full_last_user_message(self, ctx: RequestContext) -> str:
        for m in reversed(ctx.messages):
            if m.get("role") == "user":
                return m.get("content") or ""
        return ""

    @staticmethod
    def _attached_images(ctx: RequestContext) -> Optional[list]:
        """Images from the newest user message that carries any (originals
        live in ctx.messages — the brain only ever saw the marker)."""
        for m in reversed(ctx.messages):
            if m.get("role") == "user" and m.get("images"):
                return m["images"]
        return None

    # -------------------------------------------------------- request context --

    async def _build_context(self, ctx: RequestContext) -> tuple[str, list[dict], dict]:
        persona = ctx.persona
        category = (persona or {}).get("benchmark_category") or "general_chat"
        available = self.pool.available_models()
        # Multi-signal within-tier ranking (see ranked_for_category):
        #  - tool-attached personas blend tool_calling reliability, so a strong
        #    tool-caller isn't out-ranked on the primary category alone (found
        #    live: Foundry-Chat -> qwen3-14b over the stronger ornith:35b);
        #  - content policy is NOT a ranking input: a permissive model ranks on
        #    merit like any other, and the request-level refusal fallback (in
        #    _execute_tool) pulls a permissive model in only when a standard one
        #    actually declines a specific request. Only an explicit front-door
        #    persona (prefer_permissive) floats permissive models to the top;
        #  - a persona can override signal weights (e.g. weight latency);
        #  - a large request gates out models whose context can't hold it.
        has_tools = bool(_json_list((persona or {}).get("preferred_mcp_tools")))
        overrides = _json_obj((persona or {}).get("selection_weights"))
        permissive_mode = "prefer" if (persona or {}).get("prefer_permissive") else "neutral"
        approx_tokens = sum(len(m.get("content") or "")
                            for m in ctx.messages) // 4
        min_context = approx_tokens + 1024 if approx_tokens > 2000 else None
        ranked = self.model_registry.ranked_for_category(
            category, **self._own(persona, available),
            blend_tool_calling=has_tools, weights=overrides or None,
            permissive_mode=permissive_mode, min_context=min_context)
        tool_name_for = {t.model_id: t.name for t in self.tool_registry.enabled()
                         if t.kind == "model" and t.model_id}

        # Real window state goes into the prompt so the brain factors current
        # usage pressure into tier choice (§4.7) — the guardrail check at
        # dispatch remains the hard stop.
        meridian_note = "no Claude/subscription backend configured"
        from ..pool.internal import usable
        from ..user_access import gate as access_gate
        g = access_gate()                  # v0.181.426: only what this caller may use
        shut = g.shut() if g is not None else set()
        for s in getattr(self.pool, "backends_of_type", lambda t: [])("anthropic-compatible"):
            if s.config.name in shut:
                continue
            if usable(s):
                snap = await snapshot_of(self.meridian_usage, s.config)
                meridian_note = (snap["note"] if snap["available"]
                                 else f"EXHAUSTED — do not route to Claude ({snap['note']})")
                break
            meridian_note = f"backend {s.config.name} currently unreachable"

        # Persona candidate shaping, in order: dynamic vision steer (an
        # attached image beats any persona default), required-tag filter
        # (Vision), then pins on top. Permissive preference/avoidance is handled
        # inside ranked_for_category (within-tier) so it respects tier order.
        ranked = _steer_vision_when_images(ranked, ctx.messages, persona)
        ranked = _filter_required_tags(ranked, persona)
        ranked = _filter_model_allowlist(ranked, persona)
        ranked = _apply_pins(ranked, persona)
        # Keep the VRAM warm: if the persona opts in, prefer a model already
        # loaded on the backend over an equally-acceptable one that would force a
        # reload. Marks _loaded so the brain sees which candidates are warm.
        if (persona or {}).get("prefer_loaded"):
            ranked = _prefer_loaded(ranked, await self.pool.loaded_models())

        # User-directed steering: an EXPLICIT "use claude/opus/<model>" in the
        # user's message overrides the free-first default. Detection is
        # deterministic (regex, not the brain — a small brain following prose
        # rules proved unreliable for exactly this). A fresh directive replaces
        # any restored one: the user may change their mind in a confirmation
        # reply. Paid dispatch still passes the confirmation gate + guardrails.
        detected = detect_model_request(self._full_last_user_message(ctx),
                                        list(available.keys()))
        if detected:
            resolved = self._resolve_user_request(detected)
            if resolved:
                resolved["confirmed"] = ctx.paid_confirmation
                ctx.user_model_request = resolved
        if ctx.user_model_request:
            ranked = _mark_user_requested(
                ranked, ctx.user_model_request.get("model_ids") or [],
                self.model_registry, persona)

        # Metered spend vs caps rides into the prompt too — without it the
        # brain knows window pressure but not dollar pressure.
        caps = self.guardrails.effective(persona)
        spend_note = "; ".join(
            f"${spend_since(self.model_registry.db, mod):.2f} of "
            f"${cap:.2f} {label} cap used"
            for cap, mod, label in (
                (caps.get("daily_spend_cap_usd"), "-1 day", "daily"),
                (caps.get("weekly_spend_cap_usd"), "-7 days", "weekly"))
            if cap is not None) or None

        # Client/workspace system messages can't ride along in the message list
        # (the brain template demands a single, first system message) — carry
        # their content inside our system prompt instead so the brain can honor
        # them and relay them when writing worker prompts.
        client_system = "\n\n".join(
            m.get("content") or "" for m in ctx.messages
            if m.get("role") == "system" and (m.get("content") or "").strip())
        system = prompts.build_system_prompt(
            persona, ranked, tool_name_for, meridian_note, ctx.pending_question,
            client_system=client_system or None,
            user_request=ctx.user_model_request, spend_note=spend_note)
        # Snapshot: core tools + this persona's view of the dynamic set. Tool
        # Sync may swap the registry mid-request; this request keeps its list.
        core = prompts.CORE_TOOL_SPECS
        if self._not_its_own_words(ctx):
            # its own question would not be sent (see ask_user below): it is not offered one,
            # so an unclear request goes to one of the persona's models instead
            core = [sp for sp in core
                    if ((sp.get("function") or sp).get("name") if isinstance(sp, dict) else "")
                    != "ask_user"]
        specs = core + self._own_specs(
            persona, self.tool_registry.specs_for_persona(persona))
        info = {
            "persona_name": (persona or {}).get("virtual_name", "(none)"),
            "category": category,
            "n_models": len(available),
            "n_backends": len({b for names in available.values() for b in names}),
            "meridian_note": meridian_note,
            # Auditable named-benchmark tiebreaks (surfaced as narration).
            "tiebreaks": [r["_tiebreak"] for r in ranked if r.get("_tiebreak")],
            "user_request_note": self._user_request_note(ctx),
        }
        return system, specs, info

    @staticmethod
    def _user_request_note(ctx: RequestContext) -> Optional[str]:
        """One narration line for user-directed steering, per its state."""
        if not ctx.user_model_request:
            return None
        target = ctx.user_model_request.get("target", "a specific model")
        confirmed = ctx.user_model_request.get("confirmed")
        if confirmed is True:
            return (f"User confirmed spending paid usage — dispatching to "
                    f"{target}.")
        if confirmed is False:
            return (f"User declined the paid-usage warning — staying on free "
                    f"local models instead of {target}.")
        return (f"User explicitly requested {target} — steering to it (paid "
                f"usage will ask for confirmation first if the window is tight).")

    def _resolve_user_request(self, req: dict) -> Optional[dict]:
        """Map a detected request onto reachable models. Tier/claude requests
        match subscription backends by the Claude ladder (cheapest first, so
        'use claude' honors the request at the lowest adequate tier); 'paid'
        matches anything non-free. Returns None only when the request names a
        specific model that isn't reachable AND nothing else matches — an
        unmatchable request is dropped rather than steering to a guess."""
        available = list(self.pool.available_models().keys())

        def is_sub(mid: str) -> bool:
            # Subscription cloud backends: Meridian and CLIProxyAPI-style proxies.
            info = self.pool.backend_info(mid) or {}
            return info.get("type") == "anthropic-compatible" or bool(info.get("subscription"))

        def is_paid(mid: str) -> bool:
            if is_sub(mid):
                return True
            meta = self.model_registry.get(mid) or {}
            return (meta.get("relative_cost_tier") not in (None, "free")
                    or is_metered_call(self.pool.backend_info(mid), meta))

        kind = req.get("kind")
        if kind == "model":
            mid = req["target"]
            if mid not in available:
                return None
            return {"target": mid, "model_ids": [mid],
                    "paid": is_paid(mid), "confirmed": None}
        if kind == "tier":
            ids = sorted(m for m in available
                         if is_sub(m) and claude_premium_level(m) == req["level"])
            target = f"Claude {req['target'].capitalize()}"
        elif kind == "claude":
            ids = sorted((m for m in available if is_sub(m)),
                         key=claude_premium_level)
            target = "Claude"
        else:  # generic paid
            ids = sorted(m for m in available if is_paid(m))
            target = "a paid model"
        if not ids:
            # Named a tier/paid model but none is reachable: still surface the
            # request so the brain can SAY it can't be honored, rather than
            # silently routing local as if the user never asked.
            return {"target": target, "model_ids": [],
                    "paid": True, "confirmed": None}
        return {"target": target, "model_ids": ids, "paid": True,
                "confirmed": None}

    # --------------------------------------------------------------- the graph --

    def _build_graph(self, ctx: RequestContext, emit, system: str, specs: list[dict]):
        flags: dict[str, Any] = {"finalized": False, "last_tool_result": "",
                                 "nudged": False, "tool_trail": []}
        effective = self.guardrails.effective(ctx.persona)

        async def brain_node(state: AgentState) -> AgentState:
            verdict = self.guardrails.check_step(ctx.guard, effective)
            if not verdict.allowed:
                emit("think", f"Guardrail fired: {verdict.reason}. Finalizing with what we have.")
                ctx.logger.record_guardrail(verdict.reason)
                emit("answer", flags["last_tool_result"]
                     or "I hit the routing step limit before completing this request — "
                        "please retry or simplify it.")
                flags["finalized"] = True
                return {"done": True}
            ctx.guard.steps += 1
            ctx.logger.steps = ctx.guard.steps
            emit("think", f"Consulting routing brain ({self.brain.cfg.model or 'brain'}, "
                          f"step {ctx.guard.steps}/{effective['max_steps_per_request']})...")

            def _on_retry():
                emit("think", "Brain produced a malformed tool call — retrying once "
                              "with corrective feedback...")
                # Empirical tool-calling reliability: a malformed call is a
                # data point against the brain model itself.
                self.model_registry.record_tool_call(self.brain.cfg.model, ok=False)

            t0 = time.monotonic()
            result = await self._with_heartbeat(
                self.brain.chat([{"role": "system", "content": system}]
                                + state["messages"], tools=specs, on_retry=_on_retry),
                emit, f"the routing brain ({self.brain.cfg.model or 'brain'})")
            took = time.monotonic() - t0
            if result.tool_calls:
                self.model_registry.record_tool_call(self.brain.cfg.model, ok=True)

            msg: dict = {"role": "assistant", "content": result.content or ""}
            if result.tool_calls:
                msg["tool_calls"] = [
                    {"id": tc["id"], "type": "function",
                     "function": {"name": tc["name"], "arguments": tc["arguments"]}}
                    for tc in result.tool_calls]
                names = ", ".join(tc["name"] for tc in result.tool_calls)
                emit("think", f"Brain decided in {took:.1f}s → {names}")
                if result.content.strip():
                    # Free-text alongside tool calls = the brain explaining its
                    # choice (prompt rule 10); surface it as narration.
                    emit("think", result.content.strip())
                return {"messages": state["messages"] + [msg]}

            # No tool call at all: the brain tried to author an answer in
            # prose (or returned nothing). Its role forbids that — nudge it
            # ONCE, structurally, back toward delegation. This is the code-
            # level enforcement of prompt rule 2; prose alone proved
            # insufficient (a 9B brain confidently "answered" a current-events
            # question from stale training data).
            if not flags["nudged"]:
                flags["nudged"] = True
                flags["prose"] = (result.content or "").strip()
                emit("think", f"Brain replied in prose instead of dispatching "
                              f"({took:.1f}s) — redirecting it to delegate to a "
                              f"worker model...")
                new = state["messages"] + ([msg] if (result.content or "").strip() else [])
                new.append({"role": "user", "content":
                            "(router) You replied with prose instead of a tool call. "
                            "You must not author answers yourself — your knowledge is "
                            "stale and unverifiable. Dispatch the task to a worker via "
                            "an ask_<model> tool, then forward its output with "
                            "return_to_user(use_last_result=true) — or call ask_user "
                            "if the request is genuinely ambiguous."})
                return {"messages": new}
            return {"messages": state["messages"] + [msg]}

        async def tools_node(state: AgentState) -> AgentState:
            msgs = list(state["messages"])
            done = False
            from .. import tool_finder
            calls = msgs[-1].get("tool_calls") or []
            if calls and all(tc["function"]["name"] == tool_finder.FIND_TOOL for tc in calls) \
                    and flags.get("free_finds", 0) < tool_finder.FREE_FINDS:
                # v0.181.111: looking a tool up is not a step of the task; a turn that only
                # searched gives its routing step back (at most FREE_FINDS times)
                flags["free_finds"] = flags.get("free_finds", 0) + 1
                ctx.guard.steps = max(0, ctx.guard.steps - 1)
            for tc in msgs[-1].get("tool_calls") or []:
                name = tc["function"]["name"]
                args = tc["function"].get("arguments") or {}
                if not isinstance(args, dict):
                    args = {}
                result_text, finalize = await self._execute_tool(
                    name, args, ctx, emit, flags, effective)
                if finalize:
                    done = True
                    break
                # Truncation here caps only what the BRAIN sees — the full
                # result is preserved in flags["last_tool_result"] and reaches
                # the user via return_to_user(use_last_result=true). The
                # explicit truncation notice matters: without it a small brain
                # assumes the preview IS the output and retypes it, truncated.
                limit = self.brain.cfg.tool_result_limit_chars
                if name == tool_finder.FIND_TOOL:
                    limit = max(limit, tool_finder.RESULT_CHARS)   # schemas arrive whole
                if len(result_text) > limit:
                    result_text = (
                        result_text[:limit]
                        + f"\n...[preview truncated at {limit} of {len(result_text)} "
                          f"chars to fit your context. The COMPLETE output is stored "
                          f"and will reach the user verbatim if you call "
                          f"return_to_user with use_last_result=true.]")
                msgs.append({"role": "tool", "content": result_text,
                             "tool_call_id": tc.get("id"), "name": name})
            return {"messages": msgs, "done": done}

        def route_after_brain(state: AgentState) -> str:
            if state.get("done") or flags["finalized"]:
                return "end"
            last = state["messages"][-1]
            if last.get("role") == "user":
                # brain_node appended a nudge correction — give it another try
                return "brain"
            if last.get("tool_calls"):
                return "tools"
            # Prose again even after the nudge: accept it rather than loop
            # forever, but say plainly (to the user and the log) that this
            # answer bypassed the worker-model path — that transparency is the
            # difference between a quiet lie and a flagged degradation.
            content = (last.get("content") or "").strip()
            if self._not_its_own_words(ctx):
                # a persona with a fixed list is answered by its own models: what one of them
                # said, when one was asked; never the router model's own words
                own = flags.get("last_model_result") or flags["last_tool_result"]
                if own:
                    emit("think", "The router model answered in its own words; the last result "
                                  "is sent, as this persona's model list asks.")
                    ctx.logger.record_guardrail("the router model's own words were not sent: the "
                                                "last result of the persona's own model is")
                    emit("answer", own)
                else:
                    self._router_words_refused(ctx, emit)
                flags["finalized"] = True
                return "end"
            if content:
                emit("think", "Brain insisted on answering directly — forwarding its "
                              "answer. Note: NOT produced or verified by a worker model.")
                ctx.logger.record_guardrail("brain answered directly (prose, post-nudge)")
            if not content and not flags["last_tool_result"] and flags.get("prose"):
                # v0.181.134: asked to delegate, the brain then said nothing. Its first
                # reply is better than "no answer"; it is flagged the same way.
                emit("think", "The brain gave no second reply — forwarding its first one. "
                              "Note: NOT produced or verified by a worker model.")
                ctx.logger.record_guardrail("brain answered directly (prose, nothing after the nudge)")
            emit("answer", content or flags["last_tool_result"] or flags.get("prose")
                 or "The routing agent produced no answer — please retry.")
            flags["finalized"] = True
            return "end"

        def route_after_tools(state: AgentState) -> str:
            return "end" if state.get("done") or flags["finalized"] else "brain"

        g = StateGraph(AgentState)
        g.add_node("brain", brain_node)
        g.add_node("tools", tools_node)
        g.add_edge(START, "brain")
        g.add_conditional_edges("brain", route_after_brain,
                                {"tools": "tools", "end": END, "brain": "brain"})
        g.add_conditional_edges("tools", route_after_tools, {"brain": "brain", "end": END})
        return g.compile(), flags

    # ---------------------------------------------------------- tool execution --

    async def _execute_tool(self, name: str, args: dict, ctx: RequestContext,
                            emit, flags: dict, effective: dict) -> tuple[str, bool]:
        """Returns (tool_result_text, finalize). Tool failures come back as
        ERROR strings the brain can react to — never exceptions that kill the
        request (§4.3: the agent decides whether to fall back a tier)."""

        # ---- core tools (fixed, intrinsic — §4.2) ----
        if name == "return_to_user":
            # Outcome-based escalation (cross-cutting spec §2): before a LOCAL
            # answer is delivered, the persona's configured judge decides
            # adequate/inadequate. Inadequate converts this return_to_user
            # into a tool result instructing the brain to escalate — normal
            # tier selection takes it from there. Judged at most once.
            judge_mode = (ctx.persona or {}).get("outcome_judge")
            if (judge_mode and not flags.get("judged")
                    and flags.get("last_worker_local")
                    and flags.get("last_tool_result")):
                flags["judged"] = True
                adequate, reasoning, judge_desc = await self._judge_outcome(
                    ctx, emit, flags, judge_mode, effective)
                if not adequate:
                    emit("think", f"Outcome judge ({judge_desc}): INADEQUATE — "
                                  f"escalating. {reasoning}")
                    ctx.logger.record_guardrail(
                        f"outcome judge escalation ({judge_desc}): {reasoning[:200]}")
                    return (f"OUTCOME JUDGE ({judge_desc}) found the local answer "
                            f"INADEQUATE: {reasoning} Escalate now: dispatch a "
                            f"higher-tier model per the SELECTION PROCEDURE (set "
                            f"include_full_user_message=true if the user message "
                            f"was truncated), then forward its result with "
                            f"return_to_user(use_last_result=true)."), False
                emit("think", f"Outcome judge ({judge_desc}): adequate — "
                              f"delivering the local answer. {reasoning}")
            answer = str(args.get("answer") or "")
            if self._not_its_own_words(ctx):
                # a persona with a fixed list (persona_list.py): the answer is what one of its
                # own models said, else what a tool returned; never the router model's own text
                # (asked to forward the last result: that one, also when it is a tool's and a
                # model spoke before it; else the model's words come first)
                forward = bool(args.get("use_last_result")) and bool(flags["last_tool_result"])
                own = ((flags["last_tool_result"] if forward else "")
                       or flags.get("last_model_result") or flags["last_tool_result"])
                if not own:
                    self._router_words_refused(ctx, emit)
                    flags["finalized"] = True
                    return "", True
                if forward:
                    emit("think", f"Forwarding the worker's full output verbatim "
                                  f"({len(own)} chars).")
                if answer.strip() and not args.get("use_last_result"):
                    emit("think", "The router model wrote an answer of its own. This persona has a "
                                  "model list, so what its own model (or a tool) returned is sent.")
                    ctx.logger.record_guardrail("the router model's own answer was not sent: the "
                                                "last result of the persona's own model is")
                answer, args = own, {**args, "use_last_result": False}
            if args.get("use_last_result") or not answer.strip():
                if flags["last_tool_result"]:
                    emit("think", f"Forwarding the worker's full output verbatim "
                                  f"({len(flags['last_tool_result'])} chars).")
                answer = flags["last_tool_result"] or answer
            answer = await self._maybe_review(ctx, emit, answer, effective)
            final = answer.strip() or "(empty answer)"
            if (ctx.persona or {}).get("expose_tool_trail"):
                final += _tool_trail_footer(flags["tool_trail"])
            emit("answer", final)
            flags["finalized"] = True
            return "", True

        if name == "ask_user":
            if self._not_its_own_words(ctx):
                # a question to the user is the router model's own text too: what one of the
                # persona's models said (else what a tool returned) is the answer, and only
                # with neither does the request fail
                own = flags.get("last_model_result") or flags["last_tool_result"]
                if not own:
                    self._router_words_refused(ctx, emit)
                    flags["finalized"] = True
                    return "", True
                emit("think", "The router model asked a question of its own. This persona has a "
                              "model list, so what its own model (or a tool) returned is sent.")
                ctx.logger.record_guardrail("the router model's own question was not sent: the "
                                            "last result of the persona's own model is")
                final = str(own).strip() or "(empty answer)"
                if (ctx.persona or {}).get("expose_tool_trail"):
                    final += _tool_trail_footer(flags["tool_trail"])
                emit("answer", final)
                flags["finalized"] = True
                return "", True
            question = str(args.get("question") or "Could you clarify what you need?")
            emit("ask_user", question)
            flags["finalized"] = True
            return "", True

        if name == "refine_prompt":
            original = str(args.get("request") or "")
            if not original:
                original = self._full_last_user_message(ctx)
            # refine works on a preview too — it tightens intent, it doesn't
            # need (and the brain can't afford) the full pasted payload.
            original = original[:self.brain.cfg.user_input_preview_chars]
            emit("think", "Refining the request before dispatch...")
            try:
                refined = (await self.brain.complete(
                    prompts.REFINE_INSTRUCTION.format(request=original))).strip()
            except BrainUnreachable:
                raise
            if not refined:
                return "Refinement produced nothing; proceed with the original request.", False
            # §4.2/§4.5: the refined prompt MUST stream before dispatch, so
            # drift is visible while it's still correctable.
            emit("think", f'Refined prompt: "{refined}"')
            return f"Refined request (use this as the prompt):\n{refined}", False

        if name == "request_model_research":
            model_name = str(args.get("model_name") or "")
            queued = bool(self.research and model_name and self.research.enqueue(model_name))
            emit("think", f"Queued background research on {model_name}."
                 if queued else f"Research for {model_name!r} not queued (disabled or duplicate).")
            return ("Research queued — non-blocking; proceed with conservative assumptions "
                    "(unknown capability, moderate cost) for this request."), False

        # ---- dynamic tools (Tool Sync, §4.2) ----
        from .. import tool_finder
        if tool_finder.is_finder(ctx.persona) and name not in (tool_finder.FIND_TOOL,
                                                               tool_finder.CALL_TOOL):
            real = self.tool_registry.get(name)
            if real is not None and real.kind == "mcp":
                # find-on-demand persona calling a tool by name without foundry_call_tool:
                # run it through the finder, which checks the persona's grants
                args, name = {"name": name, "arguments": args}, tool_finder.CALL_TOOL
        tool = self.tool_registry.get(name)
        if tool is None:
            emit("think", f"Tool {name} is no longer available (backend change mid-request).")
            return (f"ERROR: tool {name} is no longer available — its backend went "
                    f"offline or the model was removed. Choose a different model."), False

        if tool.kind == "model" and not persona_list.on_list(ctx.persona, tool.model_id):
            own = ", ".join(persona_list.fixed(ctx.persona))[:300]
            emit("think", f"{tool.model_id} is not one of this persona's own models; not asked.")
            ctx.logger.record_guardrail(f"not on the persona's model list: {tool.model_id}")
            return (f"DENIED: {tool.model_id} is not on this persona's model list ({own}). "
                    f"Ask one of its own models."), False

        if tool.kind == "model":
            model_id = tool.model_id
            meta = self.model_registry.get(model_id)
            backend_info = self.pool.backend_info(model_id)

            # Paid-usage confirmation gate (user-directed requests only): the
            # user explicitly asked for this model, so instead of a silent
            # guardrail denial when the window is tight, PAUSE and ask them in
            # chat — their informed "yes" then bypasses tier conservation for
            # this request (never the dollar caps). Runs before check_paid_call
            # so asking never burns the paid-call counter.
            umr = ctx.user_model_request or {}
            if (model_id in (umr.get("model_ids") or ())
                    and ctx.paid_confirmation is None
                    and not ctx.guard.user_approved_paid):
                warn = await self._user_paid_warning(model_id, backend_info,
                                                     meta, effective)
                if warn:
                    question = (
                        f"You asked to use {umr.get('target', model_id)}, but "
                        f"{warn} Continue with {model_id} anyway? Reply "
                        f"\"yes\" to proceed or \"no\" to use a free local "
                        f"model instead.")
                    prompts.store_pending_paid(
                        self.model_registry.db, ctx.messages,
                        {"target": umr.get("target", model_id),
                         "model_ids": umr.get("model_ids") or [model_id]})
                    ctx.logger.record_guardrail(
                        f"paid-usage confirmation requested for {model_id}")
                    emit("think", f"{model_id} was explicitly requested but "
                                  f"paid usage is tight — pausing to confirm "
                                  f"with the user before spending.")
                    emit("ask_user", question)
                    flags["finalized"] = True
                    return "", True

            verdict = await self.guardrails.check_paid_call(
                model_id, backend_info, meta, ctx.guard, effective)
            if getattr(verdict, "code", "") == "usage_hold" and not self._passes_on(ctx.persona):
                emit("error", verdict.reason)
                flags["finalized"] = True
                return "", True
            if not verdict.allowed:
                emit("think", f"Guardrail blocked {model_id}: {verdict.reason}")
                ctx.logger.record_guardrail(f"denied {model_id}: {verdict.reason}")
                return f"DENIED by guardrail: {verdict.reason}", False

            prompt = str(args.get("prompt") or "")
            if not prompt.strip():
                return f"ERROR: ask tool called with an empty prompt.", False
            if args.get("include_full_user_message"):
                # Delivery half of the input-preview mechanism: the brain only
                # saw a capped preview of a large user message, so the
                # complete original rides to the worker here — mirroring how
                # use_last_result preserves full tool output for the user.
                full = self._full_last_user_message(ctx)
                if full:
                    emit("think", f"Attaching the user's complete original message "
                                  f"({len(full)} chars) to the worker prompt.")
                    prompt = (prompt + "\n\n--- FULL ORIGINAL USER MESSAGE "
                                       "(verbatim) ---\n" + full)
            # Image delivery, mirroring include_full_user_message: explicit
            # flag OR automatic for vision-tagged workers — a brain that
            # forgets the flag must not strand the photo.
            images = self._attached_images(ctx)
            if images:
                is_vision = takes_pictures(meta)
                if args.get("include_images") or is_vision:
                    emit("think", f"Attaching the user's {len(images)} image(s) "
                                  f"to the worker call.")
                else:
                    images = None
            emit("think", f"Routing to {model_id}"
                          + (f" via {backend_info['name']}" if backend_info else "")
                          + " — waiting on generation (long tasks can take a few minutes)...")
            t0 = time.monotonic()
            try:
                result, backend_name = await self._with_heartbeat(
                    self._dispatch_worker(model_id, prompt, images=images,
                                          persona=ctx.persona, emit=emit),
                    emit, model_id)
            except ContextTooLarge as e:
                # Distinct from a backend failure: the request is too big for
                # THIS model — steer the brain to a larger-context one rather
                # than let it retry the same too-small model.
                emit("think", f"{model_id} can't hold this request — {e}. "
                              f"Routing to a larger-context model.")
                ctx.logger.record_guardrail(f"context too large for {model_id}")
                return (f"ERROR: {e}. Choose a model with a LARGER context window "
                        f"(small-context models are de-prioritized for this "
                        f"request), or shorten/summarize the input first."), False
            except AllBackendsFailed as e:
                emit("think", f"All backends failed for {model_id} after "
                              f"{time.monotonic() - t0:.0f}s — the brain will pick "
                              f"an alternative.")
                return (f"ERROR: {e}. Pick a different model or finish with "
                        f"what you already have."), False
            # Request-level permissive fallback: content policy is NOT a ranking
            # input, so a standard model may be routed a request it declines. If
            # THIS response is a refusal and the model isn't already permissive,
            # retry once on the best permissive model — the one job permissive
            # models exist for. Retry-once-then-degrade, like the pipeline's
            # cold-load fix; never a loop.
            if (_looks_like_refusal(result.content)
                    and (meta or {}).get("content_policy") != "permissive"):
                category = (ctx.persona or {}).get("benchmark_category") or "general_chat"
                alt = self._best_permissive(category, exclude=model_id, persona=ctx.persona)
                if alt is None:
                    emit("think", f"{model_id} declined this request and no permissive "
                                  f"model is reachable — returning its response.")
                else:
                    alt_meta = self.model_registry.get(alt)
                    alt_info = self.pool.backend_info(alt)
                    alt_verdict = await self.guardrails.check_paid_call(
                        alt, alt_info, alt_meta, ctx.guard, effective)
                    if not alt_verdict.allowed:
                        emit("think", f"{model_id} declined; permissive fallback {alt} "
                                      f"blocked by guardrail ({alt_verdict.reason}) — "
                                      f"returning the original response.")
                    else:
                        emit("think", f"{model_id} declined this request. Retrying once "
                                      f"on the best permissive model ({alt}) — permissive "
                                      f"models are kept for exactly this case...")
                        try:
                            alt_result, alt_backend = await self._with_heartbeat(
                                self._dispatch_worker(alt, prompt, images=images,
                                                      persona=ctx.persona),
                                emit, alt)
                            if _looks_like_refusal(alt_result.content):
                                emit("think", f"{alt} also declined — delivering the "
                                              f"original response.")
                            else:
                                model_id, meta, backend_info = alt, alt_meta, alt_info
                                result, backend_name = alt_result, alt_backend
                        except AllBackendsFailed as e:
                            emit("think", f"Permissive fallback {alt} failed "
                                          f"({describe_exception(e)}) — delivering the "
                                          f"original response.")
            if result.thinking:
                # The worker's own reasoning, scrubbed/collected at dispatch —
                # narration for the user's thought panel, never answer content.
                emit("think", f"[{model_id} reasoning] {result.thinking[:2000]}"
                              + ("…" if len(result.thinking) > 2000 else ""))
            cost = self._account(ctx, model_id, backend_name, result)
            flags["last_tool_result"] = result.content
            flags["last_model_result"] = result.content       # what a model said (not a tool's output)
            # Tracked for the outcome judge: only LOCAL answers get judged
            # (escalated answers already cost paid budget — judging them again
            # would spend more to second-guess the expensive tier).
            flags["last_worker_model"] = model_id
            flags["last_worker_local"] = bool(
                backend_info and backend_info.get("type") == "ollama")
            emit("think", f"{model_id} responded in {time.monotonic() - t0:.0f}s "
                          f"({len(result.content)} chars"
                          + (f", ~${cost:.4f}" if cost else "") + ").")
            return result.content or "(model returned empty output)", False

        # tool.kind == "mcp"
        ex_code = self.tool_registry.mcp.executes_code(tool.server)
        emit("think", (f"⚠ Executing code via {tool.server}/{tool.mcp_tool} "
                       f"(sandboxed)..." if ex_code
                       else f"Calling MCP tool {tool.server}/{tool.mcp_tool}..."))
        t0 = time.monotonic()
        try:
            rich = await self._with_heartbeat(
                request_context.mcp_attributed(
                    call_tool_rich(self.tool_registry.mcp, tool.server, tool.mcp_tool, args,
                                   sink=ctx.media,
                                   persona=(ctx.persona or {}).get("virtual_name"),
                                   progress=lambda line: emit("think", line.rstrip())),
                    "brain", (ctx.persona or {}).get("virtual_name") or ""),
                emit, f"MCP tool {tool.server}/{tool.mcp_tool}")
            out = rich.text
        except Exception as e:
            detail = describe_exception(e)
            dur_ms = int((time.monotonic() - t0) * 1000)
            # Per-call visibility (spec item 5): the request_log row shows
            # which tools this request tried, and the Events entry makes
            # MCP-server failures diagnosable separately from backend/model
            # failures — same layer that logs backend_pool warnings.
            ctx.logger.record_tool_call(tool.mcp_tool, tool.server, dur_ms,
                                        ok=False, error=detail, arguments=args,
                                        executes_code=ex_code)
            self.model_registry.db.log_event(
                "warning", "mcp",
                f"tool {tool.server}/{tool.mcp_tool} failed after {dur_ms / 1000:.1f}s",
                detail)
            emit("think", f"MCP tool {name} failed after {dur_ms / 1000:.1f}s: {detail}")
            return f"ERROR: MCP tool {name} failed: {detail}", False
        dur_ms = int((time.monotonic() - t0) * 1000)
        ctx.logger.record_tool_call(tool.mcp_tool, tool.server, dur_ms, ok=True,
                                    arguments=args, executes_code=ex_code)
        emit("think", f"MCP tool {tool.server}/{tool.mcp_tool} completed in "
                      f"{dur_ms / 1000:.1f}s ({len(out)} chars).")
        if name == tool_finder.FIND_TOOL:
            # a tool search: its schemas must arrive whole (never the 2k MCP preview), and
            # it is not an answer the user should get via use_last_result
            return out[:tool_finder.RESULT_CHARS] or "(no tools found)", False
        flags["last_tool_result"] = out  # media artifacts (URLs) forward via use_last_result
        flags["tool_trail"].append((tool.mcp_tool, out))   # answer footer (opt-in)
        flags["last_worker_local"] = False  # MCP results aren't judged
        return out[:self.brain.cfg.mcp_result_limit_chars] or "(empty MCP result)", False

    # ------------------------------------------------- keep-alive heartbeat --

    async def _with_heartbeat(self, coro, emit, label: str):
        """Await a long call while emitting periodic 'still working' narration.

        Found live: a failover-then-cold-load chain took 422s and produced a
        real answer (request_log says ok), but the client/reverse-proxy had
        long since closed the idle connection. Raising proxy timeouts can't
        keep up with worst-case chains; flowing bytes can — every heartbeat
        resets NPM's and the client's idle clocks. heartbeat_seconds=0
        disables (UI brain card)."""
        from .. import keepalive
        hb = float(self.brain.cfg.heartbeat_seconds or 0)
        task = asyncio.ensure_future(coro)
        if hb <= 0:
            return await task
        t0 = time.monotonic()
        pacer = keepalive.Pacer(keepalive.visible_every(self.brain.cfg))
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=hb)
                if done:
                    return task.result()
                # keep-alive bytes every beat; a visible line only at milestones
                line = pacer.line(label, time.monotonic() - t0)
                if line:
                    emit("think", line.rstrip("\n"))
                else:
                    emit("keepalive", "")
        except asyncio.CancelledError:
            task.cancel()
            raise

    async def _heartbeat_events(self, task: asyncio.Task, label: str):
        """Pipeline flavor of _with_heartbeat: async generators can't emit
        into the queue, so keep-alives are YIELDED as events until `task`
        settles — the caller then awaits the task for its result/exception."""
        from .. import keepalive
        hb = float(self.brain.cfg.heartbeat_seconds or 0)
        t0 = time.monotonic()
        pacer = keepalive.Pacer(keepalive.visible_every(self.brain.cfg))
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=hb if hb > 0 else None)
                if done:
                    return
                line = pacer.line(label, time.monotonic() - t0)
                yield (AgentEvent("think", line.rstrip("\n")) if line
                       else AgentEvent("keepalive", ""))
        finally:
            # v0.181.372: the client went away: the call went on to its end for nobody
            if not task.done():
                task.cancel()

    # ------------------------------------------------- canonical dispatch --

    def _num_ctx_for(self, persona: Optional[dict], model_id: str) -> Optional[int]:
        """The num_ctx to request when loading an OLLAMA worker for this persona:
        the persona's declared context_window, capped at the model's trained max.
        None => inject nothing (persona set no context_window -> the backend's own
        default, e.g. OLLAMA_CONTEXT_LENGTH). Foundry is the source of truth for
        context — the operator sets context_window per persona and it flows to
        BOTH the frontend (/api/show) and the Ollama backend (here)."""
        cw = (persona or {}).get("context_window")
        try:
            cw = int(cw) if cw else 0
        except (TypeError, ValueError):
            cw = 0
        if cw <= 0:
            return None
        model_max = (self.model_registry.get(model_id) or {}).get("context_length")
        return min(cw, int(model_max)) if model_max else cw

    def _think_for(self, model_id: str):
        """The `think` value for a worker call, resolved as
        persona.reasoning_effort > global agent_brain.reasoning_effort, and
        applied ONLY to models that support thinking (Ollama models by their
        discovered `thinking` capability, Claude-via-Meridian always). Ollama
        gets a bool/level string; Anthropic turns it into a budget block. None
        = don't set, so a non-reasoning local never sees an unsupported field."""
        from .. import thinking
        eff = getattr(self, "_req_effort", None)
        if eff is None:
            eff = getattr(self.brain.cfg, "reasoning_effort", None)
        meta = self.model_registry.get(model_id) or {}
        btype = ""
        try:
            btype = (self.pool.backend_info(model_id) or {}).get("type", "") \
                if self.pool else ""
        except Exception:
            btype = ""
        return thinking.think_value(eff, model_id, meta.get("capabilities"), btype)

    def _think_with_tools(self, model_id: str, offer) -> Any:
        """_think_for, but off on a turn that offers tools for a model listed in
        agent_brain.no_think_with_tools (Qwen3.5 on llama.cpp writes tool calls inside
        its thinking block, where they never run; llama.cpp issue 20837)."""
        think = self._think_for(model_id)
        if not offer:
            return think
        pats = [str(p).strip().lower() for p in
                (getattr(self.brain.cfg, "no_think_with_tools", None) or []) if str(p).strip()]
        if not any(p in (model_id or "").lower() for p in pats):
            return think
        from .. import thinking
        meta = self.model_registry.get(model_id) or {}
        try:
            btype = (self.pool.backend_info(model_id) or {}).get("type", "") if self.pool else ""
        except Exception:                                        # noqa: BLE001
            btype = ""
        return thinking.think_value("off", model_id, meta.get("capabilities"), btype)

    async def _dispatch_worker(self, model_id: str, prompt: str,
                               max_tokens: Optional[int] = None,
                               images: Optional[list] = None,
                               persona: Optional[dict] = None,
                               emit=None):
        """THE single worker-dispatch path. Agent ask_* tools, every pipeline
        step, and outcome judges all call models through here, so timeout and
        dispatch behavior can never diverge between execution modes again
        (found live: the pipeline's Execute step failing on cold-load latency
        the ask_* path tolerated fine).

        Context: for an Ollama worker, the persona's context_window is sent as
        num_ctx so the model is LOADED with enough context to match what the
        frontend was told — otherwise a large request silently truncates at the
        backend's default (found live: 128K advertised, worker loaded at 8192).
        Only Ollama supports a per-request context size; llama.cpp/OpenAI set it
        at launch, Claude is fixed — so num_ctx is injected only for ollama.

        Also the observed-exhaustion hook (Bug 2 mitigation): Meridian's quota
        sources can be completely blind (oauth null, sdk count 0 — confirmed
        live at 100% used), so an exhaustion-shaped failure on a subscription
        backend is recorded as real signal, and a success clears it."""
        from ..usage import note_subscription_failure as _note_subscription_failure
        info = self.pool.backend_info(model_id)
        is_subscription = bool(info and info.get("type") == "anthropic-compatible")
        num_ctx = self._num_ctx_for(persona, model_id)
        # Pre-dispatch context-fit guard: reject a request that wouldn't fit the
        # EFFECTIVE context the model will be loaded with — the persona's num_ctx
        # when set (so we reject before truncating), else the model's trained max
        # (the conservative reference; a persona with no context_window inherits
        # the backend default we can't see). Raises ContextTooLarge (an
        # AllBackendsFailed) so every existing degrade path reroutes to a model
        # that fits, instead of the backend silently dropping tokens.
        reserve = max_tokens = max_tokens or self._fit_cap(
            model_id, [{"role": "user", "content": prompt}], None, persona)
        ctx_limit = (self.model_registry.get(model_id) or {}).get("context_length")
        effective_ctx = num_ctx or ctx_limit
        if effective_ctx:
            est = estimate_tokens(prompt)
            # Cap the reply reserve at HALF the context so a small context_window
            # (e.g. 8192, near the default worker output budget) still admits a
            # reasonable input instead of the guard rejecting every request.
            guard_reserve = min(reserve, max(256, effective_ctx // 2))
            if est + guard_reserve > effective_ctx:
                where = ("this persona's context_window" if num_ctx
                         else f"{model_id}'s {ctx_limit}-token window")
                raise ContextTooLarge(
                    f"request (~{est} prompt tokens + room for the reply) exceeds "
                    f"the {effective_ctx}-token limit of {where}")
        message: dict = {"role": "user", "content": prompt}
        if images:
            message["images"] = images  # protocols translate per wire format
        # num_ctx is Ollama-specific; other backends ignore it, but only inject
        # where it's meaningful. Sampling defaults (global<persona) ride along.
        options = dict(self._req_sampling or {})
        if num_ctx and info and info.get("type") == "ollama":
            options["num_ctx"] = num_ctx
        options = options or None
        # Stream the worker's REASONING live (agent mode) while BUFFERING the
        # answer: emit native thinking tokens as narration as they generate, but
        # accumulate content and return it whole — so the brain still reviews the
        # answer (refusal/permissive fallback, outcome-judge) before it's shown.
        # Opt-in + Ollama only; everything else takes the blocking path.
        stream_reason = (emit is not None
                         and getattr(self.brain.cfg, "stream_worker_reasoning", False)
                         and info and info.get("type") == "ollama")
        t_call = time.monotonic()
        ttft_ms: Optional[float] = None
        try:
            if stream_reason:
                from ..pool.protocols import ChatResult
                content_parts, think_parts = [], []
                done_frame: dict = {}
                async for chunk in self.pool.chat_stream(
                        model_id, [message], options=options,
                        think=self._think_for(model_id), fmt=self._req_format):
                    th = chunk.get("thinking") or ""
                    if th:
                        think_parts.append(th)
                        emit("think_raw", th)             # live reasoning, verbatim
                        if ttft_ms is None:
                            ttft_ms = (time.monotonic() - t_call) * 1000.0
                    if chunk.get("done"):
                        done_frame = chunk
                    elif chunk.get("content"):
                        if ttft_ms is None:
                            ttft_ms = (time.monotonic() - t_call) * 1000.0
                        content_parts.append(chunk["content"])   # BUFFERED, not shown
                # thinking="" on purpose: the reasoning was ALREADY streamed live
                # per-chunk above; leaving it here would make the caller re-emit
                # the whole block (double narration). Every telemetry field of the
                # done frame (incl. prefill time + finish reason) carries over.
                result = ChatResult.from_done_frame(
                    done_frame, content="".join(content_parts))
                backend = (info.get("name") or model_id)
            else:
                result, backend = await self.pool.chat(
                    model_id, [message], options=options,
                    max_tokens=max_tokens,
                    think=self._think_for(model_id), fmt=self._req_format)
        except AllBackendsFailed as e:
            # Reliability signal: a failed/timed-out dispatch marks the model
            # down as a within-tier score multiplier (observed, deployment-real).
            self.model_registry.record_call_outcome(model_id, ok=False)
            if is_subscription:
                _note_subscription_failure(self.meridian_usage, info, e)
            raise
        if is_subscription:
            self.meridian_usage.note_successful_call(usage_key(self.meridian_usage, info))
        # Reliability: an empty response is a soft failure (the model produced
        # nothing usable), everything else counts as a good call.
        self.model_registry.record_call_outcome(
            model_id, ok=bool(result.content and result.content.strip()))
        # Observed telemetry: decode/prefill tok/s, cold-load, spec/cache, TTFT
        # and truncations roll into the registry (Live view) AND a perf-history
        # sample (Performance tab) — the same recorder every dispatch path uses.
        telemetry.record_call(
            getattr(self.model_registry, "db", None), self.model_registry, model=model_id,
            backend=backend, result=result,
            persona=(persona or {}).get("name") or "", mode="agent",
            ttft_ms=ttft_ms, wall_ms=(time.monotonic() - t_call) * 1000.0,
            max_tokens=max_tokens)
        # Scrub literal <think> tags out of the answer text — they ride to the
        # user verbatim via use_last_result otherwise (found live: a stray
        # ", etc. </think>" rendered as visible content in AnythingLLM). The
        # reasoning joins any native message.thinking the backend separated;
        # callers surface .thinking as narration.
        reasoning, clean = prompts.split_think(result.content)
        result.content = clean
        if reasoning:
            result.thinking = (f"{result.thinking}\n{reasoning}".strip()
                               if result.thinking else reasoning)
        return result, backend

    # ------------------------------------- paid-usage confirmation gate --

    async def _user_paid_warning(self, model_id: str, backend_info: Optional[dict],
                                 meta: Optional[dict],
                                 effective: dict) -> Optional[str]:
        """Why the user should confirm before their explicitly-requested paid
        model is dispatched — or None to proceed without ceremony (plenty of
        window left / a free model). Subscription models warn on window
        pressure: at/above confirm_user_paid_at, anywhere tier conservation
        would deny, or exhaustion (where continuing spends purchased credits).
        Metered models warn when spend is within 80% of a configured cap.
        Exhaustion under usage_credits="never" returns None: there is nothing
        a "yes" could unlock, so the normal denial explains instead."""
        btype = (backend_info or {}).get("type")
        if btype == "anthropic-compatible" and (backend_info or {}).get("url"):
            snap = await snapshot_of(self.meridian_usage, backend_info)
            mcfg = self.meridian_usage.cfg
            level = claude_premium_level(model_id)
            worst, fable_used = snap.get("worst_used"), snap.get("fable_used")
            if not snap["available"]:
                if mcfg.usage_credits == "never":
                    return None
                return (f"the Claude usage window is exhausted "
                        f"({snap['note']}) — continuing will spend PURCHASED "
                        f"usage credits.")
            if (level >= 4 and fable_used is not None
                    and fable_used >= min(mcfg.confirm_user_paid_at,
                                          mcfg.conserve_fable_at)):
                return f"the Fable weekly budget is {fable_used:.0%} used."
            if worst is not None and (
                    worst >= mcfg.confirm_user_paid_at
                    or (worst >= mcfg.conserve_strong_at and level >= 2)
                    or (worst >= mcfg.conserve_premium_at and level >= 3)):
                return (f"the Claude usage window is {worst:.0%} used "
                        f"({snap['note']}).")
            return None
        if is_metered_call(backend_info, meta):
            for cap_key, modifier, label in (
                    ("daily_spend_cap_usd", "-1 day", "daily"),
                    ("weekly_spend_cap_usd", "-7 days", "weekly")):
                cap = effective.get(cap_key)
                if cap:
                    spent = spend_since(self.model_registry.db, modifier)
                    if spent >= 0.8 * cap:
                        return (f"metered spend is already ${spent:.2f} of "
                                f"the ${cap:.2f} {label} cap.")
        return None

    # ------------------------------------------------------ model pickers --

    def _cheapest_claude(self, exclude_level_above: int = 4,
                         persona: Optional[dict] = None) -> Optional[str]:
        """Lowest-tier Claude model currently reachable (Haiku first) — the
        'cheapest adequate paid tier' used by Prepare/Check and the paid
        judge. Conservation guardrails still apply at call time."""
        from ..usage import claude_premium_level
        best, best_level = None, 99
        for model_id in persona_list.keep(persona, self.pool.available_models()):
            info = self.pool.backend_info(model_id)
            if not info or info.get("type") != "anthropic-compatible":
                continue
            level = claude_premium_level(model_id)
            if 1 <= level <= exclude_level_above and level < best_level:
                best, best_level = model_id, level
        return best

    def _best_local(self, category: str, exclude: Optional[str] = None,
                    prefer_measured: bool = False, persona: Optional[dict] = None) -> Optional[str]:
        """Best local model for a category by registry score. With
        prefer_measured, rows backed by real benchmark numbers outrank
        estimates (pipeline spec: 'real measured coding benchmark score,
        not just tag presence')."""
        local = [m for m in persona_list.keep(persona, self.pool.available_models())
                 if m != exclude
                 and (self.pool.backend_info(m) or {}).get("type") == "ollama"]
        if not local:
            return None
        ranked = self.model_registry.ranked_for_category(
            category, local, limit=50, per_tier=50)
        def key(r: dict):
            measured = 0 if (prefer_measured and r.get("score_type") == "measured") \
                else (1 if r.get("score") is not None else 2)
            return (measured, -(r.get("score") or -1))
        ranked.sort(key=key)
        return ranked[0]["id"] if ranked else local[0]

    def _best_permissive(self, category: str, exclude: Optional[str] = None,
                         persona: Optional[dict] = None) -> Optional[str]:
        """Best-ranked reachable permissive model for the request-level refusal
        fallback — content_policy=permissive, ranked on merit (neutral mode)
        like everything else, excluding the model that just refused. For a
        persona with a fixed list: among its own models only."""
        available = persona_list.keep(persona, self.pool.available_models())
        ranked = self.model_registry.ranked_for_category(
            category, list(available), limit=50, per_tier=50)
        for r in ranked:
            if r["id"] != exclude and r.get("content_policy") == "permissive":
                return r["id"]
        return None

    # ------------------------------------------------- tiered review pass --

    # Answers longer than this skip review: a correction rewrites the WHOLE
    # answer, so reviewing a truncated view risks losing content — worse than
    # no review. Logged as skipped, never silent.
    REVIEW_MAX_ANSWER_CHARS = 12000

    async def _maybe_review(self, ctx: RequestContext, emit, answer: str,
                            effective: dict) -> str:
        """Optional per-persona review pass (quality spec Phase 2), default
        OFF. When review_enabled and a review_model is explicitly selected:
        an optional FREE brain pre-filter decides whether review is even
        warranted, then the review model (local or paid — paid passes the
        same guardrail ladder as any dispatch) checks the answer and may
        return a corrected version, which is delivered with a visible
        marker. Every path — skip, deny, adequate, corrected, failure —
        lands one review_log row. Fails open: a broken reviewer must never
        block an answer."""
        persona = ctx.persona or {}
        if not persona.get("review_enabled") or not answer.strip():
            return answer
        model = (persona.get("review_model") or "").strip()
        db = self.model_registry.db
        t0 = time.monotonic()

        def log_review(corrected: bool, verdict: str, trigger: str) -> None:
            try:
                from ..db import utcnow
                db.execute(
                    "INSERT INTO review_log (ts, persona, trigger_reason, "
                    "review_model, corrected, verdict, duration_ms) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (utcnow(), persona.get("virtual_name"), trigger, model,
                     int(corrected), "" if private() else verdict[:500],
                     int((time.monotonic() - t0) * 1000)))
            except Exception:
                log.exception("failed to write review_log row")

        if not model:
            emit("think", "Review pass is enabled but no review_model is "
                          "selected — skipping (pick one in the persona editor).")
            log_review(False, "no review_model configured", "not_configured")
            return answer
        if len(answer) > self.REVIEW_MAX_ANSWER_CHARS:
            emit("think", f"Review pass skipped — answer too long to review "
                          f"safely ({len(answer)} chars).")
            log_review(False, f"answer too long ({len(answer)} chars)",
                       "skipped_too_long")
            return answer

        from ..registry.research_agent import extract_json
        request = self._full_last_user_message(ctx)[:4000]
        trigger = "review_enabled"

        # Free pre-filter (opt-out): the local brain screens whether review
        # is worth the (possibly paid) call. Optimizer only — any failure
        # falls through to the review itself.
        prefilter = persona.get("review_prefilter")
        if prefilter is None or prefilter:
            try:
                raw = await self.brain.complete(
                    prompts.REVIEW_PREFILTER_PROMPT.format(
                        request=request, answer=answer[:6000]))
                data = extract_json(raw) or {}
                if data and not data.get("review", True):
                    emit("think", f"Review pre-filter: answer looks solid — "
                                  f"skipping the {model} review.")
                    log_review(False, "prefilter passed: "
                               + str(data.get("reason") or "")[:200],
                               "prefilter_passed")
                    return answer
                if data:
                    trigger = "prefilter_flagged"
            except Exception:
                pass

        info = self.pool.backend_info(model)
        if info is None:
            why = why_held(self.pool, model)
            emit("think", f"Review model {model} is not reachable{why} — delivering "
                          f"the unreviewed answer.")
            log_review(False, f"review model unreachable{why}", "model_unreachable")
            return answer
        meta = self.model_registry.get(model)
        verdict = await self.guardrails.check_paid_call(
            model, info, meta, ctx.guard, effective)
        if not verdict.allowed:
            emit("think", f"Review pass skipped — guardrail: {verdict.reason}")
            ctx.logger.record_guardrail(f"review denied {model}: {verdict.reason}")
            log_review(False, f"guardrail: {verdict.reason}", "guardrail_denied")
            return answer

        emit("think", f"Review pass: {model} checking the answer...")
        try:
            with plain_replies(), aside():
                result, backend = await self._with_heartbeat(
                    self._dispatch_worker(model, prompts.REVIEW_PASS_PROMPT.format(
                        request=request, answer=answer), persona=ctx.persona),
                    emit, f"review pass {model}")
        except Exception as e:
            emit("think", f"Review pass failed ({describe_exception(e)}) — "
                          f"delivering the unreviewed answer.")
            log_review(False, f"review call failed: {describe_exception(e)}",
                       "review_failed")
            return answer
        self._account(ctx, model, backend, result)
        data = extract_json(result.content) or {}
        corrected = str(data.get("corrected_answer") or "").strip()
        if data and not data.get("adequate", True) and corrected:
            emit("think", f"Review pass: {model} corrected the answer — "
                          f"delivering the corrected version (marked).")
            log_review(True, str(data.get("notes") or "")[:500], trigger)
            return corrected + prompts.review_marker(model)
        emit("think", f"Review pass: {model} found the answer adequate.")
        log_review(False, str(data.get("notes") or "adequate")[:500], trigger)
        return answer

    # ------------------------------------------------------ outcome judge --

    async def _judge_outcome(self, ctx: RequestContext, emit, flags: dict,
                             mode: str, effective: dict) -> tuple[bool, str, str]:
        """Configurable adequacy judge (spec §2): 'paid' = cheapest Claude
        tier, 'local_large' = best other local model (genuinely free),
        'brain' = the routing brain itself. Judge failures fail OPEN — a
        broken judge must never block answers."""
        request = self._full_last_user_message(ctx)[:4000]
        answer = (flags.get("last_tool_result") or "")[:6000]
        prompt = prompts.JUDGE_PROMPT.format(request=request, answer=answer)
        emit("think", f"Outcome check ({mode}): judging whether the local answer "
                      f"is adequate...")

        judge_model: Optional[str] = None
        if mode == "paid":
            judge_model = self._cheapest_claude()
            if judge_model:
                verdict = await self.guardrails.check_paid_call(
                    judge_model, self.pool.backend_info(judge_model),
                    self.model_registry.get(judge_model), ctx.guard, effective)
                if getattr(verdict, "code", "") == "usage_hold":     # nobody judges it instead
                    emit("think", f"Outcome check skipped: {verdict.reason}")
                    return True, "", ""
                if not verdict.allowed:
                    emit("think", f"Paid judge unavailable ({verdict.reason}) — "
                                  f"falling back to a large local judge.")
                    judge_model = None
        if judge_model is None and mode in ("paid", "local_large"):
            judge_model = self._best_local(
                (ctx.persona or {}).get("benchmark_category") or "general_chat",
                exclude=flags.get("last_worker_model"))

        db = self.model_registry.db
        try:
            if judge_model:
                with plain_replies(), aside():
                    result, backend = await self._with_heartbeat(
                        self._dispatch_worker(judge_model, prompt, max_tokens=1024,
                                              persona=ctx.persona),
                        emit, f"outcome judge {judge_model}")
                text = result.content
                desc = judge_model
                self._account(ctx, judge_model, backend, result)
            else:
                text = await self.brain.complete(prompt)
                desc = f"brain:{self.brain.cfg.model}"
        except Exception as e:
            db.log_event("warning", "outcome_judge",
                         "judge call failed — accepting local answer (fail-open)",
                         str(e))
            emit("think", "Outcome judge unavailable — accepting the local answer.")
            return True, f"judge unavailable ({e.__class__.__name__})", mode

        from ..registry.research_agent import extract_json
        data = extract_json(text) or {}
        adequate = bool(data.get("adequate", True))
        reasoning = str(data.get("reasoning") or text[:200]).strip()
        # Observed answer-quality signal: attribute the verdict to the model
        # that produced the judged answer, feeding the `adequacy` benchmark that
        # ranking now weighs. This is the closest thing to ground truth on
        # whether a selection was actually good.
        self.model_registry.record_outcome(flags.get("last_worker_model"), adequate)
        db.log_event("info", "outcome_judge",
                     f"verdict={'adequate' if adequate else 'INADEQUATE'} "
                     f"judge={desc} persona={(ctx.persona or {}).get('virtual_name')}",
                     "" if private() else reasoning[:500])
        return adequate, reasoning, desc

    # -------------------------------------- worker-side tool calling --

    @staticmethod
    def _own(persona: Optional[dict], available) -> dict:
        """What is ranked for a persona, as arguments of `ranked_for_category`: every
        reachable model and the first twelve of them, or, for a persona with a fixed list
        (persona_list.py), its own reachable models and all of them: the cut to twelve, five
        to a tier, must never be what takes a persona's own model off its route."""
        ids = list(available)
        if not persona_list.has_list(persona):
            return {"model_ids": ids, "limit": 12}
        own = persona_list.keep(persona, ids)
        return {"model_ids": own, "limit": max(12, len(own)), "per_tier": max(5, len(own))}

    def _not_its_own_words(self, ctx: RequestContext) -> bool:
        """Is the router model's own text NOT an answer of this persona? True for a persona
        with a fixed model list that the router model is not on."""
        return (persona_list.has_list(ctx.persona)
                and not persona_list.on_list(ctx.persona, getattr(self.brain.cfg, "model", "")))

    def _router_words_refused(self, ctx: RequestContext, emit) -> None:
        msg = persona_list.message(ctx.persona, "none of them answered (the router model replied in "
                                   "its own words, and it is not one of them)")
        ctx.logger.record_guardrail("the router model's own words were not sent: not on the "
                                    "persona's model list")
        persona_list.record(self.model_registry.db, ctx.persona, msg)
        emit("error", msg)

    def _own_specs(self, persona: Optional[dict], specs: list) -> list:
        """The tool specs without the `ask_<model>` tools of models that are not the
        persona's own (every spec for a persona with no list)."""
        if not persona_list.has_list(persona):
            return specs
        out = []
        for sp in specs:
            name = ((sp.get("function") or sp).get("name") if isinstance(sp, dict) else "") or ""
            tool = self.tool_registry.get(name)
            if tool is not None and tool.kind == "model" and not persona_list.on_list(persona, tool.model_id):
                continue
            out.append(sp)
        return out

    async def _select_tool_worker(self, ctx: RequestContext, persona: dict,
                                  effective: dict):
        """Select the best worker to own the tool loop — the SAME ranking used
        for ordinary dispatch (composite + tool_calling blend + tiebreaks +
        pins/steer/tags), then the first candidate that clears the paid
        guardrail. Selection is unchanged; only what the worker is asked to do
        differs. Returns (model_id, meta, backend_info) or (None, None, None)."""
        category = persona.get("benchmark_category") or "general_chat"
        available = self.pool.available_models()
        overrides = _json_obj(persona.get("selection_weights"))
        permissive_mode = "prefer" if persona.get("prefer_permissive") else "neutral"
        ranked = self.model_registry.ranked_for_category(
            category, **self._own(persona, available), blend_tool_calling=True,
            weights=overrides or None, permissive_mode=permissive_mode)
        ranked = _steer_vision_when_images(ranked, ctx.messages, persona)
        ranked = _filter_required_tags(ranked, persona)
        ranked = _filter_model_allowlist(ranked, persona)
        ranked = _apply_pins(ranked, persona)
        if persona.get("prefer_loaded"):
            ranked = _prefer_loaded(ranked, await self.pool.loaded_models())
        if persona.get("escalate_when_local_busy"):
            ranked = self._busy_local_last(ranked, ctx)
        way = self._way(ctx, [r["id"] for r in ranked])
        for mid in way.ids:
            info = self.pool.backend_info(mid)
            if info is None:
                continue
            meta = self.model_registry.get(mid)
            verdict = await self.guardrails.check_paid_call(
                mid, info, meta, ctx.guard, effective)
            if verdict.allowed:
                return mid, meta, info
            if getattr(verdict, "code", "") == "usage_hold" and not way.on:     # it waits
                return None, {"held": verdict.reason}, None
            ctx.logger.record_guardrail(f"worker-tools: {mid} denied ({verdict.reason})")
        if way.held:
            return None, {"held": way.refusal()}, None
        return None, None, None

    def _way(self, ctx: RequestContext, ids: list):
        """These models without the stopped ones, for a call that may go on with the next one of its
        persona's list (usage_next.py); otherwise as they are."""
        from ..usage_next import Need, way_of
        return way_of(getattr(self, "svc", None), ctx.persona, ids, Need(ctx.messages))

    def _list_goes_on(self) -> bool:
        """Is the next one of a helper's own models asked when one is stopped?"""
        fn = getattr(getattr(getattr(self, "svc", None), "usage_guard", None), "passes_on", None)
        return bool(callable(fn) and fn())

    def _passes_on(self, persona: Optional[dict]) -> bool:
        fn = getattr(getattr(getattr(self, "svc", None), "usage_guard", None), "_goes_on", None)
        return bool(callable(fn) and fn(persona))

    def _busy_local_last(self, ranked: list, ctx) -> list:
        """v0.181.119 (escalate when local busy, on the brain-routed tool path): a
        local model whose stream or slots are taken right now is tried after the
        other candidates, so a chat goes "local first, a paid model while local is
        busy". The usage guardrail still decides each paid candidate; when none is
        allowed the busy local model is used and the request waits in its queue.
        The direct path had this (ollama_api._escalate_if_local_busy); this path
        always queued behind whatever held the local backend."""
        from types import SimpleNamespace
        from .. import lanes
        from ..facade.ollama_api import _is_paid_backend
        svc = SimpleNamespace(pool=self.pool)
        known = getattr(self.pool, "backends", None) or {}
        busy = []
        for r in ranked:
            info = self.pool.backend_info(r["id"]) or {}
            if (info and not _is_paid_backend(info) and info.get("name") in known
                    and not lanes.model_free(svc, r["id"])):
                busy.append(r)
        if not busy or len(busy) == len(ranked):
            return ranked
        ctx.logger.record_guardrail(
            f"worker-tools: local {busy[0]['id']} is busy with another session → the other "
            f"models on this route are tried first (escalate when local busy)")
        return [r for r in ranked if r not in busy] + busy

    async def run_worker_tools(self, ctx: RequestContext) -> AsyncIterator[AgentEvent]:
        """Opt-out default for tool-attached personas: the brain's job shrinks to
        selecting the best worker and handing off the request + tool schemas; the
        WORKER then owns the tool loop (search, evaluate, decide, repeat) and
        produces the final answer. Rationale: workers are bigger, longer-context,
        and better-reasoning than the 6GB brain, so they should own the loop.
        Any failure hands the request to the brain-mediated path (self.run)."""
        self._set_request(ctx.persona)
        persona = ctx.persona or {}
        if getattr(self.brain, "skip_reason", None) and self.brain.skip_reason():
            # v0.181.140: no router model (switched off, not configured, or down). The
            # fallbacks below all end in the brain; main-model mode never needs it.
            async for ev in self.run_main(ctx):
                yield ev
            return
        effective = self.guardrails.effective(persona)
        yield AgentEvent("think", "Worker-side tool mode: selecting a worker to "
                                  "own the tool loop for this request...")
        worker, why, _ = await self._select_tool_worker(ctx, persona, effective)
        if worker is None and why:
            yield AgentEvent("error", why["held"])
            return
        if worker is None:
            yield AgentEvent("think", "No worker cleared selection — handing to the "
                                      "brain to handle tools itself.")
            async for ev in self.run(ctx):
                yield ev
            return

        # Same resolver the brain-mediated path uses — honors whole-server AND
        # scoped per-tool grants, so a scoped persona's worker never sees a tool
        # outside its grant (per-tool-grant spec: absent, not merely blocked).
        mcp_tools = self.tool_registry.offered_mcp_tools(persona)
        if not mcp_tools:
            # Tools attached but none reachable right now — hand to the brain,
            # which will narrate the same and route without them.
            yield AgentEvent("think", f"No MCP tools reachable for this persona — "
                                      f"handing to the brain.")
            async for ev in self.run(ctx):
                yield ev
            return

        yield AgentEvent("think", f"Handing the request plus {len(mcp_tools)} tool(s) "
                                  f"to {worker} — it will run its own tool loop and "
                                  f"answer directly.")
        async for ev in self._worker_tool_loop(ctx, worker, mcp_tools, effective):
            yield ev

    # ------------------------------------------------ main-model mode (v0.181.140) --

    def _app_cfg(self, name: str):
        """One section of the router's configuration, through the guardrail engine
        (the agent has no handle of its own). None when it is not wired up."""
        fn = getattr(self.guardrails, "config_fn", None)
        cfg = fn() if callable(fn) else None
        return getattr(cfg, name, None)

    async def _main_ladder(self, ctx: RequestContext, persona: dict) -> tuple[list, list]:
        """The persona's models in the order to try them for this request
        (main_route.py), and the reasons for any change from the route order."""
        import json as _json
        from types import SimpleNamespace

        from .. import main_route
        from ..budget import estimate_tokens
        category = persona.get("benchmark_category") or "general_chat"
        available = self.pool.available_models()
        overrides = _json_obj(persona.get("selection_weights"))
        ranked = self.model_registry.ranked_for_category(
            category, **self._own(persona, available), blend_tool_calling=True,
            weights=overrides or None,
            permissive_mode="prefer" if persona.get("prefer_permissive") else "neutral")
        ranked = _steer_vision_when_images(ranked, ctx.messages, persona)
        ranked = _filter_required_tags(ranked, persona)
        ranked = _filter_model_allowlist(ranked, persona)
        ranked = _apply_pins(ranked, persona)
        ids = [r["id"] for r in ranked]
        try:
            pins = [str(p) for p in _json.loads(persona.get("pinned_models") or "[]")]
        except (ValueError, TypeError):
            pins = []
        if pins and any(p in ids for p in pins):
            # a route was set: it is the whole ladder (no drift onto unlisted models)
            ids = [m for m in ids if m in pins]
        try:
            est = int(estimate_tokens(ctx.messages))
        except Exception:                                         # noqa: BLE001
            est = 0
        ids, notes = main_route.fit(self.model_registry, ids, est)
        svc = SimpleNamespace(pool=self.pool, registry=self.model_registry)
        cfg = self.brain.cfg
        key = main_route.conv_key(persona, ctx.messages)
        ids, more = main_route.order(
            svc, ids, est_tokens=est, home=main_route.home_get(key),
            return_idle_seconds=float(getattr(cfg, "main_return_idle_seconds", 5.0)),
            return_max_tokens=int(getattr(cfg, "main_return_max_tokens", 8000)))
        return ids, notes + more

    async def run_main(self, ctx: RequestContext) -> AsyncIterator[AgentEvent]:
        """Main-model mode: no router model. The first model on the persona's
        route that may take the request reads it, runs the tools and answers; a
        model that fails hands the request to the next one on the route."""
        from .. import main_route
        self._set_request(ctx.persona)
        persona = ctx.persona or {}
        effective = self.guardrails.effective(persona)
        ladder, notes = await self._main_ladder(ctx, persona)
        for n in notes:
            yield AgentEvent("think", n[0].upper() + n[1:] + ".")
            ctx.logger.record_guardrail("main: " + n)
        mcp_tools = self.tool_registry.offered_mcp_tools(persona)
        from .. import helpers
        ask = helpers.tooldef(persona)
        if ask is not None:
            mcp_tools = list(mcp_tools) + [ask]      # v0.181.143: ask_helper
        key = main_route.conv_key(persona, ctx.messages)
        limit = int(getattr(self.brain.cfg, "main_max_tries", 3) or 3)
        tried, last_why, way = 0, "", self._way(ctx, ladder)
        todo, seen = list(way.ids), set()
        while todo:
            mid = todo.pop(0)
            seen.add(mid)
            info = self.pool.backend_info(mid)
            if info is None:
                continue
            verdict = await self.guardrails.check_paid_call(
                mid, info, self.model_registry.get(mid), ctx.guard, effective)
            if not verdict.allowed and getattr(verdict, "code", "") == "usage_hold" and not way.on:
                yield AgentEvent("error", verdict.reason)
                return                           # it waits; no other model is taken instead
            if not verdict.allowed:
                ctx.logger.record_guardrail(f"main: {mid} denied ({verdict.reason})")
                last_why = f"{mid} is not allowed right now ({verdict.reason})"
                continue
            tried += 1
            yield AgentEvent("think", f"{mid} takes this request"
                             + (f" with {len(mcp_tools)} tool(s)." if mcp_tools else "."))
            main_route.home_set(key, mid)
            failed: list = []
            async for ev in self._worker_tool_loop(ctx, mid, mcp_tools, effective,
                                                   on_fail=failed.append):
                yield ev
            if not failed:
                return
            last_why = failed[0]
            ctx.logger.record_guardrail(f"main: {last_why} → next model on the route")
            if tried >= limit:
                break
            if way.left:                 # after a failure nobody stands in the line (usage_next.py)
                todo = [m for m in self._way(ctx, ladder).ids if m not in seen]
            yield AgentEvent("think", f"{last_why} — the next model on this persona's "
                                      f"route takes over.")
        if way.held and not tried:
            if last_why:
                way.left.append(last_why)
            yield AgentEvent("error", way.refusal())
            return
        if persona_list.has_list(persona):
            # its own models or none (persona_list.py): say which persona, and why
            why = (f"none of them is allowed or working right now ({last_why})" if last_why else
                   persona_list.why_none(self.pool, self.model_registry, persona, ctx.messages))
            msg = persona_list.message(persona, why)
            persona_list.record(self.model_registry.db, persona, msg)
            yield AgentEvent("error", msg)
            return
        yield AgentEvent("error", "no model on this persona's route could answer"
                         + (f": {last_why}" if last_why else " (none is reachable)"))

    # ---------------------------------------------------------- helpers (v0.181.143) --

    async def _helper_model(self, ctx: RequestContext, row: dict, worker: str,
                            effective: dict) -> tuple[Optional[str], list]:
        """The first model of a helper row that may be used now, and why the ones
        before it were not."""
        from ..facade.ollama_api import _is_paid_backend
        skipped: list = []
        winfo = self.pool.backend_info(worker) or {}
        for m in row["models"]:
            info = self.pool.backend_info(m)
            if info is None:
                skipped.append(f"{m} is not reachable{why_held(self.pool, m)}")
                continue
            paid = _is_paid_backend(info)
            if paid and row.get("paid") is False:
                skipped.append(f"{m} is a paid model and this helper may not use one")
                continue
            if info.get("name") and info.get("name") == winfo.get("name") and m != worker:
                st = (getattr(self.pool, "backends", None) or {}).get(info["name"])
                if st is not None and int(getattr(st.config, "max_concurrent", 0) or 0) == 1:
                    skipped.append(f"{m} shares {info['name']}'s single stream with {worker} "
                                   f"(it would take the main model's slot and prompt cache)")
                    continue
            verdict = await self.guardrails.check_paid_call(
                m, info, self.model_registry.get(m), ctx.guard, effective)
            if not verdict.allowed:
                skipped.append(f"{m} is not allowed right now ({verdict.reason})")
                if getattr(verdict, "code", "") == "usage_hold" and not self._list_goes_on():
                    break                # nobody else helps instead
                continue
            return m, skipped
        return None, skipped

    def _account(self, ctx: RequestContext, model: str, backend: str, result) -> float:
        """This call's cost and tokens (usage.account_call): the caps and budgets see it.
        Returns the estimated cost."""
        return account_call(ctx.logger, self.model_registry, self.pool, model, backend, result,
                            self.meridian_usage) or 0.0

    async def _helper_chat(self, ctx: RequestContext, model: str, system: str, user: str,
                           label: str, hold: dict):
        """One plain call to a helper model: heartbeat events while it runs, the
        answer in hold["text"] (or hold["error"])."""
        with aside():                    # it moves the session to no other model (usage_next.py)
            task = asyncio.create_task(self.pool.chat(
                model, [{"role": "system", "content": system}, {"role": "user", "content": user}],
                tools=None, options=dict(self._req_sampling or {}) or None,
                max_tokens=self._fit_cap(model, [{"role": "system", "content": system},
                                                 {"role": "user", "content": user}]),
                think=self._think_for(model)))
        async for hb in self._heartbeat_events(task, label):
            yield hb
        try:
            result, backend = await task
        except Exception as e:                                    # noqa: BLE001
            self.model_registry.record_call_outcome(model, ok=False)
            hold["error"] = describe_exception(e)
            return
        _, text = prompts.split_think(result.content)
        self.model_registry.record_call_outcome(model, ok=bool(text.strip()))
        self._account(ctx, model, backend, result)
        hold["text"] = text.strip()

    async def _run_helper(self, ctx: RequestContext, worker: str, args: dict,
                          effective: dict, hold: dict):
        """ask_helper: run one helper for the main model. hold["text"] is what the
        main model reads as the tool result; failures are told to it as text."""
        from .. import helpers
        args = args if isinstance(args, dict) else {}
        rows = helpers.parse(ctx.persona)
        row = helpers.find(rows, args.get("helper"))
        if row is None:
            hold["text"] = (f"ERROR: there is no helper named {args.get('helper')!r}. "
                            f"Helpers: {', '.join(r['role'] for r in rows) or 'none'}.")
            return
        task_text = str(args.get("task") or "").strip()
        if not task_text:
            hold["text"] = "ERROR: `task` is empty. Say what you want from the helper."
            return
        counts = getattr(ctx, "helper_calls", None)
        if counts is None:
            counts = ctx.helper_calls = {}
        if counts.get(row["role"], 0) >= helpers.max_calls(row):
            hold["text"] = (f"ERROR: the {row['role']} helper was already asked "
                            f"{counts[row['role']]} time(s) in this request, which is its limit. "
                            f"Continue with what you have.")
            return
        counts[row["role"]] = counts.get(row["role"], 0) + 1
        if row.get("agent"):
            async for ev in self._run_agent_helper(ctx, worker, row, args, task_text, counts, hold):
                yield ev
            return
        model, skipped = await self._helper_model(ctx, row, worker, effective)
        for why in skipped:
            ctx.logger.record_guardrail(f"helper {row['role']}: {why}")
        if model is None:
            counts[row["role"]] -= 1                     # nothing was asked
            hold["text"] = (f"ERROR: the {row['role']} helper is not available right now ("
                            + "; ".join(skipped) + "). Do this part yourself.")
            yield AgentEvent("think", f"The {row['role']} helper is not available: "
                                      + "; ".join(skipped) + ".")
            return
        context = str(args.get("context") or "").strip()
        user = task_text + (f"\n\n---\n{context}" if context else "")
        system = row.get("instruction") or helpers.HELPER_SYSTEM
        yield AgentEvent("think", f"{worker} asks the {row['role']} helper ({model})"
                         + (" with tools" if row.get("tools") else "") + "…")
        t0 = time.monotonic()
        if row.get("tools"):
            # the helper runs its own tool loop on the persona's tools (never ask_helper)
            sub = RequestContext(
                persona={**(ctx.persona or {}), "helpers": None, "expose_tool_trail": 0,
                         "review_enabled": 0},
                messages=[{"role": "system", "content": system},
                          {"role": "user", "content": user}],
                guard=ctx.guard, logger=ctx.logger, media=ctx.media)
            sub.helper_calls = counts
            sub.helper_part = f"helper:{row['role']}"        # its prompt is not the main model's
            failed: list = []
            parts: list = []
            async for ev in self._worker_tool_loop(
                    sub, model, self.tool_registry.offered_mcp_tools(sub.persona), effective,
                    on_fail=failed.append):
                if ev.kind in ("answer", "answer_delta"):
                    parts.append(ev.text)
                elif ev.kind == "think":
                    yield AgentEvent("think", "  ↳ " + ev.text)
                else:
                    yield AgentEvent("keepalive", "")
            text = "".join(parts).strip()
            err = failed[0] if failed and not text else ""
        else:
            got: dict = {}
            async for ev in self._helper_chat(ctx, model, system, user,
                                              f"{row['role']} helper ({model})", got):
                yield ev
            text, err = got.get("text", ""), got.get("error", "")
        secs = time.monotonic() - t0
        if err or not text:
            hold["text"] = (f"ERROR: the {row['role']} helper ({model}) failed: "
                            f"{err or 'it returned nothing'}. Do this part yourself.")
            yield AgentEvent("think", f"The {row['role']} helper failed ({(err or 'empty')[:160]}).")
            return
        yield AgentEvent("think", f"The {row['role']} helper ({model}) answered in "
                                  f"{secs:.1f}s ({len(text):,} chars).")
        hold["text"] = f"[answer from the {row['role']} helper, {model}]\n{text}"

    async def _a2a_ask(self, agent: dict, text: str) -> str:
        """One call to a remote A2A agent (a2a.py). Its own method so a test can
        stand in for the network."""
        import httpx

        from .. import a2a
        async with httpx.AsyncClient() as client:
            return await a2a.ask(client, agent, text)

    async def _run_agent_helper(self, ctx: RequestContext, worker: str, row: dict, args: dict,
                                task_text: str, counts: dict, hold: dict):
        """ask_helper for a row that names a remote A2A agent (v0.181.158): the task
        goes to that agent, its answer is the tool result. It sees nothing else."""
        from .. import a2a
        role, name = row["role"], row["agent"]
        agent = a2a.find_agent(getattr(self._app_cfg("a2a"), "agents", None), name)
        why = ""
        if agent is None:
            why = f"no enabled remote agent named {name!r} is set up (Backends → Pool → A2A agents)"
        elif agent.get("paid") and row.get("paid") is False:
            why = f"the agent {name} is marked as paid and this helper may not use a paid one"
        if why:
            counts[role] -= 1
            ctx.logger.record_guardrail(f"helper {role}: {why}")
            hold["text"] = f"ERROR: the {role} helper is not available right now ({why}). Do this part yourself."
            yield AgentEvent("think", f"The {role} helper is not available: {why}.")
            return
        context = str(args.get("context") or "").strip()
        user = ((row.get("instruction") + "\n\n") if row.get("instruction") else "") \
            + task_text + (f"\n\n---\n{context}" if context else "")
        yield AgentEvent("think", f"{worker} asks the {role} helper (remote agent {name})…")
        t0 = time.monotonic()
        task = asyncio.create_task(self._a2a_ask(agent, user))
        async for hb in self._heartbeat_events(task, f"{role} helper (agent {name})"):
            yield hb
        try:
            text = (await task or "").strip()
            err = "" if text else "it returned nothing"
        except Exception as e:                                    # noqa: BLE001
            text, err = "", describe_exception(e)
        secs = time.monotonic() - t0
        if err:
            hold["text"] = (f"ERROR: the {role} helper (remote agent {name}) failed: {err}. "
                            f"Do this part yourself.")
            yield AgentEvent("think", f"The {role} helper failed ({err[:160]}).")
            return
        yield AgentEvent("think", f"The {role} helper (remote agent {name}) answered in "
                                  f"{secs:.1f}s ({len(text):,} chars).")
        hold["text"] = f"[answer from the {role} helper, remote agent {name}]\n{text}"

    async def _helpers_together(self, ctx: RequestContext, worker: str, calls: list,
                                effective: dict, pre: dict):
        """Several ask_helper calls of one turn run at the same time (v0.181.158).
        Their progress lines are passed on as they come; each result is kept in
        `pre` for the tool loop, which then handles the calls in order as before."""
        yield AgentEvent("think", f"{worker} asks {len(calls)} helpers at the same time…")
        q: asyncio.Queue = asyncio.Queue()

        async def one(tc):
            held: dict = {}
            t0 = time.monotonic()
            try:
                async for ev in self._run_helper(ctx, worker, tc.get("arguments"), effective, held):
                    await q.put(ev)
            except Exception as e:                                # noqa: BLE001
                held["text"] = (f"ERROR: the helper call failed: {describe_exception(e)}. "
                                f"Do this part yourself.")
            pre[id(tc)] = (held, time.monotonic() - t0)

        async def all_():
            await asyncio.gather(*(one(tc) for tc in calls))
            await q.put(None)

        runner = asyncio.create_task(all_())
        try:
            while True:
                ev = await q.get()
                if ev is None:
                    break
                yield ev
        finally:
            if not runner.done():
                runner.cancel()

    async def _digest(self, ctx: RequestContext, worker: str, tool_label: str, out: str,
                      effective: dict, hold: dict):
        """A long tool result is condensed by the persona's digest helper before the
        main model reads it. Any problem: the result goes through as it is."""
        from .. import helpers
        row = helpers.digest_row(helpers.parse(ctx.persona))
        if row is None or len(out) <= int(row["digest_over"]):
            return
        model, skipped = await self._helper_model(ctx, row, worker, effective)
        if model is None:
            ctx.logger.record_guardrail(f"digest: no helper model ({'; '.join(skipped)})")
            return
        question = next((str(m.get("content") or "") for m in reversed(ctx.messages)
                         if m.get("role") == "user"), "")
        yield AgentEvent("think", f"{tool_label} returned {len(out):,} chars — the "
                                  f"{row['role']} helper ({model}) condenses it first…")
        t0 = time.monotonic()
        got: dict = {}
        async for ev in self._helper_chat(ctx, model, helpers.DIGEST_SYSTEM,
                                          helpers.digest_prompt(question, tool_label, out),
                                          f"{row['role']} helper ({model})", got):
            yield ev
        text = got.get("text", "")
        if not text or len(text) >= len(out):
            yield AgentEvent("think", f"The {row['role']} helper could not condense it "
                                      f"({(got.get('error') or 'nothing shorter')[:120]}); "
                                      f"{worker} reads it as it is.")
            return
        yield AgentEvent("think", f"Condensed to {len(text):,} chars in "
                                  f"{time.monotonic() - t0:.1f}s.")
        hold["text"] = (f"[condensed by {model} from {len(out):,} characters; ask for the "
                        f"page again if a detail is missing]\n{text}")

    async def _worker_tool_loop(self, ctx: RequestContext, worker: str,
                                mcp_tools: list, effective: dict, on_fail=None):
        """The worker's own bounded tool-call loop. On ANY failure (dispatch
        error, unknown tool, tool execution failure, step-cap exhaustion) the
        original request is handed to the brain-mediated path — the safety net
        while worker tool-calling reliability is still sparse across the fleet."""
        specs = [t.spec() for t in mcp_tools]
        by_name = {t.name: t for t in mcp_tools}
        client_system = "\n\n".join(
            m.get("content") or "" for m in ctx.messages
            if m.get("role") == "system" and (m.get("content") or "").strip())
        messages: list[dict] = [
            {"role": "system", "content": prompts.build_worker_tool_prompt(
                client_system or None,
                output_style=(ctx.persona or {}).get("output_style"))}]
        messages += [m for m in prompts.sanitize_history(ctx.messages)
                     if m.get("role") != "system"]
        images = self._attached_images(ctx)
        from ..guardrails import tool_steps
        cap = int(tool_steps(ctx.persona, self.brain.cfg.worker_tool_max_steps or 25))
        expose_trail = bool((ctx.persona or {}).get("expose_tool_trail"))
        trail: list = []            # (label, result excerpt) for the answer footer
        seen_calls: dict = {}       # tool_call_key -> result, for the poll guard
        repeated: Optional[str] = None  # main mode: the result an identical re-call repeated

        async def hand_to_brain(reason: str):
            if on_fail is not None:
                # main-model mode: the caller gives the request to the next model
                on_fail(reason)
                return
            yield AgentEvent("think", f"{reason} — handing this request to the brain "
                                      f"to complete with its own tool loop.")
            ctx.logger.record_guardrail(f"worker-tools fallback: {reason}")
            async for ev in self.run(ctx):
                yield ev

        # Load the worker with the persona's context_window (num_ctx) when it's
        # an Ollama backend — same source-of-truth rule as _dispatch_worker, so a
        # tool-loop worker doesn't truncate a long conversation at the default.
        wt_num_ctx = self._num_ctx_for(ctx.persona, worker)
        wt_info = self.pool.backend_info(worker)
        # Sampling defaults ride along; num_ctx added for Ollama. No structured
        # `format` here — this is a tool-calling loop, and forcing JSON output
        # would break the worker's tool_calls.
        wt_options = dict(self._req_sampling or {})
        if wt_num_ctx and wt_info and wt_info.get("type") == "ollama":
            wt_options["num_ctx"] = wt_num_ctx
        wt_options = wt_options or None
        # Stream the worker's REASONING live (opt-in, Ollama only): yield its
        # native thinking tokens as they generate, buffering content + tool_calls
        # so the loop still gets the whole turn to act on.
        stream_reason = (getattr(self.brain.cfg, "stream_worker_reasoning", False)
                         and wt_info and wt_info.get("type") == "ollama")
        # v0.181.141: in main-model mode the ANSWER streams too, on every backend type
        # (the protocol adapters already split reasoning from text and hold back a
        # tool call the model writes as text). Not with a review pass: it may change
        # the answer after the fact.
        from .. import code_checks
        cc = self._app_cfg("code_checks")
        checking = code_checks.on_for(cc, ctx.persona, code_checks.task_bound())
        fixes = 0
        stream_answer = bool(on_fail is not None
                             and getattr(self.brain.cfg, "stream_answers", True)
                             and hasattr(self.pool, "chat_stream")
                             and not (ctx.persona or {}).get("review_enabled")
                             # v0.181.164: the answer is checked before it is shown,
                             # so it cannot already be on the client's screen
                             and not checking)
        said = False                 # answer text already sent to the client
        # v0.181.168: work this router already did, that passed, for a request like
        # this one. Precedent in the prompt, not instruction, and the user is told.
        # v0.181.184: both blocks are assembled by precedent.py, which the facade's
        # direct dispatch calls too. They were written here, and this is the one
        # path a strict persona in passthrough routing mode never takes - so the
        # prompt additions existed and never reached a real request.
        from .. import precedent
        svc = getattr(self, "svc", None)
        for _note in await precedent.inject(svc, ctx.persona, messages, self._app_cfg, ctx.logger,
                                            part=getattr(ctx, "helper_part", "")):
            yield AgentEvent("think", f"{_note} (to {worker})")
        from .. import tool_finder
        step, free_finds = 0, 0
        offer: Optional[list] = specs or None      # the tools offered on the next turn
        tool_failures = 0
        asked_again = False         # v0.181.262: an empty step is asked again, once
        while step < cap:
            step += 1
            result = backend = None
            err = None
            t_step = time.monotonic()
            step_said = False
            if stream_reason or stream_answer:
                from ..pool.protocols import ChatResult
                parts, acc_tcs, done_tcs = [], [], []
                done_frame: dict = {}
                try:
                    from .. import keepalive
                    hb = float(self.brain.cfg.heartbeat_seconds or 0)
                    pacer = keepalive.Pacer(keepalive.visible_every(self.brain.cfg))
                    t_hb = time.monotonic()
                    # v0.181.142: a silent stretch (prompt being read, a tool call being
                    # written) shows what the model is doing every few seconds
                    tick = (float(getattr(self.brain.cfg, "main_progress_seconds", 3.0) or 0)
                            if stream_answer else 0.0)
                    prog: dict = {}
                    if tick:
                        hb = min(hb, tick) if hb else tick
                    out_cap = self._fit_cap(worker, messages, offer, ctx.persona)
                    src = (self.pool.chat_stream(
                        worker, messages, tools=offer, options=wt_options,
                        think=self._think_with_tools(worker, offer),
                        max_tokens=out_cap) if stream_answer
                        else self.pool.chat_stream(
                            worker, messages, tools=offer, options=wt_options,
                            think=self._think_with_tools(worker, offer), max_tokens=out_cap))
                    async for kind, chunk in keepalive.stream_with_heartbeat(
                            src, hb, t_hb, progress=prog if tick else None):
                        if kind == "beat" and tick:
                            yield AgentEvent("think", keepalive.status_line(
                                worker, chunk, keepalive.progress_detail(prog)).rstrip())
                            continue
                        if kind == "beat":     # silent prefill: keep the stream alive
                            line = pacer.line(f"{worker} (tool step {step}/{cap})", chunk)
                            yield (AgentEvent("think", line.rstrip("\n")) if line
                                   else AgentEvent("keepalive", ""))
                            continue
                        th = chunk.get("thinking") or ""
                        if th:
                            yield AgentEvent("think_raw", th)  # LIVE reasoning, verbatim
                        if chunk.get("done"):
                            done_tcs = chunk.get("tool_calls") or []
                            done_frame = chunk
                        else:
                            if chunk.get("tool_calls"):
                                acc_tcs.extend(chunk["tool_calls"])
                            if chunk.get("content"):
                                parts.append(chunk["content"])
                                if stream_answer:
                                    step_said = said = True
                                    yield AgentEvent("answer_delta", chunk["content"])
                    result = ChatResult.from_done_frame(
                        done_frame, content="".join(parts),
                        tool_calls=(acc_tcs or done_tcs))
                    backend = wt_info.get("name") or worker
                except Exception as e:      # noqa: BLE001 — ANY stream failure
                    # A mid-stream drop (timeout, socket close, transport error)
                    # must fall back to the brain, not abort the response.
                    err = e
            else:
                out_cap = self._fit_cap(worker, messages, offer, ctx.persona)
                task = asyncio.create_task(self.pool.chat(
                    worker, messages, tools=offer, options=wt_options,
                    max_tokens=out_cap,
                    think=self._think_with_tools(worker, offer)))
                async for hb in self._heartbeat_events(task, f"{worker} (tool step {step}/{cap})"):
                    yield hb
                try:
                    result, backend = await task
                except AllBackendsFailed as e:
                    err = e
            if getattr(err, "code", "") == "usage_hold":     # it waits, and moves to no other model
                yield AgentEvent("error", str(err))
                return
            if err is not None:
                self.model_registry.record_call_outcome(worker, ok=False)
                if _flag_if_not_chat(self.model_registry, worker, err):
                    yield AgentEvent("think", f"{worker} is an embedding-only model "
                                     f"(no chat support) — flagged so it's no longer "
                                     f"offered as a worker.")
                if step_said:
                    yield AgentEvent("answer_delta", "\n\n")     # the next model starts a new paragraph
                async for ev in hand_to_brain(f"{worker} dispatch failed "
                                               f"({describe_exception(err)})"):
                    yield ev
                return
            self.model_registry.record_call_outcome(
                worker, ok=bool(result.content and result.content.strip()))
            telemetry.record_call(
                getattr(self.model_registry, "db", None), self.model_registry, model=worker,
                backend=backend or "", result=result,
                persona=(ctx.persona or {}).get("name") or "", mode="worker-tools",
                wall_ms=(time.monotonic() - t_step) * 1000.0,
                max_tokens=out_cap)
            # each step is a call of its own, also the ones before the answer (v0.181.371)
            self._account(ctx, worker, backend or "", result)

            if not result.tool_calls:
                # No tool call => the worker produced its final answer.
                reasoning, clean = prompts.split_think(result.content)
                if result.cut_call and not asked_again and step < cap:
                    # v0.181.372: the reply ended in the middle of a call; nothing ran
                    asked_again = True
                    ctx.logger.record_guardrail(
                        f"{worker}'s call to {result.cut_call} was cut off at the output limit "
                        f"at step {step}; nothing ran, asked again")
                    yield AgentEvent("think", f"{worker}'s call to {result.cut_call} was cut off "
                                              f"at the output limit. Nothing ran; asking again.")
                    messages.append({"role": "user", "content":
                                     f"Your call to {result.cut_call} was cut off at the output "
                                     f"limit, so it did not run. Make it again with less in it: "
                                     f"split long content over several calls."})
                    continue
                if not clean.strip() and not step_said and not asked_again and step < cap:
                    # v0.181.262: the step came back with neither text nor a tool call.
                    # Media_Gen chat test round 7: the local model found create_comic
                    # with foundry_find_tools, then returned nothing, and the chat got
                    # "(worker returned empty output)" with nothing queued. The same
                    # request in a new chat worked. Ask once more before giving up.
                    asked_again = True
                    ctx.logger.record_guardrail(
                        f"{worker} returned an empty step (no text, no tool call) at "
                        f"step {step}; asked once more")
                    yield AgentEvent("think", f"{worker} returned nothing on this step — "
                                              f"asking it once more to continue.")
                    messages.append({"role": "user", "content": prompts.EMPTY_STEP_NUDGE})
                    continue
                from .. import toolcall_text
                if toolcall_text.only_calls(clean.strip()):
                    # v0.181.130: the "answer" is nothing but tool-call markup the router
                    # could not read as calls. That is never shown to the user as an answer.
                    # v0.181.194: and the text is kept, with which branch rejected it,
                    # because three of these in one campaign left nothing to diagnose.
                    try:
                        _why = toolcall_text.why_unread(clean.strip(), offer)
                        # main.py sets .svc on the runner; the facade's own path
                        # has its own svc, this one is the services object
                        self.svc.db.log_event(
                            "warning", "tools",
                            f"{worker} wrote tool calls that could not be read",
                            f"{_why}\n--- the text ---\n"
                            f"{'(private)' if private() else clean.strip()[:600]}")
                    except Exception:               # never fail the turn to log it
                        log.exception("could not record an unreadable tool call")
                    self.model_registry.record_tool_call(worker, ok=False)
                    async for ev in hand_to_brain(f"{worker} wrote tool calls that could not "
                                                  f"be read"):
                        yield ev
                    return
                if reasoning.strip():
                    emit_txt = reasoning[:2000] + ("…" if len(reasoning) > 2000 else "")
                    yield AgentEvent("think", f"[{worker} reasoning] {emit_txt}")
                yield AgentEvent("think", f"{worker} finished after {step - 1} tool "
                                          f"call(s).")
                if step_said and clean.strip():
                    # the answer is already on the client's screen, word by word
                    if expose_trail and _tool_trail_footer(trail):
                        yield AgentEvent("answer_delta", _tool_trail_footer(trail))
                    return
                # v0.181.164: the code in the answer is checked; a failure goes back
                # to the model, with the checker's own words, for another try
                if checking and clean.strip():
                    probs = await code_checks.check(
                        cc, clean, log=lambda s: ctx.logger.record_guardrail(s))
                    where = code_checks.summary(probs)
                    if probs and fixes < int(getattr(cc, "max_fixes", 1) or 0):
                        fixes += 1
                        ctx.logger.record_guardrail(f"code check failed ({where}); {worker} "
                                                    f"is asked to fix it (try {fixes})")
                        yield AgentEvent("think", f"The code did not pass this router's checks "
                                                  f"({where}) — {worker} is fixing it.")
                        messages.append({"role": "assistant", "content": result.content or ""})
                        messages.append({"role": "user", "content": code_checks.feedback(probs)})
                        offer = None            # the next turn is the corrected answer
                        continue
                    if probs:
                        # no tries left: the answer is shown as it is, and says so
                        ctx.logger.record_guardrail(f"code check failed ({where}) and no try is "
                                                    f"left; the answer is shown as it is")
                        yield AgentEvent("think", f"The code still did not pass ({where}); "
                                                  f"the answer is shown as it is.")
                    else:
                        yield AgentEvent("think", "The code in this answer passed every check.")
                # Review pass (async generators can't hand emit a live queue —
                # narration is buffered and yielded before the answer).
                buf: list[AgentEvent] = []
                clean = await self._maybe_review(
                    ctx, lambda kind, text="": buf.append(AgentEvent(kind, text)),
                    clean, effective)
                for ev in buf:
                    yield ev
                final = clean.strip() or "(worker returned empty output)"
                if expose_trail:
                    final += _tool_trail_footer(trail)
                yield AgentEvent("answer", final)
                return

            if step_said:
                yield AgentEvent("answer_delta", "\n\n")     # text written before a tool call
            # The worker asked to call tools — execute each through the SAME MCP
            # infrastructure the brain uses (so request_log.tool_calls logging is
            # identical regardless of who initiated the call).
            messages.append({"role": "assistant", "content": result.content or "",
                             "tool_calls": [
                                 {"id": tc["id"], "type": "function",
                                  "function": {"name": tc["name"],
                                               "arguments": tc["arguments"]}}
                                 for tc in result.tool_calls]})
            # v0.181.158: helpers asked for in the same turn run at the same time
            from .. import helpers as _hp
            pre_helped: dict = {}
            if getattr(self.brain.cfg, "helpers_parallel", True):
                together = [tc for tc in result.tool_calls
                            if tc["name"] == _hp.TOOL and not tc.get("arguments_error")
                            and getattr(by_name.get(_hp.TOOL), "server", None) == _hp.SERVER]
                if len(together) > 1:
                    async for ev in self._helpers_together(ctx, worker, together, effective,
                                                           pre_helped):
                        yield ev
            for tc in result.tool_calls:
                # Poll guard: an identical (name+args) re-call is a tight status
                # poll the model is spinning on because it can't sleep. Stop the
                # loop and return the current status to the user instead of
                # burning steps toward the cap (which would hand off to the brain
                # and risk a duplicate job). The user re-checks in a NEXT turn.
                key = _tool_call_key(tc["name"], tc.get("arguments") or {})
                if key in seen_calls and tc["name"] != tool_finder.FIND_TOOL and on_fail is not None:
                    # main-model mode: the model answers from what it has. Round 18 of the
                    # Media_Gen chat test: a fresh chat re-ran a media_check_job and the
                    # user got that check's raw report as the whole reply, with no answer
                    yield AgentEvent("think",
                                     f"{worker} re-called {tc['name']} with identical "
                                     f"arguments — no more tools; asking it for its answer.")
                    ctx.logger.record_guardrail(f"poll guard: {tc['name']} repeated")
                    messages.append({"role": "tool", "name": tc["name"],
                                     "tool_call_id": tc.get("id"),
                                     "content": "Not run again: you already made this exact call "
                                                "in this turn and its result is above."})
                    repeated = seen_calls[key] or ""
                    continue
                if key in seen_calls and tc["name"] != tool_finder.FIND_TOOL:
                    yield AgentEvent("think",
                                     f"{worker} re-called {tc['name']} with identical "
                                     f"arguments — stopping the in-loop poll and "
                                     f"returning the current status to the user.")
                    answer = seen_calls[key] or "(no new result yet — still running)"
                    if expose_trail:
                        answer += _tool_trail_footer(trail)
                    yield AgentEvent("answer", answer.strip())
                    return
                if tc.get("arguments_error") and by_name.get(tc["name"]) is not None:
                    # Malformed JSON arguments: tell the worker instead of
                    # running the tool with nothing.
                    self.model_registry.record_tool_call(worker, ok=False)
                    messages.append({"role": "tool", "name": tc["name"],
                                     "tool_call_id": tc.get("id"),
                                     "content": "ERROR: the arguments were not valid JSON "
                                                f"({tc['arguments_error'][:200]}). Call the "
                                                "tool again with a JSON object matching its "
                                                "schema."})
                    continue
                tool = by_name.get(tc["name"])
                from .. import tool_finder
                if tool is None and tool_finder.CALL_TOOL in by_name:
                    # find-on-demand: a tool called by name without foundry_call_tool goes
                    # through the finder (grant check; an unknown name gets suggestions)
                    tc = {**tc, "name": tool_finder.CALL_TOOL,
                          "arguments": {"name": tc["name"], "arguments": tc.get("arguments")}}
                    tool = by_name[tool_finder.CALL_TOOL]
                if tool is None:
                    self.model_registry.record_tool_call(worker, ok=False)
                    async for ev in hand_to_brain(
                            f"{worker} called an unavailable tool "
                            f"({tc['name']!r})"):
                        yield ev
                    return
                ex_code = self.tool_registry.mcp.executes_code(tool.server)
                yield AgentEvent("think",
                                 (f"⚠ {worker} → {tool.server}/{tool.mcp_tool} "
                                  f"(executing code, sandboxed)..." if ex_code
                                  else f"{worker} → {tool.server}/{tool.mcp_tool}..."))
                t0 = time.monotonic()
                from .. import helpers as _helpers
                try:
                    if tool.server == _helpers.SERVER:
                        # v0.181.143: ask_helper — another model does part of the task
                        from ..tools.mcp_client import ToolResult
                        hheld: dict = {}
                        if id(tc) in pre_helped:             # already asked, with the others
                            hheld, took = pre_helped.pop(id(tc))
                            t0 -= took
                        else:
                            async for ev in self._run_helper(ctx, worker, tc.get("arguments"),
                                                             effective, hheld):
                                yield ev
                        rich = ToolResult([{"type": "text", "text": hheld.get("text") or ""}])
                    else:
                        rich = await request_context.mcp_attributed(
                            call_tool_rich(self.tool_registry.mcp,
                                           tool.server, tool.mcp_tool, tc["arguments"],
                                           sink=ctx.media,
                                           persona=(ctx.persona or {}).get("virtual_name")),
                            "worker", f"{(ctx.persona or {}).get('virtual_name') or ''} · {worker}")
                    out = rich.text
                except Exception as e:
                    dur = int((time.monotonic() - t0) * 1000)
                    why = describe_exception(e)
                    ctx.logger.record_tool_call(tc["name"], tool.server, dur,
                                                ok=False, error=why,
                                                caller=worker, arguments=tc["arguments"],
                                                executes_code=ex_code)
                    # v0.181.134: a failed call is a RESULT. The worker reads the error and
                    # goes on (another page, another query, or an answer from what it has).
                    # One page answering 404 used to end the worker's loop and hand the
                    # whole request to the brain, which then gave no answer at all.
                    tool_failures += 1
                    last = tool_failures >= WORKER_TOOL_FAILURES
                    yield AgentEvent("think", f"{tool.server}/{tool.mcp_tool} failed ({why[:200]}) — "
                                     + (f"{worker} is told to answer from what it has."
                                        if last else f"telling {worker}, which can try another source."))
                    messages.append({
                        "role": "tool", "name": tc["name"], "tool_call_id": tc.get("id"),
                        "content": f"ERROR: this call failed: {why[:600]}\n" + (
                            "Do not call more tools. Answer now from what you already have, and "
                            "say plainly what you could not read." if last else
                            "Do not repeat the same call. Try a different page, query or tool, "
                            "or answer from what you already have and say what you could not read.")})
                    trail.append((tool.mcp_tool, f"ERROR: {why[:300]}"))
                    if last:
                        offer = None            # no more tools: the next turn is the answer
                    continue
                dur = int((time.monotonic() - t0) * 1000)
                ctx.logger.record_tool_call(tc["name"], tool.server, dur, ok=True,
                                            caller=worker, arguments=tc["arguments"],
                                            executes_code=ex_code)
                self.model_registry.record_tool_call(worker, ok=True)
                if tool.server != _helpers.SERVER and tc["name"] != tool_finder.FIND_TOOL:
                    dheld: dict = {}
                    async for ev in self._digest(ctx, worker, f"{tool.server}/{tool.mcp_tool}",
                                                 out, effective, dheld):
                        yield ev
                    out = dheld.get("text") or out
                seen_calls[key] = out                 # for the poll guard
                trail.append((tool.mcp_tool, out))    # for the answer footer
                yield AgentEvent("think", f"{tool.server}/{tool.mcp_tool} returned "
                                          f"{len(out)} chars in {dur}ms.")
                limit = int(getattr(self.brain.cfg, "worker_tool_result_chars", 0)
                            or self.brain.cfg.mcp_result_limit_chars)
                tool_msg = {"role": "tool", "name": tc["name"],
                            "tool_call_id": tc.get("id"),
                            "content": (out[:limit] + (f"\n…[truncated: {len(out) - limit} more chars]"
                                                       if len(out) > limit else ""))
                                       or "(empty tool result)"}
                # Image results (screenshots, generated images) reach a vision
                # worker as real images, not just a "[image: …]" note.
                if rich.images() and _model_has_vision(self.model_registry, worker):
                    tool_msg["images"] = rich.images()[:4]
                messages.append(tool_msg)
            if repeated is not None:
                break                                  # the poll guard: answer now
            if result.tool_calls and free_finds < tool_finder.FREE_FINDS and all(
                    tc["name"] == tool_finder.FIND_TOOL for tc in result.tool_calls):
                # v0.181.111: a turn that only looked tools up is not a task step
                free_finds += 1
                step -= 1

        # Step cap hit (or, in main-model mode, an identical call repeated) without a final answer.
        if on_fail is not None:
            # main-model mode: the work is done, so the same model answers from it
            # (another model would start the whole loop again)
            if repeated is None:
                yield AgentEvent("think", f"{worker} used all {cap} tool steps — asking it for "
                                          f"its answer from what it has.")
            messages.append({"role": "user", "content":
                             ("You repeated a tool call you had already made. "
                              if repeated is not None else
                              "You have used every tool step for this request. ")
                             + "Do not call more tools. Answer the user now from what you "
                               "already have, and say plainly what is still missing."})
            task = asyncio.create_task(self.pool.chat(
                worker, messages, tools=None, options=wt_options,
                max_tokens=self._fit_cap(worker, messages, None, ctx.persona),
                think=self._think_for(worker)))
            async for hb in self._heartbeat_events(task, f"{worker} (final answer)"):
                yield hb
            try:
                result, backend = await task
            except AllBackendsFailed as e:
                if getattr(e, "code", "") == "usage_hold":
                    yield AgentEvent("error", str(e))
                    return
                on_fail(f"{worker} dispatch failed ({describe_exception(e)})")
                return
            _, clean = prompts.split_think(result.content)
            self._account(ctx, worker, backend, result)
            final = clean.strip()
            if not final and repeated:
                # still no answer: the last result, and a line saying what it is
                final = ("I stopped checking because the same check came back twice; this is "
                         "what it last said:\n\n" + repeated.strip())
            final = final or "(the model returned no answer)"
            if expose_trail:
                final += _tool_trail_footer(trail)
            yield AgentEvent("answer", final)
            return
        async for ev in hand_to_brain(f"{worker} hit the {cap}-step tool cap"):
            yield ev

    # ---------------------------------------------- coding pipeline (§1) --

    async def run_pipeline(self, ctx: RequestContext) -> AsyncIterator[AgentEvent]:
        """Prepare -> Execute -> Check: a distinct execution mode, not a
        variant of the generic brain loop. The cheapest adequate Claude tier
        structures the request, the best MEASURED local coder executes, and
        (unless the persona opts out) the paid tier reviews — one bounded
        retry on real problems, never a loop."""
        from ..registry.research_agent import extract_json

        self._set_request(ctx.persona)
        persona = ctx.persona or {}
        effective = self.guardrails.effective(persona)
        user_text = self._full_last_user_message(ctx)
        db = self.model_registry.db
        yield AgentEvent("think", "Coding pipeline: Prepare → Execute → Check")

        async def paid_call(model_id: str, prompt: str, purpose: str):
            """Guardrail-checked paid step; returns content or None (skipped)."""
            verdict = await self.guardrails.check_paid_call(
                model_id, self.pool.backend_info(model_id),
                self.model_registry.get(model_id), ctx.guard, effective)
            if not verdict.allowed:
                ctx.logger.record_guardrail(f"pipeline {purpose}: {verdict.reason}")
                return None, f"{purpose} skipped — {verdict.reason}"
            t0 = time.monotonic()
            # only the answer itself has the persona's output format
            with (contextlib.nullcontext() if purpose.startswith("execute") else
                  plain_replies()):
                result, backend = await self._dispatch_worker(
                    model_id, prompt, max_tokens=4096, persona=ctx.persona)
            self._account(ctx, model_id, backend, result)
            return result.content, f"{purpose} done in {time.monotonic() - t0:.0f}s"

        # -- Prepare ---------------------------------------------------------
        spec = user_text
        claude = self._cheapest_claude(persona=ctx.persona)
        if claude:
            yield AgentEvent("think", f"Prepare: structuring the request via {claude}...")
            try:
                content, note = await paid_call(
                    claude, prompts.PIPELINE_PREPARE.format(request=user_text[:12000]),
                    "prepare")
                yield AgentEvent("think", f"Prepare: {note}.")
                if content and content.strip():
                    spec = content.strip()
            except AllBackendsFailed as e:
                yield AgentEvent("think", f"Prepare failed ({e}) — executing from "
                                          f"the raw request.")
        else:
            yield AgentEvent("think", "No Claude tier reachable — executing from "
                                      "the raw request.")

        # -- Execute ----------------------------------------------------------
        # Failure discipline (found live: transient transport error during a
        # normal 70s cold model load killed the whole request, with the real
        # exception text swallowed): retry the local coder ONCE, then degrade
        # to the paid tier, and always end with clean user-facing text — never
        # a raw internal error string in the chat.
        UNREACHABLE = ("The coding pipeline could not reach any model to execute "
                       "this request — details are in the Events log. Please "
                       "retry shortly.")

        async def paid_execute_or_apology():
            if claude:
                yield_events = []
                try:
                    content, note = await paid_call(claude, spec, "execute(paid)")
                    yield_events.append(AgentEvent(
                        "answer", content if content and content.strip() else UNREACHABLE))
                except AllBackendsFailed as e:
                    db.log_event("error", "pipeline",
                                 "paid execute fallback failed too", str(e))
                    yield_events.append(AgentEvent("answer", UNREACHABLE))
                return yield_events
            if persona_list.has_list(ctx.persona):
                msg = persona_list.message(ctx.persona, persona_list.why_none(
                    self.pool, self.model_registry, ctx.persona, ctx.messages))
                persona_list.record(db, ctx.persona, msg)
                return [AgentEvent("error", msg)]
            db.log_event("error", "pipeline",
                         "no local coder and no Claude tier reachable")
            return [AgentEvent("answer", UNREACHABLE)]

        executor = self._best_local("coding", prefer_measured=True, persona=ctx.persona)
        if executor is None:
            yield AgentEvent("think", "No local coding model reachable — "
                                      "executing on the paid tier directly.")
            for ev in await paid_execute_or_apology():
                yield ev
            return

        exec_prompt = prompts.PIPELINE_EXECUTE.format(
            spec=spec, request=user_text[:8000])
        code = None
        for attempt in (1, 2):
            yield AgentEvent("think", f"Execute: dispatching to {executor} (best "
                                      f"measured local coding score"
                                      + (", retry" if attempt == 2 else "")
                                      + ") — waiting on generation...")
            t0 = time.monotonic()
            task = asyncio.ensure_future(
                self._dispatch_worker(executor, exec_prompt, persona=ctx.persona))
            async for hb_ev in self._heartbeat_events(task, f"Execute on {executor}"):
                yield hb_ev
            try:
                result, backend = await task
            except AllBackendsFailed as e:
                if attempt == 1:
                    yield AgentEvent("think", f"Execute attempt failed ({e}) — "
                                              f"retrying once (cold model loads can "
                                              f"trip transport timeouts)...")
                    continue
                db.log_event("error", "pipeline",
                             f"execute failed twice on {executor}", str(e))
                yield AgentEvent("think", f"Execute failed twice on {executor} "
                                          f"({e}) — degrading to the paid tier.")
                for ev in await paid_execute_or_apology():
                    yield ev
                return
            code = result.content
            self._account(ctx, executor, backend, result)
            if result.thinking:
                yield AgentEvent("think", f"[{executor} reasoning] "
                                          f"{result.thinking[:2000]}"
                                          + ("…" if len(result.thinking) > 2000 else ""))
            yield AgentEvent("think", f"Execute: {executor} responded in "
                                      f"{time.monotonic() - t0:.0f}s "
                                      f"({len(code)} chars).")
            break

        # -- Check ------------------------------------------------------------
        final = code
        check_on = persona.get("pipeline_check_enabled")
        check_on = True if check_on is None else bool(check_on)
        if check_on and claude and code.strip():
            yield AgentEvent("think", f"Check: {claude} reviewing the output "
                                      f"against the original request...")
            try:
                review_raw, note = await paid_call(
                    claude, prompts.PIPELINE_REVIEW.format(
                        request=user_text[:6000], code=code[:16000]), "check")
                yield AgentEvent("think", f"Check: {note}.")
                review = extract_json(review_raw or "") or {}
                if review and not review.get("adequate", True):
                    feedback = str(review.get("feedback") or "").strip()
                    yield AgentEvent("think", f"Check found problems — one retry "
                                              f"with feedback: {feedback[:300]}")
                    ctx.logger.record_guardrail("pipeline check: retry issued")
                    try:
                        retry, backend = await self._dispatch_worker(
                            executor, prompts.PIPELINE_REVISE.format(
                                spec=spec[:6000], code=code[:12000],
                                feedback=feedback[:4000]), persona=ctx.persona)
                        self._account(ctx, executor, backend, retry)
                        if retry.content.strip():
                            final = retry.content
                            yield AgentEvent("think", "Retry complete — delivering "
                                                      "the revised version.")
                    except AllBackendsFailed:
                        # Bounded degradation: forward original WITH the caveats.
                        final = (code + "\n\n---\nREVIEWER CAVEATS (retry "
                                        "unavailable):\n" + feedback)
                        yield AgentEvent("think", "Retry unavailable — forwarding "
                                                  "with reviewer caveats attached.")
                elif review:
                    yield AgentEvent("think", "Check passed — no real problems found.")
            except AllBackendsFailed as e:
                yield AgentEvent("think", f"Check unavailable ({e}) — delivering "
                                          f"unreviewed output.")
        elif not check_on:
            yield AgentEvent("think", "Check disabled for this persona "
                                      "(pipeline_check_enabled=false).")

        yield AgentEvent("answer", final)
