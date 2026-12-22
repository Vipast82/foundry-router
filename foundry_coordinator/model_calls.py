"""One-shot model calls that never hold the coordinator's tick (v0.181.372).

A visual review, an asset judge or the judge of a disputed finding can take minutes. The call
was made inside the tick, so until it answered no other project, track, gate or operator action
was handled. Here the call runs on a thread of its own: the step that wants it ends with
`Pending`, and comes back for the answer on a later tick.

The step that asks must be safe to run again: nothing it writes before the answer may count
twice. The store stays with the tick's thread; the threads only make the call. A restart loses
the calls in flight; each caller's own operation record says whether one may be made again.
"""

from __future__ import annotations

import threading
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeout
from typing import Callable

WAIT_S = 2.0                         # a quick answer is taken in the same tick (as bg_checks)
KEEP = 60                            # answers nobody came back for


class Pending(Exception):
    """The call still runs: end this step, come back next tick."""


class ModelCalls:
    def __init__(self) -> None:
        self._calls: dict[tuple, Future] = {}
        self._lock = threading.Lock()

    def running(self, *prefix) -> bool:
        """Does a call whose key starts with `prefix` still run?"""
        with self._lock:
            return any(k[:len(prefix)] == prefix and not f.done()
                       for k, f in self._calls.items())

    def has(self, *prefix) -> bool:
        """Is there a call whose key starts with `prefix`, running or with its answer unread?"""
        with self._lock:
            return any(k[:len(prefix)] == prefix for k in self._calls)

    def started(self, key: tuple) -> bool:
        """Was this call made by this process, and its answer not dropped yet?"""
        with self._lock:
            return key in self._calls

    def get(self, key: tuple, fn: Callable, wait_s: float = WAIT_S):
        """fn's answer, or its error; Pending while it runs. fn is called once per key: the
        answer stays until done(key), an error is forgotten once it was raised."""
        with self._lock:
            fut, new = self._calls.get(key), False
            if fut is None:
                fut = self._calls[key] = Future()
                new = True
                over = [k for k, f in self._calls.items() if f.done()]
                for k in over[:max(0, len(over) - KEEP)]:
                    self._calls.pop(k)
        if new:
            # a daemon: a call without an answer never keeps a stopped coordinator alive
            threading.Thread(target=self._run, args=(fut, fn), name="model-call",
                             daemon=True).start()
        try:
            return fut.result(timeout=wait_s if new else 0)
        except FutureTimeout:
            if not fut.done():
                raise Pending(str(key[-1])) from None
            self.done(key)                       # the call itself timed out
            raise
        except BaseException:
            self.done(key)
            raise

    @staticmethod
    def _run(fut: Future, fn: Callable) -> None:
        try:
            fut.set_result(fn())
        except BaseException as e:                                # noqa: BLE001
            fut.set_exception(e)

    def done(self, key: tuple) -> None:
        with self._lock:
            self._calls.pop(key, None)


def of(c) -> ModelCalls:
    """The coordinator's calls."""
    m = getattr(c, "model_calls", None)
    if not isinstance(m, ModelCalls):
        m = c.model_calls = ModelCalls()
    return m
