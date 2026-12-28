"""Ports picked, not fixed (Roblox game factory plan 9.2 item 4, v0.181.314).

A new workstation's client, Kilo and OpenCode take their usual port when it is free, and the
next free one when something else already listens there (a second client of the same user, a
leftover program). The pick is made once, on the first install (no client.toml yet): client.toml
gets the picked ports and the project's project.toml its Kilo URL. A re-run never moves a port
that is already set. Rojo is not moved: the coordinator's Rojo check and the Studio gate read
the port from the game's default.project.json, so a Rojo port in use is reported as a clash, as
before. The gate's push bridge port stays what the game's game.toml says.

Free means nothing accepts a connection on 127.0.0.1 at that port and it can be bound there.
"""

from __future__ import annotations

import os
import socket
from typing import Callable, Iterable

# the usual ports, and the ranges a pick must stay out of: a Kilo daemon / Kilo console scans
# 4097-4116 (agent_backends, why OpenCode moved to 4120 in v0.181.303)
DEFAULTS = {"client": 47811, "kilo": 4096, "opencode": 4120, "rojo": 34872, "push_bridge": 34873}
AVOID = set(range(4097, 4117))
SPAN = 40                       # how far past the usual port a pick looks


def in_use(port: int, host: str = "127.0.0.1") -> bool:
    """Something listens on host:port (or, for 127.0.0.1, on [::1]:port), or the port cannot be
    bound there."""
    for h in ((host, "::1") if host == "127.0.0.1" else (host,)):
        try:
            with socket.create_connection((h, port), timeout=0.3):
                return True
        except OSError:
            pass
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):            # Windows: no sharing
            s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        s.bind((host, port))
        return False
    except OSError:
        return True
    finally:
        s.close()


def ours(pid) -> bool:
    """`pid` is this process or one it started (the Setup wizard's own client, the Kilo and
    OpenCode servers it runs). Without psutil only this process counts."""
    if not pid:
        return False
    if pid == os.getpid():
        return True
    try:
        import psutil
        return any(p.pid == os.getpid() for p in psutil.Process(pid).parents())
    except Exception:                                            # noqa: BLE001
        return False


def busy_for_us(port: int) -> bool:
    """in_use, except a port this client or something it started listens on."""
    if not in_use(port):
        return False
    try:
        from .probe import port_owner_pid
        return not ours(port_owner_pid(port))
    except Exception:                                            # noqa: BLE001
        return True


def pick(default: int, taken: Iterable[int] = (), busy: Callable[[int], bool] = in_use,
         span: int = SPAN) -> int:
    """`default` when free, else the next free port after it (skipping AVOID and `taken`, the
    ports this install already gave out). The default itself when none is free in the span:
    the component then reports the clash, as it always did."""
    taken = set(taken)
    for p in [default] + list(range(default + 1, default + span + 1)):
        if p in taken or (p != default and p in AVOID) or p > 65535:
            continue
        if not busy(p):
            return p
    return default


def pick_all(wanted: dict, busy: Callable[[int], bool] = in_use) -> dict:
    """{name: port} for the names in `wanted` ({name: usual port}), in order, never twice."""
    out: dict = {}
    for name, default in wanted.items():
        out[name] = pick(int(default), out.values(), busy)
    return out
