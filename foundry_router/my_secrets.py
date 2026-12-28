"""My secrets (v0.181.338, Roblox game factory gap audit item 28, plan 10.4).

A user stores and rotates the secrets of their own projects (the secret group named after each
project given to them by name) on My account, so the son can keep his own keys without an admin.
Values are write-only: no route returns one, as on Access → Secrets. Only while users are on;
every route checks its own credential (account._me: the /ui session of a user who signed in with
a password, and on every write its CSRF header and a same-origin request). Never the shared group,
the router's own group (router-only) or another user's project. Value writes go over HTTPS unless
Access → Secrets allows HTTP, as for an admin.

- GET /auth/me/secrets: per own project, its secret entries (name, file, description, set or not,
  when set and by whom, when last pulled). No values.
- PUT /auth/me/secrets/{group}/{name} {value, file?, description?}: set or rotate one value.
- POST /auth/me/secrets/{group}/{name}/clear: take a value away (the entry stays).
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from .account import AccountError, _body, _guard, _me, _svc
from .my_slots import _own_projects
from .proxy_trust import is_https
from .secret_store import (MAX_VALUE, SHARED, SecretStoreError, check_file, check_group,
                           check_name, default_file)

router = APIRouter()
MAX_PER_PROJECT = 200


def _no_store(body, status: int = 200) -> JSONResponse:
    return JSONResponse(body, status_code=status, headers={"Cache-Control": "no-store"})


def _own_group(svc, user: str, group: str) -> str:
    """`group` when it is one of the user's own projects now (read fresh), else an error."""
    from .git_servers import ROUTER_GROUP
    from .lane_keys import is_lane_group
    try:
        g = check_group(group)
    except SecretStoreError:
        raise AccountError("no such project of yours", "not_yours", 404) from None
    if g in (SHARED, ROUTER_GROUP) or is_lane_group(g) or g not in _own_projects(svc, user):
        raise AccountError(f"{g} is not one of your projects", "not_yours", 403)
    return g


def _actor(user: str) -> str:
    return f"user:{user}"


def _secret_error(e: SecretStoreError) -> AccountError:
    # the store's own words are about the store (locked, a value too long, a file taken);
    # they name nothing of another user
    return AccountError(str(e), e.code, e.status)


@router.get("/auth/me/secrets")
@_guard
async def my_secrets(request: Request):
    s = _me(request)
    svc = _svc(request)

    def read():
        own = _own_projects(svc, s["user"])
        mine = set(own)
        rows: dict = {p: [] for p in own}
        for r in svc.secret_store.list():
            g = r.get("group")
            if g in mine and len(rows[g]) < MAX_PER_PROJECT:
                rows[g].append({k: r.get(k) for k in (
                    "name", "file", "description", "set", "set_at", "set_by",
                    "last_pulled_at")})
        st = svc.secret_store.status()
        return {"projects": [{"project": p, "secrets": rows[p]} for p in own],
                "store": st.get("state") if isinstance(st, dict) else str(st),
                "https": is_https(request)
                or bool(svc.config_store.config.secrets.allow_http)}
    return _no_store(await run_in_threadpool(read))


def _need_transport(request: Request) -> None:
    from .secrets_api import _need_transport as need
    try:
        need(request)
    except SecretStoreError as e:
        raise _secret_error(e) from None


@router.put("/auth/me/secrets/{group}/{name}")
@_guard
async def set_my_secret(request: Request, group: str, name: str):
    s = _me(request, write=True)
    svc = _svc(request)
    _need_transport(request)
    b = await _body(request)
    if not isinstance(b, dict):
        raise AccountError("the body must be a JSON object", "invalid_body")
    extra = sorted(set(b) - {"value", "file", "description"})
    if extra:
        raise AccountError(f"unknown field(s): {', '.join(extra)}", "unknown_field")
    user = s["user"]

    def write():
        g = _own_group(svc, user, group)
        v = b.get("value")
        # the value first, so a refused one leaves no new empty entry
        if not isinstance(v, str) or not v.rstrip("\r\n"):
            raise AccountError("value: the secret's text (use Clear to remove a value)",
                               "invalid_value")
        if len(v.rstrip("\r\n").encode("utf-8")) > MAX_VALUE:
            raise AccountError(f"value is over {MAX_VALUE} bytes", "invalid_value")
        store = svc.secret_store
        try:
            n = check_name(name)
            if store.state() != "unlocked":
                raise SecretStoreError("the secret store is locked: an admin unlocks it on "
                                       "Access → Secrets", "locked", 503)
            with store._lock:              # the checks and the write as one step
                rows = store.list()
                mine = {r["name"]: r for r in rows if r.get("group") == g}
                shared = {r["name"]: r for r in rows if r.get("group") == SHARED}
                if n in shared:
                    # a project value of the same name would replace the shared one for the
                    # project's slots and machines: an admin's to decide
                    raise AccountError(f"the name {n} is taken: pick another name",
                                       "name_taken", 409)
                if n not in mine and len(mine) >= MAX_PER_PROJECT:
                    raise AccountError(f"{g} has {MAX_PER_PROJECT} secrets already",
                                       "too_many", 409)
                cur = mine.get(n) or {"file": "", "description": ""}
                f = str(b.get("file") or cur["file"] or "")
                f = check_file(f) if f else default_file(n)
                taken = [r for r in list(mine.values()) + list(shared.values())
                         if r["file"] == f and not (r["group"] == g and r["name"] == n)]
                if taken:                      # only a secret of the project itself is named
                    by = f" by {taken[0]['name']}" if taken[0]["group"] == g else ""
                    raise AccountError(f"the file {f} is already used{by}: pick "
                                       "another file name", "file_taken", 409)
                desc = b.get("description")
                if n not in mine or b.get("file") or desc is not None:
                    store.define(g, n, f, str(desc if desc is not None else cur["description"]))
                m = store.set_value(g, n, v, _actor(user))
        except SecretStoreError as e:
            raise _secret_error(e) from None
        return {k: m.get(k) for k in ("name", "file", "description", "set", "set_at")}
    out = await run_in_threadpool(write)
    svc.db.log_event("info", "secrets", f"secret {group}/{name} set by user {user} "
                                        "(My account)")
    return _no_store({"group": group, **out})


@router.post("/auth/me/secrets/{group}/{name}/clear")
@_guard
async def clear_my_secret(request: Request, group: str, name: str):
    s = _me(request, write=True)
    svc = _svc(request)
    user = s["user"]

    def clear():
        g = _own_group(svc, user, group)
        try:
            m = svc.secret_store.clear(g, check_name(name), _actor(user))
        except SecretStoreError as e:
            raise _secret_error(e) from None
        return {k: m.get(k) for k in ("name", "file", "description", "set", "set_at")}
    out = await run_in_threadpool(clear)
    svc.db.log_event("info", "secrets", f"secret {group}/{name} cleared by user {user} "
                                        "(My account)")
    return _no_store({"group": group, **out})
