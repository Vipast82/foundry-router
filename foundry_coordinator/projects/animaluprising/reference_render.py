"""Moved to foundry_coordinator.projects.roblox.reference_render (v0.181.304, the Roblox kit). This old
path stays importable and runnable with -m (live commands and docs use it): it is the same
module object."""
import importlib as _il
import sys as _sys

_m = _il.import_module("foundry_coordinator.projects.roblox.reference_render")
if __name__ == "__main__":
    _sys.exit(_m.main())
_sys.modules[__name__] = _m
