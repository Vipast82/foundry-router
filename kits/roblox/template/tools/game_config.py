"""Read game.toml, the game's identity, for the repo's Python tools.

game.toml sits at the repo root. It holds the game's name, env prefix, universe and place ids,
Studio sync mode, ports and kit version. It never holds a secret: the Open Cloud key is a
secret-store NAME, and Foundry passes the value in an env var.

Env names: a tool setting X is read from `<ENV_PREFIX>_X` first, then `GAME_X` (Foundry sets both).

Use from a tool in tools/<folder>/:

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import game_config
    prefix = game_config.env_prefix()
"""

from __future__ import annotations

import os
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

_cache: dict[str, dict] = {}


def load(root: Path | str | None = None) -> dict:
    """The parsed game.toml (an empty dict when the file is missing)."""
    base = Path(root) if root else ROOT
    key = str(base.resolve())
    if key not in _cache:
        path = base / "game.toml"
        try:
            with open(path, "rb") as fh:
                _cache[key] = tomllib.load(fh)
        except FileNotFoundError:
            _cache[key] = {}
    return _cache[key]


def game(root: Path | str | None = None) -> dict:
    return load(root).get("game", {})


def env_prefix(root: Path | str | None = None) -> str:
    """The game's env prefix (for example GAME), uppercase."""
    return str(game(root).get("env_prefix") or "GAME").upper()


def project_id(root: Path | str | None = None) -> str:
    return str(game(root).get("project_id") or "game")


def env_names(name: str, root: Path | str | None = None) -> list[str]:
    """The env names a setting is read from, in order: <PREFIX>_<name>, then GAME_<name>."""
    names = [f"{env_prefix(root)}_{name}"]
    if names[0] != f"GAME_{name}":
        names.append(f"GAME_{name}")
    return names


def env(name: str, default: str | None = None, root: Path | str | None = None) -> str | None:
    """A setting from the environment: <PREFIX>_<name>, then GAME_<name>, then default."""
    for n in env_names(name, root):
        v = os.environ.get(n)
        if v not in (None, ""):
            return v
    return default


def ids(root: Path | str | None = None) -> dict:
    """Universe and place ids (0 means not known yet)."""
    raw = load(root).get("ids", {})
    return {k: int(raw.get(k) or 0) for k in ("test_universe", "test_place", "live_universe", "live_place")}


def ports(root: Path | str | None = None) -> dict:
    raw = load(root).get("ports", {})
    return {"rojo": int(raw.get("rojo") or 34872), "push_bridge": int(raw.get("push_bridge") or 34873)}


def studio_sync(root: Path | str | None = None) -> str:
    return str(game(root).get("studio_sync") or "rojo")


def gate(root: Path | str | None = None) -> dict:
    return load(root).get("gate", {})


# The Studio / integration lock dir lives in tools/coord/lock.py (lock_dir()).
