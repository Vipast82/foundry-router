"""My account (v0.181.319, Roblox game factory plan phase 4, item 4.5 second part, plan 10.3).

A signed-in user's own page, /ui/account, and its routes under /auth/me. Every route checks
its own credential: the /ui session cookie of a user who signed in with a name and a
password (an admin key's session has no account), and on every write the session's CSRF
header and a same-origin request. Only while users are on.

- GET /auth/me: name, role, Roblox user id, projects, own sessions and own keys.
- POST /auth/me {roblox_user_id}: the Roblox user id (D23).
- POST /auth/me/password {current, new}: the current password is checked with the sign-in
  try limits; every session of the user ends and this browser gets a new one.
- POST /auth/me/sessions/{sid}/end: one of the user's own sessions.
- POST /auth/me/keys {name, scopes}: a client key owned by the user, shown once. Never the
  admin scope, nor telemetry or orchestration (a machine's keys come from enrollment): at
  most inference, media, operator and secrets. A key of a user who is not an admin is
  limited to that user's projects (owners.key_projects, v0.181.317). At most 10 keys.
- POST /auth/me/keys/{name}/rotate and /delete: only the user's own keys.
"""

from __future__ import annotations

import hmac
import time
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

from . import users as U

router = APIRouter()
ACCOUNT_PAGE = Path(__file__).resolve().parent / "ui" / "static" / "account.html"
KEY_SCOPES = ("inference", "media", "operator", "secrets")
MAX_KEYS = 10
MAX_BODY = 8192


class AccountError(U.UserError):
    pass


def _me(request: Request, write: bool = False) -> dict:
    """The caller's own session (a user who signed in with a password), or an error."""
    ua = U._ua(request)
    if not ua.enabled:
        raise AccountError("users are off on this router", "users_off", 409)
    if write:
        from .admin_origin import cross_site
        from .proxy_trust import own_origin
        why = cross_site("POST", {k.lower(): v for k, v in request.headers.items()},
                         own_origin(request))
        if why:
            raise AccountError(why, "csrf", 403)
    s = U.store(request).session(U._token(request))
    if not s:
        raise AccountError("sign in first", "login_required", 401)
    if str(s["user"]).startswith("key:"):
        raise AccountError("a key's session has no account: sign in with your name and "
                           "password", "no_account", 403)
    if write and not hmac.compare_digest((request.headers.get(U.CSRF_HEADER) or "").encode(),
                                         (s["csrf"] or "").encode()):
        raise AccountError("missing or wrong CSRF token", "csrf", 403)
    return s


async def _body(request: Request) -> dict:
    raw = b""
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_BODY:
            raise AccountError("the request is too large", "too_large", 413)
    try:
        b = __import__("json").loads(raw or b"null")
    except ValueError:
        raise AccountError("body must be JSON") from None
    if not isinstance(b, dict):
        raise AccountError("body must be a JSON object")
    return b


def _guard(fn):
    import functools

    @functools.wraps(fn)
    async def wrap(*a, **k):
        try:
            return await fn(*a, **k)
        except U.UserError as e:
            return U._err(e)
    return wrap


def _svc(request: Request):
    return request.app.state.services


def _own_keys(svc, user: str) -> list:
    return [c for c in svc.config_store.config.clients or []
            if str(getattr(c, "owner", "") or "") == user]


def _key_view(c) -> dict:
    return {"name": c.name, "scopes": list(c.scopes or []), "enabled": bool(c.enabled),
            "key_hint": getattr(c, "key_hint", "") or "", "created": getattr(c, "created", "") or "",
            "note": getattr(c, "note", "") or ""}


def _view(request: Request, s: dict) -> dict:
    svc = _svc(request)
    users = U.store(request)
    me = users.get(s["user"]) or {}
    from .owners import user_projects
    projects = None if s["role"] == "admin" else user_projects(svc, s["user"])
    mine = U._th(U._token(request))[:12] if U._token(request) else ""
    sessions = [dict(x, current=(x["id"] == mine)) for x in users.sessions()
                if x["user"] == s["user"]]
    return {"user": s["user"], "role": s["role"],
            "roblox_user_id": me.get("roblox_user_id"),
            "projects": projects,                       # None: every project (an admin)
            "sessions": sessions,
            "keys": [_key_view(c) for c in _own_keys(svc, s["user"])],
            "key_scopes": list(KEY_SCOPES), "max_keys": MAX_KEYS}


# ------------------------------------------------------------------------------- page

@router.get("/ui/account")
async def account_page():
    return FileResponse(ACCOUNT_PAGE, media_type="text/html", headers={
        "Cache-Control": "no-store",
        "Content-Security-Policy": "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                                   "style-src 'self' 'unsafe-inline'; connect-src 'self'; "
                                   "frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
        "X-Content-Type-Options": "nosniff", "Referrer-Policy": "same-origin"})


# ------------------------------------------------------------------------------- reads

@router.get("/auth/me")
@_guard
async def me(request: Request):
    return _view(request, _me(request))


# ------------------------------------------------------------------------------- writes

@router.post("/auth/me")
@_guard
async def save_me(request: Request):
    s = _me(request, write=True)
    b = await _body(request)
    if set(b) - {"roblox_user_id"}:
        raise AccountError("only roblox_user_id is changed here", "bad_field")
    await run_in_threadpool(U.store(request).set_own_rid, s["user"], b.get("roblox_user_id"))
    return _view(request, s)


@router.post("/auth/me/password")
@_guard
async def change_password(request: Request):
    s = _me(request, write=True)
    if not U._secure(request) and not U._ua(request).allow_http_login:
        raise AccountError("change your password over HTTPS", "https_only", 403)
    b = await _body(request)
    new = str(b.get("new") or "")
    if len(new) < U.MIN_PASSWORD:
        raise AccountError(f"a password has at least {U.MIN_PASSWORD} characters", "weak_password")
    users, addr, hours = U.store(request), U.peer(request), U._ua(request).session_hours
    async with U._login_slots():
        try:
            # the sign-in check with its try limits; the session it makes ends with the rest
            await run_in_threadpool(users.login, s["user"], str(b.get("current") or ""), addr, hours)
        except U.UserError as e:
            if e.code == "bad_login":
                U._event(request, "warning", f"{s['user']}: wrong current password from {addr or '?'}")
                raise AccountError("the current password is wrong", "bad_password", 403) from None
            raise
    # only the password, only while still enabled with this role; every session ends
    await run_in_threadpool(users.set_own_password, s["user"], s["role"], new)
    out = await run_in_threadpool(users.new_session_if, s["user"], s["role"], addr, hours, "password")
    U._event(request, "info", f"{s['user']} changed their password (every other session ended)")
    resp = JSONResponse({"ok": True, "csrf": out["csrf"]})
    U._set_cookies(resp, request, out)
    return resp


@router.post("/auth/me/sessions/{sid}/end")
@_guard
async def end_session(request: Request, sid: str):
    s = _me(request, write=True)
    users = U.store(request)
    if not any(x["id"] == sid and x["user"] == s["user"] for x in users.sessions()):
        raise AccountError("no such session of yours", "not_found", 404)
    users.end_session(sid)
    return {"ok": True}


def _clean_scopes(v) -> list:
    scopes = sorted({str(x) for x in (v or ["inference"])})
    bad = [x for x in scopes if x not in KEY_SCOPES]
    if bad:
        raise AccountError(f"a key made here has only {', '.join(KEY_SCOPES)} (not {', '.join(bad)})",
                           "bad_scope")
    if not scopes:
        raise AccountError("pick at least one scope", "bad_scope")
    return scopes


@router.post("/auth/me/keys")
@_guard
async def create_key(request: Request):
    s = _me(request, write=True)
    b = await _body(request)
    from .client_keys import generate_key, hash_key, hint
    from .ui.setup_routes import NAME_RE
    name = str(b.get("name") or "").strip()
    # v0.181.319: a key made here is named <user>.<name> (never another user's, an internal
    # id such as foundry:..., user:... or key:..., nor anonymous)
    if name.startswith(s["user"] + "."):
        name = name[len(s["user"]) + 1:]
    # the part after <user>. has no '.' (never another user's prefix) and no ':'
    if not name or "." in name or ":" in name or not NAME_RE.match(f"{s['user']}.{name}"):
        raise AccountError("name: letters, digits, _ and - (up to 40 with your name in front), "
                           "starting with a letter or digit", "bad_name")
    name = f"{s['user']}.{name}"
    from .client_keys import RETIRED_TEXT, name_retired
    if await run_in_threadpool(name_retired, _svc(request).db, name):
        raise AccountError(f"{name}: {RETIRED_TEXT}", "name_retired", 409)
    scopes = _clean_scopes(b.get("scopes"))
    svc, users = _svc(request), U.store(request)
    key = generate_key()
    entry = {"name": name, "key_hash": hash_key(key), "key_hint": hint(key), "scopes": scopes,
             "owner": s["user"], "note": "made on My account",
             "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}

    def write():
        with users._wlock:              # the owner checks and writes share one lock (316)
            if not users.get(s["user"]):
                raise AccountError("your user was removed", "login_required", 401)
            cfg = svc.config_store.config
            if any(c.name == name for c in cfg.clients or []):
                raise AccountError(f"a key named {name!r} already exists", "exists", 409)
            # v0.181.323: keys made here (named <user>.<name>); a workstation's keys don't count
            if len([c for c in _own_keys(svc, s["user"])
                    if c.name.startswith(s["user"] + ".")]) >= MAX_KEYS:
                raise AccountError(f"at most {MAX_KEYS} keys per user", "too_many", 409)

            def mutate(raw):
                if raw.get("clients") is None:
                    raw["clients"] = []
                if any(c.get("name") == name for c in raw["clients"]):
                    raise AccountError(f"a key named {name!r} already exists", "exists", 409)
                from .client_keys import RETIRED_TEXT, name_retired
                if name_retired(svc.db, name):          # v0.181.339: a delete landed meanwhile
                    raise AccountError(f"{name}: {RETIRED_TEXT}", "name_retired", 409)
                raw["clients"].append(entry)
            svc.config_store.save(mutate)
    await run_in_threadpool(write)
    svc.db.log_event("info", "client_auth",
                     f"client {name} created by {s['user']} on My account (scopes {', '.join(scopes)})")
    if "secrets" in scopes:
        from .secrets_api import new_access_alert
        new_access_alert(svc, name, "created")
    return {"ok": True, "key": key, "client": {k: v for k, v in entry.items() if k != "key_hash"},
            "shown_once": "Copy this key now: Foundry stores only its hash."}


def _own_key_write(request: Request, s: dict, name: str, change) -> None:
    svc, users = _svc(request), U.store(request)
    with users._wlock:
        c = next((c for c in svc.config_store.config.clients or [] if c.name == name), None)
        if c is None or str(getattr(c, "owner", "") or "") != s["user"]:
            raise AccountError("no such key of yours", "not_found", 404)
        svc.config_store.save(change)
    from .ui.setup_routes import end_key_sessions
    end_key_sessions(svc, name)            # a rotated or deleted key signs out at once


@router.post("/auth/me/keys/{name}/rotate")
@_guard
async def rotate_key(request: Request, name: str):
    s = _me(request, write=True)
    from .client_keys import generate_key, hash_key, hint
    key = generate_key()
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    def change(raw):
        for c in raw.get("clients") or []:
            if c.get("name") == name and c.get("owner") == s["user"]:
                c.pop("key", None)
                c.update(key_hash=hash_key(key), key_hint=hint(key), created=now)
    await run_in_threadpool(_own_key_write, request, s, name, change)
    _svc(request).db.log_event("info", "client_auth", f"client {name}: key rotated by {s['user']}")
    return {"ok": True, "key": key, "key_hint": hint(key),
            "shown_once": "Copy this key now: Foundry stores only its hash."}


@router.post("/auth/me/keys/{name}/delete")
@_guard
async def delete_key(request: Request, name: str):
    s = _me(request, write=True)

    def change(raw):
        if any(c.get("name") == name and c.get("owner") == s["user"]
               for c in raw.get("clients") or []):
            from .client_keys import retire_name   # v0.181.339: inside the write
            retire_name(_svc(request).db, name, f"user:{s['user']}")
        raw["clients"] = [c for c in raw.get("clients") or []
                          if not (c.get("name") == name and c.get("owner") == s["user"])]
    await run_in_threadpool(_own_key_write, request, s, name, change)
    _svc(request).db.log_event("info", "client_auth", f"client {name} deleted by {s['user']}")
    return {"ok": True}
