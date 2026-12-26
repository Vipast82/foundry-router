"""OpenRouter as a backend, and its model catalog in Foundry (v0.181.288).

OpenRouter serves about 475 models behind one key. Pointed at like any other
OpenAI-compatible server, every one of them would land in every model picker,
so an OpenRouter backend serves only the models picked for it (its `models`
list) out of what OpenRouter lists today. The catalog is OpenRouter's public
model list (no key needed), kept in the router's database by the daily poll
that already fetches it for prices: free and paid models, prices per million
tokens, context, tools, vision, reasoning, the Artificial Analysis indexes
OpenRouter publishes, and what is new, repriced or gone since the last update.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Optional
from urllib.parse import urlparse

from .db import Database, utcnow

log = logging.getLogger(__name__)

API = "https://openrouter.ai/api/v1"
HOST = "openrouter.ai"
KEY_NAME = "OPENROUTER_API_KEY"
KV_UPDATED = "openrouter_catalog_updated"
KV_FIRST = "openrouter_catalog_first_fill"
KV_LAST = "openrouter_catalog_last_result"
# OpenRouter's limits on the ":free" variants (docs, read 2026-12-09)
FREE_LIMITS = ("Free variants are rate limited by OpenRouter: 20 requests a minute and "
               "50 a day, or 1000 a day once the account has bought at least 10 credits.")

SCHEMA = """
CREATE TABLE IF NOT EXISTS openrouter_models (
  id TEXT PRIMARY KEY,
  data TEXT NOT NULL,
  first_seen TEXT,
  last_seen TEXT,
  gone_at TEXT,
  prev_in REAL,
  prev_out REAL,
  price_changed_at TEXT
)"""


def is_openrouter(cfg: Any) -> bool:
    """An OpenRouter backend: flavor openrouter, or an OpenAI-compatible backend at
    openrouter.ai with no other flavor named."""
    get = (lambda k: cfg.get(k)) if isinstance(cfg, dict) else (lambda k: getattr(cfg, k, None))
    flavor = get("flavor")
    if flavor == "openrouter":
        return True
    if get("type") != "openai-compatible" or flavor not in (None, "", "openai"):
        return False
    host = (urlparse(str(get("url") or "")).hostname or "").lower()
    return host == HOST or host.endswith("." + HOST)


def visible(cfg: Any, listed: list[str]) -> list[str]:
    """The models an OpenRouter backend serves: the picked ones OpenRouter still
    lists, in the order they were picked. Nothing picked serves nothing."""
    have = set(listed or [])
    picked = (cfg.get("models") if isinstance(cfg, dict) else getattr(cfg, "models", None)) or []
    return [m for m in dict.fromkeys(str(x) for x in picked) if m in have]


def ensure(db: Database) -> None:
    db.execute(SCHEMA)


def _per_1m(v: Any) -> Optional[float]:
    """USD per token (a string) -> USD per million; None for missing or the -1
    OpenRouter gives its routers, whose price depends on the model picked."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if f < 0 else round(f * 1e6, 6)


def row(m: dict) -> Optional[dict]:
    """The facts a person picks a model by, from one OpenRouter model entry."""
    mid = str(m.get("id") or "").strip()
    if not mid:
        return None
    p = m.get("pricing") or {}
    arch = m.get("architecture") or {}
    top = m.get("top_provider") or {}
    params = set(m.get("supported_parameters") or [])
    ins = [str(x) for x in (arch.get("input_modalities") or [])]
    outs = [str(x) for x in (arch.get("output_modalities") or [])]
    aa = ((m.get("benchmarks") or {}).get("artificial_analysis") or {})
    pin, pout = _per_1m(p.get("prompt")), _per_1m(p.get("completion"))
    over = next((o for o in (p.get("overrides") or []) if isinstance(o, dict)
                 and o.get("min_prompt_tokens")), None)
    alias = m.get("alias_target") or {}
    return {
        "id": mid,
        "name": str(m.get("name") or mid),
        "author": mid.lstrip("~").split("/")[0],
        "created": int(m.get("created") or 0),
        "context": int(m.get("context_length") or top.get("context_length") or 0),
        "max_out": int(top.get("max_completion_tokens") or 0),
        "in": pin, "out": pout,
        "cache_read": _per_1m(p.get("input_cache_read")),
        "free": pin == 0 and pout == 0,
        # the rate-limited free variants; zero-priced previews are free without them
        "free_variant": mid.endswith(":free"),
        "long": ({"above": int(over["min_prompt_tokens"]), "in": _per_1m(over.get("prompt")),
                  "out": _per_1m(over.get("completion"))} if over else None),
        "tools": "tools" in params,
        "structured": bool(params & {"structured_outputs", "response_format"}),
        "reasoning": "reasoning" in params or bool(m.get("reasoning")),
        "vision": "image" in ins,
        "inputs": ins, "outputs": outs,
        # chat through the backend needs text out and the chat endpoint: the 92 ":batch"
        # variants take only /api/v1/batches
        "chat": "text" in outs and (not m.get("endpoints")
                                    or "/api/v1/chat/completions" in (m.get("endpoints") or [])),
        "open_weight": bool(m.get("is_open_weight")),
        "intelligence": aa.get("intelligence_index"),
        "coding": aa.get("coding_index"),
        "agentic": aa.get("agentic_index"),
        "expires": m.get("expiration_date"),
        "alias_of": alias.get("slug") if isinstance(alias, dict) else None,
        "description": str(m.get("description") or "")[:400],
    }


def store(db: Database, items: list) -> dict:
    """Keep the catalog: add new models, note price changes, mark the ones gone.
    A list much shorter than the stored one is taken as a partial answer and
    marks nothing gone."""
    ensure(db)
    now = utcnow()
    old = {r["id"]: r for r in db.query("SELECT id, data, gone_at FROM openrouter_models")}
    first = not old
    seen: set[str] = set()
    out = {"new": [], "repriced": [], "gone": [], "back": [], "total": 0}
    for m in items or []:
        if not isinstance(m, dict):
            continue
        try:
            r = row(m)
        except Exception:                                          # noqa: BLE001
            log.exception("bad OpenRouter model entry")
            continue
        if not r or r["id"] in seen:
            continue
        seen.add(r["id"])
        prev = old.get(r["id"])
        data = json.dumps(r, sort_keys=True)
        if prev is None:
            db.execute("INSERT INTO openrouter_models (id, data, first_seen, last_seen) "
                       "VALUES (?,?,?,?)", (r["id"], data, now, now))
            if not first:
                out["new"].append(r["id"])
            continue
        try:
            pd = json.loads(prev["data"])
        except (TypeError, ValueError):
            pd = {}
        if prev.get("gone_at"):
            out["back"].append(r["id"])
        if (pd.get("in"), pd.get("out")) != (r["in"], r["out"]) and pd:
            db.execute("UPDATE openrouter_models SET prev_in=?, prev_out=?, price_changed_at=? "
                       "WHERE id=?", (pd.get("in"), pd.get("out"), now, r["id"]))
            out["repriced"].append(r["id"])
        db.execute("UPDATE openrouter_models SET data=?, last_seen=?, gone_at=NULL WHERE id=?",
                   (data, now, r["id"]))
    live = [k for k, v in old.items() if not v.get("gone_at")]
    if len(seen) >= 0.5 * len(live):
        for k in live:
            if k not in seen:
                db.execute("UPDATE openrouter_models SET gone_at=? WHERE id=?", (now, k))
                out["gone"].append(k)
    out["total"] = len(seen)
    db.kv_set(KV_UPDATED, now)
    if first and seen:
        db.kv_set(KV_FIRST, now)
    db.kv_set(KV_LAST, json.dumps({**out, "at": now}))
    if not first and (out["new"] or out["repriced"] or out["gone"]):
        db.log_event("info", "registry",
                     f"OpenRouter catalog: {len(out['new'])} new, {len(out['repriced'])} "
                     f"repriced, {len(out['gone'])} gone",
                     ", ".join(out["new"][:20]))
    return out


def backends(svc) -> list[dict]:
    """The OpenRouter backends, with the models picked for each."""
    pool = getattr(svc, "pool", None)
    status = {}
    try:
        status = {b.get("name"): b for b in (pool.backend_status() or [])}
    except Exception:                                              # noqa: BLE001
        pass
    out = []
    for b in svc.config_store.config.backend_pool.internal.backends:
        if not is_openrouter(b):
            continue
        st = status.get(b.name) or {}
        out.append({"name": b.name, "enabled": b.enabled, "picked": list(b.models or []),
                    "serving": [m for m in st.get("models") or [] if m not in (st.get("blocked") or {})],
                    "blocked": list(st.get("blocked") or {}), "healthy": st.get("healthy"),
                    "key_set": bool(b.api_key)})
    return out


def _blocker(svc):
    """(model) -> why the OpenRouter backend may not serve it now, or "" (connections.py)."""
    from .config import BackendConfig
    held = getattr(getattr(svc, "pool", None), "blocked", None)
    if not callable(held):
        return lambda m: ""
    b = _backend(svc) or BackendConfig(name="openrouter", type="openai-compatible", url=API)
    plans = svc.pool._plans()
    return lambda m: held(b, m, plans)


def catalog(svc) -> dict:
    db = svc.db
    ensure(db)
    blocked = _blocker(svc)
    first = db.kv_get(KV_FIRST) or ""
    rows = []
    for r in db.query("SELECT * FROM openrouter_models ORDER BY id"):
        try:
            d = json.loads(r["data"])
        except (TypeError, ValueError):
            continue
        d.update({"first_seen": r.get("first_seen"), "gone_at": r.get("gone_at"),
                  "prev_in": r.get("prev_in"), "prev_out": r.get("prev_out"),
                  "price_changed_at": r.get("price_changed_at"),
                  "blocked": blocked(r["id"]),
                  "new": bool(first and (r.get("first_seen") or "") > first)})
        rows.append(d)
    try:
        last = json.loads(db.kv_get(KV_LAST) or "{}")
    except ValueError:
        last = {}
    live = [r for r in rows if not r.get("gone_at") and r.get("chat")]
    return {"models": rows, "updated_at": db.kv_get(KV_UPDATED),
            "last_update": {k: len(v) if isinstance(v, list) else v for k, v in last.items()},
            "counts": {"total": len(live), "free": sum(1 for r in live if r["free"]),
                       "paid": sum(1 for r in live if not r["free"] and r["in"] is not None),
                       "tools": sum(1 for r in live if r["tools"])},
            "backends": backends(svc), "free_limits": FREE_LIMITS, "key_name": KEY_NAME}


async def refresh(svc) -> dict:
    """Fetch OpenRouter's list now (the same poll the daily loop runs, which also
    refreshes the registry prices spend is counted from)."""
    from .registry.openrouter_ingest import poll_openrouter
    n = await poll_openrouter(svc.db, svc.registry, svc.http, force=True)
    try:
        last = json.loads(svc.db.kv_get(KV_LAST) or "{}")
    except ValueError:
        last = {}
    return {"ok": n > 0, "models": n, "new": last.get("new", []),
            "repriced": last.get("repriced", []), "gone": last.get("gone", []),
            "error": "" if n else "OpenRouter did not answer; the stored list is kept"}


def _backend(svc, name: str = ""):
    for b in svc.config_store.config.backend_pool.internal.backends:
        if is_openrouter(b) and (not name or b.name == name):
            return b
    return None


async def account(svc, name: str = "") -> dict:
    """What OpenRouter says about the key: spend today, this week and month, the
    key's limit, and the free-variant requests left today. The key is never
    returned; its label is left out too (it can hold part of the key)."""
    b = _backend(svc, name)
    if b is None:
        return {"ok": False, "error": "no OpenRouter backend yet"}
    if not b.api_key:
        return {"ok": False, "backend": b.name, "error": f"no key: set {KEY_NAME}"}
    try:
        r = await svc.http.get(f"{API}/key", headers={"Authorization": f"Bearer {b.api_key}"},
                               timeout=15)
    except Exception as e:                                         # noqa: BLE001
        from .errors import describe_exception
        return {"ok": False, "backend": b.name, "error": describe_exception(e)}
    if r.status_code in (401, 403):
        return {"ok": False, "backend": b.name,
                "error": f"OpenRouter refused the key (HTTP {r.status_code}): check {KEY_NAME}"}
    if r.status_code >= 400:
        return {"ok": False, "backend": b.name, "error": f"OpenRouter answered HTTP {r.status_code}"}
    try:
        d = (r.json() or {}).get("data") or {}
    except ValueError:
        return {"ok": False, "backend": b.name, "error": "OpenRouter's answer was not JSON"}
    keep = ("usage", "usage_daily", "usage_weekly", "usage_monthly", "limit",
            "limit_remaining", "limit_reset", "is_free_tier", "free_model_daily_requests")
    return {"ok": True, "backend": b.name, **{k: d.get(k) for k in keep}}


async def pick(svc, name: str, add: list, remove: list) -> dict:
    """Add models to an OpenRouter backend's picked list, or take them off."""
    b = _backend(svc, name)
    if b is None:
        raise ValueError(f"no OpenRouter backend named {name!r}" if name
                         else "no OpenRouter backend yet")
    add = [str(x) for x in (add or []) if str(x).strip()]
    drop = {str(x) for x in (remove or [])}
    target = b.name

    def mutate(raw):
        for x in raw.get("backend_pool", {}).get("internal", {}).get("backends") or []:
            if isinstance(x, dict) and x.get("name") == target:
                cur = [m for m in (x.get("models") or []) if m not in drop]
                x["models"] = list(dict.fromkeys(cur + add))
    svc.config_store.save(mutate)
    await svc.rebuild_pool()
    b = _backend(svc, target)
    return {"ok": True, "backend": target, "picked": list(b.models or []) if b else []}


async def add_backend(svc, name: str = "openrouter") -> dict:
    """The OpenRouter backend, with its key from provider keys (OPENROUTER_API_KEY)
    and nothing picked yet."""
    name = (name or "openrouter").strip()
    if _backend(svc, name) or any(b.name == name for b in
                                  svc.config_store.config.backend_pool.internal.backends):
        raise ValueError(f"a backend named {name!r} already exists")
    entry = {"name": name, "type": "openai-compatible", "flavor": "openrouter", "url": API,
             "api_key": "${" + KEY_NAME + "}", "priority": 100, "models": []}

    def mutate(raw):
        internal = raw.setdefault("backend_pool", {}).setdefault("internal", {})
        internal.setdefault("backends", []).append(entry)
    svc.config_store.save(mutate)
    await svc.rebuild_pool()
    return {"ok": True, "backend": name}
