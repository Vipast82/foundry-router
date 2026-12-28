"""Keep other web pages off the operator surfaces (v0.181.294).

`server.cors_origins` (default "*") is for the browser clients of the inference
API (/v1, /api, /mcp, /media). It used to cover every path, /admin/api included,
so with `client_auth.protect_admin` off any page the operator opened could read
the admin API (export?secrets=1) and POST to it (code-checks runs a command).

Now:
- the operator paths (PROTECTED) never get CORS headers, whatever cors_origins
  says, so another origin cannot read their answers;
- a state-changing request to them is refused when the browser says it came from
  another site (Sec-Fetch-Site: cross-site, or an Origin whose host:port is not
  this server's). Scripts and services send no Origin and are not affected.

The control center (/control/api) keeps its own CSRF token and Origin check; this
is the same rule for the rest of the operator API.
"""

from __future__ import annotations

import json
from urllib.parse import urlsplit

from .proxy_trust import own_origin

PROTECTED = ("/admin", "/auth", "/control", "/hooks", "/ui", "/v1/foundry")
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def protected(path: str) -> bool:
    return any(path == p or path.startswith(p + "/") for p in PROTECTED)


def cross_site(method: str, headers: dict, own: str = "") -> str:
    """Why a request to an operator path must be refused, or "" to let it through.
    `headers` is lower-cased name -> value. `own`: the public address the request came in on
    (proxy_trust.own_origin), also this server's when the proxy sent another Host."""
    if method.upper() in SAFE_METHODS:
        return ""
    if headers.get("sec-fetch-site", "").lower() == "cross-site":
        return "cross-site request refused"
    origin = headers.get("origin", "")
    if own and origin.lower() == own:
        return ""
    if origin and origin.lower() != "null":
        netloc = urlsplit(origin).netloc.lower()
        hosts = {h.strip().lower() for h in (headers.get("host", ""),
                                             *headers.get("x-forwarded-host", "").split(","))
                 if h.strip()}
        if netloc not in hosts:
            return f"request from another origin ({netloc or origin}) refused"
    elif origin.lower() == "null":
        return "request from an opaque origin refused"
    return ""


class ScopedCORS:
    """CORS for the inference API only; the operator paths get none, and their
    cross-site writes are refused."""

    def __init__(self, app, origins=None):
        self.app = app
        self.cors = app
        if origins:
            from starlette.middleware.cors import CORSMiddleware
            self.cors = CORSMiddleware(app, allow_origins=list(origins),
                                       allow_credentials=False,
                                       allow_methods=["*"], allow_headers=["*"])

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or not protected(scope.get("path") or ""):
            return await self.cors(scope, receive, send)
        headers = {k.decode("latin-1").lower(): v.decode("latin-1")
                   for k, v in scope.get("headers") or []}
        why = cross_site(scope.get("method") or "GET", headers, own_origin(scope))
        if why:
            body = json.dumps({"error": {"message": why, "type": "forbidden",
                                         "code": "cross_site"}}).encode()
            await send({"type": "http.response.start", "status": 403,
                        "headers": [(b"content-type", b"application/json"),
                                    (b"content-length", str(len(body)).encode())]})
            await send({"type": "http.response.body", "body": body})
            return
        return await self.app(scope, receive, send)
