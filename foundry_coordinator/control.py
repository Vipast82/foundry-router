"""Operator actions from the control center, applied by the engine's owner.

Foundry stores what an operator asked for (answer a question, reply to a
permission request, approve or reject a visual/review checkpoint, pause,
resume, cancel, unblock, or a written instruction). It can't change the
coordinator's state: this channel runs inside the one process that owns the
engine (`run --control`), after each tick:

  1. heartbeat to Foundry (the watchdog there notices when this stops)
  2. claim pending actions for this coordinator's projects
  3. for each: key it in the coordinator's own store (never applied twice),
     re-check it against the current task (state, session, request id,
     revision, artifact hashes), apply it through the engine's own methods,
     and report queued / delivered / applied / rejected / failed
  4. report what happened to queued instructions (delivered with the session
     that received them, then applied once that session answered)

An HTTP acceptance is not delivery: "delivered" means Kilo accepted the reply
or prompt; "applied" means the coordinator recorded the resulting state.
Natural-language instructions go to the controlled agent inside its existing
scope and permissions. Nothing here executes shell text.
"""

from __future__ import annotations

import json
import socket
import time
from typing import Callable, Optional

from . import owner_acts as OA
from . import owner_job_read as OJ
from . import session_grades as SG
from . import work_cards as WC
from . import slot_pool as SP
from . import states as S
from . import talk_sprint as TS
from .adapters.foundry import FoundryClient, FoundryError

RETRY_UNRECORDED_S = 120      # wait this long for the engine to record a Kilo question
ROUTER_DOWN_MIN_S = 20        # a router unreachable this long was "down" (selfheal.after_router_back)
# project-scoped actions (task_id may be empty): pause / resume a whole project
# for an operator upgrade (payload {mode: "safe" | "now", note})
PROJECT_KINDS = ("project_pause", "project_resume")
# launch assistant (2026-10-21): plain-language request -> a checked plan -> run on confirm
ASSISTANT_KINDS = ("assistant_plan", "assistant_run")
# lead recovery case controls (v0.123; payload {case_id, note}): applied through
# the engine's LeadManager (engine.lead) when this coordinator has one
LEAD_KINDS = ("lead_case_pause", "lead_case_resume", "lead_case_takeover", "lead_case_instruct")
# Team Lead piece 4: project memory edits from the chat / Memory tab, applied as
# coordinator commits in docs/memory. Project-scoped (no task); payload
# {"file", "heading", "text"}.
MEMORY_KINDS = ("memory_add", "memory_edit")
# A1 playbook (2026-10-23): cross-project playbook edits from the chat / Memory
# tab's playbook scope, applied as coordinator commits in the playbook repo.
# Project-scoped only for routing/journaling; payload {"file", "heading", "text"}.
PLAYBOOK_KINDS = ("playbook_add", "playbook_edit")
LEAD_UNAVAILABLE = "lead manager not available in this coordinator"
MAX_LEAD_NOTE = 2000
# Team Lead tracks (2026-10-22): project-scoped, applied through the engine's
# TrackManager (tracks/manager.py). Payloads:
#   tracks_analyze {}                          -> the deterministic analysis (read)
#   tracks_propose {max_agents?}               -> a plan {plan_id, tracks, agents, notes}
#   track_start    {plan_id, names?, slots?} | {name, sprints, needs?, slot?}
#                                              create + queue (the confirm); `slot` (or
#                                              `slots` {track: slot} for a proposal) binds
#                                              the track to a Studio slot, and on a slot
#                                              with lanes on (remote_lanes on) it is a lane
#                                              there (Distributed Foundry)
#   track_stop     {name, reason}
#   track_merge    {name, option?}             merge now (quiet point), or answer a
#                                              conflict decision with `option`; of a failed or
#                                              stopped track also "its work is already on main"
#                                              ("its work is not on main" takes that back)
#   track_status   {}                          -> the Tracks tab's data
#   set_max_agents {max_agents}                live cap on running sprints
#   track_bring_home {name, force_local?}      a lane on a slot becomes a local track
#                                              (TrackManager.bring_home); force_local = go
#                                              on here from the last fetched commit
#   track_set_slot {name, slot}                move a track to another Studio slot, or
#                                              slot "" / "none" to unbind it (set_slot)
TRACK_KINDS = ("tracks_analyze", "tracks_propose", "track_start", "track_stop", "track_merge",
               "track_status", "set_max_agents", "track_bring_home", "track_set_slot")
# the heartbeat feature a router hands track_bring_home / track_set_slot to (the tracks
# status of such a coordinator also carries each project's `slots`)
TRACK_LANES_FEATURE = "track_lanes"
# Queue API (2026-10-23, review A2): edits of the approved queue through the
# engine's own methods. Order is priority (tick() walks queue positions);
# nothing here dispatches work or invents a transition. Payloads:
#   queue_approve {deps?, note?, track?}   approve a task onto the queue (or
#                                          update deps/note while still QUEUED)
#   queue_reorder {position}               1-based position within the project
#   queue_deps    {deps}                   replace deps (QUEUED tasks only)
#   queue_requeue {reason}                 reopen a CANCELLED task (COMPLETE
#                                          stays closed: passed work never reruns)
QUEUE_KINDS = ("queue_approve", "queue_reorder", "queue_deps", "queue_requeue")
# Repo changes (self-driving part 3, prep_queue.py): project-scoped edits of the prep
# queue. Payloads: prep_add {kind, message, source?, patch_text?, body?, after_task?,
# after_state?, after_actions?, hold_tasks?, hold_minutes?, paths?, command?, position?,
# limited? (the router's own word: a user who is not an admin sent it)};
# prep_remove {id}; prep_reorder {id, position}; prep_run_now {}. The queue itself
# reaches the router as the heartbeat's `prep_queue` block.
PREP_KINDS = ("prep_add", "prep_remove", "prep_reorder", "prep_run_now")
# Standing orders (orders.py) and the owner's own grant of minutes, project-scoped,
# handed only to a coordinator that declares the `orders` feature. Payloads:
#   order_add    {kind: keep_going|pause_all|claude_agents, task?, minutes?, reset?, n?,
#                 gap_minutes?, per_day?, note?}
#   order_cancel {order_id, why?}
#   extend_time  {task, minutes, note?}
# The orders reach the router as the heartbeat's `orders` block, the log's last lines as
# `watch_log`.
ORDER_KINDS = ("order_add", "order_cancel", "extend_time")
# v0.181.327: the owner's answer on Studio hand edits (studio_edits.py)
EDITS_KINDS = ("studio_edits_answer",)
# v0.181.342 (gap audit item 32, plan 7.2): the New game page's Kit card. kit_status {}
# reports what `kit status` reports; kit_upgrade {} runs `kit upgrade` and queues its branch
# as a Repo change (it lands at a safe point through the game's hooks; nothing is pushed)
KIT_KINDS = ("kit_status", "kit_upgrade")
# v0.181.374 (replayset.py): the Quality tab's replay set, an admin's. replay {op: collect |
# start | stop | case | label, ...}: start {mode review|build|checks, now {persona, rules?}, new {...}}
# (checks: new {judge?}); case {case_id, state on|off}; label {run_id, case_id, n, label yes|no}
REPLAY_KINDS = ("replay",)
REPLAY_FEATURE = "replay_set"
# v0.181.421 (session_grades.py): grade_work {op: count | write | stop}: the counted report on every
# finished sprint, or the grades of those that finished before. An admin's, from the Training page
GRADE_KINDS = SG.KINDS
# v0.181.428: the list of double notes and of notes about files that are gone (memory/care.py)
CARE_KINDS = ("memory_check",)
# v0.181.422 (work_cards.py): example_hide {card, hidden}: that sprint is never shown as a worked
# example again, or may be. An admin's, from the page of a sprint that got it
EXAMPLE_KINDS = WC.KINDS
# v0.181.434 (fixed_tasks.py): the Quality tab's fixed test tasks, an admin's. fixed_tasks {op: collect |
# start | pause | go_on | stop | task}: start {what itself|examples, persona?}; task {key, state on|off}
FIXED_KINDS = ("fixed_tasks",)
KIT_FEATURE = "kit"
# v0.181.368: checks a repo change of a user who is not an admin (prep_queue.limited_problem)
PREP_LIMITED_FEATURE = "prep_limited"


class ControlChannel:
    def __init__(self, coordinator, foundry: Optional[FoundryClient] = None,
                 source_id: str = "", log: Callable[[str], None] = lambda m: None,
                 heartbeat_every_s: float = 15, clock: Callable[[], float] = time.time):
        self.c = coordinator
        self.store = coordinator.store
        self.foundry = foundry or next((P.foundry for P in coordinator.projects.values()
                                        if P.foundry is not None), None)
        # v0.181.354 (C-9): the router takes a Windows slot's Studio password stage and its
        # confirms only from the key the coordinator heart-beats with: the slot pool posts them
        # with this client (slot_pool.tick)
        try:
            coordinator.control_foundry = self.foundry
        except Exception:                                         # noqa: BLE001
            pass
        self.source_id = source_id or f"coordinator:{socket.gethostname()}"
        self.log = log
        self.clock = clock
        self.heartbeat_every_s = heartbeat_every_s
        self._last_beat = 0.0
        self._waiting: dict[str, float] = {}     # action id -> first seen (question not recorded yet)
        self._router_down: Optional[dict] = None  # {since, why} while the router does not answer
        self.started = clock()
        self.ticks = 0
        # a project paused with resume_after_upgrade is resumed once, at the
        # first poll, when this process runs a different build than the pause
        # recorded (see _resume_after_upgrade)
        self._startup_checked = False
        self._asks: list = []            # v0.181.371: slot_ask orders being answered [(a, box)]

    # ------------------------------------------------------------------ loop

    def poll(self) -> None:
        if not self._startup_checked:
            self._startup_checked = True
            try:
                self._resume_after_upgrade()
            except Exception as e:                               # noqa: BLE001
                self.log(f"control: resume after upgrade: {type(e).__name__}: {e}")
        if self.foundry is None:
            return
        self.ticks += 1
        now = self.clock()
        if now - self._last_beat >= self.heartbeat_every_s:
            try:
                OJ.heard(self, self.foundry.heartbeat(self._beat()))     # v0.181.434
                self._last_beat = now
            except FoundryError as e:
                self.log(f"control: heartbeat failed: {e}")
        try:
            actions = self.foundry.claim_actions(self.source_id, sorted(self.c.projects))
            self._router_seen(True)
        except FoundryError as e:
            self.log(f"control: claim failed: {e}")
            actions = []
            self._router_seen(False, str(e))
        for a in actions:
            try:
                self.handle(a)
            except Exception as e:                               # noqa: BLE001
                self.log(f"control: {a.get('action_id')}: {type(e).__name__}: {e}")
                self._report(a, "failed", f"coordinator error: {type(e).__name__}: {e}"[:500])
        self._report_asks()
        self.report_messages()
        self._publish_memory()
        try:
            SP.retry_queued(self.c, self._report)        # v0.181.336: queued slot releases
        except Exception as e:                           # noqa: BLE001
            self.log(f"control: queued slot releases: {type(e).__name__}: {e}")
        try:
            TS.report_ended(self.c, self._report)        # v0.181.434: sprints that landed since
        except Exception as e:                           # noqa: BLE001
            self.log(f"control: sprints from the chat: {type(e).__name__}: {e}")

    def _memory_on(self) -> bool:
        mem = getattr(self.c, "memory", None)
        if mem is None:
            return False
        for P in (getattr(self.c, "projects", None) or {}).values():
            try:
                if mem.enabled(P):
                    return True
            except Exception:                                    # noqa: BLE001
                continue
        return False

    def _publish_memory(self) -> None:
        """Changed memory snapshots (files, entries, slices, notes) go to the
        router as `memory` observations, so the chat and the Memory tab read them
        without a round trip to the coordinator."""
        mem = getattr(self.c, "memory", None)
        if mem is None or self.foundry is None or not hasattr(self.foundry, "telemetry"):
            return
        try:
            mem.publish(self.foundry, self.source_id)
        except Exception as e:                                   # noqa: BLE001
            self.log(f"control: memory snapshot: {type(e).__name__}: {e}")
        pb = getattr(self.c, "playbook", None)
        if pb is not None:
            try:
                pb.publish(self.foundry, self.source_id)
            except Exception as e:                               # noqa: BLE001
                self.log(f"control: playbook snapshot: {type(e).__name__}: {e}")

    def _memory_action(self, a, actor):
        """memory_add / memory_edit: a validated edit of one docs/memory file,
        committed by the coordinator with the MEMORY prefix (or the task's when
        the payload names a task)."""
        mem = getattr(self.c, "memory", None)
        if mem is None:
            return self._report(a, "rejected", "this coordinator has no project memory")
        P = self.c.projects[a["project_id"]]
        p = a.get("payload") or {}
        fn = mem.add if a["kind"] == "memory_add" else mem.edit
        out = fn(P, str(p.get("file") or ""), str(p.get("heading") or ""), str(p.get("text") or ""),
                 actor, task_id=str(p.get("task_id") or a.get("task_id") or ""))
        if not out.get("ok"):
            return self._report(a, "rejected", str(out.get("error") or "refused")[:500], out)
        detail = (f"{out['path']} > {str(p.get('heading') or '')[:60]}: "
                  + ("committed " + out["sha"][:12] if out.get("sha") else "no change"))
        self._publish_memory()
        return self._report(a, "applied", detail[:500], out)

    def _playbook_on(self) -> bool:
        pb = getattr(self.c, "playbook", None)
        try:
            return pb is not None and pb.configured()
        except Exception:                                        # noqa: BLE001
            return False

    def _playbook_action(self, a, actor):
        """playbook_add / playbook_edit: a validated edit of one playbook file,
        committed by the coordinator to the playbook repo (A1). The project id
        only routes and journals the action; the playbook is cross-project."""
        pb = getattr(self.c, "playbook", None)
        if pb is None or not pb.configured():
            return self._report(a, "rejected", "this coordinator has no playbook configured "
                                               "(--playbook or $FOUNDRY_PLAYBOOK)")
        P = self.c.projects[a["project_id"]]
        p = a.get("payload") or {}
        fn = pb.add if a["kind"] == "playbook_add" else pb.edit
        out = fn(P, str(p.get("file") or ""), str(p.get("heading") or ""),
                 str(p.get("text") or ""), actor, task_id=str(p.get("task_id") or
                                                              a.get("task_id") or ""))
        if not out.get("ok"):
            return self._report(a, "rejected", str(out.get("error") or "refused")[:500], out)
        detail = (f"{out['path']} > {str(p.get('heading') or '')[:60]}: "
                  + ("committed " + out["sha"][:12] if out.get("sha") else "no change"))
        self._publish_memory()
        return self._report(a, "applied", detail[:500], out)

    def _lifecycle_on(self) -> bool:
        """At least one project has [lifecycle] enabled."""
        lc = getattr(self.c, "_lc", None)
        if not callable(lc):
            return False
        return any(lc(P) for P in (getattr(self.c, "projects", None) or {}).values())

    def _lead(self):
        """The engine's LeadManager, or None (wired by the integrator)."""
        return getattr(self.c, "lead", None)

    def _lead_on(self) -> bool:
        """The engine exposes a lead manager and at least one project enables it."""
        lead = self._lead()
        enabled = getattr(lead, "enabled", None) if lead is not None else None
        if not callable(enabled):
            return False
        for P in (getattr(self.c, "projects", None) or {}).values():
            try:
                if enabled(P):
                    return True
            except Exception:                                    # noqa: BLE001
                continue
        return False

    def _checks_running(self) -> list:
        try:
            from . import check_progress
            return check_progress.running()[:20]
        except Exception:                                         # noqa: BLE001
            return []

    def _beat(self) -> dict:
        tasks = self.store.tasks()
        lead_on = self._lead_on()
        mem_on = self._memory_on()
        pb_on = self._playbook_on()
        software = TS.status(self.c)
        return {"source": {"id": self.source_id, "kind": "coordinator", "host": socket.gethostname(),
                           "version": _version(), "capabilities": {
                               "actions": ["answer_question", "reply_permission", "approve_review",
                                           "reject_review", "pause", "resume", "cancel", "unblock",
                                           "instruction", "withdraw_instruction",
                                           "decision_answer", "build_rerun",
                                           *PROJECT_KINDS, *ASSISTANT_KINDS,
                                           *TRACK_KINDS, *QUEUE_KINDS, *PREP_KINDS,
                                           *ORDER_KINDS, *SP.KINDS, *EDITS_KINDS, *KIT_KINDS, *REPLAY_KINDS, *GRADE_KINDS,
                                           *EXAMPLE_KINDS, *CARE_KINDS, *FIXED_KINDS,
                                           *(LEAD_KINDS if lead_on else ()),
                                           *(MEMORY_KINDS if mem_on else ()),
                                           *(PLAYBOOK_KINDS if pb_on else ())]}},
                "contract": _contract(), "coordinator_version": _coordinator_version(),
                # lifecycle features advertised only when some project actually
                # runs the lifecycle; project pause/resume always; lead_manager
                # only when the engine has a lead manager some project enables
                # (decision_answer also with the lead manager on: Victor answers its
                # lead_escalation decisions even when no project runs the lifecycle)
                "features": (["decision_answer", "lifecycle"] if self._lifecycle_on() else
                             ["decision_answer"] if lead_on else [])
                + ["project_pause", "tracks", TRACK_LANES_FEATURE, "queue", "prep_queue",
                   "build_rerun", "orders", SP.FEATURE, SP.SIGNIN_FEATURE, SP.ASK_FEATURE,
                   "studio_edits", KIT_FEATURE, REPLAY_FEATURE, SG.FEATURE, WC.FEATURE, OJ.FEATURE, *CARE_KINDS, *FIXED_KINDS, PREP_LIMITED_FEATURE, SP.STUDIO_RESET_FEATURE,
                   # v0.181.354 (D62): a Windows slot's change of user resets both profiles
                   # (the router moves a Windows slot to another user only with it)
                   SP.PROFILE_RESET_FEATURE, OA.FEATURE, OA.MORE]
                + (["lead_manager"] if lead_on else [])
                + (["project_memory"] if mem_on else [])
                + (["playbook"] if pb_on else [])
                + ([TS.FEATURE] if software else []),
                # v0.181.434: the projects that are not games: how to try them, what is finished
                **({"software": software} if software else {}),
                # Team Lead tracks per project (the Tracks tab reads it from the
                # coordinator source's heartbeat): max_agents, tracks, Studio timeline
                "tracks": self._tracks_status(),
                # self-driving part 3: the prep queue per project (Automation -> Repo changes)
                "prep_queue": self._prep_status(),
                # standing orders per project and the watch log's last lines
                # (Automation -> Orders)
                "orders": self._orders_status(),
                "watch_log": self._watch_log(),
                # v0.181.308: slots moved here and their reseed (Access → Machines)
                "slot_pool": SP.status(self.store, self.c.projects),
                # v0.181.337: slots a gate holds or a track is bound to (Access → Machines)
                "slot_use": SP.use(self.c),
                # v0.181.327: Studio hand edits waiting for the owner's answer (the Inbox)
                "studio_edits": self._studio_edits_status(),
                # v0.181.371: when each project was last pushed (the LAN copy syncs then)
                "pushes": self._pushes(),
                # v0.181.367: what the settings page says about a game's place ids
                "games": self._games_status(),
                # the status board per project (Automation -> Status)
                "board": self._board_status(),
                # the Quality page's measures per project (quality.py; {on: false} while off)
                "quality": self._quality_status(),
                # the fixed test tasks (a block of its own: only an admin's page shows it)
                "fixed_tasks": self._fixed_status(),
                # the last pass over the finished sprints' sessions (the Training page)
                "grades": SG.status(self.c),
                # how the worked examples of new sprints stand (the same page)
                "examples": WC.status(self.c),
                # 2026-10-27: the project checks running in the background (verify /
                # closeout), per check, for the control center's activity view
                "checks": self._checks_running(),
                # per project: {paused, mode, note, actor, since, busy_sessions,
                # running_helpers, running_reviews, safe_to_upgrade}
                "project_pause": {pid: self._pause_status(pid) for pid in sorted(self.c.projects)},
                "sent_ts": self.clock(), "tick": self.ticks,
                "uptime_s": round(self.clock() - self.started, 1),
                "projects": sorted(self.c.projects),
                "coordinator_owner": {"present": True, "id": (_owner(self.store) or {}).get("id"),
                                      "beat_ts": (_owner(self.store) or {}).get("beat")},
                "sessions_tracked": sum(1 for t in tasks if t["state"] in S.WRITING)}

    # ------------------------------------------------------------------ reporting

    def _router_seen(self, ok: bool, why: str = "") -> None:
        """The router answered a claim, or did not. When it answers again after
        ROUTER_DOWN_MIN_S or more, the engine checks every live session at once and again
        after the dead-session grace (selfheal.after_router_back) and reports what it found:
        2026-11-21 14:00 the network router was rebooted and nothing said afterwards which
        sessions had gone on and which had not."""
        now = self.clock()
        if not ok:
            if self._router_down is None:
                self._router_down = {"since": now, "why": why[:200]}
            return
        down, self._router_down = self._router_down, None
        if down is None or now - float(down["since"]) < ROUTER_DOWN_MIN_S:
            return
        back = {"ts": now, "down_s": int(now - float(down["since"])), "why": down["why"],
                "stage": 0, "restarted": []}
        self.c.__dict__["_router_back"] = back
        home = sorted(self.c.projects)[0] if self.c.projects else ""
        self.store.event(home, "", "router_back", detail={
            "down_s": back["down_s"], "why": back["why"], "digest": True})
        self.log(f"control: the router answers again after {back['down_s']} s; checking every "
                 f"live session")

    def _report(self, a: dict, status: str, detail: str, result: Optional[dict] = None) -> bool:
        """Record and send the outcome; False when Foundry could not be told (v0.181.336)."""
        key = f"control:{a['action_id']}"
        if status in ("applied", "rejected", "failed"):
            self.store.op_update(key, "done", {"status": status, "detail": detail,
                                               "result": result or {}})
        elif status == "queued":
            self.store.op_update(key, "queued", {"status": status, "detail": detail,
                                                 "result": result or {}})
        try:
            self.foundry.action_status(a["action_id"], self.source_id, status, detail, result)
        except FoundryError as e:
            # Foundry offers the claimed action again after a minute; the op key
            # makes the second pass report the stored outcome, not redo it.
            self.log(f"control: could not report {a['action_id']} {status}: {e}")
            return False
        return True

    # ------------------------------------------------------------------ actions

    def handle(self, a: dict) -> None:
        key = f"control:{a['action_id']}"
        prior = self.store.op(key)
        retrying = a["kind"] in ("answer_question", "reply_permission") and             bool(prior) and prior["status"] == "queued"
        if prior and (prior["status"] == "done" or (prior["status"] == "queued" and not retrying)):
            r = prior["result"] or {}
            return self._report(a, r.get("status") or "failed", r.get("detail") or "",
                                r.get("result"))
        if prior and prior["status"] == "started" and a["action_id"] not in self._waiting and a["kind"] != OA.KIND:
            # (the watching Owner's gate knows by the act's number what became of it, and does nothing twice)
            # we crashed while applying it: don't guess, and don't redo it
            return self._report(a, "failed", "outcome uncertain: the coordinator stopped while "
                                             "applying this action; check the task's history "
                                             "before repeating it")
        pid, tid = a.get("project_id") or "", a.get("task_id") or ""
        if not prior:
            self.store.op_begin(key, pid, tid, "control")
        if pid not in self.c.projects:
            return self._report(a, "rejected", f"{pid or '(no project)'} is not run by this "
                                               f"coordinator")
        if a["kind"] == OA.KIND:             # the watching Owner's, with a closed list of its own
            return self._report(a, *OA.carry_out(self.c, self.c.projects[pid], a))
        if a["kind"] in ASSISTANT_KINDS:
            return self._assistant_action(a, f"{a.get('actor') or 'operator'} (control center)")
        if a["kind"] in PROJECT_KINDS:
            # project-scoped: no task to look up or re-check
            return getattr(self, f"_do_{a['kind']}")(
                a, f"{a.get('actor') or 'operator'} (control center)")
        if a["kind"] in TRACK_KINDS:
            return self._track_action(a, f"{a.get('actor') or 'operator'} (control center)")
        if a["kind"] in MEMORY_KINDS:
            return self._memory_action(a, f"{a.get('actor') or 'operator'} (control center)")
        if a["kind"] in PLAYBOOK_KINDS:
            return self._playbook_action(a, f"{a.get('actor') or 'operator'} (control center)")
        if a["kind"] in QUEUE_KINDS:
            return self._queue_action(a, f"{a.get('actor') or 'operator'} (control center)")
        if a["kind"] in PREP_KINDS:
            return self._prep_action(a, f"{a.get('actor') or 'operator'} (control center)")
        if a["kind"] in TS.KINDS:                            # v0.181.434: agreed in the chat
            return self._report(a, *TS.handle(self.c, self.c.projects[pid], a,
                                              f"{a.get('actor') or 'operator'} (control center)"))
        if a["kind"] in ORDER_KINDS:
            return self._order_action(a, f"{a.get('actor') or 'operator'} (control center)")
        if a["kind"] in SP.KINDS:
            return self._slot_action(a, f"{a.get('actor') or 'operator'} (control center)")
        if a["kind"] in EDITS_KINDS:
            return self._edits_action(a, f"{a.get('actor') or 'operator'} (control center)")
        if a["kind"] in KIT_KINDS:
            return self._kit_action(a, f"{a.get('actor') or 'operator'} (control center)")
        if a["kind"] in REPLAY_KINDS:
            return self._replay_action(a, f"{a.get('actor') or 'operator'} (control center)")
        if a["kind"] in FIXED_KINDS:
            return self._fixed_action(a, f"{a.get('actor') or 'operator'} (control center)")
        if a["kind"] in GRADE_KINDS:
            return self._grade_action(a, f"{a.get('actor') or 'operator'} (control center)")
        if a["kind"] in EXAMPLE_KINDS:
            return self._example_action(a, f"{a.get('actor') or 'operator'} (control center)")
        if a["kind"] in CARE_KINDS:
            return self._care_action(a)
        t = self.store.task(pid, tid)
        if not t:
            return self._report(a, "rejected", f"{pid}/{tid} is not on this coordinator's queue")
        exp = a.get("expected") or {}
        fn = getattr(self, f"_do_{a['kind']}", None)
        if fn is None:
            return self._report(a, "rejected", f"unsupported action {a['kind']!r}")
        actor = f"{a.get('actor') or 'operator'} (control center)"
        if a["kind"] not in ("answer_question", "reply_permission", "instruction",
                             "withdraw_instruction", "lanes", "decision_answer", "build_rerun",
                             *LEAD_KINDS) \
                and exp.get("task_state") \
                and exp["task_state"] != t["state"]:
            return self._report(a, "rejected", f"{tid} is now {t['state']}, not "
                                               f"{exp['task_state']} as the operator saw it")
        return fn(a, t, actor)

    def _assistant_action(self, a, actor):
        from .assistant import Assistant
        if not hasattr(self, "_assistant"):
            self._assistant = Assistant(self.c)
        P = self.c.projects[a["project_id"]]
        p = a.get("payload") or {}
        try:
            if a["kind"] == "assistant_plan":
                plan = self._assistant.plan(P, str(p.get("text") or ""), actor)
                return self._report(a, "applied", f"plan {plan['plan_id']}: "
                                    f"{len(plan['steps'])} step(s) proposed",
                                    {k: plan[k] for k in ("plan_id", "summary", "steps",
                                                          "warnings", "questions",
                                                          "served_model")})
            plan = self._assistant.run(P, str(p.get("plan_id") or ""), p.get("steps"), actor)
            failed = [r for r in plan["results"] if r["result"] != "done"]
            return self._report(a, "failed" if failed else "applied",
                                f"ran {len(plan['results']) - len(failed)} of "
                                f"{len(plan['results'])} step(s)",
                                {"plan_id": plan["plan_id"], "results": plan["results"],
                                 "warnings": plan.get("run_warnings") or []})
        except Exception as e:                                   # noqa: BLE001
            return self._report(a, "rejected", f"launch assistant: {e}"[:500])

    # ------------------------------------------------------------------ tracks

    def _tracks_status(self) -> dict:
        tm = getattr(self.c, "tracks", None)
        if tm is None:
            return {}
        out = {}
        for pid, P in sorted(self.c.projects.items()):
            try:
                st = self._track_status_of(tm, P)
                st["studio"]["journal"] = (st["studio"].get("journal") or [])[-40:]
                out[pid] = st
            except Exception as e:                               # noqa: BLE001
                out[pid] = {"error": f"{type(e).__name__}: {e}"[:200]}
        return out

    def _track_status_of(self, tm, P) -> dict:
        """tm.status(P) plus what the Tracks tab and the router's Fleet view need for lanes on
        slots (Distributed Foundry): each track's Studio slot (`slot`), the project's enabled
        Studio slots with their lanes switch, OS, Studio mode and upkeep (disk %, Foundry
        version), `remote_lanes`, the coding client kind and this machine's disk. Every extra
        is best effort: the status itself never fails for one of them."""
        st = tm.status(P)
        try:
            main = tm.main_of(P)
            for r in st.get("tracks") or []:
                row = self.store.track(main.id, r["name"]) or {}
                r["slot"] = str((row.get("data") or {}).get("slot") or "")
        except Exception:                                         # noqa: BLE001
            pass
        try:
            from . import slots as SL
            conf = SL.configured(P.profile)
        except Exception:                                         # noqa: BLE001
            conf = {}
        try:
            from . import slotkeep
            kept = slotkeep.view(self.c, P)
        except Exception:                                         # noqa: BLE001
            kept = {}
        st["slots"] = {
            sid: {"lanes": s.get("lanes") is True, "os": str(s.get("os") or "linux"),
                  "studio": str(s.get("studio") or "container"),
                  **{k: (kept.get(sid) or {})[k] for k in ("disk_pct", "free_gb", "total_gb",
                                                           "disk_at", "lost", "foundry", "behind",
                                                           "image", "image_created",
                                                           "image_pending", "specs",
                                                           "account",
                                                           # v0.181.349 (D49 W4): a Windows slot's
                                                           "studio_version", "scripts",
                                                           "scripts_behind", "status_at",
                                                           "status_stale",
                                                           # v0.181.352 (D64)
                                                           "relay_tools",
                                                           # v0.181.355 (slot upgrade): its
                                                           # upgrade {state, at, rc, to, last}
                                                           "upgrade",
                                                           # v0.181.351: its lanes account's
                                                           # check, and why it takes no work
                                                           "lanes_check", "lanes_account",
                                                           "lanes_refused",
                                                           # v0.181.354 (D64): studio_sync
                                                           # manual on a Windows slot
                                                           "sync_refused")
                     if (kept.get(sid) or {}).get(k) is not None}}
            for sid, s in sorted(conf.items())}
        try:
            from .automation import get as auto_get
            st["remote_lanes"] = auto_get(P, "remote_lanes") is True
        except Exception:                                         # noqa: BLE001
            st["remote_lanes"] = False
        try:
            from .tracks import folders              # v0.181.414: the router's Storage page
            v = folders.view(self.store, tm.main_of(P))
            if v:
                st["cleanup"] = [v]
        except Exception:                                         # noqa: BLE001
            pass
        raw = getattr(P.profile, "raw", None) or {}
        st["client_kind"] = str(((raw.get("client") or {}) if isinstance(raw, dict) else {})
                                .get("kind") or "kilo")
        try:
            import shutil
            du = shutil.disk_usage(str(P.profile.workspace))
            st["junction"] = {"disk_pct": round(du.used * 100 / du.total) if du.total else None,
                              "free_gb": round(du.free / 2 ** 30, 1),
                              "total_gb": round(du.total / 2 ** 30, 1)}
        except Exception:                                         # noqa: BLE001
            st["junction"] = {}
        try:
            from . import full_copy                  # v0.181.379: Fleet names the full copy
            st["junction"]["copy"] = full_copy.view(self.store, P)
        except Exception:                                         # noqa: BLE001
            pass
        return st

    def _start_plan_on_slots(self, tm, P, plan_id: str, names, slots: dict, actor: str) -> list:
        """A proposal started with Studio slots picked per track ({track: slot}): the same
        checks and record as TrackManager.start_plan, each track created with its slot."""
        from .tracks.manager import PLAN_TTL_S, TrackError
        P = tm.main_of(P)
        plan = tm.plan(plan_id)
        if not plan or plan.get("project") != P.id:
            raise TrackError(f"no proposal {plan_id} for {P.id} (propose again)")
        if self.clock() - float(plan.get("ts") or 0) > PLAN_TTL_S:
            raise TrackError(f"proposal {plan_id} is older than a day; propose again")
        if plan.get("started"):
            raise TrackError(f"proposal {plan_id} already started")
        unknown = sorted(set(slots) - {t["name"] for t in plan.get("tracks") or []})
        if unknown:
            raise TrackError(f"proposal {plan_id} has no track {', '.join(unknown)}")
        out = []
        for t in plan.get("tracks") or []:
            if names and t["name"] not in names:
                continue
            row = tm.create(P, t["name"], t["sprints"], t.get("needs"), actor,
                            slot=str(slots.get(t["name"]) or ""))
            out.append(tm.start(P, row["name"], actor))
        plan["started"] = {"ts": self.clock(), "by": actor, "tracks": [r["name"] for r in out],
                           "slots": {k: v for k, v in slots.items() if v}}
        self.store.set_meta(f"track_plan:{plan_id}", json.dumps(plan, default=str))
        return out

    def _track_action(self, a, actor):
        from .tracks.manager import TrackError
        tm = getattr(self.c, "tracks", None)
        if tm is None:
            return self._report(a, "rejected", "tracks are not available in this coordinator")
        P = self.c.projects[a["project_id"]]
        p = a.get("payload") or {}
        kind = a["kind"]
        try:
            if kind == "tracks_analyze":
                an = tm.analyze(P)
                return self._report(a, "applied", f"{len(an['tracks'])} track(s), "
                                    f"{len(an['serial'])} serial pair(s)",
                                    {"tracks": an["tracks"], "serial": an["serial"][:40],
                                     "warnings": an["warnings"][:20], "done": an["done"],
                                     "open": an["open"], "max_agents": tm.max_agents(),
                                     "sprints": {k: {"needs": v["needs"],
                                                     "needs_source": v["needs_source"],
                                                     "deps": v["deps"], "files": len(v["files"])}
                                                 for k, v in an["sprints"].items()}})
            if kind == "tracks_propose":
                plan = tm.propose(P, p.get("max_agents"), actor=actor)
                return self._report(a, "applied", f"proposal {plan['plan_id']}: "
                                    f"{plan['agents']} agent(s), {len(plan['tracks'])} parallel "
                                    f"track(s)", plan)
            if kind == "track_start":
                if p.get("plan_id") and isinstance(p.get("slots"), dict) and any(
                        p["slots"].values()):
                    rows = self._start_plan_on_slots(tm, P, str(p["plan_id"]),
                                                     p.get("names") or None,
                                                     {str(k): str(v or "") for k, v in
                                                      p["slots"].items()}, actor)
                elif p.get("plan_id"):
                    rows = tm.start_plan(P, str(p["plan_id"]), actor, p.get("names") or None)
                else:
                    tm.create(P, str(p.get("name") or ""), list(p.get("sprints") or []),
                              p.get("needs"), actor, slot=str(p.get("slot") or ""))
                    rows = [tm.start(P, str(p.get("name") or "").strip().lower(), actor)]
                return self._report(a, "applied", "started " + ", ".join(
                    f"{r['name']} ({' -> '.join(r['sprints'])})" for r in rows),
                    {"tracks": [{k: r[k] for k in ("name", "state", "branch", "worktree",
                                                   "sprints", "needs")} for r in rows]})
            if kind == "track_stop":
                if p.get("via") == "chat":
                    from . import progress_limits
                    progress_limits.track_waits(self.c, P.id, str(p.get("name") or ""))
                r = tm.stop(P, str(p.get("name") or ""), actor, str(p.get("reason") or ""))
                return self._report(a, "applied", f"track {r['name']} stopped",
                                    {"name": r["name"], "state": r["state"]})
            if kind == "track_merge":
                name = str(p.get("name") or "")
                if p.get("option"):
                    r = tm.merger.decide(P, name, str(p["option"]), actor)
                    return self._report(a, "applied", f"track {name}: {p['option']}",
                                        {"name": name, "state": r["state"]})
                r = tm.merger.request(P, name, actor)
                return self._report(a, "applied", f"track {name} merges at the main sprint's "
                                    f"next quiet point", {"name": name, "state": r["state"]})
            if kind == "track_status":
                return self._report(a, "applied", "ok", self._track_status_of(tm, P))
            if kind == "set_max_agents":
                n = tm.set_max_agents(P, p.get("max_agents"), actor)
                return self._report(a, "applied", f"max_agents is {n}", {"max_agents": n})
            if kind == "track_bring_home":
                name = str(p.get("name") or "")
                r = tm.bring_home(P, name, actor=actor, why="operator",
                                  force_local=p.get("force_local") is True)
                return self._report(a, "applied" if r.get("ok") else "rejected",
                                    str(r.get("detail") or "")[:500],
                                    {"name": name, "ok": bool(r.get("ok")),
                                     "force_local": p.get("force_local") is True})
            if kind == "track_set_slot":
                name, slot = str(p.get("name") or ""), str(p.get("slot") or "")
                row = tm.set_slot(P, name, slot, actor)
                now = str((row.get("data") or {}).get("slot") or "")
                return self._report(a, "applied", f"track {name} is now on {now}" if now else
                                    f"track {name} is bound to no slot (its Studio checks run "
                                    f"at the merge here)",
                                    {"name": name, "slot": now, "needs": row.get("needs") or []})
        except TrackError as e:
            return self._report(a, "rejected", str(e)[:500])
        return self._report(a, "rejected", f"unsupported track action {kind!r}")

    # ------------------------------------------------------------------ standing orders

    def _orders_status(self) -> dict:
        from . import orders as O
        out = {}
        for pid, P in sorted(self.c.projects.items()):
            try:
                out[pid] = O.view(self.c, P)
            except Exception as e:                               # noqa: BLE001
                out[pid] = {"error": f"{type(e).__name__}: {e}"[:200]}
        return out

    def _board_status(self) -> dict:
        from . import board as B
        out = {}
        for pid, P in sorted(self.c.projects.items()):
            try:
                out[pid] = B.build(self.c, P)
            except Exception as e:                               # noqa: BLE001
                out[pid] = {"errors": {"board": f"{type(e).__name__}: {e}"[:200]}}
        return out

    def _quality_status(self) -> dict:
        from . import quality
        return quality.status(self.c)

    def _fixed_status(self) -> dict:
        from . import fixed_tasks, quality
        out, mem = {}, quality._mem(self.c)
        for pid, P in sorted(self.c.projects.items()):
            now = self.c.clock()
            at, got = mem.get(("fixed", pid), (None, None))
            if got is None or now - at >= quality.REPLAY_EVERY_S:
                try:
                    got = fixed_tasks.status(self.c, P)
                except Exception as e:                           # noqa: BLE001
                    got = {"on": fixed_tasks.on(P), "error": type(e).__name__}
                mem[("fixed", pid)] = (now, got)
            out[pid] = got
        return out

    def _watch_log(self) -> list:
        try:
            from . import watchlog
            return watchlog.tail(self.c, 60)
        except Exception:                                        # noqa: BLE001
            return []

    def _pushes(self) -> dict:
        """Never raises: a heartbeat without it only makes the LAN copy wait for its interval."""
        try:
            from .adapters.git import PUSHES
            seen = dict(PUSHES)
            return {pid: dict(seen[w]) for pid, w in
                    ((pid, str(P.profile.workspace)) for pid, P in sorted(self.c.projects.items()))
                    if w in seen}
        except Exception as e:                                   # noqa: BLE001
            self.log(f"control: the pushes could not be read: {type(e).__name__}: {e}")
            return {}

    def _games_status(self) -> dict:
        """Per Roblox project: what its settings and its checkout's game.toml say about its
        TEST and LIVE place ids (place_rule.notes). It also keeps the ids beside the checkout
        for the runner (place_rule.keep). One project failing never blanks the others."""
        from foundry_automation.roblox_settings import has_table
        out: dict = {}
        for pid, P in sorted(self.c.projects.items()):
            try:
                if not has_table(P.profile):
                    continue
                from .projects.roblox import place_rule as PR
                PR.keep(P.profile)
                out[pid] = {"place_notes": [x[:500] for x in (PR.notes(P.profile) or [])[:8]]}
            except Exception as e:                                # noqa: BLE001
                out[pid] = {"place_notes": [], "error": type(e).__name__}
            if pid in out:                       # v0.181.371: the game card's kit version
                try:
                    from .kit_upgrade import version_on_disk
                    out[pid]["kit"] = version_on_disk(P.profile.workspace)
                except Exception:                                # noqa: BLE001 (not known)
                    pass
        return out

    def _studio_edits_status(self) -> dict:
        """Per project, on its own: one project's record failing never blanks the others."""
        from . import studio_edits as SE
        out: dict = {}
        for pid, P in sorted(self.c.projects.items()):
            try:
                SE.settle(self.c, P)            # a landed (or failed) answer closes (or reopens)
                SE.notice(self.c, P, SE.items_for(P))
                SE.refused_notice(self.c, P)    # v0.181.336: refused hand-backs
                out.update(SE.status({pid: P}))
            except Exception as e:                                # noqa: BLE001
                out[pid] = {"items": [], "error": f"the record cannot be read ({e})"[:200]}
        return out

    def _kit_action(self, a, actor):
        """kit_status / kit_upgrade {} on the project's checkout (kit_upgrade.py). The
        report's lines go back in the result; an upgrade's branch is queued as a Repo change
        by this actor. A game made without the kit (no kit lock) is rejected with the reason."""
        import types
        from . import kit_upgrade
        from . import prep_queue
        P = self.c.projects.get(a.get("project_id") or "")
        if P is None:
            return self._report(a, "rejected", "unknown project")
        lines: list = []
        got: dict = {}
        if a["kind"] == "kit_upgrade":
            # one kit upgrade at a time: a second branch would fail once the first lands and
            # hold back the Repo changes after it
            try:
                open_ = [e for e in prep_queue.entries(self.store, P.id)
                         if e.get("kind") == "branch" and e.get("status") in ("pending", "failed")
                         and str(e.get("source") or "").startswith("kit/upgrade-")]
            except Exception as e:                               # noqa: BLE001
                return self._report(a, "failed", f"kit upgrade: the Repo changes cannot be "
                                                 f"read ({type(e).__name__})")
            if open_:
                e = open_[0]
                return self._report(a, "rejected", (
                    f"kit upgrade: Repo change {e['id']} ({e.get('source')}) is still "
                    f"{e.get('status')}; let it land, or remove it (Automation -> Repo "
                    "changes), then upgrade again")[:500])
            # the branch is cut from HEAD: only while the checkout is quiet and HEAD holds
            # nothing the remote lacks (a sprint's unlanded commits would ride along)
            try:
                ok, why = prep_queue.safe_point(self.c, P)
            except Exception as e:                               # noqa: BLE001
                ok, why = False, f"the checkout cannot be checked ({type(e).__name__})"
            if not ok:
                return self._report(a, "rejected", f"kit upgrade: not now: {why}; try again "
                                                   "once that clears"[:500])
            r = prep_queue._git(P.profile.workspace, "rev-list", "--count", "@{u}..HEAD",
                                timeout=60, env={"LC_ALL": "C", "LANGUAGE": "C"})
            ahead = r.stdout.strip() if r.returncode == 0 else ""
            if r.returncode != 0 and "no upstream configured" not in (r.stderr or ""):
                # only a branch with no upstream skips this check, never a git error
                return self._report(a, "rejected", (
                    "kit upgrade: not now: cannot tell whether HEAD holds commits the remote "
                    f"lacks: {(r.stderr or '').strip()[:300] or 'git rev-list failed'}")[:500])
            if ahead.isdigit() and int(ahead) > 0:
                return self._report(a, "rejected", (
                    f"kit upgrade: not now: HEAD has {ahead} commit(s) the remote does not "
                    "have yet; upgrade once they are pushed")[:500])

        def queue(branch, msg, body):
            x = prep_queue.add(self.c, P.id, "branch", msg, source=branch, body=body,
                               actor=actor)
            got["id"] = x["id"]
            return x["id"]
        try:
            rc = kit_upgrade.run(types.SimpleNamespace(
                repo=P.profile.workspace, kitcmd="status" if a["kind"] == "kit_status"
                else "upgrade", kit_dir=""), out=lines.append, queue=queue)
        except Exception as e:                                   # noqa: BLE001
            return self._report(a, "failed", f"kit {a['kind'][4:]}: {type(e).__name__}: "
                                             f"{e}"[:500])
        lines = [str(x)[:300] for x in lines][-60:]
        self.store.event(P.id, "", a["kind"], detail={
            "actor": actor, "rc": rc, "queued": got.get("id") or "", "lines": lines[-12:]})
        # the status's first line sums it up; an upgrade's last KIT line says what happened
        last = next((x for x in reversed(lines) if x.startswith("KIT ")), "") if \
            a["kind"] == "kit_upgrade" or rc != 0 else ""
        last = last or (lines[0] if lines else "")
        res = {"lines": lines, "queued": got.get("id") or ""}
        if rc != 0:
            return self._report(a, "rejected", last[:500] or "kit: not done", res)
        return self._report(a, "applied", (last or "kit: done")[:500], res)

    def _replay_action(self, a, actor):
        """replay {op, ...} (replayset.py)."""
        from . import quality, replayset
        P, p = self.c.projects.get(a.get("project_id") or ""), a.get("payload") or {}
        if P is None:
            return self._report(a, "rejected", "unknown project")
        side = lambda k: p.get(k) if isinstance(p.get(k), dict) else {}      # noqa: E731
        try:
            if not replayset.on(P):
                raise ValueError(f"the replay set is off for this project (Settings, {replayset.SETTING})")
            op = str(p.get("op") or "")
            if op == "collect":
                said = replayset.collect(self.c, P)
            elif op == "start":
                said = replayset.start(self.c, P, str(p.get("mode") or "review"), side("now"), side("new"), actor)
            elif op == "stop":
                said = replayset.stop(self.c, P, f"stopped by {actor}")
            elif op == "case":
                said = replayset.set_case(self.c, P, str(p.get("case_id") or ""), str(p.get("state") or ""))
            elif op == "label":
                said = replayset.set_label(self.c, P, str(p.get("run_id") or ""), str(p.get("case_id") or ""),
                                           p.get("n"), str(p.get("label") or ""))
            else:
                raise ValueError(f"unknown op {op!r}")
        except ValueError as e:
            return self._report(a, "rejected", str(e)[:500])
        quality._mem(self.c).pop(("replay", P.id), None)         # the page shows it with the next heartbeat
        return self._report(a, "applied", said[:500])

    def _fixed_action(self, a, actor):
        """fixed_tasks {op, ...} (fixed_tasks.py)."""
        from . import fixed_tasks as FT
        from . import quality
        P, p = self.c.projects.get(a.get("project_id") or ""), a.get("payload") or {}
        if P is None:
            return self._report(a, "rejected", "unknown project")
        op = str(p.get("op") or "")
        try:
            if not FT.on(P):
                raise ValueError(f"the fixed test tasks are off for this project (Settings, {FT.SETTING})")
            if op == "collect":
                said = FT.collect(self.c, P)
            elif op == "start":
                said = FT.start(self.c, P, str(p.get("what") or ""), str(p.get("persona") or ""), actor)
            elif op in ("pause", "go_on"):
                said = FT.pause(self.c, P, op == "go_on", actor)
            elif op == "stop":
                said = FT.stop(self.c, P, f"stopped by {actor}")
            elif op == "task":
                said = FT.set_task(self.c, P, str(p.get("key") or ""), str(p.get("state") or ""))
            else:
                raise ValueError(f"unknown op {op!r}")
        except FT.Kept:                          # others than admins read an action's answer
            quality._mem(self.c).pop(("fixed", P.id), None)
            return self._report(a, "rejected", "this cannot be compared now; Quality, Fixed test tasks says why")
        except ValueError as e:
            return self._report(a, "rejected", str(e)[:500])
        quality._mem(self.c).pop(("fixed", P.id), None)          # the page shows it with the next heartbeat
        return self._report(a, "applied", said[:500])

    def _example_action(self, a, actor):
        """example_hide {card, hidden} (work_cards.py)."""
        P = self.c.projects.get(a.get("project_id") or "")
        if P is None:
            return self._report(a, "rejected", "unknown project")
        try:
            p = a.get("payload") or {}
            said = WC.hide(self.c, P, str(p.get("card") or ""), p.get("hidden") is not False, actor)
        except ValueError as e:
            return self._report(a, "rejected", str(e)[:500])
        return self._report(a, "applied", said)

    def _grade_action(self, a, actor):
        """grade_work {op} (session_grades.py)."""
        P = self.c.projects.get(a.get("project_id") or "")
        if P is None:
            return self._report(a, "rejected", "unknown project")
        try:
            said = SG.start(self.c, P, str((a.get("payload") or {}).get("op") or ""), actor)
        except ValueError as e:
            return self._report(a, "rejected", str(e)[:500])
        return self._report(a, "applied", said)

    def _care_action(self, a):
        """memory_check: looks the notes through in a thread and changes none."""
        from .memory import care
        P = self.c.projects.get(a.get("project_id") or "")
        if P is None:
            return self._report(a, "rejected", "unknown project")
        if not self.c.memory.enabled(P):
            return self._report(a, "rejected", "this project has no memory (docs/memory), or it is off")
        return self._report(a, "applied", care.start(self.c, P))

    def _edits_action(self, a, actor):
        """studio_edits_answer {id, choice accept|merge|discard, confirm: [paths]}
        (studio_edits.py; plan 11 R2, D25)."""
        from . import studio_edits as SE
        from . import prep_queue
        P = self.c.projects.get(a.get("project_id") or "")
        if P is None:
            return self._report(a, "rejected", "unknown project")
        p = a.get("payload") or {}
        try:
            done = SE.answer(self.c, P, str(p.get("id") or ""), str(p.get("choice") or ""),
                             confirm=p.get("confirm"), actor=actor)
        except (SE.EditsError, prep_queue.PrepError, OSError, ValueError, TimeoutError) as e:
            return self._report(a, "rejected", str(e)[:500])
        return self._report(a, "applied", done[:500], {"id": p.get("id"), "choice": p.get("choice")})

    def _report_asks(self) -> None:
        """v0.181.371: the slot hosts' answers (the ssh ran in a thread, never in the tick)."""
        for x in list(self._asks):
            a, box, th = x
            if th.is_alive():
                continue
            r = box.get("r") or {"state": "unknown", "why": box.get("error") or "no answer"}
            told = self._report(a, "applied", f"{r['state']}: {r['why']}"[:500], r)
            box["told"] = int(box.get("told") or 0) + 1
            if told or box["told"] >= 5:     # an answer Foundry did not get is sent again
                self._asks.remove(x)

    def _slot_ask(self, a, p) -> None:
        """slot_ask {slot: {id, host, container, os, foundry_host_dir}}: is this slot (another
        project's, whose coordinator is offline) in use? Only asks its host; for the router's
        Force move (slot_pool.ask_host)."""
        import threading
        slot, box = p.get("slot"), {}
        if not isinstance(slot, dict):
            return self._report(a, "rejected", "no slot was named")

        def ask():
            try:
                box["r"] = SP.ask_host(slot)
            except Exception as e:                               # noqa: BLE001
                box["error"] = f"{type(e).__name__}: {e}"[:300]
        th = threading.Thread(target=ask, name="slot-ask", daemon=True)
        self._asks.append((a, box, th))
        th.start()
        self._report(a, "queued", "asking the slot's host")

    def _slot_action(self, a, actor):
        """slot_release {slot, to?}: the router's slot pool moves the slot to another project
        once this coordinator lets it go; slot_assigned {slot, from?}: it arrived here
        (slot_pool.py; plan 8.2)."""
        P = self.c.projects.get(a.get("project_id") or "")
        p = a.get("payload") or {}
        if a["kind"] == "slot_ask":
            return self._slot_ask(a, p)
        try:
            if a["kind"] == "slot_assigned":
                r = SP.assigned(self.c, P, str(p.get("slot") or ""), actor,
                                from_project=str(p.get("from") or ""),
                                reseed=bool(p.get("reseed")), retry=bool(p.get("retry")),
                                accept=bool(p.get("accept")),
                                signin=p if p.get("signin_id") else None)
                return self._report(a, "applied", r["detail"][:500],
                                    {"slot": str(p.get("slot") or "")})
            r = SP.release(self.c, P, str(p.get("slot") or ""), actor,
                           to_project=str(p.get("to") or ""))
        except SP.SlotPoolError as e:
            if a["kind"] == "slot_release" and SP.queueable(str(e)):
                # v0.181.336 (gap audit): a lock, a running gate or a reseed holds the slot:
                # the release waits for it (poll tries again); unfinished track work and
                # main_slot (the owner's to change) go back at once
                SP.queue_release(self.c.store, P.id, str(p.get("slot") or ""), a, actor, str(e))
                return self._report(a, "queued", (
                    f"waiting: {e}. Released as soon as that clears (refused after "
                    f"{int(SP.RELEASE_QUEUE_MAX_S // 3600)} h)")[:500])
            return self._report(a, "rejected", str(e)[:500])
        except Exception as e:                                   # noqa: BLE001
            return self._report(a, "failed", f"{type(e).__name__}: {e}"[:500])
        return self._report(a, "applied", r["detail"][:500],
                            {"slot": str(p.get("slot") or ""), "unbound": r["unbound"],
                             "already": r["already"]})

    def _order_action(self, a, actor):
        """order_add / order_cancel (orders.py) and extend_time (engine.extend_time)."""
        from . import orders as O
        pid, p, kind = a["project_id"], a.get("payload") or {}, a["kind"]
        P = self.c.projects[pid]
        try:
            if kind == "order_add":
                until = {k: p[k] for k in ("minutes", "reset", "ts") if p.get(k) not in (None, "")}
                if p.get("until_complete"):
                    until["type"] = "complete"
                params = {k: p[k] for k in ("n", "gap_minutes", "per_day") if p.get(k) is not None}
                # standing_budget (NATIVE_OPERATOR_HELPERS 2)
                params.update({k: p[f"sb_{k}"] for k in ("sprints", "minutes", "progress", "total")
                               if p.get(f"sb_{k}") is not None})
                o = O.add(self.c, P, str(p.get("kind") or ""), task_id=str(p.get("task") or ""),
                          until=until or None, params=params, by=actor,
                          note=str(p.get("note") or ""))
                return self._report(a, "applied", f"standing order {o['order_id']}: "
                                    f"{O.describe(o)}", {"order_id": o["order_id"],
                                                         "order": O.describe(o)})
            if kind == "order_cancel":
                old = O.get(self.store, str(p.get("order_id") or ""))
                if old and old["project_id"] != pid:       # before it is cancelled, not after
                    return self._report(a, "rejected", "that order belongs to another project")
                o = O.cancel(self.c, str(p.get("order_id") or ""), by=actor,
                             why=str(p.get("why") or ""))
                return self._report(a, "applied", f"{o['order_id']} {o['status']}: {o['result']}",
                                    {"order_id": o["order_id"], "status": o["status"]})
            if kind == "extend_time":
                out = self.c.extend_time(pid, str(p.get("task") or a.get("task_id") or ""),
                                         int(p.get("minutes") or 0), actor=actor,
                                         note=str(p.get("note") or ""), channel="control")
                return self._report(a, "applied", f"{out['minutes']} more minutes; its own limit "
                                    f"is now {out['limit']} active minutes", out)
        except (O.OrderError, ValueError, KeyError) as e:
            return self._report(a, "rejected", str(e)[:500])
        return self._report(a, "rejected", f"unsupported order action {kind!r}")

    # ------------------------------------------------------------------ prep queue

    def _prep_status(self) -> dict:
        from . import prep_queue as PQ
        out = {}
        for pid, P in sorted(self.c.projects.items()):
            try:
                out[pid] = PQ.snapshot(self.c, P)
            except Exception as e:                               # noqa: BLE001
                out[pid] = {"error": f"{type(e).__name__}: {e}"[:200]}
        return out

    def _prep_action(self, a, actor):
        """prep_add / prep_remove / prep_reorder / prep_run_now (prep_queue.py)."""
        from . import prep_queue as PQ
        pid, p, kind = a["project_id"], a.get("payload") or {}, a["kind"]
        try:
            if kind == "prep_add":
                e = PQ.add(self.c, pid, str(p.get("kind") or "patch"), str(p.get("message") or ""),
                           source=str(p.get("source") or ""), body=str(p.get("body") or ""),
                           condition=PQ.parse_condition(str(p.get("after_task") or ""),
                                                        str(p.get("after_state") or "")),
                           after_actions=list(p.get("after_actions") or []),
                           hold_tasks=list(p.get("hold_tasks") or []),
                           hold_minutes=int(p.get("hold_minutes") or 0),
                           paths=list(p.get("paths") or []), command=str(p.get("command") or ""),
                           patch_text=str(p.get("patch_text") or ""),
                           position=int(p.get("position") or 0), actor=actor,
                           limited=p.get("limited") is True)
                return self._report(a, "applied", f"queued {e['id']} at position {e['ord']}",
                                    {"id": e["id"], "order": e["ord"]})
            if kind == "prep_remove":
                PQ.remove(self.c, pid, str(p.get("id") or ""), actor)
                return self._report(a, "applied", f"removed {p.get('id')}", {"id": p.get("id")})
            if kind == "prep_reorder":
                e = PQ.move(self.c, pid, str(p.get("id") or ""), int(p.get("position") or 1), actor)
                return self._report(a, "applied", f"{e['id']} moved to position {e['ord']}",
                                    {"id": e["id"], "order": e["ord"]})
            out = PQ.run_now(self.c, pid, actor)
            return self._report(a, "applied", "run now: the next tick looks for a safe point"
                                + (f"; retrying {', '.join(out['reset'])}" if out["reset"] else ""),
                                out)
        except (PQ.PrepError, TypeError, ValueError) as e:
            return self._report(a, "rejected", str(e)[:500])

    # ------------------------------------------------------------------ queue

    def _queue_action(self, a, actor):
        """queue_approve / queue_reorder / queue_deps / queue_requeue: edits of
        the approved queue through the engine's own methods. queue_approve may
        name a task the bridge hasn't reported yet (a planned sprint), so the
        task lookup is per kind, not the shared one in handle()."""
        pid, tid = a["project_id"], a.get("task_id") or ""
        p = a.get("payload") or {}
        kind = a["kind"]
        if not tid:
            return self._report(a, "rejected", "a queue action names a task")
        t = self.store.task(pid, tid)
        exp = (a.get("expected") or {}).get("task_state")
        if t is None and kind != "queue_approve":
            return self._report(a, "rejected", f"{pid}/{tid} is not on this coordinator's queue")
        if t is not None and exp and exp != t["state"]:
            return self._report(a, "rejected", f"{tid} is now {t['state']}, not {exp} as the "
                                               f"operator saw it")
        try:
            if kind == "queue_approve":
                deps = [str(d) for d in (p.get("deps") or [])]
                if self.c._deps_cycle(pid, tid, deps):
                    raise ValueError("those dependencies make a loop")
                entry = self.c.approve(pid, tid, deps, actor, note=str(p.get("note") or ""),
                                       track=str(p.get("track") or ""))
                return self._report(a, "applied", f"{tid} approved at position "
                                                  f"{entry['position']}",
                                    {"position": entry["position"], "deps": entry["deps"]})
            if kind == "queue_reorder":
                pos = int(p.get("position") or 0)
                if pos < 1:
                    return self._report(a, "rejected", "position must be 1 or higher")
                self.c.move(pid, tid, pos, actor)
                after = self.store.queue_entry(pid, tid) or {}
                return self._report(a, "applied", f"{tid} moved to position "
                                                  f"{after.get('position', pos)}",
                                    {"position": after.get("position", pos)})
            if kind == "queue_deps":
                entry = self.c.set_deps(pid, tid, [str(d) for d in (p.get("deps") or [])], actor)
                return self._report(a, "applied", f"{tid} now depends on "
                                                  f"{', '.join(entry['deps']) or 'nothing'}",
                                    {"deps": entry["deps"]})
            # queue_requeue: a CANCELLED task back on the queue (reopen keeps its
            # history, resets counters); COMPLETE is refused by reopen itself —
            # passed work is never rerun
            deps = list((self.store.queue_entry(pid, tid) or {}).get("deps") or [])
            entry = self.c.reopen(pid, tid, deps, actor, reason=str(p.get("reason") or ""))
            return self._report(a, "applied", f"{tid} reopened at position {entry['position']}",
                                {"position": entry["position"]})
        except ValueError as e:
            return self._report(a, "rejected", str(e)[:500])

    def _do_answer_question(self, a, t, actor):
        return self._answer(a, t, actor, "question", (a.get("payload") or {}).get("answers") or [])

    def _do_reply_permission(self, a, t, actor):
        reply = (a.get("payload") or {}).get("reply")
        if reply not in ("once", "reject"):
            return self._report(a, "rejected", "only 'once' or 'reject' replies are accepted")
        return self._answer(a, t, actor, "permission", [reply])

    def _answer(self, a, t, actor, kind, answers):
        pid, tid = a["project_id"], a["task_id"]
        rid, sid = a.get("request_id") or "", a.get("session_id") or ""
        q = (t.get("data") or {}).get("question") or {}
        P = self.c.projects[pid]
        if t["state"] == S.AWAITING_HUMAN and q.get("request_id") == rid:
            if q.get("kind", "question") != kind:
                return self._report(a, "rejected", f"request {rid} is a {q.get('kind')}, not a {kind}")
            if sid and t["session_id"] != sid:
                return self._report(a, "rejected", "the task's session changed since the request "
                                                   "was shown; the reply was not sent")
            self._waiting.pop(a["action_id"], None)
            self.c.answer(pid, tid, answers, actor=actor)
            after = self.store.task(pid, tid)
            return self._report(a, "applied", f"reply delivered to Kilo for session {sid or t['session_id']}; "
                                              f"the coordinator moved {tid} to {after['state']} and "
                                              f"polls that session again",
                                {"session_id": t["session_id"], "task_state": after["state"]})
        # a helper (child) session's request: the engine doesn't hold it as the
        # task's question; reply through the same supported Kilo path
        helper = next((s for s in self.store.sessions(pid, tid) if s["session_id"] == sid
                       and s["role"] == "helper"), None)
        if helper and t["state"] in S.WRITING:
            if (helper.get("data") or {}).get("parent") != t["session_id"]:
                return self._report(a, "rejected", "that helper belongs to an earlier session")
            try:
                P.client.answer(sid, rid, answers, directory=P.profile.workspace, kind=kind)
            except Exception as e:                               # noqa: BLE001
                return self._report(a, "failed", f"Kilo refused the reply: {e}"[:500])
            self.store.event(pid, tid, "operator_reply", session_id=sid,
                             detail={"request_id": rid, "kind": kind, "actor": actor})
            return self._report(a, "applied", f"reply delivered to helper session {sid}",
                                {"session_id": sid, "task_state": t["state"]})
        # the bridge saw the request before the engine recorded it: wait briefly
        seen = a["action_id"] in self._waiting
        first = self._waiting.setdefault(a["action_id"], self.clock())
        if t["state"] in S.WRITING and self.clock() - first < RETRY_UNRECORDED_S:
            if not seen:
                self._report(a, "queued", "the coordinator hasn't recorded this request yet; "
                                          "it will be sent once it does")
            return None
        self._waiting.pop(a["action_id"], None)
        cur = q.get("request_id")
        return self._report(a, "rejected", "that request is no longer the task's open question"
                            + (f" (current: {cur})" if cur else "") + "; nothing was sent",
                            {"current_request": cur})

    def _approval_check(self, a, t):
        pid, tid = a["project_id"], a["task_id"]
        p = a.get("payload") or {}
        kind = p.get("approval_kind")
        data = t.get("data") or {}
        if t["state"] != S.AWAITING_HUMAN or kind not in (data.get("awaiting_kinds") or []):
            return f"{tid} is not waiting for a {kind!r} approval"
        P = self.c.projects[pid]
        spec = P.adapter.describe(tid)
        from .asset_judge import rule_for
        rule = rule_for(P, spec, kind)
        if rule is None:
            return f"no approval rule {kind!r} in the profile"
        revision = t["reviewed_sha"] if data.get("stage") == "before_close" else t["head_sha"]
        arts = P.adapter.approval_artifacts(spec, rule.artifacts) if rule.artifacts else {}
        if p.get("revision") != revision:
            return (f"revision changed: the card showed {str(p.get('revision'))[:12]}, the task is "
                    f"at {str(revision)[:12]}")
        if (p.get("artifacts") or {}) != arts:
            changed = sorted(set(arts) ^ set(p.get("artifacts") or {}) | {
                k for k in arts if (p.get("artifacts") or {}).get(k) != arts[k]})
            return "evidence changed since the card was opened: " + ", ".join(changed[:8])
        return None

    def _do_approve_review(self, a, t, actor):
        why = self._approval_check(a, t)
        if why:
            return self._report(a, "rejected", why)
        p = a["payload"]
        aid = self.c.approve_human(a["project_id"], a["task_id"], p["approval_kind"], actor,
                                   p.get("note") or "")
        return self._report(a, "applied", f"approval {aid} recorded for revision "
                                          f"{str(p['revision'])[:12]}; the engine advances on its "
                                          f"next tick", {"approval_id": aid})

    def _do_reject_review(self, a, t, actor):
        why = self._approval_check(a, t)
        if why:
            return self._report(a, "rejected", why)
        p = a["payload"]
        label = "requested changes" if p.get("mode") == "request_changes" else "rejected"
        findings = [f"[{label} {p['approval_kind']} @ {str(p['revision'])[:12]}] {f}"
                    for f in p.get("findings") or []]
        after = self.c.reject_human(a["project_id"], a["task_id"], findings, actor)
        return self._report(a, "applied", f"{label}; {a['task_id']} is now {after['state']} with "
                                          f"{len(findings)} finding(s) for the repair session",
                            {"task_state": after["state"]})

    def _do_pause(self, a, t, actor):
        kept = OA.kept_paused(self.c, a["project_id"], a["task_id"],
                              (a.get("payload") or {}).get("reason") or "operator", actor)
        if kept:
            return self._report(a, "applied", "the Owner had paused it: it stays paused now until a person "
                                              "lets it go on", {"task_state": kept["state"]})
        if t["state"] in S.TERMINAL or t["state"] == S.PAUSED:
            return self._report(a, "rejected", f"{a['task_id']} is {t['state']}")
        after = self.c.pause(a["project_id"], a["task_id"],
                             (a.get("payload") or {}).get("reason") or "operator", actor=actor)
        return self._report(a, "applied", f"paused (was {t['state']}); its session was stopped",
                            {"task_state": after["state"]})

    def _do_resume(self, a, t, actor):
        if t["state"] != S.PAUSED:
            return self._report(a, "rejected", f"{a['task_id']} is {t['state']}, not PAUSED")
        if self._project_paused(a["project_id"]):
            return self._report(a, "rejected", f"project {a['project_id']} is paused; nothing new "
                                               f"starts until it is resumed (project_resume)")
        after = self.c.resume(a["project_id"], a["task_id"], actor=actor)
        return self._report(a, "applied", f"resumed to {after['state']}",
                            {"task_state": after["state"], "session_id": after.get("session_id")})

    # ------------------------------------------------------------------ project pause

    def _project_paused(self, pid: str) -> bool:
        proj = self.store.project(pid)
        return bool(proj and proj["paused"])

    def _pause_status(self, pid: str) -> dict:
        from .telemetry import project_pause_status
        return project_pause_status(self.store.q, pid, self.clock())

    def _set_pause_meta(self, pid: str, meta: Optional[dict]) -> None:
        from .telemetry import PROJECT_PAUSE_META
        if meta is None:
            self.store.x("DELETE FROM meta WHERE key=?", (PROJECT_PAUSE_META + pid,))
        else:
            self.store.set_meta(PROJECT_PAUSE_META + pid, json.dumps(meta, sort_keys=True))

    def _do_project_pause(self, a, actor):
        """Pause the whole project for an operator upgrade. "safe": nothing
        new starts (task, session, prompt to a primary, review call, helper or
        lane dispatch); a running model turn finishes. "now": the same, and
        every task in a writing state is paused through the engine (its session
        aborted, its state kept) and the project's running helpers are stopped."""
        from .telemetry import PROJECT_UPGRADE_RESUME, project_pause_meta
        pid = a["project_id"]
        p = a.get("payload") or {}
        mode = p.get("mode") or "safe"
        if mode not in ("safe", "now"):
            return self._report(a, "rejected", f"mode must be 'safe' or 'now', not {mode!r}")
        note = str(p.get("note") or "")[:500]
        if self.store.project(pid) is None:
            return self._report(a, "rejected", f"{pid} is not registered in this coordinator's "
                                               f"store")
        was = self._project_paused(pid)
        prev = project_pause_meta(self.store.q, pid) if was else {}
        meta = {"mode": "now" if "now" in (mode, prev.get("mode")) else "safe",
                "note": note or prev.get("note") or "",
                "actor": prev.get("actor") or actor,
                "since": prev.get("since") or self.clock(),
                "tasks": list(prev.get("tasks") or []),
                # opt-in: resume by itself when the coordinator next starts on a
                # different build than this one (the operator's upgrade)
                "resume_after_upgrade": bool(p.get("resume_after_upgrade") is True
                                             or prev.get("resume_after_upgrade")),
                "version": prev.get("version") or build_identity()}
        # the record first, then the flag the engine checks: a crash in between
        # leaves a record without a pause, which a resume (or a new pause) clears
        self._set_pause_meta(pid, meta)
        if not was:
            # a new pause: the previous "resumed after upgrade" report is history
            self.store.x("DELETE FROM meta WHERE key=?", (PROJECT_UPGRADE_RESUME + pid,))
        self.store.set_project_paused(pid, True, meta["note"])
        paused_now = []
        if mode == "now":
            P = self.c.projects[pid]
            why = f"project paused now by {actor}" + (f": {meta['note']}" if meta["note"] else "")
            for t in self.store.tasks(pid):
                if t["state"] in S.WRITING:
                    self.c.pause(pid, t["task_id"], why[:300], actor=actor)
                    # only these are resumed by project_resume
                    self.store.merge_data(pid, t["task_id"], paused_by_project=True)
                    paused_now.append(t["task_id"])
                    meta["tasks"] = sorted(set(meta["tasks"]) | {t["task_id"]})
                    self._set_pause_meta(pid, meta)
                elif t["state"] not in S.TERMINAL:
                    self.c.helpers.abort_running(P, t["task_id"], "cancelled",
                                                 f"project paused now: {why}"[:300])
        status = self._pause_status(pid)
        detail = (f"project {pid} paused ({meta['mode']}"
                  + (", already paused" if was else "") + "): nothing new starts"
                  + (f"; paused {len(paused_now)} running task(s): {', '.join(paused_now)}"
                     if paused_now else "; running model turns finish")
                  + ("; safe to upgrade" if status["safe_to_upgrade"] else
                     f"; not yet safe to upgrade ({status['busy_sessions']} session(s), "
                     f"{status['running_helpers']} helper(s), {status['running_reviews']} "
                     f"review(s) still running)"))
        return self._report(a, "applied", detail, {"project_pause": status,
                                                   "paused_tasks": paused_now})

    def _do_project_resume(self, a, actor):
        """Resume the project: the engine starts new work again, and only the
        tasks this project pause paused (paused_by_project) are resumed, each
        continuing its own session. A task an operator paused by itself stays
        paused."""
        from .telemetry import project_pause_meta
        pid = a["project_id"]
        proj = self.store.project(pid)
        meta = project_pause_meta(self.store.q, pid)
        if proj is None or (not proj["paused"] and not meta
                            and not any((t["data"] or {}).get("paused_by_project")
                                        for t in self.store.tasks(pid))):
            return self._report(a, "rejected", f"project {pid} is not paused")
        resumed, left, failed = self._project_resume(pid, actor, f"project resumed by {actor}")
        detail = (f"project {pid} resumed; new work starts again"
                  + (f"; resumed {', '.join(resumed)}" if resumed else "")
                  + (f"; left paused (paused individually): {', '.join(left)}" if left else "")
                  + (f"; could not resume: {'; '.join(failed)}" if failed else ""))
        return self._report(a, "applied", detail[:1500], {
            "resumed": resumed, "left_paused": left, "failed": failed,
            "project_pause": self._pause_status(pid)})

    def _project_resume(self, pid: str, actor: str, note: str) -> tuple[list, list, list]:
        """The one resume both the operator's action and the after-upgrade
        resume use: clear the flag, resume only the tasks the project pause
        paused, drop the pause record. (resumed, left_paused, failed)."""
        self.store.set_project_paused(pid, False)
        resumed, failed, left = [], [], []
        for t in self.store.tasks(pid):
            tid = t["task_id"]
            if not (t["data"] or {}).get("paused_by_project"):
                if t["state"] == S.PAUSED:
                    left.append(tid)
                continue
            if t["state"] != S.PAUSED:          # resumed or moved meanwhile: only the mark goes
                self.store.merge_data(pid, tid, paused_by_project=None)
                continue
            try:
                after = self.c.resume(pid, tid, actor=actor, note=note)
            except Exception as e:                               # noqa: BLE001
                failed.append(f"{tid}: {type(e).__name__}: {e}"[:300])
                continue
            self.store.merge_data(pid, tid, paused_by_project=None)
            resumed.append(f"{tid} -> {after['state']}")
        self._set_pause_meta(pid, None)
        return resumed, left, failed

    def _resume_after_upgrade(self) -> None:
        """At startup (the first poll): a project paused with
        resume_after_upgrade whose recorded build differs from the one now
        running is resumed exactly as project_resume would, on the original
        operator's authority. The same build (a plain restart), no recorded
        build, or a pause without the option: it stays paused. The outcome is
        kept in the store (meta project_upgrade_resume:<pid>) and reported in
        the pause status, so the heartbeat and the bridge both carry it, and it
        is recorded as an event."""
        from .telemetry import PROJECT_UPGRADE_RESUME, project_pause_meta
        cur = build_identity()
        for pid in sorted(self.c.projects):
            if not self._project_paused(pid):
                continue
            meta = project_pause_meta(self.store.q, pid)
            if not meta.get("resume_after_upgrade"):
                continue
            rec = meta.get("version") if isinstance(meta.get("version"), dict) else {}
            if not upgraded(rec, cur):
                self.log(f"control: {pid} stays paused: same build as at the pause "
                         f"(v{cur.get('version') or '?'})")
                continue
            by = meta.get("actor") or "operator"
            actor = f"coordinator (after upgrade, authorized by {by})"
            frm, to = rec.get("version") or "", cur.get("version") or ""
            resumed, left, failed = self._project_resume(
                pid, actor, f"project resumed after upgrade to v{to or '?'} (authorized by {by})")
            rep = {"ts": self.clock(), "actor": actor, "authorized_by": by,
                   "from_version": frm, "to_version": to,
                   "from_fingerprint": rec.get("fingerprint") or "",
                   "to_fingerprint": cur.get("fingerprint") or "",
                   "note": meta.get("note") or "", "resumed": resumed[:50],
                   "left_paused": left[:50], "failed": failed[:20]}
            self.store.set_meta(PROJECT_UPGRADE_RESUME + pid, json.dumps(rep, sort_keys=True))
            self.store.event(pid, "", "project_resumed_after_upgrade", detail=rep)
            self.log(f"control: {pid} resumed after upgrade to v{to or '?'} "
                     f"(authorized by {by}); resumed {len(resumed)} task(s)")

    def _do_cancel(self, a, t, actor):
        if t["state"] in S.TERMINAL:
            return self._report(a, "rejected", f"{a['task_id']} is {t['state']}")
        from . import progress_limits
        if (a.get("payload") or {}).get("via") == "chat" and \
                progress_limits.waits(self.c, a["project_id"], a["task_id"]):
            return self._report(a, "rejected", f"{a['task_id']}: " + progress_limits.ONLY_YOU.format(
                progress_limits.waits(self.c, a["project_id"], a["task_id"])))
        after = self.c.cancel(a["project_id"], a["task_id"],
                              (a.get("payload") or {}).get("reason") or "operator", actor=actor)
        return self._report(a, "applied", "cancelled; locks released", {"task_state": after["state"]})

    def _do_unblock(self, a, t, actor):
        if t["state"] not in (S.BLOCKED, S.FAILED):
            return self._report(a, "rejected", f"{a['task_id']} is {t['state']}")
        p = a.get("payload") or {}
        from . import progress_limits
        if p.get("via") == "chat" and progress_limits.waits(self.c, a["project_id"], a["task_id"]):
            return self._report(a, "rejected", f"{a['task_id']}: " + progress_limits.ONLY_YOU.format(
                progress_limits.waits(self.c, a["project_id"], a["task_id"])))
        progress_limits.owner_unblocked(self.c, a["project_id"], a["task_id"], actor, "control")
        after = self.c.unblock(a["project_id"], a["task_id"], p.get("resolution") or "",
                               reset_attempts=bool(p.get("reset_attempts")), actor=actor)
        return self._report(a, "applied", "back to READY" if after["state"] == S.READY else
                            "back to its checks" if after["state"] == S.VERIFYING else
                            "goes to its checks when the checkout is free", {"task_state": after["state"]})

    def _do_decision_answer(self, a, t, actor):
        """An operator's answer to an open coordinator decision (obligations.
        decisions). Authority is always the operator; the engine refuses a
        model/session actor, a non-open decision, a contradicting answer, or a
        question that changed since the operator read it."""
        from .obligations import DecisionConflict, DecisionRefused
        p = a.get("payload") or {}
        if p.get("authority") not in (None, "", "operator"):
            return self._report(a, "rejected", "decisions are answered from the control center "
                                               "with operator authority only")
        did = str(p.get("decision_id") or "")
        if not did:
            return self._report(a, "rejected", "no decision_id given")
        from . import progress_limits
        if p.get("via") == "chat" and (self.c.obligations.decision(did) or {}).get("kind") == progress_limits.KIND:
            return self._report(a, "rejected", f"{a['task_id']}: " + progress_limits.ONLY_YOU.format(did),
                                {"decision_id": did})
        from . import checks_lock
        if p.get("via") == "chat" and checks_lock.is_mine(self.c.obligations.decision(did) or {}):
            # its question holds a session's own words: never answered by a chat for the owner
            return self._report(a, "rejected", f"{a['task_id']}: " + checks_lock.ONLY_YOU.format(did),
                                {"decision_id": did})
        from . import checks_done
        if (p.get("via") == "chat" or str(actor).startswith("phone")) and checks_done.is_mine(
                self.c.obligations.decision(did) or {}):
            return self._report(a, "rejected", f"{a['task_id']}: " + checks_done.ONLY_YOU.format(did),
                                {"decision_id": did})
        try:
            res = self.c.decision_answer(a["project_id"], a["task_id"], did,
                                         p.get("answer"), option=p.get("option") or "",
                                         actor=actor, note=p.get("note") or "",
                                         question_hash=p.get("question_hash") or "",
                                         channel="control")
        except (DecisionRefused, DecisionConflict) as e:
            return self._report(a, "rejected", f"{type(e).__name__}: {e}"[:500],
                                {"decision_id": did})
        except ValueError as e:
            return self._report(a, "rejected", str(e)[:500], {"decision_id": did})
        return self._report(a, "applied", f"decision {did} answered by {actor}; the engine applies "
                                          f"it on its next tick",
                            {"decision_id": did, "status": res.get("status"),
                             "task_state": (self.store.task(a["project_id"], a["task_id"]) or {}
                                            ).get("state")})

    # ------------------------------------------------------------------ lead recovery cases

    def _lead_case_row(self, case_id: str) -> Optional[dict]:
        """The case row when the table exists (None: no table or no such case)."""
        try:
            r = self.store.q("SELECT case_id, project_id, task_id, state FROM recovery_cases "
                             "WHERE case_id=?", (case_id,))
        except Exception:                                        # noqa: BLE001
            return None
        return r[0] if r else None

    def _lead_case(self, a, t, actor, method: str, verb: str, extra: Optional[dict] = None):
        """pause / resume / take over / instruct one recovery case through engine.lead.
        The case must belong to the action's task (project isolation); the
        LeadManager itself refuses a case it doesn't hold."""
        lead = self._lead()
        fn = getattr(lead, method, None) if lead is not None else None
        if not callable(fn) or any(not _accepts(fn, k) for k in (extra or {})):
            return self._report(a, "rejected", LEAD_UNAVAILABLE)
        p = a.get("payload") or {}
        cid = str(p.get("case_id") or "")
        note = str(p.get("note") or "")
        if not cid:
            return self._report(a, "rejected", "no case_id given")
        if len(note) > MAX_LEAD_NOTE:
            return self._report(a, "rejected", f"note is over {MAX_LEAD_NOTE} characters")
        if method == "instruct" and not note.strip():
            return self._report(a, "rejected", "an instruction needs text (note)")
        row = self._lead_case_row(cid)
        if row and (row.get("project_id") != a["project_id"] or row.get("task_id") != a["task_id"]):
            return self._report(a, "rejected", f"case {cid} belongs to another task",
                                {"case_id": cid})
        try:
            if method == "instruct":
                res = fn(cid, note, actor)
            else:
                kw = dict(extra or {})
                if note and _accepts(fn, "note"):
                    kw["note"] = note
                if _accepts(fn, "P"):
                    # takeover stops the case's lead / repair sessions in the project
                    kw["P"] = self.c.projects[a["project_id"]]
                res = fn(cid, actor, **kw)
        except (KeyError, LookupError, ValueError, PermissionError) as e:
            return self._report(a, "rejected", f"{type(e).__name__}: {e}"[:500], {"case_id": cid})
        res = res if isinstance(res, dict) else {}
        after = self._lead_case_row(cid) or {}
        state = res.get("state") or after.get("state")
        return self._report(a, "applied", f"case {cid} {verb} by {actor}"
                            + (f"; case is {state}" if state else ""),
                            {"case_id": cid, "case_state": state,
                             "task_state": (self.store.task(a["project_id"], a["task_id"]) or {}
                                            ).get("state")})

    def _do_lead_case_pause(self, a, t, actor):
        return self._lead_case(a, t, actor, "pause_case", "paused")

    def _do_lead_case_resume(self, a, t, actor):
        """Unpause (also ends a takeover): the case continues where it was; the
        paused time does not count toward max_case_minutes."""
        return self._lead_case(a, t, actor, "pause_case", "resumed", extra={"paused": False})

    def _do_lead_case_takeover(self, a, t, actor):
        return self._lead_case(a, t, actor, "takeover", "taken over (the task stays BLOCKED for "
                                                        "the operator)")

    def _do_lead_case_instruct(self, a, t, actor):
        return self._lead_case(a, t, actor, "instruct", "given an operator instruction")

    def _do_build_rerun(self, a, t, actor):
        """Build replay R4 (docs/plans/BUILD_RERUN_PLAN.md): re-run one journal entry on a
        slot, in the background; the result is a new journal entry (source `replay`)."""
        from . import build_rerun as BR
        p = a.get("payload") or {}
        P = self.c.projects[a["project_id"]]
        try:
            out = BR.start(P.profile, self.c.state_dir, a["project_id"], a["task_id"],
                           str(p.get("run_id") or ""), slot=str(p.get("slot") or ""),
                           actor=actor, store=self.store)
        except BR.RerunError as e:
            return self._report(a, "rejected", str(e)[:500])
        return self._report(a, "applied", f"re-running {p.get('run_id')} on {out['slot']} "
                                          f"(commit {out['commit'][:12]}); it appears in Build "
                                          f"replay as {out['replay_run_id']}", out)

    def _do_lanes(self, a, t, actor):
        """Operational kill switch for proactive helper lanes of this project.
        It can only stop new lane work (running units finish; their results
        are still shown). Turning lanes ON stays a profile change."""
        p = a.get("payload") or {}
        paused = bool(p.get("paused", True))
        self.c.helpers.lanes.set_paused(a["project_id"], paused, actor, p.get("note") or "")
        return self._report(a, "applied", ("proactive lanes paused for " if paused else
                                           "proactive lanes un-paused (profile settings apply) "
                                           "for ") + a["project_id"], {"lanes_paused": paused})

    def _do_instruction(self, a, t, actor):
        p = a.get("payload") or {}
        pid, tid = a["project_id"], a["task_id"]
        delivery, scope = p.get("delivery") or "next_session", p.get("scope") or "task"
        sid = (a.get("expected") or {}).get("session_id") or ""
        if t["state"] in S.TERMINAL:
            return self._report(a, "rejected", f"{tid} is {t['state']}")
        if delivery == "pause_and_steer":
            if self._project_paused(pid):
                return self._report(a, "rejected", f"project {pid} is paused: the steer would "
                                                   f"send a new prompt; queue it for the next "
                                                   f"session instead, or resume the project")
            if t["state"] not in S.WRITING or not t["session_id"]:
                return self._report(a, "rejected", f"no running worker to steer ({tid} is "
                                                   f"{t['state']}); nothing was sent")
            if sid and sid != t["session_id"]:
                return self._report(a, "rejected", "the worker session changed since you wrote "
                                                   "this; it was not sent to the new one")
        self.store.add_operator_message(a["action_id"], pid, tid,
                                        t["session_id"] if scope == "session" or
                                        delivery == "pause_and_steer" else "",
                                        scope, delivery, a.get("actor") or "operator", p.get("text") or "")
        pb = getattr(self.c, "playbook", None)
        if pb is not None:
            # A1: the third repeat of the same normalized operator instruction
            # proposes a howto/ playbook entry (deterministic; inert unless
            # [automation] playbook_promote is on)
            try:
                pb.promote.observe_instruction(self.c.projects[pid], tid, p.get("text") or "",
                                               a.get("actor") or "operator")
            except Exception as e:                               # noqa: BLE001
                self.log(f"control: playbook observe_instruction: {type(e).__name__}: {e}")
        if delivery == "next_session":
            return self._report(a, "queued", f"queued: added to the next session prompt the "
                                             f"coordinator sends for {tid} (implementation, repair, "
                                             f"closeout or continue); the running worker is not "
                                             f"interrupted")
        # explicit pause-and-steer: stop the current turn, then continue the same
        # session with the instruction (the engine's own pause/resume)
        self.c.pause(pid, tid, f"operator pause-and-steer ({actor})", actor=actor)
        after = self.c.resume(pid, tid, actor=actor, note="continue with operator instruction")
        m = self.store.operator_message(a["action_id"]) or {}
        if m.get("status") == "delivered":
            self.store.set_operator_reported(m["msg_id"], "delivered")
            return self._report(a, "delivered", f"sent to session {m.get('delivered_session')} "
                                                f"in its continue prompt",
                                {"session_id": m.get("delivered_session"),
                                 "task_state": after["state"]})
        return self._report(a, "queued", f"the session could not be continued ({after['state']}); "
                                         f"{'a task-scoped instruction goes with the next session' if scope == 'task' else 'session-specific: not moved to another session'}",
                            {"task_state": after["state"]})

    def _do_withdraw_instruction(self, a, t, actor):
        target = (a.get("payload") or {}).get("target_action_id") or ""
        m = self.store.operator_message(target)
        if not m or m["project_id"] != a["project_id"]:
            return self._report(a, "rejected", "no such queued instruction here")
        if m["status"] != "queued":
            return self._report(a, "rejected", f"instruction is {m['status']}; too late to withdraw")
        self.store.mark_operator_messages([m["msg_id"]], "withdrawn", "", f"withdrawn by {actor}")
        try:
            self.foundry.action_status(target, self.source_id, "rejected",
                                       f"withdrawn by {actor} before delivery")
        except FoundryError:
            pass
        self.store.set_operator_reported(m["msg_id"], "rejected")
        return self._report(a, "applied", f"instruction {target} withdrawn before delivery")

    # ------------------------------------------------------------------ instruction outcomes

    # revamp B13: a terminal "unknown action" answer from the control plane retires
    # the action id; before, its report was retried every poll (28k log lines)
    RETIRED = "retired"
    ANSWER_CHECK_SECONDS = 60

    @staticmethod
    def _unknown_action(e: Exception) -> bool:
        text = str(e)
        return "HTTP 404" in text or "HTTP 410" in text

    def report_messages(self) -> None:
        checked = self.__dict__.setdefault("_answer_checked", {})
        for m in self.store.operator_messages():
            if str(m.get("action_id") or "").startswith("internal:"):
                continue              # the coordinator's own (unblock resolution): no action
            done = m.get("reported") or ""
            if done == self.RETIRED:
                continue
            if m["status"] == "delivered" and done == "delivered":
                # the transcript read behind _answered_since is not repeated every poll
                # (every poll for the first two minutes, then once a minute)
                last = checked.get(m["msg_id"], 0.0)
                young = self.clock() - float(m.get("delivered_ts") or 0) < 120
                if not young and self.clock() - last < self.ANSWER_CHECK_SECONDS:
                    continue
                checked[m["msg_id"]] = self.clock()
            try:
                if m["status"] == "delivered" and done in ("", "queued"):
                    self.foundry.action_status(m["action_id"], self.source_id, "delivered",
                                               f"sent to session {m['delivered_session']} in the "
                                               f"prompt Kilo accepted",
                                               {"session_id": m["delivered_session"]})
                    self.store.set_operator_reported(m["msg_id"], "delivered")
                elif m["status"] == "delivered" and done == "delivered":
                    if self._answered_since(m):
                        self.foundry.action_status(m["action_id"], self.source_id, "applied",
                                                   f"session {m['delivered_session']} replied after "
                                                   f"receiving it", {"session_id": m["delivered_session"]})
                        self.store.set_operator_reported(m["msg_id"], "applied")
                elif m["status"] == "rejected" and done not in ("rejected",):
                    self.foundry.action_status(m["action_id"], self.source_id, "rejected",
                                               m.get("detail") or "not deliverable")
                    self.store.set_operator_reported(m["msg_id"], "rejected")
                elif m["status"] == "delivering" and self.clock() - (m["created_ts"] or 0) > 600 \
                        and done != "uncertain":
                    self.foundry.action_status(m["action_id"], self.source_id, "failed",
                                               "outcome uncertain: the coordinator stopped while "
                                               "sending the prompt that carried it")
                    self.store.set_operator_reported(m["msg_id"], "uncertain")
            except FoundryError as e:
                if self._unknown_action(e):
                    # the control plane does not know this action: retire it once
                    self.store.set_operator_reported(m["msg_id"], self.RETIRED)
                    self.store.event(m.get("project_id") or "", m.get("task_id") or "",
                                     "control_action_retired",
                                     detail={"action_id": m["action_id"],
                                             "error": str(e)[:300]})
                self.log(f"control: report {m['action_id']}: {e}"
                         + (" (retired: not retried)" if self._unknown_action(e) else ""))

    def _answered_since(self, m: dict) -> bool:
        P = self.c.projects.get(m["project_id"])
        if P is None or not m.get("delivered_session"):
            return False
        try:
            msgs = P.client.transcript(m["delivered_session"], directory=P.profile.workspace) or []
        except Exception:                                        # noqa: BLE001
            return False
        for x in msgs:
            info = x.get("info") or {}
            if info.get("role") == "assistant" and \
                    ((info.get("time") or {}).get("created") or 0) / 1000 >= (m["delivered_ts"] or 0):
                return True
        return False


def _accepts(fn, name: str) -> bool:
    import inspect
    try:
        ps = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return name in ps or any(p.kind == p.VAR_KEYWORD for p in ps.values())


def _git_head(root: str) -> str:
    """The commit a checkout is at, read from its .git files (no git process):
    "" when it is not a git checkout or the ref can't be read."""
    import os
    try:
        git = os.path.join(root, ".git")
        if os.path.isfile(git):                       # a worktree: "gitdir: <path>"
            with open(git, encoding="utf-8") as f:
                line = f.read().strip()
            if not line.startswith("gitdir:"):
                return ""
            git = os.path.normpath(os.path.join(root, line[7:].strip()))
        with open(os.path.join(git, "HEAD"), encoding="utf-8") as f:
            head = f.read().strip()
        if not head.startswith("ref:"):
            return head[:40]
        ref = head[4:].strip()
        common = git
        cd = os.path.join(git, "commondir")
        if os.path.isfile(cd):
            with open(cd, encoding="utf-8") as f:
                common = os.path.normpath(os.path.join(git, f.read().strip()))
        for base in (git, common):
            p = os.path.join(base, *ref.split("/"))
            if os.path.isfile(p):
                with open(p, encoding="utf-8") as f:
                    return f.read().strip()[:40]
        packed = os.path.join(common, "packed-refs")
        if os.path.isfile(packed):
            with open(packed, encoding="utf-8") as f:
                for line in f:
                    parts = line.strip().split(" ")
                    if len(parts) == 2 and parts[1] == ref:
                        return parts[0][:40]
    except OSError:
        pass
    return ""


def build_identity() -> dict:
    """The build this coordinator process runs: the release version
    (foundry_router, bumped every release), the engine package version and,
    when the code is a git checkout, its HEAD commit. Recorded with a project
    pause; compared at startup for resume_after_upgrade."""
    import os
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return {"version": _version(), "coordinator_version": _coordinator_version(),
            "fingerprint": _git_head(root)}


def upgraded(recorded: dict, current: dict) -> bool:
    """True when the running build differs from the recorded one in a field
    both sides know. Nothing recorded (an older pause) is never an upgrade."""
    keys = ("version", "coordinator_version", "fingerprint")
    known = [k for k in keys if (recorded or {}).get(k) and (current or {}).get(k)]
    return bool(known) and any(str(recorded[k]) != str(current[k]) for k in known)


def _owner(store) -> Optional[dict]:
    import json
    try:
        return json.loads(store.meta("owner") or "null")
    except ValueError:
        return None


def _contract() -> str:
    """The control-center contract this coordinator speaks (the same string the
    telemetry bridge sends), so the server's version gate can say ok."""
    try:
        from .telemetry import CONTRACT
        return CONTRACT
    except Exception:                                            # noqa: BLE001
        return "foundry.cc.v1"


def _coordinator_version() -> str:
    try:
        from . import __version__
        return __version__
    except Exception:                                            # noqa: BLE001
        return ""


def _version() -> str:
    try:
        from foundry_router import __version__
        return __version__
    except Exception:                                            # noqa: BLE001
        return ""
