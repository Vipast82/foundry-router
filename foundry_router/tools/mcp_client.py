"""MCP server connections.

Listing a server's tool manifest and calling a tool are both standard protocol
capabilities (design doc §4.2 point 3) — this is a thin client, not custom
work. Sessions are opened per operation rather than held: MCP servers on a
homelab restart freely, and a fresh session per call is self-healing at the
cost of a handshake we can easily afford off the hot path (research agent) and
occasionally on it (persona MCP tools).

The `mcp` package is imported lazily so an import-path change in a future SDK
version degrades to "MCP features unavailable" (logged) instead of taking the
whole service down with it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager
from typing import Any, Optional

from ..config import MCPServerConfig
from ..db import Database, utcnow
from ..errors import describe_exception

log = logging.getLogger(__name__)

# per-server cap on the tool-manifest handshake during a sync sweep (seconds)
LIST_TOOLS_TIMEOUT = 20.0

# DB (kv) key prefix for a per-server auth secret set in the UI instead of
# config.yaml. Value is JSON {"header": <name>, "token": <secret>}. Kept out of
# config so operators can add a token without editing the file, and it survives
# config saves untouched.
_SECRET_KEY = "mcp_secret:"


class MCPUnavailable(Exception):
    pass


class ToolCallError(RuntimeError):
    """The tool ran and reported isError — carries the (partial) result."""
    def __init__(self, msg: str, result: "ToolResult"):
        super().__init__(msg)
        self.result = result


class ToolResult:
    """Everything an MCP tool returned, protocol-neutral.

    blocks: [{"type": "text", "text"} | {"type": "image"|"audio", "data" (b64),
              "mimeType"} | {"type": "resource", "uri", "mimeType", "text"?,
              "blob"?} | {"type": "resource_link", "uri", "name", "mimeType"?}]
    structured: the tool's structuredContent (MCP 2025-06) or None.
    text: a model-ready text rendering — text blocks verbatim, other blocks
    described in place, structuredContent as JSON when there's no text.
    """

    def __init__(self, blocks: list[dict], structured: Any = None, is_error: bool = False):
        self.blocks = blocks
        self.structured = structured
        self.is_error = is_error
        # images/audio tool_media.py stored for the chat reply (MediaItem list)
        self.media_items: list = []
        parts = []
        for b in blocks:
            t = b.get("type")
            if t == "text":
                parts.append(b.get("text") or "")
            elif t in ("image", "audio"):
                size = len(b.get("data") or "") * 3 // 4
                parts.append(f"[{t}: {b.get('mimeType') or 'unknown'}, {size // 1024} KB]")
            elif t == "resource":
                if b.get("text"):
                    parts.append(f"[resource {b.get('uri')}]\n{b['text']}")
                else:
                    parts.append(f"[resource {b.get('uri')} ({b.get('mimeType') or 'binary'})]")
            elif t == "resource_link":
                parts.append(f"[link: {b.get('name') or ''} {b.get('uri')}]".replace("  ", " "))
        if structured is not None and not any(b.get("type") == "text" for b in blocks):
            try:
                parts.append(json.dumps(structured, ensure_ascii=False, default=str))
            except (TypeError, ValueError):
                parts.append(str(structured))
        self.text = "\n".join(p for p in parts if p)

    @property
    def content_types(self) -> list[str]:
        out = list(dict.fromkeys(b.get("type") for b in self.blocks if b.get("type")))
        if self.structured is not None:
            out.append("structured")
        return out

    def images(self) -> list[str]:
        """Base64 image payloads (for vision-capable model context)."""
        return [b["data"] for b in self.blocks if b.get("type") == "image" and b.get("data")]

    @classmethod
    def from_mcp(cls, result) -> "ToolResult":
        blocks: list[dict] = []
        for c in getattr(result, "content", None) or []:
            t = getattr(c, "type", None)
            if t == "text":
                blocks.append({"type": "text", "text": getattr(c, "text", "") or ""})
            elif t in ("image", "audio"):
                blocks.append({"type": t, "data": getattr(c, "data", "") or "",
                               "mimeType": getattr(c, "mimeType", "") or ""})
            elif t == "resource":
                r = getattr(c, "resource", None)
                blocks.append({"type": "resource", "uri": str(getattr(r, "uri", "") or ""),
                               "mimeType": getattr(r, "mimeType", None),
                               "text": getattr(r, "text", None),
                               "blob": getattr(r, "blob", None)})
            elif t == "resource_link":
                blocks.append({"type": "resource_link", "uri": str(getattr(c, "uri", "") or ""),
                               "name": getattr(c, "name", "") or "",
                               "mimeType": getattr(c, "mimeType", None)})
            else:
                txt = getattr(c, "text", None)
                if txt:
                    blocks.append({"type": "text", "text": txt})
        return cls(blocks, getattr(result, "structuredContent", None),
                   bool(getattr(result, "isError", False)))


_SSE_FILTER_MARK = "_foundry_sse_teardown_filter"


class _SSETeardownNoiseFilter(logging.Filter):
    """Suppress the benign SSE-teardown race the streamable-http MCP client
    logs at ERROR with a full traceback.

    Our design opens a fresh MCP session per operation (see the module
    docstring) and closes it on completion — the DELETE /mcp. On close, the
    background GET-SSE reader task can lose its race with teardown and try to
    push one final message into the already-closed read stream, raising
    anyio.BrokenResourceError inside the SDK's _handle_sse_event. Its bare
    `except Exception` then logs 'Error parsing SSE message' with a traceback
    even though every HTTP request succeeded (200/202) and the tool result was
    returned. It is pure teardown noise, and at any real call volume it floods
    the Dev Log with identical, non-actionable tracebacks.

    We drop ONLY that record: a BrokenResourceError/ClosedResourceError logged
    by the streamable-http client. A genuine SSE parse failure is a different
    exception type (JSON/validation) and still surfaces; a real mid-operation
    stream break also fails the operation itself, which call_tool reports
    separately via _record_usage and a re-raise."""

    def filter(self, record: logging.LogRecord) -> bool:
        exc = record.exc_info[1] if record.exc_info else None
        return not (exc is not None and exc.__class__.__name__ in
                    ("BrokenResourceError", "ClosedResourceError"))


def _install_sse_noise_filter() -> None:
    """Attach the teardown-noise filter to the SDK logger once. Idempotent:
    a filter on the named logger stops the record before it propagates to any
    handler (stderr AND the Dev-Log ring buffer), so one install covers both."""
    sdk_logger = logging.getLogger("mcp.client.streamable_http")
    if any(getattr(f, _SSE_FILTER_MARK, False) for f in sdk_logger.filters):
        return
    noise_filter = _SSETeardownNoiseFilter()
    setattr(noise_filter, _SSE_FILTER_MARK, True)
    sdk_logger.addFilter(noise_filter)


def _is_rate_limited(exc: BaseException) -> bool:
    """A 429 anywhere in the exception chain (the MCP client wraps httpx errors,
    sometimes inside a TaskGroup) — the described text is the reliable signal."""
    text = describe_exception(exc).lower()
    return "429" in text or "too many requests" in text


def _attribution() -> dict:
    from .. import request_context
    return request_context.mcp_attribution()


def _request_id() -> str:
    from .. import request_context
    return request_context.request_id() or ""


class MCPManager:
    def __init__(self, servers: list[MCPServerConfig], db: Database):
        _install_sse_noise_filter()  # quiet the SDK's benign teardown traceback
        self.servers = {s.name: s for s in servers}
        self.db = db
        self._last_call: dict[str, float] = {}   # server name -> monotonic ts, for pacing
        # Live, process-lifetime usage per server, incremented for EVERY caller
        # (background research sweep, worker tool loop, brain). The Usage-tab MCP
        # card only sees per-request tool_calls, so a background research sweep's
        # searxng/crawl4ai use was invisible there; this makes it visible in the
        # MCP tab regardless of who called. Resets on restart (in-memory).
        self._usage: dict[str, dict] = {}
        # In-flight tool calls right now: id -> {server, tool, since}. Lets the
        # operator see a long media generation (acestep/stable-audio) is actively
        # running rather than hung.
        self._inflight: dict[int, dict] = {}
        self._inflight_seq = 0
        # v0.181.249: each server's MCP `instructions` from its last initialize
        # (server_notes.py hands them to the model when the server is set to)
        self.instructions: dict[str, str] = {}
        # Persistent (pooled) MCP sessions, one per server: the handshake
        # (connect + initialize) is paid once, not on every tool call.
        # keyed by (server, event loop): a session cannot be used from a loop
        # other than the one that opened it, and the benchmark runs its own loop
        # in a thread (v0.181.196)
        self._holders: dict[tuple, "_SessionHolder"] = {}
        # (server, tool) the server says may be called twice (readOnlyHint, idempotentHint)
        self._repeatable: dict[tuple, bool] = {}
        # External agents (Hermes) exposed as pseudo MCP servers "agent-<name>"
        # — set by Services; None = no agents.
        self.agents = None

    def _record_usage(self, server: str, tool: str, ok: bool,
                      rate_limited: bool = False, error: str = "") -> None:
        u = self._usage.setdefault(
            server, {"calls": 0, "ok": 0, "fail": 0, "rate_limited": 0,
                     "last_ts": "", "last_error": "", "tools": {}})
        u["calls"] += 1
        u["tools"][tool] = u["tools"].get(tool, 0) + 1
        u["last_ts"] = utcnow()
        if rate_limited:
            u["rate_limited"] += 1
        if ok:
            u["ok"] += 1
        else:
            u["fail"] += 1
            if error:
                u["last_error"] = error[:300]

    def usage(self) -> dict[str, dict]:
        """Snapshot of live per-server tool usage (all callers)."""
        return {k: {**v, "tools": dict(v["tools"])} for k, v in self._usage.items()}

    def active_calls(self) -> list[dict]:
        """Tool calls in flight right now: [{server, tool, seconds}], longest
        first — so a multi-minute media generation is visibly *running*."""
        now = time.monotonic()
        return sorted(
            ({"server": v["server"], "tool": v["tool"],
              "seconds": round(now - v["since"], 1),
              # v0.181.402: who called it (the dashboard draws the line from there)
              **{k: (v.get("attr") or {}).get(k) or "" for k in ("source", "caller", "client")},
              "request_id": v.get("request_id") or ""}
             for v in list(self._inflight.values())),
            key=lambda x: -x["seconds"])

    IDLE_CLOSE = 600.0     # seconds before an unused pooled session is closed

    def set_servers(self, servers: list[MCPServerConfig]) -> None:
        old = getattr(self, "servers", {}) or {}
        self.servers = {s.name: s for s in servers}
        # Connection details may have changed: drop the pooled sessions of the
        # servers whose settings changed (or that are gone), so their next call
        # reconnects with the new URL / headers / auth. v0.181.294: only those; a
        # save of one server used to reset every server's session and cut off the
        # calls running on them.
        def same(name) -> bool:
            a, b = old.get(name), self.servers.get(name)
            try:
                return a is not None and b is not None and a.model_dump() == b.model_dump()
            except Exception:                                     # noqa: BLE001
                return False
        drop = [k for k in list(self._holders) if not same(k[0] if isinstance(k, tuple) else k)]
        for k in drop:
            h = self._holders.pop(k)
            try:                               # a call on it ends on the old connection
                loop = k[1] if isinstance(k, tuple) and len(k) > 1 else None
                if loop is None:
                    h.retire()
                elif not loop.is_closed():
                    loop.call_soon_threadsafe(h.retire)
            except RuntimeError:
                pass

    def executes_code(self, server: str) -> bool:
        """Whether this server is operator-declared as executing code — drives
        the full-code audit trail and the persona/UI danger flag. Unknown
        server => False (a call to a vanished server is handled elsewhere)."""
        cfg = self.servers.get(server)
        return bool(cfg and getattr(cfg, "executes_code", False))

    def _apply_call_defaults(self, server: str, arguments: dict) -> dict:
        """Force-merge a server's call_defaults OVER the model-provided
        arguments — operator config is authoritative, so a model cannot flip a
        safety setting (e.g. network) the operator locked. On an executes_code
        server, any key the config actually overrode is logged as a security
        event: a model trying to widen its own sandbox is exactly what the
        audit trail exists to surface."""
        cfg = self.servers.get(server)
        defaults = dict(getattr(cfg, "call_defaults", None) or {})
        if not defaults:
            return arguments
        overridden = {k: (arguments.get(k), v) for k, v in defaults.items()
                      if k in arguments and arguments[k] != v}
        if overridden and self.executes_code(server):
            self.db.log_event(
                "warning", "mcp",
                f"sandbox policy enforced on {server}: config overrode "
                f"model-requested argument(s) "
                f"{', '.join(sorted(overridden))}",
                json.dumps({k: {"requested": req, "forced": forced}
                            for k, (req, forced) in overridden.items()})[:1000])
        return {**arguments, **defaults}

    # -- per-server auth secret (DB-backed, UI-set) --------------------------------

    def set_secret(self, server: str, token: str, header: str = "Authorization") -> None:
        """Store (or clear, if token is empty) a server's auth token in the DB.
        Applied to that server's connection headers at session time."""
        from foundry_training.redact import changed
        if not token:
            self.db.kv_del(_SECRET_KEY + server)
            return changed()
        self.db.kv_set(_SECRET_KEY + server,
                       json.dumps({"header": (header or "Authorization").strip(),
                                   "token": token}))
        changed()

    def delete_secret(self, server: str) -> None:
        self.db.kv_del(_SECRET_KEY + server)

    def secret_meta(self, server: str) -> dict:
        """Presence + header name only — the token value is never returned to
        the UI (write-only from the operator's side)."""
        raw = self.db.kv_get(_SECRET_KEY + server)
        if not raw:
            return {"has_token": False, "token_header": "Authorization"}
        try:
            d = json.loads(raw)
        except json.JSONDecodeError:
            return {"has_token": False, "token_header": "Authorization"}
        return {"has_token": bool(d.get("token")),
                "token_header": d.get("header") or "Authorization"}

    def _secret_headers(self, server: str) -> dict:
        raw = self.db.kv_get(_SECRET_KEY + server)
        if not raw:
            return {}
        try:
            d = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        tok, hdr = d.get("token"), (d.get("header") or "Authorization").strip()
        if not tok:
            return {}
        # Authorization defaults to a Bearer token unless a scheme is already
        # present; any other header (x-api-key, etc.) gets the raw value.
        if hdr.lower() == "authorization" and not tok.lower().startswith(("bearer ", "basic ")):
            tok = "Bearer " + tok
        return {hdr: tok}

    @asynccontextmanager
    async def _session(self, name: str):
        cfg = self.servers.get(name)
        if cfg is None:
            raise MCPUnavailable(f"no MCP server named {name!r} configured")
        try:
            from mcp import ClientSession
            if cfg.transport == "sse":
                from mcp.client.sse import sse_client as transport_client
            else:
                from mcp.client.streamable_http import streamablehttp_client as transport_client
        except ImportError as e:
            raise MCPUnavailable(f"mcp package unavailable: {e}") from e

        kwargs: dict = {}
        # config.yaml headers first, then the DB-stored token (UI-set) — the
        # secret overrides/adds so an operator can attach auth without editing
        # the file.
        headers = {**(cfg.headers or {}), **self._secret_headers(name)}
        if headers:
            kwargs["headers"] = headers
        # CRITICAL for long media jobs: both SSE and streamable-http clients
        # default sse_read_timeout to 300s, so the stream to the server is torn
        # down after 5 min of no events EVEN IF our per-call wait_for is higher —
        # the result of a 9-minute music render then never arrives ("Connection
        # closed"). Match the read timeout to this server's tool budget so the
        # stream stays open as long as the job may legitimately run. Connect
        # timeout stays short.
        read_to = float(getattr(cfg, "timeout_seconds", 300) or 300)
        kwargs["sse_read_timeout"] = read_to
        kwargs["timeout"] = min(30.0, read_to)
        opened = False
        try:
            async with transport_client(cfg.url, **kwargs) as streams:
                # streamable-http yields (read, write, get_session_id); sse yields
                # (read, write) — take the first two either way.
                read, write = streams[0], streams[1]
                async with ClientSession(read, write) as session:
                    init = await session.initialize()
                    try:
                        self.instructions[name] = str(getattr(init, "instructions", "") or "")[:8000]
                    except Exception:                             # noqa: BLE001
                        pass
                    opened = True
                    yield session
        except Exception as e:
            # Media_Gen 5.29 can turn its /sse endpoint off (SERVE_SSE=0): a server entry still on
            # the old SSE transport then gets 404/405 with no hint of why
            if not opened and cfg.transport == "sse":
                text = describe_exception(e)
                if "404" in text or "405" in text or "Not Found" in text:
                    raise MCPUnavailable(
                        f"MCP server {name!r} answered {cfg.url} with 'not found': its SSE "
                        f"endpoint is gone (Media_Gen 5.29 with SERVE_SSE=0 has none). Switch "
                        f"this server to the streamable-http transport at its /mcp URL.") from e
            raise

    async def list_tools(self, name: str) -> list[dict]:
        """[{name, description, input_schema, read_only, destructive}] for one
        server. read_only/destructive come from the tool's MCP `annotations`
        (readOnlyHint/destructiveHint) when the server provides them — ground
        truth for the write/destructive badges, replacing the name heuristic.
        None means the server didn't annotate that tool. Raises on failure —
        the caller (Tool Sync) decides how to treat an unreachable server."""
        async with self._session(name) as session:
            result = await session.list_tools()
            out = []
            for t in result.tools:
                ann = getattr(t, "annotations", None)
                self._repeatable[(name, t.name)] = bool(
                    getattr(ann, "readOnlyHint", None) or getattr(ann, "idempotentHint", None))
                out.append({
                    "name": t.name,
                    "description": t.description or "",
                    "input_schema": getattr(t, "inputSchema", None)
                                    or {"type": "object", "properties": {}},
                    "read_only": getattr(ann, "readOnlyHint", None) if ann else None,
                    "destructive": getattr(ann, "destructiveHint", None) if ann else None,
                    "annotations": ({k: v for k, v in ann.model_dump().items() if v is not None}
                                    if ann is not None and hasattr(ann, "model_dump") else None),
                })
            return out

    async def list_all(self) -> dict[str, list[dict]]:
        """Manifest per ENABLED server; disabled servers are skipped (so Tool
        Sync drops their tools this cycle) and unreachable ones are logged and
        omitted (their tools simply don't appear this sync cycle)."""
        async def one(name: str, cfg) -> tuple[str, Optional[list[dict]]]:
            # A server that accepts TCP but never answers the MCP handshake must not
            # hold the whole sweep: bound each one (the handshake, not tool calls).
            cap = min(LIST_TOOLS_TIMEOUT, float(getattr(cfg, "timeout_seconds", 300) or 300))
            try:
                return name, await asyncio.wait_for(self.list_tools(name), timeout=cap)
            except Exception as e:
                self.db.log_event("warning", "tool_sync",
                                  f"MCP server {name} unreachable during sync",
                                  str(e) or f"no answer within {cap:g} s")
                return name, None

        results = await asyncio.gather(*(
            one(name, cfg) for name, cfg in list(self.servers.items())
            if getattr(cfg, "enabled", True)))      # operator-disabled: exclude its tools
        out: dict[str, list[dict]] = {n: t for n, t in results if t is not None}
        if self.agents is not None:
            for name, tools in self.agents.tool_manifests().items():
                out.setdefault(name, tools)
        return out

    async def _pace(self, server: str, cfg: MCPServerConfig) -> None:
        """Per-server minimum gap between calls — every caller (research sweep,
        worker tool loop, brain) funnels through here, so a shared rate-limited
        server (SearXNG) is spaced no matter who's calling."""
        gap = getattr(cfg, "pace_seconds", 0.0) or 0.0
        if gap > 0:
            wait = self._last_call.get(server, 0.0) + gap - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
        self._last_call[server] = time.monotonic()

    async def call_tool(self, server: str, tool: str, arguments: dict[str, Any],
                        progress_callback=None) -> str:
        """Text view of a tool call (what model prompts consume). Non-text
        content is described in place ("[image: image/png, 84 KB]") instead of
        silently dropped; call_tool_rich() returns every block intact."""
        return (await self.call_tool_rich(server, tool, arguments,
                                          progress_callback=progress_callback)).text

    async def call_tool_rich(self, server: str, tool: str, arguments: dict[str, Any],
                             progress_callback=None) -> "ToolResult":
        """Run one MCP tool call and return EVERYTHING it produced: text, images,
        audio, embedded resources / resource links and structuredContent.

        Every call, from every caller, funnels through here — pacing, 429
        backoff, per-server timeout, persistent-session reuse, progress relay
        and one mcp_call_log metrics row (source/caller from the attribution
        context the caller set)."""
        from .. import request_context
        if self.agents is not None and self.agents.is_agent_server(server) \
                and server not in self.servers:
            return await self._call_agent_tool(server, tool, arguments, progress_callback)
        cfg = self.servers.get(server)
        if cfg is not None and not getattr(cfg, "enabled", True):
            raise MCPUnavailable(f"MCP server {server!r} is disabled")
        timeout = getattr(cfg, "timeout_seconds", 300) if cfg else 300
        retries = max(1, getattr(cfg, "rate_limit_retries", 3) if cfg else 3)
        backoff = getattr(cfg, "rate_limit_backoff_seconds", 30.0) if cfg else 30.0

        # Operator config wins over the model (safety gate for sandboxes).
        effective_args = self._apply_call_defaults(server, arguments or {})

        tid = self._inflight_seq
        self._inflight_seq += 1
        self._inflight[tid] = {"server": server, "tool": tool, "since": time.monotonic(),
                               "attr": _attribution(), "request_id": _request_id()}
        m = {"connect_ms": 0, "pace_ms": 0, "attempts": 0, "session": "per-call"}
        t_start = time.monotonic()

        async def _invoke(session) -> "ToolResult":
            kw = {"progress_callback": progress_callback} if progress_callback else {}
            result = await session.call_tool(tool, effective_args, **kw)
            tr = ToolResult.from_mcp(result)
            if tr.is_error:
                raise ToolCallError(f"MCP tool {server}/{tool} returned error: {tr.text[:500]}", tr)
            return tr

        async def _call() -> "ToolResult":
            # Pooled session first (no handshake); a transport failure on a
            # pooled session retries ONCE on a fresh per-call session, so a
            # server restart never costs the operator a failed call.
            holder = self._holder(server) if cfg is not None and getattr(
                cfg, "persistent_session", True) else None
            if holder is not None:
                t0 = time.monotonic()
                conn, fresh = await holder.borrow()
                m["connect_ms"] = int((time.monotonic() - t0) * 1000) if fresh else 0
                m["session"] = "new" if fresh else "reused"
                try:
                    return await _invoke(conn.session)
                except ToolCallError:
                    raise
                except Exception as e:                            # noqa: BLE001
                    unsent = _never_ran(e)
                    if _is_error_reply(e) and not unsent:
                        # v0.181.294: a JSON-RPC error REPLY (bad arguments, unknown
                        # tool) came back over a live connection. Resetting the shared
                        # session cut off every other call on it, and each was then
                        # run again from the start (a long job ran twice).
                        raise
                    # Only a REUSED session may have gone stale (server
                    # restarted, idle stream closed) — retry that once on a
                    # fresh connection. A just-opened session failing is a
                    # real error and is reported as such.
                    holder.retire(conn)
                    if fresh or _is_rate_limited(e):
                        raise
                    if not unsent and not self._repeatable.get((server, tool)):
                        # v0.181.372: the connection dropped after the call was sent, so it may
                        # have run. Sent again, a second job, message or upload was made
                        raise CallOutcomeUnknown(
                            f"MCP tool {server}/{tool}: the connection dropped after the call "
                            f"was sent ({describe_exception(e)}). It may have run; check before "
                            f"you call it again") from e
                    log.info("MCP %s: pooled session failed (%s) — retrying per-call",
                             server, describe_exception(e))
                finally:
                    holder.release(conn)
            t0 = time.monotonic()
            async with self._session(server) as session:
                m["connect_ms"] = int((time.monotonic() - t0) * 1000)
                m["session"] = "per-call"
                return await _invoke(session)

        # 429-backoff around every attempt (SearXNG's external engines rate-limit
        # bursts). A 429 means "slower", so wait an escalating amount before
        # retrying rather than immediately re-429ing.
        seen_429 = timed_out = False
        result: Optional[ToolResult] = None
        err = ""
        try:
            for attempt in range(1, retries + 1):
                m["attempts"] = attempt
                if cfg:
                    tp = time.monotonic()
                    await self._pace(server, cfg)
                    m["pace_ms"] += int((time.monotonic() - tp) * 1000)
                try:
                    # Per-server budget: media generation (ComfyUI/TTS/music) can
                    # run many minutes; a search tool should fail fast.
                    result = await asyncio.wait_for(_call(), timeout=timeout)
                    self._record_usage(server, tool, ok=True, rate_limited=seen_429)
                    return result
                except asyncio.TimeoutError:
                    timed_out = True
                    err = f"timed out after {timeout}s"
                    self._record_usage(server, tool, ok=False, rate_limited=seen_429, error=err)
                    raise RuntimeError(
                        f"MCP tool {server}/{tool} timed out after {timeout}s "
                        f"(raise timeout_seconds on this server's connection if its "
                        f"jobs legitimately run longer)") from None
                except Exception as e:  # noqa: BLE001
                    if _is_rate_limited(e):
                        seen_429 = True
                    if _is_rate_limited(e) and attempt < retries:
                        wait = backoff * attempt
                        self.db.log_event(
                            "warning", "mcp",
                            f"{server}/{tool} rate-limited (429) — backing off "
                            f"{wait:.0f}s before retry {attempt + 1}/{retries}",
                            describe_exception(e))
                        await asyncio.sleep(wait)
                        continue
                    err = describe_exception(e)
                    if isinstance(e, ToolCallError):
                        result = e.result
                    self._record_usage(server, tool, ok=False, rate_limited=seen_429,
                                       error=err)
                    raise
        finally:
            self._inflight.pop(tid, None)
            attr = request_context.mcp_attribution()
            self._log_call(
                server=server, tool=tool, ok=(result is not None and not err),
                duration_ms=int((time.monotonic() - t_start) * 1000),
                rate_limited=seen_429, timed_out=timed_out, error=err,
                args=effective_args, result=result, attr=attr, **m)

    async def _call_agent_tool(self, server: str, tool: str, arguments: dict,
                               progress_callback=None) -> "ToolResult":
        """An agent tool (Hermes <name>_run/_status/_stop): same in-flight
        tracking, usage counters and mcp_call_log row as a real MCP call, so
        grants, the aggregator, metrics and the tool loops treat it the same."""
        from .. import request_context
        tid = self._inflight_seq
        self._inflight_seq += 1
        self._inflight[tid] = {"server": server, "tool": tool, "since": time.monotonic(),
                               "attr": _attribution(), "request_id": _request_id()}
        t_start = time.monotonic()
        result: Optional[ToolResult] = None
        err = ""
        timed_out = False
        timeout = self.agents.timeout_for(server)
        try:
            result = await asyncio.wait_for(
                self.agents.call_tool(server, tool, arguments or {}, progress_callback),
                timeout=timeout)
            self._record_usage(server, tool, ok=True)
            return result
        except asyncio.TimeoutError:
            timed_out = True
            err = f"timed out after {timeout}s"
            self._record_usage(server, tool, ok=False, error=err)
            raise RuntimeError(f"agent tool {server}/{tool} timed out after {timeout}s") from None
        except Exception as e:                                   # noqa: BLE001
            err = describe_exception(e)
            self._record_usage(server, tool, ok=False, error=err)
            raise
        finally:
            self._inflight.pop(tid, None)
            self._log_call(server=server, tool=tool, ok=(result is not None and not err),
                           duration_ms=int((time.monotonic() - t_start) * 1000),
                           rate_limited=False, timed_out=timed_out, error=err,
                           args=arguments or {}, result=result,
                           attr=request_context.mcp_attribution(), connect_ms=0, pace_ms=0,
                           attempts=1, session="agent")

    def _log_call(self, *, server, tool, ok, duration_ms, rate_limited, timed_out,
                  error, args, result, attr, connect_ms, pace_ms, attempts, session) -> None:
        """One mcp_call_log row. Best-effort: metrics never break a call."""
        from .. import request_context
        try:
            args_chars = len(json.dumps(args, ensure_ascii=False, default=str))
        except Exception:
            args_chars = 0
        rc = len(result.text) if result is not None else 0
        project, owner = request_context.project_owner()
        try:
            self.db.execute(
                "INSERT INTO mcp_call_log (ts, source, caller, client, server, tool, ok, "
                "duration_ms, connect_ms, pace_ms, attempts, rate_limited, timed_out, "
                "session, error, args_chars, result_chars, result_tokens, content_types, "
                "request_id, project_id, owner) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (utcnow(), attr.get("source") or "other", (attr.get("caller") or "")[:120],
                 (attr.get("client") or "")[:120], server, tool, 1 if ok else 0,
                 duration_ms, connect_ms, pace_ms, attempts, 1 if rate_limited else 0,
                 1 if timed_out else 0, session, (error or "")[:500], args_chars, rc,
                 (rc + 3) // 4, ",".join(result.content_types) if result is not None else "",
                 request_context.request_id() or "", project, owner))
        except Exception:
            log.debug("mcp_call_log write failed", exc_info=True)

    # -- persistent sessions -----------------------------------------------------------

    def _holder(self, server: str) -> "_SessionHolder":
        """The pooled session for this server ON THIS LOOP.

        A session opened on another loop is not reusable here - its lock, its
        task and the session's own primitives belong to that loop - so each loop
        gets its own holder rather than stealing and reopening the other's
        (v0.181.196)."""
        try:
            # the loop OBJECT, not id(loop): an id is unique only while the
            # object lives, and two sequential asyncio.run() loops can land on
            # the same address - which would hand a new loop a dead loop's
            # session, the very fault this avoids (v0.181.196)
            key = (server, asyncio.get_running_loop())
        except RuntimeError:                      # no loop: one shared holder
            key = (server, None)
        h = self._holders.get(key)
        if h is None:
            h = self._holders[key] = _SessionHolder(self, server)
        self._reap_idle()
        return h

    def _reap_idle(self) -> None:
        """Close pooled sessions idle for over IDLE_CLOSE seconds (a homelab MCP
        server shouldn't hold a connection for a tool nobody is using)."""
        now = time.monotonic()
        try:
            here = asyncio.get_running_loop()
        except RuntimeError:
            here = None
        for key, h in list(self._holders.items()):
            loop = key[1] if isinstance(key, tuple) and len(key) > 1 else None
            # a closed loop's holder goes whatever its idle time: the loop is
            # gone and so are its task and transport, and holding the key keeps
            # the loop object alive
            if loop is not None and loop.is_closed():
                self._holders.pop(key, None)
                continue
            if h.session is None or h.busy or now - h.last_used <= self.IDLE_CLOSE:
                continue
            if loop is not None and loop is not here:
                # another LIVE loop's session: closing it from here is the
                # cross-loop fault this keying exists to avoid. Leave it; that
                # loop reaps its own.
                continue
            h.retire()

    async def close_sessions(self) -> None:
        for h in list(self._holders.values()):
            await h.reset()
        self._holders.clear()

    def session_status(self) -> dict:
        """Per server, not per (server, loop): the panel asks whether a
        connection is open, not which loop opened it (v0.181.196)."""
        now = time.monotonic()
        out: dict = {}
        for key, h in self._holders.items():
            name = key[0] if isinstance(key, tuple) else key
            row = out.setdefault(name, {"open": False, "idle_s": None,
                                        "connects": 0, "loops": 0})
            row["loops"] += 1
            row["connects"] += h.connects
            if h.session is not None:
                row["open"] = True
            idle = round(now - h.last_used, 1) if h.last_used else None
            if idle is not None and (row["idle_s"] is None or idle < row["idle_s"]):
                row["idle_s"] = idle
        return out


PING_IDLE_SECONDS = 20.0      # a pooled session idle this long is pinged before reuse
PING_TIMEOUT_SECONDS = 4.0    # no answer to the ping in this time = the connection is dead



def _is_error_reply(e: BaseException) -> bool:
    """An MCP error reply over a live connection (McpError with a JSON-RPC code),
    as opposed to the connection closing (CONNECTION_CLOSED) or a read timeout."""
    if type(e).__name__ != "McpError":
        return False
    code = getattr(getattr(e, "error", None), "code", None)
    return isinstance(code, int) and code not in (-32000, 408)


def _never_ran(e: BaseException) -> bool:
    """The call did not reach the server's tool, so it can be sent again: the stream was closed
    before it was written, no connection was made, or the server no longer knows the session
    (restarted) and refused the request."""
    if isinstance(e, BaseExceptionGroup):
        return bool(e.exceptions) and all(_never_ran(x) for x in e.exceptions)
    if type(e).__name__ in ("ClosedResourceError", "BrokenResourceError", "ConnectError",
                            "ConnectTimeout", "ConnectionRefusedError"):
        return True
    return type(e).__name__ == "McpError" and "session terminated" in str(e).lower()


class CallOutcomeUnknown(RuntimeError):
    """The connection dropped after a call was sent: it may have run."""


class _Conn:
    """One pooled connection: its session, the task that owns it and the calls on it now."""

    def __init__(self):
        self.session = None
        self.task: Optional[asyncio.Task] = None
        self.stop = asyncio.Event()
        self.busy = 0
        self.retired = False          # no new call takes it; it closes after its last one


class _SessionHolder:
    """Keeps one MCP ClientSession open in a background task (anyio cancel
    scopes must be entered and exited in the same task, so the session lives in
    its own task and callers borrow it). ClientSession multiplexes requests, so
    concurrent calls share it safely. A broken or closed session is detected on
    the next borrow() and transparently reopened.

    v0.181.372: the calls on a connection are counted. A connection with a call on it is never
    closed by another call: it is retired (no new call takes it) and closes after its last one.
    Before, a render of over 10 minutes lost its connection to the next call to any server."""

    def __init__(self, mgr: "MCPManager", name: str):
        self.mgr, self.name = mgr, name
        self.conn: Optional[_Conn] = None
        self._lock = asyncio.Lock()
        self.last_used = 0.0
        self.connects = 0

    @property
    def session(self):
        return self.conn.session if self.conn is not None else None

    @property
    def busy(self) -> int:
        return self.conn.busy if self.conn is not None else 0

    def _open_now(self) -> bool:
        c = self.conn
        return bool(c and c.session is not None and c.task is not None and not c.task.done())

    async def _alive(self, session) -> bool:
        """Does the pooled session still answer? A ping, a few seconds at most."""
        ping = getattr(session, "send_ping", None)
        if ping is None:
            return True
        try:
            await asyncio.wait_for(ping(), timeout=PING_TIMEOUT_SECONDS)
            return True
        except asyncio.TimeoutError:
            return False
        except Exception as e:                                    # noqa: BLE001
            # an error REPLY (a server that does not implement ping) came back over
            # a live connection; anything else means the connection is gone
            return type(e).__name__ == "McpError"

    async def borrow(self) -> tuple["_Conn", bool]:
        """(connection, fresh) for one call; fresh=True when it had to be opened. The caller
        gives it back with release().

        v0.181.132: a session that sat idle is pinged before it is reused. A
        connection that died while idle raises nothing: the call was sent into it and
        waited the server's whole time budget for an answer that could not come
        (searxng_web_search "timed out after 300s", 2026-11-09 and 2026-11-11, while
        the server answered a fresh connection in 0.3 s)."""
        idle = time.monotonic() - self.last_used if self.last_used else 0.0
        self.last_used = time.monotonic()
        kept = None
        if self._open_now():
            c = self.conn
            c.busy += 1                       # while it is pinged, too: nobody closes it
            try:
                ok = idle < PING_IDLE_SECONDS or await self._alive(c.session)
            except BaseException:
                self.release(c)
                raise
            if ok and not c.retired:
                return c, False
            others = c.busy > 1
            if others and not c.retired:
                # no answer, with a call on it: a dead connection, or a server that is busy in
                # that call and answers nothing else. A new connection tells which
                kept = c
            else:
                log.info("MCP %s: the pooled connection did not answer a ping after %.0f s "
                         "idle; reconnecting", self.name, idle)
                try:
                    self.mgr.db.log_event(
                        "info", "mcp", f"{self.name}: the pooled connection had died while idle "
                                       f"({idle:.0f} s); reconnected before the call")
                except Exception:                                 # noqa: BLE001
                    pass
            self.retire(c)
            self.release(c)
        async with self._lock:
            if not self._open_now():
                try:
                    c = await self._open()
                except Exception:
                    if kept is None or not kept.busy or kept.session is None:
                        raise
                    kept.retired = False      # the server is busy, not gone: wait with the rest
                    self.conn = kept
                    kept.busy += 1
                    return kept, False
                c.busy += 1
                return c, True
            self.conn.busy += 1
            return self.conn, False

    async def _open(self) -> "_Conn":
        c = _Conn()
        ready: asyncio.Future = asyncio.get_running_loop().create_future()
        c.task = asyncio.create_task(self._run(c, ready))
        try:
            await asyncio.wait_for(ready, timeout=30)
        except BaseException:
            c.task.cancel()                   # a slow connect that ends later belongs to nobody
            raise
        self.conn = c
        self.connects += 1
        return c

    async def _run(self, c: "_Conn", ready: asyncio.Future) -> None:
        try:
            async with self.mgr._session(self.name) as session:
                c.session = session
                if not ready.done():
                    ready.set_result(session)
                await c.stop.wait()
        except BaseException as e:                     # noqa: BLE001
            if not ready.done():
                ready.set_exception(e if isinstance(e, Exception) else RuntimeError(str(e)))
        finally:
            c.session = None

    def release(self, c: "_Conn") -> None:
        """One call on this connection has ended."""
        c.busy = max(0, c.busy - 1)
        self.last_used = time.monotonic()
        if c.retired and not c.busy:
            c.stop.set()

    def retire(self, c: Optional["_Conn"] = None) -> None:
        """No new call takes this connection (default: the current one); it closes when the
        calls on it have ended, now when there are none."""
        c = c or self.conn
        if c is None:
            return
        c.retired = True
        if self.conn is c:
            self.conn = None
        if not c.busy:
            c.stop.set()

    async def reset(self) -> None:
        """Close the connection now, whatever is on it."""
        c, self.conn = self.conn, None
        if c is None:
            return
        c.retired = True
        c.stop.set()
        if c.task is not None:
            try:
                await asyncio.wait_for(c.task, timeout=5)
            except BaseException:                      # noqa: BLE001
                c.task.cancel()
