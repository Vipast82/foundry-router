"""The router's half of the budget mode switch (COORDINATOR_AUTOMATION_NEEDS item 16).

A project's `[automation] budget_mode` (normal / save_claude / save_all) caps how many
sprints the coordinator runs; the usage cutoffs it names belong here, where a call is
refused and the persona's next route takes over:

  save_claude   Claude's cutoff is at most the project's `save_claude_cutoff_pct`.
  save_all      the same, and every other backend with a cutoff under Router settings is at
                most `save_all_cutoff_pct`.

The Router settings document stays the source: its `backends.<name>.cutoff_pct` is what
"normal" means. What is written to config.yaml (`usage_limit_pct`, the one value every gate
already reads) is the lower of the document's value and the mode's, worked out again each
time either document gets a new revision - so going back to normal puts the document's
values back with nothing remembered and nothing to restore. Only backends that have an
entry in the Router settings document are written; one without an entry is named in the
notes and left alone (its value in config.yaml may be a hand-set one).

v0.181.403: a cutoff of a subscription goes above what its owner set last only when the owner
proves it (usage_stop.the_owner) and deploys the Router settings. Whoever ends a saving mode, the owner's own
value comes back.

A cutoff here is router-wide: chat is held to it too, as it is to the Router settings value.
"""

from __future__ import annotations

from typing import Optional

from foundry_automation import ROUTER_DOC

MODES = ("normal", "save_claude", "save_all")


def _pct(v) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if 1.0 <= f <= 100.0 else None


def modes(store, unread: Optional[list] = None) -> dict:
    """{project: {"mode", "claude", "other"}} for each deployed project document that is in
    a saving mode (cutoffs None where the mode sets none). A document that cannot be read
    is named in `unread`."""
    out: dict = {}
    for row in store.projects():
        p = row["project"]
        if p == ROUTER_DOC or row.get("deployed_rev") is None:
            continue
        try:
            a = (((store.deployed(p) or {}).get("doc") or {}).get("settings") or {}).get(
                "automation") or {}
        except Exception as e:                                   # noqa: BLE001
            if unread is not None:
                unread.append(f"{p}: {type(e).__name__}: {e}"[:200])
            continue
        mode = str(a.get("budget_mode") or "normal")
        if mode not in MODES or mode == "normal":
            continue
        out[p] = {"mode": mode, "claude": _pct(a.get("save_claude_cutoff_pct", 75)),
                  "other": _pct(a.get("save_all_cutoff_pct", 75)) if mode == "save_all" else None}
    return out


def caps(store) -> dict:
    """The lowest cutoff any project's mode asks for: {"claude": pct|None, "other": pct|None,
    "by": {project: mode}}, and "unread" when a project's document could not be read."""
    unread: list = []
    ms = modes(store, unread)

    def low(key):
        vals = [m[key] for m in ms.values() if m[key] is not None]
        return min(vals) if vals else None
    return {"claude": low("claude"), "other": low("other"),
            "by": {p: m["mode"] for p, m in ms.items()}, **({"unread": unread} if unread else {})}


def _plan_of(b: dict) -> str:
    """usage_stop.takes_plan for a backend as it is written in the file."""
    from types import SimpleNamespace

    from .usage_stop import takes_plan
    return takes_plan(SimpleNamespace(
        type=b.get("type") or "", url=b.get("url") or "", effective_flavor=b.get("flavor"),
        is_subscription=bool(b.get("subscription")) or b.get("flavor") == "cliproxyapi"))


def _default(config, b: dict) -> float:
    """What applies when no cutoff is set (guardrails.effective_cutoff)."""
    try:
        return (float(config.meridian.conserve_strong_at) * 100.0 if _plan_of(b) == "meridian"
                else float(config.subscription_usage.limit_pct))
    except Exception:                                            # noqa: BLE001
        return 100.0


def _no_higher(svc, config, raw_backends: list, values: dict, notes: list) -> dict:
    """Hold `values` to what the owner set last: {backend: the most it may be}."""
    guard, most = getattr(svc, "usage_guard", None), {}
    for b in raw_backends:
        name = b.get("name") if isinstance(b, dict) else None
        if guard is None or name not in values or not _plan_of(b):
            continue
        default = _default(config, b)
        most[name] = max(guard.owner_cutoff(name), float(b.get("usage_limit_pct") or default))
        want = values[name] if values[name] is not None else default
        if want > most[name]:
            values[name] = most[name]
            notes.append(f"{name}: the cutoff stays at {most[name]:g}% and not {want:g}%: only its "
                         "owner can raise it, at the usage cutoffs on the router's own page")
    return most


def plan(config, raw_backends: list, want: dict, cap: dict) -> tuple:
    """What each backend's usage_limit_pct should be: ({name: pct | None}, notes). `want` is
    the Router settings document's `backends` table; only its backends are planned."""
    notes: list = []
    out: dict = {}
    names = {b.get("name") for b in raw_backends if isinstance(b, dict)}
    for name in want:
        if name not in names:
            notes.append(f"backend {name!r} is not configured; its cutoff waits")
    who = ", ".join(f"{p} ({m})" for p, m in sorted((cap.get("by") or {}).items()))
    for b in raw_backends:
        if not isinstance(b, dict) or not b.get("name"):
            continue
        name = b["name"]
        claude = _plan_of(b) == "meridian"
        limit = cap.get("claude") if claude else cap.get("other")
        if name not in want:
            if limit is not None and b.get("type") != "ollama":
                notes.append(f"backend {name!r} has no cutoff under Router settings: the "
                             f"budget mode of {who} does not change it")
            continue
        base = _pct((want[name] or {}).get("cutoff_pct"))
        if limit is None:
            out[name] = base
            continue
        now = base if base is not None else _default(config, b)
        if limit < now:
            out[name] = limit
            notes.append(f"{name}: cutoff {limit:g}% (budget mode of {who}; Router settings "
                         f"say {now:g}%)")
        else:
            out[name] = base
    return out, notes


async def apply(svc, doc: Optional[dict] = None) -> list:
    """Write the cutoffs in force (Router settings, lowered by a project's budget mode) to
    config.yaml and rebuild the pool when one changed. `doc` = the Router settings document
    when the caller has it. The notes say what was lowered and what could not be."""
    from .usage_stop import RESTORES, the_owner
    store = svc.automation
    own = bool(doc) and bool(the_owner())      # the owner deploys the Router settings
    if doc is None:
        doc = (store.deployed(ROUTER_DOC) or {}).get("doc") or {}
    want = ((doc or {}).get("settings") or {}).get("backends") or {}
    try:
        cap = caps(store)
    except Exception as e:                                       # noqa: BLE001
        cap = {"claude": None, "other": None, "by": {}}
        extra = [f"budget modes not read, so no cutoff is lowered: {type(e).__name__}: {e}"]
    else:
        extra = [f"budget mode not read, so it lowers no cutoff: {x}"
                 for x in cap.get("unread") or []]
    if extra:
        svc.db.log_event("warning", "budget", "; ".join(extra))
    notes: list = []
    changed: list = []
    most: dict = {}

    def mutate(raw: dict) -> None:
        backends = (((raw.get("backend_pool") or {}).get("internal") or {}).get("backends")
                    or [])
        cfg = svc.config_store.config
        values, ns = plan(cfg, backends, want, cap)
        notes.extend(ns)
        most.clear()
        if own:
            most.update({b["name"]: _pct((want[b["name"]] or {}).get("cutoff_pct"))
                         or _default(cfg, b) for b in backends
                         if isinstance(b, dict) and b.get("name") in values and _plan_of(b)})
        else:
            most.update(_no_higher(svc, cfg, backends, values, notes))
        for b in backends:
            if not isinstance(b, dict) or b.get("name") not in values:
                continue
            pct, before = values[b["name"]], b.get("usage_limit_pct")
            if pct is None:
                b.pop("usage_limit_pct", None)
            else:
                b["usage_limit_pct"] = float(pct)
            if b.get("usage_limit_pct") != before:
                changed.append(b["name"])

    # look first: a settings revision that changes no cutoff must not rewrite config.yaml
    probe = {"backend_pool": {"internal": {"backends": [
        {"name": b.name, "type": b.type, "url": b.url, "flavor": b.flavor,
         "subscription": b.subscription, **({"usage_limit_pct": b.usage_limit_pct}
                                           if b.usage_limit_pct else {})}
        for b in svc.config_store.config.backend_pool.internal.backends]}}}
    mutate(probe)
    guard = getattr(svc, "usage_guard", None)
    if own and guard is not None:
        for name, pct in most.items():
            guard.set_owner_cutoff(name, pct)
    if not changed:
        return notes + extra
    notes.clear()
    changed.clear()
    token = RESTORES.set(dict(most))
    try:
        svc.config_store.save(mutate)
    finally:
        RESTORES.reset(token)
    try:
        await svc.rebuild_pool()
    except Exception as e:                                       # noqa: BLE001
        notes.append(f"pool rebuild failed: {type(e).__name__}: {e}")
    return notes + extra

