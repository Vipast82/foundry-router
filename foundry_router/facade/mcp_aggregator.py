"""Foundry-MCP aggregator — re-expose Foundry's own connected MCP tools as a
single Streamable-HTTP MCP server.

Foundry is normally an MCP *client*: it dials out to standalone MCP servers
(acestep-music, TTS, crawl4ai, …) and calls their tools server-side. A plain
chat client like AnythingLLM can't reach those — it only speaks to an LLM
endpoint. This module turns Foundry into an MCP *server* too: one endpoint that
lists every tool Foundry already knows about (from the synced tool registry)
and, when called, dispatches through Foundry's existing MCP client.

The consuming client owns the tool loop — it decides which tool to call (using
whatever model Foundry routes its completion to) and executes it against this
endpoint. So the client's own local MCP servers and Foundry's tools coexist in
one toolbox, toggled on the client side.

Transport: Streamable HTTP, stateless, JSON responses (AnythingLLM's
`streamable` type). The base path exposes every tool; each configured profile
serves a curated subset at `{base}/p/{name}` — the "MCP personas" idea.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from contextvars import ContextVar
from typing import Optional

from ..tools.sync import is_gateway_management_tool

log = logging.getLogger(__name__)

_POLL_WINDOW = 120.0   # seconds: identical calls within this window count toward the poll guard
# v0.181.338 (plan 10.4): the default of mcp_aggregator.user_hidden_servers (the router's own
# data servers; a user's key never sees them on /mcp)
ROUTER_DATA_SERVERS = ("sqlite", "memory")
NO_TOOLS = {"user": "?", "personas": ["\x00none"]}

# the poll guard: the MCP session of this call, and what a job's status says in its text
_mcp_session: ContextVar[str] = ContextVar("foundry_mcp_session", default="")
_BUSY_WORDS = (r"(?:queued|pending|running|processing|rendering|generating|in[ _-]progress|"
               r"in[ _-]queue|working|started)")
_RUNNING = re.compile(r"\bstill\s+(?:being\s+)?" + _BUSY_WORDS + r"|\bnot (?:yet )?(?:ready|done|finished)"
                      r"\b|\b(?:job|task|render|generation)\b[^.\n]{0,60}\b(?:is|:|=)\s*[\"'*]*" + _BUSY_WORDS
                      + r"|[\"']job_?(?:status|state)[\"']\s*:\s*[\"']" + _BUSY_WORDS, re.I)
_OVER = re.compile(r"\b(?:completed?|finished|succeeded|success|done|failed|cancell?ed|error|"
                   r"not found|no such)\b", re.I)


def _is_control_tool(td) -> bool:
    """A Docker-gateway management/admin tool, by its downstream name too (a
    second gateway's `mcp-add` is registered as `<server>_mcp-add`)."""
    from ..tools.sync import is_gateway_admin_tool
    names = {td.name or "", td.mcp_tool or ""}
    return any(is_gateway_management_tool(n) or is_gateway_admin_tool(n) for n in names if n)


class MCPAggregator:
    """Builds and mounts the Streamable-HTTP MCP endpoints. Created once per
    Services; `start()` is called from the app lifespan with an AsyncExitStack
    that keeps each session manager's task group alive for the app's lifetime."""

    def __init__(self, svc):
        self.svc = svc
        self._endpoints: list[dict] = []   # {scope, path, servers} for the UI
        self._recent: dict = {}            # tool_key -> {count, first, last} for the poll guard

    # -- who calls (v0.181.338, plan 10.4) ----------------------------------------

    def _users_on(self) -> bool:
        try:
            return bool(self.svc.config_store.config.users_auth.enabled)
        except Exception:                                        # noqa: BLE001
            return True                                          # fail closed

    def _token_ok(self, headers: dict, agg=None) -> bool:
        """The shared Foundry-MCP token (the configured header, or Authorization: Bearer).
        `agg`: the settings to read it from (the live ones by default). Header values are
        compared as the bytes the client sent (latin-1, as the ASGI server decoded them)."""
        import hmac as _hmac
        agg = agg if agg is not None else self.svc.config_store.config.mcp_aggregator
        tok = str(agg.token or "").encode("utf-8")
        if not tok:
            return False

        def raw(v) -> bytes:
            try:
                return str(v or "").encode("latin-1")
            except UnicodeEncodeError:
                return str(v or "").encode("utf-8")
        given = raw(headers.get((agg.token_header or "X-API-KEY").lower()))
        if given and _hmac.compare_digest(given, tok):
            return True
        auth = raw(headers.get("authorization"))
        return auth[:7].lower() == b"bearer " and _hmac.compare_digest(auth[7:].strip(), tok)

    def _key_of(self, headers: dict):
        """(client, why refused): a client key that may use /mcp (scope inference or admin,
        an owner who is not turned off), else (None, why)."""
        from .. import client_auth
        cfg = self.svc.config_store.config
        c, presented = client_auth.identify(cfg, headers)
        if c is None or c.get("internal"):
            return None, ("unknown Foundry client key" if presented else "")
        scopes = set(c.get("scopes") or [])
        try:
            from ..owners import key_owner_user
            if key_owner_user(self.svc, c["client_id"]) is not None:
                scopes -= set(client_auth.USERS_KEY_DROPS)     # a user's key is never admin
        except Exception:                                        # noqa: BLE001
            scopes -= set(client_auth.USERS_KEY_DROPS)
        if "owner" in (c.get("scopes") or []):      # v0.181.399: its tools are at {base}/owner
            return None, "an Owner key opens the Owner tools only (this address with /owner)"
        if not scopes & {"inference", "admin"}:
            return None, "this key has neither the inference nor the admin scope"
        try:
            from ..owners import key_refused
            why = key_refused(self.svc, c["client_id"], bool(cfg.users_auth.enabled))
        except Exception:                                        # noqa: BLE001
            why = "this key's owner could not be checked"
        return (None, why) if why else (c, "")

    def _caller(self, headers: dict) -> Optional[dict]:
        """None: every tool (the shared token, an admin's key, or an open endpoint with users
        off). Else {"user", "personas"}: a key given to a user who is not an admin (or a key
        limited to personas) sees only the tools of its allowed personas, and a user's key
        never the router's own data servers (SQLite, memory)."""
        if not self._users_on():
            return None                 # users off: /mcp as before (the token, or open)
        if self._token_ok(headers):
            return None
        c, _why = self._key_of(headers)
        if c is None:
            # users on: the guard let in only the token or a key, so this key changed (its
            # owner turned off, the key removed) after the guard: nothing (fail closed)
            return dict(NO_TOOLS)
        from .. import users as U
        try:
            from ..owners import key_owner_user
            u = key_owner_user(self.svc, c["client_id"])
            if u is None:
                per = list(c.get("personas") or [])
                return {"user": "", "personas": per} if per else None
            return {"user": str(u["name"]), "personas": U.limit_personas(
                c.get("personas"), U.user_personas(self.svc, str(u["name"])))}
        except Exception:                                        # noqa: BLE001
            return dict(NO_TOOLS)                                # fail closed

    def _all_persona_tools(self) -> set:
        """Every tool some persona grants (a user with no persona limit sees no tool that no
        persona has: control or admin-only servers stay out)."""
        from ..tools.sync import parse_preferred_mcp
        reg, out = self.svc.tool_registry, set()
        try:
            listing = self.svc.personas.list(enabled_only=True)
        except Exception:                                        # noqa: BLE001
            return out
        for p in listing or []:
            try:
                if "*" in parse_preferred_mcp(p)[2]:
                    continue        # a persona granting every tool counts only when named
                out |= {t.name for t in reg.mcp_tools_for_persona(p)}
            except Exception:                                    # noqa: BLE001
                continue
        return out

    def _is_hidden(self, td, hidden: set) -> bool:
        """The tool's server, or its Docker MCP Gateway prefix (SQLite__read_query through a
        gateway connection), is in the hidden list."""
        from ..tools.sync import split_tool_prefix
        if td is None:
            return True
        if str(getattr(td, "server", "") or "").lower() in hidden:
            return True
        for n in (getattr(td, "mcp_tool", None), getattr(td, "name", None)):
            pre = split_tool_prefix(n or "")[0]
            if pre and pre.lower() in hidden:
                return True
        return False

    def _hidden_servers(self) -> set:
        try:
            v = self.svc.config_store.config.mcp_aggregator.user_hidden_servers
        except Exception:                                        # noqa: BLE001
            v = None
        return {str(x).lower() for x in (v if v is not None else ROUTER_DATA_SERVERS)}

    def _caller_names(self, lim: dict, names: Optional[set]) -> set:
        """The tool names a limited caller may see within `names` (None = every tool)."""
        reg = self.svc.tool_registry
        allowed: Optional[set] = None
        if lim.get("personas"):
            allowed = set()
            for pn in lim["personas"]:
                p = self.svc.personas.get(pn) if pn != "\x00none" else None
                if p is not None and p.get("enabled", 1) not in (0, False):
                    allowed |= {t.name for t in reg.mcp_tools_for_persona(p)}
        if lim.get("user"):
            base = allowed if allowed is not None else self._all_persona_tools()
            hidden = self._hidden_servers()
            allowed = {n for n in base if not self._is_hidden(reg.get(n), hidden)}
        if allowed is None:
            return names if names is not None else set()
        return allowed if names is None else (names & allowed)

    # -- tool exposure ---------------------------------------------------------

    def _persona_scope(self, persona_name: str):
        """(persona, tool name set) for a persona endpoint — exactly the MCP
        tools attached to that persona (whole servers or scoped per-tool
        grants), so an external client loads that set and nothing more."""
        persona = self.svc.personas.get(persona_name) if persona_name else None
        if persona is None:
            return None, set()
        tools = self.svc.tool_registry.mcp_tools_for_persona(persona)
        return persona, {t.name for t in tools}

    def _visible_tools(self, server_filter: Optional[set], name_filter: Optional[set] = None):
        """Enabled MCP ToolDefs, minus gateway-management control tools, scoped
        to `server_filter` (None = all). The registry already namespaces names
        as `server<sep>bare`, so the client sees stable, collision-free ids."""
        from .. import request_context
        from_agent = bool(request_context.agent_caller())
        out = []
        for td in self.svc.tool_registry.enabled():
            if td.kind != "mcp" or td.disabled:
                continue
            if _is_control_tool(td):   # Foundry's control surface, not for clients
                continue
            if server_filter is not None and td.server not in server_filter:
                continue
            if name_filter is not None and td.name not in name_filter:
                continue
            if from_agent and (td.server or "").startswith("agent-"):
                continue                                  # agent loop protection
            out.append(td)
        return out

    async def _dispatch(self, name: str, arguments: Optional[dict],
                        server_filter: Optional[set], name_filter: Optional[set] = None,
                        scope: str = "all", client: str = "") -> str:
        """Text view of _dispatch_rich (kept for callers that want a string)."""
        return (await self._dispatch_rich(name, arguments, server_filter, name_filter,
                                          scope, client)).text

    async def _dispatch_rich(self, name: str, arguments: Optional[dict],
                             server_filter: Optional[set], name_filter: Optional[set] = None,
                             scope: str = "all", client: str = "", progress_callback=None):
        """Resolve a namespaced tool id back to (server, original name) and run
        it through Foundry's MCP client. Scope-checked so a profile endpoint
        can't be used to reach a server it doesn't expose."""
        td = self.svc.tool_registry.get(name)
        if td is None or td.kind != "mcp":
            raise ValueError(f"unknown MCP tool {name!r}")
        if _is_control_tool(td):
            # hidden from tools/list, and never callable by name either (v0.181.294:
            # /mcp and profile endpoints ran mcp-add / mcp-exec when asked)
            raise ValueError(f"unknown MCP tool {name!r}")
        if server_filter is not None and td.server not in server_filter:
            raise ValueError(f"tool {name!r} is not exposed on this profile")
        if name_filter is not None and name not in name_filter:
            raise ValueError(f"tool {name!r} is not attached to this persona")
        guard = self._poll_guard(name, arguments)
        if guard is not None:
            from ..tools.mcp_client import ToolResult
            return ToolResult([{"type": "text", "text": guard}])
        from .. import request_context
        from ..brain.agent import call_tool_rich
        result = await request_context.mcp_attributed(
            call_tool_rich(self.svc.mcp, td.server, td.mcp_tool or td.name,
                           arguments or {},
                           **({"progress_callback": progress_callback}
                              if progress_callback else {})),
            "aggregator", scope, client)
        self._record_call(name, arguments, result.text)
        await self._add_media_links(td, arguments, result)
        return result

    async def _add_media_links(self, td, arguments, result) -> None:
        """Images/audio stay real MCP Image/AudioContent; a text block with a
        signed link is added too, for clients that drop MCP media (tool_media)."""
        try:
            from .. import tool_media
            items = list(getattr(result, "media_items", None) or [])
            if not items and any(b.get("type") in ("image", "audio")
                                 for b in result.blocks or []):
                cap = await tool_media.store_result(self.svc, td.server, td.mcp_tool or td.name,
                                                    arguments, result, fetch_urls=False)
                items = cap.items
            md = tool_media.render(self.svc, items).strip() if items else ""
            if md:
                note = "Shown to the user via these links (they expire):\n" + md
                result.blocks.append({"type": "text", "text": note})
                result.text = "\n".join(p for p in (result.text, note) if p)
        except Exception:                                         # noqa: BLE001
            log.exception("adding media links to %s failed", td.name)

    # -- poll guard ------------------------------------------------------------

    @staticmethod
    def _poll_key(name: str, arguments) -> str:
        """The caller, its MCP session, the tool and its arguments: one caller's count and last
        status are never another's (v0.181.372; the session v0.181.372: five agents may share
        one key)."""
        import json as _json

        from ..request_context import caller_key
        try:
            args = _json.dumps(arguments or {}, sort_keys=True, default=str)
        except (TypeError, ValueError):
            args = str(arguments)
        return f"{caller_key()}|{_mcp_session.get()}|{name}|{args}"

    @staticmethod
    def _is_poll(name: str, arguments, last: str) -> bool:
        """v0.181.372: is this call asking how a job is getting on? Before, any tool counted: an
        agent that read its console output a fifth time was told that "the job is still in
        progress". A tool that is about a job and does not make one, or one asked for a status
        by an id, unless its last answer says the job is over; or any whose last answer says a
        job still runs."""
        last = last or ""
        if _RUNNING.search(last):
            return True
        if _OVER.search(last):
            return False
        words = set(re.split(r"[^a-z0-9]+", re.sub(r"([a-z0-9])([A-Z])", r"\1_\2",
                                                  name.split("__", 1)[-1]).lower()))
        if words & {"job", "jobs"}:
            return not words & {"create", "start", "submit", "queue", "run", "make", "cancel",
                                "add", "delete", "retry"}
        return bool(words & {"status", "check", "poll", "progress", "result", "wait"}
                    and any(re.search(r"(^|_)(id|ids|job|task)$", str(k).lower())
                            for k in (arguments or {})))

    def _poll_guard(self, name: str, arguments) -> Optional[str]:
        """If this exact (tool + args) call has already run `threshold` times in
        the last window, DON'T execute it again — return a firm 'stop polling'
        message. Breaks a client agent tight-polling a status tool while a job is
        still in progress (it can't sleep, so it spins to its own call limit)."""
        threshold = getattr(self.svc.config_store.config.mcp_aggregator,
                            "poll_guard_threshold", 0) or 0
        if threshold <= 0:
            return None
        key = self._poll_key(name, arguments)
        now = time.monotonic()
        rec = self._recent.get(key)
        if not rec or now - rec["first"] > _POLL_WINDOW:
            return None
        if rec["count"] >= threshold and self._is_poll(name, arguments, rec.get("last") or ""):
            self.svc.db.log_event(
                "info", "mcp_aggregator",
                f"poll guard: {name} called {rec['count']}× in "
                f"{int(now - rec['first'])}s — returning stop-polling to the client")
            last = (rec.get("last") or "").strip()
            return (f"POLL GUARD: you have already called `{name}` {rec['count']} times "
                    f"with these arguments in the last {int(now - rec['first'])} seconds "
                    f"and the job is still in progress. STOP polling now. Tell the user "
                    f"it is still running and to ask again in a minute — do NOT call this "
                    f"tool again this turn."
                    + (f"\nLast status: {last[:300]}" if last else ""))
        return None

    def _record_call(self, name: str, arguments, result: str) -> None:
        threshold = getattr(self.svc.config_store.config.mcp_aggregator,
                            "poll_guard_threshold", 0) or 0
        if threshold <= 0:
            return
        key = self._poll_key(name, arguments)
        now = time.monotonic()
        rec = self._recent.get(key)
        if not rec or now - rec["first"] > _POLL_WINDOW:
            rec = {"count": 0, "first": now, "last": ""}
        rec["count"] += 1
        rec["last"] = result
        self._recent[key] = rec
        # opportunistic prune so the map can't grow unbounded
        if len(self._recent) > 256:
            self._recent = {k: v for k, v in self._recent.items()
                            if now - v["first"] <= _POLL_WINDOW}

    @staticmethod
    def _to_mcp_content(result) -> list:
        """ToolResult -> MCP content blocks, keeping images, audio and embedded
        resources intact (a text-only relay used to drop them)."""
        import mcp.types as types
        out = []
        for b in result.blocks:
            t = b.get("type")
            try:
                if t == "image":
                    out.append(types.ImageContent(type="image", data=b["data"],
                                                  mimeType=b.get("mimeType") or "image/png"))
                    continue
                if t == "audio" and hasattr(types, "AudioContent"):
                    out.append(types.AudioContent(type="audio", data=b["data"],
                                                  mimeType=b.get("mimeType") or "audio/wav"))
                    continue
                if t == "resource_link" and b.get("uri") and hasattr(types, "ResourceLink"):
                    # v0.181.278: kept as a link block (MCP 2025-06-18+), not flattened to text
                    out.append(types.ResourceLink(type="resource_link", uri=b["uri"],
                                                  name=b.get("name") or b["uri"].rsplit("/", 1)[-1],
                                                  mimeType=b.get("mimeType")))
                    continue
                if t == "resource" and (b.get("text") is not None or b.get("blob")):
                    res = (types.TextResourceContents(uri=b["uri"], mimeType=b.get("mimeType"),
                                                      text=b["text"])
                           if b.get("text") is not None else
                           types.BlobResourceContents(uri=b["uri"], mimeType=b.get("mimeType"),
                                                      blob=b["blob"]))
                    out.append(types.EmbeddedResource(type="resource", resource=res))
                    continue
            except Exception:                                   # noqa: BLE001
                pass
            if t == "text":
                out.append(types.TextContent(type="text", text=b.get("text") or ""))
        rendered = len(out)
        lost = result.structured is not None or rendered < len(result.blocks)
        if lost and not any(getattr(c, "type", "") == "text" for c in out) and result.text:
            # structuredContent / resource links / unrenderable blocks: keep
            # their text rendering so nothing is silently lost.
            out = [types.TextContent(type="text", text=result.text)] + out
        return out or [types.TextContent(type="text", text="")]

    @classmethod
    def _reply(cls, result):
        """What a tool call returns to the MCP client: the content blocks, plus the upstream
        tool's structuredContent when it had one (v0.181.278; Media_Gen 5.29's job reports),
        which the SDK sends as CallToolResult.structuredContent. The text stays in the
        content, so a client that does not read structured content loses nothing."""
        import mcp.types as types
        content = cls._to_mcp_content(result)
        structured = getattr(result, "structured", None)
        if isinstance(structured, dict):
            if not any(getattr(c, "type", "") == "text" for c in content):
                content = [types.TextContent(type="text", text=json.dumps(
                    structured, ensure_ascii=False))] + content
            return content, structured
        return content

    def _tool_meta(self, td):
        import mcp.types as types
        ann = dict(td.annotations or {})
        if td.read_only is not None:
            ann.setdefault("readOnlyHint", td.read_only)
        if td.destructive is not None:
            ann.setdefault("destructiveHint", td.destructive)
        kw = {}
        if ann:
            try:
                kw["annotations"] = types.ToolAnnotations(**ann)
            except Exception:                                   # noqa: BLE001
                pass
        return types.Tool(name=td.name, description=td.description or "",
                          inputSchema=td.parameters or {"type": "object", "properties": {}},
                          **kw)

    def _build_server(self, scope_name: str, server_filter: Optional[set],
                      persona_mode: bool = False):
        """One MCP server per endpoint. persona_mode: a single server mounted
        at {base}/persona that resolves the persona from the request path on
        every call, so new personas / changed tool grants apply live."""
        from mcp.server.lowlevel import Server

        server = Server(f"foundry-mcp:{scope_name}")

        def _scope():
            ctx = server.request_context
            req = getattr(ctx, "request", None)
            client = ""
            from .. import request_context
            if req is not None:
                try:
                    client = (req.headers.get("user-agent") or "")[:120]
                    _mcp_session.set(str(req.headers.get("mcp-session-id") or req.query_params.get(
                        "session_id") or "")[:80])
                except Exception:
                    client = ""
                # Mark agent-originated calls (Hermes using Foundry as its MCP
                # server): agent tools are hidden from / refused for them.
                request_context.set_agent_caller(
                    request_context.agent_caller_from(req.headers) or "")
                # correlate mcp_call_log rows with the client's request id
                try:
                    request_context._request_id.set(request_context.clean_request_id(
                        req.headers.get("x-request-id") or ""))
                except Exception:
                    pass
            lim = None
            if req is not None:
                try:
                    lim = self._caller({k.lower(): v for k, v in req.headers.items()})
                except Exception:                                # noqa: BLE001
                    lim = dict(NO_TOOLS)
            elif self._users_on():
                lim = dict(NO_TOOLS)            # no request to read: nothing (fail closed)
            if not persona_mode:
                return scope_name, (self._caller_names(lim, None) if lim else None), client
            name = ""
            if req is not None:
                path = str(req.url.path)
                marker = "/persona/"
                if marker in path:
                    name = path.split(marker, 1)[1].strip("/").split("/")[0]
            from urllib.parse import unquote
            name = unquote(name)
            persona, names = self._persona_scope(name)
            if persona is None:
                raise ValueError(f"no persona named {name!r}")
            if lim:
                per = lim.get("personas") or []
                if per and name not in per and name.split(":")[0] not in per:
                    raise ValueError(f"this key may not use the persona {name!r}")
                names = self._caller_names(lim, names)
            return f"persona:{name}", names, client

        def _finder_persona(scope: str):
            """The persona of a /persona/<name> endpoint when it finds tools on demand."""
            from .. import tool_finder
            if not persona_mode or not scope.startswith("persona:"):
                return None
            p = self.svc.personas.get(scope.split(":", 1)[1])
            return p if tool_finder.is_finder(p) else None

        @server.list_tools()
        async def _list():
            scope, names, _client = _scope()
            visible = self._visible_tools(server_filter, names)
            if _finder_persona(scope) is not None:
                from .. import tool_finder
                return [self._tool_meta(td) for td in tool_finder.tooldefs()] if visible else []
            return [self._tool_meta(td) for td in visible]

        @server.call_tool()
        async def _call(name: str, arguments: Optional[dict]):
            scope, names, client = _scope()
            from .. import tool_finder
            if name in (tool_finder.FIND_TOOL, tool_finder.CALL_TOOL) \
                    and _finder_persona(scope) is not None:
                granted = self._visible_tools(server_filter, names)

                async def _inner(td, a):
                    return await self._dispatch_rich(td.name, a, server_filter, names,
                                                     scope, client)
                result = await tool_finder.run(granted, name, arguments, _inner)
                return self._reply(result)
            hb = self.svc.config_store.config.mcp_aggregator.progress_heartbeat_seconds or 0
            result = await self._dispatch_with_heartbeat(
                server, name, arguments, server_filter, hb, names, scope, client)
            return self._reply(result)

        return server

    # -- built-in media tools ({base}/media) ---------------------------------------

    def _media_on(self) -> bool:
        media = getattr(self.svc.config_store.config, "media", None)
        return bool(media and media.enabled and media.mcp_tools
                    and getattr(self.svc, "media", None) is not None)

    _MEDIA_COMMON = {
        "model": {"type": "string", "description": "'final' (default), 'draft', an allowed "
                  "image model id, or an image persona name"},
        "size": {"type": "string", "description": "WIDTHxHEIGHT (e.g. 1024x1024, 1536x1024) or auto"},
        "quality": {"type": "string", "description": "low | medium | high | auto"},
        "background": {"type": "string", "description": "transparent | opaque | auto"},
        "output_format": {"type": "string", "description": "png | webp | jpeg"},
        "n": {"type": "integer", "minimum": 1, "description": "number of images (default 1)"},
        "idempotency_key": {"type": "string", "description": "reuse to get the same job back "
                            "instead of generating again"},
        "allow_duplicate": {"type": "boolean", "description": "generate even if an identical "
                            "request ran recently (a deliberate variation)"},
        "wait_seconds": {"type": "integer", "minimum": 0, "maximum": 60,
                         "description": "wait up to this long for the result (default 45)"},
        "return_image": {"type": "boolean", "description": "include the finished image itself "
                         "in the reply (chat clients that display images); default false"},
    }

    def _media_tools(self):
        import mcp.types as types
        c = self._MEDIA_COMMON
        return [
            types.Tool(name="generate_image", description=(
                "Generate an image with Foundry's configured image model. Returns a job; when "
                "it finishes, artifact URLs. If it is still running, call image_job_status — "
                "never call generate_image again for the same request."),
                inputSchema={"type": "object", "required": ["prompt"],
                             "properties": {"prompt": {"type": "string"}, **c}}),
            types.Tool(name="edit_image", description=(
                "Edit or combine images (and an optional mask) with Foundry's image model. "
                "images: data URLs or base64 PNG/JPEG/WebP."),
                inputSchema={"type": "object", "required": ["prompt", "images"],
                             "properties": {"prompt": {"type": "string"},
                                            "images": {"type": "array", "items": {"type": "string"}},
                                            "mask": {"type": "string"},
                                            "input_fidelity": {"type": "string",
                                                               "description": "low | high"},
                                            **c}}),
            types.Tool(name="image_job_status", description=(
                "Status of an image job (waits up to wait_seconds). Never submits anything."),
                inputSchema={"type": "object", "required": ["job_id"],
                             "properties": {"job_id": {"type": "string"},
                                            "wait_seconds": c["wait_seconds"],
                                            "return_image": c["return_image"]}},
                annotations=types.ToolAnnotations(readOnlyHint=True)),
            types.Tool(name="cancel_image_job", description="Cancel a queued or running image job.",
                       inputSchema={"type": "object", "required": ["job_id"],
                                    "properties": {"job_id": {"type": "string"}}}),
        ]

    async def _media_call(self, name: str, args: dict) -> list:
        import base64
        import json as _json

        import mcp.types as types

        from ..media import MediaError
        media = self.svc.media
        base = self._base_url()
        wait = max(0.0, min(60.0, float(args.get("wait_seconds", 45) or 0)))
        try:
            if name in ("generate_image", "edit_image"):
                row, dup = await media.submit(
                    "edit" if name == "edit_image" else "generate",
                    prompt=args.get("prompt") or "", model=args.get("model"),
                    size=args.get("size"), quality=args.get("quality"),
                    background=args.get("background"), output_format=args.get("output_format"),
                    n=args.get("n") or 1, images=args.get("images") or [],
                    mask=args.get("mask"), input_fidelity=args.get("input_fidelity"),
                    idempotency_key=args.get("idempotency_key"),
                    auto_dedupe=not args.get("allow_duplicate"))
            elif name in ("image_job_status", "cancel_image_job"):
                row, dup = media.get(str(args.get("job_id") or "")), False
                from .. import client_auth
                c = client_auth.current()
                if row is None or not ("admin" in (c.get("scopes") or [])
                                       or row.get("client_id") == c.get("client_id")):
                    raise MediaError(404, "job_not_found", f"no image job {args.get('job_id')!r}")
                if name == "cancel_image_job":
                    row = await media.cancel(row["id"])
                    wait = 0
            else:
                raise MediaError(400, "unknown_tool", f"unknown tool {name}")
        except MediaError as e:
            return [types.TextContent(type="text", text=_json.dumps(e.body()["error"]))]
        if wait:
            row = await media.wait(row["id"], wait)
        view = media.view(row, base, deduplicated=dup)
        out = [types.TextContent(type="text", text=_json.dumps(view, indent=1))]
        if args.get("return_image") and row["status"] == "succeeded":
            for a in view["artifacts"]:
                hit = media.artifact_path(row["id"], a["index"])
                if hit:
                    out.append(types.ImageContent(type="image", mimeType=a["mime"],
                                                  data=base64.b64encode(hit[0].read_bytes()).decode()))
        return out

    def _build_media_server(self):
        from mcp.server.lowlevel import Server
        server = Server("foundry-mcp:media")

        @server.list_tools()
        async def _list():
            return self._media_tools()

        @server.call_tool()
        async def _call(name: str, arguments: Optional[dict]):
            return await self._media_call(name, arguments or {})

        return server

    async def _dispatch_with_heartbeat(self, server, name, arguments,
                                       server_filter, hb: int, name_filter=None,
                                       scope: str = "all", client: str = ""):
        """Run the tool; relay the DOWNSTREAM server's own progress
        notifications (e.g. "step 12/30") to the client, and — when hb > 0 —
        emit a "still working… Ns" notification every hb seconds a tool is
        silent. Both need the client's progressToken (and SSE mode)."""
        ctx = server.request_context
        token = getattr(getattr(ctx, "meta", None), "progressToken", None)
        relayed = {"n": 0}

        async def relay(progress, total, message):
            if token is None:
                return
            relayed["n"] += 1
            try:
                await ctx.session.send_progress_notification(
                    token, float(progress), total, message=message)
            except Exception:              # notification path is best-effort
                pass

        task = asyncio.create_task(self._dispatch_rich(
            name, arguments, server_filter, name_filter, scope, client,
            progress_callback=relay if token is not None else None))
        if hb <= 0:
            return await task
        from ..keepalive import fmt_elapsed
        start = time.monotonic()
        ticks = 0
        try:
            while True:
                done, _pending = await asyncio.wait({task}, timeout=hb)
                if task in done:
                    break
                ticks += 1
                elapsed = int(time.monotonic() - start)
                if token is not None:
                    try:
                        await ctx.session.send_progress_notification(
                            token, float(ticks + relayed["n"]), None,
                            message=f"{name}: still working · {fmt_elapsed(elapsed)}")
                    except Exception:      # notification path is best-effort
                        pass
        except asyncio.CancelledError:
            task.cancel()
            raise
        if ticks:                          # only log calls that actually ran long
            self.svc.db.log_event(
                "info", "mcp_aggregator",
                f"{name} finished after {int(time.monotonic() - start)}s "
                f"({ticks} heartbeat(s))")
        return await task                  # result, or re-raise the tool's error

    # -- transport / mounting --------------------------------------------------

    def _guarded(self, manager, cfg):
        """ASGI wrapper enforcing the shared-secret header before delegating to
        the MCP session manager. Empty token = open (trusted-LAN deployments).
        v0.181.338 (plan 10.4): while users are on, a client key (scope inference or admin) is
        let in too and the token is read live; what a key sees is limited per call (_caller),
        and an empty token never leaves the endpoint open. Users off: exactly as before."""
        header = (cfg.token_header or "X-API-KEY").lower().encode()

        def _ok(raw: dict) -> bool:
            # the configured header, or (v0.181.278) "Authorization: Bearer <token>": Open
            # WebUI's Bearer auth type, Cline and OpenCode send that form; while users are on,
            # also a client key, and the token read live
            headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in raw.items()}
            if not self._users_on():
                return self._token_ok(headers, cfg)      # as before: the token at mount time
            if self._token_ok(headers):
                # v0.181.371: the admins' own token, so not a call without a key
                from ..client_auth import signed_in
                signed_in("")
                return True
            return self._key_of(headers)[0] is not None

        def _need() -> bool:
            if self._users_on():
                return True                 # users on: never open
            return bool(str(cfg.token or ""))

        async def asgi(scope, receive, send):
            if scope["type"] == "http" and _need():
                headers = dict(scope.get("headers") or [])
                if not _ok(headers):
                    # JSON that says what to send, and WWW-Authenticate so an MCP client
                    # sees a bearer token and does not start an OAuth flow that cannot work
                    body = json.dumps({"error": "unauthorized", "message": (
                        f"foundry-mcp: unauthorized; send the token as "
                        f"'{header.decode()}: <token>' or 'Authorization: Bearer <token>', "
                        f"(while users are on, also a Foundry client key with the inference "
                        f"scope, sent the same way) "
                        f"(no OAuth: turn OAuth off for this server in the client)")}).encode()
                    await send({"type": "http.response.start", "status": 401,
                                "headers": [(b"content-type", b"application/json"),
                                            (b"www-authenticate", b'Bearer realm="foundry-mcp"')]})
                    await send({"type": "http.response.body", "body": body})
                    return
            await manager.handle_request(scope, receive, send)

        return asgi

    def _mount_sse(self, app, server, path: str, cfg) -> None:
        """The legacy HTTP+SSE transport at {path}/sse (v0.181.279): GET opens the event
        stream, which names {path}/sse/messages/?session_id=... for the client's POSTs. Same
        server and the same token guard as the streamable-HTTP endpoint. Mounted before the
        endpoint's own prefix Mount, which would take {path}/sse otherwise."""
        try:
            from mcp.server.sse import SseServerTransport
            from starlette.routing import Mount, Route
        except ImportError:
            return
        sse = SseServerTransport(f"{path}/sse/messages/")

        async def connect(scope, receive, send):
            if scope.get("type") != "http":
                return
            async with sse.connect_sse({**scope, "root_path": ""}, receive, send) as streams:
                await server.run(streams[0], streams[1], server.create_initialization_options())

        class _App:                                   # Starlette Route takes an ASGI class
            def __init__(self, fn):
                self.fn = fn

            async def __call__(self, scope, receive, send):
                await self.fn(scope, receive, send)
        from types import SimpleNamespace
        app.router.routes.append(Route(f"{path}/sse", endpoint=_App(self._guarded(
            SimpleNamespace(handle_request=connect), cfg)), methods=["GET"]))
        app.router.routes.append(Mount(f"{path}/sse/messages", app=self._guarded(
            SimpleNamespace(handle_request=sse.handle_post_message), cfg)))

    # -- the Owner door (v0.181.382, owner_door.py) ---------------------------------

    def _build_owner_server(self):
        """The operator chat's tools for an Owner agent. Who calls is read from the request
        the guard let in (never from a session: every request is checked anew)."""
        import json as _json

        import mcp.types as types
        from mcp.server.lowlevel import Server

        from .. import owner_door as OD
        server = Server("foundry-mcp:owner", instructions=OD.INSTRUCTIONS)

        @server.list_tools()
        async def _list():
            return OD.mcp_tools(self.svc)

        @server.call_tool(validate_input=False)     # the chat engine's own check is the one
        async def _call(name: str, arguments: Optional[dict]):
            req = getattr(server.request_context, "request", None)
            who = (getattr(req, "scope", None) or {}).get(OD.SCOPE_KEY)
            if not who:                              # not through the guard: nothing
                out = {"ok": False, "error": "the Owner tools were not called through their "
                                              "own address", "code": "refused"}
            else:
                out = await OD.call(self.svc, who, name, arguments or {})
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=_json.dumps(out, default=str))],
                isError=not out.get("ok"))
        return server

    def _owner_guard(self, manager):
        """ASGI: an Owner key from the home network, or nothing. The switch, the
        key and its owner are read at every request, so switching the door off, or revoking
        the key, holds at once."""
        from .. import owner_door as OD
        from .. import proxy_trust
        said: dict = {}                               # (address, status) -> when it was logged

        async def asgi(scope, receive, send):
            if scope.get("type") != "http":
                return
            headers = {k.decode("latin-1").lower(): v.decode("latin-1")
                       for k, v in scope.get("headers") or []}
            from ..users import known_peer
            # a proxy's headers on a request that no trusted proxy brought: the address is the
            # proxy's own (the headers as they came, before a trusted proxy's were taken out)
            came = proxy_trust._headers(scope)
            if proxy_trust.via_proxy(scope):
                # ... and behind a trusted one: the caller's own address is the only entry it
                # adds. A second one that is no trusted proxy is another proxy in front of it
                # (a tunnel on the home network), and the address is that one's.
                nets = proxy_trust.networks(self.svc.config_store.config)
                hops = [proxy_trust._entry(e)
                        for e in proxy_trust._values(came, b"x-forwarded-for")]
                through = sum(1 for ip in hops
                              if ip is None or not any(ip in n for n in nets)) > 1
            else:
                through = any(proxy_trust.is_forwarding(k.decode("latin-1").lower())
                              for k, _ in came)
            peer = known_peer(scope)
            who, status, why = OD.caller(self.svc, headers, peer, through)
            if who is None:
                if status != 404:                     # one line a minute for an address and a status
                    now = time.monotonic()
                    if now - said.get((peer, status), -1e9) >= 60:
                        if len(said) > 500:
                            said.clear()
                        said[(peer, status)] = now
                        log.warning("foundry-mcp owner: refused %s from %s: %s", status,
                                    peer or "an unknown address", why)
                body = json.dumps({"error": "unauthorized" if status == 401 else "refused",
                                   "message": f"foundry-mcp owner: {why} (no OAuth: turn OAuth "
                                              "off for this server in the client)"}).encode()
                hdrs = [(b"content-type", b"application/json")]
                if status == 401:
                    hdrs.append((b"www-authenticate", b'Bearer realm="foundry-mcp-owner"'))
                await send({"type": "http.response.start", "status": status, "headers": hdrs})
                await send({"type": "http.response.body", "body": body})
                return
            who["base"] = OD.base_of(scope, headers)
            await manager.handle_request({**scope, OD.SCOPE_KEY: who}, receive, send)

        return asgi

    async def _mount_owner(self, app, stack, base: str) -> None:
        """Mounted whenever Foundry-MCP is on, before the base path (which would take it);
        while owner_tools.enabled is off it answers 404 to everybody. Stateless, one JSON
        answer per call: nothing of a caller is kept between requests."""
        from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
        from starlette.routing import Mount, Route
        manager = StreamableHTTPSessionManager(app=self._build_owner_server(), json_response=True,
                                               stateless=True)
        await stack.enter_async_context(manager.run())
        path = f"{base}/owner"
        guard = self._owner_guard(manager)

        class _App:                                   # Starlette Route takes an ASGI class
            async def __call__(self, scope, receive, send):
                await guard(scope, receive, send)
        # the address without its last slash too: a Mount takes only what lies below it, and
        # the base path's own Mount would answer {base}/owner with the other tool server
        app.router.routes.append(Route(path, endpoint=_App()))
        app.router.routes.append(Mount(path, app=guard))
        app.state.owner_door_mounted = True
        log.info("foundry-mcp owner tools mounted: %s", path)

    async def start(self, app, stack) -> None:
        """Mount the endpoints and open each session manager's lifespan on
        `stack`. No-op when disabled or when the mcp SDK server side is absent."""
        cfg = self.svc.config_store.config.mcp_aggregator
        app.state.owner_door_mounted = False
        if not cfg.enabled:
            return
        try:
            from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
            from starlette.routing import Mount
        except ImportError as e:
            log.warning("mcp aggregator unavailable (mcp server SDK missing): %s", e)
            return

        base = (cfg.base_path or "/mcp").rstrip("/") or "/mcp"
        plan = [("all", None, base)]
        for pname, servers in (cfg.profiles or {}).items():
            plan.append((pname, set(servers), f"{base}/p/{pname}"))

        # Heartbeat needs an open SSE stream AND a persistent session to route
        # server->client progress notifications, so it flips the transport off
        # single-JSON stateless mode. Off = the simpler stateless JSON mode.
        hb_on = (cfg.progress_heartbeat_seconds or 0) > 0
        json_response = not hb_on
        stateless = not hb_on

        if getattr(cfg, "persona_endpoints", True):
            plan.append(("persona", None, f"{base}/persona"))
        if self._media_on():
            plan.append(("media", None, f"{base}/media"))
        # Mount the SPECIFIC endpoints (profiles, personas) before the base:
        # Starlette Mounts match by path prefix, so a base "/mcp" mounted first
        # swallowed "/mcp/p/<name>" and "/mcp/persona/<name>" and served every
        # tool on them (profile scoping silently did nothing).
        plan = plan[1:] + plan[:1]
        try:
            await self._mount_owner(app, stack, base)    # v0.181.382, before the base too
        except Exception:                                # noqa: BLE001 (the other endpoints stand)
            log.exception("foundry-mcp owner tools could not be mounted")
        for scope_name, server_filter, path in plan:
            server = (self._build_media_server() if scope_name == "media" else
                      self._build_server(scope_name, server_filter,
                                         persona_mode=(scope_name == "persona")))
            manager = StreamableHTTPSessionManager(
                app=server, json_response=json_response, stateless=stateless)
            await stack.enter_async_context(manager.run())
            if getattr(cfg, "legacy_sse", True) and scope_name != "persona":
                self._mount_sse(app, server, path, cfg)
            app.router.routes.append(Mount(path, app=self._guarded(manager, cfg)))
            if scope_name == "media":
                self._endpoints.append({"scope": "media", "path": path, "servers": None,
                                        "builtin": "image tools"})
                log.info("foundry-mcp media tools mounted: %s", path)
                continue
            if scope_name == "persona":
                self._endpoints.append({"scope": "persona", "path": path + "/<persona>",
                                        "servers": None})
                log.info("foundry-mcp persona endpoints mounted: %s/<persona>", path)
                continue
            self._endpoints.append({
                "scope": scope_name, "path": path,
                "servers": sorted(server_filter) if server_filter is not None else None,
            })
            log.info("foundry-mcp endpoint mounted: %s (%s)", path, scope_name)
        self.svc.db.log_event(
            "info", "mcp_aggregator",
            f"Foundry-MCP aggregator up: {len(self._endpoints)} endpoint(s)")

    # -- UI helper -------------------------------------------------------------

    def _base_url(self) -> str:
        """Externally reachable base URL for client config examples: the operator
        override if set, else the configured server host:port (0.0.0.0 shown as
        HOST so the operator fills in the real address)."""
        cfg = self.svc.config_store.config.mcp_aggregator
        if cfg.advertise_url:
            return cfg.advertise_url.rstrip("/")
        srv = self.svc.config_store.config.server
        host = srv.host if srv.host not in ("0.0.0.0", "::", "") else "HOST"
        return f"http://{host}:{srv.port}"

    def _planned_endpoints(self) -> list[dict]:
        """Endpoints as they WILL mount from current config (so the UI shows the
        right examples before a restart), falling back to the live set."""
        cfg = self.svc.config_store.config.mcp_aggregator
        base = (cfg.base_path or "/mcp").rstrip("/") or "/mcp"
        plan = [{"scope": "all", "path": base, "servers": None}]
        for pname, servers in (cfg.profiles or {}).items():
            plan.append({"scope": pname, "path": f"{base}/p/{pname}",
                         "servers": sorted(servers)})
        if self._media_on():
            plan.append({"scope": "media", "path": f"{base}/media", "servers": None,
                         "builtin": "image tools"})
        if getattr(cfg, "persona_endpoints", True) and getattr(self.svc, "personas", None):
            from urllib.parse import quote
            for p in self.svc.personas.list(enabled_only=True):
                tools = self.svc.tool_registry.mcp_tools_for_persona(p)
                if tools:
                    plan.append({"scope": f"persona-{p['virtual_name']}",
                                 "path": f"{base}/persona/{quote(p['virtual_name'])}",
                                 "servers": sorted({t.server for t in tools}),
                                 "tools": len(tools)})
        return plan

    def describe(self) -> dict:
        """Endpoints (live + planned) + ready-to-paste AnythingLLM and Cline
        config blocks for the UI, using the resolved base URL and real token."""
        cfg = self.svc.config_store.config.mcp_aggregator
        base_url = self._base_url()
        token = cfg.token or ""
        header = cfg.token_header or "X-API-KEY"
        planned = self._planned_endpoints()

        anythingllm, cline = {}, {}
        for ep in planned:
            key = "foundry" if ep["scope"] == "all" else f"foundry-{ep['scope']}"
            # Trailing slash = canonical, redirect-free URL.
            url = f"{base_url}{ep['path'].rstrip('/')}/"
            allm = {"type": "streamable", "url": url}
            cln = {"type": "streamableHttp", "url": url,
                   "disabled": False, "autoApprove": []}
            if token:
                allm["headers"] = {header: token}
                cln["headers"] = {header: token}
            anythingllm[key] = allm
            cline[key] = cln
        return {
            "enabled": cfg.enabled,
            "base_url": base_url,
            "endpoints": self._endpoints,          # actually mounted this run
            "planned_endpoints": planned,          # from current (possibly unsaved-restart) config
            "token_set": bool(cfg.token),
            "token_header": header,
            "anythingllm_config": {"mcpServers": anythingllm} if anythingllm else None,
            "cline_config": {"mcpServers": cline} if cline else None,
        }
