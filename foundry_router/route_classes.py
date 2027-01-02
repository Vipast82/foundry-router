"""Every router route, classified (Roblox game factory plan 10.4, phase 4 item 4.3, v0.181.316).

A route is one of:

- `admin`: needs an admin-scoped key or an admin user's session (client_auth.scope_for gives
  "admin": everything under /admin). The data filters (4.4) let a non-admin user reach some of
  these for their own projects; until then they are admin only.
- `key:<scope>`: needs a client key with that scope (inference, media, orchestration,
  telemetry, secrets), as client_auth.scope_for says.
- `own`: the route checks its own credential (listed here with what it checks).
- `open`: nothing to protect: liveness probes and the static page shells (no data; their
  data comes from /admin/api or /control/api).

tests/test_route_classes_v316.py lists every route of the app and fails on one that is not
classified, so a new endpoint can never ship open by accident.
"""

from __future__ import annotations

from typing import Optional

# open: no credential and no data
OPEN = {
    "/": "liveness probe",
    "/health": "liveness probe",
    "/api/version": "the version (Ollama clients ask before anything else)",
    "/openapi.json": "the API description (no data; admin only while users are on)",
    "/.well-known/agent-card.json": "the A2A agent card (no data)",
    "/.well-known/agent.json": "the A2A agent card, old name (no data)",
    "/ui": "the page shell (data from /admin/api)",
    "/ui/automation": "the page shell (data from /admin/api)",
    "/ui/control": "the control center shell (data from /control/api)",
    "/ui/setup": "the page shell (data from /admin/api)",
    "/ui/login": "the sign-in page",
    "/ui/account": "the My account shell (data from /auth/me)",
    "/ui/newgame": "the New Roblox game shell (data from /control/api/newgame)",
    # v0.181.357 (R1): what the router's release source is (URLs, the same for everyone; the read
    # account only over TLS with a key)
    "/v1/foundry/release-source": "the release source in effect (the read account only over TLS "
                                  "with a key; releases.py)",
    "/ui/kit.css": "a static file", "/ui/kit.js": "a static file", "/ui/forge.css": "a static file",
    "/ui/update.js": "a static file", "/ui/stopbox.js": "a static file",
    "/ui/owner_watch.js": "a static file", "/ui/owner_compare.js": "a static file",
    "/ui/owner_acts.js": "a static file",
    "/ui/owner_jobs.js": "a static file",
    "/ui/dash.css": "a static file", "/ui/dash.js": "a static file",
    "/ui/dash_looks.js": "a static file", "/ui/styles.css": "a static file",
    "/ui/dash_deep.js": "a static file",
    "/ui/look.js": "a static file, with the names of the style the router shows (from fixed lists)",
    "/ui/fonts/{name}": "a static file: one of the fonts and licences named in ui/routes.py",
}

# own: the route checks its own credential. EXACT route paths, so a new route next to one
# of them is not classified until somebody looks at it.
OWN = {
    "/auth/login": "the password or an admin key, the try limits (users.py)",
    "/auth/logout": "the session and its CSRF token (users.py)",
    "/auth/session": "the session cookie (users.py)",
    "/auth/me": "the session cookie of a password sign-in, CSRF on writes (account.py)",
    "/auth/me/password": "the session, its CSRF token and the current password (account.py)",
    "/auth/me/sessions/{sid}/end": "the session and its CSRF token; own sessions only (account.py)",
    "/auth/me/access": "the session of a password sign-in; what was given to the user themself (my_access.py)",
    "/auth/me/claude/{step}": "the session and its CSRF token; a connection that belongs to them "
                              "only (my_access.py)",
    "/auth/me/keys": "the session and its CSRF token (account.py)",
    "/auth/me/keys/{name}/rotate": "the session and its CSRF token; own keys only (account.py)",
    "/auth/me/keys/{name}/delete": "the session and its CSRF token; own keys only (account.py)",
    "/auth/me/machines": "the session and its CSRF token; own projects only (my_machines.py)",
    "/auth/me/machines/{name}/code": "the session and its CSRF token; own machines only "
                                     "(my_machines.py)",
    "/auth/me/machines/{name}/revoke": "the session and its CSRF token; own machines only "
                                       "(my_machines.py)",
    "/auth/me/machines/{name}/remove": "the session and its CSRF token; own machines only "
                                       "(my_machines.py)",
    "/auth/me/slots": "the session of a password sign-in; own projects only (my_slots.py)",
    "/auth/me/slots/{name}/code": "the session and its CSRF token; a slot host of the user's own (my_slots.py)",
    "/auth/me/slots/{name}/remove": "the session and its CSRF token; a slot host of the user's own (my_slots.py)",
    "/auth/me/slots/{name}/assign": "the session and its CSRF token; own slots and projects only "
                                    "(my_slots.py)",
    "/auth/me/slots/{name}/studio-password": "the session and its CSRF token; a Windows slot "
                                             "of an own project whose current sign-in and "
                                             "Studio password are this user's (my_slots.py, "
                                             "v0.181.348)",
    "/auth/me/agents": "the session and its CSRF token; own projects and agent rows only "
                       "(my_slots.py)",
    "/auth/me/secrets": "the session of a password sign-in; own projects' groups only, no "
                        "values (my_secrets.py)",
    "/auth/me/secrets/{group}/{name}": "the session and its CSRF token; own projects' groups "
                                       "only, values write-only (my_secrets.py)",
    "/auth/me/secrets/{group}/{name}/clear": "the session and its CSRF token; own projects' "
                                             "groups only (my_secrets.py)",
    "/auth/me/usage": "the session of a password sign-in; own projects and keys only, the "
                      "shared status as ok or tight (my_usage.py)",
    "/auth/me/requests": "the session of a password sign-in; calls of the user's own keys only "
                         "(my_usage.py)",
    "/control/api/login": "an operator key (control_api.login)",
    "/hooks/alert-answer": "the one-time code of a button in an alert, on the home network only "
                           "(alert_buttons.py)",
    "/hooks/media-gen": "the HMAC signature with the secret set on the Media page",
    "/media/a/{token}": "the signed, expiring link token in the path (tool_media.py)",
    "/media/a/{token}/view": "the signed, expiring link token in the path (tool_media.py)",
    "/v1/foundry/enroll": "the one-time enrollment code (machines.py)",
    "/v1/foundry/git-server/enroll": "the one-time enrolment code and its try limits "
                                     "(git_servers.py)",
    "/v1/foundry/git-server/status": "the git server's own report token, hashed and compared "
                                     "in constant time (git_servers.py)",
}
# own by prefix: only where a test checks every route under it
OWN_PREFIX = {
    "/control/api/": "the control center's own session (an operator key's sign-in, or an "
                     "admin user's session) and its CSRF token: control_api._op, and "
                     "_op(request, mutate=True) on every write (tests/test_route_classes_v316)",
}
# Foundry-MCP (facade/mcp_aggregator.py) is mounted at its configured base path when it is on;
# it checks its own token (mcp_aggregator.token). The Owner door below it ({base}/owner,
# v0.181.382) never takes that token: owner_door.caller wants an Owner key (scope owner)
MCP_WHY = "Foundry-MCP's own token (mcp_aggregator.token)"


def classify(path: str, mcp_base: str = "/mcp") -> Optional[str]:
    """The class of a route path (a template like /admin/api/x/{id} is fine), or None when
    it is not classified (the test fails on that). `mcp_base`: Foundry-MCP's base path."""
    from .client_auth import scope_for
    probe = path.replace("{", "x").replace("}", "x")
    need = scope_for(probe)
    if need == "admin":
        return "admin"
    if need:
        return "key:" + need
    if path in OPEN:
        return "open"
    if path in OWN:
        return "own"
    if any(path.startswith(p) for p in OWN_PREFIX):
        return "own"
    base = (mcp_base or "/mcp").rstrip("/") or "/mcp"
    if path == base or path.startswith(base + "/"):
        return "own"
    return None


def table(app) -> list:
    from starlette.routing import WebSocketRoute
    """[(path, methods, class)] for every route of the app. A websocket route is never
    classified: the client-auth middleware does not look at websockets."""
    try:
        base = app.state.services.config_store.config.mcp_aggregator.base_path
    except Exception:                                            # noqa: BLE001
        base = "/mcp"
    out = []
    for r in app.routes:
        path = getattr(r, "path", None) or getattr(r, "path_format", "") or ""
        methods = sorted(getattr(r, "methods", None) or ["*"])
        ws = isinstance(r, WebSocketRoute)
        out.append((path, methods, None if ws else classify(path, base)))
    return out
