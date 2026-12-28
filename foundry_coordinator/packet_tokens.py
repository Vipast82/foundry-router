"""How many tokens a review packet takes (v0.181.406): from the reviewer's own last reviews.

Characters sent / tokens reported, the low end of the last ones for that persona and model. Without
one, a careful figure for the model's family (foundry_platform/tokens.py)."""

from __future__ import annotations

import json
from typing import Optional

from foundry_platform.tokens import JUMP, family_chars

KEEP = 8                       # reviews remembered per persona and model
MODELS = 6
MIN_CHARS = 20_000             # a small packet is mostly schema and framing
OTHER = 2.5                    # nobody says which model it is


def _load(store, persona: str) -> dict:
    try:
        v = json.loads(store.meta(f"packet_tokens:{persona}") or "{}")
        return v if isinstance(v, dict) else {}
    except (TypeError, ValueError):
        return {}


def note(store, persona: str, model: str, chars: int, tokens: int) -> Optional[float]:
    """One answered review. A figure that is a sum over several calls is left out."""
    if not persona or not model or chars < MIN_CHARS or tokens <= 0 \
            or tokens > JUMP * chars / family_chars(model):
        return None
    r, seen = round(min(5.0, chars / tokens), 3), _load(store, persona)
    last = (seen.pop(model, None) or []) + [r]
    seen[model] = last[-KEEP:]                                   # (the newest model last)
    store.set_meta(f"packet_tokens:{persona}", json.dumps(dict(list(seen.items())[-MODELS:])))
    return r


def chars_per_token(store, persona: str, model: str = "") -> tuple[float, str]:
    """(characters a token, where the figure is from). `model` = the persona's first one."""
    seen = _load(store, persona)
    model = model or next(reversed(seen), "")
    if seen.get(model):
        return min(seen[model]), f"measured on the last {len(seen[model])} review(s) by {model}"
    return (family_chars(model), f"a careful figure for {model}") if model else \
        (OTHER, "a careful figure, its model is not known")


def note_call(store, prep: dict, meta: Optional[dict]) -> None:
    """The same from an answered review call; a record only, it never stops a review."""
    from . import review as R
    try:
        use = (meta or {}).get("usage") or {}
        system = (prep.get("words") or (R.SYSTEM,))[0]
        note(store, prep["persona"], str((meta or {}).get("served_model") or ""),
             len(system) + len(prep["packet"]), int(use.get("prompt_tokens") or 0))
    except Exception:                                             # noqa: BLE001
        pass
