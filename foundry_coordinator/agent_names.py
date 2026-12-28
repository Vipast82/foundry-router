"""Kilo agent and skill names of a project (v0.181.304, Roblox game factory plan 3.1).

Core code used AnimalUprising's names (au-helper, au-planner, au-builder, au-blender-asset,
au-luau-development ...) as its defaults. They now come from the project:

- `[roblox] agent_prefix` when the profile sets it (AU's old `[animaluprising]` table counts);
- else the adapter's AGENT_PREFIX: "au-" for AnimalUprising, "" (plain names) for a kit game;
- else LEGACY_PREFIX "au-": a project on the generic adapter keeps the old names, so they still
  match the role_rules default agent names (role_rules.default_rules), which this release
  does not change. The `new-game` seed writes a kit game's role_rules agent names itself.

Skills follow the adapter's SKILL_NAMES (AU: its own au-* skills); every other project gets
the kit's generic roblox-* skills.
"""

from __future__ import annotations

from typing import Any

LEGACY_PREFIX = "au-"

# what each default skill slot means -> the kit's generic skill (contrib/skills)
KIT_SKILLS = {
    "luau": "roblox-luau",
    "game": "roblox-architecture",
    "ui": "roblox-ui",
    "ui_review": "roblox-ui",
    "asset": "roblox-blender-asset",
}
# the names core code used before v0.181.304 (AnimalUprising's own skills)
AU_SKILLS = {
    "luau": "au-luau-development",
    "game": "au-roblox-development",
    "ui": "au-roblox-ui-development",
    "ui_review": "au-ui-review",
    "asset": "au-blender-asset",
}


def _adapter(P: Any):
    """The adapter object; None for a bare Profile (its .adapter is the module path string)."""
    ad = getattr(P, "adapter", None)
    return None if ad is None or isinstance(ad, (str, dict)) else ad


def _kit_game(P: Any) -> bool:
    """No adapter object at hand (a bare profile): its [adapter] module is the kit's."""
    mod = str((_raw(P).get("adapter") or {}).get("module") or "")
    return "projects.roblox." in mod


def _raw(P: Any) -> dict:
    prof = getattr(P, "profile", None)
    raw = getattr(prof, "raw", None) if prof is not None else getattr(P, "raw", None)
    return raw if isinstance(raw, dict) else {}


def prefix(P: Any) -> str:
    """The project's agent name prefix ("au-" for AU, "" for a kit game)."""
    try:
        from foundry_automation.roblox_settings import table
        v = str(table(_raw(P)).get("agent_prefix") or "").strip()
        if v:                                 # empty = unset, like every [roblox] key
            return "" if v == "-" else v
    except Exception:                                             # noqa: BLE001
        pass
    ad = _adapter(P)
    v = getattr(ad, "AGENT_PREFIX", None) if ad is not None else None
    if v is None and ad is None and _kit_game(P):
        return ""
    return LEGACY_PREFIX if v is None else str(v)


def agent(P: Any, base: str) -> str:
    """`base` ("helper", "planner", "builder" ...) with the project's prefix."""
    return prefix(P) + base


def child_purposes(P: Any) -> dict:
    """Default [helpers] child_purposes: the project's planner and review subagents."""
    p = prefix(P)
    return {f"{p}planner": "planning", f"{p}review": "review",
            f"{p}deep-review": "review", f"{p}visual-review": "review"}


def skills(P: Any) -> dict:
    """Default skill names by slot (luau, game, ui, ui_review, asset)."""
    ad = _adapter(P)
    names = getattr(ad, "SKILL_NAMES", None) if ad is not None else None
    if isinstance(names, dict) and names:
        return {**KIT_SKILLS, **names}
    # a project on the generic adapter (or none) keeps the names it always had
    if ad is None and _kit_game(P):
        return dict(KIT_SKILLS)
    if ad is None or getattr(ad, "AGENT_PREFIX", None) is None:
        return dict(AU_SKILLS)
    return dict(KIT_SKILLS)


def skill(P: Any, slot: str) -> str:
    return skills(P).get(slot) or KIT_SKILLS[slot]
