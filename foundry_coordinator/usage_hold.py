"""The router stopped Claude or ChatGPT for what runs by itself (v0.181.403, docs/USAGE_GUARD.md).

The router watches the subscriptions (foundry_router/usage_guard.py). After an alarm about one of
them it stays stopped until the owner lets it go on. Until then the router passes the work on to
the next model of the persona's list (foundry_router/usage_next.py, v0.181.419), and here:

  `goes_to`   which model that is: a sprint on the local model takes a seat of the local model,
              one on ChatGPT none of Claude's (engine._session_locks)
  `reseat`    the same for a session that was passed on while it runs, and it is written down
  `no_local`  a Lead that may not use the local model waits instead of starting on it

When no model of the list can take the work, or the owner chose that it waits, `why()` gives the
reason to wait:

  one that would start   does not: the sprint or Lead case waits where it is, a review and a
                         close-out are PAUSED (`pause`), so that no time limit runs;
  one that runs          finishes its call. The router refuses the next one (code `usage_hold`),
                         and the sprint is PAUSED with its session and work kept
                         (engine._on_denial). A helper or Lead session is left as it is: its
                         client asks again by itself, and its time limit stands still.

A paused sprint goes on, in the same session, once `why()` is empty (engine._paused): the owner
let it go on, or a model of its list is free. No attempt is used. Helpers that would start wait by
the helper admission, which gives the same answer.

Only the router's clear yes stops anything, and an older router never says it. When the router
does not answer, its last yes stands for a day: a restart releases nothing.
"""
from __future__ import annotations

import re
import time

KEEP_S = 30                    # an answer is used this long
OLD_ROUTER_S = 3600            # a router without the address is not asked again for this long
UNREAD_S = 30
LAST_S = 86400                 # a yes stands this long while the router does not answer
AGAIN_S = 60                   # a refused session is not sent on again before this long
LATER_S = 300                  # ... when its persona's first model is another one
CODE = "usage_hold"            # the router's refusal of a running session's next call
STOPPED = ("a usage alarm has stopped its model's provider (Claude or ChatGPT) and no other model of its "
           "persona's list can take it now: this waits, with its work kept, and goes on when one can "
           "or when the owner lets that provider go on")
_KEPT: dict = {}               # (project, persona, sprint, session) -> (until, reason, answered, answer)


def why(P, persona: str, t: dict | None = None, session: str = "") -> str:
    """Why a session of this persona must wait now ("" = it may start or go on). `t`: the sprint it
    is for: the place that one has at the local model is no reason for it to wait. `session`: the
    one that would go on: it also waits while its conversation fits none of the models left."""
    reason = _ask(P, persona) if persona else ""
    if reason and t and _said(P, persona).get("line"):
        reason = _ask(P, persona, t["task_id"])
    if not reason and session and t and persona and _ask(P, ""):
        return _ask(P, persona, t["task_id"], session)
    return reason


def _said(P, *key) -> dict:
    """The router's last answer to this question ({} = none)."""
    return (_KEPT.get((P.id, *key, *("", "", "")[len(key):])) or (0, "", 0, {}))[3]


def moved(t: dict | None, session: str) -> dict:
    """The model this very session was passed on to ({} = to none)."""
    was = ((t or {}).get("data") or {}).get("usage_moved") or {}
    return was if session and was.get("session") == session else {}


def _goes_on_in(t: dict) -> tuple:
    """The sessions this sprint goes on in now. A close-out starts one of its own."""
    d, st = t.get("data") or {}, t.get("state")
    paused = st == "PAUSED"
    st = t.get("resume_state") if paused else st
    if st == "CLOSING":
        return tuple(filter(None, (d.get("closeout_session"), d.get("resume_session") if paused else None)))
    return tuple(filter(None, (t.get("session_id"), d.get("resume_session") if paused else None))) \
        if st in ("IMPLEMENTING", "VERIFYING", "REVIEWING") else ()


def goes_to(P, persona: str, t: dict | None = None, new: bool = False) -> dict:
    """The model that does the work of a stopped one: {model, local}. {} = the persona's first.
    `new`: for a session that starts now, whatever became of the sprint's own."""
    was = ((t or {}).get("data") or {}).get("usage_moved") or {}
    if was and not new and was.get("persona") == persona and was.get("session") in _goes_on_in(t):
        return was
    if not persona or why(P, persona, t):
        return {}
    said = _said(P, persona)
    nxt = (_said(P, persona, t["task_id"]) if t and said.get("line") else said).get("next")
    return nxt if isinstance(nxt, dict) else {}


def no_local(P, persona: str, allowed: bool, t: dict | None = None) -> str:
    """Why the Lead waits when only the local model could do its work and it may not use that."""
    to = {} if allowed else goes_to(P, persona, t, new=True)
    return (f"waiting: a usage alarm has stopped its model's provider. {to.get('model')} would take over, "
            "a local model, and the Lead may not use one ([lead_manager] allow_local_route)"
            ) if to.get("local") else ""


def reseat(c, P, t: dict, sid: str) -> None:
    """A running session that the router passed on: write down to which model, and give it that
    model's seat. It never waits for one: the session has its place at the router already. A seat
    that was taken is asked for again at every look, and one that went back to its first model gets
    its own seat back."""
    persona = (c.store.session(sid) or {}).get("persona") or ""
    was = moved(t, sid)
    if not persona or not (was or _ask(P, "")):
        return
    pid, tid = P.id, t["task_id"]
    _ask(P, persona, tid, sid)
    said = _said(P, persona, tid, sid)
    on = said.get("on") or {}
    if on.get("model") and (was.get("model"), was.get("holds")) != (on["model"], on.get("holds")):
        models = [m for m in was.get("models") or [] if m != on["model"]] + [on["model"]]
        c.store.merge_data(pid, tid, usage_moved={
            "session": sid, "persona": persona, "model": on["model"], "local": bool(on.get("local")),
            "holds": on.get("holds"), "models": models})
        if was.get("model") != on["model"]:
            c.store.event(pid, tid, "usage_moved", session_id=sid, detail={
                "model": on["model"], "local": bool(on.get("local")), "persona": persona,
                "text": f"a usage alarm has stopped its model's provider: {on['model']} goes on with "
                        "this session, to its end"})
    elif was and "hold" in said and not on:      # nobody else was left: its first model has it again
        c.store.merge_data(pid, tid, usage_moved=None)
    elif not was:
        return
    held = c.store.holds(pid, tid)
    want = c._session_locks(P, c.store.task(pid, tid))
    seat = {"claude", "gpu"}
    give = [r for r in held if r.split("#", 1)[0] in seat and r not in want]
    if give:
        c.store.release(pid, tid, give)
        c._journal_locks(P, t, give, "release")
    for r in want:
        if r.split("#", 1)[0] in seat and r not in held and c.store.acquire([r], pid, tid) is None:
            c._journal_locks(P, t, [r], "acquire")


def same_model(c, P, t: dict, served: str) -> bool:
    """Did the model that gave this review write the code too, in any of the sprint's own sessions?
    (Only where both are known.)"""
    fn = getattr(P.foundry, "served_models", None)
    if not served or not callable(fn):
        return False
    try:
        ids = [s["session_id"] for s in c.store.sessions(P.id, t["task_id"])
               if s.get("role") == "implementer"][-20:]
        return any(served in ((fn(sid) or {}).get("served_models") or [])
                   for sid in dict.fromkeys([t.get("session_id"), *reversed(ids)]) if sid)
    except Exception:                                            # noqa: BLE001 (a note, no check)
        return False


def _ask(P, persona: str, task: str = "", session: str = "") -> str:
    """`why`; without a persona, whether the router stopped anything at all."""
    ask = getattr(P.foundry, "usage_hold", None)
    if not callable(ask):
        return ""
    key, now = (P.id, persona, task, session), time.monotonic()
    kept = _KEPT.get(key)
    if kept and now < kept[0]:
        return kept[1]
    if task and len(_KEPT) > 2000:
        _KEPT.clear()
    keep, reason, answered, said = KEEP_S, "", now, {}
    try:
        ans = ask(persona, **({"project": P.id, "task": task} if task else {}),
                  **({"session": session} if session else {}))
        said = ans if isinstance(ans, dict) else {}
        if isinstance(ans, dict) and ans.get("hold") is True:
            reason = "waiting: " + str(ans.get("reason") or "a usage alarm is on")[:300]
    except Exception as e:                                       # noqa: BLE001
        if "HTTP 404" in str(e):
            keep = OLD_ROUTER_S
        else:
            keep = UNREAD_S
            if kept and kept[1] and now - kept[2] < LAST_S:
                reason, answered = kept[1], kept[2]
            said = kept[3] if kept and now - kept[2] < LAST_S else {}
            answered = kept[2] if said else answered
    _KEPT[key] = (now + keep, reason, answered, said)
    return reason


def refused(denial) -> bool:
    """Is this the router's refusal of a call because of a usage alarm?"""
    return bool(denial) and denial.get("code") == CODE


def waits(text: str) -> str:
    """STOPPED, with what the router said about the models after the stopped one."""
    m = re.search(r"Nobody else on this persona's list can take it now: (.{1,700}?)(?:[\\\"]|$)", str(text or ""), re.S)
    return STOPPED + (f". {m.group(1).strip()}" if m else "")


def again(P, persona: str) -> int:
    """How long a refused session waits at least. A persona that `why` does not hold came to a
    stopped model because its first was busy, or its conversation fits no other model (then the
    router says so for that session, and `why` holds it from there on)."""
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
