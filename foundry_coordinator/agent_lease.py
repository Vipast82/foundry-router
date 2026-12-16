"""Agent leases, the coordinator side (Roblox game factory plan 8.3, item 2.2; v0.181.310).

Before an implementer session starts, the coordinator asks the router for an agent
(`POST /v1/foundry/agents/lease`). The router decides from Access → Agent assignments:

- granted: the session starts. The lease id is kept in the task's data (`agent_lease`) and
  sent in the session's binding (meta.agent_lease), so the router frees it when the session
  ends. The tick renews it while the session runs, and frees it once the task has no
  implementer session any more.
- wait: the sprint stays where it is. The start fails as "waiting for an agent" (no attempt is
  charged: the start never happened) and is tried again on a later tick, as it is at the local
  cap today.
- refused (no assigned backend can serve the persona): the same wait, with the router's reason.

With the router's switch (agent_leases.enforce) off, every lease is granted, so nothing waits.
A router older than v0.181.309 (HTTP 404) or one that cannot be reached is not asked again for
a while, and the session starts as before: the local caps still hold, and the router's
budget-rule backstop holds a coordinator that skipped the lease.
"""
from __future__ import annotations

import time

KEY = "agent_lease"
RENEW_EVERY_S = 120
NO_ROUTER_RETRY_S = 600
ROLES = ("implementer",)
_NO_ROUTER: dict = {}           # project id -> until when the lease API is not asked
_LAST_TICK: dict = {}


class AgentWait(RuntimeError):
    """The router has no free agent for this session (the message says why)."""


class AgentRefused(AgentWait):
    """v0.181.336: the router refused the agent and said waiting will not help (wait: false:
    the persona is missing or disabled, no assigned backend can serve it). The sprint still
    waits (it starts by itself once that is fixed), and the owner is told once."""


def _router_gone(pid: str) -> bool:
    return float(_NO_ROUTER.get(pid) or 0) > time.time()


def ask(engine, P, tid: str, run_id: str, role: str, persona: str) -> str:
    """Ask for an agent before an implementer session starts. `run_id` is the start's key: the
    attempt (a<N>) for a build or fix round, the run id for a close-out; asking again with the
    same key gets the same lease (and renews it). Returns the lease id ('' when the router was
    not asked or did not count the session); raises AgentWait when the router says wait or
    refuses. A lease the task still holds under another key is freed first."""
    if role not in ROLES or P.foundry is None or not hasattr(P.foundry, "agent_lease") \
            or _router_gone(P.id):
        return ""
    from .adapters.foundry import FoundryError
    session = f"{tid}:{run_id}"
    try:
        ans = P.foundry.agent_lease(P.id, role, persona, session)
    except FoundryError as e:
        if " 404 " in str(e) or "HTTP 404" in str(e) or "HTTP 405" in str(e):
            _NO_ROUTER[P.id] = time.time() + NO_ROUTER_RETRY_S * 6
        else:
            _NO_ROUTER[P.id] = time.time() + NO_ROUTER_RETRY_S
            engine.store.event(P.id, tid, "agent_lease_unread", detail={"why": str(e)[:300]})
        return ""
    if not isinstance(ans, dict):
        return ""
    old = ((engine.store.task(P.id, tid) or {}).get("data") or {}).get(KEY) or {}
    if old.get("id") and old.get("run_id") != run_id and old.get("id") != ans.get("lease_id"):
        try:
            P.foundry.agent_lease_release(old["id"])
        except Exception:                                        # noqa: BLE001
            pass                       # it ends by itself after the lease time
        engine.store.merge_data(P.id, tid, **{KEY: None})
    if not ans.get("granted"):
        why = str(ans.get("reason") or "the router has no free agent")[:400]
        if ans.get("wait") is False:
            raise AgentRefused(f"waiting for an agent the router refused: {why}")
        raise AgentWait(f"waiting for an agent: {why}")
    lid = str(ans.get("lease_id") or "")
    if lid:
        engine.store.merge_data(P.id, tid, **{KEY: {
            "id": lid, "run_id": run_id, "session": session, "group": ans.get("group") or "",
            "enforced": bool(ans.get("enforced")), "renewed": time.time()}})
    return lid


def bind_meta(engine, P, tid: str, run_id: str, role: str) -> dict:
    """meta for the session's binding: {agent_lease: id} when this run holds a lease."""
    if role not in ROLES:
        return {}
    t = engine.store.task(P.id, tid) or {}
    lease = (t.get("data") or {}).get(KEY) or {}
    # the task's one implementer session at a time holds it (keyed by attempt or run id)
    if lease.get("id"):
        return {KEY: lease["id"]}
    return {}


RUNNING = ("READY", "IMPLEMENTING", "CLOSING")


def _implementer_active(engine, P, t: dict) -> bool:
    """The task still needs its agent: it is starting (READY, a lease asked before the start)
    or running an implementer session (IMPLEMENTING, CLOSING). A paused, held, reviewed or
    finished sprint gives it back; it asks again when it starts again."""
    state = str(t.get("state") or "")
    if state not in RUNNING:
        return False
    sid = t.get("session_id")
    if state == "READY":
        return True
    if not sid:
        return False
    try:
        s = engine.store.session(sid) or {}
    except Exception:                                            # noqa: BLE001
        return True
    return (s.get("role") or "implementer") in ROLES and not s.get("ended_ts") \
        and str(s.get("status") or "") not in ("ended", "failed", "cancelled", "complete")


def tick(engine, P) -> None:
    """Renew the leases of running implementer sessions; free the ones whose session ended."""
    if P.foundry is None or not hasattr(P.foundry, "agent_lease_renew"):
        return
    from .adapters.foundry import FoundryError
    now = time.time()
    if now - float(_LAST_TICK.get(P.id) or 0) < 30:
        return
    _LAST_TICK[P.id] = now
    for t in _scan(engine, P):
        lease = (t.get("data") or {}).get(KEY) or {}
        lid = str(lease.get("id") or "")
        if not lid:
            continue
        if not _implementer_active(engine, P, t):
            try:
                P.foundry.agent_lease_release(lid)
            except FoundryError:
                pass                       # it ends by itself after the lease time
            engine.store.merge_data(P.id, t["task_id"], **{KEY: None})
            continue
        if str(t.get("state") or "") == "READY":
            continue                       # each start try asks again (and so renews it)
        if now - float(lease.get("renewed") or 0) < RENEW_EVERY_S:
            continue
        try:
            P.foundry.agent_lease_renew(lid)
            engine.store.merge_data(P.id, t["task_id"], **{KEY: {**lease, "renewed": now}})
        except FoundryError as e:
            if "ended" in str(e) or "not_found" in str(e) or "HTTP 404" in str(e) \
                    or "HTTP 409" in str(e):
                # the router let it go (expired after a stalled tick, released on the page):
                # ask again with the same key, so the running session is counted again
                engine.store.merge_data(P.id, t["task_id"], **{KEY: None})
                again = ""
                try:
                    again = ask(engine, P, t["task_id"], str(lease.get("run_id") or ""),
                                "implementer", str(t.get("persona") or ""))
                except AgentWait:
                    pass
                engine.store.event(P.id, t["task_id"], "agent_lease_lost",
                                   detail={"lease": lid, "why": str(e)[:200],
                                           "again": again or None})


def _scan(engine, P) -> list:
    out = []
    for t in engine.store.tasks(P.id):
        if ((t.get("data") or {}).get(KEY) or {}).get("id"):
            out.append(t)
    return out
