"""How a game project gets its committed code into Roblox Studio (v0.181.299, "Rojo optional").

`[roblox] studio_sync` (v0.181.304; AnimalUprising's old `[animaluprising] studio_sync` is read
as the same key, foundry_automation/roblox_settings.py):

  rojo      (default) `rojo serve` and the Studio plugin sync the checkout; nothing changes
            for an existing setup
  mcp_push  no Rojo: the studio_gate runner pushes the scripts committed at HEAD into
            Studio through the official MCP's execute_luau before each gate (hash diff,
            only changed files), then verifies Studio == HEAD as it always did
  manual    no Rojo and no push: the implementer copies the committed file content into
            the mapped DataModel paths with the Studio script tools (lifted for the
            implementer only in this mode); the gate's pre-play verify proves the copy

One reader for every part of Foundry (service needs, infra checks, role rules, prompts,
the gate's command line, auto-heal, merges), so a missing or bad value always means rojo.
Studio slots (containerised Studio, Linux) follow mcp_push since v0.181.329 (plan 11 R1); with
rojo or manual they keep their own Rojo, as do Windows slots.
"""

from __future__ import annotations

from typing import Any

MODES = ("rojo", "mcp_push", "manual")
DEFAULT = "rojo"
TABLE = "roblox"
LEGACY_TABLE = "animaluprising"
KEY = "studio_sync"


def _table(x: Any) -> dict:
    """The effective [roblox] table ([animaluprising] overlaid by [roblox]) from a Project
    (P.profile.raw), a Profile (.raw), a whole raw profile document, or that table itself."""
    if x is None:
        return {}
    prof = getattr(x, "profile", None)
    if prof is not None and not isinstance(x, dict):
        x = prof
    raw = getattr(x, "raw", None)
    if isinstance(raw, dict):
        x = raw
    if not isinstance(x, dict):
        return {}
    if isinstance(x.get(TABLE), dict) or isinstance(x.get(LEGACY_TABLE), dict):
        from .roblox_settings import table
        return table(x)
    return x if KEY in x else {}


def mode_of(x: Any) -> str:
    """'rojo' | 'mcp_push' | 'manual' for a project / profile / raw document / table / str.
    Anything unknown is the default (rojo)."""
    if isinstance(x, str):
        v = x
    else:
        try:
            v = _table(x).get(KEY, DEFAULT)
        except Exception:                                         # noqa: BLE001
            v = DEFAULT
    v = str(v or "").strip().lower()
    return v if v in MODES else DEFAULT


def uses_rojo(x: Any) -> bool:
    return mode_of(x) == "rojo"


def owner_words(x: Any) -> str:
    """'Studio and Rojo' (rojo mode) or 'Studio' (the coordinator or the implementer moves
    code into Studio): for prompt text that says what the main sprint owns."""
    return "Studio and Rojo" if uses_rojo(x) else "Studio"


def describe(x: Any) -> str:
    m = mode_of(x)
    return {"rojo": "Rojo syncs the checkout into Studio (rojo serve + the Studio plugin)",
            "mcp_push": "the gate pushes the scripts committed at HEAD into Studio through "
                        "the Studio MCP (no Rojo)",
            "manual": "the implementer copies the committed scripts into Studio by hand "
                      "through the Studio MCP (no Rojo, no push)"}[m]
