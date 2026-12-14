"""AnimalUprising's adapter: the Roblox kit's RobloxGameAdapter with AU's values (v0.181.304,
Roblox game factory plan section 5).

The code moved to foundry_coordinator.projects.roblox.adapter. This old path stays importable,
because AU's live profiles name `foundry_coordinator.projects.animaluprising.adapter:
AnimalUprisingAdapter`. Importing it gives the kit module itself (so module-level helpers and
patches reach the same code), with AnimalUprisingAdapter added to it. Golden tests
(tests/coordinator/test_au_golden.py) prove AU's prompts, checks and permissions are
byte-identical to v0.181.303.
"""
import importlib as _il
import sys as _sys

_m = _il.import_module("foundry_coordinator.projects.roblox.adapter")


class AnimalUprisingAdapter(_m.RobloxGameAdapter):
    CHECK_PREFIX = "au"
    ENV_PREFIX = "AU"
    EVIDENCE_FOLDER = "docs/evidence/UI-v3/{task}"
    AGENT_PREFIX = "au-"
    OWNER = "Victor"
    OWNER_POSSESSIVE = "his"
    GAME_WORD = "AU"
    FAST_LANE_SKILLS = ("`au-fast-lane` skill first (plus `au-ui-v3` and "
                        "`au-roblox-ui-development` for UI work)")
    ASSET_SKILL = "au-blender-asset"
    SKILL_NAMES = {"luau": "au-luau-development", "game": "au-roblox-development",
                   "ui": "au-roblox-ui-development", "ui_review": "au-ui-review",
                   "asset": "au-blender-asset"}
    GATE_MODULE = "foundry_coordinator.projects.animaluprising.studio_gate"
    KILO_RULE_FILE = ".kilo/rules/animaluprising-adapter.md"
    LOCK_ENV = ("AU_LOCK_DIR",)
    LOCK_DEFAULT = "C:/Roblox/_scratch"
    SECRETS_DENY = "C:/Roblox/_secrets/*"

    def count_pins(self) -> list:
        """AU's own count pins ([automation] count_pins overrides them)."""
        return list(_m.COUNT_PINS)

    def _env_names(self, name: str) -> list:
        """AU's tools read AU_* only: no GAME_* copies."""
        return [f"{self.env_prefix}_{name}"]


AnimalUprisingAdapter.__module__ = __name__
_m.AnimalUprisingAdapter = AnimalUprisingAdapter
_sys.modules[__name__] = _m
