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

v0.181.324 (plan 8.2, D23, one Roblox account per user): when the slot changed users, the router
writes signin_id, signin_owner and roblox_user into the slot's settings (never by hand). From
the config pull on, the slot is not used (`blocked`, and a slot gate waits) until this sign-in
is done; `tick` starts it from the settings alone (no order can be lost): `foundry-slot reseed
--signout` removes the Studio sign-in volume once (cleared as soon as the host did it, so a
later try never signs the new owner out again), the account is checked before the push and the
checkout (`foundry-slot doctor --account-only --roblox-user <id>`) and in the full doctor. A
slot signed in to another account is signed out again. No account, or no Roblox user id for
the owner, gives `needs_signin`, tried again every RETRY_SIGNIN_S and on Check again; the
heartbeat reports the sign-in id and whether it signed out, which the router confirms from an
admin's coordinator only. Use anyway cannot skip it; a Windows or local slot is never "manual"
while it needs a sign-in.

v0.181.348 (plan D61): a remote Windows slot with Studio gates and a lanes account is signed out
too. The worker makes a fresh random password for the slot's Studio account, stages it on the
router (POST /v1/foundry/control/studio-password; the router refuses the reset's start when its
secret store is locked), sends it to `foundry-slot reseed --signout` on its standard input
(never a command line; the elevated reset disables the account, logs it off, sets the password,
removes Roblox's sign-in and AutoSave files and locks the lane store and the game copies against
it) and confirms it once the slot printed "studio password: set for <account>". Not confirmed,
the slot is not counted as signed out: the next try resets it again with a new password. The
password is never logged, kept in the reseed record or put in an event. The owner then signs in
by Remote Desktop as the Studio account (the Studio account's client not answering is the sign-in
the owner still has to do, never an error).

v0.181.354 (D62 part 2): on a change of user the router gives the slot key a new value and
answers it once with the password's stage ("slot_key"). The full reset sends three lines on
standard input: the password, the attempt id, the new slot key (or "-": none, and always with
--studio-only). Once the slot printed "reseed: slot key written", the key confirm drops the
router's copy (a lost confirm is kept as its attempt id only and sent first next time). The
reset's password line counts only with this attempt's id. The reset counts as done (signed out
for the sign-in: the next try is a plain reseed, whose account-setup -IfDue finishes the setup)
once the router took that password's confirm and "reseed: <account> signed out" followed it,
and "reseed: slot key written" too when a key was sent, whatever the exit (a later step that
failed still fails the reseed, with its error). A slot whose scripts the upkeep last read as
older than v0.181.354, or without a release mark, gets no reset at all (_win_signout: nothing is
staged or run); scripts this coordinator never read (a slot just moved here), or last read as
too old, are read by the reset itself first, and kept where the upkeep keeps its reads. The
key, like the password, goes to no log, event, record or heartbeat.
"""
from __future__ import annotations

import json
import logging
import re
import shlex
import threading
import time
from typing import Optional

from . import slots as SL
from . import states as S

log = logging.getLogger(__name__)
FEATURE = "slot_pool"
SIGNIN_FEATURE = "slot_signin"   # v0.181.324: signs a slot out from its settings
STUDIO_RESET_FEATURE = "studio_reset"   # v0.181.348 (D61): resets a Windows slot's Studio account
# v0.181.354 (D62): a Windows slot's change of user gives both accounts fresh profiles and the
# slot a new key; the router moves a Windows slot to another user only when it is declared
PROFILE_RESET_FEATURE = "profile_reset"
# the new slot key's form, as the slot's foundry-slot reads it (line 3 of the reset's input)
SLOT_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{20,200}$")
# v0.181.354 (D62): account-setup's warning for a lanes model key not pulled yet (Read-AdminKeys:
# "no foundry_key_kilo.txt in <admin-secrets> yet ..."): the only warnings lane-keys fixes
# (the text after "account-setup: warning: "; tests also feed the short "... .txt yet")
KEY_WARNING_RE = re.compile(r"^no foundry_key_[a-z0-9_]+\.txt\b")


def key_warnings(warnings) -> list:
    """v0.181.354 (D62): the missing-model-key warnings among account-setup's (in order)."""
    return [w for w in (warnings or []) if isinstance(w, str) and KEY_WARNING_RE.match(w)]
STUDIO_PW_PATH = "/v1/foundry/control/studio-password"
# a Windows reset: logoff waits, the lock walk over the lane store, and up to 10 minutes'
# wait for an earlier reset still running (studio-reset.ps1's lock)
WIN_RESET_EXTRA_S = 1500.0
# the new Studio password's letters (none that read alike: 0 O 1 l I)
PW_SETS = ("ABCDEFGHJKLMNPQRSTUVWXYZ", "abcdefghijkmnopqrstuvwxyz", "23456789")
KINDS = ("slot_release", "slot_assigned", "slot_ask")
ASK_FEATURE = "slot_ask"         # v0.181.371: asks a slot host whether it is in use (ask_host)
ASK_TIMEOUT_S = 40.0
META = "slot_released:"
RESEED = "slot_reseed:"          # meta slot_reseed:<project> = {slot: {state, detail, ...}}
# waiting: for the slot to appear (enabled) in the settings; busy: the host said busy, tried again
# after RETRY_BUSY_S; reseeding: the worker runs; ready / error: the doctor's answer; manual: a
# slot the coordinator cannot reseed (Windows, or a container on this PC)
NOT_READY = ("waiting", "busy", "reseeding", "error", "needs_signin")
RETRY_BUSY_S = 300.0
RETRY_SIGNIN_S = 180.0           # needs_signin: the account check runs again every 3 minutes
RETRY_ERROR_S = 1800.0           # a failed reseed is tried again after half an hour
RESEED_ALERT_TRIES = 3           # v0.181.336: a watch alert once this many tries in a row failed
RELEASE_QUEUE_KEY = "slot_release_queue"
RELEASE_QUEUE_MAX_S = 6 * 3600   # v0.181.336: a queued release is refused after this long
REPORT_KEEP_S = 24 * 3600     # v0.181.336: a decision the router never takes is dropped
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
                busy = bool(calls is not None and getattr(calls, "running", calls.active)(P, tid))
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
    try:
        from . import studio_edits as SE
        n = SE.slot_left(P, slot)       # v0.181.337: its discard-only items stop holding
        if n:
            c.store.event(P.id, "", "studio_edits_slot_left", detail={"slot": slot, "closed": n})
    except Exception:                                             # noqa: BLE001
        pass
    if slot in reseeds(c.store, P.id):
        set_reseed(c.store, P.id, slot, state=None)
    c.store.event(P.id, "", "slot_released", detail={
        "slot": slot, "to": to_project, "unbound": unbound, "actor": actor})
    tail = f"; unbound {', '.join(unbound)}" if unbound else ""
    return {"ok": True, "already": False, "unbound": unbound,
            "detail": f"{slot} released by {P.id}{(' for ' + to_project) if to_project else ''}"
                      f"{tail}"}


ACCOUNT_KEYS = ("signin_id", "signout", "account", "roblox_user", "owner", "signed_out",
                "seen", "signed_in", "pw_unconfirmed", "signout_mode",   # v0.181.348: Windows
                "key_unconfirmed")                                        # v0.181.354 (D62)
SEEN_MAX = 20                     # sign-in ids remembered, so a stale settings copy never restarts one


def queueable(why: str) -> bool:
    """v0.181.336: a refused release worth waiting for (a lock, a running gate, a reseed);
    never one only the owner can change (main_slot) and never unfinished track work (the
    track's waiting sprints would hold it for good: they are moved or finished first)."""
    return bool(why) and "main_slot" not in why and "has unfinished work" not in why


def _queue(store) -> list:
    try:
        v = json.loads(store.meta(RELEASE_QUEUE_KEY) or "[]")
    except ValueError:
        return []
    return [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []


def queue_release(store, project: str, slot: str, action: dict, actor: str, why: str,
                  now: Optional[float] = None) -> None:
    """Keep a refused slot_release to try again when what held it clears (one per slot; a
    later order for the slot replaces it)."""
    q = [x for x in _queue(store) if x.get("decided")
         or not (x.get("project") == project and x.get("slot") == slot)]
    q.append({"project": project, "slot": slot, "actor": str(actor)[:120],
              "why": str(why)[:500], "ts": float(now if now is not None else time.time()),
              "action": {k: action.get(k) for k in ("action_id", "kind", "project_id",
                                                     "task_id", "payload")}})
    store.set_meta(RELEASE_QUEUE_KEY, json.dumps(q[-50:]))


def retry_queued(c, report, now: Optional[float] = None) -> list:
    """Try each queued release again: report(action, status, detail, result) once it is
    released (applied), refused for good (rejected: main_slot now, or past
    RELEASE_QUEUE_MAX_S), or failed. Returns what was decided. Never raises."""
    now = float(now if now is not None else time.time())
    q = _queue(c.store)
    if not q:
        return []
    keep, done = [], []
    since: dict = {}                    # action id -> when it was decided
    for x in q:
        a = x.get("action") or {}
        if not a.get("action_id"):
            continue
        if x.get("decided"):            # decided, its report did not get through: report again
            at = float(x.get("decided_ts") or now)
            if now - at > REPORT_KEEP_S:
                log.warning("slot release %s: the router never took its %s report; dropped",
                            a.get("action_id"), (x["decided"] or ["?"])[0])
                continue
            since[a["action_id"]] = at
            done.append((a, *x["decided"]))
            continue
        P = (getattr(c, "projects", None) or {}).get(x.get("project") or "")
        if P is None:
            done.append((a, "failed", f"project {x.get('project')} is not loaded here", {}))
            continue
        p = a.get("payload") or {}
        try:
            r = release(c, P, str(x.get("slot") or ""), str(x.get("actor") or "slot pool"),
                        to_project=str(p.get("to") or "") if isinstance(p, dict) else "")
        except SlotPoolError as e:
            why = str(e)
            if not queueable(why) or now - float(x.get("ts") or now) > RELEASE_QUEUE_MAX_S:
                waited = int((now - float(x.get("ts") or now)) // 60)
                done.append((a, "rejected", f"still refused after {waited} min: {why}"[:500], {}))
            else:
                keep.append({**x, "why": why[:500]})
            continue
        except Exception as e:                                   # noqa: BLE001
            done.append((a, "failed", f"{type(e).__name__}: {e}"[:500], {}))
            continue
        done.append((a, "applied", str(r.get("detail") or "released")[:500],
                     {"slot": str(x.get("slot") or ""), "unbound": r.get("unbound") or [],
                      "already": bool(r.get("already"))}))
    # decided entries stay queued (with what was decided) until their report gets through:
    # the router's move waits for it and offers a queued order to nobody again
    pending = [{"project": (a.get("project_id") or ""), "slot": str((a.get("payload") or {})
                .get("slot") or "") if isinstance(a.get("payload"), dict) else "",
                "action": a, "decided": [st, detail, res], "ts": now,
                "decided_ts": since.get(a.get("action_id"), now)}
               for a, st, detail, res in done]
    try:
        c.store.set_meta(RELEASE_QUEUE_KEY, json.dumps(keep + pending))
    except Exception:                                            # noqa: BLE001
        return []                       # kept: tried again next time, nothing reported
    sent = set()
    for a, st, detail, res in done:
        try:
            if report(a, st, detail, res) is not False:
                sent.add(a.get("action_id"))
        except Exception:                                        # noqa: BLE001
            pass
    if sent:
        try:
            left = [x for x in _queue(c.store) if not (
                x.get("decided") and (x.get("action") or {}).get("action_id") in sent)]
            c.store.set_meta(RELEASE_QUEUE_KEY, json.dumps(left))
        except Exception:                                        # noqa: BLE001
            pass                        # reported again next time: the router ignores repeats
    return done


def _rid(v) -> int:
    try:
        n = int(v or 0)
    except (TypeError, ValueError):
        return 0
    return n if 0 < n < 10 ** 15 else 0


def signin_block(store, project: str, sid: str, cfg: Optional[dict]) -> str:
    """Why the slot may not be used for its sign-in ("" = it may): its settings name a sign-in
    (v0.181.324) that this coordinator has not finished (signed out, then the doctor saw the
    owner's Roblox account)."""
    rec = reseeds(store, project).get(sid) or {}
    want = str((cfg or {}).get("signin_id") or "")
    if want and (want == rec.get("signin_id") or want in (rec.get("seen") or [])):
        want = ""                     # begun already (a newer order may have replaced it)
    have = str(rec.get("signin_id") or "")
    if not want and (not have or (rec.get("state") == "ready" and rec.get("signed_out") == have)):
        return ""
    who = str((cfg or {}).get("signin_owner") if want else rec.get("owner") or "") or "its owner"
    return (f"{sid} needs {who}'s Roblox sign-in before {project} uses it "
            f"({rec.get('state') or 'waiting'}: {str(rec.get('detail') or 'signing it out')[:200]})")


def account_block(store, project: str, sid: str, cfg: Optional[dict]) -> str:
    """v0.181.371: signin_block, or the slot's recorded Roblox account was not the one signed in
    (account_failed): no gate starts there before the account check passes."""
    why = signin_block(store, project, sid, cfg)
    rec = reseeds(store, project).get(sid) or {}
    if why or not rec.get("account") or rec.get("state") not in NOT_READY:
        return why                    # Check again (waiting, reseeding) is not a passed check
    return (f"{sid} needs {rec.get('owner') or 'its owner'}'s Roblox sign-in before {project} "
            f"uses it ({str(rec.get('detail') or '')[:200]})")


def _start_signin(store, project: str, slot: str, want: str, owner: str, rid: int,
                  rec: dict) -> None:
    """A new record that signs the slot out, then checks the owner's Roblox account."""
    seen = [x for x in (rec.get("seen") or []) if x != want][-(SEEN_MAX - 1):] + [want]
    set_reseed(store, project, slot, state=None)
    set_reseed(store, project, slot, state="waiting", since=time.time(), tries=0, step="",
               doctor=[], detail=f"signing the slot out for {owner or 'its owner'}",
               signin_id=want, signout=True, account=True, roblox_user=rid, owner=owner,
               seen=seen)


def assigned(c, P, slot: str, actor: str, from_project: str = "", reseed: bool = False,
             retry: bool = False, accept: bool = False, signin: Optional[dict] = None) -> dict:
    """The router moved the slot to this project: clear an old release record; `reseed` (a real
    move, not a slot given back): get the slot ready for this project's game (`tick`). `retry`
    (Check again): reseed it now; `accept` (Use anyway): the admin takes it as it is.
    v0.181.324: `signin` {signin_id, owner, roblox_user} (a move to another user, or Check
    again while one is pending) starts that sign-in now, whatever the settings say yet; one the
    settings name is started by `tick`; a reseed order keeps one begun."""
    tm = getattr(c, "tracks", None)
    if tm is not None:
        P = tm.main_of(P)
    slot = str(slot or "").strip()
    if not slot:
        raise SlotPoolError("slot is required")
    # v0.181.354 (D64): a Windows slot (as the project's settings name it) never serves a
    # project whose studio_sync is manual: Use anyway and a move with no sign-in are refused;
    # a move to another user still signs the old owner out (the answer says it takes no track)
    cfg0 = slot_cfg(P, slot)
    unsynced = SL.sync_refusal({**cfg0, "id": slot}, P.profile) if cfg0 else ""
    # a slot given back (the router's _give_back after a move that did not finish: no reseed,
    # no retry, no Use anyway, no sign-in) is always taken: it was this project's already
    given_back = not (reseed or retry or accept or signin)
    if unsynced and not given_back and (
            accept or (not (signin and str(signin.get("signin_id") or "").strip())
                       and not (reseeds(c.store, P.id).get(slot) or {}).get("signout"))):
        c.store.event(P.id, "", "slot_sync_refused", detail={"slot": slot, "why": unsynced[:400]})
        raise SlotPoolError(unsynced[:500])
    sign = None
    if signin and str(signin.get("signin_id") or "").strip():
        sign = (str(signin["signin_id"])[:40], str(signin.get("owner") or "")[:80],
                _rid(signin.get("roblox_user")))
        old = reseeds(c.store, P.id).get(slot) or {}
        if sign[0] != old.get("signin_id") and sign[0] in (old.get("seen") or []):
            # an older order delivered again after a newer one: never restarted
            c.store.event(P.id, "", "slot_signin_stale", detail={"slot": slot})
            return {"ok": True, "detail": f"{slot}: an older sign-in, ignored"}
    if accept or retry:
        rec = reseeds(c.store, P.id).get(slot) or {}
        cur = rec.get("state")
        if cur == "reseeding":
            raise SlotPoolError(f"{slot} is being reseeded now: wait for the slot doctor")
        if accept and rec.get("signin_id") and not (rec.get("state") == "ready"
                                                   and rec.get("signed_out") == rec["signin_id"]):
            # v0.181.324: a slot that changed users is used only once the doctor saw the new
            # owner's Roblox account (Use anyway would run gates on someone else's account)
            raise SlotPoolError(f"{slot} needs {rec.get('owner') or 'its owner'}'s Roblox sign-in "
                                "first: Use anyway cannot skip the account check")
        if accept and cur == "needs_signin" and rec.get("account") and \
                _rid(cfg0.get("roblox_user")):
            raise SlotPoolError(f"{slot} is signed in to another Roblox account than the one it is "
                                "recorded for: Use anyway cannot skip the account check. Sign in to "
                                "the recorded one, or correct the record (Access → Machines)")
        if accept:
            set_reseed(c.store, P.id, slot, state="manual", step="",
                       detail=f"used as it is ({actor} chose Use anyway on Access → Machines)")
        elif sign and rec.get("signin_id") != sign[0]:
            _start_signin(c.store, P.id, slot, sign[0], sign[1], sign[2], rec)
        elif sign:
            set_reseed(c.store, P.id, slot, state="waiting", step="", doctor=[],
                       detail="checking again", owner=sign[1], roblox_user=sign[2])
        else:
            set_reseed(c.store, P.id, slot, state="waiting", step="", doctor=[],
                       detail="checking again")
        c.store.event(P.id, "", "slot_reseed_" + ("accepted" if accept else "retried"),
                      detail={"slot": slot, "actor": actor})
        return {"ok": True, "detail": f"{slot}: " + ("used as it is" if accept
                                                     else "reseed and check again")
                + (f"; it takes no track: {unsynced}"[:300] if unsynced else "")}
    forget(c.store, P.id, slot)
    if reseed:
        keep = {k: v for k, v in (reseeds(c.store, P.id).get(slot) or {}).items()
                if k in ACCOUNT_KEYS} if (reseeds(c.store, P.id).get(slot) or {}).get(
                    "signin_id") else {}
        set_reseed(c.store, P.id, slot, state=None)     # a new move starts a new record
        host_waits(c.store, P.id, slot, False)
        if sign:
            _start_signin(c.store, P.id, slot, sign[0], sign[1], sign[2], keep)
            set_reseed(c.store, P.id, slot, source=from_project)
            c.store.event(P.id, "", "slot_signin_started", detail={"slot": slot,
                                                                   "owner": sign[1]})
        else:
            set_reseed(c.store, P.id, slot, state="waiting", since=time.time(), tries=0,
                       step="", doctor=[], detail="waiting for the slot in the project's settings",
                       source=from_project, **keep)    # a sign-in begun stays
    c.store.event(P.id, "", "slot_assigned", detail={
        "slot": slot, "from": from_project, "actor": actor, "reseed": bool(reseed)})
    return {"ok": True, "detail": f"{slot} is now {P.id}'s"
                                  f"{(' (from ' + from_project + ')') if from_project else ''}"
                                  f"{'; reseed next' if reseed else ''}"
                                  + (f"; it takes no track: {unsynced}"[:300] if unsynced else "")}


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
    if state.get("state") == "ready":
        store.set_meta(f"slot_account_alert:{project}:{slot}", "")
    if state.get("tries") == 0 or state.get("state", "") is None:
        store.set_meta(f"slot_reseed_alert:{project}:{slot}", "")   # a new run of tries
    return out


REFUSED = "slot_refused:"        # meta slot_refused:<project>:<slot> = [first, last] refusal


def host_waits(store, project: str, slot: str, refused: bool) -> bool:
    """The slot's host was just asked and refused this PC's key, or let it in. True while a refusal
    is waited for (slots.KEY_WAIT_S from the first one): the host asks the router every 5 minutes
    whom it lets in, so nothing failed yet."""
    key, now = f"{REFUSED}{project}:{slot}", time.time()
    first, last = _refusals(store, project, slot)
    if not refused:
        if first:
            store.set_meta(key, "")
        return False
    if not first or now - last > RETRY_ERROR_S * 2:       # an old refusal says nothing about this one
        first = now
    store.set_meta(key, json.dumps([first, now]))
    return now - first < SL.KEY_WAIT_S


def _refusals(store, project: str, slot: str) -> tuple:
    try:
        first, last = json.loads(store.meta(f"{REFUSED}{project}:{slot}") or "[0, 0]")
        return float(first), float(last)
    except (TypeError, ValueError):
        return 0.0, 0.0


def blocked(store, project: str, slot: str, profile=None) -> str:
    """Why the project must not use the slot now ("" = it may): released for another project,
    or not reseeded for this one yet, or (v0.181.324, with the project's `profile`) its
    settings name a sign-in not done yet. v0.181.355 (fix355): or its upgrade runs
    (slotkeep.upgrade_block_store)."""
    if profile is not None:
        cfg = ((getattr(profile, "raw", None) or {}).get("slots") or {}).get(slot)
        why = signin_block(store, project, slot, cfg if isinstance(cfg, dict) else None)
        if why:
            return why
    rel = released(store, project, slot)
    if rel:
        return f"{slot} was released for {rel.get('to') or 'another project'} (Access → Machines)"
    st = reseeds(store, project).get(slot) or {}
    if st.get("state") in NOT_READY:
        return (f"{slot} is not ready for {project} yet ({st.get('state')}: "
                f"{str(st.get('detail') or '')[:200]})")
    first = _refusals(store, project, slot)[0]
    if first and time.time() - first < SL.KEY_WAIT_S:
        return f"{slot}'s host does not let this PC in yet (it asks the router every 5 minutes whom it lets in)"
    # v0.181.355 (fix355): nor while its upgrade runs (the slot's own installer -Repair), as the
    # store keeps it (tracks create --slot, set-slot, the fill, the main Studio's gate)
    from . import slotkeep as SK
    return SK.upgrade_block_store(store, project, slot)


def status(store, projects) -> dict:
    """{project: {slot: state}} for the heartbeat (only projects with a reseed)."""
    out = {}
    for pid in sorted(projects or []):
        r = reseeds(store, pid)
        if r:
            out[pid] = {k: {x: v.get(x) for x in ("state", "detail", "ts", "step", "doctor",
                                                  "account", "owner", "signin_id", "signed_out",
                                                  "profiles_reset", "setup_warnings",
                                                  "place_warning")   # v0.181.354 (D62)
                            if v.get(x) is not None and (x in ("state", "detail", "ts", "step",
                                                               "doctor") or v.get(x))}
                        for k, v in r.items()}
    return out


def use(c) -> dict:
    """v0.181.337 (gap audit): {project: {slot: "gate" | "bound"}} for the heartbeat: a slot
    whose lock is held (a gate runs) or a live track is bound to (Access -> Machines shows it).
    Slots in neither state are left out. Never raises."""
    out: dict = {}
    try:
        from .tracks.manager import LIVE_STATES
        held = {str(l["resource"])[len(SL.LOCK_PREFIX):] for l in c.store.locks()
                if str(l.get("resource") or "").startswith(SL.LOCK_PREFIX)}
        for pid in sorted(c.projects or {}):
            P = c.projects[pid]
            mine = {}
            for sid in SL.configured(P.profile):
                if sid in held:
                    mine[sid] = "gate"
                elif any(str((r.get("data") or {}).get("slot") or "") == sid
                         for r in c.store.tracks(pid) if r["state"] in LIVE_STATES):
                    mine[sid] = "bound"
            if mine:
                out[pid] = mine
    except Exception:                                            # noqa: BLE001
        pass
    return out


def _host_error(rc: int, out: str, slot: Optional[dict] = None,
                script: str = "foundry-slot") -> str:
    """Why a slot command failed, in words. v0.181.354 (C-13): a missing script only for exit
    127 with the shell's own "not found" naming `script` (the reseed's and checkout's output
    carries text of the game's tools, which may name a missing file of their own)."""
    tail = (out or "").strip().splitlines()[-1:] or [""]
    win = bool(slot and slot.get("os") == "windows")
    base = str(script or "foundry-slot").rsplit("/", 1)[-1]
    if rc == 127 and re.search(r"(^|[\s/:])" + re.escape(base)
                               + r": (command not found|not found|No such file)", out or "", re.M):
        if base != "foundry-slot":
            return (f"the Windows slot has no {base}: run install\\slot.ps1 on it again" if win
                    else f"the slot has no {base}: update its image (or run setup-host.sh "
                         "--repair on its host)")
        return ("the Windows slot has no foundry-slot: run install\\slot.ps1 on it (v0.181.346 "
                "or newer)" if win else "the slot host has no foundry-slot: run setup-host.sh on it")
    if rc == 2 and ("unknown option" in out or "say what to do" in out):
        if win:
            return ("the Windows slot's foundry-slot is older than this coordinator: run "
                    f"install\\slot.ps1 on it again ({tail[0][:200]})")
        return ("the slot host's foundry-slot is older than v0.181.308 (no reseed): run "
                "setup-host.sh --repair on it, or update the slot image first")
    return f"rc {rc}: {tail[0][:300]}"


def _foundry_slot(slot: dict, args: list, timeout: float, lanes: bool = False,
                  stdin: Optional[bytes] = None) -> tuple:
    """Run foundry-slot on the slot host: the installed one, else (older than v0.181.308) the
    copy in the slot's image checkout, which a slot image update brings to the release.
    v0.181.346 (D49 W3): on a Windows slot install/slot.ps1's C:/Foundry/bin/foundry-slot, else
    (installed before v0.181.346) the copy in the slot's Foundry checkout, which the coordinator
    keeps at its own release. v0.181.347 (D60): `lanes` runs it as a Windows slot's non-admin
    lanes account (exec_argv), never as its admin."""
    from . import slotkeep as SK
    root = SL.host_root(slot)
    if slot.get("os") == "windows":
        argv = SL.exec_argv if lanes else SL.host_argv
        kw = {"stdin": stdin} if stdin is not None else {}
        rc, out = SK._run(argv(slot, [SL.FOUNDRY_SLOT_WIN] + args), timeout=timeout, **kw)
        fdir = str(slot.get("foundry_host_dir") or "").rstrip("/")
        # only bash's own "not found" for the installed script: foundry-slot's output may name
        # a missing file itself (a relay file, a push's tail), and is never run twice
        # v0.181.354 (C-10): never with standard input (a reset's password and slot key): only
        # the installed C:/Foundry/bin/foundry-slot decides where they go
        if rc == 127 and stdin is None and SL.FOUNDRY_SLOT_WIN in out and fdir and root:
            alt = fdir + "/contrib/studio-slot/windows/foundry-slot"
            rc2, out2 = SK._run(argv(slot, ["bash", alt, "--root", root] + args),
                                timeout=timeout, **kw)
            if rc2 != 127:
                return rc2, out2
        return rc, out
    rc, out = SK._run(SL.host_argv(slot, ["foundry-slot"] + args), timeout=timeout)
    if rc == 2 and "unknown option" in out and root and not SL.limited(slot):
        alt = root + "/image-src/contrib/studio-slot/proxmox/foundry-slot.sh"
        rc2, out2 = SK._run(SL.host_argv(slot, ["bash", alt, "--root", root] + args),
                            timeout=timeout)
        if rc2 != 127 and "No such file" not in out2:
            return rc2, out2
    return rc, out


def _num(v) -> float:
    try:
        return max(0.0, float(v))
    except (TypeError, ValueError):
        return 0.0


def _doctor_lines(out: str) -> list:
    return [x.strip() for x in (out or "").splitlines() if x.startswith(("ok ", "FAIL "))]


def _signin_reason(fails: list, owner: str, win: bool = False) -> str:
    who = f"{owner}'s" if owner else "the owner's"
    if win:
        # v0.181.348 (D61): the owner signs in to the Studio account first
        return (f"needs {who} sign-in: Remote Desktop to the slot as its Studio account (its "
                "password: My account → My slots, or Access → Machines), open Studio and sign "
                "in to Roblox with their own account, then Check again: "
                + "; ".join(fails))[:500]
    return (f"needs {who} Roblox sign-in on the slot desktop: " + "; ".join(fails))[:500]


def new_studio_password() -> str:
    """Five groups of four, each kind of letter present (Windows' complexity rule, if set)."""
    import secrets as _s
    alpha = "".join(PW_SETS)
    while True:
        pw = "-".join("".join(_s.choice(alpha) for _ in range(4)) for _ in range(5))
        if all(any(ch in cs for ch in pw) for cs in PW_SETS):
            return pw


def _router_code(e) -> tuple:
    """v0.181.354: (HTTP status, error code) of a router refusal ((0, "") when none is named):
    FoundryError's "HTTP <status> <code>" text, or a FoundryDenied's code."""
    m = re.search(r"\bHTTP (\d{3}) ([A-Za-z_]+)", str(e))
    if m:
        return int(m.group(1)), m.group(2)
    return 0, str(getattr(e, "code", "") or "")


def _key_done(e) -> bool:
    """v0.181.354 (D62): a key confirm the router answered with nothing left to drop: 409
    stale (another sign-in now) or 404/409 no_delivery (no key held: dropped already)."""
    status, code = _router_code(e)
    return code in ("stale", "no_delivery") and status in (0, 404, 409)


def _key_confirm(slot: dict, project: str, box: dict, attempt: str) -> None:
    """v0.181.354 (D62): tell the router the slot wrote its new key (it drops its copy). Raises
    when the router did not take it (a stale or no_delivery answer counts as taken)."""
    try:
        box["router"]._req("POST", STUDIO_PW_PATH, {
            "project": project, "slot": str(slot.get("id") or ""),
            "signin_id": str(box.get("signin_id") or ""), "attempt": attempt,
            "slot_key_confirm": True}, timeout=30)
    except Exception as e:                                       # noqa: BLE001
        if not _key_done(e):
            raise


def _confirm_lost(slot: dict, project: str, box: dict) -> None:
    """A reset that set its password but whose confirm was lost (box["pw_unconfirmed"]: its
    attempt id and account, never the password): confirmed now, at the start of any reseed of
    the Windows slot, so the router (and the owner's My account) holds the account's real
    password whatever this try does.
    v0.181.354 (D62): and a lost key confirm (box["key_unconfirmed"]: its attempt id only,
    never the key) first."""
    client, sign = box.get("router"), str(box.get("signin_id") or "")
    kprev = box.get("key_unconfirmed")
    if client is not None and sign and isinstance(kprev, dict) and kprev.get("attempt"):
        try:
            _key_confirm(slot, project, box, str(kprev["attempt"]))
            box["key_unconfirmed"] = None
        except Exception:                                        # noqa: BLE001
            pass                              # kept: the next try sends it again
    prev = box.get("pw_unconfirmed")
    if client is None or not sign or not isinstance(prev, dict) or not prev.get("attempt") \
            or not prev.get("account"):
        return
    try:
        client._req("POST", STUDIO_PW_PATH, {"project": project, "slot": str(slot.get("id") or ""),
                                             "signin_id": sign, "attempt": prev["attempt"],
                                             "account": prev["account"], "confirm": True},
                    timeout=30)
        box["pw_unconfirmed"] = None
    except Exception as e:                                       # noqa: BLE001
        if " 409 stale " in f" {e} " or " 409 no_signin " in f" {e} ":
            box["pw_unconfirmed"] = None      # replaced since, or another sign-in: nothing to keep
        # else kept: the next try sends it again (no new password is staged over it)


# v0.181.354 (fix354): the first scripts release whose reset reads the attempt (line 2 of its
# standard input) and names it in its password line; an older slot's reset sets a password the
# coordinator can never confirm (and every retry changes it again)
SIGNOUT_SCRIPTS = "0.181.354"


def scripts_read(c, P, sid: str) -> Optional[str]:
    """v0.181.354 (fix354): a Windows slot's scripts release as the upkeep last read it from
    `foundry-slot status` (slotkeep keeps it in this process: c._slotkeep[project][slot]
    ["status"]["scripts"], as the heartbeat's slots block gets it): "X.Y.Z", "" when read
    without a release mark, None when never read since the coordinator started."""
    st = ((getattr(c, "__dict__", {}).get("_slotkeep") or {}).get(P.id) or {}).get(sid)
    if not isinstance(st, dict) or not isinstance(st.get("status"), dict):
        return None
    ver = str(st["status"].get("scripts") or "")
    return ver if re.fullmatch(r"\d+\.\d+\.\d+", ver) else ""


def _scripts_refusal(ver) -> str:
    """v0.181.354 (fix354): why a slot whose scripts were read as `ver` (scripts_read's value,
    kept in box["scripts_release"] by the tick) gets no Studio reset ("" = it may)."""
    from . import slotkeep as SK
    if ver is None:
        # fix354 F3: _win_signout reads the scripts itself first (C354-1), so it never passes
        # None; kept for any other caller, worded as that read's failure
        return ("the slot's scripts release could not be read, so the Studio account was not "
                "reset: the next try reads it again (foundry-slot status as its administrator)")
    if not ver:
        return (f"the slot's scripts carry no release mark (older than v{SIGNOUT_SCRIPTS}), so "
                "the Studio account was not reset: run install\\slot.ps1 -Repair on it as its "
                "administrator, then Check again")
    if SK._older(str(ver), SIGNOUT_SCRIPTS):
        return (f"the slot's scripts are v{ver}, older than v{SIGNOUT_SCRIPTS} (their reset's "
                "answer names no attempt: its new password could never be confirmed), so the "
                "Studio account was not reset: run install\\slot.ps1 -Repair on it as its "
                "administrator, then Check again")
    return ""


def _read_scripts(slot: dict, box: dict) -> tuple:
    """v0.181.354 (fix354, C354-1): the slot's scripts release read by the reset itself, with the
    upkeep's own command, timeout and parser (slotkeep.read_status: `foundry-slot status` as the
    admin). (release, "") with box["scripts_release"] and box["status_read"] (parse_status's
    answer, without the lanes check) set, which the tick's collect keeps where the upkeep keeps
    its reads; (None, why) when it could not be read (nothing kept: the next try reads again)."""
    from . import slotkeep as SK
    try:
        sts = (SK.read_status(slot) if slot.get("os") == "windows" and SK._remote(slot)
               else {"error": "the slot names no host"})
    except Exception as e:                                       # noqa: BLE001
        sts = {"error": f"{type(e).__name__}: {e}"}
    if not isinstance(sts, dict) or "error" in sts:
        err = SL._one_line(str((sts if isinstance(sts, dict) else {}).get("error")
                               or "no answer"), 200)
        return None, (f"the slot's scripts release could not be read (foundry-slot status as its "
                      f"administrator: {err}), so the Studio account was not reset: the next try "
                      "reads it again")
    kept = {k: v for k, v in sts.items() if k != "lanes_check"}
    box["status_read"] = kept
    raw = str(kept.get("scripts") or "")
    ver = raw if re.fullmatch(r"\d+\.\d+\.\d+", raw) else ""
    box["scripts_release"] = ver
    return ver, ""


def keep_status(c, P, sid: str, sts: dict) -> None:
    """v0.181.354 (fix354, C354-1): a `foundry-slot status` the reset read itself, kept where the
    upkeep keeps its own reads (c._slotkeep[project][slot]["status"], as slotkeep's collect
    does), so scripts_read, the board and the heartbeat see it. Never raises."""
    from . import slotkeep as SK
    try:
        st = c.__dict__.setdefault("_slotkeep", {}).setdefault(P.id, {}).setdefault(
            sid, {"at": -1e18})
        SK._relay_event(c, P, sid, st.get("status"), sts)
        clock = getattr(c, "clock", None)
        # v0.181.355 (fix355, round 2): as the upkeep keeps its reads (an upgrade line that
        # could not be read keeps the last reading of it)
        SK._keep_read(st, sts, float(clock() if callable(clock) else time.time()))
    except Exception as e:                                       # noqa: BLE001
        log.warning("%s: slot %s: the reset's status read not kept: %s", P.id, sid, e)


def _win_signout(slot: dict, project: str, game: str, box: dict,
                 studio_only: bool = False) -> tuple:
    """v0.181.348 (D61): reset a Windows slot's Studio account (see the module docstring).
    (rc, output) like foundry-slot's; box["pw_confirmed"] once the router took the new
    password. The password itself goes nowhere else. studio_only: a reset of the same owner's
    sign-in again (Studio found signed in to another Roblox account): the Studio account
    only; the lanes account, its lane stores and the game copies are the owner's and stay.
    v0.181.354 (fix354): box["signout_done"] when the reset counts as done for the sign-in:
    this attempt's password line confirmed by the router, then "reseed: <account> signed out",
    then "reseed: slot key written" when a key was sent, whatever the exit code. Refused before
    anything is staged or run when box["scripts_release"] (the upkeep's last read of the slot's
    scripts, put there by the tick) is older than SIGNOUT_SCRIPTS or carries no release mark.
    v0.181.354 (fix354, C354-1): never read (after a move the slot sits under the new project in
    a reseed state the upkeep skips, so it never would be), or last read as refused: read here
    first (_read_scripts), then the same rule; a failed read refuses, naming why, and the next
    try reads again."""
    import secrets as _s
    box.pop("signout_done", None)
    sid = str(slot.get("id") or "")
    client, sign = box.get("router"), str(box.get("signin_id") or "")
    if client is None or not sign:
        return 1, "no router client or sign-in for the Studio account's new password"
    if box.get("scripts_release") is None or _scripts_refusal(box.get("scripts_release")):
        # never read here, or last read as refused: read now (a refused slot sits in a reseed
        # state the upkeep skips too, so after the owner's -Repair and Check again only this
        # read sees the new scripts)
        _ver, err = _read_scripts(slot, box)
        if err:
            return 1, err
    why = _scripts_refusal(box.get("scripts_release"))
    if why:
        return 1, why
    _confirm_lost(slot, project, box)
    if box.get("pw_unconfirmed"):
        # the account may hold that earlier password: a new one staged over it, and this reset
        # stopped before it set its own, would leave the router without the account's password
        return 1, ("the router did not take the confirm of the Studio account's last password: "
                   "the next try sends it again before any new one")
    attempt = _s.token_hex(8)
    body = {"project": project, "slot": sid, "signin_id": sign, "attempt": attempt}
    pw = new_studio_password()
    try:
        ans = client._req("POST", STUDIO_PW_PATH, {**body, "password": pw}, timeout=30)
    except Exception as e:                                       # noqa: BLE001
        # v0.181.354 (C-9): the router takes the stage only from this coordinator's heartbeat
        # key (or a key naming the project), and only while a reset is due for the sign-in
        code = _router_code(e)[1]
        if code == "forbidden":
            return 1, ("the router refused the Studio account's new password from this "
                       "coordinator's key (403 forbidden: it takes it only from the key the "
                       f"coordinator heart-beats with, or one whose projects name {project}), so "
                       "the Studio account was not reset")
        if code == "not_due":
            return 1, ("the router has no Studio reset due for this sign-in (409 not_due), so "
                       "the Studio account was not reset: Check again on Access → Machines if "
                       "the move is still pending")
        return 1, (f"the router did not take the Studio account's new password, so it was not "
                   f"reset ({str(e)[:200]}): unlock Access → Secrets if it is locked")
    # v0.181.354 (D62): the slot's new key, when the router holds one for this sign-in (a
    # change of user); never with --studio-only (the same owner: the key stays)
    ans = ans[0] if isinstance(ans, tuple) and ans else ans
    key = "-"
    if not studio_only and isinstance(ans, dict) and ans.get("slot_key") is not None:
        key = ans.get("slot_key")
        if not isinstance(key, str) or not SLOT_KEY_RE.fullmatch(key):
            pw = key = ""
            return 1, ("the router answered a slot key the slot would refuse (not 20 to 200 "
                       "letters, digits, - or _), so the Studio account was not reset: the "
                       "next try asks again")
    if not studio_only and isinstance(ans, dict):
        # v0.181.354 (D62): the router could not hold the slot's new key, or keeps it back on
        # http: stop before the reset (nothing disabled or wiped), the old key works no more
        lost = ans.get("slot_key_missing")
        if lost:
            pw = key = ""
            why = re.sub(r"[\x00-\x1f\x7f]+", " ", str(lost)).strip()[:100] or "no reason given"
            return 1, (f"the slot's new key was lost at the move ({why}): make a new code for "
                       "the slot on Access → Machines and run install\\slot.ps1 on it again, "
                       "then Check again")
        if ans.get("slot_key_withheld"):
            pw = key = ""
            return 1, ("the router sends the slot's new key only over https: use the router's "
                       "https address for this coordinator, or allow http on Access → Secrets, "
                       "then Check again")
    sent = key != "-"
    rc, out = _foundry_slot(slot, ["reseed", "--slot", sid, "--project", project, "--game", game,
                                   "--signout"] + (["--studio-only"] if studio_only else []),
                            STEP_TIMEOUT_S["reseed"] + WIN_RESET_EXTRA_S,
                            stdin=f"{pw}\n{attempt}\n{key}\n".encode("ascii"))
    pw = key = ""
    if sent and re.search(r"^reseed: slot key written\s*$", out or "", re.M):
        # the slot holds its new key: the router drops its copy (3 tries; a lost confirm is
        # kept as its attempt id and sent first by the next try)
        for i in range(3):
            if i:
                time.sleep(5 * i)
            try:
                _key_confirm(slot, project, box, attempt)
                box["key_unconfirmed"] = None
                break
            except Exception:                                    # noqa: BLE001
                pass
        else:
            box["key_unconfirmed"] = {"attempt": attempt}
    # v0.181.354 (C-5): the password line counts only with this reset's own attempt id
    m = re.search(r"^studio password: set for ([A-Za-z0-9][A-Za-z0-9_.-]{0,19}) \(attempt "
                  + re.escape(attempt) + r"\)\s*$", out or "", re.M)
    if not m:
        if rc != 0 and ("not signed out by Foundry yet" in (out or "")
                        or (studio_only and "unknown option: --studio-only" in (out or ""))):
            return rc, ("the slot's foundry-slot is older than v0.181.348 (it cannot reset the "
                        "Studio account): run install\\slot.ps1 on it again")
        if re.search(r"^studio password: set for [A-Za-z0-9][A-Za-z0-9_.-]{0,19}\s*$",
                     out or "", re.M):
            # a reset older than v0.181.354 (its line names no attempt): not confirmed
            return 1, ("the slot's foundry-slot is older than v0.181.354 (its reset's answer "
                       "names no attempt): run install\\slot.ps1 -Repair on it, then Check "
                       "again (the Studio account is reset again)")
        if re.search(r"^studio password: set for \S+ \(attempt ", out or "", re.M):
            return 1, ("the slot's reset answered for another attempt than this one: not "
                       "confirmed; the next try resets the Studio account again")
        return rc, out
    err = ""
    for i in range(3):
        if i:
            time.sleep(5 * i)
        try:
            client._req("POST", STUDIO_PW_PATH, {**body, "account": m.group(1), "confirm": True},
                        timeout=30)
            box["pw_confirmed"] = True
            box["pw_unconfirmed"] = None
            # v0.181.354 (fix354): done for the sign-in, whatever the exit, once foundry-slot
            # said after this attempt's line that the account was signed out (and wrote the
            # slot's new key when one was sent); a later step that failed (account-setup, the
            # lanes key, the place) is finished by the next plain reseed's account-setup
            # -IfDue, never by a second reset. The attempt binding keeps a line from the
            # lanes account's tools from passing for it (they cannot know the attempt).
            rest = (out or "")[m.end():]
            box["signout_done"] = bool(
                re.search(r"^reseed: " + re.escape(m.group(1)) + r" signed out\b", rest, re.M)
                and (not sent or re.search(r"^reseed: slot key written\s*$", rest, re.M)))
            return rc, out
        except Exception as e:                                   # noqa: BLE001
            err = str(e)[:200]
    # its attempt (never the password) is kept: the next try confirms it first
    box["pw_unconfirmed"] = {"attempt": attempt, "account": m.group(1)}
    return 1, (f"the Studio account's password was set, but the router did not confirm it "
               f"({err}): the next try resets it again")


RESET_WARNING_PREFIX = "studio-reset: "     # v0.181.354 (fix354, R354-4)


def _one_warning(w: str) -> str:
    return re.sub(r"[\x00-\x1f\x7f]+", " ", w).strip()[:200]


def _setup_lines(box: dict, out: str, reset_only: bool = False,
                 studio_only: bool = False) -> None:
    """A Windows reseed's warnings for the reseed record (box["setup_warnings"]): account-setup's
    "account-setup: warning: <text>" lines (v0.181.353; at most 5), and (v0.181.354, fix354,
    R354-4) studio-reset's own "studio-reset: warning: <text>" lines, which foundry-slot
    forwards (a Store app or a Windows profile entry that would not go, a task left; at most 5,
    kept as "studio-reset: <text>"). They share setup_warnings and its notice rules: a later
    clean setup ("account-setup: done" with no warning in that reseed) clears them, and
    lane-keys never does (they are no missing model key). `reset_only`: a Studio-only reset's
    output (no account-setup of its own), whose warnings join the ones already found.
    fix354 F2: `studio_only` (implied by reset_only): `out` is a -StudioOnly reset's, which gives
    no account a fresh profile. box["setup_studio_only"] is True while every warning found in
    this reseed came from such a reset's own lines (no account-setup warning), so the Lead's
    notice says the Studio account was reset again, not that the accounts got fresh profiles."""
    studio_only = studio_only or reset_only
    warn = [] if reset_only else [_one_warning(w) for w in re.findall(
        r"^account-setup: warning: (.+)$", out or "", re.M)][:5]
    reset = [(RESET_WARNING_PREFIX + w)[:200] for w in (_one_warning(x) for x in re.findall(
        r"^studio-reset: warning: (.+)$", out or "", re.M)) if w][:5]
    if warn or reset:
        box["setup_studio_only"] = bool(studio_only and not warn and (
            not box.get("setup_warnings") or box.get("setup_studio_only") is True))
        box["setup_warnings"] = list(dict.fromkeys(
            list(box.get("setup_warnings") or []) + warn + reset))[:10]
    elif not reset_only and re.search(r"^account-setup: done\s*$", out or "", re.M):
        box["setup_clean"] = True         # a setup without warnings clears the last


def _reseed_work(slot: dict, project: str, workspace: str, branch: str, box: dict) -> None:
    """The worker: host reseed, push, checkout, doctor. Results into `box`. box["acct"]
    (v0.181.324): {signout, account, roblox_user, owner} from the reseed record."""
    from . import slot_ssh
    from . import slotkeep as SK
    sid = str(slot.get("id") or "")
    acct = box.get("acct") or {}
    rid = _rid(acct.get("roblox_user"))
    owner = str(acct.get("owner") or "")
    win = slot.get("os") == "windows"
    try:
        game = SL.game_folder(project, SL.game_push_url(slot))
        box["step"] = "reseed"
        if SL.limited(slot):
            why = slot_ssh.no_access(sid)      # v0.181.375 (D73): nothing failed, it is not time yet
            if why:
                box["busy"] = why
                return
            if acct.get("signout"):
                # this user's key signs nobody out. The router allows it on the slot only once an
                # admin's coordinator has: then this is a plain reseed
                acct = {**acct, "signout": False}
                box["signed_out"] = True
        if win:
            _confirm_lost(slot, project, box)
        if win and acct.get("signout"):
            rc, out = _win_signout(slot, project, game, box,
                                   studio_only=acct.get("signout_mode") == "studio")
            if box.get("signout_done"):
                # the account was reset and the router holds its password: signed out for this
                # sign-in, whatever the exit (v0.181.354, fix354: a later step that failed
                # still fails this reseed below; the next try is a plain reseed whose
                # account-setup -IfDue finishes the setup, never a second reset)
                box["signed_out"] = True
        else:
            rc, out = _foundry_slot(slot, ["reseed", "--slot", sid, "--project", project,
                                           "--game", game]
                                    + (["--signout"] if acct.get("signout") else []),
                                    STEP_TIMEOUT_S["reseed"])
        if win:
            # v0.181.353 (D62): both accounts' profiles were made again and their settings
            # written again (account-setup); kept in the reseed record, even when a later step
            # fails (the reset is not run twice)
            m = re.search(r"^reseed: ([A-Za-z0-9_.-]{1,20}) and ([A-Za-z0-9_.-]{1,20}) set up "
                          r"again \(fresh profiles\)\s*$", out or "", re.M)
            if m:
                box["profiles_reset"] = {"studio": m.group(1), "lanes": m.group(2)}
            # its warnings (no model key for the lanes' Kilo or OpenCode yet: Lanes: on, then
            # the installer again) reach the reseed record, an event and the board
            # v0.181.354 (fix354, R354-4): the reset's own warnings too
            # (fix354 F2: a -StudioOnly reset's are worded as such in the Lead's notice)
            _setup_lines(box, out, studio_only=bool(
                acct.get("signout") and acct.get("signout_mode") == "studio"))
            # v0.181.354 (D62): the Studio account's place (-PlaceOnly, every reseed): its own
            # warning, never one of setup_warnings (the upkeep's lane-keys cannot fix it); the
            # latest is kept, and a place write without one clears it
            pw_lines = re.findall(r"^account-setup: place warning: (.+)$", out or "", re.M)
            if pw_lines:
                box["place_warning"] = re.sub(r"[\x00-\x1f\x7f]+", " ",
                                              pw_lines[-1]).strip()[:200] or "(no text)"
            elif re.search(r"^account-setup: studio place written for \S+", out or "", re.M):
                box["place_clean"] = True
        if rc == 3:
            box["busy"] = (out.strip().splitlines() or ["busy"])[-1][:300]
            return
        if rc != 0:
            box["error"] = "foundry-slot reseed: " + _host_error(rc, out, slot)
            # (a Windows slot's sign-out reads the slot's scripts first and gives that answer in words)
            box["refused"] = SL.key_refused(out) and (rc == 255 or out.startswith("the slot's scripts release"))
            return
        if acct.get("signout"):
            if "signed out" not in out or (win and not box.get("signout_done")):
                # an older foundry-slot took the order without --signout's meaning: never go on
                # with the old user's sign-in on the slot
                box["error"] = ("foundry-slot reseed did not sign the slot out (an older "
                                "foundry-slot): " + ("run install\\slot.ps1 on the slot again"
                                                     if win else "run setup-host.sh --repair "
                                                     "on the slot host"))
                return
            box["signed_out"] = True
        if acct.get("account") or rid:
            box["step"] = "account"
            if not rid:
                box["signin"] = (f"{owner or 'the owner'} has no Roblox user id: set it on My "
                                 "account (or an admin on Access → Users), sign in to Roblox on "
                                 + ("the slot (Remote Desktop as its Studio account, the "
                                    "password on My account → My slots)" if win else
                                    "the slot desktop") + ", then Check again")
                return
            rc, out = _foundry_slot(slot, ["doctor", "--slot", sid, "--account-only",
                                           "--roblox-user", str(rid)], STEP_TIMEOUT_S["doctor"])
            lines = _doctor_lines(out)
            box["doctor"] = lines[-12:]
            if rc != 0:
                fails = [x[5:] for x in lines if x.startswith("FAIL ")]
                if win and fails and fails[0].startswith(("relay:", "studio:", "mcp:")) and \
                        (box.get("signed_out") or box.get("reset_done")):
                    # v0.181.348 (D61): the Studio account was reset for this sign-in, so it is
                    # not signed in until the owner signs in by Remote Desktop: their sign-in,
                    # never an error (without a reset a relay failure stays a host error)
                    box["signin"] = _signin_reason(fails, owner, win=True)
                    return
                # the host's own first line (a Linux slot's container, a Windows slot's
                # relay to the Studio account's client) failing is no sign-in matter
                if fails and not any(x.startswith(("container:", "relay:")) for x in fails):
                    if not SL.limited(slot) and any(
                            x.startswith("account: Studio is signed in as") for x in fails):
                        # another account: never left on the slot for the owner to see
                        box.pop("pw_confirmed", None)
                        if win and (box.get("router") is None or not box.get("signin_id")):
                            # no sign-in of the router's (a slot given by hand): nothing to
                            # store a new password with
                            box["error"] = ("the slot is signed in to another Roblox account: "
                                            "sign Studio out of Roblox on it by hand (Remote "
                                            "Desktop as its Studio account), then Check again")
                            return
                        if win:
                            # the same owner's sign-in again: the Studio account only (their
                            # lanes and game copies stay); a failure or a lost confirm is
                            # tried again by the next reseed (box["resignout"]); a reset done
                            # and confirmed counts whatever the exit (v0.181.354, fix354: a
                            # later step that failed still fails this reseed below)
                            rc2, out2 = _win_signout(slot, project, game, box, studio_only=True)
                            # v0.181.354 (fix354, R354-4): its reset's warnings reach the Lead
                            _setup_lines(box, out2, reset_only=True)
                            if box.get("signout_done"):
                                box["signed_out"] = True
                            else:
                                box["resignout"] = "studio"
                        else:
                            rc2, out2 = _foundry_slot(slot, ["reseed", "--slot", sid,
                                                             "--project", project, "--game",
                                                             game, "--signout"],
                                                      STEP_TIMEOUT_S["reseed"])
                        if win and box.get("signout_done") and rc2 != 0:
                            # v0.181.354 (fix354): reset (counted above), then a later step of
                            # that reseed failed: its error, and the next try a plain reseed
                            box["error"] = ("the slot's Studio account was reset (signed out of "
                                            "the other Roblox account), then its reseed failed: "
                                            + _host_error(rc2, out2, slot))
                            return
                        if rc2 != 0 or "signed out" not in out2 or \
                                (win and not box.get("signout_done")):
                            box["error"] = ("the slot is signed in to another Roblox account and "
                                            "could not be signed out: " + _host_error(rc2, out2, slot))
                            return
                        box["signed_out"] = True
                        fails = fails + ["signed out again"]
                    box["signin"] = _signin_reason(fails, owner, win=win)
                else:
                    box["error"] = "slot doctor: " + ("; ".join(fails) if fails
                                                      else _host_error(rc, out, slot))
                return
        # the host's lease while the rest runs: its image switch must not recreate the
        # container under the checkout or the doctor (the reseed itself refuses a live lease,
        # so it is written after it)
        box["lease"] = SK.lease(slot, True, f"{project} reseeds {sid}", SK.owner_id(project))
        box["step"] = "push"
        push = SK.keep_fresh(slot, workspace, branch, box.get("history_from") or 0)
        if not push.get("ok"):
            box["error"] = f"the push to the game mirror failed: {push.get('detail') or '?'}"
            return
        box["step"] = "checkout"
        push = box.get("sync") == "mcp_push"
        # v0.181.337 (D44): the slot refuses when it serves another project (an older
        # slot-checkout reads --expect-project in this place too)
        # v0.181.346 (D49 W3): a Windows slot's own slot-checkout (C:/Foundry/bin), whose first
        # checkout may take longer (its checkout_timeout_s)
        rc, out = SK._run(SL.exec_argv(slot, [SL.checkout_cmd(slot), "slot/_keep",
                                              "--expect-project",
                                              re.sub(r"[^A-Za-z0-9_.-]", "", project)[:64]]
                                       + (["--sync", "mcp_push"] if push else [])
                                       + (["--tool-sources", box["tool_sources"]]
                                          if box.get("tool_sources") else [])),
                          timeout=(max(STEP_TIMEOUT_S["checkout"],
                                       _num(slot.get("checkout_timeout_s")) + 300)
                                   if slot.get("os") == "windows" else STEP_TIMEOUT_S["checkout"]))
        if rc != 0 or "SLOT-CHECKOUT" not in out:
            box["error"] = "slot-checkout: " + (SL.tools_refusal(out) or _host_error(
                rc, out, slot, script=SL.checkout_cmd(slot)))
            return
        # an image older than v0.181.329 serves Rojo whatever it is asked: its doctor checks Rojo
        push = push and "(sync mcp_push)" in out
        box["step"] = "doctor"
        args = ["doctor", "--slot", sid, "--project", project]
        # v0.181.347 (D60): on a Windows slot the push runs the game copy's tools, so it is
        # checked by push-check as the lanes account, after the admin's doctor passed
        win_push = push and slot.get("os") == "windows"
        if push and not win_push:
            # v0.181.337 (gap audit): the real push, so the slot's Studio holds HEAD after a
            # reseed (the doctor's dry run alone left the saved place's scripts in it)
            args += ["--sync", "mcp_push", "--push"]
        place = str(slot.get("place_id") or "").strip()
        if place.isdigit() and place != "0":
            args += ["--place-id", place]
        if rid:
            args += ["--roblox-user", str(rid)]
        # v0.181.367: a real push is held to the project's LIVE ids like every gate
        if push and box.get("place_ids"):
            args += ["--place-ids", str(box["place_ids"])]
        # the push adds up to 600 s to the MCP check (up to 180 s); on a Windows slot (its own
        # push-check, below) each process check goes through PowerShell and the push's dry run
        # follows a failed one
        rc, out = _foundry_slot(slot, args, STEP_TIMEOUT_S["doctor"]
                                + (720 if push and not win_push else 0))
        if rc == 2 and "unknown option: --place-ids" in out:
            # scripts older than v0.181.367 cannot check them: nothing real is pushed (the
            # first gate pushes, with the ids)
            args = _without_ids(args)
            rc, out = _foundry_slot(slot, args, STEP_TIMEOUT_S["doctor"] + 360)
        if win_push and rc == 0:
            # the place and the owner as the doctor had them (the real push needs both checked)
            pargs = ["push-check", "--slot", sid] + (
                ["--push"] if "--place-ids" in args or not box.get("place_ids") else []) \
                + args[5:]
            prc, pout = _foundry_slot(slot, pargs, STEP_TIMEOUT_S["doctor"] + 720 + 300,
                                      lanes=True)
            out = out.rstrip("\n") + "\n" + (pout or "")
            rc = prc if prc != 0 else rc
            if prc == 2 and "unknown option: push-check" in (pout or ""):
                # a foundry-slot older than this release: the push is never checked as the admin
                rc, out = 1, out + "\nFAIL push: the slot's foundry-slot has no push-check " \
                    "(run install\\slot.ps1 -LanesUser <account> on it again)"
        if push and not win_push and rc == 2 and "unknown option: --push" in out:
            # a slot host older than v0.181.337: its dry-run push check (the gate pushes first)
            args = _without_ids(args)
            rc, out = _foundry_slot(slot, args, STEP_TIMEOUT_S["doctor"] + 360)
        if push and not win_push and rc == 2 and "unknown option" in out:
            # a slot host whose foundry-slot predates --sync: the doctor without the push check
            rc, out = _foundry_slot(slot, [x for x in _without_ids(args)
                                           if x not in ("--sync", "mcp_push")],
                                    STEP_TIMEOUT_S["doctor"])
        lines = _doctor_lines(out)
        box["doctor"] = lines[-12:]
        if rc != 0:
            fails = [x[5:] for x in lines if x.startswith("FAIL ")]
            if rid and fails and all(x.startswith("account:") for x in fails):
                box["signin"] = _signin_reason(fails, owner, win=win)
            else:
                box["error"] = "slot doctor: " + ("; ".join(fails) if fails
                                                  else _host_error(rc, out, slot))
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


def ask_host(slot: dict) -> dict:
    """v0.181.371 (D22): is this slot in use? The answer of its own host, read over ssh and with
    nothing changed there: its lock (.slot.lock), a live gate marker, a busy process. `slot`
    comes from the router ({id, host, container, os, foundry_host_dir}): the slot may belong to
    another project, whose coordinator is offline. {state: idle | busy | unknown, why}."""
    from . import slotkeep as SK
    s = {k: str(slot.get(k) or "").strip() for k in ("id", "host", "container", "os",
                                                     "foundry_host_dir")}
    if not s["host"]:
        return {"state": "unknown", "why": "the slot runs on its project's own workstation, "
                                           "which only that project's coordinator can ask"}
    if not re.fullmatch(r"[A-Za-z0-9_.][A-Za-z0-9_.-]*@[A-Za-z0-9_.:][A-Za-z0-9_.:-]*", s["host"]):
        return {"state": "unknown", "why": "the slot's address cannot be read"}
    if not SL.host_root(s):
        return {"state": "unknown", "why": "the slot's folder on its host is not in its settings"}
    if s["os"] != "windows" and not s["container"]:
        return {"state": "unknown", "why": "the slot's settings name no container, so its processes "
                                           "cannot be checked"}
    root = shlex.quote(SL.host_root(s))
    script = (f"[ -d {root} ] || {{ echo 'the slot folder is not there'; exit 3; }}; "
              + ("" if s["os"] == "windows" else
                 "command -v flock >/dev/null 2>&1 || { echo 'the host has no flock: its slot lock "
                 "cannot be read'; exit 3; }; ")
              + SL.host_lock(s, 1, f"echo 'BUSY: the slot lock is held (a gate, a switch or an "
                                 f"update)'; exit {SL.BUSY_RC}")
              + SL.busy_guard(s) + "echo SLOT-IDLE")
    rc, out = SK._run(SL.word_argv(s, "busy") if SL.limited(s) else SL.host_argv(s, ["sh", "-c", script]),
                      ASK_TIMEOUT_S)
    lines = [x.strip() for x in (out or "").splitlines() if x.strip()]
    if rc == SL.BUSY_RC:
        why = next((x[6:] for x in reversed(lines) if x.startswith("BUSY: ")), "in use")
        if why.startswith(("cannot check", "docker does not answer")):
            return {"state": "unknown", "why": f"the slot host answered: {why}"[:300]}
        return {"state": "busy", "why": why[:300]}
    if rc == 0 and "SLOT-IDLE" in lines:
        return {"state": "idle", "why": "no lock, no live gate marker, no gate process"}
    if rc == 255 and SL.key_refused(out):
        return {"state": "unknown", "refused": True, "why": "the slot's host does not let this PC in. It asks the router "
                "every 5 minutes whom it lets in: ask again then"}
    return {"state": "unknown", "why": ("the slot host could not be asked: "
                                        + (lines[-1] if lines else f"rc {rc}"))[:300]}


def _without_ids(args: list) -> list:
    """The doctor's arguments for a slot host whose scripts cannot check the place ids
    (v0.181.367): without them, and so without the real push."""
    if "--place-ids" in args:
        k = args.index("--place-ids")
        args = args[:k] + args[k + 2:]
    return [x for x in args if x != "--push"]


def setup_notice(c, P, sid: str, warnings: list, lead: str) -> dict:
    """v0.181.353 (D62): the operator notice for a new set of account-setup warnings (the
    caller sends it only when the set changed). v0.181.354: the reseed's setup and the
    upkeep's `foundry-slot lane-keys` (slotkeep) share it.
    v0.181.354 (fix354, R354-4): studio-reset's own warnings ("studio-reset: ...") too."""
    by_reset = any(str(w).startswith(RESET_WARNING_PREFIX) for w in warnings or [])
    d = {"kind": "slot_setup_warning", "alert_class": "watch", "slot": sid,
         "title": f"{P.id}: slot {sid} was set up again with warnings",
         "text": (f"{lead}: " + "; ".join(warnings)
                  + ". A missing model key for the lanes comes after Lanes: on: the upkeep then "
                  "sets the lane keys again by itself (foundry-slot lane-keys, at most once an "
                  "hour while the slot is idle)."
                  + (" A studio-reset warning names what the reset could not remove of the old "
                     "owner's accounts: remove it by hand on the slot as its administrator (the "
                     "next clean setup clears the warning)." if by_reset else "")
                  + " Anything else: run install\\slot.ps1 -Repair on the slot as its "
                  "administrator once it is fixed.")[:900]}
    c.store.event(P.id, "", "operator_notice", detail=d)
    return d


def place_notice(c, P, sid: str, warning: str) -> dict:
    """v0.181.354 (D62): the operator notice for a new place warning of account-setup
    -PlaceOnly (the caller sends it only when the text changed)."""
    d = {"kind": "slot_place_warning", "alert_class": "watch", "slot": sid,
         "title": f"{P.id}: slot {sid}'s Studio place could not be set",
         "text": (f"Slot {sid}: the Studio account's place could not be set from {P.id}'s "
                  f"settings ({warning}), so the Studio reopen will be refused. Fix: set the "
                  "slot's place in the project's Roblox settings, then reseed the slot (Check "
                  "again on Access → Machines).")[:900]}
    c.store.event(P.id, "", "operator_notice", detail=d)
    return d


def _key_retry(c, P, sid: str, st: dict, boxes: dict, start=None) -> list:
    """v0.181.354 (D62): a slot key confirm that was lost (the record's key_unconfirmed: its
    attempt id only) is sent again from each tick while it is set, not only by the next
    reseed: the router then drops its copy of the key. 409 stale and no_delivery count as
    done. Runs in a worker (`start`, as the reseeds); its answer is read the next tick (or at
    once when the worker already ended)."""
    out: list = []
    kprev = st.get("key_unconfirmed")
    kbox = boxes.get(sid)
    if kbox is not None:
        if "done" not in kbox:
            return out                                           # still sending
        boxes.pop(sid, None)
        return _key_retry_collect(c, P, sid, kbox)               # once per tick
    if not isinstance(kprev, dict) or not kprev.get("attempt"):
        return out
    client = getattr(c, "control_foundry", None) or getattr(P, "foundry", None)
    sign = str(st.get("signin_id") or "")
    if client is None or not sign:
        return out
    kbox = {"router": client, "signin_id": sign, "attempt": str(kprev["attempt"])[:40]}
    boxes[sid] = kbox
    args = ({"id": sid}, P.id, kbox)
    if start is not None:
        start(_key_retry_work, args)
    else:
        threading.Thread(target=_key_retry_work, args=args, daemon=True,
                         name=f"slotkey-{sid}").start()
    if "done" in kbox:
        boxes.pop(sid, None)
        out += _key_retry_collect(c, P, sid, kbox)
    return out


def _key_retry_work(slot: dict, project: str, kbox: dict) -> None:
    try:
        _key_confirm(slot, project, kbox, kbox["attempt"])
        kbox["ok"] = True
    except Exception as e:                                       # noqa: BLE001
        kbox["error"] = str(e)[:200]
    finally:
        kbox["done"] = time.time()


def _key_retry_collect(c, P, sid: str, kbox: dict) -> list:
    rec = reseeds(c.store, P.id).get(sid) or {}
    cur = rec.get("key_unconfirmed")
    if not kbox.get("ok") or not isinstance(cur, dict) or \
            str(cur.get("attempt") or "") != kbox.get("attempt"):
        return []                       # kept (tried again next tick), or replaced meanwhile
    set_reseed(c.store, P.id, sid, key_unconfirmed=None)
    return [c.store.event(P.id, "", "slot_key_confirmed", detail={"slot": sid})]


def tick(c, P, start=None) -> list:
    """Collect finished reseeds and start the due ones. Returns the events written. Never
    raises. `start(target, args)` runs a worker (tests pass their own)."""
    out: list = []
    try:
        tm = getattr(c, "tracks", None)
        if tm is not None and tm.is_track(P):
            return out
        _signins_from_settings(c, P)
        SL.bind_store(c.store)          # v0.181.351: the lanes checks kept in the store
        pending = reseeds(c.store, P.id)
        if not pending:
            return out
        boxes = c.__dict__.setdefault("_slotpool", {}).setdefault(P.id, {})
        kboxes = c.__dict__.setdefault("_slotkey", {}).setdefault(P.id, {})   # v0.181.354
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
            if st.get("key_unconfirmed") or sid in kboxes:
                # v0.181.354 (D62): a lost slot key confirm, sent again each tick while set
                # (never while a reseed of the slot runs: that one sends it first itself)
                try:
                    out += _key_retry(c, P, sid, st, kboxes, start)
                except Exception as e:                           # noqa: BLE001
                    log.warning("%s: slot %s: key confirm retry failed: %s", P.id, sid, e)
                st = reseeds(c.store, P.id).get(sid) or st
            state = st.get("state")
            if state == "ready":
                continue
            if state == "manual":
                # v0.181.347 (D60): a slot left manual for want of a lanes account is looked at
                # again once its settings name one; any other manual slot stays manual
                # v0.181.351: or for want of a standard check of that account
                s0 = configured.get(sid)
                why0 = str(st.get("detail") or "")
                if not (s0 and ("-LanesUser" in why0 or ": its lanes account " in why0)
                        and (not SL.lanes_refusal({**s0, "id": sid})
                             or s0.get("studio_gate") is True)):
                    continue
            if state == "busy" and now - float(st.get("ts") or 0) < RETRY_BUSY_S:
                continue
            if state == "error" and now - float(st.get("ts") or 0) < RETRY_ERROR_S:
                continue
            if state == "needs_signin" and now - float(st.get("ts") or 0) < RETRY_SIGNIN_S:
                continue
            slot = configured.get(sid)
            if not slot:
                if state != "waiting":
                    set_reseed(c.store, P.id, sid, state="waiting",
                               detail="waiting for the slot (enabled) in the project's settings")
                continue
            slot = {**slot, "id": sid}
            host = str(slot.get("host") or "").strip()
            win = slot.get("os") == "windows"
            # v0.181.346 (D49 W3): a remote Windows slot running Studio gates (studio_gate, its
            # installer ran with -StudioUser) is reseeded by its own foundry-slot
            # v0.181.347 (D60): and with its lanes account (the checkout runs as it)
            # v0.181.348 (D61): such a slot is signed out by Foundry too (its Studio account
            # reset, _win_signout)
            reseeds_it = bool(host) and (slot.get("studio_gate") is True
                                         and not SL.lanes_refusal(slot) if win
                                         else bool(slot.get("container")))
            if not reseeds_it and st.get("signin_id"):
                if state != "needs_signin":
                    set_reseed(c.store, P.id, sid, state="needs_signin", step="",
                               detail=("this Windows slot changed users and is not signed out "
                                       "by Foundry (it needs a host, Studio gates and a lanes "
                                       "account: install\\slot.ps1 -StudioUser and -LanesUser; "
                                       "else sign Studio out of Roblox on it by hand, then "
                                       "remove it and add it again for the new owner)"
                                       if win else
                                       "this slot changed users and is not signed out by Foundry "
                                       "(a container on this PC): sign Studio out of "
                                       "Roblox on it by hand, then remove it and add it again for "
                                       "the new owner"))
                continue
            lanes_why = SL.lanes_refusal(slot) if win and host else ""
            if lanes_why and slot.get("studio_gate") is True:
                # v0.181.347 (D60): waiting (not ready, tried again each tick) until the slot's
                # installer reports its lanes account; then it is reseeded as usual
                # v0.181.351: or until the upkeep reads a standard account (slotkeep reads a
                # waiting slot's status for it)
                detail = lanes_why + (": the reseed waits for a standard lanes account"
                                      if SL.lanes_host(slot) else
                                      ": waiting for its lanes account to reseed it")
                if state != "waiting" or st.get("detail") != detail:
                    set_reseed(c.store, P.id, sid, state="waiting", detail=detail)
                continue
            if reseeds_it and win:
                # v0.181.355 (slot upgrade): never while the slot's upgrade runs (its installer
                # holds the slot lock and restarts sshd); the record is left as it is and the
                # reseed starts at a tick after the upgrade ends (the upkeep reads its status)
                from . import slotkeep as SK
                if SK.upgrading(c, P, sid):
                    continue
            if not reseeds_it and state == "needs_signin" and st.get("account") and \
                    _rid(slot.get("roblox_user")):
                # v0.181.371: the last gate found another account, and only a gate can look again
                # here: after Check again, or once the record is removed
                continue
            if not reseeds_it:
                set_reseed(c.store, P.id, sid, state="manual",
                           detail=(lanes_why + ": nothing to reseed" if lanes_why else
                                   "this Windows slot runs no Studio gate (its installer ran "
                                   "without -StudioUser): nothing to reseed" if win and host else
                                   "this Windows slot names no host: it is not reseeded by "
                                   "Foundry" if win else
                                   "this slot is not reseeded by Foundry (Windows, or a container "
                                   "on this PC): open the game's TEST place in its Studio yourself"))
                out.append(c.store.event(P.id, "", "slot_reseeded", detail={
                    "slot": sid, "state": "manual"}))
                continue
            set_reseed(c.store, P.id, sid, state="reseeding", step="reseed",
                       tries=int(st.get("tries") or 0) + 1,
                       detail="reseeding: the game mirror, the container, the checkout, the doctor")
            boxes[sid] = box = {}
            acct = {k: st.get(k) for k in ("signout", "account", "roblox_user", "owner",
                                           "signout_mode") if st.get(k)}
            # v0.181.337 (gap audit): every reseed checks the account when the slot's settings
            # name its owner's Roblox user (written by the router when users are on; AU's
            # slots name none, so nothing changes there)
            cfg = slot_cfg(P, sid)
            if not st.get("signin_id"):
                # v0.181.371: no sign-in of a move: the settings alone say which account (a
                # corrected or removed record counts at once, never an old check's)
                acct = {k: v for k, v in acct.items() if k not in ("account", "roblox_user", "owner")}
                if _rid(cfg.get("roblox_user")):
                    acct.update(roblox_user=_rid(cfg.get("roblox_user")),
                                owner=str(cfg.get("signin_owner") or "")[:80])
                elif st.get("account"):
                    set_reseed(c.store, P.id, sid, account=None, roblox_user=None, owner=None)
            elif not acct.get("roblox_user") and _rid(cfg.get("roblox_user")):
                acct["roblox_user"] = _rid(cfg.get("roblox_user"))
                acct.setdefault("owner", str(cfg.get("signin_owner") or "")[:80])
            if acct:
                box["acct"] = acct
            if win and st.get("signin_id"):
                # v0.181.348 (D61): the router client the new Studio password is stored with
                # (the first reset, and a later one when another Roblox account signed in)
                # v0.181.354 (C-9): the router takes the stage and the confirms only from the
                # key this coordinator heart-beats with (or one naming the project): the control
                # channel's client when it runs, else the project's own
                box["router"] = getattr(c, "control_foundry", None) or getattr(P, "foundry", None)
                box["signin_id"] = str(st.get("signin_id") or "")
                # v0.181.354 (fix354): the slot's scripts as the upkeep last read them; a reset
                # is refused on scripts older than SIGNOUT_SCRIPTS or never read (_win_signout)
                box["scripts_release"] = scripts_read(c, P, sid)
            if win and st.get("signin_id") and st.get("signed_out") == st.get("signin_id") \
                    and st.get("signed_in") != st.get("signin_id"):
                # this sign-in's reset ran and the owner was not seen signed in since: the relay
                # not answering is their sign-in (once seen, it is a host error again)
                box["reset_done"] = True
            if win and isinstance(st.get("pw_unconfirmed"), dict):
                box["pw_unconfirmed"] = st["pw_unconfirmed"]
            if win and isinstance(st.get("key_unconfirmed"), dict):
                box["key_unconfirmed"] = st["key_unconfirmed"]     # v0.181.354 (D62)
            # v0.181.329 (plan 11 R1): the slot follows the project's studio_sync (mcp_push:
            # the checkout stops the slot's Rojo, the doctor checks a dry-run push)
            from foundry_automation.studio_sync import mode_of
            if mode_of(P.profile) == "mcp_push":
                box["sync"] = "mcp_push"
                from .studio_calls import slot_place_env
                box["place_ids"] = slot_place_env(P, slot).get("FOUNDRY_GATE_PLACE_IDS") or ""
            from .slotkeep import history_from
            box["history_from"] = history_from(c, P)         # its copy is empty: how far back it goes
            from .automation import get as _auto_get
            try:                                             # v0.181.388: the owner's allowed tool sources
                box["tool_sources"] = SL.tool_sources(_auto_get(P, "slot_tool_sources"))
            except Exception:                                # noqa: BLE001
                box["tool_sources"] = ""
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


def slot_cfg(P, sid: str) -> dict:
    """The slot's own table in the project's settings ({} when none)."""
    raw = (getattr(P.profile, "raw", None) or {}).get("slots") or {}
    cfg = raw.get(sid) if isinstance(raw, dict) else None
    return cfg if isinstance(cfg, dict) else {}


def account_failed(c, P, sid: str, fails: list, rid: int, owner: str) -> dict:
    """v0.181.337 (gap audit): the hourly or slot-start account check found no account or
    another one: the slot needs its owner's sign-in (gates wait), and the retry (a reseed
    every RETRY_SIGNIN_S) checks again and signs another account out."""
    why = _signin_reason(fails, owner, win=slot_cfg(P, sid).get("os") == "windows")
    rec = set_reseed(c.store, P.id, sid, state="needs_signin", step="account",
                     account=True, roblox_user=rid, owner=owner, detail=why)
    c.store.event(P.id, "", "slot_needs_signin", detail={"slot": sid, "why": why,
                                                          "found_by": "account check"})
    mkey = f"slot_account_alert:{P.id}:{sid}"
    if not rec.get("signin_id") and not c.store.meta(mkey):
        # v0.181.371: said once until the slot is ready again (the Inbox shows it all the time)
        c.store.set_meta(mkey, "1")
        c.store.event(P.id, "", "operator_notice", detail={
            "kind": "slot_wrong_account", "alert_class": "watch", "slot": sid,
            "title": f"{P.id}: slot {sid} is not signed in to its Roblox account",
            "text": (f"Slot {sid}: {why}. No gate runs there until the recorded account is signed "
                     "in: sign in to it on the slot's desktop, or correct the record (Access → "
                     "Machines), then Check again.")[:900]})
    return rec


def _signins_from_settings(c, P) -> None:
    """A sign-in the slot's settings name (v0.181.324) that this coordinator has not begun:
    a new record that signs the slot out first. The owner's Roblox user id follows the
    settings (Check again on the router writes the current one)."""
    raw = (getattr(P.profile, "raw", None) or {}).get("slots") or {}
    if not isinstance(raw, dict):
        return
    for sid, cfg in raw.items():
        if not isinstance(cfg, dict) or not str(cfg.get("signin_id") or ""):
            continue
        want = str(cfg["signin_id"])[:40]
        rec = reseeds(c.store, P.id).get(sid) or {}
        rid, owner = _rid(cfg.get("roblox_user")), str(cfg.get("signin_owner") or "")[:80]
        if rec.get("signin_id") != want and want not in (rec.get("seen") or []):
            # an order lost or never sent (the settings arrived first): begun from here
            _start_signin(c.store, P.id, sid, want, owner, rid, rec)
            c.store.event(P.id, "", "slot_signin_started", detail={"slot": sid, "owner": owner})
        elif rec.get("signin_id") == want and (rec.get("roblox_user") != rid
                                               or rec.get("owner") != owner) and rid:
            set_reseed(c.store, P.id, sid, roblox_user=rid, owner=owner)


def _collect(c, P, sid: str, box: dict) -> list:
    if isinstance(box.get("status_read"), dict):
        # v0.181.354 (fix354, C354-1): the slot's status the reset read itself: kept for the
        # upkeep's readers (scripts_read next time, the board), whatever became of the record
        keep_status(c, P, sid, box["status_read"])
    if (reseeds(c.store, P.id).get(sid) or {}).get("state") != "reseeding":
        return []                     # released or dropped meanwhile
    if "pw_unconfirmed" in box:
        # v0.181.348: a Windows reset's attempt id whose confirm was lost (never a password)
        set_reseed(c.store, P.id, sid, pw_unconfirmed=box["pw_unconfirmed"] or None)
    if "key_unconfirmed" in box:
        # v0.181.354 (D62): a slot key confirm that was lost (its attempt id, never the key)
        set_reseed(c.store, P.id, sid, key_unconfirmed=box["key_unconfirmed"] or None)
    if box.get("signed_out"):
        # the host removed the old sign-in: never again for this sign-in (the new owner may
        # have signed in by the next try); the router reads signed_out from the heartbeat
        rec = reseeds(c.store, P.id).get(sid) or {}
        set_reseed(c.store, P.id, sid, signout=False, signout_mode=None,
                   signed_out=str(rec.get("signin_id") or "") or None, signed_in=None)
    if box.get("setup_warnings"):
        # v0.181.353 (D62): what account-setup could not do: the reseed record, the heartbeat,
        # an event and a notice to the Lead (once per set of warnings)
        # v0.181.354 (fix354, R354-4): studio-reset's own warnings among them ("studio-reset: ")
        # v0.181.354 (fix354, C354-6): a lane-keys run started before this reseed is stale now
        # (lane_keys_req cleared: its answer only writes its event)
        old = (reseeds(c.store, P.id).get(sid) or {}).get("setup_warnings")
        set_reseed(c.store, P.id, sid, setup_warnings=list(box["setup_warnings"]),
                   lane_keys_req=None)
        c.store.event(P.id, "", "slot_setup_warning", detail={"slot": sid,
                                                              "warnings": box["setup_warnings"]})
        if old != box["setup_warnings"]:
            by_reset = any(str(w).startswith(RESET_WARNING_PREFIX)
                           for w in box["setup_warnings"])
            if box.get("setup_studio_only") is True:
                # fix354 F2: only a -StudioOnly reset warned (the same owner's sign-in again):
                # no account got a fresh profile
                lead = (f"Slot {sid}'s Studio account was reset again for {P.id} (same owner), "
                        "and the reset warned")
            else:
                lead = (f"Slot {sid}'s accounts got fresh profiles for {P.id}, and "
                        + ("the reset or setting them up again warned" if by_reset
                           else "setting them up again warned"))
            setup_notice(c, P, sid, box["setup_warnings"], lead)
    elif box.get("setup_clean"):
        set_reseed(c.store, P.id, sid, setup_warnings=None, lane_keys_req=None)
    if box.get("place_warning"):
        # v0.181.354 (D62): the Studio account's place could not be written: the reseed record
        # and the heartbeat; an event and a notice to the Lead only when the text changed
        oldp = (reseeds(c.store, P.id).get(sid) or {}).get("place_warning")
        newp = str(box["place_warning"])[:200]
        set_reseed(c.store, P.id, sid, place_warning=newp)
        if oldp != newp:
            c.store.event(P.id, "", "slot_place_warning", detail={"slot": sid, "warning": newp})
            place_notice(c, P, sid, newp)
    elif box.get("place_clean"):
        set_reseed(c.store, P.id, sid, place_warning=None)
    if box.get("profiles_reset"):
        # v0.181.353 (D62): when both accounts got fresh profiles (kept in the reseed record and
        # an event)
        set_reseed(c.store, P.id, sid, profiles_reset={**box["profiles_reset"],
                                                       "at": int(time.time())})
        c.store.event(P.id, "", "slot_profiles_reset", detail={"slot": sid,
                                                               **box["profiles_reset"]})
    if box.get("resignout"):
        # v0.181.348: a Windows slot's reset of the same sign-in again that failed or was not
        # confirmed: the next reseed resets the Studio account again (only it)
        set_reseed(c.store, P.id, sid, signout=True, signout_mode=str(box["resignout"]))
    if box.get("ok") and box.get("acct"):
        # the owner's account was seen signed in (v0.181.348: a Windows slot's relay failing
        # later is a host error again, not their sign-in)
        rec = reseeds(c.store, P.id).get(sid) or {}
        if rec.get("signin_id"):
            set_reseed(c.store, P.id, sid, signed_in=str(rec["signin_id"]))
    if box.get("signin"):
        set_reseed(c.store, P.id, sid, state="needs_signin", step=box.get("step") or "",
                   doctor=box.get("doctor") or [], detail=str(box["signin"])[:500])
        return [c.store.event(P.id, "", "slot_needs_signin", detail={
            "slot": sid, "why": str(box["signin"])[:500]})]
    if box.get("ok"):
        host_waits(c.store, P.id, sid, False)
        set_reseed(c.store, P.id, sid, state="ready", step="done", doctor=box.get("doctor") or [],
                   detail=f"ready for {P.id}: the slot doctor passed", tries=0)
        return [c.store.event(P.id, "", "slot_reseeded", detail={"slot": sid, "state": "ready"})]
    if box.get("busy"):
        set_reseed(c.store, P.id, sid, state="busy", detail=f"the slot is busy: {box['busy']}")
        return []
    why = str(box.get("error") or "the reseed ended without an answer")
    if host_waits(c.store, P.id, sid, bool(box.get("refused"))):
        # no failed try: the order of a move comes before the host's next look at the router
        set_reseed(c.store, P.id, sid, state="busy", tries=max(0, int(
            (reseeds(c.store, P.id).get(sid) or {}).get("tries") or 0) - 1),
            detail="waiting for its host, which lets this PC in within 5 minutes")
        return []
    rec = set_reseed(c.store, P.id, sid, state="error", step=box.get("step") or "",
                     doctor=box.get("doctor") or [], detail=why[:500])
    out = [c.store.event(P.id, "", "slot_reseed_failed", detail={
        "slot": sid, "step": box.get("step"), "why": why[:500]})]
    tries = int((rec or {}).get("tries") or 0)
    mkey = f"slot_reseed_alert:{P.id}:{sid}"
    if tries >= RESEED_ALERT_TRIES and not c.store.meta(mkey):
        # v0.181.336 (gap audit): a reseed that keeps failing was retried every half hour
        # with nothing raised; one watch alert per run of failures (a ready slot clears it)
        c.store.set_meta(mkey, "1")
        out.append(c.store.event(P.id, "", "operator_notice", detail={
            "kind": "slot_reseed_failing", "alert_class": "watch", "slot": sid,
            "title": f"{P.id}: slot {sid} failed its reseed {tries} times",
            "text": (f"Slot {sid} has failed its reseed for {P.id} {tries} times in a row "
                     f"(last at {box.get('step') or 'an unknown step'}: {why[:400]}). It is "
                     f"tried again every {int(RETRY_ERROR_S // 60)} min; sprints that need it "
                     "wait. Check the slot on Access → Machines.")[:900]}))
    return out
