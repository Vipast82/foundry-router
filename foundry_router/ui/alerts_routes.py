"""Admin API of Alerts & digest (alerts.py, alert_ways.py): settings in config.yaml (shown in
config history like every other edit), the places alerts go to, a test and whether it arrived, the
digest list and an on-demand digest. A token or password is write-only: reads say only whether
one is set. While the Owner seat is on, only the owner may change where alerts go, switch them
off or change the link in them."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import time
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from .. import alert_buttons, client_auth

router = APIRouter()
log = logging.getLogger(__name__)

FIELDS = ("enabled", "coordinator_down_minutes", "repeat_minutes", "repeat_times", "quiet",
          "quiet_from", "quiet_to", "money", "money_steps", "page_url", "digest_enabled",
          "digest_hour")
WAY_FIELDS = ("name", "kind", "enabled", "webhook_url", "outside_url", "server", "port", "security", "user",
              "sender", "to", "max_per_hour", "classes", "critical_only", "digest",
              "buttons", "button_hours")
# not kept: `secret` = the token or password typed on the page, "" keeps the one there is
WAY_EXTRA = ("secret", "clear_secret")
NTFY_SETUP = "ntfy-setup.json"           # beside config.yaml, written by install/ntfy.sh
CLIENT_TOKEN = "ALERT_CLIENT_TOKEN"      # the Foundry Client's own write token


def _svc(request: Request):
    return request.app.state.services


def _dir(svc) -> Path:
    return Path(svc.config_store.path).parent


def _err(text: str, status: int = 400, **more) -> JSONResponse:
    return JSONResponse({"error": text, **more}, status_code=status,
                        headers={"Cache-Control": "no-store"})


async def _object(request: Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        raise ValueError("body must be JSON") from None
    if not isinstance(body, dict):
        raise ValueError("body must be a JSON object")
    return body


def _may_change_places(svc) -> bool:
    from ..usage_stop import the_owner
    seat = getattr(svc.config_store.config, "owner_tools", None)
    return not getattr(seat, "enabled", False) or bool(the_owner())


def _setup_file(svc) -> Path:
    return _dir(svc) / NTFY_SETUP


def _setup(svc) -> dict:
    """What install/ntfy.sh left here: {url, topic, phone_user, router_token, client_token, outside,
    proxy_header}, or {} when there is nothing or it does not fit. Without tokens ("" both) only
    the outside address changed (`outside` "" = there is none any more)."""
    from ..config import AlertWay
    try:
        d = json.loads(_setup_file(svc).read_text(encoding="utf-8")[:20000])
        out = {k: str(d[k]) for k in ("url", "topic", "phone_user", "router_token", "client_token")}
        out |= {k: str(d.get(k) or "") for k in ("outside", "proxy_header")}
        if not all(v.isascii() and v.isprintable() and len(v) < 300 for v in out.values()) \
                or not all(out[k] for k in ("url", "topic", "phone_user")) \
                or bool(out["router_token"]) != bool(out["client_token"]) \
                or not re.fullmatch(r"[A-Za-z0-9-]*", out["proxy_header"]):
            raise ValueError
        AlertWay(webhook_url=out["url"], outside_url=out["outside"])
        return out
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, KeyError, TypeError):
        log.warning("%s beside config.yaml cannot be read", NTFY_SETUP)
        return {}


def may_have_place(svc, client: dict) -> bool:
    """A key that may do a Foundry Client's work (operator, orchestration or admin scope, as for its
    stack actions) and is no slot's. The admin scope of a key limited to projects is not enough."""
    from ..machines import is_lanes_key
    has = set(client.get("scopes") or [])
    if not {"operator", "orchestration", "admin"} & has or (
            client_auth.limited_admin(client) and not {"operator", "orchestration"} & has):
        return False
    c = next((c for c in svc.config_store.config.clients or [] if c.name == client.get("client_id")), None)
    return c is None or not (c.slots or is_lanes_key(c))


PLACE_WHY = ("this key is limited to projects, so the router does not give it its phone service: give this PC "
             "a key of its own with the operator scope and without that list (Access → Clients & Keys) as "
             "FOUNDRY_CLIENT_KEY, or enroll it on Access → Machines")


def place_held(svc, client: dict) -> bool:
    """A key made by hand with a list of projects: a client that reports with it keeps the phone
    service's token it has and gets no new one. An enrolled workstation's two keys do."""
    from ..machines import enrolled_workstation
    name = str(client.get("client_id") or "")
    return bool(client.get("projects")) and not enrolled_workstation(svc, name.removesuffix("-relay"))


def client_place(svc, watch: dict) -> dict | None:
    """What a Foundry Client's heartbeat is answered: this router's ntfy with the client's own
    write token, {"same": True} when it holds just that, {} without one; None for a client that
    does not watch (a slot, or switched off)."""
    from .. import provider_keys
    if watch.get("on") is not True:
        return None
    svc.alerts.client_watch = {"ts": time.time(), "mail": watch.get("mail") is True}
    n = svc.alerts._get("ntfy") or {}
    url = f"{n.get('url', '')}/{n.get('topic', '')}"
    way = next((w for w in svc.config_store.config.alerts.ways if w.name == n.get("way")), None)
    token = provider_keys.read(_dir(svc)).get(CLIENT_TOKEN, "")
    if way is None or not way.enabled or way.webhook_url != url or not token:
        return {}
    if watch.get("have") == hashlib.sha256(f"{url}\n{token}".encode()).hexdigest()[:16]:
        return {"same": True}
    return {"url": url, "token": token}


def _client_view(svc) -> dict:
    """Whether a workstation tells the owner when this router is down, as of the last minutes."""
    w = getattr(svc.alerts, "client_watch", None) or {}
    on = bool(w) and time.time() - w["ts"] < 600
    return {"watches": on, "mail": on and w["mail"]}


def _rev(svc) -> str:
    """The list of places as it is now: a page that shows an older one does not save over it."""
    return hashlib.sha256(json.dumps([w.model_dump(exclude={"webhook_token"}) for w in
                                      svc.config_store.config.alerts.ways],
                                     sort_keys=True).encode()).hexdigest()[:16]


def view(svc) -> dict:
    from ..alerts import CLASS_LABELS
    from ..config import ALERT_CLASSES, AlertWay
    from ..usage_stop import who_may
    found, who = _setup(svc), who_may(svc.config_store.config)
    ntfy, may = dict(svc.alerts._get("ntfy") or {}), _may_change_places(svc) or who["code"] == "admin_key_needed"
    if not may:
        ntfy.pop("proxy_header", None)
    if client_auth.held_to():                # who knows the topic may write to the phone
        found = {k: v for k, v in found.items() if k == "router_token"}
        ntfy.pop("topic", None)
    settings = svc.alerts.settings_view()
    if client_auth.held_to():                # titles of every project's alerts: its own are on the control center
        settings.update(outbox=[], unread=[])
    return {"settings": settings, "classes": list(ALERT_CLASSES),
            # what is ticked in a place that is added
            "first": {k: {c: AlertWay(kind=k).class_on(c) for c in ALERT_CLASSES} for k in ("ntfy", "json", "email")},
            "client": _client_view(svc), "labels": CLASS_LABELS, "rev": _rev(svc),
            # ("admin_key_needed": the page asks for the key when something is saved)
            "may": may,
            "money": svc.spend_alerts.view(), "need": who["need"], "code": who["code"],
            "ntfy": {**ntfy, "found": bool(found),
                     "found_url": found.get("url", ""), "found_outside": found.get("outside", ""),
                     # its tokens are here already: only the outside address is new
                     "found_change": bool(found) and not found["router_token"]}}


@router.get("/admin/api/alerts/settings")
async def alerts_settings(request: Request):
    return await asyncio.to_thread(view, _svc(request))


@router.put("/admin/api/alerts/settings")
async def put_alerts_settings(request: Request):
    """Any of FIELDS; `ways`: the whole list of places, each with WAY_FIELDS and `secret` (its
    token or password; "" keeps the stored one while the place stays the same) or
    `clear_secret`. `rev` (from the answer to GET): refused when the list changed since."""
    from ..secret_store import SecretStoreError
    svc = _svc(request)
    try:
        body = await _object(request)
        unknown = sorted(set(body) - set(FIELDS) - {"ways", "rev"})
        if unknown:
            return _err(f"unknown setting(s): {', '.join(unknown)}")
        if "ways" in body and body.get("rev") not in (None, _rev(svc)):
            return _err("the places were changed since this page was opened: open it again, then "
                        "make your change", 409)
        dropped = await asyncio.to_thread(_save, svc, request, body)
    except PermissionError:
        return _not_the_owner(svc)
    except SecretStoreError as e:
        return _err(str(e), e.status, code=e.code)
    except ValueError as e:
        # (one of ours names no value; pydantic's holds them)
        return _err(f"invalid alert settings: {e if type(e) is ValueError else _why(e)}")
    return {"ok": True, "type_again": dropped, **await asyncio.to_thread(view, svc)}


def _raw_ways(svc) -> dict:
    """The places as config.yaml has them: a ${NAME} is still one."""
    from ..config import AlertsConfig
    raw = AlertsConfig._one_address(dict((svc.config_store.raw or {}).get("alerts") or {}))
    return {w.get("name", "phone"): w for w in raw.get("ways") or [] if isinstance(w, dict)}


def _save(svc, request, body: dict) -> list:
    """Checked first, then the secrets, then the settings. Returns the places whose token or
    password has to be typed again."""
    from .. import alert_ways as W, provider_keys
    from ..config import ALERT_CLASSES, AlertsConfig
    from ..secrets_api import _actor, _need_transport
    now = svc.config_store.config.alerts
    cur = now.model_dump()
    cur.update({k: body[k] for k in FIELDS if k in body})
    before, raw = {w.name: w for w in now.ways}, _raw_ways(svc)
    ways, secrets, clear = [], {}, set()
    if "ways" in body:
        if not isinstance(body["ways"], list) or not all(isinstance(w, dict) for w in body["ways"]):
            raise ValueError("ways must be a list of places")
        for w in body["ways"]:
            unknown = sorted(set(w) - set(WAY_FIELDS) - set(WAY_EXTRA))
            if unknown:
                raise ValueError(f"unknown setting(s) of a place: {', '.join(unknown)}")
            bad = [c for c in w.get("classes") or {} if c not in ALERT_CLASSES]
            if bad:
                raise ValueError(f"unknown alert class(es): {', '.join(bad)}")
            old = before.get(str(w.get("name")))
            ways.append({**(old.model_dump(exclude={"webhook_token"}) if old else {}),
                         **{k: w[k] for k in WAY_FIELDS if k in w}})
            if str(w.get("secret") or "").strip():
                secrets[str(w.get("name"))] = str(w["secret"]).strip()
            elif w.get("clear_secret"):
                clear.add(str(w.get("name")))
        cur["ways"] = ways
    checked = AlertsConfig.model_validate(cur)
    if "ways" in body and [w.model_dump(exclude={"webhook_token"}) for w in checked.ways] != [
            w.model_dump(exclude={"webhook_token"}) for w in now.ways] or secrets or clear \
            or (checked.enabled, checked.page_url) != (now.enabled, now.page_url):
        if not _may_change_places(svc):
            raise PermissionError
    if secrets:
        _need_transport(request)
    forget, undo = [], []
    dumped, again = checked.model_dump(exclude_defaults=True, exclude={"ways"}), []
    forget += [w for n, w in before.items() if n not in {x.name for x in checked.ways}]

    def mutate(doc):
        if dumped:
            doc["alerts"] = dumped
        else:
            doc.pop("alerts", None)
    try:
        for w in checked.ways:
            d, old, name = w.model_dump(exclude_defaults=True), before.get(w.name), w.name
            d = {"name": name, "kind": w.kind, **d}
            d.pop("webhook_token", None)
            was = raw.get(name) or {}
            if old and old.webhook_url == w.webhook_url and was.get("webhook_url"):
                d["webhook_url"] = was["webhook_url"]                # keeps a ${VAR} reference
            same = old is not None and old.kind == w.kind and W.belongs_to(old) == W.belongs_to(w)
            if name in secrets:
                undo.append(_as_it_was(svc, w))
                if w.mail:
                    svc.secret_store.set_value(W.GROUP, W.password_name(name), secrets[name], _actor())
                else:
                    provider_keys.set_value(_dir(svc), W.token_name(name), secrets[name])
                    d["webhook_token"] = "${" + W.token_name(name) + "}"
                svc.alerts._put(f"secret_for:{name}", W.belongs_to(w))
            elif name in clear or not same:
                if old and (old.webhook_token if not old.mail else old.user) and name not in clear:
                    again.append(name)
                if old:
                    forget.append(old)
            elif was.get("webhook_token"):
                d["webhook_token"] = was["webhook_token"]
            dumped.setdefault("ways", []).append(d)
        svc.config_store.save(mutate)
    except Exception:                    # the settings are the old ones: so are the secrets
        for back in undo:
            back()
        raise
    for w in forget:
        _forget(svc, w)
    return again


def _as_it_was(svc, way):
    """What puts the secret of this place's name back as it is now."""
    from .. import alert_ways as W, provider_keys
    where, key = svc.alerts._get(f"secret_for:{way.name}"), W.token_name(way.name)
    if way.mail:
        got = svc.secret_store.bundle([W.GROUP], [W.password_name(way.name)]) \
            if svc.secret_store.state() == "unlocked" else []
        was = got[0]["value"] if got else ""
    else:
        was = provider_keys.read(_dir(svc)).get(key, "")

    def back() -> None:
        from ..secret_store import SecretStoreError
        try:
            svc.alerts._put(f"secret_for:{way.name}", where)
            if way.mail:
                if was:
                    svc.secret_store.set_value(W.GROUP, W.password_name(way.name), was, "foundry")
                else:
                    svc.secret_store.delete(W.GROUP, W.password_name(way.name))
            elif was:
                provider_keys.set_value(_dir(svc), key, was)
            else:
                provider_keys.clear(_dir(svc), key)
        except (SecretStoreError, OSError):
            # (`secret_for` keeps a secret of another address from being sent)
            log.warning("the secret of %s could not be put back", way.name)
    return back


def _forget(svc, way) -> None:
    """The secret of a place that is gone, or that is another one now."""
    from .. import alert_ways as W, provider_keys
    from ..secret_store import SecretStoreError
    svc.alerts._put(f"secret_for:{way.name}", None)
    try:
        if way.mail:
            svc.secret_store.delete(W.GROUP, W.password_name(way.name))
        else:
            provider_keys.clear(_dir(svc), W.token_name(way.name))
    except (SecretStoreError, OSError):
        pass                                                     # there was none


@router.post("/admin/api/alerts/ntfy")
async def alerts_ntfy(request: Request):
    """Take over what install/ntfy.sh prepared: its address, topic and the two write tokens, and the
    phone's address from outside. The file is deleted afterwards."""
    from .. import alert_ways as W, provider_keys
    svc = _svc(request)

    def act() -> JSONResponse | dict:
        if not _may_change_places(svc):
            return _not_the_owner(svc)
        s = _setup(svc)
        if not s:
            return _err("there is nothing to connect: run install/ntfy.sh on the router's machine first", 404)
        ways = svc.config_store.config.alerts.ways
        url = f"{s['url'].rstrip('/')}/{s['topic']}"
        known = svc.alerts._get("ntfy") or {}
        # the place this script made before, else a new one with a free name
        mine = next((w for w in ways if w.name == known.get("way") and not w.mail), None)
        name = mine.name if mine else next(
            n for n in ("phone", *(f"phone-{i}" for i in range(2, 20))) if n not in {w.name for w in ways})
        raw = _raw_ways(svc)
        if s["router_token"]:
            provider_keys.set_value(_dir(svc), W.token_name(name), s["router_token"])
            provider_keys.set_value(_dir(svc), CLIENT_TOKEN, s["client_token"])
            raw[name] = {**(raw.get(name) or {}), "name": name, "kind": "ntfy", "webhook_url": url,
                         "webhook_token": "${" + W.token_name(name) + "}"}
        elif mine is None or mine.webhook_url != url:
            return _err("this page does not know that ntfy any more (its place was removed or changed): "
                        "run install/ntfy.sh with --again, then connect it", 409)
        raw[name] = {**raw[name], "outside_url": s["outside"]}
        if not s["outside"]:
            del raw[name]["outside_url"]

        def mutate(doc):
            a = type(svc.config_store.config.alerts)._one_address(dict(doc.get("alerts") or {}))
            doc["alerts"] = {**a, "ways": list(raw.values())}
        svc.config_store.save(mutate)
        way = next(w for w in svc.config_store.config.alerts.ways if w.name == name)
        if s["router_token"]:
            svc.alerts._put(f"secret_for:{name}", W.belongs_to(way))
        svc.alerts._put("ntfy", {"way": name, "url": s["url"], "topic": s["topic"],
                                 "phone_user": s["phone_user"], "outside": s["outside"],
                                 "proxy_header": s["proxy_header"]})
        note = ""
        try:
            os.unlink(_setup_file(svc))
        except OSError as e:
            note = (f"Connected, but {NTFY_SETUP} beside config.yaml could not be deleted "
                    f"({type(e).__name__}). It holds the tokens: delete it by hand.")
        svc.db.log_event("info", "alerts", f"ntfy connected as {name}")
        return {"ok": True, "way": name, "note": note, **view(svc)}
    try:
        return await asyncio.to_thread(act)
    except (ValueError, OSError) as e:
        return _err(f"not connected: {_why(e) if isinstance(e, ValueError) else type(e).__name__}")


def phone_link(svc, name: str) -> str:
    """What the ntfy app on Android opens to subscribe to this place: from outside, when it has such
    an address."""
    from urllib.parse import quote, urlsplit
    way = next((w for w in svc.config_store.config.alerts.ways if w.name == name and w.kind == "ntfy"), None)
    if way is None or not way.webhook_url:
        return ""
    path = urlsplit(way.webhook_url).path
    u = urlsplit(way.outside_url or way.webhook_url)
    host = u.netloc.rsplit("@", 1)[-1]
    return f"ntfy://{host}{quote(path)}?" + ("secure=false&" if u.scheme == "http" else "") + "display=Foundry"


@router.get("/admin/api/alerts/qr")
async def alerts_qr(request: Request, way: str = ""):
    """That link as a picture, drawn here: no other service sees it."""
    from .. import qr
    link = phone_link(_svc(request), way)
    if not link:
        return _err("no such ntfy place", 404)
    return Response(qr.svg(link), media_type="image/svg+xml", headers={"Cache-Control": "no-store"})


@router.post("/admin/api/alerts/arrived")
async def alerts_arrived(request: Request):
    """{way, yes}: whether the test reached the person."""
    from ..secrets_api import _actor
    svc = _svc(request)
    try:
        b = await _object(request)
    except ValueError as e:
        return _err(str(e))
    if not await asyncio.to_thread(svc.alerts.arrived, str(b.get("way") or ""), b.get("yes") is True,
                                   _actor()):
        return _err("no such place", 404)
    return {"ok": True, **await asyncio.to_thread(view, svc)}


@router.post("/admin/api/alerts/read")
async def alerts_read(request: Request):
    """{alert_id}: a critical alert was read on this page; no reminder follows."""
    from ..control_center import ControlError
    from ..secrets_api import _actor
    svc = _svc(request)
    try:
        b = await _object(request)
        await asyncio.to_thread(svc.control.acknowledge, str(b.get("alert_id") or ""), _actor(), [])
    except ControlError as e:                                    # (a ValueError too)
        return _err(str(e), e.status)
    except ValueError as e:
        return _err(str(e))
    return {"ok": True, "unread": await asyncio.to_thread(svc.alerts.unread)}


@router.get("/admin/api/usage-guard")
async def usage_guard_view(request: Request):
    """The usage safeguards (usage_guard.py): settings, the alarms that are on, whether new
    Claude sessions are held, and each subscription's pace."""
    return await asyncio.to_thread(_svc(request).usage_guard.view)


@router.post("/admin/api/usage-guard/read")
async def read_usage(request: Request):
    """A person asks for the weekly figures now: also ends a wait after "too many requests"."""
    svc = _svc(request)
    svc.meridian_usage.clear_cache(limited=True)
    await svc.usage_guard.read_weekly()
    return await asyncio.to_thread(svc.usage_guard.view)


@router.put("/admin/api/usage-guard")
async def put_usage_guard(request: Request):
    """Any of UsageGuardConfig's fields; one that is left out keeps its value."""
    from ..config import UsageGuardConfig
    from ..usage_stop import the_owner
    svc = _svc(request)
    if not the_owner():
        return _not_the_owner(svc)
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": "body must be JSON"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "body must be a JSON object"}, status_code=400)
    unknown = sorted(set(body) - set(UsageGuardConfig.model_fields))
    if unknown:
        return JSONResponse({"error": f"unknown setting(s): {', '.join(unknown)}"},
                            status_code=400)
    try:
        dumped = UsageGuardConfig.model_validate(
            {**svc.config_store.config.usage_guard.model_dump(), **body}
        ).model_dump(exclude_defaults=True)
    except ValueError as e:
        return JSONResponse({"error": f"invalid usage settings: {_why(e)}"}, status_code=400)

    def mutate(raw):
        if dumped:
            raw["usage_guard"] = dumped
        else:
            raw.pop("usage_guard", None)
    svc.config_store.save(mutate)
    return {"ok": True, **await asyncio.to_thread(svc.usage_guard.view)}


def _why(e: ValueError) -> str:
    """Which settings are wrong and why, without the values."""
    errors = getattr(e, "errors", None)
    return "; ".join(f"{'.'.join(str(p) for p in x['loc'])}: {x['msg']}"
                     for x in errors()) if callable(errors) else "not valid"


def _not_the_owner(svc) -> JSONResponse:
    from ..usage_stop import who_may
    who = who_may(svc.config_store.config)
    return JSONResponse({"error": who["need"], "code": who["code"]}, status_code=403)


async def _by_admin(request: Request, act):
    """Run act(owner's name, body, provider, account): only for who proves to be the owner
    (usage_stop.the_owner). A session, the chats and every tool are refused here."""
    from ..usage_stop import StopError, the_owner
    who = the_owner()
    if not who:
        return _not_the_owner(_svc(request))
    try:
        body = await request.json()
    except ValueError:
        body = {}
    try:
        body = body if isinstance(body, dict) else {}
        await act(who, body, str(body.get("provider") or "claude"), str(body.get("account") or "") or None)
    except StopError as e:
        return JSONResponse({"error": str(e), "code": e.code}, status_code=e.status)
    return {"ok": True, **await asyncio.to_thread(_svc(request).usage_guard.view)}


@router.post("/admin/api/usage-guard/cause")
async def usage_guard_cause(request: Request):
    """{provider: claude|gpt, account, cause, change}: `account` = which Claude account, needed when
    more than one is stopped (claude_accounts.py). What stopped it, and what was changed
    (usage_stop.py)."""
    g = _svc(request).usage_guard
    return await _by_admin(request, lambda who, b, p, a: asyncio.to_thread(
        g.set_cause, who, b.get("cause"), b.get("change"), p, a))


@router.post("/admin/api/usage-guard/check")
async def usage_guard_check(request: Request):
    """{provider}: the trial conversation, four short calls, about 45,000 tokens."""
    g = _svc(request).usage_guard
    return await _by_admin(request, lambda who, b, p, a: g.run_check(who, p, a))


@router.post("/admin/api/usage-guard/resume")
async def usage_guard_resume(request: Request):
    """{provider}: let it go on after a passed check."""
    g = _svc(request).usage_guard
    return await _by_admin(request, lambda who, b, p, a: asyncio.to_thread(
        g.resume, who, p, a))


@router.post("/admin/api/usage-guard/override")
async def usage_guard_override(request: Request):
    """{provider, confirm}: let it go on without a check, by the typed sentence."""
    g = _svc(request).usage_guard
    return await _by_admin(request, lambda who, b, p, a: asyncio.to_thread(
        g.override, who, b.get("confirm"), p, a))


@router.post("/admin/api/usage-guard/every-account")
async def usage_guard_every_account(request: Request):
    """{persona}: a persona that uses one Claude connection may use every Claude account from now on:
    its fixed connection is taken away, its models stay (v0.181.425). Only for the owner."""
    svc = _svc(request)

    async def act(who, body, *_):
        from ..usage_stop import StopError
        name = str(body.get("persona") or "")
        if name not in {p for p, _ in svc.usage_guard.pinned()}:
            raise StopError("this persona is not fixed to one Claude connection", "not_fixed", 409)
        svc.personas.upsert(name, backend=None)
        svc.usage_guard._note(who, f"{name} may use every Claude account")
    return await _by_admin(request, act)


@router.get("/admin/api/usage-guard/box")
async def usage_guard_box(request: Request):
    """What is stopped, for the box at the top of every page (static/stopbox.js)."""
    from ..usage_stop import the_owner, who_may
    svc = _svc(request)
    stops = await asyncio.to_thread(svc.usage_guard.boxes)
    who = who_may(svc.config_store.config)
    return {"stops": stops, "may": bool(the_owner()) or who["code"] == "admin_key_needed", **who,
            "user": str(client_auth.current().get("user") or "")}


@router.post("/admin/api/usage-guard/quick")
async def usage_guard_quick(request: Request):
    """{provider, account, pct: 5|10, stop, password}: let it go on for that much more, in one step. The
    password proves the owner for this one request and is kept nowhere (usage_stop.typed_again)."""
    from ..usage_stop import StopError, typed_again
    from ..users import MAX_LOGIN_BODY, UserError, peer
    svc, raw = _svc(request), b""
    try:
        async for part in request.stream():
            raw += part
            if len(raw) > MAX_LOGIN_BODY:
                raise StopError("that is too much", "too_large", 413)
        try:
            body = json.loads(raw or b"null")
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise StopError("body must be a JSON object")
        who = await typed_again(request, svc, body.get("password"))
        went = await asyncio.to_thread(svc.usage_guard.quick, who, body.get("pct"), body.get("stop"),
                                       str(body.get("provider") or ""), str(body.get("account") or "") or None)
    except (StopError, UserError) as e:
        if e.code in ("wrong_password", "try_later"):
            svc.db.log_event("warning", "usage_guard", "letting a stopped provider go on was refused: "
                             f"{e.code}, from {peer(request) or '?'}")
        wait = getattr(e, "extra", {}).get("retry_after")
        return JSONResponse({"error": str(e), "code": e.code}, status_code=e.status,
                            headers={"Retry-After": str(wait)} if wait else None)
    return {"ok": True, "went": went, "stops": await asyncio.to_thread(svc.usage_guard.boxes)}


@router.post("/admin/api/alerts/test")
async def alerts_test(request: Request):
    """{way?}: one place, else all of them."""
    svc = _svc(request)
    try:
        name = str((await _object(request)).get("way") or "")
    except ValueError:
        name = ""
    return await asyncio.to_thread(svc.alerts.test_alert, "admin", name)


@router.get("/admin/api/alerts/digests")
async def alerts_digests(request: Request, limit: int = 7):
    svc = _svc(request)
    return {"digests": await asyncio.to_thread(svc.alerts.digests, limit)}


@router.post("/admin/api/alerts/digest")
async def alerts_digest_now(request: Request):
    svc = _svc(request)
    return {"digest": await asyncio.to_thread(svc.alerts.build_digest, "manual", "admin")}


@router.post("/hooks/alert-answer")                      # alert_buttons.PATH
async def alert_answer(request: Request):
    """A button of an ntfy message (alert_buttons.py): the code in the body is the credential. A plain
    line comes back; the app shows only whether it worked."""
    from fastapi.responses import PlainTextResponse
    got = b""
    async for part in request.stream():
        got += part
        if len(got) > 200:
            return PlainTextResponse("not a button's code", status_code=413)
    svc = _svc(request)

    def act() -> tuple:
        return alert_buttons.press(svc, got.decode("ascii", "replace").strip(),
                                   alert_buttons.refused_address(svc, request))
    status, said = await asyncio.to_thread(act)
    return PlainTextResponse(said, status_code=status, headers={"Cache-Control": "no-store"})
