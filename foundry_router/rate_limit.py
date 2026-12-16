"""Small per-actor rate limits for user-facing writes (v0.181.339, gap audit item 30).

My account's slot moves and agent shares, and the Inbox's slot "Check again", each start work
on the router or a coordinator. A page left open with a stuck button, or a script, should not
start that work many times a minute.
"""

from __future__ import annotations

import threading
import time

_LOCK = threading.Lock()
_HITS: dict = {}
MAX_KEYS = 2048


def allow(what: str, actor: str, per_minute: int, clock=time.monotonic) -> bool:
    """True when `actor` may do `what` now (at most `per_minute` in any 60 seconds)."""
    now = clock()
    key = (str(what), str(actor))
    with _LOCK:
        if len(_HITS) > MAX_KEYS:
            for k in [k for k, v in _HITS.items() if not v or now - v[-1] >= 60]:
                _HITS.pop(k, None)
        hits = [t for t in _HITS.get(key, ()) if now - t < 60]
        if len(hits) >= max(1, int(per_minute)):
            _HITS[key] = hits
            return False
        hits.append(now)
        _HITS[key] = hits
    return True


def reset() -> None:
    with _LOCK:
        _HITS.clear()
