"""One holder at a time for the training stores (v0.181.297).

The dataset worker (training_prep.py, a process of its own) writes the prepared
store and the dataset folder; the archive (training_archive.py, a thread) copies
them. Run side by side, the archive copied a half-written train.jsonl and four
prepared files from four different moments (raw rows pointing at text the copied
blobs file did not hold yet). Now each takes this lock for its whole run and the
other one waits for its next turn.

The worker's hold ends when its process does: `acquire("prep", alive=running)`
keeps the hold for as long as `alive()` says the process is there, so a worker
that was killed (a router restart, a crash) never leaves the lock taken.
"""

from __future__ import annotations

import threading
import time
from typing import Callable, Optional

_mu = threading.Lock()
_holder: dict = {"name": "", "since": 0.0, "alive": None}


def _live() -> str:
    """The current holder's name, '' when free (a holder whose process ended is gone)."""
    name, alive = _holder["name"], _holder["alive"]
    if name and alive is not None:
        try:
            if not alive():
                _holder.update(name="", since=0.0, alive=None)
                return ""
        except Exception:                                         # noqa: BLE001
            _holder.update(name="", since=0.0, alive=None)
            return ""
    return name


def acquire(name: str, alive: Optional[Callable[[], bool]] = None) -> bool:
    """Take the lock for `name` ("prep" or "archive"). False when the other holds it.
    Taking it again under the same name refreshes `alive`."""
    with _mu:
        cur = _live()
        if cur and cur != name:
            return False
        _holder.update(name=name, since=_holder["since"] if cur == name else time.time(),
                       alive=alive)
        return True


def set_alive(name: str, alive: Optional[Callable[[], bool]]) -> None:
    with _mu:
        if _holder["name"] == name:
            _holder["alive"] = alive


def release(name: str) -> None:
    with _mu:
        if _holder["name"] == name:
            _holder.update(name="", since=0.0, alive=None)


def holder() -> str:
    with _mu:
        return _live()


def status() -> dict:
    with _mu:
        name = _live()
        return {"holder": name, "since": _holder["since"] if name else None}
