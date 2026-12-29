"""Per-request client context that backend adapters may forward.

A client's own session / conversation identifiers (OpenCode's
x-opencode-session, a generic x-session-affinity, …) are the only reliable key
a stateful backend such as Meridian has for resuming the same Claude session —
which is what keeps its prompt cache warm and gives the model its own previous
turns. The facade records them here (a ContextVar, so concurrent requests never
see each other's) and the Anthropic adapter forwards the allow-listed ones.
"""

from __future__ import annotations

import contextvars
import re
from typing import Optional

# Client headers worth forwarding to a session-aware backend, lower-case.
SESSION_HEADERS = ("x-session-affinity", "x-opencode-session", "x-session-id",
                   "x-litellm-session-id", "x-opencode-agent-mode",
                   "x-opencode-agent-name",
                   # v0.181.278: OpenCode 2.x sends a sub-agent's parent session too
                   "x-parent-session-id")

_client_headers: contextvars.ContextVar[dict] = contextvars.ContextVar(
    "foundry_client_headers", default={})
_request_id: contextvars.ContextVar[str] = contextvars.ContextVar(
    "foundry_request_id", default="")
# v0.181.406: the caller says that nobody goes on with this conversation (pool/caching.py)
_one_time: contextvars.ContextVar[bool] = contextvars.ContextVar("foundry_one_time", default=False)
# How long the current backend call waited in Foundry for a stream / queue slot
# (pool -> facade, so sent_at and ttft are measured from the real send).
_slot_wait: contextvars.ContextVar[Optional[list]] = contextvars.ContextVar(
    "foundry_slot_wait", default=None)


def slot_wait_begin() -> list:
    box = [0.0]
    _slot_wait.set(box)
    return box


def slot_wait_note(ms: float) -> None:
    box = _slot_wait.get()
    if box is not None:
        box[0] = float(ms)


def slot_wait_ms() -> float:
    box = _slot_wait.get()
    return box[0] if box else 0.0


_RID_OK = re.compile(r"[A-Za-z0-9._:\-]{1,100}")


def clean_request_id(rid) -> str:
    """A client's X-Request-Id, kept only when it is a plain token (letters, digits,
    . _ : -, at most 100). Anything else is dropped and a new id made: the id is
    stored and shown in the admin UI, so a quote or tag in it was stored XSS
    (v0.181.294)."""
    rid = str(rid or "").strip()
    return rid if _RID_OK.fullmatch(rid) else ""


def _owner_user() -> str:
    """The non-admin user whose key the request carries ("" for none; "?" when it could not
    be read, so nothing is shared with anyone)."""
    try:
        from .client_auth import current
        cur = current()
    except Exception:                                            # noqa: BLE001
        return ""
    if "owner_user" not in cur:
        return ""
    v = cur["owner_user"]
    return "?" if v is None else str(v or "")


def data_scope() -> Optional[str]:
    """v0.181.371: whose stored text this request may be given. None: no boundary (users are
    off, or no request). "": an admin's. A name: that user's. "?nokey": a call without a key
    while users are on. "?": the key's owner could not be read; nothing is stored or found
    for it. Every store that keeps text between requests has this (or caller_key) in its key."""
    try:
        from .client_auth import current
        cur = current()
    except Exception:                                            # noqa: BLE001
        return "?"
    if not cur.get("users_on"):
        return None
    if "owner_user" not in cur:
        return "?nokey"
    v = cur["owner_user"]
    return "?" if v is None else str(v or "")


def caller_key() -> str:
    """v0.181.371: one caller, for what belongs to the program that made it (a tool round, a
    poll count, an A2A task, a video): its key, and without a key the address the connection
    comes from (a forwarding header is the caller's own word)."""
    import json
    try:
        from .client_auth import current
        cur = current()
        cid = str(cur.get("client_id") or "anonymous")
        return json.dumps([cid, data_scope() or "",
                           str(cur.get("peer") or cur.get("client_addr") or "")
                           if cid == "anonymous" else ""])
    except Exception:                                            # noqa: BLE001
        import uuid
        return "?" + uuid.uuid4().hex                            # shared with nobody


def job_caller() -> str:
    """v0.181.371: who made a media job, for a call without a key while users are on: its
    address. "" else: then the key's name on the row says it, and while users are off every
    call without a key sees the others' jobs, as before."""
    return caller_key() if data_scope() == "?nokey" else ""


def scoped(key: str) -> str:
    """v0.181.371: `key` kept apart per user: unchanged while users are off and for an admin's
    call, so what was stored under it is still found."""
    who = data_scope()
    if who == "?":
        import uuid
        return f"{key}|{uuid.uuid4().hex}"
    return f"{key}|user:{who}" if who else key


def project_owner() -> tuple[str, str]:
    """v0.181.339 (gap audit item 30): (project, owner) of the current request for the logs:
    the bound session's project, and the non-admin user whose key made the call, else the
    project's owner while users are on ("" outside a request; never raises)."""
    try:
        from .client_auth import current
        cur = current() or {}
        project = str(cur.get("project_id") or "")[:80]
        owner = _owner_user()
        if not owner and project and "owner_user" in cur:
            # only while users are on (the middleware sets owner_user only then)
            from .agent_guard import _owner_of
            owner = _owner_of(project)
        return project, str(owner or "")[:80]
    except Exception:                                            # noqa: BLE001
        return "", ""


def _session_user() -> str:
    """Whose name a session id of this request carries: "" for an admin's and while users are
    off. A call without a key names nobody's session (v0.181.371)."""
    user = _owner_user()
    return "?nokey" if not user and data_scope() == "?nokey" else user


def capture(headers) -> None:
    """Record the forwardable client headers + a request id for this request."""
    import uuid
    picked = {}
    try:
        user = _session_user()
        for k in SESSION_HEADERS:
            v = headers.get(k)
            if v:
                # v0.181.320: a user's key (not an admin's) never names another user's backend
                # session or agent conversation: its session headers are kept apart per user
                picked[k] = (f"user:{user}:{v}" if user else str(v))[:200]
        rid = clean_request_id(headers.get("x-request-id") or "")
        once = str(headers.get("x-foundry-one-time") or "") == "1"
    except Exception:
        rid, once = "", False
    _one_time.set(once)
    _client_headers.set(picked)
    _request_id.set(rid or uuid.uuid4().hex)
    _agent_caller.set(agent_caller_from(headers) or "")
    proxied = _proxied_origins()
    origin, shared = proxied if proxied else (_origin_from(headers),) * 2
    _origin.set(origin)
    if shared:
        global _last_origin
        _last_origin = shared


def session_of(user_id) -> str:
    """The session inside an Anthropic client's metadata.user_id (Claude Code writes
    "user_..._session_<id>", or JSON with a session_id), or "". A plain user id names a person
    and not a conversation: as a name it would put all of that person's chats into one."""
    import json
    v = str(user_id or "")
    if v.startswith("{"):
        try:
            v = str((json.loads(v) or {}).get("session_id") or "")
        except (ValueError, AttributeError):
            return ""
        return v
    return v if "session_" in v else ""


def session_fallback(value) -> None:
    """A body-level session id (OpenAI's prompt_cache_key) as x-session-id when the client sent
    no session header, so prompt caching and the conversation key see one session."""
    if not value or not isinstance(value, str):
        return
    picked = dict(_client_headers.get() or {})
    if not any(picked.get(k) for k in ("x-session-affinity", "x-opencode-session",
                                       "x-session-id", "x-litellm-session-id")):
        user = _session_user()
        picked["x-session-id"] = (f"user:{user}:{value}" if user else value)[:200]
        _client_headers.set(picked)


def session_name() -> str:
    """The client's name for this conversation, also when it came in the body
    (`session_fallback`), without the user's name in front; "" when it sent none."""
    picked = _client_headers.get() or {}
    for k in ("x-session-affinity", "x-opencode-session", "x-session-id", "x-litellm-session-id"):
        if picked.get(k):
            return re.sub(r"^user:[^:]*:", "", str(picked[k]))
    return ""


# The origin this request reached Foundry on (proxy-aware), for links the
# client's browser must load — signed media links (tool_media.py).
_origin: contextvars.ContextVar[str] = contextvars.ContextVar("foundry_origin", default="")
_HOST_RE = re.compile(r"^[A-Za-z0-9.\-]+(:\d{1,5})?$|^\[[0-9A-Fa-f:.]+\](:\d{1,5})?$")


def _origin_from(headers) -> str:
    try:
        host = (headers.get("x-forwarded-host") or headers.get("host") or "").split(",")[0].strip()
        proto = (headers.get("x-forwarded-proto") or "http").split(",")[0].strip().lower()
    except Exception:
        return ""
    if not host or not _HOST_RE.match(host) or proto not in ("http", "https"):
        return ""
    return f"{proto}://{host}"


def _proxied_origins():
    """(its own origin, the one for _last_origin) of a request that came through the trusted
    proxy (client_auth.py), else None."""
    from .client_auth import current
    c = current()
    return (c["origin"], c.get("origin_shared") or "") if c.get("origin") else None


_last_origin = ""     # the most recent chat request's origin (MCP calls have none)


def public_origin() -> str:
    """This request's origin, else the last one a chat request arrived on."""
    return _origin.get() or _last_origin


# -- agent loop protection --------------------------------------------------------
# An external agent (Hermes) may use Foundry as its own model provider / MCP
# server. Requests carrying the agent's configured caller_token are marked
# agent-originated so they are never routed back INTO an agent (an agent-backed
# persona or an agent tool) — no agent -> Foundry -> agent loops.
_agent_tokens: dict[str, str] = {}          # token -> agent name
_agent_caller: contextvars.ContextVar[str] = contextvars.ContextVar(
    "foundry_agent_caller", default="")


def set_agent_tokens(tokens: dict[str, str]) -> None:
    global _agent_tokens
    _agent_tokens = {k: v for k, v in (tokens or {}).items() if k}


def agent_caller_from(headers) -> Optional[str]:
    """The agent a request came from (by its caller_token), or None."""
    if not _agent_tokens or headers is None:
        return None
    try:
        cands = [headers.get("x-api-key") or "", headers.get("x-foundry-agent-token") or ""]
        auth = headers.get("authorization") or ""
        if auth.lower().startswith("bearer "):
            cands.append(auth[7:].strip())
    except Exception:
        return None
    for c in cands:
        if c and c in _agent_tokens:
            return _agent_tokens[c]
    return None


def agent_caller() -> Optional[str]:
    return _agent_caller.get() or None


def set_agent_caller(name: str):
    return _agent_caller.set(name or "")


# Per-request ROUTE record, filled in by dispatch and stamped onto the response
# headers by RequestIdMiddleware when the response starts — so every client
# sees which persona was asked for and which backend/model actually served it.
_route: contextvars.ContextVar[Optional[dict]] = contextvars.ContextVar(
    "foundry_route", default=None)


def route_begin() -> dict:
    """A record of its own for a request made inside the router (an eval's prompt). Its `all`
    names every model that worked on the answer, not only the last one."""
    box: dict = {"all": []}
    _route.set(box)
    return box


def note_route(**fields) -> None:
    """Record route facts for this request (persona, served_model, backend,
    mode, routing). Later calls overwrite earlier ones (e.g. after failover,
    for responses that haven't started yet)."""
    r = _route.get()
    if r is not None:
        r.update({k: v for k, v in fields.items() if v is not None})
        m = fields.get("served_model")
        if m and "all" in r and m not in r["all"]:
            r["all"].append(m)


def route() -> dict:
    return dict(_route.get() or {})


_ROUTE_HEADERS = (("persona", b"x-foundry-persona"), ("served_model", b"x-foundry-served-model"),
                  ("backend", b"x-foundry-served-backend"), ("mode", b"x-foundry-route-mode"),
                  ("routing", b"x-foundry-routing"))


# Strict personas pin the backend for the rest of the request: the pool then
# never fails over to ANOTHER backend serving the same model id (a second
# subscription account, a paid API). None = no pin; "<name>" = exactly that
# backend; "*first" = only the best-ranked backend for each model.
_backend_pin: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "foundry_backend_pin", default=None)


def pin_backend(name: Optional[str]):
    return _backend_pin.set(name or None)


def backend_pin() -> Optional[str]:
    return _backend_pin.get()


def one_time() -> bool:
    return _one_time.get()


def client_headers() -> dict:
    return dict(_client_headers.get())


def request_id() -> Optional[str]:
    return _request_id.get() or None


# The client conversation this chat request belongs to (agents.conversation_key): a
# Media_Gen job queued in it is remembered with it, so the job's webhook can bring
# its "ready" notice back to that conversation (mg_hooks.py).
_conversation: contextvars.ContextVar[str] = contextvars.ContextVar(
    "foundry_conversation", default="")


def set_conversation(key: str) -> contextvars.Token:
    return _conversation.set(key or "")


def conversation() -> str:
    return _conversation.get()


# -- MCP call attribution --------------------------------------------------------
# Who is making an MCP tool call right now — set by each caller (brain, worker
# loop, direct mode, aggregator, research, gateway) so the single MCP funnel
# (MCPManager.call_tool) can log source / caller / client per call.
_mcp_attr: contextvars.ContextVar[dict] = contextvars.ContextVar(
    "foundry_mcp_attr", default={})


def set_mcp_attribution(source: str, caller: str = "", client: str = "") -> contextvars.Token:
    return _mcp_attr.set({"source": source, "caller": caller, "client": client})


def reset_mcp_attribution(token) -> None:
    try:
        _mcp_attr.reset(token)
    except Exception:
        pass


def mcp_attribution() -> dict:
    return dict(_mcp_attr.get())


async def mcp_attributed(coro, source: str, caller: str = "", client: str = ""):
    """Await an MCP call with its attribution set (works whether the caller
    awaits it directly or wraps it in a task)."""
    tok = set_mcp_attribution(source, caller, client)
    try:
        return await coro
    finally:
        reset_mcp_attribution(tok)


class RequestIdMiddleware:
    """One id per request, end to end: the client's X-Request-Id when it sends
    one, else a fresh one. It's put on the request (so capture() / the logs
    use it), forwarded to Meridian and vLLM, written to request_log and
    mcp_call_log, and returned to the client as the X-Request-Id response
    header — so a client-side report can be matched to Foundry's logs and the
    backend's."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        import uuid
        headers = list(scope.get("headers") or [])
        rid = next((v.decode("latin-1") for k, v in headers if k == b"x-request-id"), "")
        rid = clean_request_id(rid)
        if not rid:
            # none, or one we will not keep (it is shown in the admin UI): make one up
            rid = uuid.uuid4().hex
            headers = [(k, v) for k, v in headers if k != b"x-request-id"]
            headers.append((b"x-request-id", rid.encode("latin-1")))
            scope = dict(scope, headers=headers)
        rid_b = rid.encode("latin-1", "replace")
        holder: dict = {}
        token = _route.set(holder)

        def _client_name() -> str:
            try:
                from .client_auth import current
                return current().get("client_id") or ""
            except Exception:
                return ""

        async def send_with_id(message):
            if message.get("type") == "http.response.start":
                h = [(k, v) for k, v in (message.get("headers") or []) if k != b"x-request-id"]
                h.append((b"x-request-id", rid_b))
                for key, hname in _ROUTE_HEADERS:
                    v = holder.get(key)
                    if v:
                        h.append((hname, str(v).encode("latin-1", "replace")[:200]))
                cname = _client_name()
                if cname:
                    h.append((b"x-foundry-client", cname.encode("latin-1", "replace")[:120]))
                message = dict(message, headers=h)
            await send(message)
        try:
            await self.app(scope, receive, send_with_id)
        finally:
            _route.reset(token)
