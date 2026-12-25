"""Keys by name: which variables hold one, and a process that keeps its own to itself.

A child process gets its parent's whole environment unless it is told otherwise. The coordinator
starts a project's checks, hooks, gate scripts and commands; the client starts the agent servers;
none of them needs the keys of the others. So:

- `hold()` takes the keys out of this process's environment and keeps them in memory. `get()` reads
  one, from the environment first. Everything started afterwards starts without them.
- `without()` is an environment for one child: the given one without any key but those named.

Names only: nothing here logs or returns a value to a page."""
from __future__ import annotations

import os
import re
from typing import Iterable, Optional

# a Foundry, Kilo or OpenCode variable with KEY, TOKEN, PASSWORD or SECRET as a word of its name
_KEY = re.compile(r"^(?:FOUNDRY|KILO|OPENCODE)_(?:[A-Z0-9]+_)*(?:KEY|TOKEN|PASSWORD|SECRET)(?:_[A-Z0-9]+)*$",
                  re.IGNORECASE)
# ... that says where a key is, how it is kept, or how many tokens a model may write
_NOT_ONE = re.compile(r"_(?:FILE|PATH|DIR|URL|ENV|STORE|NAME|MAX|LIMIT)$", re.IGNORECASE)
_NAMED = re.compile(r"(?:password|key|token|secret)_env$", re.IGNORECASE)
_HELD: dict = {}


def _n(name) -> str:
    """A variable's name as os.environ lists it: Windows has them in upper case and takes any."""
    return str(name or "").upper() if os.name == "nt" else str(name or "")


def but(names: Iterable[str], *not_these: str) -> set:
    """`names` without `not_these`, compared as this system compares variable names."""
    drop = {_n(n) for n in not_these}
    return {n for n in names if _n(n) not in drop}


def named(table) -> set:
    """Every variable a settings table (a project's profile) names as a secret: the values of
    its `*_env` settings that are a password, a key or a token."""
    out: set = set()
    if isinstance(table, dict):
        for k, v in table.items():
            if isinstance(v, str) and v and _NAMED.search(str(k)):
                out.add(v)
            out |= named(v)
    elif isinstance(table, list):
        for v in table:
            out |= named(v)
    return out


def is_key(name: str) -> bool:
    n = str(name or "")
    return bool(_KEY.match(n)) and not _NOT_ONE.search(n)


def hold(also: Iterable[str] = ()) -> list:
    """Move every key out of os.environ into this process's memory: those `is_key` knows and
    those named in `also` (a profile may name its variables as it likes). The names moved."""
    also = {_n(n) for n in also if n}
    names = [n for n in list(os.environ) if is_key(n) or _n(n) in also]
    for n in names:
        _HELD[_n(n)] = os.environ[n]        # kept first, so a reader on another thread finds it
        os.environ.pop(n, None)
    return sorted(names)


def get(name: str, default: str = "") -> str:
    """The value of a variable that may hold a key: the environment's, else the one held."""
    if not name:
        return default
    return os.environ.get(name) or _HELD.get(_n(name)) or default


def held() -> dict:
    """What `hold` took, for the one child that does this process's own work elsewhere (the
    training import) and starts nothing a project wrote."""
    return dict(_HELD)


def without(env: Optional[dict] = None, keep: Iterable[str] = ()) -> dict:
    """`env` (this process's when None) without its keys, except the names in `keep`."""
    keep = {_n(n) for n in keep}
    src = os.environ if env is None else env
    return {k: v for k, v in src.items() if _n(k) in keep or not is_key(k)}
