"""Exception description that never comes back empty.

Found live: "all backends failed for 'qwen3.6:27b': truenas-ollama: " — the
real exception was swallowed because str(e) on many httpx transport errors
(ReadError, RemoteProtocolError) is an empty string, and Python 3.11
ExceptionGroups (anyio TaskGroups leaking through httpcore) stringify as an
unhelpful wrapper line. Every user-facing/logged failure message should go
through describe_exception so the class name and any nested causes survive.
"""

from __future__ import annotations


def describe_exception(e: BaseException, limit: int = 500) -> str:
    """Human-useful one-liner: unwraps ExceptionGroup trees, falls back to the
    class name when an exception has no message, dedupes repeats."""
    parts: list[str] = []

    def walk(x: BaseException) -> None:
        if isinstance(x, BaseExceptionGroup):
            for sub in x.exceptions:
                walk(sub)
            return
        text = str(x).strip()
        part = f"{type(x).__name__}: {text}" if text else f"{type(x).__name__} (no message)"
        if part not in parts:
            parts.append(part)
        # __cause__ often carries the real story (e.g. httpx wrapping httpcore)
        if x.__cause__ is not None and len(parts) < 6:
            walk(x.__cause__)

    walk(e)
    return " | ".join(parts)[:limit] or type(e).__name__


# Foundry's own refusal codes, grouped so an automated client (the
# development coordinator, a script) can decide what to do without parsing
# messages:
#   budget    a Foundry budget rule or provider usage limit; wait for the reset
#   pause     an operator pause switch; wait for a human to resume it
#   route     the persona's one route is unavailable right now (backend down,
#             model missing, queue timeout); retry later or report a blocker
#   config    the request can never succeed as configured (disabled persona,
#             wrong persona kind, model not allowed); needs a human
#   auth      the client key is missing, wrong or lacks the scope
DENIAL_CATEGORIES = {
    "budget_denied": "budget", "usage_limit": "budget", "quota_exhausted": "budget",
    "optional_deferred": "budget",    # helper policy: optional work over the quota cutoff
    "usage_hold": "budget",           # v0.181.403: a usage alarm stopped the sprints' Claude work
    "user_limit": "budget",           # v0.181.426: what a user may use (user_limits.py)
    "paused": "pause",
    "route_unavailable": "route", "queue_timeout": "route",
    "list_unavailable": "route",      # v0.181.387: none of a persona's own models can answer
    "agent_backend_closed": "route",  # v0.181.310: no backend of the project's assignments
    "persona_disabled": "config", "image_persona": "config", "model_not_allowed": "config",
    "invalid_api_key": "auth", "missing_api_key": "auth", "insufficient_scope": "auth",
}


def denial_category(code) -> str:
    """The category of a Foundry refusal code ("" for anything else)."""
    return DENIAL_CATEGORIES.get(str(code or ""), "")
