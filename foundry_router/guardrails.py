"""Guardrail engine (design doc §4.7) — built in from the start, not bolted on.

Enforced per request: max agent steps, max paid-model calls, optional
daily/weekly spend caps for metered backends, and the Meridian usage-window
check before committing to a Claude call. All globally configured, all
overridable per persona via personas.guardrail_overrides (§4.8).

Authority (§4.3): when guardrails.authority == "defer_to_pool", spend/rate
enforcement is skipped in favor of whatever LiteLLM/Olla already applies —
but max_steps stays enforced regardless, because a runaway agent loop is a
property of THIS service that no external pool can see.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Optional

from .config import GuardrailsConfig
from .db import Database
from .personas import PersonaStore
from .usage import MeridianUsage, is_metered_call, spend_since

log = logging.getLogger(__name__)


def effective_cutoff(config, backend_name: str) -> float:
    """THE usage cutoff (percent used) for one backend, resolved in one place:
    backends.<name>.usage_limit_pct if set; else, for Meridian (Claude), the
    legacy conserve_strong_at (the point Sonnet-class stops); else the global
    subscription_usage.limit_pct. A backend-level value is a hard cutoff for
    every tier (it replaces the conserve_* ladder)."""
    cfg = next((b for b in config.backend_pool.internal.backends
                if b.name == backend_name), None)
    if cfg is not None and cfg.usage_limit_pct:
        return float(cfg.usage_limit_pct)
    from .usage_stop import takes_plan
    if cfg is not None and takes_plan(cfg) == "meridian":        # v0.181.403: whatever its type
        return float(config.meridian.conserve_strong_at) * 100.0
    return float(config.subscription_usage.limit_pct)


def _claude_plan(model: str, info: dict) -> bool:
    """v0.181.403: does this call draw on a Claude plan although the backend's type is another
    one than Meridian's? Then the plan's usage and its cutoff hold for it too."""
    from types import SimpleNamespace
    from .usage_guard import claude_model
    from .usage_stop import takes_plan
    return claude_model(model) and takes_plan(SimpleNamespace(
        type=info.get("type") or "", url=info.get("url") or "",
        effective_flavor=info.get("flavor"),
        is_subscription=bool(info.get("subscription")))) in ("meridian", "other")


def tool_steps(persona: Optional[dict], default):
    """Tool rounds per request: the persona's max_tool_steps when set (1-200), else
    `default` (agent_brain.worker_tool_max_steps)."""
    try:
        v = int((persona or {}).get("max_tool_steps") or 0)
    except (TypeError, ValueError):
        v = 0
    return min(200, v) if v > 0 else default


@dataclass
class RequestGuardState:
    """Per-request counters, owned by the agent loop."""
    steps: int = 0
    paid_calls: int = 0
    events: list[str] = field(default_factory=list)
    # Usage-credits last-resort handshake: the first Claude attempt after
    # window exhaustion is denied with instructions to try local first; this
    # flag remembers the denial so an insistent second attempt is permitted
    # (and logged as spending purchased credits).
    credits_warned: bool = False
    # The user explicitly confirmed spending paid usage IN CHAT (the
    # confirmation handshake for a user-directed model request). Bypasses
    # adaptive tier conservation for this request — an informed human "yes"
    # outranks the autonomous-overspend protection — but never the dollar
    # spend caps or the max-paid-calls cap.
    user_approved_paid: bool = False


@dataclass
class Verdict:
    allowed: bool
    reason: str = ""
    retry_after: Optional[float] = None     # seconds, when the denial knows its reset
    code: str = ""                          # "paused": an operator pause switch; "usage_hold": a usage alarm


class GuardrailEngine:
    def __init__(self, cfg: GuardrailsConfig, db: Database, meridian_usage: MeridianUsage,
                 pool_mode: str = "internal"):
        self.cfg = cfg
        self.db = db
        self.meridian_usage = meridian_usage
        self.pool_mode = pool_mode
        # CLIProxyAPI usage readings (set by Services); None in bare tests.
        self.cliproxy_usage = None
        # Live AppConfig accessor (set by Services) for effective_cutoff().
        self.config_fn = None

    def _defers(self) -> bool:
        # defer_to_pool is inert under mode: internal (§4.3) — there is no
        # external tool to defer to, so internal enforcement stays on.
        return self.cfg.authority == "defer_to_pool" and self.pool_mode != "internal"

    def effective(self, persona: Optional[dict]) -> dict:
        base = {
            "max_steps_per_request": self.cfg.max_steps_per_request,
            "max_paid_calls_per_request": self.cfg.max_paid_calls_per_request,
            "daily_spend_cap_usd": self.cfg.daily_spend_cap_usd,
            "weekly_spend_cap_usd": self.cfg.weekly_spend_cap_usd,
        }
        steps = tool_steps(persona, None)
        if steps:
            # v0.181.112: the persona's tool-step limit is also its brain step limit
            base["max_steps_per_request"] = steps + 2      # + routing and the final answer
        base.update({k: v for k, v in PersonaStore.guardrail_overrides(persona).items()
                     if k in base})
        return base

    # -- checks -----------------------------------------------------------------

    def check_step(self, state: RequestGuardState, effective: dict) -> Verdict:
        """Called at the top of every agent-loop iteration. Always enforced —
        loop protection is not delegable."""
        if state.steps >= effective["max_steps_per_request"]:
            msg = f"max agent steps reached ({effective['max_steps_per_request']})"
            state.events.append(msg)
            return Verdict(False, msg)
        return Verdict(True)

    def effective_cutoff(self, backend_name: str) -> Optional[float]:
        """The usage cutoff (percent) in force for one backend — see the
        module-level effective_cutoff. None without a live config."""
        fn = self.config_fn
        return effective_cutoff(fn(), backend_name) if fn else None

    async def check_paid_call(self, model_id: str, backend_info: Optional[dict],
                              model_meta: Optional[dict], state: RequestGuardState,
                              effective: dict, reserve: bool = True, asks_as=None) -> Verdict:
        """Called before dispatching to any backend. 'Paid' covers two distinct
        things (§4.7, don't conflate): subscription-window models (Meridian —
        counts against max_paid_calls and the usage window, never dollar caps)
        and metered models (counts against max_paid_calls and spend caps).
        `reserve=False` is for a probe (a failover candidate that may never be
        called): an allowed probe isn't counted as an in-flight call. `asks_as` (a CallCtx): only a
        question about that caller's next call. It is judged by its rules, and nothing is written."""
        ledger = getattr(self, "ledger", None)
        if ledger is not None and backend_info:
            from .budget import context_from_info
            denial = ledger.check(asks_as, slots=False, asks=True) if asks_as is not None else \
                ledger.check(context_from_info(model_id, backend_info), slots=False)
            if denial is not None and asks_as is not None:
                return Verdict(False, denial.message, denial.reset_s, code=denial.code)
            if denial is not None:
                ledger.record(context_from_info(model_id, backend_info), "denied",
                              denial.rule, denial.message)
                state.events.append(f"denied {model_id}: {denial.message}")
                return Verdict(False, denial.message, denial.reset_s,
                               code=denial.code if denial.code in ("paused", "usage_hold") else "")
        backend_type = (backend_info or {}).get("type", "")
        is_meridian = backend_type == "anthropic-compatible"
        is_subscription = is_meridian or bool((backend_info or {}).get("subscription"))
        # A subscription is never metered: its registry price (if research
        # matched one) is a list price, not money this call spends.
        # An "anthropic-api" backend is metered by definition (an API key billed per
        # token); its price lives in usage.ANTHROPIC_API_PRICES, not the registry row
        # (that row is per model name and shared with Meridian, which is free).
        is_metered = not is_subscription and is_metered_call(backend_info, model_meta)
        if not is_subscription and not is_metered:
            return Verdict(True)  # local models are free — no checks

        if self._defers():
            return Verdict(True)  # LiteLLM/Olla budgets are the authority here

        if state.paid_calls >= effective["max_paid_calls_per_request"]:
            msg = (f"max paid-model calls per request reached "
                   f"({effective['max_paid_calls_per_request']}) — use a local model")
            state.events.append(f"denied {model_id}: {msg}")
            return Verdict(False, msg)

        if is_subscription:
            v = self._call_budget(model_id, backend_info or {})
            if v is not None:
                state.events.append(f"denied {model_id}: {v.reason}")
                return v
            cu = self.cliproxy_usage
            if cu is not None and cu.configured(backend_info):
                st = await cu.model_status(model_id, backend_info or {}, reserve=reserve)
                if not st["available"]:
                    msg = f"{st['note']} — use another model or wait"
                    state.events.append(f"denied {model_id}: {msg}")
                    return Verdict(False, msg)

        if backend_info and backend_info.get("url") and (
                is_meridian or _claude_plan(model_id, backend_info)):
            from .usage import claude_premium_level
            from .usage_stop import usage_root
            snap = await self.meridian_usage.snapshot(
                usage_root(backend_info["url"]), backend_info.get("api_key"))
            mcfg = self.meridian_usage.cfg
            level = claude_premium_level(model_id)
            fable_used = snap.get("fable_used")

            # Exhaustion: the general window, or — for Fable-class only — its
            # own separate weekly bucket (it must never gate other tiers).
            fable_exhausted = (level >= 4 and fable_used is not None
                               and (1.0 - fable_used) < mcfg.min_window_fraction)
            if not snap["available"] or fable_exhausted:
                which = "Fable weekly budget" if fable_exhausted else "Claude usage window"
                if mcfg.usage_credits == "last_resort" and not fable_exhausted:
                    # Purchased credits exist to be a LAST resort: deny the
                    # first attempt with instructions; permit an insistent
                    # second attempt and log the spend.
                    if state.credits_warned:
                        note = (f"window exhausted — proceeding on PURCHASED USAGE "
                                f"CREDITS for {model_id} (last resort)")
                        state.events.append(note)
                        self.db.log_event("warning", "guardrails", note, snap["note"])
                        state.paid_calls += 1
                        return Verdict(True)
                    state.credits_warned = True
                    msg = (f"{which} exhausted ({snap['note']}). Purchased usage "
                           f"credits are the LAST RESORT: first try a local model; "
                           f"only call this Claude tool again if no local model can "
                           f"possibly handle the task — that retry will be permitted "
                           f"and will spend credits.")
                    state.events.append(f"denied {model_id}: window exhausted (credits offered)")
                    return Verdict(False, msg)
                msg = (f"{which} exhausted ({snap['note']}) — "
                       f"use Opus/Sonnet instead" if fable_exhausted else
                       f"{which} exhausted ({snap['note']}) — route locally instead")
                state.events.append(f"denied {model_id}: {msg}")
                if asks_as is None:
                    self.db.log_event("info", "guardrails",
                                      f"window-exhausted denial for {model_id}", snap["note"])
                return Verdict(False, msg)

            # Adaptive tier conservation: as real windows fill, deny
            # progressively more expensive Claude tiers so remaining budget
            # goes to work that genuinely needs them. Fable (level 4) answers
            # to BOTH ladders: the general thresholds and its own bucket's.
            # An explicit in-chat user confirmation (user_approved_paid)
            # bypasses conservation — it protects against AUTONOMOUS
            # overspending, and the user has just knowingly overridden it.
            worst = None if state.user_approved_paid else snap.get("worst_used")
            if state.user_approved_paid:
                fable_used = None
            # backends.<name>.usage_limit_pct replaces the conserve_* ladder
            # with one cutoff for every tier (Fable's own bucket included).
            override = (backend_info or {}).get("usage_limit_pct")
            cutoff = float(override) / 100.0 if override else None
            if cutoff is not None:
                if level >= 4 and fable_used is not None and fable_used >= cutoff:
                    msg = (f"Fable budget {fable_used:.0%} used (cutoff {cutoff:.0%}) — "
                           f"use Opus for this task")
                    state.events.append(f"denied {model_id}: {msg}")
                    return Verdict(False, msg)
                if worst is not None and worst >= cutoff:
                    msg = (f"Claude window {worst:.0%} used (cutoff {cutoff:.0%}) — "
                           f"use another route or wait for the reset")
                    state.events.append(f"denied {model_id}: {msg}")
                    return Verdict(False, msg)
                worst = None            # tier ladder replaced by the cutoff
            elif (level >= 4 and fable_used is not None
                    and fable_used >= mcfg.conserve_fable_at):
                msg = (f"Fable budget {fable_used:.0%} used — conserving Fable; "
                       f"use Opus for this task (it handles complex debugging/"
                       f"architecture without touching the Fable budget)")
                state.events.append(f"denied {model_id}: {msg}")
                return Verdict(False, msg)
            if worst is not None:
                if worst >= mcfg.conserve_strong_at and level >= 2:
                    msg = (f"window {worst:.0%} used — conserving: only the cheapest "
                           f"Claude tier (Haiku-class) or local models until reset")
                    state.events.append(f"denied {model_id}: {msg}")
                    return Verdict(False, msg)
                if worst >= mcfg.conserve_premium_at and level >= 3:
                    msg = (f"window {worst:.0%} used — conserving Opus-and-above; "
                           f"use Sonnet/Haiku-class or local for this task")
                    state.events.append(f"denied {model_id}: {msg}")
                    return Verdict(False, msg)

        if is_metered:
            for cap_key, modifier, label in (
                    ("daily_spend_cap_usd", "-1 day", "daily"),
                    ("weekly_spend_cap_usd", "-7 days", "weekly")):
                cap = effective.get(cap_key)
                if cap is not None and spend_since(self.db, modifier) >= cap:
                    msg = f"{label} spend cap (${cap}) reached — use a local model"
                    state.events.append(f"denied {model_id}: {msg}")
                    return Verdict(False, msg)

        state.paid_calls += 1
        return Verdict(True)

    def _call_budget(self, model_id: str, info: dict) -> Optional[Verdict]:
        """Deny when a subscription backend has served its configured number of
        calls in the last 5 hours / 24 hours (Foundry's own usage log — $20
        plans report no usage, so counting is the only reliable guard)."""
        from datetime import datetime, timedelta, timezone
        name = info.get("name") or ""
        for key, hours, label in (("call_budget_5h", 5, "5-hour"),
                                  ("call_budget_daily", 24, "daily")):
            cap = info.get(key)
            if not cap or not name:
                continue
            since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
            row = self.db.query_one(
                "SELECT COUNT(*) AS n FROM claude_usage_log WHERE backend=? AND ts >= ?",
                (name, since))
            used = int(row["n"]) if row else 0
            if used >= int(cap):
                return Verdict(False, f"{label} call budget for {name} used "
                                      f"({used}/{cap}) — use a local model or wait")
        return None
