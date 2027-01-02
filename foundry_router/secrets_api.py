"""Central secret store API (secret_store.py).

  pull   GET  /v1/foundry/secrets/bundle?project=&slot=   (client key, `secrets` scope)
         The secret values this key may read, plus the slot's non-secret settings
         from the project's deployed revision (`slots.<id>`). ETag / If-None-Match
         gives 304 when nothing changed, so a slot can pull at every gate run.
         Groups a key reads: `shared`, plus `project` when it is in the key's
         `projects` (a key with no projects reads `shared` only). `secret_names`
         and `slots` on the key narrow it further. Every pull is audited, refusals
         too. Values are never logged.

  admin  /admin/api/secrets...                            (the web UI, Access → Secrets)
         Metadata, set / rotate / clear / delete, passphrase (set, unlock, lock,
         change), settings, pull log. No route returns a value.

Transport (Victor 2026-10-31): `secrets.allow_http` off = pulls, value writes and
passphrase entry only over the HTTPS listener (`secrets.https_enabled`) or a trusted
reverse proxy that says https (proxy_trust.py).
The admin key is optional (`client_auth.protect_admin`). While it is off, the
page shows a warning, and new secret access raises an alert
(`secrets.alert_on_new_access`).
"""

from __future__ import annotations

import hashlib
import json

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from . import client_auth, proxy_trust
from .secret_store import SHARED, GROUP_RE, SecretStoreError, check_group

router = APIRouter()
A = "/admin/api/secrets"


def _svc(request: Request):
    return request.app.state.services


def _store(request: Request):
    return _svc(request).secret_store


def _cfg(request: Request):
    return _svc(request).config_store.config


def _err(e: SecretStoreError) -> JSONResponse:
    return JSONResponse({"error": {"message": str(e), "code": e.code}}, status_code=e.status,
                        headers={"Cache-Control": "no-store"})


def _transport(request: Request) -> str:
    return proxy_trust.scheme_of(request)


def _need_transport(request: Request) -> None:
    """Value traffic (pulls, value writes, passphrases) over plain HTTP only when allowed."""
    sec = _cfg(request).secrets
    if _transport(request) == "http" and not sec.allow_http:
        where = (f"the HTTPS port {sec.https_port}" if sec.https_enabled
                 else "HTTPS (turn the HTTPS listener on first)")
        pub = proxy_trust.public_url(_cfg(request), request.app)
        if pub and not request.url.path.startswith("/v1/"):       # a machine keeps to the port
            where = f"{pub} or the HTTPS port {sec.https_port}" if sec.https_enabled else pub
        elif pub and not sec.https_enabled:
            where = pub                                  # that port is off
        raise SecretStoreError(f"this router serves secrets only over HTTPS: use {where}",
                               "https_only", 403)


def _actor() -> str:
    c = client_auth.current()
    return str(c.get("client_id") or "anonymous")


async def _body(request: Request) -> dict:
    try:
        b = await request.json()
    except Exception:                                            # noqa: BLE001
        raise SecretStoreError("the body must be JSON", "invalid_body")
    if not isinstance(b, dict):
        raise SecretStoreError("the body must be a JSON object", "invalid_body")
    return b


def _alert(request: Request, key: str, kind: str, severity: str, title: str, detail: str,
           project: str = "") -> None:
    try:
        _svc(request).control.raise_alert(key, kind, severity, title, detail,
                                          {"project_id": project} if project else {})
    except Exception:                                            # noqa: BLE001
        pass


def _resolve(request: Request, key: str, why: str) -> None:
    try:
        _svc(request).control._resolve(key, why)
    except Exception:                                            # noqa: BLE001
        pass


def _guard(fn):
    import functools

    @functools.wraps(fn)
    async def wrap(*a, **k):
        try:
            return await fn(*a, **k)
        except SecretStoreError as e:
            return _err(e)
    return wrap


# ----------------------------------------------------------------------------- pull

def slot_settings(svc, project: str, slot: str) -> dict:
    """The slot's settings in the project's deployed revision ({} when none)."""
    if not (project and slot):
        return {}
    try:
        dep = svc.automation.deployed(project)
    except Exception:                                            # noqa: BLE001
        return {}
    slots = (((dep or {}).get("doc") or {}).get("settings") or {}).get("slots") or {}
    s = slots.get(slot) if isinstance(slots, dict) else None
    return dict(s) if isinstance(s, dict) else {}


def _etag(served: list[dict], config: dict) -> str:
    h = hashlib.sha256(json.dumps({"s": [[s["group"], s["name"], s["file"], s["set_at"],
                                          hashlib.sha256(s["value"].encode()).hexdigest()]
                                         for s in served], "c": config},
                                  sort_keys=True, default=str).encode()).hexdigest()[:24]
    return f'"{h}"'


@router.get("/v1/foundry/secrets/bundle")
async def pull_bundle(request: Request, project: str = "", slot: str = ""):
    svc = _svc(request)
    store = svc.secret_store
    c = client_auth.current()
    who = str(c.get("client_id") or "anonymous")
    addr = str(c.get("client_addr") or "")
    agent = str(c.get("user_agent") or "")
    tr = _transport(request)
    via = "own" if proxy_trust.own_tls(request) else "proxy" if proxy_trust.said_https(request) else ""
    project, slot = str(project or "").strip(), str(slot or "").strip()

    def refuse(e: SecretStoreError):
        store.record_pull(who, addr, agent, tr, project, slot, [], "refused", f"{e.code}: {e}",
                          via)
        return _err(e)

    try:
        _need_transport(request)
        if project and not GROUP_RE.match(project):
            raise SecretStoreError("project: a project id", "invalid_project")
        from .git_servers import ROUTER_GROUP
        if project == ROUTER_GROUP:
            # v0.181.332: the router's own secrets (a git server's admin token): no key
            raise SecretStoreError(f"no key may read {project!r}", "forbidden", 403)
        allowed = c.get("projects") or []
        from .owners import key_projects
        limited = key_projects(svc, who, list(allowed))     # v0.181.317: a user's key
        if limited is not None:
            allowed = limited
            if not project:
                raise SecretStoreError("a key of a user reads only its projects' groups: "
                                       "name the project", "forbidden", 403)
            from .lane_keys import is_lane_group
            if is_lane_group(project) or project == SHARED:
                # v0.181.321: a slot's own model keys come only through its slot, never as
                # a project a user might have named after the group
                raise SecretStoreError(f"this key may not read {project!r}", "forbidden", 403)
        if project and project not in allowed:
            raise SecretStoreError(f"this key may not read project {project!r}", "forbidden", 403)
        slots = c.get("slots") or []
        if slots and slot not in slots:
            raise SecretStoreError(f"this key may not read slot {slot or '(none)'!r}",
                                   "forbidden", 403)
    except SecretStoreError as e:
        return refuse(e)
    groups = [SHARED] + ([project] if project and project != SHARED else [])
    if limited is not None:          # a user never reaches the shared group (plan 10.3)
        groups = [g for g in groups if g != SHARED]
    config = slot_settings(svc, project, slot)
    names = list(c.get("secret_names") or [])
    wanted = [str(n) for n in (config.get("secrets") or []) if isinstance(n, str)]
    if wanted:                       # the slot's own list narrows what its key may read
        names = [n for n in names if n in wanted] if names else wanted
    try:
        served = store.bundle(groups, names or None) if (names or not wanted) else []
        # Distributed Foundry phase b (lane_keys.py): a slot's own model keys, group
        # lane-<slot>, only for a key whose `slots` list names that slot explicitly
        lane_ok = slot and slot in slots
        if lane_ok and limited is not None:
            # a user's key: only a slot of one of the user's projects (v0.181.317)
            m = svc.machines.get(slot) if getattr(svc, "machines", None) else None
            lane_ok = bool(m) and (m.get("project") or "") in allowed
        if lane_ok:
            from .lane_keys import LaneKeyError, lane_group
            try:
                lane = store.bundle([lane_group(slot)])
            except LaneKeyError:
                lane = []
            if lane:
                have = {x["name"] for x in lane}
                served = sorted([x for x in served if x["name"] not in have] + lane,
                                key=lambda x: x["name"])
    except SecretStoreError as e:
        if e.code != "uninitialized":
            if e.status == 503:
                _alert(request, "secrets_locked", "secrets_locked", "high",
                       "Secret store is locked: slots can't pull their keys",
                       f"{who} tried to pull its secrets ({project or 'shared'}"
                       f"{'/' + slot if slot else ''}) at {addr or 'an unknown address'}, but "
                       "the store is locked (the router restarted). Unlock it on Access → "
                       "Secrets. Slots keep the files they pulled last until then.", project)
            store.record_pull(who, addr, agent, tr, project, slot, [], "locked", e.code, via)
            return _err(e)
        # no passphrase was ever set, so there are no values: the slot still gets its settings
        # (a LOCKED store answers 503 above, so slots keep their files)
        served = []
    etag = _etag(served, config)
    first = not store.has_pulled(who)
    if (request.headers.get("if-none-match") or "").strip() == etag:
        store.record_pull(who, addr, agent, tr, project, slot, served, "unchanged", via=via)
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "no-store"})
    store.record_pull(who, addr, agent, tr, project, slot, served, "ok", via=via)
    if first and _cfg(request).secrets.alert_on_new_access:
        _alert(request, f"secrets_first_pull:{who}", "secrets_access", "info",
               f"{who} pulled secrets for the first time",
               f"From {addr or 'an unknown address'} over {tr.upper()}: "
               f"{', '.join(s['group'] + '/' + s['name'] for s in served) or 'no values'}. "
               "If you don't know this key, disable it on Access → Clients & Keys.", project)
    body = {"project": project, "slot": slot, "transport": tr,
            "secrets": [{"name": s["name"], "file": s["file"], "value": s["value"],
                         "set_at": s["set_at"]} for s in served],
            "config": config, "etag": etag}
    return JSONResponse(body, headers={"ETag": etag, "Cache-Control": "no-store"})


# ----------------------------------------------------------------------------- admin

def _keys_view(cfg) -> list[dict]:
    return [{"name": c.name, "enabled": c.enabled, "projects": list(c.projects or []),
             "secret_names": list(getattr(c, "secret_names", None) or []),
             "slots": list(getattr(c, "slots", None) or []), "note": c.note}
            for c in cfg.clients if "secrets" in (c.scopes or [])]


def readers(keys: list[dict], group: str, name: str) -> list[str]:
    """Names of the enabled keys that can read group/name."""
    out = []
    from .git_servers import ROUTER_GROUP
    from .lane_keys import GROUP_PREFIX, is_lane_group
    if group == ROUTER_GROUP:
        return out                               # the router's own: no key reads it
    for k in keys:
        if not k["enabled"]:
            continue
        if is_lane_group(group):                 # a slot's lane keys: that slot's own key only
            if group[len(GROUP_PREFIX):] in [str(x).lower() for x in k.get("slots") or []]:
                out.append(k["name"])
            continue
        if group != SHARED and group not in k["projects"]:
            continue
        if k["secret_names"] and name not in k["secret_names"]:
            continue
        out.append(k["name"])
    return out


def _projects(svc) -> list[str]:
    try:
        ps = [p if isinstance(p, str) else p.get("project") or p.get("id")
              for p in svc.automation.projects()]
    except Exception:                                            # noqa: BLE001
        ps = []
    return sorted({str(p) for p in ps if p and GROUP_RE.match(str(p)) and p != "router"})


@router.get(A)
@_guard
async def overview(request: Request):
    svc = _svc(request)
    cfg = _cfg(request)
    store = svc.secret_store
    keys = _keys_view(cfg)
    items = store.list()
    for s in items:
        s["readers"] = readers(keys, s["group"], s["name"])
    tls = getattr(request.app.state, "tls", None)
    if not tls and cfg.secrets.https_enabled:
        from .config import data_dir
        from .tls import fingerprint, paths
        tls = {"port": cfg.secrets.https_port, "fingerprint": fingerprint(paths(data_dir())[0]),
               "listening": False}
    elif tls:
        tls = {**tls, "listening": True}
    return JSONResponse({
        "status": store.status(), "settings": cfg.secrets.model_dump(),
        "secrets": items, "keys": keys,
        "groups": [SHARED] + [p for p in sorted(set(_projects(svc)) | set(store.groups()))
                              if p != SHARED],
        "protect_admin": bool(cfg.client_auth.protect_admin),
        "transport": _transport(request), "tls": tls, "proxy": _proxy_view(request)},
        headers={"Cache-Control": "no-store"})


def _proxy_view(request: Request) -> dict:
    """What an admin needs to fill in the trusted proxy: where this request came from."""
    from .users import peer
    cfg, app = _cfg(request), request.app
    socket = proxy_trust.socket_peer(request)
    hidden = proxy_trust.server_rewrote(request)
    return {"socket_address": "" if hidden else socket, "client_address": peer(request),
            "hidden": hidden,
            "via": proxy_trust.via_proxy(request),
            "client_unknown": proxy_trust.client_unknown(request),
            "forwarded": proxy_trust.has_forwarding(request),
            "public": proxy_trust.public_url(cfg, app),
            "docker_gateways": list(proxy_trust.docker_gateways()),
            "unsure_gateways": list(proxy_trust.unsure_gateways()),
            "socket_is_gateway": bool(proxy_trust.gateway_of(socket)),
            "restart_needed": bool(cfg.secrets.trusted_proxies
                                   and proxy_trust.rewritten_by_server(app))}


@router.post(A + "/init")
@_guard
async def init(request: Request):
    _need_transport(request)
    b = await _body(request)
    st = _store(request).initialize(b.get("passphrase"), _actor())
    _svc(request).db.log_event("info", "secrets", f"secret store passphrase set by {_actor()}")
    return st


@router.post(A + "/unlock")
@_guard
async def unlock(request: Request):
    _need_transport(request)
    b = await _body(request)
    try:
        st = _store(request).unlock(b.get("passphrase"))
    except SecretStoreError as e:
        if e.code == "wrong_passphrase":
            _svc(request).db.log_event("warning", "secrets",
                                       f"wrong secret store passphrase from {_actor()}")
        raise
    _resolve(request, "secrets_locked", "secret store unlocked")
    _svc(request).db.log_event("info", "secrets", f"secret store unlocked by {_actor()}")
    return st


@router.post(A + "/lock")
@_guard
async def lock(request: Request):
    _svc(request).db.log_event("info", "secrets", f"secret store locked by {_actor()}")
    return _store(request).lock()


@router.post(A + "/passphrase")
@_guard
async def change_passphrase(request: Request):
    _need_transport(request)
    b = await _body(request)
    st = _store(request).change_passphrase(b.get("old"), b.get("new"), _actor())
    _svc(request).db.log_event("info", "secrets", f"secret store passphrase changed by {_actor()}")
    return st


def _not_router_made(group, name) -> None:
    """v0.181.362: the read-only release account's token is made and checked by the router. A
    value set by hand would go to the machines as that token. Group and name as the store reads
    them (it strips them; another case is refused there). Clear and Delete stay allowed."""
    from .git_servers import ROUTER_GROUP
    from .release_read import SECRET
    if str(group or "").strip() == ROUTER_GROUP and str(name or "").strip() == SECRET:
        raise SecretStoreError("the router makes this token: Fleet → Setup → Releases → "
                               "Read-only account", "router_made", 409)


def _backup_password(request, group, name, sets: bool = False):
    """v0.181.434: the nightly backups' passwords are changed on their own card, where the old one is kept for the files
    it opens and the paper is asked for again. True when this is the password itself: setting it here does the same."""
    from . import nightly as N
    group, name = str(group or "").strip(), str(name or "").strip()
    if group != N.ROUTER_GROUP or not name.startswith((N.PASSWORD, N.SHARE_PASSWORD)):
        return False
    if sets and name == N.PASSWORD:
        return True
    svc = _svc(request)
    if sets:
        raise SecretStoreError("this one is set on Logs → Data, Nightly backups", "router_made", 409)
    if name.startswith(N.PASSWORD) and (N.conf(svc).enabled or N.state(svc).get("files")):
        raise SecretStoreError("stored backups open with this password only, so it stays. Change it on Logs → Data, Nightly backups",
                               "router_made", 409)
    return False


@router.post(A + "/define")
@_guard
async def define(request: Request):
    """{group, name, file?, description?}: add an entry (no value) or edit its file/description."""
    b = await _body(request)
    _not_router_made(b.get("group"), b.get("name"))
    return _store(request).define(str(b.get("group") or ""), str(b.get("name") or ""),
                                  str(b.get("file") or ""), str(b.get("description") or ""))


@router.put(A + "/{group}/{name}")
@_guard
async def set_value(request: Request, group: str, name: str):
    """{value, file?, description?}: set or rotate. The value is in the body, never the URL,
    and is never echoed back."""
    _need_transport(request)
    _not_router_made(group, name)
    b = await _body(request)
    if _backup_password(request, group, name, sets=True):
        from . import nightly_api
        return await nightly_api.password_of_the_store(request, b.get("value"))
    store = _store(request)
    if b.get("file") or b.get("description"):
        try:
            cur = store.meta(check_group(group), name)
        except SecretStoreError:
            cur = {"file": "", "description": ""}
        store.define(group, name, str(b.get("file") or cur["file"]),
                     str(b.get("description") if b.get("description") is not None
                         else cur["description"]))
    m = store.set_value(group, name, b.get("value"), _actor())
    _svc(request).db.log_event("info", "secrets", f"secret {group}/{name} set by {_actor()}")
    return m


@router.post(A + "/{group}/{name}/clear")
@_guard
async def clear(request: Request, group: str, name: str):
    _backup_password(request, group, name)
    m = _store(request).clear(group, name, _actor())
    _svc(request).db.log_event("info", "secrets", f"secret {group}/{name} cleared by {_actor()}")
    return m


@router.delete(A + "/{group}/{name}")
@_guard
async def delete(request: Request, group: str, name: str):
    _backup_password(request, group, name)
    _store(request).delete(group, name)
    _svc(request).db.log_event("info", "secrets", f"secret {group}/{name} deleted by {_actor()}")
    return {"ok": True}


@router.get(A + "/pulls")
@_guard
async def pulls(request: Request, limit: int = 100, client: str = "", project: str = ""):
    return {"pulls": _store(request).pulls(limit, client, project)}


SETTINGS = {"allow_http": bool, "https_enabled": bool, "https_port": int,
            "pull_log_days": int, "alert_on_new_access": bool,
            "trusted_proxies": list, "public_url": str}


def _proxy_settings(request: Request, b: dict) -> dict:
    """The trusted proxy and the public address of a settings save, checked."""
    out = {}
    try:
        if "public_url" in b:
            out["public_url"] = proxy_trust.parse_public_url(b["public_url"])
        if "trusted_proxies" in b:
            v = out["trusted_proxies"] = proxy_trust.parse_proxies(b["trusted_proxies"])
            g = proxy_trust.gateway_in(v)
            if g:
                raise ValueError(proxy_trust.gateway_refusal(g))
    except ValueError as e:
        raise SecretStoreError(str(e), "invalid_setting")
    return out


def _proxy_lockout(request: Request, cfg, sec) -> None:
    """Refuse a trusted proxy or public address that would shut out the admin who saves it."""
    from . import users as U
    ua, new = cfg.users_auth, cfg.model_copy(update={"secrets": sec})
    why = U.lockout(request, new)
    if why:
        raise SecretStoreError(f"{why}, or save this on the router's own address",
                               "own_address", 409)
    if ua.enabled and not ua.allow_http_login and proxy_trust.networks(cfg) \
            and not proxy_trust.networks(new) and not U._tls_running(request):
        raise SecretStoreError("without a trusted proxy nobody could sign in: signing in over HTTP "
                               "is off and the router's own HTTPS listener is not running. Turn the "
                               "listener on and restart the router first", "https_needed", 409)


def _last_pulled(request: Request, cfg, way: str) -> str:
    """The enabled keys whose newest pull came this way (SecretStore.pullers), for a sentence."""
    keys = {c.name for c in cfg.clients or [] if c.enabled}
    late = [n for n in _store(request).pullers(way) if n in keys]
    return ", ".join(late[:5]) + (f" and {len(late) - 5} more" if len(late) > 5 else "")


def _listener_users(request: Request, cfg, sec, confirmed: bool) -> None:
    """Refuse to switch the router's own HTTPS listener off, or to move its port, under machines that
    read their secrets there, until an admin confirms it. Such a machine is set up on that address
    (most with its fingerprint) and does not find another by itself. The same when this page itself
    came in there: it is open on that port, or the reverse proxy calls it."""
    cur = cfg.secrets
    if confirmed or not cur.https_enabled or (sec.https_enabled and sec.https_port == cur.https_port):
        return
    late, here = _last_pulled(request, cfg, "own"), proxy_trust.own_tls(request)
    if here and proxy_trust.via_proxy(request):
        raise SecretStoreError(
            f"This page came in through your reverse proxy, which calls the router's own HTTPS port "
            f"{cur.https_port}: your DNS name would stop working for browsers and machines. Let the "
            f"proxy call {_other_port(cfg, sec)} first, or save this again with a confirmation",
            "machines_on_listener", 409)
    if here and not late:
        raise SecretStoreError(f"This page is open on the router's own HTTPS port {cur.https_port} and "
                               f"would not open there again. The router's other address is "
                               f"{_other_port(cfg, sec)}. Save this again with a confirmation",
                               "machines_on_listener", 409)
    if late:
        new = cfg.model_copy(update={"secrets": sec})
        to = f"port {sec.https_port}" if sec.https_enabled else \
            proxy_trust.public_url(new, request.app) or "another address of this router"
        raise SecretStoreError(f"{late} last read secrets over the router's own HTTPS port "
                               f"{cur.https_port} and would be cut off. Move those machines to {to} "
                               "first (run their installer again with that address; when it is your "
                               "reverse proxy that calls this port, change the proxy), or save this "
                               "again with a confirmation", "machines_on_listener", 409)


def _other_port(cfg, sec) -> str:
    """What the reverse proxy, or this page, uses instead of the listener's port of now."""
    return f"port {sec.https_port} (after the restart)" if sec.https_enabled else \
        f"the router's plain port {cfg.server.port}"


def _sign_in_way(request: Request, cfg, sec) -> None:
    """Refuse to switch the listener off while it is the only way to sign in. Without it a page
    through the trusted proxy must do, and this request must be one that does not use the
    listener's port itself: that proves it works."""
    ua = cfg.users_auth
    if not ua.enabled or ua.allow_http_login or not cfg.secrets.https_enabled or sec.https_enabled:
        return
    seen = proxy_trust.seen_as(request, cfg.model_copy(update={"secrets": sec}))
    if seen["via"] and seen["https"] and proxy_trust.said_https(request) \
            and not proxy_trust.own_tls(request):
        return
    raise SecretStoreError("nobody could sign in any more: users are on and signing in over HTTP is "
                           "off, so this router needs HTTPS. Allow sign-in over HTTP first (Access → "
                           "Users), or save this on a page opened through a trusted reverse proxy "
                           f"that calls the router's plain port {cfg.server.port}", "https_needed", 409)


def _https_way(request: Request, cfg, sec) -> None:
    """Refuse a save after which plain HTTP is refused and nothing serves HTTPS. Without the
    router's own listener the public address must do, and this request must come through it: that
    proves it works. A key that still reads its secrets over plain HTTP would be cut off."""
    if sec.allow_http or sec.https_enabled:
        return
    cur, new = cfg.secrets, cfg.model_copy(update={"secrets": sec})
    pub = proxy_trust.public_url(new, request.app)
    if not pub:
        raise SecretStoreError("turn the HTTPS listener on before refusing plain HTTP (or have a "
                               "trusted reverse proxy and a public address in use)",
                               "invalid_setting")
    if all(getattr(sec, k) == getattr(cur, k)
           for k in ("allow_http", "https_enabled", "trusted_proxies", "public_url")):
        return
    seen = proxy_trust.seen_as(request, new)
    if not (seen["via"] and seen["https"]) or not proxy_trust.said_https(request):
        raise SecretStoreError("the HTTPS listener is off, so secrets would travel through your "
                               f"reverse proxy only: open this page on {pub} and save it there, or "
                               "turn the HTTPS listener on", "invalid_setting")
    if proxy_trust.own_tls(request):
        raise SecretStoreError("your reverse proxy calls the router's own HTTPS port, which is then "
                               f"off: nothing would serve HTTPS. Let it call the plain port "
                               f"{cfg.server.port} first, then save this again, or leave the HTTPS "
                               "listener on", "invalid_setting")
    late = _last_pulled(request, cfg, "http")
    if late:
        raise SecretStoreError(f"{late} last read secrets over plain HTTP and "
                               "would be cut off. Give each of those machines the router address "
                               f"{pub} and let it read its secrets once, or turn a key that is not "
                               "used any more off (Access → Clients & Keys)", "machines_on_http", 409)


@router.post(A + "/settings")
@_guard
async def settings(request: Request):
    b = await _body(request)
    svc = _svc(request)
    upd = {}
    for k, t in SETTINGS.items():
        if k in b and t in (bool, int):            # the other two: _proxy_settings
            try:
                if t is bool and not isinstance(b[k], bool):     # "false" is a text, not a no
                    raise TypeError
                upd[k] = t(b[k])
            except (TypeError, ValueError, OverflowError):
                raise SecretStoreError(f"{k}: expected {t.__name__}", "invalid_setting")
    upd.update(_proxy_settings(request, b))
    cur = svc.config_store.config.secrets
    new = cur.model_copy(update=upd)
    _https_way(request, svc.config_store.config, new)
    _sign_in_way(request, svc.config_store.config, new)
    _listener_users(request, svc.config_store.config, new, b.get("confirm") is True)
    from .config import SecretsConfig
    try:
        SecretsConfig(**new.model_dump())
    except Exception as e:                                       # noqa: BLE001
        raise SecretStoreError(str(e).splitlines()[0], "invalid_setting")
    if (new.trusted_proxies, new.public_url) != (cur.trusted_proxies, cur.public_url):
        _proxy_lockout(request, svc.config_store.config, new)

    def mutate(raw):
        raw.setdefault("secrets", {})
        for k in ("trusted_proxies", "public_url"):       # empty and never set: not written
            if k in upd and not upd[k] and k not in (raw["secrets"] or {}):
                del upd[k]
        if raw["secrets"] is None:
            raw["secrets"] = {}
        raw["secrets"].update(upd)
    svc.config_store.save(mutate)
    restart = any(k in upd and upd[k] != getattr(cur, k) for k in ("https_enabled", "https_port"))
    note = "Restart the router (docker compose up -d) to start or move the HTTPS " \
           "listener." if restart else ""
    if new.trusted_proxies != cur.trusted_proxies:
        if new.trusted_proxies and proxy_trust.rewritten_by_server(request.app):
            restart = True
            note = (note + " Restart the router once: until then the trusted proxy setting is "
                           "not used.").strip()
    return {"ok": True, "restart_needed": restart, "note": note}


def new_access_alert(svc, client_name: str, how: str) -> None:
    """Called by Access → Clients & Keys when a key gets the secrets scope."""
    cfg = svc.config_store.config
    if not cfg.secrets.alert_on_new_access:
        return
    try:
        svc.control.raise_alert(
            f"secrets_scope:{client_name}:{int(__import__('time').time())}", "secrets_access",
            "info", f"{client_name} can now read secrets",
            f"Client key {client_name} was {how} with the secrets scope. If you didn't do this, "
            "disable it on Access → Clients & Keys"
            + ("" if cfg.client_auth.protect_admin else
               " (the web UI has no admin key, so anyone on the network can make keys)") + ".",
            {})
    except Exception:                                            # noqa: BLE001
        pass


__all__ = ["router", "slot_settings", "readers", "new_access_alert"]
