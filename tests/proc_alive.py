"""Is a process still running? One helper for the tests that end processes (v0.181.366).

Before, two tests had their own copy, and both counted a process as running when its
/proc/<pid>/stat could not be read. A zombie answers kill(0) until init reaps it; reaped
between kill(0) and the read, it counted as running (the "Platform (ubuntu-24.04)" flake of
2026-12-21: the loop saw a zombie, the last look saw a read error). Now a failed read asks
kill(0) again."""
from __future__ import annotations

import os
import subprocess


def alive(pid: int, windows: bool | None = None) -> bool:
    """True while `pid` runs. A zombie (ended, not reaped yet) counts as ended (Linux)."""
    if (os.name == "nt") if windows is None else windows:
        r = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True,
                           text=True)
        return any(str(pid) in line.split() for line in r.stdout.splitlines())
    if not _answers(pid):
        return False
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            stat = f.read()
        return stat[stat.rindex(b")") + 2:][:1] not in (b"Z", b"X")
    except (OSError, ValueError):
        # reaped since kill(0) answered, or no /proc on this system: ask again
        return _answers(pid)


def _answers(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:                 # another user's process: it exists
        return True
    return True
