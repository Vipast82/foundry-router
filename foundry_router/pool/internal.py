"""Internal Backend Pool: health checks, priority-ordered failover, discovery.

Priority semantics (§4.3): failover ordering among backends capable of serving
the *same* logical model — not a ranking across categorically different ones.
The two Ollama entries compete for the same local models; Meridian's priority
is mostly inert until a second Claude-capable backend exists (two-subscription
household, or OpenRouter as a window-exhausted fallback).
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Callable, Optional

import httpx

from ..config import BackendConfig, BackendPoolConfig
from ..db import Database
from ..errors import describe_exception
from ..livecount import BURST, Count, meter_of, note_whole
from ..openrouter import is_openrouter, visible as openrouter_visible
from .base import AllBackendsFailed, BackendPool
from . import caching
from .protocols import BaseProtocol, ChatResult, ProtocolError, make_protocol

log = logging.getLogger(__name__)

# v0.181.291: the backend answered and refused THIS request - a safety filter, a
# content policy, a malformed or oversized request. Meridian wraps Opus 5.5's
# "safeguards flagged this message" in an HTTP 500; six of those in a row took
# Meridian, and every Claude model with it, out of the pool, though Meridian was
# up and answering everything else. Such a call still moves on to the next
# backend, but it is not evidence that this backend is down.
_REFUSAL_MARKERS = ("safeguards flagged", "/legal/aup", "acceptable use policy",
                    "usage policy", "content policy", "content_policy", "content_filter",
                    "content management policy", "responsibleaipolicyviolation",
                    "flagged as potentially violating", "prompt was blocked",
                    "prompt is too long", "context length exceeded",
                    "maximum context length", "context_length_exceeded")
# answered, but the request itself was wrong: bad payload, too large, unprocessable
_REQUEST_STATUSES = {400, 413, 422}
# v0.181.425: the plan behind this connection does not have this model. Meridian answers an ordinary
# error for it; the other models there go on working
_NOT_IN_PLAN = ("requires usage credits", "usage credits are required")
NOT_IN_PLAN_S = 3600.0
# ... or not for a prompt this long: only that call goes on elsewhere, shorter ones stay
_NOT_THIS_LONG = ("long context beta is not yet available", "extra usage is required", "extra usage refusal")


def not_in_plan(detail: str) -> bool:
    low = str(detail or "").lower()
    return any(k in low for k in _NOT_IN_PLAN) and not not_this_long(low)


def not_this_long(detail: str) -> bool:
    low = str(detail or "").lower()
    return any(k in low for k in _NOT_THIS_LONG)


# how such a call starts its detail in the usage ledger, so the health view can
# tell it from a backend failing (v0.181.292)
REFUSED = "refused: "


def refused_request(detail: str) -> bool:
    """True when a failed call's error is the backend refusing this request,
    not the backend failing; such calls do not count toward taking it out."""
    import re
    low = str(detail or "").lower()
    if "credit balance" in low:        # Anthropic's HTTP 400 for an account out of credit
        return False
    if not_in_plan(low) or not_this_long(low) or any(k in low for k in _REFUSAL_MARKERS):
        return True
    m = re.search(r"\bhttp (\d{3})\b", low)
    return bool(m) and int(m.group(1)) in _REQUEST_STATUSES


def rate_limited(detail: str) -> bool:
    """HTTP 429: the backend answered and asked to wait. The call fails over, and it does not
    count toward taking the backend out of rotation (v0.181.368)."""
    import re
    m = re.search(r"\bhttp (\d{3})\b", str(detail or "").lower())
    return bool(m) and int(m.group(1)) == 429


# how often a queued streaming call reports its place in the queue
QUEUE_REPORT_SECONDS = 5.0


@dataclass
class BackendState:
    config: BackendConfig
    protocol: BaseProtocol
    healthy: bool = False
    ever_checked: bool = False
    consecutive_failures: int = 0
    cooldown_until: float = 0.0        # time.monotonic() deadline
    models: list[str] = field(default_factory=list)
    refused: dict = field(default_factory=dict)      # model -> (until when, why): not in its plan
    last_error: str = ""
    last_ok: float = 0.0
    busy: int = 0                      # calls in flight on THIS backend right now
    # v0.181.213: generations failing while the model list still answers.
    # A listing check cannot clear these - only a generation that succeeds
    # (or the operator) can - because a backend that lists its models in 2 ms
    # and fails every generation is not healthy (Meridian, 2026-11-20).
    live_failures: int = 0             # consecutive failed GENERATIONS
    failing_live: bool = False         # taken out of rotation by those
    listing_ok: Optional[bool] = None  # the last model-list check


def usable(s) -> bool:
    """In rotation, or due its trial call: what a route asks instead of `healthy` (v0.181.368).
    A backend taken out for failing generations whose cooldown is over is due one: the next call
    that would use it is the trial. Until this release every route asked for healthy backends
    only, so the trial never came, and a paid backend (no automatic probes) stayed out until
    someone reset it."""
    return bool(s.healthy or (getattr(s, "failing_live", False)
                              and time.monotonic() >= getattr(s, "cooldown_until", 0.0)))


class QueueTimeout(Exception):
    pass


@dataclass
class _Waiter:
    fut: Any
    client: str
    cls: str
    since: float
    info: dict = field(default_factory=dict)
    loop: Any = None            # the loop the waiter sleeps on (v0.181.296)


def _this_loop():
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


class FairGate:
    """At most `capacity` calls on one backend at a time. Callers beyond that
    wait. A freed slot goes to the best queue class waiting (queue_class.py:
    A interactive, B required, C optional, D background, with aging), then to
    the next CLIENT in turn inside that class (round robin), first in first
    out within a client, so one client's burst can't starve another.

    v0.181.296: callers come from more than one event loop - benchmarks run on
    their own asyncio.run() loop in a thread (loopclient.py) beside the server's.
    A slot freed on one loop was handed to a waiter on another with
    fut.set_result(), which does not wake that loop: the waiter slept on until its
    own timeout, holding the slot, the backend idle (every Strata eqbench case
    after a health probe or a chat call waited 300 s). The state is now under a
    lock and a slot goes to another loop's waiter through call_soon_threadsafe."""

    def __init__(self, capacity: int):
        self.capacity = max(1, int(capacity))
        self.active = 0
        self.waiters: list[_Waiter] = []        # arrival order
        self.order: deque = deque()             # clients, in turn order
        self.served_from_queue = 0
        self.timeouts = 0
        self._lock = threading.RLock()

    def waiting_count(self) -> int:
        return len(self.waiters)

    @property
    def waiting(self) -> dict:
        """client -> how many of its calls wait (status / older callers)."""
        out: dict = {}
        with self._lock:
            for w in list(self.waiters):
                out[w.client] = out.get(w.client, 0) + 1
        return out

    async def acquire(self, client: str, timeout: float, cls: str = "A",
                      info: Optional[dict] = None) -> float:
        """Seconds waited. Raises QueueTimeout."""
        loop = asyncio.get_running_loop()
        with self._lock:
            if self.active < self.capacity and not self.waiters:
                self.active += 1
                return 0.0
            fut = loop.create_future()
            t0 = time.monotonic()
            w = _Waiter(fut, client, cls or "A", t0, dict(info or {}), loop=loop)
            self.waiters.append(w)
            if client not in self.order:
                self.order.append(client)
        try:
            await asyncio.wait_for(asyncio.shield(fut), timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError) as e:
            with self._lock:
                arrived = fut.done() and not fut.cancelled()
                if not arrived:
                    # a slot already on its way from another loop finds the future
                    # cancelled and passes itself on (_grant)
                    fut.cancel()
                    self._forget(w)
            if arrived:
                self.release()                  # the slot arrived just as we gave up
            if isinstance(e, asyncio.TimeoutError):
                self.timeouts += 1
                raise QueueTimeout(f"waited {int(timeout)}s for a free slot") from None
            raise
        return time.monotonic() - t0

    def _forget(self, w: _Waiter) -> None:
        if w in self.waiters:
            self.waiters.remove(w)
        if not any(x.client == w.client for x in self.waiters):
            try:
                self.order.remove(w.client)
            except ValueError:
                pass

    def _ordered(self) -> list[_Waiter]:
        """Waiters in the order they will be served: class (aged), then the
        clients' turn order, then arrival."""
        from .. import queue_class
        now = time.monotonic()
        turn = {c: i for i, c in enumerate(self.order)}
        left = sorted(self.waiters, key=lambda w: (queue_class.rank(w.cls, now - w.since),
                                                    w.since))
        out: list[_Waiter] = []
        while left:
            best = queue_class.rank(left[0].cls, now - left[0].since)
            tier = [w for w in left if queue_class.rank(w.cls, now - w.since) == best]
            left = [w for w in left if w not in tier]
            # round robin between the clients of this tier
            per: dict = {}
            for w in tier:
                per.setdefault(w.client, deque()).append(w)
            clients = sorted(per, key=lambda c: turn.get(c, len(turn)))
            while clients:
                for c in list(clients):
                    out.append(per[c].popleft())
                    if not per[c]:
                        clients.remove(c)
        return out

    def ahead_of(self, fut) -> int:
        """How many waiters are served before the one holding `fut`."""
        with self._lock:
            for i, w in enumerate(self._ordered()):
                if w.fut is fut:
                    return i
        return 0

    def release(self) -> None:
        here = _this_loop()
        with self._lock:
            for w in self._ordered():
                self.waiters.remove(w)
                # its client goes to the back of the line for its next waiter
                try:
                    self.order.remove(w.client)
                except ValueError:
                    pass
                if any(x.client == w.client for x in self.waiters):
                    self.order.append(w.client)
                if w.fut.done():
                    continue                    # gave up already
                if w.loop is None or w.loop is here:
                    w.fut.set_result(True)      # slot handed over: active unchanged
                    self.served_from_queue += 1
                    return
                try:
                    # another loop: wake it (v0.181.296); set_result from here
                    # left it asleep until its own timeout, holding the slot
                    w.loop.call_soon_threadsafe(self._grant, w)
                except RuntimeError:
                    continue                    # its loop has closed: next waiter
                self.served_from_queue += 1
                return
            self.active = max(0, self.active - 1)

    def _grant(self, w: _Waiter) -> None:
        """On the waiter's own loop: take the slot, or pass it on when the waiter
        gave up while the slot was on its way."""
        with self._lock:
            if not w.fut.done():
                w.fut.set_result(True)
                return
        self.release()

    def status(self) -> dict:
        from .. import queue_class
        now = time.monotonic()
        with self._lock:
            ordered = self._ordered()
        by_class: dict = {}
        for w in ordered:
            by_class[w.cls] = by_class.get(w.cls, 0) + 1
        return {"capacity": self.capacity, "active": self.active,
                "waiting": self.waiting,
                "waiting_total": self.waiting_count(),
                "by_class": by_class,
                "waiters": [{"position": i + 1, "client": w.client, "class": w.cls,
                             "counts_as": queue_class.effective(w.cls, now - w.since),
                             "waited_s": round(now - w.since, 1),
                             "persona": w.info.get("persona") or "",
                             "session": w.info.get("session") or ""}
                            for i, w in enumerate(ordered)],
                "oldest_wait_s": round(now - min(w.since for w in ordered), 1) if ordered else 0,
                "served_from_queue": self.served_from_queue, "timeouts": self.timeouts}


def _estimate(messages, model: str) -> int:
    from ..budget import estimate_tokens
    return estimate_tokens(messages, model)


def _longest(conf, model: str, options, max_tokens, think) -> int:
    """The longest answer a call as asked can have (0 = it names none)."""
    n = 0
    for v in ((options or {}).get("num_predict"), max_tokens):
        try:
            if int(v or 0) > 0:
                n = int(v)
                break
        except (TypeError, ValueError):
            pass
    if think and getattr(conf, "type", "") in ("anthropic-api", "anthropic-compatible"):
        from .. import thinking
        block = thinking.claude_thinking_for(model, think, n or 4096)
        if block is not None:              # its thinking comes on top (protocols.py)
            n = max(n, int(block[1] or 0))
    return n


class InternalPool(BackendPool):
    def __init__(self, backends: list[BackendConfig], pool_cfg: BackendPoolConfig,
                 client: httpx.AsyncClient, db: Database):
        self.cfg = pool_cfg
        self.db = db
        self.client = client
        # Budget ledger (budget.py), set by Services: every call is reserved
        # before it is sent and settled after. None = no budget enforcement.
        self.ledger = None
        self.gates: dict[str, FairGate] = {}
        from ..connections import Models
        self.plan_models = Models(db)         # what the subscriptions serve, also while down
        for b in backends:
            self.plan_models.remember(b)
        self.book = caching.Book()            # which conversation a call goes on with
        self.backends: dict[str, BackendState] = {}
        # Disabled backends are kept only for the status list: nothing probes,
        # routes to, or raises alerts about them.
        self.disabled: list[BackendConfig] = [b for b in backends
                                              if not getattr(b, "enabled", True)]
        for b in backends:
            if not getattr(b, "enabled", True):
                continue
            self.backends[b.name] = BackendState(
                config=b, protocol=make_protocol(b.type, b.url, b.api_key, client,
                                                 flavor=getattr(b, "effective_flavor", None),
                                                 meridian_profile=getattr(b, "meridian_profile", None),
                                                 meridian_agent=getattr(b, "meridian_agent", None)))
        for b in backends:
            st = self.backends.get(b.name)
            if st is not None and b.type == "anthropic-api":
                st.protocol.cache_ttl = getattr(b, "cache_ttl", "1h") or "1h"
        self._listeners: list[Callable[[], None]] = []
        self._health_task: Optional[asyncio.Task] = None
        self._loaded: set[str] = set()   # VRAM-resident models, cached (see loaded_models)
        self._loaded_ts: float = 0.0
        self._LOADED_TTL = 8.0
        # Live in-flight model calls: model -> {count, since}. Incremented around
        # every chat/chat_stream so Foundry knows which models are actively
        # generating right now (vs merely loaded) — the basis for activity
        # reporting and, later, load-aware routing.
        self._inflight: dict[str, dict] = {}
        self._metrics: list[dict] = []   # engine /metrics snapshot (see server_metrics)
        self._metrics_ts: float = 0.0
        self._METRICS_TTL = 2.0

    # -- lifecycle ----------------------------------------------------------------

    async def start(self) -> None:
        self._health_task = asyncio.create_task(self._health_loop())    # sleeps first
        await self.check_all()  # synchronous first pass so startup has a model map

    def keep_states(self, old) -> None:
        """This pool replaces `old`: a backend whose settings are the same keeps its health,
        breaker, busy count and queue, because the old pool's calls still run on it."""
        self.book = getattr(old, "book", None) or self.book
        for name, s in self.backends.items():
            was = (getattr(old, "backends", None) or {}).get(name)
            if was is None or (was is not s and (was.config is s.config or was.config != s.config)):
                continue
            self.backends[name] = was
            if name in old.gates:
                self.gates[name] = old.gates[name]

    async def stop(self) -> None:
        if self._health_task:
            self._health_task.cancel()
            try:
                await self._health_task
            except asyncio.CancelledError:
                pass

    async def _health_loop(self) -> None:
        while True:
            await asyncio.sleep(self.cfg.health_check_interval_seconds)
            try:
                await self.check_all()
            except Exception:
                log.exception("health check sweep failed")

    async def check_all(self) -> None:
        results = await asyncio.gather(
            *(self._check_backend(s) for s in self.backends.values()),
            return_exceptions=True)
        if any(r is True for r in results):
            self._notify()

    async def _check_backend(self, s: BackendState) -> bool:
        """Health check = model discovery (§4.3: discovery is the default for
        every backend type). Returns True if observable state changed."""
        changed = False
        try:
            models = await s.protocol.list_models()
        except Exception as e:
            # Busy is not down: a server grinding through a huge prompt (llama.cpp
            # prefilling 100k+ tokens) can be too busy to answer a model-list
            # probe in time. While it has calls in flight, a probe TIMEOUT is not
            # counted — only a refused/reset connection (the process really gone)
            # is. Otherwise the next request is routed away mid-task.
            if s.busy > 0 and isinstance(e, (httpx.TimeoutException, asyncio.TimeoutError)):
                s.last_error = (f"health probe timed out while busy with {s.busy} "
                                f"call(s) — not counted as a failure")
                return False
            # No discoverable list. For a backend with a configured fallback
            # `models:` list, a failed *list* call is not by itself proof the
            # backend is down — but we have no cheaper liveness probe that
            # works across all three protocols, so treat it as a failed check
            # and rely on failure_threshold to absorb blips.
            s.listing_ok = False
            changed = self._record_failure(s, f"discovery failed: {describe_exception(e)}")
            if s.config.models and s.healthy:
                s.models = s.config.served(s.config.models)
            return changed

        if is_openrouter(s.config):
            # OpenRouter lists every model it sells: serve the picked ones it still lists
            models = openrouter_visible(s.config, models)
        elif not models and s.config.models:
            models = list(s.config.models)
        models = s.config.served(models)     # v0.181.425: what the owner keeps off this connection
        s.listing_ok = True
        self.plan_models.note(s.config, models)
        if s.failing_live:
            # It answers its model list and fails its generations. The list is
            # the cheaper evidence and must not overrule the dearer one: until
            # 2026-11-20 every 15 s check reset the failure count and marked it
            # healthy, so Meridian failed 58 of 58 calls for 32 minutes with
            # its breaker closed. Models are refreshed; health is not.
            if set(models) != set(s.models):
                changed = True
            s.models = models
            s.ever_checked = True
            return changed
        if not s.healthy or not s.ever_checked:
            changed = True
            if s.ever_checked:
                self.db.log_event("info", "backend_pool",
                                  f"backend {s.config.name} is back online")
        if set(models) != set(s.models):
            changed = True
        s.models = models
        s.healthy = True
        s.ever_checked = True
        s.consecutive_failures = 0
        s.last_error = ""
        s.last_ok = time.monotonic()
        return changed

    def _record_failure(self, s: BackendState, error: str, live: bool = False) -> bool:
        """Shared by health checks and live-call failures. State only flips to
        unhealthy after failure_threshold consecutive failures — this same
        threshold is Tool Sync's removal grace period (§4.2).

        `live` = a generation failed. Those are also counted on their own,
        where a passing model-list check cannot reset them (v0.181.213)."""
        s.consecutive_failures += 1
        s.last_error = error[:300]
        s.ever_checked = True
        if live:
            s.live_failures += 1
            if s.failing_live:
                # the trial call after a cooldown failed too: out again
                s.cooldown_until = time.monotonic() + self.cfg.cooldown_seconds
                return False
            if s.live_failures >= self.cfg.failure_threshold:
                was = s.healthy
                s.healthy = False
                s.failing_live = True
                s.cooldown_until = time.monotonic() + self.cfg.cooldown_seconds
                self.db.log_event(
                    "warning", "backend_pool",
                    f"backend {s.config.name} taken out of rotation: {s.live_failures} "
                    f"generations failed in a row", error)
                return was
        if s.healthy and s.consecutive_failures >= self.cfg.failure_threshold:
            s.healthy = False
            s.cooldown_until = time.monotonic() + self.cfg.cooldown_seconds
            self.db.log_event("warning", "backend_pool",
                              f"backend {s.config.name} marked unhealthy", error)
            return True
        return False

    def _live_ok(self, s: BackendState) -> None:
        """A generation succeeded: the only evidence that puts a backend taken
        out for failing generations back in rotation (v0.181.213)."""
        s.consecutive_failures = 0
        s.live_failures = 0
        if s.failing_live:
            s.failing_live = False
            s.healthy = True
            s.last_error = ""
            s.cooldown_until = 0.0
            self.db.log_event("info", "backend_pool",
                              f"backend {s.config.name} is generating again")
            self._notify()

    # -- listeners -------------------------------------------------------------------

    def add_state_listener(self, callback: Callable[[], None]) -> None:
        self._listeners.append(callback)

    def _notify(self) -> None:
        for cb in self._listeners:
            try:
                cb()
            except Exception:
                log.exception("pool state listener failed")

    def _claim_trial(self, s: BackendState) -> None:
        """One trial at a time: a call on a backend that is out holds the others off for another
        cooldown. Its success puts the backend back at once (_live_ok)."""
        if s.failing_live:
            s.cooldown_until = time.monotonic() + self.cfg.cooldown_seconds

    # -- resolution --------------------------------------------------------------------

    def _candidates(self, model: str, every: bool = False) -> list[BackendState]:
        """Backends serving `model`, best-first: healthy by priority, then
        unhealthy-but-past-cooldown as a last resort (a live request is as good
        a retry probe as any)."""
        now = time.monotonic()
        healthy, retryable = [], []
        for s in self.backends.values():
            if model not in s.models and model not in s.config.models or s.config.skips(model) \
                    or self.refused_now(s, model):
                continue
            if s.healthy:
                healthy.append(s)
            elif now >= s.cooldown_until:
                retryable.append(s)
        healthy.sort(key=lambda s: -s.config.priority)
        retryable.sort(key=lambda s: -s.config.priority)
        out = healthy + retryable
        # v0.181.310 agent assignments (agent_guard.py): a bound session never reaches a
        # backend in a group its project has no assignment for (empty while enforce is off)
        # and v0.181.426 what a user may reach (user_access.py)
        from ..agent_guard import closed_now
        closed = closed_now(model)
        if closed:
            out = [s for s in out if s.config.name not in closed]
        if any(self._per_use(s) for s in out):
            plans = self._plans()
            out = [s for s in out if not self._held_by(s.config, model, plans)]
        from ..request_context import backend_pin
        pin = backend_pin()
        if len(out) > 1 and callable(getattr(self, "account_order", None)):
            # v0.181.425: the next Claude account (claude_accounts.py)
            out = self.account_order(model, out, open_only=not every and pin in (None, "", "*first"))
        if pin == "*first":
            return out if every else out[:1]
        if pin:
            return [s for s in out if s.config.name == pin]
        return out

    @staticmethod
    def refused_now(s: BackendState, model: str) -> str:
        """Why this model is out on this connection for a while ("" = it is not)."""
        until, why = (getattr(s, "refused", None) or {}).get(model) or (0.0, "")
        return why if time.monotonic() < until else ""

    def _not_in_plan(self, s: BackendState, model: str, detail: str) -> None:
        s.refused[model] = (time.monotonic() + NOT_IN_PLAN_S, detail[:200])
        self.db.log_event("warning", "backend_pool",
                          f"{model} is out on {s.config.name} for an hour: its plan does not have "
                          "it. Its other models go on", detail[:500])

    @staticmethod
    def _prompt_size(candidates: list, messages, tools, model: str) -> int:
        """The prompt with its tool definitions, counted only when a connection has a limit for it."""
        from ..context_guard import estimate
        return estimate(messages, tools, model) if any(
            getattr(s.config, "max_prompt_tokens", None) for s in candidates) else 0

    @staticmethod
    def _too_long(s: BackendState, est: int) -> str:
        most = getattr(s.config, "max_prompt_tokens", None)
        return f"it takes {most:,} tokens and this has about {est:,}" if most and est > most else ""

    @staticmethod
    def _per_use(s: BackendState) -> bool:
        from ..connections import per_use
        return per_use(s.config) or bool(getattr(s.config, "no_plan", False))

    def _held_by(self, b, model: str, plans=None) -> list[str]:
        """The subscriptions, whether they answer or not, for which this connection does not take
        a call for the model: it is paid per use, and they serve the model too, or it is one of
        Claude and they are for Claude (connections.py)."""
        from ..connections import billed, claude_at, same_name
        if not billed(b, model):
            return []
        plans = self._plans() if plans is None else plans
        claude, name = bool(plans and claude_at(b, model)), same_name(model)
        return [n for n, ms, has in plans if name in ms or (claude and has)]

    def _plans(self) -> list[tuple[str, set[str], bool]]:
        """[(a subscription, the models it serves, is it one for Claude)]. A Claude subscription
        that was in the list and is not any more counts on ("gone")."""
        if self.cfg.paid_may_take_over:
            return []
        from ..connections import is_plan
        out = []
        for b, now in [*((s.config, s.models) for s in self.backends.values()),
                       *((b, []) for b in self.disabled)]:
            if is_plan(b):
                known = self.plan_models.of(b, now)
                out.append((b.name, known, self.plan_models.claude(b, known)
                            or self.plan_models.knows(b)))
        if self.plan_models.had and not any(has for _, _, has in out):
            out.append((self.plan_models.had, set(), "gone"))
        return out

    def blocked(self, b, model: str, plans=None) -> str:
        """Why this connection does not serve this model ("" = it may)."""
        from ..connections import SETTING, claude_at, same_name
        plans = self._plans() if plans is None else plans
        by = self._held_by(b, model, plans)
        if not by:
            return ""
        off = f"while '{SETTING}' is off (Backends, Add or edit)"
        same = [n for n, ms, _ in plans if same_name(model) in ms]
        if same:
            return (f"{b.name} has {model} too and is paid per use: it does not take over from "
                    f"the subscription {', '.join(same)} {off}")
        what = f"{model} at {b.name} is blocked: it {claude_at(b, model)} and {b.name} is paid per use"
        if any(has == "gone" for n, _, has in plans):
            return (f"{what}. You had the Claude subscription {by[0]}, and nothing takes its place "
                    f"{off}. Switch it on if you pay for Claude by use now")
        return f"{what}, so it stays out beside the subscription {', '.join(by)} {off}"

    def held_back(self, model: str) -> str:
        """Why a paid connection that has this model, or the same one with another tag, does not
        take the call ("" = none does). Without a name: any model that is kept back."""
        plans, base = self._plans(), model.split(":")[0]
        has = [(s.config, m) for s in self.backends.values() for m in {*s.models, *s.config.models}] \
            if plans else []
        for fits in (lambda m: m == model, lambda m: not base or m.split(":")[0] == base):
            for b, m in sorted((x for x in has if fits(x[1])), key=lambda x: x[1]):
                if w := self.blocked(b, m, plans):
                    return w
        return ""

    def _nobody(self, model: str) -> AllBackendsFailed:
        held = self.held_back(model) or "; ".join(
            f"{s.config.name} refused it: {w}" for s in self.backends.values() if (w := self.refused_now(s, model)))
        return self._failed(f"no backend serves model {model!r}" + (f": {held}" if held else ""))

    def _failed(self, text: str) -> AllBackendsFailed:
        """The error a caller gets. One that has only what was given (user_access.py) reads no
        connection's name; the event log keeps the whole text."""
        from ..user_access import plain
        said = plain(text)
        if said != text:
            self.db.log_event("warning", "backend_pool", "a user's call failed", text[:500])
        return AllBackendsFailed(said)

    def available_models(self, lanes: bool = False, every: bool = False) -> dict[str, list[str]]:
        """The models of backends in use, a backend that is due its trial call last. Lane
        backends (lanes.py) are left out unless `lanes` is set: nothing routes to a lane by
        ranking, only by name or divert. `every`: also what is closed to the running call (the
        router's own list of what there is)."""
        out: dict[str, list[str]] = {}
        plans = self._plans()
        from ..user_access import gate
        g = gate()                         # v0.181.426: only what the running call may reach
        for s in sorted(self.backends.values(), key=lambda s: (not s.healthy, -s.config.priority)):
            if not usable(s):
                continue
            if not lanes and getattr(s.config, "lane", False):
                continue
            paid = bool(plans) and self._per_use(s)
            for m in s.models:
                if g is not None and not every and g.why(s.config, m):
                    continue
                if not (paid and self._held_by(s.config, m, plans)):
                    out.setdefault(m, []).append(s.config.name)
        return out

    def backend_info(self, model: str) -> Optional[dict]:
        cands = self._candidates(model)
        if not cands:
            return None
        return self._info(cands[0].config)

    def backend_infos(self, model: str) -> list[dict]:
        """Every backend serving `model`, best-first (a `*first` pin does not cut the list;
        a named pin still does). The strict route budget-checks each one, so a paid API at
        its spend cap hands the same model to a subscription backend that serves it."""
        return [self._info(s.config) for s in self._candidates(model, every=True)]

    def _info(self, c) -> dict:
        # api_key rides along for the guardrails' authenticated quota check —
        # backend_info is internal plumbing, never serialized to the UI.
        return {"name": c.name, "type": c.type, "url": c.url, "api_key": c.api_key,
                "flavor": getattr(c, "effective_flavor", None),
                "lane": bool(getattr(c, "lane", False)),
                "subscription": bool(getattr(c, "is_subscription", False)),
                "call_budget_5h": getattr(c, "call_budget_5h", None),
                "call_budget_daily": getattr(c, "call_budget_daily", None),
                "meridian_profile": getattr(c, "meridian_profile", None),
                "management_key": getattr(c, "management_key", None),
                "management_url": getattr(c, "management_url", None),
                "usage_limit_pct": getattr(c, "usage_limit_pct", None),
                "cache_ttl": getattr(c, "cache_ttl", None)}

    async def loaded_models(self) -> set[str]:
        """Union of models resident in VRAM across healthy ollama backends,
        cached briefly (load state changes on the order of minutes, and this is
        polled per request during candidate shaping)."""
        now = time.monotonic()
        if now - self._loaded_ts < self._LOADED_TTL:
            return self._loaded
        loaded: set[str] = set()
        for s in self.backends.values():
            if s.config.type == "ollama" and s.healthy:
                try:
                    loaded |= set(await s.protocol.loaded_models())
                except Exception:
                    pass          # /api/ps missing/unreachable — just skip it
        self._loaded, self._loaded_ts = loaded, now
        return loaded

    async def loaded_models_detail(self) -> list[dict]:
        """Per-model residency across healthy backends (uncached — the Live view
        wants a fresh number). Each entry carries its backend. Ollama reports
        VRAM bytes via /api/ps; local openai-dialect servers (llama.cpp/unsloth/
        vLLM) report the served model + context via /props but no VRAM bytes."""
        out: list[dict] = []
        for s in self.backends.values():
            if not s.healthy:
                continue
            probe = (s.config.type == "ollama"
                     or hasattr(s.protocol, "loaded_models_detail"))
            if not probe:
                continue
            try:
                for d in await s.protocol.loaded_models_detail():
                    out.append({**d, "backend": s.config.name})
            except Exception:
                pass          # /api/ps or /props missing/unreachable — just skip it
        out.sort(key=lambda d: -(d.get("size_vram") or 0))
        return out

    async def server_metrics(self) -> list[dict]:
        """Engine-level telemetry (KV-cache fill, queue depth, busy slots,
        preemptions, lifetime throughput…) from every healthy llama.cpp / vLLM
        backend, probed concurrently. Cached ~2s: the Live view polls every 2s
        per open tab, and each probe is one or two tiny GETs."""
        now = time.monotonic()
        if now - self._metrics_ts < self._METRICS_TTL:
            return self._metrics
        targets = [s for s in self.backends.values()
                   if s.healthy and hasattr(s.protocol, "server_metrics")]

        async def one(s: BackendState) -> Optional[dict]:
            try:
                m = await s.protocol.server_metrics()
            except Exception as e:
                return {"backend": s.config.name, "flavor": getattr(s.config, "effective_flavor", None),
                        "metrics_ok": False, "metrics_error": describe_exception(e)}
            return {**m, "backend": s.config.name} if m else None

        res = await asyncio.gather(*(one(s) for s in targets))
        self._metrics = sorted((r for r in res if r), key=lambda r: r["backend"])
        self._metrics_ts = now
        return self._metrics

    def backend_status(self) -> list[dict]:
        plans = self._plans()

        def held(s) -> dict:
            why = {m: w for m in s.models if (w := self.blocked(s.config, m, plans))}
            out = {m: w for m in s.refused if (w := self.refused_now(s, m))}
            return {**({"blocked": why} if why else {}), **({"refused": out} if out else {})}
        return [{
            "name": s.config.name, "type": s.config.type, "url": s.config.url,
            "flavor": getattr(s.config, "effective_flavor", None),
            "subscription": bool(getattr(s.config, "is_subscription", False)),
            "priority": s.config.priority, "healthy": s.healthy,
            "consecutive_failures": s.consecutive_failures,
            "models": s.models, "last_error": s.last_error, "busy": s.busy,
            "enabled": True, **held(s),
        } for s in self.backends.values()] + [{
            "name": b.name, "type": b.type, "url": b.url,
            "flavor": getattr(b, "effective_flavor", None), "priority": b.priority,
            "subscription": bool(getattr(b, "is_subscription", False)),
            "healthy": None, "consecutive_failures": 0, "models": [],
            "last_error": "", "busy": 0, "enabled": False,
        } for b in getattr(self, "disabled", [])]

    # -- in-flight tracking ------------------------------------------------------------

    def _inflight_enter(self, model: str, backend: str = "") -> int:
        e = self._inflight.get(model)
        if e:
            e["count"] += 1
        else:
            self._inflight[model] = {"count": 1, "since": time.monotonic()}
        # Per-call record (request id + start), so the Live view can list each
        # call with the same id and clock the client's status line uses.
        from .. import request_context
        self._call_seq = getattr(self, "_call_seq", 0) + 1
        calls = getattr(self, "_calls", None)
        if calls is None:
            calls = self._calls = {}
        try:
            from ..client_auth import current
            who = current()
            persona = request_context.route().get("persona") or ""
        except Exception:                                          # noqa: BLE001
            who, persona = {}, ""
        calls[self._call_seq] = {"model": model, "backend": backend,
                                 "since": time.monotonic(),
                                 "request_id": request_context.request_id() or "",
                                 "client": who.get("client_id") or "anonymous",
                                 "addr": who.get("client_addr") or "",
                                 "persona": persona}
        return self._call_seq

    def active_requests(self) -> list[dict]:
        """Every backend call in flight: [{model, backend, seconds, request_id}],
        longest first."""
        now = time.monotonic()
        return sorted(({"model": c["model"], "backend": c["backend"],
                        "seconds": round(now - c["since"], 1),
                        "request_id": c["request_id"],
                        "client": c.get("client", ""), "addr": c.get("addr", ""),
                        "persona": c.get("persona", ""),
                        "progress": c.get("progress"),
                        # v0.181.402: what it has written so far (None: asked for in one piece)
                        "written": round(c["count"].tokens) if c.get("count") else None,
                        "tps": c["count"].speed() if c.get("count") else None,
                        "phase": ("generating" if c.get("generating") else
                                  "reading prompt" if (c.get("progress") or {}).get("prefill")
                                  else "writing tool call" if c.get("progress")
                                  else "waiting for server")}
                       for c in (getattr(self, "_calls", None) or {}).values()),
                      key=lambda x: -x["seconds"])

    def _inflight_exit(self, model: str, call_id: int = 0) -> None:
        if call_id:
            (getattr(self, "_calls", None) or {}).pop(call_id, None)
        e = self._inflight.get(model)
        if not e:
            return
        e["count"] -= 1
        if e["count"] <= 0:
            self._inflight.pop(model, None)

    def active_calls(self) -> list[dict]:
        """Models with a call in flight right now: [{model, count, seconds}],
        longest-running first. Distinct from loaded_models() (resident in VRAM
        but possibly idle) — this is who is actually generating."""
        now = time.monotonic()
        return sorted(
            ({"model": m, "count": e["count"], "seconds": round(now - e["since"], 1)}
             for m, e in self._inflight.items()),
            key=lambda x: -x["seconds"])

    # -- calls ------------------------------------------------------------------------

    async def chat(self, model: str, messages: list[dict], tools: Optional[list] = None,
                   options: Optional[dict] = None, max_tokens: int = 4096,
                   keep_alive: Any = None, think: Any = None,
                   fmt: Any = None) -> tuple[ChatResult, str]:
        candidates = self._candidates(model)
        if not candidates:
            raise self._nobody(model)
        errors = []
        due = {s.config.name for s in candidates if s.failing_live}      # their trial call
        est, size = _estimate(messages, model) if self.ledger else 0, self._prompt_size(candidates, messages, tools, model)
        call_id, named = self._inflight_enter(model, candidates[0].config.name), None
        try:
            named = caching.Call(self.book, model, messages)
            for s in candidates:
                if why := self._too_long(s, size):
                    errors.append(f"{s.config.name}: refused: prompt is too long: {why}")
                    continue
                # Budget: reserved per attempt (retries count); a denial is raised
                # as-is, never answered by trying another backend.
                eid = await self._reserve(model, s, est, tools, options, max_tokens, think)
                try:
                    await self._acquire(s)
                except QueueTimeout as e:
                    detail = f"{s.config.name}: queue — {e}"
                    errors.append(detail)
                    self._settle(eid, "released", detail=detail)
                    continue
                except BaseException:
                    self._settle(eid, "released", detail="cancelled while queued")
                    raise
                from ..budget import BudgetDenied
                try:
                    await self._recheck_optional(s, eid)
                except BudgetDenied:
                    raise                   # _recheck_optional gave the slot back itself
                except BaseException:
                    # v0.181.294: cancelled (or failed) between admission and the
                    # call: give the slot and the reservation back, as chat_stream
                    # does; the slot used to stay taken until a restart
                    self._release(s)
                    self._settle(eid, "released", detail="cancelled while queued")
                    raise
                if s.config.name in due and not usable(s):
                    # another call became the trial while this one waited its turn
                    self._release(s)
                    detail = f"{s.config.name}: out of rotation, its trial call is running"
                    errors.append(detail)
                    self._settle(eid, "released", detail=detail)
                    continue
                s.busy += 1
                self._claim_trial(s)
                settled = False
                cap = getattr(self, "capture", None)
                ctok = cap.begin_call(s.config.name) if cap is not None else None
                csettings = {"options": options, "max_tokens": max_tokens, "think": think,
                             "format": fmt, "keep_alive": keep_alive}
                try:
                    sent = time.monotonic()
                    named.use()
                    o_, m_, t_ = self._answer(eid, s, model, options, max_tokens, think)
                    result = await s.protocol.chat(model, messages, tools=tools,
                                                   options=o_, max_tokens=m_,
                                                   keep_alive=keep_alive, think=t_, fmt=fmt)
                    note_whole(meter_of(self), (model, s.config.name), result, sent)
                    if isinstance(result, ChatResult):
                        result.conversation, result.streamed = named.watched, False
                        result.context_tokens = self._size(named, model, messages, tools,
                                                           result.prompt_tokens, result.context_tokens,
                                                           result.completion_tokens, s)
                        named.end(result.content, result.tool_calls, done=True)
                    self._live_ok(s)
                    from ..budget import ended_final
                    self._settle(eid, "settled", result.prompt_tokens, result.completion_tokens,
                                 final=ended_final(result.tool_calls),
                                 cached=getattr(result, "cached_tokens", 0) or 0)
                    settled = True
                    if ctok is not None:
                        cap.finish_call(ctok, model=model, backend=s.config.name,
                                        messages=messages, tools=tools, settings=csettings,
                                        result=result)
                    return result, s.config.name
                # ExceptionGroup: anyio TaskGroups can leak through httpcore on
                # transport failures (observed live as an empty error string).
                except (httpx.HTTPError, ProtocolError, OSError, ExceptionGroup) as e:
                    detail = describe_exception(e)
                    self._settle(eid, "released" if isinstance(
                        e, (httpx.ConnectError, httpx.ConnectTimeout)) else "error",
                        detail=(REFUSED if refused_request(detail) else "") + detail)
                    settled = True
                    errors.append(f"{s.config.name}: {detail}")
                    if ctok is not None:
                        cap.finish_call(ctok, model=model, backend=s.config.name,
                                        messages=messages, tools=tools, settings=csettings,
                                        error=detail, status="error")
                    if not_in_plan(detail):
                        self._not_in_plan(s, model, detail)
                        continue
                    if refused_request(detail):
                        # it answered: refused this request, not down (v0.181.291)
                        self.db.log_event("info", "backend_pool",
                                          f"{s.config.name} refused a call for {model} "
                                          "(not counted as a backend failure), trying next",
                                          detail)
                        continue
                    if rate_limited(detail):
                        self.db.log_event("info", "backend_pool",
                                          f"{s.config.name} is rate limited for {model} "
                                          "(not counted as a backend failure), trying next",
                                          detail)
                        continue
                    if self._record_failure(s, detail, live=True):
                        self._notify()
                    self.db.log_event("warning", "backend_pool",
                                      f"call to {s.config.name} for {model} failed, trying next",
                                      detail)
                finally:
                    s.busy = max(0, s.busy - 1)
                    s.last_done = time.monotonic()      # main_route.idle_seconds
                    self._release(s)
                    if not settled:            # cancelled or an unexpected error
                        self._settle(eid, "error", detail="call did not complete")
                        if ctok is not None:
                            cap.finish_call(ctok, model=model, backend=s.config.name,
                                            messages=messages, tools=tools, settings=csettings,
                                            error="call did not complete (cancelled)",
                                            status="cancelled")
        finally:
            if named is not None:
                named.end()
            self._inflight_exit(model, call_id)
        raise self._failed(f"all backends failed for {model!r}: " + " | ".join(errors))

    def _size(self, named: "caching.Call", model: str, messages, tools, used: int,
              told: int, answered: int, s: BackendState) -> int:
        """The size of the conversation where it is not the tokens used (0 = it is)."""
        try:
            size, aside = caching.context_size(self.book, named.name, model, messages, tools,
                                               int(used or 0), int(told or 0), int(answered or 0),
                                               caching.way(s.config.effective_flavor).inner)
        except Exception:                                        # noqa: BLE001
            log.exception("the size of a conversation was not worked out")
            return 0
        return size if aside else 0

    def _gate(self, s: BackendState) -> Optional[FairGate]:
        cap = getattr(s.config, "max_concurrent", None)
        if not cap:
            return None
        g = self.gates.get(s.config.name)
        if g is None or g.capacity != max(1, int(cap)):
            g = self.gates[s.config.name] = FairGate(cap) if g is None else _resized(g, cap)
        return g

    async def _acquire(self, s: BackendState) -> None:
        g = self._gate(s)
        if g is None:
            return
        from .. import client_auth, queue_class, request_context
        who = client_auth.current()
        cls = queue_class.current()
        # v0.181.118: the class decides the turn order and how long this call waits
        waited = await g.acquire(
            who.get("client_id") or "anonymous",
            queue_class.wait_seconds(cls, float(getattr(s.config, "queue_timeout_seconds", 300)
                                                or 300)),
            cls=cls, info={"persona": request_context.route().get("persona") or "",
                           "session": who.get("session_id") or ""})
        if waited >= 0.05:
            r = request_context.route()
            request_context.note_route(queue_ms=round((r.get("queue_ms") or 0) + waited * 1000))

    def _release(self, s: BackendState) -> None:
        g = self.gates.get(s.config.name)
        if g is not None and getattr(s.config, "max_concurrent", None):
            g.release()

    def queue_status(self) -> list[dict]:
        out = []
        streams = {}
        if self.ledger is not None and hasattr(self.ledger, "stream_waiters"):
            streams = self.ledger.stream_waiters()
        for s in self.backends.values():
            cap = getattr(s.config, "max_concurrent", None)
            g = self.gates.get(s.config.name)
            out.append({"backend": s.config.name, "limited": bool(cap),
                        **(g.status() if g else {"capacity": cap, "active": s.busy if cap else None,
                                                 "waiting": {}, "waiting_total": 0,
                                                 "by_class": {}, "waiters": [],
                                                 "oldest_wait_s": 0, "served_from_queue": 0,
                                                 "timeouts": 0}),
                        # sessions waiting for one of the backend's streams (budget.py)
                        "stream_waiters": streams.get(s.config.name) or [],
                        "busy": s.busy})
        return out

    def queue_position(self, s: BackendState) -> dict:
        """Where THIS request stands in the wait for backend `s`: how many are
        ahead (stream wait first, then the slot gate) and its class."""
        from .. import client_auth, queue_class, request_context
        cls = queue_class.current()
        who = client_auth.current()
        ahead = 0
        waiting_for = "slot"
        me = request_context.request_id() or ""
        if self.ledger is not None and hasattr(self.ledger, "stream_waiters"):
            rows = self.ledger.stream_waiters().get(s.config.name) or []
            mine = next((i for i, r in enumerate(rows) if me and r.get("request_id") == me), None)
            if mine is not None:
                ahead, waiting_for = mine, "stream"
        g = self.gates.get(s.config.name)
        if g is not None and waiting_for == "slot":
            sid = who.get("session_id") or ""
            rows = g.status()["waiters"]
            mine = next((i for i, r in enumerate(rows)
                         if r["client"] == (who.get("client_id") or "anonymous")
                         and r["session"] == sid), None)
            ahead = mine if mine is not None else 0
        return {"backend": s.config.name, "class": cls, "ahead": int(ahead),
                "for": waiting_for, "running": int(s.busy)}

    def breaker_status(self) -> list[dict]:
        """closed = in use; open = failing, skipped until the cooldown ends;
        half-open = cooldown over, the next call is the trial."""
        now = time.monotonic()
        out = []
        for s in self.backends.values():
            if s.healthy or not s.ever_checked:
                state, retry = "closed", None
            elif now < s.cooldown_until:
                state, retry = "open", round(s.cooldown_until - now)
            else:
                state, retry = "half-open", 0
            out.append({"backend": s.config.name, "state": state,
                        "consecutive_failures": s.consecutive_failures,
                        "generations_failing": s.failing_live,
                        "failed_generations": s.live_failures,
                        "threshold": self.cfg.failure_threshold,
                        "retry_in_s": retry, "last_error": s.last_error or None})
        return out

    def reset_breaker(self, name: str) -> bool:
        s = self.backends.get(name)
        if s is None:
            return False
        s.consecutive_failures = 0
        s.live_failures = 0
        s.failing_live = False
        s.cooldown_until = 0.0
        s.healthy = True
        s.last_error = ""
        self.db.log_event("info", "backend_pool", f"breaker for {name} reset by the operator")
        self._notify()
        return True

    async def _reserve(self, model: str, s: BackendState, est: int, tools=None, options=None,
                       max_tokens: Any = None, think: Any = None, no_answer: bool = False) -> Optional[int]:
        if self.ledger is None:
            return None
        from ..budget import context_for
        ctx = context_for(model, s.config, est, no_answer=no_answer)
        if ctx.user:                       # v0.181.426: all this call can cost (user_limits.py)
            if tools:
                ctx.raw_tokens += _estimate(tools, model)
            ctx.asked_out = _longest(s.config, model, options, max_tokens, think)
        return await self.ledger.reserve_wait(ctx)

    def _answer(self, eid, s: BackendState, model: str, options, max_tokens, think) -> tuple:
        """(options, max_tokens, think) of the call as it may be sent: a user's token or dollar limit
        sets the answer's length."""
        ctx = self.ledger._active.get(eid) if self.ledger is not None and eid else None
        most = int(getattr(ctx, "max_out", 0) or 0)
        if not most:
            return options, max_tokens, think
        options = {k: v for k, v in (options or {}).items() if k != "num_predict"}
        if _longest(s.config, model, None, most, think) > most:
            think = None                   # (its thinking alone would be longer than that)
        return options, most, think

    async def _recheck_optional(self, s: BackendState, eid) -> None:
        """An optional-purpose call that waited in the backend queue is admitted
        again as it starts (quota may have crossed the cutoff meanwhile)."""
        if self.ledger is None or not eid:
            return
        ctx = self.ledger._active.get(eid)
        if ctx is None or not ctx.purpose:
            return
        denial = await self.ledger.optional_denial(ctx)
        if denial is not None:
            self._release(s)
            self._settle(eid, "released", detail="optional work deferred after waiting in "
                                                 "the queue")
            self.ledger.record(ctx, "denied", denial.rule, denial.message)
            raise denial

    def _settle(self, eid, status, pt=0, ct=0, detail="", final=False, cached=0):
        if self.ledger is not None and eid:
            self.ledger.settle(eid, status, pt, ct, detail, final=final,
                               **({"cached": cached} if cached else {}))

    async def chat_stream(self, model: str, messages: list[dict],
                          tools: Optional[list] = None,
                          options: Optional[dict] = None,
                          keep_alive: Any = None, think: Any = None,
                          max_tokens: Any = None, fmt: Any = None,
                          _passed: tuple = ()) -> AsyncIterator[dict]:
        """Streaming passthrough (no failover mid-stream — once bytes have gone
        to the client we can't restart on another backend). Carries tools +
        keep_alive + think + max_tokens so direct-dispatch can stream a coding
        client's turn (num_predict caps a runaway generation). `_passed`: the connections that
        refused this very call for its length (v0.181.425)."""
        candidates = [x for x in self._candidates(model) if x.config.name not in _passed]
        if not candidates:
            raise self._nobody(model)
        est, size = _estimate(messages, model) if self.ledger else 0, self._prompt_size(candidates, messages, tools, model)
        long = {x.config.name: w for x in candidates if (w := self._too_long(x, size))}
        candidates = [x for x in candidates if x.config.name not in long]
        if not candidates:
            raise self._failed(f"no backend takes this for {model!r}: prompt is too long: "
                                    + "; ".join(f"{n}: {w}" for n, w in long.items()))
        s, begun, again = candidates[0], False, False
        due = s.failing_live                         # this would be its trial call
        from .. import request_context
        from ..budget import ended_final
        t_wait = time.monotonic()

        async def _admit():
            eid_ = await self._reserve(model, s, est, tools, options, max_tokens, think)
            try:
                await self._acquire(s)
            except QueueTimeout as e:
                self._settle(eid_, "released", detail=f"queue — {e}")
                raise self._failed(f"{s.config.name}: queue — {e}") from None
            except BaseException:
                self._settle(eid_, "released", detail="cancelled while queued")
                raise
            return eid_

        # v0.181.118: while this call waits for a stream or a slot it reports its
        # place in the queue as a progress chunk every few seconds. Progress counts
        # as proof of life, so time spent queued no longer runs the stall clock, and
        # the client's status line reads "queued behind N" instead of "still working".
        admit = asyncio.ensure_future(_admit())
        reported = False
        try:
            while True:
                done, _ = await asyncio.wait({admit}, timeout=QUEUE_REPORT_SECONDS)
                if done:
                    break
                reported = True
                yield {"content": "", "done": False,
                       "progress": {"queued": self.queue_position(s)}}
        except BaseException:
            if not admit.done():
                admit.cancel()
                try:
                    await admit
                except BaseException:                             # noqa: BLE001
                    pass
            elif not admit.cancelled() and admit.exception() is None:
                # admitted just as the caller went away: give the slot back
                self._release(s)
                self._settle(admit.result(), "released", detail="cancelled while queued")
            raise
        eid = admit.result()
        from ..budget import BudgetDenied
        try:
            await self._recheck_optional(s, eid)
        except BudgetDenied:
            raise                       # _recheck_optional gave the slot back itself
        except BaseException:
            # cancelled between admission and the call: don't leak the slot
            self._release(s)
            self._settle(eid, "released", detail="cancelled while queued")
            raise
        if due and not usable(s):
            # another call became the trial while this one waited its turn
            self._release(s)
            detail = f"{s.config.name}: out of rotation, its trial call is running"
            self._settle(eid, "released", detail=detail)
            raise self._failed(detail)
        request_context.slot_wait_note((time.monotonic() - t_wait) * 1000.0)
        usage = {"pt": 0, "ct": 0, "status": "error", "detail": "stream did not complete"}
        tools_seen: list = []
        said: list = []
        cap = getattr(self, "capture", None)
        ctok = cap.begin_call(s.config.name) if cap is not None else None
        if ctok is not None:
            from ..capture import accumulate, stream_accumulator
            cacc = stream_accumulator()
        call_id = self._inflight_enter(model, s.config.name)
        s.busy += 1
        self._claim_trial(s)
        calls = getattr(self, "_calls", None) or {}
        count = Count(meter_of(self), (model, s.config.name))
        if call_id in calls:
            calls[call_id]["count"] = count
        named = None
        try:
            named = caching.Call(self.book, model, messages)
            if reported:
                # admitted: clear the "queued behind N" status the client was shown
                yield {"content": "", "done": False, "progress": {"queued": None}}
            named.use()
            o_, m_, t_ = self._answer(eid, s, model, options, max_tokens, think)
            async for chunk in s.protocol.chat_stream(model, messages, tools=tools,
                                                      options=o_,
                                                      keep_alive=keep_alive,
                                                      think=t_,
                                                      max_tokens=m_,
                                                      fmt=fmt):
                if chunk.get("progress") and call_id in calls:
                    calls[call_id]["progress"] = chunk["progress"]
                elif (chunk.get("content") or chunk.get("thinking")) and call_id in calls:
                    calls[call_id].pop("progress", None)
                    calls[call_id]["generating"] = True
                count.chunk(chunk)
                if chunk.get("tool_calls"):
                    tools_seen.extend(chunk["tool_calls"])
                if chunk.get("content"):
                    said.append(chunk["content"])
                if chunk.get("done"):
                    if chunk.get("timing_source") == "estimated" and \
                            count.not_a_speed(chunk.get("completion_tokens") or 0,
                                              chunk.get("reasoning_tokens") or 0,
                                              (chunk.get("eval_duration_ns") or 0) / 1e9):
                        chunk = {**chunk, "timing_source": BURST}
                    chunk = {**chunk, "conversation": named.watched,
                             "streamed": True, "context_tokens": self._size(
                                 named, model, messages, tools, chunk.get("prompt_tokens"),
                                 chunk.get("context_tokens"), chunk.get("completion_tokens"), s)}
                    named.end("".join(said), tools_seen, done=True)
                    usage.update(pt=chunk.get("prompt_tokens") or 0,
                                 ct=chunk.get("completion_tokens") or 0,
                                 cached=chunk.get("cached_tokens") or 0)
                if ctok is not None:
                    accumulate(cacc, chunk)
                begun = begun or bool(chunk.get("content") or chunk.get("thinking") or chunk.get("tool_calls"))
                yield chunk
            self._live_ok(s)
            usage.update(status="settled", detail="")
        except (httpx.HTTPError, ProtocolError, OSError, ExceptionGroup) as e:
            detail = describe_exception(e)
            usage.update(detail=(REFUSED if refused_request(detail) else "") + detail,
                         status="released" if isinstance(
                e, (httpx.ConnectError, httpx.ConnectTimeout)) else "error")
            # a refusal of this request is not the backend failing (v0.181.291)
            # and neither is a rate limit (v0.181.368)
            if not refused_request(detail) and not rate_limited(detail) \
                    and self._record_failure(s, detail, live=True):
                self._notify()
            if not_in_plan(detail):          # v0.181.425: the next connection that has the model
                self._not_in_plan(s, model, detail)
                again = not begun and bool(self._candidates(model))
            elif not_this_long(detail):
                _passed = (*_passed, s.config.name)
                again = not begun and any(x.config.name not in _passed and not self._too_long(x, size)
                                          for x in self._candidates(model))
            if not again:
                raise self._failed(f"stream from {s.config.name} failed: {detail}") from e
        finally:
            s.busy = max(0, s.busy - 1)
            s.last_done = time.monotonic()
            if named is not None:
                named.end()
            self._release(s)
            self._inflight_exit(model, call_id)
            self._settle(eid, usage["status"], usage["pt"], usage["ct"], usage["detail"],
                         final=ended_final(tools_seen), cached=usage.get("cached") or 0)
            if ctok is not None:
                ok = usage["status"] == "settled" and cacc["done"]
                cap.finish_call(
                    ctok, model=model, backend=s.config.name, messages=messages, tools=tools,
                    settings={"options": options, "max_tokens": max_tokens, "think": think,
                              "format": fmt, "keep_alive": keep_alive},
                    stream=True, stream_acc=cacc,
                    reconstruction="complete" if ok else "incomplete",
                    status="ok" if ok else ("error" if usage["status"] in ("error", "released")
                                            and usage["detail"] != "stream did not complete"
                                            else "cancelled"),
                    error="" if ok else usage["detail"])
        if again:
            async for chunk in self.chat_stream(model, messages, tools=tools, options=options,
                                                keep_alive=keep_alive, think=think,
                                                max_tokens=max_tokens, fmt=fmt,
                                                **({"_passed": _passed} if _passed else {})):
                yield chunk

    async def embed(self, model: str, inputs: list[str], **kw) -> tuple[dict, str]:
        """Embeddings with the same priority-ordered failover as chat()."""
        candidates = self._candidates(model)
        if not candidates:
            raise self._nobody(model)
        errors = []
        from ..user_access import gate
        g = gate()
        for s in candidates:
            eid = None                     # v0.181.426: a user's calls are counted here too
            if g is not None and g.kind == "user":
                eid = await self._reserve(model, s, _estimate(inputs, model), no_answer=True)
            try:
                out = await s.protocol.embed(model, inputs, **kw)
                self._settle(eid, "settled", int((out or {}).get("prompt_eval_count") or 0)
                             if isinstance(out, dict) else 0)
                return out, s.config.name
            except (httpx.HTTPError, ProtocolError, OSError, ExceptionGroup) as e:
                self._settle(eid, "released" if isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout))
                             else "error", detail=describe_exception(e))
                errors.append(f"{s.config.name}: {describe_exception(e)}")
            except BaseException:
                self._settle(eid, "error", detail="cancelled")
                raise
        raise self._failed(f"embedding failed for {model!r}: " + " | ".join(errors))

    # -- convenience -------------------------------------------------------------------

    def backends_of_type(self, backend_type: str) -> list[BackendState]:
        return [s for s in self.backends.values() if s.config.type == backend_type]


def _resized(g: FairGate, cap: int) -> FairGate:
    """Capacity changed in config: keep the waiters and in-flight count."""
    g.capacity = max(1, int(cap))
    return g
