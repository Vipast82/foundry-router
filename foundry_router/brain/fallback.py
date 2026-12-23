"""Brain-unreachable static fallback (design doc §4.2).

Every request depends on the brain, so this is the one place where falling
back to something dumber beats failing: a minimal static rule — keyword/length
heuristics, zero model calls — picks a conservative default backend directly
and forwards the conversation. Exercised whenever BrainUnreachable is raised;
tested by literally stopping the brain's Ollama instance (build step 3).
"""

from __future__ import annotations

import logging
import re
from typing import Optional

from ..registry.models_db import ModelRegistry

log = logging.getLogger(__name__)

_CODE_HINTS = re.compile(
    r"```|\bdef \w+|\bclass \w+|\bfunction\b|\bimport \w+|Traceback|"
    r"\berror\b.*\bline \d+|\.py\b|\.js\b|\.ts\b|\brefactor\b|\bcompile\b",
    re.IGNORECASE)


def guess_category(text: str) -> str:
    """Keyword/length heuristic — deliberately dumb, deliberately model-free."""
    if _CODE_HINTS.search(text or ""):
        return "coding"
    if len(text or "") > 4000:
        return "reasoning"   # long pasted material tends to want analysis
    return "general_chat"


def pick_fallback_model(pool, registry: ModelRegistry,
                        persona: Optional[dict], user_text: str,
                        allow_paid_first: bool = False) -> Optional[str]:
    """Policy-aware single-model pick (used by direct-dispatch for coding clients
    like Cline, and by the blind brain-down fallback).

    Honors the persona's `model_allowlist` (hard candidate restriction) and — when
    `allow_paid_first` is set AND the persona's bias is `prefer_paid` (e.g. a Cline
    PLAN persona) — starts in the PAID tier. Otherwise local-first (free, offline,
    §2 no-cloud-dependency). `allow_paid_first` is passed ONLY by callers that run
    the usage guardrail afterward (direct-dispatch), so the blind brain-down path
    can't bypass conservation by reaching for paid."""
    import json as _json

    def _jl(v) -> list:
        try:
            out = _json.loads(v or "[]")
            return out if isinstance(out, list) else []
        except (_json.JSONDecodeError, TypeError):
            return []

    category = (persona or {}).get("benchmark_category") or guess_category(user_text)
    available = pool.available_models()
    if not available:
        return None

    # A persona with a fixed model list (persona_list.py: its allow-list, else its pinned
    # route) is answered by its own models or not at all (v0.181.387). None of them
    # reachable: no pick. It used to go on with every other model.
    from .. import persona_list
    if persona_list.has_list(persona):
        available = persona_list.keep(persona, available)
        if not available:
            return None

    # Local pins are honored here too (LOCAL only — a paid pin would dodge the
    # guardrails on the blind path).
    for p in _jl((persona or {}).get("pinned_models")):
        if p in available and _is_local(pool.backend_info(p) or {}):
            return p
    if persona_list.has_list(persona) and not _jl((persona or {}).get("model_allowlist")):
        # a route of pins and nothing else: its order is its meaning. Local-first as always
        # (or paid first where the caller allows it), and within each, the pin order.
        # (a reachable local pin was returned just above)
        pins = [p for p in _jl((persona or {}).get("pinned_models")) if p in available
                and not ((registry.get(p) or {}).get("embedding"))]
        return pins[0] if pins else None

    local, remote = [], []
    for model_id in available:
        # Embedding-only models can't serve /api/chat — skip them even in the
        # blind fallback, so the last-resort group[0] never picks one.
        meta = registry.get(model_id)
        if meta and meta.get("embedding"):
            continue
        info = pool.backend_info(model_id) or {}
        (local if _is_local(info) else remote).append(model_id)

    paid_first = (allow_paid_first
                  and (persona or {}).get("local_bias_strength") == "prefer_paid")
    for group in ((remote, local) if paid_first else (local, remote)):
        if not group:
            continue
        ranked = registry.ranked_for_category(category, group, limit=1)
        if ranked:
            return ranked[0]["id"]
        return group[0]
    return None


def _is_local(info: dict) -> bool:
    """A free model on your own hardware: Ollama, or a llama.cpp / vLLM /
    Unsloth server. Cloud subscriptions (Meridian, CLIProxyAPI) and generic
    openai-dialect endpoints are remote."""
    if info.get("subscription"):
        return False
    return info.get("type") == "ollama" or (
        info.get("type") == "openai-compatible"
        and info.get("flavor") in ("llamacpp", "vllm", "unsloth"))


def fallback_candidates(pool, registry: ModelRegistry, persona: Optional[dict],
                        user_text: str, limit: int = 4) -> list[str]:
    """Ordered failover list for the brain-down path: the policy pick first,
    then the rest of the same tier by ranking, then the other tier (local
    before remote — the blind path stays local-first). Embedding-only models
    are never candidates."""
    first = pick_fallback_model(pool, registry, persona, user_text)
    if first is None:
        return []
    from .. import persona_list
    if persona_list.has_list(persona) and not persona_list._jl((persona or {}).get("model_allowlist")):
        # a route of pins and nothing else: after the first pick, the rest in pin order
        up = pool.available_models()
        rest = [p for p in persona_list.fixed(persona) if p in up and p != first
                and not ((registry.get(p) or {}).get("embedding"))]
        return ([first] + rest)[:limit]
    category = (persona or {}).get("benchmark_category") or guess_category(user_text)
    local, remote = [], []
    for model_id in persona_list.keep(persona, pool.available_models()):
        meta = registry.get(model_id)
        if model_id == first or (meta and meta.get("embedding")):
            continue
        info = pool.backend_info(model_id) or {}
        (local if _is_local(info) else remote).append(model_id)
    out = [first]
    for group in (local, remote):
        ranked = [r["id"] for r in registry.ranked_for_category(category, group, limit=limit)]
        out += ranked + [m for m in group if m not in ranked]
    seen, uniq = set(), []
    for m in out:
        if m not in seen:
            seen.add(m)
            uniq.append(m)
    return uniq[:limit]
