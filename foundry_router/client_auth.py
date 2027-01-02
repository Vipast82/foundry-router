"""Client identity and access scopes.

Each client (Kilo, Cline, OpenWebUI, AnythingLLM, a script) gets its own
Foundry key in `clients:`. A request's key identifies the client (`client_id`
in the logs and budgets) and its scopes decide what it may reach:

  inference  /api/* (Ollama) and /v1/* chat/completions/responses/embeddings/models
  media      /v1/images/*, /v1/audio/*, /media/*, /mcp/media (image jobs and artifacts,
             speech) — except /media/a/<token>: signed, expiring links to one
             stored image/audio file, readable WITHOUT a key so a browser can
             render them in a chat. The only deliberate unauthenticated read.
  admin      /admin/* (the web UI's API; the /ui page shell itself is static)
  orchestration  /v1/foundry/* (coordinator bindings/state, claiming operator actions)
  telemetry  /v1/foundry/telemetry/* (the workstation bridge's observations; also
             accepted from an orchestration key)
  secrets    /v1/foundry/secrets/* (a Studio slot or machine pulling its secret
             bundle; limited by the key's projects, secret_names and slots)
  operator   the coordinator control center (/control/api/*): a person signs in
             once with this key and gets an HttpOnly session; the key is never
             kept by the browser (control_api.py). admin also works.
  owner      <Foundry-MCP base>/owner (owner_door.py): the Owner agent's tools. Such a key
             asks and never confirms; beside it only inference and media are allowed.
Beside them `owner_chat`, which no client can have: what a key of owner_keys.py stands for. It opens the
chat with a project's watching Owner (owner_model.py) at the addresses of owner_chat_path, nothing else.

`client_auth.mode`:
  optional (default) — keyless requests pass as client "anonymous" (so Cline's
                       Ollama provider and existing chat clients keep working
                       while keys are rolled out); a WRONG key is refused.
  required           — inference/media need a valid key.
`client_auth.unknown_keys` — refuse (default) a key that matches no client, or
                       (optional mode only) let it through as anonymous.
Keys can be managed in the web UI (Access → Clients & Keys); those are stored
hashed (client_keys.py). Recent unknown keys are listed there by fingerprint.
`users_auth.keyless_personas` / `keyless_media` (v0.181.371) — while users are on, all a call
                       without a key may use, whatever `mode` says (nothing by default).
`client_auth.protect_admin` — also require an admin-scoped key for /admin and
                       /ui (off by default so nobody locks themselves out).
A key with the admin scope whose `projects` are set (or a page sign-in made with one) keeps to
them in /admin/api too: NOT_FOR_LIMITED below (v0.181.429).
`users_auth.enabled` (users.py, v0.181.315) — signing in: /admin takes a user's session
                       cookie (fr_ui) or an admin-scoped key, writes that come with the
                       cookie need its CSRF header and a same-origin request, and only
                       the allowed client addresses (private ranges by default) reach
                       the router at all.

Keys are read from `Authorization: Bearer`, `x-api-key` or `x-foundry-key`.
Hermes agent caller tokens remain valid (client "agent:<name>").
Correlation headers a client may add — x-foundry-session, x-foundry-task,
x-foundry-parent-task — are recorded with the client id. Without
x-foundry-session, a client's own session header (Kilo/OpenCode send
x-session-id) is used as the session id. A session a coordinator registered
(orchestration.py) adds its project, coordinator task, run and role. Prompt
text is never used to infer any of them.
"""

from __future__ import annotations

import contextvars
import hmac
import json
import secrets
from typing import Callable, Optional

from . import proxy_trust

_client: contextvars.ContextVar[Optional[dict]] = contextvars.ContextVar(
    "foundry_client", default=None)

CORRELATION_HEADERS = {"x-foundry-session": "session_id", "x-foundry-task": "task_id",
                       "x-foundry-parent-task": "parent_task_id"}
# A client's own session id when it sends no x-foundry-session (Kilo and
# OpenCode send x-session-id = their session id on every model call).
# v0.181.247: x-opencode-session-id first. Kilo and OpenCode 1.x send it with the same id as
# x-session-id (nothing changes for them); OpenCode 2.x sends a child session's own id there
# and its PARENT's id in x-session-id (session affinity), so the child binds to itself.
SESSION_FALLBACK_HEADERS = ("x-opencode-session-id", "x-session-id", "x-opencode-session",
                            "x-session-affinity")
_OPEN_PATHS = ("/", "/api/version", "/health",          # liveness probes stay open
               # v0.181.357 (R1): the release source in effect (URLs; the read account only
               # over TLS with a key; releases.py, release_read.handout)
               "/v1/foundry/release-source")
# Signed media links (see scope_for) — open by design, token-checked by the route.
PUBLIC_MEDIA_PREFIX = "/media/a/"

# Foundry calling itself (persona validation runs the real HTTP route
# in-process). A per-process random secret: never configured, logged or sent
# anywhere, so only code inside this process can present it.
INTERNAL_HEADER = "x-foundry-internal"
INTERNAL_TOKEN = secrets.token_urlsafe(32)
# The operator chat's in-process admin reads/writes (chat_router_tools.py):
# admin scope, never sent off the process, a fresh value per start.
INTERNAL_ADMIN_HEADER = "x-foundry-internal-admin"
INTERNAL_ADMIN_TOKEN = secrets.token_urlsafe(32)
# v0.181.360: the admin a Full admin chat acts for (chat_router_tools.admin_request). Read only
# beside a valid INTERNAL_ADMIN_TOKEN, so only code in this process can name one: the call is
# then that admin's own (strict-admin routes answer it, the event log names them).
INTERNAL_ACTOR_HEADER = "x-foundry-internal-actor"
# The Foundry Client's relay (foundry_client/relay.py) heart-beats, claims its
# stack actions and reports them with an operator-scoped key. These routes
# admit that scope; control_api.py then limits such a key to source kind
# `client` and to client_* actions (it never claims coordinator actions).
CLIENT_RELAY_PATHS = ("/v1/foundry/telemetry/heartbeat", "/v1/foundry/control/claim",
                      # v0.181.312: the recommended-spec thresholds (no secrets) for `status`
                      "/v1/foundry/telemetry/machine-specs")


# v0.181.434: what a key for the chat with the Owner stands for (owner_keys.py), and what it opens
OWNER_CHAT = "owner_chat"


def owner_chat_path(path: str) -> bool:
    return path in ("/v1/chat/completions", "/v1/models") or path.startswith("/v1/models/")


def current() -> dict:
    """{client_id, scopes, personas, session_id, task_id, parent_task_id}."""
    return dict(_client.get() or {"client_id": "anonymous"})


# work whose text is for nobody but the call itself: the player walk's list (player_walk.py). Its
# calls are archived like any other; no page, key, search, prompt or training set gets them back
PRIVATE_WORK = "PLAYER-WALK"
# v0.181.434: and a try of a fixed test task (foundry_coordinator/fixed_tasks.py): no learned rule and no
# past work may help it, and its text trains nobody
PRIVATE_TRY = "FIXED-TASK-"
PRIVATE_SQL = ("((COALESCE(work_task_id, '') = 'PLAYER-WALK' AND COALESCE(role, '') = 'visual_reviewer' "
               "AND COALESCE(run_id, '') LIKE 'walk-%') OR (substr(COALESCE(work_task_id, ''), 1, 11) = 'FIXED-TASK-' "
               "AND COALESCE(role, '') = 'implementer' AND substr(COALESCE(run_id, ''), 1, 6) = 'fixed-'))")


def private(row: Optional[dict] = None) -> bool:
    """The walk's own call (this one, or a kept record's), or a test task's try, as the coordinator bound
    it: its task, its role and its run. A sprint that only has the name hides nothing. PRIVATE_SQL says
    the same."""
    c = current() if row is None else row
    task, run = str(c.get("work_task_id") or ""), str(c.get("run_id") or "")
    return (task == PRIVATE_WORK and c.get("role") == "visual_reviewer" and run.startswith("walk-")) or \
        (task.startswith(PRIVATE_TRY) and c.get("role") == "implementer" and run.startswith("fixed-"))


def signed_in(user: str) -> None:
    """v0.181.371: this request comes from a control-center session, which the middleware does
    not read: it acts for `user` ("" = an admin), not as a call without a key. Set after the
    session was checked, so what it starts (a chat turn, an eval run) reaches the backends and
    the stored text of that person. Without users nothing changes."""
    cur = current()
    if cur.get("users_on") and "owner_user" not in cur:
        _client.set({**cur, "owner_user": str(user or ""), "personas": []})


def scope_for(path: str) -> Optional[str]:
    if path in _OPEN_PATHS:
        return None
    if path.startswith(PUBLIC_MEDIA_PREFIX):
        # THE ONE DELIBERATE UNAUTHENTICATED READ: a signed, expiring link to
        # one stored image/audio file (tool_media.py). A browser rendering a
        # chat's markdown image sends no Foundry key; the HMAC token in the
        # path is the capability. No listing, nothing else under this prefix.
        return None
    if path == "/hooks/alert-answer":
        # a button in an alert on the phone (alert_buttons.py): the one-time code in the body is the
        # credential, for one answer to one question, on the home network only
        return None
    if path == "/hooks/media-gen":
        # Media_Gen's job webhook (facade/media_hooks.py): Media_Gen sends no Foundry key;
        # the HMAC signature with the secret set on the Media page is the credential
        return None
    if path.startswith("/mcp/media"):
        return "media"         # Foundry's built-in image tools
    if path.startswith("/mcp"):
        return None            # Foundry-MCP has its own token (mcp_aggregator.token)
    if path.startswith("/auth/"):
        # signing in and out (users.py): the route itself checks the password, the session
        # and the CSRF token; nothing else lives under /auth
        return None
    if path == "/v1/foundry/enroll":
        # A machine installer trading its one-time enrollment code for its key (machines.py):
        # the code is the credential (single use, expiring, rate-limited, audited).
        return None
    if path in ("/v1/foundry/git-server/enroll", "/v1/foundry/git-server/status"):
        # v0.181.332, a LAN git server (git_servers.py): its installer's one-time code, then its
        # own report token (a hash on the router), are the credential; no client key
        return None
    if path.startswith("/v1/foundry/secrets/"):
        return "secrets"         # Studio slots / machines pulling their bundle (secrets_api.py)
    if path.startswith("/v1/foundry/telemetry/"):
        return "telemetry"       # workstation bridge: read-only observations in (control_api.py)
    if path.startswith("/v1/foundry/"):
        return "orchestration"   # coordinator bindings/state, training capture, pipeline status
    if path.startswith("/admin"):
        # The /ui page is a static shell (no data); its data comes from /admin/api,
        # which the UI calls with the admin key the user enters once.
        return "admin"
    if path.startswith("/v1/images") or path.startswith("/media"):
        return "media"
    if path.startswith("/v1/audio"):
        return "media"         # speech (TTS MCP servers), audio_api.py
    if path.startswith("/v1/videos"):
        return "media"         # video jobs on Media_Gen, video_api.py (v0.181.279)
    if path.startswith("/api/") or path.startswith("/v1/"):
        return "inference"
    return None


# v0.181.429: what an admin key that is limited to projects gets under /admin/api. It reads the
# router's state, but not this: what says who may do what (keys, users, sign-in), and what holds or
# hands out a key, token, secret or a file with them. By the first parts of the address, so a new
# address below one of them is covered:
NOT_FOR_LIMITED = (
    "setup/clients", "setup/client_auth", "setup/retired-names", "setup/rejected",
    "users", "config/users_auth", "owners", "user-access", "config/user_access",
    "secrets", "provider-keys", "backup", "export", "import", "data/export", "data/export-all",
    "mcp-aggregator", "machines/*/studio-password",
    "media",                                    # a job's prompt and picture: a job names no project
    "devlog", "lessons", "alerts/digests", "insights", "diagnostics",   # one text or file for all projects
)
# An error line may quote what was asked for, and these list every project's: left empty for such a key
ERROR_LINES = {
    "activity": ("last_error",), "status": ("last_error",), "setup/wizard": ("last_error",),
    "agent-runs": ("error",), "brain/metrics": ("reason",), "dash": ("note",), "dash/calls": ("why",),
    "health/functional": ("detail", "reachable_error", "last_error"), "mcp_servers": ("last_error",),
}
# It changes nothing but this, each address as a whole; a new one is refused until it stands here.
# Beside it automation/projects/<one of its own>/...: see limited_refusal
CHANGED_BY_LIMITED = (
    "automation/prep/actions",          # a repo change: names its project, which create_action checks
    "training/grades",                  # the grading of a project's sprints: the same
    "automation/role-rules/preview",    # only works out an answer, stores and runs nothing; a
    "automation/role-rules/test-path",  # project it names is checked (_rules_for)
)
_READS = ("GET", "HEAD", "OPTIONS")


def limited_admin(client: Optional[dict]) -> bool:
    """A key with the admin scope, or a page sign-in made with one, that is limited to projects."""
    c = client or {}
    return "admin" in (c.get("scopes") or []) and bool(c.get("projects"))


def _below(parts: list, rule: str) -> bool:
    want = rule.split("/")
    return len(parts) >= len(want) and all(w in ("*", p) for w, p in zip(want, parts))


def _own_settings(client: dict, path: str) -> bool:
    """Below automation/projects/<one of the key's own>: shown whole, because the page saves it back."""
    parts = [p for p in path.split("/") if p.strip()][2:]
    return parts[:2] == ["automation", "projects"] and len(parts) > 2 and parts[2] in client["projects"]


def limited_refusal(client: Optional[dict], method: str, path: str) -> str:
    """Why an admin key that is limited to projects gets no answer here ("" = it does)."""
    if not limited_admin(client):
        return ""
    named = [p for p in path.split("/") if p.strip()][2:]        # below /admin/api
    parts = [p.strip() for p in named]
    if parts[:2] == ["automation", "projects"] and len(parts) > 2:
        from foundry_automation import ROUTER_DOC
        if named[2] in client["projects"] or (named[2] == ROUTER_DOC and method in _READS):
            return ""
        return ("this key is limited to projects: another project's settings, and a change of the "
                "router's own, need an admin's sign-in, or an admin key that is not limited to projects")
    if method in _READS:
        refused = any(_below(parts, r) for r in NOT_FOR_LIMITED)
    else:
        refused = "/".join(parts) not in CHANGED_BY_LIMITED
    if refused:
        return ("this key is limited to projects, and this belongs to the whole router: it needs an "
                "admin's sign-in, or an admin key that is not limited to projects")
    return ""


def held_to() -> list:
    """The projects an admin route keeps this request to ([] = all of them)."""
    c = current()
    return list(c.get("projects") or []) if c.get("held_to_projects") else []


# v0.181.375 (D73): a slot's host still asks which ssh keys to allow and reports what it removed
# while the slot's user is switched off, or it would keep that user's own ssh key. Public keys only;
# the routes themselves refuse every key that is not an enrolled slot's.
SLOT_REFRESH = ("/v1/foundry/secrets/authorized-keys", "/v1/foundry/secrets/limited-keys")


def _keys_from(headers: dict) -> list[str]:
    out = []
    auth = headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        out.append(auth[7:].strip())
    for h in ("x-api-key", "x-foundry-key"):
        if headers.get(h):
            out.append(headers[h].strip())
    return [k for k in out if k]


def identify(cfg, headers: dict, agent_tokens: Optional[dict] = None) -> tuple[Optional[dict], bool]:
    """(client or None, key_was_presented). Constant-time key comparison."""
    internal = headers.get(INTERNAL_HEADER)
    if internal and hmac.compare_digest(internal.encode(), INTERNAL_TOKEN.encode()):
        return ({"client_id": "foundry:validate", "scopes": ["inference", "media"],
                 "personas": [], "internal": True}, True)
    admin = headers.get(INTERNAL_ADMIN_HEADER)
    if admin and hmac.compare_digest(admin.encode(), INTERNAL_ADMIN_TOKEN.encode()):
        actor = headers.get(INTERNAL_ACTOR_HEADER)
        if actor:
            return ({"client_id": actor, "scopes": ["admin"], "personas": [],
                     "full_admin_chat": True}, True)
        return ({"client_id": "foundry:operator-chat", "scopes": ["admin"],
                 "personas": [], "internal": True}, True)
    from .client_keys import matches
    keys = _keys_from(headers)
    for k in keys:
        for c in getattr(cfg, "clients", []) or []:
            if not c.enabled or not (c.key or getattr(c, "key_hash", None)):
                continue
            if matches(k, c):
                if _lanes_mark(c):
                    # v0.181.351: a slot's lanes key reads secrets only, whatever scopes an
                    # edit gave it (a key in a request body, e.g. a sign-in, gets no more)
                    return ({"client_id": c.name, "scopes": [s for s in (c.scopes or [])
                                                             if s == "secrets"],
                             "personas": [], "lanes_key": True,
                             "projects": list(getattr(c, "projects", None) or []),
                             "secret_names": list(getattr(c, "secret_names", None) or []),
                             "slots": list(getattr(c, "slots", None) or [])}, True)
                return ({"client_id": c.name, "scopes": list(c.scopes or ["inference"]),
                         "personas": list(c.personas or []),
                         "queue_class": getattr(c, "queue_class", None),
                         "projects": list(getattr(c, "projects", None) or []),
                         "secret_names": list(getattr(c, "secret_names", None) or []),
                         "slots": list(getattr(c, "slots", None) or [])}, True)
        for tok, name in (agent_tokens or {}).items():
            if tok and hmac.compare_digest(k.encode(), tok.encode()):
                return ({"client_id": f"agent:{name}", "scopes": ["inference", "media"],
                         "personas": []}, True)
    return None, bool(keys)


def _lanes_mark(c) -> bool:
    """v0.181.351: a client marked as a Windows slot's lanes key (machines.py). The mark only,
    never the name: an ordinary key named like one (<machine>-lanes) is an ordinary key."""
    from .machines import is_lanes_key
    return is_lanes_key(c)


# the one route a lanes key reaches (and only to read)
LANES_KEY_PATH = "/v1/foundry/secrets/bundle"


def _lanes_key(scope, client: dict, path: str) -> tuple[str, dict]:
    """v0.181.351 (item 2): (why a slot's lanes key is refused here, "" = it may go on; the
    client as it then counts). A lanes key reaches only GET /v1/foundry/secrets/bundle, with
    its slot key's CURRENT projects, slots and secret names, and only while that key is
    enabled and has the same owner. Anything that cannot be checked refuses."""
    from .machines import LANES_KEY_ONLY, lanes_key_slot_key
    svc = getattr(getattr(scope.get("app"), "state", None), "services", None) \
        if scope.get("app") is not None else None
    if svc is None:
        return LANES_KEY_ONLY, client
    try:
        it, machine, sk = lanes_key_slot_key(svc, str(client.get("client_id") or ""))
    except Exception:                                            # noqa: BLE001
        return LANES_KEY_ONLY + " (its slot could not be checked)", client
    if not it:
        # its mark went while this request ran (an edit on Clients & Keys): refused this once
        return LANES_KEY_ONLY, client
    method = (scope.get("method") or "GET").upper()
    if path != LANES_KEY_PATH or method not in ("GET", "HEAD"):
        return LANES_KEY_ONLY, client
    if sk is None or not sk.enabled:
        return (f"{LANES_KEY_ONLY}, and its slot {machine or '?'}'s key is revoked or gone: "
                "a lanes key follows it"), client
    me = next((c for c in svc.config_store.config.clients or []
               if c.name == client.get("client_id")), None)
    from .machines import _disable_lanes_key, lanes_key_bound
    if me is None or not lanes_key_bound(me, sk):
        # the slot key was rotated (Clients & Keys, My account) since this lanes key was made:
        # it is revoked as Revoke does (disabled); the slot's installer, run again, makes a
        # new one
        try:
            svc.config_store.save(lambda raw: _disable_lanes_key(raw, machine))
            svc.machines.event(machine, "lanes_key_revoked", "",
                               "its slot key was rotated")
        except Exception:                                        # noqa: BLE001
            pass                          # refused all the same
        return (f"{LANES_KEY_ONLY}, and its slot {machine}'s key was rotated since it was "
                "made: run install\\slot.ps1 on the slot again for a new one"), client
    if str(getattr(me, "owner", "") or "") != str(getattr(sk, "owner", "") or ""):
        return (f"{LANES_KEY_ONLY}, and its slot {machine}'s key changed owner: run "
                "install\\slot.ps1 on the slot again for a new one"), client
    # v0.181.351 (code review): the key's own scopes cut to secrets, never added: an admin who
    # took secrets off it on Access -> Keys has switched it off
    if "secrets" not in (client.get("scopes") or []):
        return (f"{LANES_KEY_ONLY}, and it has no secrets scope (Access → Clients & Keys)"), client
    return "", {**client, "scopes": ["secrets"], "personas": [],
                "projects": list(sk.projects or []), "slots": list(sk.slots or []),
                "secret_names": list(getattr(sk, "secret_names", None) or [])}


def unknown_key_message(sent: str = "") -> str:
    """What a program is told when its key matches no client. `sent` is what the key
    looks like (client_keys._looks_like), never the key."""
    return ("unknown Foundry client key"
            + (f": this program sent {sent}, which matches no client" if sent else "")
            + ". In Foundry's web UI open Access → Clients & Keys, make or renew the key "
              "for this program, and paste it into this program's API key field")


def _deny(status: int, message: str, code: str) -> tuple[int, bytes]:
    body = {"error": {"message": message, "type": "authentication_error"
                      if status == 401 else "permission_error", "code": code}}
    return status, json.dumps(body).encode()


class ClientAuthMiddleware:
    def __init__(self, app, get_config: Callable, get_agent_tokens: Callable = lambda: {}):
        self.app = app
        self.get_config = get_config
        self.get_agent_tokens = get_agent_tokens

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        path = scope.get("path") or "/"
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in path):
            # v0.181.429: addresses with control characters get no answer, before anything reads them
            status, body = _deny(404, "not found", "not_found")
            await send({"type": "http.response.start", "status": status,
                        "headers": [(b"content-type", b"application/json")]})
            await send({"type": "http.response.body", "body": body})
            return
        cfg = self.get_config()
        ca = getattr(cfg, "client_auth", None)
        need = scope_for(path)
        headers = {k.decode("latin-1").lower(): v.decode("latin-1")
                   for k, v in scope.get("headers") or []}
        client, presented = identify(cfg, headers, self.get_agent_tokens())
        ua = getattr(cfg, "users_auth", None)
        users_on = bool(getattr(ua, "enabled", False))
        users_key = False
        owner_user = ""            # v0.181.320: the non-admin user who owns the key (None: unread)
        if users_on and client is not None and scope.get("app") is not None:
            # v0.181.317: a key given to a user who is not an admin never acts as an admin;
            # since v0.181.323 it reports and coordinates within its user's projects
            # (project_limits), never as the Foundry Client's relay
            from .owners import key_owner_user
            from . import users as U
            per = None
            try:
                ku = key_owner_user(scope["app"].state.services, client["client_id"])
                users_key = ku is not None
                owner_user = str(ku["name"]) if ku is not None and ku.get("enabled") else ""
                if users_key:
                    # v0.181.338 (D45): the admin's allowed personas for the key's user
                    per = U.limit_personas(client.get("personas"), U.user_personas(
                        scope["app"].state.services, str(ku["name"])))
            except Exception:                                    # noqa: BLE001
                users_key = True           # fail closed: unknown owner = no extra rights
                owner_user = None
                per = [U.NO_PERSONA]
            if users_key:
                client = {**client, "scopes": [x for x in client["scopes"]
                                               if x not in USERS_KEY_DROPS],
                          "personas": per if per is not None else [U.NO_PERSONA]}
        chat_key, chat_why = False, ""
        if client is None and presented:
            # v0.181.434: a key for the chat with the Owner alone: known on that chat's addresses, refused on
            # every other, and a stranger's where a route checks its own credential
            from . import owner_keys
            held = _keys_from(headers)
            if owner_keys.ours(held) and scope.get("app") is not None:
                chat_key = True
                try:
                    client, chat_why = owner_keys.find(scope["app"].state.services, held)
                except Exception:                                # noqa: BLE001
                    chat_why = "this key could not be checked"   # fail closed
                if client is not None and need and not owner_chat_path(path):
                    chat_why = "this key opens the chat with the Owner and nothing else"
                if client is not None and (not need or chat_why):
                    client = None
                if client is not None:
                    owner_user = client["owner_user"]
                    users_key = bool(owner_user)
        if users_on and path == "/openapi.json":
            need = "admin"             # v0.181.316: the API map, for admins only with users on
        if users_on:
            from . import users as U
            peer_addr = U.known_peer(scope)
            try:
                pinned = U.store(scope["app"]).pinned() if scope.get("app") is not None else []
            except Exception:                                    # noqa: BLE001
                pinned = []
            if not U.host_allowed(headers.get("host"), ua, proxy_trust.public_host(cfg, scope.get("app"))):
                # v0.181.338 (item 29): a name the router does not answer to (DNS rebinding)
                status, body = _deny(421, "this router does not answer to that host name "
                                          "(Access → Users → host name check)", "host_not_allowed")
                await send({"type": "http.response.start", "status": status,
                            "headers": [(b"content-type", b"application/json")]})
                await send({"type": "http.response.body", "body": body})
                return
            if not U.address_allowed(peer_addr, ua, pinned):
                status, body = _deny(403, "this router takes requests from the home network only "
                                          "(Access → Users → address allow-list)"
                                          + ("; the reverse proxy did not say which address this "
                                             "one comes from (X-Forwarded-For)"
                                             if proxy_trust.client_unknown(scope) else ""),
                                     "address_not_allowed")
                await send({"type": "http.response.start", "status": status,
                            "headers": [(b"content-type", b"application/json")]})
                await send({"type": "http.response.body", "body": body})
                return
            if client is not None:
                # the names known clients reach the router by (the host check's would-refuse
                # list): only from allowed addresses, with a key
                U.note_host(headers.get("host"), client.get("client_id") or "")
            if client is None and need == "admin" and scope.get("app") is not None:
                client = _cookie_client(scope, headers)
                if client is not None:
                    presented = True
        corr = correlation(headers, (client or {}).get("client_id") or "")
        if users_key and corr.get("session_id"):
            corr = _own_session_only(scope, client, corr, owner_user)
        # v0.181.371: while users are on, no key is a caller of its own, with only the rights
        # Access → Users gives it (none by default); before, it had more than a user's key
        keyless = users_on and client is None
        if keyless:
            corr = _own_session_only(scope, None, corr)      # it names no bound session
        mode = getattr(ca, "mode", "optional") if ca else "optional"
        protect_admin = users_on or (bool(getattr(ca, "protect_admin", False)) if ca else False)
        unknown = getattr(ca, "unknown_keys", "refuse") if ca else "refuse"
        problem = None
        held = ""                  # v0.181.429: an admin key that is limited to projects
        if need == "admin" and protect_admin:
            held = limited_refusal(client, (scope.get("method") or "GET").upper(), path)
        from .client_keys import activity
        addr = (headers.get("x-forwarded-for", "").split(",")[0].strip()
                or headers.get("x-real-ip", "") or (scope.get("client") or ("", 0))[0] or "")
        if proxy_trust.trusting(scope):
            # a trusted proxy is named, so nobody else's word is taken for an address
            addr = str((scope.get("client") or ("",))[0] or "")
        agent = headers.get("user-agent", "")
        if client is not None and need:
            activity.client_seen(client["client_id"], addr, agent)
        elif client is None and need == "media" and not presented:
            activity.keyless_call(addr, agent)
        lenient = (unknown == "anonymous" and mode == "optional"
                   and need in ("inference", "media"))
        sent = ""
        if need and presented and client is None and getattr(cfg, "clients", None):
            for k in _keys_from(headers)[:1]:
                activity.key_rejected(k, path, addr, agent,
                                      "allowed as anonymous" if lenient else "refused")
                from .client_keys import _looks_like
                sent = _looks_like(k)
        owner_off = ""
        if need and client is not None and scope.get("app") is not None:
            from .owners import key_refused
            try:
                owner_off = key_refused(scope["app"].state.services, client["client_id"], users_on)
            except Exception:                                    # noqa: BLE001
                owner_off = "this key's owner could not be checked"      # fail closed
            if owner_off and path in SLOT_REFRESH:
                owner_off = ""
        lanes_why = ""
        if client is not None and client.get("lanes_key"):
            # v0.181.351: a Windows slot's lanes key only pulls (every other route, and every
            # method but GET, refuses it here, whatever the route checks itself)
            lanes_why, client = _lanes_key(scope, client, path)
        if chat_why and need:
            problem = _deny(403, chat_why, "insufficient_scope")
        elif chat_key and need and client is None:       # switched off or deleted: never as no key at all
            problem = _deny(401, unknown_key_message(sent), "invalid_api_key")
        elif owner_off:
            problem = _deny(403, owner_off, "key_owner_off")
        elif lanes_why:
            problem = _deny(403, lanes_why, "lanes_key")
        elif need and presented and client is None and getattr(cfg, "clients", None) \
                and not lenient:
            # A key that matches nothing is refused — a typo must not silently
            # become "anonymous" (unless the operator chose unknown_keys:
            # anonymous for a rollout). Access -> Clients & Keys lists them.
            # v0.181.135: the message says what kind of key arrived (never the key), so
            # "I did not change the key" can be checked from the error alone: a program
            # that sends a placeholder is not sending the key that was saved in it.
            problem = _deny(401, unknown_key_message(sent), "invalid_api_key")
        elif need == "telemetry":
            # the Foundry Client heart-beats with an operator key (control_api
            # refuses any other source kind from such a key)
            ok = {"telemetry", "orchestration", "admin"} | (
                {"operator"} if path in CLIENT_RELAY_PATHS and not users_key else set())
            if client is None or not (ok & set(client["scopes"])):
                problem = _deny(401 if client is None else 403,
                                "telemetry needs a client key with the telemetry (or "
                                "orchestration) scope", "insufficient_scope")
        elif need == "secrets":
            if client is None or "secrets" not in client["scopes"]:
                problem = _deny(401 if client is None else 403,
                                "secret pulls need a client key with the secrets scope",
                                "insufficient_scope")
        elif need == "orchestration":
            ok = {"orchestration", "admin"} | (
                {"operator"} if (path in CLIENT_RELAY_PATHS or path.startswith(
                    "/v1/foundry/control/actions/")) and not users_key else set())
            if client is None or not (ok & set(client["scopes"])):
                problem = _deny(401 if client is None else 403,
                                "work bindings need a client key with the orchestration "
                                "scope", "insufficient_scope")
        elif need in ("inference", "media"):
            if client is None and mode == "required":
                problem = _deny(401, "this Foundry requires a client key "
                                     "(Authorization: Bearer <key>)", "missing_api_key")
            elif keyless and not (getattr(ua, "keyless_media", False) if need == "media"
                                  else getattr(ua, "keyless_personas", None)):
                problem = _deny(401, "this Foundry has users, so a program needs a client key "
                                     "(Authorization: Bearer <key>; Access → Clients & Keys). "
                                     "What a call without one may use is set under Access → "
                                     "Users", "missing_api_key")
            elif client is not None and need not in client["scopes"] \
                    and OWNER_CHAT not in client["scopes"]:      # (on its own addresses only, above)
                problem = _deny(403, f"client {client['client_id']!r} has no {need} access",
                                "insufficient_scope")
        elif need == "admin" and client is not None and "owner" in client["scopes"]:
            # v0.181.399: an Owner key asks at the Owner door; an admin decides on the page
            problem = _deny(403, "an Owner key opens the Owner tools only, never the admin API",
                            "owner_key")
        elif need == "admin" and protect_admin:
            if client is None and users_on:
                problem = _deny(401, "sign in first (/ui/login)", "login_required")
            elif client is None or "admin" not in client["scopes"]:
                problem = _deny(401 if client is None else 403,
                                "the Foundry admin UI/API needs an admin-scoped client key"
                                + (" or an admin user's session" if users_on else ""),
                                "admin_key_required")
            elif held:
                problem = _deny(403, held, "limited_to_projects")
            elif client.get("via_cookie") and (scope.get("method") or "GET").upper() \
                    not in ("GET", "HEAD", "OPTIONS"):
                from .admin_origin import cross_site
                tok = headers.get("x-foundry-csrf", "")
                why = cross_site(scope.get("method") or "POST", headers,
                                 proxy_trust.own_origin(scope))
                if why or not tok or not hmac.compare_digest(
                        tok.encode(), str(client.get("csrf") or "").encode()):
                    problem = _deny(403, why or "missing or wrong CSRF token (reload the page)",
                                    "csrf")
        if problem is not None:
            status, body = problem
            await send({"type": "http.response.start", "status": status,
                        "headers": [(b"content-type", b"application/json"),
                                    (b"www-authenticate", b"Bearer")]})
            await send({"type": "http.response.body", "body": body})
            return
        info = {**(client or {"client_id": "anonymous", "scopes": [], "personas": []}), **corr,
                "client_addr": addr[:80], "user_agent": agent[:200],
                "peer": str((scope.get("client") or ("",))[0] or "")[:80]}
        if proxy_trust.via_proxy(scope):
            from .request_context import _origin_from
            own, said = proxy_trust.own_origin(scope), {
                **headers, "x-forwarded-proto": proxy_trust.scheme_of(scope)}
            info["origin"] = own or _origin_from(said)
            # the one others may be given: only the Host went through the host name check
            info["origin_shared"] = own or _origin_from({**said, "x-forwarded-host": ""})
        if need == "admin" and protect_admin and limited_admin(client):
            info["held_to_projects"] = True    # held_to()
            if not _own_settings(client, path):
                from .configops import without_logins
                named = "/".join(p.strip() for p in path.split("/") if p.strip())
                send = without_logins(send, ERROR_LINES.get(named.removeprefix("admin/api/"), ()))
        if users_on:
            info["users_on"] = True            # request_context.data_scope
        if keyless:
            from .users import NO_PERSONA
            info["personas"] = list(getattr(ua, "keyless_personas", None) or []) or [NO_PERSONA]
        if users_on and client is not None:
            info["owner_user"] = owner_user     # read once here (agent_guard, request_context)
        if not users_on and path.startswith("/admin"):
            # v0.181.403: the admin key typed again for this one request (usage_stop.the_owner)
            from .usage_stop import PROOF_HEADER, owner_proof
            if headers.get(PROOF_HEADER):
                app = scope.get("app")
                info.update(owner_proof(cfg, headers, getattr(app.state, "services", None) if app is not None else None))
        info.pop("csrf", None)                  # never in the request context or the logs
        token = _client.set(info)
        from .capture import reset_request
        reset_request()
        try:
            await self.app(scope, receive, send)
        finally:
            _client.reset(token)


def _cookie_client(scope, headers: dict) -> Optional[dict]:
    """The signed-in user of the fr_ui cookie as a client, or None (users.py)."""
    from starlette.requests import cookie_parser

    from . import users as U
    raw = headers.get("cookie", "")
    if U.COOKIE not in raw:
        return None
    try:          # the same parser as request.cookies (/auth and the control center)
        tok = U.token_of(cookie_parser(raw), proxy_trust.scheme_of(scope))
    except Exception:                                            # noqa: BLE001
        return None
    if not tok:
        return None
    try:
        s = U.store(scope["app"]).session(tok)
    except Exception:                                            # noqa: BLE001
        return None
    if not s:
        return None
    return {"client_id": f"user:{s['user']}" if not str(s["user"]).startswith("key:")
            else str(s["user"]), "scopes": ["admin"] if s["role"] == "admin" else [],
            "personas": [], "user": s["user"], "role": s["role"], "via_cookie": True,
            "projects": list(s.get("projects") or []), "csrf": s["csrf"]}


# the scopes a key given to a user who is not an admin loses while users are on (v0.181.317).
# v0.181.323: only admin; the orchestration and telemetry routes keep to the user's projects
# (project_limits, v0.181.322), so a user's own enrolled workstation reports and coordinates
USERS_KEY_DROPS = ("admin", "owner")
_BINDING_FIELDS = ("session_id", "project_id", "run_id", "role", "work_task_id",
                   "parent_task_id", "purpose")


def _own_session_only(scope, client, corr: dict, user=None) -> dict:
    """v0.181.320: a key given to a user who is not an admin may name only a bound session of
    that user's own projects (and of the key's own projects, when it has a list). Any other
    session id, bound or not, is dropped with everything its binding adds (its project, role
    and run), so the call is neither counted as that project's nor given that project's
    backends (agent_guard). Whatever the user's key sends, session headers forwarded to a
    backend are kept apart per user (request_context.capture)."""
    try:
        from .owners import owner_of
        svc = scope["app"].state.services
        p = str(corr.get("project_id") or "")
        mine = list((client or {}).get("projects") or [])
        if user and p and owner_of(svc, p) == user and (not mine or p in mine):
            return corr
    except Exception:                                            # noqa: BLE001
        pass                               # fail closed: the binding is not taken
    out = {k: v for k, v in corr.items() if k not in _BINDING_FIELDS}
    if user and corr.get("session_id"):
        # v0.181.338 (D46): the user's own session header, kept apart per user, so each of
        # their unbound sessions counts as one agent (never a binding: nothing else reads it)
        out["session_key"] = f"user:{user}:{corr['session_id']}"[:200]
    return out


def correlation(headers: dict, client_id: str = "") -> dict:
    """Correlation fields for a request: explicit x-foundry-* headers, else the
    client's own session header, plus what a registered work binding adds."""
    corr = {f: headers[h][:120] for h, f in CORRELATION_HEADERS.items() if headers.get(h)}
    if headers.get("x-foundry-priority"):
        # v0.181.118: a request may lower its own queue class (queue_class.py)
        corr["priority"] = headers["x-foundry-priority"][:20]
    if "session_id" not in corr:
        for h in SESSION_FALLBACK_HEADERS:
            if headers.get(h):
                corr["session_id"] = headers[h][:120]
                break
    if corr.get("session_id"):
        from .orchestration import get_registry
        reg = get_registry()
        if reg is not None:
            for k, v in reg.correlation(corr["session_id"], client_id).items():
                corr.setdefault(k, v)
    return corr


def persona_allowed(persona_name: str) -> bool:
    """False when the client is restricted to certain personas and this isn't one."""
    allowed = (_client.get() or {}).get("personas") or []
    if not allowed:
        return True
    base = (persona_name or "").split(":")[0]
    return persona_name in allowed or base in allowed
