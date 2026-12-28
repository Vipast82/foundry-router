"""Planned slot lanes (NATIVE_OPERATOR_HELPERS 3).

On 2026-11-27/28 the operator ran C:/Roblox/_scratch/lane_conductor.py and start_tour1b.py:
FIN-6s2 / FIN-6s3 / FIN-6s and TOUR-1b were never on the queue, so `slot_auto_fill`
(slotfill.py) could not see them, and a lane created early (`tracks create`) binds its slot and
cuts its branch from master at creation time. The scripts waited for the sprints they depended
on to finish and merge, then ran `tracks start --slot <first free>`, and after FIN-6s
`queue approve RDY-1 --deps FIN-6s`.

A lane plan is that intention, stored (meta `lane_plans:<project>`), with no track row, no slot
and no branch until it starts:

  lane, sprints   the lane to create and its sprints, in order;
  after           sprints that must be COMPLETE and on no live lane (their lane merged);
  slot            "any" (the first free slot) or one slot id;
  then_approve    [{"task", "deps"}] approved once the lane started (RDY-1 after FIN-6s).

With [automation] planned_lanes on, once a minute (slotfill.step, before its queue pick) the
first waiting plan whose conditions all hold starts on a free slot through the same
`create` + `start` the command uses: every `after` done and merged, each sprint's plan on the
project branch, none workstation-only, a slot and an agent seat free, the project not paused.
One start a minute; a refusal is an event and that plan waits half an hour. Writing a plan is
the approval to start it, as `tracks start` is. Off: plans can be written and the board says
what would start, but nothing starts.
"""

from __future__ import annotations

import json
import subprocess
from typing import Optional

from . import states as S
from .automation import get as auto_get

EVERY_S = 60.0
REFUSED_AGAIN_S = 1800.0
WAITING, STARTED, DROPPED = "waiting", "started", "dropped"
MAX_PLANS = 40


class PlanError(ValueError):
    pass


def _key(pid: str) -> str:
    return f"lane_plans:{pid}"


def _on(P) -> bool:
    try:
        return bool(auto_get(P, "planned_lanes"))
    except Exception:                                            # noqa: BLE001
        return False


def plans(c, P) -> list:
    try:
        raw = json.loads(c.store.meta(_key(P.id)) or "[]")
    except ValueError:
        raw = []
    return [p for p in raw if isinstance(p, dict) and p.get("lane")]


def _save(c, P, rows: list) -> None:
    c.store.set_meta(_key(P.id), json.dumps(rows[-200:], default=str))


def _ids(v) -> list:
    if isinstance(v, str):
        v = v.replace(" ", ",").split(",")
    out = []
    for s in v or []:
        s = str(s).strip()
        if s and s not in out:
            out.append(s)
    return out


def add(c, P, lane: str, sprints, after=(), slot: str = "any", then_approve=(),
        by: str = "operator", note: str = "") -> dict:
    from . import slots as SL
    tm = c.tracks
    P = tm.main_of(P)
    name = tm._check_name(lane)
    sprints, after = _ids(sprints), _ids(after)
    if not sprints:
        raise PlanError("a lane plan needs at least one sprint")
    if set(sprints) & set(after):
        raise PlanError("a sprint cannot wait for itself")
    slot = str(slot or "any").strip() or "any"
    if slot != "any" and slot not in SL.configured(P.profile):
        raise PlanError(f"no enabled Studio slot {slot!r} in [slots] "
                        f"({', '.join(SL.configured(P.profile)) or 'none configured'})")
    rows = plans(c, P)
    if c.store.track(P.id, name):
        raise PlanError(f"a track {name} exists already")
    waiting = [p for p in rows if p.get("status") == WAITING]
    if any(p["lane"] == name for p in waiting):
        raise PlanError(f"a lane plan {name} is waiting already")
    if len(waiting) >= MAX_PLANS:
        raise PlanError(f"{len(waiting)} lane plans are waiting; drop one first")
    for s in sprints:
        t = c.store.task(P.id, s)
        if t and t["state"] in (S.COMPLETE, S.CANCELLED):
            raise PlanError(f"{s} is already {t['state']}")
        if any(s in p.get("sprints") or [] for p in waiting):
            raise PlanError(f"{s} is in another waiting lane plan")
    then = []
    for x in then_approve or []:
        if isinstance(x, str):
            task, _, deps = x.partition(":")
            x = {"task": task, "deps": _ids(deps)}
        if not isinstance(x, dict) or not str(x.get("task") or "").strip():
            raise PlanError("then_approve: TASK[:DEP,DEP]")
        then.append({"task": str(x["task"]).strip(), "deps": _ids(x.get("deps"))})
    plan = {"lane": name, "sprints": sprints, "after": after, "slot": slot,
            "then_approve": then, "by": str(by or "operator")[:120],
            "note": str(note or "")[:500], "ts": c.clock(), "status": WAITING}
    _save(c, P, rows + [plan])
    c.store.event(P.id, "", "lane_plan_added", detail={**plan, "digest": True})
    return plan


def drop(c, P, lane: str, by: str = "operator") -> dict:
    P = c.tracks.main_of(P)
    rows = plans(c, P)
    hit = None
    for p in rows:
        if p["lane"] == str(lane).strip().lower() and p.get("status") == WAITING:
            p.update(status=DROPPED, dropped={"by": by, "ts": c.clock()})
            hit = p
    if hit is None:
        raise PlanError(f"no waiting lane plan {lane}")
    _save(c, P, rows)
    c.store.event(P.id, "", "lane_plan_dropped", detail={"lane": hit["lane"], "by": by})
    return hit


def planned_sprints(c, P) -> set:
    """Sprints named by a waiting plan: slotfill's queue pick leaves them to their plan."""
    try:
        return {s for p in plans(c, P) if p.get("status") == WAITING for s in p["sprints"]}
    except Exception:                                            # noqa: BLE001
        return set()


def plan_on_branch(P, sid: str) -> bool:
    """The sprint's plan is on the project branch: the adapter's `plan_path(sid)` when it has
    one, else docs/progress/<sid>_PLAN.md when that folder is on the branch; a project with
    neither (a task file) only needs the adapter to describe the sprint."""
    ws, branch = P.profile.workspace, P.profile.branch

    def on(rel: str) -> bool:
        try:
            return subprocess.run(["git", "-C", ws, "cat-file", "-e", f"{branch}:{rel}"],
                                  capture_output=True, timeout=60).returncode == 0
        except Exception:                                        # noqa: BLE001
            return False
    fn = getattr(P.adapter, "plan_path", None)
    if callable(fn):
        try:
            return on(str(fn(sid)))
        except Exception:                                        # noqa: BLE001
            return False
    if on("docs/progress"):
        return on(f"docs/progress/{sid}_PLAN.md")
    try:
        P.adapter.describe(sid)
        return True
    except Exception:                                            # noqa: BLE001
        return False


def check(c, P, plan: dict, free: Optional[list] = None) -> tuple:
    """('' , slot) when the plan may start now, else (why, '')."""
    from .board import _workstation_only
    from .slotfill import free_slots
    from .tracks.manager import LIVE_STATES
    pid = P.id
    tracks = c.store.tracks(pid)
    if c.store.track(pid, plan["lane"]):
        return f"a track {plan['lane']} exists", ""
    live = {s: r["name"] for r in tracks if r["state"] in LIVE_STATES for s in r["sprints"]}
    for s in plan["sprints"]:
        st = (c.store.task(pid, s) or {}).get("state")
        if st in (S.COMPLETE, S.CANCELLED):
            return f"{s} is {st}", ""
        if s in live:
            return f"{s} is on lane {live[s]}", ""
    for d in plan.get("after") or []:
        st = (c.store.task(pid, d) or {}).get("state")
        if st != S.COMPLETE:
            return f"waits for {d} ({st or 'not queued'})", ""
        if d in live:
            return f"waits for {d}'s lane {live[d]} to merge", ""
    for s in plan["sprints"]:
        if _workstation_only(P, s):
            return f"{s} is workstation-only", ""
        if not plan_on_branch(P, s):
            return f"{s}'s plan is not on {P.profile.branch} yet", ""
    if (c.store.project(pid) or {}).get("paused"):
        return "the project is paused", ""
    tm = c.tracks
    if tm.agents_running() >= tm.max_agents():
        return f"max_agents {tm.max_agents()} is in use", ""
    free = free_slots(c, P) if free is None else free
    want = plan.get("slot") or "any"
    if want == "any":
        if not free:
            return "no slot is free", ""
        return "", free[0]
    if want not in free:
        return f"{want} is not free", ""
    return "", want


def view(c, P) -> list:
    """For the board and `tracks plans`: each plan and what it waits for."""
    out = []
    try:
        for p in plans(c, P):
            row = {k: p.get(k) for k in ("lane", "sprints", "after", "slot", "then_approve",
                                         "by", "status", "started")}
            if p.get("status") == WAITING:
                why, slot = check(c, P, p)
                row["why"] = why or f"would start on {slot}" + (
                    "" if _on(P) else " (planned_lanes is off)")
            out.append(row)
    except Exception as e:                                       # noqa: BLE001
        out.append({"error": f"{type(e).__name__}: {e}"[:200]})
    return out


def step(c, P) -> Optional[dict]:
    """Start the first waiting plan that may start (one a minute). Never raises."""
    try:
        if not _on(P) or c.tracks.is_track(P):
            return None
        marks = c.__dict__.setdefault("_lane_plans_at", {})
        now = c.clock()
        if now - marks.get(P.id, -1e18) < EVERY_S:
            return None
        marks[P.id] = now
        refused = c.__dict__.setdefault("_lane_plans_refused", {})
        for p in plans(c, P):
            if p.get("status") != WAITING:
                continue
            if now - refused.get((P.id, p["lane"]), -1e18) < REFUSED_AGAIN_S:
                continue
            why, slot = check(c, P, p)
            if why:
                continue
            return _start(c, P, p, slot)
    except Exception as e:                                       # noqa: BLE001
        try:
            c.log(f"{P.id}: lane plans failed: {type(e).__name__}: {e}")
        except Exception:                                        # noqa: BLE001
            pass
    return None


def _start(c, P, plan: dict, slot: str) -> Optional[dict]:
    from .tracks.manager import TrackError
    tm = c.tracks
    pid, name = P.id, plan["lane"]
    by = f"lane plan ({plan.get('by') or 'operator'})"
    try:
        tm.create(P, name, plan["sprints"], None, by, slot=slot)
        row = tm.start(P, name, by)
    except (TrackError, ValueError) as e:
        c.__dict__.setdefault("_lane_plans_refused", {})[(pid, name)] = c.clock()
        c.store.event(pid, "", "lane_plan_refused", detail={
            "lane": name, "slot": slot, "error": str(e)[:400], "digest": True})
        left = c.store.track(pid, name)
        if left and left["state"] == "planned":
            try:
                tm.stop(P, name, by, "could not start")
            except Exception:                                    # noqa: BLE001
                pass
        return None
    approved = []
    for x in plan.get("then_approve") or []:
        if c.store.task(pid, x["task"]):
            continue
        try:
            c.approve(pid, x["task"], list(x.get("deps") or []), plan.get("by") or "operator",
                      f"after lane plan {name} started")
            approved.append(x["task"])
        except Exception as e:                                   # noqa: BLE001
            c.store.event(pid, x["task"], "lane_plan_followup_error", detail={
                "lane": name, "error": f"{type(e).__name__}: {e}"[:300]})
    rows = plans(c, P)
    for p in rows:
        if p["lane"] == name and p.get("status") == WAITING:
            p.update(status=STARTED, started={"ts": c.clock(), "slot": slot,
                                              "track": row["name"], "approved": approved})
    _save(c, P, rows)
    detail = {"lane": name, "slot": slot, "sprints": plan["sprints"], "after": plan.get("after"),
              "approved": approved, "by": plan.get("by"), "digest": True,
              "text": (f"lane {name} ({', '.join(plan['sprints'])}) started on {slot}: what it "
                       f"waited for is merged" + (f"; approved {', '.join(approved)}"
                                                  if approved else ""))}
    c.store.event(pid, "", "planned_lane_started", detail=detail)
    c.__dict__.get("_slotfill_state", {}).pop(pid, None)
    return detail
