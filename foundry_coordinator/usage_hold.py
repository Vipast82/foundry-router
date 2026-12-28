"""The router stopped Claude or ChatGPT for what runs by itself (v0.181.403, docs/USAGE_GUARD.md).

The router watches the subscriptions (foundry_router/usage_guard.py). After an alarm about one of
them it stays stopped until the owner lets it go on, and until then `why()` gives the reason to
wait for every session whose persona's first route is one of its models. The other one goes on:

  one that would start   does not: the sprint or Lead case waits where it is, a review and a
                         close-out are PAUSED (`pause`), so that no time limit runs;
  one that runs          finishes its call. The router refuses the next one (code `usage_hold`),
                         and the sprint is PAUSED with its session and work kept
                         (engine._on_denial). A helper or Lead session is left as it is: its
                         client asks again by itself, and its time limit stands still.

A paused sprint goes on, in the same session, once `why()` is empty (engine._paused): the owner
let it go on. No attempt is used, and nothing moves to another
model. Helpers that would start wait by the helper admission, which gives the same answer.

Only the router's clear yes stops anything, and an older router never says it. When the router
does not answer, its last yes stands for a day: a restart releases nothing.
"""
from __future__ import annotations

import time

KEEP_S = 30                    # an answer is used this long
OLD_ROUTER_S = 3600            # a router without the address is not asked again for this long
UNREAD_S = 30
LAST_S = 86400                 # a yes stands this long while the router does not answer
AGAIN_S = 60                   # a refused session is not sent on again before this long
LATER_S = 300                  # ... when its persona's first model is another one
CODE = "usage_hold"            # the router's refusal of a running session's next call
STOPPED = ("a usage alarm has stopped its model's provider (Claude or ChatGPT): this waits, with its "
           "work kept, and goes on when the owner lets that provider go on")
_KEPT: dict = {}               # (project, persona) -> (until, reason, answered)


def why(P, persona: str) -> str:
    """Why a session of this persona must wait now ("" = it may start or go on)."""
    return _ask(P, persona) if persona else ""


def _ask(P, persona: str) -> str:
    """`why`; without a persona, whether the router stopped anything at all."""
    ask = getattr(P.foundry, "usage_hold", None)
    if not callable(ask):
        return ""
    key, now = (P.id, persona), time.monotonic()
    kept = _KEPT.get(key)
    if kept and now < kept[0]:
        return kept[1]
    keep, reason, answered = KEEP_S, "", now
    try:
        ans = ask(persona)
        if isinstance(ans, dict) and ans.get("hold") is True:
            reason = "waiting: " + str(ans.get("reason") or "a usage alarm is on")[:300]
    except Exception as e:                                       # noqa: BLE001
        if "HTTP 404" in str(e):
            keep = OLD_ROUTER_S
        else:
            keep = UNREAD_S
            if kept and kept[1] and now - kept[2] < LAST_S:
                reason, answered = kept[1], kept[2]
    _KEPT[key] = (now + keep, reason, answered)
    return reason


def refused(denial) -> bool:
    """Is this the router's refusal of a call because of a usage alarm?"""
    return bool(denial) and denial.get("code") == CODE


def again(P, persona: str) -> int:
    """How long a refused session waits at least. A persona whose first model is not a stopped one
    is not held by `why`: it came to this one because the first was busy."""
    return AGAIN_S if why(P, persona) else LATER_S


def pause(c, P, t: dict, persona: str) -> None:
    """A review or close-out that would start now: PAUSED until `why` is empty. It keeps the
    checkout it holds and gives back the rest. The time does not count (infra.active_seconds)."""
    from . import states as S
    t = c.store.task(P.id, t["task_id"])
    c._release_session(P, t)
    c.store.transition(P.id, t["task_id"], S.PAUSED,
                       {"reason": STOPPED, "resume_state": t["state"], "category": "budget"},
                       pause_until=c.clock(), data={**t["data"], "usage_hold": persona})


def child_refused(c, P, sid: str, directory: str) -> dict:
    """The refusal a subagent of this session waits for ({} = none): its parent only looks busy
    then. The subagent may have a model of another provider than its parent."""
    if not _ask(P, ""):
        return {}
    try:
        for k in P.client.children(sid, directory=directory) or []:
            s = P.client.state(k["id"], directory=directory, since_ts=0) if k.get("id") else None
            if s is not None and s.status == "busy" and refused(s.denial):
                own = (c.store.session(k["id"]) or {}).get("persona") or ""
                return {"category": "budget", "code": CODE, "retry_after": None, "persona": own}
    except Exception:                                            # noqa: BLE001
        pass
    return {}
