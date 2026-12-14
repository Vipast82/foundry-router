"""The Roblox kit's per-project settings: one reader for `[roblox]` (Roblox game factory plan,
section 3.4, v0.181.304).

Every Roblox game has a `[roblox]` table. AnimalUprising keeps its old `[animaluprising]` table:
the reader takes it as `[roblox]` (a key in `[roblox]` wins over the same key there), so AU's
deployed settings keep working unchanged. Only three keys are about AU's own AGENT_RULES.md and
stay AU-only (require_rule_amendment, review_evidence_item_chars, review_suite_lines); they are
still read through here.

Values left empty mean "the game adapter's own default": a new game gets the generic defaults
below, AnimalUprising's adapter keeps AU's values (env prefix AU, the UI-v3 evidence folder, S46
last, au- agents, C:/Roblox/_scratch). So AU's behaviour does not change until its settings
change on purpose.
"""

from __future__ import annotations

import os
from typing import Any

TABLE = "roblox"
LEGACY = "animaluprising"
AU_ONLY = ("require_rule_amendment", "review_evidence_item_chars", "review_suite_lines")

# generic defaults for a new game (AU's adapter overrides each one with AU's value)
ENV_PREFIX = "GAME"
DEVICE_SIZES = ((1920, 1080), (1366, 768), (1024, 768), (844, 390), (390, 844))
EVIDENCE_FOLDER = "docs/evidence/{task}"
ROJO_PORT = 34872
PUSH_BRIDGE_PORT = 34873


def _raw(x: Any) -> dict:
    """The raw profile document from a Project (P.profile.raw), a Profile (.raw), a raw
    document, or None."""
    if x is None:
        return {}
    prof = getattr(x, "profile", None)
    if prof is not None and not isinstance(x, dict):
        x = prof
    raw = getattr(x, "raw", None)
    if isinstance(raw, dict):
        return raw
    return x if isinstance(x, dict) else {}


def table(x: Any) -> dict:
    """The effective [roblox] table: [animaluprising] (AU's old name) overlaid by [roblox].
    Always a new dict; never raises."""
    try:
        raw = _raw(x)
        out = dict(raw.get(LEGACY) or {}) if isinstance(raw.get(LEGACY), dict) else {}
        r = raw.get(TABLE)
        if isinstance(r, dict):
            out.update(r)
        return out
    except Exception:                                             # noqa: BLE001
        return {}


def has_table(x: Any) -> bool:
    """A Roblox game project: it has [roblox] or AU's [animaluprising], or its adapter is the
    kit's (or AU's)."""
    raw = _raw(x)
    if isinstance(raw.get(TABLE), dict) or isinstance(raw.get(LEGACY), dict):
        return True
    mod = str((raw.get("adapter") or {}).get("module") or "")
    return "projects.roblox" in mod or "animaluprising" in mod


def get(x: Any, key: str, default=None):
    v = table(x).get(key)
    return default if v is None or v == "" else v


def env_prefix(x: Any, default: str = ENV_PREFIX) -> str:
    v = str(get(x, "env_prefix", "") or "").strip().upper()
    return v if v.replace("_", "").isalnum() and v else default


def env_names(x: Any, name: str) -> list:
    """Environment names a game's tools read for `name` (e.g. LUNE_CACHE_DIR), for code that
    has a profile but no adapter: an explicit [roblox] env_prefix P gives P_<name> (and
    GAME_<name>); a kit game's adapter GAME_<name>; AnimalUprising and any other project the
    old AU_<name> only."""
    v = str(get(x, "env_prefix", "") or "").strip().upper()
    if v and v.replace("_", "").isalnum():
        return [f"{v}_{name}"] + ([f"GAME_{name}"] if v != "GAME" else [])
    mod = str((_raw(x).get("adapter") or {}).get("module") or "")
    if "projects.roblox." in mod:
        return [f"GAME_{name}"]
    return [f"AU_{name}"]


def devices(prefix: str, names=None) -> list:
    """[(name, w, h)]: from explicit device names "<ANY>_<W>x<H>" when given, else the five
    default sizes named <prefix>_<W>x<H>."""
    out = []
    for n in names or []:
        n = str(n).strip()
        size = n.rsplit("_", 1)[-1]
        try:
            w, h = (int(v) for v in size.lower().split("x", 1))
        except ValueError:
            continue
        out.append((n, w, h))
    if out:
        return out
    return [(f"{prefix}_{w}x{h}", w, h) for w, h in DEVICE_SIZES]


def source_root() -> str:
    """Where game checkouts' scratch and secrets folders sit by default: C:/Roblox on
    Windows, ~/.foundry elsewhere (the kit template's tools/coord/lock.py agrees)."""
    return "C:/Roblox" if os.name == "nt" else os.path.expanduser("~/.foundry").replace("\\", "/")


def default_lock_dir(project_id: str) -> str:
    return f"{source_root()}/_scratch/{project_id or 'game'}"


def default_secrets_deny() -> str:
    return f"{source_root()}/_secrets/*"


def agent_prefix(x: Any, default: str = "") -> str:
    """The game's agent and skill name prefix ("" for a new game, "au-" for AU). Empty in
    [roblox] means `default` (like every other key); "-" means plain names."""
    v = str(table(x).get("agent_prefix") or "").strip()
    return "" if v == "-" else (v or default)


def runner_flags(x: Any) -> list:
    """Command-line flags that hand the project's [roblox] game values to the Studio gate
    runner (they win over its game.toml / built-in profile), so the runner and the adapter
    agree. Only keys the project sets: none set (AnimalUprising today) = [] and the runner's
    command is unchanged (v0.181.304)."""
    t = table(x)
    out = []
    v = str(t.get("env_prefix") or "").strip().upper()
    if v and v.replace("_", "").isalnum():
        out += ["--env-prefix", v]
    dev = t.get("devices")
    if isinstance(dev, list) and dev:
        out += ["--devices", ",".join(str(d).strip() for d in dev if str(d).strip())]
    last = [str(s).strip() for s in t.get("run_last_suites") or [] if str(s).strip()] \
        if isinstance(t.get("run_last_suites"), list) else []
    if last:                              # empty = the runner's own (AU: S46, a kit game: none)
        out += ["--run-last", ",".join(last)]
    v = str(t.get("evidence_folder") or "").strip()
    if v:
        out += ["--evidence-folder", v]
    v = str(t.get("lock_dir") or "").strip()
    if v:
        out += ["--lock-dir", v]
    return out
