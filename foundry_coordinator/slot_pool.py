"""The coordinator's side of the router's slot pool (Roblox game factory plan 8.2, phase 2.1).

A Studio slot belongs to one project at a time. To move it from project A to project B, the
router sends A's coordinator a `slot_release` order. This module decides it:

- refused while a sprint holds the slot's lock (`slot:<id>`), while any scripted Studio gate of a
  sprint on it runs or is pending, while it is A's `[studio] main_slot`, or while a track bound
  to it has unfinished work;
- otherwise every idle track bound to it is unbound (its queue stays with the track, which goes
  on without a Studio of its own), the release is recorded, and the order is acknowledged.

The router then moves `slots.<id>` from A's settings to B's. Until A's next config pull drops the
slot, a recorded release keeps tracks from being bound to it again (`released`). Last it sends B's
coordinator `slot_assigned`, which clears any old release of the slot by B (a slot that went
B -> A -> B).
"""
from __future__ import annotations

import json
import logging
import time
from typing import Optional

from . import slots as SL
from . import states as S

log = logging.getLogger(__name__)
FEATURE = "slot_pool"
KINDS = ("slot_release", "slot_assigned")
META = "slot_released:"


class SlotPoolError(Exception):
    pass


def _key(project: str, slot: str) -> str:
    return f"{META}{project}:{slot}"


def released(store, project: str, slot: str) -> Optional[dict]:
    """The recorded release of the slot by the project, or None."""
    try:
        v = store.meta(_key(project, slot))
    except Exception:                                             # noqa: BLE001
        return None
    if not v:
        return None
    try:
        out = json.loads(v)
    except ValueError:
        return None
    return out if isinstance(out, dict) and out.get("released") else None


def forget(store, project: str, slot: str) -> None:
    """Clear a recorded release (the slot came back to the project)."""
    try:
        store.set_meta(_key(project, slot), "")
    except Exception:                                             # noqa: BLE001
        pass


def bound_tracks(c, P, slot: str) -> list[dict]:
    """The project's tracks whose `slot` is this one."""
    try:
        rows = c.store.tracks(P.id)
    except Exception:                                             # noqa: BLE001
        return []
    return [r for r in rows if str(((r or {}).get("data") or {}).get("slot") or "") == slot]


def _live(c, P, sprints: list) -> list[str]:
    out = []
    for tid in sprints:
        st = (c.store.task(P.id, tid) or {}).get("state")
        if st and st not in S.TERMINAL:
            out.append(tid)
    return out


def check(c, P, slot: str) -> list[str]:
    """Why the slot cannot be released now ([] = it can)."""
    why = []
    lock = SL.LOCK_PREFIX + slot
    for lk in c.store.locks():
        if str(lk.get("resource") or "") == lock:
            why.append(f"{lk.get('project_id') or '?'}/{lk.get('task_id') or '?'} holds {lock}")
    if SL.main_slot_id(P.profile) == slot:
        why.append(f"it is {P.id}'s [studio] main_slot: point main_slot elsewhere first")
    calls = getattr(c, "studio_calls", None)
    for row in bound_tracks(c, P, slot):
        sprints = list(row.get("sprints") or [])
        live = _live(c, P, sprints)
        if live:
            why.append(f"track {row.get('name')} has unfinished work ({', '.join(live[:5])})")
        for tid in sprints:
            try:
                busy = bool(calls is not None and calls.active(P, tid))
            except Exception:                                     # noqa: BLE001
                busy = False
            if busy:
                why.append(f"{tid} has a scripted Studio gate running or pending")
    return why


def release(c, P, slot: str, actor: str, to_project: str = "") -> dict:
    """Release the slot ({ok, detail, unbound, already}). Refuses with SlotPoolError."""
    tm = getattr(c, "tracks", None)
    if tm is not None:
        P = tm.main_of(P)
    slot = str(slot or "").strip()
    if not slot:
        raise SlotPoolError("slot is required")
    if slot not in SL.configured(P.profile) and slot not in (
            (getattr(P.profile, "raw", None) or {}).get("slots") or {}):
        return {"ok": True, "already": True, "unbound": [],
                "detail": f"{slot} is not one of {P.id}'s slots"}
    why = check(c, P, slot)
    if why:
        raise SlotPoolError("; ".join(why)[:500])
    unbound = []
    row: dict = {}
    try:
        for row in bound_tracks(c, P, slot):
            if tm is None:
                break
            tm.set_slot(P, row["name"], "none", actor)
            unbound.append(row["name"])
    except Exception as e:                                        # noqa: BLE001
        failed = row.get("name")      # the track that raised: it may be half unbound
        for name in unbound + ([failed] if failed and failed not in unbound else []):
            try:              # all or nothing: bind the ones already unbound again
                tm.set_slot(P, name, slot, actor)
            except Exception:                                     # noqa: BLE001
                log.warning("slot %s: could not bind track %s again", slot, name)
        raise SlotPoolError(f"could not unbind the tracks on {slot}: {e}"[:500]) from None
    c.store.set_meta(_key(P.id, slot), json.dumps({
        "released": True, "ts": time.time(), "actor": actor, "to": to_project,
        "unbound": unbound}))
    c.store.event(P.id, "", "slot_released", detail={
        "slot": slot, "to": to_project, "unbound": unbound, "actor": actor})
    tail = f"; unbound {', '.join(unbound)}" if unbound else ""
    return {"ok": True, "already": False, "unbound": unbound,
            "detail": f"{slot} released by {P.id}{(' for ' + to_project) if to_project else ''}"
                      f"{tail}"}


def assigned(c, P, slot: str, actor: str, from_project: str = "") -> dict:
    """The router moved the slot to this project: clear an old release record."""
    tm = getattr(c, "tracks", None)
    if tm is not None:
        P = tm.main_of(P)
    slot = str(slot or "").strip()
    if not slot:
        raise SlotPoolError("slot is required")
    forget(c.store, P.id, slot)
    c.store.event(P.id, "", "slot_assigned", detail={
        "slot": slot, "from": from_project, "actor": actor})
    return {"ok": True, "detail": f"{slot} is now {P.id}'s"
                                  f"{(' (from ' + from_project + ')') if from_project else ''}"}
