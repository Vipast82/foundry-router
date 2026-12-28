"""AnimalUprising's studio gate runner: the Roblox kit's runner
(foundry_coordinator.projects.roblox.studio_gate, v0.181.304) with AU's profile applied: AU_*
devices and Luau caches, S46 last, captures under docs/evidence/UI-v3/<ID>/, the studio.lock in
AU_LOCK_DIR or C:/Roblox/_scratch.

This old path stays importable and runnable with -m: AU's deployed settings (gate_module,
runner_module), slot commands and pkill patterns name it. Importing it gives the same module
object as the kit path, with AU's profile applied (one profile per process: the runner is a
CLI; the coordinator itself uses only the profile-free helpers)."""
import importlib as _il
import sys as _sys

_m = _il.import_module("foundry_coordinator.projects.roblox.studio_gate")
_m.apply_profile(**_m.AU_PROFILE)
if __name__ == "__main__":
    _sys.exit(_m.cli())
_sys.modules[__name__] = _m
