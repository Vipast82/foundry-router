"""A persona's fixed model list (v0.181.387): it never answers from a model outside it.

A persona has a fixed list when its `model_allowlist` is not empty, or, without one, when a
route is set by `pinned_models`. Such a persona is answered by its own models or not at all:
when none of them can answer, the request fails with one message that names the persona and
says why (none is reachable, none takes pictures, none is allowed right now), and the event
log records it. A persona without a list is routed as before.

Every place that picks or changes the model of a request asks here, on every path (main
model, router model, direct). What stays the owner's own choice, because it is a setting he
switched on for a persona, is named in docs/COMPATIBILITY.md ("A persona's fixed model
list"): a lane taken while the model is busy, a review model, a helper. A move to a paid
model while the local one is busy stays on the list: a paid model of the allow-list, or of the
pinned route when there is no allow-list.
"""
from __future__ import annotations

import json
from typing import Iterable, Optional

CODE = "list_unavailable"


def _jl(v) -> list:
    if isinstance(v, (list, tuple)):
        return [str(x) for x in v if x]
    try:
        out = json.loads(v or "[]")
        return [str(x) for x in out if x] if isinstance(out, list) else []
    except (ValueError, TypeError):
        return []


def fixed(persona: Optional[dict]) -> list:
    """The persona's list: its allow-list, else its pinned route, else [] (no list)."""
    p = persona or {}
    return _jl(p.get("model_allowlist")) or _jl(p.get("pinned_models"))


def has_list(persona: Optional[dict]) -> bool:
    return bool(fixed(persona))


def on_list(persona: Optional[dict], model_id) -> bool:
    """May this persona be answered by this model? True for a persona with no list. An
    allow-list entry also covers the same model under another tag (`qwen:27b` and `qwen`),
    as it always has; a pinned route names its models exactly."""
    p = persona or {}
    allow = _jl(p.get("model_allowlist"))
    mid = str(model_id or "")
    if allow:
        base = mid.split(":")[0]
        return mid in allow or base in allow or any(a.split(":")[0] == base for a in allow)
    pins = _jl(p.get("pinned_models"))
    return mid in pins if pins else True


def keep(persona: Optional[dict], ids: Iterable) -> list:
    """`ids` without the models that are not the persona's own (all of them when it has no list)."""
    ids = list(ids)
    return ids if not has_list(persona) else [m for m in ids if on_list(persona, m)]


def name_of(persona: Optional[dict]) -> str:
    return str((persona or {}).get("virtual_name") or "this persona")


def unreachable(pool, persona: Optional[dict]) -> str:
    """The clause for a persona none of whose models is served now, with the reason when a paid
    connection has one of them and stays out (connections.py)."""
    from .connections import why_held
    return "none of them is reachable right now" + why_held(pool, *fixed(persona))


def why_none(pool, registry, persona: Optional[dict], messages=None, denials=None) -> str:
    """Why none of a persona's own models can answer, as one clause."""
    try:
        reachable = keep(persona, pool.available_models())
    except Exception:                                             # noqa: BLE001
        reachable = []
    if not reachable:
        return unreachable(pool, persona)
    if denials:
        from .connections import why_held
        return ("none of them is allowed right now (" + "; ".join(str(d) for d in denials)[:400]
                + ")" + why_held(pool, *fixed(persona)))
    if any(m.get("images") for m in messages or [] if isinstance(m, dict)):
        from .brain.agent import takes_pictures
        if not any(takes_pictures(registry.get(m)) for m in reachable):
            return "none of the reachable ones can take pictures"
    return "none of them could take this request"


def message(persona: Optional[dict], why: str) -> str:
    own = ", ".join(fixed(persona))
    return (f"{name_of(persona)}: none of this persona's own models can answer: {why}. Its model "
            f"list is fixed ({own[:300]}), so no other model was used.")


def record(db, persona: Optional[dict], msg: str, denials=None) -> None:
    """One line in the event log for a request a listed persona could not answer."""
    try:
        db.log_event("warning", "routing", msg, json.dumps({"code": CODE, "persona": name_of(persona),
                                                            "denials": list(denials or [])[:20]}))
    except Exception:                                             # noqa: BLE001 (the refusal stands)
        pass
