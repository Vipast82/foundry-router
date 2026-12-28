"""Anthropic Messages API on Foundry's dispatcher (v0.181.279).

Kilo ("Anthropic Messages" provider option), OpenCode (anthropic-compatible provider) and
Cline (Anthropic provider with a custom base URL) can all speak this API. Before this the
router had no /v1/messages, so picking that option failed outright.

`POST /v1/messages` takes the Anthropic request shape, turns it into the OpenAI chat shape
the rest of the router already understands (openai_api's translation, then _chat_dispatch,
so personas, routing, tools, telemetry and stats are the same), and answers in the
Anthropic shape, buffered or as the typed SSE events (message_start, content_block_start /
delta / stop, message_delta, message_stop). `POST /v1/messages/count_tokens` gives an
estimate (Foundry has no tokenizer for every backend).

Mapping:
* `system` (string or text blocks) -> a system message;
* content blocks: text; image (base64 or url) -> image parts; document (text or base64) ->
  a file part; tool_use (assistant) -> tool_calls with their ids; tool_result (user) -> a
  tool message (its images follow as a user turn); thinking blocks -> prior reasoning;
* `tools` (name, description, input_schema) -> function tools; Anthropic's own server tools
  (web search, code execution, computer use) have no meaning here and are dropped;
* `tool_choice` auto / any / tool / none; `thinking` {type: enabled, budget_tokens} -> a
  thinking level; `stop_sequences` -> stop; `max_tokens`, `temperature`, `top_p`, `top_k`.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse

router = APIRouter()


def _err(status: int, message: str, typ: str = "invalid_request_error") -> JSONResponse:
    return JSONResponse({"type": "error", "error": {"type": typ, "message": message}},
                        status_code=status)


def _text_of(blocks) -> str:
    if isinstance(blocks, str):
        return blocks
    return "\n".join(str(b.get("text") or "") for b in blocks or []
                     if isinstance(b, dict) and b.get("type") == "text")


def _image_part(src: dict):
    if not isinstance(src, dict):
        return None
    if src.get("type") == "base64" and src.get("data"):
        return {"type": "image_url", "image_url": {
            "url": f"data:{src.get('media_type') or 'image/png'};base64,{src['data']}"}}
    if src.get("type") == "url" and src.get("url"):
        return {"type": "image_url", "image_url": {"url": src["url"]}}
    return None


def _document_part(block: dict):
    src = block.get("source") or {}
    name = block.get("title") or "document"
    if src.get("type") == "text" and src.get("data") is not None:
        import base64
        data = base64.b64encode(str(src["data"]).encode()).decode()
        return {"type": "file", "file": {"filename": f"{name}.txt",
                                         "file_data": f"data:text/plain;base64,{data}"}}
    if src.get("type") == "base64" and src.get("data"):
        mt = src.get("media_type") or "application/pdf"
        return {"type": "file", "file": {"filename": name,
                                         "file_data": f"data:{mt};base64,{src['data']}"}}
    if src.get("type") == "url" and src.get("url"):
        return {"type": "file", "file": {"filename": name, "file_url": src["url"]}}
    return None


def to_chat(body: dict) -> dict:
    """An Anthropic Messages request -> an OpenAI chat-completions body."""
    msgs: list[dict] = []
    system = body.get("system")
    if system:
        msgs.append({"role": "system", "content": _text_of(system)})
    for m in body.get("messages") or []:
        if not isinstance(m, dict):
            continue
        role = m.get("role") or "user"
        content = m.get("content")
        if isinstance(content, str):
            msgs.append({"role": role, "content": content})
            continue
        parts: list = []
        calls: list = []
        thinking: list = []
        after: list = []                 # tool results come first, then the user's own parts
        for b in content or []:
            if not isinstance(b, dict):
                continue
            t = b.get("type")
            if t == "text":
                parts.append({"type": "text", "text": b.get("text") or ""})
            elif t == "image":
                p = _image_part(b.get("source"))
                if p:
                    parts.append(p)
            elif t == "document":
                p = _document_part(b)
                if p:
                    parts.append(p)
            elif t == "tool_use" and role == "assistant":
                calls.append({"id": b.get("id") or "toolu_" + uuid.uuid4().hex[:20],
                              "type": "function",
                              "function": {"name": b.get("name") or "",
                                           "arguments": json.dumps(b.get("input") or {},
                                                                   ensure_ascii=False)}})
            elif t in ("thinking", "redacted_thinking") and role == "assistant":
                if b.get("thinking"):
                    thinking.append(b["thinking"])
            elif t == "tool_result":
                rc = b.get("content")
                text = _text_of(rc) if not isinstance(rc, str) else rc
                if b.get("is_error"):
                    text = "ERROR: " + (text or "the tool failed")
                msgs.append({"role": "tool", "tool_call_id": b.get("tool_use_id"),
                             "content": text or ""})
                imgs = [_image_part(x.get("source")) for x in rc or []
                        if isinstance(rc, list) and isinstance(x, dict) and x.get("type") == "image"]
                imgs = [i for i in imgs if i]
                if imgs:
                    after.append({"role": "user", "content": [
                        {"type": "text", "text": "(attached by the tool result above)"}, *imgs]})
        msgs.extend(after)
        if role == "assistant":
            mm: dict = {"role": "assistant",
                        "content": "\n".join(p["text"] for p in parts if p["type"] == "text")}
            if calls:
                mm["tool_calls"] = calls
            if thinking:
                mm["reasoning_content"] = "\n".join(thinking)
            if mm["content"] or calls or thinking:
                msgs.append(mm)
        elif parts:
            msgs.append({"role": role, "content": parts})
    chat: dict = {"model": body.get("model") or "", "messages": msgs,
                  "stream": bool(body.get("stream", False))}
    tools = [{"type": "function", "function": {
        "name": t.get("name"), "description": t.get("description") or "",
        "parameters": t.get("input_schema") or {"type": "object", "properties": {}}}}
        for t in body.get("tools") or []
        if isinstance(t, dict) and t.get("name") and (t.get("input_schema") is not None
                                                       or t.get("type") in (None, "custom"))]
    if tools:
        chat["tools"] = tools
        tc = body.get("tool_choice") or {}
        kind = tc.get("type") if isinstance(tc, dict) else None
        if kind == "any":
            chat["tool_choice"] = "required"
        elif kind == "tool" and tc.get("name"):
            chat["tool_choice"] = {"type": "function", "function": {"name": tc["name"]}}
        elif kind == "none":
            chat["tool_choice"] = "none"
        if isinstance(tc, dict) and tc.get("disable_parallel_tool_use"):
            chat["parallel_tool_calls"] = False
    for k in ("temperature", "top_p", "top_k"):
        if body.get(k) is not None:
            chat[k] = body[k]
    if body.get("max_tokens"):
        chat["max_tokens"] = body["max_tokens"]
    if body.get("stop_sequences"):
        chat["stop"] = body["stop_sequences"]
    th = body.get("thinking")
    if isinstance(th, dict):
        if th.get("type") == "enabled":
            budget = int(th.get("budget_tokens") or 0)
            chat["reasoning_effort"] = ("low" if budget and budget <= 4096 else
                                        "high" if budget >= 24000 else "medium")
        elif th.get("type") == "disabled":
            chat["reasoning_effort"] = "none"
    return chat


def _stop_reason(done: dict, had_tools: bool) -> str:
    if had_tools:
        return "tool_use"
    if done.get("done_reason") == "length":
        return "max_tokens"
    return "end_turn"


def _usage(done: dict) -> dict:
    extra = done.get("foundry") or {}
    u = {"input_tokens": int(done.get("prompt_eval_count") or 0),
         "output_tokens": int(done.get("eval_count") or 0)}
    if extra.get("cached_tokens"):
        u["cache_read_input_tokens"] = int(extra["cached_tokens"])
    return u


def _tool_use_blocks(tcs) -> list:
    from .openai_api import _openai_tool_calls
    out = []
    for t in _openai_tool_calls(tcs):
        try:
            args = json.loads(t["function"]["arguments"] or "{}")
        except (TypeError, ValueError):
            args = {}
        out.append({"type": "tool_use", "id": t["id"] or "toolu_" + uuid.uuid4().hex[:20],
                    "name": t["function"]["name"], "input": args if isinstance(args, dict) else {}})
    return out


@router.post("/v1/messages")
async def messages(request: Request):
    from .. import request_context
    from .ollama_api import _svc
    svc = _svc(request)
    request_context.capture(request.headers)
    try:
        body = await request.json()
    except ValueError:
        return _err(400, "the body must be JSON")
    if not isinstance(body, dict) or not body.get("messages"):
        return _err(400, "messages: field required")
    if body.get("metadata") and isinstance(body["metadata"], dict):
        request_context.session_fallback(
            request_context.session_of(body["metadata"].get("user_id")))
    if not body.get("stream"):
        from . import buffered
        return await buffered.hold_open(lambda: _run(svc, body), buffered.seconds(svc))
    return await _run(svc, body)


async def _run(svc, body: dict):
    from .openai_api import _error_obj, _ndjson_objects, _to_ollama_body
    from .ollama_api import _chat_dispatch
    model = body.get("model") or ""
    stream = bool(body.get("stream", False))
    resp = await _chat_dispatch(svc, _to_ollama_body(to_chat(body)))
    mid = "msg_" + uuid.uuid4().hex[:24]
    if not isinstance(resp, StreamingResponse):
        if resp.status_code != 200:
            try:
                msg = (json.loads(resp.body) or {}).get("error") or resp.body.decode()
            except (ValueError, AttributeError):
                msg = "the request failed"
            msg = msg.get("message") if isinstance(msg, dict) else msg
            return _err(resp.status_code, str(msg),
                        "invalid_request_error" if resp.status_code < 500 else "api_error")
        objs = [json.loads(resp.body)]

        async def _one():
            for o in objs:
                yield o
        source = _one()
    else:
        source = _ndjson_objects(resp)

    if not stream:
        text, thinking, tools, final = [], [], [], {}
        async for obj in source:
            if "error" in obj and "message" not in obj:
                e = _error_obj(obj["error"])
                return _err(400 if e.get("code") == "context_length_exceeded" else 502,
                            e.get("message") or "the request failed",
                            "invalid_request_error" if e.get("code") == "context_length_exceeded"
                            else "api_error")
            m = obj.get("message") or {}
            if m.get("thinking"):
                thinking.append(m["thinking"])
            if m.get("content"):
                text.append(m["content"])
            if m.get("tool_calls") and not (obj.get("done") and tools):
                tools.extend(m["tool_calls"])
            if obj.get("done"):
                final = obj
        content: list[dict[str, Any]] = []
        if thinking:
            content.append({"type": "thinking", "thinking": "".join(thinking), "signature": ""})
        if text:
            content.append({"type": "text", "text": "".join(text)})
        uses = _tool_use_blocks(tools)
        content += uses
        return JSONResponse({"id": mid, "type": "message", "role": "assistant", "model": model,
                             "content": content, "stop_reason": _stop_reason(final, bool(uses)),
                             "stop_sequence": None, "usage": _usage(final)})

    async def gen():
        def ev(name, payload):
            return f"event: {name}\ndata: {json.dumps({'type': name, **payload}, ensure_ascii=False)}\n\n"
        yield ev("message_start", {"message": {
            "id": mid, "type": "message", "role": "assistant", "model": model, "content": [],
            "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": 0, "output_tokens": 0}}})
        idx = -1
        cur = None                    # "text" / "thinking"
        pending: list = []
        async for obj in source:
            if "error" in obj and "message" not in obj:
                e = _error_obj(obj["error"])
                yield ev("error", {"error": {"type": "api_error",
                                             "message": e.get("message") or "the request failed"}})
                return
            m = obj.get("message") or {}
            for kind, piece in (("thinking", m.get("thinking")), ("text", m.get("content"))):
                if not piece:
                    continue
                if cur != kind:
                    if cur is not None:
                        yield ev("content_block_stop", {"index": idx})
                    idx += 1
                    cur = kind
                    yield ev("content_block_start", {"index": idx, "content_block": (
                        {"type": "thinking", "thinking": "", "signature": ""} if kind == "thinking"
                        else {"type": "text", "text": ""})})
                yield ev("content_block_delta", {"index": idx, "delta": (
                    {"type": "thinking_delta", "thinking": piece} if kind == "thinking"
                    else {"type": "text_delta", "text": piece})})
            if not obj.get("done"):
                if m.get("tool_calls"):
                    pending.extend(m["tool_calls"])
                elif not m.get("thinking") and not m.get("content"):
                    yield ev("ping", {})      # keep-alive: Anthropic clients ignore pings
                continue
            if cur is not None:
                yield ev("content_block_stop", {"index": idx})
                cur = None
            uses = _tool_use_blocks(m.get("tool_calls") or pending)
            for u in uses:
                idx += 1
                yield ev("content_block_start", {"index": idx, "content_block": {
                    "type": "tool_use", "id": u["id"], "name": u["name"], "input": {}}})
                yield ev("content_block_delta", {"index": idx, "delta": {
                    "type": "input_json_delta", "partial_json": json.dumps(u["input"])}})
                yield ev("content_block_stop", {"index": idx})
            usage = _usage(obj)
            yield ev("message_delta", {"delta": {"stop_reason": _stop_reason(obj, bool(uses)),
                                                 "stop_sequence": None},
                                       "usage": {"output_tokens": usage["output_tokens"],
                                                 "input_tokens": usage["input_tokens"]}})
            yield ev("message_stop", {})
            return
    return StreamingResponse(gen(), media_type="text/event-stream")


@router.post("/v1/messages/count_tokens")
async def count_tokens(request: Request):
    """An estimate (about 4 characters a token): Foundry has no tokenizer for every backend."""
    try:
        body = await request.json()
    except ValueError:
        return _err(400, "the body must be JSON")
    chat = to_chat(body if isinstance(body, dict) else {})
    text = json.dumps(chat.get("messages") or [], ensure_ascii=False) + json.dumps(
        chat.get("tools") or [], ensure_ascii=False)
    return {"input_tokens": max(1, len(text) // 4)}
