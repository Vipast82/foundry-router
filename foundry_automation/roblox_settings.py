"""The Roblox kit's per-project settings: one reader for `[roblox]` (Roblox game factory plan,
section 3.4, v0.181.304).

Every Roblox game has a `[roblox]` table. AnimalUprising keeps its old `[animaluprising]` table:
the reader takes it as `[roblox]` (a key in `[roblox]` wins over the same key there), so AU's
deployed settings keep working unchanged. (Until v0.181.335 three keys, require_rule_amendment,
review_evidence_item_chars and review_suite_lines, had a control only under [animaluprising];
every game reads them from [roblox] and has its own control now.)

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


def assets_on(x: Any) -> bool:
    """[roblox] asset_pipeline (on when it is not set, or the project has no such table): the
    game's 3D assets, all three parts (D10): Blender, Media_Gen's 3D models, the asset judge."""
    return get(x, "asset_pipeline", True) is not False


def is_kit(x: Any) -> bool:
    """A game on the kit's adapter (never AnimalUprising, whose adapter is its own)."""
    return "projects.roblox." in str((_raw(x).get("adapter") or {}).get("module") or "")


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


PLACE_KEYS = ("test_place", "test_universe", "live_universe")


def _id(v) -> int:
    """A place or universe id as a whole number above 0, else 0."""
    try:
        n = 0 if isinstance(v, bool) else int(v)
    except (TypeError, ValueError):
        return 0
    return n if 0 < n < 10 ** 20 else 0


def place_ids(x: Any, slot: Any = None) -> dict:
    """The project's TEST, LIVE and never-publish ids for the gate's place check (v0.181.367;
    foundry_coordinator/projects/roblox/place_rule.py): {test_place, test_universe,
    live_universe, never: [..], slot}, only what is set. With a Studio slot's settings its own
    place and universe take the TEST ones' role, and its never-sync places count as never."""
    t = table(x)
    out: dict = {}
    for key in PLACE_KEYS:
        v = _id(t.get(key + "_id"))
        if v:
            out[key] = v
    never = t.get("never_publish_place_ids")
    never = [_id(v) for v in never] if isinstance(never, list) else []
    if isinstance(slot, dict) and _id(slot.get("place_id")):
        own = _id(slot["place_id"])
        out.pop("test_universe", None)
        out["test_place"] = own
        if _id(slot.get("universe_id")):
            out["test_universe"] = _id(slot["universe_id"])
        out["slot"] = "".join(c for c in str(slot.get("id") or "") if c.isalnum() or c in "_.-"
                              )[:64] or "this slot"
        extra = slot.get("rojo_never_place_ids")
        never += [_id(v) for v in extra] if isinstance(extra, list) else []
    never = sorted({v for v in never if v})
    if never:
        out["never"] = never
    return out


def format_place_ids(ids: dict) -> str:
    """`place_ids` as one word for a command line or an environment value:
    test_place=1,test_universe=2,live_universe=3,never=4+5,slot=slot-1. '' for none."""
    out = [f"{k}={int(ids[k])}" for k in PLACE_KEYS if ids.get(k)]
    if ids.get("never"):
        out.append("never=" + "+".join(str(int(v)) for v in ids["never"]))
    if out and ids.get("slot"):
        out.append("slot=" + str(ids["slot"]).replace(" ", "_"))
    return ",".join(out)


def parse_place_ids(text: str) -> dict:
    """format_place_ids read back. ValueError for anything else: a LIVE id that cannot be read
    must stop the gate, never be skipped."""
    out: dict = {}
    for part in str(text or "").split(","):
        key, eq, v = part.strip().partition("=")
        if not eq or key in out:
            raise ValueError(f"cannot read {part.strip()[:60]!r}")
        if key in PLACE_KEYS:
            nums = [v]
        elif key == "never":
            nums = v.split("+")
        elif key == "slot" and v and all(c.isalnum() or c in "_.-" for c in v):
            out["slot"] = "this slot" if v == "this_slot" else v[:64]
            continue
        else:
            raise ValueError(f"cannot read {part.strip()[:60]!r}")
        if not all(n.isascii() and n.isdigit() and len(n) <= 20 for n in nums):
            raise ValueError(f"cannot read {part.strip()[:60]!r}")
        out[key] = [int(n) for n in nums if int(n)] if key == "never" else int(v)
    return out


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
    v = format_place_ids(place_ids(x))    # v0.181.367: the places the gate may (never) use
    if v:
        out += ["--place-ids", v]
    return out
