"""Setup API: client keys and backend limits, managed from the web UI
(Access → Clients & Keys, Access → Helpers & Limits) instead of config.yaml.

Every change goes through config_store.save, so it lands in config.yaml,
is validated before it is written, and shows up in config history (with
rollback) like any other edit. Keys made here are stored hashed and shown
exactly once (client_keys.py).
"""

from __future__ import annotations

import re
import time
from datetime import datetime, timedelta, timezone

from typing import Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .. import client_auth, client_keys, key_projects, proxy_trust
from ..kilo_roles import CANONICAL, COORDINATOR_DIRECT_ROLES, coordinator_role_gaps

router = APIRouter()

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,39}\Z")
SCOPES = ("inference", "media", "admin", "orchestration", "telemetry", "operator", "secrets",
          "owner")
# What each kind of client usually needs, offered as presets in the UI.
PRESETS = {
    "cline": {"scopes": ["inference"], "note": "Cline (VS Code), OpenAI-compatible provider"},
    "kilo": {"scopes": ["inference", "media"], "note": "Kilo Code / kilo serve"},
    # v0.181.247: OpenCode beside Kilo. Grant it the same Foundry-Kilo-* personas the
    # project's OpenCode roles use (its config reads the key as FOUNDRY_KEY_OPENCODE)
    "opencode": {"scopes": ["inference", "media"],
                 "note": "OpenCode / opencode serve (FOUNDRY_KEY_OPENCODE)"},
    # Direct reviews are the only inference the coordinator makes with its own
    # key; the worker and helpers run on Kilo's key. So: reviewer roles only,
    # by canonical id (legacy aliases don't authorize them). No admin, no Local.
    "coordinator": {"scopes": ["inference", "orchestration"],
                    "note": "foundry_coordinator (FOUNDRY_COORDINATOR_KEY)",
                    "personas": [CANONICAL[r] for r in COORDINATOR_DIRECT_ROLES],
                    "roles": {r: CANONICAL[r] for r in COORDINATOR_DIRECT_ROLES},
                    "roles_note": "reviewer (required: normal direct review) and deep_reviewer "
                                  "(high-risk tags). The primary worker (Local) and helpers use "
                                  "Kilo's own key, so this key doesn't need them."},
    "openwebui": {"scopes": ["inference"], "note": "Open WebUI / AnythingLLM / chat client"},
    "training": {"scopes": ["orchestration"], "note": "foundry_training pipeline (FOUNDRY_TRAINING_KEY)"},
    "admin": {"scopes": ["admin"], "note": "web UI admin key (needed if the UI is protected)"},
    "operator": {"scopes": ["operator"], "note": "a person using the coordinator control center"},
    # v0.181.399: the Owner agent's key (owner_door.py): it asks, an admin confirms on the page
    "owner": {"scopes": ["owner", "inference"], "personas": ["Foundry-Owner"],
              "note": "the Owner agent in Kilo or OpenCode (FOUNDRY_OWNER_KEY)"},
    "bridge": {"scopes": ["telemetry"], "note": "workstation telemetry bridge "
                                                "(python -m foundry_coordinator bridge)"},
    # one key per Studio slot / machine: it pulls only its own bundle (Access → Secrets)
    "slot": {"scopes": ["secrets"], "note": "Studio slot container (slot-secrets pulls its "
                                            "bundle at start and before each gate run)"},
}


def _svc(request: Request):
    return request.app.state.services


def _err(msg: str, status: int = 400):
    return JSONResponse({"error": msg}, status_code=status)


def _base_url(request: Request) -> str:
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
    if proxy_trust.via_proxy(request):
        proto = proxy_trust.scheme_of(request)
    return proxy_trust.own_origin(request) or f"{proto}://{host}".rstrip("/")


def _usage(svc) -> dict:
    since = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    try:
        rows = svc.db.query("SELECT COALESCE(client_id, 'anonymous') AS client_id, COUNT(*) AS n, "
                            "MAX(ts) AS last FROM request_log WHERE ts >= ? GROUP BY 1", (since,))
    except Exception:                                             # noqa: BLE001
        return {}
    return {r["client_id"]: {"calls_24h": r["n"], "last_logged": r["last"]} for r in rows}


def _owner_shown(c, live: Optional[set]) -> str:
    """The key's owner as it counts: a name left from a deleted user shows as unset, so the
    edit form never sends it back and refuses the whole edit (v0.181.316)."""
    own = str(getattr(c, "owner", "") or "")
    return own if live is None or own in live else ""


def _view(c, usage: dict, seen: dict, live: Optional[set] = None) -> dict:
    return {"name": c.name, "scopes": list(c.scopes), "personas": list(c.personas),
            "projects": list(getattr(c, "projects", None) or []), "enabled": c.enabled, "note": c.note, "created": c.created,
            "secret_names": list(getattr(c, "secret_names", None) or []),
            "slots": list(getattr(c, "slots", None) or []),
            "route_footer": bool(getattr(c, "route_footer", False)),
            "media_players": getattr(c, "media_players", None),
            "queue_class": getattr(c, "queue_class", None),
            "mcp_with_client_tools": getattr(c, "mcp_with_client_tools", None),
            "owner": _owner_shown(c, live),
            "key_kind": client_keys.key_kind(c),
            "key_hint": c.key_hint,
            "usage": usage.get(c.name) or {}, "seen": seen.get(c.name),
            # diagnostics only: an existing allowlist is never changed for you
            "role_gaps": coordinator_role_gaps(list(c.scopes), list(c.personas))}


def _admins(clients, exclude: str = "") -> list:
    """The keys that can manage the others: admin, and not limited to projects."""
    return [c for c in clients if c.enabled and "admin" in c.scopes and "owner" not in c.scopes
            and c.name != exclude and not c.projects
            and (c.key or c.key_hash)]


@router.get("/admin/api/setup/clients")
async def list_clients(request: Request):
    svc = _svc(request)
    cfg = svc.config_store.config
    act = client_keys.activity.snapshot()
    usage = _usage(svc)
    base = _base_url(request)
    try:
        from .. import owners as _own
        live = _own._users(svc)
    except Exception:                                            # noqa: BLE001 (no users table)
        live = None
    return {"auth": cfg.client_auth.model_dump(),
            "retired_names": client_keys.retired_names(svc.db),     # v0.181.339
            "clients": [_view(c, usage, act["seen"], live) for c in cfg.clients],
            "lacks": key_projects.missing(svc),        # projects a coordinator runs beside its key's list
            "anonymous": usage.get("anonymous") or {},
            "rejected": act["rejected"],
            "presets": PRESETS, "scopes": list(SCOPES),
            "personas": sorted(p["virtual_name"] for p in svc.personas.list()
                               if (p.get("kind") or "chat") == "chat"),
            "you": client_auth.current().get("client_id"),
            "endpoints": {"openai": base + "/v1", "ollama": base, "foundry": base}}


def _find(cfg, name):
    return next((c for c in cfg.clients if c.name == name), None)


def end_key_sessions(svc, name: str) -> None:
    """v0.181.319: a rotated or deleted key signs out of the control center at once."""
    cc = getattr(svc, "control", None)
    if cc is not None and hasattr(cc, "end_client_sessions"):
        try:
            cc.end_client_sessions(name)
        except Exception:                                    # noqa: BLE001 (no table yet)
            pass


def end_key_access(svc, name: str) -> None:
    """v0.181.371: a key that is turned off, deleted or given to someone else: its sessions,
    its holds on projects, and the ssh key it gave the slot hosts. (A key turned on again gives
    its ssh key again when its coordinator starts.)"""
    end_key_sessions(svc, name)
    ms = getattr(svc, "machines", None)
    if ms is not None and hasattr(ms, "drop_access"):
        ms.drop_access([name])


def _clean_scopes(v) -> list:
    scopes = [s for s in (v or []) if s in SCOPES]
    if not scopes:
        raise ValueError("pick at least one scope")
    from ..owner_door import scopes_ok
    scopes_ok(scopes)
    return scopes


@router.post("/admin/api/setup/clients")
async def create_client(request: Request):
    """{name, scopes?, personas?, note?} -> a new client with a fresh key,
    returned once (only its hash is stored)."""
    svc = _svc(request)
    body = await request.json()
    name = str(body.get("name") or "").strip()
    if not NAME_RE.match(name):
        return _err("name: letters, digits and . _ : - (up to 40), starting with a letter or digit")
    if _find(svc.config_store.config, name):
        return _err(f"a client named {name!r} already exists (rotate its key instead)", 409)
    if client_keys.name_retired(svc.db, name):
        return _err(f"{name}: {client_keys.RETIRED_TEXT}", 409)
    try:
        scopes = _clean_scopes(body.get("scopes") or ["inference"])
    except ValueError as e:
        return _err(str(e))
    from ..owners import OwnerError, admin_key_owner_ok, owner_ok_for_user, users_on
    try:
        owner = owner_ok_for_user(svc, str(body.get("owner") or ""))
        admin_key_owner_ok(svc, scopes, owner)
    except OwnerError as e:
        return _err(str(e), e.status)
    if users_on(svc) and not owner and "admin" in scopes:      # the signed-in admin's own (setup page)
        from ..client_auth import current
        me = str(current().get("user") or "")
        owner = me if any(u["name"] == me and u["role"] == "admin" for u in svc.db.query(
            "SELECT name, role FROM users WHERE enabled=1")) else ""
    if users_on(svc) and not owner:        # v0.181.426: a key of nobody may use all the admins may
        return _err("whose key is this? Pick a user: while users are on every new key belongs to one")
    key = client_keys.generate_key()
    entry = {"name": name, "key_hash": client_keys.hash_key(key),
             "key_hint": client_keys.hint(key), "scopes": scopes,
             "personas": [str(p) for p in body.get("personas") or []],
             "projects": [str(p) for p in body.get("projects") or []],
             "secret_names": [str(p) for p in body.get("secret_names") or []],
             "slots": [str(p) for p in body.get("slots") or []],
             "note": str(body.get("note") or "")[:200],
             "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    if owner:
        entry["owner"] = owner

    class _Taken(Exception):
        pass

    def mutate(raw):
        raw.setdefault("clients", [])
        if raw["clients"] is None:
            raw["clients"] = []
        if any(c.get("name") == name for c in raw["clients"]):
            raise _Taken()                # v0.181.319: checked again inside the write
        if client_keys.name_retired(svc.db, name):
            raise _Taken()                # v0.181.339: a delete landed meanwhile
        raw["clients"].append(entry)
    try:
        svc.config_store.save(mutate)
    except _Taken:
        return _err(f"a client named {name!r} already exists (rotate its key instead)", 409)
    svc.db.log_event("info", "client_auth", f"client {name} created (scopes {', '.join(scopes)})")
    if "secrets" in scopes:
        from ..secrets_api import new_access_alert
        new_access_alert(svc, name, "created")
    return {"ok": True, "key": key, "client": entry | {"key_hash": None},
            "shown_once": "Copy this key now: Foundry stores only its hash."}


@router.post("/admin/api/setup/clients/{name}/rotate")
async def rotate_client(request: Request, name: str):
    """A new key for an existing client; the old one stops working at once.
    A client whose key was in config.yaml becomes web-managed."""
    svc = _svc(request)
    if not _find(svc.config_store.config, name):
        return _err(f"no client named {name!r}", 404)
    key = client_keys.generate_key()
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    def mutate(raw):
        for c in raw.get("clients") or []:
            if c.get("name") == name:
                c.pop("key", None)
                c.update(key_hash=client_keys.hash_key(key), key_hint=client_keys.hint(key),
                         created=now)
    svc.config_store.save(mutate)
    end_key_sessions(svc, name)
    svc.db.log_event("info", "client_auth", f"client {name}: key rotated")
    return {"ok": True, "key": key, "key_hint": client_keys.hint(key),
            "shown_once": "Copy this key now: Foundry stores only its hash."}


@router.patch("/admin/api/setup/clients/{name}")
async def update_client(request: Request, name: str):
    """{scopes?, personas?, note?, enabled?}. The name is the client's
    identifier in logs and budget rules, so it isn't renamed here."""
    svc = _svc(request)
    cfg = svc.config_store.config
    cur = _find(cfg, name)
    if not cur:
        return _err(f"no client named {name!r}", 404)
    body = await request.json()
    upd = {}
    try:
        if "scopes" in body:
            upd["scopes"] = _clean_scopes(body["scopes"])
    except ValueError as e:
        return _err(str(e))
    if "personas" in body:
        upd["personas"] = [str(p) for p in body["personas"] or []]
    if "projects" in body:
        upd["projects"] = [str(p) for p in body["projects"] or []]
    for k in ("secret_names", "slots"):
        if k in body:
            upd[k] = [str(p) for p in body[k] or []]
    if "note" in body:
        upd["note"] = str(body["note"] or "")[:200]
    if "owner" in body:                    # v0.181.316: the user who owns the key
        from ..owners import OwnerError, owner_ok_for_user
        try:
            upd["owner"] = owner_ok_for_user(svc, body["owner"])
            from ..owners import _may_take       # v0.181.426: a user's key back to the admins
            _may_take(svc, "client", name, upd["owner"] or "")
        except OwnerError as e:
            return _err(str(e), e.status)
    if "enabled" in body:
        upd["enabled"] = bool(body["enabled"])
    if "route_footer" in body:
        upd["route_footer"] = bool(body["route_footer"])
    if "media_players" in body:
        mp = body["media_players"]
        upd["media_players"] = None if mp in (None, "", "default") else bool(mp)
    if "queue_class" in body:
        from .. import queue_class as _qc
        raw_cls = body["queue_class"]
        cls = _qc.normalize(raw_cls)
        if raw_cls not in (None, "") and cls is None:
            return _err("queue_class must be A, B, C, D or empty")
        upd["queue_class"] = cls
    tool_warnings: list = []
    if "mcp_with_client_tools" in body:
        from .. import persona_rules
        v, errs, tool_warnings = persona_rules.validate_client_tools_policy(
            svc, body["mcp_with_client_tools"])
        if errs:
            return _err("; ".join(errs))
        upd["mcp_with_client_tools"] = v
    if "owner" in upd or "scopes" in upd:     # v0.181.317: no admin key for a non-admin user
        from ..owners import OwnerError, admin_key_owner_ok
        try:
            admin_key_owner_ok(svc, list(upd.get("scopes", cur.scopes) or []),
                               upd.get("owner", str(getattr(cur, "owner", "") or "")))
        except OwnerError as e:
            return _err(str(e))
    loses_admin = "admin" in cur.scopes and not cur.projects and (
        "admin" not in upd.get("scopes", cur.scopes) or upd.get("enabled") is False
        or bool(upd.get("projects")))
    if loses_admin and cfg.client_auth.protect_admin and not _admins(cfg.clients, exclude=name):
        return _err("this is the last admin key and the web UI is protected: turn protection "
                    "off first, or make another admin client", 409)

    from ..owners import _live, first_admin, nonadmin_user, retire_key_value
    old_owner = str(getattr(cur, "owner", "") or "")
    moved = ("owner" in upd and bool(old_owner) and upd["owner"] != old_owner
             and nonadmin_user(svc, old_owner))      # v0.181.319: the old owner keeps no key
    # v0.181.371: whoever the key acted for before, it acts for someone else now (an admin's
    # key given to a user too): as on the Owners card, its sessions, holds and ssh key end
    changed = "owner" in upd and ((_live(svc, old_owner) or first_admin(svc))
                                  != (_live(svc, str(upd["owner"] or "")) or first_admin(svc)))

    def mutate(raw):
        for c in raw.get("clients") or []:
            if c.get("name") == name:
                c.update(upd)
                if c.get("owner") == "":       # v0.181.316: unset = no field (the first admin)
                    c.pop("owner", None)
                if moved:
                    retire_key_value(c)
    if upd.get("owner"):
        # the owner check and the write under the users' lock, so the user cannot be
        # deleted in between (v0.181.316)
        from starlette.concurrency import run_in_threadpool
        from .. import users as U
        from ..owners import OwnerError, owner_ok_for_user
        lock = U.store_svc(svc)._wlock

        def _save():
            with lock:
                owner_ok_for_user(svc, upd["owner"])
                svc.config_store.save(mutate)
        try:
            await run_in_threadpool(_save)
        except OwnerError as e:
            return _err(str(e))
    else:
        svc.config_store.save(mutate)
    # v0.181.319: a key turned off, given other scopes or moved away from a user signs out of
    # the control center at once (whether users are on or off)
    if moved or changed or upd.get("enabled") is False:
        end_key_access(svc, name)
    elif "scopes" in upd and set(upd["scopes"]) != set(cur.scopes or []):
        end_key_sessions(svc, name)
    if "secrets" in upd.get("scopes", []) and "secrets" not in cur.scopes:
        from ..secrets_api import new_access_alert
        new_access_alert(svc, name, "given access")
    return {"ok": True, "warnings": tool_warnings}


@router.post("/admin/api/setup/clients/{name}/keep-to-list")
async def keep_client_to_list(request: Request, name: str):
    """The list of this coordinator's key is right as it is: the projects it lacks end for the key."""
    svc = _svc(request)
    if not _find(svc.config_store.config, name):
        return _err(f"no client named {name!r}", 404)
    from starlette.concurrency import run_in_threadpool
    return {"ok": True, "without": await run_in_threadpool(key_projects.confirm, svc, name)}


@router.delete("/admin/api/setup/retired-names/{name}")
async def release_retired_name(request: Request, name: str):
    """v0.181.339: give a deleted key's name back (a new key of it inherits its records)."""
    svc = _svc(request)
    if not client_keys.release_name(svc.db, name):
        return _err(f"{name!r} is not a deleted key's name", 404)
    svc.db.log_event("info", "client_auth", f"deleted key name {name} given back")
    return {"ok": True}


@router.delete("/admin/api/setup/clients/{name}")
async def delete_client(request: Request, name: str):
    svc = _svc(request)
    cfg = svc.config_store.config
    cur = _find(cfg, name)
    if not cur:
        return _err(f"no client named {name!r}", 404)
    if "admin" in cur.scopes and not cur.projects and cfg.client_auth.protect_admin and \
            not _admins(cfg.clients, exclude=name):
        return _err("this is the last admin key and the web UI is protected: turn protection "
                    "off first, or make another admin client", 409)

    def mutate(raw):
        # v0.181.339: kept inside the write, so a create can never take the name in between
        client_keys.retire_name(svc.db, name, "admin")
        raw["clients"] = [c for c in raw.get("clients") or [] if c.get("name") != name]
    svc.config_store.save(mutate)
    end_key_access(svc, name)
    svc.db.log_event("info", "client_auth", f"client {name} deleted")
    return {"ok": True}


@router.post("/admin/api/setup/client_auth")
async def set_client_auth(request: Request):
    """{mode?: optional|required, protect_admin?: bool, unknown_keys?: refuse|anonymous,
    keyless_mcp_with_client_tools?: default|off|all|dedupe|[names]}"""
    svc = _svc(request)
    cfg = svc.config_store.config
    body = await request.json()
    upd = {}
    if "mode" in body:
        if body["mode"] not in ("optional", "required"):
            return _err("mode must be optional or required")
        upd["mode"] = body["mode"]
    if "unknown_keys" in body:
        if body["unknown_keys"] not in ("refuse", "anonymous"):
            return _err("unknown_keys must be refuse or anonymous")
        upd["unknown_keys"] = body["unknown_keys"]
    warnings = []
    if "keyless_mcp_with_client_tools" in body:
        from .. import persona_rules
        v, errs, w = persona_rules.validate_client_tools_policy(
            svc, body["keyless_mcp_with_client_tools"])
        if errs:
            return _err("; ".join(errs))
        upd["keyless_mcp_with_client_tools"] = v
        warnings += w
    if "protect_admin" in body:
        upd["protect_admin"] = bool(body["protect_admin"])
        if upd["protect_admin"] and not cfg.client_auth.protect_admin:
            me = client_auth.current()
            if "admin" not in (me.get("scopes") or []) or client_auth.limited_admin(me):
                return _err("to protect the web UI, first make an admin client, then enter "
                            "its key in this browser (the UI asks for it) — otherwise this "
                            "change would lock you out", 409)
    if upd.get("mode") == "required":
        anon = _usage(svc).get("anonymous")
        if anon:
            warnings.append(f"{anon['calls_24h']} keyless request(s) in the last 24 h will be "
                            "refused from now on")

    def mutate(raw):
        ca = raw.get("client_auth") or {}
        ca.update(upd)
        raw["client_auth"] = ca
    was = cfg.client_auth.protect_admin
    new = svc.config_store.save(mutate)
    if new.client_auth.protect_admin and not was and svc.usage_guard.stops():
        svc.control.raise_alert(         # v0.181.403: whoever has the key can end the stop now
            f"protected_while_stopped:{int(time.time())}", "usage", "warning",
            "The page was protected while Claude or ChatGPT is stopped",
            f"With the admin key {client_auth.current().get('client_id')}. Whoever has it may let "
            "Claude and ChatGPT go on. If that was not you, change the keys (Access -> Clients & "
            "Keys).", {})
    return {"ok": True, "auth": new.client_auth.model_dump(), "warnings": warnings}


@router.delete("/admin/api/setup/rejected")
async def clear_rejected(request: Request, fingerprint: str = ""):
    client_keys.activity.forget_rejected(fingerprint or None)
    return {"ok": True}


# -- queue classes (queue_class.py) -------------------------------------------------

@router.get("/admin/api/setup/queue")
async def get_queue(request: Request):
    """Queue settings plus who is waiting right now, per backend."""
    svc = _svc(request)
    from .. import queue_class as _qc
    from .. import lanes as _lanes
    return {"settings": _qc.describe(svc.config_store.config.queue),
            "queues": getattr(svc.pool, "queue_status", lambda: [])(),
            "lanes": _lanes.describe(svc)}


@router.post("/admin/api/setup/queue")
async def set_queue(request: Request):
    """{enabled?, default_class?, classes?: {A: {wait_factor?, promote_after_seconds?}, ...}}"""
    svc = _svc(request)
    body = await request.json()
    from .. import queue_class as _qc
    upd: dict = {}
    try:
        if "enabled" in body:
            upd["enabled"] = bool(body["enabled"])
        if "default_class" in body:
            cls = _qc.normalize(body["default_class"])
            if cls is None:
                raise ValueError("default_class must be A, B, C or D")
            upd["default_class"] = cls
        for k in ("recovery_hold_seconds", "recovery_hold_interactive_seconds"):
            if k in body and body[k] not in (None, ""):
                h = float(body[k])
                if not 0 <= h <= 1800:
                    raise ValueError(f"{k} must be between 0 and 1800")
                upd[k] = h
        classes = {}
        for name, row in (body.get("classes") or {}).items():
            cls = _qc.normalize(name)
            if cls is None or not isinstance(row, dict):
                raise ValueError(f"unknown queue class {name!r}")
            out = {}
            if "wait_factor" in row:
                f = float(row["wait_factor"])
                if not 0.1 <= f <= 100:
                    raise ValueError("wait_factor must be between 0.1 and 100")
                out["wait_factor"] = f
            if "promote_after_seconds" in row:
                p = float(row["promote_after_seconds"])
                if not 0 <= p <= 86400:
                    raise ValueError("promote_after_seconds must be between 0 and 86400")
                out["promote_after_seconds"] = p
            classes[cls] = out
    except (ValueError, TypeError) as e:
        return _err(str(e))

    def mutate(raw):
        q = raw.setdefault("queue", {})
        q.update(upd)
        if classes:
            cur = q.setdefault("classes", {})
            for cls, row in classes.items():
                base = dict(_qc.DEFAULTS[cls])
                base.update(cur.get(cls) or {})
                base.update(row)
                cur[cls] = base
    svc.config_store.save(mutate)
    svc.db.log_event("info", "backend_pool", "queue classes changed", str({**upd, **classes})[:300])
    return {"ok": True, "settings": _qc.describe(svc.config_store.config.queue)}


# -- backend limits -----------------------------------------------------------------

LIMIT_FIELDS = ("max_concurrent", "helpers_allowed", "queue_timeout_seconds",
                "session_hold_seconds", "lane", "lane_max_prompt_tokens",
                "lane_max_output_tokens", "lane_allow_tools", "lane_thinking")


@router.get("/admin/api/setup/limits")
async def get_limits(request: Request):
    svc = _svc(request)
    out = []
    for b in svc.config_store.config.backend_pool.internal.backends or []:
        out.append({"name": b.name, "type": b.type, "flavor": b.flavor,
                    "enabled": getattr(b, "enabled", True),
                    "subscription": bool(getattr(b, "subscription", False)),
                    **{k: getattr(b, k, None) for k in LIMIT_FIELDS}})
    streams = {}
    try:
        for s in svc.health.status():
            if s.get("streams") is not None:
                streams[s.get("name") or s.get("backend")] = s["streams"]
    except Exception:                                             # noqa: BLE001
        pass
    return {"backends": out, "streams": streams}


def _opt_int(v, lo, hi, field):
    if v is None or v == "":
        return None
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise ValueError(f"{field} must be a whole number or empty (no limit)")
    if not lo <= n <= hi:
        raise ValueError(f"{field} must be between {lo} and {hi}")
    return n


@router.post("/admin/api/setup/limits")
async def set_limits(request: Request):
    """{name, max_concurrent?, helpers_allowed?, queue_timeout_seconds?, session_hold_seconds?}
    Empty / null = no limit (for max_concurrent and helpers_allowed)."""
    svc = _svc(request)
    body = await request.json()
    name = body.get("name")
    if not any(b.name == name for b in svc.config_store.config.backend_pool.internal.backends or []):
        return _err(f"no backend named {name!r}", 404)
    upd = {}
    try:
        if "max_concurrent" in body:
            upd["max_concurrent"] = _opt_int(body["max_concurrent"], 1, 256, "max_concurrent")
        if "helpers_allowed" in body:
            upd["helpers_allowed"] = _opt_int(body["helpers_allowed"], 0, 64, "helpers_allowed")
        if "queue_timeout_seconds" in body:
            q = float(body["queue_timeout_seconds"])
            if not 1 <= q <= 3600:
                raise ValueError("queue_timeout_seconds must be between 1 and 3600")
            upd["queue_timeout_seconds"] = q
        if "session_hold_seconds" in body:
            h = float(body["session_hold_seconds"])
            if not 0 <= h <= 3600:
                raise ValueError("session_hold_seconds must be between 0 and 3600")
            upd["session_hold_seconds"] = h
        for k in ("lane", "lane_allow_tools", "lane_thinking"):
            if k in body:
                upd[k] = bool(body[k])
        for k, hi in (("lane_max_prompt_tokens", 2_000_000), ("lane_max_output_tokens", 200_000)):
            if k in body and body[k] not in (None, ""):
                n = int(body[k])
                if not 0 <= n <= hi:
                    raise ValueError(f"{k} must be between 0 and {hi}")
                upd[k] = n
    except (ValueError, TypeError) as e:
        return _err(str(e))

    def mutate(raw):
        for b in raw.setdefault("backend_pool", {}).setdefault("internal", {}).get("backends", []):
            if isinstance(b, dict) and b.get("name") == name:
                for k, v in upd.items():
                    if v is None:
                        b.pop(k, None)
                    else:
                        b[k] = v
    svc.config_store.save(mutate)
    await svc.rebuild_pool()
    svc.db.log_event("info", "backend_pool", f"backend {name} limits: " + ", ".join(
        f"{k}={'no limit' if v is None else v}" for k, v in upd.items()))
    return {"ok": True}
