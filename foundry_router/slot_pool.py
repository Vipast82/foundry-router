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
   TEST place) and the slot doctor follow (`foundry-slot.sh reseed`, a later release).

A refusal leaves the slot where it was, with A's reason on the move. A slot that A's settings do
not hold (never configured, or already removed) moves at once.

**Force (D22).** With A's coordinator offline, an admin may move the slot without A's release
after typing the confirm text `<slot> <A> <B>`. A's coordinator learns of it at its next config
pull; a sprint that still thinks it holds the slot fails as tooling, never as a pass.

Moving to another user's project (sign-out, the doctor's account check, the sign-in Inbox item)
comes with users (phase 4).
"""
from __future__ import annotations

import json
import logging
import threading
import time
from typing import Optional

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS slot_moves (
    id INTEGER PRIMARY KEY AUTOINCREMENT, machine TEXT NOT NULL, slot TEXT NOT NULL,
    from_project TEXT NOT NULL DEFAULT '', to_project TEXT NOT NULL,
    state TEXT NOT NULL, action_id TEXT NOT NULL DEFAULT '', actor TEXT NOT NULL DEFAULT '',
    force INTEGER NOT NULL DEFAULT 0, detail TEXT NOT NULL DEFAULT '',
    created_ts REAL NOT NULL, updated_ts REAL NOT NULL)
"""
OPEN = ("releasing",)
STATES = ("releasing", "moved", "refused", "failed", "cancelled")
# the game's own fields in a slot's settings: dropped on a move and derived again for the new
# project (machines.derived_slot and the new project's [roblox] ids)
GAME_FIELDS = ("repo", "au_push_url", "game_push_url", "place_id", "universe_id",
               "rojo_never_place_ids", "secrets")


class SlotPoolError(Exception):
    def __init__(self, message: str, code: str = "invalid", status: int = 400):
        super().__init__(message)
        self.code = code
        self.status = status


def ensure(db) -> None:
    db.execute(SCHEMA)


def _now() -> float:
    return time.time()


def moves(db, machine: str = "", limit: int = 20) -> list[dict]:
    ensure(db)
    if machine:
        return db.query("SELECT * FROM slot_moves WHERE machine=? ORDER BY id DESC LIMIT ?",
                        (machine, max(1, min(int(limit), 200))))
    return db.query("SELECT * FROM slot_moves ORDER BY id DESC LIMIT ?",
                    (max(1, min(int(limit), 200)),))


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
    return dict(s.get("roblox") or s.get("animaluprising") or {})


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
    return out


def narrow_keys(svc, m: dict, to_project: str, actor: str) -> list[str]:
    """Point the slot's own keys (its secrets key and its lane keys) at the new project only:
    the slot can no longer read the old project's secrets. Returns the key names changed."""
    from . import lane_keys
    slot = str(m["slot"])
    try:
        lanes = set(lane_keys.key_names(slot))
    except Exception:                                            # noqa: BLE001
        lanes = set()
    changed: list[str] = []

    def mutate(raw):
        for c in raw.get("clients") or []:
            n = c.get("name")
            mine = n == m["name"] or (n in lanes and list(c.get("slots") or []) == [slot])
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
    old = slot_settings(svc, a, slot) if a else {}
    new = settings_for(svc, m, old, to_project)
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
                svc.automation.put_slot(a, slot, old, actor, note=note + ": undone")
            except Exception:                                    # noqa: BLE001
                log.exception("slot %s: could not put the settings back on %s", slot, a)
        _set(svc.machines.db, mid, "failed", f"{to_project}'s settings refused the slot: {e}")
        if released:
            _give_back(svc, a, slot, to_project, actor)
        raise SlotPoolError(f"{to_project}'s settings refused the slot: {e}", "invalid", 422)
    notes = []
    try:
        svc.machines.db.execute("UPDATE machines SET project=? WHERE name=?",
                                (to_project, m["name"]))
        svc.machines.set_meta(m["name"], projects=[to_project])
    except Exception as e:                                       # noqa: BLE001
        notes.append(f"the machine row still names {a}: {e}")
    keys: list[str] = []
    try:
        keys = narrow_keys(svc, m, to_project, actor)
    except Exception as e:                                       # noqa: BLE001
        log.exception("slot %s: keys not narrowed", slot)
        notes.append(f"its keys were NOT narrowed to {to_project} (Access → Clients & Keys): {e}")
    try:
        svc.machines.event(m["name"], "slot_moved", "", f"{a or '-'} -> {to_project} ({how})")
    except Exception:                                            # noqa: BLE001
        log.exception("slot %s: move event not written", slot)
    try:
        # reseed: B's coordinator gets the slot ready for its game (v0.181.308)
        svc.control.slot_action(actor, "slot_assigned", to_project,
                                {"slot": slot, "from": a, "reseed": True},
                                f"slot {slot} is now {to_project}'s (from {a or 'no project'})")
    except Exception:                                            # noqa: BLE001
        log.exception("slot %s: slot_assigned for %s not queued", slot, to_project)
    detail = "; ".join([f"moved to {to_project}"]
                       + ([f"keys narrowed: {', '.join(keys)}"] if keys else [])
                       + (["forced (the old coordinator was offline)"] if force else [])
                       + notes)
    _set(svc.machines.db, mid, "moved", detail)
    return {"state": "moved", "detail": detail, "settings": new, "keys": keys}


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


def settle(svc, mv: Optional[dict]) -> Optional[dict]:
    """End a `releasing` move whose order ended without an `applied` (expired before anyone
    took it, cancelled, or refused) — the report hook is not called on expiry. Returns the
    move as it is now."""
    if not mv or mv.get("state") != "releasing" or not mv.get("action_id"):
        return mv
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


def assign(svc, name: str, to_project: str, actor: str, force: bool = False,
           confirm: str = "") -> dict:
    """Start moving the slot machine `name` to `to_project`."""
    db = svc.machines.db
    ensure(db)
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
    if to_project == a:
        return {"state": "unchanged", "detail": f"{slot} is already {a}'s", "move": None}
    from .secrets_api import slot_settings
    held = bool(a and slot_settings(svc, a, slot))
    if force:
        want = confirm_text(slot, a or "-", to_project)
        if str(confirm or "").strip() != want:
            raise SlotPoolError(f"type the confirm text exactly: {want}", "confirm", 409)
        if held and svc.control.coordinator_online(a):
            raise SlotPoolError(f"{a}'s coordinator is online: move the slot without force, so "
                                f"it releases the slot itself", "online", 409)
        if held and _main_slot(svc, a) == slot:
            raise SlotPoolError(f"{slot} is {a}'s [studio] main_slot: point main_slot elsewhere "
                                f"first", "main_slot", 409)
    mv = settle(svc, open_move(db, name))
    if mv and mv["state"] == "releasing":
        st = ""
        if mv.get("action_id"):
            st = str((svc.control.action_view(mv["action_id"], with_log=False) or {})
                     .get("status") or "")
        if not force or st not in ("", "accepted", "claimed"):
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
        _set(db, mv["id"], "cancelled", f"replaced by a forced move ({actor})")
    if held and not force:
        old = _old_coordinators(svc, a)
        if old:
            raise SlotPoolError(f"{a}'s coordinator ({', '.join(old)}) is older than "
                                f"v0.181.307 and cannot release a slot: upgrade it, or stop it "
                                f"and use Force move", "old_coordinator", 409)
    now = _now()
    mid = db.execute("INSERT INTO slot_moves (machine, slot, from_project, to_project, state, "
                     "actor, force, created_ts, updated_ts) VALUES (?,?,?,?,?,?,?,?,?)",
                     (name, slot, a, to_project, "releasing", actor[:80], int(bool(force)),
                      now, now))
    if not held or force:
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
    """Give up an open move while its release order is not yet taken. Once A's coordinator
    has the order, the move waits for its answer (A may already be unbinding tracks)."""
    db = svc.machines.db
    mv = settle(svc, open_move(db, name))
    if not mv or mv["state"] != "releasing":
        raise SlotPoolError(f"{name} has no move in progress", "not_found", 404)
    if mv["action_id"]:
        st = str((svc.control.action_view(mv["action_id"], with_log=False) or {})
                 .get("status") or "")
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
    return dict(r) if r else None


# a move does two settings revisions and a config save: off the request that reported it
RUN_INLINE = False
_MOVE_LOCK = threading.Lock()
STALE_APPLIED_S = 120          # an applied release whose move has not finished by then is redone


def on_report(svc, a: dict, status: str, result: dict) -> None:
    """The control center's report hook: finish or refuse a move on its slot_release."""
    if a.get("kind") != "slot_release" or status in ("queued", "delivered"):
        return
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
                          (a.get("action_id") or "",))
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
        m = svc.machines.get(mv["machine"])
        if not m or str(m.get("project") or "") != mv["from_project"]:
            _set(db, mv["id"], "failed", "the slot changed while it was being released")
            _give_back(svc, mv["from_project"], mv["slot"], mv["to_project"], "slot pool")
            return
        try:
            _move_now(svc, m, mv["to_project"], mv["actor"] or "slot pool", mv["id"],
                      force=False, released=True)
        except SlotPoolError:
            pass
        except Exception as e:                                   # noqa: BLE001
            log.exception("slot %s: move failed", mv["slot"])
            _set(db, mv["id"], "failed", f"{type(e).__name__}: {e}")


def install(svc) -> None:
    """Hook the slot pool into the control center (called once at router start)."""
    ensure(svc.machines.db)
    svc.control.add_report_hook(lambda a, status, result: on_report(svc, a, status, result))


def readiness(svc, project: str, slot: str) -> Optional[dict]:
    """The project's coordinator's reseed of the slot, from its heartbeat ({state, detail, ts,
    step, doctor}), or None (no reseed reported, or no fresh coordinator)."""
    if not project:
        return None
    best = None
    try:
        for x in svc.control.sources([project]):
            if x.get("kind") != "coordinator" or not x.get("fresh"):
                continue
            r = (((x.get("detail") or {}).get("slot_pool") or {}).get(project) or {}).get(slot)
            if isinstance(r, dict) and r.get("state") and \
                    (best is None or float(r.get("ts") or 0) > float(best.get("ts") or 0)):
                best = r
    except Exception:                                            # noqa: BLE001
        return None
    return {k: best.get(k) for k in ("state", "detail", "ts", "step", "doctor")} if best else None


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
    act = svc.control.slot_action(actor, "slot_assigned", p,
                                  {"slot": str(m["slot"]), "accept" if accept else "retry": True},
                                  f"slot {m['slot']}: "
                                  + ("use it as it is" if accept else "reseed and check again"))
    svc.machines.event(name, "slot_reseed_" + ("accepted" if accept else "retried"), "", p)
    return {"action_id": act["action_id"], "state": "accepted" if accept else "retrying"}


def state_of(svc, m: dict) -> dict:
    """The slot's pool state for Access → Machines: moving / refused / failed, or settled."""
    mv = moves(svc.machines.db, m["name"], 1)
    last = settle(svc, dict(mv[0])) if mv else None
    if last and last["state"] == "releasing":
        st = "releasing"
    elif last and last["state"] in ("refused", "failed") and \
            last["from_project"] == str(m.get("project") or ""):
        st = last["state"]
    else:
        st = "assigned" if m.get("project") else "free"
    return {"state": st, "last_move": last,
            "ready": readiness(svc, str(m.get("project") or ""), str(m["slot"])),
            "confirm": None if not last else confirm_text(
                str(m["slot"]), str(m.get("project") or "-"), last["to_project"])}


def view(svc) -> dict:
    """Every slot with its project, pool state and the projects it may move to."""
    rows = [m for m in svc.machines.list() if m["kind"] == "slot"]
    return {"projects": _projects(svc),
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
    """{project, force?: bool, confirm?: "<slot> <from> <to>"}: move the slot to the project
    (Access → Machines → Assign to; plan 8.2)."""
    from .automation_store import StoreError
    svc = request.app.state.services
    try:
        b = await _body(request)
        out = assign(svc, name, str(b.get("project") or ""), _actor(),
                     force=b.get("force") is True, confirm=str(b.get("confirm") or ""))
    except SlotPoolError as e:
        return _err(e)
    except StoreError as e:
        return _err(SlotPoolError(str(e), getattr(e, "code", "invalid"),
                                  getattr(e, "status", 400)))
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


@router.post(A + "/{name}/assign/cancel")
async def cancel_assign(request: Request, name: str):
    try:
        return JSONResponse({"move": cancel(request.app.state.services, name, _actor())},
                            headers={"Cache-Control": "no-store"})
    except SlotPoolError as e:
        return _err(e)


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
