"""Where the main sprints' Studio is, and what cannot run there (Roblox game factory plan 9.2
item 6, v0.181.313).

A Linux workstation has no Studio. Its main sprints' Studio checks run on a slot: the project's
`[studio] main_slot` (the workstation installer makes one on the same machine, `<name>-studio`,
unless --no-studio). Two holds follow, for the MAIN checkout of a Roblox game only (a track has
its own slot, and AU's Windows workstation with its own Studio gets neither):

  * no Studio at all: the coordinator runs on Linux and `[studio] main_slot` is empty, or names
    a slot that is not enabled (yet). Every main sprint waits with "needs a Studio" until a slot
    is assigned, enabled and main_slot names it (a Windows coordinator falls back to its own
    Studio, as before);
  * the main slot is busy (v0.181.335): reseeding, released for another project or waiting
    for a sign-in (slot_pool.blocked); main sprints wait with "needs a Studio" until it is ready;
  * needs a Windows Studio: the main Studio is a slot (`[studio] main_slot` set) and the sprint
    is one whose Studio checks measure frames or need a real screen
    (`[automation] workstation_only_sprints`: VFX timing, owner playtests). It waits with "needs
    a Windows Studio" instead of going to the slot (slots run at ~36 fps).

Each hold is a plain wait: no attempt is charged, the sprint gives back the main checkout's
locks it held between sessions, and it does not keep the main lane from the next sprint (the
lane check passes over a held sprint). "Needs a Studio" is about the whole project, so it
raises one Inbox item (an `operator_notice`, alert class `watch`) per project and reason, not
one per sprint; "needs a Windows Studio" raises one per sprint. The hold lifts by itself when
the reason goes away (main_slot set and enabled, the pattern removed).

The owner's Studio reservation (studio_reserve.py) is about a Studio on this PC: on a Linux
coordinator there is none, so it holds nothing there.
"""

from __future__ import annotations

import foundry_platform as _plat

KEY = "studio_host_hold"


def windows_here() -> bool:
    return _plat.is_windows()


def is_roblox(P) -> bool:
    try:
        from .projects.roblox.adapter import RobloxGameAdapter
        return isinstance(getattr(P, "adapter", None), RobloxGameAdapter)
    except Exception:                                            # noqa: BLE001
        return False


def reason(c, P, tid: str, windows: bool | None = None) -> str:
    """Why this main sprint cannot start on the Studio this project has ('' = it can)."""
    from . import slots
    if not is_roblox(P) or not slots.is_main(c, P):
        return ""
    windows = windows_here() if windows is None else windows
    sid = slots.main_slot_id(P.profile)
    if sid and not windows and sid not in slots.configured(P.profile):
        return (f"needs a Studio: {P.id}'s [studio] main_slot is {sid}, which is not enabled "
                f"yet (its installer reports ready, or Access → Machines). This Linux "
                f"workstation has no Studio of its own")
    if sid and sid in slots.configured(P.profile):
        # (a Windows coordinator whose main_slot names a slot that is not enabled uses its
        # own Studio, so nothing is held there)
        from .board import _workstation_only
        if _workstation_only(P, tid):
            return (f"needs a Windows Studio: {tid} is workstation-only ([automation] "
                    f"workstation_only_sprints: its Studio checks measure frames or need a real "
                    f"screen), and {P.id}'s main Studio is slot {sid} ([studio] main_slot). Run it "
                    f"from a Windows workstation, or take it off workstation_only_sprints")
        # v0.181.335: the slot pool's own block (reseeding for this project, released for
        # another, a sign-in not done): a main gate on it would meet a container being
        # rebuilt. One stable text, so a reseed's changing steps raise one notice
        from . import slot_pool as SP
        try:
            busy = SP.blocked(c.store, P.id, sid, P.profile)
        except Exception:                                        # noqa: BLE001
            import logging
            logging.getLogger(__name__).exception("studio host: slot pool state unreadable")
            busy = ""
        if busy:
            return (f"needs a Studio: {P.id}'s main Studio is slot {sid} ([studio] main_slot), "
                    f"which cannot be used now (reseeding, its reseed failed and is retried, "
                    f"released for another project, waiting for a sign-in (Access → "
                    f"Machines), or its upgrade runs). The sprint starts once the slot is ready")
        return ""
    if not windows:
        return (f"needs a Studio: this Linux workstation has no Studio, and {P.id} has no "
                f"[studio] main_slot. Assign a slot to {P.id} (Access → Machines) and set "
                f"[studio] main_slot to it (Automation → Settings)")
    return ""


def hold(c, P, t: dict, windows: bool | None = None) -> str:
    """The wait text for this sprint ('' = none). The first time a sprint waits for a reason,
    one Inbox item; a reason that went away is forgotten (a later one raises again)."""
    tid = t["task_id"]
    why = reason(c, P, tid, windows)
    had = str((t.get("data") or {}).get(KEY) or "")
    if not why:
        if had:
            c.store.merge_data(P.id, tid, **{KEY: None})
            mkey = f"studio_host_notice:{P.id}"
            if c.store.meta(mkey) == had:           # the project's reason went: a new one raises
                c.store.set_meta(mkey, "")
        return ""
    if had != why:
        c.store.merge_data(P.id, tid, **{KEY: why})
        per_sprint = why.startswith("needs a Windows")
        mkey = f"studio_host_notice:{P.id}"
        if per_sprint:
            title = f"{tid} needs a Windows Studio"
        elif (c.store.meta(mkey) or "") != why:
            c.store.set_meta(mkey, why)              # once per project and reason
            title = f"{P.id} needs a Studio"
        else:
            title = ""
        if title:
            c.store.event(P.id, tid, "operator_notice", detail={
                "text": why[:900], "kind": "studio_host", "task_id": tid,
                "alert_class": "watch", "title": title})
    return why


def held(t: dict) -> bool:
    """A main sprint this module holds (or studio_edits holds for the owner's answer on
    Studio hand edits, v0.181.327): the lane check passes over it."""
    d = t.get("data") or {}
    return bool(d.get(KEY) or d.get("studio_edits_hold"))
