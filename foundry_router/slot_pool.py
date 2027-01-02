"""The router's slot pool (Roblox game factory plan 8.2, phase 2.1): Access → Machines → Slots →
**Assign to** moves a Studio slot from one project to another.

A slot belongs to exactly one project at a time. A move from project A to project B:

1. The router queues `slot_release {slot, to}` for A's coordinator (control_center.slot_action).
2. A's coordinator refuses while a sprint holds the slot, a gate runs on it, it is A's
   main_slot, or a bound track has unfinished work; else it unbinds idle tracks and applies.
3. On `applied` (a control-center report hook) the router moves `slots.<id>` from A's settings to
   B's in one audited step (two revisions), rewrites the game's own fields for B (repo path,
   push URL, TEST place and universe, never-publish ids), points the machine row at B, narrows
   the slot's keys (its secrets key and its lane keys) to B, and queues `slot_assigned` for B.
4. The move shows `moved`. Reseeding the slot for B's game (its mirror, checkout, Rojo seed and
   TEST place) and the slot doctor follow (`foundry-slot.sh reseed`, run by B's coordinator).

A refusal leaves the slot where it was, with A's reason on the move. A slot that A's settings do
not hold (never configured, or already removed) moves at once.

**Force (D22).** With A's coordinator offline, an admin may move the slot without A's release
after typing the confirm text `<slot> <A> <B>`. A's coordinator learns of it at its next config
pull; a sprint that still thinks it holds the slot fails as tooling, never as a pass.

**Another user's project (v0.181.324, plan 8.2, D23).** The router keeps, on the slot's machine
row, whose Roblox account the slot is signed in to (`roblox_owner`; every admin counts as one
account), the sign-in it still needs (`signin_id`) and the last one an admin's coordinator
confirmed (`signin_ok`). A move to a project of another user (for a row from before this
release: not its own owner or its project's owner), or any move while a sign-in is still
pending, makes a new sign-in: the row names the new owner, the slot_assigned order carries it
(the coordinator blocks the slot at once, whatever its settings say yet) and so do the slot's
settings in the new project (signin_id, signin_owner, roblox_user: a lost order is started from
them). The slot's key then belongs to the new owner, so it never reads the shared secret group.
Only Assign to moves a slot to another user: an owner change on Access → Users → Owners, a
user's role change, or adding the slot again for another project is refused instead.
Such a move needs users on, an admin's coordinator of the new project online with every fresh
one declaring `slot_signin`, a Linux
container slot (Windows and local slots are signed out by hand: remove and add them again) and
no lanes on the slot (its lanes folder holds every project's lane store). Only admins'
coordinators confirm a sign-in or show its desktop; the Inbox shows the owner each slot whose
sign-in is pending, with the desktop once the sign-out is confirmed, and Check again. Use
anyway is refused while a sign-in is pending. A move inside one user, with no sign-in pending,
is as before.

**A Windows slot changes users (v0.181.348, plan D61).** A remote Windows slot that runs Studio
gates (studio_gate) with a lanes account (lanes_user) and no lanes may move to another user
too, when every fresh coordinator of the new project also declares `studio_reset`. Its
coordinator makes a fresh random password for the slot's Studio account, stages it here (POST
/v1/foundry/control/studio-password, the key of a coordinator of that project online; never a
user's key), runs the elevated `foundry-slot reseed --signout` (the Studio account disabled,
logged off, its password set, Roblox's sign-in and AutoSave files removed, the old owner's game
copies and mirrors removed, the lane store and the game copies' folder locked against it,
enabled again) and confirms the password once the slot set it. The secret store keeps it
encrypted where no pull reaches it (no client key's pull serves it, the slot key's included, so
nothing the lanes account reads holds it); Access → Machines (admins) and My account (the
slot's new owner, for this sign-in) show it, each showing audited without the value; it is
never logged or put in an Inbox item. A slot with lanes is refused as a Linux slot is (its
lanes account runs the new owner's gates).

**Fresh profiles and a new slot key (v0.181.353-354, plan D62).** The reset gives both of the
slot's accounts fresh profiles (studio-reset.ps1, account-setup.ps1), so `WINDOWS_USER_MOVES` is
on since v0.181.354. A Windows slot's move to another user also needs (the move gate, C-11):
every fresh coordinator of the new project declaring `profile_reset` too, the secret store
unlocked, a project whose studio_sync is not manual, and a fresh heartbeat of an admin's
coordinator of the slot's current project showing the slot's scripts at v0.181.354 or newer,
not behind and its status read lately. At the move the slot key gets a new value (only its hash
on the key: the old value stops at once, whoever held it), kept encrypted in the secret store
as a delivery bound to (machine, sign-in) and never served by a pull; the slot's lanes key is
turned off and its value retired. The coordinator's stage of that sign-in's Studio password is
answered with it (`slot_key`), the reset writes it as the admin, and the coordinator's
`slot_key_confirm` drops it. Only the key of a coordinator of that project (the one it
heart-beats with, or a key limited to that project) stages or confirms, and a stage only while
the slot's sign-in is pending or its coordinator reports it not ready (C-9). Windows is
decided from the machine row (C-12).
"""
from __future__ import annotations

import json
import logging
import threading
import time
from typing import Optional

from . import proxy_trust

log = logging.getLogger(__name__)
STUDIO_RESET_FEATURE = "studio_reset"   # v0.181.348 (D61): resets a Windows slot's Studio account
# v0.181.348 (Victor, 2026-12-17: "A"): a Windows slot's move to another user stayed refused
# until D62 was built (a fresh profile for each owner). v0.181.354 (D62 part 2): v0.181.353
# gives both accounts fresh profiles, and this release the new slot key, the move gate and the
# rest of the audit's D62 items, so it is on (a code constant, not a setting; off refuses every
# Windows move to another user again)
WINDOWS_USER_MOVES = True
# v0.181.354 (D62, C-11): coordinators that give a Windows slot's accounts fresh profiles, and
# the slot's scripts release that does it (from its coordinator's heartbeat)
PROFILE_RESET_FEATURE = "profile_reset"
PROFILE_RESET_SCRIPTS = "0.181.354"

SCHEMA = """
CREATE TABLE IF NOT EXISTS slot_moves (
    id INTEGER PRIMARY KEY AUTOINCREMENT, machine TEXT NOT NULL, slot TEXT NOT NULL,
    from_project TEXT NOT NULL DEFAULT '', to_project TEXT NOT NULL,
    state TEXT NOT NULL, action_id TEXT NOT NULL DEFAULT '', actor TEXT NOT NULL DEFAULT '',
    force INTEGER NOT NULL DEFAULT 0, detail TEXT NOT NULL DEFAULT '',
    created_ts REAL NOT NULL, updated_ts REAL NOT NULL)
"""
# v0.181.325: a user's own move (My account): the user it is for; it lands only in their project
FOR_USER_COL = "ALTER TABLE slot_moves ADD COLUMN for_user TEXT NOT NULL DEFAULT ''"
# what the slot had before the move wrote anything (JSON: settings, sign-in): a move the router
# stopped in the middle of is put back from it (_put_back)
WAS_COL = "ALTER TABLE slot_moves ADD COLUMN was TEXT NOT NULL DEFAULT ''"
# v0.181.354 (D62, fix): a Windows move whose new slot key the slot can never get (the secret
# store could not keep it, or the key was turned off instead): kept here (beside the machine
# row, not in the secret store that failed), bound to the move's sign-in and the key's hash
# then, so the coordinator's stage is told and the reset never starts; a later new code or
# rotation (another hash) clears it
KEY_MISSING_SCHEMA = """
CREATE TABLE IF NOT EXISTS slot_key_missing (
    machine TEXT PRIMARY KEY, signin_id TEXT NOT NULL, key_hash TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL, at REAL NOT NULL)
"""
# v0.181.354 (D62, fix): the move gate takes a scripts reading at most this old (a slot busy
# longer is not read again until it is idle)
SCRIPTS_STATUS_MAX_AGE_S = 3 * 3600
# v0.181.371 (D22): the last question to a slot's host before a forced move, and its answer
ASK_SCHEMA = """
CREATE TABLE IF NOT EXISTS slot_asks (
    machine TEXT PRIMARY KEY, from_project TEXT NOT NULL, asked TEXT NOT NULL DEFAULT '',
    action_id TEXT NOT NULL DEFAULT '', why TEXT NOT NULL DEFAULT '', ts REAL NOT NULL)
"""
ASK_FRESH_S = 300.0          # an answer counts this long
ASK_WAIT_S = 90.0            # no answer after this: not checked
NOT_CHECKED = "NOT CHECKED"  # what the confirm text ends with when the host gave no answer
# v0.181.355 (fix, security F3): a slot whose self-upgrade is in these states holds a move to
# another user (the installer replaces its scripts and restarts its clients and sshd). A run that
# stopped part way reads as failed in the slot's own status (slot-upgrade.ps1), so it does not hold
UPGRADE_RUNNING = ("started", "running")
OPEN = ("releasing",)
STATES = ("releasing", "moved", "refused", "failed", "cancelled")
# the game's own fields in a slot's settings: dropped on a move and derived again for the new
# project (machines.derived_slot and the new project's [roblox] ids)
GAME_FIELDS = ("repo", "au_push_url", "game_push_url", "place_id", "universe_id",
               "rojo_never_place_ids", "secrets",
               # v0.181.324: the slot's sign-in, written again for the new project when needed
               "signin_id", "signin_owner", "roblox_user")
SIGNIN_FEATURE = "slot_signin"    # coordinators that sign a slot out from its settings


class SlotPoolError(Exception):
    def __init__(self, message: str, code: str = "invalid", status: int = 400):
        super().__init__(message)
        self.code = code
        self.status = status


def ensure(db) -> None:
    db.execute(SCHEMA)
    if not getattr(db, "_slot_moves_for_user", False):
        cols = {r["name"] for r in db.query("PRAGMA table_info(slot_moves)")}
        if "for_user" not in cols:
            db.execute(FOR_USER_COL)
        if "was" not in cols:
            db.execute(WAS_COL)
        db._slot_moves_for_user = True
    if not getattr(db, "_slot_key_missing", False):
        db.execute(KEY_MISSING_SCHEMA)
        db._slot_key_missing = True
    if not getattr(db, "_slot_asks", False):
        db.execute(ASK_SCHEMA)
        db._slot_asks = True


def _now() -> float:
    return time.time()


def moves(db, machine: str = "", limit: int = 20) -> list[dict]:
    ensure(db)
    if machine:
        rows = db.query("SELECT * FROM slot_moves WHERE machine=? ORDER BY id DESC LIMIT ?",
                        (machine, max(1, min(int(limit), 200))))
    else:
        rows = db.query("SELECT * FROM slot_moves ORDER BY id DESC LIMIT ?",
                        (max(1, min(int(limit), 200)),))
    return [{k: v for k, v in r.items() if k != "was"} for r in rows]


def open_move(db, machine: str) -> Optional[dict]:
    ensure(db)
    return db.query_one("SELECT * FROM slot_moves WHERE machine=? AND state IN (%s) ORDER BY id "
                        "DESC LIMIT 1" % ",".join("?" * len(OPEN)), (machine, *OPEN))


def _set(db, mid: int, state: str, detail: str = "", action_id: Optional[str] = None) -> None:
    if action_id is None:
        db.execute("UPDATE slot_moves SET state=?, detail=?, updated_ts=? WHERE id=?",
                   (state, detail[:500], _now(), mid))
    else:
        db.execute("UPDATE slot_moves SET state=?, detail=?, action_id=?, updated_ts=? WHERE id=?",
                   (state, detail[:500], action_id, _now(), mid))


def confirm_text(slot: str, from_project: str, to_project: str) -> str:
    return f"{slot} {from_project} {to_project}"


def _projects(svc) -> list:
    from .machines import _project_ids
    return _project_ids(svc)


def _roblox(svc, project: str) -> dict:
    try:
        dep = svc.automation.deployed(project)
    except Exception:                                            # noqa: BLE001
        return {}
    s = (((dep or {}).get("doc") or {}).get("settings") or {})
    # v0.181.335: the same merge every reader uses ([animaluprising] overlaid by [roblox]);
    # a [roblox] table holding one key hid AU's old table's test ids
    from foundry_automation import roblox_settings
    return roblox_settings.table(s)


def settings_for(svc, m: dict, settings: dict, to_project: str) -> dict:
    """The slot's settings as the new project gets them: the game's own fields dropped, the
    host-derived ones (machines.derived_slot) and the new game's TEST ids set again."""
    from .machines import derived_slot
    base = {k: v for k, v in (settings or {}).items() if k not in GAME_FIELDS}
    if not settings:
        # the old project had no settings for it: it arrives switched off, with the slot
        # image's container, until the slot reports ready (/v1/foundry/secrets/ready)
        base = {"enabled": False}
        if str(m.get("os") or "linux") != "windows":
            base["container"] = "studio-slot"
    host = str(m.get("host") or base.get("host") or "")
    os_name = str(m.get("os") or base.get("os") or "linux")
    out = derived_slot(host, base, to_project, os_name)
    # a second slot on one host has its own folder (/srv/studio-slot/<slot>/foundry): the game's
    # mirror is there too (setup-host.sh $ROOT), not in /srv/studio-slot
    fdir = str(base.get("foundry_host_dir") or "").rstrip("/")
    if host and os_name != "windows" and fdir.endswith("/foundry") \
            and fdir != "/srv/studio-slot/foundry":
            from .machines import game_repo_name
            out["au_push_url"] = f"ssh://{host}{fdir[:-len('/foundry')]}/{game_repo_name(to_project)}.git"
    rb = _roblox(svc, to_project)
    for src, dst in (("test_place_id", "place_id"), ("test_universe_id", "universe_id")):
        try:
            v = int(rb.get(src) or 0)
        except (TypeError, ValueError):
            v = 0
        if v > 0:
            out[dst] = v
    ids = []
    for x in list(rb.get("never_publish_place_ids") or []):
        try:
            if int(x) > 0:
                ids.append(int(x))
        except (TypeError, ValueError):
            pass
    if ids:
        out["rojo_never_place_ids"] = sorted(set(ids))
    # v0.181.347 (D60): a coordinator older than this release refuses a slot with lanes_user (a
    # key it does not know): the new project keeps it only when its coordinators know it
    if out.get("lanes_user"):
        from .machines import LANES_USER_SINCE, _old_for_vnc
        try:
            if _old_for_vnc(svc, to_project, LANES_USER_SINCE):
                out.pop("lanes_user", None)
        except Exception:                                        # noqa: BLE001
            pass
    return out


def narrow_keys(svc, m: dict, to_project: str, actor: str, close_old: bool = False) -> list[str]:
    """Point the slot's own keys (its secrets key and its lane keys) at the new project only:
    the slot can no longer read the old project's secrets. Returns the key names changed.
    v0.181.354 (fix R354-1): `close_old` (a Windows slot changing users): in the same save, its
    lanes key is turned off with its value retired, and its slot key's value is retired (the
    move gives it a new one next, _new_slot_key), so no value the old project's code holds
    reads the new project's secrets, not even between two saves."""
    from . import lane_keys
    slot = str(m["slot"])
    try:
        lanes = set(lane_keys.key_names(slot))
    except Exception:                                            # noqa: BLE001
        lanes = set()
    changed: list[str] = []
    from .machines import is_lanes_key, lanes_key_name
    from .owners import retire_key_value
    lanes_key = lanes_key_name(m["name"])      # v0.181.351: a Windows slot's lanes key follows

    def mutate(raw):
        for c in raw.get("clients") or []:
            n = c.get("name")
            is_lk = n == lanes_key and is_lanes_key(c)
            mine = n == m["name"] or (n in lanes and list(c.get("slots") or []) == [slot]) \
                or is_lk
            if mine and close_old and (is_lk or n == m["name"]):
                retire_key_value(c)
                if is_lk:
                    c["enabled"] = False
            if mine and list(c.get("projects") or []) != [to_project]:
                c["projects"] = [to_project]
                changed.append(str(n))
    svc.config_store.save(mutate)
    return changed


def _give_back(svc, a: str, slot: str, to_project: str, actor: str) -> None:
    """A released the slot but the move did not finish: tell A the slot is its own again, so
    its release record no longer keeps tracks off it."""
    if not a:
        return
    try:
        svc.control.slot_action(actor, "slot_assigned", a, {"slot": slot, "from": to_project},
                                f"slot {slot} stays {a}'s (the move to {to_project} did not "
                                f"finish)")
    except Exception:                                            # noqa: BLE001
        log.exception("slot %s: slot_assigned back to %s not queued", slot, a)


def _move_now(svc, m: dict, to_project: str, actor: str, mid: int, force: bool,
              released: bool = False) -> dict:
    """Step 3: the settings, the machine row, the keys, and B's slot_assigned. `released`: A's
    coordinator applied slot_release (a failure gives the slot back to it)."""
    from .secrets_api import slot_settings
    a, slot = str(m.get("project") or ""), str(m["slot"])
    try:
        from . import owners as O
        m = sync(svc, m)
        to_owner = O.project_owner(svc, to_project)
        row = svc.machines.db.query_one("SELECT for_user FROM slot_moves WHERE id=?", (mid,))
        for_user = str(row["for_user"] or "") if row else ""
        gone = bool(for_user) and (to_owner != for_user or O.project_owner(svc, a) != for_user)
        need = needs_signin(svc, m, to_owner)
        why = signin_refusal(svc, m, to_project, to_owner) if need else ""
        from . import slot_access as SA
        own = SA.own_user(svc, m["name"])
        if own and own != to_owner:
            why = f"{slot} runs on {own}'s own machine: it serves {own}'s projects only"
        sync_why = sync_refusal(svc, m, to_project)       # v0.181.354: checked again here
    except Exception as e:                                       # noqa: BLE001
        # the owners could not be read: never move a slot that might keep another user's
        # Roblox sign-in
        _set(svc.machines.db, mid, "failed", f"the owners could not be read: {e}")
        if released:
            _give_back(svc, a, slot, to_project, actor)
        raise SlotPoolError(f"the owners could not be read ({e}): try again in a moment",
                            "unavailable", 503)
    if gone:
        # a user's own move: a project changed hands meanwhile, so it never lands in (or takes
        # a slot from) someone else's project
        _set(svc.machines.db, mid, "failed", f"{to_project} or {a} is no longer {for_user}'s: "
             "the slot stays")
        if released:
            _give_back(svc, a, slot, to_project, actor)
        raise SlotPoolError(f"{to_project} or {a} is no longer {for_user}'s", "not_yours", 409)
    if sync_why:
        _set(svc.machines.db, mid, "failed", sync_why)
        if released:
            _give_back(svc, a, slot, to_project, actor)
        raise SlotPoolError(sync_why, "studio_sync", 409)
    if why:
        _set(svc.machines.db, mid, "failed", why)
        if released:
            _give_back(svc, a, slot, to_project, actor)
        raise SlotPoolError(why, "signin", 409)
    old = slot_settings(svc, a, slot) if a else {}
    new = settings_for(svc, m, old, to_project)
    acct: dict = {}
    prev = (str(m.get("roblox_owner") or ""), str(m.get("signin_id") or ""),
            str(m.get("signin_ok") or ""))
    # kept before the first write (a failure here stops the move with nothing changed)
    svc.machines.db.execute("UPDATE slot_moves SET was=? WHERE id=?",
                            (json.dumps({"settings": old, "signin": prev}), mid))

    def undo_signin():
        # the move failed: the row says again whose session the slot holds (v0.181.324)
        if need:
            try:
                svc.machines.db.execute("UPDATE machines SET roblox_owner=?, signin_id=?, "
                                        "signin_ok=? WHERE name=?", (*prev, m["name"]))
            except Exception:                                    # noqa: BLE001
                log.exception("slot %s: sign-in not put back", slot)
    if need:
        # the row first: a later failure leaves the sign-in pending, never skipped
        try:
            acct = _new_signin(svc, m, to_owner)
        except Exception as e:                                   # noqa: BLE001
            _set(svc.machines.db, mid, "failed", f"the sign-in could not be recorded: {e}")
            if released:
                _give_back(svc, a, slot, to_project, actor)
            raise SlotPoolError(f"the sign-in could not be recorded ({e}): try again in a "
                                "moment", "unavailable", 503)
        new.update(acct)
    else:
        # v0.181.371: the same user's slot in another project of theirs: the recorded Roblox
        # account goes with it, so it stays checked there
        new.update({k: old[k] for k in ("roblox_user", "signin_owner") if old.get(k)})
    how = "forced" if force else "released"
    note = f"Access → Machines: slot {slot} moved {a or '(none)'} → {to_project} ({how})"
    try:
        if a and old:
            svc.automation.put_slot(a, slot, None, actor, note=note)
        if slot_settings(svc, to_project, slot):   # a stale copy: replaced, never merged into
            svc.automation.put_slot(to_project, slot, None, actor, note=note + ": stale copy")
        svc.automation.put_slot(to_project, slot, new, actor, note=note)
    except Exception as e:                                       # noqa: BLE001
        if a and old and not slot_settings(svc, a, slot):   # the slot never stays nowhere
            try:
                svc.automation.put_slot(a, slot, old, actor, note=note + ": undone",
                                        undo=True)
            except Exception:                                    # noqa: BLE001
                log.exception("slot %s: could not put the settings back on %s", slot, a)
        _set(svc.machines.db, mid, "failed", f"{to_project}'s settings refused the slot: {e}")
        undo_signin()
        if released:
            _give_back(svc, a, slot, to_project, actor)
        raise SlotPoolError(f"{to_project}'s settings refused the slot: {e}", "invalid", 422)
    notes = []
    if force:                                    # v0.181.371: what the host had said, on record
        h = host_state(svc, m["name"])
        notes.append("its host said: idle" if h["state"] == "idle" else
                     f"NOT CHECKED whether it was idle: {h['why']}")
    try:
        svc.machines.db.execute("UPDATE machines SET project=? WHERE name=?",
                                (to_project, m["name"]))
        svc.machines.set_meta(m["name"], projects=[to_project])
        # v0.181.351 (code review): who switched it off in the old project does not follow it
        svc.machines.clear_switched_off(m["name"])
    except Exception as e:                                       # noqa: BLE001
        notes.append(f"the machine row still names {a}: {e}")
    try:
        # v0.181.354 (D62): a slot key held for an earlier move never reaches the slot now
        if svc.secret_store.drop_slot_key(m["name"]):
            svc.machines.event(m["name"], "slot_key_dropped", "", "the slot moved again")
    except Exception:                                            # noqa: BLE001
        log.exception("slot %s: held slot key not dropped", slot)
    if need:
        _clear_key_missing(svc, m["name"])            # v0.181.354 (fix): bound to that sign-in
    keys: list[str] = []
    try:
        # v0.181.354 (fix R354-1): a Windows slot changing users loses its lanes key and its
        # old key value in the save that narrows them (never the new project with an old value)
        keys = narrow_keys(svc, m, to_project, actor,
                           close_old=need and str(m.get("os") or "") == "windows")
    except Exception as e:                                       # noqa: BLE001
        log.exception("slot %s: keys not narrowed", slot)
        notes.append(f"its keys were NOT narrowed to {to_project} (Access → Clients & Keys): {e}")
        if need:                      # another user's slot never keeps the old project's key
            try:
                _close_keys(svc, m)
                notes.append("its key was turned off instead (rotate it on Clients & Keys)")
            except Exception:                                    # noqa: BLE001
                log.exception("slot %s: key not turned off", slot)
    if need:
        notes += _give_to_owner(svc, m, to_owner, actor,
                                signin_id=str(acct.get("signin_id") or ""))
    try:
        svc.machines.event(m["name"], "slot_moved", "", f"{a or '-'} -> {to_project} ({how})"
                           + (f"; signs in again for {to_owner}" if need else ""))
    except Exception:                                            # noqa: BLE001
        log.exception("slot %s: move event not written", slot)
    try:
        # reseed: B's coordinator gets the slot ready for its game (v0.181.308); a move to
        # another user's project signs the slot out first (v0.181.324)
        svc.control.slot_action(actor, "slot_assigned", to_project,
                                {"slot": slot, "from": a, "reseed": True,
                                 **(_order_fields(acct) if need else {})},
                                f"slot {slot} is now {to_project}'s (from {a or 'no project'})"
                                + ("; sign-out and Roblox sign-in" if need else ""))
    except Exception:                                            # noqa: BLE001
        log.exception("slot %s: slot_assigned for %s not queued", slot, to_project)
        notes.append(f"{to_project}'s coordinator was NOT told to make the slot ready: press "
                     "Check again on the slot")
    detail = "; ".join([f"moved to {to_project}"]
                       + ([f"signs out, then {to_owner} signs in to Roblox on the slot "
                           f"desktop"] if need else [])
                       + ([f"keys narrowed: {', '.join(keys)}"] if keys else [])
                       + (["forced (the old coordinator was offline)"] if force else [])
                       + notes)
    _set(svc.machines.db, mid, "moved", detail)
    return {"state": "moved", "detail": detail, "settings": new, "keys": keys}


def _owner_rid(svc, owner: str) -> int:
    """The Roblox user id of a user (0: none, or no such enabled user). A failed read raises."""
    if not owner:
        return 0
    from . import users as U
    U.store_svc(svc)
    r = svc.db.query_one("SELECT roblox_user_id, enabled FROM users WHERE name=?", (owner,))
    try:
        return int(r["roblox_user_id"] or 0) if r and r["enabled"] else 0
    except (TypeError, ValueError):
        return 0


def pending(m: dict) -> bool:
    """A sign-in the slot still needs (not confirmed by an admin's coordinator yet)."""
    return bool(m.get("signin_id")) and str(m.get("signin_ok") or "") != str(m["signin_id"])


ADMINS = "@admins"                # every admin's Roblox account counts as one (admins are trusted)
GONE = "(gone)"                   # a recorded Roblox owner whose user was made again: no one


def account(svc, name: str) -> str:
    """Whose Roblox account a user name stands for: ADMINS for an enabled admin (and for "",
    the first admin while there are no users), else the name itself."""
    from . import owners as O
    if not name:
        return ADMINS
    row = O._user_row(svc, name)
    return ADMINS if row and row["role"] == "admin" and row["enabled"] else name


def holders(svc, m: dict) -> set:
    """Whose Roblox account may be signed in on the slot now (as account() names them): its
    recorded Roblox owner, else (a row from before v0.181.324) its own owner and its
    project's owner."""
    from . import owners as O
    if m.get("roblox_owner"):
        return {account(svc, str(m["roblox_owner"]))}
    out = {account(svc, O.machine_owner(svc, m))}
    if m.get("project"):
        out.add(account(svc, O.project_owner(svc, str(m["project"]))))
    return out


def sync(svc, m: dict) -> dict:
    """A pending sign-in that an admin's coordinator reports done (the slot signed out and the
    doctor passed with the account) is confirmed on the row; a confirmed one that coordinator
    reports not done any more (its record was lost: it signs the slot out again) is pending
    again (a reseed that keeps the sign-in does not). Returns the row as it is now."""
    sid = str(m.get("signin_id") or "")
    if not sid or not m.get("project"):
        return m
    r = readiness(svc, str(m["project"]), str(m.get("slot") or ""), admin_only=True)
    if not r or r.get("signin_id") != sid:
        return m
    done = r.get("state") == "ready" and r.get("signed_out") == sid
    if pending(m) and done:
        svc.machines.db.execute("UPDATE machines SET signin_ok=? WHERE name=? AND signin_id=?",
                                (sid, m["name"], sid))
        try:
            svc.machines.event(m["name"], "slot_signed_in", "",
                               f"{m.get('roblox_owner') or '?'} on {m['project']}")
        except Exception:                                        # noqa: BLE001
            pass
        # v0.181.354 (D62, fix): its reset and settings pull passed with the new slot key, so
        # a held copy whose confirm was lost is not kept for ever
        _drop_held_key(svc, m["name"], sid, "the slot's sign-in was confirmed (its reset and "
                                            "settings pull passed)")
    elif not pending(m) and r.get("signed_out") != sid:
        # the coordinator lost its record (a fresh store, a slot given back): it signs the
        # slot out again, so the owner signs in again
        svc.machines.db.execute("UPDATE machines SET signin_ok='' WHERE name=? AND signin_id=?",
                                (m["name"], sid))
    else:
        return m
    return svc.machines.get(m["name"]) or m


def needs_signin(svc, m: dict, owner: str) -> bool:
    return pending(m) or holders(svc, m) != {account(svc, owner)}


def _signin_coordinators(svc, project: str, windows: bool = False) -> str:
    """Why `project`'s coordinators cannot sign a slot out ("" = they can): an admin's
    coordinator must be online and every fresh one must declare slot_signin (a Windows slot:
    studio_reset too, v0.181.348)."""
    fresh = [x for x in svc.control.sources([project])
             if x.get("kind") == "coordinator" and x.get("fresh")
             and not (x.get("detail") or {}).get("user_key")]
    if not fresh:
        return (f"{project}'s coordinator must be online to sign the slot out (start it, then "
                "Assign to again)")
    old = [str(x.get("source_id") or "?") for x in fresh
           if SIGNIN_FEATURE not in ((x.get("detail") or {}).get("features") or [])]
    if old:
        return (f"{project}'s coordinator ({', '.join(old)}) is older than v0.181.324 and "
                "cannot sign a slot out: upgrade it first")
    if windows:
        old = [str(x.get("source_id") or "?") for x in fresh
               if STUDIO_RESET_FEATURE not in ((x.get("detail") or {}).get("features") or [])]
        if old:
            return (f"{project}'s coordinator ({', '.join(old)}) is older than v0.181.348 and "
                    "cannot reset a Windows slot's Studio account: upgrade it first")
        # v0.181.354 (D62, C-11): and gives both of its accounts fresh profiles (it reads the
        # reset's lines, writes the new slot key and confirms it)
        old = [str(x.get("source_id") or "?") for x in fresh
               if PROFILE_RESET_FEATURE not in ((x.get("detail") or {}).get("features") or [])]
        if old:
            return (f"{project}'s coordinator ({', '.join(old)}) is older than v0.181.354 and "
                    "cannot give a Windows slot's accounts fresh profiles or its new slot key: "
                    "upgrade it first")
        # v0.181.354 (fix R354-3): and can be handed the slot's new key at the stage (found
        # before the move stops the old key, not after)
        why = key_transport_refusal(svc, project, fresh)
        if why:
            return why
    return ""


def _release(v) -> tuple:
    try:
        return tuple(int(x) for x in str(v or "").strip().split("."))
    except ValueError:
        return ()


def _upgrade_at(at) -> str:
    """An `upgrade` block's `at` as text (an ISO UTC time as sent, cut and printable; an epoch
    written as ISO UTC; "?" when neither)."""
    if isinstance(at, (int, float)) and not isinstance(at, bool):
        try:
            return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(at)))
        except (OverflowError, OSError, ValueError):
            return "?"
    if not isinstance(at, str):
        return "?"
    return "".join(" " if ord(c) < 32 or 127 <= ord(c) < 160 else c for c in at)[:40].strip() \
        or "?"


def upgrade_refusal(slot: str, info: dict) -> str:
    """v0.181.355 (fix, security F3): why the slot cannot change users while its self-upgrade
    runs ("" = it can), from its coordinator's heartbeat (`upgrade` = {state, at, ...}). Only
    started and running refuse; ok, failed or no block do not."""
    up = info.get("upgrade") if isinstance(info, dict) else None
    if not isinstance(up, dict) or up.get("state") not in UPGRADE_RUNNING:
        return ""
    return f"{slot}: its upgrade runs (since {_upgrade_at(up.get('at'))}): move it when the " \
           "upgrade has ended"


def windows_scripts_refusal(svc, project: str, slot: str) -> str:
    """v0.181.354 (D62, C-11): why the slot's own scripts cannot give its accounts fresh
    profiles ("" = they can), from the freshest heartbeat of an admin's coordinator of the
    slot's current project that reports the slot (its upkeep reads `foundry-slot status` as
    the slot's admin): scripts at PROFILE_RESET_SCRIPTS or newer, not behind, status read
    lately (v0.181.354 fix: within SCRIPTS_STATUS_MAX_AGE_S)."""
    fix = ("run install\\slot.ps1 -Repair on it as its administrator when it is idle (with "
           "-StudioUser and -LanesUser again), wait for its coordinator's next upkeep round, "
           "then Assign to again")
    best = None
    online = False
    for x in svc.control.sources([project]):
        if x.get("kind") != "coordinator" or not x.get("fresh") or \
                (x.get("detail") or {}).get("user_key"):
            continue
        online = True
        st = ((x.get("detail") or {}).get("tracks") or {}).get(project)
        info = ((st or {}).get("slots") or {}).get(slot) if isinstance(st, dict) else None
        if isinstance(info, dict) and (best is None or float(x.get("last_seen") or 0)
                                       > float(best[0].get("last_seen") or 0)):
            best = (x, info)
    if not online:
        # v0.181.354 (fix): nothing reads the slot's scripts while its current project has no
        # admin's coordinator online (an upgrade does not help an offline one)
        return (f"{slot} changes users, and {project}'s coordinator must be online to read the "
                f"slot's scripts first: start {project}'s coordinator (an admin's), wait for its "
                "next upkeep round with the slot idle, then Assign to again; or remove the slot "
                "on Access → Machines, run install\\slot.ps1 on it and add it again for the new "
                "owner")
    if best is None:
        return (f"{slot} changes users, and no coordinator of {project} online reports its "
                "scripts yet (its upkeep reads them over the admin's ssh when the slot is "
                "idle; a coordinator older than v0.181.349 never does): upgrade it, or wait for "
                "its next upkeep round, then Assign to again")
    info = best[1]
    # v0.181.355 (fix, security F3): never while the slot's self-upgrade runs (its installer
    # replaces the scripts the reset runs and restarts sshd and both clients)
    why = upgrade_refusal(slot, info)
    if why:
        return why
    have = str(info.get("scripts") or "").strip()
    if info.get("status_stale"):
        return (f"{slot} changes users, and its status was not read lately "
                f"({str(info['status_stale'])[:120]}): its scripts cannot be checked. Make sure "
                f"its coordinator reaches it over ssh as its administrator, then Assign to again")
    if not have or _release(have) < _release(PROFILE_RESET_SCRIPTS):
        return (f"{slot} changes users, and its scripts ("
                + (f"v{have[:20]}" if have else "no release mark")
                + f") are older than v{PROFILE_RESET_SCRIPTS}, which gives both of its accounts "
                f"fresh profiles and writes its new slot key: {fix}")
    if info.get("scripts_behind"):
        return (f"{slot} changes users, and its scripts are behind "
                f"({str(info['scripts_behind'])[:200]}): {fix}")
    if not isinstance(info.get("status_at"), (int, float)) or isinstance(info.get("status_at"),
                                                                          bool):
        return (f"{slot} changes users, and its coordinator has not read its status yet: wait "
                "for its next upkeep round (the slot idle), then Assign to again")
    # v0.181.354 (fix): a reading older than 3 hours does not count (a slot busy that long is
    # not read again; its scripts may have changed since)
    at = float(info["status_at"])
    if not (at == at and abs(at) != float("inf")) or _now() - at > SCRIPTS_STATUS_MAX_AGE_S:
        try:
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(at))
        except (OverflowError, OSError, ValueError):
            when = "?"
        return (f"{slot} changes users, and its scripts were last read at {when}, more than "
                f"{SCRIPTS_STATUS_MAX_AGE_S // 3600} hours ago (its coordinator reads them only "
                "while the slot is idle): wait until the slot is idle and its coordinator reads "
                "it again, then Assign to again")
    return ""


def sync_refusal(svc, m: dict, to_project: str) -> str:
    """v0.181.354: why the slot cannot serve `to_project` ("" = it can): a Windows slot's
    relay refuses the Studio script-edit tools (D64), so a project whose studio_sync is
    manual cannot work on it."""
    if str(m.get("os") or "") != "windows":
        return ""
    from foundry_automation.studio_sync import mode_of
    if mode_of(str(_roblox(svc, to_project).get("studio_sync") or "")) != "manual":
        return ""
    return (f"{m['slot']} is a Windows slot, and {to_project}'s studio_sync is manual: the "
            "Studio script-edit tools a manual copy needs are refused on a Windows slot "
            f"(v0.181.352, D64). Set {to_project}'s [roblox] studio_sync to rojo or mcp_push "
            "first (its settings, Roblox), then Assign to again")


def windows_reset_refusal(old: dict, m: dict) -> str:
    """Why a Windows slot's Studio account cannot be reset by Foundry ("" = it can,
    v0.181.348): it must be reached over ssh, run Studio gates and have a lanes account."""
    slot = str(m["slot"])
    if not str(old.get("host") or "").strip():
        return (f"{slot} changes users and names no host: sign Studio out of Roblox on it by "
                "hand, remove the slot on Access → Machines, then add it again for the new "
                "owner's project")
    if old.get("studio_gate") is not True:
        return (f"{slot} changes users and runs no Studio gate (its installer ran without "
                "-StudioUser): run install\\slot.ps1 -StudioUser <account> on it first")
    if not str(old.get("lanes_user") or "").strip():
        return (f"{slot} changes users and has no lanes account: run install\\slot.ps1 "
                "-LanesUser <account> on it first (D60)")
    return ""


def signin_refusal(svc, m: dict, to_project: str, owner: str) -> str:
    """Why the slot cannot change users now ("" = it can)."""
    from . import lane_keys
    from . import owners as O
    from .secrets_api import slot_settings
    a, slot = str(m.get("project") or ""), str(m["slot"])
    old = slot_settings(svc, a, slot) if a else {}
    # v0.181.354 (C-12): the machine row's os (set at enrolment), never the project's settings
    win = str(m.get("os") or "") == "windows"
    if win and not WINDOWS_USER_MOVES:
        return (f"{slot} changes users, and a Windows slot's move to another user is switched "
                "off in this router (slot_pool.WINDOWS_USER_MOVES). Keep the slot with its user "
                "(Assign to among their projects); or remove the slot on Access → Machines, "
                "make its Studio and lanes accounts again by hand, run install\\slot.ps1 and add "
                "it for the new owner")
    if win and old:
        # v0.181.348 (D61): Foundry resets its Studio account (studio-reset.ps1); its lanes
        # are refused as on a Linux slot below (its lanes account, which runs the new owner's
        # gates, could read every project's lane store)
        why = windows_reset_refusal(old, m)
        if why:
            return why
        # v0.181.354 (D62): its new slot key and its Studio password wait in the secret store
        try:
            st = svc.secret_store.state()
        except Exception:                                        # noqa: BLE001
            st = "unreadable"
        if st != "unlocked":
            return (f"{slot} changes users, and the secret store is {st}: unlock it on Access → "
                    "Secrets first (the slot's new key and its Studio account's new password "
                    "wait there until the slot takes them)")
        # v0.181.354 (D62, C-11): the slot's own scripts give both accounts fresh profiles
        why = windows_scripts_refusal(svc, a, slot)
        if why:
            return why
    elif win or (a and not old) or \
            (old and not (str(old.get("host") or "").strip() and old.get("container"))):
        return (f"{slot} changes users, and only a Linux slot host (or a Windows slot named in "
                "its project's settings) is signed out by Foundry: "
                "sign Studio out of Roblox on the slot by hand, remove the slot on Access → "
                "Machines, then add it again for the new owner's project")
    try:
        lanes = set(lane_keys.key_names(slot))
        lane_key = any(c.name in lanes for c in svc.config_store.config.clients or [])
    except Exception:                                            # noqa: BLE001
        lane_key = True               # cannot tell: counted as lanes
    if old.get("lanes") is True or lane_key:
        return (f"{slot} changes users and has lanes: its lanes folder holds every project's "
                "lane store. Turn its lanes off (and remove its lane keys) first")
    if O.nonadmin_user(svc, owner) and not O.users_on(svc):
        return (f"{slot} would serve {owner}'s project: turn users on first (its key becomes "
                f"{owner}'s, and a user's key works only while users are on)")
    return _signin_coordinators(svc, to_project, windows=win)


def _new_signin(svc, m: dict, owner: str) -> dict:
    """Record a new sign-in for `owner` on the row; its fields (settings and order)."""
    import secrets as _sec
    sid = _sec.token_hex(8)
    rid = _owner_rid(svc, owner)
    svc.machines.db.execute("UPDATE machines SET roblox_owner=?, signin_id=?, signin_ok='' "
                            "WHERE name=?", (owner, sid, m["name"]))
    return {"signin_id": sid, "signin_owner": owner, "roblox_user": rid}


def _order_fields(sign: dict) -> dict:
    return {"signin_id": sign["signin_id"], "owner": sign["signin_owner"],
            "roblox_user": sign["roblox_user"]}


def _give_to_owner(svc, m: dict, owner: str, actor: str, signin_id: str = "") -> list:
    """A slot that changed users: its own owner is cleared (it follows its new project), and
    its key belongs to the new owner when that is a user who is not an admin (the key then
    never reads the shared secret group), else to nobody (a key taken from a user gets a new
    value, as Access → Users → Owners does). v0.181.354 (D62): a Windows slot's key always
    gets a new value (_new_slot_key). Returns notes on what failed or needs doing."""
    from . import owners as O
    notes = []
    try:
        if str(m.get("owner") or ""):
            O._SLOT_MOVE.on = True
            try:
                O.set_owner(svc, "machine", m["name"], "", actor)
            finally:
                O._SLOT_MOVE.on = False
    except Exception as e:                                       # noqa: BLE001
        notes.append(f"its own owner is still {m.get('owner')}: {e}")
    win = str(m.get("os") or "") == "windows"
    key = next((c for c in svc.config_store.config.clients or [] if c.name == m["name"]), None)
    if key is not None:
        want = owner if O.nonadmin_user(svc, owner) else ""
        had = str(getattr(key, "owner", "") or "")
        if had != want:
            try:
                O._SLOT_MOVE.on = True
                try:
                    O.set_owner(svc, "client", m["name"], want, actor)
                finally:
                    O._SLOT_MOVE.on = False
                if had and O.nonadmin_user(svc, had) and not win:
                    notes.append(f"its key had been {had}'s and got a new value: make a new code "
                                 "for the slot (Access → Machines) so it can read secrets again")
                    from . import slot_access as SA
                    SA.needs_code(svc, m["name"])
            except Exception as e:                               # noqa: BLE001
                notes.append(f"its key's owner is still {had or 'nobody'}: {e}")
                off = False
                try:
                    _close_keys(svc, m)
                    notes.append("its key was turned off instead")
                    off = True
                except Exception:                                # noqa: BLE001
                    log.exception("slot %s: key not turned off", m["name"])
                if win:
                    # v0.181.354 (fix): no new value for the slot to take at its reset
                    _mark_key_missing(svc, m, signin_id, (
                        "its key could not follow the new owner and was turned off instead"
                        if off else "its key could not follow the new owner and could NOT be "
                        "turned off (revoke it on Access → Machines)"))
                return notes
    if win:
        notes += _new_slot_key(svc, m, signin_id)
    return notes


def _new_slot_key(svc, m: dict, signin_id: str) -> list:
    """v0.181.354 (D62 part 2, C-4): a Windows slot that changed users gets a new slot key
    value whoever owned it: only its hash on the key at once (the old value stops at once,
    whatever copy the old owner's code kept), the value held encrypted in the secret store for
    the move's sign-in (the coordinator's stage of its Studio password carries it to the
    reset), never served by a pull. The slot's lanes key is turned off and its value retired
    (account-setup makes it again with the new slot key). Returns notes."""
    from .client_keys import generate_key, hash_key, hint
    from .machines import is_lanes_key, lanes_key_name
    from .owners import retire_key_value
    name = m["name"]
    notes: list = []
    value = generate_key()
    h = hash_key(value)
    held = False
    why_not = ""
    try:
        svc.secret_store.hold_slot_key(name, signin_id, value, h)
        held = True
    except Exception as e:                                       # noqa: BLE001
        log.warning("slot %s: the new slot key could not be held: %s", name, e)
        why_not = str(e)[:160]
    found = []
    lanes = lanes_key_name(name)
    shown = hint(value) if held else "(make a new code for the slot)"

    def mutate(raw):
        for c in raw.get("clients") or []:
            if c.get("name") == name:
                c.pop("key", None)
                c["key_hash"] = h
                c["key_hint"] = shown
                found.append(name)
            elif c.get("name") == lanes and is_lanes_key(c):
                retire_key_value(c)
                c["enabled"] = False
    try:
        svc.config_store.save(mutate)
    except Exception as e:                                       # noqa: BLE001
        log.exception("slot %s: the new slot key was not saved", name)
        try:
            svc.secret_store.drop_slot_key(name)
        except Exception:                                        # noqa: BLE001
            pass
        try:
            _close_keys(svc, m)
            _mark_key_missing(svc, m, signin_id, "its key could not get a new value and was "
                              "turned off instead")
            return [f"its key could not get a new value ({e}), so it was turned off: make a new "
                    "code for the slot (Access → Machines) and run its installer again"]
        except Exception:                                        # noqa: BLE001
            _mark_key_missing(svc, m, signin_id, "its key could not get a new value and could "
                              "NOT be turned off (revoke it on Access → Machines)")
            return [f"its key could not get a new value ({e}) and could NOT be turned off: "
                    "revoke it on Access → Machines now"]
    value = ""
    if not found:
        try:
            svc.secret_store.drop_slot_key(name)
        except Exception:                                        # noqa: BLE001
            pass
        _mark_key_missing(svc, m, signin_id, "it has no slot key")
        return ["it has no slot key: make a new code for the slot (Access → Machines) and run "
                "its installer"]
    try:
        from .ui.setup_routes import end_key_sessions
        end_key_sessions(svc, name)
    except Exception:                                            # noqa: BLE001
        pass
    try:
        svc.machines.event(name, "slot_key_renewed", "",
                           "a new value for the move to another user" + (
                               "; the slot takes it at its reset" if held else
                               "; NOT held (the secret store): make a new code"))
    except Exception:                                            # noqa: BLE001
        pass
    if not held:
        _mark_key_missing(svc, m, signin_id, "the secret store could not keep its new key ("
                          + (why_not[:60] or "?") + ")")
        notes.append("its key got a new value, but the secret store could not keep it for the "
                     "slot (locked?): make a new code for the slot (Access → Machines) and run "
                     "its installer again")
    return notes


# v0.181.354 (D62, fix): the slot_key_missing event's fix (the stage answers the short reason)
_KEY_FIX = (": its reset would leave it without a working key, so it does not start. Make a "
            "new code for the slot on Access → Machines and run install\\slot.ps1 on it again "
            "(as its administrator); then its reset goes ahead")


def _key_fingerprint(svc, name: str) -> str:
    """The slot key's hash as the router keeps it now ("" = no such key)."""
    from .client_keys import hash_key
    key = next((c for c in svc.config_store.config.clients or [] if c.name == name), None)
    if key is None:
        return ""
    if getattr(key, "key", None):
        return hash_key(str(key.key))
    return str(getattr(key, "key_hash", "") or "")


def _mark_key_missing(svc, m: dict, signin_id: str, reason: str) -> None:
    """v0.181.354 (D62, fix): the move's sign-in has no new slot key the slot can take (the
    secret store could not keep it, or the key was turned off instead). The stage of that
    sign-in's Studio password says so (`slot_key_missing`) until a new code or rotation."""
    name = m["name"]
    try:
        ensure(svc.machines.db)
        svc.machines.db.execute(
            "INSERT INTO slot_key_missing (machine, signin_id, key_hash, reason, at) VALUES "
            "(?, ?, ?, ?, ?) ON CONFLICT(machine) DO UPDATE SET signin_id=excluded.signin_id, "
            "key_hash=excluded.key_hash, reason=excluded.reason, at=excluded.at",
            (name, str(signin_id or ""), _key_fingerprint(svc, name), str(reason)[:600], _now()))
    except Exception:                                            # noqa: BLE001
        log.exception("slot %s: the missing slot key was not recorded", name)
        return
    try:
        svc.machines.event(name, "slot_key_missing", "", str(reason)[:200] + _KEY_FIX)
    except Exception:                                            # noqa: BLE001
        pass


def _clear_key_missing(svc, name: str) -> None:
    try:
        ensure(svc.machines.db)
        svc.machines.db.execute("DELETE FROM slot_key_missing WHERE machine=?", (name,))
    except Exception:                                            # noqa: BLE001
        log.exception("slot %s: the missing slot key record was not cleared", name)


def key_missing(svc, m: dict, sid: str) -> str:
    """v0.181.354 (D62, fix): why the slot cannot take a new slot key at the reset of sign-in
    `sid` ("" = nothing recorded). A record of another sign-in, or one whose key changed since
    (a new code or a rotation: the installer then gave the slot a working key), is cleared."""
    name = m["name"]
    ensure(svc.machines.db)
    r = svc.machines.db.query_one("SELECT * FROM slot_key_missing WHERE machine=?", (name,))
    if not r:
        return ""
    if str(r["signin_id"]) != str(sid):
        _clear_key_missing(svc, name)
        return ""
    if _key_fingerprint(svc, name) not in ("", str(r["key_hash"])):
        _clear_key_missing(svc, name)
        try:
            svc.machines.event(name, "slot_key_missing_cleared", "",
                               "the slot key changed since the move (a new code or a rotation)")
        except Exception:                                        # noqa: BLE001
            pass
        return ""
    return str(r["reason"])


def on_slot_key_lost(svc, name: str, sid: str, key_hash: str) -> None:
    """v0.181.354 (D62, fix): the secret store's passphrase change dropped the slot key held
    for sign-in `sid` (it could not be opened). Recorded as slot_key_missing (as at a move whose
    key was not kept), so the stage of that sign-in says so and the reset never starts with no
    key to give the slot. A held value the key no longer had (a new code or rotation since)
    was dead anyway: only the drop's event then."""
    try:
        svc.machines.event(name, "slot_key_dropped", "",
                           "the held key could not be read when the store's key changed")
    except Exception:                                            # noqa: BLE001
        pass
    if _key_fingerprint(svc, name) not in ("", str(key_hash or "")):
        return
    _mark_key_missing(svc, {"name": name}, sid, "the held key could not be read when the "
                      "store's key changed (it was changed outside Foundry)")


def _drop_held_key(svc, name: str, sid: str, why: str) -> None:
    """v0.181.354 (D62, fix): the held slot key of sign-in `sid` goes (event, no value)."""
    try:
        if svc.secret_store.drop_slot_key(name, sid):
            svc.machines.event(name, "slot_key_dropped", "", why)
    except Exception:                                            # noqa: BLE001
        log.exception("slot %s: held slot key not dropped", name)


def _close_keys(svc, m: dict) -> None:
    """The slot's own key turned off (a move to another user whose key could not follow)."""
    name = m["name"]
    from .machines import _disable_lanes_key

    def mutate(raw):
        for c in raw.get("clients") or []:
            if c.get("name") == name:
                c["enabled"] = False
        _disable_lanes_key(raw, name)            # v0.181.351: its lanes key with it
    svc.config_store.save(mutate)


def owner_change_refusal(svc, kind: str, name: str, owner: str) -> str:
    """Why an owner change would put a slot under another user's Roblox account ("" = it
    would not). Slots change users only through Assign to, which signs them out."""
    from . import owners as O
    new = owner or O.first_admin(svc)
    if kind == "project":
        # a user's own move (My account) to or from the project: settled first (an order
        # nobody took ends), then it holds the owner change until it finishes
        ensure(svc.machines.db)
        for mv in svc.machines.db.query("SELECT * FROM slot_moves WHERE state='releasing' AND "
                                        "for_user != '' AND (to_project=? OR from_project=?)",
                                        (name, name)):
            mv = settle(svc, dict(mv))
            if mv and mv.get("state") == "releasing":
                return (f"{mv.get('for_user')} is moving slot {mv['slot']} to or from {name}: "
                        "wait for the move, or cancel it on Access → Machines (a slot whose "
                        "old coordinator is gone: Force move it)")
    for m in svc.machines.list():
        if m.get("kind") != "slot" or not m.get("slot") or not m.get("project"):
            continue
        if kind == "project" and m["project"] == name:
            want = new
        elif kind == "machine" and m["name"] == name:
            want = new if owner else O.project_owner(svc, str(m["project"]))
            if account(svc, want) == account(svc, O.project_owner(svc, str(m["project"]))):
                continue              # the slot's own owner follows its project anyway
        else:
            continue
        if pending(m) or holders(svc, m) != {account(svc, want)}:
            return (f"slot {m['slot']} of {m['project']} is signed in to another user's Roblox "
                    f"account: Assign it to a project of that user first (Access → Machines), "
                    f"or move it to the new owner's project with Assign to, which signs it out")
    return ""


def key_owner_for(svc, m: dict) -> str:
    """Who a slot's key belongs to: its project's owner when that is a user who is not an
    admin (so the key never reads the shared secret group), else nobody. Raises when the
    owners cannot be read; refuses a user's project while users are off."""
    from . import owners as O
    if not m.get("project"):
        return ""
    own = O.project_owner(svc, str(m["project"]))
    if not O.nonadmin_user(svc, own):
        return ""
    if not O.users_on(svc):
        raise SlotPoolError(f"{m['name']} serves {own}'s project: turn users on first (its key "
                            f"becomes {own}'s)", "users_off", 409)
    return own


def role_change_refusal(svc, name: str, role: str, enabled: bool) -> str:
    """Why a user's role or enabled change would change whose Roblox account a slot is held
    to ("" = it would not)."""
    from . import owners as O
    now = account(svc, name)
    after = ADMINS if role == "admin" and enabled else name
    if now == after:
        return ""
    for m in svc.machines.list():
        if m.get("kind") != "slot" or not m.get("slot"):
            continue
        names = {str(m.get("roblox_owner") or ""), O.machine_owner(svc, m)}
        if m.get("project"):
            names.add(O.project_owner(svc, str(m["project"])))
        if name in names:
            return (f"slot {m['slot']} ({m.get('project') or 'no project'}) is held to "
                    f"{name}'s Roblox account as it is now: Assign it to another project "
                    "first (Access → Machines), then change the user")
    return ""


def keep_free_slot_holder(svc, name: str) -> None:
    """Before a slot gets a new own owner: record whose session it holds now (a row from before
    v0.181.324 holds one account, or "(gone)" when it named two), so the next Assign to
    compares with that, not with the new owner."""
    from . import owners as O
    m = svc.machines.get(name)
    if not m or m.get("kind") != "slot" or m.get("roblox_owner"):
        return
    h = holders(svc, m)
    if len(h) == 1:                   # one account: recorded (a mixed old row records no one)
        who = O.machine_owner(svc, m) if not m.get("project") else (
            O.project_owner(svc, str(m["project"])))
        rec = who or O.first_admin(svc) or ""
        if account(svc, rec) not in h:
            rec = GONE
    else:
        rec = GONE
    svc.machines.db.execute("UPDATE machines SET roblox_owner=? WHERE name=?", (rec or GONE,
                                                                               name))


def _main_slot(svc, project: str) -> str:
    try:
        dep = svc.automation.deployed(project)
    except Exception:                                            # noqa: BLE001
        return ""
    s = (((dep or {}).get("doc") or {}).get("settings") or {})
    return str((s.get("studio") or {}).get("main_slot") or "").strip()


def _old_coordinators(svc, project: str) -> list[str]:
    """Fresh coordinators of the project that do not declare slot_pool (older than 0.181.307);
    [] when one does, or none is online."""
    from .control_center import SLOT_POOL_FEATURE
    fresh = [x for x in svc.control.sources([project])
             if x.get("kind") == "coordinator" and x.get("fresh")]
    if any(SLOT_POOL_FEATURE in ((x.get("detail") or {}).get("features") or []) for x in fresh):
        return []
    return [str(x.get("source_id") or "?") for x in fresh]


WAITS = "waiting for the slot's host to remove "          # how such a move's detail starts


WAIT_ALERT_S = 15 * 60


def end_moves(db, machine: str) -> None:
    """The machine was removed: a move it had open ends (one added later under its name has none)."""
    ensure(db)
    db.execute("UPDATE slot_moves SET state='cancelled', detail='the slot was removed', updated_ts=? "
               "WHERE machine=? AND state='releasing'", (_now(), machine))


def check_waits(svc) -> int:
    """v0.181.375: an alert for each move that has waited longer than WAIT_ALERT_S for its slot's
    host, cleared when it waits no more (once a minute)."""
    ensure(svc.machines.db)
    late = {}
    for r in svc.machines.db.query("SELECT * FROM slot_moves WHERE state='releasing' AND detail LIKE ?",
                                   (WAITS + "%",)):
        if _now() - float(r["updated_ts"] or 0) > WAIT_ALERT_S:
            late[f"slot_host_wait:{r['id']}"] = r
    for key, r in late.items():
        svc.control.raise_alert(
            key, "slot_host_wait", "high", f"Slot {r['slot']}: the move to {r['to_project']} waits for its host",
            f"{r['detail']}. The host has not said so for {int((_now() - r['updated_ts']) // 60)} minutes. On the "
            "slot host: is it on, and does `foundry-slot-keys` reach the router? `setup-host.sh --repair` puts "
            "it right. Or cancel the move on Access → Machines, or remove the slot if the host is gone.",
            {"project_id": r["from_project"]})
    for r in svc.control.db.query("SELECT dedupe_key FROM cc_alerts WHERE kind='slot_host_wait' AND status IN "
                                  "('new', 'acknowledged', 'dismissed')"):
        if r["dedupe_key"] not in late:
            svc.control._resolve(r["dedupe_key"], "the move ended")
    return len(late)


def _host_waits(svc, m: dict, to_project: str, mid: int) -> bool:
    """v0.181.375 (D73): the slot's host may still allow another user's own key: the move waits until
    the host reports that it is gone (within 5 minutes). Nothing skips this. A move whose detail
    starts with WAITS also keeps the old owner's key from being handed out again (keys_for)."""
    from . import owners as O
    from . import slot_access as SA
    db = svc.machines.db

    def say(text):                    # updated_ts stays the wait's start (check_waits)
        now = "" if (_move_view(db, mid) or {}).get("detail", "").startswith(WAITS) else ", updated_ts=?"
        db.execute(f"UPDATE slot_moves SET detail=?{now} WHERE id=? AND state='releasing'",
                   (WAITS + text, *([_now()] if now else []), mid))
    user = O.project_owner(svc, to_project)
    if SA.on(svc) and O.project_owner(svc, str(m.get("project") or "")) != user \
            and not str((_move_view(db, mid) or {}).get("detail") or "").startswith(WAITS):
        say("the old owner's key")
    left = SA.waits_for(svc, m["name"], user)
    if left:
        say(", ".join("a removed key" if u == "?" else f"{u}'s key" for u in left)
            + " (it asks every 5 minutes; a host that is gone for good: remove the slot on Access -> Machines)")
    return bool(left)


def host_cleared(svc, name: str) -> None:
    """The host reported which users' keys it still has: a move that waited for that goes on."""
    mv = open_move(svc.machines.db, name)
    if not mv or mv["state"] != "releasing" or not str(mv["detail"] or "").startswith(WAITS):
        return
    a = {"kind": "slot_release", "action_id": mv["action_id"] or "", "project_id": mv["from_project"],
         "move": mv["id"]}
    if RUN_INLINE:
        _finish(svc, a, "applied")
    else:
        threading.Thread(target=_finish, args=(svc, a, "applied"), daemon=True, name="slot-pool-move").start()


def _put_back(svc, mv: dict) -> None:
    """The router stopped in the middle of this move: the slot is as it was before it, so the move
    can run again or be given up. Call with _MOVE_LOCK held (no move runs then)."""
    from .secrets_api import slot_settings
    was, m = json.loads(mv.get("was") or "null"), svc.machines.get(mv["machine"])
    a, to, slot = mv["from_project"], mv["to_project"], mv["slot"]
    if not was or not m or str(m.get("project") or "") not in (a, to):
        return
    note = f"Access → Machines: the move of slot {slot} to {to} did not finish"
    if was["settings"] and not slot_settings(svc, a, slot):
        svc.automation.put_slot(a, slot, was["settings"], "slot pool", note=note, undo=True)
    if slot_settings(svc, to, slot):
        svc.automation.put_slot(to, slot, None, "slot pool", note=note)
    svc.machines.db.execute("UPDATE machines SET project=?, roblox_owner=?, signin_id=?, "
                            "signin_ok=? WHERE name=?", (a, *was["signin"], mv["machine"]))
    svc.machines.set_meta(mv["machine"], projects=[a])
    if a and mv["machine"] in narrow_keys(svc, m, a, "slot pool"):
        # its key read the new project already (and may be its owner's)
        from . import owners as O
        for n in _give_to_owner(svc, {**m, "owner": ""}, O.project_owner(svc, a), "slot pool"):
            svc.machines.event(mv["machine"], "slot_put_back", "", n)
    for r in svc.machines.db.query("SELECT action_id, payload FROM cc_actions WHERE kind='slot_assigned' "
                                   "AND project_id=? AND status='accepted' AND created_ts>=?",
                                   (to, mv["created_ts"])):
        if str(json.loads(r["payload"] or "{}").get("slot") or "") == slot:
            try:
                svc.control.cancel_action(r["action_id"], "slot pool", [])
            except Exception:                                    # noqa: BLE001 (just claimed)
                log.exception("slot %s: %s was told already that it gets the slot", slot, to)


def _stopped(svc, mv: dict) -> dict:
    """End a move without a release order that the router stopped in the middle of."""
    if not _MOVE_LOCK.acquire(blocking=False):
        return mv                                # a move runs now
    try:
        db = svc.machines.db
        row = db.query_one("SELECT * FROM slot_moves WHERE id=? AND state='releasing' AND was != ''",
                           (mv["id"],))
        if not row:
            return mv
        _put_back(svc, row)
        _set(db, mv["id"], "failed", "the router stopped in the middle of the move; the slot is back "
             f"with {mv['from_project'] or 'no project'}: move it again")
    except Exception:                                            # noqa: BLE001
        log.exception("slot %s: a move that stopped was not put back", mv["slot"])
        return mv
    finally:
        _MOVE_LOCK.release()
    return _move_view(svc.machines.db, mv["id"])


def settle(svc, mv: Optional[dict]) -> Optional[dict]:
    """End a `releasing` move whose order ended without an `applied` (expired before anyone
    took it, cancelled, or refused) — the report hook is not called on expiry. Returns the
    move as it is now."""
    if not mv or mv.get("state") != "releasing":
        return mv
    if not mv.get("action_id"):
        return _stopped(svc, mv)
    try:
        v = svc.control.action_view(mv["action_id"], with_log=False) or {}
    except Exception:                                            # noqa: BLE001
        return mv
    st = str(v.get("status") or "")
    if st == "expired":
        _set(svc.machines.db, mv["id"], "failed",
             f"the release order expired: {mv['from_project']}'s coordinator did not take it "
             f"(offline, or older than v0.181.307); Force move works once it is offline")
    elif st in ("rejected", "failed", "cancelled"):
        _set(svc.machines.db, mv["id"], "refused" if st == "rejected" else "failed",
             f"{mv['from_project']}'s coordinator: {v.get('status_detail') or st}")
        if st == "failed":   # it may have recorded the release before it failed
            _give_back(svc, mv["from_project"], mv["slot"], mv["to_project"], "slot pool")
    elif st == "applied" and _now() - float(mv.get("updated_ts") or 0) > STALE_APPLIED_S:
        # released, but the move never finished (the router restarted mid-move): finish it now
        on_report(svc, {**v, "kind": "slot_release"}, "applied", {})
        return mv
    else:
        return mv
    return _move_view(svc.machines.db, mv["id"])


def _asker(svc, m: dict, first: str, but: tuple = ()) -> str:
    """A project whose coordinator (an admin's, online, whose ssh key the host lets in) can ask the
    host of the slot `m`: `first`, else any other; never the slot's own project, whose coordinator is
    the one that is offline, and not the coordinators `but` (source ids)."""
    from .control_center import SLOT_ASK_FEATURE
    from .machines import host_projects, workstation_projects
    skip, here = str(m.get("project") or ""), host_projects(svc, m)
    for p in [first] + [x for x in _projects(svc) if x != first]:
        if not p or p == skip:
            continue
        for x in svc.control.sources([p]):
            d = x.get("detail") or {}
            if x.get("kind") == "coordinator" and x.get("fresh") and not d.get("user_key") \
                    and x.get("source_id") not in but \
                    and SLOT_ASK_FEATURE in (d.get("features") or []) \
                    and here & set(workstation_projects(svc, str(x.get("client_id") or "")) or here):
                return p
    return ""


def ask_host(svc, name: str, to_project: str, actor: str) -> dict:
    """v0.181.371 (D22): before a forced move, ask the slot's own host whether it is in use.
    The project's coordinator is offline, so another project's coordinator asks (over ssh,
    nothing changed there). Returns host_state."""
    from .secrets_api import slot_settings
    db = svc.machines.db
    ensure(db)
    m = svc.machines.get(name)
    if not m or m["kind"] != "slot" or not m.get("slot"):
        raise SlotPoolError(f"no slot {name!r}", "not_found", 404)
    a, slot = str(m.get("project") or ""), str(m["slot"])
    s = slot_settings(svc, a, slot) if a else {}
    if not s:
        raise SlotPoolError(f"no project holds {slot}: move it without force", "not_held", 409)
    if svc.control.coordinator_online(a):
        raise SlotPoolError(f"{a}'s coordinator is online: move the slot without force, so it "
                            "releases the slot itself", "online", 409)
    to = str(to_project or "").strip()
    who, aid, why = _asker(svc, m, to), "", ""
    last = db.query_one("SELECT asked, action_id FROM slot_asks WHERE machine=? AND from_project=?", (name, a))
    if who and last and last["action_id"] and ((svc.control.action_view(last["action_id"], with_log=False) or {}).get(
            "result") or {}).get("refused"):
        # the host does not let that one's PC in (yet): another one asks, when there is one
        who = _asker(svc, m, to, tuple(x.get("source_id") for x in svc.control.sources([last["asked"]])
                                       if x.get("kind") == "coordinator")) or who
    if who:
        aid = svc.control.slot_action(actor, "slot_ask", who, {"slot": {
            "id": slot, **{k: str(s.get(k) or "") for k in ("host", "container", "os",
                                                            "foundry_host_dir")}}},
            f"ask {slot}'s host whether the slot is in use")["action_id"]
    else:
        why = ("no other coordinator of an admin is online that can ask the slot's host "
               "(v0.181.371 or newer)")
    db.execute("INSERT OR REPLACE INTO slot_asks (machine, from_project, asked, action_id, why, "
               "ts) VALUES (?,?,?,?,?,?)", (name, a, who, aid, why, _now()))
    return host_state(svc, name)


def host_state(svc, name: str) -> dict:
    """What the slot's host answered last: {state: asking | idle | busy | unknown, why, ts,
    asked: the project whose coordinator asked}. An old answer, or one for another project's
    time, is `unknown`: never taken for idle."""
    db = svc.machines.db
    ensure(db)
    r = db.query_one("SELECT * FROM slot_asks WHERE machine=?", (name,))
    m = svc.machines.get(name) or {}
    if not r or r["from_project"] != str(m.get("project") or ""):
        return {"state": "unknown", "why": "the slot's host was not asked", "ts": None,
                "asked": ""}
    age = _now() - float(r["ts"])
    out = {"state": "unknown", "why": r["why"], "ts": r["ts"], "asked": r["asked"]}
    if not r["action_id"]:
        return out
    v = svc.control.action_view(r["action_id"], with_log=False) or {}
    st, res = str(v.get("status") or ""), v.get("result") or {}
    if st in ("accepted", "claimed", "queued"):
        if age <= ASK_WAIT_S:
            return {**out, "state": "asking", "why": f"{r['asked']}'s coordinator asks it"}
        return {**out, "why": f"{r['asked']}'s coordinator gave no answer"}
    if st != "applied" or res.get("state") not in ("idle", "busy", "unknown"):
        return {**out, "why": str(v.get("status_detail") or st or "no answer")[:300]}
    if age > ASK_FRESH_S:
        return {**out, "why": f"the last answer is {int(age // 60)} minutes old"}
    return {**out, "state": res["state"], "why": str(res.get("why") or "")[:300]}


def force_text(svc, m: dict, to_project: str, host: dict) -> str:
    """The confirm text of a forced move. When the host did not say that the slot is idle, the
    admin types that too."""
    want = confirm_text(str(m["slot"]), str(m.get("project") or "-"), to_project)
    return want if host.get("state") == "idle" else f"{want} {NOT_CHECKED}"


def assign(svc, name: str, to_project: str, actor: str, force: bool = False,
           confirm: str = "", for_user: str = "", from_project: Optional[str] = None) -> dict:
    """_assign, one at a time: what it checks still holds when it writes."""
    with _MOVE_LOCK:                  # never beside a move finishing on a report either
        return _assign(svc, name, to_project, actor, force, confirm, for_user, from_project)


def _assign(svc, name: str, to_project: str, actor: str, force: bool, confirm: str,
            for_user: str, from_project: Optional[str]) -> dict:
    """Start moving the slot machine `name` to `to_project`. `for_user` (a user's own move,
    v0.181.325): the move lands only in a project of that user and only from `from_project`,
    checked again when it finishes."""
    db = svc.machines.db
    settle(svc, open_move(db, name))  # one that stopped half-way is put back first
    m = svc.machines.get(name)
    if not m:
        raise SlotPoolError(f"no machine {name!r}", "not_found", 404)
    if m["kind"] != "slot" or not m.get("slot"):
        raise SlotPoolError(f"{name} is not a Studio slot")
    to_project = str(to_project or "").strip()
    if to_project not in _projects(svc):
        raise SlotPoolError(f"no project {to_project!r} (it needs deployed settings)",
                            "not_found", 404)
    a, slot = str(m.get("project") or ""), str(m["slot"])
    if from_project is not None and a != from_project:
        raise SlotPoolError(f"{slot} moved meanwhile: reload and try again", "busy", 409)
    if to_project == a:
        return {"state": "unchanged", "detail": f"{slot} is already {a}'s", "move": None}
    from .secrets_api import slot_settings
    held = bool(a and slot_settings(svc, a, slot))
    try:                              # v0.181.324: a move to another user, checked up front
        from . import owners as O
        to_owner = O.project_owner(svc, to_project)
        need = needs_signin(svc, sync(svc, m), to_owner)
        why = signin_refusal(svc, m, to_project, to_owner) if need else ""
        from . import slot_access as SA
        own = SA.own_user(svc, name)
        if own and own != to_owner:
            why = f"{slot} runs on {own}'s own machine: it serves {own}'s projects only"
    except Exception as e:                                       # noqa: BLE001
        raise SlotPoolError(f"the owners could not be read ({e}): try again in a moment",
                            "unavailable", 503) from None
    if why:
        raise SlotPoolError(why, "signin", 409)
    why = sync_refusal(svc, m, to_project)            # v0.181.354: a Windows slot, manual sync
    if why:
        raise SlotPoolError(why, "studio_sync", 409)
    if force:
        if held and svc.control.coordinator_online(a):
            raise SlotPoolError(f"{a}'s coordinator is online: move the slot without force, so "
                                f"it releases the slot itself", "online", 409)
        if held and _main_slot(svc, a) == slot:
            raise SlotPoolError(f"{slot} is {a}'s [studio] main_slot: point main_slot elsewhere "
                                f"first", "main_slot", 409)
        host = host_state(svc, name) if held else {"state": "idle", "why": ""}
        want = force_text(svc, m, to_project, host)
        if host["state"] == "busy":
            raise SlotPoolError(f"the slot's host says it is in use ({host['why']}): wait until "
                                "it is free, then ask again", "host_busy", 409)
        if host["state"] == "asking":
            raise SlotPoolError("the slot's host is being asked: wait for its answer", "asking",
                                409)
        if str(confirm or "").strip() != want:
            raise SlotPoolError(f"type the confirm text exactly: {want}" + (
                "" if host["state"] == "idle" else
                f" (nobody checked that the slot is idle: {host['why']})"), "confirm", 409)
    mv = settle(svc, open_move(db, name))
    if mv and mv["state"] == "releasing":
        st = ""
        if mv.get("action_id"):
            st = str((svc.control.action_view(mv["action_id"], with_log=False) or {})
                     .get("status") or "")
        # v0.181.336: "queued" = A's coordinator waits for what holds the slot (as claimed)
        if not force or st not in ("", "accepted", "claimed", "queued"):
            raise SlotPoolError(f"{name} is already being moved: wait for it, or cancel it",
                                "busy", 409)
        if mv.get("action_id") and st == "accepted":   # takes over an order nobody took
            try:
                svc.control.cancel_action(mv["action_id"], actor, [])
            except Exception:                                    # noqa: BLE001
                raise SlotPoolError(f"{a}'s coordinator took the order a moment ago: wait for "
                                    f"its answer", "busy", 409) from None
        # a claimed order (A went offline holding it) stays claimed: if A answers later the
        # slot is already B's, and an applied answer only gives A its record back
        with _MOVE_LOCK:
            if (_move_view(db, mv["id"]) or {}).get("state") != "releasing":
                raise SlotPoolError(f"{name}'s move ended a moment ago: look again", "busy", 409)
            _set(db, mv["id"], "cancelled", f"replaced by a forced move ({actor})")
    if held and not force:
        old = _old_coordinators(svc, a)
        if old:
            raise SlotPoolError(f"{a}'s coordinator ({', '.join(old)}) is older than "
                                f"v0.181.307 and cannot release a slot: upgrade it, or stop it "
                                f"and use Force move", "old_coordinator", 409)
    now = _now()
    mid = db.execute("INSERT INTO slot_moves (machine, slot, from_project, to_project, state, "
                     "actor, force, created_ts, updated_ts, for_user) VALUES "
                     "(?,?,?,?,?,?,?,?,?,?)",
                     (name, slot, a, to_project, "releasing", actor[:80], int(bool(force)),
                      now, now, for_user[:80]))
    if not held or force:
        with _MOVE_LOCK:              # never beside a move finishing on a report
            try:
                waits = _host_waits(svc, m, to_project, mid)
            except Exception as e:                               # noqa: BLE001
                _set(db, mid, "failed", f"the owners could not be read: {e}")
                raise SlotPoolError(f"the owners could not be read ({e}): try again in a moment",
                                    "unavailable", 503) from None
            if waits:
                v = _move_view(db, mid)
                return {"state": "releasing", "detail": v["detail"], "move": v}
            r = _move_now(svc, m, to_project, actor, mid, force=bool(force and held))
        return {**r, "move": _move_view(db, mid)}
    act = svc.control.slot_action(actor, "slot_release", a, {"slot": slot, "to": to_project},
                                  f"release slot {slot} for {to_project}")
    _set(db, mid, "releasing", f"waiting for {a}'s coordinator to release {slot}",
         action_id=act["action_id"])
    svc.machines.event(name, "slot_release_sent", "", f"{a} -> {to_project}")
    return {"state": "releasing", "detail": f"waiting for {a}'s coordinator",
            "action_id": act["action_id"], "move": _move_view(db, mid)}


def cancel(svc, name: str, actor: str) -> dict:
    with _MOVE_LOCK:                  # a move that finishes now is waited for
        return _cancel(svc, name, actor)


def _cancel(svc, name: str, actor: str) -> dict:
    """Give up an open move while its release order is not yet taken. Once A's coordinator
    has the order, the move waits for its answer (A may already be unbinding tracks).
    v0.181.336: an order A's coordinator queued (it waits for a lock, a gate or a reseed to
    clear) may be given up too: if A releases the slot later, the slot is given back to A
    (_finish, as for a replaced move)."""
    settle(svc, open_move(svc.machines.db, name))
    with _MOVE_LOCK:                  # never beside a move that finishes on a report
        return _cancel(svc, name, actor)


def _cancel(svc, name: str, actor: str) -> dict:
    db = svc.machines.db
    mv = open_move(db, name)
    if not mv or mv["state"] != "releasing":
        raise SlotPoolError(f"{name} has no move in progress", "not_found", 404)
    if mv["action_id"]:
        st = str((svc.control.action_view(mv["action_id"], with_log=False) or {})
                 .get("status") or "")
        if str(mv["detail"] or "").startswith(WAITS):       # released already: A gets it back
            _put_back(svc, mv)
            _set(db, mv["id"], "cancelled", f"cancelled by {actor}")
            _give_back(svc, mv["from_project"], mv["slot"], mv["to_project"], actor)
            return _move_view(db, mv["id"])
        if st == "queued":
            _set(db, mv["id"], "cancelled", f"cancelled by {actor} (queued at "
                 f"{mv['from_project']}: a release that lands later gives the slot back)")
            return _move_view(db, mv["id"])
        if st != "accepted":
            raise SlotPoolError(f"{mv['from_project']}'s coordinator has the order already: "
                                f"wait for its answer", "taken", 409)
        try:
            svc.control.cancel_action(mv["action_id"], actor, [])
        except Exception:                                        # noqa: BLE001
            raise SlotPoolError(f"{mv['from_project']}'s coordinator took the order a moment "
                                f"ago: wait for its answer", "taken", 409) from None
    _set(db, mv["id"], "cancelled", f"cancelled by {actor}")
    return _move_view(db, mv["id"])


def _move_view(db, mid: int) -> Optional[dict]:
    r = db.query_one("SELECT * FROM slot_moves WHERE id=?", (mid,))
    return {k: v for k, v in r.items() if k != "was"} if r else None


# a move does two settings revisions and a config save: off the request that reported it
RUN_INLINE = False
_MOVE_LOCK = threading.RLock()
STALE_APPLIED_S = 120          # an applied release whose move has not finished by then is redone


def _user_source(svc, source_id: str) -> bool:
    """The source heart-beats with a user's key (detail.user_key), or cannot be read."""
    try:
        for x in svc.control.sources([]):
            if str(x.get("source_id") or "") == source_id:
                return bool((x.get("detail") or {}).get("user_key"))
    except Exception:                                            # noqa: BLE001
        return True
    return False


def on_report(svc, a: dict, status: str, result: dict) -> None:
    """The control center's report hook: finish or refuse a move on its slot_release."""
    if a.get("kind") != "slot_release" or status in ("queued", "delivered"):
        return
    if status == "applied" and _user_source(svc, str(a.get("claimed_by") or "")):
        # v0.181.324: only an admin's coordinator releases a slot (a user's never gets the
        # order; one that answered anyway is taken as a failure, the slot stays)
        status = "failed"
    if RUN_INLINE:
        _finish(svc, a, status)
    else:
        threading.Thread(target=_finish, args=(svc, a, status), daemon=True,
                         name="slot-pool-move").start()


def _finish(svc, a: dict, status: str) -> None:
    with _MOVE_LOCK:
        db = svc.machines.db
        ensure(db)
        mv = db.query_one("SELECT * FROM slot_moves WHERE action_id=? AND state='releasing'",
                          (a.get("action_id") or "",)) if not a.get("move") else \
            db.query_one("SELECT * FROM slot_moves WHERE id=? AND state='releasing'", (a["move"],))
        if not mv and a.get("move"):
            return                               # cancelled or finished meanwhile
        if not mv:
            done = db.query_one("SELECT id FROM slot_moves WHERE action_id=? AND state='moved'",
                                (a.get("action_id") or "",))
            if status in ("applied", "failed") and not done:   # replaced here, released there
                p = a.get("payload")
                try:
                    p = json.loads(p) if isinstance(p, str) else (p or {})
                except ValueError:
                    p = {}
                _give_back(svc, str(a.get("project_id") or ""), str(p.get("slot") or ""),
                           str(p.get("to") or ""), "slot pool")
            return
        if status != "applied":
            v = {}
            try:
                v = svc.control.action_view(a.get("action_id") or "", with_log=False) or {}
            except Exception:                                    # noqa: BLE001
                pass
            _set(db, mv["id"], "refused" if status == "rejected" else "failed",
                 f"{mv['from_project']}'s coordinator: {v.get('status_detail') or status}")
            if status == "failed":   # it may have recorded the release before it failed
                _give_back(svc, mv["from_project"], mv["slot"], mv["to_project"], "slot pool")
            return
        try:
            _put_back(svc, mv)                   # it had started, and the router stopped
        except Exception as e:                                   # noqa: BLE001
            log.exception("slot %s: a move that stopped was not put back", mv["slot"])
            _set(db, mv["id"], "failed", f"it stopped half-way and could not be put back: {e}")
            _give_back(svc, mv["from_project"], mv["slot"], mv["to_project"], "slot pool")
            return
        m = svc.machines.get(mv["machine"])
        if not m or str(m.get("project") or "") != mv["from_project"]:
            _set(db, mv["id"], "failed", "the slot changed while it was being released")
            _give_back(svc, mv["from_project"], mv["slot"], mv["to_project"], "slot pool")
            return
        try:
            if mv["force"] and str(mv["detail"] or "").startswith(WAITS) \
                    and svc.control.coordinator_online(mv["from_project"]):
                # its coordinator came back while the move waited: it may use the slot again
                _set(db, mv["id"], "failed", f"{mv['from_project']}'s coordinator came back online while the "
                     "move waited for the slot's host: move the slot again, without force")
                return
            if _host_waits(svc, m, mv["to_project"], mv["id"]):
                return
            _move_now(svc, m, mv["to_project"], mv["actor"] or "slot pool", mv["id"],
                      force=bool(mv["force"]), released=bool(mv["action_id"]))
        except SlotPoolError:
            pass
        except Exception as e:                                   # noqa: BLE001
            log.exception("slot %s: move failed", mv["slot"])
            _set(db, mv["id"], "failed", f"{type(e).__name__}: {e}")


def install(svc) -> None:
    """Hook the slot pool into the control center (called once at router start)."""
    ensure(svc.machines.db)
    svc.control.add_report_hook(lambda a, status, result: on_report(svc, a, status, result))
    # v0.181.354 (D62, fix): a held slot key a passphrase change had to drop is recorded
    store = getattr(svc, "secret_store", None)
    if store is not None:
        store.on_slot_key_lost = lambda machine, sid, kh: on_slot_key_lost(svc, machine, sid, kh)


READY_KEYS = ("state", "detail", "ts", "step", "doctor")
SIGNIN_KEYS = ("account", "owner", "signin_id", "signed_out")     # v0.181.324, when present


def readiness(svc, project: str, slot: str, admin_only: bool = False) -> Optional[dict]:
    """The project's coordinator's reseed of the slot, from its heartbeat ({state, detail, ts,
    step, doctor}), or None (no reseed reported, or no fresh coordinator). v0.181.324: an
    admin's coordinator wins over a user's (a user's coordinator may report its own projects);
    `admin_only` reads admins' coordinators only (what confirms a sign-in or shows a desktop)."""
    if not project:
        return None
    best: dict = {}
    try:
        for x in svc.control.sources([project]):
            if x.get("kind") != "coordinator" or not x.get("fresh"):
                continue
            user = bool((x.get("detail") or {}).get("user_key"))
            if user and admin_only:
                continue
            r = (((x.get("detail") or {}).get("slot_pool") or {}).get(project) or {}).get(slot)
            if not (isinstance(r, dict) and r.get("state")):
                continue
            k = "user" if user else "admin"
            if k not in best or float(r.get("ts") or 0) > float(best[k].get("ts") or 0):
                best[k] = r
    except Exception:                                            # noqa: BLE001
        return None
    b = best.get("admin") or best.get("user")
    if not b:
        return None
    return {**{k: b.get(k) for k in READY_KEYS}, **{k: b[k] for k in SIGNIN_KEYS if k in b}}


def slot_use(svc, project: str, slot: str) -> str:
    """v0.181.337 (gap audit): "gate" (a gate holds the slot) or "bound" (a track is bound to
    it) from the project's fresh coordinators' heartbeats, else ""."""
    if not project:
        return ""
    got = ""
    try:
        for x in svc.control.sources([project]):
            if x.get("kind") != "coordinator" or not x.get("fresh"):
                continue
            u = (((x.get("detail") or {}).get("slot_use") or {}).get(project) or {}).get(slot)
            if u == "gate":
                return "gate"
            if u == "bound":
                got = "bound"
    except Exception:                                            # noqa: BLE001
        return ""
    return got


LIVE_TRACKS = ("planned", "running", "merging", "failed")


def slot_tracks(svc, project: str, slot: str) -> list:
    """v0.181.371 (plan 6): [{track, sprint}] of the project's live tracks bound to this slot
    (its Studio or its lane runs there), from its fresh coordinators. [] when nobody says so."""
    out: dict = {}
    if not project:
        return []
    try:
        for x in svc.control.sources([project]):
            if x.get("kind") != "coordinator" or not x.get("fresh"):
                continue
            st = ((x.get("detail") or {}).get("tracks") or {}).get(project) or {}
            for t in st.get("tracks") or []:
                if t.get("state") in LIVE_TRACKS and slot in (str(t.get("slot") or ""),
                                                              str(t.get("host") or "")):
                    out[str(t.get("name") or "?")[:80]] = str(t.get("current_sprint") or "")[:80]
    except Exception:                                            # noqa: BLE001
        return []
    return [{"track": k, "sprint": v} for k, v in sorted(out.items())]


def reseed_again(svc, name: str, actor: str, accept: bool = False) -> dict:
    """Check again (run the reseed and the doctor now) or Use anyway (the admin accepts the slot
    as it is): an order to the slot's current project's coordinator."""
    m = svc.machines.get(name)
    if not m:
        raise SlotPoolError(f"no machine {name!r}", "not_found", 404)
    if m["kind"] != "slot" or not m.get("slot") or not m.get("project"):
        raise SlotPoolError(f"{name} is not a Studio slot of a project")
    p = str(m["project"])
    if not svc.control.coordinator_online(p):
        raise SlotPoolError(f"{p}'s coordinator is offline", "offline", 409)
    m = sync(svc, m)
    if accept and pending(m):
        raise SlotPoolError(f"{m['slot']} needs {m.get('roblox_owner') or 'its owner'}'s Roblox "
                            "sign-in first: Use anyway cannot skip the account check",
                            "signin", 409)
    extra: dict = {}
    if not accept and not pending(m):
        _refresh_account(svc, m, actor)
    if not accept and pending(m):
        # the pending sign-in with the owner's Roblox user id as it is now (v0.181.324)
        own = str(m.get("roblox_owner") or "")
        extra = {"signin_id": m["signin_id"], "owner": own, "roblox_user": _owner_rid(svc, own)}
        from .secrets_api import slot_settings
        cur = slot_settings(svc, p, str(m["slot"])) or {}
        if cur.get("signin_id") == m["signin_id"] and \
                int(cur.get("roblox_user") or 0) != extra["roblox_user"]:
            svc.automation.put_slot(p, str(m["slot"]), {"roblox_user": extra["roblox_user"]},
                                    actor, note=f"slot {m['slot']}: {own}'s Roblox user id")
    act = svc.control.slot_action(actor, "slot_assigned", p,
                                  {"slot": str(m["slot"]), "accept" if accept else "retry": True,
                                   **extra},
                                  f"slot {m['slot']}: "
                                  + ("use it as it is" if accept else "reseed and check again"))
    svc.machines.event(name, "slot_reseed_" + ("accepted" if accept else "retried"), "", p)
    return {"action_id": act["action_id"], "state": "accepted" if accept else "retrying"}


def account_of(svc, m: dict) -> dict:
    """v0.181.371 (plan 8.2 step 7): the Roblox account this slot is recorded for: {recorded:
    the user id in its settings (0 = none, so nothing checks it), owner: the user it belongs to
    ("" = the first admin), owner_rid: that user's own id on Access -> Users (0 = none)}."""
    from . import owners as O
    from .secrets_api import slot_settings
    p = str(m.get("project") or "")
    cur = slot_settings(svc, p, str(m["slot"])) or {} if p else {}
    owner = str(m.get("roblox_owner") or "")
    if owner in ("", "(gone)"):
        owner = O.project_owner(svc, p) if p else ""
    try:
        rid = int(cur.get("roblox_user") or 0)
    except (TypeError, ValueError):
        rid = 0
    return {"recorded": rid, "owner": owner, "owner_rid": _owner_rid(svc, owner)}


def _refresh_account(svc, m: dict, actor: str) -> None:
    """Check again on a slot with a recorded account: its owner's Roblox user id as it is now."""
    a = account_of(svc, m)
    if a["recorded"] and a["owner_rid"] and a["owner_rid"] != a["recorded"]:
        svc.automation.put_slot(str(m["project"]), str(m["slot"]),
                                {"roblox_user": a["owner_rid"]}, actor,
                                note=f"slot {m['slot']}: {a['owner']}'s Roblox user id")


def account_text(slot: str, rid: int) -> str:
    return f"{slot} {rid}" if rid else f"{slot} no account"


_ACCOUNT_LOCK = threading.Lock()


def record_account(svc, name: str, rid, confirm: str, actor: str) -> dict:
    with _ACCOUNT_LOCK:                # two admins at once: the second one reads the first's record
        return _record_account(svc, name, rid, confirm, actor)


def _record_account(svc, name: str, rid, confirm: str, actor: str) -> dict:
    """v0.181.371: an admin says which Roblox account the slot's Studio is signed in to (never
    guessed). From then on every slot gate, every reseed and the hourly idle check compare it,
    and another account stops the slot until its owner signs in. rid 0 removes the record."""
    from .secrets_api import slot_settings
    m = svc.machines.get(name)
    if not m or m["kind"] != "slot" or not m.get("slot") or not m.get("project"):
        raise SlotPoolError(f"{name} is not a Studio slot of a project", "not_found", 404)
    m = sync(svc, m)
    p, slot = str(m["project"]), str(m["slot"])
    if isinstance(rid, bool) or not str(rid if rid is not None else "").strip().isdigit() \
            or len(str(rid).strip()) > 15:
        raise SlotPoolError("roblox_user is the Roblox account's user id (a number; 0 removes "
                            "the record)")
    rid = int(str(rid).strip())
    if pending(m):
        raise SlotPoolError(f"{slot} waits for {m.get('roblox_owner') or 'its owner'}'s Roblox "
                            "sign-in: its account is recorded by that", "signin", 409)
    if m.get("signin_id"):
        raise SlotPoolError(f"{slot}'s account was recorded when it changed users: change "
                            f"{m.get('roblox_owner') or 'the owner'}'s Roblox user id on Access "
                            "→ Users, then Check again", "signin", 409)
    if not slot_settings(svc, p, slot):
        raise SlotPoolError(f"{p}'s settings have no slot {slot}", "not_held", 409)
    acct = account_of(svc, m)
    if rid and acct["owner_rid"] and rid != acct["owner_rid"]:
        raise SlotPoolError(f"{acct['owner']}'s Roblox user id is {acct['owner_rid']} on Access "
                            "→ Users, and this slot is theirs: record that one, or correct it "
                            "there first", "other_account", 409)
    want = account_text(slot, rid)
    if str(confirm or "").strip() != want:
        raise SlotPoolError(f"type the confirm text exactly: {want}", "confirm", 409)
    svc.automation.put_slot(p, slot, {"roblox_user": rid, "signin_owner": acct["owner"]}
                            if rid else {}, actor,
                            remove=() if rid else ("roblox_user", "signin_owner"),
                            note=f"Access → Machines: slot {slot}: "
                            + (f"recorded for Roblox user {rid}" if rid
                               else "its Roblox account is not recorded any more"))
    if rid and acct["owner"]:
        svc.machines.db.execute("UPDATE machines SET roblox_owner=? WHERE name=?",
                                (acct["owner"], m["name"]))
    svc.machines.event(m["name"], "slot_account_recorded", "",
                       f"Roblox user {rid} ({acct['owner'] or 'admin'})" if rid else "removed")
    return account_of(svc, svc.machines.get(name) or m)


def state_of(svc, m: dict) -> dict:
    """The slot's pool state for Access → Machines: moving / refused / failed, or settled."""
    try:
        m = sync(svc, m)
    except Exception:                                            # noqa: BLE001
        pass
    mv = moves(svc.machines.db, m["name"], 1)
    last = settle(svc, dict(mv[0])) if mv else None
    if last and last["state"] == "releasing":
        st = "releasing"
    elif last and last["state"] in ("refused", "failed") and \
            last["from_project"] == str(m.get("project") or ""):
        st = last["state"]
    else:
        st = "assigned" if m.get("project") else "free"
    # v0.181.337 (gap audit, D22): the owners a move is between, and what uses the slot now
    owner = to_owner = ""
    try:
        from . import owners as O
        owner = O.project_owner(svc, str(m.get("project") or "")) if m.get("project") else ""
        if last and last.get("to_project"):
            to_owner = O.project_owner(svc, str(last["to_project"]))
    except Exception:                                            # noqa: BLE001
        pass
    try:
        acct = account_of(svc, m)
    except Exception:                                            # noqa: BLE001
        acct = None
    return {"state": st, "last_move": last, "owner": owner, "to_owner": to_owner,
            "account": acct,
            "use": slot_use(svc, str(m.get("project") or ""), str(m["slot"])),
            "tracks": slot_tracks(svc, str(m.get("project") or ""), str(m["slot"])),
            "signin": ({"owner": str(m.get("roblox_owner") or ""), "pending": True}
                       if pending(m) else None),
            "ready": readiness(svc, str(m.get("project") or ""), str(m["slot"])),
            "confirm": None if not last else confirm_text(
                str(m["slot"]), str(m.get("project") or "-"), last["to_project"])}


def signins(svc, projects: list, full: bool = True) -> list:
    """The slots whose sign-in is pending (v0.181.324, from the router's own row), for the Inbox
    of whoever sees their project (`projects`: the session's list, empty = every project): the
    slot, its project, the owner who signs in, the state an admin's coordinator reports, and
    the desktop link once that coordinator signed the slot out for this sign-in."""
    from .machines import _vnc_view
    from .secrets_api import slot_settings
    out = []
    for m in svc.machines.list():
        p = str(m.get("project") or "")
        if m.get("kind") != "slot" or not m.get("slot") or not p:
            continue
        if projects and p not in projects:
            continue
        m = sync(svc, m)
        r = readiness(svc, p, str(m["slot"]), admin_only=True) or {}
        # v0.181.371: the slot was not moved, but its recorded account is not the one signed in
        wrong = not pending(m) and bool(r.get("account")) and r.get("state") == "needs_signin"
        if not pending(m) and not wrong:
            continue
        mine = wrong or r.get("signin_id") == m["signin_id"]
        out_ok = wrong or (mine and r.get("signed_out") == m["signin_id"])
        vnc = {"url": "", "password": False}
        if out_ok:
            try:
                vnc = _vnc_view(svc, m, slot_settings(svc, p, str(m["slot"])) or {})
            except Exception:                                    # noqa: BLE001
                pass
        detail = (str(r.get("detail") or "") if mine else
                  "waiting for the project's coordinator to sign the slot out")
        win = str(m.get("os") or "") == "windows"
        if not full:                  # a user sees the state, never host output or other ids
            detail = {"needs_signin": ("sign in to the slot by Remote Desktop as its Studio "
                                       "account (its password: My account → My slots), sign in "
                                       "to Roblox in Studio with your own account, then Check "
                                       "again") if win else
                                      "sign in to Roblox with your own account on the slot "
                                      "desktop, then Check again",
                      "error": "the slot could not be made ready: an admin looks at it on "
                               "Access → Machines"}.get(str(r.get("state") or "") if mine else "",
                                                        "signing the slot out first")
        out.append({"name": m["name"], "slot": m["slot"], "project": p,
                    "owner": str(m.get("roblox_owner") or (r.get("owner") if wrong else "") or ""),
                    "wrong_account": wrong,
                    "state": (r.get("state") if mine else "waiting") or "waiting",
                    "signed_out": out_ok, "detail": detail[:500],
                    "ts": r.get("ts") if mine else None,
                    "doctor": list(r.get("doctor") or [])[-12:] if mine and full else [],
                    "desktop": vnc.get("url") or "", "password": bool(vnc.get("password")),
                    # v0.181.348 (D61): a Windows slot is reached by Remote Desktop as its
                    # Studio account; its password is on My account / Access → Machines only
                    "rdp": (str(vnc.get("rdp") or "") if win and out_ok else ""),
                    "windows": win,
                    "password_missing": bool(vnc.get("required")) and not vnc.get("password")})
    return out


def view(svc) -> dict:
    """Every slot with its project, pool state and the projects it may move to."""
    rows = [m for m in svc.machines.list() if m["kind"] == "slot"]
    projects = _projects(svc)
    owners = {}
    try:                                   # v0.181.337: Assign to names each project's owner
        from . import owners as O
        owners = {p: O.project_owner(svc, p) for p in projects}
    except Exception:                                            # noqa: BLE001
        pass
    return {"projects": projects, "owners": owners,
            "slots": [{"name": m["name"], "slot": m["slot"], "project": m["project"],
                       "host": m.get("host") or "", **state_of(svc, m)} for m in rows]}



# ----------------------------------------------------------------------------- HTTP (admin)

from fastapi import APIRouter, Request                           # noqa: E402
from fastapi.responses import JSONResponse                       # noqa: E402

router = APIRouter()
A = "/admin/api/machines"


def _err(e: SlotPoolError) -> JSONResponse:
    return JSONResponse({"error": {"message": str(e), "code": e.code}}, status_code=e.status,
                        headers={"Cache-Control": "no-store"})


async def _body(request: Request) -> dict:
    try:
        b = await request.json()
    except Exception:                                            # noqa: BLE001
        raise SlotPoolError("the body must be JSON")
    if not isinstance(b, dict):
        raise SlotPoolError("the body must be a JSON object")
    return b


def _actor() -> str:
    from . import client_auth
    return str(client_auth.current().get("client_id") or "anonymous")


@router.get("/admin/api/slot-pool")
async def slot_pool_view(request: Request):
    """Every slot, its project and pool state, and the projects it may move to."""
    return JSONResponse(view(request.app.state.services), headers={"Cache-Control": "no-store"})


@router.post(A + "/{name}/assign")
async def assign_slot(request: Request, name: str):
    """{project, force?: bool, confirm?: "<slot> <from> <to>[ NOT CHECKED]"}: move the slot to
    the project (Access → Machines → Assign to; plan 8.2). A forced move is refused while the
    slot's host says it is in use (assign/ask)."""
    from .automation_store import StoreError
    svc = request.app.state.services
    try:
        b = await _body(request)
        from starlette.concurrency import run_in_threadpool
        out = await run_in_threadpool(assign, svc, name, str(b.get("project") or ""), _actor(),
                                      force=b.get("force") is True,
                                      confirm=str(b.get("confirm") or ""))
    except SlotPoolError as e:
        return _err(e)
    except StoreError as e:
        return _err(SlotPoolError(str(e), getattr(e, "code", "invalid"),
                                  getattr(e, "status", 400)))
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


@router.post(A + "/{name}/roblox-account")
async def record_slot_account(request: Request, name: str):
    """{roblox_user: <user id, 0 = none>, confirm: "<slot> <user id>"}: which Roblox account the
    slot's Studio is signed in to (v0.181.371)."""
    from starlette.concurrency import run_in_threadpool
    from .automation_store import StoreError
    svc = request.app.state.services
    try:
        b = await _body(request)
        out = await run_in_threadpool(record_account, svc, name, b.get("roblox_user"),
                                      str(b.get("confirm") or ""), _actor())
    except SlotPoolError as e:
        return _err(e)
    except StoreError as e:
        return _err(SlotPoolError(str(e), getattr(e, "code", "invalid"),
                                  getattr(e, "status", 400)))
    return JSONResponse({"account": out}, headers={"Cache-Control": "no-store"})


def _asked(svc, name: str, to_project: str, host: dict) -> JSONResponse:
    m = svc.machines.get(name) or {}
    return JSONResponse({**host, "confirm": force_text(svc, m, to_project, host)
                         if m.get("slot") and to_project else None},
                        headers={"Cache-Control": "no-store"})


@router.post(A + "/{name}/assign/ask")
async def ask_slot_host(request: Request, name: str):
    """{project}: ask the slot's host whether it is in use, before a forced move to `project`.
    {state: asking | idle | busy | unknown, why, confirm}; the answer comes with GET."""
    from starlette.concurrency import run_in_threadpool
    svc = request.app.state.services
    try:
        to = str((await _body(request)).get("project") or "")
        host = await run_in_threadpool(ask_host, svc, name, to, _actor())
    except SlotPoolError as e:
        return _err(e)
    return _asked(svc, name, to, host)


@router.get(A + "/{name}/assign/ask")
async def slot_host_answer(request: Request, name: str, project: str = ""):
    svc = request.app.state.services
    return _asked(svc, name, project, host_state(svc, name))


@router.post(A + "/{name}/assign/cancel")
async def cancel_assign(request: Request, name: str):
    from starlette.concurrency import run_in_threadpool
    try:                              # may wait for a move that is being finished
        return JSONResponse({"move": await run_in_threadpool(cancel, request.app.state.services, name, _actor())},
                            headers={"Cache-Control": "no-store"})
    except SlotPoolError as e:
        return _err(e)


CHECKS_PER_MINUTE = 3


@router.post("/control/api/slots/{name}/check")
async def check_slot(request: Request, name: str):
    """Check again from the Inbox (v0.181.324): whoever may act on the slot's project (its
    owner, an admin) runs the reseed and the slot doctor again; a control-center session with
    its CSRF header, like every control-center write."""
    from .control_api import ControlError, _err as _cerr, _op
    try:
        s = _op(request, mutate=True)
        svc = request.app.state.services
        m = svc.machines.get(name)
        p = str((m or {}).get("project") or "")
        if not m or m.get("kind") != "slot" or not p or \
                (s["projects"] and p not in s["projects"]):
            raise ControlError(f"no slot {name!r} of your projects", "not_found", 404)
        if not {"operator", "admin"} & set(s.get("scopes") or []):
            raise ControlError("Check again needs an operator session", "forbidden", 403)
        if "admin" not in (s.get("scopes") or []) and not pending(sync(svc, m)):
            raise ControlError("this slot needs no sign-in now (an admin runs its other checks "
                               "on Access → Machines)", "no_signin", 409)
        from .rate_limit import allow
        if not allow("slot_check", f"{s.get('actor') or 'control'}|{name}", CHECKS_PER_MINUTE):
            # v0.181.339: each Check again runs the reseed and the slot doctor
            raise ControlError("Check again ran for this slot several times in the last minute: "
                               "wait a moment", "rate_limited", 429)
        try:
            out = reseed_again(svc, name, str(s.get("actor") or "control"), accept=False)
        except SlotPoolError as e:
            raise ControlError(str(e), e.code, e.status) from None
    except ControlError as e:
        return _cerr(e)
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


# ------------------------------------------------------- the Studio password (v0.181.348, D61)

def _studio_slot(svc, project: str, slot: str) -> dict:
    for m in svc.machines.list():
        if m.get("kind") == "slot" and str(m.get("project") or "") == project and \
                str(m.get("slot") or "") == slot:
            return m
    raise SlotPoolError(f"no slot {slot!r} of {project!r}", "not_found", 404)


def _studio_caller(svc, cur: dict, project: str) -> None:
    """v0.181.354 (C-9): only the key of an admin's coordinator of `project` stages or confirms
    a Studio password or a slot key: the key a fresh coordinator of the project that declares
    studio_reset heart-beats with, or an orchestration key limited to the project (its own
    `[foundry] key`). Not any admin's key for every project, never a user's."""
    from .project_limits import allowed, owner_limited
    try:
        limited = owner_limited(svc, cur)
    except Exception:                                            # noqa: BLE001
        limited = True                    # cannot tell whose key this is: refused
    if limited:
        raise SlotPoolError("a user's key never sets a slot's Studio password", "forbidden", 403)
    if not project or not allowed(svc, project, cur):
        raise SlotPoolError(f"this key may not act on project {project!r}", "forbidden", 403)
    fresh = [x for x in svc.control.sources([project])
             if x.get("kind") == "coordinator" and x.get("fresh")
             and not (x.get("detail") or {}).get("user_key")
             and STUDIO_RESET_FEATURE in ((x.get("detail") or {}).get("features") or [])]
    if not fresh:
        raise SlotPoolError(f"no coordinator of {project} online resets Studio accounts "
                            "(v0.181.348 or newer)", "forbidden", 403)
    cid = str((cur or {}).get("client_id") or "")
    mine = bool(cid) and cid in {str(x.get("client_id") or "") for x in fresh}
    if not mine and project not in [str(p) for p in ((cur or {}).get("projects") or [])]:
        raise SlotPoolError(f"only the key of {project}'s coordinator (the one it heart-beats "
                            f"with, or a key limited to {project}) sets a slot's Studio "
                            "password", "forbidden", 403)


def _reset_due(svc, m: dict, project: str, slot: str, sid: str) -> bool:
    """v0.181.354 (C-9): a Studio password is staged only while the slot's reset is due: its
    sign-in pending, or (a confirmed sign-in found on another Roblox account, reset again) an
    admin's coordinator of the project reporting this sign-in's slot not ready."""
    if pending(m):
        return True
    r = readiness(svc, project, slot, admin_only=True) or {}
    return r.get("signin_id") == sid and str(r.get("state") or "") not in ("", "ready")


def _held_slot_key(svc, m: dict, sid: str) -> str:
    """v0.181.354 (D62, contract 1): the slot key held for the machine's sign-in `sid`, while
    it is still the slot key's current value and the key is enabled ("" = none). A held value
    the key no longer has (a new code, a rotation) is dropped, and (v0.181.354 fix) so is one
    of a sign-in already confirmed or one the slot's sign-in moved on from."""
    held = svc.secret_store.slot_key_held(m["name"])
    if held and str(held.get("signin_id") or "") != sid:
        _drop_held_key(svc, m["name"], str(held.get("signin_id") or ""),
                       "the slot's sign-in moved on")
        return ""
    if held and str(m.get("signin_ok") or "") == sid:
        _drop_held_key(svc, m["name"], sid, "the slot's sign-in was confirmed (its reset and "
                                            "settings pull passed)")
        return ""
    d = svc.secret_store.slot_key_delivery(m["name"], sid)
    if not d:
        return ""
    key = next((c for c in svc.config_store.config.clients or [] if c.name == m["name"]), None)
    if key is None or str(getattr(key, "key_hash", "") or "") != str(d.get("key_hash") or "") \
            or getattr(key, "key", None):
        svc.secret_store.drop_slot_key(m["name"], sid)
        svc.machines.event(m["name"], "slot_key_dropped", "",
                           "the slot key changed since the move (a new code or a rotation)")
        return ""
    return str(d["value"]) if key.enabled else ""


def studio_password_report(svc, cur: dict, b: dict, key_transport_ok: bool = True) -> dict:
    """The coordinator's {project, slot, signin_id, attempt, password} (stage), {project,
    slot, signin_id, attempt, account, confirm: true} (the slot set it) or {project, slot,
    signin_id, attempt, slot_key_confirm: true} (the slot wrote its new slot key, v0.181.354).
    Only the key of an admin's coordinator of the project (_studio_caller, C-9), while a
    coordinator of the project that declares studio_reset is online, for a Windows slot (the
    machine row's os, C-12) of the project whose current sign-in is `signin_id`; a stage only
    while its reset is due (pending, or confirmed and found signed in to another Roblox
    account: reset again, and pending again here once the slot set the new password, so the
    owner is told). A stage is answered with the slot key held for that sign-in (`slot_key`,
    contract 1) until it is confirmed. v0.181.354 (fix): `slot_key_missing` (why) when the
    move's new key never reached the store or the key is off; `slot_key_withheld: "http"` in
    place of the key when `key_transport_ok` is False (see _key_transport_ok)."""
    from .secret_store import SecretStoreError
    project, slot = str(b.get("project") or ""), str(b.get("slot") or "")
    _studio_caller(svc, cur, project)
    m = _studio_slot(svc, project, slot)
    if str(m.get("os") or "") != "windows":
        raise SlotPoolError(f"{slot} is not a Windows slot", "not_windows", 409)
    sid = str(b.get("signin_id") or "")
    attempt = str(b.get("attempt") or "")
    if b.get("slot_key_confirm") is True:
        # v0.181.354 (D62, contract 1): the slot wrote its new key: the held value goes
        if not sid or sid != str(m.get("signin_id") or ""):
            raise SlotPoolError(f"{slot}'s sign-in is not {sid!r} any more", "stale", 409)
        if not svc.secret_store.drop_slot_key(m["name"], sid):
            raise SlotPoolError(f"no slot key is held for {slot}'s sign-in", "no_delivery", 409)
        svc.machines.event(m["name"], "slot_key_delivered", "",
                           f"for {m.get('roblox_owner') or '?'} (attempt {attempt[:32]})")
        return {"ok": True, "state": "delivered"}
    if not sid or sid != str(m.get("signin_id") or "") or not str(m.get("roblox_owner") or ""):
        raise SlotPoolError(f"{slot} has no sign-in {sid!r}", "no_signin", 409)
    try:
        if b.get("confirm") is True:
            ok = svc.secret_store.confirm_studio_password(m["name"], attempt,
                                                          str(b.get("account") or ""),
                                                          signin_id=sid)
            if not ok:
                raise SlotPoolError("no such staged password (a later attempt or sign-in "
                                    "replaced it)", "stale", 409)
            if ok == "set":
                svc.machines.event(m["name"], "studio_password_set", "",
                                   f"{b.get('account')} for {m.get('roblox_owner') or '?'}")
                if not pending(m):
                    # a confirmed sign-in reset again (Studio was signed in to another Roblox
                    # account), now that the slot set the new password: the owner signs in
                    # again with it (the Inbox item comes back)
                    svc.machines.db.execute("UPDATE machines SET signin_ok='' WHERE name=? AND "
                                            "signin_id=?", (m["name"], sid))
                    svc.machines.event(m["name"], "slot_signin_again", "",
                                       f"{m.get('roblox_owner') or '?'}: the Studio account was "
                                       "reset again")
            return {"ok": True, "state": "current"}
        if not _reset_due(svc, m, project, slot, sid):
            raise SlotPoolError(f"{slot} has no reset due (its sign-in is confirmed and its "
                                "coordinator reports it ready)", "not_due", 409)
        svc.secret_store.stage_studio_password(m["name"], attempt, b.get("password"),
                                               str(m.get("roblox_owner") or ""), sid)
        out = {"ok": True, "state": "pending"}
        # v0.181.354 (fix): a move whose new key the slot can never take says so (the
        # coordinator then stops before its reset changes anything)
        lost = key_missing(svc, m, sid)
        key = "" if lost else _held_slot_key(svc, m, sid)
        if not lost and not key:
            held = svc.secret_store.slot_key_held(m["name"])
            if held and str(held.get("signin_id") or "") == sid:
                lost = "the slot key is turned off (revoked)"
        if lost:
            out["slot_key_missing"] = lost
        elif key and not key_transport_ok:
            # v0.181.354 (fix): never a key in clear on the LAN; the delivery waits
            out["slot_key_withheld"] = "http"
            svc.machines.event(m["name"], "slot_key_withheld", "",
                               "the stage came over http: the slot key is sent only over "
                               "https, with secrets.allow_http, or to a loopback caller")
        elif key:
            out["slot_key"] = key
        key = ""
    except SecretStoreError as e:
        raise SlotPoolError(str(e), e.code, e.status) from None
    return out


def studio_password_view(svc, m: dict, actor: str, reveal: bool,
                         pending_too: bool = True) -> dict:
    """The facts of the slot's current Studio password, and (reveal, an admin's POST) the
    value, and a pending one's (a reset whose end the coordinator never heard: it may be the
    account's real password), each reveal an event naming who (never the value).
    v0.181.354 (C-7): `pending_too` False (the owner's My account) opens the current one only."""
    from .secret_store import SecretStoreError
    meta = svc.secret_store.studio_password_meta(m["name"]) or {}
    out = {"set": bool(meta.get("set")), "account": meta.get("account") or "",
           "owner": meta.get("owner") or "", "set_at": meta.get("set_at"),
           "pending": bool(meta.get("pending")),
           "current_signin": str(meta.get("signin_id") or "") == str(m.get("signin_id") or "")}
    if reveal and (out["set"] or (out["pending"] and pending_too)):
        try:
            if out["set"]:
                out["password"] = svc.secret_store.studio_password(m["name"]) or ""
            if out["pending"] and pending_too:
                out["pending_password"] = svc.secret_store.studio_password(
                    m["name"], "pending") or ""
        except SecretStoreError as e:
            raise SlotPoolError(str(e), e.code, e.status) from None
        svc.machines.event(m["name"], "studio_password_shown", "", f"to {actor}")
    return out


def _key_transport_ok(request: Request) -> bool:
    """v0.181.354 (D62, fix): may a slot key go out in this answer? As the lanes-key route
    (machines.slot_lanes_key) hands out keys: over https, or with secrets.allow_http; and to a
    loopback caller (the coordinator on the router's own PC: nothing on the LAN sees it). The
    socket's own peer decides, or what a trusted proxy says (proxy_trust.py)."""
    t = transport_facts(request)
    if t["scheme"] == "https":
        return True
    try:
        if request.app.state.services.config_store.config.secrets.allow_http:
            return True
    except Exception:                                            # noqa: BLE001
        return False
    return t["loopback"]


def transport_facts(request) -> dict:
    """v0.181.354 (fix R354-3): {scheme: https|http, loopback: bool} of a request as the socket
    shows it, or as a trusted proxy says (proxy_trust.py; never loopback through one): the rule
    of _key_transport_ok, kept on a coordinator's source by its heartbeat route."""
    import ipaddress
    from .users import peer
    try:
        loop = ipaddress.ip_address(peer(request).split("%")[0]).is_loopback
    except ValueError:
        loop = False
    # a proxy on this machine is loopback, the caller behind it is not
    return {"scheme": proxy_trust.scheme_of(request),
            "loopback": bool(loop) and not proxy_trust.via_proxy(request)}


def key_transport_refusal(svc, project: str, fresh: list) -> str:
    """v0.181.354 (fix R354-3): why a Windows slot's move to another user into `project` would
    leave the slot without a key ("" = it would not): the move gives the slot key a new value
    at once (the old one stops), and the stage hands it only to a coordinator that called over
    https, from loopback, or while secrets.allow_http is on (_key_transport_ok). So every
    fresh coordinator of `project` (`fresh`, admins' keys) must have heart-beaten that way."""
    try:
        sec = svc.config_store.config.secrets
        if sec.allow_http:
            return ""
    except Exception:                                            # noqa: BLE001
        sec = None
    http, unknown = [], []
    for x in fresh:
        t = (x.get("detail") or {}).get("transport")
        sid = str(x.get("source_id") or "?")[:80]
        if not isinstance(t, dict):
            unknown.append(sid)
        elif t.get("scheme") != "https" and t.get("loopback") is not True:
            http.append(sid)
    if not http and not unknown:
        return ""
    try:
        from .proxy_trust import public_url
        pub = public_url(svc.config_store.config)
        where = (f"the router's HTTPS address (its HTTPS port {int(sec.https_port)})"
                 if sec is not None and sec.https_enabled else pub or
                 "the router's HTTPS address (turn the HTTPS listener on first, Access → Secrets)")
    except Exception:                                            # noqa: BLE001
        where = "the router's HTTPS address"
    who = "; ".join(
        ([f"{', '.join(http)} reach{'es' if len(http) == 1 else ''} the router over plain http"]
         if http else [])
        + ([f"{', '.join(unknown)} " + ("has not said yet how it reaches the router (wait for "
                                         "its next heartbeat)" if len(unknown) == 1 else
                                         "have not said yet how they reach the router (wait "
                                         "for their next heartbeats)")] if unknown else []))
    return (f"{project}'s coordinator ({who}), and this router sends a slot key only over "
            "https, to a loopback caller or with http allowed for secrets: the move would stop "
            "the slot's old key and its new one could never reach the slot. Point that "
            f"coordinator at {where}, or allow http on Access → Secrets, then Assign to again")


@router.post("/v1/foundry/control/studio-password")
async def studio_password_route(request: Request):
    from . import client_auth
    from starlette.concurrency import run_in_threadpool
    try:
        b = await _body(request)
        out = await run_in_threadpool(studio_password_report, request.app.state.services,
                                      client_auth.current(), b, _key_transport_ok(request))
    except SlotPoolError as e:
        return _err(e)
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


def _studio_password_admin(request: Request, name: str, reveal: bool, cur: dict):
    svc = request.app.state.services
    m = svc.machines.get(name)
    try:
        from .client_auth import limited_admin
        if "admin" not in ((cur or {}).get("scopes") or []) or limited_admin(cur):
            # whatever the router's admin protection: only an admin's session or admin key
            # (never a slot key, a lane key or an open /admin) sees the password, and since
            # v0.181.351 (C-8) its facts too (the account, the owner, when it was set)
            raise SlotPoolError(("the Studio password needs" if reveal else
                                 "the Studio password's facts need")
                                + " an admin's sign-in or an admin-scoped key"
                                + (" that is not limited to projects" if limited_admin(cur) else ""),
                                "forbidden", 403)
        if not m or m.get("kind") != "slot":
            raise SlotPoolError(f"no slot {name!r}", "not_found", 404)
        out = studio_password_view(svc, m, _actor(), reveal)
    except SlotPoolError as e:
        return _err(e)
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


@router.get(A + "/{name}/studio-password")
async def studio_password_facts(request: Request, name: str):
    """An admin's Access → Machines: the Windows slot's Studio account, never its password
    (v0.181.348, D61)."""
    from starlette.concurrency import run_in_threadpool
    from . import client_auth
    return await run_in_threadpool(_studio_password_admin, request, name, False,
                                   client_auth.current())


@router.post(A + "/{name}/studio-password")
async def studio_password_admin(request: Request, name: str):
    """An admin's Access → Machines: the Studio account's password (a POST: each showing is
    an event naming who)."""
    from starlette.concurrency import run_in_threadpool
    from . import client_auth
    return await run_in_threadpool(_studio_password_admin, request, name, True,
                                   client_auth.current())


@router.post(A + "/{name}/reseed")
async def reseed_slot(request: Request, name: str):
    """{"accept": true} = Use anyway; otherwise Check again (admin only; v0.181.308)."""
    try:
        b = await _body(request)
        out = reseed_again(request.app.state.services, name, _actor(),
                           accept=b.get("accept") is True)
    except SlotPoolError as e:
        return _err(e)
    return JSONResponse(out, headers={"Cache-Control": "no-store"})
