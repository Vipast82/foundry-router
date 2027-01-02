"""Wire-protocol adapters: Ollama, OpenAI-compatible, Anthropic-compatible.

Everything above this layer speaks one canonical format (chosen to be
OpenAI/Ollama-shaped, since two of the three protocols already are):

  message      = {"role": ..., "content": str,
                  "tool_calls": [{"id", "type": "function",
                                  "function": {"name", "arguments": dict}}]?,   # assistant
                  "tool_call_id": str?, "name": str?}                            # role=tool
  tool spec    = {"type": "function",
                  "function": {"name", "description", "parameters": <JSONSchema>}}
  ChatResult   = normalized response (content + parsed tool calls + token usage)

Adapters translate at the edge. The Anthropic adapter does the real work
(system extraction, tool_use/tool_result blocks); the other two are mostly
passthrough plus small shape fixes (OpenAI stringifies tool arguments).
"""

from __future__ import annotations

import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Optional

import httpx

from . import tcpinfo
from .. import toolcall_text

log = logging.getLogger(__name__)


@dataclass
class ChatResult:
    content: str = ""
    tool_calls: list[dict] = field(default_factory=list)  # [{"id","name","arguments":dict}]
    prompt_tokens: int = 0
    completion_tokens: int = 0
    # Model reasoning, kept OUT of content: Ollama's native message.thinking
    # when the backend separates it, plus any literal <think> blocks scrubbed
    # from content at the dispatch layer (they leak to users otherwise).
    thinking: str = ""
    # Ollama timing fields (nanoseconds), kept SEPARATE on purpose: eval_ is
    # warm-state inference time (the only latency signal safe to score);
    # load_ is cold model-load time (a shared 32GB pool means most workers
    # aren't resident, so this is contention noise, never a quality signal).
    # Zero for non-Ollama backends, which don't report them.
    eval_duration_ns: int = 0
    load_duration_ns: int = 0
    prompt_eval_duration_ns: int = 0
    # Why generation stopped: "stop" (natural end / stop token), "length" (hit
    # the max-token cap — a TRUNCATED reply, which is why a client like Cline
    # then asks to "continue"), "tool_calls", etc. Normalized across backends
    # (Ollama done_reason / OpenAI finish_reason / Anthropic stop_reason).
    finish_reason: str = ""
    # v0.181.372: the reply ended inside a tool call (at the token limit, or the stream broke
    # off): that tool's name. The call is not in tool_calls, so nothing runs half of it.
    cut_call: str = ""
    # Speculative-decoding acceptance (llama.cpp with a draft model): draft_n
    # tokens were proposed by the draft model, draft_n_accepted were verified
    # and kept by the target. accepted/proposed is the acceptance rate — THE
    # signal for tuning --spec-draft-n-max (a low rate means the draft depth is
    # too deep or the draft model mismatched, so speculation is wasting compute).
    # 0 when speculative decoding is off or the backend can't report it.
    draft_n: int = 0
    draft_n_accepted: int = 0
    # KV prefix-cache reuse: how many of this request's prompt tokens the server
    # served from cache instead of re-prefilling (OpenAI usage
    # prompt_tokens_details.cached_tokens; llama.cpp reports it too). cached /
    # prompt_tokens is the cache-hit rate — a direct read on whether the chat
    # template is keeping the prefix cache warm across turns. 0 when unavailable.
    cached_tokens: int = 0
    # v0.181.403: tokens this call WROTE to the prompt cache (Anthropic's
    # cache_creation_input_tokens). They are part of prompt_tokens and not of cached_tokens:
    # a conversation that writes its whole history on every call reads nothing back.
    # 0 when the backend does not say.
    cache_write_tokens: int = 0
    # which conversation the call belongs to (a hash, conversation_id below; set by the pool)
    conversation: str = ""
    # v0.181.406: how big the conversation is, where that is not prompt_tokens: a server that
    # makes several calls inside one may answer with their sum (caching.context_size; 0 = the same)
    context_tokens: int = 0
    # did the answer come as a stream (None = not said)
    streamed: Optional[bool] = None
    # Prompt tokens the server actually PREFILLED this call (i.e. excluding the
    # ones served from the KV prefix cache). llama.cpp reports this separately
    # as timings.prompt_n; usage.prompt_tokens is the FULL prompt. Prefill tok/s
    # must divide the processed count by prefill time — dividing the full prompt
    # would inflate the rate by the cache-hit ratio (a 90%-cached turn read 10x
    # too fast). 0 = unknown -> callers fall back to prompt_tokens.
    prefill_tokens: int = 0
    # Hidden reasoning tokens inside completion_tokens (OpenAI-style
    # usage.completion_tokens_details.reasoning_tokens — vLLM/OpenRouter report
    # it). Shows how much of the output budget thinking is eating. 0 = unknown.
    reasoning_tokens: int = 0
    # Where the duration fields came from: "server" (the backend measured them —
    # Ollama ns timings, llama.cpp `timings`), "estimated" (the router timed the
    # stream itself because the server reports nothing — vLLM/OpenRouter; the
    # prefill figure then includes network + queue time), "burst" (such an estimate that gives no
    # writing speed; set by the pool, livecount.py), or "" (no timing).
    timing_source: str = ""
    # Where the time before the first token went (streaming llama.cpp only;
    # 0 = unknown). headers_ms: request sent -> HTTP response headers back.
    # start_ms: request sent -> the server STARTED processing the prompt
    # (first prompt_progress arrival minus its own time_ms). A large start_ms
    # with a small prefill means the delay is before the engine worked on the
    # request: network (upload of a big prompt), a queue, or request setup.
    headers_ms: float = 0.0
    start_ms: float = 0.0
    # Kernel TCP counters for this request (pool/tcpinfo.py; None = unknown):
    # segments resent (packet loss) and ms the upload stalled on the server's
    # full receive window (server not reading its socket).
    tcp_retrans: Optional[int] = None
    tcp_rwnd_ms: Optional[float] = None
    raw: Any = None

    def done_frame(self) -> dict:
        """The canonical streaming done-frame for this result — every telemetry
        key a protocol can report, in one place so fallbacks never drop one."""
        return {"content": "", "done": True,
                "tool_calls": [{"id": tc["id"], "name": tc["name"],
                                "arguments": tc["arguments"]}
                               for tc in self.tool_calls] or None,
                "prompt_tokens": self.prompt_tokens,
                "completion_tokens": self.completion_tokens,
                "eval_duration_ns": self.eval_duration_ns,
                "load_duration_ns": self.load_duration_ns,
                "prompt_eval_duration_ns": self.prompt_eval_duration_ns,
                "draft_n": self.draft_n,
                "draft_n_accepted": self.draft_n_accepted,
                "cached_tokens": self.cached_tokens,
                "cache_write_tokens": self.cache_write_tokens,
                "conversation": self.conversation,
                "context_tokens": self.context_tokens,
                "streamed": self.streamed,
                "prefill_tokens": self.prefill_tokens,
                "reasoning_tokens": self.reasoning_tokens,
                "timing_source": self.timing_source,
                "headers_ms": self.headers_ms,
                "start_ms": self.start_ms,
                "tcp_retrans": self.tcp_retrans,
                "tcp_rwnd_ms": self.tcp_rwnd_ms,
                "cut_call": self.cut_call,
                "finish_reason": self.finish_reason}

    @classmethod
    def from_done_frame(cls, chunk: dict, content: str = "",
                        tool_calls: Optional[list] = None) -> "ChatResult":
        """Inverse of done_frame(): rebuild a result from a stream's done frame
        (plus the content/tool calls the caller accumulated), so streamed and
        blocking calls feed telemetry through the exact same path."""
        c = chunk or {}
        return cls(content=content,
                   tool_calls=list(tool_calls if tool_calls is not None
                                   else (c.get("tool_calls") or [])),
                   prompt_tokens=int(c.get("prompt_tokens") or 0),
                   completion_tokens=int(c.get("completion_tokens") or 0),
                   eval_duration_ns=int(c.get("eval_duration_ns") or 0),
                   load_duration_ns=int(c.get("load_duration_ns") or 0),
                   prompt_eval_duration_ns=int(c.get("prompt_eval_duration_ns") or 0),
                   finish_reason=c.get("finish_reason") or "",
                   cut_call=c.get("cut_call") or "",
                   draft_n=int(c.get("draft_n") or 0),
                   draft_n_accepted=int(c.get("draft_n_accepted") or 0),
                   cached_tokens=int(c.get("cached_tokens") or 0),
                   cache_write_tokens=int(c.get("cache_write_tokens") or 0),
                   conversation=str(c.get("conversation") or ""),
                   context_tokens=int(c.get("context_tokens") or 0),
                   streamed=c.get("streamed"),
                   prefill_tokens=int(c.get("prefill_tokens") or 0),
                   reasoning_tokens=int(c.get("reasoning_tokens") or 0),
                   timing_source=c.get("timing_source") or "",
                   headers_ms=float(c.get("headers_ms") or 0),
                   start_ms=float(c.get("start_ms") or 0),
                   tcp_retrans=c.get("tcp_retrans"),
                   tcp_rwnd_ms=c.get("tcp_rwnd_ms"))


# Request controls that ride in `options` for the openai / anthropic dialects
# but aren't Ollama options — stripped before an Ollama call.
_NON_OLLAMA_OPTIONS = {"tool_choice", "parallel_tool_calls", "chat_template_kwargs",
                       "logit_bias", "reasoning_effort"}


class ProtocolError(Exception):
    """A backend answered but the exchange failed (HTTP error, bad payload)."""


def _parse_arguments(args: Any) -> dict:
    """Tool-call arguments arrive as a dict (Ollama/Anthropic) or a JSON string
    (OpenAI). Small local models also occasionally emit malformed JSON — treat
    that as an empty-args call rather than failing the whole request; the brain
    sees the tool result complain and can retry."""
    if isinstance(args, dict):
        return args
    if isinstance(args, str):
        try:
            parsed = json.loads(args)
            return parsed if isinstance(parsed, dict) else {"value": parsed}
        except ValueError as e:
            log.warning("unparseable tool arguments: %d characters, %s", len(args),
                        getattr(e, "msg", "") or type(e).__name__)
            return {}
    return {}


def _tool_call(id_: Any, name: str, raw: Any) -> dict:
    """A parsed tool call. When the model's arguments aren't valid JSON the
    call still goes through with {} — but `arguments_error` keeps the raw text,
    so a Foundry-run tool loop can tell the model to fix its arguments instead
    of silently running the tool with nothing."""
    args = _parse_arguments(raw)
    tc = {"id": id_ or _new_id(), "name": name, "arguments": args}
    if isinstance(raw, str) and raw.strip() and not args:
        try:
            json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            tc["arguments_error"] = raw[:500]
    return tc


def _whole_calls(calls: Optional[list], cut: bool, empty=()) -> tuple[list, str]:
    """(the calls that are complete, the name of one that was cut off). Only a reply that was
    `cut` can hold half a call: its arguments are no JSON, or (its place is in `empty`) it had
    no arguments yet."""
    calls = list(calls or [])
    if not cut:
        return calls, ""
    half = [i for i, c in enumerate(calls) if c.get("arguments_error") or i in empty]
    return ([c for i, c in enumerate(calls) if i not in half],
            str(calls[half[0]].get("name") or "a tool") if half else "")


def _new_id() -> str:
    return "call_" + uuid.uuid4().hex[:12]


class ThinkSplitter:
    """Route a model's literal <think>…</think> block at the START of its reply
    to the thinking channel, while streaming.

    Servers that don't separate reasoning themselves (llama.cpp run with
    --reasoning-format none, some chat templates, Ollama with think off on a
    model that reasons anyway) put the chain of thought inline in `content`.
    Clients then show it as raw "<think>" text in the answer instead of their
    thinking panel. Only a block that OPENS the reply is treated as reasoning
    (a literal "<think>" later in an answer — e.g. in code — is left alone),
    and tags split across chunks are handled."""
    OPEN, CLOSE = "<think>", "</think>"

    def __init__(self):
        self.state = "start"            # start | think | content
        self.buf = ""

    def feed(self, text: str) -> tuple[str, str]:
        """-> (content, thinking) to emit now."""
        if not text:
            return "", ""
        if self.state == "content":
            return text, ""
        self.buf += text
        if self.state == "start":
            s = self.buf.lstrip()
            if not s or (len(s) < len(self.OPEN) and self.OPEN.startswith(s)):
                return "", ""               # whitespace or a partial "<thi": wait
            if s.startswith(self.OPEN):
                self.buf, self.state = s[len(self.OPEN):], "think"
            else:
                out, self.buf, self.state = self.buf, "", "content"
                return out, ""
        # state == think
        i = self.buf.find(self.CLOSE)
        if i >= 0:
            thinking = self.buf[:i]
            rest = self.buf[i + len(self.CLOSE):].lstrip("\n")
            self.buf, self.state = "", "content"
            return rest, thinking
        keep = next((k for k in range(min(len(self.CLOSE) - 1, len(self.buf)), 0, -1)
                     if self.CLOSE.startswith(self.buf[-k:])), 0)
        thinking = self.buf[:len(self.buf) - keep]
        self.buf = self.buf[len(self.buf) - keep:]
        return "", thinking

    def flush(self) -> tuple[str, str]:
        buf, self.buf = self.buf, ""
        if self.state == "think":
            return "", buf
        return buf, ""

    @classmethod
    def split(cls, content: str, thinking: str = "") -> tuple[str, str]:
        """Non-streaming form: -> (content, thinking)."""
        if not content or "<think>" not in content:
            return content, thinking
        sp = cls()
        c1, t1 = sp.feed(content)
        c2, t2 = sp.flush()
        t = (t1 + t2).strip()
        return (c1 + c2), ((thinking + "\n" + t).strip() if thinking else t)


def pair_tool_call_ids(messages: list[dict]) -> list[dict]:
    """Give every assistant tool call an id and every tool result the id of
    the call it answers — deterministically.

    Ollama-API clients (Cline, Open WebUI) send earlier tool calls and their
    results back WITHOUT ids (Ollama pairs them by order / tool_name). The
    OpenAI and Anthropic wire formats need them paired (tool_call_id /
    tool_use_id): minting a random id on each side separately produced an
    unpaired call + orphan result, which vLLM / OpenRouter / Claude reject and
    llama.cpp templates misattribute. Ids are derived from the message
    position + call, so the same history yields the same ids every turn
    (prompt-cache friendly). Missing tool-result names are filled from the
    call too (Ollama's tool_name)."""
    import hashlib
    out: list[dict] = []
    pending: list[dict] = []            # calls of the last assistant turn not yet answered
    for i, m in enumerate(messages or []):
        m = dict(m)
        if m.get("role") == "assistant" and m.get("tool_calls"):
            calls = []
            for j, tc in enumerate(m["tool_calls"]):
                tc = dict(tc)
                fn = tc.get("function") or {}
                if not tc.get("id"):
                    raw = f"{i}:{j}:{fn.get('name')}:{json.dumps(fn.get('arguments'), sort_keys=True, default=str)}"
                    # this shape is mixed_rounds._FILLED_ID: keep the two the same
                    tc["id"] = "call_" + hashlib.sha1(raw.encode()).hexdigest()[:16]
                calls.append(tc)
            m["tool_calls"] = calls
            pending = [{"id": c["id"], "name": (c.get("function") or {}).get("name")}
                       for c in calls]
        elif m.get("role") == "tool":
            if m.get("tool_call_id"):
                match = next((p for p in pending if p["id"] == m["tool_call_id"]), None)
            else:
                name = m.get("name") or m.get("tool_name")
                match = (next((p for p in pending if name and p["name"] == name), None)
                         or (pending[0] if pending else None))
                if match:
                    m["tool_call_id"] = match["id"]
            if match:
                if not (m.get("name") or m.get("tool_name")) and match.get("name"):
                    m["name"] = match["name"]
                pending = [p for p in pending if p is not match]
        out.append(m)
    return out


# Base64 magic prefixes — clients send bare base64 with no media type, but
# Anthropic/OpenAI image blocks require one. Sniff it from the first bytes.
_IMAGE_MAGIC = (("iVBOR", "image/png"), ("/9j/", "image/jpeg"),
                ("R0lGOD", "image/gif"), ("UklGR", "image/webp"))


def _image_media_type(b64: str) -> str:
    for prefix, media_type in _IMAGE_MAGIC:
        if b64.startswith(prefix):
            return media_type
    return "image/jpeg"  # most common fallback; backends tolerate mismatches


def _llamacpp_timings(timings: Any) -> dict:
    """Normalize llama.cpp's `timings` object into the same ns fields Ollama
    reports, so decode/prefill tok/s come out backend-agnostic. llama.cpp gives
    prompt_ms/predicted_ms (+ *_n token counts) on its OpenAI-compat responses
    and stream tails; anything missing stays 0. vLLM/OpenAI send no timings ->
    all zeros (those backends simply have no per-request speed telemetry)."""
    t = timings if isinstance(timings, dict) else {}

    def _ms_ns(key):
        v = t.get(key)
        return int(float(v) * 1e6) if isinstance(v, (int, float)) else 0

    return {"prompt_eval_duration_ns": _ms_ns("prompt_ms"),
            "eval_duration_ns": _ms_ns("predicted_ms"),
            "prompt_n": int(t.get("prompt_n") or 0),
            "predicted_n": int(t.get("predicted_n") or 0),
            # Speculative-decoding counters — present only when a draft model is
            # loaded; absent (0) otherwise. draft_n = tokens proposed by the
            # draft, draft_n_accepted = tokens the target verified and kept.
            "draft_n": int(t.get("draft_n") or 0),
            "draft_n_accepted": int(t.get("draft_n_accepted") or 0),
            # Prompt tokens reused from the KV cache (not re-prefilled). Newer
            # llama-server builds report it here even when usage carries no
            # prompt_tokens_details, so it's the cache-hit fallback.
            "cache_n": int(t.get("cache_n") or 0)}


def _reasoning_tokens(usage: Any) -> int:
    """Hidden reasoning tokens counted inside completion_tokens — OpenAI-style
    usage.completion_tokens_details.reasoning_tokens (vLLM, OpenRouter)."""
    u = usage if isinstance(usage, dict) else {}
    d = u.get("completion_tokens_details")
    if isinstance(d, dict):
        return int(d.get("reasoning_tokens") or 0)
    return 0


def _cached_tokens(usage: Any) -> int:
    """Prompt tokens the server served from its KV prefix cache instead of
    re-prefilling — OpenAI's usage.prompt_tokens_details.cached_tokens, which
    llama.cpp populates too. 0 when the backend doesn't report it."""
    u = usage if isinstance(usage, dict) else {}
    details = u.get("prompt_tokens_details")
    if isinstance(details, dict) and details.get("cached_tokens") is not None:
        return int(details.get("cached_tokens") or 0)
    # Some builds surface it flat rather than nested.
    return int(u.get("cached_tokens") or 0)


class BaseProtocol:
    """One instance per backend. Owns no connection state beyond the shared
    httpx client passed in (connection pooling lives there)."""

    def __init__(self, url: str, api_key: Optional[str], client: httpx.AsyncClient,
                 flavor: Optional[str] = None, meridian_profile: Optional[str] = None,
                 meridian_agent: Optional[str] = None):
        self.url = url.rstrip("/")
        self.api_key = api_key or None
        self.client = client
        # Server-software flavor (ollama / llamacpp / unsloth / vllm / openai),
        # from the backend config. Lets a protocol tailor the wire body to the
        # actual server — e.g. only send non-standard sampling controls to the
        # local runners that understand them, not to a strict OpenAI endpoint.
        self.flavor = flavor or None
        # Meridian routing profile — sent as x-meridian-profile so a backend can
        # pin its calls to a specific Claude account (anthropic path only).
        self.meridian_profile = meridian_profile or None
        self.meridian_agent = meridian_agent or None

    async def list_models(self) -> list[str]:
        raise NotImplementedError

    async def chat(self, model: str, messages: list[dict], tools: Optional[list[dict]] = None,
                   options: Optional[dict] = None, keep_alive: Any = None,
                   max_tokens: int = 4096, think: Any = None, fmt: Any = None) -> ChatResult:
        raise NotImplementedError

    async def embed(self, model: str, inputs: list[str],
                    options: Optional[dict] = None, keep_alive: Any = None,
                    truncate: Optional[bool] = None,
                    dimensions: Optional[int] = None) -> dict:
        """Embeddings: {"embeddings": [[float…]…], "prompt_eval_count": int,
        "total_duration"/"load_duration": ns (Ollama only)}."""
        raise ProtocolError("this backend type does not serve embeddings")

    async def chat_stream(self, model: str, messages: list[dict], tools=None,
                          options: Optional[dict] = None, keep_alive=None,
                          think=None, max_tokens=None, fmt=None) -> AsyncIterator[dict]:
        """Token-level streaming fallback. Concrete protocols override this with
        real SSE streaming; this degraded default (one content chunk + a done
        frame) forwards EVERY capability param to chat() so a fallback still
        honors tools/think/max_tokens/fmt and surfaces tool calls + thinking."""
        result = await self.chat(model, messages, tools=tools, options=options,
                                 keep_alive=keep_alive,
                                 max_tokens=max_tokens or 4096, think=think, fmt=fmt)
        yield {"content": result.content, "done": False,
               "thinking": result.thinking or ""}
        yield result.done_frame()


# --------------------------------------------------------------------------- #
# Ollama                                                                      #
# --------------------------------------------------------------------------- #

def context_length_from_model_info(info: dict) -> Optional[int]:
    """Ollama's /api/show model_info carries the trained context window under an
    architecture-prefixed key — qwen2.context_length, llama.context_length,
    etc. — so match by suffix rather than a hardcoded name."""
    if not isinstance(info, dict):
        return None
    for key, val in info.items():
        if key.endswith(".context_length") and isinstance(val, (int, float)) and val > 0:
            return int(val)
    return None


class OllamaProtocol(BaseProtocol):
    async def list_models(self) -> list[str]:
        r = await self.client.get(f"{self.url}/api/tags", timeout=10)
        r.raise_for_status()
        return [m["name"] for m in r.json().get("models", [])]

    async def loaded_models(self) -> list[str]:
        """Models currently resident in VRAM (Ollama /api/ps) — lets routing
        prefer an already-loaded model over one that would force an unload/
        reload, and lets the UI show what's warm."""
        r = await self.client.get(f"{self.url}/api/ps", timeout=10)
        r.raise_for_status()
        return [m.get("name") or m.get("model") for m in r.json().get("models", [])
                if m.get("name") or m.get("model")]

    async def loaded_models_detail(self) -> list[dict]:
        """Per-model VRAM residency from /api/ps: name + size_vram (bytes in
        GPU memory), total size, and expiry. What the Live view needs to show
        how much VRAM each warm model is holding."""
        r = await self.client.get(f"{self.url}/api/ps", timeout=10)
        r.raise_for_status()
        out = []
        for m in r.json().get("models", []):
            name = m.get("name") or m.get("model")
            if not name:
                continue
            out.append({"model": name,
                        "size_vram": m.get("size_vram") or 0,
                        "size": m.get("size") or 0,
                        "expires_at": m.get("expires_at"),
                        # Newer Ollama reports the context the model is loaded
                        # with — the real KV-cache size, not the trained max.
                        "context": int(m.get("context_length") or 0),
                        "digest": m.get("digest") or "",
                        "details": m.get("details") or {}})
        return out

    async def embed(self, model, inputs, options=None, keep_alive=None,
                    truncate=None, dimensions=None) -> dict:
        body: dict = {"model": model, "input": inputs}
        if options:
            body["options"] = options
        if keep_alive is not None:
            body["keep_alive"] = keep_alive
        if truncate is not None:
            body["truncate"] = truncate
        if dimensions:
            body["dimensions"] = int(dimensions)
        r = await self.client.post(f"{self.url}/api/embed", json=body)
        if r.status_code >= 400:
            raise ProtocolError(f"ollama {self.url} /api/embed HTTP {r.status_code}: {r.text[:300]}")
        d = r.json() or {}
        return {"embeddings": d.get("embeddings") or [],
                "prompt_eval_count": int(d.get("prompt_eval_count") or 0),
                "total_duration": int(d.get("total_duration") or 0),
                "load_duration": int(d.get("load_duration") or 0)}

    async def show_context_length(self, model: str) -> Optional[int]:
        """The model's real trained context window from its GGUF metadata —
        authoritative per-model ground truth Ollama already exposes (and which
        OpenRouter, being cloud-only, never has for local pulls)."""
        r = await self.client.post(f"{self.url}/api/show",
                                   json={"model": model}, timeout=15)
        if r.status_code >= 400:
            raise ProtocolError(
                f"ollama {self.url} /api/show HTTP {r.status_code}: {r.text[:200]}")
        return context_length_from_model_info((r.json() or {}).get("model_info") or {})

    async def show_capabilities(self, model: str) -> list[str]:
        """The model's declared capabilities from /api/show — modern Ollama lists
        e.g. 'completion', 'tools', 'vision', 'thinking', 'insert', 'embedding'.
        Direct API ground truth, used to auto-tag vision and advertise real
        capabilities to clients (AnythingLLM / Open WebUI gate features on them)."""
        r = await self.client.post(f"{self.url}/api/show",
                                   json={"model": model}, timeout=15)
        if r.status_code >= 400:
            raise ProtocolError(
                f"ollama {self.url} /api/show HTTP {r.status_code}: {r.text[:200]}")
        caps = (r.json() or {}).get("capabilities") or []
        return [str(c) for c in caps] if isinstance(caps, list) else []

    def _payload(self, model, messages, tools, options, keep_alive, stream,
                 think=None, max_tokens=None, fmt=None):
        # Strip canonical-format fields Ollama doesn't know; keep tool_calls
        # (it accepts them on assistant messages) but drop OpenAI-style ids.
        msgs = []
        for m in messages:
            mm = {"role": m["role"], "content": m.get("content") or ""}
            if m.get("tool_calls"):
                mm["tool_calls"] = [
                    {**({"id": tc["id"]} if tc.get("id") else {}),
                     "function": {"name": tc["function"]["name"],
                                  "arguments": _parse_arguments(tc["function"].get("arguments"))}}
                    for tc in m["tool_calls"]
                ]
            if m["role"] == "tool" and m.get("name"):
                mm["tool_name"] = m["name"]
            if m.get("images"):  # Ollama-native multimodal field, passthrough
                mm["images"] = m["images"]
            if m["role"] == "assistant" and m.get("thinking"):
                mm["thinking"] = m["thinking"]     # prior-turn reasoning (Ollama field)
            msgs.append(mm)
        payload: dict = {"model": model, "messages": msgs, "stream": stream}
        if tools:
            payload["tools"] = tools
        # Cap output tokens via Ollama's num_predict. Without this a generation
        # runs until the context fills (or the model stops on its own) — a real
        # runaway/timeout risk with heavy reasoning. Client-sent num_predict
        # wins; otherwise the dispatch layer's max_tokens becomes the ceiling.
        opts = {k: v for k, v in (options or {}).items() if k not in _NON_OLLAMA_OPTIONS}
        if max_tokens and "num_predict" not in opts:
            opts["num_predict"] = int(max_tokens)
        if opts:
            payload["options"] = opts
        if keep_alive is not None:
            payload["keep_alive"] = keep_alive
        # Reasoning effort: Ollama's top-level `think` field. A level string
        # ("low"/"medium"/"high"/"xhigh") or a bool (True/False). The dispatch
        # layer only passes it for models that support thinking.
        if think is not None:
            payload["think"] = think
        # Structured output: Ollama's top-level `format` — "json" or a JSON
        # schema object. Constrains the model to valid JSON (tool/data reliability).
        if fmt is not None:
            payload["format"] = fmt
        return payload

    async def chat(self, model, messages, tools=None, options=None,
                   keep_alive=None, max_tokens=4096, think=None, fmt=None) -> ChatResult:
        payload = self._payload(model, messages, tools, options, keep_alive,
                                stream=False, think=think, max_tokens=max_tokens, fmt=fmt)
        r = await self.client.post(f"{self.url}/api/chat", json=payload)
        if r.status_code >= 400:
            raise ProtocolError(f"ollama {self.url} HTTP {r.status_code}: {r.text[:300]}")
        data = r.json()
        msg = data.get("message", {}) or {}
        tool_calls = [
            {"id": tc.get("id") or _new_id(), "name": tc["function"]["name"],
             "arguments": _parse_arguments(tc["function"].get("arguments"))}
            for tc in (msg.get("tool_calls") or [])
        ]
        _c, _t = ThinkSplitter.split(msg.get("content") or "", msg.get("thinking") or "")
        return ChatResult(
            content=_c,
            tool_calls=tool_calls,
            prompt_tokens=data.get("prompt_eval_count") or 0,
            completion_tokens=data.get("eval_count") or 0,
            # Reasoning models served with think-parsing enabled put their
            # reasoning here, not in content — dropping it silently is fine
            # for correctness but wasteful for narration; carry it along.
            # Inline <think> blocks (think-parsing off) are split out too.
            thinking=_t,
            # Warm-inference vs cold-load timing, kept apart for scoring.
            eval_duration_ns=data.get("eval_duration") or 0,
            load_duration_ns=data.get("load_duration") or 0,
            prompt_eval_duration_ns=data.get("prompt_eval_duration") or 0,
            finish_reason=data.get("done_reason") or "",
            timing_source="server" if data.get("eval_duration") else "",
            raw=data,
        )

    async def chat_stream(self, model, messages, tools=None, options=None,
                          keep_alive=None, think=None, max_tokens=None,
                          fmt=None) -> AsyncIterator[dict]:
        """Token-level streaming. Now carries tools through and surfaces
        tool_calls + thinking per chunk, so direct-dispatch can stream a coding
        client's turn live — each chunk is real proof the backend is generating,
        and it resets the read timeout (no total-time wall)."""
        payload = self._payload(model, messages, tools, options, keep_alive,
                                stream=True, think=think, max_tokens=max_tokens, fmt=fmt)
        n_empty = 0
        splitter = ThinkSplitter()
        async with self.client.stream("POST", f"{self.url}/api/chat", json=payload) as r:
            if r.status_code >= 400:
                body = await r.aread()
                raise ProtocolError(f"ollama {self.url} HTTP {r.status_code}: {body[:300]!r}")
            async for line in r.aiter_lines():
                if not line.strip():
                    continue
                try:
                    data = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(data, dict) and data.get("error"):
                    # Ollama's mid-stream failure line (after the 200): a failed
                    # generation, not progress (v0.181.294; the plain path raises too)
                    raise ProtocolError(f"ollama {self.url} stream error: "
                                        f"{str(data.get('error'))[:300]}")
                msg = data.get("message") or {}
                tool_calls = [
                    {"id": tc.get("id") or _new_id(), "name": tc["function"]["name"],
                     "arguments": _parse_arguments(tc["function"].get("arguments"))}
                    for tc in (msg.get("tool_calls") or [])
                ] or None
                if data.get("done"):
                    fc, ft = splitter.flush()
                    if fc or ft:
                        yield {"content": fc, "done": False, "thinking": ft}
                    yield {"content": "", "done": True, "tool_calls": tool_calls,
                           "prompt_tokens": data.get("prompt_eval_count") or 0,
                           "completion_tokens": data.get("eval_count") or 0,
                           "eval_duration_ns": data.get("eval_duration") or 0,
                           "load_duration_ns": data.get("load_duration") or 0,
                           "prompt_eval_duration_ns": data.get("prompt_eval_duration") or 0,
                           "timing_source": "server" if data.get("eval_duration") else "",
                           "finish_reason": data.get("done_reason") or ""}
                else:
                    c, th = msg.get("content") or "", msg.get("thinking") or ""
                    if c:
                        c, th2 = splitter.feed(c)
                        th = th + th2
                    if not (c or th or tool_calls):
                        # Ollama is generating something it doesn't show yet
                        # (a tool call being parsed): progress, not silence.
                        n_empty += 1
                        yield {"content": "", "done": False,
                               "progress": {"tokens": n_empty}}
                        continue
                    yield {"content": c, "done": False, "tool_calls": tool_calls,
                           "thinking": th}


# --------------------------------------------------------------------------- #
# OpenAI-compatible (llama.cpp, vLLM, Unsloth, OpenRouter, LiteLLM)           #
# --------------------------------------------------------------------------- #

# Output-budget fitting. vLLM (and strict OpenAI) REJECT a request whose prompt
# + max_tokens exceeds the model's context instead of truncating the reply, so a
# long conversation plus the router's worker_max_tokens (8192) 400s even though
# the prompt itself fits. The error states both numbers; parse them and retry
# once with the output budget that actually fits.
_CTX_MAX_RE = re.compile(r"maximum context length is (\d+)")
_CTX_INPUT_RES = (re.compile(r"\((\d+) in the messages"),
                  re.compile(r"has (\d+) input tokens"),
                  re.compile(r"resulted in (\d+) tokens"))


def _fit_max_tokens(error_text: str, requested: int) -> Optional[int]:
    """A smaller max_tokens that fits the context the backend just told us
    about, or None when the error isn't an output-budget overflow (or the
    prompt alone doesn't fit — shrinking the reply can't fix that)."""
    m = _CTX_MAX_RE.search(error_text or "")
    if not m:
        return None
    ctx = int(m.group(1))
    for rx in _CTX_INPUT_RES:
        mi = rx.search(error_text)
        if mi:
            room = ctx - int(mi.group(1)) - 16      # small safety margin
            return room if 64 <= room < int(requested or 0) else None
    return None


def _entry_loaded(entry: dict) -> bool:
    """llama-server "router mode" (multi-model) tags each /v1/models entry with
    a status; only loaded ones are resident."""
    st = entry.get("status")
    if isinstance(st, dict):
        st = st.get("value")
    return str(st or "").lower() in ("loaded", "ready", "running")


class OpenAIProtocol(BaseProtocol):
    # Standard OpenAI sampling fields — safe to send to ANY openai-dialect
    # endpoint (including strict OpenAI / OpenRouter).
    _STD_SAMPLING = ("temperature", "top_p", "presence_penalty",
                     "frequency_penalty", "seed", "stop", "logit_bias")
    # Non-standard sampling controls understood by the LOCAL runners but
    # rejected by a strict OpenAI endpoint. Each flavor gets the set its server
    # actually implements, so a mixed fleet each gets its full knob set without
    # 400ing the strict ones. Generic set (Unsloth / unknown local runner):
    _EXTRA_SAMPLING = ("top_k", "min_p", "repeat_penalty", "repetition_penalty",
                       "typical_p", "tfs_z", "mirostat", "mirostat_tau",
                       "mirostat_eta")
    # llama-server's full /v1/chat/completions extension set (tools/server
    # README): DRY + XTC anti-repetition samplers, top-n-sigma, dynamic
    # temperature, sampler ordering, grammar / json_schema constraints, slot
    # pinning and per-request timings. (cache_prompt is always on: caching.py)
    _LLAMACPP_SAMPLING = (
        "top_k", "min_p", "typical_p", "repeat_penalty", "repeat_last_n",
        "tfs_z", "mirostat", "mirostat_tau", "mirostat_eta",
        "dry_multiplier", "dry_base", "dry_allowed_length", "dry_penalty_last_n",
        "dry_sequence_breakers", "xtc_probability", "xtc_threshold",
        "top_n_sigma", "dynatemp_range", "dynatemp_exponent", "min_keep",
        "n_keep", "n_probs", "samplers", "id_slot", "ignore_eos",
        "t_max_predict_ms", "grammar", "json_schema", "reasoning_format",
        "post_sampling_probs", "n_indent", "timings_per_token", "lora")
    # vLLM's extra sampling / generation params (OpenAI server "extra
    # parameters"): repetition controls, min_tokens, stop-token ids, guided
    # (structured) decoding, scheduling priority, prompt truncation.
    _VLLM_SAMPLING = (
        "top_k", "min_p", "repetition_penalty", "length_penalty", "min_tokens",
        "stop_token_ids", "ignore_eos", "skip_special_tokens",
        "spaces_between_special_tokens", "include_stop_str_in_output",
        "truncate_prompt_tokens", "bad_words", "allowed_token_ids", "priority",
        "prompt_logprobs", "guided_json", "guided_regex", "guided_choice",
        "guided_grammar", "guided_decoding_backend", "structured_outputs")
    _FLAVOR_SAMPLING = {"llamacpp": _LLAMACPP_SAMPLING, "vllm": _VLLM_SAMPLING,
                        "unsloth": _EXTRA_SAMPLING}
    # Same knob, different spelling per server — clients (and persona sampling
    # defaults) speak Ollama, so translate rather than silently drop.
    _SAMPLING_ALIASES = {"llamacpp": {"repetition_penalty": "repeat_penalty",
                                      "num_keep": "n_keep"},
                         "vllm": {"repeat_penalty": "repetition_penalty"}}
    _LOCAL_FLAVORS = {"llamacpp", "unsloth", "vllm"}
    _ENTRIES_TTL = 5.0          # /v1/models metadata cache (seconds)
    _SWAP_RECHECK = 60.0        # how long a "not llama-swap" verdict is trusted

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._entries: list[dict] = []
        self._entries_ts = 0.0
        self._swap_verdict: Optional[bool] = None
        self._swap_ts = 0.0

    def _headers(self) -> dict:
        from .. import request_context
        h = {"Content-Type": "application/json"}
        if self.api_key:
            h["Authorization"] = f"Bearer {self.api_key}"
        # Same request id Foundry logs (request_log / mcp_call_log): vLLM adopts
        # X-Request-Id as its own request id, so one id traces a call across
        # the client, Foundry and the engine's logs. Servers that don't know
        # it (llama.cpp) ignore it.
        rid = request_context.request_id()
        if rid:
            h["X-Request-Id"] = rid
        return h

    def _base(self) -> str:
        # Accept both ".../v1" and bare host urls.
        return self.url if self.url.endswith("/v1") else f"{self.url}/v1"

    def _root(self) -> str:
        """Server root (no /v1) — where llama.cpp's /props, /slots, /metrics and
        vLLM's /metrics, /version live."""
        return self.url[:-3].rstrip("/") if self.url.endswith("/v1") else self.url

    @property
    def _local(self) -> bool:
        return (self.flavor or "openai") in self._LOCAL_FLAVORS

    async def list_models(self) -> list[str]:
        r = await self.client.get(f"{self._base()}/models", headers=self._headers(), timeout=15)
        r.raise_for_status()
        data = [m for m in (r.json().get("data") or []) if isinstance(m, dict)]
        # Keep the full entries: vLLM carries max_model_len, llama.cpp carries
        # meta (n_ctx_train, n_params, size) — context + size for free.
        self._entries, self._entries_ts = data, time.monotonic()
        return [m["id"] for m in data if m.get("id")]

    async def _models_entries(self) -> list[dict]:
        if time.monotonic() - self._entries_ts > self._ENTRIES_TTL or not self._entries:
            await self.list_models()
        return self._entries

    async def _get_json(self, path: str, timeout: float = 10) -> Any:
        r = await self.client.get(f"{self._root()}{path}", headers=self._headers(),
                                  timeout=timeout)
        r.raise_for_status()
        return r.json()

    async def _props(self, model: Optional[str] = None) -> dict:
        path = "/props" + (f"?model={model}" if model else "")
        data = await self._get_json(path)
        return data if isinstance(data, dict) else {}

    async def swap_running(self) -> Optional[list[dict]]:
        """llama-swap (the model-swapping proxy in front of llama-server) lists
        resident models at GET /running. Returns that list, or None when this
        isn't llama-swap. A negative verdict is cached so plain llama-server
        isn't probed for a 404 on every Live refresh."""
        if (self.flavor or "") != "llamacpp":
            return None
        now = time.monotonic()
        if self._swap_verdict is False and now - self._swap_ts < self._SWAP_RECHECK:
            return None
        try:
            data = await self._get_json("/running", timeout=5)
        except Exception:
            data = None
        if isinstance(data, dict) and isinstance(data.get("running"), list):
            self._swap_verdict, self._swap_ts = True, now
            return [r for r in data["running"] if isinstance(r, dict)]
        self._swap_verdict, self._swap_ts = False, now
        return None

    async def loaded_models_detail(self) -> list[dict]:
        """What this server is serving, for the Live VRAM table.

        * vLLM — every /v1/models entry, context = its max_model_len.
        * llama-swap — the models /running says are resident.
        * llama-server router mode — /v1/models entries whose status is loaded.
        * plain llama-server — ONE model; /props gives the SERVING context
          (per-slot n_ctx, what actually bounds a request) and slot count.
        None of these report VRAM bytes over HTTP, so size_vram=0 ("—");
        llama.cpp's /v1/models meta.size (weights file bytes) rides as `size`.

        The model NAME must be the /v1/models id — the exact string this server
        advertises and that requests (and therefore the perf registry) are keyed
        on. Deriving a prettier name from model_path instead breaks the join, so
        the whole perf row reads null even though the numbers were recorded."""
        if not self._local:
            return []
        flavor = self.flavor or "openai"
        entries: list[dict] = []
        try:
            entries = await self._models_entries()
        except Exception:
            pass
        if flavor == "vllm":
            return [{"model": e["id"], "size_vram": 0, "size": 0,
                     "context": int(e.get("max_model_len") or 0)}
                    for e in entries if e.get("id")]

        def _row(e: dict, context: int = 0, **extra) -> dict:
            meta = e.get("meta") if isinstance(e.get("meta"), dict) else {}
            return {"model": e.get("id"), "size_vram": 0,
                    "size": int(meta.get("size") or 0), "context": int(context or 0),
                    **extra}

        running = await self.swap_running()
        if running is not None:
            by_id = {e.get("id"): e for e in entries}
            return [_row(by_id.get(r.get("model")) or {"id": r.get("model")},
                         state=r.get("state") or "")
                    for r in running if r.get("model")]
        if any("status" in e for e in entries):
            loaded = [e for e in entries if _entry_loaded(e)]
            if len(loaded) != 1:
                return [_row(e) for e in loaded]
            entries = loaded
        # Plain llama-server (or a single loaded router model).
        model_entry = entries[0] if entries else {}
        n_ctx = 0
        slots = None
        try:
            data = await self._props()
            gen = data.get("default_generation_settings") or {}
            n_ctx = gen.get("n_ctx") or data.get("n_ctx") or 0
            slots = data.get("total_slots")
            if not model_entry.get("id"):
                path = data.get("model_path") or gen.get("model") or data.get("model") or ""
                model_entry = {"id": path.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]}
        except Exception:
            pass
        if not model_entry.get("id"):
            return []
        extra = {"slots": int(slots)} if isinstance(slots, int) and slots > 0 else {}
        return [_row(model_entry, n_ctx, **extra)]

    async def show_context_length(self, model: str) -> Optional[int]:
        """The context a request to `model` can actually use. vLLM: the entry's
        max_model_len. llama.cpp: the SERVING per-slot n_ctx from /props when this
        process serves just that model, else the trained window from
        /v1/models meta.n_ctx_train (never /props on llama-swap — that would
        trigger a model load)."""
        if not self._local:
            return None
        entries = await self._models_entries()
        e = next((x for x in entries if x.get("id") == model), None)
        if (self.flavor or "") == "vllm":
            v = (e or {}).get("max_model_len")
            return int(v) if v else None
        if (self.flavor or "") == "llamacpp" and len(entries) <= 1 \
                and await self.swap_running() is None:
            try:
                gen = (await self._props()).get("default_generation_settings") or {}
                if gen.get("n_ctx"):
                    return int(gen["n_ctx"])
            except Exception:
                pass
        meta = (e or {}).get("meta") if isinstance((e or {}).get("meta"), dict) else {}
        return int(meta["n_ctx_train"]) if meta.get("n_ctx_train") else None

    async def show_capabilities(self, model: str) -> list[str]:
        """llama.cpp /props capabilities for a single-model server: vision/audio
        from `modalities`, tools from the chat template's declared caps (needs
        --jinja). [] when unknown — never guessed."""
        if (self.flavor or "") != "llamacpp":
            return []
        entries = await self._models_entries()
        if len(entries) > 1 or await self.swap_running() is not None:
            return []
        data = await self._props()
        caps = ["completion"]
        mods = data.get("modalities") or {}
        if mods.get("vision"):
            caps.append("vision")
        if mods.get("audio"):
            caps.append("audio")
        tcaps = data.get("chat_template_caps") or {}
        if tcaps.get("supports_tools") or tcaps.get("supports_tool_calls"):
            caps.append("tools")
        return caps

    async def server_version(self) -> str:
        """vLLM GET /version; llama.cpp /props build_info. "" when unknown."""
        try:
            if (self.flavor or "") == "vllm":
                return str((await self._get_json("/version", timeout=5) or {}).get("version") or "")
            if (self.flavor or "") == "llamacpp" and await self.swap_running() is None:
                return str((await self._props()).get("build_info") or "")
        except Exception:
            pass
        return ""

    async def server_metrics(self) -> Optional[dict]:
        """Server-wide live telemetry from the inference engine itself — KV-cache
        fill, queue depth, busy slots, lifetime throughput, preemptions, prefix
        cache and speculative acceptance — normalized across llama.cpp and vLLM
        (see pool/prom.py). llama.cpp needs `--metrics` for /metrics; its /slots
        is read too (busy/total), so something useful shows even without it.
        None for flavors with no such surface."""
        from . import prom
        flavor = self.flavor or "openai"
        if flavor not in ("llamacpp", "vllm"):
            return None
        out: dict = {"flavor": flavor}
        paths = ["/metrics"]
        running = await self.swap_running() if flavor == "llamacpp" else None
        if running:
            # llama-swap proxies each resident llama-server under /upstream/<id>.
            paths.append(f"/upstream/{running[0].get('model')}/metrics")
        out["metrics_ok"] = False
        # Ask for the Prometheus text format the way Prometheus does: some
        # engines (Strata) negotiate on Accept and answer JSON otherwise.
        hdrs = {**self._headers(),
                "Accept": "text/plain;version=0.0.4;q=1,application/openmetrics-text;q=0.5,*/*;q=0.1"}
        for path in paths:
            try:
                r = await self.client.get(f"{self._root()}{path}", headers=hdrs, timeout=4)
                body = r.text or ""
                parsed = prom.parse(body) if r.status_code < 400 else {}
                if parsed:
                    # The metric names say which engine this is, whatever the
                    # configured flavor (Strata is llama.cpp-based but exports
                    # vLLM-style names, plus strata:* extras).
                    dialect = prom.dialect(parsed) or flavor
                    out.update(prom.summarize(dialect, parsed))
                    if dialect != flavor:
                        out["metrics_dialect"] = dialect
                    out["metrics_ok"] = True
                    out.pop("metrics_error", None)
                    break
                ctype = (r.headers.get("content-type") or "").split(";")[0]
                out["metrics_error"] = (f"HTTP {r.status_code}" if r.status_code >= 400
                                        else f"HTTP {r.status_code}, but not Prometheus text "
                                             f"({ctype or 'unknown content'})")
            except Exception as e:
                out["metrics_error"] = str(e)[:120] or type(e).__name__
        if flavor == "llamacpp" and running is None:
            try:
                data = await self._get_json("/slots", timeout=4)
                slots = data if isinstance(data, list) else (data or {}).get("slots") or []
                out.update(prom.summarize_slots(slots))
            except Exception:
                pass
        if not out.get("metrics_ok"):
            # v0.181.196: an expert-offload engine may serve no /metrics and no
            # /slots and still report its tiers on /health. brain-lane answered
            # 404 to both and had never written an engine sample, while /health
            # carried its expert-cache hit rate and fault count.
            try:
                health = await self._get_json("/health", timeout=4)
                found = prom.summarize_health(health or {})
                if found:
                    out.update(found)
                    out["metrics_ok"] = True
                    out["metrics_source"] = "/health"
                    out.pop("metrics_error", None)
            except Exception as e:                                # noqa: BLE001
                out.setdefault("metrics_error", str(e)[:120] or type(e).__name__)
        if running is not None:
            out["swap_running"] = [{"model": r.get("model"), "state": r.get("state")}
                                   for r in running]
        return out

    async def embed(self, model, inputs, options=None, keep_alive=None,
                    truncate=None, dimensions=None) -> dict:
        """OpenAI /v1/embeddings (llama.cpp needs --embeddings; vLLM an
        embedding model / --task embed)."""
        body: dict = {"model": model, "input": inputs}
        if dimensions:
            body["dimensions"] = int(dimensions)
        if truncate and (self.flavor or "") == "vllm":
            body["truncate_prompt_tokens"] = -1     # vLLM: truncate to max_model_len
        r = await self.client.post(f"{self._base()}/embeddings", json=body,
                                   headers=self._headers())
        if r.status_code >= 400:
            raise ProtocolError(f"openai-compat {self.url} /embeddings HTTP {r.status_code}: {r.text[:300]}")
        d = r.json() or {}
        rows = sorted((x for x in d.get("data") or [] if isinstance(x, dict)),
                      key=lambda x: x.get("index", 0))
        return {"embeddings": [x.get("embedding") or [] for x in rows],
                "prompt_eval_count": int((d.get("usage") or {}).get("prompt_tokens") or 0),
                "total_duration": 0, "load_duration": 0}

    def _translate_messages(self, messages) -> list[dict]:
        msgs = []
        for m in pair_tool_call_ids(messages):
            mm: dict = {"role": m["role"], "content": m.get("content") or ""}
            if m.get("tool_calls"):
                mm["tool_calls"] = [
                    {"id": tc.get("id") or _new_id(), "type": "function",
                     "function": {"name": tc["function"]["name"],
                                  "arguments": json.dumps(_parse_arguments(tc["function"].get("arguments")))}}
                    for tc in m["tool_calls"]
                ]
            if m["role"] == "tool":
                mm["tool_call_id"] = m.get("tool_call_id") or _new_id()
            if m["role"] == "assistant" and m.get("thinking") and self._local:
                # llama.cpp / vLLM read prior reasoning back as reasoning_content
                # (strict OpenAI would reject the field, so local flavors only).
                mm["reasoning_content"] = m["thinking"]
            if m.get("images"):
                # OpenAI-style multimodal: content becomes typed parts with
                # data-URI image_url blocks.
                parts = ([{"type": "text", "text": mm["content"]}]
                         if mm["content"] else [])
                parts += [{"type": "image_url",
                           "image_url": {"url": f"data:{_image_media_type(img)};"
                                                f"base64,{img}"}}
                          for img in m["images"]]
                mm["content"] = parts
            msgs.append(mm)
        return msgs

    def _payload(self, model, messages, tools, options, max_tokens, think, fmt) -> dict:
        payload: dict = {"model": model, "messages": self._translate_messages(messages),
                         "max_tokens": max_tokens}
        if tools:
            payload["tools"] = tools
        opts = options or {}
        if tools and opts.get("tool_choice") is not None:
            payload["tool_choice"] = opts["tool_choice"]
        if tools and opts.get("parallel_tool_calls") is not None:
            payload["parallel_tool_calls"] = bool(opts["parallel_tool_calls"])
        for k in self._STD_SAMPLING:
            if k in opts:
                payload[k] = opts[k]
        # Client sent Ollama-style num_predict? Map it onto max_tokens (the
        # OpenAI ceiling), so the same client options work across backends.
        if opts.get("num_predict"):
            payload["max_tokens"] = int(opts["num_predict"])
        flavor = self.flavor or "openai"
        allowed = self._FLAVOR_SAMPLING.get(flavor, ())
        for k in allowed:
            if k in opts:
                payload[k] = opts[k]
        for src, dst in self._SAMPLING_ALIASES.get(flavor, {}).items():
            if src in opts and dst in allowed and dst not in payload:
                payload[dst] = opts[src]
        # Reasoning. Two shapes, because openai-dialect servers disagree:
        #  * A level (low/medium/high) -> OpenAI-standard `reasoning_effort`.
        #  * Explicit OFF -> there is NO reasoning_effort="off". Qwen3/DeepSeek-R1
        #    on llama.cpp / vLLM think BY DEFAULT, so to actually disable thinking
        #    (the ACT-speed path) we send the chat-template kwarg those runners
        #    honor. It's gated to local flavors — a strict OpenAI endpoint would
        #    reject it — and is harmlessly ignored by models whose template
        #    doesn't read `enable_thinking`. This gives Ollama/llama.cpp parity:
        #    `think:false` on Ollama and this here both mean "no reasoning".
        # Operator/client chat_template_kwargs (local flavors) merge underneath.
        from .. import thinking as _thinking
        norm = _thinking.normalize(think)
        local = flavor in self._LOCAL_FLAVORS
        tkw = dict(opts.get("chat_template_kwargs") or {}) \
            if local and isinstance(opts.get("chat_template_kwargs"), dict) else {}
        if norm is False and local:
            tkw["enable_thinking"] = False
        else:
            eff = _thinking.openai_reasoning_effort(
                think, extended=(flavor == "cliproxyapi"))
            if eff:
                payload["reasoning_effort"] = eff
        if tkw:
            payload["chat_template_kwargs"] = tkw
        # Structured output → OpenAI response_format. "json" = json_object; a
        # dict is a JSON schema. The OpenAI shape is json_schema: {name, schema}
        # — llama.cpp and vLLM both read the schema from json_schema.schema, so
        # a BARE schema placed there constrained nothing (silently free-form).
        # Wrap a bare schema; pass an already-wrapped {name, schema} through.
        if fmt == "json":
            payload["response_format"] = {"type": "json_object"}
        elif isinstance(fmt, dict):
            if isinstance(fmt.get("schema"), dict):
                js = fmt
            else:
                js = {"name": "response", "schema": fmt}
            payload["response_format"] = {"type": "json_schema", "json_schema": js}
        return payload

    def _sealed(self, payload: dict, model: str, messages: list) -> dict:
        """The headers of a chat call; what keeps its prompt in the cache is put on last."""
        from . import caching
        h = self._headers()
        caching.seal_openai(payload, h, self.flavor, self.url, caching.name_of(model, messages))
        return h

    async def _post_chat(self, payload: dict, headers: dict) -> httpx.Response:
        """POST /chat/completions, retrying ONCE with a fitted max_tokens when the
        server rejects the output budget as overflowing its context (vLLM)."""
        r = await self.client.post(f"{self._base()}/chat/completions",
                                   json=payload, headers=headers)
        if r.status_code == 400:
            fitted = _fit_max_tokens(r.text, payload.get("max_tokens") or 0)
            if fitted:
                log.info("openai-compat %s: max_tokens %s overflows context — "
                         "retrying with %s", self.url, payload.get("max_tokens"), fitted)
                payload["max_tokens"] = fitted
                r = await self.client.post(f"{self._base()}/chat/completions",
                                           json=payload, headers=headers)
        return r

    async def chat(self, model, messages, tools=None, options=None,
                   keep_alive=None, max_tokens=4096, think=None, fmt=None) -> ChatResult:
        payload = self._payload(model, messages, tools, options, max_tokens, think, fmt)
        r = await self._post_chat(payload, self._sealed(payload, model, messages))
        if r.status_code >= 400:
            raise ProtocolError(f"openai-compat {self.url} HTTP {r.status_code}: {r.text[:300]}")
        data = r.json()
        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message", {}) or {}
        tool_calls = [_tool_call(tc.get("id"), tc["function"]["name"],
                                 tc["function"].get("arguments"))
                      for tc in (msg.get("tool_calls") or [])]
        cut = (choice.get("finish_reason") or "") in ("length", "max_tokens")
        tool_calls, cut_call = _whole_calls(
            tool_calls, cut, {i for i, tc in enumerate(msg.get("tool_calls") or [])
                              if not tc["function"].get("arguments")})
        usage = data.get("usage") or {}
        tm = _llamacpp_timings(data.get("timings"))
        _c, _t = ThinkSplitter.split(msg.get("content") or "",
                                     msg.get("reasoning_content") or msg.get("reasoning") or "")
        finish = choice.get("finish_reason") or ""
        if not tool_calls and not cut_call and tools and toolcall_text.has_marker(_c):
            # the model wrote its calls as text and the server left them there
            # (toolcall_text.py): read them, or the text goes out as the answer
            found, rest = toolcall_text.extract(_c, tools, cut)
            cut_call = toolcall_text.cut_name(_c, tools) if cut else ""
            if found:
                tool_calls = [_tool_call(None, c["name"], c["arguments"]) for c in found]
                _c, finish = rest, finish if cut else "tool_calls"
                log.info("openai-compat %s: %s wrote %d tool call(s) as text (%s); recovered",
                         self.url, model, len(found), ", ".join(c["name"] for c in found))
            else:
                # v0.181.195: this branch said nothing, so a call that could not be
                # read left no trace and the markup went to the client as the answer.
                # Every Kilo persona is strict + direct and comes through here rather
                # than the brain's tool loop, so this is the path a sprint takes.
                log.warning("openai-compat %s: %s wrote tool-call text that could not "
                            "be read (%s) - it goes out as the answer. The text: %r",
                            self.url, model,
                            toolcall_text.why_unread(_c, tools), _c[:600])
        return ChatResult(
            content=_c,
            # Reasoning models on llama.cpp/vLLM separate their chain-of-thought
            # into reasoning_content (or reasoning); carry it as .thinking so it
            # reaches the client's think pane instead of being lost. An inline
            # <think> block (--reasoning-format none) is split out as well.
            thinking=_t,
            tool_calls=tool_calls,
            prompt_tokens=(usage.get("prompt_tokens")
                           or (tm["prompt_n"] + tm["cache_n"]) or 0),
            completion_tokens=usage.get("completion_tokens") or tm["predicted_n"] or 0,
            # llama.cpp reports per-request timings; map them onto the same ns
            # fields Ollama uses so decode/prefill tok/s are computed identically.
            eval_duration_ns=tm["eval_duration_ns"],
            prompt_eval_duration_ns=tm["prompt_eval_duration_ns"],
            finish_reason=finish,
            cut_call=cut_call,
            draft_n=tm["draft_n"],
            draft_n_accepted=tm["draft_n_accepted"],
            cached_tokens=_cached_tokens(usage) or tm["cache_n"],
            prefill_tokens=tm["prompt_n"],
            reasoning_tokens=_reasoning_tokens(usage),
            timing_source="server" if tm["eval_duration_ns"] else "",
            raw=data,
        )

    async def chat_stream(self, model, messages, tools=None, options=None,
                          keep_alive=None, think=None, max_tokens=None,
                          fmt=None) -> AsyncIterator[dict]:
        """Real SSE streaming for openai-dialect backends: forwards content and
        reasoning deltas live (each chunk resets the read timeout), accumulates
        index-keyed tool-call fragments, and emits tool_calls + usage on the
        final done frame — so a mixed fleet streams to Cline exactly like Ollama.

        Servers that report no per-request timings (vLLM, OpenRouter) get them
        ESTIMATED from the stream itself: prefill ≈ time to the first delta,
        decode ≈ first delta → last. Flagged timing_source="estimated" (the
        prefill part includes network + queue) so the dashboard can say so."""
        payload = self._payload(model, messages, tools, options,
                                max_tokens or 4096, think, fmt)
        payload["stream"] = True
        payload["stream_options"] = {"include_usage": True}
        if (self.flavor or "") == "llamacpp":
            # Ask llama.cpp to stream prompt-processing progress (ignored by
            # builds that don't support it).
            payload.setdefault("return_progress", True)
        sealed = self._sealed(payload, model, messages)
        # perf_counter_ns, not monotonic_ns: on Windows before Python 3.13 the
        # monotonic clock ticks every ~15.6ms, which zeroes headers_ms and the
        # estimated decode timings for fast responses.
        t_start = time.perf_counter_ns()
        t_first = t_last = 0
        headers_ms = start_ms = 0.0
        tcp: dict = {}
        for attempt in (0, 1):
            async with self.client.stream("POST", f"{self._base()}/chat/completions",
                                          json=payload, headers=sealed) as r:
                headers_ms = (time.perf_counter_ns() - t_start) / 1e6
                if r.status_code >= 400:
                    body = (await r.aread()).decode("utf-8", "replace")
                    fitted = (_fit_max_tokens(body, payload.get("max_tokens") or 0)
                              if r.status_code == 400 and attempt == 0 else None)
                    if fitted:
                        log.info("openai-compat %s: max_tokens %s overflows context "
                                 "— retrying stream with %s", self.url,
                                 payload.get("max_tokens"), fitted)
                        payload["max_tokens"] = fitted
                        continue
                    raise ProtocolError(f"openai-compat {self.url} HTTP {r.status_code}: {body[:300]!r}")
                frags: dict = {}          # tool-call index -> {id,name,arguments(str)}
                splitter = ThinkSplitter()
                # a call the model writes as TEXT is held back, not shown (toolcall_text.py)
                gate = toolcall_text.Gate(active=bool(tools))
                pt = ct = 0
                cached = reasoning_tok = 0
                finish = ""
                ended = False
                tm = _llamacpp_timings(None)
                async for line in r.aiter_lines():
                    line = line.strip()
                    if line.startswith("error:"):
                        # llama.cpp's SSE error line after the 200 (v0.181.294)
                        raise ProtocolError(f"openai-compat {self.url} stream error: "
                                            f"{line[6:].strip()[:300]}")
                    if not line or not line.startswith("data:"):
                        continue
                    body = line[5:].strip()
                    if body == "[DONE]":
                        ended = True
                        break
                    try:
                        obj = json.loads(body)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    if obj.get("error"):
                        # an error frame mid-stream (OpenRouter, vLLM, LiteLLM): the
                        # generation failed; it used to end as an empty "done" reply
                        # that also reset the backend's failure count (v0.181.294)
                        err = obj.get("error")
                        msg = err.get("message") if isinstance(err, dict) else err
                        raise ProtocolError(f"openai-compat {self.url} stream error: "
                                            f"{str(msg)[:300]}")
                    # llama.cpp attaches its `timings` to the stream tail — keep
                    # the last one seen so decode/prefill tok/s work streaming too.
                    if obj.get("timings"):
                        tm = _llamacpp_timings(obj.get("timings"))
                    usage = obj.get("usage") or {}
                    if usage:
                        pt = usage.get("prompt_tokens") or pt
                        ct = usage.get("completion_tokens") or ct
                        cached = _cached_tokens(usage) or cached
                        reasoning_tok = _reasoning_tokens(usage) or reasoning_tok
                    # llama.cpp prompt-processing progress (return_progress):
                    # how far through reading the prompt it is — shown in the
                    # client's status line and the Live view, and proof of
                    # life for the stall watchdog during a long prefill.
                    pp = obj.get("prompt_progress")
                    if isinstance(pp, dict) and pp.get("total"):
                        if not start_ms:
                            # time_ms = how long llama.cpp has been processing
                            # the prompt; subtracting it from our clock gives
                            # when it STARTED, measured from our send.
                            arrived = (time.perf_counter_ns() - t_start) / 1e6
                            try:
                                start_ms = max(0.1, arrived - float(pp.get("time_ms") or 0))
                            except (TypeError, ValueError):
                                start_ms = arrived
                        yield {"content": "", "done": False, "progress": {"prefill": {
                            "processed": int(pp.get("processed") or 0),
                            "total": int(pp.get("total") or 0),
                            "cache": int(pp.get("cache") or 0),
                            "time_ms": pp.get("time_ms")}}}
                    choices = obj.get("choices") or []
                    if not choices:
                        continue
                    if choices[0].get("finish_reason"):
                        finish = choices[0]["finish_reason"]
                        if finish == "error":
                            raise ProtocolError(f"openai-compat {self.url} stream ended "
                                                "with finish_reason error")
                    delta = choices[0].get("delta") or {}
                    for tc in (delta.get("tool_calls") or []):
                        idx = tc.get("index", 0)
                        frag = frags.setdefault(idx, {"id": None, "name": "", "arguments": ""})
                        if tc.get("id"):
                            frag["id"] = tc["id"]
                        fn = tc.get("function") or {}
                        if fn.get("name"):
                            frag["name"] = fn["name"]
                        if fn.get("arguments"):
                            frag["arguments"] += fn["arguments"]
                    content = delta.get("content") or ""
                    reasoning = delta.get("reasoning_content") or delta.get("reasoning") or ""
                    if content:
                        content, inline = splitter.feed(content)
                        reasoning = reasoning + inline
                    produced = bool(content or reasoning or delta.get("tool_calls"))
                    if content:
                        content = gate.feed(content)
                    if produced:
                        now = time.perf_counter_ns()
                        t_first = t_first or now
                        t_last = now
                    if content or reasoning:
                        yield {"content": content, "done": False, "thinking": reasoning}
                    elif produced and gate.holding and not delta.get("tool_calls"):
                        # generating a call as text: progress, nothing rendered
                        yield {"content": "", "done": False,
                               "progress": {"tool_chars": gate.held_chars, "tool": ""}}
                    elif delta.get("tool_calls"):
                        # Tool-call arguments stream token by token but are only
                        # delivered whole at done. Report the progress (nothing
                        # rendered) so the router knows the model IS generating —
                        # a long write_to_file isn't a stall.
                        yield {"content": "", "done": False, "progress": {
                            "tool_chars": sum(len(f["arguments"]) for f in frags.values()),
                            "tool": next((f["name"] for f in frags.values() if f["name"]), "")}}
                tcp = tcpinfo.request_delta(tcpinfo.socket_of(r))
                break
        fc, ft = splitter.flush()
        if fc:
            fc = gate.feed(fc)
        if fc or ft:
            yield {"content": fc, "done": False, "thinking": ft}
        # v0.181.372: at the token limit, or when the stream broke off, a call can be half
        # written. Half a call is never handed on as a call
        cut = finish in ("length", "max_tokens") or (not finish and not ended)
        named = [f for f in frags.values() if f["name"]]
        tool_calls, cut_call = _whole_calls(
            [_tool_call(f["id"], f["name"], f["arguments"]) for f in named], cut,
            {i for i, f in enumerate(named) if not f["arguments"].strip()})
        tool_calls = tool_calls or None
        found, owed = gate.finish(tools, cut)
        cut_call = cut_call or (gate.cut_name if cut and not tool_calls else "")
        if cut_call and not finish:
            finish = "length"
        if found and not tool_calls:
            tool_calls = [_tool_call(None, c["name"], c["arguments"]) for c in found]
            finish = finish if cut and finish else "tool_calls"
            log.info("openai-compat %s: %s wrote %d tool call(s) as text (%s); recovered",
                     self.url, model, len(found), ", ".join(c["name"] for c in found))
        if owed:                      # held text that was not a call after all
            yield {"content": owed, "done": False, "thinking": ""}
        pt = pt or (tm["prompt_n"] + tm["cache_n"])
        ct = ct or tm["predicted_n"]
        cached = cached or tm["cache_n"]
        eval_ns, prompt_ns = tm["eval_duration_ns"], tm["prompt_eval_duration_ns"]
        prefill_n = tm["prompt_n"]
        source = "server" if eval_ns else ""
        if not eval_ns and t_first and ct > 1 and t_last > t_first:
            # First delta → last delta spans ct-1 inter-token gaps; scale so
            # ct / eval_ns equals the true (ct-1)/span decode rate.
            eval_ns = int((t_last - t_first) * ct / (ct - 1))
            prompt_ns = t_first - t_start
            prefill_n = max(0, pt - cached)
            source = "estimated"
        yield {"content": "", "done": True, "tool_calls": tool_calls,
               "prompt_tokens": pt,
               "completion_tokens": ct,
               "eval_duration_ns": eval_ns,
               "prompt_eval_duration_ns": prompt_ns,
               "draft_n": tm["draft_n"],
               "draft_n_accepted": tm["draft_n_accepted"],
               "cached_tokens": cached,
               "prefill_tokens": prefill_n,
               "reasoning_tokens": reasoning_tok,
               "timing_source": source,
               "headers_ms": round(headers_ms, 1),
               "start_ms": round(start_ms, 1),
               "tcp_retrans": tcp.get("retrans"),
               "tcp_rwnd_ms": tcp.get("rwnd_ms"),
               "cut_call": cut_call,
               "finish_reason": finish}


# --------------------------------------------------------------------------- #
# Anthropic-compatible (Meridian)                                             #
# --------------------------------------------------------------------------- #

def _anthropic_tool_choice(choice: Any, parallel: Any) -> Optional[dict]:
    """OpenAI tool_choice / parallel_tool_calls -> Anthropic tool_choice."""
    out: Optional[dict] = None
    if choice in ("auto", None) and parallel is None:
        return None
    if choice in (None, "auto"):
        out = {"type": "auto"}
    elif choice == "required":
        out = {"type": "any"}
    elif choice == "none":
        out = {"type": "none"}
    elif isinstance(choice, dict):
        name = (choice.get("function") or {}).get("name") or choice.get("name")
        out = {"type": "tool", "name": name} if name else {"type": "auto"}
    else:
        out = {"type": "auto"}
    if parallel is False and out["type"] != "none":
        out["disable_parallel_tool_use"] = True
    return out


def _anthropic_error_text(obj: Any) -> str:
    """Message from an Anthropic error envelope {"type":"error","error":{…}}."""
    err = (obj or {}).get("error") if isinstance(obj, dict) else None
    if isinstance(err, dict):
        return f"{err.get('type') or 'error'}: {err.get('message') or ''}".strip()
    return str(err or obj)[:300]


def _anthropic_usage(u: Any) -> tuple[int, int, int]:
    """(true prompt tokens, cache-read tokens, output tokens) from an Anthropic
    usage object. input_tokens is ONLY the fresh, uncached portion — with prompt
    caching on (Meridian always) the real context sits in cache_read +
    cache_creation, so all three are summed for the true context size."""
    u = u if isinstance(u, dict) else {}
    cr = int(u.get("cache_read_input_tokens") or 0)
    cc = int(u.get("cache_creation_input_tokens") or 0)
    return int(u.get("input_tokens") or 0) + cr + cc, cr, int(u.get("output_tokens") or 0)


def _cache_write(u: Any) -> int:
    """Tokens an Anthropic call wrote to the prompt cache."""
    return int((u if isinstance(u, dict) else {}).get("cache_creation_input_tokens") or 0)


def _last_inner_call(u: Any) -> int:
    """The prompt of the last call a server made inside this one, when it lists them (0 = not)."""
    inner = [i for i in ((u if isinstance(u, dict) else {}).get("iterations") or [])
             if isinstance(i, dict) and i.get("type") in (None, "message")]
    return _anthropic_usage(inner[-1])[0] if len(inner) > 1 else 0


def _merge_turns(msgs: list[dict]) -> list[dict]:
    """Anthropic wants alternating turns, and every tool_result for one
    assistant turn in the SINGLE user message that follows it. Merge
    consecutive same-role messages into one block list (tool results of a
    parallel call + a following user note become one user turn)."""
    def blocks(c):
        if isinstance(c, list):
            return list(c)
        return [{"type": "text", "text": c}] if str(c or "").strip() else []
    out: list[dict] = []
    for m in msgs:
        if out and out[-1]["role"] == m["role"]:
            out[-1] = {"role": m["role"], "content": blocks(out[-1]["content"]) + blocks(m["content"])}
        else:
            out.append(dict(m))
    return out


_JSON_FENCE = re.compile(r"^```(?:json|JSON)?[ \t]*\n(.*)\n[ \t]*```$", re.S)


def unfence_json(text: str) -> str:
    """A reply that is one fenced JSON block -> the bare JSON. Claude has no
    JSON mode (the format is only asked for in the system prompt) and sometimes
    fences it anyway; a client that asked for JSON parses the content as-is.
    Anything else (prose, several blocks, invalid JSON) is returned unchanged."""
    m = _JSON_FENCE.match((text or "").strip())
    if not m:
        return text
    inner = m.group(1).strip()
    try:
        json.loads(inner)
    except ValueError:
        return text
    return inner


class AnthropicProtocol(BaseProtocol):
    """Anthropic Messages API — Claude via Meridian (or any Messages endpoint).

    Meridian specifics honoured here (github.com/rynfar/meridian):
      * x-meridian-profile pins an account; x-meridian-agent picks its adapter.
      * x-meridian-source + x-request-id attribute every call to Foundry in
        Meridian's own request log / dashboard.
      * Session identity: a client's own session header is forwarded, and every call has a
        name in the header Meridian reads (caching.py), so Meridian resumes the same Claude
        session — warm prompt cache and the model's own previous turns.
      * Effort goes out as output_config.effort (Meridian maps it onto the
        SDK's --effort) to every model that takes it, next to the `thinking` block the
        model takes (thinking.claude_thinking_for: adaptive, or a budget up to 4.5).
      * Refusals / exhausted accounts arrive as an `event: error` frame INSIDE
        an HTTP-200 stream — raised as ProtocolError so failover, exhaustion
        detection and the client all see it instead of an empty reply.
    """

    def _headers(self, messages: Optional[list] = None, model: str = "") -> dict:
        from .. import request_context
        h = {"Content-Type": "application/json", "anthropic-version": "2023-06-01"}
        if self.api_key:
            h["x-api-key"] = self.api_key
            # Some Meridian builds expect a bearer token instead; sending both
            # is harmless and saves a config knob.
            h["Authorization"] = f"Bearer {self.api_key}"
        # Pin this backend's calls to a named Meridian profile/account when set.
        if self.meridian_profile:
            h["x-meridian-profile"] = self.meridian_profile
        if self.meridian_agent:
            h["x-meridian-agent"] = self.meridian_agent
        h["x-meridian-source"] = "foundry-router"
        rid = request_context.request_id()
        if rid:
            h["x-request-id"] = rid
        fwd = request_context.client_headers()
        h.update(fwd)
        if messages is not None:
            from . import caching
            named = caching.meridian_headers(caching.name_of(model, messages), self.meridian_agent)
            if caching.one_time():
                h.pop("x-opencode-session", None)
            for k, v in named.items():
                if k == "x-session-affinity" and h.get("x-opencode-session"):
                    continue             # OpenCode's own header names it already
                h[k] = v
        return h

    async def list_models(self) -> list[str]:
        # §4.3: attempt discovery first for every backend. It is NOT confirmed
        # whether a given Meridian build implements /v1/models — the caller
        # falls back to the backend's configured `models:` list if this raises.
        r = await self.client.get(f"{self.url}/v1/models", headers=self._headers(), timeout=15)
        r.raise_for_status()
        data = r.json()
        items = data.get("data") or data.get("models") or []
        out = []
        for m in items:
            if isinstance(m, str):
                out.append(m)
            elif isinstance(m, dict) and m.get("id"):
                out.append(m["id"])
        if not out:
            raise ProtocolError("model list endpoint returned no usable entries")
        return out

    async def server_metrics(self) -> Optional[dict]:
        """Meridian's own view: /health (auth, plan, version, mode) and its
        /metrics (request counts by status, queue / TTFB / upstream / total
        latency means). Plain Anthropic endpoints have neither -> None."""
        from . import prom
        out: dict = {"flavor": "meridian", "metrics_ok": False}
        try:
            r = await self.client.get(f"{self.url}/health", headers=self._headers(), timeout=5)
            h = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        except Exception:
            h = {}
        if isinstance(h, dict) and h.get("status"):
            auth = h.get("auth") or {}
            out.update({"status": h.get("status"), "version": h.get("version") or "",
                        "mode": h.get("mode") or "",
                        "subscription": auth.get("subscriptionType") or "",
                        "logged_in": auth.get("loggedIn"),
                        "health_error": h.get("error") or ""})
        try:
            r = await self.client.get(f"{self.url}/metrics", headers=self._headers(), timeout=5)
            if r.status_code < 400 and "meridian_" in (r.text or ""):
                out.update(prom.summarize("meridian", prom.parse(r.text)))
                out["metrics_ok"] = True
            else:
                out["metrics_error"] = f"HTTP {r.status_code}"
        except Exception as e:
            out["metrics_error"] = str(e)[:120] or type(e).__name__
        if not out.get("status") and not out["metrics_ok"]:
            return None
        return out

    def _payload(self, model, messages, tools, options, max_tokens, think, fmt) -> dict:
        system_parts: list[str] = []
        out_msgs: list[dict] = []
        for m in pair_tool_call_ids(messages):
            role, content = m["role"], m.get("content") or ""
            if role == "system":
                system_parts.append(content)
            elif role == "assistant" and m.get("tool_calls"):
                blocks: list[dict] = []
                if content:
                    blocks.append({"type": "text", "text": content})
                for tc in m["tool_calls"]:
                    blocks.append({"type": "tool_use",
                                   "id": tc.get("id") or _new_id(),
                                   "name": tc["function"]["name"],
                                   "input": _parse_arguments(tc["function"].get("arguments"))})
                out_msgs.append({"role": "assistant", "content": blocks})
            elif role == "tool":
                out_msgs.append({"role": "user", "content": [
                    {"type": "tool_result",
                     "tool_use_id": m.get("tool_call_id") or _new_id(),
                     "content": content}]})
            elif m.get("images"):
                # Anthropic multimodal: base64 image blocks + optional text.
                # This is what lets Claude-via-Meridian see attached photos.
                blocks = [{"type": "image",
                           "source": {"type": "base64",
                                      "media_type": _image_media_type(img),
                                      "data": img}}
                          for img in m["images"]]
                if content:
                    blocks.append({"type": "text", "text": content})
                out_msgs.append({"role": role, "content": blocks})
            else:
                if not content.strip():
                    continue            # Claude rejects empty text content
                out_msgs.append({"role": role, "content": content})
        out_msgs = _merge_turns(out_msgs)

        # Structured output: the Anthropic Messages API has no response_format,
        # so honor `fmt` as a system instruction (best-effort parity with the
        # Ollama/OpenAI JSON modes). A schema is included so Claude sees the shape.
        if fmt:
            if fmt == "json":
                nudge = ("Respond with a single valid JSON value and nothing "
                         "else — no prose, no markdown fences.")
            else:
                schema = fmt if isinstance(fmt, str) else json.dumps(fmt)
                nudge = ("Respond with a single valid JSON value and nothing else "
                         "(no prose, no markdown fences) that conforms to this "
                         f"JSON schema:\n{schema}")
            system_parts.append(nudge)

        # A client-set output cap (OpenAI max_tokens / Ollama num_predict, carried
        # as options.num_predict) wins over the router default — same as the
        # openai-compatible adapter; it was silently ignored for Claude.
        try:
            client_cap = int((options or {}).get("num_predict") or 0)
        except (TypeError, ValueError):
            client_cap = 0
        if client_cap > 0:
            max_tokens = client_cap
        payload: dict = {"model": model, "messages": out_msgs, "max_tokens": max_tokens}
        if system_parts:
            payload["system"] = "\n\n".join(system_parts)
        if tools:
            payload["tools"] = [
                {"name": t["function"]["name"],
                 "description": t["function"].get("description", ""),
                 "input_schema": t["function"].get("parameters") or {"type": "object", "properties": {}}}
                for t in tools
            ]
        opts = options or {}
        if tools:
            choice = _anthropic_tool_choice(opts.get("tool_choice"), opts.get("parallel_tool_calls"))
            if choice:
                payload["tool_choice"] = choice
        if opts.get("stop"):
            stops = opts["stop"] if isinstance(opts["stop"], list) else [opts["stop"]]
            payload["stop_sequences"] = [str(x) for x in stops][:4]
        # Thinking (Claude via Meridian). v0.181.389: the block is the one the MODEL takes:
        # adaptive for every current model, a budget only for the models up to 4.5 (a budget
        # sent to a current model is refused by it with a 400).
        # Extended thinking: a level -> budget_tokens block.
        # Anthropic forbids a custom temperature/top_k while thinking is enabled
        # and requires max_tokens > budget_tokens, so this both raises max_tokens
        # and skips the sampling overrides below. The same level also goes out
        # as output_config.effort — the control current Claude models (and
        # Meridian's SDK --effort) actually use.
        from .. import thinking as _thinking
        think_block = _thinking.claude_thinking_for(model, think, max_tokens)
        effort = _thinking.claude_effort(think) if _thinking.claude_takes_effort(model) else None
        if effort:
            payload["output_config"] = {"effort": effort}
        if think_block is not None:
            block, payload["max_tokens"] = think_block
            payload["thinking"] = block
            # Claude rejects a FORCED tool choice (any / a named tool) while
            # extended thinking is on — degrade it to auto rather than 400.
            tc = payload.get("tool_choice")
            if tc and tc.get("type") in ("any", "tool"):
                payload["tool_choice"] = {k: v for k, v in tc.items()
                                          if k == "disable_parallel_tool_use"} | {"type": "auto"}
        else:
            for k in ("temperature", "top_p", "top_k"):
                if k in opts:
                    payload[k] = opts[k]
            if "temperature" in payload and "top_p" in payload:
                payload.pop("top_p")     # current Claude models accept only one
        return payload

    async def chat(self, model, messages, tools=None, options=None,
                   keep_alive=None, max_tokens=4096, think=None, fmt=None) -> ChatResult:
        payload = self._payload(model, messages, tools, options, max_tokens, think, fmt)
        r = await self.client.post(f"{self.url}/v1/messages", json=payload,
                                   headers=self._headers(messages, model))
        if r.status_code >= 400:
            raise ProtocolError(f"anthropic-compat {self.url} HTTP {r.status_code}: {r.text[:300]}")
        data = r.json()
        if isinstance(data, dict) and data.get("type") == "error":
            raise ProtocolError(f"anthropic-compat {self.url} error: {_anthropic_error_text(data)}")
        content_text = ""
        thinking_text = ""
        tool_calls = []
        for block in data.get("content") or []:
            if block.get("type") == "text":
                content_text += block.get("text") or ""
            elif block.get("type") == "thinking":
                # Extended-thinking summary block: surface it as reasoning
                # (kept OUT of content) so clients render it in their think pane.
                thinking_text += block.get("thinking") or ""
            elif block.get("type") == "redacted_thinking":
                thinking_text += "[reasoning redacted by the provider]\n"
            elif block.get("type") == "tool_use":
                tool_calls.append({"id": block.get("id") or _new_id(),
                                   "name": block.get("name"),
                                   "arguments": block.get("input") or {}})
        # at the token limit a tool call that comes last was cut off: the API gives it with
        # the input it had so far
        blocks = [b for b in data.get("content") or [] if isinstance(b, dict)]
        cut_call = ""
        if (data.get("stop_reason") == "max_tokens" and tool_calls
                and blocks[-1].get("type") == "tool_use"):
            cut_call = str(tool_calls.pop()["name"] or "a tool")
        pt, cache_read, ct = _anthropic_usage(data.get("usage"))
        if fmt and not tool_calls:
            content_text = unfence_json(content_text)
        return ChatResult(
            content=content_text,
            thinking=thinking_text,
            tool_calls=tool_calls,
            prompt_tokens=pt,
            completion_tokens=ct,
            cached_tokens=cache_read,
            cache_write_tokens=_cache_write(data.get("usage")),
            context_tokens=_last_inner_call(data.get("usage")),
            cut_call=cut_call,
            # Normalize Anthropic's "max_tokens" onto "length" so a truncated
            # reply reads the same across every backend.
            finish_reason=("length" if data.get("stop_reason") == "max_tokens"
                           else data.get("stop_reason") or ""),
            raw=data,
        )

    async def chat_stream(self, model, messages, tools=None, options=None,
                          keep_alive=None, think=None, max_tokens=None,
                          fmt=None) -> AsyncIterator[dict]:
        """Real SSE streaming for Claude via Meridian: forwards text and
        extended-thinking deltas live, accumulates tool_use input JSON by block
        index, and emits tool_calls + usage on the done frame — so a Claude
        backend streams to a client with the same fidelity as a local one.
        Decode/prefill timing is estimated from the stream (Anthropic reports
        none), flagged timing_source="estimated"."""
        payload = self._payload(model, messages, tools, options,
                                max_tokens or 4096, think, fmt)
        payload["stream"] = True
        blocks: dict = {}         # content-block index -> {type,name,id,json(str)}
        pt = ct = cached = written = inner = 0
        finish = ""
        t_start = time.perf_counter_ns()   # not monotonic_ns: see OpenAI chat_stream
        t_first = t_last = 0
        async with self.client.stream("POST", f"{self.url}/v1/messages", json=payload,
                                      headers=self._headers(messages, model)) as r:
            if r.status_code >= 400:
                body = await r.aread()
                raise ProtocolError(f"anthropic-compat {self.url} HTTP {r.status_code}: {body[:300]!r}")
            async for line in r.aiter_lines():
                line = line.strip()
                if not line.startswith("data:"):
                    continue
                try:
                    ev = json.loads(line[5:].strip())
                except json.JSONDecodeError:
                    continue
                etype = ev.get("type")
                if etype == "error":
                    # Meridian: refusal / exhausted account / upstream failure,
                    # sent after the 200 was committed. Surface it — silently
                    # ending the stream looked like an empty "successful" reply.
                    raise ProtocolError(
                        f"anthropic-compat {self.url} stream error: {_anthropic_error_text(ev)}")
                if etype == "message_start":
                    u = (ev.get("message") or {}).get("usage")
                    p, cr, _ = _anthropic_usage(u)
                    pt = p or pt
                    cached = cr or cached
                    written = _cache_write(u) or written
                    inner = _last_inner_call(u) or inner
                elif etype == "content_block_start":
                    cb = ev.get("content_block") or {}
                    blocks[ev.get("index")] = {"type": cb.get("type"),
                                               "name": cb.get("name"),
                                               "id": cb.get("id"), "json": ""}
                    if cb.get("type") == "redacted_thinking":
                        yield {"content": "", "done": False,
                               "thinking": "[reasoning redacted by the provider]\n"}
                elif etype == "content_block_delta":
                    d = ev.get("delta") or {}
                    dt = d.get("type")
                    now = time.perf_counter_ns()
                    if dt in ("text_delta", "thinking_delta", "input_json_delta"):
                        t_first = t_first or now
                        t_last = now
                    if dt == "text_delta":
                        if d.get("text"):
                            yield {"content": d["text"], "done": False}
                    elif dt == "thinking_delta":
                        if d.get("thinking"):
                            yield {"content": "", "done": False, "thinking": d["thinking"]}
                    elif dt == "input_json_delta":
                        blk = blocks.get(ev.get("index"))
                        if blk is not None:
                            blk["json"] += d.get("partial_json") or ""
                            # Tool input is delivered whole at the end; report
                            # progress so a long tool call isn't seen as a stall.
                            yield {"content": "", "done": False, "progress": {
                                "tool_chars": sum(len(b.get("json") or "")
                                                  for b in blocks.values()),
                                "tool": blk.get("name") or ""}}
                elif etype == "content_block_stop":
                    if ev.get("index") in blocks:
                        blocks[ev["index"]]["closed"] = True
                elif etype == "message_delta":
                    u = ev.get("usage") or {}
                    ct = u.get("output_tokens") or ct
                    # Newer servers repeat the (final) input usage here.
                    p, cr, _ = _anthropic_usage(u)
                    if p:
                        pt, cached = p, cr or cached
                        written = _cache_write(u) or written
                    inner = _last_inner_call(u) or inner
                    sr = (ev.get("delta") or {}).get("stop_reason")
                    if sr:
                        finish = "length" if sr == "max_tokens" else sr
                elif etype == "message_stop":
                    break
        uses = [b for b in blocks.values() if b.get("type") == "tool_use"]
        tool_calls, cut_call = _whole_calls(
            [_tool_call(b.get("id"), b.get("name"), b.get("json") or "{}") for b in uses],
            finish == "length" or not finish,
            {i for i, b in enumerate(uses) if not b.get("json") and not b.get("closed")})
        tool_calls = tool_calls or None
        if cut_call and not finish:
            finish = "length"
        eval_ns = prompt_ns = 0
        source = ""
        if t_first and ct > 1 and t_last > t_first:
            eval_ns = int((t_last - t_first) * ct / (ct - 1))
            prompt_ns = t_first - t_start
            source = "estimated"
        yield {"content": "", "done": True, "tool_calls": tool_calls,
               "prompt_tokens": pt, "completion_tokens": ct,
               "cached_tokens": cached, "cache_write_tokens": written, "context_tokens": inner,
               "prefill_tokens": max(0, pt - cached),
               "eval_duration_ns": eval_ns, "prompt_eval_duration_ns": prompt_ns,
               "timing_source": source, "cut_call": cut_call, "finish_reason": finish}


def conversation_id(model: str, messages: list) -> str:
    """v0.181.403: which conversation a call belongs to, for the cache watch (usage_guard.py)."""
    from .caching import watched
    return watched(model, messages)


def anthropic_address(url: str) -> bool:
    """Is this Anthropic's own API (and not a proxy that speaks its dialect)?"""
    from urllib.parse import urlsplit
    try:
        host = (urlsplit(str(url or "").strip()).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    return host == "anthropic.com" or host.endswith(".anthropic.com")


def _conversation_key(model: str, messages: list) -> str:
    """Stable per-conversation key for Meridian session affinity: the model +
    system prompt + FIRST user message. Unchanged across the turns of one
    conversation, different across conversations (unless two start with the
    byte-identical system prompt and opening message)."""
    import hashlib
    system = next((m.get("content") or "" for m in messages if m.get("role") == "system"), "")
    first = next((m.get("content") or "" for m in messages if m.get("role") == "user"), "")
    if not first:
        return ""
    from ..request_context import scoped
    h = hashlib.sha256(scoped(f"{model}\0{system}\0{first}").encode("utf-8", "replace")).hexdigest()
    return f"foundry-{h[:32]}"


class AnthropicAPIProtocol(AnthropicProtocol):
    """Anthropic's own Messages API with an API key (backend type "anthropic-api",
    2026-11-03): metered per token, so the router does what Meridian's SDK did -
    and what the current API requires:

      * auth is `x-api-key` only (a Bearer header would be read as an OAuth token);
        no Meridian headers, no forwarded client headers. At any OTHER address (a proxy that
        speaks this dialect) every call names its conversation in `x-session-affinity`
        (v0.181.403): a proxy that keeps sessions, such as Meridian, takes a call without one
        for a new conversation and writes the whole history to the cache again;
      * prompt caching: a breakpoint on the last system block (covers tools +
        system) and top-level automatic caching for the growing conversation,
        both with the backend's `cache_ttl` ("1h" survives a Studio gate wait);
      * thinking is the block the model takes, as on the Meridian path (adaptive for
        every current model; a budget for the models up to 4.5, which refuse adaptive);
        depth is `output_config.effort` where the model takes it;
      * no temperature / top_p / top_k (rejected by the current API) and no forced
        tool_choice (rejected on the 5.5 models: degraded to auto).
    """

    cache_ttl = "1h"

    def _headers(self, messages: Optional[list] = None, model: str = "") -> dict:
        h = {"Content-Type": "application/json", "anthropic-version": "2023-06-01"}
        if self.api_key:
            h["x-api-key"] = self.api_key
        if messages is not None and not anthropic_address(self.url):
            import uuid
            from . import caching
            h.update(caching.meridian_headers(caching.name_of(model, messages)
                                              or f"foundry-{uuid.uuid4().hex}", None))
        return h

    def _payload(self, model, messages, tools, options, max_tokens, think, fmt) -> dict:
        p = super()._payload(model, messages, tools, options, max_tokens, think, fmt)
        for k in ("temperature", "top_p", "top_k"):
            p.pop(k, None)
        tc = p.get("tool_choice")
        if tc and tc.get("type") in ("any", "tool"):
            p["tool_choice"] = {k: v for k, v in tc.items()
                                if k == "disable_parallel_tool_use"} | {"type": "auto"}
        from . import caching
        ttl = self.cache_ttl if self.cache_ttl in ("5m", "1h") else "1h"
        if caching.one_time():
            ttl = "5m"
        mark = {"type": "ephemeral", "ttl": ttl}
        if isinstance(p.get("system"), str) and p["system"].strip():
            p["system"] = [{"type": "text", "text": p["system"], "cache_control": dict(mark)}]
        p["cache_control"] = dict(mark)
        return p

    async def list_models(self) -> list[str]:
        r = await self.client.get(f"{self.url}/v1/models", params={"limit": 1000},
                                  headers=self._headers(), timeout=15)
        r.raise_for_status()
        out = [m["id"] for m in (r.json().get("data") or []) if isinstance(m, dict) and m.get("id")]
        if not out:
            raise ProtocolError("model list endpoint returned no usable entries")
        return out

    async def server_metrics(self) -> Optional[dict]:
        return None                      # api.anthropic.com has no /health or /metrics


PROTOCOLS = {
    "ollama": OllamaProtocol,
    "openai-compatible": OpenAIProtocol,
    "anthropic-compatible": AnthropicProtocol,
    "anthropic-api": AnthropicAPIProtocol,
}


def make_protocol(backend_type: str, url: str, api_key: Optional[str],
                  client: httpx.AsyncClient,
                  flavor: Optional[str] = None,
                  meridian_profile: Optional[str] = None,
                  meridian_agent: Optional[str] = None) -> BaseProtocol:
    try:
        cls = PROTOCOLS[backend_type]
    except KeyError:
        raise ValueError(f"unknown backend type {backend_type!r}") from None
    return cls(url, api_key, client, flavor=flavor, meridian_profile=meridian_profile,
               meridian_agent=meridian_agent)
