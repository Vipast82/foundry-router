"""Ollama wire-format builders (design doc §4.1: the facade is pure
translation — no routing logic lives here or in ollama_api.py).
"""

from __future__ import annotations

import hashlib
import re
import json
from datetime import datetime, timezone
from typing import Iterator, Optional


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _line(obj: dict) -> bytes:
    return (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")


def chat_chunk(model: str, content: str = "", done: bool = False,
               tool_calls: Optional[list] = None, stats: Optional[dict] = None,
               thinking: Optional[str] = None) -> bytes:
    """`thinking` is Ollama's NATIVE reasoning field on the message object —
    a real, separate field alongside content (confirmed from a raw qwen3.6
    response). Clients render it as a collapsible thought panel; literal
    <think> tags glued into content render as ugly raw text (found live)."""
    msg: dict = {"role": "assistant", "content": content}
    if thinking:
        msg["thinking"] = thinking
    if tool_calls:
        msg["tool_calls"] = tool_calls
    obj: dict = {"model": model, "created_at": now_iso(), "message": msg, "done": done}
    if done:
        obj.update(_stats(stats))
    return _line(obj)


_OVERFLOW_RE = re.compile(
    r"exceed\w*[^.\n]{0,40}context|context[^.\n]{0,30}\b(?:size|length|window|limit)\b"
    r"|maximum context|too many tokens|prompt is too long|input is too long"
    r"|exceed_context_size|context_length_exceeded", re.I)


def client_error(err) -> tuple[str, bool]:
    """(message for the client, is_context_overflow).

    A context overflow is worded so clients recognise it: Cline matches
    'context window' / 'maximum context' / 'prompt is too long' (and the code
    context_length_exceeded) and then compacts its history and retries on its
    own. llama.cpp says 'exceeds the available context size', which it would
    not match — so the message is prefixed."""
    text = str(err or "error").strip()
    overflow = bool(_OVERFLOW_RE.search(text))
    if overflow and "context window exceeded" not in text.lower():
        text = "context window exceeded: " + text
    return text[:1500], overflow


def error_chunk(message: str) -> bytes:
    """Ollama's native mid-stream error line: {"error": "..."}. Clients treat
    it as a failed request (Cline: an error with retry / automatic
    compaction for context overflows; ollama-js throws) instead of reading an
    error text as the model's answer. No done chunk follows it — a done would
    turn the failure back into a normal finish."""
    return _line({"error": message})


_FENCE_RE = re.compile(r"\s*(`{3,}|~{3,})(.*)")


def fence_end(text: str) -> str:
    """What closes a code block the text leaves open ("" when none is). A reply cut at its
    output limit ends inside one, and what Foundry adds below it then showed as code."""
    mark = ""
    for line in (text or "").split("\n"):
        m = _FENCE_RE.match(line)
        if not m:
            continue
        run, rest = m.groups()
        if mark:
            if run[0] == mark[0] and len(run) >= len(mark) and not rest.strip():
                mark = ""
        elif run[0] == "~" or "`" not in rest:         # ```x``` on one line is no block
            mark = run
    return (("" if text.endswith("\n") else "\n") + mark) if mark else ""


def add_below(text: str, extra: str) -> str:
    """The text with Foundry's own `extra` under it, outside any code block."""
    return (text or "") + fence_end(text) + extra if extra else (text or "")


def generate_chunk(model: str, response: str = "", done: bool = False,
                   stats: Optional[dict] = None,
                   thinking: Optional[str] = None) -> bytes:
    obj: dict = {"model": model, "created_at": now_iso(), "response": response, "done": done}
    if thinking:
        obj["thinking"] = thinking
    if done:
        obj.update(_stats(stats))
    return _line(obj)


def result_stats(res, total_duration_ns: int, model: str = "",
                 backend: str = "") -> dict:
    """The _stats() input for a finished backend call (a ChatResult): real
    token counts, the backend's own load / prefill / decode durations and why
    generation stopped — so an Ollama client computes the same tok/s the
    backend measured and sees a truncated ("length") reply as truncated."""
    # (a client works out from this whether its conversation still fits: the size of the
    # conversation, not a sum over several calls inside the server)
    size = getattr(res, "context_tokens", 0) or res.prompt_tokens
    return {"prompt_tokens": size,
            "completion_tokens": res.completion_tokens,
            "total_duration_ns": total_duration_ns,
            "load_duration_ns": res.load_duration_ns,
            "prompt_eval_duration_ns": res.prompt_eval_duration_ns,
            "eval_duration_ns": res.eval_duration_ns,
            "done_reason": res.finish_reason,
            "cached_tokens": min(getattr(res, "cached_tokens", 0) or 0, size),
            "reasoning_tokens": getattr(res, "reasoning_tokens", 0) or 0,
            "timing_source": getattr(res, "timing_source", "") or "",
            "served_by": model, "backend": backend}


def _done_reason(reason: Optional[str]) -> str:
    """Ollama spells its stop reasons stop / length / load / unload. OpenAI-
    style reasons from other backends map onto them (a tool-call turn is a
    normal "stop" to an Ollama client)."""
    r = (reason or "").lower()
    if r in ("length", "max_tokens"):
        return "length"
    if r in ("load", "unload"):
        return r
    return "stop"


def _stats(stats: Optional[dict]) -> dict:
    """The final-chunk fields Ollama clients read (Open WebUI computes its
    tokens/sec badge as eval_count / eval_duration). Real backend durations are
    passed through when known; when a backend reported no decode time, the wall
    time stands in for eval_duration (the old behaviour — a conservative
    end-to-end rate, and zeros would make clients divide by zero)."""
    s = stats or {}
    total = int(s.get("total_duration_ns") or 0)
    eval_ns = int(s.get("eval_duration_ns") or 0)
    out = {
        "done_reason": _done_reason(s.get("done_reason")),
        "total_duration": total,
        "load_duration": int(s.get("load_duration_ns") or 0),
        "prompt_eval_count": int(s.get("prompt_tokens") or 0),
        "prompt_eval_duration": int(s.get("prompt_eval_duration_ns") or 0),
        "eval_count": int(s.get("completion_tokens") or 0),
        "eval_duration": eval_ns or total,
    }
    # Extra detail no Ollama field carries — which real model / backend
    # answered a persona, KV-cache hits, hidden reasoning tokens, whether the
    # timings were measured by the server or estimated. Ollama clients ignore
    # unknown keys; the OpenAI facade maps these onto usage details.
    extra = {k: s[k] for k in ("served_by", "backend", "cached_tokens",
                               "reasoning_tokens", "timing_source", "agent",
                               "agent_tools", "agent_session", "prompt_evaluated", "prompt_sent",
                               "think") if s.get(k)}
    if s.get("done_reason") and _done_reason(s["done_reason"]) != str(s["done_reason"]).lower():
        extra["finish_reason"] = s["done_reason"]      # e.g. tool_calls, refusal
    if extra:
        out["foundry"] = extra
    return out


def chunk_text(text: str, size: int = 400) -> Iterator[str]:
    """Final answers arrive as complete strings (worker output is collected,
    not token-streamed, in v1) — slice them so clients still render
    progressively."""
    for i in range(0, len(text), size):
        yield text[i:i + size]


def persona_tag_entry(persona: dict) -> dict:
    """A personas row dressed as an installed Ollama model (§4.8): clients may
    expect size/digest/modified_at to exist even though they're meaningless for
    a policy entry, so stub plausible values rather than omitting them."""
    name = persona["virtual_name"]
    digest = hashlib.sha256(name.encode()).hexdigest()
    modified = persona.get("updated_at") or now_iso()
    return {
        "name": name,
        "model": name,
        "modified_at": modified,
        "size": 1_000_000_000,          # placeholder — virtual models occupy no disk
        "digest": digest,
        "details": {
            "parent_model": "",
            "format": "gguf",
            "family": "foundry-router",
            "families": ["foundry-router"],
            "parameter_size": "virtual",
            "quantization_level": "none",
        },
    }


def thinking_block(levels: list, default=None) -> Optional[dict]:
    """Ollama /api/show's `thinking` object ({values, default}) from a level menu
    (thinking.supported_levels: "off", "on", "low" ... "max"): AnythingLLM builds its
    reasoning-level menu from it (v0.181.278). None = no thinking."""
    vals: list = []
    for lv in levels or []:
        v = {"off": False, "on": True}.get(str(lv).lower(), str(lv).lower())
        if v not in vals:
            vals.append(v)
    if not vals:
        return None
    if default is None:
        default = "medium" if "medium" in vals else (True if True in vals else vals[-1])
    return {"values": vals, "default": default}


def show_response(persona: dict, context_length: Optional[int] = None,
                  capabilities: Optional[list] = None,
                  thinking: Optional[dict] = None) -> dict:
    """Minimal /api/show shape — some clients (Open WebUI, AnythingLLM) call it
    per model and read model_info.*.context_length to size their own token
    budget. A persona is virtual, so we surface a value derived from its real
    routable candidates; without it clients fall back to a tiny built-in guess."""
    model_info: dict = {"general.architecture": "foundry-router"}
    if context_length:
        # Both keys: clients look for either general.context_length or the
        # architecture-prefixed <arch>.context_length (real Ollama uses the
        # latter, e.g. qwen2.context_length).
        model_info["general.context_length"] = int(context_length)
        model_info["foundry-router.context_length"] = int(context_length)
    return {
        "modelfile": f"# Foundry Router virtual persona: {persona['virtual_name']}\n"
                     f"# {persona.get('description', '')}\n",
        "parameters": "",
        "template": "{{ .Prompt }}",
        "details": persona_tag_entry(persona)["details"],
        "model_info": model_info,
        # Advertising "tools" matters: coding clients (Kilo/Cline) check it before
        # sending their own tool definitions; "vision"/"thinking"/"insert" are
        # added when a routable worker declares them — AnythingLLM / Open WebUI
        # gate their image / reasoning / fill-in-middle features on these.
        "capabilities": capabilities or ["completion", "chat", "tools"],
        **({"thinking": thinking} if thinking else {}),
    }
