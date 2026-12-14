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

v0.181.308: a `slot_assigned` for a real move (payload reseed: true) starts B's reseed. Once the
slot is in B's settings, B's coordinator runs on the slot host, in a worker thread (`tick`):
`foundry-slot reseed` (B's game mirror, FOUNDRY_PROJECT/SLOT_GAME, the container recreated when
idle), a push of B's main branch to the mirror (slotkeep.keep_fresh), `slot-checkout` in the
container (the first clone, the toolchain, Studio reopened on B's TEST place) and
`foundry-slot doctor` (container, project, mirror, Studio, MCP, place, HTTP). Until the doctor
passes, the slot is not used by B's tracks (`blocked`); its state goes to the router in the
heartbeat (`status`) and shows on Access → Machines.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from typing import Optional

from . import slots as SL
from . import states as S

log = logging.getLogger(__name__)
FEATURE = "slot_pool"
KINDS = ("slot_release", "slot_assigned")
META = "slot_released:"
RESEED = "slot_reseed:"          # meta slot_reseed:<project> = {slot: {state, detail, ...}}
# waiting: for the slot to appear (enabled) in the settings; busy: the host said busy, tried again
# after RETRY_BUSY_S; reseeding: the worker runs; ready / error: the doctor's answer; manual: a
# slot the coordinator cannot reseed (Windows, or a container on this PC)
NOT_READY = ("waiting", "busy", "reseeding", "error")
RETRY_BUSY_S = 300.0
RETRY_ERROR_S = 1800.0           # a failed reseed is tried again after half an hour
STEP_TIMEOUT_S = {"reseed": 900.0, "checkout": 1500.0, "doctor": 400.0}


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
    if (reseeds(c.store, P.id).get(slot) or {}).get("state") == "reseeding":
        why.append(f"{slot} is being reseeded for {P.id}: wait for the slot doctor")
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
    if slot in reseeds(c.store, P.id):
        set_reseed(c.store, P.id, slot, state=None)
    c.store.event(P.id, "", "slot_released", detail={
        "slot": slot, "to": to_project, "unbound": unbound, "actor": actor})
    tail = f"; unbound {', '.join(unbound)}" if unbound else ""
    return {"ok": True, "already": False, "unbound": unbound,
            "detail": f"{slot} released by {P.id}{(' for ' + to_project) if to_project else ''}"
                      f"{tail}"}


def assigned(c, P, slot: str, actor: str, from_project: str = "", reseed: bool = False,
             retry: bool = False, accept: bool = False) -> dict:
    """The router moved the slot to this project: clear an old release record; `reseed` (a real
    move, not a slot given back): get the slot ready for this project's game (`tick`). `retry`
    (Check again): reseed it now; `accept` (Use anyway): the admin takes it as it is."""
    tm = getattr(c, "tracks", None)
    if tm is not None:
        P = tm.main_of(P)
    slot = str(slot or "").strip()
    if not slot:
        raise SlotPoolError("slot is required")
    if accept or retry:
        cur = (reseeds(c.store, P.id).get(slot) or {}).get("state")
        if cur == "reseeding":
            raise SlotPoolError(f"{slot} is being reseeded now: wait for the slot doctor")
        if accept:
            set_reseed(c.store, P.id, slot, state="manual", step="",
                       detail=f"used as it is ({actor} chose Use anyway on Access → Machines)")
        else:
            set_reseed(c.store, P.id, slot, state="waiting", step="", doctor=[],
                       detail="checking again")
        c.store.event(P.id, "", "slot_reseed_" + ("accepted" if accept else "retried"),
                      detail={"slot": slot, "actor": actor})
        return {"ok": True, "detail": f"{slot}: " + ("used as it is" if accept
                                                     else "reseed and check again")}
    forget(c.store, P.id, slot)
    if reseed:
        set_reseed(c.store, P.id, slot, state="waiting", since=time.time(), tries=0, step="",
                   doctor=[], detail="waiting for the slot in the project's settings",
                   source=from_project)
    c.store.event(P.id, "", "slot_assigned", detail={
        "slot": slot, "from": from_project, "actor": actor, "reseed": bool(reseed)})
    return {"ok": True, "detail": f"{slot} is now {P.id}'s"
                                  f"{(' (from ' + from_project + ')') if from_project else ''}"
                                  f"{'; reseed next' if reseed else ''}"}


# ---------------------------------------------------------------------------- reseed (v0.181.308)

def reseeds(store, project: str) -> dict:
    """{slot: state dict} of the project's reseeds ({} when none)."""
    try:
        v = json.loads(store.meta(RESEED + project) or "{}")
    except Exception:                                             # noqa: BLE001
        return {}
    return v if isinstance(v, dict) else {}


def set_reseed(store, project: str, slot: str, **state) -> dict:
    """Merge `state` into the slot's reseed (state=None drops it). Returns the new entry."""
    allv = reseeds(store, project)
    if state.get("state", "") is None:
        allv.pop(slot, None)
        out: dict = {}
    else:
        out = {**(allv.get(slot) or {}), **state, "ts": time.time()}
        allv[slot] = out
    store.set_meta(RESEED + project, json.dumps(allv) if allv else "")
    return out


def blocked(store, project: str, slot: str) -> str:
    """Why the project must not use the slot now ("" = it may): released for another project,
    or not reseeded for this one yet."""
    rel = released(store, project, slot)
    if rel:
        return f"{slot} was released for {rel.get('to') or 'another project'} (Access → Machines)"
    st = reseeds(store, project).get(slot) or {}
    if st.get("state") in NOT_READY:
        return (f"{slot} is not ready for {project} yet ({st.get('state')}: "
                f"{str(st.get('detail') or '')[:200]})")
    return ""


def status(store, projects) -> dict:
    """{project: {slot: state}} for the heartbeat (only projects with a reseed)."""
    out = {}
    for pid in sorted(projects or []):
        r = reseeds(store, pid)
        if r:
            out[pid] = {k: {x: v.get(x) for x in ("state", "detail", "ts", "step", "doctor")
                            if v.get(x) is not None} for k, v in r.items()}
    return out


def _host_error(rc: int, out: str) -> str:
    tail = (out or "").strip().splitlines()[-1:] or [""]
    if rc == 127 or "command not found" in out or "No such file" in out:
        return "the slot host has no foundry-slot: run setup-host.sh on it"
    if rc == 2 and ("unknown option" in out or "say what to do" in out):
        return ("the slot host's foundry-slot is older than v0.181.308 (no reseed): run "
                "setup-host.sh --repair on it, or update the slot image first")
    return f"rc {rc}: {tail[0][:300]}"


def _foundry_slot(slot: dict, args: list, timeout: float) -> tuple:
    """Run foundry-slot on the slot host: the installed one, else (older than v0.181.308) the
    copy in the slot's image checkout, which a slot image update brings to the release."""
    from . import slotkeep as SK
    rc, out = SK._run(SL.host_argv(slot, ["foundry-slot"] + args), timeout=timeout)
    root = SL.host_root(slot)
    if rc == 2 and "unknown option" in out and root:
        alt = root + "/image-src/contrib/studio-slot/proxmox/foundry-slot.sh"
        rc2, out2 = SK._run(SL.host_argv(slot, ["bash", alt, "--root", root] + args),
                            timeout=timeout)
        if rc2 != 127 and "No such file" not in out2:
            return rc2, out2
    return rc, out


def _reseed_work(slot: dict, project: str, workspace: str, branch: str, box: dict) -> None:
    """The worker: host reseed, push, checkout, doctor. Results into `box`."""
    from . import slotkeep as SK
    sid = str(slot.get("id") or "")
    try:
        game = SL.game_folder(project, SL.game_push_url(slot))
        box["step"] = "reseed"
        rc, out = _foundry_slot(slot, ["reseed", "--slot", sid, "--project", project,
                                       "--game", game], STEP_TIMEOUT_S["reseed"])
        if rc == 3:
            box["busy"] = (out.strip().splitlines() or ["busy"])[-1][:300]
            return
        if rc != 0:
            box["error"] = "foundry-slot reseed: " + _host_error(rc, out)
            return
        # the host's lease while the rest runs: its image switch must not recreate the
        # container under the checkout or the doctor (the reseed itself refuses a live lease,
        # so it is written after it)
        box["lease"] = SK.lease(slot, True, f"{project} reseeds {sid}", SK.owner_id(project))
        box["step"] = "push"
        push = SK.keep_fresh(slot, workspace, branch)
        if not push.get("ok"):
            box["error"] = f"the push to the game mirror failed: {push.get('detail') or '?'}"
            return
        box["step"] = "checkout"
        rc, out = SK._run(SL.exec_argv(slot, ["slot-checkout", "slot/_keep"]),
                          timeout=STEP_TIMEOUT_S["checkout"])
        if rc != 0 or "SLOT-CHECKOUT" not in out:
            box["error"] = "slot-checkout: " + _host_error(rc, out)
            return
        box["step"] = "doctor"
        args = ["doctor", "--slot", sid, "--project", project]
        place = str(slot.get("place_id") or "").strip()
        if place.isdigit() and place != "0":
            args += ["--place-id", place]
        rc, out = _foundry_slot(slot, args, STEP_TIMEOUT_S["doctor"])
        lines = [x.strip() for x in out.splitlines() if x.startswith(("ok ", "FAIL "))]
        box["doctor"] = lines[-12:]
        if rc != 0:
            fails = [x[5:] for x in lines if x.startswith("FAIL ")]
            box["error"] = "slot doctor: " + ("; ".join(fails) if fails else _host_error(rc, out))
            return
        box["ok"] = True
    except Exception as e:                                       # noqa: BLE001
        box["error"] = f"{type(e).__name__}: {e}"[:300]
    finally:
        if box.get("lease"):
            try:
                SK.lease(slot, False, "", SK.owner_id(project))
            except Exception:                                    # noqa: BLE001
                pass
        box["done"] = time.time()


def tick(c, P, start=None) -> list:
    """Collect finished reseeds and start the due ones. Returns the events written. Never
    raises. `start(target, args)` runs a worker (tests pass their own)."""
    out: list = []
    try:
        tm = getattr(c, "tracks", None)
        if tm is not None and tm.is_track(P):
            return out
        pending = reseeds(c.store, P.id)
        if not pending:
            return out
        boxes = c.__dict__.setdefault("_slotpool", {}).setdefault(P.id, {})
        configured = SL.configured(P.profile)
        now = time.time()
        for sid in sorted(pending):
            st = pending[sid]
            box = boxes.get(sid)
            if box is not None:
                if "done" not in box:
                    continue
                boxes.pop(sid, None)
                out += _collect(c, P, sid, box)
                continue
            state = st.get("state")
            if state in ("ready", "manual"):
                continue
            if state == "busy" and now - float(st.get("ts") or 0) < RETRY_BUSY_S:
                continue
            if state == "error" and now - float(st.get("ts") or 0) < RETRY_ERROR_S:
                continue
            slot = configured.get(sid)
            if not slot:
                if state != "waiting":
                    set_reseed(c.store, P.id, sid, state="waiting",
                               detail="waiting for the slot (enabled) in the project's settings")
                continue
            slot = {**slot, "id": sid}
            if not str(slot.get("host") or "").strip() or not slot.get("container")                     or slot.get("os") == "windows":
                set_reseed(c.store, P.id, sid, state="manual",
                           detail="this slot is not reseeded by Foundry (Windows, or a container "
                                  "on this PC): open the game's TEST place in its Studio yourself")
                out.append(c.store.event(P.id, "", "slot_reseeded", detail={
                    "slot": sid, "state": "manual"}))
                continue
            set_reseed(c.store, P.id, sid, state="reseeding", step="reseed",
                       tries=int(st.get("tries") or 0) + 1,
                       detail="reseeding: the game mirror, the container, the checkout, the doctor")
            boxes[sid] = box = {}
            args = (slot, P.id, P.profile.workspace, P.profile.branch, box)
            if start is not None:
                start(_reseed_work, args)
            else:
                threading.Thread(target=_reseed_work, args=args, daemon=True,
                                 name=f"slotpool-{sid}").start()
    except Exception as e:                                       # noqa: BLE001
        try:
            c.log(f"{P.id}: slot reseed failed: {type(e).__name__}: {e}")
        except Exception:                                        # noqa: BLE001
            pass
    return out


def _collect(c, P, sid: str, box: dict) -> list:
    if (reseeds(c.store, P.id).get(sid) or {}).get("state") != "reseeding":
        return []                     # released or dropped meanwhile
    if box.get("ok"):
        set_reseed(c.store, P.id, sid, state="ready", step="done", doctor=box.get("doctor") or [],
                   detail=f"ready for {P.id}: the slot doctor passed")
        return [c.store.event(P.id, "", "slot_reseeded", detail={"slot": sid, "state": "ready"})]
    if box.get("busy"):
        set_reseed(c.store, P.id, sid, state="busy", detail=f"the slot is busy: {box['busy']}")
        return []
    why = str(box.get("error") or "the reseed ended without an answer")
    set_reseed(c.store, P.id, sid, state="error", step=box.get("step") or "",
               doctor=box.get("doctor") or [], detail=why[:500])
    return [c.store.event(P.id, "", "slot_reseed_failed", detail={
        "slot": sid, "step": box.get("step"), "why": why[:500]})]
